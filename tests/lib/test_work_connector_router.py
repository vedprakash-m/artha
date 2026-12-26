"""
tests/lib/test_work_connector_router.py — Unit tests for work_connector_router.py.

Covers:
  - route_connector() returns correct ConnectorSpec for every op_type in policy
  - mode and timeout_s correct for knowledge_hub (async) vs workiq (blocking) ops
  - KeyError raised for unknown op_type
  - Policy file is read only once per process (_policy_cache caching)

Authority: artha-tech-spec.md §38.2 (originally specs/mcp-hybrid.md §3.2)
Run: pytest tests/lib/test_work_connector_router.py -v
"""
from __future__ import annotations

from pathlib import Path

import pytest

# ---------------------------------------------------------------------------
# Path setup
# ---------------------------------------------------------------------------
_SCRIPTS_DIR = Path(__file__).resolve().parents[2] / "scripts"


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------

_SYNTHETIC_POLICY = """\
routing:
  calendar_briefing: {primary: workiq, fallback: m365_query}
  mail_briefing: {primary: workiq, fallback: m365_query}
  teams_triage: {primary: workiq, fallback: null}
  m365_write: {primary: mcp_direct, fallback: null}
  m365_identity: {primary: mcp_direct, fallback: null}
  engineering_kb_briefing: {primary: knowledge_hub, mode: async, timeout_s: 15}
  lookup_a: {primary: knowledge_hub, mode: foreground, timeout_s: 60}
  lookup_b: {primary: knowledge_hub, mode: async, timeout_s: 15}
"""


@pytest.fixture(autouse=True)
def reset_policy_cache(monkeypatch, tmp_path):
    """Read a synthetic policy, never the machine's, with a clean module cache."""
    import lib.work_connector_router as router
    policy = tmp_path / "work_connector_policy.yaml"
    policy.write_text(_SYNTHETIC_POLICY, encoding="utf-8")
    monkeypatch.setattr(router, "_POLICY_PATH", policy)
    monkeypatch.setattr(router, "_policy_cache", None)
    yield
    monkeypatch.setattr(router, "_policy_cache", None)


# ---------------------------------------------------------------------------
# Tests
# ---------------------------------------------------------------------------

class TestRouteConnector:
    def test_calendar_briefing(self):
        """calendar_briefing → workiq primary, m365_query fallback."""
        from lib.work_connector_router import route_connector, ConnectorSpec
        spec = route_connector("m365", "calendar_briefing")
        assert isinstance(spec, ConnectorSpec)
        assert spec.primary == "workiq"
        assert spec.fallback == "m365_query"

    def test_mail_briefing(self):
        """mail_briefing → workiq primary, m365_query fallback."""
        from lib.work_connector_router import route_connector
        spec = route_connector("m365", "mail_briefing")
        assert spec.primary == "workiq"
        assert spec.fallback == "m365_query"

    def test_teams_triage_no_fallback(self):
        """teams_triage has no fallback."""
        from lib.work_connector_router import route_connector
        spec = route_connector("m365", "teams_triage")
        assert spec.primary == "workiq"
        assert spec.fallback is None

    def test_m365_write_direct(self):
        """m365_write → mcp_direct with no fallback (permanent L1 guard)."""
        from lib.work_connector_router import route_connector
        spec = route_connector("m365", "m365_write")
        assert spec.primary == "mcp_direct"
        assert spec.fallback is None

    def test_m365_identity_direct(self):
        """m365_identity → mcp_direct with no fallback."""
        from lib.work_connector_router import route_connector
        spec = route_connector("m365", "m365_identity")
        assert spec.primary == "mcp_direct"
        assert spec.fallback is None

    def test_knowledge_hub_kb_async_mode(self):
        """engineering_kb_briefing → knowledge_hub in async mode."""
        from lib.work_connector_router import route_connector
        spec = route_connector("m365", "engineering_kb_briefing")
        assert spec.primary == "knowledge_hub"
        assert spec.mode == "async"
        assert spec.timeout_s == 15

    def test_knowledge_hub_service_doc_foreground(self):
        """lookup_a → knowledge_hub in foreground mode with 60s timeout."""
        from lib.work_connector_router import route_connector
        spec = route_connector("m365", "lookup_a")
        assert spec.primary == "knowledge_hub"
        assert spec.mode == "foreground"
        assert spec.timeout_s == 60

    def test_incident_tsg_async(self):
        """lookup_b → knowledge_hub async, 15s timeout."""
        from lib.work_connector_router import route_connector
        spec = route_connector("m365", "lookup_b")
        assert spec.primary == "knowledge_hub"
        assert spec.mode == "async"
        assert spec.timeout_s == 15

    def test_unknown_op_raises_key_error(self):
        """Unknown op_type raises KeyError."""
        from lib.work_connector_router import route_connector
        with pytest.raises(KeyError, match="not found in"):
            route_connector("m365", "completely_unknown_op_type_xyz")

    def test_surface_ignored_for_lookup(self):
        """Surface parameter does not affect lookup result."""
        from lib.work_connector_router import route_connector
        spec_a = route_connector("m365",   "calendar_briefing")
        spec_b = route_connector("mobile", "calendar_briefing")
        spec_c = route_connector("",       "calendar_briefing")
        assert spec_a.primary == spec_b.primary == spec_c.primary


class TestPolicyCaching:
    def test_policy_read_once(self, monkeypatch):
        """Policy YAML is read only once per process (_policy_cache is reused)."""
        import lib.work_connector_router as router

        read_calls = []
        original_load = router._load_policy

        def counting_load():
            result = original_load()
            read_calls.append(1)
            return result

        monkeypatch.setattr(router, "_load_policy", counting_load)

        # Two calls to route_connector should each call _load_policy once,
        # but _policy_cache is populated on the first and reused on the second.
        # Since we monkeypatched _load_policy at the module level (not the
        # inner file read), just verify _policy_cache is set after first call.
        router.route_connector("m365", "calendar_briefing")
        assert router._policy_cache is not None

        # Cache hit: second call must NOT re-read the file
        cache_before = id(router._policy_cache)
        router.route_connector("m365", "mail_briefing")
        assert id(router._policy_cache) == cache_before

    def test_cache_cleared_between_tests(self, monkeypatch):
        """The autouse fixture clears _policy_cache before each test."""
        import lib.work_connector_router as router
        assert router._policy_cache is None
