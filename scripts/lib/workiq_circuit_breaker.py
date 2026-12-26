"""
workiq_circuit_breaker.py — Circuit-breaker for the WorkIQ connector.

State transitions
─────────────────
  CLOSED  ──[3 consecutive failures]──► OPEN
  OPEN    ──[4h elapsed + probe lock acquired]──► HALF_OPEN (probe)
  HALF_OPEN ──[success]──► CLOSED
  HALF_OPEN ──[failure]──► OPEN (failure_count reset to 0; next probe in 4h)

Persistence
───────────
  State file : tmp/.workiq_breaker.json
  Lock file  : tmp/.workiq_breaker.lock   (half-open probe serialization, F19)

All state writes are atomic: write → tmp file → os.replace() (F18/G5).


"""

from __future__ import annotations

import json
import logging
import os
import time
from enum import Enum
from pathlib import Path
from typing import Optional

log = logging.getLogger(__name__)

_STATE_FILE = Path("tmp/.workiq_breaker.json")
_LOCK_FILE  = Path("tmp/.workiq_breaker.lock")
_TMP_FILE   = Path("tmp/.workiq_breaker.json.tmp")

FAILURE_THRESHOLD = 3
PROBE_INTERVAL_S  = 4 * 3600   # 4 hours


class BreakerState(str, Enum):
    CLOSED    = "CLOSED"
    OPEN      = "OPEN"
    HALF_OPEN = "HALF_OPEN"


# ── Defaults ──────────────────────────────────────────────────────────────────

def _default_state() -> dict:
    return {
        "state": BreakerState.CLOSED,
        "failure_count": 0,
        "last_failure_at": None,   # ISO-like float epoch
        "last_opened_at": None,
        "last_success_at": None,
    }


# ── I/O ───────────────────────────────────────────────────────────────────────

def _read_state() -> dict:
    """Load persisted state; return defaults if file is missing or corrupt."""
    try:
        text = _STATE_FILE.read_text(encoding="utf-8")
        data = json.loads(text)
        # Validate required keys
        for k in ("state", "failure_count"):
            if k not in data:
                raise ValueError(f"missing key: {k}")
        return data
    except FileNotFoundError:
        return _default_state()
    except Exception as exc:
        log.warning("workiq_circuit_breaker: corrupt state file, resetting. (%s)", exc)
        return _default_state()


def _write_state(data: dict) -> None:
    """Atomically persist state (F18/G5): write .tmp → os.replace()."""
    _STATE_FILE.parent.mkdir(parents=True, exist_ok=True)
    _TMP_FILE.write_text(json.dumps(data, indent=2), encoding="utf-8")
    os.replace(_TMP_FILE, _STATE_FILE)


# ── Half-open probe lock (F19) ────────────────────────────────────────────────

def _acquire_probe_lock() -> bool:
    """
    Try to acquire the half-open probe lock.
    Uses exclusive file create — atomic on all platforms.
    Returns True if acquired, False if another process holds it.
    """
    _LOCK_FILE.parent.mkdir(parents=True, exist_ok=True)
    try:
        fd = os.open(str(_LOCK_FILE), os.O_CREAT | os.O_EXCL | os.O_WRONLY)
        os.write(fd, str(os.getpid()).encode())
        os.close(fd)
        return True
    except FileExistsError:
        return False


def _release_probe_lock() -> None:
    try:
        _LOCK_FILE.unlink(missing_ok=True)
    except Exception as exc:
        log.warning("workiq_circuit_breaker: failed to release lock: %s", exc)


# ── Public API ────────────────────────────────────────────────────────────────

def get_state() -> dict:
    """Return the current breaker state dict (read-only snapshot)."""
    return _read_state()


