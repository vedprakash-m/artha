"""
scripts/work_warm_start.py — Work OS Warm-Start Processor.

Imports historical Work records.

Reads a directory of work-scrape weekly Markdown files and produces
initial state for all state/work/ domain files. The output follows
the §15.3 rules: relationship graph, recurring meeting patterns,
baseline communication norms, project timelines, boundary baselines,
and career evidence — never raw corporate content.

Usage:
    python scripts/work_warm_start.py --scrape-dir ./work-scrape
    python scripts/work_warm_start.py --scrape-dir ./work-scrape --dry-run

Output files (written atomically to state/work/):
    work-people.md
    work-projects.md
    work-calendar.md
    work-career.md
    work-sources.md
    work-summary.md

After successful run, sets:
    config/user_profile.yaml → work.bootstrap.import_completed: true
"""
from __future__ import annotations

import argparse
import json
import re
import sys
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from datetime import datetime, timezone
from functools import partial
from pathlib import Path
from typing import Callable, Optional
import tempfile
import os

from catchup_core.session_lock import require_active_installation, writer_fence
from lib import work_publication
from lib.private_overrides import private_override
from work_domain_writers import RedactionPolicyError, _apply_redact, _load_redact_keywords

# ---------------------------------------------------------------------------
# Data models (output of scrape parsing)
# ---------------------------------------------------------------------------

@dataclass
class PersonRecord:
    name: str
    alias: str = ""
    meetings_together: int = 0
    organized_for_me: int = 0  # meetings they organized and the user attended
    i_organized: int = 0       # meetings the user organized and they attended
    direct_chat_count: int = 0
    first_seen_week: str = ""
    last_seen_week: str = ""
    inferred_role: str = ""
    is_manager: bool = False
    is_skip_level: bool = False
    is_direct_report: bool = False
    projects: list[str] = field(default_factory=list)

    @property
    def relationship_score(self) -> float:
        """Higher = closer collaboration."""
        return (
            self.meetings_together * 1.0
            + self.organized_for_me * 0.5
            + self.i_organized * 0.5
            + self.direct_chat_count * 2.0
        )

    @property
    def tier(self) -> str:
        if self.is_manager or self.is_skip_level or self.is_direct_report:
            return "tier-0"
        if self.relationship_score >= 30:
            return "tier-1"
        if self.relationship_score >= 10:
            return "tier-2"
        return "tier-3"


@dataclass
class ProjectRecord:
    name: str
    codename: str = ""
    first_week: str = ""
    last_week: str = ""
    meeting_count: int = 0
    status: str = "active"
    description: str = ""
    owned_by_user: bool = False


@dataclass
class CareerEvidenceItem:
    date: str
    week: str
    event_type: str  # organized_meeting | lt_deck | newsletter | program_ownership | recognition
    description: str
    attendee_count: int = 0
    impact_signal: str = ""


@dataclass
class SourceRecord:
    name: str
    location: str
    file_type: str
    context: str
    last_seen_week: str
    sharepoint_site: str = ""


@dataclass
class RecurringMeeting:
    title_pattern: str
    organizer: str
    typical_attendees: int
    typical_time: str
    day_of_week: str
    first_week: str
    last_week: str
    occurrence_count: int
    self_is_organizer: bool = False


@dataclass
class ScrapeWeek:
    """Parsed representation of a single week's scrape file."""
    year: int
    month: int
    week_num: str   # e.g. "w3"
    week_label: str  # e.g. "Week 39"
    week_range: str  # e.g. "Apr 14–20, 2031"
    calendar_events: list[dict] = field(default_factory=list)
    teams_chats: list[dict] = field(default_factory=list)
    files: list[dict] = field(default_factory=list)
    key_highlights: list[str] = field(default_factory=list)
    key_decisions: list[str] = field(default_factory=list)
    self_organized: list[dict] = field(default_factory=list)
    new_people: list[dict] = field(default_factory=list)      # {name, context, inferred_role}
    notable_emails: list[dict] = field(default_factory=list)  # {subject, content}
    summary_text: str = ""                                    # ## Summary paragraph
    authored_docs: list[dict] = field(default_factory=list)   # {name}
    key_insights: list[str] = field(default_factory=list)     # ## Key Insights/Technical Signals bullets
    new_terms: list[dict] = field(default_factory=list)       # {term, meaning}
    sent_emails: list[dict] = field(default_factory=list)     # E1: {date, to, subject, signal}
    priority_label: str = ""                                  # 🔴/🟡/🟢 + description
    key_themes: list[str] = field(default_factory=list)       # ### Theme heading titles / numbered list titles
    chat_people: list[str] = field(default_factory=list)      # Q5 participant names


# ---------------------------------------------------------------------------
# Scrape file parser
# ---------------------------------------------------------------------------

# Regex: detect table-format meeting rows
_TABLE_ROW = re.compile(
    r"\|\s*\d+\s*\|.*?\|\s*([^|]+?)\s*\|.*?\|\s*(\d+)\s*\|", re.IGNORECASE
)
# Regex: detect organizer in table row
_MTG_TABLE_FULL = re.compile(
    r"\|\s*\d+\s*\|.*?\|\s+([A-Z][^|]*?)\s*\|\s*([A-Z][^|]*?)\s*\|\s*(\d+)\s*\|",
    re.IGNORECASE,
)
# Regex: detect self-organizer marker (loaded from config, falls back to SELF)
# Users configure their own marker via user_profile.yaml → work.self_marker.
def _load_self_marker() -> str:
    """Load self-marker from user_profile.yaml, default to SELF."""
    try:
        from lib.config_loader import load_config  # noqa: PLC0415
        profile = load_config("user_profile")
        marker = profile.get("work", {}).get("self_marker", "SELF")
        return str(marker) if marker else "SELF"
    except Exception:
        return "SELF"


_DEFAULT_SELF_MARKER = _load_self_marker()
_SELF_ORGANIZER = re.compile(rf"(?:{re.escape(_DEFAULT_SELF_MARKER)})\s+(?:organizer|organized|org\.)", re.IGNORECASE)
# Regex: detect self-authored marker
_SELF_AUTHORED = re.compile(rf"(?:{re.escape(_DEFAULT_SELF_MARKER)})\s+authored", re.IGNORECASE)
_LEADERSHIP_DECK_LABEL = private_override("work_leadership_deck_label", "")
_LEADERSHIP_DECK = re.compile(rf"({re.escape(_LEADERSHIP_DECK_LABEL or 'Leadership')}\s+(?:deck|update|review|dry run|presentation|sync))", re.IGNORECASE)
# Regex: newsletter "Issue NN SENT"
_NEWSLETTER = re.compile(r"[Ii]ssue\s+(\d+)\s+SENT", re.IGNORECASE)
# Regex: Meeting count per week
_MTG_COUNT = re.compile(r"(\d+)\s+meetings?", re.IGNORECASE)
# Regex: attendee count (from "Attendees: N")
_ATTENDEES = re.compile(r"Attendees?[:\s]+(\d+)", re.IGNORECASE)
# Regex: table attendee column
_TABLE_ATTENDEE_COL = re.compile(r"\|\s*(\d+)\s*\|")
# Regex: person name (proper noun, 2 words, CamelCase)
_NAME_PATTERN = re.compile(r"\b([A-Z][a-z]+(?:\s+[A-Z][a-z]+)+)\b")
# Regex: meeting organizer from bullet format "Time: ... Organizer: X  Attendees: N"
_BULLET_ORGANIZER = re.compile(r"Organizer:\s+([A-Za-z ]+?)(?:\n|Attendees)", re.IGNORECASE)
_BULLET_ATTENDEES = re.compile(r"Attendees?:\s+(\d+)", re.IGNORECASE)
# Regex: file entries from Q6
_FILE_LINE = re.compile(r"\*\*([^*]+\.[a-zA-Z]{2,6})\*\*\s*\|?\s*([^|\n]*)", re.IGNORECASE)
# SharePoint URL pattern
_SHAREPOINT = re.compile(r"([A-Za-z0-9 &]+)\s+SharePoint", re.IGNORECASE)
# Regex: week header "# Week N — MMM DD–DD, YYYY"
_WEEK_HEADER = re.compile(r"# Week\s+(\d+)\s+[—–-]+\s+(.+?)$", re.MULTILINE)
# Regex: "Week range: " in frontmatter
_WEEK_RANGE = re.compile(r"Week range:\s+(.+?)$", re.MULTILINE)


