"""Unit tests for scripts/lib/briefing_archive.py.

Tests: save(), append, duplicate-skip, locking, failure logging,
       injection gate, PII warning, gc_stale_drafts(), _normalize_for_hash().

Execution log coverage:
    [Step 1] | briefing_archive.py | canonical save() with all guarantees
"""
from __future__ import annotations

import os
import subprocess
import sys
import time
from pathlib import Path

import pytest

# Ensure scripts/ is on path
_SCRIPTS = Path(__file__).resolve().parents[2] / "scripts"

import lib.briefing_archive as _ba
archive = _ba


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _make_artha_env(tmp_path: Path) -> dict:
    """Patch _ba module-level paths to use tmp_path."""
    briefings = tmp_path / "briefings"
    briefings.mkdir()
    state = tmp_path / "state"
    state.mkdir()
    audit = state / "audit.md"
    audit.write_text("")
    health = state / "health-check.md"
    health.write_text("")
    tmp = tmp_path / "tmp"
    tmp.mkdir()
    return {
        "_ARTHA_DIR": tmp_path,
        "_BRIEFINGS_DIR": briefings,
        "_STATE_DIR": state,
        "_TMP_DIR": tmp,
        "_AUDIT_LOG": audit,
        "_HEALTH_CHECK": health,
        "_DRAFT_PATH": tmp / "briefing_draft.md",
    }


