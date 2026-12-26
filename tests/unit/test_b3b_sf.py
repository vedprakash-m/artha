import json
import sqlite3
import time

import pytest

import action_queue
import calendar_writer
import email_classifier
import pipeline
from lib import connector_coverage as cc
from lib import local_paths
from tests.catchup_core.calendar_publication import publish_snapshot

ARTHA_TEST_OWNER = {"requirements": ["RA-01", "RA-08", "RA-09", "RA-16"]}


def _calendar_config():
    return {"connectors": {"google_calendar": {
        "enabled": True, "provider": "google",
        "fetch": {"handler": "connectors.google_calendar", "account": "owner@example.invalid",
                  "calendar_ids": ["calendar-owner"], "window_days": 1,
                  "window_start": "2030-01-01T00:00:00Z",
                  "purpose": "synthetic", "consent_revision": "single-request"},
        "retry": {"max_attempts": 0},
    }}}


def _confirmed(request, owner):
    return cc.NativeScopeDecision(True, request.account_ref, request.request_id, request.revision)


def test_rl4c_confirmed_calendar_publishes_adapter_window(tmp_path, monkeypatch, isolated_connector_registry):
    local = tmp_path / "local"
    monkeypatch.setenv("ARTHA_LOCAL_DIR", str(local))
    monkeypatch.setattr(pipeline, "_REPO_ROOT", tmp_path)
    cfg = _calendar_config()
    isolated_connector_registry.write_text(json.dumps(cfg), encoding="utf-8")
    monkeypatch.setattr(pipeline, "_effective_fetch_window",
                        lambda *_: ("2029-12-01T00:00:00Z", "2030-02-01T00:00:00Z", ""))
    monkeypatch.setattr(pipeline, "load_auth_context",
                        lambda *_: {"account_identity": "owner@example.invalid"})

    class Handler:
        def prepare_confirmed_session(self, *_args):
            return object()

        def fetch_confirmed(self, **_kwargs):
            yield {"id": "event", "source": "google_calendar", "calendar_id": "calendar-owner",
                   "title": "Synthetic", "start": "2030-01-02", "end": "2030-01-03",
                   "version": "2030-01-01T00:00:00Z", "status": "confirmed", "all_day": True}

    monkeypatch.setattr(pipeline, "_load_handler", lambda *_: Handler())
    from lib import connector_coverage
    monkeypatch.setattr(connector_coverage, "_native_scope_verifier", _confirmed)
    output = local / "pipeline_output.jsonl"
    assert pipeline.run_pipeline(cfg, since="2030-01-01T00:00:00Z", output_path=output,
                                 confirm_scope=True,
                                 owner_os_account="synthetic") == 0
    meta = json.loads(local_paths.pipeline_snapshot_meta_path(output).read_text())
    interval = meta["destination_receipts"]["snapshot"]["intervals"][0]
    assert (interval["window_start"], interval["window_end"]) == (
        "2030-01-01T00:00:00+00:00", "2030-01-02T00:00:00+00:00",
    )
    assert (meta["window_start"], meta["window_end"]) == (
        interval["window_start"], interval["window_end"],
    )
    assert local_paths.read_pipeline_snapshot(output, authorization_config=cfg)


def test_rl4c_reader_refuses_descriptor_window_different_from_active_surface(tmp_path, monkeypatch,
                                                                               isolated_connector_registry):
    local = tmp_path / "local"
    monkeypatch.setenv("ARTHA_LOCAL_DIR", str(local))
    cfg = {"connectors": {"gmail": {"enabled": True}}}
    output = local / "pipeline_output.jsonl"
    publish_snapshot(output, ['{"id":"mail","source":"gmail"}'], config=cfg,
                     connector_status={"gmail": "complete"}, record_connectors=["gmail"], bind=True)
    store = cc.CoverageStore()
    data = store.load()
    data["connectors"]["gmail"]["last_run"].update(
        window_start="2030-01-02T00:00:00Z", window_end="2030-01-03T00:00:00Z",
    )
    store._write(data)
    assert local_paths.read_pipeline_snapshot(output, authorization_config=cfg) is None
    assert local_paths.pipeline_snapshot_was_refused(output)


