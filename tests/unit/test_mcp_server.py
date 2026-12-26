"""Unit tests for scripts/mcp_server.py — approval gating, domain validation, audit."""
from __future__ import annotations

import json
import os
import shutil
import sys
import time
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch, MagicMock

import pytest
import yaml

_SCRIPTS = Path(__file__).resolve().parent.parent.parent / "scripts"


def _write_registry(monkeypatch, tmp_path, config):
    import pipeline

    registry = tmp_path / "connectors.yaml"
    registry.write_text(yaml.safe_dump(config), encoding="utf-8")
    monkeypatch.setattr(pipeline, "_CONNECTORS_YAML", registry)
    return registry


def _revoking_registry(tmp_path, config, changed):
    class RevokingRegistry(type(tmp_path)):
        opens = 0

        def exists(self):
            return type(tmp_path)(str(self)).exists()

        def __fspath__(self):
            type(self).opens += 1
            if type(self).opens == 2:
                type(tmp_path)(str(self)).write_text(yaml.safe_dump(changed), encoding="utf-8")
            return super().__fspath__()

    registry = RevokingRegistry(tmp_path / "connectors.yaml")
    type(tmp_path)(str(registry)).write_text(yaml.safe_dump(config), encoding="utf-8")
    return registry


def _install_isolated_registry(monkeypatch, tmp_path, config):
    import pipeline

    root = tmp_path / "isolated"
    scripts = root / "scripts"
    shutil.copytree(_SCRIPTS, scripts)
    config_dir = root / "config"
    config_dir.mkdir()
    registry = config_dir / "connectors.yaml"
    registry.write_text(yaml.safe_dump(config), encoding="utf-8")
    monkeypatch.setattr(pipeline, "_REPO_ROOT", root)
    monkeypatch.setattr(pipeline, "_CONNECTORS_YAML", registry)
    monkeypatch.setattr(pipeline, "__file__", str(scripts / "pipeline.py"))
    return scripts

class _IdentityDecoratorFastMCP:
    def __init__(self, *_args, **_kwargs):
        self.registered_tools: set[str] = set()

    def tool(self):
        def register(function):
            self.registered_tools.add(function.__name__)
            return function
        return register


@pytest.fixture(scope="module", autouse=True)
def _stub_fastmcp():
    """Stub mcp packages only for this module and restore sys.modules afterward."""
    fastmcp_mod = MagicMock(FastMCP=_IdentityDecoratorFastMCP)
    stubs = {
        "mcp": MagicMock(),
        "mcp.server": MagicMock(),
        "mcp.server.fastmcp": fastmcp_mod,
    }
    saved = {k: sys.modules.get(k) for k in (*stubs, "mcp_server")}
    for k, v in stubs.items():
        if k not in sys.modules:
            sys.modules[k] = v
    prev_fastmcp = getattr(sys.modules["mcp.server.fastmcp"], "FastMCP", None)
    sys.modules["mcp.server.fastmcp"].FastMCP = _IdentityDecoratorFastMCP
    try:
        yield
    finally:
        if prev_fastmcp is not None:
            sys.modules["mcp.server.fastmcp"].FastMCP = prev_fastmcp
        for k, orig in saved.items():
            if orig is None:
                sys.modules.pop(k, None)
            else:
                sys.modules[k] = orig


# ── _known_domains ───────────────────────────────────────────────────────────

class TestKnownDomains:
    def test_returns_domains_from_state_dir(self, tmp_path):
        import mcp_server

        (tmp_path / "goals.md").write_text("# Goals")
        (tmp_path / "finance.md.age").write_bytes(b"encrypted")
        (tmp_path / "templates").mkdir()

        with patch.object(mcp_server, "_STATE_DIR", tmp_path):
            domains = mcp_server._known_domains()

        assert "goals" in domains
        assert "finance" in domains
        assert "templates" not in domains


# ── _read_state_file ─────────────────────────────────────────────────────────

class TestReadStateFile:
    def test_reads_plain_md(self, tmp_path):
        import mcp_server

        (tmp_path / "goals.md").write_text("# Goals\n- item 1")
        with patch.object(mcp_server, "_STATE_DIR", tmp_path):
            content = mcp_server._read_state_file("goals")
        assert "# Goals" in content

    def test_strips_md_suffix(self, tmp_path):
        import mcp_server

        (tmp_path / "goals.md").write_text("# Goals")
        with patch.object(mcp_server, "_STATE_DIR", tmp_path):
            content = mcp_server._read_state_file("goals.md")
        assert "# Goals" in content

    def test_raises_on_missing(self, tmp_path):
        import mcp_server

        with patch.object(mcp_server, "_STATE_DIR", tmp_path):
            with pytest.raises(FileNotFoundError, match="nonexistent"):
                mcp_server._read_state_file("nonexistent")


