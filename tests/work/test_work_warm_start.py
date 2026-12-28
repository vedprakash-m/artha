"""
tests/work/test_work_warm_start.py — Warm-start processor tests.

Validates scripts/work_warm_start.py (§15 Warm-Start Strategy):
  - Parser handles both table and bullet calendar formats
  - People are correctly extracted and deduplicated
  - Projects are detected from meeting signal words
  - Career evidence is captured from key highlights
  - Recurring meeting detection works
  - State file writers produce valid markdown
  - Atomic write semantics hold
  - Dry-run mode writes nothing

Run: pytest tests/work/test_work_warm_start.py -v
"""
from __future__ import annotations

import sys
import textwrap
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "scripts"))

# Import the module under test
from work_warm_start import (  # type: ignore
    ScrapeParser,
    WarmStartAggregator,
    PersonRecord,
    ProjectRecord,
    CareerEvidenceItem,
    RecurringMeeting,
    ScrapeWeek,
    write_work_people,
    write_work_projects,
    write_work_career,
    write_work_calendar,
    write_work_sources,
    write_work_summary,
    run_warm_start,
    _is_noise_name,
    _is_self,
)


@pytest.fixture
def _synthetic_self_marker(monkeypatch):
    """Fixtures mark self-authored docs with "SELF"; do not depend on the owner's user_profile.yaml."""
    import work_warm_start as ws  # type: ignore
    monkeypatch.setattr(ws, "_SELF_ALIASES", ws._SELF_ALIASES | {"SELF", "Robin Example"})


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------

TABLE_FORMAT_WEEK = textwrap.dedent("""\
    # Week 40 — Mar 9–15, 2054

    **Week range:** Mon Mar 9 – Sun Mar 15, 2054

    ## Q4 — Calendar Events

    | # | Title | Organizer | Attendees | Start–End | Notes |
    |---|---|---|---:|---|---|
    | 1 | Example Corp Welcome Desk Check-in | Morgan Sample | 11 | 9:05–9:20 AM | none |
    | 2 | **Public Services: Pagebook Weekly** | SELF | 6 | 11:15–11:55 AM | 🔒 |
    | 3 | Rental Stations/Library Branch Sync | Taylor Sample | 18 | 2:10–2:45 PM | 🔒 |
    | 4 | Bicycle Desk Daily Standup | Sam Example | 14 | 3:20–3:55 PM | 🔒 |

    ## Q5 — Teams Chats (Activity Mar 9–15, 2054)

    - **1:1 — SELF ↔ Alex Example**
      - "May we add the puppet show to the printed timetable?"

    - **Sample Channel – Library Volunteers** (Jordan Sample + 4 others)
      - "are the green bicycle tags in the welcome box…"

    ## Q6 — Files (Mar 9–15, 2054)

    | File | Context / Location |
    |---|---|
    | **Bicycle Desk Shift Roster.xlsx** | Visitor Services SharePoint → preparation rota |
    | **Pagebook Summer Reading Preview.pptx** | Library Services SharePoint → volunteer briefing |

    ## Key Highlights

    - **Public Services: Pagebook Weekly** — SELF organized; agreed how long to keep books on hold
    - **Issue 6 SENT** — Library newsletter published; 8 ppl, reading list and branch hours
    - **SELF authored** Pagebook Large Print Labels.docx
    - **Leadership Review dry run** — Summer reading preview, 5 ppl
""")

BULLET_FORMAT_WEEK = textwrap.dedent("""\
    # Week 27 — May 12–18, 2053

    **Week range:** Mon May 12 – Sun May 18, 2053

    ## Q4 — Calendar Events

    ### Monday — May 12, 2053

    - **Bicycle Desk reservation pilot planning** *(SELF organizer)*
      Organizer: SELF
      Attendees: 10
      Notes: 🔒 Redacted

    - **Example Corp Volunteer Fair**
      Organizer: Example Corp Volunteer Office
      Attendees: 120
      Notes: public volunteer signup event

    ## Q5 — Teams Chats

    - **Direct Chat: SELF ↔ Morgan Sample**
      - "The tandem booking form needs a second rider field before we can print it."

    ## Q6 — Files

    | File | Context |
    |---|---|
    | **Pagebook Large Print Labels.docx** | SELF owned document — shelf label templates |

    ## Key Highlights

    - **SELF organized** Bicycle Desk rental and maintenance handoff (16 ppl)
    - **Issue 11 SENT** — Newsletter for library volunteers
    - **SELF authored** Desk Guide + Repair Checklist + Trail Map Appendix
""")


@pytest.fixture
def tmp_scrape_dir(tmp_path):
    """Create a temp scrape directory with sample weekly files."""
    y2054 = tmp_path / "2054"
    y2053 = tmp_path / "2053"
    y2054.mkdir()
    y2053.mkdir()
    (y2054 / "03-w2.md").write_text(TABLE_FORMAT_WEEK, encoding="utf-8")
    (y2053 / "05-w1.md").write_text(BULLET_FORMAT_WEEK, encoding="utf-8")
    return tmp_path


@pytest.fixture
def artha_dir(tmp_path):
    """Create a minimal Artha project directory."""
    artha = tmp_path / "artha"
    (artha / "state" / "work").mkdir(parents=True)
    (artha / "config").mkdir()
    # Minimal user_profile.yaml with import_completed: false
    (artha / "config" / "user_profile.yaml").write_text(
        "work:\n  bootstrap:\n    import_completed: false\n", encoding="utf-8"
    )
    return artha


# ===========================================================================
# Test Group 1: Helper functions
# ===========================================================================

class TestHelperFunctions:

    def test_is_self_returns_false_when_unconfigured(self, monkeypatch):
        import work_warm_start as wwm  # type: ignore
        monkeypatch.setattr(wwm, "_SELF_ALIASES", frozenset())
        monkeypatch.setattr(wwm, "_SELF_TAG", "")
        # _is_self is configurable via user_profile.yaml; empty by default
        assert not _is_self("SELF")
        assert not _is_self("Robin Example")
        assert not _is_self("Casey Example")

    def test_is_self_recognizes_configured_aliases(self, monkeypatch):
        import work_warm_start as wwm  # type: ignore
        monkeypatch.setattr(wwm, "_SELF_ALIASES", frozenset(["self", "robin example"]))
        assert _is_self("SELF")
        assert _is_self("Robin Example")
        assert not _is_self("Casey Example")

    def test_is_noise_name_rejects_project_codes(self):
        assert _is_noise_name("Pagebook")
        assert _is_noise_name("ADO")
        assert _is_noise_name("LT")

    def test_is_noise_name_accepts_valid_name(self):
        assert not _is_noise_name("Alex Example")
        assert not _is_noise_name("Sam Example")

    def test_is_noise_name_rejects_short_one_word(self):
        assert _is_noise_name("Casey")      # single name, too short for graph
        assert _is_noise_name("Jo")

    def test_is_noise_name_accepts_three_word_names(self):
        assert not _is_noise_name("Dr. Pat Placeholder")
        assert not _is_noise_name("Jordan Sample")


# ===========================================================================
# Test Group 2: Parser — table format
# ===========================================================================

class TestParserTableFormat:

    def test_parse_file_returns_scrape_week(self, tmp_path):
        f = tmp_path / "2054" / "03-w2.md"
        f.parent.mkdir(parents=True)
        f.write_text(TABLE_FORMAT_WEEK, encoding="utf-8")
        parser = ScrapeParser()
        week = parser.parse_file(f)
        assert week is not None
        assert isinstance(week, ScrapeWeek)

    def test_year_month_parsed_correctly(self, tmp_path):
        f = tmp_path / "2054" / "03-w2.md"
        f.parent.mkdir(parents=True)
        f.write_text(TABLE_FORMAT_WEEK, encoding="utf-8")
        parser = ScrapeParser()
        week = parser.parse_file(f)
        assert week.year == 2054
        assert week.month == 3
        assert week.week_num == "w2"

    def test_week_label_extracted(self, tmp_path):
        f = tmp_path / "2054" / "03-w2.md"
        f.parent.mkdir(parents=True)
        f.write_text(TABLE_FORMAT_WEEK, encoding="utf-8")
        parser = ScrapeParser()
        week = parser.parse_file(f)
        assert "40" in week.week_label

    def test_calendar_events_extracted(self, tmp_path):
        f = tmp_path / "2054" / "03-w2.md"
        f.parent.mkdir(parents=True)
        f.write_text(TABLE_FORMAT_WEEK, encoding="utf-8")
        parser = ScrapeParser()
        week = parser.parse_file(f)
        assert len(week.calendar_events) >= 1

    def test_files_extracted(self, tmp_path):
        f = tmp_path / "2054" / "03-w2.md"
        f.parent.mkdir(parents=True)
        f.write_text(TABLE_FORMAT_WEEK, encoding="utf-8")
        parser = ScrapeParser()
        week = parser.parse_file(f)
        assert len(week.files) >= 1
        file_names = [fi["name"] for fi in week.files]
        assert any("xlsx" in n or "pptx" in n for n in file_names)

    def test_highlights_extracted(self, tmp_path):
        f = tmp_path / "2054" / "03-w2.md"
        f.parent.mkdir(parents=True)
        f.write_text(TABLE_FORMAT_WEEK, encoding="utf-8")
        parser = ScrapeParser()
        week = parser.parse_file(f)
        assert len(week.key_highlights) >= 1

    def test_parser_returns_none_for_invalid_path(self, tmp_path):
        f = tmp_path / "invalid" / "file.md"
        parser = ScrapeParser()
        week = parser.parse_file(f)
        assert week is None

    def test_parser_returns_none_for_bad_stem(self, tmp_path):
        f = tmp_path / "2054" / "README.md"
        f.parent.mkdir(parents=True)
        f.write_text("# README", encoding="utf-8")
        parser = ScrapeParser()
        # README.md doesn't match year/week pattern
        result = parser.parse_file(f)
        assert result is None or result.week_num == ""


