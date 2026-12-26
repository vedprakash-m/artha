"""Direct unit tests for scripts/pipeline_audit.py."""
from __future__ import annotations

import sys

import pytest

import pipeline_audit as pa

ARTHA_TEST_OWNER = {
    "requirements": ["RA-04", "FR-27"],
    "modules": ["scripts/pipeline_audit.py"],
}


def test_audit_counts_citations_missing_bad_and_uncited(tmp_path, monkeypatch):
    oi = tmp_path / "open_items.md"
    oi.write_text("- id: OI-010\n  status: open\n", encoding="utf-8")
    monkeypatch.setattr(pa, "_OPEN_ITEMS", oi)

    briefing = tmp_path / "2026-10-12.md"
    briefing.write_text(
        "# Morning Briefing\n"
        "- Pay rent [src: OI-010]\n"
        "Portfolio is up today [src: state:finance] and signal [src: signal:SIG-004].\n"
        "Tax deadline is Friday without any citation.\n"
        "Missing item {{MISSING: health_check}}\n"
        "Stale item [src: OI-999]\n"
        "Malformed citation [src: unknown_source]\n",
        encoding="utf-8",
    )

    r = pa.audit(briefing)
    assert r["file"] == "2026-10-12.md"
    assert r["oi"] == 2
    assert r["state"] == 1
    assert r["signal"] == 1
    assert r["missing"] == 1
    assert r["invalid_oi"] == ["OI-999"]
    assert r["bad"] == ["[src: unknown_source]"]
    assert r["uncited"] == 1
    assert r["total_src"] == 4


def test_append_audit_and_main_last_and_missing(tmp_path, monkeypatch, capsys):
    briefings = tmp_path / "briefings"
    briefings.mkdir()
    b1 = briefings / "2026-10-12.md"
    b1.write_text("Balance is confirmed [src: state:finance].\n", encoding="utf-8")
    oi = tmp_path / "open_items.md"
    oi.write_text("", encoding="utf-8")
    audit_log = tmp_path / "audit.md"

    monkeypatch.setattr(pa, "_ROOT", tmp_path)
    monkeypatch.setattr(pa, "_OPEN_ITEMS", oi)
    monkeypatch.setattr(pa, "_AUDIT_FILE", audit_log)

    monkeypatch.setattr(sys, "argv", ["pipeline_audit.py", "--last"])
    assert pa.main() == 0
    assert "2026-10-12.md" in audit_log.read_text(encoding="utf-8")
    assert "src=1" in capsys.readouterr().out

    monkeypatch.setattr(sys, "argv", ["pipeline_audit.py", str(tmp_path / "missing.md")])
    assert pa.main() == 1
    assert "not found" in capsys.readouterr().err


def test_audit_checks_bullets_and_tables_and_domain_revisions(tmp_path):
    registry = tmp_path / "domain_registry.yaml"
    registry.write_text("domains:\n  finance: {}\n", encoding="utf-8")
    briefing = tmp_path / "fixture.md"
    briefing.write_text(
        "# Fixture\n"
        "- The payment is due tomorrow.\n"
        "| Claim | Owner |\n"
        "|---|---|\n"
        "| The amount is 42 USD. | A |\n"
        "- Finance has a balance [src: state:finance].\n",
        encoding="utf-8",
    )

    result = pa.audit(briefing, registry_path=registry, destination="owner")

    assert result["uncited"] == 2
    assert result["invalid_domains"] == []
    assert result["claim_errors"] == []


def test_audit_rejects_unknown_domain_and_revoked_reference(tmp_path):
    registry = tmp_path / "domain_registry.yaml"
    registry.write_text("domains:\n  finance: {}\n", encoding="utf-8")
    briefing = tmp_path / "fixture.md"
    briefing.write_text(
        "- The balance is current [src: state:travel].\n"
        "- The payment is pending [src: OI-001].\n",
        encoding="utf-8",
    )
    evidence = {
        "state:travel": {
            "revision": "r2",
            "permitted": True,
            "valid_from": "2026-01-01",
            "fields": {},
        },
        "OI-001": {
            "revision": "r1",
            "permitted": False,
            "revoked": True,
            "fields": {"status": "pending"},
        },
    }

    result = pa.audit(
        briefing,
        registry_path=registry,
        evidence=evidence,
        as_of="2026-12-12",
    )

    assert result["invalid_domains"] == ["travel"]
    assert "OI-001" in result["invalid_references"]
    assert result["claim_errors"]


def test_audit_rejects_unbound_or_stale_fixture_metadata(tmp_path):
    registry = tmp_path / "registry.yaml"
    registry.write_text("domains: {}\n", encoding="utf-8")
    briefing = tmp_path / "fixture.md"
    briefing.write_text(
        "- Item is pending [src: OI-001].\n"
        "- Signal is pending [src: signal:SIG-002].\n",
        encoding="utf-8",
    )

    result = pa.audit(
        briefing,
        registry_path=registry,
        evidence={
            "OI-001": {
                "reference": "OI-999",
                "revision": "r1",
                "permitted": True,
                "fields": {},
            },
            "signal:SIG-002": {
                "revision": "r1",
                "permitted": True,
                "valid_to": "2026-01-01",
                "fields": {},
            },
        },
        as_of="2026-12-12",
    )

    assert result["invalid_references"] == ["OI-001", "signal:SIG-002"]
    assert result["withheld"] is True


@pytest.mark.parametrize(
    ("field", "claimed", "expected", "error"),
    [
        ("status", "completed", "pending", "status"),
        ("deadline", "2026-12-21", "2026-12-20", "deadline"),
        ("owner", "accounting", "scheduler", "owner"),
        ("amount", "42.00", 41, "amount"),
        ("units", "EUR", "USD", "units"),
        ("required", False, True, "required"),
    ],
)
def test_validate_claim_withholds_semantic_reversals(field, claimed, expected, error):
    claim = {
        "reference": "OI-001",
        "revision": "r2",
        "purpose": "briefing",
        "audience": "owner",
        field: claimed,
    }
    evidence = {
        "reference": "OI-001",
        "revision": "r2",
        "permitted": True,
        "purposes": ["briefing"],
        "audiences": ["owner"],
        "fields": {field: expected},
    }

    result = pa.validate_claim(claim, evidence)

    assert result["supported"] is False
    assert any(error in reason for reason in result["errors"])