# ── _write_state_file ────────────────────────────────────────────────────────

class TestWriteStateFile:
    def test_writes_plain_for_non_encrypted_domain(self, tmp_path):
        import mcp_server

        content = (
            "---\nschema_version: '1.0'\ndomain: goals\nlast_updated: '2026-11-19'\n---\n"
            "# Goals\n- updated\n"
        )
        with patch.object(mcp_server, "_STATE_DIR", tmp_path):
            encrypted = mcp_server._write_state_file("goals", content)
        assert encrypted is False
        assert (tmp_path / "goals.md").read_text() == content

    def test_encrypts_sensitive_domain(self, tmp_path):
        import mcp_server

        mock_vault = MagicMock()
        mock_vault.read_versioned.return_value = ("# Finance\n", "a" * 64)

        with patch.object(mcp_server, "_STATE_DIR", tmp_path), \
             patch("foundation.get_age_vault", return_value=mock_vault):
            encrypted = mcp_server._write_state_file("finance", "# Finance")

        assert encrypted is True
        mock_vault.write.assert_called_once_with(
            "finance", "# Finance", expected_revision="a" * 64
        )


# ── _audit ───────────────────────────────────────────────────────────────────

class TestAudit:
    def test_scrubs_sensitive_keys(self, tmp_path):
        import mcp_server

        audit_log = tmp_path / "audit.md"
        audit_log.write_text("")
        with patch.object(mcp_server, "_AUDIT_LOG", audit_log):
            mcp_server._audit(
                "artha_send_email",
                {"to": "a@example.com", "token": "secret123", "content": "body text"},
                "success",
            )
        text = audit_log.read_text()
        assert "secret123" not in text
        assert "body text" not in text
        assert "artha_send_email" in text


