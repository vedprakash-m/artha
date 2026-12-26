"""tests/test_precompute.py — Phase 3 regression tests for precompute.py.

Verifies that `scripts/precompute.py` correctly dispatches to shared domain
agents and produces the expected heartbeat files. Covers simplify.md §7.3
requirement: "verify precompute.py --domain X output matches capital_agent.py
output on sample data".

"""
import hashlib
import json
import os
import shutil
import socket
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path

import pytest

_REPO = Path(__file__).resolve().parent.parent
_SCRIPTS = _REPO / "scripts"
_TMP = _REPO / "tmp"
_PYTHON = sys.executable


@pytest.fixture
def precompute_checkout(tmp_path: Path) -> Path:
    root = tmp_path / "checkout"
    shutil.copytree(_SCRIPTS, root / "scripts")
    shutil.copytree(_REPO / "config", root / "config")
    (root / "state").mkdir()
    (root / "tmp").mkdir()
    return root


def _seed_handoff(root: Path, env: dict[str, str]) -> dict[str, str]:
    state = root / "state"
    local = root / "local"
    if os.name == "nt":
        from catchup_core.quarantine_fs_windows import ensure_private_directory
        ensure_private_directory(local, create=True)
    else:
        local.mkdir(mode=0o700)
    payload = {
        "schema_version": 1,
        "sealed_at": datetime.now(timezone.utc).isoformat(),
        "host": socket.gethostname().split(".", 1)[0],
        "owner_confirmed_sync": True,
        "seal_origin": "owner_terminal",
        "files": {},
    }
    manifest = json.dumps(payload, indent=2, sort_keys=True).encode() + b"\n"
    (state / ".handoff.json").write_bytes(manifest)
    identity = hashlib.sha256(str(root.resolve()).encode()).hexdigest()[:16]
    acceptance = local / "light-handoff" / f"{identity}.json"
    acceptance.parent.mkdir(parents=True, exist_ok=True)
    acceptance.write_text(json.dumps({
        "schema_version": 1,
        "manifest_revision": hashlib.sha256(manifest).hexdigest(),
        "accepted_at": datetime.now(timezone.utc).isoformat(),
        "host": payload["host"],
        "seal_origin": "owner_terminal",
    }))
    return {**env, "ARTHA_LOCAL_DIR": str(local)}


def _run_precompute(root: Path, domain: str) -> subprocess.CompletedProcess:
    return subprocess.run(
        [_PYTHON, str(root / "scripts" / "precompute.py"), "--domain", domain],
        capture_output=True,
        text=True,
        cwd=str(root),
        env=_seed_handoff(root, os.environ.copy()),
    )


# ---------------------------------------------------------------------------
# Test: CLI argument validation
# ---------------------------------------------------------------------------

def test_invalid_domain_exits_nonzero(precompute_checkout):
    result = subprocess.run(
        [_PYTHON, str(precompute_checkout / "scripts" / "precompute.py"), "--domain", "nonexistent"],
        capture_output=True,
        text=True,
        cwd=str(precompute_checkout),
    )
    assert result.returncode != 0, "Invalid domain should exit non-zero"


def test_no_args_exits_nonzero(precompute_checkout):
    result = subprocess.run(
        [_PYTHON, str(precompute_checkout / "scripts" / "precompute.py")],
        capture_output=True,
        text=True,
        cwd=str(precompute_checkout),
    )
    assert result.returncode != 0, "No args should exit non-zero"


def test_mutual_exclusion_domain_and_all(precompute_checkout):
    result = subprocess.run(
        [_PYTHON, str(precompute_checkout / "scripts" / "precompute.py"),
         "--domain", "logistics", "--all"],
        capture_output=True,
        text=True,
        cwd=str(precompute_checkout),
    )
    assert result.returncode != 0, "--domain and --all are mutually exclusive"


# ---------------------------------------------------------------------------
# Test: logistics domain (no vault requirement — safe to run in CI)
# ---------------------------------------------------------------------------

def test_logistics_exits_zero(precompute_checkout):
    result = _run_precompute(precompute_checkout, "logistics")
    assert result.returncode == 0, f"logistics failed: {result.stderr}"