def test_validate_claim_rejects_revision_time_and_permission_drift():
    result = pa.validate_claim(
        {
            "reference": "state:finance",
            "revision": "r1",
            "purpose": "briefing",
            "audience": "household",
            "as_of": "2026-12-12",
        },
        {
            "reference": "state:finance",
            "revision": "r2",
            "permitted": True,
            "valid_from": "2026-01-01",
            "valid_to": "2026-12-01",
            "purposes": ["briefing"],
            "audiences": ["owner"],
            "fields": {},
        },
    )

    assert result["supported"] is False
    assert {"revision", "effective_time", "audience"} <= set(
        reason.split(":")[0] for reason in result["errors"]
    )


def test_validate_claim_covers_missing_permissions_fields_and_history():
    malformed = pa.validate_claim(
        {
            "reference": "wrong",
            "revision": "r1",
            "purpose": "archive",
            "audience": "household",
            "status": "pending",
            "destination": "unexpected",
        },
        {
            "reference": "OI-002",
            "revision": "r2",
            "permitted": False,
            "superseded_by": "OI-003",
            "purposes": ["briefing"],
            "audiences": ["owner"],
            "fields": [],
        },
    )
    assert malformed["withhold"] is True
    assert {
        "reference",
        "permission",
        "revision",
        "purpose",
        "audience",
        "fields",
        "destination",
    } <= {reason.split(":")[0] for reason in malformed["errors"]}

    historical = pa.validate_claim(
        {
            "reference": "OI-002",
            "revision": "r2",
            "purpose": "briefing",
            "audience": "owner",
            "as_of": "2026-12-12",
            "temporal_scope": "historical",
            "status": "pending",
        },
        {
            "reference": "OI-002",
            "revision": "r2",
            "permitted": True,
            "valid_from": "2026-01-01",
            "valid_to": "2026-11-30",
            "purposes": ["briefing"],
            "audiences": ["owner"],
            "fields": {"status": "pending"},
        },
    )
    assert historical["supported"] is True

    missing_field = pa.validate_claim(
        {
            "reference": "OI-002",
            "revision": "r2",
            "purpose": "briefing",
            "audience": "owner",
            "amount": "not-a-number",
        },
        {
            "reference": "OI-002",
            "revision": "r2",
            "permitted": True,
            "purposes": ["briefing"],
            "audiences": ["owner"],
            "fields": {},
        },
    )
    assert "amount:field is not supported by bound evidence" in missing_field["errors"]

    missing_scope = pa.validate_claim(
        {
            "reference": "OI-002",
            "revision": "r2",
        },
        {
            "reference": "OI-002",
            "revision": "r2",
            "permitted": True,
            "purposes": ["briefing"],
            "audiences": ["owner"],
            "fields": {},
        },
    )
    assert {"purpose", "audience"} <= {
        reason.split(":")[0] for reason in missing_scope["errors"]
    }


def test_validate_claim_fails_closed_on_invalid_effective_times():
    for evidence in (
        {
            "valid_from": "invalid",
            "as_of": "2026-12-12",
        },
        {
            "valid_to": "invalid",
            "as_of": "2026-12-12",
        },
        {
            "valid_from": "2027-01-01",
            "as_of": "2026-12-12",
        },
    ):
        claim_as_of = evidence.pop("as_of")
        result = pa.validate_claim(
            {
                "reference": "OI-002",
                "revision": "r2",
                "purpose": "briefing",
                "audience": "owner",
                "as_of": claim_as_of,
            },
            {
                "reference": "OI-002",
                "revision": "r2",
                "permitted": True,
                "purposes": ["briefing"],
                "audiences": ["owner"],
                "fields": {},
                **evidence,
            },
        )
        assert result["withhold"] is True


def test_audit_handles_unavailable_registry_and_rendered_claim_checks(tmp_path):
    missing_registry = tmp_path / "missing.yaml"
    briefing = tmp_path / "fixture.md"
    briefing.write_text(
        "```\nThe model output is ignored.\n```\n"
        "> The quoted text is ignored.\n"
        "- The value is 41 USD [src: OI-002].\n",
        encoding="utf-8",
    )
    evidence = {
        "OI-002": {
            "reference": "OI-002",
            "revision": "r2",
            "permitted": True,
            "purposes": ["briefing"],
            "audiences": ["owner"],
            "fields": {"amount": 41, "units": "USD"},
            "claims": [
                {
                    "reference": "OI-002",
                    "revision": "r2",
                    "purpose": "briefing",
                    "audience": "owner",
                    "amount": 42,
                    "units": "USD",
                },
            ],
        },
    }

    result = pa.audit(
        briefing,
        registry_path=missing_registry,
        evidence=evidence,
        as_of="2026-12-12",
        destination="owner",
    )

    assert result["uncited"] == 1
    assert result["invalid_domains"] == []
    assert result["claim_errors"][0]["withhold"] is True
    assert result["withheld"] is True


def test_audit_handles_invalid_registry_shape(tmp_path):
    registry = tmp_path / "registry.yaml"
    registry.write_text("domains: []\n", encoding="utf-8")
    briefing = tmp_path / "fixture.md"
    briefing.write_text("- Value is current [src: state:finance].\n", encoding="utf-8")

    assert pa.audit(briefing, registry_path=registry)["invalid_domains"] == ["finance"]