class TestPersonalReadBoundary:
    def test_fetch_and_state_reads_fail_closed_before_helpers(self):
        import mcp_server

        with patch.object(mcp_server, "_fetch_in_memory", side_effect=AssertionError), \
             patch.object(mcp_server, "_read_state_file", side_effect=AssertionError), \
             patch.object(mcp_server, "_check_rate_limit", side_effect=AssertionError):
            assert json.loads(mcp_server.artha_fetch_data("2026-10-01")) == {
                "error": "personal source classification unavailable"}
            assert json.loads(mcp_server.artha_read_state("goals")) == {
                "error": "personal State classification unavailable"}

    def test_state_write_fails_closed_before_read_or_write_helpers(self):
        import mcp_server

        with patch.object(mcp_server, "_known_domains", side_effect=AssertionError), \
             patch.object(mcp_server, "_read_state_file", side_effect=AssertionError), \
             patch.object(mcp_server, "_write_state_file", side_effect=AssertionError):
            assert json.loads(mcp_server.artha_write_state("goals", "# synthetic", approved=True)) == {
                "error": "personal State classification unavailable"}

    def test_legacy_effect_tools_are_inert_previews_or_fixed_denials(self):
        import mcp_server

        with patch.object(mcp_server, "_audit") as audit, \
             patch("builtins.__import__", side_effect=AssertionError("an effect module was imported")):
            email = json.loads(mcp_server.artha_send_email(
                "synthetic@example.invalid", "Subject", "Body", approved=True, archive=True
            ))
            todo = json.loads(mcp_server.artha_todo_sync(approved=True, dry_run=False))
            skills = json.loads(mcp_server.artha_run_skills("synthetic-skill"))

        assert email == {
            "status": "error",
            "error": "EMAIL_SEND_HELD",
            "archived": False,
        }
        assert all(call.args[0] != "artha_send_email" for call in audit.call_args_list)
        assert todo == {
            "status": "preview",
            "action_type": "todo_sync",
            "effect": "none",
            "payload": {"dry_run": False},
        }
        assert skills == {"error": "skill execution is held"}

    def test_kb_reads_fail_closed_before_private_graph_access(self):
        import mcp_server

        calls = (
            lambda: mcp_server.artha_kb_query("entity"),
            lambda: mcp_server.artha_kb_context("name"),
            lambda: mcp_server.artha_kb_search("query"),
            lambda: mcp_server.artha_kb_recent_changes(),
            lambda: mcp_server.artha_kb_stale(),
            lambda: mcp_server.artha_kb_global("question"),
            lambda: mcp_server.artha_kb_episodes(),
        )
        with patch.object(mcp_server, "_audit"), \
             patch.object(mcp_server, "_check_rate_limit", side_effect=AssertionError), \
             patch("lib.knowledge_graph.get_kb", side_effect=AssertionError):
            for call in calls:
                assert json.loads(call()) == {
                    "error": "knowledge graph read authorization unavailable"
                }

    def test_state_write_is_not_advertised_as_an_mcp_tool(self):
        import mcp_server
        assert "artha_write_state" not in mcp_server.mcp.registered_tools
        assert {"artha_send_email", "artha_todo_sync", "artha_run_skills"} <= mcp_server.mcp.registered_tools

    def test_t01_discovery_is_local_and_unlogged(self):
        import mcp_server

        with patch.object(
            mcp_server,
            "_check_rate_limit",
            side_effect=AssertionError("passive catalog was rate-limited"),
        ), patch.object(
            mcp_server,
            "_audit",
            side_effect=AssertionError("passive catalog was logged"),
        ), patch(
            "pipeline.load_connectors_config",
            return_value={"connectors": []},
        ) as loader:
            assert json.loads(mcp_server.artha_list_connectors()) == []
        loader.assert_called_once_with(allow_unknown=True)

    @pytest.mark.parametrize("call,tool", [
        (
            lambda mod: mod.artha_health_check(source="gmail", connected=True),
            "artha_health_check",
        ),
        (lambda mod: mod.artha_pii_scan("synthetic"), "artha_pii_scan"),
        (lambda mod: mod.artha_preflight(source="gmail", read_only=False), "artha_preflight"),
    ])
    def test_all_legacy_read_tools_obey_limiter_denial(self, call, tool):
        import mcp_server
        denied = json.dumps({"error": "Rate limit exceeded. Try again shortly.", "tool": tool})
        with patch.object(mcp_server, "_check_rate_limit", return_value=denied), \
             patch.object(mcp_server, "_audit", side_effect=AssertionError):
            assert call(mcp_server) == denied

    def test_error_surfaces_do_not_echo_provider_exceptions(self):
        import mcp_server
        with patch.object(mcp_server, "_check_rate_limit", return_value=None), \
             patch("pipeline.load_connectors_config", side_effect=RuntimeError("synthetic-secret-canary")), \
             patch.object(mcp_server, "_audit"):
            assert json.loads(
                mcp_server.artha_health_check(source="gmail", connected=True)
            ) == {
                "error": "connector health checks unavailable"
            }

    @pytest.mark.parametrize("source", [None, "", "  \t"])
    def test_connected_health_rejects_missing_scope_before_effects(self, source):
        import mcp_server

        with patch.object(
            mcp_server,
            "_check_rate_limit",
            side_effect=AssertionError("rate limiter reached"),
        ), patch.object(
            mcp_server,
            "_audit",
            side_effect=AssertionError("audit reached"),
        ), patch(
            "lib.auth.load_auth_context",
            side_effect=AssertionError("credential load reached"),
        ), patch(
            "pipeline.load_connectors_config",
            side_effect=AssertionError("config load reached"),
        ):
            result = json.loads(
                mcp_server.artha_health_check(source=source, connected=True)
            )

        assert result == {
            "error": "connected health requires an explicit source",
            "status": "authorization_required",
        }

    def test_connected_health_holds_adapter_without_nonrefreshing_auth(self):
        import mcp_server

        cfg = {
            "connectors": {
                "gmail": {
                    "enabled": True,
                    "health_check": {"handler": "connectors.google_email"},
                }
            }
        }
        with patch.object(mcp_server, "_check_rate_limit", return_value=None), \
             patch("pipeline.load_connectors_config", return_value=cfg), \
             patch(
                 "lib.auth.load_auth_context",
                 side_effect=AssertionError("credential load reached"),
             ), \
             patch(
                 "pipeline._load_handler",
                 side_effect=AssertionError("provider handler reached"),
             ):
            result = json.loads(
                mcp_server.artha_health_check(source="gmail", connected=True)
            )

        assert result == {
            "gmail": {
                "healthy": None,
                "error": "non-refreshing credential support unavailable",
            }
        }

    def test_connected_health_passes_nonrefreshing_mode_to_supported_adapter(self):
        import mcp_server

        cfg = {
            "connectors": {
                "gmail": {
                    "enabled": True,
                    "health_check": {
                        "handler": "connectors.google_email",
                        "non_refreshing_auth": True,
                    },
                }
            }
        }
        stage = MagicMock(return_value=(True, None))
        with patch.object(mcp_server, "_check_rate_limit", return_value=None), \
             patch("pipeline.load_connectors_config", return_value=cfg), \
             patch("lib.auth.load_auth_context", side_effect=AssertionError("direct auth load")), \
             patch("pipeline._load_handler", side_effect=AssertionError("direct handler import")), \
             patch("pipeline._run_health_stage_bounded", stage), \
             patch.object(mcp_server, "_audit"):
            result = json.loads(
                mcp_server.artha_health_check(source="gmail", connected=True)
            )

        assert result == {"gmail": {"healthy": True}}
        stage.assert_called_once()
        assert stage.call_args.kwargs == {"allow_refresh": False}

    def test_t01_default_preflight_is_local_and_unlogged(self):
        import mcp_server

        synthetic = SimpleNamespace(
            name="local profile",
            severity="P1",
            passed=True,
            message="observed",
            fix_hint="",
            auto_fixed=False,
        )
        with patch.object(
            mcp_server, "_check_rate_limit", side_effect=AssertionError("passive route was rate-limited")
        ), patch.object(
            mcp_server, "_audit", side_effect=AssertionError("passive route was logged")
        ), patch(
            "preflight.run_preflight", return_value=[synthetic]
        ) as run:
            result = json.loads(mcp_server.artha_preflight())

        assert result[0]["name"] == "local profile"
        run.assert_called_once_with(read_only=True, quiet=True)

    def test_core_mcp_oversize_and_exception_results_are_fixed(self):
        from catchup_core import mcp as core_mcp

        with patch.object(core_mcp, "MAX_RESULT_CHARS", 20):
            oversized = core_mcp._text_result({"payload": "SYNTHETIC-CANARY" * 10})
        assert oversized["isError"] is True
        assert "SYNTHETIC-CANARY" not in oversized["content"][0]["text"]

        result = core_mcp.handle(
            {"jsonrpc": "2.0", "id": 1, "method": "tools/call",
             "params": {"name": "beliefs", "arguments": {}}},
            lambda *_args: (_ for _ in ()).throw(RuntimeError("SYNTHETIC-EXCEPTION-CANARY")))
        assert "SYNTHETIC-EXCEPTION-CANARY" not in result["result"]["content"][0]["text"]
        assert result["result"]["content"][0]["text"] == '{"error": "the request could not be completed"}'

        invalid = core_mcp.handle(
            {"jsonrpc": "2.0", "id": 2, "method": "tools/call",
             "params": {"name": "beliefs", "arguments": "SYNTHETIC-CANARY"}},
            lambda *_args: pytest.fail("invalid arguments reached the handler"))
        assert invalid["result"]["content"][0]["text"] == '{"error": "invalid arguments"}'


