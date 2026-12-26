"""S1b: handoff verification must not accept a manifest."""
from __future__ import annotations

import json
import hashlib
import os
import shutil
import subprocess
import sys
from datetime import datetime, timezone
import handoff
import pytest


def test_t15_handoff_cli_verification_never_accepts(tmp_path, monkeypatch, capsys):
    (tmp_path / "state").mkdir()
    calls = []
    monkeypatch.setattr(handoff, "verify", lambda *a, **kw: (
        calls.append(kw) or handoff.HandoffResult("verified", "synthetic")
    ))
    assert handoff.main(["verify", "--root", str(tmp_path)]) == 0
    assert calls == [{"record": False, "passive": True}]
    assert "synthetic" in capsys.readouterr().out


def test_t09_handoff_cli_matching_manifest_stays_unaccepted(tmp_path, monkeypatch):
    root = tmp_path / "fixture"
    (root / "state").mkdir(parents=True)
    local = tmp_path / "local"
    (root / "state" / ".handoff.json").write_text(json.dumps({
        "schema_version": 1, "sealed_at": datetime.now(timezone.utc).isoformat(),
        "host": "synthetic-host", "owner_confirmed_sync": True, "files": {},
    }))
    monkeypatch.setattr(handoff, "light_markdown_targets", lambda _root: ())
    monkeypatch.setattr(handoff, "host_id", lambda: "synthetic-host")
    monkeypatch.setenv("ARTHA_LOCAL_DIR", str(local))
    assert handoff.main(["verify", "--root", str(root)]) == 20
    assert not local.exists()


@pytest.mark.parametrize(("script", "args"), [
    ("pr_manager.py", ["--view"]),
    ("pr_manager.py", ["--threads"]),
    ("pr_manager.py", ["--voice"]),
    ("eval_runner.py", ["--skills"]),
])
def test_t09_documented_views_have_no_writes(fixture_root, tmp_path, script, args):
    root = fixture_root
    launcher = tmp_path / "launcher.py"
    launcher.write_text("""
import runpy, sys
from pathlib import Path
script, *args = sys.argv[1:]
sys.path.insert(0, str(Path(script).parent))
def audit(event, data):
    if event in {'os.mkdir', 'os.remove', 'os.rename', 'socket.__new__', 'socket.connect',
                 'socket.getaddrinfo', 'subprocess.Popen'}:
        raise RuntimeError('PASSIVE EFFECT ' + event)
    if event == 'open':
        mode, flags = data[1:3]
        if mode and any(flag in mode for flag in 'wax+') or isinstance(flags, int) and flags & (1 | 2 | 8 | 256 | 512):
            raise RuntimeError('PASSIVE EFFECT open')
sys.addaudithook(audit)
sys.argv = [script, *args]
runpy.run_path(script, run_name='__main__')
""")
    result = subprocess.run([sys.executable, str(launcher), str(root / "scripts" / script), *args],
                            cwd=root, env={**os.environ, "ARTHA_NO_REEXEC": "1",
                                           "HOME": str(tmp_path / "home"), "USERPROFILE": str(tmp_path / "home"),
                                           "LOCALAPPDATA": str(tmp_path / "localapp"),
                                           "ARTHA_LOCAL_DIR": str(tmp_path / "local")},
                            capture_output=True, text=True, encoding="utf-8", timeout=20)
    assert "PASSIVE EFFECT" not in result.stderr
    assert result.returncode == 0
    assert result.stdout.strip()


