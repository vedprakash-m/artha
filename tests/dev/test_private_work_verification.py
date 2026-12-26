"""Metadata-only local evidence for the explicitly reviewed private Work selection."""
from __future__ import annotations

import hashlib
import importlib.util
import json
import os
from pathlib import Path
import subprocess
import sys

import pytest

REPO = Path(__file__).resolve().parents[2]
spec = importlib.util.spec_from_file_location("private_runner", REPO / "tools/run_tests_isolated.py")
runner = importlib.util.module_from_spec(spec)
spec.loader.exec_module(runner)


@pytest.fixture
def source(tmp_path, monkeypatch):
    root = tmp_path / "source"
    root.mkdir()
    env = runner._git_env()
    env.update(GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_SYSTEM=os.devnull)
    subprocess.run(["git", "init", "-q"], cwd=root, env=env, check=True, capture_output=True)
    (root / ".gitignore").write_text(
        "scripts/work*\nscripts/schemas/\nscripts/lib/workiq_circuit_breaker.py\n"
        "scripts/lib/unreviewed.py\ntests/work/\nscratch/\n"
    )
    (root / "public.py").write_text("PUBLIC = 1\n")
    subprocess.run(["git", "add", ".gitignore", "public.py"], cwd=root, env=env,
                   check=True, capture_output=True)
    for rel in runner.PRIVATE_WORK_FILES:
        path = root / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("# synthetic code\n")
    (root / runner.PRIVATE_WORK_TEST).write_text(
        "def test_synthetic():\n    print('WORK_PAYLOAD_SENTINEL')\n    assert True\n")
    (root / "scripts/work/unreviewed.py").write_text("SECRET = 'DO NOT COPY'\n")
    schema = root / "scripts/schemas/briefing_block.py"
    schema.parent.mkdir(parents=True, exist_ok=True)
    schema.write_text("# synthetic schema\n")
    (schema.parent / "unreviewed.py").write_text("SECRET = 'DO NOT COPY'\n")
    breaker = root / "scripts/lib/workiq_circuit_breaker.py"
    breaker.parent.mkdir(parents=True, exist_ok=True)
    breaker.write_text("# synthetic breaker\n")
    (breaker.parent / "unreviewed.py").write_text("SECRET = 'DO NOT COPY'\n")
    (root / "tests/work/conftest.py").write_text("raise RuntimeError('private conftest')\n")
    workspace_parent = tmp_path / "external-workspaces"
    workspace_parent.mkdir()
    monkeypatch.setattr(runner.tempfile, "gettempdir", lambda: str(workspace_parent))
    return root


def test_default_does_not_copy_private_source(source, tmp_path):
    dest = tmp_path / "default"
    runner.build_workspace(source, dest)
    assert (dest / "public.py").exists()
    assert not (dest / runner.PRIVATE_WORK_TEST).exists()
    assert not (dest / "scripts/work_loop.py").exists()


def test_opt_in_copies_only_reviewed_private_files_and_binds_public_bytes(source, tmp_path):
    dest = tmp_path / "isolated"
    manifest = runner._private_manifest(source)
    runner._build_private_workspace(source, dest, manifest)
    assert (dest / "public.py").read_bytes() == (source / "public.py").read_bytes()
    for rel in runner.PRIVATE_WORK_FILES:
        assert (dest / rel).read_bytes() == (source / rel).read_bytes()
    assert not (dest / "tests/work/conftest.py").exists()
    assert not (dest / "scripts/work/unreviewed.py").exists()
    assert manifest["public.py"] == hashlib.sha256((dest / "public.py").read_bytes()).hexdigest()


def test_reflection_dependencies_are_explicitly_reviewed_and_copied(source, tmp_path):
    dependencies = ("scripts/work/ado_snapshot.py", "scripts/work/regenerate_reflections.py")
    for rel in dependencies:
        path = source / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("# synthetic reflection dependency\n")

    assert set(dependencies) <= set(runner.PRIVATE_WORK_FILES)
    manifest = runner._private_manifest(source)
    dest = tmp_path / "isolated"
    runner._build_private_workspace(source, dest, manifest)
    for rel in dependencies:
        assert (dest / rel).read_bytes() == (source / rel).read_bytes()
        assert manifest[rel] == hashlib.sha256((dest / rel).read_bytes()).hexdigest()


def test_briefing_schema_is_only_copied_with_reviewed_private_selection(source, tmp_path):
    schema = "scripts/schemas/briefing_block.py"
    ordinary = tmp_path / "ordinary"
    runner.build_workspace(source, ordinary, synthetic_only=True)
    assert not (ordinary / schema).exists()

    manifest = runner._private_manifest(source)
    assert schema in manifest
    private = tmp_path / "private"
    runner._build_private_workspace(source, private, manifest)
    assert (private / schema).read_bytes() == (source / schema).read_bytes()
    assert not (private / "scripts/schemas/unreviewed.py").exists()


