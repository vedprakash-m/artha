"""
scripts/work_notes.py — Post-meeting capture execution layer (§7.5).

Handles the /work notes [meeting-id] command.
Writes decisions, action items, and carries to the appropriate state files
atomically, then generates a follow-up package.

Storage targets:
  state/work/work-notes.md     — meeting summary + raw captures
  state/work/work-decisions.md — decision log entries
  state/work/work-open-items.md — action items with owner/due

CLI (non-interactive / scripted mode):
  python scripts/work_notes.py --input capture.json      # consume JSON
  python scripts/work_notes.py --meeting-id "Quarterly Planning"   # legacy title

JSON input schema:
  {
    "meeting_id": "optional-override",
    "meeting_title": "string (required)",
    "meeting_date": "2031-04-18",     # ISO date, defaults today
    "attendees": ["Alex Example", "Sam Example"],
    "decisions": [
      {"summary": "...", "owner": "name", "rationale": "...", "id": "D-NNN (auto)"}
    ],
    "action_items": [
      {"title": "...", "owner": "name", "due": "YYYY-MM-DD", "id": "OI-NNN (auto)"}
    ],
    "carries_forward": ["..."],
    "notes_free_text": "raw notes string"
  }

Public API:
    capture = NotesCapture.from_dict(data)
    writer = NotesWriter()
    result = writer.write(capture)
    print(result.follow_up_package)
"""
from __future__ import annotations

import argparse
import json
import logging
import re
import sys
import tempfile
import shutil
from dataclasses import dataclass, field, replace
from datetime import datetime, date, timezone
from pathlib import Path
from typing import Any, Optional

from catchup_core.session_lock import require_active_installation, writer_fence
from lib import work_publication
from lib.work_publication import in_session
from work_domain_writers import RedactionPolicyError, _apply_redact, _load_redact_keywords

log = logging.getLogger("artha.work_notes")

_SCRIPTS_DIR = Path(__file__).resolve().parent
_REPO_ROOT = _SCRIPTS_DIR.parent
_WORK_STATE_DIR = _REPO_ROOT / "state" / "work"

_OI_PATTERN = re.compile(r"^OI-(\d+)$")
_D_PATTERN = re.compile(r"^D-(\d+)$")


# ---------------------------------------------------------------------------
# Data model
# ---------------------------------------------------------------------------

@dataclass
class ActionItem:
    title: str
    owner: str = "me"
    due: str = ""
    id: str = ""
    source_meeting: str = ""

    def to_md_row(self) -> str:
        due_str = self.due or "—"
        return f"| {self.id} | {self.title[:60]} | {self.owner} | {due_str} | open | {self.source_meeting[:40]} |"


@dataclass
class Decision:
    summary: str
    owner: str = "me"
    rationale: str = ""
    id: str = ""
    meeting_title: str = ""
    meeting_date: str = ""

    def to_md_row(self) -> str:
        rationale_str = (self.rationale[:60] + "…") if len(self.rationale) > 60 else self.rationale
        return f"| {self.id} | {self.meeting_date} | {self.summary[:60]} | {self.owner} | {rationale_str} |"


@dataclass
class NotesCapture:
    meeting_title: str
    meeting_date: str = ""
    meeting_id: str = ""
    attendees: list[str] = field(default_factory=list)
    decisions: list[Decision] = field(default_factory=list)
    action_items: list[ActionItem] = field(default_factory=list)
    carries_forward: list[str] = field(default_factory=list)
    notes_free_text: str = ""

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "NotesCapture":
        meeting_date = str(data.get("meeting_date") or date.today().isoformat())
        meeting_title = str(data.get("meeting_title") or data.get("meeting_id") or "Unknown Meeting")
        meeting_id = str(data.get("meeting_id") or "")

        decisions = [
            Decision(
                summary=str(d.get("summary", "")),
                owner=str(d.get("owner", "me")),
                rationale=str(d.get("rationale", "")),
                meeting_title=meeting_title,
                meeting_date=meeting_date,
                id=str(d.get("id", "")),
            )
            for d in (data.get("decisions") or [])
            if d.get("summary")
        ]

        action_items = [
            ActionItem(
                title=str(a.get("title", "")),
                owner=str(a.get("owner", "me")),
                due=str(a.get("due", "")),
                source_meeting=meeting_title,
                id=str(a.get("id", "")),
            )
            for a in (data.get("action_items") or [])
            if a.get("title")
        ]

        return cls(
            meeting_title=meeting_title,
            meeting_date=meeting_date,
            meeting_id=meeting_id,
            attendees=list(data.get("attendees") or []),
            decisions=decisions,
            action_items=action_items,
            carries_forward=list(data.get("carries_forward") or []),
            notes_free_text=str(data.get("notes_free_text") or ""),
        )


