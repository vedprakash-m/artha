"""Owner-specific values come from the git-ignored profile; tracked code ships generic defaults."""
from __future__ import annotations

import re
import sys
from datetime import date, timedelta
from functools import lru_cache
from pathlib import Path
from types import ModuleType
from unittest.mock import MagicMock

import pytest
import yaml

import import_transactions as it  # noqa: E402
from lib.private_overrides import private_override  # noqa: E402


def _profile(tmp_path, text):
    (tmp_path / "user_profile.yaml").write_text(text)
    return str(tmp_path)


def test_override_read_and_default(tmp_path):
    cfg = _profile(tmp_path, "private_overrides:\n  teams_ai_channels: [Channel One]\n")
    assert private_override("teams_ai_channels", [], cfg) == ["Channel One"]
    assert private_override("missing", ["x"], cfg) == ["x"]
    empty = tmp_path / "empty"
    empty.mkdir()
    assert private_override("teams_ai_channels", [], str(empty)) == []


def test_override_default_when_profile_missing_or_malformed(tmp_path):
    empty = tmp_path / "empty"
    empty.mkdir()
    assert private_override("k", "d", str(empty)) == "d"
    bad = tmp_path / "bad"
    bad.mkdir()
    cfg = _profile(bad, "private_overrides: not-a-mapping\n")
    assert private_override("k", "d", cfg) == "d"


def test_local_incident_tracker_name_extends_the_generic_pattern(tmp_path, monkeypatch):
    from lib import config_loader, context_guard, private_overrides, prompt_composer

    cfg = _profile(tmp_path, "private_overrides:\n  incident_tracker_names: [Tracker.A]\n")
    monkeypatch.setattr(config_loader, "get_config", lambda: {"CONFIG_DIR": cfg})
    pattern = re.compile(private_overrides.incident_pattern(), re.IGNORECASE)
    assert all(pattern.fullmatch(name) for name in ("incident", "INC", "tracker.a"))
    assert not pattern.fullmatch("trackerxa")
    assert context_guard.classify_context("see Tracker.A-123456").tier == context_guard.ContextTier.SCOPED
    assert context_guard.classify_context("see TrackerXA-123456").tier == context_guard.ContextTier.PUBLIC
    assert prompt_composer._fragment_priority("see Tracker.A-123456", None) == prompt_composer._PRIORITY_HIGH
    assert prompt_composer._fragment_priority("see TrackerXA-123456", None) != prompt_composer._PRIORITY_HIGH


@pytest.mark.parametrize("override", [None, "not-a-list", [], ["", "  ", None, 7]])
def test_missing_or_malformed_override_does_not_weaken_guards(monkeypatch, override):
    from lib import context_guard, private_overrides

    monkeypatch.setattr(private_overrides, "private_override",
                        lambda key, default=None, config_dir=None: default if override is None else override)
    assert private_overrides.incident_tracker_names() == []
    pattern = re.compile(rf"\b(?:{private_overrides.incident_pattern()})-?\d{{6,}}\b", re.IGNORECASE)
    assert pattern.search("see INC-123456")
    assert not pattern.search("order 123456")
    scrub_result = context_guard.ScrubResult
    assert context_guard.classify_context("see INC-123456").tier == context_guard.ContextTier.SCOPED
    assert isinstance(context_guard.ContextScrubber().scrub("hello"), scrub_result)


@pytest.mark.parametrize("overrides,prefix,annotation", [
    ({}, "Milestone", "TEAM LEAD"),
    ({"kb_program_milestone_prefix": "Workshop", "kb_person_tree_annotations": ["BIKE LEAD"]},
     "Workshop", "BIKE LEAD"),
])
def test_kb_bootstrap_parses_default_and_configured_labels(tmp_path, monkeypatch, overrides, prefix, annotation):
    import runpy

    from lib import config_loader

    cfg = _profile(tmp_path, yaml.safe_dump({"private_overrides": overrides}))
    monkeypatch.setattr(config_loader, "get_config", lambda: {"CONFIG_DIR": cfg})
    monkeypatch.chdir(Path(__file__).resolve().parents[2])
    kb = runpy.run_path("scripts/kb_bootstrap.py")

    people = tmp_path / "people.md"
    people.write_text(f"```\n└─ Sam Example — Volunteer — {annotation}\n```\n", encoding="utf-8")
    extractor = kb["PeopleExtractor"](people)
    extractor.run()
    assert [(row["name"], row["role"]) for row in extractor.rows] == [("Sam Example", "Volunteer")]

    programme = tmp_path / "programme.md"
    programme.write_text(f"### {prefix} P2 — Wheel inspection\n**Status:** Ready\n", encoding="utf-8")
    extractor = kb["ProgramStructureExtractor"](programme)
    extractor.run()
    assert [(row["id"], row["name"]) for row in extractor.rows] == [
        (f"program-{prefix.lower()}-p2", f"Program {prefix} P2 — Wheel inspection"),
    ]


