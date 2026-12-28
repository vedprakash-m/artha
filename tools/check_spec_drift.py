#!/usr/bin/env python3
"""Check the private canonical specs against source in this checkout."""
from __future__ import annotations

import argparse
import ast
import builtins
import re
import sys
from pathlib import Path

SPECS = ("artha-prd.md", "artha-tech-spec.md", "artha-ux-spec.md")
SOURCE_DIRS = ("scripts", "tools", "tests", "config", "docs", "prompts", "templates", ".github", ".githooks")
PATH = re.compile(r"(?<![\w/])(?:[\w.-]+/)*[\w.-]+\.(?:py|ps1|sh|ya?ml|json|toml|sql|md)\b")
OPTION = re.compile(r"(?<![\w-])--[a-z][a-z0-9-]*\b")
CALL = re.compile(r"(?<![\w.])((?:\w+\.)*)([a-z_]\w*)\(")
CLASS = re.compile(r"[A-Z][a-z]+(?:[A-Z][A-Za-z0-9]+)+")
INLINE = re.compile(r"(?<!`)`([^`\n]+)`(?!`)")
HISTORY = re.compile(r"\b(?:revision history|history|decision record|consolidation record|architectural changes|removed|problem & root cause)\b", re.I)
INACTIVE = re.compile(r"\bstatus:\s*(?:retired|not built|histor(?:y|ical))\b|\bkept as history\b", re.I)
OLD_LINE = re.compile(r"\b(?:retired|removed|no longer|superseded|deleted|formerly|not built|kept as history|predecessor)\b", re.I)
NEGATED = re.compile(r"\b(?:there (?:is|are) no|does not (?:use|include|ship))\s*$", re.I)
PRIVATE_ADDON = re.compile(r"(?:[\w.-]+/)*(?:addon_[a-z0-9_]+|mychronicles(?:_[a-z0-9_]+)?)\.py")


def source_index(root: Path):
    paths, basenames, names, options = set(), set(), set(dir(builtins)), set()
    runtime_config = set()
    for ignore in (root / "public.gitignore", root / ".gitignore"):
        if ignore.is_file():
            runtime_config.update(line.strip() for line in ignore.read_text(encoding="utf-8").splitlines()
                                  if line.startswith("config/") and not any(c in line for c in "*?[]"))
    code_literals = set()
    for directory in (root, *(root / name for name in SOURCE_DIRS)):
        files = directory.iterdir() if directory == root else directory.rglob("*") if directory.is_dir() else ()
        for path in files:
            if not path.is_file() or path.is_symlink():
                continue
            relative = path.relative_to(root).as_posix()
            paths.add(relative)
            basenames.add(path.name)
            if path.suffix not in {".py", ".sh", ".ps1", ".yaml", ".yml"} and path.name != "Makefile":
                continue
            is_test = relative.startswith("tests/")
            text = path.read_text(encoding="utf-8", errors="replace")
            if path.suffix == ".py":
                try:
                    tree = ast.parse(text, filename=relative)
                except SyntaxError:
                    continue
                for node in ast.walk(tree):
                    if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                        names.add(node.name)
                    elif is_test:
                        continue
                    elif isinstance(node, ast.Attribute):
                        names.add(node.attr)
                    elif isinstance(node, ast.alias):
                        names.add(node.asname or node.name.rsplit(".", 1)[-1])
                    elif isinstance(node, ast.Constant) and isinstance(node.value, str) and OPTION.fullmatch(node.value):
                        options.add(node.value)
                    elif isinstance(node, ast.Constant) and isinstance(node.value, str) and PATH.fullmatch(node.value):
                        code_literals.add(node.value)
                    elif isinstance(node, ast.For) and isinstance(node.target, ast.Name):
                        options.update(loop_options(node))
            elif not is_test:
                options.update(OPTION.findall(text))
    generated = {path for path in runtime_config if path in code_literals or Path(path).name in code_literals}
    return paths | generated, basenames, names, options


def loop_options(loop):
    if not isinstance(loop.iter, (ast.Tuple, ast.List)):
        return
    for expression in ast.walk(loop):
        if not isinstance(expression, ast.JoinedStr) or not all(
            isinstance(part, ast.Constant) and isinstance(part.value, str)
            or isinstance(part, ast.FormattedValue) and isinstance(part.value, ast.Name)
            and part.value.id == loop.target.id
            for part in expression.values
        ):
            continue
        for value in loop.iter.elts:
            if isinstance(value, ast.Constant) and isinstance(value.value, str):
                flag = "".join(part.value if isinstance(part, ast.Constant) else value.value
                               for part in expression.values)
                if OPTION.fullmatch(flag):
                    yield flag


