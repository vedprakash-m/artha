"""
tests/work/test_loop_detector.py — Tests for ST-05: Loop Detector.
"""
from __future__ import annotations

import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent.parent / "scripts" / "lib"))

from loop_detector import (
    RecurrenceScore,
    item_recurrence_score,
    all_surfaced_items,
    find_stuck_items,
    load_briefing_history,
    format_stuck_items_badge,
)


# ---------------------------------------------------------------------------
# item_recurrence_score
# ---------------------------------------------------------------------------


class TestItemRecurrenceScore:
    def test_no_history(self):
        result = item_recurrence_score("OI-001", [])
        assert isinstance(result, RecurrenceScore)
        assert result.item_id == "OI-001"
        assert result.appearances == 0
        assert result.closures == 0
        assert result.corrections == 0
        assert result.recurrence_score == 0
        assert result.stuck is False

    def test_single_appearance(self):
        history = [{"items_surfaced": ["OI-001"]}]
        result = item_recurrence_score("OI-001", history)
        assert result.appearances == 1
        assert result.recurrence_score == 1
        assert result.stuck is False

    def test_not_in_history(self):
        history = [{"items_surfaced": ["OI-002", "OI-003"]}]
        result = item_recurrence_score("OI-001", history)
        assert result.appearances == 0
        assert result.stuck is False

    def test_three_appearances_no_closure_is_stuck(self):
        history = [
            {"items_surfaced": ["OI-001"]},
            {"items_surfaced": ["OI-001"]},
            {"items_surfaced": ["OI-001"]},
        ]
        result = item_recurrence_score("OI-001", history)
        assert result.appearances == 3
        assert result.closures == 0
        assert result.stuck is True
        assert result.recurrence_score == 3

    def test_two_appearances_no_closure_not_stuck(self):
        history = [
            {"items_surfaced": ["OI-001"]},
            {"items_surfaced": ["OI-001"]},
        ]
        result = item_recurrence_score("OI-001", history)
        assert result.appearances == 2
        assert result.stuck is False

    def test_three_appearances_with_one_closure_not_stuck(self):
        history = [
            {"items_surfaced": ["OI-001"]},
            {"items_surfaced": ["OI-001"]},
            {"items_surfaced": ["OI-001"], "items_closed": ["OI-001"]},
        ]
        result = item_recurrence_score("OI-001", history)
        assert result.appearances == 3
        assert result.closures == 1
        assert result.stuck is False  # has a closure
        assert result.recurrence_score == 2

    def test_appearances_and_closures_cancel(self):
        history = [
            {"items_surfaced": ["OI-001"]},
            {"items_closed": ["OI-001"]},
        ]
        result = item_recurrence_score("OI-001", history)
        assert result.appearances == 1
        assert result.closures == 1
        assert result.recurrence_score == 0

    def test_corrections_counted(self):
        history = [
            {"items_surfaced": ["OI-001"], "items_corrected": ["OI-001"]},
            {"items_surfaced": ["OI-001"], "items_corrected": ["OI-001"]},
        ]
        result = item_recurrence_score("OI-001", history)
        assert result.corrections == 2

    def test_runs_with_missing_fields_ignored(self):
        history = [
            {},
            {"items_surfaced": None},
            {"items_surfaced": ["OI-001"]},
        ]
        result = item_recurrence_score("OI-001", history)
        assert result.appearances == 1

    def test_non_dict_entries_skipped(self):
        history = ["invalid", None, {"items_surfaced": ["OI-001"]}]  # type: ignore
        result = item_recurrence_score("OI-001", history)
        assert result.appearances == 1

    def test_multiple_items_independent(self):
        history = [
            {"items_surfaced": ["OI-001", "OI-002"]},
            {"items_surfaced": ["OI-001"]},
            {"items_surfaced": ["OI-001"]},
        ]
        r1 = item_recurrence_score("OI-001", history)
        r2 = item_recurrence_score("OI-002", history)
        assert r1.appearances == 3
        assert r1.stuck is True
        assert r2.appearances == 1
        assert r2.stuck is False


# ---------------------------------------------------------------------------
# all_surfaced_items
# ---------------------------------------------------------------------------


class TestAllSurfacedItems:
    def test_empty_history(self):
        assert all_surfaced_items([]) == set()

    def test_collects_all_items(self):
        history = [
            {"items_surfaced": ["OI-001", "OI-002"]},
            {"items_surfaced": ["OI-002", "OI-003"]},
        ]
        result = all_surfaced_items(history)
        assert result == {"OI-001", "OI-002", "OI-003"}

    def test_ignores_none_fields(self):
        history = [{"items_surfaced": None}, {}]
        assert all_surfaced_items(history) == set()

    def test_rejects_empty_strings(self):
        history = [{"items_surfaced": ["OI-001", "", "OI-002"]}]
        with pytest.raises(ValueError, match="invalid item history"):
            all_surfaced_items(history)


