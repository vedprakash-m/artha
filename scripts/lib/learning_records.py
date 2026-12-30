"""Pure checks and exact-line helpers for Learning results."""

from __future__ import annotations

import re
from collections import Counter
from dataclasses import dataclass, field, replace
from datetime import date, datetime, time, timedelta, timezone
from difflib import SequenceMatcher


RESULT_WORDS = ("finished", "partial", "produced", "shown", "used again", "led to", "sent", "accepted", "disputed")
HEADING = "## Recent Learning Activity"
_DATE_START = re.compile(r"^-\s+(?:\d{4}[-/]|unknown(?=\s|\||$))")
_SECTION = re.compile(r"^#{1,2}(?:\s|$)")
_EMAIL = re.compile(r"[\w.!#$%&'*+/=?^`{|}~-]+@[\w-]+(?:\.[\w-]+)+")
_PATH = re.compile(r"""(?:^|[\s([`'"“”‘’])(?:[A-Za-z]:(?:[\\/]|(?=[^\s]))|\\\\|//[^/\s]|/(?!/)[^\s/\\`'"\[\]():,;!?|<>]+(?:[\\/][^\s/\\`'"\[\]():,;!?|<>]+)*|~[/\\])""")
_HEADING_REASON = f"put the result under `{HEADING}`; add that heading in the same edit if it is missing"
_FIND = re.compile(r"<<<<<<< FIND\n(.*?\n)=======\n(.*?)>>>>>>> END[ \t]*(?:\n|\Z)", re.DOTALL)
_SHAPE = "invalid result format: expected - DATE | subject | word | source [| note]"
_ESTABLISHED = 'This would replace an established result. A new attempt is a new line with "attempt 2" in its subject. If the old line was wrong, write corrected in its note.'


@dataclass(frozen=True)
class Result:
    line: int
    date: date | None
    subject: str
    word: str
    source: str
    note: str
    raw: str


def _lines(text: str) -> list[str]:
    return text.splitlines(keepends=True)


def _raw(line: str) -> str:
    return line.rstrip("\r\n")


def _candidate(line: str) -> bool:
    raw = _raw(line).strip()
    return raw.startswith("- ") and " | " in raw or raw.startswith("- ") and raw.endswith(" |")


def _dated_pipe(line: str) -> bool:
    raw = _raw(line).strip()
    return bool(_DATE_START.match(raw) and "|" in raw)


def _sections(lines: list[str]) -> list[tuple[int, int]]:
    starts = [i for i, line in enumerate(lines) if _raw(line).strip() == HEADING]
    return [(start, next((i for i in range(start + 1, len(lines)) if _SECTION.match(_raw(lines[i]))), len(lines)))
            for start in starts]


def _in_section(index: int, sections: list[tuple[int, int]]) -> bool:
    return any(start < index < end for start, end in sections)


def _roadmap_lines(text: str) -> set[int]:
    return {line - 1 for line, _ in _road_section(text, "## Roadmaps")}


def _parse(line: str, number: int) -> tuple[Result | None, str | None]:
    raw = _raw(line)
    value = raw.strip()
    if value.endswith(" |"):
        value += " "
    parts = value[1:].split(" | ", 4) if value.startswith("- ") else []
    parts = [part.strip() for part in parts]
    if len(parts) < 4:
        return None, _SHAPE
    when, subject, word, source = parts[:4]
    if when == "unknown":
        day = None
    else:
        try:
            if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", when):
                raise ValueError
            day = date.fromisoformat(when)
        except ValueError:
            return None, "invalid result date; use YYYY-MM-DD or unknown"
    if not subject:
        return None, "result subject is missing"
    if word not in RESULT_WORDS:
        return None, "unknown result word"
    if not source:
        return None, "result source is missing"
    return Result(number, day, subject, word, source, parts[4] if len(parts) > 4 else "", raw), None


def parse_results(text: str) -> tuple[list[Result], list[tuple[int, str]]]:
    lines = _lines(text)
    sections = _sections(lines)
    results = []
    errors = []
    for index in range(len(lines)):
        line = lines[index]
        if not _in_section(index, sections) or not (_candidate(line) or _dated_pipe(line) or _DATE_START.match(_raw(line).strip())):
            continue
        result, reason = _parse(line, index + 1)
        if result is not None:
            results.append(result)
        if reason is not None:
            errors.append((index + 1, reason))
    return results, errors


def _result_lines(text: str) -> list[tuple[int, str]]:
    lines = _lines(text)
    return [(result.line, lines[result.line - 1]) for result in parse_results(text)[0]]


def result_changes(old: str, new: str):
    old_rows = parse_results(old)[0]
    new_rows = parse_results(new)[0]
    old_counts = Counter(row.raw for row in old_rows)
    matched_old, matched_new = set(), set()
    for index, row in enumerate(new_rows):
        if old_counts[row.raw]:
            old_counts[row.raw] -= 1
            old_index = next(i for i, previous in enumerate(old_rows) if previous.raw == row.raw and i not in matched_old)
            matched_old.add(old_index)
            matched_new.add(index)
    changed = []
    for index, row in enumerate(new_rows):
        if index in matched_new:
            continue
        previous = next((i for i, old in enumerate(old_rows) if i not in matched_old and old.subject == row.subject), None)
        if previous is not None:
            matched_old.add(previous)
            matched_new.add(index)
            changed.append((old_rows[previous], row))
    matcher = SequenceMatcher(a=[row.raw for row in old_rows], b=[row.raw for row in new_rows], autojunk=False)
    for tag, old_start, old_end, new_start, new_end in matcher.get_opcodes():
        if tag != "replace":
            continue
        for old_index, new_index in zip(range(old_start, old_end), range(new_start, new_end)):
            if old_index not in matched_old and new_index not in matched_new:
                matched_old.add(old_index)
                matched_new.add(new_index)
                changed.append((old_rows[old_index], new_rows[new_index]))
    remaining_old = [i for i, row in enumerate(old_rows) if i not in matched_old and row.word in {"shown", "finished", "accepted"}]
    remaining_new = [i for i in range(len(new_rows)) if i not in matched_new]
    for old_index, new_index in zip(remaining_old, remaining_new):
        matched_old.add(old_index)
        matched_new.add(new_index)
        changed.append((old_rows[old_index], new_rows[new_index]))
    added = [row for i, row in enumerate(new_rows) if i not in matched_new]
    removed = [row for i, row in enumerate(old_rows) if i not in matched_old]
    return added, changed, removed, new_rows


