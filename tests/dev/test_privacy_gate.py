"""WP-00 privacy gate canaries (WP00.AC7-AC9): real hooks in throw-away repos.

All secret-like strings are assembled at runtime so that this file itself never
matches a scanner pattern.
"""
from __future__ import annotations

import os
import shlex
import shutil
import stat
import subprocess
import sys
import tempfile
import time
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[2]
HOOKS = REPO / ".githooks"
GITLEAKS = shutil.which("gitleaks")
BASH = shutil.which("bash")

AWS_KEY = "AKIA" + "ABCDEFGHIJKLMNOP"
GH_TOKEN = "ghp" + "_" + "a1B2c3D4e5F6g7H8i9J0k1L2m3N4o5P6q7R8"
IDENTITY_NAME = "Synthetic Identity"
IDENTITY_EMAIL = "12345+synthetic@users.noreply.github.com"


@pytest.fixture(autouse=True)
def isolated_privacy_data(tmp_path, monkeypatch):
    monkeypatch.setenv("ARTHA_LOCAL_DIR", str(tmp_path / "local"))
    monkeypatch.setenv("GIT_CEILING_DIRECTORIES", str(tmp_path.parent))


def _env(extra: dict[str, str] | None = None) -> dict[str, str]:
    env = dict(os.environ)
    clt = Path("/Library/Developer/CommandLineTools")
    if sys.platform == "darwin" and clt.is_dir():
        env["DEVELOPER_DIR"] = str(clt)
    env.update({
        "GIT_AUTHOR_NAME": IDENTITY_NAME, "GIT_AUTHOR_EMAIL": IDENTITY_EMAIL,
        "GIT_COMMITTER_NAME": IDENTITY_NAME, "GIT_COMMITTER_EMAIL": IDENTITY_EMAIL,
        "GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_SYSTEM": os.devnull,
        "PYTHONUTF8": "1",
    })
    env.update(extra or {})
    return env


def out(result: subprocess.CompletedProcess[str]) -> str:
    return (result.stdout or "") + (result.stderr or "")


class Sandbox:
    def __init__(self, root: Path, extra_env: dict[str, str] | None = None):
        self.root = root
        self.extra_env = extra_env or {}

    def git(self, *args: str, check: bool = True) -> subprocess.CompletedProcess[str]:
        result = subprocess.run(["git", *args], cwd=self.root, capture_output=True, text=True,
                                encoding="utf-8", env=_env(self.extra_env))
        if check and result.returncode != 0:
            raise AssertionError(f"git {args} failed: {out(result)}")
        return result

    def write(self, rel: str, content: str) -> None:
        path = self.root / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8", newline="\n")

    def commit(self, message: str = "c", check: bool = True) -> subprocess.CompletedProcess[str]:
        self.git("add", "-A")
        return self.git("commit", "-m", message, check=check)


@pytest.fixture
def stub_gitleaks(tmp_path):
    """A gitleaks that always passes: the regex layers are what most tests exercise,
    and CI test runners do not install gitleaks (the privacy-gate job does)."""
    script = tmp_path / "gitleaks-stub.py"
    script.write_text(
        f"#!{sys.executable}\nprint('[]')\n", encoding="utf-8", newline="\n",
    )
    if os.name == "nt":
        launcher = script.with_suffix(".cmd")
        launcher.write_text(
            f'@"{sys.executable}" "{script}" %*\n',
            encoding="utf-8", newline="\n",
        )
        return str(launcher)
    script.chmod(0o755)
    return str(script)


@pytest.fixture
def sandbox(tmp_path, stub_gitleaks):
    root = tmp_path / "work"
    (root / ".githooks").mkdir(parents=True)
    (root / "scripts").mkdir()
    for name in ("privacy_scan.py", "pre-commit", "pre-push", "commit-msg"):
        shutil.copy(HOOKS / name, root / ".githooks" / name)
        if name != "privacy_scan.py":
            # Git runs the real hook body with this test's interpreter, not a
            # system python3 alias (which may be the Windows Store launcher).
            hook = root / ".githooks" / name
            hook.rename(hook.with_suffix(".py"))
            hook.write_text(
                "#!/bin/sh\n"
                f"exec {shlex.quote(Path(sys.executable).as_posix())} "
                f'".githooks/{name}.py" "$@"\n',
                encoding="utf-8", newline="\n",
            )
        (root / ".githooks" / name).chmod(
            (root / ".githooks" / name).stat().st_mode | stat.S_IXUSR)
    shutil.copy(REPO / "scripts" / "pii_guard.py", root / "scripts" / "pii_guard.py")
    shutil.copy(REPO / ".gitleaks.toml", root / ".gitleaks.toml")
    (root / ".daily-repository").write_text("daily\n")
    (root / "config").mkdir()
    (root / "config/.gitignore").write_text("privacy_denylist.local.txt\n")
    (root / "config/privacy_denylist.local.txt").write_text("Synthetic Private Canary\n")
    sb = Sandbox(root, {"ARTHA_GITLEAKS": stub_gitleaks})
    sb.git("init", "-q", "-b", "main")
    sb.git("config", "core.hooksPath", ".githooks")
    sb.git("config", "commit.gpgsign", "false")
    sb.git("config", "privacy.name", IDENTITY_NAME)
    sb.git("config", "privacy.email", IDENTITY_EMAIL)
    sb.write("README.md", "# safe\n")
    return sb


def test_clean_commit_passes(sandbox):
    result = sandbox.commit("clean")
    assert result.returncode == 0


@pytest.mark.parametrize("rel", [
    "deep/er/google-token.json",
    "x/y/my_creds.json",
    "-Some Host.artha-decrypted",
    "nested/dir/export.jsonl",
    "data/local.db",
])
def test_forbidden_names_blocked_at_any_depth(sandbox, rel):
    sandbox.write(rel, "{}\n")
    result = sandbox.commit("bad", check=False)
    assert result.returncode != 0
    assert "BLOCKED" in out(result)


def test_exempt_fixture_path_allowed_unlisted_fixture_blocked(sandbox):
    sandbox.write("tests/fixtures/kids/emails.jsonl", "{}\n")
    assert sandbox.commit("ok", check=False).returncode == 0
    sandbox.write("tests/fixtures/example_unlisted/emails.jsonl", "{}\n")
    assert sandbox.commit("not listed", check=False).returncode != 0


@pytest.mark.parametrize(("rel", "ignored"), [
    ("state/new-domain/nested/state.md", True),
    ("state/new-domain/private.txt", True),
    ("state/data/nested/cache.sqlite", True),
    ("state/private.dat", True),
    ("briefings/nested/briefing.md", True),
    ("briefings/nested/briefing.txt", True),
    ("briefings/preview.json", True),
    ("output/documents/example.pdf", True),
    ("output/documents/nested/example.docx", True),
    ("docs/output/example.txt", False),
    ("state/.gitkeep", True),
    ("state/templates/new-template.yaml", True),
    ("state/templates/nested/new-template.md", True),
    ("state/learned_procedures/new-procedure.md", True),
])
def test_repository_gitignore_protects_state_and_briefings(sandbox, rel, ignored):
    shutil.copy(REPO / ".gitignore", sandbox.root / ".gitignore")
    result = sandbox.git("check-ignore", "--no-index", "--", rel, check=False)
    assert result.returncode == int(not ignored), out(result)


@pytest.mark.parametrize(("rel", "ignored"), [
    ("token.json", True),
    ("private/oauth_token_backup.json", True),
    ("private/example.json", True),
    ("scripts/private/example.json", False),
])
def test_repository_gitignore_protects_token_json(sandbox, rel, ignored):
    shutil.copy(REPO / ".gitignore", sandbox.root / ".gitignore")
    result = sandbox.git("check-ignore", "--no-index", "--", rel, check=False)
    assert result.returncode == int(not ignored), out(result)


@pytest.mark.parametrize(("rel", "ignored"), [
    ("scripts/render_example_cv.py", True),
    ("scripts/career_docx_visual_example.py", True),
    ("cv.md", True),
    ("cv-short.md", True),
    ("article-digest.md", True),
    ("scripts/render_general.py", False),
])
def test_repository_gitignore_protects_local_career_files(sandbox, rel, ignored):
    shutil.copy(REPO / ".gitignore", sandbox.root / ".gitignore")
    result = sandbox.git("check-ignore", "--no-index", "--", rel, check=False)
    assert result.returncode == int(not ignored), out(result)


