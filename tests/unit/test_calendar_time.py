"""Public calendar time normalization; no private Work modules are required."""

import sys
from datetime import datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "scripts"))

from lib import calendar_time
from lib.calendar_time import aware_calendar_time, workiq_calendar_time


def test_naive_calendar_value_uses_injected_zone():
    zone = ZoneInfo("Australia/Sydney")
    assert aware_calendar_time("2026-12-17T09:00:00", zone) == "2026-12-17T09:00:00+11:00"


def test_aware_calendar_value_is_unchanged():
    zone = ZoneInfo("Australia/Sydney")
    assert aware_calendar_time("2026-12-17T17:00:00Z", zone) == "2026-12-17T17:00:00+00:00"


def test_dst_changes_with_event_date():
    zone = ZoneInfo("Australia/Sydney")
    assert aware_calendar_time("2026-04-04T09:00:00", zone) == "2026-04-04T09:00:00+11:00"
    assert aware_calendar_time("2026-04-05T09:00:00", zone) == "2026-04-05T09:00:00+10:00"
    assert aware_calendar_time("2026-10-03T09:00:00", zone) == "2026-10-03T09:00:00+10:00"
    assert aware_calendar_time("2026-10-04T09:00:00", zone) == "2026-10-04T09:00:00+11:00"


def test_non_datetime_values_pass_through():
    zone = ZoneInfo("Australia/Sydney")
    assert aware_calendar_time("not a date", zone) == "not a date"
    assert aware_calendar_time("", zone) == ""


def test_separate_date_and_wall_time_use_injected_zone():
    zone = ZoneInfo("Australia/Sydney")
    assert workiq_calendar_time("2026-04-05", "9:00 AM", zone) == "2026-04-05T09:00:00+10:00"


def _registry(monkeypatch, key, bias):
    class Handle:
        def __enter__(self):
            return self
        def __exit__(self, *_args):
            return None
    class Registry:
        HKEY_LOCAL_MACHINE = 1
        @staticmethod
        def OpenKey(*_args):
            return Handle()
        @staticmethod
        def QueryValueEx(_key, name):
            if name == "TimeZoneKeyName":
                return (key,)
            if name == "ActiveTimeBias":
                if bias is None:
                    raise FileNotFoundError(name)
                return (bias,)
            raise FileNotFoundError(name)
    monkeypatch.setitem(sys.modules, "winreg", Registry)
    monkeypatch.setattr(calendar_time.sys, "platform", "win32")
    monkeypatch.delenv("TZ", raising=False)


def test_unknown_windows_zone_uses_registry_offset_and_warns(monkeypatch, caplog):
    _registry(monkeypatch, "Unmapped Synthetic Zone", 330)
    assert calendar_time.system_zone().utcoffset(None) == timedelta(hours=-5, minutes=-30)
    assert "Unmapped Synthetic Zone" in caplog.text
    assert "offset" in caplog.text


def test_unknown_windows_zone_without_offset_uses_utc_and_warns(monkeypatch, caplog):
    _registry(monkeypatch, "Unmapped Synthetic Zone", None)
    assert calendar_time.system_zone() is ZoneInfo("UTC")
    assert "UTC" in caplog.text


def test_known_windows_zone_keeps_dst(monkeypatch):
    _registry(monkeypatch, "AUS Eastern Standard Time", -600)
    zone = calendar_time.system_zone()
    assert datetime(2026, 4, 4, tzinfo=zone).utcoffset() == timedelta(hours=11)
    assert datetime(2026, 4, 5, 12, tzinfo=zone).utcoffset() == timedelta(hours=10)
