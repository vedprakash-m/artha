"""tests/unit/test_state_writer.py — Unit tests for scripts/lib/state_writer.py

Wave 0 verification suite.

Coverage:
  - write() creates a file atomically (tempfile → os.replace pattern)
  - write() returns WriteResult with success=True on success
  - write() creates a snapshot when file already exists (snapshot=True)
  - write() skips snapshot for new files
  - write() returns success=False when middleware blocks the write
  - write() cleans up tempfile on OS error (rollback)
  - write() calls middleware before_write and after_write
  - write_atomic() creates file without middleware
  - write_atomic() returns WriteResult with success=True on success
  - write_atomic() is crash-safe (atomic write)
  - WriteResult fields: path, success, snapshot_path, middleware_log
"""
from __future__ import annotations

import base64
from datetime import datetime, timezone
import hashlib
import json
import os
import stat
import sys
import tempfile
import time
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest


# conftest adds scripts/ and project root to sys.path
from lib import state_writer
from lib.state_writer import (
    StateWriteConflict,
    WriteResult,
    create_if_absent_token,
    read_versioned,
    write as _raw_write,
    write_atomic,
)


def write(path, content, **kwargs):
    if "expected_token" not in kwargs:
        token = read_versioned(path)[1] if path.exists() else create_if_absent_token(path)
        kwargs["expected_token"] = token
    return _raw_write(path, content, **kwargs)


class _FakeSnapshotVault:
    def encrypt_artifact(self, text):
        return b"sealed:" + base64.b64encode(text.encode("utf-8"))

    def read_artifact(self, path):
        raw = path.read_bytes()
        return base64.b64decode(raw[len(b"sealed:"):]).decode("utf-8")


@pytest.fixture(autouse=True)
def encrypted_snapshot_storage(tmp_path, monkeypatch):
    from lib import state_snapshot

    monkeypatch.setenv(
        "ARTHA_LOCAL_DIR", str(tmp_path.parent / f"{tmp_path.name}-local")
    )
    monkeypatch.setattr(
        state_snapshot,
        "_vault_for_snapshots",
        lambda _directory: _FakeSnapshotVault(),
    )


# ---------------------------------------------------------------------------
# WriteResult dataclass
# ---------------------------------------------------------------------------


class _OsNamed:
    """Rename the platform for one module; a global os.name breaks pathlib on Python 3.11."""

    def __init__(self, name):
        self.name = name

    def __getattr__(self, attribute):
        return getattr(os, attribute)


class TestWriteResult:
    def test_default_fields(self, tmp_path):
        r = WriteResult(path=tmp_path / "state.md", success=True)
        assert r.snapshot_path is None
        assert r.middleware_log == []

    def test_fields_assigned(self, tmp_path):
        snap = tmp_path / "snap.bak"
        r = WriteResult(
            path=tmp_path / "state.md",
            success=False,
            snapshot_path=snap,
            middleware_log=["a", "b"],
        )
        assert r.success is False
        assert r.snapshot_path == snap
        assert r.middleware_log == ["a", "b"]


# ---------------------------------------------------------------------------
# write_atomic
# ---------------------------------------------------------------------------