@pytest.mark.parametrize(("rel", "blocked"), [
    ("state/new-domain/nested/state.md", True),
    ("briefings/nested/briefing.txt", True),
    ("private/token.json", True),
    ("scripts/render_example_cv.py", True),
    ("scripts/render_visual_cv.py", False),
    ("scripts/career_docx_visual.py", False),
    ("scripts/career_docx_visual_example.py", True),
    ("scripts/skills/career_cover_letter.py", False),
    ("cv.md", True),
    ("cv-short.md", True),
    ("article-digest.md", True),
    ("output/documents/example.pdf", True),
    ("output/documents/nested/example.docx", True),
    ("docs/output/example.txt", False),
    ("state/templates/nested/example.md", True),
    ("state/learned_procedures/example.md", True),
])
def test_forced_git_add_still_enforces_privacy_paths(sandbox, rel, blocked):
    shutil.copy(REPO / ".gitignore", sandbox.root / ".gitignore")
    sandbox.write(rel, "synthetic\n")
    sandbox.git("add", "-f", rel)
    result = sandbox.git("commit", "-m", "synthetic", check=False)
    assert (result.returncode != 0) is blocked
    if blocked:
        assert "BLOCKED" in out(result)


def test_secret_in_renamed_file_blocked_by_content(sandbox):
    sandbox.write("notes/innocent.cfg", f"key = {AWS_KEY}\n")
    result = sandbox.commit("secret", check=False)
    assert result.returncode != 0
    assert "AWS access key" in out(result)


def test_pii_in_markdown_blocked(sandbox):
    sandbox.write("docs/note.md", "ssn 123-" + "45-" + "6789\n")
    assert sandbox.commit("pii", check=False).returncode != 0


def test_scanner_unavailable_fails_closed(sandbox):
    (sandbox.root / "scripts" / "pii_guard.py").unlink()
    sandbox.write("docs/note.md", "harmless text\n")
    sandbox.git("add", "-A")
    result = sandbox.git("commit", "-m", "x", check=False)
    assert result.returncode != 0
    assert "fail closed" in out(result)


def test_missing_gitleaks_fails_closed(tmp_path, sandbox):
    sandbox.extra_env["ARTHA_GITLEAKS"] = str(tmp_path / "no-such-gitleaks")
    sandbox.write("docs/a.txt", "hello\n")
    result = sandbox.commit("x", check=False)
    assert result.returncode != 0
    assert "gitleaks not installed" in out(result)


@pytest.fixture
def remote(tmp_path, sandbox):
    bare = tmp_path / "remote.git"
    subprocess.run(["git", "init", "-q", "--bare", str(bare)], check=True, env=_env())
    sandbox.git("remote", "add", "origin", str(bare))
    return bare


def test_range_scan_unit_reports_missing_git_repo(tmp_path):
    sys.path.insert(0, str(HOOKS))
    import privacy_scan  # noqa: PLC0415
    findings = privacy_scan.scan_range(tmp_path, ["HEAD"])
    assert findings and "fail closed" in findings[0].reason


@pytest.mark.parametrize("blocked", [False, True])
def test_scanner_cli_reports_utf8_when_stdout_defaults_to_cp1252(blocked):
    script = (
        "import sys\n"
        f"sys.path.insert(0, {str(HOOKS)!r})\n"
        "import privacy_scan\n"
        f"findings = [privacy_scan.Finding('docs/café.md', 'synthetic denial')] if {blocked!r} else []\n"
        "privacy_scan.scan_tracked = lambda repo, **kwargs: findings\n"
        "sys.exit(privacy_scan.main(['--tracked']))\n"
    )
    result = subprocess.run(
        [sys.executable, "-c", script], capture_output=True, timeout=30,
        env=_env({"PYTHONIOENCODING": "cp1252"}),
    )
    assert result.returncode == int(blocked), result.stderr.decode("utf-8")
    output = result.stdout.decode("utf-8")
    assert ("⛔" if blocked else "✓") in output
    if blocked:
        assert "docs/café.md" in output and "synthetic denial" in output


@pytest.fixture
def privacy_scanner(monkeypatch):
    monkeypatch.syspath_prepend(str(HOOKS))
    import privacy_scan
    return privacy_scan


def test_gitleaks_windows_access_violation_is_not_retried(monkeypatch, tmp_path, privacy_scanner):
    results = iter([0xC0000005, 0])
    calls = []

    def scanner(args, **kwargs):
        calls.append((args, kwargs))
        return subprocess.CompletedProcess(args, next(results), "[]", "")

    monkeypatch.setattr(privacy_scanner.subprocess, "run", scanner)
    findings = privacy_scanner.run_gitleaks(
        tmp_path, binary=sys.executable, content=b"selected bytes", path="selected.py",
        config=tmp_path / ".gitleaks.toml",
    )

    assert findings and "fail closed" in findings[0].reason
    assert len(calls) == 1


def test_gitleaks_repeated_windows_access_violation_fails_closed(monkeypatch, tmp_path, privacy_scanner):
    calls = []

    def scanner(args, **kwargs):
        calls.append(args)
        return subprocess.CompletedProcess(args, 0xC0000005, "", "")

    monkeypatch.setattr(privacy_scanner.subprocess, "run", scanner)
    findings = privacy_scanner.run_gitleaks(
        tmp_path, binary=sys.executable, content=b"selected bytes", path="selected.py",
        config=tmp_path / ".gitleaks.toml",
    )

    assert len(calls) == 1
    assert len(findings) == 1
    assert "scanner error (exit 3221225477)" in findings[0].reason


@pytest.mark.parametrize("mode", ["staged", "range"])
def test_unreadable_git_blob_fails_closed(sandbox, monkeypatch, privacy_scanner, mode):
    sandbox.write("docs/selected.md", "synthetic content\n")
    if mode.startswith("staged"):
        sandbox.git("add", "docs/selected.md")
    else:
        sandbox.commit("synthetic")

    original = privacy_scanner.GitBatch.read
    def unreadable_blob(self, sha):
        if sha == sandbox.git("hash-object", "docs/selected.md").stdout.strip():
            raise privacy_scanner.ScannerError("PRIVATE_PAYLOAD", sha)
        return original(self, sha)
    monkeypatch.setattr(privacy_scanner.GitBatch, "read", unreadable_blob)
    monkeypatch.setattr(privacy_scanner, "denylist_for", lambda repo, path=None: privacy_scanner.Denylist())
    monkeypatch.setenv("ARTHA_GITLEAKS", sandbox.extra_env["ARTHA_GITLEAKS"])
    findings = (privacy_scanner.scan_staged(sandbox.root) if mode.startswith("staged")
                else privacy_scanner.scan_range(sandbox.root, ["HEAD"]))

    assert any("Git object" in finding.reason and "fail closed" in finding.reason
               for finding in findings)
    assert all("PRIVATE_PAYLOAD" not in finding.render() for finding in findings)


@pytest.mark.parametrize("mode", ["staged", "range"])
def test_empty_git_blob_remains_scannable(sandbox, monkeypatch, privacy_scanner, mode):
    sandbox.write("docs/empty.md", "")
    if mode == "staged":
        sandbox.git("add", "docs/empty.md")
    else:
        sandbox.commit("synthetic")
    monkeypatch.setattr(privacy_scanner, "denylist_for", lambda repo, path=None: privacy_scanner.Denylist())
    monkeypatch.setenv("ARTHA_GITLEAKS", sandbox.extra_env["ARTHA_GITLEAKS"])

    findings = (privacy_scanner.scan_staged(sandbox.root) if mode == "staged"
                else privacy_scanner.scan_range(sandbox.root, ["HEAD"]))

    assert findings == []


@pytest.mark.parametrize("mode", ["staged", "range", "tracked"])
@pytest.mark.parametrize("target", ["denylist"])
def test_unreadable_privacy_input_blocks_scan(sandbox, tmp_path, monkeypatch, privacy_scanner, mode, target):
    sandbox.write("docs/clean.md", "synthetic\n")
    if mode == "range":
        sandbox.commit("synthetic")
    elif mode == "staged":
        sandbox.git("add", "docs/clean.md")
    path = sandbox.root / "config" / "privacy_denylist.local.txt"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("synthetic\n", encoding="utf-8")
    original = Path.read_text

    def unreadable(self, *args, **kwargs):
        if self == path:
            raise PermissionError("PRIVATE_PAYLOAD")
        return original(self, *args, **kwargs)

    monkeypatch.setattr(Path, "read_text", unreadable)
    monkeypatch.setenv("ARTHA_GITLEAKS", sandbox.extra_env["ARTHA_GITLEAKS"])
    if mode == "staged":
        findings = privacy_scanner.scan_staged(sandbox.root)
    elif mode == "range":
        findings = privacy_scanner.scan_range(sandbox.root, ["HEAD"])
    else:
        findings = privacy_scanner.scan_tracked(sandbox.root)

    assert any("privacy" in finding.reason and "fail closed" in finding.reason for finding in findings)
    assert all("PRIVATE_PAYLOAD" not in finding.render() for finding in findings)


