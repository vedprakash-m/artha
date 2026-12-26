"""tests/unit/test_preflight_integration.py — T5-34..40: preflight.integration_checks tests."""
from __future__ import annotations

import os
import subprocess
import sys
import threading
import time
import types
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

_ARTHA_ROOT  = Path(__file__).resolve().parents[2]
_SCRIPTS_DIR = _ARTHA_ROOT / "scripts"
for _p in [str(_ARTHA_ROOT), str(_SCRIPTS_DIR)]:
    if _p not in sys.path:
        sys.path.insert(0, _p)

import preflight as pf


# ---------------------------------------------------------------------------
# T5-36: check_dep_freshness
# ---------------------------------------------------------------------------

class TestCheckDepFreshness:
    def test_all_deps_present_passes(self):
        with patch("subprocess.run") as mock_run:
            mock_run.return_value = MagicMock(returncode=0, stdout="", stderr="")
            result = pf.check_dep_freshness()
            assert isinstance(result, pf.CheckResult)

    def test_missing_dep_fails(self):
        import importlib.util as _ilu
        original_find = _ilu.find_spec

        def _missing_spec(name, *args, **kwargs):
            if name in ("httpx", "yaml", "requests"):
                return None
            return original_find(name, *args, **kwargs)

        with patch.object(_ilu, "find_spec", side_effect=_missing_spec):
            result = pf.check_dep_freshness()
            assert isinstance(result, pf.CheckResult)
            # should not crash even when deps are missing


# ---------------------------------------------------------------------------
# T5-37: check_action_handlers
# ---------------------------------------------------------------------------

class TestCheckActionHandlers:
    def test_returns_check_result(self):
        result = pf.check_action_handlers()
        assert isinstance(result, pf.CheckResult)
        assert result.severity in ("P0", "P1")

    def test_subprocess_exit0_passes(self):
        with patch("subprocess.run") as mock_run:
            mock_run.return_value = MagicMock(returncode=0, stdout="", stderr="")
            result = pf.check_action_handlers()
            assert isinstance(result, pf.CheckResult)


# ---------------------------------------------------------------------------
# T5-38..40: run_preflight integration — advisory / full / cold-start
# ---------------------------------------------------------------------------

