#!/usr/bin/env python3
"""
scripts/goals_writer.py — Deterministic YAML writer for goals state files.

Mutates ONLY the `goals` YAML frontmatter block in state/goals.md (or any
`--file` target). The Markdown body is never touched.

Writes hold a platform-local process lock, validate the expected input and durably
publish through write_state_atomic().

Usage:
  # Update a field on an existing goal
  python3 scripts/goals_writer.py --update G-002 --next-action "Schedule the next review"
  python3 scripts/goals_writer.py --update G-002 --metric-current 12
  python3 scripts/goals_writer.py --update G-003 --status parked \
      --parked-reason "Schedule too busy" --parked-since 2030-01-01

  # Create a new goal
  python3 scripts/goals_writer.py --create --id G-005 --title "Save for a long-term goal" \
      --type outcome --category finance --target-date 2030-06-01

  # Target work goals file
  python3 scripts/goals_writer.py --file state/work/work-goals.md --update G-W-001 \
      --status done

Exit codes:
  0 — success
  1 — goal ID not found (--update only)
  2 — validation error / missing required arg
  3 — write failure

"""
from __future__ import annotations

import argparse
import functools
import hashlib
import json
import re
import os
import sys
import tempfile
from datetime import date
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
if hasattr(sys.stderr, "reconfigure"):
    sys.stderr.reconfigure(encoding="utf-8", errors="replace")

import yaml

_SCRIPTS_DIR = Path(__file__).resolve().parent
_ARTHA_DIR = _SCRIPTS_DIR.parent
_DEFAULT_GOALS_FILE = _ARTHA_DIR / "state" / "goals.md"


def _read_text(path: Path) -> str:
    with path.open(encoding="utf-8", newline="") as handle:
        return handle.read()


def _roadmap_guidance(goals_file: Path, goal_id: str, status: str) -> None:
    from lib.learning_records import parse_roadmaps
    path = goals_file.parent / "learning.md" if goals_file.name == "goals.md" else _ARTHA_DIR / "state" / "learning.md"
    if not path.is_file():
        return
    roads, _ = parse_roadmaps(_read_text(path))
    target = "paused" if status == "parked" else "dropped"
    for road in roads:
        if road.status != target and any(stage.goal_id == goal_id for stage in road.stages):
            print(f"Roadmap {road.id} uses this Goal: set its status to {target} now, unless only the stage was named.")


def _serialized(operation):
    @functools.wraps(operation)
    def write(goals_file, *args, **kwargs):
        from catchup_core.session_lock import SessionBusy, installation_fence, require_active_installation, session_lock
        identity = hashlib.sha256(str(Path(goals_file).resolve()).encode()).hexdigest()
        local = Path(os.environ.get("ARTHA_LOCAL_DIR", str(Path.home() / ".artha-local")))
        completed = False
        try:
            require_active_installation(Path(goals_file), local)
            with (
                installation_fence(local),
                session_lock(local / "writer-locks" / f"goals-{identity}.lock"),
            ):
                import handoff
                if message := handoff.open_run_message():
                    raise ValueError(message)
                result = operation(Path(goals_file), *args, **kwargs)
                completed = result == 0
                return result
        except ValueError as exc:
            reason = str(exc)
            if "handoff" in reason.casefold() and "nothing was written" not in reason:
                reason += "; nothing was written"
            print(f"error: {reason}", file=sys.stderr)
            return 2
        except (SessionBusy, OSError) as exc:
            if completed:
                print(f"after saved: {exc}")
                return 0
            if isinstance(exc, SessionBusy):
                print(f"refused: {exc}; nothing was written", file=sys.stderr)
                return 2
            print(f"error: Goal write could not be confirmed: {exc}; inspect and retry", file=sys.stderr)
            return 3
    return write


def _date_guard(category: Any, target: Any, seen: Any, *, changed: bool = True) -> str | None:
    if str(category or "").casefold() != "learning" or target is None:
        return None
    try:
        day = _date(target)
    except ValueError:
        return None
    if day is None or not changed and seen is None:
        return None
    if seen is not None and str(seen) == str(day):
        return None
    return (f"Not saved. Did the owner see the exact date {day} in your last answer, or say it themselves? "
            f"If yes, repeat with --owner-saw-date {day}. "
            "If not, do not repeat: show them this exact date and wait for their answer.")


def write_state_atomic(path: Path, content: str, *, expected_content: str | None = None) -> None:
    """Atomic write: tmp → validate → os.replace."""
    from lib.state_writer import (
        StateWriteConflict,
        create_if_absent_token,
        managed_write_args,
        read_versioned,
        write,
    )

    target = Path(path)
    _split_frontmatter(content)
    if target.exists():
        observed_content, expected_token = read_versioned(target)
        if expected_content is not None and observed_content != expected_content:
            raise ValueError("Goal file changed since it was read; retry from the new version")
    elif expected_content is not None:
        raise ValueError("Goal file changed since it was read; retry from the new version")
    else:
        expected_token = create_if_absent_token(target)
    try:
        result = write(
            target,
            content,
            domain="goals",
            source="goals_writer",
            expected_token=expected_token,
            snapshot=target.resolve().is_relative_to(_ARTHA_DIR),
            pii_check=False,
            **managed_write_args("goals_writer"),
        )
    except StateWriteConflict as exc:
        reason = str(exc)
        if "handoff" in reason.casefold() or "Catch-up" in reason or "pending" in reason.casefold():
            import handoff
            try:
                message = handoff.open_run_message()
            except (OSError, ValueError):
                message = None
            raise ValueError(message or reason) from exc
        raise ValueError(f"Goal file changed since it was read; retry from the new version: {reason}") from exc
    if result.uncertain:
        raise OSError(f"uncertain: {'; '.join(result.middleware_log[-2:]) or 'Goal State File write could not be confirmed'}")
    if not result.success:
        raise ValueError("; ".join(result.middleware_log[-2:]) or "Goal State File write was refused")

