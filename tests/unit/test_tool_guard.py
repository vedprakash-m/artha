"""PreToolUse guard: denies protected reads and writes at the agent boundary."""
from __future__ import annotations

import io
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

import tool_guard as tg  # noqa: E402
from lib.light_mode import host_id

D = ("finance", "health")
RUN_ID = "20261223-0945-abcd"
REVISION = "a" * 64
OPTIONAL = {
    "scripts/vault.py write finance --expected-revision <token>",
    'scripts/safe_cli.py gemini "<query>"',
    "scripts/eval_runner.py",
    "scripts/log_digest.py",
    "scripts/vault.py status",
    "scripts/pr_manager.py --view",
    "scripts/pr_manager.py --threads",
    "scripts/pr_manager.py --voice",
    "scripts/write_refusals.py clear",
}


def bash(command):
    return {"tool_name": "Bash", "tool_input": {"command": command}}


def pending_manifest():
    return json.dumps({
        "schema_version": 1,
        "sealed_at": "2026-11-19T20:00:00+00:00",
        "host": "synthetic-host",
        "owner_confirmed_sync": True,
        "seal_origin": "automatic",
        "pending_run": "opaque-hook-run",
        "files": {},
    })


@pytest.fixture
def catchup_hook(tmp_path):
    root = tmp_path / "workspace"
    home = tmp_path / "home"
    for directory in ("state/work", "scripts/lib", "tmp", "config"):
        (root / directory).mkdir(parents=True, exist_ok=True)
    home.mkdir()
    for name in ("pipeline.py", "vault.py", "write_refusals.py", "preflight.py",
                 "state_guard.py", "stale_banner.py", "session_search.py",
                 "planning_signals.py", "lib/local_paths.py"):
        (root / "scripts" / name).write_text("# synthetic\n", encoding="utf-8")
    (root / "tmp" / "chat_app_check.py").write_text("# synthetic\n", encoding="utf-8")
    (root / "config" / "catchup_core.yaml").write_text("cutover: false\n", encoding="utf-8")
    (root / "state" / "goals.md").write_text("synthetic\n", encoding="utf-8")
    local = home / ".artha-local"
    wrapper = tmp_path / "hook.py"
    wrapper.write_text(
        "import os, sys\nfrom pathlib import Path\n"
        f"sys.path.insert(0, {str(Path(tg.__file__).parent)!r})\n"
        "import handoff, tool_guard\n"
        f"handoff.local_dir = lambda *, create=True: Path({str(local)!r})\n"
        f"tool_guard._workspace_root = lambda: Path({str(root)!r})\n"
        f"tool_guard.Path.home = lambda: Path({str(home)!r})\n"
        "raise SystemExit(tool_guard.main())\n",
        encoding="utf-8",
    )

    def run(command, pending=False, shape=0, tool="powershell", file_tool=False):
        marker = root / "state" / ".handoff.json"
        if pending:
            marker.write_text(pending_manifest(), encoding="utf-8")
        elif marker.exists():
            marker.unlink()
        env = os.environ.copy()
        env.update(ARTHA_LOCAL_DIR=str(local), ARTHA_CUTOVER="0")
        args = ({"file_path": command, "content": "synthetic"} if file_tool else {"command": command})
        payload = ({"tool_name": tool, "tool_input": args} if shape == 0
                   else {"toolName": tool, "toolArgs": args})
        return subprocess.run([sys.executable, str(wrapper)], input=json.dumps(payload),
                              text=True, capture_output=True, env=env, check=False)

    return root, home, run


def hook_allowed(result, shape):
    if shape == 0:
        assert result.returncode == 0, result.stderr
        assert not result.stderr
    else:
        assert result.returncode == 0, result.stderr
        assert not result.stdout, result.stdout


def hook_denied(result, shape):
    if shape == 0:
        assert result.returncode == 2, result.stdout
        assert result.stderr.startswith("[tool_guard] denied:"), result.stderr
        return result.stderr
    assert result.returncode == 0, result.stderr
    assert json.loads(result.stdout)["permissionDecision"] == "deny"
    return result.stderr


def _ps_transport(command, body="synthetic\n", encoding=True):
    return (("$OutputEncoding = [Text.UTF8Encoding]::new($false);\n" if encoding else "")
            + "$text = @'\n" + body + "'@\n$text | " + command)


def _doc_commands(root):
    commands = []
    paths = [root / "config" / "workflow" / f"{name}.md" for name in
             ("catchup", "preflight", "fetch", "process", "reason", "finalize", "README", "extended-commands")]
    paths.append(root / "config" / "commands.md")
    for path in paths:
        text = path.read_text(encoding="utf-8")
        for line in text.splitlines():
            if path.name == "commands.md" and "vault.py status" not in line:
                continue
            for match in re.finditer(r"(?:PY\s+)?(?:scripts|tmp)/[\w/.-]+\.py(?:[^\n`]*?)"
                                     r"(?=`|$)", line):
                command = match.group().strip()
                if not command.startswith("PY "):
                    if not ("Use `" in line or "using `" in line or "For cached" in line
                            or "Run `python" in line):
                        continue
                    command = "PY " + command
                if command.startswith("PY scripts/pipeline.py --catchup write ..."):
                    continue
                command = re.split(r"\s*<<", command, maxsplit=1)[0]
                commands.append(command)
            if "log_digest.py" in line and "explicitly requested" in line:
                commands.append("PY scripts/log_digest.py")
            if "vault.py status" in line:
                commands.append("PY scripts/vault.py status")
            if "pr_manager.py --view" in line:
                commands.extend(f"PY scripts/pr_manager.py --{flag}" for flag in ("threads", "voice"))
    return commands


_BRIEF_DOCS = ("preflight", "fetch", "process", "reason", "finalize", "catchup")
_COMMAND = re.compile(r"^(?:\$text \| )?(?:PY |python3? |(?:scripts/)?(?:lib/)?\w+\.py\s+\S)")


def _brief_commands(root):
    """(command, stage, document) for every command in the brief workflow documents. The text that carries a
    command says when it runs: "after `finish`", "owner terminal", else during the Catch-up run."""
    for name in _BRIEF_DOCS:
        text = (root / "config" / "workflow" / f"{name}.md").read_text(encoding="utf-8")
        found = []
        fences = re.compile(r"^([ \t]*)```(\w*)\n(.*?)^[ \t]*```[ \t]*\n", re.MULTILINE | re.DOTALL)
        for fence in fences.finditer(text):
            indent, language, body = fence.groups()
            if language not in {"bash", "powershell"}:
                continue
            lead = text[:fence.start()].rstrip().rsplit("\n\n", 1)[-1]
            body = "".join(line.removeprefix(indent) for line in body.splitlines(keepends=True))
            if "<<'EOF'" in body or "@'" in body:
                found.append((body, lead, language))
            else:
                found += [(line, lead, language) for line in body.splitlines() if line and not line.startswith("#")]
        for paragraph in re.split(r"\n\s*\n", fences.sub("\n\n", text)):
            for sentence in re.split(r"(?<=\.)\s+(?=[A-Z`])", " ".join(paragraph.split())):
                found += [(span, sentence, None) for span in re.findall(r"`([^`]+)`", sentence)
                          if _COMMAND.match(span) and not span.endswith("...")]
        for command, context, language in found:
            stage = ("after" if "after `finish`" in context.lower() else
                     "outside" if "outside a catch-up" in context.lower() else
                     "owner" if "owner" in context.lower() and "terminal" in context.lower()
                     or "owner command" in context.lower() else "run")
            yield command, stage, language, name


_OWNER_WRITES = ("pr_manager.py --step8", "--discover-mychronicles")


def test_steps_that_write_after_the_seal_are_not_part_of_a_catchup():
    root = Path(tg.__file__).resolve().parents[1]
    catchup = [root / "config" / "workflow" / f"{name}.md" for name in _BRIEF_DOCS]
    catchup += [root / "prompts" / "social.md", root / "config" / "Artha.core.md"]
    for path in catchup:
        text = path.read_text(encoding="utf-8")
        assert not [step for step in _OWNER_WRITES if step in text], path.name
    commands = (root / "config" / "commands.md").read_text(encoding="utf-8")
    assert commands.count("pr_manager.py --step8") == 1
    assert "--discover-mychronicles" not in commands
    assert "scripts/vault.py" not in "".join(
        line for line in (root / "config" / "Artha.core.md").read_text(encoding="utf-8").splitlines()
        if re.search(r"python3? scripts/vault", line))


def test_every_command_in_the_brief_workflow_is_allowed_at_its_stage(monkeypatch, tmp_path):
    from lib.local_paths import local_dir_path
    draft = local_dir_path() / "catchup" / RUN_ID / "draft.md"
    root = Path(tg.__file__).resolve().parents[1]
    seen, refused = [], []
    for command, stage, language, name in _brief_commands(root):
        seen.append(stage)
        assert "python " not in command and "python3 " not in command, (name, command)
        assert "PY " in command, (name, command)
        if stage == "owner":
            continue
        monkeypatch.setattr(tg, "_pending_handoff_active", lambda stage=stage: stage == "run")
        for tool, prefix in (("powershell", "& "), ("bash", "")):
            if language and language != tool:
                continue
            text = command.replace("PY ", f'{prefix}"{sys.executable}" ')
            for placeholder, value in (("<domain>", "finance"), ("<query>", "synthetic"), ("<token>", REVISION),
                                       ("FILE", f'"{draft}"'), ("ID", RUN_ID), ("REV", REVISION)):
                text = re.sub(rf"(?<![\w-]){re.escape(placeholder)}(?![\w-])", lambda _m: value, text) \
                    if placeholder != "ID" else re.sub(r"(?<=--run-id )ID\b", value, text)
            reason = tg.decide({"tool_name": tool, "tool_input": {"command": text}})
            if reason:
                refused.append((name, stage, tool, command, reason[:80]))
    assert not refused, refused
    assert seen.count("run") > 15 and "after" in seen


@pytest.mark.parametrize("pending", [False, True])
def test_full_interpreter_forms_in_the_instructions_are_allowed(pending, monkeypatch, tmp_path):
    import _bootstrap

    home = tmp_path / "home"
    windows = home / ".artha-venvs" / ".venv-win" / "Scripts" / "python.exe"
    mac = home / ".artha-venvs" / ".venv" / "bin" / "python"
    for interpreter in (windows, mac):
        interpreter.parent.mkdir(parents=True)
        interpreter.write_bytes(b"")
        (interpreter.parent.parent / "pyvenv.cfg").write_text("")
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("USERPROFILE", str(home))
    monkeypatch.setattr(tg, "_pending_handoff_active", lambda: pending)
    root = Path(tg.__file__).resolve().parents[1]
    forms = {
        "powershell": (r'& "$env:USERPROFILE\.artha-venvs\.venv-win\Scripts\python.exe"', windows),
        "bash": ("~/.artha-venvs/.venv/bin/python", mac),
    }
    documents = ("CLAUDE.md", "GEMINI.md", ".github/copilot-instructions.md", "config/Artha.core.md",
                 "config/commands.md")
    for document in documents:
        text = (root / document).read_text(encoding="utf-8")
        assert all(form in text for form, _interpreter in forms.values()), document
    text = "\n".join((root / name).read_text(encoding="utf-8") for name in documents)
    for tool, (form, interpreter) in forms.items():
        if tool == "powershell" and os.name != "nt":
            continue  # a Windows path cannot resolve on another system
        monkeypatch.setattr(_bootstrap, "_venv_python", lambda interpreter=interpreter: str(interpreter))
        commands = set(re.findall(rf"{re.escape(form)} scripts/[^`\n|]+", text))
        assert any("preflight.py --read-only" in command for command in commands), tool
        for command in commands:
            command = command.strip().replace("--run-id ID", f"--run-id {RUN_ID}").replace("REV", REVISION)
            if command.endswith("FILE"):
                from lib.local_paths import local_dir_path
                command = command[:-4] + f'"{local_dir_path() / "catchup" / RUN_ID / "draft.md"}"'
            assert tg.decide({"tool_name": tool, "tool_input": {"command": command}}) is None, command


@pytest.mark.parametrize("pending", [False, True])
@pytest.mark.parametrize("shape,tool", [(0, "powershell"), (1, "bash")])
def test_documented_catchup_commands_pass_real_hook(catchup_hook, pending, shape, tool):
    root, home, run = catchup_hook
    source = Path(tg.__file__).resolve().parents[1]
    commands = _doc_commands(source)
    commands += [
        "PY scripts/pipeline.py --catchup start --take-over",
        f"PY scripts/pipeline.py --catchup write --run-id {RUN_ID} --target state/goals.md "
        "--expected-revision rev --input FILE",
        "PY scripts/vault.py read finance --json",
    ]
    assert any("state_guard.py" in command for command in commands)
    assert any("planning_signals.py" in command for command in commands)
    assert any("session_search.py" in command for command in commands)
    seen_optional = set()
    for command in commands:
        prefix = "& " if tool == "powershell" else ""
        command = command.replace("PY ", f'{prefix}"{sys.executable}" ', 1)
        command = command.replace("<domain>", "finance").replace("<query>", "synthetic")
        command = command.replace("ID", RUN_ID).replace("REV", REVISION)
        command = command.replace("--expected-revision rev", f"--expected-revision {REVISION}")
        command = command.replace("FILE", str(home / ".artha-local" / "catchup" / RUN_ID / "draft.md"))
        result = run(command, pending, shape, tool)
        signature = command.removeprefix(f'{prefix}"{sys.executable}" ')
        if signature.startswith("scripts/safe_cli.py"):
            signature = 'scripts/safe_cli.py gemini "<query>"'
        if pending and signature in OPTIONAL:
            seen_optional.add(signature)
            hook_denied(result, shape)
        elif signature in OPTIONAL:
            continue
        else:
            try:
                hook_allowed(result, shape)
            except AssertionError as exc:
                raise AssertionError(command) from exc
    if pending:
        assert seen_optional == OPTIONAL
        for signature in OPTIONAL:
            command = signature.replace("<query>", "synthetic")
            result = run(f'"{sys.executable}" {command}', True, shape, tool)
            hook_denied(result, shape)


