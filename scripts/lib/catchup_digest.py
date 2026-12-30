"""A short reading copy of a Catch-up's evidence, so that a chat does not have to read every record."""
from __future__ import annotations

import json
import re
import unicodedata
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any

BODY = 450
NEWS = 25
_MAIL = re.compile(r"email|gmail|mail")
_NEWS = {"rss_feed", "api_discovery"}
_ALERTS = ("binary_sensor.", "lock.", "alarm_control_panel.", "siren.", "cover.")
_CLOSED = {"done", "closed", "expired", "not_proceeding", "cancelled"}
_ARCHIVE = re.compile(r"(\d{4}-\d{2}-\d{2})\.md")
_DECIDE = re.compile(r"Decide ((?:G-\d+|R\d+)):")
_GOAL = re.compile(r"G-(\d+)")
_ROADMAP = re.compile(r"R(\d+)")
_ROADMAP_RESULT = re.compile(r"^R\d+(?=/S\d+\.\d+(?=\s|$)|(?=\s|$))")
_PREFIX = re.compile(r"(?:[0-9#*]\ufe0f?\u20e3|\d+[.)]\s*)")
_BRIEFING_GOAL_RULE = "Any Goal may be named when this run saved a result, a new number or another new fact about it. This covers every part of the Briefing."
_DECISION_RULE = "Ask exactly one question today, about: Copy its first words exactly."
_WEEKLY_DECISION_RULE = "If today's Briefing is the weekly one: one Decide line for each of these, in the Goal Review, no Goal Heartbeat. In any other format: only the first. Copy its first words exactly."
_LATER_DECISION_RULE = "Leave these for another day. Use the next one only if this run changed or learned something new about the one above:"
_LEARNING_HINT = "Read `prompts/learning.md` before using this"
_DUE_RULE = ("Say that this is due, and its review or target date, only in the Decide line. "
             "Not in ONE THING, the Learning paragraph, a Domain summary or anywhere else. "
             "ONE THING is something other than this decision.")


def _flat(value: Any, limit: int) -> str:
    text = " ".join(str(value or "").split())
    return text if len(text) <= limit else text[:limit].rstrip() + " [cut]"


def _record(line: int, record: dict, limit: int) -> str:
    title = record.get("subject") or record.get("summary") or record.get("id")
    parts = [f"- L{line}", _flat(record.get("date_iso") or record.get("start"), 25), _flat(record.get("from"), 60),
             _flat(title, 160)]
    if record.get("end"):
        parts.append(f"until {_flat(record['end'], 25)}")
    for key in ("location", "status", "importance"):
        if record.get(key) and record[key] != "normal":
            parts.append(f"{key}: {_flat(record[key], 80)}")
    body = record.get("body") or record.get("description") or record.get("snippet")
    text = " | ".join(part for part in parts if part)
    return text + (f"\n  {_flat(body, limit)}" if body and body != title else "")


def _open_items(root: Path) -> list[str]:
    from planning_signals import _parse_open_item_blocks
    path = root / "state" / "open_items.md"
    if not path.is_file():
        return ["- none"]
    rows = [item for item in _parse_open_item_blocks(path.read_text(encoding="utf-8"))
            if str(item.get("status", "open")).lower() not in _CLOSED]
    numbers = [int(n) for n in re.findall(r"\bOI-(\d+)\b", path.read_text(encoding="utf-8"))]
    return [f"Next free number: OI-{max(numbers, default=0) + 1:03d}"] + [
        f"- {item.get('id')} | {item.get('priority')} | due {item.get('deadline') or 'none'} | "
        f"{item.get('source_domain')} | {_flat(item.get('description'), 300)}" for item in rows
    ]


def _date(value: Any) -> date | None:
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    if isinstance(value, str) and re.fullmatch(r"\d{4}-\d{2}-\d{2}", value):
        try:
            return date.fromisoformat(value)
        except ValueError:
            pass
    return None


def _goal_rows(root: Path) -> list[dict]:
    import yaml

    path = root / "state" / "goals.md"
    content = path.read_text(encoding="utf-8")
    match = re.match(r"\A---[ \t]*\r?\n(.*?)^---[ \t]*(?:\r?\n|\Z)", content, re.MULTILINE | re.DOTALL)
    if not match:
        raise ValueError("Goal frontmatter is missing")
    data = yaml.load(match[1], Loader=yaml.BaseLoader)
    if not isinstance(data, dict) or not isinstance(data.get("goals"), list):
        raise ValueError("Goals are not a list")
    if any(not isinstance(row, dict) for row in data["goals"]):
        raise ValueError("Goals are not records")
    return data["goals"]