def test_audit_binds_every_rendered_claim_to_matching_record(tmp_path):
    registry = tmp_path / "registry.yaml"
    registry.write_text("domains: {}\n", encoding="utf-8")
    briefing = tmp_path / "fixture.md"
    briefing.write_text(
        "- Item is pending [src: OI-001].\n"
        "| Claim | Owner |\n"
        "|---|---|\n"
        "| Item is completed [src: OI-002]. | Scheduler |\n",
        encoding="utf-8",
    )
    evidence = {
        "OI-001": {
            "reference": "OI-001",
            "revision": "r1",
            "permitted": True,
            "purposes": ["briefing"],
            "audiences": ["owner"],
            "fields": {"status": "pending"},
            "claims": [{
                "reference": "OI-001",
                "revision": "r1",
                "purpose": "briefing",
                "audience": "owner",
                "text": "Item is pending.",
                "status": "pending",
            }],
        },
        "OI-002": {
            "reference": "OI-002",
            "revision": "r1",
            "permitted": True,
            "purposes": ["briefing"],
            "audiences": ["owner"],
            "fields": {"status": "pending"},
            "claims": [{
                "reference": "OI-002",
                "revision": "r1",
                "purpose": "briefing",
                "audience": "owner",
                "text": "Item is pending.",
                "status": "pending",
            }],
        },
    }

    result = pa.audit(
        briefing,
        registry_path=registry,
        evidence=evidence,
        as_of="2026-12-12",
    )

    assert result["withheld"] is True
    assert any(error["reference"] == "rendered:OI-002" for error in result["claim_errors"])
    assert not any(error["reference"] == "rendered:missing" for error in result["claim_errors"])

    briefing.write_text("- New item is pending [src: OI-001].\n", encoding="utf-8")
    unbound = pa.audit(
        briefing,
        registry_path=registry,
        evidence=evidence,
        as_of="2026-12-12",
    )
    assert unbound["withheld"] is True
    assert any(
        error["reference"].startswith("rendered:")
        for error in unbound["claim_errors"]
    )


def test_validate_claim_rechecks_derived_parent_after_restart_and_restore():
    evidence = {
        "derived:one": {
            "reference": "derived:one",
            "revision": "d1",
            "permitted": True,
            "purposes": ["briefing"],
            "audiences": ["owner"],
            "parent_refs": [{"reference": "state:finance", "revision": "p1"}],
            "fields": {"status": "pending"},
        },
        "derived:two": {
            "reference": "derived:two",
            "revision": "d2",
            "permitted": True,
            "purposes": ["briefing"],
            "audiences": ["owner"],
            "parent_refs": [{"reference": "derived:one", "revision": "d1"}],
            "fields": {"status": "pending"},
        },
        "state:finance": {
            "reference": "state:finance",
            "revision": "p1",
            "permitted": True,
            "purposes": ["briefing"],
            "audiences": ["owner"],
            "fields": {"status": "pending"},
        },
    }
    claim = {
        "reference": "derived:two",
        "revision": "d2",
        "purpose": "briefing",
        "audience": "owner",
        "status": "pending",
        "as_of": "2026-12-12",
    }
    assert pa.validate_claim(claim, evidence["derived:two"], evidence)["supported"] is True

    evidence["state:finance"]["revoked"] = True
    restarted = pa.validate_claim(claim, evidence["derived:two"], evidence)
    assert restarted["withhold"] is True
    assert any("parent" in error for error in restarted["errors"])

    restored = dict(evidence["state:finance"])
    restored["permitted"] = False
    restored.pop("revoked")
    evidence["state:finance"] = restored
    assert pa.validate_claim(claim, evidence["derived:two"], evidence)["withhold"] is True


def test_claim_requires_authorized_purpose_and_destination_even_if_lists_absent():
    evidence = {
        "reference": "OI-001",
        "revision": "r1",
        "permitted": True,
        "purposes": [],
        "audiences": [],
        "fields": {"status": "pending"},
    }
    result = pa.validate_claim(
        {"reference": "OI-001", "revision": "r1", "status": "pending"},
        evidence,
    )
    assert result["withhold"] is True
    assert {"purpose", "audience"} <= {
        error.split(":")[0] for error in result["errors"]
    }


def test_evidence_audit_never_opens_personal_open_items(tmp_path, monkeypatch):
    briefing = tmp_path / "fixture.md"
    briefing.write_text("- Item is pending [src: OI-001].\n", encoding="utf-8")
    monkeypatch.setattr(
        pa,
        "_valid_oi_ids",
        lambda: (_ for _ in ()).throw(AssertionError("Personal Open Items opened")),
    )
    evidence = {
        "OI-001": {
            "reference": "OI-001",
            "revision": "r1",
            "permitted": True,
            "purposes": ["briefing"],
            "audiences": ["owner"],
            "fields": {"status": "pending"},
        },
    }

    result = pa.audit(briefing, evidence=evidence, as_of="2026-12-12")

    assert result["invalid_oi"] == []
    assert result["invalid_references"] == []


def test_audit_without_as_of_rejects_bounded_evidence(tmp_path):
    briefing = tmp_path / "fixture.md"
    briefing.write_text("- Item is pending [src: OI-001].\n", encoding="utf-8")
    evidence = {
        "OI-001": {
            "reference": "OI-001",
            "revision": "r1",
            "permitted": True,
            "valid_from": "2026-01-01",
            "purposes": ["briefing"],
            "audiences": ["owner"],
            "fields": {"status": "pending"},
        },
    }

    result = pa.audit(briefing, evidence=evidence)

    assert result["withheld"] is True
    assert "OI-001" in result["invalid_references"]


def test_claim_parent_reference_failures_and_invalid_amount_are_explicit():
    evidence_index = {
        "state:finance": {
            "reference": "state:finance",
            "revision": "r1",
            "permitted": True,
            "purposes": ["briefing"],
            "audiences": ["owner"],
            "fields": {},
        },
    }
    base = {
        "reference": "derived:one",
        "revision": "d1",
        "permitted": True,
        "purposes": ["briefing"],
        "audiences": ["owner"],
        "fields": {"amount": 41},
    }
    claim = {
        "reference": "derived:one",
        "revision": "d1",
        "purpose": "briefing",
        "audience": "owner",
        "amount": "not-a-number",
    }
    assert pa.validate_claim(claim, base, evidence_index)["withhold"] is True

    for parent in (
        "not-a-mapping",
        {},
        {"reference": "state:missing", "revision": "r1"},
        {"reference": "state:finance", "revision": "wrong"},
    ):
        result = pa.validate_claim(
            {
                "reference": "derived:one",
                "revision": "d1",
                "purpose": "briefing",
                "audience": "owner",
            },
            {**base, "parent_refs": [parent]},
            evidence_index,
        )
        assert any("parent" in error for error in result["errors"])

    cycle = {
        **base,
        "parent_refs": [{"reference": "derived:one", "revision": "d1"}],
    }
    cycle_index = {**evidence_index, "derived:one": cycle}
    result = pa.validate_claim(
        {
            "reference": "derived:one",
            "revision": "d1",
            "purpose": "briefing",
            "audience": "owner",
        },
        cycle,
        cycle_index,
    )
    assert any("parent" in error for error in result["errors"])


