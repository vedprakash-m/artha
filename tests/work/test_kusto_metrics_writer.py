"""
Tests for write_kusto_metrics_state() and its extractor helpers.

Covers: _extract_fleet_size, _extract_velocity, _extract_throughput,
_extract_incidents, _kusto_ts, write_kusto_metrics_state.
"""
from __future__ import annotations

import sys
from pathlib import Path
from unittest.mock import patch

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "scripts"))

from work_domain_writers import (
    _extract_fleet_size,
    _extract_incidents,
    _extract_throughput,
    _extract_velocity,
    _kusto_ts,
    write_kusto_metrics_state,
)

# ---------------------------------------------------------------------------
# _kusto_ts
# ---------------------------------------------------------------------------


class TestKustoTs:
    def test_returns_compact_date(self):
        ts = _kusto_ts()
        assert "/" in ts
        parts = ts.split("/")
        assert len(parts) == 2
        month, day = int(parts[0]), int(parts[1])
        assert 1 <= month <= 12
        assert 1 <= day <= 31

    def test_no_leading_zeros(self):
        """Cross-platform: no zero-padding (the whole reason we don't use strftime)."""
        ts = _kusto_ts()
        month, day = ts.split("/")
        # Leading zeros would mean '01' instead of '1'
        if int(month) < 10:
            assert not month.startswith("0")
        if int(day) < 10:
            assert not day.startswith("0")


# ---------------------------------------------------------------------------
# _extract_fleet_size
# ---------------------------------------------------------------------------


class TestExtractFleetSize:
    def test_standard_row(self):
        rows = [{"value": 38}]
        result = _extract_fleet_size(rows)
        assert len(result) == 1
        metric_id, val = result[0]
        assert metric_id == "M01"
        assert "service health metric: 38" in val
        assert "Kusto live" in val

    def test_without_optional_field(self, work_config_dir):
        (work_config_dir / "user_profile.yaml").write_text(
            "private_overrides:\n  work_fleet_tenant_breakdown:\n"
            "    fields:\n      - {columns: [indexed], label: indexed branches}\n"
            "      - {columns: [mobile], label: mobile libraries, optional: true}\n",
            encoding="utf-8",
        )
        rows = [{"indexed": 14}]
        result = _extract_fleet_size(rows)
        assert "14 indexed branches" in result[0][1]
        assert "mobile libraries" not in result[0][1]

    def test_lowercase_keys(self):
        rows = [{"metric_value": 42}]
        result = _extract_fleet_size(rows)
        assert len(result) == 1
        assert "service health metric: 42" in result[0][1]

    def test_empty_rows(self):
        assert _extract_fleet_size([]) == []

    def test_none_rows(self):
        assert _extract_fleet_size(None) == []


# ---------------------------------------------------------------------------
# _extract_velocity
# ---------------------------------------------------------------------------


class TestExtractVelocity:
    def test_p50_and_p90(self):
        rows = [
            {"Percentile": "P50", "Hours": 2.5},
            {"Percentile": "P75", "Hours": 4.75},
            {"Percentile": "P90", "Hours": 7.25},
        ]
        result = _extract_velocity(rows)
        ids = {r[0] for r in result}
        assert "M04" in ids  # P50
        assert "M05" in ids  # P90
        for mid, val in result:
            assert "Kusto live" in val

    def test_missing_percentiles(self):
        rows = [{"Percentile": "P75", "Hours": 5}]
        result = _extract_velocity(rows)
        assert result == []  # Neither P50 nor P90

    def test_empty_rows(self):
        assert _extract_velocity([]) == []


# ---------------------------------------------------------------------------
# _extract_throughput
# ---------------------------------------------------------------------------


class TestExtractThroughput:
    def test_standard(self):
        rows = [{"TotalDeploys": 84}]
        result = _extract_throughput(rows)
        assert len(result) == 1
        assert result[0][0] == "M06"
        assert "84" in result[0][1]

    def test_alt_key(self):
        rows = [{"Deploys": 65}]
        result = _extract_throughput(rows)
        assert "65" in result[0][1]

    def test_empty(self):
        assert _extract_throughput([]) == []


# ---------------------------------------------------------------------------
# _extract_incidents
# ---------------------------------------------------------------------------


class TestExtractIncidents:
    def test_multiple_severities(self):
        rows = [
            {"Severity": 0},
            {"Severity": 1},
            {"Severity": 1},
            {"Severity": 2},
        ]
        result = _extract_incidents(rows)
        assert len(result) == 1
        assert result[0][0] == "M20"
        assert "4 active" in result[0][1]

    def test_empty_rows_means_zero(self):
        result = _extract_incidents([])
        assert len(result) == 1
        assert "0 active" in result[0][1]


# ---------------------------------------------------------------------------
# write_kusto_metrics_state
# ---------------------------------------------------------------------------

_SAMPLE_MD = """\
---
title: Program Structure
---

## Signal Summary

| Signal | Count | Description |
|--------|-------|-------------|
| 🔴 Red | 2 | Needs action |
| 🟡 Yellow | 8 | Monitor |
| 🟢 Green | 2 | On track |

### WS1 — Library Catalogue

| ID | Metric Name | Current Value | Target | Signal | Source |
|----|-------------|---------------|--------|--------|--------|
| M01 | Search Quality | **28 points** old | 40 points | 🟡 | Manual |
| M04 | Returns Sorting P50 | **3 hrs** old | 2 hrs | 🟡 | Manual |
| M05 | Returns Sorting P90 | **8 hrs** old | 6 hrs | 🔴 | Manual |
| M06 | Weekly Returns | **75 books/7d** | 100 | 🟡 | Manual |
| M20 | Unresolved Catalogue Errors | **5 active** old | 0 | 🔴 | Manual |
"""