@pytest.mark.parametrize("error", [ImportError, OSError, RuntimeError, ValueError])
def test_override_loader_failure_keeps_default(monkeypatch, error):
    from lib import config_loader

    def unavailable(*_args, **_kwargs):
        raise error("synthetic config failure")

    monkeypatch.setattr(config_loader, "load_config", unavailable)
    assert private_override("k", "d") == "d"


def test_account_tag_uses_profile_and_defaults_to_zeros(tmp_path):
    cfg = _profile(tmp_path, "private_overrides:\n  account_last4:\n    card_1: '1234'\n")
    assert it._account_tag("card_1", cfg) == "1234"
    assert it._account_tag("card_2", cfg) == "0000"


def test_account_aliases_and_owners_are_private(tmp_path):
    cfg = _profile(tmp_path, "family:\n  spouse:\n    name: Sam Example\nprivate_overrides:\n  account_last4:\n    card_1: '1234'\n  account_aliases:\n    example_card: card_1\n  account_owners:\n    debit_1: spouse\n")
    assert it._last4_from_filename("example_card.xls", cfg) == "1234"
    assert it._account_owner("debit_1", cfg) == "Sam"
    assert it._account_owner("other", cfg) == "Owner"


def test_merchants_from_profile_are_prioritized(tmp_path):
    cfg = _profile(tmp_path, "private_overrides:\n  merchant_categories:\n    groceries: [Example Market]\n")
    assert it.categorize("Example Market", "", config_dir=cfg) == "groceries"
    assert it.categorize("Unknown Store", "", config_dir=cfg) == "other"


def test_home_device_globs_and_camera_prefix_are_private(monkeypatch):
    from skills import home_device_monitor as monitor
    from skills import home_intelligence as home
    values = {"appliance_supply_entity_globs": ["sensor.example_appliance_supply*"], "appliance_temperature_entity_globs": ["sensor.example_appliance_temp*"],
              "temperature_entity_globs": ["sensor.example_room_*"], "motion_prefix": "binary_sensor.example_"}
    monkeypatch.setattr(monitor, "private_override", lambda key, default=None: values.get(key, default))
    monkeypatch.setattr(home, "private_override", lambda key, default=None: values.get(key, default))
    monkeypatch.setattr(home, "_CAMERA_MOTION_PREFIX", "binary_sensor.example_")
    monkeypatch.setattr(home, "ALL_CAMERAS", {"front_door"})
    assert monitor._matches("sensor.example_appliance_supply", "appliance_supply_entity_globs", [])
    assert not monitor._matches("sensor.unknown", "appliance_supply_entity_globs", [])
    assert home._sensor_match("sensor.example_room_temperature", "temperature_entity_globs", [])
    assert home._extract_camera_name("binary_sensor.example_front_door_motion") == "front_door"
    monkeypatch.setattr(monitor, "private_override", lambda key, default=None: default)
    monkeypatch.setattr(home, "private_override", lambda key, default=None: default)
    assert not monitor._matches("sensor.example_appliance_supply", "appliance_supply_entity_globs", [])
    assert not monitor._matches("sensor.example_appliance_temperature", "appliance_temperature_entity_globs", [])
    assert not home._sensor_match("sensor.example_room_temperature", "temperature_entity_globs", [])


