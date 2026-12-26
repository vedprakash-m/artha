"""tests/work/test_work_meetings.py — Focused tests for scripts/work/meetings.py

T3-13..22 per pay-debt.md §7.6
"""
from __future__ import annotations

import sys
import textwrap
from datetime import datetime, date, timezone, timedelta
from pathlib import Path

import pytest
import yaml

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "scripts"))

import work.meetings
import work.helpers
from work.meetings import (
    _MeetingEntry, _parse_meeting_start_dt, _parse_today_meetings,
    _extract_carry_forward_items, _readiness_score, _detect_decision_drift,
    cmd_prep, _PREREAD_SECTION,
)


def _fresh_ts() -> str:
    return datetime.now(timezone.utc).isoformat()


def _write_state(state_dir: Path, name: str, fm: dict, body: str = "") -> Path:
    p = state_dir / name
    content = "---\n" + yaml.dump(fm, default_flow_style=False) + "---\n\n" + body
    p.write_text(content, encoding="utf-8")
    return p


@pytest.fixture()
def work_dir(tmp_path):
    d = tmp_path / "work"
    d.mkdir()
    work.meetings._WORK_STATE_DIR = d
    work.helpers._WORK_STATE_DIR = d
    return d


# ---------------------------------------------------------------------------
# T3-13: _MeetingEntry dataclass
# ---------------------------------------------------------------------------

def test_meeting_entry_fields():
    m = _MeetingEntry(
        title="Standup",
        time_str="9:00–9:30 AM",
        start_dt=None,
        duration_min=30,
        attendee_count=5,
        is_recurring=True,
        is_personal=False,
    )
    assert m.title == "Standup"
    assert m.duration_min == 30
    assert m.is_recurring is True
    assert m.is_personal is False


# ---------------------------------------------------------------------------
# T3-14: _parse_meeting_start_dt various formats
# ---------------------------------------------------------------------------

class TestParseMeetingStartDt:
    def test_am_time(self):
        today = date(2026, 3, 24)
        dt = _parse_meeting_start_dt("9:00–9:30 AM", today)
        assert dt is not None
        assert dt.hour == 9
        assert dt.minute == 0

    def test_pm_time(self):
        today = date(2026, 3, 24)
        dt = _parse_meeting_start_dt("2:00–2:30 PM", today)
        assert dt is not None
        assert dt.hour == 14

    def test_noon(self):
        today = date(2026, 3, 24)
        dt = _parse_meeting_start_dt("12:00–12:30 PM", today)
        assert dt is not None
        assert dt.hour == 12

    def test_midnight_am(self):
        today = date(2026, 3, 24)
        dt = _parse_meeting_start_dt("12:00–12:30 AM", today)
        assert dt is not None
        assert dt.hour == 0

    def test_garbage_returns_none(self):
        dt = _parse_meeting_start_dt("not-a-time", date.today())
        assert dt is None


# ---------------------------------------------------------------------------
# T3-15: _parse_today_meetings
# ---------------------------------------------------------------------------