def test_rl13_tombstone_revival_inserts_exactly_once():
    key = b"0123456789abcdef"
    base = "# Calendar\n\n## Upcoming Events\n"
    event = {"id": "event", "source": "google_calendar", "calendar_id": "calendar-owner",
             "account": "owner@example.invalid", "grant_revision": "scope",
             "title": "Synthetic", "start": "2030-01-02", "end": "2030-01-03",
             "status": "confirmed", "all_day": True, "delta_position": 1}
    live, _ = calendar_writer.reconcile_records(base, [event], key)
    cancelled, _ = calendar_writer.reconcile_records(
        live, [{**event, "status": "cancelled", "delta_position": 2}], key,
    )
    revived, degraded = calendar_writer.reconcile_records(
        cancelled, [{**event, "title": "Revived", "delta_position": 3}], key,
    )
    assert degraded == 0
    assert revived.count("artha-calendar:managed") == 1
    assert revived.count("Revived") == 1


@pytest.mark.parametrize("target", ["ledger", "marker"])
def test_rl14_classifier_refuses_coverage_targets_before_write(tmp_path, monkeypatch,
                                                               isolated_connector_registry, target):
    local = tmp_path / "local"
    monkeypatch.setenv("ARTHA_LOCAL_DIR", str(local))
    cfg = {"connectors": {"gmail": {"enabled": True}}}
    output = local / "pipeline_output.jsonl"
    publish_snapshot(output, ['{"id":"mail","source":"gmail","subject":"x"}'], config=cfg,
                     connector_status={"gmail": "complete"}, record_connectors=["gmail"], bind=True)
    store = cc.CoverageStore()
    protected = store.path if target == "ledger" else store.run_record_path()
    before = protected.read_bytes()
    assert email_classifier.main(["--input", str(output), "--output", str(protected)]) == 3
    assert protected.read_bytes() == before


def test_rl9c_held_lock_expires_mid_initialization_without_schema_commit(tmp_path, monkeypatch):
    monkeypatch.setenv("ARTHA_LOCAL_DIR", str(tmp_path / "local"))
    db = tmp_path / "state" / "actions.db"
    db.parent.mkdir(parents=True)
    locker = sqlite3.connect(db)
    locker.execute("PRAGMA journal_mode=WAL")
    locker.execute("BEGIN IMMEDIATE")
    started = time.monotonic()
    try:
        with pytest.raises(TimeoutError, match="deadline expired"):
            action_queue.ActionQueue(tmp_path, deadline=started + 0.2)
        assert time.monotonic() - started < 1.0
    finally:
        locker.rollback()
        locker.close()
    with sqlite3.connect(db) as check:
        assert check.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall() == []


def test_rl9c_lock_message_without_sqlite_errorcode_is_recognized():
    error = sqlite3.OperationalError("database is locked")
    assert not getattr(error, "sqlite_errorcode", None)
    assert action_queue._sqlite_busy(error)


def test_rl9c_explicit_nonlock_error_code_overrides_lock_message():
    error = sqlite3.OperationalError("database is locked")
    error.sqlite_errorcode = sqlite3.SQLITE_ERROR
    assert not action_queue._sqlite_busy(error)


def test_rl9c_busy_schema_initialization_refuses_at_deadline(tmp_path, monkeypatch):
    database = tmp_path / "actions.db"
    locker = sqlite3.connect(database)
    locker.execute("PRAGMA journal_mode=WAL")
    locker.execute("BEGIN IMMEDIATE")
    conn = action_queue._open_db(database, deadline=time.monotonic() + 5)
    conn.deadline = time.monotonic() + .1
    try:
        with pytest.raises(TimeoutError, match="deadline expired"):
            conn.execute("BEGIN IMMEDIATE")
    finally:
        conn.close()
        locker.rollback()
        locker.close()


def test_rl9c_connection_refreshes_timeout_and_preserves_predeadline_errors(tmp_path):
    conn = action_queue._open_db(tmp_path / "actions.db", deadline=time.monotonic() + 10)
    try:
        with pytest.raises(sqlite3.OperationalError):
            conn.execute("SELECT missing FROM absent")
        conn.deadline = time.monotonic() - 1
        with pytest.raises(TimeoutError, match="deadline expired"):
            conn.execute("SELECT 1")
    finally:
        conn.close()