def review_learning_change(old: str, new: str, *, goals_text: str | None = None,
                           library_text: str | None = None, catchup: bool = True) -> tuple[list[str], list[str]]:
    raw_errors = check_learning_change(old, new)
    errors = [*raw_errors, *_result_rules(old, new, library_text)]
    errors = list(dict.fromkeys(errors))
    added, changed, removed, rows = result_changes(old, new)
    roads = parse_roadmaps(new)[0]
    old_roads = parse_roadmaps(old)[0]
    old_rows = parse_results(old)[0]
    groups = {}
    for previous, row in [(None, row) for row in added] + changed:
        if row.word not in {"shown", "accepted"}:
            continue
        refs = list(dict.fromkeys(ref for ref in _leading_ids(row.subject) if "/" in ref))
        if not refs:
            continue
        if previous and previous.word in {"shown", "accepted"} and _named_steps(previous, old_roads) == set(refs):
            continue
        for ref in refs:
            rid, sid = ref.split("/")
            road = next((road for road in roads if road.id == rid), None)
            step = next((step for step in road.steps if step.id == sid), None) if road else None
            if not step or not _met(rid, step, rows, roads):
                continue
            remaining = _remaining_subject(row.subject)
            groups.setdefault((row.date, remaining), []).append((rid, ref, row))
    for group in groups.values():
        key = (group[0][2].date, _remaining_subject(group[0][2].subject))
        for existing in rows:
            if existing.word not in {"shown", "accepted"} or (existing.date, _remaining_subject(existing.subject)) != key:
                continue
            for ref in _named_steps(existing, old_roads):
                rid = ref.split("/")[0]
                if not any(existing_ref == ref and row.raw == existing.raw for _, existing_ref, row in group):
                    group.append((rid, ref, existing))
        owners = list(dict.fromkeys(rid for rid, _, _ in group))
        if len(owners) >= 2 and not any(re.search(r"\bboth named\b", row.note, re.I) for _, _, row in group):
            errors.append(f'line {group[0][2].line}: Did the owner name both steps? If yes, write "both named" in the note. If not, save nothing and ask which one is meant.')
    for previous, row in changed:
        if previous.subject != row.subject:
            continue
        corrected = re.search(r"\bcorrected\b", row.note, re.I)
        old_corrected = re.search(r"\bcorrected\b", previous.note, re.I)
        corrected_date = re.search(r"\bcorrected date\b", row.note, re.I)
        if row.date != previous.date and corrected and not old_corrected and not corrected_date:
            errors.append(f'line {row.line}: a corrected number keeps the date of the original result; write "corrected date" if the date itself was wrong')
        if row.date != previous.date and row.word == previous.word and row.note == previous.note and not old_corrected:
            errors.append(f'line {row.line}: the same result again is not new: keep the first date. If the first date was wrong, write "corrected date" in the note')
    for error in list(errors):
        if re.fullmatch(r"line \d+: Next free number in S\d+ is S\d+\.\d+", error):
            errors.remove(error)
    old_faults = _older_faults(old, new)
    if errors:
        return errors, old_faults
    try:
        notes = edit_guidance(old, new)
    except (OSError, ValueError, RuntimeError) as exc:
        notes = [f"notes failed: {exc}"]
    notes.extend(old_faults)
    for error in raw_errors:
        if re.fullmatch(r"line \d+: Next free number in S\d+ is S\d+\.\d+", error):
            notes.append(error.split(": ", 1)[1])
    goals = read_goals(goals_text) if goals_text is not None else None
    affected = _affected_goals([*added, *(row for _, row in changed)], roads, goals)
    forced = _affected_goals(removed, old_roads, goals)
    for previous, row in changed:
        if previous.word == "disputed" or row.word == "disputed" or re.search(r"\bcorrected\b", previous.note, re.I) or re.search(r"\bcorrected\b", row.note, re.I):
            forced.extend(_affected_goals([previous], old_roads, goals))
            forced.extend(_affected_goals([row], roads, goals))
        if _named_steps(previous, old_roads) != _named_steps(row, roads):
            forced.extend(_affected_goals([previous], old_roads, goals))
            forced.extend(_affected_goals([row], roads, goals))
    forced = list(dict.fromkeys(forced))
    affected = list(dict.fromkeys([*affected, *forced]))
    if affected:
        for goal_id in affected:
            standing = _goal_standing(goal_id, roads, rows)
            if standing is None:
                if goal_id in forced or any(row.word == "disputed" and goal_id in _affected_goals([row], roads, goals) for row in [*added, *(row for _, row in changed)]):
                    notes.append(f"{goal_id} has no standing result: ask the owner about last_progress")
                continue
            last = _day(str(goals[goal_id].get("last_progress")))
            if standing != last and (goal_id in forced or last is None or standing > last):
                if catchup:
                    notes.append(f"set last_progress of {goal_id} to {standing} in state/goals.md now")
                else:
                    notes.append(f"run now: python scripts/goals_writer.py --update {goal_id} --last-progress {standing}")
    plain_added = [row for row in added if not _named_steps(row, roads)]
    plain_changed = [(previous, row) for previous, row in changed if not _named_steps(row, roads)]
    if goals is not None and any(_named_steps(row, roads) for row in [*added, *(row for _, row in changed)]):
        if not plain_added and not plain_changed:
            pass
        else:
            _progress_notes(notes, plain_added, plain_changed)
    elif any((row.word == "disputed") != (previous.word == "disputed") for previous, row in changed):
        notes.append("progress: use the newest standing result of this Goal")
    elif any(re.search(r"\bcorrected\b", row.note, re.I) and not re.search(r"\bcorrected\b", previous.note, re.I)
             for previous, row in changed):
        notes.append("progress: none")
    else:
        newer = [row for previous, row in changed if row.date and previous.date and row.date > previous.date
                 and (row.word != previous.word or row.note != previous.note)
                 and not (re.search(r"\bcorrected\b", row.note, re.I) and not re.search(r"\bcorrected\b", previous.note, re.I))
                 and row.word != "disputed"]
        progress = max((day for day in (progress_date(added), max((row.date for row in newer if row.date), default=None))
                        if day is not None), default=None)
        if progress:
            notes.append(f"progress: {progress}")
        elif changed or removed:
            notes.append("progress: none (an existing result changed; it is not new progress)")
        else:
            notes.append("progress: none")
    if goals_text is not None:
        if goals is None:
            notes.append("Goals are unavailable")
        else:
            for road in roads:
                for stage in road.stages:
                    if stage.goal_id and stage.goal_id not in goals:
                        notes.append(f"{road.id}/{stage.id} names {stage.goal_id}")
    for road in roads:
        if road.status == "active":
            if not road.stop_if:
                notes.append(f"{road.id}: Stop if is missing")
            if not road.review_date:
                notes.append(f"{road.id}: Review is missing")
    for row in [*added, *(row for _, row in changed)]:
        if row.word == "finished":
            for ref in _named_steps(row, roads):
                rid, sid = ref.split("/")
                road = next((r for r in roads if r.id == rid), None)
                step = next((s for s in road.steps if s.id == sid), None) if road else None
                if step and not _met(rid, step, parse_results(new)[0], roads):
                    notes.append(f'{ref} is still open: "finished" does not prove a step. If its proof is met, change the word to shown, or to accepted if someone else decides')
    if library_text:
        index = _library_index(library_text)
        for row in parse_results(new)[0]:
            if row.word != "finished" or re.fullmatch(r"LIB-\d+", row.subject):
                continue
            for key, value in index.items():
                if str(value[1]).strip().casefold() == row.subject.strip().casefold():
                    note = row.subject + (f"; {row.note}" if row.note else "")
                    if not re.search(r"\bcorrected\b", note, re.I):
                        note += "; corrected"
                    notes.append(f"- {row.date or 'unknown'} | {key} | finished | {row.source} | {note}")
    return errors, list(dict.fromkeys(notes))


def _remaining_subject(subject: str) -> str:
    refs = _leading_ids(subject)
    for ref in refs:
        subject = re.sub(r"^\s*" + re.escape(ref) + r"\s*,?\s*", "", subject, count=1)
    return " ".join(subject.split()).casefold()


def _affected_goals(rows: list[Result], roads: list[Roadmap], goals: dict | None) -> list[str]:
    if not goals:
        return []
    result = []
    for row in rows:
        for ref in _named_steps(row, roads):
            rid, sid = ref.split("/")
            road = next((road for road in roads if road.id == rid), None)
            stage = next((stage for stage in road.stages if stage.id == sid.split(".")[0]), None) if road else None
            if stage and stage.goal_id and goals.get(stage.goal_id, {}).get("status") == "active" and stage.goal_id not in result:
                result.append(stage.goal_id)
    return result


def _goal_standing(goal_id: str, roads: list[Roadmap], rows: list[Result]) -> date | None:
    keys = {f"{road.id}/{step.id}" for road in roads for stage in road.stages if stage.goal_id == goal_id
            for step in road.steps if step.id.split(".")[0] == stage.id}
    return max((row.date for row in rows if row.word != "disputed" and row.date and keys & _named_steps(row, roads)), default=None)


def _progress_notes(notes: list[str], added: list[Result], changed: list[tuple[Result, Result]]) -> None:
    newer = [row for previous, row in changed if row.date and previous.date and row.date > previous.date
             and (row.word != previous.word or row.note != previous.note)
             and not (re.search(r"\bcorrected\b", row.note, re.I) and not re.search(r"\bcorrected\b", previous.note, re.I))
             and row.word != "disputed"]
    progress = max((day for day in (progress_date(added), max((row.date for row in newer if row.date), default=None))
                    if day is not None), default=None)
    if progress:
        notes.append(f"progress: {progress}")
    elif changed:
        notes.append("progress: none (an existing result changed; it is not new progress)")
    else:
        notes.append("progress: none")


def _older_faults(old: str, new: str) -> list[str]:
    old_rows, new_rows = _lines(old), _lines(new)
    old_faults = roadmap_check(old)
    new_faults = roadmap_check(new)
    notes = []
    for line, reason in old_faults:
        raw = _raw(old_rows[line - 1]).strip()
        for new_line, new_reason in new_faults:
            if reason != new_reason:
                continue
            new_raw = _raw(new_rows[new_line - 1]).strip()
            if raw == new_raw or reason != "unreadable roadmap line" and raw.split("|", 1)[0] == new_raw.split("|", 1)[0]:
                notes.append(f"existing line {new_line}: {reason}")
                break
    return notes


