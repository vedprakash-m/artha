#!/usr/bin/env python3
# pii-guard: ignore-file — infrastructure module, no personal data
"""
scripts/checkpoint.py — Step checkpoint tracking for crash recovery.

Writes a lightweight JSON marker to ``tmp/.checkpoint.json`` after each
major workflow step.  On session start, the workflow reads this file to
determine whether a previous session can be resumed from the last
successful step.

Checkpoint file schema:
    {
        "last_step": 4,
        "timestamp": "2000-01-01T09:00:00+00:00",
        "email_count": 0,           # optional per-step metadata
        ...
    }

Checkpoints are ephemeral (stored in ``tmp/``), cleaned at Step 18 by the
``clear_checkpoint()`` call in ``config/workflow/finalize.md``.  Stale
checkpoints older than ``_MAX_AGE_HOURS`` are silently ignored so that
a new session always starts fresh after a reasonable delay.

Inspired by LangGraph's ``StateGraph`` checkpoint — each node writes state
after execution.  On failure, ``graph.resume(checkpoint_id)`` restarts
from the last successful node without re-executing completed steps.  We
use the simpler "implicit checkpoint" pattern: if ``tmp/.checkpoint.json``
exists and is fresh, prompt the user to resume.

Phase 4 of the Agentic Intelligence Improvement Plan.

Usage:
    from checkpoint import read_checkpoint, write_checkpoint, clear_checkpoint
    from pathlib import Path

    # After Step 4 completes:
    write_checkpoint(Path("."), 4, email_count=42)

    # At session start:
    cp = read_checkpoint(Path("."))
    if cp:
        print(f"Resumable session found — last completed Step {cp['last_step']}")

Config flag: harness.agentic.checkpoints.enabled (default: true)
When disabled, write_checkpoint() is a no-op and read_checkpoint() always
returns None.

"""
from __future__ import annotations

import copy
import hashlib
import json
import os
import secrets
import sqlite3
import stat
import subprocess
import threading
import time
from collections.abc import Callable
from contextlib import contextmanager, nullcontext
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import sys
_scripts_dir = str(Path(__file__).resolve().parent)
if _scripts_dir not in sys.path:
    sys.path.insert(0, _scripts_dir)  # lets `from lib...` resolve when imported as scripts.checkpoint
_lib_dir = str(Path(__file__).resolve().parent / "lib")
if _lib_dir not in sys.path:
    sys.path.insert(0, _lib_dir)
from state_writer import write_atomic as _write_atomic  # noqa: PLC0415
from lib.local_paths import local_dir, pipeline_checkpoint_path
from catchup_core.session_lock import SessionBusy, publication_fence, publication_fences

_CHECKPOINT_FILE = "tmp/.checkpoint.json"
_MAX_AGE_HOURS = 4  # Fallback — configurable via harness.agentic.checkpoints.stale_hours
_PROJECT_ROOT = Path(__file__).resolve().parent.parent
_held_checkpoints = threading.local()


class PipelineCheckpointError(RuntimeError):
    """A durable Pipeline progress operation could not be completed."""


class PipelineCheckpointUnavailable(PipelineCheckpointError):
    """Progress is missing or cannot be verified."""


class PipelineCheckpointUncertain(PipelineCheckpointUnavailable):
    """A record was replaced but its content could not be verified; leave it alone."""


class PipelineCheckpointConflict(PipelineCheckpointError):
    """Progress no longer matches the caller's claim."""


def _new_record(record: Any) -> dict[str, Any]:
    if not isinstance(record, dict) or type(record.get("schema")) is not int or record["schema"] != 2:
        raise PipelineCheckpointUnavailable("Catch-up progress has an unsupported schema")
    if not isinstance(record.get("run_id"), str) or not record["run_id"]:
        raise PipelineCheckpointUnavailable("Catch-up progress has no run ID")
    for key in ("start_digests", "start_refs", "writes", "connectors"):
        if not isinstance(record.get(key), dict):
            raise PipelineCheckpointUnavailable(f"Catch-up progress has invalid {key}")
    for key in ("host", "started_utc", "local_date", "timezone", "fetch_end_utc"):
        if not isinstance(record.get(key), str) or not record[key]:
            raise PipelineCheckpointUnavailable(f"Catch-up progress has invalid {key}")
    if not isinstance(record.get("warnings"), list):
        raise PipelineCheckpointUnavailable("Catch-up progress has invalid warnings")
    return record


def _current_record(path: Path) -> dict[str, Any] | None:
    try:
        raw = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return None
    except OSError as exc:
        raise PipelineCheckpointUnavailable("Catch-up progress is unreadable") from exc
    try:
        return _new_record(json.loads(raw))
    except (ValueError, UnicodeError) as exc:
        raise PipelineCheckpointUnavailable("Catch-up progress is malformed") from exc


def current_run() -> dict[str, Any] | None:
    path = _pipeline_path(None)
    with _checkpoint_fence(path, shared=True):
        return _current_record(path)


def require_current(run_id: str) -> dict[str, Any]:
    record = current_run()
    if record is None or not isinstance(run_id, str) or record.get("run_id") != run_id:
        raise PipelineCheckpointConflict("a newer Catch-up replaced this one")
    from handoff import pending_owner
    owner = pending_owner()
    if owner is not None and owner.get("run_id") != run_id:
        raise PipelineCheckpointConflict("a newer Catch-up replaced this one")
    return record


def open_run(record: dict[str, Any]) -> dict[str, Any]:
    """Replace the slot atomically; only a settled or empty run may precede it."""
    path = _pipeline_path(None)
    with _checkpoint_fence(path):
        if _current_record(path) is not None:
            raise PipelineCheckpointConflict("Another Catch-up owns this slot")
        return _publish_pipeline_record(path, _new_record(record))


def update_run(run_id: str, change: Callable[[dict[str, Any]], None]) -> dict[str, Any]:
    path = _pipeline_path(None)
    with _checkpoint_fence(path):
        record = _current_record(path)
        if record is None or record.get("run_id") != run_id:
            raise PipelineCheckpointConflict("a newer Catch-up replaced this one")
        change(record)
        return _publish_pipeline_record(path, record)


def close_run(run_id: str) -> None:
    from lib.state_writer import _fsync_directory
    path = _pipeline_path(None)
    with _checkpoint_fence(path):
        record = _current_record(path)
        if record is None or record.get("run_id") != run_id:
            raise PipelineCheckpointConflict("a newer Catch-up replaced this one")
        path.unlink()
        _fsync_directory(path.parent)


def set_aside() -> Path | None:
    from lib.state_writer import _fsync_directory
    path = _pipeline_path(None)
    with _checkpoint_fence(path):
        if not path.exists():
            return None
        try:
            _current_record(path)
            return None
        except PipelineCheckpointUnavailable:
            destination = path.with_name(
                f"pipeline-checkpoint.set-aside-{datetime.now(timezone.utc).strftime('%Y%m%d%H%M%S%f')}.json"
            )
            path.replace(destination)
            _fsync_directory(path.parent)
            return destination


def record_write(run_id: str, target: str, *, intent_sha: str | None = None,
                 before_sha: str | None = None, result: str | None = None,
                 revision: str | None = None,
                 prior_refusal: dict[str, str] | None = None) -> dict[str, Any]:
    """Persist one file independently; a second write replaces only that file."""
    if not isinstance(target, str) or not target:
        raise ValueError("Catch-up write target is invalid")
    if result not in {None, "intent", "saved", "unchanged", "refused", "uncertain",
                      "not saved", "outside change kept", "hold; restore this file"}:
        raise ValueError("Catch-up write result is invalid")
    def change(record: dict[str, Any]) -> None:
        entry = record["writes"].setdefault(target, {})
        if intent_sha is not None:
            entry["intent_sha"] = intent_sha
        if before_sha is not None:
            entry["before_sha"] = before_sha
        if result is not None:
            entry["result"] = result
        if result == "intent":
            entry["prior_refusal"] = prior_refusal
        if revision is not None:
            entry["revision"] = revision
    return update_run(run_id, change)


_PIPELINE_PHASES = (
    "collecting", "evidence_ready", "publishing", "composed", "staged",
    "archived", "protected", "completed",
)
_PIPELINE_TRANSITIONS = dict(zip(_PIPELINE_PHASES, _PIPELINE_PHASES[1:]))
_PIPELINE_RECORD_PHASES = _PIPELINE_PHASES + ("cancelled",)


@contextmanager
def _checkpoint_fence(path: Path, *, shared: bool = False):
    identity = os.path.normcase(str(path.absolute()))
    held = getattr(_held_checkpoints, "held", None)
    if held is None:
        held = _held_checkpoints.held = {}
    if identity in held:
        if not shared and not held[identity]:
            raise SessionBusy("cannot upgrade a shared checkpoint fence")
        yield
        return
    for attempt in range(100):
        fence = publication_fence(path, shared=shared)
        try:
            fence.__enter__()
        except SessionBusy:
            if attempt == 99:
                raise
            threading.Event().wait(.01)
        else:
            held[identity] = not shared
            try:
                yield
            finally:
                del held[identity]
                fence.__exit__(None, None, None)
            return


def _pipeline_path(path: Path | None) -> Path:
    canonical = pipeline_checkpoint_path().absolute()
    target = Path(path) if path is not None else canonical
    try:
        if target.resolve() != canonical.resolve() or canonical != canonical.resolve():
            raise PipelineCheckpointUnavailable("Pipeline checkpoint containment is unsafe")
        try:
            info = target.lstat()
            if stat.S_ISLNK(info.st_mode) or getattr(info, "st_file_attributes", 0) & 0x400:
                raise PipelineCheckpointUnavailable("Pipeline checkpoint containment is unsafe")
        except FileNotFoundError:
            pass
    except OSError as exc:
        raise PipelineCheckpointUnavailable("Pipeline checkpoint containment is unavailable") from exc
    return target


