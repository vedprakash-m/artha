"""S4 ownership and per-file settlement regressions."""
from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

import backup
import checkpoint
import handoff
import state_guard
from lib import catchup


def _run(run_id: str, host: str) -> dict:
    return {
        "schema": 2, "run_id": run_id, "host": host,
        "started_utc": "2030-01-01T00:00:00Z", "local_date": "2030-01-01",
        "timezone": "UTC", "fetch_end_utc": "2030-01-01T00:00:00Z",
        "start_digests": {}, "start_refs": {}, "writes": {}, "connectors": {},
        "warnings": [],
    }


def _workspace(tmp_path, monkeypatch):
    root = tmp_path / "repo"
    state = root / "state"
    state.mkdir(parents=True)
    (root / "config").mkdir()
    (root / "config" / "state_registry.yaml").write_text(
        "state_files:\n  - path: state/finance.md.age\n", encoding="utf-8")
    local = tmp_path / "local"
    monkeypatch.setenv("ARTHA_LOCAL_DIR", str(local))
    monkeypatch.setenv("ARTHA_STATE_BACKUP_DIR", str(tmp_path / "backups"))
    monkeypatch.setattr(handoff, "_PROJECT_ROOT", root)
    monkeypatch.setattr(catchup, "_root", lambda: root)
    return root, state, local


def _open(run_id, host):
    checkpoint.open_run(_run(run_id, host))
    handoff.mark_pending(run_id, host)


@pytest.mark.parametrize("remove_marker", [False, True])
def test_late_owner_is_refused_after_replacement_and_seal(tmp_path, monkeypatch, remove_marker):
    root, _, _ = _workspace(tmp_path, monkeypatch)
    monkeypatch.setattr(handoff, "host_id", lambda: "HOST-A")
    _open("run-a", "HOST-A")
    checkpoint.close_run("run-a")
    monkeypatch.setattr(handoff, "host_id", lambda: "HOST-B")
    _open("run-b", "HOST-B")
    handoff.seal_final(_run("run-b", "HOST-B"))
    backup._recheck_ownership("run-b")
    checkpoint.close_run("run-b")
    assert handoff.pending_owner() is None
    if remove_marker:
        (root / "state" / ".handoff.json").unlink()

    monkeypatch.setattr(handoff, "host_id", lambda: "HOST-A")
    checkpoint.open_run(_run("run-a", "HOST-A"))
    expected = ValueError if remove_marker else checkpoint.PipelineCheckpointConflict
    with pytest.raises(expected, match="no matching pending marker" if remove_marker else "newer"):
        checkpoint.require_current("run-a")
    with pytest.raises(ValueError, match="no matching pending marker" if remove_marker else "newer"):
        handoff.require_owner("run-a")
    with pytest.raises((RuntimeError, ValueError), match="no matching pending marker" if remove_marker else "newer"):
        backup._recheck_ownership("run-a")


def test_missing_marker_and_wrong_host_refuse_active_effects(tmp_path, monkeypatch):
    root, _, _ = _workspace(tmp_path, monkeypatch)
    monkeypatch.setattr(handoff, "host_id", lambda: "HOST-A")
    checkpoint.open_run(_run("run-a", "HOST-A"))
    with pytest.raises(ValueError, match="no matching pending marker"):
        handoff.require_owner("run-a")
    handoff.mark_pending("run-a", "HOST-A")
    monkeypatch.setattr(handoff, "host_id", lambda: "HOST-B")
    with pytest.raises(ValueError, match="another laptop"):
        handoff.require_owner("run-a")
    assert (root / "state" / ".handoff.json").is_file()


def test_real_finish_command_refuses_late_run(tmp_path, monkeypatch):
    root, _, local = _workspace(tmp_path, monkeypatch)
    monkeypatch.setattr(handoff, "host_id", lambda: "HOST-B")
    _open("run-b", "HOST-B")
    handoff.seal_final(_run("run-b", "HOST-B"))
    checkpoint.close_run("run-b")
    monkeypatch.setattr(handoff, "host_id", lambda: "HOST-A")
    checkpoint.open_run(_run("run-a", "HOST-A"))
    draft = local / "catchup" / "run-a" / "draft.md"
    draft.parent.mkdir(parents=True)
    draft.write_text("Synthetic.\n", encoding="utf-8")
    code = (
        "import socket,sys; from pathlib import Path; import handoff,pipeline; "
        "handoff._PROJECT_ROOT=Path(sys.argv[1]); socket.gethostname=lambda:'HOST-A'; "
        "raise SystemExit(pipeline.main(['--catchup','finish','--run-id','run-a','--briefing',sys.argv[2]]))"
    )
    result = subprocess.run(
        [sys.executable, "-B", "-c", code, str(root), str(draft)],
        env={**os.environ, "PYTHONPATH": str(Path(handoff.__file__).parent)},
        capture_output=True, text=True, check=False,
    )
    assert result.returncode == 20, result.stderr
    assert json.loads(result.stdout)["outcome"] == "refused"


def test_settle_conflict_and_vault_error_hold_only_their_files(tmp_path, monkeypatch):
    _, state, _ = _workspace(tmp_path, monkeypatch)
    monkeypatch.setattr(handoff, "host_id", lambda: "HOST-A")
    _open("run-a", "HOST-A")
    good = state / "goals.md"
    good.write_bytes(b"saved")
    conflict = state / "memory.md"
    conflict.write_bytes(b"foreign")
    (state / "memory-HOST.md").write_bytes(b"conflict")
    encrypted = state / "finance.md.age"
    encrypted.write_bytes(b"not ciphertext")
    for name, intent in (("goals.md", b"saved"), ("memory.md", b"intended"),
                         ("finance.md.age", b"intended")):
        checkpoint.record_write("run-a", f"state/{name}", intent_sha=catchup._sha(intent),
                                before_sha="", result="intent")
    result = catchup.settle(run_id="run-a")
    assert result["outcome"] == "settled"
    assert "state/goals.md: saved" in result["message"]
    assert "state/memory.md: hold; restore this file" in result["message"]
    assert "state/finance.md.age: hold; restore this file" in result["message"]
    assert good.read_bytes() == b"saved"
    assert conflict.read_bytes() == b"foreign"
    assert encrypted.read_bytes() == b"not ciphertext"
    assert not checkpoint.current_run()


def test_mirror_and_snapshot_refuse_changed_run(tmp_path, monkeypatch):
    root, state, _ = _workspace(tmp_path, monkeypatch)
    monkeypatch.setattr(handoff, "host_id", lambda: "HOST-A")
    _open("run-a", "HOST-A")
    (state / "goals.md").write_bytes(b"synthetic")
    code, message = state_guard.snapshot(state, work_allowed=True, run_id="run-a")
    assert code == 0, message
    source = root / "backups"
    source.mkdir()
    (source / "manifest.json").write_text(json.dumps({"snapshots": {}}), encoding="utf-8")
    monkeypatch.setattr(state_guard, "ARTHA_DIR", root)
    checkpoint.close_run("run-a")
    monkeypatch.setattr(handoff, "host_id", lambda: "HOST-B")
    _open("run-b", "HOST-B")
    assert state_guard.mirror_gfs(tmp_path / "mirror", run_id="run-a")[0] == 1
    assert state_guard.snapshot(state, work_allowed=True, run_id="run-a")[0] == 1
    assert not (tmp_path / "mirror" / "manifest.json").exists()