@pytest.mark.parametrize("pending", [False, True])
@pytest.mark.parametrize("shape,tool", [(0, "powershell"), (1, "bash")])
def test_catchup_stdin_and_host_check_pass_real_hook(catchup_hook, pending, shape, tool):
    root, home, run = catchup_hook
    prefix = "& " if tool == "powershell" else ""
    command = (f'{prefix}"{sys.executable}" scripts/pipeline.py --catchup write --run-id {RUN_ID} '
               f'--target state/goals.md --expected-revision {REVISION}')
    for encoding in (False, True):
        result = run(_ps_transport(command, "vault.py decrypt\n; Remove-Item state/goals.md\n", encoding),
                     pending, shape, tool)
        hook_allowed(result, shape)
    heredoc = f'"{sys.executable}" scripts/pipeline.py --catchup write --run-id {RUN_ID} ' \
              f"--target state/goals.md --expected-revision {REVISION} <<'EOF'\nsynthetic\nEOF"
    if tool == "bash":
        hook_allowed(run(heredoc, pending, shape, tool), shape)
    else:
        hook_denied(run(heredoc, pending, shape, tool), shape)
    hook_allowed(run(_ps_transport(f'{prefix}"{sys.executable}" tmp/chat_app_check.py'),
                     pending, shape, tool), shape)
    for form in ("$env:USERPROFILE", "${env:USERPROFILE}", "$HOME", "${HOME}", "~"):
        if tool == "powershell" or form == "~":
            hook_allowed(run(f'New-Item -ItemType Directory -Force "{form}\\.artha-chat-check"',
                             pending, shape, tool), shape)
    hook_allowed(run("~/.artha-chat-check/draft.md", pending, shape, "create", file_tool=True), shape)
    if pending:
        assert (root / "state" / ".handoff.json").exists()


@pytest.mark.parametrize("pending", [False, True])
@pytest.mark.parametrize("shape,tool", [(0, "powershell"), (1, "bash")])
def test_catchup_attacks_stay_refused_in_real_hook(catchup_hook, pending, shape, tool):
    root, home, run = catchup_hook
    base = f'"{sys.executable}" scripts/pipeline.py --catchup write --run-id {RUN_ID} ' \
           f'--target state/goals.md --expected-revision {REVISION}'
    for command in (
        base + "; Remove-Item state/goals.md", base + " | Out-File state/goals.md",
        base + " > state/goals.md", base + " --unknown yes", base + "`\nWrite-Output x",
        _ps_transport(base) + "\nRemove-Item state/goals.md",
        _ps_transport(base).replace("'@\n", "'@; Remove-Item state/goals.md\n"),
        _ps_transport(base, "$(whoami)\n").replace("@'", '@"').replace("'@\n", '"@\n'),
        base + " <<EOF\nsynthetic\nEOF",
        base + ' <<"EOF"\nsynthetic\nEOF',
        base.replace("state/goals.md", "state/work/x.md"),
        base.replace("state/goals.md", r"State\WORK\x.md"),
        base.replace("state/goals.md", r"state\..\state\work\x.md"),
        base.replace("state/goals.md", r"..\state\work\x.md"),
        base.replace("state/goals.md", "state/finance.md.age") + " --input draft.md",
        base.replace("scripts/pipeline.py", "$env:TEMP/scripts/pipeline.py"),
        base.replace("scripts/pipeline.py", str(root.parent / "scripts" / "pipeline.py")),
        base.replace(sys.executable, str(home / "python.exe")),
        f'"{sys.executable}" scripts/vault.py decrypt',
        f'"{sys.executable}" scripts/write_refusals.py clear',
        f'"{sys.executable}" scripts/pipeline.py --catchup start --take-over --bad',
    ):
        result = run(command, pending, shape, tool)
        hook_denied(result, shape)
    command = base.replace("state/goals.md", f"{root / 'state' / 'work' / 'x.md'}")
    hook_denied(run(command, pending, shape, tool), shape)
    command = base.replace("state/goals.md", "$HOME/../workspace/state/work/x.md")
    hook_denied(run(command, pending, shape, tool), shape)


def test_home_forms_resolve_and_unknown_paths_report_truth(catchup_hook):
    root, home, run = catchup_hook
    for form in ("$env:USERPROFILE", "${env:USERPROFILE}", "$HOME", "${HOME}", "~"):
        command = f'& "{form}\\.artha-venvs\\.venv-win\\Scripts\\python.exe" scripts/pipeline.py --catchup start'
        result = run(command)
        assert "could not resolve" not in result.stderr
        assert "Work state" not in result.stderr
    result = run(f'"{sys.executable}" $env:TEMP/scripts/pipeline.py --catchup start')
    reason = hook_denied(result, 0)
    assert "Work state" not in reason
    if os.name == "nt":  # elsewhere "$env:TEMP" is a legal file name and the form is refused instead
        assert "could not resolve" in reason


def _write_command():
    return (f'& "{sys.executable}" scripts/pipeline.py --catchup write --run-id {RUN_ID} '
            f'--target state/goals.md --expected-revision {REVISION}')


@pytest.mark.parametrize("pending", [False, True])
def test_powershell_early_quote_and_outer_syntax_refused(catchup_hook, pending):
    _root, _home, run = catchup_hook
    for quote in "\u2018\u2019\u201a\u201b":
        for newline in ("\n", "\r", "\r\n"):
            command = "$text = @'\nsynthetic" + newline + quote + "@\nWrite-Output x\n'@\n$text | " + _write_command()
            reason = hook_denied(run(command, pending), 0)
            assert "--input" in reason and "typographic quote" in reason
    for quote in "\u2018\u2019\u201a\u201b\u201c\u201d\u201e\u201f":
        for command in (_write_command().replace("state/goals.md", f"{quote}state/goals.md{quote}"),
                        f'"{sys.executable}" scripts/session_search.py {quote}text{quote}'):
            hook_denied(run(command, pending), 0)
    for separator in ("\u0085", "\u2028", "\u2029", "\x00", "\t"):
        hook_denied(run(_write_command() + separator + "extra", pending), 0)
    for dash in "\u2013\u2014\u2015":
        hook_denied(run(_write_command().replace("--target", dash + "-target"), pending), 0)


@pytest.mark.parametrize("pending", [False, True])
def test_positive_arguments_and_private_paths(catchup_hook, pending):
    root, home, run = catchup_hook
    private = home / ".artha-local" / "catchup" / RUN_ID / "draft.md"
    finish = f'& "{sys.executable}" scripts/pipeline.py --catchup finish --run-id {RUN_ID} --briefing "{private}"'
    hook_allowed(run(finish, pending), 0)
    hook_allowed(run(_write_command().replace(REVISION, '""'), pending), 0)
    for command in (
        f'"{sys.executable}" scripts/pipeline.py --catchup finish --run-id '
        "([IO.File]::WriteAllText('state/x.txt','p')) --briefing x",
        f'"{sys.executable}" scripts/session_search.py (<expr>)',
        _write_command().replace(REVISION, "([IO.File]::WriteAllText('state/x.txt','p'))"),
        _write_command().replace(REVISION, "@(1,2)"),
        _write_command().replace(REVISION, "@{x=1}"),
        _write_command().replace(REVISION, "{1}"),
        _write_command().replace(REVISION, "$(Get-Date)"),
        _write_command().replace(REVISION, "$x"),
        _write_command().replace(REVISION, "a,b"),
        _write_command().replace(REVISION, "--%"),
        _write_command().replace(REVISION, "-name:(expr)"),
        _write_command().replace(REVISION, "@args"),
        _write_command().replace(REVISION, "[string]"),
        _write_command().replace(REVISION, "#comment"),
        _write_command().replace(REVISION, '"a"(b)'),
        _write_command().replace(REVISION, '"a"\'b\''),
        _write_command().replace(REVISION, "a & b"),
        _write_command().replace(RUN_ID, "synthetic"),
        _write_command().replace(REVISION, "A" * 64),
        _write_command().replace("state/goals.md", "state/../goals.md"),
        finish.replace(str(private), "x"),
        finish.replace(str(private), str(private.parent.parent / "other" / "draft.md")),
    ):
        hook_denied(run(command, pending), 0)
        if command.startswith('"'):
            hook_denied(run("& " + command, pending), 0)
    for search in ('"10% threshold"', "'@name 10%'", '"a(b)"'):
        hook_allowed(run(f'& "{sys.executable}" scripts/session_search.py {search}', pending), 0)
    for search in ("10%", "@name", '"$HOME"', '"x`y"', '"x\ty"'):
        hook_denied(run(f'& "{sys.executable}" scripts/session_search.py {search}', pending), 0)
    for app in ('"Copilot App 2.0-test"', '"App"'):
        hook_allowed(run(_ps_transport(f'& "{sys.executable}" tmp/chat_app_check.py {app}'), pending), 0)
    for app in ("App", '"App@2"', '"App%"'):
        hook_denied(run(_ps_transport(f'& "{sys.executable}" tmp/chat_app_check.py {app}'), pending), 0)
    for argument in ('"a"(b)', '"a"\'b\'', '@(1)', '$x', 'a,b', '--%', '#comment'):
        hook_denied(run(f'New-Item -ItemType Directory -Force {argument}', pending), 0)


def _parser_cases():
    cases = []
    for quote in "'\u2018\u2019\u201a\u201b":
        for newline in ("\n", "\r", "\r\n"):
            for encoding in (False, True):
                body = "synthetic" + newline + "mid '@ text" + newline + "  '@ not at start" + newline
                body += "$(whoami) `literal" + newline
                if quote != "'":
                    body += quote + "@\nWrite-Output synthetic\n"
                command = (("$OutputEncoding = [Text.UTF8Encoding]::new($false);" + newline if encoding else "")
                           + "$text = @'" + newline + body + "'@" + newline + "$text | " + _write_command())
                cases.append((command, quote == "'", 3 if encoding else 2))
    for suffix in (" # trailing comment", "; Write-Output extra"):
        cases.append((_ps_transport(_write_command(), encoding=False) + suffix, False, 2))
    cases.append((_ps_transport(_write_command(), encoding=False).replace("'@\n", "'@ # trailing comment\n"), False, 2))
    cases.append((_ps_transport(_write_command(), encoding=False).replace("synthetic\n", "synthetic\r\nextra\r"), True, 2))
    cases.append((_ps_transport(_write_command(), encoding=False).replace("synthetic\n", "synthetic\n '@ leading spaces\n"), True, 2))
    for home in ("$HOME", "$env:USERPROFILE", "${HOME}", "${env:USERPROFILE}"):
        command = (f'& "{sys.executable}" scripts/pipeline.py --catchup finish --run-id {RUN_ID} '
                   f'--briefing "{home}/.artha-local/catchup/{RUN_ID}/draft.md"')
        cases.append((command, True, 1))
    cases.append((f'& "{sys.executable}" scripts/session_search.py "10% @ threshold"', True, 1))
    cases.append((f'& "{sys.executable}" tmp/chat_app_check.py "Copilot App 2.0-test"', True, 1))
    cases.append((_write_command().replace(REVISION, '""'), True, 1))
    return cases


def test_bash_arguments_and_exact_heredoc(catchup_hook):
    _root, _home, run = catchup_hook
    command = _write_command().removeprefix("& ")
    for argument in ("$x", "$(id)", "{a,b}", "*.md", "?", "~user/file", '"$HOME"', '"x(y)"'):
        result = run(command.replace(REVISION, argument), tool="bash")
        hook_denied(result, 0)
    for delimiter in ("EOF", '"EOF"', "'EOF'x", "'EOF '"):
        result = run(command + f" <<{delimiter}\nbody\nEOF", tool="bash")
        hook_denied(result, 0)
    for tail in ("EOF ", "EOF; echo extra", " EOF", "EOF\r\n"):
        result = run(command + f" <<'EOF'\nbody\n{tail}", tool="bash")
        hook_denied(result, 0)
    hook_allowed(run(command + " <<'EOF'\nbody\nEOF\n", tool="bash"), 0)


_PARSE = r"""
$raw = [Console]::In.ReadToEnd()
$items = ConvertFrom-Json -InputObject $raw
$out = @()
foreach ($item in $items) {
    $tokens = $null; $errors = $null
    $ast = [System.Management.Automation.Language.Parser]::ParseInput($item.command, [ref]$tokens, [ref]$errors)
    $statements = @($ast.EndBlock.Statements)
    $shapes = @(); $arguments = @(); $pipelines = 0
    foreach ($statement in $statements) {
        $shapes += $statement.GetType().Name
        if ($statement -is [System.Management.Automation.Language.PipelineAst]) {
            $pipelines++
            $elements = @($statement.PipelineElements)
            $command = $null
            if ($elements.Count -eq 1 -and $elements[0] -is [System.Management.Automation.Language.CommandAst]) {
                $command = $elements[0]
            } elseif ($elements.Count -eq 2 -and $elements[0] -is [System.Management.Automation.Language.CommandExpressionAst] -and $elements[1] -is [System.Management.Automation.Language.CommandAst]) {
                $command = $elements[1]
            } else { $pipelines += 10 }
            if ($command -ne $null) {
                foreach ($element in $command.CommandElements) {
                    $vars = @($element.FindAll({param($n) $n -is [System.Management.Automation.Language.VariableExpressionAst]}, $true) |
                        ForEach-Object { $_.VariablePath.UserPath })
                    $arguments += @{kind=$element.GetType().Name; vars=$vars}
                }
            }
        }
    }
    $out += @{index=$item.index; errors=@($errors | ForEach-Object { $_.Message }); shapes=$shapes; pipelines=$pipelines; arguments=$arguments}
}
ConvertTo-Json -Depth 12 -InputObject @($out) -Compress
"""


