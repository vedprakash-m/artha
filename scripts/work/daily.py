"""scripts/work/daily.py — Daily cadence commands: standup, plan, 11.

FR-32 thin dispatch module (Phase 2, §3.5 Pattern 2).
Each function: reads state files → formats scaffold + source data → emits telemetry → returns str.
The LLM fills the scaffold with real content; CLI callers receive the full state dump.

Commands:
  standup   — Daily standup scaffold: DONE / TODAY-TOMORROW / BLOCKERS (≤120 words)
  plan      — Weekly planning with 3-I filter (Important/Impactful/Irreversible)
  11        — 1:1 preparation card using status-update format: Exec Summary / workstreams / Asks / Wins

"""
from __future__ import annotations

import logging
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

from lib.private_overrides import private_override

_SCRIPTS_DIR = Path(__file__).resolve().parent.parent
_REPO_ROOT = _SCRIPTS_DIR.parent
_WORK_STATE_DIR = _REPO_ROOT / "state" / "work"

_BORDER = "━" * 42
log = logging.getLogger("artha.work_reader")


# ---------------------------------------------------------------------------
# Telemetry helper — non-blocking
# ---------------------------------------------------------------------------

def _emit(event: str, latency_ms: int) -> None:
    try:
        if str(_SCRIPTS_DIR) not in sys.path:
            sys.path.insert(0, str(_SCRIPTS_DIR))
        from lib.telemetry import emit  # noqa: PLC0415
        emit(event, step="read_path", latency_ms=latency_ms)
    except Exception:  # noqa: BLE001
        pass  # Never block the command


# ---------------------------------------------------------------------------
# State file reader
# ---------------------------------------------------------------------------

def _read_file(path: Path, label: str) -> str:
    if not path.exists():
        return f"_⚠️ {label} not found_\n"
    return path.read_text(encoding="utf-8")


# ---------------------------------------------------------------------------
# cmd_standup — FR-32.4
# ---------------------------------------------------------------------------

def cmd_standup(fmt: str = "default") -> str:
    """Daily standup scaffold (spec §5.4.3).

    fmt='default': box-drawing headers (terminal).
    fmt='teams':   plain text headers, no box drawing (Teams chat paste-ready).
    Rules: action verbs first; name people; max 120 words; word count footer.
    """
    t0 = time.monotonic()

    accomplishments = _read_file(_WORK_STATE_DIR / "work-accomplishments.md", "work-accomplishments")
    open_items = _read_file(_WORK_STATE_DIR / "work-open-items.md", "work-open-items")
    reflect_current = _read_file(_WORK_STATE_DIR / "reflect-current.md", "reflect-current")
    weekly_plan = _read_file(_WORK_STATE_DIR / "work-weekly-plan.md", "work-weekly-plan")

    today = datetime.now(timezone.utc).strftime("%A, %Y-%m-%d")

    if fmt == "teams":
        lines = [
            f"STANDUP — {today}",
            "",
            "DONE",
            "_• [Action verb + outcome] ([program]) — [name-drop if cross-team]_",
            "",
            "TODAY / TOMORROW",
            "_• [Action verb + planned outcome] ([program]) — [by when if deadline]_",
            "",
            "BLOCKERS",
            "_• [Blocker] → waiting on [person/team]  (omit section if none)_",
        ]
    else:
        lines = [
            _BORDER,
            f"STANDUP — {today}",
            _BORDER,
            "",
            "✅ DONE",
            "  • _[Action verb + outcome] ([program]) — [name-drop if cross-team]_",
            "  • _[Action verb + outcome] ([program])_",
            "",
            "⏩ TODAY / TOMORROW",
            "  • _[Action verb + planned outcome] ([program]) — [by when if deadline]_",
            "  • _[Action verb + planned outcome] ([program])_",
            "",
            "⛔ BLOCKERS (if any)",
            "  • _[Blocker description] → waiting on [person/team]_",
            _BORDER,
            "~[N] words  ← keep ≤120; include this footer",
        ]

    lines += [
        "",
        "---",
        "§ Source Data (last 2 days — use to fill scaffold above)",
        "```",
        "ACCOMPLISHMENTS (recent):",
        accomplishments[:1200] + ("\n...[truncated]" if len(accomplishments) > 1200 else ""),
        "",
        "OPEN ITEMS (Critical + Active This Week):",
        open_items[:800] + ("\n...[truncated]" if len(open_items) > 800 else ""),
        "",
        "WEEKLY PLAN (Focus Outcomes for reference):",
        weekly_plan[:400] + ("\n...[truncated]" if len(weekly_plan) > 400 else ""),
        "",
        f"REFLECT CURRENT (active {private_override('work_incident_label', '') or 'incident'}s Sev-2+):",
        reflect_current[:400] + ("\n...[truncated]" if len(reflect_current) > 400 else ""),
        "```",
    ]

    latency_ms = int((time.monotonic() - t0) * 1000)
    _emit("work_reader.standup", latency_ms)
    return "\n".join(lines)