# ---------------------------------------------------------------------------
# find_stuck_items
# ---------------------------------------------------------------------------


class TestFindStuckItems:
    def test_no_stuck_items(self):
        history = [
            {"items_surfaced": ["OI-001"]},
            {"items_surfaced": ["OI-001"]},
        ]
        assert find_stuck_items(history) == []

    def test_finds_single_stuck_item(self):
        history = [
            {"items_surfaced": ["OI-001"]},
            {"items_surfaced": ["OI-001"]},
            {"items_surfaced": ["OI-001"]},
        ]
        stuck = find_stuck_items(history)
        assert len(stuck) == 1
        assert stuck[0].item_id == "OI-001"
        assert stuck[0].stuck is True

    def test_multiple_stuck_items_sorted_by_score_desc(self):
        history = [
            {"items_surfaced": ["OI-001", "OI-002"]},
            {"items_surfaced": ["OI-001", "OI-002"]},
            {"items_surfaced": ["OI-001", "OI-002"]},
            {"items_surfaced": ["OI-001"]},
            {"items_surfaced": ["OI-001"]},
        ]
        stuck = find_stuck_items(history)
        assert len(stuck) == 2
        # OI-001 has score 5, OI-002 has score 3 — OI-001 comes first
        assert stuck[0].item_id == "OI-001"
        assert stuck[1].item_id == "OI-002"

    def test_closed_item_not_stuck(self):
        history = [
            {"items_surfaced": ["OI-001"]},
            {"items_surfaced": ["OI-001"]},
            {"items_surfaced": ["OI-001"], "items_closed": ["OI-001"]},
        ]
        stuck = find_stuck_items(history)
        assert stuck == []


# ---------------------------------------------------------------------------
# load_briefing_history
# ---------------------------------------------------------------------------


class TestLoadBriefingHistory:
    def test_raises_if_no_file(self, tmp_path):
        with pytest.raises(FileNotFoundError):
            load_briefing_history(runs_path=tmp_path / "nonexistent.yaml")

    def test_loads_valid_yaml(self, tmp_path):
        import yaml  # type: ignore[import-not-found]
        data = [
            {"timestamp": "2026-04-01", "items_surfaced": ["OI-001"]},
            {"timestamp": "2026-04-02", "items_surfaced": ["OI-002"]},
        ]
        path = tmp_path / "catch_up_runs.yaml"
        path.write_text(yaml.dump(data), encoding="utf-8")
        result = load_briefing_history(runs_path=path)
        assert len(result) == 2
        assert result[0]["items_surfaced"] == ["OI-001"]

    def test_respects_max_entries(self, tmp_path):
        import yaml  # type: ignore[import-not-found]
        data = [{"timestamp": f"2026-04-0{i}", "items_surfaced": []} for i in range(1, 11)]
        path = tmp_path / "catch_up_runs.yaml"
        path.write_text(yaml.dump(data), encoding="utf-8")
        result = load_briefing_history(runs_path=path, max_entries=3)
        assert len(result) == 3

    def test_raises_on_malformed_yaml(self, tmp_path):
        import yaml  # type: ignore[import-not-found]
        path = tmp_path / "catch_up_runs.yaml"
        path.write_text("not: valid: yaml: : :", encoding="utf-8")
        with pytest.raises(yaml.YAMLError):
            load_briefing_history(runs_path=path)

    def test_raises_on_non_list_yaml(self, tmp_path):
        import yaml  # type: ignore[import-not-found]
        path = tmp_path / "catch_up_runs.yaml"
        path.write_text(yaml.dump({"key": "value"}), encoding="utf-8")
        with pytest.raises(ValueError, match="invalid briefing history"):
            load_briefing_history(runs_path=path)


# ---------------------------------------------------------------------------
# format_stuck_items_badge
# ---------------------------------------------------------------------------


class TestFormatStuckItemsBadge:
    def test_empty_list_returns_empty_string(self):
        assert format_stuck_items_badge([]) == ""

    def test_single_stuck_item(self):
        scores = [RecurrenceScore("OI-024", appearances=4, closures=0, corrections=0, recurrence_score=4, stuck=True)]
        output = format_stuck_items_badge(scores)
        assert "🔁" in output
        assert "OI-024" in output
        assert "4×" in output

    def test_multiple_stuck_items(self):
        scores = [
            RecurrenceScore("OI-001", 5, 0, 0, 5, True),
            RecurrenceScore("OI-002", 3, 0, 0, 3, True),
        ]
        output = format_stuck_items_badge(scores)
        assert "OI-001" in output
        assert "OI-002" in output
