"""Synthetic Work calendar and briefing UAT regressions."""

import json
import re
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "scripts"))

import work_domain_writers as writers
from connectors import outlookctl_bridge
from work import briefing, helpers, meetings


EASTERN = ZoneInfo("America/New_York")


def event(start, end, **extra):
    return {"summary": "Synthetic review", "start": start, "end": end,
            "source": "outlookctl", **extra}


def reader_paths(monkeypatch, state):
    for module in (briefing, helpers, meetings):
        monkeypatch.setattr(module, "_WORK_STATE_DIR", state)


def test_outlook_naive_local_is_aware_and_renders_nine_am(tmp_path, monkeypatch):
    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return datetime(2026, 12, 17, 19, tzinfo=timezone.utc)

    monkeypatch.setattr(writers, "datetime", Clock)
    monkeypatch.setattr(outlookctl_bridge, "_local_zone", lambda: EASTERN)
    raw = event("2026-12-17T09:00:00", "2026-12-17T10:00:00")
    normalized = outlookctl_bridge._parse_event(raw)
    assert normalized["start"] == "2026-12-17T09:00:00-05:00"
    target = tmp_path / "work-calendar.md"
    writers.write_calendar_state([normalized], {"timezone": "America/New_York"}, target)
    assert "9:00 AM–10:00 AM" in target.read_text(encoding="utf-8")
    reader_paths(monkeypatch, tmp_path)
    assert meetings._parse_today_meetings(target.read_text(encoding="utf-8"),
                                          datetime(2026, 12, 17).date(),
                                          calendar_date="2026-12-17T19:00:00Z",
                                          calendar_timezone="America/New_York")[0].start_dt.hour == 9


def test_naive_writer_input_uses_system_zone_for_boundary_and_after_hours(tmp_path, monkeypatch):
    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return datetime(2026, 12, 17, 19, tzinfo=timezone.utc)

    monkeypatch.setattr(writers, "datetime", Clock)
    monkeypatch.setattr(writers, "_system_calendar_zone", lambda: EASTERN)
    events = [
        event("2026-12-17T09:00:00", "2026-12-17T10:00:00"),
        event("2026-12-17T17:05:00", "2026-12-17T18:00:00", summary="Late"),
    ]
    target = tmp_path / "work-calendar.md"
    boundary = tmp_path / "work-boundary.md"
    cfg = {"timezone": "America/New_York", "work_start_time": "08:30", "work_end_time": "17:00"}
    writers.write_calendar_state(events, cfg, target)
    writers.write_boundary_state(events, cfg, boundary)
    assert "after_hours_events: 1" in target.read_text(encoding="utf-8")
    assert "after_hours_count: 1" in boundary.read_text(encoding="utf-8")
    assert "boundary_score: 90" in boundary.read_text(encoding="utf-8")


@pytest.mark.parametrize("raw,expected", [
    ("2026-03-07T09:00:00", "2026-03-07T09:00:00-05:00"),
    ("2026-03-08T09:00:00", "2026-03-08T09:00:00-04:00"),
    ("2026-10-31T09:00:00", "2026-10-31T09:00:00-04:00"),
    ("2026-11-01T09:00:00", "2026-11-01T09:00:00-05:00"),
    ("2026-03-08T17:00:00Z", "2026-03-08T17:00:00-04:00"),
])
def test_outlook_dst_and_bogus_utc_wall_time(raw, expected, monkeypatch):
    monkeypatch.setattr(outlookctl_bridge, "_local_zone", lambda: EASTERN)
    assert outlookctl_bridge._parse_event(event(raw, raw))["start"] == expected


