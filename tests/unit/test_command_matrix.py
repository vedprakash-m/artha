"""RF-17 command matrix and generated mapping parity."""
from __future__ import annotations

from pathlib import Path
import shlex
import sys
import re
import subprocess

import pytest

from command_manifest import (
    check_command_matrix,
    deep_catchup_aliases,
    load_command_matrix,
    render_router_table,
)
from catchup_core.contracts import BriefingFormat
from catchup_core.cli import parse_args
import generate_identity

ROOT = Path(__file__).resolve().parents[2]


def test_canonical_matrix_contains_current_command_surface():
    rows = load_command_matrix()
    bare = {row.bare for row in rows}
    assert any("brief" in value and "catch me up" in value for value in bare)
    assert any("scope-review" in value for value in bare)
    assert any("show everything" in value for value in bare)
    assert check_command_matrix() == []


def test_colon_commands_and_deprecated_slash_forms_are_separate():
    rows = load_command_matrix()
    assert all(not row.bare.lstrip().startswith("/") for row in rows)
    slash = {row.slash for row in rows}
    assert any("/brief" in value for value in slash)
    colon = {row.colon for row in rows}
    assert any("brief:flash" in value for value in colon)
    assert any("items:done" in value for value in colon)


def test_core_is_a_pointer_to_the_single_matrix_and_preserves_flags():
    core = (ROOT / "config" / "Artha.core.md").read_text(encoding="utf-8")
    assert "config/commands.md` is the single command matrix" in core
    assert "--read-only --advisory" in core
    assert "--read-only" in core
    assert "owner-terminal-only" not in core or "scope-review" in core


def test_generated_router_is_rendered_from_the_matrix():
    rendered = render_router_table()
    assert rendered == generate_identity._command_router_table()
    assert "`scope-review <source>`" in rendered
    assert "`show everything`" in rendered
    assert "/brief" not in rendered


def test_brief_formats_match_the_parser_and_keep_explicit_headline():
    brief = next(row for row in load_command_matrix() if "`brief`" in row.bare)
    documented = {
        value.removeprefix("brief:")
        for cell in brief.colon.split(",")
        if (value := cell.strip().strip("`")).startswith("brief:")
    }
    parsed = set()
    for fmt in BriefingFormat:
        args = parse_args(["catchup", "--format", fmt.value])
        parsed.add(args.format)

    assert parsed == {fmt.value for fmt in BriefingFormat}
    assert documented == parsed | {"everything"}
    assert "headline" in documented


def test_default_format_references_follow_d6():
    commands = (ROOT / "config" / "commands.md").read_text(encoding="utf-8")
    preflight = (ROOT / "config" / "workflow" / "preflight.md").read_text(encoding="utf-8")
    catchup = (ROOT / "config" / "workflow" / "catchup.md").read_text(encoding="utf-8")
    finalize = (ROOT / "config" / "workflow" / "finalize.md").read_text(encoding="utf-8")
    step16 = finalize.split("### Step 16 — Update health-check", 1)[1].split("### Step 17", 1)[0]

    assert "default: `standard` for 4–48h gaps" in commands
    assert "hours_elapsed < 4:" in preflight
    assert "briefing_format = \"flash\"" in preflight
    assert "hours_elapsed is unknown: briefing_format = \"standard\"" in preflight
    assert "unknown freshness" in preflight
    assert "briefing_format = \"standard\" # Use §8.1 Standard Briefing template" in catchup
    assert "new default" not in (ROOT / "config" / "briefing-formats.md").read_text(encoding="utf-8")
    for fmt in ("flash", "digest", "headline", "standard", "deep"):
        assert fmt in step16
    assert "format actually rendered in Step 11" in step16


def test_invalid_brief_format_fails_closed_at_parser():
    with pytest.raises(SystemExit):
        parse_args(["catchup", "--format", "not-a-format"])


def test_matrix_reports_brief_format_disagreement(monkeypatch):
    import command_manifest

    rows = load_command_matrix()
    brief = next(index for index, row in enumerate(rows) if "`brief`" in row.bare)
    rows[brief] = rows[brief]._replace(colon="`brief:standard`")
    monkeypatch.setattr(command_manifest, "load_command_matrix", lambda path=None: rows)

    errors = check_command_matrix()

    assert any("brief formats disagree with parser" in error for error in errors)


def test_matrix_reports_unavailable_parser_contract(monkeypatch):
    monkeypatch.setitem(sys.modules, "catchup_core.contracts", None)

    errors = check_command_matrix()

    assert any("cannot validate brief parser formats" in error for error in errors)


@pytest.mark.parametrize("alias", deep_catchup_aliases())
def test_everything_aliases_from_manifest_route_to_deep(alias):
    args = parse_args([*shlex.split(alias), "--shadow"])
    assert args.command == "catchup"
    assert args.everything is True


def test_builtin_deep_aliases_match_the_command_matrix():
    from catchup_core import cli

    assert cli._BUILTIN_DEEP_CATCHUP_ALIASES == deep_catchup_aliases()


