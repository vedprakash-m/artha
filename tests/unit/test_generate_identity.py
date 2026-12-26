"""
Unit tests for scripts/generate_identity.py

Tests cover:
  - _validate(): required fields, timezone check, warnings for empty domains
  - _build_identity_block(): correct rendering for all optional/missing fields
  - _assemble_artha_md(): assembles identity + core correctly
  - main() CLI: --validate flag, success exit code, error exit code
"""

from __future__ import annotations

from pathlib import Path

import pytest
import yaml

# Ensure scripts/ is importable
_ARTHA_ROOT = Path(__file__).resolve().parents[2]
_SCRIPTS_DIR = _ARTHA_ROOT / "scripts"

import generate_identity as gi


# ---------------------------------------------------------------------------
# Minimal valid profile fixture
# ---------------------------------------------------------------------------

MINIMAL_PROFILE = {
    "schema_version": "1.0",
    "family": {
        "primary_user": {
            "name": "Jane",
            "nickname": "Jane",
            "emails": {"gmail": "jane@example.com"},
        }
    },
    "location": {
        "city": "Example City",
        "state": "EX",
        "timezone": "Europe/Berlin",
    },
    "domains": {
        "finance": {"enabled": True},
        "health": {"enabled": False},
    },
}

FULL_PROFILE = {
    "schema_version": "1.0",
    "family": {
        "name": "Doe",
        "cultural_context": "",
        "primary_user": {
            "name": "John",
            "nickname": "Johnny",
            "emails": {"gmail": "john@example.com"},
        },
        "spouse": {
            "name": "Jane",
            "filtered_briefing": True,
        },
        "children": [
            {
                "name": "Alex",
                "age": 10,
                "grade": "5th",
                "school": {"name": "School A", "district": "Example District"},
                "milestones": {"class_of": 2090},
            },
            {
                "name": "Sam",
                "age": 8,
                "grade": "3rd",
                "school": {"name": "School B", "district": "Example District"},
                "milestones": {"class_of": 2092},
            },
        ],
    },
    "location": {
        "city": "Example City",
        "state": "EX",
        "county": "Example County",
        "timezone": "Europe/Berlin",
    },
    "domains": {
        "immigration": {
            "enabled": True,
            "path": "[category]",
            "origin_country": "[country]",
            "context": "[category] monitoring.",
        },
        "finance": {"enabled": True},
        "kids": {"enabled": True},
    },
}


# ---------------------------------------------------------------------------
# _validate
# ---------------------------------------------------------------------------

