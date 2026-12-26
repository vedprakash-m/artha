from __future__ import annotations

import pytest
import yaml

from lib.capability_scope import (
    command_handler,
    connector_eligibility,
    connector_surface,
    normalize_handler_path,
    purpose_relevant_fetch_connectors,
    resolve_capability,
)


@pytest.fixture
def synthetic_connector_registry(tmp_path, monkeypatch):
    import lib.common

    handlers = {
        "gmail": "connectors.google_email", "outlook_email_personal": "connectors.msgraph_email",
        "outlook_email": "connectors.msgraph_email", "icloud_email": "connectors.imap_email",
        "google_calendar": "connectors.google_calendar",
        "outlook_calendar_personal": "connectors.msgraph_calendar",
        "outlook_calendar": "connectors.msgraph_calendar", "icloud_calendar": "connectors.caldav_calendar",
        "canvas_lms": "connectors.canvas_lms", "onenote_personal": "connectors.onenote",
        "onenote": "connectors.onenote", "rss_feed": "connectors.rss_feed",
        "api_discovery": "connectors.api_discovery", "workiq_bridge": "connectors.workiq_bridge",
        "workiq_teams_ai": "connectors.workiq_bridge", "copilot_cowork": "",
        "ado_workitems": "connectors.ado_workitems", "outlookctl_bridge": "connectors.outlookctl_bridge",
        "apple_health": "connectors.apple_health", "whatsapp_local": "connectors.whatsapp_local",
        "imessage_local": "connectors.imessage_local", "homeassistant": "connectors.homeassistant",
        "todoist": "connectors.todoist", "apple_reminders": "connectors.apple_reminders",
        "plaid": "connectors.plaid_connector", "slack": "mcp",
        "sharepoint_docs": "connectors.msgraph_sharepoint", "reddit": "connectors.reddit",
        "m365_identity": "", "m365_write": "", "m365_query": "", "kb": "",
    }
    disabled = {
        "icloud_email", "icloud_calendar", "canvas_lms", "apple_health", "todoist",
        "apple_reminders", "plaid", "slack", "reddit",
    }
    registry_path = tmp_path / "config" / "connectors.yaml"
    registry_path.parent.mkdir()
    entries = {}
    for name, handler in handlers.items():
        entry = {"enabled": name not in disabled}
        if handler:
            entry["fetch"] = {"handler": handler}
        if name == "imessage_local":
            entry["run_on"] = "darwin"
        entries[name] = entry
    registry_path.write_text(
        yaml.safe_dump({"connectors": entries}, sort_keys=False), encoding="utf-8"
    )
    monkeypatch.setattr(lib.common, "ARTHA_DIR", tmp_path)
    return registry_path


def test_handler_normalization_covers_supported_references():
    assert normalize_handler_path(None) == ""
    assert normalize_handler_path(r"scripts\connectors\google_email.py") == (
        "connectors.google_email"
    )
    assert normalize_handler_path("scripts.connectors.google_email") == (
        "connectors.google_email"
    )
    assert command_handler(
        {"health_check": {"handler": "connectors.workiq_bridge"}},
        kind="connector",
    ) == "connectors.workiq_bridge"


def test_reviewed_personal_skills_are_admitted():
    for name, namespace in (
        ("imessage_appointments", "calendar"),
        ("career_pdf_generator", "career"),
        ("portal_scanner", "career"),
    ):
        decision = resolve_capability(
            {"enabled": True},
            kind="skill",
            name=name,
            host="Windows",
            surface="personal",
        )
        assert decision.status == "available"
        assert decision.surface == "personal"


def test_tracked_calendar_namespace_is_a_reviewed_personal_binding(tmp_path):
    import yaml
    from lib.common import ARTHA_DIR

    registry = yaml.safe_load((ARTHA_DIR / "config" / "skills.yaml").read_text())
    entry = registry["skills"]["imessage_appointments"]
    decision = resolve_capability(
        entry,
        kind="skill",
        name="imessage_appointments",
        host="Darwin",
        surface="personal",
    )
    assert decision.status == "available"


def test_missing_scope_and_unknown_namespace_are_denied():
    missing = resolve_capability(
        {"enabled": True},
        kind="skill",
        name="plain_skill",
        host="Windows",
        surface="personal",
    )
    unknown = resolve_capability(
        {"enabled": True, "command_namespace": "unreviewed"},
        kind="skill",
        name="plain_skill",
        host="Windows",
        surface="personal",
    )
    assert missing.status == "held"
    assert unknown.status == "held"


