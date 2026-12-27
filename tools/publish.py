"""Export only pinned files; a person must approve before a public commit exists."""
from __future__ import annotations

import argparse
import difflib
import hashlib
import importlib.util
import json
import os
import re
import secrets
import shutil
import stat
import subprocess
import sys
import tempfile
import unicodedata
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))
from lib.light_mode import require_owner_terminal

RECEIPT_CHECKS = {"M7", "M8"}


def unique_json(pairs):
    data = {}
    for key, value in pairs:
        if key in data:
            raise ValueError("duplicate JSON key")
        data[key] = value
    return data

def git(repo, *args, check=True):
    result = subprocess.run(["git", *args], cwd=repo, capture_output=True, text=True, encoding="utf-8")
    if check and result.returncode:
        raise ValueError(f"git {args[0]} failed")
    return result


def scanner(repo):
    path = repo / ".githooks/privacy_scan.py"
    spec = importlib.util.spec_from_file_location("artha_publish_privacy", path)
    module = importlib.util.module_from_spec(spec)
    old = sys.modules.get(spec.name)
    sys.modules[spec.name] = module
    try:
        spec.loader.exec_module(module)
    finally:
        if old is None:
            sys.modules.pop(spec.name, None)
        else:
            sys.modules[spec.name] = old
    return module


def public_checker(repo):
    path = repo / "tools/public_checks.py"
    spec = importlib.util.spec_from_file_location("artha_public_checks", path)
    if spec is None or spec.loader is None:
        raise ValueError("M1: public checks unavailable (fail closed)")
    module = importlib.util.module_from_spec(spec)
    old = sys.modules.get(spec.name)
    sys.modules[spec.name] = module
    try:
        spec.loader.exec_module(module)
    finally:
        if old is None:
            sys.modules.pop(spec.name, None)
        else:
            sys.modules[spec.name] = old
    return module


def manifest(repo):
    entries = {}
    for line in (repo / "public-files.txt").read_text(encoding="utf-8").splitlines():
        if not line.strip() or line.lstrip().startswith("#"):
            continue
        if line != line.strip():
            raise ValueError("approved list requires exact whitespace")
        match = re.fullmatch(r"([^ ]+) ([0-9a-f]{64})(?: (100644|100755))?", line)
        if not match:
            raise ValueError("approved list requires exact path and SHA-256; no wildcards")
        path, sha, mode = match.groups()
        if path in entries or "\\" in path or ":" in path or any(p in ("", ".", "..") for p in path.split("/")) or \
                any(c in path for c in "*?[]") or path == ".daily-repository" or path.startswith(".git/") or \
                path == "public-files.txt" or \
                Path(path).name.casefold() == ".gitignore" or unsafe_text(path) or any(ord(c) < 32 for c in path):
            raise ValueError("invalid or duplicate approved path")
        entries[path] = (sha, mode or "100644")
    return entries


def clean(repo):
    if git(repo, "status", "--porcelain", "--untracked-files=all").stdout.strip():
        raise ValueError("uncommitted changes in repository")


def outside(repo, path):
    path = path.resolve()
    if path == repo.resolve() or path.is_relative_to(repo.resolve()) or repo.resolve().is_relative_to(path):
        raise ValueError("export and approval must be outside repository")
    return path


def plain_emoji(text):
    """Drop the invisible parts of ordinary emoji: one style mark after a symbol, one joiner between symbols."""
    def symbol(i):
        return 0 <= i < len(text) and (
            text[i] == "\u2139" or unicodedata.category(text[i]) in {"So", "Sm", "Sk"})
    return "".join(c for i, c in enumerate(text) if not (
        c == "\ufe0f" and symbol(i - 1) or
        c == "\u200d" and symbol(i + 1) and (symbol(i - 1) or text[i - 1:i] == "\ufe0f" and symbol(i - 2))))


def unsafe_text(text):
    text = text if text.isascii() else plain_emoji(text)
    return bool(re.search(r"\r(?!\n)", text)) or any(unicodedata.category(c) in {"Cc", "Cf", "Cs"} and c not in "\n\r" or
               c in "\u034f\u180b\u180c\u180d\u180f" or "\ufe00" <= c <= "\ufe0f" or
               "\U000e0100" <= c <= "\U000e01ef" for c in text)