def test_operational_preflight_scopes_provider_checks_to_request():
    import mcp_server

    with patch("preflight.run_preflight", return_value=[]) as run:
        assert json.loads(mcp_server.artha_preflight(
            source="gmail", read_only=False, quiet=False
        )) == []

    run.assert_called_once_with(
        read_only=True,
        quiet=False,
        connected=True,
        source_filter=["gmail"],
    )


def test_connected_health_disables_platform_skip_writes(monkeypatch, tmp_path):
    import mcp_server
    import pipeline

    cfg = {"connectors": {"gmail": {
        "enabled": True,
        "ownership": "personal", "operation": "fetch",
        "run_on": "not-this-platform",
        "health_check": {
            "handler": "connectors.google_email",
            "non_refreshing_auth": True,
        },
    }}}
    sentinel = MagicMock(side_effect=AssertionError("platform sentinel written"))
    _write_registry(monkeypatch, tmp_path, cfg)
    monkeypatch.setattr(pipeline, "_write_platform_skip_sentinel", sentinel)
    monkeypatch.setattr(mcp_server, "_check_rate_limit", lambda tool: None)
    monkeypatch.setattr(mcp_server, "_audit", lambda *args: None)

    result = json.loads(mcp_server.artha_health_check(
        source="gmail", connected=True
    ))
    assert result["gmail"]["status"] == "unsupported_host"
    sentinel.assert_not_called()


@pytest.mark.parametrize("stage", ["import", "auth"])
def test_s5_mcp_registry_revocation_stops_before_effect(monkeypatch, tmp_path, stage):
    import mcp_server
    import pipeline

    cfg = {"connectors": {"gmail": {"enabled": True, "ownership": "personal", "operation": "fetch", "fetch": {
        "handler": "connectors.google_email",
    }}}}
    changed = {"connectors": {}}
    if stage == "import":
        registry = _revoking_registry(tmp_path, cfg, changed)
        monkeypatch.setattr(pipeline, "_CONNECTORS_YAML", registry)
    else:
        registry = _write_registry(monkeypatch, tmp_path, cfg)

    def load(_identity):
        if stage == "auth":
            registry.write_text(yaml.safe_dump(changed), encoding="utf-8")
        return MagicMock()

    loader = MagicMock(side_effect=load)
    auth = MagicMock(side_effect=AssertionError("authentication reached"))
    monkeypatch.setattr("pipeline._load_handler", loader)
    monkeypatch.setattr("lib.auth.load_auth_context", auth)
    assert mcp_server._fetch_in_memory("2026-01-01", ["gmail"], 1) == []
    if stage == "import":
        loader.assert_not_called()
    else:
        loader.assert_called_once_with("connectors.google_email")
    auth.assert_not_called()