def test_rendered_claim_without_reference_and_matching_record_outcomes(tmp_path):
    registry = tmp_path / "registry.yaml"
    registry.write_text("domains: {}\n", encoding="utf-8")
    briefing = tmp_path / "fixture.md"
    briefing.write_text(
        "- Item is pending without a source.\n"
        "- Pay 42 USD by Friday.\n"
        "- Item is pending [src: OI-001].\n"
        "- Item is pending [src: OI-001] [src: OI-002].\n",
        encoding="utf-8",
    )
    good = {
        "reference": "OI-001",
        "revision": "r1",
        "purpose": "briefing",
        "audience": "owner",
        "text": "Item is pending.",
        "status": "pending",
    }
    evidence = {
        "OI-001": {
            "reference": "OI-001",
            "revision": "r1",
            "permitted": True,
            "purposes": ["briefing"],
            "audiences": ["owner"],
            "fields": {"status": "pending"},
            "claims": [good],
        },
        "OI-002": {
            "reference": "OI-002",
            "revision": "r1",
            "permitted": True,
            "purposes": ["briefing"],
            "audiences": ["owner"],
            "fields": {"status": "pending"},
            "claims": [{**good, "reference": "OI-002"}],
        },
    }

    result = pa.audit(
        briefing,
        registry_path=registry,
        evidence=evidence,
        as_of="2026-12-12",
    )
    assert result["withheld"] is True
    assert sum(
        error["reference"] == "rendered:unbound"
        for error in result["claim_errors"]
    ) >= 3

    evidence["OI-001"]["claims"] = [{
        **good,
        "purpose": "archive",
    }]
    invalid = pa.audit(
        briefing,
        registry_path=registry,
        evidence=evidence,
        claims=[],
        as_of="2026-12-12",
    )
    assert any(
        error["reference"] == "rendered:OI-001"
        for error in invalid["claim_errors"]
    )


def test_rendered_prose_and_terse_cells_require_bound_evidence(tmp_path):
    registry = tmp_path / "registry.yaml"
    registry.write_text("domains: {}\n", encoding="utf-8")
    briefing = tmp_path / "fixture.md"
    briefing.write_text(
        "The payment is 42 USD on 2026-12-20.\n"
        "| Amount | Status | Owner |\n"
        "|---|---|---|\n"
        "| 42 USD | Completed | Scheduler |\n",
        encoding="utf-8",
    )
    evidence = {
        "OI-001": {
            "reference": "OI-001",
            "revision": "r1",
            "permitted": True,
            "purposes": ["briefing"],
            "audiences": ["owner"],
            "fields": {
                "amount": 42,
                "units": "USD",
                "deadline": "2026-12-20",
                "status": "completed",
                "owner": "Scheduler",
            },
            "claims": [],
        },
    }

    result = pa.audit(
        briefing,
        registry_path=registry,
        evidence=evidence,
        as_of="2026-12-12",
        destination="owner",
    )

    assert result["withheld"] is True
    assert any(
        error["reference"] == "rendered:unbound"
        for error in result["claim_errors"]
    )


def test_rendered_values_bind_to_amount_date_and_owner(tmp_path):
    registry = tmp_path / "registry.yaml"
    registry.write_text("domains: {}\n", encoding="utf-8")
    briefing = tmp_path / "fixture.md"
    briefing.write_text(
        "- Pay 42 USD by 2026-12-20 for Scheduler [src: OI-001].\n",
        encoding="utf-8",
    )
    evidence = {
        "OI-001": {
            "reference": "OI-001",
            "revision": "r1",
            "permitted": True,
            "purposes": ["briefing"],
            "audiences": ["owner"],
            "fields": {
                "amount": 41,
                "units": "USD",
                "deadline": "2026-12-19",
                "owner": "Accounting",
                "status": "pending",
            },
            "claims": [{
                "reference": "OI-001",
                "revision": "r1",
                "purpose": "briefing",
                "audience": "owner",
                "text": "Pay 41 USD by 2026-12-19 for Accounting",
                "amount": 41,
                "units": "USD",
                "deadline": "2026-12-19",
                "owner": "Accounting",
                "status": "pending",
            }],
        },
    }

    result = pa.audit(
        briefing,
        registry_path=registry,
        evidence=evidence,
        as_of="2026-12-12",
        destination="owner",
    )

    assert result["withheld"] is True
    assert any(
        error["reference"] == "rendered:OI-001"
        for error in result["claim_errors"]
    )


def test_audit_rejects_claim_for_different_actual_destination(tmp_path):
    registry = tmp_path / "registry.yaml"
    registry.write_text("domains: {}\n", encoding="utf-8")
    briefing = tmp_path / "fixture.md"
    briefing.write_text("- Item is pending [src: OI-001].\n", encoding="utf-8")
    evidence = {
        "OI-001": {
            "reference": "OI-001",
            "revision": "r1",
            "permitted": True,
            "purposes": ["briefing"],
            "audiences": ["owner"],
            "fields": {"status": "pending"},
            "claims": [{
                "reference": "OI-001",
                "revision": "r1",
                "purpose": "briefing",
                "audience": "owner",
                "text": "Item is pending",
                "status": "pending",
            }],
        },
    }

    assert pa.audit(
        briefing,
        registry_path=registry,
        evidence=evidence,
        as_of="2026-12-12",
        destination="shared",
    )["withheld"] is True