def test_known_work_identity_wins_over_personal_label():
    decision = resolve_capability(
        {
            "enabled": True,
            "surface": "personal",
            "fetch": {"handler": "connectors.workiq_bridge"},
        },
        kind="connector",
        name="workiq_bridge",
        host="Windows",
        surface="personal",
    )
    assert decision.status == "held"
    assert decision.surface == "work"


def test_malformed_or_conflicting_surface_is_held():
    malformed = resolve_capability(
        {"enabled": True, "scope": {"personal": True}},
        kind="skill",
        name="plain_skill",
        host="Windows",
        surface="personal",
    )
    conflicting = resolve_capability(
        {"enabled": True, "surface": "personal", "scope": "work"},
        kind="skill",
        name="plain_skill",
        host="Windows",
        surface="personal",
    )
    assert malformed.status == "held"
    assert conflicting.status == "held"
    invalid_namespace = resolve_capability(
        {"enabled": True, "command_namespace": {"work": True}},
        kind="skill",
        name="plain_skill",
        host="Windows",
        surface="personal",
    )
    assert invalid_namespace.status == "held"


def test_invalid_requested_surface_is_held():
    decision = resolve_capability(
        {"enabled": True},
        kind="skill",
        name="plain_skill",
        host="Windows",
        surface="calendar",
    )
    assert decision.status == "held"


def test_exact_handler_override_controls_scope_classification():
    decision = resolve_capability(
        {
            "enabled": True,
            "ownership": "work",
            "operation": "fetch",
            "fetch": {"handler": "connectors.google_email"},
            "health_check": {"handler": "connectors.workiq_bridge"},
        },
        kind="connector",
        name="calendar_connector",
        host="Windows",
        surface="personal",
        handler="connectors.workiq_bridge",
    )
    assert decision.status == "held"
    assert decision.surface == "work"
    assert decision.reason == "work_isolated"


def test_reviewed_connector_id_rejects_handler_outside_reviewed_binding():
    decision = resolve_capability(
        {
            "enabled": True,
            "fetch": {"handler": "connectors.workiq_bridge"},
        },
        kind="connector",
        name="gmail",
        host="Windows",
        handler="connectors.workiq_bridge",
        operation="fetch",
    )
    assert (decision.status, decision.reason, decision.surface) == (
        "held",
        "unauthorized",
        "personal",
    )


def test_connector_eligibility_normalizes_health_binding_and_surface():
    identity, decision = connector_eligibility(
        {
            "enabled": True,
            "health_check": {"handler": "scripts/connectors/google_email.py"},
        },
        name="gmail",
        host="Windows",
        handler="scripts/connectors/google_email.py",
        surface="personal",
        operation="health",
    )
    assert identity == "connectors.google_email"
    assert decision.status == "available"
    assert connector_surface({}, name="gmail") == "personal"
    assert connector_surface({"ownership": " Work "}, name="synthetic") == "work"
    assert connector_surface({}, name="synthetic") == "unknown"


def test_s5_unreviewed_work_alias_surface_wins_before_health_import():
    assert connector_surface({"fetch": {"handler": "connectors.workiq_bridge"}}, name="workiq") == "work"


def test_health_operation_requires_explicit_handler_binding():
    for health_check in (False, True, {}, {"handler": 3}):
        decision = resolve_capability(
            {
                "ownership": "personal",
                "operation": "fetch",
                "health_check": health_check,
                "fetch": {"handler": "connectors.synthetic"},
            },
            kind="connector",
            name="synthetic",
            host="Windows",
            handler="connectors.synthetic",
            operation="health",
        )
        assert (decision.status, decision.reason, decision.operation) == (
            "held",
            "unsupported_scope",
            "health",
        )