class TestRunPreflightIntegration:
    @pytest.fixture(autouse=True)
    def mock_provider_checks(self, monkeypatch):
        monkeypatch.setattr(pf, "check_workiq", lambda: pf.CheckResult("WorkIQ", "P1", True, "synthetic"))
        monkeypatch.setattr(pf, "check_ado_auth", lambda: pf.CheckResult("ADO", "P1", True, "synthetic"))
        monkeypatch.setattr(pf, "check_ha_connectivity", lambda: pf.CheckResult("HA", "P1", True, "synthetic"))
        monkeypatch.setattr(
            pf, "check_script_health",
            lambda name, args, severity="P0": pf.CheckResult(name, severity, True, "synthetic"),
        )

    def test_run_preflight_returns_results_list(self, tmp_path, monkeypatch):
        monkeypatch.setattr(pf, "ARTHA_DIR", str(tmp_path))
        (tmp_path / "config").mkdir(parents=True, exist_ok=True)
        (tmp_path / "state").mkdir(parents=True, exist_ok=True)
        results = pf.run_preflight()
        assert isinstance(results, list)
        assert all(isinstance(r, pf.CheckResult) for r in results)

    def test_explicit_new_combined_scope_is_refused_without_read(
        self, tmp_path, monkeypatch,
    ):
        monkeypatch.setattr(pf, "ARTHA_DIR", str(tmp_path))
        (tmp_path / "config").mkdir(parents=True, exist_ok=True)
        (tmp_path / "state").mkdir(parents=True, exist_ok=True)
        calls = []
        monkeypatch.setattr(
            pf,
            "check_state_backup",
            lambda **kwargs: calls.append(kwargs),
        )
        prior = pf._READ_ONLY
        try:
            results = pf.run_preflight(
                quiet=True,
                read_only=True,
                backup_scope="combined-state-files",
            )
        finally:
            pf._READ_ONLY = prior
            setattr(pf, "_READ_ONLY", prior)
        state_result = next(r for r in results if r.name == "state backup")
        assert not state_result.passed
        assert "verified Work recovery authority" in state_result.message
        assert calls == []

    def test_format_results_advisory_returns_str(self, tmp_path, monkeypatch):
        monkeypatch.setattr(pf, "ARTHA_DIR", str(tmp_path))
        (tmp_path / "config").mkdir(parents=True, exist_ok=True)
        (tmp_path / "state").mkdir(parents=True, exist_ok=True)
        results = pf.run_preflight()
        output, all_passed = pf.format_results(results, advisory=True)
        assert isinstance(output, str)
        assert isinstance(all_passed, bool)

    def test_format_results_strict_returns_str(self, tmp_path, monkeypatch):
        monkeypatch.setattr(pf, "ARTHA_DIR", str(tmp_path))
        (tmp_path / "config").mkdir(parents=True, exist_ok=True)
        (tmp_path / "state").mkdir(parents=True, exist_ok=True)
        results = pf.run_preflight()
        output, all_passed = pf.format_results(results, advisory=False)
        assert isinstance(output, str)

    def test_read_only_suppresses_work_receiver_and_propagates_deadline(
        self, tmp_path, monkeypatch,
    ):
        monkeypatch.setattr(pf, "ARTHA_DIR", str(tmp_path))
        monkeypatch.setattr(pf, "_work_included", lambda: True)
        (tmp_path / "config").mkdir(parents=True, exist_ok=True)
        (tmp_path / "state").mkdir(parents=True, exist_ok=True)
        calls = []
        monkeypatch.setattr(
            pf,
            "check_work_health_kusto_auth",
            lambda *, deadline: calls.append(deadline)
            or pf.CheckResult("Work-Health", "P1", True, "synthetic"),
        )

        try:
            pf.run_preflight(read_only=False, surface="work")
            assert len(calls) == 1
            assert calls[0] > time.monotonic()

            pf.run_preflight(read_only=True)
            assert len(calls) == 1
        finally:
            pf._READ_ONLY = False

    def test_legacy_work_receiver_shape_uses_compatible_call(
        self, tmp_path, monkeypatch,
    ):
        monkeypatch.setattr(pf, "ARTHA_DIR", str(tmp_path))
        monkeypatch.setattr(pf, "_work_included", lambda: True)
        (tmp_path / "config").mkdir(parents=True, exist_ok=True)
        (tmp_path / "state").mkdir(parents=True, exist_ok=True)
        calls = []

        class LegacyReceiverCheck:
            __signature__ = "not-an-inspect-signature"

            def __call__(self):
                calls.append(True)
                return pf.CheckResult("Work-Health", "P1", True, "synthetic")

        monkeypatch.setattr(
            pf, "check_work_health_kusto_auth", LegacyReceiverCheck(),
        )
        previous = pf._READ_ONLY
        try:
            pf.run_preflight(read_only=False, surface="work")
        finally:
            pf._READ_ONLY = previous

        assert calls == [True]


class TestHeldHandlersAreNotWarnings:
    """A held action type cannot run, so its handler health is not a warning (audit H2, 2032-11-05)."""

    def _workspace(self, tmp_path, monkeypatch, health):
        import types
        (tmp_path / "config").mkdir()
        (tmp_path / "config" / "artha_config.yaml").write_text("harness:\n  actions:\n    enabled: true\n")
        (tmp_path / "config" / "actions.yaml").write_text(
            "live_trial:\n  trial: [reminder_create]\n  held: [slack_send]\n"
            "actions: {}\n"
        )
        import lib.config_loader as config_loader
        import preflight.integration_checks as checks
        monkeypatch.setattr(checks, "ARTHA_DIR", str(tmp_path))
        real_load = config_loader.load_config

        def load(name, *args, **kwargs):
            if name == "artha_config":
                return {"harness": {"actions": {"enabled": True}}}
            return real_load(name, *args, **kwargs)

        monkeypatch.setattr(config_loader, "load_config", load)

        class Executor:
            def __init__(self, root):
                pass

            def expire_stale(self):
                return 0

            def run_health_checks(self):
                return dict(health)

        monkeypatch.setitem(sys.modules, "action_executor", types.SimpleNamespace(ActionExecutor=Executor))

    def test_degraded_held_handler_passes(self, tmp_path, monkeypatch):
        self._workspace(tmp_path, monkeypatch, {"reminder_create": True, "slack_send": False})
        result = pf.check_action_handlers()
        assert result.passed and "slack_send" in result.message and "held" in result.message

    def test_degraded_unheld_handler_still_warns(self, tmp_path, monkeypatch):
        self._workspace(tmp_path, monkeypatch, {"slack_send": False, "apple_reminders_sync": False})
        result = pf.check_action_handlers()
        assert not result.passed and "apple_reminders_sync" in result.message
        assert "1 degraded" in result.message

    def test_invalid_policy_fails_before_executor_after_cached_valid_read(self, tmp_path, monkeypatch):
        self._workspace(tmp_path, monkeypatch, {})
        import lib.config_loader as config_loader
        import preflight.integration_checks as checks

        path = tmp_path / "config" / "actions.yaml"
        assert config_loader.load_config("actions", str(path.parent), strict=True)["live_trial"]
        constructed = []

        class ForbiddenExecutor:
            def __init__(self, root):
                constructed.append(root)

        monkeypatch.setitem(
            sys.modules,
            "action_executor",
            __import__("types").SimpleNamespace(ActionExecutor=ForbiddenExecutor),
        )
        path.write_text(
            "live_trial:\n  held: []\n  held: [reminder_create]\n"
            "actions:\n  reminder_create: {enabled: true}\n"
        )

        result = checks.check_action_handlers()

        assert not result.passed
        assert "action" in result.message.lower() and "failed" in result.message.lower()
        assert constructed == []