def check_learning_change(old: str, new: str) -> list[str]:
    old_lines, new_lines = _lines(old), _lines(new)
    old_sections, new_sections = _sections(old_lines), _sections(new_lines)
    errors = []
    errors.extend(_result_rules(old, new, None, library_check=False))
    if len(_result_lines(old)) - len(_result_lines(new)) > 1:
        errors.append("more than one result line disappeared")
    if len(new_sections) > len(old_sections) and len(new_sections) >= 2:
        added = _inserted(old_lines, new_lines)
        second = next((i for i, line in enumerate(new_lines)
                       if _raw(line).strip() == HEADING and i in added), len(new_lines))
        errors.append(f"line {second + 1}: a second activity heading was added")
    old_raw = Counter(_raw(line) for line in old_lines)
    history = _roadmap_lines(new)
    for index, line in enumerate(new_lines):
        raw = _raw(line)
        if old_raw[raw]:
            old_raw[raw] -= 1
            continue
        if _in_section(index, new_sections) and (_candidate(line) or _dated_pipe(line) or _DATE_START.match(raw.strip())):
            _, reason = _parse(line, index + 1)
            if reason:
                errors.append(f"line {index + 1}: {reason}")
        elif index in history and _dated_pipe(line):
            parts = [part.strip() for part in raw.strip()[1:].split(" | ")]
            if len(parts) >= 4 and parts[2] in RESULT_WORDS and _parse(line, index + 1)[0] is not None:
                errors.append(f"line {index + 1}: {_HEADING_REASON}")
        elif index not in history and _candidate(line) and _DATE_START.match(raw.strip()):
            errors.append(f"line {index + 1}: {_HEADING_REASON}")
        if _EMAIL.search(raw) or _PATH.search(raw):
            errors.append(f"line {index + 1}: privacy: a new line contains an email address or full path")
    old_roads, old_road_errors = parse_roadmaps(old)
    new_roads, new_road_errors = parse_roadmaps(new)
    _, changed_results, removed_results, _ = result_changes(old, new)
    for previous in removed_results:
        if previous.word not in {"shown", "finished", "accepted"}:
            continue
        errors.append(f"line {previous.line}: {_ESTABLISHED}")
    for previous, row in changed_results:
        if previous.word not in {"shown", "finished", "accepted"}:
            continue
        if previous.subject == row.subject and previous.word == row.word and previous.note == row.note and previous.date != row.date:
            continue
        if row.word == "disputed" or re.search(r"\bcorrected\b", row.note, re.I):
            continue
        if previous.subject == row.subject and row.date and previous.date and row.date > previous.date and (
                row.word != previous.word or row.note != previous.note):
            continue
        if row.subject == previous.subject and row.date == previous.date and row.word in {"shown", "finished", "accepted"}:
            continue
        errors.append(f"line {previous.line}: {_ESTABLISHED}")
    old_time, old_time_errors = parse_time(old)
    new_time, new_time_errors = parse_time(new)
    for road in old_roads:
        replacement = next((other for other in new_roads if other.id == road.id), None)
        if replacement is None:
            errors.append(f"line {road.line}: roadmap {road.id} disappeared")
            continue
        for old_step in road.steps:
            new_step = next((step for step in replacement.steps if step.id == old_step.id), None)
            if new_step and (old_step.title != new_step.title or old_step.proof != new_step.proof):
                key = f"{road.id}/{old_step.id}"
                if any(key in _named_steps(row, new_roads) for row in parse_results(old)[0] + parse_results(new)[0]):
                    target = _next_free(replacement, old_step.id).split()[-1]
                    errors.append(f'line {new_step.line}: add a new step and mark this one "replaced by {target}"')
        for step in replacement.steps:
            if not step.role.startswith("replaced by "):
                continue
            previous = next((other for other in road.steps if other.id == step.id), None)
            if previous and previous.role == step.role:
                continue
            target = step.role.removeprefix("replaced by ")
            if any(other.id == target for other in replacement.steps):
                if any(other.id == target for other in road.steps):
                    continue
                hint = _replacement_gap(replacement, target)
                if hint:
                    errors.append(f"line {step.line}: {hint}")
        for step in road.steps:
            if not any(other.id == step.id for other in replacement.steps):
                errors.append(f"line {step.line}: roadmap step {road.id}/{step.id} disappeared")
    def faults(text, parsed_errors):
        rows = _lines(text)
        roads = parse_roadmaps(text)[0]
        keys = []
        for line, reason in parsed_errors:
            raw = _raw(rows[line - 1]).strip()
            road = next((r for r in reversed(roads) if r.line <= line), None)
            if re.match(r"^- (?:Weekly|Extra|Not free|Held|Buffer|Limit):", raw):
                road = None
            limit = re.match(r"^- Limit:.*\|\s*(R\d+)", raw)
            if limit:
                road = next((r for r in roads if r.id == limit[1]), None)
                if road is None:
                    road = Roadmap(limit[1], "", "", None, "", "", "", None, (), [], [], [], line)
            step = re.match(r"^\|\s*(S\d+\.\d+)\s*\|", raw)
            field = re.match(r"^- (?:Stage\s+)?([^:|]+)", raw)
            kind = step[1] if step else field[1] if field else "heading" if raw.startswith("###") else "line"
            missing = reason.split(": ", 1)[1] if ": " in reason else ""
            if reason == "unreadable roadmap line":
                missing = raw
            if not missing and "missing" in reason:
                for ref in re.findall(r"(?:R\d+/)?S\d+\.\d+", raw):
                    if ref not in {s.id for r in roads for s in r.steps}:
                        missing = ref
            keys.append((road.id if road else "", kind, reason.split(": ", 1)[0], missing))
        return Counter(keys)
    previous = faults(old, old_road_errors + old_time_errors)
    for line, reason in new_road_errors + new_time_errors:
        key = next(iter(faults(new, [(line, reason)])))
        if previous[key]:
            previous[key] -= 1
        else:
            errors.append(f"line {line}: {reason}")
    return errors


def _inserted(old: list[str], new: list[str]) -> set[int]:
    matcher = SequenceMatcher(a=[_raw(line) for line in old], b=[_raw(line) for line in new], autojunk=False)
    return {index for tag, _, _, start, end in matcher.get_opcodes() if tag != "equal" for index in range(start, end)}


def retry_heading_edits(current: str, edits: str) -> str | None:
    """Recognize a retry whose inserted heading separated FIND's old context lines."""
    original = current
    current, edits = current.replace("\r\n", "\n"), edits.replace("\r\n", "\n")
    blocks = _FIND.findall(edits)
    if not blocks or _FIND.sub("", edits).strip():
        return None
    if current and not current.endswith("\n"):
        current += "\n"
    def count(text: str, passage: str) -> int:
        return len(re.findall(r"(?m)^" + re.escape(passage), text))
    retried = False
    for old, new in blocks:
        if not old.strip():
            return None
        if old == new and count(current, old) == 1:
            continue
        if count(current, old) or count(current, new) != 1:
            return None
        old_lines, new_lines = _lines(old), _lines(new)
        matcher = SequenceMatcher(a=old_lines, b=new_lines, autojunk=False)
        inserted = []
        for tag, _, _, start, end in matcher.get_opcodes():
            if tag not in {"equal", "insert"}:
                return None
            if tag == "insert":
                inserted.extend(new_lines[start:end])
        if not any(_raw(line).strip() == HEADING for line in inserted):
            return None
        if not all(not _raw(line).strip() or _raw(line).strip() == HEADING or
                   _parse(line, 1)[0] is not None for line in inserted):
            return None
        if not any(_parse(line, 1)[0] is not None for line in inserted):
            return None
        retried = True
    return original if retried else None


def drop_repeated_results(old: str, new: str) -> str:
    old_lines, lines = _lines(old), _lines(new)
    old_counts = Counter(_raw(line) for _, line in _result_lines(old))
    if not old_counts:
        return new
    inserted = _inserted(old_lines, lines)
    sections = _sections(lines)
    old_sections = _sections(old_lines)
    parsed = {result.line - 1: result for result in parse_results(new)[0]}
    removed = {i for i, result in parsed.items() if i in inserted and old_counts[result.raw]}
    if len(old_sections) == 1 and len(sections) == 2:
        headings = [start for start, _ in sections]
        extra = next((i for i in headings if i in inserted), None)
        if extra is not None:
            between = [i for i in range(min(headings) + 1, max(headings)) if _raw(lines[i])]
            if between and all(i in parsed and old_counts[parsed[i].raw] for i in between):
                removed.add(extra)
    return "".join(line for i, line in enumerate(lines) if i not in removed)


