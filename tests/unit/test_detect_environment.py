"""
Unit tests for scripts/detect_environment.py

Coverage:
  - _classify_environment(): all platform + signal combos
  - _build_degradations(): all capability flag combinations
  - detect(): full integration with mocked probes
  - detect_json(): CLI output format validation
  - detect_cached(): cache read/write behavior
"""

from __future__ import annotations

import json
import os
import stat
import sys
import types
from pathlib import Path
from unittest.mock import patch

import pytest


_ARTHA_ROOT  = Path(__file__).resolve().parents[2]
_SCRIPTS_DIR = _ARTHA_ROOT / "scripts"
for _p in [str(_ARTHA_ROOT), str(_SCRIPTS_DIR)]:
    if _p not in sys.path:
        sys.path.insert(0, _p)

import detect_environment as de


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _all_capable_signals(platform: str = "Darwin") -> dict:
    """Return a fully-capable signal dict for the given platform."""
    return {
        "cowork_marker":       False,
        "filesystem_writable": True,
        "age_installed":       True,
        "keyring_functional":  True,
        "network_google":      True,
        "network_microsoft":   True,
        "network_apple":       True,
        "platform":            platform,
    }


def _all_capable_caps() -> dict:
    """Return a fully-capable capabilities dict."""
    return {
        "filesystem_writable": True,
        "age_installed":       True,
        "keyring_functional":  True,
        "network_google":      True,
        "network_microsoft":   True,
        "network_apple":       True,
    }


@pytest.mark.parametrize("diagnostics", [{}, {"python_runtime_ok": True}])
def test_environment_manifest_serializes_nonempty_diagnostics(diagnostics):
    manifest = de.EnvironmentManifest(
        environment="local_windows",
        capabilities=_all_capable_caps(),
        degradations=[],
        detection_signals={},
        probed_at="2026-12-12T00:00:00+00:00",
        diagnostics=diagnostics,
    )

    result = manifest.to_dict()

    assert ("diagnostics" in result) is bool(diagnostics)


class _SyntheticScandirEntry:
    def __init__(
        self,
        name: str,
        path: Path,
        *,
        mode: int,
        attributes: int = 0,
    ):
        self.name = name
        self.path = str(path)
        self._mode = mode
        self._attributes = attributes

    def is_symlink(self):
        return False

    def stat(self, *, follow_symlinks):
        assert follow_symlinks is False
        return types.SimpleNamespace(
            st_mode=self._mode,
            st_file_attributes=self._attributes,
        )


def _portable_details(details, tmp_path):
    result = {}
    for name, record in details.items():
        record = dict(record)
        raw = record["path"]
        if isinstance(raw, str) and "\\" in raw and sys.platform != "win32":
            record["path"] = str(tmp_path / raw.rsplit("\\", 1)[-1])
        result[name] = record
    return result


# ---------------------------------------------------------------------------
# _classify_environment
# ---------------------------------------------------------------------------

class TestClassifyEnvironment:
    def test_mac(self):
        assert de._classify_environment(_all_capable_signals("Darwin")) == "local_mac"

    def test_windows(self):
        assert de._classify_environment(_all_capable_signals("Windows")) == "local_windows"

    def test_linux_all_capable(self):
        assert de._classify_environment(_all_capable_signals("Linux")) == "local_linux"

    def test_linux_readonly_fs_becomes_cowork_vm(self):
        s = {**_all_capable_signals("Linux"), "filesystem_writable": False}
        assert de._classify_environment(s) == "cowork_vm"

    def test_linux_no_age_no_keyring_becomes_unknown(self):
        s = {**_all_capable_signals("Linux"),
             "age_installed": False, "keyring_functional": False}
        assert de._classify_environment(s) == "unknown"

    def test_cowork_marker_overrides_mac(self):
        s = {**_all_capable_signals("Darwin"), "cowork_marker": True}
        assert de._classify_environment(s) == "cowork_vm"

    def test_cowork_marker_overrides_windows(self):
        s = {**_all_capable_signals("Windows"), "cowork_marker": True}
        assert de._classify_environment(s) == "cowork_vm"

    def test_cowork_marker_overrides_linux_capable(self):
        s = {**_all_capable_signals("Linux"), "cowork_marker": True}
        assert de._classify_environment(s) == "cowork_vm"

    def test_unknown_platform_defaults_unknown(self):
        s = {**_all_capable_signals("FreeBSD")}
        assert de._classify_environment(s) == "unknown"

    def test_empty_platform_defaults_unknown(self):
        s = {**_all_capable_signals("")}
        assert de._classify_environment(s) == "unknown"


# ---------------------------------------------------------------------------
# _build_degradations
# ---------------------------------------------------------------------------

class TestBuildDegradations:
    def test_all_capable_yields_no_degradations(self):
        assert de._build_degradations(_all_capable_caps()) == []

    def test_readonly_fs_sets_multiple_degradations(self):
        caps = {**_all_capable_caps(), "filesystem_writable": False}
        d = de._build_degradations(caps)
        assert "vault_decrypt_unavailable" in d
        assert "state_writes_disabled" in d
        assert "audit_log_disabled" in d

    def test_no_age_sets_encrypted_unavailable(self):
        caps = {**_all_capable_caps(), "age_installed": False}
        assert "encrypted_state_inaccessible" in de._build_degradations(caps)

    def test_no_keyring_sets_credential_store_unavailable(self):
        caps = {**_all_capable_caps(), "keyring_functional": False}
        assert "credential_store_unavailable" in de._build_degradations(caps)

    def test_no_network_microsoft(self):
        caps = {**_all_capable_caps(), "network_microsoft": False}
        d = de._build_degradations(caps)
        assert "outlook_mail_unavailable" in d
        assert "ms_todo_sync_unavailable" in d

    def test_no_network_apple(self):
        caps = {**_all_capable_caps(), "network_apple": False}
        d = de._build_degradations(caps)
        assert "icloud_mail_unavailable" in d
        assert "icloud_calendar_unavailable" in d

    def test_cowork_vm_all_degraded(self):
        caps = {
            "filesystem_writable": False,
            "age_installed":       False,
            "keyring_functional":  False,
            "network_google":      True,   # Google works in Cowork VM
            "network_microsoft":   False,
            "network_apple":       False,
        }
        d = de._build_degradations(caps)
        assert len(d) >= 6  # at least 6 degradations


