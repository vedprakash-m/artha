#!/usr/bin/env python3
"""
scripts/tool_guard.py — PreToolUse hook: defence in depth, not the security boundary
=====================================================================================
re-artha §6.6.6 / RA-18.  Reads the hook JSON from stdin and exits 2 (deny, reason on
stderr) for the safety boundaries below:

1. launching a model CLI with a permission-bypassing flag;
2. ``vault.py decrypt`` (writes plaintext State Files to disk; use ``vault.py read <domain>``);
3. reading or writing a plaintext copy of a vault-protected State File;
4. directly writing below ``state/work`` instead of using a Work script.

Known limit: the text guard cannot see Work writes reached through variables,
a changed working directory, or parent-directory mutations. Work journal drift
detection is the authoritative backstop.

Light-mode write refusal: a native write to an allowlisted State File is refused beside a sync
conflict or while the one-laptop handoff is unverified. A shell command that writes such a file
(redirect, tee, sed -i, mv, cp) gets the same refusal as the edit tools.

Everything else exits 0. Invalid or unavailable mandatory hook inputs are denied.
Code-level permissions remain the authority; this hook is defence in depth.
Stdlib only.
"""
from __future__ import annotations

import json
import ntpath
import os
import re
import shlex
import shutil
import sys
import unicodedata
from datetime import datetime
from pathlib import Path
from typing import Any

_FALLBACK_DOMAINS = (
    "immigration", "finance", "insurance", "estate", "health", "audit", "vehicle", "contacts",
    "occasions", "transactions", "kids", "employment", "career_search", "business",
    "caregiving", "mychronicles_inventory",
)
_WORK_CAREER_DENIAL = "Work Career State is Work-only; use approved Work scripts."
_BYPASS = re.compile(
    r"(--dangerously-skip-permissions|--yolo\b|--allow-all(-tools|-paths)?\b|--permission-mode[ =]+bypassPermissions"
    r"|--dangerously-bypass-approvals-and-sandbox)")
_LAUNCHER = re.compile(r"\b(claude|gemini|copilot|codex|opencode)\b")
_DECRYPT = re.compile(r"vault\.py[\"']?\s+decrypt\b")
_FILE_TOOLS = frozenset({
    "read", "view", "edit", "write", "create", "notebookedit", "grep", "rg", "glob",
    "read_file", "write_file", "edit_file", "create_file",
    "replace_string_in_file", "read_workspace_file",
    "apply_patch", "multi_edit",
})
_MUTATING_FILE_TOOLS = frozenset({
    "edit", "write", "create", "notebookedit",
    "write_file", "edit_file", "create_file", "replace_string_in_file",
    "apply_patch", "multi_edit",
})
_PATH_FIELDS = (
    "file_path", "filePath", "path", "paths", "notebook_path",
    "directory", "directoryPath",
)


def _domains() -> tuple[str, ...]:
    # Keep this hook side-effect free. Importing foundation re-executes the interpreter
    # and may consume the hook's stdin more than once on configured installations.
    return tuple(_FALLBACK_DOMAINS)


def _plaintext_state(text: str, domains: tuple[str, ...]) -> str | None:
    pattern = re.compile(
        r"(?:^|[/\s\"'=])state/(?:[A-Za-z0-9_.-]+/)*("
        + "|".join(map(re.escape, domains))
        + r")\.md\b(?!\.age)",
        re.IGNORECASE if sys.platform == "win32" else 0,
    )
    match = pattern.search(text.replace("\\", "/"))
    return match.group(1).lower() if match else None


def _workspace_root() -> Path:
    return Path(__file__).resolve().parent.parent


def _path_from_workspace(value: str, root: Path) -> Path:
    candidate = Path(value).expanduser()
    return candidate if candidate.is_absolute() else root / candidate


def _strip_windows_extended_prefix(value: str) -> str:
    if value.startswith("\\\\?\\UNC\\"):
        return "\\\\" + value.removeprefix("\\\\?\\UNC\\")
    if value.startswith("\\\\?\\"):
        return value.removeprefix("\\\\?\\")
    return value


_HOME_FORM = re.compile(r"(?<![\w$])(?:\$\{env:USERPROFILE\}|\$env:USERPROFILE|\$\{HOME\}|\$HOME|~)(?=$|[/\\])")


def _expand_home(value: str) -> str:
    return _HOME_FORM.sub(lambda _match: str(Path.home()), value)


def _raw_workspace_path(value: str, root: Path) -> Path | None:
    """Join a target to the workspace without normalizing path components."""
    try:
        without_prefix = _strip_windows_extended_prefix(os.path.expanduser(_expand_home(value)))
        if os.name != "nt" and not ntpath.splitdrive(without_prefix)[0]:
            without_prefix = without_prefix.replace("\\", os.sep)
        candidate = Path(without_prefix)
        if not candidate.is_absolute():
            candidate = root / candidate
        return candidate
    except (OSError, RuntimeError, ValueError):
        return None


def _lexical_workspace_path(value: str, root: Path) -> Path | None:
    """Join a target to the workspace without following links or junctions."""
    candidate = _raw_workspace_path(value, root)
    if candidate is None:
        return None
    try:
        return Path(os.path.normpath(candidate))
    except (OSError, RuntimeError, ValueError):
        return None


def _resolve_workspace_path(value: str, root: Path) -> Path | None:
    """Resolve the longest existing prefix and append verified-missing components."""
    candidate = _raw_workspace_path(value, root)
    if candidate is None:
        return None
    missing: list[str] = []
    current = candidate
    try:
        while True:
            try:
                resolved = Path(os.path.realpath(current, strict=True))
                break
            except FileNotFoundError:
                if os.path.lexists(current):
                    return None
                parent = current.parent
                if parent == current:
                    return None
                missing.append(current.name)
                current = parent
        for component in reversed(missing):
            resolved = resolved / component
            if os.path.lexists(resolved):
                return None
        return Path(os.path.normpath(resolved))
    except (OSError, RuntimeError, ValueError):
        return None


def _is_inside(path: Path, directory: Path) -> bool:
    """Compare normalized path components for paths resolved by the caller."""
    try:
        path_name = os.path.normcase(os.path.normpath(path))
        directory_name = os.path.normcase(os.path.normpath(directory))
        if sys.platform == "win32":
            path_name = path_name.casefold()
            directory_name = directory_name.casefold()
        return os.path.commonpath((path_name, directory_name)) == directory_name
    except (OSError, RuntimeError, ValueError):
        return False


