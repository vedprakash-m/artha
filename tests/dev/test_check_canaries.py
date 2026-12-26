"""WP-00 canary tests: each ``make`` check must fail when its check fails.

The checks run against a throw-away mini tree so that a real defect in the
repository can never mask (or be masked by) a canary.
"""
from __future__ import annotations

import os
import shutil
import subprocess
import sys
import tomllib
from fnmatch import fnmatch
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[2]
MAKEFILE = REPO / "Makefile"
RUFF = shutil.which("ruff")
BASH = shutil.which("bash")


@pytest.fixture
def tree(tmp_path):
    (tmp_path / "scripts").mkdir()
    (tmp_path / "tests").mkdir()
    (tmp_path / "tools").mkdir()
    shutil.copy(REPO / "tools" / "import_check.py", tmp_path / "tools" / "import_check.py")
    (tmp_path / "artha.py").write_text("x = 1\n")
    (tmp_path / "pyproject.toml").write_text('[tool.ruff.lint]\nselect = ["F"]\n')
    (tmp_path / "scripts" / "ok.py").write_text("VALUE = 1\n")
    return tmp_path


CLT = Path("/Library/Developer/CommandLineTools")


def _env() -> dict[str, str]:
    """Environment for ``make``.

    On macOS ``/usr/bin/make`` is a shim for the selected developer directory;
    when the Xcode licence is not accepted it refuses to run (re-artha D-01).
    Pointing DEVELOPER_DIR at the Command Line Tools avoids that without
    touching system settings.
    """
    env = dict(os.environ)
    env["PYTHONUTF8"] = "1"
    if sys.platform == "darwin" and CLT.is_dir() and "DEVELOPER_DIR" not in env:
        env["DEVELOPER_DIR"] = str(CLT)
    return env


def _harness_make_values() -> dict[str, list[str]]:
    values = {}
    for line in MAKEFILE.read_text(encoding="utf-8").splitlines():
        if line.startswith(("HARNESS_MODULES =", "HARNESS_TESTS =",
                            "HARNESS_WINDOWS_MODULES =", "HARNESS_WINDOWS_TESTS =")):
            name, value = line.split("=", 1)
            values[name.strip()] = value.split()
    return values


def _harness_selection(variables: dict[str, str]) -> tuple[list[str], list[str], str]:
    values = _harness_make_values()
    windows = variables.get("OS", os.environ.get("OS", "")) == "Windows_NT"
    selections = []
    for kind in ("MODULES", "TESTS"):
        run = f"HARNESS_RUN_{kind}"
        name = f"HARNESS_{kind}"
        if run in variables:
            selected = variables[run].split()
        else:
            selected = variables[name].split() if name in variables else values[name]
            if not windows:
                selected = [item for item in selected if item not in values[f"HARNESS_WINDOWS_{kind}"]]
        selections.append(selected)
    config = variables.get("HARNESS_COV_CONFIG",
                           "pyproject.toml" if windows else "tools/coverage-posix.toml")
    return selections[0], selections[1], config


def make(tree: Path, target: str, *, skip_coverage: bool = False,
         **variables: str) -> subprocess.CompletedProcess[str]:
    # Make interprets backslashes in file names before passing recipes to sh.
    args = ["make", "-s", "-f", MAKEFILE.as_posix(), "-C", tree.as_posix(),
            target, f'PYTHON="{Path(sys.executable).as_posix()}"']
    if skip_coverage:
        args += ["-o", "coverage"]
    args += [f"{k}={v}" for k, v in variables.items()]
    env = _env()
    for name in tuple(env):
        if (name.startswith("COV_CORE_")
                or name in {"COVERAGE_PROCESS_START", "DIFF_BASE", "DIFF_RANGE_NOTATION", "MAKEFLAGS", "MFLAGS"}):
            env.pop(name)
    env["COVERAGE_FILE"] = str(tree / ".coverage")
    if target == "coverage-harness" and shutil.which("make") is None:
        modules, tests, config = _harness_selection(variables)
        minimum = variables.get("COV_MIN", "85")
        args = [
            Path(sys.executable).as_posix(), "tools/run_tests_isolated.py", *tests,
            "-q", "-p", "no:cacheprovider", *variables.get("PYTEST_ARGS", "").split(),
            *(f"--cov={module}" for module in modules),
            f"--cov-config={config}", "--cov-branch", f"--cov-fail-under={minimum}",
            "--cov-report=term-missing",
            f"--cov-report=xml:{(tree / 'coverage-harness.xml').as_posix()}",
        ]
        return subprocess.run(args, cwd=tree, capture_output=True, text=True, encoding="utf-8",
                              timeout=120, env=env)
    return subprocess.run(args, capture_output=True, text=True, encoding="utf-8",
                          timeout=120, env=env)


def test_lint_passes_on_clean_tree(tree):
    assert make(tree, "lint").returncode == 0