def test_visa_category_and_country_default_to_unconfigured(tmp_path, monkeypatch):
    from skills import visa_bulletin
    from lib import private_overrides
    cfg = _profile(tmp_path, "private_overrides:\n  visa_category: EX-A\n  visa_country: Sample Country\n")
    monkeypatch.setattr(private_overrides, "private_override", lambda key, default=None, config_dir=None: private_override(key, default, cfg))
    skill = visa_bulletin.get_skill(tmp_path)
    assert (skill.preference_category, skill.country) == ("EX-A", "Sample Country")
    empty = tmp_path / "empty"
    empty.mkdir()
    monkeypatch.setattr(private_overrides, "private_override", lambda key, default=None, config_dir=None: default)
    skill = visa_bulletin.get_skill(empty)
    assert (skill.preference_category, skill.country) == ("", "")


def test_voice_profile_override_and_neutral_default(monkeypatch):
    import pr_manager
    from lib import private_overrides
    monkeypatch.setattr(private_overrides, "private_override", lambda key, default=None, config_dir=None: {"linkedin": {"tone": "synthetic"}} if key == "voice_profile" else default)
    assert pr_manager._voice_profile_for_platform("linkedin") == {"tone": "synthetic"}
    monkeypatch.setattr(private_overrides, "private_override", lambda key, default=None, config_dir=None: default)
    assert "[current title] at [company]" in pr_manager._voice_profile_for_platform("linkedin")["credibility_pillars"]


def test_fitness_goal_name_and_deadline_are_private(tmp_path):
    from skills import fitness_coach
    config = tmp_path / "config"
    config.mkdir()
    _profile(config, "private_overrides:\n  fitness_goal_name: Example Goal\n"
             "  fitness_goal_deadline: Sample session\n  fitness_goal_metrics:\n"
             "  - id: activity-1\n    metric: '{current:.1f} {unit}'\n    unit: sessions\n")
    state = tmp_path / "state"
    state.mkdir()
    (state / "goals.md").write_text("---\ngoals:\n- id: activity-1\n  current_value: 2\n---\n")
    assert fitness_coach.FitnessCoachSkill(tmp_path).goal_progress_line() == (
        "Example Goal: 2.0 sessions (goal: Sample session)"
    )


def test_fitness_progress_uses_goal_metadata_without_profile(tmp_path):
    from skills.fitness_coach import FitnessCoachSkill

    state = tmp_path / "state"
    state.mkdir()
    (state / "goals.md").write_text(
        "---\ngoals:\n- id: activity-1\n  title: Group training\n  tags: [fitness]\n"
        "  metric: {current: 2, target: 5, unit: sessions}\n"
        "- id: unrelated\n  title: Reading\n  metric: {current: 4, target: 10, unit: books}\n---\n"
    )
    assert FitnessCoachSkill(tmp_path).goal_progress_line() == "Fitness progress: Group training: 2/5 sessions"


def test_career_portals_override_is_private(tmp_path, monkeypatch):
    from skills import portal_scanner
    from lib import private_overrides
    cfg = _profile(tmp_path, "private_overrides:\n  career_portals:\n    - company: Portal A\n      enabled: true\n")
    monkeypatch.setattr(private_overrides, "private_override", lambda key, default=None, config_dir=None: private_override(key, default, cfg))
    assert portal_scanner.PortalScanner()._load_portals_config() == [{"company": "Portal A", "enabled": True}]


def test_ado_owner_field_default_and_override(monkeypatch):
    from connectors import ado_workitems
    from lib import private_overrides
    monkeypatch.setattr(private_overrides, "private_override", lambda key, default=None, config_dir=None: default)
    assert ado_workitems._owner_fields() == []
    monkeypatch.setattr(private_overrides, "private_override", lambda key, default=None, config_dir=None: "Placeholder.Owner" if key == "ado_owner_field" else default)
    assert ado_workitems._owner_fields() == ["Placeholder.Owner"]


def test_email_senders_and_agent_keywords_are_private(monkeypatch):
    import email_classifier
    from lib import private_overrides
    monkeypatch.setattr(private_overrides, "private_override", lambda key, default=None, config_dir=None: {"email_sender_domains": ["example.com"], "agent_domain_keywords": {"deployment": ["example-tool"]}}.get(key, default))
    assert "example.com" in email_classifier._load_custom_whitelist()
    from lib import agent_router
    from types import SimpleNamespace
    assert agent_router._query_in_agent_domain("example-tool", SimpleNamespace(routing=SimpleNamespace(domains=["deployment"])))


