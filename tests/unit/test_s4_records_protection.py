
import backup
import handoff
import health_check_writer as health
import state_guard as guard


def _run(run_id="20261222-0805-abcd"):
    return {"schema": 2, "run_id": run_id, "host": "synthetic-host",
            "local_date": "2026-12-22", "fetch_end_utc": "2026-12-22T16:00:00Z",
            "archive": {"path": "briefings/2026-12-22.md", "sha": "a" * 64}}


def _health(tmp_path, monkeypatch):
    state = tmp_path / "state"
    state.mkdir()
    path = state / "health-check.md"
    path.write_text("---\ncatch_up_count: 0\n---\nbody\n")
    history = state / "catch_up_runs.yaml"
    monkeypatch.setattr(health, "STATE_DIR", state)
    monkeypatch.setattr(health, "HEALTH_CHECK_FILE", path)
    monkeypatch.setattr(health, "CATCH_UP_RUNS_FILE", history)
    monkeypatch.setattr(health, "_acquire_lock", lambda: True)
    monkeypatch.setattr(health, "_release_lock", lambda: None)
    from lib import state_writer
    def write(path, text, **kwargs):
        path.write_text(text)
        return type("Result", (), {"uncertain": False, "success": True})()
    monkeypatch.setattr(state_writer, "write", write)
    monkeypatch.setattr(state_writer, "read_versioned", lambda path: (path.read_text(), None))
    return state, path, history


def test_completed_history_and_health_are_idempotent(tmp_path, monkeypatch):
    _state, path, history = _health(tmp_path, monkeypatch)
    import checkpoint
    monkeypatch.setattr(checkpoint, "require_current", lambda run_id: None)
    run = _run()
    health.record_completed(run, {"gmail": run["fetch_end_utc"]}, False)
    before = path.read_bytes(), history.read_bytes()
    health.record_completed(run, {"gmail": run["fetch_end_utc"]}, False)
    assert before == (path.read_bytes(), history.read_bytes())
    row = health._load_catch_up_runs(history)[0]
    assert row["status"] == "completed" and row["fetched_through"] == {"gmail": run["fetch_end_utc"]}
    assert row["coverage_complete"] is False
    assert "catch_up_count: 1" in path.read_text()
    assert "pending_id" not in path.read_text()


def test_history_retry_finishes_health_without_losing_count(tmp_path, monkeypatch):
    _state, path, history = _health(tmp_path, monkeypatch)
    import checkpoint
    monkeypatch.setattr(checkpoint, "require_current", lambda run_id: None)
    first = _run("20261222-0800-aaaa")
    health.record_completed(first, {"gmail": first["fetch_end_utc"]}, True)
    second = _run("20261222-0805-bbbb")
    original = health._write_managed_health
    monkeypatch.setattr(health, "_write_managed_health", lambda *_args, **_kwargs: 30)
    import pytest
    with pytest.raises(RuntimeError):
        health.record_completed(second, {"gmail": second["fetch_end_utc"]}, True)
    monkeypatch.setattr(health, "_write_managed_health", original)
    health.record_completed(second, {"gmail": second["fetch_end_utc"]}, True)
    assert "catch_up_count: 2" in path.read_text()
    assert len(health._load_catch_up_runs(history)) == 2


def test_publication_order_refuses_old_identity_even_when_its_clock_is_newer(tmp_path, monkeypatch):
    _state, path, history = _health(tmp_path, monkeypatch)
    import checkpoint
    import pytest
    monkeypatch.setattr(checkpoint, "require_current", lambda run_id: None)
    first = _run("20261222-0800-aaaa")
    first["fetch_end_utc"] = "2099-01-01T00:00:00Z"
    health.record_completed(first, {}, True)
    second = _run("20261222-0805-bbbb")
    health.record_completed(second, {}, True)
    assert "catch_up_count: 2" in path.read_text()
    assert "completion_id: 20261222-0805-bbbb" in path.read_text()
    with pytest.raises(ValueError, match="newer Catch-up"):
        health.record_completed(first, {}, True)
    assert "completion_id: 20261222-0805-bbbb" in path.read_text()


