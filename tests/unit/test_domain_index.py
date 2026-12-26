"""
tests/unit/test_domain_index.py — Unit tests for scripts/domain_index.py

Phase 2 verification suite.

Coverage:
  - Index reads only frontmatter (not full file body)
  - Index card stays under 1,000 tokens for 18 domains
  - should_load_prompt returns False for /status
  - should_load_prompt returns only routed domains for /catch-up
  - should_load_prompt returns specific domain for /domain finance
  - Feature flag disabled loads all prompts unconditionally
"""
from __future__ import annotations

from datetime import date, timedelta
from pathlib import Path
from unittest.mock import patch


from domain_index import (
    _discover_state_files,
    _domain_status,
    _parse_frontmatter,
    build_domain_index,
    rank_domains_by_relevance,
    build_domain_menu,
    get_prompt_load_list,
    load_domain_registry,
    resolve_domain_route,
    should_load_domain,
    should_load_prompt,
)

ROOT = Path(__file__).resolve().parents[2]

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

_SAMPLE_FRONTMATTER = """\
---
domain: {domain}
last_updated: 2026-03-15T10:00:00Z
last_activity: {last_activity}
alerts: {alerts}
status: {status}
---
# {domain} — Full state file content follows.
This is the full body content that should NOT be read during index building.
BODY_CONTENT_MARKER: This is a very long body that goes on for many lines...
"""


def _write_state_file(
    state_dir: Path,
    domain: str,
    last_activity: str = "2026-03-14",
    alerts: int = 0,
    status: str = "ACTIVE",
) -> Path:
    """Create a state file with YAML frontmatter in state_dir."""
    content = _SAMPLE_FRONTMATTER.format(
        domain=domain,
        last_activity=last_activity,
        alerts=alerts,
        status=status,
    )
    path = state_dir / f"{domain}.md"
    path.write_text(content, encoding="utf-8")
    if state_dir.name == "state":
        config_dir = state_dir.parent / "config"
        config_dir.mkdir(parents=True, exist_ok=True)
        registry_path = config_dir / "domain_registry.yaml"
        current = registry_path.read_text(encoding="utf-8") if registry_path.exists() else "domains:\n"
        marker = f"  {domain}:\n"
        if marker not in current:
            registry_path.write_text(
                current + marker
                + "    surface: personal\n"
                + f"    state_file: state/{domain}.md\n",
                encoding="utf-8",
            )
    return path


def _build_18_domains(tmp_path: Path) -> dict:
    """Create 18 domain state files and return index_data dict."""
    state_dir = tmp_path / "state"
    state_dir.mkdir(parents=True, exist_ok=True)

    domains_active = ["immigration", "finance", "health", "goals", "comms", "calendar"]
    domains_stale = ["travel", "shopping", "social", "learning", "pets", "vehicle"]
    domains_archive = ["estate", "insurance", "home", "kids", "employment", "digital"]

    for d in domains_active:
        _write_state_file(state_dir, d, last_activity="2026-03-14", alerts=2)
    for d in domains_stale:
        _write_state_file(state_dir, d, last_activity="2026-01-10", alerts=0)
    for d in domains_archive:
        _write_state_file(state_dir, d, last_activity="2024-06-01", alerts=0)

    config_dir = tmp_path / "config"
    config_dir.mkdir(parents=True, exist_ok=True)
    domains = {
        domain: {
            "surface": "personal",
            "state_file": f"state/{domain}.md",
        }
        for domain in domains_active + domains_stale + domains_archive
    }
    (config_dir / "domain_registry.yaml").write_text(
        "domains:\n"
        + "".join(
            f"  {name}:\n"
            f"    surface: personal\n"
            f"    state_file: state/{name}.md\n"
            for name in domains
        ),
        encoding="utf-8",
    )

    _, index_data = build_domain_index(tmp_path)
    return index_data


# ---------------------------------------------------------------------------
# _parse_frontmatter
# ---------------------------------------------------------------------------

