"""A short reading copy of a Catch-up's evidence, so that a chat does not have to read every record."""
from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any

BODY = 450
NEWS = 25
_MAIL = re.compile(r"email|gmail|mail")
_NEWS = {"rss_feed", "api_discovery"}
_ALERTS = ("binary_sensor.", "lock.", "alarm_control_panel.", "siren.", "cover.")
_CLOSED = {"done", "closed", "expired", "not_proceeding", "cancelled"}


def _flat(value: Any, limit: int) -> str:
    text = " ".join(str(value or "").split())
    return text if len(text) <= limit else text[:limit].rstrip() + " [cut]"


def _record(line: int, record: dict, limit: int) -> str:
    title = record.get("subject") or record.get("summary") or record.get("id")
    parts = [f"- L{line}", _flat(record.get("date_iso") or record.get("start"), 25), _flat(record.get("from"), 60),
             _flat(title, 160)]
    if record.get("end"):
        parts.append(f"until {_flat(record['end'], 25)}")
    for key in ("location", "status", "importance"):
        if record.get(key) and record[key] != "normal":
            parts.append(f"{key}: {_flat(record[key], 80)}")
    body = record.get("body") or record.get("description") or record.get("snippet")
    text = " | ".join(part for part in parts if part)
    return text + (f"\n  {_flat(body, limit)}" if body and body != title else "")


def _open_items(root: Path) -> list[str]:
    from planning_signals import _parse_open_item_blocks
    path = root / "state" / "open_items.md"
    if not path.is_file():
        return ["- none"]
    rows = [item for item in _parse_open_item_blocks(path.read_text(encoding="utf-8"))
            if str(item.get("status", "open")).lower() not in _CLOSED]
    numbers = [int(n) for n in re.findall(r"\bOI-(\d+)\b", path.read_text(encoding="utf-8"))]
    return [f"Next free number: OI-{max(numbers, default=0) + 1:03d}"] + [
        f"- {item.get('id')} | {item.get('priority')} | due {item.get('deadline') or 'none'} | "
        f"{item.get('source_domain')} | {_flat(item.get('description'), 300)}" for item in rows
    ]


def build(evidence: Path, root: Path) -> str:
    """Every source is named with its count; what is left out is said, never hidden."""
    groups: dict[str, list[tuple[int, dict]]] = {}
    with evidence.open(encoding="utf-8") as stream:
        for number, line in enumerate(stream, 1):
            try:
                record = json.loads(line)
            except ValueError:
                record = {"source": "unreadable", "subject": "unreadable record"}
            if isinstance(record, dict):
                groups.setdefault(str(record.get("source") or "unknown"), []).append((number, record))
    out = ["# Catch-up digest", "",
           "Each entry starts with its line number in evidence.jsonl. To read one in full, view only that line.",
           "[cut] marks shortened text: never state a detail from it that the full line does not confirm.", "",
           "## Open Items that are not closed", *_open_items(root)]
    order = sorted(groups, key=lambda name: (name in _NEWS or name == "homeassistant", not _MAIL.search(name), name))
    listed = sum(len(rows) for name, rows in groups.items() if name not in _NEWS and name != "homeassistant")
    limit = max(120, min(BODY, 60_000 // max(listed, 1)))  # many mails: shorter entries, never fewer
    for name in order:
        rows = sorted(groups[name], key=lambda row: str(row[1].get("date_iso") or row[1].get("start") or ""), reverse=True)
        total = len(rows)
        if name in _NEWS:
            shown = [f"- L{line} | {_flat(row.get('subject'), 160)}" for line, row in rows[:NEWS]]
        elif name == "homeassistant":
            rows = [row for row in rows if str(row[1].get("entity_id")).startswith(_ALERTS)]
            shown = [f"- L{line} | {_flat(row.get('entity_id'), 80)}: {_flat(row.get('state'), 40)}" for line, row in rows]
        else:
            shown = [_record(line, row, limit) for line, row in rows]
        rest = total - len(shown)
        out += ["", f"## {name}: {total} records" + (f", {rest} not listed here" if rest else ""), *shown]
    return "\n".join(out) + "\n"