class TestWriteAtomic:
    def test_creates_file(self, tmp_path):
        target = tmp_path / "checkpoint.json"
        result = write_atomic(target, '{"step": 1}')
        assert result.success is True
        assert target.exists()
        assert target.read_text(encoding="utf-8") == '{"step": 1}'

    def test_overwrites_existing(self, tmp_path):
        target = tmp_path / "checkpoint.json"
        target.write_text("old", encoding="utf-8")
        result = write_atomic(target, "new")
        assert result.success is True
        assert target.read_text(encoding="utf-8") == "new"

    def test_creates_parent_dirs(self, tmp_path):
        target = tmp_path / "sub" / "dir" / "checkpoint.json"
        result = write_atomic(target, "data")
        assert result.success is True
        assert target.exists()

    def test_result_path_matches(self, tmp_path):
        target = tmp_path / "f.json"
        result = write_atomic(target, "x")
        assert result.path == target

    def test_no_leftover_tmp_file_on_success(self, tmp_path):
        target = tmp_path / "f.json"
        write_atomic(target, "x")
        tmp_files = list(tmp_path.rglob(".body-*.tmp"))
        assert tmp_files == [], "Temp file leaked after successful write"

    def test_accepts_kwargs_gracefully(self, tmp_path):
        """write_atomic accepts **kwargs for forward-compat — they are ignored."""
        target = tmp_path / "f.json"
        result = write_atomic(target, "data", domain="test", source="test")
        assert result.success is True

    def test_verify_before_replace_refuses_publication(self, tmp_path):
        target = tmp_path / "briefing.md"
        result = write_atomic(
            target,
            "canonical\n",
            verify_before_replace=lambda: (_ for _ in ()).throw(
                ValueError("synthetic identity change")
            ),
        )
        assert result.success is False
        assert not target.exists()

    def test_verify_directory_runs_before_body_write_and_cleans_temp(
        self, tmp_path, monkeypatch
    ):
        target = tmp_path / "briefing.md"
        checked = []
        original_fdopen = state_writer.os.fdopen

        def checked_fdopen(*args, **kwargs):
            assert checked == ["verified"]
            return original_fdopen(*args, **kwargs)

        monkeypatch.setattr(state_writer.os, "fdopen", checked_fdopen)
        result = write_atomic(
            target,
            "canonical\n",
            verify_directory=lambda: checked.append("verified"),
            verify_before_replace=lambda: (_ for _ in ()).throw(
                ValueError("synthetic identity change")
            ),
        )
        assert result.success is False
        assert checked == ["verified"]
        assert not target.exists()
        assert list(tmp_path.rglob(".body-*.tmp")) == []

    def test_verify_directory_refusal_closes_and_removes_temp(self, tmp_path):
        target = tmp_path / "briefing.md"
        result = write_atomic(
            target,
            "must not be written\n",
            verify_directory=lambda: (_ for _ in ()).throw(
                ValueError("synthetic directory identity change")
            ),
        )
        assert result.success is False
        assert not target.exists()
        assert list(tmp_path.rglob(".body-*.tmp")) == []

    def test_verify_directory_refuses_swapped_temp_entry(self, tmp_path):
        target = tmp_path / "briefing.md"
        held = tmp_path / ".held-original"

        def swap_temp_entry():
            temp = next(tmp_path.rglob(".body-*.tmp"))
            temp.rename(held)
            temp.write_bytes(b"foreign temp bytes\n")

        try:
            result = write_atomic(
                target,
                "authorized body\n",
                verify_directory=swap_temp_entry,
                verify_before_replace=swap_temp_entry,
            )
        finally:
            held.unlink(missing_ok=True)
        assert result.success is False
        assert not target.exists()
        assert all(path.read_bytes() == b"foreign temp bytes\n"
                   for path in tmp_path.rglob(".body-*.tmp"))
        for path in list(tmp_path.rglob(".body-*.tmp")):
            path.unlink()
            (path.parent / ".artha-writer-owner").unlink(missing_ok=True)
            path.parent.rmdir()

    def test_verify_directory_binds_entry_to_open_temp_handle(
            self, tmp_path, monkeypatch):
        target = tmp_path / "briefing.md"
        original_stat = state_writer.os.stat
        mismatched = False

        def different_temp_entry(path, *args, **kwargs):
            nonlocal mismatched
            observed = original_stat(path, *args, **kwargs)
            if Path(path).name.startswith(".body-") and not mismatched:
                mismatched = True
                return SimpleNamespace(
                    st_dev=observed.st_dev,
                    st_ino=observed.st_ino + 1,
                    st_mode=observed.st_mode,
                )
            return observed

        monkeypatch.setattr(state_writer.os, "stat", different_temp_entry)
        result = write_atomic(target, "authorized body\n")
        assert result.success is False
        assert not target.exists()
        assert list(tmp_path.rglob(".body-*.tmp")) == []

    @pytest.mark.parametrize("fail_on_call", [2, 3])
    def test_verify_directory_rechecks_handle_at_each_boundary(
            self, tmp_path, monkeypatch, fail_on_call):
        target = tmp_path / "briefing.md"
        original_stat = state_writer.os.stat
        calls = 0

        def changing_temp_entry(path, *args, **kwargs):
            nonlocal calls
            observed = original_stat(path, *args, **kwargs)
            if Path(path).name.startswith(".body-"):
                calls += 1
                if calls == fail_on_call:
                    return SimpleNamespace(
                        st_dev=observed.st_dev,
                        st_ino=observed.st_ino + 1,
                        st_mode=observed.st_mode,
                    )
            return observed

        monkeypatch.setattr(state_writer.os, "stat", changing_temp_entry)
        result = write_atomic(target, "authorized body\n")
        assert result.success is False
        assert calls >= fail_on_call
        assert not target.exists()
        assert list(tmp_path.rglob(".body-*.tmp")) == []

    def test_preserves_lf_bytes(self, tmp_path):
        target = tmp_path / "briefing.md"
        result = write_atomic(target, "one\ntwo\n")
        assert result.success is True
        assert target.read_bytes() == b"one\ntwo\n"

    def test_refuse_existing_does_not_replace_target(self, tmp_path):
        target = tmp_path / "briefing.md"
        target.write_text("original\n", encoding="utf-8")
        result = write_atomic(target, "replacement\n", refuse_existing=True)
        assert result.success is False
        assert target.read_text(encoding="utf-8") == "original\n"

    @pytest.mark.parametrize("refuse_existing", [False, True])
    @pytest.mark.parametrize("existing", [False, True])
    def test_published_destination_must_match_verified_temp_handle(
            self, tmp_path, monkeypatch, refuse_existing, existing):
        target = tmp_path / "briefing.md"
        if existing:
            target.write_bytes(b"old destination\n")
        original_link = state_writer.os.link
        original_replace = state_writer.os.replace

        def replace_published(src, dst, **_kwargs):
            if refuse_existing:
                Path(dst).unlink(missing_ok=True)
                original_link(src, dst)
            else:
                original_replace(src, dst)
            Path(dst).unlink()
            Path(dst).write_bytes(b"foreign replacement\n")

        monkeypatch.setattr(
            state_writer, "_publish_private_temp", replace_published
        )
        result = write_atomic(
            target,
            "authorized body\n",
            refuse_existing=refuse_existing,
        )
        assert result.success is False
        assert result.uncertain is True
        assert target.read_bytes() == b"foreign replacement\n"

    def test_publication_keeps_verified_inode_from_being_reused(self, tmp_path, monkeypatch):
        target = tmp_path / "briefing.md"
        original_replace = state_writer.os.replace
        identities = []

        def replace_published(src, dst, **_kwargs):
            original_replace(src, dst)
            previous = os.stat(dst)
            identities.append((previous.st_dev, previous.st_ino))
            Path(dst).unlink()
            Path(dst).write_bytes(b"foreign replacement\n")
            if os.name == "nt":
                monkeypatch.setattr(state_writer.os, "stat", lambda path, **kwargs: previous
                                    if Path(path) == target else original_stat(path, **kwargs))

        original_stat = state_writer.os.stat
        monkeypatch.setattr(state_writer, "_publish_private_temp", replace_published)
        result = write_atomic(target, "authorized body\n")
        assert identities and result.success is False
        assert result.uncertain is True
        assert target.read_bytes() == b"foreign replacement\n"

    def test_forced_inode_reuse_rejects_foreign_content(self, tmp_path, monkeypatch):
        target = tmp_path / "briefing.md"
        original_fstat = os.fstat
        original_open = os.open
        original_replace = os.replace
        destination_fds = set()
        staged = []

        def open_target(path, *args, **kwargs):
            fd = original_open(path, *args, **kwargs)
            if Path(path) == target:
                destination_fds.add(fd)
            return fd

        def fake_fstat(fd):
            observed = original_fstat(fd)
            if fd in destination_fds:
                return SimpleNamespace(st_dev=staged[0].st_dev, st_ino=staged[0].st_ino,
                                       st_mode=observed.st_mode)
            if not staged:
                staged.append(observed)
            return observed

        def replace_published(src, dst, **_kwargs):
            original_replace(src, dst)
            Path(dst).unlink()
            Path(dst).write_bytes(b"foreign replacement\n")

        monkeypatch.setattr(state_writer.os, "open", open_target)
        monkeypatch.setattr(state_writer.os, "fstat", fake_fstat)
        monkeypatch.setattr(state_writer, "_publish_private_temp", replace_published)
        result = write_atomic(target, "authorized body\n")
        assert result.success is False
        assert result.uncertain is True
        assert "published path content does not match" in result.middleware_log[-1]
        assert target.read_bytes() == b"foreign replacement\n"

    def test_encoding_failure_is_guarded_before_publication(self, tmp_path):
        target = tmp_path / "briefing.md"
        target.write_bytes(b"old\n")
        result = write_atomic(target, "\ud800")
        assert result.success is False and result.uncertain is False
        assert target.read_bytes() == b"old\n"
        assert not list(tmp_path.rglob(".body-*.tmp"))

    def test_identity_mismatch_is_checked_before_hashing(self, tmp_path, monkeypatch):
        target = tmp_path / "briefing.md"
        original_open = os.open
        original_fstat = os.fstat
        destination_fds = set()
        staged = []

        def open_target(path, *args, **kwargs):
            fd = original_open(path, *args, **kwargs)
            if Path(path) == target:
                destination_fds.add(fd)
            return fd

        def fake_fstat(fd):
            observed = original_fstat(fd)
            if fd in destination_fds:
                return SimpleNamespace(st_dev=staged[0].st_dev, st_ino=staged[0].st_ino + 1,
                                       st_mode=observed.st_mode)
            if not staged:
                staged.append(observed)
            return observed

        monkeypatch.setattr(state_writer.os, "open", open_target)
        monkeypatch.setattr(state_writer.os, "fstat", fake_fstat)
        monkeypatch.setattr(state_writer.hashlib, "file_digest", lambda *_args: pytest.fail("hashed wrong identity"))
        result = write_atomic(target, "authorized body\n")
        assert result.success is False and result.uncertain is True
        assert "published path no longer matches temporary handle" in result.middleware_log[-1]
        assert target.read_bytes() == b"authorized body\n"

    def test_atomic_temp_uses_verified_private_directory_before_creation(
            self, tmp_path, monkeypatch):
        events = []
        original_mkstemp = state_writer.tempfile.mkstemp
        target = tmp_path / "destination" / "briefing.md"
        target.parent.mkdir()

        def checked_mkstemp(*args, **kwargs):
            directory = Path(kwargs["dir"])
            if os.name == "nt":
                assert events == ["verified"]
            else:
                assert directory.stat().st_mode & 0o777 == 0o700
            assert directory.parent == target.parent
            events.append("created")
            return original_mkstemp(*args, **kwargs)

        monkeypatch.setattr(state_writer.tempfile, "mkstemp", checked_mkstemp)

        def create_run_directory(root, **_kwargs):
            path = root / "write-test"
            path.mkdir(mode=0o700)
            return path

        monkeypatch.setattr(
            state_writer, "_create_private_run_directory", create_run_directory
        )

        def verified(path):
            path.mkdir(parents=True, exist_ok=True)
            events.append("verified")

        monkeypatch.setattr(state_writer, "_verify_private_directory", verified)
        monkeypatch.setattr(
            state_writer,
            "_publish_private_temp",
            lambda source, destination, **_kwargs: os.replace(
                source, destination
            ),
        )
        result = write_atomic(target, "authorized body\n")

        assert result.success is True
        assert events == ["verified", "created"]
        assert target.read_text(encoding="utf-8") == "authorized body\n"
        assert list(target.parent.glob(".artha-tmp-*")) == []

    def test_atomic_temp_is_hidden_sibling_on_destination_volume(
            self, tmp_path, monkeypatch):
        destination = tmp_path / "destination" / "briefing.md"
        destination.parent.mkdir()
        monkeypatch.setattr(Path, "home", lambda: tmp_path / "other-home")
        observed = state_writer._new_private_atomic_directory(
            destination.parent
        )
        try:
            assert observed.parent == destination.parent
            assert observed.name.startswith(".artha-tmp-")
        finally:
            (observed / ".artha-writer-owner").unlink()
            observed.rmdir()

    def test_managed_staging_uses_offsync_private_directory_only(
            self, tmp_path, monkeypatch):
        destination = tmp_path / "checkout" / "tmp" / "briefing.md"
        destination.parent.mkdir(parents=True)
        offsync = tmp_path / "offsync"
        offsync.mkdir()
        monkeypatch.setattr(
            state_writer, "_destination_volume", lambda _path: ("volume", 1)
        )
        monkeypatch.setattr(
            state_writer, "_same_volume",
            lambda _left, _right: True,
        )
        monkeypatch.setattr(state_writer, "_verify_private_directory", lambda _path: None)
        monkeypatch.setattr(
            state_writer,
            "_create_private_run_directory",
            lambda root, **kwargs: Path(
                tempfile.mkdtemp(prefix=kwargs["prefix"], dir=root)
            ),
        )
        monkeypatch.setattr(
            state_writer,
            "_publish_private_temp",
            lambda source, destination, **_kwargs: os.replace(
                source, destination
            ),
        )

        result = write_atomic(
            destination,
            "private body\n",
            refuse_existing=True,
            managed_staging_root=offsync,
        )

        assert result.success is True
        assert destination.read_text(encoding="utf-8") == "private body\n"
        assert not list(destination.parent.glob(".artha-tmp-*"))
        assert not list(offsync.glob(".artha-stage-*"))

    def test_managed_staging_cross_volume_is_held(
            self, tmp_path, monkeypatch):
        destination = tmp_path / "checkout" / "tmp" / "briefing.md"
        destination.parent.mkdir(parents=True)
        offsync = tmp_path / "offsync"
        offsync.mkdir()
        monkeypatch.setattr(
            state_writer, "_same_volume", lambda _left, _right: False
        )

        result = write_atomic(
            destination,
            "private body\n",
            refuse_existing=True,
            managed_staging_root=offsync,
        )

        assert result.success is False
        assert "off-sync volume" in result.middleware_log[-1]
        assert not destination.exists()
        assert not list(offsync.glob(".artha-stage-*"))

    def test_managed_staging_creates_private_run_directory(
            self, tmp_path, monkeypatch):
        root = tmp_path / "offsync"
        root.mkdir()
        monkeypatch.setattr(state_writer, "_verify_private_directory", lambda _p: None)
        created = state_writer._new_private_atomic_directory(
            tmp_path, managed_staging_root=root
        )
        assert os.fspath(Path(created).parent) == os.fspath(root)
        (created / ".artha-writer-owner").unlink()
        created.rmdir()

    def test_destination_volume_refuses_missing_windows_identity(
            self, tmp_path, monkeypatch):
        monkeypatch.setattr(state_writer, "os", _OsNamed("nt"))
        monkeypatch.setattr(
            state_writer, "_destination_directory_identity", lambda _p: None
        )
        with pytest.raises(ValueError, match="unavailable"):
            state_writer._destination_volume(tmp_path)

    def test_stale_atomic_leftovers_are_cleaned_selectively(
            self, tmp_path, monkeypatch):
        offsync = tmp_path / "offsync"
        checkout = tmp_path / "checkout"
        offsync.mkdir()
        checkout.mkdir()
        old = offsync / ".artha-stage-aaaaaaaaaaaaaaaa"
        old.mkdir(mode=0o700)
        (old / ".artha-writer-owner").write_text(
            "state-writer:pid\n", encoding="utf-8"
        )
        old_temp = old / ".body-old.tmp"
        old_temp.write_text("temp", encoding="utf-8")
        old_file = offsync / ".unrelated-file"
        old_file.write_text("keep", encoding="utf-8")
        fresh = checkout / ".artha-tmp-bbbbbbbbbbbbbbbb"
        fresh.mkdir()
        wrong_name = checkout / "not-artha-tmp-old"
        wrong_name.mkdir()
        old_sibling = checkout / ".artha-tmp-cccccccccccccccc"
        old_sibling.mkdir(mode=0o700)
        (old_sibling / ".artha-writer-owner").write_text(
            "state-writer:pid\n", encoding="utf-8"
        )
        (old_sibling / ".body-old.tmp").write_text("temp", encoding="utf-8")
        old_time = time.time() - 7200
        os.utime(old, (old_time, old_time))
        os.utime(old_sibling, (old_time, old_time))
        os.utime(fresh, (time.time(), time.time()))
        os.utime(wrong_name, (old_time, old_time))
        monkeypatch.setattr(
            state_writer, "_verify_private_directory", lambda _path: None
        )

        state_writer._cleanup_stale_atomic_directories(
            checkout, offsync, now=time.time()
        )

        assert not old.exists()
        assert not old_sibling.exists()
        assert fresh.exists()
        assert wrong_name.exists()
        assert old_file.read_text(encoding="utf-8") == "keep"

    def test_cleanup_matching_name_without_marker_is_untouched(
            self, tmp_path, monkeypatch):
        stale = tmp_path / ".artha-tmp-aaaaaaaaaaaaaaaa"
        stale.mkdir()
        old_time = time.time() - 7200
        os.utime(stale, (old_time, old_time))
        monkeypatch.setattr(
            state_writer, "_verify_private_directory", lambda _path: None
        )
        state_writer._cleanup_stale_atomic_directories(
            tmp_path, now=time.time()
        )
        assert stale.exists()

    def test_cleanup_marker_with_foreign_file_preserves_directory(
            self, tmp_path, monkeypatch):
        stale = tmp_path / ".artha-tmp-bbbbbbbbbbbbbbbb"
        stale.mkdir(mode=0o700)
        (stale / ".artha-writer-owner").write_text(
            "state-writer:pid\n", encoding="utf-8"
        )
        own = stale / ".body-own.tmp"
        own.write_text("owned", encoding="utf-8")
        foreign = stale / "foreign.txt"
        foreign.write_text("foreign", encoding="utf-8")
        old_time = time.time() - 7200
        os.utime(stale, (old_time, old_time))
        monkeypatch.setattr(
            state_writer, "_verify_private_directory", lambda _path: None
        )
        state_writer._cleanup_stale_atomic_directories(
            tmp_path, now=time.time()
        )
        assert stale.exists()
        assert foreign.read_text(encoding="utf-8") == "foreign"
        assert not own.exists()
        assert not (stale / ".artha-writer-owner").exists()

    def test_cleanup_collects_posix_owned_leftover(
            self, tmp_path, monkeypatch):
        stale = tmp_path / ".artha-tmp-cccccccccccccccc"
        stale.mkdir(mode=0o700)
        (stale / ".artha-writer-owner").write_text(
            "state-writer:pid\n", encoding="utf-8"
        )
        (stale / ".body-old.tmp").write_text("old", encoding="utf-8")
        old_time = time.time() - 7200
        os.utime(stale, (old_time, old_time))
        monkeypatch.setattr(
            state_writer,
            "_is_posix",
            lambda: True,
        )
        monkeypatch.setattr(
            state_writer.os,
            "getuid",
            lambda: 123,
            raising=False,
        )
        original_lstat = Path.lstat

        def posix_lstat(path):
            observed = original_lstat(path)
            if path == stale:
                values = {
                    name: getattr(observed, name)
                    for name in dir(observed)
                    if name.startswith("st_")
                    and name not in {"st_mode", "st_uid"}
                }
                return SimpleNamespace(
                    **values,
                    st_mode=stat.S_IFDIR | 0o700,
                    st_uid=123,
                )
            return observed

        monkeypatch.setattr(Path, "lstat", posix_lstat)
        state_writer._cleanup_stale_atomic_directories(
            tmp_path, now=time.time()
        )
        assert not stale.exists()

    def test_stale_cleanup_skips_unsafe_and_missing_roots(
            self, tmp_path, monkeypatch):
        root = tmp_path / "root"
        root.mkdir()
        wrong_owner = root / ".artha-stage-dddddddddddddddd"
        wrong_owner.mkdir(mode=0o755)
        old_time = time.time() - 7200
        os.utime(wrong_owner, (old_time, old_time))
        monkeypatch.setattr(
            state_writer,
            "_verify_private_directory",
            lambda _path: (_ for _ in ()).throw(ValueError("unsafe owner")),
        )
        state_writer._cleanup_stale_atomic_directories(
            tmp_path / "missing", root, now=time.time()
        )
        assert wrong_owner.exists()

    def test_atomic_temp_refuses_directory_that_disappeared(
            self, tmp_path, monkeypatch):
        missing = tmp_path / ".artha-tmp-missing"
        monkeypatch.setattr(
            state_writer,
            "_create_private_run_directory",
            lambda _root, **_kwargs: missing,
        )
        with pytest.raises((ValueError, FileNotFoundError), match="disappeared|No such file"):
            state_writer._new_private_atomic_directory(tmp_path)

    def test_destination_directory_identity_is_none_off_windows(
            self, tmp_path, monkeypatch):
        monkeypatch.setattr(state_writer.os, "name", "posix")
        assert state_writer._destination_directory_identity(tmp_path) is None

    def test_windows_publication_rechecks_destination_directory_identity(
            self, tmp_path, monkeypatch):
        from catchup_core import quarantine_fs_windows as qfw

        destination = tmp_path / "briefing.md"
        source = tmp_path / ".source"
        source.write_bytes(b"body")
        expected = SimpleNamespace(volume_serial=1, file_id=b"expected")
        actual = SimpleNamespace(volume_serial=2, file_id=b"different")

        class PrivateDirectory:
            identity = actual
            handle = 1

            def __init__(self, path):
                self.path = Path(path)

            def __enter__(self):
                return self

            def __exit__(self, *_args):
                pass

            def open_file(self, *_args, **_kwargs):
                raise AssertionError("mismatched directory reached source")

        monkeypatch.setattr(state_writer, "os", _OsNamed("nt"))
        monkeypatch.setattr(
            qfw.WindowsQuarantineDirectory, "open",
            lambda _path, **_kwargs: PrivateDirectory(_path),
        )
        with pytest.raises(ValueError, match="destination directory identity"):
            state_writer._publish_private_temp_windows(
                source,
                destination,
                replace_existing=False,
                expected_destination_identity=expected,
            )
        assert destination.exists() is False

    def test_verify_posix_private_directory_requires_owner_mode(
            self, monkeypatch):
        class Metadata:
            st_mode = stat.S_IFDIR | 0o700
            st_uid = 123

        path = SimpleNamespace(lstat=lambda: Metadata())
        monkeypatch.setattr(state_writer.os, "name", "posix")
        monkeypatch.setattr(state_writer.os, "getuid", lambda: 123, raising=False)
        state_writer._verify_private_directory(path)
        Metadata.st_mode = stat.S_IFDIR | 0o755
        with pytest.raises(ValueError, match="unsafe"):
            state_writer._verify_private_directory(path)

    def test_atomic_private_directory_posix_creation_and_cleanup(
            self, tmp_path, monkeypatch):
        root = tmp_path / "private"
        run = root / "write-run"
        monkeypatch.setattr(state_writer.os, "name", "posix")
        monkeypatch.setattr(
            state_writer,
            "_create_private_run_directory",
            lambda _root, **_kwargs: run,
        )
        run.parent.mkdir()
        run.mkdir()
        checked = []

        def verify(path):
            checked.append(path)
            if path == run:
                raise ValueError("synthetic unsafe child")

        monkeypatch.setattr(state_writer, "_verify_private_directory", verify)
        with pytest.raises(ValueError, match="unsafe child"):
            state_writer._new_private_atomic_directory(root)
        assert checked == [run]
        assert root.exists() and not run.exists()

    def test_create_private_run_directory_uses_exact_posix_name(
            self, tmp_path, monkeypatch):
        monkeypatch.setattr(state_writer.os, "name", "posix")
        monkeypatch.setattr(
            state_writer.secrets, "token_hex", lambda _length: "a" * 16
        )
        created = state_writer._create_private_run_directory(tmp_path)
        assert created == tmp_path / ".artha-tmp-aaaaaaaaaaaaaaaa"
        assert (created / ".artha-writer-owner").exists()
        (created / ".artha-writer-owner").unlink()
        created.rmdir()

    def test_atomic_temp_cleanup_failures_do_not_change_publication(
            self, tmp_path, monkeypatch):
        target = tmp_path / "briefing.md"
        monkeypatch.setattr(
            state_writer.os,
            "rmdir",
            lambda _path: (_ for _ in ()).throw(OSError("synthetic")),
        )
        assert write_atomic(target, "body\n").success is True
        assert target.read_text(encoding="utf-8") == "body\n"

        private = tmp_path / "private"
        run = private / "write-run"
        run.mkdir(parents=True)
        monkeypatch.setattr(
            state_writer,
            "_create_private_run_directory",
            lambda _root, **_kwargs: run,
        )
        monkeypatch.setattr(state_writer.os, "name", "posix")

        def reject(path):
            if path == run:
                raise ValueError("synthetic unsafe")

        monkeypatch.setattr(state_writer, "_verify_private_directory", reject)
        with pytest.raises(ValueError, match="unsafe"):
            state_writer._new_private_atomic_directory(private)

    def test_verified_temp_helpers_cover_posix_publication(
            self, tmp_path, monkeypatch):
        monkeypatch.setattr(state_writer.os, "name", "posix")
        state_writer._unlink_verified_temp("missing", None)

        linked = tmp_path / "linked-source"
        linked.write_text("linked", encoding="utf-8")
        link_target = tmp_path / "linked-target"
        state_writer._publish_private_temp(
            str(linked), link_target, refuse_existing=True
        )
        assert link_target.read_text(encoding="utf-8") == "linked"
        assert not linked.exists()

        replaced = tmp_path / "replace-source"
        replaced.write_text("replaced", encoding="utf-8")
        replace_target = tmp_path / "replace-target"
        replace_target.write_text("old", encoding="utf-8")
        state_writer._publish_private_temp(
            str(replaced), replace_target, refuse_existing=False
        )
        assert replace_target.read_text(encoding="utf-8") == "replaced"

    def test_verified_temp_unlink_refuses_changed_identity(
            self, tmp_path, monkeypatch):
        temp = tmp_path / "body.tmp"
        temp.write_text("body", encoding="utf-8")
        identity = os.stat(temp)
        changed = SimpleNamespace(
            st_dev=identity.st_dev,
            st_ino=identity.st_ino + 1,
        )
        assert state_writer._unlink_verified_temp(str(temp), changed) is False
        assert temp.exists()

    def test_refuse_existing_tolerates_temporary_unlink_failure(self, tmp_path):
        target = tmp_path / "briefing.md"
        with patch("lib.state_writer.os.unlink", side_effect=OSError("synthetic unlink failure")):
            result = write_atomic(target, "canonical\n", refuse_existing=True)
        assert result.success is True
        assert target.read_text(encoding="utf-8") == "canonical\n"
        for pending in tmp_path.rglob(".body-*.tmp"):
            pending.unlink()

    def test_failed_temp_unlink_keeps_marker_for_later_sweep(
            self, tmp_path, monkeypatch):
        target = tmp_path / "briefing.md"
        original_unlink = state_writer.os.unlink
        marker = []

        def fail_temp_unlink(path):
            path = Path(path)
            if path.name.startswith(".body-"):
                marker.append(path.parent / ".artha-writer-owner")
                raise OSError("synthetic temp unlink failure")
            return original_unlink(path)

        monkeypatch.setattr(state_writer.os, "unlink", fail_temp_unlink)
        monkeypatch.setattr(
            state_writer,
            "_publish_private_temp",
            lambda _source, _destination, **_kwargs: None,
        )
        monkeypatch.setattr(
            state_writer,
            "_destination_directory_identity",
            lambda _path: None,
        )
        result = write_atomic(target, "plaintext\n")
        assert result.success is False
        assert marker and marker[0].exists()
        leftover = next(marker[0].parent.glob(".body-*.tmp"))
        old_time = time.time() - 7200
        os.utime(marker[0].parent, (old_time, old_time))

        monkeypatch.setattr(state_writer.os, "unlink", original_unlink)
        monkeypatch.setattr(
            state_writer, "_verify_private_directory", lambda _path: None
        )
        state_writer._cleanup_stale_atomic_directories(
            tmp_path, now=time.time()
        )
        assert not leftover.exists()
        assert not marker[0].exists()
        assert not marker[0].parent.exists()

    def test_success_hardlink_temp_unlink_failure_keeps_marker(
            self, tmp_path, monkeypatch):
        target = tmp_path / "briefing.md"
        marker = []
        original_unlink = state_writer.os.unlink

        monkeypatch.setattr(state_writer, "_is_posix", lambda: True)
        monkeypatch.setattr(
            state_writer,
            "_verify_private_directory",
            lambda _path: None,
        )
        monkeypatch.setattr(
            state_writer,
            "_publish_private_temp",
            lambda source, destination, **_kwargs: (
                os.link(source, destination),
                state_writer._unlink_verified_temp(
                    source, os.stat(source, follow_symlinks=False)
                ),
            ),
        )

        def fail_temp_unlink(path):
            path = Path(path)
            if path.name.startswith(".body-"):
                marker.append(path.parent / ".artha-writer-owner")
                raise OSError("synthetic temp unlink failure")
            return original_unlink(path)

        monkeypatch.setattr(state_writer.os, "unlink", fail_temp_unlink)
        result = write_atomic(
            target, "plaintext\n", refuse_existing=True
        )
        assert result.success is True
        assert target.read_text(encoding="utf-8") == "plaintext\n"
        assert marker and marker[0].exists()
        leftover = marker[0].parent / next(
            path.name
            for path in marker[0].parent.iterdir()
            if path.name.startswith(".body-")
        )
        old_time = time.time() - 7200
        os.utime(marker[0].parent, (old_time, old_time))

        monkeypatch.setattr(state_writer.os, "unlink", original_unlink)
        monkeypatch.setattr(
            state_writer, "_is_posix", lambda: False
        )
        state_writer._cleanup_stale_atomic_directories(
            tmp_path, now=time.time()
        )
        assert not leftover.exists()
        assert not marker[0].parent.exists()