@pytest.mark.parametrize("target", ["denylist"])
def test_invalid_utf8_privacy_input_blocks_scan(sandbox, tmp_path, monkeypatch, privacy_scanner, target):
    sandbox.write("docs/clean.md", "synthetic\n")
    sandbox.git("add", "docs/clean.md")
    path = sandbox.root / "config" / "privacy_denylist.local.txt"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b"\xff")
    monkeypatch.setenv("ARTHA_GITLEAKS", sandbox.extra_env["ARTHA_GITLEAKS"])

    findings = privacy_scanner.scan_staged(sandbox.root)

    assert any("privacy" in finding.reason and "fail closed" in finding.reason for finding in findings)


def test_available_local_privacy_denylist_still_blocks(sandbox, tmp_path, monkeypatch, privacy_scanner):
    denylist = sandbox.root / "config" / "privacy_denylist.local.txt"
    denylist.parent.mkdir(parents=True, exist_ok=True)
    denylist.write_text("# synthetic\nSynthetic Canary\n", encoding="utf-8")
    sandbox.write("docs/note.md", "Synthetic Canary\n")
    sandbox.git("add", "docs/note.md")
    monkeypatch.setenv("ARTHA_GITLEAKS", sandbox.extra_env["ARTHA_GITLEAKS"])

    findings = privacy_scanner.scan_staged(sandbox.root)

    assert any("denylist line 2" in finding.reason for finding in findings)
    assert all("Synthetic Canary" not in finding.render() for finding in findings)


@pytest.mark.parametrize("content", [f"key = {AWS_KEY}\n", "contact = Synthetic Person\n"])
def test_tracked_scan_blocks_untracked_nonignored_content(sandbox, monkeypatch, content, privacy_scanner):
    privacy_scan = privacy_scanner
    deny = privacy_scan.Denylist()
    deny.add("name", "Synthetic Person")
    monkeypatch.setattr(privacy_scan, "denylist_for", lambda repo, path=None: deny)
    monkeypatch.setenv("ARTHA_GITLEAKS", sandbox.extra_env["ARTHA_GITLEAKS"])
    sandbox.write("scripts/new module.py", content)
    findings = privacy_scan.scan_tracked(sandbox.root, guard=sandbox.root / "scripts/pii_guard.py")
    assert any(finding.path == "scripts/new module.py" for finding in findings)


def test_tracked_scan_gitleaks_receives_selected_bytes_only(sandbox, monkeypatch, privacy_scanner):
    privacy_scan = privacy_scanner
    monkeypatch.setattr(privacy_scan, "denylist_for", lambda repo, path=None: privacy_scan.Denylist())
    sandbox.write(".gitignore", "private/\n")
    sandbox.write("private/payload.py", "must never be scanned\n")
    sandbox.write("scripts/tracked.py", "old bytes\n")
    sandbox.git("add", "scripts/tracked.py")
    sandbox.write("scripts/tracked.py", "current bytes\n")
    raw = b"new bytes\xff\n"
    (sandbox.root / "scripts/new module.py").write_bytes(raw)
    calls = []
    expected = {rel: (sandbox.root / rel).read_bytes() for rel in
                sandbox.git("ls-files", "-co", "--exclude-standard", "-z").stdout.split("\0")
                if rel and rel not in {"scripts/pii_guard.py"}}
    config_checks = []
    original_config = privacy_scan._gitleaks_config
    original_open = Path.open

    def config_check(repo):
        config_checks.append(repo)
        return original_config(repo)

    def read_only_open(path, mode="r", *args, **kwargs):
        assert not any(flag in mode for flag in "wax+"), "scanner opened a writable payload file"
        return original_open(path, mode, *args, **kwargs)

    def scanner(args, **kwargs):
        calls.append(kwargs["input"])
        assert args[1] == "stdin"
        assert kwargs.get("text", False) is False
        assert "--report-path=-" in args and f"--config={sandbox.root / '.gitleaks.toml'}" in args
        if kwargs["input"] == raw:
            return subprocess.CompletedProcess(args, 1, b'[{"File":"stdin","RuleID":"canary"}]', b"")
        return subprocess.CompletedProcess(args, 0, b"[]", b"")

    def reject_write(*args, **kwargs):
        pytest.fail("scanner must not create temporary files or write payloads")

    original = subprocess.run
    monkeypatch.setattr(privacy_scan.subprocess, "run", lambda args, **kwargs:
                        scanner(args, **kwargs) if args[0] == sandbox.extra_env["ARTHA_GITLEAKS"]
                        else original(args, **kwargs))
    monkeypatch.setenv("ARTHA_GITLEAKS", sandbox.extra_env["ARTHA_GITLEAKS"])
    monkeypatch.setattr(tempfile, "TemporaryDirectory", reject_write)
    monkeypatch.setattr(tempfile, "NamedTemporaryFile", reject_write)
    monkeypatch.setattr(tempfile, "mkstemp", reject_write)
    monkeypatch.setattr(Path, "write_bytes", reject_write)
    monkeypatch.setattr(Path, "write_text", reject_write)
    monkeypatch.setattr(Path, "open", read_only_open)
    monkeypatch.setattr(privacy_scan, "_gitleaks_config", config_check)
    findings = privacy_scan.scan_tracked(sandbox.root, guard=sandbox.root / "scripts/pii_guard.py")
    assert config_checks == [sandbox.root]
    assert sorted(calls) == sorted(expected.values())
    assert b"current bytes\n" in calls and raw in calls and b"old bytes\n" not in calls
    assert any("canary" in finding.reason and finding.path == "scripts/new module.py"
               for finding in findings)


@pytest.mark.parametrize("rel", [
    "tests/unit/test_backup.py", "tests/unit/test_vault.py", "tests/unit/test_pii_guard.py",
    "tests/dev/test_privacy_gate.py", "scripts/pii_guard.py",
])
def test_stdin_exemptions_are_exact_reviewed_paths(sandbox, monkeypatch, privacy_scanner, rel):
    raw = b"SYNTHETIC_SCANNER_CANARY"
    sandbox.write(rel, raw.decode())
    sandbox.write("nested/" + rel, raw.decode())
    sandbox.write("scripts/backup.py", raw.decode())
    calls = []
    original = subprocess.run

    def scanner(args, **kwargs):
        calls.append(kwargs.get("input"))
        return subprocess.CompletedProcess(args, 1, b'[{"File":"stdin","RuleID":"canary"}]', b"")

    monkeypatch.setattr(privacy_scanner.subprocess, "run", lambda args, **kwargs:
                        scanner(args, **kwargs) if args[0] == sandbox.extra_env["ARTHA_GITLEAKS"]
                        else original(args, **kwargs))
    monkeypatch.setenv("ARTHA_GITLEAKS", sandbox.extra_env["ARTHA_GITLEAKS"])
    monkeypatch.setattr(privacy_scanner, "denylist_for", lambda repo, path=None: privacy_scanner.Denylist())
    findings = privacy_scanner.scan_tracked(sandbox.root)
    assert any(finding.path == "nested/" + rel for finding in findings)
    assert any(finding.path == "scripts/backup.py" for finding in findings)
    assert not any(finding.path == rel for finding in findings)
    assert calls.count(raw) == 2


@pytest.mark.parametrize("config", [None, "broken = [", "broad", "extra"])
def test_tracked_scan_rejects_missing_malformed_or_broadened_policy(
    sandbox, monkeypatch, privacy_scanner, config,
):
    policy = sandbox.root / ".gitleaks.toml"
    if config is None:
        policy.unlink()
    elif config == "broad":
        policy.write_text(policy.read_text().replace("^tests/", "tests/"))
    elif config == "extra":
        policy.write_text(policy.read_text() + '\n[[allowlists]]\npaths = [".*"]\n')
    else:
        policy.write_text(config)
    monkeypatch.setenv("ARTHA_GITLEAKS", sandbox.extra_env["ARTHA_GITLEAKS"])
    findings = privacy_scanner.scan_tracked(sandbox.root)
    assert any("fail closed" in finding.reason and "config" in finding.reason for finding in findings)