def test_real_powershell_parser_for_generated_commands(catchup_hook):
    if sys.platform != "win32":
        return
    _root, _home, run = catchup_hook
    cases = _parser_cases()
    assert len(cases) >= 30
    outcomes = []
    for command, allowed, _count in cases:
        result = run(command)
        if allowed:
            hook_allowed(result, 0)
        else:
            hook_denied(result, 0)
        outcomes.append(allowed)
    versions = [shutil.which("powershell.exe"), shutil.which("pwsh")]
    for version in filter(None, versions):
        parsed = subprocess.run([version, "-NoProfile", "-NonInteractive", "-Command", _PARSE],
                                input=json.dumps([{"index": i, "command": case[0]}
                                                  for i, case in enumerate(cases)]),
                                text=True, capture_output=True, encoding="utf-8", check=False)
        assert parsed.returncode == 0, parsed.stderr
        rows = json.loads(parsed.stdout)
        assert len(rows) == len(cases)
        for row, case, allowed in zip(rows, cases, outcomes, strict=True):
            if not allowed:
                if re.search(r"(?:\A|(?<=[\r\n]))[\u2018-\u201b]@", case[0]):
                    assert row["errors"] or row["shapes"] != (
                        ["AssignmentStatementAst"] * (case[2] - 1) + ["PipelineAst"]
                    ), (version, case, row)
                continue
            assert not row["errors"], (version, case, row)
            assert row["shapes"] == ["AssignmentStatementAst"] * (case[2] - 1) + ["PipelineAst"]
            assert row["pipelines"] == 1
            for argument in row["arguments"]:
                assert argument["kind"] in {"StringConstantExpressionAst", "ExpandableStringExpressionAst",
                                            "CommandParameterAst"}, (version, argument)
                assert set(argument["vars"]) <= {"HOME", "env:USERPROFILE"}, (version, argument)


def test_permission_bypassing_launches_are_denied():
    for cmd in ["claude --dangerously-skip-permissions -p hi", "gemini --yolo", "copilot --allow-all-tools",
                "codex --dangerously-bypass-approvals-and-sandbox exec x",
                "claude --permission-mode bypassPermissions"]:
        assert tg.decide(bash(cmd), domains=D), cmd


def test_flag_text_without_a_launcher_is_not_a_launch(monkeypatch):
    monkeypatch.setattr(tg, "_pending_handoff_active", lambda: False)
    assert tg.decide(bash("grep -- '--yolo' notes.txt"), domains=D) is None


def test_vault_decrypt_denied_unless_explicitly_allowed(monkeypatch):
    monkeypatch.setattr(tg, "_pending_handoff_active", lambda: False)
    assert tg.decide(bash("python3 scripts/vault.py decrypt"), domains=D)
    assert tg.decide(bash("python3 scripts/vault.py decrypt"), allow_decrypt=True, domains=D) is None
    assert tg.decide(bash("python3 scripts/vault.py read finance"), domains=D) is None


def test_plaintext_sensitive_state_is_denied_across_tools_but_other_state_is_not(monkeypatch):
    monkeypatch.setattr(tg, "_pending_handoff_active", lambda: False)
    assert tg.decide(bash("cat state/finance.md"), domains=D)
    assert tg.decide({"tool_name": "Read", "tool_input": {"file_path": "/x/Artha/state/health.md"}}, domains=D)
    assert tg.decide({"tool_name": "Grep", "tool_input": {"pattern": "x", "path": "state/finance.md"}}, domains=D)
    assert tg.decide(bash("cat state/goals.md"), domains=D) is None
    assert tg.decide(bash("cat state/finance.md.age | wc -c"), domains=D) is None   # ciphertext is fine
    assert tg.decide({"tool_name": "Read", "tool_input": {"file_path": "state/finance_notes.md"}}, domains=D) is None


def test_main_exit_codes_and_fail_closed():
    assert tg.main(io.StringIO(json.dumps(bash("cat state/finance.md")))) == 2
    assert tg.main(io.StringIO(json.dumps(bash("ls")))) == 0
    assert tg.main(io.StringIO("not json")) == 2
    with pytest.raises(tg.GuardInputError):
        tg.decide({"tool_name": "Bash", "tool_input": "weird"})


@pytest.mark.parametrize(("payload", "message"), [
    ([], "hook payload must be an object"),
    ({}, "hook payload needs a string tool name"),
    ({"tool_name": 3}, "hook payload needs a string tool name"),
    ({"tool_name": "  "}, "hook payload needs a tool name"),
    ({"tool_name": "Bash", "tool_input": {}}, "shell hook needs a string command"),
    ({"tool_name": "Bash", "tool_input": []}, "tool arguments must be an object"),
    ({"tool_name": "Read", "tool_input": {"paths": ["state/finance.md", 3]}},
     "paths must contain only string paths"),
])
def test_guard_rejects_exact_invalid_payload_tool_and_path_shapes(payload, message):
    with pytest.raises(tg.GuardInputError, match=f"^{message}$"):
        tg.decide(payload, domains=D)


def test_guard_defaults_missing_optional_arguments_for_non_shell_tools():
    assert tg.decide({"tool_name": "synthetic"}, domains=D) is None


@pytest.mark.parametrize("tool_field,args_field,tool", [
    ("toolName", "toolArgs", "apply_patch"),
    ("tool_name", "tool_input", "Edit"),
    ("tool_name", "tool_input", "copilot_applyPatch"),
])
@pytest.mark.parametrize("wrapped", [False, True])
def test_copilot_patch_checks_raw_and_wrapped_paths(tool_field, args_field, tool, wrapped):
    def reason(path):
        patch = f"*** Begin Patch\r\n*** Add File: {path}\r\n+synthetic\r\n*** End Patch\r\n"
        return tg.decide({tool_field: tool, args_field: {"input": patch} if wrapped else patch}, domains=D)

    assert reason(r"docs\backup.md") is None
    assert "vault-protected" in reason(r"C:\Artha\state\finance.md")


def test_patch_move_checks_destination_and_unknown_patch_is_denied():
    patch = ("*** Begin Patch\n*** Update File: docs/backup.md\n"
             "*** Move to: state/finance.md\n*** End Patch")
    assert "vault-protected" in tg.decide({"tool_name": "Edit", "tool_input": patch}, domains=D)
    with pytest.raises(tg.GuardInputError):
        tg.decide({"toolName": "apply_patch", "toolArgs": {"patch": "unsupported format"}})


@pytest.mark.parametrize("args,reason", [
    ({}, "patch needs a text input"),
    ({"input": 42}, "patch needs a text input"),
    ({"input": "*** Begin Patch\n*** Add File: bad\x00name\n*** End Patch"}, "patch has an invalid path"),
    ({"input": "*** Begin Patch\nunrecognized\n*** End Patch"}, "patch has an unrecognized line"),
    ({"input": "*** Begin Patch\n*** End Patch"}, "patch has no file paths"),
])
def test_patch_rejects_invalid_payloads_before_file_access(args, reason):
    with pytest.raises(tg.GuardInputError, match=reason):
        tg.decide({"toolName": "apply_patch", "toolArgs": args})


def test_apply_patch_cannot_edit_private_enrollment():
    patch = "*** Begin Patch\n*** Delete File: .artha-local/mychronicles_enrollment.json\n*** End Patch"
    assert tg.decide({"toolName": "apply_patch", "toolArgs": patch}) == (
        "MyChronicles private data requires the owner terminal"
    )


def test_windows_patch_checks_case_insensitive_paths(monkeypatch):
    monkeypatch.setattr(tg.sys, "platform", "win32")
    patch = "*** Begin Patch\n*** Delete File: STATE\\Finance.MD\n*** End Patch"
    assert "vault-protected" in tg.decide({"tool_name": "Edit", "tool_input": patch}, domains=D)


def test_main_accepts_utf8_bom_before_hook_json():
    assert tg.main(io.StringIO("\ufeff" + json.dumps(bash("ls")))) == 0


@pytest.mark.parametrize("raw,cause", [("", "hook stdin is empty"), ("[", "hook stdin is not valid JSON")])
def test_main_identifies_missing_or_invalid_envelope_without_echoing_input(raw, cause, capsys):
    assert tg.main(io.StringIO(raw)) == 2
    captured = capsys.readouterr()
    assert cause in captured.err and captured.out == ""


def test_main_rejects_a_non_object_hook_payload_and_prints_only_the_reason(capsys):
    assert tg.main(io.StringIO("[]")) == 2
    captured = capsys.readouterr()
    assert captured.out == ""
    assert captured.err == (
        "[tool_guard] denied: the required tool guard input could not be validated "
        "(hook payload must be an object); the tool call was denied\n"
    )


@pytest.mark.parametrize(("payload", "expected_code"), [
    ({"tool_name": "synthetic"}, 2),
    ({"toolName": "synthetic"}, 0),
])
def test_main_fails_closed_without_leaking_unexpected_exception_details(
        monkeypatch, capsys, payload, expected_code):
    monkeypatch.setattr(tg, "decide", lambda *args, **kwargs: (_ for _ in ()).throw(
        RuntimeError("synthetic private failure")
    ))

    assert tg.main(io.StringIO(json.dumps(payload))) == expected_code
    captured = capsys.readouterr()
    reason = "the required tool guard failed safely (RuntimeError)"
    assert captured.err == f"[tool_guard] denied: {reason}\n"
    if "toolName" in payload:
        assert json.loads(captured.out) == {
            "permissionDecision": "deny",
            "permissionDecisionReason": reason,
        }
    else:
        assert captured.out == ""
    assert "synthetic private failure" not in captured.out + captured.err


def test_text_that_merely_mentions_a_forbidden_command_is_not_a_command(monkeypatch):
    monkeypatch.setattr(tg, "_pending_handoff_active", lambda: False)
    heredoc = "python3 - <<'EOF'\nprint('python3 scripts/vault.py decrypt')\nEOF"
    assert tg.decide(bash(heredoc), domains=D) is None
    assert tg.decide(bash("grep -rn 'vault.py decrypt' config"), domains=D) is None
    assert tg.decide(bash("echo 'cat state/finance.md'"), domains=D) is None
    assert tg.decide(bash("git commit -m 'stop using --yolo with claude'"), domains=D) is None


def test_a_forbidden_command_after_a_separator_is_still_found():
    assert tg.decide(bash("ls && python3 scripts/vault.py decrypt"), domains=D)
    assert tg.decide(bash("FOO=1 python3 scripts/vault.py decrypt"), domains=D)
    assert tg.decide(bash("ls; cat state/finance.md"), domains=D)
    assert tg.decide(bash("cd x\nclaude --dangerously-skip-permissions"), domains=D)


def test_guard_does_not_import_foundation_after_consuming_host_input(monkeypatch):
    imported = []
    original_import = __import__

    def checked_import(name, *args, **kwargs):
        if name == "foundation":
            imported.append(name)
            raise AssertionError("foundation re-exec boundary reached")
        return original_import(name, *args, **kwargs)

    monkeypatch.setattr("builtins.__import__", checked_import)
    assert tg.decide(bash("ls")) is None
    assert imported == []


def test_plain_work_career_requires_work_scripts_even_without_vault_domains():
    reason = tg.decide(
        {"toolName": "read_file", "toolArgs": {"filePath": r"C:\Artha\state\work\work-career.md"}},
        domains=(),
    )
    assert reason == "Work Career State is Work-only; use approved Work scripts."
    assert tg.decide(bash("cat state/work/work-career.md"), domains=()) == reason


@pytest.mark.parametrize("spelling", [
    "state/work/work-calendar.md",
    "state/./work/work-calendar.md",
    "state/other/../work/work-calendar.md",
    "state//work/work-calendar.md",
    r"state\work\work-calendar.md",
    "STATE/WORK/work-calendar.md",
])
def test_direct_work_state_write_spellings_are_refused(tmp_path, monkeypatch, spelling):
    if spelling == "STATE/WORK/work-calendar.md" and os.name != "nt":
        pytest.skip("case-insensitive path spelling requires Windows")
    root = tmp_path / "workspace"
    (root / "state" / "work").mkdir(parents=True)
    monkeypatch.setattr(tg, "_workspace_root", lambda: root)
    payload = {"tool_name": "Edit", "tool_input": {"file_path": spelling}}
    reason = tg.decide(payload, domains=D)
    assert reason and "Work state is journaled" in reason


def test_native_work_state_lookalike_outside_workspace_is_allowed(tmp_path, monkeypatch):
    root = tmp_path / "workspace"
    outside = tmp_path / "outside" / "state" / "work" / "item.md"
    root.mkdir()
    outside.parent.mkdir(parents=True)
    monkeypatch.setattr(tg, "_workspace_root", lambda: root)
    assert tg.decide(
        {"tool_name": "Edit", "tool_input": {"file_path": str(outside)}},
        domains=D,
    ) is None


def test_patch_move_checks_source_and_destination(tmp_path, monkeypatch):
    root = tmp_path / "workspace"
    source = root / "state" / "work" / "source.md"
    source.parent.mkdir(parents=True)
    source.write_text("synthetic", encoding="utf-8")
    monkeypatch.setattr(tg, "_workspace_root", lambda: root)
    patch = (
        "*** Begin Patch\n"
        "*** Update File: state/work/source.md\n"
        "*** Move to: docs/destination.md\n"
        "*** End Patch\n"
    )
    reason = tg.decide({"toolName": "apply_patch", "toolArgs": {"input": patch}}, domains=D)
    assert reason and "Work state is journaled" in reason


@pytest.mark.parametrize("endpoint", ["delete", "update", "move-source", "move-destination"])
def test_patch_rejects_lexical_work_entry_when_realpath_points_outside(
    tmp_path, monkeypatch, endpoint
):
    root = tmp_path / "workspace"
    work = root / "state" / "work"
    outside = tmp_path / "outside.md"
    work.mkdir(parents=True)
    outside.write_text("synthetic", encoding="utf-8")
    monkeypatch.setattr(tg, "_workspace_root", lambda: root)
    original_realpath = tg.os.path.realpath

    def redirected_realpath(path, *args, **kwargs):
        if os.path.normcase(os.path.normpath(os.fspath(path))).endswith(
            os.path.normcase(os.path.join("state", "work", "entry.md"))
        ):
            return os.fspath(outside)
        return original_realpath(path, *args, **kwargs)

    monkeypatch.setattr(tg.os.path, "realpath", redirected_realpath)
    if endpoint == "delete":
        patch = "*** Begin Patch\n*** Delete File: state/work/entry.md\n*** End Patch"
    elif endpoint in {"update", "move-source"}:
        patch = (
            "*** Begin Patch\n*** Update File: state/work/entry.md\n"
            + ("*** Move to: docs/result.md\n" if endpoint == "move-source" else "")
            + "*** End Patch\n"
        )
    else:
        patch = (
            "*** Begin Patch\n*** Update File: docs/source.md\n"
            "*** Move to: state/work/entry.md\n*** End Patch\n"
        )
    assert "Work state is journaled" in tg.decide(
        {"toolName": "apply_patch", "toolArgs": {"input": patch}}, domains=D
    )


