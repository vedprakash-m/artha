"""Library search, counts and guarded saves for Learning."""

from __future__ import annotations

import csv
import ctypes
import hashlib
import io
import json
import os
import re
import secrets
import stat
import sys
import unicodedata
from collections import Counter, defaultdict, deque
from dataclasses import dataclass, field
from datetime import date
from pathlib import Path


FOLDER_COMMANDS_ENABLED = False
MAX_BYTES = int(2.5 * 1024 * 1024)
WARN_BYTES = 2 * 1024 * 1024
_KINDS = {"book", "course", "portal"}
_GOT = {"bought", "gift", "borrowed", "subscription", "sample", "unknown"}
_STATUS = {"reading", "next", "paused", "stopped", "reference", "read before", "same as", "-"}
_ACCESS = {"open", "lent", "lost", "ended", "gone", "unknown"}
_HEADERS = {
    "Items": ("ID", "Kind", "Title", "By", "Topic", "Status"),
    "Copies": ("Item", "Form", "Place", "Got", "Access", "Checked"),
    "Modules": ("Course", "No", "Module", "Contains", "Where"),
}
_ID = re.compile(r"LIB-\d+")
_EMAIL = re.compile(r"[\w.!#$%&'*+/=?^`{|}~-]+@[\w-]+(?:\.[\w-]+)+")
_PATH = re.compile(r"(?:^|[\s([`'\"“”‘’])(?:[A-Za-z]:(?:[\\/]|(?=[^\s]))|\\\\|//[^/\s]|/(?!/)[^\s/\\`'\"\[\]():,;!?|<>]+(?:[\\/][^\s/\\`'\"\[\]():,;!?|<>]+)*|~[/\\])")
_PRICE = re.compile(r"(?:[$£€¥]\s*\d|\b(?:USD|EUR|GBP|CAD|AUD)\s*\d|\b\d+(?:[.,]\d{2})?\s*(?:USD|EUR|GBP|CAD|AUD)\b)")


@dataclass
class Item:
    id: str
    kind: str
    title: str
    by: str
    topic: str
    status: str
    line: int = 0
    raw: str = ""


@dataclass
class Copy:
    item: str
    form: str
    place: str
    got: str
    access: str
    checked: str
    line: int = 0
    raw: str = ""


@dataclass
class Module:
    course: str
    no: str
    module: str
    contains: str
    where: str
    line: int = 0
    raw: str = ""


@dataclass
class Library:
    items: list[Item] = field(default_factory=list)
    copies: list[Copy] = field(default_factory=list)
    modules: list[Module] = field(default_factory=list)
    errors: list[tuple[int, str]] = field(default_factory=list)
    sections: dict[str, list[int]] = field(default_factory=dict)
    tables: dict[str, list] = field(default_factory=lambda: {name: [] for name in _HEADERS})
    raw: str = ""

    def __getitem__(self, key):
        if key in {"items", "copies", "modules", "errors"}:
            return getattr(self, key)
        if isinstance(key, str):
            return next((row for row in self.items if row.id == key), None)
        raise KeyError(key)


@dataclass
class Search:
    items: list[Item] = field(default_factory=list)
    modules: list[Module] = field(default_factory=list)
    items_total: int = 0
    modules_total: int = 0
    partial: bool = False
    output: str = ""


@dataclass
class Counts:
    owned: int = 0
    bought: int = 0
    unfinished: int = 0
    finished: int = 0
    output: str = ""


@dataclass
class PreviewRow:
    section: str
    values: list[str]
    line: int


@dataclass
class Preview:
    code: str = ""
    revision: str = ""
    rows: list[PreviewRow] = field(default_factory=list)
    counts: dict[str, int] = field(default_factory=dict)
    problems: list[tuple[int, str]] = field(default_factory=list)
    links: list[str] = field(default_factory=list)
    source: str | None = None
    output: str = ""
    options: dict = field(default_factory=dict)
    columns: str | None = None
    folder: str | list[str] | None = None
    many: bool = False
    header: bool = False


def _date(value):
    try:
        return date.fromisoformat(value) if re.fullmatch(r"\d{4}-\d{2}-\d{2}", value) else None
    except ValueError:
        return None


def _id(value):
    return bool(_ID.fullmatch(value))


def _status(value):
    return (value in _STATUS or value.startswith("reading: ") and bool(value[9:].strip())
            or bool(re.fullmatch(r"next [1-9]\d*", value))
            or bool(re.fullmatch(r"same as LIB-\d+", value)))


def _access(value):
    return (value in _ACCESS or value.startswith("via ") and bool(_ID.fullmatch(value[4:]))
            or value.startswith("until ") and _date(value[6:]) is not None)


def _got(value):
    parts = value.split(" ", 1)
    return parts[0] in _GOT and (len(parts) == 1 or bool(re.fullmatch(r"\d{4}(?:-\d{2}(?:-\d{2})?)?", parts[1])) and
                                  (len(parts[1]) < 7 or 1 <= int(parts[1][5:7]) <= 12) and
                                  (len(parts[1]) < 8 or _date(parts[1]) is not None))


def _cells(raw):
    return [cell.strip() for cell in raw.strip().strip("|").split("|")]


def _row(raw):
    return "| " + " | ".join(raw) + " |"


def _ending(line):
    return "\r\n" if line.endswith("\r\n") else "\n" if line.endswith("\n") else ""


def _section(line):
    match = re.match(r"^\s*##\s+(.+?)\s*$", line)
    return match.group(1) if match else None


def _row_error(section, cells):
    if len(cells) != len(_HEADERS[section]):
        return "unreadable row"
    if not _id(cells[0]):
        return "unreadable ID"
    if section == "Items":
        if cells[1] not in _KINDS:
            return "unknown kind"
        if not cells[2]:
            return "unreadable row"
        if not _status(cells[5]):
            return "unknown status"
    elif section == "Copies":
        if not cells[1]:
            return "missing form"
        if not cells[2]:
            return "unreadable row"
        if not _got(cells[3]):
            return "unknown got"
        if not _access(cells[4]):
            return "unknown access"
        if cells[5] != "-" and _date(cells[5]) is None:
            return "unreadable row"
    elif not re.fullmatch(r"[1-9]\d*", cells[1]) or not cells[2]:
        return "unreadable row"
    return None


def parse_library(text):
    """Read only tables; missing sections are empty, damaged sections are unavailable."""
    result = Library(raw=text)
    lines = text.splitlines(keepends=True)
    section = None
    header = False
    for index, line in enumerate(lines):
        raw = line.rstrip("\r\n")
        heading = _section(raw)
        if heading is not None or re.match(r"^\s*#(?:\s|$)", raw):
            if section and not header:
                result.errors.append((result.sections[section][-1] + 1, f"unreadable {section} header"))
            section = heading if heading in _HEADERS else None
            header = False
            if section:
                if section in result.sections:
                    result.errors.append((index + 1, f"duplicate {section} section"))
                result.sections.setdefault(section, []).append(index)
            continue
        if section is None:
            continue
        if not raw.strip():
            continue
        if not raw.lstrip().startswith("|"):
            if not header:
                continue
            result.errors.append((index + 1, f"unreadable {section} row"))
            result.tables[section].append((index + 1, (), raw))
            continue
        cells = _cells(raw)
        if not header:
            if tuple(cells) != _HEADERS[section]:
                result.errors.append((index + 1, f"unreadable {section} header"))
                section = None
                continue
            header = True
            continue
        if all(re.fullmatch(r":?-+:?", cell) for cell in cells):
            continue
        result.tables[section].append((index + 1, tuple(cells), raw))
        if reason := _row_error(section, cells):
            result.errors.append((index + 1, f"unreadable {section} row: {reason}"))
            continue
        row = (Item if section == "Items" else Copy if section == "Copies" else Module)(
            *cells, line=index + 1, raw=raw)
        getattr(result, section.lower()).append(row)
    if section and not header:
        result.errors.append((result.sections[section][-1] + 1, f"unreadable {section} header"))
    return result


def _identity(section, row):
    if section == "Items":
        return row.id
    if section == "Copies":
        return row.item, row.form, row.place
    return row.course, row.no


def _faults(parsed):
    return Counter(re.sub(r"^line \d+: ", "", reason) for reason in _issues(parsed))


