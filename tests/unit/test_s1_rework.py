"""S1 reviewer regressions, using synthetic entry roots."""
from __future__ import annotations

import shutil
import subprocess
import sys
from pathlib import Path

import pytest


VIEWS = (
    "career_search_view.py", "dashboard_view.py", "diff_view.py", "domain_view.py",
    "goals_view.py", "items_view.py", "power_half_hour_view.py",
    "relationship_pulse_view.py", "retrospective_view.py", "scorecard_view.py",
)


@pytest.mark.parametrize("script,args", [(name, []) for name in VIEWS] + [
    ("diff_view.py", ["--since-session"]), ("diff_view.py", ["--since", "7d"]),
    ("domain_view.py", ["goals"]), ("items_view.py", ["--quick"]),
    ("goals_view.py", ["--scope", "personal"]), ("career_search_view.py", ["--json"]),
    ("action_orchestrator.py", ["--list"]), ("vault.py", ["status"]), ("vault.py", ["health"]),
    ("catchup_core/cli.py", ["health"]), ("state_guard.py", ["check"]),
    ("stale_banner.py", ["--check-mychronicles"]), ("stale_banner.py", ["--discover-mychronicles"]),
    ("preflight.py", ["--read-only"]), ("pipeline.py", ["--health"]),
    ("pr_manager.py", ["--view"]), ("pr_manager.py", ["--threads"]), ("pr_manager.py", ["--voice"]),
    ("eval_runner.py", ["--skills"]),
])
def test_t09_inventory_and_cold_cache(fixture_root, s1_run, tmp_path, script, args):
    if script == "domain_view.py" and not args:
        args = ["goals"]
    if script == "retrospective_view.py" and not args:
        args = ["--dry-run"]
    result, attempts = s1_run(fixture_root, tmp_path, script, args)
    assert attempts == [], (script, args, result.stderr)
    assert "Traceback" not in result.stderr, (script, args, result.stderr)
    assert result.stdout.strip() or result.stderr.strip()


def test_t09_dashboard_never_decrypts_to_disk(fixture_root, s1_run, tmp_path):
    from tests._fixtures import write_test_state_registry

    root = tmp_path / "registered"
    shutil.copytree(fixture_root, root)
    write_test_state_registry(root, "state/finance.md.age")
    state = root / "state"
    (state / "finance.md.age").write_bytes(b"synthetic sealed")
    try:
        result, attempts = s1_run(root, tmp_path, "dashboard_view.py", ["--format", "digest"], fake_age=True)
        assert attempts == [], result.stderr
        assert result.returncode == 0 and "Synthetic excerpt" in result.stdout
        assert "finance" in result.stdout.lower() and "not available" not in result.stdout.lower()
        assert "Synthetic excerpt" not in (tmp_path / "effects.log").read_text()
        assert not (state / "finance.md").exists()
        assert not (tmp_path / "local").exists()
    finally:
        (state / "finance.md.age").unlink()


@pytest.mark.parametrize("effect", ["directory", "open-write", "os-open"])
def test_t09_audit_detects_all_writes_including_locks(s1_run, tmp_path, effect):
    root = tmp_path / "fixture"
    (root / "scripts").mkdir(parents=True)
    (root / "scripts" / "probe.py").write_text("""
import os, sys
from pathlib import Path
path = Path('local') / 'state-publication-locks' / 'synthetic.lock'
effect = sys.argv[1]
if effect == 'directory':
    path.parent.mkdir(parents=True, exist_ok=True)
elif effect == 'open-write':
    with path.open('a'):
        pass
else:
    os.open(path, os.O_RDWR)
""")
    (root / "local").mkdir()
    if effect != "directory":
        (root / "local" / "state-publication-locks").mkdir()
        (root / "local" / "state-publication-locks" / "synthetic.lock").touch()
    result, attempts = s1_run(root, tmp_path, "probe.py", [effect])
    assert attempts and "PASSIVE EFFECT" in result.stderr
    assert "synthetic.lock" in attempts[0] if effect != "directory" else "os.mkdir" in attempts[0]