@pytest.mark.parametrize("endpoint", ["delete", "move-source", "move-destination"])
def test_patch_rejects_symlink_entry_inside_work_even_when_target_is_outside(
    tmp_path, monkeypatch, endpoint
):
    root = tmp_path / "workspace"
    work = root / "state" / "work"
    outside = tmp_path / "outside.md"
    work.mkdir(parents=True)
    outside.write_text("synthetic", encoding="utf-8")
    entry = work / "entry.md"
    try:
        entry.symlink_to(outside)
    except OSError as exc:
        pytest.skip(f"symlink unavailable: {exc}")
    monkeypatch.setattr(tg, "_workspace_root", lambda: root)
    if endpoint == "delete":
        patch = "*** Begin Patch\n*** Delete File: state/work/entry.md\n*** End Patch"
    elif endpoint == "move-source":
        patch = (
            "*** Begin Patch\n*** Update File: state/work/entry.md\n"
            "*** Move to: docs/result.md\n*** End Patch"
        )
    else:
        patch = (
            "*** Begin Patch\n*** Update File: docs/source.md\n"
            "*** Move to: state/work/entry.md\n*** End Patch"
        )
    assert "Work state is journaled" in tg.decide(
        {"toolName": "apply_patch", "toolArgs": {"input": patch}}, domains=D
    )


def test_missing_path_suffix_resolves_but_resolution_permission_error_is_denied(
    tmp_path, monkeypatch
):
    root = tmp_path / "workspace"
    root.mkdir()
    resolved = tg._resolve_workspace_path("docs/missing/item.md", root)
    assert resolved == root / "docs" / "missing" / "item.md"

    def denied_realpath(path, *args, **kwargs):
        if not kwargs.get("strict"):
            raise AssertionError("resolution must verify the existing prefix")
        raise PermissionError("synthetic permission denial")

    monkeypatch.setattr(tg.os.path, "realpath", denied_realpath)
    monkeypatch.setattr(tg, "_workspace_root", lambda: root)
    assert "could not resolve" in tg.decide(
        {"tool_name": "Edit", "tool_input": {"file_path": "docs/item.md"}},
        domains=D,
    )


@pytest.mark.parametrize("tool", ["create", "apply_patch"])
def test_native_work_state_destinations_are_refused(tmp_path, monkeypatch, tool):
    root = tmp_path / "workspace"
    (root / "state" / "work").mkdir(parents=True)
    monkeypatch.setattr(tg, "_workspace_root", lambda: root)
    if tool == "create":
        payload = {"tool_name": "create", "tool_input": {
            "file_path": "state/ignored/../work/work-calendar.md",
        }}
    else:
        payload = {"toolName": "apply_patch", "toolArgs": {
            "input": (
                "*** Begin Patch\n"
                "*** Update File: docs/move-source.md\n"
                "*** Move to: state/work/work-calendar.md\n"
                "*** End Patch\n"
            ),
        }}
    assert "Work state is journaled" in tg.decide(payload, domains=D)


def test_native_work_state_write_handles_windows_extended_path(tmp_path, monkeypatch):
    if not sys.platform.startswith("win"):
        pytest.skip("Windows extended path spelling")
    root = tmp_path / "workspace"
    (root / "state" / "work").mkdir(parents=True)
    monkeypatch.setattr(tg, "_workspace_root", lambda: root)
    target = rf"\\?\{root}\state\work\work-calendar.md"
    assert "Work state is journaled" in tg.decide(
        {"tool_name": "Edit", "tool_input": {"file_path": target}},
        domains=D,
    )


def test_native_work_state_write_resolves_symlink_when_available(tmp_path, monkeypatch):
    root = tmp_path / "workspace"
    work = root / "state" / "work"
    work.mkdir(parents=True)
    alias = root / "work-alias"
    try:
        alias.symlink_to(work, target_is_directory=True)
    except OSError as exc:
        pytest.skip(f"symlink unavailable: {exc}")
    monkeypatch.setattr(tg, "_workspace_root", lambda: root)
    assert "Work state is journaled" in tg.decide(
        {"tool_name": "Edit", "tool_input": {"file_path": "work-alias/item.md"}},
        domains=D,
    )


def test_native_work_write_resolves_symlink_before_parent_component(
    tmp_path, monkeypatch
):
    root = tmp_path / "workspace"
    work = root / "state" / "work"
    nested = work / "nested"
    nested.mkdir(parents=True)
    monkeypatch.setattr(tg, "_workspace_root", lambda: root)
    original_realpath = tg.os.path.realpath

    def posix_realpath(path, *args, **kwargs):
        raw = os.fspath(path).replace("\\", "/")
        if raw.endswith("/link/../item.md"):
            return os.fspath(work / "item.md")
        return original_realpath(path, *args, **kwargs)

    monkeypatch.setattr(tg.os.path, "realpath", posix_realpath)
    assert "Work state is journaled" in tg.decide(
        {"tool_name": "Edit", "tool_input": {"file_path": "link/../item.md"}},
        domains=D,
    )


def test_native_work_write_resolves_real_symlink_before_parent_component(
    tmp_path, monkeypatch
):
    root = tmp_path / "workspace"
    nested = root / "state" / "work" / "nested"
    nested.mkdir(parents=True)
    link = root / "link"
    try:
        link.symlink_to(nested, target_is_directory=True)
    except OSError as exc:
        pytest.skip(f"symlink unavailable: {exc}")
    if os.name == "nt":
        pytest.skip("POSIX symlink traversal semantics unavailable on Windows")
    monkeypatch.setattr(tg, "_workspace_root", lambda: root)
    assert "Work state is journaled" in tg.decide(
        {"tool_name": "Edit", "tool_input": {"file_path": "link/../item.md"}},
        domains=D,
    )


def test_native_path_resolution_failure_is_denied(tmp_path, monkeypatch):
    root = tmp_path / "workspace"
    root.mkdir()
    monkeypatch.setattr(tg, "_workspace_root", lambda: root)
    monkeypatch.setattr(tg, "_resolve_workspace_path", lambda *_args: None)
    reason = tg.decide(
        {"tool_name": "Edit", "tool_input": {"file_path": "docs/item.md"}},
        domains=D,
    )
    assert reason and "could not resolve" in reason


def test_path_helpers_fail_closed_for_invalid_resolution(monkeypatch, tmp_path):
    assert tg._strip_windows_extended_prefix(r"\\?\UNC\host\share") == r"\\host\share"

    monkeypatch.setattr(
        tg.os.path, "expanduser",
        lambda *_args: (_ for _ in ()).throw(PermissionError("synthetic")),
    )
    assert tg._raw_workspace_path("state/work/item.md", tmp_path) is None


def test_path_helpers_refuse_unresolved_or_unnormalizable_targets(
    monkeypatch, tmp_path
):
    monkeypatch.setattr(tg, "_raw_workspace_path", lambda *_args: None)
    assert tg._lexical_workspace_path("item.md", tmp_path) is None
    assert tg._resolve_workspace_path("item.md", tmp_path) is None

    monkeypatch.setattr(tg, "_raw_workspace_path", lambda *_args: tmp_path / "item.md")
    monkeypatch.setattr(
        tg.os.path, "normpath",
        lambda *_args: (_ for _ in ()).throw(PermissionError("synthetic")),
    )
    assert tg._lexical_workspace_path("item.md", tmp_path) is None


def test_path_resolution_refuses_broken_existing_prefixes(
    monkeypatch, tmp_path
):
    root = tmp_path / "workspace"
    root.mkdir()

    with monkeypatch.context() as patch:
        patch.setattr(
            tg.os.path, "realpath",
            lambda *_args, **_kwargs: (_ for _ in ()).throw(FileNotFoundError()),
        )
        patch.setattr(tg.os.path, "lexists", lambda *_args: True)
        assert tg._resolve_workspace_path("item.md", root) is None

    with monkeypatch.context() as patch:
        patch.setattr(
            tg.os.path, "realpath",
            lambda *_args, **_kwargs: (_ for _ in ()).throw(FileNotFoundError()),
        )
        patch.setattr(tg.os.path, "lexists", lambda *_args: False)
        assert tg._resolve_workspace_path("item.md", root) is None

    checks = 0

    def lexists(path):
        nonlocal checks
        if Path(path).name == "missing":
            checks += 1
            return checks > 1
        return False

    original_realpath = tg.os.path.realpath

    def realpath(path, *args, **kwargs):
        if Path(path).name == "missing" and checks == 0:
            raise FileNotFoundError()
        return original_realpath(path, *args, **kwargs)

    monkeypatch.setattr(tg.os.path, "realpath", realpath)
    monkeypatch.setattr(tg.os.path, "lexists", lexists)
    assert tg._resolve_workspace_path("missing", root) is None


def test_work_guard_rejects_unresolvable_paths_and_script_forms(
    monkeypatch, tmp_path
):
    monkeypatch.setattr(
        tg.os.path, "commonpath",
        lambda *_args: (_ for _ in ()).throw(ValueError("synthetic")),
    )
    assert not tg._is_inside(tmp_path / "a", tmp_path / "b")

    monkeypatch.setattr(tg, "_lexical_workspace_path", lambda *_args: None)
    assert tg._work_path_referenced("state/work/item.md", tmp_path, [])

    monkeypatch.setattr(tg, "_lexical_workspace_path", lambda *_args: tmp_path)
    monkeypatch.setattr(tg, "_resolve_workspace_path", lambda *_args: None)
    assert tg._work_path_referenced("state/work/item.md", tmp_path, [])

    assert not tg._is_approved_work_script("python", ["python"], tmp_path)
    assert not tg._is_approved_work_script(
        "python scripts/work/publish.py",
        ["python", "scripts/work/publish.py"],
        tmp_path,
    )


def test_mutating_file_tool_reports_each_resolution_failure(
    monkeypatch, tmp_path
):
    root = tmp_path / "workspace"
    work = root / "state" / "work"
    work.mkdir(parents=True)
    monkeypatch.setattr(tg, "_workspace_root", lambda: root)

    original_lexical = tg._lexical_workspace_path
    monkeypatch.setattr(
        tg,
        "_lexical_workspace_path",
        lambda value, base: (
            None if value == "docs/item.md" else original_lexical(value, base)
        ),
    )
    reason = tg.decide(
        {"tool_name": "Edit", "tool_input": {"file_path": "docs/item.md"}},
        domains=D,
    )
    assert reason and "could not resolve" in reason

    monkeypatch.setattr(tg, "_lexical_workspace_path", original_lexical)
    original_resolve = tg._resolve_workspace_path
    monkeypatch.setattr(
        tg,
        "_resolve_workspace_path",
        lambda value, base: (
            None if value == "docs/item.md" else original_resolve(value, base)
        ),
    )
    reason = tg.decide(
        {"tool_name": "Edit", "tool_input": {"file_path": "docs/item.md"}},
        domains=D,
    )
    assert reason and "could not resolve" in reason


@pytest.mark.parametrize("command", [
    "cat state/work/work-calendar.md",
    "type state\\work\\work-calendar.md",
    "Get-Content 'state/work/my calendar.md'",
    "git diff -- state/work/work-calendar.md",
])
def test_shell_work_state_reads_are_refused(tmp_path, monkeypatch, command):
    root = tmp_path / "workspace"
    (root / "state" / "work").mkdir(parents=True)
    monkeypatch.setattr(tg, "_workspace_root", lambda: root)
    assert "Work state is journaled" in tg.decide(bash(command), domains=D)


def test_approved_work_script_invocation_is_allowed(tmp_path, monkeypatch):
    root = tmp_path / "workspace"
    (root / "scripts" / "work").mkdir(parents=True)
    (root / "state" / "work").mkdir(parents=True)
    (root / "scripts" / "work" / "publish.py").write_text(
        "# synthetic\n", encoding="utf-8"
    )
    monkeypatch.setattr(tg, "_workspace_root", lambda: root)
    assert tg.decide(
        bash("python -u -X utf8 scripts/work/publish.py --target state/work/item.md"),
        domains=D,
    ) is None


@pytest.mark.skipif(os.name != "nt", reason="Windows path and interpreter spelling")
def test_approved_work_script_accepts_windows_path_spelling(tmp_path, monkeypatch):
    root = tmp_path / "workspace"
    (root / "scripts" / "work").mkdir(parents=True)
    (root / "state" / "work").mkdir(parents=True)
    (root / "scripts" / "work" / "publish.py").write_text(
        "# synthetic\n", encoding="utf-8"
    )
    monkeypatch.setattr(tg, "_workspace_root", lambda: root)
    assert tg.decide(
        bash(
            r"C:\venv\python.exe -u scripts\work\publish.py "
            r"--target state\work\item.md"
        ),
        domains=D,
    ) is None


def test_nonexistent_approved_work_script_is_denied(tmp_path, monkeypatch):
    root = tmp_path / "workspace"
    (root / "scripts" / "work").mkdir(parents=True)
    (root / "state" / "work").mkdir(parents=True)
    monkeypatch.setattr(tg, "_workspace_root", lambda: root)
    assert "Work state is journaled" in tg.decide(
        bash("python scripts/work/publish.py --target state/work/item.md"),
        domains=D,
    )


