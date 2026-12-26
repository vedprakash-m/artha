#!/usr/bin/env python3
"""
scripts/calendar_writer.py — Consume pipeline GCal/Outlook output and persist
to state/calendar.md in a structured event schema.

The pipeline already fetches calendar events from Google Calendar and
Microsoft Graph.  This script reads the pipeline JSONL output from
~/.artha-local/pipeline_output.jsonl (or stdin) and appends new events to
state/calendar.md, deduplicating on (date, title) to prevent repeated
appends across multiple catch-up runs.

Usage
-----
    # From pipeline stdout:
    python scripts/pipeline.py | python scripts/calendar_writer.py

    # From saved pipeline output:
    python scripts/calendar_writer.py --input ~/.artha-local/pipeline_output.jsonl

    # Dry-run (show what would be written):
    python scripts/calendar_writer.py --dry-run

Exit codes
----------
    0   Success (events written or nothing new to write).
    1   Fatal I/O error or unestablished scope.
    3   Unverified or stale snapshot, or refused publication.
"""
from __future__ import annotations

import argparse
import hashlib
import hmac
import json
import re
import sys
from dataclasses import dataclass
from collections.abc import Callable
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Any

# ---------------------------------------------------------------------------
# Bootstrap
# ---------------------------------------------------------------------------
_SCRIPTS_DIR = Path(__file__).resolve().parent
_REPO_ROOT = _SCRIPTS_DIR.parent

try:
    from _bootstrap import reexec_in_venv  # type: ignore[import]
    reexec_in_venv()
except ImportError:
    pass

STATE_DIR = _REPO_ROOT / "state"
TMP_DIR = _REPO_ROOT / "tmp"
CALENDAR_FILE = STATE_DIR / "calendar.md"

_lib_dir = str(_SCRIPTS_DIR / "lib")
if _lib_dir not in sys.path:
    sys.path.insert(0, _lib_dir)
from state_writer import (  # noqa: PLC0415
    StateWriteConflict,
    create_if_absent_token,
    read_versioned,
    write as _state_write,
)

if str(_SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(_SCRIPTS_DIR))
from catchup_core.session_lock import SessionBusy  # noqa: E402
from catchup_core.crypto import KeyUnavailableError
from schemas.connector_record import validate_record

# Calendar event source tags from pipeline connectors
_CALENDAR_SOURCE_TAGS = frozenset({
    "google_calendar",
    "gcal",
    "outlook_calendar",
    "msgraph_calendar",
    "caldav_calendar",
    "workiq_calendar",
})

_BOOTSTRAP_STUB_RE = re.compile(r"# Content\nsome: value")
_MANAGED_RE = re.compile(
    r"(?P<block><!-- artha-calendar:managed:v1 (?P<meta>{[^\r\n]*}) -->\r?\n"
    r".*?<!-- artha-calendar:end -->\r?\n?)",
    re.DOTALL,
)
_CANCELLED_RE = re.compile(
    r"(?P<block><!-- artha-calendar:cancelled:v1 (?P<meta>{[^\r\n]*}) -->\r?\n"
    r".*?<!-- artha-calendar:end -->\r?\n?)",
    re.DOTALL,
)
_PROJECTION_FIELDS = ("title", "start", "end", "all_day", "source")
LAST_CALENDAR_HOLD: str | None = None


@dataclass(frozen=True)
class _Occurrence:
    reference: str
    revision: str
    revision_kind: str
    cancelled: bool
    title: str
    start: str
    end: str
    all_day: bool
    source: str
    content_hmac: str


@dataclass(frozen=True)
class _Managed:
    start: int
    end: int
    block: str
    meta: dict[str, str]


class ReconciliationError(ValueError):
    """One Calendar occurrence cannot be reconciled safely."""


def _is_calendar_record(record: dict) -> bool:
    """Return True if this pipeline record is a calendar event."""
    source = record.get("source", record.get("source_tag", ""))
    rtype = record.get("type", record.get("record_type", ""))
    # Accept records tagged as calendar sources OR with type=event/calendar
    return (
        any(tag in source for tag in _CALENDAR_SOURCE_TAGS)
        or rtype in ("event", "calendar_event", "calendar")
    )


def _event_dedup_key(event: dict) -> str:
    """Stable dedup key based on date + title."""
    date = event.get("date", event.get("start", event.get("start_date", "unknown")))
    title = event.get("title", event.get("summary", event.get("subject", "untitled")))
    return hashlib.sha256(f"{date}:{title}".encode()).hexdigest()[:16]