def should_attempt() -> tuple[bool, bool]:
    """
    Determine whether a WorkIQ call should be attempted.

    Returns
    -------
    (attempt: bool, is_probe: bool)
        attempt   — True if the call should proceed
        is_probe  — True if this is a half-open probe (caller must release lock
                    after recording the result via record_success/record_failure)
    """
    data = _read_state()
    state = data["state"]

    if state == BreakerState.CLOSED:
        return True, False

    if state == BreakerState.OPEN:
        last_opened = data.get("last_opened_at") or 0.0
        elapsed = time.time() - float(last_opened)
        if elapsed >= PROBE_INTERVAL_S:
            # Attempt to become the one probe for this window (F19)
            if _acquire_probe_lock():
                log.info(
                    "workiq_circuit_breaker: OPEN → HALF_OPEN probe "
                    "(%.0fs since last open)", elapsed
                )
                data["state"] = BreakerState.HALF_OPEN
                _write_state(data)
                return True, True
            else:
                log.debug(
                    "workiq_circuit_breaker: OPEN, probe lock held by another "
                    "process — skipping WorkIQ"
                )
        return False, False

    if state == BreakerState.HALF_OPEN:
        # Another thread/process set HALF_OPEN but didn't release the lock yet
        # (race between lock-acquire check and state write).  Skip.
        log.debug("workiq_circuit_breaker: HALF_OPEN — probe already in flight, skipping")
        return False, False

    # Unknown state — default safe: allow attempt
    log.warning("workiq_circuit_breaker: unknown state %r, defaulting to CLOSED", state)
    return True, False


def record_success(is_probe: bool = False) -> None:
    """
    Record a successful WorkIQ call.  Transitions to CLOSED from any state.
    Must be called after record_failure / should_attempt when the call succeeds.
    If is_probe=True, releases the probe lock (F19).
    """
    data = _read_state()
    prev_state = data["state"]
    data["state"]          = BreakerState.CLOSED
    data["failure_count"]  = 0
    data["last_success_at"] = time.time()
    _write_state(data)
    if is_probe:
        _release_probe_lock()
    log.info(
        "workiq_circuit_breaker: %s → CLOSED (success%s)",
        prev_state, " [probe]" if is_probe else ""
    )


def record_failure(error: Optional[str] = None, is_probe: bool = False) -> None:
    """
    Record a WorkIQ failure.

    - If failure_count reaches FAILURE_THRESHOLD, transition to OPEN.
    - If is_probe=True (coming from HALF_OPEN), reset to OPEN + release lock.
    """
    data = _read_state()
    prev_state = data["state"]
    now = time.time()

    if is_probe or data["state"] == BreakerState.HALF_OPEN:
        # Probe failed — reset to OPEN; next probe in 4h from now
        data["state"]          = BreakerState.OPEN
        data["failure_count"]  = 0
        data["last_opened_at"] = now
        data["last_failure_at"] = now
        _write_state(data)
        if is_probe:
            _release_probe_lock()
        log.warning(
            "workiq_circuit_breaker: HALF_OPEN → OPEN (probe failed%s)",
            f": {error}" if error else ""
        )
        return

    # Normal failure in CLOSED state
    data["failure_count"] = data.get("failure_count", 0) + 1
    data["last_failure_at"] = now

    if data["failure_count"] >= FAILURE_THRESHOLD:
        data["state"]          = BreakerState.OPEN
        data["last_opened_at"] = now
        _write_state(data)
        log.warning(
            "workiq_circuit_breaker: CLOSED → OPEN "
            "(failure_count=%d >= threshold=%d%s)",
            data["failure_count"], FAILURE_THRESHOLD,
            f"; last_error={error}" if error else ""
        )
    else:
        _write_state(data)
        log.info(
            "workiq_circuit_breaker: failure %d/%d recorded%s",
            data["failure_count"], FAILURE_THRESHOLD,
            f" ({error})" if error else ""
        )


def record_incomplete(is_probe: bool = False) -> None:
    """
    Record a WorkIQ call that returned unverified display output.

    Unverified output is neither a success nor a failure: the failure count is
    preserved. An unverified probe returns the breaker to OPEN for another
    probe interval and releases the probe lock.
    """
    if not is_probe:
        return
    data = _read_state()
    data["state"] = BreakerState.OPEN
    data["last_opened_at"] = time.time()
    _write_state(data)
    _release_probe_lock()
    log.info("workiq_circuit_breaker: HALF_OPEN → OPEN (probe unverified)")


def reset() -> None:
    """
    Force-reset to CLOSED state.  Use only for testing or manual recovery.
    """
    _write_state(_default_state())
    _release_probe_lock()
    log.info("workiq_circuit_breaker: manually reset to CLOSED")