def test_t31_older_snapshot_cannot_resurrect_revoked_parent():
    current = {
        "state:finance": {
            "reference": "state:finance",
            "revision": "p2",
            "permitted": True,
            "revoked": True,
            "purposes": ["briefing"],
            "audiences": ["owner"],
            "fields": {},
        },
    }
    older_snapshot = {
        "state:finance": {
            "reference": "state:finance",
            "revision": "p1",
            "permitted": True,
            "purposes": ["briefing"],
            "audiences": ["owner"],
            "fields": {},
        },
    }
    derived = {
        "reference": "derived:one",
        "revision": "d1",
        "permitted": True,
        "purposes": ["briefing"],
        "audiences": ["owner"],
        "parent_refs": [{"reference": "state:finance", "revision": "p1"}],
        "fields": {"status": "pending"},
    }
    claim = {
        "reference": "derived:one",
        "revision": "d1",
        "purpose": "briefing",
        "audience": "owner",
        "status": "pending",
    }

    restored = {**older_snapshot}
    authoritative_revocations = {
        reference
        for reference, record in current.items()
        if record.get("revoked") is True
    }
    result = pa.validate_claim(
        claim,
        derived,
        restored,
        revoked_references=authoritative_revocations,
    )

    assert result["withhold"] is True
    assert any("parent:state:finance" in error for error in result["errors"])


def test_table_header_binding_applies_to_every_data_row(tmp_path):
    registry = tmp_path / "registry.yaml"
    registry.write_text("domains: {}\n", encoding="utf-8")
    briefing = tmp_path / "fixture.md"
    briefing.write_text(
        "| Amount | Status | Owner |\n"
        "|---|---|---|\n"
        "| 42 USD | Completed | Scheduler [src: OI-001] |\n"
        "| 41 USD | Completed | Scheduler [src: OI-002] |\n",
        encoding="utf-8",
    )
    evidence = {
        "OI-001": {
            "reference": "OI-001",
            "revision": "r1",
            "permitted": True,
            "purposes": ["briefing"],
            "audiences": ["owner"],
            "fields": {
                "amount": 42,
                "units": "USD",
                "status": "completed",
                "owner": "Scheduler",
            },
            "claims": [{
                "reference": "OI-001",
                "revision": "r1",
                "purpose": "briefing",
                "audience": "owner",
                "text": "42 USD | Completed | Scheduler",
                "amount": 42,
                "units": "USD",
                "status": "completed",
                "owner": "Scheduler",
            }],
        },
        "OI-002": {
            "reference": "OI-002",
            "revision": "r1",
            "permitted": True,
            "purposes": ["briefing"],
            "audiences": ["owner"],
            "fields": {
                "amount": 41,
                "units": "USD",
                "status": "pending",
                "owner": "Scheduler",
            },
            "claims": [{
                "reference": "OI-002",
                "revision": "r1",
                "purpose": "briefing",
                "audience": "owner",
                "text": "41 USD | Completed | Scheduler",
                "amount": 41,
                "units": "USD",
                "status": "completed",
                "owner": "Scheduler",
            }],
        },
    }

    result = pa.audit(
        briefing,
        registry_path=registry,
        evidence=evidence,
        as_of="2026-12-12",
        destination="owner",
    )

    assert result["withheld"] is True
    assert any(
        error.get("line") == 4 and error["reference"] == "rendered:OI-002"
        for error in result["claim_errors"]
    )


def test_every_consequential_sentence_and_row_requires_citation(tmp_path):
    registry = tmp_path / "registry.yaml"
    registry.write_text("domains: {}\n", encoding="utf-8")
    briefing = tmp_path / "fixture.md"
    briefing.write_text(
        "# Claims\n"
        "A plain statement has no citation.\n"
        "| Label | Value |\n"
        "|---|---|\n"
        "| Free text | 99 units |\n"
        "Fixed label\n"
        "Omitted: 2 (budget).\n",
        encoding="utf-8",
    )

    result = pa.audit(
        briefing,
        registry_path=registry,
        evidence={},
        as_of="2026-12-12",
        destination="owner",
        non_claim_allowlist={"Fixed label"},
    )

    assert result["withheld"] is True
    rendered_lines = {error["line"] for error in result["claim_errors"]}
    assert {2, 5} <= rendered_lines
    assert 1 not in rendered_lines
    assert 6 in rendered_lines
    assert 7 in rendered_lines


def test_signed_amounts_and_labeled_date_roles_are_bound(tmp_path):
    registry = tmp_path / "registry.yaml"
    registry.write_text("domains: {}\n", encoding="utf-8")
    briefing = tmp_path / "fixture.md"
    briefing.write_text(
        "- Credit -42 USD completed 2026-12-20 [src: OI-001].\n",
        encoding="utf-8",
    )
    evidence = {
        "OI-001": {
            "reference": "OI-001",
            "revision": "r1",
            "permitted": True,
            "purposes": ["briefing"],
            "audiences": ["owner"],
            "fields": {
                "amount": -42,
                "units": "USD",
                "completion_date": "2026-12-20",
                "status": "completed",
            },
            "claims": [{
                "reference": "OI-001",
                "revision": "r1",
                "purpose": "briefing",
                "audience": "owner",
                "text": "Credit -42 USD completed 2026-12-20",
                "amount": -42,
                "units": "USD",
                "completion_date": "2026-12-20",
                "status": "completed",
            }],
        },
    }

    valid = pa.audit(
        briefing,
        registry_path=registry,
        evidence=evidence,
        as_of="2026-12-21",
        destination="owner",
    )
    assert valid["withheld"] is False

    briefing.write_text(
        "- Credit -42 USD on 2026-12-20 [src: OI-001].\n",
        encoding="utf-8",
    )
    ambiguous = pa.audit(
        briefing,
        registry_path=registry,
        evidence=evidence,
        as_of="2026-12-21",
        destination="owner",
    )
    assert ambiguous["withheld"] is True
    assert any("date" in error for item in ambiguous["claim_errors"] for error in item["errors"])