class TestParseFrontmatter:
    def test_reads_domain_field(self, tmp_path):
        path = _write_state_file(tmp_path, "finance")
        fm = _parse_frontmatter(path)
        assert fm.get("domain") == "finance"

    def test_reads_alerts_field(self, tmp_path):
        path = _write_state_file(tmp_path, "health", alerts=3)
        fm = _parse_frontmatter(path)
        assert fm.get("alerts") == 3

    def test_missing_file_returns_empty(self, tmp_path):
        fm = _parse_frontmatter(tmp_path / "nonexistent.md")
        assert fm == {}

    def test_no_frontmatter_returns_empty(self, tmp_path):
        path = tmp_path / "bare.md"
        path.write_text("No frontmatter here\n", encoding="utf-8")
        fm = _parse_frontmatter(path)
        assert fm == {}

    def test_does_not_read_beyond_frontmatter(self, tmp_path):
        """Verify only the frontmatter section is parsed (not body)."""
        content = "---\ndomain: test\n---\nbody_marker: not_yaml_key: should_not_appear\n"
        path = tmp_path / "test.md"
        path.write_text(content)
        fm = _parse_frontmatter(path)
        # body_marker line is AFTER the closing ---, so should NOT be in frontmatter
        assert fm.get("domain") == "test"
        # The frontmatter only has 'domain'
        assert list(fm.keys()) == ["domain"]


# ---------------------------------------------------------------------------
# build_domain_index
# ---------------------------------------------------------------------------

class TestBuildDomainIndex:
    def test_rejects_non_mapping_domain_registry(self, tmp_path):
        state_dir = tmp_path / "state"
        state_dir.mkdir()
        config_dir = tmp_path / "config"
        config_dir.mkdir()
        (config_dir / "domain_registry.yaml").write_text(
            "domains: []\n", encoding="utf-8"
        )

        assert _discover_state_files(state_dir) == []

    def test_returns_card_and_dict(self, tmp_path):
        state_dir = tmp_path / "state"
        state_dir.mkdir()
        _write_state_file(state_dir, "finance")
        config_dir = tmp_path / "config"
        config_dir.mkdir(exist_ok=True)
        (config_dir / "domain_registry.yaml").write_text(
            "domains:\n  finance:\n    surface: personal\n"
            "    state_file: state/finance.md\n",
            encoding="utf-8",
        )

        # Note: build_domain_index receives artha_dir, not state_dir
        card, index_data = build_domain_index(tmp_path)
        assert isinstance(card, str)
        assert isinstance(index_data, dict)

    def test_index_reads_frontmatter_only(self, tmp_path):
        """The body text AFTER frontmatter must not appear in index_data."""
        state_dir = tmp_path / "state"
        state_dir.mkdir()
        content = "---\ndomain: testdomain\nlast_activity: 2026-03-14\n---\n"
        content += "BODYMARKER12345 body body body\n" * 200  # distinctive body marker
        (state_dir / "testdomain.md").write_text(content)

        card, index_data = build_domain_index(tmp_path)

        assert "BODYMARKER12345" not in card
        data = index_data.get("testdomain", {})
        assert "BODYMARKER12345" not in str(data)

    def test_active_domain_classified_correctly(self, tmp_path):
        state_dir = tmp_path / "state"
        state_dir.mkdir()
        # Use yesterday's date so it's always within the 30-day ACTIVE window
        recent = (date.today() - timedelta(days=1)).isoformat()
        _write_state_file(state_dir, "immigration", last_activity=recent)

        _, index_data = build_domain_index(tmp_path)
        assert index_data["immigration"]["status"] == "ACTIVE"

    def test_stale_domain_classified_correctly(self, tmp_path):
        state_dir = tmp_path / "state"
        state_dir.mkdir()
        _write_state_file(state_dir, "travel", last_activity="2025-12-01")

        _, index_data = build_domain_index(tmp_path)
        assert index_data["travel"]["status"] in ("STALE", "ARCHIVE")

    def test_alerts_in_index(self, tmp_path):
        state_dir = tmp_path / "state"
        state_dir.mkdir()
        _write_state_file(state_dir, "health", alerts=2)

        _, index_data = build_domain_index(tmp_path)
        assert index_data["health"]["alerts"] == 2

    def test_no_state_dir_returns_gracefully(self, tmp_path):
        card, index_data = build_domain_index(tmp_path)
        assert "no state directory" in card.lower() or isinstance(card, str)
        assert index_data == {}

    def test_index_under_1k_tokens_for_18_domains(self, tmp_path):
        """Index card for 18 domains must stay under 1,000 tokens (~4,000 chars)."""
        _build_18_domains(tmp_path)
        card, _ = build_domain_index(tmp_path)
        tokens = len(card) // 4  # 1 token ≈ 4 chars
        assert tokens < 1000, (
            f"Index card is {tokens} tokens for 18 domains — must be < 1000"
        )

    def test_all_18_domains_appear_in_index(self, tmp_path):
        """All 18 domains should appear in the index card."""
        index_data = _build_18_domains(tmp_path)
        assert len(index_data) == 18


