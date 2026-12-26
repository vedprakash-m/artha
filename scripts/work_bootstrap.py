"""
scripts/work_bootstrap.py — Guided Work OS setup interview (§8.3).

Handles /work bootstrap: cold-start interview that populates
config/user_profile.yaml work section in ≤12 questions.

Supports two modes:
  --interactive    Present questions one at a time, write after each answer (default)
  --import <path>  Warm-start from an archive file (JSON, YAML, or Markdown)
  --dry-run        Print questions only, don't write anything

CLI:
  python scripts/work_bootstrap.py --interactive
  python scripts/work_bootstrap.py --import archive.json
  python scripts/work_bootstrap.py --dry-run

Architecture:
  - Reads existing config/user_profile.yaml work: section before starting
  - Skips questions that are already answered
  - Writes answers atomically after every question (safe to interrupt)
  - Completes in <10 minutes per spec (§8.3)
  - Never reads personal state (hard separation §9)

Non-interactive mode (test-friendly):
  python scripts/work_bootstrap.py --answers '{"org": "Example Corp", ...}'
  Accepts JSON blob with all answers, writes them, exits.
"""
from __future__ import annotations

import argparse
import json
import logging
import re
import shutil
import sys
import tempfile
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Optional

from lib import work_publication
from lib.work_publication import in_session
from work_domain_writers import RedactionPolicyError, _apply_redact, _load_redact_keywords

log = logging.getLogger("artha.work_bootstrap")

_SCRIPTS_DIR = Path(__file__).resolve().parent
_REPO_ROOT = _SCRIPTS_DIR.parent
_CONFIG_DIR = _REPO_ROOT / "config"
_PROFILE_PATH = _CONFIG_DIR / "user_profile.yaml"

# ---------------------------------------------------------------------------
# Interview questions
# ---------------------------------------------------------------------------

QUESTIONS: list[dict[str, Any]] = [
    {
        "id": "org",
        "key": "work.employer.name",
        "prompt": "What is your employer / org name? (e.g. Example Corp)",
        "example": "Example Corp",
        "type": "str",
    },
    {
        "id": "role",
        "key": "work.role.title",
        "prompt": "What is your current role title?",
        "example": "Project Manager",
        "type": "str",
    },
    {
        "id": "team",
        "key": "work.team.name",
        "prompt": "What is your team name?",
        "example": "Cloud Platform",
        "type": "str",
    },
    {
        "id": "manager",
        "key": "work.people.manager",
        "prompt": "What is your manager's name?",
        "example": "Sam Example",
        "type": "str",
    },
    {
        "id": "skip_level",
        "key": "work.people.skip_level",
        "prompt": "What is your skip-level manager's name?",
        "example": "Jordan Sample",
        "type": "str",
        "optional": True,
    },
    {
        "id": "core_hours",
        "key": "work.boundary.core_hours",
        "prompt": "What are your core work hours? (24h format, e.g. '09:00-18:00')",
        "example": "09:00-18:00",
        "type": "str",
    },
    {
        "id": "timezone",
        "key": "work.boundary.timezone",
        "prompt": "What is your work timezone? (IANA, e.g. 'Etc/UTC')",
        "example": "Etc/UTC",
        "type": "str",
    },
    {
        "id": "review_cycle_goals",
        "key": "work.review_cycle.goals",
        "prompt": "List 2-4 current performance goals, one per line. (Empty line to finish)",
        "example": "Improve the team handover\nDocument outcomes from a recent change",
        "type": "multiline_list",
    },
    {
        "id": "top_projects",
        "key": "work.projects.top",
        "prompt": "What are your 2-3 most important active projects? (one per line)",
        "example": "Platform modernization\nAnnual planning",
        "type": "multiline_list",
    },
    {
        "id": "products",
        "key": "work.products.list",
        "prompt": "What products does your team own or contribute to? (one per line)",
        "example": "Product Alpha\nProject Beta\nService Gamma",
        "type": "multiline_list",
        "optional": True,
    },
    {
        "id": "product_layer",
        "key": "work.products.primary_layer",
        "prompt": "What is the primary architecture layer you work on?\n"
                  "(for example, application, platform, or tooling — leave blank to skip)",
        "example": "application",
        "type": "str",
        "optional": True,
    },
    {
        "id": "redact_keywords",
        "key": "privacy.redact_keywords",
        "prompt": "Privacy: list keywords to redact from all outputs (one per line).\n"
                  "Include people's real names, code names, sensitive project names.",
        "example": "ACME-Acquisition\nProject Midnight",
        "type": "multiline_list",
    },
    {
        "id": "ado_org",
        "key": "work.connectors.ado_org",
        "prompt": "What is your Azure DevOps organization URL? (leave blank to skip)",
        "example": "https://dev.azure.com/myorg",
        "type": "str",
        "optional": True,
    },
    {
        "id": "sprint_cadence",
        "key": "work.sprint.cadence_weeks",
        "prompt": "Sprint cadence in weeks? (e.g. 2 for 2-week sprints, 0 if no sprints)",
        "example": "2",
        "type": "int",
        "optional": True,
    },
    {
        "id": "org_calendar",
        "key": "work.org_calendar.seeded",
        "prompt": (
            "Org calendar (optional) — enter key dates one per line as TYPE:YYYY-MM-DD:NOTES\n"
            "Types: review_cycle_submission | rewards_season | fiscal_close | promo_nomination | headcount_planning\n"
            "Example:  fiscal_close:2031-04-18:Draft budget snapshot\n"
            "Press Enter on an empty line to finish. Leave blank to skip."
        ),
        "example": "fiscal_close:2031-04-18:Draft budget snapshot",
        "type": "org_calendar_list",
        "optional": True,
    },
]