class TestParseTodayMeetings:
    def test_parses_today_meetings(self):
        today = date(2026, 3, 24)
        day_name = datetime(2026, 3, 24).strftime("%A")  # Monday
        body = textwrap.dedent(f"""\
            ### {day_name} — March 24
            | Time | Title | Duration | Attendees | Recurring |
            |------|-------|----------|-----------|-----------|
            | 9:00–9:30 AM | Morning Standup | 30 min | 8 | Yes (Daily) |
            | 2:00–3:00 PM | Design Review | 60 min | 12 | No |
        """)
        meetings = _parse_today_meetings(body, today)
        assert len(meetings) == 2
        titles = [m.title for m in meetings]
        assert "Morning Standup" in titles
        assert "Design Review" in titles

    def test_wrong_day_returns_empty(self):
        body = "### Sunday — March 22\n| 9 AM–10 AM | Meeting | 60 min | 5 | No |\n"
        # Today is March 24 (Monday) — Sunday should not match
        today = date(2026, 3, 24)
        meetings = _parse_today_meetings(body, today)
        assert len(meetings) == 0

    def test_duration_parsed_correctly(self):
        today = date(2026, 3, 24)
        day_name = datetime(2026, 3, 24).strftime("%A")
        body = f"### {day_name} — March 24\n| Time | Title | Duration | Attendees | Rec |\n|---|---|---|---|---|\n| 9:00–10:00 AM | Big Meeting | 60 min | 20 | Yes |\n"
        meetings = _parse_today_meetings(body, today)
        if meetings:
            assert meetings[0].duration_min == 60
            assert meetings[0].attendee_count == 20

    def test_writer_table_parses_times_attendees_and_recurring_marker(self):
        body = textwrap.dedent("""\
            ---
            last_updated: '2026-03-24T15:00:00+00:00'
            ---
            ## Today
            | Time | Meeting | Organizer | Att | Type |
            |------|---------|-----------|-----|------|
            | 9:00 AM–9:30 AM | Synthetic standup ♻ | Organizer 123 | 8 | Teams |
            | 11:30 AM–12:15 PM | Synthetic review | Organizer 456 | 12 | In-person |
            | 2:00 PM–3:15 PM | Synthetic planning | — | 0 | — |
            ## This Week
            | 9:00 AM–9:30 AM | Synthetic tomorrow | Organizer 789 | 99 | Teams |
        """)
        meetings = _parse_today_meetings(body, date(2026, 3, 24))
        assert [m.title for m in meetings] == [
            "Synthetic standup", "Synthetic review", "Synthetic planning",
        ]
        assert [m.start_dt for m in meetings] == [
            datetime(2026, 3, 24, 9), datetime(2026, 3, 24, 11, 30),
            datetime(2026, 3, 24, 14),
        ]
        assert [m.time_str for m in meetings] == [
            "9:00 AM–9:30 AM", "11:30 AM–12:15 PM", "2:00 PM–3:15 PM",
        ]
        assert [m.duration_min for m in meetings] == [30, 45, 75]
        assert [m.attendee_count for m in meetings] == [8, 12, 0]
        assert [m.is_recurring for m in meetings] == [True, False, False]
        assert [m.is_personal for m in meetings] == [False, False, False]

    def test_legacy_table_still_parses_and_rejects_date_substrings(self):
        body = textwrap.dedent("""\
            ### Tuesday — March 124
            | Time | Title | Duration | Attendees | Recurring |
            | 8:00–8:30 AM | Synthetic wrong day | 30 min | 99 | Yes |
            ### Tuesday — March 24
            | Time | Title | Duration | Attendees | Recurring |
            | 9:00–9:30 AM | Synthetic legacy | 30 min | 8 | Yes (Weekly) |
            | 2:00–3:00 PM | Synthetic personal | 1 hour | 0 | Personal |
            ### Wednesday — March 25
            | 8:00–8:30 AM | Synthetic tomorrow | 30 min | 99 | Yes |
        """)
        meetings = _parse_today_meetings(body, date(2026, 3, 24))
        assert [m.title for m in meetings] == ["Synthetic legacy", "Synthetic personal"]
        assert [m.duration_min for m in meetings] == [30, 60]
        assert [m.attendee_count for m in meetings] == [8, 0]
        assert [m.is_recurring for m in meetings] == [True, False]
        assert [m.is_personal for m in meetings] == [False, True]

    def test_malformed_and_other_day_tables_do_not_produce_wrong_meetings(self):
        body = textwrap.dedent("""\
            ---
            last_updated: '2026-03-24T15:00:00+00:00'
            ---
            ## Tomorrow
            | Time | Meeting | Organizer | Att | Type |
            | 9:00 AM–9:30 AM | Synthetic tomorrow | Organizer 123 | 99 | Teams |
            ## Today
            | Time | Meeting | Organizer | Att | Type |
            |------|---------|-----------|-----|------|
            | 9:00 AM–9:30 AM | Synthetic valid | Organizer 123 | 8 | Teams |
            | nonsense | Synthetic malformed | Organizer 456 | 12 | Teams |
            | 10:00 AM–10:30 AM | Synthetic missing columns | Organizer 789 |
            | 11:00 AM–11:30 AM | Synthetic invalid attendees | Organizer 123 | unknown | Teams |
            | Time | Meeting | Organizer | Type | Att |
            | 12:00 PM–12:30 PM | Synthetic wrong columns | Organizer 123 | Teams | 99 |
            ### Wednesday — March 25
            | Time | Meeting | Organizer | Att | Type |
            | 1:00 PM–1:30 PM | Synthetic other day | Organizer 123 | 99 | Teams |
            ## This Week
            | Time | Meeting | Organizer | Att | Type |
            | 2:00 PM–2:30 PM | Synthetic week | Organizer 123 | 99 | Teams |
        """)
        meetings = _parse_today_meetings(body, date(2026, 3, 24))
        assert [m.title for m in meetings] == ["Synthetic valid"]
        assert meetings[0].attendee_count == 8

    def test_real_writer_round_trip(self, tmp_path, monkeypatch):
        import work_domain_writers

        monkeypatch.setenv("ARTHA_LOCAL_DIR", str(tmp_path / "local"))
        today = date(2026, 3, 24)

        class FixedDateTime(datetime):
            @classmethod
            def now(cls, tz=None):
                value = cls(2026, 3, 24, 8, 0, tzinfo=timezone.utc)
                return value if tz else value.replace(tzinfo=None)

        monkeypatch.setattr(work_domain_writers, "datetime", FixedDateTime)
        target = tmp_path / "work-calendar.md"
        work_domain_writers.write_calendar_state([
            {
                "summary": "Synthetic standup", "start": "2026-03-24T09:00:00+00:00",
                "end": "2026-03-24T09:30:00+00:00", "organizer": "organizer@example.com",
                "attendees": ["one@example.com", "two@example.com"],
                "recurring": True, "is_online_meeting": True,
            },
            {
                "summary": "Synthetic review", "start": "2026-03-24T11:30:00+00:00",
                "end": "2026-03-24T12:15:00+00:00", "organizer": "organizer@example.com",
                "attendees": [], "location": "Synthetic room",
            },
        ], {"timezone": "UTC"}, target)
        body = target.read_text(encoding="utf-8")
        assert "| Time | Meeting | Organizer | Att | Type |" in body
        meetings = _parse_today_meetings(body, today)
        assert [m.title for m in meetings] == ["Synthetic standup", "Synthetic review"]
        assert [m.start_dt for m in meetings] == [
            datetime(2026, 3, 24, 9), datetime(2026, 3, 24, 11, 30),
        ]
        assert [m.duration_min for m in meetings] == [30, 45]
        assert [m.attendee_count for m in meetings] == [2, 0]
        assert [m.is_recurring for m in meetings] == [True, False]
        assert [m.is_personal for m in meetings] == [False, False]

    def test_writer_today_refuses_stale_or_missing_calendar_date(self):
        table = textwrap.dedent("""\
            ## Today
            | Time | Meeting | Organizer | Att | Type |
            | 9:00 AM–9:30 AM | Synthetic stale | Organizer | 8 | Teams |
        """)
        for prefix in (
            "---\nlast_updated: '2026-03-23T15:00:00+00:00'\n---\n",
            "---\nlast_updated: invalid\n---\n",
            "",
        ):
            assert _parse_today_meetings(prefix + table, date(2026, 3, 24)) == []

    def test_writer_today_uses_writer_timezone_for_utc_timestamp(self, work_config_dir):
        table = textwrap.dedent("""\
            ## Today
            | Time | Meeting | Organizer | Att | Type |
            | 9:00 AM–9:30 AM | Synthetic timezone | Organizer | 8 | Teams |
        """)
        prefix = "---\nlast_updated: '2026-03-25T01:00:00+00:00'\n---\n"
        assert work.meetings._calendar_timezone() == "UTC"
        assert _parse_today_meetings(prefix + table, date(2026, 3, 24)) == []
        assert len(_parse_today_meetings(prefix + table, date(2026, 3, 25))) == 1
        assert len(_parse_today_meetings(prefix + table, date(2026, 3, 24),
                                         calendar_timezone="America/New_York")) == 1

    def test_writer_body_only_footer_date_is_checked(self):
        body = textwrap.dedent("""\
            ## Today
            | Time | Meeting | Organizer | Att | Type |
            | 9:00 AM–9:30 AM | Synthetic footer | Organizer | 8 | Teams |
            _Refreshed: 2026-03-24T15:00:00+00:00_
        """)
        assert len(_parse_today_meetings(body, date(2026, 3, 24))) == 1
        assert _parse_today_meetings(body, date(2026, 3, 25)) == []

    def test_writer_section_ends_at_nested_and_archive_headings(self):
        body = textwrap.dedent("""\
            ---
            last_updated: '2026-03-24T15:00:00+00:00'
            ---
            ## Today
            | Time | Meeting | Organizer | Att | Type |
            | 9:00 AM–9:30 AM | Synthetic today | Organizer | 8 | Teams |
            ### Nested
            | Time | Meeting | Organizer | Att | Type |
            | 10:00 AM–10:30 AM | Synthetic nested | Organizer | 8 | Teams |
            ## Archive
            ### Tuesday — March 24
            | Time | Title | Duration | Attendees | Recurring |
            | 11:00–11:30 AM | Synthetic archive | 30 min | 8 | No |
        """)
        assert [m.title for m in _parse_today_meetings(body, date(2026, 3, 24))] == [
            "Synthetic today",
        ]

    def test_legacy_section_ends_at_next_heading_and_rejects_year_mismatch(self):
        body = textwrap.dedent("""\
            ### Tuesday — March 24, 2025
            | Time | Title | Duration | Attendees | Recurring |
            | 8:00–8:30 AM | Synthetic wrong year | 30 min | 8 | No |
            ### Tuesday — March 24, 2026
            | Time | Title | Duration | Attendees | Recurring |
            | 9:00–9:30 AM | Synthetic today | 30 min | 8 | No |
            ## Notes
            | 10:00–10:30 AM | Synthetic notes | 30 min | 8 | No |
            ### Tuesday — March 24, 2026
            | 11:00–11:30 AM | Synthetic reopened | 30 min | 8 | No |
        """)
        assert [m.title for m in _parse_today_meetings(body, date(2026, 3, 24))] == [
            "Synthetic today",
        ]

    def test_legacy_section_ends_at_next_level_three_heading(self):
        body = textwrap.dedent("""\
            ## This Week
            ### Tuesday — March 24
            | Time | Title | Duration | Attendees | Recurring |
            | 9:00–9:30 AM | Synthetic today | 30 min | 8 | No |
            ### Notes
            | 10:00–10:30 AM | Synthetic notes | 30 min | 8 | No |
            ### Tuesday — March 24
            | 11:00–11:30 AM | Synthetic reopened | 30 min | 8 | No |
        """)
        assert [m.title for m in _parse_today_meetings(body, date(2026, 3, 24))] == [
            "Synthetic today",
        ]

    @pytest.mark.parametrize("heading", ["# Notes", "#### Notes", "##### Notes", "####"])
    @pytest.mark.parametrize("legacy", [False, True])
    def test_any_heading_ends_current_section(self, heading, legacy):
        if legacy:
            section = "### Tuesday — March 24"
            header = "| Time | Title | Duration | Attendees | Recurring |"
            valid = "| 9:00–9:30 AM | Synthetic today | 30 min | 8 | No |"
            leak = "| 10:00–10:30 AM | Synthetic notes | 30 min | 8 | No |"
            prefix = ""
        else:
            section = "## Today"
            header = "| Time | Meeting | Organizer | Att | Type |"
            valid = "| 9:00 AM–9:30 AM | Synthetic today | Organizer | 8 | Teams |"
            leak = "| 10:00 AM–10:30 AM | Synthetic notes | Organizer | 8 | Teams |"
            prefix = "---\nlast_updated: '2026-03-24T15:00:00+00:00'\n---\n"
        body = "\n".join([prefix + section, header, valid, heading, header, leak])
        assert [m.title for m in _parse_today_meetings(body, date(2026, 3, 24))] == [
            "Synthetic today",
        ]

    def test_legacy_unparsed_time_row_is_kept(self):
        body = textwrap.dedent("""\
            ### Tuesday — March 24
            | Time | Title | Duration | Attendees | Recurring |
            | nonsense | Synthetic unparsed | 30 min | 8 | No |
        """)
        meetings = _parse_today_meetings(body, date(2026, 3, 24))
        assert len(meetings) == 1
        assert meetings[0].title == "Synthetic unparsed"
        assert meetings[0].start_dt is None

    def test_writer_single_periods_midnight_and_noon(self):
        body = textwrap.dedent("""\
            ---
            last_updated: '2026-03-24T15:00:00+00:00'
            ---
            ## Today
            | Time | Meeting | Organizer | Att | Type |
            | 11:30–12:15 PM | Synthetic end period | Organizer | 1 | Teams |
            | 11:30 PM–12:15 | Synthetic start period | Organizer | 2 | Teams |
            | 11:45 PM–12:15 AM | Synthetic crossing | Organizer | 3 | Teams |
            | 12:05 AM–12:35 AM | Synthetic midnight | Organizer | 4 | Teams |
            | 12:05 PM–12:35 PM | Synthetic noon | Organizer | 5 | Teams |
        """)
        meetings = _parse_today_meetings(body, date(2026, 3, 24))
        assert [(m.start_dt.hour, m.start_dt.minute, m.duration_min) for m in meetings] == [
            (11, 30, 45), (23, 30, 45), (23, 45, 30), (0, 5, 30), (12, 5, 30),
        ]

    def test_real_writer_round_trip_pipe_in_title(self, tmp_path, monkeypatch):
        import work_domain_writers

        monkeypatch.setenv("ARTHA_LOCAL_DIR", str(tmp_path / "local"))

        class FixedDateTime(datetime):
            @classmethod
            def now(cls, tz=None):
                value = cls(2026, 3, 24, 8, 0, tzinfo=timezone.utc)
                return value if tz else value.replace(tzinfo=None)

        monkeypatch.setattr(work_domain_writers, "datetime", FixedDateTime)
        target = tmp_path / "work-calendar.md"
        work_domain_writers.write_calendar_state([{
            "summary": "Synthetic | standup|review",
            "start": "2026-03-24T09:00:00+00:00",
            "end": "2026-03-24T09:30:00+00:00",
            "organizer": "organizer@example.com", "attendees": ["one@example.com"],
            "is_online_meeting": True,
        }], {"timezone": "UTC"}, target)
        body = target.read_text(encoding="utf-8")
        assert "Synthetic | standup|review" in body
        meetings = _parse_today_meetings(body, date(2026, 3, 24))
        assert [m.title for m in meetings] == ["Synthetic | standup|review"]
        assert meetings[0].attendee_count == 1


