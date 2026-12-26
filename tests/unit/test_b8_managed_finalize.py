"""B8 synthetic managed-finalization coverage."""
from __future__ import annotations

import hashlib
from pathlib import Path
from types import SimpleNamespace

import pytest
import yaml

import health_check_updater as hcu
import health_check_writer as hcw
import state_guard as sg


@pytest.fixture(autouse=True)
def isolated_refusal_marker(tmp_path, monkeypatch):
    from lib import write_refusals

    monkeypatch.setattr(
        write_refusals,
        "refusal_path",
        lambda: tmp_path / "write-refusals.json",
    )
@pytest.mark.parametrize("held_name", ["Work", "WORK"])
def test_standalone_drill_excludes_held_work_case_insensitively(
    tmp_path, monkeypatch, held_name
):
    state = tmp_path / "state"
    held = state / held_name
    held.mkdir(parents=True)
    (state / "goals.md").write_text("protected\n", encoding="utf-8")
    (held / "held.md").write_text(r"never\open\n", encoding="utf-8")
    monkeypatch.setenv("ARTHA_STATE_BACKUP_DIR", str(tmp_path / "backups"))
    assert sg.snapshot(state)[0] == 0
    assert sg.drill(state, decrypt=False)[0] == 0
    assert [path.name for path in sg._standalone_drill_files(state)] == ["goals.md"]
    assert sg._is_held_work_member("Work/held.md")
    assert sg._is_held_work_member(r"WORK\held.md")