def test_t09_dashboard_reads_ciphertext_once_without_any_lock(tmp_path, monkeypatch, capsys):
    import dashboard_view
    import foundation
    from catchup_core import vault

    state = tmp_path / "state"
    state.mkdir()
    sealed = state / "finance.md.age"
    sealed.write_bytes(b"synthetic sealed")
    local = tmp_path / "local"
    monkeypatch.setenv("ARTHA_LOCAL_DIR", str(local))
    monkeypatch.setattr(dashboard_view, "_STATE_DIR", state)
    monkeypatch.setattr(dashboard_view, "_DASHBOARD_DOMAINS", ["finance", "health"])
    monkeypatch.setattr(foundation, "get_public_key", lambda: "age1synthetic")
    monkeypatch.setattr(foundation, "get_private_key", lambda: "synthetic-key")
    monkeypatch.setattr(foundation, "_find_age_bin", lambda: "synthetic-age")
    monkeypatch.setattr(sys, "argv", ["dashboard_view.py"])
    reads = []
    original = Path.read_bytes
    def read(path):
        if path == sealed:
            reads.append(path)
        return original(path)
    monkeypatch.setattr(Path, "read_bytes", read)
    def decrypt(self, path):
        assert path == sealed and path.read_bytes() == b"synthetic sealed"
        return "---\nstatus: green\n---\nSynthetic\n"
    monkeypatch.setattr(vault.AgeVault, "read_artifact", decrypt)
    def no_lock(*args, **kwargs):
        pytest.fail("passive dashboard acquired a lock")
    monkeypatch.setattr(vault, "publication_fence", no_lock)
    assert dashboard_view.main() == 0
    assert reads == [sealed]
    assert "Finance" in capsys.readouterr().out
    assert not (state / "finance.md").exists() and not local.exists()
    assert dashboard_view._read_state_file("health") == "_No state file found for health._"


def test_t09_dashboard_missing_key_names_domain_without_traceback(tmp_path, monkeypatch, capsys):
    import dashboard_view
    import foundation
    state = tmp_path / "state"
    state.mkdir()
    sealed = state / "finance.md.age"
    sealed.write_bytes(b"synthetic sealed")
    monkeypatch.setattr(dashboard_view, "_STATE_DIR", state)
    monkeypatch.setattr(dashboard_view, "_DASHBOARD_DOMAINS", ["finance"])
    monkeypatch.setattr(foundation, "get_public_key", lambda: "age1synthetic")
    monkeypatch.setattr(foundation, "get_private_key", lambda: (_ for _ in ()).throw(RuntimeError("private detail")))
    monkeypatch.setattr(foundation, "_find_age_bin", lambda: "synthetic-age")
    monkeypatch.setattr(sys, "argv", ["dashboard_view.py"])
    assert dashboard_view.main() == 1
    output = capsys.readouterr()
    assert "Finance" in output.out and "not available" in output.out
    assert "private detail" not in output.out + output.err and "Traceback" not in output.err
    assert not (state / "finance.md").exists()


def test_t09_passive_vault_transports_exact_bytes_without_disk(tmp_path, monkeypatch):
    from catchup_core import vault
    state = tmp_path / "state"
    state.mkdir()
    sealed = state / "finance.md.age"
    data = b"synthetic ciphertext" * 10000
    sealed.write_bytes(data)
    reader = vault.AgeVault(state, identity=lambda: "synthetic-key", recipient="", age_bin="synthetic-age")
    def decrypt(command, **kwargs):
        assert command[:4] == ["synthetic-age", "-d", "-i", "-"]
        assert kwargs["input"] == b"synthetic-key\n"
        assert Path(command[-1]).read_bytes() == data
        return type("Result", (), {"returncode": 0, "stdout": b"Synthetic plaintext"})()
    monkeypatch.setattr(vault.subprocess, "run", decrypt)
    assert reader.read_passive("finance") == "Synthetic plaintext"
    assert list(state.iterdir()) == [sealed]


