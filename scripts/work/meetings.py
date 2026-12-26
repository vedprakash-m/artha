"""scripts/work/meetings.py — Work OS meeting prep, live assist, prep tracking.

Extracted from work_reader.py (TD-2 decomposition, Phase 3).
Contains: _MeetingEntry, _parse_meeting_start_dt, _parse_today_meetings,
_extract_carry_forward_items, _readiness_score, _detect_decision_drift,
_PREREAD_SECTION, _load_preread_markers, cmd_live, cmd_prep, cmd_mark_preread.

"""
from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import datetime, date, timezone, timedelta
from pathlib import Path
from typing import Optional
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from lib.private_overrides import private_override

import work.helpers as _work_helpers

_SCRIPTS_DIR = Path(__file__).resolve().parent.parent
_REPO_ROOT = _SCRIPTS_DIR.parent
_WORK_STATE_DIR = _REPO_ROOT / "state" / "work"

_DEFAULT_STALENESS_HOURS = 18
_BORDER = "━" * 42
_PREREAD_SECTION = "## Pre-Read Log"

from work.helpers import (  # noqa: E402
    _read_frontmatter, _read_body, _staleness_header,
    _frontmatter_from_text, _program_structure_filename,
)

_PROGRAM_MEETING_KEYWORDS = ("program", "workstream", "planning", "milestone", "delivery", "roadmap", "risk")


def _program_meeting_context(title: str) -> list[str]:
    """
    If meeting matches Program keywords, return program context lines.

    Reads the program structure summary and relevant workstream
    metrics to inject into prep output. Once the work map exists, it covers all programs instead.
    """
    if (_WORK_STATE_DIR / "work-map.yaml").exists():
        from work import work_map
        try:
            return work_map.for_title(title, _WORK_STATE_DIR)
        except Exception as exc:
            return [f"  ⚠ Work map not readable: {exc}"]
    title_lower = title.lower()
    keywords = private_override("work_program_meeting_keywords", []) or _PROGRAM_MEETING_KEYWORDS
    if not any(kw.lower() in title_lower for kw in keywords if isinstance(kw, str) and kw.strip()):
        return []

    program_path = _WORK_STATE_DIR / _program_structure_filename()
    if not program_path.exists():
        return []

    try:
        body = _read_body(program_path)
    except Exception:
        return []

    context: list[str] = []

    # Extract risk posture
    for line in body.split("\n"):
        if "Overall Program Risk Posture" in line:
            m = re.search(r":\s*\S*\s*(\w+(?:[- ]\w+)?)", line)
            if m:
                label = private_override("work_program_label", "")
                prefix = f"{label} " if label else ""
                context.append(f"  📊 {prefix}Program Risk: {m.group(1).strip()}")
            break

    # Find matching workstream metrics based on meeting title
    ws_pattern = re.compile(r"^### (WS\d+)\s*—\s*(.+)$", re.MULTILINE)
    for ws_match in ws_pattern.finditer(body):
        ws_name_lower = ws_match.group(2).strip().lower()
        # Match WS to meeting title keywords
        if not any(
            kw in title_lower
            for kw in ws_name_lower.split()
            if len(kw) > 3
        ):
            continue

        ws_start = ws_match.end()
        next_ws = ws_pattern.search(body, ws_start)
        ws_text = body[ws_start:next_ws.start()] if next_ws else body[ws_start:]

        # Extract red metrics from this workstream
        for tl in ws_text.split("\n"):
            if tl.startswith("| M") and "🔴" in tl:
                cols = [c.strip() for c in tl.split("|") if c.strip()]
                if len(cols) >= 3:
                    context.append(f"  🔴 {cols[1]}: {cols[2][:65]}")
            elif tl.startswith("| M") and "🟢" in tl:
                cols = [c.strip() for c in tl.split("|") if c.strip()]
                if len(cols) >= 3:
                    context.append(f"  🟢 {cols[1]}: {cols[2][:65]}")
        break  # Only show one matching workstream

    return context[:6]  # Cap at 6 lines