def test_pending_handoff_marker_has_owner_and_is_sealed_last(tmp_path, monkeypatch):
    import checkpoint
    run = {**_run(), "started_utc": "2026-12-22T16:00:00Z", "timezone": "UTC",
           "start_digests": {}, "start_refs": {}, "writes": {}, "connectors": {}, "warnings": []}
    monkeypatch.setenv("ARTHA_LOCAL_DIR", str(tmp_path / "local"))
    monkeypatch.setattr(handoff, "_PROJECT_ROOT", tmp_path, raising=False)
    monkeypatch.setattr(handoff, "host_id", lambda: "synthetic-host")
    checkpoint.open_run(run)
    handoff.seal(tmp_path, owner_confirmed_sync=True, targets=[])
    handoff.mark_pending("20261222-0805-abcd", "synthetic-host")
    assert handoff.pending_owner() == {"run_id": "20261222-0805-abcd", "host": "synthetic-host"}
    assert handoff.seal_final(run) is None
    assert handoff.pending_owner() is None
    assert handoff.seal_final(run) is None
    assert handoff.pending_owner() is None


def test_drill_rejects_health_history_changes_but_excludes_handoff(tmp_path, monkeypatch):
    state = tmp_path / "state"
    state.mkdir()
    (state / "health-check.md").write_text("old")
    (state / "catch_up_runs.yaml").write_text("old")
    (state / ".handoff.json").write_text("old")
    monkeypatch.setenv("ARTHA_STATE_BACKUP_DIR", str(tmp_path / "backups"))
    assert guard.snapshot(state)[0] == 0
    (state / ".handoff.json").write_text("new")
    assert guard.drill(state, decrypt=False)[0] == 0
    (state / "health-check.md").write_text("new")
    assert guard.drill(state, decrypt=False)[0] == 1


def test_t6_protect_rechecks_same_day_and_keeps_warnings(tmp_path, monkeypatch):
    import checkpoint
    monkeypatch.setattr(checkpoint, "require_current", lambda run_id: None)
    monkeypatch.setattr(guard, "STATE_DIR", tmp_path / "state")
    monkeypatch.setattr(guard, "snapshot", lambda *args, **kwargs: (0, "snapshot ok"))
    monkeypatch.setattr(guard, "drill", lambda *args, **kwargs: (0, "drill ok"))
    monkeypatch.setattr(guard, "mirror_gfs", lambda: (1, "mirror failed"))
    monkeypatch.setattr(backup, "load_backup_registry", lambda **kwargs: [])
    monkeypatch.setattr(backup, "backup_snapshot", lambda *args, **kwargs: 0)
    result = guard.protect(_run())
    assert result == {"protected": True, "warnings": [{"kind": "gfs", "message": "GFS: snapshot failed"},
                                                       {"kind": "mirror", "message": "mirror failed"}]}


def test_t7_protect_snapshot_failure_blocks_but_gfs_failure_only_warns(tmp_path, monkeypatch):
    import checkpoint
    monkeypatch.setattr(checkpoint, "require_current", lambda run_id: None)
    monkeypatch.setattr(guard, "STATE_DIR", tmp_path / "state")
    monkeypatch.setattr(backup, "load_backup_registry", lambda **kwargs: [])
    monkeypatch.setattr(backup, "backup_snapshot", lambda *args, **kwargs: 0)
    monkeypatch.setattr(guard, "snapshot", lambda *args, **kwargs: (1, "snapshot failed"))
    calls = []
    monkeypatch.setattr(guard, "drill", lambda *args, **kwargs: calls.append("drill"))
    assert guard.protect(_run()) == {"protected": False, "reason": "snapshot failed",
                                     "warnings": [{"kind": "gfs", "message": "GFS: snapshot failed"},
                                                  "snapshot failed"]}
    assert not calls