def _issues(parsed, roadmap_uses=()):
    errors = [f"line {line}: {reason}" for line, reason in parsed.errors]
    ids = Counter(row.id for row in parsed.items)
    by_id = {row.id: row for row in parsed.items}
    via = {row.item: row for row in parsed.copies if row.access.startswith("via ")}
    for id_, count in ids.items():
        if count > 1:
            errors.extend([f"duplicate ID {id_}"] * (count - 1))
    for section in ("Copies", "Modules"):
        counts = Counter(_identity(section, row) for row in getattr(parsed, section.lower()))
        for key, count in counts.items():
            if count > 1:
                errors.extend([f"duplicate {section.lower()} row: {key[0]}"] * (count - 1))
    ids = set(ids)
    for row in parsed.copies:
        if row.item not in ids:
            errors.append(f"line {row.line}: missing link {row.item}")
        if row.access.startswith("via ") and row.access[4:] not in ids:
            errors.append(f"line {row.line}: missing link {row.access[4:]}")
        if row.access.startswith("via ") and row.access[4:] in ids:
            if by_id[row.access[4:]].kind != "portal":
                errors.append(f"line {row.line}: access link is not a portal")
            target = row.access[4:]
            seen = {row.item}
            while target in via:
                if target in seen:
                    errors.append(f"line {row.line}: access link loop")
                    break
                seen.add(target)
                target = via[target].access[4:]
    for row in parsed.modules:
        if row.course not in ids:
            errors.append(f"line {row.line}: missing link {row.course}")
    for item in parsed.items:
        if item.status.startswith("same as ") and item.status[8:] not in ids:
            errors.append(f"line {item.line}: missing link {item.status[8:]}")
        if item.status.startswith("same as "):
            seen = set()
            current = item.id
            while current in by_id and by_id[current].status.startswith("same as "):
                if current in seen:
                    errors.append(f"line {item.line}: duplicate link loop")
                    break
                seen.add(current)
                current = by_id[current].status[8:]
    pending = list(reversed(list(roadmap_uses.values() if isinstance(roadmap_uses, dict) else roadmap_uses)))
    while pending:
        value = pending.pop()
        if isinstance(value, str):
            errors.extend(f"missing library link {id_}" for id_ in re.findall(r"\bLIB-\d+\b", value) if id_ not in ids)
        elif isinstance(value, (list, tuple, set)):
            pending.extend(reversed(list(value)))
    return errors


def check_library(text, roadmap_uses=()):
    """Report row, ID and link problems without showing row text."""
    errors = _issues(parse_library(text), roadmap_uses)
    if len(text.encode()) > WARN_BYTES:
        errors.append("library passes 2 MiB")
    return errors


def check_library_change(old, new) -> list[str]:
    """Judge only what this save changes; old faults do not block unrelated edits."""
    before, after = parse_library(old), parse_library(new)
    errors = []
    old_tables, new_tables = before.tables, after.tables
    def heading_block(text, section):
        lines = text.splitlines()
        starts = [i for i, line in enumerate(lines) if _section(line) == section]
        if not starts:
            return ""
        return "\n".join("\n".join(lines[start:next((i for i in range(start + 1, len(lines))
                         if _section(lines[i]) is not None or re.match(r"^\s*#(?:\s|$)", lines[i])), len(lines))])
                         for start in starts)
    for section in _HEADERS:
        damaged = any(reason.startswith(("unreadable " + section + " header", "duplicate " + section + " section"))
                      for _, reason in after.errors)
        if damaged and (heading_block(old, section) != heading_block(new, section) or section not in before.sections):
            errors.extend(reason for _, reason in after.errors if
                          reason.startswith(("unreadable " + section + " header", "duplicate " + section + " section")))
        old_rows = getattr(before, section.lower())
        new_rows = getattr(after, section.lower())
        old_keys = {_identity(section, row) for row in old_rows}
        new_keys = {_identity(section, row) for row in new_rows}
        if len(new_tables[section]) < len(old_tables[section]):
            errors.append(f"{section.lower()}: fewer rows")
        if section == "Copies":
            old_ids = {row.id for row in before.items}
            new_ids = {row.id for row in after.items}
            moved = Counter((row.form, row.place) for row in old_rows if (row.item, row.form, row.place) not in new_keys)
            added = Counter((row.form, row.place) for row in new_rows if row.item not in old_ids and row.item in new_ids)
            for row in old_rows:
                key = _identity(section, row)
                if key not in new_keys and moved[(row.form, row.place)] == 1 and added[(row.form, row.place)] == 1:
                    moved[(row.form, row.place)] -= 1
                    added[(row.form, row.place)] -= 1
                elif key not in new_keys:
                    errors.append(f"{section.lower()} row disappeared: {row.item}")
        else:
            for row in old_rows:
                if _identity(section, row) not in new_keys:
                    errors.append(f"{section.lower()} row disappeared: {' / '.join(_identity(section, row)) if isinstance(_identity(section, row), tuple) else _identity(section, row)}")
        if section in before.sections and section not in after.sections and old_rows:
            errors.append(f"{section} section disappeared")
        previous = old_tables[section]
        current = new_tables[section]
        raw_index = defaultdict(deque)
        key_index = defaultdict(deque)
        for index, entry in enumerate(previous):
            raw_index[entry[2]].append(index)
            if entry[1]:
                key = entry[1][:1] if section == "Items" else entry[1][:2]
                key_index[key].append(index)
        matched = set()
        for index, (line, cells, raw) in enumerate(current):
            while raw_index[raw] and raw_index[raw][0] in matched:
                raw_index[raw].popleft()
            if raw_index[raw]:
                matched.add(raw_index[raw].popleft())
                continue
            if not cells:
                continue
            key = cells[:1] if section == "Items" else cells[:2]
            old_index = None
            while key_index[key] and key_index[key][0] in matched:
                key_index[key].popleft()
            if key_index[key]:
                old_index = key_index[key].popleft()
            if old_index is None and len(current) == len(previous) and index < len(previous) and index not in matched:
                old_index = index
            prior = previous[old_index][1] if old_index is not None else ()
            if old_index is not None:
                matched.add(old_index)
            for column, cell in enumerate(cells):
                if (column >= len(prior) or cell != prior[column]) and not (
                        not (_EMAIL.search(cell) or _PATH.search(cell)) if section == "Items" and column == 2 else _safe(cell)):
                    errors.append(f"line {line}: privacy: sensitive value in {section.lower()} cell")
    old_errors = _faults(before)
    old_items = {row.id: row for row in before.items}
    seen = defaultdict(list)
    for row in after.items:
        seen[row.kind, _norm(row.title), _norm(row.by)].append(row)
    for key, rows in seen.items():
        if len(rows) < 2:
            continue
        old_count = sum((row.kind, _norm(row.title), _norm(row.by)) == key for row in before.items)
        changed = [row for row in rows if row.id not in old_items or
                   (old_items[row.id].kind, _norm(old_items[row.id].title), _norm(old_items[row.id].by)) != key]
        if old_count < 2 or changed:
            row = changed[0] if changed else rows[1]
            other = next(other for other in rows if other.id != row.id)
            errors.append(f"same kind, title and author as {other.id}")
    for error in _issues(after):
        key = re.sub(r"^line \d+: ", "", error)
        if "unreadable" in key:
            match = re.match(r"line (\d+):", error)
            if match:
                line = int(match.group(1))
                raw = new.splitlines()[line - 1]
                if raw in old.splitlines() and any(reason.startswith("unreadable ") and " header" in reason
                                                   for _, reason in before.errors):
                    continue
        if old_errors[key]:
            old_errors[key] -= 1
        else:
            errors.append(error)
    if len(new.encode()) > MAX_BYTES:
        errors.append("library would pass 2.5 MiB")
    return errors


def _word_list(value):
    value = "".join(char for char in unicodedata.normalize("NFKD", value.casefold()) if not unicodedata.combining(char))
    words = re.findall(r"[^\W_]+", value, re.UNICODE)
    return [word[:-1] if len(word) > 3 and word.endswith("s") and not word.endswith("ss") else word for word in words]

