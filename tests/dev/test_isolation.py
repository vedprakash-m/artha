"""WP-00 hermetic-test contract (WP00.AC1-AC3).

These tests describe the isolation guarantees that ``tests/conftest.py`` must
install before any other test module is imported.
"""
from __future__ import annotations

import os
import socket
import subprocess
import tempfile
from pathlib import Path

import pytest

import _isolation as iso


def test_home_is_isolated_from_real_home():
    real_home = Path(os.environ["ARTHA_TEST_REAL_HOME"])
    assert Path.home() != real_home
    assert Path.home().parent.resolve() == Path(tempfile.gettempdir()).resolve()
    assert Path.home().name.startswith('artha-test-home-')
    assert Path(os.path.expanduser("~")) == Path.home()


def test_local_dir_points_into_isolated_home():
    assert Path(os.environ["ARTHA_LOCAL_DIR"]).is_relative_to(Path.home())


def test_keyring_backend_is_null():
    assert os.environ["PYTHON_KEYRING_BACKEND"] == "keyring.backends.null.Keyring"


def test_credential_env_vars_are_scrubbed():
    leaked = [k for k in os.environ if iso.looks_like_credential_env(k)]
    assert leaked == []


def test_external_connect_is_blocked():
    with pytest.raises(iso.NetworkAccessError):
        socket.create_connection(("example.com", 80), timeout=1)


def test_external_dns_is_blocked():
    with pytest.raises(iso.NetworkAccessError):
        socket.getaddrinfo("example.com", 443)


@pytest.mark.parametrize("command", [
    ["npx", "-y", "@microsoft/workiq@0.4.1", "ask", "-q", "synthetic"],
    ["npx", "-y", "@microsoft/workiq", "ask"],
    ["npx", "-y", "workiq", "ask"],
    [r"C:\Program Files\nodejs\npx.CMD", "-y", "@microsoft/workiq@0.4.1", "ask"],
    [r"C:\tools\workiq.exe", "ask", "-q", "synthetic"],
    r'"C:\tools\workiq.exe" ask -q synthetic',
    "npx -y @microsoft/workiq@0.4.1 ask",
    "npx -y workiq@0.4.1 ask",
])
def test_workiq_subprocess_is_refused_before_spawn(monkeypatch, command):
    def unexpected_spawn(*args, **kwargs):
        raise AssertionError("subprocess was spawned")

    monkeypatch.setattr(subprocess.Popen, "_execute_child", unexpected_spawn)
    with pytest.raises(iso.NetworkAccessError, match="WorkIQ"):
        subprocess.Popen(command)


def test_workiq_executable_override_is_refused_before_spawn(monkeypatch):
    def unexpected_spawn(*args, **kwargs):
        raise AssertionError("subprocess was spawned")

    monkeypatch.setattr(subprocess.Popen, "_execute_child", unexpected_spawn)
    with pytest.raises(iso.NetworkAccessError, match="WorkIQ"):
        subprocess.Popen(["placeholder"], executable=r"C:\tools\workiq.exe")


def test_workiq_argument_does_not_block_an_unrelated_process():
    import sys
    result = subprocess.run(
        [sys.executable, "-c", "pass", "workiq"], capture_output=True, timeout=30,
    )
    assert result.returncode == 0


def test_loopback_connect_is_allowed():
    server = socket.socket()
    try:
        server.bind(("127.0.0.1", 0))
        server.listen(1)
    except PermissionError as exc:
        pytest.skip(f"environment sandbox blocks loopback bind: {exc}")
    try:
        try:
            client = socket.create_connection(server.getsockname(), timeout=2)
            client.close()
        except PermissionError as exc:
            pytest.skip(f"environment sandbox blocks loopback connect: {exc}")
    finally:
        server.close()


@pytest.mark.parametrize(
    "host,allowed",
    [
        ("127.0.0.1", True),
        ("localhost", True),
        ("::1", True),
        ("example.com", False),
        ("10.0.0.5", False),
        ("8.8.8.8", False),
    ],
)
def test_host_policy(host, allowed):
    assert iso.is_loopback_host(host) is allowed


