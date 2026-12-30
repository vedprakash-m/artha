"""Library search, counts and guarded saves for Learning."""

from __future__ import annotations

import csv
import ctypes
import hashlib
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
    return (value in _ACCESS or bool(_ID.fullmatch(value.removeprefix("via "))) and value.startswith("via ")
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


def _valid(section, cells):
    if section == "Items":
        id_, kind, title, by, topic, status = cells
        return _id(id_) and kind in _KINDS and bool(title) and _status(status)
    if section == "Copies":
        id_, form, place, got, access, checked = cells
        return (_id(id_) and bool(form) and bool(place) and _got(got) and _access(access)
                and (checked == "-" or _date(checked) is not None))
    id_, number, name, contains, where = cells
    return _id(id_) and bool(re.fullmatch(r"[1-9]\d*", number)) and bool(name)


def _row_errors(section, cells):
    if section == "Items":
        if not _id(cells[0]):
            return "unreadable ID"
        if cells[1] not in _KINDS:
            return "unknown kind"
        if not _status(cells[5]):
            return "unknown status"
    elif section == "Copies":
        if not _id(cells[0]):
            return "unreadable ID"
        if not cells[1]:
            return "missing form"
        if not _got(cells[3]):
            return "unknown got"
        if not _access(cells[4]):
            return "unknown access"
    elif not _id(cells[0]):
        return "unreadable ID"
    return "unreadable row"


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
        if len(cells) != len(_HEADERS[section]) or not _valid(section, cells):
            reason = _row_errors(section, cells) if len(cells) == len(_HEADERS[section]) else "unreadable row"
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
    if len(parsed.raw.encode()) > WARN_BYTES:
        errors.append("library passes 2 MiB")
    return errors


def check_library(text, roadmap_uses=()):
    """Report row, ID and link problems without showing row text."""
    return _issues(parse_library(text), roadmap_uses)


def check_library_change(old, new) -> list[str]:
    """Judge only what this save changes; old faults do not block unrelated edits."""
    before, after = parse_library(old), parse_library(new)
    errors = []
    old_tables, new_tables = before.tables, after.tables
    for section in _HEADERS:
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
                if (column >= len(prior) or cell != prior[column]) and not _safe(cell):
                    errors.append(f"line {line}: privacy: sensitive value in {section.lower()} cell")
    old_errors = _faults(before)
    for error in _issues(after):
        key = re.sub(r"^line \d+: ", "", error)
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


def _words(value):
    return set(_word_list(value))


def _rank(value, words):
    hits = _words(value) & words
    return len(hits)


def _usable_copy(row, parsed, today, seen):
    if row.item in seen:
        return False
    if row.access == "open":
        return True
    if row.access.startswith("until "):
        return (end := _date(row.access[6:])) is not None and end >= today
    if row.access.startswith("via "):
        target = row.access[4:]
        return any(_usable_copy(copy, parsed, today, seen | {row.item})
                   for copy in parsed.copies if copy.item == target)
    return False


def usable(item_id, library, today):
    """Return the available copies of an item, following portal access."""
    parsed = parse_library(library) if isinstance(library, str) else library
    item = next((row for row in parsed.items if row.id == item_id), None)
    if item is None or item.status.startswith("same as "):
        return []
    return [row for row in parsed.copies if row.item == item_id and _usable_copy(row, parsed, today, set())]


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
    return _ends([row for row in parsed.copies if row.item == item_id], parsed, set(), today)


def find(text, query="", page=1):
    parsed = parse_library(text)
    if not parsed.items and not parsed.modules and not any(parsed.tables.values()):
        return Search(output="no items in the library (this does not mean you own nothing)")
    words = _words(query)
    courses = {item.id: item for item in parsed.items}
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
    items = sorted((row for row in parsed.items if not words or item_key(row)[0] < 0), key=item_key)
    modules = sorted((row for row in parsed.modules if not words or row.course in title_ids or module_key(row)[1] < 0), key=module_key)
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
    copies_by_id = defaultdict(list)
    for copy in parsed.copies:
        copies_by_id[copy.item].append(copy)
    def copy_text(copy):
        access = copy.access
        if access.startswith("via ") and (end := _end_copy(copy, parsed, set(), date.min)) is not None:
            access += f"; access ends on {end}"
        return f"access: {access} | last confirmed {copy.checked if copy.checked != '-' else 'unknown'}"
    def state(copies):
        labels = {"bought": "owned (bought)", "gift": "gift", "borrowed": "on loan",
                  "subscription": "subscription", "sample": "sample", "unknown": "ownership not confirmed"}
        return "; ".join(dict.fromkeys(labels[copy.got.split(" ", 1)[0]] for copy in copies)) if copies else labels["unknown"]
    def access(copies):
        return "; ".join(copy_text(copy) for copy in copies) if copies else "access: unknown | last confirmed unknown"
    for row in full_items[(page - 1) * 20:page * 20] + full_modules[(page - 1) * 20:page * 20]:
        if isinstance(row, Item):
            copies = copies_by_id[row.id]
            details = "; ".join(f"{copy.form} | {copy.place} | {copy_text(copy)}" for copy in copies)
            output.append(f"{row.id} | {row.kind} | {row.title} | {row.by} | {row.status} | {state(copies)} | "
                          f"{details if copies else access(copies)}")
        else:
            course = courses.get(row.course)
            output.append(f"{row.course}/{row.no} | {course.title if course else row.course} | {row.module} | {row.contains} | "
                          f"{row.where} | {access(copies_by_id[row.course])}")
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
    canonical = _canonicals(items)
    finished = {}
    if learning is None:
        path = _target().with_name("learning.md")
        learning = path.read_bytes().decode("utf-8") if path.is_file() else ""
    from lib.learning_records import parse_results
    for row in parse_results(learning)[0]:
        if row.word == "finished" and (id_ := _finish_id(row.subject, items)):
            id_ = canonical.get(id_)
            if id_ is None:
                continue
            finished.setdefault(id_, []).append(row.date)
    eligible = {row.id for row in parsed.items if not row.status.startswith("same as ") and row.kind != "portal"}
    copies = defaultdict(list)
    for copy in parsed.copies:
        id_ = canonical.get(copy.item)
        if id_ in eligible:
            copies[id_].append(copy)
    owned = [row for row in parsed.items if row.id in eligible and
             (not copies[row.id] or any(not copy.got.startswith("borrowed") for copy in copies[row.id]))]
    purchases = {id_ for id_ in eligible if any(copy.got.startswith("bought") for copy in copies[id_])}
    no_finish = [row for row in owned if row.id not in finished and row.status != "read before"]
    cutoff = date.fromisoformat(since) if isinstance(since, str) else since
    in_period = sum(any((year is None and cutoff is None) or
                        (day is not None and (year is None or day.year == year) and (cutoff is None or day > cutoff))
                        for day in finished.get(row.id, [])) for row in parsed.items if row.id in eligible and row.kind == "book")
    if year is None and cutoff is None:
        in_period += sum(row.status == "read before" and row.id not in finished and row.kind == "book"
                         for row in parsed.items if row.id in eligible)
    courses_finished = sum(any((year is None and cutoff is None) or
                               (day is not None and (year is None or day.year == year) and (cutoff is None or day > cutoff))
                               for day in finished.get(row.id, [])) for row in parsed.items if row.id in eligible and row.kind == "course")
    result = Counts(len(owned), len(purchases & {row.id for row in owned}), len(no_finish), in_period)
    output = [f"owned: {result.owned}", f"bought: {result.bought}", f"no finish recorded: {result.unfinished}",
              f"finished: {result.finished}", f"courses finished: {courses_finished}"]
    for got in ("borrowed", "gift", "subscription", "sample"):
        output.append(f"{got}: {len({id_ for id_ in eligible if any(copy.got.startswith(got) for copy in copies[id_])})}")
    output.append(f"read before: {sum(row.status == 'read before' for row in owned)}")
    if not owned:
        output.insert(0, "no items in the library")
    if parsed.errors:
        output.append("total incomplete")
        output.extend(f"line {line}: {reason}" for line, reason in parsed.errors)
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
    result = state_writer.write(path, proposed, domain="learning_library", source="learning_records",
                                expected_token=token, snapshot=path.resolve().is_relative_to(Path(__file__).resolve().parents[2]),
                                pii_check=False, **state_writer.managed_write_args("learning_records"))
    if result.uncertain:
        return _outcome("uncertain", "save could not be confirmed; read the file before retrying")
    if not result.success:
        return _outcome("refused", "; ".join(result.middleware_log[-2:]) or "library write refused")
    return _outcome("saved", "library updated")


def _guarded(operation):
    from catchup_core.session_lock import SessionBusy, installation_fence, require_active_installation, session_lock
    from lib import state_writer
    path = _target()
    try:
        if _pending():
            return _outcome("refused", "finish or restart `brief` first")
        local = _local()
        require_active_installation(path, local)
        identity = hashlib.sha256(str(path.resolve()).encode()).hexdigest()
        with installation_fence(local), session_lock(local / "writer-locks" / f"learning-library-{identity}.lock"):
            if _pending():
                return _outcome("refused", "finish or restart `brief` first")
            if not path.is_file():
                return _outcome("refused", "library State File is missing")
            old, token = state_writer.read_versioned(path)
            return operation(old, token)
    except state_writer.StateWriteConflict as exc:
        reason = str(exc)
        if "Catch-up" in reason or "handoff" in reason.casefold():
            reason = "finish or restart `brief` first"
        return _outcome("refused", reason)
    except (ValueError, UnicodeError) as exc:
        return _outcome("refused", str(exc))
    except (SessionBusy, OSError) as exc:
        return _outcome("uncertain", f"library write could not be confirmed: {exc}; read the file before retrying")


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


def set_item(id_, *, status=None, form=None, access=None):
    def operation(old, token):
        parsed = parse_library(old)
        row = next((row for row in parsed.items if row.id == id_), None)
        if row is None:
            return _outcome("refused", "item not found")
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


def _source(path, columns, explicit=False):
    path = Path(path)
    try:
        data = path.read_bytes().decode("utf-8-sig")
    except UnicodeError as exc:
        raise ValueError("unreadable list encoding") from exc
    if "\0" in data:
        raise ValueError("unreadable list encoding")
    lines = data.splitlines()
    common = _separator(lines)
    if not explicit and common:
        raise ValueError(f"These lines have {common[1]} parts. Say which is the title and which the author, "
                         "for example --columns title=1,author=2. For one title per line, use --columns title=1.")
    suffix = path.suffix.casefold()
    delimiter = "\t" if suffix == ".tsv" or "\t" in data else "," if suffix == ".csv" else None
    if explicit and delimiter is None and columns != {"title": 0}:
        selected = common or _separator(lines, common=False)
        delimiter = selected[0] if selected else None
    if delimiter:
        rows = []
        for line, raw in enumerate(lines, 1):
            row = _parts(raw, delimiter)
            if row is None:
                rows.append((line, {}, True))
                continue
            if not row or not any(cell.strip() for cell in row):
                if any(value.strip() for value in lines[line:]):
                    rows.append((line, {}, True))
                continue
            if line == 1 and columns["title"] < len(row) and row[columns["title"]].strip().casefold() in {"title", "name"}:
                headers = {"by": {"author", "by"}, "kind": {"kind"}, "form": {"form"}, "place": {"place"},
                           "got": {"got"}, "topic": {"topic"}, "status": {"status"}, "access": {"access"}}
                if len(columns) == 1 or any(index < len(row) and row[index].strip().casefold() in headers.get(key, set())
                                            for key, index in columns.items() if key != "title"):
                    continue
            values = {key: row[index].strip() if index < len(row) else "" for key, index in columns.items()}
            rows.append((line, values, len(row) <= max(columns.values())))
        return rows
    return [(i, {"title": line.strip()}, not bool(line.strip())) for i, line in enumerate(lines, 1)
            if line.strip() or any(value.strip() for value in lines[i:])]


def _norm(value):
    value = "".join(char for char in unicodedata.normalize("NFKD", value.casefold()) if not unicodedata.combining(char))
    return " ".join(value.split())


def _next_id(parsed):
    return max([int(row.id[4:]) for row in parsed.items] + [0]) + 1


def _new_rows(values, options):
    title = values["title"].replace("|", "·")
    kind = values.get("kind") or options.get("kind") or "book"
    by = values.get("by") or "-"
    form = values.get("form") or options.get("form") or "-"
    place = values.get("place") or options.get("place") or "-"
    got = values.get("got") or options.get("got") or "unknown"
    topic = values.get("topic") or "-"
    status = values.get("status") or "-"
    access = values.get("access") or "unknown"
    return title, kind, by, form, place, got, topic, status, access


def _classify(parsed, rows, options):
    preview = Preview(counts=dict.fromkeys(("new", "already known", "another copy", "unclear", "unreadable"), 0))
    next_id = _next_id(parsed)
    titles = {}
    def register(row):
        titles.setdefault((_norm(row.title), row.kind), []).append(row)
    for row in parsed.items:
        register(row)
    copies = list(parsed.copies)
    for line, values, unreadable in rows:
        if unreadable:
            preview.counts["unreadable"] += 1
            preview.problems.append((line, "unreadable columns"))
            continue
        if any(not _safe(value) for value in (*values.values(), *[str(value) for value in options.values() if value is not None])) or not values.get("title"):
            preview.counts["unclear"] += 1
            preview.problems.append((line, "unclear: sensitive or missing value"))
            continue
        title, kind, by, form, place, got, topic, status, access = _new_rows(values, options)
        if kind not in _KINDS or not _got(got) or not _access(access) or not _status(status):
            preview.counts["unclear"] += 1
            preview.problems.append((line, "unclear: unknown library value"))
            continue
        matches = titles.get((_norm(title), kind), [])
        if matches:
            same = [row for row in matches if by != "-" and row.by != "-" and _norm(row.by) == _norm(by)]
            if not same:
                preview.counts["unclear"] += 1
                author = f" ({by})" if by != "-" else ""
                preview.problems.append((line, f"unclear: another or unknown author for {title}{author}"))
                continue
            match = same[0]
            if form == "-" or any(copy.item == match.id and copy.form == form and (place == "-" or copy.place == place) for copy in copies):
                preview.counts["already known"] += 1
                continue
            preview.counts["another copy"] += 1
            copy = Copy(match.id, form, place, got, access, "-")
        else:
            match = Item(f"LIB-{next_id}", kind, title, by, topic, status)
            next_id += 1
            register(match)
            preview.rows.append(PreviewRow("Items", [match.id, kind, title, by, topic, status], line))
            preview.counts["new"] += 1
            if form == "-":
                continue
            copy = Copy(match.id, form, place, got, access, "-")
        copies.append(copy)
        preview.rows.append(PreviewRow("Copies", [copy.item, copy.form, copy.place, copy.got, copy.access, copy.checked], line))
    if options.get("complete"):
        missing = [row for row in parsed.items if not row.status.startswith("same as ") and
                   (not options.get("kind") or row.kind == options["kind"]) and
                   row.id not in {row.values[0] for row in preview.rows if row.section == "Items"} and
                   not any(_norm(row.title) == _norm(values.get("title", "")) for _, values, _ in rows)]
        preview.problems.extend((0, f"missing from complete list: {row.id}") for row in missing)
    learning = _target().with_name("learning.md")
    if learning.is_file():
        from lib.learning_records import parse_results
        for result in parse_results(learning.read_bytes().decode("utf-8"))[0]:
            if result.word != "finished" or _finish_id(result.subject):
                continue
            for row in preview.rows:
                if row.section == "Items" and _norm(row.values[2]) == _norm(result.subject):
                    preview.links.append(f"{row.values[0]} -> result line {result.line}")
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
                      columns=data.get("columns"), folder=data.get("folder"), many=data.get("many", False))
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