# ---------------------------------------------------------------------------
# External-agent readiness contract (package + CLI surfaces)
# ---------------------------------------------------------------------------

def _readiness_surface(monkeypatch, tmp_path, kind: str):
    import importlib.util

    if kind == "package":
        import preflight.integration_checks as module
    else:
        spec = importlib.util.spec_from_file_location("_preflight_agent_readiness_script", _SCRIPTS_DIR / "preflight.py")
        module = importlib.util.module_from_spec(spec)
        monkeypatch.setitem(sys.modules, spec.name, module)
        spec.loader.exec_module(module)
    monkeypatch.setattr(module, "ARTHA_DIR", str(tmp_path))
    monkeypatch.setattr(module, "SCRIPTS_DIR", str(_SCRIPTS_DIR))
    return module


def _write_artha_cfg(tmp_path: Path, text: str) -> None:
    cfg = tmp_path / "config" / "artha_config.yaml"
    cfg.parent.mkdir(parents=True, exist_ok=True)
    cfg.write_text(text, encoding="utf-8")


@pytest.mark.parametrize(
    "policy, message",
    [
        ({"live_trial": {}}, "explicit actions"),
        ({"actions": {}}, "explicit trial controls"),
    ],
)
def test_action_policy_requires_explicit_sections(monkeypatch, policy, message):
    import lib.config_loader as config_loader
    import preflight.integration_checks as checks

    monkeypatch.setattr(config_loader, "load_config", lambda *args, **kwargs: policy)

    with pytest.raises(ValueError, match=message):
        checks._load_action_policy()


def test_held_action_types_treats_missing_policy_as_empty(monkeypatch):
    import preflight.integration_checks as checks

    monkeypatch.setattr(
        checks,
        "_load_action_policy",
        lambda: (_ for _ in ()).throw(KeyError("live_trial")),
    )

    assert checks._held_action_types() == frozenset()


