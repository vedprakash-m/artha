"""WP-03 / RA-05 durability: a power loss must not erase an acknowledged claim or outcome."""
from __future__ import annotations

import sys
import sqlite3
import time
from pathlib import Path

import pytest

SCRIPTS = Path(__file__).resolve().parents[2] / "scripts"

import action_queue  # noqa: E402

SYNCHRONOUS_FULL = 2   # SQLite: 0 OFF, 1 NORMAL, 2 FULL, 3 EXTRA


def test_connections_use_synchronous_full(tmp_path):
    conn = action_queue._open_db(tmp_path / "a.db")
    try:
        assert conn.execute("PRAGMA synchronous").fetchone()[0] == SYNCHRONOUS_FULL
        assert conn.execute("PRAGMA journal_mode").fetchone()[0].lower() == "wal"
        assert conn.execute("PRAGMA foreign_keys").fetchone()[0] == 1
    finally:
        conn.close()


def test_open_db_deadline_operational_error_is_timeout(tmp_path, monkeypatch):
    now = time.monotonic()
    connect = action_queue.sqlite3.connect

    def expire_on_connect(*args, **kwargs):
        monkeypatch.setattr(action_queue.time, "monotonic", lambda: now + 2.0)
        raise sqlite3.OperationalError("database is locked")

    monkeypatch.setattr(action_queue.sqlite3, "connect", expire_on_connect)
    with pytest.raises(TimeoutError, match="deadline expired"):
        action_queue._open_db(tmp_path / "locked.db", deadline=now + 1.0)

    monkeypatch.setattr(action_queue.sqlite3, "connect", connect)


def test_action_queue_does_not_fall_back_after_deadline_expiry(
    tmp_path, monkeypatch,
):
    monkeypatch.setenv("ARTHA_LOCAL_DIR", str(tmp_path / "local"))
    now = time.monotonic()
    opens = []
    monkeypatch.setattr(
        action_queue,
        "_open_db",
        lambda path, **_kwargs: opens.append(path)
        or (_ for _ in ()).throw(TimeoutError("action preparation deadline expired")),
    )

    with pytest.raises(TimeoutError, match="deadline expired"):
        action_queue.ActionQueue(tmp_path, deadline=now + 1.0)

    assert len(opens) == 1


def test_rl9_busy_timeout_follows_the_time_left_at_each_write_step(tmp_path, monkeypatch):
    monkeypatch.setenv("ARTHA_LOCAL_DIR", str(tmp_path / "local"))
    queue = action_queue.ActionQueue(tmp_path, deadline=time.monotonic() + 60.0)
    try:
        queue._require_deadline_remaining()
        first = queue._conn.execute("PRAGMA busy_timeout").fetchone()[0]
        queue._deadline = time.monotonic() + 1.5
        queue._require_deadline_remaining()
        later = queue._conn.execute("PRAGMA busy_timeout").fetchone()[0]
    finally:
        queue.close()

    assert 30_000 < first <= 60_000
    assert 0 < later <= 1_500


def test_rl9_legacy_backup_honors_the_deadline_before_and_during_the_copy(
    tmp_path, monkeypatch,
):
    source, destination = tmp_path / "legacy.db", tmp_path / "local.db"
    with sqlite3.connect(source) as db:
        db.execute("CREATE TABLE probe(value BLOB)")
        db.execute("INSERT INTO probe VALUES (?)", (b"x" * 2_000_000,))

    with pytest.raises(TimeoutError, match="deadline expired"):
        action_queue._migrate_legacy_database(
            source, destination, deadline=time.monotonic() - 1.0,
        )
    assert not destination.exists() and not list(tmp_path.glob(".actions-migrate-*"))

    reads = iter([0.0])
    monkeypatch.setattr(
        action_queue.time, "monotonic", lambda: next(reads, 1_000.0),
    )
    with pytest.raises(TimeoutError, match="deadline expired"):
        action_queue._migrate_legacy_database(source, destination, deadline=500.0)
    assert not destination.exists() and not list(tmp_path.glob(".actions-migrate-*"))


