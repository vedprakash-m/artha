"""Regenerate weekly reflections from work-scrape data.

Reads all work-scrape files, extracts maximum useful data,
and regenerates reflection files in ascending chronological order.

Strategy: Preserve the rich content sections from scrape files while
restructuring into the reflection format. Extracts date for ISO week
mapping, identifies content sections, filters personal items, and
outputs rich reflections.
"""

import json
import re
import sys
from datetime import datetime, date, timezone
from pathlib import Path

SCRIPTS_DIR = Path(__file__).resolve().parent.parent
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

from lib import work_publication

REPO_ROOT = SCRIPTS_DIR.parent
SCRAPE_DIR = REPO_ROOT / "knowledge" / "work-scrape"
REFLECTIONS_DIR = REPO_ROOT / "state" / "work" / "reflections"

from lib.private_overrides import private_override  # noqa: E402
from profile_loader import get as profile_value  # noqa: E402

MONTH_MAP = {
    "january": 1, "jan": 1, "february": 2, "feb": 2,
    "march": 3, "mar": 3, "april": 4, "apr": 4,
    "may": 5, "june": 6, "jun": 6,
    "july": 7, "jul": 7, "august": 8, "aug": 8,
    "september": 9, "sep": 9, "sept": 9,
    "october": 10, "oct": 10, "november": 11, "nov": 11,
    "december": 12, "dec": 12,
}

PERSONAL_KEYWORDS = [
    "lunch",
    "school drop",
    "school pickup",
    "school pick-up",
    "school pick up",
    "exercise",
    "personal block",
    "dinner",
    "gym",
    "workout",
    "doctor appt",
]

# Sections to skip in output (metadata, enrichment headers)
SKIP_SECTION_PATTERNS = [
    r"^#{1,3}\s+(?:Failure Log|Metadata|Sent Email Enrichment)",
    r"^#{1,3}\s+(?:Scrape Status|Status|Session)",
]

# Sections to rename for reflection output
SECTION_RENAMES = {
    "Q1. Calendar — Daily Breakdown": "Calendar — Daily Breakdown",
    "Q1 Calendar": "Calendar — Daily Breakdown",
    "Q1. Calendar": "Calendar — Daily Breakdown",
    "Q4 — Full Calendar": "Calendar — Daily Breakdown",
    "Q4 — Calendar": "Calendar — Daily Breakdown",
    "Q4 — Calendar Events": "Calendar — Daily Breakdown",
    "Q4 — Calendar (Meetings & Blocks)": "Calendar — Daily Breakdown",
    "Q3. Meetings Received / Accepted": "Meetings Received / Accepted",
    "Q3 Meetings Received / Accepted": "Meetings Received / Accepted",
    "Q4+Q5+Q6. Teams Chats / Emails / Files": "Teams Chats / Emails / Files",
    "Q5 — Teams Chats": "Teams Interactions",
    "Q5 — Teams Chat": "Teams Interactions",
    "Q5 — Teams Chats (Activity": "Teams Interactions",
    "Q6 — Files": "Files Accessed / Modified",
    "Q6 — Files Touched": "Files Accessed / Modified",
    "Q2 — Emails Sent": "Emails Sent",
    "New People First Appeared": "People Signals — New This Week",
    "Key Themes & Technical Highlights": "Key Themes & Technical Highlights",
    "Cross-Project Coverage": "Cross-Project Coverage",
    "Key Decisions & Outcomes": "Key Decisions",
    "Emails — Important Threads": "Notable Emails",
}


