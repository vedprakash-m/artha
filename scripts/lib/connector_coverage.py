"""
scripts/lib/connector_coverage.py — per-run connector coverage (WP-02)
=======================================================================
A Connector run is *complete* only when its records were fetched, decoded and
validated; "returned something" is not enough (re-artha §6.7, §6.13, RA-16).

Status table (§6.13)
--------------------
=============================================  ==========================
condition                                       status
=============================================  ==========================
complete, valid, empty result                   ``complete`` (quiet allowed)
rejected record, failed/truncated scope         ``degraded``
unavailable source (auth, network, provider)    ``unavailable``
zero records where history usually has data     ``anomaly`` (disclose)
=============================================  ==========================

Only ``complete`` permits a scoped quiet claim.  The module and its installation
fence use only stdlib dependencies, without pulling in the pipeline.
Handlers report per-scope outcomes with :func:`report_scope`; outside a tracked
run that call is a no-op, so handlers stay usable stand-alone.
"""
from __future__ import annotations

import contextvars
import hashlib
import hmac
import json
import math
import os
import re
import secrets
import stat
import tempfile
import threading
import time
from contextlib import contextmanager
from dataclasses import asdict, dataclass, field, replace
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable, Iterable, Iterator, Mapping

from catchup_core.session_lock import SessionBusy, publication_fence

HISTORY_LIMIT = 10
ANOMALY_WINDOW = 5
ANOMALY_MIN_NONZERO = 3
CHRONIC_GAP_DAYS = 3          # re-artha §12.3 default; owner may override
MAX_REASONS = 5
_MISSING_RUN_ID = object()


def _position_time(value) -> datetime | None:
    if isinstance(value, datetime):
        parsed = value
    elif isinstance(value, str):
        try:
            parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
        except ValueError:
            return None
    else:
        return None
    return parsed.astimezone(timezone.utc) if parsed.tzinfo is not None else None


def _position_text(value: datetime) -> str:
    return value.isoformat(timespec="seconds").replace("+00:00", "Z")


def _history_rows(history) -> list:
    if isinstance(history, Mapping):
        history = history.get("rows", history.get("runs", ()))
    return list(history) if isinstance(history, (list, tuple)) else []


def _completed_rows(history) -> list:
    return [row for row in _history_rows(history) if isinstance(row, Mapping)
            and row.get("status") == "completed"]


def latest_completed(history):
    rows = _completed_rows(history)
    return rows[-1] if rows else None


def shared_history() -> list:
    from health_check_writer import CATCH_UP_RUNS_FILE, _load_catch_up_runs
    return _load_catch_up_runs(CATCH_UP_RUNS_FILE)


_UNREADABLE = object()


def read_history(path):
    """History for passive views, without import side effects. None means there is no shared history."""
    try:
        os.stat(path)
    except FileNotFoundError:
        return None
    except OSError:
        return _UNREADABLE
    try:
        import yaml
        data = yaml.safe_load(Path(path).read_text(encoding="utf-8"))
    except Exception:
        return _UNREADABLE
    if isinstance(data, Mapping):
        data = data.get("rows", data.get("runs"))
    return [] if data is None else data if isinstance(data, list) else _UNREADABLE


SKIPPED_STATUSES = {"disabled": "disabled", "held": "held", "platform_skipped": "other platform"}
_READ_STATUSES = frozenset({"complete", "complete_with_held"})
_ROW_STATUSES = _READ_STATUSES | {"failed", "capped", "refused", "unavailable"} | set(SKIPPED_STATUSES)
_LEGACY_NOTE = "outcomes were not recorded by that version"


def skipped_text(statuses: Mapping) -> str:
    groups = []
    for status, label in SKIPPED_STATUSES.items():
        names = sorted(name for name, value in statuses.items() if value == status)
        if names:
            groups.append(f"{label} {', '.join(names)}")
    return "skipped: " + "; ".join(groups) if groups else ""


def _fetched_in(row, name) -> datetime | None:
    """The row's own fetch end, if this Catch-up read the Connector and moved its position to it.

    Only rows written before ``results`` existed are judged by position alone.
    """
    if "results" in row:
        results = row["results"]
        status = results.get(name) if isinstance(results, Mapping) else None
        if not isinstance(status, str) or status not in _READ_STATUSES:
            return None
    return _moved_to_end(row, name)


def _moved_to_end(row, name) -> datetime | None:
    positions = row.get("fetched_through")
    end = _position_time(row.get("timestamp"))
    position = _position_time(positions.get(name)) if isinstance(positions, Mapping) else None
    if end is None or position is None:
        return None
    return position if position == end.replace(microsecond=0) else None


def recorded_catch_up(history, last_catch_up=None) -> dict | None:
    """Per-source result of the latest completed Catch-up in the shared history.

    None means there is no shared history and no recorded Catch-up. ``unknown`` says why the latest row cannot be used;
    no earlier row or local ledger stands in for it.
    """
    def unknown(reason, at=None):
        return {"at": at, "unknown": reason}
    if history is None:
        if _position_time(last_catch_up) is not None:
            return unknown("the shared Catch-up history is missing")
        return None
    if history is _UNREADABLE:
        return unknown("the shared Catch-up history is unreadable")
    rows = _completed_rows(history)
    if not rows:
        return unknown("the shared history has no completed Catch-up")
    latest = rows[-1]
    at = _position_time(latest.get("timestamp"))
    newer = _position_time(last_catch_up)
    if at is not None and newer is not None and newer > at:
        return unknown("the latest Catch-up has no row in the shared history")
    positions = latest.get("fetched_through")
    legacy = "results" not in latest
    results = latest.get("results")
    if legacy and isinstance(positions, Mapping):
        results = dict.fromkeys(positions)
    if (at is None or not isinstance(positions, Mapping) or not isinstance(results, Mapping)
            or not all(isinstance(name, str) for name in results)
            or not legacy and not all(isinstance(value, str) and value in _ROW_STATUSES
                                      for value in results.values())):
        return unknown("the latest row in the shared history is unusable", at)
    sources, skipped, behind = {}, {}, {}
    for name, status in sorted(results.items()):
        if status in SKIPPED_STATUSES:
            skipped[name] = status
            continue
        if status in _READ_STATUSES and _fetched_in(latest, name) is None:
            status = "incomplete"
        last = max(filter(None, (_fetched_in(row, name) for row in rows)), default=None)
        sources[name] = (status, last)
        behind[name] = _position_time(positions.get(name))
    complete = latest.get("coverage_complete") is True and not any(
        status == "incomplete" for status, _ in sources.values())
    attempted = latest.get("attempted_since")
    attempted = {name: _position_time(value) for name, value in attempted.items()} \
        if isinstance(attempted, Mapping) else {}
    return {"at": at, "unknown": None, "legacy": legacy, "complete": complete,
            "sources": sources, "skipped": skipped, "behind": behind, "attempted": attempted}


def _age_text(moment: datetime, now: str | None) -> str:
    current = _position_time(now) if now else datetime.now(timezone.utc)
    hours = max(0.0, (current - moment).total_seconds() / 3600)
    return "under 1h ago" if hours < 1 else (f"{int(hours)}h ago" if hours < 48 else f"{int(hours // 24)} days ago")


def recorded_gaps(record: Mapping, now: str | None = None) -> list[str]:
    """What gets no all-clear, most important first. Skipped Connectors are named separately."""
    if record["unknown"]:
        return [f"unknown — {record['unknown']}"]
    gaps = [_LEGACY_NOTE] if record["legacy"] else []
    for name, (status, last) in record["sources"].items():
        seen = f"last fetched {_age_text(last, now)}" if last else None
        if record["legacy"]:
            if record["behind"][name] != record["at"].replace(microsecond=0):
                gaps.append(f"{name} position did not advance; outcome unknown")
        elif status == "capped":
            since, tried = record["behind"][name], record["attempted"].get(name)
            detail = f"behind since {since.date() if since else 'unknown'}"
            gaps.append(f"{name} capped ({detail}" + (f"; attempted from {tried.date()})" if tried else ")"))
        elif status == "complete_with_held":
            gaps.append(f"{name} read, some mail held by your mail rules")
        elif status != "complete":
            gaps.append(f"{name} {status} ({seen or 'no successful fetch on record'})")
    return gaps


def _recorded_line(record: Mapping, now: str | None) -> str:
    if record["unknown"]:
        return f"Coverage: unknown — {record['unknown']}; no all-clear."
    gaps = recorded_gaps(record, now)
    skipped = skipped_text(record["skipped"])
    if record["legacy"]:
        gaps[0] += ", no all-clear"
        fetched = ", ".join(name for name in record["sources"] if record["behind"][name]
                            == record["at"].replace(microsecond=0))
        if fetched:
            gaps.append(f"fetched up to {record['at']:%Y-%m-%d %H:%M} UTC: {fetched}")
        return "Coverage: " + "; ".join(gaps) + "."
    checked = ", ".join(name for name, (status, _) in record["sources"].items() if status == "complete")
    tail = [f"checked: {checked}" if checked else "", skipped]
    if gaps or not record["complete"]:
        gaps = gaps or ["the Catch-up recorded its coverage as incomplete"]
        return "Coverage: " + "; ".join(filter(None, [*gaps, *tail])) + " — no all-clear for these scopes."
    if not checked:
        return "Coverage: " + "; ".join(filter(None, ["no source was checked", skipped])) + " — no all-clear."
    return "Coverage: " + "; ".join(filter(None, [f"all required sources checked: {checked}", skipped])) + "."


def _stored_positions(history) -> dict:
    positions = {}
    for row in _completed_rows(history):
        values = row.get("fetched_through")
        if isinstance(values, Mapping):
            for name, value in values.items():
                if isinstance(name, str) and _position_time(value) is not None:
                    positions[name] = value
    return positions


def fetch_starts(history, fetch_end) -> dict:
    end = _position_time(fetch_end)
    if end is None:
        raise ValueError("fetch end must be timezone-aware")
    floor = end - timedelta(days=30)
    return {
        name: _position_text(max(floor, min(end, _position_time(value))))
        for name, value in _stored_positions(history).items()
    }


def positions_after(history, results, fetch_end) -> dict:
    end = _position_time(fetch_end)
    if end is None:
        raise ValueError("fetch end must be timezone-aware")
    previous = _stored_positions(history)
    positions = {
        name: _position_text(_position_time(value)) for name, value in previous.items()
    }
    if isinstance(results, Mapping):
        results = results.items()
    elif isinstance(results, (list, tuple)):
        results = ((item.get("connector"), item) if isinstance(item, Mapping) else
                   (getattr(item, "connector", None), item) for item in results)
    else:
        results = ()
    for name, result in results:
        if not isinstance(name, str) or (
            isinstance(result, Mapping) and result.get("status") in SKIPPED_STATUSES
        ):
            continue
        positions.setdefault(name, _position_text(end - timedelta(days=14)))
        if _position_complete(name, result):
            positions[name] = _position_text(end)
    return positions


def _position_complete(name, result) -> bool:
    if isinstance(result, str):
        return result in {"complete", "completed", "complete_with_held", "completed_with_held"}
    if not isinstance(result, Mapping) and not hasattr(result, "status"):
        return False
    get = result.get if isinstance(result, Mapping) else lambda key, default=None: getattr(result, key, default)
    status = get("status")
    if callable(status):
        status = status()
    if status in {"failed", "refused", "capped", "unavailable", "expected_skip", "anomaly"}:
        return False
    if status in {"complete_with_held", "completed_with_held"} and not (
        type(get("held")) is int and get("held") > 0
    ):
        return False
    if get("capped") or get("refused") or get("failed") or get("rejected"):
        return False
    if get("error") and not (
        name == "gmail" and status in {"complete_with_held", "completed_with_held"}
        and _held_mail_only(str(get("error")))
    ):
        return False
    scopes = get("scopes", ()) or ()
    held = bool(get("held"))
    for scope in scopes:
        read = scope.get if isinstance(scope, Mapping) else lambda key, default=None: getattr(scope, key, default)
        scope_status = read("status")
        reason = str(read("reason") or "")
        if scope_status == "complete":
            continue
        if scope_status in {"failed", "refused", "capped", "unavailable"}:
            return False
        if not name == "gmail" or not _held_mail_only(reason):
            return False
        held = True
    if status in {"complete", "completed", "complete_with_held", "completed_with_held"}:
        return True
    return bool(name == "gmail" and held and status in {None, "degraded", "truncated", "held"})