def _product_meeting_context(title: str) -> list[str]:
    """
    Match meeting title against product knowledge index keywords.

    Reads work-products.md index, extracts product names and slugs,
    then loads the matching deep file for context injection.
    Falls back silently if no product index exists.
    """
    index_path = _WORK_STATE_DIR / "work-products.md"
    if not index_path.exists():
        return []

    title_lower = title.lower()
    body = _read_body(index_path)
    if not body:
        return []

    # Parse product entries from index: extract name and slug
    products: list[dict[str, str]] = []
    current: dict[str, str] = {}
    for line in body.split("\n"):
        if line.startswith("## ") and not line.startswith("## Product"):
            if current and current.get("name"):
                products.append(current)
            current = {"name": line.strip("# ").strip()}
        elif line.startswith("- Slug: ") and current:
            current["slug"] = line.split(": ", 1)[1].strip()
        elif line.startswith("- Layer: ") and current:
            current["layer"] = line.split(": ", 1)[1].strip()
        elif line.startswith("- Team: ") and current:
            current["team"] = line.split(": ", 1)[1].strip()
        elif line.startswith("- Summary: ") and current:
            current["summary"] = line.split(": ", 1)[1].strip()
    if current and current.get("name"):
        products.append(current)

    # Match: check if product name (or words >3 chars from name) appear in title
    for prod in products:
        name_lower = prod.get("name", "").lower()
        name_words = [w for w in name_lower.split() if len(w) > 3]
        if name_lower in title_lower or any(w in title_lower for w in name_words):
            # Load deep file for this product
            slug = prod.get("slug", "")
            if not slug:
                continue
            deep_path = _WORK_STATE_DIR / "products" / f"{slug}.md"
            context: list[str] = []
            name = prod.get("name", slug)
            layer = prod.get("layer", "—")
            summary = prod.get("summary", "")
            team = prod.get("team", "—")

            context.append(f"  📦 {name} ({layer}) — {summary[:80]}" if summary and summary != "—"
                           else f"  📦 {name} ({layer})")
            context.append(f"  👥 Team: {team}")

            if deep_path.exists():
                deep_body = _read_body(deep_path)
                # Extract latest knowledge log entry
                if "## Knowledge Log" in deep_body:
                    log_section = deep_body.split("## Knowledge Log")[-1]
                    for kl in log_section.split("\n"):
                        if kl.startswith("### ") or (kl.strip() and not kl.startswith("#")):
                            context.append(f"  📝 {kl.strip()[:70]}")
                            break

            return context[:4]  # Cap at 4 lines

    return []


@dataclass
class _MeetingEntry:
    """Parsed meeting from work-calendar.md daily table."""
    title: str
    time_str: str
    start_dt: Optional[datetime]
    duration_min: int
    attendee_count: int
    is_recurring: bool
    is_personal: bool


def _parse_meeting_start_dt(time_str: str, for_date: Optional[date] = None) -> Optional[datetime]:
    """
    Parse the start datetime from strings like:
      '8:00–8:30 AM'       (en-dash, single period at end)
      '11:30 AM–12:00 PM'  (en-dash, period after each)
      '4:05–4:30 PM'
    Returns a naive datetime on the given date (defaults to today).
    """
    today = for_date or datetime.now().date()
    s = time_str.replace("\u2013", "-").replace("\u2014", "-").strip()

    from datetime import time as _time

    m1 = re.match(r"(\d{1,2}):(\d{2})\s*(AM|PM)\s*-", s, re.IGNORECASE)
    if m1:
        h, mn, period = int(m1.group(1)), int(m1.group(2)), m1.group(3).upper()
        if period == "PM" and h != 12:
            h += 12
        elif period == "AM" and h == 12:
            h = 0
        try:
            return datetime.combine(today, _time(h, mn))
        except ValueError:
            return None

    m2 = re.match(r"(\d{1,2}):(\d{2})\s*-\s*\d{1,2}:\d{2}\s*(AM|PM)", s, re.IGNORECASE)
    if m2:
        h, mn, period = int(m2.group(1)), int(m2.group(2)), m2.group(3).upper()
        if period == "PM" and h != 12:
            h += 12
        elif period == "AM" and h == 12:
            h = 0
        try:
            return datetime.combine(today, _time(h, mn))
        except ValueError:
            return None

    return None