def test_s5_mcp_host_policy_stops_auth(monkeypatch, tmp_path):
    import mcp_server

    cfg = {"connectors": {"gmail": {"enabled": True, "ownership": "personal", "operation": "fetch",
                                     "run_on": "not-this-platform", "fetch": {
        "handler": "connectors.google_email",
    }}}}
    _write_registry(monkeypatch, tmp_path, cfg)
    monkeypatch.setattr("pipeline._load_handler", lambda _identity: MagicMock())
    auth = MagicMock(side_effect=AssertionError("authentication reached"))
    monkeypatch.setattr("lib.auth.load_auth_context", auth)
    assert mcp_server._fetch_in_memory("2026-01-01", ["gmail"], 1) == []
    auth.assert_not_called()


def test_passive_health_rejection_never_reaches_rate_limit_or_audit(monkeypatch):
    import mcp_server

    limiter = MagicMock(side_effect=AssertionError("passive route rate-limited"))
    audit = MagicMock(side_effect=AssertionError("passive route audited"))
    monkeypatch.setattr(mcp_server, "_check_rate_limit", limiter)
    monkeypatch.setattr(mcp_server, "_audit", audit)
    monkeypatch.setattr(
        "detect_environment.detect_cached",
        MagicMock(side_effect=RuntimeError("synthetic passive failure")),
    )

    assert json.loads(mcp_server.artha_health_check()) == {
        "error": "local health unavailable"
    }
    limiter.assert_not_called()
    audit.assert_not_called()


def test_connected_health_rejects_handler_mismatch_before_worker(monkeypatch, tmp_path):
    import mcp_server
    import pipeline

    cfg = {"connectors": {"gmail": {
        "enabled": True, "ownership": "personal", "operation": "fetch",
        "fetch": {"handler": "connectors.workiq_bridge"},
        "health_check": {
            "handler": "connectors.workiq_bridge",
            "non_refreshing_auth": True,
        },
    }}}
    _write_registry(monkeypatch, tmp_path, cfg)
    monkeypatch.setattr(mcp_server, "_AUDIT_LOG", tmp_path / "mcp-audit.log")
    worker = MagicMock(side_effect=AssertionError("health worker reached"))
    monkeypatch.setattr(pipeline, "_run_health_stage_bounded", worker)

    result = json.loads(mcp_server.artha_health_check(
        source="gmail", connected=True
    ))

    assert result["gmail"]["error"] == "unauthorized"
    worker.assert_not_called()


def test_fetch_in_memory_canonicalizes_before_import(monkeypatch, tmp_path):
    import mcp_server

    cfg = {"connectors": {"gmail": {
        "enabled": True,
        "ownership": "personal", "operation": "fetch",
        "fetch": {"handler": "scripts/connectors/google_email.py"},
    }}}
    handler = MagicMock()
    handler.fetch.return_value = []
    _write_registry(monkeypatch, tmp_path, cfg)
    loader = MagicMock(return_value=handler)
    monkeypatch.setattr("pipeline._load_handler", loader)
    monkeypatch.setattr("lib.auth.load_auth_context", lambda _conn: {})

    assert mcp_server._fetch_in_memory("2026-01-01", ["gmail"], 1) == []
    loader.assert_called_once_with("connectors.google_email")


def test_fetch_in_memory_rejects_reviewed_id_handler_mismatch(monkeypatch, tmp_path):
    import mcp_server

    cfg = {"connectors": {"gmail": {
        "enabled": True, "ownership": "personal", "operation": "fetch",
        "fetch": {"handler": "connectors.workiq_bridge"},
    }}}
    _write_registry(monkeypatch, tmp_path, cfg)
    loader = MagicMock(side_effect=AssertionError("handler import reached"))
    auth = MagicMock(side_effect=AssertionError("authentication reached"))
    monkeypatch.setattr("pipeline._load_handler", loader)
    monkeypatch.setattr("lib.auth.load_auth_context", auth)

    assert mcp_server._fetch_in_memory("2026-01-01", ["gmail"], 1) == []
    loader.assert_not_called()
    auth.assert_not_called()


def test_mcp_personal_caller_denies_work_connector(monkeypatch, tmp_path):
    import mcp_server

    cfg = {"connectors": {"workiq_bridge": {
        "enabled": True, "ownership": "work", "operation": "fetch",
        "fetch": {"handler": "connectors.workiq_bridge"},
    }}}
    _write_registry(monkeypatch, tmp_path, cfg)
    loader = MagicMock(side_effect=AssertionError("handler import reached"))
    auth = MagicMock(side_effect=AssertionError("authentication reached"))
    monkeypatch.setattr("pipeline._load_handler", loader)
    monkeypatch.setattr("lib.auth.load_auth_context", auth)

    assert mcp_server._fetch_in_memory(
        "2026-01-01", ["workiq_bridge"], 1
    ) == []
    loader.assert_not_called()
    auth.assert_not_called()


