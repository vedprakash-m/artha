"""Validate agent-collected data for journaled ``work reflect --ingest``."""
from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from lib.local_paths import work_cache_dir
from pii_guard import filter_text
from work.scoring import _DEFAULT_IMPORTANCE, _DEFAULT_URGENCY, _DEFAULT_VISIBILITY

SCHEMA_VERSION = 1
SCHEMA_VERSION_V2 = 2
HORIZONS = ("daily", "weekly", "monthly", "quarterly")
SOURCES = ("Q1", "Q2", "Q3", "Q4", "Q5", "Q6")
SOURCE_STATUSES = ("ok", "empty", "unavailable")
EVIDENCE_TIERS = ("signaled", "live", "user-confirmed")
MAX_TITLE = 300
MAX_INPUT_BYTES = 1024 * 1024
MAX_ITEMS = 250
MAX_NOTE_BYTES = 2 * 1024
MAX_REFERENCE_BYTES = 512
LIVE_SOURCES = ("Q3",)
APPROVED_SOURCE_SCOPES = {
    "Q1": ("reflect.Q1.read",),
    "Q2": ("reflect.Q2.read",),
    "Q3": ("reflect.Q3.read",),
    "Q4": ("reflect.Q4.read",),
    "Q5": ("reflect.Q5.read",),
    "Q6": ("reflect.Q6.read",),
}

_INJECTION = re.compile(
    r"ignore (all |any )?(previous|prior|above) (instructions|rules)"
    r"|disregard (the |all )?(previous|prior|above|system)"
    r"|(system|developer) prompt|you are now\b|new instructions:"
    r"|<\s*/?\s*(system|instructions?)\s*>",
    re.IGNORECASE,
)


class IngestError(ValueError):
    def __init__(self, errors: list[str]) -> None:
        super().__init__("; ".join(errors))
        self.errors = errors


@dataclass
class IngestData:
    horizon: str
    window_start: str
    window_end: str
    sources: dict[str, dict[str, Any]]
    items: list[dict[str, Any]]
    notes: list[str] = field(default_factory=list)
    raw_bytes: bytes | None = field(default=None, repr=False, compare=False)
    schema_version: int = SCHEMA_VERSION
    work_timezone: str | None = None
    historical_publish: bool = False
    pending_items: list[dict[str, Any]] = field(default_factory=list, repr=False)
    evidence_bytes: dict[str, bytes] = field(default_factory=dict, repr=False, compare=False)
    evidence_paths: list[Path] = field(default_factory=list, repr=False, compare=False)

    @property
    def advance_close(self) -> bool:
        """Advance only when an admissible Q1/Q2 source covers the close."""
        primary = (self.sources[q] for q in ("Q1", "Q2"))
        return any(
            source["status"] == "ok"
            and (self.schema_version != SCHEMA_VERSION_V2 or source["complete"])
            for source in primary
        )

    @property
    def low_confidence(self) -> bool:
        return any(
            source["status"] == "unavailable"
            or (self.schema_version == SCHEMA_VERSION_V2 and not source["complete"])
            for source in self.sources.values()
        )


def ingest_dir() -> Path:
    return work_cache_dir().parent / "ingest"


def _parse_ts(value: Any) -> datetime | None:
    try:
        parsed = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
        if parsed.tzinfo is None or parsed.utcoffset() is None:
            return None
        return parsed
    except (TypeError, ValueError):
        return None