def _meeting_range(time_str: str, for_date: date) -> tuple[Optional[datetime], int]:
    match = re.fullmatch(
        r"(\d{1,2}):(\d{2})\s*(AM|PM)?\s*[-–—]\s*"
        r"(\d{1,2}):(\d{2})\s*(AM|PM)?",
        time_str.strip(), re.I,
    )
    if not match:
        return None, 30
    start_h, start_m, start_period, end_h, end_m, end_period = match.groups()
    if not (start_period or end_period):
        return None, 30
    start_h, start_m, end_h, end_m = map(int, (start_h, start_m, end_h, end_m))
    if not (1 <= start_h <= 12 and 1 <= end_h <= 12 and start_m < 60 and end_m < 60):
        return None, 30

    def minutes(hour: int, minute: int, period: str) -> int:
        return (hour % 12 + (12 if period.upper() == "PM" else 0)) * 60 + minute

    if start_period and end_period:
        start = minutes(start_h, start_m, start_period)
        end = minutes(end_h, end_m, end_period)
    elif end_period:
        end = minutes(end_h, end_m, end_period)
        start = minutes(start_h, start_m, end_period)
        if start > end:
            opposite = "AM" if end_period.upper() == "PM" else "PM"
            start = minutes(start_h, start_m, opposite)
    else:
        start = minutes(start_h, start_m, start_period)
        end = minutes(end_h, end_m, start_period)
        if end < start:
            opposite = "AM" if start_period.upper() == "PM" else "PM"
            end = minutes(end_h, end_m, opposite)
    if end < start:
        end += 24 * 60
    if end == start:
        return None, 30
    return datetime.combine(for_date, datetime.min.time()) + timedelta(minutes=start), end - start


def _calendar_timezone() -> str:
    from lib.config_loader import load_config  # noqa: PLC0415

    schedule = load_config("user_profile").get("work", {}).get("schedule", {})
    return schedule.get("timezone") or "UTC"


def _calendar_snapshot(path: Path) -> tuple[str, dict]:
    text = _work_helpers._read_work_record_text(path)
    if text is None:
        try:
            text = path.read_text(encoding="utf-8")
        except OSError:
            text = ""
    return _work_helpers._body_from_text(text), _frontmatter_from_text(text) or {}


def _meeting_freshness_footer(domains: list[str], calendar_fm: dict) -> str:
    ages = []
    for domain in domains:
        fm = calendar_fm if domain == "work-calendar" else _read_frontmatter(
            _WORK_STATE_DIR / f"{domain}.md",
        )
        last = _work_helpers._parse_dt(str(fm.get("last_updated", "")))
        if last:
            ages.append(f"{domain.split('-')[1]}: {_work_helpers._age_str(last)}")
    program_note = _work_helpers._program_staleness_advisory()
    lines = ["\n" + "─" * 42]
    if ages:
        lines.append("_Data freshness: " + " | ".join(ages) + "_")
    else:
        lines.append("_Data freshness: unknown — run `/work refresh`_")
    if program_note:
        lines.append(program_note)
    lines.append("")
    return "\n".join(lines)


def _calendar_file_date(cal_body: str, supplied: object, timezone_name: str | None) -> Optional[date]:
    metadata = _frontmatter_from_text(cal_body) or {}
    value = supplied if supplied is not None else metadata.get("last_updated", metadata.get("date"))
    if value is None:
        footer = re.search(r"^_Refreshed:\s*(.+?)_\s*$", cal_body, re.M)
        if footer:
            value = footer.group(1)
    if value is None:
        return None
    if isinstance(value, datetime):
        stamp = value
    elif isinstance(value, date):
        return value
    elif isinstance(value, str):
        value = value.strip()
        try:
            return date.fromisoformat(value)
        except ValueError:
            try:
                stamp = datetime.fromisoformat(value.replace("Z", "+00:00"))
            except ValueError:
                return None
    else:
        return None
    if stamp.tzinfo is None:
        return None
    timezone_name = timezone_name or metadata.get("timezone") or _calendar_timezone()
    try:
        return stamp.astimezone(ZoneInfo(timezone_name)).date()
    except (ValueError, TypeError, ZoneInfoNotFoundError):
        return None


