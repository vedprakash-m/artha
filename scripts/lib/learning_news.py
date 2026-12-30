"""News for active roadmaps and dated Learning results from last month."""

from __future__ import annotations

import re
from collections.abc import Mapping
from datetime import date, timedelta
from pathlib import Path

from lib import catchup_digest, learning_records


_HINT = "Read `prompts/learning.md` before using this"
_NEWS_RULE = ("News alone changes nothing. At most one proposal, and only if there is no Decide question. "
              "It names source and date, uncertainty, affected steps, time, proof, cost, and what happens if I do nothing. "
              "If I decline, add a dated Declined line to that roadmap.")
_INCOMPLETE_RULE = 'Do not say "nothing new".'
_MONTH_RULE = ("Leave out a result this run disputes. If it is disputed, change its old line to the word disputed "
               "and put the old word in the note.")
_MONTH_NEXT_RULE = "Its next step does not mention the review."
_NEWS = {"rss_feed", "api_discovery", "news", "news_feed"}
_MONTHS = ("January", "February", "March", "April", "May", "June", "July", "August",
           "September", "October", "November", "December")
_BAD = {"failed", "refused", "capped", "truncated", "partial", "degraded", "unavailable",
        "anomaly", "timeout", "error"}
_COMPLETE = {"complete", "completed", "complete_with_held", "completed_with_held"}


def _get(value, key, default=None):
    if isinstance(value, Mapping):
        return value.get(key, default)
    return getattr(value, key, default)


def _mail(source: str) -> bool:
    return "mail" in source or "email" in source


def _source(record) -> str:
    return str(_get(record, "source") or _get(record, "source_tag") or "").casefold()


def _rows(records):
    if isinstance(records, Mapping):
        if "source" in records or "source_tag" in records:
            records = [records]
        else:
            records = [row for rows in records.values() for row in rows]
    for index, row in enumerate(records or (), 1):
        if isinstance(row, (list, tuple)) and len(row) == 2 and isinstance(row[1], Mapping):
            number, record = row
        elif isinstance(row, Mapping):
            number, record = row.get("line", row.get("line_number", index)), row
        else:
            continue
        if isinstance(number, int) and isinstance(record, Mapping):
            yield number, record


def _title(record) -> str:
    value = next((record.get(key) for key in ("subject", "title", "summary") if record.get(key)), "")
    return str(value) if value else ""


def _matches(title: str, terms) -> bool:
    for term in terms:
        for match in re.finditer(re.escape(term), title, re.IGNORECASE):
            before = title[match.start() - 1] if match.start() else ""
            after = title[match.end()] if match.end() < len(title) else ""
            if not (before and (before.isalpha() or before.isdigit()) or
                    after and (after.isalpha() or after.isdigit())):
                return True
    return False


def _marketing(record, whitelist) -> bool:
    marker = record.get("marketing")
    category = str(record.get("marketing_category") or "").casefold()
    if isinstance(marker, bool):
        return marker
    if isinstance(marker, str) and marker.casefold() in {"true", "false"}:
        return marker.casefold() == "true"
    if category in {"newsletter", "promotional", "marketing"}:
        return True
    if category == "auto-notification":
        return False
    from email_classifier import classify_email
    copy = dict(record)
    sender = copy.get("sender") or copy.get("from") or copy.get("from_email")
    subject = copy.get("subject") or copy.get("title")
    copy["sender"] = sender if isinstance(sender, str) else ""
    copy["subject"] = subject if isinstance(subject, str) else ""
    return bool(classify_email(copy, custom_whitelist=whitelist).get("marketing"))


def _status(value) -> str:
    status = _get(value, "status", "")
    return str(status() if callable(status) else status or "").casefold()


def _held(value) -> int | bool:
    held = _get(value, "held")
    if type(held) is int and held > 0:
        return held
    if held is True or _get(value, "held_senders"):
        return True
    reason = str(_get(value, "reason") or _get(value, "error") or "")
    count = re.search(r"(?<!\d)([1-9]\d*)\s+held\b", reason, re.I)
    if count:
        return int(count[1])
    if re.search(r"\bheld\b", reason, re.I) and re.search(r"\bsender\b", reason, re.I):
        return True
    return False


