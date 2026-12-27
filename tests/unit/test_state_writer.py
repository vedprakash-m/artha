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
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest


# conftest adds scripts/ and project root to sys.path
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


@pytest.mark.parametrize("status", ["open", "closed", "done"])
def test_connector_source_ref_refuses_reworded_duplicate_in_any_status(tmp_path, status):
    target = tmp_path / "open_items.md"
    target.write_text(f"---\ndomain: open_items\n---\n- id: OI-001\n  source_ref: gmail:message-1\n  status: {status}\n",
                      encoding="utf-8")
    token = read_versioned(target)[1]
    new = target.read_text(encoding="utf-8") + "- id: OI-002\n  source_ref: gmail:message-1\n  description: reworded\n  deadline: 2030-01-02\n"
    with pytest.raises(StateWriteConflict, match="OI-001"):
        write(target, new, expected_token=token, snapshot=False, pii_check=False)
    assert "OI-002" not in target.read_text(encoding="utf-8")


def test_connector_source_ref_allows_updates_two_new_items_and_non_connector_refs(tmp_path):
    target = tmp_path / "open_items.md"
    original = "---\ndomain: open_items\n---\n- id: OI-001\n  source_ref: gmail:message-1\n  status: closed\n"
    target.write_text(original, encoding="utf-8")
    token = read_versioned(target)[1]
    updated = original.replace("closed", "open") + "- id: OI-002\n  source_ref: gmail:message-2\n- id: OI-003\n  source_ref: gmail:message-2\n- id: OI-004\n  description: no source\n- id: OI-005\n  source_ref: SCN-001\n"
    assert write(target, updated, expected_token=token, snapshot=False, pii_check=False).success
    token = read_versioned(target)[1]
    assert write(target, updated + "- id: OI-006\n  source_ref: SCN-001\n",
                 expected_token=token, snapshot=False, pii_check=False).success


def test_connector_source_ref_counts_case_comments_quotes_and_moves(tmp_path):
    target = tmp_path / "open_items.md"
    current = "---\ndomain: open_items\n---\n- id: OI-001\n  source_ref: 'Gmail:message-1' # note\n"
    target.write_text(current, encoding="utf-8")
    token = read_versioned(target)[1]
    moved = current.replace("OI-001", "OI-009") + "## Other\n"
    assert write(target, moved, expected_token=token, snapshot=False, pii_check=False).success
    token = read_versioned(target)[1]
    with pytest.raises(StateWriteConflict, match="gmail:message-1.*OI-009"):
        write(target, moved + "- id: OI-010\n  source_ref: gmail:message-1\n",
              expected_token=token, snapshot=False, pii_check=False)
    assert "OI-010" not in target.read_text(encoding="utf-8")


def test_connector_source_ref_counts_fields_after_a_heading_without_id():
    from lib.state_writer import _connector_item_refs
    counts, ids = _connector_item_refs("## Active\n- id: OI-001\n## Closed\n  source_ref: gmail:ignored\n")
    assert counts == {"gmail:ignored": 1} and not ids


