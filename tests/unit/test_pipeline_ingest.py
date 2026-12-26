"""tests/unit/test_pipeline_ingest.py — Unit tests for _ingest_pending_briefs().

Verifies:
  1. W07: unowned staged briefings remain in place for owner review.
  2. S3: failed drafts remain in place; no .failed rename.
  3. No-op when tmp/ contains no staged files.

"""
from __future__ import annotations

from pathlib import Path


# ---------------------------------------------------------------------------
# Ensure scripts/ is importable
# ---------------------------------------------------------------------------
_SCRIPTS_DIR = Path(__file__).resolve().parent.parent.parent / "scripts"

os = __import__("os")
os.environ.setdefault("ARTHA_NO_REEXEC", "1")


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------







# ---------------------------------------------------------------------------
# W07: unowned staged files are never consumed
# ---------------------------------------------------------------------------





# ---------------------------------------------------------------------------
# S3: failed drafts are never renamed
# ---------------------------------------------------------------------------



# ---------------------------------------------------------------------------
# T-RI-03: no-op when tmp/ contains no staged files
# ---------------------------------------------------------------------------





def test_cli_pending_marker_failure_preserves_staged_briefings(
    tmp_path, monkeypatch,
):
    from contextlib import nullcontext
    from types import SimpleNamespace

    import pipeline as pl
    from lib import connector_coverage as cc

    staged = [
        tmp_path / "tmp" / "briefing_incoming_copilot.md",
        tmp_path / "tmp" / "briefing_incoming_vscode.md",
    ]
    originals = [b"Synthetic Copilot briefing\n", b"Synthetic VS Code briefing\n"]
    staged[0].parent.mkdir()
    for path, content in zip(staged, originals):
        path.write_bytes(content)
    monkeypatch.setattr(pl, "_REPO_ROOT", tmp_path)
    monkeypatch.setattr(pl, "writer_fence", lambda _root: nullcontext())
    monkeypatch.setenv("ARTHA_LOCAL_DIR", str(tmp_path))
    monkeypatch.setattr(
        "lib.state_writer.write_atomic",
        lambda path, _content, **_kwargs: SimpleNamespace(success=False)
        if path == cc.CoverageStore().pending_run_record_path()
        else SimpleNamespace(success=True),
    )
    catalog_loaded = []
    monkeypatch.setattr(
        pl,
        "_load_connectors_for_route",
        lambda _args: catalog_loaded.append(True) or {
            "connectors": {"gmail": {"enabled": True, "fetch": {}}},
        },
    )

    assert pl.main([]) != 0
    assert catalog_loaded == [True]
    assert all(path.exists() for path in staged)
    assert [path.read_bytes() for path in staged] == originals


def test_cli_health_probe_preserves_marker_bytes(tmp_path, monkeypatch):
    from contextlib import nullcontext

    import pipeline as pl
    from lib import connector_coverage as cc

    monkeypatch.setattr(pl, "_REPO_ROOT", tmp_path)
    monkeypatch.setattr(pl, "writer_fence", lambda _root: nullcontext())
    monkeypatch.setenv("ARTHA_LOCAL_DIR", str(tmp_path))
    store = cc.CoverageStore()
    store.publish_current_run_id("synthetic-verified")
    marker_paths = [
        store.pending_run_record_path(),
        store.expected_run_record_path(),
        store.run_record_path(),
    ]
    originals = [path.read_bytes() for path in marker_paths]
    monkeypatch.setattr(
        pl, "_load_connectors_for_route", lambda _args: {"connectors": {}},
    )
    monkeypatch.setattr(pl, "run_health_checks", lambda *_args, **_kwargs: 0)

    assert pl.main(["--health", "--connected", "--source", "gmail"]) == 0
    assert [path.read_bytes() for path in marker_paths] == originals


