#!/usr/bin/env python3
"""Save exact Learning result edits through the canonical State writer."""

from __future__ import annotations

import argparse
import hashlib
import os
import re
import sys
from datetime import date
from pathlib import Path

from catchup_core.session_lock import SessionBusy, installation_fence, require_active_installation, session_lock
from lib import state_writer
from lib.catchup import _undamaged, apply_edits
from lib.learning_records import (check_learning_change, drop_repeated_results, parse_results, progress_date,
                                  retry_heading_edits, with_updated_date, next_steps, parse_roadmaps, parse_time,
                                  plan_week, read_goals, roadmap_check, roadmap_cost, edit_guidance, result_changes)


def _target() -> Path:
    return Path(__file__).resolve().parents[1] / "state" / "learning.md"


def _pending() -> bool:
    import handoff
    return handoff.active_pending() is not None


def _read(path: Path) -> str:
    return path.read_text(encoding="utf-8") if path.is_file() else ""


def _goals() -> dict | None:
    path = _target().parent / "goals.md"
    return None if path.is_file() and not path.stat().st_size else read_goals(_read(path))


def _hours(minutes: int) -> str:
    return f"{minutes // 60}h {minutes % 60}m" if minutes % 60 else f"{minutes // 60}h"


def _plan_command(args) -> int:
    text = _read(_target())
    library_path = _target().parent / "learning_library.md"
    library = _read(library_path) if library_path.is_file() else None
    roads, road_errors = parse_roadmaps(text)
    plan, time_errors = parse_time(text)
    if args.command == "check":
        from lib.learning_library import check_library
        errors = roadmap_check(text)
        for line, reason in errors:
            print(f"line {line}: {reason}")
        library = _target().parent / "learning_library.md"
        library_text = _read(library)
        uses = [step.use for road in roads for step in road.steps] if library.is_file() else ()
        library_errors = check_library(library_text, roadmap_uses=uses)
        for reason in library_errors:
            print(f"library: {reason}")
        for path in (_target(), _target().parent / "learning_library.md"):
            if path.is_file() and path.stat().st_size > 2 * 1024 * 1024:
                print(f"{path.name}: Learning file passes 2 MiB")
        if not errors and not library_errors:
            print("check: no roadmap errors")
        return 0
    for line, reason in road_errors + time_errors:
        print(f"line {line}: {reason}")
    if args.command == "next":
        if args.minutes is not None and args.minutes <= 0:
            return _outcome("refused", "minutes must be positive")
        goals = _goals()
        if goals is None:
            print("Goals are unavailable")
            return 0
        result = next_steps(roads, goals, parse_results(text)[0], args.minutes, library=library)
        for step in result.ready:
            print(f"ready: {step.roadmap}/{step.id} {step.title} | {step.proof}")
            for key, item, day in result.access:
                if key == f"{step.roadmap}/{step.id}":
                    print(f"access ends: {item} {day}")
        for road, step, reason in result.blocked:
            print(f"blocked: {road}/{step}: {reason}")
        for road, stage in result.close:
            print(f"stage can close: {road}/{stage}")
        for warning in result.warnings:
            print(f"warning: {warning}")
        if not result.ready:
            print("ready: none")
        return 0
    if args.command == "cost":
        road = next((road for road in roads if road.id == args.roadmap), None)
        if not road:
            return _outcome("refused", "roadmap not found")
        cost = roadmap_cost(road, plan)
        if cost.error:
            print(f"error: {cost.error}")
            return 0
        for row in cost.running:
            print(f"{row.step}: {row.low}-{row.high} {cost.currency}")
        print(f"core: {cost.core_low}-{cost.core_high} {cost.currency}; all: {cost.total_low}-{cost.total_high} {cost.currency}")
        if cost.limit is not None:
            print(f"limit: {cost.limit} {cost.currency}")
        if cost.incomplete:
            print("total incomplete: " + ", ".join(cost.unknown))
        if road_errors:
            print("total incomplete: unreadable roadmap rows")
        if cost.held:
            print("held optional work: " + ", ".join(cost.held))
        if cost.limit is not None and cost.core_high > cost.limit:
            print("core work alone passes the limit; offer a smaller plan")
        return 0
    if args.command == "week":
        try:
            start, end = date.fromisoformat(args.start), date.fromisoformat(args.end)
            if start > end:
                raise ValueError
        except ValueError:
            return _outcome("refused", "week needs valid dates with --from before --to")
        goals = _goals()
        if goals is None:
            print("Goals are unavailable")
            return 0
        week = plan_week(roads, plan, goals, start, end, busy=args.busy, results=parse_results(text)[0], library=library)
        print(f"time zone used: {week.zone}; Work time not visible; tentative")
        for block in week.blocks:
            road = next((road for road in roads if road.id == block.roadmap), None)
            step = next((step for step in road.steps if step.id == block.step), None) if road else None
            finish = f" | {step.title} | {step.proof}" if step else ""
            print(f"{block.start.isoformat()} to {block.end.isoformat()}: {block.roadmap}/{block.step}{finish}")
        for conflict in week.conflicts:
            print(f"conflict: {conflict}")
        print(f"short core: {_hours(week.core_short)}; short all: {_hours(week.total_short)}")
        for row in week.not_placed:
            print(f"not placed: {row.roadmap}/{row.step}: {row.reason}")
        for road, step, reason in week.not_counted:
            print(f"not counted: {road}/{step}: {reason}")
        return 0
    return 2