def add_list(*, file=None, folder=None, columns=None, kind=None, form=None, place=None, got=None, complete=False, many=False):
    options = {"kind": kind, "form": form, "place": place, "got": got, "complete": complete}
    old = _read()
    if folder is not None:
        if not FOLDER_COMMANDS_ENABLED:
            return _outcome("refused", "folder commands are off until the owner's laptop test")
        parsed = folder_rows(folder, many=many)
        preview = Preview(revision=_revision(old), rows=parsed.rows, counts=parsed.counts, problems=parsed.problems)
        preview.folder = folder
        preview.many = many
    else:
        rows = _source(file, _columns(columns), explicit=columns is not None)
        if len(rows) > 50 and _private_source(file) is not None:
            print("for long lists, save a file; pasted titles may contain errors")
        preview = _classify(parse_library(old), rows, options)
        preview.revision = _revision(old)
        preview.source = str(Path(file).resolve())
        preview.columns = columns
    preview.options = options
    _store(preview)
    print(_describe(preview).output)
    return 0


def save_preview(code):
    preview = _load(code)
    if preview is None:
        return _outcome("refused", "wrong preview code")
    def operation(old, token):
        if preview.revision != _revision(old):
            if preview.folder or preview.source and Path(preview.source).is_file():
                add_list(file=preview.source, folder=preview.folder, columns=preview.columns, many=preview.many,
                         **preview.options)
                return _outcome("refused", "library changed; a new preview is shown")
            return _outcome("refused", "library changed; make a new preview")
        result = _save(_apply(old, preview.rows), old, token)
        if result == 0:
            _delete_preview(preview)
        return result
    return _guarded(operation)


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
    if (args.status is None) == (args.form is None or args.access is None) or (args.status is not None and (args.form or args.access)):
        return _outcome("refused", "provide status or form and access")
    return set_item(args.item, status=args.status, form=args.form, access=args.access)


def _add_command(args):
    try:
        if args.save:
            return save_preview(args.save)
        if (args.file is None) == (args.folder is None):
            return _outcome("refused", "provide a file or folder")
        return add_list(file=args.file, folder=args.folder[0] if args.folder and len(args.folder) == 1 else args.folder, columns=args.columns, kind=args.kind, form=args.form,
                        place=args.place, got=args.got, complete=args.complete, many=args.many)
    except (OSError, ValueError) as exc:
        return _outcome("refused", str(exc))
