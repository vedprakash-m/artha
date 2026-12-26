"""scripts/work/decisions.py — Work OS structured decision support.

Extracted from work_reader.py (TD-2 decomposition, Phase 3).
Contains: _ensure_decisions_header, _append_to_file, cmd_decide.

"""
from __future__ import annotations

import re
from datetime import datetime, timezone
from pathlib import Path

from lib.private_overrides import private_override

_SCRIPTS_DIR = Path(__file__).resolve().parent.parent
_REPO_ROOT = _SCRIPTS_DIR.parent
_WORK_STATE_DIR = _REPO_ROOT / "state" / "work"

_DEFAULT_STALENESS_HOURS = 18
_BORDER = "━" * 42

from work.helpers import (  # noqa: E402
    _read_frontmatter, _read_body, _extract_section, _freshness_footer, _load_profile,
)
from lib import work_publication  # noqa: E402


def _ensure_decisions_header(path: Path) -> None:
    """Ensure work-decisions.md has the header row."""
    header = (
        "---\ngenerated_by: work_decide\n"
        f"last_updated: {datetime.now(timezone.utc).isoformat()}\n---\n\n"
        "# Work Decisions\n\n"
        "| ID | Date | Summary | Owner | Rationale |\n"
        "| --- | --- | --- | --- | --- |\n"
    )

    def prepare(existing: str | None) -> str | None:
        if existing is not None and "| ID |" in existing:
            return None
        return header + (existing or "")

    def legacy() -> None:
        existing = path.read_text(encoding="utf-8") if path.exists() else None
        updated = prepare(existing)
        if updated is None:
            return
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(".md.tmp")
        tmp.write_text(updated, encoding="utf-8")
        tmp.replace(path)

    work_publication.update_text(path, prepare, legacy=legacy)


def _append_to_file(path: Path, content: str) -> None:
    """Append content through the Work publication boundary."""
    def prepare(existing: str | None) -> str:
        return (existing or "").rstrip("\n") + "\n" + content

    def legacy() -> None:
        existing = path.read_text(encoding="utf-8") if path.exists() else None
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(".md.tmp")
        tmp.write_text(prepare(existing), encoding="utf-8")
        tmp.replace(path)

    work_publication.update_text(path, prepare, legacy=legacy)