def test_cli_invalid_output_preserves_markers_and_staged_briefings(
    tmp_path, monkeypatch,
):
    from contextlib import nullcontext

    import pipeline as pl
    from lib import connector_coverage as cc

    staged = tmp_path / "tmp" / "briefing_incoming_copilot.md"
    staged.parent.mkdir()
    original = b"Synthetic pending briefing\n"
    staged.write_bytes(original)
    monkeypatch.setattr(pl, "_REPO_ROOT", tmp_path)
    monkeypatch.setattr(pl, "writer_fence", lambda _root: nullcontext())
    monkeypatch.setenv("ARTHA_LOCAL_DIR", str(tmp_path))
    store = cc.CoverageStore()
    store.publish_current_run_id("synthetic-verified")
    marker_paths = [
        store.pending_run_record_path(),
        store.expected_run_record_path(),
        store.run_record_path(),
    ]
    marker_bytes = [path.read_bytes() for path in marker_paths]
    monkeypatch.setattr(
        pl, "_validate_output_path",
        lambda *_args: (_ for _ in ()).throw(ValueError("unsafe output")),
    )
    monkeypatch.setattr(
        pl, "_load_connectors_for_route", lambda _args: {"connectors": {}},
    )

    assert pl.main(["--output", "unsafe.jsonl"]) == 2
    assert [path.read_bytes() for path in marker_paths] == marker_bytes
    assert staged.exists() and staged.read_bytes() == original


def test_cli_unmatched_source_preserves_markers_and_staged_briefings(
    tmp_path, monkeypatch,
):
    from contextlib import nullcontext

    import pipeline as pl
    from lib import connector_coverage as cc

    staged = tmp_path / "tmp" / "briefing_incoming_copilot.md"
    staged.parent.mkdir()
    original = b"Synthetic pending briefing\n"
    staged.write_bytes(original)
    monkeypatch.setattr(pl, "_REPO_ROOT", tmp_path)
    monkeypatch.setattr(pl, "writer_fence", lambda _root: nullcontext())
    monkeypatch.setenv("ARTHA_LOCAL_DIR", str(tmp_path))
    store = cc.CoverageStore()
    store.publish_current_run_id("synthetic-verified")
    marker_paths = [
        store.pending_run_record_path(),
        store.expected_run_record_path(),
        store.run_record_path(),
    ]
    marker_bytes = [path.read_bytes() for path in marker_paths]
    monkeypatch.setattr(
        pl,
        "_load_connectors_for_route",
        lambda _args: {"connectors": {"gmail": {"enabled": True, "fetch": {}}}},
    )

    assert pl.main(["--source", "unknown"]) != 0
    assert [path.read_bytes() for path in marker_paths] == marker_bytes
    assert staged.exists() and staged.read_bytes() == original


def test_passive_list_preserves_pending_brief_and_skips_held_lock(
    tmp_path, monkeypatch
):
    """A passive list must not initialize ingestion even with pending work."""
    import pipeline as pl

    staging = tmp_path / "tmp" / "briefing_incoming_test.md"
    staging.parent.mkdir()
    staging.write_text("synthetic pending briefing", encoding="utf-8")
    (tmp_path / "writer.lock").write_text("held", encoding="utf-8")

    monkeypatch.setattr(pl, "_REPO_ROOT", tmp_path)
    monkeypatch.setattr(pl, "load_connectors_config", lambda: {"connectors": {}})
    ingest = None
    fence = None
    try:
        from unittest.mock import Mock

        ingest = Mock(side_effect=AssertionError("ingest reached"))
        fence = Mock(side_effect=AssertionError("writer fence reached"))
        monkeypatch.setattr(pl, "_ingest_pending_briefs", ingest)
        monkeypatch.setattr(pl, "writer_fence", fence)
        assert pl._main(["--list"]) == 0
    finally:
        assert staging.read_text(encoding="utf-8") == "synthetic pending briefing"

    assert ingest is not None and not ingest.called
    assert fence is not None and not fence.called


# ---------------------------------------------------------------------------
# Pipeline post-fetch & post-process quality gates (WP-02)
# ---------------------------------------------------------------------------

def _gate_run(name="google_calendar", records=3, rejected=0, error=None, scopes=()):
    from lib import connector_coverage as cc
    return cc.ConnectorRun(name, records, rejected, [], error, list(scopes), 1.0)


def _failed_gates(checks):
    return [c.__name__ for c in checks if not c()]