def _held_mail_only(reason: str) -> bool:
    lowered = reason.casefold()
    if not re.search(r"\b[1-9]\d*\s+held\b", lowered) and not (
        "held" in lowered and ("sender" in lowered or lowered.strip() == "held")
    ):
        return False
    if re.search(r"\b(?:remaining pages\s*=\s*true|[1-9]\d*\s+(?:not read|failed|rejected))\b", lowered):
        return False
    if re.search(r"\b(?:capped|limit|cap|deadline|budget|timeout)\b", lowered):
        return False
    return True


_FENCE_HELD = threading.local()


@contextmanager
def _coverage_publication_fence(path: Path) -> Iterator[None]:
    """Hold the coverage publication fence; reentrant within one thread and path."""
    key = os.path.normcase(str(Path(path).absolute()))
    held = getattr(_FENCE_HELD, "keys", None)
    if held is None:
        held = _FENCE_HELD.keys = set()
    if key in held:
        yield
        return
    deadline = time.monotonic() + 2.0
    yielded = False
    while True:
        try:
            with publication_fence(path):
                held.add(key)
                try:
                    yielded = True
                    yield
                finally:
                    held.discard(key)
            return
        except SessionBusy:
            if yielded or time.monotonic() >= deadline:
                raise
            time.sleep(0.01)

_FAILING = {"unavailable", "degraded"}


class PipelineSnapshotError(ValueError):
    """A Pipeline snapshot and descriptor do not describe the same verified bytes."""


CALENDAR_DESTINATION_FIELDS = (
    "id",
    "source",
    "start",
    "end",
    "status",
    "all_day",
    "calendar_id",
    "date_iso",
    "account",
    "grant_revision",
    "version",
    "updated",
    "recurring",
    "occurrence_id",
    "recurring_event_id",
    "occurrence_start",
    "title",
)
CALENDAR_DEFAULT_FIELDS = (
    "id", "source", "start", "end", "status", "all_day", "calendar_id", "date_iso",
)


@dataclass(frozen=True)
class CalendarScopeRequest:
    """Exact one-calendar selection presented to a trusted native verifier."""

    request_id: str
    connector: str
    handler: str
    account_ref: str
    calendar_id: str
    purpose: str
    window_start: str
    window_end: str
    consent_revision: str
    fields: tuple[str, ...] = CALENDAR_DESTINATION_FIELDS
    subjects: tuple[str, ...] = ("owner",)

    @property
    def revision(self) -> str:
        payload = {
            "connector": self.connector,
            "handler": self.handler,
            "account_ref": self.account_ref,
            "calendar_id": self.calendar_id,
            "purpose": self.purpose,
            "window_start": self.window_start,
            "window_end": self.window_end,
            "consent_revision": self.consent_revision,
            "fields": list(self.fields),
            "subjects": list(self.subjects),
        }
        raw = json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8")
        return hashlib.sha256(raw).hexdigest()


@dataclass(frozen=True)
class NativeScopeDecision:
    """Typed result returned by the trusted native OS verification adapter."""

    confirmed: bool
    owner_account: str
    request_id: str
    selection_revision: str


_GRANT_KEY = secrets.token_bytes(32)
_GRANT_LOCK = threading.Lock()
_GRANT_CONSUMED: set[bytes] = set()
_ACTION_CONSUMED: set[bytes] = set()
_MAX_GRANT_SECONDS = 900.0