def with_updated_date(text: str, day: date) -> str:
    """Set only the header date, preserving existing lines and their newline style."""
    newline = "\r\n" if text.count("\r\n") == text.count("\n") > 0 else "\n"
    if not text.startswith(("---\n", "---\r\n")):
        return f"---{newline}last_updated: {day}{newline}---{newline}{text}"
    lines = _lines(text)
    end = next((i for i in range(1, len(lines)) if _raw(lines[i]).strip() == "---"), None)
    if end is None:
        raise ValueError("frontmatter has no closing delimiter")
    matches = [i for i in range(1, end) if re.match(r"^last_updated\s*:", lines[i])]
    if len(matches) > 1:
        raise ValueError("duplicate frontmatter field: last_updated")
    if matches:
        i = matches[0]
        ending = "\r\n" if lines[i].endswith("\r\n") else "\n" if lines[i].endswith("\n") else ""
        lines[i] = f"last_updated: {day}{ending}"
    else:
        lines.insert(end, f"last_updated: {day}{newline}")
    return "".join(lines)


def progress_date(results: list[Result]) -> date | None:
    return max((result.date for result in results if result.date is not None and result.word != "disputed"
                and not re.search(r"\b(?:correction|corrected)\b", result.note, re.I)), default=None)


def latest_amount(results: list[Result], subject: str) -> int | None:
    for row in sorted(results, key=lambda row: (row.date or date.min, row.line), reverse=True):
        if row.subject != subject:
            continue
        match = re.search(r"(\d+)\s+pages\b", row.note, re.I)
        if match:
            return int(match[1])
    return None


def judge_step(proof: str, counts: list[tuple[int, int | None]]) -> str:
    match = re.search(r"(\d+)%", proof)
    if not match:
        return "unknown"
    floor = int(match[1])
    if not counts or any(total is None or total <= 0 for _, total in counts):
        return "unknown"
    return "shown" if all(count * 100 >= floor * total for count, total in counts) else "partial"


@dataclass(frozen=True)
class DatedLine:
    line: int
    date: date | None
    kind: str
    text: str


@dataclass(frozen=True)
class Stage:
    id: str
    title: str
    goal_id: str | None
    line: int


@dataclass(frozen=True)
class Step:
    id: str
    role: str
    title: str
    proof: str
    after: tuple[str, ...]
    use: str
    size: tuple[int, int] | None
    cost: str
    line: int
    roadmap: str = ""


@dataclass
class Roadmap:
    id: str
    title: str
    status: str
    priority: int | None
    why: str
    source: str
    stop_if: str
    review_date: date | None
    watch_terms: tuple[str, ...]
    stages: list[Stage]
    steps: list[Step]
    dated_lines: list[DatedLine]
    line: int
    errors: list[tuple[int, str]] = field(default_factory=list)

    @property
    def watch(self) -> tuple[str, ...]:
        return self.watch_terms


@dataclass(frozen=True)
class TimeWindow:
    line: int
    kind: str
    day: str
    start: str
    end: str
    owner: str = ""


@dataclass(frozen=True)
class TimePlan:
    windows: tuple[TimeWindow, ...] = ()
    buffer: int = 0
    limits: tuple[tuple[str, int, str], ...] = ()


_ROADMAP = re.compile(r"^###\s+(R\d+)\s*\|\s*([^|]+?)\s*\|\s*([^|]+?)\s*\|\s*(\d+)\s*$")
_STAGE = re.compile(r"^-\s+Stage\s+(S\d+):\s*([^|]+?)(?:\s*\|\s*(G-\d+))?\s*$")
_STEP = re.compile(r"^S\d+\.\d+$")
_REF = re.compile(r"^(?:R\d+/)?S\d+\.\d+$")
_DAY = re.compile(r"^\d{4}-\d{2}-\d{2}$")
_TIME = re.compile(r"^(\d{2}):(\d{2})$")
_WEEKDAYS = ("mon", "tue", "wed", "thu", "fri", "sat", "sun")


def _day(value: str) -> date | None:
    try:
        return date.fromisoformat(value) if _DAY.fullmatch(value) else None
    except ValueError:
        return None


def _clock(value: str) -> bool:
    match = _TIME.fullmatch(value)
    return bool(match and int(match[1]) < 24 and int(match[2]) < 60)


def _duration(value: str) -> tuple[int, int] | None:
    match = re.fullmatch(r"(\d+)(?:\s*-\s*(\d+))?\s*(m|h)", value.strip(), re.I)
    if not match:
        return None
    low = int(match[1]) * (60 if match[3].lower() == "h" else 1)
    high = int(match[2] or match[1]) * (60 if match[3].lower() == "h" else 1)
    return (low, high) if 0 < low <= high else None


def _road_section(text: str, heading: str) -> list[tuple[int, str]]:
    lines = _lines(text)
    found = False
    output = []
    for i, line in enumerate(lines):
        raw = _raw(line).strip()
        if not found:
            if raw == heading:
                found = True
            continue
        if _SECTION.match(raw):
            break
        output.append((i + 1, raw))
    return output


def _cost(value: str) -> bool:
    if value in ("-", "?") or re.fullmatch(r"with\s+S\d+\.\d+", value):
        return True
    match = re.fullmatch(r"(\d+)(?:\s*-\s*(\d+))?\s+[A-Z]{3}\s+(?:est|booked|paid)", value)
    return bool(match and int(match[1]) <= int(match[2] or match[1]))


def _step_row(raw: str, line: int) -> tuple[Step | None, str | None]:
    parts = [part.strip() for part in raw.strip().strip("|").split("|")]
    if len(parts) != 8 or not _STEP.fullmatch(parts[0]):
        return None, "unreadable roadmap step row"
    sid, role, title, proof, after, use, size, cost = parts
    if role not in ("core", "optional") and not re.fullmatch(r"replaced by S\d+\.\d+", role):
        return None, "unknown roadmap step role"
    if not title or not proof:
        return None, "roadmap step title or proof is missing"
    if after == "-":
        dependencies = ()
    else:
        dependencies = tuple(part.strip() for part in after.split(","))
        if not all(_REF.fullmatch(part) or part.startswith("outside: ") and len(part) > 9 for part in dependencies):
            return None, "unreadable roadmap prerequisite"
    duration = _duration(size) if size != "?" else None
    if size != "?" and duration is None:
        return None, "unreadable roadmap step size; use 90m, 3h or 3-4h"
    if not _cost(cost):
        return None, "unreadable roadmap step cost; use 40-60 EUR est, 50 EUR paid, - or ?; no thousands separator"
    return Step(sid, role, title, proof, dependencies, use, duration, cost, line), None