def test_real_connector_registry_has_exact_dispositions_without_credentials(
    synthetic_connector_registry,
):
    from lib.common import ARTHA_DIR

    registry_path = ARTHA_DIR / "config" / "connectors.yaml"
    assert registry_path == synthetic_connector_registry
    registry = yaml.safe_load(registry_path.read_text(encoding="utf-8"))
    connectors = registry["connectors"]
    expected = {
        "gmail": ("available", ""),
        "outlook_email_personal": ("available", ""),
        "outlook_email": ("held", "work_isolated"),
        "icloud_email": ("disabled", "entry is disabled"),
        "google_calendar": ("available", ""),
        "outlook_calendar_personal": ("available", ""),
        "outlook_calendar": ("held", "work_isolated"),
        "icloud_calendar": ("disabled", "entry is disabled"),
        "canvas_lms": ("disabled", "entry is disabled"),
        "onenote_personal": ("available", ""),
        "onenote": ("held", "work_isolated"),
        "rss_feed": ("available", ""),
        "api_discovery": ("available", ""),
        "workiq_bridge": ("held", "work_isolated"),
        "workiq_teams_ai": ("held", "work_isolated"),
        "copilot_cowork": ("held", "work_isolated"),
        "ado_workitems": ("held", "work_isolated"),
        "outlookctl_bridge": ("held", "work_isolated"),
        "apple_health": ("disabled", "entry is disabled"),
        "whatsapp_local": ("available", ""),
        "imessage_local": ("unsupported_host", "platform"),
        "homeassistant": ("available", ""),
        "todoist": ("disabled", "entry is disabled"),
        "apple_reminders": ("disabled", "entry is disabled"),
        "plaid": ("disabled", "entry is disabled"),
        "slack": ("disabled", "entry is disabled"),
        "sharepoint_docs": ("held", "unknown_ownership"),
        "reddit": ("disabled", "entry is disabled"),
        "m365_identity": ("held", "work_isolated"),
        "m365_write": ("held", "work_isolated"),
        "m365_query": ("held", "work_isolated"),
        "kb": ("held", "work_isolated"),
    }

    assert set(connectors) == set(expected)
    for name, entry in connectors.items():
        decision = resolve_capability(
            entry,
            kind="connector",
            name=name,
            host="Windows",
            handler=entry.get("fetch", {}).get("handler", ""),
        )
        assert (decision.status, decision.reason) == expected[name], name


def test_collection_inventory_only_admits_personal_fetch_capabilities(
    synthetic_connector_registry,
):
    from lib.common import ARTHA_DIR

    registry_path = ARTHA_DIR / "config" / "connectors.yaml"
    assert registry_path == synthetic_connector_registry
    registry = yaml.safe_load(registry_path.read_text(encoding="utf-8"))
    entries = [
        {"name": name, **entry}
        for name, entry in registry["connectors"].items()
    ]

    assert [item["name"] for item in purpose_relevant_fetch_connectors(
        entries, host="Windows"
    )] == [
        "gmail",
        "outlook_email_personal",
        "google_calendar",
        "outlook_calendar_personal",
        "onenote_personal",
        "rss_feed",
        "api_discovery",
        "whatsapp_local",
        "imessage_local",
        "homeassistant",
    ]


def test_connector_scope_rejections_use_honest_reasons():
    cases = [
        (
            {
                "ownership": "unknown",
                "operation": "fetch",
                "fetch": {"handler": "connectors.google_email"},
            },
            "unknown_ownership",
        ),
        (
            {
                "ownership": "personal",
                "operation": "fetch",
                "fetch": {},
            },
            "no_fetch_handler",
        ),
        (
            {
                "ownership": "personal",
                "operation": "invalid",
                "fetch": {"handler": "connectors.google_email"},
            },
            "unsupported_scope",
        ),
    ]
    for entry, reason in cases:
        handler = entry.get("fetch", {}).get("handler", "")
        decision = resolve_capability(
            entry,
            kind="connector",
            name="synthetic",
            host="Windows",
            handler=handler,
        )
        assert (decision.status, decision.reason) == ("held", reason)

    unauthorized = resolve_capability(
        {
            "ownership": "personal",
            "operation": "fetch",
            "fetch": {"handler": "connectors.google_email"},
        },
        kind="connector",
        name="synthetic",
        host="Windows",
        handler="connectors.google_calendar",
    )
    assert (unauthorized.status, unauthorized.reason) == ("held", "unauthorized")


def test_non_fetch_connector_is_not_a_fetch_inventory_failure():
    decision = resolve_capability(
        {
            "ownership": "personal",
            "operation": "other",
            "enabled": True,
        },
        kind="connector",
        name="synthetic_other",
        host="Windows",
        operation="fetch",
    )
    assert (decision.status, decision.reason) == (
        "not_applicable",
        "unsupported_scope",
    )