def _parse_today_meetings(
    cal_body: str, for_date: Optional[date] = None, *,
    calendar_date: object = None, calendar_timezone: str | None = None,
) -> list[_MeetingEntry]:
    """
    Parse all meeting rows for today from the calendar body.

    Supports the writer's ## Today table and the legacy dated section:
      | Time | Meeting | Organizer | Att | Type |
      ### Tuesday — March 24
      | Time | Title | Duration | Attendees | Recurring |
    """
    today = for_date or datetime.now().date()
    today_dt = datetime(today.year, today.month, today.day)
    day_name = today_dt.strftime("%A")
    month_name = today_dt.strftime("%B")
    dated_heading = re.compile(
        rf"^###\s+{re.escape(day_name)}\b(?P<before>.*?)\b{re.escape(month_name)}\s+"
        rf"0?{today.day}(?:st|nd|rd|th)?\b(?P<after>.*)$", re.I,
    )

    meetings: list[_MeetingEntry] = []
    section = None
    table = None
    writer_seen = False
    legacy_closed = False
    archive = False
    file_date = _calendar_file_date(cal_body, calendar_date, calendar_timezone)

    for line in cal_body.split("\n"):
        heading_match = re.match(r"^(#+)(?:\s+(.*))?$", line)
        if heading_match:
            if section == "legacy":
                legacy_closed = True
            section = None
            table = None
            level = len(heading_match.group(1))
            heading = (heading_match.group(2) or "").strip().casefold()
            if level == 2:
                archive = "archive" in heading
                section = "writer" if heading == "today" and not writer_seen else None
                if section == "writer":
                    writer_seen = True
            elif level == 3:
                match = dated_heading.match(line)
                if match and not writer_seen and not legacy_closed and not archive:
                    years = re.findall(r"\b\d{4}\b", match.group("before") + " " + match.group("after"))
                    if not years or all(int(year) == today.year for year in years):
                        section = "legacy"
                        table = "legacy"
            continue

        if section is None or (section == "writer" and file_date != today):
            continue

        if not line.startswith("|"):
            continue
        parts = line.strip().strip("|").split("|")
        cols = [c.strip() for c in parts]
        if all(re.fullmatch(r":?-{2,}:?", c) for c in cols):
            continue
        header = [c.casefold() for c in cols]
        if header and header[0] == "time":
            if header == ["time", "meeting", "organizer", "att", "type"]:
                table = "writer"
            elif (len(header) == 5 and header[:4] == ["time", "title", "duration", "attendees"]
                  and header[4] in {"recurring", "rec"}):
                table = "legacy"
            else:
                table = None
            continue

        if table is None:
            continue
        if table == "writer":
            if len(parts) < 5:
                continue
            time_str = cols[0]
            title = "|".join(parts[1:-3]).strip()
            attendee_str = cols[-2]
            if not title:
                continue
            if not re.fullmatch(r"\d+", attendee_str):
                continue
            start_dt, dur_min = _meeting_range(time_str, today)
            if start_dt is None:
                continue
            att_count = int(attendee_str)
            is_recurring = title.endswith("♻")
            if is_recurring:
                title = title.removesuffix("♻").rstrip()
            if not title:
                continue
            is_personal = False
        else:
            cols = [c for c in cols if c]
            if len(cols) < 4:
                continue
            time_str, title, duration_str, attendee_str = cols[:4]
            start_dt = _parse_meeting_start_dt(time_str, today)
            recurring_str = cols[4] if len(cols) > 4 else ""
            dur_min = 30
            dur_m = re.search(r"(\d+)\s*min", duration_str, re.I)
            if dur_m:
                dur_min = int(dur_m.group(1))
            dur_h = re.search(r"(\d+)\s*h(?:our)?", duration_str, re.I)
            if dur_h:
                dur_min = int(dur_h.group(1)) * 60
            att_m = re.search(r"(\d+)", attendee_str)
            att_count = int(att_m.group(1)) if att_m else 0
            is_recurring = bool(
                re.search(r"\byes\b|\bweekly\b|\bdaily\b|\bmonthly\b", recurring_str, re.I)
            )
            is_personal = "personal" in recurring_str.lower() and att_count == 0

        meetings.append(_MeetingEntry(
            title=title,
            time_str=time_str,
            start_dt=start_dt,
            duration_min=dur_min,
            attendee_count=att_count,
            is_recurring=is_recurring,
            is_personal=is_personal,
        ))

    return meetings


def _extract_carry_forward_items(notes_body: str, meeting_title: str) -> list[str]:
    """
    Extract carry-forward items from the most recent notes entry for a meeting.
    § 7.9 Phase 2: Meeting OS carry-forward contract.
    """
    items: list[str] = []
    title_keywords = [w for w in meeting_title.lower().split() if len(w) > 3]
    if not title_keywords:
        return items

    in_section = False
    in_carry = False
    last_section_items: list[str] = []
    carry_sections: list[list[str]] = []

    for line in notes_body.split("\n"):
        if line.startswith("## "):
            if in_section and in_carry and last_section_items:
                carry_sections.append(last_section_items[:])
            in_carry = False
            last_section_items = []
            in_section = bool(
                any(kw in line.lower() for kw in title_keywords)
            )
            continue

        if not in_section:
            continue

        if line.strip().startswith("**Carry forward:**") or line.strip() == "**Carry forward:**":
            in_carry = True
            continue
        if in_carry:
            if line.startswith("**") or (line.startswith("## ")):
                carry_sections.append(last_section_items[:])
                in_carry = False
                last_section_items = []
            elif line.strip().startswith("- "):
                item = line.strip().lstrip("- ").strip()
                if item:
                    last_section_items.append(item)
            elif not line.strip():
                pass
            else:
                carry_sections.append(last_section_items[:])
                in_carry = False

    if in_section and in_carry and last_section_items:
        carry_sections.append(last_section_items[:])

    if carry_sections:
        items = carry_sections[-1][:5]
    return items