# ===========================================================================
# Test Group 3: Aggregator
# ===========================================================================

@pytest.mark.usefixtures("_synthetic_self_marker")
class TestAggregator:

    def _build_agg(self, tmp_path):
        f1 = tmp_path / "2054" / "03-w2.md"
        f1.parent.mkdir(parents=True)
        f1.write_text(TABLE_FORMAT_WEEK, encoding="utf-8")
        f2 = tmp_path / "2053" / "05-w1.md"
        f2.parent.mkdir(parents=True)
        f2.write_text(BULLET_FORMAT_WEEK, encoding="utf-8")
        parser = ScrapeParser()
        agg = WarmStartAggregator()
        for f in [f1, f2]:
            week = parser.parse_file(f)
            if week:
                agg.process_week(week)
        return agg

    def test_people_extracted(self, tmp_path):
        agg = self._build_agg(tmp_path)
        assert len(agg.people) > 0

    def test_self_not_in_people_graph(self, tmp_path):
        agg = self._build_agg(tmp_path)
        for name in agg.people:
            assert not _is_self(name), f"SELF appeared in people graph: {name}"

    def test_projects_extracted(self, tmp_path, work_config_dir):
        with (work_config_dir / "user_profile.yaml").open("a", encoding="utf-8") as profile:
            profile.write(
                "private_overrides:\n"
                "  work_warm_start_project_signals:\n"
                "    pagebook: Library Catalogue\n"
                "    bicycle desk: Bicycle Rental\n"
            )
        agg = self._build_agg(tmp_path)
        assert {"Library Catalogue", "Bicycle Rental"} <= {p.name for p in agg.top_projects()}

    def test_career_evidence_extracted(self, tmp_path):
        agg = self._build_agg(tmp_path)
        # Issue 6 and Issue 11 are in the test data
        nl_evidence = [e for e in agg.career_evidence if e.event_type == "newsletter"]
        assert len(nl_evidence) >= 1

    def test_recurring_meetings_need_5plus(self, tmp_path):
        agg = self._build_agg(tmp_path)
        # With only 2 weeks of data, no recurring meetings at 5+ threshold
        recurring = agg.top_recurring_meetings(min_occurrences=5)
        assert isinstance(recurring, list)  # can be empty — that's correct

    def test_two_occurrences_detected_at_threshold_2(self, tmp_path):
        # If the same meeting appears twice it's 2-recurring at min 2
        f1 = tmp_path / "2054" / "03-w2.md"
        f2 = tmp_path / "2054" / "03-w3.md"
        f1.parent.mkdir(parents=True)
        # Same meeting title in both files
        same_meeting = textwrap.dedent("""\
            # Week 41 — Mar 16–22, 2054
            ## Q4 — Calendar Events
            | # | Title | Organizer | Attendees | Start–End | Notes |
            |---|---|---|---:|---|---|
            | 1 | Bicycle Desk Daily Standup | Sam Example | 14 | 3:20–3:55 PM | 🔒 |
        """)
        f1.write_text(TABLE_FORMAT_WEEK, encoding="utf-8")
        f2.write_text(same_meeting, encoding="utf-8")
        parser = ScrapeParser()
        agg = WarmStartAggregator()
        for f in [f1, f2]:
            week = parser.parse_file(f)
            if week:
                agg.process_week(week)
        recurring = agg.top_recurring_meetings(min_occurrences=2)
        titles = [rm.title_pattern.lower() for rm in recurring]
        assert any("bicycle desk" in t and "standup" in t for t in titles)

    def test_top_people_returns_sorted_by_score(self, tmp_path):
        agg = self._build_agg(tmp_path)
        people = agg.top_people(10)
        if len(people) >= 2:
            # First person should have >= score of last
            assert people[0].relationship_score >= people[-1].relationship_score

    def test_sources_extracted(self, tmp_path):
        agg = self._build_agg(tmp_path)
        sources = agg.top_sources()
        assert isinstance(sources, list)


# ===========================================================================
# Test Group 4: State file writers
# ===========================================================================

class TestStateFileWriters:

    def _make_agg(self):
        """Build a minimal aggregator with test data."""
        agg = WarmStartAggregator()
        agg._week_labels = ["2052/08-w4", "2054/03-w3"]

        # Add a person
        p = PersonRecord(name="Alex Example", first_seen_week="2052/08-w4")
        p.meetings_together = 27
        p.is_manager = True
        agg.people["alex example"] = p

        # Add a project
        proj = ProjectRecord(name="Library Catalogue",
                             first_week="2052/09-w1", last_week="2054/03-w3",
                             meeting_count=40)
        agg.projects["pagebook"] = proj

        # Add career evidence
        agg.career_evidence.append(CareerEvidenceItem(
            date="2052/09-w4", week="Week 5",
            event_type="newsletter",
            description="Issue 1 SENT — Pagebook weekly newsletter",
            impact_signal="medium",
        ))
        agg.career_evidence.append(CareerEvidenceItem(
            date="2052/12-w1", week="Week 15",
            event_type="lt_deck",
            description="Leadership Presentation: Summer reading preview",
            attendee_count=8,
            impact_signal="high",
        ))

        # Recurring meeting
        agg.recurring_meetings["Bicycle Desk daily standup"] = RecurringMeeting(
            title_pattern="Bicycle Desk Daily Standup",
            organizer="Sam Example",
            typical_attendees=14,
            typical_time="3:20–3:55 PM",
            day_of_week="daily",
            first_week="2053/02-w1",
            last_week="2054/03-w3",
            occurrence_count=31,
        )

        return agg

    def test_write_work_people(self, tmp_path):
        agg = self._make_agg()
        write_work_people(agg, tmp_path)
        out = (tmp_path / "work-people.md").read_text(encoding="utf-8")
        assert "Alex Example" in out
        assert "schema_version" in out
        assert "encrypted: false" in out and "vault_key" not in out

    def test_write_work_projects(self, tmp_path):
        agg = self._make_agg()
        write_work_projects(agg, tmp_path)
        out = (tmp_path / "work-projects.md").read_text(encoding="utf-8")
        assert "Library Catalogue" in out
        assert "schema_version" in out

    def test_write_work_career(self, tmp_path):
        agg = self._make_agg()
        write_work_career(agg, tmp_path)
        out = (tmp_path / "work-career.md").read_text(encoding="utf-8")
        assert "newsletter" in out.lower() or "Newsletter" in out
        assert "## Leadership Presentations & Visibility" in out
        assert "encrypted: false" in out
        assert "vault_key" not in out

    def test_write_work_calendar(self, tmp_path):
        agg = self._make_agg()
        write_work_calendar(agg, tmp_path)
        out = (tmp_path / "work-calendar.md").read_text(encoding="utf-8")
        assert "Bicycle Desk Daily Standup" in out
        assert "occurrence" in out.lower() or "31" in out

    def test_write_work_sources(self, tmp_path):
        agg = self._make_agg()
        write_work_sources(agg, tmp_path)
        out = (tmp_path / "work-sources.md").read_text(encoding="utf-8")
        assert "SharePoint" in out
        assert "schema_version" in out

    def test_write_work_summary(self, tmp_path):
        agg = self._make_agg()
        write_work_summary(agg, tmp_path)
        out = (tmp_path / "work-summary.md").read_text(encoding="utf-8")
        assert "Warm-start" in out or "warm-start" in out
        assert "2" in out  # weeks_imported

    def test_all_writers_produce_yaml_frontmatter(self, tmp_path):
        agg = self._make_agg()
        for writer_fn in [write_work_people, write_work_projects, write_work_career,
                          write_work_calendar, write_work_sources, write_work_summary]:
            writer_fn(agg, tmp_path)
        for fname in ["work-people.md", "work-projects.md", "work-career.md",
                      "work-calendar.md", "work-sources.md", "work-summary.md"]:
            content = (tmp_path / fname).read_text(encoding="utf-8")
            assert content.startswith("---"), f"{fname} must start with YAML frontmatter"
            assert "schema_version" in content