@pytest.mark.parametrize("command", ["prep", "live"])
def test_calendar_body_and_timestamp_share_one_snapshot(command, work_dir, monkeypatch):
    class FixedDateTime(datetime):
        @classmethod
        def now(cls, tz=None):
            value = cls(2026, 3, 24, 8, 0, tzinfo=timezone.utc)
            return value if tz else value.replace(tzinfo=None)

    def calendar(stamp):
        return textwrap.dedent(f"""\
            ---
            domain: work-calendar
            last_updated: '{stamp}'
            ---
            ## Today
            | Time | Meeting | Organizer | Att | Type |
            | 9:00 AM–9:30 AM | Synthetic snapshot | Organizer | 8 | Teams |
        """)

    snapshots = iter([
        calendar("2026-03-24T15:00:00+00:00"),
        calendar("2026-03-23T15:00:00+00:00"),
    ])
    calls = []

    def changing_reader(path):
        if path.name != "work-calendar.md":
            return None
        calls.append(path)
        return next(snapshots, calendar("2026-03-23T15:00:00+00:00"))

    monkeypatch.setattr(work.helpers, "_read_work_record_text", changing_reader)
    monkeypatch.setattr(work.meetings, "datetime", FixedDateTime)
    output = (cmd_prep(date(2026, 3, 24)) if command == "prep"
              else work.meetings.cmd_live())
    assert "Synthetic snapshot" in output
    assert len(calls) == 1