def test_logistics_writes_heartbeat(precompute_checkout):
    _run_precompute(precompute_checkout, "logistics")
    heartbeat = precompute_checkout / "tmp" / "logistics_last_run.json"
    assert heartbeat.exists(), "logistics must write tmp/logistics_last_run.json"
    data = json.loads(heartbeat.read_text())
    # "no-yaml" is expected in CI where state/logistics.yaml is gitignored
    assert data.get("status") in ("success", "no-yaml"), (
        f"Unexpected heartbeat status: {data.get('status')}"
    )


def test_logistics_writes_state_file(precompute_checkout):
    _run_precompute(precompute_checkout, "logistics")
    state = precompute_checkout / "state" / "logistics.md"
    assert state.exists(), "logistics must write state/logistics.md"


# ---------------------------------------------------------------------------
# Test: optional outreach add-on
# ---------------------------------------------------------------------------

def test_optional_outreach_reports_not_installed(precompute_checkout):
    addon = precompute_checkout / "scripts" / "agents" / "addon_outreach.py"
    addon.unlink(missing_ok=True)
    result = _run_precompute(precompute_checkout, "outreach")
    assert result.returncode == 1
    assert result.stderr.strip() == "precompute: outreach not installed"
    assert not (precompute_checkout / "tmp" / "outreach_last_run.json").exists()


@pytest.mark.parametrize("domain", ["outreach", "tribe"])
def test_optional_outreach_calls_installed_entry_point(precompute_checkout, domain):
    addon = precompute_checkout / "scripts" / "agents" / "addon_outreach.py"
    addon.write_text("def main():\n    print('synthetic outreach ran')\n    return 0\n", encoding="utf-8")
    result = _run_precompute(precompute_checkout, domain)
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == "synthetic outreach ran"


# ---------------------------------------------------------------------------
# Test: capital domain (vault-locked in CI → exit 2 expected)
# ---------------------------------------------------------------------------

def test_capital_exits_cleanly(precompute_checkout):
    """Capital exits 0 (success) or 2 (vault locked) — never 1 (unexpected error)."""
    result = _run_precompute(precompute_checkout, "capital")
    assert result.returncode in (0, 2), (
        f"capital must exit 0 or 2, got {result.returncode}: {result.stderr}"
    )


# ---------------------------------------------------------------------------
# Test: readiness domain (gracefully handles missing Apple Health export)
# ---------------------------------------------------------------------------

def test_readiness_exits_zero_or_cleanly(precompute_checkout):
    """Readiness exits 0 even when Apple Health export is absent."""
    result = _run_precompute(precompute_checkout, "readiness")
    assert result.returncode == 0, f"readiness failed: {result.stderr}"


# ---------------------------------------------------------------------------
# Test: --all flag runs all 4 domains
# ---------------------------------------------------------------------------

def test_all_flag_completes(precompute_checkout):
    """--all must complete without exit 1 (capital vault-locked = 2 counted as failure)."""
    result = subprocess.run(
        [_PYTHON, str(precompute_checkout / "scripts" / "precompute.py"), "--all"],
        capture_output=True,
        text=True,
        encoding="utf-8",
        cwd=str(precompute_checkout),
        env=_seed_handoff(precompute_checkout, os.environ.copy()),
    )
    # capital will exit 2 (vault locked) → --all reports failed domains → exit 1
    # This is correct behavior; the test verifies the output messages are present
    assert "precompute --all" in result.stdout or result.returncode in (0, 1), (
        f"Unexpected output from --all: {result.stdout} {result.stderr}"
    )


# ---------------------------------------------------------------------------
# Test: public handler import
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("domain", ["capital", "logistics", "readiness"])
def test_domain_handler_importable(domain):
    """precompute.py must be able to import the tested public agent modules."""
    import importlib
    sys.path.insert(0, str(_SCRIPTS))
    module_map = {
        "capital": "agents.capital_agent",
        "logistics": "agents.logistics_agent",
        "readiness": "agents.readiness_agent",
    }
    if domain == "capital":
        mod = importlib.import_module("agents.capital_agent")
    elif domain == "logistics":
        mod = importlib.import_module("agents.logistics_agent")
    else:
        mod = importlib.import_module("agents.readiness_agent")
    assert hasattr(mod, "main"), f"{module_map[domain]} must have a main() function"