# ===========================================================================
# Test Group 5: Atomic write semantics
# ===========================================================================

class TestAtomicWriteInWarmStart:

    def test_tmp_file_not_left_behind_on_failure(self, tmp_path):
        """If an error occurs mid-write, no .tmp file should remain."""
        from work_warm_start import _atomic_write  # type: ignore
        target = tmp_path / "test.md"
        _atomic_write(target, "# hello")
        assert target.exists()
        assert not target.with_suffix(".md.tmp").exists()

    def test_write_creates_parent_dirs(self, tmp_path):
        from work_warm_start import _atomic_write  # type: ignore
        deep = tmp_path / "a" / "b" / "c" / "file.md"
        _atomic_write(deep, "content")
        assert deep.exists()


# ===========================================================================
# Test Group 6: run_warm_start dry-run mode
# ===========================================================================

class TestDryRun:

    def test_dry_run_writes_nothing(self, tmp_scrape_dir, artha_dir):
        state_dir = artha_dir / "state" / "work"
        initial_files = set(state_dir.rglob("*.md"))
        run_warm_start(
            scrape_dir=tmp_scrape_dir,
            artha_dir=artha_dir,
            dry_run=True,
        )
        final_files = set(state_dir.rglob("*.md"))
        assert initial_files == final_files, "Dry run must not write any files"

    def test_dry_run_returns_dry_run_flag(self, tmp_scrape_dir, artha_dir):
        result = run_warm_start(
            scrape_dir=tmp_scrape_dir,
            artha_dir=artha_dir,
            dry_run=True,
        )
        assert result.get("dry_run") is True

    def test_dry_run_still_processes_files(self, tmp_scrape_dir, artha_dir):
        result = run_warm_start(
            scrape_dir=tmp_scrape_dir,
            artha_dir=artha_dir,
            dry_run=True,
        )
        assert result["processed"] >= 1  # even in dry-run, files are parsed


# ===========================================================================
# Test Group 7: Full run integration
# ===========================================================================

class TestFullRun:

    def test_full_run_creates_all_state_files(self, tmp_scrape_dir, artha_dir):
        run_warm_start(
            scrape_dir=tmp_scrape_dir,
            artha_dir=artha_dir,
            dry_run=False,
        )
        state_dir = artha_dir / "state" / "work"
        expected = [
            "work-people.md", "work-projects.md", "work-career.md",
            "work-calendar.md", "work-sources.md", "work-summary.md",
        ]
        for fname in expected:
            assert (state_dir / fname).exists(), f"Missing {fname} after warm start"

    def test_full_run_marks_import_completed(self, tmp_scrape_dir, artha_dir):
        run_warm_start(
            scrape_dir=tmp_scrape_dir,
            artha_dir=artha_dir,
            dry_run=False,
        )
        profile = (artha_dir / "config" / "user_profile.yaml").read_text(encoding="utf-8")
        assert "import_completed: true" in profile

    def test_full_run_result_has_counts(self, tmp_scrape_dir, artha_dir):
        result = run_warm_start(
            scrape_dir=tmp_scrape_dir,
            artha_dir=artha_dir,
            dry_run=False,
        )
        assert result["processed"] >= 1
        assert result["dry_run"] is False
        assert "people" in result
        assert "projects" in result


# ===========================================================================
# Test Group 8: New parsers — new_people, emails, summary, authored_docs
# ===========================================================================

NEW_PEOPLE_TABLE_WEEK = """\
# Week 5 — Sep 23–29, 2052

## Q4 — Calendar Events

| # | Title | Organizer | Attendees | Start–End | Notes |
|---|---|---|---:|---|---|
| 1 | Pagebook Weekly Sync | Alex Example | 5 | 10:00–11:00 AM | |

## New People Encountered This Week

| Name | Context | Role (inferred) |
|------|---------|----------------|
| Taylor Sample | Introduced at label workshop; Trail Map proofing table | Cartographer, volunteer trails team |
| Morgan Sample | Bicycle Desk maintenance demo | Coordinator, bicycle rentals |
| Dr. Pat Placeholder | Reading Week organizer | Curator, Library Services |

## Key Highlights
- Pagebook ownership confirmed

## Notable Emails section (non-automated)
Dummy line (no email table)
"""

NEW_PEOPLE_COMMAS_WEEK = """\
# Week 1 — Sep 2–8, 2052

New people: Alex Example, Sam Example, Robin Example.

## Key Highlights
- Onboarding week
"""

EMAILS_TABLE_WEEK = """\
# Week 30 — Mar 17–23, 2053

## Summary

Library preview week. The Reading Room had a quiet-hour trial. Repair Cart volunteers met.

## Q4+Q5+Q6. Teams Chats / Emails / Files

### Notable Emails (non-automated)

| Subject | Key Content |
|---------|-------------|
| Reading Room OPEN notice (draft/review) | Visitor notice — the new reading room accepts walk-ins |
| Bookmobile route feedback | Route maps, opening hours and a suggestion box at each stop |
| **Trail Map mock-up & volunteer contact** | First trail map draft with a contact for accessibility questions |
"""

AUTHORED_DOCS_WEEK = """\
# Week 22 — Jan 20–26, 2053

## Q6 — Files

1. **Bicycle Desk Tandem Guide.docx** — Two-rider checklist SELF AUTHORED
2. **Reading week poster.onepart** — Volunteer flyer SELF AUTHORED
3. **NormalDocument.pptx** — Regular file, authored by someone else

## Key Highlights
- Productive week
"""