def test_protected_snapshot_detects_modify_add_and_delete(tmp_path):
    (tmp_path / "state").mkdir()
    keep = tmp_path / "state" / "a.md"
    gone = tmp_path / "state" / "b.md"
    keep.write_text("one")
    gone.write_text("two")
    snap = iso.ProtectedSnapshot.take(tmp_path, ["state"])

    keep.write_text("changed")
    gone.unlink()
    (tmp_path / "state" / "c.md").write_text("new")

    changes = snap.diff()
    assert changes == {
        "modified": ["state/a.md"],
        "deleted": ["state/b.md"],
        "added": ["state/c.md"],
    }


def test_protected_snapshot_clean_when_untouched(tmp_path):
    (tmp_path / "briefings").mkdir()
    (tmp_path / "briefings" / "x.md").write_text("x")
    snap = iso.ProtectedSnapshot.take(tmp_path, ["briefings"])
    assert snap.diff() == {"modified": [], "deleted": [], "added": []}


def test_protected_snapshot_ignores_missing_roots(tmp_path):
    snap = iso.ProtectedSnapshot.take(tmp_path, ["state", "tmp"])
    assert snap.diff() == {"modified": [], "deleted": [], "added": []}


def test_native_household_apis_are_denied_before_collection():
    with pytest.raises(ModuleNotFoundError):
        import EventKit  # noqa: F401
    with pytest.raises(ModuleNotFoundError):
        import Contacts  # noqa: F401
    with pytest.raises(ModuleNotFoundError):
        import ScriptingBridge  # noqa: F401


def test_minimal_child_environment_still_uses_the_null_credential_backend():
    import subprocess
    import sys
    result = subprocess.run([sys.executable, '-c',
        "import os; print(os.environ.get('PYTHON_KEYRING_BACKEND'))"],
        env={}, capture_output=True, text=True)
    assert result.returncode == 0 and result.stdout.strip() == iso.NULL_KEYRING


def test_stat_diff_reports_a_change_made_after_the_marker_was_taken(tmp_path):
    (tmp_path / "state").mkdir()
    (tmp_path / "state" / "a.md").write_text("one")
    snap = iso.ProtectedSnapshot.take(tmp_path, ["state"])
    marker = snap.stat_marker()
    assert snap.stat_diff(marker) == {"modified": [], "deleted": [], "added": []}
    (tmp_path / "state" / "a.md").write_text("longer text")
    (tmp_path / "state" / "new.md").write_text("x")
    assert snap.stat_diff(marker) == {"modified": ["state/a.md"], "deleted": [], "added": ["state/new.md"]}


def test_a_module_that_touches_a_production_path_fails_with_its_own_name(tmp_path):
    """Given a throw-away checkout copy, when one test module writes under state/, then that module errors."""
    import shutil
    import subprocess
    import sys
    repo = Path(__file__).resolve().parents[2]
    work = tmp_path / "checkout"
    (work / "tests").mkdir(parents=True)
    for name in ("conftest.py", "_isolation.py"):
        shutil.copy(repo / "tests" / name, work / "tests" / name)
    (work / "state").mkdir()
    (work / "state" / "keep.md").write_text("synthetic")
    (work / "scripts").mkdir()
    (work / "tests" / "dev").mkdir()
    (work / "tests" / "dev" / "test_writer.py").write_text(
        "from pathlib import Path\n\ndef test_writes():\n"
        "    (Path(__file__).resolve().parents[2] / 'state' / 'keep.md').write_text('changed by a test')\n")
    done = subprocess.run([sys.executable, "-m", "pytest", "tests/dev/test_writer.py", "-q", "-p", "no:cacheprovider"],
                          cwd=work, capture_output=True, text=True, timeout=120,
                          env={**os.environ, "ARTHA_ALLOW_INPLACE_TESTS": "1"})
    assert done.returncode != 0
    assert "test_writer changed production paths" in done.stdout and "state/keep.md" in done.stdout