def _existing_dedup_keys(content: str) -> set[str]:
    """Extract all dedup keys already embedded in calendar.md."""
    return set(re.findall(r"<!-- dedup:([a-f0-9]{16}) -->", content))


def _format_event(event: dict, dedup_key: str) -> str:
    """Format a pipeline calendar record as a Markdown list entry."""
    date = event.get("date", event.get("start", event.get("start_date", "unknown")))
    end = event.get("end", event.get("end_date", ""))
    title = event.get("title", event.get("summary", event.get("subject", "Untitled Event")))
    location = event.get("location", "")
    description = event.get("description", event.get("body", ""))
    source = event.get("source", event.get("source_tag", ""))

    lines = [f"\n- **{title}**  <!-- dedup:{dedup_key} -->"]
    if date:
        date_str = f"  - Date: {date}"
        if end and end != date:
            date_str += f" → {end}"
        lines.append(date_str)
    if location:
        lines.append(f"  - Location: {location}")
    if description:
        desc_short = description.strip()[:200]
        lines.append(f"  - Notes: {desc_short}")
    if source:
        lines.append(f"  - Source: {source}")

    return "\n".join(lines) + "\n"


def _read_or_init_calendar() -> str:
    """Read calendar.md or return a fresh skeleton."""
    if CALENDAR_FILE.exists():
        content = CALENDAR_FILE.read_text(encoding="utf-8")
        # Detect bootstrap stub — replace with proper schema
        if _BOOTSTRAP_STUB_RE.search(content):
            content = _fresh_skeleton()
        return content
    template = STATE_DIR.parent / "templates" / "state" / "calendar.md"
    if not template.is_file():
        template = STATE_DIR / "templates" / "calendar.md"
    if template.is_file():
        tmpl = template.read_text(encoding="utf-8")
        if not _BOOTSTRAP_STUB_RE.search(tmpl):
            return tmpl
    return _fresh_skeleton()


def _read_calendar_versioned() -> tuple[str, object]:
    """Read calendar with the exact token required for its eventual write."""
    if CALENDAR_FILE.exists():
        content, token = read_versioned(CALENDAR_FILE)
        if not content.strip() or _BOOTSTRAP_STUB_RE.search(content):
            content = _fresh_skeleton()
        return content, token
    return _read_or_init_calendar(), create_if_absent_token(CALENDAR_FILE)


def _fresh_skeleton() -> str:
    today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    return (
        f"---\ndomain: calendar\nlast_updated: \"{today}\"\nschema_version: \"1.0\"\n---\n\n"
        "# Calendar\n\n"
        "## Upcoming Events\n\n"
        "<!-- Events are appended here by calendar_writer.py -->\n\n"
        "## Past Events\n"
    )


def _update_last_updated(content: str, timestamp: str) -> str:
    return re.sub(
        r'(last_updated:\s*)["\']?[^"\'\n]*["\']?',
        f'last_updated: "{timestamp}"',
        content,
        count=1,
    )


def _load_link_key(link_key: bytes | None) -> bytes:
    if isinstance(link_key, bytes) and len(link_key) >= 16:
        return link_key
    if link_key is not None:
        raise ReconciliationError("calendar linkage key must contain at least 16 bytes")
    from catchup_core.crypto import KeyringKeyProvider, system_keyring
    provider = KeyringKeyProvider("artha-ledger-ids", backend=system_keyring(), create=False)
    return provider.key(provider.current_version())


def _mac(key: bytes, domain: bytes, value: str) -> str:
    return hmac.new(key, domain + b"\0" + value.encode("utf-8"), hashlib.sha256).hexdigest()


def _required_text(event: dict[str, Any], field: str) -> str:
    value = event.get(field)
    if not isinstance(value, str) or not value.strip():
        raise ReconciliationError(f"calendar occurrence requires {field}")
    return value.strip()


def _revision(event: dict[str, Any]) -> tuple[str, str]:
    delta = event.get("delta_position")
    if delta is not None and (type(delta) is not int or delta < 0):
        raise ReconciliationError("calendar delta position must be a nonnegative integer")
    if type(delta) is int:
        return "position", str(delta)
    updated = event.get("updated")
    if isinstance(updated, str) and updated.strip():
        parsed = datetime.fromisoformat(updated.strip().replace("Z", "+00:00"))
        if parsed.tzinfo is None:
            raise ReconciliationError("calendar revision requires an offset-aware time")
        return "time", updated.strip()
    version = _required_text(event, "version")
    try:
        parsed = datetime.fromisoformat(version.replace("Z", "+00:00"))
    except ValueError:
        return "opaque", version
    if parsed.tzinfo is None:
        raise ReconciliationError("calendar revision requires an offset-aware time")
    return "time", version