def read_files(repo, entries, scan):
    files = {}
    for rel, (expected, _) in entries.items():
        label = "path-" + hashlib.sha256(rel.encode()).hexdigest()[:12]
        if scan.check_forbidden(rel) or Path(rel).name.casefold() == ".gitignore":
            raise ValueError(f"M2 {label}:0 forbidden approved path")
        path = repo / rel
        if not path.is_file() or path.is_symlink() or any(parent.is_symlink() for parent in path.parents if parent != repo):
            raise ValueError(f"M2 {label}:0 missing or linked approved file")
        raw = path.read_bytes()
        if hashlib.sha256(raw).hexdigest() != expected:
            raise ValueError(f"M2 {label}:0 approved SHA-256 mismatch")
        try:
            text = raw.decode("utf-8")
        except UnicodeError:
            raise ValueError(f"M2 {label}:0 not valid UTF-8") from None
        visible = re.sub(r"(?m)^\t+", "", text) if rel == "Makefile" else text
        if unsafe_text(visible) or scan.raw_only(rel, raw) or scan.compressed(raw) or \
                Path(rel).suffix.casefold() in {".svg", ".webp", ".bmp", ".avif", ".heic", ".tif", ".tiff", ".rar", ".zst", ".tgz"}:
            raise ValueError(f"M2 {label}:0 binary, image, archive or hidden/control characters")
        target = ".gitignore" if rel == "public.gitignore" else rel
        if target in files:
            raise ValueError("duplicate public target")
        files[target] = raw
    return files


def head(repo):
    result = git(repo, "rev-parse", "--verify", "HEAD", check=False)
    return result.stdout.strip() if result.returncode == 0 else ""


def digest_for(entries, previous):
    return hashlib.sha256(json.dumps([previous, sorted(entries.items())], separators=(",", ":")).encode()).hexdigest()


def manifest_path(export):
    return export.with_name(export.name + ".manifest.json")


def receipt_path(export):
    selected = os.environ.get("ARTHA_TEST_RECEIPT")
    return Path(selected).expanduser() if selected else export.with_name(export.name + ".receipt.json")


def export_manifest(files, entries, digest):
    return {"digest": digest, "files": {
        rel: {"mode": entries["public.gitignore" if rel == ".gitignore" else rel][1],
               "sha256": hashlib.sha256(raw).hexdigest()} for rel, raw in sorted(files.items())}}


def check_manifest(export, expected):
    path = manifest_path(export)
    if path.is_symlink() or path.exists() and not path.is_file():
        raise ValueError("export manifest must be a regular file")
    if not path.exists():
        return False
    try:
        data = json.loads(path.read_text(encoding="utf-8"), object_pairs_hook=unique_json)
    except (OSError, UnicodeError, ValueError):
        raise ValueError("invalid export manifest") from None
    if not isinstance(data, dict):
        raise ValueError("invalid export manifest")
    nonce = data.pop("nonce", None)
    if data != {**expected, "export": str(export)} or not isinstance(nonce, str) or not re.fullmatch(r"[0-9a-f]{64}", nonce):
        raise ValueError("export manifest mismatch")
    return nonce


def check_receipt(path, digest, nonce):
    if not path.is_file() or path.is_symlink():
        raise ValueError("test receipt missing or invalid")
    try:
        data = json.loads(path.read_text(encoding="utf-8"), object_pairs_hook=unique_json)
    except (OSError, UnicodeError, ValueError):
        raise ValueError("invalid test receipt") from None
    if not isinstance(data, dict) or data.get("digest") != digest or data.get("nonce") != nonce:
        raise ValueError("test receipt digest or preview value mismatch")
    if type(data.get("tests_run")) is not int or data["tests_run"] <= 0:
        raise ValueError("test receipt requires a positive test count")
    checks = data.get("checks")
    if isinstance(checks, list):
        values = {}
        for item in checks:
            if not isinstance(item, dict) or not isinstance(item.get("name"), str) or item["name"] in values:
                raise ValueError("invalid test receipt checks")
            values[item["name"]] = item.get("result")
        checks = values
    if checks != dict.fromkeys(RECEIPT_CHECKS, "passed"):
        raise ValueError("test receipt checks failed, skipped or incomplete")


def use_nonce(export, nonce):
    try:
        with export.with_name(export.name + f".used-{nonce}").open("x", encoding="utf-8"):
            pass
    except FileExistsError:
        raise ValueError("test receipt preview value already used") from None