@pytest.mark.parametrize("kind", ["package", "script"])
@pytest.mark.parametrize("check_name", ["check_ext_agent_discovery", "check_ext_agent_health"])
def test_ext_agent_readiness_invalid_config_and_malformed_registry_fail_closed(
    monkeypatch, tmp_path, kind, check_name
):
    from lib.agent_registry import AgentRegistry

    mod = _readiness_surface(monkeypatch, tmp_path, kind)
    fn = getattr(mod, check_name)

    for i, cfg in enumerate((None, "", "[", "[]", "harness: []", "harness: {agentic: {external_agents: {enabled: 'false'}}}")):
        sub = tmp_path / f"bad_{i}"
        sub.mkdir()
        monkeypatch.setattr(mod, "ARTHA_DIR", str(sub))
        if cfg is not None:
            _write_artha_cfg(sub, cfg)
        res = fn()
        assert res.severity == "P1" and not res.passed

    dis_dir = tmp_path / "disabled"
    dis_dir.mkdir()
    monkeypatch.setattr(mod, "ARTHA_DIR", str(dis_dir))
    _write_artha_cfg(dis_dir, "harness:\n  agentic:\n    external_agents:\n      enabled: false\n")
    dis = fn()
    assert dis.passed and "not enabled" in dis.message.lower()

    en_dir = tmp_path / "enabled"
    en_dir.mkdir()
    monkeypatch.setattr(mod, "ARTHA_DIR", str(en_dir))
    _write_artha_cfg(
        en_dir,
        "harness:\n  agentic:\n    external_agents:\n      enabled: true\n      discovery:\n        enabled: true\n",
    )
    assert fn().passed  # missing registry remains optional when disabled or absent
    reg_file = en_dir / "config" / "agents" / "external-registry.yaml"
    reg_file.parent.mkdir(parents=True, exist_ok=True)
    for bad_reg in ("[", "[]", "{}", "agents: []", "agents: {bad-agent: []}"):
        reg_file.write_text(bad_reg, encoding="utf-8")
        bad = fn()
        assert bad.severity == "P1" and not bad.passed and "registry" in bad.message.lower()

    reg_file.write_text("schema_version: '1.0'\nagents: {}\n", encoding="utf-8")
    assert fn().passed
    with pytest.raises(FileNotFoundError):
        AgentRegistry.load(tmp_path / "missing_strict_dir", strict=True)


def test_explicitly_disabled_ext_agent_discovery_skips_cleanly(monkeypatch, tmp_path):
    _write_artha_cfg(
        tmp_path,
        "harness:\n  agentic:\n    external_agents:\n      enabled: true\n      discovery:\n        enabled: false\n",
    )
    for kind in ("package", "script"):
        mod = _readiness_surface(monkeypatch, tmp_path, kind)
        res = mod.check_ext_agent_discovery()
        assert res.passed and "discovery disabled" in res.message.lower()


def _work_health_root(tmp_path: Path, policy: str | None) -> Path:
    config = tmp_path / "config"
    config.mkdir()
    if policy is not None:
        (config / "work_connector_policy.yaml").write_text(policy, encoding="utf-8")
    return tmp_path


def _install_work_health_receiver(monkeypatch, receiver):
    package = types.ModuleType("work")
    package.__path__ = []  # type: ignore[attr-defined]
    module = types.ModuleType("work.addon_health")
    module.HealthDashboardSignal = receiver
    monkeypatch.setitem(sys.modules, "work", package)
    monkeypatch.setitem(sys.modules, "work.addon_health", module)


def _work_health_scripts(root: Path) -> Path:
    scripts = root / "scripts"
    scripts.mkdir(parents=True)
    return scripts


def _write_work_health_receiver(root: Path, body: str) -> Path:
    scripts = root / "scripts"
    work = scripts / "work"
    work.mkdir(parents=True)
    (work / "__init__.py").write_text("", encoding="utf-8")
    (work / "addon_health.py").write_text(body, encoding="utf-8")
    return scripts


def _pid_exits_within(pid: int, timeout: float) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if os.name == "nt":
            import ctypes
            from ctypes import wintypes

            kernel = ctypes.WinDLL("kernel32", use_last_error=True)
            kernel.OpenProcess.argtypes = [
                wintypes.DWORD, wintypes.BOOL, wintypes.DWORD,
            ]
            kernel.OpenProcess.restype = wintypes.HANDLE
            kernel.GetExitCodeProcess.argtypes = [
                wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD),
            ]
            kernel.GetExitCodeProcess.restype = wintypes.BOOL
            kernel.CloseHandle.argtypes = [wintypes.HANDLE]
            kernel.CloseHandle.restype = wintypes.BOOL
            handle = kernel.OpenProcess(0x1000, False, pid)
            if not handle:
                return True
            exit_code = wintypes.DWORD()
            running = (
                bool(kernel.GetExitCodeProcess(handle, ctypes.byref(exit_code)))
                and exit_code.value == 259
            )
            kernel.CloseHandle(handle)
            if not running:
                return True
        else:
            try:
                os.kill(pid, 0)
            except OSError:
                return True
        threading.Event().wait(0.02)
    return False