# ---------------------------------------------------------------------------
# Profile reader / writer
# ---------------------------------------------------------------------------

def _load_profile() -> dict[str, Any]:
    try:
        import yaml  # type: ignore[import]
        if _PROFILE_PATH.exists():
            return yaml.safe_load(_PROFILE_PATH.read_text(encoding="utf-8")) or {}
    except Exception:
        pass
    return {}


def _save_profile(data: dict[str, Any]) -> None:
    try:
        import yaml  # type: ignore[import]
    except ImportError:
        _save_profile_json_fallback(data)
        return

    content = yaml.dump(data, allow_unicode=True, default_flow_style=False, sort_keys=False)
    _atomic_write_text(_PROFILE_PATH, content)


def _save_profile_json_fallback(data: dict[str, Any]) -> None:
    """Fallback if pyyaml not installed: write as JSON with .yaml extension."""
    _atomic_write_text(_PROFILE_PATH, json.dumps(data, ensure_ascii=False, indent=2))


def _atomic_write_text(path: Path, content: str) -> None:
    from catchup_core.session_lock import writer_fence  # noqa: PLC0415
    with writer_fence(path):  # refused during capture and in a restored installation
        if Path(path).resolve().is_relative_to(_WORK_STATE_DIR.resolve()):
            work_publication.publish_text(path, content, legacy=lambda: _legacy_atomic_write_text(path, content))
        else:
            _legacy_atomic_write_text(path, content)