@pytest.mark.parametrize(("code", "report"), [
    (0, b""), (0, b"not json"), (0, b"{}"), (1, b"[1]"), (1, b"[]"),
    (0, b'[{"File":"stdin","RuleID":"canary"}]'), (2, b"[]"),
    (1, b'[{"File":"stdin"}]'), (1, b'[{"RuleID":"PAYLOAD\\nSECRET"}]'),
])
def test_stdin_scanner_failures_are_closed_without_payload(
    sandbox, monkeypatch, privacy_scanner, code, report,
):
    original = subprocess.run
    monkeypatch.setattr(privacy_scanner.subprocess, "run", lambda args, **kwargs:
                        subprocess.CompletedProcess(args, code, report, b"PRIVATE_PAYLOAD")
                        if args[0] == sandbox.extra_env["ARTHA_GITLEAKS"] else original(args, **kwargs))
    monkeypatch.setenv("ARTHA_GITLEAKS", sandbox.extra_env["ARTHA_GITLEAKS"])
    findings = privacy_scanner.scan_tracked(sandbox.root)
    assert findings and any("fail closed" in finding.reason for finding in findings)
    assert all("PRIVATE_PAYLOAD" not in finding.render() and "PAYLOAD" not in finding.reason
               for finding in findings)


@pytest.mark.parametrize("failure", ["missing", "launch", "timeout"])
def test_stdin_launch_failures_attach_selected_path(sandbox, monkeypatch, privacy_scanner, failure):
    sandbox.write("scripts/selected.py", "safe bytes\n")
    original = subprocess.run

    def scanner(args, **kwargs):
        if args[0] == sandbox.extra_env["ARTHA_GITLEAKS"]:
            if failure == "timeout":
                raise subprocess.TimeoutExpired(args, 1, output=b"PRIVATE_PAYLOAD")
            raise OSError("PRIVATE_PAYLOAD")
        return original(args, **kwargs)

    monkeypatch.setattr(privacy_scanner.subprocess, "run", scanner)
    monkeypatch.setenv("ARTHA_GITLEAKS", sandbox.extra_env["ARTHA_GITLEAKS"]
                       if failure != "missing" else str(sandbox.root / "missing-scanner"))
    findings = privacy_scanner.scan_tracked(sandbox.root)
    assert any(finding.path == "scripts/selected.py" and "fail closed" in finding.reason
               for finding in findings)
    assert all("PRIVATE_PAYLOAD" not in finding.render() for finding in findings)


@pytest.mark.skipif(GITLEAKS is None, reason="gitleaks not installed")
def test_real_gitleaks_path_allowlist_is_anchored(sandbox, privacy_scanner):
    for rel in ("tests/unit/test_backup.py", "nested/tests/unit/test_backup.py",
                "tests/unit/test_backup.py.copy"):
        sandbox.write(rel, f'token = "{GH_TOKEN}"\n')
    sandbox.git("add", "-A")
    findings = privacy_scanner.run_gitleaks(sandbox.root, staged=True, binary=GITLEAKS)
    assert {finding.path for finding in findings} == {
        "nested/tests/unit/test_backup.py", "tests/unit/test_backup.py.copy",
    }


def _hidden_leak_history(sandbox):
    sandbox.write("old.cfg", f"key={AWS_KEY}\n")
    sandbox.git("add", "-A")
    sandbox.git("-c", "core.hooksPath=.git/disabled-hooks", "commit", "-qm", "old leak")
    (sandbox.root / "old.cfg").unlink()
    sandbox.git("add", "-A")
    sandbox.git("-c", "core.hooksPath=.git/disabled-hooks", "commit", "-qm", "clean tip")
    sandbox.git("update-ref", "refs/remotes/origin/main", "HEAD")
    return sandbox.git("rev-parse", "HEAD").stdout.strip()


@pytest.mark.parametrize("before", ["0" * 40, "f" * 40])
def test_ci_range_first_push_and_missing_base_scan_all_history(sandbox, before):
    import yaml
    tip = _hidden_leak_history(sandbox)
    workflow = yaml.safe_load((REPO / ".github/workflows/pii-check.yml").read_text())
    steps = next(iter(workflow["jobs"].values()))["steps"]
    script = next(step["run"] for step in steps if "--range" in step.get("run", ""))
    script = script.replace("python .githooks",
                            shlex.quote(Path(sys.executable).as_posix()) + " .githooks")
    result = subprocess.run([BASH, "-e", "-c", script], cwd=sandbox.root,
                            env={**_env(sandbox.extra_env), "EVENT_NAME": "push", "BEFORE": before,
                                 "PR_BASE": "", "PUSH_HEAD": tip}, capture_output=True, text=True,
                            encoding="utf-8")
    assert result.returncode != 0, out(result)
    assert "old.cfg" in out(result)


def test_tracked_scan_missing_gitleaks_fails_closed(sandbox, monkeypatch, tmp_path, privacy_scanner):
    privacy_scan = privacy_scanner
    monkeypatch.setattr(privacy_scan, "denylist_for", lambda repo, path=None: privacy_scan.Denylist())
    monkeypatch.setenv("ARTHA_GITLEAKS", str(tmp_path / "missing"))
    findings = privacy_scan.scan_tracked(sandbox.root, guard=sandbox.root / "scripts/pii_guard.py")
    assert any("gitleaks not installed" in finding.reason for finding in findings)


def test_tracked_scan_refuses_links_into_ignored_payloads(sandbox, monkeypatch, privacy_scanner):
    monkeypatch.setattr(privacy_scanner, "denylist_for", lambda repo, path=None: privacy_scanner.Denylist())
    sandbox.write(".gitignore", "private/\n")
    sandbox.write("private/payload.py", "must not be read\n")
    try:
        (sandbox.root / "linked.py").symlink_to(sandbox.root / "private/payload.py")
    except OSError:
        pytest.skip("symlink creation unavailable")
    findings = privacy_scanner.scan_tracked(sandbox.root)
    assert any("Git object unreadable" in finding.reason for finding in findings)
    assert all("linked.py" not in finding.render() for finding in findings)


@pytest.mark.skipif(GITLEAKS is None, reason="gitleaks not installed")
def test_tracked_scan_real_gitleaks_detects_untracked_token(sandbox, monkeypatch, privacy_scanner):
    monkeypatch.setattr(privacy_scanner, "denylist_for", lambda repo, path=None: privacy_scanner.Denylist())
    monkeypatch.setenv("ARTHA_GITLEAKS", GITLEAKS)
    sandbox.write("scripts/new.py", f'token = "{GH_TOKEN}"\n')
    findings = privacy_scanner.scan_tracked(sandbox.root, guard=sandbox.root / "scripts/pii_guard.py")
    assert any("github-pat" in finding.reason and "new.py" in finding.path for finding in findings)


@pytest.mark.skipif(GITLEAKS is None, reason="gitleaks not installed")
def test_repository_gitleaks_config_is_valid(tmp_path):
    """A malformed .gitleaks.toml exits 1 like a finding; it must be caught here."""
    empty = tmp_path / "empty"
    empty.mkdir()
    result = subprocess.run(
        [GITLEAKS, "dir", "--no-banner", "-l", "error", "-c", str(REPO / ".gitleaks.toml"), str(empty)],
        capture_output=True, text=True, encoding="utf-8",
    )
    assert result.returncode == 0, result.stdout + result.stderr


@pytest.mark.skipif(GITLEAKS is None, reason="gitleaks not installed")
def test_gitleaks_config_error_is_reported_as_scanner_error_not_a_leak(tmp_path, sandbox):
    sandbox.extra_env["ARTHA_GITLEAKS"] = GITLEAKS
    (sandbox.root / ".gitleaks.toml").write_text("this is [not valid toml\n")
    sandbox.write("docs/a.txt", "hello\n")
    result = sandbox.commit("x", check=False)
    assert result.returncode != 0
    assert "scanner error" in out(result)


def test_household_first_names_are_denylisted_but_the_owner_handle_is_not(tmp_path, monkeypatch):
    """A first name alone identifies a spouse/child/sibling; the owner's own name is public by design."""
    import importlib.util
    spec = importlib.util.spec_from_file_location("ps_under_test", HOOKS / "privacy_scan.py")
    ps = importlib.util.module_from_spec(spec)
    monkeypatch.setitem(sys.modules, "ps_under_test", ps)
    spec.loader.exec_module(ps)
    (tmp_path / "config").mkdir()
    (tmp_path / "config" / "user_profile.yaml").write_text(
        "family:\n"
        "  primary_user:\n    name: Primary\n"
        "  spouse:\n    name: Spouse\n"
        "  children:\n    - name: Child A\n"
        "      school:\n        name: Example School\n"
        "  siblings:\n    - name: Sibling A\n"
    )
    deny = ps.load_denylist(tmp_path)
    hits = lambda text: deny.match(text)  # noqa: E731
    assert not hits("Child has a recital")
    assert not hits("Primary")
    assert not hits("Example School is a place")


