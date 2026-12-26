"""
scripts/lib/mcp_formatter.py — MCP connector record formatter (F31/R16)
========================================================================
Formats raw M365 MCP responses into connector records satisfying the
F31 schema ({id, source, date_iso, raw}) from schemas/connector_record.py.

All three format functions produce dicts that pass validate_record().

SC-6: Teams triage has null fallback — format_teams_fallback_warning()
      emits a structured warning record instead of raising.
"""
from __future__ import annotations

import uuid
from datetime import datetime, timezone
from typing import Any


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def format_calendar_event(event: dict[str, Any]) -> dict[str, Any]:
    """Format a Graph calendar event into an F31 connector record.

    Text format: "HH:MM – HH:MM | Title | Organizer"
    Source:      "m365_calendar"
    """
    # Parse start/end times for display
    start_raw = (event.get("start") or {}).get("dateTime", "")
    end_raw   = (event.get("end")   or {}).get("dateTime", "")
    tz_hint   = (event.get("start") or {}).get("timeZone", "UTC")

    def _hhmm(dt_str: str) -> str:
        if not dt_str:
            return "?"
        try:
            # Strip timezone suffix if present; keep HH:MM
            return dt_str[11:16]
        except Exception:
            return "?"

    start_hhmm = _hhmm(start_raw)
    end_hhmm   = _hhmm(end_raw)
    title      = event.get("subject") or event.get("summary") or "(no title)"
    organizer  = (
        (event.get("organizer") or {}).get("emailAddress", {}).get("name")
        or (event.get("organizer") or {}).get("name")
        or "?"
    )

    text = f"{start_hhmm} – {end_hhmm} | {title} | {organizer}"

    # Use event id if present, otherwise generate a stable UUID
    record_id = event.get("id") or str(uuid.uuid4())

    # date_iso: prefer start dateTime, fall back to today
    if start_raw:
        date_iso = start_raw[:19] + "Z" if start_raw[10:11] == "T" else start_raw[:10]
    else:
        date_iso = _utc_now_iso()

    return {
        "id":       record_id,
        "source":   "m365_calendar",
        "date_iso": date_iso,
        "raw":      {"text": text, **event},
    }


def format_mail_message(message: dict[str, Any]) -> dict[str, Any]:
    """Format a Graph mail message into an F31 connector record.

    Text format: "From | Subject | HH:MM"
    Source:      "m365_mail"
    """
    received_raw = message.get("receivedDateTime", "")

    def _hhmm(dt_str: str) -> str:
        if not dt_str:
            return "?"
        try:
            return dt_str[11:16]
        except Exception:
            return "?"

    from_name = (
        (message.get("from") or {}).get("emailAddress", {}).get("name")
        or (message.get("from") or {}).get("name")
        or "?"
    )
    subject   = message.get("subject") or "(no subject)"
    time_str  = _hhmm(received_raw)

    text = f"{from_name} | {subject} | {time_str}"

    record_id = message.get("id") or str(uuid.uuid4())

    if received_raw:
        date_iso = received_raw[:19] + "Z" if received_raw[10:11] == "T" else received_raw[:10]
    else:
        date_iso = _utc_now_iso()

    return {
        "id":       record_id,
        "source":   "m365_mail",
        "date_iso": date_iso,
        "raw":      {"text": text, **message},
    }


def format_teams_fallback_warning(surface: str = "teams_triage") -> dict[str, Any]:
    """Emit a structured SC-6 Teams fallback warning record.

    SC-6: teams_triage has null fallback. When workiq is unavailable and
    no Teams connector is configured, emit this record so callers can log
    the gap without raising.

    Source: "m365_teams_fallback"
    """
    now_iso = _utc_now_iso()
    warning_text = (
        f"[WARNING] Teams data unavailable for surface={surface!r}: "
        "workiq unavailable and teams_triage has null fallback (SC-6). "
        "No Teams messages were fetched for this refresh."
    )
    return {
        "id":       str(uuid.uuid4()),
        "source":   "m365_teams_fallback",
        "date_iso": now_iso,
        "raw":      {"text": warning_text},
    }