def _projection(event: dict[str, Any]) -> tuple[bool, str, str, bool, str]:
    title = str(event.get("title", event.get("summary", event.get("subject", "")))).strip()
    if not title:
        raise ReconciliationError("calendar occurrence requires a permitted title")
    start = _required_text(event, "start")
    end = _required_text(event, "end")
    all_day = bool(event.get("all_day", "T" not in start))
    if all_day:
        start_day, end_day = date.fromisoformat(start), date.fromisoformat(end)
        if end_day <= start_day:
            raise ReconciliationError("all-day occurrence end must be an exclusive later date")
    else:
        start_dt = datetime.fromisoformat(start.replace("Z", "+00:00"))
        end_dt = datetime.fromisoformat(end.replace("Z", "+00:00"))
        if start_dt.tzinfo is None or end_dt.tzinfo is None or end_dt <= start_dt:
            raise ReconciliationError("timed occurrence requires ordered offset-aware bounds")
    return bool(event.get("status") == "cancelled"), title, start, all_day, end


def _occurrence(event: dict[str, Any], key: bytes) -> _Occurrence:
    validate_record(event)
    source = _required_text(event, "source")
    account = _required_text(event, "account")
    calendar_id = _required_text(event, "calendar_id")
    provider_id = _required_text(event, "id")
    recurring = bool(event.get("recurring"))
    occurrence_id = event.get("occurrence_id")
    if event.get("status") == "cancelled" and not recurring and not occurrence_id:
        occurrence_id = provider_id
    if recurring and (not isinstance(occurrence_id, str) or not occurrence_id.strip()):
        raise ReconciliationError("recurring occurrence requires occurrence_id")
    if occurrence_id is not None and (not isinstance(occurrence_id, str) or not occurrence_id.strip()):
        raise ReconciliationError("calendar occurrence discriminator is invalid")
    discriminator = occurrence_id or provider_id
    series = event.get("recurring_event_id")
    if series is not None and (not isinstance(series, str) or not series.strip()):
        raise ReconciliationError("calendar recurring series identity is invalid")
    if recurring and not series:
        series = provider_id
    identity = json.dumps(
        [source, account, calendar_id, series or provider_id, discriminator],
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
    )
    reference = _mac(key, b"artha.calendar.reference.v1", identity)[:32]
    revision_kind, revision = _revision(event)
    if event.get("status") == "cancelled":
        content = {"cancelled": True, "reference": reference}
        return _Occurrence(
            reference, revision, revision_kind, True, "", "", "", False, source,
            _mac(key, b"artha.calendar.content.v1", json.dumps(content, sort_keys=True)),
        )
    _, title, start, all_day, end = _projection(event)
    content = dict(zip(_PROJECTION_FIELDS, (title, start, end, all_day, source)))
    return _Occurrence(
        reference, revision, revision_kind, False, title, start, end, all_day, source,
        _mac(key, b"artha.calendar.content.v1",
             json.dumps(content, sort_keys=True, separators=(",", ":"))),
    )


def _parse_meta(value: str) -> dict[str, str]:
    try:
        meta = json.loads(value)
    except ValueError as exc:
        raise ReconciliationError("managed calendar metadata is invalid") from exc
    required = {"ref", "revision", "revision_kind", "content_hmac"}
    if not isinstance(meta, dict) or set(meta) != required or not all(
        isinstance(meta.get(field), str) and meta[field] for field in required
    ):
        raise ReconciliationError("managed calendar metadata has an unknown shape")
    if not re.fullmatch(r"[a-f0-9]{32}", meta["ref"]):
        raise ReconciliationError("managed calendar reference is invalid")
    return meta


def _managed(content: str) -> list[_Managed]:
    if "artha-calendar:managed" in content and not _MANAGED_RE.search(content):
        raise ReconciliationError("calendar contains an unknown managed marker")
    found = [
        _Managed(match.start(), match.end(), match.group("block"), _parse_meta(match.group("meta")))
        for match in _MANAGED_RE.finditer(content)
    ]
    by_ref: dict[str, int] = {}
    for item in found:
        by_ref[item.meta["ref"]] = by_ref.get(item.meta["ref"], 0) + 1
    if any(count != 1 for count in by_ref.values()):
        raise ReconciliationError("calendar contains an occurrence identity collision")
    return found