_VALID_STATUSES = {"active", "parked", "done", "dropped"}
_VALID_TYPES = {"outcome", "habit", "milestone"}
_LEARNING_TARGET_REASON = "a learning Goal needs a target date the owner has seen; do not choose one yourself: propose it and wait"


# ---------------------------------------------------------------------------
# YAML frontmatter helpers
# ---------------------------------------------------------------------------

def _split_frontmatter(content: str) -> tuple[dict, str]:
    """Split `---\n...\n---\n[body]` into (frontmatter_dict, body_str).

    Returns ({}, content) when there is no frontmatter.  Frontmatter that is present but unreadable raises
    ``ValueError``: treating it as an empty Goal list would let the next write overwrite the user's Goals.
    """
    if not content.startswith("---"):
        return {}, content
    match = re.match(r"\A---\r?\n(.*?)^---[ \t]*(?:\r?\n|\Z)", content, re.MULTILINE | re.DOTALL)
    if match is None:
        raise ValueError("frontmatter is not closed")
    body = content[match.end():]
    try:
        fm = yaml.safe_load(match[1]) or {}
    except yaml.YAMLError as exc:
        raise ValueError("frontmatter is not valid YAML") from exc
    if not isinstance(fm, dict):
        raise ValueError("frontmatter is not a mapping")
    for key in ("goals", "sprints"):
        if key in fm and fm[key] is None:
            fm[key] = []
        rows = fm.get(key, [])
        if not isinstance(rows, list) or any(not isinstance(row, dict) for row in rows):
            raise ValueError(f"{key} must be a list of records")
        identities = [row.get("id") for row in rows]
        if key == "sprints":
            identities = [i for i in identities if i is not None]
        if any(not isinstance(i, str) or not i.strip() for i in identities) or len(set(identities)) != len(identities):
            raise ValueError(f"{key} has missing or duplicate identities")
    return fm, body


_METRIC_KEYS = {"kind", "domain", "predicate", "subject", "sources", "target", "baseline", "unit", "comparison",
                "period_days", "freshness_hours"}


def _checked_definition(definition: Any, goal_id: str, owner: Any, title: str) -> dict:
    """A source-backed metric definition, validated by the same code that will later evaluate it."""
    if not isinstance(definition, dict) or set(definition) - _METRIC_KEYS:
        raise ValueError("metric definition has unknown or missing fields")
    from catchup_core.goal_metrics import validate_definition  # noqa: PLC0415
    try:
        validate_definition({"id": goal_id, "owner": owner, "title": title, "metric": definition})
    except (ValueError, KeyError, TypeError) as exc:
        raise ValueError(f"metric definition is invalid: {exc}") from exc
    return dict(definition)


def _owner(fields: dict[str, Any]) -> str | None:
    """An explicit owner must be a non-empty string; absent means 'leave as is'."""
    if "owner" not in fields:
        return None
    owner = fields["owner"]
    if not isinstance(owner, str) or not owner.strip():
        raise ValueError("owner must be a non-empty name")
    return owner.strip()


def _assemble(fm: dict, body: str) -> str:
    """Reconstruct the file from frontmatter dict + body string."""
    fm_text = yaml.dump(fm, default_flow_style=False, allow_unicode=True, sort_keys=False)
    return f"---\n{fm_text}---\n{body}"


def _date(value: Any) -> date | None:
    if value is None or value == "":
        return None
    if type(value) is date:
        return value
    if isinstance(value, str) and re.fullmatch(r"\d{4}-\d{2}-\d{2}", value):
        return date.fromisoformat(value)
    raise ValueError("invalid date")


def _records(text: str) -> dict:
    fm, _ = _split_frontmatter(text)
    return fm


def _identity(value: Any) -> str | None:
    return str(value) if isinstance(value, (str, int)) and str(value) else None


def _sprint_ref(sprint: dict) -> Any:
    return sprint.get("goal_ref", sprint.get("linked_goal"))


def _sprint_end(sprint: dict) -> Any:
    return sprint.get("end", sprint.get("sprint_end"))


def _same_sprint(old: dict, new: dict) -> bool:
    if old.get("id") is not None or new.get("id") is not None:
        return old.get("id") == new.get("id")
    if old == new:
        return True
    return all(old.get(key) == new.get(key) for key in ("goal_ref", "linked_goal", "start", "end",
                                                        "sprint_start", "sprint_end", "target")) and any(
        old.get(key) is not None for key in ("goal_ref", "linked_goal", "start", "end", "sprint_start",
                                             "sprint_end", "target"))