def _question(line: str) -> str | None:
    i = 0
    while i < len(line):
        prefix = _PREFIX.match(line, i)
        if prefix:
            i = prefix.end()
            continue
        char = line[i]
        if (char.isspace() or char in "-+*_`•·" or unicodedata.category(char) in {"So", "Sk", "Mn"}
                or char == "\u200d"):
            i += 1
            continue
        match = _DECIDE.match(line, i)
        return match[1] if match else None
    return None


def _questions(root: Path, today: date) -> tuple[dict[str, date], date | None]:
    asked: dict[str, date] = {}
    newest = None
    try:
        paths = sorted((root / "briefings").iterdir())
    except OSError:
        return asked, newest
    for path in paths:
        match = _ARCHIVE.fullmatch(path.name)
        day = _date(match[1]) if match else None
        if not day or day > today:
            continue
        try:
            if path.is_symlink() or not path.is_file():
                continue
            newest = max(newest, day) if newest else day
            lines = path.read_text(encoding="utf-8").splitlines()
        except (OSError, UnicodeError):
            continue
        for line in lines:
            identity = _question(line)
            if identity and (identity not in asked or day > asked[identity]):
                asked[identity] = day
    return asked, newest


def _goal_due(goal: dict, today: date) -> tuple[date, date | None, date | None] | None:
    target = _date(goal.get("target_date"))
    progress = _date(goal.get("last_progress"))
    metric = goal.get("metric")
    if isinstance(metric, dict) and metric.get("kind") in {"outcome", "habit"}:
        if not target:
            return None
        base = target + timedelta(days=1)
    elif target and target < today and (not progress or progress < target):
        base = target + timedelta(days=1)
    elif progress or (progress := _date(goal.get("created"))):
        base = progress + timedelta(days=30)
    else:
        return None
    waits = [_date(goal.get(name)) for name in ("next_action_date", "review_date")]
    later = max((wait for wait in waits if wait and wait > base), default=base)
    if (later - base).days > 60:
        later = base + timedelta(days=60)
    return later, target, _date(goal.get("last_progress"))


def _unreadable_lines(numbers) -> str:
    ordered = sorted(set(numbers))
    return f"- Learning: unreadable lines {', '.join(map(str, ordered))} ({', '.join(f'L{n}' for n in ordered)})"


def _roadmap_data(root: Path) -> tuple[list, dict[str, date], list[int]]:
    from lib.learning_records import _named_steps, parse_results, parse_roadmaps

    text = (root / "state" / "learning.md").read_text(encoding="utf-8")
    roadmaps, roadmap_errors = parse_roadmaps(text)
    results, result_errors = parse_results(text)
    dates: dict[str, date] = {}
    for result in results:
        match = _ROADMAP_RESULT.match(result.subject)
        identities = {key.split("/")[0] for key in _named_steps(result, roadmaps)}
        if match:
            identities.add(match[0])
        if result.date and result.word != "disputed":
            for identity in identities:
                if identity not in dates or result.date > dates[identity]:
                    dates[identity] = result.date
    return roadmaps, dates, sorted({line for line, _ in [*roadmap_errors, *result_errors]})


def _roadmap_due(roadmap: Any, results: dict[str, date], asked: dict[str, date],
                 today: date, active_goals: set[str] | None) -> tuple[date, date | None] | None:
    review = roadmap.review_date
    question = asked.get(roadmap.id)
    reset = review is not None and question is not None and question >= review
    if reset:
        review = question + timedelta(days=90)
    progress = max([day for day in [results.get(roadmap.id), *(line.date for line in roadmap.dated_lines)]
                    if day is not None], default=None)
    if active_goals is None and any(stage.goal_id for stage in roadmap.stages):
        fallback = None
    elif active_goals is not None and any(stage.goal_id in active_goals for stage in roadmap.stages):
        fallback = None
    else:
        fallback = progress + timedelta(days=30) if progress else None
    dates = [day for day in (review, fallback) if day is not None]
    if not dates:
        return None
    passed = [day for day in dates if day <= today]
    due = max(passed) if passed else min(dates)
    return due, progress