def test_write_audit_hook_blocks_outside_writes_in_subprocess(tmp_path):
    """Verify sys.addaudithook blocks open/rename/replace/mkdir targeting paths outside allowlisted roots."""
    import sys

    allowed = tmp_path / "allowed"
    forbidden = tmp_path / "forbidden"
    allowed.mkdir()
    forbidden.mkdir()
    code = (
        "import os\n"
        "from pathlib import Path\n"
        "import _isolation as iso\n"
        f"allowed, forbidden = Path({str(allowed)!r}), Path({str(forbidden)!r})\n"
        "iso.install_write_audit_hook(allowed_roots=(allowed,))\n"
        "for op in (\n"
        "    lambda: (forbidden / 'x.txt').write_text('no'),\n"
        "    lambda: os.mkdir(forbidden / 'sub'),\n"
        "    lambda: ((allowed / 'tmp.txt').write_text('ok'), os.replace(allowed / 'tmp.txt', forbidden / 'moved.txt')),\n"
        "):\n"
        "    try:\n"
        "        op()\n"
        "    except PermissionError:\n"
        "        continue\n"
        "    raise AssertionError('write outside allowed root succeeded')\n"
        "print('BLOCKED_OK')\n"
    )
    env = {
        **os.environ,
        "PYTHONPATH": str(Path(__file__).resolve().parents[1]),
        "TMPDIR": str(allowed),
        "TMP": str(allowed),
        "TEMP": str(allowed),
    }
    res = subprocess.run([sys.executable, "-c", code], cwd=allowed, env=env, capture_output=True, text=True, timeout=30)
    assert res.returncode == 0, res.stderr
    assert "BLOCKED_OK" in res.stdout


def test_write_audit_hook_does_not_normcase_case_variant_siblings(tmp_path):
    """Model Windows normcase against distinct directories on a case-sensitive filesystem."""
    import sys

    allowed = tmp_path / "Allowed"
    forbidden = tmp_path / "forbidden"
    allowed.mkdir()
    forbidden.mkdir()
    code = (
        "import os\n"
        "from pathlib import Path\n"
        "import _isolation as iso\n"
        f"allowed = Path({str(allowed)!r})\n"
        f"forbidden = Path({str(forbidden)!r})\n"
        f"sibling = Path({str(tmp_path / 'allowed')!r})\n"
        "realpath = os.path.realpath\n"
        "def synthetic_realpath(value, *, strict=False):\n"
        "    text = os.fspath(value)\n"
        "    if text.startswith(str(forbidden)):\n"
        "        return str(sibling) + text[len(str(forbidden)):]\n"
        "    return realpath(value, strict=strict)\n"
        "os.path.realpath = synthetic_realpath\n"
        "samefile = os.path.samefile\n"
        "def synthetic_samefile(left, right):\n"
        "    pair = {os.fspath(left), os.fspath(right)}\n"
        "    if str(sibling) in pair and str(allowed) in pair:\n"
        "        return False\n"
        "    return samefile(left, right)\n"
        "os.path.samefile = synthetic_samefile\n"
        "os.path.normcase = lambda value: str(value).lower()\n"
        "iso.install_write_audit_hook(allowed_roots=(allowed,))\n"
        "try:\n"
        "    (forbidden / 'blocked.txt').write_text('no')\n"
        "except PermissionError:\n"
        "    print('BLOCKED')\n"
        "else:\n"
        "    raise AssertionError('case-variant sibling was admitted')\n"
    )
    env = {
        **os.environ,
        "PYTHONPATH": str(Path(__file__).resolve().parents[1]),
        "TMPDIR": str(allowed),
        "TMP": str(allowed),
        "TEMP": str(allowed),
    }

    result = subprocess.run(
        [sys.executable, "-c", code], cwd=allowed, env=env,
        capture_output=True, text=True, timeout=30,
    )

    assert result.returncode == 0, result.stderr
    assert "BLOCKED" in result.stdout