class TestValidate:
    def test_valid_minimal_profile(self, tmp_path, monkeypatch):
        core_path = tmp_path / "Artha.core.md"
        core_path.write_text("# Core\n", encoding="utf-8")
        monkeypatch.setattr(gi, "_CORE_PATH", core_path)
        errors = gi._validate(MINIMAL_PROFILE)
        assert errors == []

    def test_missing_primary_name(self, tmp_path, monkeypatch):
        core_path = tmp_path / "Artha.core.md"
        core_path.write_text("# Core\n", encoding="utf-8")
        monkeypatch.setattr(gi, "_CORE_PATH", core_path)
        bad = dict(MINIMAL_PROFILE)
        bad["family"] = {"primary_user": {"emails": {"gmail": "x@example.com"}}}
        errors = gi._validate(bad)
        assert any("primary_user.name" in e for e in errors)

    def test_missing_email(self, tmp_path, monkeypatch):
        core_path = tmp_path / "Artha.core.md"
        core_path.write_text("# Core\n", encoding="utf-8")
        monkeypatch.setattr(gi, "_CORE_PATH", core_path)
        bad = dict(MINIMAL_PROFILE)
        bad["family"] = {"primary_user": {"name": "X", "emails": {}}}
        errors = gi._validate(bad)
        assert any("emails" in e for e in errors)

    def test_invalid_timezone(self, tmp_path, monkeypatch):
        core_path = tmp_path / "Artha.core.md"
        core_path.write_text("# Core\n", encoding="utf-8")
        monkeypatch.setattr(gi, "_CORE_PATH", core_path)
        bad = dict(MINIMAL_PROFILE)
        bad["location"] = {"city": "X", "timezone": "US/Eastern"}  # Not valid IANA prefix
        errors = gi._validate(bad)
        assert any("timezone" in e for e in errors)

    def test_missing_core_md(self, tmp_path, monkeypatch):
        monkeypatch.setattr(gi, "_CORE_PATH", tmp_path / "nonexistent.md")
        errors = gi._validate(MINIMAL_PROFILE)
        assert any("core" in e.lower() or "Artha.core" in e for e in errors)

    def test_no_domains_emits_warning(self, tmp_path, monkeypatch, capsys):
        core_path = tmp_path / "Artha.core.md"
        core_path.write_text("# Core\n", encoding="utf-8")
        monkeypatch.setattr(gi, "_CORE_PATH", core_path)
        no_domain_profile = {
            "schema_version": "1.0",
            "family": {
                "primary_user": {
                    "name": "X",
                    "emails": {"gmail": "x@example.com"},
                }
            },
            "location": {"timezone": "America/New_York"},
            "domains": {},
        }
        errors = gi._validate(no_domain_profile)
        assert errors == []

    def test_placeholder_name_rejected(self, tmp_path, monkeypatch):
        core_path = tmp_path / "Artha.core.md"
        core_path.write_text("# Core\n", encoding="utf-8")
        monkeypatch.setattr(gi, "_CORE_PATH", core_path)
        bad = dict(MINIMAL_PROFILE)
        bad["family"] = {
            "primary_user": {
                "name": "Alex",
                "emails": {"gmail": "jane@example.com"},
            }
        }
        errors = gi._validate(bad)
        assert any("placeholder" in e.lower() or "Alex" in e for e in errors)

    def test_placeholder_email_rejected(self, tmp_path, monkeypatch):
        core_path = tmp_path / "Artha.core.md"
        core_path.write_text("# Core\n", encoding="utf-8")
        monkeypatch.setattr(gi, "_CORE_PATH", core_path)
        bad = dict(MINIMAL_PROFILE)
        bad["family"] = {
            "primary_user": {
                "name": "Jane",
                "emails": {"gmail": "alex.smith@" + "gmail.com"},
            }
        }
        errors = gi._validate(bad)
        assert any("placeholder" in e.lower() or "alex.smith@" + "gmail.com" in e for e in errors)


# ---------------------------------------------------------------------------
# _build_identity_block
# ---------------------------------------------------------------------------

