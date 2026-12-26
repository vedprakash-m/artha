"""The standard work map: which programs exist, how each is built and how to get its live data.

state/work/work-map.yaml belongs to Artha. work:refresh runs whatever the map lists and every Work command reads the
same map, so a new program is one more entry and needs no code. With the question link installed, Artha asks for periodic checks;
only changes come back, and they are checked before they are used.
"""
from __future__ import annotations

import copy
import re
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from lib.private_overrides import private_override
from work import bridge_files

CHECK_AFTER_DAYS = 4
WARN_AFTER_DAYS = 10
LIVE_STALE_HOURS = 18
LISTS = {"programs": "name", "queries": "id", "m365": "id"}
WORDS = {"programs": "program", "queries": "query", "m365": "question"}
RUN_FIELDS = ("engine", "query_id", "organization", "project", "wiql", "cluster", "database", "kql")
HEAD = ("# The standard work map. Maintained by Work commands.\n"
        "# Do not edit by hand.\n")


def _work(work: Path | None) -> Path:
    return work or bridge_files.WORK


def _question_link():
    try:
        import work.addon_question_link as link
    except ModuleNotFoundError as exc:
        if exc.name != "work.addon_question_link":
            raise
        return None
    return link


def load(work: Path | None = None) -> dict[str, Any]:
    """The map, or an empty one. A damaged file raises: it must never be taken for an empty map."""
    import yaml

    path = _work(work) / "work-map.yaml"
    if not path.exists():
        return {"version": 0, "programs": [], "queries": [], "m365": [], "health": {}, "applied": [], "history": []}
    try:
        data = yaml.safe_load(path.read_text(encoding="utf-8-sig"))
    except yaml.YAMLError:
        data = None
    if not isinstance(data, dict) or any(not isinstance(data.get(key), list) for key in LISTS):
        raise ValueError("work-map.yaml is damaged")
    return data


def save(data: dict[str, Any], work: Path | None = None) -> None:
    import yaml

    data["history"] = data.get("history", [])[-40:]
    bridge_files._write(_work(work) / "work-map.yaml",
                        HEAD + yaml.safe_dump(data, sort_keys=False, allow_unicode=True, width=120))


def _key(value: object) -> str:
    return " ".join(str(value or "").split()).casefold()


def _aliases(entry: dict) -> set[str]:
    names = entry.get("aliases") if isinstance(entry.get("aliases"), list) else []
    return {_key(entry.get("name")), *map(_key, names)} - {""}


def _find(entries: list[dict], entry: dict, field: str) -> dict | None:
    exact = next((old for old in entries if _key(old.get(field)) == _key(entry.get(field))), None)
    if exact or field != "name":
        return exact
    return next((old for old in entries if _aliases(old) & _aliases(entry)), None)


def _merge_streams(old: list, new: list) -> list[dict]:
    kept = [s for s in old if isinstance(s, dict)]
    for stream in (s for s in new if isinstance(s, dict)):
        name = _key(stream.get("id") or stream.get("name"))
        match = next((s for s in kept if name in (_key(s.get("id")), _key(s.get("name")))), None) if name else None
        if match is None:
            kept.append(stream)
        else:
            match.update(stream)
    return kept


def merge(current: dict[str, Any], change: dict[str, Any], source: str, when: str) -> tuple[dict[str, Any], list[str]]:
    """The map with the change applied, and what changed. Entries that the change leaves out stay as they are."""
    data, notes = copy.deepcopy(current), []
    for kind, field in LISTS.items():
        entries = change.get(kind) or []
        if not isinstance(entries, list):
            raise ValueError(f"{kind} is not a list")
        for entry in entries:
            if not isinstance(entry, dict) or not _key(entry.get(field)):
                raise ValueError(f"an entry in {kind} has no {field}")
            entry, old = copy.deepcopy(entry), _find(data[kind], entry, field)
            if old is None:
                data[kind].append(entry)
                notes.append(f"added {WORDS[kind]} {entry[field]}")
                continue
            before = copy.deepcopy(old)
            streams = entry.pop("workstreams", None)
            if old.get("role_by") == "owner" and source != "owner":
                entry.pop("role", None)  # what the owner said about his own role stands
            if _key(entry[field]) == _key(old[field]):
                entry[field] = old[field]  # another spelling is not a rename
            old.update(entry)
            if isinstance(streams, list):
                old["workstreams"] = _merge_streams(old.get("workstreams") or [], streams)
            if old != before:
                notes.append(f"changed {WORDS[kind]} {old[field]}")
    retired = change.get("retired") or {}
    if not isinstance(retired, dict):
        raise ValueError("retired is not a set of lists")
    for kind, field in LISTS.items():
        for name in retired.get(kind) or []:
            old = _find(data[kind], {field: name}, field)
            if old is None or old.get("status") == "ended" and kind == "programs":
                continue
            if kind == "programs":
                old["status"] = "ended"
            else:
                data[kind].remove(old)
            notes.append(f"ended {WORDS[kind]} {name}")
    ended = set().union(*(_aliases(p) for p in data["programs"] if p.get("status") == "ended"))
    for kind in ("queries", "m365"):
        data[kind] = [entry for entry in data[kind] if _key(entry.get("program")) not in ended]
    if notes:
        data["version"] = int(data.get("version") or 0) + 1
        data.setdefault("history", []).append({"date": when, "source": source, "changes": notes[:60]})
    return data, notes


