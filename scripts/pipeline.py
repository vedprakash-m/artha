#!/usr/bin/env python3
"""
scripts/pipeline.py — Artha declarative connector pipeline orchestrator.

Reads config/connectors.yaml, loads each enabled connector, authenticates
via lib/auth.py, and streams JSONL records to stdout.  Wraps every fetch
in the shared retry logic from lib/retry.py.

Usage
-----
    python scripts/pipeline.py [OPTIONS]

Options
-------
    --since  DATETIME   ISO-8601 start timestamp (default: 14 days ago)
    --source SOURCE     Fetch only the named connector (repeatable)
    --health            Diagnose from local cached evidence
    --connected         Explicit scoped, non-refreshing connected diagnosis
    --confirm-scope     Request native confirmation for one selected calendar
    --calendar-id ID    Explicit bound calendar ID (with --confirm-scope)
    --list              List all configured connectors and their status
    --dry-run           Show the local connector catalog without auth or fetch
    --verbose           Verbose logging to stderr
    --output PATH       Write JSONL in the machine-local directory; relative paths start there

Exit codes
----------
    0   All connectors fetched successfully (or health-check passed)
    1   One or more connectors health-check failed
    2   Configuration error (bad YAML, missing handler module, etc.)
    3   Partial success, or collection interrupted before finalization

Standalone collection writes only exception types, source names and timestamps
to pipeline-exit-diagnostics.jsonl in the machine-local directory on interruption.

Ref: supercharge.md §5.3–5.8
"""
from __future__ import annotations

import argparse
import contextlib
import copy
import hashlib
import importlib
import inspect
import io
import json
import math
import os
import platform
import queue
import re
import stat
import subprocess
import sys
import threading
import time
import uuid
from collections.abc import Mapping
from concurrent.futures import Future, TimeoutError as FutureTimeoutError, as_completed
from datetime import datetime, timezone, timedelta
from functools import wraps
from pathlib import Path
from typing import Any

if __name__ == "__main__":
    sys.dont_write_bytecode = True

# ---------------------------------------------------------------------------
# Bootstrap path so scripts/ is importable
# ---------------------------------------------------------------------------
_REPO_ROOT = Path(__file__).resolve().parent.parent
_SCRIPTS_DIR = Path(__file__).resolve().parent
if str(_SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(_SCRIPTS_DIR))

from catchup_core.session_lock import (  # noqa: E402
    SessionBusy, default_installation_dir, require_active_installation, session_lock, writer_fence,
)
from lib.bounded_process import (
    BoundedProcessCleanupError, run_bounded,
)
from lib.capability_scope import (
    connector_registration_error,
)
from lib.local_paths import _pipeline_plan_revision, local_dir_path, pipeline_checkpoint_path
from lib.credentials import CredentialStoreFull
from lib import pipeline_exit
from lib.cli_base import StrictArgumentParser

_SCHEMA_VALIDATION_AVAILABLE = True  # kept for backward compat with any external references

class _DeferredLogger:
    """Create the pipeline logger only when an operational route uses it."""

    def __init__(self) -> None:
        self._logger: Any = None

    def __getattr__(self, name: str) -> Any:
        if self._logger is None:
            from lib.logger import get_logger
            self._logger = get_logger("pipeline")
        return getattr(self._logger, name)


_log = _DeferredLogger()


def _pipeline_date(now: datetime) -> tuple[str, str]:
    from profile_loader import get
    from lib.calendar_time import owner_date

    day, zone, warning = owner_date(now, get("location.timezone"))
    if warning:
        print(f"[pipeline] {warning}", file=sys.stderr)
    return day, zone


def _begin_session_trace() -> str:
    from lib.logger import begin_session_trace
    return begin_session_trace()


def load_auth_context(
    conn: dict[str, Any],
    *,
    allow_refresh: bool = True,
    deadline: float | None = None,
) -> dict:
    from lib.auth import load_auth_context as _load
    if deadline is not None:
        return _load(conn, allow_refresh=allow_refresh, deadline=deadline)
    if allow_refresh:
        return _load(conn)
    return _load(conn, allow_refresh=False)


def with_retry(*args: Any, **kwargs: Any) -> Any:
    from lib.retry import with_retry as _retry
    return _retry(*args, **kwargs)


def _validate_connector_record(record: Any) -> Any:
    from schemas.connector_record import validate_record
    return validate_record(record)


# ---------------------------------------------------------------------------
# Constants
# ---------------------------------------------------------------------------
from lib.local_paths import CONNECTORS_REGISTRY as _CONNECTORS_YAML
_HEALTH_CHECK_MD = _REPO_ROOT / "state" / "health-check.md"
_CONNECTOR_PKG = "connectors"
_ALLOWED_MODULES = frozenset({
    "connectors.google_email", "connectors.msgraph_email", "connectors.imap_email",
    "connectors.google_calendar", "connectors.msgraph_calendar", "connectors.caldav_calendar",
    "connectors.canvas_lms", "connectors.onenote", "connectors.workiq_bridge",
    "connectors.ado_workitems", "connectors.outlookctl_bridge", "connectors.outlookctl_mail",
    "connectors.whatsapp_local", "connectors.imessage_local", "connectors.homeassistant",
    "connectors.slack", "connectors.todoist", "connectors.apple_reminders",
    "connectors.plaid_connector", "connectors.rss_feed", "connectors.api_discovery",
    "connectors.reddit",
})
_ALLOW_IN_MEMORY_POLICY: bool | None = False
_CHECKPOINT_JSON = pipeline_checkpoint_path()
_INITIAL_CHECKPOINT_JSON = globals().get("_INITIAL_CHECKPOINT_JSON", _CHECKPOINT_JSON)
_CONNECTOR_STATE_DIR = _REPO_ROOT / "state" / "connectors"
_HEALTH_CHECK_TIMEOUT = 45.0
_COLLECTION_BUDGET_MS = 55_000
_COLLECTION_DRAIN_SECONDS = 3.0
_COLLECTION_DRAIN_LIMIT_SECONDS = 1.0
_SNAPSHOT_BINDING_SECONDS = 2.0
_WORKER_DRAIN_SECONDS = .5
_WORKER_RETURN_MARGIN_SECONDS = .5
_EFFECT_REFUSED = object()


def _progress_path() -> Path:
    if _CHECKPOINT_JSON != _INITIAL_CHECKPOINT_JSON:
        return _CHECKPOINT_JSON
    return pipeline_checkpoint_path()


def _pipeline_process_fence(function):
    @wraps(function)
    def guarded(*args, **kwargs):
        if kwargs.get("dry_run", False):
            return function(*args, **kwargs)
        lock = session_lock(default_installation_dir() / "pipeline-process.lock")
        try:
            lock.__enter__()
        except SessionBusy as exc:
            print(f"[pipeline] REFUSED: Pipeline process is active ({exc}).", file=sys.stderr)
            return 3
        try:
            return function(*args, **kwargs)
        finally:
            lock.__exit__(None, None, None)
    return guarded


def _budget_hold_process_is_active(record: dict[str, Any]) -> bool:
    from checkpoint import process_is_alive

    sentinel = default_installation_dir() / "pipeline-running.lock"
    if sentinel.exists():
        try:
            with session_lock(sentinel):
                pass
        except SessionBusy:
            return True
    pid, created = record.get("process_pid"), record.get("process_created_at")
    if type(pid) is not int or pid <= 0 or not isinstance(created, str) or not created:
        raise ValueError("legacy held run; manual cancel required")
    try:
        if process_is_alive(pid, created):
            raise ValueError("budget-held run process is still alive")
    except OSError as exc:
        raise ValueError("budget-held run process identity unavailable") from exc
    return False


def _validate_replacement(cfg, connectors, source_filter, calendar_id, confirm_scope, frozen_windows):
    from lib.capability_scope import connector_eligibility

    grants = {}
    for conn in connectors:
        name = conn["name"]
        current = _current_connector_binding(cfg, name)
        if current is None:
            raise ValueError(f"{name}: binding is no longer configured")
        if current != conn:
            raise ValueError(f"{name}: binding changed")
        handler_path = conn.get("fetch", {}).get("handler", "")
        handler, decision = connector_eligibility(
            current, name=name, host=platform.system(), handler=handler_path,
            surface="personal", operation="fetch",
        )
        if decision.status != "available":
            raise ValueError(f"{name}: {decision.reason}")
        if not handler_path:
            raise ValueError(f"{name}: no fetch.handler defined")
        if name in (source_filter or ()):
            try:
                _load_handler(handler)
                load_auth_context(current)
            except Exception as exc:
                raise ValueError(f"{name}: {exc}") from exc
        if handler == "connectors.google_calendar":
            _calendar_selection(current, calendar_id)
            if name in (source_filter or ()) or confirm_scope:
                window = frozen_windows[name]
                kwargs = {"window_end": window["scope_window_end"]} if "scope_window_end" in window else {}
                if confirm_scope:
                    grants[name] = confirm_calendar_scope(current, since=window["lower_utc"], **kwargs)
                else:
                    from lib.connector_coverage import load_calendar_scope
                    grants[name] = load_calendar_scope(current, since=window["lower_utc"],
                                                       request_id=str(uuid.uuid4()), **kwargs)
    return grants


def _gate_pipeline_effect(claim: dict[str, Any], start: float, deadline: float | None, effect):
    from checkpoint import publish_pipeline_result_if_current

    def active_ms():
        now = time.monotonic()
        if deadline is not None and now >= deadline:
            return None
        return round((now - start) * 1000)

    gated = publish_pipeline_result_if_current(
        path=_progress_path(), run_id=claim["run_id"], attempt=claim["attempt"],
        generation=claim["generation"], active_ms_delta=active_ms, publish=lambda: (effect(),),
    )
    return _EFFECT_REFUSED if gated is None else gated[0]


def _pipeline_effect_refusal(claim: dict[str, Any], start: float, deadline: float | None) -> str:
    from checkpoint import PipelineCheckpointError, pipeline_effect_refusal

    now = time.monotonic()
    delta = None if deadline is not None and now >= deadline else round((now - start) * 1000)
    try:
        return pipeline_effect_refusal(
            path=_progress_path(), run_id=claim["run_id"], attempt=claim["attempt"],
            generation=claim["generation"], active_ms_delta=delta,
        )
    except (OSError, PipelineCheckpointError):
        return "checkpoint_unavailable"


class _DaemonWorkers:
    def __init__(self, count: int):
        self.queue = queue.Queue()
        self.stopped = threading.Event()
        self.cancelled = threading.Event()
        self.futures = []
        for _ in range(count):
            threading.Thread(target=self._worker, daemon=True).start()

    def _worker(self):
        while not self.stopped.is_set():
            try:
                future, function, args, kwargs, source_name = self.queue.get(timeout=0.1)
            except queue.Empty:
                continue
            if self.stopped.is_set() or not future.set_running_or_notify_cancel():
                continue
            started = time.monotonic()
            try:
                result = function(*args, **kwargs)
            except Exception as exc:
                future.finished_at = time.monotonic()
                future.set_exception(exc)
            except BaseException as exc:
                future.finished_at = time.monotonic()
                name = source_name if source_name is not None else "<worker>"
                reason = f"worker_exit: {name} ({type(exc).__name__})"
                future.set_result((name, [], future.finished_at - started, reason))
            else:
                future.finished_at = time.monotonic()
                future.set_result(result)

    def submit(self, function, *args, source_name=None, **kwargs):
        future = Future()
        self.futures.append(future)
        self.queue.put((future, function, args, kwargs, source_name))
        return future

    def __enter__(self):
        return self

    def cancel(self) -> None:
        self.cancelled.set()
        for future in self.futures:
            if not future.running():
                future.cancel()

    def drain(self, futures, deadline: float) -> None:
        deadline = min(deadline, time.monotonic() + _COLLECTION_DRAIN_LIMIT_SECONDS)
        for future in futures:
            if future.done():
                continue
            remaining = min(_WORKER_DRAIN_SECONDS, deadline - time.monotonic())
            if remaining <= 0:
                break
            try:
                future.result(timeout=remaining)
            except Exception:
                pass

    def __exit__(self, exc_type, *_args):
        already_cancelled = self.cancelled.is_set()
        self.cancel()
        self.stopped.set()
        if not already_cancelled and exc_type is None:
            self.drain(self.futures, time.monotonic() + _COLLECTION_DRAIN_LIMIT_SECONDS)


def _completed_before(futures, deadline):
    try:
        yield from as_completed(futures, timeout=None if math.isinf(deadline) else max(0, deadline - time.monotonic()))
    except FutureTimeoutError:
        return


def _accept_worker_records(future, name, lines, *, attempt, current_attempt, processed,
                           cutoff, binding_check, authority_check, classify, publishable, coverage, truncated):
    """Only the main thread may move a returned worker buffer into publication."""
    if (not processed or attempt != current_attempt
            or getattr(future, "finished_at", time.monotonic()) >= cutoff):
        coverage.discard(name)
        return False
    try:
        binding_check(name)
        if not authority_check():
            raise PermissionError("authorization changed")
        classified = classify(lines) if lines else None
    except Exception:
        coverage.discard(name)
        publishable.pop(name, None)
        return False
    if time.monotonic() >= cutoff:
        coverage.discard(name)
        publishable.pop(name, None)
        coverage.truncate(name, "budget_exhausted: collection cutoff")
        truncated.add(name)
        return False
    if classified is None:
        coverage.discard(name)
    else:
        publishable[name] = classified
    return True

# Connector staleness TTL thresholds (spec §2.1.3 FETCH state)
_STALE_WARN_SECS  = 4  * 3600   # >4 h  → warn
_STALE_ERROR_SECS = 24 * 3600   # >24 h → error
_STALE_CRIT_SECS  = 72 * 3600   # >72 h → critical

# Security allowlist — only these module paths may ever be loaded dynamically.
# YAML cannot override this; it is a hard-coded security boundary.
# To add a connector: register it here AND in connectors.yaml via PR.
def _derive_handler_map(config: dict[str, Any]) -> dict[str, str]:
    """Build connector handler map from connectors.yaml, validated against allowlist.

    Each top-level entry may specify a 'module' field; if absent, defaults to
    'connectors.<connector_name>'.  Only modules in _ALLOWED_MODULES are loaded.

    Emits [CRITICAL] and returns an empty dict if config is empty or malformed.
    """
    try:
        raw = config.get("connectors", {})
        if not raw:
            print(
                "[CRITICAL] connectors.yaml empty or missing 'connectors' key — no connectors loaded.",
                file=sys.stderr,
            )
            return {}
        result: dict[str, str] = {}
        for cfg in _normalize_connectors(config):
            name = cfg["name"]
            if not isinstance(cfg, dict):
                continue
            if not cfg.get("enabled", True):
                continue
            # Prefer explicit 'module' field; fall back to deriving stem from
            # fetch.handler path ("scripts/connectors/google_email.py" → "connectors.google_email")
            # before using the YAML key as a last resort ("connectors.gmail" would be wrong
            # when the module file is named differently, e.g. google_email.py).
            if "module" in cfg:
                module = cfg["module"]
            else:
                handler_path = cfg.get("fetch", {}).get("handler", "")
                if "/" in handler_path:
                    stem = Path(handler_path).stem  # "google_email"
                    module = f"connectors.{stem}"
                else:
                    module = f"connectors.{name}"
            if module not in _ALLOWED_MODULES or connector_registration_error(name, module):
                print(
                    f"[SECURITY] module {module!r} not in allowlist, skipping {name!r}",
                    file=sys.stderr,
                )
                continue
            result[name] = module
        if not result:
            print(
                "[CRITICAL] connectors.yaml parsed but no enabled+allowlisted connectors found.",
                file=sys.stderr,
            )
        return result
    except Exception as exc:
        print(
            f"[CRITICAL] connectors.yaml unreadable — no connectors loaded. Fix YAML and re-run. ({exc})",
            file=sys.stderr,
        )
        return {}



# ---------------------------------------------------------------------------
# Config loader
# ---------------------------------------------------------------------------

def _collection_budget_ms(cfg: dict[str, Any]) -> int:
    if "pipeline" not in cfg:
        return _COLLECTION_BUDGET_MS
    settings = cfg["pipeline"]
    if not isinstance(settings, dict):
        raise ValueError("invalid collection_budget_seconds")
    if "collection_budget_seconds" not in settings:
        return _COLLECTION_BUDGET_MS
    seconds = settings["collection_budget_seconds"]
    if type(seconds) is not int or not 55 <= seconds <= 3600:
        raise ValueError("invalid collection_budget_seconds")
    return seconds * 1000


def load_connectors_config(*, allow_unknown: bool = False) -> dict[str, Any]:
    """Load and validate config/connectors.yaml.  Exit 2 on error."""
    try:
        import yaml
    except ImportError:
        if allow_unknown:
            return {
                "connectors": {},
                "_catalog_status": "unknown",
                "_catalog_reason": "PyYAML unavailable in bare interpreter",
            }
        print("ERROR: PyYAML not installed.  Run: pip install pyyaml", file=sys.stderr)
        sys.exit(2)
    if not _CONNECTORS_YAML.exists():
        print(
            f"ERROR: connector registry not found at {_CONNECTORS_YAML}",
            file=sys.stderr,
        )
        sys.exit(2)
    try:
        from lib.action_policy import load_action_policy_yaml

        with open(_CONNECTORS_YAML, encoding="utf-8") as fh:
            cfg = load_action_policy_yaml(fh.read())
    except (yaml.YAMLError, ValueError) as exc:
        print(f"ERROR: failed to parse connectors.yaml: {exc}", file=sys.stderr)
        sys.exit(2)
    cfg = cfg or {}
    if isinstance(cfg, dict):
        _collection_budget_ms(cfg)
    return cfg


def _normalize_connectors(cfg: dict[str, Any]) -> list[dict[str, Any]]:
    """Normalize connectors config to a list of dicts, each with a 'name' key.

    Supports both formats:
      - Dict format (current): {gmail: {type: ...}, outlook_email: {type: ...}}
      - List format (future):  [{name: gmail, type: ...}, {name: outlook_email, ...}]
    """
    raw = cfg.get("connectors", {})
    if isinstance(raw, list):
        rows = [row for row in raw if isinstance(row, dict)]
    elif isinstance(raw, dict):
        rows = []
        for name, conf in raw.items():
            if isinstance(conf, dict):
                if conf.get("name", name) != name:
                    print(f"REFUSED: Connector {name!r} has a conflicting name.", file=sys.stderr)
                    continue
                rows.append({**conf, "name": name})
    else:
        return []
    names: dict[str, int] = {}
    for row in rows:
        name = row.get("name")
        if isinstance(name, str):
            names[name.casefold()] = names.get(name.casefold(), 0) + 1
    selected = []
    for row in rows:
        name = row.get("name")
        if isinstance(name, str) and names[name.casefold()] > 1:
            print(f"REFUSED: duplicate Connector {name!r}.", file=sys.stderr)
        elif isinstance(name, str):
            selected.append(row)
    return selected


def _current_connector_binding(
    cfg: dict[str, Any], name: str
) -> dict[str, Any] | None:
    """Reload the current policy binding; a missing policy is a revoked binding."""
    if not _CONNECTORS_YAML.exists():
        allow_in_memory = (
            _ALLOW_IN_MEMORY_POLICY
            if _ALLOW_IN_MEMORY_POLICY is not None
            else os.environ.get("PYTEST_CURRENT_TEST") is not None
        )
        if not allow_in_memory:
            return None
        current = cfg
    else:
        current = load_connectors_config()
    return next(
        (item for item in _normalize_connectors(current) if item.get("name") == name),
        None,
    )


def _write_platform_skip_sentinel(
    connector_name: str,
    current_platform: str,
    run_on: object,
) -> None:
    """DEBT-SYNC-001: Write a sentinel JSON to state/connectors/ when a connector is
    platform-skipped.  Other machines (or preflight) can inspect the sentinel to
    distinguish intentional-skip from stale-connector scenarios.

    File: state/connectors/<name>_platform_skipped.json
    """
    import json as _json_sent
    if os.environ.get("PYTEST_CURRENT_TEST"):
        return  # tests must not write sentinels into live state
    _artha_dir_sent = Path(__file__).resolve().parent.parent
    sentinel_dir = _artha_dir_sent / "state" / "connectors"
    try:
        sentinel_dir.mkdir(parents=True, exist_ok=True)
        sentinel_path = sentinel_dir / f"{connector_name}_platform_skipped.json"
        payload = {
            "connector": connector_name,
            "skipped_on_platform": current_platform,
            "run_on": run_on if isinstance(run_on, list) else [run_on],
            "skipped_at": __import__("datetime").datetime.now(__import__("datetime").timezone.utc).isoformat().replace("+00:00", "Z"),
        }
        sentinel_path.write_text(_json_sent.dumps(payload, indent=2) + "\n", encoding="utf-8")
    except Exception:  # noqa: BLE001
        pass  # sentinel writes are best-effort — never crash the pipeline


def _enabled_connectors(
    cfg: dict[str, Any],
    source_filter: list[str] | None,
    exclude_sources: list[str] | None = None,
    *,
    write_platform_sentinels: bool = True,
) -> list[dict[str, Any]]:
    """Return list of connector configs that are enabled (and optionally filtered).

    ``exclude_sources`` removes named connectors after the include filter — the
    capability the mixed-path coordinator needs to keep pilot scopes out of the
    incumbent fetch (re-artha §6.14).
    """
    current_platform = platform.system().lower()  # "darwin", "windows", "linux"
    from lib.capability_scope import connector_eligibility

    result = []
    for conn in _selected_connectors(cfg, source_filter, exclude_sources):
        if not conn.get("enabled", True):
            continue
        if source_filter and conn["name"] not in source_filter:
            continue
        if exclude_sources and conn["name"] in exclude_sources:
            continue
        handler_path = conn.get("fetch", {}).get("handler", "")
        _handler_identity, decision = connector_eligibility(
            conn,
            name=conn["name"],
            host=platform.system(),
            handler=handler_path,
            surface="personal",
            operation="fetch",
        )
        if decision.status in {"disabled", "held"}:
            continue
        if decision.surface != "personal":
            continue
        run_on = conn.get("run_on", "all")
        if run_on != "all":
            allowed = [run_on] if isinstance(run_on, str) else run_on
            if current_platform not in allowed:
                print(
                    f"[pipeline] SKIP {conn['name']} — "
                    f"platform {current_platform} not in run_on: {run_on}",
                    file=sys.stderr,
                )
                if write_platform_sentinels and not connector_registration_error(conn["name"], handler_path):
                    _write_platform_skip_sentinel(conn["name"], current_platform, run_on)
                continue
        result.append(conn)
    return result


def _selected_connectors(
    cfg: dict[str, Any],
    source_filter: list[str] | None,
    exclude_sources: list[str] | None = None,
) -> list[dict[str, Any]]:
    result = []
    for conn in _normalize_connectors(cfg):
        if source_filter and conn["name"] not in source_filter:
            continue
        if exclude_sources and conn["name"] in exclude_sources:
            continue
        if not conn.get("enabled", True) and not source_filter:
            continue
        result.append(conn)
    return result


# ---------------------------------------------------------------------------
# Handler loader
# ---------------------------------------------------------------------------


def _load_handler(handler_path: str) -> Any:
    """Dynamically import and return a connector handler module.

    Accepts only the resolved module identity, for example
    ``connectors.google_email``. Callers normalize and authorize that identity
    before importing it.

    Security: Only modules in _ALLOWED_MODULES may be loaded (§3.9.6).
    """
    module_name = handler_path
    if (
        not isinstance(module_name, str)
        or not module_name.startswith(_CONNECTOR_PKG + ".")
        or "/" in module_name
        or "\\" in module_name
        or ".py" in module_name
    ):
        raise ImportError(
            f"Handler '{module_name}' must be a canonical module identity "
            "and is not in the connector allowlist."
        )

    # DEBT-PLUG-001: Hard allowlist enforcement — no filesystem plugin scan.
    # _ALLOWED_MODULES is a genuine security boundary; YAML cannot override it.
    # The import allowlist derives from the reviewed Connector bindings.
    if module_name not in _ALLOWED_MODULES:
        raise ImportError(
            f"Handler '{module_name}' is not in the connector allowlist. "
            f"Register the Connector binding in lib/capability_scope.py and config/connectors.yaml. "
            f"Allowed: {sorted(_ALLOWED_MODULES)}."
        )
    try:
        return importlib.import_module(module_name)
    except ImportError as exc:
        raise ImportError(
            f"Cannot load handler '{module_name}': {exc}"
        ) from exc


def _parse_aware_datetime(value: str, label: str) -> datetime:
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except (TypeError, ValueError) as exc:
        raise ValueError(f"{label} must be an ISO-8601 timestamp") from exc
    if parsed.tzinfo is None:
        raise ValueError(f"{label} must be timezone-aware")
    return parsed.astimezone(timezone.utc)


def _coverage_gap(entry: Any, since: str) -> str:
    return ""


def _gap_backfill_window(
    gap: str,
    *,
    authorized_lower: str | None = None,
) -> tuple[str, str] | tuple[None, None]:
    return None, None


def _effective_fetch_window(
    entry: Any,
    since: str,
    upper_utc: str | None = None,
) -> tuple[str, str, str]:
    requested_start = _parse_aware_datetime(since, "requested lower bound")
    fetch_end = (
        _parse_aware_datetime(upper_utc, "frozen upper bound")
        if upper_utc is not None else datetime.now(timezone.utc)
    )
    return (
        requested_start.strftime("%Y-%m-%dT%H:%M:%SZ"),
        fetch_end.strftime("%Y-%m-%dT%H:%M:%SZ"),
        "",
    )


def _valid_checkpoint_windows(record, since, connectors):
    if record.get("lower_utc") != since or not isinstance(record.get("fetch_windows"), dict):
        return False
    from lib.capability_scope import purpose_relevant_fetch_connectors
    request = record.get("request_selection")
    required = request.get("sources") if isinstance(request, dict) else None
    relevant = purpose_relevant_fetch_connectors(connectors, host=platform.system(),
                                                 surface="personal", required_names=required or ())
    names = {conn["name"] for conn in relevant}
    if not names and not isinstance(request, dict):
        names = {conn["name"] for conn in connectors}
    if set(record["fetch_windows"]) != names and (
        isinstance(request, dict) or set(record["fetch_windows"]) != {conn["name"] for conn in connectors}
    ):
        return False
    try:
        global_upper = _parse_aware_datetime(record.get("upper_utc"), "frozen upper bound")
        requested = _parse_aware_datetime(since, "requested lower bound")
        for window in record["fetch_windows"].values():
            if not isinstance(window, dict) or not isinstance(window.get("coverage_gap"), str):
                return False
            lower = _parse_aware_datetime(window.get("lower_utc"), "frozen lower bound")
            upper = _parse_aware_datetime(window.get("upper_utc"), "frozen upper bound")
            if lower > upper and not (lower == requested and upper == global_upper):
                return False
            if "scope_window_end" in window:
                if window["scope_window_end"] != window["upper_utc"]:
                    return False
                _parse_aware_datetime(window["scope_window_end"], "frozen calendar upper bound")
    except (TypeError, ValueError):
        return False
    return True


def _planned_fetch_window(conn, entry, since, upper_utc):
    from lib.capability_scope import canonical_handler_identity

    if canonical_handler_identity(conn, kind="connector") == "connectors.google_calendar":
        fetch = conn.get("fetch", {})
        if "window_start" in fetch or "window_end" in fetch:
            from lib.connector_coverage import _calendar_policy, _calendar_time
            policy = _calendar_policy(conn)
            start = _calendar_time(policy.get("window_start", since), "window start")
            if "window_start" in policy:
                requested = _calendar_time(since, "window start")
                if requested < start:
                    raise ValueError("calendar_window_override")
                if requested > start:
                    raise ValueError("calendar_policy_override")
            end = _calendar_time(policy["window_end"], "window end") if "window_end" in policy else (
                max(start, _parse_aware_datetime(upper_utc, "frozen upper bound"))
                + timedelta(days=policy["window_days"])
            )
            if end <= start:
                raise ValueError("calendar_policy_override")
            return {"lower_utc": start.isoformat(), "upper_utc": end.isoformat(), "coverage_gap": "",
                    "scope_window_end": end.isoformat()}
        days = fetch.get("window_days", 14)
        if type(days) is int and 1 <= days <= 366:
            now = _parse_aware_datetime(upper_utc, "frozen upper bound")
            start = now - timedelta(days=days)
            requested = _parse_aware_datetime(since, "requested lower bound")
            if requested < start:
                raise ValueError("calendar_window_override")
            end = max(start, now) + timedelta(days=days)
            scope_end = end.isoformat()
            return {"lower_utc": start.isoformat(), "upper_utc": scope_end, "coverage_gap": "",
                    "scope_window_end": scope_end}
    lower, upper, gap = _effective_fetch_window(entry, since, upper_utc)
    return {"lower_utc": lower, "upper_utc": upper, "coverage_gap": gap}


def _calendar_lower_bound(connector, requested: str | None, now: datetime) -> str:
    from lib.connector_coverage import _calendar_policy, _calendar_time

    policy = _calendar_policy(connector)
    if "window_start" in policy:
        lower = _calendar_time(policy["window_start"], "window start")
    else:
        lower = (now - timedelta(days=policy["window_days"])).replace(microsecond=0)
    if requested is not None and _calendar_time(requested, "window start") < lower:
        raise ValueError("calendar_window_override")
    return lower.isoformat()


def _run_actions_captured(
    run_actions: Any,
    action_output: list[str] | None,
    *args: Any,
    **kwargs: Any,
) -> int:
    """Run action preparation with its console text captured, not printed.

    The captured text is written to the status file as UTF-8, so a legacy
    console encoding cannot fail the preparation.
    """
    out, err = io.StringIO(), io.StringIO()
    try:
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            return run_actions(*args, **kwargs)
    finally:
        if action_output is not None:
            action_output.extend(
                text.strip() for text in (out.getvalue(), err.getvalue())
                if text.strip()
            )