@work_publication.in_session
def cmd_decide(context: str) -> str:
    """
    Structured decision support for complex situations (Phase 3, §7.5).

    Retrieves relevant evidence, surfaces historical patterns, identifies
    evidence gaps, and presents a structured decision frame.
    Logs a skeleton decision entry to work-decisions.md for tracking.
    """
    if not context or not context.strip():
        return (
            "Usage: /work decide <context>\n"
            "Describe the decision you face. Example: /work decide 'Whether to take on a new program phase'"
        )

    ctx = context.strip()

    dec_path = _WORK_STATE_DIR / "work-decisions.md"
    proj_path = _WORK_STATE_DIR / "work-projects.md"
    career_path = _WORK_STATE_DIR / "work-career.md"
    notes_path = _WORK_STATE_DIR / "work-notes.md"
    people_path = _WORK_STATE_DIR / "work-people.md"

    dec_body = _read_body(dec_path)
    proj_body = _read_body(proj_path)
    career_body = _read_body(career_path)
    notes_body = _read_body(notes_path)
    people_body = _read_body(people_path)

    today_str = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    ctx_lower = ctx.lower()

    related_decisions: list[str] = []
    if dec_body:
        kw_parts = [w for w in ctx_lower.split() if len(w) > 4]
        for line in dec_body.split("\n"):
            if line.startswith("| D-") and any(kw in line.lower() for kw in kw_parts):
                related_decisions.append(line.strip())
    related_decisions = related_decisions[:4]

    relevant_projects: list[str] = []
    if proj_body:
        for line in proj_body.split("\n"):
            if any(w in line.lower() for w in ctx_lower.split() if len(w) > 4):
                if line.strip().startswith(("|", "-")) and len(line.strip()) > 10:
                    relevant_projects.append(line.strip()[:100])
    relevant_projects = relevant_projects[:4]

    relevant_notes: list[str] = []
    if notes_body:
        for line in notes_body.split("\n"):
            if any(w in line.lower() for w in ctx_lower.split() if len(w) > 4):
                if line.strip() and not line.startswith("#") and not line.startswith("---"):
                    relevant_notes.append(line.strip()[:100])
    relevant_notes = relevant_notes[:4]

    relevant_people: list[str] = []
    if people_body:
        for line in people_body.split("\n"):
            if line.strip().startswith("- **") and "—" in line:
                relevant_people.append(line.strip()[:80])
    relevant_people = relevant_people[:4]

    max_did = 0
    if dec_path.exists():
        for line in dec_path.read_text(encoding="utf-8").split("\n"):
            m = re.search(r"\bD-(\d+)\b", line)
            if m:
                max_did = max(max_did, int(m.group(1)))
    next_did = f"D-{max_did + 1:03d}"

    _log_error = ""
    try:
        with work_publication.batch():
            _ensure_decisions_header(dec_path)
            skeleton_row = (
                f"| {next_did} | {today_str} | OPEN: {ctx[:55]} "
                f"| me | [/work decide logged] |"
            )
            _append_to_file(dec_path, skeleton_row + "\n")
    except work_publication.WorkPublicationBlocked:
        _log_error = " (decision log held: Work publication is unavailable)"
    except Exception:  # noqa: BLE001
        _log_error = " (decision log unavailable)"

    lines = []
    lines.append(_BORDER)
    lines.append("WORK DECISION SUPPORT")
    lines.append(_BORDER)
    lines.append(f"Context: {ctx}")
    lines.append(f"Date: {today_str} | Decision ID: {next_did}{_log_error}")
    lines.append("")

    lines.append("Relevant Historical Patterns:")
    if related_decisions:
        lines.append("  Past decisions with related context:")
        for rd in related_decisions:
            lines.append(f"  {rd}")
    else:
        lines.append("  No similar past decisions found in work-decisions.md")
    lines.append("")

    lines.append("Current Context:")
    if relevant_projects:
        lines.append("  From work-projects:")
        for rp in relevant_projects:
            lines.append(f"  {rp}")
    elif not proj_body:
        lines.append("  work-projects.md not yet populated — run `/work refresh`")
    if relevant_notes:
        lines.append("  From work-notes:")
        for rn in relevant_notes:
            lines.append(f"  {rn}")
    if not relevant_projects and not relevant_notes:
        lines.append("  No directly related project or notes context found")
    lines.append("")

    lines.append("Evidence Gaps:")
    evidence_gaps = []
    if not dec_body or len([l for l in dec_body.split("\n") if l.startswith("| D-")]) < 3:
        evidence_gaps.append("Decision history is sparse — run `/work notes` after meetings to capture decisions")
    if not relevant_projects:
        evidence_gaps.append("No project data matched — run `/work refresh` to pull latest sprint state")
    if not career_body:
        review = private_override("work_review_name", "") or "review"
        evidence_gaps.append(f"Career evidence not populated — run `/work bootstrap` to set {review} goals")
    if not evidence_gaps:
        evidence_gaps.append("Current state looks sufficient — proceed with the decision frame below")
    for gap in evidence_gaps:
        lines.append(f"  - {gap}")
    lines.append("")

    lines.append("Decision Frame:")
    lines.append(f"  1. What is the core question? '{ctx}'")
    lines.append("  2. What are the options? (List at least 2, including 'do nothing')")
    lines.append("  3. Who is most affected and should be consulted?")
    if relevant_people:
        for rp in relevant_people:
            lines.append(f"     {rp}")
    lines.append("  4. What evidence would change this decision?")
    lines.append("  5. What is the reversibility? (Reversible / Hard to undo / Permanent)")
    lines.append("  6. What is the deadline for this decision?")
    lines.append("")
    lines.append(f"  Log your analysis: `/work notes` → add to decision {next_did}")
    lines.append("  For full narrative: `/work memo --decision " + next_did + "`")
    lines.append("")

    lines.append(_freshness_footer(["work-decisions", "work-projects", "work-career"]))
    return "\n".join(lines)