@pytest.mark.parametrize(("rule", "text"), [
    ("hostname with employer comment", "host: HOST-001 # employer laptop"),
    ("Azure DevOps organization", "url: https://dev.azure.com/fictional-org/project"),
    ("internal codename", "internal codename: Canaryglass"),
    ("internal channel", "channel: #project-example"),
    ("card last-4", "card ending 2468"),
    ("card last-4", "last4=2468"),
    ("card last-4", "masked card: ****2468"),
    ("family name", "spouse: Alex Example"),
    ("school name", "school: Sampleville Academy"),
    ("county-specific name", "county: Lantern Vale County"),
    ("immigration status tied to owner", "my visa status: H-2A"),
    ("personal device name", "personal device name: Birchglass-Handset"),
    ("corporate alias in path", r"home: C:\Users" + r"\lab-user\Documents"),
])
def test_generic_privacy_classes(privacy_scanner, rule, text):
    findings = privacy_scanner.scan_item("docs/note.md", text, guard=REPO / "scripts/pii_guard.py")
    assert any(rule in finding.reason for finding in findings), findings
    assert all(text not in finding.render() for finding in findings)


@pytest.mark.parametrize("text", [
    "host: HOSTNAME # employer laptop",
    "url: https://dev.azure.com/ORG/project",
    "internal codename: <CODE_NAME>",
    "channel: #example-channel",
    "card ending 1234",
    "spouse: <SPOUSE_NAME>",
    "school: Example School",
    "county: Example County",
    "visa status: <VISA_STATUS>",
    "personal device name: <DEVICE_NAME>",
    r"home: C:\Users\example\Documents",
    "owner: Public Person; email: public@example.invalid",
])
def test_generic_privacy_placeholders_and_public_owner(privacy_scanner, text):
    assert not any("generic" in f.reason for f in privacy_scanner.scan_item(
        "docs/note.md", text, guard=REPO / "scripts/pii_guard.py"))


def test_explicit_denylist_content_paths_lines_and_no_value(privacy_scanner, tmp_path):
    deny = tmp_path / "list.txt"
    deny.write_text("# comment\nfictional literal\n1234\nan\n", encoding="utf-8")
    loaded = privacy_scanner.load_denylist(tmp_path, deny)
    assert loaded.match("FICTIONAL LITERAL\n1234\nan", line_numbers=True) == [
        "denylist line 2:1", "denylist line 3:2", "denylist line 4:3"]
    assert not loaded.match("x1234y 12345 banana")
    assert not loaded.match("comment")
    findings = privacy_scanner.scan_item("docs/fictional literal.md", "nothing\nFICTIONAL LITERAL",
                                         denylist=loaded)
    assert any("denylist line 2:2" in f.reason for f in findings)
    assert any("denylist line 2 (path)" in f.reason for f in findings)
    assert all("fictional literal" not in f.reason.lower() for f in findings)


def test_generic_corporate_alias_in_filename_is_redacted(privacy_scanner):
    findings = privacy_scanner.scan_item("docs/Users/" + "fictionalalias/file.md", "")
    assert any("corporate alias in path" in f.reason for f in findings)
    assert all("fictionalalias" not in f.render() for f in findings)


@pytest.mark.parametrize("kind", ["missing", "empty", "unreadable", "invalid"])
@pytest.mark.parametrize("require", [False, True])
def test_local_denylist_states(privacy_scanner, tmp_path, kind, require, monkeypatch):
    path = tmp_path / "list.txt"
    if kind == "empty":
        path.write_text("# comments only\n\n", encoding="utf-8")
    if kind == "invalid":
        path.write_bytes(b"\xff")
    if kind == "unreadable":
        path.mkdir()
    monkeypatch.setattr(privacy_scanner, "ARTHA_DIR", tmp_path)
    if kind in ("missing", "empty"):
        if kind == "missing":
            with pytest.raises(privacy_scanner.ScannerError):
                privacy_scanner.denylist_status(tmp_path, path)
        else:
            assert privacy_scanner.denylist_status(tmp_path, path)
        monkeypatch.setattr(privacy_scanner, "scan_tracked", lambda *args, **kwargs: [])
        assert privacy_scanner.main(["--tracked", "--denylist", str(path)] +
                                    (["--require-denylist"] if require else [])) == (1 if require or kind == "missing" else 0)
    else:
        with pytest.raises(privacy_scanner.ScannerError):
            privacy_scanner.load_denylist(tmp_path, path)


def test_default_denylist_is_repo_local_not_environment(privacy_scanner, tmp_path, monkeypatch):
    (tmp_path / "config").mkdir()
    (tmp_path / "config/privacy_denylist.local.txt").write_text("local fictional\n", encoding="utf-8")
    (tmp_path / "environment.txt").write_text("environment fictional\n", encoding="utf-8")
    monkeypatch.setenv("ARTHA_LOCAL_DIR", str(tmp_path))
    assert privacy_scanner.load_denylist(tmp_path).match("local fictional")
    assert not privacy_scanner.load_denylist(tmp_path).match("environment fictional")


def test_commit_message_and_history_denylist_hits(sandbox, tmp_path, privacy_scanner):
    deny = tmp_path / "list.txt"
    deny.write_text("Fictional Commit\n", encoding="utf-8")
    sandbox.git("add", "-A")
    sandbox.git("-c", "core.hooksPath=.git/disabled-hooks", "commit", "-qm", "Fictional Commit")
    findings = privacy_scanner.scan_range(sandbox.root, ["HEAD"], denylist_path=deny,
                                         binary=sandbox.extra_env["ARTHA_GITLEAKS"])
    assert any(f.where and "commit message" in f.path and "denylist line 1:1" in f.reason for f in findings)
    assert all("Fictional Commit" not in f.render() for f in findings)


def test_history_denylist_finds_old_content_and_path(sandbox, tmp_path, privacy_scanner):
    deny = tmp_path / "list.txt"
    deny.write_text("Fictional History\nFictional Path\n", encoding="utf-8")
    sandbox.write("docs/Fictional Path.md", "Fictional History\n")
    sandbox.git("add", "-A")
    sandbox.git("-c", "core.hooksPath=.git/disabled-hooks", "commit", "-qm", "old")
    sandbox.git("rm", "docs/Fictional Path.md")
    sandbox.git("-c", "core.hooksPath=.git/disabled-hooks", "commit", "-qm", "clean")
    findings = privacy_scanner.scan_range(sandbox.root, ["HEAD"], denylist_path=deny,
                                         binary=sandbox.extra_env["ARTHA_GITLEAKS"])
    assert any("denylist line 1:1" in f.reason and f.where for f in findings)
    assert any("denylist line 2 (path)" in f.reason and f.where for f in findings)
    assert all("Fictional History" not in f.render() for f in findings)


def test_hooks_refuse_missing_local_denylist_and_use_it_when_present(sandbox):
    shutil.copy(REPO / ".gitignore", sandbox.root / ".gitignore")
    deny = sandbox.root / "config/privacy_denylist.local.txt"
    deny.unlink()
    result = sandbox.commit("clean", check=False)
    assert result.returncode != 0
    assert "fail closed" in out(result)
    deny.parent.mkdir(parents=True, exist_ok=True)
    deny.write_text("Fictional Hook\n", encoding="utf-8")
    sandbox.write("docs/note.md", "Fictional Hook\n")
    result = sandbox.commit("blocked", check=False)
    assert result.returncode != 0
    assert "denylist line 1:1" in out(result)
    assert "Fictional Hook" not in out(result)


def test_history_includes_head_when_main_is_older(sandbox, tmp_path, monkeypatch, privacy_scanner):
    sandbox.git("add", "-A")
    sandbox.git("-c", "core.hooksPath=.git/disabled-hooks", "commit", "-qm", "base")
    sandbox.git("checkout", "-qb", "feature")
    sandbox.git("-c", "core.hooksPath=.git/disabled-hooks", "commit", "--allow-empty", "-qm",
                "Fictional Branch")
    deny = tmp_path / "list.txt"
    deny.write_text("Fictional Branch\n", encoding="utf-8")
    monkeypatch.setattr(privacy_scanner, "ARTHA_DIR", sandbox.root)
    monkeypatch.setattr(privacy_scanner, "run_gitleaks", lambda *args, **kwargs: [])
    assert privacy_scanner.main(["--history", "--denylist", str(deny)]) == 1


def test_ci_tracked_shard_cli_parses_and_runs(sandbox):
    import yaml
    workflow = yaml.safe_load((REPO / ".github/workflows/pii-check.yml").read_text())
    steps = next(iter(workflow["jobs"].values()))["steps"]
    command = next(step["run"] for step in steps if "--tracked" in step.get("run", ""))
    assert "--shard" in command
    (sandbox.root / "config/privacy_denylist.local.txt").unlink()
    sandbox.git("add", "-A")
    sandbox.git("-c", "core.hooksPath=.git/disabled-hooks", "commit", "-qm", "base")
    result = subprocess.run([sys.executable, ".githooks/privacy_scan.py", "--tracked", "--shard", "1/3"],
                            cwd=sandbox.root, env=_env(sandbox.extra_env), capture_output=True,
                            text=True, encoding="utf-8")
    assert result.returncode == 0, out(result)
    assert "Only generic rules ran" in out(result)