def _proposal(text: str) -> dict[str, Any]:
    import yaml

    block = re.search(r"^```ya?ml\s*\n(.*?)^```", text.replace("\r\n", "\n"), re.DOTALL | re.MULTILINE)
    if not block:
        raise ValueError("the answer has no yaml block")
    try:
        data = yaml.safe_load(block[1])
    except yaml.YAMLError as exc:
        mark = getattr(exc, "problem_mark", None)
        raise ValueError(f"the yaml block is not valid{f' near line {mark.line + 1}' if mark else ''}") from None
    if not isinstance(data, dict) or not (data.get("confirmed") is True or data.keys() & {*LISTS, "retired"}):
        raise ValueError("the yaml block holds neither a confirmation nor changes")
    return data


def take_answers(data: dict[str, Any], work: Path | None = None) -> tuple[dict[str, Any], list[str]]:
    """Apply every complete answer to a map check that was not applied yet. An unusable answer changes nothing."""
    link = _question_link()
    if link is None:
        return data, []

    notes: list[str] = []
    waiting = {p.name for p in link.open_requests(work)}
    for request in link._requests(work):
        if (request.name in waiting or request.stem in data.setdefault("applied", [])
                or bridge_files._field(bridge_files._read(request), "kind") != "map_check"):
            continue
        answer = bridge_files._read(link._root(work) / "answers" / request.name)
        updated = bridge_files._field(answer, "updated")
        try:
            age = _age(updated)
            if age is None or age < timedelta(hours=-1):
                raise ValueError("the header has no usable date")
            data, changed = merge(data, _proposal(answer), request.stem, updated)
            data["confirmed_at"] = updated
            data.pop("unusable", None)
            notes.append(f"{request.stem}: " + ("; ".join(changed[:12]) if changed else "still correct, no change"))
        except (ValueError, TypeError, AttributeError) as exc:
            data["unusable"] = f"{request.stem}: {exc}"
            notes.append(f"{request.stem} could not be used ({exc}); the map was not changed")
        data["applied"].append(request.stem)
    return data, notes


def _age(value: object) -> timedelta | None:
    try:
        when = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError:
        return None
    return datetime.now(timezone.utc) - (when if when.tzinfo else when.replace(tzinfo=timezone.utc))


def failing(data: dict[str, Any], at_least: int = 1) -> list[str]:
    health = data.get("health") or {}
    return [str(q["id"]) for q in data["queries"] if (health.get(str(q["id"])) or {}).get("fails", 0) >= at_least]


def check_due(data: dict[str, Any]) -> bool:
    age = _age(data.get("confirmed_at"))
    return age is None or age > timedelta(days=CHECK_AFTER_DAYS) or bool(data.get("unusable"))


def check_questions(data: dict[str, Any]) -> list[str]:
    """The regular work-map check. Only changes come back."""
    asked = [
        f"Compare `../work-map.yaml` (version {data.get('version', 0)}, next to this folder) with your live configuration "
        "and your newest sources. Is it still right for every program: name, my role, status, workstreams, owners, area "
        "paths, queries, meetings, chats and documents?",
        "Add what is missing: new programs, workstreams, owners, queries, meetings and documents. Name programs that you "
        "see mentioned but that are not in the map.",
        "Name what ended, was renamed or was replaced since the map was last confirmed.",
        "For each program without a working query for its status, risks, incidents or measures: give one, or say why "
        "there is none.",
        "For each program, give the questions to ask Microsoft 365 for new decisions, commitments, risks and changes. "
        "Name the meeting series, chats and people to look for, and the number of days to look back.",
    ]
    health = data.get("health") or {}
    broken = [f"{name} ({(health.get(name) or {}).get('error', 'failed')})" for name in failing(data, 2)]
    if broken:
        asked.append("These queries fail for Artha. Correct or retire each one: " + "; ".join(broken[:25]))
    if data.get("unusable"):
        asked.append(f"Your last answer could not be used. Send it again in the documented format. Reason: {data['unusable']}")
    return asked