def test_connector_source_ref_first_key_no_id_and_quoted_spaces(tmp_path):
    from lib.state_writer import _connector_item_refs
    text = ("---\ndomain: open_items\n---\n## Active\n"
            "- source_ref: 'Gmail:message with spaces' # note\n  id: OI-001\n"
            "## Closed\n- source_ref: gmail:message with spaces\n")
    counts, ids = _connector_item_refs(text)
    assert counts == {"gmail:message with spaces": 2}
    assert ids == {"gmail:message with spaces": "OI-001"}
    target = tmp_path / "open_items.md"
    target.write_text(text, encoding="utf-8")
    token = read_versioned(target)[1]
    with pytest.raises(StateWriteConflict, match="gmail:message with spaces.*OI-001"):
        write(target, text + "- source_ref: gmail:message with spaces\n",
              expected_token=token, snapshot=False, pii_check=False)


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
    @pytest.mark.parametrize("status,expected_calls", [
        (0xC0000043, 2), (0xC0000022, 2), (0xC0000056, 2), (0xC0000034, 1), (0, 1),
    ])
    def test_native_rename_retries_only_explicit_precommit_statuses(self, monkeypatch, status, expected_calls):
        from lib import state_writer

        calls = []

        def native_rename():
            first_attempt = status not in calls
            calls.append(status)
            return status if first_attempt else 0

        monkeypatch.setattr(state_writer.time, "sleep", lambda _seconds: calls.append("wait"))
        result = state_writer._retry_windows_rename(native_rename, lambda: calls.append("verify"))
        assert result == (0 if expected_calls == 2 else status)
        assert calls == (["verify", status, "wait", "verify", status] if expected_calls == 2 else ["verify", status])

    def test_native_rename_retains_access_denied_when_retry_budget_is_exhausted(self, monkeypatch):
        from lib import state_writer

        calls = []
        monkeypatch.setattr(state_writer.time, "sleep", lambda _seconds: None)

        def deny():
            calls.append(None)
            return 0xC0000022

        assert state_writer._retry_windows_rename(deny, lambda: None) == 0xC0000022
        assert len(calls) == state_writer._REPLACE_ATTEMPTS

    def test_native_rename_does_not_retry_after_original_changes(self, monkeypatch):
        from lib import state_writer

        calls = []

        def rename():
            calls.append("rename")
            return 0xC0000056

        def verify():
            if calls:
                raise StateWriteConflict("new destination")

        monkeypatch.setattr(state_writer.time, "sleep", lambda _seconds: calls.append("wait"))
        with pytest.raises(state_writer._NativeRenameRefused, match=r"\(0xc0000056\)$"):
            state_writer._retry_windows_rename(rename, verify)
        assert calls == ["rename", "wait"]

    @pytest.mark.skipif(os.name != "nt", reason="requires native Windows file sharing")
    @pytest.mark.parametrize("change", [None, "bytes", "identity"])
    def test_atomic_checkpoint_retries_while_reader_denies_delete_sharing(self, tmp_path, monkeypatch, change):
        from lib import state_writer

        target = tmp_path / "pipeline-checkpoint.json"
        target.write_text("old", encoding="utf-8")
        attempts = []
        with target.open("rb") as reader:
            def release(_seconds):
                attempts.append(reader.read())
                reader.close()
                if change:
                    replacement = target.with_name("replacement.json")
                    replacement.write_text("other" if change == "bytes" else "old", encoding="utf-8")
                    os.replace(replacement, target)

            monkeypatch.setattr(state_writer.time, "sleep", release)
            result = write_atomic(target, "new", durable=True)
        assert result.success is (change is None), result.middleware_log
        assert attempts == [b"old"]
        assert target.read_bytes() == {None: b"new", "bytes": b"other", "identity": b"old"}[change]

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
        tmp_files = list(tmp_path.glob(".f.json-*.tmp"))
        assert tmp_files == [], "Temp file leaked after successful write"

    def test_accepts_kwargs_gracefully(self, tmp_path):
        """write_atomic accepts **kwargs for forward-compat — they are ignored."""
        target = tmp_path / "f.json"
        result = write_atomic(target, "data", domain="test", source="test")
        assert result.success is True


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

    def test_overwrites_existing_file(self, tmp_path):
        target = tmp_path / "state.md"
        target.write_text("old content", encoding="utf-8")
        with _passthrough_middleware():
            result = write(target, "new content", domain="test", source="test")
        assert result.success is True
        assert target.read_text(encoding="utf-8") == "new content"

    def test_no_leftover_tmp_on_success(self, tmp_path):
        target = tmp_path / "state.md"
        with _passthrough_middleware():
            write(target, "content", domain="test", source="test")
        tmp_files = list(tmp_path.glob(".state.md-*.tmp"))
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
    def test_snapshot_created_for_existing_file(self, tmp_path):
        target = tmp_path / "state.md"
        target.write_text("original", encoding="utf-8")
        with _passthrough_middleware():
            result = write(
                target, "updated", domain="test", source="test", snapshot=True
            )
        assert result.success is True
        assert result.snapshot_path is not None
        assert result.snapshot_path.exists()
        assert _FakeSnapshotVault().read_artifact(result.snapshot_path) == "original"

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
        tmp_files = list(tmp_path.glob(".state.md-*.tmp"))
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
    def _takeover_root(self, tmp_path, monkeypatch):
        import lib.state_writer as state_writer

        root = tmp_path / "workspace"
        target = root / "state" / "goals.md"
        target.parent.mkdir(parents=True)
        target.write_text("---\nschema_version: 1\ndomain: goals\nlast_updated: '2026-01-01'\n---\noriginal\n")
        (root / "config").mkdir()
        (root / "config" / "light_mode.yaml").write_text("state_files:\n  - state/goals.md\n")
        (root / "config" / "catchup_core.yaml").write_text("cutover: false\n")
        monkeypatch.setattr(state_writer, "__file__", str(root / "scripts" / "lib" / "state_writer.py"))
        return root, target

    def test_first_guarded_writer_takes_over_then_previous_writer_refuses(self, tmp_path, monkeypatch):
        import handoff

        root, target = self._takeover_root(tmp_path, monkeypatch)
        local_a, local_b = tmp_path / "local-a", tmp_path / "local-b"
        monkeypatch.setenv("ARTHA_LOCAL_DIR", str(local_a))
        assert handoff.seal(root, owner_confirmed_sync=True, now=datetime.now(timezone.utc),
                            hostname="HOST-A").status == "sealed"
        assert handoff.verify(root, hostname="HOST-A").status == "verified"
        old = (root / "state" / ".handoff.json").read_bytes()
        monkeypatch.setenv("ARTHA_LOCAL_DIR", str(local_b))
        monkeypatch.setattr(handoff, "host_id", lambda: "HOST-B")
        proposed = target.read_text().replace("original", "proposed")
        result = write(target, proposed, domain="goals", source="test", snapshot=False,
                       pii_check=False, _refusal_recording=False)
        assert result.success
        manifest = root / "state" / ".handoff.json"
        assert manifest.read_bytes() != old
        assert json.loads(manifest.read_bytes())["host"] == "HOST-B"
        assert handoff.verify(root, passive=True, hostname="HOST-B").status == "verified"
        monkeypatch.setenv("ARTHA_LOCAL_DIR", str(local_a))
        monkeypatch.setattr(handoff, "host_id", lambda: "HOST-A")
        with pytest.raises(StateWriteConflict, match="takeover.*HOST-B"):
            write(target, "forbidden", domain="goals", source="test", snapshot=False,
                  pii_check=False, _refusal_recording=False)
        assert target.read_text() == proposed

    def test_first_guarded_writer_refuses_failed_takeover_without_acceptance(self, tmp_path, monkeypatch):
        import handoff

        root, target = self._takeover_root(tmp_path, monkeypatch)
        local_a, local_b = tmp_path / "local-a", tmp_path / "local-b"
        monkeypatch.setenv("ARTHA_LOCAL_DIR", str(local_a))
        assert handoff.seal(root, owner_confirmed_sync=True, now=datetime.now(timezone.utc),
                            hostname="HOST-A").status == "sealed"
        monkeypatch.setenv("ARTHA_LOCAL_DIR", str(local_b))
        monkeypatch.setattr(handoff, "host_id", lambda: "HOST-B")
        (target.parent / "goals-DESKTOP-SYNTH.md").write_text("conflict")
        with pytest.raises(StateWriteConflict, match="conflict"):
            write(target, "proposed", domain="goals", source="test", snapshot=False,
                  pii_check=False, _refusal_recording=False)
        assert "original" in target.read_text()
        assert handoff.verify(root, passive=True, hostname="HOST-B").status == "unverified"

    def test_first_guarded_writer_reports_uninspected_takeover_refusal(self, tmp_path, monkeypatch):
        import handoff
        from lib.write_refusals import record_refusal

        root, target = self._takeover_root(tmp_path, monkeypatch)
        local_a, local_b = tmp_path / "local-a", tmp_path / "local-b"
        monkeypatch.setenv("ARTHA_LOCAL_DIR", str(local_a))
        assert handoff.seal(root, owner_confirmed_sync=True, now=datetime.now(timezone.utc),
                            hostname="HOST-A").status == "sealed"
        monkeypatch.setenv("ARTHA_LOCAL_DIR", str(local_b))
        monkeypatch.setattr(handoff, "host_id", lambda: "HOST-B")
        record_refusal(root / "state" / "other.md", "synthetic prior refusal")
        with pytest.raises(StateWriteConflict, match="uninspected"):
            write(target, "proposed", domain="goals", source="test", snapshot=False,
                  pii_check=False, _refusal_recording=False)
        assert "original" in target.read_text()
        assert handoff.verify(root, passive=True, hostname="HOST-B").status == "unverified"

    def test_first_guarded_writer_takes_over_missing_machine_local_acceptance(self, tmp_path, monkeypatch):
        import handoff

        root, target = self._takeover_root(tmp_path, monkeypatch)
        local_a, local_b = tmp_path / "local-a", tmp_path / "local-b"
        monkeypatch.setenv("ARTHA_LOCAL_DIR", str(local_a))
        assert handoff.seal(root, owner_confirmed_sync=True, now=datetime.now(timezone.utc),
                            hostname="HOST-A").status == "sealed"
        monkeypatch.setenv("ARTHA_LOCAL_DIR", str(local_b))
        monkeypatch.setattr(handoff, "host_id", lambda: "HOST-B")
        assert not list((local_b / "light-handoff").glob("*.json"))
        proposed = target.read_text().replace("original", "proposed")
        result = write(target, proposed, domain="goals", source="test", snapshot=False,
                       pii_check=False, _refusal_recording=False)
        assert result.success
        assert handoff.verify(root, passive=True, hostname="HOST-B").status == "verified"

    def test_first_guarded_writer_refuses_skipped_takeover_without_acceptance(self, tmp_path, monkeypatch):
        import handoff

        root, target = self._takeover_root(tmp_path, monkeypatch)
        local_a, local_b = tmp_path / "local-a", tmp_path / "local-b"
        monkeypatch.setenv("ARTHA_LOCAL_DIR", str(local_a))
        assert handoff.seal(root, owner_confirmed_sync=True, now=datetime.now(timezone.utc),
                            hostname="HOST-A").status == "sealed"
        (root / "config" / "catchup_core.yaml").write_text("cutover: true\n")
        monkeypatch.setenv("ARTHA_CUTOVER", "0")
        monkeypatch.setenv("ARTHA_LOCAL_DIR", str(local_b))
        monkeypatch.setattr(handoff, "host_id", lambda: "HOST-B")
        with pytest.raises(StateWriteConflict, match="Engine"):
            write(target, "proposed", domain="goals", source="test", snapshot=False,
                  pii_check=False, _refusal_recording=False)
        assert "original" in target.read_text()

    def test_guarded_writer_never_auto_seals_in_read_only_mode(self, tmp_path, monkeypatch):
        root, target = self._takeover_root(tmp_path, monkeypatch)
        monkeypatch.setenv("ARTHA_LOCAL_DIR", str(tmp_path / "local"))
        monkeypatch.setenv("ARTHA_PREFLIGHT_READ_ONLY", "1")
        with pytest.raises(StateWriteConflict, match="read-only"):
            write(target, "proposed", domain="goals", source="test", snapshot=False,
                  pii_check=False, _refusal_recording=False)
        assert not (root / "state" / ".handoff.json").exists()

    def test_guarded_writer_refuses_foreign_pending_without_takeover(self, tmp_path, monkeypatch):
        import handoff

        root, target = self._takeover_root(tmp_path, monkeypatch)
        local_a, local_b = tmp_path / "local-a", tmp_path / "local-b"
        monkeypatch.setenv("ARTHA_LOCAL_DIR", str(local_a))
        assert handoff.seal(root, owner_confirmed_sync=True, hostname="HOST-A").status == "sealed"
        manifest = root / "state" / ".handoff.json"
        payload = json.loads(manifest.read_text())
        payload["pending_run"] = "foreign-run"
        manifest.write_text(json.dumps(payload))
        before = manifest.read_bytes()
        monkeypatch.setenv("ARTHA_LOCAL_DIR", str(local_b))
        monkeypatch.setattr(handoff, "host_id", lambda: "HOST-B")
        with pytest.raises(StateWriteConflict, match="pending"):
            write(target, "proposed", domain="goals", source="test", snapshot=False,
                  pii_check=False, _refusal_recording=False)
        assert manifest.read_bytes() == before
        assert "original" in target.read_text()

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
        conflict = tmp_path / "state-synthetic-host-aB12.md"
        conflict.write_text("other writer", encoding="utf-8")
        _, token = read_versioned(target)
        monkeypatch.setattr(
            "lib.sync_conflicts.runtime_hostnames",
            lambda: ("synthetic-host-aB12",),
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