@pytest.mark.parametrize("missing_manifest", [False, True])
def test_health_alias_never_routes_to_catchup(tmp_path, monkeypatch, missing_manifest):
    import command_manifest

    if missing_manifest:
        monkeypatch.setattr(command_manifest, "COMMANDS_PATH", tmp_path / "missing" / "commands.md")

    with pytest.raises(SystemExit) as exc:
        parse_args(["is", "everything", "OK"])

    assert exc.value.code == 2


def test_help_does_not_read_a_missing_command_matrix(tmp_path, monkeypatch):
    import command_manifest

    monkeypatch.setattr(command_manifest, "COMMANDS_PATH", tmp_path / "missing" / "commands.md")

    with pytest.raises(SystemExit) as exc:
        parse_args(["--help"])

    assert exc.value.code == 0


def test_deep_alias_help_uses_builtin_aliases_without_reading_manifest(tmp_path, monkeypatch):
    import command_manifest

    monkeypatch.setattr(command_manifest, "COMMANDS_PATH", tmp_path / "missing" / "commands.md")

    with pytest.raises(SystemExit) as exc:
        parse_args(["show", "everything", "--help"])

    assert exc.value.code == 0


@pytest.mark.parametrize("entry", [["show", "everything"], ["brief:everything"]])
def test_deep_aliases_fall_back_when_command_matrix_is_missing(tmp_path, monkeypatch, entry):
    import command_manifest

    monkeypatch.setattr(command_manifest, "COMMANDS_PATH", tmp_path / "synthetic-root" / "commands.md")

    args = parse_args([*entry, "--shadow"])

    assert args.command == "catchup"
    assert args.everything is True


def test_catchup_documents_describe_only_three_calls_and_private_draft():
    workflow = ROOT / "config" / "workflow"
    files = ("preflight.md", "fetch.md", "process.md", "reason.md", "finalize.md", "catchup.md")
    text = "\n".join((workflow / name).read_text(encoding="utf-8") for name in files)
    commands = (ROOT / "config" / "commands.md").read_text(encoding="utf-8")
    core = (ROOT / "config" / "Artha.core.md").read_text(encoding="utf-8")
    for call in ("--catchup start", "--catchup write", "--catchup finish"):
        assert call in text
        assert call in commands
    assert "--run-id" in text and "--expected-revision" in text and "--briefing" in text
    assert "evidence.jsonl" in text and "run_dir" in text
    assert "read-only" in text
    everywhere = text + commands + core + "".join(
        (ROOT / name).read_text(encoding="utf-8") for name in ("CLAUDE.md", "GEMINI.md", ".github/copilot-instructions.md"))
    assert "chat_app_check" not in everywhere and "text check" not in everywhere
    for obsolete in ("--stage-windows-briefing", "--finalize-windows-briefing",
                     "--begin-publication", "--finish-publication", "--publication-proposal",
                     "--composed-proposal", "--managed-phase", "--resume", "--cancel-publication",
                     "managed-complete", "LAST_CATCH_UP", "write_checkpoint("):
        assert obsolete not in text
    for source in (core, commands):
        assert "git push origin main" not in source
        assert "git pull origin main" not in source


def test_f4_new_path_documents_name_interpreters_once_and_use_py():
    workflow = ROOT / "config" / "workflow"
    catchup = (workflow / "catchup.md").read_text(encoding="utf-8")
    assert r'& "$env:USERPROFILE\.artha-venvs\.venv-win\Scripts\python.exe"' in catchup
    assert "~/.artha-venvs/.venv/bin/python" in catchup
    for name in ("catchup.md", "preflight.md", "fetch.md", "process.md", "reason.md", "finalize.md"):
        text = (workflow / name).read_text(encoding="utf-8")
        assert "python3 scripts/pipeline.py" not in text
        assert "python scripts/pipeline.py" not in text
    assert "PY scripts/pipeline.py --catchup start" in catchup


@pytest.mark.skipif(sys.platform != "win32", reason="requires Windows PowerShell")
def test_f4_every_documented_py_command_runs_in_powershell():
    text = (ROOT / "config" / "workflow" / "catchup.md").read_text(encoding="utf-8")
    documented = r'& "$env:USERPROFILE\.artha-venvs\.venv-win\Scripts\python.exe"'
    assert documented in text and "function PY" not in text
    prefix = documented.replace(r"$env:USERPROFILE\.artha-venvs\.venv-win\Scripts\python.exe", sys.executable)

    def run(script):
        return subprocess.run(["powershell.exe", "-NoProfile", "-Command", script], cwd=ROOT,
                              capture_output=True, text=True, encoding="utf-8", check=False)

    commands = set(re.findall(r"PY (scripts/[^\s`]+)", text))
    assert commands == {"scripts/pipeline.py", "scripts/write_refusals.py", "scripts/vault.py"}
    for command in sorted(commands):
        result = run(f"{prefix} {command} --help")
        assert result.returncode == 0, (command, result.stdout, result.stderr)

    line = next(item for item in text.splitlines() if "$text | PY" in item)
    setup = line.strip().strip("`.").split("$text | PY")[0]
    sent = "नमस्ते café 🔴 $HOME"
    reader = "import sys; print(sys.stdin.buffer.read().hex())"
    result = run(f"{setup}$text = '{sent}'; $text | {prefix} -c '{reader}'")
    assert bytes.fromhex(result.stdout.strip()).decode("utf-8-sig").rstrip("\r\n") == sent, result.stderr