def _readiness_score(
    meeting: _MeetingEntry,
    notes_body: str,
    people_body: str,
    oi_body: str,
) -> tuple[int, list[str]]:
    """
    Compute readiness score (0-100) per spec §7.9 algorithm.

    Deductions:
      -20  recurring meeting with no notes from previous instance
      -15  large meeting (>10 attendees) with no stakeholder context
      -20  carry-forward items detected from last instance
      -10  open action items assigned to this meeting
      -10  high-stakes meeting type keyword
    Score clipped to [20, 100].
    Returns (score, gap_messages).
    """
    score = 85
    gaps: list[str] = []

    title_lower = meeting.title.lower()
    first_words = " ".join(title_lower.split()[:4])

    has_notes = len(first_words) > 3 and first_words in notes_body.lower()

    if has_notes:
        score += 5
        carry_items = _extract_carry_forward_items(notes_body, meeting.title)
        if carry_items:
            score -= 20
            item_preview = carry_items[0][:60] if carry_items else ""
            gaps.append(f"Carry-forward items detected from last instance: {item_preview!r}")
    elif meeting.is_recurring:
        score -= 20
        gaps.append("No notes from previous instance — unclear what changed")

    if meeting.attendee_count > 10:
        has_people = any(
            w in people_body.lower()
            for w in title_lower.split()
            if len(w) > 4
        )
        if not has_people:
            score -= 15
            gaps.append(
                f"{meeting.attendee_count} attendees — no stakeholder context in work-people"
            )

    if oi_body and first_words in oi_body.lower():
        score -= 10
        gaps.append("Open action items from previous instance not yet closed")

    high_stakes = r"\breview\b|\bdirector\b|\bcalibration\b|\bdecision\b|\bexec\b"
    review = private_override("work_review_name", "")
    terms = private_override("work_high_stakes_meeting_terms", []) or ("leadership",)
    for name in (*terms, review):
        if name:
            high_stakes += rf"|(?<!\w){re.escape(name)}(?!\w)"
    high_stakes_re = re.compile(high_stakes, re.I)
    if high_stakes_re.search(meeting.title):
        score -= 10
        gaps.append("High-stakes meeting type — additional prep recommended")

    if meeting.start_dt and meeting.start_dt.hour >= 18:
        gaps.append("After-hours — confirm participation intent")

    score = max(20, min(100, score))
    return score, gaps


def _detect_decision_drift(
    meeting_title: str,
    decisions_body: str,
    lookback_days: int = 42,
) -> list[str]:
    """
    Detect decision drift for a recurring meeting (§7.9, Phase 3 item 11).
    Returns list of drift alert strings (empty if no drift detected).
    """
    if not decisions_body or not meeting_title.strip():
        return []

    title_keywords = {
        w.lower() for w in meeting_title.split()
        if len(w) >= 4 and w.lower() not in {
            "with", "for", "and", "the", "sync", "weekly", "daily", "meeting"
        }
    }
    if not title_keywords:
        return []

    today = datetime.now(timezone.utc)
    drift_alerts: list[str] = []

    structured_open: list[dict[str, str]] = []
    for line in decisions_body.split("\n"):
        if not line.startswith("| D-"):
            continue
        cols = [c.strip() for c in line.split("|") if c.strip()]
        if len(cols) < 4:
            continue
        did, date_str, summary, *_ = cols
        if "OPEN:" not in summary and "deferred" not in summary.lower():
            continue
        summary_lower = summary.lower()
        if not any(kw in summary_lower for kw in title_keywords):
            continue
        try:
            dec_dt = datetime.fromisoformat(date_str)
            if dec_dt.tzinfo is None:
                dec_dt = dec_dt.replace(tzinfo=timezone.utc)
            age_days = (today - dec_dt).days
        except (ValueError, TypeError):
            age_days = 0
        if age_days > 7:
            structured_open.append({"id": did, "summary": summary, "age_days": age_days})

    for dec in structured_open:
        age = dec["age_days"]
        if age > lookback_days:
            drift_alerts.append(
                f"Decision drift: {dec['id']} open {age}d — "
                f"{dec['summary'][:60].lstrip('OPEN: ')} "
                f"(consider forcing resolution or closing)"
            )
        elif age > 14:
            drift_alerts.append(
                f"Pending decision: {dec['id']} open {age}d — "
                f"{dec['summary'][:60].lstrip('OPEN: ')}"
            )

    defer_kws = {"deferred", "defer", "not yet", "tbd", "pending", "delayed"}
    deferred_count = 0
    for line in decisions_body.split("\n"):
        line_lower = line.lower()
        if (any(kw in line_lower for kw in title_keywords)
                and any(dk in line_lower for dk in defer_kws)):
            deferred_count += 1

    if deferred_count >= 3 and not drift_alerts:
        drift_alerts.append(
            f"Decision drift: this topic appears deferred {deferred_count}x "
            f"in decisions history — consider forcing resolution"
        )

    return drift_alerts[:3]