def _tombstones(content: str) -> dict[str, dict[str, str]]:
    result: dict[str, dict[str, str]] = {}
    if "artha-calendar:cancelled" in content and not _CANCELLED_RE.search(content):
        raise ReconciliationError("calendar contains an unknown cancellation marker")
    for match in _CANCELLED_RE.finditer(content):
        meta = _parse_meta(match.group("meta"))
        if meta["ref"] in result:
            raise ReconciliationError("calendar contains a cancellation identity collision")
        result[meta["ref"]] = meta
    return result


def _meta(occurrence: _Occurrence, *, content_hmac: str | None = None) -> dict[str, str]:
    return {
        "ref": occurrence.reference,
        "revision": occurrence.revision,
        "revision_kind": occurrence.revision_kind,
        "content_hmac": content_hmac or occurrence.content_hmac,
    }


def _encoded(meta: dict[str, str]) -> str:
    return json.dumps(meta, sort_keys=True, separators=(",", ":"))


def _format_managed(occurrence: _Occurrence, annotations: list[str] | None = None) -> str:
    meta = _encoded(_meta(occurrence))
    lines = [
        f"<!-- artha-calendar:managed:v1 {meta} -->",
        "<!-- artha-calendar:generated:start -->",
        f"- **{occurrence.title}**",
        f"  - Date: {occurrence.start} → {occurrence.end}",
        f"  - Source: {occurrence.source}",
        "<!-- artha-calendar:generated:end -->",
    ]
    prefix = "\n".join(lines) + "\n"
    preserved = "".join(annotations or [])
    return prefix + preserved + "<!-- artha-calendar:end -->\n"


def _format_cancelled(occurrence: _Occurrence, annotations: list[str] | None = None) -> str:
    marker = (
        f"<!-- artha-calendar:cancelled:v1 {_encoded(_meta(occurrence))} -->\n"
        "<!-- artha-calendar:generated:start -->\n"
        "<!-- artha-calendar:generated:end -->\n"
    )
    return marker + "".join(annotations or []) + "<!-- artha-calendar:end -->\n"


def _annotations(block: str) -> list[str]:
    start_marker = "<!-- artha-calendar:generated:start -->"
    end_marker = "<!-- artha-calendar:generated:end -->"
    if start_marker in block and end_marker in block:
        start = block.index(start_marker) + len(start_marker)
        end = block.index(end_marker, start)
    elif block.startswith("<!-- artha-calendar:cancelled:"):
        # Cancelled blocks contain no provider-generated display fields.
        # Everything after metadata is owner-owned unless both delimiters exist.
        lines = block.splitlines(keepends=True)
        start = len(lines[0])
        end = start
    else:
        # r1 compatibility: only the exact three leading generated lines are owned.
        lines = block.splitlines(keepends=True)
        start = len("".join(lines[:1]))
        end = start + len("".join(lines[1:4]))
    untouched = (block[:start] + block[end:]).splitlines(keepends=True)
    return [
        line for line in untouched
        if not line.startswith((
            "<!-- artha-calendar:managed:",
            "<!-- artha-calendar:cancelled:",
            "<!-- artha-calendar:generated:",
            "<!-- artha-calendar:end -->",
        ))
    ]


def _compare(existing: dict[str, str], incoming: _Occurrence, *, cancelled: bool = False) -> str:
    if existing["revision_kind"] != incoming.revision_kind:
        return "conflict"
    if existing["revision"] == incoming.revision:
        if existing["content_hmac"] == incoming.content_hmac:
            return "same"
        if incoming.cancelled and not cancelled:
            return "newer"
        return "conflict"
    if incoming.revision_kind == "position":
        return "newer" if int(incoming.revision) > int(existing["revision"]) else "older"
    if incoming.revision_kind == "time":
        new = datetime.fromisoformat(incoming.revision.replace("Z", "+00:00"))
        old = datetime.fromisoformat(existing["revision"].replace("Z", "+00:00"))
        if new.tzinfo is None or old.tzinfo is None:
            return "conflict"
        return "newer" if new > old else "older"
    return "conflict"