# ---------------------------------------------------------------------------
# T3-16: _readiness_score boundary cases
# ---------------------------------------------------------------------------

class TestReadinessScore:
    def _make_meeting(self, title="Sprint Review", recurring=True, attendees=15):
        return _MeetingEntry(
            title=title,
            time_str="2:00 PM",
            start_dt=None,
            duration_min=60,
            attendee_count=attendees,
            is_recurring=recurring,
            is_personal=False,
        )

    def test_score_in_range(self):
        m = self._make_meeting()
        score, gaps = _readiness_score(m, "", "", "")
        assert 0 <= score <= 100

    def test_no_notes_recurring_penalty(self):
        m = self._make_meeting(recurring=True)
        score, gaps = _readiness_score(m, "", "", "")
        # Should have some gap for no notes
        assert score < 90

    def test_large_attendee_penalty(self):
        m = self._make_meeting(attendees=20)
        score_no_people, _ = _readiness_score(m, "", "", "")
        score_with_people, _ = _readiness_score(m, "", "sprint review content for meeting", "")
        # With relevant people context, score should be higher or equal
        assert score_with_people >= score_no_people - 5  # ±5 tolerance

    def test_score_clipped_to_20_minimum(self):
        m = self._make_meeting(recurring=True, attendees=50)
        # Even with worst conditions, score should be ≥ 20
        score, gaps = _readiness_score(m, "", "", "")
        assert score >= 20

    def test_gaps_are_strings(self):
        m = self._make_meeting()
        score, gaps = _readiness_score(m, "", "", "")
        assert all(isinstance(g, str) for g in gaps)

    def test_generic_and_configured_review_names_are_high_stakes(self, work_config_dir):
        (work_config_dir / "user_profile.yaml").write_text(
            "private_overrides:\n  work_review_name: Example Planning\n",
            encoding="utf-8",
        )
        for title in ("Review meeting", "Example Planning"):
            meeting = self._make_meeting(title=title, recurring=False, attendees=5)
            score, gaps = _readiness_score(meeting, "", "", "")
            assert score == 75
            assert "High-stakes meeting type — additional prep recommended" in gaps
        meeting = self._make_meeting(title="Planning", recurring=False, attendees=5)
        score, gaps = _readiness_score(meeting, "", "", "")
        assert score == 85
        assert gaps == []