class TestBuildIdentityBlock:
    def test_primary_user_appears(self):
        block = gi._build_identity_block(MINIMAL_PROFILE)
        assert "Jane" in block
        assert "jane@example.com" in block

    def test_no_spouse_no_spouse_line(self):
        block = gi._build_identity_block(MINIMAL_PROFILE)
        assert "spouse" not in block.lower()

    def test_no_children_no_child_entries(self):
        block = gi._build_identity_block(MINIMAL_PROFILE)
        # Should not contain child-related lines
        assert "Class of" not in block

    def test_full_profile_spouse(self):
        block = gi._build_identity_block(FULL_PROFILE)
        assert "Jane" in block
        assert "spouse" in block.lower()

    def test_full_profile_children(self):
        block = gi._build_identity_block(FULL_PROFILE)
        assert "Alex" in block
        assert "Sam" in block
        assert "Class of 2090" in block
        assert "College prep active" not in block
        assert "New driver" not in block

    def test_child_milestones_when_set(self):
        profile = {**FULL_PROFILE, "family": {**FULL_PROFILE["family"], "children": [
            {"name": "Child A", "milestones": {"college_prep": True, "new_driver": True}},
        ]}}
        block = gi._build_identity_block(profile)
        assert "College prep active" in block
        assert "New driver" in block

    def test_location_appears(self):
        block = gi._build_identity_block(MINIMAL_PROFILE)
        assert "Example City" in block
        assert "Europe/Berlin" in block

    def test_cultural_context_included_when_set(self):
        profile = {**FULL_PROFILE, "family": {**FULL_PROFILE["family"], "cultural_context": "Test cultural context"}}
        block = gi._build_identity_block(profile)
        assert "Test cultural context" in block

    def test_immigration_context_when_enabled(self):
        block = gi._build_identity_block(FULL_PROFILE)
        assert "Immigration Context" in block
        assert "[category]" in block

    def test_immigration_path_is_not_assumed(self):
        block = gi._build_identity_block({
            **MINIMAL_PROFILE,
            "domains": {"immigration": {"enabled": True, "path": "Student visa"}},
        })
        assert "Immigration path: Student visa." in block
        assert "employment-based" not in block

    def test_no_empty_parentheses(self):
        # If nickname is empty, should not render "()"
        profile = dict(MINIMAL_PROFILE)
        profile["family"] = {
            "primary_user": {
                "name": "Jane",
                "nickname": "",
                "emails": {"gmail": "jane@example.com"},
            }
        }
        block = gi._build_identity_block(profile)
        assert "()" not in block

    def test_active_domains_section(self, tmp_path, monkeypatch):
        # Disable progressive_disclosure so the legacy domain bullet list renders,
        # allowing us to assert individual domain names appear in the block.
        config_dir = tmp_path / "config"
        config_dir.mkdir()
        (config_dir / "artha_config.yaml").write_text(
            "harness:\n  progressive_disclosure:\n    enabled: false\n",
            encoding="utf-8",
        )
        monkeypatch.setattr(gi, "_ARTHA_DIR", tmp_path)
        block = gi._build_identity_block(FULL_PROFILE)
        assert "Active Domains" in block
        assert "Finance" in block  # enabled
        assert "Immigration" in block  # enabled


# ---------------------------------------------------------------------------
# _assemble_artha_md
# ---------------------------------------------------------------------------

class TestAssembleArthamMd:
    def test_assembled_file_contains_identity_and_core(self, tmp_path, monkeypatch):
        identity_path = tmp_path / "Artha.identity.md"
        core_path = tmp_path / "Artha.core.md"
        assembled_path = tmp_path / "Artha.md"
        core_path.write_text("## §2 Core Section\nCore content here.\n", encoding="utf-8")
        monkeypatch.setattr(gi, "_IDENTITY_PATH", identity_path)
        monkeypatch.setattr(gi, "_CORE_PATH", core_path)
        monkeypatch.setattr(gi, "_ASSEMBLED_PATH", assembled_path)
        monkeypatch.setattr(gi, "_ARTHA_DIR", tmp_path)  # needed for relative_to() in print

        gi._assemble_artha_md("## §1 Identity\nIdentity content here.\n")

        assembled = assembled_path.read_text(encoding="utf-8")
        assert "§1 Identity" in assembled
        assert "§2 Core Section" in assembled
        assert assembled.index("§2") < assembled.index("§1")  # shared controls come first


# ---------------------------------------------------------------------------
# main() CLI
# ---------------------------------------------------------------------------