@pytest.mark.parametrize(("script", "args"), [
    ("pr_manager.py", ["--view", "--view"]),
    ("pr_manager.py", ["--vie"]),
    ("eval_runner.py", ["--skills", "--skills"]),
    ("eval_runner.py", ["--ski"]),
    ("eval_runner.py", ["--skills", "--perf"]),
    ("stale_banner.py", ["--coverage-lin"]),
    ("catchup_core/cli.py", ["scope-review", "synthetic", "--obj", "id"]),
    ("catchup_core/cli.py", ["scope-review", "synthetic", "--object", "a", "--object", "b"]),
    ("catchup_core/cli.py", ["scope-review", "synthetic", "--object", "a", "--enroll"]),
])
def test_t15_documented_view_flags_stop_before_effects(fixture_root, tmp_path, script, args):
    root = fixture_root
    result = subprocess.run([sys.executable, "-B", str(root / "scripts" / script), *args],
                            cwd=root, env={**os.environ, "ARTHA_NO_REEXEC": "1",
                                           "HOME": str(tmp_path / "home"), "USERPROFILE": str(tmp_path / "home"),
                                           "LOCALAPPDATA": str(tmp_path / "localapp"),
                                           "ARTHA_LOCAL_DIR": str(tmp_path / "local")},
                            capture_output=True, text=True, encoding="utf-8", timeout=20)
    assert result.returncode == 2


def test_t10_malformed_id_is_named_not_dropped():
    import items_view

    content = ("- id: OI-001\n  status: open\n  priority: P0\n  description: Good\n"
               "- id: OI-bad\n  status: open\n  priority: P0\n  description: Bad\n")
    output = items_view._format_standard(items_view._parse_items(content))
    assert "OI-001" in output and "OI-bad" in output and "malformed" in output


def test_t09_scope_enrollments_unknown_is_passive(fixture_root, tmp_path):
    root = fixture_root
    launcher = tmp_path / "launcher.py"
    launcher.write_text("""
import runpy, sys
script = sys.argv[1]
def audit(event, data):
    if event in {'os.mkdir', 'os.remove', 'os.rename', 'socket.__new__', 'socket.connect',
                 'socket.getaddrinfo', 'subprocess.Popen'}:
        raise RuntimeError('PASSIVE EFFECT ' + event)
    if event == 'open':
        mode, flags = data[1:3]
        if mode and any(flag in mode for flag in 'wax+') or isinstance(flags, int) and flags & (1 | 2 | 8 | 256 | 512):
            raise RuntimeError('PASSIVE EFFECT open')
sys.addaudithook(audit)
sys.argv = [script, 'scope-review', 'synthetic', '--enrollments']
runpy.run_path(script, run_name='__main__')
""")
    result = subprocess.run([sys.executable, str(launcher), str(root / "scripts" / "catchup_core" / "cli.py")],
                            cwd=root, env={**os.environ, "ARTHA_NO_REEXEC": "1",
                                           "HOME": str(tmp_path / "home"), "USERPROFILE": str(tmp_path / "home"),
                                           "LOCALAPPDATA": str(tmp_path / "localapp"),
                                           "ARTHA_LOCAL_DIR": str(tmp_path / "local")},
                            capture_output=True, text=True, encoding="utf-8", timeout=20)
    assert "PASSIVE EFFECT" not in result.stderr
    assert result.returncode == 20
    assert "config" in result.stderr.lower() or "unknown" in result.stderr.lower()


def test_handoff_foreign_conflict_disappears_between_scans(tmp_path, monkeypatch):
    root = tmp_path / "fixture"
    (root / "state").mkdir(parents=True)
    target = root / "state" / "goals.md"
    target.write_text("synthetic")
    local = tmp_path / "local"
    local.mkdir()
    monkeypatch.setenv("ARTHA_LOCAL_DIR", str(local))
    monkeypatch.setattr(handoff, "local_dir", lambda *, create=True: local)
    monkeypatch.setattr(handoff, "host_id", lambda: "synthetic-host")
    monkeypatch.setattr(handoff, "light_markdown_targets", lambda _root: (target,))
    manifest = root / "state" / ".handoff.json"
    manifest.write_text(json.dumps({"schema_version": 1, "sealed_at": datetime.now(timezone.utc).isoformat(),
                                    "host": "host-foreign", "owner_confirmed_sync": True,
                                    "files": {"state/goals.md": hashlib.sha256(b"synthetic").hexdigest()}}))
    evidence = handoff._acceptance_path(root)
    evidence.parent.mkdir()
    evidence.write_text(json.dumps({"manifest_revision": hashlib.sha256(manifest.read_bytes()).hexdigest(),
                                    "host": "synthetic-host"}))
    calls = []
    def conflicts(*args):
        calls.append(1)
        return handoff.HandoffResult("unverified", "conflict copy present", permission=False) if len(calls) == 1 else None
    monkeypatch.setattr(handoff, "_manifest_conflicts", conflicts)
    result = handoff._auto_seal_fenced(root, targets=(target,), hostname="synthetic-host")
    assert result.status == "refused" and result.acceptance_status == "foreign"
    assert manifest.read_text().find("host-foreign") >= 0


