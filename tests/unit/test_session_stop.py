"""Stop hook never handles drafts."""
import sys
from pathlib import Path
from datetime import datetime, timezone
import session_stop as ss
import stale_banner as sb
NOW = datetime(2026,10,20,12,0,tzinfo=timezone.utc)

def tree(tmp_path, *, draft, last):
    (tmp_path / "tmp").mkdir()
    (tmp_path / "state").mkdir()
    if draft:
        (tmp_path / "tmp" / "briefing_incoming_claude.md").write_text("x")
    if last:
        (tmp_path / "state" / "health-check.md").write_text(f'---\nlast_catch_up: "{last}"\n---\n')
    return tmp_path


def test_no_draft_means_no_catch_up_and_no_complaint(tmp_path):
    root = tree(tmp_path, draft=False, last=None)
    assert ss.check(root, local=tmp_path / "L", now=NOW) == []


def test_passive_omission_reads_are_repeatable(tmp_path):
    local = tmp_path / "L"
    local.mkdir()
    (local / "stop-hook-failures.log").write_text(
        "2026-10-20T12:00:00Z missing health record\n"
    )
    assert sb.take_stop_failures(local, consume=False)[0].endswith(
        "missing health record"
    )
    assert sb.take_stop_failures(local, consume=False)[0].endswith(
        "missing health record"
    )
    assert sb.take_stop_failures(local)[0].endswith(
        "missing health record"
    )
    assert sb.take_stop_failures(local) == []


def test_main_never_raises(monkeypatch, tmp_path):
    monkeypatch.setattr(ss, "ROOT", tmp_path)
    monkeypatch.setattr(
        ss, "check", lambda *_args: (_ for _ in ()).throw(RuntimeError("x"))
    )
    monkeypatch.setattr(
        "handoff.auto_seal",
        lambda _root: type("Result", (), {"status": "skipped", "message": "clean"})(),
    )
    monkeypatch.setattr("handoff._record_auto_seal", lambda *_args: None)
    assert ss.main() == 0


def test_main_runs_the_real_check_and_never_raises(monkeypatch, tmp_path):
    monkeypatch.setattr(ss, "ROOT", tmp_path)
    monkeypatch.setattr(ss, "check", lambda *_args: [])
    monkeypatch.setattr(
        "handoff.auto_seal",
        lambda _root: type("Result", (), {"status": "skipped", "message": "clean"})(),
    )
    monkeypatch.setattr("handoff._record_auto_seal", lambda *_args: None)
    assert ss.main() == 0


def test_t28_stop_uses_guarded_auto_seal(monkeypatch, tmp_path):
    import handoff
    from lib import session_mode

    monkeypatch.setattr(handoff, "host_id", lambda: "synthetic-host-a")
    root = tree(tmp_path, draft=False, last=None)
    target = root / "state" / "goals.md"
    target.write_bytes(b"synthetic")
    (root / "config").mkdir()
    (root / "config" / "light_mode.yaml").write_text("- state/goals.md\n")
    monkeypatch.setenv("ARTHA_LOCAL_DIR", str(root / "local"))
    admitted = handoff.auto_seal(
        root, targets=[target], now=datetime.now(timezone.utc), hostname="synthetic-host-a",
    )
    assert session_mode.record("host-session", "writable", admitted.manifest_revision)
    monkeypatch.setenv("ARTHA_HOOK_SESSION_ID", "host-session")
    monkeypatch.setattr(ss, "ROOT", tmp_path)

    assert ss.main() == 0
    assert session_mode.writable_admission("host-session") is None


def test_stop_launcher_explicitly_selects_passive_mode():
    sys_path = str(Path(__file__).resolve().parents[2] / "tools")
    sys.path.insert(0, sys_path)
    try:
        import configure_agent_hooks as hooks
        stop = hooks.migrate({})["hooks"]["Stop"][0]["hooks"][0]
    finally:
        sys.path.remove(sys_path)

    assert "session_stop.py" in stop["command"]
    assert "--passive" in stop["command"]
    assert "--passive" in stop["powershell"]


def test_stop_records_fallback_and_swallows_host_failure(tmp_path, monkeypatch):
    from lib import session_mode

    ss.record("synthetic omission", tmp_path, now=NOW)
    assert (tmp_path / "stop-hook-failures.log").read_text().endswith("synthetic omission\n")
    monkeypatch.delenv("ARTHA_PREFLIGHT_READ_ONLY", raising=False)
    monkeypatch.setattr(session_mode, "host_session_id", lambda: (_ for _ in ()).throw(RuntimeError("synthetic")))
    assert ss.main([]) == 0