@pytest.mark.parametrize("overrides", [
    {},
    {"cultural_keywords": [], "tradition_keywords": [], "content_audience_notes": ""},
    {"tradition_keywords": "sample observance"},
    {"tradition_keywords": 42},
    {
        "cultural_keywords": ["PRIVATE_TOKEN_A"],
        "tradition_keywords": ["sample observance"],
        "content_audience_notes": "LinkedIn: Example Corp alumni.",
    },
])
def test_content_personalization_defaults_and_overrides(tmp_path, overrides):
    import yaml

    from scripts.pr_stage import personalizer

    cfg = _profile(tmp_path, yaml.safe_dump({"private_overrides": overrides}))
    context = personalizer.AssembledContext()
    if overrides.get("cultural_keywords"):
        assert personalizer._cultural_keywords(cfg) == {"PRIVATE_TOKEN_A"}
        assert personalizer._has_personal_element("PRIVATE_TOKEN_A and technology", context, cfg)
        assert personalizer._has_personal_element("Sample observance today", context, cfg)
        assert not personalizer._has_personal_element("Festival today", context, cfg)
    else:
        assert {"family tradition", "community tradition", "folk music", "local customs"} <= personalizer._cultural_keywords(cfg)
        assert personalizer._has_personal_element("Community tradition and technology", context, cfg)
        assert personalizer._has_personal_element("Festival today", context, cfg)
        assert personalizer._has_personal_element("A ceremony in our community", context, cfg)
        assert not personalizer._has_personal_element("A customer joined our team today", context, cfg)
        assert not personalizer._has_personal_element("Sample observance today", context, cfg)
    drafts = personalizer.DraftPersonalizer(tmp_path / "state", None, config_dir=tmp_path)
    assert drafts._load_audience_notes() == (
        overrides.get("content_audience_notes")
        or "LinkedIn: professional network. Facebook: personal network. Instagram: followers."
    )


def test_property_tax_due_pattern_default_and_override(tmp_path, monkeypatch):
    from scripts.skills.property_tax import PropertyTaxSkill
    _skill_profile(tmp_path, monkeypatch)
    assert PropertyTaxSkill("1").parse("January 1, 2000")["next_due_date"] is None
    assert PropertyTaxSkill("1").parse("Due Date: January 1, 2000")["next_due_date"] == "January 1, 2000"
    _skill_profile(tmp_path, monkeypatch, {"property_tax_due_pattern": r"Example \d+"})
    assert PropertyTaxSkill("1").parse("Due: Example 12")["next_due_date"] == "Example 12"


@pytest.mark.parametrize("key", [
    "indoor_cameras", "front_cameras", "back_side_cameras", "garage_cameras", "suppressed_cameras",
    "critical_devices", "monitored_devices", "merchant_categories", "account_aliases", "account_last4",
    "account_owners", "transaction_parsers", "employer_terms", "fitness_goal_name", "fitness_goal_deadline",
    "visa_category", "visa_country", "voice_profile", "voice_profile_display", "career_portals",
    "motion_prefix", "temperature_entity_globs", "appliance_supply_entity_globs", "appliance_temperature_entity_globs",
    "email_sender_domains", "agent_domain_keywords", "ado_owner_field", "cultural_keywords",
    "property_tax_due_pattern", "newsletter_team",
])
def test_each_private_key_roundtrips_and_has_safe_default(tmp_path, key):
    cfg = _profile(tmp_path, f"private_overrides:\n  {key}: synthetic\n")
    assert private_override(key, "neutral", cfg) == "synthetic"
    empty = tmp_path / "empty"
    empty.mkdir()
    assert private_override(key, "neutral", str(empty)) == "neutral"