def _safe_name(raw: str) -> str:
    """Normalize a person name: strip titles, trim."""
    raw = raw.strip()
    # Strip "(SELF)" etc.
    raw = re.sub(r"\s*\(.*?\)", "", raw)
    # Strip emoji and special chars
    raw = re.sub(r"[🟩🔒❌✅🔴]", "", raw)
    raw = raw.strip()
    # Reject if too short or all caps (likely abbreviation)
    if len(raw) < 4 or raw == raw.upper():
        return ""
    return raw


# Self-identification aliases — populated from user_profile.yaml during run_warm_start().
# Empty by default so no personal names are baked into the source code.
# Users configure these via /work bootstrap or user_profile.yaml (work.identity fields).
_SELF_ALIASES: frozenset[str] = frozenset()

# Self-tag used in scrape file organizer cells (e.g. "SELF").
# Set by run_warm_start() from user_profile.yaml. Empty = no self-tagged meetings.
_SELF_TAG: str = ""


def _is_self(name: str) -> bool:
    """Return True if *name* refers to the current Artha user (for self-exclusion from people graph)."""
    if not name:
        return False
    if _SELF_ALIASES:
        name_low = name.lower()
        return any(alias.lower() in name_low for alias in _SELF_ALIASES)
    if _SELF_TAG:
        return _SELF_TAG.lower() in name.lower()
    return False


# Known noise names to exclude from people graph.
# Generic terms are kept in source; employer-specific acronyms are loaded
# from user_profile.yaml → work.noise_names at init time.
_NOISE_NAMES_BASE = frozenset({
    "Azure", "Teams", "OneDrive", "SharePoint",
    "Attendees", "Organizer", "Notes", "Additional", "None", "Total",
    "Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday",
    "Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec",
    "Key Highlights", "Key Decisions", "Files", "Calendar Events",
    "Teams Chats", "Weekly", "Monthly", "Daily", "Standup", "Sync", "Meeting",
    "Update", "Review", "Discussion", "Session", "Intro", "Planning",
    "GA", "SLI", "SLO",
})


def _load_noise_names() -> frozenset[str]:
    """Merge base noise names with employer-specific noise names from config."""
    extra: set[str] = set()
    private_names = private_override("work_warm_start_noise_names", [])
    if isinstance(private_names, list):
        extra.update(n for n in private_names if isinstance(n, str) and n.strip())
    try:
        from lib.config_loader import load_config  # noqa: PLC0415
        profile = load_config("user_profile")
        work = profile.get("work", {})
        configured = work.get("noise_names", [])
        if isinstance(configured, list):
            extra.update(str(n) for n in configured if n)
    except Exception:
        pass  # Config unavailable — use base set only
    return _NOISE_NAMES_BASE | extra


_NOISE_NAMES = _load_noise_names()


def _is_noise_name(name: str) -> bool:
    parts = name.split()
    if len(parts) < 2:
        return True
    if any(p in _NOISE_NAMES for p in parts):
        return True
    for part in parts:
        if len(part) <= 2:
            return True
    return False


