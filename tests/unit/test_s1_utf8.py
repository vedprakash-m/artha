"""P8/T10: piped entry scripts preserve UTF-8 without environment overrides."""
from __future__ import annotations

import os
import shutil
import subprocess
import sys
import pytest


PASSIVE = [
    ("career_search_view.py", ["--json"], 1),
    ("dashboard_view.py", [], 0),
    ("diff_view.py", ["--since-session"], 1),
    ("domain_view.py", ["goals"], 0),
    ("goals_view.py", ["--scope", "personal"], 1),
    ("items_view.py", [], 0),
    ("power_half_hour_view.py", [], 0),
    ("relationship_pulse_view.py", [], 1),
    ("retrospective_view.py", ["--dry-run"], 0),
    ("scorecard_view.py", [], 0),
    ("action_orchestrator.py", ["--list"], 0),
    ("vault.py", ["status"], 0),
    ("vault.py", ["health"], 1),
    ("catchup_core/cli.py", ["health"], 20),
    ("state_guard.py", ["check"], 1),
    ("stale_banner.py", ["--coverage-line"], 0),
    ("stale_banner.py", ["--check-mychronicles"], 2),
    ("stale_banner.py", ["--discover-mychronicles"], 2),
    ("preflight.py", ["--read-only"], 3),
    ("pipeline.py", ["--health"], 1),
    ("pr_manager.py", ["--view"], 0),
    ("pr_manager.py", ["--threads"], 0),
    ("pr_manager.py", ["--voice"], 0),
    ("eval_runner.py", ["--skills"], 0),
    ("lib/local_paths.py", ["--read-eligible", "--input", "synthetic.jsonl"], 1),
    ("handoff.py", ["verify"], 20),
]

WRITABLE = [
    ("handoff.py", ["--help"], 0),
    ("backup.py", ["--help"], 0),
    ("state_guard.py", ["check", "--bogus"], 2),
    ("vault.py", ["--help"], 0),
    ("health_check_writer.py", ["--help"], 0),
    ("goals_writer.py", ["--help"], 2),
    ("action_orchestrator.py", ["--help"], 0),
    ("preflight.py", ["--help"], 0),
]


def _root(fixture_root, tmp_path):
    root = tmp_path / "utf8-root"
    shutil.copytree(fixture_root, root)
    state = root / "state"
    (state / "open_items.md").write_text(
        "\n".join(
            f"- id: OI-00{i}\n  status: open\n  priority: {priority}\n"
            f"  description: Synthetic Sample 例文 🟢\n  deadline: 2020-01-01\n"
            for i, priority in enumerate(("P0", "P1", "P2"), 1)
        ), encoding="utf-8",
    )
    (state / "goals.md").write_text(
        "---\nstatus: red\nlast_updated: 2026-01-01\n---\nSynthetic Sample 例文 🔴 🟠 🟢 ≤\n",
        encoding="utf-8",
    )
    (root / "synthetic.jsonl").write_text("{}\n", encoding="utf-8")
    return root


def _run(root, tmp_path, script, args, *, forced=None):
    env = dict(os.environ)
    for name in ("PYTHONUTF8", "PYTHONIOENCODING", "PYTHONLEGACYWINDOWSSTDIO"):
        env.pop(name, None)
    if forced:
        env["PYTHONIOENCODING"] = forced
    home = tmp_path / "home"
    home.mkdir(exist_ok=True)
    env.update({"HOME": str(home), "USERPROFILE": str(home), "LOCALAPPDATA": str(home),
                "ARTHA_LOCAL_DIR": str(tmp_path / "local"), "ARTHA_LOCAL_DB": str(tmp_path / "queue.db"),
                "ARTHA_STATE_BACKUP_DIR": str(tmp_path / "backups"), "ARTHA_NO_REEXEC": "1"})
    args = [str(root / arg) if arg == "synthetic.jsonl" else arg for arg in args]
    return subprocess.run([sys.executable, "-B", str(root / "scripts" / script), *args],
                          cwd=root, env=env, capture_output=True, timeout=30)


def _assert_utf8(result, expected):
    assert result.returncode == expected, (result.returncode, result.stdout, result.stderr)
    assert b"UnicodeEncodeError" not in result.stdout + result.stderr
    assert b"Traceback" not in result.stderr
    result.stdout.decode("utf-8")
    result.stderr.decode("utf-8")


@pytest.mark.parametrize("script,args,expected", PASSIVE)
def test_t09_piped_passive_entries_and_help_are_utf8(fixture_root, tmp_path, script, args, expected):
    root = _root(fixture_root, tmp_path)
    normal = _run(root, tmp_path, script, args)
    _assert_utf8(normal, expected)
    help_result = _run(root, tmp_path, script, ["--help"])
    _assert_utf8(help_result, 2 if script in ("stale_banner.py", "state_guard.py") else 0)
    if script == "items_view.py":
        assert "🔴" in normal.stdout.decode("utf-8")
        assert "🟠" in normal.stdout.decode("utf-8")
        assert "🟢" in normal.stdout.decode("utf-8")
        assert "Sample 例文" in normal.stdout.decode("utf-8")
        assert "≤" in help_result.stdout.decode("utf-8")


@pytest.mark.parametrize("script,args,expected", WRITABLE)
def test_writable_entry_help_or_refusal_is_utf8(fixture_root, tmp_path, script, args, expected):
    root = _root(fixture_root, tmp_path)
    _assert_utf8(_run(root, tmp_path, script, args), expected)


def test_t10_items_forced_cp1252_still_outputs_utf8(fixture_root, tmp_path):
    root = _root(fixture_root, tmp_path)
    for args, expected in (([], 0), (["--help"], 0)):
        result = _run(root, tmp_path, "items_view.py", args, forced="cp1252")
        _assert_utf8(result, expected)
    assert "≤" in _run(root, tmp_path, "items_view.py", ["--help"], forced="cp1252").stdout.decode("utf-8")