def _conflict_write_reason(targets: list[str], *, run_id: str | None = None,
                           attempt: int | str | None = None,
                           run_authority: str | None = None) -> str | None:
    from lib.state_targets import is_light_markdown_target
    from lib.sync_conflicts import ConflictScanUnknown, find_conflicts

    root = _workspace_root()
    inspected_light_target = False
    for value in targets:
        path = _path_from_workspace(value, root)
        if not is_light_markdown_target(path, root):
            continue
        inspected_light_target = True
        try:
            conflicts = find_conflicts(path)
        except ConflictScanUnknown as exc:
            return f"conflict status for {path.name} is unknown; write refused: {exc}"
        if conflicts:
            return (
                f"sync conflict blocks write to {path.name}: "
                + ", ".join(conflict.name for conflict in conflicts)
            )
    if inspected_light_target and _light_mode_enabled(root):
        from handoff import auto_seal, record_guarded_native_edit, verify
        pending = run_id
        authority = run_authority
        attempt_raw = attempt
        if pending is None and authority is None and attempt_raw is None:
            from checkpoint import read_pipeline_progress
            try:
                progress = read_pipeline_progress()
                if progress is not None and progress.get("phase") == "publishing":
                    pending = progress.get("run_id")
                    authority = progress.get("run_authority")
                    attempt_raw = progress.get("attempt")
            except (OSError, RuntimeError):
                return "managed native write progress is unavailable; write refused"
        if pending or authority or attempt_raw:
            try:
                attempt = int(attempt_raw or "0")
            except (TypeError, ValueError):
                return "managed native write attempt is invalid; write refused"
            if not pending or not authority or attempt < 1:
                return "managed native write is missing run identity or authority; write refused"
            for value in targets:
                path = _path_from_workspace(value, root)
                observed = record_guarded_native_edit(
                    root,
                    run_id=pending,
                    attempt=attempt,
                    run_authority=authority,
                    target=os.path.normcase(str(path.absolute())),
                )
                if observed.status != "verified":
                    return (
                        "managed native State File write refused: " + observed.message
                    )
            return None
        result = verify(root, record=False, passive=True, require_run_authority=True)
        if result.status == "refused":
            return f"Light-mode handoff is unverified; native State File write refused: {result.message}"
        if getattr(result, "acceptance_status", None) == "foreign":
            return f"Light-mode handoff is unverified; native State File write refused: {result.message}"
        if result.status != "verified":
            # Take the handoff over for this laptop; conflict copies and write refusals still stop it.
            takeover = auto_seal(root)
            if takeover.status not in {"sealed", "skipped"}:
                return f"Light-mode handoff is unverified; automatic takeover failed; native State File write refused: {takeover.message}"
            result = verify(root, record=False, passive=True, require_run_authority=True)
        if result.status != "verified":
            return f"Light-mode handoff is unverified; native State File write refused: {result.message}"
    return None


def _light_mode_enabled(root: Path) -> bool:
    from lib.light_mode import configured_cutover, effective_cutover
    return not effective_cutover(
        configured=configured_cutover(root),
        environment=os.environ.get("ARTHA_CUTOVER"),
    )


_HEREDOC = re.compile(r"<<-?\s*['\"]?(\w+)['\"]?[^\n]*\n.*?\n\s*\1\b", re.DOTALL)
_SPLIT = re.compile(r"\n|;|&&|\|\|?")
_TEXT_ONLY = {"echo", "printf"}
_OWNER_ONLY = re.compile(r"(?:handoff|write_refusals|state_restore)\.py\s+(?:seal|clear|apply)\b")


def _segments(command: str) -> list[tuple[str, str]]:
    """(program, segment) for each simple command; heredoc bodies are data, not commands."""
    stripped = _HEREDOC.sub("", command)
    quote = ""
    escaped = False
    comment = False
    clean = []
    for index, char in enumerate(stripped):
        if comment:
            if char == "\n":
                comment = False
                clean.append(char)
            continue
        if escaped:
            escaped = False
        elif char == "\\" and quote != "'":
            escaped = True
        elif quote:
            if char == quote:
                quote = ""
        elif char in "\"'":
            quote = char
        elif char == "#" and (index == 0 or stripped[index - 1].isspace()):
            comment = True
            continue
        clean.append(char)
    stripped = "".join(clean)
    out: list[tuple[str, str]] = []
    for part in _SPLIT.split(stripped):
        try:
            words = shlex.split(part, posix=False)
        except ValueError:
            words = part.split()
        while words and re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*=\S*", words[0]):
            words.pop(0)
        if words and words[0] == '&':
            words.pop(0)
        if words:
            program = words[0].strip('"\'').replace('\\', '/').rsplit('/', 1)[-1].lower()
            out.append((program, part.replace('\\', '/')))
    return out


_LINE = r"(?:\r\n|\r|\n)"
_UTF8 = r"\[(?:System\.)?Text\.(?:UTF8Encoding\]::new\((?:\$false)?\)|Encoding\]::UTF8)"
_ENCODING = r"(?:\$OutputEncoding|\[Console\]::(?:Input|Output)Encoding)"
# Harmless encoding lines, each ended by a semicolon or a line break, then one literal text.
_SET_UTF8 = r"(?:\s*" + _ENCODING + r" *= *(?:" + _ENCODING + r" *= *)*" + _UTF8 + r" *(?:;|" + _LINE + r"))"
_PS_INPUT = re.compile(
    _SET_UTF8 + r"*"
    r"\s*\$(?P<name>[A-Za-z][A-Za-z0-9_]*) *= *@' *" + _LINE, re.IGNORECASE
)
_FIXED_NAMES = frozenset({"home", "true", "false", "null", "pid", "host", "outputencoding", "input", "args"})
_FORM = (
    "documented Catch-up command is invalid. Run only this command in the call, with literal values. For text on "
    "stdin use: $text = @'<newline>TEXT<newline>'@<newline>$text | & \"INTERPRETER\" scripts/pipeline.py --catchup "
    "write --run-id ID --target state/NAME --expected-revision REV --edit. REV is the 12-character value that start or the last write returned, "
    "copied exactly. Correct the form and try again"
)
# A launcher that decodes UTF-8 with an older code page turns one typographic quote into
# several non-ASCII characters, so any short non-ASCII run before @ counts as an early end.
_PS_END = re.compile(r"(?:\A|(?<=[\r\n]))(?:'|[^\x00-\x7f]{1,8})@")
_BASH_INPUT = re.compile(r"[ \t]*<<[ \t]*'EOF'[ \t]*\r?\n")
_EARLY_END = (
    "Catch-up stdin ended early; use --input for non-encrypted files, or replace the typographic "
    "quote at the start of that line and use ASCII '@ only at the intended end for encrypted files"
)
_BAD_SYNTAX = (
    "documented command contains unsupported shell syntax; run it alone, in the exact form that "
    "config/workflow/catchup.md shows, with literal arguments only"
)


def _unsafe_shell_text(text: str) -> bool:
    return any(not char.isascii() or (unicodedata.category(char) == "Cc" and char not in "\r\n")
               for char in text)


def _shell_input(command: str, *, bash_shell: bool = False) -> tuple[str, bool, str | None]:
    """Remove only an exact, non-expanding stdin transport; its body is data."""
    opening = _PS_INPUT.match(command)
    if opening:
        if _unsafe_shell_text(command[:opening.end()]):
            return command, False, _BAD_SYNTAX
        end = _PS_END.search(command, opening.end())
        if end is None:
            return command, False, "Catch-up stdin transport is invalid; close it with ASCII '@ at line start"
        if command[end.start()] != "'":
            return command, False, _EARLY_END
        tail = command[end.end():]
        tail = re.sub(r"(?: *" + _LINE + r")* *\Z", "", tail)
        name = opening["name"]
        if name.casefold() in _FIXED_NAMES or not re.fullmatch(
            r"(?: *(?:;|" + _LINE + r"))+(?i:" + _SET_UTF8 + r")* *\$(?i:" + name + r") *\| *[^\r\n]+", tail
        ):
            return command, False, _EARLY_END
        if _unsafe_shell_text(tail):
            return command, False, _BAD_SYNTAX
        return tail.split("|", 1)[1].strip(" "), True, None
    if re.search(r"(?:\A|(?<=[\r\n])) *\$text *= *@(?:\"|[\u2018-\u201f])", command):
        return command, False, "Catch-up stdin transport is invalid; use a quoted heredoc or single-quoted here-string"
    match = _BASH_INPUT.search(command)
    if match:
        if not bash_shell and re.search(r"(?:pipeline|chat_app_check)\.py\b", command[:match.start()]):
            return command, False, "Catch-up heredoc is only supported by bash"
        end = re.search(r"(?:\A|(?<=\n))EOF(?=\n|\Z)", command[match.end():])
        if end is None or command[match.end() + end.end():] not in {"", "\n"}:
            return command, False, "Catch-up heredoc must end with exactly EOF on its own line"
        prefix = command[:match.start()].strip()
        if "pipeline.py" in prefix or "chat_app_check.py" in prefix:
            return prefix, True, None
        return command, False, None
    if re.search(r"<<-?[ \t]*(?:EOF\b|\"EOF\")", command):
        return command, False, "Catch-up stdin transport is invalid; use a quoted heredoc or single-quoted here-string"
    return command, False, None