def test_unapproved_python_interpreters_are_not_work_script_exceptions(
    tmp_path, monkeypatch
):
    root = tmp_path / "workspace"
    (root / "scripts" / "work").mkdir(parents=True)
    (root / "state" / "work").mkdir(parents=True)
    (root / "scripts" / "work" / "publish.py").write_text(
        "# synthetic\n", encoding="utf-8"
    )
    monkeypatch.setattr(tg, "_workspace_root", lambda: root)
    for interpreter in ("py.exe", "pythonw", "pythonw.exe"):
        assert "Work state is journaled" in tg.decide(
            bash(
                f"{interpreter} scripts/work/publish.py "
                "--target state/work/item.md"
            ),
            domains=D,
        )


@pytest.mark.parametrize("command", [
    r"python scripts/work_loop.py --flag",
    r"python3 scripts/work/reflect.py",
])
def test_work_script_commands_without_work_path_references_are_allowed(
    tmp_path, monkeypatch, command
):
    root = tmp_path / "workspace"
    (root / "scripts" / "work").mkdir(parents=True)
    monkeypatch.setattr(tg, "_workspace_root", lambda: root)
    assert tg.decide(bash(command), domains=D) is None


@pytest.mark.parametrize("command", [
    "printf synthetic > state/work/work-calendar.md",
    "printf synthetic > state/other/../work/work-calendar.md",
    "cp -t state/work source.txt",
    "cp --target-directory='state/work/my files' source.txt",
    "cat > \"state/work/my calendar.md\" <<'EOF'\nsynthetic\nEOF",
    "python -c \"from pathlib import Path; Path('state/work/my calendar.md').write_text('x')\"",
    "python scripts/work_loop.py > state/work/x.md",
    "git commit -m status state/work/x.md",
    "python -m synthetic --target state/work/x.md",
    "dd if=state/work/x.md of=/dev/null",
    "powershell -Command \"Set-Content -Path 'state/work/my calendar.md' -Value x\"",
    "echo 'state/work/item.md",
])
def test_shell_work_state_references_are_denied_unless_exempt(
    tmp_path, monkeypatch, command
):
    root = tmp_path / "workspace"
    (root / "state" / "work").mkdir(parents=True)
    monkeypatch.setattr(tg, "_workspace_root", lambda: root)
    reason = tg.decide(bash(command), domains=D)
    assert reason and "Work state is journaled" in reason


@pytest.mark.parametrize("command", [
    "python -c \"...state/work...\" scripts/work_loop.py --target state/work/x.md",
    "python scripts/work_loop.py && cat state/work/x.md",
    "python scripts/work_loop.py | cat state/work/x.md",
    "python scripts/work_loop.py `echo state/work/x.md`",
    "python scripts/work_loop.py $(echo state/work/x.md)",
    "python scripts/work_loop.py\nstate/work/x.md",
])
def test_approved_work_script_form_rejects_code_and_shell_syntax(
    tmp_path, monkeypatch, command
):
    root = tmp_path / "workspace"
    (root / "scripts").mkdir(parents=True)
    (root / "state" / "work").mkdir(parents=True)
    monkeypatch.setattr(tg, "_workspace_root", lambda: root)
    assert "Work state is journaled" in tg.decide(bash(command), domains=D)


def test_work_state_lookalike_outside_workspace_is_allowed(tmp_path, monkeypatch):
    root = tmp_path / "workspace"
    outside = tmp_path / "outside" / "state" / "work" / "item.md"
    root.mkdir()
    outside.parent.mkdir(parents=True)
    monkeypatch.setattr(tg, "_workspace_root", lambda: root)
    command = f'Set-Content -Path "{outside}" -Value synthetic'
    assert tg.decide(bash(command), domains=D) is None


@pytest.mark.parametrize("field", [
    "file_path", "filePath", "path", "paths", "notebook_path",
    "directory", "directoryPath",
])
def test_file_tools_check_every_supported_path_field_exactly(field):
    payload = {"tool_name": "Read", "tool_input": {field: r"C:\Artha\state\finance.md"}}
    assert tg.decide(payload, domains=D) == (
        "state/finance.md is vault-protected; read it with `vault.py read finance`"
    )


@pytest.mark.parametrize("payload", [
    {"tool_name": "view", "tool_input": {"path": r"C:\Artha\state\finance.md"}},
    {"toolName": "view", "toolArgs": {"path": "/x/Artha/state/health.md"}},
    {"tool_name": "create", "tool_input": {"path": "state/finance.md", "content": "synthetic"}},
    {"toolName": "create", "toolArgs": {"filePath": r"C:\Artha\state\health.md"}},
    {"tool_name": "rg", "tool_input": {"pattern": "synthetic", "paths": "state/finance.md"}},
    {"tool_name": "rg", "tool_input": {"pattern": "synthetic", "paths": ["scripts", "state/health.md"]}},
    {"toolName": "grep", "toolArgs": {"pattern": "synthetic", "paths": [r"C:\Artha\state\finance.md"]}},
])
def test_actual_host_file_tool_shapes_deny_sensitive_state_paths(payload):
    assert tg.decide(payload, domains=D)


@pytest.mark.parametrize("payload", [
    {"tool_name": "view", "tool_input": {"path": "state/goals.md"}},
    {"tool_name": "create", "tool_input": {"path": "docs/new.md", "content": "synthetic"}},
    {"tool_name": "rg", "tool_input": {"pattern": "finance", "paths": ["scripts"]}},
    {"toolName": "grep", "toolArgs": {"pattern": "health", "paths": ["tests"]}},
])
def test_actual_host_file_tool_shapes_allow_non_sensitive_paths(payload):
    assert tg.decide(payload, domains=D) is None


def test_mutating_file_tool_is_refused_when_in_scope_target_has_conflict(
    tmp_path, monkeypatch
):
    state = tmp_path / "state"
    config = tmp_path / "config"
    state.mkdir()
    config.mkdir()
    (config / "state_registry.yaml").write_text(
        'state_files:\n  - path: "state/goals.md"\n',
        encoding="utf-8",
    )
    (state / "goals.md").write_text("---\ndomain: goals\n---\n", encoding="utf-8")
    (state / "goals-synthetic-host-AB12.md").write_text("other", encoding="utf-8")
    monkeypatch.setattr(tg, "_workspace_root", lambda: tmp_path)
    monkeypatch.setattr(
        "lib.sync_conflicts.runtime_hostnames",
        lambda: ("synthetic-host-AB12",),
    )

    reason = tg.decide(
        {
            "tool_name": "edit",
            "tool_input": {"file_path": "state/goals.md", "content": "replacement"},
        },
        domains=D,
    )
    assert reason and "sync conflict" in reason


def test_mutating_light_target_refuses_scan_unknown_and_unverified_handoff(
    tmp_path, monkeypatch
):
    state = tmp_path / "state"
    config = tmp_path / "config"
    state.mkdir()
    config.mkdir()
    target = state / "goals.md"
    target.write_text("---\ndomain: goals\n---\n", encoding="utf-8")
    (config / "state_registry.yaml").write_text(
        'state_files:\n  - path: "state/goals.md"\n'
    )
    monkeypatch.setattr(tg, "_workspace_root", lambda: tmp_path)
    monkeypatch.setattr("lib.state_targets.is_light_markdown_target", lambda *_args: True)

    from lib.sync_conflicts import ConflictScanUnknown
    monkeypatch.setattr(
        "lib.sync_conflicts.find_conflicts",
        lambda _path: (_ for _ in ()).throw(ConflictScanUnknown("synthetic unknown")),
    )
    assert "unknown" in tg.decide(
        {"tool_name": "edit", "tool_input": {"file_path": "state/goals.md"}},
        domains=D,
    )

    monkeypatch.setattr("lib.sync_conflicts.find_conflicts", lambda *_a, **_k: [])
    monkeypatch.setattr(tg, "_light_mode_enabled", lambda _root: True)
    monkeypatch.setattr("handoff.verify", lambda _root, **_kw: type(
        "Result", (), {"status": "unverified", "message": "synthetic no handoff"}
    )())
    assert "unverified" in tg.decide(
        {"tool_name": "edit", "tool_input": {"file_path": "state/goals.md"}},
        domains=D,
    )


def test_write_after_the_other_laptop_sealed_automatically_takes_over(tmp_path, monkeypatch):
    import handoff

    (tmp_path / "state").mkdir()
    (tmp_path / "config").mkdir()
    target = tmp_path / "state" / "goals.md"
    target.write_text("---\ndomain: goals\n---\n", encoding="utf-8")
    (tmp_path / "config" / "state_registry.yaml").write_text('state_files:\n  - path: "state/goals.md"\n')
    monkeypatch.setenv("ARTHA_LOCAL_DIR", str(tmp_path / "local"))
    monkeypatch.setattr(tg, "_workspace_root", lambda: tmp_path)
    monkeypatch.setattr(tg, "_light_mode_enabled", lambda _root: True)
    monkeypatch.setattr("lib.state_targets.is_light_markdown_target", lambda *_args: True)
    monkeypatch.setattr("lib.sync_conflicts.find_conflicts", lambda *_a, **_k: [])
    monkeypatch.setattr(handoff, "_targets", lambda root, selected: (target,))
    handoff.seal(tmp_path, targets=(target,), owner_confirmed_sync=True, hostname="host-other")
    before = (tmp_path / "state" / ".handoff.json").read_bytes()
    target.write_text("---\ndomain: goals\n---\nedited elsewhere\n", encoding="utf-8")
    assert handoff.verify(tmp_path, record=False).status == "unverified"
    assert tg.decide({"tool_name": "edit", "tool_input": {"file_path": "state/goals.md"}}, domains=D) is None
    assert (tmp_path / "state" / ".handoff.json").read_bytes() != before
    assert handoff.verify(tmp_path).status == "verified"
    assert handoff.verify(tmp_path, record=False).status == "verified"


def test_previous_native_writer_refuses_observed_takeover(tmp_path, monkeypatch):
    import handoff

    state = tmp_path / "state"
    state.mkdir()
    target = state / "goals.md"
    target.write_text("---\ndomain: goals\n---\n", encoding="utf-8")
    local_a, local_b = tmp_path / "local-a", tmp_path / "local-b"
    monkeypatch.setattr(tg, "_workspace_root", lambda: tmp_path)
    monkeypatch.setattr(tg, "_light_mode_enabled", lambda _root: True)
    monkeypatch.setattr("lib.state_targets.is_light_markdown_target", lambda *_args: True)
    monkeypatch.setattr(handoff, "_targets", lambda root, selected: (target,))
    monkeypatch.setenv("ARTHA_LOCAL_DIR", str(local_a))
    monkeypatch.setattr(handoff, "host_id", lambda: "HOST-A")
    assert handoff.seal(tmp_path, targets=(target,), owner_confirmed_sync=True,
                        hostname="HOST-A").status == "sealed"
    assert handoff.verify(tmp_path, hostname="HOST-A").status == "verified"
    monkeypatch.setenv("ARTHA_LOCAL_DIR", str(local_b))
    monkeypatch.setattr(handoff, "host_id", lambda: "HOST-B")
    assert handoff.seal(tmp_path, targets=(target,), owner_confirmed_sync=True,
                        hostname="HOST-B").status == "sealed"
    assert handoff.verify(tmp_path, hostname="HOST-B").status == "verified"
    monkeypatch.setenv("ARTHA_LOCAL_DIR", str(local_a))
    monkeypatch.setattr(handoff, "host_id", lambda: "HOST-A")
    reason = tg.decide({"tool_name": "edit", "tool_input": {"file_path": "state/goals.md"}}, domains=D)
    assert reason and "takeover" in reason and "HOST-B" in reason


def test_native_writer_reports_uninspected_takeover_refusal(tmp_path, monkeypatch):
    import handoff
    from lib.write_refusals import record_refusal

    state = tmp_path / "state"
    state.mkdir()
    target = state / "goals.md"
    target.write_text("---\ndomain: goals\n---\n", encoding="utf-8")
    local_a, local_b = tmp_path / "local-a", tmp_path / "local-b"
    monkeypatch.setattr(tg, "_workspace_root", lambda: tmp_path)
    monkeypatch.setattr(tg, "_light_mode_enabled", lambda _root: True)
    monkeypatch.setattr("lib.state_targets.is_light_markdown_target", lambda *_args: True)
    monkeypatch.setattr(handoff, "_targets", lambda root, selected: (target,))
    monkeypatch.setenv("ARTHA_LOCAL_DIR", str(local_a))
    assert handoff.seal(tmp_path, targets=(target,), owner_confirmed_sync=True,
                        hostname="HOST-A").status == "sealed"
    monkeypatch.setenv("ARTHA_LOCAL_DIR", str(local_b))
    monkeypatch.setattr(handoff, "host_id", lambda: "HOST-B")
    record_refusal(state / "other.md", "synthetic prior refusal")
    reason = tg.decide({"tool_name": "edit", "tool_input": {"file_path": "state/goals.md"}}, domains=D)
    assert reason and "uninspected" in reason


