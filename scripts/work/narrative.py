"""scripts/work/narrative.py — Work OS narrative generation via NarrativeEngine.

Extracted from work_reader.py (TD-2 decomposition, Phase 3).
Contains: cmd_newsletter, cmd_deck, cmd_memo, cmd_talking_points.

All commands are thin wrappers around NarrativeEngine. The engine itself
lives in scripts/narrative_engine.py and is imported lazily to avoid
heavy dependency at module load time.

"""
from __future__ import annotations

import logging
import sys
from pathlib import Path

_SCRIPTS_DIR = Path(__file__).resolve().parent.parent
_REPO_ROOT = _SCRIPTS_DIR.parent
_WORK_STATE_DIR = _REPO_ROOT / "state" / "work"

_DEFAULT_STALENESS_HOURS = 18
_BORDER = "━" * 42

log = logging.getLogger("artha.work_reader")

from work.helpers import _freshness_footer  # noqa: E402


def cmd_newsletter(period: str = "") -> str:
    """Generate a team newsletter draft from sprint + decision + career data (§7.8)."""
    _scripts = Path(__file__).resolve().parent.parent
    if str(_scripts) not in sys.path:
        sys.path.insert(0, str(_scripts))

    try:
        from narrative_engine import NarrativeEngine  # noqa: PLC0415
        engine = NarrativeEngine(state_dir=_WORK_STATE_DIR)
        content = engine.generate_newsletter(period=period or None)
    except Exception as exc:  # noqa: BLE001
        log.warning("cmd_newsletter: NarrativeEngine failed — %s", exc)
        content = f"_Newsletter generation failed: {exc}_\n"

    lines = []
    lines.append(_BORDER)
    lines.append("WORK NEWSLETTER (DRAFT)")
    lines.append(_BORDER)
    lines.append(content)
    lines.append(_freshness_footer(["work-projects", "work-career", "work-decisions"]))
    return "\n".join(lines)


def cmd_deck(topic: str = "") -> str:
    """Generate structured presentation content from project + career + sources data (§7.8)."""
    _scripts = Path(__file__).resolve().parent.parent
    if str(_scripts) not in sys.path:
        sys.path.insert(0, str(_scripts))

    try:
        from narrative_engine import NarrativeEngine  # noqa: PLC0415
        engine = NarrativeEngine(state_dir=_WORK_STATE_DIR)
        content = engine.generate_deck(topic=topic)
    except Exception as exc:  # noqa: BLE001
        log.warning("cmd_deck: NarrativeEngine failed — %s", exc)
        content = f"_Deck generation failed: {exc}_\n"

    lines = []
    lines.append(_BORDER)
    lines.append("WORK DECK (DRAFT)")
    lines.append(_BORDER)
    lines.append(content)
    lines.append(_freshness_footer(["work-projects", "work-career", "work-sources"]))
    return "\n".join(lines)


def cmd_memo(
    period: str = "",
    weekly: bool = False,
    escalation_context: str = "",
    decision_id: str = "",
) -> str:
    """Generate a status memo, escalation note, or decision memo (§7.10).

    Modes:
      - Standard / --weekly: weekly status memo from operating data.
      - --escalation <context>: escalation note with options framing (Phase 3).
      - --decision <id>: decision memo from work-decisions.md (Phase 3).
    """
    _scripts = Path(__file__).resolve().parent.parent
    if str(_scripts) not in sys.path:
        sys.path.insert(0, str(_scripts))

    try:
        from narrative_engine import NarrativeEngine  # noqa: PLC0415
        engine = NarrativeEngine(state_dir=_WORK_STATE_DIR)

        if escalation_context:
            content = engine.generate_escalation_memo(context=escalation_context)
            label = "ESCALATION"
        elif decision_id:
            content = engine.generate_decision_memo(decision_id=decision_id)
            label = f"DECISION ({decision_id})"
        else:
            content = engine.generate_weekly_memo(period=period or None)
            label = "WEEKLY" if weekly or not period else "STATUS"
    except Exception as exc:  # noqa: BLE001
        log.warning("cmd_memo: NarrativeEngine failed — %s", exc)
        content = f"_Memo generation failed: {exc}_\n"
        label = "ERROR"

    lines = []
    lines.append(_BORDER)
    lines.append(f"WORK MEMO ({label}) (DRAFT)")
    lines.append(_BORDER)
    lines.append(content)
    if not escalation_context and not decision_id:
        lines.append(_freshness_footer(["work-projects", "work-decisions", "work-performance"]))
    return "\n".join(lines)


def cmd_talking_points(topic: str) -> str:
    """Generate concise talking points for a specific meeting or topic (§7.10)."""
    if not topic or not topic.strip():
        return "Usage: /work talking-points <topic>\nTopic must not be empty."

    _scripts = Path(__file__).resolve().parent.parent
    if str(_scripts) not in sys.path:
        sys.path.insert(0, str(_scripts))

    try:
        from narrative_engine import NarrativeEngine  # noqa: PLC0415
        engine = NarrativeEngine(state_dir=_WORK_STATE_DIR)
        content = engine.generate_talking_points(topic=topic.strip())
    except Exception as exc:  # noqa: BLE001
        log.warning("cmd_talking_points: NarrativeEngine failed — %s", exc)
        content = f"_Talking points generation failed: {exc}_\n"

    lines = []
    lines.append(_BORDER)
    lines.append("WORK TALKING-POINTS (DRAFT)")
    lines.append(_BORDER)
    lines.append(content)
    lines.append(_freshness_footer(["work-calendar", "work-projects", "work-people"]))
    return "\n".join(lines)
