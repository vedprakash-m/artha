"""scripts/work/career.py — Work OS career evidence, review cycle, promo, absence recovery.

Extracted from work_reader.py (TD-2 decomposition, Phase 3).
Contains: cmd_return, cmd_review_cycle, cmd_review_cycle_prep, cmd_promo_case, cmd_journey.

"""
from __future__ import annotations

import logging
import re
import sys
from datetime import datetime, timezone, timedelta
from pathlib import Path
from typing import Optional

from lib.private_overrides import private_override

_SCRIPTS_DIR = Path(__file__).resolve().parent.parent
_REPO_ROOT = _SCRIPTS_DIR.parent
_WORK_STATE_DIR = _REPO_ROOT / "state" / "work"

_DEFAULT_STALENESS_HOURS = 18
_BORDER = "━" * 42

log = logging.getLogger("artha.work_reader")

from work.helpers import (  # noqa: E402
    _read_frontmatter, _read_body, _extract_section, _freshness_footer,
    _load_profile, _evidence_matches_goal,
)
from work.briefing import _build_influence_map  # noqa: E402


def _reflections_note() -> list[str]:
    """Names the archive of rebuilt reflections, so review evidence covers the whole period."""
    if not (_WORK_STATE_DIR / "work-reflections-archive.md").exists():
        return []
    return ["", "Results by quarter, month and week: state/work/work-reflections-archive.md "
                "(read the quarterly reviews first; keep every \"unverified\" and Weak mark)."]