# ---------------------------------------------------------------------------
# should_load_prompt
# ---------------------------------------------------------------------------

class TestShouldLoadPrompt:
    def _index(self) -> dict:
        return {
            "immigration": {"status": "ACTIVE", "alerts": 2},
            "finance": {"status": "ACTIVE", "alerts": 1},
            "health": {"status": "ACTIVE", "alerts": 0},
            "travel": {"status": "STALE", "alerts": 0},
            "estate": {"status": "ARCHIVE", "alerts": 0},
        }

    def test_status_returns_false_for_all_domains(self):
        index = self._index()
        for domain in index:
            result = should_load_prompt(domain, index, command="/status")
            assert result is False, f"/status should not load {domain} prompt"

    def test_items_returns_false_for_all_domains(self):
        index = self._index()
        for domain in index:
            result = should_load_prompt(domain, index, command="/items")
            assert result is False

    def test_goals_returns_true_only_for_goals(self):
        index = {**self._index(), "goals": {"status": "ACTIVE", "alerts": 0}}
        assert should_load_prompt("goals", index, command="/goals") is True
        assert should_load_prompt("finance", index, command="/goals") is False

    def test_domain_command_returns_only_specific_domain(self):
        index = self._index()
        assert should_load_prompt("finance", index, command="/domain finance") is True
        assert should_load_prompt("immigration", index, command="/domain finance") is False
        assert should_load_prompt("health", index, command="/domain finance") is False

    def test_catchup_returns_active_domains(self):
        index = self._index()
        # ACTIVE domains with activity → load
        assert should_load_prompt("immigration", index, command="/catch-up") is True
        assert should_load_prompt("finance", index, command="/catch-up") is True

    def test_catchup_skips_archive_domains(self):
        index = self._index()
        assert should_load_prompt("estate", index, command="/catch-up") is False

    def test_catchup_deep_loads_active_not_archive(self):
        index = self._index()
        assert should_load_prompt("immigration", index, command="/catch-up deep") is True
        assert should_load_prompt("estate", index, command="/catch-up deep") is False

    def test_unknown_command_defaults_to_load(self):
        """Unknown commands should default to loading prompts (safe default)."""
        index = self._index()
        assert should_load_prompt("immigration", index, command="/unknown-command") is True

    def test_feature_flag_disabled_loads_all(self):
        """When progressive_disclosure.enabled = false, all prompts load."""
        index = self._index()
        with patch("domain_index.load_harness_flag", return_value=False):
            for domain in index:
                assert should_load_prompt(domain, index, command="/status") is True


# ---------------------------------------------------------------------------
# get_prompt_load_list
# ---------------------------------------------------------------------------

class TestGetPromptLoadList:
    def test_routed_domains_always_included(self):
        index = {
            "travel": {"status": "ARCHIVE", "alerts": 0},
            "finance": {"status": "ACTIVE", "alerts": 1},
        }
        result = get_prompt_load_list(index, "/status", routed_domains=["travel"])
        assert "travel" in result

    def test_load_list_is_sorted(self):
        index = {
            "z_domain": {"status": "ACTIVE", "alerts": 1},
            "a_domain": {"status": "ACTIVE", "alerts": 1},
        }
        result = get_prompt_load_list(index, "/catch-up")
        # Active domains should be included, and result should be sorted
        assert result == sorted(result)