def parse_date_from_text(text: str) -> date | None:
    """Extract the Monday start date from various header/body formats."""
    # Strategy: Try multiple patterns on first ~15 lines

    # Pattern 1: "Month Day – [Month] Day, Year" or "Month Day–Day, Year"
    # Handles: "August 26 – September 1, YYYY", "March 3–9, YYYY"
    pat1 = re.compile(
        r'(\w+)\s+(\d{1,2})\s*[–—-]\s*(?:\w+\s+)*(\d{1,2}),?\s*(\d{4})'
    )

    # Pattern 2: "Date range: ... Month Day ... Year"
    pat2 = re.compile(
        r'[Dd]ate\s+range.*?(\w+)\s+(\d{1,2})\s*[–—-].*?(\d{4})'
    )

    # Pattern 3: "Mon Month Day – ... Year" (e.g., "Mon Sep 16 – Sunday Sep 22, YYYY")
    pat3 = re.compile(
        r'(?:Mon(?:day)?|Tue|Wed|Thu|Fri|Sat|Sun)\w*\s+(\w+)\s+(\d{1,2})\s*[–—-].*?(\d{4})'
    )

    # Pattern 4: "(Month Day–Day)" with year elsewhere
    # e.g., "YYYY / September Week 3 (Sep 16–22)"
    pat4 = re.compile(
        r'(\d{4})\s*/?\s*\w+.*?\((\w+)\s+(\d{1,2})[–—-]'
    )

    # Pattern 5: "Month Day, Year – ..." (cross-year ranges)
    # e.g., "Dec 30, YYYY – Jan 5, YYYY"
    pat5 = re.compile(
        r'(\w+)\s+(\d{1,2}),\s*(\d{4})\s*[–—-]'
    )

    lines = text.split("\n")[:15]

    for line in lines:
        # Skip enrichment headers
        if "Sent Email Enrichment" in line:
            continue

        # Try Pattern 1 first (most common)
        m = pat1.search(line)
        if m:
            month_str, day_str, _, year_str = m.groups()
            month_num = MONTH_MAP.get(month_str.lower())
            if month_num:
                try:
                    return date(int(year_str), month_num, int(day_str))
                except ValueError:
                    pass

        # Try Pattern 2
        m = pat2.search(line)
        if m:
            month_str, day_str, year_str = m.groups()
            month_num = MONTH_MAP.get(month_str.lower())
            if month_num:
                try:
                    return date(int(year_str), month_num, int(day_str))
                except ValueError:
                    pass

        # Try Pattern 3
        m = pat3.search(line)
        if m:
            month_str, day_str, year_str = m.groups()
            month_num = MONTH_MAP.get(month_str.lower())
            if month_num:
                try:
                    return date(int(year_str), month_num, int(day_str))
                except ValueError:
                    pass

        # Try Pattern 4
        m = pat4.search(line)
        if m:
            year_str, month_str, day_str = m.groups()
            month_num = MONTH_MAP.get(month_str.lower())
            if month_num:
                try:
                    return date(int(year_str), month_num, int(day_str))
                except ValueError:
                    pass

        # Try Pattern 5 (cross-year ranges like "Dec 30, YYYY – Jan 5, YYYY")
        m = pat5.search(line)
        if m:
            month_str, day_str, year_str = m.groups()
            month_num = MONTH_MAP.get(month_str.lower())
            if month_num:
                try:
                    return date(int(year_str), month_num, int(day_str))
                except ValueError:
                    pass

    return None


def iso_week_string(d: date) -> str:
    iso = d.isocalendar()
    return f"{iso[0]}-W{iso[1]:02d}"


def date_range_display(d: date) -> str:
    end = date.fromordinal(d.toordinal() + 6)
    if d.month == end.month:
        return f"{d.strftime('%B')} {d.day}–{end.day}, {d.year}"
    elif d.year == end.year:
        return f"{d.strftime('%B')} {d.day} – {end.strftime('%B')} {end.day}, {d.year}"
    else:
        return f"{d.strftime('%B')} {d.day}, {d.year} – {end.strftime('%B')} {end.day}, {end.year}"


