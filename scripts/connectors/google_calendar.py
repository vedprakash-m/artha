"""
scripts/connectors/google_calendar.py — Google Calendar connector (standalone).

Fetches calendar events via the Google Calendar API and yields standardised
event dicts. All API logic is self-contained — no dependency on gcal_fetch.py.

Handler contract: implements fetch() and health_check() per connectors/base.py.

Ref: supercharge-reloaded.md §1.4
"""
from __future__ import annotations

import http.client
import os
import sys
import time
import zlib
from collections import Counter
from dataclasses import dataclass
from datetime import datetime, timezone, timedelta
from typing import Any, Dict, Iterator, Optional

_PROVIDER_ERRORS: tuple[type[Exception], ...] = (
    OSError, RuntimeError, ValueError, TypeError, AttributeError,
    http.client.HTTPException, LookupError, EOFError, zlib.error,
)
try:
    from googleapiclient.errors import Error as _GoogleAPIError
except ImportError:
    pass
else:
    _PROVIDER_ERRORS += (_GoogleAPIError,)
try:
    from google.auth.exceptions import GoogleAuthError
except ImportError:
    pass
else:
    _PROVIDER_ERRORS += (GoogleAuthError,)
try:
    from httplib2 import HttpLib2Error
except ImportError:
    pass
else:
    _PROVIDER_ERRORS += (HttpLib2Error,)

_SCRIPTS_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _SCRIPTS_DIR not in sys.path:
    sys.path.insert(0, _SCRIPTS_DIR)


# ---------------------------------------------------------------------------
# Event parsing helpers (moved from gcal_fetch.py)
# ---------------------------------------------------------------------------

def _parse_event(event: dict, calendar_name: str = "primary", fields: set[str] | None = None) -> dict:
    """Convert a Calendar API event object into a clean dict."""
    fields = _authorized_fields(fields)
    start_raw = event.get("start", {})
    end_raw = event.get("end", {})
    start_dt = _event_time(start_raw)
    end_dt = _event_time(end_raw)
    all_day = "dateTime" not in start_raw
    record = {
        "id": event.get("id", ""),
        "start": start_dt,
        "end": end_dt,
        "all_day": all_day,
        "status": event.get("status", "confirmed"),
    }
    if "summary" in fields:
        record["summary"] = event.get("summary") or "(no title)"
        record["title"] = record["summary"]
    if "updated" in fields and isinstance(event.get("updated"), str) and event["updated"].strip():
        record["updated"] = event["updated"]
    if "etag" in fields and isinstance(event.get("etag"), str) and event["etag"].strip():
        record["version"] = event["etag"]
    elif "updated" in fields and isinstance(event.get("updated"), str) and event["updated"].strip():
        record["version"] = event["updated"]
    recurring = event.get("recurringEventId")
    if isinstance(recurring, str) and recurring.strip():
        if "recurringEventId" in fields:
            record["recurring"] = True
            record["recurring_event_id"] = recurring
            record["occurrence_id"] = event.get("id") or ""
        original = event.get("originalStartTime")
        if isinstance(original, dict):
            occurrence_start = _event_time(original)
            if "originalStartTime" in fields and isinstance(occurrence_start, str) and occurrence_start.strip():
                record["occurrence_start"] = occurrence_start
    return record


def _event_time(value: Any) -> str:
    if not isinstance(value, dict):
        return ""
    if isinstance(value.get("date"), str) and value["date"]:
        return value["date"]
    raw = value.get("dateTime")
    if not isinstance(raw, str) or not raw:
        return ""
    parsed = datetime.fromisoformat(raw.replace("Z", "+00:00"))
    if parsed.tzinfo is None:
        if not isinstance(value.get("timeZone"), str) or not value["timeZone"]:
            raise ValueError("calendar event timezone unavailable")
        from zoneinfo import ZoneInfo
        try:
            parsed = parsed.replace(tzinfo=ZoneInfo(value["timeZone"]))
        except (KeyError, ValueError):
            raise ValueError("calendar event timezone unavailable") from None
        return parsed.isoformat()
    return raw


def _to_rfc3339(date_str: str, end_of_day: bool = False) -> str:
    """Convert a date or datetime string to RFC 3339."""
    from lib.calendar_time import owner_zone
    tz = owner_zone()
    if len(date_str) == 10 and "T" not in date_str:
        if end_of_day:
            dt = datetime.fromisoformat(date_str + "T23:59:59").replace(tzinfo=tz)
        else:
            dt = datetime.fromisoformat(date_str + "T00:00:00").replace(tzinfo=tz)
    else:
        dt = datetime.fromisoformat(date_str)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=tz)
    return dt.isoformat()


# ---------------------------------------------------------------------------
# Public handler interface
# ---------------------------------------------------------------------------

#: Upper bound on pages followed per calendar; beyond it the scope is reported
#: ``truncated`` (never silently dropped).  re-artha §7.10.
MAX_PAGES = 20
# Per confirmed run; unresolved masters beyond this ceiling hold Coverage.
MAX_SERIES_EXPANSIONS = 200
_OCCURRENCE_FIELDS = {
    "summary": "summary", "updated": "updated", "etag": "etag",
    "recurringEventId": "recurringEventId",
    "originalStartTime": "originalStartTime(date,dateTime,timeZone)",
}
_DEFAULT_FIELDS = (
    "id", "status", "start", "end", "summary", "updated", "recurringEventId", "originalStartTime",
)


def _authorized_fields(fields: Any) -> set[str]:
    if fields is None:
        return set(_DEFAULT_FIELDS)
    selected = set(fields)
    aliases = {
        "title": "summary", "recurring": "recurringEventId", "recurring_event_id": "recurringEventId",
        "occurrence_id": "recurringEventId", "occurrence_start": "originalStartTime", "version": "updated",
    }
    selected.update(aliases[field] for field in tuple(selected) if field in aliases)
    return selected