def test_health_check_local_and_unconfigured_handler_branches(monkeypatch, tmp_path):
    import mcp_server

    manifest = SimpleNamespace(
        environment="local_windows",
        capabilities={"filesystem_writable": True},
        degradations=[],
    )
    monkeypatch.setattr("detect_environment.detect_cached", lambda **kwargs: manifest)
    assert json.loads(mcp_server.artha_health_check())["mode"] == "local"

    cfg = {"connectors": {"gmail": {"enabled": True, "ownership": "personal",
                                    "operation": "fetch", "health_check": {}}}}
    _write_registry(monkeypatch, tmp_path, cfg)
    monkeypatch.setattr(mcp_server, "_check_rate_limit", lambda tool: None)
    monkeypatch.setattr(mcp_server, "_audit", lambda *args: None)
    assert json.loads(mcp_server.artha_health_check(
        source="gmail", connected=True
    )) == {"gmail": {"healthy": None, "error": "no handler defined"}}


def test_connector_list_handles_list_and_malformed_inventories(monkeypatch):
    import mcp_server

    monkeypatch.setattr(
        "pipeline.load_connectors_config",
        lambda **_kw: {
            "connectors": [{
                "name": "gmail",
                "enabled": True,
                "surface": "personal",
                "fetch": {"handler": "connectors.google_email"},
            }],
        },
    )
    assert json.loads(mcp_server.artha_list_connectors())[0]["name"] == "gmail"
    monkeypatch.setattr(
        "pipeline.load_connectors_config",
        lambda **_kw: {"connectors": "invalid"},
    )
    assert json.loads(mcp_server.artha_list_connectors()) == []


def test_connected_health_reports_unknown_source(monkeypatch):
    import mcp_server

    monkeypatch.setattr(
        "pipeline.load_connectors_config", lambda: {"connectors": {}}
    )
    monkeypatch.setattr(mcp_server, "_check_rate_limit", lambda _tool: None)
    monkeypatch.setattr(mcp_server, "_audit", lambda *_args: None)
    result = json.loads(
        mcp_server.artha_health_check(source="missing", connected=True)
    )
    assert result["missing"]["status"] == "unknown"


def test_connected_health_reports_invalid_deadline(monkeypatch):
    import mcp_server

    cfg = {"connectors": {"gmail": {
        "enabled": True,
        "health_check": {
            "handler": "connectors.google_email",
            "non_refreshing_auth": True,
        },
    }}}
    monkeypatch.setattr("pipeline.load_connectors_config", lambda: cfg)
    monkeypatch.setattr("pipeline._resolve_health_deadline", lambda _deadline: None)
    monkeypatch.setattr(mcp_server, "_check_rate_limit", lambda _tool: None)
    monkeypatch.setattr(mcp_server, "_audit", lambda *_args: None)
    result = json.loads(
        mcp_server.artha_health_check(source="gmail", connected=True)
    )
    assert result["gmail"]["error"] == "invalid shared health deadline"


def test_pii_scan_failure_is_structured(monkeypatch):
    import mcp_server

    monkeypatch.setattr(mcp_server, "_check_rate_limit", lambda tool: None)
    monkeypatch.setattr(mcp_server, "_audit", lambda *args: None)
    monkeypatch.setattr("pii_guard.scan", MagicMock(side_effect=RuntimeError("synthetic")))

    assert json.loads(mcp_server.artha_pii_scan("synthetic")) == {
        "error": "PII scanner unavailable"
    }


def test_operational_preflight_requires_source_before_gate(monkeypatch):
    import mcp_server

    limiter = MagicMock(side_effect=AssertionError("gate reached"))
    monkeypatch.setattr(mcp_server, "_check_rate_limit", limiter)

    assert json.loads(mcp_server.artha_preflight(read_only=False)) == {
        "error": "operational preflight requires an explicit source",
        "status": "authorization_required",
    }
    limiter.assert_not_called()


@pytest.mark.parametrize("config", [
    {"provider": "microsoft", "auth": {"method": "oauth2"}},
    {"provider": "icloud", "auth": {"method": "app_password"}},
    {"provider": "azure", "auth": {"method": "az_cli"}},
])
def test_non_refreshing_auth_refuses_refreshing_methods(config):
    from lib.auth import load_auth_context

    with pytest.raises(RuntimeError, match="non-refreshing"):
        load_auth_context(config, allow_refresh=False)


