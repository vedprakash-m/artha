"""
tests/work/test_slo_engine.py — Tests for ST-04: SLO Engine + Error Budgets.
"""
from __future__ import annotations

import json
import sys
from datetime import datetime, timezone, timedelta
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent.parent / "scripts" / "lib"))

from slo_engine import (
    SLOEngine,
    SLODefinition,
    SLOReport,
    SLO_ACCURACY,
    SLO_RESPONSE_TIME,
    SLO_SAFETY,
    compute_error_budget,
    get_engine,
)


# ---------------------------------------------------------------------------
# compute_error_budget
# ---------------------------------------------------------------------------


class TestComputeErrorBudget:
    def test_empty_values_returns_full_budget(self):
        remaining, burn = compute_error_budget([], 0.85, SLO_ACCURACY)
        assert remaining == 1.0
        assert burn == 0.0

    def test_all_met_accuracy_full_budget(self):
        values = [0.9, 0.95, 0.88]  # all >= 0.85
        remaining, burn = compute_error_budget(values, 0.85, SLO_ACCURACY)
        assert remaining == 1.0
        assert burn == 0.0

    def test_all_missed_accuracy_zero_budget(self):
        values = [0.7, 0.6, 0.5]  # all < 0.85
        remaining, burn = compute_error_budget(values, 0.85, SLO_ACCURACY)
        assert remaining == 0.0
        assert burn > 1.0

    def test_response_time_all_within_target(self):
        values = [50.0, 80.0, 100.0]  # all <= 120
        remaining, burn = compute_error_budget(values, 120.0, SLO_RESPONSE_TIME)
        assert remaining == 1.0
        assert burn == 0.0

    def test_response_time_all_exceeded(self):
        values = [200.0, 300.0, 400.0]  # all > 120
        remaining, burn = compute_error_budget(values, 120.0, SLO_RESPONSE_TIME)
        assert remaining == 0.0
        assert burn > 1.0

    def test_partial_miss_burns_budget(self):
        # 1 miss out of 5 = 20% error rate; allowed = 10%
        values = [0.7, 0.9, 0.9, 0.9, 0.9]  # 1 miss for ACCURACY target 0.85
        remaining, burn = compute_error_budget(values, 0.85, SLO_ACCURACY)
        # 1 miss out of 5 = 20% error, allowed error fraction = 1 - 0.85 = 0.15
        # burn_rate = 0.2 / 0.15 > 1
        assert burn > 1.0

    def test_safety_slo_type(self):
        values = [0.95, 0.92, 0.91]  # all >= 0.90
        remaining, burn = compute_error_budget(values, 0.90, SLO_SAFETY)
        assert remaining == 1.0
        assert burn == 0.0


# ---------------------------------------------------------------------------
# SLOEngine basic construction
# ---------------------------------------------------------------------------


class TestSLOEngineConstruction:
    def test_default_slos_registered(self, tmp_path):
        engine = SLOEngine(artha_dir=tmp_path)
        slos = engine._slos
        assert "briefing_accuracy" in slos
        assert "pipeline_latency" in slos
        assert "cost_per_briefing" in slos
        assert "connector_success" in slos

    def test_register_custom_slo(self, tmp_path):
        engine = SLOEngine(artha_dir=tmp_path)
        custom = SLODefinition(
            slo_id="custom_slo",
            slo_type=SLO_ACCURACY,
            target=0.99,
            window_seconds=3600,
        )
        engine.register_slo(custom)
        assert "custom_slo" in engine._slos
        assert engine._slos["custom_slo"].target == 0.99

    def test_attach_cost_guard(self, tmp_path):
        engine = SLOEngine(artha_dir=tmp_path)
        sentinel = object()
        engine.attach_cost_guard(sentinel)
        assert engine._cost_guard is sentinel


# ---------------------------------------------------------------------------
# SLOEngine.status() — no data case
# ---------------------------------------------------------------------------


class TestSLOEngineStatusNoData:
    def test_returns_slo_report(self, tmp_path):
        engine = SLOEngine(artha_dir=tmp_path)
        report = engine.status()
        assert isinstance(report, SLOReport)
        assert isinstance(report.timestamp, str)
        assert isinstance(report.slos, dict)

    def test_all_slos_present_with_no_data(self, tmp_path):
        engine = SLOEngine(artha_dir=tmp_path)
        report = engine.status()
        for slo_id in ("briefing_accuracy", "pipeline_latency", "cost_per_briefing", "connector_success"):
            assert slo_id in report.slos

    def test_no_data_all_met(self, tmp_path):
        """With no data, all SLOs should be met (fail-open)."""
        engine = SLOEngine(artha_dir=tmp_path)
        report = engine.status()
        for slo_id, slo_status in report.slos.items():
            assert slo_status.met is True, f"SLO {slo_id} should be met with no data"

    def test_status_as_dict_json_serializable(self, tmp_path):
        engine = SLOEngine(artha_dir=tmp_path)
        d = engine.status_as_dict()
        # Should not raise
        serialized = json.dumps(d)
        assert "slos" in serialized
        assert "briefing_accuracy" in serialized