def test_handoff_uncertain_scan_keeps_stale_foreign_and_never_takes_over(tmp_path, monkeypatch):
    root = tmp_path / "fixture"
    (root / "state").mkdir(parents=True)
    target = root / "state" / "goals.md"
    target.write_text("synthetic")
    local = tmp_path / "local"
    local.mkdir()
    monkeypatch.setenv("ARTHA_LOCAL_DIR", str(local))
    monkeypatch.setattr(handoff, "local_dir", lambda *, create=True: local)
    monkeypatch.setattr(handoff, "host_id", lambda: "synthetic-host")
    monkeypatch.setattr(handoff, "light_markdown_targets", lambda _root: (target,))
    manifest = root / "state" / ".handoff.json"
    manifest.write_text(json.dumps({"schema_version": 1, "sealed_at": datetime.now(timezone.utc).isoformat(),
                                    "host": "host-foreign", "owner_confirmed_sync": True,
                                    "files": {"state/goals.md": hashlib.sha256(b"synthetic").hexdigest()}}))
    evidence = handoff._acceptance_path(root)
    evidence.parent.mkdir()
    evidence.write_text(json.dumps({"manifest_revision": "stale", "host": "synthetic-host"}))
    before = manifest.read_bytes()
    calls = []
    def conflicts(*args, **kwargs):
        calls.append(1)
        if len(calls) == 1:
            raise handoff.ConflictScanUnknown("synthetic scan uncertain")
        return []
    monkeypatch.setattr(handoff, "find_conflicts", conflicts)
    first = handoff.verify(root, targets=(target,), record=False, hostname="synthetic-host")
    assert first.scan_uncertain and first.acceptance_status == "foreign"
    assert not first.permission
    calls.clear()
    result = handoff._auto_seal_fenced(root, targets=(target,), hostname="synthetic-host")
    assert len(calls) == 1
    assert result.status == "refused" and result.scan_uncertain and result.acceptance_status == "foreign"
    assert manifest.read_bytes() == before
    assert json.loads(evidence.read_text())["manifest_revision"] == "stale"


def test_handoff_missing_local_still_reports_blockers(tmp_path, monkeypatch):
    root = tmp_path / "fixture"
    (root / "state").mkdir(parents=True)
    target = root / "state" / "goals.md"
    target.write_text("changed")
    manifest = root / "state" / ".handoff.json"
    manifest.write_text(json.dumps({"schema_version": 1, "sealed_at": datetime.now(timezone.utc).isoformat(),
                                    "host": "synthetic-host", "owner_confirmed_sync": True,
                                    "files": {"state/goals.md": hashlib.sha256(b"old").hexdigest()}}))
    monkeypatch.setenv("ARTHA_LOCAL_DIR", str(tmp_path / "missing"))
    monkeypatch.setattr(handoff, "host_id", lambda: "synthetic-host")
    result = handoff.verify(root, targets=(target,), record=False, passive=True)
    assert "changed" in result.message and not (tmp_path / "missing").exists()
    data = json.loads(manifest.read_text())
    data["pending_run"] = "synthetic-run"
    manifest.write_text(json.dumps(data))
    result = handoff.verify(root, targets=(target,), record=False, passive=True)
    assert "pending" in result.message and not (tmp_path / "missing").exists()
    data.pop("pending_run")
    manifest.write_text(json.dumps(data))
    monkeypatch.setattr(handoff, "find_conflicts", lambda *a, **kw: [root / "state" / "goals-SYNTH.md"])
    result = handoff.verify(root, targets=(target,), record=False, passive=True)
    assert "conflict" in result.message and not (tmp_path / "missing").exists()