@pytest.fixture
def metric_profile(work_config_dir):
    (work_config_dir / "user_profile.yaml").write_text(
        "private_overrides:\n  work_kusto_query_metrics:\n"
        "    GQ-901: fleet_size\n    GQ-902: velocity\n    GQ-903: throughput\n",
        encoding="utf-8",
    )


@pytest.mark.parametrize("profile", [None, "private_overrides:\n  work_kusto_query_metrics: {}\n"])
def test_no_mapping_warns_and_leaves_metrics_untouched(tmp_path, work_config_dir, caplog, profile):
    if profile:
        (work_config_dir / "user_profile.yaml").write_text(profile, encoding="utf-8")
    dest = tmp_path / "program-structure.md"
    dest.write_text(_SAMPLE_MD, encoding="utf-8")
    assert not write_kusto_metrics_state(_metric_update(), dest)
    assert dest.read_text(encoding="utf-8") == _SAMPLE_MD
    assert "set private_overrides.work_kusto_query_metrics" in caplog.text


@pytest.mark.usefixtures("metric_profile")
class TestWriteKustoMetricsState:
    def test_updates_metrics_in_place(self, tmp_path):
        dest = tmp_path / "program-structure.md"
        dest.write_text(_SAMPLE_MD, encoding="utf-8")

        kusto_data = {
            "GQ-901": {
                "rows": [{"value": 35}],
                "card": None,
            },
            "GQ-902": {
                "rows": [
                    {"Percentile": "P50", "Hours": 2},
                    {"Percentile": "P90", "Hours": 7},
                ],
                "card": None,
            },
        }
        assert write_kusto_metrics_state(kusto_data, dest)
        content = dest.read_text(encoding="utf-8")

        assert "service health metric: 35" in content
        assert "28 points" not in content  # Old value replaced
        assert "last_updated:" in content

    def test_skips_missing_file(self, tmp_path, caplog):
        dest = tmp_path / "nonexistent.md"
        write_kusto_metrics_state({"GQ-901": {"rows": [], "card": None}}, dest)
        # Should not raise, just warn

    def test_no_update_on_unknown_query(self, tmp_path):
        dest = tmp_path / "program-structure.md"
        dest.write_text(_SAMPLE_MD, encoding="utf-8")
        original = dest.read_text(encoding="utf-8")

        write_kusto_metrics_state({"GQ-999": {"rows": [{"x": 1}], "card": None}}, dest)
        assert dest.read_text(encoding="utf-8") == original

    def test_extractor_failure_is_isolated(self, tmp_path):
        """If one extractor throws, others still run."""
        dest = tmp_path / "program-structure.md"
        dest.write_text(_SAMPLE_MD, encoding="utf-8")

        kusto_data = {
            "GQ-901": {"rows": [{"value": 37}], "card": None},
            "GQ-903": {"rows": [{"TotalDeploys": 95}], "card": None},
        }

        with patch("work_domain_writers._extract_fleet_size", side_effect=ValueError("boom")):
            write_kusto_metrics_state(kusto_data, dest)

        content = dest.read_text(encoding="utf-8")
        # GQ-903 should still have updated M06
        assert "95 deploys/7d" in content

    def test_empty_kusto_data(self, tmp_path):
        dest = tmp_path / "program-structure.md"
        dest.write_text(_SAMPLE_MD, encoding="utf-8")
        original = dest.read_text(encoding="utf-8")

        write_kusto_metrics_state({}, dest)
        assert dest.read_text(encoding="utf-8") == original


def _metric_update():
    return {"GQ-901": {"rows": [{"value": 35}], "card": None}}


def test_freshness_stamp_preserves_crlf_and_replaces_only_last_updated(tmp_path, metric_profile):
    dest = tmp_path / "program-structure.md"
    raw = _SAMPLE_MD.replace("title: Program Structure\n",
                             "title: Program Structure\nlast_updated: old\n").replace("\n", "\r\n")
    dest.write_bytes(raw.encode())
    write_kusto_metrics_state(_metric_update(), dest)
    content = dest.read_bytes()
    assert content.count(b"last_updated:") == 1
    assert b"last_updated: old" not in content
    assert b"service health metric: 35" in content
    assert b"\n" not in content.replace(b"\r\n", b"")
    assert content.startswith(b"---\r\ntitle: Program Structure\r\nlast_updated:")


@pytest.mark.parametrize("header", [
    "---\nlast_updated: old\n",
    "---\nlast_updated: old\n---not-a-closing-line\n",
])
def test_malformed_freshness_header_is_logged_and_left_unchanged(tmp_path, caplog, header, metric_profile):
    dest = tmp_path / "program-structure.md"
    raw = (header + _SAMPLE_MD.split("## Signal Summary", 1)[1]).replace("\n", "\r\n").encode()
    dest.write_bytes(raw)
    write_kusto_metrics_state(_metric_update(), dest)
    assert dest.read_bytes() == raw
    assert "malformed" in caplog.text
