"""WP-00: the suite must run against a clean copy of the checkout, never live data."""
from __future__ import annotations

import importlib.util
import os
import stat
import subprocess
import sys
import xml.etree.ElementTree as ET
from pathlib import Path
from types import SimpleNamespace

import pytest

REPO = Path(__file__).resolve().parents[2]


def _load(name: str, path: Path):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


runner = _load("run_tests_isolated", REPO / "tools" / "run_tests_isolated.py")
sys.path.insert(0, str(REPO / "tests"))
import _isolation as iso  # noqa: E402


def test_blocked_computer_refuses_before_any_copy_or_process(tmp_path, monkeypatch, capsys):
    block = tmp_path / "tests-not-allowed-here"
    block.touch()
    monkeypatch.setattr(runner, "TESTS_BLOCKED", block)
    monkeypatch.setattr(runner, "build_workspace", lambda *_a, **_k: pytest.fail("copied files"))
    monkeypatch.setattr(runner.subprocess, "run", lambda *_a, **_k: pytest.fail("started a process"))
    assert runner.main(["tests/unit", "-n", "4"]) == 3
    assert "blocked on this computer" in capsys.readouterr().err


def _git_env():
    env = dict(os.environ)
    clt = Path("/Library/Developer/CommandLineTools")
    if sys.platform == "darwin" and clt.is_dir():
        env["DEVELOPER_DIR"] = str(clt)
    env.update(GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_SYSTEM=os.devnull,
               GIT_AUTHOR_NAME="t", GIT_AUTHOR_EMAIL="t@example.invalid",
               GIT_COMMITTER_NAME="t", GIT_COMMITTER_EMAIL="t@example.invalid")
    return env


@pytest.fixture
def checkout(tmp_path):
    root = tmp_path / "checkout"
    root.mkdir()
    env = _git_env()

    def git(*a):
        subprocess.run(["git", *a], cwd=root, check=True, capture_output=True, env=env)

    git("init", "-q", "-b", "main")
    (root / ".gitignore").write_text(
        "state/*.md\nconfig/user_profile.yaml\nconfig/artha_config.yaml\n"
        "config/user_context.yaml\nconfig/connectors.yaml\nconfig/reflect-protocol.md\n"
        "config/work_connector_policy.yaml\nconfig/kb_service_scope.yaml\ntests/work/\n"
    )
    (root / "scripts").mkdir()
    (root / "scripts" / "tracked.py").write_text("X = 1\n")
    (root / "state").mkdir()
    (root / "state" / "templates").mkdir()
    (root / "state" / "templates" / "t.md").write_text("template\n")
    (root / "templates" / "state").mkdir(parents=True)
    (root / "templates" / "state" / "public.md").write_text("public template\n")
    git("add", "-A")
    git("-c", "commit.gpgsign=false", "commit", "-q", "-m", "init")
    (root / "scripts" / "new_untracked.py").write_text("Y = 2\n")          # visible to CI after add
    (root / "state" / "finance.md").write_text("PERSONAL\n")                # ignored
    (root / "config").mkdir()
    (root / "config" / "user_profile.yaml").write_text("name: X\n")        # ignored
    (root / "scripts" / "tracked.py").write_text("X = 99\n")                # modified, tracked
    return root


def test_workspace_has_working_tree_content_but_no_ignored_files(checkout, tmp_path):
    dest = tmp_path / "ws"
    procedure = checkout / "state" / "learned_procedures" / "synthetic.md"
    procedure.parent.mkdir(parents=True)
    procedure.write_text("synthetic procedure\n")
    runner.build_workspace(checkout, dest, env=_git_env())
    assert (dest / "scripts" / "tracked.py").read_text() == "X = 99\n"
    assert (dest / "scripts" / "new_untracked.py").exists()
    assert (dest / "state" / "templates" / "t.md").exists()
    assert (dest / "state" / "learned_procedures" / "synthetic.md").exists()
    assert (dest / "templates" / "state" / "public.md").read_text() == "public template\n"
    assert not (dest / "state" / "finance.md").exists()
    assert not (dest / "config" / "user_profile.yaml").exists()
    assert (dest / runner.MARKER).exists()
    for name in ("state", "state/career", "briefings", "briefings/career", "tmp", "backups"):
        assert (dest / name).is_dir()


def test_local_work_overlay_excludes_owner_config_and_keeps_reviewed_work_inputs(checkout, tmp_path):
    owner = ("user_profile.yaml", "artha_config.yaml", "user_context.yaml", "connectors.yaml")
    for name in owner:
        (checkout / "config" / name).write_text("SYNTHETIC_OWNER_SENTINEL: true\n")
    (checkout / "config" / "reflect-protocol.md").write_text("synthetic work overlay\n")
    (checkout / "config" / "work_connector_policy.yaml").write_text("synthetic: true\n")
    (checkout / "config" / "kb_service_scope.yaml").write_text("synthetic: true\n")
    (checkout / "tests" / "work").mkdir(parents=True)
    (checkout / "tests" / "work" / "synthetic.py").write_text("X = 1\n")
    dest = tmp_path / "ws"

    runner.build_workspace(checkout, dest, env=_git_env())
    assert all(not (dest / "config" / name).exists() for name in owner)
    assert runner._copy_local_work_overlay(checkout, dest) == 4
    assert all(not (dest / "config" / name).exists() for name in owner)
    assert (dest / "config" / "reflect-protocol.md").read_text() == "synthetic work overlay\n"
    assert (dest / "config" / "work_connector_policy.yaml").read_text() == "synthetic: true\n"
    assert (dest / "config" / "kb_service_scope.yaml").read_text() == "synthetic: true\n"
    assert (dest / "tests" / "work" / "synthetic.py").read_text() == "X = 1\n"