_BARE = re.compile(r"[A-Za-z0-9._/\\:~-]+")
_HOME_TOKEN = re.compile(r"\$\{env:USERPROFILE\}|\$env:USERPROFILE|\$\{HOME\}|\$HOME")


def _shell_tokens(command: str, *, bash_shell: bool = False, non_english: bool = False) -> list[tuple[str, str]]:
    """``non_english`` also reads a quoted value made only of non-English words; the caller decides where."""
    command = command.strip(" \r\n")
    if not command or "\r" in command or "\n" in command or (not non_english and _unsafe_shell_text(command)):
        return []
    index = 0
    while index < len(command) and command[index] == " ":
        index += 1
    if not bash_shell and index + 1 < len(command) and command[index:index + 2] == "& ":
        index += 2
    result = []
    while index < len(command):
        if command[index] == " ":
            index += 1
            continue
        quote = command[index] if command[index] in "\"'" else ""
        if quote:
            end = command.find(quote, index + 1)
            if end < 0 or (end + 1 < len(command) and command[end + 1] != " "):
                return []
            value = command[index + 1:end]
            if "`" in value or (_unsafe_shell_text(value) and not (
                    non_english and not value.isascii() and _non_english_literal(value))):
                return []
            if bash_shell and "$" in value:
                return []
            if "$" in _HOME_TOKEN.sub("", value):
                return []
            if quote == "'" and _HOME_TOKEN.search(value):
                return []
            index = end + 1
        else:
            end = index
            while end < len(command) and command[end] != " ":
                end += 1
            value = command[index:end]
            if bash_shell and "$" in value:
                return []
            if not _BARE.fullmatch(_HOME_TOKEN.sub("", value)) and not _HOME_TOKEN.fullmatch(value):
                return []
            index = end
        if re.search(r"~[A-Za-z0-9_]", value):
            return []
        result.append((value, quote))
    return result


def _shell_words(command: str) -> list[str]:
    return [value for value, _quote in _shell_tokens(command)]


_STATE_MD = re.compile(
    r"(?:[^\s\"'<>|;&=]*/)?state/(?:[A-Za-z0-9_.-]+/)*[A-Za-z0-9_.-]+\.md(?:\.age)?\b",
    re.IGNORECASE if sys.platform == "win32" else 0,
)
_REDIRECT_TO_STATE = re.compile(
    r">>?\s*[\"']?(?:[^\s\"'<>|;&]*/)?state/"
    r"(?:[A-Za-z0-9_.-]+/)*[A-Za-z0-9_.-]+\.md(?:\.age)?\b",
    re.IGNORECASE if sys.platform == "win32" else 0,
)
_WRITE_PROGRAMS = frozenset({"tee", "mv", "cp", "truncate", "dd", "rm", "install"})
_IN_PLACE = re.compile(r"\s-[A-Za-z]*i\b|\s--in-place\b")
_SINGLE_QUOTED = re.compile(r"'([^']*)'")
_DOUBLE_QUOTED = re.compile(r'"([^"]*)"')
_CODE_DELIMITER = re.compile(r"[\s(){}\[\],;:=<>|&]+")
_READ_ONLY_PROGRAMS = frozenset({
    "cat", "head", "tail", "more", "less", "grep", "rg", "ls", "stat", "file",
    "wc", "get-content", "get-item", "get-childitem",
    "resolve-path", "test-path", "select-string", "measure-object",
    *_TEXT_ONLY,
})


def _bash_state_write_targets(command: str) -> list[str]:
    """State Markdown paths a shell command may write."""
    targets: list[str] = []
    for program, segment in _segments(command):
        paths = _STATE_MD.findall(segment)
        if not paths:
            continue
        if _restore_list_command(segment):
            continue
        mutates = (
            bool(_REDIRECT_TO_STATE.search(segment))
            or program in _WRITE_PROGRAMS
            or (program in {"sed", "perl"} and bool(_IN_PLACE.search(segment)))
        )
        if mutates or program not in _READ_ONLY_PROGRAMS:
            targets.extend(paths)
    return targets


def _restore_list_command(segment: str) -> bool:
    words, failed = _command_words(segment)
    if failed or not words:
        return False
    words = [word.strip("\"'") for word in words]
    if not _trusted_restore_interpreter(words[0]):
        return False
    index = 1
    while index < len(words) and words[index].startswith("-"):
        if words[index] in {"-B", "-u"}:
            index += 1
        elif words[index] == "-X" and index + 1 < len(words) and words[index + 1] == "utf8":
            index += 2
        else:
            return False
    if index + 1 >= len(words):
        return False
    try:
        root = _workspace_root().resolve()
        script = Path(words[index]).expanduser()
        if not script.is_absolute():
            script = root / script
        if os.path.normcase(str(script.resolve())) != os.path.normcase(str((root / "scripts" / "state_restore.py").resolve())):
            return False
    except (OSError, RuntimeError, ValueError):
        return False
    if words[index + 1] != "list":
        return False
    lexer = shlex.shlex(segment, posix=False, punctuation_chars="|&;<>")
    lexer.whitespace_split = True
    lexer.commenters = "#"
    try:
        return not any(token and token[0] not in "\"'" and any(char in token for char in "|&;<>")
                       for token in lexer)
    except ValueError:
        return False


def _trusted_restore_interpreter(value: str) -> bool:
    from _bootstrap import _venv_python

    try:
        value = _expand_home(value)
        if "$" in value or "%" in value:
            return False
        if "/" not in value and "\\" not in value:
            value = shutil.which(value)
            if not value:
                return False
        candidate = Path(value).expanduser()
        if not candidate.is_absolute():
            candidate = _workspace_root() / candidate
        resolved = os.path.normcase(str(candidate.resolve()))
        if sys.executable and resolved == os.path.normcase(str(Path(sys.executable).resolve())):
            return True
        venv = Path(_venv_python()).expanduser()
        return (
            (venv.parent.parent / "pyvenv.cfg").is_file()
            and resolved == os.path.normcase(str(venv.resolve()))
        )
    except (OSError, RuntimeError, ValueError):
        return False


_CATCHUP_SCRIPTS = frozenset({
    "scripts/pipeline.py", "scripts/vault.py", "scripts/write_refusals.py",
    "scripts/preflight.py", "scripts/state_guard.py", "scripts/lib/local_paths.py",
    "scripts/stale_banner.py", "scripts/session_search.py", "scripts/planning_signals.py",
    "scripts/learning_records.py", "tmp/chat_app_check.py",
})