def cmd_live(meeting_id: str = "") -> str:
    """
    Live meeting assist — during-meeting context card (§7.4, Phase 2.7).
    """
    cal_body, cal_fm = _calendar_snapshot(_WORK_STATE_DIR / "work-calendar.md")
    people_body = _read_body(_WORK_STATE_DIR / "work-people.md")
    notes_body = _read_body(_WORK_STATE_DIR / "work-notes.md")
    decisions_body = _read_body(_WORK_STATE_DIR / "work-decisions.md")
    projects_body = _read_body(_WORK_STATE_DIR / "work-projects.md")

    stale_warn = _staleness_header(cal_fm, "calendar data")
    lines: list[str] = []
    if stale_warn:
        lines.append(stale_warn)
    lines.append(_BORDER)
    lines.append("LIVE MEETING ASSIST")
    lines.append(_BORDER)

    if not meeting_id.strip():
        lines.append("Usage: /work live <meeting-id or partial title>")
        lines.append("Example: /work live 'architecture review'")
        try:
            today_str = datetime.now().strftime("%A, %B %d").replace(" 0", " ")
        except Exception:
            today_str = datetime.now().isoformat()[:10]
        all_mtgs = _parse_today_meetings(
            cal_body, datetime.now().date(),
            calendar_date=cal_fm.get("last_updated") or cal_fm.get("date"),
            calendar_timezone=_calendar_timezone(),
        )
        if all_mtgs:
            lines.append("")
            lines.append(f"Today's meetings ({today_str}):")
            for m in all_mtgs[:8]:
                lines.append(f"  {m.time_str:<20}  {m.title}")
        lines.append(_meeting_freshness_footer(["work-calendar"], cal_fm))
        return "\n".join(lines)

    today = datetime.now().date()
    all_meetings = _parse_today_meetings(
        cal_body, today, calendar_date=cal_fm.get("last_updated") or cal_fm.get("date"),
        calendar_timezone=_calendar_timezone(),
    )
    query_lower = meeting_id.strip().lower()
    query_words = [w for w in query_lower.split() if len(w) > 2]

    matched: Optional[_MeetingEntry] = None
    best_score = 0
    for m in all_meetings:
        title_lower = m.title.lower()
        if query_lower in title_lower:
            score = 100
        elif query_words:
            hits = sum(1 for w in query_words if w in title_lower)
            score = int((hits / len(query_words)) * 80)
        else:
            score = 0
        if score > best_score:
            best_score = score
            matched = m

    if matched is None or best_score < 20:
        lines.append(f"No meeting found matching '{meeting_id}'.")
        if all_meetings:
            lines.append("Today's meetings:")
            for m in all_meetings[:8]:
                lines.append(f"  {m.time_str:<20}  {m.title}")
        else:
            lines.append("  (none — run /work refresh to populate calendar)")
        lines.append(_meeting_freshness_footer(["work-calendar"], cal_fm))
        return "\n".join(lines)

    desc_parts: list[str] = [f"{matched.duration_min} min"]
    if matched.attendee_count:
        desc_parts.append(f"{matched.attendee_count} attendees")
    desc_parts.append("recurring" if matched.is_recurring else "one-off")
    lines.append(f"\U0001f4cd {matched.title}")
    lines.append(f"   {matched.time_str}  |  {' | '.join(desc_parts)}")
    lines.append("")

    title_keywords = [w for w in matched.title.lower().split() if len(w) > 3]
    attendee_snippets: list[str] = []
    if people_body and title_keywords:
        in_person = False
        person_lines: list[str] = []
        for line in people_body.split("\n"):
            if line.startswith("### "):
                if in_person and person_lines:
                    combined = " ".join(person_lines)
                    if any(kw in combined.lower() for kw in title_keywords):
                        attendee_snippets.extend(person_lines[:2])
                person_lines = [line.lstrip("# ").strip()]
                in_person = True
            elif in_person and line.strip():
                person_lines.append(line.strip())
        if in_person and person_lines:
            combined = " ".join(person_lines)
            if any(kw in combined.lower() for kw in title_keywords):
                attendee_snippets.extend(person_lines[:2])
    if attendee_snippets:
        lines.append("**People context:**")
        for sn in attendee_snippets[:6]:
            lines.append(f"  {sn}")
        lines.append("")

    open_decisions: list[str] = []
    if decisions_body and title_keywords:
        for line in decisions_body.split("\n"):
            if not line.startswith("| D-"):
                continue
            cols = [c.strip() for c in line.split("|") if c.strip()]
            if len(cols) < 3:
                continue
            did, summary = cols[0], cols[2]
            status_col = cols[3] if len(cols) > 3 else ""
            if "open" in status_col.lower() or "OPEN" in summary:
                summary_lower = summary.lower()
                if any(kw in summary_lower for kw in title_keywords):
                    clean_summary = re.sub(r"^OPEN:\s*", "", summary).strip()
                    open_decisions.append(f"{did}: {clean_summary[:80]}")
    if open_decisions:
        lines.append("**Open decisions for this meeting:**")
        for od in open_decisions[:5]:
            lines.append(f"  \u26a1 {od}")
        lines.append("")

    carry_items = _extract_carry_forward_items(notes_body, matched.title)
    if carry_items:
        lines.append(f"**Carry-forward ({len(carry_items)} item{'s' if len(carry_items) != 1 else ''}):**")
        for ci in carry_items[:4]:
            lines.append(f"  \u21a9 {ci[:80]}")
        lines.append("")

    project_snippets: list[str] = []
    if projects_body and title_keywords:
        in_relevant = False
        proj_buf: list[str] = []
        for line in projects_body.split("\n"):
            if line.startswith("## "):
                if in_relevant and proj_buf:
                    project_snippets.extend(proj_buf[:2])
                proj_buf = []
                in_relevant = any(kw in line.lower() for kw in title_keywords)
            elif in_relevant and line.strip() and not line.startswith("|---"):
                proj_buf.append(line.strip())
        if in_relevant and proj_buf:
            project_snippets.extend(proj_buf[:2])
    if project_snippets:
        lines.append("**Related project context:**")
        for ps in project_snippets[:4]:
            lines.append(f"  \U0001f4cb {ps[:90]}")
        lines.append("")

    lines.append("─" * 42)
    lines.append("_Quick: /work decide <question>  |  /work notes to capture outcomes_")
    lines.append(_meeting_freshness_footer(["work-calendar", "work-people", "work-decisions"], cal_fm))
    return "\n".join(lines)


