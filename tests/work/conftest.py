"""
tests/work/conftest.py — Shared pytest fixtures for Work OS tests.

Patches all external provider availability checks on WorkLoop so that the
test suite does not invoke real CLI tools (background agent, npx, az, outlookctl) that
may be installed on the host machine and could hang or cause side-effects.
"""
from __future__ import annotations

import sys
import tempfile
from pathlib import Path

import pytest
import yaml

# Ensure scripts/ is importable
sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "scripts"))

import foundation

_session_config = tempfile.TemporaryDirectory(prefix="artha-work-config-")
_original_config_dir = foundation._config["CONFIG_DIR"]
foundation._config["CONFIG_DIR"] = Path(_session_config.name)

# These read a fixed path under config/, so the CONFIG_DIR swap does not cover them.
# profile_loader is also read at import time, while test modules are collected.
import profile_loader
from lib import work_connector_router

_original_paths = (profile_loader._PROFILE_PATH, work_connector_router._POLICY_PATH)
profile_loader._PROFILE_PATH = Path(_session_config.name) / "user_profile.yaml"
work_connector_router._POLICY_PATH = Path(_session_config.name) / "work_connector_policy.yaml"


def pytest_unconfigure(config):
    if foundation._config["CONFIG_DIR"] == Path(_session_config.name):
        foundation._config["CONFIG_DIR"] = _original_config_dir
        profile_loader._PROFILE_PATH, work_connector_router._POLICY_PATH = _original_paths
    _session_config.cleanup()


@pytest.fixture(autouse=True)
def work_config_dir(monkeypatch, tmp_path):
    """Keep Work tests away from machine config unless they explicitly replace a path."""
    import pipeline
    import work_bootstrap
    from lib import local_paths
    from work import health, helpers

    config = tmp_path / "work-config"
    config.mkdir()
    domains = (
        "work-summary", "work-decisions", "work-open-items", "work-calendar", "work-comms",
        "work-projects", "work-people", "work-notes", "work-boundary", "work-career",
        "work-performance", "work-sources", "work-project-journeys", "work-org-calendar",
        "work-products", "work-incidents",
    )
    (config / "domain_registry.yaml").write_text(yaml.safe_dump({"domains": {
        domain: {"state_file": f"state/work/{domain}.md" + (".age" if domain == "work-career" else ""),
                 "requires_vault": domain == "work-career", "command_namespace": "work",
                 "requires_connectors": ["workiq_bridge"] if domain == "work-people" else []}
        for domain in domains
    }}), encoding="utf-8")
    (config / "connectors.yaml").write_text("connectors: {}\n", encoding="utf-8")
    (config / "user_profile.yaml").write_text("privacy: {redact_keywords: []}\n", encoding="utf-8")
    monkeypatch.setitem(foundation._config, "CONFIG_DIR", config)
    monkeypatch.setattr(pipeline, "_CONNECTORS_YAML", config / "connectors.yaml")
    monkeypatch.setattr(local_paths, "CONNECTORS_REGISTRY", config / "connectors.yaml")
    monkeypatch.setattr(work_bootstrap, "_CONFIG_DIR", config)
    monkeypatch.setattr(work_bootstrap, "_PROFILE_PATH", config / "user_profile.yaml")
    monkeypatch.setattr(health, "_CONFIG_DIR", config)
    monkeypatch.setattr(helpers, "_CONFIG_DIR", config)
    return config


@pytest.fixture
def background_policies(tmp_path):
    (tmp_path / "state").mkdir(exist_ok=True)
    config = tmp_path / "config"
    (config / "agents").mkdir(parents=True)
    (config / "user_profile.yaml").write_text("privacy: {redact_keywords: []}\n", encoding="utf-8")
    policy = config / "agents/work_refresh_tools.yaml"
    tracked = Path(__file__).resolve().parents[2] / "config/agents/work_refresh_tools.yaml"
    policy.write_bytes(tracked.read_bytes())
    return policy


@pytest.fixture(autouse=True)
def _mock_unconfigured_outlook_mail(monkeypatch):
    from connectors import outlookctl_mail
    from lib import outlook_probe

    monkeypatch.setattr(outlookctl_mail, "_run_outlookctl", lambda *args, **kwargs: {"items": []})
    monkeypatch.setattr(outlook_probe, "hung_outlook", lambda: None)  # never probe the real Outlook


@pytest.fixture(autouse=True)
def _isolate_work_output_paths(monkeypatch, tmp_path):
    """
    Redirect Work OS audit, gate-log and bridge outputs to tmp_path so tests
    never append to the repository's live state/work or state/bridge files.
    Tests that set these paths themselves still take precedence.
    """
    state = tmp_path / "_isolated_state"
    work_dir = state / "work"

    import lib.dq_gate as dq_gate  # noqa: PLC0415
    import lib.ext_agent_audit as ext_agent_audit  # noqa: PLC0415
    import work.reflect as reflect  # noqa: PLC0415
    import work_loop  # noqa: PLC0415

    monkeypatch.setattr(dq_gate, "_GATE_LOG", work_dir / "quality_gate.log")
    monkeypatch.setattr(ext_agent_audit, "_DEFAULT_AUDIT_FILE", work_dir / "work-audit.md")
    monkeypatch.setattr(reflect, "_AUDIT_LOG", work_dir / "work-audit.jsonl")
    monkeypatch.setattr(work_loop, "_AUDIT_FILE", work_dir / "work-audit.md")
    monkeypatch.setattr(work_loop, "_BRIDGE_DIR", state / "bridge")


@pytest.fixture(autouse=True)
def _mock_work_loop_providers(monkeypatch, request):
    """
    Stub out all WorkLoop external provider checks so they return 'unavailable'.

    This prevents real CLI tool invocations (background agent, npx, az, outlookctl) from
    running during the test suite.  Tests that specifically need provider
    availability should override this fixture locally.
    """
    if request.module.__name__.endswith("test_work_publication_producers"):
        return
    try:
        import work_loop  # noqa: PLC0415
    except ImportError:
        return  # Not applicable for non-work-loop tests

    monkeypatch.setattr(work_loop.WorkLoop, "_check_background_agent_available", lambda self: (False, ""))
    monkeypatch.setattr(work_loop.WorkLoop, "_check_workiq_available",   lambda self: False)
    monkeypatch.setattr(work_loop.WorkLoop, "_check_outlook_available",  lambda self: False)
    monkeypatch.setattr(work_loop.WorkLoop, "_check_ado_available",      lambda self: False)
    monkeypatch.setattr(work_loop.WorkLoop, "_check_graph_available",    lambda self: False)