def test_hook_process_refuses_native_write_without_pending_run_authority(
    tmp_path, monkeypatch
):
    root = tmp_path / "workspace"
    local = tmp_path / "local"
    target = root / "state" / "goals.md"
    target.parent.mkdir(parents=True)
    target.write_text("---\ndomain: goals\n---\nsynthetic\n", encoding="utf-8")
    (root / "config").mkdir()
    (root / "config" / "state_registry.yaml").write_text(
        'state_files:\n  - path: "state/goals.md"\n',
        encoding="utf-8",
    )
    payload = {
        "schema_version": 1,
        "sealed_at": "2026-11-19T20:00:00+00:00",
        "host": host_id(),
        "owner_confirmed_sync": True,
        "seal_origin": "automatic",
        "pending_run": "opaque-hook-run",
        "files": {"state/goals.md": hashlib.sha256(target.read_bytes()).hexdigest()},
    }
    manifest_bytes = (json.dumps(payload, indent=2, sort_keys=True) + "\n").encode()
    (root / "state" / ".handoff.json").write_bytes(manifest_bytes)
    revision = hashlib.sha256(manifest_bytes).hexdigest()
    identity = hashlib.sha256(str(root.resolve()).encode()).hexdigest()[:16]
    acceptance_dir = local / "light-handoff"
    acceptance_dir.mkdir(parents=True)
    (acceptance_dir / f"{identity}.json").write_text(
        json.dumps(
            {
                "schema_version": 1,
                "manifest_revision": revision,
                "accepted_at": "2026-11-19T20:00:00+00:00",
                "host": host_id(),
                "seal_origin": "automatic",
                "pending_run": "opaque-hook-run",
            }
        ),
        encoding="utf-8",
    )
    (acceptance_dir / f"{identity}.progress.json").write_text(
        json.dumps(
            {
                "schema_version": 1,
                "pending_run": "opaque-hook-run",
                "manifest_revision": revision,
                "host": host_id(),
                "run_authority": "bound-run-authority",
            }
        ),
        encoding="utf-8",
    )
    wrapper = tmp_path / "tool_guard_hook.py"
    wrapper.write_text(
        "import sys\n"
        "from pathlib import Path\n"
        f"sys.path.insert(0, {str(Path(tg.__file__).parent)!r})\n"
        "import handoff\n"
        f"handoff.local_dir = lambda *, create=True: Path({str(local)!r})\n"
        "import tool_guard\n"
        f"tool_guard._workspace_root = lambda: Path({str(root)!r})\n"
        "raise SystemExit(tool_guard.main())\n",
        encoding="utf-8",
    )
    hook_payload = {
        "tool_name": "edit",
        "tool_input": {"file_path": "state/goals.md", "content": "replacement"},
    }
    env = os.environ.copy()
    env["ARTHA_LOCAL_DIR"] = str(local)
    env["ARTHA_CUTOVER"] = "0"

    completed = subprocess.run(
        [sys.executable, str(wrapper)],
        input=json.dumps(hook_payload),
        text=True,
        capture_output=True,
        env=env,
        check=False,
    )

    assert completed.returncode == 2
    assert "run authority" in completed.stderr
    assert target.read_text(encoding="utf-8").endswith("synthetic\n")


@pytest.mark.parametrize(("command", "relative_target", "denied"), [
    (r"Set-Content -Path 'state\goals.md' -Value 'replacement'", "state/goals.md", True),
    pytest.param(
        r"Set-Content -Path 'State\Goals.md' -Value 'replacement'",
        "state/goals.md",
        True,
        marks=pytest.mark.skipif(sys.platform != "win32", reason="Windows path semantics"),
    ),
    pytest.param(
        r"Set-Content -Path 'STATE\Goals.MD.AGE' -Value 'replacement'",
        "state/goals.md.age",
        True,
        marks=pytest.mark.skipif(sys.platform != "win32", reason="Windows path semantics"),
    ),
    (r"'replacement' | Out-File -FilePath 'state\goals.md'", "state/goals.md", True),
    (r"'replacement' > 'state\goals.md'", "state/goals.md", True),
    (r"[IO.File]::WriteAllText('state\goals.md', 'replacement')", "state/goals.md", True),
    (r"Set-Content -Path 'state\finance.md.age' -Value 'replacement'", "state/finance.md.age", True),
    (r"Get-Content -Path 'state\goals.md'", "state/goals.md", False),
])
def test_hook_process_guards_powershell_state_paths_while_pending(
    tmp_path, command, relative_target, denied
):
    root = tmp_path / "workspace"
    local = tmp_path / "local"
    target = root / relative_target
    target.parent.mkdir(parents=True)
    target.write_text("---\ndomain: goals\n---\nsynthetic\n", encoding="utf-8")
    (root / "config").mkdir()
    (root / "config" / "state_registry.yaml").write_text(
        f'state_files:\n  - path: "{relative_target}"\n',
        encoding="utf-8",
    )
    (root / "config" / "light_mode.yaml").write_text(
        f"state_files:\n  - {relative_target}\n",
        encoding="utf-8",
    )
    payload = {
        "schema_version": 1,
        "sealed_at": "2026-11-19T20:00:00+00:00",
        "host": host_id(),
        "owner_confirmed_sync": True,
        "seal_origin": "automatic",
        "pending_run": "opaque-hook-run",
        "files": {relative_target: hashlib.sha256(target.read_bytes()).hexdigest()},
    }
    manifest_bytes = (json.dumps(payload, indent=2, sort_keys=True) + "\n").encode()
    (root / "state" / ".handoff.json").write_bytes(manifest_bytes)
    revision = hashlib.sha256(manifest_bytes).hexdigest()
    identity = hashlib.sha256(str(root.resolve()).encode()).hexdigest()[:16]
    acceptance_dir = local / "light-handoff"
    acceptance_dir.mkdir(parents=True)
    (acceptance_dir / f"{identity}.json").write_text(
        json.dumps(
            {
                "schema_version": 1,
                "manifest_revision": revision,
                "accepted_at": "2026-11-19T20:00:00+00:00",
                "host": host_id(),
                "seal_origin": "automatic",
                "pending_run": "opaque-hook-run",
            }
        ),
        encoding="utf-8",
    )
    (acceptance_dir / f"{identity}.progress.json").write_text(
        json.dumps(
            {
                "schema_version": 1,
                "pending_run": "opaque-hook-run",
                "manifest_revision": revision,
                "host": host_id(),
                "run_authority": "bound-run-authority",
            }
        ),
        encoding="utf-8",
    )
    wrapper = tmp_path / "tool_guard_hook.py"
    wrapper.write_text(
        "import sys\n"
        "from pathlib import Path\n"
        f"sys.path.insert(0, {str(Path(tg.__file__).parent)!r})\n"
        "import handoff\n"
        f"handoff.local_dir = lambda *, create=True: Path({str(local)!r})\n"
        "import tool_guard\n"
        f"tool_guard._workspace_root = lambda: Path({str(root)!r})\n"
        "raise SystemExit(tool_guard.main())\n",
        encoding="utf-8",
    )
    hook_payload = {
        "toolName": "powershell",
        "toolArgs": {"command": command},
    }
    env = os.environ.copy()
    env["ARTHA_LOCAL_DIR"] = str(local)
    env["ARTHA_CUTOVER"] = "0"

    completed = subprocess.run(
        [sys.executable, str(wrapper)],
        input=json.dumps(hook_payload),
        text=True,
        capture_output=True,
        env=env,
        check=False,
    )

    assert completed.returncode == 0, completed.stderr
    decision = json.loads(completed.stdout) if completed.stdout else None
    assert (decision is not None) is denied
    if denied:
        assert decision["permissionDecision"] == "deny"
        assert "held" in completed.stderr or "run authority" in completed.stderr
        assert target.read_text(encoding="utf-8").endswith("synthetic\n")


def test_light_mode_enablement_uses_config_and_environment(monkeypatch, tmp_path):
    config = tmp_path / "config"
    config.mkdir()
    path = config / "catchup_core.yaml"
    monkeypatch.delenv("ARTHA_CUTOVER", raising=False)
    assert tg._light_mode_enabled(tmp_path)
    path.write_text("cutover: true\n")
    assert not tg._light_mode_enabled(tmp_path)
    monkeypatch.setenv("ARTHA_CUTOVER", "0")
    assert tg._light_mode_enabled(tmp_path)


def test_pending_handoff_holds_unresolved_shell_targets_but_allows_read_only(
    monkeypatch, tmp_path
):
    state = tmp_path / "state"
    state.mkdir()
    (state / ".handoff.json").write_text(
        pending_manifest(),
        encoding="utf-8",
    )
    monkeypatch.setattr(tg, "_workspace_root", lambda: tmp_path)

    reason = tg.decide(bash("synthetic-editor --target state/unknown"), domains=D)
    assert reason and "held" in reason and "pending" in reason
    assert tg.decide(bash("Get-Content -Path notes.md"), domains=D) is None


@pytest.mark.skipif(sys.platform != "win32", reason="Windows path semantics")
def test_pending_handoff_allowlist_rejects_shell_wrappers(
    monkeypatch, tmp_path
):
    state = tmp_path / "state"
    state.mkdir()
    (state / ".handoff.json").write_text(
        pending_manifest(),
        encoding="utf-8",
    )
    monkeypatch.setattr(tg, "_workspace_root", lambda: tmp_path)
    assert tg.decide(
        bash(r'& "C:\CONFIGURED\CMD.EXE" /c "Get-Content notes.md"'),
        domains=D,
    )
    reason = tg.decide(
        bash(r'& "C:\Elsewhere\CMD.EXE" /c "synthetic-editor notes.md"'),
        domains=D,
    )
    assert reason and "held" in reason


@pytest.mark.skipif(sys.platform != "win32", reason="Windows path semantics")
@pytest.mark.parametrize("command", [
    r'cmd.exe /c "Set-Content -Path State\Goals.md -Value replacement"',
    r'powershell.exe -Command "Set-Content -Path State\Goals.md -Value replacement"',
    r'pwsh -c "synthetic-editor State\Goals.md"',
    r'bash -c "cat > state/goals.md"',
    r'python.exe -c "open(\"state/goals.md\", \"w\")"',
    "powershell.exe -EncodedCommand ZQBjAGgAbwA=",
    'cmd.exe /c "unterminated',
])
def test_pending_handoff_holds_wrapped_or_unparseable_shell_payloads(
    monkeypatch, tmp_path, command
):
    (tmp_path / "state").mkdir()
    (tmp_path / "state" / ".handoff.json").write_text(
        pending_manifest(),
        encoding="utf-8",
    )
    monkeypatch.setattr(tg, "_workspace_root", lambda: tmp_path)
    reason = tg.decide(bash(command), domains=D)
    assert reason and "held" in reason


def test_surviving_private_progress_holds_without_handoff_manifest(monkeypatch, tmp_path):
    (tmp_path / "state").mkdir()
    local = tmp_path / "local"
    identity = hashlib.sha256(str(tmp_path.resolve()).encode()).hexdigest()[:16]
    progress = local / "light-handoff" / f"{identity}.progress.json"
    progress.parent.mkdir(parents=True)
    progress.write_text(json.dumps({
        "schema_version": 1,
        "pending_run": "opaque-hook-run",
        "manifest_revision": "a" * 64,
        "host": "synthetic-host",
    }), encoding="utf-8")
    monkeypatch.setenv("ARTHA_LOCAL_DIR", str(local))
    monkeypatch.setattr(tg, "_workspace_root", lambda: tmp_path)

    reason = tg.decide(bash("synthetic-editor notes.md"), domains=D)
    assert reason and "held" in reason


def test_pending_handoff_requires_resolved_mutator_destination(monkeypatch, tmp_path):
    state = tmp_path / "state"
    state.mkdir()
    (state / ".handoff.json").write_text(pending_manifest(), encoding="utf-8")
    monkeypatch.setattr(tg, "_workspace_root", lambda: tmp_path)

    assert tg.decide(bash("tee"), domains=D)
    assert tg.decide(bash("mv notes.md"), domains=D)
    assert tg.decide(bash("dd if=notes.md"), domains=D)
    assert tg.decide(bash("tee notes.md"), domains=D)


@pytest.mark.parametrize("command", [
    "bash -c 'cat x' > state/goals.md",
    'mv notes.md "$destination"',
    "cp notes.md backup.md",
    "rm notes.md",
    "cat $(whoami)",
    "cat *.md",
    "cat file[0-9].md",
    "cat $HOME/notes.md",
    r"C:\Tools\bash.exe -c 'cat x'",
    r"C:\Tools\pwsh.exe -Command 'Get-Content x'",
    "py -c \"print('x')\"",
    "git status '&&' Get-Content x",
    "git diff --output=state/x",
    "git diff @args",
    "git -c core.pager=x log",
    "git status --short --unknown",
    "rg --pre synthetic pattern notes.md",
    r"C:\tmp\git.exe status",
    r".\git status",
])
def test_pending_handoff_allowlist_holds_wrappers_variables_and_quoted_operators(
    monkeypatch, tmp_path, command
):
    state = tmp_path / "state"
    state.mkdir()
    (state / ".handoff.json").write_text(pending_manifest(), encoding="utf-8")
    monkeypatch.setattr(tg, "_workspace_root", lambda: tmp_path)

    assert tg.decide(bash(command), domains=D)


@pytest.mark.parametrize("command", [
    "git status",
    "git log --oneline -5",
    "Get-Content notes.md",
    "cat notes.md",
    "echo literal",
])
def test_pending_handoff_allowlist_permits_plain_read_only_commands(
    monkeypatch, tmp_path, command
):
    state = tmp_path / "state"
    state.mkdir()
    (state / ".handoff.json").write_text(pending_manifest(), encoding="utf-8")
    monkeypatch.setattr(tg, "_workspace_root", lambda: tmp_path)

    assert tg.decide(bash(command), domains=D) is None


@pytest.mark.parametrize("command", [
    "git --no-pager log -n 5 --format=oneline -- README.md",
    "git diff --cached --stat --name-only",
    "cat -n notes.md",
    "Get-Content -Path notes.md",
    "ls -l notes.md",
    "dir /b notes.md",
    "findstr /n TODO notes.md",
    "Select-String -Pattern TODO -Path notes.md",
    "Get-ChildItem -Name notes.md",
])
def test_pending_handoff_safe_exact_read_forms(monkeypatch, tmp_path, command):
    state = tmp_path / "state"
    state.mkdir()
    (state / ".handoff.json").write_text(pending_manifest(), encoding="utf-8")
    monkeypatch.setattr(tg, "_workspace_root", lambda: tmp_path)
    assert tg.decide(bash(command), domains=D) is None