# ---------------------------------------------------------------------------
# cmd_plan — FR-32.3
# ---------------------------------------------------------------------------

def cmd_plan() -> str:
    """Weekly planning scaffold with 3-I filter (spec §5.3.4).

    3-I scoring: Important(1) + Impactful(1) + Irreversible(1). Score ≥ 2/3 → Focus Outcome.
    Score 1/3 → Background. Score 0/3 → Won't Do.
    Override: any active Sev-2+ incident or hard deadline qualifies regardless of score.
    Score indicators: ●●● = 3/3, ●●○ = 2/3 (min for Focus), ●○○ = 1/3 (Background).
    """
    t0 = time.monotonic()

    open_items = _read_file(_WORK_STATE_DIR / "work-open-items.md", "work-open-items")
    weekly_plan = _read_file(_WORK_STATE_DIR / "work-weekly-plan.md", "work-weekly-plan")
    sprint_state = _read_file(_WORK_STATE_DIR / "work-projects.md", "work-projects")
    reflect_current = _read_file(_WORK_STATE_DIR / "reflect-current.md", "reflect-current")
    growth = _read_file(_REPO_ROOT / "state" / "career_growth_practices.md", "career_growth_practices")

    today = datetime.now(timezone.utc)
    week_label = f"Week of {today.strftime('%Y-%m-%d')}"

    lines = [
        _BORDER,
        f"WEEK PLAN — {week_label}",
        _BORDER,
        f"Current week: {today.strftime('W%W')} | 3-I filter: ≥ 2/3 for Focus Outcomes",
        "",
        "🎯 FOCUS OUTCOMES (≤4, 3-I ≥ 2/3)",
        "  1. _[Outcome] [WOI-ref if applicable] [3-I score: ●●○]_",
        "  2. _[Outcome] [WOI-ref if applicable] [3-I score: ●●●]_",
        "  3. _[Outcome] [WOI-ref if applicable] [3-I score: ●●○]_",
        "  _Add GP-N if growth lens applies — see career_growth_practices.md_",
        "",
        "📋 ASKS THIS WEEK",
        "  Who            What needed           By when",
        "  _[Person]_     _[Specific ask]_      _[Date]_",
        "",
        "🚫 WON'T DO THIS WEEK",
        "  • _[Item] — [1-line reason: deferred/delegated/not-now]_",
        "  • _[Item] — [1-line reason]_",
        "",
        "📌 BACKGROUND (doing if time, 3-I = 1/3)",
        "  • _[Item]_",
        _BORDER,
        "",
        "---",
        "§ Source Data (use Critical + Active This Week sections only — not Stale/Completed)",
        "```",
        "OPEN ITEMS (Critical + Active This Week):",
        open_items[:1000] + ("\n...[truncated]" if len(open_items) > 1000 else ""),
        "",
        "WEEKLY PLAN (current if exists — update or start fresh):",
        weekly_plan[:600] + ("\n...[truncated]" if len(weekly_plan) > 600 else ""),
        "",
        "SPRINT / PROJECTS (active programs):",
        sprint_state[:500] + ("\n...[truncated]" if len(sprint_state) > 500 else ""),
        "",
        f"REFLECT CURRENT (active {private_override('work_incident_label', '') or 'incident'}s and risks):",
        reflect_current[:500] + ("\n...[truncated]" if len(reflect_current) > 500 else ""),
        "",
        "GROWTH PRACTICES LENS (tag Focus Outcomes with GP-N if relevant):",
        growth[:400] + ("\n...[truncated]" if len(growth) > 400 else ""),
        "```",
    ]

    latency_ms = int((time.monotonic() - t0) * 1000)
    _emit("work_reader.plan", latency_ms)
    return "\n".join(lines)


# ---------------------------------------------------------------------------
# cmd_11 — FR-32.6
# ---------------------------------------------------------------------------