def test_lint_fails_on_syntax_error(tree):
    (tree / "scripts" / "bad.py").write_text("def broken(:\n")
    result = make(tree, "lint")
    assert result.returncode != 0


def test_lint_fails_on_syntax_error_in_tests(tree):
    (tree / "tests" / "test_bad.py").write_text("class :\n")
    assert make(tree, "lint").returncode != 0


def test_import_check_passes_on_clean_tree(tree):
    assert make(tree, "import-check").returncode == 0


def test_import_check_runs_with_legacy_console_encoding(tmp_path):
    scripts = tmp_path / "scripts"
    scripts.mkdir()
    (scripts / "ok.py").write_text("VALUE = 1\n")
    env = dict(os.environ)
    env.pop("PYTHONUTF8", None)
    env["PYTHONIOENCODING"] = "cp1252"

    result = subprocess.run(
        [sys.executable, str(REPO / "tools" / "import_check.py"), str(scripts)],
        capture_output=True,
        text=True,
        encoding="cp1252",
        timeout=30,
        env=env,
    )

    assert result.returncode == 0, result.stdout + result.stderr


def test_import_check_fails_on_dual_import(tree):
    (tree / "scripts" / "dual.py").write_text("from scripts.ok import VALUE\n")
    result = make(tree, "import-check")
    assert result.returncode != 0
    assert "dual.py" in result.stdout + result.stderr


def test_import_check_fails_on_unparsable_file(tree):
    (tree / "scripts" / "bad.py").write_text("def broken(:\n")
    result = make(tree, "import-check")
    assert result.returncode != 0
    assert "bad.py" in result.stdout + result.stderr


def test_import_check_fails_when_no_python_files(tmp_path):
    (tmp_path / "scripts").mkdir()
    (tmp_path / "tools").mkdir()
    shutil.copy(REPO / "tools" / "import_check.py", tmp_path / "tools" / "import_check.py")
    assert make(tmp_path, "import-check").returncode != 0


@pytest.mark.skipif(RUFF is None, reason="ruff not installed")
def test_ruff_passes_on_clean_tree(tree):
    assert make(tree, "ruff").returncode == 0


@pytest.mark.skipif(RUFF is None, reason="ruff not installed")
def test_ruff_fails_on_violation(tree):
    (tree / "scripts" / "dirty.py").write_text("import os\n")
    assert make(tree, "ruff").returncode != 0


def test_public_ruff_includes_work_suite_but_excludes_local_test_artifacts():
    config = tomllib.loads((REPO / "pyproject.toml").read_text(encoding="utf-8"))
    excluded = set(config["tool"]["ruff"]["extend-exclude"])
    assert {
        "tests/lib/test_mcp_formatter.py",
        "tests/lib/test_work_connector_router.py",
        "tests/lib/test_workiq_circuit_breaker.py",
    } <= excluded
    assert not any(fnmatch("tests/work/test_example.py", pattern) or fnmatch("tests/work", pattern)
                   for pattern in excluded)
    assert "tests/lib/test_lib_briefing_archive.py" not in excluded


def test_ruff_fails_when_tool_missing(tree):
    result = make(tree, "ruff", RUFF="definitely-not-a-real-ruff-binary")
    assert result.returncode != 0
    assert "not installed" in result.stdout + result.stderr


# --- lint-state-writes ratchet ------------------------------------------------

import importlib.util  # noqa: E402