def test_bound_claim_requires_full_text_or_digest(tmp_path):
    registry = tmp_path / "registry.yaml"
    registry.write_text("domains: {}\n", encoding="utf-8")
    briefing = tmp_path / "fixture.md"
    briefing.write_text("- Pay 42 USD, optional for Scheduler [src: OI-001].\n", encoding="utf-8")
    record = {
        "reference": "OI-001",
        "revision": "r1",
        "permitted": True,
        "purposes": ["briefing"],
        "audiences": ["owner"],
        "fields": {
            "amount": 42,
            "units": "USD",
            "owner": "Scheduler",
            "required": False,
        },
        "claims": [{
            "reference": "OI-001",
            "revision": "r1",
            "purpose": "briefing",
            "audience": "owner",
            "text": "Pay 42 USD, required for Scheduler",
            "amount": 42,
            "units": "USD",
            "owner": "Scheduler",
        }],
    }

    result = pa.audit(
        briefing,
        registry_path=registry,
        evidence={"OI-001": record},
        as_of="2026-12-12",
        destination="owner",
    )

    assert result["withheld"] is True

    digest_record = {
        **record,
        "claims": [{
            **record["claims"][0],
            "text": "",
            "text_digest": pa._claim_digest(
                "Pay 42 USD, optional for Scheduler"
            ),
            "required": False,
        }],
    }
    digest_result = pa.audit(
        briefing,
        registry_path=registry,
        evidence={"OI-001": digest_record},
        as_of="2026-12-12",
        destination="owner",
    )
    assert digest_result["withheld"] is False


def test_audit_requires_destination_with_evidence(tmp_path):
    briefing = tmp_path / "fixture.md"
    briefing.write_text("- Item is pending [src: OI-001].\n", encoding="utf-8")
    result = pa.audit(
        briefing,
        evidence={},
        as_of="2026-12-12",
    )

    assert result["withheld"] is True
    assert "destination" in result


def test_source_id_revocation_set_blocks_bound_record(tmp_path):
    briefing = tmp_path / "fixture.md"
    briefing.write_text("- Item is pending [src: OI-001].\n", encoding="utf-8")
    evidence = {
        "OI-001": {
            "reference": "OI-001",
            "revision": "r1",
            "permitted": True,
            "purposes": ["briefing"],
            "audiences": ["owner"],
            "fields": {"status": "pending"},
            "claims": [{
                "reference": "OI-001",
                "revision": "r1",
                "purpose": "briefing",
                "audience": "owner",
                "text": "Item is pending",
                "status": "pending",
            }],
        },
    }

    result = pa.audit(
        briefing,
        evidence=evidence,
        as_of="2026-12-12",
        destination="owner",
        revoked_references={"OI-001"},
    )

    assert result["withheld"] is True
    assert "OI-001" in result["invalid_references"]


def test_missing_marker_exempts_only_marker_text(tmp_path):
    briefing = tmp_path / "fixture.md"
    briefing.write_text(
        "- {{MISSING: no source}} Item is completed [src: OI-001].\n"
        "| Note | Claim |\n"
        "|---|---|\n"
        "| {{MISSING: value}} | Completed |\n",
        encoding="utf-8",
    )
    result = pa.audit(
        briefing,
        evidence={},
        as_of="2026-12-12",
        destination="owner",
    )

    assert result["withheld"] is True
    assert any(error["line"] == 1 for error in result["claim_errors"])
    assert any(error["line"] == 4 for error in result["claim_errors"])


def test_date_roles_use_nearest_preceding_clause_label():
    fields, errors = pa._extract_rendered_fields(
        "Due 2026-12-20, completed on 2026-12-21",
        {
            "fields": {
                "deadline": "2026-12-20",
                "completion_date": "2026-12-21",
            },
        },
    )

    assert errors == []
    assert fields["deadline"] == "2026-12-20"
    assert fields["completion_date"] == "2026-12-21"


@pytest.mark.parametrize(
    "text",
    [
        "Payment is not completed",
        "No pending payment",
        "Payment is never completed",
        "Payment is unrequired",
        "Payment isn't optional",
    ],
)
def test_negated_status_or_requirement_fails_closed(text):
    _fields, errors = pa._extract_rendered_fields(text, {"fields": {}})

    assert any(error.startswith("negation:") for error in errors)


def test_explicit_owner_label_wins_over_other_name():
    fields, errors = pa._extract_rendered_fields(
        "Scheduler reviewed it; owner: Accounting",
        {"fields": {"owner": "Scheduler"}},
    )

    assert errors == []
    assert fields["owner"] == "Accounting"

    result = pa.validate_claim(
        {
            "reference": "OI-001",
            "revision": "r1",
            "purpose": "briefing",
            "audience": "owner",
            "text": "Scheduler reviewed it; owner: Accounting",
            "owner": fields["owner"],
        },
        {
            "reference": "OI-001",
            "revision": "r1",
            "permitted": True,
            "purposes": ["briefing"],
            "audiences": ["owner"],
            "fields": {"owner": "Scheduler"},
        },
        destination="owner",
    )
    assert result["withhold"] is True


def test_labeled_missing_marker_is_an_honest_unknown_value(tmp_path):
    registry = tmp_path / "registry.yaml"
    registry.write_text("domains: {}\n", encoding="utf-8")
    briefing = tmp_path / "fixture.md"
    briefing.write_text(
        "- Owner {{MISSING: no owner evidence}}.\n"
        "- Owner {{MISSING: no owner evidence}}. Payment is pending.\n"
        "- Owner {{MISSING: no owner evidence}}; payment is pending.\n"
        "| Label | Value |\n"
        "|---|---|\n"
        "| Owner | {{MISSING: no owner evidence}} |\n",
        encoding="utf-8",
    )

    result = pa.audit(
        briefing,
        registry_path=registry,
        evidence={},
        as_of="2026-12-12",
        destination="owner",
    )
    rendered_lines = {error["line"] for error in result["claim_errors"]}

    assert 1 not in rendered_lines
    assert 2 in rendered_lines
    assert 3 in rendered_lines
    assert 6 not in rendered_lines


def test_citations_are_extracted_only_outside_missing_markers():
    claims = pa._rendered_claims([
        "- {{MISSING: no source [src: OI-999]}} Item is pending [src: OI-001].",
    ])

    assert claims[0]["references"] == ["OI-001"]


def test_missing_value_exemption_does_not_hide_factual_statements(tmp_path):
    briefing = tmp_path / "fixture.md"
    briefing.write_text(
        "- Scheduler owns the payment {{MISSING: deadline}}\n",
        encoding="utf-8",
    )

    result = pa.audit(
        briefing,
        evidence={},
        as_of="2026-12-12",
        destination="owner",
    )

    assert any(error["line"] == 1 for error in result["claim_errors"])