def previous_files(public):
    previous = head(public)
    if not previous:
        return {}
    result = git(public, "ls-tree", "-rz", "--name-only", previous)
    files = {}
    for path in result.stdout.split("\0"):
        if path:
            raw = subprocess.run(["git", "show", f"{previous}:{path}"], cwd=public, capture_output=True, check=True)
            files[path] = raw.stdout
    return files


def public_state(public, scan):
    if git(public, "status", "--porcelain", "--untracked-files=all", "--ignored").stdout.strip():
        raise ValueError("public clone has uncommitted or extra files")
    tracked = set(git(public, "ls-files", "-z").stdout.split("\0")) - {""}
    allowed = tracked | {parent.as_posix() for rel in tracked for parent in Path(rel).parents if parent != Path(".")}
    for path in public.rglob("*"):
        rel = path.relative_to(public).as_posix()
        if rel == ".git" or rel.startswith(".git/"):
            continue
        if rel not in allowed or path.is_symlink():
            raise ValueError("extra public path")
    count = int(git(public, "rev-list", "--all", "--count").stdout.strip())
    receipt = outside(public, scan.approval_path(public))
    data = json.loads(receipt.read_text(encoding="utf-8")) if receipt.exists() else None
    if not count:
        objects = git(public, "cat-file", "--batch-all-objects", "--batch-check=%(objecttype)").stdout.splitlines()
        if "commit" in objects:
            raise ValueError("first publication requires no commits at all")
        if data is not None:
            raise ValueError("first publication requires no commits or previous receipt")
        return "", data, receipt
    current = head(public)
    if not isinstance(data, dict) or data.get("commit") != current or data.get("repo") != str(public) or \
            not re.fullmatch(r"[0-9a-f]{64}", str(data.get("digest", ""))):
        raise ValueError("public HEAD must equal the last approval receipt")
    return current, data, receipt


def preview(files, previous, blocked=()):
    for rel in sorted(files.keys() | previous.keys()):
        if rel in blocked:
            print("Previous diff entry withheld")
            continue
        old = previous.get(rel, b"").decode("utf-8", errors="replace").splitlines(keepends=True)
        new = files.get(rel, b"").decode("utf-8", errors="replace").splitlines(keepends=True)
        if old != new:
            print("".join(difflib.unified_diff(old, new, fromfile=rel, tofile=rel)), end="")
            if new and not new[-1].endswith("\n"):
                print()


def tree_entries(public, tree):
    output = git(public, "ls-tree", "-rz", "--full-tree", tree).stdout
    return {path: (mode, kind, sha) for entry in output.split("\0") if entry
                for meta, path in [entry.split("\t", 1)] for mode, kind, sha in [meta.split()]}


def commit_files(public, files, entries, parent, name, email):
    gitdir = Path(git(public, "rev-parse", "--absolute-git-dir").stdout.strip())
    with tempfile.TemporaryDirectory(dir=gitdir) as temp:
        env = {**os.environ, "GIT_INDEX_FILE": str(Path(temp) / "index")}
        def index(*args):
                result = subprocess.run(["git", *args], cwd=public, env=env, capture_output=True, text=True)
                if result.returncode:
                    raise ValueError(result.stderr.strip())
                return result.stdout.strip()
        index("read-tree", "--empty")
        expected = {}
        for rel, raw in files.items():
                source = "public.gitignore" if rel == ".gitignore" else rel
                mode = entries[source][1]
                result = subprocess.run(["git", "hash-object", "-w", "--stdin"], cwd=public, input=raw,
                                        capture_output=True, check=True)
                sha = result.stdout.decode().strip()
                index("update-index", "--add", "--cacheinfo", f"{mode},{sha},{rel}")
                expected[rel] = (mode, "blob", sha)
        tree = index("write-tree")
        if tree_entries(public, tree) != expected:
                raise ValueError("approved tree mismatch")
        stamp = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        env.update(GIT_AUTHOR_NAME=name, GIT_AUTHOR_EMAIL=email, GIT_COMMITTER_NAME=name,
                       GIT_COMMITTER_EMAIL=email, GIT_AUTHOR_DATE=stamp, GIT_COMMITTER_DATE=stamp)
        args = ["git", "commit-tree", tree]
        if parent:
                args += ["-p", parent]
        result = subprocess.run([*args, "-m", "Publish approved files"], cwd=public, env=env,
                                    capture_output=True, text=True)
        if result.returncode:
                raise ValueError(result.stderr.strip())
        commit = result.stdout.strip()
        if tree_entries(public, commit) != expected:
                raise ValueError("committed tree mismatch")
        if git(public, "rev-list", "--parents", "-n", "1", commit).stdout.split()[1:] != ([parent] if parent else []):
                raise ValueError("commit parent mismatch")
        git(public, "read-tree", "-u", "--reset", commit)
        git(public, "update-ref", "refs/heads/main", commit, parent or "0" * 40)
        return commit