def _decisions(goals: list[dict] | None, asked: dict[str, date], today: date,
               newest: date | None = None, learning: tuple[list, dict[str, date], list[int]] | None = None) -> list[str]:
    unreadable = _unreadable_lines(learning[2]) if learning is not None and learning[2] else None
    if today in asked.values():
        return ["- none", *([unreadable] if unreadable else [])]
    unavailable = []
    if goals is None:
        unavailable.append("- Goals: unavailable")
    if learning is None:
        unavailable.append("- Roadmaps: unavailable")
    candidates = []
    goal_candidates = set()
    active_goals = set()
    for goal in goals or []:
        identity = goal.get("id")
        match = _GOAL.fullmatch(identity) if isinstance(identity, str) else None
        if not match or goal.get("status") != "active":
            continue
        active_goals.add(identity)
        try:
            due = _goal_due(goal, today)
        except (OverflowError, ValueError, TypeError):
            continue
        if not due:
            continue
        day, target, progress = due
        if day > today or (identity in asked and (asked[identity] >= day or (today - asked[identity]).days < 30)):
            continue
        goal_candidates.add(identity)
        candidates.append((day, 0, int(match[1]), identity, goal, target, progress))
    if learning is not None:
        for roadmap in learning[0]:
            match = _ROADMAP.fullmatch(roadmap.id)
            if not match or roadmap.status != "active":
                continue
            try:
                due = _roadmap_due(roadmap, learning[1], asked, today, active_goals if goals is not None else None)
            except (OverflowError, ValueError, TypeError):
                continue
            if not due:
                continue
            day, progress = due
            if day > today or (roadmap.id in asked and (asked[roadmap.id] >= day
                                                        or (today - asked[roadmap.id]).days < 30)):
                continue
            if any(stage.goal_id in goal_candidates or (stage.goal_id in asked
                   and (today - asked[stage.goal_id]).days < 30) for stage in roadmap.stages):
                continue
            candidates.append((day, 1, int(match[1]), roadmap.id, roadmap, roadmap.review_date, progress))
    if not candidates:
        return [*(unavailable or ["- none"]), *([unreadable] if unreadable else [])]
    weekly = today.weekday() == 0 and newest != today
    lines = [*unavailable, _WEEKLY_DECISION_RULE if weekly else _DECISION_RULE]
    for index, (day, kind, _, identity, record, target, progress) in enumerate(sorted(candidates, key=lambda row: row[:3])):
        if index == 1 and not weekly:
            lines.append(_LATER_DECISION_RULE)
        title = record.get("title") if not kind else record.title
        lines.append(f"- Decide {identity}: {_flat(title or identity, 160)} | "
                     f"{'target' if not kind else 'review'} {target or 'none'} | "
                     f"last progress {progress or 'none'} | due {day}")
        if weekly or index == 0:
            lines.append(_DUE_RULE)
    if any(kind or record.get("category") == "learning" for _, kind, _, _, record, _, _ in candidates):
        lines.append(_LEARNING_HINT)
    if unreadable:
        lines.append(unreadable)
    return lines


def _goal_order(goal: dict) -> tuple[int, int, str]:
    identity = str(goal.get("id", ""))
    match = _GOAL.fullmatch(identity)
    return (0, int(match[1]), identity) if match else (1, 0, identity)


def _briefing_goals(goals: list[dict] | None, newest: date | None, today: date) -> list[str]:
    if goals is None:
        return ["unavailable", _BRIEFING_GOAL_RULE]
    active = [goal for goal in goals if goal.get("status") == "active" and isinstance(goal.get("id"), str)
              and goal["id"]]
    if not active:
        return ["none", _BRIEFING_GOAL_RULE]
    may, external, rest = [], [], []
    for goal in sorted(active, key=_goal_order):
        identity = goal["id"]
        target = _date(goal.get("target_date"))
        dates = [("target", target), ("next action", _date(goal.get("next_action_date")))]
        missed = [(label, day) for label, day in dates if day and newest and newest < day < today]
        near = [(label, day) for label, day in dates if day and abs((day - today).days) <= 7]
        missed = [(label, day) for label, day in missed if (label, day) not in near]
        external_dates = [(label, day) for label, day in dates if day and 0 <= (day - today).days <= 30]
        if near or missed:
            reasons = [f"{label} {day}" for label, day in near]
            reasons.extend(f"{label} passed {day}, not named since" for label, day in missed)
            may.append(f"{identity} ({', '.join(reasons)})")
        elif external_dates:
            external.append(f"{identity} ({', '.join(f'{label} {day}' for label, day in external_dates)})")
        else:
            rest.append(identity)
    lines = []
    if may:
        lines.append("May be named: " + "; ".join(may))
    if external:
        lines.append("Date within 30 days: " + "; ".join(external)
                     + ". If someone else set it (an agency, exam board or court), show it as an Alert. If not, do not name it.")
    if rest:
        lines.append("Do not name, except in the Decide line or the weekly Goal Review: " + ", ".join(rest))
    if any(goal.get("category") == "learning" for goal in active):
        lines.append(_LEARNING_HINT)
    return [*lines, _BRIEFING_GOAL_RULE]