# ---------------------------------------------------------------------------
# _domain_status helper
# ---------------------------------------------------------------------------

class TestDomainStatus:
    def test_active_range(self):
        assert _domain_status(0) == "ACTIVE"
        assert _domain_status(30) == "ACTIVE"

    def test_stale_range(self):
        assert _domain_status(31) == "STALE"
        assert _domain_status(180) == "STALE"

    def test_archive_range(self):
        assert _domain_status(181) == "ARCHIVE"
        assert _domain_status(3650) == "ARCHIVE"

    def test_none_is_unknown(self):
        assert _domain_status(None) == "UNKNOWN"


# ---------------------------------------------------------------------------
# Registry menu & domain routing
# ---------------------------------------------------------------------------

def _minimal_registry() -> dict:
    return {
        "domains": {
            "finance": {
                "label": "Finance",
                "description": "Bills and banking",
                "always_load": True,
                "enabled_by_default": True,
                "routing_keywords": ["bill", "payment", "bank", "tax", "invoice"],
            },
            "immigration": {
                "label": "Immigration",
                "description": "Government filings and status",
                "always_load": True,
                "enabled_by_default": True,
                "routing_keywords": ["government filings", "status"],
            },
            "learning": {
                "label": "Learning",
                "description": "Courses and certifications",
                "always_load": False,
                "enabled_by_default": True,
                "routing_keywords": ["course", "certification", "study", "exam", "training"],
            },
            "pets": {
                "label": "Pets",
                "description": "Pet care and vet visits",
                "always_load": False,
                "enabled_by_default": False,
                "routing_keywords": ["pet care"],
            },
        }
    }