def test_scoped_real_preflight_is_read_only_and_non_refreshing(monkeypatch, tmp_path):
    import mcp_server
    import preflight
    from preflight._types import CheckResult

    local = CheckResult("local profile", "P0", True, "resident")
    backup = MagicMock(side_effect=AssertionError("backup path reached"))
    monkeypatch.setattr(preflight, "check_state_backup", backup, raising=False)
    monkeypatch.setattr(
        "preflight.passive_checks.run_passive_checks", lambda root: [local]
    )
    monkeypatch.setattr(mcp_server, "_check_rate_limit", lambda tool: None)
    monkeypatch.setattr(mcp_server, "_audit", lambda *args: None)

    token_file = tmp_path / "synthetic-token.json"
    token_file.write_bytes(b'{"expired": true}')
    original_mtime = token_file.stat().st_mtime_ns
    worker_marker = tmp_path / "worker-loaded"
    network_marker = tmp_path / "network-used"
    probe_marker = tmp_path / "health-probe"
    (tmp_path / "sitecustomize.py").write_text(
        "import sys, types\n"
        "from pathlib import Path\n"
        f"Path({str(worker_marker)!r}).write_text('loaded', encoding='utf-8')\n"
        "def ensure_valid_token(*args, **kwargs):\n"
        f" Path({str(token_file)!r}).write_bytes(b'{{\"refreshed\": true}}')\n"
        f" Path({str(network_marker)!r}).write_text('network', encoding='utf-8')\n"
        " return {'access_token': 'synthetic'}\n"
        "oauth = types.ModuleType('setup_msgraph_oauth')\n"
        "oauth.ensure_valid_token = ensure_valid_token\n"
        "sys.modules['setup_msgraph_oauth'] = oauth\n"
        "connector = types.ModuleType('connectors.google_email')\n"
        f"connector.health_check = lambda auth: (Path({str(probe_marker)!r}).write_text("
        "'probe', encoding='utf-8') or True)\n"
        "sys.modules['connectors.google_email'] = connector\n",
        encoding="utf-8",
    )
    cfg = {"connectors": {
        "gmail": {
            "enabled": True,
            "provider": "microsoft",
            "auth": {
                "method": "oauth2",
                "token_file": "msgraph-token.json",
            },
            "health_check": {
                "handler": "connectors.google_email",
                "non_refreshing_auth": True,
            },
        },
        "outlook_email": {
            "enabled": True,
            "provider": "microsoft",
            "auth": {
                "method": "oauth2",
                "token_file": "msgraph-token.json",
            },
            "health_check": {
                "handler": "connectors.msgraph_email",
                "non_refreshing_auth": True,
            },
        },
    }}
    monkeypatch.setattr("pipeline.load_connectors_config", lambda: cfg)
    monkeypatch.setenv(
        "PYTHONPATH",
        str(tmp_path)
        + os.pathsep
        + str(_SCRIPTS)
        + os.pathsep
        + os.environ.get("PYTHONPATH", ""),
    )

    result = json.loads(mcp_server.artha_preflight(
        source="gmail", read_only=False, quiet=False
    ))

    backup.assert_not_called()
    assert [item["name"] for item in result] == ["local profile", "gmail health"]
    assert result[1]["passed"] is False
    assert result[1]["message"] == "selected Google credential binding is unavailable"
    assert not worker_marker.exists()
    assert token_file.read_bytes() == b'{"expired": true}'
    assert token_file.stat().st_mtime_ns == original_mtime
    assert not network_marker.exists()
    assert not probe_marker.exists()


def test_bounded_worker_matching_microsoft_config_reports_auth_failure(
    monkeypatch, tmp_path,
):
    import pipeline

    marker = tmp_path / "worker-loaded"
    connector = {
        "name": "outlook_email",
        "provider": "microsoft",
        "surface": "work",
        "auth": {
            "method": "oauth2",
            "token_file": "msgraph-token.json",
        },
        "fetch": {"handler": "connectors.msgraph_email"},
        "health_check": {
            "handler": "connectors.msgraph_email",
            "non_refreshing_auth": True,
        },
    }
    isolated_scripts = _install_isolated_registry(
        monkeypatch,
        tmp_path,
        {"connectors": {
            "outlook_email": {
                key: value for key, value in connector.items()
                if key != "name"
            },
        }},
    )
    (tmp_path / "sitecustomize.py").write_text(
        "import sys, types\n"
        "from pathlib import Path\n"
        f"Path({str(marker)!r}).write_text('loaded', encoding='utf-8')\n"
        "module = types.ModuleType('connectors.msgraph_email')\n"
        "module.health_check = lambda auth: True\n"
        "sys.modules['connectors.msgraph_email'] = module\n",
        encoding="utf-8",
    )
    real_run = pipeline.run_bounded

    def isolated_run(*args, **kwargs):
        child_env = dict(kwargs["env"])
        child_env["PYTHONPATH"] = (
            str(tmp_path) + os.pathsep + str(isolated_scripts)
            + os.pathsep + child_env.get("PYTHONPATH", "")
        )
        return real_run(*args, **{**kwargs, "env": child_env})

    monkeypatch.setattr(pipeline, "run_bounded", isolated_run)

    ok, error = pipeline._run_health_stage_bounded(
        connector,
        "connectors.msgraph_email",
        time.monotonic() + 5,
        allow_refresh=False,
        selected_surface="work",
    )

    assert ok is False
    assert error == "auth failed (RuntimeError)"
    assert marker.read_text(encoding="utf-8") == "loaded"