# ---------------------------------------------------------------------------
# write() — atomic write
# ---------------------------------------------------------------------------


class TestWriteAtomic_Core:
    """Test that write() uses an atomic tempfile-then-replace pattern."""

    def test_creates_new_file(self, tmp_path):
        target = tmp_path / "state" / "memory.md"
        target.parent.mkdir(parents=True, exist_ok=True)
        # Use passthrough middleware by patching _build_middleware_stack
        with _passthrough_middleware():
            result = write(target, "# Memory\n", domain="memory", source="test")
        assert result.success is True
        assert target.exists()
        assert target.read_text(encoding="utf-8") == "# Memory\n"


    def test_no_leftover_tmp_on_success(self, tmp_path):
        target = tmp_path / "state.md"
        with _passthrough_middleware():
            write(target, "content", domain="test", source="test")
        tmp_files = list(tmp_path.rglob(".body-*.tmp"))
        assert tmp_files == [], "Temp file leaked after successful write"

    def test_result_path_matches(self, tmp_path):
        target = tmp_path / "state.md"
        with _passthrough_middleware():
            result = write(target, "x", domain="test", source="test")
        assert result.path == target

    def test_creates_parent_dirs(self, tmp_path):
        target = tmp_path / "a" / "b" / "state.md"
        with _passthrough_middleware():
            result = write(target, "x", domain="test", source="test")
        assert result.success is True
        assert target.exists()