def missing_path(name, paths, basenames):
    if PRIVATE_ADDON.fullmatch(name):
        return False
    if "/" not in name:
        return name.endswith(".py") and name not in basenames
    if name.startswith(("lib/", "connectors/", "skills/")):
        name = "scripts/" + name
    if name.split("/", 1)[0] not in SOURCE_DIRS:
        return False
    if name in paths:
        return False
    if name.startswith("config/"):
        path = Path(name)
        if ".local." in name or name.startswith("config/prompt-overlays/"):
            return False
        if path.with_suffix(".example" + path.suffix).as_posix() in paths:
            return False
        if path.with_name(path.stem + ".starter" + path.suffix).as_posix() in paths:
            return False
    return True


def mentions(lines):
    headings = []
    fence = False
    duplicate_history = False
    for index, line in enumerate(lines):
        marker = re.match(r"^\s*(`{3,}|~{3,})(.*)$", line)
        if marker:
            run, info = marker.groups()
            if not fence:
                fence = run
            elif run.startswith(fence) and not info.strip():
                fence = False
            continue
        heading = re.match(r"^(#{1,6})\s+(.+)", line)
        opening = [s.strip() for s in lines[index + 1:index + 5] if s.strip()] if heading else []
        inactive = bool(opening and INACTIVE.search(opening[0]))
        if heading and (not fence or inactive):
            duplicate_history = False
            if inactive:
                fence = False
            level, title = len(heading[1]), heading[2]
            while headings and headings[-1][0] >= level:
                headings.pop()
            headings.append((level, inactive or bool(HISTORY.search(title))))
        if line.startswith("> **Duplicate historical text.**"):
            duplicate_history = True
        if (duplicate_history or any(inactive for _, inactive in headings)
                or re.match(r"\|\s*v?\d+\.\d+", line) or OLD_LINE.search(line)):
            continue
        for match in INLINE.finditer(line):
            if not NEGATED.search(line[:match.start()]):
                yield index + 1, match[1]


def check(root: Path, spec_dir: Path):
    specs = [spec_dir / name for name in SPECS if (spec_dir / name).is_file()]
    if not specs:
        print("Canonical specs not present; skipped.")
        return 0
    paths, basenames, names, options = source_index(root)
    findings = set()
    for spec in specs:
        spec_lines = spec.read_text(encoding="utf-8-sig").splitlines()
        for line, token in mentions(spec_lines):
            if re.search(r"(?i)\bplaceholder", line_text := spec_lines[line - 1]):
                continue
            missing = {
                path for path in PATH.findall(token)
                if not any(c in token for c in "*<>~") and missing_path(path, paths, basenames)
            }
            if not re.match(r"^(?:git|gh|pip|npm|pytest|docker|tar|age|launchctl|schtasks|Get-[\w-]+)\b", token):
                missing.update(set(OPTION.findall(token)) - options)
            for qualifier, function in CALL.findall(token):
                if (function not in names and "\\" not in token
                        and not re.search(r"\bPRAGMA\s", line_text)
                        and (not qualifier or qualifier.split(".")[0] not in sys.stdlib_module_names
                             and qualifier.split(".")[0] in names)):
                    missing.add(function + "()")
            if CLASS.fullmatch(token) and token not in names and not re.search(r"\bhooks?\b", line_text, re.I):
                missing.add(token)
            findings.update((spec.name, line, name) for name in missing)
    display_dir = Path("specs") if spec_dir.resolve() == root / "specs" else spec_dir
    for file, line, name in sorted(findings):
        print(f"{(display_dir / file).as_posix()}:{line}: {name}")
    if not findings:
        print("No canonical spec drift found.")
    return int(bool(findings))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--spec-dir", type=Path,
                        help="read specs from this directory instead of checkout specs/")
    args = parser.parse_args()
    root = Path(__file__).resolve().parents[1]
    return check(root, args.spec_dir if args.spec_dir is not None else root / "specs")


if __name__ == "__main__":
    raise SystemExit(main())