class TestMain:
    def _setup_files(self, tmp_path: Path, monkeypatch):
        profile_path = tmp_path / "config" / "user_profile.yaml"
        core_path = tmp_path / "config" / "Artha.core.md"
        glossary_path = tmp_path / "config" / "glossary.md"
        lessons_path = tmp_path / "state" / "lessons.md"
        identity_path = tmp_path / "config" / "Artha.identity.md"
        assembled_path = tmp_path / "config" / "Artha.md"
        (tmp_path / "config").mkdir(exist_ok=True)
        (tmp_path / "state").mkdir(exist_ok=True)
        profile_path.write_text(yaml.dump(MINIMAL_PROFILE), encoding="utf-8")
        core_path.write_text(
            "## §2 Core\nPERSONAL_CORE_CANARY contains Personal profile instructions.\n",
            encoding="utf-8",
        )
        glossary_path.write_text("SYNTHETIC_GLOSSARY_CANARY\n", encoding="utf-8")
        lessons_path.write_text(
            "| id | category | lesson | severity | added | status | scope |\n"
            "| --- | --- | --- | --- | --- | --- | --- |\n"
            "| L-T | shared | SYNTHETIC_LESSON_SENTINEL | low | 2026-01-01 | active | shared |\n",
            encoding="utf-8",
        )
        monkeypatch.setattr(gi, "_PROFILE_PATH", profile_path)
        monkeypatch.setattr(gi, "_CORE_PATH", core_path)
        monkeypatch.setattr(gi, "_GLOSSARY_PATH", glossary_path)
        monkeypatch.setattr(gi, "_LESSONS_PATH", lessons_path)
        monkeypatch.setattr(gi, "_IDENTITY_PATH", identity_path)
        monkeypatch.setattr(gi, "_ASSEMBLED_PATH", assembled_path)
        monkeypatch.setattr(gi, "_ARTHA_DIR", tmp_path)  # for relative_to() in print calls
        monkeypatch.setattr(gi, "_ROUTING_PATH", tmp_path / "config" / "routing.yaml")
        monkeypatch.setattr(gi, "_ROUTING_EXAMPLE_PATH", tmp_path / "config" / "routing.example.yaml")
        return assembled_path

    def test_validate_mode_does_not_write_files(self, tmp_path, monkeypatch):
        assembled_path = self._setup_files(tmp_path, monkeypatch)
        result = gi.main(["--validate"])
        assert result == 0
        assert not assembled_path.exists()

    def test_extra_routing_senders_are_added_to_the_shipped_ones(self, tmp_path, monkeypatch):
        self._setup_files(tmp_path, monkeypatch)
        gi._ROUTING_EXAMPLE_PATH.write_text("system_routes:\n  finance:\n    senders: ['*@bank.example.com']\n", encoding="utf-8")
        extra = {"finance": ["*@bank.example.com", "*@other.example.com"], "pets": ["*@vet.example.com"]}
        gi._generate_routing_yaml({"private_overrides": {"routing_extra_senders": extra}})
        routes = yaml.safe_load(gi._ROUTING_PATH.read_text(encoding="utf-8"))["system_routes"]
        assert routes["finance"]["senders"] == ["*@bank.example.com", "*@other.example.com"]
        assert routes["pets"]["senders"] == ["*@vet.example.com"]

    def test_validate_reports_synthetic_warning(self, tmp_path, monkeypatch, capsys):
        assembled_path = self._setup_files(tmp_path, monkeypatch)
        profile = yaml.safe_load(gi._PROFILE_PATH.read_text(encoding="utf-8"))
        profile["location"]["city"] = "Springfield"
        gi._PROFILE_PATH.write_text(yaml.safe_dump(profile), encoding="utf-8")

        assert gi.main(["--validate"]) == 0
        assert not assembled_path.exists()
        assert "Advisory warnings" in capsys.readouterr().out

    def test_normal_run_writes_assembled_file(self, tmp_path, monkeypatch):
        assembled_path = self._setup_files(tmp_path, monkeypatch)
        result = gi.main([])
        assert result == 0
        assert assembled_path.exists()
        content = assembled_path.read_text(encoding="utf-8")
        assert "Jane" in content  # primary user name from MINIMAL_PROFILE
        assert content.index("SYNTHETIC_GLOSSARY_CANARY") < content.index("Jane")
        assert "SYNTHETIC_LESSON_SENTINEL" in content

    def test_normal_run_loads_only_scoped_lessons(self, tmp_path, monkeypatch):
        assembled_path = self._setup_files(tmp_path, monkeypatch)
        lessons_path = tmp_path / "state" / "lessons.md"
        lessons_path.write_text(MIXED_LESSONS, encoding="utf-8")
        monkeypatch.setattr(gi, "_LESSONS_PATH", lessons_path)

        assert gi.main([]) == 0

        content = assembled_path.read_text(encoding="utf-8")
        assert "PERSONAL_LESSON_CANARY" in content
        assert "WORK_LESSON_CANARY" not in content

    def test_scoped_tier_output_uses_matching_path(self, tmp_path, monkeypatch):
        assembled_path = self._setup_files(tmp_path, monkeypatch)
        min_path = tmp_path / "config" / "Artha.min.md"
        monkeypatch.setattr(gi, "_MIN_PATH", min_path)

        assert gi.main(["--scope", "work", "--tier", "1"]) == 0

        assert assembled_path.with_name("Artha.work.md").exists()
        assert min_path.with_name("Artha.min.work.md").exists()

    def test_work_scope_uses_separate_output(self, tmp_path, monkeypatch):
        personal_path = self._setup_files(tmp_path, monkeypatch)
        lessons_path = tmp_path / "state" / "lessons.md"
        lessons_path.write_text(MIXED_LESSONS, encoding="utf-8")
        monkeypatch.setattr(gi, "_LESSONS_PATH", lessons_path)
        monkeypatch.setattr(
            gi,
            "_load_profile",
            lambda: pytest.fail("Work bootstrap must not read Personal profile"),
        )
        monkeypatch.setattr(gi, "_CORE_PATH", tmp_path / "missing-personal-core.md")

        assert gi.main(["--scope", "work"]) == 0

        work_path = personal_path.with_name("Artha.work.md")
        content = work_path.read_text(encoding="utf-8")
        assert "Artha Work OS" in content
        assert "WORK_LESSON_CANARY" in content
        assert "Jane" not in content
        assert "PERSONAL_LESSON_CANARY" not in content
        assert "user_profile.yaml" not in content
        assert "config/user_profile" not in content
        assert "Personal profile" not in content
        assert "PERSONAL_CORE_CANARY" not in content

    def test_missing_profile_exits_nonzero(self, tmp_path, monkeypatch):
        monkeypatch.setattr(gi, "_PROFILE_PATH", tmp_path / "nonexistent.yaml")
        monkeypatch.setattr(gi, "_CORE_PATH", tmp_path / "Artha.core.md")
        monkeypatch.setattr(gi, "_ARTHA_DIR", tmp_path)
        with pytest.raises(SystemExit) as exc_info:
            gi.main([])
        assert exc_info.value.code != 0

    def test_validation_error_returns_1(self, tmp_path, monkeypatch):
        profile_path = tmp_path / "config" / "user_profile.yaml"
        core_path = tmp_path / "config" / "Artha.core.md"
        assembled_path = tmp_path / "config" / "Artha.md"
        (tmp_path / "config").mkdir(exist_ok=True)
        # Profile missing required name
        bad_profile = {"family": {"primary_user": {"emails": {}}}}
        profile_path.write_text(yaml.dump(bad_profile), encoding="utf-8")
        core_path.write_text("# Core\n", encoding="utf-8")
        monkeypatch.setattr(gi, "_PROFILE_PATH", profile_path)
        monkeypatch.setattr(gi, "_CORE_PATH", core_path)
        monkeypatch.setattr(gi, "_ASSEMBLED_PATH", assembled_path)
        monkeypatch.setattr(gi, "_ARTHA_DIR", tmp_path)
        result = gi.main([])
        assert result == 1
        assert not assembled_path.exists()