@dataclass
class WriteResult:
    meetings_written: int = 0
    decisions_written: int = 0
    action_items_written: int = 0
    manager_commitments_written: int = 0   # Phase 2
    auto_sources_suggested: list[str] = field(default_factory=list)  # Phase 2
    follow_up_package: str = ""
    errors: list[str] = field(default_factory=list)

    @property
    def ok(self) -> bool:
        return not self.errors


# ---------------------------------------------------------------------------
# ID generators
# ---------------------------------------------------------------------------

def _next_oi_id(path: Path) -> str:
    """Find next OI-NNN id in work-open-items.md."""
    max_n = 0
    if path.exists():
        for line in path.read_text(encoding="utf-8").split("\n"):
            m = re.search(r"OI-(\d+)", line)
            if m:
                max_n = max(max_n, int(m.group(1)))
    return f"OI-{max_n + 1:03d}"


def _next_decision_id(path: Path) -> str:
    """Find next D-NNN id in work-decisions.md."""
    max_n = 0
    if path.exists():
        for line in path.read_text(encoding="utf-8").split("\n"):
            m = re.search(r"\bD-(\d+)\b", line)
            if m:
                max_n = max(max_n, int(m.group(1)))
    return f"D-{max_n + 1:03d}"


# ---------------------------------------------------------------------------
# Atomic write helpers
# ---------------------------------------------------------------------------

@writer_fence()
def _atomic_append(path: Path, content: str) -> None:
    """Append content atomically via temp file rename + read."""
    require_active_installation(path)
    work_publication.update_text(path, lambda existing: _appended(existing or "", content),
                                 legacy=lambda: _legacy_atomic_append(path, content))


def _appended(existing: str, content: str) -> str:
    return existing.rstrip("\n") + "\n" + content.lstrip("\n") + "\n"


def _legacy_atomic_append(path: Path, content: str) -> None:
    if not path.parent.exists():
        path.parent.mkdir(parents=True, exist_ok=True)

    existing = path.read_text(encoding="utf-8") if path.exists() else ""
    new_text = _appended(existing, content)

    with tempfile.NamedTemporaryFile(
        mode="w", encoding="utf-8", dir=path.parent, delete=False, suffix=".tmp"
    ) as f:
        f.write(new_text)
        tmp_path = Path(f.name)

    shutil.move(str(tmp_path), str(path))


def _ensure_open_items_header(path: Path) -> None:
    work_publication.update_text(path, lambda existing: None if existing is not None else _open_items_header(),
                                 legacy=lambda: _legacy_ensure_open_items_header(path))


def _open_items_header() -> str:
    header = (
        "---\n"
        "generated_by: work_notes\n"
        f"last_updated: {datetime.now(timezone.utc).isoformat()}\n"
        "---\n\n"
        "# Open Items\n\n"
        "| ID | Title | Owner | Due | Status | Source |\n"
        "|---|---|---|---|---|---|\n"
    )
    return header


def _legacy_ensure_open_items_header(path: Path) -> None:
    """Ensure work-open-items.md has the table header."""
    if path.exists():
        content = path.read_text(encoding="utf-8")
        if "| ID |" in content:
            return

    header = _open_items_header()
    with tempfile.NamedTemporaryFile(
        mode="w", encoding="utf-8", dir=path.parent, delete=False, suffix=".tmp"
    ) as f:
        if path.exists():
            f.write(path.read_text(encoding="utf-8"))
        else:
            f.write(header)
        tmp_path = Path(f.name)
    shutil.move(str(tmp_path), str(path))


def _ensure_decisions_header(path: Path) -> None:
    work_publication.update_text(path, lambda existing: None if existing is not None else _decisions_header(),
                                 legacy=lambda: _legacy_ensure_decisions_header(path))


