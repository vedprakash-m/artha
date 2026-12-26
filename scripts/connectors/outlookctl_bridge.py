"""
scripts/connectors/outlookctl_bridge.py — outlookctl COM bridge (fast calendar fallback).

Provides <5s calendar data for quick checks (e.g. /status) when WorkIQ
cache is stale. Calendar-only — email/Teams are handled exclusively by WorkIQ.

Platform: Windows only (requires Classic Outlook running, outlookctl 0.1.0+).
Auth:     none — uses Windows COM automation to the running Outlook instance.

Known outlookctl 0.1.0 quirks (handled defensively):
  - `is_teams` field always False → detect via location string pattern
  - `attendee` count always 0 → note "attendees unavailable" in output
  - `received` date field empty → omit date where missing
  - start/end carry local wall-clock time with a bogus +00:00 offset

Handler contract: implements fetch() and health_check() per connectors/base.py.

"""
from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
from datetime import date, datetime, timedelta
from typing import Any, Dict, Iterator

from lib.calendar_time import aware_calendar_time, system_zone as _local_zone

_SCRIPTS_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
OUTLOOK_TIMEOUT = 60  # seconds — allow time for Classic Outlook to start
TEAMS_LOCATION_PATTERN = re.compile(
    r"microsoft teams|teams meeting|online meeting", re.IGNORECASE
)


def _find_outlookctl() -> str | None:
    """Locate outlookctl on the system PATH."""
    return shutil.which("outlookctl")


def _run_outlookctl(*args: str) -> dict | list:
    """Run an outlookctl command; propagate failures to Connector coverage."""
    cmd = _find_outlookctl()
    if not cmd:
        raise RuntimeError("[outlookctl_bridge] outlookctl not found on PATH")
    try:
        from lib.bounded_process import run_bounded
        result = run_bounded(
            [cmd, *args, "--output", "json"],
            timeout=OUTLOOK_TIMEOUT,
            env={**os.environ, "PYTHONIOENCODING": "utf-8", "PYTHONUTF8": "1"},
        )
        if result.stdout_truncated or result.stderr_truncated:
            raise RuntimeError("[outlookctl_bridge] outlookctl output exceeded its bound")
        if result.returncode != 0:
            raise RuntimeError(
                f"[outlookctl_bridge] outlookctl returned {result.returncode}"
            )
        try:
            text = result.stdout.decode("utf-8", errors="strict")
        except UnicodeDecodeError as exc:
            raise RuntimeError("[outlookctl_bridge] invalid UTF-8 output") from exc
        payload = json.loads(text)
    except FileNotFoundError as exc:
        raise
    except subprocess.TimeoutExpired as exc:
        raise
    except json.JSONDecodeError as exc:
        raise
    if not isinstance(payload, (dict, list)):
        raise RuntimeError("[outlookctl_bridge] expected a JSON object or array")
    return payload


def _event_time(value: str, all_day: bool) -> str:
    if not value:
        return value
    if re.search(r"(?:\+00:00|Z)$", value):
        wall = value[:-1] if value.endswith("Z") else value[:-6]
        try:
            datetime.fromisoformat(wall)
        except ValueError:
            return value
        value = wall
    else:
        try:
            parsed = datetime.fromisoformat(value)
        except ValueError:
            return value
        if parsed.tzinfo is not None:
            return value
    if all_day and re.match(r"^\d{4}-\d{2}-\d{2}T", value):
        value = value[:10] + "T00:00:00"
    return aware_calendar_time(value, _local_zone())


def _parse_event(raw: dict) -> dict:
    """Normalise a raw outlookctl calendar event dict."""
    location = str(raw.get("location") or "")
    is_teams = bool(raw.get("is_teams")) or bool(TEAMS_LOCATION_PATTERN.search(location))
    all_day = bool(raw.get("is_all_day") or raw.get("all_day") or raw.get("isAllDay"))
    return {
        "id": str(raw.get("id") or raw.get("uid") or ""),
        "date": str(raw.get("start", ""))[:10],
        "start": _event_time(str(raw.get("start", "")), all_day),
        "end": _event_time(str(raw.get("end", "")), all_day),
        "summary": str(raw.get("subject") or raw.get("title") or ""),
        "title": str(raw.get("subject") or raw.get("title") or ""),
        "organizer": str(raw.get("organizer") or ""),
        "location": location,
        "is_teams": is_teams,
        "is_all_day": all_day,
        "all_day": all_day,
        "attendees_available": False,  # outlookctl 0.1.0 limitation
        "source": "outlookctl",
    }


# ---------------------------------------------------------------------------
# Public connector interface
# ---------------------------------------------------------------------------

def fetch(
    *,
    since: str = "",
    max_results: int = 50,
    auth_context: dict,
    source_tag: str = "outlookctl",
    lookback_days: int = 7,
    **kwargs: Any,
) -> Iterator[dict]:
    """Fetch calendar events from Classic Outlook via outlookctl COM bridge.

    Returns events for today through today + lookback_days - 1.
    Intended as a fast fallback when WorkIQ cache is stale.
    """
    import platform
    if platform.system() != "Windows":
        # Non-Windows: silently yield nothing (no error)
        return

    today = date.today()
    end = today + timedelta(days=lookback_days - 1)

    # outlookctl calendar list returns the next N days by default
    raw = _run_outlookctl("calendar", "list")

    events = raw if isinstance(raw, list) else raw.get("items", raw.get("events"))
    if not isinstance(events, list) or any(not isinstance(item, dict) for item in events):
        raise RuntimeError("[outlookctl_bridge] calendar response must contain a list of event objects")
    count = 0
    for item in events:
        if count >= max_results:
            break
        record = _parse_event(item)
        if source_tag:
            record["source"] = source_tag
        yield record
        count += 1


def health_check(auth_context: dict) -> bool:
    """Verify outlookctl is available; this does not exercise Outlook COM."""
    import platform
    if platform.system() != "Windows":
        return True  # Non-Windows: graceful skip

    cmd = _find_outlookctl()
    if not cmd:
        print("[outlookctl_bridge] outlookctl not found on PATH", file=sys.stderr)
        return False

    try:
        from lib.bounded_process import run_bounded
        result = run_bounded(
            [cmd, "--version"],
            timeout=5,
        )
        available = result.returncode == 0 and not result.stdout_truncated and not result.stderr_truncated
        if not available:
            print(
                f"[outlookctl_bridge] outlookctl --version returned {result.returncode}",
                file=sys.stderr,
            )
        return available
    except Exception as exc:
        print(f"[outlookctl_bridge] health_check error: {exc}", file=sys.stderr)
        return False