def is_enrichment_only(text: str) -> bool:
    """True if the file is only a sent-email enrichment, not a full scrape."""
    lines = text.strip().split("\n")[:5]
    for line in lines:
        if "Sent Email Enrichment" in line:
            return True
    # Check if it starts with --- (YAML front matter) and has no calendar/Q4
    if lines and lines[0].strip() == "---" and "Q4" not in text[:500] and "Calendar" not in text[:500]:
        return True
    return False


def is_personal(line: str) -> bool:
    """True if a line references a personal calendar item."""
    lower = line.lower()
    local = private_override("work_reflection_personal_keywords", []) or (
        "family appointment", "caregiving", "dentist", "personal errands", "volunteering",
    )
    return any(kw in lower for kw in (*PERSONAL_KEYWORDS, *local))


def extract_project_refs(text: str) -> list[str]:
    """Identify project references from text."""
    checks = private_override("work_reflection_project_patterns", [])
    if not checks:
        return list(dict.fromkeys(
            name.strip().strip("*").strip()
            for name in re.findall(r"(?im)^[ \t]*(?:[-*][ \t]+)?(?:project|program|initiative):[ \t]*([^\n|]+)", text)
            if name.strip().strip("*").strip()
        ))
    return [name for name, pattern in checks if re.search(pattern, text)]


def extract_summary_line(text: str) -> str:
    """Get the README-style one-liner from the scrape header or summary."""
    # Look for "Summary" section
    m = re.search(r'^#{1,3}\s+Summary\s*\n+(.*?)(?=\n#{1,3}\s|\n---|\Z)',
                  text, re.MULTILINE | re.DOTALL)
    if m:
        summary = m.group(1).strip()
        if len(summary) > 20:
            return summary

    # Look for > **Priority:** or similar metadata lines
    m = re.search(r'\*\*Priority:\*\*\s*(.+)', text)
    if m:
        return m.group(1).strip()

    return ""


def split_into_sections(text: str) -> list[tuple[str, str, str]]:
    """Split text into (heading_level, heading_text, body) tuples.

    Returns sections in order, skipping the file header metadata.
    """
    sections = []
    # Find all headings
    heading_re = re.compile(r'^(#{1,4})\s+(.+)$', re.MULTILINE)
    matches = list(heading_re.finditer(text))

    if not matches:
        return sections

    for i, m in enumerate(matches):
        level = m.group(1)
        heading = m.group(2).strip()
        start = m.end()
        end = matches[i + 1].start() if i + 1 < len(matches) else len(text)
        body = text[start:end].strip()
        sections.append((level, heading, body))

    return sections


def should_skip_section(heading: str) -> bool:
    """True if this section should be excluded from the reflection."""
    for pat in SKIP_SECTION_PATTERNS:
        if re.match(pat, f"## {heading}", re.IGNORECASE):
            return True
    # Skip enrichment sections
    if "enrichment" in heading.lower():
        return True
    if heading.lower().startswith("e1") or heading.lower().startswith("e2"):
        return True
    return False


def rename_section(heading: str) -> str:
    """Rename Q-numbered headings to descriptive names."""
    for old, new in SECTION_RENAMES.items():
        if heading.startswith(old) or heading == old:
            return new
    # Generic Q-prefix cleanup
    m = re.match(r'Q\d+[\s—–.-]+(.+)', heading)
    if m:
        return m.group(1).strip()
    return heading


def filter_personal_from_body(body: str) -> str:
    """Remove personal calendar items from table rows and list items."""
    owner = profile_value("family.primary_user.name", "") or ""
    personal_row = (
        re.compile(rf"\*\*{re.escape(owner)}\*\*\s*✅\s*\|\s*0\s*\|\s*personal\s*\|?", re.I)
        if owner else None
    )
    filtered_lines = []
    for line in body.split("\n"):
        if is_personal(line) and ("|" in line or line.strip().startswith("-")):
            continue
        if ("personal block" in line.lower() and "|" in line) or (
            personal_row and personal_row.fullmatch(line.strip().removeprefix("|").strip())
        ):
            continue
        filtered_lines.append(line)
    return "\n".join(filtered_lines)