def _prepare_actions_from_snapshot(
    artha_dir: Path,
    body: bytes,
    *,
    grant: Any,
    cfg: dict[str, Any],
    since: str,
    owner_os_account: str,
    publication: Mapping[str, Any] | None = None,
    current_run_id: str | None = None,
    current_attempt: int | None = None,
    verbose: bool = False,
    deadline: float | None = None,
    action_output: list[str] | None = None,
) -> str:
    """Prepare proposals from already-validated in-memory snapshot bytes."""
    now = time.monotonic()
    if (
        deadline is not None
        and (
            not isinstance(deadline, (int, float))
            or isinstance(deadline, bool)
            or not math.isfinite(float(deadline))
            or deadline <= now
        )
    ):
        return "REFUSED_ACTION_PERMISSION"
    deadline = min(now + 60.0, deadline) if deadline is not None else now + 60.0
    if grant is None or not isinstance(body, bytes):
        return "REFUSED_CURRENT_RUN_AUTHORIZATION_UNAVAILABLE"
    if len(body) > 2_000_000:
        return "REFUSED_SNAPSHOT_TOO_LARGE"
    if (
        not isinstance(publication, Mapping)
        or publication.get("status") != "complete"
        or publication.get("run_id") != current_run_id
        or not isinstance(current_run_id, str)
        or not isinstance(publication.get("authorization_digest"), str)
        or publication.get("jsonl_sha256")
        != hashlib.sha256(body).hexdigest()
        or not _authorization_still_valid(
            cfg, publication.get("authorization_digest")
        )
    ):
        return "REFUSED_SNAPSHOT_UNVERIFIED"
    from lib.connector_coverage import CoverageStore
    coverage_store = CoverageStore()
    if coverage_store.current_run_id() != current_run_id:
        return "REFUSED_CURRENT_RUN_SUPERSEDED"
    if coverage_store.current_run_attempt() != current_attempt:
        return "REFUSED_CURRENT_RUN_AUTHORIZATION_UNAVAILABLE"
    from lib.local_paths import pipeline_authorization_allowed
    from action_orchestrator import _actions_enabled, _is_read_only
    if (
        not pipeline_authorization_allowed(cfg)
        or not _actions_enabled(artha_dir)
        or _is_read_only(artha_dir)
    ):
        return "REFUSED_ACTION_PERMISSION"
    from lib.connector_coverage import CalendarScopeGrant
    if not isinstance(grant, CalendarScopeGrant) or not grant.consumed:
        return "REFUSED_CURRENT_RUN_AUTHORIZATION_UNAVAILABLE"
    if grant.action_consumed:
        return "REFUSED_ACTION_PERMISSION"
    current = _current_connector_binding(cfg, "google_calendar")
    if current is None:
        return "REFUSED_ACTION_PERMISSION"
    try:
        request = _calendar_request_for_connector(
            current,
            since=since,
            owner_os_account=owner_os_account,
            grant=grant,
        )
        if request.revision != grant.request.revision:
            return "REFUSED_ACTION_PERMISSION"
        checked_store = CoverageStore()
        if checked_store.current_run_id() != current_run_id:
            return "REFUSED_CURRENT_RUN_SUPERSEDED"
        if checked_store.current_run_attempt() != current_attempt:
            return "REFUSED_CURRENT_RUN_AUTHORIZATION_UNAVAILABLE"
        if not _authorization_still_valid(
            cfg, publication.get("authorization_digest")
        ):
            return "REFUSED_ACTION_PERMISSION"
        if (
            publication.get("attempt") != current_attempt
            or type(current_attempt) is not int
            or current_attempt < 1
        ):
            return "REFUSED_CURRENT_RUN_AUTHORIZATION_UNAVAILABLE"
        record_connectors = publication.get("record_connectors")
        if (
            not isinstance(record_connectors, list)
            or not record_connectors
            or not all(
                isinstance(name, str) and name for name in record_connectors
            )
        ):
            return "REFUSED_SNAPSHOT_UNVERIFIED"
        from action_orchestrator import (
            ActionRunAuthority,
            run as _run_actions,
        )
        authority = ActionRunAuthority(
            body=body,
            run_id=current_run_id,
            attempt=current_attempt,
            body_sha256=publication["jsonl_sha256"],
            authorization_digest=publication["authorization_digest"],
            connectors=tuple(dict.fromkeys(record_connectors)),
            grant=grant,
            request=request,
        )
        prepared = _run_actions_captured(
            _run_actions,
            action_output,
            artha_dir,
            verbose=verbose,
            verified_snapshot_body=body,
            action_authority=authority,
            deadline=min(
                time.monotonic() + 60.0,
                deadline if deadline is not None else math.inf,
            ),
        )
        if prepared < 0:
            return "REFUSED_ACTION_PERMISSION"
    except PermissionError:
        return "REFUSED_ACTION_PERMISSION"
    return f"PREPARED | proposals={prepared}"


def confirm_calendar_scope(
    connector: dict[str, Any],
    *,
    since: str,
    owner_os_account: str = "",
    verifier: Any = None,
    window_end: str | None = None,
) -> "_CalendarScopeGrant":
    """Create a one-use native confirmation for one selected calendar."""
    from lib.connector_coverage import confirm_calendar_scope as _confirm
    if verifier is not None:
        raise PermissionError("calendar_verifier_override")
    return _confirm(
        connector,
        since=since,
        owner_os_account=owner_os_account,
        request_id=str(uuid.uuid4()),
        window_end=window_end,
    )


def _windows_console_mode(fd: int) -> bool:
    import ctypes
    import msvcrt

    mode = ctypes.c_ulong()
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    return bool(kernel.GetConsoleMode(ctypes.c_void_p(msvcrt.get_osfhandle(fd)), ctypes.byref(mode)))


def _foreground_terminal(handles: tuple[int, ...]) -> bool:
    # tcgetpgrp fails on a terminal that does not control this process, so no name comparison is needed;
    # on macOS the name of /dev/tty never equals the name of the terminal behind it.
    return all(os.isatty(fd) and os.tcgetpgrp(fd) == os.getpgrp() for fd in handles)


def _native_calendar_verifier(request: Any, _owner: str) -> Any:
    from lib.connector_coverage import NativeScopeDecision

    system = platform.system()
    if system not in {"Windows", "Darwin"}:
        raise PermissionError("unsupported_platform")
    reason = "windows_console_required" if system == "Windows" else "terminal_required"
    try:
        handles = (sys.stdin.fileno(), sys.stdout.fileno())
        console = (all(os.isatty(fd) and _windows_console_mode(fd) for fd in handles)
                   if system == "Windows" else _foreground_terminal((*handles, sys.stderr.fileno())))
    except (AttributeError, OSError, ValueError):
        console = False
    if not console:
        raise PermissionError(reason)
    print(f"Google Calendar owner account: {request.account_ref}", file=sys.stderr, flush=True)
    print(f"Calendar ID: {request.calendar_id}", file=sys.stderr, flush=True)
    print("Type the calendar ID exactly to confirm: ", end="", file=sys.stderr, flush=True)
    try:
        typed = input("")
    except (EOFError, KeyboardInterrupt):
        raise PermissionError("calendar_confirmation_cancelled") from None
    if typed != request.calendar_id:
        raise PermissionError("calendar_confirmation_mismatch")
    return NativeScopeDecision(True, request.account_ref, request.request_id, request.revision)


def _calendar_selection(connector: dict[str, Any], calendar_id: str | None) -> str:
    from lib.connector_coverage import calendar_bound_account

    fetch = connector.get("fetch")
    ids = fetch.get("calendar_ids") if isinstance(fetch, dict) else None
    if not isinstance(ids, list) or len(ids) != 1 or not isinstance(ids[0], str) or not ids[0].strip():
        raise ValueError("calendar_selection_unavailable")
    selected = ids[0]
    if selected != selected.strip() or selected == "primary":
        raise ValueError("calendar_selection_unavailable")
    if calendar_id is not None and calendar_id != selected:
        raise ValueError("calendar_selection_mismatch")
    return calendar_bound_account(connector)


def scope_allows_fetch(grant: "_CalendarScopeGrant") -> bool:
    from lib.connector_coverage import CalendarScopeGrant
    return isinstance(grant, CalendarScopeGrant) and not grant.consumed


def consume_calendar_grant(grant: "_CalendarScopeGrant") -> None:
    """Consume a grant without re-using a copied or serialized response."""
    from lib.connector_coverage import CalendarScopeGrant
    if not isinstance(grant, CalendarScopeGrant):
        raise PermissionError("calendar scope confirmation is unavailable")
    grant.consume(grant.request)


def _calendar_request_for_connector(
    connector: dict[str, Any],
    *,
    since: str,
    owner_os_account: str = "",
    grant: "_CalendarScopeGrant | None" = None,
) -> "_CalendarScopeRequest":
    from lib.connector_coverage import calendar_scope_request

    if grant is None:
        return calendar_scope_request(
            connector,
            since=since,
            owner_os_account=owner_os_account,
            request_id=str(uuid.uuid4()),
        )
    return calendar_scope_request(
        connector,
        since=since,
        owner_os_account=owner_os_account,
        request_id=grant.request.request_id,
        window_end=grant.request.window_end,
    )


def _verify_calendar_binding(
    cfg: dict[str, Any],
    name: str,
    expected: dict[str, Any],
    since: str,
    owner_os_account: str,
    request: "_CalendarScopeRequest | None",
) -> None:
    current = _current_connector_binding(cfg, name)
    if current is None:
        raise PermissionError("connector binding is no longer configured")
    if current != expected:
        raise PermissionError("connector binding changed before collection")
    if request is not None:
        from lib.connector_coverage import calendar_scope_request
        latest_request = calendar_scope_request(
            current,
            since=since,
            owner_os_account=owner_os_account,
            request_id=request.request_id,
            window_end=request.window_end,
        )
        if latest_request.revision != request.revision:
            raise PermissionError("calendar selection changed after confirmation")


def _calendar_pre_effect(cfg: dict[str, Any], digest: str, claim: tuple[str, int] | None = None,
                         receipt_revision: dict[str, Any] | None = None) -> None:
    from lib.connector_coverage import CoverageStore, revalidate_calendar_receipt
    from lib.local_paths import pipeline_authorization_allowed, pipeline_authorization_digest

    try:
        current = load_connectors_config()
        if (not pipeline_authorization_allowed(current)
                or pipeline_authorization_digest(current) != digest):
            raise PermissionError("calendar_authority_revoked")
        current_claim = CoverageStore().current_run_claim() if claim is not None else None
    except PermissionError:
        raise
    except (OSError, ValueError, SystemExit):
        raise PermissionError("calendar_authority_revoked") from None
    if claim is not None and current_claim != claim:
        raise PermissionError("calendar_run_revoked")
    if receipt_revision is not None:
        revalidate_calendar_receipt(receipt_revision)


def _scan_destination_record(record: dict[str, Any]) -> bool | None:
    """Return True only when the bounded destination record is scanned clean."""
    try:
        import pii_guard
        found, _types = pii_guard.scan(
            json.dumps(record, sort_keys=True, ensure_ascii=False)
        )
        return not found
    except Exception:
        return None


def _project_calendar_record(record: dict[str, Any], fields: Any = None, *,
                             grant_revision: str | None = None) -> dict[str, Any]:
    """Drop calendar fields not admitted to the owner synthesis destination."""
    from lib.connector_coverage import CALENDAR_DEFAULT_FIELDS, CALENDAR_DESTINATION_FIELDS

    if not isinstance(record, dict):
        raise ValueError("calendar destination projection rejected")
    policy = set(fields) if isinstance(fields, (list, tuple)) else set(CALENDAR_DEFAULT_FIELDS)
    if "source" not in policy:
        raise ValueError("calendar destination projection rejected")
    if fields is None and any(field not in record for field in ("id", "source", "start", "end", "status",
                                                                  "all_day", "calendar_id")):
        if record.get("status") != "cancelled":
            raise ValueError("calendar destination projection rejected")
    expected_types = {
        "id": str,
        "source": str,
        "start": str,
        "end": str,
        "status": str,
        "all_day": bool,
        "calendar_id": str,
        "date_iso": str,
    }
    if record.get("status") == "cancelled" and not record.get("start"):
        expected_types = {"id": str, "source": str, "status": str, "calendar_id": str}
        if not isinstance(record.get("version"), str) and not isinstance(record.get("updated"), str):
            raise ValueError("calendar destination projection rejected")
        if (not {"account", "calendar_id"} <= policy
                or not {"updated", "version"} & policy
                or record.get("recurring") and "occurrence_id" not in policy):
            raise ValueError("calendar cancellation policy unavailable")
    projected = {field: record[field] for field in policy & set(CALENDAR_DESTINATION_FIELDS) if field in record}
    projected.pop("grant_revision", None)
    if isinstance(grant_revision, str) and grant_revision.strip():
        projected["grant_revision"] = grant_revision
    if "title" in policy and "title" not in projected and isinstance(record.get("summary"), str):
        projected["title"] = record["summary"]
    if "date_iso" in policy and "date_iso" not in projected and isinstance(record.get("start"), str):
        projected["date_iso"] = record["start"]
    for field, expected_type in expected_types.items():
        if field not in policy:
            continue
        value = projected.get(field)
        if field == "id" and value is None:
            continue
        if (
            value is None
            or type(value) is not expected_type
            or (expected_type is str and not value)
        ):
            raise ValueError("calendar destination projection rejected")
    for field in ("account", "grant_revision", "version", "updated", "occurrence_id",
                  "recurring_event_id", "occurrence_start", "title"):
        if field in projected and (not isinstance(projected[field], str) or not projected[field].strip()):
            raise ValueError("calendar destination projection rejected")
    if "recurring" in projected and type(projected["recurring"]) is not bool:
        raise ValueError("calendar destination projection rejected")
    projected["source"] = "google_calendar"
    try:
        _validate_connector_record(projected)
    except (TypeError, ValueError):
        raise ValueError("calendar destination schema invalid") from None
    scan_result = _scan_destination_record(projected)
    if scan_result is None:
        raise ValueError("destination scan unavailable")
    if not scan_result:
        raise ValueError("calendar destination projection rejected")
    return projected


def _fixed_record_rejection_reason(stage: str, error: Exception) -> str:
    if stage == "schema":
        return "record validation failed"
    if str(error).startswith("calendar cancellation") or str(error) == "calendar destination schema invalid":
        return str(error)
    if str(error) == "destination scan unavailable":
        return "destination scan unavailable"
    return "calendar destination projection rejected"


# ---------------------------------------------------------------------------
# Low-level connector fetch (module-level; used by run_pipeline + fetch_single)
# ---------------------------------------------------------------------------

def _fetch_one(
    name: str,
    handler: Any,
    auth_ctx: dict,
    fetch_cfg: dict,
    retry_cfg: dict,
    *,
    since: str,
    upper_bound: str | None = None,
    scope_revision: str = "",
    coverage_gap: str = "",
    registry: "_GuardrailRegistry | None" = None,
    coverage: "_CoverageCollector | None" = None,
    scope_request: "_CalendarScopeRequest | None" = None,
    scope_grant: "_CalendarScopeGrant | None" = None,
    scope_claim: tuple[str, int] | None = None,
    binding_check: Any = None,
    adapter_identity: str | None = None,
    deadline: float | None = None,
    cancel_event: Any = None,
) -> tuple[str, list[str], float, str | None]:
    """Fetch one connector; return (name, jsonl_lines, elapsed_sec, error).

    Extracted from run_pipeline() inner scope so it can be reused by
    fetch_single() for callers that need direct per-connector access.

    When ``coverage`` is given, the run's outcome (records, rejected records,
    handler-reported scope failures, error) is added to it so a rejected record
    degrades the exact scope instead of silently shrinking the result.
    """
    from lib.connector_coverage import ConnectorRun
    try:
        from middleware.guardrails import TripwireResult
    except ImportError:
        TripwireResult = None  # type: ignore[misc,assignment]

    t0 = time.monotonic()
    if deadline is not None and t0 >= deadline:
        return name, [], 0.0, "shared collection deadline exhausted"
    extra_kwargs: dict[str, Any] = {}
    for key, val in fetch_cfg.items():
        if key not in ("handler", "max_results"):
            extra_kwargs[key] = val
    source_tag = extra_kwargs.pop("source_tag", name)
    from lib.capability_scope import canonical_handler_identity
    handler_identity = canonical_handler_identity(
        {"fetch": fetch_cfg}, kind="connector", handler=adapter_identity or fetch_cfg.get("handler"),
    )
    if name == "gmail" or handler_identity == "connectors.google_email":
        from connectors.google_email import GMAIL_MAX_RECORDS
        default_results = GMAIL_MAX_RECORDS
    else:
        default_results = 200
    max_results = fetch_cfg.get("max_results", default_results)
    max_retries = retry_cfg.get("max_attempts", 3)
    base_delay = retry_cfg.get("base_delay_seconds", 1.0)
    backoff_mult = retry_cfg.get("backoff_multiplier", 2.0)
    max_delay = retry_cfg.get("max_delay_seconds", 30.0)

    lines: list[str] = []
    attempt_number = 0
    confirmed_session = None
    if scope_request is not None or scope_grant is not None:
        from lib.capability_scope import normalize_handler_path
        selected_adapter = normalize_handler_path(
            adapter_identity or fetch_cfg.get("handler")
        )
        if (
            selected_adapter != "connectors.google_calendar"
            or scope_request is None
            or scope_grant is None
        ):
            raise PermissionError("calendar scope confirmation is unavailable")
        if binding_check is not None and not callable(binding_check):
            raise TypeError("calendar binding check must be callable")
        if binding_check is not None:
            binding_check()
        if scope_claim is None:
            scope_grant.consume(scope_request)
        else:
            scope_grant.consume(scope_request, claim=scope_claim)
        confirmed_session = handler.prepare_confirmed_session(
            auth_ctx, scope_request.account_ref, scope_request.calendar_id
        )

    # ── AFW-1: Tool guardrail check before fetch ──────────────────────────────
    if registry is not None and TripwireResult is not None:
        try:
            _ctx = {"connector": name, "action_type": f"connector.{name}"}
            _gr_out = registry.run_tool_guardrails(_ctx, fetch_cfg)
            if _gr_out.result != TripwireResult.PASS:
                elapsed = time.monotonic() - t0
                _g_err = f"guardrail:{_gr_out.result.value} — {_gr_out.message}"
                if coverage is not None:
                    coverage.add(ConnectorRun(name, 0, 0, [], _g_err, [], elapsed))
                return (name, [], elapsed, _g_err)
        except Exception as _gr_exc:  # noqa: BLE001
            # Guardrail failure must never silently drop data — log and continue
            _log.warning("guardrail.tool.error", connector=name, error=str(_gr_exc))

    _val_errors: list[int] = [0]  # DEBT-009: mutable cell for nonlocal reference
    _val_reasons: list[str] = []   # first few rejection reasons (no record content)

    def _do_fetch() -> int:
        nonlocal attempt_number
        attempt = attempt_number
        attempt_number += 1
        if coverage is not None:
            coverage.begin_attempt(name, attempt)
        if cancel_event is not None and cancel_event.is_set():
            raise TimeoutError("shared collection deadline exhausted")
        if deadline is not None and time.monotonic() >= deadline - (0.01 if attempt else 0):
            raise TimeoutError("shared collection deadline exhausted")
        count = 0
        attempt_lines: list[str] = []
        attempt_errors = 0
        attempt_reasons: list[str] = []
        if _tracker is not None:
            _tracker.scopes.clear()
            _tracker.rejected = 0
            _tracker.rejection_reasons.clear()
            _tracker.collection_cursors.clear()
            _tracker.full_listings.clear()
            _tracker.deleted_collections.clear()
            _tracker.cursor = None
            _tracker.cursor_binding = None
            _tracker.cursor_reset = False
            _tracker.delta = False
        try:
            if binding_check is not None:
                binding_check()
            if scope_request is None:
                handler_kwargs = dict(extra_kwargs)
                selected_adapter = canonical_handler_identity(
                    {"fetch": fetch_cfg}, kind="connector",
                    handler=adapter_identity or fetch_cfg.get("handler"),
                )
                if selected_adapter == "connectors.google_email" and binding_check is not None:
                    handler_kwargs["authorization_check"] = binding_check
                if deadline is not None and (
                    selected_adapter in {"connectors.outlookctl_mail", "connectors.ado_workitems"}
                    or any(parameter.kind == inspect.Parameter.VAR_KEYWORD
                           for parameter in inspect.signature(handler.fetch).parameters.values())
                ):
                    handler_kwargs["deadline"] = deadline
                records = handler.fetch(
                    since=since,
                    **({"until": upper_bound} if upper_bound is not None else {}),
                    max_results=max_results,
                    auth_context=auth_ctx,
                    source_tag=source_tag,
                    **handler_kwargs,
                )
            else:
                from lib.connector_coverage import CoverageStore
                account = getattr(scope_request, "account_ref", None)
                consent = getattr(scope_request, "consent_revision", None)
                calendar = getattr(scope_request, "calendar_id", None)
                prior_cursor = (CoverageStore().calendar_cursor(account, calendar, consent)
                                if isinstance(account, str) and isinstance(calendar, str)
                                and isinstance(consent, str) else None)
                records = handler.fetch_confirmed(
                    verified_session=confirmed_session,
                    request=scope_request,
                    max_results=max_results,
                    source_tag=source_tag,
                    **({"sync_cursor": prior_cursor} if prior_cursor is not None else {}),
                    **({"deadline": deadline} if deadline is not None else {}),
                )
            for record in records:
                if (cancel_event is not None and cancel_event.is_set()
                        or deadline is not None and time.monotonic() >= deadline):
                    raise TimeoutError("shared collection deadline exhausted")
                if isinstance(record, dict) and scope_request is not None:
                    record = dict(record)
                    if "account" in getattr(scope_request, "fields", ()) and isinstance(scope_request.account_ref, str):
                        record["account"] = scope_request.account_ref
                # DEBT-009 / DEBT-SCHEMA-001: Schema-on-write validation at system boundary.
                # Malformed records are SKIPPED with a WARNING (never crash pipeline).
                try:
                    _validated = _validate_connector_record(record)
                except (TypeError, ValueError) as _vex:
                    attempt_errors += 1
                    if (isinstance(record, dict) and record.get("status") == "cancelled"
                            and not record.get("start") and _tracker is not None):
                        _tracker.cursor = None
                        _tracker.cursor_binding = None
                        _tracker.collection_cursors.clear()
                        if len(attempt_reasons) < 5:
                            attempt_reasons.append("calendar cancellation identity unavailable")
                    elif len(attempt_reasons) < 5:
                        attempt_reasons.append(_fixed_record_rejection_reason("schema", _vex))
                    _log.warning(
                        "schema.validation_error",
                        connector=name,
                        error="record validation failed",
                    )
                    print(
                        f"[pipeline] SCHEMA WARN {name}: record skipped - record validation failed",
                        file=sys.stderr,
                    )
                    continue
                # D-21: connectors keep native fields; consumers still get a derived date_iso.
                if "date_iso" not in record and _validated.date_iso:
                    record["date_iso"] = _validated.date_iso
                if scope_request is not None:
                    try:
                        record = _project_calendar_record(
                            record, getattr(scope_request, "fields", None),
                            grant_revision=getattr(scope_request, "consent_revision", None),
                        )
                    except ValueError as exc:
                        attempt_errors += 1
                        if len(attempt_reasons) < 5:
                            attempt_reasons.append(
                                _fixed_record_rejection_reason("projection", exc)
                            )
                        _log.warning(
                            "calendar.destination_rejected",
                            connector=name,
                            error=_fixed_record_rejection_reason("projection", exc),
                        )
                        continue
                line = json.dumps(record, ensure_ascii=False, default=str)
                if (cancel_event is not None and cancel_event.is_set()
                        or deadline is not None and time.monotonic() >= deadline):
                    raise TimeoutError("shared collection deadline exhausted")
                attempt_lines.append(line)
                if coverage is not None:
                    coverage.accept(name, line, attempt)
                count += 1
            if binding_check is not None:
                try:
                    binding_check()
                except Exception:
                    attempt_lines.clear()
                    if coverage is not None:
                        coverage.abandon(name, attempt)
                    raise
        except RuntimeError:
            if attempt < max_retries:
                attempt_lines.clear()
                if coverage is not None:
                    coverage.abandon(name, attempt)
            raise
        finally:
            lines[:] = attempt_lines
            _val_errors[0] = attempt_errors + (_tracker.rejected if _tracker is not None else 0)
            _val_reasons[:] = attempt_reasons + (
                _tracker.rejection_reasons if _tracker is not None else []
            )
        return count

    _tracker_cm = coverage.track(name) if coverage is not None else None
    _tracker = _tracker_cm.__enter__() if _tracker_cm is not None else None

    def _finish(error: str | None, elapsed: float) -> None:
        if _tracker_cm is not None:
            _tracker_cm.__exit__(None, None, None)
        if coverage is not None and (cancel_event is None or not cancel_event.is_set()):
            scopes = list(_tracker.scopes) if _tracker is not None else []
            if error == "shared collection deadline exhausted" and not scopes:
                from lib.connector_coverage import ScopeResult
                scopes = [ScopeResult(name, "truncated", records=len(lines),
                                      reason="budget_exhausted: collection cutoff")]
                error = None
            coverage.add(ConnectorRun(
                connector=name, records=len(lines), rejected=_val_errors[0],
                rejection_reasons=list(_val_reasons), error=error,
                scopes=scopes, elapsed=elapsed,
                window_start=scope_request.window_start if scope_request is not None else since,
                window_end=scope_request.window_end if scope_request is not None else upper_bound,
                scope_revision=scope_revision,
                coverage_gap=coverage_gap,
                cursor=_tracker.cursor if _tracker is not None else None,
                cursor_binding=_tracker.cursor_binding if _tracker is not None else None,
                full_listings=dict(_tracker.full_listings) if _tracker is not None and _tracker.full_listings else None,
            ))

    try:
        with_retry(
            _do_fetch,
            max_retries=min(max_retries, 1) if name == "outlookctl_mail" else max_retries,
            base_delay=base_delay,
            backoff_mult=backoff_mult,
            max_delay=max_delay,
            context=f"pipeline.{name}",
            label=name,
            retryable_exceptions=(RuntimeError,),
            deadline=deadline,
            **({"min_retry_remaining": 10} if name == "outlookctl_mail" and deadline is not None else {}),
        )
        elapsed = time.monotonic() - t0
        _finish(None, elapsed)
        return (name, lines, elapsed, None)
    except Exception as exc:
        elapsed = time.monotonic() - t0
        error = str(exc)
        if (not isinstance(exc, CredentialStoreFull) and deadline is not None
                and time.monotonic() >= deadline - 0.01):
            error = (
                f"{error}; shared collection deadline exhausted"
                if name == "outlookctl_mail" and error.startswith("outlookctl_mail:")
                else "shared collection deadline exhausted"
            )
        _finish(error, elapsed)
        return (name, lines, elapsed, error)
    except BaseException:
        if _tracker_cm is not None:
            _tracker_cm.__exit__(None, None, None)
        raise


def _record_coverage(
    collector: "_CoverageCollector",
    store: "_CoverageStore | None" = None,
    *,
    at: str | None = None,
    run_id: str | None = None,
    attempt: int | None = None,
    gate=None,
) -> str:
    """Persist this run's connector coverage and return the compact Briefing line.

    Counts and statuses only (no record content).  A failure to persist never
    aborts the pipeline, but the returned line still reflects this run.
    """
    from lib.connector_coverage import CoverageStore, line_from_store
    store = store or CoverageStore()
    runs: list[Any] = []
    run_id = run_id or f"coverage:{at or datetime.now(timezone.utc).isoformat()}"
    def publish():
        for run in collector.runs:
            runs.append(run)
            store.record(run, at=at, run_id=run_id, attempt=attempt)
        inventory = collector.inventory()
        if not inventory:
            inventory = {
                run.connector: [
                    {"scope": scope.scope, "key": scope.key or scope.scope}
                    for scope in run.scopes
                ]
                for run in collector.runs
                if run.status() != "expected_skip"
            }
        committed = store.mark_current(inventory, at=at, run_id=run_id)
        return line_from_store(store, now=at, current_run_id=run_id, committed_data=committed)

    try:
        if gate is not None:
            result = gate(publish)
            return None if result is _EFFECT_REFUSED else result
        return publish()
    except OSError as exc:
        print(f"[pipeline] WARNING: coverage persistence failed: {exc}", file=sys.stderr)
        return "Coverage: incomplete: current run persistence not verified; no all-clear."


def _post_fetch_checks(
    runs: list[Any],
    entries: dict[str, Any],
    *,
    error_count: int,
    now: str | None = None,
) -> list[Any]:
    """Post-fetch gate checks that read this run's coverage and persisted history.

    They replace callbacks that returned ``True`` unconditionally.  A failure
    names the exact scope; it degrades coverage and never aborts the Catch-up.
    """
    from lib.connector_coverage import CHRONIC_GAP_DAYS
    from datetime import datetime as _dt, timezone as _tz

    def at_least_one_connector_succeeded() -> bool:
        return not runs or error_count < len(runs)

    def no_degraded_or_unavailable_scope() -> bool:
        return all(r.status() in {"complete", "expected_skip"} for r in runs)

    def no_chronic_connector_failure() -> bool:
        current = _dt.fromisoformat(now.replace("Z", "+00:00")) if now else _dt.now(_tz.utc)
        for entry in entries.values():
            since = (entry or {}).get("failing_since")
            if since:
                age = (current - _dt.fromisoformat(since.replace("Z", "+00:00"))).days
                if age >= CHRONIC_GAP_DAYS:
                    return False
        return True

    return [at_least_one_connector_succeeded, no_degraded_or_unavailable_scope,
            no_chronic_connector_failure]


def _terminal_collection_outcome(coverage) -> str | None:
    terminal = {run.connector for run in coverage.runs}
    if not coverage.expected:
        return "unavailable" if coverage.runs else None
    if not set(coverage.expected) <= terminal:
        return None
    positives = any(run.records > 0 or run.status() == "complete" for run in coverage.runs
                    if run.connector in coverage.expected)
    return "degraded" if positives else "unavailable"


def _failed_required_scopes(coverage) -> set[str]:
    return {
        run.connector for run in coverage.runs
        if run.connector in coverage.expected and not run.error
        and any(scope.status in {"failed", "truncated"} for scope in run.scopes)
    }


def _snapshot_disposition(runs, qualified_occupancy, destination_held, has_lines) -> str:
    statuses = {run.connector: run.status() for run in runs}
    applicable = {name for name, status in statuses.items() if status != "expected_skip"}
    if destination_held and not has_lines:
        return "held"
    if any(status not in {"complete", "expected_skip"} for status in statuses.values()) or destination_held:
        return "qualified" if applicable <= qualified_occupancy and not destination_held else "degraded"
    return "complete"