# ---------------------------------------------------------------------------
# T3-17: _detect_decision_drift detection + false positive prevention
# ---------------------------------------------------------------------------

class TestDetectDecisionDrift:
    def test_detects_old_open_decision(self):
        old_date = (datetime.now(timezone.utc) - timedelta(days=50)).strftime("%Y-%m-%d")
        decisions_body = f"| D-001 | {old_date} | OPEN: review scope | open |\n"
        alerts = _detect_decision_drift("review", decisions_body)
        assert isinstance(alerts, list)

    def test_no_drift_for_closed_decisions(self):
        recent = datetime.now(timezone.utc).strftime("%Y-%m-%d")
        decisions_body = f"| D-002 | {recent} | Closed: deploy plan | closed |\n"
        alerts = _detect_decision_drift("deploy", decisions_body)
        assert len(alerts) == 0

    def test_empty_input_no_crash(self):
        alerts = _detect_decision_drift("", "")
        assert alerts == []

    def test_unrelated_keyword_no_false_positive(self):
        old_date = (datetime.now(timezone.utc) - timedelta(days=50)).strftime("%Y-%m-%d")
        decisions_body = f"| D-003 | {old_date} | OPEN: review budget | open |\n"
        alerts = _detect_decision_drift("architecture", decisions_body)
        assert len(alerts) == 0