class ScrapeParser:
    """Parses a single work-scrape .md file into a ScrapeWeek."""

    def parse_file(self, path: Path) -> Optional[ScrapeWeek]:
        try:
            text = path.read_text(encoding="utf-8", errors="replace")
        except Exception:
            return None

        # Determine year/month/week from path: YYYY/MM-wN.md
        parts = path.parts
        year_part = next((p for p in parts if p.isdigit() and len(p) == 4), None)
        stem = path.stem  # e.g. "03-w2"
        stem_match = re.match(r"(\d{2})-(w\d+)", stem)
        if not year_part or not stem_match:
            return None

        year = int(year_part)
        month = int(stem_match.group(1))
        week_num = stem_match.group(2)

        # Extract week label and range from text
        week_label = ""
        week_range = ""
        wh = _WEEK_HEADER.search(text)
        if wh:
            week_label = f"Week {wh.group(1)}"
            week_range = wh.group(2).strip()
        wr = _WEEK_RANGE.search(text)
        if wr:
            week_range = wr.group(1).strip()

        week = ScrapeWeek(
            year=year, month=month, week_num=week_num,
            week_label=week_label, week_range=week_range
        )

        # Parse sections
        week.calendar_events = self._parse_calendar(text)
        week.teams_chats = self._parse_chats(text)
        week.files = self._parse_files(text)
        week.key_highlights = self._parse_highlights(text)
        week.key_decisions = self._parse_decisions(text)
        week.self_organized = [e for e in week.calendar_events if e.get("self_organizer")]
        week.new_people = self._parse_new_people(text)
        week.notable_emails = self._parse_emails(text)
        week.summary_text = self._parse_summary(text)
        week.authored_docs = self._parse_authored_docs(text)
        week.key_insights = self._parse_key_insights(text)
        week.new_terms = self._parse_new_terms(text)
        week.sent_emails = self._parse_sent_emails(text)
        week.priority_label = self._parse_priority(text)
        week.key_themes = self._parse_key_themes(text)
        week.chat_people = self._parse_chat_people(text)

        return week

    def _parse_calendar(self, text: str) -> list[dict]:
        events = []
        # Try table format first
        events.extend(self._parse_calendar_table(text))
        # Also capture bullet format
        events.extend(self._parse_calendar_bullets(text))
        return events

    def _parse_calendar_table(self, text: str) -> list[dict]:
        events = []
        # Match rows: | N | [emoji] Title | Organizer | Attendees(int) | ...
        # Column order: idx | title | organizer | attendee_count | time | notes
        pattern = re.compile(
            r"^\|\s*(\d+)\s*\|\s*[🟩❌✅]?\s*\*?\*?([^|*]+?)\*?\*?\s*\|\s*\*?\*?([A-Za-z ,.&'()\-]+?)\*?\*?\s*\|\s*(\d+)\s*\|",
            re.MULTILINE
        )
        for m in pattern.finditer(text):
            num, title, organizer, attendees = m.groups()
            title = title.strip().lstrip("*").rstrip("*").strip()
            organizer = organizer.strip()
            if not title or not organizer:
                continue
            # self_organizer: True if organizer matches the current user's aliases
            # (🟩 prefix in title also serves as a scrape-format self-organizer hint)
            self_org = _is_self(organizer) or "🟩" in title
            events.append({
                "title": title, "organizer": organizer,
                "attendee_count": int(attendees), "self_organizer": self_org,
            })
        return events

    def _parse_calendar_bullets(self, text: str) -> list[dict]:
        events = []
        # Bullet format: "- **Title** *(self organizer)*\n  Organizer: Name\n  Attendees: N"
        pattern = re.compile(
            r"-\s+\*\*([^*]+)\*\*.*?\n.*?Organizer:\s+([A-Za-z .]+?)(?:\n|$).*?Attendees?:\s+(\d+)",
            re.MULTILINE | re.DOTALL
        )
        for m in pattern.finditer(text):
            title, organizer, attendees = m.groups()
            title = title.strip()
            organizer = organizer.strip()
            self_org = _is_self(organizer)
            events.append({
                "title": title, "organizer": organizer,
                "attendee_count": int(attendees), "self_organizer": self_org,
            })
        return events

    def _parse_chats(self, text: str) -> list[dict]:
        chats = []
        # Q5 section
        q5_match = re.search(r"## Q5.*?(?=\n## |\Z)", text, re.DOTALL)
        if not q5_match:
            return chats
        q5 = q5_match.group(0)
        # Extract chat names and participants
        # Pattern: "- **Chat Name** (Person1, Person2, ...)" or "- **1:1 — SELF ↔ Name**"
        chat_pattern = re.compile(r"-\s+\*\*([^*]+)\*\*\s*\(([^)]+)\)", re.IGNORECASE)
        for m in chat_pattern.finditer(q5):
            chat_name, participants_str = m.groups()
            participants = [p.strip() for p in participants_str.split(",")]
            chats.append({"name": chat_name.strip(), "participants": participants})
        # Also direct 1:1 patterns
        oneonone_pattern = re.compile(r"\*\*(?:Direct Chat|1:1)[^*]*↔\s*([A-Z][A-Za-z ]+)\s*\*\*")
        for m in oneonone_pattern.finditer(q5):
            name = m.group(1).strip()
            if not _is_noise_name(name):
                chats.append({"name": f"1:1 with {name}", "participants": [name], "direct_1on1": True})
        return chats

    def _parse_files(self, text: str) -> list[dict]:
        files = []
        # Q6 section
        q6_match = re.search(r"## Q6.*?(?=\n## |\Z)", text, re.DOTALL)
        if not q6_match:
            return files
        q6 = q6_match.group(0)
        # Detect SharePoint sites mentioned
        sites = [m.group(1).strip() for m in _SHAREPOINT.finditer(q6)]
        # Detect files
        for m in _FILE_LINE.finditer(q6):
            fname, context = m.groups()
            fname = fname.strip()
            ext = fname.rsplit(".", 1)[-1].lower() if "." in fname else ""
            site = sites[0] if sites else ""
            files.append({
                "name": fname, "ext": ext,
                "context": context.strip(), "sharepoint_site": site
            })
        return files

    def _parse_highlights(self, text: str) -> list[str]:
        hl = []
        sec = re.search(r"## Key Highlights.*?(?=\n## |\Z)", text, re.DOTALL)
        if not sec:
            return hl
        for line in sec.group(0).splitlines():
            line = line.strip()
            if line.startswith("-") or (line.startswith("**") and "—" in line):
                hl.append(line.lstrip("- ").strip())
        return hl

    def _parse_decisions(self, text: str) -> list[str]:
        dec = []
        sec = re.search(r"## Key Decisions.*?(?=\n## |\Z)", text, re.DOTALL)
        if not sec:
            return dec
        for line in sec.group(0).splitlines():
            line = line.strip()
            if line.startswith("-") and len(line) > 5:
                dec.append(line.lstrip("- ").strip())
        return dec

    def _parse_new_people(self, text: str) -> list[dict]:
        """Parse ## New People * section — table or comma-list format."""
        people: list[dict] = []
        m = re.search(
            r"^## New People[^\n]*\n(.*?)(?=\n## |\Z)",
            text, re.DOTALL | re.MULTILINE
        )
        body = m.group(1) if m else ""
        # Table format: | Name | Context | Role (inferred) |
        table_pattern = re.compile(
            r"^\|\s*([A-Z][A-Za-z ,.'-]{2,45}?)\s*\|\s*([^|]{5,250}?)\s*\|\s*([^|]{3,120}?)\s*\|",
            re.MULTILINE
        )
        for row in table_pattern.finditer(body):
            name, context, role = row.groups()
            name = _safe_name(name)
            if not name or _is_noise_name(name) or _is_self(name):
                continue
            people.append({
                "name": name,
                "context": context.strip()[:200],
                "inferred_role": role.strip()[:100],
            })
        # Comma-list format: "New people: Name1, Name2, ..."
        # Search section body first; fall back to full text for headerless format
        if not people:
            search_text = body if body else text
            cl = re.search(r"New people[:\s]+([A-Za-z, .]+?)\.", search_text, re.IGNORECASE)
            if cl:
                for raw in cl.group(1).split(","):
                    name = _safe_name(raw)
                    if name and not _is_noise_name(name) and not _is_self(name):
                        people.append({"name": name, "context": "", "inferred_role": ""})
        return people

    def _parse_emails(self, text: str) -> list[dict]:
        """Parse Notable Emails table: | Subject | Key Content |"""
        emails: list[dict] = []
        m = re.search(
            r"### Notable Emails[^\n]*\n(.*?)(?=\n### |\n## |\Z)",
            text, re.DOTALL
        )
        if not m:
            return emails
        body = m.group(1)
        pattern = re.compile(
            r"^\|\s*(?!\s*-)([^|]{5,150}?)\s*\|\s*([^|]{5,350}?)\s*\|",
            re.MULTILINE
        )
        for row in pattern.finditer(body):
            subject, content = row.groups()
            subject = re.sub(r"\*", "", subject).strip()
            if not subject or subject.lower().startswith(("subject", "---", "-")):
                continue
            emails.append({
                "subject": subject[:120],
                "content": re.sub(r"\*", "", content).strip()[:280],
            })
        return emails

    def _parse_summary(self, text: str) -> str:
        """Parse ## Summary narrative paragraph."""
        m = re.search(r"^## Summary\n+(.*?)(?=\n## |\n---\n|\Z)", text, re.DOTALL | re.MULTILINE)
        if m:
            summary = m.group(1).strip()
            # Drop lines that are just frontmatter/headers
            lines = [l for l in summary.splitlines() if l.strip() and not l.startswith("#")]
            return " ".join(lines)[:600]
        return ""

    def _parse_authored_docs(self, text: str) -> list[dict]:
        """Find self-authored documents in Q6/file listing sections.

        Detects SELF or a configured marker followed by 'AUTHORED'.
        """
        docs: list[dict] = []
        seen: set[str] = set()
        # Build self-marker alternation from configured aliases + built-in placeholders
        aliases_part = "|".join(re.escape(a) for a in _SELF_ALIASES) if _SELF_ALIASES else ""
        tag_part = re.escape(_SELF_TAG) if _SELF_TAG else ""
        fallback = re.escape(_DEFAULT_SELF_MARKER)
        markers = "|".join(filter(None, [aliases_part, tag_part, fallback]))
        authored_re = rf"\b(?:{markers})\s+(?:authored|AUTHORED)\b"

        # Pattern A: **filename.ext** ... {SELF_MARKER} AUTHORED (table or prose)
        pat_a = re.compile(
            rf"\*\*([^*]+\.[a-zA-Z]{{2,6}})\*\*[^\n]*{authored_re}",
            re.IGNORECASE
        )
        for m in pat_a.finditer(text):
            name = m.group(1).strip()
            if name not in seen:
                seen.add(name)
                docs.append({"name": name})
        # Pattern B: numbered list  "2. **filename.ext** — ... {SELF_MARKER} AUTHORED"
        pat_b = re.compile(
            rf"\d+\.\s+\*\*([^*]+)\*\*[^\n]*{authored_re}",
            re.IGNORECASE
        )
        for m in pat_b.finditer(text):
            name = m.group(1).strip()
            if name not in seen:
                seen.add(name)
                docs.append({"name": name})
        return docs

    def _parse_key_insights(self, text: str) -> list[str]:
        """Parse ## Key Insights / Key Technical Signals / Key Observations bullets."""
        m = re.search(
            r"^## Key (?:Insights|Technical Signals|Observations)[^\n]*\n(.*?)(?=\n## |\Z)",
            text, re.DOTALL | re.MULTILINE | re.IGNORECASE
        )
        if not m:
            return []
        insights: list[str] = []
        for line in m.group(1).splitlines():
            line = line.strip()
            if line.startswith("-") and len(line) > 5:
                clean = re.sub(r"\*\*?", "", line.lstrip("- ").strip())
                if clean:
                    insights.append(clean[:250])
        return insights[:15]  # cap at 15 per week to avoid noise

    def _parse_new_terms(self, text: str) -> list[dict]:
        """Parse ## New Terms This Week table: | Term | Meaning |"""
        m = re.search(
            r"^## New Terms[^\n]*\n(.*?)(?=\n## |\Z)",
            text, re.DOTALL | re.MULTILINE | re.IGNORECASE
        )
        if not m:
            return []
        terms: list[dict] = []
        pattern = re.compile(
            r"^\|\s*\*?\*?([A-Za-z][^|*]{2,60}?)\*?\*?\s*\|\s*([^|]{5,300}?)\s*\|",
            re.MULTILINE
        )
        for row in pattern.finditer(m.group(1)):
            term, meaning = row.groups()
            term = term.strip()
            if term.lower().startswith(("term", "---", "-")):
                continue
            terms.append({
                "term": term[:80],
                "meaning": re.sub(r"\*", "", meaning).strip()[:200],
            })
        return terms

    def _parse_sent_emails(self, text: str) -> list[dict]:
        """Parse E1 Sent Email Enrichment table: | Date | To | Subject | Signal |"""
        m = re.search(
            r"^## Sent Email Enrichment.*?(?=\n## |\Z)",
            text, re.DOTALL | re.MULTILINE
        )
        if not m:
            return []
        body = m.group(0)
        emails: list[dict] = []
        pattern = re.compile(
            r"^\|\s*([A-Za-z]{3}\s+\w+\s*\d*)\s*\|\s*([^|]{3,80}?)\s*\|\s*([^|]{5,150}?)\s*\|\s*([^|]{5,350}?)\s*\|",
            re.MULTILINE
        )
        for row in pattern.finditer(body):
            date, to, subject, signal = row.groups()
            date = date.strip()
            if date.lower().startswith(("date", "---", "-")):
                continue
            emails.append({
                "date": date[:30],
                "to": re.sub(r"\*", "", to).strip()[:60],
                "subject": re.sub(r"\*", "", subject).strip()[:120],
                "signal": re.sub(r"\*", "", signal).strip()[:250],
            })
        return emails

    def _parse_priority(self, text: str) -> str:
        """Extract **Priority:** label from frontmatter."""
        m = re.search(r"\*\*Priority[:\*]+\*\*\s*(.{0,300})", text)
        if m:
            raw = m.group(1).strip().split("\n")[0]
            return raw[:250]
        return ""

    def _parse_key_themes(self, text: str) -> list[str]:
        """Extract theme titles from ## Key Themes section.

        Handles two formats:
        1. ### Heading format: '### Theme Title' (newer weeks)
        2. Numbered list format: '1. **Theme Title** — description' (older weeks)
        """
        m = re.search(
            r"^## Key Themes[^\n]*\n(.*?)(?=\n## |\Z)",
            text, re.DOTALL | re.MULTILINE | re.IGNORECASE
        )
        if not m:
            return []
        body = m.group(1)
        titles = []
        # Format 1: ### headings
        for line in body.splitlines():
            if line.startswith("###"):
                title = line.lstrip("#").strip()
                if title:
                    titles.append(title[:150])
        # Format 2: numbered list '1. **Title** — ...' (fallback when no ### found)
        if not titles:
            for match in re.finditer(
                r"^\d+\.\s+\*\*([^*\n]{5,120})\*\*", body, re.MULTILINE
            ):
                title = match.group(1).rstrip(":—- ").strip()
                if title:
                    titles.append(title[:150])
        return titles

    def _parse_chat_people(self, text: str) -> list[str]:
        """Extract participant names from Q5 Teams Chats section.

        Handles two formats:
        1. '- **Participants**: Name1, Name2, Name3' (structured chat blocks)
        2. '> **Name (date):**' quoted message format
        """
        m = re.search(
            r"^## .*(?:Teams Chat|Q5)[^\n]*\n(.*?)(?=\n## |\Z)",
            text, re.DOTALL | re.MULTILINE | re.IGNORECASE
        )
        if not m:
            return []
        body = m.group(0)
        names: list[str] = []
        seen: set[str] = set()

        def _add(name: str) -> None:
            name = name.strip().strip("*").strip()
            if not name or _is_noise_name(name) or _is_self(name):
                return
            key = name.lower()
            if key not in seen:
                seen.add(key)
                names.append(name)

        # Format 1: **Participants**: Name1, Name2, ...
        for pm in re.finditer(r"\*\*Participants\*\*:\s*(.{5,500})", body):
            raw = pm.group(1).split("\n")[0]
            # Strip trailing "and others" / "others"
            raw = re.sub(r",?\s*(?:and\s+)?others\.?\s*$", "", raw, flags=re.IGNORECASE).strip()
            for part in re.split(r",\s*", raw):
                part = part.strip().strip("*")
                if " " in part and len(part) > 4:
                    _add(part)

        # Format 2: quoted messages '> **Name (date):' or '> **Name:**'
        for qm in re.finditer(r">\s+\*\*([A-Z][A-Za-z .'-]{3,50})(?:\s+\([^)]{0,30}\))?:\*\*", body):
            _add(qm.group(1))

        return names