@pytest.mark.parametrize("mapping", [None, {}, {"entry": ["example_entry"], "suppressed": ["example_quiet"]}])
def test_camera_zone_map_preserves_legacy_suppression(tmp_path, mapping):
    import yaml
    from scripts.skills import home_intelligence

    overrides = {"front_cameras": ["example_old"], "suppressed_cameras": ["example_old_quiet"]}
    if mapping is not None:
        overrides["camera_zones"] = mapping
    config = _profile(tmp_path, yaml.safe_dump({"private_overrides": overrides}))
    zones = home_intelligence._camera_zones(config)
    assert zones["entry"] == ({"example_entry"} if mapping else {"example_old"})
    assert zones["suppressed"] == (
        {"example_old_quiet", "example_quiet"} if mapping else {"example_old_quiet"}
    )


def test_owner_label_from_profile_and_fallback(tmp_path):
    cfg = _profile(tmp_path, "family:\n  primary_user:\n    name: Alex Example\n")
    assert it._owner_label(cfg) == "Alex"
    empty = tmp_path / "e"
    empty.mkdir()
    assert it._owner_label(str(empty)) == "Owner"

def _home(tmp_path, label, profile):
    (tmp_path / "state").mkdir()
    (tmp_path / "config").mkdir()
    (tmp_path / "state" / "home.md").write_text(f"{label}: 123-456-789\n")
    (tmp_path / "config" / "user_profile.yaml").write_text(profile)


def test_property_tax_extra_label_from_profile(tmp_path):
    from scripts.skills.property_tax import get_skill

    _home(tmp_path, "Tax account", "private_overrides:\n  property_tax_account_label: Tax account\n")
    assert get_skill(tmp_path).parcel_id == "123456789"


def test_property_tax_default_labels_still_work_and_unknown_label_ignored(tmp_path):
    from scripts.skills.property_tax import get_skill

    _home(tmp_path, "Parcel ID", "private_overrides: {}\n")
    assert get_skill(tmp_path).parcel_id == "123456789"
    other = tmp_path / "o"
    other.mkdir()
    _home(other, "Tax account", "private_overrides: {}\n")
    assert get_skill(other).parcel_id == ""


def _skill_profile(tmp_path, monkeypatch, values=None):
    from lib import config_loader
    from profile_loader import reload_profile
    import profile_loader

    cfg = tmp_path / "config"
    cfg.mkdir(exist_ok=True)
    profile = {
        "location": {"lat": 1.0, "lon": 2.0},
        "family": {"primary_user": {"emails": {"gmail": "alex@example.com"}}},
    }
    if values is not None:
        profile["private_overrides"] = values
    (cfg / "user_profile.yaml").write_text(yaml.safe_dump(profile), encoding="utf-8")
    monkeypatch.setattr(config_loader, "get_config", lambda: {"CONFIG_DIR": str(cfg)})
    monkeypatch.setattr(profile_loader, "_PROFILE_PATH", cfg / "user_profile.yaml")
    monkeypatch.setattr(profile_loader, "load_profile", lru_cache(maxsize=1)(profile_loader.load_profile.__wrapped__))
    reload_profile()
    return cfg


@pytest.mark.parametrize("values, expected", [
    (None, ["critical", "critical", "urgent", "urgent", "standard", "standard", "ok"]),
    ({}, ["critical", "critical", "urgent", "urgent", "standard", "standard", "ok"]),
    ({"passport_expiry_thresholds": {}}, ["critical", "critical", "urgent", "urgent", "standard", "standard", "ok"]),
    ({"passport_expiry_thresholds": {"critical": "", "urgent": "", "standard": ""}}, ["critical", "critical", "urgent", "urgent", "standard", "standard", "ok"]),
    ({"passport_expiry_thresholds": {"critical": 60, "urgent": 90, "standard": 180}}, ["critical", "critical", "critical", "critical", "urgent", "urgent", "standard"]),
])
def test_passport_advance_warning_boundaries(tmp_path, monkeypatch, values, expected):
    from skills.passport_expiry import PassportExpirySkill

    _skill_profile(tmp_path, monkeypatch, values)
    skill = PassportExpirySkill(tmp_path)
    for days, level in zip([0, 30, 31, 60, 61, 90, 91], expected):
        expiry = (date.today() + timedelta(days=days)).isoformat()
        result = skill.parse(f"passport_expiry: {expiry}\npassport_holder: Alex Example\n")
        assert result["passports"][0]["alert_level"] == level