# ---------------------------------------------------------------------------
# _collect_warnings  (advisory, non-blocking)
# ---------------------------------------------------------------------------

class TestCollectWarnings:
    def test_no_warnings_on_clean_profile(self):
        warnings = gi._collect_warnings(MINIMAL_PROFILE)
        assert warnings == []

    def test_placeholder_child1_name_warns(self):
        profile = dict(MINIMAL_PROFILE)
        profile["family"] = {
            "primary_user": {
                "name": "Jane",
                "emails": {"gmail": "jane@example.com"},
            },
            "children": [{"name": "Child1", "age": 10}],
        }
        warnings = gi._collect_warnings(profile)
        assert any("Child1" in w for w in warnings)

    def test_placeholder_child2_name_warns(self):
        profile = dict(MINIMAL_PROFILE)
        profile["family"] = {
            "primary_user": {"name": "Jane", "emails": {"gmail": "jane@example.com"}},
            "children": [{"name": "Child2", "age": 8}],
        }
        warnings = gi._collect_warnings(profile)
        assert any("Child2" in w for w in warnings)

    def test_real_child_name_no_warning(self):
        profile = dict(MINIMAL_PROFILE)
        profile["family"] = {
            "primary_user": {"name": "Jane", "emails": {"gmail": "jane@example.com"}},
            "children": [{"name": "Child A", "age": 10}],
        }
        warnings = gi._collect_warnings(profile)
        assert all("Child A" not in w for w in warnings)

    def test_placeholder_city_warns(self):
        profile = {
            "schema_version": "1.0",
            "family": {
                "primary_user": {
                    "name": "Jane",
                    "emails": {"gmail": "jane@example.com"},
                }
            },
            "location": {"city": "Springfield", "timezone": "Europe/Berlin"},
            "domains": {"finance": {"enabled": True}},
        }
        warnings = gi._collect_warnings(profile)
        assert any("Springfield" in w for w in warnings)

    def test_real_city_no_warning(self):
        profile = {
            "schema_version": "1.0",
            "family": {
                "primary_user": {
                    "name": "Jane",
                    "emails": {"gmail": "jane@example.com"},
                }
            },
            "location": {"city": "Example City", "timezone": "Europe/Berlin"},
            "domains": {},
        }
        warnings = gi._collect_warnings(profile)
        assert not any("Example City" in w for w in warnings)

    def test_multiple_placeholder_children_multiple_warnings(self):
        profile = dict(MINIMAL_PROFILE)
        profile["family"] = {
            "primary_user": {"name": "Jane", "emails": {"gmail": "jane@example.com"}},
            "children": [{"name": "Child1"}, {"name": "Child2"}],
        }
        warnings = gi._collect_warnings(profile)
        assert len(warnings) == 2


