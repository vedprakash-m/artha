"""scripts/work/reflect_reader.py — Typed facade over reflection storage.

Public interface:
  ReflectReader.get_current_reflection()  → Optional[ReflectionSnapshot]
  ReflectReader.get_weekly_history()      → list[ReflectionSummary]
  ReflectReader.get_goal_trend()          → GoalTrendData

Callers MUST use only these public methods. Internal storage layout
(Tier 1/2 markdown → Phase 3 SQLite index) is an implementation detail.

Stability contract: These three method signatures and their dataclass return
types are FROZEN as of Sprint 2. Any breaking change requires a version bump
and the 30-day deprecation notice.
"""
from __future__ import annotations

import logging
import re
from dataclasses import dataclass
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Optional

log = logging.getLogger("artha.reflect_reader")

_SCRIPTS_DIR = Path(__file__).resolve().parent.parent
_REPO_ROOT = _SCRIPTS_DIR.parent
_DEFAULT_STATE_DIR = _REPO_ROOT / "state" / "work"


# ---------------------------------------------------------------------------
# Public dataclasses (frozen — §3.6 stability contract)
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class ReflectionSnapshot:
    """Current in-progress reflection state (Tier 1)."""
    as_of: date
    period_label: str            # e.g. "Week of YYYY-W14"
    focus_score: Optional[float]   # 0.0–1.0, None if not yet scored
    boundary_score: Optional[float]
    raw_markdown: str


@dataclass(frozen=True)
class ReflectionSummary:
    """One row of historical weekly data (one Tier 2 weekly artifact)."""
    week: str                    # ISO format: "YYYY-W14"
    focus_score: Optional[float]
    boundary_score: Optional[float]
    headline: str


@dataclass(frozen=True)
class GoalTrendData:
    """Score trend for a specific goal across N weeks (oldest first)."""
    goal_id: str
    weeks: list[str]             # ISO weeks, oldest first
    scores: list[Optional[float]]


# ---------------------------------------------------------------------------
# ReflectReader — typed facade (§3.6)
# ---------------------------------------------------------------------------