def _exact_script(value: str, root: Path) -> str | None:
    if "$" in _expand_home(value) or "%" in value:
        return None
    script = _resolve_workspace_path(value, root)
    if script is None or not _is_inside(script, root.resolve()):
        return None
    for name in _CATCHUP_SCRIPTS:
        expected = _resolve_workspace_path(name, root)
        if expected is not None and os.path.normcase(script) == os.path.normcase(expected):
            return name
    return None


def _work_target(value: str, root: Path) -> bool:
    lexical = _lexical_workspace_path(value, root)
    resolved = _resolve_workspace_path(value, root)
    work = _resolve_workspace_path("state/work", root)
    if lexical is None or resolved is None or work is None:
        return True
    parts = tuple(part.casefold() for part in lexical.parts)
    lexical_work = _lexical_workspace_path("state/work", root)
    return (
        (lexical_work is not None and _is_inside(lexical, lexical_work))
        or _is_inside(resolved, work)
        or (lexical.is_relative_to(root) and
            any(parts[index:index + 2] == ("state", "work") for index in range(len(parts) - 1)))
    )


def _catchup_target(value: str, root: Path) -> bool:
    if not re.fullmatch(r"state[/\\][A-Za-z0-9_-]+(?:\.[A-Za-z0-9_-]+)*"
                        r"(?:\.md(?:\.age)?|\.yaml|\.yml|\.json)", value):
        return False
    lexical = _lexical_workspace_path(value, root)
    resolved = _resolve_workspace_path(value, root)
    state = _resolve_workspace_path("state", root)
    if lexical is None or resolved is None or state is None:
        return False
    lexical_state = _lexical_workspace_path("state", root)
    return (
        lexical_state is not None and _is_inside(lexical, lexical_state)
        and _is_inside(resolved, state) and not _work_target(value, root)
    )


def _private_catchup_path(value: str, run_id: str) -> bool:
    from lib.local_paths import local_dir_path
    try:
        path = Path(_expand_home(value)).expanduser()
        parent = (local_dir_path() / "catchup" / run_id).absolute()
        resolved = _resolve_workspace_path(str(path), _workspace_root())
        return (path.is_absolute() and ".." not in path.parts and path.parent == parent
                and path.name not in {"", ".", ".."} and not path.name.startswith(".")
                and resolved is not None and resolved.parent == parent.resolve()
                and not _work_target(str(path), _workspace_root()))
    except (OSError, RuntimeError, ValueError):
        return False


def _home_path(value: str, quote: str) -> bool:
    return "$" not in value or (quote != "'" and "$" not in _HOME_TOKEN.sub("", value))


def _search_literal(value: str, quote: str) -> bool:
    safe = (not _unsafe_shell_text(value)) if value.isascii() else bool(quote) and _non_english_literal(value)
    return safe and not any(char in value for char in "$`") and (
        not any(char in value for char in "%@") or quote in {"'", '"'}
    )


def _non_english_literal(value: str) -> bool:
    """Non-ASCII search text: letters, marks, digits, spaces and ``.,-_`` only. With no shell operator in it,
    a launcher that misreads the bytes of a typographic quote cannot hide a second command."""
    return all(unicodedata.category(char)[0] in "LM" or unicodedata.category(char) == "Nd" or char in " .,-_"
               for char in value)


def _learning_date(value: str) -> bool:
    if not re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}", value):
        return False
    try:
        datetime.strptime(value, "%Y-%m-%d")
        return True
    except ValueError:
        return False


def _learning_busy(value: str) -> bool:
    if not re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2} [0-9]{2}:[0-9]{2}-[0-9]{2}:[0-9]{2}", value):
        return False
    try:
        datetime.strptime(value[:10], "%Y-%m-%d")
        datetime.strptime(value[11:16], "%H:%M")
        datetime.strptime(value[17:], "%H:%M")
        return True
    except ValueError:
        return False


def _learning_args(args: list[tuple[str, str]]) -> bool:
    words = [value for value, _quote in args]
    if not words:
        return False
    if words[0] == "next":
        return len(words) == 1 or (len(words) == 3 and words[1] == "--minutes"
                                   and re.fullmatch(r"0*[1-9][0-9]*", words[2]) is not None)
    if words[0] == "week":
        if (len(words) < 5 or words[1] != "--from" or words[3] != "--to"
                or not _learning_date(words[2]) or not _learning_date(words[4])):
            return False
        return (len(words) - 5) % 2 == 0 and all(
            words[index] == "--busy" and args[index + 1][1] in {"'", '"'} and _learning_busy(words[index + 1])
            for index in range(5, len(words), 2)
        )
    if words[0] == "cost":
        return len(words) == 2 and re.fullmatch(r"R[1-9][0-9]*", words[1]) is not None
    if words[0] == "check":
        return len(words) == 1
    if words[0] == "find":
        if (len(words) < 2 or args[1][1] not in {"'", '"'} or words[1].startswith("-")
                or not _search_literal(*args[1]) or re.search(r"[;&|<>()]", words[1])):
            return False
        return len(words) == 2 or (len(words) == 4 and words[2] == "--page"
                                   and re.fullmatch(r"0*[1-9][0-9]*", words[3]) is not None)
    if words[0] == "count":
        if len(words) == 1:
            return True
        if len(words) not in {3, 5}:
            return False
        options = {}
        for index in range(1, len(words), 2):
            flag, value = words[index:index + 2]
            if flag in options or flag == "--year" and (not re.fullmatch(r"[0-9]{4}", value) or value == "0000"):
                return False
            if flag == "--since" and not _learning_date(value):
                return False
            if flag not in {"--year", "--since"}:
                return False
            options[flag] = value
        return True
    return False