def _grant_seal(*parts: object) -> bytes:
    payload = json.dumps(parts, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return hmac.new(_GRANT_KEY, payload, hashlib.sha256).digest()


@dataclass
class CalendarScopeGrant:
    """One-process, one-use confirmation for one exact calendar selection.

    Action permission needs a grant sealed by ``confirm_calendar_scope`` and bound
    once to the active (run_id, attempt) claim with a finite expiry.
    """

    request: CalendarScopeRequest
    decision: NativeScopeDecision
    _consumed: bool = field(default=False, init=False, repr=False)
    _action_consumed: bool = field(default=False, init=False, repr=False)
    _issued: bytes = field(default=b"", init=False, repr=False)
    _issuance_id: bytes = field(default=b"", init=False, repr=False)
    _claim: tuple[str, int] | None = field(default=None, init=False, repr=False)
    _expires: float = field(default=0.0, init=False, repr=False)
    _claim_seal: bytes = field(default=b"", init=False, repr=False)
    receipt_revision: dict[str, Any] | None = field(default=None, init=False, repr=False)

    @property
    def consumed(self) -> bool:
        with _GRANT_LOCK:
            return self._consumed or bool(self._issuance_id and self._issuance_id in _GRANT_CONSUMED)

    @property
    def action_consumed(self) -> bool:
        with _GRANT_LOCK:
            return self._action_consumed or bool(self._issuance_id and self._issuance_id in _ACTION_CONSUMED)

    def _issuer_valid(self) -> bool:
        return hmac.compare_digest(
            self._issued, _grant_seal("issue", self.request.request_id, self.request.revision, self._issuance_id.hex()),
        )

    def bind_claim(self, run_id: str, attempt: int, ttl_seconds: float) -> None:
        """Bind this issued grant to one run claim and a finite lifetime, once."""
        if (
            not isinstance(run_id, str) or not run_id
            or type(attempt) is not int or attempt < 1
            or isinstance(ttl_seconds, bool)
            or not isinstance(ttl_seconds, (int, float))
            or not math.isfinite(float(ttl_seconds)) or ttl_seconds <= 0
        ):
            raise PermissionError("calendar scope claim binding is invalid")
        with _GRANT_LOCK:
            if not self._issuer_valid() or self._claim is not None:
                raise PermissionError("calendar scope grant cannot be bound")
            expires = time.monotonic() + min(float(ttl_seconds), _MAX_GRANT_SECONDS)
            self._claim = (run_id, attempt)
            self._expires = expires
            self._claim_seal = _grant_seal(
                "claim", self.request.request_id, self.request.revision,
                run_id, attempt, expires,
            )

    def consume(self, current: CalendarScopeRequest, *, claim: tuple[str, int] | None = None) -> None:
        with _GRANT_LOCK:
            if self._consumed or (self._issuance_id and self._issuance_id in _GRANT_CONSUMED):
                raise PermissionError("calendar scope confirmation was consumed")
            if current.revision != self.request.revision:
                raise PermissionError("calendar scope selection changed after confirmation")
            if claim is not None:
                if not self._valid_claim(claim):
                    raise PermissionError("calendar scope grant is not bound to this run")
                if time.monotonic() >= self._expires:
                    raise PermissionError("calendar scope grant expired")
            if not (
                self.decision.confirmed
                and self.decision.request_id == self.request.request_id
                and self.decision.selection_revision == self.request.revision
            ):
                raise PermissionError("calendar scope confirmation is not trusted")
            self._consumed = True
            if self._issuance_id:
                _GRANT_CONSUMED.add(self._issuance_id)

    def _valid_claim(self, claim: tuple[str, int]) -> bool:
        return bool(
            self._issuer_valid() and self._claim is not None and tuple(claim) == self._claim
            and hmac.compare_digest(
                self._claim_seal,
                _grant_seal("claim", self.request.request_id, self.request.revision,
                            self._claim[0], self._claim[1], self._expires),
            )
        )

    def consume_action(
        self, current: CalendarScopeRequest, *, claim: tuple[str, int],
    ) -> None:
        """Consume action permission once if bound to this exact live claim."""
        with _GRANT_LOCK:
            if not (self._consumed or (self._issuance_id and self._issuance_id in _GRANT_CONSUMED)) or (
                self._action_consumed or (self._issuance_id and self._issuance_id in _ACTION_CONSUMED)
            ):
                raise PermissionError("calendar scope action authorization is unavailable")
            if current.revision != self.request.revision:
                raise PermissionError(
                    "calendar scope selection changed before action preparation"
                )
            if not self._valid_claim(claim):
                raise PermissionError("calendar scope grant is not bound to this run")
            if time.monotonic() >= self._expires:
                raise PermissionError("calendar scope grant expired")
            self._action_consumed = True
            if self._issuance_id:
                _ACTION_CONSUMED.add(self._issuance_id)


@dataclass(frozen=True)
class ScopeResult:
    """Outcome for one scope inside a connector (a calendar id, a folder, ...)."""

    scope: str
    status: str                 # complete | failed | truncated
    records: int = 0
    reason: str = ""
    key: str = ""
    change_complete: bool = True


@dataclass(frozen=True)
class ConnectorRun:
    """What one connector run actually delivered."""

    connector: str
    records: int
    rejected: int
    rejection_reasons: list[str]
    error: str | None
    scopes: list[ScopeResult]
    elapsed: float
    anomaly: bool = False
    delta: bool = False         # read changes since a provider cursor: zero records is normal, not a volume drop
    run_id: str | None = None
    window_start: str | None = None
    window_end: str | None = None
    scope_revision: str = ""
    coverage_gap: str = ""
    verified_application: bool = False
    cursor: str | None = None
    cursor_binding: dict[str, str] | None = None
    full_listings: dict[str, tuple[str | None, str | None]] | None = None

    def status(self) -> str:
        if self.error and self.error.startswith("expected_skip:"):
            return "expected_skip"
        if self.error and self.records > 0:
            return "degraded"
        if self.error:
            return "unavailable"
        if (
            self.rejected > 0
            or any(
                s.status != "complete" or not s.change_complete
                for s in self.scopes
            )
        ):
            return "degraded"
        if self.anomaly:
            return "anomaly"
        return "complete"

    def quiet_claim_allowed(self) -> bool:
        return self.status() == "complete" and not self.coverage_gap

    def with_history(self, history: list[dict[str, Any]]) -> "ConnectorRun":
        return replace(self, anomaly=volume_anomaly(self, history))

    def describe(self) -> str:
        status = self.status()
        if status == "expected_skip":
            return f"{self.connector} expected skip ({_short(self.error.split(':', 1)[1])})"
        if status == "unavailable":
            scope_gaps = [f"{scope.scope} {scope.status}" for scope in self.scopes
                          if scope.status != "complete"]
            detail = "; ".join(part for part in [_short(self.error or ""), *scope_gaps] if part)
            return f"{self.connector} unavailable ({detail})"
        if status == "anomaly":
            return f"{self.connector} returned nothing (it usually returns data)"
        parts: list[str] = []
        gmail_gap = ""
        if self.rejected:
            parts.append(f"{self.rejected} record{'s' if self.rejected != 1 else ''} rejected")
        for scope in self.scopes:
            if scope.status != "complete":
                detail = _scope_description(scope)
                if (self.connector == "gmail" and scope.reason.startswith("explicit gap:")
                        and (scope.scope == "mailbox" or scope.scope.startswith("label:"))):
                    gmail_gap = _gmail_gap_description(scope)
                    if scope.scope.startswith("label:"):
                        gmail_gap += f" [{scope.scope}]"
                    continue
                parts.append(detail)
            elif not scope.change_complete:
                parts.append(f"{scope.scope} change coverage incomplete")
        if status == "degraded":
            if gmail_gap:
                return f"gmail {gmail_gap}" + (f"; {'; '.join(parts)}" if parts else "")
            return f"{self.connector} degraded ({'; '.join(parts)})"
        return f"{self.connector} ok ({self.records})"

    def as_entry(self, at: str) -> dict[str, Any]:
        return {
            "at": at,
            "run_id": self.run_id,
            "status": self.status(),
            "records": self.records,
            "rejected": self.rejected,
            "reasons": self.rejection_reasons[:MAX_REASONS],
            "error": _short(self.error or "") or None,
            "scopes": [asdict(s) for s in self.scopes],
            "delta": self.delta,
            "window_start": self.window_start,
            "window_end": self.window_end,
            "scope_revision": self.scope_revision,
            "coverage_gap": self.coverage_gap,
            "verified_application": self.verified_application,
            "cursor": self.cursor,
            **({"cursor_binding": self.cursor_binding} if self.cursor_binding is not None else {}),
            **({"full_listings": {key: list(value) for key, value in self.full_listings.items()}}
               if self.full_listings else {}),
        }


def _scope_description(scope: ScopeResult) -> str:
    label = scope.status
    if label == "truncated" and _genuine_cap(scope.reason):
        label = "incomplete"
    return f"{scope.scope} {label}" + (f" ({scope.reason})" if scope.reason else "")


def _genuine_cap(reason: str) -> bool:
    """True only for a clear policy gap; other reported truncations keep their label."""
    reason = reason.casefold().replace("_", " ")
    if re.search(r"\b(?:limit|cap|page|deadline|budget(?: exhausted)?|max results|timeout)\b"
                 r"|remaining pages=true|\b[1-9]\d* not read\b", reason):
        return False
    if any(token in reason for token in (
        "sender domain", "recipient not owner", "privacy", "destination scan",
    )):
        return True
    counts = re.findall(r"\b(\d+)\s+(held|rejected)\b", reason)
    if counts:
        return any(int(count) > 0 for count, _category in counts)
    return bool(re.search(r"\b(?:held|rejected)\b", reason))


def _gmail_gap_description(scope: ScopeResult) -> str:
    reason = scope.reason
    if not reason.startswith("explicit gap:"):
        return _scope_description(scope)
    categories = {"held": [], "rejected": [], "failed": []}
    counts = {}
    remainder = []
    labels = {
        "sender_domain_not_enrolled": ("held", "sender domain not enrolled"),
        "recipient_not_owner_account": ("held", "recipient not owner"),
        "work_label": ("held", "Work label"),
        "work_recipient": ("held", "Work recipient"),
        "metadata_ambiguous": ("held", "metadata ambiguous"),
        "unknown_metadata": ("held", "unknown metadata"),
        "subject_scope_not_enrolled": ("held", "subject scope not enrolled"),
        "policy_incomplete": ("held", "policy incomplete"),
        "owner_recipients_invalid": ("held", "owner recipients invalid"),
        "destination_scan_rejected": ("rejected", "privacy-rejected"),
    }
    for item in reason.removeprefix("explicit gap:").split(";"):
        item = item.strip()
        match = re.fullmatch(r"(\d+) (held|rejected|failed|messages failed)", item)
        if match:
            count, category = match.groups()
            if int(count):
                counts["failed" if category == "messages failed" else category] = int(count)
            continue
        key, _, _count = item.partition("=")
        if key in labels:
            category, label = labels[key]
            if category == "rejected":
                continue
            categories[category].append(label)
        elif item and item != "0 not read" and item != "remaining pages=False":
            remainder.append(item)
    parts = []
    for category in ("held", "rejected", "failed"):
        if category not in counts:
            continue
        count = counts[category]
        if category == "rejected":
            label = "privacy-rejected" if "destination_scan_rejected" in reason else "rejected"
            parts.append(f"{count} {label}")
        elif category == "held":
            details = ": " + ", ".join(categories[category]) if categories[category] else ""
            parts.append(f"{count} held{details}")
        else:
            parts.append(f"{count} failed")
    if remainder:
        parts.extend(remainder)
    label = "incomplete" if _genuine_cap(reason) else "truncated"
    return f"{label} ({'; '.join(parts)})"


def _short(text: str, limit: int = 120) -> str:
    text = " ".join(str(text).split())
    return text if len(text) <= limit else text[: limit - 1] + "…"


def volume_anomaly(run: ConnectorRun, history: list[dict[str, Any]]) -> bool:
    """Zero records now, while at least 3 of the last 5 complete runs had data."""
    if run.records != 0 or run.error or run.rejected or run.delta:
        return False
    recent = [h for h in history
              if h.get("status") in ("complete", "anomaly") and not h.get("delta")][-ANOMALY_WINDOW:]
    return sum(1 for h in recent if h.get("records", 0) > 0) >= ANOMALY_MIN_NONZERO


# ---------------------------------------------------------------------------
# Handler-side reporting
# ---------------------------------------------------------------------------

_current: contextvars.ContextVar["_Tracker | None"] = contextvars.ContextVar("artha_cov", default=None)


class _Tracker:
    def __init__(self, connector: str):
        self.connector = connector
        self.scopes: list[ScopeResult] = []
        self.rejected = 0
        self.rejection_reasons: list[str] = []
        self.cursor: str | None = None
        self.cursor_binding: dict[str, str] | None = None
        self.collection_cursors: dict[str, str] = {}
        self.cursor_reset: bool = False
        self.deleted_collections: list[str] = []
        self.full_listings: dict[str, tuple[str | None, str | None]] = {}
        self.delta: bool = False


def report_scope(
    scope: str,
    status: str,
    *,
    records: int = 0,
    reason: str = "",
    change_complete: bool = True,
) -> None:
    """Called by a handler for each scope it attempted.  No-op outside a tracked run."""
    tracker = _current.get()
    if tracker is not None:
        tracker.scopes.append(
            ScopeResult(scope, status, records, _short(reason), change_complete=change_complete)
        )
        if status in ('failed', 'truncated'):
            tracker.cursor = None
            tracker.cursor_binding = None
            tracker.collection_cursors.clear()
            tracker.full_listings.clear()


def report_rejected(scope: str, count: int, reason: str) -> None:
    """Count records rejected by a handler before it could yield them."""
    tracker = _current.get()
    if tracker is not None and count > 0:
        tracker.rejected += count
        tracker.rejection_reasons.append(f"{scope}: {_short(reason)}")
        tracker.cursor = None
        tracker.cursor_binding = None
        tracker.collection_cursors.clear()


def report_delta() -> None:
    """Record that this run read changes since a provider cursor, so its record count is not a window count."""
    tracker = _current.get()
    if tracker is not None:
        tracker.delta = True


def report_full_listing(collection_id: str, *, window_start: str | None = None,
                        window_end: str | None = None) -> None:
    """Record that one collection's listing was complete over the window (no window = the whole collection).

    Only a complete listing may be reported; a later failed or truncated scope, or a cursor reset, discards it.
    """
    tracker = _current.get()
    if tracker is not None and isinstance(collection_id, str) and collection_id.strip():
        if tracker.cursor_reset or tracker.rejected or any(scope.status in ('failed', 'truncated') for scope in tracker.scopes):
            return
        tracker.full_listings[collection_id.strip()] = (window_start, window_end)


def report_cursor(cursor: str, *, collection_id: str | None = None,
                  binding: dict[str, str] | None = None) -> None:
    """Record an opaque provider pagination/sync cursor for this scope."""
    tracker = _current.get()
    if tracker is not None and isinstance(cursor, str) and cursor.strip():
        if tracker.cursor_reset or tracker.rejected or any(scope.status in ('failed', 'truncated') for scope in tracker.scopes):
            return
        if collection_id is None:
            tracker.cursor = cursor
        else:
            tracker.collection_cursors[collection_id] = cursor
            tracker.cursor = json.dumps({'version': 1, 'collections': tracker.collection_cursors},
                                        sort_keys=True, separators=(',', ':'))
        if binding is not None:
            tracker.cursor_binding = dict(binding)


def report_cursor_reset(reason: str = "") -> None:
    """Record an explicit 410 Gone / invalidated provider cursor requiring full resync."""
    tracker = _current.get()
    if tracker is not None:
        tracker.cursor_reset = True
        tracker.cursor = None
        tracker.cursor_binding = None
        tracker.collection_cursors.clear()
        tracker.full_listings.clear()
        tracker.scopes.append(ScopeResult("provider:cursor", "failed", 0, "provider cursor reset: full resync required"))


def report_deleted_collection(collection_id: str) -> None:
    """Record a deleted calendar or folder collection whose records must be purged."""
    tracker = _current.get()
    if tracker is not None and isinstance(collection_id, str) and collection_id.strip():
        tracker.deleted_collections.append(collection_id.strip())


def _required_scope_text(value: Any, label: str) -> str:
    if not isinstance(value, str) or not value.strip() or value != value.strip():
        raise ValueError(f"calendar scope {label} must be explicit")
    return value


def calendar_bound_account(connector: dict[str, Any]) -> str:
    fetch = connector.get("fetch")
    if not isinstance(fetch, dict):
        raise ValueError("calendar scope fetch binding is missing")
    values = [
        value for value in (
            fetch.get("account"), fetch.get("account_ref"),
            connector.get("account"), connector.get("account_ref"),
        ) if value is not None
    ]
    if not values:
        raise ValueError("calendar scope account must be explicit")
    account = _required_scope_text(values[0], "account")
    if any(_required_scope_text(value, "account").casefold() != account.casefold() for value in values):
        raise ValueError("calendar scope account binding is inconsistent")
    return account


def _calendar_policy(connector: dict[str, Any]) -> dict[str, Any]:
    fetch = connector.get("fetch")
    if not isinstance(fetch, dict):
        raise ValueError("calendar scope fetch binding is missing")
    fields = fetch.get("requested_fields", CALENDAR_DEFAULT_FIELDS)
    if not isinstance(fields, (tuple, list)) or not fields or any(
        not isinstance(field, str) or not field.strip() for field in fields
    ) or len(set(fields)) != len(fields):
        raise ValueError("calendar requested fields must be distinct nonempty names")
    days = fetch.get("window_days", 14)
    if type(days) is not int or not 1 <= days <= 366:
        raise ValueError("calendar scope window_days must be from 1 to 366")
    policy = {"fields": list(fields), "window_days": days}
    for key in ("window_start", "window_end"):
        if key in fetch:
            policy[key] = _required_scope_text(fetch[key], key)
    return policy


def _calendar_time(value: str, label: str) -> datetime:
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except (AttributeError, TypeError, ValueError):
        raise ValueError(f"calendar scope {label} must be ISO-8601") from None
    if parsed.tzinfo is None:
        if label == "window end":
            raise ValueError("calendar scope window end must be later than the start and requires a timezone")
        raise ValueError(f"calendar scope {label} requires a timezone")
    return parsed


def _native_scope_verifier(request: CalendarScopeRequest, owner: str) -> NativeScopeDecision:
    from pipeline import _native_calendar_verifier

    return _native_calendar_verifier(request, owner)


def calendar_scope_request(
    connector: dict[str, Any],
    *,
    since: str,
    owner_os_account: str = "",
    request_id: str,
    window_end: str | None = None,
) -> CalendarScopeRequest:
    """Build one exact, reviewed Personal calendar collection request."""
    fetch = connector.get("fetch")
    if not isinstance(fetch, dict):
        raise ValueError("calendar scope fetch binding is missing")
    handler = _required_scope_text(fetch.get("handler"), "handler")
    if handler != "connectors.google_calendar":
        raise ValueError("calendar scope handler is not the reviewed Google Calendar adapter")
    account_ref = calendar_bound_account(connector)
    calendar_ids = fetch.get("calendar_ids")
    if not isinstance(calendar_ids, list) or len(calendar_ids) != 1:
        raise ValueError("calendar scope requires exactly one explicit calendar")
    calendar_id = _required_scope_text(calendar_ids[0], "calendar")
    purpose = _required_scope_text(fetch.get("purpose"), "purpose")
    consent_revision = _required_scope_text(fetch.get("consent_revision"), "consent revision")
    policy = _calendar_policy(connector)
    fields = policy["fields"]
    start = _calendar_time(since, "window start")
    if "window_start" in policy:
        fixed_start = _calendar_time(policy["window_start"], "window start")
        if start != fixed_start:
            raise ValueError("calendar_policy_override")
        start = fixed_start
    if "window_end" in policy:
        fixed_end = _calendar_time(policy["window_end"], "window end")
        if fixed_end <= start or (window_end is not None and
                                  _calendar_time(window_end, "window end") != fixed_end):
            raise ValueError("calendar_policy_override")
        exact_end = fixed_end.isoformat()
    elif window_end is not None:
        end = _calendar_time(window_end, "window end")
        if end <= start:
            raise ValueError("calendar scope window end must be later than the start")
        exact_end = end.isoformat()
    else:
        from datetime import timedelta
        end = max(start, datetime.now(timezone.utc)) + timedelta(days=policy["window_days"])
        exact_end = end.isoformat()
    return CalendarScopeRequest(
        request_id=request_id,
        connector="google_calendar",
        handler=handler,
        account_ref=account_ref,
        calendar_id=calendar_id,
        purpose=purpose,
        window_start=start.isoformat(),
        window_end=exact_end,
        consent_revision=consent_revision,
        fields=tuple(fields),
        subjects=("owner",),
    )


def calendar_decision_path() -> Path:
    from lib.local_paths import local_dir_path

    return local_dir_path() / "calendar-scope-confirmation.json"


def _calendar_receipt() -> tuple[bytes, dict[str, Any]]:
    path = calendar_decision_path()
    try:
        with path.open("rb") as stream:
            info = os.fstat(stream.fileno())
            if not stat.S_ISREG(info.st_mode) or path.lstat().st_ino != info.st_ino:
                raise PermissionError("calendar_confirmation_replaced")
            body = stream.read()
    except FileNotFoundError:
        raise PermissionError("calendar_confirmation_missing") from None
    except PermissionError:
        raise
    except OSError:
        raise PermissionError("calendar_confirmation_invalid") from None
    return body, {"identity": [info.st_dev, info.st_ino, info.st_mtime_ns, info.st_size],
                  "digest": hashlib.sha256(body).hexdigest()}


def calendar_receipt_revision() -> dict[str, Any]:
    return _calendar_receipt()[1]


def revalidate_calendar_receipt(expected: dict[str, Any]) -> None:
    if calendar_receipt_revision() != expected:
        raise PermissionError("calendar_confirmation_replaced")


def _calendar_decision_record(request: CalendarScopeRequest, policy: dict[str, Any],
                              timestamp: str) -> dict[str, Any]:
    return {"schema_version": 1, "calendar_id": request.calendar_id, "account": request.account_ref,
            "fields": list(request.fields), "window_policy": {
                key: value for key, value in policy.items() if key != "fields"
            }, "purpose": request.purpose, "consent_revision": request.consent_revision,
            "timestamp": timestamp}


def _calendar_decision_matches(record: Any, request: CalendarScopeRequest,
                               policy: dict[str, Any]) -> bool:
    if not isinstance(record, dict) or record.get("schema_version") != 1:
        return False
    timestamp = record.get("timestamp")
    if not isinstance(timestamp, str):
        return False
    try:
        instant = _calendar_time(timestamp, "decision timestamp")
        if instant > datetime.now(timezone.utc):
            return False
    except ValueError:
        return False
    return record == _calendar_decision_record(request, policy, timestamp)


def _write_calendar_decision(request: CalendarScopeRequest, policy: dict[str, Any]) -> None:
    from lib.local_paths import local_dir
    from lib.state_writer import write_atomic

    path = calendar_decision_path()
    local_dir()
    record = _calendar_decision_record(request, policy, datetime.now(timezone.utc).isoformat())
    with _coverage_publication_fence(path):
        result = write_atomic(path, json.dumps(record, sort_keys=True, separators=(",", ":")), durable=True)
        if not result.success:
            raise PermissionError("calendar_confirmation_write_failed")
        try:
            if json.loads(path.read_text(encoding="utf-8")) != record:
                raise PermissionError("calendar_confirmation_write_failed")
        except (OSError, ValueError):
            raise PermissionError("calendar_confirmation_write_failed") from None


def load_calendar_scope(
    connector: dict[str, Any], *, since: str, request_id: str,
    window_end: str | None = None, receipt_revision: dict[str, Any] | None = None,
) -> CalendarScopeGrant:
    request = calendar_scope_request(connector, since=since, request_id=request_id, window_end=window_end)
    policy = _calendar_policy(connector)
    try:
        body, revision = _calendar_receipt()
        record = json.loads(body)
    except (UnicodeDecodeError, ValueError):
        raise PermissionError("calendar_confirmation_invalid") from None
    if not _calendar_decision_matches(record, request, policy):
        raise PermissionError("calendar_confirmation_mismatch")
    if receipt_revision is not None and revision != receipt_revision:
        raise PermissionError("calendar_confirmation_replaced")
    grant = _issued_calendar_grant(request, NativeScopeDecision(
        True, request.account_ref, request.request_id, request.revision,
    ))
    grant.receipt_revision = revision
    return grant


def _issued_calendar_grant(request: CalendarScopeRequest, decision: NativeScopeDecision) -> CalendarScopeGrant:
    grant = CalendarScopeGrant(request, decision)
    grant._issuance_id = secrets.token_bytes(32)
    grant._issued = _grant_seal("issue", request.request_id, request.revision, grant._issuance_id.hex())
    return grant


def confirm_calendar_scope(
    connector: dict[str, Any],
    *,
    since: str,
    owner_os_account: str = "",
    verifier: Any = None,
    request_id: str,
    window_end: str | None = None,
) -> CalendarScopeGrant:
    """Confirm at the owner terminal and persist the selection separately."""
    if verifier is not None:
        raise PermissionError("calendar_verifier_override")
    native = _native_scope_verifier
    if not callable(native):
        raise PermissionError("trusted native scope verification is unavailable")
    request = calendar_scope_request(
        connector, since=since, owner_os_account=owner_os_account, request_id=request_id,
        window_end=window_end,
    )
    try:
        decision = native(request, "")
    except PermissionError:
        raise
    except Exception as exc:
        raise PermissionError("trusted native scope verification failed") from exc
    if not isinstance(decision, NativeScopeDecision):
        raise PermissionError("native scope verifier returned an untrusted response")
    if (
        not decision.confirmed
        or decision.owner_account != request.account_ref
        or decision.request_id != request.request_id
        or decision.selection_revision != request.revision
    ):
        raise PermissionError("native scope verification did not confirm this selection")
    _write_calendar_decision(request, _calendar_policy(connector))
    grant = _issued_calendar_grant(request, decision)
    grant.receipt_revision = calendar_receipt_revision()
    return grant


class CoverageCollector:
    """Creates per-connector trackers; safe to share across worker threads."""

    def __init__(
        self,
        expected: Iterable[str] | Mapping[str, Iterable[ScopeResult]] = (),
    ) -> None:
        self._lock = threading.Lock()
        if isinstance(expected, Mapping):
            self._expected = {name: list(scopes) for name, scopes in expected.items() if name}
        else:
            self._expected = {
                name: [ScopeResult(name, "pending", key=name)]
                for name in expected if name
            }
        self._terminal: set[str] = set()
        self.runs: list[ConnectorRun] = []
        self._accepted: dict[str, list[str]] = {}
        self._attempts: dict[str, int] = {}

    @property
    def expected(self) -> list[str]:
        with self._lock:
            return list(self._expected)

    def inventory(self) -> dict[str, list[dict[str, str]]]:
        with self._lock:
            return {
                name: [{"scope": scope.scope, "key": scope.key or scope.scope} for scope in scopes]
                for name, scopes in self._expected.items()
            }

    def unavailable(self, connector: str, error: str, elapsed: float = 0.0) -> None:
        self.add(ConnectorRun(connector, 0, 0, [], error, [], elapsed))

    def expected_skip(self, connector: str, reason: str) -> None:
        self.add(ConnectorRun(
            connector, 0, 0, [], f"expected_skip:{reason}", [], 0.0,
        ))

    def begin_attempt(self, connector: str, attempt: int) -> None:
        with self._lock:
            if connector not in self._terminal and self._attempts.get(connector) != attempt:
                self._attempts[connector] = attempt
                self._accepted.pop(connector, None)

    def accept(self, connector: str, line: str, attempt: int = 0) -> None:
        with self._lock:
            if connector not in self._terminal and self._attempts.get(connector, 0) == attempt:
                self._accepted.setdefault(connector, []).append(line)

    def abandon(self, connector: str, attempt: int) -> None:
        with self._lock:
            if self._attempts.get(connector, 0) == attempt:
                self._accepted.pop(connector, None)

    def discard(self, connector: str) -> None:
        with self._lock:
            self._accepted.pop(connector, None)
            for index, run in enumerate(self.runs):
                if run.connector == connector:
                    self.runs[index] = replace(
                        run, records=0,
                        scopes=[replace(scope, records=0) for scope in run.scopes],
                    )

    def reject(self, connector: str, reason: str, elapsed: float) -> None:
        with self._lock:
            self._accepted.pop(connector, None)
            run = ConnectorRun(connector, 0, 0, [reason], reason, [], elapsed)
            if connector in self._expected:
                run = replace(run, scopes=self._scope_outcomes(run))
                self._terminal.add(connector)
            for index, prior in enumerate(self.runs):
                if prior.connector == connector:
                    self.runs[index] = run
                    return
            self.runs.append(run)

    def partial(self, connector: str) -> list[str]:
        with self._lock:
            return list(self._accepted.get(connector, ()))

    def truncate(self, connector: str, reason: str, *, window_start: str | None = None,
                 window_end: str | None = None, scope_revision: str = "",
                 coverage_gap: str = "") -> None:
        with self._lock:
            prior = next((run for run in self.runs if run.connector == connector), None)
            if prior is not None and any(scope.status == "truncated" and scope.reason == reason
                                         for scope in prior.scopes):
                return
            scopes = list(prior.scopes) if prior is not None else list(self._expected.get(connector, ()))
            if not scopes:
                scopes = [ScopeResult(connector, "pending", key=connector)]
            scopes = [replace(scope, status="truncated", reason=reason)
                      if scope.status != "truncated" else scope for scope in scopes]
            records = len(self._accepted.get(connector, ()))
            bounds = {
                "window_start": window_start if window_start is not None else prior.window_start if prior else None,
                "window_end": window_end if window_end is not None else prior.window_end if prior else None,
                "scope_revision": scope_revision or (prior.scope_revision if prior else ""),
                "coverage_gap": coverage_gap or (prior.coverage_gap if prior else ""),
            }
            run = replace(prior, records=max(records, prior.records), scopes=scopes, error=None, **bounds) if prior else (
                ConnectorRun(connector, records, 0, [], None, scopes, 0.0, **bounds)
            )
            if prior is not None:
                self.runs = [entry for entry in self.runs if entry is not prior]
            self.runs.append(run)
            self._terminal.add(connector)

    def finish_pending(self, reason: str = "no worker outcome") -> int:
        with self._lock:
            pending = [name for name in self._expected if name not in self._terminal]
            for name in pending:
                run = ConnectorRun(name, 0, 0, [], reason, [], 0.0)
                self.runs.append(replace(run, scopes=self._scope_outcomes(run)))
                self._terminal.add(name)
            return len(pending)

    @contextmanager
    def track(self, connector: str) -> Iterator[_Tracker]:
        tracker = _Tracker(connector)
        token = _current.set(tracker)
        try:
            yield tracker
        finally:
            _current.reset(token)

    def add(self, run: ConnectorRun) -> None:
        with self._lock:
            if run.connector in self._expected:
                if run.connector in self._terminal:
                    return
                run = replace(run, scopes=self._scope_outcomes(run))
                self._terminal.add(run.connector)
            self.runs.append(run)

    def _scope_outcomes(self, run: ConnectorRun) -> list[ScopeResult]:
        expected = self._expected[run.connector]
        reported = list(run.scopes)
        if len(expected) == 1 and expected[0].scope == run.connector and reported:
            if not run.error:
                return [
                    replace(
                        scope, key=expected[0].key or expected[0].scope,
                    )
                    for scope in reported
                ]
        if run.connector == "gmail" and len(expected) == 1 and not run.error:
            terminal = next((scope for scope in reported if scope.scope == "gmail"
                              and scope.status != "complete"), None)
            if terminal is not None:
                return [replace(terminal, scope=expected[0].scope, key=expected[0].key or expected[0].scope),
                        *(scope for scope in reported if scope is not terminal)]
        outcomes: list[ScopeResult] = []
        for frozen in expected:
            match = next(
                (
                    scope for scope in reported
                    if scope.key == frozen.key
                    or scope.scope == frozen.scope
                    or scope.scope == f"calendar:{frozen.scope}"
                ),
                None,
            )
            if match is not None:
                outcomes.append(replace(
                    match, scope=frozen.scope, key=frozen.key or frozen.scope,
                ))
            elif run.error:
                outcomes.append(replace(frozen, status="unavailable", records=0,
                                         reason=_short(run.error)))
            elif len(expected) == 1 and run.status() == "complete" and (
                    run.connector != "gmail" or frozen.scope == run.connector):
                outcomes.append(replace(frozen, status="complete", records=run.records))
            else:
                outcomes.append(replace(
                    frozen, status="unavailable", records=0,
                    reason=("Gmail scope not reported" if run.connector == "gmail"
                            else "no terminal outcome for configured scope"),
                ))
        matched = {scope.scope for scope in outcomes}
        outcomes.extend(
            scope for scope in reported
            if scope.scope not in matched
            and scope.scope not in {f"calendar:{item}" for item in matched}
        )
        return outcomes


_COLLECTION_FIELDS = {
    "calendar_id", "calendar_ids", "collection_id", "collection_ids", "collections",
    "folder", "folders", "folder_id", "folder_ids", "label", "labels", "label_ids",
    "list_id", "list_ids", "mailbox", "mailboxes", "todo_lists",
}
_ACCOUNT_FIELDS = {"account", "account_id", "account_scope", "profile"}
_FILTER_FIELDS = {"filter", "filters", "query", "queries"}


_GMAIL_SCOPE_ERROR = "unsupported or conflicting Gmail scope declaration"


def gmail_scope(fetch: Mapping[str, Any], *, outer: Mapping[str, Any] | None = None) -> str:
    admission = fetch.get("admission")
    allowed = {"collection", "label_filter", "account_scope", "scope_revision"}
    def scope_key(key: object) -> bool:
        if not isinstance(key, str):
            return False
        key = key.casefold()
        return key in _COLLECTION_FIELDS or any(token in key for token in ("mailbox", "folder", "collection", "label", "scope"))
    for mapping in (fetch, admission if isinstance(admission, Mapping) else {}):
        for key, value in mapping.items():
            if key in allowed or key in {"work_label_ids", "work_recipient_domains"}:
                continue
            if scope_key(key) and value not in (None, "", [], {}):
                raise PermissionError(_GMAIL_SCOPE_ERROR)
    if outer is not None:
        for key, value in outer.items():
            if key in {"fetch", "account_scope", "scope_revision"}:
                continue
            if scope_key(key) and value not in (None, "", [], {}):
                raise PermissionError(_GMAIL_SCOPE_ERROR)
    labels = [fetch.get("label_filter")]
    if isinstance(admission, Mapping):
        labels.append(admission.get("label_filter"))
    labels = [value for value in labels if value not in (None, "")]
    if any(not isinstance(value, str) or not value.strip() for value in labels):
        raise PermissionError(_GMAIL_SCOPE_ERROR)
    if labels and len({value.strip() for value in labels}) != 1:
        raise PermissionError(_GMAIL_SCOPE_ERROR)
    label = labels[0].strip() if labels else ""
    collection = fetch.get("collection")
    if "collection" in fetch and (not isinstance(collection, str) or not collection.strip()):
        raise PermissionError(_GMAIL_SCOPE_ERROR)
    if collection is not None:
        collection = collection.strip()
    if label:
        if collection not in (None, "mailbox", label):
            raise PermissionError(_GMAIL_SCOPE_ERROR)
        return f"label:{label}"
    if collection not in (None, "mailbox"):
        raise PermissionError(_GMAIL_SCOPE_ERROR)
    return "mailbox"


def _configured_leaves(value: Any, prefix: str = "") -> list[tuple[str, Any]]:
    if isinstance(value, Mapping):
        leaves: list[tuple[str, Any]] = []
        for key, item in value.items():
            if item not in (None, "", [], {}):
                leaves.extend(_configured_leaves(item, f"{prefix}.{key}" if prefix else str(key)))
        return leaves
    if isinstance(value, (list, tuple)):
        leaves = []
        for index, item in enumerate(value):
            if item not in (None, "", [], {}):
                leaves.extend(_configured_leaves(item, f"{prefix}.{index}" if prefix else str(index)))
        return leaves
    return [(prefix or "*", value)] if value not in (None, "") else []


def connector_inventory(conn: Mapping[str, Any]) -> dict[str, list[ScopeResult]]:
    """Freeze the finest scope known from connector configuration."""
    connector = str(conn.get("name", ""))
    surface = str(conn.get("surface") or conn.get("type") or "pipeline")
    fetch = conn.get("fetch") if isinstance(conn.get("fetch"), Mapping) else {}
    merged = [*conn.items(), *fetch.items()]
    accounts = [(path, value) for config_field, value in merged
                if config_field in _ACCOUNT_FIELDS
                for path, item in _configured_leaves(value, str(config_field))
                for value in [item]]
    filters = [(path, value) for config_field, value in merged
               if config_field in _FILTER_FIELDS
               for path, item in _configured_leaves(value, str(config_field))
               for value in [item]]
    collections = [(path, value) for config_field, value in merged
                   if config_field in _COLLECTION_FIELDS
                   for path, item in _configured_leaves(value, str(config_field))
                   for value in [item]]
    admission = fetch.get("admission")
    if connector == "gmail":
        scope = gmail_scope(fetch, outer=conn)
        if ("collection" in fetch or "label_filter" in fetch
                or isinstance(admission, Mapping) and "label_filter" in admission):
            collections = [("collection", scope)]
    if connector == "google_calendar" and not collections:
        try:
            from profile_loader import get as profile_get

            profile_value = profile_get("integrations.google_calendar.calendar_ids")
            profile_ids = [
                item
                for path, item in _configured_leaves(profile_value, "calendar_ids")
                if isinstance(item, str) and item.strip()
            ]
        except Exception:
            profile_ids = []
        collections = [(f"calendar_ids.{index}", value)
                       for index, value in enumerate(profile_ids or ["primary"])]
    accounts = accounts or [("*", "*")]
    filters = filters or [("*", "*")]
    collections = collections or [("*", "*")]
    scopes: list[ScopeResult] = []
    for account_path, account in accounts:
        for filter_path, query in filters:
            for collection_path, collection in collections:
                canonical = {
                    "surface": surface,
                    "connector": connector,
                    "account": account,
                    "filter": query,
                    "collection": collection,
                }
                reference = hashlib.sha256(
                    json.dumps(canonical, sort_keys=True, separators=(",", ":"),
                               ensure_ascii=True, default=str).encode("utf-8")
                ).hexdigest()
                display = connector if collection_path == "*" else str(collection)
                scopes.append(ScopeResult(display, "pending", key=reference))
    return {connector: scopes}


def configured_inventory(connectors: Iterable[Mapping[str, Any]]) -> dict[str, list[ScopeResult]]:
    inventory: dict[str, list[ScopeResult]] = {}
    for connector in connectors:
        inventory.update(connector_inventory(connector))
    return inventory


# ---------------------------------------------------------------------------
# Persistence (counts and statuses only — no record content)
# ---------------------------------------------------------------------------

def default_path() -> Path:
    local = os.environ.get("ARTHA_LOCAL_DIR") or str(Path.home() / ".artha-local")
    return Path(local).expanduser() / "connector_coverage.json"


class CoverageStore:
    def __init__(self, path: Path | None = None):
        self.path = Path(path) if path else default_path()

    def load(self) -> dict[str, Any]:
        if self.untrusted_path().exists():
            raise OSError("coverage ledger is untrusted")
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
            if isinstance(data, dict) and isinstance(data.get("connectors"), dict):
                return data
        except (OSError, ValueError):
            pass
        return {"connectors": {}}

    def observe_rss_loss(self, tag: str, url: str, observed: set[str] | None, emitted: set[str]) -> None:
        """Remember bounded, content-free evidence until a verified Briefing shows it."""
        if not isinstance(tag, str) or not re.fullmatch(r"[\w .-]{1,64}", tag):
            tag = "unnamed feed"
        key = hashlib.sha256(f"{tag}\0{url}".encode()).hexdigest()
        with _coverage_publication_fence(self.path):
            data = self._load_for_write()
            feeds = data.setdefault("rss_loss", {})
            previous = feeds.get(key, {})
            if observed is None:
                row = {**previous, "failed": True}
            else:
                def fingerprints(items: set[str]) -> set[str]:
                    return {hashlib.sha256(item.encode()).hexdigest() for item in items}

                old = set(previous.get("pending", []))
                available, read = fingerprints(observed), fingerprints(emitted)
                already_read = set(previous.get("read", []))
                discarded = (set(previous.get("discarded", [])) | (old - available)) - read
                reported = set(previous.get("reported", []))
                pending = available - read - already_read - reported - discarded
                row = {
                    "tag": tag,
                    "pending": sorted(pending)[:100],
                    "discarded": sorted(discarded)[:100],
                    "reported": sorted(reported - read)[:100],
                    "read": (sorted(read) + sorted((already_read & available) - read))[:100],
                    "possible": bool(previous.get("possible") or (
                        previous.get("failed") and len(available) >= 100 and not pending and not discarded
                    )),
                }
            if row != previous and (previous or row.get("pending") or row.get("failed") or row.get("read")):
                feeds[key] = row
                self._write(data)

    def rss_loss_notices(self, data: dict | None = None) -> dict[str, str]:
        notices = {}
        for key, row in (self.load() if data is None else data).get("rss_loss", {}).items():
            count = len(row.get("pending", [])) + len(row.get("discarded", []))
            receipt = f"{key}:{self._row_revision(row)}"
            if count:
                noun = "item" if count == 1 else "items"
                notices[receipt] = f"RSS {row['tag']}: at least {count} {noun} lost from collection at the item limit"
            elif row.get("possible"):
                notices[receipt] = f"RSS {row['tag']}: items may have been lost while the feed was unavailable; count unknown"
        return notices

    def acknowledge_rss_loss(self, shown: dict[str, str]) -> None:
        if not shown:
            return
        with _coverage_publication_fence(self.path):
            data = self._load_for_write()
            current = self.rss_loss_notices(data)
            changed = False
            for receipt, notice in shown.items():
                if current.get(receipt) != notice:
                    continue
                row = data["rss_loss"][receipt.split(":", 1)[0]]
                row["reported"] = sorted(set(row.get("reported", [])) | set(row.get("pending", [])))[:100]
                row.update(pending=[], discarded=[], possible=False)
                changed = True
            if changed:
                self._write(data)

    def _load_for_write(self) -> dict[str, Any]:
        if self.untrusted_path().exists():
            raise OSError("coverage ledger is untrusted")
        if not self.path.exists():
            return {"connectors": {}}
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            raise OSError("coverage store is unreadable") from exc
        if not isinstance(data, dict) or not isinstance(data.get("connectors"), dict):
            raise OSError("coverage store structure is invalid")
        return data

    def history(self, connector: str) -> list[dict[str, Any]]:
        return list(self.load()["connectors"].get(connector, {}).get("history", []))

    def calendar_cursor(self, account: str, calendar: str, consent_revision: str) -> str | None:
        last = self.load()["connectors"].get("google_calendar", {}).get("last_run")
        if not isinstance(last, dict) or last.get("status") != "complete" or last.get("cursor_binding") != {
            "account": account, "calendar": calendar, "consent_revision": consent_revision,
        }:
            return None
        latest = latest_completed(shared_history())
        if latest is None or last.get("run_id") != (latest.get("run_id") or latest.get("id")):
            return None
        try:
            cursor = json.loads(last.get("cursor", ""))
            token = cursor.get("collections", {}).get(calendar)
            return token if isinstance(token, str) and token.strip() else None
        except (TypeError, ValueError, AttributeError):
            return None

    @staticmethod
    def _row_revision(row: dict[str, Any]) -> str:
        body = json.dumps(row, sort_keys=True, separators=(",", ":")).encode("utf-8")
        return hashlib.sha256(body).hexdigest()

    def row_revisions(self, connector_names: list[str]) -> dict[str, str]:
        with _coverage_publication_fence(self.path):
            data = self._load_for_write()
            revisions = {}
            for name in connector_names:
                entry = data["connectors"].get(name)
                last = entry.get("last_run") if isinstance(entry, dict) else None
                if not isinstance(last, dict):
                    raise ValueError(f"Coverage revision missing connector {name!r}")
                revisions[name] = self._row_revision(last)
            return revisions

    def merge(self, mutate: Callable[[dict[str, Any]], Any], *,
              precommit: Callable[[], bool] | None = None) -> Any:
        with _coverage_publication_fence(self.path):
            data = self._load_for_write()
            result = mutate(data)
            if precommit is not None and not precommit():
                raise ValueError("Coverage precommit refused")
            self._write(data)
            return result

    def run_record_path(self) -> Path:
        return self.path.with_name("coverage-current-run.json")

    def expected_run_record_path(self) -> Path:
        return self.path.with_name("coverage-expected-run.json")

    def pending_run_record_path(self) -> Path:
        return self.path.with_name("coverage-pending-run.json")

    def untrusted_path(self) -> Path:
        return self.path.with_name(f"{self.path.name}.untrusted")

    def publish_current_run_id(
        self,
        run_id: str,
        attempt: int = 1,
        *,
        expected_claim: tuple[str, int] | None = None,
    ) -> bool:
        from lib.state_writer import write_atomic

        with _coverage_publication_fence(self.path):
            if (
                not isinstance(run_id, str)
                or not run_id
                or type(attempt) is not int
                or attempt < 1
            ):
                raise OSError("coverage run identity is invalid")
            observed = self.run_identity_state()
            proposed = (run_id, attempt)
            if observed is None:
                if expected_claim is not None:
                    return False
            elif expected_claim != observed or proposed == observed:
                return False
            else:
                from checkpoint import coverage_claim_is_cancelled

                if coverage_claim_is_cancelled(
                    self.path.parent / "pipeline-checkpoint.json", *observed,
                ):
                    if not self.release_current_run_id(*observed):
                        return False
            content = json.dumps(
                {"run_id": run_id, "attempt": attempt}, sort_keys=True
            )
            pending = write_atomic(
                self.pending_run_record_path(), content, durable=True,
            )
            if getattr(pending, "uncertain", False):
                raise OSError("coverage pending run identity publication outcome is uncertain")
            if not pending.success:
                raise OSError("coverage pending run identity could not be published")
            expected = write_atomic(
                self.expected_run_record_path(), content, durable=True,
            )
            if getattr(expected, "uncertain", False):
                raise OSError("coverage expected run identity publication outcome is uncertain")
            if not expected.success:
                invalidated = write_atomic(
                    self.run_record_path(), content, durable=True,
                )
                if not invalidated.success and not getattr(invalidated, "uncertain", False):
                    self.run_record_path().unlink(missing_ok=True)
                raise OSError("coverage expected run identity could not be published")
            path = self.run_record_path()
            result = write_atomic(path, content, durable=True)
            if getattr(result, "uncertain", False):
                raise OSError("coverage run identity publication outcome is uncertain")
            if not result.success:
                raise OSError("coverage run identity could not be published")
            return True

    def current_run_claim(self) -> tuple[str, int] | None:
        run_id = self.current_run_id()
        attempt = self.current_run_attempt()
        if isinstance(run_id, str) and type(attempt) is int:
            return run_id, attempt
        return None

    def _matching_run_markers(self, run_id: str, attempt: int) -> tuple[list[Path], bool]:
        if not isinstance(run_id, str) or not run_id or type(attempt) is not int or attempt < 1:
            raise OSError("coverage run identity is invalid")
        paths = (
            self.run_record_path(), self.expected_run_record_path(), self.pending_run_record_path(),
        )
        present = []
        for path in paths:
            try:
                data = json.loads(path.read_text(encoding="utf-8"))
            except FileNotFoundError:
                continue
            except (OSError, ValueError) as exc:
                raise OSError("coverage run markers are corrupt") from exc
            if (
                not isinstance(data, dict) or not isinstance(data.get("run_id"), str)
                or not data["run_id"] or type(data.get("attempt")) is not int
                or data["attempt"] < 1
            ):
                raise OSError("coverage run markers are corrupt")
            if (data["run_id"], data["attempt"]) != (run_id, attempt):
                return [], False
            present.append(path)
        return present, True

    def matches_current_run_id(self, run_id: str, attempt: int) -> bool:
        """Verify ownership, including matching markers left by interrupted release."""
        with _coverage_publication_fence(self.path):
            return self._matching_run_markers(run_id, attempt)[1]

    def release_current_run_id(self, run_id: str, attempt: int) -> bool:
        """Release only this terminal run's claim; preserve unrelated ownership."""
        from lib.state_writer import _fsync_directory

        with _coverage_publication_fence(self.path):
            present, matches = self._matching_run_markers(run_id, attempt)
            if not matches:
                return False
            for path in present:
                path.unlink()
            if present:
                _fsync_directory(self.path.parent)
            if any(path.exists() for path in present):
                raise OSError("coverage run identity could not be released")
        return True

    def _finish_cancelled_partial_release(self, remaining: list[Path]) -> None:
        """Complete an interrupted release only when its run is durably cancelled."""
        from checkpoint import coverage_claim_is_cancelled
        from lib.state_writer import _fsync_directory

        with _coverage_publication_fence(self.path):
            claims = set()
            for path in remaining:
                try:
                    data = json.loads(path.read_text(encoding="utf-8"))
                except (OSError, ValueError) as exc:
                    raise OSError("coverage run markers are partial and corrupt") from exc
                if (
                    not isinstance(data, dict) or not isinstance(data.get("run_id"), str)
                    or not data["run_id"] or type(data.get("attempt")) is not int
                    or data["attempt"] < 1
                ):
                    raise OSError("coverage run markers are partial and corrupt")
                claims.add((data["run_id"], data["attempt"]))
            if len(claims) > 1 or (
                claims and not coverage_claim_is_cancelled(
                    self.path.parent / "pipeline-checkpoint.json", *next(iter(claims)),
                )
            ):
                raise OSError("coverage run markers are partial and not durably cancelled")
            for path in remaining:
                path.unlink(missing_ok=True)
            _fsync_directory(self.path.parent)
            if any(path.exists() for path in remaining):
                raise OSError("coverage run identity could not be released")

    def run_identity_state(self) -> tuple[str, int] | None:
        paths = (
            self.pending_run_record_path(),
            self.expected_run_record_path(),
            self.run_record_path(),
        )
        with _coverage_publication_fence(self.path):
            present = [path.exists() for path in paths]
            if not any(present):
                return None
            if not all(present):
                self._finish_cancelled_partial_release([p for p, ok in zip(paths, present) if ok])
                return None
            claim = self.current_run_claim()
            if claim is None:
                raise OSError("coverage run markers are corrupt or disagree")
            return claim

    def current_run_id(self) -> str | None:
        def read_run_id(path: Path) -> str | None:
            data = json.loads(path.read_text(encoding="utf-8"))
            value = data.get("run_id")
            return value if isinstance(value, str) and value else None

        try:
            pending = read_run_id(self.pending_run_record_path())
            expected = read_run_id(self.expected_run_record_path())
            current = read_run_id(self.run_record_path())
            return current if pending == expected == current else None
        except (OSError, ValueError, AttributeError):
            return None

    def current_run_attempt(self) -> int | None:
        try:
            values = []
            for path in (
                self.pending_run_record_path(),
                self.expected_run_record_path(),
                self.run_record_path(),
            ):
                data = json.loads(path.read_text(encoding="utf-8"))
                values.append(data.get("attempt"))
            if all(type(value) is int and value >= 1 for value in values):
                if len(set(values)) == 1:
                    return values[0]
        except (OSError, ValueError, AttributeError):
            pass
        return None

    def require_consistent_run(self) -> str | None:
        paths = (
            self.pending_run_record_path(),
            self.expected_run_record_path(),
            self.run_record_path(),
        )
        values = []
        try:
            for path in paths:
                if not path.exists():
                    values.append((None, None))
                    continue
                data = json.loads(path.read_text(encoding="utf-8"))
                values.append((data.get("run_id"), data.get("attempt", 1)))
        except (OSError, ValueError, AttributeError) as exc:
            raise OSError("coverage run markers disagree") from exc
        if all(run_id is None for run_id, _attempt in values):
            return None
        if (
            not all(
                isinstance(run_id, str)
                and run_id
                and type(attempt) is int
                and attempt >= 1
                for run_id, attempt in values
            )
            or len(set(values)) != 1
        ):
            raise OSError("coverage run markers disagree")
        return values[0][0]

    def bind_run_snapshot(
        self,
        connectors: Iterable[str],
        *,
        run_id: str,
        attempt: int,
        descriptor_sha256: str,
    ) -> None:
        names = tuple(dict.fromkeys(connectors))
        if (
            not names
            or not isinstance(run_id, str)
            or not run_id
            or type(attempt) is not int
            or attempt < 1
            or not isinstance(descriptor_sha256, str)
            or not re.fullmatch(r"[0-9a-f]{64}", descriptor_sha256)
        ):
            raise OSError("coverage snapshot binding identity is invalid")
        with _coverage_publication_fence(self.path):
            data = self._load_for_write()
            if (
                self.require_consistent_run() != run_id
                or self.current_run_attempt() != attempt
            ):
                raise OSError("coverage snapshot binding belongs to a stale run")
            for name in names:
                entry = data["connectors"].get(name)
                last = entry.get("last_run") if isinstance(entry, dict) else None
                if (
                    not isinstance(last, dict)
                    or last.get("run_id") != run_id
                    or type(last.get("attempt")) is not int
                    or last.get("attempt") != attempt
                    or last.get("status") not in {
                        "complete", "degraded", "qualified",
                    }
                ):
                    raise OSError(f"coverage snapshot binding is incomplete for {name}: run or attempt mismatch")
                last["descriptor_sha256"] = descriptor_sha256
                for historical in entry.get("history", [])[-1:]:
                    if historical.get("run_id") == run_id and historical.get("attempt") == attempt:
                        historical.update({key: value for key, value in last.items() if key != "attempt"})
            self._write(data)

    def destination_receipts_path(self, run_id: str) -> Path:
        digest = hashlib.sha256(run_id.encode("utf-8")).hexdigest()
        return self.path.with_name(f"coverage-destination-receipts-{digest}.json")

    def record_destination_receipt(
        self, destination: str, snapshot_meta: Mapping[str, Any],
        *, snapshot_body: bytes | None = None,
        destination_body: bytes | None = None,
        destination_path: Path | None = None,
    ) -> bool:
        from lib.state_writer import write_atomic

        run_id = snapshot_meta.get("run_id")
        if not isinstance(run_id, str):
            raise OSError("destination receipt run is unavailable")
        with _coverage_publication_fence(self.path):
            if self.require_consistent_run() != run_id:
                raise OSError("destination receipt run is superseded")
        snapshot = snapshot_meta.get("destination_receipts", {}).get("snapshot")
        intervals = snapshot.get("intervals") if isinstance(snapshot, Mapping) else None
        if not isinstance(snapshot, Mapping) or not isinstance(intervals, list):
            raise OSError("destination receipt has no bound intervals")
        connector_names = (
            {"google_calendar", "outlook_calendar"}
            if destination == "calendar_writer"
            else {"gmail", "google_email", "outlook_email"}
            if destination == "email_classifier"
            else set()
        )
        relevant = [
            dict(item) for item in intervals
            if isinstance(item, Mapping)
            and (not connector_names or item.get("connector") in connector_names)
        ]
        if not relevant:
            return False
        attempt = snapshot_meta.get("attempt")
        body_hash = snapshot_meta.get("jsonl_sha256")
        body_size = snapshot_meta.get("jsonl_size")
        record_count = snapshot_meta.get("record_count")
        if (
            not isinstance(snapshot_body, bytes)
            or not isinstance(run_id, str)
            or not run_id
            or type(attempt) is not int
            or attempt < 1
            or type(body_size) is not int
            or body_size < 0
            or type(record_count) is not int
            or record_count < 0
            or not isinstance(body_hash, str)
            or len(snapshot_body) != body_size
            or hashlib.sha256(snapshot_body).hexdigest() != body_hash
        ):
            raise OSError(
                "destination receipt verified snapshot authority is unavailable"
            )
        try:
            records = [
                json.loads(line)
                for line in snapshot_body.decode("utf-8").splitlines()
                if line
            ]
        except (UnicodeError, ValueError) as exc:
            raise OSError(
                "destination receipt verified snapshot records are invalid"
            ) from exc
        if len(records) != record_count or not all(
            isinstance(record, dict) for record in records
        ):
            raise OSError(
                "destination receipt verified snapshot record count changed"
            )
        receipt = {
            "status": "complete",
            "run_id": run_id,
            "attempt": attempt,
            "snapshot_sha256": body_hash,
            "installation": str(self.path.parent.resolve()),
            "disposition": "applied",
            "revision": hashlib.sha256(
                json.dumps(
                    {"destination": destination, "meta": snapshot_meta},
                    sort_keys=True, separators=(",", ":"), default=str,
                ).encode("utf-8")
            ).hexdigest(),
            "intervals": relevant,
        }
        if destination == "email_classifier":
            if not isinstance(destination_body, bytes):
                raise OSError("destination receipt durable output is unavailable")
            receipt["destination_revision"] = hashlib.sha256(
                destination_body
            ).hexdigest()
            receipt["destination_size"] = len(destination_body)
        with _coverage_publication_fence(self.path):
            if (
                self.require_consistent_run() != run_id
                or self.current_run_attempt() != attempt
            ):
                raise OSError("destination receipt run became superseded")
            if destination_path is not None:
                try:
                    actual = Path(destination_path).read_bytes()
                except OSError as exc:
                    raise OSError("destination receipt output is unreadable") from exc
                if actual != destination_body:
                    raise OSError("destination receipt output changed before commit")
                receipt["destination_revision"] = hashlib.sha256(actual).hexdigest()
                receipt["destination_size"] = len(actual)
                receipt["destination_path"] = str(Path(destination_path).resolve())
            current = self.load()["connectors"]
            for item in relevant:
                connector = item.get("connector")
                last = (
                    current.get(connector, {}).get("last_run")
                    if isinstance(connector, str)
                    else None
                )
                if (
                    not isinstance(last, dict)
                    or last.get("run_id") != run_id
                    or last.get("attempt") != attempt
                    or last.get("descriptor_sha256") != body_hash
                ):
                    raise OSError(
                        "destination receipt coverage proof does not match "
                        "verified snapshot"
                    )
            path = self.destination_receipts_path(run_id)
            receipts = (
                json.loads(path.read_text(encoding="utf-8"))
                if path.exists() else {}
            )
            receipts["snapshot"] = dict(snapshot)
            receipts[destination] = receipt
            result = write_atomic(
                path, json.dumps(receipts, sort_keys=True), durable=True,
            )
            if not result.success:
                raise OSError("destination receipt publication failed")
        applied = False
        for item in receipt["intervals"]:
            connector = item.get("connector")
            if not isinstance(connector, str):
                continue
            applied = self.apply_verified_interval(
                connector,
                window_start=str(item.get("window_start") or ""),
                window_end=str(item.get("window_end") or ""),
                scope_revision=str(item.get("scope_revision") or ""),
                destination_receipts=receipts,
                run_id=run_id,
                attempt=attempt,
            ) or applied
        return applied

    def record(
        self, run: ConnectorRun, at: str | None = None, run_id: str | None = None,
        attempt: int | None = None,
    ) -> dict[str, Any]:
        with _coverage_publication_fence(self.path):
            return self._record(replace(run, run_id=run_id), at, attempt=attempt)

    def _record(
        self,
        run: ConnectorRun,
        at: str | None,
        *,
        attempt: int | None = None,
    ) -> dict[str, Any]:
        at = at or datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        data = self._load_for_write()
        current = self.require_consistent_run()
        if current is not None and run.run_id not in (None, current):
            raise OSError("coverage record belongs to a stale run")
        current_attempt = self.current_run_attempt()
        if run.run_id is not None and (
            (attempt is not None and type(attempt) is not int)
            or (type(attempt) is int and attempt < 1)
        ):
            raise OSError("coverage record attempt is invalid")
        expected_attempt = attempt if attempt is not None else current_attempt
        if (
            run.run_id is not None
            and expected_attempt is not None
            and current_attempt != expected_attempt
        ):
            raise OSError("coverage record belongs to a stale run attempt")
        entry = data["connectors"].setdefault(run.connector, {})
        history = entry.get("history", [])
        scored = run.with_history(history)
        row = scored.as_entry(at)
        if run.run_id is not None and expected_attempt is not None:
            row["attempt"] = expected_attempt
        prior = entry.get("last_run") if isinstance(entry.get("last_run"), dict) else {}
        old_gap = str(prior.get("coverage_gap") or "")
        if old_gap and not row.get("coverage_gap"):
            row["coverage_gap"] = old_gap
        if str(row.get("coverage_gap") or ""):
            row["coverage_gap_scope_revision"] = (
                prior.get("coverage_gap_scope_revision")
                if old_gap and prior.get("coverage_gap_scope_revision")
                else row.get("scope_revision")
            )
        scope_success = entry.get("scope_success_at", {})
        listing_failed = any(
            scope.get("scope") == "calendars:list"
            and scope.get("status") != "complete"
            for scope in row["scopes"]
        )
        for scope in row["scopes"] if run.rejected == 0 and not listing_failed else []:
            key = scope.get("key")
            siblings = [
                candidate for candidate in row["scopes"]
                if candidate.get("key") == key
            ]
            complete = scope.get("status") == "complete"
            siblings_complete = all(
                candidate.get("status") == "complete" for candidate in siblings
            )
            if key and complete and siblings_complete:
                scope_success[key] = at
        if scope_success:
            entry["scope_success_at"] = scope_success
        history = (history + [row])[-HISTORY_LIMIT:]
        entry["history"] = history
        entry["last_run"] = row
        if row["status"] == "complete":
            entry["last_success_at"] = at
            entry.pop("failing_since", None)
        elif row["status"] in _FAILING:
            entry.setdefault("failing_since", at)
        data["generated_at"] = at
        if run.run_id:
            data["latest_record_run_id"] = run.run_id
        self._write(data)
        return row

    def mark_current(
        self,
        inventory: Iterable[str] | Mapping[str, Any],
        at: str | None = None,
        run_id: str | None = None,
    ) -> dict[str, Any]:
        at = at or datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        with _coverage_publication_fence(self.path):
            data = self._load_for_write()
            current = self.require_consistent_run()
            if current is not None and run_id not in (None, current):
                return self.load()
            data["current_run"] = {
                "at": at,
                "run_id": run_id,
                "inventory": (
                    dict(inventory) if isinstance(inventory, Mapping)
                    else {name: [] for name in inventory}
                ),
            }
            self._write(data)
            return data

    def apply_verified_interval(
        self,
        connector: str,
        *,
        window_start: str,
        window_end: str,
        scope_revision: str,
        destination_receipts: Mapping[str, Mapping[str, Any]],
        run_id: str,
        attempt: int | None = None,
    ) -> bool:
        """Merge one exact interval after every required destination receipt."""
        with _coverage_publication_fence(self.path):
            data = self._load_for_write()
            current = self.require_consistent_run()
            if current is not None and run_id != current:
                return False
            entry = data["connectors"].get(connector)
            last = entry.get("last_run") if isinstance(entry, dict) else None
            expected_attempt = (
                attempt if attempt is not None
                else last.get("attempt") if isinstance(last, dict)
                else None
            )
            if (
                not isinstance(entry, dict)
                or not isinstance(last, dict)
                or last.get("run_id") != run_id
                or (
                    expected_attempt is not None
                    and (
                        self.current_run_attempt() != expected_attempt
                        or last.get("attempt") != expected_attempt
                    )
                )
                or last.get("scope_revision") != scope_revision
                or last.get("status") != "complete"
            ):
                return False
            required = (
                "snapshot",
                (
                    "calendar_writer"
                    if connector in ("google_calendar", "outlook_calendar")
                    else "email_classifier"
                    if connector in ("gmail", "google_email")
                    else f"{connector}_destination"
                ),
            )
            for destination in required:
                receipt = destination_receipts.get(destination)
                if not isinstance(receipt, Mapping):
                    return False
                intervals = receipt.get("intervals")
                exact_interval = (
                    next(
                        (
                            interval
                            for interval in intervals
                            if isinstance(interval, Mapping)
                            and interval.get("connector") == connector
                            and interval.get("run_id") == run_id
                            and interval.get("installation") == str(
                                self.path.parent.resolve()
                            )
                            and interval.get("window_start") == window_start
                            and interval.get("window_end") == window_end
                            and interval.get("scope_revision") == scope_revision
                        ),
                        None,
                    )
                    if isinstance(intervals, list)
                    else None
                )
                if (
                    receipt.get("status") != "complete"
                    or exact_interval is None
                    or last.get("window_start") != window_start
                    or last.get("window_end") != window_end
                    or not isinstance(receipt.get("revision"), str)
                    or not receipt["revision"]
                    or receipt.get("run_id") != run_id
                    or receipt.get("attempt") != last.get("attempt")
                    or type(receipt.get("attempt")) is not int
                    or not isinstance(receipt.get("snapshot_sha256"), str)
                    or receipt.get("snapshot_sha256") != last.get("descriptor_sha256")
                    or receipt.get("installation") != str(self.path.parent.resolve())
                    or receipt.get("disposition") not in ("applied", "no_change")
                ):
                    return False
            if (
                str(last.get("coverage_gap") or "")
                and last.get("coverage_gap_scope_revision") != scope_revision
            ):
                return False
            remaining = _remaining_gap_after_application(
                str(last.get("coverage_gap") or ""),
                window_start,
                window_end,
            )
            if remaining == str(last.get("coverage_gap") or "") and remaining:
                return False
            last["coverage_gap"] = remaining
            last["verified_application"] = True
            last["application_receipts"] = dict(destination_receipts)
            for historical in entry.get("history", [])[-1:]:
                if historical.get("run_id") == run_id:
                    historical.update(last)
            entry["revision"] = hashlib.sha256(
                json.dumps(
                    {key: value for key, value in entry.items() if key != "revision"},
                    sort_keys=True,
                    separators=(",", ":"),
                ).encode("utf-8")
            ).hexdigest()
            self._write(data)
            committed = self.load()["connectors"].get(connector, {}).get("last_run")
            return bool(
                isinstance(committed, dict)
                and committed.get("run_id") == run_id
                and committed.get("coverage_gap") == remaining
                and committed.get("application_receipts") == dict(destination_receipts)
            )

    def _write(self, data: dict[str, Any]) -> None:
        from lib.state_writer import _fsync_directory
        self.path.parent.mkdir(parents=True, exist_ok=True)
        replaced = False
        prior_bytes = self.path.read_bytes() if self.path.exists() else None
        fd, tmp = tempfile.mkstemp(dir=self.path.parent, prefix=".cov-", suffix=".tmp")
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                json.dump(data, fh, indent=2, sort_keys=True)
                fh.flush()
                os.fsync(fh.fileno())
            deadline = time.monotonic() + 1.0
            while True:
                try:
                    os.replace(tmp, self.path)
                    break
                except PermissionError:
                    if time.monotonic() >= deadline:
                        raise
                    time.sleep(0.01)
            replaced = True
            _fsync_directory(self.path.parent)
            if json.loads(self.path.read_text(encoding="utf-8")) != data:
                raise OSError("coverage publication readback mismatch")
        except Exception:
            try:
                os.unlink(tmp)
            except OSError:
                pass
            if replaced:
                try:
                    if prior_bytes is None:
                        self.path.unlink(missing_ok=True)
                    else:
                        from lib.state_writer import write_atomic
                        restore = write_atomic(
                            self.path, prior_bytes.decode("utf-8"), durable=True
                        )
                        if not restore.success:
                            raise OSError("coverage rollback publication failed")
                except Exception as rollback_error:
                    from lib.state_writer import write_atomic
                    marker = write_atomic(
                        self.untrusted_path(),
                        "coverage rollback failed\n",
                        durable=True,
                    )
                    if not marker.success:
                        raise OSError(
                            "coverage rollback and quarantine failed"
                        ) from rollback_error
                    raise OSError(
                        "coverage rollback failed; ledger marked untrusted"
                    ) from rollback_error
            raise


# ---------------------------------------------------------------------------
# Rendering
# ---------------------------------------------------------------------------

def _days_since(iso: str, now: str | None) -> int:
    def parse(value: str) -> datetime:
        return datetime.fromisoformat(value.replace("Z", "+00:00"))
    current = parse(now) if now else datetime.now(timezone.utc)
    return max(0, (current - parse(iso)).days)


def coverage_line(
    runs: list[ConnectorRun],
    entries: dict[str, Any] | None = None,
    now: str | None = None,
) -> str:
    """One compact Briefing line.  Never says "all clear" for a degraded scope."""
    if not runs:
        return "Coverage: no required source scopes configured."
    entries = entries or {}
    gaps: list[str] = []
    for run in runs:
        scored = run
        if run.coverage_gap:
            gaps.append(f"{run.connector} {run.coverage_gap}")
        if run.status() != "complete":
            gaps.append(run.describe())
        since = (entries.get(run.connector) or {}).get("failing_since")
        if since and scored.status() in _FAILING:
            days = _days_since(since, now)
            if days >= CHRONIC_GAP_DAYS:
                gaps.append(f"{run.connector} failing {days} days")
    if not gaps:
        return "Coverage: all required sources checked."
    expected_skips = [run for run in runs if run.status() == "expected_skip"]
    if expected_skips and len(expected_skips) < len(runs):
        skip_notes = "; ".join(run.describe() for run in expected_skips)
        other_gaps = [gap for gap in gaps if not gap.startswith(
            tuple(run.connector + " expected skip" for run in expected_skips)
        )]
        if not other_gaps:
            return (
                f"Coverage: {skip_notes}; all required sources checked "
                "(applicable scopes only)."
            )
    unique = list(dict.fromkeys(gaps))
    return "Coverage: " + "; ".join(unique) + " — no all-clear for these scopes."


def runs_from_store(data: dict[str, Any]) -> list[ConnectorRun]:
    """Rebuild each connector's *last* run from the persisted store."""
    runs: list[ConnectorRun] = []
    for name, entry in sorted((data.get("connectors") or {}).items()):
        last = (entry or {}).get("last_run") or {}
        scopes = [
            ScopeResult(s.get("scope", "?"), s.get("status", "complete"),
                        int(s.get("records", 0) or 0), s.get("reason", ""),
                        s.get("key", ""), bool(s.get("change_complete", True)))
            for s in last.get("scopes", [])
        ]
        run = ConnectorRun(
            connector=name, records=int(last.get("records", 0) or 0),
            rejected=int(last.get("rejected", 0) or 0),
            rejection_reasons=list(last.get("reasons", [])),
            error=last.get("error"), scopes=scopes, elapsed=0.0,
            anomaly=last.get("status") == "anomaly",
            run_id=last.get("run_id"),
            window_start=last.get("window_start"),
            window_end=last.get("window_end"),
            scope_revision=str(last.get("scope_revision") or ""),
            coverage_gap=str(last.get("coverage_gap") or ""),
            verified_application=bool(last.get("verified_application")),
            cursor=last.get("cursor"),
            cursor_binding=last.get("cursor_binding"),
            full_listings=last.get("full_listings"),
        )
        runs.append(run)
    return runs


def _gap_bounds(gap: str) -> tuple[datetime, datetime] | None:
    if gap == "no prior verified coverage":
        return None
    match = re.fullmatch(r"explicit gap (.+?) to (.+)", gap)
    if match is None:
        return None
    try:
        start = datetime.fromisoformat(match.group(1).replace("Z", "+00:00"))
        end = datetime.fromisoformat(match.group(2).replace("Z", "+00:00"))
    except ValueError:
        return None
    if start.tzinfo is None or end.tzinfo is None or end <= start:
        return None
    return start, end


def _remaining_gap_after_application(
    gap: str,
    window_start: str,
    window_end: str,
) -> str:
    if gap == "no prior verified coverage":
        return ""
    bounds = _gap_bounds(gap)
    if bounds is None:
        return gap
    try:
        covered_start = datetime.fromisoformat(window_start.replace("Z", "+00:00"))
        covered_end = datetime.fromisoformat(window_end.replace("Z", "+00:00"))
    except ValueError:
        return gap
    if covered_start.tzinfo is None or covered_end.tzinfo is None:
        return gap
    gap_start, gap_end = bounds
    if covered_start > gap_start or covered_end <= gap_start:
        return gap
    if covered_end >= gap_end:
        return ""
    return (
        f"explicit gap {covered_end.strftime('%Y-%m-%dT%H:%M:%SZ')} "
        f"to {gap_end.strftime('%Y-%m-%dT%H:%M:%SZ')}"
    )


def bind_run_coverage(
    connector_names: list[str],
    *,
    run_id: str,
    attempt: int,
    descriptor_sha256: str,
    expected_revisions: dict[str, str],
    store: CoverageStore | None = None,
) -> None:
    """Bind Coverage rows only when the pre-publication revisions still match."""
    owner = store or CoverageStore()

    def bind(data: dict[str, Any]) -> None:
        for name in connector_names:
            entry = data["connectors"].get(name)
            last = entry.get("last_run") if isinstance(entry, dict) else None
            if not isinstance(last, dict):
                raise ValueError(f"Coverage binding missing connector {name!r}")
            expected = expected_revisions.get(name)
            if (
                not isinstance(expected, str)
                or len(expected) != 64
                or owner._row_revision(last) != expected
            ):
                raise ValueError(
                    f"Coverage row changed before run binding for connector {name!r}"
                )
            last["run_id"] = run_id
            last["attempt"] = attempt
            last["descriptor_sha256"] = descriptor_sha256
    owner.merge(bind)



def check_personal_archive(root: Path, local: Path, *, timeout: float = 25) -> str | None:
    """Check an installed and locally enrolled archive without discovery or baseline changes."""
    import subprocess
    import sys

    from lib.light_mode import host_id

    scripts = root / "scripts"
    if not (scripts / "mychronicles.py").is_file():
        return None
    failure = "archive check failed"
    enrollment = local / "mychronicles_enrollment.json"
    try:
        before = enrollment.lstat()
    except FileNotFoundError:
        return None
    except OSError:
        return failure
    try:
        if (not stat.S_ISREG(before.st_mode) or before.st_nlink != 1
                or getattr(before, "st_file_attributes", 0) & 0x400 or before.st_size > 4096):
            return failure
        flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0) | getattr(os, "O_BINARY", 0)
        with os.fdopen(os.open(enrollment, flags), "rb") as stream:
            opened = os.fstat(stream.fileno())
            if (opened.st_dev, opened.st_ino, opened.st_mode, opened.st_nlink) != (
                before.st_dev, before.st_ino, before.st_mode, before.st_nlink,
            ):
                return failure
            raw = stream.read(4097)
        body = json.loads(raw)
        if (len(raw) > 4096 or not isinstance(body, dict) or type(body.get("enabled")) is not bool
                or not isinstance(body.get("host"), str) or not body["host"].strip()):
            return failure
        if not body["enabled"] or body["host"] != host_id():
            return None
    except (OSError, ValueError):
        return failure
    try:
        result = subprocess.run(
            [sys.executable, "-B", "-c", "import json; from mychronicles import catchup_coverage; "
             "print(json.dumps(catchup_coverage()))"],
            cwd=scripts, env={**os.environ, "ARTHA_LOCAL_DIR": str(local)},
            capture_output=True, text=True, timeout=timeout, check=True,
        )
        value = json.loads(result.stdout)
        if (isinstance(value, str) and value.startswith("MyChronicles checked locally (")
                and len(value) <= 1500 and value.isprintable()):
            return value
    except (OSError, ValueError, subprocess.SubprocessError):
        pass
    return failure


