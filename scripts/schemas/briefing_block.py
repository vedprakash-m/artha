"""BriefingBlock schema (F20) — formal dataclass for work provider output validation."""
from dataclasses import dataclass

WORKIQ_DISPLAY_SURFACES = frozenset({"calendar", "email", "teams"})
WORKIQ_DISPLAY_STATUSES = frozenset({"summary", "empty", "partial", "truncated"})
_DISPLAY_FIELDS = ("status", "coverage", "gaps")


@dataclass(frozen=True)
class BriefingBlock:
    surface: str
    content: str
    status: "str | None" = None
    coverage: "str | None" = None
    gaps: tuple[str, ...] = ()


def _validate_workiq_display(raw: dict) -> "BriefingBlock | None":
    surface, content = raw.get("surface"), raw.get("content")
    status, coverage, gaps = raw.get("status"), raw.get("coverage"), raw.get("gaps")
    if not isinstance(surface, str) or surface not in WORKIQ_DISPLAY_SURFACES:
        return None
    if not isinstance(content, str) or not content.strip():
        return None
    if not isinstance(status, str) or status not in WORKIQ_DISPLAY_STATUSES:
        return None
    if coverage != "unverified":
        return None
    if not isinstance(gaps, list) or not gaps:
        return None
    if not all(isinstance(gap, str) and gap.strip() for gap in gaps):
        return None
    return BriefingBlock(surface, content, status, coverage, tuple(gaps))


def validate_briefing_block(raw: object) -> "BriefingBlock | None":
    """Validate a dict against BriefingBlock schema. Returns None on failure (F20).

    Blocks carrying WorkIQ display fields (status, coverage, gaps) are validated
    strictly; plain surface/content blocks keep the legacy string coercion.
    """
    if not isinstance(raw, dict):
        return None
    if any(key in raw for key in _DISPLAY_FIELDS):
        return _validate_workiq_display(raw)
    surface = raw.get("surface")
    content = raw.get("content")
    if not surface or content is None:
        return None
    return BriefingBlock(surface=str(surface), content=str(content))