def test_synthetic_only_workspace_excludes_live_state_files(checkout, tmp_path):
    procedure = checkout / "state" / "learned_procedures" / "synthetic.md"
    procedure.parent.mkdir(parents=True)
    procedure.write_text("SYNTHETIC_PROCEDURE_CANARY\n")
    nested = checkout / "state" / "nested" / "synthetic.txt"
    nested.parent.mkdir(parents=True)
    nested.write_text("SYNTHETIC_STATE_CANARY\n")
    dest = tmp_path / "ws"

    runner.build_workspace(checkout, dest, env=_git_env(), synthetic_only=True)

    assert (dest / "state").is_dir()
    assert (dest / "state" / "templates" / "t.md").read_text() == "template\n"
    assert (dest / "templates" / "state" / "public.md").read_text() == "public template\n"
    assert not (dest / "state" / "learned_procedures" / "synthetic.md").exists()
    assert not (dest / "state" / "nested").exists()
    assert (dest / "scripts" / "tracked.py").read_text() == "X = 99\n"


def test_synthetic_only_keeps_templates_and_state_keep_file(checkout, tmp_path):
    template = checkout / "state" / "templates" / "example.md"
    template.write_text("synthetic template\n")
    keep = checkout / "state" / ".gitkeep"
    keep.write_text("")
    dest = tmp_path / "ws"

    runner.build_workspace(checkout, dest, env=_git_env(), synthetic_only=True)

    assert (dest / "state" / "templates" / "example.md").read_text() == "synthetic template\n"
    assert (dest / "state" / ".gitkeep").exists()


def test_public_template_wins_over_legacy_copy(checkout, tmp_path):
    (checkout / "templates" / "state" / "t.md").write_text("public wins\n")
    dest = tmp_path / "ws"
    runner.build_workspace(checkout, dest, env=_git_env(), synthetic_only=True)
    assert (dest / "templates" / "state" / "t.md").read_text() == "public wins\n"
    assert not (dest / "state" / "templates" / "t.md").exists()


def test_synthetic_only_excludes_normalized_case_insensitive_state_paths(checkout, tmp_path, monkeypatch):
    state = checkout / "state"
    state.mkdir(exist_ok=True)
    (state / "finance.md").write_text("SYNTHETIC_STATE_CANARY\n")
    (state / "nested.txt").write_text("SYNTHETIC_STATE_ALIAS_CANARY\n")
    aliases = [
        "STATE/finance.md",
        "./State/finance.md",
        "nested/../state/nested.txt",
        r".\STATE\nested.txt",
    ]
    monkeypatch.setattr(runner, "_git_files", lambda *_args: [*aliases, "scripts/tracked.py"])
    checked_sources = []
    original_lstat = Path.lstat

    def track_source_check(path):
        if checkout in path.parents and path not in (checkout, checkout / "scripts"):
            checked_sources.append(path)
        return original_lstat(path)

    monkeypatch.setattr(Path, "lstat", track_source_check)
    dest = tmp_path / "ws"

    runner.build_workspace(checkout, dest, env=_git_env(), synthetic_only=True)

    assert checked_sources == [checkout / "scripts" / "tracked.py"]
    assert not [path for path in (dest / "state").rglob("*") if path.is_file()]
    assert (dest / "scripts" / "tracked.py").read_text() == "X = 99\n"


@pytest.mark.parametrize(("path", "expected"), [
    (r"C:\state\finance.md", None),
    ("/state/finance.md", None),
    ("../state/finance.md", None),
    ("folder/...", ("folder",)),
    ("folder/..  ", ()),
    ("folder/.. /..  ", None),
    ("folder/.. ./state/finance.md", ("state", "finance.md")),
    (".. ./state/finance.md", None),
])
def test_synthetic_path_parts_normalize_roots_and_traversal(path, expected):
    assert runner._synthetic_path_parts(path) == expected


def test_synthetic_only_rejects_windows_dot_space_alias_of_state(checkout, monkeypatch):
    monkeypatch.setattr(runner, "_git_files", lambda *_args: ["scripts/.. ./state/finance.md"])

    assert not runner._wanted("scripts/.. ./state/finance.md", synthetic_only=True)


def test_synthetic_only_skips_missing_source_leaf(checkout, tmp_path, monkeypatch):
    monkeypatch.setattr(runner, "_git_files", lambda *_args: ["scripts/missing.py"])
    dest = tmp_path / "ws"

    copied = runner.build_workspace(checkout, dest, env=_git_env(), synthetic_only=True)

    assert copied == 0
    assert not (dest / "scripts" / "missing.py").exists()


def test_synthetic_only_rejects_source_symlink_before_copy(checkout, tmp_path, monkeypatch):
    source = checkout / "scripts" / "linked.py"
    source.write_text("SYNTHETIC_LINK_TARGET\n")
    monkeypatch.setattr(runner, "_git_files", lambda *_args: ["scripts/linked.py"])
    original_lstat = Path.lstat

    def linked_source_lstat(path):
        if path == source:
            return SimpleNamespace(st_mode=stat.S_IFLNK, st_file_attributes=0)
        return original_lstat(path)

    monkeypatch.setattr(Path, "lstat", linked_source_lstat)
    dest = tmp_path / "ws"

    with pytest.raises(ValueError, match="linked path refused"):
        runner.build_workspace(checkout, dest, env=_git_env(), synthetic_only=True)

    assert not (dest / "scripts" / "linked.py").exists()