def _coverage(coverage, unreadable=()) -> str:
    if isinstance(coverage, Mapping) and isinstance(coverage.get("results"), Mapping):
        coverage = coverage["results"]
    if isinstance(coverage, Mapping):
        entries = coverage.items()
    else:
        entries = ((_get(value, "connector") or _get(value, "name"), value) for value in coverage or ())
    gaps = []
    for name, value in entries:
        if not isinstance(name, str):
            continue
        name = str(name)
        status = _status(value) if not isinstance(value, str) else value.casefold()
        held = _held(value)
        issues = []
        if status in _BAD or status == "held" and not _mail(name.casefold()):
            issues.append(status)
        elif status and status not in _COMPLETE and status not in {"expected_skip", "skipped", "disabled"}:
            if status != "held":
                issues.append(status)
        for key in ("failed", "capped", "truncated", "refused", "rejected"):
            if _get(value, key) and key not in issues:
                issues.append(key)
        if _get(value, "coverage_gap"):
            issues.append("coverage gap")
        note = str(_get(value, "note") or "").casefold()
        if note == "newest items only":
            issues.append("newest items only (item limit)")
        scopes = _get(value, "scopes", ()) or ()
        for scope in scopes:
            scope_status = _status(scope)
            if scope_status in _BAD and scope_status not in issues:
                issues.append(scope_status)
            if scope_status in {"held", "complete_with_held", "completed_with_held"}:
                held = held or _held(scope) or True
            elif _mail(name.casefold()):
                held = held or _held(scope)
        if status in {"held", "complete_with_held", "completed_with_held"} and _mail(name.casefold()):
            held = held or True
        if held and _mail(name.casefold()):
            issues.append(f"held mail ({held})" if type(held) is int else "held mail")
        if issues:
            gaps.append(f"{name}: {', '.join(issues)}")
    if unreadable:
        gaps.append(f"evidence: unreadable lines {', '.join(f'L{line}' for line in unreadable)}")
    return "Coverage: incomplete: " + "; ".join(gaps) if gaps else "Coverage: complete"


def news_section(records, learning_text: str, coverage, active_goal_ids) -> list[str]:
    roads, errors = learning_records.parse_roadmaps(learning_text)
    roads = [road for road in roads if road.status == "active" and road.watch_terms]
    if not roads and not errors:
        return []
    titles = []
    unreadable = []
    whitelist = None
    for number, record in _rows(records):
        source = _source(record)
        if source == "unreadable":
            unreadable.append(number)
            continue
        kind = str(record.get("type") or record.get("record_type") or "").casefold()
        mail = _mail(source) or kind in {"email", "message"}
        if mail and (record.get("marketing") is None and not record.get("marketing_category")):
            if whitelist is None:
                from email_classifier import _load_custom_whitelist
                whitelist = _load_custom_whitelist()
        if (source in _NEWS or mail) and not (mail and _marketing(record, whitelist)):
            title = _title(record)
            if title:
                titles.append((number, title))
    coverage_line = _coverage(coverage, unreadable)
    lines = ["## News for active roadmaps", coverage_line]
    raw = learning_text.splitlines()
    has_matches = False
    for road in roads:
        matches = [(number, title) for number, title in titles if _matches(title, road.watch_terms)]
        total = len(matches)
        has_matches = has_matches or bool(total)
        shown = min(total, 10)
        lines.append(f"- {road.id} | {road.title} | {shown} shown, {total} {'match' if total == 1 else 'matches'} total")
        lines.extend(f"- L{number} | {title}" for number, title in matches[:10])
        lines.extend(raw[item.line - 1] for item in road.dated_lines if item.kind.casefold() == "declined")
    if errors:
        lines.append(catchup_digest._unreadable_lines([line for line, _ in errors]))
    lines.append(_HINT)
    if has_matches:
        lines.append(_NEWS_RULE)
    if coverage_line.startswith("Coverage: incomplete"):
        lines.append(_INCOMPLETE_RULE)
    return lines


def _archived(briefings_dir: Path, today: date, label: str) -> bool:
    try:
        paths = sorted(briefings_dir.iterdir())
    except OSError:
        return False
    for path in paths:
        match = catchup_digest._ARCHIVE.fullmatch(path.name)
        day = catchup_digest._date(match[1]) if match else None
        if not day or day > today:
            continue
        try:
            if path.is_symlink() or not path.is_file():
                continue
            lines = path.read_text(encoding="utf-8").splitlines()
        except (OSError, UnicodeError):
            continue
        if any(label in line and catchup_digest._question(line.replace(label, "Decide R0:", 1)) == "R0"
               for line in lines):
            return True
    return False


def month_section(learning_text: str, briefings_dir: Path, today: date | str) -> list[str]:
    day = catchup_digest._date(today)
    if day is None or (day.year, day.month) == (1, 1):
        return []
    previous = day.replace(day=1) - timedelta(days=1)
    label = f"Learning, {_MONTHS[previous.month - 1]} {previous.year}:"
    results, errors = learning_records.parse_results(learning_text)
    results = [result for result in results if result.date and (result.date.year, result.date.month) ==
               (previous.year, previous.month) and result.word not in {"partial", "disputed"}]
    if not results or _archived(briefings_dir, day, label):
        return []
    lines = ["## Learning last month", label, *(result.raw for result in results)]
    if errors:
        lines.append(catchup_digest._unreadable_lines([line for line, _ in errors]))
    return [*lines, _HINT, _MONTH_NEXT_RULE, _MONTH_RULE]
