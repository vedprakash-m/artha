"""
tests/work/test_work_bootstrap.py — Unit tests for Work OS guided setup.

Validates scripts/work_bootstrap.py:
  - QUESTIONS list             — complete, all required fields present
  - _load_profile()            — reads existing yaml
  - _save_profile()            — writes atomically
  - _set_nested()              — dot-notation key setter
  - _get_nested()              — dot-notation key getter
  - _pending_questions()       — skips already-answered questions
  - _deep_merge()              — merges dicts recursively
  - bootstrap_from_answers()   — writes all answers, marks complete
  - bootstrap_dry_run()        — prints questions without writing
  - bootstrap_from_import()    — merges archive JSON into profile
  - main() --answers           — non-interactive JSON round-trip
  - main() --dry-run           — no writes, prints questions
  - main() --import-file       — imports an archive
  - Bootstrap complete flag    — work.bootstrap_status.completed = True

Run: pytest tests/work/test_work_bootstrap.py -v
"""
from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "scripts"))

import work_bootstrap  # type: ignore
from work_bootstrap import (  # type: ignore
    QUESTIONS,
    _load_profile,
    _save_profile,
    _set_nested,
    _get_nested,
    _pending_questions,
    _deep_merge,
    _mark_bootstrap_complete,
    bootstrap_from_answers,
    bootstrap_dry_run,
    bootstrap_from_import,
    main,
    _write_org_calendar,
    _ORG_CAL_VALID_TYPES,
)


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------

@pytest.fixture(autouse=True)
def tmp_profile(tmp_path: Path, monkeypatch):
    """Redirect all profile I/O to a temp directory."""
    profile = tmp_path / "user_profile.yaml"
    monkeypatch.setattr(work_bootstrap, "_PROFILE_PATH", profile)
    monkeypatch.setattr(work_bootstrap, "_CONFIG_DIR", tmp_path)
    return profile


@pytest.fixture
def calendar_profile(tmp_profile):
    tmp_profile.write_text("privacy: {redact_keywords: []}\n", encoding="utf-8")
    return tmp_profile


# ---------------------------------------------------------------------------
# QUESTIONS sanity checks
# ---------------------------------------------------------------------------

def test_questions_exist():
    assert len(QUESTIONS) >= 10


def test_questions_have_required_fields():
    for q in QUESTIONS:
        assert "id" in q, f"missing id: {q}"
        assert "key" in q, f"missing key: {q}"
        assert "prompt" in q, f"missing prompt: {q}"
        assert "type" in q, f"missing type: {q}"


def test_questions_ids_unique():
    ids = [q["id"] for q in QUESTIONS]
    assert len(ids) == len(set(ids)), "Duplicate question IDs detected"


def test_questions_keys_unique():
    keys = [q["key"] for q in QUESTIONS]
    assert len(keys) == len(set(keys)), "Duplicate question keys detected"


def test_question_types_valid():
    valid_types = {"str", "int", "multiline_list", "org_calendar_list"}
    for q in QUESTIONS:
        assert q["type"] in valid_types, f"Unknown type '{q['type']}' in question {q['id']}"


def test_questions_cover_essential_topics():
    ids = {q["id"] for q in QUESTIONS}
    essential = {"org", "role", "core_hours", "review_cycle_goals", "redact_keywords"}
    missing = essential - ids
    assert not missing, f"Missing essential questions: {missing}"


# ---------------------------------------------------------------------------
# _set_nested / _get_nested
# ---------------------------------------------------------------------------

def test_set_nested_simple():
    d: dict = {}
    _set_nested(d, "foo", "bar")
    assert d["foo"] == "bar"


def test_set_nested_deep():
    d: dict = {}
    _set_nested(d, "work.employer.name", "Example Corp")
    assert d["work"]["employer"]["name"] == "Example Corp"