def count_meetings_in_body(body: str) -> int:
    """Count meeting rows in calendar tables."""
    count = 0
    for line in body.split("\n"):
        if "|" in line and not line.strip().startswith("|---"):
            cols = [c.strip() for c in line.split("|")]
            cols = [c for c in cols if c]
            if cols and not cols[0].startswith("#") and not cols[0].startswith("Time"):
                # Check it's a data row not a header
                if any(re.match(r'\d', c) for c in cols[:2]):
                    count += 1
    return count


def extract_decisions(sections: list[tuple[str, str, str]]) -> list[str]:
    """Extract key decision bullet points."""
    decisions = []
    for _, heading, body in sections:
        if "decision" in heading.lower() or "outcomes" in heading.lower():
            for line in body.split("\n"):
                line = line.strip()
                if line.startswith(("- ", "* ")):
                    item = line[2:].strip()
                    if len(item) > 10:
                        decisions.append(item)
    return decisions


def build_reflection(
    start_date: date,
    iso_week: str,
    text: str,
    relative_scrape: str,
) -> str:
    """Generate a rich reflection from scrape content."""
    summary = extract_summary_line(text)
    projects = extract_project_refs(text)
    project_field = (
        f"[{', '.join(projects)}]"
        if private_override("work_reflection_project_patterns", [])
        else json.dumps(projects, ensure_ascii=False)
    )
    sections = split_into_sections(text)
    decisions = extract_decisions(sections)

    date_display = date_range_display(start_date)
    now = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")

    # Count meetings from calendar sections
    meeting_count = 0
    for _, heading, body in sections:
        lower = heading.lower()
        if "calendar" in lower or lower.startswith("q4") or lower.startswith("q1"):
            meeting_count += count_meetings_in_body(body)

    # Count content sections for accomplishment estimate
    theme_count = sum(1 for _, h, _ in sections
                      if "theme" in h.lower() or "highlight" in h.lower())
    chat_threads = sum(1 for _, h, b in sections
                       if "teams" in h.lower() and "chat" in h.lower()
                       for line in b.split("\n") if line.strip().startswith("###"))

    accomplishment_count = len(decisions) + meeting_count + theme_count + chat_threads

    # --- Build output ---
    lines = [
        "---",
        f"accomplishment_count: {accomplishment_count}",
        "carry_forward_count: 0",
        "carry_forward_status: historical",
        f"created: '{now}'",
        "format_family: enriched",
        "generated_by: work/regenerate_reflections",
        "horizon: weekly",
        f"impact_summary: {len(decisions)} HIGH, {meeting_count} MEDIUM, 0 LOW",
        f"meeting_count: {meeting_count}",
        f"period: {iso_week}",
        f"project_refs: {project_field}",
        "schema_version: '1.0'",
        "source: backfill-enriched",
        f"source_file: '{relative_scrape}'",
        "---",
        "",
        f"## Weekly Reflection — {iso_week}",
        f"*{date_display}*",
        "",
        f"*[source: {relative_scrape}]*",
        "",
    ]

    # Week summary
    if summary:
        lines.append("### Week Summary")
        lines.append("")
        lines.append(summary)
        lines.append("")

    # Key Decisions (HIGH impact)
    if decisions:
        lines.append("### Key Decisions")
        lines.append("")
        for d in decisions:
            lines.append(f"- {d}")
        lines.append("")

    # Projects Active
    if projects:
        lines.append("### Projects Active This Week")
        lines.append("")
        for p in projects:
            lines.append(f"- {p}")
        lines.append("")

    # Now include all rich content sections
    seen_headings = {"Week Summary"}  # Already emitted above
    first_heading = sections[0][1] if sections else ""
    for level, heading, body in sections:
        if should_skip_section(heading):
            continue

        # Skip the very first header (title line)
        if heading == first_heading:
            continue

        # Skip sections with no useful body
        if not body or len(body.strip()) < 10:
            continue

        # Rename section heading
        display_heading = rename_section(heading)

        # Skip if already emitted (e.g., "Summary" when we already have "Week Summary")
        if display_heading in seen_headings or display_heading == "Summary":
            continue
        seen_headings.add(display_heading)

        # Filter personal items from calendar tables and meeting lists
        body = filter_personal_from_body(body)

        # Determine output heading level (### for main sections)
        out_level = "###"
        if len(level) >= 3:
            out_level = "####"

        lines.append(f"{out_level} {display_heading}")
        lines.append("")
        lines.append(body)
        lines.append("")

    return "\n".join(lines)


