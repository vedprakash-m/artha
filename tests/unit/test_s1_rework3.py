"""REWORK 3: passive daily reads must preserve output and refuse bad options."""
from __future__ import annotations

import json
import re
import shutil
import sqlite3
import sys
from pathlib import Path

import pytest


def _minimal_queue(root):
    state = root / "state"
    state.mkdir(parents=True, exist_ok=True)
    path = state / "actions.db"
    with sqlite3.connect(path) as db:
        db.execute("""CREATE TABLE actions (
            id TEXT, action_type TEXT, domain TEXT, title TEXT, friction TEXT,
            min_trust INTEGER, expires_at TEXT, confidence REAL, status TEXT,
            created_at TEXT, sensitivity TEXT, parameters TEXT, description TEXT)""")
        db.execute("INSERT INTO actions VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)", (
            "synthetic-id", "reminder_create", "goals", "Synthetic action", "high", 2,
            "2030-01-01", 0.75, "pending", "2026-01-01", "critical",
            "age-encryption.org/v1 synthetic ciphertext", "synthetic encrypted description",
        ))
    return path


def test_sensitive_action_list_does_not_decrypt_columns(tmp_path, monkeypatch, capsys):
    import action_orchestrator
    import action_queue

    path = _minimal_queue(tmp_path)
    monkeypatch.setattr(action_queue.ActionQueue, "_resolve_db_path", lambda _root: path)
    monkeypatch.setattr(action_queue, "_decrypt_field", lambda *_: pytest.fail("decryption reached"))
    assert action_orchestrator.cmd_list(tmp_path) == 0
    output = capsys.readouterr()
    assert "Synthetic action" in output.out and "75%" in output.out
    assert "ciphertext" not in output.out + output.err and "Traceback" not in output.err


@pytest.mark.parametrize("format_name", ["flash", "standard", "digest"])
def test_dashboard_text_is_not_an_unavailable_sentinel(tmp_path, monkeypatch, capsys, format_name):
    import dashboard_view

    state = tmp_path / "state"
    state.mkdir()
    (state / "goals.md").write_text(
        "---\nstatus: red\nlast_updated: 2026-01-01\n---\nSynthetic not available text\n"
    )
    monkeypatch.setattr(dashboard_view, "_STATE_DIR", state)
    monkeypatch.setattr(dashboard_view, "_DASHBOARD_DOMAINS", ["goals"])
    monkeypatch.setattr(sys, "argv", ["dashboard_view.py", "--format", format_name])
    assert dashboard_view.main() == 0
    output = capsys.readouterr().out
    assert "Goals" in output
    if format_name == "flash":
        assert "🔴" in output and "No active alerts" not in output
    elif format_name == "standard":
        assert "🔴" in output and "2026-01-01" in output
    else:
        assert "Synthetic not available text" in output


def test_dashboard_absent_domain_is_omitted_like_base(tmp_path, monkeypatch, capsys):
    import dashboard_view

    state = tmp_path / "state"
    state.mkdir()
    monkeypatch.setattr(dashboard_view, "_STATE_DIR", state)
    monkeypatch.setattr(dashboard_view, "_DASHBOARD_DOMAINS", ["goals", "health"])
    monkeypatch.setattr(sys, "argv", ["dashboard_view.py"])
    assert dashboard_view.main() == 0
    assert capsys.readouterr().out == "_No domain state files found. Run a catch-up first._\n"
    (state / "goals.md").write_text("---\nstatus: green\n---\nSynthetic\n")
    assert dashboard_view.main() == 0
    output = capsys.readouterr().out
    assert "Goals" in output and "Health" not in output and "not available" not in output


def test_dashboard_unreadable_file_is_none_and_named(tmp_path, monkeypatch, capsys):
    import dashboard_view

    state = tmp_path / "state"
    state.mkdir()
    goals = state / "goals.md"
    goals.write_bytes(b"\xff")
    monkeypatch.setattr(dashboard_view, "_STATE_DIR", state)
    monkeypatch.setattr(dashboard_view, "_DASHBOARD_DOMAINS", ["goals"])
    monkeypatch.setattr(sys, "argv", ["dashboard_view.py"])
    assert dashboard_view._read_state_file("goals") is None
    assert dashboard_view.main() == 1
    assert "Goals" in capsys.readouterr().out


