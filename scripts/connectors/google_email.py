"""
scripts/connectors/google_email.py — Gmail connector handler (standalone).

Fetches Gmail messages via the Google API. All MIME parsing and API logic
is self-contained — no dependency on the legacy gmail_fetch.py script.

Handler contract: implements fetch() and health_check() per connectors/base.py.

Ref: supercharge-reloaded.md §1.4
"""
from __future__ import annotations

import base64
import hashlib
import json
import math
import sys
import os
import re
import subprocess
import time
import threading
from concurrent.futures import ThreadPoolExecutor
from collections import Counter
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from typing import Any, Callable, Dict, Iterator, Mapping, Optional

_SCRIPTS_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _SCRIPTS_DIR not in sys.path:
    sys.path.insert(0, _SCRIPTS_DIR)

_ADMISSION_MAX_PAGES = 20
_ADMISSION_MAX_RAW_BYTES = 16 * 1024 * 1024
GMAIL_PAGE_SIZE = 100
GMAIL_MAX_RECORDS = 1000
GMAIL_REQUEST_TIMEOUT_SECONDS = 15.0
GMAIL_ADMISSION_TIMEOUT_SECONDS = 90.0
_GMAIL_WORKERS = 4
_GMAIL_BATCH = 16
_METADATA_HEADERS = ["Subject", "From", "To", "Cc", "Bcc", "Delivered-To", "Date"]
_REQUEST_WORKER_FLAG = "--bounded-request-worker"
_REQUEST_OUTPUT_LIMIT = 32 * 1024 * 1024
_VERIFIED_ACCOUNT: str | None = None
@dataclass(frozen=True)
class _ProfileProof:
    key: object
    account: str
    binding: str
    digest: str
    revision: str
    profile: dict[str, Any]


_RUN_AUTH: _ProfileProof | None = None
_RUN_CURSOR: dict[str, Any] | None = None
_RUN_KEY: object = None
_RUN_LOCK = threading.RLock()
_PLAN_LOCK = threading.RLock()
_LISTED_MESSAGES: set[str] = set()
_ADMITTED_MESSAGES: set[str] = set()
_DESTINATION_FIELDS = (
    "id", "source", "subject", "from", "to", "date_iso", "body", "snippet", "labels",
)


@dataclass(frozen=True)
class MessageIdListing:
    message_ids: list[str]
    cursor: str | None
    complete: bool
    truncation_reason: str | None = None

    def __iter__(self):
        yield self.message_ids
        yield self.cursor


def _admission_deadline(deadline: float | None) -> float:
    if deadline is None:
        return time.monotonic() + GMAIL_ADMISSION_TIMEOUT_SECONDS
    if (isinstance(deadline, bool) or not isinstance(deadline, (int, float))
            or not math.isfinite(deadline)):
        raise ValueError("Gmail admission deadline must be a monotonic timestamp")
    return float(deadline)


def _set_request_timeout(request: Any, timeout: float) -> None:
    transport = getattr(request, "http", None)
    if transport is None:
        return
    for candidate in (transport, getattr(transport, "http", None)):
        if candidate is not None:
            try:
                setattr(candidate, "timeout", timeout)
            except (AttributeError, TypeError):
                pass


def _request_worker_command() -> list[str]:
    return [sys.executable, "-B", os.path.abspath(__file__), _REQUEST_WORKER_FLAG]


def _provider_request(service: Any, operation: str, arguments: dict[str, Any]) -> Any:
    if operation == "getProfile":
        return service.users().getProfile(**arguments)
    if operation == "messages.list":
        return service.users().messages().list(**arguments)
    if operation == "messages.get":
        return service.users().messages().get(**arguments)
    if operation == "history.list":
        return service.users().history().list(**arguments)
    raise ValueError("Gmail request operation is not supported")


def _batch_requests(ids: list[str], format_: str, deadline: float) -> list[Any]:
    if not ids:
        return []
    groups = [ids[index:index + _GMAIL_BATCH] for index in range(0, len(ids), _GMAIL_BATCH)]
    def request(group: list[str]) -> Any:
        return _request_with_retry("messages.batch", {
            "userId": "me", "ids": group, "format": format_,
        }, deadline=deadline, context=f"gmail.batch.{format_}")
    with ThreadPoolExecutor(max_workers=_GMAIL_WORKERS) as executor:
        responses = list(executor.map(request, groups))
    results = []
    for response in responses:
        if not isinstance(response, list) or len(response) != len(groups[len(results)]):
            raise ValueError("Gmail batch response is invalid")
        results.extend([response])
    return [item for group in results for item in group]


def _batch_requests_stream(ids: list[str], format_: str, deadline: float) -> Iterator[tuple[list[str], list[Any]]]:
    groups = [ids[index:index + _GMAIL_BATCH] for index in range(0, len(ids), _GMAIL_BATCH)]
    if not groups:
        return
    def request(group: list[str]) -> list[Any]:
        return _batch_requests(group, format_, deadline)
    with ThreadPoolExecutor(max_workers=_GMAIL_WORKERS) as executor:
        for group, response in zip(groups, executor.map(request, groups)):
            if not isinstance(response, list) or len(response) != len(group):
                raise ValueError("Gmail batch response is invalid")
            yield group, response


def _begin_listing() -> None:
    global _RUN_KEY, _RUN_AUTH, _RUN_CURSOR, _VERIFIED_ACCOUNT
    _LISTED_MESSAGES.clear()
    _ADMITTED_MESSAGES.clear()
    _HELD_SENDERS.clear()
    key = _run_key()
    if key is None or key != _RUN_KEY:
        _RUN_KEY = key
        _RUN_AUTH = None
        _RUN_CURSOR = None
        _VERIFIED_ACCOUNT = None


def _run_key() -> object:
    from lib.connector_coverage import CoverageStore
    store = CoverageStore()
    claim = store.current_run_claim()
    return (str(store.path), claim) if claim else None


def _proof_selection(key: object) -> tuple[str, str] | None:
    if key is None:
        return None
    try:
        fetch = _current_binding()
    except PermissionError:
        raise PermissionError("Gmail binding unavailable") from None
    account = str(fetch.get("account_ref", "")).strip().casefold()
    if not account:
        raise PermissionError("Gmail account selection unavailable")
    return account, _binding_digest(fetch)


def _dispatch_selection() -> tuple[tuple[str, int] | None, str | None]:
    key = _run_key()
    claim = key[1] if isinstance(key, tuple) and len(key) == 2 else None
    if not isinstance(claim, tuple) or len(claim) != 2:
        return None, None
    try:
        return claim, _binding_digest(_current_binding())
    except PermissionError:
        raise PermissionError("Gmail binding unavailable") from None


def _verify_worker_selection(envelope: Mapping[str, Any]) -> None:
    try:
        claim, binding = _dispatch_selection()
    except PermissionError:
        raise
    supplied_claim = envelope.get("claim")
    supplied_binding = envelope.get("binding_digest")
    if claim is None and supplied_claim is None and supplied_binding is None:
        return
    if (not isinstance(supplied_claim, list) or len(supplied_claim) != 2
            or not isinstance(supplied_claim[0], str) or type(supplied_claim[1]) is not int
            or not isinstance(supplied_binding, str) or not re.fullmatch("[a-f0-9]{64}", supplied_binding)):
        raise PermissionError("Gmail selection unavailable")
    if tuple(supplied_claim) != claim:
        raise PermissionError("Gmail claim changed")
    if supplied_binding != binding:
        raise PermissionError("Gmail binding changed")


def _credential_revision() -> str:
    from lib.gmail_admission import current_revision
    return current_revision()


def _remember_listing(message_ids: list[str]) -> None:
    valid = {message_id for message_id in message_ids if isinstance(message_id, str) and message_id}
    _LISTED_MESSAGES.update(valid)
    _update_plan(listed=valid)


def _remember_account(account: str) -> None:
    global _VERIFIED_ACCOUNT
    if _VERIFIED_ACCOUNT is not None and _VERIFIED_ACCOUNT != account:
        _LISTED_MESSAGES.clear()
        _ADMITTED_MESSAGES.clear()
    _VERIFIED_ACCOUNT = account