def _load_state_write_tool():
    spec = importlib.util.spec_from_file_location("lint_state_writes", REPO / "tools" / "lint_state_writes.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_state_write_scan_counts_direct_writes(tmp_path):
    tool = _load_state_write_tool()
    (tmp_path / "scripts").mkdir()
    (tmp_path / "scripts" / "a.py").write_text("p.write_text('x')\nq.write_text('y')\n")
    (tmp_path / "scripts" / "b.py").write_text("p.write_text('x')  # tmp/ cache\n")
    (tmp_path / "scripts" / "test_c.py").write_text("p.write_text('x')\n")
    assert tool.scan(tmp_path) == {"scripts/a.py": 2}


def test_state_write_regression_detected():
    tool = _load_state_write_tool()
    regressions, _ = tool.compare({"scripts/a.py": 3, "scripts/new.py": 1}, {"scripts/a.py": 2})
    assert len(regressions) == 2


def test_state_write_improvement_not_a_failure():
    tool = _load_state_write_tool()
    regressions, improvements = tool.compare({"scripts/a.py": 1}, {"scripts/a.py": 2, "scripts/gone.py": 1})
    assert regressions == []
    assert len(improvements) == 2


def test_state_write_cli_fails_on_new_write_and_missing_baseline(tmp_path):
    tool = _load_state_write_tool()
    (tmp_path / "scripts").mkdir()
    (tmp_path / "scripts" / "a.py").write_text("p.write_text('x')\n")
    assert tool.main(["lint_state_writes.py", str(tmp_path)]) == 1  # a.py not in baseline


def test_repository_state_writes_do_not_regress():
    tool = _load_state_write_tool()
    assert tool.main(["lint_state_writes.py", str(REPO)]) == 0


# --- coverage floor (WP00.AC10) ---------------------------------------------------

@pytest.mark.parametrize(
    ("line_rate", "branch_rate", "expected"),
    [("0.85", "0.85", 0), ("0.8499", "0.85", 1), ("0.85", "0.8499", 1)],
)
def test_default_coverage_checker_enforces_owner_85_percent_floor(
    tmp_path, line_rate, branch_rate, expected,
):
    report = tmp_path / "coverage.xml"
    report.write_text(f'<coverage line-rate="{line_rate}" branch-rate="{branch_rate}"/>')
    result = subprocess.run(
        [sys.executable, str(REPO / "tools" / "check_core_coverage.py"), str(report)],
        capture_output=True, text=True, encoding="utf-8", timeout=30, env=_env(),
    )
    assert result.returncode == expected, result.stdout + result.stderr


def test_make_default_coverage_floors_are_85_percent(tmp_path):
    result = subprocess.run(
        ["make", "-n", "-f", MAKEFILE.as_posix(), "-C", tmp_path.as_posix(),
         "diff-coverage", "coverage-harness", "PYTHON=python"],
        capture_output=True, text=True, encoding="utf-8", timeout=30, env=_env(),
    )
    assert result.returncode == 0, result.stdout + result.stderr
    assert "--minimum=85 --branch-minimum=83" in result.stdout
    assert "--fail-under=85" in result.stdout
    assert result.stdout.count("--cov-fail-under=85") == 2
    assert "--cov=catchup_core.session_lock" in result.stdout
    assert "--cov=catchup_core.privacy_history" in result.stdout
    assert "tests/catchup_core/test_privacy_anchor_capacity.py" in result.stdout


@pytest.mark.parametrize("untracked", [True, False])
def test_diff_gate_refuses_untracked_core_without_index_changes(tree, untracked):
    for args in (["git", "init", "-q"], ["git", "add", "."]):
        subprocess.run(args, cwd=tree, check=True, capture_output=True, env=_env())
    core = tree / "scripts/catchup_core"
    core.mkdir()
    (core / "native module.py").write_text("VALUE = 1\n")
    (tree / ".gitignore").write_text("scripts/catchup_core/private/\n")
    (core / "private").mkdir()
    (core / "private/payload.py").write_text("ignored\n")
    if not untracked:
        subprocess.run(["git", "add", "scripts/catchup_core/native module.py"],
                       cwd=tree, check=True, capture_output=True, env=_env())
    index = (tree / ".git/index").read_bytes()
    stub = tree / "python_stub.py"
    stub.write_text("import sys\nprint('DIFF_COVER_REACHED', sys.argv[1:])\n")
    result = make(tree, "diff-coverage", skip_coverage=True,
                  PYTHON=f'"{Path(sys.executable).as_posix()}" "{stub.as_posix()}"')
    assert (tree / ".git/index").read_bytes() == index
    output = result.stdout + result.stderr
    if untracked:
        assert result.returncode != 0, output
        assert "git add" in output and "native module.py" in output
        assert "DIFF_COVER_REACHED" not in output
    else:
        assert result.returncode == 0, output
        assert "DIFF_COVER_REACHED" in output


@pytest.mark.parametrize("hits", [0, 1])
def test_first_main_push_changed_line_gate_uses_empty_tree(tmp_path, hits):
    import yaml
    pytest.importorskip("diff_cover")
    core = tmp_path / "scripts/catchup_core"
    core.mkdir(parents=True)
    (core / "added.py").write_text("VALUE = 1\n")
    env = _env()
    env.update({"GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_SYSTEM": os.devnull,
                "GIT_AUTHOR_NAME": "test", "GIT_AUTHOR_EMAIL": "test@example.invalid",
                "GIT_COMMITTER_NAME": "test", "GIT_COMMITTER_EMAIL": "test@example.invalid"})
    for args in (["init", "-q", "-b", "main"], ["add", "."],
                 ["-c", "core.hooksPath=.git/no-hooks", "-c", "commit.gpgsign=false",
                  "commit", "-qm", "initial"], ["update-ref", "refs/remotes/origin/main", "HEAD"]):
        subprocess.run(["git", *args], cwd=tmp_path, check=True, capture_output=True, env=env)
    (tmp_path / "coverage.xml").write_text(
        '<coverage><sources><source>.</source></sources><packages><package name="core">'
        '<classes><class filename="scripts/catchup_core/added.py" name="added"><lines>'
        f'<line number="1" hits="{hits}"/>'
        '</lines></class></classes></package></packages></coverage>')
    workflow = yaml.safe_load((REPO / ".github/workflows/ci.yml").read_text())
    step = next(step for step in workflow["jobs"]["tests-ubuntu-312"]["steps"]
                if step.get("name", "").startswith("Changed-line coverage"))
    script = step["run"].replace("make diff-coverage",
        f'make -s -f "{MAKEFILE.as_posix()}" -o coverage diff-coverage')
    script = script.replace("PYTHON=python", f'PYTHON="{Path(sys.executable).as_posix()}"')
    env["DIFF_BASE"] = "0" * 40
    index = (tmp_path / ".git/index").read_bytes()
    result = subprocess.run([BASH, "-e", "-c", script], cwd=tmp_path, env=env,
                            capture_output=True, text=True, encoding="utf-8", timeout=30)
    assert (tmp_path / ".git/index").read_bytes() == index
    assert (result.returncode == 0) == bool(hits), result.stdout + result.stderr
    assert "scripts/catchup_core/added.py" in result.stdout + result.stderr
    assert "No lines with coverage information" not in result.stdout + result.stderr


@pytest.mark.parametrize("job", ["tests", "core-ubuntu", "core-windows"])
def test_ci_native_encryption_jobs_install_age_before_tests(job):
    import yaml
    workflow = yaml.safe_load((REPO / ".github/workflows/ci.yml").read_text())
    steps = workflow["jobs"][job]["steps"]
    test_step = next(index for index, step in enumerate(steps)
                     if any(tool in step.get("run", "") for tool in
                            ("tools/run_tests_isolated.py", "tools/run_windows_contracts.py", "make coverage")))
    installs = [step for step in steps[:test_step] if "install" in step.get("name", "").lower()
                and "age" in step.get("run", "")]
    if job == "core-windows":
        assert any("FiloSottile/age/releases" in step["run"] and "Get-FileHash" in step["run"]
                   and "Get-Command age, age-keygen" in step["run"] for step in installs)
    elif job == "core-ubuntu":
        assert any("apt-get install" in step["run"] and "age" in step["run"] for step in installs)
    else:
        assert any("apt-get install" in step["run"] and "age" in step["run"]
                   and "Linux" in step.get("if", "") for step in installs)
        assert any("age-v1.4.0-darwin-amd64.tar.gz" in step["run"] and "shasum -a 256 -c" in step["run"] and "macOS" in step.get("if", "")
                   for step in installs)


def test_harness_help_labels_combined_floor():
    line = next(line for line in MAKEFILE.read_text().splitlines()
                if line.startswith("coverage-harness:"))
    assert "combined" in line.lower()
    assert "Line+branch floor" not in line


@pytest.mark.parametrize("python_change", [True, False])
def test_diff_gate_rejects_empty_matches_but_allows_docs_only(tree, python_change):
    pytest.importorskip("diff_cover")
    core = tree / "scripts/catchup_core"
    core.mkdir()
    (core / "changed.py").write_text("VALUE = 1\n")
    (tree / "README.md").write_text("before\n")
    env = _env()
    env.update(GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_SYSTEM=os.devnull,
               GIT_AUTHOR_NAME="t", GIT_AUTHOR_EMAIL="t@example.invalid",
               GIT_COMMITTER_NAME="t", GIT_COMMITTER_EMAIL="t@example.invalid")
    for args in (["init", "-q", "-b", "main"], ["add", "."],
                 ["-c", "core.hooksPath=.git/no-hooks", "-c", "commit.gpgsign=false",
                  "commit", "-qm", "base"], ["update-ref", "refs/remotes/origin/main", "HEAD"]):
        subprocess.run(["git", *args], cwd=tree, check=True, capture_output=True, env=env)
    target = core / "changed.py" if python_change else tree / "README.md"
    target.write_text("VALUE = 2\n" if python_change else "after\n")
    (tree / "coverage.xml").write_text(
        '<coverage><sources><source>/deleted/checkout/scripts/catchup_core</source></sources>'
        '<packages><package name="core"><classes><class filename="changed.py" name="changed">'
        '<lines><line number="1" hits="1"/></lines></class></classes></package></packages></coverage>')
    index = (tree / ".git/index").read_bytes()
    result = make(tree, "diff-coverage", skip_coverage=True)
    assert (result.returncode != 0) == python_change, result.stdout + result.stderr
    assert (tree / ".git/index").read_bytes() == index
    if python_change:
        assert "no matching coverage" in (result.stdout + result.stderr).lower()


def test_diff_gate_allows_non_executable_changes_in_a_measured_file(tree):
    """A docstring/comment edit in a file the report measures has no coverable lines; that is not a path mismatch."""
    pytest.importorskip("diff_cover")
    core = tree / "scripts/catchup_core"
    core.mkdir()
    (core / "changed.py").write_text('"""Old docstring."""\nVALUE = 1\n')
    env = _env()
    env.update(GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_SYSTEM=os.devnull,
               GIT_AUTHOR_NAME="t", GIT_AUTHOR_EMAIL="t@example.invalid",
               GIT_COMMITTER_NAME="t", GIT_COMMITTER_EMAIL="t@example.invalid")
    for args in (["init", "-q", "-b", "main"], ["add", "."],
                 ["-c", "core.hooksPath=.git/no-hooks", "-c", "commit.gpgsign=false",
                  "commit", "-qm", "base"], ["update-ref", "refs/remotes/origin/main", "HEAD"]):
        subprocess.run(["git", *args], cwd=tree, check=True, capture_output=True, env=env)
    (core / "changed.py").write_text('"""New docstring."""\nVALUE = 1\n')
    (tree / "coverage.xml").write_text(
        f'<coverage><sources><source>{core.resolve().as_posix()}</source></sources>'
        '<packages><package name="core"><classes><class filename="changed.py" name="changed">'
        '<lines><line number="2" hits="1"/></lines></class></classes></package></packages></coverage>')
    result = make(tree, "diff-coverage", skip_coverage=True)
    assert result.returncode == 0, result.stdout + result.stderr


def _coverage_tree(tmp_path: Path, *, tested: bool) -> Path:
    pkg = tmp_path / "pkg"
    pkg.mkdir()
    (pkg / "__init__.py").write_text(
        "def used(x):\n    return x + 1\n\n\ndef unused(x):\n    if x:\n        return 1\n    return 2\n")
    tests = tmp_path / "pkgtests"
    tests.mkdir()
    body = "from pkg import used\n\n\ndef test_used():\n    assert used(1) == 2\n"
    if tested:
        body += "\n\ndef test_unused():\n    from pkg import unused\n    assert unused(1) == 1 and unused(0) == 2\n"
    (tests / "test_pkg.py").write_text(body)
    (tmp_path / "pyproject.toml").write_text("[tool.pytest.ini_options]\ntestpaths = []\n")
    return tmp_path


def _isolated_coverage_tree(tmp_path: Path, *, tested: bool) -> Path:
    """`make coverage` runs through tools/run_tests_isolated.py, which copies the tracked tree."""
    tree = _coverage_tree(tmp_path, tested=tested)
    (tree / "tools").mkdir()
    shutil.copy(REPO / "tools" / "run_tests_isolated.py", tree / "tools" / "run_tests_isolated.py")
    for args in (["git", "init", "-q"], ["git", "add", "."]):
        subprocess.run(args, cwd=tree, check=True, capture_output=True, env=_env())
    return tree


def test_coverage_gate_fails_below_floor(tmp_path):
    pytest.importorskip("pytest_cov")
    tree = _isolated_coverage_tree(tmp_path, tested=False)
    result = make(tree, "coverage", CORE_PKG="pkg", CORE_TESTS="pkgtests", COV_MIN="90")
    assert result.returncode != 0


def test_coverage_gate_passes_at_full_coverage(tmp_path):
    pytest.importorskip("pytest_cov")
    tree = _isolated_coverage_tree(tmp_path, tested=True)
    result = make(tree, "coverage", CORE_PKG="pkg", CORE_TESTS="pkgtests", COV_MIN="90")
    assert result.returncode == 0, result.stdout + result.stderr


def test_coverage_canary_does_not_overwrite_parent_coverage_data(tmp_path, monkeypatch):
    pytest.importorskip("pytest_cov")
    parent_data = tmp_path / "parent.coverage"
    parent_data.write_bytes(b"synthetic parent coverage bytes must remain unchanged")
    monkeypatch.setenv("COVERAGE_FILE", str(parent_data))
    directory = tmp_path / "canary"
    directory.mkdir()
    tree = _isolated_coverage_tree(directory, tested=True)
    result = make(tree, "coverage", CORE_PKG="pkg", CORE_TESTS="pkgtests", COV_MIN="90")
    assert parent_data.read_bytes() == b"synthetic parent coverage bytes must remain unchanged"
    assert result.returncode == 0, result.stdout + result.stderr
    assert (tree / "coverage.xml").is_file()  # report returned from the isolated workspace


@pytest.mark.parametrize("name", ["checkout", "checkout with spaces"])
def test_harness_xml_survives_disposable_source_cleanup(tmp_path, name):
    pytest.importorskip("pytest_cov")
    directory = tmp_path / name
    directory.mkdir()
    tree = _coverage_tree(directory, tested=True)
    (tree / "tools").mkdir()
    shutil.copy(REPO / "tools" / "run_tests_isolated.py", tree / "tools" / "run_tests_isolated.py")
    shutil.copy(REPO / "tools" / "coverage-posix.toml", tree / "tools" / "coverage-posix.toml")
    for args in (["git", "init", "-q"], ["git", "add", "."]):
        subprocess.run(args, cwd=tree, check=True, capture_output=True, env=_env())
    result = make(tree, "coverage-harness", HARNESS_MODULES="pkg", HARNESS_TESTS="pkgtests")
    assert result.returncode == 0, result.stdout + result.stderr
    report = tree / "coverage-harness.xml"
    assert report.is_file(), result.stdout + result.stderr
    import xml.etree.ElementTree as ET
    root = ET.parse(report).getroot()
    assert float(root.attrib["line-rate"]) == 1.0
    assert float(root.attrib["branch-rate"]) == 1.0


def test_missing_make_harness_fallback_matches_recipe(tmp_path, monkeypatch):
    calls = []
    monkeypatch.setattr(shutil, "which", lambda command: None if command == "make" else "available")
    monkeypatch.setattr(subprocess, "run", lambda args, **kwargs: calls.append((args, kwargs)))
    make(tmp_path, "coverage-harness", HARNESS_MODULES="pkg", HARNESS_TESTS="pkgtests")
    args, kwargs = calls[0]
    assert args == [
        Path(sys.executable).as_posix(), "tools/run_tests_isolated.py", "pkgtests",
        "-q", "-p", "no:cacheprovider", "--cov=pkg",
        f"--cov-config={'pyproject.toml' if os.name == 'nt' else 'tools/coverage-posix.toml'}",
        "--cov-branch", "--cov-fail-under=85", "--cov-report=term-missing",
        f"--cov-report=xml:{(tmp_path / 'coverage-harness.xml').as_posix()}",
    ]
    assert kwargs["cwd"] == tmp_path


@pytest.mark.parametrize("platform", ["", "Windows_NT"])
def test_missing_make_harness_posix_selection_matches_makefile(tmp_path, monkeypatch, platform):
    calls = []
    make_available = shutil.which("make")
    with monkeypatch.context() as patch:
        patch.setattr(shutil, "which", lambda command: None if command == "make" else "available")
        patch.setattr(subprocess, "run", lambda args, **kwargs: calls.append(args))
        make(tmp_path, "coverage-harness", OS=platform)
    args = calls[0]
    modules = [arg.removeprefix("--cov=") for arg in args if arg.startswith("--cov=")]
    tests = [arg for arg in args if arg.startswith("tests/")]
    source = MAKEFILE.read_text(encoding="utf-8").splitlines()
    values = {}
    formulas = {}
    branch = None
    for line in source:
        if line.startswith("ifeq ($(OS),Windows_NT)"):
            branch = "windows"
        elif line == "else" and branch is not None:
            branch = "posix"
        elif line == "endif" and branch is not None:
            branch = None
        elif line.startswith("HARNESS_") and " = " in line:
            name, value = line.split(" = ", 1)
            if branch is None:
                values[name] = value
            else:
                formulas[branch, name] = value
    windows = platform == "Windows_NT"
    for kind, selected in (("MODULES", modules), ("TESTS", tests)):
        raw = values[f"HARNESS_{kind}"].split()
        excluded = values[f"HARNESS_WINDOWS_{kind}"].split()
        expected_formula = (f"$(HARNESS_{kind})" if windows else
                            f"$(filter-out $(HARNESS_WINDOWS_{kind}),$(HARNESS_{kind}))")
        assert formulas["windows" if windows else "posix", f"HARNESS_RUN_{kind}"] == expected_formula
        assert selected == (raw if windows else [item for item in raw if item not in excluded])
    assert f"--cov-config={'pyproject.toml' if windows else 'tools/coverage-posix.toml'}" in args
    if make_available:
        dry_run = _harness_dry_run(OS=platform).split()
        assert modules == [arg.removeprefix("--cov=") for arg in dry_run if arg.startswith("--cov=")]
        assert tests == [arg for arg in dry_run if arg.startswith("tests/")]


def _harness_dry_run(**variables: str) -> str:
    args = ["make", "-n", "-f", MAKEFILE.as_posix(), "-C", REPO.as_posix(), "coverage-harness",
            *(f"{k}={v}" for k, v in variables.items())]
    return subprocess.run(args, capture_output=True, text=True, encoding="utf-8",
                          timeout=60, env=_env(), check=True).stdout


def test_harness_measures_windows_code_only_on_windows():
    windows = _harness_dry_run(OS="Windows_NT")
    posix = _harness_dry_run(OS="")
    assert "--cov=catchup_core.quarantine_fs_windows" in windows
    assert "--cov=catchup_core.storage_adoption" in windows
    assert "test_quarantine_fs_windows.py" in windows
    assert "test_storage_adoption.py" in windows
    assert "--cov-config=pyproject.toml" in windows
    assert "--cov=catchup_core.quarantine_fs_windows" not in posix
    assert "--cov=catchup_core.storage_adoption" not in posix
    assert "test_quarantine_fs_windows.py" not in posix
    assert "test_storage_adoption.py" not in posix
    assert "--cov-config=tools/coverage-posix.toml" in posix
    assert "--cov-fail-under=85" in posix and "--cov-fail-under=85" in windows


def test_posix_harness_config_excludes_only_windows_guarded_blocks():
    import re
    import tomllib
    config = tomllib.loads((REPO / "tools" / "coverage-posix.toml").read_text())["tool"]["coverage"]
    shared = tomllib.loads((REPO / "pyproject.toml").read_text())["tool"]["coverage"]
    excluded = config["report"]["exclude_lines"]
    assert set(shared["report"]["exclude_lines"]) <= set(excluded)
    re.compile("|".join(f"(?:{pattern})" for pattern in excluded), re.MULTILINE)
    extra = [pattern for pattern in excluded if pattern not in shared["report"]["exclude_lines"]]
    assert set(extra) == {
        "if sys\\.platform == ['\"]win32['\"]",
        "if os\\.name == ['\"]nt['\"]",
        r"(?ms:^(?:@contextmanager\n)?def _windows_[A-Za-z0-9_]+\b.*?(?=^(?:@|def )|\Z))",
        r"(?ms:^    (?:@contextmanager\n    )?def _windows_[A-Za-z0-9_]+\b.*?(?=^    (?:@|def )|^\S|\Z))",
        r"(?ms:^            with _windows_lock\(handle, shared=shared\):.*?(?=^        else:))",
        r"(?ms:^    def _(?:opened|publish|physical)_native\b.*?(?=^    def |^\S|\Z))",
    }
    assert config["run"] == shared["run"]


def test_diff_gate_per_file_95_and_fail_closed_with_sibling_match(tmp_path):
    """Unmatched changed sibling files still fail even when another file matched; per-file 95% rejects 90%."""
    pytest.importorskip("diff_cover")
    core = tmp_path / "scripts/catchup_core"
    core.mkdir(parents=True)
    lines = "\n".join([f"V{i} = {i}" for i in range(10)]) + "\n"
    (core / "crypto.py").write_text(lines)
    (core / "sibling.py").write_text("S = 1\n")
    env = _env()
    env.update(GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_SYSTEM=os.devnull,
               GIT_AUTHOR_NAME="t", GIT_AUTHOR_EMAIL="t@example.invalid",
               GIT_COMMITTER_NAME="t", GIT_COMMITTER_EMAIL="t@example.invalid")
    for args in (["init", "-q", "-b", "main"], ["add", "."],
                 ["-c", "core.hooksPath=.git/no-hooks", "-c", "commit.gpgsign=false", "commit", "-qm", "base"],
                 ["update-ref", "refs/remotes/origin/main", "HEAD"]):
        subprocess.run(["git", *args], cwd=tmp_path, check=True, capture_output=True, env=env)
    # 9/10 lines hit on crypto.py -> 90% (>=85% overall, <95% per-file); sibling.py changed & unmeasured
    (core / "crypto.py").write_text("\n".join([f"V{i} = {i + 100}" for i in range(10)]) + "\n")
    (core / "sibling.py").write_text("S = 2\n")
    xml_lines = "".join(f'<line number="{i}" hits="{1 if i <= 9 else 0}"/>' for i in range(1, 11))
    cov_xml = tmp_path / "coverage.xml"
    cov_xml.write_text(
        f'<coverage><sources><source>{core.resolve().as_posix()}</source></sources>'
        f'<packages><package name="core"><classes><class filename="crypto.py" name="crypto"><lines>'
        f'{xml_lines}</lines></class></classes></package></packages></coverage>'
    )
    tool = REPO / "tools" / "check_diff_coverage.py"
    fail_sibling = subprocess.run(
        [sys.executable, str(tool), str(cov_xml), "--compare-branch=origin/main",
         "--include=scripts/catchup_core/*", "--fail-under=85"],
        cwd=tmp_path, capture_output=True, text=True, env=env, timeout=30,
    )
    assert fail_sibling.returncode != 0
    assert "sibling.py" in fail_sibling.stderr

    # Clean sibling back so only crypto.py (90%) differs: passes overall 85%, fails per-file 95%
    (core / "sibling.py").write_text("S = 1\n")
    pass_85 = subprocess.run(
        [sys.executable, str(tool), str(cov_xml), "--compare-branch=origin/main",
         "--include=scripts/catchup_core/*", "--fail-under=85"],
        cwd=tmp_path, capture_output=True, text=True, env=env, timeout=30,
    )
    assert pass_85.returncode == 0, pass_85.stderr
    fail_95 = subprocess.run(
        [sys.executable, str(tool), str(cov_xml), "--compare-branch=origin/main",
         "--include=scripts/catchup_core/*", "--fail-under=85",
         "--per-file-include=scripts/catchup_core/crypto.py", "--per-file-fail-under=95"],
        cwd=tmp_path, capture_output=True, text=True, env=env, timeout=30,
    )
    assert fail_95.returncode != 0
    assert "90.00%" in fail_95.stderr


@pytest.mark.parametrize("harness_hits", [0, 1])
def test_ci_harness_diff_checks_only_its_measured_modules(tmp_path, harness_hits):
    import yaml

    pytest.importorskip("diff_cover")
    scripts = tmp_path / "scripts"
    lib = scripts / "lib"
    core = scripts / "catchup_core"
    lib.mkdir(parents=True)
    core.mkdir()
    (lib / "credentials.py").write_text("VALUE = 1\n")
    (core / "renewal_authority.py").write_text("VALUE = 1\n")
    (tmp_path / "tools").mkdir()
    shutil.copy(REPO / "tools/check_diff_coverage.py", tmp_path / "tools/check_diff_coverage.py")
    shutil.copy(MAKEFILE, tmp_path / "Makefile")
    env = _env()
    env.update(GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_SYSTEM=os.devnull,
               GIT_AUTHOR_NAME="t", GIT_AUTHOR_EMAIL="t@example.invalid",
               GIT_COMMITTER_NAME="t", GIT_COMMITTER_EMAIL="t@example.invalid",
               DIFF_BASE="origin/main")
    for args in (["init", "-q", "-b", "main"], ["add", "."],
                 ["-c", "core.hooksPath=.git/no-hooks", "-c", "commit.gpgsign=false", "commit", "-qm", "base"],
                 ["update-ref", "refs/remotes/origin/main", "HEAD"]):
        subprocess.run(["git", *args], cwd=tmp_path, check=True, capture_output=True, env=env)
    (lib / "credentials.py").write_text("VALUE = 2\n")
    (core / "renewal_authority.py").write_text("VALUE = 2\n")
    (tmp_path / "coverage-harness.xml").write_text(
        f'<coverage><sources><source>{lib.resolve().as_posix()}</source></sources>'
        '<packages><package name="lib"><classes><class filename="credentials.py" name="credentials"><lines>'
        f'<line number="1" hits="{harness_hits}"/>'
        '</lines></class></classes></package></packages></coverage>')
    workflow = yaml.safe_load((REPO / ".github/workflows/ci.yml").read_text())
    step = next(step for step in workflow["jobs"]["core-harness"]["steps"]
                if step.get("name", "").startswith("Changed-line harness coverage"))
    script = step["run"].replace("python tools/check_diff_coverage.py",
                                 f'"{Path(sys.executable).as_posix()}" tools/check_diff_coverage.py')
    script = script.replace("PYTHON=python", f'PYTHON="{Path(sys.executable).as_posix()}"')
    result = subprocess.run([BASH, "-e", "-c", script], cwd=tmp_path, env=env,
                            capture_output=True, text=True, encoding="utf-8", timeout=30)
    output = result.stdout + result.stderr
    assert (result.returncode == 0) == bool(harness_hits), output
    assert "scripts/lib/credentials.py" in output
    assert "No lines with coverage information" not in output


@pytest.mark.parametrize("module", ["curated", "household", "retention"])
def test_core_security_modules_require_95_percent_changed_lines(tree, module):
    pytest.importorskip("diff_cover")
    core = tree / "scripts/catchup_core"
    core.mkdir()
    path = core / f"{module}.py"
    path.write_text("\n".join(f"V{i} = {i}" for i in range(10)) + "\n")
    env = _env()
    env.update(GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_SYSTEM=os.devnull,
               GIT_AUTHOR_NAME="t", GIT_AUTHOR_EMAIL="t@example.invalid",
               GIT_COMMITTER_NAME="t", GIT_COMMITTER_EMAIL="t@example.invalid")
    for args in (["init", "-q", "-b", "main"], ["add", "."],
                 ["-c", "core.hooksPath=.git/no-hooks", "-c", "commit.gpgsign=false", "commit", "-qm", "base"],
                 ["update-ref", "refs/remotes/origin/main", "HEAD"]):
        subprocess.run(["git", *args], cwd=tree, check=True, capture_output=True, env=env)
    path.write_text("\n".join(f"V{i} = {i + 100}" for i in range(10)) + "\n")
    lines = "".join(f'<line number="{i}" hits="{int(i <= 9)}"/>' for i in range(1, 11))
    (tree / "coverage.xml").write_text(
        f'<coverage><sources><source>{core.resolve().as_posix()}</source></sources>'
        f'<packages><package name="core"><classes><class filename="{module}.py" name="{module}"><lines>'
        f'{lines}</lines></class></classes></package></packages></coverage>')
    result = make(tree, "diff-coverage-check")
    assert result.returncode != 0, result.stdout + result.stderr
    assert f"scripts/catchup_core/{module}.py" in result.stderr
    assert "below 95%" in result.stderr


def test_hygiene_blocks_new_ticket_filenames_and_non_slow_sleeps(tmp_path):
    """AST hygiene rejects newly created wave/steal filenames and unapproved sleeps."""
    spec = importlib.util.spec_from_file_location("lint_hygiene", REPO / "tools" / "lint_test_hygiene.py")
    hygiene = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(hygiene)
    tests_dir = tmp_path / "tests"
    tests_dir.mkdir()
    (tests_dir / "test_new_wave2.py").write_text("def test_x():\n    assert True\n")
    (tests_dir / "test_good.py").write_text("import time\ndef test_sleep():\n    time.sleep(0.1)\n")
    errors = hygiene.scan_hygiene(tmp_path)
    assert any("test_new_wave2.py" in err and "forbidden" in err for err in errors)
    assert any("test_good.py" in err and "time.sleep()" in err for err in errors)