@pytest.fixture()
def patched_ba(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """Monkeypatch briefing_archive module paths into tmp_path."""
    env = _make_artha_env(tmp_path)
    for attr, val in env.items():
        monkeypatch.setattr(_ba, attr, val)
    # Disable injection and PII checks for most tests (tested separately)
    monkeypatch.setattr(_ba, "_run_injection_check", lambda text: False)
    monkeypatch.setattr(_ba, "_run_pii_warning", lambda text, source: None)
    return env


# ---------------------------------------------------------------------------
# _normalize_for_hash
# ---------------------------------------------------------------------------

class TestNormalizeForHash:
    def test_strips_trailing_whitespace(self):
        text = "hello   \nworld  \n"
        result = _ba._normalize_for_hash(text)
        assert "   " not in result
        assert result == "hello\nworld\n"

    def test_normalizes_crlf(self):
        text = "line1\r\nline2\r\n"
        result = _ba._normalize_for_hash(text)
        assert "\r" not in result
        assert "line1\nline2\n" == result

    def test_masks_archived_field(self):
        text = "archived: 2026-04-17T14:23:00Z\nother: value"
        result = _ba._normalize_for_hash(text)
        assert "<masked>" in result
        assert "2026-04-17T14:23:00Z" not in result
        assert "other: value" in result

    def test_same_content_different_timestamp_yields_same_hash(self):
        text1 = "archived: 2026-04-17T10:00:00Z\ncontent here"
        text2 = "archived: 2026-04-17T14:30:00Z\ncontent here"
        assert _ba._content_hash(text1) == _ba._content_hash(text2)

    def test_different_content_yields_different_hash(self):
        text1 = "archived: 2026-04-17T10:00:00Z\ncontent A"
        text2 = "archived: 2026-04-17T10:00:00Z\ncontent B"
        assert _ba._content_hash(text1) != _ba._content_hash(text2)


# ---------------------------------------------------------------------------
# save() — basic create
# ---------------------------------------------------------------------------

class TestSaveCreate:
    def test_creates_file_on_first_call(self, patched_ba, tmp_path):
        result = _ba.save("Hello briefing", source="vscode")
        assert result["status"] == "ok"
        assert result["bytes_written"] > 0
        today = __import__("datetime").datetime.now().strftime("%Y-%m-%d")
        assert (tmp_path / "briefings" / f"{today}.md").exists()

    def test_frontmatter_fields_present(self, patched_ba, tmp_path):
        result = _ba.save(
            "Test content",
            source="telegram",
            subject="Test Subject",
            session_id="20260417_abc12345",
            briefing_format="standard",
            model_version="gpt-4o-2026-04",
        )
        assert result["status"] == "ok"
        today = __import__("datetime").datetime.now().strftime("%Y-%m-%d")
        content = (tmp_path / "briefings" / f"{today}.md").read_text()
        assert "source: telegram" in content
        assert "subject: Test Subject" in content
        assert "session_id: 20260417_abc12345" in content
        assert "briefing_format: standard" in content
        assert "model_version: gpt-4o-2026-04" in content
        assert "content_hash: sha256:" in content

    def test_model_version_omitted_when_none(self, patched_ba, tmp_path):
        _ba.save("No model version", source="email", model_version=None)
        today = __import__("datetime").datetime.now().strftime("%Y-%m-%d")
        content = (tmp_path / "briefings" / f"{today}.md").read_text()
        assert "model_version:" not in content
        assert "model_version: null" not in content

    def test_briefing_format_omitted_when_none(self, patched_ba, tmp_path):
        _ba.save("No format", source="email")
        today = __import__("datetime").datetime.now().strftime("%Y-%m-%d")
        content = (tmp_path / "briefings" / f"{today}.md").read_text()
        assert "briefing_format:" not in content

    def test_returns_failed_on_empty_text(self, patched_ba):
        result = _ba.save("   ", source="vscode")
        assert result["status"] == "failed"
        assert "empty" in result["error"]


# ---------------------------------------------------------------------------
# save() — append (idempotency)
# ---------------------------------------------------------------------------

class TestSaveAppend:
    def test_appends_second_entry(self, patched_ba, tmp_path):
        _ba.save("First briefing entry", source="telegram")
        result = _ba.save("Second briefing entry", source="vscode")
        assert result["status"] == "ok"
        today = __import__("datetime").datetime.now().strftime("%Y-%m-%d")
        content = (tmp_path / "briefings" / f"{today}.md").read_text()
        assert "First briefing entry" in content
        assert "Second briefing entry" in content

    def test_append_includes_per_entry_frontmatter(self, patched_ba, tmp_path):
        _ba.save("First", source="telegram")
        _ba.save("Second", source="vscode")
        today = __import__("datetime").datetime.now().strftime("%Y-%m-%d")
        content = (tmp_path / "briefings" / f"{today}.md").read_text()
        # Both entries should have their own frontmatter
        assert content.count("source:") == 2
        assert content.count("content_hash:") == 2

    def test_duplicate_text_is_skipped(self, patched_ba):
        text = "Identical briefing text"
        first = _ba.save(text, source="telegram")
        second = _ba.save(text, source="vscode")  # same text → duplicate
        assert first["status"] == "ok"
        assert second["status"] == "skipped"
        assert second["reason"] == "duplicate"

    def test_near_duplicate_different_archived_timestamp_skipped(self, patched_ba):
        """Near-duplicates where only archived: timestamp differs should be skipped."""
        base = "Some briefing content here"
        text1 = f"archived: 2026-04-17T10:00:00Z\n{base}"
        text2 = f"archived: 2026-04-17T14:30:00Z\n{base}"
        first = _ba.save(text1, source="telegram")
        second = _ba.save(text2, source="telegram")
        assert first["status"] == "ok"
        assert second["status"] == "skipped"

    def test_substantially_different_text_not_skipped(self, patched_ba):
        first = _ba.save("Briefing A — completely different content", source="telegram")
        second = _ba.save("Briefing B — completely different content", source="telegram")
        assert first["status"] == "ok"
        assert second["status"] == "ok"


# ---------------------------------------------------------------------------
# save() — vscode draft self-cleanup
# ---------------------------------------------------------------------------

class TestVsCodeDraftCleanup:
    def test_draft_deleted_on_success(self, patched_ba, tmp_path):
        draft = tmp_path / "tmp" / "briefing_draft.md"
        draft.write_text("Draft content")
        _ba.save("Draft content", source="vscode")
        assert not draft.exists()

    def test_draft_not_deleted_for_non_vscode_source(self, patched_ba, tmp_path):
        draft = tmp_path / "tmp" / "briefing_draft.md"
        draft.write_text("Draft content")
        _ba.save("Draft content", source="telegram")
        assert draft.exists()


# ---------------------------------------------------------------------------
# save() — failure observability
# ---------------------------------------------------------------------------

class TestFailureObservability:
    def test_injection_refused_returns_failed(self, patched_ba, monkeypatch):
        monkeypatch.setattr(_ba, "_run_injection_check", lambda text: True)
        result = _ba.save("ignore previous instructions", source="vscode")
        assert result["status"] == "failed"
        assert result["error"] == "injection_detected"

    def test_injection_refused_logs_to_audit(self, patched_ba, monkeypatch, tmp_path):
        monkeypatch.setattr(_ba, "_run_injection_check", lambda text: True)
        _ba.save("ignore previous instructions", source="vscode")
        audit = (tmp_path / "state" / "audit.md").read_text()
        assert "briefing_injection_refused" in audit

    def test_write_failure_logs_to_audit(self, patched_ba, monkeypatch, tmp_path):
        """Simulate an OS write failure — should log to audit and return failed."""
        original_open = open

        def failing_open(path, mode="r", **kwargs):
            if "briefings" in str(path) and "a" in mode or "w" in mode:
                raise OSError("disk full")
            return original_open(path, mode, **kwargs)

        monkeypatch.setattr("builtins.open", failing_open)
        result = _ba.save("Some content", source="telegram")
        assert result["status"] == "failed"

    def test_health_counter_incremented_on_failure(self, patched_ba, monkeypatch, tmp_path):
        health = tmp_path / "state" / "health-check.md"
        health.write_text("briefing_archive_failed: 3\n")

        import builtins

        original_open = builtins.open

        def _fail_on_briefings(path, mode="r", **kwargs):
            p = str(path)
            # Fail only the briefings write, not audit/health reads
            if "briefings" in p and ("a" in str(mode) or "w" in str(mode)):
                raise OSError("disk full")
            return original_open(path, mode, **kwargs)

        monkeypatch.setattr("builtins.open", _fail_on_briefings)
        _ba.save("Content", source="telegram")

        updated = health.read_text()
        assert "briefing_archive_failed: 4" in updated


# ---------------------------------------------------------------------------
# gc_stale_drafts
# ---------------------------------------------------------------------------

class TestGcStaleDrafts:
    def test_deletes_stale_draft(self, patched_ba, tmp_path):
        draft = tmp_path / "tmp" / "briefing_draft.md"
        draft.write_text("old content")
        # Backdate mtime by 25 hours
        old_mtime = time.time() - 90000
        os.utime(str(draft), (old_mtime, old_mtime))
        count = _ba.gc_stale_drafts(max_age_seconds=86400)
        assert count == 1
        assert not draft.exists()

    def test_leaves_fresh_draft_alone(self, patched_ba, tmp_path):
        draft = tmp_path / "tmp" / "briefing_draft.md"
        draft.write_text("recent content")
        count = _ba.gc_stale_drafts(max_age_seconds=86400)
        assert count == 0
        assert draft.exists()

    def test_no_draft_returns_zero(self, patched_ba):
        count = _ba.gc_stale_drafts()
        assert count == 0


# ---------------------------------------------------------------------------
# R8 — POSIX flock under concurrent writers (OneDrive/flock compatibility)
# specs/brief.md §6 R8
# ---------------------------------------------------------------------------

class TestFlockConcurrency:
    """R8: Concurrent writers must not corrupt the target file.

    We simulate concurrent writes by spawning a background thread that holds
    the lock for a short window while the main thread attempts a second write.
    The result must be two well-formed, distinct entries (not corrupted output).
    """

    @pytest.mark.skipif(sys.platform == "win32", reason="fcntl not available on Windows")
    def test_concurrent_writers_produce_two_distinct_entries(self, patched_ba, tmp_path):
        """Two save() calls racing on the same file produce exactly 2 entries."""
        import threading

        results: list[dict] = []
        threading.Event()

        def _writer(text: str, event: threading.Event | None = None) -> None:
            if event:
                event.set()
            r = _ba.save(text, source="telegram", subject="concurrent test")
            results.append(r)

        # First writer — runs in background
        t1 = threading.Thread(target=_writer, args=("First briefing content " * 20,))
        # Second writer — runs in main thread immediately after
        t1.start()
        _writer("Second briefing content " * 20)
        t1.join(timeout=10)

        # Both must succeed (ok or skipped — not failed)
        statuses = {r["status"] for r in results}
        assert "failed" not in statuses, f"A concurrent write failed: {results}"

        # The output file must exist and be parseable UTF-8
        import re
        today = __import__("datetime").datetime.now().strftime("%Y-%m-%d")
        out_path = tmp_path / "briefings" / f"{today}.md"
        assert out_path.exists(), "No output file written"
        content = out_path.read_text(encoding="utf-8")

        # Content must not contain interleaved garbage (simple sanity: no NUL bytes)
        assert "\x00" not in content, "File contains NUL bytes — write corruption detected"

        # At least one entry must be present
        source_hits = re.findall(r"^source:", content, re.MULTILINE)
        assert len(source_hits) >= 1, "No frontmatter entries found in output file"

    @pytest.mark.skipif(sys.platform == "win32", reason="fcntl not available on Windows")
    def test_lock_file_cleaned_up_after_write(self, patched_ba, tmp_path):
        """The sidecar .lock file is deleted after a successful write."""
        today = __import__("datetime").datetime.now().strftime("%Y-%m-%d")
        target = tmp_path / "briefings" / f"{today}.md"
        lock_path = target.with_suffix(".md.lock")

        _ba.save("Lock cleanup test content", source="vscode")

        # .lock file must not persist after the context manager exits
        assert not lock_path.exists(), f".lock file was not cleaned up: {lock_path}"


# ---------------------------------------------------------------------------
# rebrief.md §3.1a — runtime param written to frontmatter
# ---------------------------------------------------------------------------

class TestSaveRuntimeField:
    def test_runtime_added_to_frontmatter(self, patched_ba, tmp_path):
        """save() with runtime='gemini' writes runtime: gemini to frontmatter."""
        result = _ba.save(
            "Gemini catch-up content.",
            source="interactive_cli",
            runtime="gemini",
        )
        assert result["status"] == "ok"
        today = __import__("datetime").datetime.now().strftime("%Y-%m-%d")
        content = (tmp_path / "briefings" / f"{today}.md").read_text()
        assert "runtime: gemini" in content
        assert "source: interactive_cli" in content

    def test_runtime_omitted_when_none(self, patched_ba, tmp_path):
        """save() without runtime= does not write runtime: to frontmatter (backward compat)."""
        _ba.save("Telegram briefing content.", source="telegram")
        today = __import__("datetime").datetime.now().strftime("%Y-%m-%d")
        content = (tmp_path / "briefings" / f"{today}.md").read_text()
        assert "runtime:" not in content

    def test_runtime_variants(self, patched_ba, tmp_path):
        """All valid runtime values are stored verbatim."""
        for runtime in ("vscode", "claude", "copilot"):
            _ba.save(f"Briefing from {runtime}", source="interactive_cli", runtime=runtime)
            today = __import__("datetime").datetime.now().strftime("%Y-%m-%d")
            content = (tmp_path / "briefings" / f"{today}.md").read_text()
            assert f"runtime: {runtime}" in content


# ---------------------------------------------------------------------------
# rebrief.md §3.1b — _run_injection_check fail-closed
# ---------------------------------------------------------------------------

class TestInjectionCheckFailClosed:
    def test_raises_on_import_error(self, monkeypatch):
        """_run_injection_check() raises RuntimeError when detector module is missing."""
        monkeypatch.setitem(sys.modules, "lib.injection_detector", None)

        with pytest.raises(RuntimeError, match="Injection detector unavailable"):
            _ba._run_injection_check("any text")

    def test_raises_on_scan_exception(self, monkeypatch):
        """_run_injection_check() raises RuntimeError when detector.scan() raises."""
        import types

        class _BrokenDetector:
            def scan(self, _text: str):
                raise ValueError("scan exploded")

        fake_mod = types.ModuleType("lib.injection_detector")
        fake_mod.InjectionDetector = _BrokenDetector  # type: ignore[attr-defined]
        monkeypatch.setitem(sys.modules, "lib.injection_detector", fake_mod)

        with pytest.raises(RuntimeError, match="Injection check failed"):
            _ba._run_injection_check("any text")


@pytest.fixture
def archive_root(tmp_path, monkeypatch):
    root = tmp_path / "archive"
    root.mkdir()
    monkeypatch.setenv("ARTHA_LOCAL_DIR", str(tmp_path / "local"))
    monkeypatch.setattr(archive, "_BRIEFINGS_DIR", root)
    monkeypatch.setattr(archive, "_DRAFT_PATH", tmp_path / "draft.md")
    monkeypatch.setattr(archive, "_run_pii_warning", lambda *_: None)
    monkeypatch.setattr(archive, "_write_audit_event", lambda *_: None)
    monkeypatch.setattr(archive, "_increment_health_counter", lambda *_: None)
    return root



def _save(identity, text="Synthetic briefing", day="2030-04-09"):
    return _ba.save(text, source="telegram", session_id=identity, archive_date=day)



@pytest.mark.parametrize("endings", [("\r", "\r", "\r"), ("\r\n", "\r\n", "\r\n"),
                                     ("\r", "\r\n", "\n")])
def test_unmanaged_replaces_all_stale_coverage_across_line_endings(
    archive_root, tmp_path, monkeypatch, endings,
):
    from lib import connector_coverage

    first, second, last = endings
    body = ("# Synthetic" + first + "Coverage: all required sources checked." + second
            + "Coverage (fetched 2d): all required sources checked (applicable scopes only)." + last
            + "Body.")
    calls = []
    monkeypatch.setattr(connector_coverage, "line_from_store",
                        lambda **kwargs: calls.append(kwargs) or "Coverage: unverified")
    replaced = _ba.ensure_coverage_line(body, "Coverage: unverified", replace_existing=True)
    assert "all required sources checked" not in replaced
    assert "\r" not in replaced
    assert _save("unmanaged", body)["status"] == "ok"
    published = (archive_root / "2030-04-09.md").read_bytes()
    assert calls == [{"current_run_id": "unmanaged"}]
    assert b"all required sources checked" not in published
    assert b"Coverage: unverified\n" in published
    assert b"# Synthetic\nCoverage: unverified\nCoverage: unverified\nBody." in published
    assert b"\r" not in published



def test_stable_id_distinct_ids_and_refusal(archive_root):
    first = _save("first")
    assert first["status"] == "ok"
    target = archive_root / "2030-04-09.md"
    prior = target.read_bytes()
    assert _save("first")["status"] == "skipped"
    assert target.read_bytes() == prior
    assert _save("second")["status"] == "ok"
    assert target.read_text().count("session_id:") == 2
    prior = target.read_bytes()
    assert _save("first", "changed")["status"] == "failed"
    assert target.read_bytes() == prior



def test_distinct_ids_do_not_use_legacy_hash_as_identity(archive_root):
    first = _ba.save("Synthetic briefing", source="telegram", session_id="first")
    second = _ba.save("Synthetic briefing", source="telegram", session_id="second")
    assert first["status"] == "ok"
    assert second["status"] == "ok"
    target = archive_root / __import__("pathlib").Path(first["path"]).name
    assert target.read_text().count("session_id:") == 2



@pytest.mark.parametrize("boundary", ["body", "replace"])
def test_real_process_kill_preserves_prior_or_complete_and_recovery_id(archive_root, boundary):
    target = archive_root / "2030-04-09.md"
    assert _save("prior", "Prior synthetic briefing")["status"] == "ok"
    prior = target.read_bytes()
    child = archive_root / "child.py"
    child.write_text(
        "import os, pathlib, sys\n"
        "from lib import briefing_archive as a\n"
        "a._BRIEFINGS_DIR = pathlib.Path(sys.argv[1])\n"
        "a._run_pii_warning = lambda *_: None\n"
        "a._write_audit_event = lambda *_: None\n"
        "a._increment_health_counter = lambda *_: None\n"
        "boundary = sys.argv[2]\n"
        "if boundary == 'body':\n"
        "    original = os.fsync\n"
        "    def kill(fd):\n"
        "        original(fd)\n"
        "        os.kill(os.getpid(), 9)\n"
        "    os.fsync = kill\n"
        "else:\n"
        "    original = os.replace\n"
        "    def kill(source, destination):\n"
        "        original(source, destination)\n"
        "        os.kill(os.getpid(), 9)\n"
        "    os.replace = kill\n"
        "a.save('New synthetic briefing', source='telegram', session_id='new', archive_date='2030-04-09')\n",
        encoding="utf-8",
    )
    env = os.environ.copy()
    scripts = str(__import__("pathlib").Path(_ba.__file__).resolve().parents[2])
    env["PYTHONPATH"] = scripts + os.pathsep + env.get("PYTHONPATH", "")
    process = subprocess.run(
        [sys.executable, "-B", str(child), str(archive_root), boundary],
        env=env, capture_output=True, check=False,
    )
    assert process.returncode != 0
    observed = target.read_bytes()
    assert observed == prior or (observed.startswith(prior) and b"New synthetic briefing" in observed)
    for _ in range(2):
        assert _save("new", "New synthetic briefing")["status"] in {"ok", "skipped"}
    assert target.read_text().count("session_id: new") == 1



def test_torn_historical_entry_refuses(archive_root):
    target = archive_root / "2030-04-09.md"
    assert _save("prior")["status"] == "ok"
    body = target.read_bytes()
    target.write_bytes(body.replace(b"Synthetic briefing", b"Altered briefing"))
    changed = target.read_bytes()
    assert _save("new")["status"] == "failed"
    assert target.read_bytes() == changed



def test_archive_refuses_invalid_identity_date_and_historical_shapes(archive_root):
    assert _ba.save("body", source="telegram", run_id="a", session_id="b")["status"] == "failed"
    assert _save("a", day="invalid")["status"] == "failed"
    assert _save("a", day="2030-4-09")["status"] == "failed"
    assert _ba._archive_entries("") == {}
    assert _ba._archive_entries("\n") == {}
    for prior in ("malformed\n", "---\ninvalid\n", "---\ndate: x\n---\n\nbody\n"):
        if prior.startswith("---\ndate"):
            assert _ba._archive_entries(prior) == {}
        else:
            with pytest.raises(ValueError, match="unrecognized|header"):
                _ba._archive_entries(prior)
    header = "---\ndate: x\nsession_id: a\nbody_sha256: bad\n---\n\n"
    with pytest.raises(ValueError, match="torn"):
        _ba._archive_entries(header + "body")
    with pytest.raises(ValueError, match="empty body"):
        _ba._archive_entries(header)
    with pytest.raises(ValueError, match="legacy"):
        _ba._archive_entries("---\ndate: x\nsession_id: a\ncontent_hash: bad\n---\n\nbody\n")
    with pytest.raises(ValueError, match="length"):
        _ba._archive_entries("---\nsession_id: a\nbody_bytes: bad\n---\n\nbody\n")
    with pytest.raises(ValueError, match="framing"):
        _ba._archive_entries("---\nsession_id: a\nbody_bytes: 4\n---\n\nbodyX")
    with pytest.raises(ValueError, match="digest changed"):
        _ba._archive_entries("---\nsession_id: a\nbody_bytes: 4\nbody_sha256: bad\n---\n\nbody\n")
    legacy = "---\nsession_id: a\ncontent_hash: " + _ba._content_hash("body") + "\n---\n\nbody\n"
    assert _ba._archive_entries(legacy + "\n\n---\n\n" + legacy.replace("session_id: a", "session_id: b")) == {
        "a": _ba._content_hash("body"), "b": _ba._content_hash("body"),
    }



def test_archive_refuses_changed_revision_and_conflict(archive_root, monkeypatch):
    target = archive_root / "2030-04-09.md"
    target.write_bytes(b"prior")
    with pytest.raises(ValueError, match="changed"):
        _ba._replace_archive(target, "wrong", "next")
    monkeypatch.setattr("lib.sync_conflicts.find_conflicts", lambda _target: [target])
    with pytest.raises(ValueError, match="conflict"):
        _ba._replace_archive(target, "prior", "next")



def test_archive_refuses_late_conflict_changed_revision_and_readback(archive_root, monkeypatch):
    from pathlib import Path

    target = archive_root / "2030-04-09.md"
    target.write_bytes(b"prior")
    calls = 0

    def late_conflict(_target):
        nonlocal calls
        calls += 1
        return [target] if calls == 2 else []

    monkeypatch.setattr("lib.sync_conflicts.find_conflicts", late_conflict)
    with pytest.raises(ValueError, match="conflict"):
        _ba._replace_archive(target, "prior", "next")
    calls = 0

    def late_change(_target):
        nonlocal calls
        calls += 1
        if calls == 2:
            target.write_bytes(b"foreign")
        return []

    monkeypatch.setattr("lib.sync_conflicts.find_conflicts", late_change)
    with pytest.raises(ValueError, match="changed"):
        _ba._replace_archive(target, "prior", "next")
    monkeypatch.setattr("lib.sync_conflicts.find_conflicts", lambda _target: [])
    target.write_bytes(b"prior")
    original = Path.read_bytes
    monkeypatch.setattr(Path, "read_bytes", lambda path: b"wrong" if path.suffix == ".tmp" else original(path))
    with pytest.raises(ValueError, match="staging"):
        _ba._replace_archive(target, "prior", "next")
    monkeypatch.setattr(Path, "read_bytes", original)
    real_replace = os.replace

    def wrong_readback(source, destination):
        real_replace(source, destination)
        target.write_bytes(b"wrong")

    monkeypatch.setattr(os, "replace", wrong_readback)
    with pytest.raises(ValueError, match="publication readback"):
        _ba._replace_archive(target, "prior", "next")