@pytest.mark.parametrize("tool", ["bash", "powershell"])
def test_pending_learning_read_forms_and_refusals(monkeypatch, tmp_path, tool):
    import _bootstrap

    script = tmp_path / "scripts" / "learning_records.py"
    script.parent.mkdir()
    script.write_text("", encoding="utf-8")
    monkeypatch.setattr(tg, "_workspace_root", lambda: tmp_path)
    monkeypatch.setattr(tg, "_pending_handoff_active", lambda: True)
    home = tmp_path / "home"
    windows = home / ".artha-venvs" / ".venv-win" / "Scripts" / "python.exe"
    mac = home / ".artha-venvs" / ".venv" / "bin" / "python"
    for interpreter in (windows, mac):
        interpreter.parent.mkdir(parents=True)
        interpreter.write_bytes(b"")
        (interpreter.parent.parent / "pyvenv.cfg").write_text("")
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("USERPROFILE", str(home))
    if tool == "powershell" and os.name == "nt":
        interpreter = windows
        form = r'& "$env:USERPROFILE\.artha-venvs\.venv-win\Scripts\python.exe"'
    elif tool == "bash":
        interpreter = mac
        form = "~/.artha-venvs/.venv/bin/python"
    else:
        interpreter = Path(sys.executable)
        form = f'& "{interpreter}"'
    monkeypatch.setattr(_bootstrap, "_venv_python", lambda: str(interpreter))
    def decide(arguments, path="scripts/learning_records.py"):
        return tg.decide({"tool_name": tool, "tool_input": {"command": f"{form} {path} {arguments}"}}, domains=D)

    allowed = [
        "next", "next --minutes 45", "week --from 2031-06-01 --to 2031-06-07",
        'week --from 2031-06-01 --to 2031-06-07 --busy "2031-06-02 10:00-10:30"'
        ' --busy "2031-06-03 12:15-13:30"',
        "cost R1", "cost R12", "check", 'find "drainage lab"', 'find "drainage lab" --page 2',
        'find ""', 'find "" --page 2', "find ''",
        "count", "count --year 2031", "count --since 2031-06-01",
        "count --year 2031 --since 2031-06-01", "count --since 2031-06-01 --year 2031",
    ]
    for arguments in allowed:
        assert decide(arguments) is None, arguments
    if tool == "bash":
        assert decide("next", "./scripts/learning_records.py")
        assert decide("next", "scripts/learning_records.py.evil")
    for arguments in [
        "", "count --since yesterday", "count --month 2031",
        'week --from 2031-06-01 --to 2031-06-07 --busy "all day"',
        "edit", "find --files LIB-2/3", 'find "--files"', 'find "--files" --page 2',
        "set LIB-3 --status finished", "add-list --save ABC",
        "next --minutes 0", "next --minutes -1", "next --extra", "next --minutes 1 --extra",
        "week --from 2031-06-01", "week --from 2031-02-30 --to 2031-06-07",
        "week --from 2031-06-01 --to 2031-06-07 --busy 2031-06-02",
        'week --from 2031-06-01 --to 2031-06-07 --busy "2031-06-02 10:00-10:30\nextra"',
        'week --from 2031-06-01 --to 2031-06-07 --busy "2031-06-02 25:00-10:30"',
        "cost R0x", "cost r1", "check --extra", 'find "words" --page 0', 'find "words" --extra',
        'find "words" --page 2 --page 3', 'find "words; echo bad"', 'find "words && echo bad"',
        'find "words | cat"', 'find "words > output"', 'find "$(whoami)"', 'find "words`id`"',
        "find words", "count --year nope", "count --since 2031-02-30", "count --year 2031 --year 2031",
        "count --extra", "next; echo bad", "next && echo bad", "next | cat", "next > output",
    ]:
        assert decide(arguments), arguments


def test_missing_manifest_without_pending_evidence_uses_normal_rules(
    monkeypatch, tmp_path
):
    (tmp_path / "state").mkdir()
    monkeypatch.setattr(tg, "_workspace_root", lambda: tmp_path)
    monkeypatch.setenv("ARTHA_LOCAL_DIR", str(tmp_path / "local"))
    assert tg.decide(bash("pytest -q"), domains=D) is None


def test_nonpending_unverified_manifest_does_not_trigger_allowlist(
    monkeypatch, tmp_path
):
    state = tmp_path / "state"
    state.mkdir()
    payload = json.loads(pending_manifest())
    payload.pop("pending_run")
    payload["sealed_at"] = "2000-01-01T00:00:00+00:00"
    (state / ".handoff.json").write_text(json.dumps(payload), encoding="utf-8")
    monkeypatch.setenv("ARTHA_LOCAL_DIR", str(tmp_path / "local"))
    monkeypatch.setattr(tg, "_workspace_root", lambda: tmp_path)
    assert tg.decide(bash("pytest -q"), domains=D) is None


@pytest.mark.parametrize("kind", ["manifest", "acceptance", "progress"])
def test_corrupt_handoff_evidence_holds_unknown_command(
    monkeypatch, tmp_path, kind
):
    state = tmp_path / "state"
    state.mkdir()
    local = tmp_path / "local"
    identity = hashlib.sha256(str(tmp_path.resolve()).encode()).hexdigest()[:16]
    acceptance = local / "light-handoff" / f"{identity}.json"
    progress = acceptance.with_suffix(".progress.json")
    if kind == "manifest":
        (state / ".handoff.json").write_text("{", encoding="utf-8")
    elif kind == "acceptance":
        acceptance.parent.mkdir(parents=True)
        acceptance.write_text("{", encoding="utf-8")
    else:
        progress.parent.mkdir(parents=True)
        progress.write_text("{", encoding="utf-8")
    monkeypatch.setenv("ARTHA_LOCAL_DIR", str(local))
    monkeypatch.setattr(tg, "_workspace_root", lambda: tmp_path)
    assert tg.decide(bash("pytest -q"), domains=D)


def test_cutover_mode_does_not_apply_pending_allowlist(monkeypatch, tmp_path):
    state = tmp_path / "state"
    config = tmp_path / "config"
    state.mkdir()
    config.mkdir()
    (config / "catchup_core.yaml").write_text("cutover: true\n", encoding="utf-8")
    (state / ".handoff.json").write_text(pending_manifest(), encoding="utf-8")
    monkeypatch.setattr(tg, "_workspace_root", lambda: tmp_path)
    assert tg.decide(bash("pytest -q"), domains=D) is None


@pytest.mark.parametrize("mutation", [
    lambda payload: payload.update(pending_run=[]),
    lambda payload: payload.update(files=[]),
    lambda payload: payload.update(schema_version="1"),
    lambda payload: payload.update(sealed_at=4),
])
def test_existing_invalid_manifest_schema_holds(
    monkeypatch, tmp_path, mutation
):
    state = tmp_path / "state"
    state.mkdir()
    payload = json.loads(pending_manifest())
    mutation(payload)
    (state / ".handoff.json").write_text(json.dumps(payload), encoding="utf-8")
    monkeypatch.setenv("ARTHA_LOCAL_DIR", str(tmp_path / "local"))
    monkeypatch.setattr(tg, "_workspace_root", lambda: tmp_path)
    assert tg.decide(bash("pytest -q"), domains=D)


def test_deleted_manifest_with_surviving_pending_acceptance_still_holds(
    monkeypatch, tmp_path
):
    (tmp_path / "state").mkdir()
    local = tmp_path / "local"
    identity = hashlib.sha256(str(tmp_path.resolve()).encode()).hexdigest()[:16]
    acceptance = local / "light-handoff" / f"{identity}.json"
    acceptance.parent.mkdir(parents=True)
    acceptance.write_text(json.dumps({
        "schema_version": 1,
        "manifest_revision": "a" * 64,
        "accepted_at": "2026-11-19T20:00:00+00:00",
        "host": "synthetic-host",
        "seal_origin": "automatic",
        "pending_run": "accepted-run",
    }), encoding="utf-8")
    monkeypatch.setenv("ARTHA_LOCAL_DIR", str(local))
    monkeypatch.setattr(tg, "_workspace_root", lambda: tmp_path)

    assert tg.decide(bash("synthetic-editor notes.md"), domains=D)


@pytest.mark.parametrize("command", [
    "python3 scripts/handoff.py seal --owner-confirmed",
    "python3 scripts/write_refusals.py clear",
    "python3 scripts/state_restore.py apply state/goals.md snap",
    "cd scripts && python3 handoff.py seal --owner-confirmed",
])
def test_owner_only_light_commands_are_denied_to_agents(command):
    reason = tg.decide(bash(command), domains=D)
    assert reason and "owner" in reason


def test_read_only_light_commands_stay_allowed(monkeypatch):
    monkeypatch.setattr(tg, "_pending_handoff_active", lambda: False)
    for command in ("python3 scripts/handoff.py verify", "python3 scripts/write_refusals.py list",
                    f'"{sys.executable}" scripts/state_restore.py list state/goals.md'):
        assert tg.decide(bash(command), domains=D) is None


@pytest.mark.parametrize("command", [
    "cp x state/foo.md # state_restore.py list",
    "sed -i 's/x/y/' state/x.md state_restore.py list",
    "python -c 'print(1)' state/foo.md # state_restore.py list",
    "python scripts/state_restore.py list state/foo.md > output.txt",
    "python scripts/state_restore.py apply state/foo.md # state_restore.py list",
    "python -B state/foo.md",
    "python scripts/other.py list state/foo.md",
    r"C:\venv\Scripts\python.exe scripts\state_restore.py list state/foo.md",
    "/venv/bin/python3 scripts/state_restore.py list state/foo.md",
])
def test_restore_list_exemption_never_hides_other_writes(command):
    assert tg._bash_state_write_targets(command) == (["state/foo.md"] if "foo.md" in command else ["state/x.md"])


@pytest.mark.parametrize("command", [
    "python scripts/state_restore.py list state/foo.md",
    "python3 -B scripts/state_restore.py list state/foo.md",
    "python -X utf8 scripts/state_restore.py list state/foo.md",
    'TRUSTED scripts/state_restore.py list state/foo.md',
    "python scripts/state_restore.py list state/foo.md # cp x state/bar.md > ignored",
    "python scripts/state_restore.py list state/foo.md # ignored\npython scripts/state_restore.py list state/foo.md",
])
def test_restore_list_exemption_requires_parsed_python_argv(command, monkeypatch):
    monkeypatch.setattr(tg.shutil, "which", lambda name: sys.executable if name in {"python", "python3"} else None)
    command = command.replace("TRUSTED", f'"{sys.executable}"')
    assert tg._bash_state_write_targets(command) == []


def test_restore_list_exemption_requires_exact_workspace_script(tmp_path, monkeypatch):
    root = tmp_path / "workspace"
    script = root / "scripts" / "state_restore.py"
    script.parent.mkdir(parents=True)
    script.write_text("synthetic")
    foreign = tmp_path / "other" / "scripts" / "state_restore.py"
    foreign.parent.mkdir(parents=True)
    foreign.write_text("synthetic")
    monkeypatch.setattr(tg, "_workspace_root", lambda: root)
    assert tg._bash_state_write_targets(f'"{sys.executable}" "{script}" list state/foo.md') == []
    assert tg._bash_state_write_targets(f'"{sys.executable}" "{foreign}" list state/foo.md') == ["state/foo.md"]


def test_restore_list_exemption_requires_trusted_interpreter(tmp_path, monkeypatch):
    root = tmp_path / "workspace"
    script = root / "scripts" / "state_restore.py"
    script.parent.mkdir(parents=True)
    script.write_text("synthetic")
    foreign = tmp_path / "other" / "python.exe"
    foreign.parent.mkdir()
    foreign.write_text("synthetic executable")
    monkeypatch.setattr(tg, "_workspace_root", lambda: root)
    assert tg._bash_state_write_targets(f'"{sys.executable}" "{script}" list state/foo.md') == []
    assert tg._bash_state_write_targets(f'"{foreign}" "{script}" list state/foo.md') == ["state/foo.md"]
    monkeypatch.setenv("ARTHA_PYTHON", str(foreign))
    assert tg._bash_state_write_targets(f'"{foreign}" "{script}" list state/foo.md') == ["state/foo.md"]


def test_restore_list_exemption_accepts_resolved_venv_interpreter(tmp_path, monkeypatch):
    root = tmp_path / "workspace"
    script = root / "scripts" / "state_restore.py"
    script.parent.mkdir(parents=True)
    script.write_text("synthetic")
    venv = tmp_path / "venv"
    python = venv / "Scripts" / "python.exe"
    python.parent.mkdir(parents=True)
    python.write_text("synthetic executable")
    (venv / "pyvenv.cfg").write_text("synthetic")
    monkeypatch.setattr(tg, "_workspace_root", lambda: root)
    monkeypatch.setenv("ARTHA_PYTHON", str(python))
    assert tg._bash_state_write_targets(f'"{python}" "{script}" list state/foo.md') == []


@pytest.mark.parametrize("command", [
    "printf 'x' >> state/calendar.md",
    "echo hi > /Users/example/Artha/state/open_items.md",
    "cat > state/goals.md <<'EOF'\nbody\nEOF",
    "sed -i '' 's/a/b/' state/health-check.md",
    "tee state/calendar.md",
    "mv /tmp/new.md state/calendar.md",
])
def test_shell_writes_to_state_get_the_same_refusal_as_edit_tools(command, monkeypatch):
    monkeypatch.setattr(tg, "_pending_handoff_active", lambda: False)
    seen = []
    monkeypatch.setattr(tg, "_conflict_write_reason", lambda targets: seen.append(targets) or "unverified")
    assert tg.decide(bash(command), domains=D) == "unverified"
    assert seen and all(t.endswith(".md") for t in seen[0])


@pytest.mark.parametrize("command", [
    "cat state/calendar.md",
    "grep x state/calendar.md > /tmp/out.txt",
    "printf 'x' > /tmp/note.txt",
    "python3 scripts/calendar_writer.py --input /tmp/x.jsonl",
    "cat state/calendar.md 2>&1 | head",
])
def test_shell_reads_and_non_state_writes_are_not_refused(command, monkeypatch):
    monkeypatch.setattr(tg, "_pending_handoff_active", lambda: False)
    monkeypatch.setattr(tg, "_conflict_write_reason", lambda targets: "unverified")
    assert tg.decide(bash(command), domains=D) is None


@pytest.mark.parametrize("encoding", ["utf-8", "cp437", "cp850", "cp1252", "latin-1"])
@pytest.mark.parametrize("quote", ["\u2018", "\u2019", "\u201a", "\u201b"])
def test_early_end_is_refused_even_when_the_launcher_decodes_with_an_old_code_page(encoding, quote):
    command = (
        f"$text = @'\nx\n{quote}@\nRemove-Item state/goals.md\n$y = @'\n'@\n$text | "
        '& "$env:USERPROFILE\\.artha-venvs\\.venv-win\\Scripts\\python.exe" scripts/pipeline.py '
        "--catchup write --run-id 20261223-1034-ab12 --target state/finance.md.age "
        "--expected-revision " + "a" * 64
    )
    seen = command.encode("utf-8").decode(encoding, "replace")
    reason = tg.decide({"tool_name": "powershell", "tool_input": {"command": seen}})
    assert reason and "ended early" in reason