def test_resolved_path_within_roots_uses_real_path_identity(tmp_path, monkeypatch):
    allowed = tmp_path / "Allowed"
    alias = tmp_path / "alias"
    sibling = tmp_path / "allowed"

    def synthetic_samefile(left, right):
        if Path(left) == sibling and Path(right) == allowed:
            return False
        return Path(left) == alias and Path(right) == allowed

    monkeypatch.setattr(os.path, "samefile", synthetic_samefile)

    assert iso._resolved_path_within_roots(  # noqa: SLF001
        str(allowed / "new.txt"), (str(allowed),)
    )
    assert iso._resolved_path_within_roots(  # noqa: SLF001
        str(alias / "new.txt"), (str(allowed),)
    )
    assert not iso._resolved_path_within_roots(  # noqa: SLF001
        str(sibling / "new.txt"), (str(allowed),)
    )

    def unavailable_samefile(_left, _right):
        raise OSError("identity unavailable")

    monkeypatch.setattr(os.path, "samefile", unavailable_samefile)
    assert not iso._resolved_path_within_roots(  # noqa: SLF001
        str(sibling / "new.txt"), (str(allowed),)
    )


def test_installed_write_audit_hook_allows_resolved_temp_write(tmp_path):
    target = tmp_path / "allowed.txt"

    target.write_text("synthetic")

    assert target.read_text() == "synthetic"


def test_explicit_xml_target_uses_path_identity(tmp_path, monkeypatch):
    target = tmp_path / "Coverage.xml"
    sibling = tmp_path / "coverage.xml"
    target.write_text("")
    sibling.write_text("")

    monkeypatch.setattr(os.path, "samefile", lambda _left, _right: False)
    assert iso._same_file_path(str(sibling), (target,)) is False  # noqa: SLF001

    def samefile(left, right):
        return {Path(left), Path(right)} == {target, sibling}

    monkeypatch.setattr(os.path, "samefile", samefile)
    assert iso._same_file_path(str(sibling), (target,))  # noqa: SLF001

    def unavailable_samefile(_left, _right):
        raise OSError("identity unavailable")

    monkeypatch.setattr(os.path, "samefile", unavailable_samefile)
    assert iso._same_file_path(str(sibling), (target,)) is False  # noqa: SLF001


def test_allowed_root_normalization_preserves_literal_trailing_backslash(monkeypatch):
    root = r"/synthetic/directory\\"
    monkeypatch.setattr(iso, "_IS_WINDOWS", False)

    assert iso._normalize_allowed_roots((root,)) == (root,)  # noqa: SLF001
    assert iso._strip_extended_path_prefix(root) == root  # noqa: SLF001

    monkeypatch.setattr(iso, "_IS_WINDOWS", True)
    assert iso._strip_extended_path_prefix(r"\\?\C:\root") == r"C:\root"  # noqa: SLF001
    assert iso._strip_extended_path_prefix(  # noqa: SLF001
        r"\\?\UNC\server\share"
    ) == r"\\server\share"


@pytest.mark.skipif(os.name != "nt", reason="Windows extended-length paths only")
def test_extended_path_identity_preserves_trailing_period_directory(tmp_path):
    plain = str(tmp_path / "ordinary")
    dotted = plain + "."
    extended = "\\\\?\\" + dotted
    os.mkdir(extended)
    os.mkdir(plain)
    try:
        assert Path(extended).exists()
        assert not os.path.samefile(extended, plain)
        assert not iso._same_file_path(plain, (Path(extended),))  # noqa: SLF001
        assert not iso._same_file_path(plain + r"\file", (Path(extended),))  # noqa: SLF001
    finally:
        os.rmdir(plain)
        os.rmdir(extended)


def test_auxiliary_path_detection_and_realpath_fallback(tmp_path, monkeypatch):
    assert iso._is_allowed_auxiliary_path(  # noqa: SLF001
        str(tmp_path / ".coverage.worker"), (), os.sep
    )
    assert iso._is_allowed_auxiliary_path(  # noqa: SLF001
        str(tmp_path / ".pytest_cache" / "entry"), (), os.sep
    )
    assert not iso._is_allowed_auxiliary_path(  # noqa: SLF001
        str(tmp_path / "ordinary.txt"), (), os.sep
    )

    fallback = str(tmp_path / "fallback")
    monkeypatch.setattr(os.path, "realpath", lambda _path: (_ for _ in ()).throw(OSError()))
    monkeypatch.setattr(os.path, "abspath", lambda _path: fallback)
    assert iso._resolve_real_path("synthetic") == fallback  # noqa: SLF001
