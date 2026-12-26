"""Synthetic publication retry tests; real reader handles are exercised on Windows."""

import errno
import os
import sys
import threading
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from lib import state_writer
from middleware import _PassthroughMiddleware


def _sharing(code=5):
    error = PermissionError(errno.EACCES, "synthetic access violation")
    error.winerror = code
    return error


@pytest.fixture(autouse=True)
def _windows_and_passthrough(monkeypatch):
    if sys.platform != "win32":
        monkeypatch.setattr(
            state_writer, "sys", SimpleNamespace(platform="win32", path=sys.path, stderr=sys.stderr)
        )
    monkeypatch.setattr(
        state_writer, "_build_middleware_stack", lambda **_kwargs: _PassthroughMiddleware()
    )


def _write(target, content="proposed", **kwargs):
    return state_writer.write(
        target, content, expected_token=state_writer.read_versioned(target)[1],
        snapshot=False, **kwargs,
    )


def _hold_reader(target):
    opened = threading.Event()
    release = threading.Event()
    finished = threading.Event()

    def read():
        with target.open("rb") as stream:
            opened.set()
            release.wait(5)
            assert stream.read() == b"original"
        finished.set()

    reader = threading.Thread(target=read)
    reader.start()
    assert opened.wait(2)
    return reader, release, finished


def _count_replace(monkeypatch, held, on_first=None):
    real = os.replace
    calls = []

    def replace(source, target):
        calls.append(Path(source))
        if len(calls) == 1 and on_first is not None:
            on_first()
        if os.name != "nt" and not held.is_set():
            raise _sharing()
        return real(source, target)

    monkeypatch.setattr(os, "replace", replace)
    return calls


def test_real_reader_release_retries_and_publishes_exact_bytes(tmp_path, monkeypatch):
    target = tmp_path / "state.md"
    target.write_bytes(b"original")
    reader, release, finished = _hold_reader(target)
    timer = threading.Timer(0.18, release.set)
    calls = _count_replace(monkeypatch, release, timer.start)
    try:
        result = _write(target, "proposed\r\n", deadline=time.monotonic() + 1)
        assert result.success
        assert not result.uncertain
        assert target.read_bytes() == b"proposed\r\n"
        assert len(calls) > 1
        assert len(set(calls)) == 1
        assert not list(tmp_path.glob(".state.md-*.tmp"))
    finally:
        release.set()
        timer.cancel()
        reader.join(2)
    assert finished.is_set()


def test_real_reader_past_deadline_refuses_and_cleans_stage(tmp_path, monkeypatch):
    target = tmp_path / "state.md"
    target.write_bytes(b"original")
    reader, release, finished = _hold_reader(target)
    calls = _count_replace(monkeypatch, release)
    start = time.monotonic()
    try:
        result = _write(target, deadline=start + 0.35)
        assert not result.success
        assert not result.uncertain
        assert 1 < len(calls) <= 8
        assert time.monotonic() < start + 1
        assert target.read_bytes() == b"original"
        assert not list(tmp_path.glob(".state.md-*.tmp"))
    finally:
        release.set()
        reader.join(2)
    assert finished.is_set()


def test_no_deadline_real_reader_refuses_after_one_attempt(tmp_path, monkeypatch):
    target = tmp_path / "state.md"
    target.write_bytes(b"original")
    reader, release, finished = _hold_reader(target)
    calls = _count_replace(monkeypatch, release)
    try:
        result = _write(target)
        assert not result.success
        assert not result.uncertain
        assert len(calls) == 1
        assert target.read_bytes() == b"original"
        assert not list(tmp_path.glob(".state.md-*.tmp"))
    finally:
        release.set()
        reader.join(2)
    assert finished.is_set()


def test_omitted_deadline_succeeds_in_one_attempt(tmp_path, monkeypatch):
    target = tmp_path / "state.md"
    target.write_bytes(b"original")
    calls = []
    real_replace = os.replace

    def replace(source, destination):
        calls.append(source)
        return real_replace(source, destination)

    monkeypatch.setattr(os, "replace", replace)
    result = _write(target)
    assert result.success
    assert not result.uncertain
    assert len(calls) == 1
    assert target.read_bytes() == b"proposed"
    assert not list(tmp_path.glob(".state.md-*.tmp"))


