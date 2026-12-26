"""scripts/work/ado_snapshot.py — Weekly ADO/work-item snapshot + diff.

Reads ``state/work/work-open-items.md``, serializes work items to JSON,
and computes a diff against the previous weekly snapshot.

Retention: last 8 weekly snapshots in ``tmp/ado_snapshots/``.

"""
from __future__ import annotations

import json
import re
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

_SNAPSHOT_DIR = Path("tmp") / "ado_snapshots"
_OPEN_ITEMS_PATH = Path("state") / "work" / "work-open-items.md"
_RETENTION_COUNT = 8

# Matches a markdown table row: | cell | cell | ...
_TABLE_ROW_RE = re.compile(r"^\|(.+)\|$")
# Matches a separator row: | --- | --- |
_SEP_ROW_RE = re.compile(r"^\|[\s\-|]+\|$")


# ---------------------------------------------------------------------------
# Internal helpers
# ---------------------------------------------------------------------------

def _parse_open_items(md_text: str) -> list[dict[str, str]]:
    """Extract work-item rows from all markdown tables in *md_text*."""
    items: list[dict[str, str]] = []
    headers: list[str] = []
    in_table = False

    for line in md_text.splitlines():
        line = line.strip()
        if not line.startswith("|"):
            in_table = False
            headers = []
            continue

        if _SEP_ROW_RE.match(line):
            continue  # skip separator rows

        cells = [c.strip() for c in line.strip("|").split("|")]

        # Detect header row: first column is "ID" (or contains "ID")
        if not in_table and cells and cells[0].strip() in ("ID", "id"):
            headers = cells
            in_table = True
            continue

        if in_table and headers:
            if len(cells) >= len(headers):
                row = {headers[i]: cells[i] for i in range(len(headers))}
                if row.get("ID", "").strip():
                    items.append(row)

    return items


def _snapshot_path(artha_dir: Path, date_str: str) -> Path:
    return artha_dir / _SNAPSHOT_DIR / f"ado_snapshot_{date_str}.json"


def _all_snapshots(artha_dir: Path) -> list[Path]:
    """Return all snapshot files, sorted oldest-first."""
    d = artha_dir / _SNAPSHOT_DIR
    if not d.exists():
        return []
    files = sorted(d.glob("ado_snapshot_*.json"))
    return files


# ---------------------------------------------------------------------------
# Public API
# ---------------------------------------------------------------------------

def save_snapshot(artha_dir: Path) -> Path:
    """Read work-open-items.md, serialize to ``tmp/ado_snapshots/ado_snapshot_{date}.json``.

    Also prunes old snapshots so only the last ``_RETENTION_COUNT`` are kept.

    Args:
        artha_dir: Artha project root.

    Returns:
        Path to the written snapshot file.
    """
    md_path = artha_dir / _OPEN_ITEMS_PATH
    md_text = md_path.read_text(encoding="utf-8") if md_path.exists() else ""
    items = _parse_open_items(md_text)

    date_str = datetime.now(timezone.utc).strftime("%Y%m%d")
    out_path = _snapshot_path(artha_dir, date_str)
    out_path.parent.mkdir(parents=True, exist_ok=True)

    payload: dict[str, Any] = {
        "snapshot_date": date_str,
        "captured_at": datetime.now(timezone.utc).isoformat(),
        "items": items,
    }
    out_path.write_text(json.dumps(payload, indent=2, ensure_ascii=False), encoding="utf-8")

    # Retention: delete oldest beyond limit
    all_snaps = _all_snapshots(artha_dir)
    for old in all_snaps[:-_RETENTION_COUNT]:
        old.unlink(missing_ok=True)

    return out_path


def diff_snapshots(current: Path, previous: Path) -> dict[str, Any]:
    """Return a diff dict between two snapshot files.

    Args:
        current: Path to the newer snapshot JSON.
        previous: Path to the older snapshot JSON.

    Returns:
        ``{"added": [...], "removed": [...], "changed": [{"id", "field", "old", "new"}, ...]}``
    """
    def _load(p: Path) -> dict[str, list[dict[str, str]]]:
        if not p.exists():
            return {"items": []}
        return json.loads(p.read_text(encoding="utf-8"))

    cur_data = _load(current)
    prev_data = _load(previous)

    cur_items = {item["ID"]: item for item in cur_data.get("items", []) if item.get("ID")}
    prev_items = {item["ID"]: item for item in prev_data.get("items", []) if item.get("ID")}

    added = [cur_items[k] for k in cur_items if k not in prev_items]
    removed = [prev_items[k] for k in prev_items if k not in cur_items]
    changed: list[dict[str, str]] = []

    for item_id in set(cur_items) & set(prev_items):
        cur = cur_items[item_id]
        prev = prev_items[item_id]
        for field in set(cur) | set(prev):
            old_val = prev.get(field, "")
            new_val = cur.get(field, "")
            if old_val != new_val:
                changed.append({"id": item_id, "field": field, "old": old_val, "new": new_val})

    return {"added": added, "removed": removed, "changed": changed}


def find_previous_snapshot(artha_dir: Path) -> Path | None:
    """Find the most recent snapshot older than today's.

    Args:
        artha_dir: Artha project root.

    Returns:
        Path to the previous snapshot, or None if none exists.
    """
    today_str = datetime.now(timezone.utc).strftime("%Y%m%d")
    all_snaps = _all_snapshots(artha_dir)

    # Walk backwards: find the most recent that isn't today's snapshot
    for snap in reversed(all_snaps):
        if today_str not in snap.name:
            return snap

    return None