def _search_words(value):
    split = re.sub(r"(?<=[a-z])(?=[A-Z])|(?<=[A-Z])(?=[A-Z][a-z])|(?<=[A-Za-z])(?=\d)|(?<=\d)(?=[A-Za-z])", " ", value)
    return _words(value) | _words(split)


def _words(value):
    return set(_word_list(value))


def _rank(value, words):
    tokens = _search_words(value)
    return len(tokens & words)


def _usable_copy(row, parsed, today, seen, copies=None):
    if row.item in seen:
        return False
    if row.access == "open":
        return True
    if row.access.startswith("until "):
        return (end := _date(row.access[6:])) is not None and end >= today
    if row.access.startswith("via "):
        target = row.access[4:]
        copies = copies if copies is not None else _copy_index(parsed)[1]
        return any(_usable_copy(copy, parsed, today, seen | {row.item}, copies)
                   for copy in copies.get(target, []))
    return False


def _end_copy(row, parsed, seen, today):
    if row.item in seen:
        return None
    if row.access == "open":
        return None
    if row.access.startswith("until "):
        return _date(row.access[6:])
    if row.access.startswith("via "):
        target = row.access[4:]
        return _ends([copy for copy in parsed.copies if copy.item == target], parsed, seen | {row.item}, today)
    return None


def _ends(rows, parsed, seen, today):
    active = [row for row in rows if _usable_copy(row, parsed, today, seen)]
    if not active:
        dates = [end for row in rows if (end := _end_copy(row, parsed, seen, today)) is not None]
        return max(dates) if dates else None
    ends = [_end_copy(row, parsed, seen, today) for row in active]
    if any(end is None for end in ends):
        return None
    return max(ends)


def access_end(item_id, library, today):
    """The last access date only when no copy stays open indefinitely."""
    parsed = parse_library(library) if isinstance(library, str) else library
    canonical, copies = _copy_index(parsed)
    return _ends(copies.get(canonical.get(item_id) or item_id, []), parsed, set(), today)


def find(text, query="", page=1):
    parsed = parse_library(text)
    if not parsed.items and not parsed.modules and not any(parsed.tables.values()) and not parsed.errors:
        return Search(output="no items in the library (this does not mean you own nothing)")
    courses = {item.id: item for item in parsed.items}
    exact = query.strip() if _id(query.strip()) else None
    words = set() if exact else _words(query)
    title_ids = {row.id for row in parsed.items if words and _rank(row.title, words) == len(words)}
    def item_key(row):
        hits = _rank(" ".join((row.title, row.by, row.topic)), words)
        return (-hits, max(0, len(_word_list(row.title)) - len(words)), int(row.id[4:])) if words else (int(row.id[4:]),)
    def module_key(row):
        course = courses.get(row.course)
        hits = _rank(" ".join((course.title if course else "", row.module, row.contains)), words)
        if not words:
            return int(row.course[4:]), int(row.no)
        group = 0 if hits == len(words) else 1 if row.course in title_ids else 2
        return group, -hits, max(0, len(_word_list(row.module)) - len(words)), int(row.course[4:]), int(row.no)
    items = sorted((row for row in parsed.items if (row.id == exact if exact else not words or item_key(row)[0] < 0)), key=item_key)
    modules = sorted((row for row in parsed.modules if (row.course == exact if exact else
                      not words or row.course in title_ids or module_key(row)[1] < 0)), key=module_key)
    full_items = [row for row in items if not words or item_key(row)[0] == -len(words)]
    full_modules = [row for row in modules if not words or module_key(row)[0] < 2]
    partial = not (full_items or full_modules) and bool(items or modules)
    if not (full_items or full_modules):
        full_items, full_modules = items, modules
    if words and not full_items and not full_modules:
        message = (f"No match for these words. The library holds {len(parsed.items)} items and {len(parsed.modules)} modules: "
                   'this is not an empty library. Try a title, author or topic, or list everything with: find ""')
        if parsed.errors:
            message += "\ntotal incomplete\n" + "\n".join(f"line {line}: {reason}" for line, reason in parsed.errors)
        return Search(output=message)
    output = []
    if partial:
        output.append("matches only in part")
    output.append(f"items total: {len(full_items)}; modules total: {len(full_modules)}")
    canonical, copies_by_id = _copy_index(parsed)
    def copies_for(id_):
        return copies_by_id.get(canonical.get(id_) or id_, [])
    def copy_text(copy):
        access = copy.access
        if access.startswith("via ") and (end := _end_copy(copy, parsed, set(), date.min)) is not None:
            access += f"; access ends on {end}"
        checked = _confirmed(copy, parsed, set())
        return f"access: {access} | last confirmed {checked if checked else 'unknown'}"
    def state(copies):
        labels = {"bought": "owned (bought)", "gift": "gift", "borrowed": "on loan",
                  "subscription": "subscription", "sample": "sample", "unknown": "ownership not confirmed"}
        return "; ".join(dict.fromkeys(labels[copy.got.split(" ", 1)[0]] for copy in copies)) if copies else labels["unknown"]
    def access(copies):
        return "; ".join(copy_text(copy) for copy in copies) if copies else "access: unknown | last confirmed unknown"
    for row in full_items[(page - 1) * 20:page * 20] + full_modules[(page - 1) * 20:page * 20]:
        if isinstance(row, Item):
            copies = copies_for(row.id)
            details = "; ".join(f"{copy.form} | {copy.place} | {copy_text(copy)}" for copy in copies)
            output.append(f"{row.id} | {row.kind} | {row.title} | {row.by} | {row.status} | {state(copies)} | "
                          f"{details if copies else access(copies)}")
        else:
            course = courses.get(row.course)
            output.append(f"{row.course}/{row.no} | {course.title if course else row.course} | {row.module} | {row.contains} | "
                          f"{row.where} | {access(copies_for(row.course))}")
    if exact:
        output.extend(row.raw for row in (*parsed.items, *parsed.copies)
                      if (row.id if isinstance(row, Item) else row.item) == exact)
        output.append(f"if access changes, set Checked to {date.today()}")
    if parsed.errors:
        output.append("total incomplete")
        output.extend(f"line {line}: {reason}" for line, reason in parsed.errors)
    return Search(full_items, full_modules, len(full_items), len(full_modules), partial, "\n".join(output))


def _finish_id(subject, parsed=None):
    match = re.match(r"^(LIB-\d+)\b", subject)
    if not match:
        return None
    rest = subject[match.end():].strip()
    if not rest:
        return match.group(1)
    if parsed is not None:
        item = parsed.get(match.group(1))
        if item is not None and rest == item.title:
            return item.id
    return None


def _canonicals(items):
    result = {}
    for start in items:
        if start in result:
            continue
        trail = set()
        current = start
        while current in items and current not in result and current not in trail:
            trail.add(current)
            row = items[current]
            if not row.status.startswith("same as "):
                result[current] = current
                break
            current = row.status[8:]
        target = result.get(current) if current in items else None
        for id_ in trail:
            result[id_] = target
    return result


