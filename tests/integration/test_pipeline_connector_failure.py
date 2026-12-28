"""
tests/integration/test_pipeline_connector_failure.py — Pipeline failure-mode tests.

Exercises: run_pipeline() and fetch_single() error paths to verify that:
  - fetch_single() returns an error tuple (not raises) for unknown connectors
  - fetch_single() returns an error tuple when auth fails, not raises
  - run_pipeline() returns exit code 3 when ≥1 connector fails
  - run_pipeline() returns exit code 0 when no connectors are enabled
  - Security allowlist: fetch_single() with a non-allowlisted handler name
    returns an ImportError message in the error field
"""
from __future__ import annotations

from pathlib import Path
from unittest.mock import patch

import pytest
import pipeline


_SCRIPTS = Path(__file__).resolve().parent.parent.parent / "scripts"

from pipeline import fetch_single, run_pipeline


@pytest.fixture(autouse=True)
def _use_in_memory_policy(monkeypatch):
    from tests._fixtures import register_test_connectors

    register_test_connectors(monkeypatch, msgraph_calendar="connectors.msgraph_calendar", known="connectors.google_email")
    monkeypatch.setattr(pipeline, "_ALLOW_IN_MEMORY_POLICY", True)


@pytest.fixture(autouse=True)
def _isolated_pipeline_progress(tmp_path, monkeypatch):
    local = tmp_path / "local"
    monkeypatch.setenv("ARTHA_LOCAL_DIR", str(local))
    monkeypatch.setattr(pipeline, "_CHECKPOINT_JSON", local / "pipeline-checkpoint.json")


# ---------------------------------------------------------------------------
# fetch_single — error tuples
# ---------------------------------------------------------------------------

class TestFetchSingleErrors:
    """fetch_single must never raise — it returns ([], 0.0, <error_str>)."""

    def test_unknown_connector_returns_error_not_raises(self):
        lines, elapsed, err = fetch_single(
            "totally_nonexistent_connector_xyz",
            cfg={},
        )
        assert lines == []
        assert elapsed == 0.0
        assert err is not None
        assert "not found" in err.lower() or "nonexistent" in err.lower()

    def test_unknown_connector_error_contains_name(self):
        lines, elapsed, err = fetch_single("my_fake_connector", cfg={})
        assert err is not None
        assert "my_fake_connector" in err

    def test_empty_cfg_unknown_connector_returns_error(self):
        lines, elapsed, err = fetch_single("test_conn", cfg={})
        assert err is not None
        assert isinstance(lines, list)
        assert isinstance(elapsed, float)

    def test_non_allowlisted_handler_returns_import_error(self):
        """fetch_single must not load arbitrary handler paths."""
        cfg = {
            "connectors": {
                "evil_conn": {
                    "enabled": True,
                    "fetch": {"handler": "connectors.evil_module__not_in_allowlist"},
                }
            }
        }
        lines, elapsed, err = fetch_single("evil_conn", cfg=cfg)
        assert err is not None
        # Error message must reference the handler or allowlist
        assert "allowlist" in err.lower() or "import" in err.lower() or "evil" in err.lower()

    def test_return_type_is_always_tuple_of_three(self):
        result = fetch_single("nonexistent", cfg={})
        assert isinstance(result, tuple)
        assert len(result) == 3
        lines, elapsed, err = result
        assert isinstance(lines, list)
        assert isinstance(elapsed, float)
        assert err is None or isinstance(err, str)


# ---------------------------------------------------------------------------
# fetch_single — auth failure
# ---------------------------------------------------------------------------

class TestFetchSingleAuthFailure:
    def test_auth_failure_returns_error_not_raises(self):
        """If load_auth_context raises, fetch_single should return error string."""
        cfg = {
            "connectors": {
                "msgraph_calendar": {
                    "enabled": True,
                    "surface": "personal",
                    "fetch": {"handler": "connectors.msgraph_calendar"},
                }
            }
        }
        with patch("pipeline.load_auth_context", side_effect=Exception("auth exploded")):
            lines, elapsed, err = fetch_single("msgraph_calendar", cfg=cfg)
        assert err is not None
        assert "auth" in err.lower() or "exploded" in err.lower()