def _catchup_command(command: str, *, stdin: bool = False, bash_shell: bool = False) -> bool:
    tokens = _shell_tokens(command, bash_shell=bash_shell, non_english=True)
    words = [value for value, _quote in tokens]
    if not words or not _trusted_restore_interpreter(words[0]):
        return False
    if not bash_shell and tokens[0][1] and not command.lstrip(" ").startswith("& "):
        return False
    if not _home_path(*tokens[0]):
        return False
    index = 1
    while index < len(words) and words[index] in {"-B", "-u"}:
        index += 1
    if index + 1 < len(words) and words[index] == "-X" and words[index + 1] == "utf8":
        index += 2
    if index >= len(words):
        return False
    root = _workspace_root()
    if not _home_path(*tokens[index]):
        return False
    script = _exact_script(words[index], root)
    if script is None:
        return False
    args = words[index + 1:]
    searched = index + 4 if script == "scripts/vault.py" and args[:1] == ["read"] and args[2:3] == ["--find"] else None
    if script == "scripts/learning_records.py":
        if words[index].replace("\\", "/") != script:
            return False
        if args[:1] == ["find"]:
            searched = index + 2
    if any(not word.isascii() and position != searched for position, word in enumerate(words)):
        return False
    if bash_shell and any(re.search(r"[$`(){}*?\[\]]", word) for word in args):
        return False
    searches = script == "scripts/session_search.py" or args[:1] == ["read"] and args[2:3] == ["--find"]
    if not searches and any("%" in word or "@" in word for word in args):
        return False
    if script != "scripts/session_search.py" and any(
        "$" in word and (position == 0 or args[position - 1] not in {"--input", "--briefing"})
        for position, word in enumerate(args)
    ):
        return False
    if script == "scripts/pipeline.py":
        if len(args) < 2 or args[0] != "--catchup":
            return False
        if args[1] == "start":
            return not stdin and args[2:] in ([], ["--take-over"])
        if args[1] == "write":
            if args.count("--edit") == 1:
                position = args.index("--edit")
                if tokens[index + 1 + position][1]:
                    return False
                args = args[:position] + args[position + 1:]
                tokens = tokens[:index + 1 + position] + tokens[index + 2 + position:]
            required = {"--run-id", "--target"}
            allowed = required | {"--expected-revision", "--input"}
        elif args[1] == "finish":
            if stdin:
                return False
            required = {"--run-id", "--briefing"}
            allowed = required
        else:
            return False
        options: dict[str, str] = {}
        option_quotes: dict[str, str] = {}
        if len(args[2:]) % 2:
            return False
        for flag, value in zip(args[2::2], args[3::2], strict=True):
            if flag not in allowed or flag in options or value.startswith("-"):
                return False
            if not value and flag != "--expected-revision":
                return False
            options[flag] = value
            option_quotes[flag] = tokens[index + 3 + 2 * (len(options) - 1) + 1][1]
        if not required.issubset(options):
            return False
        run_id = options["--run-id"]
        if not re.fullmatch(r"[0-9]{8}-[0-9]{4}-[0-9a-f]{4}", run_id):
            return False
        try:
            datetime.strptime(run_id[:13], "%Y%m%d-%H%M")
        except ValueError:
            return False
        if "--expected-revision" in options and not re.fullmatch(r"(?:[0-9a-f]{12}|[0-9a-f]{64})?",
                                                                  options["--expected-revision"]):
            return False
        if "--expected-revision" in options and not options["--expected-revision"] and (
            option_quotes["--expected-revision"] not in {"'", '"'}
        ):
            return False
        if "--target" in options and not _home_path(options["--target"], option_quotes["--target"]):
            return False
        for flag in ("--input", "--briefing"):
            if flag in options and not _home_path(options[flag], option_quotes[flag]):
                return False
        if any("$" in options[flag] for flag in ("--run-id", "--expected-revision") if flag in options):
            return False
        if args[1] == "write":
            return (
                _catchup_target(options["--target"], root)
                and ("--input" not in options or _private_catchup_path(options["--input"], run_id))
                and ("--input" not in options or not options["--target"].endswith(".age"))
            )
        return _private_catchup_path(options["--briefing"], run_id)
    if stdin:
        if script == "tmp/chat_app_check.py":
            return not args or (len(args) == 1 and tokens[index + 1][1] in {"'", '"'}
                                and re.fullmatch(r"[A-Za-z0-9 .-]+", args[0]) is not None)
        return False
    if script == "scripts/vault.py":
        return len(args) >= 2 and args[0] == "read" and bool(re.fullmatch(r"[A-Za-z0-9_-]+", args[1])) and (
            args[2:] in ([], ["--json"])
            or len(args) == 4 and args[2] == "--lines" and bool(re.fullmatch(r"[0-9]{1,7}-[0-9]{1,7}", args[3]))
            or len(args) == 4 and args[2] == "--find" and _search_literal(*tokens[index + 4])
        )
    if script == "scripts/write_refusals.py":
        return args == ["list"]
    if script == "scripts/preflight.py":
        return args in (["--read-only"], ["--read-only", "--json"], ["--read-only", "--advisory"])
    if script == "scripts/state_guard.py":
        return args in (["check"], ["snapshot"])
    if script == "scripts/lib/local_paths.py":
        return args == ["--read-eligible"]
    if script == "scripts/stale_banner.py":
        return args in (["--coverage-line"], ["--coverage-line", "--check-mychronicles"])
    if script == "scripts/session_search.py":
        return (bool(args) and (len(args) == 1 or args[1:] == ["--json"])
                and _search_literal(*tokens[index + 1]))
    if script == "scripts/planning_signals.py":
        return args in (["followups"], ["followups", "--limit", "3"])
    if script == "scripts/learning_records.py":
        return _learning_args(tokens[index + 1:])
    return (script == "tmp/chat_app_check.py" and (not args or (
        len(args) == 1 and tokens[index + 1][1] in {"'", '"'}
        and re.fullmatch(r"[A-Za-z0-9 .-]+", args[0]) is not None
    )))


def _catchup_reads(command: str) -> bool:
    """Several read-only PowerShell Catch-up commands in one call; every part must pass alone, quotes
    included. Not for bash, where a backslash can move a quote across parts."""
    parts = [part for part in re.split(r"[;\r\n]+", command) if part.strip()]
    return len(parts) > 1 and all(
        _catchup_command(part) and "`" not in part and not re.search(r"--catchup|state_guard", part, re.IGNORECASE)
        for part in parts
    )


def _host_chat_command(command: str, *, bash_shell: bool = False) -> bool:
    tokens = _shell_tokens(command, bash_shell=bash_shell)
    words = [value for value, _quote in tokens]
    if not words or tokens[0][1] or words[0].casefold() != "new-item":
        return False
    flags = set()
    path = None
    index = 1
    while index < len(words):
        word = words[index].casefold()
        if word.startswith("-") and tokens[index][1]:
            return False
        if word == "-itemtype" and index + 1 < len(words) and words[index + 1].casefold() == "directory":
            flags.add(word)
            index += 2
        elif word in {"-force", "-path"}:
            if word == "-path" and index + 1 < len(words):
                if not _home_path(*tokens[index + 1]):
                    return False
                path = words[index + 1]
                index += 2
            elif word == "-force":
                flags.add(word)
                index += 1
            else:
                return False
        elif path is None:
            if not _home_path(*tokens[index]):
                return False
            path = words[index]
            index += 1
        else:
            return False
    if path is None or "-itemtype" not in flags:
        return False
    return _chat_check_target(path) == "directory"


def _reflection_ingest(command: str, *, bash_shell: bool = False) -> bool:
    """The documented ways to send a reflection or Work findings on stdin: exact arguments, trusted interpreter."""
    words = [value for value, _quote in _shell_tokens(command, bash_shell=bash_shell)]
    return (len(words) == 6 and _trusted_restore_interpreter(words[0])
            and words[1].replace("\\", "/") == "scripts/work_reader.py"
            and words[2] == "--command" and words[3] in ("reflect", "findings", "weekly-priorities") and words[4:] == ["--ingest", "-"])


def _invalid_catchup_shell(command: str, *, stdin: bool, allow_decrypt: bool) -> bool:
    script = re.search(r"(?:^|[/\\\s'\";|])(pipeline|chat_app_check)\.py\b", command, re.IGNORECASE)
    if script and (script.group(1).casefold() == "chat_app_check" or "--catchup" in command.casefold()):
        return True
    if stdin:
        return True
    if allow_decrypt and _DECRYPT.search(command):
        return False
    if re.search(r"(?:^|[/\\\s'\";|])(?:vault|write_refusals|preflight|state_guard|stale_banner|"
                 r"session_search|planning_signals|local_paths)\.py\b", command, re.IGNORECASE):
        words = _shell_words(command)
        if words and ("/" in words[0] or "\\" in words[0]) and not _trusted_restore_interpreter(words[0]):
            return True
    return False


def _chat_check_target(value: str) -> str | None:
    if "$" in _expand_home(value) or "%" in value:
        return None
    candidate = _raw_workspace_path(value, _workspace_root())
    if candidate is None:
        return None
    home = Path.home()
    resolved = _resolve_workspace_path(value, _workspace_root())
    work = _resolve_workspace_path("state/work", _workspace_root())
    if resolved is not None and work is not None and _is_inside(resolved, work):
        return None
    if os.path.normcase(os.path.normpath(candidate)) == os.path.normcase(home / ".artha-chat-check"):
        return "directory"
    if os.path.normcase(os.path.normpath(candidate)) == os.path.normcase(home / ".artha-chat-check" / "draft.md"):
        return "draft"
    return None