@dataclass(frozen=True)
class ConfirmedCalendarSession:
    """One provider service and the credential used to create it."""

    service: Any
    credential: Any


def _http_status(exc: Exception) -> int | None:
    current: BaseException | None = exc
    for _ in range(8):
        if current is None:
            break
        status = getattr(getattr(current, 'resp', None), 'status', None)
        if type(status) is int:
            return status
        current = current.__cause__ or current.__context__
    return None


def _failure_reason(exc: Exception) -> str:
    status = _http_status(exc)
    return f'provider request failed ({status})' if status is not None else 'provider request failed'


def _execute(request, deadline):
    if deadline is not None:
        from lib.retry import request_timeout
        timeout = request_timeout(30, deadline)
        transport = getattr(request, "http", None)
        if transport is not None:
            for candidate in (transport, getattr(transport, "http", None)):
                if candidate is not None:
                    try:
                        setattr(candidate, "timeout", timeout)
                    except (AttributeError, TypeError):
                        pass
    return request.execute()


def _cancellation(
    event: dict[str, Any], calendar_id: str, source: str, fields: set[str] | None = None,
) -> dict[str, Any]:
    fields = _authorized_fields(fields)
    record = {"id": event["id"], "calendar_id": calendar_id, "status": "cancelled",
              "source": source or "google_calendar"}
    if "updated" in fields and isinstance(event.get("updated"), str) and event["updated"].strip():
        record["updated"] = event["updated"]
        record["version"] = event["updated"]
    if "recurringEventId" in fields and isinstance(event.get("recurringEventId"), str) and event["recurringEventId"].strip():
        record["recurring"] = True
        record["recurring_event_id"] = event["recurringEventId"]
        record["occurrence_id"] = event["id"]
        original = event.get("originalStartTime")
        if "originalStartTime" in fields and isinstance(original, dict):
            occurrence_start = _event_time(original)
            if isinstance(occurrence_start, str) and occurrence_start.strip():
                record["occurrence_start"] = occurrence_start
    return record


def _field_mask(fields: Any, *, sync: bool = False) -> str:
    if not isinstance(fields, (list, tuple)) or not fields:
        from lib.connector_coverage import CALENDAR_DEFAULT_FIELDS
        fields = CALENDAR_DEFAULT_FIELDS
    selected = []
    for field in fields:
        native = _authorized_fields([field]) & _OCCURRENCE_FIELDS.keys()
        if native:
            selected.extend(_OCCURRENCE_FIELDS[item] for item in sorted(native) if _OCCURRENCE_FIELDS[item] not in selected)
        elif field not in {"id", "status", "start", "end", "all_day", "calendar_id", "source",
                            "date_iso", "account", "grant_revision", "recurring", "occurrence_id",
                            "recurring_event_id", "occurrence_start", "version"}:
            raise ValueError("calendar field is not permitted")
    extra = "".join("," + field for field in selected)
    return f"items(id,status,start(date,dateTime,timeZone),end(date,dateTime,timeZone){extra}),nextPageToken" + (
        ",nextSyncToken" if sync else ""
    )


def _confirmed_baseline(service: Any, calendar_id: str, max_results: int,
                         deadline: float | None, sync_cursor: str | None = None,
                         fields: list[str] | None = None) -> tuple[str | None, str, list[dict], Any]:
    """Read complete owner-calendar changes; callers filter them to the confirmed window."""
    from lib.retry import with_retry

    mask = _field_mask([*(fields or []), "updated"], sync=True)
    mask = mask.replace("),nextPageToken", ",recurrence),nextPageToken", 1) + ",timeZone"
    query = {
        "calendarId": calendar_id, "maxResults": max_results,
        "showDeleted": True, "fields": mask,
    }
    if sync_cursor:
        query["syncToken"] = sync_cursor
    page_token = None
    seen = set()
    events = []
    zone = None
    for _page in range(MAX_PAGES):
        call = dict(query)
        if page_token is not None:
            call["pageToken"] = page_token
        try:
            response = with_retry(
                lambda c=call: _execute(service.events().list(**c), deadline),
                context="confirmed-events.baseline",
                **({"deadline": deadline} if deadline is not None else {}),
            )
        except _PROVIDER_ERRORS as exc:
            if sync_cursor and _http_status(exc) == 410:
                return None, "provider cursor reset", [], zone
            return None, _failure_reason(exc), events, zone
        if not isinstance(response, dict) or not isinstance(response.get("items"), list):
            return None, "calendar baseline page is malformed", events, zone
        if any(not isinstance(item, dict) or not isinstance(item.get("id"), str) or not item["id"]
               for item in response["items"]):
            return None, "calendar baseline event identity is invalid", events, zone
        events.extend(response["items"])
        zone = _calendar_zone(response.get("timeZone")) or zone
        page_token = response.get("nextPageToken")
        if page_token is None:
            cursor = response.get("nextSyncToken")
            if not isinstance(cursor, str) or not cursor.strip():
                return None, "complete sync cursor unavailable", events, zone
            return cursor, "", events, zone
        if not isinstance(page_token, str) or not page_token or page_token in seen:
            return None, "pagination token is invalid", events, zone
        seen.add(page_token)
    return None, f"page cap {MAX_PAGES} reached", events, zone


def _calendar_zone(value: Any) -> Any:
    if isinstance(value, str) and value.strip():
        from zoneinfo import ZoneInfo
        try:
            return ZoneInfo(value)
        except (KeyError, ValueError):
            pass
    return None


def _window_instant(value: Any, zone: Any = None) -> datetime | None:
    try:
        raw = _event_time(value)
        if not raw:
            return None
        parsed = datetime.fromisoformat(raw.replace("Z", "+00:00"))
        if parsed.tzinfo is not None:
            return parsed
        if isinstance(value, dict) and value.get("date"):
            from lib.calendar_time import system_zone
            return parsed.replace(tzinfo=zone or system_zone())
        return parsed.replace(tzinfo=timezone.utc)
    except (TypeError, ValueError):
        return None