@pytest.mark.parametrize("values", [None, {}, {"career_archetypes": [], "career_title_matcher": {}}])
def test_portal_unconfigured_titles_match_generically(tmp_path, monkeypatch, values):
    from skills import portal_scanner

    _skill_profile(tmp_path, monkeypatch, values)
    monkeypatch.setattr(portal_scanner, "_STATE_FILE", tmp_path / "missing.md")
    skill = portal_scanner.PortalScanner(tmp_path)
    assert skill._load_archetypes() == []
    assert portal_scanner._title_matches("Software Engineer", skill._load_archetypes())
    assert portal_scanner._title_matches("Nurse", skill._load_archetypes())
    assert not portal_scanner._title_matches(" ", skill._load_archetypes())


def test_portal_explicit_archetypes_and_two_part_matcher(tmp_path, monkeypatch):
    from skills import portal_scanner

    values = {
        "career_archetypes": [{"keywords": ["sample role"]}],
        "career_title_matcher": {
            "seniority": ["sample lead", "sample level"],
            "topics": ["sample field", "sample domain"],
        },
    }
    _skill_profile(tmp_path, monkeypatch, values)
    monkeypatch.setattr(portal_scanner, "_STATE_FILE", tmp_path / "missing.md")
    skill = portal_scanner.PortalScanner(tmp_path)
    keywords = skill._load_archetypes()
    assert keywords == [["sample role"]]
    assert portal_scanner._title_matches("Sample Role", keywords)
    assert portal_scanner._title_matches("Sample Lead Sample Field Specialist", keywords)
    assert portal_scanner._title_matches("Sample Level Sample Domain Specialist", keywords)
    assert not portal_scanner._title_matches("Sample Lead Other Field", keywords)
    assert not portal_scanner._title_matches("Sample Field Specialist", keywords)


def test_portal_two_part_matcher_alone_restricts_titles(tmp_path, monkeypatch):
    from skills import portal_scanner

    _skill_profile(tmp_path, monkeypatch, {
        "career_title_matcher": {"seniority": ["sample lead"], "topics": ["sample field"]},
    })
    assert portal_scanner._title_matches("Sample Lead Sample Field Specialist", [])
    assert not portal_scanner._title_matches("Sample Role", [])


@pytest.mark.parametrize("values, expected", [
    (None, "A4"),
    ({}, "A4"),
    ({"career_pdf_paper_size": ""}, "A4"),
    ({"career_pdf_paper_size": " ", "locale": "en_US.UTF-8"}, "Letter"),
    ({"career_pdf_paper_size": "", "locale": "en-CA"}, "Letter"),
    ({"career_pdf_paper_size": "Letter"}, "Letter"),
    ({"career_pdf_paper_size": "A4", "locale": "en_US"}, "A4"),
])
def test_career_pdf_paper_empty_falls_back_to_locale(tmp_path, monkeypatch, values, expected):
    from skills import career_pdf_generator

    _skill_profile(tmp_path, monkeypatch, values)
    sync = MagicMock()
    browser = sync.return_value.__enter__.return_value.chromium.launch.return_value
    playwright = ModuleType("playwright")
    playwright.__path__ = []
    api = ModuleType("playwright.sync_api")
    api.sync_playwright = sync
    monkeypatch.setitem(sys.modules, "playwright", playwright)
    monkeypatch.setitem(sys.modules, "playwright.sync_api", api)
    html = tmp_path / "synthetic.html"
    html.write_text("<html>Synthetic CV</html>", encoding="utf-8")
    skill = career_pdf_generator.CareerPdfGenerator(report_number="001")
    assert skill._render_pdf(html, tmp_path / "cv.pdf")["success"]
    assert browser.new_context.return_value.new_page.return_value.pdf.call_args.kwargs["format"] == expected


@pytest.mark.parametrize("values, expected", [
    (None, ""), ({}, ""), ({"career_pdf_tagline": ""}, ""),
    ({"career_pdf_tagline": " "}, ""), ({"career_pdf_tagline": "Sample Role"}, "Sample Role"),
])
def test_career_missing_tagline_uses_only_configured_fallback(tmp_path, monkeypatch, values, expected):
    from skills.career_pdf_generator import _extract_tagline

    _skill_profile(tmp_path, monkeypatch, values)
    assert _extract_tagline("") == expected
    assert _extract_tagline("A summary without a title") == expected
    assert _extract_tagline("Example Title — Summary") == "Example Title"