def test_conflict_created_during_backoff_refuses_before_publication(tmp_path, monkeypatch):
    from lib import sync_conflicts

    target = tmp_path / "state.md"
    target.write_bytes(b"original")
    conflict = tmp_path / "state-conflict.md"
    calls = []
    scans = []
    real_scan = sync_conflicts.find_conflicts
    real_replace = os.replace

    def scan(path):
        found = real_scan(path)
        scans.append(found)
        return found

    def replace(source, destination):
        calls.append(source)
        if len(calls) == 1:
            raise _sharing()
        return real_replace(source, destination)

    def backoff(_duration):
        assert len(calls) == 1
        conflict.write_bytes(b"conflict copy")

    monkeypatch.setattr(sync_conflicts, "find_conflicts", scan)
    monkeypatch.setattr(os, "replace", replace)
    monkeypatch.setattr(state_writer.time, "sleep", backoff)
    with pytest.raises(state_writer.StateWriteConflict, match="conflict copy present"):
        _write(target, deadline=time.monotonic() + 1)
    assert len(calls) == 1
    assert scans == [[], [], [conflict]]
    assert target.read_bytes() == b"original"
    assert conflict.read_bytes() == b"conflict copy"
    assert not list(tmp_path.glob(".state.md-*.tmp"))


def test_conflict_scan_unknown_during_backoff_refuses(tmp_path, monkeypatch):
    from lib import sync_conflicts

    target = tmp_path / "state.md"
    target.write_bytes(b"original")
    scans = []
    calls = []

    def scan(path):
        scans.append(path)
        if len(scans) == 3:
            raise sync_conflicts.ConflictScanUnknown("synthetic scan failure")
        return []

    def replace(*args):
        calls.append(args)
        raise _sharing()

    monkeypatch.setattr(sync_conflicts, "find_conflicts", scan)
    monkeypatch.setattr(os, "replace", replace)
    with pytest.raises(state_writer.StateWriteConflict, match="conflict status unknown"):
        _write(target, deadline=time.monotonic() + 1)
    assert len(calls) == 1
    assert len(scans) == 3
    assert target.read_bytes() == b"original"
    assert not list(tmp_path.glob(".state.md-*.tmp"))


@pytest.mark.parametrize("same_bytes", [False, True])
def test_revision_changed_between_attempts_refuses_without_overwrite(
    tmp_path, monkeypatch, same_bytes,
):
    target = tmp_path / "state.md"
    target.write_bytes(b"original")
    calls = []
    real = os.replace

    def replace(source, destination):
        calls.append(source)
        if len(calls) == 1:
            if same_bytes:
                replacement = tmp_path / "replacement"
                replacement.write_bytes(b"original")
                real(replacement, target)
            else:
                target.write_bytes(b"concurrent")
            raise _sharing()
        return real(source, destination)

    monkeypatch.setattr(os, "replace", replace)
    with pytest.raises(state_writer.StateWriteConflict, match="changed"):
        _write(target, deadline=time.monotonic() + 1)
    assert len(calls) == 1
    assert target.read_bytes() == (b"original" if same_bytes else b"concurrent")
    assert not list(tmp_path.glob(".state.md-*.tmp"))


def test_missing_parent_is_not_retried(tmp_path, monkeypatch):
    target = tmp_path / "state.md"
    target.write_bytes(b"original")
    calls = []

    def replace(source, destination):
        calls.append(source)
        raise FileNotFoundError(errno.ENOENT, "parent missing")

    monkeypatch.setattr(os, "replace", replace)
    result = _write(target)
    assert not result.success
    assert not result.uncertain
    assert len(calls) == 1
    assert target.read_bytes() == b"original"
    assert not list(tmp_path.glob(".state.md-*.tmp"))


def test_commit_then_sharing_error_is_uncertain_and_not_retried(tmp_path, monkeypatch):
    target = tmp_path / "state.md"
    target.write_bytes(b"original")
    calls = []
    real = os.replace

    def replace(source, destination):
        calls.append(source)
        real(source, destination)
        raise _sharing(32)

    monkeypatch.setattr(os, "replace", replace)
    result = _write(target, deadline=time.monotonic() + 1)
    assert not result.success
    assert result.uncertain
    assert len(calls) == 1
    assert target.read_bytes() == b"proposed"
    assert not list(tmp_path.glob(".state.md-*.tmp"))


def test_expired_deadline_does_not_attempt_replace(tmp_path, monkeypatch):
    target = tmp_path / "state.md"
    target.write_bytes(b"original")
    calls = []
    monkeypatch.setattr(os, "replace", lambda *args: calls.append(args))
    result = _write(target, deadline=time.monotonic() - 1)
    assert not result.success
    assert not result.uncertain
    assert not calls
    assert target.read_bytes() == b"original"
    assert not list(tmp_path.glob(".state.md-*.tmp"))