def cmd_11(person: str = "") -> str:
    """1:1 preparation card using status-update format (spec §5.6.3).

    Outputs: Executive Summary / workstream sections / Asks Of / To Be Discussed / Wins.
    Status vocab: New / WIP / Next up / Queued up / Action.
    If a people card exists for `person`, loads it and uses their known priorities
    for the "To Be Discussed" section.
    """
    t0 = time.monotonic()

    people_dir = _WORK_STATE_DIR / "people"
    card_text = ""

    if person:
        alias = person.lower().replace(" ", "_").replace("-", "_")
        for candidate in [alias, alias.split("_")[0]]:
            p = people_dir / f"{candidate}.md"
            if p.exists():
                card_text = p.read_text(encoding="utf-8")
                break

    open_items = _read_file(_WORK_STATE_DIR / "work-open-items.md", "work-open-items")
    accomplishments = _read_file(_WORK_STATE_DIR / "work-accomplishments.md", "work-accomplishments")
    decisions = _read_file(_WORK_STATE_DIR / "work-decisions.md", "work-decisions")
    weekly_plan = _read_file(_WORK_STATE_DIR / "work-weekly-plan.md", "work-weekly-plan")
    reflect_current = _read_file(_WORK_STATE_DIR / "reflect-current.md", "reflect-current")

    person_label = person.title() if person else "[person — use: work 11 <alias>]"
    today = datetime.now(timezone.utc).strftime("%Y-%m-%d (%a)")

    lines = [
        _BORDER,
        f"1:1 UPDATE — {person_label} · {today}",
        _BORDER,
        "",
        "📋 EXECUTIVE SUMMARY",
        "  _[2 sentences: biggest win + biggest risk since last 1:1]_",
        "",
        "**🚀 [PROGRAM/WORKSTREAM 1]** [🟢/🟡/🔴]",
        "  Status: _[New / WIP / Next up / Queued up / Action]_",
        "  • _[what happened — include name-drops and early metrics]_",
        "  • _[what's next — by when]_",
        "",
        "**📦 [PROGRAM/WORKSTREAM 2]** [🟢/🟡/🔴]",
        "  Status: _[status]_",
        "  • _[bullets]_",
        "",
        "_[...repeat for each active workstream — urgency-first ordering]_",
        "",
        f"🙋 ASKS OF {person_label.upper()}",
        "  • _[Specific ask — owner + timeline + done-looks-like]_",
        "",
        "💬 TO BE DISCUSSED",
        "  • _[Their known priorities or concerns — lead with what THEY have top of mind]_",
        "  • _[Open questions that need their input]_",
        "  • _[Escalations if any]_",
        "",
        "🏆 WINS SINCE LAST 1:1",
        "  • _[Win with name-drop and metric if available]_",
        _BORDER,
        "",
        "---",
    ]

    if card_text:
        lines += [
            f"§ People Card: {person} (load for 'To Be Discussed' priorities and working style)",
            "```",
            card_text[:900] + ("\n...[truncated]" if len(card_text) > 900 else ""),
            "```",
            "",
        ]
    else:
        lines += [
            f"⚠️ No people card found for '{person}' — add state/work/people/{person.lower()}.md to enrich future 1:1s",
            "",
        ]

    lines += [
        "§ Source Data",
        "```",
        "ACCOMPLISHMENTS (since last 1:1 — last 7 days):",
        accomplishments[:800] + ("\n...[truncated]" if len(accomplishments) > 800 else ""),
        "",
        "OPEN ITEMS (active + urgent):",
        open_items[:600] + ("\n...[truncated]" if len(open_items) > 600 else ""),
        "",
        "WEEKLY PLAN (Focus Outcomes = workstreams for this update):",
        weekly_plan[:400] + ("\n...[truncated]" if len(weekly_plan) > 400 else ""),
        "",
        "DECISIONS (pending/needed from manager):",
        decisions[:400] + ("\n...[truncated]" if len(decisions) > 400 else ""),
        "",
        f"REFLECT CURRENT (active {private_override('work_incident_label', '') or 'incident'}s, risks):",
        reflect_current[:400] + ("\n...[truncated]" if len(reflect_current) > 400 else ""),
        "```",
    ]

    latency_ms = int((time.monotonic() - t0) * 1000)
    _emit("work_reader.11", latency_ms)
    return "\n".join(lines)