def parse_roadmaps(text: str) -> tuple[list[Roadmap], list[tuple[int, str]]]:
    roads, errors = [], []
    current = None
    seen = set()
    fields = {}
    for line, raw in _road_section(text, "## Roadmaps"):
        if not raw:
            continue
        history = re.match(r"^- (\d{4}-\d{2}-\d{2}) \| ([^|]+) \| (.+)$", raw)
        if history and current is None:
            if _day(history[1]):
                continue
            errors.append((line, "unreadable roadmap dated line"))
            continue
        if raw.startswith("### "):
            match = _ROADMAP.fullmatch(raw)
            if not match:
                current = None
                errors.append((line, "unreadable roadmap heading"))
                continue
            rid, title, status, priority = match.groups()
            current = Roadmap(rid, title, status, int(priority), "", "", "", None, (), [], [], [], line)
            roads.append(current)
            fields[rid] = set()
            if rid in seen:
                errors.append((line, "duplicate roadmap ID"))
            seen.add(rid)
            if status not in ("active", "paused", "done", "dropped"):
                errors.append((line, "unknown roadmap status"))
            continue
        if raw.startswith("#"):
            errors.append((line, "unreadable roadmap line"))
            continue
        if current is None:
            if raw.startswith(("-", "|")):
                errors.append((line, "unreadable roadmap line"))
            continue
        if raw.startswith("-") and not raw.startswith("- "):
            errors.append((line, "unreadable roadmap line"))
            continue
        if raw.startswith("- Stage"):
            match = _STAGE.fullmatch(raw)
            if not match:
                errors.append((line, "unreadable roadmap stage"))
                continue
            sid, title, goal = match.groups()
            if any(stage.id == sid for stage in current.stages):
                errors.append((line, "duplicate roadmap stage ID"))
            current.stages.append(Stage(sid, title, goal, line))
        elif raw.startswith("|"):
            if re.match(r"^\|\s*Step\s*\|", raw) or re.match(r"^\|\s*[-:]+\s*\|", raw):
                continue
            step, reason = _step_row(raw, line)
            if reason:
                errors.append((line, reason))
            elif step:
                if any(old.id == step.id for old in current.steps):
                    errors.append((line, "duplicate roadmap step ID"))
                current.steps.append(replace(step, roadmap=current.id))
        elif raw.startswith("- "):
            field = re.match(r"^- (Why|Source|Stop if|Review|Watch):\s*(.*)$", raw)
            if field:
                key, value = field.groups()
                if key in fields[current.id]:
                    errors.append((line, f"duplicate roadmap {key}"))
                fields[current.id].add(key)
                if not value.strip():
                    errors.append((line, f"empty roadmap {key}"))
                if key == "Why":
                    current.why = value
                elif key == "Source":
                    current.source = value
                elif key == "Stop if":
                    current.stop_if = value
                elif key == "Review":
                    current.review_date = _day(value)
                    if current.review_date is None:
                        errors.append((line, "unreadable roadmap review date"))
                else:
                    current.watch_terms = tuple(part.strip() for part in value.split(";") if part.strip())
                continue
            match = re.match(r"^- (\d{4}-\d{2}-\d{2}) \| ([^|]+) \| (.+)$", raw)
            if match and _day(match[1]):
                current.dated_lines.append(DatedLine(line, _day(match[1]), match[2].strip(), match[3].strip()))
            elif re.match(r"^- \d{4}[-/]", raw):
                errors.append((line, "unreadable roadmap dated line"))
            else:
                errors.append((line, "unreadable roadmap line"))
    for road in roads:
        for step in road.steps:
            if not any(stage.id == step.id.split(".")[0] for stage in road.stages):
                errors.append((step.line, "missing roadmap stage"))
            for dependency in step.after:
                if dependency.startswith("outside:"):
                    continue
                if "/" in dependency:
                    owner, sid = dependency.split("/")
                else:
                    owner, sid = road.id, dependency
                target = next((other for other in roads if other.id == owner), None)
                if not target or not any(other.id == sid for other in target.steps):
                    errors.append((step.line, f"missing roadmap step: {dependency}"))
        currencies = {part for step in road.steps for part in re.findall(r"\b([A-Z]{3})\b", step.cost)}
        if len(currencies) > 1:
            errors.append((road.line, "two currencies in one roadmap"))
        for step in road.steps:
            if step.role.startswith("replaced by "):
                replacement = step.role.removeprefix("replaced by ")
                if not any(other.id == replacement for other in road.steps):
                    errors.append((step.line, f"missing replacement roadmap step: {replacement}. {_next_free(road, replacement)}"))
            if step.cost.startswith("with "):
                purchase = step.cost.removeprefix("with ")
                if not any(other.id == purchase for other in road.steps):
                    errors.append((step.line, f"missing shared roadmap cost step: {purchase}"))
        for line, raw in _road_section(text, "## Time and money"):
            match = re.fullmatch(r"- Limit:\s*\d+\s+([A-Z]{3})\s*\|\s*(R\d+)", raw)
            if match and match[2] == road.id and currencies and match[1] not in currencies:
                errors.append((line, "two currencies in one roadmap"))
    def visit(key, path, done):
        if key in path:
            if key in owners:
                errors.append((owners[key].line, "roadmap prerequisite loop"))
            return
        if key in done:
            return
        path = (*path, key)
        if key in owners:
            step = owners[key]
            if step.role.startswith("replaced by "):
                visit(_step_key(key.split("/")[0], step.role.removeprefix("replaced by ")), path, done)
                done.add(key)
                return
            for dependency in owners[key].after:
                if not dependency.startswith("outside:"):
                    target = dependency if "/" in dependency else f"{key.split('/')[0]}/{dependency}"
                    visit(target, path, done)
        done.add(key)
    owners = {f"{road.id}/{step.id}": step for road in roads for step in road.steps}
    done = set()
    for key in owners:
        visit(key, (), done)
    for i, road in enumerate(roads):
        end = roads[i + 1].line if i + 1 < len(roads) else len(_lines(text)) + 1
        road.errors = [(line, reason) for line, reason in errors if road.line <= line < end]
    return roads, sorted(set(errors))


def _next_free(road: Roadmap, target: str) -> str:
    stage = target.split(".")[0]
    used = {int(step.id.split(".")[1]) for step in road.steps if step.id.startswith(stage + ".")}
    number = 1
    while number in used:
        number += 1
    return f"Next free number in {stage} is {stage}.{number}"


def _replacement_gap(road: Roadmap, target: str) -> str | None:
    stage, number = target.split(".")
    used = {int(step.id.split(".")[1]) for step in road.steps if step.id.startswith(stage + ".")}
    for candidate in range(1, int(number)):
        if candidate not in used:
            return f"Next free number in {stage} is {stage}.{candidate}"
    return None


def parse_time(text: str) -> tuple[TimePlan, list[tuple[int, str]]]:
    windows, limits, errors = [], [], []
    buffer = 0
    for line, raw in _road_section(text, "## Time and money"):
        if not raw:
            continue
        match = re.match(r"^- (Weekly|Extra|Not free|Held|Buffer|Limit):\s*(.+)$", raw)
        if not match:
            errors.append((line, "unreadable time or limit line"))
            continue
        kind, value = match.groups()
        if kind == "Buffer":
            parsed = _duration(value)
            if not parsed or parsed[0] != parsed[1]:
                errors.append((line, "unreadable time buffer"))
            else:
                buffer = parsed[0]
            continue
        if kind == "Limit":
            limit = re.fullmatch(r"(\d+)\s+([A-Z]{3})\s*\|\s*(R\d+)", value)
            if not limit:
                rid = re.search(r"\bR\d+\b", value)
                currency = re.search(r"\b[A-Z]{3}\b", value)
                roadmap_id = rid[0] if rid else "R1"
                if not currency:
                    road = next((r for r in parse_roadmaps(text)[0] if r.id == roadmap_id), None)
                    if road:
                        currency = next((re.search(r"\b[A-Z]{3}\b", step.cost) for step in road.steps
                                         if re.search(r"\b[A-Z]{3}\b", step.cost)), None)
                errors.append((line, f"unreadable limit line; add under ## Time and money: - Limit: 100 {currency[0] if currency else 'EUR'} | {roadmap_id}"))
            else:
                limits.append((limit[3], int(limit[1]), limit[2]))
            continue
        if kind == "Not free":
            if not _day(value):
                errors.append((line, "unreadable time date"))
            else:
                windows.append(TimeWindow(line, kind, value, "", ""))
            continue
        if kind == "Held":
            parts = value.split("|")
            if len(parts) != 2 or not parts[1].strip():
                errors.append((line, "unreadable held time owner"))
                continue
            value, owner = parts[0].strip(), parts[1].strip()
        else:
            owner = ""
        span = re.fullmatch(r"(.+?)\s+(\d{2}:\d{2})-(\d{2}:\d{2})", value)
        if not span or not _clock(span[2]) or not _clock(span[3]) or span[2] >= span[3]:
            errors.append((line, "unreadable time window"))
        elif kind == "Weekly" and span[1].lower() not in _WEEKDAYS or kind != "Weekly" and not _day(span[1]):
            errors.append((line, "unreadable time date"))
        else:
            windows.append(TimeWindow(line, kind, span[1], span[2], span[3], owner))
    return TimePlan(tuple(windows), buffer, tuple(limits)), errors


def _step_key(road: str, ref: str) -> str:
    return ref if "/" in ref else f"{road}/{ref}"


def _replacement(roads: list[Roadmap], key: str) -> str:
    lookup = {f"{road.id}/{step.id}": step for road in roads for step in road.steps}
    seen = set()
    while key in lookup and key not in seen:
        seen.add(key)
        step = lookup[key]
        if not step.role.startswith("replaced by "):
            break
        key = _step_key(key.split("/")[0], step.role.removeprefix("replaced by "))
    return key


def _named_steps(row: Result, roads: list[Roadmap]) -> set[str]:
    return {name for name in _leading_ids(row.subject) if "/" in name}


def _leading_ids(subject: str) -> list[str]:
    token = r"(?:R\d+/)?S\d+\.\d+"
    prefix = re.match(rf"^{token}(?=$|[^\w.])(?:\s*,\s*{token}(?=$|[^\w.]))*", subject)
    return re.findall(token, prefix[0]) if prefix else []


def _bad_step_separator(subject: str) -> bool:
    token = r"(?:R\d+/)?S\d+\.\d+"
    first = re.match(rf"^{token}(?=$|[^\w.])", subject)
    if not first:
        return False
    leading = re.match(rf"^{token}(?=$|[^\w.])(?:\s*,\s*{token}(?=$|[^\w.]))*", subject)
    return any(match.start() >= leading.end() for match in re.finditer(r"(?<![\w.])"+token+r"(?![\w.])", subject))


def _open_steps(road: Roadmap, results: list[Result], roads: list[Roadmap]) -> list[str]:
    return [f"{road.id}/{step.id}" for step in road.steps if step.role in {"core", "optional"}
            and not _met(road.id, step, results, roads)]