# ---------------------------------------------------------------------------
# SLOEngine.status() — with real data
# ---------------------------------------------------------------------------


def _write_catch_up_runs(tmp_path: Path, entries: list[dict]) -> None:
    """Write catch_up_runs.yaml with the given entries."""
    import yaml  # type: ignore[import-not-found]
    state_dir = tmp_path / "state"
    state_dir.mkdir(parents=True, exist_ok=True)
    (state_dir / "catch_up_runs.yaml").write_text(
        yaml.dump(entries), encoding="utf-8"
    )


def _write_metrics_snapshots(tmp_path: Path, entries: list[dict]) -> None:
    """Write tmp/catchup_metrics.json with the given entries."""
    tmp_dir = tmp_path / "tmp"
    tmp_dir.mkdir(parents=True, exist_ok=True)
    (tmp_dir / "catchup_metrics.json").write_text(
        json.dumps(entries), encoding="utf-8"
    )


def _recent_ts(delta_hours: int = 0) -> str:
    """Return ISO timestamp within the last 24h."""
    ts = datetime.now(timezone.utc) - timedelta(hours=delta_hours)
    return ts.isoformat()


class TestSLOEngineWithData:
    def test_briefing_accuracy_met(self, tmp_path):
        entries = [
            {"timestamp": _recent_ts(1), "correction_rate": 0.05},
            {"timestamp": _recent_ts(2), "correction_rate": 0.08},
        ]
        _write_catch_up_runs(tmp_path, entries)
        engine = SLOEngine(artha_dir=tmp_path)
        report = engine.status()
        acc = report.slos["briefing_accuracy"]
        # accuracy = 1 - correction_rate: 0.95, 0.92 → avg ≈ 0.935 ≥ 0.85
        assert acc.met is True
        assert acc.current_value > 0.85
        assert acc.sample_count == 2

    def test_briefing_accuracy_missed(self, tmp_path):
        entries = [
            {"timestamp": _recent_ts(1), "correction_rate": 0.30},
            {"timestamp": _recent_ts(2), "correction_rate": 0.40},
        ]
        _write_catch_up_runs(tmp_path, entries)
        engine = SLOEngine(artha_dir=tmp_path)
        report = engine.status()
        acc = report.slos["briefing_accuracy"]
        # accuracy = 0.70, 0.60 → avg = 0.65 < 0.85
        assert acc.met is False
        assert acc.current_value < 0.85

    def test_pipeline_latency_met(self, tmp_path):
        snapshots = [
            {"timestamp": _recent_ts(1), "total_elapsed_seconds": 90.0, "phases": {}, "steps": {}, "counters": {}, "eval": {}},
            {"timestamp": _recent_ts(2), "total_elapsed_seconds": 105.0, "phases": {}, "steps": {}, "counters": {}, "eval": {}},
        ]
        _write_metrics_snapshots(tmp_path, snapshots)
        engine = SLOEngine(artha_dir=tmp_path)
        report = engine.status()
        lat = report.slos["pipeline_latency"]
        assert lat.met is True
        assert lat.current_value <= 120.0
        assert lat.sample_count == 2

    def test_pipeline_latency_missed(self, tmp_path):
        snapshots = [
            {"timestamp": _recent_ts(1), "total_elapsed_seconds": 200.0, "phases": {}, "steps": {}, "counters": {}, "eval": {}},
            {"timestamp": _recent_ts(2), "total_elapsed_seconds": 180.0, "phases": {}, "steps": {}, "counters": {}, "eval": {}},
        ]
        _write_metrics_snapshots(tmp_path, snapshots)
        engine = SLOEngine(artha_dir=tmp_path)
        report = engine.status()
        lat = report.slos["pipeline_latency"]
        assert lat.met is False
        assert lat.current_value > 120.0

    def test_connector_success_from_runs(self, tmp_path):
        entries = [
            {"timestamp": _recent_ts(1), "connector_success_rate": 0.95},
            {"timestamp": _recent_ts(2), "connector_success_rate": 0.92},
        ]
        _write_catch_up_runs(tmp_path, entries)
        engine = SLOEngine(artha_dir=tmp_path)
        report = engine.status()
        cs = report.slos["connector_success"]
        assert cs.met is True
        assert cs.current_value >= 0.90

    def test_old_entries_excluded(self, tmp_path):
        """Entries older than the SLO window should be excluded."""
        old_ts = (datetime.now(timezone.utc) - timedelta(days=10)).isoformat()
        entries = [
            {"timestamp": old_ts, "correction_rate": 0.40},  # outside 7d window
        ]
        _write_catch_up_runs(tmp_path, entries)
        engine = SLOEngine(artha_dir=tmp_path)
        report = engine.status()
        acc = report.slos["briefing_accuracy"]
        assert acc.sample_count == 0  # old entry excluded
        assert acc.met is True  # no data → met (fail-open)

    def test_connector_success_from_metrics_counters(self, tmp_path):
        """connector_success_rate can be derived from counters in metrics snapshots."""
        snapshots = [
            {
                "timestamp": _recent_ts(1),
                "total_elapsed_seconds": 50.0,
                "phases": {}, "steps": {},
                "counters": {"connectors_ok": 9, "connectors_total": 10},
                "eval": {},
            },
        ]
        _write_metrics_snapshots(tmp_path, snapshots)
        engine = SLOEngine(artha_dir=tmp_path)
        report = engine.status()
        cs = report.slos["connector_success"]
        assert cs.met is True
        assert abs(cs.current_value - 0.9) < 0.01