class ReflectReader:
    """Typed facade over reflection storage. Phase 3: will delegate to SQLite.

    Construct with the state_dir path (defaults to state/work/).
    All methods are safe to call when files are absent — they return None
    or empty lists rather than raising.
    """

    def __init__(self, state_dir: Path = _DEFAULT_STATE_DIR) -> None:
        self._dir = state_dir

    # ------------------------------------------------------------------
    # Public interface (FROZEN — §3.6 stability contract)
    # ------------------------------------------------------------------

    def get_current_reflection(
        self, index_db_path: Path | None = None
    ) -> Optional[ReflectionSnapshot]:
        """Return the live Tier 1 snapshot, or None if not yet generated.

        Args:
            index_db_path: Reserved for Phase 3 SQLite migration. Silently
                ignored in Sprint 2; do not rely on this parameter.
        """
        current_path = self._dir / "reflect-current.md"
        if not current_path.exists():
            return None
        try:
            raw = current_path.read_text(encoding="utf-8")
            return self._parse_current(raw)
        except Exception as exc:
            log.warning("Failed to parse reflect-current.md: %s", exc)
            return None

    def get_weekly_history(
        self, last_n: int = 12, index_db_path: Path | None = None
    ) -> list[ReflectionSummary]:
        """Return up to last_n weekly summaries, newest first.

        Reads from state/work/reflections/weekly/*.md (Tier 2 artifacts).
        Returns an empty list if the directory is absent or no files match.

        Args:
            last_n: Maximum number of summaries to return.
            index_db_path: Reserved for Phase 3 SQLite migration. Silently
                ignored in Sprint 2; do not rely on this parameter.
        """
        reflections_dir = self._dir / "reflections" / "weekly"
        if not reflections_dir.exists():
            return []
        try:
            files = sorted(reflections_dir.glob("*.md"), reverse=True)[:last_n]
            summaries = []
            for f in files:
                try:
                    raw = f.read_text(encoding="utf-8")
                    summaries.append(self._parse_summary(raw, f.stem))
                except Exception as exc:
                    log.warning("Failed to parse %s: %s", f.name, exc)
            return summaries
        except Exception as exc:
            log.warning("Failed to read weekly history: %s", exc)
            return []

    def get_goal_trend(
        self, goal_id: str, last_n: int = 8, index_db_path: Path | None = None
    ) -> GoalTrendData:
        """Return score trend for one goal across up to last_n weeks.

        Returns an empty GoalTrendData (all None scores) for goals not
        yet tracked in the reflection history.

        Args:
            goal_id: Goal identifier string (must match keys in Tier 2 frontmatter).
            last_n: Maximum number of weekly snapshots to scan.
            index_db_path: Reserved for Phase 3 SQLite migration. Silently
                ignored in Sprint 2; do not rely on this parameter.
        """
        summaries = self.get_weekly_history(last_n)
        weeks = [s.week for s in summaries]
        scores = [self._extract_goal_score(s, goal_id) for s in summaries]
        return GoalTrendData(goal_id=goal_id, weeks=weeks, scores=scores)

    # ------------------------------------------------------------------
    # Presentation-layer helpers (not part of frozen 3-method API)
    # These will also delegate to SQLite in Phase 3.
    # ------------------------------------------------------------------

    def get_current_frontmatter(self) -> dict:
        """Return raw YAML frontmatter dict from reflect-current.md.

        Unlike get_current_reflection(), this returns the untyped dict so
        presentation templates can access fields not in the dataclass schema
        (e.g. carry_forward_count, last_daily_close).

        Returns an empty dict when reflect-current.md is absent or unparseable.
        """
        current_path = self._dir / "reflect-current.md"
        if not current_path.exists():
            return {}
        try:
            raw = current_path.read_text(encoding="utf-8")
            return _parse_frontmatter(raw)
        except Exception as exc:
            log.warning("Failed to read current frontmatter: %s", exc)
            return {}

    def get_artifact_content(self, horizon: str) -> Optional[dict]:
        """Return frontmatter dict + '_body' of the latest Tier 2 artifact.

        Reads reflections/{horizon}/*.md sorted newest-first.  The returned
        dict contains all YAML frontmatter keys plus a '_body' key with the
        unparsed Markdown body text.

        Returns None when no artifact exists for the given horizon.
        """
        artifact_dir = self._dir / "reflections" / horizon
        if not artifact_dir.exists():
            return None
        candidates = sorted(artifact_dir.glob("*.md"), reverse=True)
        if not candidates:
            return None
        try:
            raw = candidates[0].read_text(encoding="utf-8")
            fm = _parse_frontmatter(raw)
            if raw.startswith("---"):
                parts = raw.split("---", 2)
                fm["_body"] = parts[2].strip() if len(parts) >= 3 else ""
            else:
                fm["_body"] = raw.strip()
            return fm
        except Exception as exc:
            log.warning("Failed to read artifact %s: %s", horizon, exc)
            return None

    # ------------------------------------------------------------------
    # Private parsing helpers (implementation detail — not part of API)
    # ------------------------------------------------------------------

    def get_snapshot_diff_summary(self) -> str:
        """Return a one-line diff summary for the work briefing header (S-07).

        Compares the current ADO snapshot against the previous one.
        Returns an empty string when no prior snapshot is available or on error.
        """
        try:
            from work.ado_snapshot import save_snapshot, diff_snapshots, find_previous_snapshot  # noqa: PLC0415
            repo_root = self._dir.parent.parent
            current = save_snapshot(repo_root)
            previous = find_previous_snapshot(repo_root)
            if previous is None or current == previous:
                return ""
            diff = diff_snapshots(current, previous)
            added = len(diff.get("added", []))
            removed = len(diff.get("removed", []))
            changed = len(diff.get("changed", []))
            if added == 0 and removed == 0 and changed == 0:
                return ""
            return f"Changes since last week: +{added} items, -{removed} closed, {changed} status changes."
        except Exception:
            return ""

    # ------------------------------------------------------------------
    # Private parsing helpers (implementation detail — not part of API)
    # ------------------------------------------------------------------

    def _parse_current(self, raw: str) -> ReflectionSnapshot:
        """Parse reflect-current.md into a ReflectionSnapshot."""
        fm = _parse_frontmatter(raw)
        now = datetime.now(timezone.utc).date()

        # as_of: prefer last_daily_close, fall back to today
        as_of = now
        for key in ("last_daily_close", "last_weekly_close"):
            ts = fm.get(key)
            if ts:
                try:
                    s = str(ts).replace("Z", "+00:00")
                    as_of = datetime.fromisoformat(s).date()
                    break
                except Exception:
                    pass

        # period_label: prefer current_week
        current_week = fm.get("current_week", "")
        if current_week:
            period_label = f"Week of {current_week}"
        else:
            y, w, _ = datetime.now(timezone.utc).isocalendar()
            period_label = f"Week of {y}-W{w:02d}"

        # focus_score and boundary_score: extracted from YAML if present (Phase 2)
        focus_score: Optional[float] = _safe_float(fm.get("focus_score"))
        boundary_score: Optional[float] = _safe_float(fm.get("boundary_score"))

        return ReflectionSnapshot(
            as_of=as_of,
            period_label=period_label,
            focus_score=focus_score,
            boundary_score=boundary_score,
            raw_markdown=raw,
        )

    def _parse_summary(self, raw: str, stem: str) -> ReflectionSummary:
        """Parse a weekly Tier 2 artifact into a ReflectionSummary.

        stem: filename without extension, e.g. "weekly-YYYY-W14"
        """
        fm = _parse_frontmatter(raw)

        # Extract week from frontmatter "period" field or from stem
        week = str(fm.get("period", ""))
        if not week:
            # Parse from stem: "weekly-YYYY-W14" or "YYYY-W14"
            m = re.search(r"(\d{4}-W\d{2})", stem)
            week = m.group(1) if m else stem

        focus_score: Optional[float] = _safe_float(fm.get("focus_score"))
        boundary_score: Optional[float] = _safe_float(fm.get("boundary_score"))

        # Build headline from impact_summary or accomplishment_count
        impact = str(fm.get("impact_summary", ""))
        acc = fm.get("accomplishment_count", "?")
        if impact:
            headline = f"{acc} accomplishments — {impact}"
        else:
            headline = f"{acc} accomplishments"

        return ReflectionSummary(
            week=week,
            focus_score=focus_score,
            boundary_score=boundary_score,
            headline=headline,
        )

    def _extract_goal_score(
        self, s: ReflectionSummary, goal_id: str
    ) -> Optional[float]:
        """Extract goal-specific score from a ReflectionSummary.

        In Phase 1, goal scores are not yet embedded in Tier 2 artifacts.
        Returns None until Phase 2 tracking is wired in.

        Designed to be extended: implementations may parse `s.headline`
        or read the underlying artifact YAML for per-goal aligned_score.
        """
        # Phase 1 stub — returns None for all goals
        # Phase 2: parse artifact frontmatter's goal_scores dict
        return None


# ---------------------------------------------------------------------------
# Internal YAML frontmatter parser (no external dependencies)
# ---------------------------------------------------------------------------

def _parse_frontmatter(text: str) -> dict:
    """Parse YAML frontmatter from a markdown file. Returns {} on failure."""
    if not text.startswith("---"):
        return {}
    try:
        import yaml
        parts = text.split("---", 2)
        if len(parts) < 3:
            return {}
        return yaml.safe_load(parts[1]) or {}
    except Exception:
        return {}


def _safe_float(val: object) -> Optional[float]:
    """Convert to float, return None on failure."""
    if val is None:
        return None
    try:
        return float(val)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return None