def _same_date(old: Any, new: Any) -> bool:
    if old == new:
        return True
    try:
        return _date(old) == _date(new)
    except ValueError:
        return False


def _same_number(old: Any, new: Any) -> bool:
    if old == new:
        return True
    try:
        return Decimal(str(old)) == Decimal(str(new))
    except InvalidOperation:
        return False


def _same_creation(goal: dict, fields: dict) -> bool:
    for key, value in fields.items():
        if key in {"id", "status", "created"}:
            continue
        if key.startswith("metric_") and key != "metric_definition":
            metric = goal.get("metric") or {}
            field = key.removeprefix("metric_")
            if field in {"current", "target", "baseline"}:
                if not _same_number(metric.get(field), value):
                    return False
            elif metric.get(field) != value:
                return False
        elif key in {"target_date", "next_action_date", "review_date"}:
            if not _same_date(goal.get(key), value):
                return False
        elif key == "competes_with":
            if goal.get(key) != [part.strip() for part in str(value).split(",") if part.strip()]:
                return False
        elif key == "metric_definition":
            if goal.get("metric") != value:
                return False
        elif goal.get(key) != value:
            return False
    return True


def _title_guidance(goal_id: str) -> None:
    print("This title and any Open Item reach the home view: no employer, role, interview or job search. "
          f"An Open Item for this Goal needs {goal_id} in its description."
          " Save it with your file editing tool, not with Python, then read it back.")


def _status_guidance(goals_file: Path, goal_id: str, status: str) -> None:
    try:
        from lib.catchup_digest import _CLOSED
        from planning_signals import _parse_open_item_blocks

        content = (goals_file.parent / "open_items.md").read_text(encoding="utf-8")
        if any(line.startswith("- id:") and not re.fullmatch(r"- id:\s*OI-\d+\s*", line)
               for line in content.splitlines()):
            raise ValueError("Open Item identity is unreadable")
        content = re.sub(r"(?m)^([ \t]+[A-Za-z0-9_]+:[ \t]*)(?=\r?$)", r'\1""', content)
        items = _parse_open_item_blocks(content)
    except Exception:
        print("Open Items could not be read: check them yourself")
        return
    if status == "parked":
        return
    identifier = re.compile(rf"(?<!\w){re.escape(goal_id)}(?!\w)")
    for item in items:
        if str(item.get("status", "open")).lower() in _CLOSED:
            continue
        if not identifier.search(str(item.get("description") or "")):
            continue
        item_id = item["id"]
        source = item.get("source_ref")
        if source is not None and source is not False and str(source).strip().lower() not in {"", "null", "~"}:
            print(f"Open Item {item_id} came from a Connector: leave it open and name it")
        elif status == "dropped":
            print(f"Open Item {item_id} is this Goal's own step: set status: closed, closed_date: {date.today()}, "
                  'closed_notes: "Dropped"')
        else:
            print(f"Open Item {item_id} is this Goal's own step: set status: done if it asked for the same thing")