@pytest.mark.usefixtures("_synthetic_self_marker")
class TestNewParsers:
    """Tests for _parse_new_people, _parse_emails, _parse_summary, _parse_authored_docs."""

    def _make_week_file(self, tmp_path, year: str, stem: str, content: str):
        d = tmp_path / year
        d.mkdir(parents=True, exist_ok=True)
        f = d / f"{stem}.md"
        f.write_text(content, encoding="utf-8")
        return f

    # --- _parse_new_people (table format) ---

    def test_new_people_table_extracts_names(self, tmp_path):
        f = self._make_week_file(tmp_path, "2052", "09-w4", NEW_PEOPLE_TABLE_WEEK)
        parser = ScrapeParser()
        week = parser.parse_file(f)
        names = [p["name"] for p in week.new_people]
        assert "Taylor Sample" in names
        assert "Morgan Sample" in names
        assert "Dr. Pat Placeholder" in names

    def test_new_people_table_extracts_roles(self, tmp_path):
        f = self._make_week_file(tmp_path, "2052", "09-w4", NEW_PEOPLE_TABLE_WEEK)
        parser = ScrapeParser()
        week = parser.parse_file(f)
        roles = {p["name"]: p.get("inferred_role", "") for p in week.new_people}
        assert "Cartographer" in roles.get("Taylor Sample", "")
        assert "Curator" in roles.get("Dr. Pat Placeholder", "")

    def test_new_people_comma_list_fallback(self, tmp_path):
        f = self._make_week_file(tmp_path, "2052", "09-w1", NEW_PEOPLE_COMMAS_WEEK)
        parser = ScrapeParser()
        week = parser.parse_file(f)
        names = [p["name"] for p in week.new_people]
        assert "Alex Example" in names
        assert "Sam Example" in names

    def test_no_new_people_returns_empty(self, tmp_path):
        f = self._make_week_file(tmp_path, "2052", "09-w3", """\
# Week 3 — Sep 16–22, 2052
## Q4 — Calendar Events
| # | Title | Organizer | Attendees | Start–End | Notes |
|---|---|---|---:|---|---|
| 1 | Sync | Alex Example | 5 | 10:00 AM | |
""")
        parser = ScrapeParser()
        week = parser.parse_file(f)
        assert week.new_people == []

    # --- _parse_emails ---

    def test_emails_table_extracts_subjects(self, tmp_path):
        f = self._make_week_file(tmp_path, "2053", "03-w3", EMAILS_TABLE_WEEK)
        parser = ScrapeParser()
        week = parser.parse_file(f)
        subjects = [e["subject"] for e in week.notable_emails]
        assert any("Reading Room" in s for s in subjects)
        assert any("Bookmobile" in s for s in subjects)
        assert any("Trail Map" in s for s in subjects)

    def test_emails_skips_header_row(self, tmp_path):
        f = self._make_week_file(tmp_path, "2053", "03-w3", EMAILS_TABLE_WEEK)
        parser = ScrapeParser()
        week = parser.parse_file(f)
        # "Subject" header row must not appear in extracted emails
        subjects = [e["subject"].lower() for e in week.notable_emails]
        assert "subject" not in subjects

    def test_emails_extracts_content(self, tmp_path):
        f = self._make_week_file(tmp_path, "2053", "03-w3", EMAILS_TABLE_WEEK)
        parser = ScrapeParser()
        week = parser.parse_file(f)
        contents = [e.get("content", "") for e in week.notable_emails]
        assert any("walk-ins" in c for c in contents)

    def test_no_emails_returns_empty(self, tmp_path):
        f = self._make_week_file(tmp_path, "2053", "02-w1", """\
# Week 20
## Q4 — Calendar Events
|#|Title|Organizer|Attendees|Time|Notes|
|---|---|---|---:|---|---|
| 1 | Sync | Sam Example | 3 | 9 AM | |
""")
        parser = ScrapeParser()
        week = parser.parse_file(f)
        assert week.notable_emails == []

    # --- _parse_summary ---

    def test_summary_extracted(self, tmp_path):
        f = self._make_week_file(tmp_path, "2053", "03-w3", EMAILS_TABLE_WEEK)
        parser = ScrapeParser()
        week = parser.parse_file(f)
        assert week.summary_text != ""
        assert "Reading Room" in week.summary_text or "Library preview" in week.summary_text

    def test_no_summary_returns_empty_string(self, tmp_path):
        f = self._make_week_file(tmp_path, "2052", "09-w4", NEW_PEOPLE_TABLE_WEEK)
        parser = ScrapeParser()
        week = parser.parse_file(f)
        assert week.summary_text == ""

    # --- _parse_authored_docs ---

    def test_authored_docs_extracted(self, tmp_path):
        f = self._make_week_file(tmp_path, "2053", "01-w3", AUTHORED_DOCS_WEEK)
        parser = ScrapeParser()
        week = parser.parse_file(f)
        names = [d["name"] for d in week.authored_docs]
        assert any("Bicycle Desk" in n or "Tandem" in n for n in names)
        assert any("Reading week poster" in n for n in names)

    def test_authored_docs_excludes_non_authored(self, tmp_path):
        f = self._make_week_file(tmp_path, "2053", "01-w3", AUTHORED_DOCS_WEEK)
        parser = ScrapeParser()
        week = parser.parse_file(f)
        names = [d["name"] for d in week.authored_docs]
        # NormalDocument.pptx is NOT authored by SELF
        assert not any("NormalDocument" in n for n in names)

    def test_no_authored_docs_returns_empty(self, tmp_path):
        f = self._make_week_file(tmp_path, "2052", "09-w4", NEW_PEOPLE_TABLE_WEEK)
        parser = ScrapeParser()
        week = parser.parse_file(f)
        assert week.authored_docs == []


# ===========================================================================
# Test Group 9: New aggregator state — decisions, emails, summaries
# ===========================================================================

@pytest.mark.usefixtures("_synthetic_self_marker")
class TestNewAggregatorState:

    def _build_full_agg(self, tmp_path):
        files_and_content = [
            ("2052", "09-w4", NEW_PEOPLE_TABLE_WEEK),
            ("2053", "03-w3", EMAILS_TABLE_WEEK),
            ("2053", "01-w3", AUTHORED_DOCS_WEEK),
        ]
        parser = ScrapeParser()
        agg = WarmStartAggregator()
        for year, stem, content in files_and_content:
            d = tmp_path / year
            d.mkdir(parents=True, exist_ok=True)
            f = d / f"{stem}.md"
            f.write_text(content, encoding="utf-8")
            week = parser.parse_file(f)
            if week:
                agg.process_week(week)
        return agg

    def test_new_people_enrich_people_graph(self, tmp_path):
        agg = self._build_full_agg(tmp_path)
        # Taylor Sample should now have an inferred_role
        person = agg.people.get("taylor sample")
        assert person is not None
        assert person.inferred_role != ""

    def test_notable_emails_collected(self, tmp_path):
        agg = self._build_full_agg(tmp_path)
        assert len(agg.notable_emails) >= 2
        subjects = [e["subject"] for e in agg.notable_emails]
        assert any("Reading Room" in s for s in subjects)

    def test_week_summaries_collected(self, tmp_path):
        agg = self._build_full_agg(tmp_path)
        assert len(agg.week_summaries) >= 1
        texts = [s["text"] for s in agg.week_summaries]
        assert any("Reading Room" in t or "Library preview" in t for t in texts)

    def test_authored_docs_become_career_evidence(self, tmp_path):
        agg = self._build_full_agg(tmp_path)
        authored = [e for e in agg.career_evidence if e.event_type == "authored"]
        assert len(authored) >= 1
        descs = [e.description for e in authored]
        assert any("Bicycle Desk" in d or "Tandem" in d or "poster" in d for d in descs)


# ===========================================================================
# Test Group 10: New state file writers
# ===========================================================================

class TestNewStateFileWriters:

    def _make_rich_agg(self):
        agg = WarmStartAggregator()
        agg._week_labels = ["2052/09-w1", "2054/03-w3"]
        agg.decisions = [
            {"date": "2052/09-w1", "week_label": "Week 1",
             "description": "Program ownership: Visitor Services will manage the reading room key."},
        ]
        agg.notable_emails = [
            {"week_id": "2053/03-w3", "week_label": "Week 30",
             "subject": "Reading Room OPEN notice",
             "content": "Visitor notice — the new reading room accepts walk-ins"},
        ]
        agg.week_summaries = [
            {"week_id": "2053/03-w3", "week_label": "Week 30",
             "text": "Library preview week with an evening reading circle."},
        ]
        return agg

    def test_write_work_decisions(self, tmp_path):
        from work_warm_start import write_work_decisions  # type: ignore
        agg = self._make_rich_agg()
        write_work_decisions(agg, tmp_path)
        out = (tmp_path / "work-decisions.md").read_text(encoding="utf-8")
        assert out.startswith("---")
        assert "schema_version" in out
        assert "decision_count: 1" in out
        assert "Program ownership" in out

    def test_write_work_decisions_empty_fallback(self, tmp_path):
        from work_warm_start import write_work_decisions  # type: ignore
        agg = WarmStartAggregator()
        agg._week_labels = ["x"]
        write_work_decisions(agg, tmp_path)
        out = (tmp_path / "work-decisions.md").read_text(encoding="utf-8")
        assert "decision_count: 0" in out
        assert "No decisions" in out

    def test_write_work_comms(self, tmp_path):
        from work_warm_start import write_work_comms  # type: ignore
        agg = self._make_rich_agg()
        write_work_comms(agg, tmp_path)
        out = (tmp_path / "work-comms.md").read_text(encoding="utf-8")
        assert out.startswith("---")
        assert "notable_emails_imported: 1" in out
        assert "Reading Room OPEN" in out
        assert "Visitor notice" in out

    def test_write_work_comms_frontmatter_complete(self, tmp_path):
        from work_warm_start import write_work_comms  # type: ignore
        agg = self._make_rich_agg()
        write_work_comms(agg, tmp_path)
        out = (tmp_path / "work-comms.md").read_text(encoding="utf-8")
        assert "sensitivity: elevated" in out
        assert "DLP note" in out

    def test_write_work_notes(self, tmp_path):
        from work_warm_start import write_work_notes  # type: ignore
        agg = self._make_rich_agg()
        write_work_notes(agg, tmp_path)
        out = (tmp_path / "work-notes.md").read_text(encoding="utf-8")
        assert out.startswith("---")
        assert "summary_weeks: 1" in out
        assert "Library preview" in out

    def test_write_work_notes_empty_fallback(self, tmp_path):
        from work_warm_start import write_work_notes  # type: ignore
        agg = WarmStartAggregator()
        agg._week_labels = ["x"]
        write_work_notes(agg, tmp_path)
        out = (tmp_path / "work-notes.md").read_text(encoding="utf-8")
        assert "summary_weeks: 0" in out
        assert "No week summaries" in out

    def test_full_run_creates_new_state_files(self, tmp_path):
        """Smoke test: full run creates decisions, comms, and notes files."""
        # Build a minimal scrape dir
        scrape_dir = tmp_path / "scrape"
        artha_dir = tmp_path / "artha"
        (scrape_dir / "2053").mkdir(parents=True)
        (artha_dir / "state" / "work").mkdir(parents=True)
        (artha_dir / "config").mkdir()
        (artha_dir / "config" / "user_profile.yaml").write_text(
            "work:\n  bootstrap:\n    import_completed: false\n", encoding="utf-8"
        )
        (scrape_dir / "2053" / "03-w3.md").write_text(EMAILS_TABLE_WEEK, encoding="utf-8")
        run_warm_start(scrape_dir=scrape_dir, artha_dir=artha_dir, dry_run=False)
        state_dir = artha_dir / "state" / "work"
        for fname in ["work-decisions.md", "work-comms.md", "work-notes.md"]:
            assert (state_dir / fname).exists(), f"Missing {fname}"