def _legacy_overlap(content: str, occurrence: _Occurrence) -> bool:
    managed_ranges = [(match.start(), match.end()) for match in _MANAGED_RE.finditer(content)]
    pattern = re.compile(rf"(?m)^- \*\*{re.escape(occurrence.title)}\*\*.*\r?\n"
                         rf"(?:[^\n]*\r?\n)*?^\s+- Date: "
                         rf"{re.escape(occurrence.start)}(?: → .*)?\r?$")
    for match in pattern.finditer(content):
        if not any(start <= match.start() < end for start, end in managed_ranges):
            return True
    return False


def _insert(content: str, block: str) -> str:
    marker = "\n<!-- Events are appended here by calendar_writer.py -->\n"
    if marker in content:
        return content.replace(marker, marker + "\n" + block, 1)
    upcoming = "\n## Upcoming Events\n"
    if upcoming in content:
        at = content.index(upcoming) + len(upcoming)
        return content[:at] + "\n" + block + content[at:]
    past = "\n## Past Events"
    if past in content:
        return content.replace(past, "\n" + block + past, 1)
    return content + "\n## Upcoming Events\n\n" + block


def _default_scope_verifier(account: str, calendars: set[str], grant: str) -> bool:
    from google_auth import load_stored_token  # type: ignore[import]

    info = load_stored_token("gcal-oauth-token")
    if not isinstance(info, dict):
        return False
    current_account = info.get("account")
    current_calendars = info.get("calendar_ids")
    current_grant = info.get("grant_revision")
    return bool(
        isinstance(current_account, str)
        and current_account.strip().casefold() == account.casefold()
        and isinstance(current_calendars, list)
        and all(isinstance(item, str) and item.strip() for item in current_calendars)
        and calendars <= set(current_calendars)
        and isinstance(current_grant, str)
        and current_grant.strip() == grant
    )


def _verify_snapshot_scope(
    records: list[dict[str, Any]],
    verifier: Callable[[str, set[str], str], bool] | None,
) -> bool:
    accounts = {
        record["account"] for record in records
        if isinstance(record.get("account"), str) and record["account"].strip()
    }
    calendars = {
        record["calendar_id"] for record in records
        if isinstance(record.get("calendar_id"), str) and record["calendar_id"].strip()
    }
    grants = {
        record["grant_revision"] for record in records
        if isinstance(record.get("grant_revision"), str) and record["grant_revision"].strip()
    }
    if (
        len(accounts) != 1
        or len(grants) != 1
        or not calendars
        or len(records) != sum(
            bool(
                isinstance(record.get("account"), str)
                and record.get("account", "").strip()
                and isinstance(record.get("calendar_id"), str)
                and record.get("calendar_id", "").strip()
                and isinstance(record.get("grant_revision"), str)
                and record.get("grant_revision", "").strip()
            )
            for record in records
        )
    ):
        return False
    check = verifier or _default_scope_verifier
    try:
        return bool(check(next(iter(accounts)), calendars, next(iter(grants))))
    except Exception:
        return False


def reconcile_records(
    content: str,
    records: list[dict[str, Any]],
    key: bytes,
) -> tuple[str, int]:
    """Return reconciled bytes and degraded count; never mutate the supplied string."""
    degraded = 0
    result = content
    for raw in records:
        occurrence = _occurrence(raw, key)
        managed = _managed(result)
        current = next((item for item in managed if item.meta["ref"] == occurrence.reference), None)
        tombstone = _tombstones(result).get(occurrence.reference)
        if current is not None and tombstone is not None:
            raise ReconciliationError("calendar occurrence has managed and cancellation identities")

        if current is not None:
            order = _compare(current.meta, occurrence)
            if order == "conflict":
                raise ReconciliationError("calendar revision is equal or incomparable with different bytes")
            if order in {"same", "older"}:
                continue
            if occurrence.cancelled:
                result = result[:current.start] + _format_cancelled(
                    occurrence, _annotations(current.block)) + result[current.end:]
            else:
                block = _format_managed(occurrence, _annotations(current.block))
                result = result[:current.start] + block + result[current.end:]
            continue

        if tombstone is not None:
            order = _compare(tombstone, occurrence, cancelled=True)
            if order == "conflict":
                raise ReconciliationError("calendar cancellation revision is ambiguous")
            if order in {"same", "older"}:
                continue
            if occurrence.cancelled:
                marker = _format_cancelled(occurrence, _annotations(
                    next(
                        match.group("block")
                        for match in _CANCELLED_RE.finditer(result)
                        if _parse_meta(match.group("meta"))["ref"] == occurrence.reference
                    )
                ))
                for match in _CANCELLED_RE.finditer(result):
                    if _parse_meta(match.group("meta"))["ref"] == occurrence.reference:
                        result = result[:match.start()] + marker + result[match.end():]
                        break
                continue
            for match in _CANCELLED_RE.finditer(result):
                if _parse_meta(match.group("meta"))["ref"] == occurrence.reference:
                    result = result[:match.start()] + _format_managed(
                        occurrence, _annotations(match.group("block"))) + result[match.end():]
                    break
            continue

        if occurrence.cancelled:
            degraded += 1
            result = _insert(
                result,
                _format_cancelled(occurrence),
            )
            continue
        if _legacy_overlap(result, occurrence):
            degraded += 1
        result = _insert(result, _format_managed(occurrence))
    return result, degraded