def check_goals_change(old: str, new: str, *, catchup: bool = False) -> list[str]:
    """Refuse losses and faults touched by this save, not older faults elsewhere."""
    try:
        before, after = _records(old), _records(new)
    except ValueError as exc:
        return [f"goals: {exc}"]
    old_goals = {_identity(g.get("id")): g for g in before.get("goals", [])}
    new_goals = {_identity(g.get("id")): g for g in after.get("goals", [])}
    errors = [f"Goal {key} disappeared" for key in old_goals if key is not None and key not in new_goals]
    for key, goal in new_goals.items():
        previous = old_goals.get(key)
        if previous == goal:
            continue
        if previous is None and "status" not in goal:
            errors.append(f"Goal {key}: invalid status")
        if previous is not None and "status" in previous and "status" not in goal:
            errors.append(f"Goal {key}: lost status")
        if "status" in goal and goal.get("status") != (previous or {}).get("status"):
            if goal["status"] not in _VALID_STATUSES:
                errors.append(f"Goal {key}: invalid status")
        needs_learning_target = False
        if goal.get("category") == "learning" and (previous is None or previous.get("category") != "learning"):
            try:
                if _date(goal.get("target_date")) is None:
                    raise ValueError
            except ValueError:
                errors.append(_LEARNING_TARGET_REASON)
                needs_learning_target = True
        for field in ("created", "target_date", "last_progress", "next_action_date", "review_date", "parked_since",
                      "completed_date"):
            if field == "target_date" and needs_learning_target:
                continue
            value = goal.get(field)
            if previous is not None and _same_date(previous.get(field), value):
                continue
            try:
                _date(value)
            except ValueError:
                errors.append(f"Goal {key}: invalid date in {field}")
        if catchup and previous is not None:
            metric = goal.get("metric")
            old_metric = previous.get("metric")
            if (isinstance(metric, dict) and metric.get("kind") in {"outcome", "habit"}
                    or isinstance(old_metric, dict) and old_metric.get("kind") in {"outcome", "habit"}):
                metric = metric if isinstance(metric, dict) else {}
                old_metric = old_metric if isinstance(old_metric, dict) else {}
                for field in ("current", "target", "baseline"):
                    if not _same_number(metric.get(field), old_metric.get(field)):
                        errors.append(f"Goal {key}: source-backed {field} cannot change in Catch-up")
    old_sprints = before.get("sprints") or []
    new_sprints = after.get("sprints") or []
    for previous in old_sprints:
        if previous.get("status") == "active" and not any(_same_sprint(previous, sprint) for sprint in new_sprints):
            errors.append(f"active Sprint {previous.get('id') or 'without id'} disappeared")
    for sprint in new_sprints:
        key = _identity(sprint.get("id"))
        previous = next((old for old in old_sprints if _same_sprint(old, sprint)), None)
        status = sprint.get("status")
        if status in (None, "") and previous is not None:
            status = previous.get("status")
        if previous != sprint:
            if "status" in sprint and sprint.get("status") != (previous or {}).get("status"):
                if status not in {"active", "complete", "paused", "closed"}:
                    errors.append(f"Sprint {key}: invalid status")
            for field in ("start", "end", "sprint_start", "sprint_end"):
                if field not in sprint or previous is not None and _same_date(previous.get(field), sprint[field]):
                    continue
                try:
                    _date(sprint[field])
                except ValueError:
                    errors.append(f"Sprint {key}: invalid date in {field}")
        if status != "active":
            continue
        goal = new_goals.get(_identity(_sprint_ref(sprint)))
        prior_goal = old_goals.get(_identity(_sprint_ref(previous))) if previous else None
        if goal is None and _sprint_ref(sprint):
            goal = next((g for g in new_goals.values() if g.get("title") == _sprint_ref(sprint)), None)
        if prior_goal is None and previous and _sprint_ref(previous):
            prior_goal = next((g for g in old_goals.values() if g.get("title") == _sprint_ref(previous)), None)
        if goal is None and prior_goal is not None:
            goal = new_goals.get(_identity(prior_goal.get("id")))
        changed = (previous is None or (goal or {}).get("status") != (prior_goal or {}).get("status")
                   or not _same_date((goal or {}).get("target_date"), (prior_goal or {}).get("target_date"))
                   or _sprint_ref(sprint) != _sprint_ref(previous)
                   or sprint.get("status") != previous.get("status")
                   or not _same_date(_sprint_end(previous), _sprint_end(sprint)))
        if not changed:
            continue
        if goal is None or goal.get("status") != "active":
            errors.append(f"active Sprint {key} needs an active Goal: ask the owner whether to close it, then save both with --close-sprint")
        if goal is not None:
            try:
                end, target = _date(_sprint_end(sprint)), _date(goal.get("target_date"))
                if end is not None and target is not None and end > target:
                    errors.append(f"Sprint {key} ends after Goal {goal.get('id')} target date: ask the owner whether to close it, then save both with --close-sprint")
            except ValueError:
                if previous is None or not _same_date(_sprint_end(previous), _sprint_end(sprint)):
                    errors.append(f"Sprint {key}: invalid date")
    return errors


# ---------------------------------------------------------------------------
# Public operations
# ---------------------------------------------------------------------------

def _competes_with(value: Any, goal_id: str, goals: list[dict]) -> list[str]:
    """Goals this Goal competes with, as the user authored them; each must be another existing Goal."""
    if not isinstance(value, str):
        raise ValueError("competes_with must be a comma-separated list of Goal ids")
    if not value.strip():
        return []
    ids = [part.strip() for part in value.split(",")]
    known = {g.get("id") for g in goals}
    if any(not part or part == goal_id or part not in known for part in ids) or len(set(ids)) != len(ids):
        raise ValueError("competes_with must name other existing Goals, each once")
    return ids


def _tolerance(value: Any) -> str:
    """A Sprint tolerance is an authored share between 0 and 1, kept as the exact text the user wrote."""
    from decimal import Decimal, InvalidOperation  # noqa: PLC0415
    try:
        number = Decimal(str(value))
    except InvalidOperation:
        raise ValueError("tolerance must be a number between 0 and 1") from None
    if isinstance(value, bool) or not number.is_finite() or not 0 <= number <= 1:
        raise ValueError("tolerance must be a number between 0 and 1")
    return str(value)


