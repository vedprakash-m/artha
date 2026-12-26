"""Background agent discovery uses the configured executable and tier."""

import subprocess
from types import SimpleNamespace

import pytest

import work_loop
from work_loop import WorkLoop

_CHECK_BACKGROUND_AGENT = WorkLoop._check_background_agent_available


@pytest.fixture(autouse=True)
def synthetic_command(monkeypatch):
    monkeypatch.setattr(work_loop, "_BACKGROUND_AGENT_COMMAND", ("sample-agent",))


def _probe(monkeypatch, output=b"workiq ado sample-provider"):
    calls = []
    def run(command, **kwargs):
        calls.append((command, kwargs))
        return SimpleNamespace(returncode=0, stdout=output)
    monkeypatch.setattr(subprocess, "run", run)
    return calls


def test_discovery_default_is_twenty_seconds(monkeypatch):
    from lib import config_loader
    monkeypatch.setattr(config_loader, "load_config", lambda name, *a, **k: {})
    calls = _probe(monkeypatch)
    assert _CHECK_BACKGROUND_AGENT(WorkLoop()) == (True, "artha-work-enterprise")
    assert calls[1][0] == ["sample-agent", "mcp", "list"]
    assert calls[1][1]["timeout"] == 20


@pytest.mark.parametrize(("configured", "expected"), [(12, 12), (4, 5), (80, 60)])
def test_discovery_timeout_is_configurable_and_bounded(monkeypatch, configured, expected):
    from lib import config_loader
    monkeypatch.setattr(config_loader, "load_config", lambda name, *a, **k: {
        "work": {"refresh": {"background_agent_discovery_timeout_sec": configured}},
    })
    calls = _probe(monkeypatch)
    _CHECK_BACKGROUND_AGENT(WorkLoop())
    assert calls[1][1]["timeout"] == expected


def test_discovery_uses_remaining_shared_deadline(monkeypatch):
    from lib import config_loader
    monkeypatch.setattr(config_loader, "load_config", lambda name, *a, **k: {})
    monkeypatch.setattr(work_loop.time, "monotonic", lambda: 100.0)
    calls = _probe(monkeypatch)
    loop = WorkLoop()
    loop._fetch_deadline = 108.0
    _CHECK_BACKGROUND_AGENT(loop)
    assert calls[1][1]["timeout"] == 8


def test_refresh_preflight_starts_shared_deadline(monkeypatch):
    from work_loop import LoopMode
    monkeypatch.setattr(work_loop.time, "monotonic", lambda: 100.0)
    loop = WorkLoop(mode=LoopMode.REFRESH, provider_timeout_sec=12)
    for name in ("_check_background_agent_available", "_check_workiq_available", "_check_outlook_available",
                 "_check_graph_available", "_check_ado_available", "_check_kusto_available",
                 "_check_m365_mcp_available", "_check_knowledge_hub_available"):
        monkeypatch.setattr(loop, name, lambda n=name: (False, "") if n == "_check_background_agent_available" else False)
    loop._stage_preflight()
    assert loop._fetch_deadline == 112.0


def test_expired_shared_deadline_skips_mcp_with_named_failure(monkeypatch, caplog):
    from lib import config_loader
    monkeypatch.setattr(config_loader, "load_config", lambda name, *a, **k: {})
    monkeypatch.setattr(work_loop.time, "monotonic", lambda: 100.0)
    calls = _probe(monkeypatch)
    loop = WorkLoop()
    loop._fetch_deadline = 100.0
    assert _CHECK_BACKGROUND_AGENT(loop) == (True, "artha-work")
    assert len(calls) == 1
    assert "background_agent_mcp_list_failed" in caplog.text and "deadline" in caplog.text


def test_mcp_timeout_is_named_and_keeps_baseline_tier(monkeypatch, caplog):
    from lib import config_loader
    monkeypatch.setattr(config_loader, "load_config", lambda name, *a, **k: {})
    def run(command, **kwargs):
        if command[-1] == "list":
            raise subprocess.TimeoutExpired(command, kwargs["timeout"])
        return SimpleNamespace(returncode=0, stdout=b"")
    monkeypatch.setattr(subprocess, "run", run)
    assert _CHECK_BACKGROUND_AGENT(WorkLoop()) == (True, "artha-work")
    assert "background_agent_mcp_list_failed" in caplog.text and "timeout" in caplog.text


def test_no_command_keeps_direct_providers(monkeypatch):
    from lib import config_loader
    monkeypatch.setattr(work_loop, "_BACKGROUND_AGENT_COMMAND", ())
    monkeypatch.setattr(config_loader, "load_config", lambda name, *a, **k: {})
    monkeypatch.setattr(subprocess, "run", lambda *a, **k: pytest.fail("unconfigured command ran"))
    assert _CHECK_BACKGROUND_AGENT(WorkLoop()) == (False, "")


def test_configured_agent_requires_its_provider(monkeypatch):
    from lib import config_loader
    monkeypatch.setattr(config_loader, "load_config", lambda name, *a, **k: {
        "private_overrides": {"work_background_agent": {
            "agent": "sample-agent-profile", "probe_provider": "sample-provider",
        }},
    })
    _probe(monkeypatch)
    assert _CHECK_BACKGROUND_AGENT(WorkLoop()) == (True, "sample-agent-profile")
    _probe(monkeypatch, b"ado")
    assert _CHECK_BACKGROUND_AGENT(WorkLoop()) == (True, "artha-work-enterprise")