def test_set_nested_overwrites():
    d = {"work": {"employer": {"name": "Example Corp"}}}
    _set_nested(d, "work.employer.name", "Sample Bank")
    assert d["work"]["employer"]["name"] == "Sample Bank"


def test_set_nested_does_not_wipe_sibling():
    d: dict = {"work": {"employer": {"name": "Example Corp", "size": "large"}}}
    _set_nested(d, "work.employer.name", "Sample Bank")
    assert d["work"]["employer"]["size"] == "large"


def test_get_nested_simple():
    d = {"foo": "bar"}
    assert _get_nested(d, "foo") == "bar"


def test_get_nested_deep():
    d = {"work": {"role": {"title": "PM"}}}
    assert _get_nested(d, "work.role.title") == "PM"


def test_get_nested_missing():
    assert _get_nested({}, "work.role.title") is None


def test_get_nested_partial():
    d = {"work": {"role": {}}}
    assert _get_nested(d, "work.role.title") is None


# ---------------------------------------------------------------------------
# _deep_merge
# ---------------------------------------------------------------------------

def test_deep_merge_basic():
    base = {"a": 1, "b": 2}
    _deep_merge(base, {"b": 99, "c": 3})
    assert base == {"a": 1, "b": 99, "c": 3}


def test_deep_merge_nested():
    base = {"work": {"employer": {"name": "Example Corp"}, "role": {"title": "IC"}}}
    _deep_merge(base, {"work": {"employer": {"size": "SMB"}, "boundary": {}}})
    assert base["work"]["employer"]["name"] == "Example Corp"
    assert base["work"]["employer"]["size"] == "SMB"
    assert base["work"]["role"]["title"] == "IC"


def test_deep_merge_list_overwrite():
    base = {"goals": ["goal1"]}
    _deep_merge(base, {"goals": ["goal2", "goal3"]})
    assert base["goals"] == ["goal2", "goal3"]


# ---------------------------------------------------------------------------
# _pending_questions
# ---------------------------------------------------------------------------

def test_pending_all_unanswered():
    profile = {}
    pending = _pending_questions(profile)
    assert len(pending) == len(QUESTIONS)


def test_pending_some_answered():
    profile: dict = {}
    _set_nested(profile, QUESTIONS[0]["key"], "somevalue")
    pending = _pending_questions(profile)
    assert len(pending) == len(QUESTIONS) - 1


def test_pending_all_answered():
    profile: dict = {}
    for q in QUESTIONS:
        _set_nested(profile, q["key"], "fakevalue")
    pending = _pending_questions(profile)
    assert pending == []


def test_pending_empty_string_still_pending():
    profile: dict = {}
    _set_nested(profile, QUESTIONS[0]["key"], "")
    pending = _pending_questions(profile)
    # Empty string counts as unanswered
    assert any(q["id"] == QUESTIONS[0]["id"] for q in pending)


# ---------------------------------------------------------------------------
# _save_profile / _load_profile
# ---------------------------------------------------------------------------

def test_save_and_load(tmp_path, monkeypatch):
    profile_path = tmp_path / "profile.yaml"
    monkeypatch.setattr(work_bootstrap, "_PROFILE_PATH", profile_path)
    data = {"work": {"employer": {"name": "Example Corp"}}}
    _save_profile(data)
    loaded = _load_profile()
    assert loaded["work"]["employer"]["name"] == "Example Corp"


def test_load_missing_returns_empty(tmp_path, monkeypatch):
    profile_path = tmp_path / "nonexistent.yaml"
    monkeypatch.setattr(work_bootstrap, "_PROFILE_PATH", profile_path)
    assert _load_profile() == {}


def test_save_atomic(tmp_path, monkeypatch):
    """No .tmp file left behind after successful save."""
    profile_path = tmp_path / "profile.yaml"
    monkeypatch.setattr(work_bootstrap, "_PROFILE_PATH", profile_path)
    _save_profile({"key": "value"})
    tmp_files = list(tmp_path.glob("*.tmp"))
    assert tmp_files == [], f"Stale .tmp file: {tmp_files}"