def test_outlookctl_bogus_utc_nine_to_five_is_in_hours(tmp_path, monkeypatch):
    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return datetime(2026, 12, 17, 19, tzinfo=timezone.utc)

    monkeypatch.setattr(writers, "datetime", Clock)
    monkeypatch.setattr(outlookctl_bridge, "_local_zone", lambda: EASTERN)
    normalized = outlookctl_bridge._parse_event(event(
        "2026-12-17T09:00:00+00:00", "2026-12-17T17:00:00+00:00"))
    cfg = {"timezone": "America/New_York", "work_start_time": "08:30", "work_end_time": "17:00"}
    calendar = tmp_path / "work-calendar.md"
    boundary = tmp_path / "work-boundary.md"
    writers.write_calendar_state([normalized], cfg, calendar)
    writers.write_boundary_state([normalized], cfg, boundary)
    assert "9:00 AM–5:00 PM" in calendar.read_text(encoding="utf-8")
    assert "after_hours_events: 0" in calendar.read_text(encoding="utf-8")
    assert "after_hours_count: 0" in boundary.read_text(encoding="utf-8")
    assert "boundary_score: 100" in boundary.read_text(encoding="utf-8")


def test_graph_named_zone_and_workiq_local_date_time(monkeypatch):
    from connectors import msgraph_calendar, workiq_bridge
    monkeypatch.setattr(workiq_bridge, "_local_zone", lambda: EASTERN)
    graph = msgraph_calendar._parse_event({
        "start": {"dateTime": "2026-03-08T09:00:00", "timeZone": "Eastern Standard Time"},
        "end": {"dateTime": "2026-03-08T10:00:00", "timeZone": "Eastern Standard Time"},
    })
    assert graph["start"] == "2026-03-08T09:00:00-04:00"
    workiq = workiq_bridge._parse_calendar(
        "2026-03-08 | 9:00 AM | 10:00 AM | Synthetic | Organizer | Teams | yes", [])
    assert workiq[0]["start"] == "2026-03-08T09:00:00-04:00"


def test_direct_fallback_publishes_calendar_and_summary_to_reader(tmp_path, monkeypatch):
    import work_loop
    state = tmp_path / "work"
    state.mkdir()
    reader_paths(monkeypatch, state)
    for attr, value in {
        "_WORK_STATE_DIR": state, "_SUMMARY_FILE": state / "work-summary.md",
        "_AUDIT_FILE": state / "work-audit.md", "_METRICS_FILE": state / "eval" / "work-metrics.json",
        "_BRIDGE_DIR": tmp_path / "bridge",
    }.items():
        monkeypatch.setattr(work_loop, attr, value)
    monkeypatch.setattr(work_loop.platform, "system", lambda: "Windows")
    monkeypatch.setattr(work_loop.WorkLoop, "_check_background_agent_available", lambda _: (False, ""))
    monkeypatch.setattr(work_loop.WorkLoop, "_check_outlook_available", lambda _: True)
    monkeypatch.setattr(work_loop.WorkLoop, "_check_ado_available", lambda _: True)
    monkeypatch.setattr(work_loop.WorkLoop, "_check_graph_available", lambda _: False)
    monkeypatch.setattr(work_loop.WorkLoop, "_check_workiq_available", lambda _: False)
    monkeypatch.setattr(work_loop.WorkLoop, "_fire_knowledge_hub_async", lambda _: None)
    monkeypatch.setattr(work_loop.WorkLoop, "_stage_learn_async", lambda _: None)
    monkeypatch.setattr(work_loop.WorkLoop, "_load_schedule_config", lambda _: {
        "timezone": "UTC", "work_start_time": "08:30", "work_end_time": "17:00"})
    old = (datetime.now(timezone.utc) - timedelta(minutes=41)).isoformat()
    for name in ("work-calendar", "work-summary"):
        (state / f"{name}.md").write_text(f"---\ndomain: {name}\nlast_updated: {old}\n---\nold\n")

    def calendar(loop):
        now = datetime.now(timezone.utc)
        loop._connector_data["calendar"] = [event(now.isoformat(), (now + timedelta(hours=1)).isoformat(),
                                                   summary="New synthetic meeting")]
        loop._connector_data["email"] = []

    monkeypatch.setattr(work_loop.WorkLoop, "_run_outlookctl", calendar)
    monkeypatch.setattr(work_loop.WorkLoop, "_run_ado", lambda loop: loop._connector_data.update({"ado": []}))
    result = work_loop.WorkLoop(work_loop.LoopMode.REFRESH).run()
    assert not work_loop._refresh_failed(result)
    assert result.domain_freshness["calendar"] == 0
    assert "New synthetic meeting" in (state / "work-calendar.md").read_text(encoding="utf-8")
    assert helpers._read_frontmatter(state / "work-calendar.md")["last_updated"] != old
    assert helpers._read_frontmatter(state / "work-summary.md")["last_updated"] != old
    assert "calendar: 0m ago" in meetings._meeting_freshness_footer(["work-calendar"],
        helpers._read_frontmatter(state / "work-calendar.md"))