@pytest.mark.parametrize("deadline", [float("nan"), float("inf"), True, "soon", 0.0])
def test_open_db_refuses_an_unusable_or_expired_deadline(tmp_path, deadline):
    with pytest.raises(TimeoutError, match="deadline expired"):
        action_queue._open_db(tmp_path / "a.db", deadline=deadline)
    assert not (tmp_path / "a.db").exists()


@pytest.mark.parametrize("deadline", [None, "future"])
def test_open_db_reraises_an_open_failure_before_the_deadline(tmp_path, deadline):
    directory = tmp_path / "not-a-database"
    directory.mkdir()
    value = time.monotonic() + 30.0 if deadline == "future" else None

    with pytest.raises(sqlite3.OperationalError):
        action_queue._open_db(directory, deadline=value)


def test_open_db_lock_wait_past_the_deadline_is_a_timeout_and_closes(tmp_path):
    path = tmp_path / "locked.db"
    with sqlite3.connect(str(path)) as plain:
        plain.execute("CREATE TABLE t(x)")
    plain.close()
    locker = sqlite3.connect(str(path), isolation_level=None)
    locker.execute("BEGIN EXCLUSIVE")
    try:
        started = time.monotonic()
        with pytest.raises(TimeoutError, match="deadline expired"):
            action_queue._open_db(path, deadline=started + 0.2)
        assert time.monotonic() - started < 5.0
    finally:
        locker.rollback()
        locker.close()


def test_insert_retry_rechecks_clock_and_refreshes_busy_timeout(tmp_path, monkeypatch):
    from types import SimpleNamespace

    path = tmp_path / "actions.db"
    with sqlite3.connect(path) as setup:
        setup.execute("PRAGMA journal_mode=WAL")
        setup.execute("CREATE TABLE sample(value TEXT)")
    locker = sqlite3.connect(path)
    locker.execute("BEGIN IMMEDIATE")
    now = [0.0]
    sleeps = []

    def sleep(delay):
        sleeps.append(delay)
        now[0] += 0.02

    monkeypatch.setattr(action_queue, "time", SimpleNamespace(monotonic=lambda: now[0], sleep=sleep))
    conn = action_queue._open_db(path, deadline=0.05)
    trace = []
    conn.set_trace_callback(lambda sql: trace.append((sql, now[0])))
    try:
        with pytest.raises(TimeoutError, match="deadline expired"):
            conn.execute("INSERT INTO sample VALUES ('synthetic')")
        assert sleeps
        assert all(at < 0.05 for sql, at in trace if sql.startswith("INSERT"))
        timeouts = [int(sql.rsplit("=", 1)[1]) for sql, _ in trace if sql.startswith("PRAGMA busy_timeout=")]
        assert len(timeouts) >= 2 and timeouts == sorted(timeouts, reverse=True)
        assert len(set(timeouts)) >= 2
    finally:
        conn.close()
        locker.rollback()
        locker.close()


def test_deadline_reached_while_setting_busy_timeout_runs_no_statement(monkeypatch):
    from types import SimpleNamespace

    now = [0.0]
    conn = sqlite3.connect(":memory:", factory=action_queue._DeadlineConnection)
    try:
        conn.execute("CREATE TABLE sample(value TEXT)")
        monkeypatch.setattr(action_queue, "time", SimpleNamespace(monotonic=lambda: now[0]))
        conn.set_trace_callback(lambda sql: now.__setitem__(0, 1.0))
        conn.deadline = 1.0
        with pytest.raises(TimeoutError, match="deadline expired"):
            conn.execute("INSERT INTO sample VALUES ('late')")
        conn.deadline = None
        assert conn.execute("SELECT count(*) FROM sample").fetchone()[0] == 0
    finally:
        conn.close()


@pytest.mark.parametrize(("at", "expected"), [(1.0, TimeoutError), (0.5, sqlite3.OperationalError)])
def test_interrupt_is_a_timeout_only_at_the_deadline(monkeypatch, at, expected):
    from types import SimpleNamespace

    now = [0.0]
    conn = sqlite3.connect(":memory:", factory=action_queue._DeadlineConnection)
    try:
        monkeypatch.setattr(action_queue, "time", SimpleNamespace(monotonic=lambda: now[0]))
        conn.deadline = 1.0

        def interrupt():
            now[0] = at
            return 1

        conn.set_progress_handler(interrupt, 100)
        with pytest.raises(expected):
            conn.execute("WITH RECURSIVE n(x) AS (SELECT 1 UNION ALL SELECT x+1 FROM n WHERE x<100000) "
                         "SELECT count(*) FROM n").fetchall()
    finally:
        conn.set_progress_handler(None, 0)
        conn.close()


