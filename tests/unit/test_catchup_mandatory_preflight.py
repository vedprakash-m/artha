import json
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

import checkpoint
import handoff
import preflight
import state_guard
from lib import catchup


@pytest.fixture
def workspace(tmp_path, monkeypatch):
    root = tmp_path.resolve() / "repo"
    config = root / "config"
    config.mkdir(parents=True)
    state = root / "state"
    state.mkdir()
    for name in ("goals", "memory", "decisions"):
        (state / f"{name}.md").write_text(f"# {name.title()}\n", encoding="utf-8")
    profile = config / "user_profile.yaml"
    starter = Path(catchup.__file__).resolve().parents[2] / "config/user_profile.starter.yaml"
    profile.write_bytes(starter.read_bytes())
    (config / "guardrails.yaml").write_text(
        "output: [{name: device_suppress}]\ndevice_suppress:\n", encoding="utf-8",
    )
    (config / "domain_registry.yaml").write_text("domains: {}\n", encoding="utf-8")
    scripts = root / "scripts"
    scripts.mkdir()
    (scripts / "pii_guard.py").write_text("raise SystemExit(0)\n", encoding="utf-8")
    monkeypatch.setenv("ARTHA_LOCAL_DIR", str(root.parent / "local"))
    monkeypatch.setenv("ARTHA_STATE_BACKUP_DIR", str(root.parent / "backups"))
    monkeypatch.setattr(preflight, "ARTHA_DIR", str(root))
    monkeypatch.setattr(preflight, "SCRIPTS_DIR", str(scripts))
    monkeypatch.setattr(preflight, "STATE_DIR", str(state))
    monkeypatch.setattr(handoff, "_PROJECT_ROOT", root)
    monkeypatch.setattr(state_guard, "STATIC_RECOVERY_CURSOR_PATHS", ())
    monkeypatch.setattr(catchup, "_root", lambda: root)
    monkeypatch.setattr("catchup_core.vault.find_age_bin", lambda: "test-age")
    monkeypatch.setattr("foundation.get_private_key", lambda: "test-key")
    monkeypatch.setattr("profile_loader.get", lambda *args: "UTC")
    monkeypatch.setattr(catchup, "_preflight_writes", lambda: (None, False))
    monkeypatch.setattr(catchup, "_skills", lambda: None)
    monkeypatch.setattr(catchup, "_collect", lambda run: {"results": {}})
    monkeypatch.setattr(catchup, "_propose", lambda run: None)

    def unexpected_backup_check(*args, **kwargs):
        pytest.fail("The start gate must let the existing snapshot path decide backup readiness")

    monkeypatch.setattr(preflight, "check_state_backup", unexpected_backup_check)
    return root, profile


def test_fresh_start_without_backup_creates_first_snapshot(workspace):
    root, _ = workspace
    assert state_guard.list_snapshots() == []
    result = catchup.start()
    assert result["outcome"] == "ready", result
    assert checkpoint.current_run()["run_id"] == result["run_id"]
    assert state_guard.check(root / "state")[0] == 0


def test_stale_backup_does_not_block_start(workspace):
    root, _ = workspace
    state = root / "state"
    assert state_guard.snapshot(state, include_work=False)[0] == 0
    manifest = state_guard.list_snapshots()[-1] / "manifest.json"
    data = json.loads(manifest.read_text(encoding="utf-8"))
    data["created"] = (datetime.now(timezone.utc) - timedelta(days=30)).isoformat()
    manifest.write_text(json.dumps(data), encoding="utf-8")
    assert "NO STATE BACKUP SINCE" in state_guard.check(state)[1]
    result = catchup.start()
    assert result["outcome"] == "ready", result


def test_shrunk_backup_uses_head_snapshot_refusal(workspace):
    root, _ = workspace
    state = root / "state"
    assert state_guard.snapshot(state, include_work=False)[0] == 0
    original = state_guard.list_snapshots()
    (state / "memory.md").unlink()
    (state / "decisions.md").unlink()
    code, message = state_guard.snapshot(state, include_work=False)
    assert code and "REFUSED: state has" in message
    assert catchup.start() == {"outcome": "read_only", "reason": message}
    assert checkpoint.current_run() is None
    assert state_guard.list_snapshots() == original