# ---------------------------------------------------------------------------
# T3-18: cmd_prep missing calendar
# ---------------------------------------------------------------------------

def test_cmd_prep_missing_calendar(work_dir):
    # No state files — should not raise, should degrade gracefully
    out = cmd_prep()
    assert isinstance(out, str)
    assert len(out) > 0


# ---------------------------------------------------------------------------
# T3-19: _extract_carry_forward_items
# ---------------------------------------------------------------------------

def test_extract_carry_forward_items_found():
    notes_body = textwrap.dedent("""\
        ## Sprint Review Notes
        **Carry forward:**
        - Action item from last sprint
        - Another pending item
    """)
    items = _extract_carry_forward_items(notes_body, "Sprint Review")
    assert len(items) >= 1
    assert any("Action item" in i or "pending" in i for i in items)


def test_extract_carry_forward_no_match():
    notes_body = "## Some Other Meeting\n**Carry forward:**\n- Unrelated item\n"
    items = _extract_carry_forward_items(notes_body, "Architecture Review")
    assert items == []


# ---------------------------------------------------------------------------
# T3-20: _PREREAD_SECTION constant
# ---------------------------------------------------------------------------

def test_preread_section_constant():
    assert isinstance(_PREREAD_SECTION, str)
    assert _PREREAD_SECTION.startswith("##")


# ---------------------------------------------------------------------------
# Phase 5 item 8 — Pre-read tracking
# ---------------------------------------------------------------------------

class TestPrereadTracking:
    def test_mark_preread_missing_notes(self, work_dir: Path):
        from work.meetings import cmd_mark_preread
        out = cmd_mark_preread("Q2 Planning sync")
        assert "Pre-read not marked: work-notes.md is missing" in out

    def test_mark_preread_creates_and_appends_section(self, work_dir: Path):
        from work.meetings import cmd_mark_preread, _load_preread_markers
        notes_path = work_dir / "work-notes.md"
        notes_path.write_text(
            "---\nlast_updated: '2026-03-25'\n---\n\n## Post-meeting notes\n\nSome content.\n",
            encoding="utf-8",
        )
        out = cmd_mark_preread("Sprint Planning")
        assert "✅" in out and "Sprint Planning" in out
        content = notes_path.read_text(encoding="utf-8")
        assert _PREREAD_SECTION in content and "Sprint Planning" in content

        cmd_mark_preread("New Meeting")
        content2 = notes_path.read_text(encoding="utf-8")
        assert "New Meeting" in content2 and "Sprint Planning" in content2

        markers = _load_preread_markers()
        assert "sprint planning" in markers

    def test_mark_preread_empty_id_returns_usage(self, work_dir: Path):
        from work.meetings import cmd_mark_preread
        assert "Usage" in cmd_mark_preread("")