class TestWorkHealthKustoAuth:
    @pytest.fixture(autouse=True)
    def supported_host(self, monkeypatch):
        from preflight import runtime_checks

        monkeypatch.setattr(runtime_checks.platform, "system", lambda: "Windows")

    def test_f3_t16_missing_policy_disables_without_receiver(self, monkeypatch, tmp_path):
        from preflight import runtime_checks

        root = _work_health_root(tmp_path, None)
        monkeypatch.setattr(runtime_checks, "ARTHA_DIR", str(root))
        _install_work_health_receiver(monkeypatch, type("Receiver", (), {
            "__init__": lambda self: pytest.fail("disabled receiver was constructed"),
        }))

        result = runtime_checks.check_work_health_kusto_auth()

        assert result.passed
        assert "disabled" in result.message.lower()

    def test_f3_t16_false_policy_disables_without_receiver(
        self, monkeypatch, tmp_path,
    ):
        from preflight import runtime_checks

        root = _work_health_root(
            tmp_path,
            "routing:\n  work_health_dashboards:\n    enabled: false\n",
        )
        monkeypatch.setattr(runtime_checks, "ARTHA_DIR", str(root))
        _install_work_health_receiver(monkeypatch, type("Receiver", (), {
            "__init__": lambda self: pytest.fail("disabled receiver was constructed"),
        }))

        result = runtime_checks.check_work_health_kusto_auth()

        assert result.passed
        assert "disabled" in result.message.lower()

    @pytest.mark.parametrize(
        "policy",
        [
            "[",
            "routing: []",
            "routing:\n  work_health_dashboards: []",
            "routing:\n  work_health_dashboards:\n    enabled: maybe",
            "routing:\n  work_health_dashboards:\n    enabled: 'false'",
            "routing:\n  work_health_dashboards:\n    enabled: 0",
            "routing:\n  work_health_dashboards:\n    enabled: on",
            "routing:\n  ? [work_health_dashboards]\n  : invalid\n",
            (
                "routing:\n"
                "  work_health_dashboards:\n"
                "    enabled: false\n"
                "    enabled: true\n"
            ),
        ],
    )
    def test_f3_t16_invalid_policy_fails_before_receiver(
        self, monkeypatch, tmp_path, policy,
    ):
        from preflight import runtime_checks

        root = _work_health_root(tmp_path, policy)
        monkeypatch.setattr(runtime_checks, "ARTHA_DIR", str(root))
        _install_work_health_receiver(monkeypatch, type("Receiver", (), {
            "__init__": lambda self: pytest.fail("invalid policy constructed receiver"),
        }))

        result = runtime_checks.check_work_health_kusto_auth()

        assert not result.passed
        assert "invalid" in result.message.lower()

    @pytest.mark.parametrize(
        "value",
        ["date: 2026-99-99", "value: !!int abc"],
    )
    def test_f3_t16_pyyaml_constructor_errors_are_denied(
        self, monkeypatch, tmp_path, value,
    ):
        from preflight import runtime_checks

        root = _work_health_root(
            tmp_path,
            "routing:\n  work_health_dashboards:\n    enabled: true\n"
            f"    {value}\n",
        )
        monkeypatch.setattr(runtime_checks, "ARTHA_DIR", str(root))

        result = runtime_checks.check_work_health_kusto_auth()

        assert not result.passed
        assert "invalid" in result.message.lower()

    def test_f3_t16_missing_policy_loader_is_unavailable(
        self, monkeypatch, tmp_path,
    ):
        import builtins
        from preflight import runtime_checks

        root = _work_health_root(
            tmp_path,
            "routing:\n  work_health_dashboards:\n    enabled: true\n",
        )
        monkeypatch.setattr(runtime_checks, "ARTHA_DIR", str(root))
        original_import = builtins.__import__

        def missing_yaml(name, *args, **kwargs):
            if name == "yaml":
                raise ImportError("synthetic missing dependency")
            return original_import(name, *args, **kwargs)

        monkeypatch.setattr(builtins, "__import__", missing_yaml)

        result = runtime_checks.check_work_health_kusto_auth()

        assert not result.passed
        assert "loader" in result.message.lower()

    def test_f3_t16_policy_without_work_section_disables(
        self, monkeypatch, tmp_path,
    ):
        from preflight import runtime_checks

        root = _work_health_root(tmp_path, "{}\n")
        monkeypatch.setattr(runtime_checks, "ARTHA_DIR", str(root))

        result = runtime_checks.check_work_health_kusto_auth()

        assert result.passed
        assert "disabled" in result.message.lower()

    @pytest.mark.parametrize("deadline", [True, "soon", float("nan")])
    def test_f3_t17_invalid_shared_deadline_is_held(
        self, monkeypatch, tmp_path, deadline,
    ):
        from preflight import runtime_checks

        root = _work_health_root(
            tmp_path,
            "routing:\n  work_health_dashboards:\n    enabled: true\n",
        )
        monkeypatch.setattr(runtime_checks, "ARTHA_DIR", str(root))

        result = runtime_checks.check_work_health_kusto_auth(deadline=deadline)

        assert not result.passed
        assert "invalid" in result.message.lower()
        assert "deadline" in result.message.lower()

    def test_f3_t16_enabled_without_account_scope_binding_is_held(
        self, monkeypatch, tmp_path,
    ):
        from preflight import runtime_checks

        root = _work_health_root(
            tmp_path,
            "routing:\n  work_health_dashboards:\n    enabled: true\n",
        )
        monkeypatch.setattr(runtime_checks, "ARTHA_DIR", str(root))
        class Receiver:
            def __init__(self):
                pytest.fail("unbound receiver was constructed")

        _install_work_health_receiver(monkeypatch, Receiver)

        result = runtime_checks.check_work_health_kusto_auth(
            deadline=time.monotonic() + 10.0,
        )

        assert not result.passed
        assert "held" in result.message.lower()
        assert "account" in result.message.lower()
        assert "scope" in result.message.lower()

    def test_f3_t16_missing_receiver_module_is_handled(
        self, monkeypatch, tmp_path,
    ):
        from preflight import runtime_checks

        root = _work_health_root(
            tmp_path,
            "routing:\n  work_health_dashboards:\n    enabled: true\n",
        )
        monkeypatch.setattr(runtime_checks, "ARTHA_DIR", str(root))

        result = runtime_checks._run_bounded_work_health_probe(
            import_root=_work_health_scripts(root),
            account="synthetic-account",
            scope="work-health",
            query_parameters={},
            deadline=time.monotonic() + 10.0,
        )

        assert result["ok"] is False
        assert result["error"] == "NotInstalled"

    def test_f3_t17_invalid_bounded_request_is_rejected(
        self, monkeypatch, tmp_path,
    ):
        from preflight import runtime_checks

        monkeypatch.setattr(runtime_checks, "ARTHA_DIR", str(tmp_path))
        result = runtime_checks._run_bounded_work_health_probe(
            import_root=_work_health_scripts(tmp_path),
            account="",
            scope="work-health",
            query_parameters={},
            deadline=time.monotonic() + 10.0,
        )

        assert result == {"ok": False, "error": "ValueError"}

    def test_f3_t17_bounded_cleanup_error_propagates(
        self, monkeypatch, tmp_path,
    ):
        from lib.bounded_process import BoundedProcessCleanupError
        from preflight import runtime_checks

        monkeypatch.setattr(runtime_checks, "ARTHA_DIR", str(tmp_path))
        monkeypatch.setattr(
            runtime_checks,
            "run_bounded",
            MagicMock(side_effect=BoundedProcessCleanupError("synthetic")),
        )

        with pytest.raises(BoundedProcessCleanupError):
            runtime_checks._run_bounded_work_health_probe(
                import_root=_work_health_scripts(tmp_path),
                account="synthetic-account",
                scope="work-health",
                query_parameters={},
                deadline=time.monotonic() + 10.0,
            )

    @pytest.mark.parametrize(
        "completed",
        [
            types.SimpleNamespace(
                returncode=1,
                stdout=b"",
                stdout_truncated=False,
            ),
            types.SimpleNamespace(
                returncode=0,
                stdout=b"{",
                stdout_truncated=False,
            ),
            types.SimpleNamespace(
                returncode=0,
                stdout=b'{"ok": "invalid"}',
                stdout_truncated=False,
            ),
        ],
    )
    def test_f3_t16_invalid_bounded_result_is_not_authenticated(
        self, monkeypatch, tmp_path, completed,
    ):
        from preflight import runtime_checks

        monkeypatch.setattr(runtime_checks, "ARTHA_DIR", str(tmp_path))
        monkeypatch.setattr(
            runtime_checks, "run_bounded", MagicMock(return_value=completed),
        )

        result = runtime_checks._run_bounded_work_health_probe(
            import_root=_work_health_scripts(tmp_path),
            account="synthetic-account",
            scope="work-health",
            query_parameters={},
            deadline=time.monotonic() + 10.0,
        )

        assert result["ok"] is False
        assert result["error"] in {"RuntimeError", "TypeError"}

    def test_f3_t16_missing_is_available_is_handled(
        self, monkeypatch, tmp_path,
    ):
        from preflight import runtime_checks

        root = _work_health_root(
            tmp_path,
            "routing:\n  work_health_dashboards:\n    enabled: true\n",
        )
        monkeypatch.setattr(runtime_checks, "ARTHA_DIR", str(root))
        scripts = _write_work_health_receiver(
            root,
            "class SignalResult:\n"
            "    def ok(self): return True\n"
            "    data = {}\n"
            "class HealthDashboardSignal:\n"
            "    def query_incident_summary(self):\n"
            "        return SignalResult()\n",
        )

        result = runtime_checks._run_bounded_work_health_probe(
            import_root=scripts,
            account="synthetic-account",
            scope="work-health",
            query_parameters={},
            deadline=time.monotonic() + 10.0,
        )

        assert result["ok"] is False
        assert result["error"] == "AttributeError"

    def test_f3_t16_inherited_pythonpath_cannot_inject_receiver(
        self, monkeypatch, tmp_path,
    ):
        from preflight import runtime_checks

        root = _work_health_root(tmp_path, None)
        injected = tmp_path / "injected"
        work = injected / "work"
        work.mkdir(parents=True)
        (work / "__init__.py").write_text("", encoding="utf-8")
        (work / "addon_health.py").write_text(
            "class HealthDashboardSignal:\n"
            "    def is_available(self): return True\n"
            "    def query_incident_summary(self):\n"
            "        raise RuntimeError('injected receiver loaded')\n",
            encoding="utf-8",
        )
        monkeypatch.setattr(runtime_checks, "ARTHA_DIR", str(root))
        fixture_scripts = _work_health_scripts(root)
        monkeypatch.setenv("PYTHONPATH", str(injected))

        result = runtime_checks._run_bounded_work_health_probe(
            import_root=fixture_scripts,
            account="synthetic-account",
            scope="work-health",
            query_parameters={},
            deadline=time.monotonic() + 10.0,
        )

        assert result == {"ok": False, "error": "NotInstalled"}

    def test_f3_t16_site_initialization_cannot_preload_receiver(
        self, monkeypatch, tmp_path,
    ):
        from lib import bounded_process
        from preflight import runtime_checks

        root = _work_health_root(tmp_path, None)
        site_path = tmp_path / "synthetic-site"
        site_path.mkdir()
        marker = tmp_path / "sitecustomize-ran"
        (site_path / "sitecustomize.py").write_text(
            f"from pathlib import Path\nPath({str(marker)!r}).touch()\n",
            encoding="utf-8",
        )
        (site_path / "injected.pth").write_text(
            f"import pathlib; pathlib.Path({str(marker)!r}).touch()\n",
            encoding="utf-8",
        )
        fixture_scripts = _work_health_scripts(root)
        monkeypatch.setattr(runtime_checks, "ARTHA_DIR", str(root))
        monkeypatch.setenv("PYTHONPATH", str(site_path))
        commands = []
        real_run_bounded = bounded_process.run_bounded

        def observe(*args, **kwargs):
            commands.append(args[0])
            return real_run_bounded(*args, **kwargs)

        monkeypatch.setattr(runtime_checks, "run_bounded", observe)

        result = runtime_checks._run_bounded_work_health_probe(
            import_root=fixture_scripts,
            account="synthetic-account",
            scope="work-health",
            query_parameters={},
            deadline=time.monotonic() + 10.0,
        )

        assert result == {"ok": False, "error": "NotInstalled"}
        assert not marker.exists()
        assert commands and "-S" in commands[0]

    def test_f3_t16_real_scripts_receiver_is_not_visible_to_fixture_root(
        self, monkeypatch, tmp_path,
    ):
        from preflight import runtime_checks

        real_scripts = _write_work_health_receiver(
            tmp_path / "real-tree",
            "class HealthDashboardSignal:\n"
            "    def is_available(self): return True\n"
            "    def query_incident_summary(self):\n"
            "        raise RuntimeError('real receiver loaded')\n",
        )
        fixture_scripts = _work_health_scripts(tmp_path / "fixture-tree")
        monkeypatch.setattr(runtime_checks, "SCRIPTS_DIR", str(real_scripts))

        result = runtime_checks._run_bounded_work_health_probe(
            import_root=fixture_scripts,
            account="synthetic-account",
            scope="work-health",
            query_parameters={},
            deadline=time.monotonic() + 10.0,
        )

        assert result == {"ok": False, "error": "NotInstalled"}

    def test_f3_t16_real_receiver_shape_crosses_child_boundary(
        self, monkeypatch, tmp_path,
    ):
        from preflight import runtime_checks

        root = _work_health_root(tmp_path, None)
        monkeypatch.setattr(runtime_checks, "ARTHA_DIR", str(root))
        scripts = _write_work_health_receiver(
            root,
            "class SignalResult:\n"
            "    def __init__(self, data):\n"
            "        self.data = data\n"
            "    def ok(self): return True\n"
            "class HealthDashboardSignal:\n"
            "    def is_available(self): return True\n"
            "    def query_incident_summary(self):\n"
            "        return SignalResult({'scope': 'work-health'})\n",
        )

        result = runtime_checks._run_bounded_work_health_probe(
            import_root=scripts,
            account="synthetic-account",
            scope="work-health",
            query_parameters={},
            deadline=time.monotonic() + 10.0,
        )

        assert result == {"ok": True, "data": {"scope": "work-health"}}

    def test_f3_t17_slow_receiver_tree_is_killed_at_deadline(
        self, monkeypatch, tmp_path,
    ):
        from preflight import runtime_checks

        root = _work_health_root(tmp_path, None)
        monkeypatch.setattr(runtime_checks, "ARTHA_DIR", str(root))
        marker = root / "receiver-child-pid"
        scripts = _write_work_health_receiver(
            root,
            "import subprocess, sys, time\n"
            "from pathlib import Path\n"
            "class HealthDashboardSignal:\n"
            "    def is_available(self):\n"
            "        return True\n"
            "    def query_incident_summary(self):\n"
            "        child = subprocess.Popen([\n"
            "            sys.executable, '-c',\n"
            "            'import time; time.sleep(30)'\n"
            "        ])\n"
            f"        Path({str(marker)!r}).write_text("
            "str(child.pid), encoding='utf-8')\n"
            "        time.sleep(30)\n",
        )
        started = time.monotonic()

        with pytest.raises(subprocess.TimeoutExpired):
            runtime_checks._run_bounded_work_health_probe(
                import_root=scripts,
                account="synthetic-account",
                scope="work-health",
                query_parameters={},
                deadline=started + 10.0,
            )

        assert time.monotonic() - started < 12.5
        assert marker.exists()
        assert _pid_exits_within(int(marker.read_text(encoding="utf-8")), 2.0)

    def test_f3_t16_unsupported_host_is_separate(
        self, monkeypatch, tmp_path,
    ):
        from preflight import runtime_checks

        root = _work_health_root(
            tmp_path,
            "routing:\n  work_health_dashboards:\n    enabled: true\n",
        )
        monkeypatch.setattr(runtime_checks, "ARTHA_DIR", str(root))
        monkeypatch.setattr(runtime_checks.platform, "system", lambda: "Linux")

        result = runtime_checks.check_work_health_kusto_auth()

        assert not result.passed
        assert "platform" in result.message.lower()

    def test_f3_t17_expired_deadline_withholds_receiver(self, monkeypatch, tmp_path):
        from preflight import runtime_checks

        root = _work_health_root(
            tmp_path,
            "routing:\n  work_health_dashboards:\n    enabled: true\n",
        )
        monkeypatch.setattr(runtime_checks, "ARTHA_DIR", str(root))
        _install_work_health_receiver(monkeypatch, type("Receiver", (), {
            "__init__": lambda self: pytest.fail("expired deadline constructed receiver"),
        }))

        result = runtime_checks.check_work_health_kusto_auth(
            deadline=time.monotonic() - 1.0,
        )

        assert not result.passed
        assert "deadline" in result.message.lower()