def _series_may_intersect(event: dict, lower: datetime, upper: datetime, zone: Any = None) -> bool:
    """Ignore only provably ended masters; all other recurrence rules require provider expansion."""
    start = _window_instant(event.get("start"), zone)
    end = _window_instant(event.get("end"), zone)
    if start is None or end is None or end <= start:
        return True
    duration = end - start
    rules = event.get("recurrence")
    if not isinstance(rules, list) or not rules:
        return True
    if any(isinstance(rule, str) and rule.startswith("RDATE") for rule in rules):
        return True
    untils = []
    for rule in rules:
        if not isinstance(rule, str) or not rule.startswith("RRULE"):
            continue
        fields = dict(part.split("=", 1) for part in rule.split(":", 1)[-1].split(";") if "=" in part)
        until = fields.get("UNTIL")
        if not until:
            return True
        value = _window_instant({"dateTime": until}, zone) if "T" in until else _window_instant({"date": until}, zone)
        if value is None:
            return True
        if "T" not in until:
            value += timedelta(days=1)
        untils.append(value)
    return not untils or max(untils) + duration + timedelta(days=1) >= lower


def _expand_series(service: Any, request: Any, master: str, fields: list[str],
                   deadline: float | None) -> list[dict]:
    from lib.retry import with_retry
    query = {
        "calendarId": request.calendar_id, "eventId": master, "showDeleted": True,
        "timeMin": _to_rfc3339(request.window_start), "timeMax": _to_rfc3339(request.window_end),
        "fields": _field_mask(fields) + ",timeZone",
    }
    token = None
    seen = set()
    events = []
    for _page in range(MAX_PAGES):
        call = dict(query)
        if token is not None:
            call["pageToken"] = token
        response = with_retry(
            lambda c=call: _execute(service.events().instances(**c), deadline),
            context="confirmed-events.instances",
            **({"deadline": deadline} if deadline is not None else {}),
        )
        if not isinstance(response, dict) or not isinstance(response.get("items"), list):
            raise ValueError("calendar instances page is malformed")
        for event in response["items"]:
            if not isinstance(event, dict) or not isinstance(event.get("id"), str) or not event["id"]:
                raise ValueError("calendar instance identity is invalid")
            events.append(event)
        if "nextPageToken" not in response:
            return events
        token = response["nextPageToken"]
        if not isinstance(token, str) or not token or token in seen:
            raise ValueError("calendar instances continuation is invalid")
        seen.add(token)
    raise ValueError("calendar instances page cap reached")


def _sync_record(event: dict, request: Any, source: str, occupancy_ids: set[str],
                 occupancy_revisions: dict[str, str], occupancy_series: set[str],
                 zone: Any = None) -> tuple[dict | None, str]:
    fields = getattr(request, "fields", None)
    policy = tuple(fields) if isinstance(fields, (list, tuple)) else ()
    authorized = _authorized_fields(policy)
    lower = _window_instant({"dateTime": getattr(request, "window_start", "")})
    upper = _window_instant({"dateTime": getattr(request, "window_end", "")})
    if lower is None or upper is None:
        return None, "calendar sync window unavailable"
    status = event.get("status", "confirmed")
    known = event["id"] in occupancy_ids or (
        isinstance(event.get("occurrence_id"), str) and event["occurrence_id"] in occupancy_ids)
    if status == "cancelled":
        if known and not event.get("updated") and event["id"] in occupancy_revisions:
            event = {**event, "updated": occupancy_revisions[event["id"]]}
        if not known:
            original = _window_instant(event.get("originalStartTime"), zone)
            if original is None:
                original = _window_instant(event.get("start"), zone)
            if original is None:
                if event.get("recurringEventId") in occupancy_series:
                    return None, "unresolvable in-window series changes"
                return None, "unresolvable calendar changes"
            if not lower <= original < upper:
                return None, ""
        if "account" not in policy or not {"updated", "version"} & set(policy):
            return None, "calendar cancellation policy unavailable"
        if _window_instant({"dateTime": event.get("updated")}) is None:
            return None, "calendar cancellation revision unavailable"
        record = _cancellation(event, request.calendar_id, source,
                               authorized | {"updated", "recurringEventId", "originalStartTime"})
        if record.get("recurring") and "occurrence_id" not in policy:
            return None, "calendar cancellation policy unavailable"
    else:
        if event.get("recurrence") and not event.get("recurringEventId"):
            if event["id"] in occupancy_series or event.get("status") == "cancelled":
                return None, ""
            if not _series_may_intersect(event, lower, upper, zone):
                return None, ""
            return None, "unresolvable in-window series changes"
        start = _window_instant(event.get("start"), zone)
        end = _window_instant(event.get("end"), zone)
        if start is None or end is None:
            return None, "unresolvable calendar changes"
        original = _window_instant(event.get("originalStartTime"), zone)
        if start >= upper or end <= lower:
            if not known and (original is None or not lower <= original < upper):
                return None, ""
        record = _parse_event(event, request.calendar_id, authorized)
        record.update({"calendar_id": request.calendar_id, "source": source})
    if "account" in policy and isinstance(getattr(request, "account_ref", None), str):
        record["account"] = request.account_ref
    if isinstance(getattr(request, "consent_revision", None), str):
        record["grant_revision"] = request.consent_revision
    return record, ""


def _provider_deleted_calendars(service: Any, calendar_ids: list[str], with_retry: Any, deadline=None) -> set[str]:
    """Check only selected calendars for an explicit deletion; failure never deletes."""
    from lib.connector_coverage import report_scope  # type: ignore[import]  # noqa: PLC0415

    found: set[str] = set()
    for calendar_id in calendar_ids:
        try:
            entry = with_retry(
                lambda c=calendar_id: _execute(service.calendarList().get(
                    calendarId=c, fields="id,deleted,primary"), deadline),
                context=f"calendarList.get({calendar_id})",
                **({"deadline": deadline} if deadline is not None else {}),
            )
            if not isinstance(entry, dict) or not isinstance(entry.get("id"), str) or not entry["id"]:
                raise ValueError("calendar metadata identity is invalid")
            if entry["id"] != calendar_id and not (calendar_id == "primary" and entry.get("primary") is True):
                raise ValueError("calendar metadata identity does not match the selection")
        except Exception as exc:
            report_scope(f"calendar:{calendar_id}", "failed", reason=_failure_reason(exc))
            continue
        if entry.get("deleted") is True:
            found.add(calendar_id)
    return found