def _post_process_checks(
    runs: list[Any],
    *,
    total_records: int,
    output_path: "Path | None",
) -> list[Any]:
    """Post-process gate: no record was silently dropped and the snapshot exists."""

    def no_rejected_records() -> bool:
        return all(r.rejected == 0 for r in runs)

    def output_snapshot_written() -> bool:
        if output_path is None or total_records == 0:
            return True
        try:
            return Path(output_path).is_file() and Path(output_path).stat().st_size > 0
        except OSError:
            return False

    return [no_rejected_records, output_snapshot_written]


def _gate_failure_message(gate: str, result: Any) -> str:
    failed = [c["name"] for c in result.checks if not c["passed"]]
    return f"Quality gate '{gate}' FAILED — {', '.join(failed) or 'unknown check'}"


def outlookctl_mail_binding_reason(binding: Any, host: str) -> str:
    """Exact Work mail policy at the shared dispatch boundary."""
    if not isinstance(binding, dict):
        return "outlookctl_mail: binding missing"
    if binding.get("ownership") != "work":
        return "outlookctl_mail: ownership must be work"
    if binding.get("operation") != "fetch":
        return "outlookctl_mail: operation must be fetch"
    if binding.get("run_on") != "windows":
        return "outlookctl_mail: run_on must be windows"
    if not binding.get("enabled", True):
        return "outlookctl_mail: binding disabled"
    if host.casefold() != "windows":
        return "outlookctl_mail: unsupported host"
    if "fetch" in binding:
        fetch = binding["fetch"]
        if not isinstance(fetch, dict) or (
            "handler" in fetch and fetch["handler"] not in (
                "connectors.outlookctl_mail", "scripts/connectors/outlookctl_mail.py",
            )
        ):
            return "outlookctl_mail: unauthorized handler"
    return ""


def outlookctl_mail_eligibility(binding: Any, host: str, surface: str = "work") -> tuple[str, str]:
    """Resolve the exact Work mail binding and shared capability policy."""
    reason = outlookctl_mail_binding_reason(binding, host)
    if reason:
        return "", reason
    from lib.capability_scope import connector_eligibility
    fetch = binding.get("fetch")
    handler = fetch.get("handler") if isinstance(fetch, dict) else None
    handler = handler or "connectors.outlookctl_mail"
    eligibility_binding = binding
    if not fetch:
        eligibility_binding = {**binding, "fetch": {"handler": handler}}
    identity, decision = connector_eligibility(
        eligibility_binding, name="outlookctl_mail", host=host,
        handler=handler, surface=surface, operation="fetch",
    )
    if decision.status == "available":
        return identity, ""
    if decision.reason == "work_isolated":
        return identity, decision.reason
    if decision.status == "held":
        return identity, f"outlookctl_mail: binding held: {decision.reason}"
    return identity, f"outlookctl_mail: {decision.reason}"


def fetch_single(
    connector_name: str,
    cfg: dict[str, Any],
    *,
    auth_ctx: dict | None = None,
    verbose: bool = False,
    since: str | None = None,
    scope_grant: "_CalendarScopeGrant | None" = None,
    scope_verifier: Any = None,
    owner_os_account: str = "",
    surface: str = "personal",
    deadline: float | None = None,
    receipt_revision: dict | None = None,
    **extra_fetch: Any,
) -> tuple[list[str], float, str | None]:
    """Fetch a single Personal connector; returns (lines, elapsed_sec, error).

    Non-Personal surfaces must not enter this dispatch path.
    """
    if surface != "personal":
        return ([], 0.0, "personal_surface_required")
    return _fetch_single(
        connector_name, cfg, surface="personal", auth_ctx=auth_ctx, verbose=verbose,
        since=since, scope_grant=scope_grant, scope_verifier=scope_verifier,
        owner_os_account=owner_os_account, deadline=deadline, receipt_revision=receipt_revision, **extra_fetch,
    )


_WORK_SINGLE_CONNECTORS = frozenset({
    "ado_workitems", "outlookctl_mail", "outlookctl_bridge", "outlook_calendar", "outlook_email",
})
_WORK_REVIEWED_FETCH_CONNECTORS = frozenset({
    "outlookctl_bridge", "outlook_calendar", "outlook_email",
})
_WORK_BOUND_FETCH_CONNECTORS = _WORK_SINGLE_CONNECTORS - {"outlookctl_mail"}


def fetch_work_single(
    connector_name: str,
    cfg: dict[str, Any],
    *,
    surface: str = "work",
    **kwargs: Any,
) -> tuple[list[str], float, str | None]:
    """Restricted Work dispatch; only work_loop.py calls this entry point.

    Work ownership and the selected connector binding are checked before import and auth.
    """
    if surface != "work":
        return ([], 0.0, "work_surface_required")
    if not isinstance(connector_name, str) or connector_name not in _WORK_SINGLE_CONNECTORS:
        return ([], 0.0, "work_connector_not_allowlisted")
    return _fetch_single(connector_name, cfg, surface="work", **kwargs)


def _work_declared_scope_reason(name: str, binding: dict[str, Any]) -> str:
    """Reject any declared scope that is not Work; absence defers to the reviewed capability binding."""
    for field in ("ownership", "surface", "scope", "command_namespace"):
        if field not in binding or (field != "ownership" and binding[field] in (None, "")):
            continue
        value = binding[field]
        if not isinstance(value, str) or value.strip().lower() != "work":
            return f"{name}: {field} must be work"
    return ""


def _work_ado_binding_reason(binding: Any) -> str:
    if not isinstance(binding, dict):
        return "ado_workitems: binding missing"
    reason = _work_declared_scope_reason("ado_workitems", binding)
    if reason:
        return reason
    if "operation" in binding and binding["operation"] != "fetch":
        return "ado_workitems: operation must be fetch"
    return ""


def _work_fetch_binding_reason(name: str, binding: Any) -> str:
    if name == "ado_workitems":
        return _work_ado_binding_reason(binding)
    if name not in _WORK_REVIEWED_FETCH_CONNECTORS:
        return ""
    if not isinstance(binding, dict):
        return f"{name}: binding missing"
    reason = _work_declared_scope_reason(name, binding)
    if reason:
        return reason
    if "operation" in binding and binding["operation"] != "fetch":
        return f"{name}: operation must be fetch"
    return ""


def _fetch_single(
    connector_name: str,
    cfg: dict[str, Any],
    *,
    surface: str,
    auth_ctx: dict | None = None,
    verbose: bool = False,
    since: str | None = None,
    scope_grant: "_CalendarScopeGrant | None" = None,
    scope_verifier: Any = None,
    owner_os_account: str = "",
    deadline: float | None = None,
    receipt_revision: dict | None = None,
    **extra_fetch: Any,
) -> tuple[list[str], float, str | None]:
    """Fetch a single named connector; returns (lines, elapsed_sec, error).

    Routes through the security allowlist (_load_handler) and retry logic,
    making it safe for callers outside pipeline.py (e.g. work_loop.py) to
    trigger a fetch without bypassing core pipeline security controls.

    Args:
        connector_name: Key name in the connectors config (e.g. "msgraph_calendar").
        cfg:            Full connectors config dict (from load_connectors_config()).
        auth_ctx:       Pre-loaded auth context dict.  If None, loads from config.
        verbose:        Emit per-connector stderr progress messages.
        since:          ISO-8601 timestamp lower bound. Defaults to 14 days ago.
        surface:        Internal surface selected by the public entry point.
        **extra_fetch:  Additional fetch parameters that override connector config
                        (e.g. max_results=50, window_days=7, folders=["inbox"]).

    Returns:
        (lines, elapsed_sec, error) — error is None only for complete coverage.
        Valid partial lines are retained when schema rejections or failed/truncated
        scopes produce an error; this call does not persist coverage history.
    """
    from lib.connector_coverage import CoverageCollector
    from lib.local_paths import pipeline_authorization_allowed, pipeline_authorization_digest
    if not pipeline_authorization_allowed(cfg):
        return [], 0.0, "authorization source revoked or unavailable"
    admission_digest = pipeline_authorization_digest(cfg)
    if since is None:
        selected = next((item for item in _normalize_connectors(cfg) if item.get("name") == connector_name), {})
        fetch = selected.get("fetch", {})
        since = fetch.get("window_start") if connector_name == "google_calendar" and isinstance(fetch, dict) else None
        if since is None:
            days = fetch.get("window_days", 14) if connector_name == "google_calendar" and isinstance(fetch, dict) else None
            since = ((datetime.now(timezone.utc) - timedelta(days=days)).isoformat()
                     if type(days) is int and 1 <= days <= 366
                     else (datetime.now(timezone.utc) - timedelta(days=14)).strftime("%Y-%m-%dT%H:%M:%SZ"))

    # Locate connector config entry
    all_conns = _normalize_connectors(cfg)
    conn_cfg: dict[str, Any] | None = copy.deepcopy(next(
        (c for c in all_conns if c.get("name") == connector_name), None
    ))
    if conn_cfg is None:
        if connector_name == "outlookctl_mail":
            return ([], 0.0, "outlookctl_mail: binding missing")
        if connector_name == "ado_workitems" and surface == "work":
            return ([], 0.0, "ado_workitems: binding missing")
        return ([], 0.0, f"connector '{connector_name}' not found in config")

    current_cfg = copy.deepcopy(_current_connector_binding(cfg, connector_name))
    if current_cfg is None:
        if connector_name == "outlookctl_mail":
            return ([], 0.0, "outlookctl_mail: binding missing")
        if connector_name == "ado_workitems" and surface == "work":
            return ([], 0.0, "ado_workitems: binding missing")
        return ([], 0.0, f"connector '{connector_name}' binding is no longer configured")
    if current_cfg != conn_cfg:
        return ([], 0.0, f"connector '{connector_name}' binding changed")

    handler_path = conn_cfg.get("fetch", {}).get("handler", "")
    if not handler_path:
        # Derive from connector name
        handler_path = f"connectors.{connector_name}"

    from lib.capability_scope import connector_eligibility

    if connector_name == "outlookctl_mail":
        handler_identity, reason = outlookctl_mail_eligibility(current_cfg, platform.system(), surface)
        if reason:
            return ([], 0.0, reason)
    else:
        if surface == "work":
            reason = _work_fetch_binding_reason(connector_name, current_cfg)
            if reason:
                return ([], 0.0, reason)
        handler_identity, decision = connector_eligibility(
            current_cfg,
            name=connector_name,
            host=platform.system(),
            handler=handler_path,
            surface=surface,
            operation="fetch",
        )
        if decision.status != "available":
            if decision.surface == "unknown" and connector_name not in {"sharepoint_docs"}:
                return ([], 0.0, f"{connector_name}: {decision.reason}")
            return ([], 0.0, decision.reason)
    base_fetch_cfg = dict(current_cfg.get("fetch", {}))
    base_fetch_cfg.update(extra_fetch)
    selected_conn = copy.deepcopy(current_cfg)
    selected_conn["fetch"] = base_fetch_cfg
    scope_request = None
    if handler_identity == "connectors.google_calendar":
        try:
            if any(key in extra_fetch and extra_fetch[key] != current_cfg.get("fetch", {}).get(key)
                   for key in ("calendar_ids", "account", "account_ref")):
                return ([], 0.0, "calendar_selection_mismatch")
            if any(key in extra_fetch for key in ("requested_fields", "window_days", "window_start", "window_end")):
                return ([], 0.0, "calendar_policy_override")
            from lib.connector_coverage import load_calendar_scope
            stored_grant = None
            if scope_grant is None:
                if scope_verifier is not None:
                    return ([], 0.0, "calendar_verifier_override")
                _calendar_selection(selected_conn, None)
                stored_grant = scope_grant = load_calendar_scope(
                    selected_conn, since=since, request_id=str(uuid.uuid4()),
                    receipt_revision=receipt_revision,
                )
            scope_request = _calendar_request_for_connector(
                selected_conn,
                since=since,
                owner_os_account=owner_os_account,
                grant=scope_grant,
            )
            if scope_request.revision != scope_grant.request.revision:
                return ([], 0.0, "calendar selection changed after confirmation")
            if stored_grant is None:
                load_calendar_scope(selected_conn, since=since, request_id=scope_grant.request.request_id,
                                    receipt_revision=scope_grant.receipt_revision)
            if not scope_grant._issuer_valid():
                return ([], 0.0, "calendar_confirmation_untrusted")
        except (PermissionError, ValueError) as exc:
            return ([], 0.0, str(exc))

    try:
        handler = _load_handler(handler_identity)
    except ImportError as exc:
        return ([], 0.0, str(exc))

    resolved_auth = auth_ctx
    if resolved_auth is None:
        try:
            latest = _current_connector_binding(cfg, connector_name)
            if latest is None or latest != current_cfg:
                return ([], 0.0, f"connector '{connector_name}' binding changed")
            if connector_name == "outlookctl_mail":
                _identity, reason = outlookctl_mail_eligibility(latest, platform.system(), surface)
                if reason:
                    return ([], 0.0, reason)
            else:
                if surface == "work":
                    reason = _work_fetch_binding_reason(connector_name, latest)
                    if reason:
                        return ([], 0.0, reason)
                _identity, auth_decision = connector_eligibility(
                    latest, name=connector_name, host=platform.system(),
                    handler=handler_path, surface=surface, operation="fetch",
                )
                if auth_decision.status != "available":
                    return ([], 0.0, auth_decision.reason)
            if scope_request is not None:
                _calendar_pre_effect(cfg, admission_digest, receipt_revision=scope_grant.receipt_revision)
            if connector_name == "ado_workitems" and surface == "work" and deadline is not None:
                resolved_auth = load_auth_context(current_cfg, deadline=deadline)
            else:
                resolved_auth = load_auth_context(current_cfg)
        except PermissionError as exc:
            return ([], 0.0, str(exc))
        except CredentialStoreFull as exc:
            return ([], 0.0, str(exc))
        except Exception as exc:
            if surface == "work" and connector_name in _WORK_BOUND_FETCH_CONNECTORS:
                latest = _current_connector_binding(cfg, connector_name)
                if latest is None or latest != current_cfg:
                    return ([], 0.0, f"{connector_name}: binding changed during authentication")
            return ([], 0.0, f"auth error: {exc}")
    if surface == "work" and connector_name in _WORK_BOUND_FETCH_CONNECTORS:
        latest = _current_connector_binding(cfg, connector_name)
        if latest is None or latest != current_cfg:
            return ([], 0.0, f"{connector_name}: binding changed during authentication")
        reason = _work_fetch_binding_reason(connector_name, latest)
        if reason:
            return ([], 0.0, reason)
        _identity, auth_decision = connector_eligibility(
            latest, name=connector_name, host=platform.system(),
            handler=handler_path, surface=surface, operation="fetch",
        )
        if auth_decision.status != "available":
            return ([], 0.0, auth_decision.reason)

    # Build retry config after the selected scope and auth binding are frozen.
    retry_cfg = current_cfg.get("retry", {})

    def binding_check() -> None:
        latest = _current_connector_binding(cfg, connector_name)
        if latest is None:
            if surface == "work" and connector_name in _WORK_BOUND_FETCH_CONNECTORS:
                raise PermissionError(f"{connector_name}: connector binding is no longer configured")
            raise PermissionError("connector binding is no longer configured")
        if latest != current_cfg:
            if surface == "work" and connector_name in _WORK_BOUND_FETCH_CONNECTORS:
                raise PermissionError(f"{connector_name}: binding changed before collection")
            raise PermissionError("connector binding changed before collection")
        if surface == "work" and connector_name in _WORK_BOUND_FETCH_CONNECTORS:
            reason = _work_fetch_binding_reason(connector_name, latest)
            if reason:
                raise PermissionError(reason)
            _identity, decision = connector_eligibility(
                latest, name=connector_name, host=platform.system(),
                handler=handler_path, surface=surface, operation="fetch",
            )
            if decision.status != "available":
                raise PermissionError(decision.reason)
        if connector_name == "outlookctl_mail":
            _identity, reason = outlookctl_mail_eligibility(latest, platform.system(), surface)
            if reason:
                raise PermissionError(reason)
        if scope_request is not None:
            latest_request = _calendar_request_for_connector(
                latest,
                since=since,
                owner_os_account=owner_os_account,
                grant=scope_grant,
            )
            if latest_request.revision != scope_request.revision:
                raise PermissionError("calendar selection changed after confirmation")
            _calendar_pre_effect(cfg, admission_digest, receipt_revision=scope_grant.receipt_revision)

    collector = CoverageCollector()
    try:
        if scope_request is None:
            _name, lines, elapsed, error = _fetch_one(
                connector_name, handler, resolved_auth, base_fetch_cfg, retry_cfg,
                since=since, coverage=collector,
                binding_check=binding_check if (handler_identity in {
                    "connectors.google_email", "connectors.outlookctl_mail", "connectors.ado_workitems",
                } or surface == "work" and connector_name in _WORK_REVIEWED_FETCH_CONNECTORS) else None,
                adapter_identity=handler_identity, deadline=deadline,
            )
        else:
            _name, lines, elapsed, error = _fetch_one(
                connector_name, handler, resolved_auth, base_fetch_cfg, retry_cfg,
                since=since, coverage=collector, scope_request=scope_request,
                scope_grant=scope_grant, binding_check=binding_check,
                adapter_identity=handler_identity, deadline=deadline,
            )
    except (PermissionError, ValueError) as exc:
        return ([], 0.0, str(exc))
    if error is None:
        degraded = [
            run.describe() + (
                f": {'; '.join(run.rejection_reasons)}"
                if run.rejection_reasons
                else ""
            )
            for run in collector.runs
            if run.status() != "complete"
        ]
        if degraded:
            error = "; ".join(degraded)
    if verbose:
        status = "✓" if error is None else "✗"
        print(
            f"[pipeline] {status} {connector_name}: {len(lines)} records in {elapsed:.1f}s",
            file=sys.stderr,
        )
    return (lines, elapsed, error)


def fetch_workiq_display(
    cfg: dict[str, Any], *, mode: str,
) -> tuple[dict[str, str] | None, float, str | None]:
    """Fetch one same-refresh WorkIQ display block; returns (block, elapsed_sec, error).

    Display-only: the block is never cached, parsed into records or written to state.
    Errors are generic so provider text never reaches the caller, stderr or logs.
    """
    t0 = time.monotonic()
    name = "workiq_bridge"
    conn_snapshot = next((c for c in _normalize_connectors(cfg) if c.get("name") == name), None)
    if conn_snapshot is None:
        return (None, 0.0, f"connector '{name}' not found in config")
    conn_cfg = _current_connector_binding(cfg, name)
    if conn_cfg is None or conn_cfg != conn_snapshot:
        return (None, time.monotonic() - t0, "WorkIQ connector binding changed")
    handler_path = conn_cfg.get("fetch", {}).get("handler", "") or f"connectors.{name}"
    from lib.capability_scope import connector_eligibility

    handler_identity, decision = connector_eligibility(
        conn_cfg, name=name, host=platform.system(), handler=handler_path,
        surface="work", operation="fetch",
    )
    if decision.status != "available":
        return (None, time.monotonic() - t0, decision.reason)
    try:
        handler = _load_handler(handler_identity)
    except ImportError:
        return (None, time.monotonic() - t0, "WorkIQ display handler is not allowlisted")
    if getattr(handler, "__name__", "") != f"{_CONNECTOR_PKG}.{name}":
        return (None, time.monotonic() - t0, "WorkIQ display handler is not the WorkIQ bridge")
    try:
        latest = _current_connector_binding(cfg, name)
        if latest is None or latest != conn_cfg:
            return (None, time.monotonic() - t0, "WorkIQ connector binding changed")
        _identity, auth_decision = connector_eligibility(
            latest, name=name, host=platform.system(), handler=handler_path,
            surface="work", operation="fetch",
        )
        if auth_decision.status != "available":
            return (None, time.monotonic() - t0, auth_decision.reason)
        auth = load_auth_context(latest)
    except Exception as exc:
        return (None, time.monotonic() - t0, f"WorkIQ display auth failed ({type(exc).__name__})")
    retry_cfg = conn_cfg.get("retry", {})
    try:
        block = with_retry(
            lambda: handler.fetch_display(auth_context=auth, mode=mode),
            max_retries=retry_cfg.get("max_attempts", 3),
            base_delay=retry_cfg.get("base_delay_seconds", 1.0),
            backoff_mult=retry_cfg.get("backoff_multiplier", 2.0),
            max_delay=retry_cfg.get("max_delay_seconds", 30.0),
            context=f"workiq_display.{mode}",
            label=name,
        )
    except Exception as exc:
        return (None, time.monotonic() - t0, f"WorkIQ display {mode} failed ({type(exc).__name__})")
    return (block, time.monotonic() - t0, None)


# ---------------------------------------------------------------------------
# Pipeline run
# ---------------------------------------------------------------------------

def _validate_output_path(raw: str, artha_dir: Path) -> Path:
    """Validate --output path is safe: must resolve inside the machine-local directory.

    Plaintext fetched content must not live in the cloud-synced workspace
    (re-artha §12.2 item 6); ``tmp/`` inside the workspace is therefore rejected.
    Also blocks path traversal (e.g. '../../etc/passwd').  ``artha_dir`` is kept
    for call-site compatibility.
    """
    from lib.local_paths import is_reserved_progress_path, resolve_local_output
    target = resolve_local_output(str(raw))
    if is_reserved_progress_path(target):
        raise ValueError("--output cannot replace reserved progress files")
    return target


def _output_locator(path: Path) -> str:
    return "<local-output>"


def _harden_private_file(path: Path) -> None:
    """Re-create a just-published file with an explicit owner-only Windows ACL.

    Runs under the publication fence with the exact bytes preserved. A crash
    between removal and creation leaves no file, which readers refuse.
    """
    if os.name != "nt":
        return
    from catchup_core.blobs import private_atomic_bytes

    data = path.read_bytes()
    path.unlink()
    private_atomic_bytes(path, data)


def _require_owner_private_file(path: Path) -> None:
    """Refuse a file whose Windows ACL is not owner-private (existing native check)."""
    from catchup_core.quarantine_fs_windows import (
        QuarantineFilesystemError,
        open_owner_private_path,
    )

    try:
        with open_owner_private_path(path):
            return
    except QuarantineFilesystemError as exc:
        raise OSError("pipeline snapshot ACL is not owner-private") from exc


def _write_pipeline_snapshot(
    output_path: Path,
    lines: list[str],
    status: str,
    *,
    authorization_config: dict[str, Any],
    connector_status: dict[str, str] | None = None,
    record_connectors: list[str] | None = None,
    authorization_digest: str | None = None,
    destination_intervals: list[dict[str, Any]] | None = None,
    plan_revision: str | None = None,
    run_id: str | None = None,
    attempt: int | None = None,
    coverage_store: Any | None = None,
) -> dict[str, Any]:
    """Atomically replace one collection snapshot and its eligibility marker."""
    from lib.local_paths import (
        _pipeline_plan_revision,
        pipeline_authorization_digest,
        pipeline_snapshot_meta_path,
        pipeline_snapshot_sha256,
    )
    from lib.state_writer import write_atomic
    from lib.connector_coverage import (
        CoverageStore,
        _coverage_publication_fence,
    )

    output_path.parent.mkdir(parents=True, exist_ok=True)
    staging_path = output_path.with_name(
        f"{output_path.name}.{uuid.uuid4().hex}.pending"
    )
    meta_path = pipeline_snapshot_meta_path(output_path)
    committed = False
    try:
        staged_text = "".join(f"{line}\n" for line in lines)
        if len(staged_text.encode("utf-8")) > 2_000_000:
            raise OSError("pipeline snapshot exceeds byte cap")
        coverage_store = coverage_store or CoverageStore()
        with _coverage_publication_fence(coverage_store.path):
            staged_result = write_atomic(
                staging_path,
                staged_text,
                durable=True,
            )
            if getattr(staged_result, "uncertain", False):
                raise OSError("pipeline snapshot staging publication outcome is uncertain")
            if not staged_result.success:
                raise OSError("pipeline snapshot staging write failed")
            staged_body = staging_path.read_bytes()
        with _coverage_publication_fence(coverage_store.path):
            store_run = coverage_store.require_consistent_run()
            store_attempt = coverage_store.current_run_attempt()
            if store_run is not None and run_id is None:
                raise OSError("pipeline run superseded before publication")
            if run_id is not None and (
                store_run != run_id
                or (store_attempt is not None and store_attempt != attempt)
            ):
                raise OSError("pipeline run superseded before publication")
            still_valid = True
            if status in ("complete", "qualified", "degraded"):
                try:
                    still_valid = _authorization_still_valid(
                        authorization_config, authorization_digest
                    )
                except BaseException:
                    still_valid = False
            if not still_valid:
                status = "invalidated"
                lines = []
                connector_status = {}
                record_connectors = []
            intervals = destination_intervals or []
            frozen_plan = {
                item["connector"]: (
                    item["window_start"], item["window_end"], item.get("scope_revision"), "",
                )
                for item in intervals
                if isinstance(item, dict) and isinstance(item.get("connector"), str)
                and isinstance(item.get("window_start"), str) and item["window_start"]
                and isinstance(item.get("window_end"), str) and item["window_end"]
            }
            if status in ("complete", "qualified", "degraded") and (
                not intervals or len(frozen_plan) != len(intervals)
            ):
                raise OSError("pipeline snapshot bounds are unavailable")
            if (status in ("complete", "qualified", "degraded") and plan_revision is not None
                    and plan_revision != _pipeline_plan_revision(frozen_plan)):
                raise OSError("pipeline snapshot plan revision mismatch")
            meta_path.unlink(missing_ok=True)
            if status != "invalidated":
                staging_path.replace(output_path)
                committed = True
                os.chmod(output_path, 0o600)
                _harden_private_file(output_path)
            published_digest = (
                pipeline_snapshot_sha256(output_path)
                if status in ("complete", "qualified", "degraded")
                else None
            )
            destination_receipts = {
                "snapshot": {
                    "status": status,
                    "run_id": run_id,
                    "attempt": attempt,
                    "snapshot_sha256": published_digest,
                    "installation": str(output_path.parent.resolve()),
                    "disposition": "applied" if status == "complete" else "held",
                    "revision": published_digest,
                    "intervals": destination_intervals or [],
                }
            }
            window_starts = [
                item.get("window_start") for item in intervals
                if isinstance(item, dict) and isinstance(item.get("window_start"), str)
            ]
            window_ends = [
                item.get("window_end") for item in intervals
                if isinstance(item, dict) and isinstance(item.get("window_end"), str)
            ]
            descriptor_digest = (
                authorization_digest
                if authorization_digest is not None
                else pipeline_authorization_digest(authorization_config)
            )
            revision = plan_revision if plan_revision is not None else (
                _pipeline_plan_revision(frozen_plan) if frozen_plan else descriptor_digest
            )
            metadata = {
                "schema_version": 1,
                "status": status,
                "run_id": run_id,
                "attempt": attempt,
                "surface": "connector_snapshot",
                "plan_revision": revision,
                "window_start": min(window_starts) if window_starts else None,
                "window_end": max(window_ends) if window_ends else None,
                "record_count": len(lines),
                "authorization_digest": descriptor_digest,
                "connector_status": connector_status or {},
                "record_connectors": record_connectors or [],
                "destination_receipts": destination_receipts,
                **(
                    {
                        "jsonl_size": output_path.stat().st_size,
                        "jsonl_sha256": published_digest,
                        "byte_count": output_path.stat().st_size,
                        "sha256": published_digest,
                    }
                    if published_digest is not None
                    else {}
                ),
            }
            metadata_text = json.dumps(metadata, separators=(",", ":"))
            meta_result = write_atomic(
                meta_path,
                metadata_text,
                durable=True,
            )
            if getattr(meta_result, "uncertain", False):
                raise OSError("pipeline snapshot metadata publication outcome is uncertain")
            if not meta_result.success:
                raise OSError("pipeline snapshot metadata write failed")
            os.chmod(meta_path, 0o600)
            _harden_private_file(meta_path)
            try:
                readback_bytes = meta_path.read_bytes()
                readback = json.loads(readback_bytes.decode("utf-8"))
                published_body = (
                    output_path.read_bytes()
                    if status != "invalidated"
                    else b""
                )
            except (OSError, ValueError) as exc:
                raise OSError("pipeline snapshot readback failed") from exc
            expected_body = staged_body if status != "invalidated" else published_body
            if (
                readback_bytes != metadata_text.encode("utf-8")
                or readback != metadata
                or published_body != expected_body
            ):
                raise OSError("pipeline snapshot readback mismatch")
            for path in (
                (output_path, meta_path)
                if status != "invalidated"
                else (meta_path,)
            ):
                file_stat = os.lstat(path)
                if (
                    not stat.S_ISREG(file_stat.st_mode)
                    or file_stat.st_nlink != 1
                ):
                    raise OSError("pipeline snapshot is not a private regular file")
                if os.name == "nt":
                    if (
                        file_stat.st_file_attributes
                        & stat.FILE_ATTRIBUTE_REPARSE_POINT
                    ):
                        raise OSError("pipeline snapshot is a reparse point")
                    _require_owner_private_file(path)
                elif stat.S_IMODE(file_stat.st_mode) != 0o600:
                    raise OSError("pipeline snapshot permissions are not private")
    except BaseException:
        if staging_path.exists() and not committed:
            staging_path.unlink(missing_ok=True)
        raise
    finally:
        if staging_path.exists():
            staging_path.unlink(missing_ok=True)
    result = dict(readback)
    result["published_body"] = published_body
    if (
        result["status"] == "complete"
        and hashlib.sha256(result["published_body"]).hexdigest()
        != result["jsonl_sha256"]
    ):
        raise OSError("pipeline snapshot body hash mismatch")
    return result