def cmd_prep(for_date: Optional[date] = None) -> str:
    """
    Meeting preparation with readiness scoring (§7.9, Phase 1 + Phase 3).

    Shows meetings in the next 2-4 hours sorted by readiness (lowest first).
    Falls back to rest of day if no meetings in the next 4 hours.
    Phase 3: includes decision drift detection for recurring meetings (§7.9).
    """
    cal_body, cal_fm = _calendar_snapshot(_WORK_STATE_DIR / "work-calendar.md")
    notes_body = _read_body(_WORK_STATE_DIR / "work-notes.md")
    people_body = _read_body(_WORK_STATE_DIR / "work-people.md")
    oi_body = _read_body(_WORK_STATE_DIR / "work-open-items.md")
    decisions_body = _read_body(_WORK_STATE_DIR / "work-decisions.md")

    stale_warn = _staleness_header(cal_fm, "calendar data")

    today = for_date or datetime.now().date()
    now = datetime.now()
    window_end = now + timedelta(hours=4)

    all_meetings = _parse_today_meetings(
        cal_body, today, calendar_date=cal_fm.get("last_updated") or cal_fm.get("date"),
        calendar_timezone=_calendar_timezone(),
    )

    upcoming = [
        m for m in all_meetings
        if m.start_dt is not None
        and not m.is_personal
        and m.start_dt >= now.replace(second=0, microsecond=0)
        and m.start_dt <= window_end
    ]

    if not upcoming:
        upcoming = [
            m for m in all_meetings
            if m.start_dt is not None
            and not m.is_personal
            and m.start_dt >= now.replace(second=0, microsecond=0)
        ]

    lines: list[str] = []
    if stale_warn:
        lines.append(stale_warn)
    lines.append(_BORDER)
    lines.append("WORK PREP")
    lines.append(_BORDER)

    if not upcoming:
        if not all_meetings:
            lines.append(
                "No meetings found for today — run `/work refresh` to populate calendar."
            )
        else:
            completed = [m for m in all_meetings if m.start_dt and m.start_dt < now]
            lines.append(
                f"No upcoming meetings today. "
                f"{len(completed)} meetings already completed today."
            )
            lines.append("Good time for focused work.")
        lines.append(_meeting_freshness_footer(["work-calendar"], cal_fm))
        return "\n".join(lines)

    scored = []
    for m in upcoming:
        sc, gaps = _readiness_score(m, notes_body, people_body, oi_body)
        scored.append((sc, m, gaps))
    scored.sort(key=lambda x: x[0])

    window_label = (
        f"next 4h (until {window_end.strftime('%I:%M %p').lstrip('0')})"
        if len(upcoming) == len([m for m in all_meetings
                                  if m.start_dt and not m.is_personal
                                  and m.start_dt >= now.replace(second=0, microsecond=0)
                                  and m.start_dt <= window_end])
        else "rest of today"
    )
    lines.append(
        f"{len(scored)} meeting{'s' if len(scored) != 1 else ''} — {window_label}"
        " | sorted by readiness (lowest first)"
    )

    for sc, m, gaps in scored:
        icon = "✅" if sc >= 85 else ("⚠" if sc >= 65 else "🔴")
        lines.append("")
        lines.append(f"Meeting: {m.title} ({m.time_str})")
        lines.append(f"  Readiness: {icon} {sc}/100")

        parts = []
        if m.attendee_count:
            parts.append(f"{m.attendee_count} attendees")
        parts.append("recurring" if m.is_recurring else "one-off")
        parts.append(f"{m.duration_min} min")
        lines.append(f"  {' | '.join(parts)}")

        carry_items = _extract_carry_forward_items(notes_body, m.title)
        if carry_items:
            lines.append(f"  ↩ Carry-forward from last instance ({len(carry_items)} items):")
            for ci in carry_items[:3]:
                lines.append(f"    - {ci[:72]}")

        if m.is_recurring and decisions_body:
            drift_alerts = _detect_decision_drift(m.title, decisions_body)
            for alert in drift_alerts:
                lines.append(f"  ⚡ {alert[:100]}")

        if gaps:
            for g in gaps[:3]:
                gap_icon = "⚠" if any(
                    kw in g for kw in ("No notes", "Carry-forward", "Open action")
                ) else "ℹ"
                lines.append(f"  {gap_icon} {g}")
        else:
            lines.append("  ✅ No prep gaps detected")

        # Program context for relevant meetings
        program_ctx = _program_meeting_context(m.title)
        if program_ctx:
            lines.append("  ── Program Context ──")
            lines.extend(program_ctx)

        # Product knowledge context (FW-18) — generalized product injection
        prod_ctx = _product_meeting_context(m.title)
        if prod_ctx:
            lines.append("  ── Product Context ──")
            lines.extend(prod_ctx)

    lines.append(_meeting_freshness_footer(["work-calendar", "work-notes", "work-people"], cal_fm))
    return "\n".join(lines)