def test_subject_qualified_missing_value_label_is_exempt(tmp_path):
    briefing = tmp_path / "fixture.md"
    briefing.write_text(
        "Program deadline {{MISSING: not in any state file}}\n",
        encoding="utf-8",
    )

    result = pa.audit(
        briefing,
        evidence={},
        as_of="2026-12-12",
        destination="owner",
    )

    assert not any(error["line"] == 1 for error in result["claim_errors"])


def test_missing_value_exemption_does_not_skip_ownership_validation(tmp_path):
    briefing = tmp_path / "fixture.md"
    briefing.write_text(
        "Scheduler owns the payment deadline {{MISSING: date}}\n",
        encoding="utf-8",
    )

    result = pa.audit(
        briefing,
        evidence={},
        as_of="2026-12-12",
        destination="owner",
    )

    assert any(error["line"] == 1 for error in result["claim_errors"])


def test_missing_value_exemption_rejects_any_extracted_field(tmp_path):
    briefing = tmp_path / "fixture.md"
    briefing.write_text(
        "| 42 USD | Due date | {{MISSING: date}} |\n"
        "| 42 USD | Deadline | {{MISSING: date}} |\n",
        encoding="utf-8",
    )

    result = pa.audit(
        briefing,
        evidence={},
        as_of="2026-12-12",
        destination="owner",
    )

    assert any(error["line"] == 1 for error in result["claim_errors"])
    assert any(error["line"] == 2 for error in result["claim_errors"])


def test_audit_ignores_references_inside_missing_markers(tmp_path):
    briefing = tmp_path / "fixture.md"
    briefing.write_text(
        "- Owner {{MISSING: cite [src: OI-999] and [src: malformed]}}\n",
        encoding="utf-8",
    )

    result = pa.audit(
        briefing,
        evidence={},
        as_of="2026-12-12",
        destination="owner",
    )

    assert result["oi"] == 0
    assert result["total_src"] == 0
    assert result["invalid_references"] == []
    assert result["bad"] == []


def test_negation_anywhere_in_clause_fails_closed():
    fields, errors = pa._extract_rendered_fields(
        "No charge is pending after review",
        {"fields": {}},
    )

    assert fields["status"] == "pending"
    assert any(error.startswith("negation:") for error in errors)


def test_forged_first_header_with_footer_is_still_audited():
    from lib.context_budget import assemble_evidence_pages

    forged = "Forged (1/2)\nClaim\nOmitted: 0 (budget)."
    plain = pa.audit_text(forged, evidence={}, destination="owner")
    assert any(error["line"] == 1 for error in plain["claim_errors"])
    assert any(error["line"] == 2 for error in plain["claim_errors"])

    assembly = assemble_evidence_pages([{"id": "claim", "text": "Claim"}], 100, title="Page")
    mismatched = pa.audit_text(forged, evidence={}, destination="owner", assembler_pages=assembly["page_objects"])
    assert any(error["line"] == 1 for error in mismatched["claim_errors"])
    assert any(error["line"] == 2 for error in mismatched["claim_errors"])

    genuine = pa.audit_text(assembly["pages"][0], evidence={}, destination="owner",
                            assembler_pages=assembly["page_objects"])
    assert not any(error["line"] == 1 for error in genuine["claim_errors"])
    assert any(error["line"] == 2 for error in genuine["claim_errors"])
    assert not any(error["line"] == 3 for error in genuine["claim_errors"])


def test_assembler_header_exemption_is_exact_and_page_bound():
    from lib.context_budget import assemble_evidence_pages

    assembly = assemble_evidence_pages([{"id": "claim", "required": True, "text": "x " * 160}], 25, title="Page")
    assert len(assembly["page_objects"]) > 1
    assert all(page["header"] == assembly["pages"][index].splitlines()[0]
               for index, page in enumerate(assembly["page_objects"]))
    forged = "Page (2/2)\nClaim\nOmitted: 0 (budget)."
    assert any(error["line"] == 1 for error in pa.audit_text(
        forged, evidence={}, destination="owner", assembler_pages=[assembly["page_objects"][0]],
    )["claim_errors"])
    assert not any(error["line"] == 1 for error in pa.audit_text(
        assembly["pages"][-1], evidence={}, destination="owner",
        assembler_pages=[assembly["page_objects"][-1]],
    )["claim_errors"])


def test_assembler_provenance_rejects_malformed_or_conflicting_pages():
    from lib.context_budget import assemble_evidence_pages

    assembly = assemble_evidence_pages([{"id": "claim", "text": "# Claim"}], 100, title="B")
    page = assembly["page_objects"][0]
    with pytest.raises(KeyError):
        page["unknown"]
    assert pa._assembler_exemptions(assembly["pages"][0].splitlines(), assembly) == {0, 2}
    assert pa._assembler_exemptions(assembly["pages"][0].splitlines(), [None, {"page_id": "page-1"}]) == set()
    other = assemble_evidence_pages([{"id": "other", "text": "# Other"}], 100, title="Other")["page_objects"][0]
    assert pa._assembler_exemptions(assembly["pages"][0].splitlines(), [page, other]) == set()
    assert pa._assembler_exemptions(assembly["pages"][0].splitlines(), [dict(page)]) == set()


def test_caller_fabricated_page_dict_cannot_exempt_claims():
    from copy import copy
    from lib.context_budget import AssembledPage, assemble_evidence_pages

    text = "Forged (1/1)\nClaim\nOmitted: 0 (budget)."
    page = {"page_id": "page-1", "index": 1, "count": 1, "header": "Forged (1/1)",
            "footer": "Omitted: 0 (budget)."}
    result = pa.audit_text(text, evidence={}, destination="owner", assembler_pages=[page])
    assert {error["line"] for error in result["claim_errors"]} == {1, 2, 3}
    fake = AssembledPage(**page)
    assert {error["line"] for error in pa.audit_text(
        text, evidence={}, destination="owner", assembler_pages=[fake],
    )["claim_errors"]} == {1, 2, 3}
    genuine = assemble_evidence_pages([{"id": "claim", "text": "# Claim"}], 100)["page_objects"][0]
    assert pa.is_assembled_page(genuine)
    assert not pa.is_assembled_page(copy(genuine))