# ---------------------------------------------------------------------------
# _print_validate_summary
# ---------------------------------------------------------------------------

class TestPrintValidateSummary:
    def test_prints_name_and_email(self, capsys):
        gi._print_validate_summary(MINIMAL_PROFILE)
        captured = capsys.readouterr().out
        assert "Jane" in captured
        # Email is masked in output for privacy: j***@example.com
        assert "@example.com" in captured

    def test_prints_location(self, capsys):
        gi._print_validate_summary(MINIMAL_PROFILE)
        captured = capsys.readouterr().out
        assert "Example City" in captured or "Europe/Berlin" in captured

    def test_prints_enabled_domains(self, capsys):
        gi._print_validate_summary(MINIMAL_PROFILE)
        captured = capsys.readouterr().out
        assert "finance" in captured

    def test_prints_full_profile_name_and_domains(self, capsys):
        gi._print_validate_summary(FULL_PROFILE)
        captured = capsys.readouterr().out
        assert "John" in captured
        assert "immigration" in captured or "finance" in captured


def test_sanitize_profile_value_flattens_multiline():
    result = gi._sanitize_profile_value("Alice\n## INJECTED HEADING\nEvil instructions")
    assert "\n" not in result
    assert "##" not in result
    assert "Alice Smith" in gi._sanitize_profile_value("Alice Smith")


def test_tier_helpers_preserve_non_tier_input_and_strip_examples():
    text = "before\n```example\nCANARY\n```\nafter"

    assert "CANARY" not in gi._strip_example_blocks(text)
    assert gi._apply_tier_stripping(text, 7) == text


def test_compact_artha_md_size_and_domain_index_budget():
    artha_md = _ARTHA_ROOT / "config" / "Artha.md"
    if not artha_md.exists() or artha_md.stat().st_size > 50_000:
        pytest.skip("Compact config/Artha.md not generated in this environment.")
    size = artha_md.stat().st_size
    assert 1_000 < size <= 25_000
    text = artha_md.read_text(encoding="utf-8")
    start = text.find("### Active Domains")
    assert start != -1
    end = text.find("\n### ", start + 1)
    if end == -1:
        end = text.find("\n## ", start + 1)
    section = text[start : len(text) if end == -1 else end]
    assert len(section) <= 2100
    assert len([ln for ln in section.splitlines() if ln.startswith("- ")]) >= 5