def _require_calendar_acl(credential: Any) -> None:
    scope = "https://www.googleapis.com/auth/calendar.acls.readonly"
    granted = getattr(credential, "granted_scopes", None)
    if granted is None:
        granted = getattr(credential, "scopes", None)
    if not isinstance(granted, (list, tuple, set, frozenset)) or scope not in granted:
        raise PermissionError("ACL scope not granted; owner re-consent required")


def _owner_only_acl(service: Any, credential: Any, account_ref: str, calendar_id: str) -> None:
    _require_calendar_acl(credential)
    token = None
    seen = set()
    owner = False
    for _ in range(MAX_PAGES):
        query = {"calendarId": calendar_id, "fields": "items(role,scope(type,value)),nextPageToken"}
        if token is not None:
            query["pageToken"] = token
        try:
            page = service.acl().list(**query).execute()
        except _PROVIDER_ERRORS as exc:
            if _http_status(exc) == 403:
                raise PermissionError("ACL scope not granted; owner re-consent required") from None
            raise PermissionError("calendar ACL proof unavailable") from None
        if not isinstance(page, dict) or not isinstance(page.get("items"), list):
            raise PermissionError("calendar ACL proof unavailable")
        for rule in page["items"]:
            if not isinstance(rule, dict):
                raise PermissionError("calendar ACL proof unavailable")
            scope_rule = rule.get("scope")
            if (not isinstance(scope_rule, dict) or rule.get("role") != "owner"
                    or scope_rule.get("type") != "user" or scope_rule.get("value") != account_ref):
                raise PermissionError("calendar shared beyond owner")
            owner = True
        token = page.get("nextPageToken")
        if token is None:
            if not owner:
                raise PermissionError("calendar ACL proof unavailable")
            return
        if not isinstance(token, str) or not token or token in seen:
            raise PermissionError("calendar ACL proof unavailable")
        seen.add(token)
    raise PermissionError("calendar ACL proof unavailable")


def prepare_confirmed_session(
    auth_context: Dict[str, Any],
    account_ref: str,
    calendar_id: str,
) -> ConfirmedCalendarSession:
    """Create one credential-bound service and prove the exact owner calendar."""
    del auth_context
    if not isinstance(account_ref, str) or not account_ref.strip():
        raise PermissionError("calendar owner account is unavailable")
    if not isinstance(calendar_id, str) or not calendar_id.strip():
        raise PermissionError("calendar scope identity is unavailable")
    from google_auth import build_service, get_calendar_credentials  # type: ignore[import]

    credential = get_calendar_credentials(read_only=True, require_acl=True)
    _require_calendar_acl(credential)
    try:
        service = build_service(
            "calendar", "v3", read_only=True, credentials=credential,
        )
        entry = service.calendarList().get(
            calendarId=calendar_id,
            fields="id,accessRole,primary",
        ).execute()
    except Exception:
        raise PermissionError("calendar owner metadata probe failed") from None
    if (
        not isinstance(entry, dict)
        or (
            entry.get("id") != calendar_id
            and not (calendar_id == "primary" and entry.get("primary") is True)
        )
        or entry.get("accessRole") != "owner"
    ):
        raise PermissionError("selected calendar is not an owned scope")
    credential_account = getattr(credential, "account", None)
    token_info = getattr(credential, "id_token", None)
    if isinstance(token_info, dict) and isinstance(token_info.get("email"), str):
        credential_account = token_info["email"]
    primary_account = (
        entry.get("id")
        if entry.get("primary") is True or calendar_id == "primary"
        else None
    )
    authenticated_account = credential_account or primary_account
    if not isinstance(authenticated_account, str) or authenticated_account != account_ref:
        raise PermissionError("credential account is not the calendar owner")
    _owner_only_acl(service, credential, account_ref, calendar_id)
    return ConfirmedCalendarSession(service, credential)


def fetch_confirmed(
    *,
    verified_session: ConfirmedCalendarSession,
    request: Any,
    max_results: int,
    source_tag: str,
    deadline: float | None = None,
    sync_cursor: str | None = None,
) -> Iterator[Dict[str, Any]]:
    from lib.connector_coverage import report_rejected

    records: dict[tuple[str, str], dict] = {}
    for record in _fetch_confirmed(verified_session=verified_session, request=request, max_results=max_results,
                                   source_tag=source_tag, deadline=deadline, sync_cursor=sync_cursor):
        revision = record.get("version") or record.get("updated") or ""
        key = (record["id"], revision)
        prior = records.get(key)
        if prior is not None:
            if prior != record and prior.get("status") != record.get("status"):
                if record.get("status") != "cancelled":
                    report_rejected(f"calendar:{request.calendar_id}", 1, "calendar revision conflict")
                    continue
        records[key] = record
    yield from records.values()