def _mark_pipeline_snapshot_pending(
    output_path: Path,
    authorization_config: dict[str, Any],
    run_id: str,
    attempt: int,
    coverage_store: Any | None = None,
) -> str:
    from lib.connector_coverage import CoverageStore, _coverage_publication_fence
    from lib.local_paths import (
        pipeline_authorization_digest,
        pipeline_snapshot_meta_path,
    )
    from lib.state_writer import write_atomic

    authorization_digest = pipeline_authorization_digest(authorization_config)
    store = coverage_store or CoverageStore()
    with _coverage_publication_fence(store.path):
        if (
            store.require_consistent_run() != run_id
            or store.current_run_attempt() != attempt
        ):
            raise OSError("pipeline run superseded before pending publication")
        empty_result = write_atomic(output_path, "", durable=True)
        if not empty_result.success:
            raise OSError("pipeline snapshot pending marker failed")
        try:
            os.chmod(output_path, 0o600)
        except OSError:
            held_result = write_atomic(
                pipeline_snapshot_meta_path(output_path),
                json.dumps(
                    {
                        "status": "held",
                        "run_id": run_id,
                        "attempt": attempt,
                        "record_count": 0,
                        "connector_status": {},
                        "record_connectors": [],
                    },
                    separators=(",", ":"),
                ),
                durable=True,
            )
            if not held_result.success:
                raise OSError("pipeline snapshot held marker failed") from None
            raise
        result = write_atomic(
            pipeline_snapshot_meta_path(output_path),
            json.dumps(
                {
                    "status": "pending",
                    "run_id": run_id,
                    "attempt": attempt,
                    "record_count": 0,
                    "authorization_digest": authorization_digest,
                    "connector_status": {},
                    "record_connectors": [],
                },
                separators=(",", ":"),
            ),
        )
        if result.success:
            try:
                os.chmod(pipeline_snapshot_meta_path(output_path), 0o600)
            except OSError:
                pass
    if not result.success:
        raise OSError("pipeline snapshot pending marker failed")
    return authorization_digest


def _authorization_still_valid(
    cfg: dict[str, Any],
    frozen_digest: str | None,
) -> bool:
    from lib.local_paths import pipeline_authorization_digest

    if not isinstance(frozen_digest, str) or not frozen_digest:
        return False
    try:
        current = load_connectors_config()
        return pipeline_authorization_digest(current) == frozen_digest
    except BaseException:
        return False


def _quarantine_pipeline_snapshot(
    output_path: Path,
    run_id: str,
    attempt: int,
    coverage_store: Any | None = None,
) -> bool:
    """Remove this run's stale snapshot from the reader path.

    The exact claim is compared under the publication fence before the body or
    descriptor is touched; another claim owner's files are never moved or
    overwritten. Returns False when this caller no longer owns the claim.
    """
    from lib.connector_coverage import CoverageStore, _coverage_publication_fence
    from lib.local_paths import pipeline_snapshot_meta_path
    from lib.state_writer import write_atomic

    store = coverage_store or CoverageStore()
    quarantined = output_path.with_suffix(f"{output_path.suffix}.held")
    with _coverage_publication_fence(store.path):
        if (
            store.require_consistent_run() != run_id
            or store.current_run_attempt() != attempt
        ):
            return False
        if output_path.exists():
            try:
                os.replace(output_path, quarantined)
            except OSError:
                empty_result = write_atomic(output_path, "")
                if not empty_result.success:
                    raise OSError("pipeline snapshot quarantine failed") from None
        meta_result = write_atomic(
            pipeline_snapshot_meta_path(output_path),
            json.dumps(
                {
                    "status": "held",
                    "run_id": run_id,
                    "attempt": attempt,
                    "record_count": 0,
                    "connector_status": {},
                    "record_connectors": [],
                },
                separators=(",", ":"),
            ),
        )
        if not meta_result.success:
            raise OSError("pipeline snapshot quarantine metadata write failed")
    return True