# ---------------------------------------------------------------------------
# detect() — integration with mocked probes
# ---------------------------------------------------------------------------

class TestDetect:
    """Mock all I/O probes so tests run without filesystem or network access."""

    def _patch_probes(
        self,
        cowork=(False, "absent"),
        fs=(True, "writable"),
        age=(True, "/usr/bin/age"),
        keyring=(True, "functional"),
        network=(True, "reachable"),
    ):
        return (
            patch("detect_environment._probe_cowork_marker",       return_value=cowork),
            patch("detect_environment._probe_filesystem_writable", return_value=fs),
            patch("detect_environment._probe_age_installed",       return_value=age),
            patch("detect_environment._probe_keyring_functional",  return_value=keyring),
            patch("detect_environment._probe_network",             return_value=network),
        )

    def test_returns_manifest_object(self):
        with (
            patch("detect_environment._probe_cowork_marker",       return_value=(False, "absent")),
            patch("detect_environment._probe_filesystem_writable", return_value=(True,  "writable")),
            patch("detect_environment._probe_age_installed",       return_value=(True,  "/usr/bin/age")),
            patch("detect_environment._probe_keyring_functional",  return_value=(True,  "functional")),
        ):
            manifest = de.detect(skip_network=True)

        assert isinstance(manifest, de.EnvironmentManifest)
        assert manifest.environment in ("local_mac", "local_windows", "local_linux",
                                        "cowork_vm", "unknown")
        assert isinstance(manifest.capabilities, dict)
        assert isinstance(manifest.degradations, list)
        assert manifest.probed_at  # non-empty timestamp

    def test_skip_network_does_not_call_probe_network(self):
        with (
            patch("detect_environment._probe_cowork_marker",       return_value=(False, "absent")),
            patch("detect_environment._probe_filesystem_writable", return_value=(True, "writable")),
            patch("detect_environment._probe_age_installed",       return_value=(True, "/usr/bin/age")),
            patch("detect_environment._probe_keyring_functional",  return_value=(True, "functional")),
            patch("detect_environment._probe_network") as mock_net,
        ):
            manifest = de.detect(skip_network=True)

        mock_net.assert_not_called()
        # Skipped network caps are optimistic (True)
        assert manifest.capabilities["network_google"] is True
        assert manifest.capabilities["network_microsoft"] is True

    def test_cowork_vm_full_degradation(self):
        with (
            patch("detect_environment._probe_cowork_marker",
                  return_value=(True, "env:COWORK_SESSION_ID=abc123...")),
            patch("detect_environment._probe_filesystem_writable",
                  return_value=(False, "read_only:PermissionError")),
            patch("detect_environment._probe_age_installed",
                  return_value=(False, "not_found")),
            patch("detect_environment._probe_keyring_functional",
                  return_value=(False, "keyring_not_installed")),
            patch("detect_environment._probe_network",
                  return_value=(False, "blocked:ConnectionRefusedError")),
        ):
            manifest = de.detect(skip_network=False)

        assert manifest.environment == "cowork_vm"
        assert manifest.capabilities["filesystem_writable"] is False
        assert "vault_decrypt_unavailable" in manifest.degradations
        assert "encrypted_state_inaccessible" in manifest.degradations
        assert "outlook_mail_unavailable" in manifest.degradations

    def test_to_dict_excludes_signals_by_default(self):
        with (
            patch("detect_environment._probe_cowork_marker",       return_value=(False, "absent")),
            patch("detect_environment._probe_filesystem_writable", return_value=(True, "writable")),
            patch("detect_environment._probe_age_installed",       return_value=(True, "/usr/bin/age")),
            patch("detect_environment._probe_keyring_functional",  return_value=(True, "functional")),
        ):
            manifest = de.detect(skip_network=True)

        d = manifest.to_dict(include_signals=False)
        assert "detection_signals" not in d
        assert "environment"  in d
        assert "capabilities" in d
        assert "degradations" in d
        assert "probed_at"    in d

    def test_to_dict_includes_signals_when_requested(self):
        with (
            patch("detect_environment._probe_cowork_marker",       return_value=(False, "absent")),
            patch("detect_environment._probe_filesystem_writable", return_value=(True, "writable")),
            patch("detect_environment._probe_age_installed",       return_value=(True, "/usr/bin/age")),
            patch("detect_environment._probe_keyring_functional",  return_value=(True, "functional")),
        ):
            manifest = de.detect(skip_network=True)

        d = manifest.to_dict(include_signals=True)
        assert "detection_signals" in d
        assert "platform_raw" in d["detection_signals"]

    def test_mac_has_no_degradations(self):
        with (
            patch("detect_environment._probe_cowork_marker",       return_value=(False, "absent")),
            patch("detect_environment._probe_filesystem_writable", return_value=(True, "writable")),
            patch("detect_environment._probe_age_installed",       return_value=(True, "/usr/bin/age")),
            patch("detect_environment._probe_keyring_functional",  return_value=(True, "functional")),
        ):
            manifest = de.detect(skip_network=True)

        # On any fully-capable local environment, degradations should be empty
        assert manifest.degradations == []

    def test_passive_detection_skips_mutating_and_external_probes(
        self, tmp_path, monkeypatch
    ):
        monkeypatch.setattr(de, "_STATE_DIR", tmp_path / "state")
        with (
            patch("detect_environment._probe_filesystem_writable") as mock_fs,
            patch("detect_environment._probe_keyring_functional") as mock_keyring,
            patch("detect_environment._probe_network") as mock_network,
            patch(
                "detect_environment._probe_python_runtime",
                return_value=(True, "venv"),
            ) as mock_runtime,
            patch(
                "detect_environment._probe_age_installed",
                return_value=(None, "unknown"),
            ) as mock_age,
        ):
            manifest = de.detect(passive=True)

        mock_fs.assert_not_called()
        mock_keyring.assert_not_called()
        mock_network.assert_not_called()
        mock_runtime.assert_called_once_with()
        mock_age.assert_called_once_with(passive=True)
        assert manifest.capabilities["filesystem_writable"] is None
        assert manifest.capabilities["keyring_functional"] is None
        assert manifest.capabilities["network_google"] is None
        assert manifest.diagnostics["python_runtime_ok"] is None
        assert not (tmp_path / "state").exists()

    def test_t02_passive_age_does_not_search_path_or_probe_remote_locations(
        self, monkeypatch
    ):
        monkeypatch.setattr(de.sys, "platform", "win32")
        monkeypatch.setattr(de, "_is_local_resident_path", lambda _path: False)
        with (
            patch("detect_environment.shutil.which") as which,
            patch.object(Path, "is_file") as is_file,
        ):
            assert de._probe_age_installed(passive=True) == (
                None,
                "unknown:not_found_local",
            )
        which.assert_not_called()
        is_file.assert_not_called()

    @pytest.mark.parametrize(
        "error",
        [RuntimeError("profile unavailable"), KeyError("HOME"), OSError("profile failed")],
    )
    def test_t02_passive_probes_report_inaccessible_profile(
        self, monkeypatch, error
    ):
        monkeypatch.setattr(de.sys, "platform", "win32")
        monkeypatch.setattr(de.Path, "home", lambda: (_ for _ in ()).throw(error))
        monkeypatch.setattr(de, "_is_local_resident_path", lambda _path: True)

        assert de._probe_age_installed(passive=True) == (
            None,
            "unknown:inaccessible_profile",
        )
        assert de._probe_python_runtime() == (False, "inaccessible_profile")

    @pytest.mark.parametrize(
        ("platform_name", "executable", "expected", "error"),
        [
            ("win32", "relative-python", r"C:\venv\python.exe", None),
            ("win32", r"C:\python.exe", r"\\server\share\python.exe", None),
        ],
    )
    def test_t02_runtime_diagnostics_preserve_unverified_paths(
        self, monkeypatch, platform_name, executable, expected, error
    ):
        monkeypatch.setattr(de.sys, "platform", platform_name)
        monkeypatch.setattr(de.sys, "executable", executable)
        monkeypatch.setattr(de, "_expected_venv_python", lambda: Path(expected))
        monkeypatch.setattr(
            de,
            "_is_local_resident_path",
            lambda path: path == Path(r"C:\python.exe"),
        )
        monkeypatch.setattr(
            de,
            "_inspect_launcher_location",
            lambda _path: (True, "present"),
        )

        details = de._python_runtime_diagnostics()

        assert details["running_python"]["status"] in {
            "present",
            "unverified_nonlocal_or_alias",
        }
        assert details["prescribed_python"]["status"] == "unverified_nonlocal"

    @pytest.mark.parametrize(
        ("details", "expected"),
        [
            (
                {
                    "running_python": {"path": "C:\\run", "ok": True, "status": "location could not be verified"},
                    "prescribed_python": {"path": "C:\\run", "ok": True, "status": "unknown"},
                },
                (False, "location could not be verified"),
            ),
            (
                {
                    "running_python": {"path": "C:\\run", "ok": True, "status": "unknown"},
                    "prescribed_python": {"path": None, "ok": None, "status": "inaccessible_profile"},
                },
                (False, "inaccessible_profile"),
            ),
            (
                {
                    "running_python": {"path": "C:\\run", "ok": False, "status": "present"},
                    "prescribed_python": {"path": "C:\\run", "ok": False, "status": "present"},
                },
                (False, "broken_venv_redirect"),
            ),
            (
                {
                    "running_python": {"path": "C:\\run", "ok": True, "status": "present"},
                    "prescribed_python": {"path": "C:\\run", "ok": True, "status": "present"},
                },
                (True, "venv"),
            ),
            (
                {
                    "running_python": {"path": "C:\\other", "ok": True, "status": "present"},
                    "prescribed_python": {"path": "C:\\run", "ok": True, "status": "present"},
                },
                (True, "alternate_venv"),
            ),
        ],
    )
    def test_t02_python_runtime_classifies_verified_launchers(
        self, monkeypatch, tmp_path, details, expected
    ):
        details = _portable_details(details, tmp_path)
        monkeypatch.setattr(de.sys, "executable", details["running_python"]["path"])
        monkeypatch.setattr(de, "_is_local_resident_path", lambda _path: True)
        monkeypatch.setattr(de, "_python_runtime_diagnostics", lambda: details)
        monkeypatch.setattr(de.sys, "prefix", "alternate")
        monkeypatch.setattr(de.sys, "base_prefix", "base")

        assert de._probe_python_runtime() == expected

    def test_t02_base_interpreter_is_reported_as_executable_interpreter(
        self, monkeypatch, tmp_path
    ):
        details = {
            "running_python": {
                "path": "C:\\alternate",
                "ok": True,
                "status": "present",
            },
            "prescribed_python": {
                "path": "C:\\prescribed",
                "ok": True,
                "status": "present",
            },
        }
        details = _portable_details(details, tmp_path)
        monkeypatch.setattr(de.sys, "executable", details["running_python"]["path"])
        monkeypatch.setattr(de, "_is_local_resident_path", lambda _path: True)
        monkeypatch.setattr(de, "_python_runtime_diagnostics", lambda: details)
        monkeypatch.setattr(de.sys, "prefix", "base")
        monkeypatch.setattr(de.sys, "base_prefix", "base")

        assert de._probe_python_runtime() == (True, "executable_interpreter")

    @pytest.mark.parametrize(
        ("path_kind", "expected"),
        [
            ("posix", True),
            ("relative", False),
            ("drive_error", False),
        ],
    )
    def test_t02_local_resident_path_rejects_unverified_locations(
        self, monkeypatch, path_kind, expected
    ):
        if path_kind == "posix":
            monkeypatch.setattr(de.sys, "platform", "linux")
            path = Path("/opt/age")
        elif path_kind == "relative":
            monkeypatch.setattr(de.sys, "platform", "win32")
            path = Path("relative-age")
        else:
            monkeypatch.setattr(de.sys, "platform", "win32")
            monkeypatch.setitem(sys.modules, "ctypes", types.SimpleNamespace())
            path = Path(r"C:\age.exe")

        assert de._is_local_resident_path(path) is expected

    @pytest.mark.parametrize("failure", ["missing", "inaccessible", "not_regular"])
    def test_t02_posix_launcher_location_reports_each_failure(
        self, tmp_path, monkeypatch, failure
    ):
        path = tmp_path / "age"
        monkeypatch.setattr(de.sys, "platform", "linux")
        if failure == "missing":
            monkeypatch.setattr(
                de.os,
                "lstat",
                lambda _path: (_ for _ in ()).throw(FileNotFoundError()),
            )
            expected = (False, "missing")
        elif failure == "inaccessible":
            monkeypatch.setattr(
                de.os,
                "lstat",
                lambda _path: (_ for _ in ()).throw(PermissionError()),
            )
            expected = (None, "inaccessible")
        else:
            path.mkdir()
            expected = (False, "not_regular_file")

        assert de._inspect_launcher_location(path) == expected

    def test_t02_posix_launcher_location_accepts_regular_file(
        self, tmp_path, monkeypatch
    ):
        path = tmp_path / "age"
        path.write_bytes(b"synthetic launcher")
        monkeypatch.setattr(de.sys, "platform", "linux")

        assert de._inspect_launcher_location(path) == (True, "present")

    def test_t02_passive_posix_age_uses_resident_candidates(
        self, monkeypatch
    ):
        monkeypatch.setattr(de.sys, "platform", "linux")
        monkeypatch.setattr(de, "_is_local_resident_path", lambda _path: True)
        inspected = []

        def inspect(path):
            inspected.append(path)
            return (path == Path("/usr/local/bin/age"), "present")

        monkeypatch.setattr(de, "_inspect_launcher_location", inspect)

        assert de._probe_age_installed(passive=True) == (True, "resident")
        assert inspected == [Path("/opt/homebrew/bin/age"), Path("/usr/local/bin/age")]

    def test_t02_age_keeps_active_path_lookup_and_windows_only_portable_fallback(
        self, monkeypatch, tmp_path
    ):
        monkeypatch.setattr(de.sys, "platform", "darwin")
        monkeypatch.setattr(de.Path, "home", lambda: tmp_path)
        with patch("detect_environment.shutil.which", return_value=None):
            assert de._probe_age_installed() == (False, "not_found")
        assert not (tmp_path / ".artha-tools" / "age" / "age.exe").exists()

        monkeypatch.setattr(de.sys, "platform", "win32")
        portable = tmp_path / ".artha-tools" / "age" / "age.exe"
        portable.parent.mkdir(parents=True)
        portable.write_bytes(b"synthetic executable")
        monkeypatch.setattr(de, "_is_local_resident_path", lambda _path: True)
        with patch("detect_environment.shutil.which") as which:
            assert de._probe_age_installed(passive=True) == (True, "portable")
        which.assert_not_called()

    def test_t02_python_runtime_diagnoses_alias_broken_and_working_alternate_venv(
        self, tmp_path, monkeypatch
    ):
        expected = tmp_path / "venv" / "Scripts" / "python.exe"
        monkeypatch.setattr(de, "_expected_venv_python", lambda: expected)

        expected.parent.mkdir(parents=True)
        monkeypatch.setattr(de.sys, "executable", "python")
        alias = tmp_path / "tools" / "python.exe"
        alias.parent.mkdir()
        alias.write_text("", encoding="utf-8")
        monkeypatch.setattr(de.sys, "prefix", str(expected.parent.parent))
        monkeypatch.setattr(de.sys, "base_prefix", str(tmp_path / "base"))
        with patch("detect_environment.shutil.which") as which:
            assert de._probe_python_runtime()[1] == "unknown"
        which.assert_not_called()

        monkeypatch.setattr(de.sys, "executable", str(expected))
        monkeypatch.setattr(de.sys, "prefix", str(expected.parent.parent))
        assert de._probe_python_runtime()[1] == (
            "unknown" if sys.platform == "win32" else "broken_venv_redirect"
        )

        alternate = tmp_path / "alternate" / "Scripts" / "python.exe"
        alternate.parent.mkdir(parents=True)
        alternate.write_text("", encoding="utf-8")
        monkeypatch.setattr(de.sys, "executable", str(alternate))
        monkeypatch.setattr(de.sys, "prefix", str(alternate.parent.parent))
        assert de._probe_python_runtime()[1] == (
            "unknown" if sys.platform == "win32" else "prescribed_venv_missing"
        )

    def test_t02_python_runtime_reports_missing_prescribed_and_running_separately(
        self, tmp_path, monkeypatch
    ):
        expected = tmp_path / "venv" / "Scripts" / "python.exe"
        monkeypatch.setattr(de, "_expected_venv_python", lambda: expected)
        monkeypatch.setattr(de.sys, "base_prefix", str(tmp_path / "base"))

        missing = tmp_path / "launcher" / "python.exe"
        monkeypatch.setattr(de.sys, "executable", str(missing))
        monkeypatch.setattr(de.sys, "prefix", str(tmp_path / "base"))
        monkeypatch.setattr(de, "_is_local_resident_path", lambda _path: True)
        assert de._probe_python_runtime()[1] == "unknown"

        executable = tmp_path / "python.exe"
        executable.write_text("", encoding="utf-8")
        monkeypatch.setattr(de.sys, "executable", str(executable))
        assert de._probe_python_runtime() == (
            False, "unknown" if sys.platform == "win32" else "prescribed_venv_missing"
        )
        diagnostics = de._python_runtime_diagnostics()
        assert diagnostics["running_python"]["ok"] is True
        assert diagnostics["running_python"]["path"] == str(executable)
        assert diagnostics["prescribed_python"]["ok"] is (None if sys.platform == "win32" else False)
        assert diagnostics["prescribed_python"]["path"] == str(expected)

    def test_t02_python_runtime_reports_prescribed_file_as_present_not_ready(
        self, tmp_path, monkeypatch
    ):
        expected = tmp_path / "venv" / "Scripts" / "python.exe"
        expected.parent.mkdir(parents=True)
        expected.write_bytes(b"synthetic launcher")
        running = tmp_path / "running" / "python.exe"
        running.parent.mkdir(parents=True)
        running.write_bytes(b"synthetic launcher")
        monkeypatch.setattr(de, "_expected_venv_python", lambda: expected)
        monkeypatch.setattr(de.sys, "executable", str(running))
        monkeypatch.setattr(de, "_is_local_resident_path", lambda _path: True)

        diagnostics = de._python_runtime_diagnostics()

        assert diagnostics["prescribed_python"]["present"] is True
        assert diagnostics["prescribed_python"]["ready"] is None
        assert diagnostics["prescribed_python"]["status"] == "present"
        assert diagnostics["running_python"]["status"] == "present"

    @pytest.mark.parametrize(
        "attribute_value",
        [
            0x400,
            0x1000,
            0x40000,
            0x400000,
        ],
    )
    def test_t02_reparse_or_nonresident_launcher_component_is_unverified(
        self, tmp_path, monkeypatch, attribute_value
    ):
        launcher = tmp_path / ".artha-tools" / "age" / "age.exe"
        bad = launcher.parent
        components = [
            Path(*launcher.parts[:index])
            for index in range(2, len(launcher.parts) + 1)
        ]

        class SyntheticEntry:
            def __init__(self, component):
                self.name = component.name
                self.path = str(component)
                self._component = component

            def is_symlink(self):
                return False

            def stat(self, *, follow_symlinks):
                assert follow_symlinks is False
                mode = (
                    stat.S_IFREG | 0o755
                    if self._component == launcher
                    else stat.S_IFDIR | 0o755
                )
                attributes = (
                    attribute_value if self._component == bad else 0
                )
                return types.SimpleNamespace(
                    st_mode=mode,
                    st_file_attributes=attributes,
                )

        by_parent = {
            component.parent: SyntheticEntry(component)
            for component in components
        }

        monkeypatch.setattr(de.sys, "platform", "win32")
        monkeypatch.setattr(de.Path, "home", lambda: tmp_path)
        monkeypatch.setattr(de, "_is_local_resident_path", lambda _path: True)
        monkeypatch.setattr(
            de.os,
            "scandir",
            lambda parent: [by_parent[Path(parent)]],
        )
        with (
            patch("detect_environment.os.lstat") as lstat,
            patch("detect_environment.os.stat") as os_stat,
        ):
            assert de._probe_age_installed(passive=True) == (
                None,
                "unknown:location could not be verified",
            )
        lstat.assert_not_called()
        os_stat.assert_not_called()

    def test_t02_scandir_error_for_launcher_component_is_unverified(
        self, tmp_path, monkeypatch
    ):
        launcher = tmp_path / ".artha-tools" / "age" / "age.exe"
        class ErrorEntry:
            name = launcher.parts[1]
            path = str(Path(*launcher.parts[:2]))

            @staticmethod
            def is_symlink():
                return False

            @staticmethod
            def stat(*, follow_symlinks):
                assert follow_symlinks is False
                raise OSError("synthetic enumeration failure")

        monkeypatch.setattr(de.sys, "platform", "win32")
        monkeypatch.setattr(de.os, "scandir", lambda _parent: [ErrorEntry()])
        with (
            patch("detect_environment.os.lstat") as lstat,
            patch("detect_environment.os.stat") as os_stat,
        ):
            assert de._inspect_launcher_location(launcher) == (
                None,
                "inaccessible",
            )
        lstat.assert_not_called()
        os_stat.assert_not_called()

    def test_t02_missing_scandir_entry_is_unverified(
        self, tmp_path, monkeypatch
    ):
        launcher = tmp_path / ".artha-tools" / "age" / "age.exe"
        monkeypatch.setattr(de.sys, "platform", "win32")
        monkeypatch.setattr(de.os, "scandir", lambda _parent: [])

        assert de._inspect_launcher_location(launcher) == (None, "missing")

    @pytest.mark.skipif(sys.platform != "win32", reason="requires Windows case-sensitive component enumeration")
    def test_t02_exact_case_reparse_component_is_unverified(
        self, monkeypatch
    ):
        launcher = Path(r"C:\launcher\age\age.exe")
        entries = {
            Path("C:\\"): [
                _SyntheticScandirEntry(
                    "launcher",
                    Path(r"C:\launcher"),
                    mode=stat.S_IFDIR | 0o755,
                )
            ],
            Path(r"C:\launcher"): [
                _SyntheticScandirEntry(
                    "AGE",
                    Path(r"C:\launcher\AGE"),
                    mode=stat.S_IFDIR | 0o755,
                ),
                _SyntheticScandirEntry(
                    "age",
                    Path(r"C:\launcher\age"),
                    mode=stat.S_IFDIR | 0o755,
                    attributes=0x400,
                ),
            ],
            Path(r"C:\launcher\age"): [
                _SyntheticScandirEntry(
                    "age.exe",
                    launcher,
                    mode=stat.S_IFREG | 0o755,
                )
            ],
        }
        monkeypatch.setattr(de.sys, "platform", "win32")
        monkeypatch.setattr(de.os, "scandir", lambda parent: entries[Path(parent)])

        assert de._inspect_launcher_location(launcher)[0] is None

    @pytest.mark.skipif(sys.platform != "win32", reason="requires Windows case-sensitive component enumeration")
    def test_t02_ambiguous_case_component_is_unverified(self, monkeypatch):
        launcher = Path(r"C:\launcher\AgE\age.exe")
        entries = {
            Path("C:\\"): [
                _SyntheticScandirEntry(
                    "launcher",
                    Path(r"C:\launcher"),
                    mode=stat.S_IFDIR | 0o755,
                )
            ],
            Path(r"C:\launcher"): [
                _SyntheticScandirEntry(
                    "AGE",
                    Path(r"C:\launcher\AGE"),
                    mode=stat.S_IFDIR | 0o755,
                ),
                _SyntheticScandirEntry(
                    "age",
                    Path(r"C:\launcher\age"),
                    mode=stat.S_IFDIR | 0o755,
                ),
            ],
            Path(r"C:\launcher\AgE"): [
                _SyntheticScandirEntry(
                    "age.exe",
                    launcher,
                    mode=stat.S_IFREG | 0o755,
                )
            ],
        }
        monkeypatch.setattr(de.sys, "platform", "win32")
        monkeypatch.setattr(de.os, "scandir", lambda parent: entries[Path(parent)])

        assert de._inspect_launcher_location(launcher)[0] is None

    @pytest.mark.skipif(sys.platform != "win32", reason="requires Windows case-sensitive component enumeration")
    def test_t02_unique_case_match_descends_using_entry_path(self, monkeypatch):
        launcher = Path(r"C:\launcher\age\age.exe")
        canonical_launcher = Path(r"C:\launcher\AGE\age.exe")
        entries = {
            Path("C:\\"): [
                _SyntheticScandirEntry(
                    "launcher",
                    Path(r"C:\launcher"),
                    mode=stat.S_IFDIR | 0o755,
                )
            ],
            Path(r"C:\launcher"): [
                _SyntheticScandirEntry(
                    "AGE",
                    Path(r"C:\launcher\AGE"),
                    mode=stat.S_IFDIR | 0o755,
                )
            ],
            Path(r"C:\launcher\AGE"): [
                _SyntheticScandirEntry(
                    "age.exe",
                    canonical_launcher,
                    mode=stat.S_IFREG | 0o755,
                )
            ],
        }
        monkeypatch.setattr(de.sys, "platform", "win32")
        monkeypatch.setattr(de.os, "scandir", lambda parent: entries[Path(parent)])

        assert de._inspect_launcher_location(launcher) == (True, "present")

    def test_t02_posix_symlink_component_is_unverified(
        self, tmp_path, monkeypatch
    ):
        launcher = tmp_path / "age"
        launcher.write_bytes(b"synthetic launcher")
        real_lstat = os.lstat

        def fake_lstat(path):
            result = real_lstat(path)
            if Path(path) == launcher:
                return types.SimpleNamespace(
                    st_mode=stat.S_IFLNK | 0o777,
                    st_file_attributes=0,
                )
            return result

        monkeypatch.setattr(de.sys, "platform", "linux")
        monkeypatch.setattr(de.os, "lstat", fake_lstat)
        assert de._inspect_launcher_location(launcher) == (
            None,
            "location could not be verified",
        )

    def test_t02_approved_python_override_is_prescribed(
        self, tmp_path, monkeypatch
    ):
        launcher = tmp_path / "approved" / "python.exe"
        launcher.parent.mkdir(parents=True)
        launcher.write_bytes(b"synthetic launcher")
        monkeypatch.setattr(de.sys, "platform", "win32")
        monkeypatch.setenv("ARTHA_PYTHON", str(launcher))

        assert de._expected_venv_python() == launcher

    def test_t02_python_runtime_reports_inaccessible_profile(
        self, tmp_path, monkeypatch
    ):
        expected = tmp_path / "venv" / "Scripts" / "python.exe"
        monkeypatch.setattr(de, "_expected_venv_python", lambda: expected)
        monkeypatch.setattr(de.sys, "executable", str(expected))
        with patch("detect_environment.os.scandir" if sys.platform == "win32" else "detect_environment.os.lstat",
                   side_effect=PermissionError):
            assert de._probe_python_runtime()[1] == "inaccessible_profile"

    def test_t02_remote_interpreter_is_unknown_without_stat(
        self, monkeypatch
    ):
        monkeypatch.setattr(de.sys, "executable", r"\\server\share\python.exe")
        with patch.object(Path, "is_file") as stat:
            assert de._probe_python_runtime()[1] == "unknown"
        stat.assert_not_called()

    def test_t02_no_age_and_synthetic_locked_vault_are_visible_but_distinct(
        self, tmp_path, monkeypatch
    ):
        encrypted = tmp_path / "fixture.md.age"
        encrypted.write_text("age-encryption.org/v1\nsynthetic ciphertext\n")
        key_fixture = tmp_path / "synthetic-key.txt"

        class SyntheticKeyring:
            @staticmethod
            def get_password(service, account):
                if (service, account) == (
                    "artha-keyring-probe",
                    "detect-environment",
                ):
                    return None
                assert (service, account) == ("age-key", "artha")
                if not key_fixture.exists():
                    return None
                return key_fixture.read_text(encoding="utf-8")

        monkeypatch.setitem(sys.modules, "keyring", SyntheticKeyring)
        common = (
            patch(
                "detect_environment._probe_cowork_marker",
                return_value=(False, "absent"),
            ),
            patch(
                "detect_environment._probe_filesystem_writable",
                return_value=(True, "writable"),
            ),
        )
        with common[0], common[1], patch(
            "detect_environment._probe_age_installed",
            return_value=(False, "not_found"),
        ):
            no_age = de.detect(skip_network=True)
        assert "encrypted_state_inaccessible" in no_age.degradations
        assert no_age.capabilities["age_installed"] is False

        with common[0], common[1], patch(
            "detect_environment._probe_age_installed",
            return_value=(True, "path"),
        ):
            locked = de.detect(skip_network=True)
        assert encrypted.exists()
        assert "encrypted_state_inaccessible" not in locked.degradations
        assert "credential_store_unavailable" in locked.degradations

        key_fixture.write_text("AGE-SECRET-KEY-SYNTHETIC", encoding="utf-8")
        with common[0], common[1], patch(
            "detect_environment._probe_age_installed",
            return_value=(True, "path"),
        ), patch(
            "detect_environment._probe_synthetic_decrypt",
            return_value=(True, "verified"),
        ):
            functional = de.detect(skip_network=True)
        assert functional.degradations == []
        assert locked.to_dict()["capabilities"] != functional.to_dict()["capabilities"]

    def test_t02_key_presence_does_not_prove_keyring_backend_functional(
        self, monkeypatch
    ):
        class SyntheticKeyring:
            @staticmethod
            def get_password(service, account):
                if (service, account) == ("age-key", "artha"):
                    return "synthetic-key"
                raise RuntimeError("backend probe failed")

        monkeypatch.setitem(sys.modules, "keyring", SyntheticKeyring)

        assert de._probe_keyring_functional() == (
            False,
            "backend_error:RuntimeError",
        )

    def test_keyring_claims_are_reported_separately(
        self, monkeypatch
    ):
        class SyntheticKeyring:
            @staticmethod
            def get_password(service, account):
                if (service, account) == (
                    "artha-keyring-probe",
                    "detect-environment",
                ):
                    return None
                return "AGE-SECRET-KEY-SYNTHETIC"

        monkeypatch.setitem(sys.modules, "keyring", SyntheticKeyring)
        monkeypatch.setattr(de, "_probe_synthetic_decrypt", lambda _key: (True, "verified"))

        with patch("detect_environment._probe_cowork_marker", return_value=(False, "absent")), \
             patch("detect_environment._probe_filesystem_writable", return_value=(True, "writable")), \
             patch("detect_environment._probe_age_installed", return_value=(True, "path")):
            result = de.detect(skip_network=True)

        assert result.capabilities["keyring_functional"] is True
        assert result.detection_signals["keyring_backend_available"] is True
        assert result.detection_signals["keyring_key_present"] is True
        assert result.detection_signals["keyring_synthetic_decrypt_ok"] is True

    def test_active_detection_does_not_run_runtime_diagnostic(self):
        with (
            patch("detect_environment._probe_python_runtime") as mock_runtime,
            patch("detect_environment._probe_cowork_marker", return_value=(False, "absent")),
            patch("detect_environment._probe_filesystem_writable", return_value=(True, "writable")),
            patch("detect_environment._probe_age_installed", return_value=(True, "path")),
            patch("detect_environment._probe_keyring_functional", return_value=(True, "functional")),
        ):
            manifest = de.detect(skip_network=True)
        mock_runtime.assert_not_called()
        assert manifest.diagnostics is None