def test_denylist_options_can_precede_scan_mode(privacy_scanner, tmp_path, monkeypatch):
    monkeypatch.setattr(privacy_scanner, "ARTHA_DIR", tmp_path)
    monkeypatch.setattr(privacy_scanner, "scan_tracked", lambda *args, **kwargs: [])
    path = tmp_path / "list.txt"
    assert privacy_scanner.main(["--denylist", str(path), "--require-denylist", "--tracked"]) == 1


@pytest.mark.parametrize("mode", ["staged", "range"])
def test_type_change_scanned(sandbox, tmp_path, privacy_scanner, mode):
    sandbox.write("docs/type", "safe\n")
    sandbox.git("add", "-A")
    sandbox.git("-c", "core.hooksPath=.git/disabled-hooks", "commit", "-qm", "base")
    sandbox.write("docs/target", "Fictional Type\n")
    blob = sandbox.git("hash-object", "-w", "docs/target").stdout.strip()
    sandbox.git("update-index", "--cacheinfo", f"120000,{blob},docs/type")
    if mode == "range":
        sandbox.git("-c", "core.hooksPath=.git/disabled-hooks", "commit", "-qm", "type")
    deny = tmp_path / "deny.txt"
    deny.write_text("Fictional Type\n", encoding="utf-8")
    findings = (privacy_scanner.scan_staged(sandbox.root, denylist_path=deny,
                                            binary=sandbox.extra_env["ARTHA_GITLEAKS"]) if mode == "staged"
                else privacy_scanner.scan_range(sandbox.root, ["HEAD~1..HEAD"], denylist_path=deny,
                                                binary=sandbox.extra_env["ARTHA_GITLEAKS"]))
    assert any("denylist line 1" in f.reason and f.path == "docs/type" for f in findings)


@pytest.mark.parametrize("encoding", ["utf-8", "utf-16-le", "utf-16-be"])
def test_raw_binary_and_compressed_denylist(privacy_scanner, encoding):
    deny = privacy_scanner.Denylist()
    deny.add("listed", "Fictional Binary")
    raw = b"\x89\x00" + "Fictional Binary".encode(encoding) + b"\x00"
    for path in ("docs/blob.bin", "docs/blob.png", "docs/blob.gz"):
        findings = privacy_scanner.scan_item(path, raw, denylist=deny)
        assert any("denylist line 1" in f.reason for f in findings), path
        assert not any("invalid UTF-8" in f.reason for f in findings)
    assert privacy_scanner.raw_only("docs/blob.gz", raw)


def test_denylist_bom_crlf_hash_escape_and_malformed(privacy_scanner, tmp_path):
    path = tmp_path / "deny.txt"
    path.write_bytes(b"\xef\xbb\xbf# comment\r\n\\#FictionalHash\r\nFictional Duplicate\r\nFictional Duplicate\r\n")
    deny = privacy_scanner.load_denylist(tmp_path, path)
    assert deny.match("#FictionalHash") == ["denylist line 2"]
    assert deny.match("Fictional Duplicate") == ["denylist line 3", "denylist line 4"]
    path.write_bytes(b"# comment\r\nbad\\escape\r\n")
    with pytest.raises(privacy_scanner.ScannerError, match="line 2"):
        privacy_scanner.load_denylist(tmp_path, path)


def test_denylist_normalization_and_boundaries(privacy_scanner):
    deny = privacy_scanner.Denylist()
    deny.add("listed", "Fictional-Name")
    deny.add("listed", "ab")
    deny.add("listed", "1234")
    assert deny.match("prefixFictional.NameSuffix") == ["denylist line 1"]
    assert deny.match("Ｆｉｃｔｉｏｎａｌ＿Ｎａｍｅ") == ["denylist line 1"]
    assert deny.match("x_ab_y") == ["denylist line 2"]
    assert not deny.match("xaby")
    assert not deny.match("x1234y")
    assert deny.match("_1234_") == ["denylist line 3"]


def test_long_denylist_values_need_one_token_edge(privacy_scanner):
    deny = privacy_scanner.Denylist()
    deny.add("listed", "contoso")
    deny.add("listed", "cdefg")
    for text in ("contosoTools", "myContoso", "contosos", "contoso_x", "xcontoso-y",
                 "xcontoso9", "9contosox", "xcontosoy contosoTools"):
        assert deny.match(text) == ["denylist line 1"], text
    assert not deny.match("xcontosoy")
    assert not deny.match("abcDefgh")
    assert deny.matches("xcontosoy\ncontosoTools") == [("denylist line 1", 2)]


def test_commit_and_tag_metadata_checked(sandbox, tmp_path, privacy_scanner):
    deny = tmp_path / "deny.txt"
    deny.write_text("Fictional Author\nFictional Committer\nFictional Tagger\n"
                    "Fictional Tag\nFictional Annotation\n", encoding="utf-8")
    sandbox.git("add", "-A")
    sandbox.git("-c", "core.hooksPath=.git/disabled-hooks", "commit", "-qm", "base")
    sandbox.git("-c", "core.hooksPath=.git/disabled-hooks", "-c", "user.name=Fictional Author",
                "-c", "user.email=author@example.invalid", "commit", "--allow-empty", "--author",
                "Fictional Author <author@example.invalid>", "-qm", "meta")
    sandbox.extra_env["GIT_COMMITTER_NAME"] = "Fictional Committer"
    sandbox.extra_env["GIT_COMMITTER_EMAIL"] = "committer@example.invalid"
    sandbox.git("-c", "core.hooksPath=.git/disabled-hooks", "-c", "user.name=Fictional Committer",
                "-c", "user.email=committer@example.invalid", "commit", "--allow-empty", "-qm", "next")
    sandbox.extra_env.pop("GIT_COMMITTER_NAME")
    sandbox.extra_env.pop("GIT_COMMITTER_EMAIL")
    sandbox.extra_env["GIT_COMMITTER_NAME"] = "Fictional Tagger"
    sandbox.extra_env["GIT_COMMITTER_EMAIL"] = "tagger@example.invalid"
    sandbox.git("-c", "user.name=Fictional Tagger", "-c", "user.email=tagger@example.invalid",
                "tag", "-a", "Fictional-Tag", "-m", "Fictional Annotation")
    findings = privacy_scanner.scan_range(sandbox.root, ["HEAD"], denylist_path=deny,
                                         binary=sandbox.extra_env["ARTHA_GITLEAKS"])
    assert any("author" in f.path and "denylist line 1" in f.reason for f in findings)
    assert any("committer" in f.path and "denylist line 2" in f.reason for f in findings)
    tag_findings = privacy_scanner.scan_tags(sandbox.root, denylist_path=deny)
    assert any("tagger" in f.path and "denylist line 3" in f.reason for f in tag_findings)
    assert any("tag name" in f.path and "denylist line 4" in f.reason for f in tag_findings)
    assert any("tag message" in f.path and "denylist line 5" in f.reason for f in tag_findings)


def test_history_refs_and_unpushed_origin_main(sandbox, tmp_path, monkeypatch, privacy_scanner):
    sandbox.git("add", "-A")
    sandbox.git("-c", "core.hooksPath=.git/disabled-hooks", "commit", "-qm", "base")
    base = sandbox.git("rev-parse", "HEAD").stdout.strip()
    sandbox.git("checkout", "-qb", "feature")
    sandbox.git("-c", "core.hooksPath=.git/disabled-hooks", "commit", "--allow-empty", "-qm", "feature")
    sandbox.git("update-ref", "refs/remotes/origin/main", base)
    assert privacy_scanner.history_refs(sandbox.root) == ["refs/heads/feature", "refs/heads/main"]
    assert privacy_scanner.unpushed_args(sandbox.root) == ["HEAD", "--not", "refs/remotes/origin/main"]
    sandbox.git("update-ref", "-d", "refs/remotes/origin/main")
    assert privacy_scanner.unpushed_args(sandbox.root) == ["HEAD", "--not", "HEAD"]
    sandbox.git("update-ref", "refs/copilot/checkpoint", "HEAD")
    sandbox.git("update-ref", "refs/codex/checkpoint", "HEAD")
    assert not any("copilot" in ref or "codex" in ref for ref in privacy_scanner.history_refs(sandbox.root))