# ---------------------------------------------------------------------------
# write() — snapshot behaviour
# ---------------------------------------------------------------------------


class TestWriteSnapshot:

    def test_no_snapshot_for_new_file(self, tmp_path):
        target = tmp_path / "new_state.md"
        with _passthrough_middleware():
            result = write(
                target, "content", domain="test", source="test", snapshot=True
            )
        assert result.snapshot_path is None

    def test_snapshot_skipped_when_disabled(self, tmp_path):
        target = tmp_path / "state.md"
        target.write_text("original", encoding="utf-8")
        with _passthrough_middleware():
            result = write(
                target, "updated", domain="test", source="test", snapshot=False
            )
        assert result.snapshot_path is None


# ---------------------------------------------------------------------------
# write() — middleware
# ---------------------------------------------------------------------------


class TestWriteMiddleware:
    def test_middleware_before_write_called(self, tmp_path):
        target = tmp_path / "state.md"
        mock_mw = _make_mock_middleware(return_value="approved")
        with _mock_middleware(mock_mw):
            write(target, "proposed", domain="finance", source="test", snapshot=False)
        mock_mw.before_write.assert_called_once()

    def test_middleware_after_write_called_on_success(self, tmp_path):
        target = tmp_path / "state.md"
        mock_mw = _make_mock_middleware(return_value="approved")
        with _mock_middleware(mock_mw):
            write(target, "proposed", domain="finance", source="test", snapshot=False)
        mock_mw.after_write.assert_called_once()

    def test_middleware_blocked_write_returns_failure(self, tmp_path):
        target = tmp_path / "state.md"
        mock_mw = _make_mock_middleware(return_value=None)  # block
        with _mock_middleware(mock_mw):
            result = write(
                target, "blocked", domain="test", source="test", snapshot=False
            )
        assert result.success is False
        assert not target.exists()

    def test_blocked_write_leaves_no_file(self, tmp_path):
        target = tmp_path / "to_block.md"
        mock_mw = _make_mock_middleware(return_value=None)
        with _mock_middleware(mock_mw):
            write(target, "x", domain="test", source="test", snapshot=False)
        assert not target.exists()

    def test_middleware_can_modify_content(self, tmp_path):
        target = tmp_path / "state.md"
        mock_mw = _make_mock_middleware(return_value="MODIFIED CONTENT")
        with _mock_middleware(mock_mw):
            write(target, "original", domain="test", source="test", snapshot=False)
        assert target.read_text(encoding="utf-8") == "MODIFIED CONTENT"

    def test_after_write_exception_does_not_propagate(self, tmp_path):
        """after_write failures must never fail the write."""
        target = tmp_path / "state.md"
        mock_mw = _make_mock_middleware(return_value="ok")
        mock_mw.after_write.side_effect = RuntimeError("after_write boom")
        with _mock_middleware(mock_mw):
            result = write(
                target, "ok", domain="test", source="test", snapshot=False
            )
        assert result.success is True  # write still succeeded

    def test_pii_check_false_skips_pii_middleware(self, tmp_path):
        """pii_check=False should produce a stack without PIIMiddleware."""
        target = tmp_path / "state.md"
        with patch("lib.state_writer._build_middleware_stack") as mock_build:
            from middleware import _PassthroughMiddleware
            mock_build.return_value = _PassthroughMiddleware()
            write(target, "x", domain="test", source="test",
                  pii_check=False, snapshot=False)
        mock_build.assert_called_once_with(pii_check=False)