def test_handoff_missing_local_does_not_read_late_evidence_and_reports_both(tmp_path, monkeypatch):
    root = tmp_path / "fixture"
    (root / "state").mkdir(parents=True)
    target = root / "state" / "goals.md"
    target.write_text("synthetic")
    local = tmp_path / "local"
    manifest = root / "state" / ".handoff.json"
    manifest.write_text(json.dumps({"schema_version": 1, "sealed_at": datetime.now(timezone.utc).isoformat(),
                                    "host": "synthetic-host", "owner_confirmed_sync": True,
                                    "files": {"state/goals.md": hashlib.sha256(b"synthetic").hexdigest()}}))
    monkeypatch.setenv("ARTHA_LOCAL_DIR", str(local))
    monkeypatch.setattr(handoff, "host_id", lambda: "synthetic-host")
    def late_local(*, create=True):
        identity = hashlib.sha256(str(root.resolve()).encode()).hexdigest()[:16]
        evidence = local / "light-handoff" / f"{identity}.json"
        evidence.parent.mkdir(parents=True, exist_ok=True)
        evidence.write_text(json.dumps({"manifest_revision": hashlib.sha256(manifest.read_bytes()).hexdigest(),
                                        "host": "synthetic-host"}))
        raise FileNotFoundError
    monkeypatch.setattr(handoff, "local_dir", late_local)
    result = handoff.verify(root, targets=(target,), record=False, passive=True, hostname="synthetic-host")
    assert result.acceptance_status == "missing" and not result.permission
    assert "directory is missing" in result.message
    data = json.loads(manifest.read_text())
    data["pending_run"] = "synthetic-run"
    manifest.write_text(json.dumps(data))
    monkeypatch.setattr(handoff, "find_conflicts", lambda *a, **kw: [root / "state" / "goals-SYNTH.md"])
    result = handoff.verify(root, targets=(target,), record=False, passive=True, hostname="synthetic-host")
    assert result.pending_run == "synthetic-run" and "pending" in result.message.lower()
    assert "conflict" in result.message.lower() and not result.permission


def test_handoff_audited_subprocess_preserves_existing_files(fixture_root, s1_run, tmp_path):
    import socket

    root = tmp_path / "fixture"
    shutil.copytree(fixture_root, root)
    local = tmp_path / "local"
    if sys.platform == "win32":
        from catchup_core.quarantine_fs_windows import ensure_private_directory
        ensure_private_directory(local, create=True)
    else:
        local.mkdir(mode=0o700)
    manifest = root / "state" / ".handoff.json"
    manifest.write_text(json.dumps({"schema_version": 1, "sealed_at": datetime.now(timezone.utc).isoformat(),
                                    "host": socket.gethostname().split(".")[0], "owner_confirmed_sync": True,
                                    "files": {}}))
    identity = hashlib.sha256(str(root.resolve()).encode()).hexdigest()[:16]
    acceptance = local / "light-handoff" / f"{identity}.json"
    acceptance.parent.mkdir()
    acceptance.write_text(json.dumps({"manifest_revision": hashlib.sha256(manifest.read_bytes()).hexdigest(),
                                      "host": socket.gethostname().split(".")[0]}))
    log = acceptance.with_suffix(".auto-seal.json")
    log.write_bytes(b"synthetic log")
    lock = local / "state-publication-locks" / (
        hashlib.sha256(os.path.normcase(str(manifest.absolute())).encode()).hexdigest() + ".lock"
    )
    lock.parent.mkdir()
    lock.write_bytes(b"synthetic lock")
    before = {p: p.read_bytes() for p in (acceptance, log, lock)}
    result, attempts = s1_run(root, tmp_path, "handoff.py", ["verify", "--root", str(root)])
    assert attempts == [], result.stderr
    assert result.returncode == 0 and "verified" in result.stdout
    assert {p: p.read_bytes() for p in before} == before