# ---------------------------------------------------------------------------
# detect_json() — validates CLI output format
# ---------------------------------------------------------------------------

class TestDetectJson:
    def test_returns_valid_json(self):
        with (
            patch("detect_environment._probe_cowork_marker",       return_value=(False, "absent")),
            patch("detect_environment._probe_filesystem_writable", return_value=(True, "writable")),
            patch("detect_environment._probe_age_installed",       return_value=(True, "/usr/bin/age")),
            patch("detect_environment._probe_keyring_functional",  return_value=(True, "functional")),
        ):
            result = de.detect_json(skip_network=True)

        parsed = json.loads(result)
        assert "environment"  in parsed
        assert "capabilities" in parsed
        assert "degradations" in parsed

    def test_debug_mode_includes_signals(self):
        with (
            patch("detect_environment._probe_cowork_marker",       return_value=(False, "absent")),
            patch("detect_environment._probe_filesystem_writable", return_value=(True, "writable")),
            patch("detect_environment._probe_age_installed",       return_value=(True, "/usr/bin/age")),
            patch("detect_environment._probe_keyring_functional",  return_value=(True, "functional")),
        ):
            result = de.detect_json(debug=True, skip_network=True)

        parsed = json.loads(result)
        assert "detection_signals" in parsed

    def test_non_debug_mode_excludes_signals(self):
        with (
            patch("detect_environment._probe_cowork_marker",       return_value=(False, "absent")),
            patch("detect_environment._probe_filesystem_writable", return_value=(True, "writable")),
            patch("detect_environment._probe_age_installed",       return_value=(True, "/usr/bin/age")),
            patch("detect_environment._probe_keyring_functional",  return_value=(True, "functional")),
        ):
            result = de.detect_json(debug=False, skip_network=True)

        parsed = json.loads(result)
        assert "detection_signals" not in parsed

    def test_cli_passive_mode_preserves_pretty_json(
        self, monkeypatch, capsys
    ):
        output = '{"environment":"local_windows"}'
        monkeypatch.setattr(sys, "argv", ["detect_environment", "--passive", "--pretty"])
        with patch("detect_environment.detect_json", return_value=output) as detect_json:
            de.main()

        assert json.loads(capsys.readouterr().out) == {
            "environment": "local_windows"
        }
        detect_json.assert_called_once_with(
            debug=False,
            skip_network=False,
            passive=True,
        )

    def test_cli_no_cache_passes_options_to_fresh_probe(
        self, monkeypatch, capsys
    ):
        manifest = de.EnvironmentManifest(
            environment="local_windows",
            capabilities=_all_capable_caps(),
            degradations=[],
            detection_signals={},
            probed_at="2026-12-12T00:00:00+00:00",
        )
        monkeypatch.setattr(
            sys,
            "argv",
            ["detect_environment", "--no-cache", "--skip-network", "--debug"],
        )
        with patch("detect_environment.detect", return_value=manifest) as detect:
            de.main()

        parsed = json.loads(capsys.readouterr().out)
        assert parsed["detection_signals"] == {}
        detect.assert_called_once_with(skip_network=True, passive=False)

    def test_passive_mode_never_calls_full_platform_probe(self):
        with (
            patch("detect_environment._probe_cowork_marker", return_value=(False, "absent")),
            patch("detect_environment._probe_age_installed", return_value=(None, "unknown")),
            patch("detect_environment._probe_python_runtime", return_value=(False, "unknown")),
            patch("detect_environment._python_runtime_diagnostics", return_value={
                "running_python": {}, "prescribed_python": {},
            }),
            patch("detect_environment.platform.platform", side_effect=AssertionError("uname -p reached")),
        ):
            result = de.detect(skip_network=True, passive=True)

        assert result.detection_signals["platform_raw"] == "not_probed:passive"