def test_wal_retry_rechecks_deadline_before_another_attempt(tmp_path, monkeypatch):
    from types import SimpleNamespace

    now = [0.0]
    calls = []

    class Connection:
        def execute(self, sql):
            calls.append((sql, now[0]))
            if sql == "PRAGMA journal_mode=WAL":
                raise sqlite3.OperationalError("database is locked")

        def set_progress_handler(self, *_args):
            pass

        def close(self):
            pass

    monkeypatch.setattr(action_queue, "time", SimpleNamespace(
        monotonic=lambda: now[0], sleep=lambda delay: now.__setitem__(0, 0.05)))
    monkeypatch.setattr(action_queue.sqlite3, "connect", lambda *_args, **_kwargs: Connection())
    with pytest.raises(TimeoutError, match="deadline expired"):
        action_queue._open_db(tmp_path / "actions.db", deadline=0.05)
    assert calls == [("PRAGMA busy_timeout=50", 0.0), ("PRAGMA journal_mode=WAL", 0.0)]


@pytest.mark.parametrize("deadline", [float("nan"), True, 0.0])
def test_queue_write_step_refuses_after_the_deadline_and_rolls_back(
    tmp_path, monkeypatch, deadline,
):
    monkeypatch.setenv("ARTHA_LOCAL_DIR", str(tmp_path / "local"))
    queue = action_queue.ActionQueue(tmp_path, deadline=time.monotonic() + 60.0)
    try:
        queue._conn.execute("BEGIN IMMEDIATE")
        queue._deadline = deadline
        with pytest.raises(TimeoutError, match="deadline expired"):
            queue._require_deadline_remaining()
        assert not queue._conn.in_transaction
    finally:
        queue.close()

def test_legacy_local_migration_includes_committed_wal_rows(tmp_path, monkeypatch):
    import sqlite3
    root = tmp_path/'workspace'
    initial = action_queue.ActionQueue(root)
    initial.close()
    source = root/'state/actions.db'
    destination = tmp_path/'local/actions.db'
    writer = sqlite3.connect(source)
    try:
        writer.execute('PRAGMA journal_mode=WAL')
        writer.execute('PRAGMA wal_autocheckpoint=0')
        writer.execute('CREATE TABLE migration_probe(value TEXT)')
        writer.execute("INSERT INTO migration_probe VALUES('committed in WAL')")
        writer.commit()
        assert source.with_name('actions.db-wal').stat().st_size > 0
        monkeypatch.setattr(action_queue.ActionQueue,'_resolve_db_path',staticmethod(lambda _: destination))
        queue = action_queue.ActionQueue(root)
        try:
            assert queue._conn.execute('SELECT value FROM migration_probe').fetchone()[0] == 'committed in WAL'
            assert writer.execute('SELECT value FROM migration_probe').fetchone()[0] == 'committed in WAL'
        finally:
            queue.close()
    finally:
        writer.close()


@pytest.mark.parametrize('after_publish', [False, True])
def test_interrupted_migration_never_publishes_a_partial_destination(tmp_path, after_publish):
    import sqlite3
    import subprocess
    source, destination = tmp_path/'legacy.db', tmp_path/'local.db'
    with sqlite3.connect(source) as database:
        database.execute('CREATE TABLE migration_probe(value TEXT)')
        database.execute("INSERT INTO migration_probe VALUES('retained')")
    code = '''import os,sys
sys.path.insert(0,sys.argv[1])
from pathlib import Path
import action_queue
link=action_queue.os.link
def crash(*args,**kwargs):
    if sys.argv[4]=='published':
        link(*args,**kwargs)
    os._exit(23)
action_queue.os.link=crash
action_queue._migrate_legacy_database(Path(sys.argv[2]),Path(sys.argv[3]))
'''
    child = subprocess.run([sys.executable,'-c',code,str(SCRIPTS),str(source),str(destination),
                            'published' if after_publish else 'unpublished'],capture_output=True,timeout=15)
    assert child.returncode == 23, child.stderr.decode()
    assert destination.exists() is after_publish
    action_queue._migrate_legacy_database(source,destination)
    with sqlite3.connect(destination) as database:
        assert database.execute('PRAGMA integrity_check').fetchone()[0] == 'ok'
        assert database.execute('SELECT value FROM migration_probe').fetchone()[0] == 'retained'
    if sys.platform != 'win32':
        assert destination.stat().st_mode & 0o077 == 0