def _fetch_confirmed(
    *,
    verified_session: ConfirmedCalendarSession,
    request: Any,
    max_results: int,
    source_tag: str,
    deadline: float | None = None,
    sync_cursor: str | None = None,
) -> Iterator[Dict[str, Any]]:
    """Fetch occupancy, then prove exhaustive change coverage with an owner-calendar baseline."""
    from lib.connector_coverage import (  # type: ignore[import]
        CALENDAR_DEFAULT_FIELDS, report_cursor, report_full_listing, report_rejected, report_scope,
    )
    from lib.retry import with_retry  # type: ignore[import]

    if type(max_results) is not int or max_results <= 0:
        raise ValueError("calendar result limit is invalid")
    calendar_id = getattr(request, "calendar_id", "")
    window_start = getattr(request, "window_start", "")
    window_end = getattr(request, "window_end", "")
    fields = getattr(request, "fields", None)
    policy = tuple(fields) if isinstance(fields, (list, tuple)) else CALENDAR_DEFAULT_FIELDS
    authorized = _authorized_fields(policy)
    if not isinstance(calendar_id, str) or not calendar_id:
        raise PermissionError("confirmed calendar identity is unavailable")
    scope = f"calendar:{calendar_id}"
    time_min = _to_rfc3339(window_start, end_of_day=False)
    time_max = _to_rfc3339(window_end, end_of_day=False)
    mask_fields = list(policy)
    for field in ("recurringEventId", "originalStartTime"):
        if field not in mask_fields:
            mask_fields.append(field)
    if "updated" not in mask_fields:
        mask_fields.append("updated")
    query = {
        "calendarId": calendar_id,
        "maxResults": max_results,
        "singleEvents": True,
        "showDeleted": True,
        "timeMin": time_min,
        "timeMax": time_max,
        "orderBy": "startTime",
        "fields": _field_mask(mask_fields) + ",timeZone",
    }
    records = 0
    page_token: Optional[str] = None
    seen: set[str] = set()
    occupancy_ids: set[str] = set()
    occupancy_revisions: dict[str, str] = {}
    occupancy_statuses: dict[str, str] = {}
    occupancy_series: set[str] = set()
    occupancy_series_revisions: dict[str, list[tuple[str | None, str]]] = {}
    calendar_zone = None
    for _page in range(MAX_PAGES):
        call = dict(query)
        if page_token is not None:
            call["pageToken"] = page_token
        try:
            response = with_retry(
                lambda c=call: _execute(verified_session.service.events().list(**c), deadline),
                context="confirmed-events.list",
                **({"deadline": deadline} if deadline is not None else {}),
            )
        except Exception as exc:
            report_scope(scope, "failed", records=records, reason=_failure_reason(exc))
            return
        items = response.get("items", []) if isinstance(response, dict) else None
        if not isinstance(items, list):
            report_scope(scope, "failed", records=records, reason="calendar page is malformed")
            return
        calendar_zone = _calendar_zone(response.get("timeZone")) or calendar_zone
        for event in items:
            if not isinstance(event, dict):
                report_scope(scope, "failed", records=records, reason="calendar event is malformed")
                return
            event_id = event.get("id")
            if isinstance(event_id, str) and event_id:
                occupancy_ids.add(event_id)
                if isinstance(event.get("occurrence_id"), str) and event["occurrence_id"]:
                    occupancy_ids.add(event["occurrence_id"])
                if isinstance(event.get("recurringEventId"), str) and event["recurringEventId"]:
                    occupancy_series.add(event["recurringEventId"])
                    occupancy_series_revisions.setdefault(event["recurringEventId"], []).append((
                        event.get("updated") if isinstance(event.get("updated"), str) else None,
                        event.get("status", "confirmed"),
                    ))
                if isinstance(event.get("status"), str):
                    occupancy_statuses[event_id] = event["status"]
                if isinstance(event.get("updated"), str):
                    occupancy_revisions[event_id] = event["updated"]
            status = event.get("status", "confirmed")
            if not isinstance(event_id, str) or not event_id:
                if status == "cancelled":
                    report_rejected(scope, 1, "calendar cancellation identity unavailable")
                    continue
                report_scope(scope, "failed", records=records, reason="calendar event identity is invalid")
                return
            if not isinstance(status, str):
                report_scope(scope, "failed", records=records, reason="calendar event status is invalid")
                return
            if status == "cancelled":
                if "account" not in policy or not any(field in policy for field in ("updated", "version")):
                    report_rejected(scope, 1, "calendar cancellation policy unavailable")
                    continue
                updated = event.get("updated")
                try:
                    revision = datetime.fromisoformat(updated.replace("Z", "+00:00")) if isinstance(updated, str) else None
                except ValueError:
                    revision = None
                if revision is None or revision.tzinfo is None:
                    report_rejected(scope, 1, "calendar cancellation revision unavailable")
                    continue
                try:
                    record = _cancellation(event, calendar_id, source_tag,
                                           authorized | {"updated", "recurringEventId", "originalStartTime"})
                except (KeyError, TypeError, ValueError):
                    report_rejected(scope, 1, "calendar cancellation parse unavailable")
                    continue
                if isinstance(getattr(request, "account_ref", None), str):
                    record["account"] = request.account_ref
                else:
                    report_rejected(scope, 1, "calendar cancellation identity unavailable")
                    continue
                if record.get("recurring") and "occurrence_id" not in policy:
                    report_rejected(scope, 1, "calendar cancellation policy unavailable")
                    continue
                if isinstance(getattr(request, "consent_revision", None), str):
                    record["grant_revision"] = request.consent_revision
                yield record
                records += 1
                continue
            start_raw = event.get("start")
            end_raw = event.get("end")
            if not isinstance(start_raw, dict) or not isinstance(end_raw, dict):
                report_scope(scope, "failed", records=records, reason="calendar event time is malformed")
                return
            try:
                start = _event_time(start_raw)
                end = _event_time(end_raw)
            except (ValueError, KeyError):
                report_rejected(scope, 1, "calendar event timezone unavailable")
                continue
            if not isinstance(start, str) or not start or not isinstance(end, str) or not end:
                report_scope(scope, "failed", records=records, reason="calendar event time is invalid")
                return
            try:
                record = _parse_event(event, calendar_id, authorized)
            except (KeyError, TypeError, ValueError):
                report_rejected(scope, 1, "calendar event recurrence unavailable")
                continue
            record.update({"id": event_id, "calendar_id": calendar_id, "start": start, "end": end,
                           "all_day": "dateTime" not in start_raw, "status": status, "source": source_tag})
            if "account" in policy and isinstance(getattr(request, "account_ref", None), str):
                record["account"] = request.account_ref
            if isinstance(getattr(request, "consent_revision", None), str):
                record["grant_revision"] = request.consent_revision
            yield record
            records += 1
        next_token = response.get("nextPageToken")
        if next_token is None:
            cursor, reason, changes, baseline_zone = _confirmed_baseline(
                verified_session.service, calendar_id, max_results, deadline, sync_cursor, mask_fields)
            calendar_zone = baseline_zone or calendar_zone
            if reason == "provider cursor reset":
                yield from _fetch_confirmed(verified_session=verified_session, request=request, max_results=max_results,
                                            source_tag=source_tag, deadline=deadline)
                return
            sync_issues: Counter[str] = Counter()
            expanded: set[str] = set()
            seen_masters: set[str] = set()
            for event in changes:
                if event.get("recurrence") and not event.get("recurringEventId"):
                    if event["id"] in seen_masters:
                        continue
                    seen_masters.add(event["id"])
                    instances = occupancy_series_revisions.get(event["id"], [])
                    master = _window_instant({"dateTime": event.get("updated")})
                    if instances:
                        revisions = [_window_instant({"dateTime": revision}) for revision, _status in instances]
                        if (master is not None and any(status != "cancelled" for _revision, status in instances)
                                and all(revision is not None and revision >= master for revision in revisions)):
                            continue
                    if not _series_may_intersect(event, _window_instant({"dateTime": window_start}),
                                                 _window_instant({"dateTime": window_end}), calendar_zone):
                        continue
                    if event["id"] in expanded:
                        continue
                    if len(expanded) >= MAX_SERIES_EXPANSIONS:
                        issue = "series expansion incomplete"
                        report_rejected(scope, 1, issue)
                        sync_issues[issue] += 1
                        continue
                    expanded.add(event["id"])
                    try:
                        expanded_events = _expand_series(verified_session.service, request, event["id"],
                                                         mask_fields, deadline)
                    except _PROVIDER_ERRORS:
                        issue = "series expansion incomplete"
                        report_rejected(scope, 1, issue)
                        sync_issues[issue] += 1
                        continue
                    for instance in expanded_events:
                        if not instance.get("recurringEventId"):
                            instance = {**instance, "recurringEventId": event["id"]}
                        try:
                            record, issue = _sync_record(instance, request, source_tag,
                                                         occupancy_ids | {instance["id"]},
                                                         occupancy_revisions, occupancy_series, calendar_zone)
                        except (KeyError, TypeError, ValueError):
                            issue, record = "calendar sync event is malformed", None
                        if issue:
                            report_rejected(scope, 1, issue)
                            sync_issues[issue] += 1
                        elif record is not None:
                            yield record
                            records += 1
                    continue
                if (isinstance(event.get("updated"), str)
                        and occupancy_revisions.get(event["id"]) == event["updated"]
                        and not event.get("recurrence")):
                    continue
                if (event["id"] in occupancy_ids and event.get("status") == "cancelled"
                        and occupancy_statuses.get(event["id"]) == "cancelled"
                        and (not event.get("updated") and event["id"] not in occupancy_revisions
                             or not {"updated", "version"} & set(policy))):
                    continue
                try:
                    record, issue = _sync_record(event, request, source_tag, occupancy_ids,
                                                 occupancy_revisions, occupancy_series, calendar_zone)
                except (KeyError, TypeError, ValueError):
                    issue, record = "calendar sync event is malformed", None
                if issue:
                    report_rejected(scope, 1, issue)
                    sync_issues[issue] += 1
                elif record is not None:
                    yield record
                    records += 1
            if cursor is not None:
                if sync_issues:
                    reason = "; ".join(f"{category}: {count}" if category == "series expansion incomplete"
                                       else f"{count} {category}" for category, count in sorted(sync_issues.items()))
                    report_scope(scope, "complete", records=records, reason=reason,
                                 change_complete=False)
                    return
                report_scope(scope, "complete", records=records)
                report_full_listing(calendar_id, window_start=window_start, window_end=window_end)
                account = getattr(request, "account_ref", None)
                consent = getattr(request, "consent_revision", None)
                binding = ({"account": account, "calendar": calendar_id, "consent_revision": consent}
                           if isinstance(account, str) and isinstance(consent, str) else None)
                report_cursor(cursor, collection_id=calendar_id, binding=binding)
            elif reason == "complete sync cursor unavailable":
                report_scope(scope, "complete", records=records, reason="occupancy only; interval changes are not proven",
                             change_complete=False)
            elif reason == "pagination token is invalid" or reason.startswith("page cap "):
                report_scope(scope, "truncated", records=records, reason=reason, change_complete=False)
            else:
                report_scope(scope, "failed", records=records, reason=reason, change_complete=False)
            return
        if not isinstance(next_token, str) or not next_token or next_token in seen:
            report_scope(scope, "truncated", records=records, reason="pagination token is invalid")
            return
        seen.add(next_token)
        page_token = next_token
    report_scope(scope, "truncated", records=records, reason=f"page cap {MAX_PAGES} reached")


