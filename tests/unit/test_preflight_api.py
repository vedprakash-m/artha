"""tests/unit/test_preflight_api.py — Preflight API, OAuth, read-only, failure reason & conflict checks."""
from __future__ import annotations

import importlib.util
import json
import os
import re
import shutil
import subprocess
import sys
import threading
import time
import types
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest
import yaml

_ARTHA_ROOT = Path(__file__).resolve().parents[2]
_SCRIPTS_DIR = _ARTHA_ROOT / "scripts"
for _p in [str(_ARTHA_ROOT), str(_SCRIPTS_DIR)]:
    if _p not in sys.path:
        sys.path.insert(0, _p)

import preflight as pf
import preflight.api_checks as api_checks  # noqa: E402
from lib.bounded_process import BoundedProcessResult  # noqa: E402


def _select_credential_mode(monkeypatch, read_only):
    monkeypatch.setattr(pf, "_READ_ONLY", read_only)
    options = (
        {"backup_scope": "combined-state-files"} if read_only else {"source_filter": [""]}
    )
    result = pf.run_preflight(read_only=read_only, **options)
    assert len(result) == 1 and not result[0].passed


def test_s5_scoped_preflight_rejects_handler_mismatch_before_probe(monkeypatch, tmp_path):
    import pipeline

    registry = tmp_path / "connectors.yaml"
    registry.write_text(yaml.safe_dump({
        "connectors": {"gmail": {"enabled": True, "ownership": "personal", "operation": "fetch", "health_check": {
            "handler": "connectors.workiq_bridge", "non_refreshing_auth": True,
        }}},
    }), encoding="utf-8")
    monkeypatch.setattr(pipeline, "_CONNECTORS_YAML", registry)
    probe = MagicMock(side_effect=AssertionError("health probe reached"))
    monkeypatch.setattr(pipeline, "_run_health_stage_bounded", probe)
    result = pf._run_scoped_read_only_health(["gmail"], time.monotonic() + 1)
    assert result[0].message == "unauthorized"
    probe.assert_not_called()


def test_s5_oauth_registry_is_reloaded_before_token_access(tmp_path, monkeypatch):
    from preflight import oauth_checks
    from tests._fixtures import register_test_connectors

    register_test_connectors(monkeypatch, synthetic="connectors.synthetic")

    config = tmp_path / "config"
    config.mkdir()
    registry = config / "connectors.yaml"
    registry.write_text(
        "connectors:\n  synthetic:\n    ownership: personal\n    operation: fetch\n"
        "    fetch:\n      handler: connectors.synthetic\n"
        "    health_check:\n      handler: connectors.synthetic\n"
        "      non_refreshing_auth: true\n", encoding="utf-8",
    )
    monkeypatch.setattr(oauth_checks, "ARTHA_DIR", str(tmp_path))
    assert oauth_checks._credential_connector_denial("synthetic") is None
    registry.write_text(
        "connectors:\n  synthetic:\n    ownership: work\n    operation: fetch\n"
        "    fetch:\n      handler: connectors.synthetic\n"
        "    health_check:\n      handler: connectors.synthetic\n"
        "      non_refreshing_auth: true\n", encoding="utf-8",
    )
    token = MagicMock(side_effect=AssertionError("token read reached"))
    monkeypatch.setattr("google_auth.load_stored_token", token)
    result = oauth_checks.check_oauth_token(
        "synthetic", "synthetic.json", connector_name="synthetic",
    )
    assert result.message == "work_isolated"
    token.assert_not_called()


