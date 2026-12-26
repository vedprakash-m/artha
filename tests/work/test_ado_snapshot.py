"""
tests/work/test_ado_snapshot.py — Tests for scripts/work/ado_snapshot.py (S-07).
specs/steal.md §15.3.3
"""
from __future__ import annotations

import json
import sys
from pathlib import Path


sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "scripts"))

from work.ado_snapshot import (
    diff_snapshots,
    save_snapshot,
)

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

_SAMPLE_MD = """\
---
schema_version: "1.0"
---

## Active Items

| ID | Title | Status |
|----|-------|--------|
| WOI-001 | Fix the bug | 🟡 open |
| WOI-002 | Write tests | 🟢 done |
"""

_SAMPLE_MD_UPDATED = """\
---
schema_version: "1.0"
---

## Active Items

| ID | Title | Status |
|----|-------|--------|
| WOI-001 | Fix the bug | 🔴 critical |
| WOI-003 | Deploy hotfix | 🟡 open |
"""


def _write_snapshot(artha_dir: Path, date_str: str, items: list[dict]) -> Path:
    snap_dir = artha_dir / "tmp" / "ado_snapshots"
    snap_dir.mkdir(parents=True, exist_ok=True)
    path = snap_dir / f"ado_snapshot_{date_str}.json"
    path.write_text(json.dumps({"snapshot_date": date_str, "items": items}))
    return path


# ---------------------------------------------------------------------------
# test_save_snapshot_creates_json
# ---------------------------------------------------------------------------

def test_save_snapshot_creates_json(tmp_path):
    (tmp_path / "state" / "work").mkdir(parents=True)
    (tmp_path / "state" / "work" / "work-open-items.md").write_text(_SAMPLE_MD, encoding="utf-8")

    result = save_snapshot(tmp_path)

    assert result.exists()
    assert result.suffix == ".json"
    data = json.loads(result.read_text())
    assert "items" in data
    assert any(item.get("ID") == "WOI-001" for item in data["items"])


# ---------------------------------------------------------------------------
# test_diff_detects_added_items
# ---------------------------------------------------------------------------

def test_diff_detects_added_items(tmp_path):
    prev = _write_snapshot(tmp_path, "20260101", [{"ID": "WOI-001", "Title": "Bug", "Status": "open"}])
    cur = _write_snapshot(tmp_path, "20260108", [
        {"ID": "WOI-001", "Title": "Bug", "Status": "open"},
        {"ID": "WOI-002", "Title": "New", "Status": "open"},
    ])

    result = diff_snapshots(cur, prev)

    assert len(result["added"]) == 1
    assert result["added"][0]["ID"] == "WOI-002"
    assert result["removed"] == []


# ---------------------------------------------------------------------------
# test_diff_detects_removed_items
# ---------------------------------------------------------------------------

def test_diff_detects_removed_items(tmp_path):
    prev = _write_snapshot(tmp_path, "20260101", [
        {"ID": "WOI-001", "Title": "Bug", "Status": "open"},
        {"ID": "WOI-002", "Title": "Old", "Status": "done"},
    ])
    cur = _write_snapshot(tmp_path, "20260108", [
        {"ID": "WOI-001", "Title": "Bug", "Status": "open"},
    ])

    result = diff_snapshots(cur, prev)

    assert result["added"] == []
    assert len(result["removed"]) == 1
    assert result["removed"][0]["ID"] == "WOI-002"


# ---------------------------------------------------------------------------
# test_diff_detects_status_changes
# ---------------------------------------------------------------------------

def test_diff_detects_status_changes(tmp_path):
    prev = _write_snapshot(tmp_path, "20260101", [{"ID": "WOI-001", "Title": "Bug", "Status": "open"}])
    cur = _write_snapshot(tmp_path, "20260108", [{"ID": "WOI-001", "Title": "Bug", "Status": "closed"}])

    result = diff_snapshots(cur, prev)

    assert result["added"] == []
    assert result["removed"] == []
    changed_statuses = [c for c in result["changed"] if c["field"] == "Status"]
    assert len(changed_statuses) == 1
    assert changed_statuses[0]["old"] == "open"
    assert changed_statuses[0]["new"] == "closed"


# ---------------------------------------------------------------------------
# test_diff_no_changes_returns_empty
# ---------------------------------------------------------------------------

def test_diff_no_changes_returns_empty(tmp_path):
    items = [{"ID": "WOI-001", "Title": "Bug", "Status": "open"}]
    prev = _write_snapshot(tmp_path, "20260101", items)
    cur = _write_snapshot(tmp_path, "20260108", items)

    result = diff_snapshots(cur, prev)

    assert result["added"] == []
    assert result["removed"] == []
    assert result["changed"] == []


# ---------------------------------------------------------------------------
# test_retention_deletes_old_snapshots
# ---------------------------------------------------------------------------

def test_retention_deletes_old_snapshots(tmp_path):
    # Create 10 old snapshots
    snap_dir = tmp_path / "tmp" / "ado_snapshots"
    snap_dir.mkdir(parents=True)
    for i in range(10):
        date_str = f"2026010{i:01d}" if i < 10 else f"202601{i}"
        snap = snap_dir / f"ado_snapshot_{date_str}.json"
        snap.write_text(json.dumps({"snapshot_date": date_str, "items": []}))

    (tmp_path / "state" / "work").mkdir(parents=True)
    (tmp_path / "state" / "work" / "work-open-items.md").write_text("", encoding="utf-8")

    save_snapshot(tmp_path)

    remaining = list(snap_dir.glob("ado_snapshot_*.json"))
    assert len(remaining) <= 8