def _snapshot_is_current(metadata: dict[str, Any], body: bytes) -> bool:
    from lib.connector_coverage import CoverageStore

    run_id = metadata.get("run_id")
    attempt = metadata.get("attempt")
    digest = metadata.get("jsonl_sha256")
    completed = metadata.get("connector_status")
    records = metadata.get("record_connectors")
    if (
        not isinstance(run_id, str)
        or not run_id
        or type(attempt) is not int
        or attempt < 1
        or not isinstance(digest, str)
        or not isinstance(completed, dict)
        or not isinstance(records, list)
        or len(body) != metadata.get("jsonl_size")
        or hashlib.sha256(body).hexdigest() != digest
    ):
        return False
    try:
        store = CoverageStore()
        if (
            store.require_consistent_run() != run_id
            or store.current_run_attempt() != attempt
        ):
            return False
        entries = store.load()["connectors"]
        required = {
            name
            for name, status in completed.items()
            if status in {"complete", "qualified"}
        }
        return bool(required) and all(
            isinstance(last := entries.get(name, {}).get("last_run"), dict)
            and last.get("run_id") == run_id
            and last.get("attempt") == attempt
            and last.get("descriptor_sha256") == digest
            and last.get("status") in {"complete", "degraded", "qualified"}
            and isinstance(last.get("scopes"), list)
            and bool(last["scopes"])
            and all(
                isinstance(scope, dict)
                and scope.get("status") == "complete"
                for scope in last["scopes"]
            )
            for name in required
        )
    except (OSError, TypeError, ValueError, AttributeError):
        return False


def _snapshot_run_superseded(path: Path) -> bool:
    from lib.connector_coverage import CoverageStore
    from lib.local_paths import local_dir_path, pipeline_snapshot_meta_path

    try:
        if path.resolve().parent != local_dir_path().resolve():
            return False
        with pipeline_snapshot_meta_path(path).open("rb") as stream:
            raw = stream.read(256 * 1024 + 1)
        if len(raw) > 256 * 1024:
            return False
        metadata = json.loads(raw)
        run_id = metadata.get("run_id") if isinstance(metadata, dict) else None
        return isinstance(run_id, str) and bool(run_id) and CoverageStore().require_consistent_run() != run_id
    except (OSError, TypeError, ValueError, AttributeError):
        return False


def _record_calendar_receipt(evidence: Any) -> int:
    intervals = evidence.metadata.get("destination_receipts", {}).get("snapshot", {}).get("intervals")
    if not intervals:
        return 0
    try:
        from lib.connector_coverage import CoverageStore
        CoverageStore().record_destination_receipt(
            "calendar_writer", evidence.metadata, snapshot_body=evidence.body,
        )
    except (OSError, ValueError, json.JSONDecodeError) as exc:
        print(f"[calendar_writer] REFUSED destination receipt: {exc}", file=sys.stderr)
        return 3
    return 0


def run(
    input_path: Path | None = None,
    dry_run: bool = False,
    verbose: bool = False,
    *,
    link_key: bytes | None = None,
    scope_verifier: Callable[[str, set[str], str], bool] | None = None,
    run_id: str | None = None,
    attempt: int | None = None,
) -> int:
    """Reconcile one descriptor-backed Pipeline snapshot."""
    try:
        return _run(
            input_path, dry_run, verbose,
            link_key=link_key, scope_verifier=scope_verifier,
            run_id=run_id, attempt=attempt,
        )
    except SessionBusy as exc:
        print(f"[calendar_writer] REFUSED: {exc}; {CALENDAR_FILE} was not changed", file=sys.stderr)
        return 3