# ---------------------------------------------------------------------------
# detect_cached() — cache behavior
# ---------------------------------------------------------------------------

class TestDetectCached:
    def test_fresh_probe_writes_cache(self, tmp_path, monkeypatch):
        cache_file = tmp_path / ".env_manifest.json"
        monkeypatch.setattr(de, "_TMP_DIR",    tmp_path)
        monkeypatch.setattr(de, "_CACHE_FILE", cache_file)

        with (
            patch("detect_environment._probe_cowork_marker",       return_value=(False, "absent")),
            patch("detect_environment._probe_filesystem_writable", return_value=(True, "writable")),
            patch("detect_environment._probe_age_installed",       return_value=(True, "/usr/bin/age")),
            patch("detect_environment._probe_keyring_functional",  return_value=(True, "functional")),
        ):
            de.detect_cached(force_refresh=True, skip_network=True)

        assert cache_file.exists()
        data = json.loads(cache_file.read_text())
        assert "environment" in data

    def test_fresh_cache_is_reused(self, tmp_path, monkeypatch):
        cache_file = tmp_path / ".env_manifest.json"
        monkeypatch.setattr(de, "_TMP_DIR",    tmp_path)
        monkeypatch.setattr(de, "_CACHE_FILE", cache_file)

        cached_data = {
            "environment":       "local_mac",
            "capabilities":      _all_capable_caps(),
            "degradations":      [],
            "detection_signals": {},
            "probed_at":         "2026-03-15T00:00:00+00:00",
        }
        cache_file.write_text(json.dumps(cached_data))

        with patch("detect_environment.detect") as mock_detect:
            de.detect_cached(force_refresh=False, skip_network=True)

        mock_detect.assert_not_called()

    def test_force_refresh_bypasses_cache(self, tmp_path, monkeypatch):
        cache_file = tmp_path / ".env_manifest.json"
        monkeypatch.setattr(de, "_TMP_DIR",    tmp_path)
        monkeypatch.setattr(de, "_CACHE_FILE", cache_file)

        stale_data = {
            "environment":       "cowork_vm",    # stale value
            "capabilities":      _all_capable_caps(),
            "degradations":      [],
            "detection_signals": {},
            "probed_at":         "2026-01-01T00:00:00+00:00",
        }
        cache_file.write_text(json.dumps(stale_data))

        with (
            patch("detect_environment._probe_cowork_marker",       return_value=(False, "absent")),
            patch("detect_environment._probe_filesystem_writable", return_value=(True, "writable")),
            patch("detect_environment._probe_age_installed",       return_value=(True, "/usr/bin/age")),
            patch("detect_environment._probe_keyring_functional",  return_value=(True, "functional")),
        ):
            result = de.detect_cached(force_refresh=True, skip_network=True)

        # Should be fresh, not "cowork_vm" from cache
        assert result.environment != "cowork_vm"

    def test_passive_cache_bypasses_active_claims_and_does_not_write(
        self, tmp_path, monkeypatch
    ):
        cache_file = tmp_path / ".env_manifest.json"
        monkeypatch.setattr(de, "_TMP_DIR", tmp_path)
        monkeypatch.setattr(de, "_CACHE_FILE", cache_file)
        manifest = de.EnvironmentManifest(
            environment="local_windows",
            capabilities={
                "filesystem_writable": None,
                "age_installed": False,
                "keyring_functional": None,
                "network_google": None,
                "network_microsoft": None,
                "network_apple": None,
            },
            degradations=[],
            detection_signals={},
            probed_at="2026-12-12T00:00:00+00:00",
        )
        cache_file.write_text(json.dumps({
            "environment": "local_windows",
            "capabilities": _all_capable_caps(),
            "degradations": [],
            "probed_at": "2026-12-12T00:00:00+00:00",
        }))

        with (
            patch("detect_environment.detect", return_value=manifest) as mock_detect,
            patch("pathlib.Path.mkdir") as mock_mkdir,
            patch("pathlib.Path.write_text") as mock_write,
        ):
            result = de.detect_cached(passive=True, skip_network=True)

        assert result is manifest
        mock_detect.assert_called_once_with(skip_network=True, passive=True)
        mock_mkdir.assert_not_called()
        mock_write.assert_not_called()