def test_errors_never_print_path_or_exception(sandbox, monkeypatch, privacy_scanner):
    sandbox.write("docs/PRIVATE_PATH.md", "safe\n")
    sandbox.git("add", "docs/PRIVATE_PATH.md")
    target = sandbox.git("hash-object", "docs/PRIVATE_PATH.md").stdout.strip()
    original = privacy_scanner.GitBatch.read
    def fail(self, sha):
        if sha == target:
            raise privacy_scanner.ScannerError("PRIVATE_EXCEPTION", sha)
        return original(self, sha)
    monkeypatch.setattr(privacy_scanner.GitBatch, "read", fail)
    findings = privacy_scanner.scan_staged(sandbox.root)
    assert findings and "PRIVATE_PATH" not in findings[0].render()
    assert "PRIVATE_EXCEPTION" not in findings[0].render()
    assert "fail closed" in findings[0].reason
    assert findings[0].where == target


def test_blob_cache_scans_same_blob_once(sandbox, monkeypatch, privacy_scanner):
    sandbox.write("docs/a.md", "same\n")
    sandbox.write("docs/b.md", "same\n")
    sandbox.git("add", "-A")
    sandbox.git("-c", "core.hooksPath=.git/disabled-hooks", "commit", "-qm", "base")
    calls = []
    original = privacy_scanner.scan_item
    def counted(rel, content, *args, **kwargs):
        calls.append(rel)
        return original(rel, content, *args, **kwargs)
    monkeypatch.setattr(privacy_scanner, "scan_item", counted)
    privacy_scanner.scan_range(sandbox.root, ["HEAD"], binary=sandbox.extra_env["ARTHA_GITLEAKS"])
    assert calls.count("docs/a.md") + calls.count("docs/b.md") == 1


def test_tracked_batches_gitleaks_and_maps_lines(sandbox, monkeypatch, privacy_scanner):
    for i in range(20):
        sandbox.write(f"docs/f{i}.md", f"safe {i}\n")
    sandbox.git("add", "-A")
    calls = []
    original = subprocess.run
    def scanner(args, **kwargs):
        calls.append(kwargs.get("input"))
        data = kwargs["input"]
        target = data.index(b"safe 12\n") + 1
        line = data[:target].count(b"\n") + 1
        assert line > 1, (line, data[:80])
        return subprocess.CompletedProcess(args, 1,
            ('[{"File":"stdin","RuleID":"canary","StartLine":%d}]' % line).encode(), b"")
    monkeypatch.setattr(privacy_scanner.subprocess, "run", lambda args, **kwargs:
                        scanner(args, **kwargs) if args[0] == sandbox.extra_env["ARTHA_GITLEAKS"]
                        else original(args, **kwargs))
    monkeypatch.setenv("ARTHA_GITLEAKS", sandbox.extra_env["ARTHA_GITLEAKS"])
    findings = privacy_scanner.scan_tracked(sandbox.root)
    assert len(calls) == 1
    assert any(f.path == "docs/f12.md" and "canary" in f.reason for f in findings)


def test_raw_only_count_is_informational(sandbox, monkeypatch, privacy_scanner):
    sandbox.write("docs/a.bin", "safe\n")
    sandbox.write("docs/b.gz", "safe\n")
    monkeypatch.setenv("ARTHA_GITLEAKS", sandbox.extra_env["ARTHA_GITLEAKS"])
    findings = privacy_scanner.scan_tracked(sandbox.root)
    assert findings.raw_only == 2


def test_precommit_ten_files_under_target(sandbox):
    for i in range(10):
        sandbox.write(f"docs/f{i}.md", f"safe {i}\n")
    sandbox.git("add", "-A")
    start = time.perf_counter()
    result = sandbox.git("commit", "-m", "synthetic ten")
    assert result.returncode == 0
    elapsed = time.perf_counter() - start
    print(f"pre-commit ten files: {elapsed:.2f}s")
    assert elapsed < 5


def test_blob_cache_key_includes_path_class(sandbox, privacy_scanner):
    sandbox.write(".githooks/privacy_scan.py", f"key={AWS_KEY}\n")
    sandbox.write("docs/scanned.md", f"key={AWS_KEY}\n")
    sandbox.git("add", "-A")
    sandbox.git("-c", "core.hooksPath=.git/disabled-hooks", "commit", "-qm", "base")
    findings = privacy_scanner.scan_range(sandbox.root, ["HEAD"],
                                         binary=sandbox.extra_env["ARTHA_GITLEAKS"])
    assert any(f.path == "docs/scanned.md" and "AWS access key" in f.reason for f in findings)


def test_replace_refs_never_change_git_reads(sandbox, privacy_scanner):
    sandbox.write("docs/secret.md", f"key={AWS_KEY}\n")
    sandbox.git("add", "-A")
    sandbox.git("-c", "core.hooksPath=.git/disabled-hooks", "commit", "-qm", "original")
    original = sandbox.git("rev-parse", "HEAD").stdout.strip()
    sandbox.write("docs/secret.md", "safe\n")
    sandbox.git("add", "-A")
    sandbox.git("-c", "core.hooksPath=.git/disabled-hooks", "commit", "-qm", "replacement")
    replacement = sandbox.git("rev-parse", "HEAD").stdout.strip()
    sandbox.git("replace", original, replacement)
    assert privacy_scanner.git_env()["GIT_NO_REPLACE_OBJECTS"] == "1"
    findings = privacy_scanner.scan_range(sandbox.root, [original], binary=sandbox.extra_env["ARTHA_GITLEAKS"])
    assert any("AWS access key" in f.reason for f in findings)


def test_path_withholding_is_central_and_never_prints_value(privacy_scanner, tmp_path):
    deny = privacy_scanner.Denylist()
    deny.add("listed", "FictionalAlias")
    findings = privacy_scanner.scan_item("docs/Users/" + "FictionalAlias/file.md", "safe\n", denylist=deny)
    assert findings
    assert all("(path withheld)" in f.render(deny) for f in findings)
    assert all("FictionalAlias" not in f.render(deny) for f in findings)


def test_overlapping_candidates_are_checked(privacy_scanner):
    deny = privacy_scanner.Denylist()
    deny.add("listed", "ababa")
    assert deny.match("xabababa") == ["denylist line 1"]
    assert deny.matches("xabababa") == [("denylist line 1", 1)]


def test_gitleaks_empty_file_with_paths_is_valid(privacy_scanner):
    report = b'[{"File":"","RuleID":"canary","StartLine":2}]'
    findings = privacy_scanner._gitleaks_findings(report, 1, paths=[(1, "docs/a.md"), (2, "docs/b.md")])
    assert findings and findings[0].path == "docs/b.md"