def _candidate_values(text: str, words: list[str]) -> set[str]:
    values: set[str] = set()
    for match in _SINGLE_QUOTED.finditer(text):
        values.add(match.group(1))
    for match in _DOUBLE_QUOTED.finditer(text):
        values.add(match.group(1))
    for source in [*words, text]:
        cleaned = source.strip().strip("\"'")
        if cleaned and not (source == text and source.lstrip().startswith(("'", '"')) and any(c.isspace() for c in source)):
            values.add(cleaned)
        if ntpath.splitdrive(cleaned)[0]:
            continue
        values.update(piece.strip("\"'") for piece in _CODE_DELIMITER.split(source) if piece)
    return values


def _command_words(command: str) -> tuple[list[str], bool]:
    try:
        return shlex.split(command, posix=os.name != "nt"), False
    except ValueError:
        return [], True


def _work_path_referenced(segment: str, root: Path, words: list[str]) -> bool:
    lexical_work_root = _lexical_workspace_path(str(root / "state" / "work"), root)
    work_root = _resolve_workspace_path(str(root / "state" / "work"), root)
    if lexical_work_root is None or work_root is None:
        return True
    for value in _candidate_values(segment, words):
        lexical = _lexical_workspace_path(value, root)
        if lexical is None:
            return True
        if _is_inside(lexical, lexical_work_root):
            return True
        if re.search(r"[\r\n;&|><`]", value):
            continue
        if value == segment and any(character.isspace() for character in value):
            continue
        if "/" not in value and "\\" not in value and not os.path.lexists(lexical):
            continue
        resolved = _resolve_workspace_path(value, root)
        if resolved is None:
            return True
        if _is_inside(resolved, work_root):
            return True
    return False


def _shell_path_reason(segment: str, root: Path, words: list[str]) -> str | None:
    work = _resolve_workspace_path("state/work", root)
    lexical_work = _lexical_workspace_path("state/work", root)
    if work is None or lexical_work is None:
        return "shell path could not resolve; command refused"
    unresolved = None  # a Work path found later is the more useful reason
    for value in _candidate_values(segment, words):
        if value == "$env" and _HOME_FORM.search(segment):
            continue
        if re.search(r"[\r\n;&|><]", value):
            continue
        if value.strip("\"'") == segment.strip().strip("\"'") and any(character.isspace() for character in value):
            continue
        value = value.strip("`")
        lexical = _lexical_workspace_path(value, root)
        if lexical is None:
            if re.search(r"\$(?:\w+|\{[^}]*\})|%[^%\s]+%", value):
                unresolved = "shell path could not resolve; command refused"
                continue
            if value.startswith(("state/", "state\\", "./", ".\\", "../", "..\\")) or ntpath.isabs(value):
                unresolved = "shell path could not resolve; command refused"
                continue
            continue
        if _is_inside(lexical, lexical_work):
            return "Work state is journaled; use approved Work scripts for writes"
        parts = tuple(part.casefold() for part in lexical.parts)
        if lexical.is_relative_to(root) and any(
            parts[index:index + 2] == ("state", "work") for index in range(len(parts) - 1)
        ):
            return "Work state is journaled; use approved Work scripts for writes"
        if "/" not in value and "\\" not in value and not os.path.lexists(lexical):
            continue
        resolved = _resolve_workspace_path(value, root)
        if resolved is None:
            unresolved = "shell path could not resolve; command refused"
            continue
        if _is_inside(resolved, work):
            return "Work state is journaled; use approved Work scripts for writes"
    return unresolved


def _program_name(word: str) -> str:
    return word.strip("\"'&").replace("\\", "/").rsplit("/", 1)[-1].casefold()


def _is_approved_work_script(
    command: str,
    words: list[str],
    root: Path,
    *,
    require_file: bool = True,
) -> bool:
    """Allow python/python3/python.exe/py basenames; interpreter paths and pythonw are untrusted."""
    if command.lstrip().startswith("& "):
        tokens = _shell_tokens(command)
        if not tokens or not _trusted_restore_interpreter(tokens[0][0]):
            return False
        words = [value for value, _quote in tokens]
        command = command.lstrip()[2:]
    if re.search(r"[\r\n;&|><`]|[$]\(|[$]\{", command):
        return False
    if not words or _program_name(words[0]) not in {
        "python", "python3", "python.exe", "py",
    }:
        return False
    index = 1
    while index < len(words):
        flag = words[index].strip("\"'")
        if flag in {"-u", "-B"}:
            index += 1
        elif flag == "-X" and index + 1 < len(words) and words[index + 1].strip("\"'") == "utf8":
            index += 2
        else:
            break
    if index >= len(words):
        return False
    if any(word.strip("\"'") in {"-c", "-m"} for word in words[1:index + 1]):
        return False
    script = _resolve_workspace_path(words[index].strip("\"'"), root)
    scripts_root = _resolve_workspace_path("scripts", root)
    if script is None or scripts_root is None or not _is_inside(script, scripts_root):
        return False
    try:
        if require_file and not script.is_file():
            return False
        parts = script.relative_to(scripts_root).parts
    except (OSError, ValueError):
        return False
    return (
        len(parts) == 1
        and parts[0].casefold().startswith("work_")
        and parts[0].casefold().endswith(".py")
    ) or (
        len(parts) == 2
        and parts[0].casefold() == "work"
        and parts[1].casefold().endswith(".py")
    )


def _shell_work_state_reason(command: str) -> str | None:
    root = _workspace_root()
    words, parse_failed = _command_words(command)
    reason = _shell_path_reason(command, root, words)
    if reason is None:
        return None
    if reason != "Work state is journaled; use approved Work scripts for writes":
        return reason
    if not parse_failed and _is_approved_work_script(command, words, root):
        return None
    return reason


def _pending_handoff_active() -> bool:
    root = _workspace_root()
    from handoff import (
        _acceptance_path,
        _pending_run,
        _read_acceptance,
        _read_manifest_bytes,
        _read_private_progress,
    )

    if not _light_mode_enabled(root):
        return False

    acceptance = _read_acceptance(root)
    if acceptance.status == "valid" and acceptance.payload is not None:
        pending = acceptance.payload.get("pending_run")
        if isinstance(pending, str) and pending:
            return True
    progress = _read_private_progress(root)
    if progress.status in {"valid", "unreadable"}:
        return True
    manifest = root / "state" / ".handoff.json"
    try:
        _raw, payload, _sealed_at, _origin = _read_manifest_bytes(manifest)
    except FileNotFoundError:
        payload = None
    except (OSError, UnicodeDecodeError, KeyError, TypeError, ValueError, json.JSONDecodeError):
        return True
    if payload is not None and _pending_run(payload) is not None:
        return True
    try:
        acceptance_path = _acceptance_path(root, create=False)
    except FileNotFoundError:
        acceptance_path = None
    except (OSError, ValueError):
        return True
    return (
        acceptance.status == "unreadable"
        or (acceptance_path is not None and not acceptance_path.exists())
    )