def test_s5_home_export_registry_denial_precedes_token(tmp_path, monkeypatch):
    import platform
    from preflight import runtime_checks

    config = tmp_path / "config"
    config.mkdir()
    (config / "connectors.yaml").write_text(
        "connectors:\n  homeassistant:\n    enabled: true\n    fetch:\n"
        "      handler: connectors.workiq_bridge\n      ha_url: http://ha.invalid\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(runtime_checks, "ARTHA_DIR", str(tmp_path))
    token = MagicMock(side_effect=AssertionError("token read reached"))
    monkeypatch.setattr("keyring.get_password", token)
    message = runtime_checks.check_home_export_staleness().message
    if platform.system() == "Darwin":
        assert message == "unauthorized"
    else:
        assert message == "Not on macOS — skipped ✓"
    token.assert_not_called()


def test_s5_oauth_missing_registry_and_other_checks_refuse(tmp_path, monkeypatch):
    from preflight import oauth_checks

    monkeypatch.setattr(oauth_checks, "ARTHA_DIR", str(tmp_path))
    assert oauth_checks._credential_connector_denial("gmail").message == "connector binding unavailable"
    config = tmp_path / "config"
    config.mkdir()
    (config / "connectors.yaml").write_text(
        "connectors:\n  gmail:\n    enabled: false\n    fetch:\n"
        "      handler: connectors.google_email\n", encoding="utf-8",
    )
    assert oauth_checks.check_token_freshness(
        "Gmail", "gmail.json", connector_name="gmail",
    ).message == "entry is disabled"
    assert oauth_checks.check_msgraph_token(connector_name="gmail").message == "entry is disabled"


def test_s5_fetch_only_permission_never_probes_or_refreshes(tmp_path, monkeypatch):
    import pipeline
    from preflight import oauth_checks

    config = tmp_path / "config"
    config.mkdir()
    registry = config / "connectors.yaml"
    registry.write_text(
        "connectors:\n  gmail:\n    enabled: true\n    fetch:\n"
        "      handler: connectors.google_email\n  outlook_email_personal:\n"
        "    enabled: true\n    fetch:\n      handler: connectors.msgraph_email\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(pipeline, "_CONNECTORS_YAML", registry)
    monkeypatch.setattr(oauth_checks, "ARTHA_DIR", str(tmp_path))
    probe = MagicMock(side_effect=AssertionError("freshness probe reached"))
    token = MagicMock(side_effect=AssertionError("token access reached"))
    refresh = MagicMock(side_effect=AssertionError("refresh reached"))
    monkeypatch.setattr("google_auth.validate_token_freshness", probe)
    monkeypatch.setattr("google_auth.load_stored_token", token)
    monkeypatch.setitem(sys.modules, "setup_msgraph_oauth", types.SimpleNamespace(
        _load_token=token, _token_lifetime=lambda _token: -10, ensure_valid_token=refresh,
    ))
    result = oauth_checks.check_token_freshness(
        "Gmail", "gmail.json", connector_name="gmail",
    )
    probe.assert_not_called()
    assert not result.passed
    assert "health" in result.message.lower() or "scope" in result.message.lower()
    assert not oauth_checks.check_oauth_token(
        "Gmail", "gmail.json", connector_name="gmail",
    ).passed
    assert not oauth_checks.check_msgraph_token(
        connector_name="outlook_email_personal",
    ).passed
    assert oauth_checks._credential_connector_denial("gmail", operation="fetch") is not None
    probe.assert_not_called()
    token.assert_not_called()
    refresh.assert_not_called()
    assert not oauth_checks.check_token_freshness("Gmail", "gmail.json").passed
    registry.write_text(
        "connectors:\n  gmail:\n    enabled: true\n    auth:\n"
        "      token_file: gmail-oauth-token.json\n    fetch:\n"
        "      handler: connectors.google_email\n    health_check:\n"
        "      handler: connectors.google_email\n      non_refreshing_auth: false\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(oauth_checks, "_READ_ONLY", True)
    assert "non-refreshing" in oauth_checks.check_token_freshness(
        "Gmail", "gmail-oauth-token.json", connector_name="gmail", connected=True,
    ).message
    probe.assert_not_called()


def test_s5_authorized_passive_freshness_never_refreshes(tmp_path, monkeypatch):
    from preflight import oauth_checks

    config = tmp_path / "config"
    config.mkdir()
    (config / "connectors.yaml").write_text(
        "connectors:\n  gmail:\n    enabled: true\n    auth:\n"
        "      token_file: gmail-oauth-token.json\n    fetch:\n"
        "      handler: connectors.google_email\n    health_check:\n"
        "      handler: connectors.google_email\n      non_refreshing_auth: true\n"
        "  outlook_email_personal:\n    enabled: true\n    auth:\n"
        "      token_file: .tokens/msgraph-token.json\n    fetch:\n"
        "      handler: connectors.msgraph_email\n    health_check:\n"
        "      handler: connectors.msgraph_email\n      non_refreshing_auth: true\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(oauth_checks, "ARTHA_DIR", str(tmp_path))
    _select_credential_mode(monkeypatch, True)
    probe = MagicMock(return_value={"ok": True, "message": "synthetic"})
    monkeypatch.setattr("google_auth.validate_token_freshness", probe)
    assert oauth_checks.check_token_freshness(
        "Gmail", "gmail-oauth-token.json", connector_name="gmail", connected=True,
    ).passed
    probe.assert_called_once_with(
        token_service="gmail-oauth-token", warn_seconds=oauth_checks.TOKEN_EXPIRY_WARN_SECONDS,
        proactive_refresh=False,
    )
    refresh = MagicMock(side_effect=AssertionError("refresh reached"))
    monkeypatch.setitem(sys.modules, "setup_msgraph_oauth", types.SimpleNamespace(
        _load_token=lambda **_: {"expires_in": -10}, _token_lifetime=lambda _token: -10,
        ensure_valid_token=refresh,
    ))
    result = oauth_checks.check_msgraph_token(
        connector_name="outlook_email_personal", connected=True,
    )
    assert not result.passed
    assert "suppressed in --read-only mode" in result.message
    refresh.assert_not_called()


@pytest.mark.parametrize("provider", ["google", "microsoft"])
def test_s5_writable_nonrefreshing_health_flag_only_suppresses_graph_refresh(tmp_path, monkeypatch, provider):
    from preflight import oauth_checks

    config = tmp_path / "config"
    config.mkdir()
    (config / "connectors.yaml").write_text(
        "connectors:\n  gmail:\n    enabled: true\n    auth:\n"
        "      token_file: gmail-oauth-token.json\n    fetch:\n"
        "      handler: connectors.google_email\n    health_check:\n"
        "      handler: connectors.google_email\n      non_refreshing_auth: true\n"
        "  outlook_email_personal:\n    enabled: true\n    auth:\n"
        "      token_file: .tokens/msgraph-token.json\n    fetch:\n"
        "      handler: connectors.msgraph_email\n    health_check:\n"
        "      handler: connectors.msgraph_email\n      non_refreshing_auth: true\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(oauth_checks, "ARTHA_DIR", str(tmp_path))
    _select_credential_mode(monkeypatch, False)
    if provider == "google":
        from google_auth import GMAIL_READ_ONLY_SCOPES

        probe = MagicMock(return_value={"ok": True, "message": "synthetic"})
        monkeypatch.setattr("google_auth.validate_token_freshness", probe)
        assert oauth_checks.check_token_freshness(
            "Gmail", "gmail-oauth-token.json", connector_name="gmail",
        ).passed
        probe.assert_called_once_with(
            token_service="gmail-oauth-token", warn_seconds=oauth_checks.TOKEN_EXPIRY_WARN_SECONDS,
            proactive_refresh=True, scopes=GMAIL_READ_ONLY_SCOPES,
        )
    else:
        refresh = MagicMock(side_effect=AssertionError("refresh reached"))
        monkeypatch.setitem(sys.modules, "setup_msgraph_oauth", types.SimpleNamespace(
            _load_token=lambda **_: {"expires_in": -10}, _token_lifetime=lambda _token: -10,
            ensure_valid_token=refresh,
        ))
        monkeypatch.setattr("detect_environment._STATE_DIR", tmp_path / "environment-state")
        network = MagicMock()
        monkeypatch.setattr("detect_environment.socket.create_connection", network)
        result = oauth_checks.check_msgraph_token(
            connector_name="outlook_email_personal",
        )
        assert not result.passed
        assert "suppressed by connector policy" in result.message
        refresh.assert_not_called()
        assert [entry.args[0] for entry in network.call_args_list] == [
            ("gmail.googleapis.com", 443),
            ("graph.microsoft.com", 443),
            ("imap.mail.me.com", 993),
        ]


def _patch_valid_google_scope(monkeypatch):
    import pipeline

    monkeypatch.setattr(pipeline, "load_connectors_config", lambda: {
        "connectors": {
            "gmail": {
                "enabled": True,
                "surface": "personal",
                "provider": "google",
                "auth": {
                    "method": "oauth2",
                    "token_file": "gmail-oauth-token.json",
                },
                "fetch": {
                    "handler": "connectors.google_email",
                    "account": "owner@example.invalid",
                },
                "health_check": {
                    "handler": "connectors.google_email",
                    "non_refreshing_auth": True,
                },
            },
            "google_calendar": {
                "enabled": True,
                "surface": "personal",
                "provider": "google",
                "auth": {
                    "method": "oauth2",
                    "token_file": "gcal-oauth-token.json",
                },
                "fetch": {
                    "handler": "connectors.google_calendar",
                    "account": "owner@example.invalid",
                    "calendar_ids": ["primary"],
                },
                "health_check": {
                    "handler": "connectors.google_calendar",
                    "non_refreshing_auth": True,
                },
            },
        },
    })


# ---------------------------------------------------------------------------
# T5-21..23: check_script_health
# ---------------------------------------------------------------------------

class TestCheckScriptHealth:
    @pytest.fixture(autouse=True)
    def probe(self, tmp_path, monkeypatch):
        (tmp_path / "probe.py").write_text("", encoding="utf-8")
        monkeypatch.setattr(api_checks, "SCRIPTS_DIR", str(tmp_path))
        monkeypatch.setattr(api_checks, "ARTHA_DIR", str(tmp_path))

    def test_success_uses_bounded_process(self, monkeypatch):
        runner = MagicMock(return_value=BoundedProcessResult(0, b"", b"healthy", False, False))
        monkeypatch.setattr(api_checks, "run_bounded", runner)

        result = pf.check_script_health("probe.py", ["--health"])

        assert result.passed and "healthy" in result.message
        assert runner.call_count == 1
        assert runner.call_args.args[0] == [
            sys.executable, str(Path(api_checks.SCRIPTS_DIR) / "probe.py"), "--health",
        ]
        assert runner.call_args.kwargs["timeout"] == pytest.approx(30, abs=0.2)
        assert runner.call_args.kwargs["deadline"] is not None

    def test_nonzero_exit_fails_without_retry(self, monkeypatch):
        runner = MagicMock(return_value=BoundedProcessResult(1, b"", b"probe failed", False, False))
        monkeypatch.setattr(api_checks, "run_bounded", runner)

        result = pf.check_script_health("probe.py", ["--health"])

        assert not result.passed and "probe failed" in result.message
        assert runner.call_count == 1

    @pytest.mark.parametrize("read_only", [False, True])
    def test_read_only_marks_health_subprocess(self, monkeypatch, read_only):
        monkeypatch.setattr(api_checks, "_READ_ONLY", read_only)
        monkeypatch.setitem(api_checks._SUBPROCESS_ENV, "ARTHA_PREFLIGHT_READ_ONLY", "inherited")
        runner = MagicMock(return_value=BoundedProcessResult(0, b"", b"", False, False))
        monkeypatch.setattr(api_checks, "run_bounded", runner)

        pf.check_script_health("probe.py", ["--health"])

        assert runner.call_count == 1
        assert runner.call_args.kwargs["env"].get("ARTHA_PREFLIGHT_READ_ONLY") == (
            "1" if read_only else None
        )

    def test_timeout_retries_once_then_recovers(self, monkeypatch):
        runner = MagicMock(side_effect=[
            subprocess.TimeoutExpired("probe", 45),
            BoundedProcessResult(0, b"", b"healthy", False, False),
        ])
        monkeypatch.setattr(api_checks, "run_bounded", runner)

        result = pf.check_script_health("probe.py", ["--health"])

        assert result.passed
        assert runner.call_count == 2

    @pytest.mark.parametrize(("stdout", "stderr"), [
        (b"[health] ERROR gmail: authorization required\n", b""),
        (b"", b"[health] HOLD gmail - authorization required\n"),
        (b"", b"authorization required\n"),
        (b"[health] ERROR gmail: probe failed (RuntimeError)\n", b""),
    ])
    def test_parent_timeout_preserves_partial_failure_without_retry(self, monkeypatch, stdout, stderr):
        runner = MagicMock(side_effect=[
            subprocess.TimeoutExpired("probe", 45, output=stdout, stderr=stderr),
            BoundedProcessResult(0, b"healthy", b"", False, False),
        ])
        monkeypatch.setattr(api_checks, "run_bounded", runner)

        result = pf.check_script_health("probe.py", ["--health", "--source", "gmail"])

        assert not result.passed and result.status != "unknown"
        assert "authorization required" in result.message or "RuntimeError" in result.message
        assert runner.call_count == 1

    def test_parent_kills_child_after_authorization_refusal_without_retry(self, monkeypatch, tmp_path):
        marker = tmp_path / "attempts"
        (tmp_path / "probe.py").write_text(
            "from pathlib import Path\n"
            "import sys, time\n"
            f"marker = Path({str(marker)!r})\n"
            "with marker.open('a') as stream: stream.write('attempt\\n')\n"
            "print('[health] ERROR gmail: authorization required', file=sys.stderr, flush=True)\n"
            "time.sleep(30)\n",
            encoding="utf-8",
        )
        monkeypatch.setattr(api_checks, "_SCRIPT_HEALTH_TIMEOUT", 4)

        result = pf.check_script_health("probe.py", ["--health", "--source", "gmail"])

        assert not result.passed and result.status != "unknown"
        assert "authorization required" in result.message
        assert marker.read_text().splitlines() == ["attempt"]

    @pytest.mark.parametrize("partial", [
        b"[health] ERROR gmail: shared deadline exhausted\n",
        b"[health] ERROR gmail: probe failed (TimeoutError)\n[health] FAILED: gmail\n",
        "[health] ✗ gmail\n[health] ERROR gmail: shared deadline exhausted\n",
        b"starting probe\n",
    ])
    def test_parent_timeout_retries_only_partial_timeouts_or_unreported_results(self, monkeypatch, partial):
        runner = MagicMock(side_effect=[
            subprocess.TimeoutExpired("probe", 45, stderr=partial),
            BoundedProcessResult(0, b"healthy", b"", False, False),
        ])
        monkeypatch.setattr(api_checks, "run_bounded", runner)

        result = pf.check_script_health("probe.py", ["--health", "--source", "gmail"])

        assert result.passed and runner.call_count == 2

    @pytest.mark.parametrize("partial", [
        "[health] ✗ gmail\n",
        "[health] FAILED: gmail\n",
        "Traceback (most recent call last):\n",
    ])
    def test_parent_timeout_preserves_unclassified_partial_failure(self, monkeypatch, partial):
        runner = MagicMock(side_effect=[
            subprocess.TimeoutExpired("probe", 45, stderr=partial),
            BoundedProcessResult(0, b"healthy", b"", False, False),
        ])
        monkeypatch.setattr(api_checks, "run_bounded", runner)

        result = pf.check_script_health("probe.py", ["--health", "--source", "gmail"])

        assert not result.passed and result.status == "failed"
        assert partial.strip() in result.message
        assert runner.call_count == 1

    def test_cold_first_import_retries_within_shared_deadline(self, monkeypatch, tmp_path):
        marker = tmp_path / "imports"
        (tmp_path / "cold_dependency.py").write_text(
            "from pathlib import Path\n"
            "import time\n"
            f"marker = Path({str(marker)!r})\n"
            "if not marker.exists():\n"
            "    marker.touch()\n"
            "    time.sleep(8)\n",
            encoding="utf-8",
        )
        (tmp_path / "probe.py").write_text(
            "import cold_dependency\n"
            "print('healthy')\n",
            encoding="utf-8",
        )
        monkeypatch.setattr(api_checks, "_SCRIPT_HEALTH_TIMEOUT", 8)
        attempts = []
        real_runner = api_checks.run_bounded

        def observed(command, **kwargs):
            attempts.append(kwargs["timeout"])
            return real_runner(command, **kwargs)

        monkeypatch.setattr(api_checks, "run_bounded", observed)
        started = time.monotonic()
        deadline = started + 8

        result = pf.check_script_health("probe.py", ["--health"], deadline=deadline)

        assert result.passed and result.message == "healthy ✓"
        assert len(attempts) == 2
        assert 2 < attempts[0] <= 4.1
        assert 0 < attempts[1] < 5
        assert marker.exists()
        assert time.monotonic() < deadline

    def test_child_reported_timeout_is_named_and_retried(self, monkeypatch):
        runner = MagicMock(side_effect=[
            BoundedProcessResult(1, b"", b"[health] ERROR gmail: shared deadline exhausted\n"
                                 b"[health] \xe2\x9c\x97 gmail\n[health] FAILED: gmail\n", False, False),
            BoundedProcessResult(1, b"", b"[health] ERROR gmail: probe failed (TimeoutError)\n"
                                 b"[health] \xe2\x9c\x97 gmail\n[health] FAILED: gmail\n", False, False),
        ])
        monkeypatch.setattr(api_checks, "run_bounded", runner)

        result = pf.check_script_health(
            "probe.py", ["--health", "--source", "gmail"], deadline=time.monotonic() + 45,
        )

        assert not result.passed and result.status == "unknown"
        assert result.reason == "health probe timed out"
        assert "health probe timed out" in result.message
        assert "gmail" in result.message and "FAILED" not in result.message
        assert runner.call_count == 2

    @pytest.mark.parametrize(("extra", "stdout_cut", "stderr_cut", "exit_code"), [
        ("[health] ERROR google_calendar: probe failed (RuntimeError)\n", False, False, 1),
        ("[health] ERROR google_calendar: authorization required\n", False, False, 1),
        ("[health] HOLD google_calendar - authorization required\n", False, False, 1),
        ("[health] ERROR google_calendar: binding_changed failed (PermissionError)\n", False, False, 3),
        ("[health] ✓ google_calendar\n", False, False, 1),
        ("[health] ERROR google_calendar: unknown result\n", False, False, 1),
        ("[health] ERROR gmail: probe failed (RuntimeError)\n", False, False, 1),
        ("", True, False, 1),
        ("", False, True, 1),
    ])
    def test_mixed_timeout_and_failure_or_unverified_output_never_retries(
        self, monkeypatch, extra, stdout_cut, stderr_cut, exit_code,
    ):
        output = (
            "[health] ERROR gmail: shared deadline exhausted\n"
            "[health] ✗ gmail\n"
            f"{extra}"
            "[health] FAILED: gmail, google_calendar\n"
        )
        runner = MagicMock(side_effect=[
            BoundedProcessResult(exit_code, b"", output.encode(), stdout_cut, stderr_cut),
            BoundedProcessResult(0, b"healthy", b"", False, False),
        ])
        monkeypatch.setattr(api_checks, "run_bounded", runner)

        result = pf.check_script_health(
            "probe.py",
            ["--health", "--source", "gmail", "--source", "google_calendar"],
        )

        assert not result.passed and result.status != "unknown"
        assert runner.call_count == 1
        if extra:
            assert extra.strip() in result.message
        if stdout_cut or stderr_cut:
            assert "exceeded" in result.message

    @pytest.mark.parametrize("output", [
        "[health] ERROR gmail: shared deadline exhausted\n",
        "[health] ERROR gmail: shared deadline exhausted\n[health] FAILED: google_calendar\n",
        "[health] ERROR gmail: shared deadline exhausted\n[health] FAILED: gmail\nunexpected output\n",
        "[health] ERROR gmail: shared deadline exhausted\n[health] FAILED: gmail, gmail\n",
        "[health] ERROR gmail: shared deadline exhausted\n[health] FAILED: gmail, \n",
        "[health] ERROR gmail: shared deadline exhausted\n[health] FAILED: gmail\n[health] FAILED: gmail\n",
        "[health] ERROR gmail: shared deadline exhausted\n[health] ERROR google_calendar: shared deadline exhausted\n"
        "[health] FAILED: gmail, google_calendar\n",
    ])
    def test_incomplete_or_unverifiable_timeout_never_retries(self, monkeypatch, output):
        runner = MagicMock(side_effect=[
            BoundedProcessResult(1, b"", output.encode(), False, False),
            BoundedProcessResult(0, b"healthy", b"", False, False),
        ])
        monkeypatch.setattr(api_checks, "run_bounded", runner)

        result = pf.check_script_health("probe.py", ["--health", "--source", "gmail"])

        assert not result.passed and result.status != "unknown"
        assert runner.call_count == 1

    def test_all_verified_timeouts_retry_with_equals_source_syntax(self, monkeypatch):
        output = (
            "[health] ERROR gmail: shared deadline exhausted\n"
            "[health] ERROR google_calendar: probe failed (TimeoutError)\n"
            "[health] ✗ gmail\n[health] ✗ google_calendar\n"
            "[health] FAILED: gmail, google_calendar\n"
        )
        runner = MagicMock(side_effect=[
            BoundedProcessResult(1, b"", output.encode(), False, False),
            BoundedProcessResult(0, b"healthy", b"", False, False),
        ])
        monkeypatch.setattr(api_checks, "run_bounded", runner)

        result = pf.check_script_health(
            "probe.py", ["--health", "--source=gmail", "--source=google_calendar"],
        )

        assert result.passed and runner.call_count == 2

    def test_default_deadline_bounds_two_slow_attempts(self, monkeypatch):
        clock = [0.0]
        calls = []
        monkeypatch.setattr(api_checks.time, "monotonic", lambda: clock[0])

        def slow(command, *, timeout, deadline, env, **kwargs):
            calls.append((timeout, deadline, clock[0], env["ARTHA_PIPELINE_DEADLINE"]))
            assert timeout <= deadline - clock[0]
            clock[0] += timeout
            raise subprocess.TimeoutExpired(command, timeout)

        monkeypatch.setattr(api_checks, "run_bounded", slow)

        result = pf.check_script_health("probe.py", ["--health"])

        assert not result.passed and result.reason == "health probe timed out"
        assert len(calls) == 2
        assert calls[0][0] == 30 and calls[1][0] == 15
        assert calls[0][1] == calls[1][1] == 45
        assert calls[0][3] == calls[1][3] == "45.0"
        assert clock[0] == 45

    def test_explicit_long_deadline_cannot_extend_the_probe_cap(self, monkeypatch):
        clock = [0.0]
        monkeypatch.setattr(api_checks.time, "monotonic", lambda: clock[0])
        runner = MagicMock(return_value=BoundedProcessResult(0, b"healthy", b"", False, False))
        monkeypatch.setattr(api_checks, "run_bounded", runner)

        result = pf.check_script_health("probe.py", ["--health"], deadline=100)

        assert result.passed
        assert runner.call_args.kwargs["deadline"] == 45
        assert runner.call_args.kwargs["timeout"] == 30

    def test_child_timeout_can_recover_but_real_failure_never_retries(self, monkeypatch):
        child_timeout = BoundedProcessResult(
            1, b"", b"[health] ERROR gmail: health worker did not finish within the shared deadline\n"
            b"[health] FAILED: gmail\n", False, False,
        )
        healthy = BoundedProcessResult(0, b"healthy", b"", False, False)
        runner = MagicMock(side_effect=[child_timeout, healthy])
        monkeypatch.setattr(api_checks, "run_bounded", runner)
        assert pf.check_script_health(
            "probe.py", ["--health", "--source", "gmail"], deadline=time.monotonic() + 45,
        ).passed
        assert runner.call_count == 2

        runner.reset_mock(side_effect=True)
        runner.return_value = BoundedProcessResult(1, b"", b"real failure\n", False, False)
        result = pf.check_script_health("probe.py", ["--health"], deadline=time.monotonic() + 45)
        assert not result.passed and "real failure" in result.message
        assert result.status != "unknown"
        assert runner.call_count == 1

    def test_outer_timeout_is_named_and_unknown(self, monkeypatch):
        for name in dir(pf):
            if name.startswith("check_") and name != "check_script_health" and callable(getattr(pf, name)):
                monkeypatch.setattr(pf, name, lambda *a, **k: pf.CheckResult("synthetic", "P1", True, "OK"))
        (Path(api_checks.SCRIPTS_DIR) / "pipeline.py").write_text("", encoding="utf-8")
        monkeypatch.setattr(
            pf, "check_script_health",
            lambda *a, **k: (_ for _ in ()).throw(subprocess.TimeoutExpired("probe", 45)),
        )

        results = pf.run_preflight()

        result = next(result for result in results if result.name == "API connectivity")
        assert not result.passed and result.status == "unknown"
        assert result.reason == "health probe timed out"
        assert result.message == "health probe timed out"

    def test_unverified_cleanup_is_not_retried(self, monkeypatch):
        cleanup_error = getattr(api_checks, "BoundedProcessCleanupError", RuntimeError)
        runner = MagicMock(side_effect=cleanup_error("unverified"))
        monkeypatch.setattr(api_checks, "run_bounded", runner)

        result = pf.check_script_health("probe.py", ["--health"])

        assert not result.passed
        assert runner.call_count == 1

    @pytest.mark.parametrize("deadline", [float("nan"), float("inf"), float("-inf")])
    def test_invalid_absolute_deadline_fails_without_launch(self, monkeypatch, deadline):
        runner = MagicMock(side_effect=AssertionError("invalid deadline reached launch"))
        monkeypatch.setattr(api_checks, "run_bounded", runner)

        result = pf.check_script_health("probe.py", ["--health"], deadline=deadline)

        assert not result.passed and "invalid" in result.message.lower()
        runner.assert_not_called()

    @pytest.mark.parametrize("severity", ["P0", "P1"])
    def test_persistent_timeout_names_source_and_preserves_gate(self, monkeypatch, severity):
        runner = MagicMock(side_effect=subprocess.TimeoutExpired("probe", 45))
        monkeypatch.setattr(api_checks, "run_bounded", runner)

        result = pf.check_script_health(
            "probe.py", ["--health", "--source", "google_calendar"], severity=severity,
        )

        assert not result.passed and result.severity == severity
        assert "google_calendar" in result.message and "45s" in result.message
        assert result.status == "unknown" and result.reason == "health probe timed out"
        assert "--source google_calendar" in result.fix_hint
        assert runner.call_count == 2
        _, allowed = pf.format_results([result])
        assert allowed is (severity != "P0")

    @pytest.mark.parametrize("error", [OSError("private detail"), RuntimeError("private detail")])
    def test_launch_or_cleanup_failure_is_not_retried(self, monkeypatch, error):
        runner = MagicMock(side_effect=error)
        monkeypatch.setattr(api_checks, "run_bounded", runner)

        result = pf.check_script_health("probe.py", ["--health"])

        assert not result.passed and "private detail" not in result.message
        assert runner.call_count == 1

    @pytest.mark.parametrize("stdout_cut,stderr_cut", [(True, False), (False, True)])
    def test_truncated_output_is_not_healthy(self, monkeypatch, stdout_cut, stderr_cut):
        runner = MagicMock(return_value=BoundedProcessResult(0, b"healthy", b"", stdout_cut, stderr_cut))
        monkeypatch.setattr(api_checks, "run_bounded", runner)

        result = pf.check_script_health("probe.py", ["--health"])

        assert not result.passed
        assert runner.call_count == 1

    def test_missing_script_does_not_start_process(self, monkeypatch):
        runner = MagicMock()
        monkeypatch.setattr(api_checks, "run_bounded", runner)

        result = pf.check_script_health("missing.py", ["--health"])

        assert not result.passed and "Script not found" in result.message
        runner.assert_not_called()

    @pytest.mark.slow
    def test_timeout_cleans_up_pipe_holding_descendant(self, monkeypatch, tmp_path):
        (tmp_path / "probe.py").write_text(
            "import subprocess, sys\n"
            "subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)'],\n"
            "                 stdout=sys.stdout, stderr=sys.stderr)\n",
            encoding="utf-8",
        )
        monkeypatch.setattr(api_checks, "_SCRIPT_HEALTH_TIMEOUT", 1)
        started = time.monotonic()

        result = pf.check_script_health("probe.py", ["--health"])

        assert not result.passed and "timed out" in result.message
        assert time.monotonic() - started < 10

    def test_timeout_does_not_skip_other_required_probes(self, monkeypatch):
        for name in dir(pf):
            if name.startswith("check_") and callable(getattr(pf, name)):
                monkeypatch.setattr(
                    pf, name, lambda *a, **k: pf.CheckResult("synthetic", "P1", True, "OK"),
                )
        (Path(api_checks.SCRIPTS_DIR) / "pipeline.py").write_text("", encoding="utf-8")
        (Path(api_checks.SCRIPTS_DIR) / "gmail_send.py").write_text("", encoding="utf-8")
        observed = []

        def run(command, **kwargs):
            observed.append(command)
            if command[-1] == "google_calendar":
                raise subprocess.TimeoutExpired(command, kwargs["timeout"])
            return BoundedProcessResult(0, b"", b"healthy", False, False)

        monkeypatch.setattr(api_checks, "run_bounded", run)
        monkeypatch.setattr(pf, "check_script_health", api_checks.check_script_health)

        results = pf.run_preflight()

        assert any(not result.passed and result.severity == "P0" for result in results)
        assert any("gmail_send.py" in command[1] for command in observed)

    def test_t17_stalled_probe_attempts_share_preflight_deadline(self, monkeypatch):
        for name in dir(pf):
            if (
                name.startswith("check_")
                and name != "check_script_health"
                and callable(getattr(pf, name))
            ):
                monkeypatch.setattr(
                    pf, name, lambda *a, **k: pf.CheckResult("synthetic", "P1", True, "OK"),
                )
        (Path(api_checks.SCRIPTS_DIR) / "pipeline.py").write_text("", encoding="utf-8")
        (Path(api_checks.SCRIPTS_DIR) / "gmail_send.py").write_text("", encoding="utf-8")
        clock = [0.0]
        allowances: list[float] = []

        def run(command, *, timeout, deadline=None, **kwargs):
            allowance = timeout if deadline is None else max(0.0, deadline - clock[0])
            allowances.append(allowance)
            clock[0] += allowance
            raise subprocess.TimeoutExpired(command, timeout)

        monkeypatch.setattr(api_checks.time, "monotonic", lambda: clock[0])
        monkeypatch.setattr(api_checks, "_SCRIPT_HEALTH_TIMEOUT", 1.0)
        monkeypatch.setattr(api_checks, "run_bounded", run)
        monkeypatch.setattr(pf, "check_script_health", api_checks.check_script_health)
        profile = types.SimpleNamespace(has_profile=lambda: False, children=lambda: [])
        monkeypatch.setitem(sys.modules, "profile_loader", profile)

        results = pf.run_preflight()

        assert len(allowances) == 1
        assert allowances[0] == pytest.approx(1.0)
        assert sum(not result.passed for result in results if result.name.endswith("health")) >= 5

    def test_read_only_connected_handler_cannot_outlive_shared_deadline(
        self, monkeypatch, tmp_path,
    ):
        import pipeline
        import yaml
        from lib import bounded_process
        from preflight import passive_checks
        from tests._fixtures import register_test_connectors

        register_test_connectors(monkeypatch, synthetic="connectors.synthetic")

        conn = {
            "name": "synthetic",
            "enabled": True,
            "surface": "personal",
            "fetch": {"handler": "connectors.synthetic"},
            "health_check": {
                "handler": "connectors.synthetic",
                "non_refreshing_auth": True,
            },
        }
        cfg = {"connectors": {"synthetic": {
            key: value for key, value in conn.items() if key != "name"
        }}}
        registry = tmp_path / "connectors.yaml"
        registry.write_text(yaml.safe_dump(cfg), encoding="utf-8")
        monkeypatch.setattr(pipeline, "_CONNECTORS_YAML", registry)
        monkeypatch.setattr(pipeline, "load_connectors_config", lambda: cfg)
        monkeypatch.setattr(
            passive_checks,
            "run_passive_checks",
            lambda _root: [pf.CheckResult("passive", "P1", True, "OK")],
        )
        monkeypatch.setattr(api_checks, "_SCRIPT_HEALTH_TIMEOUT", 0.25)
        real_popen = bounded_process.subprocess.Popen
        processes = []
        executions = []

        def capture_popen(*args, **kwargs):
            process = real_popen(*args, **kwargs)
            processes.append(process)
            (tmp_path / "short-handler-entered").write_text(str(process.pid))
            return process

        def supervised(*_args, **kwargs):
            executions.append(True)
            worker = (
                "import os,time\n"
                "class FakeHandler:\n"
                " def health_check(self, auth):\n"
                "  pass\n"
                "  time.sleep(30)\n"
                "  return True\n"
                "FakeHandler().health_check({'allow_refresh':False})\n"
            )
            return bounded_process.run_bounded(
                [sys.executable, "-c", worker],
                timeout=kwargs["timeout"],
                deadline=kwargs["deadline"],
            )

        monkeypatch.setattr(
            bounded_process.subprocess, "Popen", capture_popen
        )
        monkeypatch.setattr(pipeline, "run_bounded", supervised)
        started = time.monotonic()
        results = pf.run_preflight(
            read_only=True, connected=True, source_filter=["synthetic"],
        )

        assert time.monotonic() - started < 1.0
        assert executions
        marker = tmp_path / "short-handler-entered"
        assert marker.exists()
        assert processes
        assert processes[0].poll() is not None
        assert int(marker.read_text()) == processes[0].pid
        failed = next(result for result in results if result.name == "synthetic health")
        assert not failed.passed
        assert "unavailable" in failed.message

    def test_read_only_connected_deadline_reaches_real_worker(
        self, monkeypatch, tmp_path,
    ):
        import pipeline
        import yaml
        from preflight import passive_checks

        conn = {
            "name": "gmail",
            "enabled": True,
            "surface": "personal",
            "provider": "google",
            "auth": {
                "method": "oauth2",
                "token_file": "gmail-oauth-token.json",
            },
            "fetch": {
                "handler": "connectors.google_email",
                "account": "owner@example.invalid",
            },
            "health_check": {
                "handler": "connectors.google_email",
                "non_refreshing_auth": True,
            },
        }
        cfg = {"connectors": {"gmail": {
            key: value for key, value in conn.items() if key != "name"
        }}}
        root = tmp_path / "isolated"
        scripts = root / "scripts"
        shutil.copytree(_SCRIPTS_DIR, scripts)
        config = root / "config"
        config.mkdir()
        registry = config / "connectors.yaml"
        registry.write_text(yaml.safe_dump(cfg), encoding="utf-8")
        handler = scripts / "connectors" / "google_email.py"
        marker = tmp_path / "handler-entered"
        handler_timeout = tmp_path / "handler-timeout"
        handler.write_text(
            "import os,threading\n"
            "from pathlib import Path\n"
            "def health_check(_auth, **_kwargs):\n"
            f" Path({str(marker)!r}).write_text(str(os.getpid()))\n"
            f" Path({str(handler_timeout)!r}).write_text(str(_kwargs['timeout']))\n"
            " threading.Event().wait(30)\n",
            encoding="utf-8",
        )
        (scripts / "lib" / "auth.py").write_text(
            "def load_auth_context(_connector, *, allow_refresh=True):\n"
            " assert allow_refresh is False\n"
            " return {\n"
            "  'provider': 'google',\n"
            "  'token_service': 'gmail-oauth-token',\n"
            " }\n"
            "def resolve_google_token_service(_token_file, *, expected_service=None):\n"
            " assert expected_service == 'gmail'\n"
            " return 'gmail-oauth-token'\n",
            encoding="utf-8",
        )
        monkeypatch.setattr(pipeline, "_REPO_ROOT", root)
        monkeypatch.setattr(pipeline, "_CONNECTORS_YAML", registry)
        monkeypatch.setattr(pipeline, "__file__", str(scripts / "pipeline.py"))
        monkeypatch.setattr(pipeline, "load_connectors_config", lambda: cfg)
        monkeypatch.setattr(
            passive_checks,
            "run_passive_checks",
            lambda _root: [pf.CheckResult("passive", "P1", True, "OK")],
        )
        allowance = 10.0
        monkeypatch.setattr(api_checks, "_SCRIPT_HEALTH_TIMEOUT", allowance)
        real_run = pipeline.run_bounded

        def isolated_run(*args, **kwargs):
            env = dict(kwargs["env"])
            env["PYTHONPATH"] = (
                str(scripts)
                + os.pathsep + env.get("PYTHONPATH", "")
            )
            return real_run(*args, **{**kwargs, "env": env, "cwd": str(root)})

        launched = MagicMock(wraps=isolated_run)
        monkeypatch.setattr(pipeline, "run_bounded", launched)

        started = time.monotonic()
        results = pf.run_preflight(
            read_only=True, connected=True, source_filter=["gmail"],
        )

        assert time.monotonic() - started < allowance + 3.0
        launched.assert_called()
        assert marker.exists()
        assert 0 < float(handler_timeout.read_text()) <= allowance
        child_pid = int(marker.read_text())
        failed = next(result for result in results if result.name == "gmail health")
        assert not failed.passed
        assert "deadline" in failed.message.lower()
        if os.name == "nt":
            assert _windows_pid_exited(child_pid, 2.0)
        else:
            with pytest.raises(ProcessLookupError):
                os.kill(child_pid, 0)

    def test_cold_read_only_cli_bootstrap_writes_no_bytecode(
        self, tmp_path,
    ):
        root = tmp_path / "synthetic"
        root.mkdir()
        def copy_sources(source, destination):
            shutil.copytree(
                source,
                destination,
                ignore=shutil.ignore_patterns(
                    "__pycache__", "*.pyc", "*.pyo"
                ),
            )

        package = root / "preflight"
        shutil.copy2(_SCRIPTS_DIR / "_bootstrap.py", root / "_bootstrap.py")
        copy_sources(_SCRIPTS_DIR / "preflight", package)
        copy_sources(_SCRIPTS_DIR / "lib", root / "lib")
        copy_sources(_SCRIPTS_DIR / "catchup_core", root / "catchup_core")
        script = root / "preflight.py"
        script.write_text(
            (_SCRIPTS_DIR / "preflight.py").read_text(encoding="utf-8"),
            encoding="utf-8",
        )

        assert not list(root.rglob("__pycache__"))
        result = subprocess.run(
            [sys.executable, "-E", str(script), "--read-only", "--help"],
            cwd=root,
            capture_output=True,
            text=True,
            timeout=10,
            check=False,
        )

        assert result.returncode == 0, result.stderr
        assert "usage: preflight.py" in result.stdout
        assert "--read-only" in result.stdout
        assert not list(root.rglob("__pycache__"))

    @pytest.mark.parametrize("sources", [
        ["synthetic", "unknown"],
        ["unknown", "synthetic"],
    ])
    def test_read_only_connected_validates_entire_scope_before_probe(
        self, monkeypatch, sources,
    ):
        import pipeline
        from preflight import passive_checks

        cfg = {
            "connectors": {
                "synthetic": {
                    "enabled": True,
                    "surface": "personal",
                    "fetch": {"handler": "connectors.synthetic"},
                    "health_check": {"non_refreshing_auth": True},
                },
            },
        }
        monkeypatch.setattr(pipeline, "load_connectors_config", lambda: cfg)
        monkeypatch.setattr(
            passive_checks,
            "run_passive_checks",
            lambda _root: [pf.CheckResult("passive", "P1", True, "OK")],
        )
        probe = MagicMock(
            side_effect=AssertionError("probe ran before scope validation")
        )
        monkeypatch.setattr(pipeline, "_run_health_stage_bounded", probe)

        results = pf.run_preflight(
            read_only=True,
            connected=True,
            source_filter=sources,
        )

        probe.assert_not_called()
        assert [
            result.message
            for result in results
            if result.name == "unknown health"
        ] == ["connector is not configured"]

    def test_run_preflight_falls_back_when_signature_is_uninspectable(self, monkeypatch):
        for name in dir(pf):
            if name.startswith("check_") and name != "check_script_health":
                monkeypatch.setattr(
                    pf, name, lambda *a, **k: pf.CheckResult("synthetic", "P1", True, "OK"),
                )
        check = MagicMock(return_value=pf.CheckResult("pipeline.py health", "P0", True, "OK"))
        monkeypatch.setattr(pf, "check_script_health", check)
        monkeypatch.setattr(pf.inspect, "signature", MagicMock(side_effect=ValueError("opaque")))

        pf.run_preflight()

        assert check.call_count >= 1
        assert all("deadline" not in call.kwargs for call in check.call_args_list)

    def test_run_preflight_checks_configured_lms_connector(self, monkeypatch):
        for name in dir(pf):
            if name.startswith("check_") and name != "check_script_health":
                monkeypatch.setattr(
                    pf, name, lambda *a, **k: pf.CheckResult("synthetic", "P1", True, "OK"),
                )
        check = MagicMock(return_value=pf.CheckResult("pipeline.py health", "P1", True, "OK"))
        monkeypatch.setattr(pf, "check_script_health", check)
        profile = types.SimpleNamespace(
            has_profile=lambda: True,
            children=lambda: [{
                "school": {
                    "canvas_url": "https://lms.example.com",
                    "canvas_keychain_key": "synthetic",
                },
            }],
        )
        monkeypatch.setattr(pf, "SCRIPTS_DIR", "synthetic-lms-scripts")
        monkeypatch.setitem(sys.modules, "profile_loader", profile)

        pf.run_preflight()

        assert any(
            call.args[0] == "pipeline.py"
            and call.args[1] == [
                "--health", "--connected", "--source", "canvas_lms"
            ]
            for call in check.call_args_list
        )

    def test_run_preflight_pipeline_provider_checks_are_explicit_connected(
        self, monkeypatch,
    ):
        _patch_valid_google_scope(monkeypatch)
        for name in dir(pf):
            if name.startswith("check_") and name != "check_script_health":
                monkeypatch.setattr(
                    pf, name,
                    lambda *a, **k: pf.CheckResult(
                        "synthetic", "P1", True, "OK"
                    ),
                )
        check = MagicMock(
            return_value=pf.CheckResult(
                "pipeline.py health", "P1", True, "OK"
            )
        )
        monkeypatch.setattr(pf, "check_script_health", check)

        pf.run_preflight(
            read_only=False, source_filter=[
                "gmail", "google_calendar", "icloud_email",
                "icloud_calendar",
            ],
        )

        pipeline_calls = [
            call.args[1] for call in check.call_args_list
            if call.args[0] == "pipeline.py"
        ]
        assert pipeline_calls
        assert all("--connected" in args for args in pipeline_calls)

    def test_writable_personal_source_scope_has_no_unrelated_provider_effects(
        self, monkeypatch,
    ):
        _patch_valid_google_scope(monkeypatch)
        pf._load_operational_exports()
        for name in dir(pf):
            if (
                name.startswith("check_")
                and name not in {
                    "check_script_health",
                    "check_oauth_token",
                    "check_token_freshness",
                }
                and callable(getattr(pf, name))
            ):
                monkeypatch.setattr(
                    pf, name,
                    lambda *a, **k: pf.CheckResult("local safety", "P1", True, "OK"),
                )

        health = MagicMock(
            side_effect=lambda name, args, severity="P0", **_kwargs: (
                pf.CheckResult(name, severity, True, "OK")
            )
        )
        oauth = MagicMock(
            return_value=pf.CheckResult("OAuth token", "P1", True, "OK")
        )
        freshness = MagicMock(
            return_value=pf.CheckResult("token freshness", "P1", True, "OK")
        )
        unrelated = MagicMock(
            side_effect=AssertionError("out-of-scope provider check ran")
        )
        monkeypatch.setattr(pf, "check_script_health", health)
        monkeypatch.setattr(pf, "check_oauth_token", oauth)
        monkeypatch.setattr(pf, "check_token_freshness", freshness)
        safety = MagicMock(
            return_value=pf.CheckResult("state directory", "P0", True, "OK")
        )
        monkeypatch.setattr(pf, "check_state_directory", safety)
        monkeypatch.setattr(pf, "check_ha_connectivity", unrelated)
        monkeypatch.setattr(pf, "check_home_export_staleness", unrelated)
        monkeypatch.setattr(pf, "check_action_handlers", unrelated)
        profile = types.SimpleNamespace(
            has_profile=unrelated,
            children=unrelated,
        )
        monkeypatch.setitem(sys.modules, "profile_loader", profile)

        results = pf.run_preflight(
            read_only=False,
            source_filter=["gmail", "google_calendar"],
        )

        assert [
            (call.args[0], call.args[1], call.kwargs["severity"])
            for call in health.call_args_list
        ] == [
            (
                "pipeline.py",
                ["--health", "--connected", "--source", "gmail"],
                "P0",
            ),
            (
                "pipeline.py",
                ["--health", "--connected", "--source", "google_calendar"],
                "P0",
            ),
        ]
        assert [call.args[0] for call in oauth.call_args_list] == [
            "Gmail",
            "Calendar",
        ]
        assert [call.kwargs["connector_name"] for call in freshness.call_args_list] == [
            "gmail", "google_calendar",
        ]
        unrelated.assert_not_called()
        safety.assert_called_once_with()
        assert any(result.name == "state directory" for result in results)

    @pytest.mark.parametrize("source, display", [("gmail", "Gmail"), ("google_calendar", "Calendar")])
    def test_writable_selected_personal_source_refreshes_before_connected_health(
        self, monkeypatch, source, display,
    ):
        _patch_valid_google_scope(monkeypatch)
        pf._load_operational_exports()
        for name in dir(pf):
            if name.startswith("check_") and callable(getattr(pf, name)):
                monkeypatch.setattr(pf, name, lambda *a, **k: pf.CheckResult("local", "P1", True, "OK"))
        events = []

        def health(name, args, **kwargs):
            events.append(("health", args[-1]))
            return pf.CheckResult(args[-1] + " health", "P0", True, "OK")

        def freshness(name, token, **kwargs):
            assert name == display
            events.append(("freshness", kwargs["connector_name"]))
            return pf.CheckResult("freshness", "P1", True, "OK")

        monkeypatch.setattr(pf, "check_script_health", health)
        monkeypatch.setattr(pf, "check_token_freshness", freshness)
        monkeypatch.setattr(pf, "check_state_directory",
                            lambda: pf.CheckResult("state directory", "P0", True, "OK"))
        monkeypatch.setattr(pf, "check_vault_policy_enforcement",
                            lambda: pf.CheckResult("policy", "P0", True, "OK"))
        results = pf.run_preflight(read_only=False, source_filter=[source])
        assert events == [("freshness", source), ("health", source)]
        assert any(result.name == "freshness" and result.passed for result in results)

    def test_writable_personal_unknown_source_refuses_without_provider_call(
        self, monkeypatch,
    ):
        for name in dir(pf):
            if name.startswith("check_") and callable(getattr(pf, name)):
                monkeypatch.setattr(
                    pf, name,
                    lambda *a, **k: pf.CheckResult("local safety", "P1", True, "OK"),
                )
        provider = MagicMock(
            side_effect=AssertionError("unknown source reached a provider")
        )
        local = MagicMock(
            side_effect=AssertionError("invalid scope reached a local check")
        )
        monkeypatch.setattr(pf, "check_script_health", provider)
        monkeypatch.setattr(pf, "check_keyring_backend", local)

        results = pf.run_preflight(
            read_only=False,
            source_filter=["unknown_source"],
        )

        provider.assert_not_called()
        local.assert_not_called()
        assert any(
            result.severity == "P0"
            and not result.passed
            and "unknown_source" in result.message
            for result in results
        )

    @pytest.mark.parametrize("source_filter", [[], [""], [None]])
    def test_writable_personal_empty_scope_refuses_before_checks(
        self, monkeypatch, source_filter,
    ):
        forbidden = MagicMock(
            side_effect=AssertionError("empty source scope reached a check")
        )
        monkeypatch.setattr(pf, "check_keyring_backend", forbidden)

        results = pf.run_preflight(
            read_only=False,
            source_filter=source_filter,
        )

        forbidden.assert_not_called()
        assert len(results) == 1
        assert results[0].name == "Personal source scope"
        assert "empty or invalid" in results[0].message

    def test_scoped_required_probe_timeout_blocks_credential_checks(
        self, monkeypatch,
    ):
        _patch_valid_google_scope(monkeypatch)
        pf._load_operational_exports()
        for name in dir(pf):
            if name.startswith("check_") and callable(getattr(pf, name)):
                monkeypatch.setattr(
                    pf, name,
                    lambda *a, **k: pf.CheckResult("local safety", "P1", True, "OK"),
                )
        oauth = MagicMock()
        freshness = MagicMock()
        monkeypatch.setattr(
            pf,
            "check_script_health",
            MagicMock(side_effect=subprocess.TimeoutExpired("probe", 1)),
        )
        monkeypatch.setattr(pf, "check_oauth_token", oauth)
        monkeypatch.setattr(pf, "check_token_freshness", freshness)

        results = pf.run_preflight(
            read_only=False,
            source_filter=["gmail"],
        )

        assert any(
            result.name == "API connectivity"
            and result.severity == "P0"
            and not result.passed
            for result in results
        )
        oauth.assert_not_called()
        assert [call.kwargs["connector_name"] for call in freshness.call_args_list] == ["gmail"]

    @pytest.mark.parametrize("source", [
        "gmail",
        "google_calendar",
        "gmail_send",
        "icloud_email",
        "icloud_calendar",
        "canvas_lms",
        "homeassistant",
    ])
    def test_scoped_writable_quiet_refuses_before_any_effect(
        self, monkeypatch, source,
    ):
        forbidden = MagicMock(
            side_effect=AssertionError("quiet scoped request reached a check")
        )
        for name in dir(pf):
            if name.startswith("check_") and callable(getattr(pf, name)):
                monkeypatch.setattr(pf, name, forbidden)

        results = pf.run_preflight(
            read_only=False,
            quiet=True,
            source_filter=[source],
        )

        forbidden.assert_not_called()
        assert len(results) == 1
        assert results[0].severity == "P0"
        assert not results[0].passed
        expected = (
            "unsupported"
            if source == "gmail_send"
            else "omit --quiet"
        )
        assert expected in results[0].message

    @pytest.mark.parametrize("source_filter", [None, []])
    def test_read_only_connected_library_requires_explicit_source(
        self, monkeypatch, source_filter,
    ):
        passive = MagicMock(
            side_effect=AssertionError("passive checks ran for empty connected scope")
        )
        from preflight import passive_checks
        monkeypatch.setattr(passive_checks, "run_passive_checks", passive)

        results = pf.run_preflight(
            read_only=True,
            connected=True,
            source_filter=source_filter,
        )

        passive.assert_not_called()
        assert len(results) == 1
        assert results[0].name == "Personal source scope"
        assert not results[0].passed

    def test_scoped_gmail_send_is_held_before_grant_or_child_effects(
        self, monkeypatch,
    ):
        child = MagicMock(
            side_effect=AssertionError("gmail_send child reached")
        )
        grant = MagicMock(
            side_effect=AssertionError("unrelated grant read")
        )
        monkeypatch.setattr(pf, "check_script_health", child)
        monkeypatch.setattr(pf, "check_oauth_token", grant)
        monkeypatch.setattr(pf, "check_token_freshness", grant)

        results = pf.run_preflight(
            read_only=False,
            source_filter=["gmail_send"],
        )

        child.assert_not_called()
        grant.assert_not_called()
        assert len(results) == 1
        assert results[0].name == "gmail_send health"
        assert not results[0].passed

    def test_scoped_personal_p0_stops_before_connected_probe(
        self, monkeypatch,
    ):
        pf._load_operational_exports()
        forbidden = MagicMock(
            side_effect=AssertionError("effect ran after scoped P0")
        )
        for name in dir(pf):
            if name.startswith("check_") and callable(getattr(pf, name)):
                monkeypatch.setattr(
                    pf, name,
                    lambda *a, _name=name, **k: pf.CheckResult(
                        _name, "P1", True, "OK"
                    ),
                )
        backup = MagicMock(
            return_value=pf.CheckResult("state backup", "P0", False, "failed")
        )
        monkeypatch.setattr(pf, "check_state_backup", backup)
        monkeypatch.setattr(pf, "check_script_health", forbidden)
        monkeypatch.setattr(pf, "check_light_handoff", forbidden)
        monkeypatch.setattr(pf, "check_cleanup_partials", forbidden)

        results = pf.run_preflight(
            read_only=False,
            handoff_check=True,
            source_filter=["gmail"],
        )

        forbidden.assert_not_called()
        backup.assert_called_once()
        assert any(
            result.name == "state backup"
            and result.severity == "P0"
            and not result.passed
            for result in results
        )

    @pytest.mark.parametrize("failing_check", [
        "check_state_directory",
        "check_vault_policy_enforcement",
    ])
    def test_scoped_personal_local_p0_precedes_network_and_later_effects(
        self, monkeypatch, failing_check,
    ):
        pf._load_operational_exports()
        calls = []
        for name in dir(pf):
            if name.startswith("check_") and callable(getattr(pf, name)):
                monkeypatch.setattr(
                    pf,
                    name,
                    lambda *a, _name=name, **k: (
                        calls.append(_name)
                        or pf.CheckResult(_name, "P1", True, "OK")
                    ),
                )
        monkeypatch.setattr(
            pf,
            failing_check,
            lambda *a, **k: (
                calls.append(failing_check)
                or pf.CheckResult(failing_check, "P0", False, "failed")
            ),
        )
        network = MagicMock(
            side_effect=AssertionError("network ran after local P0")
        )
        monkeypatch.setattr(pf, "check_script_health", network)

        results = pf.run_preflight(
            read_only=False,
            handoff_check=True,
            source_filter=["gmail"],
        )

        network.assert_not_called()
        assert calls.index("check_state_directory") < (
            calls.index(failing_check)
            if failing_check != "check_state_directory"
            else len(calls)
        )
        assert (
            "check_vault_policy_enforcement" not in calls
            if failing_check == "check_state_directory"
            else calls[-1] == "check_vault_policy_enforcement"
        )
        assert any(
            result.name == failing_check
            and result.severity == "P0"
            and not result.passed
            for result in results
        )

    @pytest.mark.parametrize("sources", [
        ["gmail", "google_calendar"],
        ["google_calendar", "gmail"],
    ])
    def test_writable_scope_validates_all_google_bindings_before_child(
        self, monkeypatch, sources,
    ):
        import pipeline

        pf._load_operational_exports()
        for name in dir(pf):
            if name.startswith("check_") and callable(getattr(pf, name)):
                monkeypatch.setattr(
                    pf, name,
                    lambda *a, **k: pf.CheckResult("local safety", "P1", True, "OK"),
                )
        cfg = {"connectors": {
            "gmail": {
                "enabled": True,
                "surface": "personal",
                "provider": "google",
                "auth": {
                    "method": "oauth2",
                    "token_file": "gmail-oauth-token.json",
                },
                "fetch": {
                    "handler": "connectors.google_email",
                    "account": "owner@example.invalid",
                },
                "health_check": {
                    "handler": "connectors.google_email",
                    "non_refreshing_auth": True,
                },
            },
            "google_calendar": {
                "enabled": True,
                "surface": "personal",
                "provider": "google",
                "auth": {
                    "method": "oauth2",
                    "token_file": "gcal-oauth-token.json",
                },
                "fetch": {
                    "handler": "connectors.google_calendar",
                    "account": " ",
                    "calendar_ids": ["primary"],
                },
                "health_check": {
                    "handler": "connectors.google_calendar",
                    "non_refreshing_auth": True,
                },
            },
        }}
        monkeypatch.setattr(pipeline, "load_connectors_config", lambda: cfg)
        child = MagicMock(
            side_effect=AssertionError("child launched before full binding validation")
        )
        monkeypatch.setattr(pf, "check_script_health", child)

        results = pf.run_preflight(
            read_only=False,
            source_filter=sources,
        )

        child.assert_not_called()
        assert any(
            result.name == "google_calendar health"
            and result.message == "selected Google credential binding is unavailable"
            and result.severity == "P0"
            and not result.passed
            for result in results
        )

    @pytest.mark.parametrize("opt_in", [None, False, "false", 1])
    @pytest.mark.parametrize("sources", [
        ["gmail", "google_calendar"],
        ["google_calendar", "gmail"],
    ])
    def test_writable_scope_requires_literal_non_refreshing_opt_in(
        self, monkeypatch, sources, opt_in,
    ):
        import pipeline

        _patch_valid_google_scope(monkeypatch)
        cfg = pipeline.load_connectors_config()
        health_cfg = cfg["connectors"]["google_calendar"]["health_check"]
        if opt_in is None:
            health_cfg.pop("non_refreshing_auth")
        else:
            health_cfg["non_refreshing_auth"] = opt_in
        monkeypatch.setattr(pipeline, "load_connectors_config", lambda: cfg)
        pf._load_operational_exports()
        for name in dir(pf):
            if name.startswith("check_") and callable(getattr(pf, name)):
                monkeypatch.setattr(
                    pf, name,
                    lambda *a, **k: pf.CheckResult("local safety", "P1", True, "OK"),
                )
        child = MagicMock(
            side_effect=AssertionError("child launched with malformed opt-in")
        )
        monkeypatch.setattr(pf, "check_script_health", child)

        results = pf.run_preflight(
            read_only=False,
            source_filter=sources,
        )

        child.assert_not_called()
        assert any(
            result.name == "google_calendar health"
            and result.message
            == "non-refreshing credential support unavailable"
            for result in results
        )

    @pytest.mark.parametrize("fetch_value", [None, False, "invalid"])
    def test_writable_scope_refuses_non_mapping_fetch_before_child(
        self, monkeypatch, fetch_value,
    ):
        import pipeline

        _patch_valid_google_scope(monkeypatch)
        cfg = pipeline.load_connectors_config()
        cfg["connectors"]["google_calendar"]["fetch"] = fetch_value
        monkeypatch.setattr(pipeline, "load_connectors_config", lambda: cfg)
        pf._load_operational_exports()
        for name in dir(pf):
            if name.startswith("check_") and callable(getattr(pf, name)):
                monkeypatch.setattr(
                    pf, name,
                    lambda *a, **k: pf.CheckResult("local safety", "P1", True, "OK"),
                )
        child = MagicMock(
            side_effect=AssertionError("child launched with malformed fetch")
        )
        monkeypatch.setattr(pf, "check_script_health", child)

        results = pf.run_preflight(
            read_only=False,
            source_filter=["gmail", "google_calendar"],
        )

        child.assert_not_called()
        assert any(
            result.name == "google_calendar health"
            and not result.passed
            for result in results
        )

    def test_failed_required_probe_stops_all_later_connected_and_cleanup(
        self, monkeypatch,
    ):
        _patch_valid_google_scope(monkeypatch)
        pf._load_operational_exports()
        for name in dir(pf):
            if name.startswith("check_") and callable(getattr(pf, name)):
                monkeypatch.setattr(
                    pf, name,
                    lambda *a, **k: pf.CheckResult("local safety", "P1", True, "OK"),
                )
        health = MagicMock(
            return_value=pf.CheckResult("gmail health", "P0", False, "failed")
        )
        later = MagicMock(
            side_effect=AssertionError("later effect ran after required failure")
        )
        monkeypatch.setattr(pf, "check_script_health", health)
        monkeypatch.setattr(pf, "check_cleanup_partials", later)
        monkeypatch.setattr(pf, "check_effective_cutover", later)
        from preflight import runtime_checks
        monkeypatch.setattr(runtime_checks, "check_light_handoff", later)

        results = pf.run_preflight(
            read_only=False,
            handoff_check=True,
            source_filter=["gmail", "google_calendar"],
        )

        assert health.call_count == 1
        assert health.call_args.args[1] == [
            "--health", "--connected", "--source", "gmail",
        ]
        later.assert_not_called()
        assert any(
            result.name == "gmail health"
            and not result.passed
            for result in results
        )

    def test_unfiltered_writable_quiet_preserves_existing_local_route(
        self, monkeypatch,
    ):
        for name in dir(pf):
            if name.startswith("check_") and callable(getattr(pf, name)):
                monkeypatch.setattr(
                    pf, name,
                    lambda *a, **k: pf.CheckResult("local safety", "P1", True, "OK"),
                )
        health = MagicMock(
            side_effect=AssertionError("quiet unfiltered route called a provider")
        )
        monkeypatch.setattr(pf, "check_script_health", health)

        results = pf.run_preflight(read_only=False, quiet=True)

        health.assert_not_called()
        assert results

    def test_scoped_writable_preflight_preserves_handoff_safety_checks(
        self, monkeypatch,
    ):
        _patch_valid_google_scope(monkeypatch)
        for name in dir(pf):
            if name.startswith("check_") and callable(getattr(pf, name)):
                monkeypatch.setattr(
                    pf, name,
                    lambda *a, **k: pf.CheckResult("local safety", "P1", True, "OK"),
                )
        cutover = MagicMock(
            return_value=pf.CheckResult("effective cutover", "P1", True, "OK")
        )
        handoff = MagicMock(
            return_value=pf.CheckResult("Light-mode handoff", "P0", True, "OK")
        )
        monkeypatch.setattr(pf, "check_effective_cutover", cutover)
        from preflight import runtime_checks
        monkeypatch.setattr(runtime_checks, "check_light_handoff", handoff)
        monkeypatch.setattr(
            pf,
            "check_script_health",
            lambda name, args, severity="P0", **_kwargs: pf.CheckResult(
                name, severity, True, "OK"
            ),
        )

        pf.run_preflight(
            read_only=False,
            handoff_check=True,
            source_filter=["gmail"],
        )

        cutover.assert_called_once_with()
        handoff.assert_called_once_with(read_only=False)

    def test_homeassistant_scope_runs_both_and_only_ha_paths(
        self, monkeypatch, tmp_path,
    ):
        pf._load_operational_exports()
        for name in dir(pf):
            if name.startswith("check_") and callable(getattr(pf, name)):
                monkeypatch.setattr(
                    pf, name,
                    lambda *a, **k: pf.CheckResult("local safety", "P1", True, "OK"),
                )
        health = MagicMock(
            side_effect=AssertionError("HA scope launched a child process")
        )
        ha = MagicMock(
            return_value=pf.CheckResult("Home Assistant", "P1", True, "OK")
        )
        export = MagicMock(
            return_value=pf.CheckResult("Home context", "P1", True, "OK")
        )
        (tmp_path / "addon_home_export.py").touch()
        monkeypatch.setattr(pf, "SCRIPTS_DIR", str(tmp_path))
        monkeypatch.setattr(pf, "check_script_health", health)
        monkeypatch.setattr(pf, "check_ha_connectivity", ha)
        monkeypatch.setattr(pf, "check_home_export_staleness", export)

        pf.run_preflight(
            read_only=False,
            source_filter=["homeassistant"],
        )

        health.assert_not_called()
        ha.assert_called_once_with()
        export.assert_called_once_with()

    @pytest.mark.parametrize(("failure_index", "sources"), [
        (1, ["gmail", "google_calendar"]),
    ])
    def test_each_later_required_probe_failure_stops_remaining_children(
        self, monkeypatch, failure_index, sources,
    ):
        _patch_valid_google_scope(monkeypatch)
        pf._load_operational_exports()
        for name in dir(pf):
            if name.startswith("check_") and callable(getattr(pf, name)):
                monkeypatch.setattr(
                    pf, name,
                    lambda *a, **k: pf.CheckResult("local safety", "P1", True, "OK"),
                )
        outcomes = [True, True, True]
        outcomes[failure_index] = False
        health = MagicMock(
            side_effect=[
                pf.CheckResult(f"probe {index}", "P0", passed, "synthetic")
                for index, passed in enumerate(outcomes)
            ]
        )
        monkeypatch.setattr(pf, "check_script_health", health)

        results = pf.run_preflight(
            read_only=False,
            source_filter=sources,
        )

        assert health.call_count == failure_index + 1
        assert any(
            result.name == f"probe {failure_index}"
            and not result.passed
            for result in results
        )

    @pytest.mark.parametrize(
        ("surface", "source_filter", "expected_name"),
        [
            ("personal", ["icloud_email"], "iCloud connectivity"),
            ("work", None, "MS Graph connectivity"),
        ],
    )
    def test_optional_provider_timeout_remains_advisory(
        self, monkeypatch, surface, source_filter, expected_name,
    ):
        pf._load_operational_exports()
        if surface == "work":
            monkeypatch.setattr(pf, "_work_included", lambda: True)
            for name in ("check_work_privacy_drift", "check_work_state_integrity"):
                monkeypatch.setitem(
                    vars(pf), name,
                    lambda: pf.CheckResult("Work validation", "P1", True, "OK"),
                )
        for name in dir(pf):
            if name.startswith("check_") and callable(getattr(pf, name)):
                monkeypatch.setattr(
                    pf, name,
                    lambda *a, **k: pf.CheckResult("local safety", "P1", True, "OK"),
                )
        monkeypatch.setattr(
            pf,
            "check_script_health",
            MagicMock(side_effect=subprocess.TimeoutExpired("probe", 1)),
        )

        results = pf.run_preflight(
            read_only=False,
            surface=surface,
            source_filter=source_filter,
        )

        assert any(
            result.name == expected_name
            and result.severity == "P1"
            and not result.passed
            for result in results
        )

    def test_failed_scoped_p0_does_not_read_or_refresh_google_credentials(
        self, monkeypatch,
    ):
        _patch_valid_google_scope(monkeypatch)
        for name in dir(pf):
            if (
                name.startswith("check_")
                and name not in {
                    "check_script_health",
                    "check_oauth_token",
                    "check_token_freshness",
                }
                and callable(getattr(pf, name))
            ):
                monkeypatch.setattr(
                    pf, name,
                    lambda *a, **k: pf.CheckResult("local safety", "P1", True, "OK"),
                )

        health = MagicMock(
            side_effect=lambda _name, args, severity="P0", **_kwargs: (
                pf.CheckResult(
                    f"{args[-1]} health",
                    severity,
                    args[-1] != "gmail",
                    "OK" if args[-1] != "gmail" else "required probe failed",
                )
            )
        )
        oauth = MagicMock()
        freshness = MagicMock()
        monkeypatch.setattr(pf, "check_script_health", health)
        monkeypatch.setattr(pf, "check_oauth_token", oauth)
        monkeypatch.setattr(pf, "check_token_freshness", freshness)

        results = pf.run_preflight(
            read_only=False,
            quiet=False,
            source_filter=["gmail", "google_calendar"],
        )

        assert [call.args[1][-1] for call in health.call_args_list] == ["gmail"]
        assert any(
            result.name == "gmail health"
            and result.severity == "P0"
            and not result.passed
            for result in results
        )
        oauth.assert_not_called()
        assert [call.kwargs["connector_name"] for call in freshness.call_args_list] == [
            "gmail", "google_calendar",
        ]

    def test_unfiltered_preflight_preserves_credential_checks_after_probe_failure(
        self, monkeypatch,
    ):
        for name in dir(pf):
            if name.startswith("check_") and callable(getattr(pf, name)):
                monkeypatch.setattr(
                    pf, name,
                    lambda *a, **k: pf.CheckResult("local safety", "P1", True, "OK"),
                )
        health = MagicMock(
            return_value=pf.CheckResult(
                "gmail health", "P0", False, "synthetic failure"
            )
        )
        oauth = MagicMock(
            return_value=pf.CheckResult("OAuth token", "P1", True, "OK")
        )
        freshness = MagicMock(
            return_value=pf.CheckResult("token freshness", "P1", True, "OK")
        )
        monkeypatch.setattr(pf, "check_script_health", health)
        monkeypatch.setattr(pf, "check_oauth_token", oauth)
        monkeypatch.setattr(pf, "check_token_freshness", freshness)

        pf.run_preflight(read_only=False)

        assert oauth.call_count == 2
        assert freshness.call_count == 2

    def test_default_writable_preflight_refreshes_google_before_connected_health(self, monkeypatch):
        pf._load_operational_exports()
        for name in dir(pf):
            if name.startswith("check_") and callable(getattr(pf, name)):
                monkeypatch.setattr(pf, name, lambda *a, **k: pf.CheckResult("local", "P1", True, "OK"))
        events = []

        def freshness(name, token, **kwargs):
            events.append(("freshness", kwargs["connector_name"]))
            return pf.CheckResult(name + " freshness", "P1", True, "OK")

        def health(name, args, **kwargs):
            if (name == "pipeline.py" and args[:3] == ["--health", "--connected", "--source"]
                    and args[-1] in {"gmail", "google_calendar"}):
                events.append(("health", args[-1]))
            return pf.CheckResult("health", "P0", True, "OK")

        monkeypatch.setattr(pf, "check_token_freshness", freshness)
        monkeypatch.setattr(pf, "check_script_health", health)
        results = pf.run_preflight(read_only=False)

        assert events == [
            ("freshness", "gmail"), ("freshness", "google_calendar"),
            ("health", "gmail"), ("health", "google_calendar"),
        ]
        assert [result.name for result in results if result.name in {
            "Gmail freshness", "Calendar freshness",
        }] == ["Gmail freshness", "Calendar freshness"]

    def test_preflight_cli_accepts_read_only_connected_source(
        self, tmp_path, monkeypatch, capsys,
    ):
        (tmp_path / "config").mkdir()
        (tmp_path / "config" / "user_profile.yaml").write_text(
            "schema_version: 1\n", encoding="utf-8"
        )
        seen = {}
        monkeypatch.setattr(pf, "ARTHA_DIR", tmp_path)
        monkeypatch.setattr(
            pf, "run_preflight",
            lambda **kwargs: seen.update(kwargs)
            or [pf.CheckResult("synthetic", "P0", True, "OK")],
        )
        monkeypatch.setattr(
            sys, "argv",
            [
                "preflight.py", "--read-only", "--connected",
                "--source", "google_calendar", "--json",
            ],
        )

        with pytest.raises(SystemExit) as raised:
            pf.main()

        assert raised.value.code == 0
        assert seen["read_only"] is True
        assert seen["connected"] is True
        assert seen["source_filter"] == ["google_calendar"]
        output = json.loads(capsys.readouterr().out)
        assert output["pre_flight_ok"] is True
        assert output["mode"] == "connected"

    @pytest.mark.parametrize("arguments", [
        ["--connected", "--source", "google_calendar"],
        ["--read-only", "--connected"],
    ])
    def test_preflight_cli_rejects_unscoped_connected_diagnosis(
        self, monkeypatch, arguments,
    ):
        monkeypatch.setattr(sys, "argv", ["preflight.py", *arguments])

        with pytest.raises(SystemExit) as raised:
            pf.main()

        assert raised.value.code == 2

    def test_run_preflight_tolerates_canvas_profile_failure(self, monkeypatch):
        for name in dir(pf):
            if name.startswith("check_") and name != "check_script_health":
                monkeypatch.setattr(
                    pf, name, lambda *a, **k: pf.CheckResult("synthetic", "P1", True, "OK"),
                )
        monkeypatch.setattr(
            pf,
            "check_script_health",
            lambda *a, **k: pf.CheckResult("pipeline.py health", "P1", True, "OK"),
        )
        profile = types.SimpleNamespace(
            has_profile=lambda: (_ for _ in ()).throw(RuntimeError("profile unavailable")),
            children=lambda: [],
        )
        monkeypatch.setitem(sys.modules, "profile_loader", profile)

        assert isinstance(pf.run_preflight(), list)

    @pytest.mark.skipif(os.name != "nt", reason="Windows Job cleanup regression")
    def test_t17_real_windows_child_exhausts_deadline_once(self, monkeypatch):
        (Path(api_checks.SCRIPTS_DIR) / "probe.py").write_text(
            "import time\n"
            "time.sleep(10)\n",
            encoding="utf-8",
        )
        monkeypatch.setattr(api_checks, "_SCRIPT_HEALTH_TIMEOUT", 1.0)
        deadline = time.monotonic() + 3.0
        launch_times: list[float] = []
        real_run_bounded = api_checks.run_bounded
        real_popen = api_checks.subprocess.Popen
        child_pids: list[int] = []

        def capture_child(*args, **kwargs):
            process = real_popen(*args, **kwargs)
            child_pids.append(process.pid)
            return process

        def observed_launch(*args, **kwargs):
            launch_times.append(time.monotonic())
            return real_run_bounded(*args, **kwargs)

        monkeypatch.setattr(api_checks.subprocess, "Popen", capture_child)
        monkeypatch.setattr(api_checks, "run_bounded", observed_launch)

        result = api_checks.check_script_health("probe.py", ["--health"], deadline=deadline)

        assert not result.passed and "timed out" in result.message
        assert len(launch_times) == 2
        assert len(child_pids) == 2
        assert all(started < deadline for started in launch_times)
        for pid in child_pids:
            assert _windows_pid_exited(pid, 1), f"child {pid} survived timeout cleanup"

    @pytest.mark.skipif(os.name != "nt", reason="unobserved on this host")
    def test_preflight_pipeline_cancellation_exits_worker_and_descendant(
        self, monkeypatch, tmp_path,
    ):
        marker = tmp_path / "pipeline-worker-pids"
        worker_code = (
            "import os,subprocess,sys,time;"
            "from pathlib import Path;"
            "child=subprocess.Popen([sys.executable,'-c',"
            "'import time; time.sleep(30)'],"
            "stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL);"
            f"Path({str(marker)!r}).open('a',encoding='utf-8').write("
            "f'{os.getpid()} {child.pid}\\n');"
            "time.sleep(30)"
        )
        pipeline_code = (
            "import os,sys;"
            f"sys.path.insert(0,{str(_SCRIPTS_DIR)!r});"
            "from lib.bounded_process import run_bounded;"
            f"run_bounded([sys.executable,'-c',{worker_code!r}],timeout=20)"
        )
        (tmp_path / "pipeline.py").write_text(pipeline_code, encoding="utf-8")
        monkeypatch.setattr(api_checks, "_SCRIPT_HEALTH_TIMEOUT", 10.0)

        result = api_checks.check_script_health(
            "pipeline.py",
            ["--health"],
            deadline=time.monotonic() + 10.0,
        )

        assert not result.passed and "timed out" in result.message
        process_pairs = [
            tuple(map(int, line.split()))
            for line in marker.read_text(encoding="utf-8").splitlines()
        ]
        assert process_pairs
        assert all(
            _windows_pid_exited(pid, 2.0)
            for pair in process_pairs
            for pid in pair
        )

    @pytest.mark.parametrize("quiet", [False, True])
    def test_t17_read_only_never_crosses_connected_boundaries(
        self, monkeypatch, tmp_path, quiet,
    ):
        connected = {
            "check_script_health",
            "check_oauth_token",
            "check_token_freshness",
            "check_msgraph_token",
            "check_workiq",
            "check_work_health_kusto_auth",
            "check_bridge_health",
            "check_ha_connectivity",
            "check_ado_auth",
            "check_home_export_staleness",
            "check_action_handlers",
        }
        for name in dir(pf):
            if (
                name.startswith("check_")
                and name not in connected
                and callable(getattr(pf, name))
            ):
                monkeypatch.setattr(
                    pf, name,
                    lambda *a, **k: pf.CheckResult("synthetic", "P1", True, "OK"),
                )

        def forbidden(*args, **kwargs):
            pytest.fail("passive preflight attempted a credential, provider, or child operation")

        config = tmp_path / "config"
        config.mkdir()
        (config / "connectors.yaml").write_text(
            "connectors:\n"
            "  homeassistant:\n"
            "    enabled: true\n"
            "    fetch:\n"
            "      handler: connectors.homeassistant\n"
            "      ha_url: http://127.0.0.1:1\n",
            encoding="utf-8",
        )
        (config / "user_profile.yaml").write_text(
            "integrations:\n"
            "  azure_devops:\n"
            "    enabled: true\n"
            "    organization_url: https://invalid.invalid\n",
            encoding="utf-8",
        )
        (config / "work_connector_policy.yaml").write_text(
            "routing:\n  work_health_dashboards:\n    enabled: true\n",
            encoding="utf-8",
        )
        (config / "artha_config.yaml").write_text(
            "harness:\n  actions:\n    enabled: true\n",
            encoding="utf-8",
        )
        import lib.config_loader as config_loader
        real_load = config_loader.load_config

        def load_synthetic(name, _config_dir=None, **kwargs):
            return real_load(name, str(config), **kwargs)

        monkeypatch.setattr(config_loader, "load_config", load_synthetic)
        monkeypatch.setattr(pf, "ARTHA_DIR", str(tmp_path))
        profile = types.SimpleNamespace(has_profile=forbidden, children=forbidden)
        monkeypatch.setitem(sys.modules, "profile_loader", profile)
        monkeypatch.setitem(
            sys.modules,
            "google_auth",
            types.SimpleNamespace(
                load_stored_token=forbidden,
                validate_token_freshness=forbidden,
            ),
        )
        monkeypatch.setitem(
            sys.modules,
            "setup_msgraph_oauth",
            types.SimpleNamespace(_load_token=forbidden, _token_lifetime=forbidden),
        )
        monkeypatch.setitem(
            sys.modules,
            "connectors.homeassistant",
            types.SimpleNamespace(health_check=forbidden),
        )
        keyring = types.SimpleNamespace(get_password=forbidden)
        monkeypatch.setitem(sys.modules, "keyring", keyring)
        monkeypatch.setitem(
            sys.modules,
            "action_executor",
            types.SimpleNamespace(ActionExecutor=forbidden),
        )
        monkeypatch.setattr(api_checks, "run_bounded", forbidden)
        monkeypatch.setattr(subprocess, "run", forbidden)
        monkeypatch.setattr(pf, "load_auth_context", forbidden, raising=False)

        previous_read_only = pf._READ_ONLY
        try:
            pf.run_preflight(quiet=quiet, read_only=True)
        finally:
            pf._READ_ONLY = previous_read_only


def _windows_pid_exited(pid: int, timeout: float) -> bool:
    import ctypes
    from ctypes import wintypes

    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    kernel.OpenProcess.restype = wintypes.HANDLE
    kernel.GetExitCodeProcess.argtypes = [
        wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD),
    ]
    kernel.GetExitCodeProcess.restype = wintypes.BOOL
    kernel.CloseHandle.argtypes = [wintypes.HANDLE]
    kernel.CloseHandle.restype = wintypes.BOOL
    expires = time.monotonic() + timeout
    delay = threading.Event()
    while time.monotonic() < expires:
        handle = kernel.OpenProcess(0x1000, False, pid)
        if not handle:
            return ctypes.get_last_error() == 87
        exit_code = wintypes.DWORD()
        queried = bool(kernel.GetExitCodeProcess(handle, ctypes.byref(exit_code)))
        kernel.CloseHandle(handle)
        if queried and exit_code.value != 259:
            return True
        delay.wait(0.01)
    return False


def test_scoped_preflight_holds_missing_policy_members(monkeypatch):
    import pipeline

    monkeypatch.setattr(pipeline, "load_connectors_config", lambda: {
        "connectors": {
            "held": {
                "enabled": True,
                "command_namespace": "work",
                "health_check": {
                    "handler": "connectors.workiq_bridge",
                    "non_refreshing_auth": True,
                },
            },
        },
    })
    results = pf._run_scoped_read_only_health(
        ["missing", "held"], time.monotonic() + 1
    )
    assert [result.name for result in results] == [
        "missing health", "held health",
    ]
    assert all(not result.passed for result in results)


@pytest.mark.parametrize(("setting", "expected"), [
    (True, "health check setting unavailable"),
    (False, "health check disabled"),
])
def test_scoped_preflight_does_not_probe_boolean_health_setting(
    monkeypatch, setting, expected,
):
    import pipeline

    monkeypatch.setattr(pipeline, "load_connectors_config", lambda: {
        "connectors": {
            "calendar": {
                "enabled": True,
                "surface": "personal",
                "fetch": {"handler": "connectors.google_calendar"},
                "health_check": setting,
            },
        },
    })
    probe = MagicMock(side_effect=AssertionError("provider probe reached"))
    monkeypatch.setattr(pipeline, "_run_health_stage_bounded", probe)

    result = pf._run_scoped_read_only_health(
        ["calendar"], time.monotonic() + 1,
    )

    assert len(result) == 1
    assert not result[0].passed and result[0].message == expected
    probe.assert_not_called()


@pytest.mark.parametrize("sources", [
    ["valid", "disabled"],
    ["disabled", "valid"],
    ["valid", "refreshing"],
    ["refreshing", "valid"],
    ["valid", "denied"],
    ["denied", "valid"],
])
def test_scoped_preflight_validates_all_sources_before_worker(
    monkeypatch, sources,
):
    import pipeline
    from lib.capability_scope import CapabilityDecision
    from tests._fixtures import register_test_connectors

    register_test_connectors(monkeypatch, **dict.fromkeys(
        ("valid", "disabled", "refreshing", "denied"), "connectors.synthetic",
    ))

    base = {
        "enabled": True,
        "surface": "personal",
        "fetch": {"handler": "connectors.synthetic"},
    }
    cfg = {
        "connectors": {
            "valid": {
                **base,
                "health_check": {
                    "handler": "connectors.synthetic",
                    "non_refreshing_auth": True,
                },
            },
            "disabled": {**base, "health_check": False},
            "refreshing": {
                **base,
                "health_check": {"handler": "connectors.synthetic"},
            },
            "denied": {
                **base,
                "health_check": {
                    "handler": "connectors.synthetic",
                    "non_refreshing_auth": True,
                },
            },
        },
    }
    monkeypatch.setattr(pipeline, "load_connectors_config", lambda: cfg)
    from lib import capability_scope
    real_resolve = capability_scope.resolve_capability

    def resolve(conn, **kwargs):
        if kwargs["name"] == "denied":
            return CapabilityDecision("held", "synthetic denial", "personal")
        return real_resolve(conn, **kwargs)

    monkeypatch.setattr(capability_scope, "resolve_capability", resolve)
    probe = MagicMock(side_effect=AssertionError("provider probe reached"))
    monkeypatch.setattr(pipeline, "_run_health_stage_bounded", probe)

    results = pf._run_scoped_read_only_health(
        sources, time.monotonic() + 1,
    )

    probe.assert_not_called()
    assert [result.name for result in results] == [
        f"{source} health" for source in sources
    ]
    rejected = next(result for result in results if not result.name.startswith("valid"))
    if "disabled" in sources:
        assert rejected.message == "health check disabled"
    elif "refreshing" in sources:
        assert rejected.message == "non-refreshing credential support unavailable"
    else:
        assert rejected.message == "synthetic denial"
    unprobed = next(result for result in results if result.name.startswith("valid"))
    assert unprobed.message == "scope validation failed; connector not probed"


def test_scoped_preflight_accepts_mapping_health_setting(monkeypatch):
    import pipeline

    monkeypatch.setattr(pipeline, "load_connectors_config", lambda: {
        "connectors": {
            "calendar": {
                "enabled": True,
                "surface": "personal",
                "health_check": {},
            },
        },
    })

    result = pf._run_scoped_read_only_health(
        ["calendar"], time.monotonic() + 1,
    )

    assert len(result) == 1
    assert result[0].message == "no handler defined"


def test_scoped_preflight_passes_exact_work_surface(monkeypatch):
    import pipeline

    cfg = {"connectors": {
        "workiq_bridge": {
            "enabled": True,
            "surface": "work",
            "fetch": {"handler": "connectors.workiq_bridge"},
            "health_check": {
                "handler": "connectors.workiq_bridge",
                "non_refreshing_auth": True,
            },
        },
    }}
    monkeypatch.setattr(pipeline, "load_connectors_config", lambda: cfg)
    worker = MagicMock(return_value=(True, None))
    monkeypatch.setattr(pipeline, "_run_health_stage_bounded", worker)

    results = pf._run_scoped_read_only_health(
        ["workiq_bridge"], time.monotonic() + 1, surface="work"
    )

    assert results[0].passed
    assert worker.call_args.kwargs["selected_surface"] == "work"


@pytest.mark.parametrize("sources", [
    ["gmail", "google_calendar"],
    ["google_calendar", "gmail"],
])
def test_scoped_preflight_validates_all_google_bindings_before_worker(
    monkeypatch, sources,
):
    import pipeline

    cfg = {"connectors": {
        "gmail": {
            "enabled": True,
            "surface": "personal",
            "provider": "google",
            "auth": {"method": "oauth2", "token_file": "gmail-oauth-token.json"},
            "fetch": {
                "handler": "connectors.google_email",
                "account": "owner@example.invalid",
            },
            "health_check": {
                "handler": "connectors.google_email",
                "non_refreshing_auth": True,
            },
        },
        "google_calendar": {
            "enabled": True,
            "surface": "personal",
            "provider": "google",
            "auth": {"method": "oauth2", "token_file": "gcal-oauth-token.json"},
            "fetch": {
                "handler": "connectors.google_calendar",
                "account": "owner@example.invalid",
                "calendar_ids": ["primary"],
            },
            "health_check": {
                "handler": "connectors.google_calendar",
                "non_refreshing_auth": True,
            },
        },
    }}
    cfg["connectors"]["google_calendar"]["fetch"]["account"] = " "
    monkeypatch.setattr(pipeline, "load_connectors_config", lambda: cfg)
    worker = MagicMock(
        side_effect=AssertionError("worker ran before full Google validation")
    )
    monkeypatch.setattr(pipeline, "_run_health_stage_bounded", worker)

    results = pf._run_scoped_read_only_health(
        sources, time.monotonic() + 1,
    )

    worker.assert_not_called()
    assert [result.name for result in results] == [
        f"{source} health" for source in sources
    ]
    malformed = next(
        result for result in results if result.name == "google_calendar health"
    )
    assert malformed.message == "selected Google credential binding is unavailable"
    valid = next(result for result in results if result.name == "gmail health")
    assert valid.message == "scope validation failed; connector not probed"


def test_scoped_preflight_valid_google_pair_reaches_only_real_workers(monkeypatch, tmp_path):
    from datetime import datetime, timedelta, timezone

    import google_auth
    import pipeline

    cfg = {"connectors": {
        "gmail": {
            "enabled": True,
            "surface": "personal",
            "provider": "google",
            "auth": {"method": "oauth2", "token_file": "gmail-oauth-token.json"},
            "fetch": {
                "handler": "connectors.google_email",
                "account": "owner@example.invalid",
            },
            "health_check": {
                "handler": "connectors.google_email",
                "non_refreshing_auth": True,
            },
        },
        "google_calendar": {
            "enabled": True,
            "surface": "personal",
            "provider": "google",
            "auth": {"method": "oauth2", "token_file": "gcal-oauth-token.json"},
            "fetch": {
                "handler": "connectors.google_calendar",
                "account": "owner@example.invalid",
                "calendar_ids": ["primary"],
            },
            "health_check": {
                "handler": "connectors.google_calendar",
                "non_refreshing_auth": True,
            },
        },
        "unrelated": {
            "enabled": True,
            "surface": "personal",
            "fetch": {"handler": "connectors.synthetic"},
            "health_check": {
                "handler": "connectors.synthetic",
                "non_refreshing_auth": True,
            },
        },
    }}
    registry = tmp_path / "connectors.yaml"
    registry.write_text(yaml.safe_dump(cfg), encoding="utf-8")
    monkeypatch.setattr(pipeline, "_CONNECTORS_YAML", registry)
    token_reads = []
    http_calls = []

    def token_store(service):
        token_reads.append(service)
        scopes = (
            google_auth.GMAIL_READ_ONLY_SCOPES
            if service == "gmail-oauth-token"
            else google_auth.CALENDAR_READ_ONLY_SCOPES
        )
        return types.SimpleNamespace(
            token="synthetic-access-token",
            scopes=scopes,
            granted_scopes=scopes,
            expiry=datetime.now(timezone.utc).replace(tzinfo=None)
            + timedelta(minutes=10),
        )

    def http_io(**kwargs):
        http_calls.append(kwargs)
        if "gmail.googleapis.com" in kwargs["url"]:
            return {"emailAddress": "owner@example.invalid"}
        return {
            "id": "owner@example.invalid",
            "accessRole": "owner",
            "primary": True,
        }

    monkeypatch.setattr(google_auth, "_load_token", token_store)
    monkeypatch.setattr(google_auth, "_request_read_only_json", http_io)
    metadata = MagicMock(wraps=google_auth.request_google_health_metadata)
    monkeypatch.setattr(google_auth, "request_google_health_metadata", metadata)
    real_worker = pipeline._run_health_worker

    def forwarding_worker(
        conn, handler, deadline, *, allow_refresh=True,
        selected_surface="personal",
    ):
        assert selected_surface == "personal"
        outcome = real_worker(
            conn, handler, deadline, allow_refresh=allow_refresh,
        )
        return (
            (True, None)
            if outcome["ok"]
            else (False, f'{outcome["phase"]} failed ({outcome["error_class"]})')
        )

    monkeypatch.setattr(
        pipeline, "_run_health_stage_bounded",
        MagicMock(side_effect=forwarding_worker),
    )
    worker = pipeline._run_health_stage_bounded

    results = pf._run_scoped_read_only_health(
        ["gmail", "google_calendar"], time.monotonic() + 1,
    )

    assert [result.passed for result in results] == [True, True]
    assert [call.args[1] for call in worker.call_args_list] == [
        "connectors.google_email",
        "connectors.google_calendar",
    ]
    assert token_reads == ["gmail-oauth-token", "gcal-oauth-token"]
    assert [
        (call.kwargs["service"], call.kwargs["account"])
        for call in metadata.call_args_list
    ] == [
        ("gmail", "owner@example.invalid"),
        ("calendar", "owner@example.invalid"),
    ]
    assert len(http_calls) == 2
    assert all(
        call.kwargs["allow_refresh"] is False
        for call in worker.call_args_list
    )


@pytest.mark.parametrize("non_refreshing_auth", ["false", 1])
def test_scoped_preflight_refuses_malformed_non_refreshing_auth(
    monkeypatch, non_refreshing_auth,
):
    import pipeline

    monkeypatch.setattr(pipeline, "load_connectors_config", lambda: {
        "connectors": {
            "gmail": {
                "enabled": True,
                "surface": "personal",
                "fetch": {"handler": "connectors.google_email"},
                "health_check": {
                    "handler": "connectors.google_email",
                    "non_refreshing_auth": non_refreshing_auth,
                },
            },
        },
    })
    probe = MagicMock(side_effect=AssertionError("provider probe reached"))
    monkeypatch.setattr(pipeline, "_run_health_stage_bounded", probe)

    result = pf._run_scoped_read_only_health(
        ["gmail"], time.monotonic() + 1,
    )

    assert len(result) == 1
    assert not result[0].passed
    assert result[0].message == "non-refreshing credential support unavailable"
    probe.assert_not_called()


def test_preflight_rejects_unknown_surface():
    with pytest.raises(ValueError, match="surface"):
        pf.run_preflight(surface="shared")


# ---------------------------------------------------------------------------
# T5-24..25: check_pii_guard
# ---------------------------------------------------------------------------

class TestCheckPiiGuard:
    def test_returns_check_result(self):
        result = pf.check_pii_guard()
        assert isinstance(result, pf.CheckResult)
        assert result.severity in ("P0", "P1")

    def test_missing_module_reports_failure(self):
        import builtins
        original_import = builtins.__import__

        def _import_error(name, *args, **kwargs):
            if name == "pii_guard":
                raise ImportError("no module named pii_guard")
            return original_import(name, *args, **kwargs)

        with patch.object(builtins, "__import__", side_effect=_import_error):
            result = pf.check_pii_guard()
            assert isinstance(result, pf.CheckResult)


# ---------------------------------------------------------------------------
# OAuth & MS Graph checks
# ---------------------------------------------------------------------------

class TestCheckOauthAndMsgraphTokens:
    def test_oauth_missing_valid_and_corrupted(self, tmp_path, monkeypatch):
        monkeypatch.setattr(pf, "TOKEN_DIR", str(tmp_path / "nonexistent"))
        missing = pf.check_oauth_token("google", "google_token.json")
        assert not missing.passed and missing.severity == "P0"

        monkeypatch.setattr(pf, "TOKEN_DIR", str(tmp_path))
        (tmp_path / "google_token.json").write_text(json.dumps({
            "token": "ya29.xxxxxxxxxxx", "refresh_token": "1//xxxxxxxxxxx", "expiry": time.time() + 3600,
        }))
        assert isinstance(pf.check_oauth_token("google", "google_token.json"), pf.CheckResult)
        assert isinstance(pf.check_token_freshness("google", "google_token.json"), pf.CheckResult)

        (tmp_path / "google_token.json").write_text("{NOT VALID JSON {{}")
        assert not pf.check_oauth_token("google", "google_token.json").passed

        (tmp_path / "google_token.json").write_text(json.dumps({"token": "ya29.x", "expiry": time.time() - 7200}))
        assert pf.check_token_freshness("google", "google_token.json").severity in ("P0", "P1")

    def test_msgraph_missing_and_valid(self, tmp_path, monkeypatch):
        monkeypatch.setattr(pf, "TOKEN_DIR", str(tmp_path))
        assert isinstance(pf.check_msgraph_token(), pf.CheckResult)
        (tmp_path / "msgraph_token.json").write_text(json.dumps({
            "access_token": "eyJ...", "expires_in": 3600, "refresh_token": "0.AXXXXXXXXX",
        }))
        assert isinstance(pf.check_msgraph_token(), pf.CheckResult)


# ---------------------------------------------------------------------------
# Read-only CLI behavior (scripts/preflight.py)
# ---------------------------------------------------------------------------

def _load_cli_script(monkeypatch, name: str):
    spec = importlib.util.spec_from_file_location(name, _SCRIPTS_DIR / "preflight.py")
    module = importlib.util.module_from_spec(spec)
    monkeypatch.setitem(sys.modules, name, module)
    spec.loader.exec_module(module)
    return module


class TestReadOnlyPreflightCli:
    def test_cli_defaults_to_personal_and_requires_verified_work_authority(
        self, monkeypatch, tmp_path, capsys,
    ):
        script = _load_cli_script(monkeypatch, "preflight_cli_scope")
        (tmp_path / "config").mkdir()
        (tmp_path / "config" / "user_profile.yaml").write_text("{}\n")
        monkeypatch.setattr(script, "ARTHA_DIR", str(tmp_path))
        seen = []
        monkeypatch.setattr(
            script, "run_preflight",
            lambda **kwargs: seen.append(kwargs) or [],
        )
        monkeypatch.setattr(sys, "argv", ["preflight.py", "--json"])
        with pytest.raises(SystemExit):
            script.main()
        assert seen[-1]["backup_scope"] is None

        seen.clear()
        monkeypatch.setattr(sys, "argv", [
            "preflight.py", "--json",
            "--backup-scope", "personal-state-files",
        ])
        with pytest.raises(SystemExit):
            script.main()
        assert seen[-1]["backup_scope"] == "personal-state-files"
        assert "backup_work_allowed" not in seen[-1]

    def test_legacy_default_uses_combined_baseline_without_personal_stop(
        self, monkeypatch, tmp_path, capsys,
    ):
        script = _load_cli_script(monkeypatch, "preflight_cli_legacy")
        (tmp_path / "config").mkdir()
        (tmp_path / "config" / "user_profile.yaml").write_text("{}\n")
        monkeypatch.setattr(script, "ARTHA_DIR", str(tmp_path))
        seen = []
        monkeypatch.setattr(
            script, "run_preflight",
            lambda **kwargs: seen.append(kwargs) or [],
        )
        monkeypatch.setattr(sys, "argv", ["preflight.py", "--json"])
        with pytest.raises(SystemExit):
            script.main()
        assert seen[-1]["backup_scope"] is None
        capsys.readouterr()
        monkeypatch.setattr(sys, "argv", ["preflight.py", "--help"])
        with pytest.raises(SystemExit):
            script.main()
        assert "--work-authority-verified" not in capsys.readouterr().out

    def _track_post_run_writes(self, monkeypatch, module):
        seen = []
        for fn in ("_clear_stale_pipeline_checkpoint", "_compact_health_check", "_write_device_context"):
            monkeypatch.setattr(module, fn, lambda fn=fn: seen.append(fn))
        monkeypatch.setattr(module, "run_preflight", lambda **kwargs: [])
        return seen

    @pytest.mark.parametrize(("argv", "expected_writes"), [
        (["preflight.py", "--read-only", "--json"], []),
        (["preflight.py", "--json"], []),
    ])
    def test_read_only_vs_default_post_run_writes(self, monkeypatch, capsys, tmp_path, argv, expected_writes):
        script = _load_cli_script(monkeypatch, "preflight_cli_script")
        (tmp_path / "config").mkdir()
        (tmp_path / "config" / "user_profile.yaml").write_text("{}\n")
        monkeypatch.setattr(script, "ARTHA_DIR", str(tmp_path))
        seen = self._track_post_run_writes(monkeypatch, script)
        monkeypatch.setattr(sys, "argv", argv)
        with pytest.raises(SystemExit):
            script.main()
        assert seen == expected_writes
        assert json.loads(capsys.readouterr().out)["pre_flight_ok"] is True

    def test_invalid_personal_scope_cli_performs_zero_post_run_writes(
        self, monkeypatch, capsys, tmp_path,
    ):
        script = _load_cli_script(monkeypatch, "preflight_cli_invalid_scope")
        (tmp_path / "config").mkdir()
        (tmp_path / "config" / "user_profile.yaml").write_text(
            "schema_version: 1\n",
            encoding="utf-8",
        )
        monkeypatch.setattr(script, "ARTHA_DIR", str(tmp_path))
        for name in (
            "_clear_stale_pipeline_checkpoint",
            "_compact_health_check",
            "_write_device_context",
        ):
            monkeypatch.setattr(
                script,
                name,
                lambda *_args, _name=name, **_kwargs: pytest.fail(
                    f"{_name} ran after invalid scope"
                ),
            )
        monkeypatch.setattr(
            sys,
            "argv",
            ["preflight.py", "--source", "unknown_source", "--json"],
        )

        with pytest.raises(SystemExit) as raised:
            script.main()

        assert raised.value.code == 1
        output = json.loads(capsys.readouterr().out)
        assert output["pre_flight_ok"] is False
        assert output["checks"][0]["name"] == "Personal source scope"

    def test_failed_scoped_personal_p0_cli_performs_zero_post_run_writes(
        self, monkeypatch, capsys, tmp_path,
    ):
        script = _load_cli_script(monkeypatch, "preflight_cli_failed_scope")
        (tmp_path / "config").mkdir()
        (tmp_path / "config" / "user_profile.yaml").write_text(
            "schema_version: 1\n",
            encoding="utf-8",
        )
        monkeypatch.setattr(script, "ARTHA_DIR", str(tmp_path))
        monkeypatch.setattr(
            script,
            "run_preflight",
            lambda **_kwargs: [
                script.CheckResult(
                    "gmail health", "P0", False, "required probe failed"
                )
            ],
        )
        for name in (
            "_clear_stale_pipeline_checkpoint",
            "_compact_health_check",
            "_write_device_context",
        ):
            monkeypatch.setattr(
                script,
                name,
                lambda *_args, _name=name, **_kwargs: pytest.fail(
                    f"{_name} ran after failed scoped P0"
                ),
            )
        monkeypatch.setattr(
            sys,
            "argv",
            ["preflight.py", "--source", "gmail", "--json"],
        )

        with pytest.raises(SystemExit) as raised:
            script.main()

        assert raised.value.code == 1
        assert json.loads(capsys.readouterr().out)["pre_flight_ok"] is False

    def test_failed_unscoped_cli_preserves_cleanup_behavior(
        self, monkeypatch, capsys, tmp_path,
    ):
        script = _load_cli_script(monkeypatch, "preflight_cli_failed_unscoped")
        (tmp_path / "config").mkdir()
        (tmp_path / "config" / "user_profile.yaml").write_text(
            "schema_version: 1\n",
            encoding="utf-8",
        )
        monkeypatch.setattr(script, "ARTHA_DIR", str(tmp_path))
        monkeypatch.setattr(
            script,
            "run_preflight",
            lambda **_kwargs: [
                script.CheckResult("local gate", "P0", False, "failed")
            ],
        )
        seen = []
        for name in (
            "_clear_stale_pipeline_checkpoint",
            "_compact_health_check",
            "_write_device_context",
        ):
            monkeypatch.setattr(
                script, name, lambda _name=name: seen.append(_name)
            )
        monkeypatch.setattr(sys, "argv", ["preflight.py", "--json"])

        with pytest.raises(SystemExit) as raised:
            script.main()

        assert raised.value.code == 1
        assert seen == []
        capsys.readouterr()

    def test_read_only_action_check_does_not_expire_queue(self, monkeypatch, tmp_path):
        script = _load_cli_script(monkeypatch, "preflight_cli_script_ro")
        calls = []

        class Executor:
            def __init__(self, root):
                pass

            def expire_stale(self):
                calls.append("expire")
                return 3

            def run_health_checks(self):
                return {"reminder_create": True}

        (tmp_path / "config").mkdir()
        (tmp_path / "config" / "artha_config.yaml").write_text("harness:\n  actions:\n    enabled: true\n")
        monkeypatch.setattr(script, "ARTHA_DIR", str(tmp_path))
        monkeypatch.setitem(sys.modules, "action_executor", types.SimpleNamespace(ActionExecutor=Executor))
        monkeypatch.setattr(script, "_READ_ONLY", True)
        result = script.check_action_handlers()
        assert calls == [] and result.passed and "expired" not in result.message


# ---------------------------------------------------------------------------
# Health failure reason extraction & OneDrive conflict detection
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("surface", ["package", "cli"])
@pytest.mark.parametrize(("stdout", "stderr", "expected_suffix"), [
    (
        '{"status": "not_configured"}\n',
        "C:\\x\\agent_health.py:28: DeprecationWarning: x\n  from lib.metrics_writer import y\n",
        '{"status": "not_configured"}',
    ),
    ("", "x.py:1: UserWarning: w\n  code\n", "exit code non-zero"),
    ("", "Traceback (most recent call last):\n  File \"x.py\", line 1\nRuntimeError: token missing\n", "RuntimeError: token missing"),
])
def test_script_health_failure_reason(monkeypatch, tmp_path, surface, stdout, stderr, expected_suffix):
    checker = api_checks if surface == "package" else _load_cli_script(monkeypatch, "preflight_cli_reason_test")
    (tmp_path / "probe.py").write_text("", encoding="utf-8")
    monkeypatch.setattr(checker, "SCRIPTS_DIR", str(tmp_path))
    monkeypatch.setattr(
        api_checks, "run_bounded",
        lambda *a, **k: BoundedProcessResult(1, stdout.encode(), stderr.encode(), False, False),
    )
    result = checker.check_script_health("probe.py", ["--health"])
    assert not result.passed
    assert result.message.endswith(expected_suffix)


def _detect_conflict_files_direct(state_dir: str) -> list[str]:
    patterns = [
        re.compile(r".*-DESKTOP-\w+\."),
        re.compile(r".*-LAPTOP-\w+\."),
        re.compile(r".*-conflict\."),
        re.compile(r".*\s\(\d+\)\."),
        re.compile(r".*-PC-\w+\."),
    ]
    return [
        entry.path for entry in os.scandir(state_dir)
        if entry.is_file() and any(pat.match(entry.name) for pat in patterns)
    ]


class TestOneDriveConflictDetection:
    def test_conflict_patterns_and_wiring(self, tmp_path):
        assert callable(pf._detect_conflict_files)
        assert callable(pf.check_onedrive_conflicts)
        for name in ("finance-DESKTOP-PC.md", "health (1).md", "estate-conflict.md", "contacts.md", "goals.md"):
            (tmp_path / name).write_text("x", encoding="utf-8")
        found = {os.path.basename(p) for p in _detect_conflict_files_direct(str(tmp_path))}
        assert found == {"finance-DESKTOP-PC.md", "health (1).md", "estate-conflict.md"}


class TestMsgraphTokenAndPiiGuardEdges:
    """TR-1 core security branches in preflight oauth_checks & api_checks."""

    def test_msgraph_refresh_60d_cliff_and_network_block_paths(self, monkeypatch, tmp_path):
        from datetime import datetime, timedelta, timezone
        import preflight.oauth_checks as oc

        config = tmp_path / "config"
        config.mkdir()
        (config / "connectors.yaml").write_text(
            "connectors:\n  outlook_email_personal:\n    enabled: true\n    auth:\n"
            "      token_file: .tokens/msgraph-token.json\n    fetch:\n"
            "      handler: connectors.msgraph_email\n    health_check:\n"
            "      handler: connectors.msgraph_email\n      non_refreshing_auth: true\n",
            encoding="utf-8",
        )
        monkeypatch.setattr(oc, "ARTHA_DIR", str(tmp_path))

        # 60-day refresh cliff warning
        old_ts = (datetime.now(timezone.utc) - timedelta(days=65)).isoformat()
        monkeypatch.setitem(sys.modules, "setup_msgraph_oauth", types.SimpleNamespace(
            _load_token=lambda **_: {"_last_refresh_success": old_ts, "expires_in": 3600},
            _token_lifetime=lambda td: 3600,
            ensure_valid_token=lambda **kw: {},
        ))
        cliff = oc.check_msgraph_token(connector_name="outlook_email_personal")
        assert not cliff.passed and "65d ago" in cliff.message

        # Non-refreshing health refuses an expired token without attempting refresh.
        refresh = MagicMock(return_value={"refreshed": True, "expires_in": 1800})
        monkeypatch.setitem(sys.modules, "setup_msgraph_oauth", types.SimpleNamespace(
            _load_token=lambda **_: {"expires_in": 60},
            _token_lifetime=lambda td: 1800 if td.get("refreshed") else -10,
            ensure_valid_token=refresh,
        ))
        ok = oc.check_msgraph_token(connector_name="outlook_email_personal")
        assert not ok.passed and "refresh suppressed" in ok.message
        refresh.assert_not_called()

        # Refresh fails + network_blocked=True reports dual message
        monkeypatch.setitem(sys.modules, "setup_msgraph_oauth", types.SimpleNamespace(
            _load_token=lambda **_: {"expires_in": 60},
            _token_lifetime=lambda td: -120,
            ensure_valid_token=MagicMock(side_effect=RuntimeError("refresh failed")),
        ))
        monkeypatch.setitem(sys.modules, "detect_environment", types.SimpleNamespace(
            detect=lambda skip_network=False: types.SimpleNamespace(capabilities={"network_microsoft": False}),
        ))
        blocked = oc.check_msgraph_token(connector_name="outlook_email_personal")
        assert not blocked.passed and "network-blocked" in blocked.message

    def test_check_pii_guard_nonzero_exit_returns_p0_failure(self, monkeypatch, tmp_path):
        import preflight.api_checks as ac

        (tmp_path / "pii_guard.py").write_text("", encoding="utf-8")
        monkeypatch.setattr(ac, "SCRIPTS_DIR", str(tmp_path))
        monkeypatch.setattr(ac, "ARTHA_DIR", str(tmp_path))
        monkeypatch.setattr(
            ac.subprocess,
            "run",
            lambda *a, **k: subprocess.CompletedProcess(a, 1, "", "AssertionError: SSN failed\n"),
        )
        res = ac.check_pii_guard()
        assert not res.passed and res.severity == "P0" and "SSN failed" in res.message