def test_rechecks_handoff_before_each_attempt(tmp_path, monkeypatch):
    target = tmp_path / "state.md"
    target.write_bytes(b"original")
    calls = []
    admissions = []
    admission = state_writer.HandoffAdmission("revision", None, None)
    monkeypatch.setattr(
        state_writer, "_require_current_handoff",
        lambda _path, **kwargs: admissions.append(kwargs) or admission,
    )

    def replace(source, destination):
        calls.append(source)
        if len(calls) == 1:
            raise _sharing()
        return real(source, destination)

    real = os.replace
    monkeypatch.setattr(os, "replace", replace)
    result = _write(target, deadline=time.monotonic() + 1)
    assert result.success
    assert len(calls) == 2
    assert [entry.get("expected") for entry in admissions].count(admission) == 3


def test_retry_attempts_are_capped(tmp_path, monkeypatch):
    target = tmp_path / "state.md"
    target.write_bytes(b"original")
    calls = []

    def replace(*args):
        calls.append(args)
        raise _sharing()

    monkeypatch.setattr(os, "replace", replace)
    monkeypatch.setattr(state_writer.time, "monotonic", lambda: 10)
    monkeypatch.setattr(state_writer.time, "sleep", lambda _duration: None)
    result = _write(target, deadline=100)
    assert not result.success
    assert not result.uncertain
    assert len(calls) == 8
    assert target.read_bytes() == b"original"
    assert not list(tmp_path.glob(".state.md-*.tmp"))


@pytest.mark.parametrize("deadline", [float("nan"), float("inf"), float("-inf")])
def test_nonfinite_deadline_refuses_before_staging(tmp_path, monkeypatch, deadline):
    target = tmp_path / "state.md"
    target.write_bytes(b"original")
    calls = []
    stages = []
    real_replace = os.replace
    real_mkstemp = state_writer.tempfile.mkstemp

    def replace(source, destination):
        calls.append(source)
        return real_replace(source, destination)

    def mkstemp(*args, **kwargs):
        stages.append(args)
        return real_mkstemp(*args, **kwargs)

    monkeypatch.setattr(state_writer.tempfile, "mkstemp", mkstemp)
    monkeypatch.setattr(os, "replace", replace)
    with pytest.raises(state_writer.StateWriteConflict, match="deadline is invalid"):
        _write(target, deadline=deadline)
    assert not calls
    assert not stages
    assert target.read_bytes() == b"original"
    assert not list(tmp_path.glob(".state.md-*.tmp"))


@pytest.mark.parametrize("deadline", [True, "not-a-deadline"])
def test_invalid_deadline_type_refuses_without_stage(tmp_path, monkeypatch, deadline):
    target = tmp_path / "state.md"
    target.write_bytes(b"original")
    calls = []
    monkeypatch.setattr(os, "replace", lambda *args: calls.append(args))
    with pytest.raises(state_writer.StateWriteConflict, match="deadline is invalid"):
        _write(target, deadline=deadline)
    assert not calls
    assert target.read_bytes() == b"original"
    assert not list(tmp_path.glob(".state.md-*.tmp"))


def test_non_windows_sharing_error_is_not_retried(tmp_path, monkeypatch):
    target = tmp_path / "state.md"
    target.write_bytes(b"original")
    calls = []

    def replace(*args):
        calls.append(args)
        raise _sharing()

    monkeypatch.setattr(os, "replace", replace)
    monkeypatch.setattr(
        state_writer, "sys", SimpleNamespace(platform="linux", path=sys.path, stderr=sys.stderr)
    )
    result = _write(target)
    assert not result.success
    assert not result.uncertain
    assert len(calls) == 1
    assert target.read_bytes() == b"original"


def test_unverifiable_replace_is_uncertain_without_retry(tmp_path, monkeypatch):
    target = tmp_path / "state.md"
    target.write_bytes(b"original")
    calls = []
    real_read = state_writer._read_bytes_and_token

    def replace(*args):
        calls.append(args)
        raise _sharing()

    def read(path):
        if calls and path == target:
            raise PermissionError("synthetic read failure")
        return real_read(path)

    monkeypatch.setattr(os, "replace", replace)
    monkeypatch.setattr(state_writer, "_read_bytes_and_token", read)
    result = _write(target, deadline=time.monotonic() + 1)
    assert not result.success
    assert result.uncertain
    assert len(calls) == 1
    assert target.read_bytes() == b"original"
    assert not list(tmp_path.glob(".state.md-*.tmp"))