def _load_preread_markers() -> dict[str, str]:
    """
    Load pre-read markers from work-notes.md ## Pre-Read Log section.
    Returns {meeting_title_lower: marked_at_iso}.
    """
    notes_body = _read_body(_WORK_STATE_DIR / "work-notes.md")
    markers: dict[str, str] = {}
    in_preread = False
    for line in notes_body.split("\n"):
        if _PREREAD_SECTION.lstrip("# ").strip() in line and line.startswith("#"):
            in_preread = True
            continue
        if in_preread and line.startswith("## ") and _PREREAD_SECTION not in line:
            break
        if (
            in_preread
            and line.startswith("| ")
            and not line.lower().startswith("| meeting")
            and not line.startswith("|--")
        ):
            parts = [p.strip() for p in line.split("|")]
            if len(parts) >= 3 and parts[1] and parts[2]:
                markers[parts[1].lower()] = parts[2]
    return markers


def cmd_mark_preread(meeting_id: str) -> str:
    """Mark prep materials as reviewed for a meeting (Phase 5 §7.9)."""
    if not meeting_id.strip():
        return "Usage: /work preread <meeting-id or title fragment>"

    notes_path = _WORK_STATE_DIR / "work-notes.md"
    now_iso = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M")
    new_row = f"| {meeting_id[:60]} | {now_iso} | 0 |"

    if not notes_path.exists():
        return "Pre-read not marked: work-notes.md is missing — run /work refresh first."

    from work_domain_writers import _append_evidence_row  # noqa: PLC0415

    _append_evidence_row(
        notes_path, _PREREAD_SECTION, "| Meeting | Marked | Artifacts |",
        "|---------|--------|-----------|", new_row,
    )
    return f"✅ Pre-read marked for: {meeting_id}"