def line_from_store(store: "CoverageStore | None" = None, now: str | None = None,
                    *, archive_result: str | None = None, archive_check_requested: bool = False,
                    current_run_id: str | None | object = _MISSING_RUN_ID,
                    committed_data: dict[str, Any] | None = None, history=None,
                    last_catch_up: str | None = None) -> str:
    """Briefing coverage line from the persisted last fetch, with its age.

    Never claims coverage when no fetch is on record, and always states how old
    the fetch is — a Digest must not imply that sources were just checked.
    """
    store = store or CoverageStore()
    recorded = recorded_catch_up(history, last_catch_up)
    if recorded:
        # Shared history replaces the local ledger, which is then neither read nor trusted.
        data, current_run_id = {}, None
    else:
        data = committed_data if committed_data is not None else store.load()
    rss_notices = store.rss_loss_notices(data)
    # Only the result supplied by this run can establish a current archive check.
    archive = "MyChronicles"
    local = Path(os.environ.get("ARTHA_LOCAL_DIR") or Path.home() / ".artha-local").expanduser()
    configured = (local / "mychronicles_enrollment.json").exists()
    raw_entries = data.get("connectors", {})
    current = data.get("current_run") or {}
    inventory = current.get("inventory")
    run_id = current.get("run_id")
    if current_run_id is _MISSING_RUN_ID:
        current_run_id = store.current_run_id()
    run_id_matches_caller = (
        isinstance(current_run_id, str) and current_run_id == run_id
    )
    selection_verified = (
        isinstance(inventory, Mapping)
        and isinstance(run_id, str)
        and data.get("latest_record_run_id") == run_id
        and run_id_matches_caller
    )
    archived_only = raw_entries and all(
        name.casefold() == archive.casefold() for name in raw_entries
    )
    if (
        not isinstance(inventory, Mapping)
        or not isinstance(run_id, str)
        or data.get("latest_record_run_id") != run_id
        or not run_id_matches_caller
    ):
        entries: dict[str, Any] = {}
        selection_missing = bool(
            isinstance(inventory, Mapping) or (raw_entries and not archived_only)
        )
    else:
        selected_set = {str(name) for name in inventory}
        entries = {name: entry for name, entry in raw_entries.items() if name in selected_set}
        for name in selected_set:
            entry = entries.get(name) or {}
            last = entry.get("last_run") or {}
            if last.get("run_id") != run_id:
                entries[name] = {
                    "last_run": {
                        "run_id": run_id,
                        "status": "unavailable",
                        "records": 0,
                        "rejected": 0,
                        "reasons": [],
                        "error": "current run outcome missing",
                        "scopes": [],
                    },
                }
                continue
            expected_scopes = inventory[name] if isinstance(inventory[name], list) else []
            recorded_keys = {scope.get("key") for scope in last.get("scopes", [])}
            missing = [scope for scope in expected_scopes if scope.get("key") not in recorded_keys]
            if missing:
                last["error"] = "current run scope inventory incomplete"
                last["scopes"] = [
                    *last.get("scopes", []),
                    *[
                        {
                            "scope": scope.get("scope", "?"),
                            "key": scope.get("key", ""),
                            "status": "unavailable",
                            "records": 0,
                            "reason": "current run outcome missing",
                        }
                        for scope in missing
                    ],
                ]
        selection_missing = False
    archive_recorded = any(
        name.casefold() == archive.casefold() for name in raw_entries
    )
    scoped_data = dict(data)
    scoped_data["connectors"] = entries
    runs = [run for run in runs_from_store(scoped_data) if run.connector.casefold() != archive.casefold()]
    if selection_verified:
        skips = {
            name: entry for name, entry in raw_entries.items()
            if name not in entries and isinstance(entry, dict)
            and isinstance(entry.get("last_run"), dict)
            and entry["last_run"].get("run_id") == run_id
            and entry["last_run"].get("status") == "expected_skip"
        }
        runs.extend(run for run in runs_from_store({"connectors": skips})
                    if run.connector.casefold() != archive.casefold())
    if (
        not recorded and not runs and not configured and not archive_recorded and not archive_result
        and not selection_missing
    ):
        body = "Coverage: no fetch recorded — sources were not checked in this Catch-up."
    elif recorded:
        body = _recorded_line(recorded, now)
    elif selection_missing or (raw_entries and not selection_verified and not archived_only):
        body = "Coverage: incomplete: current run selection not verified; no all-clear."
    else:
        body = coverage_line(runs, entries, now=now)
    if rss_notices:
        body = body.rstrip(".") + "; " + "; ".join(rss_notices.values()) + "."
    if configured or archive_recorded or archive_result:
        reason = "local enrollment and baseline unavailable" if archive_check_requested else "no current scope check"
        message = archive_result or f"{archive} skipped ({reason})"
        if not runs and not recorded:
            message += "; no other fetch recorded"
        clean = "Coverage: all required sources checked"
        if body == clean + ".":
            body = f"Coverage: {message} — no all-clear for this scope."
        elif body.startswith(clean + ":"):
            body = f"Coverage: {message}; {body.removeprefix('Coverage: ').rstrip('.')} — no all-clear for {archive}."
        else:
            body = body.replace("Coverage: ", f"Coverage: {message}; ", 1)

    stamp = data.get("generated_at")
    label = "fetched"
    if recorded:
        stamp = _position_text(recorded["at"]) if recorded["at"] else None
        succeeded = not recorded["unknown"] and not recorded["legacy"] and any(
            status in _READ_STATUSES for status, _ in recorded["sources"].values())
        label = "fetched" if succeeded else "Catch-up"
    if stamp:
        try:
            current = datetime.fromisoformat((now or datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"))
                                             .replace("Z", "+00:00"))
            hours = max(0.0, (current - datetime.fromisoformat(stamp.replace("Z", "+00:00"))).total_seconds() / 3600)
            age = "under 1h ago" if hours < 1 else (f"{int(hours)}h ago" if hours < 48 else f"{int(hours // 24)} days ago")
            return body.replace("Coverage:", f"Coverage ({label} {age}):", 1)
        except ValueError:
            pass
    return body


def _entry_revision(entry: dict[str, Any]) -> str:
    canonical = {key: value for key, value in entry.items() if key != "revision"}
    body = json.dumps(canonical, sort_keys=True, separators=(",", ":"),
                      ensure_ascii=False)
    return hashlib.sha256(body.encode("utf-8")).hexdigest()


__all__ = [
    "ANOMALY_MIN_NONZERO", "ANOMALY_WINDOW", "CHRONIC_GAP_DAYS", "HISTORY_LIMIT",
    "CALENDAR_DESTINATION_FIELDS", "CalendarScopeGrant", "CalendarScopeRequest",
    "ConnectorRun", "CoverageCollector", "CoverageStore", "NativeScopeDecision", "ScopeResult",
    "calendar_scope_request", "confirm_calendar_scope", "configured_inventory", "coverage_line",
    "default_path", "line_from_store", "report_cursor", "report_cursor_reset",
    "report_deleted_collection", "report_delta", "report_full_listing", "report_scope",
    "runs_from_store", "volume_anomaly", "PipelineSnapshotError",
]
