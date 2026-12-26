"""scripts/work/sweep.py — Multi-pass data collection for the reflection pipeline.

Four sweep passes:
  1. sweep_workiq()      — M365 Copilot broad sweep (Windows-only)
  2. sweep_state_diff()  — state file changes since last reflection
  3. sweep_calendar()    — calendar forward-look from work-calendar.md
  4. sweep_kusto()       — Kusto metrics delta (optional, skip on failure)

Platform capability: WorkIQ is Windows-only. On other platforms, sweep proceeds
with the remaining passes and notes "WorkIQ unavailable (platform)" in metadata.

"""
from __future__ import annotations

import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from work.helpers import _program_structure_filename

# ---------------------------------------------------------------------------
# Path constants
# ---------------------------------------------------------------------------

_SCRIPTS_DIR = Path(__file__).resolve().parent.parent
_REPO_ROOT = _SCRIPTS_DIR.parent
_WORK_STATE_DIR = _REPO_ROOT / "state" / "work"

# ---------------------------------------------------------------------------
# Platform capability registry (reflection-loop.md §11)
# ---------------------------------------------------------------------------

PLATFORM_CAPABILITIES: dict[str, dict[str, bool]] = {
    "win32": {
        "workiq": True,
        "kusto": True,
        "state_diff": True,
        "calendar": True,
        "project_scan": True,
    },
    "darwin": {
        "workiq": False,
        "kusto": True,
        "state_diff": True,
        "calendar": True,
        "project_scan": True,
    },
    "linux": {
        "workiq": False,
        "kusto": True,
        "state_diff": True,
        "calendar": True,
        "project_scan": True,
    },
}


def get_sweep_capabilities() -> dict[str, bool]:
    """Return available sweep passes for the current platform."""
    return PLATFORM_CAPABILITIES.get(sys.platform, PLATFORM_CAPABILITIES["linux"])


# ---------------------------------------------------------------------------
# Sweep result type
# ---------------------------------------------------------------------------

class SweepResult:
    """Aggregated result from all sweep passes."""

    def __init__(self) -> None:
        self.items: list[dict[str, Any]] = []
        self.pass_statuses: dict[str, str] = {
            "workiq": "skipped",
            "state_diff": "skipped",
            "calendar": "skipped",
            "kusto": "skipped",
        }
        self.errors: list[str] = []
        self.collected_at: str = datetime.now(timezone.utc).isoformat()

    def add_items(self, new_items: list[dict[str, Any]], source: str) -> None:
        for item in new_items:
            item.setdefault("source", source)
        self.items.extend(new_items)

    def mark_pass(self, name: str, status: str) -> None:
        self.pass_statuses[name] = status


# ---------------------------------------------------------------------------
# Pass 1: WorkIQ (M365 Copilot — Windows-only)
# ---------------------------------------------------------------------------

def sweep_workiq(
    time_window_days: int = 7,
) -> list[dict[str, Any]]:
    """Collect work items from M365 Copilot (WorkIQ).

    Returns a list of item dicts with keys: title, urgency, importance,
    visibility, source_ref. Returns empty list if WorkIQ is unavailable.

    NOTE: WorkIQ queries require an LLM agent context with access to the
    workiq-ask_work_iq MCP tool. When called from a standalone Python script,
    this function always returns [] — the caller marks status as
    "empty (requires llm context)" so audits correctly reflect the gap.

    In LLM agent context, the reflect protocol (config/reflect-protocol.md)
    mandates calling workiq-ask_work_iq directly before invoking the
    Python sweep pipeline.
    """
    caps = get_sweep_capabilities()
    if not caps.get("workiq"):
        return []

    # Cannot call MCP tools from script context.
    return []


# ---------------------------------------------------------------------------
# Pass 2: State diff — changes in state/work/ since last reflection
# ---------------------------------------------------------------------------

def sweep_state_diff(
    last_reflect_ts: datetime,
    state_dir: Path = _WORK_STATE_DIR,
) -> list[dict[str, Any]]:
    """Scan state/work/*.md files modified since last_reflect_ts.

    P6 guard: silently skips daily_accumulator.log if schema_version field
    is absent in its frontmatter. Logs a warning but does NOT raise.
    """
    items: list[dict[str, Any]] = []

    if not state_dir.exists():
        return items

    candidates = list(state_dir.glob("*.md")) + list(state_dir.glob("*.log"))
    for md_file in candidates:
        try:
            stat = md_file.stat()
            mtime = datetime.fromtimestamp(stat.st_mtime, tz=timezone.utc)
            if mtime <= last_reflect_ts:
                continue

            text = md_file.read_text(encoding="utf-8")

            # P6 guard: schema_version required for daily_accumulator.log
            if md_file.name == "daily_accumulator.log":
                if not _has_schema_version(text):
                    _log_sweep_skip(md_file.name, "schema_version absent in frontmatter")
                    continue

            # ── State-diff noise suppression (FW-19 v1.6) ──
            # State file modifications are DATA UPDATES, not work accomplishments.
            # The state_diff pass exists to detect meaningful CONTENT changes
            # (e.g., new decisions, new open items, goal progress) — not to log
            # that a file was touched.
            #
            # Strategy: Only surface state_diff items when the file contains
            # a meaningful content delta (new sections, new table rows, etc.).
            # Otherwise, suppress entirely — WorkIQ and the accomplishments
            # ledger are the real accomplishment sources.

            # Skip ALL state/work/*.md files from accomplishment list.
            # The state_diff pass contributes to sweep metadata (file freshness,
            # which passes ran) but does NOT produce accomplishment items.
            # Real accomplishments come from: WorkIQ, calendar, accomplishments ledger.
            continue

        except Exception:
            pass

    return items