def cmd_return(window: str = "1d") -> str:
    """Absence recovery (§2.2). Shows what changed, what's waiting."""
    days = 1
    try:
        w = window.lower().strip()
        if w.endswith("d"):
            days = int(w[:-1])
        elif w.endswith("w"):
            days = int(w[:-1]) * 7
        elif w.endswith("h"):
            days = max(1, int(w[:-1]) // 24)
        else:
            days = int(w)
    except ValueError:
        days = 1

    cal_body = _read_body(_WORK_STATE_DIR / "work-calendar.md")
    comms_body = _read_body(_WORK_STATE_DIR / "work-comms.md")
    proj_body = _read_body(_WORK_STATE_DIR / "work-projects.md")
    comms_fm = _read_frontmatter(_WORK_STATE_DIR / "work-comms.md")
    cal_fm = _read_frontmatter(_WORK_STATE_DIR / "work-calendar.md")

    lines = []
    lines.append(_BORDER)
    lines.append(f"WORK RETURN ({window.upper()})")
    lines.append(_BORDER)
    lines.append(f"_Coverage: last {days} day{'s' if days != 1 else ''} while away_")
    lines.append("")

    lines.append("WHAT CHANGED:")
    lines.append(f"  Calendar: {int(cal_fm.get('meetings_today') or 0)} meetings today (see /work prep for details)")
    active_projs = [l.strip() for l in proj_body.split("\n") if l.startswith("## ") and "Status: active" not in l][:3]
    if active_projs:
        lines.append(f"  Projects: {', '.join(p.strip('# ') for p in active_projs)} — check for new blockers")
    else:
        lines.append("  Projects: run /work sprint for current sprint status")
    lines.append("")

    action_req = int(comms_fm.get("action_required_count") or 0)
    lines.append("WAITING FOR YOU:")
    if action_req:
        oldest = comms_fm.get("oldest_action_required_age_hours")
        oldest_str = f" (oldest: {int(oldest or 0)}h old)" if oldest else ""
        lines.append(f"  {action_req} comms need response{oldest_str}")
        action_section = _extract_section(comms_body, "Action Required")
        for l in action_section.split("\n")[1:5]:
            if l.strip() and l.startswith("|"):
                lines.append(f"  {l}")
    else:
        lines.append("  No pending comms — inbox clear")

    blocked = 0
    for l in proj_body.split("\n"):
        if "blocked" in l.lower() and l.strip() and not l.startswith("#"):
            lines.append(f"  ⚠ {l.strip()}")
            blocked += 1
    if not blocked:
        lines.append("  No blocked sprint items detected")

    lines.append("")

    lines.append("RESPOND FIRST:")
    action_section = _extract_section(comms_body, "Action Required")
    resp_items = [l for l in action_section.split("\n") if l.strip() and l.startswith("|")][:3]
    if resp_items:
        for item in resp_items:
            lines.append(f"  {item}")
    else:
        lines.append("  No urgent response items found")

    lines.append("")

    lines.append("TODAY'S CONTEXT RECOVERY:")
    today_section = _extract_section(cal_body, "Today")
    today_meetings = [l for l in today_section.split("\n") if l.strip() and l.startswith("|")][:5]
    if today_meetings:
        lines.append(f"  {len(today_meetings)} meetings today — run /work prep for readiness cards")
    else:
        lines.append("  No meetings today loaded — run /work refresh")

    lines.append(_freshness_footer(["work-calendar", "work-comms", "work-projects"]))
    return "\n".join(lines)


def cmd_review_cycle() -> str:
    """Review-cycle evidence assembly (§7.6)."""
    career_body = _read_body(_WORK_STATE_DIR / "work-career.md")
    proj_body = _read_body(_WORK_STATE_DIR / "work-projects.md")
    perf_fm = _read_frontmatter(_WORK_STATE_DIR / "work-performance.md")
    perf_body = _read_body(_WORK_STATE_DIR / "work-performance.md")

    profile = _load_profile()
    work_profile = profile.get("work", {})
    review_name = private_override("work_review_name", "")
    review_profile = work_profile.get("review_cycle")
    if review_profile is None and review_name:
        review_profile = work_profile.get(review_name.casefold())
    goals = (review_profile or {}).get("goals", [])
    review = review_name or "Review"

    lines = []
    lines.append(_BORDER)
    lines.append(f"WORK {review.upper()} — EVIDENCE")
    lines.append(_BORDER)

    if not goals:
        lines.append(f"No {review} goals configured.")
        lines.append("Run /work bootstrap to set up your goals.")
    else:
        for goal in goals:
            goal_record = goal if isinstance(goal, dict) else {"id": str(goal)}
            title = goal_record.get("title", "Goal")
            status = goal_record.get("status", "in_progress")
            lines.append(f"\n{title}:")

            evidence = []
            for line in career_body.split("\n"):
                if (
                    _evidence_matches_goal(goal_record, line)
                    and line.strip()
                    and not line.startswith("#")
                ):
                    evidence.append(line.strip("- ").strip())
            for line in proj_body.split("\n"):
                if (
                    _evidence_matches_goal(goal_record, line)
                    and "completed" in line.lower()
                ):
                    evidence.append(line.strip("- ").strip())

            if evidence:
                lines.append(f"  Strength: {'moderate' if len(evidence) >= 3 else 'weak'}")
                lines.append("  Evidence:")
                for ev in evidence[:4]:
                    lines.append(f"    - {ev[:80]}")
            else:
                lines.append("  Strength: weak — no matching evidence found")
                lines.append("  Evidence: [none yet — run /work refresh to collect]")
            lines.append(f"  Status: {status}")

    lines.append("")
    lines.append("Active work (cross-reference with goals above):")
    active_lines = [l for l in proj_body.split("\n") if "active" in l.lower() and l.strip() and l.startswith("## ")]
    for al in active_lines[:4]:
        lines.append(f"  {al.strip('# ')}")

    pivot_section = _extract_section(perf_body, "Manager 1:1")
    if pivot_section and len(pivot_section) > 20:
        lines.append("")
        lines.append("Manager 1:1 pivots (recent):")
        for pl in pivot_section.split("\n")[:5]:
            if pl.strip():
                lines.append(f"  {pl}")

    lines += _reflections_note()
    lines.append(_freshness_footer(["work-career", "work-projects", "work-performance"]))
    return "\n".join(lines)


def cmd_review_cycle_prep(mode: str = "") -> str:
    """Review cycle preparation — goals, evidence, Manager 1:1 pivot log (§7.6).

    Delegates to NarrativeEngine.generate_review_summary() for standard mode
    and NarrativeEngine.generate_calibration_brief() for --calibration mode.
    """
    _scripts = Path(__file__).resolve().parent.parent
    if str(_scripts) not in sys.path:
        sys.path.insert(0, str(_scripts))

    is_calibration = mode.lower() == "calibration"
    review = private_override("work_review_name", "") or "Review"

    try:
        from narrative_engine import NarrativeEngine  # noqa: PLC0415
        engine = NarrativeEngine(state_dir=_WORK_STATE_DIR)
        if is_calibration:
            content = engine.generate_calibration_brief()
        else:
            content = engine.generate_review_summary()
    except Exception as exc:  # noqa: BLE001
        log.warning("review_cycle_prep: NarrativeEngine failed — %s", exc)
        content = (
            f"# {review} Cycle Preparation\n\n"
            "_Narrative Engine unavailable — run `/work bootstrap` to ensure state files exist._\n\n"
            f"_Error: {exc}_\n"
        )

    lines = []
    lines.append(_BORDER)
    if is_calibration:
        lines.append(f"WORK {review.upper()}-PREP (CALIBRATION BRIEF)")
    else:
        lines.append(f"WORK {review.upper()}-PREP")
    lines.append(_BORDER)
    lines.append(content)
    if not is_calibration:
        _influence = _build_influence_map()
        if _influence:
            lines.append("")
            lines.append(_influence)
    lines += _reflections_note()
    lines.append(_freshness_footer(["work-performance", "work-career", "work-projects"]))
    return "\n".join(lines)


def cmd_promo_case(narrative: bool = False) -> str:
    """
    Promotion readiness assessment or full narrative draft (Phase 3, §7.11).

    narrative=False: Structured readiness assessment — scope arc, evidence density,
      visibility events, gap list, readiness signal.
    narrative=True: Full promotion narrative Markdown written atomically to
      state/work/work-promo-narrative.md and returned as text.
    """
    _scripts = Path(__file__).resolve().parent.parent
    if str(_scripts) not in sys.path:
        sys.path.insert(0, str(_scripts))

    try:
        from narrative_engine import NarrativeEngine  # noqa: PLC0415
        engine = NarrativeEngine(state_dir=_WORK_STATE_DIR)
        content = engine.generate_promo_case(narrative=narrative)
    except ImportError:
        content = "[narrative_engine not available — ensure scripts/narrative_engine.py exists]"
    except Exception as exc:
        content = f"[promo-case generation error: {exc}]"

    if narrative:
        promo_path = _WORK_STATE_DIR / "work-promo-narrative.md"
        from lib import work_publication  # noqa: PLC0415

        def _legacy_write() -> None:
            tmp = promo_path.with_suffix(".md.tmp")
            tmp.write_text(content, encoding="utf-8")
            tmp.replace(promo_path)

        try:
            work_publication.publish_text(promo_path, content, legacy=_legacy_write)
        except work_publication.WorkPublicationBlocked:
            raise  # never swallow a refused journaled write; it would silently leave Work drift
        except Exception:
            pass

    label = "WORK PROMO NARRATIVE (DRAFT)" if narrative else "WORK PROMO CASE"
    lines = []
    lines.append(_BORDER)
    lines.append(label)
    lines.append(_BORDER)
    lines.append(content)
    lines += _reflections_note()
    lines.append(_freshness_footer(["work-project-journeys", "work-performance", "work-people"]))
    return "\n".join(lines)


def cmd_journey(project: str = "") -> str:
    """
    Project timeline from work-project-journeys.md (Phase 3, §7.11).
    If project specified, shows only that project's timeline.
    Without project: shows all tracked projects with milestone counts.
    """
    journeys_path = _WORK_STATE_DIR / "work-project-journeys.md"
    fm = _read_frontmatter(journeys_path)
    body = _read_body(journeys_path)

    lines = []
    lines.append(_BORDER)
    lines.append("WORK PROJECT JOURNEYS")
    lines.append(_BORDER)

    if not journeys_path.exists():
        lines.append("work-project-journeys.md not found — state is not yet populated.")
        lines.append("Run /work bootstrap and /work refresh to begin collecting project journey data.")
        lines.append(_freshness_footer(["work-project-journeys"]))
        return "\n".join(lines)

    projects_tracked = int(fm.get("projects_tracked", 0))
    last_updated = fm.get("last_updated", "")

    if project:
        target = project.lower()
        current_section = ""
        in_section = False
        section_lines: list[str] = []
        for line in body.split("\n"):
            if line.startswith("## ") and not line.startswith("### "):
                if in_section:
                    break
                section_name = line[3:].strip()
                if target in section_name.lower():
                    in_section = True
                    current_section = section_name
                    section_lines.append(line)
                    continue
            if in_section:
                section_lines.append(line)

        if section_lines:
            lines.append(f"Project: {current_section}")
            lines.append("")
            milestone_count = sum(1 for l in section_lines if l.startswith("| **") and "---" not in l and "Date" not in l)
            lines.append(f"Milestones: {milestone_count}")
            lines.append("")
            lines.extend(section_lines)
        else:
            lines.append(f"No project matching '{project}' found in work-project-journeys.md.")
            lines.append(f"Tracked projects: {projects_tracked}")
            lines.append("Try: /work journey (no filter) to see all projects, then narrow by name.")
    else:
        lines.append(f"Projects tracked: {projects_tracked}")
        if last_updated:
            lines.append(f"Last updated: {last_updated[:10]}")
        lines.append("")

        current_section_name = ""
        section_milestone_counts: dict[str, int] = {}
        project_order: list[str] = []
        for line in body.split("\n"):
            if line.startswith("## ") and not line.startswith("### "):
                current_section_name = line[3:].strip()
                if current_section_name:
                    section_milestone_counts[current_section_name] = 0
                    project_order.append(current_section_name)
            elif (current_section_name and line.startswith("| **")
                  and "---" not in line and "Date" not in line):
                section_milestone_counts[current_section_name] = (
                    section_milestone_counts.get(current_section_name, 0) + 1
                )

        if project_order:
            lines.append("| Project | Milestones |")
            lines.append("| --- | --- |")
            for pname in project_order:
                count = section_milestone_counts.get(pname, 0)
                lines.append(f"| {pname} | {count} |")
            lines.append("")
            lines.append("Run: /work journey --project <name> for detailed timeline.")
        else:
            lines.append("No project journeys found.")
            lines.append("Populate work-project-journeys.md via /work refresh (ADO milestones)")
            lines.append("or manually edit state/work/work-project-journeys.md.")

    lines.append(_freshness_footer(["work-project-journeys"]))
    return "\n".join(lines)