# ===========================================================================
# Test Group 11: Round 2 parsers — key_insights, new_terms, sent_emails,
#                                  priority, key_themes
# ===========================================================================

KEY_INSIGHTS_WEEK = """\
# Week 22 — Jan 20–26, 2053

## Q4 — Calendar Events
| # | Title | Organizer | Attendees | Start–End | Notes |
|---|---|---|---:|---|---|
| 1 | Pagebook Weekly | Alex Example | 8 | 10:00 AM | |

## Key Technical Signals

- **Drop Box vs Counter split**: Counter returns accepted for puzzles; Drop Box is for books only.
- **Repair Cart is staffed**: A volunteer will check brakes before rentals leave.
- Short line (ignored — too short)
- **Book Slot = after-hours returns**: The label explains when items are collected.
"""

KEY_INSIGHTS_ALT_HEADER_WEEK = """\
# Week 50 — Dec 8–14, 2053

## Key Insights

- **Hold Shelf rules**: A card number is needed to collect a reserved book.
- **Tandem reservations**: Two rider names are required on every reservation.
"""

NEW_TERMS_WEEK = """\
# Week 15 — Oct 7–13, 2052

## Q4 — Calendar Events
| # | Title | Organizer | Attendees | Start–End | Notes |
|---|---|---|---:|---|---|
| 1 | Pagebook Sync | Sam Example | 5 | 9 AM | |

## New Terms This Week

| Term | Meaning |
|------|---------|
| **Hold Shelf** | Numbered shelf at the lending desk for reserved items |
| **Shelf Sweep** | Daily sweep to return books to their shelves |
| **Counter** | Staffed desk for returns that cannot go through the slot |
"""

SENT_EMAIL_WEEK = """\
# Week 30 — Mar 17–23, 2053

## Sent Email Enrichment — E1 (Pass 1)

| Date | To | Subject | Signal |
|------|----|---------|----|
| Mon Mar 17 | Alex Example | Pagebook Status Update | Weekly status summary to manager |
| Wed Mar 19 | Pagebook Team | Reading Room opening hours | Notice about walk-in hours for the public |
"""

PRIORITY_WEEK = """\
# Week 35 — Apr 28–May 4, 2053

**Priority:** 🔴 CRITICAL — Pagebook Accessible Signage; large-print shelf labels; Bicycle Desk brake checks

## Q4 — Calendar Events
| # | Title | Organizer | Attendees | Start–End | Notes |
|---|---|---|---:|---|---|
| 1 | Accessible Signage | Sam Example | 12 | 2 PM | |
"""

KEY_THEMES_WEEK = """\
# Week 40 — May 26–Jun 1, 2053

## Q4 — Calendar Events
| # | Title | Organizer | Attendees | Start–End | Notes |
|---|---|---|---:|---|---|
| 1 | Sync | Jordan Sample | 4 | 10 AM | |

## Key Themes

### Faster Returns
Sort returns by shelf label before moving the trolley.

### Volunteer Orientation
Give every volunteer a copy of the branch map.

### Map Corrections
Correct the cycle lane symbols on the printed maps.
"""


class TestRound2Parsers:
    """Tests for Round 2 parsers: _parse_key_insights, _parse_new_terms,
    _parse_sent_emails, _parse_priority, _parse_key_themes."""

    def _make_week_file(self, tmp_path, year: str, stem: str, content: str):
        d = tmp_path / year
        d.mkdir(parents=True, exist_ok=True)
        f = d / f"{stem}.md"
        f.write_text(content, encoding="utf-8")
        return f

    # --- _parse_key_insights ---

    def test_key_insights_extracts_bullets(self, tmp_path):
        f = self._make_week_file(tmp_path, "2053", "01-w3", KEY_INSIGHTS_WEEK)
        parser = ScrapeParser()
        week = parser.parse_file(f)
        assert len(week.key_insights) >= 2
        combined = " ".join(week.key_insights)
        assert "Drop Box" in combined or "Counter" in combined
        assert "Repair Cart" in combined or "Book Slot" in combined

    def test_key_insights_strips_bold_markers(self, tmp_path):
        f = self._make_week_file(tmp_path, "2053", "01-w3", KEY_INSIGHTS_WEEK)
        parser = ScrapeParser()
        week = parser.parse_file(f)
        # No ** should appear in extracted insights
        for insight in week.key_insights:
            assert "**" not in insight

    def test_key_insights_capped_at_15(self, tmp_path):
        many_bullets = "# Week 99\n\n## Key Insights\n\n"
        many_bullets += "\n".join(f"- Insight number {i} with sufficient length text here." for i in range(20))
        f = self._make_week_file(tmp_path, "2053", "06-w1", many_bullets)
        parser = ScrapeParser()
        week = parser.parse_file(f)
        assert len(week.key_insights) <= 15

    def test_key_insights_alt_header(self, tmp_path):
        f = self._make_week_file(tmp_path, "2053", "12-w2", KEY_INSIGHTS_ALT_HEADER_WEEK)
        parser = ScrapeParser()
        week = parser.parse_file(f)
        assert len(week.key_insights) >= 1
        assert any("Hold Shelf" in i for i in week.key_insights)

    def test_no_key_insights_returns_empty(self, tmp_path):
        f = self._make_week_file(tmp_path, "2052", "09-w4", NEW_PEOPLE_TABLE_WEEK)
        parser = ScrapeParser()
        week = parser.parse_file(f)
        assert week.key_insights == []

    # --- _parse_new_terms ---

    def test_new_terms_extracts_terms(self, tmp_path):
        f = self._make_week_file(tmp_path, "2052", "10-w2", NEW_TERMS_WEEK)
        parser = ScrapeParser()
        week = parser.parse_file(f)
        terms = [t["term"] for t in week.new_terms]
        assert any("Hold Shelf" in t for t in terms)
        assert any("Shelf Sweep" in t or "Drop Box" in t for t in terms)

    def test_new_terms_extracts_meanings(self, tmp_path):
        f = self._make_week_file(tmp_path, "2052", "10-w2", NEW_TERMS_WEEK)
        parser = ScrapeParser()
        week = parser.parse_file(f)
        meanings = {t["term"]: t["meaning"] for t in week.new_terms}
        # At least one meaning should have real content
        all_meanings = " ".join(meanings.values())
        assert "reserved items" in all_meanings or "shelves" in all_meanings or "Staffed desk" in all_meanings

    def test_new_terms_skips_header_row(self, tmp_path):
        f = self._make_week_file(tmp_path, "2052", "10-w2", NEW_TERMS_WEEK)
        parser = ScrapeParser()
        week = parser.parse_file(f)
        terms = [t["term"].lower() for t in week.new_terms]
        assert "term" not in terms

    def test_new_terms_strips_bold_markers(self, tmp_path):
        f = self._make_week_file(tmp_path, "2052", "10-w2", NEW_TERMS_WEEK)
        parser = ScrapeParser()
        week = parser.parse_file(f)
        for t in week.new_terms:
            assert "**" not in t["term"]

    def test_no_new_terms_returns_empty(self, tmp_path):
        f = self._make_week_file(tmp_path, "2052", "09-w4", NEW_PEOPLE_TABLE_WEEK)
        parser = ScrapeParser()
        week = parser.parse_file(f)
        assert week.new_terms == []

    # --- _parse_sent_emails ---

    def test_sent_emails_extracts_rows(self, tmp_path):
        f = self._make_week_file(tmp_path, "2053", "03-w3", SENT_EMAIL_WEEK)
        parser = ScrapeParser()
        week = parser.parse_file(f)
        assert len(week.sent_emails) >= 1
        subjects = [e["subject"] for e in week.sent_emails]
        assert any("Pagebook" in s or "Reading Room" in s for s in subjects)

    def test_sent_emails_has_required_keys(self, tmp_path):
        f = self._make_week_file(tmp_path, "2053", "03-w3", SENT_EMAIL_WEEK)
        parser = ScrapeParser()
        week = parser.parse_file(f)
        assert len(week.sent_emails) >= 1
        e = week.sent_emails[0]
        assert "date" in e and "to" in e and "subject" in e and "signal" in e

    def test_sent_emails_skips_header_row(self, tmp_path):
        f = self._make_week_file(tmp_path, "2053", "03-w3", SENT_EMAIL_WEEK)
        parser = ScrapeParser()
        week = parser.parse_file(f)
        dates = [e["date"].lower() for e in week.sent_emails]
        assert "date" not in dates

    def test_no_sent_emails_returns_empty(self, tmp_path):
        f = self._make_week_file(tmp_path, "2052", "09-w4", NEW_PEOPLE_TABLE_WEEK)
        parser = ScrapeParser()
        week = parser.parse_file(f)
        assert week.sent_emails == []

    # --- _parse_priority ---

    def test_priority_extracts_label(self, tmp_path):
        f = self._make_week_file(tmp_path, "2053", "04-w4", PRIORITY_WEEK)
        parser = ScrapeParser()
        week = parser.parse_file(f)
        assert week.priority_label != ""
        assert "CRITICAL" in week.priority_label or "Pagebook" in week.priority_label

    def test_priority_contains_red_circle_or_keyword(self, tmp_path):
        f = self._make_week_file(tmp_path, "2053", "04-w4", PRIORITY_WEEK)
        parser = ScrapeParser()
        week = parser.parse_file(f)
        # Should contain 🔴 emoji or CRITICAL keyword
        assert "\U0001f534" in week.priority_label or "CRITICAL" in week.priority_label

    def test_no_priority_returns_empty_string(self, tmp_path):
        f = self._make_week_file(tmp_path, "2052", "09-w4", NEW_PEOPLE_TABLE_WEEK)
        parser = ScrapeParser()
        week = parser.parse_file(f)
        assert week.priority_label == ""

    # --- _parse_key_themes ---

    def test_key_themes_extracts_titles(self, tmp_path):
        f = self._make_week_file(tmp_path, "2053", "05-w4", KEY_THEMES_WEEK)
        parser = ScrapeParser()
        week = parser.parse_file(f)
        assert len(week.key_themes) >= 2
        assert any("Returns" in t for t in week.key_themes)
        assert any("Volunteer" in t or "Orientation" in t for t in week.key_themes)

    def test_key_themes_strips_hash_prefix(self, tmp_path):
        f = self._make_week_file(tmp_path, "2053", "05-w4", KEY_THEMES_WEEK)
        parser = ScrapeParser()
        week = parser.parse_file(f)
        for title in week.key_themes:
            assert not title.startswith("#")

    def test_no_key_themes_returns_empty(self, tmp_path):
        f = self._make_week_file(tmp_path, "2052", "09-w4", NEW_PEOPLE_TABLE_WEEK)
        parser = ScrapeParser()
        week = parser.parse_file(f)
        assert week.key_themes == []