@_serialized
def update_goal(goals_file: Path, goal_id: str, fields: dict[str, Any]) -> int:
    """Update mutable fields on an existing goal. Returns exit code."""
    fields = dict(fields)
    content = _read_text(goals_file)
    try:
        fm, body = _split_frontmatter(content)
    except ValueError as exc:
        print(f"error: {goals_file} not changed: {exc}", file=sys.stderr)
        return 2
    goals: list[dict] = fm.get("goals", [])

    idx = next((i for i, g in enumerate(goals) if g.get("id") == goal_id), None)
    if idx is None:
        print(f"error: goal {goal_id!r} not found in {goals_file}", file=sys.stderr)
        return 1

    goal = goals[idx]
    old_title = goal.get("title")
    seen = fields.pop("owner_saw_date", None)
    if seen is not None and "target_date" not in fields:
        print("error: --owner-saw-date requires --target-date", file=sys.stderr)
        return 2
    if "target_date" in fields:
        refusal = _date_guard(goal.get("category"), fields["target_date"], seen,
                              changed=not _same_date(goal.get("target_date"), fields["target_date"]))
        if refusal:
            print(refusal, file=sys.stderr)
            return 2

    try:
        owner = _owner(fields)
        definition = (_checked_definition(fields["metric_definition"], goal_id, owner or goal.get("owner"),
                                          str(goal.get("title", ""))) if "metric_definition" in fields else None)
    except ValueError as exc:
        print(f"error: {goal_id!r} not changed: {exc}", file=sys.stderr)
        return 2
    if owner is not None:
        goal["owner"] = owner
    if definition is not None:
        goal["metric"] = definition
    if "competes_with" in fields:
        try:
            links = _competes_with(fields["competes_with"], goal_id, goals)
        except ValueError as exc:
            print(f"error: {goal_id!r} not changed: {exc}", file=sys.stderr)
            return 2
        if links:
            goal["competes_with"] = links
        else:
            goal.pop("competes_with", None)

    if isinstance(goal.get("metric"), dict) and goal["metric"].get("kind") in {"outcome", "habit"}:
        if any(k in fields for k in ("metric_current", "metric_baseline", "metric_target")):
            raise ValueError("Source-backed observations use dated capture; change baselines through metric-definition")

    if "title" in fields:
        if not isinstance(fields["title"], str) or not fields["title"].strip():
            raise ValueError("title must be non-empty")
        goal["title"] = fields["title"]
        for sprint in fm.get("sprints") or []:
            if sprint.get("linked_goal") == old_title:
                sprint["linked_goal"] = goal["title"]

    # Apply field updates
    if "status" in fields:
        status = fields["status"]
        if status not in _VALID_STATUSES:
            print(f"error: invalid status {status!r} — must be one of {_VALID_STATUSES}", file=sys.stderr)
            return 2
        goal["status"] = status
        # Auto-clear parked fields if reactivating
        if status != "parked":
            goal.pop("parked_reason", None)
            goal.pop("parked_since", None)
        elif "parked_since" not in fields:
            # Auto-set parked_since when parking a goal
            from datetime import date as _date
            goal["parked_since"] = str(_date.today())

    if "next_action" in fields:
        goal["next_action"] = fields["next_action"] or None

    if "next_action_date" in fields:
        goal["next_action_date"] = fields["next_action_date"] or None

    if "parked_reason" in fields:
        goal["parked_reason"] = fields["parked_reason"]

    if "parked_since" in fields:
        goal["parked_since"] = fields["parked_since"]

    if "last_progress" in fields:
        goal["last_progress"] = fields["last_progress"]

    if "metric_current" in fields:
        metric = goal.setdefault("metric", {})
        try:
            current = float(fields["metric_current"])
        except (ValueError, TypeError):
            print(f"error: metric-current must be numeric", file=sys.stderr)
            return 2
        if (goal.get("status") != "done" and not _same_number(metric.get("current"), current)
                and "last_progress" not in fields):
            goal["last_progress"] = str(date.today())
        metric["current"] = current

    if "metric_target" in fields:
        metric = goal.setdefault("metric", {})
        try:
            metric["target"] = float(fields["metric_target"])
        except (ValueError, TypeError):
            print("error: metric-target must be numeric", file=sys.stderr)
            return 2

    if "metric_baseline" in fields:
        metric = goal.setdefault("metric", {})
        try:
            metric["baseline"] = float(fields["metric_baseline"])
        except (ValueError, TypeError):
            print("error: metric-baseline must be numeric", file=sys.stderr)
            return 2

    if "review_date" in fields:
        goal["review_date"] = fields["review_date"]

    if "target_date" in fields:
        goal["target_date"] = fields["target_date"]

    if fields.get("close_sprint"):
        for sprint in fm.get("sprints") or []:
            ref = _sprint_ref(sprint)
            if sprint.get("status") == "active" and (ref == goal_id or ref in (old_title, goal.get("title"))):
                sprint["status"] = "complete"
        if isinstance(goal.get("sprint"), dict) and goal["sprint"].get("status") == "active":
            goal["sprint"]["status"] = "complete"

    fm["goals"][idx] = goal
    fm["last_updated"] = str(date.today())
    proposed = _assemble(fm, body)
    if "\r\n" in content and content.count("\r\n") == content.count("\n"):
        proposed = proposed.replace("\r\n", "\n").replace("\n", "\r\n")
    errors = check_goals_change(content, proposed)
    if errors:
        raise ValueError("; ".join(errors))
    write_state_atomic(goals_file, proposed, expected_content=content)
    print(f"updated {goal_id}: {list(fields.keys())}")
    try:
        if fields.get("status") in {"dropped", "done", "parked"}:
            _status_guidance(goals_file, goal_id, fields["status"])
            if fields["status"] in {"parked", "dropped"}:
                _roadmap_guidance(goals_file, goal_id, fields["status"])
        if "title" in fields and str(goal.get("category") or "").casefold() == "learning":
            _title_guidance(goal_id)
    except (OSError, ValueError) as exc:
        print(f"after saved: {exc}")
    return 0