def test_pipeline_cancel_refuses_read_only_before_checkpoint(tmp_path, monkeypatch, capsys):
    import pipeline

    monkeypatch.setenv("ARTHA_PREFLIGHT_READ_ONLY", "1")
    monkeypatch.setattr(pipeline, "writer_fence", lambda *_: pytest.fail("writer fence reached"))
    monkeypatch.setattr(pipeline, "_progress_path", lambda: pytest.fail("checkpoint reached"))
    args = ["--cancel-publication", "--run-id", "synthetic", "--attempt", "1", "--cancel-reason", "synthetic"]
    assert pipeline.main(args) == 2
    assert "unrecognized" in capsys.readouterr().err


def test_action_list_reads_legacy_without_migrating(tmp_path, monkeypatch, capsys):
    import action_orchestrator
    import action_queue

    legacy = _minimal_queue(tmp_path)
    primary = tmp_path / "private" / "actions.db"
    monkeypatch.setattr(action_queue.ActionQueue, "_resolve_db_path", lambda _root: primary)
    assert action_orchestrator.cmd_list(tmp_path) == 0
    assert "Synthetic action" in capsys.readouterr().out
    assert legacy.exists() and not primary.exists() and not primary.parent.exists()


STRICT_CASES = [
    ("action_orchestrator.py", ["--list"], ["--lis"], ["--list", "--list"], ["--list", "--mcp"]),
    ("vault.py", ["status"], ["status", "--sta"], ["status", "status"], []),
    ("vault.py", ["health"], ["health", "--hea"], ["health", "health"], []),
    ("state_guard.py", ["check"], ["check", "--max-age", "48"], ["check", "check"], []),
    ("catchup_core/cli.py", ["health"], ["health", "--jso"], ["health", "--json", "--json"], []),
    ("career_search_view.py", ["--json"], ["--jso"], ["--json", "--json"], []),
    ("dashboard_view.py", ["--format", "flash"], ["--form"], ["--format", "flash", "--format", "digest"], []),
    ("diff_view.py", ["--since-session"], ["--since-sess"], ["--since-session", "--since-session"], []),
    ("domain_view.py", ["goals"], ["--bogus"], ["goals", "goals"], []),
    ("goals_view.py", ["--scope", "personal"], ["--sco"], ["--scope", "personal", "--scope", "personal"], []),
    ("items_view.py", ["--quick"], ["--qui"], ["--quick", "--quick"], []),
    ("power_half_hour_view.py", ["--format", "compact"], ["--form"], ["--format", "compact", "--format", "standard"], []),
    ("relationship_pulse_view.py", ["--format", "flash"], ["--form"], ["--format", "flash", "--format", "standard"], []),
    ("retrospective_view.py", ["--dry-run"], ["--dry"], ["--dry-run", "--dry-run"], []),
    ("scorecard_view.py", ["--format", "flash"], ["--form"], ["--format", "flash", "--format", "standard"], []),
    ("pr_manager.py", ["--view"], ["--vie"], ["--view", "--view"], []),
    ("eval_runner.py", ["--skills"], ["--ski"], ["--skills", "--skills"], []),
    ("stale_banner.py", ["--coverage-line"], ["--coverage-lin"], ["--coverage-line", "--coverage-line"], []),
    ("preflight.py", ["--read-only"], ["--read-on"], ["--read-only", "--read-only"], []),
    ("pipeline.py", ["--health"], ["--hea"], ["--health", "--health"], []),
    ("lib/local_paths.py", ["--read-eligible"], ["--read-elig"], ["--read-eligible", "--read-eligible"], []),
    ("handoff.py", ["verify"], ["verify", "--roo", "synthetic"], ["verify", "verify"], []),
]