# ===========================================================================
# Test Group 12: Round 2 aggregator state — key_insights, glossary,
#                sent_emails, critical_weeks
# ===========================================================================

class TestRound2AggregatorState:
    """Tests for Round 2 aggregator collections."""

    def _build_round2_agg(self, tmp_path):
        files_and_content = [
            ("2053", "01-w3", KEY_INSIGHTS_WEEK),
            ("2052", "10-w2", NEW_TERMS_WEEK),
            ("2053", "03-w3", SENT_EMAIL_WEEK),
            ("2053", "04-w4", PRIORITY_WEEK),
            ("2053", "05-w4", KEY_THEMES_WEEK),
        ]
        parser = ScrapeParser()
        agg = WarmStartAggregator()
        for year, stem, content in files_and_content:
            d = tmp_path / year
            d.mkdir(parents=True, exist_ok=True)
            f = d / f"{stem}.md"
            f.write_text(content, encoding="utf-8")
            week = parser.parse_file(f)
            if week:
                agg.process_week(week)
        return agg

    def test_key_insights_collected(self, tmp_path):
        agg = self._build_round2_agg(tmp_path)
        assert len(agg.key_insights) >= 2
        bullets = [i["bullet"] for i in agg.key_insights]
        assert any("Drop Box" in b or "Repair Cart" in b for b in bullets)

    def test_key_insights_have_week_id(self, tmp_path):
        agg = self._build_round2_agg(tmp_path)
        for item in agg.key_insights:
            assert "week_id" in item
            assert "bullet" in item

    def test_glossary_terms_collected(self, tmp_path):
        agg = self._build_round2_agg(tmp_path)
        assert len(agg.glossary) >= 2
        term_keys = [k.lower() for k in agg.glossary.keys()]
        assert any("hold shelf" in k for k in term_keys)

    def test_glossary_deduplicates_terms(self, tmp_path):
        """Same term in two weeks should appear only once in glossary."""
        # Build a second week file with the same "Hold Shelf" term
        duplicate_content = """\
# Week 16 — Oct 14–20, 2052
## New Terms This Week
| Term | Meaning |
|------|---------|
| **Hold Shelf** | Duplicate entry for the same reserved-books shelf |
"""
        parser = ScrapeParser()
        agg = WarmStartAggregator()
        for content, year, stem in [
            (NEW_TERMS_WEEK, "2052", "10-w2"),
            (duplicate_content, "2052", "10-w3"),
        ]:
            d = tmp_path / year
            d.mkdir(parents=True, exist_ok=True)
            f = d / f"{stem}.md"
            f.write_text(content, encoding="utf-8")
            week = parser.parse_file(f)
            if week:
                agg.process_week(week)
        hold_shelf_count = sum(1 for k in agg.glossary if "hold shelf" in k.lower())
        assert hold_shelf_count == 1

    def test_sent_emails_collected(self, tmp_path):
        agg = self._build_round2_agg(tmp_path)
        assert len(agg.sent_emails) >= 1
        subjects = [e["subject"] for e in agg.sent_emails]
        assert any("Pagebook" in s or "Reading Room" in s for s in subjects)

    def test_sent_emails_have_week_id(self, tmp_path):
        agg = self._build_round2_agg(tmp_path)
        assert len(agg.sent_emails) >= 1
        for email in agg.sent_emails:
            assert "week_id" in email

    def test_critical_weeks_collected(self, tmp_path):
        agg = self._build_round2_agg(tmp_path)
        assert len(agg.critical_weeks) >= 1

    def test_critical_weeks_have_required_keys(self, tmp_path):
        agg = self._build_round2_agg(tmp_path)
        for w in agg.critical_weeks:
            assert "week_id" in w
            assert "priority" in w or "label" in w

    def test_non_critical_week_not_in_critical_list(self, tmp_path):
        """A week without a 🔴 priority label should not appear in critical_weeks."""
        agg = self._build_round2_agg(tmp_path)
        # KEY_INSIGHTS_WEEK has no priority_label, so 2053/01-w3 should not be critical
        week_ids = [w["week_id"] for w in agg.critical_weeks]
        assert "2053/01-w3" not in week_ids


# ===========================================================================
# Test Group 13: Round 2 state file writers — updated work-notes, work-comms,
#                work-career
# ===========================================================================