def test_direct_cli_state_override_publishes_summary_to_same_reader_root(tmp_path, monkeypatch):
    import work_loop
    from work import helpers
    state = tmp_path / "work"
    state.mkdir()
    reader_paths(monkeypatch, state)
    monkeypatch.setattr(work_loop, "_WORK_STATE_DIR", tmp_path / "default")
    monkeypatch.setattr(work_loop, "_SUMMARY_FILE", tmp_path / "default" / "work-summary.md")
    monkeypatch.setattr(work_loop, "_AUDIT_FILE", tmp_path / "default" / "work-audit.md")
    monkeypatch.setattr(work_loop, "_METRICS_FILE", tmp_path / "default" / "work-metrics.json")
    monkeypatch.setattr(work_loop, "_BACKGROUND_AGENT_TRACKER_FILE", tmp_path / "default" / ".background_agent_tracker.json")
    monkeypatch.setattr(work_loop.WorkLoop, "_stage_preflight", lambda self: None)
    monkeypatch.setattr(work_loop.WorkLoop, "_stage_fetch", lambda self: None)
    monkeypatch.setattr(work_loop.WorkLoop, "_stage_process", lambda self: None)
    monkeypatch.setattr(work_loop.WorkLoop, "_stage_reason", lambda self: None)
    monkeypatch.setattr(work_loop.WorkLoop, "_stage_audit", lambda *args, **kwargs: None)
    monkeypatch.setattr(work_loop.WorkLoop, "_stage_learn_async", lambda self: None)
    monkeypatch.setattr(work_loop.WorkLoop, "_compute_domain_freshness", lambda self: None)
    monkeypatch.setattr(work_loop.WorkLoop, "_write_bridge_pulse", lambda self: None)
    monkeypatch.setattr(work_loop.WorkLoop, "_background_agent_poison_reason", lambda self: "")
    monkeypatch.setattr(work_loop, "_refresh_failed", lambda result: False)
    original = work_loop.WorkLoop._stage_finalize
    def finalize(loop):
        loop._connector_data["calendar"] = []
        original(loop)
    monkeypatch.setattr(work_loop.WorkLoop, "_stage_finalize", finalize)
    assert work_loop.main(["--mode", "refresh", "--state-dir", str(state), "--quiet"]) == 0
    assert (state / "work-summary.md").exists()
    assert helpers._read_frontmatter(state / "work-summary.md")["last_updated"]


def test_work_menu_equals_documented_commands_without_state(tmp_path, monkeypatch):
    import work_reader
    monkeypatch.setattr(work_reader, "_WORK_STATE_DIR", tmp_path / "missing")
    text = (work_reader._CONFIG_DIR / "commands.md").read_text(encoding="utf-8")
    documented = set(re.findall(r"^## `/work(?: ([^`]+))?` — ", text, re.M))
    menu = work_reader.cmd_menu()
    shown = set(re.findall(r"^work(?: (.+?))? - ", menu, re.M))
    assert shown == documented
    assert "work refresh - Live Connector Refresh" in menu
    assert "work reflect - Reflection Loop" in menu
    assert "work prep - Meeting Preparation\n" in menu
    assert "work bootstrap - Guided Setup\n" in menu
    assert "work remember <text> - Instant Micro-Capture" in menu.splitlines()
    assert "not available" not in menu