def _decisions_header() -> str:
    header = (
        "---\n"
        "generated_by: work_notes\n"
        f"last_updated: {datetime.now(timezone.utc).isoformat()}\n"
        "---\n\n"
        "# Decision Log\n\n"
        "| ID | Date | Summary | Owner | Rationale |\n"
        "|---|---|---|---|---|\n"
    )
    return header


def _legacy_ensure_decisions_header(path: Path) -> None:
    """Ensure work-decisions.md has the table header."""
    if path.exists():
        content = path.read_text(encoding="utf-8")
        if "| ID |" in content:
            return

    header = _decisions_header()
    with tempfile.NamedTemporaryFile(
        mode="w", encoding="utf-8", dir=path.parent, delete=False, suffix=".tmp"
    ) as f:
        if path.exists():
            f.write(path.read_text(encoding="utf-8"))
        else:
            f.write(header)
        tmp_path = Path(f.name)
    shutil.move(str(tmp_path), str(path))


# ---------------------------------------------------------------------------
# NotesWriter
# ---------------------------------------------------------------------------

class NotesWriter:
    """Writes a NotesCapture to the work state files atomically."""

    def __init__(self, state_dir: Optional[Path] = None):
        self._state_dir = state_dir or _WORK_STATE_DIR

    @writer_fence()
    @in_session
    def write(self, capture: NotesCapture) -> WriteResult:
        require_active_installation(self._state_dir)
        result = WriteResult()
        try:
            keywords = _load_redact_keywords()
        except RedactionPolicyError as exc:
            result.errors.append(str(exc))
            return result

        if keywords:
            def redact(text: str) -> str:
                return _apply_redact(text, keywords)

            capture = replace(
                capture,
                meeting_title=redact(capture.meeting_title),
                attendees=[redact(name) for name in capture.attendees],
                decisions=[replace(d, summary=redact(d.summary), owner=redact(d.owner),
                                   rationale=redact(d.rationale)) for d in capture.decisions],
                action_items=[replace(a, title=redact(a.title), owner=redact(a.owner),
                                      source_meeting=redact(a.source_meeting)) for a in capture.action_items],
                carries_forward=[redact(item) for item in capture.carries_forward],
                notes_free_text=redact(capture.notes_free_text),
            )

        try:
            self._write_open_items(capture, result)
        except Exception as exc:
            result.errors.append(f"open_items: {exc}")

        try:
            self._write_decisions(capture, result)
        except Exception as exc:
            result.errors.append(f"decisions: {exc}")

        try:
            self._write_notes(capture, result)
        except Exception as exc:
            result.errors.append(f"notes: {exc}")

        # Phase 2: Manager commitment ledger auto-population (§7.6)
        try:
            self._write_manager_commitment_ledger(capture, result)
        except Exception as exc:
            result.errors.append(f"manager_ledger: {exc}")

        # Phase 2: Auto-source-capture from URLs in notes (§7.7)
        try:
            auto_sources = self._extract_auto_sources(capture)
            if auto_sources:
                result.auto_sources_suggested = auto_sources
        except Exception:
            pass

        result.follow_up_package = self._build_follow_up(capture, result)
        return result

    # ------------------------------------------------------------------

    def _write_open_items(self, capture: NotesCapture, result: WriteResult) -> None:
        if not capture.action_items:
            return
        path = self._state_dir / "work-open-items.md"
        _ensure_open_items_header(path)

        # Compute starting ID once from the current file state, then increment in-memory
        next_id = _next_oi_id(path)
        next_n = int(next_id.split("-")[1])

        rows = []
        for item in capture.action_items:
            if not item.id:
                item.id = f"OI-{next_n:03d}"
                next_n += 1
            rows.append(item.to_md_row())
            result.action_items_written += 1

        _atomic_append(path, "\n".join(rows))

    def _write_decisions(self, capture: NotesCapture, result: WriteResult) -> None:
        if not capture.decisions:
            return
        path = self._state_dir / "work-decisions.md"
        _ensure_decisions_header(path)

        rows = []
        for dec in capture.decisions:
            if not dec.id:
                dec.id = _next_decision_id(path)
            rows.append(dec.to_md_row())
            result.decisions_written += 1

        _atomic_append(path, "\n".join(rows))

    def _write_notes(self, capture: NotesCapture, result: WriteResult) -> None:
        path = self._state_dir / "work-notes.md"
        dt_str = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC")

        attendees_str = (
            ", ".join(capture.attendees[:8])
            if capture.attendees
            else "n/a"
        )

        block = [
            f"\n## {capture.meeting_date} {capture.meeting_title}",
            f"_Captured: {dt_str} | Attendees: {attendees_str}_\n",
        ]

        if capture.notes_free_text:
            block.append(capture.notes_free_text)
            block.append("")

        if capture.decisions:
            block.append("**Decisions:**")
            for d in capture.decisions:
                block.append(f"- [{d.id}] {d.summary}" + (f" — {d.rationale}" if d.rationale else ""))
            block.append("")

        if capture.action_items:
            block.append("**Action items:**")
            for a in capture.action_items:
                due_str = f" (due {a.due})" if a.due else ""
                block.append(f"- [{a.id}] {a.title} → {a.owner}{due_str}")
            block.append("")

        if capture.carries_forward:
            block.append("**Carry forward:**")
            for c in capture.carries_forward:
                block.append(f"- {c}")
            block.append("")

        _atomic_append(path, "\n".join(block))
        result.meetings_written += 1

    # ------------------------------------------------------------------
    # Phase 2: Manager Commitment Ledger (§7.6)
    # ------------------------------------------------------------------

    @staticmethod
    def _is_manager_one_on_one(capture: NotesCapture) -> bool:
        """Detect manager 1:1 pattern from meeting title and attendee count."""
        title_l = capture.meeting_title.lower()
        is_small = len(capture.attendees) <= 2
        has_1on1_kw = bool(re.search(r"\b1:1\b|\b1on1\b|one.on.one|\bsync\b|\bcheck.in\b", title_l))
        return is_small and has_1on1_kw

    def _write_manager_commitment_ledger(
        self, capture: NotesCapture, result: WriteResult
    ) -> None:
        """
        Auto-populate manager commitment ledger in work-performance.md (§7.6).
        Called after _write_notes() — only fires for manager 1:1 meetings.
        Appends commitments made by "me"/"I" to the ## Manager Commitment Ledger section.
        """
        if not self._is_manager_one_on_one(capture):
            return
        if not capture.action_items:
            return

        # Collect items where owner is "me" or blank (user's own commitments)
        my_items = [
            a for a in capture.action_items
            if re.match(r"^(me|i|myself)$", (a.owner or "me").strip().lower())
        ]
        if not my_items:
            return

        perf_path = self._state_dir / "work-performance.md"
        ts = datetime.now(timezone.utc).strftime("%Y-%m-%d")
        rows = []
        for item in my_items:
            due_str = item.due or "—"
            rows.append(
                f"| {ts} | {capture.meeting_title[:40]} | {item.title[:60]} | {due_str} | open |"
            )

        def merge(existing: Optional[str]) -> str:
            return self._commitment_ledger_text(existing, rows)

        work_publication.update_text(perf_path, merge,
                                     legacy=lambda: self._legacy_commitment_ledger(perf_path, rows))
        result.manager_commitments_written += len(my_items)

    @staticmethod
    def _legacy_commitment_ledger(perf_path: Path, rows: list[str]) -> None:
        if not perf_path.exists():
            perf_path.parent.mkdir(parents=True, exist_ok=True)
        new_text = NotesWriter._commitment_ledger_text(
            perf_path.read_text(encoding="utf-8") if perf_path.exists() else None, rows)
        tmp = perf_path.with_suffix(".md.tmp")
        tmp.write_text(new_text, encoding="utf-8")
        tmp.replace(perf_path)

    @staticmethod
    def _commitment_ledger_text(existing: Optional[str], rows: list[str]) -> str:
        if existing is None:
            # Bootstrap minimal file
            existing = (
                "---\ngenerated_by: work_notes\nlast_updated: "
                + datetime.now(timezone.utc).isoformat()
                + "\n---\n\n# Work Performance\n\n## Manager Commitment Ledger\n\n"
                "| Date | Meeting | Commitment | Due | Status |\n"
                "|---|---|---|---|---|\n"
            )

        ledger_header = "## Manager Commitment Ledger"
        table_header = "| Date | Meeting | Commitment | Due | Status |"
        sep_row = "|---|---|---|---|---|"

        if ledger_header not in existing:
            # Append the section
            section = (
                f"\n{ledger_header}\n\n{table_header}\n{sep_row}\n"
                + "\n".join(rows)
                + "\n"
            )
            new_text = existing.rstrip("\n") + "\n" + section
        else:
            # Insert rows after the separator row of the existing table
            lines = existing.split("\n")
            insert_after = -1
            for i, line in enumerate(lines):
                if sep_row in line and i > 0 and table_header in lines[max(0, i - 1)]:
                    insert_after = i
                    break
            if insert_after >= 0:
                lines[insert_after + 1: insert_after + 1] = rows
                new_text = "\n".join(lines)
            else:
                # Fallback: append at end of section
                new_text = existing.rstrip("\n") + "\n" + "\n".join(rows) + "\n"
        return new_text

    # ------------------------------------------------------------------
    # Phase 2: Auto-Source-Capture (§7.7)
    # ------------------------------------------------------------------

    @staticmethod
    def _extract_auto_sources(capture: NotesCapture) -> list[str]:
        """
        Extract URLs from notes_free_text and decision rationales.
        Returns a deduplicated list of candidate source URLs (up to 5).
        """
        url_re = re.compile(r"https?://[^\s\)\]\>\"\']+", re.I)
        candidates: list[str] = []
        seen: set[str] = set()

        def _add(text: str) -> None:
            for m in url_re.finditer(text or ""):
                url = m.group(0).rstrip(".,;:")
                if url not in seen:
                    seen.add(url)
                    candidates.append(url)

        _add(capture.notes_free_text)
        for d in capture.decisions:
            _add(d.rationale)
        return candidates[:5]

    def _build_follow_up(self, capture: NotesCapture, result: WriteResult) -> str:
        border = "━" * 42
        lines = [
            border,
            f"MEETING NOTES — {capture.meeting_title}",
            border,
        ]

        if not result.ok:
            for err in result.errors:
                lines.append(f"⚠ Write error: {err}")
            lines.append("")

        if result.decisions_written:
            lines.append(f"Decisions captured ({result.decisions_written}):")
            for d in capture.decisions:
                lines.append(f"  [{d.id}] {d.summary}")
            lines.append("")

        if result.action_items_written:
            lines.append(f"Action items added ({result.action_items_written}):")
            for a in capture.action_items:
                due_str = f" by {a.due}" if a.due else ""
                lines.append(f"  [{a.id}] {a.title} → {a.owner}{due_str}")
            lines.append("")

        if capture.carries_forward:
            lines.append(f"Carries forward ({len(capture.carries_forward)}):")
            for c in capture.carries_forward:
                lines.append(f"  - {c}")
            lines.append("")

        if not capture.decisions and not capture.action_items and not capture.carries_forward:
            lines.append("No decisions, action items, or carries captured.")
        else:
            lines.append("─" * 42)
            lines.append(
                f"_Saved: work-notes + "
                + (f"work-decisions ({result.decisions_written})" if result.decisions_written else "")
                + (f" + work-open-items ({result.action_items_written})" if result.action_items_written else "")
                + "_"
            )

        return "\n".join(lines)