@_serialized
def add_sprint(goals_file: Path, fields: dict[str, Any]) -> int:
    """Append a sprint block to goals.md under the top-level `sprints:` key.

    Validates:
    - goal_ref exists and is not parked
    - no active sprint already exists for that goal
    - goal.target_date >= sprint.end (sprint must finish before goal deadline)
    - sprint id is unique

    Returns exit code (0 = success, 1 = goal not found, 2 = validation error, 3 = write failure).
    """
    required = {"id", "goal_ref", "start", "end", "target"}
    missing = required - fields.keys()
    if missing:
        print(f"error: missing required fields: {missing}", file=sys.stderr)
        return 2

    content = _read_text(goals_file)
    try:
        fm, body = _split_frontmatter(content)
    except ValueError as exc:
        print(f"error: {goals_file} not changed: {exc}", file=sys.stderr)
        return 2
    goals: list[dict] = fm.get("goals", [])

    # Validate goal_ref exists
    goal_ref = fields["goal_ref"]
    goal = next((g for g in goals if g.get("id") == goal_ref), None)
    if goal is None:
        print(f"error: goal {goal_ref!r} not found in {goals_file}", file=sys.stderr)
        return 1

    # Parked goals must not get sprints (§4.4 Archetype 5)
    if goal.get("status") == "parked":
        print(f"error: goal {goal_ref!r} is parked — cannot create sprint for a parked goal",
              file=sys.stderr)
        return 2

    # Validate sprint end <= goal target_date
    goal_target = str(goal.get("target_date") or "")
    sprint_end = str(fields["end"])
    if goal_target and sprint_end > goal_target:
        print(
            f"error: sprint end ({sprint_end}) is after goal target_date ({goal_target}) "
            f"— shorten sprint or extend goal deadline",
            file=sys.stderr,
        )
        return 2

    sprints: list[dict] = fm.get("sprints") or []
    fm["sprints"] = sprints

    # Duplicate sprint ID guard
    if any(s.get("id") == fields["id"] for s in sprints):
        print(f"error: sprint {fields['id']!r} already exists", file=sys.stderr)
        return 2

    # Existing active sprint guard for this goal
    active = [s for s in sprints if s.get("goal_ref") == goal_ref and s.get("status") == "active"]
    if active:
        print(
            f"error: goal {goal_ref!r} already has active sprint {active[0]['id']!r} "
            f"— close it before adding a new one",
            file=sys.stderr,
        )
        return 2

    new_sprint: dict[str, Any] = {
        "id": fields["id"],
        "goal_ref": goal_ref,
        "start": fields["start"],
        "end": sprint_end,
        "target": fields["target"],
        "status": "active",
        "check_in_cadence": fields.get("check_in_cadence", "weekly"),
    }
    if fields.get("signal_ref"):
        new_sprint["signal_ref"] = fields["signal_ref"]
    if "tolerance" in fields:
        try:
            new_sprint["tolerance"] = _tolerance(fields["tolerance"])
        except ValueError as exc:
            print(f"error: sprint not added: {exc}", file=sys.stderr)
            return 2

    sprints.append(new_sprint)
    fm["last_updated"] = str(date.today())
    try:
        proposed = _assemble(fm, body)
        errors = check_goals_change(content, proposed)
        if errors:
            raise ValueError("; ".join(errors))
        write_state_atomic(goals_file, proposed, expected_content=content)
    except OSError as exc:
        print(f"error: write failed: {exc}", file=sys.stderr)
        return 3
    print(f"added sprint {fields['id']!r} for goal {goal_ref!r}: {fields['target']!r}")
    return 0