def test_people_names_unavailable_provider_not_ado(tmp_path, monkeypatch):
    from work import discovery
    monkeypatch.setattr(discovery, "_WORK_STATE_DIR", tmp_path)
    monkeypatch.setattr(helpers, "_WORK_STATE_DIR", tmp_path)
    (tmp_path / "work-summary.md").write_text(
        "---\nproviders_used: [outlook, ado]\ndegraded_providers: [workiq_bridge]\n---\nsummary\n")
    (tmp_path / "work-people.md").write_text("---\ndomain: work-people\n---\nOther entry\n")
    text = discovery.cmd_people("Synthetic Person")
    assert "WorkIQ provider unavailable" in text
    assert "does not build people from Outlook or ADO" in text
    assert "Run /work refresh" not in text


def test_footer_excludes_older_derived_summary_when_required_domains_fresh(tmp_path, monkeypatch):
    reader_paths(monkeypatch, tmp_path)
    fresh = datetime.now(timezone.utc).isoformat()
    old = (datetime.now(timezone.utc) - timedelta(minutes=40)).isoformat()
    for name, stamp in (("work-summary", old), ("work-calendar", fresh),
                        ("work-comms", fresh), ("work-projects", fresh)):
        (tmp_path / f"{name}.md").write_text(
            f"---\ndomain: {name}\nlast_updated: {stamp}\n---\nsynthetic\n")
    footer = helpers._freshness_footer(["work-summary", "work-calendar", "work-comms", "work-projects"])
    assert "40m ago" not in footer
    assert "calendar: 0m ago" in footer


def test_journaled_fallback_publishes_reader_members(tmp_path, monkeypatch):
    import work_loop
    from test_work_publication_producers import _work_fixture
    fixture = _work_fixture(tmp_path, monkeypatch, enrolled=True)
    work = next(fixture)
    try:
        state = work["state"]
        reader_paths(monkeypatch, state)
        monkeypatch.setattr(work_loop, "_WORK_STATE_DIR", state)
        monkeypatch.setattr(work_loop, "_SUMMARY_FILE", state / "work-summary.md")
        monkeypatch.setattr(work_loop, "_BRIDGE_DIR", tmp_path / "bridge")
        monkeypatch.setattr(writers, "require_active_installation", lambda _: None)
        loop = work_loop.WorkLoop(work_loop.LoopMode.REFRESH)
        loop._connector_data = {"calendar": [], "email": [], "ado": []}
        loop._result.providers.outlook = True
        loop._result.providers.ado = True
        with work_loop.work_publication.session():
            loop._write_domain_files_from_connector_data()
            loop._compute_domain_freshness()
            loop._write_summary_atomic()
        assert "work-calendar.md" in (state / "work-calendar.md").name
        assert helpers._read_frontmatter(state / "work-calendar.md")["last_updated"]
        assert helpers._read_frontmatter(state / "work-summary.md")["last_updated"]
    finally:
        next(fixture, None)


@pytest.mark.parametrize("providers,degraded,expected", [
    (["outlook", "ado"], ["background_agent"], "Background agent provider unavailable"),
    (["outlook", "ado"], ["workiq_bridge"], "WorkIQ provider unavailable"),
    (["outlook", "ado"], ["background_agent", "workiq_bridge"], "Background agent/WorkIQ provider unavailable"),
    (["outlook", "ado", "workiq"], [], "run work refresh"),
    (["outlook", "ado", "background_agent(artha-work-enterprise)"], [], "run work refresh"),
])
def test_open_actions_names_optional_provider_only_when_unavailable(tmp_path, monkeypatch, providers, degraded, expected):
    reader_paths(monkeypatch, tmp_path)
    monkeypatch.setattr(briefing, "_load_profile", lambda: {})
    (tmp_path / "work-summary.md").write_text(
        "---\nlast_updated: " + datetime.now(timezone.utc).isoformat() +
        "\nproviders_used: " + json.dumps(providers) +
        "\ndegraded_providers: " + json.dumps(degraded) + "\n---\nsummary\n")
    result = briefing.cmd_work()
    assert "My Open Actions" in result
    assert expected in result
    assert "The transcript-derived list is missing; run work refresh to update it." not in result
    assert "Data freshness:" in result
