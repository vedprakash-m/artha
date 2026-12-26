"""scripts/work/scoring.py — Impact scoring for reflection items.

Formula: score = (urgency × importance) + visibility_bonus + goal_alignment_bonus

Design rationale: visibility is additive (not multiplicative) so deep work
(high/strategic/SELF) still scores HIGH without LLM post-hoc overrides.

Weights are configurable via config/artha_config.yaml under
`enhancements.work_os.reflect.scoring`. Hardcoded fallbacks ensure the system
works on clean installs.

"""
from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Any, Optional

# ---------------------------------------------------------------------------
# Scoring rubric weights (hardcoded fallback — override via artha_config.yaml)
# ---------------------------------------------------------------------------

_DEFAULT_URGENCY: dict[str, float] = {
    "critical": 1.0,
    "high": 0.8,
    "medium": 0.5,
    "low": 0.2,
}

_DEFAULT_IMPORTANCE: dict[str, float] = {
    "strategic": 1.0,
    "operational": 0.7,
    "administrative": 0.3,
}

_DEFAULT_VISIBILITY: dict[str, float] = {
    "org": 0.6,
    "skip": 0.4,
    "team": 0.2,
    "self": 0.0,
}

_DEFAULT_GOAL_ALIGNMENT: dict[str, float] = {
    "direct": 0.5,
    "tangential": 0.2,
    "unaligned": 0.0,
}

_DEFAULT_LABEL_THRESHOLDS: dict[str, float] = {
    "high": 1.0,
    "medium": 0.3,
}

# Theoretical max score for normalization: (1.0 × 1.0) + 0.6 + 0.5 = 2.1
SCORE_MAX = 2.1


# ---------------------------------------------------------------------------
# Scored item result
# ---------------------------------------------------------------------------

@dataclass
class ScoredItem:
    title: str
    raw_score: float
    label: str          # "HIGH", "MEDIUM", "LOW"
    urgency: str
    importance: str
    visibility: str
    goal_alignment: str
    normalized_score: float  # 0.0–1.0 for display


# ---------------------------------------------------------------------------
# Config loader (read scoring weights from artha_config.yaml if present)
# ---------------------------------------------------------------------------

def _load_scoring_config() -> dict[str, Any]:
    """Load scoring weights from artha_config.yaml. Returns empty dict on failure."""
    try:
        from lib.config_loader import load_config  # type: ignore[import]
        data = load_config("artha_config")
        return (
            data.get("enhancements", {})
            .get("work_os", {})
            .get("reflect", {})
            .get("scoring", {})
        )
    except Exception:
        return {}


def _get_rubric() -> tuple[
    dict[str, float], dict[str, float], dict[str, float], dict[str, float], dict[str, float]
]:
    """Return (urgency, importance, visibility, goal_alignment, thresholds) weights."""
    cfg = _load_scoring_config()
    urgency = cfg.get("urgency_weights", _DEFAULT_URGENCY)
    importance = cfg.get("importance_weights", _DEFAULT_IMPORTANCE)
    visibility = cfg.get("visibility_weights", _DEFAULT_VISIBILITY)
    goal_alignment = cfg.get("goal_alignment_weights", _DEFAULT_GOAL_ALIGNMENT)
    thresholds = cfg.get("label_thresholds", _DEFAULT_LABEL_THRESHOLDS)
    return urgency, importance, visibility, goal_alignment, thresholds


# ---------------------------------------------------------------------------
# Core scoring function
# ---------------------------------------------------------------------------

def score_item(
    title: str,
    urgency: str = "medium",
    importance: str = "operational",
    visibility: str = "team",
    goal_alignment: str = "unaligned",
    urgency_weights: Optional[dict[str, float]] = None,
    importance_weights: Optional[dict[str, float]] = None,
    visibility_weights: Optional[dict[str, float]] = None,
    goal_alignment_weights: Optional[dict[str, float]] = None,
    label_thresholds: Optional[dict[str, float]] = None,
) -> ScoredItem:
    """Score a single work item.

    Parameters are lowercased before lookup. Unknown values default to the
    lowest weight in each dimension (safe degradation).

    Weights can be injected for testing; if not provided, loads from config.
    """
    if urgency_weights is None or importance_weights is None:
        cfg_u, cfg_i, cfg_v, cfg_g, cfg_t = _get_rubric()
        urgency_weights = urgency_weights or cfg_u
        importance_weights = importance_weights or cfg_i
        visibility_weights = visibility_weights or cfg_v
        goal_alignment_weights = goal_alignment_weights or cfg_g
        label_thresholds = label_thresholds or cfg_t

    u_key = urgency.lower()
    i_key = importance.lower()
    v_key = visibility.lower()
    g_key = goal_alignment.lower()

    u_val = urgency_weights.get(u_key, min(urgency_weights.values()))
    i_val = importance_weights.get(i_key, min(importance_weights.values()))
    v_val = visibility_weights.get(v_key, 0.0)
    g_val = goal_alignment_weights.get(g_key, 0.0)

    raw = (u_val * i_val) + v_val + g_val
    normalized = min(raw / SCORE_MAX, 1.0)

    high_thresh = label_thresholds.get("high", _DEFAULT_LABEL_THRESHOLDS["high"])
    med_thresh = label_thresholds.get("medium", _DEFAULT_LABEL_THRESHOLDS["medium"])

    if raw >= high_thresh:
        label = "HIGH"
    elif raw >= med_thresh:
        label = "MEDIUM"
    else:
        label = "LOW"

    return ScoredItem(
        title=title,
        raw_score=raw,
        label=label,
        urgency=u_key,
        importance=i_key,
        visibility=v_key,
        goal_alignment=g_key,
        normalized_score=normalized,
    )


def score_goal_alignment(item_text: str, goals: list[str]) -> str:
    """Heuristic goal alignment detection.

    Returns "direct", "tangential", or "unaligned" based on keyword overlap
    between the item text and the goal descriptions. Goals are passed as short
    labels (e.g. ["G1: Improve release reliability", "G2: Update onboarding"]).

    This is a simple keyword match — Replace with LLM call in Phase 2 if needed.
    """
    if not goals:
        return "unaligned"
    item_lower = item_text.lower()
    direct_hits = 0
    for goal in goals:
        # Extract meaningful tokens from goal label (skip common words)
        for token in goal.lower().split():
            if len(token) > 3 and token.isalpha() and token in item_lower:
                direct_hits += 1
    if direct_hits >= 2:
        return "direct"
    if direct_hits >= 1:
        return "tangential"
    return "unaligned"


# Expose defaults for test injection
SCORING_RUBRIC = {
    "urgency": _DEFAULT_URGENCY,
    "importance": _DEFAULT_IMPORTANCE,
    "visibility": _DEFAULT_VISIBILITY,
    "goal_alignment": _DEFAULT_GOAL_ALIGNMENT,
    "label_thresholds": _DEFAULT_LABEL_THRESHOLDS,
}
