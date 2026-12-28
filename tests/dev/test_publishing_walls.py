"""Synthetic publication and Git wall checks; never use live data."""
from __future__ import annotations

import importlib.util
import hashlib
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
NAME = "Synthetic Publisher"
EMAIL = "12345+synthetic@users.noreply.github.com"
WORDS = ("Mira Quill", "Fable Systems", "Cobalt Bank", "47 Lantern Road", "555-" + "014-" + "4321")


def module(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    obj = importlib.util.module_from_spec(spec)
    old = sys.modules.get(name)
    sys.modules[name] = obj
    try:
        spec.loader.exec_module(obj)
    finally:
        if old is None:
            sys.modules.pop(name, None)
        else:
            sys.modules[name] = old
    return obj


def git(root, *args, check=True, env=None):
    proc = subprocess.run(["git", *args], cwd=root, env=env or os.environ, capture_output=True, text=True)
    if check:
        assert proc.returncode == 0, proc.stdout + proc.stderr
    return proc


@pytest.fixture
def wall(tmp_path, monkeypatch):
    root = tmp_path / "private"
    root.mkdir()
    env = {**os.environ, "GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_SYSTEM": os.devnull,
           "GIT_AUTHOR_NAME": NAME, "GIT_AUTHOR_EMAIL": EMAIL,
           "GIT_COMMITTER_NAME": NAME, "GIT_COMMITTER_EMAIL": EMAIL}
    for key in ("GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE"):
        env.pop(key, None)
    monkeypatch.setattr(os, "environ", env)
    git(root, "init", "-q", "-b", "main")
    git(root, "config", "user.name", NAME)
    git(root, "config", "user.email", EMAIL)
    git(root, "config", "privacy.name", NAME)
    git(root, "config", "privacy.email", EMAIL)
    words = tmp_path / "words.txt"
    words.write_text("\n".join(WORDS) + "\n")
    git(root, "config", "privacy.denylist", str(words))
    (root / ".githooks").mkdir()
    for name in ("privacy_scan.py", "pre-commit", "pre-push", "commit-msg"):
        shutil.copy2(ROOT / ".githooks" / name, root / ".githooks" / name)
        (root / ".githooks" / name).chmod(0o755)
    (root / "scripts").mkdir(exist_ok=True)
    shutil.copy2(ROOT / "scripts/pii_guard.py", root / "scripts/pii_guard.py")
    shutil.copy2(ROOT / ".gitleaks.toml", root / ".gitleaks.toml")
    shutil.copy2(ROOT / ".gitignore", root / ".gitignore")
    (root / "tools").mkdir(exist_ok=True)
    shutil.copy2(ROOT / "tools/public_checks.py", root / "tools/public_checks.py")
    (root / "config").mkdir(exist_ok=True)
    (root / "config/private_names.local.txt").write_text("Synthetic Private Name\n")
    (root / "docs").mkdir(exist_ok=True)
    (root / "scripts").mkdir(exist_ok=True)
    (root / ".daily-repository").write_text("daily\n")
    (root / "safe.txt").write_text("safe\n")
    git(root, "add", "-f", ".gitignore", ".gitleaks.toml", ".githooks", "scripts", "tools",
        "safe.txt", ".daily-repository")
    git(root, "-c", "core.hooksPath=/dev/null", "commit", "-qm", "base")
    git(root, "config", "core.hooksPath", ".githooks")
    stub = tmp_path / "gitleaks"
    stub.write_text(f"#!{sys.executable}\nprint('[]')\n")
    stub.chmod(0o755)
    if os.name == "nt":
        stub = stub.with_suffix(".cmd")
        stub.write_text(f'@"{sys.executable}" -c "print([])" %*\n')
    env["ARTHA_GITLEAKS"] = str(stub)
    env["ARTHA_PUBLIC_APPROVAL"] = str(tmp_path / "approval.json")
    return root, words, env


def scanner():
    return module("publication_wall_scanner", ROOT / ".githooks/privacy_scan.py")


@pytest.mark.parametrize("word", WORDS)
def test_private_words_block_staged_content_and_commit_message(wall, word):
    root, _, _ = wall
    (root / "safe.txt").write_text(word + "\n")
    git(root, "add", "safe.txt")
    assert git(root, "commit", "-qm", "clean", check=False).returncode != 0
    git(root, "reset", "--hard", "HEAD")
    (root / "safe.txt").write_text("safe again\n")
    git(root, "add", "safe.txt")
    result = git(root, "commit", "-qm", word, check=False)
    assert result.returncode != 0
    assert word not in result.stdout + result.stderr


def test_word_list_missing_empty_unreadable_and_env_override(wall, monkeypatch):
    root, words, _ = wall
    (root / "safe.txt").write_text("safe again\n")
    git(root, "add", "safe.txt")
    words.write_text("# empty\n")
    assert git(root, "commit", "-qm", "clean", check=False).returncode != 0
    words.unlink()
    assert git(root, "commit", "-qm", "clean", check=False).returncode != 0
    words.mkdir()
    assert git(root, "commit", "-qm", "clean", check=False).returncode != 0
    words.rmdir()
    words.write_text("Different Canary\n")
    assert git(root, "commit", "-qm", "clean", check=False).returncode == 0
    monkeypatch.setenv("ARTHA_PRIVACY_DENYLIST", str(root / "absent"))
    assert scanner().denylist_path_for(root) == root / "absent"


def test_commit_identity_and_copilot_trailer(wall):
    root, _, env = wall
    (root / "safe.txt").write_text("safe again\n")
    git(root, "add", "safe.txt")
    wrong = {**env, "GIT_AUTHOR_NAME": "Different Person"}
    assert git(root, "commit", "-qm", "clean", check=False, env=wrong).returncode != 0
    trailer = "Co-authored-by: Copilot App <223556219+Copilot@users.noreply.github.com>"
    assert git(root, "commit", "-qm", "clean\n\n" + trailer, check=False).returncode == 0


@pytest.mark.parametrize("path", [
    "state/forced.txt", "STATE/upper.txt", "deep/state/nested.txt", "backups/db.sqlite",
    "summaries/a.md", "briefings/a.md", "tmp/a.txt", ".archive/a.txt", "inbox/a.txt",
    "docs/keys/a.txt", "docs/tokens/a.txt", "docs/credentials/a.txt", "docs/a.age",
    "docs/.env", "docs/a.db-wal", "docs/a (conflicted copy 2026-01-01).txt",
    "docs/a - Windows conflict copy.txt", "docs/é name.txt" + ".age",
])
def test_forced_paths_and_types_always_blocked(wall, path):
    root, _, _ = wall
    (root / path).parent.mkdir(parents=True, exist_ok=True)
    (root / path).write_text("safe\n")
    git(root, "add", "-f", path)
    result = git(root, "commit", "-qm", "clean", check=False)
    assert result.returncode != 0, result.stdout + result.stderr
    assert "BLOCKED" in result.stdout + result.stderr


def test_renamed_state_case_change_blocked(wall):
    root, _, _ = wall
    (root / "safe.txt").rename(root / "Safe.txt")
    git(root, "add", "-A")
    (root / "Safe.txt").rename(root / "STATE")
    git(root, "add", "-f", "-A")
    assert git(root, "commit", "-qm", "clean", check=False).returncode != 0


def test_state_rename_to_safe_path_is_blocked(wall):
    root, _, _ = wall
    (root / "state").mkdir()
    (root / "state/old.txt").write_text("old\n")
    git(root, "add", "-f", "state/old.txt")
    git(root, "-c", "core.hooksPath=/dev/null", "commit", "-qm", "old")
    (root / "docs").mkdir(exist_ok=True)
    (root / "state/old.txt").rename(root / "docs/safe.txt")
    git(root, "add", "-A")
    assert git(root, "commit", "-qm", "clean", check=False).returncode != 0


def test_symlinks_escaping_and_submodules_blocked_but_internal_link_passes(wall):
    root, _, _ = wall
    try:
        (root / "inside").symlink_to("safe.txt")
        (root / "outside").symlink_to("../outside.txt")
    except OSError:
        pytest.skip("symlinks unavailable")
    git(root, "add", "-f", "inside")
    assert git(root, "commit", "-qm", "clean", check=False).returncode == 0
    git(root, "add", "-f", "outside")
    assert git(root, "commit", "-qm", "clean", check=False).returncode != 0
    git(root, "reset", "--hard", "HEAD")
    git(root, "update-index", "--add", "--cacheinfo", f"160000,{git(root, 'rev-parse', 'HEAD').stdout.strip()},module")
    assert git(root, "commit", "-qm", "clean", check=False).returncode != 0


def test_ignore_default_and_final_no_exceptions(wall):
    root, _, _ = wall
    if "\n/*\n" not in (ROOT / ".gitignore").read_text():
        pytest.skip("only for a development checkout that denies unknown files by default")
    for path in ("private/example.txt", "unknown/file.py", "docs/state/a.txt", "scripts/STATE/a.py",
                 "docs/É name - conflicted copy.txt", "docs/É name (Windows conflict copy).txt",
                 "docs/a - Windows conflict copy.txt", "docs/a.db-WAL", "docs/keys/a.txt",
                 "docs/.env.local", "docs/__pycache__/a.py", "docs/.venv/a", "state/templates/a.md",
                 "templates/nested/state/a.md", "templates/a/b/state/a.md", "templates/state/nested/a.md"):
        assert git(root, "check-ignore", "--no-index", "-q", path, check=False).returncode == 0, path
    for path in ("README.md", ".gitignore", "scripts/a.py", "docs/a.md", "templates/state/a.md",
                 "templates/learned_procedures/a.md"):
        assert git(root, "check-ignore", "--no-index", "-q", path, check=False).returncode == 1, path


def publisher():
    return module("publication_tool", ROOT / "tools/publish.py")


def receipt(export, digest):
    path = export.with_name(export.name + ".receipt.json")
    manifest = json.loads(export.with_name(export.name + ".manifest.json").read_text())
    path.write_text(json.dumps({"digest": digest, "nonce": manifest["nonce"], "tests_run": 2,
                                "checks": {"M7": "passed", "M8": "passed"}}))


@pytest.fixture
def publication(wall):
    root, words, env = wall
    public = root.parent / "public"
    public.mkdir()
    git(public, "init", "-q", "-b", "main")
    git(public, "config", "user.name", NAME)
    git(public, "config", "user.email", EMAIL)
    remote = root.parent / "public.git"
    git(root.parent, "init", "-q", "--bare", str(remote))
    git(public, "remote", "add", "origin", str(remote))
    (root / "docs").mkdir(exist_ok=True)
    (root / "docs/a.md").write_text("original\n", encoding="utf-8", newline="\n")
    (root / "public-files.txt").write_text("docs/a.md " + hashlib.sha256(b"original\n").hexdigest() + "\n")
    git(root, "add", "docs/a.md", "public-files.txt")
    git(root, "-c", "core.hooksPath=/dev/null", "commit", "-qm", "approved")
    return root, public, words, env


def test_publisher_refuses_unlisted_missing_forbidden_and_dirty(publication):
    root, public, _, _ = publication
    tool = publisher()
    sha = hashlib.sha256(b"original\n").hexdigest()
    for entry in ("docs/not-listed.md " + sha, "state/a.md " + sha, "docs/*.md " + sha):
        (root / "public-files.txt").write_text(entry + "\n")
        with pytest.raises(ValueError, match="forbidden|missing|wildcards|uncommitted"):
            tool.publish(root, public, root.parent / "export")
    (root / "public-files.txt").write_text("docs/a.md " + sha + "\n")
    (root / "docs/a.md").write_text("dirty\n", encoding="utf-8", newline="\n")
    with pytest.raises(ValueError, match="uncommitted"):
        tool.publish(root, public, root.parent / "export")


def test_publisher_preview_digest_mismatch_and_single_commit(publication, capsys, monkeypatch):
    root, public, _, _ = publication
    tool = publisher()
    export = root.parent / "export"
    digest = tool.publish(root, public, export)
    assert len(digest) == 64
    assert "original" in capsys.readouterr().out
    assert (export / "docs/a.md").read_text() == "original\n"
    assert git(public, "rev-list", "--all", "--count").stdout.strip() == "0"
    (root / "docs/a.md").write_text("changed\n", encoding="utf-8", newline="\n")
    (root / "public-files.txt").write_text("docs/a.md " + hashlib.sha256(b"changed\n").hexdigest() + "\n")
    git(root, "add", "docs/a.md", "public-files.txt")
    git(root, "-c", "core.hooksPath=/dev/null", "commit", "-qm", "change")
    with pytest.raises(ValueError, match="digest"):
        tool.publish(root, public, export, approve=digest)
    capsys.readouterr()
    export = root.parent / "export2"
    digest = tool.publish(root, public, export)
    output = capsys.readouterr().out
    assert "+changed" in output
    monkeypatch.setattr(tool, "owner_confirmation", lambda value: None)
    receipt(export, digest)
    assert tool.publish(root, public, export, approve=digest) == digest
    assert git(public, "rev-list", "--all", "--count").stdout.strip() == "1"
    assert git(public, "log", "-1", "--format=%an <%ae>").stdout.strip() == f"{NAME} <{EMAIL}>"
    assert git(public, "remote").stdout.strip() == "origin"


def test_failed_preview_does_not_print_diff_or_leave_export(publication, capsys):
    root, public, _, _ = publication
    tool = publisher()
    export = root.parent / "export"
    name = "Synthetic-Private-Name.md"
    raw = b"never preview this paragraph\n"
    (root / "docs" / name).write_bytes(raw)
    (root / "public-files.txt").write_text(f"docs/{name} {hashlib.sha256(raw).hexdigest()}\n")
    git(root, "add", f"docs/{name}", "public-files.txt")
    git(root, "-c", "core.hooksPath=/dev/null", "commit", "-qm", "synthetic change")
    with pytest.raises(ValueError, match="publication checks blocked"):
        tool.publish(root, public, export)
    out = capsys.readouterr().out
    assert "M3: " in out and "---" not in out and name not in out and raw.decode().strip() not in out
    assert not export.exists() and not tool.manifest_path(export).exists()


@pytest.mark.parametrize("url", ["https://example.invalid/repo", "ssh://host/repo", "git://host/repo",
                                  "git@example.invalid:repo", "file://server/share/repo"])
def test_daily_refuses_every_network_push_even_with_renamed_remote_added_later(wall, url):
    root, _, _ = wall
    git(root, "remote", "add", "renamed", url)
    result = subprocess.run([sys.executable, str(root / ".githooks/pre-push"), "renamed", url],
                            cwd=root, input=f"refs/heads/main {git(root, 'rev-parse', 'HEAD').stdout.strip()} refs/heads/main {'0'*40}\n",
                            capture_output=True, text=True)
    assert result.returncode != 0
    assert "daily repository push refused" in result.stdout + result.stderr


@pytest.mark.parametrize("args", [[], ["origin"], ["origin", "https://example.invalid/repo"],
                                  ["backup", "/local/path"], ["--all"], ["--tags"], ["--mirror"],
                                  ["--force"], ["--delete"]])
def test_daily_refuses_all_push_forms_before_stdin_or_wordlist(wall, args):
    root, words, _ = wall
    words.unlink()
    result = subprocess.run([sys.executable, str(root / ".githooks/pre-push"), *args],
                            cwd=root, input="malformed\n", capture_output=True, text=True)
    assert result.returncode != 0
    assert "daily repository push refused" in result.stderr
    assert "denylist" not in result.stderr and "malformed" not in result.stderr


def test_daily_refuses_local_push_and_public_hook_accepts_only_exact_commit(publication, monkeypatch):
    root, public, _, _ = publication
    tool = publisher()
    local = root.parent / "backup.git"
    git(root.parent, "init", "-q", "--bare", str(local))
    git(root, "remote", "add", "backup", str(local))
    assert git(root, "push", "backup", "main", check=False).returncode != 0
    digest = tool.publish(root, public, root.parent / "export")
    monkeypatch.setattr(tool, "owner_confirmation", lambda value: None)
    receipt(root.parent / "export", digest)
    tool.publish(root, public, root.parent / "export", approve=digest)
    forced = git(public, "push", "--force", "origin", "main", check=False)
    assert forced.returncode != 0 and "force pushes are forbidden" in forced.stdout + forced.stderr
    assert git(root.parent / "public.git", "rev-list", "--all", "--count").stdout.strip() == "0"
    assert git(public, "push", "origin", "main", check=False).returncode == 0
    assert git(public, "push", "origin", "main:extra", check=False).returncode != 0
    assert git(public, "tag", "bad").returncode == 0
    assert git(public, "push", "origin", "bad", check=False).returncode != 0
    (public / "docs/a.md").write_text("amended\n")
    git(public, "add", "docs/a.md")
    git(public, "commit", "--amend", "-qm", "amended")
    assert git(public, "push", "--force", "origin", "main", check=False).returncode != 0


def test_public_hook_rejects_merge_even_with_matching_receipt(publication, monkeypatch):
    import json
    root, public, _, _ = publication
    tool = publisher()
    digest = tool.publish(root, public, root.parent / "export")
    monkeypatch.setattr(tool, "owner_confirmation", lambda value: None)
    receipt(root.parent / "export", digest)
    tool.publish(root, public, root.parent / "export", approve=digest)
    parent = git(public, "rev-parse", "HEAD").stdout.strip()
    tree = git(public, "rev-parse", "HEAD^{tree}").stdout.strip()
    other = git(public, "commit-tree", tree, "-m", "other").stdout.strip()
    merge = git(public, "commit-tree", tree, "-p", parent, "-p", other, "-m", "merge").stdout.strip()
    approval = root.parent / "approval.json"
    data = json.loads(approval.read_text())
    data["commit"] = merge
    approval.write_text(json.dumps(data))
    findings = scanner().public_push(public, [f"refs/heads/main {merge} refs/heads/main {'0'*40}"])
    assert any("merge" in f.reason for f in findings)


def test_publisher_requires_owner_terminal_and_typed_digest(publication, monkeypatch):
    root, public, _, _ = publication
    tool = publisher()
    digest = tool.publish(root, public, root.parent / "export")
    receipt(root.parent / "export", digest)
    with pytest.raises(ValueError, match="owner terminal"):
        tool.publish(root, public, root.parent / "export", approve=digest)
    assert git(public, "rev-list", "--all", "--count").stdout.strip() == "0"
    monkeypatch.setattr(tool, "require_owner_terminal", lambda command: True)
    monkeypatch.setattr(tool.sys.stdout, "isatty", lambda: True)
    monkeypatch.setattr("builtins.input", lambda prompt: "wrong")
    with pytest.raises(ValueError, match="typed digest"):
        tool.publish(root, public, root.parent / "export", approve=digest)


def test_pins_block_content_change_until_reapproved(publication):
    root, public, _, _ = publication
    (root / "docs/a.md").write_text("changed\n", encoding="utf-8", newline="\n")
    git(root, "add", "docs/a.md")
    git(root, "-c", "core.hooksPath=/dev/null", "commit", "-qm", "changed without pin")
    with pytest.raises(ValueError, match="SHA-256"):
        publisher().publish(root, public, root.parent / "export")


def test_public_first_publication_requires_zero_commits_and_later_exact_head(publication, monkeypatch):
    root, public, _, _ = publication
    tool = publisher()
    (public / "initial").write_text("initial\n")
    git(public, "add", "initial")
    git(public, "commit", "-qm", "initial")
    with pytest.raises(ValueError, match="last approval"):
        tool.publish(root, public, root.parent / "export")
    git(public, "update-ref", "-d", "HEAD")
    (public / "initial").unlink()
    git(public, "read-tree", "--empty")
    assert git(public, "rev-list", "--all", "--count").stdout.strip() == "0"
    with pytest.raises(ValueError, match="no commits at all"):
        tool.publish(root, public, root.parent / "export")
    public = root.parent / "fresh-public"
    public.mkdir()
    git(public, "init", "-q", "-b", "main")
    git(public, "remote", "add", "origin", str(root.parent / "public.git"))
    digest = tool.publish(root, public, root.parent / "export")
    monkeypatch.setattr(tool, "owner_confirmation", lambda value: None)
    receipt(root.parent / "export", digest)
    tool.publish(root, public, root.parent / "export", approve=digest)
    first = git(public, "rev-parse", "HEAD").stdout.strip()
    (root / "docs/a.md").write_text("second\n", encoding="utf-8", newline="\n")
    (root / "public-files.txt").write_text("docs/a.md " + hashlib.sha256(b"second\n").hexdigest() + "\n")
    git(root, "add", "docs/a.md", "public-files.txt")
    git(root, "-c", "core.hooksPath=/dev/null", "commit", "-qm", "second")
    digest = tool.publish(root, public, root.parent / "export2")
    receipt(root.parent / "export2", digest)
    tool.publish(root, public, root.parent / "export2", approve=digest)
    assert git(public, "rev-list", "--parents", "-n", "1", "HEAD").stdout.split()[1:] == [first]
    git(public, "commit", "--allow-empty", "-qm", "unapproved")
    with pytest.raises(ValueError, match="last approval"):
        tool.publish(root, public, root.parent / "export3")


def test_public_tree_modes_deletions_and_extra_files(publication, monkeypatch):
    root, public, _, _ = publication
    tool = publisher()
    (root / "docs/run").write_text("run\n", encoding="utf-8", newline="\n")
    (root / "public-files.txt").write_text(
        "docs/a.md " + hashlib.sha256(b"original\n").hexdigest() + "\n"
        "docs/run " + hashlib.sha256(b"run\n").hexdigest() + " 100755\n")
    git(root, "add", "docs/run", "public-files.txt")
    git(root, "-c", "core.hooksPath=/dev/null", "commit", "-qm", "modes")
    digest = tool.publish(root, public, root.parent / "export")
    monkeypatch.setattr(tool, "owner_confirmation", lambda value: None)
    receipt(root.parent / "export", digest)
    exported = root.parent / "export" / "docs/run"
    exported.write_bytes(b"tampered\n")
    with pytest.raises(ValueError, match="exact preview"):
        tool.publish(root, public, root.parent / "export", approve=digest)
    exported.write_bytes(b"run\n")
    if os.name != "nt":
        exported.chmod(0o644)
        with pytest.raises(ValueError, match="exact preview"):
            tool.publish(root, public, root.parent / "export", approve=digest)
        exported.chmod(0o755)
    tool.publish(root, public, root.parent / "export", approve=digest)
    assert git(public, "ls-tree", "HEAD", "docs/run").stdout.startswith("100755 blob")
    (public / "extra").write_text("extra\n")
    with pytest.raises(ValueError, match="extra"):
        tool.publish(root, public, root.parent / "export2")
    (public / "extra").unlink()
    (root / "public-files.txt").write_text("docs/a.md " + hashlib.sha256(b"original\n").hexdigest() + "\n")
    git(root, "add", "public-files.txt")
    git(root, "-c", "core.hooksPath=/dev/null", "commit", "-qm", "remove")
    digest = tool.publish(root, public, root.parent / "export2")
    receipt(root.parent / "export2", digest)
    tool.publish(root, public, root.parent / "export2", approve=digest)
    assert git(public, "ls-tree", "-r", "--name-only", "HEAD").stdout.splitlines() == ["docs/a.md"]


@pytest.mark.parametrize("raw", [b"\xff", b"a\x00b", b"a\tb", b"a\x1bb", "a\u200bb".encode(),
                                   "a\u202eb".encode(), b"\x89PNG\r\n\x1a\n"])
def test_publisher_refuses_binary_controls_and_hidden_preview(publication, raw):
    root, public, _, _ = publication
    (root / "docs/a.md").write_bytes(raw)
    (root / "public-files.txt").write_text("docs/a.md " + hashlib.sha256(raw).hexdigest() + "\n")
    git(root, "add", "docs/a.md", "public-files.txt")
    git(root, "-c", "core.hooksPath=/dev/null", "commit", "-qm", "unsafe")
    with pytest.raises(ValueError, match="UTF-8|hidden|binary"):
        publisher().publish(root, public, root.parent / "export")


def test_publisher_refuses_missing_or_failing_gitleaks(publication, monkeypatch):
    root, public, _, env = publication
    tool = publisher()
    monkeypatch.setenv("ARTHA_GITLEAKS", str(root.parent / "missing"))
    with pytest.raises(ValueError, match="gitleaks"):
        tool.publish(root, public, root.parent / "export")
    stub = root.parent / "bad-gitleaks"
    stub.write_text(f"#!{sys.executable}\nimport sys\nsys.exit(2)\n")
    stub.chmod(0o755)
    monkeypatch.setenv("ARTHA_GITLEAKS", str(stub))
    with pytest.raises(ValueError, match="gitleaks"):
        tool.publish(root, public, root.parent / "export")


def test_publisher_blocks_planted_secret(publication):
    root, public, _, _ = publication
    secret = "ghp" + "_" + "a1B2c3D4e5F6g7H8i9J0k1L2m3N4o5P6q7R8"
    raw = (secret + "\n").encode()
    (root / "docs/a.md").write_bytes(raw)
    (root / "public-files.txt").write_text("docs/a.md " + hashlib.sha256(raw).hexdigest() + "\n")
    git(root, "add", "docs/a.md", "public-files.txt")
    git(root, "-c", "core.hooksPath=/dev/null", "commit", "-qm", "secret")
    with pytest.raises(ValueError, match="secret"):
        publisher().publish(root, public, root.parent / "export")


def test_normalized_words_and_gitignore_mapping(publication, monkeypatch):
    root, public, _, _ = publication
    tool = publisher()
    for index, text in enumerate(("Mira-Quill", "Mira_Quill", "Mira.Quill", "Mira\nQuill", "Ｍｉｒａ Ｑｕｉｌｌ")):
        (root / "docs/a.md").write_text(text + "\n", encoding="utf-8", newline="\n")
        (root / "public-files.txt").write_text("docs/a.md " + hashlib.sha256((text + "\n").encode()).hexdigest() + "\n")
        git(root, "add", "docs/a.md", "public-files.txt")
        git(root, "-c", "core.hooksPath=/dev/null", "commit", "-qm", "variant")
        export = root.parent / f"export{index}"
        with pytest.raises(ValueError, match="M3"):
            tool.publish(root, public, export)
        assert not export.exists()
    (root / "public.gitignore").write_text("state/\n", encoding="utf-8", newline="\n")
    (root / "public-files.txt").write_text("public.gitignore " + hashlib.sha256(b"state/\n").hexdigest() + "\n")
    git(root, "add", "public.gitignore", "public-files.txt")
    git(root, "-c", "core.hooksPath=/dev/null", "commit", "-qm", "generic")
    digest = tool.publish(root, public, root.parent / "export")
    monkeypatch.setattr(tool, "owner_confirmation", lambda value: None)
    receipt(root.parent / "export", digest)
    tool.publish(root, public, root.parent / "export", approve=digest)
    assert (public / ".gitignore").read_text() == "state/\n"
    (root / "public-files.txt").write_text(".gitignore " + hashlib.sha256((root / ".gitignore").read_bytes()).hexdigest() + "\n")
    git(root, "add", "public-files.txt")
    git(root, "-c", "core.hooksPath=/dev/null", "commit", "-qm", "forbidden list")
    with pytest.raises(ValueError, match="invalid|forbidden"):
        tool.publish(root, public, root.parent / "export2")


def test_daily_precommit_allows_unchanged_tracked_state_but_refuses_changes_and_empty_rename(wall):
    root, _, _ = wall
    (root / "state").mkdir()
    (root / "state/old.md").write_text("tracked\n")
    (root / "state/.gitkeep").touch()
    git(root, "add", "-f", "state")
    git(root, "-c", "core.hooksPath=/dev/null", "commit", "-qm", "tracked state")
    (root / "safe.txt").write_text("safe again\n")
    git(root, "add", "safe.txt")
    assert git(root, "commit", "-qm", "clean", check=False).returncode == 0
    (root / "state/old.md").write_text("changed\n")
    git(root, "add", "-f", "state/old.md")
    assert git(root, "commit", "-qm", "clean", check=False).returncode != 0
    git(root, "reset", "--hard", "HEAD")
    (root / "empty.txt").touch()
    git(root, "add", "-f", "empty.txt")
    assert git(root, "commit", "-qm", "empty unrelated", check=False).returncode == 0


def test_private_word_across_two_ordinary_words_is_not_a_hit():
    deny = scanner().Denylist()
    deny.add("terms", "XBlock")
    assert not deny.normalized_hits("_MAX_BLOCKED = 50  # caf\u00e9")
    assert not deny.normalized_hits("maxBlocked caf\u00e9")
    for text in ("x_block = 1", "the x block", "my-x-block", "caf\u00e9 x\u0301block"):
        assert deny.normalized_hits(text), text


def test_public_ignore_rules_protect_a_users_private_files(tmp_path):
    source = ROOT / "public.gitignore"
    rules = (source if source.exists() else ROOT / ".gitignore").read_text()
    git(tmp_path, "init", "-q")
    (tmp_path / ".gitignore").write_text(rules)
    for path in ("config/user_profile.yaml", "config/connectors.yaml", "config/channels.yaml",
                 "config/Artha.md", "config/artha_config.yaml", "config/prompt-overlays/kids.md",
                 "config/overlays/mine.md", "config/agents/mine.agent.md", "config/rules.local.yaml",
                 "state/health.md", "state/work/people.md", "briefings/a.md", "summaries/a.md",
                 "backups/a.zip", ".tokens/a", "token.json", "a.age", "cv.md", "output/a.pdf",
                 "scripts/work/addon_ops.py", "scripts/addon_home_export.py", "scripts/skills/addon_x.py",
                 "config/prompt-overlays/a/b.txt", "id_ed25519", "age-key.txt", "notes/a.md"):
        assert git(tmp_path, "check-ignore", "--no-index", "-q", path, check=False).returncode == 0, path
    for path in ("templates/state/health.md", "config/user_profile.starter.yaml", "config/overlays/workiq.md",
                 "config/prompt-overlays/README.md", "scripts/work_reader.py", ".env.example"):
        assert git(tmp_path, "check-ignore", "--no-index", "-q", path, check=False).returncode == 1, path


def test_ignore_comparison_preserves_every_old_pattern_and_fixture_siblings(tmp_path):
    if "\n/*\n" not in (ROOT / ".gitignore").read_text():
        pytest.skip("only for a development checkout that denies unknown files by default")
    old = (ROOT / "tests/fixtures/privacy_ignore_baseline/rules.txt").read_text()
    current = (ROOT / ".gitignore").read_text()
    roots = [tmp_path / "old", tmp_path / "new"]
    for root, rules in zip(roots, (old, current)):
        root.mkdir()
        git(root, "init", "-q")
        (root / ".gitignore").write_text(rules)
    patterns = [line for line in old.splitlines() if line and not line.startswith(("#", "!"))]
    candidates = set()
    for pattern in patterns:
        path = pattern.lstrip("/").replace("*", "sample")
        if path.endswith("/"):
            path += "sample.txt"
        candidates.add(path)
    for path in candidates:
        if git(roots[0], "check-ignore", "--no-index", "-q", path, check=False).returncode == 0:
            assert git(roots[1], "check-ignore", "--no-index", "-q", path, check=False).returncode == 0, path
    for path in (".env.example", "tests/fixtures/new.jsonl", "tests/fixtures/nested/new.jsonl", "scripts/skills/new.py"):
        assert git(roots[1], "check-ignore", "--no-index", "-q", path, check=False).returncode == 1, path


def test_rehearsal_pull_checkout_reset_preserve_all_state_digests(tmp_path):
    source, bare, clone = (tmp_path / name for name in ("source", "remote.git", "clone"))
    source.mkdir()
    git(source, "init", "-q", "-b", "main")
    git(source, "config", "user.name", NAME)
    git(source, "config", "user.email", EMAIL)
    paths = (ROOT / "tests/fixtures/privacy_state_paths.txt").read_text().splitlines()
    for path in paths:
        target = source / path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(("synthetic " + path + "\n").encode())
    git(source, "add", "-f", "state")
    assert len(git(source, "ls-files", "state").stdout.splitlines()) == 34
    git(source, "commit", "-qm", "baseline")
    git(tmp_path, "init", "-q", "--bare", "-b", "main", str(bare))
    git(source, "remote", "add", "origin", str(bare))
    git(source, "push", "-q", "origin", "main")
    git(tmp_path, "clone", "-q", "--no-hardlinks", str(bare), str(clone))
    (clone / "state/local.md").write_text("synthetic live\n")
    def digests():
        return {p.relative_to(clone).as_posix(): hashlib.sha256(p.read_bytes()).hexdigest()
                for p in (clone / "state").rglob("*") if p.is_file()}
    before = digests()
    (source / ".gitignore").write_text((ROOT / ".gitignore").read_text())
    (source / ".daily-repository").write_text("daily\n")
    git(source, "add", ".gitignore", ".daily-repository")
    git(source, "commit", "-qm", "wall")
    git(source, "push", "-q", "origin", "main")
    git(clone, "pull", "-q", "--ff-only")
    assert digests() == before
    git(clone, "checkout", "-q", "HEAD~1")
    assert digests() == before
    git(clone, "checkout", "-q", "main")
    assert digests() == before
    git(clone, "reset", "--hard", "HEAD")
    assert digests() == before
    assert len(paths) == 34


def test_tracked_daily_skips_only_unchanged_head_state(wall):
    root, _, _ = wall
    (root / "state").mkdir()
    (root / "state/old.md").write_text("tracked\n")
    git(root, "add", "-f", "state/old.md")
    git(root, "-c", "core.hooksPath=/dev/null", "commit", "-qm", "state baseline")
    scan = scanner()
    assert not any("state/" in f.path for f in scan.scan_tracked(root))
    (root / "state/old.md").write_text("changed\n")
    (root / "state/new.md").write_text("new\n")
    git(root, "add", "-f", "state/new.md")
    findings = scan.scan_tracked(root)
    assert {"state/old.md", "state/new.md"} <= {f.path for f in findings}


def test_unsafe_text_refuses_lone_carriage_return():
    tool = publisher()
    assert not tool.unsafe_text("ok\r\nnext\n")
    assert tool.unsafe_text("bad\rnext")
    assert tool.unsafe_text("bad\r")


def test_unsafe_text_allows_only_ordinary_emoji_marks():
    tool = publisher()
    family = "\U0001f468\u200d\U0001f469\u200d\U0001f467"
    for text in ("\u26a0\ufe0f careful", "\u2139\ufe0f note", family):
        assert not tool.unsafe_text(text), ascii(text)
    for text in ("a\ufe0fb", "\u26a0\ufe0f\ufe0f", "a\u200db", "\u26a0\u200d\u200d", "\u26a0\u200db", "\u200d\u26a0", "\u26a0\ufe0e"):
        assert tool.unsafe_text(text), ascii(text)


def test_approved_list_refuses_gitignore_case_insensitively(publication):
    root, _, _, _ = publication
    (root / "public-files.txt").write_text("docs/.GITIGNORE " + "a" * 64 + "\n")
    with pytest.raises(ValueError, match="invalid|forbidden"):
        publisher().manifest(root)


def test_normalized_words_handle_wrap_hyphen_accents_and_paths():
    scan = scanner()
    deny = scan.Denylist()
    deny.add("listed", "Canary")
    deny.add("listed", "Café")
    for text in ("Can-\nary", "Can-ary", "Cafe", "Caf\u00e9"):
        assert deny.match(text), text
    for path in ("docs/Can-ary.md", "docs/Cafe.md"):
        assert scan.scan_item(path, "safe\n", denylist=deny), path


def test_public_hook_refuses_url_other_than_receipt_origin(publication, monkeypatch):
    root, public, _, _ = publication
    tool = publisher()
    digest = tool.publish(root, public, root.parent / "export")
    monkeypatch.setattr(tool, "owner_confirmation", lambda value: None)
    receipt(root.parent / "export", digest)
    tool.publish(root, public, root.parent / "export", approve=digest)
    sha = git(public, "rev-parse", "HEAD").stdout.strip()
    hook = public / ".git/artha-hooks/pre-push"
    line = f"refs/heads/main {sha} refs/heads/main {'0'*40}\n"
    result = subprocess.run([sys.executable, str(hook), "renamed", "https://example.invalid/other"],
                            cwd=public, input=line, capture_output=True, text=True)
    assert result.returncode != 0
    assert "origin" in result.stdout + result.stderr