def fetch(
    *,
    since: str,
    max_results: int = 250,
    auth_context: Dict[str, Any],
    source_tag: str = "google_calendar",
    window_days: int = 14,
    window_end: Optional[str] = None,
    calendar_ids: Optional[list[str]] = None,
    sync_changes: bool = False,
    sync_tokens: Optional[dict[str, str]] = None,
    requested_fields: Optional[list[str]] = None,
    view_start: str | None = None,
    view_end: str | None = None,
    until: str | None = None,
    full_listing: bool = False,
    deadline: float | None = None,
    **kwargs: Any,
) -> Iterator[Dict[str, Any]]:
    """Yield Google Calendar events from *since* over a *window_days* window."""
    from google_auth import build_service  # type: ignore[import]
    from lib.retry import with_retry  # type: ignore[import]
    from lib.connector_coverage import (  # type: ignore[import]
        report_cursor,
        report_cursor_reset,
        report_deleted_collection,
        report_delta,
        report_full_listing,
        report_scope,
    )

    if type(max_results) is not int or max_results <= 0:
        raise ValueError('max_results must be a positive integer')
    if type(window_days) is not int or window_days <= 0:
        raise ValueError('window_days must be a positive integer')
    if calendar_ids is None:
        raise ValueError('calendar_ids must explicitly select the authorized calendars')
    if calendar_ids is not None and (not isinstance(calendar_ids, list) or not calendar_ids
            or any(not isinstance(item, str) or not item.strip() for item in calendar_ids)
            or len(set(calendar_ids)) != len(calendar_ids)):
        raise ValueError('calendar_ids must contain distinct nonempty calendar identifiers')
    if requested_fields is not None and (not isinstance(requested_fields, list) or not requested_fields
            or any(not isinstance(field, str) or not field.strip() for field in requested_fields)
            or len(set(requested_fields)) != len(requested_fields)):
        raise ValueError('requested_fields must contain distinct nonempty field names')
    fields = list(_DEFAULT_FIELDS) if requested_fields is None else requested_fields
    _field_mask(fields, sync=sync_changes)
    if type(sync_changes) is not bool:
        raise ValueError('sync_changes must be a boolean')
    if type(full_listing) is not bool:
        raise ValueError('full_listing must be a boolean')
    if full_listing and sync_changes:
        raise ValueError('full_listing cannot be combined with change collection')
    if sync_changes and calendar_ids is None:
        raise ValueError('sync_changes requires explicit calendar_ids')
    if sync_tokens is not None and (not sync_changes or not isinstance(sync_tokens, dict)
            or any(key not in (calendar_ids or []) or not isinstance(value, str) or not value.strip()
                   for key, value in sync_tokens.items())):
        raise ValueError('sync_tokens must contain native tokens for the explicit sync scope')
    start_dt = datetime.fromisoformat(since.replace("Z", "+00:00"))
    if start_dt.tzinfo is None:
        raise ValueError('calendar change start requires a timezone')
    if sync_changes and until is None:
        raise ValueError('calendar change collection requires until')
    if until is not None:
        try:
            change_limit = datetime.fromisoformat(until.replace("Z", "+00:00"))
        except (AttributeError, TypeError, ValueError):
            raise ValueError('until must be an ISO-8601 timestamp') from None
        if change_limit.tzinfo is None or change_limit <= start_dt:
            raise ValueError('until must be later than the change start')
    else:
        change_limit = None
    if view_start is not None or view_end is not None:
        if not isinstance(view_start, str) or not isinstance(view_end, str):
            raise ValueError('view_start and view_end must both be explicit')
        try:
            view_lower = datetime.fromisoformat(view_start.replace("Z", "+00:00"))
            view_upper = datetime.fromisoformat(view_end.replace("Z", "+00:00"))
        except (AttributeError, TypeError, ValueError):
            raise ValueError('occupancy window must be ISO-8601') from None
        if view_lower.tzinfo is None or view_upper.tzinfo is None or view_upper <= view_lower:
            raise ValueError('occupancy window requires ordered offset-aware bounds')
    else:
        view_lower = view_upper = None
    if full_listing and (view_lower is None or view_upper is None):
        raise ValueError('full_listing requires an explicit occupancy window')
    # The window must reach into the future even after a long gap between
    # Catch-ups (since + window_days alone would end in the past).
    if window_end is None:
        end_dt = max(start_dt, datetime.now(timezone.utc)) + timedelta(days=window_days)
    else:
        try:
            end_dt = datetime.fromisoformat(window_end.replace("Z", "+00:00"))
        except (AttributeError, TypeError, ValueError):
            raise ValueError('window_end must be an ISO-8601 timestamp') from None
        if end_dt.tzinfo is None or end_dt <= start_dt:
            raise ValueError('window_end must be later than the selected start')
    time_min = _to_rfc3339(start_dt.strftime("%Y-%m-%dT%H:%M:%S%z"), end_of_day=False)
    time_max = _to_rfc3339(end_dt.strftime("%Y-%m-%dT%H:%M:%S%z"), end_of_day=False)

    print(f"[google_calendar] range={time_min}→{time_max} calendars={calendar_ids}", file=sys.stderr)
    service = build_service("calendar", "v3")
    all_events: list[dict] = []
    deleted_ids = _provider_deleted_calendars(service, calendar_ids, with_retry,
                                               **({"deadline": deadline} if deadline is not None else {})) if sync_changes else set()

    for cal_id in calendar_ids:
        if cal_id in deleted_ids:
            # An explicit provider deletion marker; a 404 or a missing entry is never treated as one.
            report_deleted_collection(cal_id)
            report_scope(f"calendar:{cal_id}", "complete", records=0, reason="provider reports the calendar deleted")
            continue

        scope = f"calendar:{cal_id}"
        fetched = 0
        page_token: Optional[str] = None
        pages = 0
        failed = False
        truncated = False
        seen_pages: set[str] = set()
        final_sync_token = None
        query: dict[str, Any] = {'maxResults': max_results, 'singleEvents': True, 'showDeleted': True}
        if sync_changes:
            query.update(updatedMin=since, orderBy='startTime')
            report_delta()
        else:
            query.update(timeMin=time_min, timeMax=time_max, orderBy='startTime')
        if view_lower is not None and not sync_changes:
            query.update(timeMin=view_lower.isoformat(), timeMax=view_upper.isoformat())
        mask_fields = fields
        if sync_changes and "updated" not in _authorized_fields(fields):
            mask_fields = [*fields, "updated"]
        query["fields"] = _field_mask(mask_fields, sync=sync_changes or full_listing)
        while True:
            try:
                response = with_retry(
                    lambda c=cal_id, t=page_token: _execute(service.events().list(
                        calendarId=c,
                        pageToken=t,
                        **query,
                    ), deadline),
                    context=f"events.list({cal_id})",
                    **({"deadline": deadline} if deadline is not None else {}),
                )
                values = response.get('items', [])
                if not isinstance(values, list):
                    raise ValueError('calendar events page must contain a list')
            except Exception as exc:
                reason = _failure_reason(exc)
                print(f"[google_calendar] WARN: {reason}", file=sys.stderr)
                if sync_changes and _http_status(exc) == 410:
                    report_cursor_reset()
                report_scope(scope, "failed", records=fetched, reason=reason)
                failed = True
                break

            pages += 1
            for evt in values:
                try:
                    if not isinstance(evt, dict) or not isinstance(evt.get('id'), str) or not evt['id']:
                        raise ValueError('calendar event identity is invalid')
                    if sync_changes and not isinstance(evt.get("updated"), str):
                        raise ValueError("calendar change requires a provider revision")
                    if change_limit is not None and isinstance(evt.get("updated"), str):
                        updated = datetime.fromisoformat(evt["updated"].replace("Z", "+00:00"))
                        if updated.tzinfo is None or (sync_changes and updated <= start_dt):
                            raise ValueError("calendar event is outside the frozen change interval")
                        if updated > change_limit:
                            if sync_changes:
                                continue
                            raise ValueError("calendar event is outside the frozen change interval")
                    record = None
                    if evt.get('status') != 'cancelled':
                        record = _parse_event(evt, cal_id, _authorized_fields(fields))
                except (ValueError, KeyError, TypeError, AttributeError):
                    if not failed:
                        report_scope(scope, 'failed', records=fetched, reason='calendar event is malformed')
                    failed = True
                    continue
                if evt.get("status") == "cancelled":
                    record = _cancellation(evt, cal_id, source_tag, _authorized_fields(fields))
                    if isinstance(auth_context.get("account_identity"), str):
                        record["account"] = auth_context["account_identity"]
                    if isinstance(kwargs.get("grant_revision"), str):
                        record["grant_revision"] = kwargs["grant_revision"]
                    all_events.append(record)
                    continue
                record["calendar_id"] = cal_id
                if isinstance(auth_context.get("account_identity"), str):
                    record["account"] = auth_context["account_identity"]
                if isinstance(kwargs.get("grant_revision"), str):
                    record["grant_revision"] = kwargs["grant_revision"]
                if source_tag:
                    record["source"] = source_tag
                all_events.append(record)
                fetched += 1

            page_token = response.get("nextPageToken")
            if page_token is None:
                final_sync_token = response.get('nextSyncToken')
                break
            if not isinstance(page_token, str) or not page_token or page_token in seen_pages or pages >= MAX_PAGES:
                truncated = True
                break
            seen_pages.add(page_token)

        if truncated:
            report_scope(scope, "truncated", records=fetched, reason=f"page cap {MAX_PAGES} reached")
        elif not failed:
            if sync_changes and (not isinstance(final_sync_token, str) or not final_sync_token.strip()):
                report_scope(scope, 'failed', records=fetched, reason='complete sync cursor unavailable')
            else:
                if sync_changes:
                    report_scope(scope, "complete", records=fetched)
                elif full_listing:
                    report_scope(scope, "complete", records=fetched)
                    report_full_listing(cal_id, window_start=view_lower.isoformat(),
                                        window_end=view_upper.isoformat())
                else:
                    report_scope(
                        scope,
                        "complete",
                        records=fetched,
                        reason="occupancy only; interval changes are not proven",
                        change_complete=False,
                    )
                if sync_changes or (full_listing and isinstance(final_sync_token, str) and final_sync_token.strip()):
                    report_cursor(final_sync_token, collection_id=cal_id)

    all_events.sort(key=lambda e: e.get("start", "9999"))
    yield from all_events