_PENDING_READ_ONLY = frozenset({
    "git", "get-content", "type", "cat", "ls", "dir", "get-childitem",
    "select-string", "findstr", "echo",
})
_GIT_READ_ONLY_SUBCOMMANDS = frozenset({"status", "log", "diff", "show"})
_GIT_SAFE_FLAGS = frozenset({
    "--oneline", "--stat", "--name-only", "--name-status", "--short",
    "--porcelain", "--cached", "--no-pager", "--branch",
})
_READ_SAFE_FLAGS = {
    "cat": frozenset({"-n", "--number", "-b", "--number-nonblank"}),
    "type": frozenset(),
    "get-content": frozenset({"-path", "-encoding", "-totalcount", "-tail"}),
    "ls": frozenset({"-l", "-a", "-h", "--long", "--all", "--human-readable"}),
    "dir": frozenset({"/b", "/a", "/s", "/q"}),
    "get-childitem": frozenset({"-path", "-name", "-file", "-directory", "-recurse"}),
    "select-string": frozenset({"-path", "-pattern", "-literalpath", "-simplematch"}),
    "findstr": frozenset({"/n", "/i", "/m", "/b", "/e", "/r", "/c:", "/s"}),
}
_SHELL_CONTROL = re.compile(r"[;&|><`]|\$\(|\$\w|%[^%\s]+%|\*|\?")
_LITERAL_OPERAND = re.compile(r"[\w\s./\\:@=,+-]+")
_OPERAND_CONTROL = frozenset("$`(){ };|&")


def _literal_operands(words: list[str]) -> bool:
    for word in words:
        literal = word.strip("\"'")
        if (
            literal.startswith("@")
            or any(character in literal for character in _OPERAND_CONTROL)
            or _LITERAL_OPERAND.fullmatch(literal) is None
            or _SHELL_CONTROL.search(literal)
        ):
            return False
    return True


def _pending_read_only_allowed(command: str) -> bool:
    if "\n" in command or "\r" in command or _SHELL_CONTROL.search(command):
        return False
    try:
        words = shlex.split(command, posix=False)
    except ValueError:
        return False
    while words and re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*=\S*", words[0]):
        return False
    if words and words[0] == "&":
        return False
    if not words:
        return False
    program_token = words[0].strip("\"'")
    if any(separator in program_token for separator in ("\\", "/", ":")):
        return False
    program = program_token.lower()
    if program.endswith(".exe"):
        return False
    args = [word.strip("\"'") for word in words[1:]]
    if program not in _PENDING_READ_ONLY or not _literal_operands(args):
        return False
    if program == "git":
        return _safe_git_args(args)
    if program == "echo":
        return True
    safe_flags = _READ_SAFE_FLAGS[program]
    index = 0
    while index < len(args):
        arg = args[index]
        if arg.startswith("-") or program in {"dir", "findstr"} and arg.startswith("/"):
            lowered = arg.lower()
            if lowered in safe_flags:
                index += 1
                continue
            if program == "findstr" and lowered.startswith("/c:") and len(lowered) > 3:
                index += 1
                continue
            if index + 1 < len(args) and lowered in {
                "-path", "-pattern", "-literalpath", "-encoding", "-totalcount", "-tail",
            }:
                index += 2
                if _literal_operands([args[index - 1]]):
                    continue
            return False
        index += 1
    return True


def _safe_git_args(args: list[str]) -> bool:
    index = 0
    if args and args[0].lower() == "--no-pager":
        index += 1
    if index >= len(args):
        return False
    subcommand = args[index].lower()
    if subcommand not in _GIT_READ_ONLY_SUBCOMMANDS:
        return False
    index += 1
    while index < len(args):
        arg = args[index]
        lowered = arg.lower()
        if arg == "--":
            index += 1
            break
        if lowered == "-n":
            if index + 1 >= len(args) or not args[index + 1].isdigit():
                return False
            index += 2
            continue
        if re.fullmatch(r"-n\d+", lowered) or re.fullmatch(r"-\d+", lowered):
            index += 1
            continue
        if lowered.startswith("--format="):
            value = arg.split("=", 1)[1]
            if _literal_operands([value]) and "%(" not in value:
                index += 1
                continue
            return False
        if lowered in _GIT_SAFE_FLAGS:
            if lowered == "--no-pager":
                return False
            index += 1
            continue
        if arg.startswith("-"):
            return False
        index += 1
    return _literal_operands(args[index:])


def _bash_reason(command: str, allow_decrypt: bool, domains: tuple[str, ...]) -> str | None:
    lowered = command.casefold()
    if ("mychronicles_enrollment.json" in lowered
            or re.search(r"(?:vault(?:_cat)?|state_restore)\.py\b[^\n]*\bmychronicles_inventory\b", lowered)
            or re.search(r"\bmychronicles\.py\b", lowered)):
        return "MyChronicles enrollment and private review require the owner terminal"
    for program, segment in _segments(command):
        if program in _TEXT_ONLY:
            continue
        if _BYPASS.search(segment) and _LAUNCHER.search(segment) and program not in {"grep", "rg", "git"}:
            return "launching a model CLI with a permission-bypassing flag is not allowed (re-artha §6.6)"
        if program.startswith("python") and _DECRYPT.search(segment) and not allow_decrypt:
            return "`vault.py decrypt` writes plaintext to disk; use `vault.py read <domain>` (re-artha §10.6)"
        if program.startswith("python") and _OWNER_ONLY.search(segment):
            return "this Light-mode command is owner-only; the owner runs it in their own terminal"
        if _plaintext_state(segment.casefold(), ("work-career",)):
            return _WORK_CAREER_DENIAL
        found = _plaintext_state(segment, domains)
        if found:
            return f"state/{found}.md is vault-protected; read it with `vault.py read {found}`"
    return None


class GuardInputError(ValueError):
    """The host hook payload is not structured enough to authorize a decision."""


_PATCH_PATH = re.compile(r"\*\*\* (?:Add File|Update File|Delete File|Move to): (.+)")


def _patch_targets(patch: str) -> list[str]:
    """Read file and move headers from an apply_patch request."""
    lines = patch.strip().splitlines()
    if not lines or lines[0] != "*** Begin Patch" or lines[-1] != "*** End Patch":
        raise GuardInputError("patch needs begin and end markers")
    targets = []
    previous_update_index: int | None = None
    for line in lines[1:-1]:
        if match := _PATCH_PATH.fullmatch(line):
            target = match[1].strip()
            if not target or "\x00" in target:
                raise GuardInputError("patch has an invalid path")
            if line.startswith("*** Move to:"):
                targets.append(target)
                previous_update_index = None
            else:
                targets.append(target)
                previous_update_index = (
                    len(targets) - 1 if line.startswith("*** Update File:") else None
                )
        elif line != "*** End of File" and not line.startswith(("+", "-", " ", "@@")):
            raise GuardInputError("patch has an unrecognized line")
    if not targets:
        raise GuardInputError("patch has no file paths")
    return targets