def test_t09_passive_vault_real_age_roundtrip(tmp_path):
    from catchup_core import vault
    age = shutil.which("age")
    keygen = shutil.which("age-keygen")
    assert age and keygen
    generated = subprocess.run([keygen], capture_output=True, text=True, check=True)
    secret = next(line for line in generated.stdout.splitlines() if line.startswith("AGE-SECRET-KEY-"))
    public = next(line.split(": ")[1] for line in generated.stderr.splitlines() if "Public key:" in line)
    state = tmp_path / "state"
    state.mkdir()
    reader = vault.AgeVault(state, identity=lambda: secret, recipient=public, age_bin=age)
    ciphertext = reader.encrypt_artifact("Synthetic plaintext")
    (state / "finance.md.age").write_bytes(ciphertext)
    assert reader.read_passive("finance") == "Synthetic plaintext"
    assert list(state.iterdir()) == [state / "finance.md.age"]


def test_t09_domain_sealed_read_uses_no_child(fixture_root, s1_run, tmp_path):
    state = fixture_root / "state"
    sealed = state / "finance.md.age"
    sealed.write_bytes(b"synthetic sealed")
    try:
        result, attempts = s1_run(fixture_root, tmp_path, "domain_view.py", ["finance"])
        assert attempts == [], result.stderr
        assert "encrypted" in result.stderr.lower()
        assert not (state / "finance.md").exists()
    finally:
        sealed.unlink()


def test_t09_retrospective_dry_run_never_writes_alerts(fixture_root, s1_run, tmp_path):
    root = tmp_path / "retro-root"
    shutil.copytree(fixture_root, root)
    (root / "state" / "health-check.md").write_text(
        "---\ncatch_up_runs:\n" + "".join(
            f"- date: 2026-01-{day:02}\n" for day in range(1, 6)
        ) + "---\n"
    )
    (root / "state" / "goals.md").write_text("---\nlast_updated: 2020-01-01\n---\nSynthetic\n")
    result, attempts = s1_run(root, tmp_path, "retrospective_view.py", ["--month", "2026-01", "--dry-run"])
    assert attempts == [], result.stderr
    assert "Monthly Retrospective" in result.stdout


def test_t09_diff_does_not_create_tmp(fixture_root, s1_run, tmp_path):
    target = tmp_path / "diff-root"
    shutil.copytree(fixture_root, target)
    shutil.rmtree(target / "tmp")
    result, attempts = s1_run(target, tmp_path, "diff_view.py", ["--since-session"])
    assert attempts == [], result.stderr
    assert not (target / "tmp").exists()


def test_t09_action_list_empty_and_existing_queue_read_only(fixture_root, s1_run, tmp_path):
    empty, attempts = s1_run(fixture_root, tmp_path, "action_orchestrator.py", ["--list"])
    assert attempts == [], empty.stderr
    assert empty.returncode == 0 and "no pending" in empty.stdout.lower()
    assert not (tmp_path / "queue.db").exists()
    assert not (tmp_path / "home" / ".artha-local" / "logs").exists()
    assert not (tmp_path / "localapp" / "Artha" / "logs").exists()
    import sqlite3
    conn = sqlite3.connect(tmp_path / "queue.db")
    conn.executescript("CREATE TABLE actions(id TEXT, status TEXT);")
    conn.close()
    before = (tmp_path / "queue.db").read_bytes()
    existing, attempts = s1_run(fixture_root, tmp_path, "action_orchestrator.py", ["--list"])
    assert attempts == [], existing.stderr
    assert (tmp_path / "queue.db").read_bytes() == before


def test_sla_status_query_target_removed(fixture_root, s1_run, tmp_path):
    result, _ = s1_run(fixture_root, tmp_path, "eval_runner.py", ["--assert-sla"], audit=False)
    assert "status_query" not in result.stdout + result.stderr
    assert "status_query" not in (fixture_root / "config" / "sla.yaml").read_text()