def collect_scrape_files() -> list[tuple[Path, str]]:
    """Collect all scrape files with relative paths, sorted by year/name."""
    files = []
    for year_dir in sorted(SCRAPE_DIR.iterdir()):
        if not year_dir.is_dir() or year_dir.name in ("staging",):
            continue
        for md_file in sorted(year_dir.iterdir()):
            if md_file.suffix == ".md" and md_file.name != ".keep":
                relative = f"work-scrape/{year_dir.name}/{md_file.name}"
                files.append((md_file, relative))
    return files


def main():
    if work_publication.enrolled() and not work_publication.covers(SCRAPE_DIR):
        raise work_publication.WorkPublicationBlocked(
            "reflection regeneration held: scrape input is outside the bound Work roots"
        )

    scrape_files = collect_scrape_files()
    print(f"Found {len(scrape_files)} scrape files")

    results = []
    skipped = []
    week_to_sources: dict[str, list[tuple[Path, str]]] = {}

    with work_publication.session(), work_publication.batch():
        # First pass: parse dates and group by ISO week
        for scrape_path, relative_path in scrape_files:
            text = scrape_path.read_text(encoding="utf-8")

            if is_enrichment_only(text):
                skipped.append((scrape_path.name, "enrichment-only"))
                continue

            start_date = parse_date_from_text(text)
            if not start_date:
                skipped.append((scrape_path.name, "date-parse-failed"))
                continue

            iso_week = iso_week_string(start_date)
            if iso_week not in week_to_sources:
                week_to_sources[iso_week] = []
            week_to_sources[iso_week].append((scrape_path, relative_path))

        # Second pass: generate reflections in ascending order
        for iso_week in sorted(week_to_sources.keys()):
            sources = week_to_sources[iso_week]
            best_path, best_rel = max(
                sources,
                key=lambda s: s[0].stat().st_size,
            )

            text = best_path.read_text(encoding="utf-8")
            start_date = parse_date_from_text(text)
            if start_date is None:
                raise ValueError(f"date disappeared for {best_path.name}")

            output_file = REFLECTIONS_DIR / f"weekly-{iso_week}.md"
            reflection = build_reflection(start_date, iso_week, text, best_rel)

            def legacy_write(
                path: Path = output_file,
                content: str = reflection,
            ) -> None:
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text(content, encoding="utf-8")

            work_publication.publish_text(
                output_file,
                reflection,
                legacy=legacy_write,
            )
            results.append((iso_week, start_date, output_file.name, best_rel))

    # Summary
    print(f"\nRegenerated {len(results)} reflections in ascending order:")
    for iso_week, start_date, filename, source in results:
        print(f"  OK: {iso_week} ({start_date}) <- {source} -> {filename}")

    if skipped:
        print(f"\nSkipped {len(skipped)} files:")
        for name, reason in skipped:
            print(f"  {name}: {reason}")

    # Check gaps
    if results:
        all_weeks = sorted(r[0] for r in results)
        print(f"\nWeek range: {all_weeks[0]} to {all_weeks[-1]}")
        print(f"Total weeks covered: {len(all_weeks)}")


if __name__ == "__main__":
    main()