@pytest.mark.parametrize("values, expected", [
    (None, "0.0 C"), ({}, "0.0 C"), ({"units": ""}, "0.0 C"),
    ({"units": " "}, "0.0 C"), ({"units": "metric"}, "0.0 C"), ({"units": "imperial"}, "32 F"),
])
def test_weather_blank_units_use_metric(tmp_path, monkeypatch, values, expected):
    from scripts.skills.noaa_weather import NOAAWeatherSkill

    _skill_profile(tmp_path, monkeypatch, values)
    skill = NOAAWeatherSkill(1, 2, "alex@example.com", [])
    data = {"properties": {"periods": [{"temperature": 32, "temperatureUnit": "F"}]}}
    assert skill.parse(data)["periods"][0]["temperature"] == expected


@pytest.mark.parametrize("values, expected", [
    (None, []), ({}, []), ({"weather_activity_keywords": []}, []),
    ({"weather_activity_keywords": ["sample activity"]}, ["sample activity"]),
])
def test_weather_activity_settings(tmp_path, monkeypatch, values, expected):
    from scripts.skills.noaa_weather import get_skill

    _skill_profile(tmp_path, monkeypatch, values)
    assert get_skill(tmp_path).trigger_keywords == expected


@pytest.mark.parametrize("values", [None, {}, {"weather_activity_keywords": []}])
def test_weather_preserves_configured_activity_triggers(tmp_path, monkeypatch, values):
    from scripts.skills.noaa_weather import get_skill

    cfg = _skill_profile(tmp_path, monkeypatch, values)
    (cfg / "skills.yaml").write_text(
        "skills:\n  noaa_weather:\n    trigger_keywords: [sample activity]\n", encoding="utf-8")
    assert get_skill(tmp_path).trigger_keywords == ["sample activity"]


def test_weather_shipped_activity_default_and_private_precedence(tmp_path, monkeypatch):
    from scripts.skills.noaa_weather import get_skill

    shipped = Path(__file__).resolve().parents[2] / "config" / "skills.yaml"
    assert yaml.safe_load(shipped.read_text(encoding="utf-8"))["skills"]["noaa_weather"]["trigger_keywords"] == []
    cfg = _skill_profile(tmp_path, monkeypatch, {"weather_activity_keywords": ["private activity"]})
    (cfg / "skills.yaml").write_text(
        "skills:\n  noaa_weather:\n    trigger_keywords: [sample activity]\n", encoding="utf-8")
    assert get_skill(tmp_path).trigger_keywords == ["private activity"]


@pytest.mark.parametrize("values", [None, {}, {"credit_monitor_senders": []}, {"credit_monitor_senders": ["example.com"]}])
def test_credit_scan_does_not_depend_on_removed_sender_key(tmp_path, monkeypatch, values):
    from scripts.skills import credit_monitor

    _skill_profile(tmp_path, monkeypatch, values)
    state = tmp_path / "state"
    state.mkdir()
    (state / "digital.md").write_text("Hard inquiry\nCredit score change\n", encoding="utf-8")
    result = credit_monitor.CreditMonitorSkill(tmp_path).pull()
    assert [alert["type"] for alert in result["alerts"]] == ["hard_inquiry", "score_change"]


@pytest.mark.parametrize("values", [None, {}, {"property_tax_due_pattern": ""}, {"property_tax_due_pattern": " "}])
def test_property_tax_only_extracts_a_labelled_due_date(tmp_path, monkeypatch, values):
    from scripts.skills.property_tax import PropertyTaxSkill

    _skill_profile(tmp_path, monkeypatch, values)
    html = "<table><tr><th>Sale Date</th><td>January 1, 2000</td></tr><tr><th>Due Date</th><td>2000-02-01</td></tr></table>"
    assert PropertyTaxSkill("1").parse(html)["next_due_date"] == "2000-02-01"
    assert PropertyTaxSkill("1").parse("Sale Date: January 1, 2000")["next_due_date"] is None