# ---------------------------------------------------------------------------
# write() — error handling / rollback
# ---------------------------------------------------------------------------


class TestWriteErrorHandling:
    def test_tempfile_cleaned_up_on_write_error(self, tmp_path):
        """If os.replace() fails, the tempfile must be removed."""
        target = tmp_path / "state.md"
        with _passthrough_middleware():
            with patch("os.replace", side_effect=OSError("disk full")):
                result = write(
                    target, "content", domain="test", source="test", snapshot=False
                )
        assert result.success is False
        tmp_files = list(tmp_path.rglob(".body-*.tmp"))
        assert tmp_files == [], "Tempfile was not cleaned up after OS error"

    def test_middleware_log_contains_error_info(self, tmp_path):
        target = tmp_path / "state.md"
        with _passthrough_middleware():
            with patch("os.replace", side_effect=OSError("disk full")):
                result = write(
                    target, "content", domain="test", source="test", snapshot=False
                )
        assert any("ERROR" in entry for entry in result.middleware_log)


class TestConflictAwarePublication:
    def test_t54_pending_handoff_requires_caller_run_authority(
        self, tmp_path, monkeypatch
    ):
        import handoff
        import lib.state_writer as state_writer

        root = tmp_path / "workspace"
        target = root / "state" / "goals.md"
        target.parent.mkdir(parents=True)
        target.write_text("original", encoding="utf-8")
        local = tmp_path / "local"
        monkeypatch.setenv("ARTHA_LOCAL_DIR", str(local))
        monkeypatch.setattr(
            state_writer,
            "__file__",
            str(root / "scripts" / "lib" / "state_writer.py"),
        )
        monkeypatch.setattr(
            "lib.light_mode.configured_cutover",
            lambda _root: False,
        )
        monkeypatch.setattr(
            "handoff.host_id",
            lambda: "synthetic-host-a",
        )
        handoff.seal(
            root,
            targets=(target,),
            owner_confirmed_sync=True,
            now=datetime(2026, 11, 19, tzinfo=timezone.utc),
            hostname="synthetic-host-a",
        )
        manifest = root / "state" / ".handoff.json"
        payload = json.loads(manifest.read_text(encoding="utf-8"))
        payload["seal_origin"] = "automatic"
        payload["pending_run"] = "run-54-authority"
        manifest.write_text(json.dumps(payload), encoding="utf-8")
        revision = hashlib.sha256(manifest.read_bytes()).hexdigest()
        identity = hashlib.sha256(str(root.resolve()).encode()).hexdigest()[:16]
        acceptance_dir = local / "light-handoff"
        acceptance_dir.mkdir(parents=True)
        acceptance = acceptance_dir / f"{identity}.json"
        acceptance.write_text(
            json.dumps(
                {
                    "schema_version": 1,
                    "manifest_revision": revision,
                    "accepted_at": "2026-11-19T20:00:00+00:00",
                    "host": "synthetic-host-a",
                    "seal_origin": "automatic",
                    "pending_run": "run-54-authority",
                }
            ),
            encoding="utf-8",
        )
        (acceptance_dir / f"{identity}.progress.json").write_text(
            json.dumps(
                {
                    "schema_version": 1,
                    "pending_run": "run-54-authority",
                    "manifest_revision": revision,
                    "host": "synthetic-host-a",
                    "run_authority": "bound-caller-token",
                }
            ),
            encoding="utf-8",
        )
        _, token = read_versioned(target)

        with _passthrough_middleware(), pytest.raises(
            StateWriteConflict, match="run authority"
        ):
            _raw_write(
                target,
                "proposed",
                expected_token=token,
                snapshot=False,
                domain="test",
                source="test",
            )

        assert target.read_text(encoding="utf-8") == "original"

        with _passthrough_middleware(), pytest.raises(
            StateWriteConflict, match="run authority"
        ):
            _raw_write(
                target,
                "proposed",
                expected_token=token,
                snapshot=False,
                domain="test",
                source="test",
                run_authority="unrelated-caller-token",
            )

        with _passthrough_middleware():
            result = _raw_write(
                target,
                "proposed",
                expected_token=token,
                snapshot=False,
                domain="test",
                source="test",
                run_authority="bound-caller-token",
            )

        assert result.success is True
        assert target.read_text(encoding="utf-8") == "proposed"

    def test_t54_pending_handoff_refuses_before_each_state_commit(
        self, tmp_path, monkeypatch
    ):
        import lib.state_writer as state_writer

        root = tmp_path / "workspace"
        target = root / "state" / "goals.md"
        target.parent.mkdir(parents=True)
        target.write_text("original", encoding="utf-8")
        _, token = read_versioned(target)
        monkeypatch.setattr(
            state_writer,
            "__file__",
            str(root / "scripts" / "lib" / "state_writer.py"),
        )
        monkeypatch.setattr(
            "lib.light_mode.configured_cutover",
            lambda _root: False,
        )
        monkeypatch.setattr(
            "handoff.verify",
            lambda *_args, **_kwargs: type(
                "Result",
                (),
                {"status": "unverified", "message": "pending marker was replaced"},
            )(),
        )

        with _passthrough_middleware(), pytest.raises(
            StateWriteConflict, match="pending marker was replaced"
        ):
            _raw_write(
                target,
                "proposed",
                expected_token=token,
                snapshot=False,
                domain="test",
                source="test",
            )

        assert target.read_text(encoding="utf-8") == "original"

    def test_t54_pending_marker_changed_after_admission_refuses_before_replace(
        self, tmp_path, monkeypatch
    ):
        import lib.state_writer as state_writer

        root = tmp_path / "workspace"
        target = root / "state" / "goals.md"
        target.parent.mkdir(parents=True)
        target.write_text("original", encoding="utf-8")
        marker = root / "state" / ".handoff.json"
        marker.write_text(json.dumps({"pending_run": "run-54"}), encoding="utf-8")
        _, token = read_versioned(target)
        monkeypatch.setattr(
            state_writer,
            "__file__",
            str(root / "scripts" / "lib" / "state_writer.py"),
        )
        monkeypatch.setattr(
            "lib.light_mode.configured_cutover",
            lambda _root: False,
        )

        def verify_current(*_args, **_kwargs):
            pending = json.loads(marker.read_text(encoding="utf-8"))["pending_run"]
            if pending != "run-54":
                return type(
                    "Result",
                    (),
                    {
                        "status": "unverified",
                        "message": "pending marker was replaced after admission",
                        "manifest_revision": hashlib.sha256(
                            marker.read_bytes()
                        ).hexdigest(),
                        "pending_run": pending,
                        "permission": False,
                    },
                )()
            return type(
                "Result",
                (),
                {
                    "status": "verified",
                    "message": "active pending run",
                    "manifest_revision": hashlib.sha256(
                        marker.read_bytes()
                    ).hexdigest(),
                    "pending_run": pending,
                    "permission": True,
                },
            )()

        middleware = _make_mock_middleware(return_value="proposed")

        def before_write(*_args, **_kwargs):
            marker.write_text(
                json.dumps({"pending_run": "replacement-run"}), encoding="utf-8"
            )
            return "proposed"

        middleware.before_write.side_effect = before_write
        monkeypatch.setattr("handoff.verify", verify_current)

        with _mock_middleware(middleware), pytest.raises(
            StateWriteConflict, match="after admission"
        ):
            _raw_write(
                target,
                "proposed",
                expected_token=token,
                snapshot=False,
                domain="test",
                source="test",
            )

        assert target.read_text(encoding="utf-8") == "original"

    def test_t54_late_handoff_sync_change_after_replace_is_uncertain(
        self, tmp_path, monkeypatch
    ):
        import lib.state_writer as state_writer

        root = tmp_path / "workspace"
        target = root / "state" / "goals.md"
        target.parent.mkdir(parents=True)
        target.write_text("original", encoding="utf-8")
        marker = root / "state" / ".handoff.json"
        marker.write_text('{"pending_run":"run-54"}', encoding="utf-8")
        admitted_revision = hashlib.sha256(marker.read_bytes()).hexdigest()
        monkeypatch.setattr(
            state_writer,
            "__file__",
            str(root / "scripts" / "lib" / "state_writer.py"),
        )
        monkeypatch.setattr(
            "lib.light_mode.configured_cutover",
            lambda _root: False,
        )
        calls = 0

        def verify_eventually_changes(*_args, **_kwargs):
            nonlocal calls
            calls += 1
            if calls >= 3:
                return type(
                    "Result",
                    (),
                    {
                        "status": "unverified",
                        "message": "manifest changed during publication readback",
                        "manifest_revision": "replacement",
                        "pending_run": "foreign-run",
                        "permission": False,
                    },
                )()
            return type(
                "Result",
                (),
                {
                    "status": "verified",
                    "message": "active pending run",
                    "manifest_revision": admitted_revision,
                    "pending_run": "run-54",
                    "permission": True,
                },
            )()

        monkeypatch.setattr("handoff.verify", verify_eventually_changes)
        with _passthrough_middleware():
            result = write(
                target,
                "proposed",
                domain="test",
                source="test",
                snapshot=False,
            )

        assert calls >= 3
        assert result.success is False
        assert result.uncertain is True
        assert target.read_text(encoding="utf-8") == "proposed"
        assert any("handoff" in entry.lower() for entry in result.middleware_log)


    def test_post_publication_conflict_returns_uncertain(
        self, tmp_path, monkeypatch
    ):
        target = tmp_path / "state.md"
        target.write_text("original", encoding="utf-8")
        real_replace = os.replace

        def replace_then_create_conflict(source, destination):
            real_replace(source, destination)
            (tmp_path / "state-HOST-2.md").write_text("other", encoding="utf-8")

        monkeypatch.setattr(os, "replace", replace_then_create_conflict)
        monkeypatch.setattr(
            "lib.sync_conflicts.runtime_hostnames",
            lambda: ("HOST-2",),
        )
        with _passthrough_middleware():
            result = write(target, "proposed", domain="test", source="test", snapshot=False)
        assert result.success is False
        assert result.uncertain is True
        assert result.conflicts_after_write

    def test_conflict_copy_refuses_write_before_snapshot_or_replace(
        self, tmp_path, monkeypatch
    ):
        target = tmp_path / "state.md"
        target.write_text("original", encoding="utf-8")
        conflict = tmp_path / "state-synthetic-host-ab12.md"
        conflict.write_text("other writer", encoding="utf-8")
        _, token = read_versioned(target)
        monkeypatch.setattr(
            "lib.sync_conflicts.runtime_hostnames",
            lambda: ("synthetic-host-ab12",),
        )

        with _passthrough_middleware(), pytest.raises(StateWriteConflict, match="conflict"):
            write(
                target,
                "proposed",
                expected_token=token,
                domain="test",
                source="test",
                snapshot=True,
            )

        assert target.read_text(encoding="utf-8") == "original"
        assert conflict.read_text(encoding="utf-8") == "other writer"

    def test_omitted_token_refuses_existing_target_without_minting(self, tmp_path):
        target = tmp_path / "state.md"
        target.write_text("original", encoding="utf-8")

        with _passthrough_middleware(), pytest.raises(TypeError, match="expected_token"):
            _raw_write(target, "proposed", domain="test", source="test", snapshot=False)

        assert target.read_text(encoding="utf-8") == "original"

    def test_omitted_token_refuses_create_without_minting(self, tmp_path):
        target = tmp_path / "state.md"
        with _passthrough_middleware(), pytest.raises(TypeError, match="expected_token"):
            _raw_write(target, "proposed", domain="test", source="test", snapshot=False)
        assert not target.exists()

    def test_read_versioned_requires_existing_target(self, tmp_path):
        with pytest.raises(FileNotFoundError):
            read_versioned(tmp_path / "missing.md")

    def test_stale_original_token_refuses_overwrite(self, tmp_path):
        target = tmp_path / "state.md"
        target.write_text("original", encoding="utf-8")
        original, token = read_versioned(target)
        target.write_text("another writer", encoding="utf-8")

        with _passthrough_middleware(), pytest.raises(StateWriteConflict, match="changed"):
            write(
                target,
                original + " proposed",
                expected_token=token,
                domain="test",
                source="test",
                snapshot=False,
            )

        assert target.read_text(encoding="utf-8") == "another writer"

    def test_replacing_target_with_identical_bytes_refuses_stale_token(self, tmp_path):
        target = tmp_path / "state.md"
        target.write_text("original", encoding="utf-8")
        _, token = read_versioned(target)
        replacement = tmp_path / "replacement.md"
        replacement.write_text("original", encoding="utf-8")
        replacement.replace(target)

        with _passthrough_middleware(), pytest.raises(StateWriteConflict, match="changed"):
            write(
                target,
                "proposed",
                expected_token=token,
                domain="test",
                source="test",
                snapshot=False,
            )

        assert target.read_text(encoding="utf-8") == "original"

    def test_identical_bytes_substitution_after_replace_is_uncertain(
        self, tmp_path, monkeypatch
    ):
        import os

        target = tmp_path / "state.md"
        target.write_text("original", encoding="utf-8")
        replacement = tmp_path / "replacement.md"
        real_replace = os.replace

        def replace_then_substitute(source, destination):
            real_replace(source, destination)
            if Path(destination) == target:
                replacement.write_bytes(target.read_bytes())
                real_replace(replacement, target)

        monkeypatch.setattr(os, "replace", replace_then_substitute)
        with _passthrough_middleware():
            result = write(
                target,
                "proposed",
                domain="test",
                source="test",
                snapshot=False,
            )

        assert result.success is False
        assert result.uncertain is True
        assert target.read_bytes() == b"proposed"
        assert any("identity" in entry for entry in result.middleware_log)

    def test_mutated_staged_object_after_replace_is_uncertain(
        self, tmp_path, monkeypatch
    ):
        import os

        target = tmp_path / "state.md"
        target.write_text("original", encoding="utf-8")
        real_replace = os.replace

        def replace_then_mutate(source, destination):
            real_replace(source, destination)
            if Path(destination) == target:
                target.write_bytes(b"substituted")

        monkeypatch.setattr(os, "replace", replace_then_mutate)
        with _passthrough_middleware():
            result = write(
                target,
                "proposed",
                domain="test",
                source="test",
                snapshot=False,
            )

        assert result.success is False
        assert result.uncertain is True
        assert target.read_bytes() == b"substituted"
        assert any("readback" in entry for entry in result.middleware_log)

    def test_create_token_refuses_target_created_after_read(self, tmp_path):
        target = tmp_path / "state.md"
        token = create_if_absent_token(target)
        target.write_text("created elsewhere", encoding="utf-8")

        with _passthrough_middleware(), pytest.raises(StateWriteConflict, match="created"):
            write(
                target,
                "proposed",
                expected_token=token,
                domain="test",
                source="test",
                snapshot=False,
            )

        assert target.read_text(encoding="utf-8") == "created elsewhere"

    def test_change_during_middleware_is_refused_before_replace(self, tmp_path):
        target = tmp_path / "state.md"
        target.write_text("original", encoding="utf-8")
        _, token = read_versioned(target)
        middleware = _make_mock_middleware(return_value="proposed")

        def before_write(*_args, **_kwargs):
            target.write_text("concurrent", encoding="utf-8")
            return "proposed"

        middleware.before_write.side_effect = before_write
        with _mock_middleware(middleware), pytest.raises(StateWriteConflict, match="changed"):
            write(
                target,
                "proposed",
                expected_token=token,
                domain="test",
                source="test",
                snapshot=False,
            )
        assert target.read_text(encoding="utf-8") == "concurrent"

    def test_snapshot_failure_blocks_publication(self, tmp_path, monkeypatch):
        from lib import state_snapshot

        target = tmp_path / "state.md"
        target.write_text("original", encoding="utf-8")
        monkeypatch.setattr(state_snapshot, "snapshot", lambda *_args, **_kwargs: None)
        with _passthrough_middleware():
            result = write(
                target,
                "proposed",
                domain="test",
                source="test",
                snapshot=True,
            )
        assert result.success is False
        assert target.read_text(encoding="utf-8") == "original"