def _legacy_atomic_write_text(path: Path, content: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(
        mode="w", encoding="utf-8", dir=path.parent, delete=False, suffix=".tmp"
    ) as f:
        f.write(content)
        tmp = Path(f.name)
    shutil.move(str(tmp), str(path))


def _set_nested(data: dict[str, Any], key_path: str, value: Any) -> None:
    """Set a value in a nested dict using dot-notation key (§8.3)."""
    keys = key_path.split(".")
    node = data
    for k in keys[:-1]:
        if k not in node or not isinstance(node[k], dict):
            node[k] = {}
        node = node[k]
    node[keys[-1]] = value


def _get_nested(data: dict[str, Any], key_path: str) -> Any:
    """Get a value from a nested dict using dot-notation key."""
    keys = key_path.split(".")
    node = data
    for k in keys:
        if not isinstance(node, dict) or k not in node:
            return None
        node = node[k]
    return node


def _review_identifier(profile: dict[str, Any], setting: str) -> str:
    value = _get_nested(profile, f"private_overrides.{setting}")
    return value if isinstance(value, str) and re.fullmatch(r"[a-z][a-z0-9_-]*", value) else "review_cycle"


def _question_key(question: dict[str, Any], profile: dict[str, Any]) -> str:
    if question["id"] == "review_cycle_goals":
        section = _review_identifier(profile, "work_review_profile_key")
        return f"work.{section}.goals"
    return question["key"]


def _review_milestone_type(profile: dict[str, Any]) -> str:
    name = _review_identifier(profile, "work_review_milestone_type")
    return f"{name.removesuffix('_submission')}_submission"


def _mark_bootstrap_complete(data: dict[str, Any]) -> None:
    _set_nested(data, "work.bootstrap_status.completed", True)
    _set_nested(
        data, "work.bootstrap_status.completed_at",
        datetime.now(timezone.utc).isoformat()
    )


# ---------------------------------------------------------------------------
# Question filtering
# ---------------------------------------------------------------------------

def _pending_questions(profile: dict[str, Any]) -> list[dict[str, Any]]:
    """Return questions not already answered in the profile."""
    pending = []
    for q in QUESTIONS:
        existing = _get_nested(profile, _question_key(q, profile))
        if existing is not None and existing != "" and existing != []:
            continue
        pending.append(q)
    return pending


# ---------------------------------------------------------------------------
# Input helpers
# ---------------------------------------------------------------------------

def _prompt_question(q: dict[str, Any]) -> Optional[Any]:
    """
    Prompt user for a single question and return parsed answer.
    Returns None on empty optional question (user skipped).
    """
    qtype = q.get("type", "str")
    optional = q.get("optional", False)
    example = q.get("example", "")
    example_str = f" (e.g. {example})" if example else ""
    optional_str = " [optional, enter to skip]" if optional else ""

    print(f"\n{q['prompt']}{example_str}{optional_str}")

    if qtype == "multiline_list":
        print("  (empty line to finish)")
        lines = []
        while True:
            try:
                line = input("  > ").strip()
            except EOFError:
                break
            if not line:
                break
            lines.append(line)
        if not lines and optional:
            return None
        return lines

    elif qtype == "int":
        while True:
            try:
                raw = input("  > ").strip()
            except EOFError:
                return None
            if not raw:
                return None
            try:
                return int(raw)
            except ValueError:
                print(f"  Please enter a whole number (e.g. {example})")

    elif qtype == "org_calendar_list":
        print("  (empty line to finish, leave blank to skip)")
        lines: list[str] = []
        while True:
            try:
                line = input("  > ").strip()
            except EOFError:
                break
            if not line:
                break
            lines.append(line)
        if not lines and optional:
            return None
        return lines or None

    else:  # str
        try:
            raw = input("  > ").strip()
        except EOFError:
            return None
        if not raw and optional:
            return None
        return raw or None


# ---------------------------------------------------------------------------
# Org-calendar state-file writer (§8.8, v2.3.0)
# ---------------------------------------------------------------------------

_ORG_CAL_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
_ORG_CAL_VALID_TYPES = frozenset({
    "review_cycle_submission", "rewards_season", "fiscal_close",
    "promo_nomination", "headcount_planning",
})
_ORG_CAL_ALERT_LEAD: dict[str, int] = {
    "review_cycle_submission": 14, "rewards_season": 7, "fiscal_close": 7,
    "promo_nomination": 14, "headcount_planning": 7,
}
_ORG_CAL_HEADER = "| Type | Date | Alert Lead (days) | Notes | Period |"
_ORG_CAL_DIVIDER = "| --- | --- | --- | --- | --- |"


def _write_org_calendar(raw_lines: list[str]) -> int:
    """
    Parse TYPE:YYYY-MM-DD:NOTES entries and append to work-org-calendar.md
    milestone table.  Returns count of rows written.
    """
    cal_path = _REPO_ROOT / "state" / "work" / "work-org-calendar.md"
    keywords = _load_redact_keywords(profile_path=_PROFILE_PATH)
    review_type = _review_milestone_type(_load_profile())

    rows: list[str] = []
    for line in raw_lines:
        parts = line.strip().split(":", 2)
        if len(parts) < 2:
            continue
        event_type = parts[0].strip().lower()
        if event_type == review_type:
            event_type = "review_cycle_submission"
        date_str = parts[1].strip()
        notes = parts[2].strip() if len(parts) > 2 else ""
        if event_type not in _ORG_CAL_VALID_TYPES:
            continue
        if not _ORG_CAL_DATE_RE.match(date_str):
            continue
        lead = _ORG_CAL_ALERT_LEAD.get(event_type, 7)
        stored_type = review_type if event_type == "review_cycle_submission" else event_type
        rows.append(f"| {stored_type} | {date_str} | {lead} | {_apply_redact(notes, keywords)} | - |")

    if not rows:
        return 0

    existing = cal_path.read_text(encoding="utf-8") if cal_path.exists() else ""

    if _ORG_CAL_HEADER in existing:
        insertion = "\n".join(rows) + "\n"
        new_content, added = re.subn(
            re.escape(_ORG_CAL_HEADER) + r"\r?\n\|[-| :]+\|\r?\n", lambda m: m[0] + insertion, existing, count=1
        )
        if not added:
            raise ValueError("work-org-calendar.md: the milestone table is damaged; nothing was added")
    else:
        table = f"\n{_ORG_CAL_HEADER}\n{_ORG_CAL_DIVIDER}\n" + "\n".join(rows) + "\n"
        new_content = existing + table

    _atomic_write_text(cal_path, new_content)
    return len(rows)


# ---------------------------------------------------------------------------
# Bootstrap modes
# ---------------------------------------------------------------------------

@in_session
def bootstrap_interactive(profile_path: Optional[Path] = None) -> int:
    """Run interactive interview, writing after each answer."""
    global _PROFILE_PATH
    if profile_path:
        _PROFILE_PATH = profile_path  # type: ignore[assignment]

    profile = _load_profile()
    pending = _pending_questions(profile)

    if not pending:
        print("Bootstrap complete — all work settings already configured.")
        print("Run `/work health` to verify connector status.")
        return 0

    total = len(QUESTIONS)
    done = total - len(pending)
    border = "━" * 42
    print(border)
    print("WORK BOOTSTRAP — GUIDED SETUP")
    print(border)
    print(f"Progress: {done}/{total} questions answered.")
    print(f"Completing remaining {len(pending)} question(s).\n")
    print("Press Ctrl+C at any time — answers saved after each question.\n")

    completed = 0
    for q in pending:
        done_so_far = done + completed + 1
        print(f"[{done_so_far}/{total}]", end=" ")

        try:
            answer = _prompt_question(q)
        except KeyboardInterrupt:
            print("\n\n⚠ Interrupted. Progress saved.")
            _mark_bootstrap_complete(profile) if completed == len(pending) else None
            _save_profile(profile)
            return 130

        if answer is None and q.get("optional"):
            print("  (skipped)")
            completed += 1
            continue

        if answer is None:
            print("  No input — skipping this question.")
            completed += 1
            continue

        # org_calendar: write state file; store bool seeded-flag in profile
        if q.get("id") == "org_calendar" and isinstance(answer, list):
            written_count = _write_org_calendar(answer)
            print(f"  📅 {written_count} org calendar date(s) written.")
            answer = True

        _set_nested(profile, _question_key(q, profile), answer)
        _save_profile(profile)
        print(f"  ✅ Saved")
        completed += 1

    _mark_bootstrap_complete(profile)
    _save_profile(profile)

    print(f"\n{border}")
    print("Bootstrap complete —", completed, "question(s) answered.")
    print("Run `/work health` to verify connector status.")
    print("Run `/work refresh` to load live data.")
    return 0


@in_session
def bootstrap_from_answers(answers: dict[str, Any], profile_path: Optional[Path] = None) -> int:
    """Non-interactive: apply a dict of {question_id: value} answers."""
    global _PROFILE_PATH
    if profile_path:
        _PROFILE_PATH = profile_path  # type: ignore[assignment]

    profile = _load_profile()

    id_to_q = {q["id"]: q for q in QUESTIONS}
    review_name = _review_identifier(profile, "work_review_milestone_type").removesuffix("_submission")
    id_to_q.setdefault(f"{review_name}_goals", id_to_q["review_cycle_goals"])
    written = []
    calendar_rows = None

    for qid, value in answers.items():
        if qid in id_to_q:
            q = id_to_q[qid]
            if qid == "org_calendar" and isinstance(value, list):
                calendar_rows = value
                written.append(qid)
                continue
            _set_nested(profile, _question_key(q, profile), value)
            written.append(qid)
        else:
            # Allow direct key_path notation as fallback
            _set_nested(profile, qid, value)
            written.append(qid)

    if calendar_rows is not None:
        if answers.keys() & {"redact_keywords", "privacy.redact_keywords", "privacy"}:
            _save_profile(profile)
        written_count = _write_org_calendar(calendar_rows)
        print(f"  📅 {written_count} org calendar date(s) written.")
        _set_nested(profile, id_to_q["org_calendar"]["key"], True)

    _mark_bootstrap_complete(profile)
    _save_profile(profile)
    print(f"Bootstrap: {len(written)} answer(s) written to user_profile.yaml")
    return 0


@in_session
def bootstrap_from_import(
    import_path: Path,
    profile_path: Optional[Path] = None,
    dry_run: bool = False,
) -> int:
    """Warm-start from an archive file.

    Supports three input types (§15.2, Phase 3 item 7):
    - JSON / YAML  : merge data directly into user_profile.yaml
    - Markdown (.md): parse milestone tables and visibility events, route to
                       canonical state files (work-project-journeys.md,
                       work-people.md, work-performance.md)

    With dry_run=True prints what would be written without touching any files.
    After successful non-dry-run import sets work.bootstrap.import_completed True.
    """
    global _PROFILE_PATH
    if profile_path:
        _PROFILE_PATH = profile_path  # type: ignore[assignment]

    if not import_path.exists():
        print(f"Error: import file not found: {import_path}", file=sys.stderr)
        return 2

    if import_path.suffix == ".md":
        try:
            return _bootstrap_from_markdown(import_path, dry_run=dry_run)
        except RedactionPolicyError as exc:
            print(f"Error: {exc}", file=sys.stderr)
            return 1

    try:
        text = import_path.read_text(encoding="utf-8")
        if import_path.suffix in (".json",):
            data = json.loads(text)
        else:
            import yaml  # type: ignore[import]
            data = yaml.safe_load(text) or {}
    except Exception as exc:
        print(f"Error: could not parse import file: {exc}", file=sys.stderr)
        return 2

    if dry_run:
        print(f"[dry-run] Would import bootstrap data from {import_path.name}.")
        print("[dry-run] No files written.")
        return 0

    # If it's already a valid profile structure, merge it directly
    profile = _load_profile()
    _deep_merge(profile, data)
    _mark_bootstrap_complete(profile)
    _save_profile(profile)
    print(f"Imported bootstrap data from {import_path.name}.")
    print("Run `/work health` to verify configuration.")
    return 0


# Milestone table row pattern: | **YYYY-MM-DD** | ... | ... | ... |
_MILESTONE_ROW_RE = re.compile(
    r"^\|?\s*\*\*(\d{4}-\d{2}(?:-\d{2})?[^*]*)\*\*\s*\|(.+)$"
)
# Visibility event row: | Date | Stakeholder | Event Type | Context |
# (simple pipe-delimited table row with 4+ columns, no bold markers)
_VIS_EVENT_ROW_RE = re.compile(
    r"^\|\s*(\d{4}-\d{2}-\d{2})\s*\|([^|]+)\|([^|]+)\|(.+)\|?\s*$"
)
# Manager signal pattern: verbatim quotes with attribution
_MANAGER_SIGNAL_RE = re.compile(
    r'^>?\s*[*_]?"([^"]{20,})"[^<]*[-—]\s*(.+)$'
)

_WORK_STATE_DIR = _REPO_ROOT / "state" / "work"
_JOURNEYS_FILE = _WORK_STATE_DIR / "work-project-journeys.md"
_PEOPLE_FILE = _WORK_STATE_DIR / "work-people.md"
_PERFORMANCE_FILE = _WORK_STATE_DIR / "work-performance.md"

_VIS_EVENTS_HEADER = "| Date | Stakeholder | Event Type | Context |"
_VIS_EVENTS_DIV = "|------|------------|------------|---------|"


def _bootstrap_from_markdown(import_path: Path, dry_run: bool = False) -> int:
    """
    Parse a Markdown narrative file and route structured data to canonical
    state files (§15.2–§15.3, Phase 3 item 7).

    Routing rules:
      * | **date** | milestone | evidence | impact | rows →
            Appended to work-project-journeys.md under ## Imported Milestones
      * ## Visibility Events table rows →
            Appended to work-people.md ## Visibility Events section
      * Manager verbatim quote lines (> *"..."* — Name) →
            Appended to work-performance.md ## Imported Manager Signals section

    Safe: only appends, never overwrites existing content.
    Dry-run: prints what would be written without touching any files.
    """
    keywords = [] if dry_run else _load_redact_keywords(profile_path=_PROFILE_PATH)

    def redact(text: str) -> str:
        return _apply_redact(text, keywords)

    # Compute paths dynamically so _REPO_ROOT monkeypatching works in tests
    _work_state_dir = _REPO_ROOT / "state" / "work"
    _journeys_file = _work_state_dir / "work-project-journeys.md"
    _people_file = _work_state_dir / "work-people.md"
    _performance_file = _work_state_dir / "work-performance.md"

    try:
        text = import_path.read_text(encoding="utf-8")
    except Exception as exc:
        print(f"Error reading {import_path}: {exc}", file=sys.stderr)
        return 2

    milestone_rows: list[str] = []
    vis_event_rows: list[str] = []
    manager_signals: list[str] = []

    in_vis_events = False
    for line in text.splitlines():
        stripped = line.strip()

        # Section tracking
        if stripped.startswith("## Visibility Events"):
            in_vis_events = True
            continue
        if in_vis_events and stripped.startswith("## ") and not stripped.startswith("## Visibility"):
            in_vis_events = False

        # Skip table headers and dividers
        if "---" in stripped or "Date" in stripped[:20] and stripped.startswith("|"):
            continue

        if in_vis_events:
            m = _VIS_EVENT_ROW_RE.match(stripped)
            if m:
                date, stakeholder, event_type, context = (g.strip() for g in m.groups())
                if date and stakeholder:
                    vis_event_rows.append(f"| {date} | {redact(stakeholder)} | {event_type} | {redact(context)} |")
            continue

        # Milestone table rows (bold date)
        m = _MILESTONE_ROW_RE.match(stripped)
        if m:
            date_part = m.group(1).strip()
            rest = m.group(2).strip()
            cols = [c.strip() for c in rest.split("|") if c.strip()]
            if len(cols) >= 3:
                milestone_rows.append(f"| **{date_part}** | " + " | ".join(map(redact, cols[:3])) + " |")
            elif len(cols) >= 2:
                milestone_rows.append(
                    f"| **{date_part}** | {redact(cols[0])} | {redact(cols[1])} | — |"
                )
            continue

        # Manager signals: lines like > *"quote"* — Name (Month YYYY)
        m = _MANAGER_SIGNAL_RE.match(stripped)
        if m:
            quote, attribution = m.group(1).strip(), m.group(2).strip()
            if any(kw in attribution.lower() for kw in ["manager", "mgr", "director", "lead"]):
                manager_signals.append(f"- *\"{redact(quote)}\"* — {redact(attribution)}")

    if dry_run:
        print(f"[dry-run] Import from: {import_path.name}")
        print(f"[dry-run] Milestone rows found:     {len(milestone_rows)}")
        print(f"[dry-run] Visibility event rows:    {len(vis_event_rows)}")
        print(f"[dry-run] Manager signal lines:     {len(manager_signals)}")
        if milestone_rows:
            print("\n[dry-run] → work-project-journeys.md (## Imported Milestones):")
            for r in milestone_rows[:3]:
                print(f"           {r}")
            if len(milestone_rows) > 3:
                print(f"           ... +{len(milestone_rows) - 3} more")
        if vis_event_rows:
            print("\n[dry-run] → work-people.md (## Visibility Events):")
            for r in vis_event_rows[:3]:
                print(f"           {r}")
        if manager_signals:
            print("\n[dry-run] → work-performance.md (## Imported Manager Signals):")
            for r in manager_signals[:3]:
                print(f"           {r}")
        print("\n[dry-run] No files written.")
        return 0

    written: list[str] = []
    import_label = redact(import_path.stem)

    # Append milestone rows to work-project-journeys.md
    if milestone_rows and _journeys_file.exists():
        journeys_text = _journeys_file.read_text(encoding="utf-8")
        section_header = f"\n\n## Imported Milestones — {import_label}\n\n"
        section_header += "| Date | Milestone | Evidence | Impact |\n"
        section_header += "|------|-----------|----------|--------|\n"
        new_rows = "\n".join(milestone_rows) + "\n"
        if import_label not in journeys_text:
            _atomic_write_text(_journeys_file, journeys_text + section_header + new_rows)
            written.append(f"work-project-journeys.md (+{len(milestone_rows)} milestone rows)")

    # Append visibility event rows to work-people.md
    if vis_event_rows and _people_file.exists():
        people_text = _people_file.read_text(encoding="utf-8")
        new_rows = "\n".join(vis_event_rows) + "\n"
        if _VIS_EVENTS_HEADER in people_text:
            if not any(r.split("|")[1].strip() in people_text for r in vis_event_rows):
                # Find end of Visibility Events section (before next ## or EOF)
                ve_pos = people_text.find("## Visibility Events")
                next_sec = people_text.find("\n## ", ve_pos + 1)
                if next_sec == -1:
                    people_text = people_text.rstrip("\n") + "\n" + new_rows
                else:
                    people_text = (
                        people_text[:next_sec].rstrip("\n") + "\n" + new_rows
                        + people_text[next_sec:]
                    )
                _atomic_write_text(_people_file, people_text)
                written.append(f"work-people.md (+{len(vis_event_rows)} visibility events)")
        else:
            section = (
                f"\n\n## Visibility Events\n\n"
                f"{_VIS_EVENTS_HEADER}\n{_VIS_EVENTS_DIV}\n{new_rows}"
            )
            _atomic_write_text(_people_file, people_text + section)
            written.append(f"work-people.md (+{len(vis_event_rows)} visibility events — new section)")

    # Append manager signals to work-performance.md
    if manager_signals and _performance_file.exists():
        perf_text = _performance_file.read_text(encoding="utf-8")
        section_key = f"## Imported Manager Signals — {import_label}"
        if section_key not in perf_text:
            section = (
                f"\n\n{section_key}\n\n"
                + "\n".join(manager_signals) + "\n"
            )
            _atomic_write_text(_performance_file, perf_text + section)
            written.append(f"work-performance.md (+{len(manager_signals)} manager signal lines)")

    # Mark import completed in profile
    profile = _load_profile()
    _set_nested(profile, "work.bootstrap.import_completed", True)
    _set_nested(
        profile, "work.bootstrap.last_import",
        datetime.now(timezone.utc).isoformat(),
    )
    _save_profile(profile)

    print(f"Markdown import from {redact(import_path.name)} complete.")
    if written:
        for w in written:
            print(f"  ✅ {w}")
    else:
        print("  ℹ No new structured data found to route. File may already be imported.")
    print("Run `/work health` to verify configuration.")
    return 0


def bootstrap_dry_run() -> int:
    """Print all questions without prompting."""
    profile = _load_profile()
    pending = _pending_questions(profile)
    answered = [q for q in QUESTIONS if q not in pending]

    print("━" * 42)
    print("WORK BOOTSTRAP — DRY RUN")
    print("━" * 42)
    print(f"Questions: {len(QUESTIONS)} total, {len(answered)} answered, {len(pending)} pending\n")

    for i, q in enumerate(QUESTIONS, 1):
        is_done = q not in pending
        status = "✅" if is_done else "⏳"
        v = _get_nested(profile, q["key"])
        val_str = f" → {str(v)[:40]!r}" if is_done and v is not None else ""
        print(f"  [{i:2d}] {status} [{q['id']}] {q['prompt'][:60]}{val_str}")

    return 0


def _deep_merge(base: dict[str, Any], update: dict[str, Any]) -> None:
    """Merge update into base in-place, recursively for nested dicts."""
    for k, v in update.items():
        if isinstance(v, dict) and isinstance(base.get(k), dict):
            _deep_merge(base[k], v)
        else:
            base[k] = v


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------

def main(argv: Optional[list[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="Artha Work OS — bootstrap guided setup (§8.3)")
    mode_group = parser.add_mutually_exclusive_group()
    mode_group.add_argument("--interactive", action="store_true", default=True,
                            help="Run interactive interview (default)")
    mode_group.add_argument("--import-file", metavar="PATH",
                            help="Warm-start from a JSON/YAML/Markdown file (§15.2)")
    mode_group.add_argument("--dry-run", action="store_true",
                            help="Print questions only, don't write")
    mode_group.add_argument("--answers", metavar="JSON",
                            help='Non-interactive: apply JSON answers dict {"org": "...", ...}')

    parser.add_argument("--profile", default="",
                        help="Override user_profile.yaml path (for testing)")
    parser.add_argument("--dry-run-import", action="store_true",
                        help="Preview import without writing (use with --import-file)")

    args = parser.parse_args(argv)

    profile_path = Path(args.profile) if args.profile else None

    if args.dry_run:
        return bootstrap_dry_run()

    if not (args.import_file and getattr(args, "dry_run_import", False)):
        # Refuse before any question or import work; each write then takes the fence again for its own duration.
        from catchup_core.session_lock import SessionBusy, writer_fence  # noqa: PLC0415
        try:
            with writer_fence(_PROFILE_PATH, _WORK_STATE_DIR):
                pass
            with work_publication.session():
                return _dispatch(args, profile_path)
        except (SessionBusy, work_publication.WorkPublicationBlocked) as exc:
            print(f"REFUSED: {exc}; nothing was written", file=sys.stderr)
            return 3
        except RedactionPolicyError as exc:
            print(f"Error: {exc}", file=sys.stderr)
            return 1
    return _dispatch(args, profile_path)


def _dispatch(args: argparse.Namespace, profile_path: Optional[Path]) -> int:
    if args.import_file:
        dry = getattr(args, "dry_run_import", False)
        return bootstrap_from_import(Path(args.import_file), profile_path=profile_path, dry_run=dry)

    if args.answers:
        try:
            answers_dict = json.loads(args.answers)
        except json.JSONDecodeError as exc:
            print(f"Error: invalid --answers JSON: {exc}", file=sys.stderr)
            return 2
        return bootstrap_from_answers(answers_dict, profile_path=profile_path)

    # Default: interactive
    return bootstrap_interactive(profile_path=profile_path)


if __name__ == "__main__":
    sys.exit(main())