# ---------------------------------------------------------------------------
# /work remember micro-capture (§5.2, Phase 2 Item 19)
# ---------------------------------------------------------------------------

#: Prefix used to identify org-calendar quick-captures for routing
_ORG_CAL_PREFIX = "org-calendar:"

#: Pattern that looks like a PII full name (two TitleCase words)
_PII_NAME_RE = re.compile(r"\b[A-Z][a-z]{1,}\s+[A-Z][a-z]{1,}\b")


@writer_fence()
@in_session
def cmd_remember(
    text: str,
    state_dir: Optional[Path] = None,
    redact_keywords: Optional[list[str]] = None,
) -> str:
    """
    Instant micro-capture for /work remember <text> (§5.2, Phase 2 Item 19).

    Mirrors the proven personal OS /remember pattern.  Any signal that doesn't
    fit a structured workflow (decision, action item, meeting note) can be
    captured instantly without friction, then processed by the next work-learn
    stage during refresh.

    Routing:
    - "org-calendar: <text>" prefix → appended to work-org-calendar.md
    - All other text → appended to work-notes.md under [quick-capture]

    Validate the redaction policy and apply it before writing.

    Returns a one-line confirmation string.
    """
    require_active_installation(state_dir or _WORK_STATE_DIR)
    keywords = _load_redact_keywords(redact_keywords)
    sd = state_dir or _WORK_STATE_DIR
    today = date.today().isoformat()
    ts = datetime.now(timezone.utc).strftime("%H:%M UTC")

    # Route org-calendar captures
    text = text.strip()
    if text.lower().startswith(_ORG_CAL_PREFIX):
        content = _apply_redact(text[len(_ORG_CAL_PREFIX):].strip(), keywords, "[redacted]")
        content = content[:500 - len(_ORG_CAL_PREFIX)].rstrip()
        return _remember_org_calendar(content, today, sd)

    # Default: append to work-notes.md
    clean = _apply_redact(text, keywords, "[redacted]")[:500]
    notes_path = sd / "work-notes.md"
    entry = f"\n## [quick-capture {today} {ts}]\n\n{clean}\n"
    _atomic_append(notes_path, entry)
    return f"✓ Captured to work-notes [{today} {ts}]"