def count(text, *, year=None, since=None, learning=None):
    parsed = parse_library(text)
    items = {row.id: row for row in parsed.items}
    canonical, copies = _copy_index(parsed)
    finished = {}
    if learning is None:
        path = _target().with_name("learning.md")
        learning = path.read_bytes().decode("utf-8") if path.is_file() else ""
    from lib.learning_records import parse_results
    results, result_errors = parse_results(learning)
    for row in results:
        if row.word == "finished" and (id_ := _finish_id(row.subject, items)):
            id_ = canonical.get(id_)
            if id_ is None:
                continue
            finished.setdefault(id_, []).append(row.date)
    eligible = {row.id for row in parsed.items if not row.status.startswith("same as ") and row.kind != "portal"}
    got = {id_: {copy.got.split(" ", 1)[0] for copy in copies[id_]} for id_ in eligible}
    groups = {id_: next((value for value in ("bought", "gift", "subscription", "borrowed", "sample")
                         if value in values), "not confirmed") for id_, values in got.items()}
    owned_lines = {row.line for row in parsed.items if row.id in eligible and groups[row.id] in {"bought", "gift"}}
    purchases = {id_ for id_ in eligible if "bought" in got[id_]}
    unfinished_lines = {row.line for row in parsed.items if row.id in eligible and groups[row.id] not in {"borrowed", "sample"}
                        and row.id not in finished and row.status != "read before"}
    cutoff = date.fromisoformat(since) if isinstance(since, str) else since
    def is_finished(row):
        if any((year is None and cutoff is None) or (day is not None and (year is None or day.year == year)
               and (cutoff is None or day > cutoff)) for day in finished.get(row.id, [])):
            return True
        return row.status == "read before" and year is None and cutoff is None
    in_period = sum(is_finished(row) for row in parsed.items if row.id in eligible and row.kind == "book")
    courses_finished = sum(is_finished(row) for row in parsed.items if row.id in eligible and row.kind == "course")
    result = Counts(len(owned_lines), len(purchases & {row.id for row in parsed.items if row.line in owned_lines}),
                    len(unfinished_lines), in_period)
    output = [f"owned: {result.owned}", f"bought: {result.bought}", f"no finish recorded: {result.unfinished}",
              f"finished: {result.finished}", f"courses finished: {courses_finished}"]
    for value in ("borrowed", "gift", "subscription", "sample"):
        output.append(f"{value}: {sum(value in got[id_] for id_ in eligible)}")
    output.append(f"read before: {sum(row.status == 'read before' for row in parsed.items if row.id in eligible)}")
    if not parsed.items and not parsed.errors:
        output.insert(0, "no items in the library")
    for kind, label in (("book", "books"), ("course", "courses")):
        selected = [row for row in parsed.items if row.id in eligible and row.kind == kind]
        totals = [f"{label} owned: {sum(row.line in owned_lines for row in selected)}",
                  f"{label} gift: {sum('gift' in got[row.id] for row in selected)}"]
        for group in ("subscription", "borrowed", "sample", "not confirmed"):
            totals.append(f"{label} {group}: {sum(groups[row.id] == group for row in selected)}")
        totals.append(f"{label} bought, no finish recorded: {sum(row.id in purchases and row.line in unfinished_lines for row in selected)}")
        totals.append(f"{label} finished: {sum(is_finished(row) for row in selected)}")
        totals.append(f"{label} no finish recorded: {sum(row.line in unfinished_lines for row in selected)}")
        output.append("; ".join(totals))
    if parsed.errors or result_errors:
        output.append("total incomplete")
        output.extend(f"line {line}: {reason}" for line, reason in parsed.errors)
        output.extend(f"result line {line}: {reason}" for line, reason in result_errors)
    result.output = "\n".join(output)
    return result


def _target():
    return Path(__file__).resolve().parents[2] / "state" / "learning_library.md"


def _pending():
    import handoff
    return handoff.active_pending() is not None


def _local():
    return Path(os.environ.get("ARTHA_LOCAL_DIR", str(Path.home() / ".artha-local")))


def _read():
    path = _target()
    return path.read_bytes().decode("utf-8") if path.is_file() else ""


def _template():
    path = Path(__file__).resolve().parents[2] / "templates/state/learning_library.md"
    try:
        return path.read_bytes().decode("utf-8")
    except (OSError, UnicodeError) as exc:
        raise ValueError("Learning library template is missing.") from exc


def _private():
    path = _local() / "learning-library"
    path.mkdir(parents=True, exist_ok=True, mode=0o700)
    if os.name != "nt":
        path.chmod(0o700)
    return path


def _outcome(word, reason):
    print(f"{word}: {reason}")
    return {"saved": 0, "unchanged": 0, "refused": 2, "uncertain": 3}[word]


def _revision(text):
    return hashlib.sha256(text.encode()).hexdigest()


def _safe(value):
    return not (_EMAIL.search(value) or _PATH.search(value) or _PRICE.search(value))


def item_index(text) -> dict:
    """Index known items by ID; an unreadable library is not an empty library."""
    return {row.id: (row.kind, row.title, row.by) for row in parse_library(text).items}


def _copy_index(parsed):
    canonical = _canonicals({row.id: row for row in parsed.items})
    copies = defaultdict(list)
    for row in parsed.copies:
        copies[canonical.get(row.item) or row.item].append(row)
    return canonical, copies


def _confirmed(copy, parsed, seen, today=None, copies=None):
    if copy.item in seen:
        return None
    if copy.access.startswith("via "):
        target = copy.access[4:]
        copies = copies if copies is not None else _copy_index(parsed)[1]
        days = [day for row in copies.get(target, []) if _usable_copy(row, parsed, today or date.today(), set(), copies)
                and (day := _confirmed(row, parsed, seen | {copy.item}, today, copies)) is not None]
        return max(days, default=None)
    return _date(copy.checked)


def step_resources(uses, text, today) -> list[tuple[str, bool]]:
    """Explain each resource a step uses and whether any copy is usable."""
    parsed = parse_library(text or "") if not isinstance(text, Library) else text
    if isinstance(uses, str):
        uses = [uses]
    if isinstance(uses, dict):
        uses = uses.values()
    ids = dict.fromkeys(id_ for value in uses or () for id_ in re.findall(r"\bLIB-\d+\b", value))
    canonical, by_item = _copy_index(parsed)
    messages = []
    for id_ in ids:
        target = canonical.get(id_) or id_
        copies = by_item.get(target, [])
        if any(copy.form == "print" and copy.access == "unknown" for copy in copies):
            messages.append(("", True))
            continue
        if any(_usable_copy(copy, parsed, today, set(), by_item) and
               _confirmed(copy, parsed, set(), today, by_item) is not None for copy in copies):
            messages.append(("", True))
            continue
        if any(_usable_copy(copy, parsed, today, set(), by_item) for copy in copies):
            messages.append((f"access not confirmed: {id_}", True))
            continue
        access = next((copy.access for copy in copies if copy.access not in {"unknown", "open"}), "unknown")
        seen = {target}
        while access.startswith("via ") and access[4:] not in seen:
            seen.add(access[4:])
            portal = next((copy for copy in by_item.get(access[4:], []) if copy.access not in {"unknown", "open"}), None)
            access = portal.access if portal else "unknown"
        if access.startswith("via "):
            access = "unknown"
        elif access.startswith("until "):
            access = "expired"
        messages.append((f"no open copy recorded: {id_} ({access})" if access != "unknown"
                         else f"access not confirmed: {id_}", access == "unknown"))
    return messages


def check_library_creation(root, *, in_run=False) -> str | None:
    """Refuse replacement of a library known to handoff or to Learning."""
    from handoff import verify
    root = Path(root)
    if (root / "state/learning_library.md").is_file():
        return None
    reason = "A library existed before and its file is missing here. Wait for OneDrive, or restore it from a backup. Nothing was created."
    manifest = root / "state/.handoff.json"
    if manifest.is_file():
        try:
            record = json.loads(manifest.read_bytes().decode("utf-8"))
            if not isinstance(record, dict) or not isinstance(record.get("files"), dict):
                return "handoff record is unreadable; nothing was written"
            if record["files"].get("state/learning_library.md") is not None:
                return reason
        except (OSError, UnicodeError, ValueError):
            return "handoff record is unreadable; nothing was written"
    learning = root / "state/learning.md"
    try:
        if learning.is_file() and re.search(r"\bLIB-\d+\b", learning.read_bytes().decode("utf-8")):
            return reason
    except (OSError, UnicodeError):
        return "Learning State File is unreadable; nothing was written"
    verified = verify(root, record=False)
    if verified.status != "verified":
        if in_run and verified.pending_run:
            return None
        if verified.pending_run:
            from checkpoint import current_run
            current = current_run()
            if current and current.get("run_id") == verified.pending_run:
                return None
        return f"{verified.message}; nothing was written"
    return None


def _save(proposed, old, token):
    from lib import state_writer
    path = _target()
    if len(proposed.encode()) > MAX_BYTES:
        return _outcome("refused", "library would pass 2.5 MiB")
    errors = check_library_change(old, proposed)
    if errors:
        return _outcome("refused", "; ".join(errors))
    if proposed == old:
        return _outcome("unchanged", "nothing to save")
    from lib.learning_records import with_updated_date
    proposed = with_updated_date(proposed, date.today())
    if proposed == old:
        return _outcome("unchanged", "nothing to save")
    try:
        result = state_writer.write(path, proposed, domain="learning_library", source="learning_records",
                                    expected_token=token, snapshot=path.resolve().is_relative_to(Path(__file__).resolve().parents[2]),
                                    pii_check=False, **state_writer.managed_write_args("learning_records"))
    except OSError as exc:
        return _outcome("uncertain", f"save could not be confirmed: {exc}; read the file before retrying")
    if result.uncertain:
        return _outcome("uncertain", "save could not be confirmed; read the file before retrying")
    if not result.success:
        return _outcome("refused", "; ".join(result.middleware_log[-2:]) or "library write refused")
    if len(proposed.encode()) > WARN_BYTES:
        print("warning: library passes 2 MiB")
    return _outcome("saved", "library updated")