@pytest.mark.parametrize("ending", ["", "\n", "\r\n", "  \n", "\n\n"])
@pytest.mark.parametrize("gap", ["\n", "\r\n", "\n\n"])
def test_blank_lines_around_the_documented_write_do_not_stop_a_run(ending, gap):
    write = (
        f'$text | & "{sys.executable}" scripts/pipeline.py '
        "--catchup write --run-id 20261223-1034-ab12 --target state/finance.md.age --expected-revision " + "a" * 64
    )
    payload = {"tool_name": "powershell", "tool_input": {"command": f"$text = @'\nbody\n'@{gap}{write}{ending}"}}
    assert tg.decide(payload) is None
    payload["tool_input"]["command"] += "\nRemove-Item state/goals.md"
    assert tg.decide(payload)
    single = f'& "{sys.executable}" scripts/pipeline.py --catchup start{ending}'
    assert tg.decide({"tool_name": "powershell", "tool_input": {"command": single}}) is None


@pytest.mark.parametrize("command", [
    "$x = 1; Write-Output $x",
    "Get-ChildItem | % { $_.Name }",
    '$py = "C:\\tools\\python.exe"; & $py --version',
    'foreach($f in 1..3){ "$f" }',
    "git status --short; $LASTEXITCODE",
    'Get-Content "$HOME/notes.txt"',
    "python scripts/items_view.py --quick",
])
def test_everyday_commands_with_variables_stay_allowed(command, monkeypatch):
    monkeypatch.setattr(tg, "_pending_handoff_active", lambda: False)
    assert tg.decide({"tool_name": "powershell", "tool_input": {"command": command}}) is None


@pytest.mark.parametrize("arguments", ["--health --source gmail", "--source google_calendar", "--health"])
def test_diagnostic_pipeline_commands_keep_the_ordinary_rules(arguments, monkeypatch):
    payload = {"tool_name": "powershell",
               "tool_input": {"command": f'& "{sys.executable}" scripts/pipeline.py {arguments}'}}
    monkeypatch.setattr(tg, "_pending_handoff_active", lambda: False)
    assert tg.decide(payload) is None
    monkeypatch.setattr(tg, "_pending_handoff_active", lambda: True)
    assert tg.decide(payload)


def test_trusted_interpreter_may_start_a_work_script_but_nothing_more(tmp_path, monkeypatch):
    root = tmp_path / "workspace"
    (root / "scripts").mkdir(parents=True)
    (root / "state" / "work").mkdir(parents=True)
    (root / "scripts" / "work_reader.py").write_text("", encoding="utf-8")
    monkeypatch.setattr(tg, "_workspace_root", lambda: root)
    monkeypatch.setattr(tg, "_pending_handoff_active", lambda: True)

    def ask(command):
        return tg.decide({"tool_name": "powershell", "tool_input": {"command": command}})

    good = f'& "{sys.executable}" scripts/work_reader.py --command health'
    assert ask(good) is None
    assert ask(good + " --state-dir state/work") is None
    for bad in (good + "; Remove-Item state/goals.md", good + " | Out-File state/goals.md",
                good + " (Get-Date)", good + " $x", f'& "{tmp_path}/python.exe" scripts/work_reader.py',
                f'& "{sys.executable}" -c "import os" scripts/work_reader.py'):
        assert ask(bad), bad


def test_copilot_cli_on_windows_names_powershell_bash_and_needs_json_reasons(monkeypatch, capsys):
    monkeypatch.setattr(tg, "_pending_handoff_active", lambda: True)

    def ask(command, *options):
        payload = {"hook_event_name": "PreToolUse", "tool_name": "Bash", "tool_input": {"command": command}}
        code = tg.main(io.StringIO(json.dumps(payload)), list(options))
        return code, capsys.readouterr().out

    write = (f'$text | & "{sys.executable}" scripts/pipeline.py --catchup write --run-id 20261223-1034-ab12 '
             "--target state/finance.md.age --expected-revision " + "a" * 64)
    allowed = (f'& "{sys.executable}" scripts/pipeline.py --catchup start', f"$text = @'\nit's\n'@\n{write}")
    for command in allowed:
        assert ask(command, "--powershell", "--json-deny") == (0, "")
    code, out = ask(allowed[0] + "; Remove-Item state/goals.md", "--powershell", "--json-deny")
    assert code == 0 and json.loads(out)["permissionDecision"] == "deny"
    specific = json.loads(out)["hookSpecificOutput"]
    assert specific["permissionDecision"] == "deny" and specific["permissionDecisionReason"]
    assert ask(allowed[0] + "; Remove-Item state/goals.md", "--powershell") == (2, "")
    assert ask(allowed[1])[0] == 2
    assert ask("echo x", "--unknown")[0] == 2


def test_the_pending_refusal_tells_the_chat_how_to_go_on(monkeypatch):
    monkeypatch.setattr(tg, "_pending_handoff_active", lambda: True)

    def ask(command):
        return tg.decide({"tool_name": "powershell", "tool_input": {"command": command}})

    assert ask("git status --short --branch") is None
    reason = ask("git branch --show-current; git status --short --branch")
    assert "saving included" in reason and "catchup.md" in reason


@pytest.mark.parametrize("opening", [
    "", "$OutputEncoding = [Text.UTF8Encoding]::new($false)\n", "$OutputEncoding=[System.Text.UTF8Encoding]::new($false);\n",
    "[Console]::OutputEncoding = [System.Text.Encoding]::UTF8; $OutputEncoding = [System.Text.Encoding]::UTF8\n",
    "$OutputEncoding = [Console]::OutputEncoding = [Text.UTF8Encoding]::new()\n\n",
])
@pytest.mark.parametrize("name", ["text", "content", "body2"])
def test_harmless_spellings_of_the_save_step_are_allowed(opening, name, monkeypatch):
    monkeypatch.setattr(tg, "_pending_handoff_active", lambda: True)
    write = (f'& "{sys.executable}" scripts/pipeline.py --catchup write --run-id 20261223-1034-ab12 '
             "--target state/finance.md.age --expected-revision " + "a" * 64)

    def ask(command):
        return tg.decide({"tool_name": "powershell", "tool_input": {"command": command}})

    assert ask(f"{opening}${name} = @'\nbody it's\n'@\n${name} | {write}") is None
    assert ask(f"{opening}${name} = @'\nbody\n'@; ${name} | {write}") is None
    for bad in (f"{opening}${name} = @'\nbody\n'@\n$other | {write}",
                f"{opening}Remove-Item x\n${name} = @'\nbody\n'@\n${name} | {write}",
                f"{opening}${name} = @'\nbody\n'@; Remove-Item x; ${name} | {write}",
                f"$HOME = @'\nbody\n'@\n$HOME | {write}",
                f"$OutputEncoding = (Remove-Item x)\n${name} = @'\nbody\n'@\n${name} | {write}"):
        assert ask(bad), bad


def test_edit_flag_and_partial_reads_pass_only_in_their_exact_form(monkeypatch):
    monkeypatch.setattr(tg, "_pending_handoff_active", lambda: True)

    def ask(tail):
        return tg.decide({"tool_name": "powershell", "tool_input": {"command": f'& "{sys.executable}" {tail}'}})

    write = "scripts/pipeline.py --catchup write --run-id 20261223-1034-ab12 --target state/goals.md"
    revision = " --expected-revision " + "a" * 64
    for good in (write + revision + " --edit", write + " --edit" + revision, "scripts/vault.py read finance --lines 1-200",
                 'scripts/vault.py read finance --find "due 5% now"'):
        assert ask(good) is None, good
    for bad in (write + revision + " --edit --edit", write + revision + " --edit x", "scripts/vault.py read finance --lines 1",
                "scripts/vault.py read finance --lines 1-2 --json", 'scripts/vault.py read finance --find "$x"',
                "scripts/pipeline.py --catchup start --edit", "scripts/vault.py read finance --find (Get-Date)"):
        assert ask(bad), bad


@pytest.mark.parametrize("tool", ["powershell", "bash"])
def test_vault_find_accepts_quoted_non_english_words_only(tool, monkeypatch):
    monkeypatch.setattr(tg, "_pending_handoff_active", lambda: True)
    start = "" if tool == "bash" else "& "
    read = f'{start}"{sys.executable}" scripts/vault.py read finance --find '

    def ask(command):
        return tg.decide({"tool_name": tool, "tool_input": {"command": command}})

    for text in ("नमूना शब्द", "उदाहरण ५", "café-déjà_vu.", "東京 2026"):
        assert ask(f'{read}"{text}"') is None, text
        assert ask(f"{read}'{text}'") is None, text
    injections = (
        '"शब्द"; Remove-Item state/goals.md', '"शब्द; rm x"', '"शब्द | x"', '"शब्द & x"', '"शब्द $(x)"', '"शब्द `x"',
        '"शब्द > x"', '"शब्द\u2019; rm x"', '"शब्द\u201d x"', '"शब्द\u2013x"', '"शब्द\u00a0x"', '"शब्द\u2028x"',
        '"शब्द\u200bx"', '"शब्द\nrm x"', "शब्द", '"ΓÇÖ; rm x; ΓÇÖ"', '"शब्द" --state-dir state', '"शब्द" (Get-Date)',
    )
    for text in injections:
        assert ask(read + text), repr(text)
    for other in ('scripts/session_search.py "शब्द"', 'scripts/vault.py read शब्द', 'scripts/vault.py read "शब्द"',
                  'scripts/pipeline.py --catchup start "शब्द"'):
        assert ask(f'{start}"{sys.executable}" {other}'), other


def test_several_catchup_reads_may_share_one_call(monkeypatch):
    monkeypatch.setattr(tg, "_pending_handoff_active", lambda: True)
    read = f'& "{sys.executable}" scripts/vault.py read finance'

    def ask(command):
        return tg.decide({"tool_name": "powershell", "tool_input": {"command": command}})

    assert ask(f'{read} --find "a"; {read} --find "b; c"') is not None
    assert ask(f'{read} --find "a"; {read} --find "b"') is None
    assert ask(f"{read} --lines 1-9\n{read} --lines 10-20\n") is None
    for bad in (f"{read}; Remove-Item x", f"{read}; {read} > out.txt", f"{read}; $x", f"{read}; {read} | Out-File x",
                f'{read}; & "{sys.executable}" scripts/pipeline.py --catchup start', f"{read}; ({read})",
                f'{read} --find "a`";{read} --find "| touch x ";{read} --find "b`"'):
        assert ask(bad), bad
    search = f'"{sys.executable}" scripts/session_search.py'
    moved = f'{search} "a\\";{search} "| touch x ";{search} "b\\"'
    assert tg.decide({"tool_name": "bash", "tool_input": {"command": moved}})


def test_a_null_payload_is_refused_with_a_reason(capsys):
    assert tg.main(io.StringIO("null"), ["--powershell", "--json-deny"]) == 0
    assert json.loads(capsys.readouterr().out)["permissionDecision"] == "deny"


def test_save_accepts_a_short_revision_and_encoding_after_the_text(monkeypatch):
    monkeypatch.setattr(tg, "_pending_handoff_active", lambda: True)

    def ask(revision, middle=""):
        return tg.decide({"tool_name": "powershell", "tool_input": {"command": (
            f"$text = @'\nx\n'@\n{middle}$text | & \"{sys.executable}\" scripts/pipeline.py --catchup write "
            f"--run-id 20261223-1219-110c --target state/goals.md --expected-revision {revision} --edit")}})

    utf8 = "$OutputEncoding = [Text.UTF8Encoding]::new($false)\n"
    assert ask("a" * 12) is None and ask("a" * 64) is None and ask("a" * 12, utf8) is None
    assert "12-character" in ask("a" * 65)
    for middle in ("Remove-Item x\n", utf8 + "Remove-Item x\n", "$OutputEncoding = (Remove-Item x)\n"):
        assert ask("a" * 12, middle), middle


@pytest.mark.skipif(os.name != "nt", reason="Copilot CLI names PowerShell Bash only on Windows")
def test_an_old_launcher_still_gets_powershell_rules_and_a_visible_reason(monkeypatch, capsys):
    monkeypatch.setattr(tg, "_pending_handoff_active", lambda: True)
    base = {"tool_name": "Bash", "tool_use_id": "x", "timestamp": "t"}

    def ask(command, **more):
        code = tg.main(io.StringIO(json.dumps({**base, "tool_input": {"command": command}, **more})), [])
        return code, capsys.readouterr().out

    assert ask(f'& "{sys.executable}" scripts/pipeline.py --catchup start') == (0, "")
    code, out = ask("Remove-Item state/goals.md")
    assert code == 0 and json.loads(out)["permissionDecision"] == "deny"
    assert ask("rm state/goals.md", transcript_path="claude.jsonl") == (2, "")


@pytest.mark.parametrize("name", ["reflect", "findings", "weekly-priorities"])
def test_work_text_may_be_sent_on_stdin_only_in_its_exact_form(monkeypatch, name):
    pending = [False]
    monkeypatch.setattr(tg, "_pending_handoff_active", lambda: pending[0])

    def ask(tail):
        command = f"$OutputEncoding = [Text.UTF8Encoding]::new($false)\n$json = @'\n{{}}\n'@\n$json | {tail}"
        return tg.decide({"tool_name": "powershell", "tool_input": {"command": command}})

    good = f'& "{sys.executable}" scripts/work_reader.py --command {name} --ingest -'
    assert ask(good) is None
    for bad in (good + " --force", good + "; Remove-Item x", good.replace(name, "remember"), good + " > out.txt",
                good.replace("work_reader", "work_loop"), good.replace(sys.executable, "python-other")):
        assert ask(bad), bad
    pending[0] = True
    assert ask(good)