# ---------------------------------------------------------------------------
# _mark_bootstrap_complete
# ---------------------------------------------------------------------------

def test_mark_bootstrap_complete():
    data: dict = {}
    _mark_bootstrap_complete(data)
    assert data["work"]["bootstrap_status"]["completed"] is True
    assert "completed_at" in data["work"]["bootstrap_status"]


# ---------------------------------------------------------------------------
# bootstrap_from_answers
# ---------------------------------------------------------------------------

def test_bootstrap_from_answers_writes_all(tmp_path, monkeypatch, capsys):
    profile_path = tmp_path / "user_profile.yaml"
    monkeypatch.setattr(work_bootstrap, "_PROFILE_PATH", profile_path)

    answers = {
        "org": "Example Corp",
        "role": "Teacher",
        "core_hours": "09:00-17:00",
        "timezone": "America/Chicago",
    }
    rc = bootstrap_from_answers(answers)
    assert rc == 0
    loaded = _load_profile()
    assert loaded["work"]["employer"]["name"] == "Example Corp"
    assert loaded["work"]["role"]["title"] == "Teacher"
    assert loaded["work"]["bootstrap_status"]["completed"] is True


def test_bootstrap_from_answers_direct_key_path(tmp_path, monkeypatch):
    profile_path = tmp_path / "user_profile.yaml"
    monkeypatch.setattr(work_bootstrap, "_PROFILE_PATH", profile_path)

    rc = bootstrap_from_answers({"work.team.name": "Platform"})
    assert rc == 0
    loaded = _load_profile()
    assert loaded["work"]["team"]["name"] == "Platform"