def _has_schema_version(content: str) -> bool:
    """Return True if YAML frontmatter contains a 'schema_version' field."""
    if not content.startswith("---"):
        return False
    end = content.find("---", 3)
    if end < 0:
        return False
    frontmatter = content[3:end]
    return "schema_version" in frontmatter


def _log_sweep_skip(filename: str, reason: str) -> None:
    """Emit a structured skip log to stdout (parseable by audit pipeline)."""
    ts = datetime.now(timezone.utc).isoformat()
    print(f"[sweep:skip] {ts} file={filename} reason={reason!r}")


# ---------------------------------------------------------------------------
# Pass 3: Calendar look-ahead
# ---------------------------------------------------------------------------

def sweep_calendar(
    state_dir: Path = _WORK_STATE_DIR,
) -> list[dict[str, Any]]:
    """Extract upcoming meetings from work-calendar.md.

    Returns meeting items with urgency derived from meeting type/title.
    """
    items: list[dict[str, Any]] = []
    cal_path = state_dir / "work-calendar.md"

    if not cal_path.exists():
        return items

    try:
        text = cal_path.read_text(encoding="utf-8")
        # Extract ## section content as meeting signals
        in_section = False
        for line in text.split("\n"):
            if line.startswith("## "):
                in_section = True
                continue
            if in_section and line.strip().startswith("-"):
                title = line.strip().lstrip("- ").strip()
                if title:
                    items.append({
                        "title": title,
                        "source": "calendar",
                        "urgency": "medium",
                        "importance": "operational",
                        "visibility": "team",
                        "goal_alignment": "unaligned",
                    })
    except Exception:
        pass

    return items


# ---------------------------------------------------------------------------
# Pass 4: Kusto metrics delta (optional)
# ---------------------------------------------------------------------------

def sweep_kusto(
    state_dir: Path = _WORK_STATE_DIR,
) -> list[dict[str, Any]]:
    """Collect Kusto metrics delta from program structure state.

    Optional pass — skipped silently if state file is absent or stale.
    The actual Kusto MCP calls happen in the orchestrator.
    """
    caps = get_sweep_capabilities()
    if not caps.get("kusto"):
        return []

    if not (state_dir / _program_structure_filename()).exists():
        return []

    return []  # Kusto items populated by orchestrator via MCP tools


# ---------------------------------------------------------------------------
# Full sweep orchestration
# ---------------------------------------------------------------------------

def run_full_sweep(
    last_reflect_ts: datetime,
    state_dir: Path = _WORK_STATE_DIR,
) -> SweepResult:
    """Run all available sweep passes and return aggregated SweepResult."""
    result = SweepResult()
    caps = get_sweep_capabilities()

    # Pass 1: WorkIQ
    if caps.get("workiq"):
        try:
            items = sweep_workiq()
            result.add_items(items, "workiq")
            # Empty list = script context (no LLM/MCP tools). Not "ok".
            result.mark_pass("workiq", "ok" if items else "empty (requires llm context)")
        except Exception as exc:
            result.mark_pass("workiq", f"error: {exc}")
            result.errors.append(f"workiq: {exc}")
    else:
        result.mark_pass("workiq", "unavailable (platform)")

    # Pass 2: State diff
    if caps.get("state_diff"):
        try:
            items = sweep_state_diff(last_reflect_ts, state_dir)
            result.add_items(items, "state_diff")
            result.mark_pass("state_diff", "ok")
        except Exception as exc:
            result.mark_pass("state_diff", f"error: {exc}")
            result.errors.append(f"state_diff: {exc}")

    # Pass 3: Calendar
    if caps.get("calendar"):
        try:
            items = sweep_calendar(state_dir)
            result.add_items(items, "calendar")
            result.mark_pass("calendar", "ok")
        except Exception as exc:
            result.mark_pass("calendar", f"error: {exc}")
            result.errors.append(f"calendar: {exc}")

    # Pass 4: Kusto (optional)
    if caps.get("kusto"):
        try:
            items = sweep_kusto(state_dir)
            result.add_items(items, "kusto")
            result.mark_pass("kusto", "ok")
        except Exception as exc:
            result.mark_pass("kusto", f"error: {exc}")
            result.errors.append(f"kusto: {exc}")

    return result