def test_missing_device_policy_refuses_without_opening_run(workspace):
    root, profile = workspace
    profile.write_text("private_overrides: {}\n", encoding="utf-8")
    result = catchup.start()
    assert result["outcome"] == "refused"
    assert "private_overrides.device_suppress" in result["reason"]
    assert checkpoint.current_run() is None
    assert not (root / "state/.handoff.json").exists()
    assert state_guard.list_snapshots() == []


def test_real_local_guard_refuses_before_snapshot(workspace):
    root, _ = workspace
    (root / "scripts/pii_guard.py").write_text("raise SystemExit(1)\n", encoding="utf-8")
    result = catchup.start()
    assert result["outcome"] == "refused"
    assert "PII guard test failed" in result["reason"]
    assert state_guard.list_snapshots() == []


def test_finish_retries_same_run_after_device_policy_is_restored(workspace, monkeypatch):
    import health_check_writer
    from lib import briefing_archive

    root, profile = workspace
    from lib.light_mode import host_id
    from lib.local_paths import local_dir
    (local_dir() / "mychronicles_enrollment.json").write_text(
        json.dumps({"enabled": True, "host": host_id()}), encoding="utf-8",
    )
    (root / "scripts/mychronicles.py").write_text(
        "def catchup_coverage():\n    return 'MyChronicles checked locally (synthetic)'\n", encoding="utf-8",
    )
    finished_profile = profile.read_bytes()
    result = catchup.start()
    assert result["outcome"] == "ready", result
    run_id = result["run_id"]
    draft = Path(result["run_dir"]) / "draft.md"
    draft.write_text("Review the weekly goals.", encoding="utf-8")
    monkeypatch.setattr(briefing_archive, "_BRIEFINGS_DIR", root / "briefings")
    history = root / "state/catch_up_runs.yaml"

    def record_completed(run, *_args):
        history.write_text(json.dumps([{
            "id": run_id,
            "status": "completed",
            "archive": run["archive"]["path"],
            "archive_sha256": run["archive"]["sha"],
        }]), encoding="utf-8")

    monkeypatch.setattr(health_check_writer, "record_completed", record_completed)
    monkeypatch.setattr(catchup, "_record_run_warnings", lambda *_args: False)
    monkeypatch.setattr(catchup, "_save_backup_warnings", lambda *_args: False)
    monkeypatch.setattr(state_guard, "protect", lambda _run: {"protected": True, "warnings": []})
    profile.write_text("private_overrides: {}\n", encoding="utf-8")
    refused = catchup.finish(run_id=run_id, briefing=str(draft))
    assert refused["outcome"] == "refused"
    assert "private_overrides.device_suppress" in refused["reason"]
    assert checkpoint.current_run()["run_id"] == run_id
    assert draft.is_file() and not history.exists() and not (root / "briefings").exists()

    profile.write_bytes(finished_profile)
    completed = catchup.finish(run_id=run_id, briefing=str(draft))
    assert completed["outcome"] == "completed", completed
    assert "Review the weekly goals." in completed["text"]
    assert "MyChronicles checked locally (synthetic)" in completed["text"]
    assert checkpoint.current_run() is None


def test_writable_preflight_leaves_advisories_nonblocking_and_skips_backup(monkeypatch):
    from lib.credentials import CredentialStoreFull

    calls = []

    def run(**kwargs):
        calls.append(kwargs)
        return [
            preflight.CheckResult("connector coverage", "P1", False, "No connection"),
            preflight.CheckResult("Gmail token freshness", "P1", False, CredentialStoreFull.message,
                                  reason=CredentialStoreFull.reason),
        ]

    monkeypatch.setattr(preflight, "run_preflight", run)
    monkeypatch.setattr(preflight, "run_owned_writes", lambda: calls.append("maintenance"))
    assert catchup._preflight_writes() == (None, True)
    assert calls == [{"quiet": True, "handoff_check": True, "skip_backup": True}, "maintenance"]


def test_no_work_preflight_does_not_load_optional_checks(monkeypatch, tmp_path):
    def unexpected():
        pytest.fail("Work preflight tried to load checks for an omitted feature")

    monkeypatch.setattr(preflight, "SCRIPTS_DIR", str(tmp_path))
    monkeypatch.setattr(preflight, "_load_operational_exports", unexpected)
    checks = preflight.run_preflight(surface="work", read_only=False)
    assert [(check.status, check.passed, check.message) for check in checks] == [
        ("not_applicable", True, "Work is not included yet")
    ]