def test_undeclared_connector_evidence_never_implies_scope():
    for entry in (
        {"description": "primary personal email"},
        {"description": "work account"},
        {"type": "messaging"},
        {"type": "actions"},
    ):
        decision = resolve_capability(
            {
                **entry,
                "enabled": True,
                "fetch": {"handler": "connectors.synthetic"},
            },
            kind="connector",
            name="synthetic",
            host="Windows",
            handler="connectors.synthetic",
        )
        assert (decision.status, decision.reason) == (
            "held",
            "unsupported_scope",
        )

    explicitly_declared = resolve_capability(
        {
            "ownership": "personal",
            "operation": "fetch",
            "enabled": True,
            "fetch": {"handler": "connectors.synthetic"},
        },
        kind="connector",
        name="synthetic",
        host="Windows",
        handler="connectors.synthetic",
    )
    assert (explicitly_declared.status, explicitly_declared.surface) == (
        "available",
        "personal",
    )


def test_explicit_connector_metadata_controls_scope_and_operation():
    invalid_ownership = resolve_capability(
        {
            "ownership": "tenant",
            "operation": "fetch",
            "fetch": {"handler": "connectors.synthetic"},
        },
        kind="connector",
        name="synthetic",
        host="Windows",
        handler="connectors.synthetic",
    )
    assert (invalid_ownership.status, invalid_ownership.reason) == (
        "held",
        "unsupported_scope",
    )

    personal = resolve_capability(
        {
            "ownership": "personal",
            "operation": "fetch",
            "enabled": False,
            "fetch": {"handler": "connectors.synthetic"},
        },
        kind="connector",
        name="synthetic",
        host="Windows",
        handler="connectors.synthetic",
    )
    assert (personal.status, personal.reason) == ("disabled", "entry is disabled")

    held = resolve_capability(
        {
            "ownership": "personal",
            "operation": "fetch",
            "enabled": True,
            "held": True,
            "fetch": {"handler": "connectors.synthetic"},
        },
        kind="connector",
        name="synthetic",
        host="Windows",
        handler="connectors.synthetic",
    )
    assert (held.status, held.reason) == ("held", "unsupported_scope")

    invalid_operation = resolve_capability(
        {"ownership": "personal", "operation": "fetch"},
        kind="connector",
        name="synthetic",
        host="Windows",
        operation="invalid",
    )
    assert (invalid_operation.status, invalid_operation.reason) == (
        "held",
        "unsupported_scope",
    )


def test_inventory_keeps_only_explicitly_admitted_fetch_entries():
    entries = [
        {"not_name": "ignored"},
        {
            "name": "personal",
            "ownership": "personal",
            "operation": "fetch",
            "enabled": True,
            "run_on": ["windows", "darwin"],
            "fetch": {"handler": "connectors.synthetic"},
        },
        {
            "name": "wrong_platform",
            "ownership": "personal",
            "operation": "fetch",
            "enabled": True,
            "run_on": "darwin",
            "fetch": {"handler": "connectors.synthetic"},
        },
        {
            "name": "other",
            "ownership": "personal",
            "operation": "other",
            "enabled": True,
        },
    ]
    assert [item["name"] for item in purpose_relevant_fetch_connectors(
        entries, host="Windows"
    )] == ["personal", "wrong_platform"]
    assert [item["name"] for item in purpose_relevant_fetch_connectors(
        entries, host="Windows", required_names=["other"]
    )] == ["personal", "wrong_platform", "other"]


def test_s5_invalid_sharepoint_ownership_and_work_alias_refuse():
    invalid = resolve_capability(
        {"ownership": "tenant", "fetch": {"handler": "connectors.msgraph_sharepoint"}},
        kind="connector", name="sharepoint_docs", host="Windows",
        handler="connectors.msgraph_sharepoint", operation="fetch",
    )
    assert (invalid.status, invalid.reason) == ("held", "unsupported_scope")
    alias = resolve_capability(
        {"ownership": "personal", "operation": "fetch",
         "fetch": {"handler": "connectors.google_email"}},
        kind="connector", name="workiq", host="Windows",
        handler="connectors.google_email", operation="fetch",
    )
    assert (alias.status, alias.surface) == ("held", "work")


def test_s5_skill_work_isolation_is_honest(monkeypatch, tmp_path):
    import skill_runner

    registry = tmp_path / "skills.yaml"
    registry.write_text(yaml.safe_dump({
        "skills": {"kb_quality_check": {"enabled": True, "surface": "work"}},
    }), encoding="utf-8")
    monkeypatch.setattr(skill_runner, "SKILLS_CONFIG", registry)
    assert skill_runner._run_skill("kb_quality_check", tmp_path, surface="personal") == {
        "status": "held", "error": "skill is not part of the personal surface",
    }
