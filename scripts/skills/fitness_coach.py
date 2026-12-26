"""scripts/skills/fitness_coach.py — Fitness Coach Skill (P6.3)

Reads the local workout log and the Goals frontmatter.

Goal metrics and display labels come from the user’s Goals or local settings.
If no activity goal is configured or recognized, the acknowledgement omits progress.

"""

from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import Any

from skills.base_skill import BaseSkill
from lib.private_overrides import private_override  # type: ignore[import]

# ── Paths ─────────────────────────────────────────────────────────────────────

_ARTHA_DIR = Path(__file__).resolve().parents[2]
_WORKOUTS_FILE = Path.home() / ".artha-local" / "workouts.jsonl"


# ── Goal reader ───────────────────────────────────────────────────────────────


def _read_goal_fields(artha_dir: Path = _ARTHA_DIR) -> list[dict[str, Any]]:
    """Resolve configured metrics, or active Goals explicitly tagged as fitness."""
    goal_file = artha_dir / "state" / "goals.md"
    if not goal_file.is_file():
        return []
    config_dir = str(artha_dir / "config")
    try:
        from goals_writer import _split_frontmatter

        fm, _ = _split_frontmatter(goal_file.read_text(encoding="utf-8"))
        goals = {goal.get("id"): goal for goal in fm.get("goals", []) if isinstance(goal, dict)}
        settings = private_override("fitness_goal_metrics", [], config_dir)
        selected = [entry for entry in settings if isinstance(entry, dict) and isinstance(entry.get("id"), str)] if isinstance(settings, list) else []
        if not selected:
            selected = [
                {"id": goal_id} for goal_id, goal in goals.items()
                if goal.get("status", "active") in {"active", "on_track", "at_risk"}
                and (goal.get("domain") == "fitness" or "fitness" in (goal.get("tags") or []))
            ]
        entries = []
        for setting in selected:
            goal = goals.get(setting["id"])
            if goal is None:
                continue
            metric = goal.get("metric") or {}
            entries.append({
                **setting,
                "current": metric.get("current", goal.get("current_value")),
                "target": metric.get("target", goal.get("target_value")),
                "unit": setting.get("unit", metric.get("unit", goal.get("unit", ""))),
                "label": setting.get("label", goal.get("title") or "Activity"),
                "deadline": goal.get("deadline"),
            })
        return entries
    except (OSError, ValueError, TypeError, AttributeError) as exc:
        print(f"[fitness_coach] goal lookup failed: {exc}", file=sys.stderr)
        return []


# ── Skill class ───────────────────────────────────────────────────────────────


class FitnessCoachSkill(BaseSkill):
    """Summarise recent workout log and fitness goal progress."""

    def __init__(self, artha_dir: Path | None = None) -> None:
        super().__init__(name="fitness_coach", priority="P1")
        self.artha_dir = artha_dir or _ARTHA_DIR

    @property
    def compare_fields(self) -> list[str]:
        return ["workout_count", "goals", "g001_current", "g002_current"]

    # ── BaseSkill interface ───────────────────────────────────────────────

    def pull(self) -> dict[str, Any]:
        """Load workouts.jsonl and goal fields."""
        workouts: list[dict] = []
        if _WORKOUTS_FILE.exists():
            for line in _WORKOUTS_FILE.read_text(encoding="utf-8").splitlines():
                line = line.strip()
                if not line:
                    continue
                try:
                    workouts.append(json.loads(line))
                except json.JSONDecodeError:
                    pass

        goal_fields = _read_goal_fields(self.artha_dir)
        return {"workouts": workouts, "goal_fields": goal_fields}

    def parse(self, raw_data: dict[str, Any]) -> dict[str, Any]:
        """Compute summary stats."""
        workouts: list[dict] = raw_data["workouts"]
        goals = raw_data["goal_fields"]
        result = {"workout_count": len(workouts), "goals": goals}
        for goal in goals:
            slot = goal.get("slot")
            if slot in {"g001", "g002"}:
                result[f"{slot}_current"] = goal["current"]
                if slot == "g001":
                    result[f"{slot}_target"] = goal["target"]
        return result

    def to_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "priority": self.priority,
            "workouts_file": str(_WORKOUTS_FILE),
            "goals_file": str(self.artha_dir / "state" / "goals.md"),
        }

    # ── Public helper ─────────────────────────────────────────────────────

    def goal_progress_line(self) -> str | None:
        """Format available fitness progress for a workout acknowledgement."""
        config_dir = str(self.artha_dir / "config")
        unit_system = private_override("units", None, config_dir)
        title = private_override("fitness_goal_name", None, config_dir)
        deadline = private_override("fitness_goal_deadline", None, config_dir)
        parts = []
        for goal in _read_goal_fields(self.artha_dir):
            try:
                conversions = goal.get("units") or {}
                conversion = conversions.get(unit_system, {})
                factor = conversion.get("factor", goal.get("factor", 1))
                template = conversion.get("format", goal.get("metric"))
                current = float(goal["current"]) * factor
                unit = conversion.get("unit", goal.get("unit") or "")
                if template:
                    value = int(current) if "{current:d}" in template else current
                    progress = template.format(current=value, unit=unit).strip()
                else:
                    target = goal.get("target")
                    progress = f"{current:g}" if target in (None, "") else f"{current:g}/{float(target) * factor:g}"
                    progress = f"{goal['label']}: {progress} {unit}".rstrip()
                parts.append(progress)
                deadline = deadline or goal.get("deadline")
            except (ValueError, TypeError, AttributeError, KeyError, OverflowError):
                continue
        if not parts:
            return None
        suffix = f" (goal: {deadline})" if deadline else ""
        return f"{title or 'Fitness progress'}: {', '.join(parts)}{suffix}"


# ── Factory ───────────────────────────────────────────────────────────────────


def get_skill(artha_dir: Path | None = None) -> FitnessCoachSkill:
    """Factory function — entry point for skill_runner.py."""
    return FitnessCoachSkill(artha_dir=artha_dir)