class AuthorizationRequiredHealthError(PermissionError):
    """The existing Google Calendar grant cannot authorize a connected check."""


class UnsupportedHealthProbeError(RuntimeError):
    """A Calendar check without an explicit account and scope is unsupported."""


def health_check(
    auth_context: Dict[str, Any],
    *,
    account: str = "",
    calendar_id: str = "",
    timeout: float = 15.0,
) -> bool:
    """Probe one selected owner calendar without refresh or event reads."""
    if (
        not isinstance(auth_context, dict)
        or auth_context.get("provider") != "google"
    ):
        raise AuthorizationRequiredHealthError("Google account context is unavailable")
    if not isinstance(account, str) or not account.strip():
        raise AuthorizationRequiredHealthError("Calendar owner account is unavailable")
    if not isinstance(calendar_id, str) or not calendar_id.strip():
        raise AuthorizationRequiredHealthError("Calendar scope identity is unavailable")
    if auth_context.get("token_service") != "gcal-oauth-token":
        raise AuthorizationRequiredHealthError("Calendar credential grant is unavailable")
    from google_auth import request_google_health_metadata

    selected = calendar_id.strip()
    if (
        selected != "primary"
        and selected.casefold() != account.strip().casefold()
    ):
        raise UnsupportedHealthProbeError(
            "selected calendar cannot prove the credential account"
        )
    try:
        entry = request_google_health_metadata(
            service="calendar",
            token_service="gcal-oauth-token",
            account=account.strip(),
            calendar_id=selected,
            timeout=timeout,
        )
    except PermissionError:
        raise AuthorizationRequiredHealthError(
            "Calendar read-only authorization is unavailable"
        ) from None
    entry_id = entry.get("id")
    if (
        entry.get("accessRole") != "owner"
        or not isinstance(entry_id, str)
        or entry_id.casefold() != account.strip().casefold()
        or (selected != "primary" and entry_id != selected)
        or (
            selected == "primary"
            and (
                entry.get("primary") is not True
                or entry_id.casefold() != account.strip().casefold()
            )
        )
    ):
        raise AuthorizationRequiredHealthError(
            "Calendar credential, owner, and selected primary scope do not match"
        )
    return True