def _continuity_identity() -> tuple[str, int]:
    monotonic = round(time.monotonic() * 1000)
    return str((time.time_ns() // 1_000_000 - monotonic) // 1000), monotonic


def _clock() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")


def process_identity(pid: int | None = None) -> tuple[int, str] | None:
    """Return positive process identity, or None only when the PID is confirmed gone."""
    pid = os.getpid() if pid is None else pid
    if type(pid) is not int or pid <= 0:
        raise ValueError("Pipeline process PID is invalid")
    if sys.platform == "win32":
        import ctypes
        from ctypes import wintypes

        kernel = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
        kernel.OpenProcess.restype = wintypes.HANDLE
        kernel.CloseHandle.argtypes = [wintypes.HANDLE]
        kernel.CloseHandle.restype = wintypes.BOOL
        kernel.GetProcessTimes.argtypes = [wintypes.HANDLE, *([ctypes.POINTER(wintypes.FILETIME)] * 4)]
        kernel.GetProcessTimes.restype = wintypes.BOOL
        handle = kernel.OpenProcess(0x1000, False, pid)
        if not handle:
            error = ctypes.get_last_error()
            if error == 87:
                return None
            raise OSError(error, "Pipeline process identity unavailable")
        try:
            times = [wintypes.FILETIME() for _ in range(4)]
            if not kernel.GetProcessTimes(handle, *(ctypes.byref(value) for value in times)):
                raise OSError(ctypes.get_last_error(), "Pipeline process creation time unavailable")
            return pid, f"windows:{(times[0].dwHighDateTime << 32) | times[0].dwLowDateTime}"
        finally:
            kernel.CloseHandle(handle)
    if sys.platform.startswith("linux") and Path("/proc/stat").exists():
        try:
            stat_text = Path(f"/proc/{pid}/stat").read_text(encoding="utf-8")
        except FileNotFoundError:
            return None
        fields = stat_text.rsplit(")", 1)[1].split()
        boot = next(line.split()[1] for line in Path("/proc/stat").read_text().splitlines()
                    if line.startswith("btime "))
        return pid, f"linux:{boot}:{fields[19]}"
    result = subprocess.run(["ps", "-p", str(pid), "-o", "lstart="], capture_output=True, text=True,
                            env={**os.environ, "LC_ALL": "C", "TZ": "UTC"}, check=False)
    if result.returncode == 1 and not result.stdout.strip():
        return None
    if result.returncode != 0 or not result.stdout.strip():
        raise OSError("Pipeline process creation time unavailable")
    return pid, f"posix:{result.stdout.strip()}"


def process_is_alive(pid: int, created_at: str) -> bool:
    current = process_identity(pid)
    return current is not None and current[1] == created_at


def _validate_pipeline_record(record: Any) -> dict[str, Any]:
    if isinstance(record, dict) and record.get("schema") == 2:
        return _new_record(record)
    if not isinstance(record, dict) or type(record.get("schema_version")) is not int or record["schema_version"] != 1:
        raise PipelineCheckpointUnavailable("Pipeline progress has an unsupported schema")
    for key, minimum in (("attempt", 1), ("generation", 1), ("active_ms", 0),
                         ("reserved_ms", 0), ("budget_ms", 0), ("monotonic_ms", 0)):
        if type(record.get(key)) is not int or record[key] < minimum:
            raise PipelineCheckpointUnavailable("Pipeline progress has an unsupported schema")
    if (
        not isinstance(record.get("run_id"), str) or not record["run_id"]
        or record.get("phase") not in _PIPELINE_RECORD_PHASES
        or not isinstance(record.get("boot_id"), str) or not record["boot_id"]
        or record.get("delivery") != "pending" or not isinstance(record.get("committed"), dict)
        or (record.get("intent") is not None and not isinstance(record.get("intent"), dict))
        or record["active_ms"] + record["reserved_ms"] > record["budget_ms"]
        or record.get("hold_reason") not in (None, "budget_exhausted")
        or record.get("collection_outcome") not in (None, "unavailable", "degraded")
        or (record.get("collection_outcome") is not None and (
            record.get("phase") == "collecting"
            or record.get("collection_outcome") == "unavailable"
            and record.get("phase") not in {"evidence_ready", "cancelled"}
            or record.get("collection_outcome") == "unavailable" and record.get("evidence_ref") is not None
        ))
    ):
        raise PipelineCheckpointUnavailable("Pipeline progress has an unsupported schema")
    return record


def _read_pipeline_record(path: Path) -> dict[str, Any] | None:
    if path.with_name("pipeline-checkpoint.legacy.json").exists():
        raise PipelineCheckpointUnavailable("Unverified legacy Pipeline progress requires reconciliation")
    try:
        raw = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return None
    except OSError as exc:
        raise PipelineCheckpointUnavailable("Pipeline progress is unreadable") from exc
    try:
        return _validate_pipeline_record(json.loads(raw))
    except (ValueError, UnicodeError) as exc:
        raise PipelineCheckpointUnavailable("Pipeline progress is malformed") from exc


def _publish_pipeline_record(path: Path, record: dict[str, Any]) -> dict[str, Any]:
    record = _validate_pipeline_record(record)
    serialized = json.dumps(record, indent=2, ensure_ascii=False, sort_keys=True) + "\n"
    result = _write_atomic(path, serialized, durable=True)
    step = getattr(result, "failure_step", None)
    native_status = getattr(result, "native_status", None)
    diagnostics = ", ".join(value for value in (
        step if step in {"staging", "rename", "readback"} else None,
        f"0x{native_status:08x}" if native_status is not None else None,
    ) if value is not None)
    detail = f" ({diagnostics})" if diagnostics else ""
    if getattr(result, "uncertain", False):
        raise PipelineCheckpointUncertain(f"Pipeline progress publication outcome is uncertain{detail}")
    if not result.success:
        raise PipelineCheckpointUnavailable(f"Pipeline progress could not be published{detail}")
    try:
        if path.read_text(encoding="utf-8") != serialized:
            raise PipelineCheckpointUnavailable("Pipeline progress readback changed (readback)")
    except OSError as exc:
        status = getattr(exc, "winerror", None)
        native = f", 0x{status & 0xFFFFFFFF:08x}" if isinstance(status, int) else ""
        raise PipelineCheckpointUnavailable(f"Pipeline progress could not be read back (readback{native})") from exc
    return copy.deepcopy(record)


def _store_committed(record: dict[str, Any], operation: str, outcome: dict[str, Any]) -> None:
    previous = record["committed"].get(operation)
    merged = copy.deepcopy(outcome)
    if (isinstance(previous, dict) and isinstance(previous.get("targets"), list)
            and isinstance(outcome.get("targets"), list)):
        by_target = {entry["target"]: entry for entry in previous["targets"]
                     if isinstance(entry, dict) and isinstance(entry.get("target"), str)}
        for entry in merged["targets"]:
            if isinstance(entry, dict) and isinstance(entry.get("target"), str):
                prior = by_target.get(entry["target"])
                if not (prior and prior.get("status") == "committed" and entry.get("status") == "pending"):
                    by_target[entry["target"]] = entry
        merged["targets"] = list(by_target.values())
    for name, other in record["committed"].items():
        if name == operation or not isinstance(other, dict) or not isinstance(other.get("targets"), list):
            continue
        moving = {entry["target"] for entry in merged.get("targets", [])
                  if isinstance(entry, dict) and entry.get("status") == "committed"
                  and isinstance(entry.get("target"), str)}
        if moving:
            other["targets"] = [entry for entry in other["targets"]
                                if not isinstance(entry, dict) or entry.get("target") not in moving]
    record["committed"][operation] = merged


def coverage_claim_is_cancelled(path: Path, run_id: str, attempt: int) -> bool:
    """Recognize only a durable, matching cancellation, including an orphaned claim."""
    if not isinstance(run_id, str) or not run_id or Path(run_id).name != run_id:
        return False
    if type(attempt) is not int or attempt < 1:
        return False
    try:
        target = _pipeline_path(path)
        history = target.parent / "pipeline-history" / f"{run_id}-{attempt}.json"
        current = _read_pipeline_record(target)
        # A schema 2 Catch-up record has no attempt or phase and so never matches an older claim.
        if current is not None and (current.get("run_id"), current.get("attempt")) == (run_id, attempt):
            if current.get("phase") != "cancelled":
                return False
        record = json.loads(history.read_text(encoding="utf-8"))
    except (OSError, ValueError, PipelineCheckpointError):
        return False
    return (
        isinstance(record, dict) and record.get("run_id") == run_id
        and record.get("attempt") == attempt and record.get("phase") == "cancelled"
        and isinstance(record.get("cancellation"), dict)
        and record["cancellation"].get("effects_verified") is True
    )


def _restore_cancel_writes(path: Path, original: bytes | None) -> None:
    from lib.state_writer import _fsync_directory

    try:
        current = path.read_bytes()
    except FileNotFoundError:
        current = None
    if current == original:
        return
    if original is None:
        path.unlink(missing_ok=True)
        _fsync_directory(path.parent)
    else:
        result = _write_atomic(path, original.decode("utf-8"), durable=True)
        if getattr(result, "uncertain", False):
            raise PipelineCheckpointUnavailable("Pipeline cancellation rollback outcome is uncertain")
        if not result.success or path.read_bytes() != original:
            raise PipelineCheckpointUnavailable("Pipeline cancellation rollback failed")


def read_pipeline_progress(*, path: Path | None = None) -> dict[str, Any] | None:
    target = _pipeline_path(path)
    with _checkpoint_fence(target, shared=True):
        record = _read_pipeline_record(target)
        return None if record and record.get("schema") == 2 else record


def clear_stale_pipeline_hint(path: Path) -> None:
    """Preserve unknown legacy progress while expiring only its stale hint."""
    target = Path(path)
    with _checkpoint_fence(target):
        try:
            record = json.loads(target.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return
        if not isinstance(record, dict) or record.get("schema_version") == 1 or record.get("run_id"):
            return
        if record.get("session_id"):
            return
        timestamp = record.get("created_at")
        if not isinstance(timestamp, str):
            return
        try:
            stamp = datetime.fromisoformat(timestamp.removesuffix("Z"))
            if stamp.tzinfo is None:
                stamp = stamp.replace(tzinfo=timezone.utc)
        except ValueError:
            return
        if (datetime.now(timezone.utc) - stamp).total_seconds() <= _MAX_AGE_HOURS * 3600:
            return
        quarantine = target.with_name("pipeline-checkpoint.legacy.json")
        if not quarantine.exists():
            target.replace(quarantine)


def _charge(record: dict[str, Any], delta: int, *, boot: str | None = None,
            monotonic: int | None = None) -> dict[str, Any]:
    if type(delta) is not int or delta < 0:
        raise ValueError("active charge must be non-negative")
    if record.get("hold_reason") == "budget_exhausted":
        raise PipelineCheckpointConflict("Pipeline HOLD is terminal")
    current_boot, current_monotonic = _continuity_identity()
    updated = copy.deepcopy(record)
    remaining = record["budget_ms"] - record["active_ms"]
    accepted = min(delta, remaining)
    updated["active_ms"] += accepted
    updated["reserved_ms"] = 0
    updated["boot_id"] = boot or current_boot
    updated["monotonic_ms"] = current_monotonic if monotonic is None else monotonic
    updated["last_observation_ms"] = updated["monotonic_ms"]
    updated["last_charged_attempt"] = record["attempt"]
    if delta >= remaining:
        updated["hold_reason"] = "budget_exhausted"
    return updated


def begin_pipeline_progress(*, run_id: str, policy_revision: str, plan_revision: str,
                            upper_utc: str, archive_date: str, timezone_name: str,
                            path: Path | None = None, surface: str = "personal",
                            prior_completion_id: str | None = None, prior_count: int = 0,
                            budget_ms: int = 55_000, plan_digest: str | None = None,
                            lower_utc: str | None = None,
                            fetch_windows: dict[str, Any] | None = None,
                            request_selection: dict[str, Any] | None = None,
                            run_authority: str | None = None,
                            process_pid: int | None = None, process_created_at: str | None = None) -> dict[str, Any]:
    if type(budget_ms) is not int or budget_ms < 0:
        raise ValueError("budget_ms must be non-negative")
    target = _pipeline_path(path)
    with _checkpoint_fence(target):
        existing = _read_pipeline_record(target)
        if existing is not None and existing["phase"] == "cancelled":
            if not coverage_claim_is_cancelled(target, existing["run_id"], existing["attempt"]):
                raise PipelineCheckpointConflict("Pipeline cancellation terminal evidence is incomplete")
        elif existing is not None and existing["phase"] != "completed":
            raise PipelineCheckpointConflict("Another Pipeline run is unresolved")
        if existing is not None:
            prior_completion_id = prior_completion_id or existing["run_id"]
        boot, monotonic = _continuity_identity()
        now = _clock()
        if (process_pid is None) != (process_created_at is None):
            raise ValueError("Pipeline process identity must include PID and creation time")
        if process_pid is None:
            identity = process_identity()
            if identity is None:
                raise PipelineCheckpointUnavailable("Pipeline process identity unavailable")
            process_pid, process_created_at = identity
        return _publish_pipeline_record(target, {
            "schema_version": 1, "run_id": run_id, "attempt": 1, "generation": 1,
            "active_ms": 0, "reserved_ms": 0, "budget_ms": budget_ms, "boot_id": boot,
            "monotonic_ms": monotonic, "delivery": "pending", "evidence_ref": None,
            "collection_outcome": None,
            "segment": "collection", "last_observation_ms": monotonic,
            "last_charged_attempt": 1, "trusted_pause_ms": 0,
            "phase": "collecting", "surface": surface, "policy_revision": policy_revision,
            "plan_revision": plan_revision, "plan_digest": plan_digest,
            "lower_utc": lower_utc, "upper_utc": upper_utc, "fetch_windows": fetch_windows,
            "request_selection": request_selection,
            "archive_date": archive_date,
            "timezone": timezone_name, "prior_completion_id": prior_completion_id,
            "prior_count": prior_count, "intent": None, "committed": {}, "archive_ref": None,
            "protection": None, "run_authority": run_authority, "created_utc": now, "updated_utc": now,
            "process_pid": process_pid, "process_created_at": process_created_at,
        })


def reserve_pipeline_budget(*, run_id: str | None = None, attempt: int | None = None,
                            generation: int | None = None, requested_ms: int, path: Path | None = None,
                            expected_run_id: str | None = None, expected_attempt: int | None = None,
                            expected_generation: int | None = None) -> dict[str, Any]:
    if type(requested_ms) is not int or requested_ms < 0:
        raise ValueError("requested_ms must be non-negative")
    run_id = expected_run_id if expected_run_id is not None else run_id
    attempt = expected_attempt if expected_attempt is not None else attempt
    generation = expected_generation if expected_generation is not None else generation
    target = _pipeline_path(path)
    with _checkpoint_fence(target):
        record = _read_pipeline_record(target)
        if not _current(record, run_id, attempt, generation):
            raise PipelineCheckpointConflict("Pipeline worker is no longer current")
        if record.get("hold_reason") == "budget_exhausted":
            raise PipelineCheckpointConflict("Pipeline HOLD is terminal")
        if requested_ms > record["budget_ms"] - record["active_ms"] - record["reserved_ms"]:
            raise PipelineCheckpointConflict("Pipeline budget is exhausted")
        updated = copy.deepcopy(record)
        updated["reserved_ms"] += requested_ms
        updated["generation"] += 1
        updated["updated_utc"] = _clock()
        return _publish_pipeline_record(target, updated)


def _current(record: dict[str, Any] | None, run_id: str, attempt: int, generation: int) -> bool:
    return bool(record and (record["run_id"], record["attempt"], record["generation"]) ==
                (run_id, attempt, generation) and record["phase"] == "collecting")


def transition_pipeline_progress(*, expected_run_id: str, expected_attempt: int, expected_generation: int,
                                 phase: str, active_ms_delta: int = 0, path: Path | None = None,
                                 committed_updates: dict[str, Any] | None = None,
                                 evidence_ref: dict[str, Any] | None = None,
                                 evidence_producer: dict[str, Any] | None = None,
                                 authorization_config: dict[str, Any] | None = None,
                                 expected_phase: str | None = None,
                                 intent: dict[str, Any] | None = None,
                                 collection_outcome: str | None = None,
                                 run_authority: str | None = None) -> dict[str, Any]:
    if phase not in _PIPELINE_PHASES or type(active_ms_delta) is not int or active_ms_delta < 0:
        raise ValueError("invalid Pipeline transition")
    target = _pipeline_path(path)
    with _checkpoint_fence(target):
        record = _read_pipeline_record(target)
        if not record or (record["run_id"], record["attempt"], record["generation"]) != (
            expected_run_id, expected_attempt, expected_generation
        ):
            raise PipelineCheckpointConflict("Pipeline worker is no longer current")
        index = _PIPELINE_PHASES.index(record["phase"])
        if (expected_phase is not None and expected_phase != record["phase"]
                or index == len(_PIPELINE_PHASES) - 1 or _PIPELINE_PHASES[index + 1] != phase):
            raise PipelineCheckpointConflict("Pipeline transition is no longer current")
        if record.get("hold_reason") == "budget_exhausted":
            raise PipelineCheckpointConflict("Pipeline HOLD is terminal")
        if collection_outcome not in (None, "unavailable", "degraded"):
            raise ValueError("invalid Pipeline collection outcome")
        if collection_outcome is not None and (
            phase != "evidence_ready" or collection_outcome == "unavailable" and evidence_ref is not None
        ):
            raise PipelineCheckpointUnavailable("Pipeline collection outcome cannot pin evidence")
        exhausted = active_ms_delta >= record["budget_ms"] - record["active_ms"]
        if (phase == "evidence_ready" and evidence_ref is None and collection_outcome is None
                and not exhausted):
            raise PipelineCheckpointUnavailable("Pipeline evidence_ready requires durable evidence")
        if phase == "publishing" and not _validate_evidence_ref(record.get("evidence_ref")):
            raise PipelineCheckpointUnavailable("Pipeline publishing requires pinned durable evidence")
        if phase == "publishing" and intent is not None:
            _validate_publication_intent(intent)
            if record["intent"] is not None:
                raise PipelineCheckpointConflict("Pipeline already has unresolved publication intent")
            if not isinstance(run_authority, str) or not run_authority:
                raise PipelineCheckpointConflict("Pipeline publishing requires bound run authority")
        updated = _charge(record, active_ms_delta)
        updated["generation"] += 1
        if "hold_reason" not in updated:
            updated["phase"] = phase
        if phase == "evidence_ready" and "hold_reason" not in updated:
            updated["collection_outcome"] = collection_outcome
        if phase == "publishing" and intent is not None:
            updated["intent"] = copy.deepcopy(intent)
            updated["intent_attempt"] = expected_attempt
            updated["marker_attempt"] = expected_attempt
            updated["run_authority"] = run_authority
        if committed_updates:
            for operation, outcome in committed_updates.items():
                _store_committed(updated, operation, outcome)
        if "hold_reason" in updated:
            updated["collection_outcome"] = None
            updated["evidence_ref"] = None
            updated["evidence_producer"] = None
        elif evidence_ref is not None:
            if collection_outcome == "degraded" and (
                not isinstance(evidence_producer, dict)
                or not _validate_evidence_ref(
                    evidence_ref, run_id=record["run_id"], producer=evidence_producer,
                    checkpoint_attempt=record["attempt"], authorization_config=authorization_config,
                    expected_status="degraded",
                )
            ):
                raise PipelineCheckpointUnavailable("Pipeline degraded evidence requires a bound producer")
            if not _validate_evidence_ref(evidence_ref) or (
                evidence_producer is not None and (
                    not isinstance(evidence_producer, dict)
                    or evidence_producer.get("attempt") != record["attempt"]
                    or phase != "evidence_ready"
                    or not _validate_evidence_ref(
                        evidence_ref, run_id=record["run_id"], producer=evidence_producer,
                        checkpoint_attempt=record["attempt"],
                        authorization_config=authorization_config,
                    )
                )
            ):
                raise PipelineCheckpointUnavailable("Pipeline evidence reference is invalid")
            if phase == "publishing" and evidence_ref != record["evidence_ref"]:
                raise PipelineCheckpointUnavailable("Pipeline publishing cannot replace pinned evidence")
            updated["evidence_ref"] = copy.deepcopy(evidence_ref)
            if evidence_producer is not None:
                updated["evidence_producer"] = copy.deepcopy(evidence_producer)
        updated["updated_utc"] = _clock()
        return _publish_pipeline_record(target, updated)


def complete_pipeline_collection(*, expected_run_id: str, expected_attempt: int, expected_generation: int,
                                 active_ms_delta: int, committed_updates: dict[str, Any],
                                 evidence_writer: Callable[[], dict[str, Any] | None],
                                 evidence_producer: dict[str, Any] | None = None,
                                 authorization_config: dict[str, Any] | None = None,
                                 path: Path | None = None) -> dict[str, Any]:
    target = _pipeline_path(path)
    with _checkpoint_fence(target):
        record = _read_pipeline_record(target)
        if not _current(record, expected_run_id, expected_attempt, expected_generation):
            raise PipelineCheckpointConflict("Pipeline worker is no longer current")
        if record.get("hold_reason"):
            raise PipelineCheckpointConflict("Pipeline HOLD is terminal")
        charged = _charge(record, active_ms_delta)
        if "hold_reason" in charged:
            charged["generation"] += 1
            for operation, outcome in committed_updates.items():
                _store_committed(charged, operation, outcome)
            charged["updated_utc"] = _clock()
            return _publish_pipeline_record(target, charged)
        evidence = evidence_writer()
        if not _validate_evidence_ref(evidence) or (
            evidence_producer is not None and (
                not isinstance(evidence_producer, dict)
                or evidence_producer.get("attempt") != record["attempt"]
                or not _validate_evidence_ref(
                    evidence, run_id=record["run_id"], producer=evidence_producer,
                    checkpoint_attempt=record["attempt"],
                    authorization_config=authorization_config,
                )
            )
        ):
            raise PipelineCheckpointUnavailable("Pipeline evidence reference is invalid")
        charged["phase"] = "evidence_ready"
        charged["evidence_ref"] = evidence
        if evidence_producer is not None:
            charged["evidence_producer"] = copy.deepcopy(evidence_producer)
        for operation, outcome in committed_updates.items():
            _store_committed(charged, operation, outcome)
        charged["generation"] += 1
        charged["updated_utc"] = _clock()
        return _publish_pipeline_record(target, charged)


def _validate_evidence_ref(
    reference: Any, *, run_id: str | None = None, producer: Any = None,
    checkpoint_attempt: int | None = None,
    authorization_config: dict[str, Any] | None = None,
    expected_status: str | None = None,
) -> bool:
    import hashlib
    from lib.local_paths import (
        is_reserved_progress_path, read_pipeline_snapshot_evidence,
    )

    if not isinstance(reference, dict) or set(reference) != {"path", "sha256", "size"}:
        return False
    if not isinstance(reference["path"], str) or not isinstance(reference["sha256"], str):
        return False
    if type(reference["size"]) is not int or reference["size"] < 0 or len(reference["sha256"]) != 64:
        return False
    target = Path(reference["path"]).resolve()
    if not target.is_relative_to(pipeline_checkpoint_path().parent.resolve()) or is_reserved_progress_path(target):
        return False
    try:
        body = target.read_bytes()
    except OSError:
        body = None
    valid = (
        body is not None and len(body) == reference["size"]
        and hashlib.sha256(body).hexdigest() == reference["sha256"]
    )
    if run_id is not None:
        evidence = read_pipeline_snapshot_evidence(
            target, current_run_id=run_id, pinned_sha256=reference["sha256"],
            pinned_producer=producer, checkpoint_attempt=checkpoint_attempt,
            authorization_config=authorization_config,
        )
        return (valid and evidence is not None
                and (expected_status is None or evidence.metadata.get("status") == expected_status))
    return valid


def claim_pipeline_work_is_current(*, run_id: str, attempt: int, generation: int,
                                   active_ms_delta: int, path: Path | None = None) -> bool:
    if type(active_ms_delta) is not int or active_ms_delta < 0:
        return False
    record = read_pipeline_progress(path=path)
    return bool(_current(record, run_id, attempt, generation)
                and not record.get("hold_reason")
                and record["active_ms"] + active_ms_delta <= record["budget_ms"])


def pipeline_effect_refusal(*, run_id: str, attempt: int, generation: int,
                            active_ms_delta: int | None, path: Path | None = None) -> str:
    target = _pipeline_path(path)
    with _checkpoint_fence(target, shared=True):
        record = _read_pipeline_record(target)
        if record is None or record["run_id"] != run_id:
            return "superseded"
        if record["attempt"] != attempt:
            return "attempt_changed"
        if record["generation"] != generation:
            return "generation_changed"
        if record["phase"] != "collecting":
            return f"phase_changed:{record['phase']}"
        if record.get("hold_reason"):
            return record["hold_reason"] if record["hold_reason"] == "budget_exhausted" else f"hold:{record['hold_reason']}"
        if type(active_ms_delta) is not int or active_ms_delta < 0:
            return "budget_exhausted"
        if record["active_ms"] + active_ms_delta > record["budget_ms"]:
            return "budget_exhausted"
        return "superseded"


def publish_pipeline_result_if_current(*, run_id: str, attempt: int, generation: int,
                                       active_ms_delta: int | Callable[[], int | None],
                                       publish: Callable[[], Any], path: Path | None = None,
                                       fence_held: bool = False, effect_path: Path | None = None) -> Any | None:
    target = _pipeline_path(path)

    def check() -> Any | None:
        record = _read_pipeline_record(target)
        delta = active_ms_delta() if callable(active_ms_delta) else active_ms_delta
        if (not _current(record, run_id, attempt, generation) or record.get("hold_reason")
                or type(delta) is not int or delta < 0
                or record["active_ms"] + delta > record["budget_ms"]):
            return None
        return publish()

    if fence_held:
        if effect_path is not None:
            with publication_fence(effect_path):
                return check()
        return check()
    with _checkpoint_fence(target):
        if effect_path is not None:
            with publication_fence(effect_path):
                return check()
        return check()


def pipeline_remaining_active_ms(record: dict[str, Any], budget_ms: int) -> int:
    if type(budget_ms) is not int or budget_ms < 0:
        raise ValueError("budget_ms must be non-negative")
    if type(record.get("active_ms")) is not int or record["active_ms"] < 0:
        raise PipelineCheckpointUnavailable("Pipeline active budget is invalid")
    return max(0, min(budget_ms, record["budget_ms"]) - record["active_ms"])


def _validate_publication_intent(intent: Any) -> dict[str, Any]:
    if (
        not isinstance(intent, dict)
        or sorted(intent) != ["operation", "schema_version", "targets"]
        or intent.get("schema_version") != 1
        or not isinstance(intent.get("operation"), str)
        or not intent["operation"]
        or not isinstance(intent.get("targets"), list)
    ):
        raise PipelineCheckpointUnavailable("Pipeline publication intent is invalid")
    seen: set[str] = set()
    for entry in intent["targets"]:
        allowed = {
            "expected_identity",
            "expected_revision",
            "proposed_sha256",
            "proposed_size",
            "target",
            "disposition",
            "scripted_revision",
            "scripted_attempt",
        }
        if (
            not isinstance(entry, dict)
            or not set(entry).issubset(allowed)
            or not {
                "expected_identity",
                "expected_revision",
                "proposed_sha256",
                "proposed_size",
                "target",
            }.issubset(entry)
            or not isinstance(entry["target"], str) or not entry["target"]
            or entry["target"] in seen
            or not isinstance(entry["expected_revision"], str)
            or len(entry["expected_revision"]) != 64
            or not isinstance(entry["expected_identity"], list)
            or len(entry["expected_identity"]) != 6
            or not all(isinstance(value, int) and not isinstance(value, bool)
                       for value in entry["expected_identity"])
            or not isinstance(entry["proposed_sha256"], str)
            or len(entry["proposed_sha256"]) != 64
            or not isinstance(entry["proposed_size"], int)
            or isinstance(entry["proposed_size"], bool)
            or entry["proposed_size"] < 0
            or (
                "disposition" in entry
                and entry["disposition"] not in {"native", "scripted"}
            )
            or (
                "scripted_revision" in entry
                and (
                    not isinstance(entry["scripted_revision"], str)
                    or len(entry["scripted_revision"]) != 64
                )
            )
            or (
                "scripted_attempt" in entry
                and (
                    not isinstance(entry["scripted_attempt"], int)
                    or isinstance(entry["scripted_attempt"], bool)
                    or entry["scripted_attempt"] < 1
                )
            )
        ):
            raise PipelineCheckpointUnavailable(
                "Pipeline publication target intent is invalid"
            )
        seen.add(entry["target"])
    return intent


def _validate_publication_outcome(
    outcome: Any, intent: dict[str, Any], attempt: int
) -> dict[str, Any]:
    if (
        not isinstance(outcome, dict)
        or sorted(outcome) != ["attempt", "schema_version", "status", "targets"]
        or outcome.get("schema_version") != 1
        or outcome.get("attempt") != attempt
        or outcome.get("status") not in {"pending", "committed", "uncertain"}
        or not isinstance(outcome.get("targets"), list)
    ):
        raise PipelineCheckpointUnavailable("Pipeline publication outcome is invalid")
    intent_by_target = {entry["target"]: entry for entry in intent["targets"]}
    seen: set[str] = set()
    for entry in outcome["targets"]:
        if (
            not isinstance(entry, dict)
            or not {"revision", "sha256", "size", "status", "target"}.issubset(entry)
            or not set(entry).issubset({
                "revision", "sha256", "size", "status", "target", "producing_attempt"
            })
            or entry.get("status") not in {"pending", "committed", "uncertain"}
            or entry.get("target") not in intent_by_target
            or entry.get("target") in seen
            or not isinstance(entry.get("revision"), str)
            or len(entry["revision"]) != 64
            or not isinstance(entry.get("sha256"), str)
            or len(entry["sha256"]) != 64
            or not isinstance(entry.get("size"), int)
            or isinstance(entry.get("size"), bool)
            or entry["size"] < 0
            or (
                entry["status"] == "committed"
                and (
                    not isinstance(entry.get("producing_attempt"), int)
                    or isinstance(entry.get("producing_attempt"), bool)
                    or entry["producing_attempt"] < 1
                )
            )
            or (
                "producing_attempt" in entry
                and entry["status"] != "committed"
            )
        ):
            raise PipelineCheckpointUnavailable(
                "Pipeline publication target outcome is invalid"
            )
        seen.add(entry["target"])
        expected = intent_by_target[entry["target"]]
        if entry["status"] == "committed" and (
            entry["sha256"] != expected["proposed_sha256"]
            or entry["size"] != expected["proposed_size"]
        ):
            raise PipelineCheckpointUnavailable(
                "Pipeline publication committed outcome does not match intent"
            )
    if seen != set(intent_by_target) or len(outcome["targets"]) != len(intent["targets"]):
        raise PipelineCheckpointUnavailable(
            "Pipeline publication outcome does not cover the exact admitted batch"
        )
    statuses = {entry["status"] for entry in outcome["targets"]}
    expected_overall = (
        "uncertain" if "uncertain" in statuses
        else "committed" if statuses == {"committed"}
        else "pending"
    )
    if outcome["status"] != expected_overall:
        raise PipelineCheckpointUnavailable(
            "Pipeline publication aggregate outcome disagrees with its targets"
        )
    return outcome


def _reconcile_pipeline_intent(
    record: dict[str, Any], *, run_authority: str | None,
    manifest_fence_held: bool = False,
) -> dict[str, Any] | None:
    intent = record.get("intent")
    if intent is None:
        return None
    intent = _validate_publication_intent(intent)
    producing_attempt = record.get("intent_attempt", record["attempt"])
    if not _validate_evidence_ref(record.get("evidence_ref")):
        raise PipelineCheckpointConflict(
            "Pipeline intent has no verified pinned artifact"
        )
    if record["phase"] == "publishing":
        if not isinstance(run_authority, str) or not run_authority:
            raise PipelineCheckpointConflict(
                "Pipeline resume requires the bound run authority"
            )
        from handoff import verify_managed_publication
        from lib.state_writer import _token_for_bytes

        checked = verify_managed_publication(
            Path(__file__).resolve().parents[1],
            run_id=record["run_id"],
            attempt=record.get("marker_attempt", record.get("intent_attempt", record["attempt"])),
            run_authority=run_authority,
            targets=[entry["target"] for entry in intent["targets"] if not (
                entry["expected_identity"] == [0] * 6
                and entry["expected_revision"] == _token_for_bytes(Path(entry["target"]), b"").revision
            )] or None,
        )
        if checked.status != "verified":
            raise PipelineCheckpointConflict(checked.message)
    if intent["operation"] == "native-edit":
        from lib.state_writer import verify_native_publication

        outcome = verify_native_publication(
            intent,
            run_id=record["run_id"],
            run_authority=run_authority or "",
            manifest_fence_held=manifest_fence_held,
        )
        outcome["attempt"] = producing_attempt
    else:
        from lib.state_writer import _read_bytes_and_token, _token_for_bytes

        targets = []
        for entry in intent["targets"]:
            try:
                body, token = _read_bytes_and_token(Path(entry["target"]))
            except OSError as exc:
                raise PipelineCheckpointConflict(
                    "Pipeline intent target could not be reconciled"
                ) from exc
            if body is None and not (
                entry["expected_identity"] == [0] * 6
                and entry["expected_revision"] == _token_for_bytes(Path(entry["target"]), b"").revision
            ):
                raise PipelineCheckpointConflict(
                    "Pipeline intent target disappeared before reconciliation"
                )
            if (
                (token.revision if body is not None else _token_for_bytes(Path(entry["target"]), b"").revision)
                == entry["expected_revision"]
                and list(token.native_identity) == entry["expected_identity"]
            ):
                status = "pending"
            elif (
                len(body) == entry["proposed_size"]
                and hashlib.sha256(body).hexdigest() == entry["proposed_sha256"]
            ):
                status = "committed"
            else:
                status = "uncertain"
            if (
                status == "pending"
                and entry.get("disposition") == "scripted"
                and entry.get("scripted_revision") == entry["expected_revision"]
            ):
                status = "committed"
            targets.append({
                "target": entry["target"],
                "status": status,
                "revision": token.revision if body is not None else entry["expected_revision"],
                "sha256": hashlib.sha256(body or b"").hexdigest(),
                "size": len(body or b""),
                **({"producing_attempt": producing_attempt} if status == "committed" else {}),
            })
        statuses = {entry["status"] for entry in targets}
        outcome = {
            "schema_version": 1,
            "attempt": producing_attempt,
            "status": (
                "uncertain" if "uncertain" in statuses
                else "committed" if statuses == {"committed"}
                else "pending"
            ),
            "targets": targets,
        }
    _validate_publication_outcome(outcome, intent, producing_attempt)
    if outcome["status"] == "uncertain":
        raise PipelineCheckpointConflict(
            "Pipeline intent is uncertain and requires recovery"
        )
    return outcome


def _verify_committed_targets(record: dict[str, Any]) -> None:
    """Require every previously committed target to retain its recorded revision."""
    from lib.state_writer import _read_bytes_and_token

    for operation, outcome in record.get("committed", {}).items():
        if (
            operation == "FETCH"
            and isinstance(outcome, dict)
            and "targets" not in outcome
            and _validate_evidence_ref(record.get("evidence_ref"))
        ):
            continue
        if not isinstance(outcome, dict) or not isinstance(outcome.get("targets"), list):
            raise PipelineCheckpointConflict(
                f"Pipeline committed operation {operation!r} is unreadable"
            )
        for entry in outcome["targets"]:
            if not isinstance(entry, dict) or entry.get("status") != "committed":
                continue
            try:
                body, token = _read_bytes_and_token(Path(entry["target"]))
            except OSError as exc:
                raise PipelineCheckpointConflict(
                    f"Pipeline committed target for {operation!r} is unreadable"
                ) from exc
            if (
                body is None
                or token.revision != entry.get("revision")
                or hashlib.sha256(body).hexdigest() != entry.get("sha256")
                or len(body) != entry.get("size")
            ):
                raise PipelineCheckpointConflict(
                    f"Pipeline committed target for {operation!r} changed before resume"
                )


def _verify_protection_record(record: dict[str, Any]) -> None:
    committed_targets = sorted({
        entry["target"]
        for outcome in record.get("committed", {}).values()
        if isinstance(outcome, dict)
        for entry in outcome.get("targets", [])
        if (
            isinstance(entry, dict)
            and entry.get("status") == "committed"
            and isinstance(entry.get("target"), str)
        )
    })
    if not committed_targets:
        return
    protection = record.get("protection")
    if (
        not isinstance(protection, dict)
        or protection.get("verified") is not True
        or not isinstance(protection.get("reference"), dict)
    ):
        raise PipelineCheckpointConflict(
            "Pipeline cancellation requires verified protection before terminal close"
        )
    reference = protection["reference"]
    required_targets = sorted({
        entry["target"]
        for outcome in (
            *record.get("committed", {}).values(),
            record.get("intent"),
            record.get("publication_intent"),
        )
        if isinstance(outcome, dict)
        for entry in outcome.get("targets", [])
        if isinstance(entry, dict) and isinstance(entry.get("target"), str)
    })
    if (
        protection.get("run_id") != record.get("run_id")
        or protection.get("targets") != required_targets
    ):
        raise PipelineCheckpointConflict(
            "Pipeline protection does not bind this run's exact target set"
        )
    required = {"path", "sha256", "size"}
    if (
        not required.issubset(reference)
        or not isinstance(reference["path"], str)
        or not isinstance(reference["sha256"], str)
        or len(reference["sha256"]) != 64
        or not isinstance(reference["size"], int)
        or isinstance(reference["size"], bool)
        or reference["size"] < 0
    ):
        raise PipelineCheckpointConflict("Pipeline protection reference is invalid")
    try:
        body = Path(reference["path"]).read_bytes()
        artifact = json.loads(body.decode("utf-8"))
    except OSError as exc:
        raise PipelineCheckpointConflict(
            "Pipeline protection artifact is unavailable"
        ) from exc
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise PipelineCheckpointConflict(
            "Pipeline protection artifact has an invalid shape"
        ) from exc
    if (
        len(body) != reference["size"]
        or hashlib.sha256(body).hexdigest() != reference["sha256"]
    ):
        raise PipelineCheckpointConflict(
            "Pipeline protection artifact changed before cancellation"
        )
    expected_revisions = dict.fromkeys(required_targets)
    for outcome in record.get("committed", {}).values():
        if not isinstance(outcome, dict):
            continue
        for entry in outcome.get("targets", []):
            if (
                isinstance(entry, dict)
                and entry.get("status") == "committed"
                and isinstance(entry.get("target"), str)
            ):
                revision = entry.get("revision")
                if (
                    not isinstance(revision, str)
                    or len(revision) != 64
                ):
                    raise PipelineCheckpointConflict(
                        "Pipeline protection requires a revision for every written target"
                    )
                expected_revisions[entry["target"]] = revision
    backups = artifact.get("backups") if isinstance(artifact, dict) else None
    if not isinstance(backups, dict):
        raise PipelineCheckpointConflict(
            "Pipeline protection artifact is missing written-target backup content"
        )
    for target_name in committed_targets:
        backup_name = backups.get(target_name)
        revision = expected_revisions.get(target_name)
        if (
            not isinstance(backup_name, str)
            or not backup_name
            or not isinstance(revision, str)
        ):
            raise PipelineCheckpointConflict(
                "Pipeline protection artifact does not back every written target"
            )
        try:
            backup_body = Path(backup_name).read_bytes()
        except OSError as exc:
            raise PipelineCheckpointConflict(
                "Pipeline protection backup content is unavailable"
            ) from exc
        actual_revision = hashlib.sha256(
            target_name.encode("utf-8") + b"\0" + backup_body
        ).hexdigest()
        if actual_revision != revision:
            raise PipelineCheckpointConflict(
                "Pipeline protection backup bytes do not match the written revision"
            )
    if (
        not isinstance(artifact, dict)
        or artifact.get("run_id") != record.get("run_id")
        or artifact.get("targets") != required_targets
        or artifact.get("revisions") != expected_revisions
    ):
        raise PipelineCheckpointConflict(
            "Pipeline protection artifact revisions do not match this run"
        )


def _derive_pending_effects(installation: Path | None = None) -> list[dict[str, Any]]:
    from lib.idempotency import IdempotencyStore
    from action_queue import ActionQueue

    root = Path(installation) if installation is not None else Path(__file__).resolve().parents[1]
    idempotency_path = IdempotencyStore.resolve_path(root)
    try:
        if idempotency_path.exists() or idempotency_path.is_symlink():
            metadata = idempotency_path.lstat()
            if not stat.S_ISREG(metadata.st_mode) or getattr(metadata, "st_file_attributes", 0) & 0x400:
                raise RuntimeError("idempotency storage is unsafe")
        pending = IdempotencyStore(idempotency_path).list_pending_strict()
    except (OSError, RuntimeError, ValueError, TypeError) as exc:
        raise PipelineCheckpointConflict(
            "Pipeline idempotency storage is unreadable"
        ) from exc
    if not isinstance(pending, list):
        raise PipelineCheckpointConflict("Pipeline external-effect queue is unreadable")
    primary = ActionQueue._resolve_db_path(root)
    if ActionQueue._legacy_migration_path(root, primary) is not None:
        raise PipelineCheckpointConflict(
            "Pipeline cancellation has a legacy action queue; reconcile it before cancellation"
        )
    uncertain = ActionQueue.read_uncertain_effects(primary)
    if not isinstance(uncertain, list):
        raise PipelineCheckpointConflict("Pipeline action queue is unreadable")
    return [*pending, *uncertain]


def resume_pipeline_progress(
    *,
    path: Path | None = None,
    elapsed_ms: int | None = None,
    continuity_reliable: bool | None = None,
    run_authority: str | None = None,
    authority: Callable[[dict[str, Any]], bool] | None = None,
    policy_revision: str | None = None,
    plan_revision: str | None = None,
    plan_digest: str | None = None,
    after_resume: Callable[[dict[str, Any]], None] | None = None,
    coverage_store: Any | None = None,
    authorization_config: dict[str, Any] | None = None,
    recollect: bool = False,
) -> dict[str, Any]:
    """Start a new attempt without resetting cumulative active work."""
    if not callable(authority):
        raise TypeError("Pipeline authority verifier is required")
    if elapsed_ms is not None and (type(elapsed_ms) is not int or elapsed_ms < 0):
        raise ValueError("elapsed_ms must be non-negative")
    target = _pipeline_path(path)
    manifest = Path(__file__).resolve().parents[1] / "state" / ".handoff.json"
    with publication_fences(target, manifest, shared=False):
        observed = _read_pipeline_record(target)
        if observed is None:
            raise PipelineCheckpointUnavailable("No Pipeline progress is available to resume")
        verified = authority(observed)
        if (
            (policy_revision is not None and observed.get("policy_revision") != policy_revision)
            or (plan_revision is not None and observed.get("plan_revision") != plan_revision)
            or (plan_digest is not None and observed.get("plan_digest") != plan_digest)
            or not verified
        ):
            raise PipelineCheckpointConflict("Pipeline authority or plan changed")
        if observed.get("hold_reason") == "budget_exhausted":
            raise PipelineCheckpointConflict("Pipeline HOLD is terminal")
        bound_authority = observed.get("run_authority")
        if (
            bound_authority is not None
            and run_authority is None
            and authority is not None
            and observed.get("intent") is None
        ):
            run_authority = bound_authority
        if bound_authority is not None and (
            not isinstance(run_authority, str)
            or not run_authority
            or run_authority != bound_authority
        ):
            raise PipelineCheckpointConflict(
                "Pipeline resume run authority does not match the admitted run"
            )
        if bound_authority is None:
            if (
                observed.get("intent") is not None
                or observed.get("phase") == "publishing"
            ):
                raise PipelineCheckpointConflict(
                    "Pipeline resume has no bound run authority for managed progress"
                )
            committed_keys = set(observed.get("committed", {}))
            if committed_keys and committed_keys != {"FETCH"}:
                raise PipelineCheckpointConflict(
                    "Pipeline resume has committed work without bound authority"
                )
            if not isinstance(run_authority, str) or not run_authority:
                run_authority = secrets.token_urlsafe(32)
            if (
                observed["phase"] == "evidence_ready"
                and (observed.get("collection_outcome") is None or observed.get("evidence_ref") is not None)
                and not _validate_evidence_ref(observed.get("evidence_ref"))
            ):
                raise PipelineCheckpointConflict(
                    "Pipeline evidence_ready snapshot is not verifiable for resume"
                )
            observed = copy.deepcopy(observed)
            observed["run_authority"] = run_authority
            bound_authority = run_authority
        if observed["phase"] == "completed":
            raise PipelineCheckpointConflict("A completed Pipeline run must be reconciled")
        if observed["phase"] == "cancelled":
            raise PipelineCheckpointConflict("A cancelled Pipeline run must be reconciled")
        if (coverage_store is not None and observed["phase"] == "evidence_ready"
                and (observed.get("collection_outcome") is None or observed.get("evidence_ref") is not None)):
            claim = coverage_store.run_identity_state()
            current_claim = (observed["run_id"], observed["attempt"])
            previous_claim = (observed["run_id"], observed["attempt"] - 1)
            marker = observed.get("coverage_repair")
            expected_marker = {
                "run_id": observed["run_id"],
                "attempt": observed["attempt"],
                "plan_digest": observed.get("plan_digest"),
                "owner": bound_authority or observed["run_id"],
            }
            if marker is not None and marker != expected_marker:
                raise PipelineCheckpointConflict("Pipeline Coverage repair owner or plan changed")
            if not _validate_evidence_ref(
                observed.get("evidence_ref"), run_id=observed["run_id"],
                producer=observed.get("evidence_producer"), checkpoint_attempt=observed["attempt"],
                authorization_config=authorization_config,
            ):
                raise PipelineCheckpointConflict("Pipeline evidence_ready snapshot is not verifiable for resume")
            if (marker is not None or claim == previous_claim and observed["attempt"] > 1) and (
                not isinstance(plan_digest, str) or not plan_digest
                or observed.get("plan_digest") != plan_digest
            ):
                raise PipelineCheckpointConflict("Pipeline Coverage repair plan is unverified")
            if claim == previous_claim and observed["attempt"] > 1:
                before = target.read_bytes() if marker is None else None
                if marker is None:
                    marked = copy.deepcopy(observed)
                    marked["coverage_repair"] = expected_marker
                    marked["generation"] += 1
                    observed = _publish_pipeline_record(target, marked)
                try:
                    if not coverage_store.publish_current_run_id(
                        observed["run_id"], observed["attempt"], expected_claim=claim,
                    ):
                        raise OSError("coverage run identity is owned by another run")
                except Exception:
                    if before is not None:
                        original = before.decode("utf-8")
                        if sys.platform == "win32":
                            original = original.replace("\r\n", "\n")
                        restored = _write_atomic(target, original, durable=True)
                        if not restored.success:
                            raise PipelineCheckpointUnavailable("Pipeline Coverage repair rollback failed")
                    raise
                return observed
            if marker == expected_marker and claim == current_claim:
                return observed
            if claim is not None and claim != current_claim:
                raise PipelineCheckpointConflict("Pipeline Coverage claim does not match checkpoint")
            if claim is None and observed["attempt"] > 1:
                raise PipelineCheckpointConflict("Pipeline Coverage claim is unavailable")
        next_attempt = observed["attempt"] + 1
        marker_before = observed.get(
            "marker_attempt", observed.get("intent_attempt", observed["attempt"])
        )
        if observed.get("phase") == "publishing" and observed.get("intent") is not None:
            from handoff import advance_pending_publication

            advanced = advance_pending_publication(
                Path(__file__).resolve().parents[1],
                run_id=observed["run_id"],
                from_attempt=marker_before,
                to_attempt=next_attempt,
                run_authority=bound_authority,
                _fence_held=True,
            )
            if advanced.status != "verified":
                raise PipelineCheckpointConflict(advanced.message)
        marker_observed = copy.deepcopy(observed)
        if observed.get("phase") == "publishing" and observed.get("intent") is not None:
            marker_observed["marker_attempt"] = next_attempt
        current = _read_pipeline_record(target)
        if (
            current != observed
            and not (
                bound_authority == run_authority
                and current is not None
                and current.get("run_authority") is None
                and {**current, "run_authority": run_authority} == observed
            )
        ):
            raise PipelineCheckpointConflict(
                "Pipeline progress changed while the handoff attempt advanced"
            )
        observed = {**current, "run_authority": bound_authority}
        marker_observed["run_authority"] = bound_authority
        reconciled = _reconcile_pipeline_intent(
            marker_observed, run_authority=run_authority,
            manifest_fence_held=True,
        )
        base = copy.deepcopy(observed)
        if reconciled is not None and reconciled["status"] == "committed":
            _store_committed(base, base["intent"]["operation"], reconciled)
            if base["intent"]["operation"] != "native-edit":
                base["intent"] = base.pop("publication_intent", None)
                base["intent_attempt"] = None
        _verify_committed_targets(base)
        boot_id, monotonic_ms = _continuity_identity()
        reliable = continuity_reliable is True or (
            continuity_reliable is None and boot_id == current["boot_id"]
        )
        charged = (
            elapsed_ms
            if elapsed_ms is not None and reliable
            else (
                current["budget_ms"] - current["active_ms"]
                if monotonic_ms < current["monotonic_ms"]
                else monotonic_ms - current["monotonic_ms"]
            ) if reliable
            else current["budget_ms"] - current["active_ms"]
        )
        updated = _charge(
            base,
            charged,
            monotonic=monotonic_ms,
            boot=boot_id,
        )
        if current["phase"] == "evidence_ready" and (
            current.get("collection_outcome") is not None and current.get("evidence_ref") is None or recollect
        ):
            updated["phase"] = "collecting"
            updated["collection_outcome"] = None
            if recollect:
                updated["evidence_ref"] = None
                updated["evidence_producer"] = None
        updated["attempt"] = next_attempt
        identity = process_identity()
        if identity is None:
            raise PipelineCheckpointUnavailable("Pipeline process identity unavailable")
        updated["process_pid"], updated["process_created_at"] = identity
        if current.get("phase") == "publishing" and current.get("intent") is not None:
            updated["marker_attempt"] = next_attempt
        updated["generation"] += 1
        updated["updated_utc"] = (
            datetime.now(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")
        )
        before = target.read_bytes() if after_resume is not None else None
        published = _publish_pipeline_record(target, updated)
        if after_resume is not None:
            try:
                after_resume(published)
            except Exception:
                original = before.decode("utf-8")
                if sys.platform == "win32":
                    original = original.replace("\r\n", "\n")
                restored = _write_atomic(target, original, durable=True)
                if not restored.success:
                    raise PipelineCheckpointUnavailable("Pipeline resume rollback failed")
                raise
        return published


def begin_pipeline_effect(
    *,
    expected_run_id: str,
    expected_attempt: int,
    expected_generation: int,
    phase: str,
    intent: dict[str, Any],
    path: Path | None = None,
    _fence_held: bool = False,
) -> dict[str, Any]:
    """Persist scripted State File intent before its replacement."""
    _validate_publication_intent(intent)
    if phase != "publishing" or not intent["targets"]:
        raise PipelineCheckpointConflict(
            "Managed scripted effects require a publishing phase"
        )
    target = _pipeline_path(path)
    with nullcontext() if _fence_held else publication_fence(target):
        record = _read_pipeline_record(target)
        if record is None:
            raise PipelineCheckpointUnavailable("Pipeline progress disappeared")
        if (
            record["run_id"] == expected_run_id
            and record["attempt"] == expected_attempt
            and record["generation"] == expected_generation
            and record["phase"] == phase
            and record.get("intent") == intent
        ):
            updated = copy.deepcopy(record)
            updated["intent_attempt"] = expected_attempt
            updated["generation"] += 1
            updated["updated_utc"] = (
                datetime.now(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")
            )
            return _publish_pipeline_record(target, updated)
        existing = record.get("intent")
        retry = False
        if isinstance(existing, dict) and existing.get("operation") == intent["operation"]:
            old_targets = existing.get("targets", [])
            if (len(old_targets) == len(intent["targets"]) == 1
                    and old_targets[0]["target"] == intent["targets"][0]["target"]
                    and old_targets[0]["expected_revision"] == intent["targets"][0]["expected_revision"]
                    and old_targets[0]["expected_identity"] == intent["targets"][0]["expected_identity"]):
                from lib.state_writer import _read_bytes_and_token, _token_for_bytes
                path = Path(old_targets[0]["target"])
                body, token = _read_bytes_and_token(path)
                revision = token.revision if body is not None else _token_for_bytes(path, b"").revision
                retry = (revision == old_targets[0]["expected_revision"]
                         and list(token.native_identity) == old_targets[0]["expected_identity"])
        if (
            record["run_id"] != expected_run_id
            or record["attempt"] != expected_attempt
            or record["generation"] != expected_generation
            or record["phase"] != phase
            or (existing is not None and existing.get("operation") != "native-edit" and not retry)
        ):
            raise PipelineCheckpointConflict(
                "Pipeline scripted effect no longer matches its admitted generation"
            )
        updated = copy.deepcopy(record)
        if isinstance(existing, dict) and existing.get("operation") == "native-edit":
            updated["publication_intent"] = copy.deepcopy(existing)
        updated["generation"] += 1
        updated["intent"] = copy.deepcopy(intent)
        updated["intent_attempt"] = expected_attempt
        updated["updated_utc"] = (
            datetime.now(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")
        )
        return _publish_pipeline_record(target, updated)


def read_pipeline_effect_claim(
    *,
    expected_run_id: str,
    expected_attempt: int,
    expected_generation: int,
    phase: str,
    path: Path | None = None,
) -> str:
    """Read and validate a managed effect claim while the checkpoint fence is held."""
    record = _read_pipeline_record(_pipeline_path(path))
    if (
        record is None
        or record.get("run_id") != expected_run_id
        or record.get("attempt") != expected_attempt
        or record.get("generation") != expected_generation
        or record.get("phase") != phase
        or not isinstance(record.get("run_authority"), str)
        or not record["run_authority"]
    ):
        raise PipelineCheckpointConflict(
            "Managed State File write no longer matches publishing progress"
        )
    return record["run_authority"]


def complete_pipeline_effect(
    *,
    expected_run_id: str,
    expected_attempt: int,
    expected_generation: int,
    outcome: dict[str, Any],
    path: Path | None = None,
    _fence_held: bool = False,
) -> dict[str, Any]:
    """Record a verified scripted replacement and clear its pending intent."""
    target = _pipeline_path(path)
    with nullcontext() if _fence_held else publication_fence(target):
        record = _read_pipeline_record(target)
        if record is None:
            raise PipelineCheckpointUnavailable("Pipeline progress disappeared")
        if (
            record["run_id"] != expected_run_id
            or record["attempt"] != expected_attempt
            or record["generation"] != expected_generation
            or record["phase"] != "publishing"
        ):
            raise PipelineCheckpointConflict(
                "Pipeline scripted effect changed before reconciliation"
            )
        intent = _validate_publication_intent(record["intent"])
        verified = _validate_publication_outcome(
            outcome, intent, record.get("intent_attempt", expected_attempt)
        )
        if verified["status"] != "committed":
            raise PipelineCheckpointConflict(
                "Pipeline scripted effect is not fully committed"
            )
        updated = copy.deepcopy(record)
        publication_intent = updated.pop("publication_intent", None)
        updated["generation"] += 1
        if (
            isinstance(publication_intent, dict)
            and publication_intent.get("operation") == "native-edit"
        ):
            outcome_by_target = {
                entry["target"]: entry for entry in verified["targets"]
            }
            for entry in publication_intent["targets"]:
                disposition = outcome_by_target.get(entry["target"])
                if disposition is not None and disposition.get("status") == "committed":
                    entry["proposed_sha256"] = disposition["sha256"]
                    entry["proposed_size"] = disposition["size"]
                    entry["disposition"] = "scripted"
                    entry["scripted_revision"] = disposition["revision"]
                    entry["scripted_attempt"] = disposition["producing_attempt"]
        updated["intent"] = publication_intent
        updated["intent_attempt"] = None
        _store_committed(updated, intent["operation"], verified)
        updated["updated_utc"] = (
            datetime.now(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")
        )
        return _publish_pipeline_record(target, updated)


def refuse_pipeline_effect(
    *,
    expected_run_id: str,
    expected_attempt: int,
    expected_generation: int,
    path: Path | None = None,
    _fence_held: bool = False,
) -> dict[str, Any]:
    """Close an intent whose owner refused before replacing any target."""
    target = _pipeline_path(path)
    with nullcontext() if _fence_held else publication_fence(target):
        record = _read_pipeline_record(target)
        if record is None:
            raise PipelineCheckpointUnavailable("Pipeline progress disappeared")
        if (
            record["run_id"] != expected_run_id
            or record["attempt"] != expected_attempt
            or record["generation"] != expected_generation
            or record["phase"] != "publishing"
            or record.get("intent") is None
        ):
            raise PipelineCheckpointConflict(
                "Pipeline refused effect changed before intent close"
            )
        updated = copy.deepcopy(record)
        publication_intent = updated.pop("publication_intent", None)
        updated["generation"] += 1
        updated["intent"] = publication_intent
        updated["intent_attempt"] = None
        updated["updated_utc"] = (
            datetime.now(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")
        )
        return _publish_pipeline_record(target, updated)


def begin_pipeline_publication(
    *,
    expected_run_id: str,
    expected_attempt: int,
    expected_generation: int,
    intent: dict[str, Any],
    run_authority: str,
    path: Path | None = None,
) -> dict[str, Any]:
    """Pin one exact native batch and advance to publishing."""
    _validate_publication_intent(intent)
    if not intent["targets"]:
        raise PipelineCheckpointUnavailable(
            "Pipeline publication requires at least one target"
        )
    target = _pipeline_path(path)
    with publication_fence(target, shared=True):
        current = _read_pipeline_record(target)
        if current is None:
            raise PipelineCheckpointUnavailable("Pipeline progress disappeared")
    if (
        current["run_id"] == expected_run_id
        and current["attempt"] == expected_attempt
        and current["phase"] == "publishing"
        and current.get("intent") == intent
    ):
        return copy.deepcopy(current)
    if (
        current["run_id"] != expected_run_id
        or current["attempt"] != expected_attempt
        or current["generation"] != expected_generation
        or current["phase"] != "evidence_ready"
    ):
        raise PipelineCheckpointConflict(
            "Pipeline publication admission changed before checkpoint publication"
        )
    return transition_pipeline_progress(
        path=target,
        expected_run_id=expected_run_id,
        expected_attempt=expected_attempt,
        expected_generation=expected_generation,
        expected_phase="evidence_ready",
        phase="publishing",
        intent=intent,
        run_authority=run_authority,
    )


def finish_pipeline_publication(
    *,
    expected_run_id: str,
    expected_attempt: int,
    expected_generation: int,
    run_authority: str,
    composed_ref: dict[str, Any],
    path: Path | None = None,
) -> dict[str, Any]:
    """Record a fully verified native batch and advance to composed."""
    target = _pipeline_path(path)
    with publication_fence(target):
        record = _read_pipeline_record(target)
        if record is None:
            raise PipelineCheckpointUnavailable("Pipeline progress disappeared")
        if (
            record["run_id"] != expected_run_id
            or record["attempt"] != expected_attempt
            or record["generation"] != expected_generation
            or record["phase"] != "publishing"
        ):
            raise PipelineCheckpointConflict(
                "Pipeline publication changed before reconciliation"
            )
        intent = _validate_publication_intent(record["intent"])
        reconciled = _reconcile_pipeline_intent(
            record, run_authority=run_authority
        )
        if (
            reconciled is None
            or reconciled.get("status") != "committed"
            or any(
                entry.get("status") != "committed"
                for entry in reconciled.get("targets", ())
            )
        ):
            raise PipelineCheckpointConflict(
                "Pipeline composition requires committed dispositions for every target"
            )
        verified = reconciled
        if not _validate_evidence_ref(composed_ref):
            raise PipelineCheckpointUnavailable(
                "Pipeline composition requires validated composed bytes"
            )
        try:
            composed_body = Path(composed_ref["path"]).read_bytes()
            composed_text = composed_body.decode("utf-8")
        except (OSError, UnicodeDecodeError) as exc:
            raise PipelineCheckpointUnavailable(
                "Pipeline composition owning body validation failed"
            ) from exc
        if (
            len(composed_body) != composed_ref["size"]
            or hashlib.sha256(composed_body).hexdigest() != composed_ref["sha256"]
        ):
            raise PipelineCheckpointUnavailable(
                "Pipeline composition owning body validation failed"
            )
        from lib.briefing_archive import validate_composed_body
        from lib.connector_coverage import CoverageStore, coverage_line

        fetch = record.get("committed", {}).get("FETCH", {})
        connector_names = fetch.get("connectors_run", []) if isinstance(fetch, dict) else []
        if not isinstance(connector_names, list):
            raise PipelineCheckpointUnavailable(
                "Pipeline composition Coverage connector inventory is invalid"
            )
        try:
            fetch = record.get("committed", {}).get("FETCH", {})
            producing_attempt = (
                fetch.get("producing_attempt", record["attempt"])
                if isinstance(fetch, dict)
                else record["attempt"]
            )
            cursor_updates = {}
            runs = []
            connectors = CoverageStore().load()["connectors"]
            for name in connector_names:
                entry = connectors.get(name, {})
                last = entry.get("last_run", {})
                if (last.get("run_id") != record["run_id"] or last.get("attempt") != producing_attempt
                        or last.get("descriptor_sha256") != record["evidence_ref"]["sha256"]):
                    raise ValueError("Coverage is missing this run")
                cursor_updates[name] = last["status"]
                from lib.connector_coverage import ConnectorRun
                runs.append(ConnectorRun(name, last.get("records", 0), last.get("rejected", 0), [],
                                         last.get("error"), [], 0, anomaly=last["status"] == "anomaly"))
            body_proof = validate_composed_body(composed_text, coverage_line(runs, connectors))
        except (OSError, RuntimeError, ValueError) as exc:
            raise PipelineCheckpointUnavailable(
                "Pipeline composition requires owning body and Coverage finalization"
            ) from exc
        if set(cursor_updates) != set(connector_names):
            raise PipelineCheckpointUnavailable(
                "Pipeline composition did not finalize every Coverage key"
            )
        body_proof["sha256"] = hashlib.sha256(composed_body).hexdigest()
        body_proof["size"] = len(composed_body)
        cursor_updates = {
            "schema_version": 1,
            "owner": "connector_coverage",
            "all_finalized": True,
            "targets": cursor_updates,
        }
        updated = copy.deepcopy(record)
        updated["generation"] += 1
        updated["phase"] = "composed"
        updated["intent"] = None
        updated["intent_attempt"] = None
        updated["marker_attempt"] = None
        updated["composed_ref"] = copy.deepcopy(composed_ref)
        updated["body_proof"] = copy.deepcopy(body_proof)
        updated["cursor_updates"] = copy.deepcopy(cursor_updates)
        _store_committed(updated, intent["operation"], verified)
        updated["updated_utc"] = (
            datetime.now(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")
        )
        return _publish_pipeline_record(target, updated)


def cancel_pipeline_progress(
    *,
    expected_run_id: str,
    expected_attempt: int,
    expected_generation: int,
    reason: str,
    run_authority: str | None = None,
    path: Path | None = None,
    outcome: dict[str, Any] | None = None,
    pending_effects: list[str] | None = None,
) -> dict[str, Any]:
    """Cancel only after actual revisions and all external effects are reconciled."""
    from lib.connector_coverage import CoverageStore, _coverage_publication_fence

    if not isinstance(reason, str) or not reason or len(reason) > 128:
        raise PipelineCheckpointUnavailable("Pipeline cancellation reason is invalid")
    if pending_effects is not None:
        raise PipelineCheckpointConflict(
            "Pipeline cancellation derives effects from protected intent; "
            "caller-supplied effects are not accepted"
        )
    target = _pipeline_path(path)
    store = CoverageStore(target.parent / "connector_coverage.json")
    with publication_fence(target), _coverage_publication_fence(store.path):
        record = _read_pipeline_record(target)
        if record is None:
            raise PipelineCheckpointUnavailable("Pipeline progress disappeared")
        if (
            record["run_id"] != expected_run_id
            or record["attempt"] != expected_attempt
            or record["generation"] != expected_generation
            or record["phase"] not in {
                "collecting", "evidence_ready", "publishing", "cancelled"
            }
        ):
            raise PipelineCheckpointConflict("Pipeline run changed before cancellation")
        try:
            if not store.matches_current_run_id(expected_run_id, expected_attempt):
                raise PipelineCheckpointConflict("Pipeline cancellation Coverage claim is owned by another run")
        except OSError as exc:
            raise PipelineCheckpointUnavailable(
                "Pipeline cancellation Coverage claim is unreadable"
            ) from exc
        try:
            derived_effects = _derive_pending_effects()
        except PipelineCheckpointConflict:
            raise
        except (OSError, RuntimeError, ValueError, TypeError, sqlite3.Error) as exc:
            raise PipelineCheckpointConflict(
                "Pipeline external-effect queue is unreadable"
            ) from exc
        if derived_effects:
            raise PipelineCheckpointConflict(
                "Pipeline cancellation has unresolved queue effects"
            )
        if record["phase"] == "cancelled":
            cancellation = record.get("cancellation")
            history = (
                target.parent
                / "pipeline-history"
                / f"{record['run_id']}-{record['attempt']}.json"
            )
            if (
                not isinstance(cancellation, dict)
                or cancellation.get("effects_verified") is not True
                or (
                    cancellation.get("marker_attempt") is not None
                    and not isinstance(cancellation.get("marker_attempt"), int)
                )
                or not history.is_file()
                or not coverage_claim_is_cancelled(target, expected_run_id, expected_attempt)
            ):
                raise PipelineCheckpointConflict(
                    "Pipeline cancellation terminal evidence is incomplete"
                )
            marker_attempt = cancellation["marker_attempt"]
            terminal = copy.deepcopy(record)
            terminal["history_path"] = str(history.resolve())
        else:
            marker_attempt = None
            updated = copy.deepcopy(record)
        if record["phase"] == "publishing":
            intent = _validate_publication_intent(record["intent"])
            reconciled = _reconcile_pipeline_intent(
                record, run_authority=run_authority
            )
            if reconciled is None:
                raise PipelineCheckpointConflict(
                    "Pipeline publication cancellation remains uncertain"
                )
            if outcome is not None:
                raise PipelineCheckpointConflict(
                    "Pipeline cancellation does not accept caller-supplied outcomes"
                )
            committed_members = [
                copy.deepcopy(entry)
                for entry in reconciled["targets"]
                if entry.get("status") == "committed"
            ]
            if committed_members:
                _store_committed(updated, intent["operation"], {
                    **copy.deepcopy(reconciled),
                    "status": (
                        "committed"
                        if len(committed_members) == len(reconciled["targets"])
                        else "partial"
                    ),
                })
            marker_attempt = record.get(
                "marker_attempt", record.get("intent_attempt", expected_attempt)
            )
        elif outcome is not None:
            raise PipelineCheckpointConflict(
                "Pipeline cancellation has no admitted publication outcome"
            )
        if record["phase"] != "cancelled":
            _verify_protection_record(updated)
        if record["phase"] != "cancelled":
            cancelled = copy.deepcopy(updated)
            cancelled["generation"] += 1
            cancelled["phase"] = "cancelled"
            cancelled["intent"] = None
            cancelled["intent_attempt"] = None
            cancelled["marker_attempt"] = None
            cancelled["cancellation"] = {
                "attempt": expected_attempt,
                "marker_attempt": marker_attempt,
                "reason": reason,
                "effects_verified": True,
                "committed_members": [
                    copy.deepcopy(entry)
                    for operation in cancelled["committed"].values()
                    if isinstance(operation, dict)
                    for entry in operation.get("targets", ())
                    if isinstance(entry, dict) and entry.get("status") == "committed"
                ],
            }
            cancelled["updated_utc"] = (
                datetime.now(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")
            )
            history_dir = target.parent / "pipeline-history"
            history_path = history_dir / f"{cancelled['run_id']}-{cancelled['attempt']}.json"
            history_serialized = json.dumps(
                cancelled, indent=2, ensure_ascii=False, sort_keys=True
            ) + "\n"
            previous_checkpoint = target.read_bytes()
            try:
                previous_history = history_path.read_bytes()
            except FileNotFoundError:
                previous_history = None
            try:
                result = _write_atomic(history_path, history_serialized, durable=True)
                if getattr(result, "uncertain", False):
                    raise PipelineCheckpointUncertain("Pipeline cancellation history publication outcome is uncertain")
                if not result.success or not history_path.is_file():
                    raise PipelineCheckpointUnavailable(
                        "Pipeline cancellation history could not be persisted"
                    )
                if history_path.read_text(encoding="utf-8") != history_serialized:
                    raise PipelineCheckpointUnavailable(
                        "Pipeline cancellation history readback changed"
                    )
                terminal = _publish_pipeline_record(target, cancelled)
            except PipelineCheckpointUncertain:
                raise
            except (OSError, PipelineCheckpointError):
                _restore_cancel_writes(target, previous_checkpoint)
                _restore_cancel_writes(history_path, previous_history)
                raise
            terminal = {**terminal, "history_path": str(history_path.resolve())}
        try:
            if not store.release_current_run_id(expected_run_id, expected_attempt):
                raise PipelineCheckpointConflict("Pipeline cancellation Coverage claim is owned by another run")
        except OSError as exc:
            raise PipelineCheckpointUnavailable(
                "Pipeline cancellation Coverage claim could not be released"
            ) from exc
    if marker_attempt is not None:
        from handoff import release_pending_publication
        from handoff import _pending_run, _read_manifest_bytes

        root = Path(__file__).resolve().parents[1]
        try:
            _raw_manifest, manifest, _stamp, _origin = _read_manifest_bytes(
                root / "state" / ".handoff.json"
            )
        except (OSError, UnicodeDecodeError, KeyError, TypeError, ValueError) as exc:
            raise PipelineCheckpointConflict(
                "Pipeline cancellation cannot inspect the release marker"
            ) from exc
        active_pending = _pending_run(manifest)
        if active_pending is not None:
            if active_pending != terminal["run_id"]:
                raise PipelineCheckpointConflict(
                    "Pipeline cancellation release marker was replaced"
                )
            released = release_pending_publication(
                root,
                run_id=terminal["run_id"],
                attempt=marker_attempt,
                run_authority=run_authority,
            )
            if released.status != "sealed":
                raise PipelineCheckpointConflict(released.message)
    with publication_fence(target):
        current = _read_pipeline_record(target)
        if current is None or current.get("phase") != "cancelled":
            raise PipelineCheckpointConflict(
                "Pipeline cancellation terminal generation changed before slot release"
            )
        if "history_path" not in terminal:
            raise PipelineCheckpointUnavailable(
                "Pipeline cancellation has no verified terminal history"
            )
        target.unlink()
        try:
            if target.exists():
                raise PipelineCheckpointUnavailable(
                    "Pipeline cancellation slot could not be released"
                )
        except OSError as exc:
            raise PipelineCheckpointUnavailable(
                "Pipeline cancellation slot release could not be verified"
            ) from exc
    return terminal



def _checkpoint_path(artha_dir: Path) -> Path:
    root = Path(artha_dir)
    if root.resolve() == _PROJECT_ROOT.resolve():
        return local_dir() / "session-checkpoint.json"
    return root / _CHECKPOINT_FILE


def _stale_hours(artha_dir: Path) -> float:
    """Return the checkpoint TTL in hours from config, or ``_MAX_AGE_HOURS``."""
    try:
        import sys
        scripts_dir = str(artha_dir / "scripts")
        if scripts_dir not in sys.path:
            sys.path.insert(0, scripts_dir)
        from lib.config_loader import load_config  # noqa: PLC0415
        # Pass the artha_dir-relative config dir so tests can override with tmp_path.
        cfg = load_config("artha_config", str(artha_dir / "config"))
        return float(
            cfg.get("harness", {}).get("agentic", {}).get("checkpoints", {}).get("stale_hours", _MAX_AGE_HOURS)
        )
    except Exception:  # noqa: BLE001
        return float(_MAX_AGE_HOURS)


def _is_enabled(artha_dir: Path) -> bool:
    """Check the harness.agentic.checkpoints.enabled feature flag."""
    try:
        import sys
        scripts_dir = str(artha_dir / "scripts")
        if scripts_dir not in sys.path:
            sys.path.insert(0, scripts_dir)
        from context_offloader import load_harness_flag  # noqa: PLC0415
        return load_harness_flag("agentic.checkpoints.enabled")
    except Exception:  # noqa: BLE001
        return True  # Default: enabled


def read_checkpoint(artha_dir: Path) -> dict[str, Any] | None:
    """Read the current checkpoint state, or None if absent or stale.

    Args:
        artha_dir: Artha project root (e.g. ``Path(".")``).

    Returns:
        Checkpoint dict (always contains ``"last_step"`` and
        ``"timestamp"`` keys, plus any metadata written at checkpoint
        time), or ``None`` when:
        - The checkpoint file does not exist
        - The file is older than ``_MAX_AGE_HOURS``
        - The file contains invalid JSON
        - The feature flag is disabled
    """
    if not _is_enabled(artha_dir):
        return None

    path = _checkpoint_path(artha_dir)
    if not path.exists():
        return None

    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (json.JSONDecodeError, OSError):
        return None

    timestamp_str = data.get("timestamp")
    if not timestamp_str:
        return None

    try:
        ts = datetime.fromisoformat(timestamp_str)
        # Ensure timezone-aware comparison
        if ts.tzinfo is None:
            ts = ts.replace(tzinfo=timezone.utc)
        now = datetime.now(timezone.utc)
        age_hours = (now - ts).total_seconds() / 3600
        if age_hours > _stale_hours(artha_dir):
            return None
    except (ValueError, OverflowError):
        return None

    return data


def write_checkpoint(
    artha_dir: Path,
    last_step: int | float,
    *,
    phase: str | None = None,
    connector_results: dict[str, Any] | None = None,
    domain_signals: dict[str, Any] | None = None,
    **metadata: Any,
) -> None:
    """Write a checkpoint marker after a successful step.

    Creates ``tmp/.checkpoint.json`` with the step number, a UTC timestamp,
    and optional phase-level context for resume support.

    Args:
        artha_dir: Artha project root.
        last_step: The step number that just completed successfully.
        phase: Workflow phase name — ``"preflight"`` | ``"fetch"`` |
            ``"process"`` | ``"reason"`` | ``"finalize"``.
            Stored under the ``phase`` key for resume routing.
        connector_results: Per-connector fetch output dict (fetch phase).
            Stored under ``connector_results``; excluded from checkpoint
            when ``None``.
        domain_signals: Per-domain extracted signals dict (process phase).
            Stored under ``domain_signals``; excluded when ``None``.
        **metadata: Additional per-step metadata (JSON-serialisable).
    """
    if not _is_enabled(artha_dir):
        return

    path = _checkpoint_path(artha_dir)
    path.parent.mkdir(parents=True, exist_ok=True)

    data: dict[str, Any] = {
        "last_step": last_step,
        "timestamp": datetime.now(timezone.utc).isoformat(),
        **({"phase": phase} if phase is not None else {}),
        **({"connector_results": connector_results} if connector_results is not None else {}),
        **({"domain_signals": domain_signals} if domain_signals is not None else {}),
        **metadata,
    }
    serialized = json.dumps(data, indent=2, default=str)
    _write_atomic(path, serialized)


def clear_checkpoint(artha_dir: Path) -> None:
    """Remove the checkpoint file.

    Called at Step 18 cleanup so the next session starts fresh.
    Safe to call even when the file does not exist.

    Args:
        artha_dir: Artha project root.
    """
    path = _checkpoint_path(artha_dir)
    path.unlink(missing_ok=True)


_SESSION_RECAP_FILE = "tmp/_session_recap.yaml"
_SESSION_RECAP_TTL_HOURS = 48


def write_session_recap(
    artha_dir: Path,
    *,
    worked_on: list[str],
    status_changes: list[str],
    decisions: list[str],
    next_actions: list[str],
) -> Path:
    """Write a session recap to ``tmp/_session_recap.yaml``.

    Args:
        artha_dir: Artha project root.
        worked_on: Items worked on during the session.
        status_changes: State/status changes made.
        decisions: Key decisions made.
        next_actions: Actions to take next session.

    Returns:
        Path to the written recap file.
    """
    import yaml  # noqa: PLC0415

    recap = {
        "written_at": datetime.now(timezone.utc).isoformat(),
        "worked_on": list(worked_on),
        "status_changes": list(status_changes),
        "decisions": list(decisions),
        "next_actions": list(next_actions),
    }
    path = artha_dir / _SESSION_RECAP_FILE
    path.parent.mkdir(parents=True, exist_ok=True)
    _write_atomic(path, yaml.dump(recap, allow_unicode=True, sort_keys=False))
    return path


def read_session_recap(artha_dir: Path) -> dict[str, Any] | None:
    """Read the session recap if it exists and is not stale.

    Args:
        artha_dir: Artha project root.

    Returns:
        Parsed recap dict, or None if the file is absent or older than
        ``_SESSION_RECAP_TTL_HOURS`` (48 h).
    """
    import yaml  # noqa: PLC0415

    path = artha_dir / _SESSION_RECAP_FILE
    if not path.exists():
        return None

    try:
        data = yaml.safe_load(path.read_text(encoding="utf-8"))
    except Exception:  # noqa: BLE001
        return None

    if not isinstance(data, dict):
        return None

    written_at_str = data.get("written_at")
    if not written_at_str:
        return None

    try:
        ts = datetime.fromisoformat(str(written_at_str))
        if ts.tzinfo is None:
            ts = ts.replace(tzinfo=timezone.utc)
        age_hours = (datetime.now(timezone.utc) - ts).total_seconds() / 3600
        if age_hours > _SESSION_RECAP_TTL_HOURS:
            return None
    except (ValueError, OverflowError):
        return None

    return data