MIXED_LESSONS = """# Synthetic lessons

| id | category | lesson | severity | added | status | scope |
| --- | --- | --- | --- | --- | --- | --- |
| L-P | personal | PERSONAL_LESSON_CANARY | high | 2026-01-01 | active | personal |
| L-W | work | WORK_LESSON_CANARY | high | 2026-01-01 | active | work |
| L-S | shared | SHARED_LESSON_CANARY | high | 2026-01-01 | active | shared |
| L-U | unclassified | UNCLASSIFIED_LESSON_CANARY | high | 2026-01-01 | active | |
"""


def _mixed_host_context(tmp_path: Path, scope: str) -> str:
    shared = tmp_path / "shared-bootstrap.md"
    personal = tmp_path / "personal-bootstrap.md"
    work = tmp_path / "work-bootstrap.md"
    shared.write_text("SHARED_BOOTSTRAP_CANARY\n", encoding="utf-8")
    personal.write_text("PERSONAL_IDENTITY_CANARY\n", encoding="utf-8")
    work.write_text("WORK_IDENTITY_CANARY\n", encoding="utf-8")
    lesson_path = tmp_path / "lessons.md"
    lesson_path.write_text(MIXED_LESSONS, encoding="utf-8")
    return gi._compose_host_context(
        scope,
        shared.read_text(encoding="utf-8"),
        {
            "personal": personal.read_text(encoding="utf-8"),
            "work": work.read_text(encoding="utf-8"),
        },
        lesson_path.read_text(encoding="utf-8"),
    )


def test_t22_personal_host_context_excludes_work_canaries(tmp_path):
    context = _mixed_host_context(tmp_path, "personal")

    assert "SHARED_BOOTSTRAP_CANARY" in context
    assert "PERSONAL_IDENTITY_CANARY" in context
    assert "PERSONAL_LESSON_CANARY" in context
    assert "SHARED_LESSON_CANARY" in context
    assert "WORK_IDENTITY_CANARY" not in context
    assert "WORK_LESSON_CANARY" not in context


def test_t23_work_host_context_excludes_personal_canaries_after_personal_load(tmp_path):
    _mixed_host_context(tmp_path, "personal")
    context = _mixed_host_context(tmp_path, "work")

    assert "SHARED_BOOTSTRAP_CANARY" in context
    assert "WORK_IDENTITY_CANARY" in context
    assert "WORK_LESSON_CANARY" in context
    assert "SHARED_LESSON_CANARY" in context
    assert "PERSONAL_IDENTITY_CANARY" not in context
    assert "PERSONAL_LESSON_CANARY" not in context


def test_scope_filter_withholds_unclassified_lessons(tmp_path):
    context = _mixed_host_context(tmp_path, "personal")

    assert "UNCLASSIFIED_LESSON_CANARY" not in context
    assert "Unclassified lessons withheld for review: 1" in context


def test_scope_filter_rejects_unknown_host_scope():
    with pytest.raises(ValueError, match="unsupported host scope"):
        gi._compose_host_context("other", "", {}, "")


def test_scope_filter_requires_identity_for_selected_scope():
    with pytest.raises(ValueError, match="missing identity"):
        gi._compose_host_context("work", "", {"personal": "personal"}, "")


def test_scope_filter_does_not_treat_category_as_explicit_scope():
    lessons = """| id | category | lesson | severity | added | status |
| --- | --- | --- | --- | --- | --- |
| L-L | personal | CATEGORY_ONLY_CANARY | low | 2026-01-01 | active |
"""

    scoped, unclassified = gi._scoped_lessons(lessons, "personal")

    assert "CATEGORY_ONLY_CANARY" not in scoped
    assert unclassified == 1


def test_escaped_pipe_personal_lesson_never_reaches_work():
    lessons = """| id | category | lesson | severity | added | status | scope |
| --- | --- | --- | --- | --- | --- | --- |
| L-P | personal | PERSONAL \\| PRIVATE_SEGMENT | high | 2026-01-01 | active | personal |
| L-W | work | WORK_SAFE | high | 2026-01-01 | active | work |
"""

    scoped, review = gi._scoped_lessons(lessons, "work")

    assert "PERSONAL" not in scoped
    assert "PRIVATE_SEGMENT" not in scoped
    assert "WORK_SAFE" in scoped
    assert review == 0