def refresh(work: Path | None = None, **options: Any) -> str:
    """One round: take over checked changes, run every query, record what works, ask for a check when it is due."""
    from work import live_sources

    before = load(work)
    data, notes = take_answers(copy.deepcopy(before), work)
    results = live_sources.fetch(data["queries"], **options)
    old = {str(q["id"]): q for q in before["queries"]}
    health = before.get("health") or {}
    undo = [i for i, q in enumerate(data["queries"]) if not results[i]["ok"] and str(q["id"]) in old
            and any(q.get(k) != old[str(q["id"])].get(k) for k in RUN_FIELDS)
            and (health.get(str(q["id"])) or {}).get("fails") == 0]
    if undo:  # a change that breaks a working query is not used
        for i in undo:
            notes.append(f"kept the old query {data['queries'][i]['id']}: the new one failed ({results[i]['error']})")
            data["queries"][i] = old[str(data["queries"][i]["id"])]
        for i, again in zip(undo, live_sources.fetch([data["queries"][i] for i in undo], **options), strict=True):
            results[i] = again
    now = datetime.now(timezone.utc).isoformat(timespec="seconds")
    data["health"] = {}
    for query, result in zip(data["queries"], results, strict=True):
        last = health.get(str(query["id"])) or {}
        data["health"][str(query["id"])] = {"last_ok": now, "fails": 0} if result["ok"] else {
            "last_ok": last.get("last_ok"), "fails": int(last.get("fails") or 0) + 1, "error": result["error"]}
    good = sum(r["ok"] for r in results)
    if good:
        live_sources.write(data, results, work)
    if data["queries"] or data["programs"] or data["applied"]:
        save(data, work)
    lines = [f"Work map: {len(programs(data))} programs, version {data['version']}."]
    lines += [f"Work map: {note}." for note in notes]
    if data["queries"]:
        bad = failing(data)
        lines.append(f"Live data: {good} of {len(results)} queries worked" + (f"; failed: {', '.join(bad)}" if bad else "")
                     + "." + ("" if good else " The earlier results were kept."))
    link = _question_link()
    if link is None:
        lines.append("Work map check: question link not installed.")
        return "\n".join(lines)
    waiting = [p for p in link.open_requests(work)
               if bridge_files._field(bridge_files._read(p), "kind") == "map_check"]
    if waiting:
        lines.append(f"Work map: waiting for a check ({waiting[-1].stem}).")
    elif check_due(data):
        path = link.ask(check_questions(data), kind="map_check", work=work)
        lines.append(f"Work map: requested a check ({path.stem}).")
    return "\n".join(lines)


def owner_change(name: str, role: str = "", *, end: bool = False, work: Path | None = None) -> str:
    """Add, correct or end a program and request details for a new one if possible."""
    name = " ".join(name.split())
    if not name:
        raise ValueError("a program name is needed")
    data = load(work)
    known = _find(data["programs"], {"name": name}, "name")
    if end:
        if known is None:
            raise ValueError(f"the map has no program {name}")
        change: dict[str, Any] = {"retired": {"programs": [known["name"]]}}
    else:
        change = {"programs": [{"name": known["name"] if known else name, "status": "active", **({"role": role, "role_by": "owner"} if role else {})}]}
    data, notes = merge(data, change, "owner", datetime.now(timezone.utc).isoformat(timespec="seconds"))
    if not notes:
        return f"No change: {name} is already in the work map."
    save(data, work)
    if known is None:
        link = _question_link()
        if link is None:
            notes.append("program details request: question link not installed")
        else:
            link.ask([f"The owner added the program {name} to `../work-map.yaml`. Send what you know about it: "
                      "aliases, workstreams with owners, area paths, queries, meetings, chats, documents and Microsoft 365 "
                      "questions. If you hold nothing about it, answer with `confirmed: true` and say so in the notes."],
                     kind="map_check", work=work)
            notes.append("requested its details")
    return f"Work map: {'; '.join(notes)}."


def programs(data: dict[str, Any]) -> list[dict]:
    return [p for p in data["programs"] if p.get("status") != "ended"]


def mine(data: dict[str, Any]) -> list[dict]:
    """Programs that still ask for the owner's time; one that he handed over stays in the map for reference."""
    return [p for p in programs(data) if _key(p.get("role")) != "handed over"]