def test_breaker_is_only_copied_with_reviewed_private_selection(source, tmp_path):
    breaker = "scripts/lib/workiq_circuit_breaker.py"
    ordinary = tmp_path / "ordinary"
    runner.build_workspace(source, ordinary, synthetic_only=True)
    assert not (ordinary / breaker).exists()

    manifest = runner._private_manifest(source)
    assert breaker in manifest
    private = tmp_path / "private"
    runner._build_private_workspace(source, private, manifest)
    assert (private / breaker).read_bytes() == (source / breaker).read_bytes()
    assert manifest[breaker] == hashlib.sha256((private / breaker).read_bytes()).hexdigest()
    assert not (private / "scripts/lib/unreviewed.py").exists()


@pytest.mark.parametrize('relative', ['state/templates/example.md', 'state/learned_procedures/example.md',
                                     'state/.gitkeep'])
def test_private_work_never_reads_or_copies_state_files(source, tmp_path, monkeypatch, relative):
    path = source / relative
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text('synthetic state sentinel')
    source_hash = runner._source_hash
    copy2 = runner.shutil.copy2

    def checked(root, rel):
        assert not rel.casefold().startswith('state/'), 'State File fingerprinted by private Work runner'
        return source_hash(root, rel)

    def checked_copy(src, dst, *args, **kwargs):
        relative_source = Path(src).relative_to(source)
        assert not relative_source.as_posix().casefold().startswith('state/'), (
            'State File copied by private Work runner'
        )
        return copy2(src, dst, *args, **kwargs)

    monkeypatch.setattr(runner, '_source_hash', checked)
    monkeypatch.setattr(runner.shutil, 'copy2', checked_copy)
    manifest = runner._private_manifest(source)
    destination = tmp_path / 'isolated'
    runner._build_private_workspace(source, destination, manifest)
    assert not list((destination / 'state').rglob('*'))
    assert relative not in manifest


@pytest.mark.parametrize("kind", ["missing", "private-change", "public-change", "symlink"])
def test_source_missing_changed_or_linked_refused(source, tmp_path, kind):
    manifest = runner._private_manifest(source)
    path = source / ("public.py" if kind == "public-change" else runner.PRIVATE_WORK_FILES[0])
    if kind == "missing":
        path.unlink()
    elif kind == "symlink":
        path.unlink()
        try:
            path.symlink_to(source / "public.py")
        except OSError:
            pytest.skip("host cannot create symlinks")
    else:
        path.write_text("changed\n")
    with pytest.raises(ValueError, match=r"changed\ source|linked\ path\ refused|missing\ source"):
        runner._build_private_workspace(source, tmp_path / "isolated", manifest)


def test_missing_private_file_refused_before_build(source):
    (source / runner.PRIVATE_WORK_FILES[0]).unlink()
    with pytest.raises(ValueError, match=r"missing\ source"):
        runner._private_manifest(source)


@pytest.mark.parametrize(
    "rel",
    ["../outside.py", str(REPO / "absolute.py")],
    ids=["parent", "absolute"],
)
def test_unsafe_source_names_refused(source, rel):
    with pytest.raises(ValueError, match=r"unsafe\ source\ path"):
        runner._source_hash(source, rel)