def verify_export(export, expected):
    files = expected["files"]
    dirs = {p.as_posix() for rel in files for p in Path(rel).parents if p != Path(".")}
    if export.is_symlink() or not export.is_dir():
        raise ValueError("existing export folder required")
    seen = set()
    for path in export.rglob("*"):
        rel = path.relative_to(export).as_posix()
        mode = path.lstat().st_mode
        if stat.S_ISDIR(mode) and rel in dirs:
            pass
        elif stat.S_ISREG(mode) and rel in files:
            git_mode = "100755" if mode & stat.S_IXUSR else "100644"
            # Windows has no POSIX execute bit. Its Git mode is bound by the approved manifest and verified in the committed tree.
            wrong_mode = os.name != "nt" and git_mode != files[rel]["mode"]
            if wrong_mode or hashlib.sha256(path.read_bytes()).hexdigest() != files[rel]["sha256"]:
                raise ValueError("export does not match exact preview (hash or mode)")
        else:
            raise ValueError("export does not match exact preview (entry or type)")
        seen.add(rel)
    if seen != dirs | files.keys():
        raise ValueError("export does not match exact preview (missing entry)")


def export_files(export, files, entries):
    if export.is_symlink() or export.exists() and (not export.is_dir() or any(export.iterdir())):
        raise ValueError("export must be an empty folder")
    export.mkdir(parents=True, exist_ok=True)
    for rel, raw in files.items():
        path = export / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(raw)
        source = "public.gitignore" if rel == ".gitignore" else rel
        path.chmod(0o755 if entries[source][1] == "100755" else 0o644)


def owner_confirmation(digest):
    if not require_owner_terminal("publish.py approval") or not sys.stdout.isatty():
        raise ValueError("approval requires an owner terminal (stdin and stdout)")
    if input("Type the preview digest to approve: ").strip() != digest:
        raise ValueError("typed digest mismatch")


def install_hook(public, scan):
    hooks = Path(git(public, "rev-parse", "--absolute-git-dir").stdout.strip()) / "artha-hooks"
    hooks.mkdir(exist_ok=True)
    for name in ("pre-push", "privacy_scan.py"):
        shutil.copy2(Path(scan.__file__).parent / name, hooks / name)
        if name == "pre-push":
            (hooks / name).chmod(0o755)
    git(public, "config", "core.hooksPath", str(hooks))