def _counts(live: dict, name: object) -> str:
    row = (live.get("counts") or {}).get(str(name)) or {}
    return f"; {row['open']} open work items, {row['late']} past target, {row['changed']} changed in 7 days" if row else ""


def warnings(data: dict[str, Any], live: dict) -> list[str]:
    out, age, fresh = [], _age(data.get("confirmed_at")), _age(live.get("updated"))
    if age is None:
        out.append("⚠ This map has not been confirmed yet.")
    elif age > timedelta(days=WARN_AFTER_DAYS):
        out.append(f"⚠ This map was last confirmed {age.days} days ago; new or changed programs can be missing.")
    if fresh is None:
        out.append("⚠ No live data yet: run work refresh.")
    elif fresh > timedelta(hours=LIVE_STALE_HOURS):
        out.append(f"⚠ Live data is {fresh.total_seconds() / 3600:.0f} hours old: run work refresh.")
    if bad := failing(data):
        out.append(f"⚠ {len(bad)} of {len(data['queries'])} live queries fail; those numbers are missing: {', '.join(bad[:8])}")
    return out


def context(work: Path | None = None) -> str:
    """The same program context for every Work command. Reads only."""
    from work import live_sources

    data = load(work)
    if not data["programs"]:
        return ""
    live = live_sources.summary(work)
    lines = ["", "§ My programs (standard work map)"]
    for p in sorted(programs(data), key=lambda p: p not in mine(data)):
        streams = [s for s in p.get("workstreams") or [] if isinstance(s, dict)]
        lines.append(f"- {p['name']} ({p.get('role') or 'role unknown'}, {p.get('status') or 'status unknown'})"
                     + (f": {len(streams)} workstreams" if streams else "") + _counts(live, p["name"]))
    lines += warnings(data, live)
    details = ["work-map.yaml", "live-sources.md", "live-findings.md", *private_override("work_detail_files", [])]
    lines.append("Details in state/work: " + ", ".join(details))
    return "\n".join(lines) + "\n"


def attention(work: Path | None = None) -> str:
    """Why Work is not all clear although today's mail and meetings are; empty when nothing is known to be open."""
    from work import live_sources

    data, live = load(work), live_sources.summary(work)
    if not programs(data):
        return ""
    late = {str(p["name"]): ((live.get("counts") or {}).get(str(p["name"])) or {}).get("late", 0) for p in mine(data)}
    found = [f"{name} {count}" for name, count in late.items() if count]
    if found:
        return f"work items past target: {', '.join(found)} (see live-sources.md)"
    return "" if (age := _age(live.get("updated"))) and age <= timedelta(hours=LIVE_STALE_HOURS) else "no current program data"


def health_line(work: Path | None = None) -> str:
    from work import live_sources

    active, live = mine(load(work)), live_sources.summary(work)
    if not active:
        return ""
    late = sum(((live.get("counts") or {}).get(str(p["name"])) or {}).get("late", 0) for p in active)
    return f"Programs:             {len(active)} active, {late} work items past target"


def _names(program: dict) -> dict[str, dict | None]:
    """Text that points at this program in a meeting title, with the workstream it belongs to."""
    found: dict[str, dict | None] = dict.fromkeys(_aliases(program))
    for stream in (s for s in program.get("workstreams") or [] if isinstance(s, dict)):
        plain = re.sub(r"^[A-Za-z]{1,3}[\d.]*\s+(?=\S)", "", str(stream.get("name") or ""))
        for value in (stream.get("name"), plain, *(stream.get("aliases") or [])):
            found.setdefault(_key(value), stream)
    for series in program.get("meetings") or []:
        found.setdefault(_key(series), None)
    return {name: stream for name, stream in found.items() if len(name) >= 3}


def for_title(title: str, work: Path | None = None) -> list[str]:
    """Program context for a meeting."""
    from work import live_sources

    data, text, out = load(work), _key(title), []
    live = live_sources.summary(work)
    for program in programs(data):
        hits = {name: s for name, s in _names(program).items() if re.search(rf"(?<!\w){re.escape(name)}(?!\w)", text)}
        if not hits:
            continue
        out.append(f"  📊 {program['name']}: my role {program.get('role') or 'unknown'}, "
                   f"{program.get('status') or 'status unknown'}{_counts(live, program['name'])}")
        seen: list[dict] = []
        for stream in (s for s in hits.values() if s):
            if stream not in seen:
                seen.append(stream)
                out.append(f"     {stream.get('name')}: owner {stream.get('owner') or 'unknown'}")
    return out
