"""tests/work/test_work_helpers.py — Focused tests for scripts/work/helpers.py

T3-1..5 per pay-debt.md §7.6
"""
from __future__ import annotations

import sys
from datetime import datetime, timezone, timedelta
from pathlib import Path

import pytest
import yaml

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "scripts"))

from work import helpers as work_helpers
from work.helpers import (
    _evidence_matches_goal, _parse_dt, _read_frontmatter, _read_body, _extract_section,
    _freshness_footer, work_record_assessments,
)


# ---------------------------------------------------------------------------
# T3-1: _parse_dt edge cases
# ---------------------------------------------------------------------------

class TestParseDt:
    def test_iso_with_offset(self):
        dt = _parse_dt("2026-03-24T10:00:00+00:00")
        assert dt is not None
        assert dt.year == 2026
        assert dt.tzinfo is not None

    def test_z_suffix(self):
        dt = _parse_dt("2026-03-24T10:00:00Z")
        assert dt is not None
        assert dt.year == 2026

    def test_none_input(self):
        assert _parse_dt(None) is None


def test_work_policy_helpers_reject_malformed_registry_members(tmp_path, monkeypatch):
    config_dir = tmp_path / "config"
    config_dir.mkdir()
    (config_dir / "domain_registry.yaml").write_text(
        "domains: []\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(work_helpers, "_CONFIG_DIR", config_dir)

    with pytest.raises(ValueError, match="no domains mapping"):
        work_helpers._work_record_policies()

    assert work_helpers._work_domain_from_path(
        Path("work-career.age")
    ) == "work-career"
    assert work_helpers._work_relative_path({
        "state_file": "state/personal/file.md",
    }) is None

    def test_empty_string(self):
        assert _parse_dt("") is None

    def test_invalid_format_returns_none(self):
        assert _parse_dt("not-a-date") is None

    def test_preserves_timezone(self):
        dt = _parse_dt("2026-03-24T08:30:00-05:00")
        assert dt is not None
        # Convert to UTC — should be 13:30
        utc = dt.astimezone(timezone.utc)
        assert utc.hour == 13


@pytest.mark.parametrize("name", ["work-summary.md", "program-structure.md"])
def test_journaled_derived_read_rejects_outside_work_root(tmp_path, monkeypatch, name):
    from lib import work_publication
    root = tmp_path / "state" / "work"
    root.mkdir(parents=True)
    outside = tmp_path / name
    outside.write_text("outside synthetic content", encoding="utf-8")
    calls = []
    monkeypatch.setattr(work_publication, "read_bytes", lambda path: calls.append(path) or b"inside")
    monkeypatch.setattr(work_helpers, "_WORK_STATE_DIR", root)
    assert work_helpers._work_path(outside) is False
    assert work_helpers._read_work_record_text(outside) == ""
    assert calls == []
    assert work_helpers._work_path(root / "nested" / name) is True
    assert work_helpers._read_work_record_text(root / "nested" / name) == "inside"
    assert calls == [root / "nested" / name]


def test_journaled_derived_read_rejects_parent_escape(tmp_path, monkeypatch):
    from lib import work_publication
    root = tmp_path / "state" / "work"
    root.mkdir(parents=True)
    outside = root / ".." / "work-summary.md"
    monkeypatch.setattr(work_helpers, "_WORK_STATE_DIR", root)
    monkeypatch.setattr(work_publication, "read_bytes", lambda _path: pytest.fail("outside read"))
    assert work_helpers._work_path(outside) is False
    assert work_helpers._read_work_record_text(outside) == ""


# ---------------------------------------------------------------------------
# T3-2: _read_frontmatter missing file
# ---------------------------------------------------------------------------

class TestReadFrontmatter:
    def test_missing_file_returns_empty_dict(self, tmp_path):
        result = _read_frontmatter(tmp_path / "nonexistent.md")
        assert result == {}

    def test_reads_valid_frontmatter(self, tmp_path):
        p = tmp_path / "test.md"
        p.write_text("---\ndomain: health\nlast_updated: 2026-03-24\n---\n\nbody text", encoding="utf-8")
        result = _read_frontmatter(p)
        assert result["domain"] == "health"
        assert "last_updated" in result

    def test_no_frontmatter_returns_empty(self, tmp_path):
        p = tmp_path / "plain.md"
        p.write_text("Just plain text, no frontmatter.", encoding="utf-8")
        result = _read_frontmatter(p)
        assert result == {}

    def test_malformed_frontmatter_safe(self, tmp_path):
        p = tmp_path / "bad.md"
        p.write_text("---\n: invalid: yaml: :\n---\nbody", encoding="utf-8")
        # Should not raise; returns empty or partial
        result = _read_frontmatter(p)
        assert isinstance(result, dict)


# ---------------------------------------------------------------------------
# T3-3: _read_body
# ---------------------------------------------------------------------------

class TestReadBody:
    def test_missing_file_returns_empty(self, tmp_path):
        result = _read_body(tmp_path / "nonexistent.md")
        assert result == ""

    def test_strips_frontmatter(self, tmp_path):
        p = tmp_path / "test.md"
        p.write_text("---\ndomain: test\n---\n\nActual body content.", encoding="utf-8")
        body = _read_body(p)
        assert "Actual body content." in body
        assert "domain" not in body

    def test_no_frontmatter_returns_full_content(self, tmp_path):
        p = tmp_path / "plain.md"
        p.write_text("Just plain text.", encoding="utf-8")
        body = _read_body(p)
        assert "Just plain text." in body

    def test_work_career_plaintext_is_available_on_the_work_surface(self, tmp_path):
        p = tmp_path / "work-career.md"
        p.write_text(
            "---\ndomain: work-career\n---\n\nSynthetic career evidence",
            encoding="utf-8",
        )
        assert _read_body(p) == "Synthetic career evidence"

    def test_work_career_legacy_ciphertext_is_not_decrypted(self, tmp_path, monkeypatch):
        import work.helpers as helpers

        p = tmp_path / "work-career.md"
        sealed = p.with_suffix(".md.age")
        sealed.write_bytes(b"synthetic ciphertext")
        monkeypatch.setattr(helpers, "_decrypt_work_record", lambda *_: pytest.fail("legacy ciphertext opened"))
        assert _read_body(p) == ""
        assert sealed.read_bytes() == b"synthetic ciphertext"

    def test_work_career_dual_representation_is_withheld(self, tmp_path, monkeypatch):
        import work.helpers as helpers

        p = tmp_path / "work-career.md"
        p.write_text("---\ndomain: work-career\n---\n\nPrivate plaintext", encoding="utf-8")
        p.with_name("work-career.md.age").write_bytes(b"synthetic-ciphertext")
        monkeypatch.setattr(
            helpers,
            "_decrypt_work_record",
            lambda _domain, _path: "---\ndomain: work-career\n---\n\nPrivate ciphertext",
            raising=False,
        )
        assert _read_body(p) == ""

    def test_work_career_plaintext_conflict_copy_is_withheld(
        self, tmp_path, monkeypatch
    ):
        import work.helpers as helpers

        encrypted = tmp_path / "work-career.md.age"
        encrypted.write_bytes(b"synthetic-ciphertext")
        (tmp_path / "work-career-LAPTOP-Other.md").write_text(
            "---\ndomain: work-career\n---\n\nPrivate conflict copy",
            encoding="utf-8",
        )
        monkeypatch.setattr(
            helpers,
            "_work_record_policy",
            lambda _domain: {
                "state_file": "state/work/work-career.md.age",
                "requires_vault": True,
                "command_namespace": "work",
                "requires_connectors": [],
            },
        )

        assert _read_body(encrypted) == ""
        status = helpers._assess_work_record(encrypted)
        assert status is not None
        assert status.observed_format == "conflict-copy"

    def test_declared_encrypted_work_record_is_read_only_after_verified_decrypt(self, tmp_path, monkeypatch):
        import work.helpers as helpers

        p = tmp_path / "work-career.md"
        p.with_name("work-career.md.age").write_bytes(b"synthetic-ciphertext")
        calls = []
        monkeypatch.setattr(helpers, "_work_record_policy", lambda _domain: {
            "state_file": "state/work/work-career.md.age",
            "requires_vault": True,
            "command_namespace": "work",
        })

        def _run(command, **kwargs):
            calls.append((command, kwargs))
            return helpers.subprocess.CompletedProcess(
                command,
                0,
                stdout="---\ndomain: work-career\n---\n\nVerified synthetic evidence",
                stderr="",
            )

        monkeypatch.setattr(helpers.subprocess, "run", _run)
        assert "Verified synthetic evidence" in _read_body(p)
        assert calls[0][0][-3:] == ["work-career", "--state-dir", str(tmp_path)]
        assert calls[0][1]["capture_output"] is True

    def test_work_people_plaintext_remains_available(self, tmp_path):
        p = tmp_path / "work-people.md"
        p.write_text("---\ndomain: work-people\n---\n\nSynthetic collaborator", encoding="utf-8")
        assert "Synthetic collaborator" in _read_body(p)

    def test_work_people_ciphertext_without_plaintext_is_withheld(self, tmp_path):
        p = tmp_path / "work-people.md"
        p.with_name("work-people.md.age").write_bytes(b"unexpected-ciphertext")
        assert _read_body(p) == ""

    def test_work_decrypt_placeholder_is_withheld(self, tmp_path, monkeypatch):
        import work.helpers as helpers

        p = tmp_path / "work-career.md"
        p.with_name("work-career.md.age").write_bytes(b"synthetic-ciphertext")
        monkeypatch.setattr(helpers, "_work_record_policy", lambda _domain: {
            "state_file": "state/work/work-career.md.age",
            "requires_vault": True,
            "command_namespace": "work",
        })
        monkeypatch.setattr(
            helpers,
            "_decrypt_work_record",
            lambda _domain, _path: (
                "---\ndomain: work-career\n---\n\nNot yet populated. "
                "Run /work refresh."
            ),
            raising=False,
        )
        assert _read_body(p) == ""

    def test_work_policy_conflict_is_withheld(self, tmp_path, monkeypatch):
        import work.helpers as helpers

        p = tmp_path / "work-people.md"
        p.write_text("---\ndomain: work-people\n---\n\nConflicted content", encoding="utf-8")
        monkeypatch.setattr(
            helpers,
            "_work_record_policy",
            lambda _domain: {
                "state_file": "state/work/work-people.md",
                "requires_vault": True,
                "command_namespace": "work",
                "requires_connectors": [],
            },
        )
        assert _read_body(p) == ""

    def test_work_record_assessment_reports_custody_without_content(self, tmp_path):
        import work.helpers as helpers

        p = tmp_path / "work-people.md"
        p.write_text(
            "---\ndomain: work-people\nlast_updated: 2026-01-01T00:00:00+00:00\n"
            "---\n\nSynthetic collaborator",
            encoding="utf-8",
        )
        status = helpers._assess_work_record(p)
        assert status is not None
        assert status.resolved_authority == "work"
        assert status.observed_format == "plaintext"
        assert status.availability == "available"
        assert status.recognized_provider == "workiq_bridge"
        assert "Synthetic" not in repr(status)

    def test_work_path_is_withheld_when_registry_cannot_be_loaded(
        self, tmp_path, monkeypatch
    ):
        import work.helpers as helpers

        p = tmp_path / "work-people.md"
        p.write_text("---\ndomain: work-people\n---\n\nPrivate content", encoding="utf-8")
        monkeypatch.setattr(helpers, "_work_record_policies", lambda: (_ for _ in ()).throw(
            OSError("registry unavailable")
        ))

        assert _read_body(p) == ""
        assert _read_frontmatter(p) == {}

    @pytest.mark.parametrize("namespace", [None, "personal"])
    def test_work_path_missing_or_misclassified_entry_is_withheld(
        self, tmp_path, monkeypatch, namespace
    ):
        import work.helpers as helpers

        state_dir = tmp_path / "state" / "work"
        state_dir.mkdir(parents=True)
        record = state_dir / "work-unresolved.md"
        record.write_text(
            "---\ndomain: work-unresolved\n---\n\nPrivate unresolved content",
            encoding="utf-8",
        )
        config_dir = tmp_path / "config"
        config_dir.mkdir()
        domains = {
            "work-known": {
                "state_file": "state/work/work-known.md",
                "requires_vault": False,
                "command_namespace": "work",
            }
        }
        if namespace is not None:
            domains["work-unresolved"] = {
                "state_file": "state/work/work-unresolved.md",
                "requires_vault": False,
                "command_namespace": namespace,
            }
        (config_dir / "domain_registry.yaml").write_text(
            yaml.safe_dump({"domains": domains}),
            encoding="utf-8",
        )
        monkeypatch.setattr(helpers, "_CONFIG_DIR", config_dir)

        assert _read_body(record) == ""
        assert _read_frontmatter(record) == {}

    def test_declared_nested_work_path_does_not_probe_other_locations(
        self, tmp_path, monkeypatch
    ):
        import work.helpers as helpers

        state_dir = tmp_path / "state" / "work"
        nested = state_dir / "nested"
        nested.mkdir(parents=True)
        declared = nested / "work-people.md"
        declared.write_text(
            "---\ndomain: work-people\n---\n\nDeclared nested content",
            encoding="utf-8",
        )
        guessed = state_dir / "work-people.md"
        guessed.write_text(
            "---\ndomain: work-people\n---\n\nGuessed root content",
            encoding="utf-8",
        )
        monkeypatch.setattr(
            helpers,
            "_work_record_policy",
            lambda _domain: {
                "state_file": "state/work/nested/work-people.md",
                "requires_vault": False,
                "command_namespace": "work",
                "requires_connectors": [],
            },
        )

        assert "Declared nested content" in _read_body(declared)
        assert _read_body(guessed) == ""

    def test_work_path_is_withheld_while_conflict_copy_exists(
        self, tmp_path, monkeypatch
    ):
        import work.helpers as helpers

        p = tmp_path / "work-people.md"
        p.write_text("---\ndomain: work-people\n---\n\nCanonical", encoding="utf-8")
        p.with_name("work-people-LAPTOP-Other.md").write_text(
            "---\ndomain: work-people\n---\n\nConflict",
            encoding="utf-8",
        )
        monkeypatch.setattr(
            helpers,
            "_work_record_policy",
            lambda _domain: {
                "state_file": "state/work/work-people.md",
                "requires_vault": False,
                "command_namespace": "work",
                "requires_connectors": [],
            },
        )

        assert _read_body(p) == ""

    def test_work_path_is_withheld_when_conflict_scan_is_unresolved(
        self, tmp_path, monkeypatch
    ):
        import lib.sync_conflicts as sync_conflicts
        import work.helpers as helpers

        p = tmp_path / "work-people.md"
        p.write_text("---\ndomain: work-people\n---\n\nCanonical", encoding="utf-8")
        monkeypatch.setattr(
            helpers,
            "_work_record_policy",
            lambda _domain: {
                "state_file": "state/work/work-people.md",
                "requires_vault": False,
                "command_namespace": "work",
                "requires_connectors": [],
            },
        )
        monkeypatch.setattr(
            sync_conflicts,
            "find_conflicts",
            lambda *_args, **_kwargs: (_ for _ in ()).throw(
                sync_conflicts.ConflictScanUnknown("synthetic scan failure")
            ),
        )

        assert _read_body(p) == ""

    def test_work_record_assessments_preserve_nested_declared_path(
        self, tmp_path, monkeypatch
    ):
        import work.helpers as helpers

        nested = tmp_path / "nested"
        nested.mkdir()
        (nested / "work-people.md").write_text(
            "---\ndomain: work-people\n---\n\nSynthetic nested collaborator",
            encoding="utf-8",
        )
        monkeypatch.setattr(
            helpers,
            "_work_record_policies",
            lambda: {
                "work-people": {
                    "state_file": "state/work/nested/work-people.md",
                    "requires_vault": False,
                    "command_namespace": "work",
                    "requires_connectors": [],
                }
            },
        )

        status = work_record_assessments(tmp_path)
        assert len(status) == 1
        assert status[0].availability == "available"


class TestSyntheticVaultCustody:
    def test_vault_reports_both_copies_without_reading_plaintext(
        self, tmp_path, monkeypatch
    ):
        import vault

        root = tmp_path / "repo"
        encrypted = root / "state" / "work" / "work-career.md.age"
        plaintext = encrypted.with_suffix("")
        encrypted.parent.mkdir(parents=True)
        encrypted.write_bytes(b"synthetic-ciphertext")
        plaintext.write_text("private plaintext", encoding="utf-8")
        monkeypatch.setitem(vault._config, "ARTHA_DIR", root)
        monkeypatch.setitem(vault._config, "STATE_DIR", root / "state")
        monkeypatch.setattr(
            vault,
            "_load_sensitive_records",
            lambda: {
                "work-career": {
                    "state_file": "state/work/work-career.md.age",
                    "requires_vault": True,
                }
            },
        )
        monkeypatch.setattr(
            vault,
            "check_file_readable",
            lambda _path: (_ for _ in ()).throw(
                AssertionError("plaintext sibling was opened")
            ),
        )

        results = vault.check_all_sensitive()
        assert results[0]["readable"] is False
        assert results[0]["reason"] == "both_copies_present"

    def test_vault_enumerates_nested_declared_work_record(
        self, tmp_path, monkeypatch
    ):
        import vault

        root = tmp_path / "repo"
        state = root / "state"
        encrypted = state / "work" / "nested" / "work-career.md.age"
        encrypted.parent.mkdir(parents=True)
        encrypted.write_bytes(b"synthetic-ciphertext")
        monkeypatch.setitem(vault._config, "ARTHA_DIR", root)
        monkeypatch.setitem(vault._config, "STATE_DIR", state)
        monkeypatch.setattr(
            vault,
            "_load_sensitive_records",
            lambda: {
                "work-career": {
                    "state_file": "state/work/nested/work-career.md.age",
                    "requires_vault": True,
                }
            },
        )

        results = vault.check_all_sensitive()
        assert results == [{
            "readable": True,
            "path": "state/work/nested/work-career.md",
            "sealed": True,
        }]

    def test_policy_enforcement_rejects_wrong_nested_work_custody(
        self, tmp_path, monkeypatch
    ):
        from preflight import runtime_checks

        config = tmp_path / "config"
        config.mkdir()
        (config / "domain_registry.yaml").write_text(
            yaml.safe_dump({
                "domains": {
                    "work-career": {
                        "state_file": "state/personal/work-career.md.age",
                        "requires_vault": True,
                        "command_namespace": "work",
                    }
                }
            }),
            encoding="utf-8",
        )
        monkeypatch.setattr(runtime_checks, "ARTHA_DIR", tmp_path)

        result = runtime_checks.check_vault_policy_enforcement()
        assert result.passed is False
        assert "outside state/work" in result.message

    def test_policy_enforcement_accepts_declared_nested_work_path(
        self, tmp_path, monkeypatch
    ):
        from preflight import runtime_checks

        config = tmp_path / "config"
        config.mkdir()
        (config / "domain_registry.yaml").write_text(
            yaml.safe_dump({
                "domains": {
                    "work-career": {
                        "state_file": "state/work/nested/work-career.md.age",
                        "requires_vault": True,
                        "command_namespace": "work",
                    }
                }
            }),
            encoding="utf-8",
        )
        monkeypatch.setattr(runtime_checks, "ARTHA_DIR", tmp_path)

        result = runtime_checks.check_vault_policy_enforcement()
        assert result.passed is True



# ---------------------------------------------------------------------------
# T3-4: _freshness_footer multi-domain
# ---------------------------------------------------------------------------

class TestFreshnessFooter:
    def _write_domain(self, state_dir: Path, domain: str) -> None:
        """Write a state file with last_updated so _freshness_footer can pick it up."""
        ts = (datetime.now(timezone.utc) - timedelta(hours=2)).isoformat()
        p = state_dir / f"{domain}.md"
        p.write_text(f"---\nlast_updated: {ts}\n---\n\nBody.\n", encoding="utf-8")

    def test_single_domain(self, tmp_path):
        import work.helpers
        orig = work.helpers._WORK_STATE_DIR
        work.helpers._WORK_STATE_DIR = tmp_path
        self._write_domain(tmp_path, "work-calendar")
        try:
            footer = _freshness_footer(["work-calendar"])
            # domain.split('-')[1] = "calendar" — check for that token
            assert "calendar" in footer
        finally:
            work.helpers._WORK_STATE_DIR = orig

    def test_multi_domain_all_included(self, tmp_path):
        import work.helpers
        orig = work.helpers._WORK_STATE_DIR
        work.helpers._WORK_STATE_DIR = tmp_path
        for domain in ["work-calendar", "work-projects", "work-people"]:
            self._write_domain(tmp_path, domain)
        try:
            footer = _freshness_footer(["work-calendar", "work-projects", "work-people"])
            assert "calendar" in footer
            assert "projects" in footer
        finally:
            work.helpers._WORK_STATE_DIR = orig

    def test_empty_domain_list(self, tmp_path):
        import work.helpers
        orig = work.helpers._WORK_STATE_DIR
        work.helpers._WORK_STATE_DIR = tmp_path
        try:
            footer = _freshness_footer([])
            assert isinstance(footer, str)
        finally:
            work.helpers._WORK_STATE_DIR = orig


# ---------------------------------------------------------------------------
# T3-5: _extract_section
# ---------------------------------------------------------------------------

class TestExtractSection:
    def test_extracts_section_content(self):
        body = "## Alpha\nContent A\n## Beta\nContent B\n"
        result = _extract_section(body, "Alpha")
        assert "Content A" in result
        assert "Content B" not in result

    def test_missing_section_returns_empty(self):
        body = "## Alpha\nContent A\n"
        result = _extract_section(body, "Gamma")
        assert result == ""

    def test_section_at_end_of_file(self):
        body = "## Alpha\nLine 1\n## Beta\nLast section body\n"
        result = _extract_section(body, "Beta")
        assert "Last section body" in result


class TestGoalEvidenceAttribution:
    def test_bare_goal_id_in_prose_does_not_match(self):
        assert not _evidence_matches_goal(
            {"id": "G1"},
            "The result was not linked to G1 and remains unrelated.",
        )

    def test_structured_goal_field_matches(self):
        assert _evidence_matches_goal(
            {"id": "G1"},
            "Synthetic proof [Goal ID: G1]",
        )

    def test_goal_id_suffix_of_field_name_does_not_match(self):
        assert not _evidence_matches_goal(
            {"id": "G1"},
            "Synthetic proof [not_goal_id: G1]",
        )