def test_synthetic_only_rejects_real_file_symlink_to_state(checkout, tmp_path):
    source = checkout / "scripts" / "linked.py"
    target = checkout / "state" / "finance.md"
    try:
        source.symlink_to(target)
    except (NotImplementedError, OSError) as exc:
        pytest.skip(f"OS file symlinks unavailable: {type(exc).__name__}")
    assert "scripts/linked.py" in runner._git_files(checkout, _git_env())
    dest = tmp_path / "ws"

    with pytest.raises(ValueError, match="linked path refused"):
        runner.build_workspace(checkout, dest, env=_git_env(), synthetic_only=True)

    assert not (dest / "scripts" / "linked.py").exists()


@pytest.mark.skipif(os.name != "nt", reason="Windows junctions are platform-specific")
def test_synthetic_only_rejects_real_junction_to_state(checkout, tmp_path, monkeypatch):
    junction = checkout / "scripts" / "linked_state"
    env = _git_env()
    env.update(ARTHA_TEST_JUNCTION=str(junction), ARTHA_TEST_JUNCTION_TARGET=str(checkout / "state"))
    try:
        subprocess.run(
            ["powershell.exe", "-NoProfile", "-NonInteractive", "-Command",
             "New-Item -ItemType Junction -Path $env:ARTHA_TEST_JUNCTION "
             "-Target $env:ARTHA_TEST_JUNCTION_TARGET | Out-Null"],
            env=env, capture_output=True, check=True, timeout=30,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        pytest.skip(f"OS junctions unavailable: {type(exc).__name__}")
    monkeypatch.setattr(runner, "_git_files", lambda *_args: ["scripts/linked_state/finance.md"])
    dest = tmp_path / "ws"

    with pytest.raises(ValueError, match="linked path refused"):
        runner.build_workspace(checkout, dest, env=env, synthetic_only=True)

    assert not (dest / "scripts" / "linked_state" / "finance.md").exists()


def test_workspace_never_contains_git_dir(checkout, tmp_path):
    dest = tmp_path / "ws"
    runner.build_workspace(checkout, dest, env=_git_env())
    assert not (dest / ".git").exists()


@pytest.mark.parametrize("source_args", [["--cov=scripts/catchup_core"],
                                        ["--cov=scripts/catchup_core", "--cov=other"]])
def test_isolated_xml_matches_changed_lines_after_cleanup(tmp_path, source_args):
    pytest.importorskip("pytest_cov")
    pytest.importorskip("diff_cover")
    root = tmp_path / "origin with spaces"
    core = root / "scripts/catchup_core"
    core.mkdir(parents=True)
    (root / "other").mkdir()
    (root / "other/__init__.py").write_text("OTHER = 1\n")
    (core / "__init__.py").write_text("")
    (core / "changed.py").write_text("def unused():\n    return 1\n")
    sample = root / "test_sample.py"
    sample.write_text("def test_sample():\n    assert True\n")
    (root / "pyproject.toml").write_text(
        '[tool.coverage.run]\nbranch = true\nsource = ["scripts/catchup_core"]\n')
    (root / "tools").mkdir()
    shutil_source = REPO / "tools/run_tests_isolated.py"
    (root / "tools/run_tests_isolated.py").write_bytes(shutil_source.read_bytes())
    env = _git_env()
    for args in (["init", "-q", "-b", "main"], ["add", "."],
                 ["-c", "core.hooksPath=.git/no-hooks", "-c", "commit.gpgsign=false",
                  "commit", "-qm", "base"], ["update-ref", "refs/remotes/origin/main", "HEAD"]):
        subprocess.run(["git", *args], cwd=root, check=True, capture_output=True, env=env)
    (core / "changed.py").write_text("def unused():\n    return 2\n")
    report = tmp_path / "export with spaces.xml"
    result = subprocess.run(
        [sys.executable, str(root / "tools/run_tests_isolated.py"), sample.name, "-q",
         *source_args, "--cov-report=xml:" + str(report)],
        cwd=root, env=env, capture_output=True, text=True, timeout=120,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    result = subprocess.run(
        [sys.executable, "-m", "diff_cover.diff_cover_tool", str(report),
         "--compare-branch=origin/main", "--include=scripts/catchup_core/*", "--fail-under=85"],
        cwd=root, env=env, capture_output=True, text=True, timeout=30,
    )
    assert result.returncode == 1, result.stdout + result.stderr
    assert "scripts/catchup_core/changed.py" in result.stdout + result.stderr
    assert "No lines with coverage information" not in result.stdout + result.stderr


@pytest.mark.parametrize("source_style", ["native_absolute", "windows_absolute", "relative"])
def test_xml_normalization_changes_only_sources(tmp_path, source_style):
    from pathlib import PureWindowsPath

    checkout_path = (Path(r"C:\deleted\checkout with spaces") if source_style == "windows_absolute"
                     else tmp_path / "deleted checkout")
    sources = ["scripts/catchup_core", "other"]
    if source_style == "windows_absolute":
        sources = [str(PureWindowsPath(str(checkout_path)) / source) for source in sources]
    elif source_style == "native_absolute":
        sources = [str(checkout_path / source) for source in sources]
    report = tmp_path / "report.xml"
    root = ET.Element("coverage", {"line-rate": "0.5", "branch-rate": "0.25"})
    source_nodes = ET.SubElement(root, "sources")
    for source in sources:
        ET.SubElement(source_nodes, "source").text = source
    package = ET.SubElement(ET.SubElement(root, "packages"), "package", {"name": "core"})
    ET.SubElement(package, "class", {"filename": "__init__.py", "name": "init"})
    original_packages = ET.tostring(package)
    ET.ElementTree(root).write(report)
    unrelated = tmp_path / "unrequested.xml"
    unrelated.write_bytes(report.read_bytes())
    original = unrelated.read_bytes()
    assert runner.normalize_coverage_xml(report, checkout_path, tmp_path) == 2
    normalized = ET.parse(report).getroot()
    assert [node.text for node in normalized.findall("./sources/source")] == [
        (tmp_path / "scripts/catchup_core").as_posix(), (tmp_path / "other").as_posix()]
    assert normalized.attrib == root.attrib
    assert ET.tostring(normalized.find("./packages/package")) == original_packages
    assert unrelated.read_bytes() == original


def test_windows_coverage_normalizes_short_checkout_alias(tmp_path, monkeypatch):
    from pathlib import PureWindowsPath

    class ShortCheckout:
        def __str__(self):
            return r"D:\LONGFO~1\checkout"

        def resolve(self):
            return PureWindowsPath(r"D:\longfolder\checkout")

    def native_path(*parts):
        if isinstance(parts[0], PureWindowsPath):
            return SimpleNamespace(resolve=lambda: parts[0])
        return Path(*parts)

    monkeypatch.setattr(runner, "os", SimpleNamespace(name="nt"))
    monkeypatch.setattr(runner, "Path", native_path)
    report = tmp_path / "coverage.xml"
    report.write_text(
        r"<coverage><sources><source>D:\longfolder\checkout\pkg</source></sources></coverage>",
        encoding="utf-8",
    )
    assert runner.normalize_coverage_xml(report, ShortCheckout(), tmp_path) == 1
    assert ET.parse(report).findtext("./sources/source") == (tmp_path / "pkg").as_posix()


@pytest.mark.parametrize("body,error", [
    ("not XML", ET.ParseError),
    ("<coverage/>", ValueError),
    ("<coverage><sources><source/></sources></coverage>", ValueError),
    ("<coverage><sources><source>../outside</source></sources></coverage>", ValueError),
    ("<coverage><sources><source>/outside</source></sources></coverage>", ValueError),
    ('<coverage><sources><source>C:\\checkout\\..\\outside</source></sources></coverage>', ValueError),
])
def test_xml_normalization_errors_leave_report_unchanged(tmp_path, body, error):
    report = tmp_path / "report.xml"
    report.write_text(body)
    original = report.read_bytes()
    checkout_path = Path(r"C:\checkout") if "C:" in body else tmp_path / "checkout"
    with pytest.raises(error):
        runner.normalize_coverage_xml(report, checkout_path, tmp_path)
    assert report.read_bytes() == original


def test_xml_report_options_preserve_absolute_outputs_and_ignore_other_formats(tmp_path):
    report = tmp_path / "with spaces.xml"
    checkout_path = tmp_path / "checkout"
    assert runner._xml_reports([
        "--cov-report=term-missing", "--cov-report=xml:" + str(report),
        "--cov-report", "xml:" + str(report), "--cov-report=html:other", "--cov-report=xml",
    ], checkout_path) == [report, checkout_path / "coverage.xml"]


def test_test_process_temp_paths_stay_inside_the_isolated_workspace(tmp_path):
    dest = tmp_path / "ws"
    env = runner._test_env(dest)
    test_temp = dest / ("t" if os.name == "nt" else ".pytest-tmp")
    assert test_temp.is_dir()
    assert all(Path(env[key]) == test_temp for key in ("TMP", "TEMP", "TMPDIR"))


@pytest.mark.parametrize("arguments", [
    ["tests", "--", "forwarded"],
    ["tests", "--basetemp=custom", "--", "forwarded"],
    ["tests", "--", "--basetemp=forwarded"],
])
def test_windows_basetemp_precedes_forwarding_boundary(tmp_path, monkeypatch, arguments):
    workspace = tmp_path / "isolated"
    workspace.mkdir()
    monkeypatch.setattr(runner.tempfile, "mkdtemp", lambda **_: str(workspace))
    monkeypatch.setattr(runner, "build_workspace",
                        lambda root, dest, **kwargs: dest.mkdir(parents=True, exist_ok=True) or 0)
    class WindowsOS:
        name = "nt"

        def __getattr__(self, name):
            return getattr(os, name)

    monkeypatch.setattr(runner, "os", WindowsOS())
    monkeypatch.setattr(runner, "_remove_workspace", lambda path: __import__("shutil").rmtree(path))
    seen = []
    monkeypatch.setattr(runner.subprocess, "run",
                        lambda argv, **kwargs: seen.append(argv) or SimpleNamespace(returncode=0))
    assert runner.main(arguments) == 0
    forwarded = seen[0][seen[0].index("--") + 1:]
    assert forwarded == arguments[arguments.index("--") + 1:]
    if "--basetemp=custom" in arguments:
        assert seen[0].index("--basetemp=custom") < seen[0].index("--")
    if "--basetemp=custom" not in arguments:
        assert any(value.startswith("--basetemp=") and value != "--basetemp=forwarded"
                   for value in seen[0][:seen[0].index("--")])


def test_main_keeps_machine_local_test_data_outside_the_copied_code_root(tmp_path, monkeypatch):
    workspace = tmp_path / "isolated"
    workspace.mkdir()
    monkeypatch.setattr(runner.tempfile, "mkdtemp", lambda **_: str(workspace))
    build_options = {}

    def build(root, dest, *, synthetic_only=False):
        dest.mkdir(parents=True, exist_ok=True)
        build_options["synthetic_only"] = synthetic_only
        return 0

    def execute(argv, *, cwd, env):
        code_root = Path(cwd)
        for key in ("TMP", "TEMP", "TMPDIR"):
            local = Path(env[key])
            assert local.is_relative_to(workspace)
            assert not local.is_relative_to(code_root)
        return SimpleNamespace(returncode=0)

    monkeypatch.setattr(runner, "build_workspace", build)
    monkeypatch.setattr(runner.subprocess, "run", execute)
    assert runner.main(["--synthetic-only", "tests"]) == 0
    assert build_options["synthetic_only"] is True
    assert not workspace.exists()


def test_main_surfaces_workspace_cleanup_failure(tmp_path, monkeypatch):
    workspace = tmp_path / "isolated"
    workspace.mkdir()
    monkeypatch.setattr(runner.tempfile, "mkdtemp", lambda **_: str(workspace))
    monkeypatch.setattr(
        runner, "build_workspace",
        lambda root, dest, **kwargs: dest.mkdir(parents=True, exist_ok=True) or 0,
    )
    monkeypatch.setattr(
        runner.subprocess, "run",
        lambda *args, **kwargs: SimpleNamespace(returncode=0),
    )

    def remove(path, *, ignore_errors=False, onerror=None):
        if not ignore_errors:
            raise PermissionError("synthetic cleanup failure")

    monkeypatch.setattr(runner.shutil, "rmtree", remove)
    with pytest.raises(PermissionError, match="synthetic cleanup failure"):
        runner.main(["--synthetic-only", "tests"])


@pytest.mark.skipif(os.name != "nt", reason="Windows trailing-dot paths are platform-specific")
def test_main_removes_workspace_containing_a_trailing_dot_file(tmp_path, monkeypatch):
    workspace = tmp_path / "isolated"
    workspace.mkdir()
    unusual = Path("\\\\?\\" + str(workspace / "trailing."))
    monkeypatch.setattr(runner.tempfile, "mkdtemp", lambda **_: str(workspace))
    monkeypatch.setattr(
        runner, "build_workspace",
        lambda root, dest, **kwargs: dest.mkdir(parents=True, exist_ok=True) or 0,
    )

    def execute(*args, **kwargs):
        unusual.write_text("synthetic")
        return SimpleNamespace(returncode=0)

    monkeypatch.setattr(runner.subprocess, "run", execute)
    try:
        assert runner.main(["--synthetic-only", "tests"]) == 0
        assert not workspace.exists()
    finally:
        unusual.unlink(missing_ok=True)


@pytest.mark.skipif(os.name != "nt", reason="Windows read-only deletion is platform-specific")
def test_main_removes_workspace_containing_a_read_only_file(tmp_path, monkeypatch):
    workspace = tmp_path / "isolated"
    workspace.mkdir()
    read_only = workspace / "read-only"
    monkeypatch.setattr(runner.tempfile, "mkdtemp", lambda **_: str(workspace))
    monkeypatch.setattr(
        runner, "build_workspace",
        lambda root, dest, **kwargs: dest.mkdir(parents=True, exist_ok=True) or 0,
    )

    def execute(*args, **kwargs):
        read_only.write_text("synthetic")
        read_only.chmod(stat.S_IREAD)
        return SimpleNamespace(returncode=0)

    monkeypatch.setattr(runner.subprocess, "run", execute)
    try:
        assert runner.main(["--synthetic-only", "tests"]) == 0
        assert not workspace.exists()
    finally:
        if read_only.exists():
            read_only.chmod(stat.S_IWRITE)
            read_only.unlink()


@pytest.mark.skipif(os.name != "nt", reason="Windows read-only deletion is platform-specific")
def test_workspace_cleanup_does_not_change_external_hardlink_permissions(tmp_path):
    workspace = tmp_path / "isolated"
    workspace.mkdir()
    original = tmp_path / "outside"
    original.write_text("synthetic")
    link = workspace / "linked"
    try:
        os.link(original, link)
    except OSError as exc:
        pytest.skip(f"OS hardlinks unavailable: {type(exc).__name__}")
    original.chmod(stat.S_IREAD)
    try:
        with pytest.raises(PermissionError):
            runner._remove_workspace(workspace)
        assert not original.stat().st_mode & stat.S_IWRITE
    finally:
        original.chmod(stat.S_IWRITE)
        if link.exists():
            link.unlink()


@pytest.mark.skipif(os.name != "nt", reason="Windows cleanup callback is platform-specific")
@pytest.mark.parametrize(
    ("operation", "error"),
    [(os.rmdir, PermissionError("directory denied")), (os.unlink, FileNotFoundError("file missing"))],
)
def test_workspace_cleanup_propagates_unrelated_errors(tmp_path, monkeypatch, operation, error):
    def remove(path, *, onerror):
        onerror(operation, str(path), (type(error), error, None))

    monkeypatch.setattr(runner.shutil, "rmtree", remove)
    with pytest.raises(type(error)) as raised:
        runner._remove_workspace(tmp_path / "workspace")
    assert raised.value is error


def test_synthetic_only_rejects_private_work_mode(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(
        runner, "verify_private_work",
        lambda *args: pytest.fail("private-work verification must not run"),
    )

    assert runner.main(["--private-work", "--synthetic-only"]) == 2
    assert "cannot be combined" in capsys.readouterr().err


def test_synthetic_only_rejects_duplicate_mode(capsys):
    assert runner.main(["--synthetic-only", "--synthetic-only"]) == 2
    assert "usage: [--synthetic-only]" in capsys.readouterr().err


def test_inplace_refused_when_live_data_present(tmp_path):
    (tmp_path / "state").mkdir()
    (tmp_path / "state" / "finance.md").write_text("x")
    assert iso.live_data_present(tmp_path) is True
    assert iso.inplace_run_allowed(tmp_path, ["tests/unit/test_x.py"], environ={}) is False


def test_inplace_allowed_for_hermetic_dirs_or_clean_checkout_or_marker(tmp_path):
    (tmp_path / "state").mkdir()
    (tmp_path / "state" / "finance.md").write_text("x")
    assert iso.inplace_run_allowed(tmp_path, ["tests/dev/test_a.py", "tests/catchup_core/t.py"], environ={})
    assert iso.inplace_run_allowed(tmp_path, ["tests/unit/test_x.py"],
                                   environ={"ARTHA_ALLOW_INPLACE_TESTS": "1"})
    clean = tmp_path / "clean"
    (clean / "templates" / "state").mkdir(parents=True)
    (clean / "templates" / "state" / "t.md").write_text("tpl")
    assert iso.live_data_present(clean) is False
    assert iso.inplace_run_allowed(clean, ["tests/unit/test_x.py"], environ={})
    marked = tmp_path / "marked"
    (marked / "state").mkdir(parents=True)
    (marked / "state" / "finance.md").write_text("x")
    (marked / runner.MARKER).write_text("")
    assert iso.inplace_run_allowed(marked, ["tests/unit/test_x.py"], environ={})


def test_only_reviewed_legacy_starter_hashes_are_exempt(tmp_path, monkeypatch):
    root = tmp_path / "checkout"
    legacy = root / "state" / "templates" / "goals.md"
    legacy.parent.mkdir(parents=True)
    legacy.write_text("untracked")
    assert iso.live_data_present(root)
    public = root / "templates" / "state" / "goals.md"
    public.parent.mkdir(parents=True)
    public.write_text("different")
    assert iso.live_data_present(root)
    import hashlib
    monkeypatch.setitem(iso._LEGACY_STARTER_SHA256, "state/templates/goals.md",
                        hashlib.sha256(b"untracked").hexdigest())
    assert not iso.live_data_present(root)
    public.write_text("untracked")
    legacy.write_text("changed locally")
    assert iso.live_data_present(root)


def test_legacy_starter_must_match_reviewed_hash(checkout, monkeypatch):
    legacy = checkout / "state" / "templates" / "t.md"
    assert not iso._verified_legacy_starter(checkout, legacy, "state/templates/t.md")
    import hashlib
    monkeypatch.setitem(iso._LEGACY_STARTER_SHA256, "state/templates/t.md",
                        hashlib.sha256(legacy.read_bytes()).hexdigest())
    assert iso._verified_legacy_starter(checkout, legacy, "state/templates/t.md")
    legacy.write_text("locally changed")
    assert not iso._verified_legacy_starter(checkout, legacy, "state/templates/t.md")


def test_local_work_refuses_ci_and_conflicting_flags(monkeypatch, capsys):
    monkeypatch.setenv("CI", "true")
    assert runner.main(["--local-work"]) == 2
    assert "local-only" in capsys.readouterr().err
    monkeypatch.delenv("CI", raising=False)
    assert runner.main(["--local-work", "--private-work"]) == 2
    assert "cannot be combined" in capsys.readouterr().err


def test_merge_windows_coverage_verifies_shards_and_normalizes_paths(tmp_path):
    import sqlite3

    merger = _load("merge_windows_coverage", REPO / "tools" / "merge_windows_coverage.py")
    db = tmp_path / ".coverage.shard1"
    with sqlite3.connect(db) as conn:
        conn.execute("CREATE TABLE file (id integer primary key, path text, unique (path))")
        conn.execute(
            "INSERT INTO file VALUES (1, ?)",
            (r"C:\Users\example\AppData\Local\Temp\artha-ws-abc\checkout\scripts\catchup_core\storage_adoption.py",),
        )
    assert merger.normalize_coverage_db(db, REPO) == 1
    with sqlite3.connect(db) as conn:
        row = conn.execute("SELECT path FROM file WHERE id = 1").fetchone()[0]
    assert row == str((REPO / "scripts" / "catchup_core" / "storage_adoption.py").resolve())

    manifest = {"commit": "abc", "run_id": "10", "run_attempt": "1", "shard": 1}
    manifest2 = {"commit": "abc", "run_id": "10", "run_attempt": "1", "shard": 2}
    merger.verify_shards([manifest, manifest2], [{"t1"}, {"t2"}], {"t1", "t2"}, commit="abc", run_id="10", run_attempt="1")
    with pytest.raises(ValueError, match="zero tests"):
        merger.verify_shards([manifest, manifest2], [{"t1"}, set()], {"t1", "t2"}, commit="abc", run_id="10", run_attempt="1")
    with pytest.raises(ValueError, match="overlap"):
        merger.verify_shards([manifest, manifest2], [{"t1"}, {"t1", "t2"}], {"t1", "t2"}, commit="abc", run_id="10", run_attempt="1")
    with pytest.raises(ValueError, match="provenance"):
        merger.verify_shards([manifest], [{"t1"}], {"t1"}, commit="other", run_id="10", run_attempt="1")


def test_merge_windows_coverage_report_matches_repo_changed_lines(tmp_path, monkeypatch):
    import json
    import shutil

    pytest.importorskip("coverage")
    pytest.importorskip("diff_cover")
    merger = _load("merge_windows_coverage", REPO / "tools" / "merge_windows_coverage.py")
    root = tmp_path / "checkout"
    module = root / "scripts/catchup_core/quarantine_fs_windows.py"
    test = root / "tests/test_probe.py"
    module.parent.mkdir(parents=True)
    test.parent.mkdir()
    module.write_text("def probe():\n    return 0\n")
    test.write_text(
        "from scripts.catchup_core.quarantine_fs_windows import probe\n"
        + "".join(f"def test_shard_{i}():\n    assert probe() == 1\n" for i in range(1, 5)))
    env = _git_env()
    env["PYTHONPATH"] = str(root)
    env["COVERAGE_FILE"] = str(root / ".coverage")
    env.pop("COVERAGE_PROCESS_START", None)
    for args in (["init", "-q", "-b", "main"], ["add", "scripts", "tests"],
                 ["-c", "core.hooksPath=.git/no-hooks", "-c", "commit.gpgsign=false", "commit", "-qm", "base"]):
        subprocess.run(["git", *args], cwd=root, env=env, check=True, capture_output=True)
    module.write_text("def probe():\n    return 1\n")
    subprocess.run([sys.executable, "-m", "coverage", "run", "--branch", "-m", "pytest", "-q", str(test)],
                   cwd=root, env=env, check=True, capture_output=True, timeout=60)
    shards = tmp_path / "shards"
    for i in range(1, 5):
        shard = shards / f"win-cov-abc-10-1-shard-{i}"
        shard.mkdir(parents=True)
        (shard / "manifest.json").write_text(json.dumps(
            {"commit": "abc", "run_id": "10", "run_attempt": "1", "shard": i}))
        (shard / f"shard-{i}.nodeids").write_text(f"tests/test_probe.py::test_shard_{i}\n")
        shutil.copy(root / ".coverage", shard / f"shard-{i}.coverage")
    monkeypatch.setattr(merger, "ROOT", root)
    monkeypatch.setenv("PYTHONPATH", str(root))
    monkeypatch.delenv("COVERAGE_FILE", raising=False)
    monkeypatch.delenv("COVERAGE_PROCESS_START", raising=False)
    report = root / "coverage-windows.xml"
    assert merger.main(["--shards-dir", str(shards), "--shards", "4", "--commit", "abc",
                        "--run-id", "10", "--run-attempt", "1", "--output-xml", str(report),
                        "--include-target", "scripts/catchup_core/quarantine_fs_windows.py",
                        "tests/test_probe.py"]) == 0
    result = subprocess.run(
        [sys.executable, str(REPO / "tools/check_diff_coverage.py"), str(report),
         "--compare-branch=HEAD", "--include=scripts/catchup_core/quarantine_fs_windows.py",
         "--fail-under=100", "--per-file-include=scripts/catchup_core/quarantine_fs_windows.py",
         "--per-file-fail-under=100"],
        cwd=root, env=env, capture_output=True, text=True, timeout=30)
    assert result.returncode == 0, result.stdout + result.stderr
    assert "scripts/catchup_core/quarantine_fs_windows.py" in result.stdout


def test_merge_windows_coverage_supports_prefix_collect_arg_rcfile_and_fail_under(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import json
    import shutil
    import tools.merge_windows_coverage as merger

    root = tmp_path / "repo"
    (root / "pkg").mkdir(parents=True)
    (root / "tests").mkdir()
    module = root / "pkg" / "mod.py"
    module.write_text("def alpha():\n    return 1\n\ndef beta():\n    return 2\n")
    test_file = root / "tests" / "test_mod.py"
    test_file.write_text(
        "import pytest\n"
        "from pkg.mod import alpha, beta\n"
        "def test_alpha():\n    assert alpha() == 1\n"
        "@pytest.mark.scale\n"
        "def test_beta():\n    assert beta() == 2\n"
    )
    rcfile = root / "custom-cov.toml"
    rcfile.write_text('[run]\nbranch = true\nomit = ["tests/*"]\n')
    env = os.environ.copy()
    env["PYTHONPATH"] = str(root)
    env["COVERAGE_FILE"] = str(root / ".coverage")
    env.pop("COVERAGE_PROCESS_START", None)
    subprocess.run(
        [sys.executable, "-m", "coverage", "run", f"--rcfile={rcfile}", "-m", "pytest",
         "-W", "ignore::pytest.PytestUnknownMarkWarning", "-m", "not scale", "-q", str(test_file)],
        cwd=root, env=env, check=True, capture_output=True, timeout=60)
    shards = tmp_path / "shards"
    shard = shards / "ubuntu-cov-abc-10-1-shard-1"
    shard.mkdir(parents=True)
    (shard / "manifest.json").write_text(json.dumps(
        {"commit": "abc", "run_id": "10", "run_attempt": "1", "shard": 1}))
    (shard / "shard-1.nodeids").write_text("tests/test_mod.py::test_alpha\n")
    shutil.copy(root / ".coverage", shard / "shard-1.coverage")
    monkeypatch.setattr(merger, "ROOT", root)
    monkeypatch.setenv("PYTHONPATH", str(root))
    monkeypatch.delenv("COVERAGE_FILE", raising=False)
    monkeypatch.delenv("COVERAGE_PROCESS_START", raising=False)
    report = root / "coverage.xml"
    rc = merger.main([
        "--shards-dir", str(shards), "--shards", "1", "--artifact-prefix", "ubuntu-cov",
        "--commit", "abc", "--run-id", "10", "--run-attempt", "1",
        "--output-xml", str(report), "--rcfile", str(rcfile),
        "--collect-arg=-m", "--collect-arg=not scale",
        "--collect-arg=-W", "--collect-arg=ignore::pytest.PytestUnknownMarkWarning",
        "--include-target", "pkg/mod.py", "--fail-under", "50",
        "tests/test_mod.py",
    ])
    assert rc == 0
    assert report.is_file()
    with pytest.raises(subprocess.CalledProcessError) as exc_info:
        merger.main([
            "--shards-dir", str(shards), "--shards", "1", "--artifact-prefix", "ubuntu-cov",
            "--commit", "abc", "--run-id", "10", "--run-attempt", "1",
            "--output-xml", str(root / "coverage-high.xml"), "--rcfile", str(rcfile),
            "--collect-arg=-m", "--collect-arg=not scale",
            "--collect-arg=-W", "--collect-arg=ignore::pytest.PytestUnknownMarkWarning",
            "--include-target", "pkg/mod.py", "--fail-under", "99",
            "tests/test_mod.py",
        ])
    assert exc_info.value.returncode == 2


def test_merge_windows_coverage_accepts_flat_single_artifact(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import json
    from types import SimpleNamespace

    import tools.merge_windows_coverage as merger

    root = tmp_path / "artifacts"
    root.mkdir()
    (root / "manifest.json").write_text(json.dumps({
        "commit": "abc", "run_id": "10", "run_attempt": "1", "shard": 1,
    }))
    (root / "shard-1.nodeids").write_text("tests/test_probe.py::test_probe\n")
    coverage = root / "shard-1.coverage"
    coverage.write_bytes(b"synthetic")
    monkeypatch.setattr(
        merger.subprocess, "run",
        lambda *args, **kwargs: SimpleNamespace(stdout="tests/test_probe.py::test_probe\n"),
    )

    assert merger._load_and_verify_group(
        root, 1, "harness-cov",
        commit="abc", run_id="10", run_attempt="1",
        collect_args=[], targets=["tests/test_probe.py"],
    ) == [coverage]


def test_merge_windows_coverage_combines_verified_extra_group(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import json
    import shutil
    import tools.merge_windows_coverage as merger

    root = tmp_path / "repo"
    (root / "pkg").mkdir(parents=True)
    (root / "tests").mkdir()
    (root / "pkg" / "mod.py").write_text(
        "def alpha():\n    return 1\n\ndef beta():\n    return 2\n"
    )
    (root / "tests" / "test_a.py").write_text("from pkg.mod import alpha\ndef test_a():\n    assert alpha() == 1\n")
    (root / "tests" / "test_b.py").write_text("from pkg.mod import beta\ndef test_b():\n    assert beta() == 2\n")
    rcfile = root / "custom-cov.toml"
    rcfile.write_text('[run]\nbranch = true\nomit = ["tests/*"]\n')
    shards = tmp_path / "shards"
    for prefix, tfile, node in (("g1", "tests/test_a.py", "tests/test_a.py::test_a"),
                                ("g2", "tests/test_b.py", "tests/test_b.py::test_b")):
        env = {**os.environ, "PYTHONPATH": str(root), "COVERAGE_FILE": str(root / f".coverage.{prefix}")}
        env.pop("COVERAGE_PROCESS_START", None)
        subprocess.run(
            [sys.executable, "-m", "coverage", "run", f"--rcfile={rcfile}", "-m", "pytest", "-q", str(root / tfile)],
            cwd=root, env=env, check=True, capture_output=True, timeout=60,
        )
        sub = shards / f"{prefix}-abc-10-1-shard-1"
        sub.mkdir(parents=True)
        (sub / "manifest.json").write_text(json.dumps({"commit": "abc", "run_id": "10", "run_attempt": "1", "shard": 1}))
        (sub / "shard-1.nodeids").write_text(f"{node}\n")
        shutil.copy(root / f".coverage.{prefix}", sub / "shard-1.coverage")
    monkeypatch.setattr(merger, "ROOT", root)
    monkeypatch.setenv("PYTHONPATH", str(root))
    monkeypatch.delenv("COVERAGE_FILE", raising=False)
    monkeypatch.delenv("COVERAGE_PROCESS_START", raising=False)
    report = root / "combined.xml"
    rc = merger.main([
        "--shards-dir", str(shards), "--shards", "1", "--artifact-prefix", "g1",
        "--extra-group", "g2", "1", str(shards), "tests/test_b.py",
        "--commit", "abc", "--run-id", "10", "--run-attempt", "1",
        "--output-xml", str(report), "--rcfile", str(rcfile),
        "--include-target", "pkg/mod.py", "--fail-under", "100",
        "tests/test_a.py",
    ])
    assert rc == 0 and report.is_file()