class TestStructuralFrontmatter:
    def test_retired_occ_write_entry_point_is_absent(self):
        from lib import state_writer

        assert not hasattr(state_writer, "write_occ")

    def test_frontmatter_injection_preserves_crlf_body_and_delimiter_like_text(self):
        from lib.state_writer import _inject_occ_fields

        body = "# Heading\r\n---\r\nThis body delimiter is not frontmatter.\r\n"
        source = "---\r\n# retained\r\ndomain: finance\r\n---\r\n" + body
        with patch("lib.state_writer.datetime") as clock:
            clock.now.return_value.isoformat.return_value = "2026-11-18T00:00:00+00:00"
            changed = _inject_occ_fields(source, 2, "test")

        assert changed.endswith(body)
        assert changed.count("domain: finance") == 1
        assert "# retained\r\n" in changed
        assert "\r\nlast_written_at: 2026-11-18T00:00:00+00:00\r\n" in changed
        assert changed.startswith("---\r\n# retained\r\ndomain: finance\r\nversion: 2\r\n")

    def test_version_lookup_is_limited_to_frontmatter(self):
        from lib.state_writer import _extract_occ_version

        text = "---\ndomain: finance\n---\nversion: 99\nbody\n"
        assert _extract_occ_version(text) == 0

    def test_closing_delimiter_at_eof_round_trips(self):
        from lib.state_writer import _inject_occ_fields

        changed = _inject_occ_fields("---\ndomain: finance\n---", 1, "test")
        assert changed.startswith("---\ndomain: finance\nversion: 1\n")
        assert changed.endswith("---")

    def test_duplicate_occ_field_is_rejected(self):
        from lib.state_writer import _inject_occ_fields

        text = "---\ndomain: finance\nversion: 1\nversion: 2\n---\nbody\n"
        with pytest.raises(ValueError, match="duplicate"):
            _inject_occ_fields(text, 3, "test")


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _passthrough_middleware():
    """Patch _build_middleware_stack to return a no-op passthrough."""
    from middleware import _PassthroughMiddleware

    return patch(
        "lib.state_writer._build_middleware_stack",
        return_value=_PassthroughMiddleware(),
    )