def test_racing_migration_preserves_the_already_published_database(tmp_path):
    import sqlite3
    import subprocess
    source, destination = tmp_path/'legacy.db', tmp_path/'local.db'
    with sqlite3.connect(source) as database:
        database.execute('CREATE TABLE migration_probe(value TEXT)')
        database.execute("INSERT INTO migration_probe VALUES('original')")
    code = '''import sys
sys.path.insert(0,sys.argv[1])
from pathlib import Path
import action_queue
link=action_queue.os.link
def publish(*args,**kwargs):
    print('ready',flush=True)
    sys.stdin.readline()
    return link(*args,**kwargs)
action_queue.os.link=publish
action_queue._migrate_legacy_database(Path(sys.argv[2]),Path(sys.argv[3]))
'''
    loser = subprocess.Popen([sys.executable,'-c',code,str(SCRIPTS),str(source),str(destination)],
                             stdin=subprocess.PIPE,stdout=subprocess.PIPE,stderr=subprocess.PIPE,text=True)
    try:
        assert loser.stdout.readline().strip() == 'ready'
        action_queue._migrate_legacy_database(source,destination)
        with sqlite3.connect(destination) as winner:
            winner.execute("UPDATE migration_probe SET value='concurrent winner'")
        out, err = loser.communicate('publish\n',timeout=15)
        assert loser.returncode == 0, out+err
        with sqlite3.connect(destination) as winner:
            assert winner.execute('SELECT value FROM migration_probe').fetchone()[0] == 'concurrent winner'
        assert not list(tmp_path.glob('.actions-migrate-*'))
    finally:
        if loser.poll() is None:
            loser.kill()
            loser.communicate(timeout=5)


def test_invalid_legacy_database_leaves_no_migration_destination(tmp_path):
    import sqlite3
    source, destination = tmp_path/'invalid.db', tmp_path/'local.db'
    source.write_bytes(b'not a SQLite database')
    with pytest.raises(sqlite3.DatabaseError):
        action_queue._migrate_legacy_database(source,destination)
    assert not destination.exists() and not list(tmp_path.glob('.actions-migrate-*'))
    assert source.read_bytes() == b'not a SQLite database'


def test_migration_flushes_a_writable_snapshot_before_publication(tmp_path, monkeypatch):
    import os
    import sqlite3
    source, destination = tmp_path/'legacy.db', tmp_path/'local.db'
    with sqlite3.connect(source) as db:
        db.execute('CREATE TABLE probe(value TEXT)')
    original_open = Path.open
    opened = []
    original_link = os.link

    def snapshot_open(path, mode='r', *args, **kwargs):
        if path.name.startswith('.actions-migrate-'):
            opened.append(mode)
            assert '+' in mode, 'Windows fsync requires a writable file descriptor'
        return original_open(path, mode, *args, **kwargs)

    def publish(*args, **kwargs):
        assert opened == ['rb+']
        return original_link(*args, **kwargs)

    monkeypatch.setattr(Path, 'open', snapshot_open)
    monkeypatch.setattr(os, 'link', publish)
    action_queue._migrate_legacy_database(source, destination)
    assert destination.is_file()


def test_failed_snapshot_flush_refuses_publication(tmp_path, monkeypatch):
    import os
    import sqlite3
    source, destination = tmp_path/'legacy.db', tmp_path/'local.db'
    with sqlite3.connect(source) as db:
        db.execute('CREATE TABLE probe(value TEXT)')

    def refuse(*args):
        raise OSError('synthetic flush failure')

    monkeypatch.setattr(os, 'fsync', refuse)
    with pytest.raises(OSError, match='synthetic flush failure'):
        action_queue._migrate_legacy_database(source, destination)
    assert not destination.exists() and not list(tmp_path.glob('.actions-migrate-*'))