def _remember_org_calendar(content: str, today: str, state_dir: Path) -> str:
    """Append a quick-capture to work-org-calendar.md."""
    cal_path = state_dir / "work-org-calendar.md"
    require_active_installation(cal_path)
    entry = f"\n<!-- quick-capture {today}: {content} -->\n"
    initial = _org_calendar_initial(today)
    work_publication.update_text(cal_path, lambda existing: _appended(initial if existing is None else existing, entry),
                                 legacy=lambda: _legacy_remember_org_calendar(cal_path, initial, entry))
    return f"✓ Captured to work-org-calendar [{today}] — edit the table to formalize"


def _org_calendar_initial(today: str) -> str:
    return (
            "---\nschema_version: \"1.0\"\ndomain: work-org-calendar\n"
            f"last_updated: \"{today}T00:00:00+00:00\"\ngenerated_by: work_remember\n---\n\n"
            "# Work Org Calendar\n\n## Milestone Schedule\n\n"
            "| Type | Date | Alert Lead (days) | Notes | Period |\n|------|------|..."
            "-------------------|-------|--------|\n"
        )


def _legacy_remember_org_calendar(cal_path: Path, initial: str, entry: str) -> None:
    if not cal_path.exists():
        cal_path.parent.mkdir(parents=True, exist_ok=True)
        cal_path.write_text(initial, encoding="utf-8")
    _legacy_atomic_append(cal_path, entry)


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------