@_serialized
def create_goal(goals_file: Path, fields: dict[str, Any]) -> int:
    """Append a new goal to the goals list. Returns exit code."""
    fields = dict(fields)
    seen = fields.pop("owner_saw_date", None)
    if seen is not None and not fields.get("target_date"):
        print("error: --owner-saw-date requires --target-date", file=sys.stderr)
        return 2
    required = {"id", "title", "type", "category"}
    missing = required - fields.keys()
    if missing:
        print(f"error: missing required fields: {missing}", file=sys.stderr)
        return 2

    gtype = fields["type"]
    if gtype not in _VALID_TYPES:
        print(f"error: invalid type {gtype!r} — must be one of {_VALID_TYPES}", file=sys.stderr)
        return 2
    if fields.get("category") == "learning" and not fields.get("target_date"):
        print(f"error: {_LEARNING_TARGET_REASON}", file=sys.stderr)
        return 2
    if seen is not None:
        refusal = _date_guard(fields.get("category"), fields.get("target_date"), seen)
        if refusal:
            print(refusal, file=sys.stderr)
            return 2

    content = _read_text(goals_file)
    try:
        fm, body = _split_frontmatter(content)
        owner = _owner(fields)
        definition = (_checked_definition(fields["metric_definition"], str(fields["id"]), owner,
                                          str(fields["title"])) if "metric_definition" in fields else None)
    except ValueError as exc:
        print(f"error: {goals_file} not changed: {exc}", file=sys.stderr)
        return 2
    goals: list[dict] = fm.setdefault("goals", [])

    # Prevent duplicate IDs
    existing = next((g for g in goals if g.get("id") == fields["id"]), None)
    if existing is not None:
        if _same_creation(existing, fields):
            print(f"unchanged {fields['id']!r}: goal already exists")
            return 0
        print(f"error: goal {fields['id']!r} already exists", file=sys.stderr)
        return 2
    refusal = _date_guard(fields.get("category"), fields.get("target_date"), seen)
    if refusal:
        print(refusal, file=sys.stderr)
        return 2

    new_goal: dict[str, Any] = {
        "id": fields["id"],
        "title": fields["title"],
        "type": gtype,
        "category": fields["category"],
        "status": "active",
        "next_action": fields.get("next_action"),
        "next_action_date": fields.get("next_action_date"),
        "review_date": fields.get("review_date"),
        "last_progress": None,
        "created": str(date.today()),
        "target_date": fields.get("target_date"),
        "leading_indicators": [],
    }

    if definition is not None and any(k.startswith("metric_") and k != "metric_definition" for k in fields):
        raise ValueError("Do not mix a source definition with manual metric fields")
    if fields.get("metric_target") is not None:
        try:
            new_goal["metric"] = {
                "current": float(fields["metric_current"]) if fields.get("metric_current") is not None else 0.0,
                "target": float(fields["metric_target"]),
                "unit": fields.get("metric_unit") or "",
                "direction": fields.get("metric_direction") or "up",
            }
            if fields.get("metric_baseline") is not None:
                new_goal["metric"]["baseline"] = float(fields["metric_baseline"])
        except (ValueError, TypeError):
            print("error: metric values must be numeric", file=sys.stderr)
            return 2

    if owner is not None:
        new_goal["owner"] = owner
    if definition is not None:
        new_goal["metric"] = definition
    if fields.get("competes_with"):
        try:
            new_goal["competes_with"] = _competes_with(fields["competes_with"], str(fields["id"]), goals)
        except ValueError as exc:
            print(f"error: {goals_file} not changed: {exc}", file=sys.stderr)
            return 2
    goals.append(new_goal)
    fm["last_updated"] = str(date.today())
    proposed = _assemble(fm, body)
    errors = check_goals_change(content, proposed)
    if errors:
        raise ValueError("; ".join(errors))
    write_state_atomic(goals_file, proposed, expected_content=content)
    print(f"created {fields['id']!r}: {fields['title']!r}")
    if str(fields.get("category") or "").casefold() == "learning":
        try:
            _title_guidance(str(fields["id"]))
            print(f"If this Goal starts a roadmap stage, save the roadmap now with learning_records.py edit and put {fields['id']} on its stage line.")
        except (OSError, ValueError) as exc:
            print(f"after saved: {exc}")
    return 0


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------