# ---------------------------------------------------------------------------
# Aggregator — builds canonical work objects from parsed weeks
# ---------------------------------------------------------------------------

# Known project signal words (appear in meeting titles / file names).
# Keys are lowercase signal words; values are display names used in work-state output.
_PROJECT_SIGNALS: dict[str, str] = {
    "infra": "Infrastructure Program",
    "deployment": "Deployment Program",
    "reliability": "Reliability Program",
    "automation": "Automation Program",
}

# Known manager chain — populated from bootstrap interview or user_profile.yaml
# Defaults are empty; users set these during /work bootstrap
_KNOWN_MANAGERS: set[str] = set()
_KNOWN_SKIP_LEVELS: set[str] = set()
_KNOWN_DIRECT_REPORTS: set[str] = set()


class WarmStartAggregator:
    """Aggregates ScrapeWeek records into canonical work objects."""

    def __init__(self) -> None:
        self.project_signals = _PROJECT_SIGNALS.copy()
        private_signals = private_override("work_warm_start_project_signals", {})
        if isinstance(private_signals, dict):
            self.project_signals.update(
                (signal, name) for signal, name in private_signals.items()
                if isinstance(signal, str) and signal and isinstance(name, str) and name
            )
        self.people: dict[str, PersonRecord] = {}  # lowered_name → record
        self.projects: dict[str, ProjectRecord] = {}
        self.career_evidence: list[CareerEvidenceItem] = []
        self.recurring_meetings: dict[str, RecurringMeeting] = {}
        self.sources: dict[str, SourceRecord] = {}
        self.decisions: list[dict] = []       # {date, week_label, description}
        self.notable_emails: list[dict] = []  # {week_id, week_label, subject, content}
        self.week_summaries: list[dict] = []  # {week_id, week_label, text}
        self.key_insights: list[dict] = []    # {week_id, week_label, bullet}
        self.glossary: dict[str, dict] = {}   # term → {meaning, first_seen}
        self.sent_emails: list[dict] = []     # {week_id, ...E1 columns}
        self.critical_weeks: list[dict] = []  # {week_id, label, priority}
        self.key_theme_titles: list[dict] = [] # {week_id, title}
        self._week_labels: list[str] = []
        self.calendar_events_count = 0

    def process_week(self, week: ScrapeWeek) -> None:
        week_id = f"{week.year}/{week.month:02d}-{week.week_num}"
        self._week_labels.append(week_id)
        self.calendar_events_count += len(week.calendar_events)

        # --- People from calendar events ---
        for event in week.calendar_events:
            organizer = event.get("organizer", "")
            if organizer and not _is_self(organizer) and not _is_noise_name(organizer):
                p = self._get_person(organizer, week_id)
                p.meetings_together += 1
                p.organized_for_me += (1 if not event.get("self_organizer") else 0)
                # Classify known roles
                self._classify_person(p)
            # Record all projects mentioned in event titles
            title = event.get("title", "")
            for sig, proj_name in self.project_signals.items():
                if sig in title.lower():
                    proj = self._get_project(sig, proj_name, week_id)
                    proj.meeting_count += 1
                    proj.last_week = week_id

        # --- People from self-organized meetings ---
        for event in week.self_organized:
            title = event.get("title", "")
            att_count = event.get("attendee_count", 0)
            # Self-organized → career evidence → career evidence
            self.career_evidence.append(CareerEvidenceItem(
                date=week_id, week=week.week_label,
                event_type="organized_meeting",
                description=f"Organized: {title}",
                attendee_count=att_count,
                impact_signal="high" if att_count >= 20 else ("medium" if att_count >= 5 else "low"),
            ))

        # --- New People → enrich people graph with inferred roles ---
        for person in week.new_people:
            name = person["name"]
            if name and not _is_noise_name(name) and not _is_self(name):
                p = self._get_person(name, week_id)
                if person.get("inferred_role") and not p.inferred_role:
                    p.inferred_role = person["inferred_role"]
                if person.get("context") and not p.inferred_role:
                    p.inferred_role = person["context"][:80]

        # --- Key Decisions ---
        for dec in week.key_decisions:
            self.decisions.append({
                "date": week_id,
                "week_label": week.week_label,
                "description": dec[:300],
            })

        # --- Notable Emails ---
        for email in week.notable_emails:
            self.notable_emails.append({
                "week_id": week_id,
                "week_label": week.week_label,
                **email,
            })

        # --- Week Summary → work-notes ---
        if week.summary_text:
            self.week_summaries.append({
                "week_id": week_id,
                "week_label": week.week_label,
                "text": week.summary_text,
            })

        # --- Authored docs → career evidence ---
        for doc in week.authored_docs:
            self.career_evidence.append(CareerEvidenceItem(
                date=week_id, week=week.week_label,
                event_type="authored",
                description=f"Authored: {doc['name']}",
                impact_signal="medium",
            ))

        # --- Career evidence from highlights ---
        for hl in week.key_highlights:
            hl_clean = re.sub(r"[*🟩🔒❌✅]", "", hl).strip()
            # Leadership presentations
            if _LEADERSHIP_DECK.search(hl):
                self.career_evidence.append(CareerEvidenceItem(
                    date=week_id, week=week.week_label,
                    event_type="lt_deck",
                    description=hl_clean[:200],
                    impact_signal="high",
                ))
            # Newsletter
            nl_match = _NEWSLETTER.search(hl)
            if nl_match:
                self.career_evidence.append(CareerEvidenceItem(
                    date=week_id, week=week.week_label,
                    event_type="newsletter",
                    description=f"Issue {nl_match.group(1)} published: {hl_clean[:150]}",
                    impact_signal="medium",
                ))
            # Self-authored (marker: SELF AUTHORED or configured via _SELF_ALIASES)
            if _SELF_AUTHORED.search(hl) or any(
                (a + " authored") in hl.lower() for a in _SELF_ALIASES
            ):
                self.career_evidence.append(CareerEvidenceItem(
                    date=week_id, week=week.week_label,
                    event_type="authored",
                    description=hl_clean[:200],
                    impact_signal="medium",
                ))
            # People mentioned in highlights → signal high-visibility connections
            for m in _NAME_PATTERN.finditer(hl):
                name = m.group(0).strip()
                if not _is_noise_name(name) and not _is_self(name):
                    p = self._get_person(name, week_id)
                    p.meetings_together += 0  # don't double-count, just ensure record

        # --- Files → sources ---
        for f in week.files:
            fname = f.get("name", "")
            if not fname:
                continue
            key = fname.lower()
            if key not in self.sources:
                self.sources[key] = SourceRecord(
                    name=fname, location=f.get("context", ""),
                    file_type=f.get("ext", ""),
                    context=f.get("context", ""),
                    last_seen_week=week_id,
                    sharepoint_site=f.get("sharepoint_site", ""),
                )
            else:
                self.sources[key].last_seen_week = week_id

        # --- Recurring meeting detection ---
        for event in week.calendar_events:
            title_raw = event.get("title", "")
            title_key = re.sub(r"\s+", " ", title_raw.lower()).strip()
            if not title_key:
                continue
            if title_key not in self.recurring_meetings:
                self.recurring_meetings[title_key] = RecurringMeeting(
                    title_pattern=title_raw, organizer=event.get("organizer", ""),
                    typical_attendees=event.get("attendee_count", 0),
                    typical_time="", day_of_week="",
                    first_week=week_id, last_week=week_id,
                    occurrence_count=1, self_is_organizer=event.get("self_organizer", False),
                )
            else:
                rm = self.recurring_meetings[title_key]
                rm.last_week = week_id
                rm.occurrence_count += 1
                rm.typical_attendees = max(rm.typical_attendees, event.get("attendee_count", 0))

        # --- Key Insights / Technical Signals ---
        for bullet in week.key_insights:
            self.key_insights.append({
                "week_id": week_id,
                "week_label": week.week_label,
                "bullet": bullet,
            })

        # --- New Terms / Glossary ---
        for entry in week.new_terms:
            key = entry["term"].lower().strip()
            if key not in self.glossary:
                self.glossary[key] = {
                    "term": entry["term"],
                    "meaning": entry["meaning"],
                    "first_seen": week_id,
                }

        # --- E1 Sent Emails ---
        for email in week.sent_emails:
            self.sent_emails.append({"week_id": week_id, **email})

        # --- Priority label → critical weeks ---
        if week.priority_label:
            emoji = "🔴" if "🔴" in week.priority_label else ("🟡" if "🟡" in week.priority_label else "🟢")
            self.critical_weeks.append({
                "week_id": week_id,
                "week_label": week.week_label,
                "priority": emoji,
                "label": week.priority_label[:200],
            })

        # --- Key Themes titles ---
        for title in week.key_themes:
            self.key_theme_titles.append({
                "week_id": week_id,
                "title": title,
            })

        # --- Chat people (Q5 participants + quoted-message authors) ---
        for name in week.chat_people:
            p = self._get_person(name, week_id)
            p.direct_chat_count += 1

    def _get_person(self, name: str, week_id: str) -> PersonRecord:
        key = name.lower().strip()
        if key not in self.people:
            self.people[key] = PersonRecord(name=name, first_seen_week=week_id)
        p = self.people[key]
        p.last_seen_week = week_id
        return p

    def _classify_person(self, p: PersonRecord) -> None:
        low = p.name.lower()
        if any(m in low for m in _KNOWN_MANAGERS):
            p.is_manager = True
        if any(m in low for m in _KNOWN_SKIP_LEVELS):
            p.is_skip_level = True
        if any(m in low for m in _KNOWN_DIRECT_REPORTS):
            p.is_direct_report = True

    def _get_project(self, key: str, name: str, week_id: str) -> ProjectRecord:
        if key not in self.projects:
            self.projects[key] = ProjectRecord(name=name, first_week=week_id, last_week=week_id)
        return self.projects[key]

    def top_people(self, n: int = 60) -> list[PersonRecord]:
        """Return top N people by relationship score."""
        scored = sorted(
            [p for p in self.people.values() if p.meetings_together > 0 or p.is_manager or p.is_skip_level or p.is_direct_report],
            key=lambda p: (int(p.is_manager) * 1000 + int(p.is_skip_level) * 500 + int(p.is_direct_report) * 800 + p.relationship_score),
            reverse=True,
        )
        return scored[:n]

    def top_projects(self) -> list[ProjectRecord]:
        return sorted(self.projects.values(), key=lambda p: p.meeting_count, reverse=True)

    def top_recurring_meetings(self, min_occurrences: int = 3) -> list[RecurringMeeting]:
        return sorted(
            [rm for rm in self.recurring_meetings.values() if rm.occurrence_count >= min_occurrences],
            key=lambda rm: rm.occurrence_count, reverse=True,
        )[:30]

    def top_sources(self) -> list[SourceRecord]:
        # Filter to shared/work files (non-personal)
        personal_keywords = {"insurance", "health", "dental", "benefits", "kids", "school"}
        extra = private_override("work_warm_start_personal_source_terms", [])
        if isinstance(extra, list):
            personal_keywords.update(term.strip().lower() for term in extra
                                     if isinstance(term, str) and term.strip())
        filtered = [s for s in self.sources.values()
                    if not any(pk in s.name.lower() for pk in personal_keywords)]
        return sorted(filtered, key=lambda s: s.last_seen_week, reverse=True)[:40]