def _result_changes(old: str, new: str):
    return result_changes(old, new)


def _new_progress(old: str, new: str) -> date | None:
    added, _, _, _ = _result_changes(old, new)
    return progress_date(added)


def _progress_output(old: str, new: str) -> str:
    added, changed, removed, rows = _result_changes(old, new)
    if any((row.word == "disputed") != (previous.word == "disputed") or
           (row.date != previous.date and re.search(r"\bcorrected\b", row.note, re.I))
           for previous, row in changed):
        standing = max((row.date for row in rows if row.date is not None and row.word != "disputed"), default=None)
        return f"progress: recompute from the newest result that still stands: {standing or 'none'}"
    newer = [row for previous, row in changed if row.date and previous.date and row.date > previous.date
             and (row.word != previous.word or row.note != previous.note)
             and not re.search(r"\bcorrected\b", row.note, re.I) and row.word != "disputed"]
    progress = progress_date([*added, *newer])
    if progress:
        return f"progress: {progress}"
    if changed or removed:
        return "progress: none (an existing result changed; it is not new progress)"
    return "progress: none"


def _outcome(word: str, reason: str) -> int:
    print(f"{word}: {reason}")
    return {"saved": 0, "unchanged": 0, "refused": 2, "uncertain": 3}[word]


def edit(edits: str) -> int:
    path = _target()
    try:
        if _pending():
            return _outcome("refused", "finish or restart `brief` first")
        local = Path(os.environ.get("ARTHA_LOCAL_DIR", str(Path.home() / ".artha-local")))
        require_active_installation(path, local)
        identity = hashlib.sha256(str(path.resolve()).encode()).hexdigest()
        with installation_fence(local), session_lock(local / "writer-locks" / f"learning-{identity}.lock"):
            if _pending():
                return _outcome("refused", "finish or restart `brief` first")
            if not path.is_file():
                return _outcome("refused", "Learning State File is missing")
            current, token = state_writer.read_versioned(path)
            edits = _undamaged(edits.encode("utf-8"), edit=True)
            try:
                proposed = apply_edits(current, edits)
            except ValueError:
                proposed = retry_heading_edits(current, edits)
                if proposed is None:
                    raise
            if proposed == current:
                return _outcome("unchanged", "nothing to save")
            proposed = drop_repeated_results(current, proposed)
            errors = check_learning_change(current, proposed)
            errors = [error for error in errors if not re.fullmatch(r"line \d+: Next free number in S\d+ is S\d+\.\d+", error)]
            if errors:
                return _outcome("refused", "; ".join(errors))
            if proposed == current:
                return _outcome("unchanged", "nothing to save")
            for line, reason in roadmap_check(current):
                print(f"existing line {line}: {reason}")
            proposed = with_updated_date(proposed, date.today())
            if proposed == current:
                return _outcome("unchanged", "nothing to save")
            result = state_writer.write(path, proposed, domain="learning", source="learning_records",
                                        expected_token=token, snapshot=path.resolve().is_relative_to(Path(__file__).resolve().parents[1]),
                                        pii_check=False, **state_writer.managed_write_args("learning_records"))
            if result.uncertain:
                return _outcome("uncertain", "save could not be confirmed; read the file before retrying")
            if not result.success:
                return _outcome("refused", "; ".join(result.middleware_log[-2:]) or "Learning write refused")
            outcome = _outcome("saved", "Learning updated")
            print(_progress_output(current, proposed))
            for guidance in edit_guidance(current, proposed):
                print(guidance)
            return outcome
    except state_writer.StateWriteConflict as exc:
        reason = str(exc)
        if "Catch-up" in reason or "handoff" in reason.casefold():
            reason = "finish or restart `brief` first"
        return _outcome("refused", reason)
    except (ValueError, UnicodeError) as exc:
        return _outcome("refused", str(exc))
    except (SessionBusy, OSError) as exc:
        return _outcome("uncertain", f"Learning write could not be confirmed: {exc}; read the file before retrying")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)
    editor = sub.add_parser("edit", help="Change exact lines in state/learning.md")
    editor.add_argument("--input", type=Path)
    next_cmd = sub.add_parser("next")
    next_cmd.add_argument("--minutes", type=int)
    week = sub.add_parser("week")
    week.add_argument("--from", dest="start", required=True)
    week.add_argument("--to", dest="end", required=True)
    week.add_argument("--busy", action="append", default=[])
    cost = sub.add_parser("cost")
    cost.add_argument("roadmap")
    sub.add_parser("check")
    from lib.learning_library import add_commands
    add_commands(sub)
    args = parser.parse_args(argv)
    if args.command != "edit" and not hasattr(args, "func"):
        return _plan_command(args)
    if args.command != "edit":
        return args.func(args)
    try:
        if args.input is None:
            data = sys.stdin.buffer.read() if hasattr(sys.stdin, "buffer") else sys.stdin.read().encode("utf-8")
        else:
            data = args.input.read_bytes()
        return edit(data.decode("utf-8-sig"))
    except (OSError, UnicodeError) as exc:
        return _outcome("refused", str(exc))


if __name__ == "__main__":
    sys.exit(main())