def _normalize_comparison(text, root):
    text = text.replace(str(root), "<ROOT>").replace(str(root).replace("\\", "/"), "<ROOT>")
    text = text.replace(str(root).replace("\\", "\\\\"), "<ROOT>")
    text = re.sub(r"(?<=_Generated: )\d{4}-\d\d-\d\d \d\d:\d\d UTC", "<TIME>", text)
    text = re.sub(r"(?<=_Rendered by domain_view.py · )\d{4}-\d\d-\d\d \d\d:\d\d UTC", "<TIME>", text)
    text = re.sub(r"(?<=VAULT STATUS — )\d{4}-\d\d-\d\d \d\d:\d\d:\d\d", "<TIME>", text)
    text = re.sub(r"(?<=· )(?:January|February|March|April|May|June|July|August|September|October|November|December) \d+, \d{4}", "<DATE>", text)
    text = re.sub(r"(?:January|February|March|April|May|June|July|August|September|October|November|December) \d{4}(?=\n|\.)", "<MONTH>", text)
    text = re.sub(r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d(?:\.\d+)?(?:Z|[+-]\d\d:\d\d)", "<STAMP>", text)
    text = re.sub(r"age: ✓ (?:v[\d.]+|installed \(version (?:unprobed|verified)\))", "age: ✓ <AGE>", text)
    text = text.replace("\\\\", "\\").replace("\\", "/")
    return re.sub(r"(?<=<ROOT>)/+", "/", text)


@pytest.mark.parametrize("name,case", json.loads(
    Path(__file__).with_name("s1_base_outputs.json").read_text(encoding="utf-8")
).items())
def test_passive_output_matches_base(fixture_root, s1_run, tmp_path, name, case):
    root = tmp_path / "comparison"
    shutil.copytree(fixture_root, root)
    (root / "state" / "goals.md").write_text(
        "---\nstatus: green\nlast_updated: 2026-01-01\n---\nSynthetic\n"
    )
    if name == "goals":
        (root / "config" / "state_registry.yaml").write_text(
            'state_files:\n  - path: "state/goals.md"\n', encoding="utf-8"
        )
    (root / "synthetic.jsonl").write_text("{}\n")
    args = list(case["args"])
    if name == "local":
        args[-1] = str(root / "synthetic.jsonl")
    result, attempts = s1_run(root, tmp_path, case["script"], args)
    assert attempts == [], (name, attempts)
    output = [result.returncode, _normalize_comparison(result.stdout, root),
              _normalize_comparison(result.stderr, root)]
    if name == "action":
        assert "age private key" in case["base"][2]
        assert output[2] == ""
        assert output[:2] == case["base"][:2]
    else:
        if name == "vault":
            import foundation

            names = [domain for domain, _ext in foundation._normalize_sensitive_files(
                foundation.get_config()["SENSITIVE_FILES"])]
            rows = re.findall(r"  \[MISSING\]   (\S+) — no \.md or \.md\.age found", output[1])
            assert rows == names
            for index, domain in enumerate(rows):
                output[1] = output[1].replace(
                    f"  [MISSING]   {domain} —", f"  [MISSING]   domain_{chr(97 + index)} —", 1,
                )
        base = case["base"]
        if name == "scorecard" and (root / "scripts" / "work_reader.py").is_file():
            stdout = base[1].replace("Work is not included yet", "no reflection data")
            base = (base[0], stdout, base[2])
        assert output == [base[0], *[_normalize_comparison(value, root) for value in base[1:]]], name


@pytest.mark.parametrize("script,valid,abbrev,duplicate,conflict", STRICT_CASES)
def test_t15_inventory_options_refuse_before_effects(fixture_root, tmp_path, script, valid, abbrev, duplicate, conflict):
    import subprocess

    home = tmp_path / "home"
    home.mkdir()
    env = {"HOME": str(home), "USERPROFILE": str(home), "LOCALAPPDATA": str(home),
           "ARTHA_LOCAL_DIR": str(tmp_path / "local"), "ARTHA_NO_REEXEC": "1", "PYTHONUTF8": "1"}
    for args in ([*valid, "--bogus"], abbrev, duplicate, conflict):
        if not args:
            continue
        result = subprocess.run([sys.executable, "-B", str(fixture_root / "scripts" / script), *args],
                                cwd=fixture_root, env={**__import__("os").environ, **env},
                                capture_output=True, text=True, encoding="utf-8", timeout=20)
        assert result.returncode == 2, (script, args, result.stdout, result.stderr)
        assert not (tmp_path / "local").exists()