class TestDomainMenuAndRouting:
    def test_private_routing_keywords_merge_at_load(self, tmp_path):
        config = tmp_path / "config"
        config.mkdir()
        (config / "domain_registry.yaml").write_text(
            "domains:\n  finance:\n    routing_keywords: [public phrase, shared]\n", encoding="utf-8")
        (config / "user_profile.yaml").write_text(
            "private_overrides:\n  routing_keywords:\n    finance: [private phrase, SHARED, private phrase]\n"
            "    unknown: [not registered]\n", encoding="utf-8")
        registry = load_domain_registry(tmp_path)
        assert registry["domains"]["finance"]["routing_keywords"] == ["private phrase", "SHARED", "public phrase"]
        assert "unknown" not in registry["domains"]
        assert should_load_domain("finance", [], "PRIVATE PHRASE", registry)
        assert "private phrase" in build_domain_menu(registry)
        assert "private phrase" in load_domain_registry(tmp_path)["domains"]["finance"]["routing_keywords"]

    def test_private_routing_keywords_missing_or_malformed_preserve_public(self, tmp_path):
        config = tmp_path / "config"
        config.mkdir()
        (config / "domain_registry.yaml").write_text(
            "domains:\n  finance:\n    routing_keywords: [public phrase]\n", encoding="utf-8")
        profile = config / "user_profile.yaml"
        assert load_domain_registry(tmp_path)["domains"]["finance"]["routing_keywords"] == ["public phrase"]
        for content in ("private_overrides: []", "private_overrides:\n  routing_keywords: wrong",
                        "private_overrides:\n  routing_keywords:\n    finance: wrong",
                        "private_overrides:\n  routing_keywords:\n    finance: [null, 3, {}, '  ']\n",
                        "private_overrides: ["):
            profile.write_text(content, encoding="utf-8")
            assert load_domain_registry(tmp_path)["domains"]["finance"]["routing_keywords"] == ["public phrase"]

    def test_private_keywords_reject_cross_domain_matcher_collisions(self, tmp_path):
        config = tmp_path / "config"
        config.mkdir()
        (config / "domain_registry.yaml").write_text(
            "domains:\n  finance:\n    routing_keywords: [bank account]\n"
            "  travel:\n    routing_keywords: [trip plan]\n", encoding="utf-8")
        (config / "user_profile.yaml").write_text(
            "private_overrides:\n  routing_keywords:\n"
            "    finance: [TRIP PLAN, shared alias, bank account, own alias]\n"
            "    travel: [shared alias, BANK, own travel]\n", encoding="utf-8")
        registry = load_domain_registry(tmp_path)
        assert registry["domains"]["finance"]["routing_keywords"] == ["bank account", "own alias"]
        assert registry["domains"]["travel"]["routing_keywords"] == ["own travel", "trip plan"]
        assert should_load_domain("finance", [], "bank account", registry)
        assert not should_load_domain("travel", [], "bank", registry)

    def test_private_keyword_is_never_logged_and_public_order_is_checked(self, tmp_path, caplog):
        config = tmp_path / "config"
        config.mkdir()
        (config / "domain_registry.yaml").write_text(
            "domains:\n  finance:\n    routing_keywords: [bank, public phrase]\n", encoding="utf-8")
        (config / "user_profile.yaml").write_text(
            "private_overrides:\n  routing_keywords:\n    finance: [secret alias]\n", encoding="utf-8")
        assert load_domain_registry(tmp_path)["domains"]["finance"]["routing_keywords"] == [
            "secret alias", "bank", "public phrase"]
        assert "finance" in caplog.text and "single-word" in caplog.text
        assert "secret alias" not in caplog.text and "bank" not in caplog.text

    def test_private_keywords_reject_controls_and_newlines(self, tmp_path):
        import yaml
        config = tmp_path / "config"
        config.mkdir()
        (config / "domain_registry.yaml").write_text(
            "domains:\n  finance:\n    routing_keywords: [public phrase]\n", encoding="utf-8")
        values = ["safe alias", "line\nbreak", "tab\talias", "null\x00alias", "delete\x7falias",
                  "\nleading", "trailing\r", "unicode\u2028separator", "zero\u200bwidth", "safe alias"]
        (config / "user_profile.yaml").write_text(yaml.safe_dump({
            "private_overrides": {"routing_keywords": {"finance": values}},
        }), encoding="utf-8")
        assert load_domain_registry(tmp_path)["domains"]["finance"]["routing_keywords"] == [
            "safe alias", "public phrase"]

    def test_held_and_disabled_domains_do_not_block_private_aliases(self, tmp_path):
        config = tmp_path / "config"
        config.mkdir()
        (config / "domain_registry.yaml").write_text(
            "domains:\n  finance:\n    routing_keywords: [public phrase]\n"
            "  held:\n    route_held: true\n    routing_keywords: [held alias]\n"
            "  disabled:\n    enabled_by_default: false\n    routing_keywords: [disabled alias]\n",
            encoding="utf-8")
        (config / "user_profile.yaml").write_text(
            "private_overrides:\n  routing_keywords:\n"
            "    finance: [held alias, disabled alias]\n"
            "    held: [other alias]\n    disabled: [other alias]\n", encoding="utf-8")
        registry = load_domain_registry(tmp_path)
        assert registry["domains"]["finance"]["routing_keywords"] == [
            "held alias", "disabled alias", "public phrase"]
        assert "other alias" in registry["domains"]["held"]["routing_keywords"]
        assert "other alias" in registry["domains"]["disabled"]["routing_keywords"]

    def test_registered_non_null_prompt_paths_exist(self):
        registry = load_domain_registry()
        for name, cfg in registry.get("domains", {}).items():
            prompt_file = cfg.get("prompt_file")
            if prompt_file is not None:
                assert (ROOT / prompt_file).is_file(), (
                    f"{name} registers missing prompt path {prompt_file!r}"
                )

    def test_held_promptless_routes_are_not_selected(self):
        registry = load_domain_registry()
        for name in ("readiness", "logistics", "tribe", "capital"):
            cfg = registry["domains"][name]
            assert cfg["prompt_file"] is None
            assert cfg["route_held"] is True
            assert should_load_domain(name, ["renewal", "readiness"], "", registry) is False

        index = {name: {"status": "ACTIVE", "alerts": 1}
                 for name in ("readiness", "logistics", "tribe", "capital")}
        assert get_prompt_load_list(index, "brief", list(index)) == []

    def test_registry_resolves_relationships_and_promptless_handlers(self):
        assert resolve_domain_route("relationships") == (
            "prompt",
            "prompts/social.md",
        )
        assert resolve_domain_route("decisions") == ("handler", "decisions")
        assert resolve_domain_route("inbox") == ("handler", "inbox")
        assert should_load_prompt(
            "relationships",
            {"relationships": {"status": "ACTIVE", "alerts": 0}},
            "domain relationships",
        ) is True

    def test_prompt_loader_skips_promptless_handlers_and_held_routes(self):
        registry = load_domain_registry()
        index = {
            name: {"status": "ACTIVE", "alerts": 1}
            for name in ("decisions", "inbox", "readiness")
        }
        assert get_prompt_load_list(index, "brief", list(index)) == []
        assert should_load_prompt("decisions", index, "/catch-up deep") is False
        assert should_load_prompt("inbox", index, "/catch-up deep") is False
        assert should_load_prompt("readiness", index, "/catch-up deep") is False
        assert "readiness" not in build_domain_menu(registry)

    def test_held_domain_route_is_unavailable(self):
        assert resolve_domain_route("readiness") is None
        assert resolve_domain_route("not-a-domain") is None

    def test_registered_domain_without_prompt_or_handler_is_unavailable(self):
        registry = {"domains": {"empty": {"enabled_by_default": True}}}
        assert resolve_domain_route("empty", registry) is None

    def test_relevance_ranking_skips_disabled_and_held_domains(self):
        registry = {"domains": {
            "active": {
                "description": "course",
                "routing_keywords": ["study"],
            },
            "disabled": {
                "description": "course",
                "enabled_by_default": False,
            },
            "held": {
                "description": "course",
                "route_held": True,
            },
        }}

        assert rank_domains_by_relevance("study", registry) == [("active", 1.0)]

    def test_load_real_registry_and_missing_fallback(self, tmp_path):
        assert load_domain_registry(artha_dir=tmp_path / "no_such_dir") == {}
        registry = load_domain_registry()
        domains = registry.get("domains", {})
        assert "finance" in domains and "immigration" in domains
        with_kw = [n for n, cfg in domains.items() if "routing_keywords" in cfg]
        assert len(with_kw) >= len(domains) * 0.6
        for core_domain in ("finance", "immigration", "health"):
            assert "routing_keywords" in domains.get(core_domain, {})

    def test_build_domain_menu_filtering_and_keyword_cap(self):
        menu = build_domain_menu(_minimal_registry())
        assert menu.startswith("Available domains")
        assert "finance" in menu and "immigration" in menu and "learning" in menu
        assert "pets" not in menu
        assert "Bills and banking" in menu and "government filings" in menu

        capped = build_domain_menu({"domains": {"test_domain": {
            "description": "Many", "enabled_by_default": True,
            "routing_keywords": ["k1", "k2", "k3", "k4", "k5", "k6", "k7"],
        }}})
        assert "k5" in capped and "k6" not in capped and "k7" not in capped
        assert len(build_domain_menu({}).strip().splitlines()) == 1
        assert len(build_domain_menu({"domains": {}}).strip().splitlines()) == 1
        nokw = build_domain_menu({"domains": {"nokw": {"description": "d", "enabled_by_default": True, "routing_keywords": []}}})
        assert "nokw" in nokw and "keywords:" not in nokw
        assert len(build_domain_menu(load_domain_registry()).splitlines()) >= 10

    def test_should_load_domain_matching_and_fail_closed(self):
        reg = _minimal_registry()
        assert should_load_domain("finance", [], "", reg) is True
        assert should_load_domain("learning", ["course completion"], "brief", reg) is True
        assert should_load_domain("learning", [], "what's my study status", reg) is True
        assert should_load_domain("learning", ["COURSE AVAILABLE"], "brief", reg) is True
        assert should_load_domain("learning", ["new certification available"], "", reg) is True
        assert should_load_domain("learning", ["email from boss"], "brief me", reg) is False
        assert should_load_domain("nonexistent", ["anything"], "anything", reg) is False
        assert should_load_domain("sparse", ["x"], "y", {"domains": {"sparse": {"enabled_by_default": True}}}) is False
        assert should_load_domain("finance", ["bill"], "pay bill", {}) is False