def decide(payload: dict[str, Any], *, allow_decrypt: bool = False,
           domains: tuple[str, ...] | None = None) -> str | None:
    """Return a denial reason, or None to allow."""
    if not isinstance(payload, dict):
        raise GuardInputError("hook payload must be an object")
    raw_tool = payload.get("tool_name", payload.get("toolName"))
    if not isinstance(raw_tool, str):
        raise GuardInputError("hook payload needs a string tool name")
    tool = raw_tool.strip()
    if not tool:
        raise GuardInputError("hook payload needs a tool name")
    normalized = tool.lower()
    if normalized == "copilot_applypatch":
        normalized = "apply_patch"
    patch_tool = normalized in {"apply_patch", "edit"}
    args = payload.get("tool_input", payload.get("toolArgs"))
    if args is None:
        args = {}
    if isinstance(args, str) and not (patch_tool and args.lstrip().startswith("*** Begin Patch")):
        try:
            args = json.loads(args)
        except ValueError:
            raise GuardInputError("tool arguments are not valid JSON or a recognized patch") from None
    if patch_tool and isinstance(args, str):
        args = {"input": args}
    if not isinstance(args, dict):
        raise GuardInputError("tool arguments must be an object")
    domains = domains if domains is not None else _domains()
    if normalized in {"bash", "powershell", "run_in_terminal", "shell", "terminal"}:
        command = args.get("command")
        if not isinstance(command, str):
            raise GuardInputError("shell hook needs a string command")
        bash_shell = normalized == "bash"
        command, stdin, transport_reason = _shell_input(command, bash_shell=bash_shell)
        if transport_reason:
            return transport_reason
        if _unsafe_shell_text(command) and (
            stdin or re.search(r"(?:scripts|tmp)/[\w/.-]+\.py\b|new-item", command, re.IGNORECASE)
        ) and not (not stdin and (_catchup_command(command, bash_shell=bash_shell)
                                  or not bash_shell and _catchup_reads(command))):
            return _BAD_SYNTAX
        reason = _bash_reason(command, allow_decrypt, domains)
        if reason:
            return reason
        if _catchup_command(command, stdin=stdin, bash_shell=bash_shell) or (
            not stdin and (_host_chat_command(command, bash_shell=bash_shell)
                           or not bash_shell and _catchup_reads(command))
        ):
            return None
        if stdin and not _pending_handoff_active() and _reflection_ingest(command, bash_shell=bash_shell):
            return None
        work_reason = _shell_work_state_reason(command)
        if work_reason and work_reason.startswith("Work state"):
            return work_reason
        if work_reason and "could not resolve" in work_reason and re.search(
            r"\$(?:[A-Za-z_]\w*|\{[^}]*\})|%[^%\s]+%", _expand_home(command)
        ):
            return work_reason
        if _invalid_catchup_shell(command, stdin=stdin, allow_decrypt=allow_decrypt):
            return _FORM
        if _pending_handoff_active():
            if (
                work_reason is None
                and re.search(r"state[\\/]+work", command, re.IGNORECASE)
            ):
                return None
            if work_reason:
                return (
                    f"{work_reason}; pending publication held the shell command"
                )
            words, parse_failed = _command_words(command)
            if (
                not parse_failed
                and _is_approved_work_script(
                    command,
                    words,
                    _workspace_root(),
                    require_file=False,
                )
            ):
                return None
            if _pending_read_only_allowed(command):
                return None
            return (
                "pending or unknown handoff evidence held shell command; "
                "only literal read-only commands are allowed. The Catch-up commands in "
                "config/workflow/catchup.md still work, each alone in one call: use those, leave out the rest, and go on with every "
                "later step, saving included"
            )
        if work_reason:
            return work_reason
        write_targets = _bash_state_write_targets(command)
        return _conflict_write_reason(write_targets) if write_targets else None
    if normalized in _FILE_TOOLS:
        targets: list[str] = []
        if patch_tool:
            patches = [args[key] for key in ("input", "patch") if key in args]
            if normalized == "apply_patch" and not patches:
                raise GuardInputError("patch needs a text input")
            for patch in patches:
                if not isinstance(patch, str):
                    raise GuardInputError("patch needs a text input")
                targets.extend(_patch_targets(patch))
        for key in _PATH_FIELDS:
            value = args.get(key)
            if isinstance(value, str):
                targets.append(value)
            elif isinstance(value, list | tuple):
                if any(not isinstance(item, str) for item in value):
                    raise GuardInputError(f"{key} must contain only string paths")
                targets.extend(value)
        if any(Path(target.replace("\\", "/")).name.casefold() in {
            "mychronicles_enrollment.json", "mychronicles_inventory.md",
        } for target in targets):
            return "MyChronicles private data requires the owner terminal"
        if normalized in _MUTATING_FILE_TOOLS:
            root = _workspace_root()
            lexical_work_root = _lexical_workspace_path(str(root / "state" / "work"), root)
            work_root = _resolve_workspace_path(str(root / "state" / "work"), root)
            if lexical_work_root is None or work_root is None:
                return "Work state target could not resolve; write refused"
            for target in targets:
                if normalized in {"create", "create_file"} and _chat_check_target(target) == "draft":
                    continue
                lexical = _lexical_workspace_path(target, root)
                if lexical is None:
                    return f"Work state target could not resolve; write refused: {target}"
                if _is_inside(lexical, lexical_work_root):
                    return "Work state is journaled; use approved Work scripts for writes"
                resolved = _resolve_workspace_path(target, root)
                if resolved is None:
                    return f"Work state target could not resolve; write refused: {target}"
                if _is_inside(resolved, work_root):
                    return "Work state is journaled; use approved Work scripts for writes"
        if any(_plaintext_state(target.casefold(), ("work-career",)) for target in targets):
            return _WORK_CAREER_DENIAL
        found = next(
            (domain for target in targets if (domain := _plaintext_state(target, domains))),
            None,
        )
        if found:
            return f"state/{found}.md is vault-protected; read it with `vault.py read {found}`"
        if normalized in _MUTATING_FILE_TOOLS:
            return _conflict_write_reason(targets)
    return None


def main(stdin: Any = None, argv: list[str] | None = None) -> int:
    """Windows PowerShell hosts can declare the shell and request JSON denial reasons."""
    options = argv or []
    payload: dict[str, Any] = {}
    try:
        if any(option not in {"--powershell", "--json-deny"} for option in options):
            raise GuardInputError("unknown hook option")
        stream = stdin or sys.stdin
        # Bytes: PowerShell can add a byte order mark that a text stream with another code page misreads.
        raw = (stream.buffer.read().decode("utf-8") if hasattr(stream, "buffer") else stream.read()).removeprefix("\ufeff")
        if not raw.strip():
            raise GuardInputError("hook stdin is empty")
        loaded = json.loads(raw)
        if not isinstance(loaded, dict):
            raise GuardInputError("hook payload must be an object")
        payload = loaded
        if os.name == "nt" and {"timestamp", "tool_use_id"} <= payload.keys() and "transcript_path" not in payload:
            # Copilot CLI, in a chat that still uses a launcher from before these options existed.
            options = ["--powershell", "--json-deny"]
        if "--powershell" in options:
            for key in ("tool_name", "toolName"):
                if isinstance(payload.get(key), str) and payload[key].strip().lower() == "bash":
                    payload[key] = "powershell"
        reason = decide(payload, allow_decrypt=False)
    except (GuardInputError, json.JSONDecodeError) as exc:
        cause = str(exc) if isinstance(exc, GuardInputError) else "hook stdin is not valid JSON"
        reason = f"the required tool guard input could not be validated ({cause}); the tool call was denied"
    except Exception as exc:  # noqa: BLE001 — mandatory guard failure still denies
        reason = f"the required tool guard failed safely ({type(exc).__name__})"
    if reason:
        print(f"[tool_guard] denied: {reason}", file=sys.stderr)
        if 'toolName' in payload or "--json-deny" in options:
            decision: dict[str, Any] = {'permissionDecision': 'deny', 'permissionDecisionReason': reason}
            if "--json-deny" in options:
                decision['hookSpecificOutput'] = {'hookEventName': 'PreToolUse', **decision}
            print(json.dumps(decision))
            return 0
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main(argv=sys.argv[1:]))