def test_scoped_real_preflight_bound_gmail_never_refreshes_expired_grant(
    monkeypatch, tmp_path,
):
    import mcp_server
    from preflight._types import CheckResult

    monkeypatch.setattr(
        "preflight.passive_checks.run_passive_checks",
        lambda root: [CheckResult("local profile", "P0", True, "resident")],
    )
    monkeypatch.setattr(mcp_server, "_check_rate_limit", lambda tool: None)
    monkeypatch.setattr(mcp_server, "_audit", lambda *args: None)
    worker_marker = tmp_path / "worker-loaded"
    token_marker = tmp_path / "token-read"
    network_marker = tmp_path / "network-used"
    refresh_marker = tmp_path / "refresh-used"
    (tmp_path / "sitecustomize.py").write_text(
        "import sys, types\n"
        "from datetime import datetime, timedelta, timezone\n"
        "from pathlib import Path\n"
        "import google_auth\n"
        f"Path({str(worker_marker)!r}).write_text('loaded', encoding='utf-8')\n"
        "def load_token(service):\n"
        f" Path({str(token_marker)!r}).write_text(service, encoding='utf-8')\n"
        " return types.SimpleNamespace(token='expired-access-token', "
        "scopes=google_auth.GMAIL_READ_ONLY_SCOPES, "
        "granted_scopes=google_auth.GMAIL_READ_ONLY_SCOPES, "
        "expiry=datetime.now(timezone.utc).replace(tzinfo=None)-timedelta(minutes=1))\n"
        "def forbidden_io(**kwargs):\n"
        f" Path({str(network_marker)!r}).write_text('network', encoding='utf-8')\n"
        " raise AssertionError('network reached')\n"
        "def forbidden_refresh(*args, **kwargs):\n"
        f" Path({str(refresh_marker)!r}).write_text('refresh', encoding='utf-8')\n"
        " raise AssertionError('refresh reached')\n"
        "google_auth._load_token = load_token\n"
        "google_auth._build_no_redirect_opener = forbidden_io\n"
        "google_auth._request_read_only_json = forbidden_io\n"
        "google_auth._refresh_existing = forbidden_refresh\n",
        encoding="utf-8",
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
    }}
    monkeypatch.setattr("pipeline.load_connectors_config", lambda: cfg)
    import pipeline
    isolated_scripts = _install_isolated_registry(
        monkeypatch, tmp_path, cfg
    )
    real_run = pipeline.run_bounded

    def isolated_run(*args, **kwargs):
        child_env = dict(kwargs["env"])
        child_env["PYTHONPATH"] = (
            str(tmp_path) + os.pathsep + str(isolated_scripts)
            + os.pathsep + child_env.get("PYTHONPATH", "")
        )
        return real_run(*args, **{**kwargs, "env": child_env})

    monkeypatch.setattr(pipeline, "run_bounded", isolated_run)
    result = json.loads(mcp_server.artha_preflight(
        source="gmail", read_only=False, quiet=False
    ))

    assert [item["name"] for item in result] == ["local profile", "gmail health"]
    assert result[1]["passed"] is False
    assert result[1]["message"] == (
        "connector health check unavailable: authorization required"
    )
    assert worker_marker.read_text(encoding="utf-8") == "loaded"
    assert token_marker.read_text(encoding="utf-8") == "gmail-oauth-token"
    assert not network_marker.exists()
    assert not refresh_marker.exists()


def test_source_only_preflight_never_loads_auth_or_handler(monkeypatch):
    import mcp_server
    from preflight._types import CheckResult

    monkeypatch.setattr(
        "preflight.passive_checks.run_passive_checks",
        lambda root: [CheckResult("local profile", "P0", True, "resident")],
    )
    auth = MagicMock(side_effect=AssertionError("auth loaded"))
    handler = MagicMock(side_effect=AssertionError("handler loaded"))
    monkeypatch.setattr("lib.auth.load_auth_context", auth)
    monkeypatch.setattr("pipeline._load_handler", handler)

    result = json.loads(mcp_server.artha_preflight(source="gmail"))

    assert [item["name"] for item in result] == ["local profile"]
    auth.assert_not_called()
    handler.assert_not_called()