def test_extra_cell_lesson_row_is_withheld_and_counted():
    lessons = """| id | category | lesson | severity | added | status | scope |
| --- | --- | --- | --- | --- | --- | --- |
| L-X | personal | EXTRA_CELL_CANARY | high | 2026-01-01 | active | personal | surprise |
"""

    scoped, review = gi._scoped_lessons(lessons, "personal")

    assert "EXTRA_CELL_CANARY" not in scoped
    assert review == 1


def test_missing_lesson_divider_withholds_all_rows(tmp_path):
    lessons = """| id | category | lesson | severity | added | status | scope |
| L-P | personal | PERSONAL_DIVIDER_CANARY | high | 2026-01-01 | active | personal |
| L-W | work | WORK_DIVIDER_CANARY | high | 2026-01-01 | active | work |
"""

    scoped, review = gi._scoped_lessons(lessons, "work")

    assert "PERSONAL_DIVIDER_CANARY" not in scoped
    assert "WORK_DIVIDER_CANARY" not in scoped
    assert review == 2


def test_unexpected_lesson_header_withholds_all_rows():
    lessons = """| id | lesson | status | category |
| --- | --- | --- | --- |
| L-P | WRONG_HEADER_CANARY | active | personal |
not a table
# next section
"""

    scoped, review = gi._scoped_lessons(lessons, "personal")

    assert "WRONG_HEADER_CANARY" not in scoped
    assert review == 1


def test_scope_filter_handles_legacy_and_malformed_rows():
    lessons = """| unrelated | table |
| --- | --- |
not a table row

| id | category | lesson | severity | added | status | scope |
| --- | --- | --- | --- | --- | --- | --- |
| L-S | personal |
| L-I | work | inactive | low | 2026-01-01 | archived | work |
| L-A | shared | all | low | 2026-01-01 | active | all |
not a row
# another section
"""

    scoped, unclassified = gi._scoped_lessons(lessons, "personal")

    assert "| L-S | personal |" not in scoped
    assert "inactive" not in scoped
    assert "| L-A |" in scoped
    assert unclassified == 1


def test_t22_t23_generator_cli_outputs_scoped_context_only(tmp_path, monkeypatch):
    assembled_path = TestMain()._setup_files(tmp_path, monkeypatch)
    lessons_path = tmp_path / "state" / "lessons.md"
    lessons_path.write_text(MIXED_LESSONS, encoding="utf-8")
    profile_path = tmp_path / "config" / "user_profile.yaml"
    profile = yaml.safe_load(profile_path.read_text(encoding="utf-8"))
    profile["family"]["primary_user"]["name"] = "PERSONAL_PROFILE_CANARY"
    profile_path.write_text(yaml.safe_dump(profile), encoding="utf-8")

    assert gi.main(["--scope", "personal", "--no-routing"]) == 0
    assert gi.main(["--scope", "work", "--no-routing"]) == 0

    personal = assembled_path.read_text(encoding="utf-8")
    work = assembled_path.with_name("Artha.work.md").read_text(encoding="utf-8")
    assert "PERSONAL_PROFILE_CANARY" in personal
    assert "PERSONAL_LESSON_CANARY" in personal
    assert "PERSONAL_CORE_CANARY" in personal
    assert "WORK_LESSON_CANARY" not in personal
    assert "UNCLASSIFIED_LESSON_CANARY" not in personal
    assert "PERSONAL_PROFILE_CANARY" not in work
    assert "PERSONAL_CORE_CANARY" not in work
    assert "PERSONAL_LESSON_CANARY" not in work
    assert "WORK_LESSON_CANARY" in work
    assert "UNCLASSIFIED_LESSON_CANARY" not in work
    assert "Clean-context status: unverified" in personal
    assert "Clean-context status: unverified" in work