def _managed_files(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    state = tmp_path / "state"
    state.mkdir(parents=True, exist_ok=True)
    health = state / "health-check.md"
    if not health.exists():
        health.write_text(
            "---\r\n"
            "schema_version: '1.1'\r\n"
            "last_catch_up: 2030-01-01T00:00:00Z\r\n"
            "catch_up_count: 7\r\n"
            "custom: keep\r\n"
            "---\r\n",
            encoding="utf-8",
            newline="",
        )
    monkeypatch.setattr(hcw, "STATE_DIR", state)
    monkeypatch.setattr(hcw, "HEALTH_CHECK_FILE", health)
    monkeypatch.setattr(hcw, "CATCH_UP_RUNS_FILE", state / "catch_up_runs.yaml")
    monkeypatch.setattr(hcw, "LOCK_FILE", tmp_path / "health.lock")
    monkeypatch.setattr(hcw, "TMP_DIR", tmp_path / "tmp")
    monkeypatch.setenv("ARTHA_STATE_BACKUP_DIR", str(tmp_path / "backups"))
    coverage = tmp_path / "coverage.json"
    return health, coverage


def test_source_revision_uses_sqlite_snapshot_and_non_windows_streams(tmp_path, monkeypatch):
    import backup
    import os
    import sqlite3

    database = tmp_path / "actions.db"
    connection = sqlite3.connect(database)
    try:
        connection.execute("CREATE TABLE items(value TEXT)")
        connection.execute("INSERT INTO items VALUES ('synthetic')")
        connection.commit()
    finally:
        connection.close()
    assert sg._source_revision(database) == hashlib.sha256(
        backup._sqlite_online_snapshot(database)
    ).hexdigest()

    class PosixOS:
        name = "posix"

        def __getattr__(self, name):
            return getattr(os, name)

    monkeypatch.setattr(sg, "os", PosixOS())
    assert sg._source_streams(database) == {}


def test_mirror_refuses_busy_resolved_destination_fence(tmp_path, monkeypatch):
    import os
    import subprocess
    import sys

    repo = tmp_path / "repo"
    (repo / "backups").mkdir(parents=True)
    (repo / "backups" / "manifest.json").write_text('{"snapshots": {}}', encoding="utf-8")
    monkeypatch.setattr(sg, "ARTHA_DIR", repo)
    monkeypatch.setenv("ARTHA_LOCAL_DIR", str(tmp_path / "local"))
    mirror = tmp_path / "mirror"
    sg._ensure_private_directory(mirror)
    child = subprocess.Popen(
        [sys.executable, "-c",
         "import sys; from pathlib import Path; from catchup_core.session_lock import publication_fence; "
         "fence=publication_fence(Path(sys.argv[1])); fence.__enter__(); print('ready', flush=True); "
         "sys.stdin.readline(); fence.__exit__(None,None,None)", str(mirror.resolve())],
        env={**os.environ, "PYTHONPATH": str(Path(sg.__file__).parent)},
        stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
    )
    try:
        assert child.stdout.readline() == "ready\n"
        assert sg.mirror_gfs(mirror)[0] == 3
    finally:
        _, errors = child.communicate("\n", timeout=10)
    assert child.returncode == 0, errors


def test_snapshot_retries_transient_windows_rename(tmp_path, monkeypatch):
    import os

    state = tmp_path / "state"
    state.mkdir()
    (state / "goals.md").write_text("synthetic", encoding="utf-8")
    monkeypatch.setenv("ARTHA_STATE_BACKUP_DIR", str(tmp_path / "backups"))
    original = Path.rename
    failures = 0

    def transient(path, target):
        nonlocal failures
        if failures < 2 and path.name.startswith(".tmp-"):
            failures += 1
            raise PermissionError("synthetic transient Windows rename")
        return original(path, target)

    monkeypatch.setattr(Path, "rename", transient)
    if os.name == "nt":
        assert sg.snapshot(state)[0] == 0
        assert failures == 2
    else:
        with pytest.raises(PermissionError, match="Windows rename"):
            sg.snapshot(state)
        assert failures == 1
        assert not sg.list_snapshots()


def test_channel_updater_preserves_crlf_and_unknown_channel_fields(
    tmp_path, monkeypatch
):
    state = tmp_path / "state"
    state.mkdir()
    health = state / "health-check.md"
    original = (
        "---\r\nschema_version: '1.1'\r\n---\r\n"
        "## Channel Health (Structured)\r\n"
        "```yaml\r\n"
        "channel_health:\r\n"
        "  gmail:\r\n"
        "    last_check: \"old\"\r\n"
        "    healthy: false\r\n"
        "    owner_note: keep\r\n"
        "```\r\n"
    )
    health.write_bytes(original.encode("utf-8"))
    monkeypatch.setattr(hcu, "STATE_DIR", state)

    hcu.update_channel_health_md("gmail", True, last_push="now")

    result = health.read_bytes()
    assert b"\n" not in result.replace(b"\r\n", b"")
    text = result.decode("utf-8")
    assert "owner_note: keep" in text
    assert 'last_push: "now"' in text
    assert text.count("gmail:") == 1


def test_channel_updater_migrates_frontmatter_and_halts_on_duplicate(
    tmp_path, monkeypatch
):
    state = tmp_path / "state"
    state.mkdir()
    health = state / "health-check.md"
    health.write_text("---\ncustom: keep\n---\nbody\n", encoding="utf-8")
    monkeypatch.setattr(hcu, "STATE_DIR", state)
    hcu.update_channel_health_md("gmail", False)
    text = health.read_text(encoding="utf-8")
    assert "domain: health-check" in text
    assert "last_updated:" in text

    health.write_text(
        "---\ndomain: health-check\ndomain: duplicate\n---\nbody\n",
        encoding="utf-8",
    )
    hcu.update_channel_health_md("gmail", True)
    assert "domain: duplicate" in health.read_text(encoding="utf-8")

    health.write_text("---oops\n", encoding="utf-8")
    hcu.update_channel_health_md("gmail", True)
    assert health.read_text(encoding="utf-8") == "---oops\n"

    health.write_text(
        "---\ndomain: health-check\nlast_updated: x\nschema_version: '1.1'\n---\n"
        "## Channel Health (Structured)\n```yaml\nchannel_health:\n"
        "  gmail:\n    healthy: false\n"
        "  slack:\n    healthy: true\n```\n",
        encoding="utf-8",
    )
    hcu.update_channel_health_md("gmail", True)
    assert "slack:" in health.read_text(encoding="utf-8")


@pytest.mark.parametrize(
    "raw",
    [
        "- id: one\n  id: two\n",
        "not-a-list: true\n",
        "- id: same\n- id: same\n",
    ],
)
def test_managed_history_rejects_unsafe_yaml(tmp_path, raw):
    history = tmp_path / "runs.yaml"
    history.write_text(raw, encoding="utf-8")
    with pytest.raises(ValueError, match="YAML key|not a list|duplicate run"):
        hcw._load_catch_up_runs(history)

    empty = tmp_path / "empty.yaml"
    empty.write_text("", encoding="utf-8")
    assert hcw._load_catch_up_runs(empty) == []
    with pytest.raises(ValueError, match="unsupported list shape"):
        hcw._yaml_blocks("- scalar\n")


def test_managed_history_refuses_comments_and_failed_publication(
    tmp_path, monkeypatch
):
    history = tmp_path / "runs.yaml"
    history.write_text("- id: run-a\n  status: pending # keep this\n", encoding="utf-8")
    monkeypatch.setattr(hcw, "CATCH_UP_RUNS_FILE", history)
    with pytest.raises(ValueError, match="comments"):
        hcw._upsert_managed_run({"id": "run-a", "status": "completed"})

    history.write_text("- id: run-a\n  status: pending\n", encoding="utf-8")
    from lib import state_writer

    monkeypatch.setattr(
        state_writer,
        "write_atomic",
        lambda *_args, **_kwargs: SimpleNamespace(success=False),
    )
    with pytest.raises(hcw.ManagedProjectionUncertain, match="could not be committed"):
        hcw._upsert_managed_run({"id": "run-a", "status": "completed"})


def test_managed_history_conflict_and_refusal_paths(tmp_path, monkeypatch):
    from lib import sync_conflicts
    from lib import state_writer

    history = tmp_path / "runs.yaml"
    history.write_text("- id: run-a\n  status: pending\n", encoding="utf-8")
    monkeypatch.setattr(hcw, "CATCH_UP_RUNS_FILE", history)
    monkeypatch.setattr(sync_conflicts, "find_conflicts", lambda _path: [history])
    with pytest.raises(RuntimeError, match="conflict copy"):
        hcw._upsert_managed_run({"id": "run-a"})

    conflict = iter([[], [history]])
    monkeypatch.setattr(
        sync_conflicts,
        "find_conflicts",
        lambda _path: next(conflict),
    )
    with pytest.raises(RuntimeError, match="appeared after"):
        hcw._upsert_managed_run({"id": "run-a", "status": "completed"})

    monkeypatch.setattr(sync_conflicts, "find_conflicts", lambda _path: [])
    monkeypatch.setattr(
        state_writer,
        "write_atomic",
        lambda *_args, **_kwargs: SimpleNamespace(success=False),
    )
    with pytest.raises(hcw.ManagedProjectionUncertain, match="could not be committed"):
        hcw._upsert_managed_run({"id": "run-a", "status": "pending"})


def test_history_rotation_refuses_commented_oldest(tmp_path, monkeypatch):
    history = tmp_path / "runs.yaml"
    rows = "".join(
        f"- id: run-{index}\n  status: completed"
        + (" # keep\n" if index == 0 else "\n")
        for index in range(100)
    )
    history.write_text(rows, encoding="utf-8")
    monkeypatch.setattr(hcw, "CATCH_UP_RUNS_FILE", history)
    with pytest.raises(ValueError, match="comments"):
        hcw._upsert_managed_run({"id": "run-100", "status": "pending"})


def test_managed_history_same_row_is_noop(tmp_path, monkeypatch):
    history = tmp_path / "runs.yaml"
    history.write_text("- id: run-a\n  status: pending\n", encoding="utf-8")
    monkeypatch.setattr(hcw, "CATCH_UP_RUNS_FILE", history)
    hcw._upsert_managed_run({"id": "run-a", "status": "pending"})
    assert history.read_text(encoding="utf-8").startswith("- id:")


def test_managed_history_rotates_oldest_row_without_global_header_loss(
    tmp_path, monkeypatch
):
    history = tmp_path / "runs.yaml"
    rows = "".join(
        f"- id: run-{index}\n  status: completed\n" for index in range(100)
    )
    history.write_text("# retained header\n---\n" + rows, encoding="utf-8")
    monkeypatch.setattr(hcw, "CATCH_UP_RUNS_FILE", history)

    hcw._upsert_managed_run({"id": "run-100", "status": "pending"})

    retained = hcw._load_catch_up_runs(history)
    rendered = history.read_text(encoding="utf-8")
    assert len(retained) == 100
    assert retained[0]["id"] == "run-1"
    assert retained[-1]["id"] == "run-100"
    assert rendered.startswith("# retained header\n")


def test_frontmatter_removal_rejects_ambiguous_health(tmp_path):
    with pytest.raises(ValueError, match="no frontmatter"):
        hcw._remove_frontmatter_fields("body", {"pending_id"})
    with pytest.raises(Exception, match="duplicate"):
        hcw._remove_frontmatter_fields(
            "---\npending_id: a\npending_id: b\n---\n",
            {"pending_id"},
        )


def test_managed_health_snapshot_supports_creation_and_refuses_bad_shape(
    tmp_path, monkeypatch
):
    monkeypatch.setattr(hcw, "HEALTH_CHECK_FILE", tmp_path / "missing.md")
    content, _token, fields = hcw._managed_health_snapshot()
    assert "last_catch_up" in content
    assert fields == {"last_catch_up": "never", "catch_up_count": "0"}

    bad = tmp_path / "bad.md"
    bad.write_text("no-frontmatter", encoding="utf-8")
    monkeypatch.setattr(hcw, "HEALTH_CHECK_FILE", bad)
    with pytest.raises(ValueError, match="no frontmatter"):
        hcw._managed_health_snapshot()


def test_managed_health_write_returns_distinct_refusal_codes(tmp_path, monkeypatch):
    from lib import state_writer

    health, _coverage = _managed_files(tmp_path, monkeypatch)
    original_write = state_writer.write
    monkeypatch.setattr(
        state_writer,
        "write",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(
            state_writer.StateWriteConflict("changed")
        ),
    )
    assert hcw._write_managed_health("---\n---\n", object()) == 20
    monkeypatch.setattr(state_writer, "write", original_write)
    token = state_writer.read_versioned(health)[1]

    def failed_directory_sync(_path):
        raise OSError("synthetic post-replace failure")

    monkeypatch.setattr(state_writer, "_fsync_directory", failed_directory_sync)
    proposed = health.read_text(encoding="utf-8").replace(
        "custom: keep", "custom: changed\ndomain: health-check\nlast_updated: 2030-01-01"
    )
    assert hcw._write_managed_health(proposed, token) == 30


def test_managed_health_write_records_guarded_refusal(tmp_path, monkeypatch):
    from lib import state_writer

    recorded = []
    monkeypatch.setattr(
        "lib.write_refusals.record_refusal",
        lambda target, reason, **_kwargs: recorded.append((target, reason)),
    )
    monkeypatch.setattr(
        state_writer,
        "write",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(
            state_writer.StateWriteConflict("changed")
        ),
    )
    assert hcw._write_managed_health(
        "---\n---\n", object(), refusal_fenced=True
    ) == 20
    assert recorded

    monkeypatch.setattr(
        state_writer,
        "write",
        lambda *_args, **_kwargs: SimpleNamespace(
            success=False, uncertain=False, middleware_log=[]
        ),
    )
    with pytest.raises(RuntimeError, match="managed health write refused"):
        hcw._write_managed_health("---\n---\n", object(), refusal_fenced=True)
    assert len(recorded) == 2


def test_skill_projection_parser_and_writer_edges(tmp_path, monkeypatch):
    monkeypatch.setattr(hcw, "CONFIG_DIR", tmp_path)
    assert not hcw._update_skill_in_config("missing", "enabled", "false")
    config = tmp_path / "skills.yaml"
    config.write_text(
        "skills:\n  synthetic:\n    enabled: true\n    cadence: every_run\n  next:\n    enabled: true\n",
        encoding="utf-8",
    )
    assert hcw._update_skill_in_config(
        "synthetic", "enabled", "false", "held"
    )
    assert "enabled: false  # held" in config.read_text(encoding="utf-8")


def test_skill_disable_records_audit_and_missing_config_is_noop(
    tmp_path, monkeypatch
):
    monkeypatch.setattr(hcw, "CONFIG_DIR", tmp_path / "missing")
    monkeypatch.setattr(
        hcw,
        "audit_log_path",
        lambda _root: tmp_path / "audit.md",
    )
    assert not hcw.disable_skill("synthetic")

    config_dir = tmp_path / "config"
    config_dir.mkdir()
    (config_dir / "skills.yaml").write_text(
        "skills:\n  synthetic:\n    enabled: true\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(hcw, "CONFIG_DIR", config_dir)
    assert hcw.disable_skill("synthetic")
    assert "skill_disabled" in (tmp_path / "audit.md").read_text(encoding="utf-8")


def test_history_blocks_and_managed_health_reject_unreadable_bytes(
    tmp_path, monkeypatch
):
    monkeypatch.setattr(
        hcw, "CATCH_UP_RUNS_FILE", tmp_path / "missing-runs.yaml"
    )
    assert hcw._yaml_blocks("") == ([], [])
    history = tmp_path / "runs.yaml"
    history.write_bytes(b"\xff")
    monkeypatch.setattr(hcw, "CATCH_UP_RUNS_FILE", history)
    with pytest.raises(UnicodeDecodeError):
        hcw._parse_managed_history_bytes(history.read_bytes())

    health = tmp_path / "health.md"
    health.write_text("body without frontmatter", encoding="utf-8")
    monkeypatch.setattr(hcw, "HEALTH_CHECK_FILE", health)
    with pytest.raises(ValueError, match="frontmatter"):
        hcw._managed_health_snapshot()


def test_managed_history_real_refusal_and_revision_paths(
    tmp_path, monkeypatch
):
    history = tmp_path / "runs.yaml"
    monkeypatch.setattr(hcw, "CATCH_UP_RUNS_FILE", history)
    history.write_bytes(b"\xff")
    with pytest.raises(ValueError, match="valid UTF-8"):
        hcw._upsert_managed_run({"id": "run"})

    history.write_text(
        "- id: run\n  status: pending\n"
        "  note: retained # authored comment\n",
        encoding="utf-8",
    )
    with pytest.raises(ValueError, match="comments"):
        hcw._upsert_managed_run({"id": "run", "status": "completed"})

    original = history.read_bytes()
    history.write_text("- id: changed\n", encoding="utf-8")
    with pytest.raises(RuntimeError, match="changed"):
        hcw._upsert_managed_run(
            {"id": "run", "status": "completed"},
            expected_bytes=original,
        )

    history.write_text("- id: run\n  status: pending\n", encoding="utf-8")
    (tmp_path / "runs-conflict.yaml").write_text(
        "- id: foreign\n", encoding="utf-8"
    )
    with pytest.raises(RuntimeError, match="conflict"):
        hcw._upsert_managed_run({"id": "run", "status": "completed"})


def test_managed_refusal_survives_unavailable_marker(
    tmp_path, monkeypatch
):
    monkeypatch.setattr(
        "lib.write_refusals.record_refusal",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(OSError("marker")),
    )
    hcw._managed_refusal(tmp_path / "target", "synthetic")


def test_drill_refuses_changed_or_missing_required_members(tmp_path, monkeypatch):
    state = tmp_path / "state"
    state.mkdir()
    (state / "goals.md").write_text("protected\n", encoding="utf-8")
    monkeypatch.setenv("ARTHA_STATE_BACKUP_DIR", str(tmp_path / "private-backups"))
    assert sg.snapshot(state)[0] == 0
    (state / "goals.md").write_text("changed\n", encoding="utf-8")

    code, message = sg.drill(state, decrypt=False)

    assert code == 1
    assert "changed required" in message
    assert "goals.md" in message


def test_drill_scratch_is_cleaned_beneath_private_backup_root(tmp_path, monkeypatch):
    state = tmp_path / "state"
    state.mkdir()
    (state / "goals.md").write_text("protected\n", encoding="utf-8")
    root = tmp_path / "private-backups"
    monkeypatch.setenv("ARTHA_STATE_BACKUP_DIR", str(root))
    assert sg.snapshot(state)[0] == 0
    assert sg.drill(state, decrypt=False)[0] == 0
    assert not any(path.name.startswith("drill-") for path in root.rglob("*"))


def test_snapshot_rotation_failure_is_reported_without_losing_new_copy(
    tmp_path, monkeypatch
):
    state = tmp_path / "state"
    state.mkdir()
    (state / "goals.md").write_text("protected", encoding="utf-8")
    root = tmp_path / "backups"
    root.mkdir()
    monkeypatch.setattr(sg, "KEEP_SNAPSHOTS", 1)
    assert sg._snapshot_locked(state, root, force=False)[0] == 0
    real_rmtree = sg.shutil.rmtree

    def fail_old(path, *args, **kwargs):
        if Path(path).name.startswith(".tmp-"):
            return real_rmtree(path, *args, **kwargs)
        raise OSError("rotation held")

    monkeypatch.setattr(sg.shutil, "rmtree", fail_old)
    (state / "goals.md").write_text("protected changed", encoding="utf-8")
    assert sg._snapshot_locked(state, root, force=False)[0] == 0
    assert len(sg.list_snapshots(root)) == 2


def test_history_upsert_refuses_stale_revision_and_records_refusal(
    tmp_path, monkeypatch
):
    history = tmp_path / "catch_up_runs.yaml"
    history.write_text("- id: run-a\n  status: pending\n", encoding="utf-8")
    monkeypatch.setattr(hcw, "CATCH_UP_RUNS_FILE", history)
    recorded = []
    monkeypatch.setattr(
        "lib.write_refusals.record_refusal",
        lambda target, reason, **_kwargs: recorded.append((target, reason)),
    )
    expected = hcw._history_revision(history)

    with pytest.raises(RuntimeError, match="changed"):
        hcw._upsert_managed_run(
            {"id": "run-a", "status": "completed"},
            expected_revision="stale",
        )
    assert expected and recorded


def test_standalone_drill_never_copies_combined_snapshot_work(
    tmp_path, monkeypatch
):
    state = tmp_path / "state"
    held = state / "work"
    held.mkdir(parents=True)
    (state / "goals.md").write_text("protected\n", encoding="utf-8")
    (held / "held.md").write_text("never copy\n", encoding="utf-8")
    monkeypatch.setenv("ARTHA_STATE_BACKUP_DIR", str(tmp_path / "backups"))
    assert sg.snapshot(state)[0] == 0
    snapshot = sg.list_snapshots()[-1]
    assert (snapshot / "work" / "held.md").is_file()
    original_copy = sg.shutil.copy2

    def guarded_copy(source, destination, *args, **kwargs):
        if Path(source).resolve().is_relative_to((snapshot / "work").resolve()):
            raise AssertionError("held Work member copied")
        return original_copy(source, destination, *args, **kwargs)

    monkeypatch.setattr(sg.shutil, "copy2", guarded_copy)
    assert sg.drill(state, decrypt=False)[0] == 0
    assert not any(
        ".drill" in str(path) and "held.md" in str(path)
        for path in (tmp_path / "backups").rglob("*")
    )


def test_restore_refuses_approved_members_missing_from_snapshot(
    tmp_path, monkeypatch
):
    state = tmp_path / "state"
    state.mkdir()
    (state / "goals.md").write_text("protected\n", encoding="utf-8")
    monkeypatch.setenv("ARTHA_STATE_BACKUP_DIR", str(tmp_path / "backups"))
    assert sg.snapshot(state)[0] == 0
    code, message = sg.restore(
        tmp_path / "restore",
        snapshot_name=sg.list_snapshots()[-1].name,
        approved_members={"missing.md"},
    )
    assert code == 1 and "approved inventory" in message


def test_state_guard_check_cli_accepts_stale_policy_options(
    tmp_path, monkeypatch
):
    state = tmp_path / "state"
    state.mkdir()
    (state / "goals.md").write_text("protected\n", encoding="utf-8")
    monkeypatch.setattr(sg, "STATE_DIR", state)
    monkeypatch.setenv("ARTHA_STATE_BACKUP_DIR", str(tmp_path / "backups"))
    repo = tmp_path / "repo"
    (repo / "backups").mkdir(parents=True)
    monkeypatch.setattr(sg, "ARTHA_DIR", repo)
    assert sg.main(["check", "--max-age-hours", "1", "--snapshot-if-stale"]) == 0
    assert sg.main(["restore"]) == 2
    assert sg.main(["drill", "--no-decrypt"]) == 0
    assert sg.main(["mirror-gfs"]) == 0


def test_standalone_drill_rejects_new_required_business_file(
    tmp_path, monkeypatch
):
    state = tmp_path / "state"
    state.mkdir()
    (state / "goals.md").write_text("protected\n", encoding="utf-8")
    held = state / "work"
    held.mkdir()
    (held / "held.md").write_text("held\n", encoding="utf-8")
    monkeypatch.setenv("ARTHA_STATE_BACKUP_DIR", str(tmp_path / "backups"))
    assert sg.snapshot(state)[0] == 0
    (state / "new-goal.md").write_text("new required business data\n", encoding="utf-8")
    assert sg.drill(state, decrypt=False)[0] == 1


def test_standalone_drill_file_enumeration_fails_closed_on_missing_and_stat_error(
    tmp_path, monkeypatch
):
    assert sg._standalone_drill_files(tmp_path / "missing") == []
    state = tmp_path / "state"
    state.mkdir()
    unreadable = state / "unreadable.md"
    unreadable.write_text("body", encoding="utf-8")
    original_stat = Path.stat

    def failing_stat(path, *args, **kwargs):
        if Path(path) == unreadable:
            raise OSError("synthetic stat failure")
        return original_stat(path, *args, **kwargs)

    monkeypatch.setattr(Path, "stat", failing_stat)
    assert sg._standalone_drill_files(state) == []


def test_managed_history_rejects_parallel_layout_and_comments(
    tmp_path, monkeypatch
):
    history = tmp_path / "catch_up_runs.yaml"
    monkeypatch.setattr(hcw, "CATCH_UP_RUNS_FILE", history)
    raw = "# state/catch_up_runs.yaml\n- id: existing # keep\n  status: pending\n"
    history.write_text(raw, encoding="utf-8")
    with pytest.raises(ValueError, match="comments"):
        hcw._upsert_managed_run(
            {"id": "existing", "status": "completed"},
            expected_revision=hashlib.sha256(history.read_bytes()).hexdigest(),
            expected_bytes=history.read_bytes(),
        )

    invalid = "- id: unrelated\n  status: pending\ntrailing: layout\n"
    history.write_text(invalid, encoding="utf-8")
    with pytest.raises(yaml.YAMLError):
        hcw._upsert_managed_run(
            {"id": "new", "status": "pending"},
            expected_revision=hashlib.sha256(history.read_bytes()).hexdigest(),
            expected_bytes=history.read_bytes(),
        )


def test_standalone_drill_reports_undecryptable_age_payload(
    tmp_path, monkeypatch
):
    state = tmp_path / "state"
    state.mkdir()
    (state / "secret.md.age").write_bytes(b"not an age payload")
    monkeypatch.setenv("ARTHA_STATE_BACKUP_DIR", str(tmp_path / "backups"))
    assert sg.snapshot(state)[0] == 0
    code, message = sg.drill(state, decrypt=True)
    assert code == 1 and "RESTORE DRILL FAILED" in message


def test_mirror_refuses_missing_source_catalog(
    tmp_path, monkeypatch
):
    monkeypatch.setattr(sg, "ARTHA_DIR", tmp_path / "missing-repo")
    assert sg.mirror_gfs(tmp_path / "mirror")[0] == 1


def test_decrypt_probe_fail_closed_and_accepts_plain_frontmatter(
    tmp_path, monkeypatch
):
    target = tmp_path / "goals.md.age"
    target.write_bytes(b"cipher")
    import os
    import sys
    from types import SimpleNamespace

    decrypt = tmp_path / "decrypt.py"
    decrypt.write_text(
        "import pathlib, sys\n"
        "sys.stdout.buffer.write(pathlib.Path(sys.argv[-1]).read_bytes())\n",
        encoding="utf-8",
    )
    if os.name == "nt":
        age = tmp_path / "decrypt.cmd"
        age.write_text(
            f'@"{sys.executable}" "{decrypt}" %*\n', encoding="utf-8",
        )
    else:
        age = tmp_path / "decrypt"
        age.write_text(
            f'#!{sys.executable}\nimport runpy\nrunpy.run_path({str(decrypt)!r})\n',
            encoding="utf-8",
        )
        age.chmod(0o700)
    monkeypatch.setitem(
        sys.modules,
        "foundation",
        SimpleNamespace(get_private_key=lambda: "key", get_age_bin=lambda: str(age)),
    )
    decrypt.write_text("raise SystemExit(1)\n", encoding="utf-8")
    assert sg._decrypt_ok(target)[0] is False
    decrypt.write_text(
        "import pathlib, sys\n"
        "sys.stdout.buffer.write(pathlib.Path(sys.argv[-1]).read_bytes())\n",
        encoding="utf-8",
    )
    target.write_bytes(b"not-frontmatter")
    assert sg._decrypt_ok(target)[0] is False
    target.write_bytes(b"---\n")
    assert sg._decrypt_ok(target)[0] is True

    monkeypatch.setitem(sys.modules, "foundation", None)
    assert sg._decrypt_ok(target)[0] is False


def test_verify_without_snapshot_fails_loudly(tmp_path, monkeypatch):
    monkeypatch.setenv("ARTHA_STATE_BACKUP_DIR", str(tmp_path / "empty"))
    assert sg.verify(decrypt=False)[0] == 1


def test_history_snapshot_hashes_and_parses_same_bytes(tmp_path, monkeypatch):
    history = tmp_path / "catch_up_runs.yaml"
    history.write_text("- id: run-a\n  status: pending\n", encoding="utf-8")
    monkeypatch.setattr(hcw, "CATCH_UP_RUNS_FILE", history)
    raw = history.read_bytes()
    hcw._upsert_managed_run(
        {"id": "run-a", "status": "completed"},
        expected_revision=hashlib.sha256(raw).hexdigest(),
        expected_bytes=raw,
    )
    assert hcw._load_catch_up_runs(history)[0]["status"] == "completed"

    original = history.read_bytes()
    history.write_text("- id: foreign\n", encoding="utf-8")
    with pytest.raises(RuntimeError, match="changed"):
        hcw._upsert_managed_run(
            {"id": "run-a", "status": "pending"},
            expected_bytes=original,
        )

    raw = history.read_bytes()
    from lib import state_writer

    original_atomic = state_writer.write_atomic

    def racing_write(*_args, **_kwargs):
        return original_atomic(history, "- id: foreign\n", durable=True)

    monkeypatch.setattr(state_writer, "write_atomic", racing_write)
    with pytest.raises(hcw.ManagedProjectionUncertain, match="could not be committed"):
        hcw._upsert_managed_run(
            {"id": "run-a", "status": "pending"},
            expected_revision=hashlib.sha256(raw).hexdigest(),
            expected_bytes=raw,
        )


def test_history_sync_edit_immediately_before_replace_is_refused(
    tmp_path, monkeypatch
):
    history = tmp_path / "runs.yaml"
    history.write_text("- id: run-a\n  status: pending\n", encoding="utf-8")
    monkeypatch.setattr(hcw, "CATCH_UP_RUNS_FILE", history)
    from lib import state_writer

    raw = history.read_bytes()
    original = state_writer.write_atomic

    def racing_write(path, content, **kwargs):
        verifier = kwargs.get("verify_before_replace")
        history.write_text("- id: foreign\n", encoding="utf-8")
        try:
            verifier()
        except Exception:
            return SimpleNamespace(success=False)
        return original(path, content, **kwargs)

    monkeypatch.setattr(state_writer, "write_atomic", racing_write)
    with pytest.raises(hcw.ManagedProjectionUncertain):
        hcw._upsert_managed_run(
            {"id": "run-a", "status": "completed"},
            expected_bytes=raw,
            expected_revision=hashlib.sha256(raw).hexdigest(),
        )
    assert history.read_text(encoding="utf-8").startswith("- id: foreign")


def test_held_work_root_is_never_opened_or_discovered(tmp_path, monkeypatch):
    state = tmp_path / "state"
    held = state / "work"
    held.mkdir(parents=True)
    (held / "secret.md").write_text("synthetic-held", encoding="utf-8")
    (state / "goals.md").write_text("protected", encoding="utf-8")
    import backup
    monkeypatch.setattr(backup, "load_backup_registry", lambda **_kwargs: [{
        "name": "goals", "source_type": "state_plain",
        "source_path": state / "goals.md", "restore_path": "state/goals.md",
    }])

    original_open = Path.open

    def guarded_open(path, *args, **kwargs):
        if Path(path).resolve().is_relative_to(held.resolve()):
            raise AssertionError("held Work root opened")
        return original_open(path, *args, **kwargs)

    monkeypatch.setattr(Path, "open", guarded_open)
    monkeypatch.setenv("ARTHA_STATE_BACKUP_DIR", str(tmp_path / "backups"))
    assert sg.snapshot(
        state, scope=sg.PERSONAL_SCOPE, work_allowed=False,
    )[0] == 0


def test_restore_requires_all_explicit_work_authorizers(tmp_path, monkeypatch):
    state = tmp_path / "state"
    (state / "work").mkdir(parents=True)
    (state / "goals.md").write_text("protected", encoding="utf-8")
    (state / "work" / "held.md").write_text("held", encoding="utf-8")
    monkeypatch.setenv("ARTHA_STATE_BACKUP_DIR", str(tmp_path / "backups"))
    assert sg.snapshot(state)[0] == 0
    denied = tmp_path / "denied"
    code, message = sg.restore(denied)
    assert code == 1 and "Work recovery" in message
    assert not (denied / "work" / "held.md").exists()

    code, _message = sg.restore(
        tmp_path / "authorized",
        approved_members={"work/held.md"},
        work_allowed=True,
        scope=sg.COMBINED_SCOPE,
    )
    assert code == 0
    assert (tmp_path / "authorized" / "work" / "held.md").read_text() == "held"


def test_manifest_and_restore_reject_drive_and_resolved_escape(
    tmp_path, monkeypatch
):
    state = tmp_path / "state"
    state.mkdir()
    (state / "goals.md").write_text("protected", encoding="utf-8")
    monkeypatch.setenv("ARTHA_STATE_BACKUP_DIR", str(tmp_path / "backups"))
    assert sg.snapshot(state)[0] == 0
    snapshot = sg.list_snapshots()[-1]
    with pytest.raises(ValueError, match="unsafe"):
        sg._manifest_member(snapshot, "C:payload.md")


def test_restore_rejects_resolved_destination_escape(tmp_path, monkeypatch):
    state = tmp_path / "state"
    state.mkdir()
    (state / "goals.md").write_text("protected", encoding="utf-8")
    monkeypatch.setenv("ARTHA_STATE_BACKUP_DIR", str(tmp_path / "backups"))
    assert sg.snapshot(state)[0] == 0
    destination = tmp_path / "restored"
    outside = tmp_path / "outside" / "goals.md"
    original_resolve = Path.resolve

    def escaped_resolve(path, *args, **kwargs):
        if Path(path) == destination / "goals.md":
            return outside.resolve()
        return original_resolve(path, *args, **kwargs)

    monkeypatch.setattr(Path, "resolve", escaped_resolve)
    code, message = sg.restore(destination)
    assert code == 1 and "escapes" in message
    assert not (destination / "goals.md").exists()