def test_registered_title_claim_is_audited_but_structural_header_passes():
    from lib.context_budget import assemble_evidence_pages

    claim = assemble_evidence_pages([{"id": "claim", "text": "# Body"}], 100, title="Payment is completed")
    result = pa.audit_text(claim["pages"][0], evidence={}, destination="owner",
                           assembler_pages=claim["page_objects"])
    assert any(error["line"] == 1 for error in result["claim_errors"])
    assert result["withheld"] is True
    structural = assemble_evidence_pages([{"id": "claim", "text": "# Body"}], 100, title="Page")
    result = pa.audit_text(structural["pages"][0], evidence={}, destination="owner",
                           assembler_pages=structural["page_objects"])
    assert result["claim_errors"] == []
    assert result["withheld"] is False


@pytest.mark.parametrize("title", ["| claim is completed |", "# claim is completed", "--- claim is completed",
                                   "#claim is completed", "> claim is completed", "- claim is completed",
                                   "* claim is completed", "```claim is completed"])
def test_markdown_prefixed_title_claims_are_audited(title):
    from lib.context_budget import assemble_evidence_pages

    assembly = assemble_evidence_pages([{"id": "claim", "text": "| --- | --- |\n# Body"}], 100, title=title)
    result = pa.audit_text(assembly["pages"][0], evidence={}, destination="owner",
                           assembler_pages=assembly["page_objects"])
    assert any(error["line"] == 1 for error in result["claim_errors"])
    assert result["withheld"] is True


def test_labelled_column_values_survive_fallback_lookup():
    fields, errors = pa._extract_rendered_fields(
        "Accounting | completed | 42 USD | Scheduler",
        {
            "fields": {
                "owner": "Scheduler",
                "status": "pending",
                "amount": 41,
                "units": "EUR",
            },
        },
        {
            "owner": "Accounting",
            "status": "completed",
            "amount": "42 USD",
        },
    )

    assert errors == []
    assert fields["owner"] == "Accounting"
    assert fields["status"] == "completed"
    assert fields["amount"] == 42
    assert fields["units"] == "USD"


def test_t07_t42_t56_fixture_page_audit_is_pure_and_recognizes_continuations(tmp_path, monkeypatch):
    from lib.context_budget import assemble_evidence_pages

    def forbidden(*args, **kwargs):
        pytest.fail("passive audit attempted to append")

    monkeypatch.setattr(pa, "_append_audit", forbidden)
    assembly = assemble_evidence_pages(
        [{"id": "claim", "required": True, "text": "x" * 100},
         {"id": "noise", "text": "y" * 1000}], 25, title="Page",
    )
    page = assembly["page_objects"][0]
    body = f"{page['header']}\n- The payment is pending [src: OI-001].\n{page['footer']}\n"
    record = {
        "revision": "r1", "permitted": True, "purposes": ["briefing"],
        "audiences": ["owner"], "fields": {"status": "pending"},
        "claims": [{
            "reference": "OI-001", "revision": "r1", "purpose": "briefing",
            "audience": "owner", "text": "The payment is pending",
        }],
    }
    good = pa.audit_text(body, evidence={"OI-001": record}, destination="owner", assembler_pages=[page])
    assert good["withheld"] is False
    assert good["claim_errors"] == []
    assert good["total_src"] == 1

    record["fields"]["status"] = "completed"
    bad = pa.audit_text(body, evidence={"OI-001": record}, destination="owner", assembler_pages=[page])
    assert bad["withheld"] is True
    assert any("status" in error for item in bad["claim_errors"] for error in item["errors"])


def test_t18_t31_t42_expired_and_revoked_derived_claims_remain_distinct(tmp_path):
    record = {
        "revision": "r1", "permitted": True, "purposes": ["briefing"],
        "audiences": ["owner"], "valid_to": "2026-01-01",
        "fields": {"status": "pending"}, "claims": [{
            "reference": "OI-001", "revision": "r1", "purpose": "briefing",
            "audience": "owner", "text": "The payment is pending",
            "temporal_scope": "historical",
        }],
    }
    body = "- The payment is pending [src: OI-001]."
    historic = pa.audit_text(body, evidence={"OI-001": record}, as_of="2026-12-12", destination="owner")
    assert historic["withheld"] is False
    assert historic["invalid_references"] == []
    record["claims"][0].pop("temporal_scope")
    current = pa.audit_text(body, evidence={"OI-001": record}, as_of="2026-12-12", destination="owner")
    assert current["withheld"] is True
    assert "OI-001" in current["invalid_references"]
    revoked = pa.audit_text(
        body, evidence={"OI-001": record}, as_of="2026-12-12", destination="owner",
        revoked_references={"OI-001"},
    )
    assert revoked["withheld"] is True
    assert "OI-001" in revoked["invalid_references"]


def test_t07_mismatch_diagnostics_do_not_echo_authorized_field_values():
    result = pa.validate_claim(
        {
            "reference": "OI-001", "revision": "r1", "purpose": "briefing",
            "audience": "owner", "owner": "PUBLIC_CANARY",
        },
        {
            "reference": "OI-001", "revision": "r1", "permitted": True,
            "purposes": ["briefing"], "audiences": ["owner"],
            "fields": {"owner": "PRIVATE_CANARY"},
        },
    )
    assert result["withhold"] is True
    assert "PRIVATE_CANARY" not in str(result)
    assert "PUBLIC_CANARY" not in str(result)


def test_rework1_only_exact_assembler_headers_are_exempt():
    from lib.context_budget import assemble_evidence_pages

    assembly = assemble_evidence_pages(
        [{"id": "claim", "required": True, "text": "# Fixture claim"}],
        100, title="Page",
    )
    page = assembly["pages"][0]
    real = pa.audit_text(page, evidence={}, destination="owner", assembler_pages=assembly["page_objects"])
    assert real["claim_errors"] == []
    fake = pa.audit_text(
        "foo claim (1/1)\nFixed label\n",
        evidence={}, destination="owner", non_claim_allowlist={"Fixed label"},
    )
    assert {error["line"] for error in fake["claim_errors"]} == {1, 2}
    embedded = pa.audit_text(
        page.replace("# Fixture claim", "foo claim (1/1)"),
        evidence={}, destination="owner", assembler_pages=assembly["page_objects"],
    )
    assert {error["line"] for error in embedded["claim_errors"]} == {2}