def _library_index(text: str | None) -> dict:
    if not text:
        return {}
    from lib import learning_library
    parsed = learning_library.parse_library(text)
    if parsed.errors:
        return {}
    return learning_library.item_index(text)


def _result_rules(old: str, new: str, library_text: str | None, *, library_check=True) -> list[str]:
    roads = parse_roadmaps(new)[0]
    new_rows = parse_results(new)[0]
    added, changed, _, _ = result_changes(old, new)
    errors = []
    for row in [*added, *(row for previous, row in changed if previous.subject != row.subject or previous.word != row.word)]:
        if row.word == "disputed":
            continue
        if _bad_step_separator(row.subject):
            errors.append(f"line {row.line}: separate step IDs with a comma: R1/S1.1, R2/S1.1")
            continue
        refs = _leading_ids(row.subject)
        if refs:
            qualified = next((ref.split("/")[0] for ref in refs if "/" in ref), None)
            for ref in refs:
                if "/" not in ref:
                    owners = [road.id for road in roads if any(step.id == ref for step in road.steps)]
                    if qualified in owners:
                        owners = [qualified, *(owner for owner in owners if owner != qualified)]
                    if owners:
                        errors.append(f"line {row.line}: write {owners[0]}/{ref}" +
                                      (f"; roadmaps: {', '.join(owners)}" if len(owners) > 1 else ""))
                    else:
                        errors.append(f"line {row.line}: write R<n>/{ref}; no roadmap has this step")
                    continue
                rid, sid = ref.split("/")
                road = next((r for r in roads if r.id == rid), None)
                if road is None:
                    errors.append(f"line {row.line}: no {rid}; roadmaps: {', '.join(r.id for r in roads) or 'none'}")
                elif not any(step.id == sid for step in road.steps):
                    errors.append(f"line {row.line}: open steps: {', '.join(_open_steps(road, new_rows, roads)) or 'none'}")
        elif row.word == "shown" and any(road.status == "active" for road in roads):
            road = next(r for r in roads if r.status == "active")
            open_steps = _open_steps(road, new_rows, roads)
            errors.append(f"line {row.line}: shown needs its step: start with {open_steps[0] if open_steps else road.id + '/S<n>.<n>'}. "
                          f"If it belongs to no step, use produced; open steps: {', '.join(open_steps) or 'none'}. "
                          "If more than one step fits, ask which.")
        if row.word != "finished":
            continue
        if refs:
            continue
        if not library_check:
            continue
        item = re.fullmatch(r"LIB-\d+", row.subject)
        prefix = re.match(r"LIB-\d+", row.subject)
        if prefix and not item:
            errors.append(f"line {row.line}: write {prefix[0]} alone and put the title in the note; a part of a book is partial")
            continue
        index = _library_index(library_text)
        if item:
            if item[0] not in index:
                errors.append(f"line {row.line}: write the title instead; it is linked when the item is added")
            elif not row.note.strip():
                errors.append(f"line {row.line}: put the title in the note")
            continue
        matches = [key for key, value in index.items() if str(value[1]).strip().casefold() == row.subject.strip().casefold()]
        if matches:
            for key in matches:
                note = row.subject + (f"; {row.note}" if row.note else "")
                errors.append(f"line {row.line}: - {row.date or 'unknown'} | {key} | finished | {row.source} | {note}")
            if len(matches) > 1:
                errors.append(f"line {row.line}: choose which item")
    return list(dict.fromkeys(errors))


def _met(road: str, step: Step, results: list[Result], roads: list[Roadmap] | None = None) -> bool:
    return any(row.word in {"shown", "accepted"} and f"{road}/{step.id}" in _named_steps(row, roads or [])
               for row in results)


def _latest_met(road: str, step: Step, results: list[Result], roads: list[Roadmap]) -> bool:
    subjects = {}
    for row in sorted(results, key=lambda row: (row.date or date.min, row.line)):
        if row.word in {"shown", "accepted", "disputed"} and f"{road}/{step.id}" in _named_steps(row, roads):
            subjects[row.subject] = row.word
    return any(word in {"shown", "accepted"} for word in subjects.values())


def edit_guidance(old: str, new: str) -> list[str]:
    old_roads = parse_roadmaps(old)[0]
    new_roads = parse_roadmaps(new)[0]
    old_results = parse_results(old)[0]
    new_results = parse_results(new)[0]
    old_raw = Counter(row.raw for row in old_results)
    output = []
    for road in new_roads:
        previous = next((other for other in old_roads if other.id == road.id), None)
        if previous is None and road.stages and not road.stages[0].goal_id:
            output.append(f"Stage {road.stages[0].id} of {road.id} has no Goal: create it with goals_writer.py --create, then add its ID to the stage line.")
        if road.status != "active" or not previous:
            continue
        for step in road.steps:
            if not step.role.startswith("replaced by "):
                continue
            old_step = next((other for other in previous.steps if other.id == step.id), None)
            if old_step and old_step.role == step.role:
                continue
            target = step.role.removeprefix("replaced by ")
            if any(other.id == target for other in road.steps) and not any(other.id == target for other in previous.steps):
                hint = _replacement_gap(road, target)
                if hint:
                    output.append(hint)
        for index, stage in enumerate(road.stages):
            core = [step for step in road.steps if step.id.split(".")[0] == stage.id and step.role == "core"]
            if not core or index + 1 == len(road.stages):
                continue
            old_core = [step for step in previous.steps if step.id.split(".")[0] == stage.id and step.role == "core"]
            if (not old_core or not all(_met(road.id, step, old_results, old_roads) for step in old_core)
                    ) and all(_met(road.id, step, new_results, new_roads) for step in core):
                output.append(f'All core steps of {road.id}/{stage.id} are met. Say so once and offer the next stage "{road.stages[index + 1].title}" with a target date. Close nothing.')
    for row in new_results:
        if old_raw[row.raw]:
            old_raw[row.raw] -= 1
            continue
        for key in sorted(_named_steps(row, new_roads)):
            rid, sid = key.split("/")
            road = next((r for r in new_roads if r.id == rid), None)
            if not road:
                continue
            step = next((s for s in road.steps if s.id == sid), None)
            if not step:
                continue
            standing = [old for old in old_results if old.word != "disputed" and key in _named_steps(old, old_roads)]
            if standing and not any(old.subject == row.subject for old in standing) and not re.search(r"\battempt \d+\b", row.subject, re.I):
                output.append(f'{key} already has a result. A new total or a dispute changes the old line (put the old word in the note); only a new attempt is a new line, with "attempt 2" in its subject.')
            if row.word not in ("shown", "accepted") or any(old.subject == row.subject and old.word == row.word for old in old_results):
                continue
            for other in new_roads:
                for candidate in other.steps:
                    waits = [dep for dep in candidate.after if dep.startswith("outside:")]
                    if not waits:
                        continue
                    if f"{other.id}/{candidate.id}" == key:
                        if _latest_met(other.id, candidate, old_results, old_roads) or not _latest_met(other.id, candidate, new_results, new_roads):
                            continue
                        for wait in waits:
                            output.append(f'The wait "{wait}" on {other.id}/{candidate.id} is over: remove it from After in a second edit.')
    return list(dict.fromkeys(output))


def _active_stages(road: Roadmap, goals: dict) -> list[Stage]:
    return [stage for stage in road.stages if road.status == "active" and stage.goal_id
            and goals.get(stage.goal_id, {}).get("status") == "active"]


@dataclass(frozen=True)
class Next:
    ready: list[Step]
    blocked: list[tuple[str, str, str]]
    close: list[tuple[str, str]]
    warnings: list[str]
    access: list[tuple[str, str, date]]
    unavailable: list[Step] = field(default_factory=list)