def _run(
    input_path: Path | None = None,
    dry_run: bool = False,
    verbose: bool = False,
    *,
    link_key: bytes | None = None,
    scope_verifier: Callable[[str, set[str], str], bool] | None = None,
    run_id: str | None = None,
    attempt: int | None = None,
) -> int:
    global LAST_CALENDAR_HOLD
    LAST_CALENDAR_HOLD = None
    if (run_id is None) != (attempt is None):
        print("[calendar_writer] REFUSED: managed identity requires run ID and attempt", file=sys.stderr)
        return 3
    if attempt is not None and (type(attempt) is not int or attempt < 1):
        print("[calendar_writer] REFUSED: managed attempt is invalid", file=sys.stderr)
        return 3
    if input_path is None:
        LAST_CALENDAR_HOLD = "calendar_snapshot_unverified"
        print(
            "[calendar_writer] REFUSED: unchecked stdin or default input "
            "is not a verified Pipeline descriptor",
            file=sys.stderr,
        )
        return 1
    from lib.local_paths import (
        pipeline_snapshot_meta_path,
        pipeline_snapshot_was_refused,
        read_pipeline_snapshot_evidence,
    )
    snapshot_path = Path(input_path)
    if not pipeline_snapshot_meta_path(snapshot_path).exists():
        print(
            f"[calendar_writer] REFUSED: missing pipeline descriptor for "
            f"{snapshot_path}",
            file=sys.stderr,
        )
        return 3
    evidence = read_pipeline_snapshot_evidence(snapshot_path)
    if evidence is None or pipeline_snapshot_was_refused(snapshot_path):
        LAST_CALENDAR_HOLD = "calendar_snapshot_unverified"
        print(
            f"[calendar_writer] REFUSED: invalid pipeline snapshot or "
            f"descriptor {snapshot_path}",
            file=sys.stderr,
        )
        return 3 if _snapshot_run_superseded(snapshot_path) else 1
    records = list(evidence.records)
    if not _snapshot_is_current(evidence.metadata, evidence.body):
        print(
            "[calendar_writer] REFUSED: snapshot is not bound to the "
            "current authoritative run",
            file=sys.stderr,
        )
        return 3
    if run_id is not None and (
        run_id != evidence.metadata.get("run_id") or attempt != evidence.metadata.get("attempt")
    ):
        print("[calendar_writer] REFUSED: descriptor does not match managed identity", file=sys.stderr)
        return 3
    calendar_records = [record for record in records if _is_calendar_record(record)]
    if not calendar_records:
        calendar_names = {"google_calendar", "outlook_calendar"}
        statuses = evidence.metadata.get("connector_status")
        calendar_names &= set(statuses) if isinstance(statuses, dict) else set()
        if not calendar_names:
            print("[calendar_writer] No pipeline records in verified Pipeline output.", file=sys.stderr)
            return 0
        if calendar_names:
            try:
                from lib.connector_coverage import CoverageStore
                coverage = CoverageStore().load()["connectors"]
            except (OSError, TypeError, ValueError, AttributeError):
                return 3
            for name in calendar_names:
                last = coverage.get(name, {}).get("last_run")
                scopes = last.get("scopes", []) if isinstance(last, dict) else []
                listings = last.get("full_listings") if isinstance(last, dict) else None
                complete = (
                    isinstance(last, dict) and last.get("status") == "complete"
                    and isinstance(listings, dict) and bool(scopes)
                    and all(isinstance(scope, dict) and scope.get("status") == "complete"
                            and scope.get("change_complete") is not False
                            and isinstance(scope.get("scope"), str)
                            and scope["scope"].removeprefix("calendar:") in listings
                            and listings[scope["scope"].removeprefix("calendar:")] == [
                                last.get("window_start"), last.get("window_end")]
                            for scope in scopes)
                )
                if (
                    statuses.get(name) == "qualified"
                    or not complete
                    or (
                        isinstance(last, dict)
                        and any(
                            isinstance(scope, dict)
                            and scope.get("change_complete") is False
                            for scope in last.get("scopes", [])
                        )
                    )
                ):
                    print(
                        "[calendar_writer] HOLD: calendar occupancy proof is "
                        "not change-complete; no destination receipt recorded",
                        file=sys.stderr,
                    )
                    return 0
        print("[calendar_writer] No pipeline records in verified Pipeline output.", file=sys.stderr)
        if dry_run:
            return 0
        return _record_calendar_receipt(evidence)
    if not _verify_snapshot_scope(calendar_records, scope_verifier):
        LAST_CALENDAR_HOLD = "calendar_grant_unestablished"
        print(
            "[calendar_writer] HOLD calendar_grant_unestablished: calendar "
            "scope or grant is not established",
            file=sys.stderr,
        )
        return 1
    try:
        key = _load_link_key(link_key)
        content, expected_token = _read_calendar_versioned()
        reconciled, degraded = reconcile_records(content, calendar_records, key)
    except KeyUnavailableError as exc:
        print(f"[calendar_writer] ERROR: calendar reconciliation refused: {exc}", file=sys.stderr)
        return 1
    except (OSError, UnicodeError, TypeError, ValueError, ReconciliationError) as exc:
        print(f"[calendar_writer] ERROR: calendar reconciliation refused: {exc}", file=sys.stderr)
        return 3
    if reconciled == content:
        if not _verify_snapshot_scope(calendar_records, scope_verifier):
            LAST_CALENDAR_HOLD = "calendar_grant_unestablished"
            return 1
        print("[calendar_writer] No calendar occurrence changes.", file=sys.stderr)
        if dry_run or degraded:
            return 2 if degraded else 0
        return _record_calendar_receipt(evidence)
    reconciled = _update_last_updated(reconciled, datetime.now(timezone.utc).isoformat())
    if degraded:
        print(f"[calendar_writer] WARNING: {degraded} calendar disposition(s) are degraded", file=sys.stderr)
    if dry_run:
        if verbose:
            print(reconciled)
        print("[calendar_writer] Dry-run: no write performed.", file=sys.stderr)
        return 2 if degraded else 0
    if not _verify_snapshot_scope(calendar_records, scope_verifier):
        LAST_CALENDAR_HOLD = "calendar_grant_unestablished"
        print("[calendar_writer] ERROR: calendar scope or grant changed before commit", file=sys.stderr)
        return 1
    if not _snapshot_is_current(evidence.metadata, evidence.body):
        print("[calendar_writer] REFUSED: Pipeline evidence changed before commit", file=sys.stderr)
        return 3
    try:
        from lib.state_writer import managed_write_args
        result = _state_write(
            CALENDAR_FILE,
            reconciled,
            domain="calendar",
            source="calendar_writer",
            expected_token=expected_token,
            **managed_write_args("calendar_writer", run_id=run_id, attempt=attempt),
        )
        if not result.success:
            print("[calendar_writer] ERROR: state_writer.write() blocked the calendar write", file=sys.stderr)
            return 1
    except SessionBusy as exc:
        print(f"[calendar_writer] REFUSED: {exc}; {CALENDAR_FILE} was not changed", file=sys.stderr)
        return 3
    except (OSError, StateWriteConflict, RuntimeError) as exc:
        print(f"[calendar_writer] ERROR writing {CALENDAR_FILE}: {exc}", file=sys.stderr)
        return 1
    if degraded:
        # Degraded dispositions are not an applied destination: no receipt.
        print(f"[calendar_writer] Reconciled {len(calendar_records)} calendar record(s) with degraded dispositions; no receipt recorded.", file=sys.stderr)
        return 2
    receipt = _record_calendar_receipt(evidence)
    if receipt != 0:
        return receipt
    print(f"[calendar_writer] Reconciled {len(calendar_records)} calendar record(s).", file=sys.stderr)
    return 0


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(
        prog="calendar_writer.py",
        description="Persist pipeline calendar events to state/calendar.md",
    )
    p.add_argument(
        "--input", "-i",
        metavar="JSONL",
        help="Path to pipeline JSONL file (default: reads stdin or ~/.artha-local/pipeline_output.jsonl)",
    )
    p.add_argument("--dry-run", action="store_true", help="Show what would be written")
    p.add_argument("--verbose", "-v", action="store_true")
    p.add_argument("--run-id")
    p.add_argument("--attempt", type=int)
    args = p.parse_args(argv)

    input_path = Path(args.input) if args.input else None
    result = run(input_path=input_path, dry_run=args.dry_run, verbose=args.verbose,
                 run_id=args.run_id, attempt=args.attempt)
    if result == 1 and LAST_CALENDAR_HOLD in {"calendar_snapshot_unverified", "calendar_grant_unestablished"}:
        if input_path is not None and input_path.exists():
            from lib.connector_coverage import CoverageStore
            from lib.local_paths import local_dir_path
            try:
                if (input_path.resolve().parent == local_dir_path().resolve()
                        and CoverageStore().current_run_id() is not None):
                    return 3
            except (OSError, ValueError):
                return 1
    return result


if __name__ == "__main__":
    sys.exit(main())