def main() -> int:
    parser = argparse.ArgumentParser(
        description="Artha Goals Writer — deterministic YAML mutations on goals state files",
    )
    parser.add_argument("--file", default=str(_DEFAULT_GOALS_FILE),
                        help="Path to goals state file (default: state/goals.md)")

    sub = parser.add_subparsers(dest="command")

    # -- update sub-command --
    upd = sub.add_parser("--update", help="Update fields on an existing goal")
    upd.add_argument("goal_id", metavar="GOAL_ID")
    upd.add_argument("--owner")
    upd.add_argument("--metric-definition", dest="metric_definition", type=json.loads)
    upd.add_argument("--title")
    upd.add_argument("--owner-saw-date", dest="owner_saw_date", help=argparse.SUPPRESS)
    upd.add_argument("--status", choices=list(_VALID_STATUSES))
    upd.add_argument("--next-action", dest="next_action")
    upd.add_argument("--next-action-date", dest="next_action_date")
    upd.add_argument("--parked-reason", dest="parked_reason")
    upd.add_argument("--parked-since", dest="parked_since")
    upd.add_argument("--last-progress", dest="last_progress")
    upd.add_argument("--metric-current", dest="metric_current")
    upd.add_argument("--metric-target", dest="metric_target")
    upd.add_argument("--metric-baseline", dest="metric_baseline")
    upd.add_argument("--close-sprint", dest="close_sprint", action="store_true")
    upd.add_argument("--review-date", dest="review_date")
    upd.add_argument("--target-date", dest="target_date")
    upd.add_argument("--competes-with", dest="competes_with")

    # -- create sub-command --
    crt = sub.add_parser("--create", help="Create a new goal")
    crt.add_argument("--owner")
    crt.add_argument("--metric-definition", dest="metric_definition", type=json.loads)
    crt.add_argument("--id", required=True)
    crt.add_argument("--title", required=True)
    crt.add_argument("--type", dest="type", required=True, choices=list(_VALID_TYPES))
    crt.add_argument("--category", required=True)
    crt.add_argument("--target-date", dest="target_date")
    crt.add_argument("--owner-saw-date", dest="owner_saw_date", help=argparse.SUPPRESS)
    crt.add_argument("--next-action", dest="next_action")
    crt.add_argument("--next-action-date", dest="next_action_date")
    crt.add_argument("--review-date", dest="review_date")
    crt.add_argument("--metric-target", dest="metric_target")
    crt.add_argument("--metric-current", dest="metric_current")
    crt.add_argument("--metric-baseline", dest="metric_baseline")
    crt.add_argument("--metric-unit", dest="metric_unit")
    crt.add_argument("--metric-direction", dest="metric_direction", choices=["up", "down"])
    crt.add_argument("--competes-with", dest="competes_with")

    # argparse doesn't handle `--update G-002` as a subcommand naturally
    # Reparse manually to handle the `--update ID` pattern from the spec
    argv = sys.argv[1:]
    goals_file = Path(_DEFAULT_GOALS_FILE)

    # Extract --file first
    if "--file" in argv:
        fi = argv.index("--file")
        if fi + 1 >= len(argv):
            parser.error("--file requires a path")
        goals_file = Path(argv[fi + 1])
        argv = argv[:fi] + argv[fi + 2:]

    if not argv:
        parser.print_help()
        return 2

    if argv[0] in {"--help", "-h"} or len(argv) > 1 and argv[0] in {"--update", "--create"} and argv[1] in {"--help", "-h"}:
        (upd if argv[0] == "--update" else crt if argv[0] == "--create" else parser).print_help()
        return 0 if argv[0] in {"--update", "--create"} else 2
    if argv[0] == "--update" and any(value in {"--help", "-h"} for value in argv[2:]):
        upd.print_help()
        return 0

    if argv[0] == "--update" and len(argv) >= 2:
        goal_id = argv[1]
        # Parse remaining flags
        rem = argparse.ArgumentParser(add_help=False)
        rem.add_argument("--owner")
        rem.add_argument("--metric-definition", dest="metric_definition", type=json.loads)
        rem.add_argument("--title")
        rem.add_argument("--owner-saw-date", dest="owner_saw_date", help=argparse.SUPPRESS)
        rem.add_argument("--status")
        rem.add_argument("--next-action", dest="next_action")
        rem.add_argument("--next-action-date", dest="next_action_date")
        rem.add_argument("--parked-reason", dest="parked_reason")
        rem.add_argument("--parked-since", dest="parked_since")
        rem.add_argument("--last-progress", dest="last_progress")
        rem.add_argument("--metric-current", dest="metric_current")
        rem.add_argument("--metric-target", dest="metric_target")
        rem.add_argument("--metric-baseline", dest="metric_baseline")
        rem.add_argument("--close-sprint", dest="close_sprint", action="store_true", default=None)
        rem.add_argument("--review-date", dest="review_date")
        rem.add_argument("--target-date", dest="target_date")
        rem.add_argument("--competes-with", dest="competes_with")
        ns = rem.parse_args(argv[2:])
        fields = {k: v for k, v in vars(ns).items() if v is not None}
        if not fields:
            print("error: --update requires at least one field to change", file=sys.stderr)
            return 2
        return update_goal(goals_file, goal_id, fields)

    elif argv[0] == "--create":
        rem = argparse.ArgumentParser(add_help=False)
        rem.add_argument("--owner")
        rem.add_argument("--metric-definition", dest="metric_definition", type=json.loads)
        rem.add_argument("--id", required=True)
        rem.add_argument("--title", required=True)
        rem.add_argument("--type", dest="type", required=True)
        rem.add_argument("--category", required=True)
        rem.add_argument("--target-date", dest="target_date")
        rem.add_argument("--owner-saw-date", dest="owner_saw_date", help=argparse.SUPPRESS)
        rem.add_argument("--next-action", dest="next_action")
        rem.add_argument("--next-action-date", dest="next_action_date")
        rem.add_argument("--review-date", dest="review_date")
        rem.add_argument("--metric-target", dest="metric_target")
        rem.add_argument("--metric-current", dest="metric_current")
        rem.add_argument("--metric-baseline", dest="metric_baseline")
        rem.add_argument("--metric-unit", dest="metric_unit")
        rem.add_argument("--metric-direction", dest="metric_direction")
        rem.add_argument("--competes-with", dest="competes_with")
        ns = rem.parse_args(argv[1:])
        fields = {k: v for k, v in vars(ns).items() if v is not None}
        return create_goal(goals_file, fields)

    elif argv[0] == "--add-sprint":
        rem = argparse.ArgumentParser(
            prog="goals_writer.py --add-sprint",
            description="Append a validated sprint block to goals.md",
        )
        rem.add_argument("--id", required=True)
        rem.add_argument("--goal-ref", dest="goal_ref", required=True)
        rem.add_argument("--start", required=True)
        rem.add_argument("--end", required=True)
        rem.add_argument("--target", required=True)
        rem.add_argument("--signal-ref", dest="signal_ref")
        rem.add_argument("--check-in-cadence", dest="check_in_cadence", default="weekly")
        rem.add_argument("--tolerance", help="authored share between 0 and 1 for Sprint calibration")
        ns = rem.parse_args(argv[1:])
        fields = {k: v for k, v in vars(ns).items() if v is not None}
        return add_sprint(goals_file, fields)

    else:
        parser.print_help()
        return 2


if __name__ == "__main__":
    sys.exit(main())