def next_steps(roads: list[Roadmap], goals: dict, results: list[Result], minutes: int | None = None,
               today: date | None = None, library=None) -> Next:
    today = today or date.today()
    unavailable = goals is None
    goals = goals or {}
    access = _access_dates(library, today)
    lookup = {f"{road.id}/{step.id}": (road, step) for road in roads for step in road.steps}
    met = {key: _met(road.id, step, results, roads) for key, (road, step) in lookup.items()}
    active = {_step_key(road.id, stage.id): stage for road in roads for stage in _active_stages(road, goals)}
    def effective(key):
        return _replacement(roads, key)
    def reason(key):
        key = effective(key)
        road, step = lookup[key]
        if met.get(key):
            return ""
        for dep in step.after:
            if dep.startswith("outside:"):
                return dep
            target = effective(_step_key(road.id, dep))
            if target not in lookup:
                return "missing step " + dep
            if not met.get(target):
                return "after " + (target.split("/")[1] if target.split("/")[0] == road.id else target)
        return ""
    def stage_target(key):
        road_id, sid = key.split("/")
        stage = active.get(f"{road_id}/{sid.split('.')[0]}")
        value = goals.get(stage.goal_id, {}).get("target_date")
        return value if isinstance(value, date) else _day(str(value))
    def target(key, path=()):
        if key in path:
            return None
        dates = [stage_target(key)]
        if key in lookup:
            dates.extend(day for _, day in access(lookup[key][1].use))
        for other, (road, step) in lookup.items():
            if any(effective(_step_key(road.id, dep)) == key for dep in step.after if not dep.startswith("outside:")):
                if other in active_steps:
                    dates.append(target(other, (*path, key)))
        return min((day for day in dates if day is not None), default=None)
    active_steps = {key for key, (road, step) in lookup.items()
                    if f"{road.id}/{step.id.split('.')[0]}" in active}
    ready, blocked, close, warnings = [], [], [], []
    resource_state = {}
    if library is not None:
        for key in active_steps:
            road, step = lookup[key]
            messages, usable = _resources(step.use, library, today)
            resource_state[key] = usable
            warnings.extend(messages)
    if unavailable:
        warnings.append("Goals are unavailable")
    if not roads:
        warnings.append("no roadmap")
    for road in roads:
        if road.status != "active":
            continue
        if not any(f"{road.id}/{stage.id}" in active for stage in road.stages) and not any(
                stage.goal_id and stage.goal_id not in goals for stage in road.stages):
            warnings.append(f"{road.id}: no active stage")
        for stage in road.stages:
            if stage.goal_id and stage.goal_id not in goals:
                warnings.append(f"{road.id}/{stage.id} names {stage.goal_id}")
            if stage.goal_id and goals.get(stage.goal_id, {}).get("status") not in (None, "active"):
                warnings.append(f"{road.id}/{stage.id}: roadmap still active; Goal {stage.goal_id} is {goals[stage.goal_id]['status']}")
                break
    for key, (road, step) in lookup.items():
        if key not in active_steps or step.role.startswith("replaced by "):
            continue
        if met[key]:
            continue
        why = reason(key)
        if why:
            blocked.append((road.id, step.id, why))
        elif minutes is None or step.size is not None and step.size[1] <= minutes:
            ready.append(step)
    for key, stage in active.items():
        road_id, stage_id = key.split("/")
        road = next(r for r in roads if r.id == road_id)
        if any("unreadable" in reason or "unknown" in reason for _, reason in road.errors):
            warnings.append(f"{road_id}/{stage_id}: stage cannot close; unreadable roadmap rows")
            continue
        core = [step for (rid, step) in [(road.id, s) for road in roads for s in road.steps]
                if rid == road_id and step.id.startswith(stage_id + ".") and step.role == "core"]
        if core and all(met.get(f"{road_id}/{step.id}") for step in core):
            close.append((road_id, stage.id))
    def order(entry):
        step = entry
        road_id = step.roadmap
        road = next(r for r in roads if r.id == road_id)
        deadline = target(f"{road_id}/{step.id}")
        return (step.role != "core", deadline is None or not 0 <= (deadline - today).days <= 14,
                deadline if deadline is not None and 0 <= (deadline - today).days <= 14 else date.max,
                road.priority if road.priority is not None else 999999, road.line, step.line)
    ready.sort(key=order)
    unavailable = []
    if library is not None:
        for step in list(ready):
            if not resource_state.get(f"{step.roadmap}/{step.id}", True):
                unavailable.append(step)
                ready.remove(step)
    ready = ready[:3]
    access_rows = [(f"{step.roadmap}/{step.id}", item, day) for step in ready for item, day in access(step.use)]
    return Next(ready, blocked, close, warnings, access_rows, unavailable)


def _resources(uses: str, library, today: date) -> tuple[list[str], bool]:
    if not library:
        return [], True
    from lib import learning_library
    rows = learning_library.step_resources(uses, library, today)
    return [message for message, _ in rows if message], not rows or any(usable for _, usable in rows)


def _access_dates(library, today):
    if library is None or library == "":
        return lambda value: []
    from lib.learning_library import access_end, parse_library
    parsed = parse_library(library) if isinstance(library, str) else library
    def ends(value):
        rows = []
        for item in dict.fromkeys(re.findall(r"\bLIB-\d+\b", value)):
            day = access_end(item, parsed, today)
            if isinstance(day, date):
                rows.append((item, day))
        return rows
    return ends


@dataclass(frozen=True)
class CostRow:
    step: str
    low: int
    high: int


@dataclass(frozen=True)
class Cost:
    running: list[CostRow]
    core_low: int
    core_high: int
    total_low: int
    total_high: int
    held: list[str]
    unknown: list[str]
    currency: str
    limit: int | None
    incomplete: bool
    error: str = ""


def roadmap_cost(road: Roadmap, plan: TimePlan) -> Cost:
    low = high = core_low = core_high = 0
    rows, held, unknown = [], [], []
    limit_row = next(((amount, code) for rid, amount, code in plan.limits if rid == road.id), None)
    limit = limit_row[0] if limit_row else None
    currency = limit_row[1] if limit_row else ""
    currencies = {part for step in road.steps for part in re.findall(r"\b([A-Z]{3})\b", step.cost)}
    if currency:
        currencies.add(currency)
    if len(currencies) > 1:
        return Cost([], 0, 0, 0, 0, [], [], "", limit, True, "two currencies in one roadmap; no total")
    for step in sorted(road.steps, key=lambda step: (step.role == "optional", step.line)):
        if step.role.startswith("replaced by "):
            if not re.search(r"\s(?:booked|paid)$", step.cost):
                continue
        if step.cost == "?":
            if not step.role.startswith("replaced by "):
                unknown.append(step.id)
                continue
        elif step.cost.startswith("with "):
            pass
        elif step.cost != "-":
            match = re.fullmatch(r"(\d+)(?:\s*-\s*(\d+))?\s+([A-Z]{3})\s+(est|booked|paid)", step.cost)
            if not match:
                continue
            a, b, code, kind = match.groups()
            currency = currency or code
            a, b = int(a), int(b or a)
            if kind == "paid":
                b = a
            low += a
            high += b
            if step.role == "core" or step.role.startswith("replaced by "):
                core_low += a
                core_high += b
        if not step.role.startswith("replaced by "):
            rows.append(CostRow(step.id, low, high))
        if limit is not None and high > limit and step.role == "optional":
            held.append(step.id)
    return Cost(rows, core_low, core_high, low, high, held, unknown, currency, limit, bool(unknown))


@dataclass(frozen=True)
class Block:
    roadmap: str
    step: str
    start: datetime
    end: datetime


@dataclass(frozen=True)
class NotPlaced:
    roadmap: str
    step: str
    reason: str


@dataclass(frozen=True)
class Week:
    blocks: list[Block]
    conflicts: list[str]
    core_short: int
    total_short: int
    not_placed: list[NotPlaced]
    not_counted: list[tuple[str, str, str]]
    zone: str
    warnings: list[str] = field(default_factory=list)


def _time_on(day, value, zone):
    hour, minute = map(int, value.split(":"))
    return datetime.combine(day, time(hour, minute), zone)