def _guarded(operation, *, allow_absent=False):
    import handoff
    from catchup_core.session_lock import SessionBusy, installation_fence, require_active_installation, session_lock
    from lib import state_writer
    path = _target()
    before = outcome = None
    try:
        if _pending():
            return _outcome("refused", handoff.open_run_message() or "finish or restart `brief` first")
        local = _local()
        require_active_installation(path, local)
        identity = hashlib.sha256(str(path.resolve()).encode()).hexdigest()
        with installation_fence(local), session_lock(local / "writer-locks" / f"learning-library-{identity}.lock"):
            if _pending():
                return _outcome("refused", handoff.open_run_message() or "finish or restart `brief` first")
            if not path.is_file():
                if not allow_absent:
                    print("no items in the library")
                    return 2
                if path.resolve().is_relative_to(Path(__file__).resolve().parents[2] / "state"):
                    reason = check_library_creation(path.parents[1])
                    if reason:
                        return _outcome("refused", reason)
                outcome = operation("", state_writer.create_if_absent_token(path))
                return outcome
            old, token = state_writer.read_versioned(path)
            before = old
            outcome = operation(old, token)
            return outcome
    except state_writer.StateWriteConflict as exc:
        reason = str(exc)
        if "Catch-up" in reason or "handoff" in reason.casefold():
            reason = handoff.open_run_message() or reason
        if "State File created after" in reason or "explicit create token unavailable" in reason:
            reason = "library changed; make a new preview"
        return _outcome("refused", reason + "; nothing was written")
    except (ValueError, UnicodeError) as exc:
        return _outcome("refused", str(exc))
    except (SessionBusy, OSError) as exc:
        if outcome == 0 and path.is_file() and path.read_bytes().decode("utf-8") != before:
            print(f"cleanup failed: {exc}")
            return 0
        return _outcome("refused", f"{exc}; nothing was written")


def _replace(text, row, index, value=None):
    lines = text.splitlines(keepends=True)
    updates = index if isinstance(index, dict) else {index: value}
    cells = list(re.finditer(r"(?<=\|)([^|]*)(?=\||$)", row.raw))
    for i, replacement in updates.items():
        if i >= len(cells):
            raise ValueError("unreadable library row")
        cell = cells[i]
        leading = re.match(r"\s*", cell.group()).group()
        trailing = re.search(r"\s*$", cell.group()).group()
        if len(leading) == len(cell.group()):
            trailing = ""
        cells[i] = (cell.start(), cell.end(), leading + replacement + trailing)
    raw = row.raw
    for start, end, replacement in sorted((cell for cell in cells if isinstance(cell, tuple)), reverse=True):
        raw = raw[:start] + replacement + raw[end:]
    lines[row.line - 1] = raw + _ending(lines[row.line - 1])
    return "".join(lines)


def set_item(id_, *, status=None, form=None, access=None, title=None, by=None, topic=None):
    def operation(old, token):
        parsed = parse_library(old)
        row = next((row for row in parsed.items if row.id == id_), None)
        if row is None:
            return _outcome("refused", "item not found")
        if any(value is not None for value in (title, by, topic)):
            if title is not None and (not title.strip() or "|" in title):
                return _outcome("refused", "title must not be empty or contain |")
            if any(value is not None and not (not (_EMAIL.search(value) or _PATH.search(value)) if key == "title" else _safe(value))
                   for key, value in (("title", title), ("by", by), ("topic", topic))):
                return _outcome("refused", "private item field")
            updates = {index: value for index, value in ((2, title), (3, by), (4, topic)) if value is not None}
            return _save(_replace(old, row, updates), old, token)
        if status is not None:
            if not _status(status):
                return _outcome("refused", "unknown status")
            if not _safe(status) or "|" in status:
                return _outcome("refused", "private status")
            return _save(_replace(old, row, 5, status), old, token)
        copies = [copy for copy in parsed.copies if copy.item == id_ and copy.form == form]
        if len(copies) != 1:
            return _outcome("refused", "copy not found or not unique")
        if not _access(access):
            return _outcome("refused", "unknown access")
        proposed = _replace(old, copies[0], {4: access, 5: date.today().isoformat()})
        return _save(proposed, old, token)
    return _guarded(operation)


def _columns(value):
    if not value:
        return {"title": 0}
    columns = {}
    for entry in value.split(","):
        if "=" not in entry:
            raise ValueError("columns must be name=number")
        name, number = entry.split("=", 1)
        if name not in {"title", "author", "by", "kind", "form", "place", "got", "topic", "status", "access"} or not number.isdigit() or int(number) < 1:
            raise ValueError("invalid column")
        columns["by" if name == "author" else name] = int(number) - 1
    if "title" not in columns or len(set(columns.values())) != len(columns):
        raise ValueError("columns must include a unique title")
    return columns


def _parts(line, separator):
    if separator in {"\t", ";", ","}:
        try:
            return next(csv.reader([line], delimiter=separator, strict=True))
        except (csv.Error, StopIteration):
            return None
    return line.split(separator)


def _separator(lines, *, common=True):
    lines = [line for line in lines if line.strip()]
    if not lines:
        return None
    for separator in ("\t", " | ", " - ", " \u2013 ", " \u2014 ", ";", ","):
        counts = Counter(len(parts) - 1 for line in lines if (parts := _parts(line, separator)) and len(parts) > 1)
        if not counts:
            continue
        count = counts.most_common(1)[0][0]
        if not common or sum(counts.values()) * 5 >= len(lines) * 4:
            return separator, count + 1
    return None


def _source(path, columns, explicit=False, header=False):
    path = Path(path)
    try:
        data = path.read_bytes().decode("utf-8-sig")
    except UnicodeError as exc:
        raise ValueError("unreadable list encoding") from exc
    if "\0" in data:
        raise ValueError("unreadable list encoding")
    lines = data.splitlines(keepends=True)
    result = []
    common = _separator(lines)
    if not explicit and common:
        raise ValueError(f"These lines have {common[1]} parts. Say which is the title and which the author, "
                         "for example --columns title=1,author=2. For one title per line, use --columns title=1.")
    suffix = path.suffix.casefold()
    delimiter = "," if suffix == ".csv" else "\t" if suffix == ".tsv" or (
        suffix == ".txt" and "\t" in data and explicit and len(columns) > 1) else None
    if explicit and delimiter is None and columns != {"title": 0}:
        delimiter = (common or _separator(lines, common=False) or (None,))[0]
    if delimiter and len(delimiter) == 1:
        notes, record = [], 0
        reader = csv.reader(io.StringIO(data, newline=""), delimiter=delimiter, strict=True)
        while True:
            start = reader.line_num + 1
            try:
                row = next(reader)
            except StopIteration:
                break
            except csv.Error:
                record += 1
                result.append((start, {}, True))
                notes.append((0, {"_info": f"lines {start} to {len(lines)}: unreadable record"}, False))
                break
            end = reader.line_num
            record += 1
            if end > start:
                notes.append((0, {"_info": f"one record covers lines {start} to {end}"}, False))
            if record == 1 and header:
                continue
            if not row or not any(cell.strip() for cell in row):
                if end < len(lines):
                    result.append((start, {}, True))
                continue
            if record == 1 and not header and columns["title"] < len(row) and row[columns["title"]].strip().casefold() in {"title", "name"}:
                headers = {"by": {"author", "by"}, "kind": {"kind"}, "form": {"form"}, "place": {"place"},
                           "got": {"got"}, "topic": {"topic"}, "status": {"status"}, "access": {"access"}}
                if len(columns) == 1 or any(index < len(row) and row[index].strip().casefold() in headers.get(key, set())
                                            for key, index in columns.items() if key != "title"):
                    continue
            values = {key: row[index].strip() if index < len(row) else "" for key, index in columns.items()}
            bad = len(row) <= max(columns.values()) or any("\n" in row[index] or "\r" in row[index]
                                                          for index in columns.values() if index < len(row))
            result.append((start, values, bad))
            if bad and end > start:
                notes.append((0, {"_info": f"lines {start} to {end}: unreadable columns"}, False))
        if notes:
            result.append((0, {"_info": f"{record} records from {len(lines)} lines"}, False))
            result.extend(notes)
        return result
    if delimiter:
        for i, raw in enumerate(lines, 1):
            parts = raw.split(delimiter)
            values = {key: parts[index].strip() if index < len(parts) else "" for key, index in columns.items()}
            if i == 1 and header or not raw.strip() and not any(value.strip() for value in lines[i:]):
                continue
            result.append((i, values, len(parts) <= max(columns.values()) or not raw.strip()))
        return result
    result.extend((i, {"title": line.strip()}, not bool(line.strip())) for i, line in enumerate(lines, 1)
                  if (not header or i > 1) and (line.strip() or any(value.strip() for value in lines[i:])))
    return result