def _quarantine_owned_snapshot(output_path: Path, claim: dict[str, Any]) -> bool:
    from lib.local_paths import pipeline_snapshot_meta_path

    try:
        meta = json.loads(pipeline_snapshot_meta_path(output_path).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return False
    if (
        not isinstance(meta, dict)
        or meta.get("run_id") != claim["run_id"]
        or meta.get("attempt") != claim["attempt"]
        or meta.get("status") not in {"pending", "held"}
        or ("generation" in meta and meta["generation"] != claim["generation"])
    ):
        return False
    return _quarantine_pipeline_snapshot(output_path, claim["run_id"], claim["attempt"])


def _pipeline_plan_digest(since, source_filter, exclude_sources, selected_connectors,
                          confirm_scope, owner_os_account):
    request = {
        "since": since,
        "sources": sorted(set(source_filter or ())),
        "exclude_sources": sorted(set(exclude_sources or ())),
        "selected": sorted(conn["name"] for conn in selected_connectors),
        "confirm_scope": confirm_scope,
        "owner_os_account": owner_os_account,
    }
    return hashlib.sha256(json.dumps(request, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def _resume_selection(cfg, record, sources, exclusions, confirm_scope, owner, since, calendar_id=None):
    stored = record.get("request_selection")
    if isinstance(stored, dict):
        stored_id = stored.get("calendar_id")
        if calendar_id is not None and stored_id is not None and calendar_id != stored_id:
            raise ValueError("calendar_selection_mismatch")
        return (
            stored.get("sources") if sources is None else sources,
            stored.get("exclude_sources") if exclusions is None else exclusions,
            stored.get("confirm_scope", False) if not confirm_scope else True,
            stored.get("owner_os_account", "") if not owner else owner,
            stored_id if calendar_id is None else calendar_id,
        )
    names = sorted(record.get("fetch_windows") or {})
    candidates = [(None, None), (names, None)]
    if names:
        all_names = {conn["name"] for conn in _selected_connectors(cfg, None, None)}
        candidates.append((None, sorted(all_names - set(names))))
    for candidate_sources, candidate_exclusions in candidates:
        selected = _selected_connectors(cfg, candidate_sources, candidate_exclusions)
        if {conn["name"] for conn in selected} != set(names):
            continue
        if record.get("plan_digest") is None or record["plan_digest"] == _pipeline_plan_digest(
            since, candidate_sources, candidate_exclusions, selected, confirm_scope, owner,
        ):
            return (candidate_sources if sources is None else sources,
                    candidate_exclusions if exclusions is None else exclusions, confirm_scope, owner, calendar_id)
    return sources, exclusions, confirm_scope, owner, calendar_id


def _collection_status(name: str, error: str | None) -> dict:
    text = str(error or "")
    held = 0
    reported = re.fullmatch(r"rss_feed degraded \((.*)\)(?:: (.*))?", text) if name == "rss_feed" else None
    if reported:
        reasons = re.split(r"; (?=rss:)", reported.group(1))
        if any(re.match(r"rss:.+? failed \(", reason) for reason in reasons):
            return {"status": "failed", "held": 0, "error": error}
        if not reported.group(2) and all(
            re.fullmatch(r"rss:.+? truncated \(max_results reached: [1-9]\d*\)", reason)
            for reason in reasons
        ):
            # Only a deliberate item limit permits advancing past the older news.
            return {"status": "complete", "held": 0, "error": None, "note": "newest items only"}
        return {"status": "capped", "held": 0, "error": error}
    if name == "gmail":
        # Mail that our own filter keeps out will not pass on a second read either, so it counts as held.
        kept_out = re.search(r"(?<!\d)([1-9]\d*)\s+privacy-rejected\b", text)
        if kept_out:
            before = re.search(r"(?<!\d)([1-9]\d*)\s+held\b", text)
            total = int(kept_out.group(1)) + (int(before.group(1)) if before else 0)
            text = text.replace(kept_out.group(0), "privacy filter")
            text = text.replace(before.group(0), f"{total} held") if before else f"{total} held: {text}"
            error = text
    match = re.search(r"(?<!\d)([1-9]\d*)\s+held\b", text, re.I)
    if match:
        held = int(match.group(1))
    status = "complete"
    if text:
        if "explicit gap" in text.casefold():
            failed = re.search(r"(?<!\d)[1-9]\d*\s+(?:messages\s+)?(?:failed|rejected)\b", text, re.I)
            failed = failed or re.search(r"\b(?:mailbox|scope|provider listing)\s+failed\b", text, re.I)
            capped = bool(re.search(r"remaining pages\s*=\s*true|not read|truncat|capped|limit|cap|deadline|budget|timeout",
                                    text, re.I))
            status = "failed" if failed else "capped" if capped else (
                "complete_with_held" if name == "gmail" and held else "capped"
            )
        elif re.search(r"truncat|capped|limit|cap|deadline|budget|timeout", text, re.I):
            status = "capped"
        elif name == "gmail" and held and not re.search(r"\bfailed\b|\brejected\b", text, re.I):
            status = "complete_with_held"
        else:
            status = "failed"
    return {"status": status, "held": held, "error": error}


def _plain_collect(cfg, since, sources, exclusions, output_path, verbose, deadline,
                   *, collection_result=None, fetch_positions=None, fetch_end=None, gmail_store_full=False):
    from lib.connector_coverage import CoverageCollector, configured_inventory
    from lib.local_paths import pipeline_authorization_allowed
    from lib.state_writer import write_atomic
    from concurrent.futures import ThreadPoolExecutor

    if not pipeline_authorization_allowed(cfg):
        return 3
    if deadline is not None and (
        not isinstance(deadline, (int, float)) or isinstance(deadline, bool)
        or not math.isfinite(float(deadline)) or deadline <= time.monotonic()
    ):
        return 3
    connectors = _enabled_connectors(cfg, sources, exclusions, write_platform_sentinels=False)
    if not connectors:
        return 3
    enabled = {conn["name"] for conn in connectors}
    unavailable = set(sources or ()) - enabled
    for name in sorted(unavailable):
        print(f"[pipeline] ERROR: requested source is unavailable: {name}", file=sys.stderr)
    receipt_revision = None
    if sources == ["google_calendar"]:
        try:
            from checkpoint import PipelineCheckpointError, read_pipeline_progress
            progress = read_pipeline_progress(path=_progress_path())
            committed = progress.get("committed", {}).get("FETCH", {}) if isinstance(progress, dict) else {}
            receipt_revision = committed.get("calendar_receipt")
        except (OSError, ValueError, PipelineCheckpointError):
            pass
    collector = CoverageCollector(configured_inventory(connectors))
    records = []
    expired = False
    with ThreadPoolExecutor(max_workers=min(len(connectors), 8)) as executor:
        futures = {
            conn["name"]: executor.submit(fetch_single, conn["name"], cfg,
                                          since=(fetch_positions or {}).get(conn["name"], since),
                                          verbose=verbose,
                                          deadline=deadline,
                                          **({"receipt_revision": receipt_revision}
                                             if conn["name"] == "google_calendar" and receipt_revision else {}))
            for conn in connectors
        }
        for name, future in futures.items():
            try:
                if deadline is None:
                    lines, elapsed, error = future.result()
                else:
                    lines, elapsed, error = future.result(timeout=max(0, deadline - time.monotonic()))
            except FutureTimeoutError:
                expired = True
                continue
            except Exception as exc:
                collector.unavailable(name, str(exc))
                print(f"[pipeline] ERROR {name}: {exc}", file=sys.stderr)
                continue
            if error is not None:
                if name == "gmail" and gmail_store_full and re.search(r"\bcredential_expired\b", error):
                    error = CredentialStoreFull.message
                collector.unavailable(name, error, elapsed)
                print(f"[pipeline] ERROR {name}: {error}", file=sys.stderr)
            else:
                from lib.connector_coverage import ConnectorRun
                collector.add(ConnectorRun(name, len(lines), 0, [], None, [], elapsed))
            if fetch_positions is not None:
                from lib.capability_scope import canonical_handler_identity

                binding = next(conn for conn in connectors if conn["name"] == name)
                handler = canonical_handler_identity(binding, kind="connector")
                radar_source = {"connectors.google_email": "gmail",
                                "connectors.rss_feed": "rss_feed"}.get(handler)
                for line in lines:
                    row = json.loads(line)
                    row.pop("catchup_radar_source", None)
                    if radar_source:
                        row["catchup_radar_source"] = radar_source
                    records.append(json.dumps(row, ensure_ascii=False))
            else:
                records.extend(lines)
    for line in records:
        print(line, flush=True)
    if output_path is not None:
        result = write_atomic(output_path, "".join(f"{line}\n" for line in records), durable=True)
        if not result.success:
            return 3
    if collection_result is not None:
        results = {}
        for run in collector.runs:
            error = run.error
            results[run.connector] = {**_collection_status(run.connector, error),
                                      "since": (fetch_positions or {}).get(run.connector, since)}
        collection_result["results"] = results
    errors = sum(bool(run.error) for run in collector.runs)
    print(f"[pipeline] Done: {len(records)} records, {errors} errors", file=sys.stderr)
    if not expired:
        pipeline_exit.finalize()
    return 3 if expired or unavailable or errors else 0


@writer_fence()
@_pipeline_process_fence
def run_pipeline(
    cfg: dict[str, Any],
    *,
    since: str | None = None,
    source_filter: list[str] | None = None,
    dry_run: bool = False,
    verbose: bool = False,
    output_path: Path | None = None,
    force_wave0_justification: str | None = None,
    resume: bool = False,
    resume_authority: str | None = None,
    exclude_sources: list[str] | None = None,
    confirm_scope: bool = False,
    scope_verifier: Any = None,
    owner_os_account: str = "",
    calendar_id: str | None = None,
    coverage_run_id: str | None = None,
    deadline: float | None = None,
    ingest_briefs: bool = False,
    managed: bool = True,
    fetch_end: str | None = None,
    fetch_positions: dict | None = None,
    collection_result: dict | None = None,
    local_date: str | None = None,
    timezone_name: str | None = None,
) -> int:
    """Run the fetch pipeline.  Streams JSONL to stdout.

    Uses ThreadPoolExecutor to fetch from all enabled connectors in parallel
    (§2 Step 4: "Fetch IN PARALLEL — all sources simultaneously").
    Results are buffered per-connector and flushed to stdout sequentially
    to avoid interleaved JSONL output.

    Returns:
        0  all connectors succeeded
        3  partial success (≥1 error)
    """
    import yaml
    from lib.connector_coverage import (
        ConnectorRun, CoverageCollector, CoverageStore, configured_inventory,
    )
    try:
        from middleware.guardrail_registry import GuardrailRegistry
        from middleware.guardrails import GuardrailViolation
    except ImportError:
        GuardrailRegistry = None
        GuardrailViolation = Exception

    require_active_installation(Path(__file__).resolve().parents[1])
    if calendar_id is not None and (not confirm_scope or source_filter != ["google_calendar"]):
        print("[pipeline] HOLD google_calendar — calendar_selection_invalid", file=sys.stderr)
        return 3
    if scope_verifier is not None:
        print("[pipeline] HOLD google_calendar — calendar_verifier_override", file=sys.stderr)
        return 3
    if not managed:
        selected = {conn["name"] for conn in _selected_connectors(cfg, source_filter, exclude_sources)}
        for name in sorted(set(source_filter or ()) - selected):
            print(f"[pipeline] ERROR: requested source is unavailable: {name}", file=sys.stderr)
        if source_filter == ["google_calendar"]:
            calendar = next((conn for conn in _selected_connectors(cfg, source_filter, exclude_sources)
                             if conn.get("name") == "google_calendar"), None)
            if calendar is not None:
                try:
                    since = _calendar_lower_bound(calendar, since, datetime.now(timezone.utc))
                except ValueError as exc:
                    print(f"[pipeline] HOLD google_calendar — {exc}", file=sys.stderr)
                    return 3
        if dry_run:
            for conn in _enabled_connectors(cfg, source_filter, exclude_sources, write_platform_sentinels=False):
                print(f"[pipeline] DRY-RUN {conn['name']} — auth and fetch skipped")
            return 0
        from lib.local_paths import pipeline_authorization_allowed
        if not pipeline_authorization_allowed(cfg):
            print("[pipeline] HOLD authorization source revoked or unavailable", file=sys.stderr)
            return 3
        if output_path is not None:
            require_active_installation(output_path)
        return _plain_collect(cfg, since, source_filter, exclude_sources, output_path, verbose, deadline)
    try:
        collection_budget_ms = _collection_budget_ms(cfg)
    except ValueError as exc:
        print(f"[pipeline] ERROR: {exc}", file=sys.stderr)
        return 3
    pipeline_start = time.monotonic()
    if (
        deadline is not None
        and (
            not isinstance(deadline, (int, float))
            or isinstance(deadline, bool)
            or not math.isfinite(float(deadline))
            or deadline <= time.monotonic()
        )
    ):
        print("[pipeline] ERROR: action preparation deadline unavailable", file=sys.stderr)
        return 3
    parent_deadline = deadline
    from lib.local_paths import (
        pipeline_authorization_allowed,
        pipeline_authorization_digest,
    )
    admission_digest = pipeline_authorization_digest(cfg)
    policy_revision = cfg.get("policy_revision") or admission_digest
    plan_revision = cfg.get("plan_revision") or admission_digest

    def current_authority(record):
        if not _valid_checkpoint_windows(record, since, selected_connectors):
            return False
        try:
            source = load_connectors_config()
        except (OSError, ValueError, SystemExit):
            return False
        if not pipeline_authorization_allowed(source):
            return False
        digest = pipeline_authorization_digest(source)
        return (
            record.get("policy_revision") == (source.get("policy_revision") or digest)
            and record.get("plan_revision") == (source.get("plan_revision") or digest)
        )

    _session_id = coverage_run_id
    current_attempt = 1
    _progress_claim = None
    selected_connectors = None
    plan_digest = None
    calendar_followup = False
    expected_receipt = None
    held_run = None
    replacement_grants = {}
    if not dry_run:
        from checkpoint import PipelineCheckpointError, read_pipeline_progress, resume_pipeline_progress

        try:
            existing = read_pipeline_progress(path=_progress_path())
            if (existing is not None and existing["phase"] == "evidence_ready"
                    and not resume and not confirm_scope and source_filter == ["google_calendar"]):
                selection = existing.get("request_selection")
                if isinstance(selection, dict) and selection.get("confirm_scope") is True:
                    resume = calendar_followup = True
                    committed = existing.get("committed", {}).get("FETCH", {})
                    expected_receipt = committed.get("calendar_receipt") if isinstance(committed, dict) else None
            if (existing is not None and not resume and existing["phase"] == "collecting"
                    and existing.get("hold_reason") == "budget_exhausted" and existing.get("intent") is None):
                held_run = existing
                if _budget_hold_process_is_active(held_run):
                    print("[pipeline] REFUSED: pipeline-running.lock is held by an active Pipeline process.",
                          file=sys.stderr)
                    return 3
            if (existing is not None and held_run is None
                    and existing["phase"] not in {"completed", "cancelled"} and not resume):
                print("[pipeline] ERROR: unresolved Pipeline progress exists; start a new Catch-up.", file=sys.stderr)
                return 3
            if resume:
                if existing is None:
                    print("[pipeline] ERROR: no recoverable Pipeline progress is available.", file=sys.stderr)
                    return 3
                if coverage_run_id is not None and coverage_run_id != existing["run_id"] and not calendar_followup:
                    print("[pipeline] ERROR: foreign Pipeline progress owner.", file=sys.stderr)
                    return 3
                if existing.get("hold_reason") == "budget_exhausted":
                    print("[pipeline] ERROR: cumulative collection budget is exhausted.", file=sys.stderr)
                    return 3
                if since is None:
                    since = existing.get("lower_utc")
                if not isinstance(since, str) or not since:
                    print("[pipeline] ERROR: checkpoint lower bound unavailable.", file=sys.stderr)
                    return 3
                source_filter, exclude_sources, confirm_scope, owner_os_account, calendar_id = _resume_selection(
                    cfg, existing, source_filter, exclude_sources, confirm_scope, owner_os_account, since, calendar_id,
                )
                selected_connectors = _selected_connectors(cfg, source_filter, exclude_sources)
                plan_digest = _pipeline_plan_digest(
                    since, source_filter, exclude_sources, selected_connectors,
                    confirm_scope, owner_os_account,
                )
                if calendar_followup:
                    confirm_scope = False
                    calendar_id = None
                def publish_resume_claim(claim):
                    store = CoverageStore()
                    expected = (existing["run_id"], existing["attempt"])
                    proposed = (claim["run_id"], claim["attempt"])
                    observed = store.current_run_claim()
                    if observed == proposed:
                        return
                    if observed is not None and observed != expected:
                        raise OSError("coverage run identity is owned by another run")
                    if not store.publish_current_run_id(
                        claim["run_id"], claim["attempt"], expected_claim=observed,
                    ):
                        raise OSError("coverage run identity is owned by another run")

                _progress_claim = resume_pipeline_progress(
                    path=_progress_path(), authority=current_authority, plan_digest=plan_digest,
                    run_authority=resume_authority,
                    after_resume=(
                        publish_resume_claim if existing.get("phase") == "evidence_ready"
                        and (existing.get("collection_outcome") is None or existing.get("evidence_ref") is not None)
                        else None
                    ),
                    coverage_store=CoverageStore() if existing.get("phase") == "evidence_ready"
                    and (existing.get("collection_outcome") is None or existing.get("evidence_ref") is not None)
                    else None,
                    authorization_config=cfg,
                    recollect=calendar_followup,
                )
                _session_id = _progress_claim["run_id"]
                current_attempt = _progress_claim["attempt"]
                print(f"[pipeline] run_id={_session_id} attempt={current_attempt}", file=sys.stderr)
                if _progress_claim.get("hold_reason") or _progress_claim["active_ms"] >= _progress_claim["budget_ms"]:
                    print("[pipeline] ERROR: cumulative collection budget is exhausted.", file=sys.stderr)
                    return 3
                if _progress_claim.get("phase") == "evidence_ready":
                    print(
                        f"[pipeline] Resumed pinned evidence for {_progress_claim['run_id']} "
                        f"attempt {_progress_claim['attempt']}; collection reservation skipped.",
                        file=sys.stderr,
                    )
                    pipeline_exit.finalize()
                    return 0
        except PipelineCheckpointError as exc:
            print(f"[pipeline] ERROR: Pipeline recovery refused: {exc}", file=sys.stderr)
            return 3
        except ValueError as exc:
            print(f"[pipeline] ERROR: Pipeline recovery refused: {exc}", file=sys.stderr)
            return 3
        except OSError as exc:
            print(f"[pipeline] ERROR: coverage run identity unavailable: {exc}", file=sys.stderr)
            return 3
    if _progress_claim is None:
        try:
            now = _parse_aware_datetime(fetch_end, "fetch end") if fetch_end else datetime.now(timezone.utc)
        except ValueError as exc:
            print(f"[pipeline] ERROR: Pipeline admission refused: {exc}", file=sys.stderr)
            return 3
        _session_id = coverage_run_id or _generate_session_id(now)
        if source_filter == ["google_calendar"]:
            calendar = next((item for item in _selected_connectors(cfg, source_filter, exclude_sources)
                             if item.get("name") == "google_calendar"), None)
            if calendar is not None:
                try:
                    since = _calendar_lower_bound(calendar, since, now)
                except ValueError as exc:
                    print(f"[pipeline] HOLD google_calendar — {exc}", file=sys.stderr)
                    return 3
        if since is None:
            since = _default_since(now)
    if output_path is not None:
        require_active_installation(output_path)
    if not pipeline_authorization_allowed(cfg):
        print("[pipeline] HOLD authorization source revoked or unavailable", file=sys.stderr)
        return 3

    if selected_connectors is None:
        selected_connectors = _selected_connectors(cfg, source_filter, exclude_sources)
    if plan_digest is None and not dry_run:
        plan_digest = _pipeline_plan_digest(
            since, source_filter, exclude_sources, selected_connectors, confirm_scope, owner_os_account,
        )
    selected_names = {conn["name"] for conn in selected_connectors}
    unmatched_sources = sorted(
        set(source_filter or ()) - selected_names
    )
    if not selected_connectors and not unmatched_sources:
        return 3
    for source in unmatched_sources:
        print(
            f"[pipeline] ERROR: requested source is unavailable: {source}",
            file=sys.stderr,
        )
    if dry_run:
        for connector in _enabled_connectors(cfg, source_filter, exclude_sources):
            print(f"[pipeline] DRY-RUN {connector['name']} — auth and fetch skipped")
        return 3 if unmatched_sources else 0

    if not dry_run:
        from checkpoint import begin_pipeline_progress, reserve_pipeline_budget

        try:
            coverage_store = CoverageStore()
            if _progress_claim is None:
                upper_utc = now.isoformat(timespec="seconds").replace("+00:00", "Z")
                entries = coverage_store.load().get("connectors", {})
                frozen_windows = {}
                from lib.capability_scope import canonical_handler_identity, purpose_relevant_fetch_connectors
                for conn in purpose_relevant_fetch_connectors(
                    selected_connectors, host=platform.system(), surface="personal",
                    required_names=source_filter or (),
                ):
                    conn_since = since
                    if fetch_positions is not None:
                        conn_since = fetch_positions.get(conn["name"], since)
                    if (fetch_positions is None and source_filter != ["google_calendar"]
                            and canonical_handler_identity(conn, kind="connector") == "connectors.google_calendar"):
                        from lib.connector_coverage import _calendar_policy
                        try:
                            policy = _calendar_policy(conn)
                            if "window_start" not in policy:
                                lower = now.replace(microsecond=0) - timedelta(days=policy["window_days"])
                                if _parse_aware_datetime(since, "requested lower bound") < lower:
                                    conn_since = lower.isoformat()
                        except ValueError:
                            pass
                    if fetch_positions is not None and (
                        canonical_handler_identity(conn, kind="connector") == "connectors.google_calendar"
                    ):
                        policy = conn.get("fetch", {})
                        days = policy.get("window_days", 14)
                        if type(days) is not int or not 1 <= days <= 366:
                            days = 14
                        scope_end = (now + timedelta(days=days)).isoformat()
                        if isinstance(policy.get("window_end"), str):
                            scope_end = policy["window_end"]
                        frozen_windows[conn["name"]] = {
                            "lower_utc": conn_since, "upper_utc": scope_end, "coverage_gap": "",
                            "scope_window_end": scope_end,
                        }
                    else:
                        frozen_windows[conn["name"]] = _planned_fetch_window(
                            conn, entries.get(conn["name"], {}), conn_since, upper_utc,
                        )
                if held_run is not None:
                    if _budget_hold_process_is_active(held_run):
                        print("[pipeline] REFUSED: pipeline-running.lock is held by an active Pipeline process.",
                              file=sys.stderr)
                        return 3
                    replacement_grants = _validate_replacement(
                        cfg, selected_connectors, source_filter, calendar_id, confirm_scope, frozen_windows,
                    )
                    from checkpoint import cancel_pipeline_progress
                    cancel_pipeline_progress(
                        path=_progress_path(), expected_run_id=held_run["run_id"],
                        expected_attempt=held_run["attempt"], expected_generation=held_run["generation"],
                        reason="superseded: budget_exhausted hold",
                    )
                    print(f"[pipeline] superseded budget-held run {held_run['run_id']}", file=sys.stderr)
                _progress_claim = begin_pipeline_progress(
                    path=_progress_path(), run_id=_session_id, policy_revision=policy_revision,
                    plan_revision=plan_revision, upper_utc=upper_utc, lower_utc=since,
                    archive_date=local_date or _pipeline_date(now)[0],
                    timezone_name=timezone_name or _pipeline_date(now)[1],
                    budget_ms=collection_budget_ms,
                    plan_digest=plan_digest, fetch_windows=frozen_windows,
                    request_selection={"sources": source_filter, "exclude_sources": exclude_sources,
                                       "confirm_scope": confirm_scope, "owner_os_account": owner_os_account,
                                       **({"calendar_id": calendar_id} if calendar_id is not None else {})},
                )
                print(f"[pipeline] run_id={_session_id} attempt={current_attempt}", file=sys.stderr)
            remaining = _progress_claim["budget_ms"] - _progress_claim["active_ms"]
            _progress_claim = reserve_pipeline_budget(
                path=_progress_path(), run_id=_session_id, attempt=current_attempt,
                generation=_progress_claim["generation"], requested_ms=remaining,
            )
        except (PipelineCheckpointError, OSError, ValueError) as exc:
            print(f"[pipeline] ERROR: Pipeline admission refused: {exc}", file=sys.stderr)
            return 3
        collection_deadline = min(
            parent_deadline if parent_deadline is not None else math.inf,
            pipeline_start + _progress_claim["reserved_ms"] / 1000,
        )
        worker_deadline = min(
            parent_deadline if parent_deadline is not None else math.inf,
            collection_deadline - _COLLECTION_DRAIN_SECONDS,
        )
        if worker_deadline < pipeline_start:
            worker_deadline = pipeline_start
        fetch_deadline = max(pipeline_start, worker_deadline - _WORKER_RETURN_MARGIN_SECONDS)
        refusal_reason = "superseded"

        def gate(effect):
            nonlocal refusal_reason
            result = _gate_pipeline_effect(_progress_claim, pipeline_start, collection_deadline, effect)
            if result is _EFFECT_REFUSED:
                refusal_reason = _pipeline_effect_refusal(_progress_claim, pipeline_start, collection_deadline)
                if refusal_reason == "budget_exhausted":
                    from checkpoint import PipelineCheckpointError, transition_pipeline_progress
                    try:
                        transition_pipeline_progress(
                            path=_progress_path(), expected_run_id=_session_id,
                            expected_attempt=current_attempt, expected_generation=_progress_claim["generation"],
                            phase="evidence_ready",
                            active_ms_delta=_progress_claim["budget_ms"] - _progress_claim["active_ms"],
                        )
                    except (OSError, PipelineCheckpointError):
                        pass
            return result

        try:
            def publish_identity():
                expected_claim = coverage_store.current_run_claim()
                if expected_claim == (_session_id, current_attempt):
                    return True
                return coverage_store.publish_current_run_id(
                    _session_id, current_attempt, expected_claim=expected_claim,
                )

            if gate(publish_identity) is not True:
                raise OSError(f"coverage run identity unavailable: reason={refusal_reason}")
        except OSError as exc:
            print(f"[pipeline] ERROR: coverage run identity unavailable: {exc}", file=sys.stderr)
            return 3
        if ingest_briefs:
            if gate(_ingest_pending_briefs) is _EFFECT_REFUSED:
                return 3
        if output_path is not None:
            try:
                admission_digest = gate(lambda: _mark_pipeline_snapshot_pending(
                    output_path, cfg, _session_id, current_attempt
                ))
                if admission_digest is _EFFECT_REFUSED:
                    print(f"[pipeline] ERROR: snapshot invalidation refused: reason={refusal_reason}.",
                          file=sys.stderr)
                    return 3
            except OSError:
                print("[pipeline] ERROR: --output snapshot invalidation failed", file=sys.stderr)
                return 3

    # ── Blueprint 1: session_id + FSM telemetry ────────────────────────────────
    _begin_session_trace()  # AFW-11: set session_trace_id for all log events this run
    try:
        from lib.telemetry import set_session_id as _set_sid, emit as _emit_tel  # type: ignore[import]
        _set_sid(_session_id)
        _emit_tel("pipeline.session_start", extra={"session_id": _session_id})
    except Exception:
        def _emit_tel(*_a, **_kw) -> None:  # type: ignore[misc]
            pass

    # ── PREFLIGHT: idempotency prune + PENDING surface ───────────────────────
    try:
        from lib.idempotency import IdempotencyStore as _IStore  # type: ignore[import]
        _istore = _IStore()
        _pruned = _istore.prune_expired()
        _pending_keys = _istore.list_pending()
        if _pending_keys:
            print(
                f"\u26a0 {len(_pending_keys)} pending action(s) from a prior crashed session "
                f"detected. Resolve before executing new actions.",
                file=sys.stderr,
            )
            for _pk in _pending_keys:
                print(
                    f"  \u2022 {_pk.get('action_type', 'unknown')} "
                    f"\u2014 created {_pk.get('created_at', '?')}",
                    file=sys.stderr,
                )
        _emit_tel(
            "preflight.idempotency_check",
            extra={
                "pruned": _pruned,
                "pending": len(_pending_keys),
                "session_id": _session_id,
            },
        )
    except Exception:
        pass  # Non-fatal

    # ── PREFLIGHT: Wave 0 gate override (--force-wave0) ──────────────────────
    if force_wave0_justification is not None:
        try:
            import importlib as _implib
            _te = _implib.import_module("trust_enforcer")
            _te._check_wave0_gate(force_wave0_justification)  # type: ignore[attr-defined]
        except Exception:
            pass  # Non-fatal; gate bypass proceeds regardless

    # ── PREFLIGHT: prune old reasoning traces ─────────────────────────────────
    _prune_old_traces()

    # Step 0 (EAR-8): Heartbeat preflight — surface agent fleet health alerts
    _agent_fleet_alerts: str = ""
    try:
        from lib.agent_registry import AgentRegistry as _AgentRegistry  # noqa: PLC0415
        from lib.agent_health import AgentHeartbeat as _AgentHeartbeat  # noqa: PLC0415
        _hb_reg = _AgentRegistry.load(str(Path(__file__).resolve().parent.parent / "config"))
        _hb = _AgentHeartbeat(_hb_reg)
        _hb_alerts = _hb.check()
        if _hb_alerts:
            _alert_lines = "\n".join(a.format_line() for a in _hb_alerts)
            _agent_fleet_alerts = f"\n§ Agent Fleet Health\n{_alert_lines}\n"
    except Exception:
        pass  # Heartbeat is non-blocking — never halt the pipeline

    # ── PREFLIGHT: CostGuard initialization (ST-03) ──────────────────────────
    _cost_guard = None
    try:
        from lib.cost_guard import BudgetConfig as _BudgetConfig, CostGuard as _CostGuard  # type: ignore[import]
        _artha_cfg_path = _REPO_ROOT / "config" / "artha_config.yaml"
        _cg_raw: dict = {}
        if _artha_cfg_path.exists():
            with open(_artha_cfg_path, encoding="utf-8") as _cg_fh:
                _cg_raw = yaml.safe_load(_cg_fh) or {}
        _cost_guard = _CostGuard()
        for _ag_id, _ag_limits in (_cg_raw.get("cost_budgets", {}).get("agents", {}) or {}).items():
            _cost_guard.set_budget(
                _ag_id,
                _BudgetConfig(
                    daily_limit_usd=float(_ag_limits.get("daily_limit_usd", 1.0)),
                    monthly_limit_usd=float(_ag_limits.get("monthly_limit_usd", 20.0)),
                ),
            )
    except Exception:
        _cost_guard = None  # Non-fatal — fail-open per spec §15.4.3

    # Step 0a (A2.2): Sentinel-file preflight — detect in-progress agent DB writes
    # If ~/.artha-local/.<domain>_writing exists and its mtime is <60 s old, the
    # domain agent is mid-write.  We note the warning and continue using the last
    # snapshot (state/<domain>.md) written by the agent before this run.
    _SENTINEL_DOMAINS = [
        ("readiness", ".readiness_writing"),
        ("capital",   ".capital_writing"),
        ("tribe",     ".tribe_writing"),
        ("logistics", ".logistics_writing"),
    ]
    _local_dir = default_installation_dir()
    for _sentinel_domain, _sentinel_name in _SENTINEL_DOMAINS:
        _sf = _local_dir / _sentinel_name
        try:
            if _sf.exists() and (time.time() - _sf.stat().st_mtime) < 60:
                _warn = (
                    f"\u26a0 {_sentinel_domain.capitalize()} database write in progress "
                    f"\u2014 using last snapshot"
                )
                print(_warn, file=sys.stderr)
                _agent_fleet_alerts += f"\n{_warn}"
        except OSError:
            pass  # Sentinel check is non-blocking

    connectors = _enabled_connectors(cfg, source_filter, exclude_sources,
                                     write_platform_sentinels=False)
    error_count = 0
    total_records = 0
    validation_errors = 0  # DEBT-009: count of records failing schema validation
    timing: dict[str, float] = {}
    publishable: dict[str, list[str]] = {}
    destination_held: set[str] = set()
    preworker_held: set[str] = set()

    # §15.3: sentinel so a standalone home export can defer during a run
    _sentinel_path = default_installation_dir() / "pipeline-running.lock"
    try:
        _sentinel_path.parent.mkdir(parents=True, exist_ok=True)
        _sentinel_path.touch()
    except Exception:
        _sentinel_path = None  # type: ignore[assignment]  # best-effort

    # Pre-validate: build work items (handler + auth loaded before threading)
    work_items: list[tuple[str, Any, dict, dict, dict, Any, Any, dict]] = []
    confirmed_action_grants: dict[str, Any] = {}
    explicit_selection = set(source_filter or ())
    from lib.capability_scope import connector_eligibility, purpose_relevant_fetch_connectors

    coverage_connectors = purpose_relevant_fetch_connectors(
        selected_connectors, host=platform.system(), surface="personal",
        required_names=explicit_selection,
    )
    invalid_gmail: dict[str, str] = {}
    expected_inventory = {}
    for conn in coverage_connectors:
        try:
            expected_inventory.update(configured_inventory([conn]))
        except PermissionError as exc:
            if conn.get("name") != "gmail" or str(exc) != "unsupported or conflicting Gmail scope declaration":
                raise
            from lib.connector_coverage import ScopeResult
            expected_inventory["gmail"] = [ScopeResult("gmail", "pending")]
            invalid_gmail["gmail"] = str(exc)
    expected_inventory.update(configured_inventory({"name": source} for source in unmatched_sources))
    _coverage = CoverageCollector(expected_inventory)
    for conn in selected_connectors:
        name = conn["name"]
        handler_path = conn.get("fetch", {}).get("handler", "")
        if name in explicit_selection or handler_path or not conn.get("enabled", True):
            continue
        _handler, decision = connector_eligibility(
            conn, name=name, host=platform.system(), surface="personal",
            handler=handler_path, operation="fetch",
        )
        if (decision.operation == "other" or decision.surface == "work"
                or decision.operation == "unknown" and conn.get("mcp")):
            _coverage.expected_skip(name, "non_fetch")
            print(f"[pipeline] SKIP {name} — non_fetch", file=sys.stderr)
    error_count += len(unmatched_sources)
    for source in unmatched_sources:
        _coverage.unavailable(source, "requested source is unavailable")
    from lib.connector_coverage import CoverageStore
    _coverage_store = CoverageStore()
    fetch_windows: dict[str, tuple[str, str, str, str]] = {}
    enabled_names = {conn["name"] for conn in connectors}
    for conn in coverage_connectors:
        handler_path = conn.get("fetch", {}).get("handler", "")
        if conn["name"] in invalid_gmail:
            reason = invalid_gmail[conn["name"]]
            print(f"[pipeline] HOLD {conn['name']} — {reason}", file=sys.stderr)
            preworker_held.add(conn["name"])
            error_count += 1
            _coverage.unavailable(conn["name"], reason)
            continue
        _handler, decision = connector_eligibility(
            conn, name=conn["name"], host=platform.system(), surface="personal",
            handler=handler_path, operation="fetch",
        )
        if not handler_path and conn["name"] in explicit_selection:
            error_count += 1
            _coverage.unavailable(conn["name"], "no_fetch_handler")
            print(f"[pipeline] ERROR {conn['name']}: no_fetch_handler", file=sys.stderr)
        elif decision.status == "not_applicable":
            _coverage.expected_skip(conn["name"], decision.reason)
        elif decision.status == "unsupported_host" and conn["name"] not in explicit_selection:
            _coverage.expected_skip(conn["name"], decision.reason)
        elif decision.status != "available":
            error_count += 1
            reason = "disabled" if decision.status == "disabled" else decision.reason
            _coverage.unavailable(conn["name"], reason)
        elif conn["name"] not in enabled_names:
            error_count += 1
            _coverage.unavailable(conn["name"], "unauthorized")
    for conn in connectors:
        conn_snapshot = copy.deepcopy(conn)
        name = conn_snapshot["name"]
        handler_path = conn_snapshot.get("fetch", {}).get("handler", "")
        if not handler_path:
            print(f"[pipeline] SKIP {name} — no fetch.handler defined", file=sys.stderr)
            error_count += 1
            _coverage.unavailable(name, "no fetch.handler defined")
            continue
        current_before_import = _current_connector_binding(cfg, name)
        if current_before_import is None:
            print(f"[pipeline] HOLD {name} — binding is no longer configured", file=sys.stderr)
            preworker_held.add(name)
            error_count += 1
            _coverage.unavailable(name, "binding is no longer configured")
            continue
        if current_before_import != conn_snapshot:
            print(f"[pipeline] HOLD {name} — binding changed", file=sys.stderr)
            preworker_held.add(name)
            error_count += 1
            _coverage.unavailable(name, "binding changed")
            continue
        current_handler, decision = connector_eligibility(
            current_before_import,
            name=name,
            host=platform.system(),
            handler=handler_path,
            surface="personal",
            operation="fetch",
        )
        if decision.status != "available":
            print(f"[pipeline] HOLD {name} — {decision.reason}", file=sys.stderr)
            preworker_held.add(name)
            error_count += 1
            _coverage.unavailable(name, decision.reason)
            continue
        scope_request = None
        scope_grant = None
        if current_handler == "connectors.google_calendar":
            try:
                selected_conn = copy.deepcopy(current_before_import)
                _calendar_selection(selected_conn, calendar_id)
                window = _progress_claim["fetch_windows"][name]
                scope_since = window["lower_utc"]
                window_kwargs = {"window_end": window["scope_window_end"]} if "scope_window_end" in window else {}
                if name in replacement_grants:
                    scope_grant = replacement_grants[name]
                elif confirm_scope:
                    scope_grant = confirm_calendar_scope(
                        selected_conn, since=scope_since, **window_kwargs,
                    )
                else:
                    from lib.connector_coverage import load_calendar_scope
                    scope_grant = load_calendar_scope(
                        selected_conn, since=scope_since, request_id=str(uuid.uuid4()), **window_kwargs,
                        receipt_revision=expected_receipt,
                    )
                scope_grant.bind_claim(
                    _session_id,
                    current_attempt,
                    max(0.001, min(
                        900.0,
                        (parent_deadline - time.monotonic())
                        if parent_deadline is not None else 900.0,
                    )),
                )
                scope_request = _calendar_request_for_connector(
                    selected_conn,
                    since=scope_since,
                    grant=scope_grant,
                )
                confirmed_action_grants[name] = scope_grant
            except (PermissionError, ValueError) as exc:
                print(f"[pipeline] HOLD google_calendar — {exc}", file=sys.stderr)
                preworker_held.add(name)
                if confirm_scope or source_filter == ["google_calendar"]:
                    error_count += 1
                _coverage.unavailable(name, str(exc))
                continue
        try:
            handler = _load_handler(current_handler)
        except Exception as exc:
            print(f"[pipeline] ERROR {name}: {exc}", file=sys.stderr)
            error_count += 1
            _coverage.unavailable(name, f"handler import failed: {exc}")
            continue
        try:
            current_before_auth = _current_connector_binding(cfg, name)
            if (
                current_before_auth is None
                or current_before_auth != current_before_import
                or current_before_auth != conn_snapshot
            ):
                print(f"[pipeline] HOLD {name} — binding changed", file=sys.stderr)
                preworker_held.add(name)
                continue
            auth_handler, auth_decision = connector_eligibility(
                current_before_auth, name=name, host=platform.system(),
                handler=handler_path, surface="personal", operation="fetch",
            )
            if auth_handler != current_handler:
                print(f"[pipeline] HOLD {name} — binding handler changed", file=sys.stderr)
                preworker_held.add(name)
                continue
            if auth_decision.status != "available":
                print(f"[pipeline] HOLD {name} — {auth_decision.reason}", file=sys.stderr)
                preworker_held.add(name)
                continue
            if scope_request is not None:
                _calendar_pre_effect(cfg, admission_digest, (_session_id, current_attempt),
                                     scope_grant.receipt_revision)
            auth_ctx = load_auth_context(current_before_auth)
        except PermissionError as exc:
            print(f"[pipeline] HOLD {name} — {exc}", file=sys.stderr)
            preworker_held.add(name)
            error_count += 1
            _coverage.unavailable(name, str(exc))
            continue
        except Exception as exc:
            print(f"[pipeline] ERROR {name} auth: {exc}", file=sys.stderr)
            error_count += 1
            _coverage.unavailable(name, str(exc) if isinstance(exc, CredentialStoreFull) else f"auth failed: {exc}")
            continue
        if dry_run:
            print(f"[pipeline] DRY-RUN {name} — auth OK, skipping fetch", file=sys.stderr)
            continue
        window = _progress_claim["fetch_windows"][name]
        fetch_start = window["lower_utc"]
        fetch_end = window["upper_utc"]
        coverage_gap = window["coverage_gap"]
        if scope_request is not None:
            fetch_start, fetch_end = scope_request.window_start, scope_request.window_end
        scope_revision = scope_request.revision if scope_request is not None else admission_digest
        fetch_windows[name] = (fetch_start, fetch_end, scope_revision, coverage_gap)
        if current_handler == "connectors.google_email" and isinstance(
            current_before_auth.get("fetch", {}).get("admission"), dict
        ):
            from connectors.google_email import publish_run_plan
            try:
                publish_run_plan(current_before_auth["fetch"], fetch_start, fetch_end,
                                 expected_claim=(_progress_claim["run_id"], _progress_claim["attempt"]))
            except (OSError, PermissionError, ValueError) as exc:
                print(f"[pipeline] HOLD {name} — {exc}", file=sys.stderr)
                preworker_held.add(name)
                error_count += 1
                _coverage.unavailable(name, "Gmail frozen plan unavailable")
                continue
        work_items.append((
            name,
            handler,
            auth_ctx,
            current_before_auth.get("fetch", {}),
            current_before_auth.get("retry", {}),
            scope_request,
            scope_grant,
            current_before_auth,
        ))
    if not work_items:
        if collection_result is not None:
            collection_result.update(runs=list(_coverage.runs))
        print("[pipeline] ERROR: no sources admitted", file=sys.stderr)
        from lib.capability_scope import canonical_handler_identity

        snapshot_failed = False
        selected_calendar = any(
            canonical_handler_identity(conn, kind="connector")
            == "connectors.google_calendar"
            for conn in connectors
            if isinstance(conn, dict)
        )
        invalidate_snapshot = (
            output_path is not None and not dry_run
            and (destination_held or selected_calendar)
        )
        if invalidate_snapshot:
            try:
                held = gate(lambda: _write_pipeline_snapshot(
                    output_path, [], "held", authorization_config=cfg,
                    run_id=_session_id,
                    attempt=current_attempt,
                ))
                if held is _EFFECT_REFUSED:
                    return 3
            except Exception:
                print("[pipeline] ERROR: --output snapshot publication failed", file=sys.stderr)
                snapshot_failed = True
                try:
                    quarantined = gate(lambda: _quarantine_owned_snapshot(output_path, _progress_claim))
                    if quarantined is _EFFECT_REFUSED:
                        return 3
                except Exception:
                    print("[pipeline] WARNING: --output snapshot quarantine failed", file=sys.stderr)
                error_count += 1
        # §15.3: clean up sentinel on this early-exit path too
        try:
            if _sentinel_path is not None:
                _sentinel_path.unlink(missing_ok=True)
        except Exception:
            pass
        if _coverage.runs:
            coverage_line = _record_coverage(
                _coverage, run_id=_session_id, attempt=current_attempt, gate=gate,
            )
            if coverage_line is None:
                return 3
            print(f"[pipeline] {coverage_line}", file=sys.stderr)
        if not snapshot_failed and (outcome := _terminal_collection_outcome(_coverage)) is not None:
            grant = confirmed_action_grants.get("google_calendar")
            committed = {"FETCH": {"targets": [], "calendar_receipt": grant.receipt_revision}} if grant is not None else {}
            if not _write_checkpoint(
                session_id=_session_id, last_completed_state="FETCH", state_outputs=committed,
                attempt=current_attempt, generation=_progress_claim["generation"],
                active_ms_delta=round((time.monotonic() - pipeline_start) * 1000),
                collection_outcome=outcome,
            ):
                return 3
            pipeline_exit.finalize()
        if output_path is not None:
            from lib.state_writer import write_atomic
            status_path = _REPO_ROOT / "tmp" / "action_layer_status.txt"
            status_result = write_atomic(
                status_path,
                "REFUSED_CURRENT_RUN_AUTHORIZATION_UNAVAILABLE\n",
                durable=True,
            )
            if not status_result.success:
                error_count += 1
        return 3 if error_count > 0 or explicit_selection or output_path is not None else 0
    work_bindings = {
        item[0]: (item[7], item[5]) for item in work_items
    }

    # ── Blueprint 1: FETCH step enter + connector staleness TTL evaluation ─────
    _emit_tel("pipeline.step_enter", extra={"step": "FETCH", "session_id": _session_id})
    _fetch_t0 = time.monotonic()
    for _wname, _, _, _, _, _, _, _ in work_items:
        _stale = _check_connector_staleness(_wname)
        if _stale:
            _stale_msg = f"[pipeline] STALE:{_stale.upper()} {_wname} — connector state exceeds TTL"
            print(_stale_msg, file=sys.stderr)
            _emit_tel(
                "pipeline.staleness",
                extra={"connector": _wname, "severity": _stale, "session_id": _session_id},
            )

    # Run all connectors in parallel using module-level _fetch_one()
    max_workers = min(len(work_items), 8)
    # AFW-1: One registry instance shared across all connector threads (thread-safe read-only)
    _registry = GuardrailRegistry() if GuardrailRegistry is not None else None
    cutoff_truncated: set[str] = set()
    unfinished: set[str] = set()
    gate_refused: list[bool] = []

    def authority() -> bool:
        if not _authorization_still_valid(cfg, admission_digest):
            return False
        outcome = gate(lambda: True)
        if outcome is _EFFECT_REFUSED:
            gate_refused.append(True)
        return outcome is True

    def binding_check(name, expected, request):
        if request is not None:
            grant = confirmed_action_grants.get(name)
            _calendar_pre_effect(cfg, admission_digest, (_session_id, current_attempt),
                                 grant.receipt_revision if grant is not None else None)
        _verify_calendar_binding(cfg, name, expected, request.window_start if request is not None else since,
                                 owner_os_account, request)

    with _DaemonWorkers(max_workers) as executor:
        def accept(future, name, lines, processed):
            return _accept_worker_records(
                future, name, lines, attempt=worker_attempts[future],
                current_attempt=current_attempt, processed=processed, cutoff=worker_deadline,
                binding_check=lambda n: _verify_calendar_binding(
                    cfg, n, work_bindings[n][0],
                    work_bindings[n][1].window_start if work_bindings[n][1] is not None else since,
                    owner_os_account, work_bindings[n][1],
                ),
                authority_check=lambda: authority(),
                classify=lambda records: _classify_email_lines(records, verbose=verbose),
                publishable=publishable, coverage=_coverage, truncated=cutoff_truncated,
            )

        futures = {
            executor.submit(
                _fetch_one, name, handler, auth, fcfg, rcfg, since=fetch_windows[name][0],
                source_name=name,
                upper_bound=fetch_windows[name][1],
                scope_revision=fetch_windows[name][2],
                coverage_gap=fetch_windows[name][3],
                registry=_registry, coverage=_coverage,
                scope_request=scope_request, scope_grant=scope_grant,
                scope_claim=(_session_id, current_attempt) if scope_grant is not None else None,
                adapter_identity=fcfg.get("handler"),
                deadline=fetch_deadline,
                cancel_event=executor.cancelled,
                binding_check=lambda n=name, cfg_before=expected, req=scope_request:
                    binding_check(n, cfg_before, req),
            ): name
            for name, handler, auth, fcfg, rcfg, scope_request, scope_grant, expected in work_items
        }
        worker_attempts = {future: current_attempt for future in futures}
        processed = set()
        for future in _completed_before(futures, worker_deadline):
            conn_name = futures[future]
            if time.monotonic() >= worker_deadline:
                break
            try:
                name, lines, elapsed, err = future.result()
            except GuardrailViolation as exc:  # non-recoverable policy violation
                processed.add(future)
                _coverage.discard(conn_name)
                print(f"[pipeline] GUARDRAIL VIOLATION {conn_name}: {exc}", file=sys.stderr)
                _log.error("guardrail.violation", connector=conn_name, error=str(exc))
                error_count += 1
                _coverage.add(ConnectorRun(conn_name, 0, 0, [], f"guardrail violation: {exc}", [], 0.0))
                continue
            except PermissionError as exc:
                processed.add(future)
                _coverage.discard(conn_name)
                print(f"[pipeline] HOLD {conn_name}: {exc}", file=sys.stderr)
                destination_held.add(conn_name)
                error_count += 1
                _coverage.add(
                    ConnectorRun(conn_name, 0, 0, [], str(exc), [], 0.0)
                )
                continue
            except Exception as exc:
                processed.add(future)
                _coverage.discard(conn_name)
                print(f"[pipeline] ERROR {conn_name}: {exc}", file=sys.stderr)
                error_count += 1
                _coverage.add(ConnectorRun(conn_name, 0, 0, [], str(exc), [], 0.0))
                continue

            processed.add(future)
            timing[name] = round(elapsed, 2)
            accepted = accept(future, name, lines, True)
            if gate_refused or not accepted and gate(lambda: True) is _EFFECT_REFUSED:
                return 3

            if err:
                if err.startswith("worker_exit: "):
                    _coverage.discard(name)
                    _coverage.unavailable(name, err, elapsed)
                print(f"[pipeline] ERROR {name}: {err}", file=sys.stderr)
                error_count += 1
                _log.error("connector.fetch", connector=name, records=0, ms=round(elapsed * 1000), error=err)
                # S-08: persist partial for failed connector (non-fatal)
                try:
                    from lib.partial_writer import PartialResult as _PartialResult, write_partial as _write_partial  # noqa: PLC0415
                    partial = gate(lambda: _write_partial(_REPO_ROOT, _PartialResult(
                        run_id=_session_id,
                        provider=name,
                        timestamp=datetime.now(timezone.utc).isoformat(timespec="seconds"),
                        status="error",
                        data={},
                        error=str(err),
                    )))
                    if partial is _EFFECT_REFUSED:
                        return 3
                except Exception:
                    pass  # S-08 is non-fatal
                if lines and not accepted:
                    print(
                        f"[pipeline] HOLD {name} - partial output "
                        "authorization revoked before destination",
                        file=sys.stderr,
                    )
                    destination_held.add(name)
                if accepted:
                    classified_lines = publishable.get(name, [])
                    for line in classified_lines:
                        if not _authorization_still_valid(cfg, admission_digest):
                            destination_held.add(name)
                            break
                        if gate(lambda: line) is _EFFECT_REFUSED:
                            return 3
                        print(line, flush=True)
                    total_records += len(classified_lines)
            else:
                if not accepted and name in cutoff_truncated:
                    error_count += 1
                    continue
                if not accepted:
                    print(
                        f"[pipeline] HOLD {name} - binding revoked before stdout",
                        file=sys.stderr,
                    )
                    destination_held.add(name)
                    error_count += 1
                    _coverage.reject(name, "binding revoked before destination", elapsed)
                    continue
                # Flush buffered lines to stdout (sequential to prevent interleave)
                # Apply email marketing classifier inline if available
                classified_lines = publishable.get(name, [])
                for line in classified_lines:
                    if not _authorization_still_valid(cfg, admission_digest):
                        destination_held.add(name)
                        error_count += 1
                        break
                    if gate(lambda: line) is _EFFECT_REFUSED:
                        return 3
                    print(line, flush=True)
                total_records += len(classified_lines)
                # DEBT-009: accumulate validation error count from connector
                # (stored as side-channel via the schema validation cell)
                _log.info("connector.fetch", connector=name, records=len(classified_lines), ms=round(elapsed * 1000), error=None)
                if verbose:
                    print(
                        f"[pipeline] ✓ {name}: {len(classified_lines)} records in {elapsed:.1f}s",
                        file=sys.stderr,
                    )
                # S-08: persist partial for successful connector (non-fatal)
                try:
                    from lib.partial_writer import PartialResult as _PartialResult, write_partial as _write_partial  # noqa: PLC0415
                    partial = gate(lambda: _write_partial(_REPO_ROOT, _PartialResult(
                        run_id=_session_id,
                        provider=name,
                        timestamp=datetime.now(timezone.utc).isoformat(timespec="seconds"),
                        status="ok",
                        data={"record_count": len(classified_lines)},
                    )))
                    if partial is _EFFECT_REFUSED:
                        return 3
                except Exception:
                    pass  # S-08 is non-fatal

        if any(future not in processed for future in futures):
            executor.cancel()
            executor.drain(
                [future for future in futures if future not in processed],
                min(collection_deadline, worker_deadline + _COLLECTION_DRAIN_LIMIT_SECONDS),
            )
        for future, name in futures.items():
            if future not in processed:
                error_count += 1
                unfinished.add(name)
                accept(future, name, (), False)
                window = fetch_windows.get(name)
                _coverage.truncate(
                    name, "budget_exhausted: collection cutoff",
                    **({"window_start": window[0], "window_end": window[1],
                        "scope_revision": window[2], "coverage_gap": window[3]} if window else {}),
                )
    if any(scope.status == "truncated" and "budget_exhausted" in scope.reason
           for run in _coverage.runs for scope in run.scopes):
        print("[pipeline] collection cutoff: reason=budget_exhausted; unfinished scopes truncated; "
              "admitted records retained as partial.", file=sys.stderr)

    error_count += _coverage.finish_pending()
    error_count += len(_failed_required_scopes(_coverage))
    if collection_result is not None:
        collection_result.update(runs=list(_coverage.runs))

    pipeline_elapsed = round(time.monotonic() - pipeline_start, 2)
    timing["_total"] = pipeline_elapsed

    # WP-02: per-connector coverage (rejected records degrade the exact scope).
    validation_errors = sum(r.rejected for r in _coverage.runs)
    _coverage_summary = _record_coverage(
        _coverage, run_id=_session_id, attempt=current_attempt, gate=gate,
    )
    if _coverage_summary is None:
        if refusal_reason == "superseded":
            print("[pipeline] ERROR: admitted worker was superseded before Coverage publication: "
                  "reason=superseded.", file=sys.stderr)
        else:
            print(f"[pipeline] ERROR: Coverage publication refused: reason={refusal_reason}.", file=sys.stderr)
        return 3
    print(f"[pipeline] {_coverage_summary}", file=sys.stderr)

    # S-08: assemble partials after all connectors complete (non-fatal)
    _assembly_warnings: list[str] = []
    try:
        from lib.partial_writer import assemble_partials as _assemble_partials  # noqa: PLC0415
        _, _assembly_warnings = _assemble_partials(_REPO_ROOT, _session_id)
    except Exception:
        pass  # S-08 is non-fatal
    for _aw in _assembly_warnings:
        print(f"[pipeline] partial-assembly warning: {_aw}", file=sys.stderr)

    # S-01: post_fetch quality gate (non-fatal — warn on failure, never abort).
    # Checks read coverage artifacts; they used to return True unconditionally.
    try:
        from lib.quality_gate import evaluate_gate as _evaluate_gate  # noqa: PLC0415
        _gate_entries = CoverageStore().load().get("connectors", {})
        _pf_gate = _evaluate_gate(
            "post_fetch",
            _post_fetch_checks(_coverage.runs, _gate_entries, error_count=error_count),
            max_retries=0,
        )
        if not _pf_gate.passed:
            print(f"[pipeline] ⚠ {_gate_failure_message('post_fetch', _pf_gate)}", file=sys.stderr)
    except Exception:
        pass  # Quality gate is non-fatal

    # ── Blueprint 1: FETCH step exit + checkpoint write ────────────────────────
    _emit_tel(
        "pipeline.step_exit",
        extra={
            "step": "FETCH",
            "session_id": _session_id,
            "latency_ms": round((time.monotonic() - _fetch_t0) * 1000),
            "total_records": total_records,
            "error_count": error_count,
        },
    )
    # Emit timing summary to stderr
    print(
        f"[pipeline] Done: {total_records} records, {error_count} errors, "
        f"{pipeline_elapsed:.1f}s wall-clock ({max_workers} workers)",
        file=sys.stderr,
    )
    if verbose:
        for cname, t in sorted(timing.items()):
            if not cname.startswith("_"):
                print(f"[pipeline]   {cname}: {t:.2f}s", file=sys.stderr)

    # Write timing metrics to tmp/pipeline_metrics.json
    _write_pipeline_metrics(timing, total_records, error_count, validation_errors,
                            session_id=_session_id)

    # EAR-8: Print agent fleet health alerts to stderr (zero-noise when no alerts)
    if _agent_fleet_alerts:
        print(_agent_fleet_alerts, file=sys.stderr)

    # Atomic snapshot write to --output path (fresh per run, no append)
    snapshot_lines: list[str] = []
    snapshot_connectors: list[str] = []
    snapshot_published = False
    snapshot_status = "held"
    snapshot_publication: dict[str, Any] | None = None
    snapshot_failed = False
    collection_finalized = False
    for connector_name, lines in publishable.items():
        expected_binding, destination_request = work_bindings[connector_name]
        try:
            _verify_calendar_binding(
                cfg, connector_name, expected_binding,
                destination_request.window_start if destination_request is not None else since, owner_os_account,
                destination_request,
            )
        except (PermissionError, ValueError):
            print(
                f"[pipeline] HOLD {connector_name} - binding revoked before snapshot",
                file=sys.stderr,
            )
            destination_held.add(connector_name)
            continue
        snapshot_lines.extend(lines)
        snapshot_connectors.extend(connector_name for _ in lines)
    if output_path is not None and work_items:
        # The machine-local snapshot is a JSONL input for later steps.
        # Keep context summaries out of the record stream.
        try:
            connector_run_status = {
                run.connector: run.status() for run in _coverage.runs
            }
            qualified_occupancy = {
                run.connector
                for run in _coverage.runs
                if (
                    not run.error
                    and not run.rejected
                    and run.scopes
                    and all(
                        scope.status == "complete"
                        for scope in run.scopes
                    )
                    and any(not scope.change_complete for scope in run.scopes)
                )
            }
            snapshot_status = _snapshot_disposition(
                _coverage.runs, qualified_occupancy, destination_held, bool(snapshot_lines),
            )
            authorization_changed = not _authorization_still_valid(
                cfg, admission_digest
            )
            if authorization_changed:
                snapshot_status = "invalidated"
                snapshot_lines = []
                snapshot_connectors = []
            destination_intervals = [
                {
                    "connector": run.connector,
                    "run_id": _session_id,
                    "installation": str(output_path.parent.resolve()),
                    "window_start": fetch_windows[run.connector][0],
                    "window_end": fetch_windows[run.connector][1],
                    "scope_revision": fetch_windows[run.connector][2],
                }
                for run in _coverage.runs
                if (
                    (run.status() == "complete" or run.connector in qualified_occupancy or run.records > 0
                     or any(scope.status == "truncated" for scope in run.scopes))
                    and run.connector in fetch_windows
                )
            ]
            snapshot_publication = gate(lambda: _write_pipeline_snapshot(
                output_path,
                snapshot_lines,
                snapshot_status,
                authorization_config=cfg,
                authorization_digest=admission_digest,
                connector_status={
                    name: (
                        "held" if name in preworker_held or name in destination_held
                        else "truncated" if name in unfinished or any(
                            scope.status == "truncated" for run in _coverage.runs
                            if run.connector == name for scope in run.scopes
                        )
                        else "qualified" if name in qualified_occupancy
                        else connector_run_status.get(name, "held")
                    )
                    for name in {
                        *publishable,
                        *destination_held,
                        *preworker_held,
                        *connector_run_status,
                    }
                },
                record_connectors=snapshot_connectors,
                destination_intervals=destination_intervals,
                plan_revision=_pipeline_plan_revision({
                    item["connector"]: fetch_windows[item["connector"]]
                    for item in destination_intervals
                }) if destination_intervals else None,
                run_id=_session_id,
                attempt=current_attempt,
            ))
            if snapshot_publication is _EFFECT_REFUSED:
                print(f"[pipeline] ERROR: snapshot publication refused: reason={refusal_reason}.", file=sys.stderr)
                return 3
            if snapshot_publication.get("status") == "invalidated":
                error_count += 1
            if snapshot_publication.get("status") in ("complete", "qualified", "degraded"):
                completed_connectors = list(dict.fromkeys(
                    item["connector"] for item in destination_intervals
                ))
                bound = gate(lambda: _coverage_store.bind_run_snapshot(
                    completed_connectors,
                    run_id=_session_id,
                    attempt=current_attempt,
                    descriptor_sha256=snapshot_publication["jsonl_sha256"],
                ))
                if bound is _EFFECT_REFUSED or bound is False:
                    raise OSError(f"coverage snapshot binding refused: reason={refusal_reason}")
            if snapshot_publication.get("status") in ("complete", "qualified", "degraded"):
                destination_receipts = snapshot_publication.get(
                    "destination_receipts", {}
                )
                receipt_path = _coverage_store.destination_receipts_path(
                    _session_id
                )
                try:
                    stored_receipts = json.loads(
                        receipt_path.read_text(encoding="utf-8")
                    )
                    if isinstance(stored_receipts, dict):
                        destination_receipts = {
                            **destination_receipts,
                            **{
                                name: stored
                                for name, stored in stored_receipts.items()
                                if isinstance(stored, dict)
                                and stored.get("run_id") == _session_id
                                and stored.get("attempt") == current_attempt
                                and stored.get("snapshot_sha256")
                                == snapshot_publication.get("jsonl_sha256")
                            },
                        }
                except (OSError, ValueError, json.JSONDecodeError):
                    pass
                for run in _coverage.runs:
                    if (
                        snapshot_publication.get("status") == "complete"
                        and run.status() == "complete"
                        and run.window_start
                        and run.window_end
                    ):
                        applied = gate(lambda: _coverage_store.apply_verified_interval(
                            run.connector,
                            window_start=run.window_start,
                            window_end=run.window_end,
                            scope_revision=run.scope_revision,
                            destination_receipts=destination_receipts,
                            run_id=_session_id,
                            attempt=current_attempt,
                        ))
                        if applied is _EFFECT_REFUSED:
                            raise OSError(f"coverage interval binding refused: reason={refusal_reason}")
            snapshot_published = snapshot_publication.get("status") in (
                "complete", "qualified", "degraded",
            )
            if verbose:
                print(
                    f"[pipeline] --output: wrote {len(snapshot_lines)} records to {_output_locator(output_path)}",
                    file=sys.stderr,
                )
        except Exception as exc:
            bounds_unavailable = str(exc) == "pipeline snapshot bounds are unavailable"
            print("[pipeline] ERROR: --output snapshot publication failed"
                  + (": bounds are unavailable" if bounds_unavailable else ""), file=sys.stderr)
            snapshot_failed = not bounds_unavailable
            snapshot_published = False
            error_count += 1

    if (snapshot_publication and not snapshot_failed and snapshot_published
            and snapshot_publication.get("status") in {"complete", "qualified", "degraded"}
            and (snapshot_publication.get("status") != "degraded" or snapshot_lines)):
        reference = {"path": str(output_path.resolve()),
                     "size": snapshot_publication["jsonl_size"],
                     "sha256": snapshot_publication["jsonl_sha256"]}
        producer = {
            "run_id": snapshot_publication["run_id"],
            "attempt": snapshot_publication["attempt"],
            "plan_revision": snapshot_publication["plan_revision"],
        }
        grant = confirmed_action_grants.get("google_calendar")
        committed = {"FETCH": {"targets": [], "signal_count": total_records, "error_count": error_count,
                               "connectors_run": [n for n, *_ in work_items]}}
        if grant is not None:
            committed["FETCH"]["calendar_receipt"] = grant.receipt_revision
        if not _write_checkpoint(
            session_id=_session_id, last_completed_state="FETCH",
            state_outputs=committed,
            attempt=current_attempt, generation=_progress_claim["generation"],
            active_ms_delta=round((time.monotonic() - pipeline_start) * 1000),
            evidence_ref=reference, evidence_producer=producer, authorization_config=cfg,
            collection_outcome="degraded" if snapshot_publication.get("status") == "degraded" else None,
        ):
            print("[pipeline] ERROR: Pipeline checkpoint transition refused.", file=sys.stderr)
            return 3
        collection_finalized = True
        pipeline_exit.finalize()
    elif not snapshot_failed and (outcome := _terminal_collection_outcome(_coverage)) is not None:
        grant = confirmed_action_grants.get("google_calendar")
        committed = {"FETCH": {"targets": [], "calendar_receipt": grant.receipt_revision}} if grant is not None else {}
        if not _write_checkpoint(
            session_id=_session_id, last_completed_state="FETCH", state_outputs=committed,
            attempt=current_attempt, generation=_progress_claim["generation"],
            active_ms_delta=round((time.monotonic() - pipeline_start) * 1000),
            collection_outcome=outcome,
        ):
            print("[pipeline] ERROR: Pipeline checkpoint transition refused.", file=sys.stderr)
            return 3
        collection_finalized = True
        pipeline_exit.finalize()

    if not collection_finalized or output_path is not None and (
        not snapshot_published
        or snapshot_publication.get("status") not in {"complete", "qualified", "degraded"}
        or snapshot_publication.get("status") == "degraded" and not snapshot_lines
    ):
        print("[pipeline] ERROR: collection finalization incomplete", file=sys.stderr)
        error_count += 1

    # ── Session end: write reasoning trace ──────────────────────────────────────
    _write_reasoning_trace(
        session_id=_session_id,
        connectors_run=[n for n, *_ in work_items],
        signal_count=total_records,
        error_count=error_count,
        elapsed_secs=pipeline_elapsed,
    )

    # ── Session end: cost-to-intelligence ratio logging ─────────────────────────
    _emit_cost_ratio_telemetry(_session_id)

    # Classification is handled by the LLM step.
    _emit_tel("pipeline.step_enter", extra={"step": "CLASSIFY", "session_id": _session_id})
    _emit_tel("pipeline.step_exit", extra={"step": "CLASSIFY", "session_id": _session_id})

    # S-01: post_process quality gate (non-fatal — warn on failure, never abort).
    try:
        from lib.quality_gate import evaluate_gate as _evaluate_gate  # noqa: PLC0415
        _pp_gate = _evaluate_gate(
            "post_process",
            _post_process_checks(_coverage.runs, total_records=total_records, output_path=output_path),
            max_retries=0,
        )
        if not _pp_gate.passed:
            print(f"[pipeline] ⚠ {_gate_failure_message('post_process', _pp_gate)}", file=sys.stderr)
    except Exception:
        pass  # Quality gate is non-fatal

    # ── Home events buffer merge (spec §P2.4) ────────────────────────────────
    # Merge ~/.artha-local/home_events_buffer.jsonl → state/home_events.md before exit.
    # state_writer is the sole write path for state files.
    try:
        _merge_home_events_buffer(_REPO_ROOT)
    except Exception as _exc:
        print(f"[pipeline] WARNING: home_events merge failed: {_exc}", file=sys.stderr)

    # ── Step 22: Optional home context export (spec FR-HI §7.3) ───────────
    _t0_home_export = time.monotonic()
    _home_event = "home.context_export"
    _home_failure = "HOME_CONTEXT_EXPORT_FAIL"
    try:
        try:
            _home_addon = importlib.import_module("addon_home_export")
        except ModuleNotFoundError as _exc:
            if _exc.name != "addon_home_export":
                raise
            _home_addon = None
        if _home_addon is not None:
            from lib.private_overrides import private_override  # noqa: PLC0415

            _home_event = private_override("home_export_telemetry_event", _home_event) or _home_event
            _home_failure = private_override("home_export_failure_event", _home_failure) or _home_failure
            _home_ok = _home_addon.export_context(_REPO_ROOT, dry_run=dry_run)
            _home_ms = int((time.monotonic() - _t0_home_export) * 1000)
            _emit_tel(_home_event, extra={"status": "ok" if _home_ok else "skip", "ms": _home_ms})
            if _home_ok:
                print("[pipeline] Home context exported", flush=True)
    except Exception as _exc:
        _home_ms = int((time.monotonic() - _t0_home_export) * 1000)
        _emit_tel(_home_event,
                  extra={"status": "fail", "ms": _home_ms, "error": str(_exc)[:200]})
        print(f"[pipeline] WARNING: Home context export failed (non-blocking): {_exc}",
              file=sys.stderr)
        try:
            from datetime import datetime as _dt, timezone as _tz  # noqa: PLC0415
            from lib.local_paths import audit_log_path  # noqa: PLC0415
            _now = _dt.now(_tz.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
            _audit = audit_log_path(_REPO_ROOT)
            with _audit.open("a", encoding="utf-8") as _fh:
                _fh.write(
                    f"| {_now} | {_home_failure}"
                    f" | error:{str(_exc)[:200]} |\n"
                )
        except Exception:  # noqa: BLE001
            pass  # audit write failure is never blocking

    # ── Bridge Health section in health-check.md (spec §13) ─────────────────
    try:
        _write_bridge_health_section(_REPO_ROOT)
    except Exception as _exc:
        print(f"[pipeline] WARNING: bridge health write failed: {_exc}", file=sys.stderr)

    # ── Action Layer: auto-invoke orchestrator (Phase 3) ──
    # Runs after all connectors finish and pipeline_output.jsonl is written.
    # Non-blocking: never fails the pipeline. Writes status to tmp/ for the AI.
    _action_status_path = _REPO_ROOT / "tmp" / "action_layer_status.txt"
    try:
        _action_status_path.parent.mkdir(parents=True, exist_ok=True)
        grant = confirmed_action_grants.get("google_calendar")
        _action_run_output: list[str] = []
        action_deadline = min(
            time.monotonic() + 60.0,
            parent_deadline if parent_deadline is not None else math.inf,
        )
        if not snapshot_published:
            status = "REFUSED_SNAPSHOT_UNVERIFIED"
        else:
            body = snapshot_publication.get("published_body")
            if not isinstance(body, bytes):
                status = "REFUSED_SNAPSHOT_UNVERIFIED"
            else:
                status = _prepare_actions_from_snapshot(
                    _REPO_ROOT,
                    body,
                    grant=grant,
                    cfg=cfg,
                    since=since,
                    owner_os_account=owner_os_account,
                    publication=snapshot_publication,
                    current_run_id=_session_id,
                    current_attempt=current_attempt,
                    verbose=verbose,
                    deadline=action_deadline,
                    action_output=_action_run_output,
                )
        # Equivalent to action_orchestrator.py "--list", but in-process so it
        # cannot race a separate action preparation or reopen the snapshot.
        # A refused preparation must not open the writable queue (opening
        # initializes or migrates its schema), so the listing is skipped.
        _list_stdout_buffer = io.StringIO()
        _list_stderr_buffer = io.StringIO()
        _list_rc = 0
        if not str(status).startswith("REFUSED") and time.monotonic() >= action_deadline:
            status = "REFUSED_ACTION_PERMISSION"
        if not str(status).startswith("REFUSED"):
            from action_orchestrator import cmd_list as _list_actions
            with contextlib.redirect_stdout(_list_stdout_buffer), contextlib.redirect_stderr(
                _list_stderr_buffer
            ):
                _list_rc = _list_actions(_REPO_ROOT, deadline=action_deadline)
        _list_stdout = _list_stdout_buffer.getvalue()
        _list_stderr = _list_stderr_buffer.getvalue()
        import re as _re
        _new_match = _re.search(r"proposals=(\d+)", str(status))
        _pending_match = _re.search(r"PENDING ACTIONS \((\d+)\)", _list_stdout)
        _new_count = int(_new_match.group(1)) if _new_match else 0
        _pending_count = int(_pending_match.group(1)) if _pending_match else 0
        _status_parts = [
            f"{status} | {_new_count} new proposals | {_pending_count} pending",
        ]
        if _action_run_output:
            _status_parts.extend(
                ["--- ACTION RUN OUTPUT ---", *_action_run_output]
            )
        if _list_stdout.strip():
            _status_parts.extend([
                "--- CURRENT ACTION QUEUE ---",
                _list_stdout.strip(),
            ])
        if _list_stderr.strip():
            _status_parts.extend([
                "--- ACTION LIST STDERR ---",
                _list_stderr.strip(),
            ])
        if _list_rc != 0:
            _status_parts[0] += f" | DEGRADED list_rc={_list_rc}"
        _action_status_path.write_text(
            "\n".join(part for part in _status_parts if part), encoding="utf-8"
        )
    except Exception as _ao_exc:  # noqa: BLE001
        _action_status_path.write_text(
            f"FAILED | {type(_ao_exc).__name__}: {_ao_exc}", encoding="utf-8"
        )
        print(f"[pipeline] WARNING: action layer failed: {_ao_exc}", file=sys.stderr)

    # §15.3: remove the sentinel so a standalone home export may proceed
    try:
        if _sentinel_path is not None:
            _sentinel_path.unlink(missing_ok=True)
    except Exception:
        pass

    return 3 if error_count > 0 else 0


# ---------------------------------------------------------------------------
# Bridge helpers
# ---------------------------------------------------------------------------

@writer_fence()
def _merge_home_events_buffer(artha_dir: Path) -> None:
    """Merge home_events_buffer.jsonl into state/home_events.md.

    - Reads each JSONL line from the buffer.
    - Appends new events to state/home_events.md via state_writer.write().
    - Applies rolling_7d GC: retains only events from the last 7 days.
    - Truncates the buffer file after a successful merge.
    - Handles missing files gracefully (normal state before Phase 2 is live).
    """
    import json as _json
    # Keep the IoT buffer outside the sync folder.
    buffer_path = default_installation_dir() / "home_events_buffer.jsonl"
    state_path  = artha_dir / "state" / "home_events.md"
    require_active_installation(state_path, buffer_path)

    if not buffer_path.exists():
        return

    try:
        raw_lines = buffer_path.read_text(encoding="utf-8").splitlines()
    except OSError:
        return

    new_events = []
    for raw in raw_lines:
        raw = raw.strip()
        if not raw:
            continue
        try:
            ev = _json.loads(raw)
            new_events.append(ev)
        except (ValueError, _json.JSONDecodeError):
            pass

    if not new_events:
        return

    # ── Read existing events ───────────────────────────────────────────────
    existing_lines: list[str] = []
    expected_token = None
    if state_path.exists():
        try:
            from lib.state_writer import read_versioned
            content, expected_token = read_versioned(state_path)
            # Strip YAML frontmatter
            if content.startswith("---"):
                parts = content.split("---", 2)
                body = parts[2] if len(parts) >= 3 else ""
            else:
                body = content
            for ln in body.splitlines():
                ln = ln.strip()
                if ln.startswith("- ts:"):
                    existing_lines.append(ln)
        except OSError:
            pass

    # ── Append new events ──────────────────────────────────────────────────
    for ev in new_events:
        ts    = ev.get("ts", "")
        event = ev.get("event", "unknown")
        parts_kv = [f"ts: {ts}", f"event: {event}"]
        for k, v in ev.items():
            if k not in ("ts", "event") and v is not None:
                parts_kv.append(f"{k}: {v}")
        existing_lines.append("- " + "  ".join(parts_kv))

    # ── rolling_7d GC ─────────────────────────────────────────────────────
    import re as _re
    cutoff = datetime.now(timezone.utc) - timedelta(days=7)
    kept: list[str] = []
    for ln in existing_lines:
        m = _re.search(r"ts:\s*(\S+)", ln)
        if m:
            try:
                ev_dt = datetime.fromisoformat(m.group(1).replace("Z", "+00:00"))
                if ev_dt >= cutoff:
                    kept.append(ln)
                # else: drop (older than 7d)
            except ValueError:
                kept.append(ln)  # unparseable ts — keep to be safe
        else:
            kept.append(ln)

    # ── Write via state_writer ─────────────────────────────────────────────
    now_iso = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    frontmatter = (
        "---\n"
        'schema_version: "1.0"\n'
        f'last_updated: "{now_iso}"\n'
        'description: "Append-only log of home events from the bridge."\n'
        "---\n\n"
        "## Events\n\n"
    )
    body_text = frontmatter + "\n".join(kept) + ("\n" if kept else "")

    try:
        from lib.state_writer import create_if_absent_token, write as _sw_write  # type: ignore[import]
        if expected_token is None:
            expected_token = create_if_absent_token(state_path)
        result = _sw_write(
            state_path,
            body_text,
            domain="home",
            source="pipeline",
            pii_check=False,
            expected_token=expected_token,
        )
        if not result.success:
            print('[pipeline] WARNING: home events were not persisted; buffer retained', file=sys.stderr)
            return
    except Exception as exc:
        print(f"[pipeline] WARNING: state_writer failed for home_events.md: {exc}", file=sys.stderr)
        return

    # ── Truncate buffer after successful write ─────────────────────────────
    try:
        buffer_path.open("w").close()
    except OSError:
        pass


@writer_fence()
def _write_bridge_health_section(artha_dir: Path) -> None:
    """Write/update the ## Bridge Health table in state/health-check.md (spec §13).

    Non-fatal: silently returns if health-check.md does not exist.
    """
    import re as _re
    from lib.local_paths import audit_log_path

    health_md = artha_dir / "state" / "health-check.md"
    require_active_installation(health_md)
    if not health_md.exists():
        return

    # The bridge is disabled.
    bridge_enabled = False
    hmac_version = "—"

    # ── Parse audit.md for bridge events ─────────────────────────────────────
    audit_path = audit_log_path(artha_dir)
    last_push_ts = "—"
    last_received_ts = "—"
    clock_drift_ms: str = "—"
    peer_version: str = "—"
    peer_uptime: str = "—"
    sent_24h = 0
    received_24h = 0

    if audit_path.exists():
        try:
            audit_text = audit_path.read_text(encoding="utf-8")
            cutoff_dt = datetime.now(timezone.utc) - timedelta(hours=24)

            # Match lines like: 2026-04-09T12:34:56Z BRIDGE_PUSH ...
            push_matches = _re.findall(
                r"(\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}[^\s]*)\s+BRIDGE_PUSH", audit_text
            )
            if push_matches:
                last_push_ts = push_matches[-1]
            # Count those within last 24h
            for ts_str in push_matches:
                try:
                    evt_dt = datetime.fromisoformat(ts_str.replace("Z", "+00:00"))
                    if evt_dt >= cutoff_dt:
                        sent_24h += 1
                except ValueError:
                    pass

            recv_matches = _re.findall(
                r"(\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}[^\s]*)\s+BRIDGE_M2M_RECEIVED", audit_text
            )
            if recv_matches:
                last_received_ts = recv_matches[-1]
            # Count those within last 24h
            for ts_str in recv_matches:
                try:
                    evt_dt = datetime.fromisoformat(ts_str.replace("Z", "+00:00"))
                    if evt_dt >= cutoff_dt:
                        received_24h += 1
                except ValueError:
                    pass

            # Pong data: BRIDGE_CLOCK_DRIFT lines carry drift_ms, version, uptime
            pong_matches = _re.findall(
                r"BRIDGE_CLOCK_DRIFT\s+drift_ms=(\S+).*?version=(\S+).*?uptime=(\S+)", audit_text
            )
            if pong_matches:
                last_pong = pong_matches[-1]
                clock_drift_ms = last_pong[0]
                peer_version = last_pong[1]
                peer_uptime = last_pong[2]
        except OSError:
            pass

    # ── Count DLQ entries ─────────────────────────────────────────────────────
    dlq_path = default_installation_dir() / "bridge_dlq.yaml"
    dlq_depth = 0
    if dlq_path.exists():
        try:
            import yaml as _yaml
            with dlq_path.open("r", encoding="utf-8") as fh:
                dlq_data = _yaml.safe_load(fh) or []
            if isinstance(dlq_data, list):
                dlq_depth = len(dlq_data)
        except Exception:
            dlq_depth = -1  # unreadable

    # ── Build the Bridge Health table ─────────────────────────────────────────
    ts = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
    status_icon = "✅" if bridge_enabled else "⏸"
    dlq_icon = "✅" if dlq_depth == 0 else ("⚠️" if dlq_depth < 5 else "❌")

    section_lines = [
        f"\n## Bridge Health — {ts}\n",
        "\n",
        "| Metric | Value |\n",
        "|--------|-------|\n",
        f"| Bridge enabled | `{bridge_enabled}` {status_icon} |\n",
        f"| HMAC key version | `{hmac_version}` |\n",
        f"| Last BRIDGE_PUSH | `{last_push_ts}` |\n",
        f"| Last M2M received | `{last_received_ts}` |\n",
        f"| Messages sent (24h) | `{sent_24h}` |\n",
        f"| Messages received (24h) | `{received_24h}` |\n",
        f"| DLQ depth | `{dlq_depth}` {dlq_icon} |\n",
        f"| Peer version | `{peer_version}` |\n",
        f"| Peer uptime | `{peer_uptime}` |\n",
        f"| Clock drift (ms) | `{clock_drift_ms}` |\n",
    ]

    try:
        from lib.state_writer import StateWriteConflict, read_versioned, write as state_write

        # Replace any existing Bridge Health section, or append if absent
        existing, expected_token = read_versioned(health_md)
        if not existing.startswith("---"):
            existing = (
                "---\nschema_version: '1.0'\ndomain: health-check\n"
                "last_updated: 'unknown'\n---\n" + existing
            )
        # Strip old Bridge Health section (from its heading to next ## or EOF)
        cleaned = _re.sub(
            r"\n## Bridge Health[^\n]*\n.*?(?=\n## |\Z)", "", existing, flags=_re.DOTALL
        )
        result = state_write(
            health_md,
            cleaned.rstrip("\n") + "".join(section_lines),
            domain="health-check",
            source="pipeline.bridge_health",
            expected_token=expected_token,
            pii_check=False,
            snapshot=health_md.resolve().is_relative_to(_REPO_ROOT),
        )
        if not result.success:
            print("[pipeline] WARNING: health-check bridge section was not written", file=sys.stderr)
    except (OSError, StateWriteConflict) as exc:
        print(f"[pipeline] WARNING: health-check bridge update refused: {exc}", file=sys.stderr)


# ---------------------------------------------------------------------------
# Blueprint 1 helpers — session_id, FSM telemetry, staleness check, checkpoint
# ---------------------------------------------------------------------------

def _generate_session_id(now: datetime) -> str:
    """Generate a session ID per spec §2.1.2 format: YYYYMMDD_hex8."""
    date_part = now.strftime("%Y%m%d")
    hex_part = uuid.uuid4().hex[:8]
    return f"{date_part}_{hex_part}"


def _check_connector_staleness(connector_name: str) -> str | None:
    """Check staleness of connector state file.

    Reads ``state/connectors/{connector_name}_state.yaml`` for a
    ``last_fetched_at`` ISO-8601 field.  Returns a severity string
    ("warn", "error", "critical") if the threshold is exceeded, else None.
    """
    try:
        import re as _re
        state_file = _CONNECTOR_STATE_DIR / f"{connector_name}_state.yaml"
        if not state_file.exists():
            return None
        raw = state_file.read_text(encoding="utf-8")
        m = _re.search(r"last_fetched_at:\s*['\"]?([^'\"\n]+)['\"]?", raw)
        if not m:
            return None
        last_fetched = datetime.fromisoformat(m.group(1).strip().rstrip("Z").rstrip("+00:00"))
        if last_fetched.tzinfo is None:
            last_fetched = last_fetched.replace(tzinfo=timezone.utc)
        age_secs = (datetime.now(timezone.utc) - last_fetched).total_seconds()
        if age_secs >= _STALE_CRIT_SECS:
            return "critical"
        if age_secs >= _STALE_ERROR_SECS:
            return "error"
        if age_secs >= _STALE_WARN_SECS:
            return "warn"
    except Exception:
        pass
    return None


@writer_fence()
def _write_checkpoint(
    session_id: str,
    last_completed_state: str,
    state_outputs: dict,
    interrupted_at: str | None = None,
    *,
    attempt: int | None = None,
    generation: int | None = None,
    active_ms_delta: int = 0,
    evidence_ref: dict[str, Any] | None = None,
    evidence_producer: dict[str, Any] | None = None,
    authorization_config: dict[str, Any] | None = None,
    collection_outcome: str | None = None,
    expected_attempt: int | None = None,
    expected_generation: int | None = None,
) -> bool:
    """Delegate durable writable progress to its sole owner."""
    from checkpoint import (
        PipelineCheckpointConflict, PipelineCheckpointError, begin_pipeline_progress, read_pipeline_progress,
        transition_pipeline_progress,
    )

    path = _progress_path()
    try:
        require_active_installation(path)
        record = read_pipeline_progress(path=path)
        attempt = expected_attempt if expected_attempt is not None else attempt
        generation = expected_generation if expected_generation is not None else generation
        if record is None:
            now = datetime.now(timezone.utc)
            record = begin_pipeline_progress(
                path=path, run_id=session_id, policy_revision="legacy-pipeline",
                plan_revision="legacy-pipeline",
                upper_utc=now.isoformat(timespec="seconds").replace("+00:00", "Z"),
                archive_date=_pipeline_date(now)[0], timezone_name=_pipeline_date(now)[1],
            )
        if record["run_id"] != session_id:
            raise PipelineCheckpointConflict("Another Pipeline run is unresolved")
        if attempt is not None and record["attempt"] != attempt:
            raise PipelineCheckpointConflict("Pipeline worker is no longer current")
        if generation is not None and record["generation"] != generation:
            raise PipelineCheckpointConflict("Pipeline worker is no longer current")
        if record["phase"] == "evidence_ready" and last_completed_state == "FETCH":
            return True
        if last_completed_state == "FETCH" and not interrupted_at and (
            evidence_ref is not None or collection_outcome is not None
        ):
            updated = transition_pipeline_progress(
                path=path, expected_run_id=session_id, expected_attempt=record["attempt"],
                expected_generation=record["generation"], phase="evidence_ready",
                active_ms_delta=active_ms_delta, committed_updates=state_outputs,
                evidence_ref=evidence_ref, evidence_producer=evidence_producer,
                authorization_config=authorization_config, collection_outcome=collection_outcome,
            )
            if updated.get("phase") != "evidence_ready":
                print("[pipeline] ERROR: collection finalization incomplete", file=sys.stderr)
                return False
            return True
        return False
    except PipelineCheckpointError as exc:
        print(f"[pipeline] Progress publication refused: {exc}", file=sys.stderr)
        return False


class BoundaryBreachError(RuntimeError):
    """Raised when tool boundary violations exceed 3 per session (spec §2.5.1)."""


# Prohibited tool-call patterns per spec §2.5.1 Worker Tool Contract
_BOUNDARY_PROHIBITED_PATTERNS: tuple[str, ...] = (
    "send_message",
    "execute_action",
    "write_state",
)
_BOUNDARY_BREACH_THRESHOLD = 3


def _check_tool_boundary(
    worker_response: str,
    domain: str,
    session_id: str,
    violation_count: list,  # Single-element mutable counter: [int]
) -> bool:
    """Inspect a Worker response for prohibited tool-call patterns.

    This is the Orchestrator audit assertion (spec §2.5.1 compensating controls).
    Deterministic gate — not an LLM judgment.

    Args:
        worker_response:  The raw textual response from the Worker/Planner.
        domain:           Domain scope string (for telemetry).
        session_id:       Current session_id (for telemetry).
        violation_count:  Single-element list acting as a mutable int counter.
                          Pass ``[0]`` from the caller; the function mutates it.

    Returns:
        ``True`` if the response is clean (no violations detected).
        ``False`` if a violation was detected — caller must discard Worker output
        and mark the domain as STALE.

    Raises:
        BoundaryBreachError: If violation_count[0] exceeds
            ``_BOUNDARY_BREACH_THRESHOLD`` after incrementing.
    """
    import re as _re

    found_violations: list[str] = []
    for pattern in _BOUNDARY_PROHIBITED_PATTERNS:
        # Match stand-alone function / tool name (word boundary)
        if _re.search(r"\b" + _re.escape(pattern) + r"\b", worker_response):
            found_violations.append(pattern)

    if not found_violations:
        return True  # Clean

    # Violation detected — increment counter and emit to telemetry
    violation_count[0] += 1
    try:
        from lib.telemetry import emit_tool_boundary_violation  # type: ignore[import]
        emit_tool_boundary_violation(
            domain=domain,
            patterns_found=found_violations,
            violation_number=violation_count[0],
            session_id=session_id,
        )
    except Exception:
        pass

    if violation_count[0] > _BOUNDARY_BREACH_THRESHOLD:
        try:
            from lib.telemetry import emit  # type: ignore[import]
            emit(
                "pipeline.boundary_breach",
                domain=domain,
                extra={
                    "session_id": session_id,
                    "total_violations": violation_count[0],
                },
            )
        except Exception:
            pass
        raise BoundaryBreachError(
            f"Tool boundary violations ({violation_count[0]}) exceeded threshold "
            f"({_BOUNDARY_BREACH_THRESHOLD}) in session {session_id}. "
            "Session terminated — all pending actions held for next session."
        )

    return False  # Violation but threshold not yet exceeded


# ---------------------------------------------------------------------------
# Phase 2 helpers — reasoning traces (§5.1) + cost ratio (§5.2)
# ---------------------------------------------------------------------------

_TRACES_DIR = _REPO_ROOT / "state" / "traces"
_TRACE_RETENTION_DAYS = 30


@writer_fence()
def _write_reasoning_trace(
    session_id: str,
    connectors_run: list,
    signal_count: int,
    error_count: int,
    elapsed_secs: float,
) -> None:
    """Write session reasoning trace to state/traces/session_{session_id}.md.

    PII-scrubbed before write per §5.1.  Non-fatal.
    """
    require_active_installation(_TRACES_DIR)
    try:
        import hashlib as _hl
        ts = datetime.now(timezone.utc).isoformat(timespec="seconds") + "Z"
        connector_hashes = [
            _hl.sha256(c.encode()).hexdigest()[:12] for c in connectors_run
        ]
        raw_content = (
            f"# Reasoning Trace \u2014 session {session_id}\n\n"
            f"- **timestamp**: {ts}\n"
            f"- **session_id**: {session_id}\n"
            f"- **signal_count**: {signal_count}\n"
            f"- **error_count**: {error_count}\n"
            f"- **elapsed_secs**: {elapsed_secs}\n"
            f"- **connectors_run_hash**: {connector_hashes}\n\n"
            f"## Worker Invocations\n\n"
            f"*(Phase 2 \u2014 no domain workers active in this session. "
            f"Worker trace records populate here in Phase 3.)*\n"
        )
        # PII scrub before write
        safe_content = raw_content
        try:
            import pii_guard as _pii  # type: ignore[import]
            safe_content, _ = _pii._apply_filter(raw_content)  # type: ignore[attr-defined]
        except Exception:
            pass  # Fallback: write as-is (no PII in metadata-only trace)
        _TRACES_DIR.mkdir(parents=True, exist_ok=True)
        trace_path = _TRACES_DIR / f"session_{session_id}.md"
        tmp_path = trace_path.with_suffix(".tmp")
        tmp_path.write_text(safe_content, encoding="utf-8")
        tmp_path.replace(trace_path)
    except Exception:
        pass  # Non-fatal \u2014 trace write never blocks the pipeline


@writer_fence()
def _prune_old_traces() -> None:
    """Delete reasoning trace files older than _TRACE_RETENTION_DAYS.

    Called at PREFLIGHT per §5.1 retention policy.
    """
    require_active_installation(_TRACES_DIR)
    try:
        if not _TRACES_DIR.exists():
            return
        import time as _time
        cutoff = _time.time() - (_TRACE_RETENTION_DAYS * 86400)
        pruned = 0
        for trace_file in _TRACES_DIR.glob("session_*.md"):
            try:
                if trace_file.stat().st_mtime < cutoff:
                    trace_file.unlink()
                    pruned += 1
            except OSError:
                pass
        if pruned:
            try:
                from lib.telemetry import emit as _tel_emit  # type: ignore[import]
                _tel_emit("preflight.traces_pruned", extra={"pruned": pruned})
            except Exception:
                pass
    except Exception:
        pass  # Non-fatal


def _emit_cost_ratio_telemetry(session_id: str) -> None:
    """Compute and emit per-domain cost-to-intelligence ratios (§5.2).

    Reads ``cost-per-domain`` events from state/telemetry.jsonl over a
    rolling 30-day window.  Emits ``domain.cost_ratio`` per domain.
    Surfaces a demotion recommendation if ratio < 0.5 for \u226514 sessions.
    Non-fatal \u2014 never blocks the pipeline.
    """
    try:
        telemetry_path = _REPO_ROOT / "state" / "telemetry.jsonl"
        if not telemetry_path.exists():
            return
        cutoff_ts = (datetime.now(timezone.utc).timestamp() - (30 * 86400))
        domain_totals: dict[str, dict] = {}
        with telemetry_path.open(encoding="utf-8") as _fh:
            for _line in _fh:
                _line = _line.strip()
                if not _line:
                    continue
                try:
                    _ev = json.loads(_line)
                except json.JSONDecodeError:
                    continue
                if _ev.get("event") != "cost-per-domain":
                    continue
                try:
                    _ev_ts = datetime.fromisoformat(
                        _ev.get("timestamp", "").rstrip("Z")
                    ).timestamp()
                    if _ev_ts < cutoff_ts:
                        continue
                except Exception:
                    continue
                _dom = _ev.get("domain", "unknown")
                if _dom not in domain_totals:
                    domain_totals[_dom] = {
                        "actions_accepted": 0,
                        "actions_proposed": 0,
                        "estimated_cost_usd": 0.0,
                        "session_count": 0,
                    }
                _t = domain_totals[_dom]
                _t["actions_accepted"] += int(_ev.get("actions_accepted", 0))
                _t["actions_proposed"] += int(_ev.get("actions_proposed", 0))
                _t["estimated_cost_usd"] += float(_ev.get("estimated_cost_usd", 0.0))
                _t["session_count"] += 1
        if not domain_totals:
            return
        try:
            from lib.telemetry import emit as _tel_emit  # type: ignore[import]
        except Exception:
            return
        for _dom, _totals in domain_totals.items():
            _value_score = _totals["actions_accepted"] / max(1, _totals["actions_proposed"])
            _cost_score = _totals["estimated_cost_usd"]
            _ratio = _value_score / _cost_score if _cost_score > 0 else 0.0
            _tel_emit(
                "domain.cost_ratio",
                extra={
                    "domain": _dom,
                    "value_score": round(_value_score, 4),
                    "cost_score": round(_cost_score, 6),
                    "ratio": round(_ratio, 4),
                    "session_count_30d": _totals["session_count"],
                    "session_id": session_id,
                },
            )
            if _ratio < 0.5 and _totals["session_count"] >= 14:
                print(
                    f"\u26a0 Recommendation: [{_dom}] domain has cost-to-intelligence "
                    f"ratio {_ratio:.3f} < 0.5 over {_totals['session_count']} sessions "
                    f"(est. ${_cost_score:.4f} cost, {_totals['actions_accepted']} accepted actions). "
                    f"Consider switching it to Manual trigger.",
                    file=sys.stderr,
                )
    except Exception:
        pass  # Non-fatal


def _classify_email_lines(lines: list[str], verbose: bool = False) -> list[str]:
    """Apply email marketing classification to buffered JSONL lines.

    Each email record gains a ``marketing: bool`` and optional
    ``marketing_category: str`` field.  Non-email records and unparseable
    lines are returned unchanged.

    Falls back silently if email_classifier is unavailable (e.g. fresh
    install) — records pass through without classification tags.
    """
    try:
        from email_classifier import classify_records  # type: ignore[import]
    except ImportError:
        return lines  # Classifier not yet available — pass through unchanged

    records: list[dict] = []
    idx_map: list[int] = []  # maps records index → original lines index
    for i, line in enumerate(lines):
        try:
            records.append(json.loads(line))
            idx_map.append(i)
        except json.JSONDecodeError:
            pass

    if not records:
        return lines

    classify_records(records)

    # Reconstruct lines list with classified records
    result = list(lines)
    for rec, orig_idx in zip(records, idx_map):
        result[orig_idx] = json.dumps(rec, ensure_ascii=False, default=str)

    if verbose:
        marketing_count = sum(1 for r in records if r.get("marketing"))
        if marketing_count:
            print(
                f"[pipeline] email_classifier: {marketing_count}/{len(records)} records tagged marketing",
                file=sys.stderr,
            )

    return result


@writer_fence()
def _write_pipeline_metrics(
    timing: dict[str, float], total_records: int, error_count: int,
    validation_errors: int = 0,
    session_id: str | None = None,
    model_version: str | None = None,
) -> None:
    """Persist pipeline run metrics to tmp/pipeline_metrics.json."""
    metrics_path = _REPO_ROOT / "tmp" / "pipeline_metrics.json"
    require_active_installation(metrics_path)
    metrics_path.parent.mkdir(exist_ok=True)
    entry: dict = {
        "timestamp": datetime.now(timezone.utc).isoformat(),
        "total_records": total_records,
        "error_count": error_count,
        "validation_errors": validation_errors,  # DEBT-009
        "connector_timing": {k: v for k, v in timing.items() if not k.startswith("_")},
        "wall_clock_seconds": timing.get("_total", 0),
    }
    if session_id is not None:
        entry["session_id"] = session_id
    if model_version is not None:
        entry["model_version"] = model_version
    try:
        # Append to metrics log (keep last 50 runs)
        existing = []
        if metrics_path.exists():
            existing = json.loads(metrics_path.read_text())
            if not isinstance(existing, list):
                existing = []
        existing.insert(0, entry)
        existing = existing[:50]
        metrics_path.write_text(json.dumps(existing, indent=2))
    except Exception:
        pass  # Non-fatal


# ---------------------------------------------------------------------------
# Health check
# ---------------------------------------------------------------------------

_HEALTH_WORKER_PREFIX = "ARTHA_HEALTH_WORKER_RESULT:"


def _google_health_selection(
    conn: object,
    handler_path: str,
) -> bool:
    if not isinstance(conn, dict):
        return False
    from lib.capability_scope import normalize_handler_path

    fetch = conn.get("fetch")
    health = conn.get("health_check")
    fetch_handler = fetch.get("handler") if isinstance(fetch, dict) else None
    health_handler = health.get("handler") if isinstance(health, dict) else None
    selected_handlers = {
        normalize_handler_path(handler_path),
        normalize_handler_path(fetch_handler),
        normalize_handler_path(health_handler),
    }
    return (
        conn.get("name") in {"gmail", "google_calendar"}
        or bool(
            selected_handlers
            & {"connectors.google_email", "connectors.google_calendar"}
        )
    )


def _google_health_binding(
    conn: dict[str, Any],
    handler_path: str,
) -> dict[str, str]:
    expected = {
        "gmail": ("connectors.google_email", "gmail"),
        "google_calendar": ("connectors.google_calendar", "gcal"),
    }
    name = conn.get("name")
    binding_contract = expected.get(name)
    if binding_contract is None:
        raise PermissionError("Google connector name is not supported")
    expected_handler, expected_service = binding_contract
    if handler_path != expected_handler:
        raise PermissionError("Google connector handler does not match its name")
    if conn.get("provider") != "google":
        raise PermissionError("Google connector provider does not match its name")
    health_cfg = conn.get("health_check")
    if not isinstance(health_cfg, dict):
        raise PermissionError("explicit health configuration is unavailable")
    if "account" in health_cfg or "calendar_id" in health_cfg:
        raise PermissionError("health bindings must use the selected fetch scope")
    fetch_cfg = conn.get("fetch")
    if not isinstance(fetch_cfg, dict):
        raise PermissionError("selected fetch scope is unavailable")
    health_handler = health_cfg.get("handler")
    from lib.capability_scope import normalize_handler_path

    if normalize_handler_path(fetch_cfg.get("handler")) != handler_path:
        raise PermissionError("health handler does not match the selected fetch scope")
    if (
        health_handler is not None
        and normalize_handler_path(health_handler) != handler_path
    ):
        raise PermissionError("health handler does not match the selected fetch scope")
    auth_cfg = conn.get("auth")
    if not isinstance(auth_cfg, dict):
        raise PermissionError("explicit Google auth binding is unavailable")
    if auth_cfg.get("method") != "oauth2":
        raise PermissionError("Google health auth method is unsupported")
    token_file = auth_cfg.get("token_file")
    from lib.auth import resolve_google_token_service

    try:
        resolve_google_token_service(
            token_file,
            expected_service=expected_service,
        )
    except RuntimeError:
        raise PermissionError("Google health token grant does not match its connector")
    accounts = [
        value
        for value in (
            fetch_cfg.get("account"),
            fetch_cfg.get("account_ref"),
            conn.get("account"),
            conn.get("account_ref"),
        )
        if value is not None
    ]
    if (
        not accounts
        or any(
            not isinstance(value, str) or not value.strip() or value != value.strip()
            for value in accounts
        )
        or len({value.casefold() for value in accounts}) != 1
    ):
        raise PermissionError("selected Google account binding is missing or inconsistent")
    binding = {"account": accounts[0]}
    if handler_path == "connectors.google_calendar":
        calendar_ids = fetch_cfg.get("calendar_ids")
        if (
            not isinstance(calendar_ids, list)
            or len(calendar_ids) != 1
            or not isinstance(calendar_ids[0], str)
            or not calendar_ids[0].strip()
            or calendar_ids[0] != calendar_ids[0].strip()
        ):
            raise PermissionError(
                "selected Calendar scope requires one explicit calendar ID"
            )
        selected_calendar = calendar_ids[0]
        if (
            selected_calendar != "primary"
            and selected_calendar.casefold() != accounts[0].casefold()
        ):
            raise PermissionError(
                "selected Calendar scope cannot prove the credential owner"
            )
        binding["calendar_id"] = selected_calendar
    elif handler_path != "connectors.google_email":
        raise PermissionError("Google health binding is unsupported")
    return binding


def _health_worker_failure(phase: str, exc: BaseException) -> dict[str, Any]:
    return {
        "ok": False,
        "phase": phase,
        "error_class": type(exc).__name__,
        "completed_at": time.monotonic(),
    }


def _health_worker_binding(
    supplied: dict[str, Any], name: str,
) -> dict[str, Any] | None:
    """Reread and compare the complete connector binding at both worker gates."""
    try:
        import yaml

        with open(_CONNECTORS_YAML, encoding="utf-8") as stream:
            registry = yaml.safe_load(stream)
        if not isinstance(registry, dict):
            return None
        current = next(
            (item for item in _normalize_connectors(registry) if item.get("name") == name),
            None,
        )
        return current if current == supplied else None
    except (Exception, SystemExit):
        return None


def _run_health_worker(
    conn: dict[str, Any],
    handler_path: str,
    deadline: float,
    *,
    allow_refresh: bool = True,
) -> dict[str, Any]:
    if time.monotonic() >= deadline:
        raise TimeoutError("shared deadline exhausted")

    from lib.capability_scope import connector_eligibility, connector_surface

    extra_kwargs: dict[str, str] = {}
    name = conn.get("name", "")
    if not isinstance(name, str) or not name:
        return _health_worker_failure("load", PermissionError("connector name is unavailable"))
    google_selection = _google_health_selection(conn, handler_path)
    if google_selection:
        try:
            extra_kwargs = _google_health_binding(conn, handler_path)
        except PermissionError as exc:
            if "provider" in conn and conn.get("provider") != "google":
                return _health_worker_failure(
                    "auth",
                    RuntimeError("selected Google credential binding is unavailable"),
                )
            return _health_worker_failure("binding", exc)

    initial_binding = _health_worker_binding(conn, name)
    if initial_binding is None:
        return _health_worker_failure(
            "binding_changed", PermissionError("connector binding changed")
        )
    _identity, decision = connector_eligibility(
        initial_binding, name=name, host=platform.system(), handler=handler_path,
        surface=connector_surface(initial_binding, name=name), operation="health",
    )
    if decision.status != "available":
        return _health_worker_failure("load", PermissionError(decision.reason))

    try:
        handler = _load_handler(handler_path)
    except BaseException as exc:
        return _health_worker_failure("load", exc)
    if time.monotonic() >= deadline:
        raise TimeoutError("shared deadline exhausted after handler load")

    fetch_cfg = initial_binding.get("fetch", {})
    if not google_selection:
        extra_kwargs = {
            k: v for k, v in fetch_cfg.items() if k not in ("handler", "max_results")
        }

    try:
        current = _health_worker_binding(initial_binding, name)
        if current is None:
            return _health_worker_failure(
                "binding_changed", PermissionError("connector binding changed")
            )
        _identity, auth_decision = connector_eligibility(
            current, name=name, host=platform.system(), handler=handler_path,
            surface=connector_surface(current, name=name), operation="health",
        )
        if auth_decision.status != "available":
            return _health_worker_failure("auth", PermissionError(auth_decision.reason))
        if allow_refresh:
            auth_ctx = load_auth_context(current)
        else:
            auth_ctx = load_auth_context(current, allow_refresh=False)
    except BaseException as exc:
        return _health_worker_failure("auth", exc)
    if time.monotonic() >= deadline:
        raise TimeoutError("shared deadline exhausted after auth")

    try:
        hc_sig = inspect.signature(handler.health_check)
        hc_params = set(hc_sig.parameters)
        has_var_keyword = any(
            p.kind == inspect.Parameter.VAR_KEYWORD
            for p in hc_sig.parameters.values()
        )
        if not has_var_keyword:
            extra_kwargs = {
                k: v for k, v in extra_kwargs.items() if k in hc_params
            }
        if (
            "timeout" in hc_params
            or has_var_keyword
        ):
            extra_kwargs["timeout"] = deadline - time.monotonic()
    except (ValueError, TypeError):
        pass
    if extra_kwargs.get("timeout", 1) <= 0:
        raise TimeoutError("shared deadline exhausted")

    if time.monotonic() >= deadline:
        raise TimeoutError("shared deadline exhausted before probe")
    try:
        with contextlib.redirect_stdout(sys.stderr):
            ok = bool(handler.health_check(auth_ctx, **extra_kwargs))
    except BaseException as exc:
        return _health_worker_failure("probe", exc)
    completed_at = time.monotonic()
    return {
        "ok": ok if completed_at <= deadline else False,
        "phase": "probe",
        "error_class": None if completed_at <= deadline else "TimeoutError",
        "completed_at": completed_at,
    }


def _validate_health_worker_request(
    conn: object,
    handler_path: object,
    allow_refresh: object,
    *,
    selected_surface: object,
) -> tuple[dict[str, Any], str, str]:
    if not isinstance(conn, dict):
        raise PermissionError("health worker connector is invalid")
    if not isinstance(handler_path, str) or not handler_path:
        raise PermissionError("health worker handler is invalid")
    if allow_refresh is not False:
        raise PermissionError("health worker cannot widen the refresh policy")
    if selected_surface not in ("personal", "work"):
        raise PermissionError("health worker connector surface is invalid")
    name = conn.get("name")
    if not isinstance(name, str) or not name:
        raise PermissionError("health worker connector name is invalid")
    health_cfg = conn.get("health_check")
    fetch_cfg = conn.get("fetch")
    if (
        not isinstance(health_cfg, dict)
        or not isinstance(fetch_cfg, dict)
        or health_cfg.get("non_refreshing_auth") is not True
    ):
        raise PermissionError("health worker non-refreshing contract is unavailable")
    from lib.capability_scope import canonical_handler_identity, resolve_capability

    handler_identity = canonical_handler_identity(
        conn, kind="connector", handler=handler_path
    )
    decision = resolve_capability(
        conn,
        kind="connector",
        name=name,
        host=platform.system(),
        surface=selected_surface,
        handler=handler_identity,
    )
    if decision.status != "available":
        raise PermissionError("health worker connector policy is unavailable")
    for binding in (handler_path, health_cfg.get("handler"), fetch_cfg.get("handler")):
        if registration_error := connector_registration_error(name, binding):
            raise PermissionError(registration_error)
    if _google_health_selection(conn, handler_identity):
        _google_health_binding(conn, handler_identity)
    return conn, handler_identity, selected_surface


def _admit_health_worker_request(
    conn: object,
    handler_path: object,
    allow_refresh: object,
    *,
    selected_surface: object,
) -> tuple[dict[str, Any], str, str]:
    supplied, validated_handler, surface = _validate_health_worker_request(
        conn, handler_path, allow_refresh, selected_surface=selected_surface
    )
    name = supplied["name"]
    if not _CONNECTORS_YAML.exists():
        raise PermissionError("health worker connector registry is unavailable")
    current_cfg = load_connectors_config()
    current = next(
        (
            item
            for item in _normalize_connectors(current_cfg)
            if item.get("name") == name
        ),
        None,
    )
    if current is None or current != supplied:
        raise PermissionError("health worker connector binding changed")
    validated_current, current_handler, current_surface = (
        _validate_health_worker_request(
            current, handler_path, allow_refresh, selected_surface=surface
        )
    )
    if current_handler != validated_handler:
        raise PermissionError("health worker connector handler changed")
    return validated_current, current_handler, current_surface


def _health_worker_main() -> int:
    try:
        raw = sys.stdin.buffer.read(2_000_001)
        if len(raw) > 2_000_000:
            raise ValueError("health worker request exceeds input limit")
        request = json.loads(raw.decode("utf-8"))
        conn = request["connector"]
        handler_path = request["handler"]
        deadline = float(request["deadline"])
        allow_refresh = request.get("allow_refresh", True)
        if not math.isfinite(deadline):
            raise ValueError("invalid health worker request")
        selected_surface = request.get("selected_surface")
        conn, handler_path, selected_surface = _admit_health_worker_request(
            conn,
            handler_path,
            allow_refresh,
            selected_surface=selected_surface,
        )
        outcome = _run_health_worker(
            conn, handler_path, deadline, allow_refresh=False,
        )
    except BaseException as exc:
        outcome = _health_worker_failure("request", exc)
    print(_HEALTH_WORKER_PREFIX + json.dumps(outcome, separators=(",", ":")))
    return 0


def _run_health_stage_bounded(
    conn: dict[str, Any],
    handler_path: str,
    deadline: float,
    *,
    allow_refresh: bool = True,
    selected_surface: str = "personal",
) -> tuple[bool, str | None]:
    if time.monotonic() >= deadline:
        return False, "shared deadline exhausted"
    if (
        os.name == "posix"
        and os.environ.get("ARTHA_BOUNDED_PROCESS") == "1"
    ):
        return False, "nested POSIX health worker unavailable"
    try:
        json.dumps(
            {"connector": conn, "handler": handler_path},
            separators=(",", ":"),
        )
    except (TypeError, ValueError):
        return False, f"handler {handler_path} cannot be supervised"
    try:
        conn, handler_path, selected_surface = _validate_health_worker_request(
            conn,
            handler_path,
            allow_refresh,
            selected_surface=selected_surface,
        )
    except BaseException as exc:
        return False, f"request failed ({type(exc).__name__})"
    request = {
        "connector": conn,
        "handler": handler_path,
        "deadline": deadline,
        "allow_refresh": allow_refresh,
        "selected_surface": selected_surface,
    }
    try:
        payload = json.dumps(
            request,
            sort_keys=True,
            separators=(",", ":"),
        ).encode()
    except (TypeError, ValueError):
        return False, f"handler {handler_path} cannot be supervised"

    remaining = deadline - time.monotonic()
    if remaining <= 0:
        return False, "shared deadline exhausted"
    child_env = dict(os.environ)
    child_env["ARTHA_PIPELINE_DEADLINE"] = str(deadline)
    try:
        result = run_bounded(
            [sys.executable, "-B", str(Path(__file__).resolve()), "--health-worker"],
            timeout=remaining,
            deadline=deadline,
            input=payload,
            env=child_env,
            cwd=str(_REPO_ROOT),
            isolate_process_group=True,
        )
    except (subprocess.TimeoutExpired, TimeoutError):
        return False, "shared deadline exhausted"
    except BoundedProcessCleanupError:
        return False, "health worker cleanup could not be verified"
    except (OSError, RuntimeError):
        return False, "health worker launch failed"

    if (
        result.stdout_truncated
        or result.stderr_truncated
        or result.returncode != 0
        or time.monotonic() > deadline
    ):
        return False, "health worker did not finish within the shared deadline"

    prefix_line = next(
        (
            line for line in reversed(result.stdout.decode("utf-8", errors="replace").splitlines())
            if line.startswith(_HEALTH_WORKER_PREFIX)
        ),
        None,
    )
    if prefix_line is None:
        return False, "health worker returned no result"
    try:
        outcome = json.loads(prefix_line.removeprefix(_HEALTH_WORKER_PREFIX))
        completed_at = float(outcome["completed_at"])
        ok = outcome["ok"]
    except (KeyError, TypeError, ValueError, json.JSONDecodeError):
        return False, "health worker returned an invalid result"
    if not math.isfinite(completed_at) or completed_at > deadline:
        return False, "health worker returned a late result"
    if not isinstance(ok, bool):
        return False, "health worker returned an invalid result"
    if ok is True:
        return True, None
    phase = str(outcome.get("phase", "probe"))
    error_class = str(outcome.get("error_class") or "failure")
    if error_class == "AuthorizationRequiredHealthError":
        return False, "authorization required"
    if error_class == "UnsupportedHealthProbeError":
        return False, "non-refreshing health probe unavailable"
    if error_class == "CredentialStoreFull":
        return False, CredentialStoreFull.message
    return False, f"{phase} failed ({error_class})"


def _resolve_health_deadline(deadline: float | None) -> float | None:
    supplied = deadline is not None
    candidate: Any = deadline
    if not supplied:
        candidate = os.environ.get("ARTHA_PIPELINE_DEADLINE")
    if candidate is None:
        return time.monotonic() + _HEALTH_CHECK_TIMEOUT
    try:
        resolved = float(candidate)
    except (TypeError, ValueError):
        return None
    if (
        isinstance(candidate, bool)
        or not math.isfinite(resolved)
    ):
        return None
    return resolved


def run_health_checks(
    cfg: dict[str, Any],
    source_filter: list[str] | None = None,
    verbose: bool = False,
    *,
    deadline: float | None = None,
) -> int:
    """Run health check for all enabled connectors.

    Returns:
        0  all connectors healthy
        1  one or more connectors unhealthy
    """
    resolved_deadline = _resolve_health_deadline(deadline)
    if resolved_deadline is None:
        print("[health] ERROR: invalid shared deadline", file=sys.stderr)
        return 1
    deadline = resolved_deadline

    for conn in _normalize_connectors(cfg):
        if (
            conn.get("health_check") is False
            and (not source_filter or conn.get("name") in source_filter)
        ):
            print(
                f"[health] SKIP {conn.get('name', 'unknown')} — health_check disabled",
                file=sys.stderr,
            )

    connectors = _enabled_connectors(
        cfg, source_filter, write_platform_sentinels=False
    )
    if not connectors:
        print("[pipeline] No connectors enabled.", file=sys.stderr)
        return 1 if source_filter else 0

    results: list[tuple[str, bool]] = []
    binding_refused = False
    for conn in connectors:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            name = conn["name"] if isinstance(conn, dict) else "unknown"
            print(f"[health] ERROR {name}: shared deadline exhausted", file=sys.stderr)
            results.append((name, False))
            continue
        if not isinstance(conn, dict):
            continue
        name = conn["name"]
        health_check_cfg = conn.get("health_check")

        # Explicitly disabled: health_check: false in YAML
        if health_check_cfg is False:
            print(f"[health] SKIP {name} — health_check disabled", file=sys.stderr)
            continue
        current = _current_connector_binding(cfg, name)
        if current is None or current != conn:
            print(
                f"[health] HOLD {name} - binding changed or is unavailable",
                file=sys.stderr,
            )
            continue
        if (
            not isinstance(health_check_cfg, dict)
            or health_check_cfg.get("non_refreshing_auth") is not True
        ):
            print(
                f"[health] HOLD {name} - non-refreshing auth is not declared",
                file=sys.stderr,
            )
            results.append((name, False))
            continue

        handler_path = (
            (health_check_cfg.get("handler") if isinstance(health_check_cfg, dict) else None)
            or conn.get("fetch", {}).get("handler", "")
        )
        if not handler_path:
            print(f"[health] SKIP {name} — no handler defined", file=sys.stderr)
            continue
        from lib.capability_scope import connector_eligibility

        handler_identity, decision = connector_eligibility(
            current,
            name=name,
            host=platform.system(),
            handler=handler_path,
            surface="personal",
            operation="health",
        )
        if decision.status != "available":
            print(f"[health] HOLD {name} — {decision.reason}", file=sys.stderr)
            continue

        ok, health_error = _run_health_stage_bounded(
            current, handler_identity, deadline, allow_refresh=False,
        )
        if health_error is not None:
            print(f"[health] ERROR {name}: {health_error}", file=sys.stderr)
            if health_error == "binding_changed failed (PermissionError)":
                binding_refused = True

        results.append((name, ok))
        status = "✓" if ok else "✗"
        # Always print per-connector status — silence is ambiguous for health gates
        print(f"[health] {status} {name}", file=sys.stderr)

    failed = [name for name, ok in results if not ok]
    incomplete = (
        [name for name in source_filter if name not in {n for n, _ in results}]
        if source_filter
        else []
    )
    if failed or incomplete:
        print(
            f"[health] FAILED: {', '.join(failed + incomplete)}",
            file=sys.stderr,
        )
        return 3 if binding_refused else 1
    if binding_refused:
        return 3
    if not results:
        print("[health] No connectors checked.", file=sys.stderr)
        return 0
    print(f"[health] All {len(results)} connectors healthy.", file=sys.stderr)
    return 0


def _write_health_report(results: list[tuple[str, bool]]) -> None:
    """Append a connector health summary to state/health-check.md."""
    if not _HEALTH_CHECK_MD.exists():
        return
    ts = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
    lines = [f"\n## Connector health — {ts}\n"]
    for name, ok in results:
        mark = "✅" if ok else "❌"
        lines.append(f"- {mark} `{name}`\n")
    try:
        from lib.state_writer import StateWriteConflict, read_versioned, write as state_write

        content, expected_token = read_versioned(_HEALTH_CHECK_MD)
        result = state_write(
            _HEALTH_CHECK_MD,
            content + "".join(lines),
            domain="health-check",
            source="pipeline.health_report",
            expected_token=expected_token,
            pii_check=False,
            snapshot=_HEALTH_CHECK_MD.resolve().is_relative_to(_REPO_ROOT),
        )
        if not result.success:
            print("[pipeline] WARNING: connector health report was not written", file=sys.stderr)
    except (OSError, StateWriteConflict) as exc:
        print(f"[pipeline] WARNING: connector health report refused: {exc}", file=sys.stderr)


# ---------------------------------------------------------------------------
# List connectors
# ---------------------------------------------------------------------------

def list_connectors(cfg: dict[str, Any]) -> None:
    """Print a table of all configured connectors."""
    if cfg.get("_catalog_status") == "unknown":
        reason = cfg.get("_catalog_reason", "catalog unavailable")
        print(f"(connector catalog unknown: {reason})")
        return
    from lib.capability_scope import resolve_capability

    connectors = [
        conn
        for conn in _normalize_connectors(cfg)
        if resolve_capability(
            conn,
            kind="connector",
            name=conn["name"],
            host=platform.system(),
            handler=conn.get("fetch", {}).get("handler", ""),
            surface="personal",
        ).surface == "personal"
    ]
    if not connectors:
        print("(no connectors configured)")
        return
    col_w = max(len(c["name"]) for c in connectors) + 2
    print(f"{'NAME':<{col_w}} {'STATUS':<10} {'PLATFORM':<10} {'TYPE':<20} HANDLER")
    print("-" * 90)
    for conn in connectors:
        enabled = "enabled" if conn.get("enabled", True) else "disabled"
        run_on = conn.get("run_on", "all")
        if isinstance(run_on, list):
            run_on = ",".join(run_on)
        ctype = conn.get("type", "")
        handler = conn.get("fetch", {}).get("handler", "(none)")
        print(f"{conn['name']:<{col_w}} {enabled:<10} {run_on:<10} {ctype:<20} {handler}")


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------

def _default_since(now: datetime | None = None) -> str:
    """Return the default fourteen-day fetch lower bound."""
    dt = (now if now is not None else datetime.now(timezone.utc)) - timedelta(days=14)
    return dt.isoformat()


def _parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    effective = list(sys.argv[1:] if argv is None else argv)
    if any(token == "--catchup" or token.startswith("--catchup=") for token in effective):
        return _parse_catchup_args(effective)
    p = StrictArgumentParser(
        prog="pipeline.py",
        description="Artha declarative connector pipeline — fetch data from all sources.",
    )
    p.add_argument(
        "--since",
        metavar="DATETIME",
        default=None,
        help="ISO-8601 start timestamp (default: 14 days ago)",
    )
    p.add_argument(
        "--source",
        metavar="NAME",
        action="append",
        dest="sources",
        help="Fetch only this connector (repeatable)",
    )
    p.add_argument(
        "--exclude-source",
        metavar="NAME",
        action="append",
        dest="exclude_sources",
        help="Do not fetch this connector (repeatable; applied after --source)",
    )
    p.add_argument(
        "--health",
        action="store_true",
        help="Diagnose from local cached evidence unless --connected is explicit",
    )
    p.add_argument(
        "--connected",
        action="store_true",
        help="Perform one explicitly scoped, non-refreshing connected health check",
    )
    p.add_argument(
        "--confirm-scope",
        action="store_true",
        help="Request native confirmation for one explicit Personal calendar scope",
    )
    p.add_argument(
        "--calendar-id",
        metavar="ID",
        help="Explicit bound calendar ID (requires --confirm-scope and --source google_calendar)",
    )
    p.add_argument(
        "--list",
        action="store_true",
        dest="list_connectors",
        help="List all configured connectors",
    )
    p.add_argument(
        "--dry-run",
        action="store_true",
        help="Show the local connector catalog without auth or fetch",
    )
    p.add_argument(
        "--verbose", "-v",
        action="store_true",
        help="Verbose logging to stderr",
    )
    p.add_argument(
        "--output", "-o",
        metavar="PATH",
        default=None,
        help="Atomic JSONL snapshot in the machine-local directory; relative paths start there, not in the checkout",
    )
    p.add_argument(
        "--force-wave0",
        action="store_true",
        dest="force_wave0",
        help="Bypass Wave 0 gate for this session only (requires --justification)",
    )
    p.add_argument(
        "--justification",
        metavar="REASON",
        default=None,
        help="Override justification string required when using --force-wave0",
    )
    p.set_defaults(resume=False, run_id=None, run_authority=None)
    p.add_argument(
        "--mode",
        choices=["standard", "digest"],
        default="standard",
        help="'digest' generates a scheduled lightweight brief from plaintext state (no LLM, no vault)",
    )
    p.add_argument(
        "--skip-vault",
        action="store_true",
        dest="skip_vault",
        help="Exclude vault-encrypted domains (finance, immigration, health, home). Used with --mode=digest.",
    )
    args = p.parse_args(argv)
    if args.connected and (not args.health or not args.sources):
        p.error("--connected requires --health and an explicit --source")
    if args.force_wave0 and not args.justification:
        p.error("--force-wave0 requires --justification")
    if args.output:
        path = Path(args.output).expanduser()
        if path.is_absolute() and not path.is_relative_to(local_dir_path()):
            p.error("ERROR: --output path refused")
        if ".." in path.parts:
            p.error("ERROR: --output path refused")
    return args


def _parse_catchup_args(argv: list[str]) -> argparse.Namespace:
    p = StrictArgumentParser(prog="pipeline.py --catchup")
    p.add_argument("--catchup", choices=("start", "write", "finish"), required=True)
    p.add_argument("--run-id")
    p.add_argument("--target")
    p.add_argument("--expected-revision")
    p.add_argument("--input")
    p.add_argument("--edit", action="store_true", help="input holds FIND blocks, not the whole file")
    p.add_argument("--briefing")
    p.add_argument("--take-over", action="store_true")
    args = p.parse_args(argv)
    if args.edit and args.catchup != "write":
        p.error("--edit belongs to write")
    if args.catchup == "start":
        if any((args.run_id, args.target, args.expected_revision, args.input, args.briefing)):
            p.error("start accepts only --take-over")
    elif args.catchup == "write":
        if not args.run_id or not args.target or args.briefing or args.take_over:
            p.error("write requires --run-id and --target and accepts only --expected-revision, --input and --edit")
        target = Path(args.target)
        if (target.is_absolute() or ".." in target.parts or len(target.parts) < 2
                or target.parts[0] != "state" or "work" in target.parts[1:-1]
                or target.name.startswith(".") or target.suffix not in {".md", ".age", ".yaml", ".yml", ".json"}):
            p.error("--target must stay inside state/")
        if args.run_id and (Path(args.run_id).name != args.run_id or args.run_id in {".", ".."}):
            p.error("--run-id is invalid")
        if args.input:
            path = Path(args.input).expanduser()
            if (args.target.endswith(".age") or ".." in path.parts or not path.is_absolute()
                    or path.parent != (local_dir_path() / "catchup" / args.run_id).absolute()):
                p.error("--input must stay in the run folder")
    elif not args.run_id or not args.briefing or any(
        (args.target, args.expected_revision, args.input, args.take_over)
    ):
        p.error("finish requires --run-id and --briefing")
    if args.catchup == "finish":
        if Path(args.run_id).name != args.run_id or args.run_id in {".", ".."}:
            p.error("--run-id is invalid")
        path = Path(args.briefing).expanduser()
        if (not path.is_absolute() or ".." in path.parts
                or path.parent != (local_dir_path() / "catchup" / args.run_id).absolute()):
            p.error("--briefing must stay in the run folder")
    if args.expected_revision is not None and (
        args.expected_revision != "" and (
            len(args.expected_revision) not in (12, 64)
            or any(char not in "0123456789abcdef" for char in args.expected_revision)
        )
    ):
        p.error("--expected-revision is invalid")
    return args


def _dispatch_catchup(args: argparse.Namespace) -> int:
    from lib import catchup
    from catchup_core.session_lock import SessionBusy
    from lib.light_mode import host_id
    try:
        with contextlib.redirect_stdout(sys.stderr):
            if args.catchup == "start":
                for attempt in range(20):
                    try:
                        result = catchup.start(take_over=args.take_over)
                        break
                    except SessionBusy:
                        if attempt == 19:
                            import handoff
                            try:
                                owner = handoff.active_pending()
                            except (OSError, ValueError):
                                owner = None
                            owner = owner or {"host": host_id()}
                            result = {"outcome": "read_only", "owner": owner,
                                      "reason": "another Catch-up owns this slot",
                                      "action": "retry start after the current Catch-up finishes"}
                            break
                        time.sleep(0.25)
            elif args.catchup == "write":
                result = catchup.write(run_id=args.run_id, target=args.target,
                                       expected_revision=args.expected_revision, input_path=args.input,
                                       edit=args.edit)
            else:
                result = catchup.finish(run_id=args.run_id, briefing=args.briefing)
    except Exception as exc:
        result = {"outcome": "error", "reason": str(exc)}
    return _catchup_result(result)


def _catchup_result(result) -> int:
    if not isinstance(result, dict):
        result = {"outcome": "error", "reason": "Catch-up step returned no result"}
    print(json.dumps(result, ensure_ascii=False))
    return {"ready": 0, "saved": 0, "unchanged": 0, "completed": 0,
            "refused": 20, "uncertain": 30, "error": 1}.get(result.get("outcome"), 3)


def _freeze_gmail_run(run_id: str, connectors: list, start: str | None, end: str) -> None:
    """Gmail reads only inside a recorded run and mail window; without this its own check refuses every listing."""
    gmail = next((conn for conn in connectors if conn.get("name") == "gmail"), None)
    if gmail is None or start is None or not isinstance((gmail.get("fetch") or {}).get("admission"), Mapping):
        return
    from connectors.google_email import publish_run_plan
    from lib.connector_coverage import CoverageStore
    try:
        store = CoverageStore()
        if not store.publish_current_run_id(run_id, 1, expected_claim=store.run_identity_state()):
            raise OSError("the run identity could not be recorded")
        publish_run_plan(_current_connector_binding({}, "gmail")["fetch"], start, end, expected_claim=(run_id, 1))
    except (OSError, PermissionError, ValueError, KeyError, TypeError) as exc:
        print(f"[pipeline] WARNING gmail: mail window not recorded ({exc})", file=sys.stderr)


def _skipped_personal_connectors(cfg: dict[str, Any], fetched: set) -> dict[str, dict]:
    """Personal fetch Connectors this run leaves out, each with why."""
    from lib.capability_scope import connector_eligibility, connector_surface

    skipped = {}
    for conn in _normalize_connectors(cfg):
        name = conn["name"]
        if name in fetched or connector_surface(conn, name=name) != "personal":
            continue
        _identity, decision = connector_eligibility(
            conn, name=name, host=platform.system(), handler=(conn.get("fetch") or {}).get("handler", ""),
            surface="personal", operation="fetch",
        )
        if decision.operation not in (None, "fetch", "unknown"):
            continue
        run_on = conn.get("run_on", "all")
        if not conn.get("enabled", True) or decision.status == "disabled":
            status = "disabled"
        elif decision.status == "held":
            status = "held"
        elif run_on != "all" and platform.system().lower() not in ([run_on] if isinstance(run_on, str) else run_on):
            status = "platform_skipped"
        else:
            continue
        skipped[name] = {"status": status}
    return skipped


def collect(run) -> dict:
    from lib.connector_coverage import fetch_starts, latest_completed, shared_history

    run_id = run.get("run_id")
    fetch_end = run.get("fetch_end_utc")
    if not isinstance(run_id, str) or not run_id or not isinstance(fetch_end, str):
        raise ValueError("collection requires a run id and fetch end")
    end = _parse_aware_datetime(fetch_end, "fetch end")
    history = shared_history()
    previous = fetch_starts(history, fetch_end)
    cfg = load_connectors_config()
    connectors = _enabled_connectors(cfg, None, None, write_platform_sentinels=False)
    default = (end - timedelta(days=14)).isoformat(timespec="seconds").replace("+00:00", "Z")
    positions = {conn["name"]: previous.get(conn["name"], default) for conn in connectors}
    skipped = _skipped_personal_connectors(cfg, set(positions))
    blind = [
        f"{name}: before {start} not covered"
        for name, start in positions.items()
        if name not in previous or _parse_aware_datetime(previous[name], "prior fetch position") < (
            end - timedelta(days=30)
        )
    ]
    run_dir = Path(run.get("run_dir") or (local_dir_path() / "catchup" / run_id)).expanduser()
    run_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
    evidence = run_dir / "evidence.jsonl"
    if not evidence.exists():
        from lib.state_writer import write_atomic
        if not write_atomic(evidence, "", durable=True).success:
            raise OSError("collection evidence unavailable")
    from lib.local_paths import pipeline_authorization_allowed
    if not pipeline_authorization_allowed(cfg):
        reason = "authorization source revoked or unavailable"
        return {"evidence_path": str(evidence),
                "results": {**{name: {"status": "failed", "held": 0, "error": reason, "since": start}
                               for name, start in positions.items()}, **skipped},
                "blind": [f"{name}: {reason}" for name in positions]}
    captured = {}
    _freeze_gmail_run(run_id, connectors, positions.get("gmail"), fetch_end)
    since = min(positions.values(), default=default)
    with contextlib.redirect_stdout(io.StringIO()):
        _plain_collect(cfg, since, None, None, evidence, False, None,
                       collection_result=captured, fetch_positions=positions, fetch_end=fetch_end,
                       gmail_store_full=run.get("gmail_store_full") is True)
    held_senders = []
    if positions.get("gmail"):
        from connectors.google_email import held_senders as gmail_held_senders
        held_senders = gmail_held_senders()
    raw_results = captured.get("runs", captured.get("results", ()))
    if isinstance(raw_results, Mapping):
        results = dict(raw_results)
    else:
        results = {
            (item.get("connector") if isinstance(item, Mapping) else item.connector): item
            for item in raw_results
        }
    for name, start in positions.items():
        if name not in results:
            results[name] = {"status": "failed", "held": 0, "error": "not collected", "since": start}
        result = results[name]
        if not _position_complete_for_collection(name, result):
            scopes = result.get("scopes", ()) if isinstance(result, Mapping) else result.scopes
            status = result.get("status") if isinstance(result, Mapping) else None
            if status == "capped" or any(
                    (scope.get("status") if isinstance(scope, Mapping) else scope.status) == "truncated"
                    for scope in scopes):
                blind.append(f"{name}: capped; behind since {start}")
            else:
                detail = result.get("error") or result.get("status") if isinstance(result, Mapping) else result.describe()
                blind.append(f"{name}: {detail}")
    if held_senders and isinstance(results.get("gmail"), dict):
        results["gmail"]["held_senders"] = held_senders
    if latest_completed(history) is None:
        blind = list(dict.fromkeys(blind))
    results.update(skipped)
    return {"evidence_path": str(evidence), "results": results, "blind": blind}


def _position_complete_for_collection(name, result) -> bool:
    from lib.connector_coverage import _position_complete
    return _position_complete(name, result)


def _briefing_private_root() -> Path:
    return local_dir_path()


def _ingest_pending_briefs() -> None:
    """Legacy staging is no longer consumed."""


def _cmd_archive_brief(raw_path: str) -> int:
    """Archive a briefing draft to briefings/YYYY-MM-DD.md.

    Legacy staging cannot authorize archive access.

    Returns:
        0 — ok or skipped
        1 — archive save error
        2 — security violation (path traversal / absolute path)
        3 — unowned or unverified draft; owner review required
    """
    import json as _json  # noqa: PLC0415

    # ── Security: path-traversal guard ───────────────────────────────────
    # Must be a relative path inside tmp/
    if (
        raw_path.startswith("/")
        or raw_path.startswith("\\")
        or (len(raw_path) >= 2 and raw_path[1] == ":")  # Windows absolute (C:\...)
        or not raw_path.startswith("tmp/")
        or ".." in raw_path.replace("\\", "/").split("/")
    ):
        result = {"status": "failed", "error": "path must be inside tmp/"}
        print(_json.dumps(result))
        return 2

    draft_path = _REPO_ROOT / raw_path

    if (
        (_REPO_ROOT / "tmp").is_symlink() or draft_path.is_symlink()
        or not draft_path.resolve().is_relative_to((_REPO_ROOT / "tmp").resolve())
    ):
        result = {"status": "failed", "error": "path must be inside tmp/"}
        print(_json.dumps(result))
        return 2
    print(_json.dumps({"status": "failed", "error": "owner review required"}))
    return 3


# ---------------------------------------------------------------------------
# Digest brief engine (F-D1) — plaintext state only, no LLM, no vault
# ---------------------------------------------------------------------------

_VAULT_DOMAINS = frozenset({"immigration", "finance", "health", "home"})
_DIGEST_LOCK = default_installation_dir() / "scheduled-brief.lock"
_DIGEST_STALE_SECS = 7200  # 2 hours


def _digest_append_audit(line: str) -> None:
    """Best-effort append to state/audit.md; never raises."""
    from lib.local_paths import audit_log_path
    try:
        audit = audit_log_path(_REPO_ROOT)
        with audit.open("a", encoding="utf-8") as fh:
            fh.write(line + "\n")
    except Exception:  # noqa: BLE001
        pass


def _digest_open_items(today: str) -> str:
    """Return markdown section listing P0/P1 open items due today or overdue."""
    import re as _re
    path = _REPO_ROOT / "state" / "open_items.md"
    if not path.exists():
        return ""
    text = path.read_text(encoding="utf-8")
    # Split into item blocks on leading "- id:"
    blocks = _re.split(r"\n(?=- id:)", text)
    urgent = []
    for block in blocks:
        pri = _re.search(r"priority:\s*(P\d)", block)
        dl = _re.search(r"deadline:\s*(\d{4}-\d{2}-\d{2})", block)
        status = _re.search(r"status:\s*(\w+)", block)
        desc = _re.search(r'description:\s*"?(.+?)"?\s*$', block, _re.MULTILINE)
        if not (pri and dl and status):
            continue
        if status.group(1) != "open":
            continue
        if pri.group(1) in ("P0", "P1") and dl.group(1) <= today:
            label = "🔴 OVERDUE" if dl.group(1) < today else "🟡 DUE TODAY"
            summary = desc.group(1)[:120] if desc else "(no description)"
            urgent.append(f"- **[{pri.group(1)}]** {label} ({dl.group(1)}): {summary}")
    if not urgent:
        return "## Open Items\n_No P0/P1 items due today or overdue._"
    return "## Open Items\n" + "\n".join(urgent)


def _digest_goals() -> str:
    """Return markdown section showing active goal sprints."""
    import re as _re
    path = _REPO_ROOT / "state" / "goals.md"
    if not path.exists():
        return ""
    text = path.read_text(encoding="utf-8")
    # Find active goals with a sprint block
    active = _re.findall(
        r"- id: (G-\d+).*?title: ([^\n]+).*?status: active.*?(?:sprint:.*?status: active.*?(?:end_date: (\S+))?)?",
        text, _re.DOTALL
    )
    if not active:
        return "## Goals\n_No active sprints._"
    lines = []
    for gid, title, end in active[:5]:
        end_str = f" (ends {end})" if end else ""
        lines.append(f"- **{gid}** {title.strip()}{end_str}")
    return "## Goals\n" + "\n".join(lines)


def _digest_calendar() -> str:
    """Return markdown section with next-48h events from state/calendar.md."""
    path = _REPO_ROOT / "state" / "calendar.md"
    if not path.exists():
        return ""
    text = path.read_text(encoding="utf-8")
    # Extract last_updated to check staleness
    import re as _re
    updated = _re.search(r"last_updated:\s*\"?(\d{4}-\d{2}-\d{2})", text)
    if updated:
        return f"## Calendar\n_Calendar state last updated {updated.group(1)} — run connector to refresh._"
    return ""


def _digest_health_summary() -> str:
    """Return one-line health summary from state/health-check.md frontmatter."""
    import re as _re
    path = _REPO_ROOT / "state" / "health-check.md"
    if not path.exists():
        return ""
    text = path.read_text(encoding="utf-8")
    catchup = _re.search(r"catch_up_count:\s*(\d+)", text)
    last = _re.search(r"last_catch_up:\s*\"?(\d{4}-\d{2}-\d{2})", text)
    if catchup and last:
        return f"## Health\n_Total catch-ups: {catchup.group(1)}. Last: {last.group(1)}._"
    return ""


def _run_digest_mode() -> int:
    """Generate a scheduled digest brief from plaintext state. Always returns 0."""
    import datetime as _dt
    import shutil
    import subprocess

    today = _dt.date.today().isoformat()
    now_iso = _dt.datetime.now(_dt.timezone.utc).isoformat()
    digest_path = _REPO_ROOT / "briefings" / f"{today}-digest.md"

    # Idempotency: one digest per day
    if digest_path.exists():
        _digest_append_audit(f"{today} | digest | status=skipped | reason=already_exists")
        return 0

    # Stale-lock eviction then exclusive-create lock
    _DIGEST_LOCK.parent.mkdir(parents=True, exist_ok=True)
    if _DIGEST_LOCK.exists():
        import time as _time
        age = _time.time() - _DIGEST_LOCK.stat().st_mtime
        if age > _DIGEST_STALE_SECS:
            _DIGEST_LOCK.unlink(missing_ok=True)
        else:
            _digest_append_audit(f"{today} | digest | status=skipped | reason=lock_held")
            return 0
    try:
        open(_DIGEST_LOCK, "x").close()  # atomic exclusive create
    except FileExistsError:
        _digest_append_audit(f"{today} | digest | status=skipped | reason=lock_contention")
        return 0

    try:
        sections = [
            s for s in [
                _digest_open_items(today),
                _digest_goals(),
                _digest_calendar(),
                _digest_health_summary(),
            ] if s
        ]
        footer = (
            "\n---\n_Vault-encrypted domains (finance, immigration, health, home) "
            "not included — run `brief` for the full briefing._\n"
        )
        content = (
            f"---\nbriefing_format: digest\ngenerated_at: {now_iso}\n---\n\n"
            f"# Artha Digest — {today}\n\n"
            + ("\n\n".join(sections) if sections else "_No items found._")
            + footer
        )
        digest_path.write_text(content, encoding="utf-8")

        # Desktop copy for visibility on wake
        desktop = Path.home() / "Desktop" / f"Artha-Brief-{today}.md"
        try:
            shutil.copy2(digest_path, desktop)
        except Exception:  # noqa: BLE001
            pass

        # macOS notification
        try:
            subprocess.run(
                ["osascript", "-e", 'display notification "Morning brief ready" with title "Artha"'],
                timeout=5, check=False,
            )
        except Exception:  # noqa: BLE001
            pass

        _digest_append_audit(
            f"{today} | digest | status=ok | sections={len(sections)} | path={digest_path.name}"
        )
    except Exception as exc:  # noqa: BLE001
        _digest_append_audit(f"{today} | digest | status=error | error={exc!r:.200}")
    finally:
        _DIGEST_LOCK.unlink(missing_ok=True)

    return 0  # launchd must not retry


def main(argv: list[str] | None = None) -> int:
    effective_argv = sys.argv[1:] if argv is None else argv
    if effective_argv == ["--health-worker"]:
        return _health_worker_main()
    if effective_argv and effective_argv[0] == "--archive-brief":
        if len(effective_argv) != 2:
            print("ERROR: --archive-brief requires one draft path", file=sys.stderr)
            return 2
        return _cmd_archive_brief(effective_argv[1])
    try:
        args = _parse_args(effective_argv)
    except SystemExit as exc:
        if exc.code == 0:
            raise
        return int(exc.code)
    if getattr(args, "catchup", None):
        return _dispatch_catchup(args)
    if (args.calendar_id is not None or args.confirm_scope) and (
        args.calendar_id is None or not args.confirm_scope or args.sources != ["google_calendar"]
    ):
        print("ERROR: --calendar-id requires --confirm-scope and exactly --source google_calendar", file=sys.stderr)
        return 2
    if _reject_digest_passive(args):
        print(
            "ERROR: --mode=digest cannot be combined with passive or preview flags",
            file=sys.stderr,
        )
        return 2
    if _is_passive_route(args):
        return _main(args)
    try:
        from _bootstrap import reexec_in_venv
        reexec_in_venv()
    except ImportError:
        pass
    try:
        with writer_fence(_REPO_ROOT):
            return _main(args)
    except SessionBusy as exc:
        print(f'REFUSED: {exc}', file=sys.stderr)
        return 3


def _is_passive_route(args: argparse.Namespace) -> bool:
    """Return whether startup must avoid writer initialization."""
    return bool(args.list_connectors or args.dry_run or args.health)


def _reject_digest_passive(args: argparse.Namespace) -> bool:
    """Reject ambiguous digest combinations before initialization or dispatch."""
    read_only = os.environ.get("ARTHA_PREFLIGHT_READ_ONLY") == "1"
    return bool(
        args.mode == "digest"
        and (args.list_connectors or args.health or args.dry_run or read_only)
    )




def _is_catalog_route(args: argparse.Namespace) -> bool:
    """Return whether config loading may honestly report an unknown catalog."""
    return bool(args.list_connectors or args.dry_run)


def _load_connectors_for_route(args: argparse.Namespace) -> dict[str, Any]:
    """Preserve simple test doubles while enabling bare-interpreter catalogs."""
    try:
        if _is_catalog_route(args):
            parameters = inspect.signature(load_connectors_config).parameters
            if "allow_unknown" in parameters or any(
                parameter.kind == inspect.Parameter.VAR_KEYWORD
                for parameter in parameters.values()
            ):
                return load_connectors_config(allow_unknown=True)
        return load_connectors_config()
    except ValueError as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        sys.exit(2)


def _passive_health_report(source_filter: list[str] | None) -> int:
    from preflight.passive_checks import run_passive_checks

    checks = run_passive_checks(_REPO_ROOT)
    selected = set(source_filter or ())
    for check in checks:
        if (
            selected
            and check.name == "cached connector evidence"
            and check.passed
        ):
            reason = check.reason or check.message
            check.reason = reason
    report = {
        "mode": "local",
        "write_authorized": False,
        "connectivity": "unknown",
        "health": "cached evidence only; nothing checked",
        "scope": list(source_filter or []),
        "pre_flight_ok": all(
            check.passed
            for check in checks
            if check.severity == "P0" and check.status != "not_applicable"
        ),
        "checks": [
            {
                "name": check.name,
                "severity": check.severity,
                "passed": check.passed,
                "message": check.message,
                "status": check.status,
                "reason": check.reason or check.message,
                "observed_at": check.observed_at,
            }
            for check in checks
        ],
    }
    print(json.dumps(report, indent=2))
    return 0 if report["pre_flight_ok"] else 1





def _main(argv: list[str] | argparse.Namespace | None = None) -> int:
    try:
        args = argv if isinstance(argv, argparse.Namespace) else _parse_args(argv)
    except SystemExit as exc:
        if exc.code == 0:
            raise
        return int(exc.code)
    if getattr(args, "catchup", None):
        return _dispatch_catchup(args)
    calendar_id = getattr(args, "calendar_id", None)
    if (calendar_id is not None or args.confirm_scope) and (
        (calendar_id is not None and not args.confirm_scope)
        or (args.confirm_scope and calendar_id is None)
        or args.sources != ["google_calendar"]
    ):
        print(
            "ERROR: --calendar-id requires --confirm-scope and exactly --source google_calendar",
            file=sys.stderr,
        )
        return 2
    if _reject_digest_passive(args):
        print(
            "ERROR: --mode=digest cannot be combined with passive or preview flags",
            file=sys.stderr,
        )
        return 2

    # F-D1: digest mode bypasses the full connector pipeline
    if args.mode == "digest":
        return _run_digest_mode()

    if args.dry_run:
        list_connectors(_load_connectors_for_route(args))
        return 0
    if args.connected and not args.health:
        print("ERROR: --connected is valid only with --health", file=sys.stderr)
        return 2
    if args.connected and not args.sources:
        print(
            "ERROR: --connected requires an explicit --source",
            file=sys.stderr,
        )
        return 2
    if args.health and not args.connected:
        return _passive_health_report(args.sources)

    if args.list_connectors:
        cfg = _load_connectors_for_route(args)
        list_connectors(cfg)
        return 0

    if args.health:
        cfg = _load_connectors_for_route(args)
        if cfg.get("_catalog_status") == "unknown":
            reason = cfg.get("_catalog_reason", "catalog unavailable")
            print(
                f"ERROR: health catalog unknown; nothing checked ({reason})",
                file=sys.stderr,
            )
            return 1
        return run_health_checks(cfg, source_filter=args.sources, verbose=args.verbose)

    output_path: Path | None = None
    if args.output:
        try:
            output_path = _validate_output_path(args.output, _REPO_ROOT)
        except ValueError:
            print("ERROR: --output path refused", file=sys.stderr)
            return 2
        print(f"[pipeline] --output: {_output_locator(output_path)}", file=sys.stderr)

    if args.force_wave0 and not args.justification:
        print("ERROR: --force-wave0 requires --justification '<reason>'", file=sys.stderr)
        return 2

    cfg = _load_connectors_for_route(args)
    if not _selected_connectors(cfg, args.sources, args.exclude_sources):
        print("ERROR: no connectors match the requested source selection", file=sys.stderr)
        return 2
    coverage_run_id = args.run_id if args.resume else None

    pipeline_exit.start()
    return run_pipeline(
        cfg,
        since=args.since,
        source_filter=args.sources,
        dry_run=args.dry_run,
        verbose=args.verbose,
        output_path=output_path,
        force_wave0_justification=args.justification if args.force_wave0 else None,
        resume=args.resume,
        resume_authority=args.run_authority if args.resume else None,
        exclude_sources=args.exclude_sources,
        confirm_scope=args.confirm_scope,
        calendar_id=calendar_id,
        scope_verifier=getattr(args, "scope_verifier", None),
        owner_os_account=getattr(args, "owner_os_account", ""),
        coverage_run_id=coverage_run_id,
        ingest_briefs=not _is_passive_route(args),
        managed=bool(args.confirm_scope or args.resume),
    )


if __name__ == "__main__":
    sys.exit(pipeline_exit.run(main))