def test_post_fetch_quality_gates():
    import pipeline as pl

    assert _failed_gates(pl._post_fetch_checks([_gate_run(), _gate_run("gmail", 40)], {}, error_count=0)) == []
    assert _failed_gates(pl._post_fetch_checks([_gate_run(records=0)], {}, error_count=0)) == []
    assert "no_degraded_or_unavailable_scope" in _failed_gates(pl._post_fetch_checks([_gate_run(records=0, rejected=9)], {}, error_count=0))

    failed_auth = _failed_gates(pl._post_fetch_checks([_gate_run(records=0, error="invalid_grant")], {}, error_count=1))
    assert "no_degraded_or_unavailable_scope" in failed_auth
    assert "at_least_one_connector_succeeded" in failed_auth

    chronic = pl._post_fetch_checks(
        [_gate_run(records=0, error="x")], {"google_calendar": {"failing_since": "2026-08-30T00:00:00Z"}},
        error_count=1, now="2026-10-11T00:00:00Z",
    )
    assert "no_chronic_connector_failure" in _failed_gates(chronic)
    recent = pl._post_fetch_checks(
        [_gate_run(records=0, error="x")], {"google_calendar": {"failing_since": "2026-10-10T00:00:00Z"}},
        error_count=1, now="2026-10-11T00:00:00Z",
    )
    assert "no_chronic_connector_failure" not in _failed_gates(recent)


def test_post_process_checks_and_gate_failure_message(tmp_path):
    import pipeline as pl
    from lib.quality_gate import evaluate_gate

    assert "no_rejected_records" in _failed_gates(pl._post_process_checks([_gate_run(rejected=2)], total_records=5, output_path=None))
    missing = tmp_path / "out.jsonl"
    assert "output_snapshot_written" in _failed_gates(pl._post_process_checks([_gate_run()], total_records=5, output_path=missing))
    missing.write_text('{"id": "1"}\n', encoding="utf-8")
    assert _failed_gates(pl._post_process_checks([_gate_run()], total_records=5, output_path=missing)) == []
    assert _failed_gates(pl._post_process_checks([_gate_run(records=0)], total_records=0, output_path=tmp_path / "x")) == []

    checks = pl._post_fetch_checks([_gate_run(records=0, rejected=3)], {}, error_count=0)
    msg = pl._gate_failure_message("post_fetch", evaluate_gate("post_fetch", checks, max_retries=0))
    assert "no_degraded_or_unavailable_scope" in msg and "connectors failed" not in msg


# ---------------------------------------------------------------------------
# Connector record schema validation
# ---------------------------------------------------------------------------

def test_connector_record_schema_validation_and_frozen():
    import pytest
    from schemas.connector_record import ConnectorRecord, validate_record

    raw = {"id": "r1", "source": "gmail", "date_iso": "2026-04-14", "subject": "Test", "body": "Hello", "labels": ["inbox"]}
    rec = validate_record(raw)
    assert isinstance(rec, ConnectorRecord) and rec.raw == raw
    with pytest.raises((AttributeError, TypeError)):
        rec.id = "mutated"  # type: ignore[misc]

    for bad, exc_t, match in [
        ({"source": "gmail", "date_iso": "2026-04-14"}, ValueError, "missing required field 'id'"),
        ({"id": "x", "date_iso": "2026-04-14"}, ValueError, "missing required field 'source'"),
        ({"id": "x", "source": "gmail"}, ValueError, "missing required field 'date_iso'"),
        ("not a dict", TypeError, "must be a dict"),
        ({"id": "", "source": "gmail", "date_iso": "2026-04-14"}, ValueError, "non-empty string"),
        ({"id": 123, "source": "gmail", "date_iso": "2026-04-14"}, ValueError, "must be str"),
    ]:
        with pytest.raises(exc_t, match=match):
            validate_record(bad)

    src = (_SCRIPTS_DIR / "pipeline.py").read_text(encoding="utf-8")
    assert '"validation_errors"' in src or "'validation_errors'" in src
    assert "_SCHEMA_VALIDATION_AVAILABLE" in src