def _alone(fallback: Any, section: Any, *args: Any) -> Any:
    """One section that fails must not stop the rest of the digest."""
    try:
        return section(*args)
    except Exception:
        return fallback


def _learning_text(root: Path) -> str:
    return (root / "state" / "learning.md").read_text(encoding="utf-8")


def _news_section(root: Path, records: list[tuple[int, dict]], coverage: Any, active_goals: set[str] | None) -> list[str]:
    from lib.learning_news import news_section
    return news_section(records, _learning_text(root), coverage, active_goals)


def _month_section(root: Path, today: date) -> list[str]:
    from lib.learning_news import month_section
    return month_section(_learning_text(root), root / "briefings", today)


def build(evidence: Path, root: Path, local_date: date | str | None = None, coverage: Any = None) -> str:
    """Every source is named with its count; what is left out is said, never hidden."""
    today = _date(local_date) or date.today()
    asked, newest = _alone(({}, None), _questions, root, today)
    goals = _alone(None, _goal_rows, root)
    learning = _alone(None, _roadmap_data, root)
    decisions = _alone(["- Goals: unavailable"], _decisions, goals, asked, today, newest, learning)
    briefing_goals = _alone(["unavailable", _BRIEFING_GOAL_RULE], _briefing_goals, goals, newest, today)
    groups: dict[str, list[tuple[int, dict]]] = {}
    records = []
    with evidence.open("rb") as stream:
        for number, line in enumerate(stream, 1):
            try:
                record = json.loads(line.decode("utf-8"))
                if not isinstance(record, dict):
                    raise ValueError("unreadable record")
            except (UnicodeDecodeError, ValueError):
                record = {"source": "unreadable", "subject": "unreadable record"}
            if isinstance(record, dict):
                records.append((number, record))
                groups.setdefault(str(record.get("source") or "unknown"), []).append((number, record))
    out = ["# Catch-up digest", "",
           "Each entry starts with its line number in evidence.jsonl. To read one in full, view only that line.",
           "[cut] marks shortened text: never state a detail from it that the full line does not confirm.", "",
           "## Open Items that are not closed", *_open_items(root), "",
           "## Decisions due", *decisions, "",
           "## Goals in this Briefing", *briefing_goals]
    active_goals = ({goal["id"] for goal in goals if isinstance(goal.get("id"), str) and goal.get("status") == "active"}
                    if goals is not None else None)
    news = _alone(None, _news_section, root, records, coverage, active_goals)
    month = _alone(None, _month_section, root, today)
    if news is None:
        news = ["## News for active roadmaps", "- unavailable"]
    if month is None:
        month = ["## Learning last month", "- unavailable"]
    if news:
        out.extend(["", *news])
    if month:
        out.extend(["", *month])
    order = sorted(groups, key=lambda name: (name in _NEWS or name == "homeassistant", not _MAIL.search(name), name))
    listed = sum(len(rows) for name, rows in groups.items() if name not in _NEWS and name != "homeassistant")
    limit = max(120, min(BODY, 60_000 // max(listed, 1)))  # many mails: shorter entries, never fewer
    for name in order:
        rows = sorted(groups[name], key=lambda row: str(row[1].get("date_iso") or row[1].get("start") or ""), reverse=True)
        total = len(rows)
        if name in _NEWS:
            shown = [f"- L{line} | {_flat(row.get('subject'), 160)}" for line, row in rows[:NEWS]]
        elif name == "homeassistant":
            rows = [row for row in rows if str(row[1].get("entity_id")).startswith(_ALERTS)]
            shown = [f"- L{line} | {_flat(row.get('entity_id'), 80)}: {_flat(row.get('state'), 40)}" for line, row in rows]
        else:
            shown = [_record(line, row, limit) for line, row in rows]
        rest = total - len(shown)
        out += ["", f"## {name}: {total} records" + (f", {rest} not listed here" if rest else ""), *shown]
    unique = []
    for line in out:
        if line != _LEARNING_HINT or line not in unique:
            unique.append(line)
    return "\n".join(unique) + "\n"