def test_compressed_magic_fails_but_text_mz_gif8_is_text(privacy_scanner):
    deny = privacy_scanner.Denylist()
    deny.add("listed", "Fictional Archive")
    for raw in (b"PK\x03\x04Fictional Archive", b"\x1f\x8bFictional Archive",
                b"7z\xbc\xaf\x27\x1cFictional Archive", b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1Fictional Archive"):
        findings = privacy_scanner.scan_item("docs/blob.dat", raw, denylist=deny)
        assert any("cannot be checked" in f.reason for f in findings)
        assert any("denylist line 1" in f.reason for f in findings)
    assert not privacy_scanner.raw_only("docs/a.txt", b"MZ text")
    assert not privacy_scanner.raw_only("docs/a.txt", b"GIF8 text")


def test_newline_separator_and_explicit_missing_denylist(privacy_scanner, tmp_path):
    deny = privacy_scanner.Denylist()
    deny.add("listed", "Fictional Name")
    assert deny.match("Fictional\nName") == ["denylist line 1"]
    with pytest.raises(privacy_scanner.ScannerError):
        privacy_scanner.load_denylist(tmp_path, tmp_path / "missing.txt")


def test_commit_metadata_declared_encoding_and_latin1(privacy_scanner):
    deny = privacy_scanner.Denylist()
    deny.add("listed", "Fictional Café")
    raw = b"encoding ISO-8859-1\n\nFictional Caf\xe9\n"
    assert any("denylist line 1" in f.reason for f in privacy_scanner._commit_metadata(raw, "a" * 40, deny))
    raw = b"author x\n\nFictional Caf\xe9\n"
    assert any("denylist line 1" in f.reason for f in privacy_scanner._commit_metadata(raw, "a" * 40, deny))


def _real_hooks(sandbox):
    for name in ("pre-commit", "pre-push", "commit-msg"):
        target = sandbox.root / ".githooks" / name
        shutil.copy(HOOKS / name, target)
        target.chmod(target.stat().st_mode | stat.S_IXUSR)


def _interpreter(path: Path):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(f'#!/bin/sh\nexec "{Path(sys.executable).as_posix()}" "$@"\n', encoding="utf-8")
    path.chmod(path.stat().st_mode | stat.S_IXUSR)


def test_real_hooks_choose_venv_then_python_with_failing_python3(sandbox, remote, tmp_path):
    _real_hooks(sandbox)
    home = tmp_path / "home"
    _interpreter(home / ".artha-venvs/.venv-win/Scripts/python.exe")
    stub = tmp_path / "bin"
    stub.mkdir()
    bad = stub / "python3"
    bad.write_text("#!/bin/sh\nexit 1\n", encoding="utf-8")
    bad.chmod(bad.stat().st_mode | stat.S_IXUSR)
    sandbox.extra_env["HOME"] = home.as_posix()
    sandbox.extra_env["PATH"] = str(stub) + os.pathsep + os.environ["PATH"]
    assert sandbox.commit("synthetic").returncode == 0
    assert sandbox.git("push", "origin", "main", check=False).returncode != 0


def test_real_hook_fallback_python_and_no_interpreter(sandbox, tmp_path):
    _real_hooks(sandbox)
    home = tmp_path / "empty-home"
    home.mkdir()
    stub = tmp_path / "bin"
    stub.mkdir()
    bad = stub / "python3"
    bad.write_text("#!/bin/sh\nexit 1\n", encoding="utf-8")
    bad.chmod(bad.stat().st_mode | stat.S_IXUSR)
    _interpreter(stub / "python")
    sandbox.extra_env["HOME"] = home.as_posix()
    sandbox.extra_env["PATH"] = str(stub) + os.pathsep + os.environ["PATH"]
    assert sandbox.commit("fallback").returncode == 0
    (stub / "python").unlink()
    git = Path(shutil.which("git"))
    linked_git = stub / git.name
    try:
        linked_git.symlink_to(git)
    except OSError:
        os.link(git, linked_git)
    sandbox.extra_env["PATH"] = str(stub)
    result = sandbox.git("commit", "--allow-empty", "-m", "none", check=False)
    assert result.returncode != 0
    assert "no working Python interpreter" in out(result)


def test_real_hook_skips_failing_candidate_and_uses_unix_venv(sandbox, tmp_path):
    _real_hooks(sandbox)
    home = tmp_path / "home"
    bad = home / ".artha-venvs/.venv-win/Scripts/python.exe"
    bad.parent.mkdir(parents=True)
    bad.write_text("#!/bin/sh\nexit 1\n", encoding="utf-8")
    bad.chmod(bad.stat().st_mode | stat.S_IXUSR)
    _interpreter(home / ".artha-venvs/.venv/bin/python")
    sandbox.extra_env["HOME"] = home.as_posix()
    assert sandbox.commit("unix venv").returncode == 0


def test_unexpected_scanner_error_has_no_traceback(sandbox, monkeypatch, privacy_scanner):
    sandbox.write("docs/selected.md", "safe\n")
    sandbox.git("add", "docs/selected.md")
    def fail(*args, **kwargs):
        raise RuntimeError("PRIVATE_EXCEPTION")
    monkeypatch.setattr(privacy_scanner, "scan_item", fail)
    findings = privacy_scanner.scan_staged(sandbox.root)
    assert findings and "fail closed" in findings[0].reason
    assert "PRIVATE_EXCEPTION" not in findings[0].render()


def test_gitleaks_withheld_path_has_blob_sha(sandbox, tmp_path, monkeypatch, privacy_scanner):
    sandbox.write("docs/FictionalAlias.md", "safe\n")
    deny = tmp_path / "deny.txt"
    deny.write_text("FictionalAlias\n", encoding="utf-8")
    monkeypatch.setattr(privacy_scanner, "run_gitleaks",
                        lambda *args, **kwargs: ([privacy_scanner.Finding("docs/FictionalAlias.md", "secret (canary)")]
                                                  if kwargs.get("path") == "docs/FictionalAlias.md" else []))
    findings = privacy_scanner.scan_tracked(sandbox.root, denylist_path=deny)
    secret = next(f for f in findings if "canary" in f.reason)
    assert len(secret.where) == 40
    assert "(path withheld)" in secret.render(privacy_scanner.load_denylist(sandbox.root, deny))


def test_hook_modes_are_recorded_in_git_index(tmp_path):
    if (REPO / ".git").exists():
        for name in ("pre-commit", "pre-push"):
            mode = subprocess.run(["git", "ls-files", "-s", f".githooks/{name}"], cwd=REPO,
                                  capture_output=True, text=True, check=True).stdout.split()[0]
            assert mode == "100755"
    else:
        assert (REPO / "tests/fixtures/hook_modes.txt").read_text().splitlines() == [
            "100755 .githooks/pre-commit", "100755 .githooks/pre-push", "100755 .githooks/commit-msg"]


def test_prefixed_zip_and_pdf_fail_closed(privacy_scanner):
    import io, zipfile
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        archive.writestr("safe.txt", "safe")
    for raw in (b"stub" + buffer.getvalue(), b"%PDF-1.7\nsafe"):
        assert any("cannot be checked" in f.reason for f in privacy_scanner.scan_item("docs/blob.dat", raw))


def test_commit_whole_object_declared_encoding_and_unknown_encoding(privacy_scanner):
    deny = privacy_scanner.Denylist()
    deny.add("listed", "Fictional Header")
    deny.add("listed", "Fictional CafÃ©")
    raw = b"encoding ISO-8859-1\nx-fictional Fictional Header\nmergetag Fictional Header\n\nFictional Caf\xc3\xa9"
    findings = privacy_scanner._commit_metadata(raw, "a" * 40, deny)
    assert any("denylist line 1" in f.reason for f in findings)
    assert any("denylist line 2" in f.reason for f in findings)
    with pytest.raises(privacy_scanner.ScannerError, match="unknown"):
        privacy_scanner._commit_metadata(b"encoding fictional-codec\n\nsafe", "a" * 40, deny)


def test_renderer_explicit_label_type(privacy_scanner):
    deny = privacy_scanner.Denylist()
    deny.add("listed", "FictionalLabel")
    assert "(FictionalLabel)" in privacy_scanner.Finding("(FictionalLabel)", "safe", label=True).render(deny)
    assert "(path withheld)" in privacy_scanner.Finding("(FictionalLabel)", "safe").render(deny)


def test_format_characters_and_accepted_separators(privacy_scanner):
    deny = privacy_scanner.Denylist()
    deny.add("listed", "Fictional\u00adName")
    deny.add("listed", "Fictional Name")
    assert deny.match("FictionalName")
    assert deny.match("Fictional\u200bName")
    assert deny.match("docs/Fictional/Name.md")
    assert deny.match("Fictional\n> Name")


def test_tracked_shard_partitions_exhaustively_and_rejects_bad_spec(sandbox, monkeypatch, privacy_scanner):
    privacy_scan = privacy_scanner
    monkeypatch.setattr(privacy_scan, "denylist_for", lambda repo, path=None: privacy_scan.Denylist())
    monkeypatch.setenv("ARTHA_GITLEAKS", sandbox.extra_env["ARTHA_GITLEAKS"])
    for idx in range(5):
        sandbox.write(f"scripts/f{idx}.py", f"VALUE_{idx} = {idx}\n")
    seen: list[bytes] = []
    original = subprocess.run

    def capture(args, **kwargs):
        seen.append(kwargs["input"])
        return subprocess.CompletedProcess(args, 0, b"[]", b"")

    monkeypatch.setattr(privacy_scan.subprocess, "run", lambda args, **kwargs:
                        capture(args, **kwargs) if args[0] == sandbox.extra_env["ARTHA_GITLEAKS"]
                        else original(args, **kwargs))
    all_expected = sorted((sandbox.root / rel).read_bytes()
                          for rel in sandbox.git("ls-files", "-co", "--exclude-standard", "-z").stdout.split("\0")
                          if rel and rel != "scripts/pii_guard.py")
    assert privacy_scan.scan_tracked(sandbox.root, guard=sandbox.root / "scripts/pii_guard.py", shard=(1, 2)) == []
    part1 = len(seen)
    assert privacy_scan.scan_tracked(sandbox.root, guard=sandbox.root / "scripts/pii_guard.py", shard=(2, 2)) == []
    assert part1 > 0 and len(seen) > part1
    assert sorted(seen) == all_expected
    with pytest.raises(ValueError, match="shard bounds"):
        privacy_scan._parse_shard("0/2")
    with pytest.raises(ValueError, match="shard bounds"):
        privacy_scan._parse_shard("3/2")
    with pytest.raises(ValueError, match="shard spec"):
        privacy_scan._parse_shard("bad")


def test_inprocess_pii_guard_matches_doc_scan_contract(privacy_scanner):
    assert privacy_scanner.check_pii_guard("ITIN on file: 900-70-0000", privacy_scanner.PII_GUARD) == "ITIN"
    assert privacy_scanner.check_pii_guard("Appointment for John Smith in documentation", privacy_scanner.PII_GUARD) is None