def _norm(value):
    value = "".join(char for char in unicodedata.normalize("NFKD", value.casefold()) if not unicodedata.combining(char))
    return " ".join(value.split())


def _next_id(parsed):
    return max([int(value) for value in re.findall(r"\bLIB-(\d+)\b", parsed.raw)] + [0]) + 1


def _new_rows(values, options):
    title = values["title"].replace("|", "·")
    kind = values.get("kind") or options.get("kind") or "book"
    by = values.get("by") or "-"
    form = values.get("form") or options.get("form") or "-"
    place = values.get("place") or options.get("place") or "-"
    got = (values.get("got") if values.get("got") != "-" else None) or options.get("got") or "unknown"
    topic = values.get("topic") or "-"
    status = values.get("status") or "-"
    access = values.get("access") or "unknown"
    return title, kind, by, form, place, got, topic, status, access


def _author_words(value):
    return {word for word in re.findall(r"[^\W_]+", _norm(value), re.UNICODE) if len(word) > 1}


def _match_item(matches, by, form, place, copies, *, saved):
    exact = [row for row in matches if by != "-" and row.by != "-" and _norm(row.by) == _norm(by)]
    if exact:
        return exact[0], None
    if by == "-":
        absent = [row for row in matches if row.by == "-" and
                  (any(copy.item == row.id and copy.form == form and copy.place == place for copy in copies)
                   if form != "-" else not any(copy.item == row.id for copy in copies))]
        if absent and saved:
            return absent[0], None
    if (by == "-" or any(row.by == "-" for row in matches) or
            any(row.by != "-" and by != "-" and _author_words(row.by) & _author_words(by) for row in matches)):
        return None, "unclear: another or unknown author"
    return None, "same title as " + min(matches, key=lambda row: int(row.id[4:])).id + " by another author"


def _finish_links(parsed, rows):
    from lib.learning_records import parse_results
    learning = _target().with_name("learning.md")
    if not learning.exists():
        return []
    items = list(parsed.items) + [Item(*row.values) for row in rows if row.section == "Items"]
    links = []
    for result in parse_results(learning.read_bytes().decode("utf-8"))[0]:
        if result.word != "finished" or _finish_id(result.subject):
            continue
        matches = [row for row in items if _norm(row.title) == _norm(result.subject)]
        if len(matches) > 1:
            links.append(f"result line {result.line}: {', '.join(row.id for row in matches)}; Artha asks which")
        elif len(matches) == 1 and any(row.section == "Items" and row.values[0] == matches[0].id for row in rows):
            row = matches[0]
            links.append(f"{row.id} -> result line {result.line}")
            note = " ".join(part for part in (row.title, result.note, "corrected") if part)
            links.append(f"- {result.date or 'unknown'} | {row.id} | finished | {result.source} | {note}")
    return links


def _classify(parsed, rows, options):
    preview = Preview(counts=dict.fromkeys(("new", "already known", "another copy", "unclear", "unreadable"), 0))
    next_id = _next_id(parsed)
    titles = defaultdict(list)
    for row in parsed.items: titles[_norm(row.title), row.kind].append(row)
    copies = list(parsed.copies)
    no_author = set()
    good = []
    for line, values, unreadable in rows:
        if "_info" in values:
            preview.problems.append((0, values["_info"]))
            continue
        if unreadable:
            preview.counts["unreadable"] += 1
            preview.problems.append((line, "unreadable columns"))
            continue
        if any(not _safe(value) for value in (*values.values(), *[str(value) for value in options.values() if value is not None])) or not values.get("title"):
            preview.counts["unclear"] += 1
            preview.problems.append((line, "unclear: sensitive or missing value"))
            continue
        title, kind, by, form, place, got, topic, status, access = _new_rows(values, options)
        if kind == "course" and by == "-" and place != "-":
            by = place
        if kind not in _KINDS or not _got(got) or not _access(access) or not _status(status):
            preview.counts["unclear"] += 1
            preview.problems.append((line, "unclear: unknown library value"))
            continue
        if form == "-" and (got != "unknown" or place != "-" or access != "unknown"):
            preview.counts["unclear"] += 1
            preview.problems.append((line, "unclear: add --form"))
            continue
        good.append((line, title))
        matches = titles.get((_norm(title), kind), [])
        repeated_no_author = by == "-" and (_norm(title), kind) in no_author
        if by == "-": no_author.add((_norm(title), kind))
        match = None
        if matches:
            if repeated_no_author:
                preview.counts["unclear"] += 1
                preview.problems.append((line, "unclear: another or unknown author"))
                continue
            match, reason = _match_item(matches, by, form, place, copies, saved=any(row in parsed.items for row in matches))
            if match is None:
                if not reason.startswith("same title"):
                    preview.counts["unclear"] += 1
                    preview.problems.append((line, f"{reason} for {title}"))
                    continue
                preview.problems.append((line, reason))
            elif form == "-" or any(copy.item == match.id and copy.form == form and (place == "-" or copy.place == place) for copy in copies):
                old = next((copy for copy in copies if copy.item == match.id and copy.form == form and
                            (place == "-" or copy.place == place)), None)
                if old and (access != "unknown" and old.access != access or got != "unknown" and
                            old.got.split(" ", 1)[0] != got.split(" ", 1)[0]):
                    preview.problems.append((line, f"new facts not saved for {match.id}"))
                preview.counts["already known"] += 1
                continue
            else:
                preview.counts["another copy"] += 1
        if match is None:
            match = Item(f"LIB-{next_id}", kind, title, by, topic, status)
            next_id += 1
            titles[_norm(match.title), match.kind].append(match)
            preview.rows.append(PreviewRow("Items", [match.id, kind, title, by, topic, status], line))
            preview.counts["new"] += 1
        if form == "-":
            continue
        copy = Copy(match.id, form, place, got, access, "-")
        copies.append(copy)
        preview.rows.append(PreviewRow("Copies", [copy.item, copy.form, copy.place, copy.got, copy.access, copy.checked], line))
    no_form = sum(reason == "unclear: add --form" for _, reason in preview.problems)
    if no_form > 1:
        preview.problems = [(line, reason) for line, reason in preview.problems if reason != "unclear: add --form"]
        preview.problems.append((0, f"{no_form} rows: add --form"))
    if options.get("complete"):
        missing = [row for row in parsed.items if not row.status.startswith("same as ") and
                   (not options.get("kind") or row.kind == options["kind"]) and
                   row.id not in {row.values[0] for row in preview.rows if row.section == "Items"} and
                   not any(_norm(row.title) == _norm(values.get("title", "")) for _, values, _ in rows)]
        preview.problems.extend((0, f"missing from complete list: {row.id}") for row in missing)
    preview.links = _finish_links(parsed, preview.rows)
    bad = {line for line, reason in preview.problems if reason.startswith(("unclear", "unreadable"))}
    titles = [title for line, title in good if line not in bad]
    if titles:
        preview.problems.append((0, "titles: " + "; ".join(titles[:3])))
    return preview