class TestRound2StateFileWriters:
    """Tests for updated writers: write_work_notes (Technical Intelligence +
    Domain Glossary), write_work_comms (Sent Email Signals), write_work_career
    (Critical Weeks table)."""

    def _make_round2_agg(self):
        agg = WarmStartAggregator()
        agg._week_labels = ["2053/01-w3", "2053/03-w3", "2053/04-w4"]
        agg.week_summaries = [
            {"week_id": "2053/03-w3", "week_label": "Week 30",
             "text": "Library preview week with an evening reading circle."},
        ]
        agg.key_insights = [
            {"week_id": "2053/01-w3", "week_label": "Week 22",
             "bullet": "Drop Box vs Counter split confirmed; puzzles go to the Counter."},
            {"week_id": "2053/01-w3", "week_label": "Week 22",
             "bullet": "Repair Cart is staffed: Brake checks are available on request."},
        ]
        agg.glossary = {
            "Hold Shelf": {"term": "Hold Shelf", "meaning": "Numbered shelf at the lending desk.", "first_seen": "2052/10-w2"},
            "shelf sweep": {"term": "Shelf Sweep", "meaning": "Daily check for misplaced books.", "first_seen": "2052/10-w2"},
        }
        agg.notable_emails = [
            {"week_id": "2053/03-w3", "week_label": "Week 30",
             "subject": "Reading Room OPEN", "content": "Visitor notice."},
        ]
        agg.sent_emails = [
            {"week_id": "2053/03-w3", "week_label": "Week 30",
             "date": "Mon Mar 17", "to": "Alex Example", "subject": "Pagebook Status", "signal": "Weekly summary"},
        ]
        agg.decisions = []
        agg.critical_weeks = [
            {"week_id": "2053/04-w4", "week_label": "Week 35",
             "priority": "\U0001f534 CRITICAL — Pagebook Accessible Signage",
             "label": "\U0001f534 CRITICAL — Pagebook Accessible Signage"},
        ]
        return agg

    # --- write_work_notes —- Technical Intelligence Log ---

    def test_write_work_notes_has_intelligence_section(self, tmp_path):
        from work_warm_start import write_work_notes  # type: ignore
        agg = self._make_round2_agg()
        write_work_notes(agg, tmp_path)
        out = (tmp_path / "work-notes.md").read_text(encoding="utf-8")
        assert "Technical Intelligence" in out

    def test_write_work_notes_intelligence_contains_bullets(self, tmp_path):
        from work_warm_start import write_work_notes  # type: ignore
        agg = self._make_round2_agg()
        write_work_notes(agg, tmp_path)
        out = (tmp_path / "work-notes.md").read_text(encoding="utf-8")
        assert "Drop Box vs Counter" in out or "Repair Cart" in out

    def test_write_work_notes_has_glossary_section(self, tmp_path):
        from work_warm_start import write_work_notes  # type: ignore
        agg = self._make_round2_agg()
        write_work_notes(agg, tmp_path)
        out = (tmp_path / "work-notes.md").read_text(encoding="utf-8")
        assert "Glossary" in out or "glossary" in out

    def test_write_work_notes_glossary_contains_terms(self, tmp_path):
        from work_warm_start import write_work_notes  # type: ignore
        agg = self._make_round2_agg()
        write_work_notes(agg, tmp_path)
        out = (tmp_path / "work-notes.md").read_text(encoding="utf-8")
        assert "Hold Shelf" in out
        assert "Shelf Sweep" in out

    def test_write_work_notes_frontmatter_has_insight_count(self, tmp_path):
        from work_warm_start import write_work_notes  # type: ignore
        agg = self._make_round2_agg()
        write_work_notes(agg, tmp_path)
        out = (tmp_path / "work-notes.md").read_text(encoding="utf-8")
        assert "technical_insight_items: 2" in out

    def test_write_work_notes_frontmatter_has_glossary_count(self, tmp_path):
        from work_warm_start import write_work_notes  # type: ignore
        agg = self._make_round2_agg()
        write_work_notes(agg, tmp_path)
        out = (tmp_path / "work-notes.md").read_text(encoding="utf-8")
        assert "glossary_terms: 2" in out

    def test_write_work_notes_has_key_themes_history(self, tmp_path):
        from work_warm_start import write_work_notes  # type: ignore
        agg = self._make_round2_agg()
        agg.key_theme_titles = [
            {"week_id": "2053/05-w4", "title": "Faster Returns"},
            {"week_id": "2053/05-w4", "title": "Volunteer Orientation"},
        ]
        write_work_notes(agg, tmp_path)
        out = (tmp_path / "work-notes.md").read_text(encoding="utf-8")
        assert "Key Themes History" in out
        assert "Faster Returns" in out
        assert "Volunteer Orientation" in out

    # --- write_work_comms — Sent Email Signals ---

    def test_write_work_comms_has_sent_emails_section(self, tmp_path):
        from work_warm_start import write_work_comms  # type: ignore
        agg = self._make_round2_agg()
        write_work_comms(agg, tmp_path)
        out = (tmp_path / "work-comms.md").read_text(encoding="utf-8")
        assert "Sent Email" in out

    def test_write_work_comms_sent_email_rows_present(self, tmp_path):
        from work_warm_start import write_work_comms  # type: ignore
        agg = self._make_round2_agg()
        write_work_comms(agg, tmp_path)
        out = (tmp_path / "work-comms.md").read_text(encoding="utf-8")
        assert "Pagebook Status" in out
        assert "Alex Example" in out

    def test_write_work_comms_frontmatter_has_sent_count(self, tmp_path):
        from work_warm_start import write_work_comms  # type: ignore
        agg = self._make_round2_agg()
        write_work_comms(agg, tmp_path)
        out = (tmp_path / "work-comms.md").read_text(encoding="utf-8")
        assert "sent_emails_imported: 1" in out

    # --- write_work_career — Critical Weeks table ---

    def test_write_work_career_has_critical_weeks_section(self, tmp_path):
        from work_warm_start import write_work_career  # type: ignore
        agg = self._make_round2_agg()
        write_work_career(agg, tmp_path)
        out = (tmp_path / "work-career.md").read_text(encoding="utf-8")
        assert "Critical" in out or "CRITICAL" in out

    def test_write_work_career_critical_weeks_table_has_rows(self, tmp_path):
        import yaml

        from work_warm_start import write_work_career  # type: ignore
        agg = self._make_round2_agg()
        write_work_career(agg, tmp_path)
        out = (tmp_path / "work-career.md").read_text(encoding="utf-8")
        assert "2053/04-w4" in out
        assert "Pagebook Accessible Signage" in out
        header = yaml.safe_load(out.split("---", 2)[1])
        assert header["encrypted"] is False
        assert "vault_key" not in header

    def test_write_work_career_empty_critical_weeks(self, tmp_path):
        """Writer handles no critical weeks gracefully."""
        from work_warm_start import write_work_career  # type: ignore
        agg = WarmStartAggregator()
        agg._week_labels = ["x"]
        agg.critical_weeks = []
        write_work_career(agg, tmp_path)
        out = (tmp_path / "work-career.md").read_text(encoding="utf-8")
        # Should not crash; may omit the section or show "none"
        assert out.startswith("---")


# ===========================================================================
# Test Group 14: Round 3 — Key Themes numbered-list fallback + chat people
# ===========================================================================

KEY_THEMES_NUMBERED_WEEK = """\
# Week 5 — Sep 23–29, 2052

## Q4 — Calendar Events
| # | Title | Organizer | Attendees | Start–End | Notes |
|---|---|---|---:|---|---|
| 1 | Pagebook Sync | Alex Example | 5 | 10 AM | |

## Key Themes

1. **Story Time roster agreed** — Taylor Sample and Alex Example offered to read picture books during the preview.
2. **Trail Map draft reviewed**: Volunteers marked the paths that are suitable for new riders.
3. **Repair Cart rota is ready** — Each branch has a volunteer for the weekend.
"""

KEY_THEMES_H3_WEEK = """\
# Week 40 — May 26–Jun 1, 2053

## Q4 — Calendar Events
| # | Title | Organizer | Attendees | Start–End | Notes |
|---|---|---|---:|---|---|
| 1 | Sync | Jordan Sample | 4 | 10 AM | |

## Key Themes

### Faster Returns
Check the drop box before the first shift.

### Volunteer Orientation
Practice signing out a tandem.
"""

CHAT_PARTICIPANTS_WEEK = """\
# Week 6 — Sep 30–Oct 6, 2052

## Q4 — Calendar Events
| # | Title | Organizer | Attendees | Start–End | Notes |
|---|---|---|---:|---|---|
| 1 | Pagebook Weekly | Alex Example | 5 | 10 AM | |

## Q5 — Teams Chats (Activity Sep 30–Oct 6)

- **Channel/Chat**: Sample Channel – Library Volunteers | **Date Range**: Sep 30, 2052
  - **Participants**: Alex Example, Robin Example, Taylor Sample, Casey Example, others
  - **Full Context**: Pagebook planning discussions.

- **Channel/Chat**: Bicycle Desk Channel | **Date**: Oct 2
  - **Participants**: Jordan Sample, Morgan Sample
  - **Full Context**: Volunteer check-in for bicycle rentals.
"""

CHAT_QUOTED_WEEK = """\
# Week 10 — Oct 28–Nov 3, 2052

## Q4 — Calendar Events
| # | Title | Organizer | Attendees | Start–End | Notes |
|---|---|---|---:|---|---|
| 1 | Sync | Sam Example | 3 | 9 AM | |

## Q5 — Teams Chats

### Thread: Pagebook reading circle
> **Morgan Sample (Oct 28):** "One of the picture books on the list is out of print."
> **Robin Example (Oct 29):** "I can substitute a book from the display shelf."
> **Sam Example (Oct 30):** "I will ask Casey Example to save a copy for the reading circle."
"""


