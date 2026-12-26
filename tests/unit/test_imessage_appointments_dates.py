"""iMessage appointment texts: relative dates anchor to the send date, and edited items are not duplicated.

These tests skip when the optional skill is not installed.
"""
from __future__ import annotations

from datetime import date, datetime, timezone
from zoneinfo import ZoneInfo

import pytest

ia = pytest.importorskip("skills.imessage_appointments")

TODAY = date(2026, 11, 18)
PHONE = "+15550100"          # fake number
OPEN_ITEMS = '---\ndomain: open_items\nschema_version: "1.0"\n---\n\n# Open Items\n\n## Active\n\n## Closed\n'


def _ts(dt: datetime) -> float:
    """Apple-epoch seconds, the format the skill's _ts_to_dt decodes."""
    return dt.timestamp() - ia._APPLE_EPOCH_OFFSET


def _skill(tmp_path, monkeypatch, *, zone_name="UTC", hour=12):
    import yaml

    config = tmp_path / "config"
    config.mkdir()
    (config / "user_profile.yaml").write_text(yaml.safe_dump({
        "location": {"timezone": zone_name},
        "private_overrides": {"imessage_appointment_providers": {PHONE: "Sample Clinic"}},
    }), encoding="utf-8")
    profile = yaml.safe_load((config / "user_profile.yaml").read_text(encoding="utf-8"))
    profile_timezone = ZoneInfo(profile["location"]["timezone"])

    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            now = datetime.combine(TODAY, datetime.min.time(), tzinfo=profile_timezone).replace(hour=hour)
            return now.astimezone(tz) if tz else now.replace(tzinfo=None)

    monkeypatch.setattr(ia, "datetime", Clock)
    (tmp_path / "state").mkdir()
    (tmp_path / "state" / "open_items.md").write_text(OPEN_ITEMS)
    return ia.IMessageAppointmentsSkill(artha_dir=str(tmp_path))


def _oi_text(tmp_path):
    return (tmp_path / "state" / "open_items.md").read_text()


def _row(body, sent_at):
    return {"phone": PHONE, "body": body, "sent": False, "ts": _ts(sent_at)}


def test_today_in_an_old_text_is_dated_to_the_send_day_and_is_skipped(tmp_path, monkeypatch):
    skill = _skill(tmp_path, monkeypatch)
    row = _row("Reminder: your appointment is today at 3:30 PM.", datetime(2026, 11, 15, 20, 0, tzinfo=timezone.utc))
    out = skill.parse([row])
    assert out["appointments_detected"] == 0 and out["ois_created"] == 0   # Nov 15 is three days past, not "today"


def test_today_in_a_fresh_text_is_today(tmp_path, monkeypatch):
    skill = _skill(tmp_path, monkeypatch)
    row = _row("Reminder: your appointment is today at 3:30 PM.", datetime(2026, 11, 18, 15, 0, tzinfo=timezone.utc))
    assert skill.parse([row])["ois_created"] == 1
    assert "deadline: 2026-11-18" in _oi_text(tmp_path)


def test_known_provider_numbers_resolve_to_names(tmp_path, monkeypatch):
    skill = _skill(tmp_path, monkeypatch)
    row = _row("Reminder: appointment on 2026-11-20 at 11:00 AM", datetime(2026, 11, 15, 20, 0, tzinfo=timezone.utc))
    assert skill.parse([row])["ois_created"] == 1
    assert "Sample Clinic appointment on 2026-11-20" in _oi_text(tmp_path)


def test_execute_reads_and_labels_open_appointments_in_configured_zone(tmp_path, monkeypatch):
    skill = _skill(tmp_path, monkeypatch, zone_name="Asia/Tokyo", hour=0)
    received = datetime.combine(TODAY, datetime.min.time(), tzinfo=ZoneInfo("Asia/Tokyo"))
    monkeypatch.setattr(skill, "pull", lambda: [_row("Reminder: appointment today at 11:00 AM", received)])

    result = skill.execute()

    assert result["status"] == "success"
    assert [item["deadline"] for item in result["data"]["open_appointments"]] == [TODAY.isoformat()]
    assert "TODAY" in result["summary"]


def test_an_item_with_an_edited_provider_is_not_duplicated():
    appt = {"provider": PHONE, "date": "2026-11-20", "time": "11:00"}
    oi = {"via": ia._VIA_TAG,
          "description": "Person - Sample Clinic appointment on 2026-11-20 at 11:00. Source: iMessage confirmation."}
    assert ia._oi_matches_appt(oi, appt) is True


def test_a_different_time_is_a_different_appointment():
    appt = {"provider": PHONE, "date": "2026-11-20", "time": "14:00"}
    oi = {"via": ia._VIA_TAG, "description": "Person - Sample Clinic appointment on 2026-11-20 at 11:00."}
    assert ia._oi_matches_appt(oi, appt) is False


def test_items_closed_by_hand_are_left_alone_and_not_listed_as_open(tmp_path, monkeypatch):
    skill = _skill(tmp_path, monkeypatch)
    block = ("- id: OI-001\n  date_added: 2026-11-01\n  source_domain: calendar\n"
             "  description: \"Old appointment on 2026-11-10.\"\n  deadline: 2026-11-10\n  priority: P1\n"
             f"  status: expired\n  via: {ia._VIA_TAG}\n  todo_id: \"\"\n  closed_date: 2026-11-18\n"
             "  closed_notes: \"closed by hand\"\n\n")
    p = tmp_path / "state" / "open_items.md"
    p.write_text(OPEN_ITEMS.replace("## Active\n", "## Active\n\n" + block))
    before = p.read_text()
    for _ in range(2):                                    # running twice must not change anything
        out = skill.parse([])
    assert p.read_text() == before
    assert out["ois_closed"] == 0 and out["open_appointments"] == []