def _append(text, section, rows):
    lines = text.splitlines(keepends=True)
    newline = "\r\n" if text.count("\r\n") == text.count("\n") > 0 else "\n"
    headings = [i for i, line in enumerate(lines) if _section(line.rstrip("\r\n")) == section]
    if headings:
        start = headings[0]
        end = next((i for i in range(start + 1, len(lines)) if _section(lines[i].rstrip("\r\n")) is not None
                    or re.match(r"^\s*#(?:\s|$)", lines[i])), len(lines))
        if end == len(lines):
            while end > start and not lines[end - 1].strip():
                end -= 1
        insertion = end
        if insertion and not lines[insertion - 1].endswith(("\n", "\r")):
            lines[insertion - 1] += newline
        lines[insertion:insertion] = [_row(row) + newline for row in rows]
    else:
        if lines and not lines[-1].endswith(("\n", "\r")):
            lines[-1] += newline
        if lines and lines[-1].strip():
            lines.append(newline)
        lines.extend([f"## {section}{newline}", newline, _row(_HEADERS[section]) + newline,
                      _row(["---"] * len(_HEADERS[section])) + newline])
        lines.extend(_row(row) + newline for row in rows)
    return "".join(lines)


def _apply(text, rows):
    for section in _HEADERS:
        selected = [row.values for row in rows if row.section == section]
        if selected:
            if section == "Modules":
                changed = []
                parsed = parse_library(text)
                for values in selected:
                    existing = next((row for row in parsed.modules if row.course == values[0] and row.no == values[1]), None)
                    if existing is not None:
                        text = _replace(text, existing, {3: values[3], 4: values[4]})
                    else:
                        changed.append(values)
                selected = changed
            if selected:
                text = _append(text, section, selected)
    return text


def _preview_path(code):
    if not re.fullmatch(r"[A-Za-z0-9]{8}", code):
        return None
    return _private() / f"{code}.json"


def _store(preview):
    from lib import state_writer
    preview.code = secrets.token_hex(4)
    path = _preview_path(preview.code)
    data = {"code": preview.code, "revision": preview.revision, "source": preview.source, "counts": preview.counts,
            "problems": preview.problems, "links": preview.links,
            "options": preview.options, "columns": preview.columns, "folder": preview.folder, "many": preview.many,
            "header": preview.header,
            "rows": [{"section": row.section, "values": row.values, "line": row.line} for row in preview.rows]}
    result = state_writer.write_atomic(path, json.dumps(data, ensure_ascii=False))
    if not result.success:
        raise ValueError("private preview could not be written")
    if os.name != "nt":
        path.chmod(0o600)
    return preview


def _load(code):
    path = _preview_path(code)
    if path is None or not path.is_file() or path.is_symlink() or not path.resolve().is_relative_to(_private().resolve()):
        return None
    if os.name != "nt" and stat.S_IMODE(path.stat().st_mode) != 0o600:
        return None
    data = json.loads(path.read_bytes().decode("utf-8"))
    preview = Preview(data["code"], data["revision"], [PreviewRow(**row) for row in data["rows"]],
                      data["counts"], data["problems"], data["links"], data.get("source"), options=data.get("options", {}),
                      columns=data.get("columns"), folder=data.get("folder"), many=data.get("many", False),
                      header=data.get("header", False))
    return preview


def _private_source(path):
    if not path:
        return None
    path = Path(path)
    return path if path.resolve().is_relative_to(_private().resolve()) and path.resolve() != _private().resolve() and not path.is_symlink() else None


def _delete_preview(preview):
    path = _preview_path(preview.code)
    if path is not None and path.is_file():
        path.unlink()
    pasted = _private_source(preview.source)
    if pasted is not None and pasted.is_file():
        pasted.unlink()


def _describe(preview):
    output = [f"{key}: {value}" for key, value in preview.counts.items()]
    output.extend((f"line {line}: {reason}" if line else reason) for line, reason in preview.problems)
    output.extend(f"link: {link}" for link in preview.links)
    output.append(f"code: {preview.code}")
    preview.output = "\n".join(output)
    return preview


def add_list(*, file=None, folder=None, columns=None, kind=None, form=None, place=None, got=None, complete=False, many=False, header=False):
    options = {"kind": kind, "form": form, "place": place, "got": got, "complete": complete}
    absent = not _target().is_file()
    old = _template() if absent else _read()
    damaged = [reason for _, reason in parse_library(old).errors if " header" in reason or " section" in reason]
    if damaged:
        return _outcome("refused", "; ".join(damaged))
    if folder is not None:
        if not FOLDER_COMMANDS_ENABLED:
            return _outcome("refused", "folder commands are off until the owner's laptop test")
        parsed = folder_rows(folder, many=many)
        preview = Preview(revision="absent" if absent else _revision(old), rows=parsed.rows, counts=parsed.counts, problems=parsed.problems)
        preview.folder = folder
        preview.many = many
    else:
        rows = _source(file, _columns(columns), explicit=columns is not None, header=header)
        if len(rows) > 50 and _private_source(file) is not None:
            print("for long lists, save a file; pasted titles may contain errors")
        preview = _classify(parse_library(old), rows, options)
        preview.revision = "absent" if absent else _revision(old)
        preview.source = str(Path(file).resolve())
        preview.columns = columns
    preview.options = options
    preview.header = header
    _store(preview)
    print(_describe(preview).output)
    return 0


def save_preview(code):
    preview = _load(code)
    if preview is None:
        return _outcome("refused", "wrong preview code")
    def operation(old, token):
        absent = not _target().is_file()
        revision = "absent" if absent else _revision(old)
        if preview.revision != revision:
            if preview.folder or preview.source and Path(preview.source).is_file():
                add_list(file=preview.source, folder=preview.folder, columns=preview.columns, many=preview.many,
                         header=preview.header, **preview.options)
                return _outcome("refused", "library changed; a new preview is shown")
            return _outcome("refused", "library changed; make a new preview")
        base = _template() if absent else old
        result = _save(_apply(base, preview.rows), old, token)
        if result == 0:
            try:
                _delete_preview(preview)
            except OSError as exc:
                print(f"cleanup failed: {exc}")
            try:
                links = _finish_links(parse_library(base), preview.rows)
            except (OSError, UnicodeError):
                print("finish links could not be refreshed; run check")
                return result
            for link in links:
                if link.startswith("- "):
                    print(link)
                elif "Artha asks which" in link:
                    print(link)
        return result
    return _guarded(operation, allow_absent=True)


def _onedrive_root():
    current = Path(__file__).resolve().parent
    for parent in (current, *current.parents):
        if parent.name.startswith("OneDrive"):
            return parent
    return None


def _safe_place(value):
    if not value or value.startswith(("/", "\\")) or ".." in value.replace("\\", "/").split("/") or re.match(r"^[A-Za-z]:", value):
        raise ValueError("unsafe folder place")
    return value.replace("\\", "/").strip("/")


def _folder_root(value):
    root = _onedrive_root()
    if root is None:
        raise ValueError("OneDrive folder not found")
    place = _safe_place(value.removeprefix("OneDrive:").lstrip())
    base = root.resolve()
    target = root / place
    if not target.resolve().is_relative_to(base):
        raise ValueError("unsafe folder link")
    if any(part.is_symlink() or getattr(part.lstat(), "st_file_attributes", 0) & 0x400
           for part in (target, *target.parents) if part.is_relative_to(root) and part != root and part.exists()):
        raise ValueError("unsafe folder link")
    if not target.is_dir():
        raise ValueError("folder not found")
    return target, place


def _scandir(path):
    if sys.platform == "darwin":
        function = ctypes.CDLL(None).setiopolicy_np
        function.argtypes = [ctypes.c_int, ctypes.c_int, ctypes.c_int]
        function.restype = ctypes.c_int
        if function(3, 0, 1) != 0:
            raise ValueError("could not disable cloud downloads")
    with os.scandir(path) as entries:
        return sorted((entry for entry in entries if not entry.is_symlink() and not
                       (getattr(entry.stat(follow_symlinks=False), "st_file_attributes", 0) & 0x400)), key=lambda entry: entry.name)


def _type(name):
    suffix = Path(name).suffix.casefold()
    if suffix in {".ipynb"}:
        return "notebook"
    if suffix in {".mp4", ".mov", ".webm", ".mkv", ".avi"}:
        return "video"
    if suffix in {".ppt", ".pptx", ".key", ".odp"}:
        return "slides"
    if suffix in {".csv", ".tsv", ".xlsx", ".json", ".parquet"}:
        return "data"
    if suffix in {".pdf", ".doc", ".docx", ".txt", ".md"}:
        return "document"
    return "file"