def _make_mock_middleware(return_value):
    mock = MagicMock()
    mock.before_write.return_value = return_value
    mock.after_write.return_value = None
    return mock


def _mock_middleware(mock_mw):
    return patch(
        "lib.state_writer._build_middleware_stack",
        return_value=mock_mw,
    )
@pytest.mark.skipif(sys.platform != "win32", reason="requires native Windows private publication")
def test_durable_windows_refuse_existing_race_uses_private_publish(
        tmp_path, monkeypatch):
    from unittest.mock import Mock

    target = tmp_path / "briefing.md"
    target.parent.mkdir(parents=True, exist_ok=True)
    private_publish = Mock(side_effect=ValueError("target appeared"))
    monkeypatch.setattr(state_writer, "_destination_directory_identity", lambda _p: "identity")
    monkeypatch.setattr(state_writer, "_publish_private_temp", private_publish)
    monkeypatch.setattr(state_writer.os, "name", "nt")

    result = write_atomic(
        target, "body\n", durable=True, refuse_existing=True
    )

    assert result.success is False
    assert private_publish.call_args.kwargs["refuse_existing"] is True
    assert private_publish.call_args.kwargs["expected_destination_identity"] == "identity"


@pytest.mark.skipif(sys.platform != "win32", reason="requires native Windows private publication")
def test_durable_windows_refuses_swapped_parent_identity(
        tmp_path, monkeypatch):
    target = tmp_path / "briefing.md"
    expected = object()
    monkeypatch.setattr(
        state_writer, "_destination_directory_identity", lambda _p: expected
    )
    monkeypatch.setattr(state_writer.os, "name", "nt")

    def swapped(*_args, **kwargs):
        assert kwargs["expected_destination_identity"] is expected
        raise ValueError("destination directory identity changed")

    monkeypatch.setattr(state_writer, "_publish_private_temp", swapped)
    result = write_atomic(target, "body\n", durable=True, refuse_existing=True)
    assert result.success is False
    assert "identity changed" in result.middleware_log[-1]


def test_write_atomic_never_reassigns_ctypes_win_dll():
    import inspect

    source = inspect.getsource(state_writer)
    assert "ctypes.WinDLL =" not in source
    assert "_REAL_WIN_DLL" not in source
    assert "write_through" not in source


def test_precommit_refusal_cleans_private_staging(tmp_path):
    target = tmp_path / "briefing.md"
    result = write_atomic(
        target, "body\n", durable=True, precommit=lambda: False
    )
    assert result.success is False
    assert not target.exists()
    assert not list(tmp_path.glob(".artha-tmp-*"))
