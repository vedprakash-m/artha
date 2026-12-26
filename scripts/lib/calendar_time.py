"""Timezone handling for calendar wall-clock values."""

import logging
import os
import re
import sys
from datetime import datetime, timedelta, timezone, tzinfo
from pathlib import Path
from zoneinfo import ZoneInfo


log = logging.getLogger("artha.calendar_time")


def aware_source_date(value: object) -> datetime | None:
    """Parse a date as UTC midnight or an ISO timestamp with an explicit offset."""
    if not isinstance(value, str) or not value:
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    if re.fullmatch(r"\d{4}-\d{2}-\d{2}", value):
        return parsed.replace(tzinfo=timezone.utc)
    return parsed if parsed.tzinfo is not None and parsed.utcoffset() is not None else None

_WINDOWS_ZONES = {
    "UTC": "UTC", "GMT Standard Time": "Europe/London",
    "Pacific Standard Time": "America/Los_Angeles", "Mountain Standard Time": "America/Denver",
    "US Mountain Standard Time": "America/Phoenix", "Central Standard Time": "America/Chicago",
    "Eastern Standard Time": "America/New_York", "Alaskan Standard Time": "America/Anchorage",
    "Hawaiian Standard Time": "Pacific/Honolulu", "Atlantic Standard Time": "America/Halifax",
    "Newfoundland Standard Time": "America/St_Johns", "Canada Central Standard Time": "America/Regina",
    "Central Europe Standard Time": "Europe/Budapest", "W. Europe Standard Time": "Europe/Berlin",
    "Romance Standard Time": "Europe/Paris", "E. Europe Standard Time": "Europe/Bucharest",
    "India Standard Time": "Asia/Kolkata", "China Standard Time": "Asia/Shanghai",
    "Tokyo Standard Time": "Asia/Tokyo", "AUS Eastern Standard Time": "Australia/Sydney",
    "AUS Central Standard Time": "Australia/Adelaide", "W. Australia Standard Time": "Australia/Perth",
}


def source_zone(name: str) -> ZoneInfo:
    """Resolve an explicitly supplied IANA or Windows timezone."""
    return ZoneInfo(_WINDOWS_ZONES.get(name, name))


def system_zone() -> tzinfo:
    """Return the system's IANA zone, preserving DST for dates other than today."""
    key = os.environ.get("TZ")
    if key:
        key = key.removeprefix(":")
        if key.startswith("/"):
            with Path(key).open("rb") as stream:
                return ZoneInfo.from_file(stream)
        return ZoneInfo(key)
    if sys.platform == "win32":
        import winreg
        try:
            with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE,
                                r"SYSTEM\CurrentControlSet\Control\TimeZoneInformation") as reg:
                key = winreg.QueryValueEx(reg, "TimeZoneKeyName")[0]
                try:
                    return source_zone(key)
                except (KeyError, ValueError):
                    pass
                try:
                    bias = winreg.QueryValueEx(reg, "ActiveTimeBias")[0]
                    if isinstance(bias, int) and not isinstance(bias, bool):
                        zone = timezone(timedelta(minutes=-bias))
                        log.warning("Unmapped Windows timezone %r; using fixed offset %s", key, zone)
                        return zone
                except (OSError, ValueError, OverflowError):
                    pass
                log.warning("Unmapped Windows timezone %r; using UTC (offset unavailable)", key)
        except (OSError, ValueError):
            log.warning("Windows timezone unavailable; using UTC")
        return ZoneInfo("UTC")
    local = Path("/etc/localtime")
    if local.exists():
        with local.open("rb") as stream:
            return ZoneInfo.from_file(stream)
    return ZoneInfo("UTC")


def configured_owner_zone(value: str | None) -> tuple[tzinfo, str | None]:
    """Resolve the owner's configured zone without silently replacing a bad value."""
    if not isinstance(value, str) or not value:
        return timezone.utc, "timezone missing; using UTC"
    try:
        return ZoneInfo(value), None
    except (ValueError, KeyError):
        return timezone.utc, "timezone invalid; using UTC"


def owner_zone_name(config_dir: str | os.PathLike[str] | None = None) -> str:
    """``location.timezone`` from the profile: "UTC" when unset; an invalid value raises."""
    from lib.config_loader import load_config

    try:
        profile = load_config("user_profile", str(config_dir) if config_dir else None, strict=True)
    except FileNotFoundError:
        profile = {}
    except Exception as exc:
        raise ValueError("location.timezone is unreadable: user_profile.yaml is invalid") from exc
    location = profile.get("location")
    value = location.get("timezone") if isinstance(location, dict) else None
    if value is None or value == "":
        return "UTC"
    try:
        ZoneInfo(value)
    except (KeyError, ValueError, TypeError, OSError) as exc:
        raise ValueError(f"location.timezone is not a valid IANA zone: {value!r}") from exc
    return value


def owner_zone(config_dir: str | os.PathLike[str] | None = None) -> ZoneInfo:
    return ZoneInfo(owner_zone_name(config_dir))


def owner_date(now: datetime, value: str | None) -> tuple[str, str, str | None]:
    zone, warning = configured_owner_zone(value)
    local = now.astimezone(zone)
    return local.date().isoformat(), str(zone), warning


def aware_calendar_time(value: str, zone: tzinfo | None = None) -> str:
    """Attach the source's local zone only to naive wall time; preserve aware offsets."""
    if not value:
        return ""
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return value
    if parsed.tzinfo is not None:
        return parsed.isoformat()
    return parsed.replace(tzinfo=zone or system_zone()).isoformat()


def workiq_calendar_time(day: str, value: str, zone: tzinfo | None = None) -> str:
    """Combine a separate date and wall time; retain a complete aware timestamp."""
    if not value:
        return ""
    if "T" in value or len(value) >= 10 and value[4:5] == "-":
        return aware_calendar_time(value, zone)
    if not day:
        return value
    try:
        parsed = datetime.strptime(f"{day} {value}", "%Y-%m-%d %I:%M %p")
    except ValueError:
        try:
            parsed = datetime.strptime(f"{day} {value}", "%Y-%m-%d %H:%M")
        except ValueError:
            return value
    return parsed.replace(tzinfo=zone or system_zone()).isoformat()