def folder_files(place):
    if not FOLDER_COMMANDS_ENABLED:
        raise ValueError("folder commands are off until the owner's laptop test")
    path, _ = _folder_root(place)
    return [entry.name for entry in _scandir(path) if entry.is_file(follow_symlinks=False)]


def folder_rows(place, *, many=False):
    if not FOLDER_COMMANDS_ENABLED:
        raise ValueError("folder commands are off until the owner's laptop test")
    places = place if isinstance(place, (list, tuple)) else [place]
    roots = [_folder_root(value) for value in places]
    path, relative = roots[0]
    parsed = parse_library(_read())
    courses = [(Path(entry.path), entry.name, relative + "/" + entry.name)
               for entry in _scandir(path) if entry.is_dir(follow_symlinks=False)] if many else [(path, path.name, relative)]
    rows = []
    counts = dict.fromkeys(("new", "already known", "another copy", "unclear", "unreadable"), 0)
    problems = []
    for course_path, course_name, course_place in courses:
        existing = next((row for row in parsed.items if row.kind == "course" and _norm(row.title) == _norm(course_name)), None)
        if existing:
            item_id = existing.id
            if not any(row.item == item_id and row.form == "files" and row.place == "OneDrive: " + course_place for row in parsed.copies):
                rows.append(PreviewRow("Copies", [item_id, "files", "OneDrive: " + course_place, "unknown", "unknown", "-"], 0))
                counts["another copy"] += 1
            else:
                counts["already known"] += 1
        else:
            item_id = f"LIB-{_next_id(parsed)}"
            parsed.items.append(Item(item_id, "course", course_name, "-", "-", "-"))
            rows.append(PreviewRow("Items", [item_id, "course", course_name, "-", "-", "-"], 0))
            rows.append(PreviewRow("Copies", [item_id, "files", "OneDrive: " + course_place, "unknown", "unknown", "-"], 0))
            counts["new"] += 1
        paths = [(course_path, course_place)] if len(roots) == 1 or many else roots
        available = set()
        used = {int(row.no) for row in parsed.modules if row.course == item_id}
        initial = not used
        entries = [(part_path, part_place, [entry for entry in _scandir(part_path) if entry.is_dir(follow_symlinks=False)])
                   for part_path, part_place in paths]
        scanned_places = {"OneDrive: " + part_place + "/" + entry.name
                          for _, part_place, folders in entries for entry in folders}
        for part_path, part_place, folders in entries:
            if part_path != course_path and not any(row.item == item_id and row.form == "files" and row.place == "OneDrive: " + part_place for row in parsed.copies):
                rows.append(PreviewRow("Copies", [item_id, "files", "OneDrive: " + part_place, "unknown", "unknown", "-"], 0))
                counts["another copy"] += 1
            for entry in folders:
                match = re.match(r"^(\d+)", entry.name)
                counts_by_type = Counter(_type(file.name) for file in _scandir(entry.path) if file.is_file(follow_symlinks=False))
                contains = ", ".join(f"{value} {key}" for key, value in sorted(counts_by_type.items()))
                module_name = re.sub(r"^\d+[\s_.-]+", "", entry.name)
                where = "OneDrive: " + part_place + "/" + entry.name
                previous = next((row for row in parsed.modules if row.course == item_id and row.where == where), None)
                if previous is None:
                    possible = [row for row in parsed.modules if row.course == item_id and row.no not in available
                                and row.where not in scanned_places and not _folder_place_exists(row.where)
                                and _norm(row.module) == _norm(module_name)]
                    if len(possible) == 1:
                        previous = possible[0]
                if previous is not None:
                    number_for_row = int(previous.no)
                else:
                    number_for_row = int(match.group(1)) if initial and match and int(match.group(1)) not in used else max(used, default=0) + 1
                    used.add(number_for_row)
                available.add(str(number_for_row))
                if previous is None:
                    rows.append(PreviewRow("Modules", [item_id, str(number_for_row), module_name, contains or "-", where], 0))
                elif previous.where != where or previous.contains != (contains or "-"):
                    if previous.where != where:
                        problems.append((0, f"moved module: {item_id}/{number_for_row}"))
                    rows.append(PreviewRow("Modules", [item_id, str(number_for_row), previous.module, contains or "-", where], 0))
        if existing:
            problems.extend((0, f"missing module: {row.course}/{row.no}") for row in parsed.modules
                            if row.course == item_id and row.no not in available)
    preview = Preview(rows=rows, counts=counts, problems=problems)
    preview.modules = [Module(*row.values) for row in rows if row.section == "Modules"]
    return preview


def _folder_place_exists(where):
    if not where.startswith("OneDrive: "):
        return False
    try:
        _folder_root(where)
    except (ValueError, OSError):
        return False
    return True


def _files(id_):
    if not FOLDER_COMMANDS_ENABLED:
        return _outcome("refused", "folder commands are off until the owner's laptop test")
    parsed = parse_library(_read())
    if not re.fullmatch(r"LIB-\d+/\d+", id_):
        return _outcome("refused", "expected LIB-n/module")
    course, no = id_.split("/")
    row = next((row for row in parsed.modules if row.course == course and row.no == no), None)
    if row is None:
        return _outcome("refused", "module not found")
    try:
        print("\n".join(folder_files(row.where)))
    except (OSError, ValueError) as exc:
        return _outcome("refused", str(exc))
    return 0


def add_commands(subparsers):
    """Register library commands on the Learning script parser."""
    command = subparsers.add_parser("find")
    command.add_argument("query", nargs="?")
    command.add_argument("--page", type=int, default=1)
    command.add_argument("--files")
    command.set_defaults(func=_find_command)
    command = subparsers.add_parser("count")
    command.add_argument("--year", type=int)
    command.add_argument("--since")
    command.set_defaults(func=_count_command)
    command = subparsers.add_parser("set")
    command.add_argument("item")
    command.add_argument("--status")
    command.add_argument("--form")
    command.add_argument("--access")
    command.add_argument("--title")
    command.add_argument("--by")
    command.add_argument("--topic")
    command.set_defaults(func=_set_command)
    command = subparsers.add_parser("add-list")
    command.add_argument("--file", type=Path)
    command.add_argument("--folder", action="append")
    command.add_argument("--columns")
    command.add_argument("--kind")
    command.add_argument("--form")
    command.add_argument("--place")
    command.add_argument("--got")
    command.add_argument("--complete", action="store_true")
    command.add_argument("--many", action="store_true")
    command.add_argument("--header", action="store_true")
    command.add_argument("--save")
    command.set_defaults(func=_add_command)


def _find_command(args):
    if args.files:
        return _files(args.files)
    if args.query is None or args.page < 1:
        return _outcome("refused", "provide a query and a positive page")
    print(find(_read(), args.query, args.page).output)
    return 0


def _count_command(args):
    if args.since and _date(args.since) is None:
        return _outcome("refused", "invalid date; use YYYY-MM-DD")
    print(count(_read(), year=args.year, since=args.since).output)
    return 0


def _set_command(args):
    if any(value is not None for value in (args.title, args.by, args.topic)):
        if args.status is not None or args.form is not None or args.access is not None:
            return _outcome("refused", "provide status, form and access, or title, by and topic")
        return set_item(args.item, title=args.title, by=args.by, topic=args.topic)
    if (args.status is None) == (args.form is None or args.access is None) or (args.status is not None and (args.form or args.access)):
        return _outcome("refused", "provide status, form and access, or title, by and topic")
    return set_item(args.item, status=args.status, form=args.form, access=args.access)


def _add_command(args):
    try:
        if args.save:
            return save_preview(args.save)
        if (args.file is None) == (args.folder is None):
            return _outcome("refused", "provide a file or folder")
        return add_list(file=args.file, folder=args.folder[0] if args.folder and len(args.folder) == 1 else args.folder, columns=args.columns, kind=args.kind, form=args.form,
                        place=args.place, got=args.got, complete=args.complete, many=args.many, header=args.header)
    except (OSError, ValueError) as exc:
        return _outcome("refused", str(exc))