# ---------------------------------------------------------------------------
# State file writers
# ---------------------------------------------------------------------------

def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


@writer_fence()
def _atomic_write(path: Path, content: str) -> None:
    require_active_installation(path)
    work_publication.publish_text(path, content, legacy=lambda: _legacy_atomic_write(path, content))


def _legacy_atomic_write(path: Path, content: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    try:
        tmp.write_text(content, encoding="utf-8")
        tmp.replace(path)
    except Exception:
        if tmp.exists():
            tmp.unlink(missing_ok=True)
        raise


@writer_fence()
def write_work_people(agg: WarmStartAggregator, state_dir: Path) -> None:
    _write_work_people(agg, state_dir, partial(_apply_redact, keywords=_load_redact_keywords()))


def _write_work_people(agg: WarmStartAggregator, state_dir: Path, redact: Callable[[str], str]) -> None:
    require_active_installation(state_dir)
    people = agg.top_people(60)
    now = _now_iso()

    lines = [
        "---",
        "schema_version: \"1.0\"",
        "domain: work-people",
        f"last_updated: \"{now}\"",
        "work_os: true",
        "generated_by: work_warm_start",
        "encrypted: true",
        "vault_key: work",
        "warm_start_import: true",
        f"total_contacts: {len(people)}",
        "---",
        "",
        "# Work People — Collaboration Graph",
        "",
        f"*Warm-start import: {len(agg._week_labels)} weeks processed "
        f"({agg._week_labels[0] if agg._week_labels else '?'} → "
        f"{agg._week_labels[-1] if agg._week_labels else '?'})*",
        "",
        "## Manager Chain",
        "",
    ]

    tier0 = [p for p in people if p.tier == "tier-0"]
    tier1 = [p for p in people if p.tier == "tier-1"]
    tier2_plus = [p for p in people if p.tier in ("tier-2", "tier-3")]

    for p in tier0:
        role = "Manager" if p.is_manager else ("Skip-level" if p.is_skip_level else "Direct Report")
        lines.append(f"- **{redact(p.name)}** — {role}")
        lines.append(f"  - Meetings together: {p.meetings_together} | First seen: {p.first_seen_week} | Last: {p.last_seen_week}")
        lines.append("")

    lines += [
        "## Tier-1 Stakeholders (High Collaboration)",
        "",
    ]
    for p in tier1[:20]:
        role_note = f" | {redact(p.inferred_role)}" if p.inferred_role else ""
        lines.append(f"- **{redact(p.name)}** (score: {p.relationship_score:.0f}){role_note}")
        lines.append(f"  - Meetings: {p.meetings_together} | First: {p.first_seen_week} | Last: {p.last_seen_week}")
        lines.append("")

    lines += [
        "## Tier-2 Stakeholders (Regular Contact)",
        "",
    ]
    for p in tier2_plus[:30]:
        role_note = f" — {redact(p.inferred_role)}" if p.inferred_role else ""
        lines.append(f"- **{redact(p.name)}** (meetings: {p.meetings_together}){role_note}")
        lines.append(f"  - First: {p.first_seen_week} | Last: {p.last_seen_week}")
    lines.append("")

    _atomic_write(state_dir / "work-people.md", "\n".join(lines))


@writer_fence()
def write_work_projects(agg: WarmStartAggregator, state_dir: Path) -> None:
    _write_work_projects(agg, state_dir, partial(_apply_redact, keywords=_load_redact_keywords()))


def _write_work_projects(agg: WarmStartAggregator, state_dir: Path, redact: Callable[[str], str]) -> None:
    require_active_installation(state_dir)
    projects = agg.top_projects()
    now = _now_iso()

    lines = [
        "---",
        "schema_version: \"1.0\"",
        "domain: work-projects",
        f"last_updated: \"{now}\"",
        "work_os: true",
        "generated_by: work_warm_start",
        "warm_start_import: true",
        f"total_projects: {len(projects)}",
        "---",
        "",
        "# Work Projects — Program Portfolio",
        "",
        f"*Warm-start import. {len(agg._week_labels)} weeks of signal.*",
        "",
    ]

    for proj in projects:
        status = "active" if proj.last_week >= (agg._week_labels[-5] if len(agg._week_labels) >= 5 else "") else "historical"
        lines.append(f"## {redact(proj.name)}")
        lines.append(f"- Status: {status}")
        lines.append(f"- Meeting signal count: {proj.meeting_count} meetings referenced")
        lines.append(f"- First observed: {proj.first_week} | Last observed: {proj.last_week}")
        lines.append("")

    _atomic_write(state_dir / "work-projects.md", "\n".join(lines))


@writer_fence()
def write_work_career(agg: WarmStartAggregator, state_dir: Path) -> None:
    _write_work_career(agg, state_dir, partial(_apply_redact, keywords=_load_redact_keywords()))


def _write_work_career(agg: WarmStartAggregator, state_dir: Path, redact: Callable[[str], str]) -> None:
    require_active_installation(state_dir)
    evidence = agg.career_evidence
    now = _now_iso()

    presentation_signals = f"{_LEADERSHIP_DECK_LABEL}-deck signals" if _LEADERSHIP_DECK_LABEL else "leadership presentation signals"
    deck_heading = (
        f"## {_LEADERSHIP_DECK_LABEL} Deck & Leadership Visibility"
        if _LEADERSHIP_DECK_LABEL else "## Leadership Presentations & Visibility"
    )

    # Deduplicate organized_meeting (presentations and newsletters are more distinctive)
    lt_items = [e for e in evidence if e.event_type == "lt_deck"]
    nl_items = [e for e in evidence if e.event_type == "newsletter"]
    authored_items = [e for e in evidence if e.event_type == "authored"]
    org_high = [e for e in evidence if e.event_type == "organized_meeting" and e.impact_signal == "high"]
    org_med = [e for e in evidence if e.event_type == "organized_meeting" and e.impact_signal == "medium"]

    lines = [
        "---",
        "schema_version: \"1.0\"",
        "domain: work-career",
        f"last_updated: \"{now}\"",
        "work_os: true",
        "generated_by: work_warm_start",
        "encrypted: true",
        "vault_key: work",
        "warm_start_import: true",
        f"total_evidence_items: {len(lt_items) + len(nl_items) + len(authored_items) + len(org_high)}",
        "---",
        "",
        "# Work Career Evidence",
        "",
        f"*Warm-start import: {len(agg._week_labels)} weeks processed. "
        f"Evidence items: {len(evidence)} total, {len(lt_items)} {presentation_signals}, "
        f"{len(nl_items)} newsletter signals, {len(org_high)} high-impact meetings organized.*",
        "",
        deck_heading,
        "",
    ]

    for e in sorted(lt_items, key=lambda x: x.date)[-20:]:
        lines.append(f"- [{e.week}] {redact(e.description)[:180]}")
    lines.append("")

    lines += ["## Newsletters Published", ""]
    for e in sorted(nl_items, key=lambda x: x.date):
        lines.append(f"- [{e.week}] {redact(e.description)[:180]}")
    lines.append("")

    lines += ["## Authored Documents & Key Assets", ""]
    for e in sorted(authored_items, key=lambda x: x.date)[-15:]:
        lines.append(f"- [{e.week}] {redact(e.description)[:180]}")
    lines.append("")

    lines += ["## High-Impact Meetings Organized (20+ attendees)", ""]
    seen = set()
    for e in sorted(org_high, key=lambda x: x.attendee_count, reverse=True)[:30]:
        key = e.description[:60]
        if key not in seen:
            seen.add(key)
            lines.append(f"- [{e.week}] {redact(e.description)[:140]} ({e.attendee_count} attendees)")
    lines.append("")

    lines += ["## Program Ownership (from scrape context)", ""]
    lines += [
        "_Program ownership is detected from meeting signals and document references during warm-start import._",
        "_Run `/work bootstrap` to populate your program portfolio, or edit `state/work/work-career.md` directly._",
        "",
    ]

    # Critical Weeks log — weeks flagged 🔴 CRITICAL in scrape frontmatter
    critical = [w for w in agg.critical_weeks if "\U0001f534" in w["priority"]]
    lines += [
        f"## High-Priority Weeks (🔴 CRITICAL — {len(critical)} weeks)",
        "",
        "_Weeks marked CRITICAL in scrape frontmatter. Useful for performance evidence._",
        "",
        "| Week | Highlights |",
        "|------|-----------|",
    ]
    for w in critical:
        label = w["label"].replace("🔴", "").replace("CRITICAL", "").replace("—", "").strip()
        label = label.replace("|", "\u2013")[:200]
        lines.append(f"| {w['week_id']} | {redact(label)} |")
    lines.append("")

    _atomic_write(state_dir / "work-career.md", "\n".join(lines))


@writer_fence()
def write_work_calendar(agg: WarmStartAggregator, state_dir: Path) -> None:
    _write_work_calendar(agg, state_dir, partial(_apply_redact, keywords=_load_redact_keywords()))


def _write_work_calendar(agg: WarmStartAggregator, state_dir: Path, redact: Callable[[str], str]) -> None:
    require_active_installation(state_dir)
    recurring = agg.top_recurring_meetings(min_occurrences=5)
    now = _now_iso()
    n_weeks = len(agg._week_labels)

    lines = [
        "---",
        "schema_version: \"1.0\"",
        "domain: work-calendar",
        f"last_updated: \"{now}\"",
        "work_os: true",
        "generated_by: work_warm_start",
        "warm_start_import: true",
        f"weeks_of_history: {n_weeks}",
        f"recurring_meetings_5plus: {len(recurring)}",
        "---",
        "",
        "# Work Calendar — Meeting Patterns",
        "",
        f"*Warm-start import: {n_weeks} weeks of calendar history.*",
        "",
        "## Baseline Meeting Load",
        "",
        f"- **Calendar entries imported**: {agg.calendar_events_count}",
        "- Run `/work refresh` to evaluate meeting load and boundary health from current events.",
        "",
        "## Recurring Meetings (5+ occurrences)",
        "",
    ]

    for rm in recurring[:30]:
        self_note = " *(self-organized)*" if rm.self_is_organizer else ""
        lines.append(f"### {redact(rm.title_pattern)}{self_note}")
        lines.append(f"- Organizer: {redact(rm.organizer)}")
        lines.append(f"- Observed {rm.occurrence_count}× | Typical attendees: {rm.typical_attendees}")
        lines.append(f"- Active: {rm.first_week} → {rm.last_week}")
        lines.append("")

    _atomic_write(state_dir / "work-calendar.md", "\n".join(lines))


@writer_fence()
def write_work_sources(agg: WarmStartAggregator, state_dir: Path) -> None:
    _write_work_sources(agg, state_dir, partial(_apply_redact, keywords=_load_redact_keywords()))


def _write_work_sources(agg: WarmStartAggregator, state_dir: Path, redact: Callable[[str], str]) -> None:
    require_active_installation(state_dir)
    sources = agg.top_sources()
    now = _now_iso()

    lines = [
        "---",
        "schema_version: \"1.0\"",
        "domain: work-sources",
        f"last_updated: \"{now}\"",
        "work_os: true",
        "generated_by: work_warm_start",
        "warm_start_import: true",
        f"total_sources: {len(sources)}",
        "---",
        "",
        "# Work Sources — Data & Document Registry",
        "",
        f"*Warm-start import: {len(sources)} work files/sources identified from history.*",
        "",
        "## SharePoint Sites",
        "",
        "_SharePoint sites are detected from document references during warm-start import._",
        "",
        "## Frequently Referenced Documents",
        "",
    ]

    # Group by file type
    pptx = [s for s in sources if s.file_type == "pptx"][:10]
    docx = [s for s in sources if s.file_type == "docx"][:10]
    xlsx = [s for s in sources if s.file_type in ("xlsx", "xls")][:10]
    other = [s for s in sources if s.file_type not in ("pptx", "docx", "xlsx", "xls")][:5]

    if pptx:
        lines += ["### Presentations (.pptx)", ""]
        for s in pptx:
            lines.append(f"- **{redact(s.name)}** | {redact(s.sharepoint_site) or 'SharePoint'} | Last: {s.last_seen_week}")
        lines.append("")

    if docx:
        lines += ["### Documents (.docx)", ""]
        for s in docx:
            lines.append(f"- **{redact(s.name)}** | {redact(s.sharepoint_site) or 'SharePoint'} | Last: {s.last_seen_week}")
        lines.append("")

    if xlsx:
        lines += ["### Spreadsheets (.xlsx)", ""]
        for s in xlsx:
            lines.append(f"- **{redact(s.name)}** | {redact(s.sharepoint_site) or 'SharePoint'} | Last: {s.last_seen_week}")
        lines.append("")

    _atomic_write(state_dir / "work-sources.md", "\n".join(lines))


@writer_fence()
def write_work_decisions(agg: WarmStartAggregator, state_dir: Path) -> None:
    _write_work_decisions(agg, state_dir, partial(_apply_redact, keywords=_load_redact_keywords()))


def _write_work_decisions(agg: WarmStartAggregator, state_dir: Path, redact: Callable[[str], str]) -> None:
    require_active_installation(state_dir)
    decisions = agg.decisions
    now = _now_iso()
    lines = [
        "---",
        "schema_version: \"1.0\"",
        "domain: work-decisions",
        f"last_updated: \"{now}\"",
        "sensitivity: standard",
        "encrypted: false",
        "work_os: true",
        "generated_by: work_warm_start",
        "warm_start_import: true",
        f"decision_count: {len(decisions)}",
        "---",
        "",
        "# Work Decisions \u2014 Work OS State",
        "",
        "<!-- pii-guard: apply-redact-keywords -->",
        "",
        f"*Warm-start import: {len(decisions)} key decision items from {len(agg._week_labels)} weeks of history.*",
        "",
        "## Historical Key Decisions",
        "",
    ]
    for d in decisions:
        lines.append(f"### [{d['date']}] {d['week_label']}")
        lines.append(f"- {redact(d['description'])}")
        lines.append("")
    if not decisions:
        lines.append("_No decisions found in scrape history. Populated by /work decide post-meeting capture._")
        lines.append("")
    lines += [
        "## Active Decisions (Live)",
        "",
        "_Populated by /work decide and /work notes post-meeting capture workflow (\u00a714.5)._",
    ]
    _atomic_write(state_dir / "work-decisions.md", "\n".join(lines))


@writer_fence()
def write_work_comms(agg: WarmStartAggregator, state_dir: Path) -> None:
    _write_work_comms(agg, state_dir, partial(_apply_redact, keywords=_load_redact_keywords()))


def _write_work_comms(agg: WarmStartAggregator, state_dir: Path, redact: Callable[[str], str]) -> None:
    require_active_installation(state_dir)
    emails = agg.notable_emails
    sent = agg.sent_emails
    now = _now_iso()
    lines = [
        "---",
        "schema_version: \"1.0\"",
        "domain: work-comms",
        f"last_updated: \"{now}\"",
        "sensitivity: elevated",
        "encrypted: false",
        "work_os: true",
        "generated_by: work_warm_start",
        "warm_start_import: true",
        f"notable_emails_imported: {len(emails)}",
        f"sent_emails_imported: {len(sent)}",
        "---",
        "",
        "# Work Comms \u2014 Work OS State",
        "",
        "<!-- pii-guard: apply-redact-keywords -->",
        "<!-- DLP note: subject + summary only \u2014 no email bodies stored. -->",
        "<!-- Note: this is the canonical Work OS state file in state/work/.",
        "     Single source of truth — shared by Work OS and personal catch-up. -->",
        "",
        "## Data Freshness",
        "last_refresh: null",
        "staleness_warning: false",
        "",
        "## Action Required",
        "",
        "| Priority | Sender | Subject (truncated) | Age | Channel |",
        "|----------|--------|---------------------|-----|---------||",
        "| \u2014 | \u2014 | No live data yet | \u2014 | \u2014 |",
        "",
        "## Pending (awaiting others' response)",
        "",
        "_Populated by /work refresh via MS Graph connector._",
        "",
        f"## Historical Notable Emails (Warm-Start: {len(emails)} items)",
        "",
        "| Week | Subject | Key Content |",
        "|------|---------|-------------|",
    ]
    for e in emails:
        subj = redact(e["subject"]).replace("|", "\u2013")
        content = redact(e["content"]).replace("|", "\u2013")
        lines.append(f"| {e['week_id']} | {subj} | {content} |")
    if not emails:
        lines.append("| \u2014 | No notable emails extracted | \u2014 |")
    lines.append("")

    # E1 Sent Emails section
    lines += [
        f"## Sent Email Signals — E1 Enrichment ({len(sent)} items from {len(set(e['week_id'] for e in sent))} weeks)",
        "",
        "| Week | Date | To | Subject | Signal |",
        "|------|------|----|---------|--------|",
    ]
    for e in sent:
        to = redact(e["to"]).replace("|", "\u2013")
        subj = redact(e["subject"]).replace("|", "\u2013")
        signal = redact(e["signal"]).replace("|", "\u2013")[:120]
        lines.append(f"| {e['week_id']} | {e['date']} | {to} | {subj} | {signal} |")
    if not sent:
        lines.append("| \u2014 | \u2014 | \u2014 | No sent email data | \u2014 |")
    lines.append("")
    _atomic_write(state_dir / "work-comms.md", "\n".join(lines))


@writer_fence()
def write_work_notes(agg: WarmStartAggregator, state_dir: Path) -> None:
    _write_work_notes(agg, state_dir, partial(_apply_redact, keywords=_load_redact_keywords()))


def _write_work_notes(agg: WarmStartAggregator, state_dir: Path, redact: Callable[[str], str]) -> None:
    require_active_installation(state_dir)
    summaries = agg.week_summaries
    insights = agg.key_insights
    glossary = sorted(agg.glossary.values(), key=lambda x: x["term"].lower())
    now = _now_iso()
    lines = [
        "---",
        "schema_version: \"1.0\"",
        "domain: work-notes",
        f"last_updated: \"{now}\"",
        "sensitivity: standard",
        "encrypted: false",
        "work_os: true",
        "generated_by: work_warm_start",
        "warm_start_import: true",
        f"summary_weeks: {len(summaries)}",
        f"technical_insight_items: {len(insights)}",
        f"glossary_terms: {len(glossary)}",
        f"key_theme_weeks: {len(set(t['week_id'] for t in agg.key_theme_titles))}",
        "---",
        "",
        "# Work Notes \u2014 Work OS State",
        "",
        "<!-- pii-guard: apply-redact-keywords -->",
        "<!-- Stores user-authored meeting summaries, post-meeting captures, and",
        "     document activity. NEVER stores raw meeting transcripts or email bodies. -->",
        "",
        "## Data Freshness",
        "last_refresh: null",
        "staleness_warning: false",
        "",
        "## Recent Document Activity (last 7 days)",
        "",
        "| Title | Type | Modified | Modified By | Context |",
        "|-------|------|----------|------------|---------||",
        "| \u2014 | \u2014 | \u2014 | \u2014 | No live data yet |",
        "",
        "## Post-Meeting Captures",
        "",
        "_Populated by /work notes <meeting-id> post-meeting capture workflow (\u00a77.4)._",
        "",
        f"## Weekly Summaries (Warm-Start: {len(summaries)} weeks)",
        "",
    ]
    for s in summaries:
        lines.append(f"### [{s['week_id']}] {s['week_label']}")
        lines.append("")
        lines.append(redact(s["text"]))
        lines.append("")
    if not summaries:
        lines.append("_No week summaries found in scrape history._")
        lines.append("")

    # Technical Intelligence Log — Key Insights/Signals across imported weeks
    lines += [
        f"## Technical Intelligence Log ({len(insights)} items from {len(set(i['week_id'] for i in insights))} weeks)",
        "",
        "_Key technical signals extracted from weekly Key Insights / Technical Signals sections._",
        "",
    ]
    # Group by week_id, last 60 weeks (most recent first)
    by_week: dict = defaultdict(list)
    for item in insights:
        by_week[item["week_id"]].append(item["bullet"])
    for wid in sorted(by_week.keys(), reverse=True)[:60]:
        lines.append(f"**[{wid}]**")
        for bullet in by_week[wid][:8]:
            lines.append(f"- {redact(bullet)}")
        lines.append("")

    # Domain Glossary
    lines += [
        f"## Domain Glossary ({len(glossary)} terms)",
        "",
        "| Term | Definition | First Seen |",
        "|------|-----------|------------|",
    ]
    for entry in glossary[:200]:
        term = redact(entry["term"]).replace("|", "\u2013")
        meaning = redact(entry["meaning"]).replace("|", "\u2013")
        lines.append(f"| **{term}** | {meaning} | {entry['first_seen']} |")
    lines.append("")

    # Key Themes History — weekly topic threads grouped by week
    themes = agg.key_theme_titles
    if themes:
        by_week_themes: dict = defaultdict(list)
        for t in themes:
            by_week_themes[t["week_id"]].append(redact(t["title"]))
        lines += [
            f"## Key Themes History ({len(set(t['week_id'] for t in themes))} weeks)",
            "",
        ]
        for wid in sorted(by_week_themes.keys(), reverse=True):
            lines.append(f"**[{wid}]** " + " · ".join(by_week_themes[wid]))
        lines.append("")

    _atomic_write(state_dir / "work-notes.md", "\n".join(lines))


@writer_fence()
def write_work_summary(agg: WarmStartAggregator, state_dir: Path) -> None:
    require_active_installation(state_dir)
    now = _now_iso()
    n_weeks = len(agg._week_labels)
    last_week = agg._week_labels[-1] if agg._week_labels else "unknown"
    n_people = len(agg.top_people(60))
    n_projects = len(agg.top_projects())
    n_evidence = len(agg.career_evidence)

    lines = [
        "---",
        "schema_version: \"1.0\"",
        "domain: work-summary",
        f"last_updated: \"{now}\"",
        "work_os: true",
        "generated_by: work_warm_start",
        "warm_start: true",
        f"weeks_imported: {n_weeks}",
        f"last_imported_week: \"{last_week}\"",
        "---",
        "",
        "# Work Summary",
        "",
        "> **Status**: Warm-start import complete. Live connector refresh required to update.",
        "> Run `/work refresh` to pull live data from Microsoft Graph + WorkIQ.",
        "",
        "## Import Stats",
        "",
        f"- Weeks processed: **{n_weeks}**",
        f"- People in graph: **{n_people}**",
        f"- Projects tracked: **{n_projects}**",
        f"- Career evidence items: **{n_evidence}**",
        f"- Recurring meetings detected: **{len(agg.top_recurring_meetings(5))}**",
        f"- Notable emails captured: **{len(agg.notable_emails)}**",
        f"- Sent email signals (E1): **{len(agg.sent_emails)}**",
        f"- Key decisions captured: **{len(agg.decisions)}**",
        f"- Week summaries (notes): **{len(agg.week_summaries)}**",
        f"- Technical insight items: **{len(agg.key_insights)}**",
        f"- Glossary terms: **{len(agg.glossary)}**",
        f"- Critical weeks (🔴): **{len([w for w in agg.critical_weeks if chr(0x1F534) in w['priority']])}**",
        f"- Key theme weeks: **{len(set(t['week_id'] for t in agg.key_theme_titles))}**",
        f"- Chat-interaction people: **{len([p for p in agg.people.values() if p.direct_chat_count > 0])}**",
        "",
        "## Current Context",
        "",
        "- _Populated from your bootstrap interview and warm-start import._",
        "- Run `/work bootstrap` to set your primary program, manager, and org context.",
        "",
        "## Data Freshness",
        "",
        "⚠ Warm-start data — no live connector data yet.",
        "Run `/work refresh` to populate live state.",
        "",
        f"Last import: {now}",
    ]

    _atomic_write(state_dir / "work-summary.md", "\n".join(lines))


# ---------------------------------------------------------------------------
# Profile updater — marks import_completed
# ---------------------------------------------------------------------------

@writer_fence()
def mark_import_completed(artha_dir: Path) -> None:
    require_active_installation(artha_dir)
    profile_path = artha_dir / "config" / "user_profile.yaml"
    if not profile_path.exists():
        return
    text = profile_path.read_text(encoding="utf-8")
    # Update import_completed: false → true
    updated = re.sub(
        r"(import_completed:\s*)false",
        r"\1true",
        text,
        count=1,
        flags=re.IGNORECASE,
    )
    if updated != text:
        # The profile lives outside the Work roots; it keeps its direct writer.
        _legacy_atomic_write(profile_path, updated)
        print("  ✅ user_profile.yaml: import_completed set to true")
    else:
        print("  ⚠ user_profile.yaml: import_completed already true or not found")


# ---------------------------------------------------------------------------
# Main entry point
# ---------------------------------------------------------------------------

@writer_fence()
def run_warm_start(scrape_dir: Path, artha_dir: Path, dry_run: bool = False) -> dict:
    """
    Execute the warm start from a scrape directory.

    Returns a summary dict with counts.
    """
    require_active_installation(artha_dir)
    keywords = [] if dry_run else _load_redact_keywords()
    state_dir = artha_dir / "state" / "work"

    parser = ScrapeParser()
    agg = WarmStartAggregator()

    # Discover all .md files (exclude README.md)
    scrape_files = sorted(
        [p for p in scrape_dir.rglob("*.md") if p.name != "README.md" and "-w" in p.stem],
        key=lambda p: (int(p.parent.name) if p.parent.name.isdigit() else 0, p.stem)
    )

    print(f"\n[warm-start] Scanning {len(scrape_files)} scrape files in {scrape_dir}")

    failed = 0
    processed = 0
    for f in scrape_files:
        week = parser.parse_file(f)
        if week is None:
            failed += 1
            continue
        agg.process_week(week)
        processed += 1

    print(f"[warm-start] Processed {processed} weeks, {failed} failed to parse")
    print(f"[warm-start] Extracted: {len(agg.people)} people, {len(agg.projects)} projects, "
          f"{len(agg.career_evidence)} evidence items, {len(agg.recurring_meetings)} meeting patterns")

    if dry_run:
        print("[warm-start] DRY RUN — no files written")
        return {"processed": processed, "failed": failed, "dry_run": True}

    # Write state files
    state_dir.mkdir(parents=True, exist_ok=True)
    redact = partial(_apply_redact, keywords=keywords)
    print(f"[warm-start] Writing state files to {state_dir}")
    # One journaled generation for all state files; nothing is published if any writer fails.
    with work_publication.batch():
        _write_work_people(agg, state_dir, redact)
        print("  ✅ work-people.md")
        _write_work_projects(agg, state_dir, redact)
        print("  ✅ work-projects.md")
        _write_work_career(agg, state_dir, redact)
        print("  ✅ work-career.md")
        _write_work_calendar(agg, state_dir, redact)
        print("  ✅ work-calendar.md")
        _write_work_sources(agg, state_dir, redact)
        print("  ✅ work-sources.md")
        _write_work_decisions(agg, state_dir, redact)
        print("  ✅ work-decisions.md")
        _write_work_comms(agg, state_dir, redact)
        print("  ✅ work-comms.md")
        _write_work_notes(agg, state_dir, redact)
        print("  ✅ work-notes.md")
        write_work_summary(agg, state_dir)
        print("  ✅ work-summary.md")

    # Mark import complete in profile
    mark_import_completed(artha_dir)

    summary = {
        "processed": processed,
        "failed": failed,
        "people": len(agg.top_people(60)),
        "projects": len(agg.top_projects()),
        "career_evidence": len(agg.career_evidence),
        "recurring_meetings": len(agg.top_recurring_meetings(5)),
        "sources": len(agg.top_sources()),
        "decisions": len(agg.decisions),
        "notable_emails": len(agg.notable_emails),
        "sent_emails": len(agg.sent_emails),
        "week_summaries": len(agg.week_summaries),
        "key_insights": len(agg.key_insights),
        "glossary_terms": len(agg.glossary),
        "dry_run": False,
    }
    print(f"\n[warm-start] ✅ Complete: {summary}")
    return summary


def main() -> None:
    ap = argparse.ArgumentParser(description="Artha Work OS warm-start processor (§15)")
    ap.add_argument("--scrape-dir", required=True, type=Path,
                    help="Path to work-scrape directory containing YYYY/MM-wN.md files")
    ap.add_argument("--artha-dir", default=None, type=Path,
                    help="Path to Artha project root (default: parent of this script)")
    ap.add_argument("--dry-run", action="store_true",
                    help="Parse and count but don't write any state files")
    args = ap.parse_args()

    scrape_dir = args.scrape_dir
    if not scrape_dir.exists():
        print(f"ERROR: scrape-dir does not exist: {scrape_dir}", file=sys.stderr)
        sys.exit(1)

    artha_dir = args.artha_dir or (Path(__file__).parent.parent)
    try:
        run_warm_start(scrape_dir=scrape_dir, artha_dir=artha_dir, dry_run=args.dry_run)
    except RedactionPolicyError as exc:
        sys.exit(f"Error: {exc}")


if __name__ == "__main__":
    main()