def main(argv: Optional[list[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="Artha Work OS — post-meeting note capture (§7.5)")
    parser.add_argument("--input", "-i", default=None,
                        help="JSON capture file path or - for stdin (default mode)")
    parser.add_argument("--remember", metavar="TEXT",
                        help="Micro-capture text for /work remember (§5.2, Phase 2 Item 19)")
    parser.add_argument("--meeting-id", default="",
                        help="Override meeting ID/title for the capture")
    parser.add_argument("--state-dir", default="",
                        help="Override state/work directory (for testing)")
    args = parser.parse_args(argv)

    state_dir = Path(args.state_dir) if args.state_dir else None

    # /work remember <text> — fast path
    if args.remember is not None:
        try:
            msg = cmd_remember(args.remember, state_dir=state_dir)
        except RedactionPolicyError as exc:
            print(f"Error: {exc}", file=sys.stderr)
            return 1
        print(msg)
        return 0

    # Default: JSON capture mode
    input_src = args.input if args.input is not None else "-"
    try:
        if input_src == "-":
            text = sys.stdin.read()
        else:
            text = Path(input_src).read_text(encoding="utf-8")
        data = json.loads(text)
    except json.JSONDecodeError as exc:
        print(f"Error: invalid JSON input — {exc}", file=sys.stderr)
        return 2
    except FileNotFoundError:
        print(f"Error: input file not found: {input_src}", file=sys.stderr)
        return 2
    except Exception as exc:
        print(f"Error reading input: {exc}", file=sys.stderr)
        return 1

    if args.meeting_id:
        data["meeting_id"] = args.meeting_id

    capture = NotesCapture.from_dict(data)

    writer = NotesWriter(state_dir=state_dir)
    result = writer.write(capture)

    if result.follow_up_package:
        print(result.follow_up_package)

    if not result.ok:
        for err in result.errors:
            print(f"Error: {err}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