def _json_object(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    value: dict[str, Any] = {}
    for key, item in pairs:
        if key in value:
            raise IngestError([f"duplicate key: {key}"])
        value[key] = item
    return value


def _load_json(raw_bytes: bytes) -> Any:
    try:
        return json.loads(raw_bytes.decode("utf-8"), object_pairs_hook=_json_object)
    except IngestError:
        raise
    except (UnicodeDecodeError, ValueError) as exc:
        raise IngestError([f"input is not valid JSON: {exc}"]) from None


def _parse_v1(raw: dict[str, Any], raw_bytes: bytes) -> IngestData:
    errors: list[str] = []
    if raw.get("schema_version") != SCHEMA_VERSION:
        errors.append(f"schema_version must be {SCHEMA_VERSION} or {SCHEMA_VERSION_V2}")
    horizon = raw.get("horizon")
    if horizon not in HORIZONS:
        errors.append(f"horizon must be one of {', '.join(HORIZONS)}")
    start, end = _parse_ts(raw.get("window_start")), _parse_ts(raw.get("window_end"))
    if start is None or end is None or start >= end:
        errors.append("window_start/window_end must be ISO timestamps with start before end")
    sources = raw.get("sources")
    if not isinstance(sources, dict):
        sources = {}
    for q in SOURCES:
        entry = sources.get(q)
        if not isinstance(entry, dict) or entry.get("status") not in SOURCE_STATUSES:
            errors.append(f"sources.{q} must be present with status in {', '.join(SOURCE_STATUSES)}")
    items_in = raw.get("items")
    if not isinstance(items_in, list):
        errors.append("items must be a list")
        items_in = []
    items: list[dict[str, Any]] = []
    notes: list[str] = []
    seen: set[str] = set()
    for i, item in enumerate(items_in):
        tag = f"items[{i}]"
        if not isinstance(item, dict):
            errors.append(f"{tag} must be an object")
            continue
        title = item.get("title")
        problems: list[str] = []
        if not isinstance(title, str) or not title.strip():
            problems.append("title is required")
        elif "\n" in title or "\r" in title:
            problems.append("title must be one line")
        elif len(title) > MAX_TITLE:
            problems.append(f"title exceeds {MAX_TITLE} characters")
        for key, vocab in (
            ("urgency", _DEFAULT_URGENCY),
            ("importance", _DEFAULT_IMPORTANCE),
            ("visibility", _DEFAULT_VISIBILITY),
        ):
            if item.get(key) not in vocab:
                problems.append(f"{key} must be one of {', '.join(vocab)}")
        if item.get("source") not in SOURCES:
            problems.append("source must be Q1-Q6")
        if item.get("evidence") not in EVIDENCE_TIERS:
            problems.append(f"evidence must be one of {', '.join(EVIDENCE_TIERS)}")
        if problems:
            errors.extend(f"{tag}: {problem}" for problem in problems)
            continue
        key = title.strip().casefold()
        if key in seen:
            errors.append(f"{tag}: duplicate title")
            continue
        seen.add(key)
        if _INJECTION.search(title):
            notes.append(f"injection-scan-blocked: {tag} dropped")
            continue
        clean = dict(item, title=filter_text(title.strip())[0])
        if clean["source"] not in LIVE_SOURCES and clean["evidence"] == "live":
            clean["evidence"] = "signaled"
        items.append(clean)
    if errors:
        raise IngestError(errors)
    return IngestData(
        horizon, str(raw["window_start"]), str(raw["window_end"]), sources, items,
        notes, raw_bytes, SCHEMA_VERSION,
    )


def _unknown_fields(
    value: dict[str, Any],
    allowed: set[str],
    prefix: str,
    errors: list[str],
) -> None:
    for key in sorted(set(value) - allowed):
        errors.append(f"{prefix}unknown field: {key}")


def _safe_reference(value: Any) -> bool:
    if not isinstance(value, str) or not value or len(value.encode("utf-8")) > MAX_REFERENCE_BYTES:
        return False
    return bool(re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._:@-]*", value)) and ".." not in value


def _aware_ts(value: Any, name: str, errors: list[str]) -> datetime | None:
    parsed = _parse_ts(value)
    if parsed is None:
        errors.append(f"{name} must be an ISO timestamp with an explicit offset")
    return parsed


def _period_for(horizon: str, occurred: datetime, work_timezone: str) -> str:
    local = occurred.astimezone(ZoneInfo(work_timezone))
    if horizon == "daily":
        return local.strftime("%Y-%m-%d")
    if horizon == "weekly":
        year, week, _ = local.isocalendar()
        return f"{year}-W{week:02d}"
    if horizon == "monthly":
        return local.strftime("%Y-%m")
    quarter = (local.month - 1) // 3 + 1
    return f"{local.year}-Q{quarter}"


def _parse_v2(raw: dict[str, Any], raw_bytes: bytes) -> IngestData:
    errors: list[str] = []
    _unknown_fields(raw, {
        "schema_version", "horizon", "window_start", "window_end", "work_timezone",
        "sources", "items", "historical_publish",
    }, "", errors)
    horizon = raw.get("horizon")
    if horizon not in HORIZONS:
        errors.append(f"horizon must be one of {', '.join(HORIZONS)}")
    start = _aware_ts(raw.get("window_start"), "window_start", errors)
    end = _aware_ts(raw.get("window_end"), "window_end", errors)
    if start is not None and end is not None and start >= end:
        errors.append("window_start/window_end must have start before end")
    now = datetime.now(timezone.utc)
    if end is not None and end.astimezone(timezone.utc) > now:
        errors.append("window_end must not be in the future")
    work_timezone = raw.get("work_timezone")
    zone_valid = False
    if not isinstance(work_timezone, str) or not work_timezone:
        errors.append("work_timezone must be an explicit IANA time zone")
    else:
        try:
            ZoneInfo(work_timezone)
            zone_valid = True
        except ZoneInfoNotFoundError:
            errors.append("work_timezone must be an explicit IANA time zone")
    historical_publish = raw.get("historical_publish", False)
    if not isinstance(historical_publish, bool):
        errors.append("historical_publish must be a boolean")
        historical_publish = False

    sources_in = raw.get("sources")
    if not isinstance(sources_in, dict):
        errors.append("sources must be an object")
        sources_in = {}
    unknown_sources = sorted(set(sources_in) - set(SOURCES))
    if unknown_sources:
        errors.append("sources contains unknown provider: " + ", ".join(unknown_sources))
    source_fields = {
        "status", "note", "provider_class", "requested_start", "requested_end",
        "observed_start", "observed_end", "complete", "pagination_complete",
        "rejection_count", "required_scopes", "granted_scopes", "evidence_ref",
    }
    sources: dict[str, dict[str, Any]] = {}
    source_bounds: dict[str, tuple[datetime | None, datetime | None]] = {}
    for q in SOURCES:
        tag = f"sources.{q}"
        entry = sources_in.get(q)
        if not isinstance(entry, dict):
            errors.append(f"{tag} must be present as an object")
            continue
        _unknown_fields(entry, source_fields, f"{tag}.", errors)
        status = entry.get("status")
        if status not in SOURCE_STATUSES:
            errors.append(f"{tag}.status must be one of {', '.join(SOURCE_STATUSES)}")
        note = entry.get("note")
        if not isinstance(note, str) or len(note.encode("utf-8")) > MAX_NOTE_BYTES:
            errors.append(f"{tag}.note must be a string of at most {MAX_NOTE_BYTES} bytes")
        if not isinstance(entry.get("provider_class"), str) or not entry["provider_class"]:
            errors.append(f"{tag}.provider_class is required")
        requested_start = _aware_ts(entry.get("requested_start"), f"{tag}.requested_start", errors)
        requested_end = _aware_ts(entry.get("requested_end"), f"{tag}.requested_end", errors)
        observed_start = (
            _aware_ts(entry["observed_start"], f"{tag}.observed_start", errors)
            if entry.get("observed_start") is not None else None
        )
        observed_end = (
            _aware_ts(entry["observed_end"], f"{tag}.observed_end", errors)
            if entry.get("observed_end") is not None else None
        )
        if requested_start is not None and requested_end is not None:
            if requested_start >= requested_end:
                errors.append(f"{tag} requested interval must have start before end")
            if end is not None and requested_end != end:
                errors.append(f"{tag}.requested_end must match window_end")
        if (observed_start is None) != (observed_end is None):
            errors.append(f"{tag} observed endpoints must both be null or timestamps")
        if observed_start is not None and observed_end is not None:
            if observed_start >= observed_end:
                errors.append(f"{tag} observed interval must have start before end")
            if (
                requested_start is not None and requested_end is not None
                and (observed_start < requested_start or observed_end > requested_end)
            ):
                errors.append(f"{tag} observed bounds are outside requested bounds")
        if status == "ok" and (observed_start is None or observed_end is None):
            errors.append(f"{tag} status ok requires observed bounds")

        complete = False
        evidence_ref = entry.get("evidence_ref")
        if evidence_ref is not None and not _safe_reference(evidence_ref):
            errors.append(f"{tag}.evidence_ref must be an opaque reference")
        clean_source = {
            "status": status,
            "note": note,
            "provider_class": entry.get("provider_class"),
            "requested_start": entry.get("requested_start"),
            "requested_end": entry.get("requested_end"),
            "observed_start": entry.get("observed_start"),
            "observed_end": entry.get("observed_end"),
            "complete": complete,
            "pagination_complete": False,
            "rejection_count": None,
            "required_scopes": list(APPROVED_SOURCE_SCOPES[q]),
            "granted_scopes": [],
        }
        if evidence_ref is not None:
            clean_source["evidence_ref"] = evidence_ref
        sources[q] = clean_source
        source_bounds[q] = (observed_start, observed_end)

    items_in = raw.get("items")
    if not isinstance(items_in, list):
        errors.append("items must be a list")
        items_in = []
    if len(items_in) > MAX_ITEMS:
        errors.append(f"items must contain at most {MAX_ITEMS} entries")
    item_fields = {
        "title", "urgency", "importance", "visibility", "source", "evidence",
        "source_ref", "evidence_ref", "occurred_at", "observed_at", "attribution",
        "transition", "transition_at", "owner_confirmation",
    }
    items: list[dict[str, Any]] = []
    pending_items: list[dict[str, Any]] = []
    notes: list[str] = []
    seen_titles: set[str] = set()
    seen_events: set[tuple[str, str, str]] = set()
    for i, item in enumerate(items_in):
        tag = f"items[{i}]"
        if not isinstance(item, dict):
            errors.append(f"{tag} must be an object")
            continue
        _unknown_fields(item, item_fields, f"{tag}.", errors)
        problems: list[str] = []
        title = item.get("title")
        if not isinstance(title, str) or not title.strip():
            problems.append("title is required")
        elif "\n" in title or "\r" in title:
            problems.append("title must be one line")
        elif len(title) > MAX_TITLE:
            problems.append(f"title exceeds {MAX_TITLE} characters")
        for key, vocab in (
            ("urgency", _DEFAULT_URGENCY),
            ("importance", _DEFAULT_IMPORTANCE),
            ("visibility", _DEFAULT_VISIBILITY),
        ):
            if item.get(key) not in vocab:
                problems.append(f"{key} must be one of {', '.join(vocab)}")
        source = item.get("source")
        if not isinstance(source, str) or source not in SOURCES:
            problems.append("source must be Q1-Q6")
        evidence = item.get("evidence")
        if evidence not in EVIDENCE_TIERS:
            problems.append(f"evidence must be one of {', '.join(EVIDENCE_TIERS)}")
        if not _safe_reference(item.get("source_ref")):
            problems.append("source_ref must be an opaque reference of at most 512 bytes")
        if not _safe_reference(item.get("evidence_ref")):
            problems.append("evidence_ref must be an opaque reference of at most 512 bytes")
        if item.get("attribution") != "owner":
            problems.append("attribution must be owner")
        occurred = _aware_ts(item.get("occurred_at"), f"{tag}.occurred_at", errors)
        observed = _aware_ts(item.get("observed_at"), f"{tag}.observed_at", errors)
        if observed is not None and observed.astimezone(timezone.utc) > now:
            problems.append("observed_at must not be in the future")
        lower, upper = (
            source_bounds.get(source, (None, None))
            if isinstance(source, str) else (None, None)
        )
        if occurred is not None and (
            lower is None or upper is None or occurred <= lower or occurred > upper
        ):
            problems.append("occurred_at must lie in the source's verified bounds")
        if occurred is not None and observed is not None and observed < occurred:
            problems.append("observed_at must not precede occurred_at")
        if not isinstance(source, str) or sources.get(source, {}).get("status") != "ok":
            problems.append("source cannot support item unless status is ok")
        if evidence == "live" and source != "Q3":
            problems.append("only Q3 may provide live evidence")
        if evidence == "user-confirmed":
            confirmation = item.get("owner_confirmation")
            if not isinstance(confirmation, dict) or set(confirmation) != {
                "actor", "confirmed_at", "evidence_ref",
            }:
                problems.append("user-confirmed evidence requires owner_confirmation")
            else:
                confirmed_at = _aware_ts(
                    confirmation.get("confirmed_at"),
                    f"{tag}.owner_confirmation.confirmed_at",
                    errors,
                )
                if (
                    confirmation.get("actor") != "owner"
                    or not _safe_reference(confirmation.get("evidence_ref"))
                    or (confirmed_at is not None and confirmed_at.astimezone(timezone.utc) > now)
                ):
                    problems.append("owner_confirmation must be a current owner record")
        transition = item.get("transition")
        transition_at = item.get("transition_at")
        if transition is not None or transition_at is not None:
            if source != "Q3" or transition != "completed":
                problems.append("only Q3 completed transitions are supported")
            parsed_transition = _aware_ts(transition_at, f"{tag}.transition_at", errors)
            if parsed_transition is None or parsed_transition != occurred:
                problems.append("transition_at must equal occurred_at")
        if problems or occurred is None or observed is None:
            errors.extend(f"{tag}: {problem}" for problem in problems)
            continue
        title_key = title.strip().casefold()
        if title_key in seen_titles:
            errors.append(f"{tag}: duplicate title")
            continue
        event_key = (source, item["source_ref"], item["attribution"])
        if event_key in seen_events:
            errors.append(f"{tag}: duplicate source event and contribution")
            continue
        seen_titles.add(title_key)
        seen_events.add(event_key)
        if _INJECTION.search(title):
            notes.append(f"injection-scan-blocked: {tag} dropped")
            continue
        clean = dict(item, title=filter_text(title.strip())[0])
        is_backfill = start is not None and occurred <= start
        clean["period"] = "backfill" if is_backfill else "current"
        if zone_valid:
            clean["original_period"] = _period_for(horizon, occurred, work_timezone)
        if clean["source"] == "Q3" and clean["evidence"] == "live":
            clean["_live_requested"] = True
            clean["evidence"] = "signaled"
        pending_items.append(clean)
        notes.append(
            f"attribution-not-proven: {clean['source_ref']} routed to review",
        )
    if errors:
        raise IngestError(errors)
    return IngestData(
        horizon=horizon,
        window_start=str(raw["window_start"]),
        window_end=str(raw["window_end"]),
        sources=sources,
        items=items,
        notes=notes,
        raw_bytes=raw_bytes,
        schema_version=SCHEMA_VERSION_V2,
        work_timezone=work_timezone,
        historical_publish=historical_publish,
        pending_items=pending_items,
    )


def parse_bytes(raw_bytes: bytes) -> IngestData:
    """Return validated v1 or v2 UTF-8 JSON bytes."""
    if len(raw_bytes) > MAX_INPUT_BYTES:
        raise IngestError(["input exceeds the 1 MiB plus sentinel limit"])
    raw = _load_json(raw_bytes)
    if not isinstance(raw, dict):
        raise IngestError(["input is not valid JSON object"])
    if raw.get("schema_version") == SCHEMA_VERSION_V2:
        return _parse_v2(raw, raw_bytes)
    return _parse_v1(raw, raw_bytes)


def _same_endpoint(actual: Any, expected: str) -> bool:
    left = _parse_ts(actual)
    right = _parse_ts(expected)
    return left is not None and right is not None and left == right


def attach_evidence(
    data: IngestData,
    evidence_reader: Any,
    directory: Path,
) -> IngestData:
    """Attach only independently recorded completeness and attribution proof."""
    if data.schema_version != SCHEMA_VERSION_V2:
        return data
    records: dict[str, dict[str, Any]] = {}
    evidence_paths: list[Path] = []
    evidence_bytes: dict[str, bytes] = {}
    for q, source in data.sources.items():
        reference = source.get("evidence_ref")
        if reference is None:
            continue
        path = directory / f"{reference}.json"
        try:
            raw = evidence_reader(path)
            if raw is None:
                continue
            record = _load_json(raw)
        except (IngestError, OSError, TypeError):
            continue
        if not isinstance(record, dict):
            continue
        evidence_paths.append(path)
        evidence_bytes[str(path)] = raw
        records[q] = record

    for q, source in data.sources.items():
        record = records.get(q)
        if record is None:
            continue
        required = list(APPROVED_SOURCE_SCOPES[q])
        granted = record.get("granted_scopes")
        complete = (
            record.get("schema_version") == 1
            and record.get("source") == q
            and _same_endpoint(record.get("requested_start"), source["requested_start"])
            and _same_endpoint(record.get("requested_end"), source["requested_end"])
            and _same_endpoint(record.get("observed_start"), source["observed_start"])
            and _same_endpoint(record.get("observed_end"), source["observed_end"])
            and record.get("pagination_complete") is True
            and record.get("rejection_count") == 0
            and isinstance(granted, list)
            and set(required).issubset(granted)
            and source["status"] in {"ok", "empty"}
        )
        if complete:
            source.update(
                complete=True,
                pagination_complete=True,
                rejection_count=0,
                granted_scopes=list(granted),
            )

    proven: list[dict[str, Any]] = []
    for item in data.pending_items:
        record = records.get(item["source"], {})
        attribution = record.get("attributions")
        proof = None
        if isinstance(attribution, list):
            proof = next((
                candidate for candidate in attribution
                if isinstance(candidate, dict)
                and candidate.get("source_ref") == item["source_ref"]
                and candidate.get("evidence_ref") == item["evidence_ref"]
                and candidate.get("attribution") == "owner"
                and candidate.get("occurred_at") == item["occurred_at"]
            ), None)
        owner_confirmed = item.get("owner_confirmation")
        if isinstance(owner_confirmed, dict):
            owner_confirmed = (
                proof is not None
                and proof.get("owner_confirmed") is True
                and proof.get("confirmed_at") == owner_confirmed.get("confirmed_at")
                and proof.get("confirmation_ref") == owner_confirmed.get("evidence_ref")
            )
        else:
            owner_confirmed = False
        attributable = proof is not None and bool(
            proof.get("actor") or owner_confirmed,
        )
        if item.get("transition") == "completed":
            transition_attributable = bool(
                proof is not None
                and proof.get("actor")
                and proof.get("transition") == "completed"
                and proof.get("transition_at") == item["transition_at"]
                and proof.get("history_ref")
            )
            if not transition_attributable:
                data.sources["Q3"]["complete"] = False
            attributable = attributable and transition_attributable
        if item.get("evidence") == "user-confirmed":
            attributable = bool(attributable and owner_confirmed)
        if (
            item.get("source") == "Q3"
            and (item.pop("_live_requested", False) or item.get("evidence") == "live")
        ):
            fetched_at = _parse_ts(record.get("fetched_at"))
            start = _parse_ts(data.window_start)
            end = _parse_ts(data.window_end)
            provider = str(
                record.get("provider") or record.get("provider_class") or ""
            ).casefold()
            fresh_rest = bool(
                provider in {"rest", "ado-rest", "ado_rest"}
                and fetched_at is not None
                and start is not None
                and end is not None
                and start < fetched_at <= end
                and fetched_at >= _parse_ts(item["occurred_at"])
            )
            item["evidence"] = "live" if fresh_rest else "signaled"
        item.pop("_live_requested", None)
        if attributable:
            proven.append(item)

    data.items = proven
    data.pending_items = []
    data.evidence_bytes = evidence_bytes
    data.evidence_paths = evidence_paths
    for q, source in data.sources.items():
        if not source["complete"]:
            source["status"] = "incomplete"
    return data


def load_and_validate(path: Path) -> IngestData:
    path = Path(path)
    if not path.resolve().is_relative_to(ingest_dir().resolve()):
        raise IngestError([f"input must be inside the ingest directory {ingest_dir()}"])
    try:
        raw_bytes = path.read_bytes()
    except OSError as exc:
        raise IngestError([f"input is not valid JSON: {exc}"]) from None
    data = parse_bytes(raw_bytes)
    return attach_evidence(data, lambda candidate: candidate.read_bytes()
                           if candidate.exists() else None, path.parent)