def test_git_enumeration_failure_is_bounded_and_no_evidence(source, tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(runner.subprocess, "run",
                        lambda *a, **k: subprocess.CompletedProcess(a, 1, b"", b"WORK_PAYLOAD_SENTINEL"))
    evidence = tmp_path / "git-error.json"
    assert runner.verify_private_work(source, evidence, []) == 2
    assert not evidence.exists()
    assert "WORK_PAYLOAD_SENTINEL" not in "".join(capsys.readouterr())


@pytest.mark.parametrize("kind", ["inside", "relative", "existing", "missing-parent", "traversal", "suffix"])
def test_unsafe_evidence_destinations_refused(source, tmp_path, kind):
    paths = {
        "inside": source / "evidence.json",
        "relative": Path("evidence.json"),
        "existing": tmp_path / "existing.json",
        "missing-parent": tmp_path / "absent/evidence.json",
        "traversal": tmp_path / "source/../evidence.json",
        "suffix": tmp_path / "evidence.py",
    }
    paths["existing"].write_text("keep")
    with pytest.raises(ValueError, match=r"destination\ inside\ checkout|missing\ evidence\ parent|unsafe\ evidence\ destination|unsafe\ local\ destination"):
        runner._evidence_path(paths[kind], source)
    assert paths["existing"].read_text() == "keep"


def test_symlink_evidence_parent_refused(source, tmp_path):
    link = tmp_path / "linked"
    try:
        link.symlink_to(tmp_path, target_is_directory=True)
    except OSError:
        pytest.skip("host cannot create symlinks")
    with pytest.raises(ValueError, match=r"linked\ path\ refused"):
        runner._evidence_path(link / "evidence.json", source)


@pytest.mark.parametrize("env_name", ["OneDrive", "OneDriveConsumer", "OneDriveCommercial"])
def test_evidence_under_known_sync_environment_root_refused(source, tmp_path, monkeypatch, env_name):
    sync = tmp_path / "example-sync"
    sync.mkdir()
    monkeypatch.setenv(env_name, str(sync))
    with pytest.raises(ValueError, match=r"synced\ evidence\ destination"):
        runner._evidence_path(sync / "record.json", source)


@pytest.mark.parametrize("name", ["OneDrive", "OneDrive - Example", "CloudStorage"])
def test_evidence_under_sync_ancestor_refused(source, tmp_path, name):
    folder = tmp_path / name / "nested"
    folder.mkdir(parents=True)
    with pytest.raises(ValueError, match=r"synced\ evidence\ destination"):
        runner._evidence_path(folder / "record.json", source)


def test_appdata_session_evidence_destination_remains_allowed(source, tmp_path):
    folder = tmp_path / "AppData" / "Roaming" / "copilot" / "session"
    folder.mkdir(parents=True)
    path = folder / "record.json"
    assert runner._evidence_path(path, source) == path.resolve()


def test_inaccessible_source_lstat_is_not_silently_false(source, monkeypatch):
    original = Path.lstat
    blocked = source / runner.PRIVATE_WORK_FILES[0]

    def lstat(path, *args, **kwargs):
        if path == blocked:
            raise PermissionError("inaccessible source")
        return original(path, *args, **kwargs)

    monkeypatch.setattr(Path, "lstat", lstat)
    with pytest.raises(PermissionError):
        runner._private_manifest(source)


def test_source_reparse_point_refused_even_when_not_reported_as_symlink(source, monkeypatch):
    from types import SimpleNamespace
    import stat

    original = Path.lstat
    blocked = source / runner.PRIVATE_WORK_FILES[0]

    def lstat(path, *args, **kwargs):
        if path == blocked:
            return SimpleNamespace(st_mode=stat.S_IFREG, st_file_attributes=stat.FILE_ATTRIBUTE_REPARSE_POINT)
        return original(path, *args, **kwargs)

    monkeypatch.setattr(Path, "lstat", lstat)
    with pytest.raises(ValueError, match=r"linked\ path\ refused"):
        runner._private_manifest(source)


@pytest.mark.parametrize("kind", ["inaccessible", "reparse-parent"])
def test_evidence_metadata_access_fails_closed(source, tmp_path, monkeypatch, kind):
    from types import SimpleNamespace
    import stat

    original = Path.lstat
    folder = tmp_path / "external"
    folder.mkdir()

    def lstat(path, *args, **kwargs):
        if path == folder:
            if kind == "inaccessible":
                raise PermissionError("inaccessible evidence parent")
            return SimpleNamespace(st_mode=stat.S_IFDIR, st_file_attributes=stat.FILE_ATTRIBUTE_REPARSE_POINT)
        return original(path, *args, **kwargs)

    monkeypatch.setattr(Path, "lstat", lstat)
    with pytest.raises(PermissionError if kind == "inaccessible" else ValueError):
        runner._evidence_path(folder / "record.json", source)


def test_nonregular_source_refused(source):
    path = source / runner.PRIVATE_WORK_FILES[0]
    path.unlink()
    path.mkdir()
    with pytest.raises(ValueError, match=r"missing\ source"):
        runner._private_manifest(source)


def test_non_directory_ancestor_refused(source, monkeypatch):
    from types import SimpleNamespace
    import stat

    original = Path.lstat

    def lstat(path, *args, **kwargs):
        if path == source:
            return SimpleNamespace(st_mode=stat.S_IFREG, st_file_attributes=0)
        return original(path, *args, **kwargs)

    monkeypatch.setattr(Path, "lstat", lstat)
    with pytest.raises(ValueError, match=r"non\-directory\ ancestor"):
        runner._private_manifest(source)


def test_relative_sync_environment_root_refused(source, tmp_path, monkeypatch):
    monkeypatch.setenv("OneDrive", "relative-sync")
    with pytest.raises(ValueError, match=r"invalid\ sync\ root"):
        runner._evidence_path(tmp_path / "evidence.json", source)


def test_non_directory_workspace_parent_refused(source, tmp_path, monkeypatch):
    parent = tmp_path / "not-a-directory"
    parent.write_text("regular file")
    monkeypatch.setattr(runner.tempfile, "gettempdir", lambda: str(parent))
    evidence = tmp_path / "record.json"
    assert runner.verify_private_work(source, evidence, []) == 2
    assert json.loads(evidence.read_text())["outcome"] == "refused"


@pytest.mark.parametrize("exit_code", [0, 1, 5, -9])
def test_outcome_exit_arguments_fingerprints_and_no_payload(source, tmp_path, monkeypatch, capsys, exit_code):
    evidence = tmp_path / "evidence.json"
    original = runner.subprocess.run
    monkeypatch.setenv("PYTEST_ADDOPTS", "--junitxml=UNSAFE_OUTPUT")
    monkeypatch.setenv("PYTEST_PLUGINS", "unreviewed_plugin")
    monkeypatch.setenv("ARTHA_PRIVATE_WORK_DIAGNOSTICS", "UNAPPROVED_OUTPUT")

    def execute(args, **kwargs):
        if args[0] == "git":
            return original(args, **kwargs)
        assert kwargs["stdout"] == subprocess.DEVNULL
        assert kwargs["stderr"] == subprocess.DEVNULL
        assert "PYTEST_ADDOPTS" not in kwargs["env"]
        assert "PYTEST_PLUGINS" not in kwargs["env"]
        assert "ARTHA_PRIVATE_WORK_DIAGNOSTICS" not in kwargs["env"]
        assert Path(kwargs["cwd"]).joinpath(runner.PRIVATE_WORK_TEST).exists()
        return subprocess.CompletedProcess(args, exit_code)

    monkeypatch.setattr(runner.subprocess, "run", execute)
    args = [runner.PRIVATE_WORK_TEST, "-q"]
    before_index = (source / ".git/index").read_bytes() if (source / ".git/index").exists() else None
    result = runner.verify_private_work(source, evidence, args)
    assert result == exit_code
    body = evidence.read_text()
    record = json.loads(body)
    assert record["outcome"] == ("passed" if exit_code == 0 else "failed")
    assert record["returncode"] == exit_code
    assert record["verification_exitcode"] == exit_code
    assert "diagnostics" not in record
    assert record["pytest_args"] == args
    assert record["command"] == [Path(sys.executable).name, "-m", "pytest",
                                 "-p", "no:cacheprovider", *args]
    assert record["runtime"]["python_version"] == sys.version
    assert record["runtime"]["executable_sha256"]
    assert runner.PRIVATE_WORK_TEST in record["sources"]
    assert str(source) not in body
    assert "WORK_PAYLOAD_SENTINEL" not in body + "".join(capsys.readouterr())
    assert before_index == ((source / ".git/index").read_bytes() if (source / ".git/index").exists() else None)
    assert not list(source.parent.joinpath("external-workspaces").iterdir())


def test_real_failed_test_output_is_not_emitted(source, tmp_path, capsys):
    (source / runner.PRIVATE_WORK_TEST).write_text(
        "def test_synthetic():\n    print('WORK_PAYLOAD_SENTINEL')\n"
        "    raise AssertionError('WORK_PAYLOAD_SENTINEL')\n")
    evidence = tmp_path / "failed.json"
    assert runner.verify_private_work(source, evidence, [runner.PRIVATE_WORK_TEST, "-q"]) == 1
    assert json.loads(evidence.read_text())["outcome"] == "failed"
    assert "WORK_PAYLOAD_SENTINEL" not in "".join(capsys.readouterr()) + evidence.read_text()


def _install_diagnostic_plugin(source):
    plugin = source / "tools" / "run_tests_isolated.py"
    plugin.parent.mkdir(parents=True)
    plugin.write_bytes((REPO / "tools" / "run_tests_isolated.py").read_bytes())


def test_diagnostic_uses_unique_absent_path_in_permitted_test_temp(source, tmp_path, monkeypatch):
    _install_diagnostic_plugin(source)
    isolation = source / "tests" / "_isolation.py"
    isolation.write_bytes((REPO / "tests" / "_isolation.py").read_bytes())
    (source / runner.PRIVATE_WORK_TEST).write_text(
        "from pathlib import Path\n"
        "import sys\n"
        "sys.path.insert(0, str(Path.cwd() / 'tests'))\n"
        "import _isolation\n"
        "_isolation.install_write_audit_hook()\n"
        "def test_synthetic():\n"
        "    pass\n"
    )
    evidence = tmp_path / "diagnostic-path.json"
    original_run = runner.subprocess.run

    def execute(args, **kwargs):
        if args[0] == "git":
            return original_run(args, **kwargs)
        diagnostic = Path(kwargs["env"][runner._DIAGNOSTIC_ENV])
        permitted = Path(kwargs["env"]["TEMP"])
        assert diagnostic.parent.is_relative_to(permitted)
        assert not diagnostic.exists()
        return original_run(args, **kwargs)

    monkeypatch.setattr(runner.subprocess, "run", execute)

    assert runner.verify_private_work(source, evidence, [], diagnose=True) == 0
    record = json.loads(evidence.read_text())
    assert record["outcome"] == "passed"
    assert record["diagnostics"] == []


def test_diagnostic_reports_only_numbered_cases_and_allowed_categories(source, tmp_path, capsys):
    _install_diagnostic_plugin(source)
    (source / runner.PRIVATE_WORK_TEST).write_text(
        "import pytest\n"
        "@pytest.fixture\n"
        "def broken_fixture():\n    raise PermissionError('WORK_PAYLOAD_SENTINEL')\n"
        "def test_WORK_PAYLOAD_SENTINEL():\n"
        "    print('WORK_PAYLOAD_SENTINEL')\n    assert False, 'WORK_PAYLOAD_SENTINEL'\n"
        "def test_missing():\n    raise FileNotFoundError('WORK_PAYLOAD_SENTINEL')\n"
        "def test_setup(broken_fixture):\n    pass\n"
        "def test_other():\n    raise RuntimeError('WORK_PAYLOAD_SENTINEL')\n"
    )
    evidence = tmp_path / "diagnostic.json"
    assert runner.verify_private_work(source, evidence, [], diagnose=True) == 1
    record = json.loads(evidence.read_text())
    assert record["outcome"] == "failed"
    expected = [
        {"case": "CASE-0001", "category": "call-assertion"},
        {"case": "CASE-0002", "category": "call-missing-file"},
        {"case": "CASE-0003", "category": "setup-permission"},
        {"case": "CASE-0004", "category": "call-other"},
    ]
    assert {item["category"] for item in record["diagnostics"]} == {item["category"] for item in expected}
    assert [item["case"] for item in record["diagnostics"]] == [item["case"] for item in expected]
    assert "WORK_PAYLOAD_SENTINEL" not in evidence.read_text() + "".join(capsys.readouterr())
    assert not list(source.parent.joinpath("external-workspaces").iterdir())


def test_diagnostic_reports_collection_failure_without_exception_text(source, tmp_path, capsys):
    _install_diagnostic_plugin(source)
    (source / runner.PRIVATE_WORK_TEST).write_text("raise ImportError('WORK_PAYLOAD_SENTINEL')\n")
    evidence = tmp_path / "collection.json"
    assert runner.verify_private_work(source, evidence, [], diagnose=True) != 0
    record = json.loads(evidence.read_text())
    assert record["diagnostics"] == [{"case": "COLLECTION", "category": "collection-error"}]
    assert "WORK_PAYLOAD_SENTINEL" not in evidence.read_text() + "".join(capsys.readouterr())


def test_diagnostic_reports_session_failure_when_no_tests_collected(source, tmp_path):
    _install_diagnostic_plugin(source)
    (source / runner.PRIVATE_WORK_TEST).write_text("# no tests collected\n")
    evidence = tmp_path / "empty.json"
    assert runner.verify_private_work(source, evidence, [], diagnose=True) == 5
    record = json.loads(evidence.read_text())
    assert record["outcome"] == "failed"
    assert record["diagnostics"] == [{"case": "SESSION", "category": "session-error"}]


def test_diagnostic_plugin_classifies_failures_without_exposing_messages(tmp_path, monkeypatch):
    from types import SimpleNamespace

    class NetworkAccessError(Exception):
        pass

    monkeypatch.setitem(sys.modules, "_isolation", SimpleNamespace(NetworkAccessError=NetworkAccessError))
    destination = tmp_path / "diagnostics.json"
    monkeypatch.setenv(runner._DIAGNOSTIC_ENV, str(destination))
    plugins = {}
    manager = SimpleNamespace(register=lambda plugin, name: plugins.update({name: plugin}))
    runner.pytest_configure(SimpleNamespace(pluginmanager=manager))
    plugin = plugins["artha-private-work-diagnostics"]
    secret = "WORK_PAYLOAD_SENTINEL"
    errors = [
        (NetworkAccessError(secret), "call-network-guard"),
        (AssertionError(secret), "call-assertion"),
        (pytest.fail.Exception(secret), "call-assertion"),
        (FileNotFoundError(secret), "call-missing-file"),
        (PermissionError(secret), "call-permission"),
        (TimeoutError(secret), "call-timeout"),
        (subprocess.TimeoutExpired(secret, 1), "call-timeout"),
        (ImportError(secret), "call-import"),
        (OSError(secret), "call-os-error"),
        (RuntimeError(secret), "call-other"),
    ]
    items = [object() for _ in errors]
    plugin.pytest_collection_modifyitems(items)

    def report(item, error, *, failed=True, when="call"):
        call = SimpleNamespace(excinfo=SimpleNamespace(value=error), when=when)
        hook = plugin.pytest_runtest_makereport(item, call)
        next(hook)
        with pytest.raises(StopIteration):
            hook.send(SimpleNamespace(get_result=lambda: SimpleNamespace(failed=failed)))

    for item, (error, _) in zip(items, errors):
        report(item, error)
    report(items[0], None, failed=False)
    report(object(), RuntimeError(secret))
    plugin.pytest_collectreport(SimpleNamespace(failed=True))
    plugin.pytest_internalerror()
    plugin.pytest_sessionfinish(SimpleNamespace(exitstatus=1))
    failures = runner._read_private_diagnostics(destination)
    assert failures == [
        *[{"case": f"CASE-{i:04d}", "category": category}
          for i, (_, category) in enumerate(errors, 1)],
        {"case": "SESSION", "category": "session-error"},
        {"case": "COLLECTION", "category": "collection-error"},
        {"case": "SESSION", "category": "session-error"},
    ]
    assert secret not in destination.read_text()


def test_diagnostic_case_numbers_follow_source_order_not_execution_order(tmp_path, monkeypatch):
    from types import SimpleNamespace

    destination = tmp_path / "diagnostics.json"
    monkeypatch.setenv(runner._DIAGNOSTIC_ENV, str(destination))
    plugins = {}
    runner.pytest_configure(SimpleNamespace(pluginmanager=SimpleNamespace(
        register=lambda plugin, name: plugins.update({name: plugin}))))
    plugin = plugins["artha-private-work-diagnostics"]

    class Item:
        def __init__(self, line, name):
            self.location = ("synthetic.py", line, name)
            self.nodeid = f"synthetic.py::{name}"

    first = Item(10, "first")
    second = Item(20, "second")
    plugin.pytest_collection_modifyitems([second, first])

    def fail(item, error):
        hook = plugin.pytest_runtest_makereport(item, SimpleNamespace(excinfo=SimpleNamespace(value=error), when="call"))
        next(hook)
        with pytest.raises(StopIteration):
            hook.send(SimpleNamespace(get_result=lambda: SimpleNamespace(failed=True)))

    fail(second, FileNotFoundError("private"))
    fail(first, AssertionError("private"))
    plugin.pytest_sessionfinish(SimpleNamespace(exitstatus=1))
    assert runner._read_private_diagnostics(destination) == [
        {"case": "CASE-0001", "category": "call-assertion"},
        {"case": "CASE-0002", "category": "call-missing-file"},
    ]


def test_diagnostic_same_line_cases_use_internal_nodeid_tiebreaker(tmp_path, monkeypatch):
    from types import SimpleNamespace

    destination = tmp_path / "diagnostics.json"
    monkeypatch.setenv(runner._DIAGNOSTIC_ENV, str(destination))
    plugins = {}
    runner.pytest_configure(SimpleNamespace(pluginmanager=SimpleNamespace(
        register=lambda plugin, name: plugins.update({name: plugin}))))
    plugin = plugins["artha-private-work-diagnostics"]

    class Item:
        def __init__(self, name):
            self.location = ("synthetic.py", 10, name)
            self.nodeid = f"synthetic.py::{name}"

    first, second = Item("a"), Item("z")
    plugin.pytest_collection_modifyitems([second, first])
    assert plugin.cases[first] == "CASE-0001"
    assert plugin.cases[second] == "CASE-0002"
    plugin.pytest_sessionfinish(SimpleNamespace(exitstatus=0))
    assert "synthetic.py" not in destination.read_text()


def test_diagnostic_plugin_requires_opt_in_and_bounds_collection(tmp_path, monkeypatch):
    from types import SimpleNamespace

    plugins = {}
    manager = SimpleNamespace(register=lambda plugin, name: plugins.update({name: plugin}))
    config = SimpleNamespace(pluginmanager=manager)
    monkeypatch.delenv(runner._DIAGNOSTIC_ENV, raising=False)
    runner.pytest_configure(config)
    assert not plugins
    destination = tmp_path / "diagnostics.json"
    monkeypatch.setenv(runner._DIAGNOSTIC_ENV, str(destination))
    runner.pytest_configure(config)
    plugin = plugins["artha-private-work-diagnostics"]
    with pytest.raises(pytest.UsageError):
        plugin.pytest_collection_modifyitems([object()] * 10000)
    plugin.pytest_sessionfinish(SimpleNamespace(exitstatus=5))
    assert runner._read_private_diagnostics(destination) == [
        {"case": "SESSION", "category": "session-error"}
    ]


@pytest.mark.parametrize(
    "kind", ["missing", "untrusted-case", "untrusted-category", "extra-field",
             "oversized", "inconsistent-success", "inconsistent-failure",
             "invalid-schema", "invalid-entry-type"],
)
def test_diagnostic_refuses_missing_or_untrusted_data(source, tmp_path, monkeypatch, capsys, kind):
    original = runner.subprocess.run

    def execute(args, **kwargs):
        if args[0] == "git":
            return original(args, **kwargs)
        assert kwargs["stdout"] == subprocess.DEVNULL
        assert kwargs["stderr"] == subprocess.DEVNULL
        path = Path(kwargs["env"]["ARTHA_PRIVATE_WORK_DIAGNOSTICS"])
        entry = {"case": "CASE-0001", "category": "call-assertion"}
        if kind == "untrusted-case":
            entry["case"] = "WORK_PAYLOAD_SENTINEL"
        elif kind == "untrusted-category":
            entry["category"] = "WORK_PAYLOAD_SENTINEL"
        elif kind == "extra-field":
            entry["extra"] = "WORK_PAYLOAD_SENTINEL"
        elif kind == "invalid-entry-type":
            entry["case"] = 1
        if kind == "oversized":
            path.write_text("WORK_PAYLOAD_SENTINEL" * 10000)
        elif kind != "missing":
            failures = [] if kind == "inconsistent-failure" else [entry]
            schema = "invalid" if kind == "invalid-schema" else "artha.private-work-diagnostic.v1"
            path.write_text(json.dumps({"schema": schema, "failures": failures}))
        return subprocess.CompletedProcess(args, 1 if kind == "inconsistent-failure" else 0)

    monkeypatch.setattr(runner.subprocess, "run", execute)
    evidence = tmp_path / "refused-diagnostic.json"
    assert runner.verify_private_work(source, evidence, [], diagnose=True) == 2
    record = json.loads(evidence.read_text())
    assert record["outcome"] == "refused"
    assert "diagnostics" not in record
    assert "WORK_PAYLOAD_SENTINEL" not in evidence.read_text() + "".join(capsys.readouterr())
    assert not list(source.parent.joinpath("external-workspaces").iterdir())


def test_diagnostic_refuses_hardlinked_file(tmp_path):
    original = tmp_path / "original.json"
    original.write_text('{"schema":"artha.private-work-diagnostic.v1","failures":[]}')
    linked = tmp_path / "diagnostic.json"
    try:
        os.link(original, linked)
    except OSError:
        pytest.skip("host cannot create hardlinks")
    with pytest.raises(ValueError, match=r"invalid\ private\ diagnostic"):
        runner._read_private_diagnostics(linked)


def test_diagnostic_refuses_a_file_replaced_after_inspection(tmp_path, monkeypatch):
    from types import SimpleNamespace

    path = tmp_path / "diagnostic.json"
    path.write_text('{"schema":"artha.private-work-diagnostic.v1","failures":[]}')
    actual = path.stat()
    monkeypatch.setattr(runner, "_no_links", lambda _path: SimpleNamespace(
        st_mode=actual.st_mode, st_nlink=1, st_dev=actual.st_dev, st_ino=actual.st_ino + 1))
    with pytest.raises(ValueError, match="changed private diagnostic"):
        runner._read_private_diagnostics(path)


def test_main_routes_diagnostics_only_when_explicitly_requested(monkeypatch, tmp_path):
    calls = []

    def verify(root, evidence, args, *, diagnose=False):
        calls.append((root, evidence, args, diagnose))
        return 7

    monkeypatch.setattr(runner, "verify_private_work", verify)
    path = tmp_path / "record.json"
    assert runner.main(["--private-work", "--evidence", str(path), "--diagnose"]) == 7
    assert calls == [(REPO, path, [], True)]


@pytest.mark.parametrize("args", [["--diagnose"], ["--private-work", "--evidence", "x.json",
                                                   "--diagnose", "--diagnose"]])
def test_main_refuses_diagnostics_without_unique_private_opt_in(args):
    assert runner.main(args) == 2


@pytest.mark.parametrize("copy_changed", [False, True])
def test_source_changed_during_test_cannot_produce_success(source, tmp_path, monkeypatch, copy_changed):
    original = runner.subprocess.run

    def execute(args, **kwargs):
        if args[0] == "git":
            return original(args, **kwargs)
        code = Path(kwargs["cwd"]) if copy_changed else source
        (code / "public.py").write_text("changed during test\n")
        return subprocess.CompletedProcess(args, 0)

    monkeypatch.setattr(runner.subprocess, "run", execute)
    evidence = tmp_path / "changed.json"
    assert runner.verify_private_work(source, evidence, [runner.PRIVATE_WORK_TEST]) == 2
    assert json.loads(evidence.read_text())["outcome"] == "refused"


@pytest.mark.parametrize("kind", ["onedrive-temp", "environment-sync", "checkout", "linked-parent"])
def test_unsafe_workspace_parent_refused_before_any_source_copy(source, tmp_path, monkeypatch, kind):
    parent = tmp_path / ("OneDrive" if kind == "onedrive-temp" else "external-workspaces")
    parent.mkdir(exist_ok=True)
    if kind == "environment-sync":
        monkeypatch.setenv("OneDriveCommercial", str(parent))
    elif kind == "checkout":
        parent = source
    elif kind == "linked-parent":
        link = tmp_path / "linked-workspaces"
        try:
            link.symlink_to(parent, target_is_directory=True)
        except OSError:
            pytest.skip("host cannot create symlinks")
        parent = link
    monkeypatch.setenv("TEMP", str(parent))
    monkeypatch.setattr(runner.tempfile, "gettempdir", lambda: str(parent))
    copied = []
    monkeypatch.setattr(runner, "_build_private_workspace", lambda *args: copied.append(args))
    evidence = tmp_path / "unsafe-workspace.json"
    assert runner.verify_private_work(source, evidence, []) == 2
    assert json.loads(evidence.read_text())["outcome"] == "refused"
    assert not copied
    assert not list(parent.glob("artha-private-*"))


def test_external_default_workspace_does_not_depend_on_checkout_scratch_ignore(source, tmp_path, monkeypatch):
    (source / ".gitignore").write_text("scripts/work*\ntests/work/\n")
    evidence = tmp_path / "external.json"
    original = runner.subprocess.run

    def execute(args, **kwargs):
        if args[0] == "git":
            return original(args, **kwargs)
        workspace = Path(kwargs["cwd"]).parent
        assert workspace.parent == Path(runner.tempfile.gettempdir())
        assert not workspace.is_relative_to(source)
        return subprocess.CompletedProcess(args, 0)

    monkeypatch.setattr(runner.subprocess, "run", execute)
    assert runner.verify_private_work(source, evidence, []) == 0
    assert not (source / "scratch").exists()
    assert not list(source.parent.joinpath("external-workspaces").iterdir())


def test_cleanup_failure_is_nonzero_and_never_success_shaped(source, tmp_path, monkeypatch, capsys):
    evidence = tmp_path / "cleanup.json"
    original_run = runner.subprocess.run
    original_cleanup = runner.shutil.rmtree
    retained = []

    def execute(args, **kwargs):
        if args[0] == "git":
            return original_run(args, **kwargs)
        return subprocess.CompletedProcess(args, 0)

    def cleanup(path, **kwargs):
        retained.append(path)
        raise OSError("WORK_PAYLOAD_SENTINEL")

    monkeypatch.setattr(runner.subprocess, "run", execute)
    monkeypatch.setattr(runner.shutil, "rmtree", cleanup)
    try:
        assert runner.verify_private_work(source, evidence, []) == 2
        record = json.loads(evidence.read_text())
        assert record["outcome"] == "cleanup-failed"
        assert record["returncode"] == 0
        assert record["verification_exitcode"] == 2
        assert retained[0].exists()
        assert "WORK_PAYLOAD_SENTINEL" not in evidence.read_text() + "".join(capsys.readouterr())
    finally:
        for path in retained:
            original_cleanup(path)


@pytest.mark.skipif(os.name != "nt", reason="Windows trailing-dot paths are platform-specific")
def test_private_workspace_cleanup_removes_trailing_dot_file(source, tmp_path, monkeypatch):
    evidence = tmp_path / "cleanup-trailing-dot.json"
    original_run = runner.subprocess.run
    workspace_parent = Path(runner.tempfile.gettempdir())
    created = []

    def execute(args, **kwargs):
        if args[0] == "git":
            return original_run(args, **kwargs)
        workspace = Path(kwargs["cwd"]).parent
        created.append(workspace)
        Path("\\\\?\\" + str(workspace / "trailing.")).write_text("synthetic")
        return subprocess.CompletedProcess(args, 0)

    monkeypatch.setattr(runner.subprocess, "run", execute)
    try:
        assert runner.verify_private_work(source, evidence, []) == 0
        assert not list(workspace_parent.iterdir())
    finally:
        for workspace in created:
            Path("\\\\?\\" + str(workspace / "trailing.")).unlink(missing_ok=True)
            if workspace.exists():
                runner.shutil.rmtree(workspace)


def test_new_source_during_copy_is_not_unfingerprinted(source, tmp_path, monkeypatch):
    manifest = runner._private_manifest(source)
    original = runner.build_workspace

    def build(root, dest, *, synthetic_only=False, private_work=False):
        (root / "late.py").write_text("LATE = 1\n")
        return original(
            root, dest, synthetic_only=synthetic_only, private_work=private_work,
        )

    monkeypatch.setattr(runner, "build_workspace", build)
    with pytest.raises(ValueError, match=r"unfingerprinted\ copied\ source"):
        runner._build_private_workspace(source, tmp_path / "isolated", manifest)


def test_child_launch_error_records_refusal_not_success(source, tmp_path, monkeypatch):
    original = runner.subprocess.run

    def execute(args, **kwargs):
        if args[0] == "git":
            return original(args, **kwargs)
        raise OSError("WORK_PAYLOAD_SENTINEL")

    monkeypatch.setattr(runner.subprocess, "run", execute)
    evidence = tmp_path / "error.json"
    assert runner.verify_private_work(source, evidence, []) == 2
    record = json.loads(evidence.read_text())
    assert record["outcome"] == "refused"
    assert record["returncode"] is None
    assert "WORK_PAYLOAD_SENTINEL" not in evidence.read_text()


def test_evidence_created_during_run_is_not_overwritten(source, tmp_path, monkeypatch):
    evidence = tmp_path / "race.json"
    original = runner.subprocess.run

    def execute(args, **kwargs):
        if args[0] == "git":
            return original(args, **kwargs)
        evidence.write_text("KEEP")
        return subprocess.CompletedProcess(args, 0)

    monkeypatch.setattr(runner.subprocess, "run", execute)
    assert runner.verify_private_work(source, evidence, []) == 2
    assert evidence.read_text() == "KEEP"


@pytest.mark.parametrize("args", [["--private-work"], ["--private-work", "--evidence"]])
def test_main_requires_explicit_evidence_destination(args):
    assert runner.main(args) == 2


def test_main_routes_only_explicit_opt_in(monkeypatch, tmp_path):
    calls = []
    monkeypatch.setattr(runner, "verify_private_work",
                        lambda *args: calls.append(args) or 7)
    path = tmp_path / "record.json"
    assert runner.main(["--private-work", "--evidence", str(path)]) == 7
    assert calls == [(REPO, path, [])]


@pytest.mark.parametrize("args", [["tests"], ["--junitxml=secret.xml"], [runner.__name__]])
def test_unreviewed_selection_or_output_option_refused(source, tmp_path, args):
    evidence = tmp_path / "evidence.json"
    assert runner.verify_private_work(source, evidence, args) == 2
    assert not evidence.exists()