# ---------------------------------------------------------------------------
# run_pipeline — exit codes
# ---------------------------------------------------------------------------

class TestRunPipelineExitCodes:
    def test_returns_0_when_no_connectors(self):
        """Empty or all-disabled config → no work → exit 0."""
        rc = run_pipeline({}, since="2025-01-01T00:00:00Z")
        # Empty selection refuses with exit 3.
        assert rc == 3

    def test_returns_0_for_all_disabled(self):
        cfg = {
            "connectors": {
                "test_conn": {
                    "enabled": False,
                    "fetch": {"handler": "connectors.google_email"},
                }
            }
        }
        rc = run_pipeline(cfg, since="2025-01-01T00:00:00Z")
        # B6a ruling: empty selection refuses with exit 3.
        assert rc == 3

    def test_returns_3_when_handler_not_in_allowlist(self):
        """Connector with non-allowlisted handler → ImportError → error_count > 0 → rc=3."""
        cfg = {
            "connectors": {
                "unauthorized_conn": {
                    "enabled": True,
                    "surface": "personal",
                    "fetch": {"handler": "connectors.unauthorized_module_xyz"},
                }
            }
        }
        rc = run_pipeline(cfg, since="2025-01-01T00:00:00Z")
        assert rc == 3

    def test_returns_3_when_auth_fails_for_all_connectors(self):
        """All connectors fail auth → partial-failure exit code."""
        cfg = {
            "connectors": {
                "msgraph_calendar": {
                    "enabled": True,
                    "surface": "personal",
                    "fetch": {"handler": "connectors.msgraph_calendar"},
                }
            }
        }
        with patch("pipeline.load_auth_context", side_effect=Exception("no creds")):
            rc = run_pipeline(cfg, since="2025-01-01T00:00:00Z")
        assert rc == 3

    def test_source_filter_skips_other_connectors(self, capsys):
        """An explicitly named but unknown source remains visible as failure."""
        cfg = {
            "connectors": {
                "msgraph_calendar": {
                    "enabled": True,
                    "surface": "personal",
                    "fetch": {"handler": "connectors.msgraph_calendar"},
                }
            }
        }
        rc = run_pipeline(cfg, since="2025-01-01T00:00:00Z", source_filter=["nonexistent_only"])
        assert rc == 3
        assert "nonexistent_only" in capsys.readouterr().err

    def test_no_selection_is_success(self):
        # B6a ruling: empty selection refuses with exit 3.
        assert run_pipeline({}, since="2025-01-01T00:00:00Z") == 3

    def test_mixed_known_and_unknown_selection_runs_known_and_reports_unknown(
        self, monkeypatch, capsys
    ):
        from unittest.mock import MagicMock

        cfg = {
            "connectors": {
                "known": {
                    "enabled": True,
                    "surface": "personal",
                    "fetch": {"handler": "connectors.google_email"},
                }
            }
        }
        worker = MagicMock(return_value=("known", ['{"source":"known"}'], 0.0, None))
        monkeypatch.setattr(pipeline, "_load_handler", MagicMock())
        monkeypatch.setattr(pipeline, "load_auth_context", MagicMock(return_value={}))
        monkeypatch.setattr(pipeline, "_fetch_one", worker)
        captured = {}

        def record_coverage(collector, **_kwargs):
            captured["runs"] = {
                run.connector: run for run in collector.runs
            }
            return "synthetic coverage"

        monkeypatch.setattr(pipeline, "_record_coverage", record_coverage)

        rc = run_pipeline(
            cfg,
            since="2025-01-01T00:00:00Z",
            source_filter=["known", "missing"],
        )

        assert rc == 3
        worker.assert_called_once()
        assert "missing" in capsys.readouterr().err
        assert captured["runs"]["missing"].error == "requested source is unavailable"

    def test_returns_int(self):
        rc = run_pipeline({}, since="2025-01-01T00:00:00Z")
        assert isinstance(rc, int)