def test_synthetic_keyring_probe_contains_system_exit():
    from unittest.mock import Mock

    foundation = types.SimpleNamespace(
        get_public_key=Mock(return_value="synthetic-public-key"),
        age_encrypt_string=Mock(side_effect=SystemExit(23)),
        age_decrypt_string=Mock(),
    )
    with patch.dict(sys.modules, {"foundation": foundation}):
        assert de._probe_synthetic_decrypt("synthetic-key") == (
            False,
            "synthetic_decrypt_failed:SystemExit",
        )


def test_unknown_keyring_backend_does_not_claim_key_presence(monkeypatch):
    monkeypatch.setattr(
        de, "_probe_keyring_functional", lambda: (False, "backend_error:KeyringError")
    )
    monkeypatch.setattr(de, "_probe_cowork_marker", lambda: (False, "absent"))
    monkeypatch.setattr(de, "_probe_filesystem_writable", lambda: (True, "writable"))
    monkeypatch.setattr(de, "_probe_age_installed", lambda: (True, "present"))

    result = de.detect(skip_network=True)

    assert result.detection_signals["keyring_key_present"] is None


def test_keyring_probe_reports_failed_synthetic_verification(monkeypatch):
    keyring = types.SimpleNamespace(get_password=lambda *args: "synthetic-key")
    monkeypatch.setitem(sys.modules, "keyring", keyring)
    monkeypatch.setattr(
        de, "_probe_synthetic_decrypt", lambda key: (False, "synthetic_decrypt_failed")
    )

    assert de._probe_keyring_functional() == (False, "synthetic_decrypt_failed")


def test_keyring_probe_contains_system_exit(monkeypatch):
    keyring = types.SimpleNamespace(
        get_password=lambda *args: (_ for _ in ()).throw(SystemExit(7))
    )
    monkeypatch.setitem(sys.modules, "keyring", keyring)

    assert de._probe_keyring_functional() == (False, "backend_error:SystemExit")


def test_synthetic_keyring_probe_succeeds():
    foundation = types.SimpleNamespace(
        get_public_key=lambda: "synthetic-public-key",
        age_encrypt_string=lambda key, value: "ciphertext",
        age_decrypt_string=lambda key, ciphertext: "artha-keyring-synthetic-decrypt",
    )
    with patch.dict(sys.modules, {"foundation": foundation}):
        assert de._probe_synthetic_decrypt("synthetic-key") == (
            True,
            "synthetic_decrypt_verified",
        )