def _binding_digest(fetch: Mapping[str, Any]) -> str:
    return hashlib.sha256(json.dumps(dict(fetch), sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def _plan_path(store: Any, run_id: str, attempt: int) -> Any:
    digest = hashlib.sha256(f"{run_id}:{attempt}".encode()).hexdigest()
    return store.path.with_name(f"gmail-admission-{digest}.json")


@contextmanager
def _plan_fence(path: Any, *, shared: bool = False) -> Iterator[None]:
    from catchup_core.session_lock import SessionBusy, publication_fence
    deadline = time.monotonic() + 2.0
    while True:
        try:
            with publication_fence(path, shared=shared):
                yield
            return
        except SessionBusy:
            if time.monotonic() >= deadline:
                raise
            time.sleep(0.01)


def _current_binding() -> dict[str, Any]:
    import pipeline
    from catchup_core.admitted_ingest import owner_recipients
    from lib.capability_scope import canonical_handler_identity
    from lib.connector_coverage import gmail_scope
    entry = pipeline._current_connector_binding({}, "gmail")
    if not isinstance(entry, dict) or entry.get("enabled") is not True:
        raise PermissionError("Gmail connector binding unavailable")
    if canonical_handler_identity(entry, kind="connector") != "connectors.google_email":
        raise PermissionError("Gmail connector handler changed")
    fetch = entry.get("fetch")
    if not isinstance(fetch, dict) or not isinstance(fetch.get("admission"), Mapping):
        raise PermissionError("Gmail admission policy unavailable")
    try:
        owner_recipients(fetch["admission"])
    except ValueError as exc:
        raise PermissionError(str(exc)) from None
    gmail_scope(fetch, outer=entry)
    return fetch


def metadata_admission_claim() -> tuple[str, int] | None:
    from lib.connector_coverage import CoverageStore
    return CoverageStore().current_run_claim()


def _read_plan(fetch: Mapping[str, Any]) -> dict[str, Any]:
    from lib.connector_coverage import CoverageStore
    store = CoverageStore()
    claim = store.current_run_claim()
    if claim is None:
        raise PermissionError("Gmail frozen run plan unavailable")
    run_id, attempt = claim
    path = _plan_path(store, run_id, attempt)
    with _plan_fence(store.path, shared=True):
        if store.current_run_claim() != claim:
            raise PermissionError("Gmail run changed")
        try:
            return _decode_plan(fetch, path, run_id, attempt)
        except PermissionError:
            raise
        except OSError:
            raise PermissionError("Gmail frozen run plan unavailable") from None


def _decode_plan(fetch: Mapping[str, Any], path: Any, run_id: str, attempt: int) -> dict[str, Any]:
    with path.open("rb") as stream:
        raw = stream.read(256 * 1024 + 1)
    if len(raw) > 256 * 1024:
        raise PermissionError("Gmail frozen run plan is too large")
    try:
        plan = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError):
        raise PermissionError("Gmail frozen run plan invalid") from None
    if (
        not isinstance(plan, dict) or plan.get("schema") != "artha.gmail-admission.v1"
        or plan.get("run_id") != run_id or plan.get("attempt") != attempt
        or plan.get("binding_digest") != _binding_digest(fetch)
        or plan.get("account") != str(fetch.get("account_ref", "")).strip().casefold()
        or not isinstance(plan.get("listed_ids"), list) or not isinstance(plan.get("admitted_ids"), list)
        or not all(isinstance(value, str) and value for value in plan["listed_ids"] + plan["admitted_ids"])
        or ("admissions" in plan and not isinstance(plan["admissions"], dict))
    ):
        raise PermissionError("Gmail frozen run plan changed")
    _window(plan.get("window_start"), plan.get("window_end"))
    return plan


def _window_bounds(start: object, end: object) -> tuple[datetime, datetime]:
    try:
        lower = datetime.fromisoformat(str(start).replace("Z", "+00:00"))
        upper = datetime.fromisoformat(str(end).replace("Z", "+00:00"))
    except (TypeError, ValueError):
        raise PermissionError("Gmail frozen window unavailable") from None
    if lower.tzinfo is None or upper.tzinfo is None or upper <= lower:
        raise PermissionError("Gmail frozen window unavailable")
    return lower, upper


def _window(start: object, end: object) -> tuple[str, str]:
    """Convert a frozen (start, end] interval to Gmail's exclusive whole-second bounds."""
    lower, upper = _window_bounds(start, end)
    return str(int(lower.timestamp())), str(int(upper.timestamp()) + 1)


def _same_frozen_lower(since: str, frozen: datetime) -> bool:
    """Compare exact UTC instants; only timezone spelling is normalized."""
    requested = datetime.fromisoformat(since.replace("Z", "+00:00"))
    if requested.tzinfo is None:
        raise ValueError("Gmail lower bound must be timezone-aware")
    requested = requested.astimezone(timezone.utc)
    frozen = frozen.astimezone(timezone.utc)
    return requested == frozen


def _listing_query(since: str, query: str = "", *, until: str = "", before: str = "",
                   label_filter: str = "") -> str:
    lower_query = _since_to_query(since)
    try:
        plan = _read_plan(_current_binding())
    except (OSError, PermissionError):
        plan = None
    if plan is not None:
        frozen_lower, frozen_upper = _window_bounds(plan["window_start"], plan["window_end"])
        if not _same_frozen_lower(since, frozen_lower):
            raise PermissionError("Gmail listing window changed")
    upper_query = ""
    requested_upper = None
    if until:
        try:
            lower, upper = _window(since, until)
            lower_query, upper_query = f"after:{lower}", f"before:{upper}"
            requested_upper = _window_bounds(since, until)[1]
        except (PermissionError, TypeError, ValueError) as exc:
            raise ValueError("Gmail upper bound is invalid") from exc
    if before:
        try:
            lower, upper = _window(since, before)
            bound = _window_bounds(since, before)[1]
        except (PermissionError, TypeError, ValueError) as exc:
            raise ValueError("Gmail upper bound is invalid") from exc
        if requested_upper is not None and requested_upper != bound:
            raise PermissionError("Gmail listing window changed")
        lower_query, upper_query = f"after:{lower}", f"before:{upper}"
        requested_upper = bound
    if plan is not None:
        lower, upper = _window(plan["window_start"], plan["window_end"])
        if requested_upper is not None and requested_upper != frozen_upper:
            raise PermissionError("Gmail listing window changed")
        lower_query, upper_query = f"after:{lower}", f"before:{upper}"
    parts = [lower_query]
    if upper_query:
        parts.append(upper_query)
    if query:
        parts.append(f"({query})")
    if label_filter:
        parts.append(f"label:{label_filter}")
    return " ".join(parts)


def publish_run_plan(fetch: Mapping[str, Any], window_start: str, window_end: str, *,
                     expected_claim: tuple[str, int] | None = None) -> None:
    from lib.connector_coverage import CoverageStore
    from lib.state_writer import write_atomic
    store = CoverageStore()
    claim = store.current_run_claim()
    if claim is None:
        raise PermissionError("Gmail run identity unavailable")
    if expected_claim is not None and claim != expected_claim:
        raise PermissionError("Gmail run changed")
    _window(window_start, window_end)
    run_id, attempt = claim
    path = _plan_path(store, run_id, attempt)
    with _plan_fence(store.path):
        if store.current_run_claim() != claim:
            raise PermissionError("Gmail run changed")
        plan = {
            "schema": "artha.gmail-admission.v1", "run_id": run_id, "attempt": attempt,
            "binding_digest": _binding_digest(fetch),
            "account": str(fetch.get("account_ref", "")).strip().casefold(),
            "window_start": window_start, "window_end": window_end,
            "listed_ids": [], "admitted_ids": [], "admissions": {},
        }
        result = write_atomic(path, json.dumps(plan, sort_keys=True), durable=True)
        if getattr(result, "uncertain", False):
            raise PermissionError("Gmail frozen plan publication outcome is uncertain")
        if not result.success:
            raise PermissionError("Gmail frozen plan publication failed")
        os.chmod(path, 0o600)


def _internal_date(value: object) -> str | None:
    if type(value) is int:
        value = str(value)
    if not isinstance(value, str) or not re.fullmatch(r"-?[0-9]+", value):
        return None
    try:
        datetime(1970, 1, 1, tzinfo=timezone.utc) + timedelta(milliseconds=int(value))
    except (ValueError, OverflowError, OSError):
        return None
    return value


def _in_frozen_window(plan: Mapping[str, Any], value: object) -> bool:
    internal_date = _internal_date(value)
    if internal_date is None:
        return False
    try:
        lower, upper = _window_bounds(plan.get("window_start"), plan.get("window_end"))
    except PermissionError:
        return False
    received = datetime(1970, 1, 1, tzinfo=timezone.utc) + timedelta(milliseconds=int(internal_date))
    return lower < received <= upper


def _admission_matches(plan: Mapping[str, Any], message_id: str) -> bool:
    if message_id not in plan["admitted_ids"] or message_id not in plan["listed_ids"]:
        return False
    record = plan.get("admissions", {}).get(message_id)
    return (
        isinstance(record, dict) and record.get("run_id") == plan["run_id"]
        and type(record.get("attempt")) is int and record["attempt"] == plan["attempt"]
        and _in_frozen_window(plan, record.get("internal_date"))
    )


def _update_plan(*, listed: set[str] | None = None, admitted: str | None = None,
                 admission_record: Mapping[str, Any] | None = None, reason_out: dict[str, str] | None = None,
                 admissions: Mapping[str, Mapping[str, Any]] | None = None) -> bool:
    from lib.connector_coverage import CoverageStore
    from lib.state_writer import write_atomic
    try:
        fetch = _current_binding()
        plan = _read_plan(fetch)
    except (OSError, PermissionError):
        if reason_out is not None:
            reason_out["reason"] = "metadata_admission_plan_unavailable"
        return False
    if admitted is not None and (
        admitted not in plan["listed_ids"] or not isinstance(admission_record, Mapping)
        or admission_record.get("run_id") != plan["run_id"]
        or type(admission_record.get("attempt")) is not int
        or admission_record["attempt"] != plan["attempt"]
        or not _in_frozen_window(plan, admission_record.get("internal_date"))
    ):
        if reason_out is not None:
            reason_out["reason"] = "metadata_admission_record_invalid"
        return False
    if admissions is not None and any(
        mid not in plan["listed_ids"] or not isinstance(record, Mapping)
        or record.get("run_id") != plan["run_id"] or type(record.get("attempt")) is not int
        or record["attempt"] != plan["attempt"] or not _in_frozen_window(plan, record.get("internal_date"))
        for mid, record in admissions.items()
    ):
        if reason_out is not None:
            reason_out["reason"] = "metadata_admission_record_invalid"
        return False
    store = CoverageStore()
    claim = (plan["run_id"], plan["attempt"])
    path = _plan_path(store, *claim)
    with _plan_fence(store.path):
        if store.current_run_claim() != claim:
            if reason_out is not None:
                reason_out["reason"] = "metadata_admission_claim_changed"
            return False
        plan = _decode_plan(fetch, path, *claim)
        if admitted is not None and (
            admitted not in plan["listed_ids"]
            or not _in_frozen_window(plan, admission_record.get("internal_date"))
        ):
            if reason_out is not None:
                reason_out["reason"] = "metadata_admission_record_invalid"
            return False
        if admissions is not None and any(
            mid not in plan["listed_ids"] or not isinstance(record, Mapping)
            or record.get("run_id") != plan["run_id"] or type(record.get("attempt")) is not int
            or record["attempt"] != plan["attempt"] or not _in_frozen_window(plan, record.get("internal_date"))
            for mid, record in admissions.items()
        ):
            if reason_out is not None:
                reason_out["reason"] = "metadata_admission_record_invalid"
            return False
        if listed:
            plan["listed_ids"] = sorted(set(plan["listed_ids"]) | listed)
        if admitted is not None:
            plan["admitted_ids"] = sorted(set(plan["admitted_ids"]) | {admitted})
            plan.setdefault("admissions", {})[admitted] = dict(admission_record)
        if admissions:
            plan["admitted_ids"] = sorted(set(plan["admitted_ids"]) | set(admissions))
            plan.setdefault("admissions", {}).update({mid: dict(record) for mid, record in admissions.items()})
        result = write_atomic(path, json.dumps(plan, sort_keys=True), durable=True)
        if getattr(result, "uncertain", False):
            if reason_out is not None:
                reason_out["reason"] = "metadata_admission_publication_uncertain"
            return False
        if not result.success:
            if reason_out is not None:
                reason_out["reason"] = "metadata_admission_persistence_failed"
            return False
        os.chmod(path, 0o600)
    return True


def record_metadata_admission(message_id: str, metadata: Mapping[str, Any] | None = None, *,
                              run_id: str | None = None, attempt: int | None = None,
                              reason_out: dict[str, str] | None = None) -> bool:
    with _PLAN_LOCK:
        return _record_metadata_admission(message_id, metadata, run_id=run_id, attempt=attempt,
                                          reason_out=reason_out)


def _record_metadata_admission(message_id: str, metadata: Mapping[str, Any] | None, *,
                               run_id: str | None, attempt: int | None,
                               reason_out: dict[str, str] | None) -> bool:
    from catchup_core.admitted_ingest import classify_metadata
    def refuse(reason: str) -> bool:
        if reason_out is not None:
            reason_out["reason"] = reason
        return False
    if not isinstance(message_id, str) or not message_id or not isinstance(metadata, Mapping):
        return refuse("metadata_admission_input_invalid")
    if metadata.get("id") != message_id:
        return refuse("metadata_admission_identity_changed")
    if (run_id is None) != (attempt is None):
        return refuse("metadata_admission_claim_invalid")
    claim = metadata_admission_claim()
    if claim is None or (run_id is not None and claim != (run_id, attempt)):
        return refuse("metadata_admission_claim_invalid")
    internal_date = _internal_date(metadata.get("internal_date", metadata.get("internalDate")))
    if internal_date is None:
        return refuse("metadata_admission_internal_date_invalid")
    try:
        fetch = _current_binding()
        policy = fetch["admission"]
        subjects = fetch.get("subjects")
        account = str(fetch.get("account_ref", "")).strip().casefold()
        if classify_metadata(metadata, {**policy, "subjects": tuple(subjects)}, account) is not None:
            return refuse("metadata_admission_policy_hold")
    except (OSError, PermissionError, TypeError, ValueError):
        return refuse("metadata_admission_policy_unavailable")
    if not _update_plan(admitted=message_id, admission_record={
        "run_id": claim[0], "attempt": claim[1], "internal_date": internal_date,
    }, reason_out=reason_out):
        return refuse(reason_out.get("reason", "metadata_admission_unavailable") if reason_out is not None
                      else "metadata_admission_unavailable")
    _ADMITTED_MESSAGES.add(message_id)
    return True


def _record_metadata_batch(metadata: Mapping[str, Mapping[str, Any]]) -> dict[str, str]:
    from catchup_core.admitted_ingest import classify_metadata
    if not metadata:
        return {}
    claim = metadata_admission_claim()
    if claim is None:
        return {mid: "metadata_admission_claim_invalid" for mid in metadata}
    try:
        fetch = _current_binding()
        policy = fetch["admission"]
        account = str(fetch.get("account_ref", "")).strip().casefold()
        subjects = tuple(fetch.get("subjects") or ())
    except (OSError, PermissionError, TypeError, ValueError):
        return {mid: "metadata_admission_policy_unavailable" for mid in metadata}
    records = {}
    reasons = {}
    for mid, item in metadata.items():
        internal = _internal_date(item.get("internal_date", item.get("internalDate")))
        if item.get("id") != mid or internal is None:
            reasons[mid] = "metadata_admission_internal_date_invalid"
        elif classify_metadata(item, {**policy, "subjects": subjects}, account) is not None:
            reasons[mid] = "metadata_admission_policy_hold"
        else:
            records[mid] = {"run_id": claim[0], "attempt": claim[1], "internal_date": internal}
    if records:
        detail: dict[str, str] = {}
        if not _update_plan(admissions=records, reason_out=detail):
            for mid in records:
                reasons[mid] = detail.get("reason", "metadata_admission_unavailable")
        else:
            _ADMITTED_MESSAGES.update(records)
    return reasons


class _GmailProviderError(Exception):
    def __init__(self, status: int | None, retry_after: str | None = None) -> None:
        super().__init__("Gmail provider request failed")
        if status is not None:
            self.resp = SimpleNamespace(status=status)
        if retry_after is not None:
            self.headers = {"Retry-After": retry_after}


class _GmailNamedError(PermissionError):
    def __init__(self, reason: str) -> None:
        message = ("Gmail " + reason.replace("_", " ") if reason in {
            "claim_changed", "binding_changed", "binding_unavailable", "selection_unavailable",
        } else reason)
        super().__init__(message)
        self.reason = reason


class _GmailWorkerExit(RuntimeError):
    reason = "gmail_worker_exit"

    def __init__(self) -> None:
        super().__init__("Gmail request worker exited")


def _worker_timeout(deadline: float | None) -> float:
    from lib.retry import request_timeout
    return request_timeout(GMAIL_REQUEST_TIMEOUT_SECONDS, deadline)


class _LateResultError(TimeoutError):
    def __init__(self) -> None:
        super().__init__("budget_exhausted: late_result_dropped")


def _execute_request(
        operation: str, arguments: dict[str, Any], *, deadline: float,
        context: str) -> Any:
    global _RUN_AUTH, _RUN_CURSOR, _VERIFIED_ACCOUNT
    if not isinstance(operation, str) or not isinstance(arguments, dict):
        raise ValueError("Gmail request description is invalid")
    key = _run_key()
    with _RUN_LOCK:
        if key != _RUN_KEY:
            _begin_listing()
        cached = _RUN_AUTH if key == _RUN_KEY else None
        try:
            selection = _proof_selection(key) if cached is not None else None
        except PermissionError:
            _RUN_AUTH = None
            _VERIFIED_ACCOUNT = None
            raise
        if cached is not None and selection is not None and (
                cached.key != key or cached.account != selection[0] or cached.binding != selection[1]):
            cached = None
            _RUN_AUTH = None
        if operation == "getProfile" and cached is not None and selection is not None \
                and _credential_revision() != cached.revision:
            raise PermissionError("credential_changed (credential_revision_changed)")
        cursor_lookup = operation == "getProfile" and context in {"gmail.profile", "gmail.admission.profile"}
        if cursor_lookup and _RUN_CURSOR is not None:
            return _RUN_CURSOR
        if operation == "getProfile" and not cursor_lookup and cached is not None and key is not None:
            return cached.profile
        if cached is None and operation != "getProfile":
            _execute_request("getProfile", {"userId": "me"}, deadline=deadline, context="gmail.admission.identity")
            cached = _RUN_AUTH
    try:
        return _invoke_worker(operation, arguments, deadline=deadline, context=context,
                              expected_digest=cached.digest if cached else None,
                              expected_revision=cached.revision if cached else None,
                              expected_selection=(cached.key[1], cached.binding) if cached and
                              isinstance(cached.key, tuple) and len(cached.key) == 2 else None)
    except _GmailProviderError:
        if operation == "getProfile" and context in {"gmail.profile", "gmail.admission.profile"}:
            with _RUN_LOCK:
                _RUN_CURSOR = {}
        raise


def _invoke_worker(operation: str, arguments: dict[str, Any], *, deadline: float,
                   context: str, expected_digest: str | None, expected_revision: str | None = None,
                   expected_selection: tuple[tuple[str, int] | None, str | None] | None = None) -> Any:
    global _RUN_AUTH, _RUN_CURSOR, _VERIFIED_ACCOUNT
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise TimeoutError("Gmail admission deadline exhausted")
    timeout = min(GMAIL_REQUEST_TIMEOUT_SECONDS, remaining)
    if not math.isfinite(timeout) or timeout <= 0:
        raise TimeoutError("Gmail admission request timeout is unavailable")
    from lib.bounded_process import run_bounded  # type: ignore[import]
    envelope = {"operation": operation, "arguments": arguments}
    try:
        dispatch = _dispatch_selection() if expected_selection is None else expected_selection
    except PermissionError:
        _RUN_AUTH = None
        _VERIFIED_ACCOUNT = None
        raise
    if dispatch[0] is not None and dispatch[1] is not None:
        envelope["claim"] = list(dispatch[0])
        envelope["binding_digest"] = dispatch[1]
    if expected_digest is not None:
        envelope["expected_digest"] = expected_digest
    if expected_revision is not None:
        envelope["expected_revision"] = expected_revision
    if operation == "messages.batch":
        envelope["deadline"] = deadline
    request_data = json.dumps(envelope, separators=(",", ":"), allow_nan=False).encode("utf-8")
    command = _request_worker_command()
    if command[-1:] == [_REQUEST_WORKER_FLAG]:
        command = [*command, f"--deadline={deadline}"]
    try:
        completed = run_bounded(
            command,
            timeout=timeout,
            deadline=deadline,
            cleanup_grace=1.0,
            input=request_data,
            stdout_limit=_REQUEST_OUTPUT_LIMIT,
            stderr_limit=128 * 1024,
        )
    except subprocess.TimeoutExpired as exc:
        if exc.stderr is None:
            exc.stderr = b""
        raise TimeoutError(f"Gmail admission request timed out: {context}") from exc
    if completed.returncode not in (0, 3) or completed.stdout_truncated or completed.stderr_truncated:
        raise RuntimeError("Gmail admission request worker failed")
    try:
        response = json.loads(completed.stdout.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise RuntimeError("Gmail admission request worker returned an invalid response") from exc
    if not isinstance(response, dict) or set(response) not in (
            {"ok", "result"}, {"ok", "error"}, {"ok", "result", "credential_digest"},
            {"ok", "result", "credential_digest", "credential_revision"},
            {"ok", "error", "reason"}):
        raise RuntimeError("Gmail admission request worker returned an invalid envelope")
    if response["ok"] is True and "result" in response:
        if operation == "getProfile" and context in {"gmail.profile", "gmail.admission.profile"}:
            with _RUN_LOCK:
                _RUN_CURSOR = dict(response["result"]) if isinstance(response["result"], Mapping) else {}
        elif operation == "getProfile" and context == "gmail.admission.identity":
            digest = response.get("credential_digest")
            if not isinstance(digest, str) or not re.fullmatch("[a-f0-9]{64}", digest):
                raise PermissionError("credential_unavailable")
            revision = response.get("credential_revision")
            if not isinstance(revision, str) or not re.fullmatch("[a-f0-9]{64}", revision):
                raise PermissionError("credential_revision_unavailable")
            result = response["result"]
            identity = result.get("emailAddress") if isinstance(result, Mapping) else None
            if not isinstance(identity, str) or "@" not in identity:
                raise PermissionError("Gmail credential account unavailable")
            key = _run_key()
            try:
                selection = _proof_selection(key)
                after = _dispatch_selection()
            except PermissionError as exc:
                _RUN_AUTH = None
                _VERIFIED_ACCOUNT = None
                if str(exc) == "Gmail binding unavailable":
                    raise
                raise PermissionError("Gmail binding changed") from None
            if dispatch[0] != after[0]:
                _RUN_AUTH = None
                _VERIFIED_ACCOUNT = None
                raise PermissionError("Gmail claim changed")
            if dispatch[1] != after[1]:
                _RUN_AUTH = None
                _VERIFIED_ACCOUNT = None
                raise PermissionError("Gmail binding changed")
            if selection is not None and identity.casefold() != selection[0]:
                raise PermissionError("Gmail account changed")
            with _RUN_LOCK:
                _RUN_AUTH = _ProfileProof(key, identity.casefold(), dispatch[1] or "",
                                          digest, revision, dict(result))
        return response["result"]
    error = response["error"] if "error" in response else None
    if response["ok"] is not False or not isinstance(error, dict):
        raise RuntimeError("Gmail admission request worker returned an invalid envelope")
    status = error.get("status")
    if isinstance(status, bool) or (status is not None and not isinstance(status, int)):
        raise RuntimeError("Gmail admission request worker returned an invalid status")
    if completed.returncode == 3 and status == 403:
        if response.get("reason") == "gmail_worker_exit":
            raise _GmailWorkerExit()
        if response.get("reason") in {"credential_changed", "credential_revision_changed",
                                      "credential_expired", "credential_unavailable"}:
            raise _GmailNamedError(response["reason"])
        if response.get("reason") in {"claim_changed", "binding_changed", "binding_unavailable",
                                      "selection_unavailable"}:
            raise _GmailNamedError(response["reason"])
        if operation == "getProfile" and context == "gmail.admission.identity" and status in (401, 403):
            raise PermissionError("Gmail identity unavailable")
        raise PermissionError("Gmail connector authority unavailable")
    if operation == "getProfile" and context == "gmail.admission.identity" and status in (429, 500, 502, 503, 504):
        raise _GmailProviderError(status, error.get("retry_after"))
    raise _GmailProviderError(status, error.get("retry_after"))


def _request_with_retry(
        operation: str, arguments: dict[str, Any], *,
        deadline: float, context: str) -> Any:
    from lib.retry import with_retry  # type: ignore[import]
    return with_retry(
        lambda: _execute_request(
            operation, arguments, deadline=deadline, context=context),
        context=context, deadline=deadline)


def _worker_authority(operation: str, arguments: dict[str, Any], authority: object = None) -> str:
    del authority
    if operation not in {"getProfile", "messages.list", "messages.get", "messages.batch", "history.list"}:
        raise ValueError("Gmail request operation is not supported")
    if arguments.get("userId") != "me":
        raise PermissionError("Gmail operation is not bound to the selected account")
    if operation == "messages.list" and not isinstance(arguments.get("q"), str):
        raise PermissionError("Gmail listing selection unavailable")
    if operation == "messages.get" and (
        not isinstance(arguments.get("id"), str) or not arguments["id"]
        or arguments.get("format") not in {"metadata", "full", "raw"}
    ):
        raise PermissionError("Gmail message selection unavailable")
    if operation == "messages.batch" and (
        not isinstance(arguments.get("ids"), list) or not 1 <= len(arguments["ids"]) <= _GMAIL_BATCH
        or not all(isinstance(mid, str) and re.fullmatch(r"[A-Za-z0-9_-]{1,256}", mid) for mid in arguments["ids"])
        or arguments.get("format") not in {"metadata", "full"}
    ):
        raise PermissionError("Gmail message selection unavailable")
    if operation == "history.list" and not isinstance(arguments.get("startHistoryId"), str):
        raise PermissionError("Gmail history selection unavailable")
    fetch = _current_binding()
    admission = fetch["admission"]
    if not all(key in admission for key in (
        "allowed_sender_domains", "work_label_ids", "work_recipient_domains", "unknown_metadata",
    )):
        raise PermissionError("Gmail admission policy incomplete")
    if (
        not isinstance(fetch.get("account_ref"), str) or not fetch["account_ref"].strip()
        or not isinstance(fetch.get("account_scope"), str) or not fetch["account_scope"].strip()
        or not isinstance(fetch.get("collection"), str) or not fetch["collection"].strip()
        or not isinstance(fetch.get("subjects"), (list, tuple)) or len(fetch["subjects"]) != 1
        or not isinstance(fetch["subjects"][0], str) or not fetch["subjects"][0].strip()
    ):
        raise PermissionError("Gmail scope selection unavailable")
    if operation == "messages.list":
        _verify_listing_query(fetch, arguments["q"])
    if operation == "messages.get":
        plan = _read_plan(fetch)
        message_id = arguments["id"]
        if arguments["format"] == "metadata":
            if message_id not in plan["listed_ids"]:
                raise PermissionError("Gmail message was not listed by the current run")
        elif not _admission_matches(plan, message_id):
            raise PermissionError("Gmail metadata admission unavailable")
    if operation == "messages.batch":
        plan = _read_plan(fetch)
        for mid in arguments["ids"]:
            if arguments["format"] == "metadata":
                if mid not in plan["listed_ids"]:
                    raise PermissionError("Gmail message was not listed by the current run")
            elif not _admission_matches(plan, mid):
                raise PermissionError("Gmail metadata admission unavailable")
    if operation == "history.list":
        _read_plan(fetch)
    return fetch["account_ref"]


def _worker_profile(service: Any, account: str, deadline: float | None = None) -> dict[str, Any]:
    try:
        request = _provider_request(service, "getProfile", {"userId": "me"})
        _set_request_timeout(request, _worker_timeout(deadline))
        profile = request.execute()
    except Exception as exc:
        if _http_status(exc) in (429, 500, 502, 503, 504):
            raise
        raise PermissionError("Gmail credential account unavailable") from exc
    if not isinstance(profile, Mapping):
        raise PermissionError("Gmail credential account unavailable")
    identity = profile.get("emailAddress")
    if not isinstance(identity, str) or "@" not in identity or identity.casefold() != account.strip().casefold():
        raise PermissionError("Gmail credential account changed")
    return dict(profile)


def _verify_listing_query(fetch: Mapping[str, Any], query: str, plan: Mapping[str, Any] | None = None) -> None:
    from lib.connector_coverage import gmail_scope
    gmail_scope(fetch)
    configured = fetch.get("query", "")
    if not isinstance(configured, str):
        raise PermissionError("Gmail listing query changed")
    configured = configured.strip()
    parts = query.split()
    bounds: dict[str, str] = {}
    remaining: list[str] = []
    for part in parts:
        if re.fullmatch(r"(after|before):\d+", part):
            name, value = part.split(":", 1)
            if name in bounds:
                raise PermissionError("Gmail listing query changed")
            bounds[name] = value
        elif re.fullmatch(r"label:[\w./-]{1,256}", part):
            if "label" in bounds:
                raise PermissionError("Gmail listing query changed")
            bounds["label"] = part.split(":", 1)[1]
        else:
            remaining.append(part)
    if "after" not in bounds or "before" not in bounds or " ".join(remaining) != (
        f"({configured})" if configured else ""
    ):
        raise PermissionError("Gmail listing query changed")
    if plan is None:
        plan = _read_plan(fetch)
    frozen_start, frozen_end = _window(plan.get("window_start"), plan.get("window_end"))
    if bounds["after"] != frozen_start or bounds["before"] != frozen_end:
        raise PermissionError("Gmail listing window changed")
    admission = fetch.get("admission")
    configured_start = fetch.get("window_start") or (
        admission.get("window_start") if isinstance(admission, Mapping) else None)
    configured_end = fetch.get("window_end") or (
        admission.get("window_end") if isinstance(admission, Mapping) else None)
    if configured_start is not None or configured_end is not None:
        try:
            expected_start, expected_end = _window(
                configured_start if configured_start is not None else plan["window_start"],
                configured_end if configured_end is not None else plan["window_end"],
            )
        except (PermissionError, ValueError, OverflowError):
            raise PermissionError("Gmail listing window changed") from None
        if (configured_start is not None and bounds["after"] != expected_start
                or configured_end is not None and bounds["before"] != expected_end):
            raise PermissionError("Gmail listing window changed")
    label = fetch.get("label_filter") or (admission.get("label_filter") if isinstance(admission, Mapping) else None)
    if (label and bounds.get("label") != label) or (not label and "label" in bounds):
        raise PermissionError("Gmail listing label changed")


def _request_worker_main() -> int:
    code = 0
    try:
        raw = sys.stdin.buffer.read(128 * 1024 + 1)
        if len(raw) > 128 * 1024:
            raise ValueError("Gmail request description is too large")
        envelope = json.loads(raw.decode("utf-8"))
        if (not isinstance(envelope, dict) or not {"operation", "arguments"} <= set(envelope)
                or set(envelope) - {"operation", "arguments", "authority", "expected_digest",
                                    "expected_revision", "deadline", "claim", "binding_digest"}):
            raise ValueError("Gmail request description is invalid")
        operation = envelope["operation"]
        arguments = envelope["arguments"]
        deadline = envelope.get("deadline")
        if deadline is None and sys.argv[1:2] == [_REQUEST_WORKER_FLAG] and len(sys.argv) == 3:
            if not sys.argv[2].startswith("--deadline="):
                raise ValueError("Gmail request deadline is invalid")
            deadline = float(sys.argv[2].removeprefix("--deadline="))
        if not isinstance(operation, str) or not isinstance(arguments, dict):
            raise ValueError("Gmail request description is invalid")
        if operation not in {"getProfile", "messages.list", "messages.get", "messages.batch", "history.list"}:
            raise ValueError("Gmail request operation is not supported")
        code = 3
        _verify_worker_selection(envelope)
        account = _worker_authority(operation, arguments, envelope.get("authority"))
        code = 0
        from lib.gmail_admission import build_service, load_admission_credentials
        credentials, digest, revision = load_admission_credentials("gmail-oauth-token")
        expected = envelope.get("expected_digest")
        if expected is not None and (not isinstance(expected, str) or digest != expected):
            raise PermissionError("credential_changed")
        expected_revision = envelope.get("expected_revision")
        if expected_revision is not None and (
                not isinstance(expected_revision, str) or revision != expected_revision):
            raise PermissionError("credential_revision_changed")
        service = build_service("gmail", "v1", credentials=credentials)
        if expected is None:
            profile = _worker_profile(service, account, deadline)
        else:
            profile = None
        if operation == "getProfile":
            if profile is None:
                request = _provider_request(service, "getProfile", {"userId": "me"})
                _set_request_timeout(request, _worker_timeout(deadline))
                result = request.execute()
            else:
                result = profile
        elif operation == "messages.batch":
            result = []
            for mid in arguments["ids"]:
                if deadline is None or time.monotonic() >= deadline:
                    result.append({"error": "budget_exhausted"})
                    continue
                request = _provider_request(service, "messages.get", {
                    "userId": "me", "id": mid, "format": arguments["format"],
                    **({"metadataHeaders": _METADATA_HEADERS} if arguments["format"] == "metadata" else {}),
                })
                _set_request_timeout(request, _worker_timeout(deadline))
                try:
                    result.append(request.execute())
                except Exception as exc:
                    result.append({"error": _http_status(exc) or "provider_request_failed"})
        else:
            request = _provider_request(service, operation, arguments)
            _set_request_timeout(request, _worker_timeout(deadline))
            result = request.execute()
        response = {"ok": True, "result": result}
        if operation == "getProfile":
            response["credential_digest"] = digest
            response["credential_revision"] = revision
    except BaseException as exc:
        if isinstance(exc, (PermissionError, SystemExit)):
            code = 3
        response = {"ok": False, "error": {
            "status": 403 if code == 3 else _http_status(exc),
        }}
        if isinstance(exc, SystemExit):
            response["reason"] = "gmail_worker_exit"
        headers = getattr(exc, "resp", None)
        if headers is not None and callable(getattr(headers, "get", None)):
            retry_after = headers.get("retry-after") or headers.get("Retry-After")
            if isinstance(retry_after, (str, int)) and not isinstance(retry_after, bool):
                response["error"]["retry_after"] = str(retry_after)
        if isinstance(exc, PermissionError) and str(exc).startswith("credential_"):
            response["reason"] = str(exc)
        elif isinstance(exc, PermissionError) and str(exc) in {
                "Gmail claim changed", "Gmail binding changed", "Gmail binding unavailable",
                "Gmail selection unavailable"}:
            response["reason"] = str(exc).removeprefix("Gmail ").replace(" ", "_")
    encoded = json.dumps(
        response, separators=(",", ":"), allow_nan=False,
    ).encode("utf-8")
    sys.stdout.buffer.write(encoded)
    sys.stdout.buffer.flush()
    return code


# ---------------------------------------------------------------------------
# MIME helpers (moved from gmail_fetch.py)
# ---------------------------------------------------------------------------

def _decode_b64(data: str) -> str:
    """Decode URL-safe base64 from Gmail API payload."""
    padding = 4 - len(data) % 4
    if padding != 4:
        data += "=" * padding
    try:
        return base64.urlsafe_b64decode(data).decode("utf-8", errors="replace")
    except Exception:
        return ""


def _get_header(headers: list, name: str) -> str:
    """Extract a header value by name (case-insensitive)."""
    name_lower = name.lower()
    for h in headers:
        if h.get("name", "").lower() == name_lower:
            return h.get("value", "")
    return ""


def _get_recipient_header(headers: list, name: str) -> str | list[str] | None:
    values = []
    for header in headers:
        if header.get("name", "").lower() == name.lower():
            value = header.get("value")
            if not isinstance(value, str):
                return None
            values.append(value)
    return values[0] if len(values) == 1 else values if values else ""


def _extract_body(payload: dict) -> str:
    """Recursively extract best plain-text body from a Gmail message payload."""
    from lib.html_processing import strip_html  # type: ignore[import]
    def data(part: dict, mime: str) -> str:
        if part.get("mimeType") != mime:
            return ""
        body = part.get("body", {})
        if not isinstance(body, dict):
            raise ValueError("Gmail payload body is invalid")
        value = body.get("data", "")
        if not isinstance(value, str):
            raise ValueError("Gmail payload body is invalid")
        return value
    if not isinstance(payload, dict):
        raise ValueError("Gmail payload format is invalid")
    mime_type = payload.get("mimeType", "")
    if not isinstance(mime_type, str):
        raise ValueError("Gmail payload MIME type is invalid")
    body_data = data(payload, mime_type)
    if mime_type == "text/plain" and body_data:
        return _decode_b64(body_data)
    if mime_type == "text/html" and body_data:
        return strip_html(_decode_b64(body_data))
    if mime_type.startswith("multipart/"):
        parts = payload.get("parts", [])
        if not isinstance(parts, list) or not all(isinstance(part, dict) for part in parts):
            raise ValueError("Gmail multipart payload is invalid")
        def plain(part: dict) -> str:
            value = data(part, "text/plain")
            if value:
                return _decode_b64(value)
            if str(part.get("mimeType", "")).startswith("multipart/"):
                children = part.get("parts", [])
                if not isinstance(children, list) or not all(isinstance(child, dict) for child in children):
                    raise ValueError("Gmail multipart payload is invalid")
                for child in children:
                    result = plain(child)
                    if result:
                        return result
            return ""
        def html(part: dict) -> str:
            value = data(part, "text/html")
            if value:
                return strip_html(_decode_b64(value))
            if str(part.get("mimeType", "")).startswith("multipart/"):
                children = part.get("parts", [])
                if not isinstance(children, list) or not all(isinstance(child, dict) for child in children):
                    raise ValueError("Gmail multipart payload is invalid")
                for child in children:
                    result = html(child)
                    if result:
                        return result
            return ""
        for part in parts:
            result = plain(part)
            if result:
                return result
        for part in parts:
            result = html(part)
            if result:
                return result
    return ""


# Body trimming delegated to shared lib
from lib.html_processing import trim_body as _trim_body  # noqa: E402


def _parse_message(msg: dict) -> dict:
    """Convert a raw Gmail API message object into a clean JSONL record."""
    if not isinstance(msg, dict):
        raise ValueError("Gmail full response is invalid")
    payload = msg.get("payload", {})
    if not isinstance(payload, dict):
        raise ValueError("Gmail payload format is invalid")
    headers = payload.get("headers", [])
    if not isinstance(headers, list) or not all(isinstance(header, dict) for header in headers):
        raise ValueError("Gmail payload headers are invalid")
    subject = _get_header(headers, "Subject") or "(no subject)"
    sender = _get_header(headers, "From")
    to = _get_header(headers, "To")
    date_str = _get_header(headers, "Date")
    internal_date = msg.get("internalDate")
    try:
        milliseconds = int(internal_date)
        date_iso = datetime.fromtimestamp(
            milliseconds / 1000, tz=timezone.utc
        ).isoformat()
    except (TypeError, ValueError, OverflowError) as exc:
        raise ValueError("Gmail internalDate is missing or invalid") from exc
    body = _extract_body(payload)
    def attachments(part):
        found = [part.get("filename")] if part.get("filename") else []
        for child in part.get("parts", []):
            found.extend(attachments(child))
        return found
    return {
        "id": msg["id"],
        "thread_id": msg.get("threadId", ""),
        "subject": subject,
        "from": sender,
        "to": to,
        "date": date_str,
        "date_iso": date_iso,
        "body": body,
        "snippet": msg.get("snippet", ""),
        "labels": msg.get("labelIds", []),
        "attachments": attachments(payload),
        "version": str(msg.get("historyId", "")),
    }


def _project_record(record: dict[str, Any], source_tag: str) -> dict[str, Any]:
    projected = {field: record[field] for field in _DESTINATION_FIELDS if field in record}
    projected["source"] = source_tag or "gmail"
    try:
        import pii_guard
        for field in ("subject", "from", "to", "body", "snippet"):
            if isinstance(projected.get(field), str):
                # Mask private details and keep the mail. The scan below
                # still refuses the whole mail when anything recognisable is left or a script is unverified.
                projected[field], _types = pii_guard.filter_text(projected[field])
        found, _types = pii_guard.scan(json.dumps(projected, sort_keys=True, ensure_ascii=False))
    except Exception:
        raise ValueError("Gmail destination scan unavailable") from None
    if found:
        raise ValueError("Gmail destination scan rejected")
    return projected


def _admit_message(
        auth_context: Mapping[str, Any], message_id: str, *, admission: Mapping[str, Any] | None,
        account_ref: str, account_scope: str, collection: str, query: str,
        subjects: list[str] | tuple[str, ...], deadline: float,
        authorization_check: Callable[[], None] | None, metadata_out: dict[str, Any] | None = None,
        metadata_input: Mapping[str, Any] | None = None, record: bool = True,
) -> tuple[bool, str]:
    if time.monotonic() >= deadline:
        raise TimeoutError("Gmail admission deadline exhausted")
    if not isinstance(admission, Mapping) or not subjects or len(subjects) != 1:
        return False, "subject admission unavailable"
    if not isinstance(account_ref, str) or not account_ref.strip() or not account_scope or not collection:
        return False, "Gmail scope selection unavailable"
    for field, value in (("account_ref", account_ref), ("account_scope", account_scope),
                         ("collection", collection), ("query", query)):
        if field in admission and admission[field] != value:
            return False, "Gmail scope selection changed"
    if not isinstance(subjects[0], str) or not subjects[0].strip():
        return False, "Gmail subject selection unavailable"
    try:
        from catchup_core.admitted_ingest import classify_metadata, owner_recipients, recipient_addresses
    except Exception:
        return False, "Gmail admission unavailable"
    try:
        approved = owner_recipients(admission)
    except ValueError as exc:
        return False, str(exc)
    try:
        if time.monotonic() >= deadline:
            raise TimeoutError("Gmail admission deadline exhausted")
        claim = metadata_admission_claim()
        provider = account_identity(dict(auth_context), deadline=deadline)
        if provider != account_ref.strip().casefold():
            return False, "Gmail account identity changed"
        metadata = metadata_input if metadata_input is not None else message_metadata(
            dict(auth_context), message_id, deadline=deadline)
        if time.monotonic() >= deadline:
            raise TimeoutError("Gmail admission deadline exhausted")
        if metadata.get("id") != message_id:
            return False, "Gmail metadata identity changed"
        if metadata_out is not None:
            metadata_out.update(metadata)
        try:
            recipients = recipient_addresses(metadata)
        except ValueError as exc:
            return False, str(exc)
        if provider not in recipients and not recipients & approved:
            return False, "recipient_not_owner_account"
        reason = classify_metadata(metadata, {**admission, "subjects": tuple(subjects)}, provider)
        if reason is not None:
            return False, reason
        if authorization_check is not None:
            authorization_check()
        if time.monotonic() >= deadline:
            raise TimeoutError("Gmail admission deadline exhausted")
        if not record:
            return True, ""
        if claim is None:
            return False, "metadata_admission_claim_invalid"
        recorder_reason: dict[str, str] = {}
        if not record_metadata_admission(message_id, metadata, run_id=claim[0], attempt=claim[1],
                                         reason_out=recorder_reason):
            return False, recorder_reason.get("reason", "metadata_admission_unavailable")
    except TimeoutError:
        raise
    except Exception as exc:
        return False, _message_failure(exc, "metadata")
    return True, ""


def account_identity(
        auth_context: Dict[str, Any], *, deadline: float | None = None) -> str:
    """Return the authenticated mailbox identity without reading message content."""
    del auth_context  # credentials are owned by the existing Google auth adapter
    deadline = _admission_deadline(deadline)
    if time.monotonic() >= deadline:
        raise TimeoutError("Gmail admission deadline exhausted")
    try:
        profile = _request_with_retry(
            "getProfile", {"userId": "me"},
            deadline=deadline, context="gmail.admission.identity")
    except _GmailProviderError as exc:
        raise PermissionError("Gmail identity unavailable") from exc
    identity = profile.get("emailAddress")
    if not isinstance(identity, str) or "@" not in identity:
        raise ValueError("Gmail profile did not provide an authenticated mailbox identity")
    identity = identity.casefold()
    _remember_account(identity)
    return identity


def list_message_ids(
        auth_context: Dict[str, Any], *, query: str, since: str,
        max_results: int, deadline: float | None = None) -> MessageIdListing:
    """List IDs for an enrolled bounded query; this path never requests bodies.

    The caller's limit is bounded at 1,000 IDs and 20 pages; each page requests at most 100.
    """
    del auth_context
    if type(max_results) is not int or not 1 <= max_results <= GMAIL_MAX_RECORDS:
        raise ValueError("Gmail max_results is outside its bound")
    deadline = _admission_deadline(deadline)
    _begin_listing()
    full_query = _listing_query(since, query)
    cursor = None
    try:
        profile = _request_with_retry("getProfile", {"userId": "me"},
                                      deadline=deadline, context="gmail.admission.profile")
        history_id = profile.get("historyId")
        if isinstance(history_id, str) and history_id.isdigit():
            cursor = history_id
    except Exception:
        cursor = None
    ids_: list[str] = []
    token: str | None = None
    seen_tokens: set[str] = set()
    truncation_reason: str | None = None
    pages = 0
    while pages < _ADMISSION_MAX_PAGES:
        arguments: dict[str, Any] = {
            "userId": "me", "q": full_query, "maxResults": min(GMAIL_PAGE_SIZE, max_results - len(ids_)),
            "includeSpamTrash": False,
        }
        if token:
            arguments["pageToken"] = token
        response = _request_with_retry(
            "messages.list", arguments,
            deadline=deadline, context="gmail.admission.list")
        pages += 1
        messages = response.get("messages", [])
        if not isinstance(messages, list):
            raise ValueError("Gmail message listing must be a list")
        for item in messages:
            message_id = item.get("id") if isinstance(item, dict) else None
            if isinstance(message_id, str) and message_id and message_id not in ids_:
                ids_.append(message_id)
        _remember_listing(ids_)
        next_token = response.get("nextPageToken")
        if "nextPageToken" not in response:
            token = None
            break
        if not isinstance(next_token, str) or not next_token or len(next_token) > 4096 \
                or next_token in seen_tokens:
            raise ValueError("Gmail continuation token is invalid")
        seen_tokens.add(next_token)
        token = next_token
        if len(ids_) >= max_results:
            truncation_reason = "max_results"
            break
        if pages >= _ADMISSION_MAX_PAGES:
            truncation_reason = "page_limit"
    if pages >= _ADMISSION_MAX_PAGES and token and truncation_reason is None:
        truncation_reason = "page_limit"
    if len(ids_) > max_results and truncation_reason is None:
        truncation_reason = "max_results"
    complete = truncation_reason is None
    if not complete:
        from lib.connector_coverage import report_scope  # type: ignore[import]
        report_scope("gmail:admission-list", "truncated", records=len(ids_),
                     reason=truncation_reason or "listing incomplete")
    if not complete:
        cursor = None
    return MessageIdListing(ids_[:max_results], cursor, complete, truncation_reason)


def message_metadata(
        auth_context: Dict[str, Any], message_id: str, *,
        deadline: float | None = None) -> dict[str, Any]:
    """Fetch only the immutable identity/classification metadata needed before raw bytes."""
    del auth_context
    if not re.fullmatch(r"[A-Za-z0-9_-]{1,256}", message_id):
        raise ValueError("Gmail message ID is invalid")
    deadline = _admission_deadline(deadline)
    if time.monotonic() >= deadline:
        raise TimeoutError("Gmail admission deadline exhausted")
    message = _request_with_retry(
        "messages.get", {
            "userId": "me", "id": message_id, "format": "metadata",
            "metadataHeaders": _METADATA_HEADERS,
        },
        context="gmail.admission.metadata", deadline=deadline)
    return _metadata_from_message(message, message_id)


def _metadata_from_message(message: Any, message_id: str) -> dict[str, Any]:
    if not isinstance(message, Mapping):
        raise ValueError("Gmail metadata response is invalid")
    payload = message.get("payload", {})
    if not isinstance(payload, dict):
        raise ValueError("Gmail metadata response is invalid")
    headers = payload.get("headers") if isinstance(payload, dict) else []
    headers = headers if isinstance(headers, list) else []
    labels = message.get("labelIds")
    if message.get("id") != message_id:
        raise ValueError("Gmail metadata response identity changed")
    size = int(message.get("sizeEstimate") or 0)
    if size < 0:
        raise ValueError("Gmail message size is outside its bound")
    return {
        "id": str(message.get("id") or ""),
        "thread_id": str(message.get("threadId") or ""),
        "subject": _get_header(headers, "Subject"),
        "from": _get_header(headers, "From"),
        "to": _get_recipient_header(headers, "To"),
        "cc": _get_recipient_header(headers, "Cc"),
        "bcc": _get_recipient_header(headers, "Bcc"),
        "delivered_to": _get_recipient_header(headers, "Delivered-To"),
        "date": _get_header(headers, "Date"),
        "internal_date": message.get("internalDate"),
        "labels": list(labels) if isinstance(labels, list) else [],
        "size": size,
        "history_id": str(message.get("historyId") or ""),
    }


def raw_message(
        auth_context: Dict[str, Any], message_id: str, *,
        deadline: float | None = None) -> bytes:
    """Fetch raw MIME only after metadata classification has succeeded."""
    del auth_context
    if not re.fullmatch(r"[A-Za-z0-9_-]{1,256}", message_id):
        raise ValueError("Gmail message ID is invalid")
    deadline = _admission_deadline(deadline)
    message = _request_with_retry(
        "messages.get", {"userId": "me", "id": message_id, "format": "raw"},
        context="gmail.admission.raw", deadline=deadline)
    raw = message.get("raw")
    if message.get("id") != message_id:
        raise ValueError("Gmail raw response identity changed")
    if not isinstance(raw, str):
        raise ValueError("Gmail raw message is missing")
    if len(raw) > 4 * ((_ADMISSION_MAX_RAW_BYTES + 2) // 3):
        raise ValueError("Gmail raw message is outside its bound")
    decoded = base64.urlsafe_b64decode(raw + "=" * (-len(raw) % 4))
    if len(decoded) > _ADMISSION_MAX_RAW_BYTES:
        raise ValueError("Gmail raw message is outside its bound")
    return decoded


def _since_to_query(since_iso: str) -> str:
    """Convert ISO 8601 timestamp to Gmail 'after:EPOCH' query fragment."""
    try:
        dt = datetime.fromisoformat(since_iso.replace("Z", "+00:00"))
        if dt.tzinfo is None:
            raise ValueError("timezone is required")
        dt = dt.astimezone(timezone.utc)
        return f"after:{int(dt.timestamp())}"
    except (TypeError, ValueError) as exc:
        raise ValueError("Gmail lower bound is invalid") from exc


# ---------------------------------------------------------------------------
# Public handler interface
# ---------------------------------------------------------------------------

#: The runtime hands a committed mailbox cursor to ``fetch(sync_cursor=...)`` for these sources.
SYNC_TOKEN_SCOPE = "mailbox"
MAX_PAGES = _ADMISSION_MAX_PAGES


def _http_status(exc: BaseException) -> Optional[int]:
    current: Optional[BaseException] = exc
    for _ in range(8):
        if current is None:
            break
        status = getattr(getattr(current, "resp", None), "status", None)
        if type(status) is not int:
            status = getattr(current, "status", None)
        if type(status) is not int:
            status = getattr(current, "code", None)
        if type(status) is int:
            return status
        current = current.__cause__ or current.__context__
    return None


def _failure_reason(exc: BaseException) -> str:
    status = _http_status(exc)
    return f"provider request failed ({status})" if status is not None else "provider request failed"


def _message_failure(exc: BaseException, stage: str) -> str:
    reason = getattr(exc, "reason", None)
    if isinstance(reason, str) and reason:
        return reason
    if isinstance(exc, PermissionError):
        text = str(exc)
        if text.startswith("credential_"):
            return text
        return "authorization_refused"
    if isinstance(exc, ValueError):
        text = str(exc)
        if text == "Gmail metadata response identity changed":
            return "metadata_identity_changed"
        if text in {"Gmail message size is outside its bound", "Gmail metadata response is invalid"}:
            return "metadata_format_invalid"
        if text.startswith("Gmail destination scan"):
            return "destination_scan_rejected" if "rejected" in text else "destination_scan_unavailable"
        if text == "Gmail full response identity changed":
            return "payload_identity_changed"
        if text == "Gmail payload identity or timestamp changed":
            return "payload_timestamp_changed"
        if text == "Gmail internalDate is missing or invalid":
            return "internal_date_invalid"
        if text == "Gmail internalDate is outside the authorized window":
            return "internal_date_outside_window"
        if text == "Gmail bounds must be timezone-aware":
            return "window_invalid"
        return "payload_format_invalid" if stage == "payload" else "metadata_format_invalid"
    if isinstance(exc, (TypeError, AttributeError, KeyError, IndexError, OverflowError)):
        return "payload_format_invalid" if stage == "payload" else "metadata_format_invalid"
    status = _http_status(exc)
    if stage == "history" and status == 401:
        return "history_http: 401 (unauthorized)"
    return f"{stage}_http_{status}" if status is not None else f"{stage}_request_failed"


def _message_outcome(reason: str) -> str:
    if reason in {"sender_domain_not_enrolled", "work_label", "work_recipient",
                   "recipient_not_owner_account", "metadata_ambiguous", "unknown_metadata",
                   "subject_scope_not_enrolled", "policy_incomplete", "owner_recipients_invalid"}:
        return "held"
    if reason == "destination_scan_rejected":
        return "rejected"
    return "failed"


def _gap_reason(counts: Counter[str], remaining: bool = False) -> str:
    groups = {name: sum(value for key, value in counts.items() if _message_outcome(key) == name)
              for name in ("held", "rejected", "failed")}
    parts = []
    if groups["held"]:
        parts.append(f"{groups['held']} held")
    if groups["rejected"]:
        parts.append(f"{groups['rejected']} rejected")
    if groups["failed"]:
        parts.append(f"{groups['failed']} failed")
    parts.extend(key if value == 1 else f"{key}={value}" for key, value in sorted(counts.items()))
    if remaining:
        parts.append("remaining pages=True")
    return "explicit gap: " + ";".join(parts)


def _outcome(reason: str, counts: Counter[str]) -> None:
    counts[reason] += 1
    print(f"[google_email] {_message_outcome(reason).upper()}: {reason}", file=sys.stderr)


def _scope_name(collection: str, label_filter: str = "", admission: Mapping[str, Any] | None = None,
                extra: Mapping[str, Any] | None = None) -> str:
    from lib.connector_coverage import gmail_scope
    declaration = dict(extra or {})
    if collection:
        declaration["collection"] = collection
    if label_filter:
        declaration["label_filter"] = label_filter
    if admission is not None:
        declaration["admission"] = admission
    return gmail_scope(declaration)


def _listing_failure_category(exc: BaseException) -> str:
    reason = getattr(exc, "reason", None)
    if isinstance(reason, str) and reason:
        return reason
    status = _http_status(exc)
    if isinstance(exc, PermissionError):
        if str(exc) == "Gmail connector authority unavailable":
            return "refused by Artha's own mail check, not by Google; signing in again does not help"
        return "bound_mismatch" if str(exc) == "Gmail listing window changed" else "auth"
    if status in (401, 403):
        return "auth"
    if status is not None:
        return f"http_status_{status}"
    if isinstance(exc, (ValueError, TypeError, AttributeError)):
        return "malformed_page"
    return "provider_request_failed"


def _cursor_text(history_id: Any) -> str:
    return json.dumps({"v": 1, "kind": "gmail", "history_id": str(history_id)}, sort_keys=True,
                      separators=(",", ":"))


def _load_cursor(raw: str) -> str:
    data = json.loads(raw)
    if (not isinstance(data, dict) or set(data) != {"v", "kind", "history_id"} or data["v"] != 1
            or data["kind"] != "gmail" or not isinstance(data["history_id"], str)
            or not data["history_id"].isdigit()):
        raise ValueError("mailbox cursor is invalid")
    return str(data["history_id"])


def _fetch_message(
        ref: Any, *, auth_context: Mapping[str, Any], admission: Mapping[str, Any] | None,
        account_ref: str, account_scope: str, collection: str, query: str,
        subjects: list[str] | tuple[str, ...], authorization_check: Callable[[], None] | None,
        source_tag: str, deadline: float, since: str = "", until: str = "",
        admitted_input: bool = False, metadata_input: Mapping[str, Any] | None = None,
        full: Any = None,
) -> tuple[dict[str, Any] | None, str]:
    if not isinstance(ref, Mapping) or not isinstance(ref.get("id"), str) or not ref["id"]:
        return None, "listing_identity_invalid"
    message_id = ref["id"]
    if time.monotonic() >= deadline:
        raise TimeoutError("Gmail admission deadline exhausted")
    metadata: dict[str, Any] = dict(metadata_input) if metadata_input is not None else {}
    try:
        if admitted_input:
            admitted, reason = True, ""
        else:
            admitted, reason = _admit_message(
                auth_context, message_id, admission=admission, account_ref=account_ref,
                account_scope=account_scope, collection=collection, query=query, subjects=subjects,
                deadline=deadline, authorization_check=authorization_check, metadata_out=metadata)
    except TimeoutError:
        raise
    except Exception as exc:
        return None, _message_failure(exc, "metadata")
    if not admitted:
        _note_held(metadata, reason)
        return None, "metadata_identity_changed" if reason == "Gmail metadata identity changed" else reason
    try:
        if time.monotonic() >= deadline:
            raise TimeoutError("Gmail admission deadline exhausted")
        msg = full if full is not None else _request_with_retry(
            "messages.get", {"userId": "me", "id": message_id, "format": "full"},
            context="gmail.full", deadline=deadline)
        if isinstance(msg, Mapping) and "error" in msg:
            if msg["error"] == "budget_exhausted":
                raise TimeoutError("Gmail admission deadline exhausted")
            if msg["error"] == 404 and not since:
                return None, ""
            return None, f"full_http_{msg['error']}" if type(msg["error"]) is int else "full_request_failed"
    except TimeoutError:
        raise
    except Exception as exc:
        if _http_status(exc) == 404 and not since:
            return None, ""
        return None, _message_failure(exc, "full")
    try:
        if not isinstance(msg, Mapping):
            raise ValueError("Gmail full response is invalid")
        if msg.get("id") != message_id:
            raise ValueError("Gmail full response identity changed")
        if since and (not metadata.get("internal_date") or
                       int(msg.get("internalDate")) != int(metadata["internal_date"])):
            raise ValueError("Gmail payload identity or timestamp changed")
        if {"TRASH", "SPAM"} & set(msg.get("labelIds") or []):
            return None, ""
        record = _parse_message(msg)
        if since:
            received = datetime.fromisoformat(record["date_iso"].replace("Z", "+00:00"))
            lower = datetime.fromisoformat(since.replace("Z", "+00:00"))
            upper = datetime.fromisoformat(until.replace("Z", "+00:00")) if until else None
            if received.tzinfo is None or lower.tzinfo is None or (upper is not None and upper.tzinfo is None):
                raise ValueError("Gmail bounds must be timezone-aware")
            if received <= lower or (upper is not None and received > upper):
                raise ValueError("Gmail internalDate is outside the authorized window")
        projected = _project_record(record, source_tag)
        if time.monotonic() >= deadline:
            raise TimeoutError("Gmail admission deadline exhausted")
        return projected, ""
    except TimeoutError:
        raise
    except Exception as exc:
        return None, _message_failure(exc, "payload")


_HELD_SENDERS: Counter[tuple[str, str]] = Counter()


def _note_held(metadata: Mapping[str, Any] | None, reason: str) -> None:
    """Count held mail by sender domain only, so that the owner can approve senders; no subject or text."""
    why = {"sender_domain_not_enrolled": "sender not approved",
           "recipient_not_owner_account": "not addressed to you"}.get(reason)
    if why is None or not isinstance(metadata, Mapping):
        return
    import pii_guard
    from catchup_core.admitted_ingest import _addresses, _domains
    for domain in _domains(_addresses(metadata.get("from"))) or {"unknown"}:
        plain = re.fullmatch(r"[a-z0-9.-]{1,100}", domain) and not pii_guard.scan(domain)[0]
        _HELD_SENDERS[(domain if plain else "unknown", why)] += 1


def held_senders() -> list[dict[str, Any]]:
    return [{"domain": domain, "why": why, "count": count}
            for (domain, why), count in sorted(_HELD_SENDERS.items(), key=lambda row: (-row[1], row[0]))]


def _message_results(refs: list[Any], **kwargs: Any) -> Iterator[tuple[dict[str, Any] | None, str]]:
    if not refs:
        return
    if len(refs) >= 4 and kwargs["deadline"] - time.monotonic() >= GMAIL_REQUEST_TIMEOUT_SECONDS:
        yield from _batch_message_results(refs, **kwargs)
        return
    if kwargs["deadline"] - time.monotonic() < GMAIL_REQUEST_TIMEOUT_SECONDS:
        for ref in refs:
            if time.monotonic() >= kwargs["deadline"]:
                raise _LateResultError()
            yield _fetch_message(ref, **kwargs)
        return
    with ThreadPoolExecutor(max_workers=_GMAIL_WORKERS) as executor:
        futures = [executor.submit(_fetch_message, ref, **kwargs) for ref in refs]
        for future in futures:
            try:
                result = future.result()
                if time.monotonic() >= kwargs["deadline"]:
                    raise _LateResultError()
                yield result
            except TimeoutError:
                for pending in futures:
                    pending.cancel()
                raise


def _batch_message_results(refs: list[Any], **kwargs: Any) -> Iterator[tuple[dict[str, Any] | None, str]]:
    ids = [ref.get("id") if isinstance(ref, Mapping) else None for ref in refs]
    if not all(isinstance(mid, str) and mid for mid in ids):
        yield from ( (None, "listing_identity_invalid") for mid in ids if not isinstance(mid, str) or not mid)
        ids = [mid for mid in ids if isinstance(mid, str) and mid]
    if not ids:
        return
    deadline = kwargs["deadline"]
    metadata = _batch_requests(ids, "metadata", deadline)
    admitted = []
    candidates = {}
    for mid, raw in zip(ids, metadata):
        try:
            if isinstance(raw, Mapping) and "error" in raw:
                if raw["error"] == "budget_exhausted":
                    raise TimeoutError("Gmail admission deadline exhausted")
                admitted.append((mid, None, f"metadata_http_{raw['error']}" if type(raw["error"]) is int
                                 else "metadata_request_failed"))
                continue
            parsed = _metadata_from_message(raw, mid)
            allowed, reason = _admit_message(
                kwargs["auth_context"], mid, admission=kwargs["admission"], account_ref=kwargs["account_ref"],
                account_scope=kwargs["account_scope"], collection=kwargs["collection"], query=kwargs["query"],
                subjects=kwargs["subjects"], deadline=deadline, authorization_check=kwargs["authorization_check"],
                metadata_input=parsed, record=False)
            if not allowed:
                _note_held(parsed, reason)
            admitted.append((mid, parsed if allowed else None, reason))
            if allowed:
                candidates[mid] = parsed
        except TimeoutError:
            raise
        except Exception as exc:
            admitted.append((mid, None, _message_failure(exc, "metadata")))
    failures = _record_metadata_batch(candidates)
    full_ids = [mid for mid in candidates if mid not in failures]
    completed = {}
    position = 0
    def ready() -> Iterator[tuple[dict[str, Any] | None, str]]:
        nonlocal position
        while position < len(admitted):
            mid, parsed, reason = admitted[position]
            if mid in failures:
                result = (None, failures[mid])
            elif parsed is None:
                result = (None, reason)
            elif mid in completed:
                result = completed[mid]
            else:
                break
            position += 1
            yield result
    yield from ready()
    for group, response in _batch_requests_stream(full_ids, "full", deadline):
        for mid, raw in zip(group, response):
            if time.monotonic() >= deadline:
                raise _LateResultError()
            parsed = candidates[mid]
            result = _fetch_message({"id": mid}, **kwargs, admitted_input=True, metadata_input=parsed,
                                    full=raw)
            if time.monotonic() >= deadline:
                raise _LateResultError()
            completed[mid] = result
            yield from ready()


def _fetch_history(cursor: str, max_results: int, source_tag: str,
                   deadline: float, *, auth_context: Mapping[str, Any],
                   admission: Mapping[str, Any] | None, account_ref: str,
                   account_scope: str, collection: str, subjects: list[str] | tuple[str, ...],
                   authorization_check: Callable[[], None] | None) -> Iterator[Dict[str, Any]]:
    """New messages since a stored history id.  Deleted, trashed or relabelled mail is ignored, never a signal."""
    from lib.connector_coverage import (  # type: ignore[import]  # noqa: PLC0415
        report_cursor,
        report_cursor_reset,
        report_delta,
        report_scope,
    )
    scope = _scope_name(collection, admission=admission)
    try:
        start = _load_cursor(cursor)
    except (ValueError, TypeError):
        report_cursor_reset()
        report_scope(scope, "failed", reason="stored mailbox cursor is unusable")
        return
    report_delta()
    ids: list[str] = []
    page_token: Optional[str] = None
    seen_pages: set[str] = set()
    new_history: Any = None
    while True:
        extra = {"pageToken": page_token} if page_token else {}
        try:
            resp = _request_with_retry(
                "history.list", {
                    "userId": "me", "startHistoryId": start,
                    "historyTypes": ["messageAdded"], "maxResults": 500, **extra,
                },
                context="gmail.history", deadline=deadline)
            records = resp.get("history", [])
            if not isinstance(records, list):
                raise ValueError("history page must contain a list")
        except Exception as exc:
            if isinstance(exc, TimeoutError):
                report_scope(scope, "truncated", reason="budget_exhausted: collection cutoff")
                return
            if _http_status(exc) == 404:
                report_cursor_reset()
            reason = _message_failure(exc, "history")
            print(f"[google_email] FAILED: {reason}", file=sys.stderr)
            report_scope(scope, "failed", reason=reason)
            return
        for entry in records:
            for added in (entry.get("messagesAdded") or []) if isinstance(entry, dict) else []:
                message_id = (added.get("message") or {}).get("id") if isinstance(added, dict) else None
                if isinstance(message_id, str) and message_id and message_id not in ids:
                    ids.append(message_id)
        new_history = resp.get("historyId")
        if "historyId" in resp and (
                not isinstance(new_history, (str, int)) or isinstance(new_history, bool)
                or not new_history or not str(new_history).strip() or not str(new_history).isdigit()):
            report_scope(scope, "failed", reason="history cursor is invalid")
            return
        page_token = resp.get("nextPageToken")
        if "nextPageToken" not in resp:
            break
        if not isinstance(page_token, str) or not page_token or page_token in seen_pages:
            report_scope(scope, "truncated", reason="history pagination token is invalid")
            return
        if len(seen_pages) >= MAX_PAGES:
            report_scope(scope, "truncated", reason="history pagination is incomplete")
            return
        seen_pages.add(page_token)
    if new_history in (None, "") or not str(new_history).isdigit():
        report_scope(scope, "failed", reason="complete sync cursor unavailable")
        return
    _remember_listing(ids)
    counts: Counter[str] = Counter()
    fetched = 0
    cutoff = False
    try:
        for record, reason in _message_results(
                [{"id": mid} for mid in ids[:max_results]], auth_context=auth_context, admission=admission,
                account_ref=account_ref, account_scope=account_scope, collection=collection, query="",
                subjects=subjects, authorization_check=authorization_check, source_tag=source_tag, deadline=deadline):
            if reason:
                _outcome(reason, counts)
            if record is not None:
                if time.monotonic() >= deadline:
                    raise _LateResultError()
                yield record
                fetched += 1
    except TimeoutError as exc:
        cutoff = True
        cutoff_reason = str(exc) if isinstance(exc, _LateResultError) else "budget_exhausted: collection cutoff"
    if cutoff:
        reason = cutoff_reason
        if counts:
            reason += "; " + _gap_reason(counts, bool(page_token))
        report_scope(scope, "truncated", records=fetched, reason=reason)
    elif counts or len(ids) > max_results:
        report_scope(scope, "truncated", records=fetched,
                     reason=_gap_reason(counts) + f"; {max(0, len(ids) - max_results)} not read")
    else:
        report_scope(scope, "complete", records=fetched)
        report_cursor(_cursor_text(new_history))


def fetch(
    *,
    since: str,
    max_results: int = GMAIL_MAX_RECORDS,
    auth_context: Dict[str, Any],
    source_tag: str = "",
    before: str = "",
    until: str = "",
    label_filter: str = "",
    query: str = "",
    sync_changes: bool = False,
    sync_cursor: Optional[str] = None,
    admission: Mapping[str, Any] | None = None,
    account_ref: str = "",
    account_scope: str = "",
    collection: str = "",
    subjects: list[str] | tuple[str, ...] = (),
    authorization_check: Callable[[], None] | None = None,
    deadline: float | None = None,
    **kwargs: Any,
) -> Iterator[Dict[str, Any]]:
    """Yield Gmail messages since *since* (or a stored history id with ``sync_changes``).

    The default and hard record ceiling is 1,000, across at most 20 listing pages of
    100 IDs each. An explicit smaller limit is honored. A deadline can still stop
    collection earlier; that is reported separately from a ceiling.
    """
    from lib.connector_coverage import report_cursor, report_scope

    if type(sync_changes) is not bool:
        raise ValueError("sync_changes must be a boolean")
    if sync_cursor is not None and (not sync_changes or not isinstance(sync_cursor, str) or not sync_cursor.strip()):
        raise ValueError("sync_cursor must be a native cursor for a sync source")
    if type(max_results) is not int or not 1 <= max_results <= GMAIL_MAX_RECORDS:
        raise ValueError("Gmail max_results is outside its bound")
    deadline = _admission_deadline(deadline)
    _begin_listing()
    effective_label = label_filter or (admission.get("label_filter") if isinstance(admission, Mapping) else "")
    scope = _scope_name(collection, effective_label, admission, kwargs)
    if isinstance(admission, Mapping) and isinstance(account_ref, str) and account_ref:
        try:
            identity = account_identity(auth_context, deadline=deadline)
        except PermissionError as exc:
            if not str(exc).startswith("credential_"):
                raise
            report_scope(scope, "failed", reason=str(exc).split("\n", 1)[0])
            return
        if identity != account_ref.strip().casefold():
            report_scope(scope, "failed", reason="Gmail account identity changed")
            return
    # Coverage runs always supply ``until`` and stay on the bounded query path.
    # The legacy catch-up core can retain explicit history mode outside Coverage proof.
    use_history = sync_changes and not (query or before or effective_label or until)
    if use_history and sync_cursor is not None:
        yield from _fetch_history(
            sync_cursor, max_results, source_tag, deadline, auth_context=auth_context,
            admission=admission, account_ref=account_ref, account_scope=account_scope,
            collection=collection, subjects=subjects, authorization_check=authorization_check)
        return
    baseline: Any = None
    if use_history:
        try:
            baseline = _request_with_retry(
                "getProfile", {"userId": "me"},
                context="gmail.profile", deadline=deadline,
            ).get("historyId")
        except Exception:
            baseline = None
    extra_query = query
    try:
        query = _listing_query(since, extra_query, until=until, before=before, label_filter=effective_label)
    except PermissionError as exc:
        if str(exc) == "Gmail listing window changed":
            reason = "provider listing failed: bound_mismatch"
            report_scope(scope, "failed", reason=reason)
            print(f"[google_email] {reason}", file=sys.stderr)
        raise
    print(f"[google_email] query='{query}' max={max_results}", file=sys.stderr)

    all_refs: list[dict] = []
    page_token: Optional[str] = None
    seen_pages: set[str] = set()
    pages = 0
    listing_failure = ""
    invalid_page = False
    dropped = False
    cutoff = False
    cutoff_reason = "budget_exhausted: collection cutoff"
    while len(all_refs) < max_results:
        if time.monotonic() >= deadline:
            cutoff = True
            break
        batch = min(max_results - len(all_refs), GMAIL_PAGE_SIZE)
        kw: dict = {"userId": "me", "q": query, "maxResults": batch,
                    "includeSpamTrash": False}
        if page_token:
            kw["pageToken"] = page_token
        try:
            resp = _request_with_retry(
                "messages.list", kw,
                context="gmail.list", deadline=deadline)
            if not isinstance(resp, Mapping):
                raise ValueError("message page must be an object")
            refs = resp.get("messages", [])
            if not isinstance(refs, list):
                raise ValueError("message page must contain a list")
        except Exception as exc:
            if isinstance(exc, TimeoutError):
                cutoff = True
                break
            listing_failure = _listing_failure_category(exc)
            break
        pages += 1
        remaining = max_results - len(all_refs)
        dropped = dropped or len(refs) > remaining
        all_refs.extend(refs[:remaining])
        _remember_listing([ref.get("id") for ref in refs[:remaining] if isinstance(ref, dict)])
        if "nextPageToken" not in resp:
            page_token = None
            break
        page_token = resp["nextPageToken"]
        if not isinstance(page_token, str) or not page_token or page_token in seen_pages:
            invalid_page = True
            break
        if pages >= MAX_PAGES:
            break
        seen_pages.add(page_token)

    counts: Counter[str] = Counter()
    fetched = 0
    if not cutoff:
        try:
            for record, reason in _message_results(
                    all_refs[:max_results], auth_context=auth_context, admission=admission,
                    account_ref=account_ref, account_scope=account_scope, collection=collection,
                    query=extra_query, subjects=subjects, authorization_check=authorization_check,
                    source_tag=source_tag, deadline=deadline, since=since, until=until):
                if reason:
                    _outcome(reason, counts)
                if record is not None:
                    if time.monotonic() >= deadline:
                        raise _LateResultError()
                    yield record
                    fetched += 1
        except TimeoutError as exc:
            cutoff = True
            if isinstance(exc, _LateResultError):
                cutoff_reason = str(exc)
        except RuntimeError:
            if not fetched:
                raise
            report_scope(scope, "truncated", records=fetched, reason="provider batch failed")
            return
    if cutoff:
        reason = cutoff_reason
        if counts:
            reason += "; " + _gap_reason(counts, bool(page_token))
        report_scope(scope, "truncated", records=fetched, reason=reason)
    elif listing_failure:
        reason = f"provider listing failed: {listing_failure}"
        report_scope(scope, "failed", records=fetched, reason=reason)
        print(f"[google_email] {reason}", file=sys.stderr)
    elif invalid_page:
        report_scope(scope, "truncated", records=fetched, reason="pagination token is invalid")
    elif counts or page_token or dropped:
        report_scope(scope, "truncated", records=fetched,
                     reason=_gap_reason(counts, bool(page_token)))
    else:
        report_scope(scope, "complete", records=fetched)
        if baseline is not None and str(baseline).isdigit():
            report_cursor(_cursor_text(baseline))


class AuthorizationRequiredHealthError(PermissionError):
    """The existing Gmail grant cannot authorize the selected account probe."""


def health_check(
    auth_context: Dict[str, Any],
    *,
    account: str = "",
    timeout: float = 15.0,
) -> bool:
    """Probe Gmail profile metadata without refresh, mail listing, or writes."""
    if (
        not isinstance(auth_context, dict)
        or auth_context.get("provider") != "google"
    ):
        raise AuthorizationRequiredHealthError("Google account context is unavailable")
    if not isinstance(account, str) or not account.strip():
        raise AuthorizationRequiredHealthError("Gmail owner account is unavailable")
    if auth_context.get("token_service") != "gmail-oauth-token":
        raise AuthorizationRequiredHealthError("Gmail credential grant is unavailable")
    from google_auth import request_google_health_metadata

    try:
        profile = request_google_health_metadata(
            service="gmail",
            token_service="gmail-oauth-token",
            account=account.strip(),
            timeout=timeout,
        )
    except PermissionError:
        raise AuthorizationRequiredHealthError(
            "Gmail read-only authorization is unavailable"
        ) from None
    actual = profile.get("emailAddress")
    if (
        not isinstance(actual, str)
        or actual.casefold() != account.strip().casefold()
    ):
        raise AuthorizationRequiredHealthError(
            "Gmail credential account does not match the selected account"
        )
    return True


if __name__ == "__main__" and sys.argv[1:2] == [_REQUEST_WORKER_FLAG] and len(sys.argv) in (2, 3):
    raise SystemExit(_request_worker_main())
