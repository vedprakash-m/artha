"""
tests/lib/test_workiq_circuit_breaker.py — Unit tests for WorkIQ circuit-breaker.

Covers:
  - CLOSED → OPEN after FAILURE_THRESHOLD consecutive failures
  - OPEN → HALF_OPEN after probe interval elapses + lock acquired
  - HALF_OPEN → CLOSED on success (probe lock released)
  - HALF_OPEN → OPEN on failure (probe lock released, last_opened_at reset)
  - Atomic write: .tmp file → os.replace() (F18/G5)
  - Concurrent probe serialization: second attempt blocked if lock held (F19)
  - reset() returns to CLOSED

Authority: artha-tech-spec.md §38.3 (originally specs/mcp-hybrid.md §F6, F18, F19)
Run: pytest tests/lib/test_workiq_circuit_breaker.py -v
"""
from __future__ import annotations

import json
from pathlib import Path

import pytest

# ---------------------------------------------------------------------------
# Path setup
# ---------------------------------------------------------------------------
_SCRIPTS_LIB = Path(__file__).resolve().parents[2] / "scripts"


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------

@pytest.fixture()
def breaker(tmp_path, monkeypatch):
    """Redirect all circuit-breaker paths into tmp_path and return the module."""
    import lib.workiq_circuit_breaker as cb

    state_file = tmp_path / ".workiq_breaker.json"
    lock_file  = tmp_path / ".workiq_breaker.lock"
    tmp_file   = tmp_path / ".workiq_breaker.json.tmp"

    monkeypatch.setattr(cb, "_STATE_FILE", state_file)
    monkeypatch.setattr(cb, "_LOCK_FILE",  lock_file)
    monkeypatch.setattr(cb, "_TMP_FILE",   tmp_file)

    # Reset the in-process state before each test
    cb.reset()

    return cb


# ---------------------------------------------------------------------------
# Tests
# ---------------------------------------------------------------------------

class TestClosedToOpen:
    def test_open_after_threshold_failures(self, breaker):
        """CLOSED transitions to OPEN after FAILURE_THRESHOLD failures."""
        for _ in range(breaker.FAILURE_THRESHOLD):
            attempt, is_probe = breaker.should_attempt()
            assert attempt is True
            breaker.record_failure()

        data = breaker.get_state()
        assert data["state"] == breaker.BreakerState.OPEN
        assert data["failure_count"] >= breaker.FAILURE_THRESHOLD

    def test_no_open_below_threshold(self, breaker):
        """CLOSED stays CLOSED before FAILURE_THRESHOLD is reached."""
        for _ in range(breaker.FAILURE_THRESHOLD - 1):
            breaker.record_failure()

        data = breaker.get_state()
        assert data["state"] == breaker.BreakerState.CLOSED

    def test_success_resets_closed(self, breaker):
        """Success while CLOSED keeps state CLOSED and resets failure_count."""
        breaker.record_failure()
        breaker.record_success()
        data = breaker.get_state()
        assert data["state"] == breaker.BreakerState.CLOSED
        assert data["failure_count"] == 0


class TestOpenToHalfOpen:
    def test_skips_when_open_within_interval(self, breaker, monkeypatch):
        """OPEN breaker returns (False, False) if probe interval has not elapsed."""
        # Force OPEN state directly
        for _ in range(breaker.FAILURE_THRESHOLD):
            breaker.record_failure()

        # Ensure last_opened_at is very recent (now)
        monkeypatch.setattr(breaker, "PROBE_INTERVAL_S", 9999)

        attempt, is_probe = breaker.should_attempt()
        assert attempt is False
        assert is_probe is False

    def test_allows_probe_after_interval(self, breaker, monkeypatch):
        """OPEN breaker allows probe when probe interval has elapsed."""
        for _ in range(breaker.FAILURE_THRESHOLD):
            breaker.record_failure()

        # Pretend probe interval is 0 (already elapsed)
        monkeypatch.setattr(breaker, "PROBE_INTERVAL_S", 0)

        attempt, is_probe = breaker.should_attempt()
        assert attempt is True
        assert is_probe is True

    def test_open_skips_if_lock_held(self, breaker, monkeypatch):
        """Second concurrent probe is blocked when lock file exists."""
        for _ in range(breaker.FAILURE_THRESHOLD):
            breaker.record_failure()

        monkeypatch.setattr(breaker, "PROBE_INTERVAL_S", 0)

        # First probe acquires the lock
        attempt1, is_probe1 = breaker.should_attempt()
        assert attempt1 is True
        assert is_probe1 is True

        # Second probe: lock is held — should be blocked
        attempt2, is_probe2 = breaker.should_attempt()
        assert attempt2 is False
        assert is_probe2 is False


class TestHalfOpenTransitions:
    def _force_half_open(self, breaker, monkeypatch):
        """Helper: drive breaker to HALF_OPEN state."""
        for _ in range(breaker.FAILURE_THRESHOLD):
            breaker.record_failure()
        monkeypatch.setattr(breaker, "PROBE_INTERVAL_S", 0)
        breaker.should_attempt()  # transitions → HALF_OPEN, acquires lock

    def test_half_open_success_closes(self, breaker, monkeypatch):
        """HALF_OPEN → CLOSED on probe success; lock is released."""
        self._force_half_open(breaker, monkeypatch)
        breaker.record_success(is_probe=True)

        data = breaker.get_state()
        assert data["state"] == breaker.BreakerState.CLOSED
        assert data["failure_count"] == 0
        # Lock must be released
        assert not breaker._LOCK_FILE.exists()

    def test_half_open_failure_reopens(self, breaker, monkeypatch):
        """HALF_OPEN → OPEN on probe failure; lock is released; last_opened_at reset."""
        self._force_half_open(breaker, monkeypatch)
        breaker.record_failure(is_probe=True)

        data = breaker.get_state()
        assert data["state"] == breaker.BreakerState.OPEN
        assert data["failure_count"] == 0   # reset on probe fail
        assert data["last_opened_at"] is not None
        # Lock must be released
        assert not breaker._LOCK_FILE.exists()


class TestAtomicWrite:
    def test_tmp_replaced_by_state_file(self, breaker):
        """State is written to .tmp then atomically replaced (F18)."""
        # After reset() (called in fixture) the state file must exist at
        # _STATE_FILE, not at _TMP_FILE.
        assert breaker._STATE_FILE.exists()
        assert not breaker._TMP_FILE.exists()

    def test_state_file_valid_json(self, breaker):
        """State file contains valid JSON with required keys."""
        data = json.loads(breaker._STATE_FILE.read_text(encoding="utf-8"))
        assert "state" in data
        assert "failure_count" in data


class TestReset:
    def test_reset_returns_closed(self, breaker):
        """reset() unconditionally returns breaker to CLOSED."""
        for _ in range(breaker.FAILURE_THRESHOLD):
            breaker.record_failure()
        assert breaker.get_state()["state"] == breaker.BreakerState.OPEN

        breaker.reset()
        data = breaker.get_state()
        assert data["state"] == breaker.BreakerState.CLOSED
        assert data["failure_count"] == 0
        assert not breaker._LOCK_FILE.exists()