def _elapsed(start, end):
    return int((end.astimezone(timezone.utc) - start.astimezone(timezone.utc)).total_seconds() // 60)


def _overlap(a, b):
    return max(a[0], b[0]), min(a[1], b[1])


def _union_minutes(windows):
    total = 0
    end = None
    for a, b in sorted(windows):
        if end is None or a >= end:
            total += _elapsed(a, b)
            end = b
        elif b > end:
            total += _elapsed(end, b)
            end = b
    return total


def _merge_windows(windows):
    merged = []
    for a, b in sorted(windows):
        if merged and a <= merged[-1][1]:
            merged[-1] = (merged[-1][0], max(b, merged[-1][1]))
        else:
            merged.append((a, b))
    return merged


def plan_week(roads: list[Roadmap], plan: TimePlan, goals: dict, start: date, end: date,
              busy: list[str] | None = None, zone=None, results: list[Result] | None = None,
              today: date | None = None, library=None) -> Week:
    from lib.calendar_time import owner_zone
    zone = zone or owner_zone()
    today = today or date.today()
    access = _access_dates(library, today)
    days = [start + timedelta(days=i) for i in range((end - start).days + 1)]
    windows, held, events, conflicts = [], [], [], []
    for value in busy or []:
        match = re.fullmatch(r"(\d{4}-\d{2}-\d{2})\s+(\d{2}:\d{2})-(\d{2}:\d{2})", value)
        if not match or not _day(match[1]) or not _clock(match[2]) or not _clock(match[3]) or match[2] >= match[3]:
            conflicts.append("unreadable busy time")
            continue
        day = _day(match[1])
        events.append((_time_on(day, match[2], zone), _time_on(day, match[3], zone)))
    for day in days:
        token = day.isoformat()
        if any(w.kind == "Not free" and w.day == token for w in plan.windows):
            continue
        extra = [w for w in plan.windows if w.kind == "Extra" and w.day == token]
        weekly = [w for w in plan.windows if w.kind == "Weekly" and w.day.lower() == _WEEKDAYS[day.weekday()]]
        for w in extra or weekly:
            windows.append((_time_on(day, w.start, zone), _time_on(day, w.end, zone)))
        for w in plan.windows:
            if w.kind == "Held" and w.day == token:
                held.append((_time_on(day, w.start, zone), _time_on(day, w.end, zone), w.owner))
    def subtract(windows, occupied):
        out = []
        for a, b in windows:
            cursor = a
            for x, y in sorted(occupied):
                x, y = _overlap((a, b), (x, y))
                if x >= y:
                    continue
                if cursor < x:
                    out.append((cursor, x))
                cursor = max(cursor, y)
            if cursor < b:
                out.append((cursor, b))
        return out
    occupied = [(a - timedelta(minutes=plan.buffer), b + timedelta(minutes=plan.buffer)) for a, b in events]
    active = {road.id for road in roads if road.status == "active"}
    known = {road.id: road.status for road in roads}
    reserved = []
    owner_held = {}
    for a, b, owner in held:
        for x, y in events:
            if max(a, x) < min(b, y):
                conflicts.append(f"held time {owner}: {a.isoformat()} conflicts with {x.isoformat()}; nothing moves")
        if known.get(owner) == "paused":
            continue
        for x, y, other in reserved:
            if owner != other and max(a, x) < min(b, y):
                conflicts.append(f"held time {owner} conflicts with {other}; nothing moves")
        spans = subtract([(a, b)], [(x, y) for x, y, _ in reserved])
        reserved.extend((x, y, owner) for x, y in spans)
        if owner in active:
            owner_held.setdefault(owner, []).extend(subtract(spans, occupied))
    owner_held = {owner: _merge_windows(spans) for owner, spans in owner_held.items()}
    available = _merge_windows(subtract(_merge_windows(windows), occupied + [(a, b) for a, b, _ in reserved]))
    lookup = {f"{road.id}/{step.id}": (road, step) for road in roads for step in road.steps}
    met = {key: _met(road.id, step, results or [], roads) for key, (road, step) in lookup.items()}
    stages = {f"{road.id}/{stage.id}": stage for road in roads for stage in _active_stages(road, goals)}
    work = []
    warnings = []
    for road in roads:
        for step in road.steps:
            if f"{road.id}/{step.id.split('.')[0]}" not in stages or step.role.startswith("replaced by "):
                continue
            if met[f"{road.id}/{step.id}"]:
                continue
            work.append((road, step))
            if library is not None:
                messages, _ = _resources(step.use, library, today)
                warnings.extend(messages)
    def target(entry, path=()):
        road, step = entry
        key = f"{road.id}/{step.id}"
        if key in path:
            return None
        stage = stages.get(f"{road.id}/{step.id.split('.')[0]}")
        value = goals.get(stage.goal_id, {}).get("target_date") if stage and stage.goal_id else None
        dates = [value if isinstance(value, date) else _day(str(value))]
        dates.extend(day for _, day in access(step.use))
        for other_road, other_step in work:
            if any(_replacement(roads, _step_key(other_road.id, dep)) == key for dep in other_step.after if not dep.startswith("outside:")):
                dates.append(target((other_road, other_step), (*path, key)))
        return min((day for day in dates if day is not None), default=None)
    def order(entry):
        road, step = entry
        deadline = target(entry)
        urgent = deadline is not None and 0 <= (deadline - today).days <= 14
        return (step.role != "core", not urgent, deadline if urgent else date.max, road.priority or 999999, road.line, step.line)
    work.sort(key=order)
    not_placed, not_counted, blocks = [], [], []
    placed = set()
    tried = set()
    def end_of(key):
        road, sid = key.split("/")
        return next(b.end for b in blocks if b.roadmap == road and b.step == sid)
    def fit(entry):
        road, step = entry
        key = f"{road.id}/{step.id}"
        if key in tried:
            return
        tried.add(key)
        if any(dep.startswith("outside:") for dep in step.after):
            not_counted.append((road.id, step.id, next(dep for dep in step.after if dep.startswith("outside:"))))
            return
        if step.size is None:
            not_counted.append((road.id, step.id, "unknown size"))
            return
        earliest = None
        for dep in step.after:
            target_key = _replacement(roads, _step_key(road.id, dep))
            if met.get(target_key):
                continue
            if target_key not in lookup:
                not_placed.append(NotPlaced(road.id, step.id, "missing step " + dep))
                return
            if target_key not in placed:
                owner, sid = target_key.split("/")
                dependency = next((other for other in work if other[0].id == owner and other[1].id == sid), None)
                if dependency:
                    fit(dependency)
                if target_key not in placed:
                    if not any(row.roadmap == road.id and row.step == step.id for row in not_placed):
                        not_placed.append(NotPlaced(road.id, step.id, "after " + dep))
                    return
            end = end_of(target_key)
            earliest = max(earliest, end) if earliest else end
        size = step.size[1]
        preferred = [(a, b, True) for a, b in owner_held.get(road.id, [])] + [(a, b, False) for a, b in available]
        for a, b, own in sorted(preferred, key=lambda value: (not value[2], value[0])):
            if earliest is not None:
                a = max(a, earliest)
            if _elapsed(a, b) < size:
                continue
            finish = a + timedelta(minutes=size)
            if _elapsed(a, finish) != size:
                finish = (a.astimezone(timezone.utc) + timedelta(minutes=size)).astimezone(zone)
            blocks.append(Block(road.id, step.id, a, finish))
            placed.add(key)
            if own:
                owner_held[road.id] = subtract(owner_held[road.id], [(a, finish)])
            else:
                available[:] = subtract(available, [(a, finish)])
            return
        not_placed.append(NotPlaced(road.id, step.id, "fits in no single window"))
    for entry in work:
        fit(entry)
    needed = {key: step.size[1] for road, step in work if step.size is not None and not any(dep.startswith("outside:") for dep in step.after)
              for key in [f"{road.id}/{step.id}"]}
    core_needed = {key: step.size[1] for road, step in work if step.role == "core" and step.size is not None and not any(dep.startswith("outside:") for dep in step.after)
                   for key in [f"{road.id}/{step.id}"]}
    free = _union_minutes(_merge_windows(subtract(_merge_windows(windows), occupied + [(a, b) for a, b, _ in reserved])))
    held_minutes = 0
    owner_held_original = {owner: _merge_windows(subtract([(a, b) for a, b, held_owner in reserved if held_owner == owner], occupied))
                           for _, _, owner in reserved if owner in active}
    for owner, spans in owner_held_original.items():
        owner_need = sum(step.size[1] for road, step in work if road.id == owner and step.size is not None and not any(dep.startswith("outside:") for dep in step.after))
        held_minutes += min(owner_need, _union_minutes(spans))
    free_all = free + held_minutes
    core_held = 0
    for owner, spans in owner_held_original.items():
        owner_need = sum(step.size[1] for road, step in work if road.id == owner and step.role == "core" and step.size is not None and not any(dep.startswith("outside:") for dep in step.after))
        core_held += min(owner_need, _union_minutes(spans))
    free_core = free + core_held
    blocks.sort(key=lambda block: block.start)
    return Week(blocks, conflicts, max(0, sum(core_needed.values()) - free_core),
                max(0, sum(needed.values()) - free_all), not_placed, not_counted, str(zone), warnings)


def read_goals(text: str) -> dict | None:
    import yaml
    if not text:
        return {}
    if not text.startswith("---"):
        return None
    parts = text.split("---", 2)
    if len(parts) < 3:
        return None
    try:
        data = yaml.safe_load(parts[1])
    except yaml.YAMLError:
        return None
    if not isinstance(data, dict) or not isinstance(data.get("goals"), list):
        return None
    return {row["id"]: row for row in data["goals"] if isinstance(row, dict) and isinstance(row.get("id"), str)}


def roadmap_check(text: str) -> list[tuple[int, str]]:
    _, road_errors = parse_roadmaps(text)
    _, time_errors = parse_time(text)
    _, result_errors = parse_results(text)
    return sorted(set(road_errors + time_errors + result_errors))