# ---------------------------------------------------------------------------
# persist_to_health_check
# ---------------------------------------------------------------------------


class _FakeSnapshotVault:
    def encrypt_artifact(self, text):
        return b"sealed:" + text.encode("utf-8")

    def read_artifact(self, path):
        return path.read_bytes()[len(b"sealed:"):].decode("utf-8")


class TestPersistToHealthCheck:
    @pytest.fixture(autouse=True)
    def _hermetic_snapshots(self, tmp_path, monkeypatch):
        # The write path snapshots existing State; do not depend on the host's age key.
        from lib import state_snapshot

        monkeypatch.setenv("ARTHA_LOCAL_DIR", str(tmp_path.parent / f"{tmp_path.name}-local"))
        monkeypatch.setattr(state_snapshot, "_vault_for_snapshots", lambda _directory: _FakeSnapshotVault())
    def test_creates_health_check_if_absent(self, tmp_path):
        engine = SLOEngine(artha_dir=tmp_path)
        health_path = tmp_path / "state" / "health-check.md"
        engine.persist_to_health_check(health_check_path=health_path)
        assert health_path.exists()
        content = health_path.read_text(encoding="utf-8")
        assert "## SLO Status" in content
        assert "briefing_accuracy" in content

    def test_updates_existing_slo_section(self, tmp_path):
        health_path = tmp_path / "state" / "health-check.md"
        health_path.parent.mkdir(parents=True)
        health_path.write_text(
            "---\nschema_version: 1.1\ndomain: health-check\nlast_updated: 2026-11-20\n---\n"
            "# Health Check\n\n## SLO Status\n_Updated: old_\n\nold content\n\n## Other Section\nstuff\n",
            encoding="utf-8",
        )
        engine = SLOEngine(artha_dir=tmp_path)
        engine.persist_to_health_check(health_check_path=health_path)
        content = health_path.read_text(encoding="utf-8")
        assert "old content" not in content
        assert "## Other Section" in content
        assert "briefing_accuracy" in content

    def test_appends_slo_section_if_absent(self, tmp_path):
        health_path = tmp_path / "state" / "health-check.md"
        health_path.parent.mkdir(parents=True)
        health_path.write_text(
            "---\nschema_version: 1.1\ndomain: health-check\nlast_updated: 2026-11-20\n---\n"
            "# Health Check\n\nsome existing content\n",
            encoding="utf-8",
        )
        engine = SLOEngine(artha_dir=tmp_path)
        engine.persist_to_health_check(health_check_path=health_path)
        content = health_path.read_text(encoding="utf-8")
        assert "some existing content" in content
        assert "## SLO Status" in content


# ---------------------------------------------------------------------------
# get_engine factory
# ---------------------------------------------------------------------------


def test_get_engine_returns_slo_engine(tmp_path):
    engine = get_engine(artha_dir=tmp_path)
    assert isinstance(engine, SLOEngine)
    report = engine.status()
    assert isinstance(report, SLOReport)