def test_bootstrap_review_goal_alias_keeps_the_stored_profile_key(tmp_path, monkeypatch):
    profile = tmp_path / "profile.yaml"
    profile.write_text(
        "private_overrides:\n  work_review_profile_key: retrospective\n"
        "  work_review_milestone_type: retrospective\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(work_bootstrap, "_PROFILE_PATH", profile)
    assert bootstrap_from_answers({"retrospective_goals": ["Example goal"]}) == 0
    assert _get_nested(_load_profile(), "work.retrospective.goals") == ["Example goal"]
    assert _get_nested(_load_profile(), "work.review_cycle.goals") is None


def test_bootstrap_from_answers_prints_summary(tmp_path, monkeypatch, capsys):
    profile_path = tmp_path / "user_profile.yaml"
    monkeypatch.setattr(work_bootstrap, "_PROFILE_PATH", profile_path)
    bootstrap_from_answers({"org": "Example Corp"})
    captured = capsys.readouterr()
    assert "written" in captured.out.lower() or "bootstrap" in captured.out.lower()


# ---------------------------------------------------------------------------
# bootstrap_dry_run
# ---------------------------------------------------------------------------

def test_bootstrap_dry_run_prints_questions(tmp_path, monkeypatch, capsys):
    profile_path = tmp_path / "user_profile.yaml"
    monkeypatch.setattr(work_bootstrap, "_PROFILE_PATH", profile_path)
    rc = bootstrap_dry_run()
    captured = capsys.readouterr()
    assert rc == 0
    assert "BOOTSTRAP" in captured.out
    assert "org" in captured.out or "employer" in captured.out.lower()


def test_bootstrap_dry_run_does_not_write(tmp_path, monkeypatch):
    profile_path = tmp_path / "user_profile.yaml"
    monkeypatch.setattr(work_bootstrap, "_PROFILE_PATH", profile_path)
    bootstrap_dry_run()
    # Profile file should NOT be created by dry run
    assert not profile_path.exists()


def test_bootstrap_dry_run_shows_answered_status(tmp_path, monkeypatch, capsys):
    profile_path = tmp_path / "user_profile.yaml"
    monkeypatch.setattr(work_bootstrap, "_PROFILE_PATH", profile_path)
    # Pre-answer one question
    d: dict = {}
    _set_nested(d, QUESTIONS[0]["key"], "SomeValue")
    _save_profile(d)
    bootstrap_dry_run()
    captured = capsys.readouterr()
    assert "✅" in captured.out  # answered question marked done


# ---------------------------------------------------------------------------
# bootstrap_from_import
# ---------------------------------------------------------------------------

def test_bootstrap_from_import_json(tmp_path, monkeypatch, capsys):
    profile_path = tmp_path / "user_profile.yaml"
    monkeypatch.setattr(work_bootstrap, "_PROFILE_PATH", profile_path)

    archive = {"work": {"employer": {"name": "Example Corp"}, "role": {"title": "Catalogue Coordinator"}}}
    import_file = tmp_path / "archive.json"
    import_file.write_text(json.dumps(archive), encoding="utf-8")

    rc = bootstrap_from_import(import_file)
    assert rc == 0
    loaded = _load_profile()
    assert loaded["work"]["employer"]["name"] == "Example Corp"
    assert loaded["work"]["role"]["title"] == "Catalogue Coordinator"
    assert loaded["work"]["bootstrap_status"]["completed"] is True


def test_bootstrap_from_import_missing_file(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(work_bootstrap, "_PROFILE_PATH", tmp_path / "profile.yaml")
    rc = bootstrap_from_import(tmp_path / "nonexistent.json")
    assert rc == 2


def test_bootstrap_from_import_invalid_json(tmp_path, monkeypatch, capsys):
    profile_path = tmp_path / "profile.yaml"
    monkeypatch.setattr(work_bootstrap, "_PROFILE_PATH", profile_path)
    bad_file = tmp_path / "bad.json"
    bad_file.write_text("{not valid json!}", encoding="utf-8")
    rc = bootstrap_from_import(bad_file)
    assert rc == 2


def test_bootstrap_from_import_merges_existing(tmp_path, monkeypatch):
    profile_path = tmp_path / "user_profile.yaml"
    monkeypatch.setattr(work_bootstrap, "_PROFILE_PATH", profile_path)

    # Existing profile has a privacy section
    existing: dict = {"privacy": {"redact_keywords": ["ConfidentialProject"]}}
    _save_profile(existing)

    # Import only touches work section
    archive = {"work": {"employer": {"name": "Sample Bank"}}}
    import_file = tmp_path / "archive.json"
    import_file.write_text(json.dumps(archive), encoding="utf-8")

    bootstrap_from_import(import_file)
    loaded = _load_profile()
    assert loaded["privacy"]["redact_keywords"] == ["ConfidentialProject"]
    assert loaded["work"]["employer"]["name"] == "Sample Bank"


# ---------------------------------------------------------------------------
# main() CLI
# ---------------------------------------------------------------------------

def test_main_dry_run(tmp_path, monkeypatch, capsys):
    profile_path = tmp_path / "user_profile.yaml"
    monkeypatch.setattr(work_bootstrap, "_PROFILE_PATH", profile_path)
    rc = main(["--dry-run"])
    captured = capsys.readouterr()
    assert rc == 0
    assert "BOOTSTRAP" in captured.out
    assert not profile_path.exists()


def test_main_answers_json(tmp_path, monkeypatch, capsys):
    profile_path = tmp_path / "user_profile.yaml"
    monkeypatch.setattr(work_bootstrap, "_PROFILE_PATH", profile_path)
    answers_json = json.dumps({"org": "Example Corp", "role": "Director"})
    rc = main(["--answers", answers_json])
    capsys.readouterr()
    assert rc == 0
    loaded = _load_profile()
    assert loaded["work"]["employer"]["name"] == "Example Corp"


def test_main_answers_invalid_json(capsys):
    rc = main(["--answers", "{bad json}"])
    assert rc == 2


def test_main_import(tmp_path, monkeypatch, capsys):
    profile_path = tmp_path / "profile.yaml"
    monkeypatch.setattr(work_bootstrap, "_PROFILE_PATH", profile_path)
    archive_data = {"work": {"employer": {"name": "Example Corp"}}}
    archive_file = tmp_path / "archive.json"
    archive_file.write_text(json.dumps(archive_data), encoding="utf-8")
    rc = main(["--import-file", str(archive_file)])
    assert rc == 0
    loaded = _load_profile()
    assert loaded["work"]["employer"]["name"] == "Example Corp"


def test_main_import_missing_file(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(work_bootstrap, "_PROFILE_PATH", tmp_path / "p.yaml")
    rc = main(["--import-file", str(tmp_path / "does-not-exist.json")])
    assert rc == 2


# ===========================================================================
# Q13: org_calendar bootstrap question (§8.8 v2.3.0)
# ===========================================================================

@pytest.mark.usefixtures("calendar_profile")
class TestBootstrapQ13:
    """Q13 — org_calendar question and _write_org_calendar() helper."""

    def test_q13_present_in_questions_list(self):
        ids = [q["id"] for q in QUESTIONS]
        assert "org_calendar" in ids

    def test_q13_is_optional(self):
        q = next(q for q in QUESTIONS if q["id"] == "org_calendar")
        assert q.get("optional") is True

    def test_q13_type_is_org_calendar_list(self):
        q = next(q for q in QUESTIONS if q["id"] == "org_calendar")
        assert q["type"] == "org_calendar_list"

    def test_write_org_calendar_valid_row(self, tmp_path, monkeypatch):
        monkeypatch.setattr(work_bootstrap, "_REPO_ROOT", tmp_path)
        cal_path = tmp_path / "state" / "work" / "work-org-calendar.md"
        count = _write_org_calendar(["review_cycle_submission:2030-06-15:H1 Review deadline"])
        assert count == 1
        content = cal_path.read_text(encoding="utf-8")
        assert "review_cycle_submission" in content
        assert "2030-06-15" in content

    def test_write_org_calendar_keeps_configured_review_type(self, tmp_path, monkeypatch, calendar_profile):
        monkeypatch.setattr(work_bootstrap, "_REPO_ROOT", tmp_path)
        calendar_profile.write_text(
            "privacy: {redact_keywords: []}\n"
            "private_overrides: {work_review_milestone_type: retrospective}\n", encoding="utf-8")
        path = tmp_path / "state" / "work" / "work-org-calendar.md"
        path.parent.mkdir(parents=True)
        old = "| retrospective_submission | 2030-01-01 | 14 | stored | - |"
        path.write_text("| Type | Date | Alert Lead (days) | Notes | Period |\n"
                        "| --- | --- | --- | --- | --- |\n" + old + "\n", encoding="utf-8")
        assert _write_org_calendar(["retrospective_submission:2030-06-15:new",
                                    "review_cycle_submission:2030-06-16:generic"]) == 2
        content = path.read_text(encoding="utf-8")
        assert "| retrospective_submission | 2030-06-15 | 14 | new | - |" in content
        assert "| retrospective_submission | 2030-06-16 | 14 | generic | - |" in content
        assert old in content

    def test_write_org_calendar_skips_invalid_type(self, tmp_path, monkeypatch):
        monkeypatch.setattr(work_bootstrap, "_REPO_ROOT", tmp_path)
        count = _write_org_calendar(["unknown_type:2030-06-15:notes"])
        assert count == 0

    def test_write_org_calendar_skips_bad_date(self, tmp_path, monkeypatch):
        monkeypatch.setattr(work_bootstrap, "_REPO_ROOT", tmp_path)
        count = _write_org_calendar(["review_cycle_submission:not-a-date:notes"])
        assert count == 0

    def test_write_org_calendar_empty_lines_returns_zero(self, tmp_path, monkeypatch):
        monkeypatch.setattr(work_bootstrap, "_REPO_ROOT", tmp_path)
        count = _write_org_calendar([])
        assert count == 0

    def test_valid_types_frozenset(self):
        assert "review_cycle_submission" in _ORG_CAL_VALID_TYPES
        assert "rewards_season" in _ORG_CAL_VALID_TYPES
        assert "promo_nomination" in _ORG_CAL_VALID_TYPES

    def test_bootstrap_from_answers_org_calendar_writes_file(self, tmp_path, monkeypatch):
        monkeypatch.setattr(work_bootstrap, "_REPO_ROOT", tmp_path)
        rc = bootstrap_from_answers(
            {"org_calendar": ["fiscal_close:2030-09-30:FY30 fiscal close"]}
        )
        assert rc == 0
        cal_path = tmp_path / "state" / "work" / "work-org-calendar.md"
        assert cal_path.exists()
        assert "fiscal_close" in cal_path.read_text(encoding="utf-8")

    def test_bootstrap_from_answers_saves_new_policy_before_calendar_notes(self, tmp_path, monkeypatch):
        monkeypatch.setattr(work_bootstrap, "_REPO_ROOT", tmp_path)
        assert bootstrap_from_answers({
            "org_calendar": ["fiscal_close:2030-09-30:Orchard deadline"],
            "redact_keywords": ["orchard"],
        }) == 0
        cal_path = tmp_path / "state/work/work-org-calendar.md"
        assert "| fiscal_close | 2030-09-30 | 7 | [REDACTED] deadline | - |" in cal_path.read_text(encoding="utf-8")
        assert _get_nested(_load_profile(), "privacy.redact_keywords") == ["orchard"]


# ---------------------------------------------------------------------------
# Phase 3 item 7: bootstrap_from_import — Markdown narrative mode
# ---------------------------------------------------------------------------

class TestBootstrapMarkdownImport:
    """Tests for Markdown narrative import mode (Phase 3 item 7, ss15.2-ss15.3)."""

    @pytest.fixture(autouse=True)
    def valid_policy(self, tmp_path, monkeypatch):
        path = tmp_path / "p.yaml"
        path.write_text("privacy:\n  redact_keywords: []\n", encoding="utf-8")
        monkeypatch.setattr(work_bootstrap, "_PROFILE_PATH", path)
        return path

    def _make_narrative_md(self, tmp_path, name="test-narrative"):
        content = (
            "---\ndomain: " + name + "\n---\n\n# Test Narrative\n\n"
            "## Timeline\n\n"
            "| Date | Milestone | Evidence | Impact |\n"
            "|------|-----------|----------|--------|\n"
            "| **2030-02-01** | Example pilot delivered | Review May 2030 | 12 team actions |\n"
            "| **2030-03-15** | Newsletter Issue 12 sent | Email evidence | Well received |\n\n"
            "## Visibility Events\n\n"
            "| Date | Stakeholder | Event Type | Context |\n"
            "|------|------------|------------|------|"
            "\n| 2030-03-01 | Alex Example (Director) | Newsletter review | Issue 12 well received |\n\n"
            "## Manager Signal\n\n"
            "> *\"Great cross-team collaboration on this initiative.\"* --- Sam Example Manager (Oct 2030)\n"
        )
        f = tmp_path / (name + ".md")
        f.write_text(content, encoding="utf-8")
        return f

    def test_markdown_import_dry_run_returns_zero(self, tmp_path, monkeypatch, capsys):
        monkeypatch.setattr(work_bootstrap, "_PROFILE_PATH", tmp_path / "p.yaml")
        monkeypatch.setattr(work_bootstrap, "_REPO_ROOT", tmp_path)
        f = self._make_narrative_md(tmp_path)
        rc = bootstrap_from_import(f, dry_run=True)
        assert rc == 0

    def test_markdown_dry_run_writes_nothing(self, tmp_path, monkeypatch):
        monkeypatch.setattr(work_bootstrap, "_PROFILE_PATH", tmp_path / "p.yaml")
        monkeypatch.setattr(work_bootstrap, "_REPO_ROOT", tmp_path)
        f = self._make_narrative_md(tmp_path)
        before = set(str(p) for p in tmp_path.rglob("*") if p.is_file())
        bootstrap_from_import(f, dry_run=True)
        after = set(str(p) for p in tmp_path.rglob("*") if p.is_file())
        assert after == before

    def test_markdown_dry_run_prints_summary(self, tmp_path, monkeypatch, capsys):
        monkeypatch.setattr(work_bootstrap, "_PROFILE_PATH", tmp_path / "p.yaml")
        monkeypatch.setattr(work_bootstrap, "_REPO_ROOT", tmp_path)
        f = self._make_narrative_md(tmp_path)
        bootstrap_from_import(f, dry_run=True)
        out = capsys.readouterr().out
        assert "dry-run" in out.lower()
        assert "milestone" in out.lower()

    def test_markdown_import_missing_file_returns_2(self, tmp_path, monkeypatch):
        monkeypatch.setattr(work_bootstrap, "_PROFILE_PATH", tmp_path / "p.yaml")
        monkeypatch.setattr(work_bootstrap, "_REPO_ROOT", tmp_path)
        rc = bootstrap_from_import(tmp_path / "nonexistent.md")
        assert rc == 2

    def test_writable_import_requires_policy_but_dry_run_does_not(self, tmp_path, monkeypatch, valid_policy, capsys):
        monkeypatch.setattr(work_bootstrap, "_REPO_ROOT", tmp_path)
        valid_policy.unlink()
        narrative = self._make_narrative_md(tmp_path)
        assert bootstrap_from_import(narrative, dry_run=True) == 0
        assert bootstrap_from_import(narrative) == 1
        assert "redact_keywords" in capsys.readouterr().err
        assert not (tmp_path / "state" / "work" / "work-project-journeys.md").exists()

    def test_markdown_import_routes_milestones_to_journeys(self, tmp_path, monkeypatch):
        monkeypatch.setattr(work_bootstrap, "_PROFILE_PATH", tmp_path / "p.yaml")
        monkeypatch.setattr(work_bootstrap, "_REPO_ROOT", tmp_path)
        state_dir = tmp_path / "state" / "work"
        state_dir.mkdir(parents=True)
        journeys = state_dir / "work-project-journeys.md"
        journeys.write_text("---\ndomain: work-project-journeys\n---\n\n# Journeys\n", encoding="utf-8")
        f = self._make_narrative_md(tmp_path)
        rc = bootstrap_from_import(f)
        assert rc == 0
        content = journeys.read_text(encoding="utf-8")
        assert "Imported Milestones" in content

    def test_markdown_import_routes_vis_events_to_people(self, tmp_path, monkeypatch):
        monkeypatch.setattr(work_bootstrap, "_PROFILE_PATH", tmp_path / "p.yaml")
        monkeypatch.setattr(work_bootstrap, "_REPO_ROOT", tmp_path)
        state_dir = tmp_path / "state" / "work"
        state_dir.mkdir(parents=True)
        people = state_dir / "work-people.md"
        people.write_text(
            "---\ndomain: work-people\n---\n\n# People\n\n"
            "## Visibility Events\n\n"
            "| Date | Stakeholder | Event Type | Context |\n"
            "|------|------------|------------|----------|\n",
            encoding="utf-8",
        )
        f = self._make_narrative_md(tmp_path)
        rc = bootstrap_from_import(f)
        assert rc == 0
        content = people.read_text(encoding="utf-8")
        assert "Alex Example (Director)" in content

    def test_markdown_import_creates_vis_events_section(self, tmp_path, monkeypatch):
        monkeypatch.setattr(work_bootstrap, "_PROFILE_PATH", tmp_path / "p.yaml")
        monkeypatch.setattr(work_bootstrap, "_REPO_ROOT", tmp_path)
        state_dir = tmp_path / "state" / "work"
        state_dir.mkdir(parents=True)
        people = state_dir / "work-people.md"
        people.write_text("---\ndomain: work-people\n---\n\n# People\n", encoding="utf-8")
        f = self._make_narrative_md(tmp_path)
        bootstrap_from_import(f)
        content = people.read_text(encoding="utf-8")
        assert "Visibility Events" in content

    def test_markdown_import_marks_import_completed(self, tmp_path, monkeypatch):
        monkeypatch.setattr(work_bootstrap, "_PROFILE_PATH", tmp_path / "p.yaml")
        monkeypatch.setattr(work_bootstrap, "_REPO_ROOT", tmp_path)
        (tmp_path / "state" / "work").mkdir(parents=True)
        f = self._make_narrative_md(tmp_path)
        bootstrap_from_import(f)
        profile = _load_profile()
        assert profile.get("work", {}).get("bootstrap", {}).get("import_completed") is True

    def test_markdown_import_idempotent(self, tmp_path, monkeypatch):
        monkeypatch.setattr(work_bootstrap, "_PROFILE_PATH", tmp_path / "p.yaml")
        monkeypatch.setattr(work_bootstrap, "_REPO_ROOT", tmp_path)
        state_dir = tmp_path / "state" / "work"
        state_dir.mkdir(parents=True)
        journeys = state_dir / "work-project-journeys.md"
        journeys.write_text("---\ndomain: work-project-journeys\n---\n\n# Journeys\n", encoding="utf-8")
        f = self._make_narrative_md(tmp_path)
        bootstrap_from_import(f)
        bootstrap_from_import(f)
        content = journeys.read_text(encoding="utf-8")
        assert content.count("Imported Milestones") == 1

    def test_main_import_md(self, tmp_path, monkeypatch, capsys):
        monkeypatch.setattr(work_bootstrap, "_PROFILE_PATH", tmp_path / "p.yaml")
        monkeypatch.setattr(work_bootstrap, "_REPO_ROOT", tmp_path)
        (tmp_path / "state" / "work").mkdir(parents=True)
        f = tmp_path / "narrative.md"
        f.write_text("---\ndomain: test-domain\n---\n# Title\n", encoding="utf-8")
        rc = main(["--import-file", str(f)])
        assert rc == 0

    def test_main_import_md_dry_run_flag(self, tmp_path, monkeypatch, capsys):
        monkeypatch.setattr(work_bootstrap, "_PROFILE_PATH", tmp_path / "p.yaml")
        monkeypatch.setattr(work_bootstrap, "_REPO_ROOT", tmp_path)
        f = tmp_path / "narrative.md"
        f.write_text("---\ndomain: test-domain\n---\n# Title\n", encoding="utf-8")
        rc = main(["--import-file", str(f), "--dry-run-import"])
        assert rc == 0
        out = capsys.readouterr().out
        assert "dry-run" in out.lower()


@pytest.mark.usefixtures("calendar_profile")
def test_write_org_calendar_adds_to_a_table_with_another_divider_style(tmp_path, monkeypatch):
    import work_bootstrap

    monkeypatch.setattr(work_bootstrap, "_REPO_ROOT", tmp_path)
    path = tmp_path / "state" / "work" / "work-org-calendar.md"
    path.parent.mkdir(parents=True)
    head = "| Type | Date | Alert Lead (days) | Notes | Period |\n"
    path.write_text(head + "|------|------|---|-------|--------|\n| other | 2026-01-01 | 0 | old | Q |\n", encoding="utf-8")
    assert _write_org_calendar(["review_cycle_submission:2027-05-01:next"]) == 1
    assert "| review_cycle_submission | 2027-05-01 | 14 | next | - |\n| other |" in path.read_text(encoding="utf-8")
    path.write_text(head + "no table\n", encoding="utf-8")
    with pytest.raises(ValueError, match="milestone table is damaged"):
        _write_org_calendar(["review_cycle_submission:2027-05-01:next"])