def publish(repo=ROOT, public=None, export=None, approve=None, test_receipt=None):
    repo = Path(repo).resolve()
    if public is None or export is None:
        raise ValueError("public clone and empty export folder are required")
    if Path(export).is_symlink():
        raise ValueError("export must not be a symbolic link")
    public, export = Path(public).resolve(), outside(repo, Path(export))
    if public == repo or public.is_relative_to(repo) or repo.is_relative_to(public):
        raise ValueError("public clone must be outside daily repository")
    if export == public or export.is_relative_to(public) or public.is_relative_to(export):
        raise ValueError("export and public clone must be separate")
    if not public.is_dir() or (public / ".daily-repository").exists():
        raise ValueError("public clone is missing or is the daily repository")
    if git(public, "rev-parse", "--show-toplevel", check=False).returncode:
        raise ValueError("public clone must be a Git repository")
    if git(public, "symbolic-ref", "--short", "HEAD", check=False).stdout.strip() != "main":
        raise ValueError("public clone must be on main")
    clean(repo)
    scan = scanner(repo)
    try:
        deny = scan.require_denylist(repo)
        private = scan.require_denylist(repo, repo / "config/private_names.local.txt")
    except scan.ScannerError:
        raise ValueError("M3: required private list missing, unreadable or malformed") from None
    checks = public_checker(repo)
    cast = checks.data_file(repo / "tests/fixtures/cast.yaml")
    literals = checks.literal_values(checks.optional_text(repo / "tests/fixtures/literal_allow.yaml"))
    parent, _, receipt = public_state(public, scan)
    entries = manifest(repo)
    files = read_files(repo, entries, scan)
    findings = checks.scan_files(files, entries, words=deny, private=private, cast=cast, literals=literals,
                                 scanner=scan)
    for rel, raw in files.items():
        findings.extend(checks.Finding("M4", checks.opaque_path(rel), f.line, "privacy scan finding")
                        for f in scan.scan_item(rel, raw))
    if not findings:
        if not scan.gitleaks_binary():
            findings.append(checks.Finding("M4", "(scanner)", 0, "gitleaks unavailable"))
        else:
            names = "\n".join(files).encode()
            findings.extend(checks.Finding("M4", "(paths)", f.line, "gitleaks finding")
                            for f in scan.run_gitleaks(repo, content=names, path="paths"))
            for rel, raw in files.items():
                findings.extend(checks.Finding("M4", checks.opaque_path(rel), f.line, "gitleaks finding")
                                for f in scan.run_gitleaks(repo, content=raw, path=rel))
    print(checks.summary(findings))
    if findings:
        reason = ", ".join(sorted({f.rule for f in findings}))
        if "M4" in reason:
            reason += " (secret scan or gitleaks)"
        raise ValueError(f"publication checks blocked: {reason}")
    digest = digest_for(entries, parent)
    if approve is not None and approve != digest:
        raise ValueError("approval digest mismatch")
    expected_manifest = export_manifest(files, entries, digest)
    nonce = check_manifest(export, expected_manifest)
    previous = previous_files(public)
    if approve is None:
        blocked = {rel for rel, raw in previous.items() if raw != files.get(rel) and (
            scan.scan_item(rel, raw, denylist=deny) or
            checks.scan_files({rel: raw}, [rel], words=deny, private=private, cast=cast, literals=literals,
                              rules=("M3", "M4", "M5", "M6"), scanner=scan))}
        if nonce:
            verify_export(export, expected_manifest)
            if export.with_name(export.name + f".used-{nonce}").exists():
                raise ValueError("test receipt preview value already used; choose a new export")
        else:
            export_files(export, files, entries)
            with manifest_path(export).open("x", encoding="utf-8") as handle:
                json.dump({**expected_manifest, "export": str(export), "nonce": secrets.token_hex(32)}, handle, indent=2)
        preview(files, previous, blocked)
        print(f"Preview digest: {digest}")
        return digest
    if not nonce:
        raise ValueError("export manifest missing")
    verify_export(export, expected_manifest)
    check_receipt(Path(test_receipt) if test_receipt is not None else receipt_path(export), digest, nonce)
    owner_confirmation(digest)
    name, email = scan.identity(repo)
    if not name or not re.fullmatch(r"[^@\s]+@users\.noreply\.github\.com", email, re.I):
        raise ValueError("configured name and GitHub noreply address required")
    verify_export(export, expected_manifest)
    use_nonce(export, nonce)
    origin = git(public, "remote", "get-url", "--push", "origin").stdout.strip()
    git(public, "config", "privacy.approval", str(receipt))
    git(public, "config", "privacy.denylist", str(scan.denylist_path_for(repo)))
    install_hook(public, scan)
    if previous == files and parent:
        raise ValueError("no public changes to commit")
    commit = commit_files(public, files, entries, parent, name, email)
    tree = tree_entries(public, commit)
    if set(tree) != set(expected_manifest["files"]):
        raise ValueError("committed tree manifest mismatch")
    for rel, data in expected_manifest["files"].items():
        raw = subprocess.run(["git", "show", f"{commit}:{rel}"], cwd=public, capture_output=True, check=True).stdout
        if tree[rel][0:2] != (data["mode"], "blob") or hashlib.sha256(raw).hexdigest() != data["sha256"]:
            raise ValueError("committed tree manifest mismatch")
    receipt.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    receipt.write_text(json.dumps({"digest": digest, "commit": commit, "branch": "main", "repo": str(public),
                                   "origin": origin}) + "\n",
                       encoding="utf-8")
    print(f'Owner push command: git -C "{public}" push origin main')
    return digest


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--repo", type=Path, default=ROOT)
    parser.add_argument("--public", type=Path, required=True)
    parser.add_argument("--export", type=Path, required=True)
    parser.add_argument("--approve", metavar="DIGEST")
    parser.add_argument("--test-receipt", "--receipt", type=Path)
    args = parser.parse_args(argv)
    try:
        publish(args.repo, args.public, args.export, args.approve, args.test_receipt)
    except OSError:
        print("publication I/O failed (fail closed)", file=sys.stderr)
        return 1
    except ValueError as exc:
        print(str(exc), file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