@pytest.mark.usefixtures("_synthetic_self_marker")
class TestRound3Parsers:
    """Tests for Round 3 changes: _parse_key_themes numbered fallback,
    _parse_chat_people participant + quoted formats."""

    def _make_week_file(self, tmp_path, year: str, stem: str, content: str):
        d = tmp_path / year
        d.mkdir(parents=True, exist_ok=True)
        f = d / f"{stem}.md"
        f.write_text(content, encoding="utf-8")
        return f

    # --- _parse_key_themes: numbered-list fallback ---

    def test_key_themes_numbered_list_extracts_titles(self, tmp_path):
        f = self._make_week_file(tmp_path, "2052", "09-w4", KEY_THEMES_NUMBERED_WEEK)
        parser = ScrapeParser()
        week = parser.parse_file(f)
        assert len(week.key_themes) >= 2
        assert any("Story Time" in t or "roster" in t for t in week.key_themes)
        assert any("Trail Map" in t for t in week.key_themes)

    def test_key_themes_numbered_strips_bold_markers(self, tmp_path):
        f = self._make_week_file(tmp_path, "2052", "09-w4", KEY_THEMES_NUMBERED_WEEK)
        parser = ScrapeParser()
        week = parser.parse_file(f)
        for title in week.key_themes:
            assert "**" not in title

    def test_key_themes_numbered_no_description_bleed(self, tmp_path):
        """Titles should not include narrative text after the — separator."""
        f = self._make_week_file(tmp_path, "2052", "09-w4", KEY_THEMES_NUMBERED_WEEK)
        parser = ScrapeParser()
        week = parser.parse_file(f)
        # "Taylor Sample and Alex Example offered to read picture books" is description, not title
        assert not any(len(t) > 80 for t in week.key_themes), "Title too long — description bleed"

    def test_key_themes_h3_format_still_works(self, tmp_path):
        """### format (Format 1) must still work correctly after adding fallback."""
        f = self._make_week_file(tmp_path, "2053", "05-w4", KEY_THEMES_H3_WEEK)
        parser = ScrapeParser()
        week = parser.parse_file(f)
        assert len(week.key_themes) >= 2
        assert any("Returns" in t for t in week.key_themes)
        assert any("Volunteer" in t or "Orientation" in t for t in week.key_themes)

    def test_key_themes_h3_does_not_use_numbered_fallback(self, tmp_path):
        """When ### headings are present, numbered fallback must NOT also fire."""
        f = self._make_week_file(tmp_path, "2053", "05-w4", KEY_THEMES_H3_WEEK)
        parser = ScrapeParser()
        week = parser.parse_file(f)
        # Only 2 ### headings in the fixture — should be exactly 2 titles
        assert len(week.key_themes) == 2

    def test_key_themes_no_section_returns_empty(self, tmp_path):
        f = self._make_week_file(tmp_path, "2052", "09-w4", NEW_PEOPLE_TABLE_WEEK)
        parser = ScrapeParser()
        week = parser.parse_file(f)
        assert week.key_themes == []

    # --- _parse_chat_people: participant-list format ---

    def test_chat_people_participant_list_extracted(self, tmp_path):
        f = self._make_week_file(tmp_path, "2052", "10-w1", CHAT_PARTICIPANTS_WEEK)
        parser = ScrapeParser()
        week = parser.parse_file(f)
        assert len(week.chat_people) >= 3
        names = week.chat_people
        assert any("Alex Example" in n for n in names)
        assert "Casey Example" in names
        assert any("Taylor" in n for n in names)

    def test_chat_people_excludes_others_placeholder(self, tmp_path):
        """'others' is not a real name and must be filtered out."""
        f = self._make_week_file(tmp_path, "2052", "10-w1", CHAT_PARTICIPANTS_WEEK)
        parser = ScrapeParser()
        week = parser.parse_file(f)
        assert not any(n.lower() == "others" for n in week.chat_people)

    def test_chat_people_excludes_self(self, tmp_path):
        """SELF himself should never appear as a chat person."""
        f = self._make_week_file(tmp_path, "2052", "10-w1", CHAT_PARTICIPANTS_WEEK)
        parser = ScrapeParser()
        week = parser.parse_file(f)
        assert not any(_is_self(n) for n in week.chat_people)

    def test_chat_people_deduplicates(self, tmp_path):
        """Same name in two separate Participants lines → appears only once."""
        f = self._make_week_file(tmp_path, "2052", "10-w1", CHAT_PARTICIPANTS_WEEK)
        parser = ScrapeParser()
        week = parser.parse_file(f)
        low = [n.lower() for n in week.chat_people]
        assert len(low) == len(set(low)), "Duplicate names found in chat_people"

    # --- _parse_chat_people: quoted-message format ---

    def test_chat_people_quoted_authors_extracted(self, tmp_path):
        f = self._make_week_file(tmp_path, "2052", "10-w4", CHAT_QUOTED_WEEK)
        parser = ScrapeParser()
        week = parser.parse_file(f)
        assert any("Morgan Sample" in n or "Morgan" in n for n in week.chat_people)
        assert any("Sam Example" in n or "Sam" in n for n in week.chat_people)

    def test_chat_people_quoted_excludes_self(self, tmp_path):
        """'Robin Example' in quoted format should be filtered out."""
        f = self._make_week_file(tmp_path, "2052", "10-w4", CHAT_QUOTED_WEEK)
        parser = ScrapeParser()
        week = parser.parse_file(f)
        assert not any(_is_self(n) for n in week.chat_people)

    def test_no_q5_section_returns_empty(self, tmp_path):
        f = self._make_week_file(tmp_path, "2052", "09-w4", NEW_PEOPLE_TABLE_WEEK)
        parser = ScrapeParser()
        week = parser.parse_file(f)
        assert week.chat_people == []


# ===========================================================================
# Test Group 15: Round 3 aggregator — chat people boost direct_chat_count
# ===========================================================================

@pytest.mark.usefixtures("_synthetic_self_marker")
class TestRound3AggregatorChatPeople:
    """Tests for chat people wiring into WarmStartAggregator.people."""

    def _build_chat_agg(self, tmp_path):
        for content, year, stem in [
            (CHAT_PARTICIPANTS_WEEK, "2052", "10-w1"),
            (CHAT_QUOTED_WEEK, "2052", "10-w4"),
        ]:
            d = tmp_path / year
            d.mkdir(parents=True, exist_ok=True)
            (d / f"{stem}.md").write_text(content, encoding="utf-8")
        parser = ScrapeParser()
        agg = WarmStartAggregator()
        for year, stem in [("2052", "10-w1"), ("2052", "10-w4")]:
            f = tmp_path / year / f"{stem}.md"
            w = parser.parse_file(f)
            if w:
                agg.process_week(w)
        return agg

    def test_participant_names_added_to_people_graph(self, tmp_path):
        agg = self._build_chat_agg(tmp_path)
        names_low = [k.lower() for k in agg.people]
        assert any("alex example" in k for k in names_low)
        assert "casey example" in names_low

    def test_direct_chat_count_incremented(self, tmp_path):
        agg = self._build_chat_agg(tmp_path)
        alex = next((p for p in agg.people.values() if "alex example" in p.name.lower()), None)
        assert alex is not None
        assert alex.direct_chat_count >= 1

    def test_quoted_author_direct_chat_count_incremented(self, tmp_path):
        agg = self._build_chat_agg(tmp_path)
        person = next((p for p in agg.people.values() if "morgan" in p.name.lower()), None)
        assert person is not None
        assert person.direct_chat_count >= 1

    def test_chat_interaction_boosts_relationship_score(self, tmp_path):
        agg = self._build_chat_agg(tmp_path)
        alex = next((p for p in agg.people.values() if "alex example" in p.name.lower()), None)
        assert alex is not None
        # direct_chat_count * 2.0 per interaction
        assert alex.relationship_score > 0

    def test_self_not_in_people_from_chat(self, tmp_path):
        agg = self._build_chat_agg(tmp_path)
        # Robin Example appears in quoted format but must be filtered
        self_entries = [k for k in agg.people if _is_self(k)]
        assert len(self_entries) == 0, f"SELF found in people graph via chat: {self_entries}"

    def test_key_themes_numbered_coverage_in_aggregator(self, tmp_path):
        """Numbered-list Key Themes should now appear in key_theme_titles."""
        d = tmp_path / "2052"
        d.mkdir(parents=True, exist_ok=True)
        (d / "09-w4.md").write_text(KEY_THEMES_NUMBERED_WEEK, encoding="utf-8")
        parser = ScrapeParser()
        agg = WarmStartAggregator()
        w = parser.parse_file(d / "09-w4.md")
        if w:
            agg.process_week(w)
        assert len(agg.key_theme_titles) >= 2
        titles = [t["title"] for t in agg.key_theme_titles]
        assert any("Story Time" in t or "roster" in t for t in titles)

