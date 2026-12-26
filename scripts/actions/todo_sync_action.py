#!/usr/bin/env python3
# pii-guard: ignore-file — handler; PII guard applied by ActionExecutor before this runs
"""
scripts/actions/todo_sync_action.py: held To Do sync action.

Wraps the existing todo_sync.py module for local previews. Provider execution
refuses while the action is held.

SAFETY:
  - dry_run calls local preview mode.
  - execute refuses before launching a subprocess while held.
  - sync is not reversible.

"""
from __future__ import annotations

import subprocess
import sys
from importlib import import_module
from pathlib import Path
from typing import Any

_SCRIPTS_DIR = Path(__file__).resolve().parent.parent
if str(_SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(_SCRIPTS_DIR))

from actions.base import ActionProposal, ActionResult
from lib import action_policy
from lib.action_policy import _bound_policy_root, is_action_type_held

_TODO_SYNC_SCRIPT = str(Path(__file__).resolve().parent.parent / "todo_sync.py")

_VALID_MODES = frozenset({"push", "pull", "both"})


# ---------------------------------------------------------------------------
# Protocol functions
# ---------------------------------------------------------------------------

def validate(proposal: ActionProposal) -> tuple[bool, str]:
    """Validate mode parameter."""
    params = proposal.parameters
    mode = params.get("mode", "both")

    if mode not in _VALID_MODES:
        return False, (
            f"Invalid mode: '{mode}'. Must be one of: {sorted(_VALID_MODES)}"
        )

    return True, ""


def dry_run(proposal: ActionProposal) -> ActionResult:
    """Run todo_sync.py --dry-run to preview what would be pushed/pulled."""
    params = proposal.parameters
    mode = params.get("mode", "both")

    modes_to_run = _modes_to_flags(mode)
    output_parts: list[str] = []

    for flag in modes_to_run:
        result = _run_todo_sync([flag, "--dry-run"])
        output_parts.append(f"[{flag}]\n{result}")

    preview = "\n\n".join(output_parts) or "(nothing to sync)"

    return ActionResult(
        status="success",
        message=f"Preview: todo_sync --dry-run (mode={mode})",
        data={
            "preview_mode": True,
            "mode": mode,
            "dry_run_output": preview,
        },
        reversible=False,
        reverse_action=None,
    )


def execute(proposal: ActionProposal, *, policy_root: Path | None = None) -> ActionResult:
    """Refuse unsafe policy roots before launching any sync subprocess."""
    params = proposal.parameters
    mode = params.get("mode", "both")
    try:
        validated_root = _bound_policy_root(policy_root)
    except PermissionError as exc:
        return ActionResult(
            status="failure",
            message=str(exc),
            data={"error": str(exc), "mode": mode},
            reversible=False,
            reverse_action=None,
        )

    if _todo_sync_is_held(validated_root):
        return ActionResult(
            status="failure",
            message="TODO_SYNC_HELD",
            data={"error": "TODO_SYNC_HELD", "mode": mode},
            reversible=False,
            reverse_action=None,
        )

    try:
        authority = action_policy.require_verified_worker_dispatch(proposal)
        authority["approved_operation"] = mode
        authority["destination"] = "microsoft.todo"
        action_policy._mark_dispatch_verified(authority, proposal.action_type)
    except ValueError:
        return ActionResult(
            status="failure",
            message="TODO_SYNC_REQUIRES_VERIFIED_WORKER_CLAIM",
            data={"error": "TODO_SYNC_REQUIRES_VERIFIED_WORKER_CLAIM", "mode": mode},
            reversible=False,
            reverse_action=None,
        )

    modes_to_run = _modes_to_flags(mode)

    results: dict[str, str] = {}
    errors: list[str] = []

    for flag in modes_to_run:
        try:
            out = _run_todo_sync(
                [flag], policy_root=validated_root, dispatch_authority=authority
            )
            results[flag] = out
        except subprocess.CalledProcessError as e:
            errors.append(f"{flag}: {e.stderr or e.stdout or str(e)}")
        except Exception as e:
            errors.append(f"{flag}: {e}")

    action_policy._VERIFIED_DISPATCH.set(None)
    if errors and not results:
        return ActionResult(
            status="failure",
            message=f"todo_sync failed: {'; '.join(errors)}",
            data={"errors": errors, "mode": mode},
            reversible=False,
            reverse_action=None,
        )

    summary = "; ".join(f"{flag}: ok" for flag in results.keys())
    if errors:
        summary += f"; PARTIAL ERRORS: {'; '.join(errors)}"

    return ActionResult(
        status="partial" if errors else "success",
        message=f"✅ todo_sync completed (mode={mode}): {summary}",
        data={
            "mode": mode,
            "results": results,
            "errors": errors,
        },
        reversible=False,
        reverse_action=None,
    )


def build_reverse_proposal(
    original: ActionProposal,
    result_data: dict[str, Any],
) -> ActionProposal:
    """todo_sync does not support undo (sync operations are idempotent)."""
    raise NotImplementedError("todo_sync_action does not support undo")


def health_check() -> bool:
    """Run the local-only sync status summary."""
    try:
        result = subprocess.run(
            [sys.executable, _TODO_SYNC_SCRIPT, "--status"],
            capture_output=True,
            text=True,
            timeout=20,
        )
        return result.returncode == 0
    except Exception:
        return False


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _modes_to_flags(mode: str) -> list[str]:
    if mode == "both":
        return ["--pull", "--push"]
    return [f"--{mode}"]


def _todo_sync_is_held(policy_root: Path | None = None) -> bool:
    """Fail closed unless the shared dispatch policy allows this provider effect."""
    return is_action_type_held(policy_root or _SCRIPTS_DIR.parent, "todo_sync")


def _run_todo_sync(
    extra_args: list[str], *, policy_root: Path | None = None,
    dispatch_authority: dict[str, str] | None = None,
) -> str:
    """Run the todo_sync.py script as a subprocess and return combined output."""
    if policy_root is not None:
        if dispatch_authority is not None:
            todo_sync = import_module("todo_sync")
            todo_sync.run_action(
                extra_args, policy_root=policy_root,
                dispatch_authority=dispatch_authority,
            )
            return "ok"
        cmd = [
            sys.executable,
            "-c",
            "import sys; sys.path.insert(0, sys.argv[1]); "
            "import todo_sync; todo_sync._action_main(sys.argv[2], sys.argv[3:])",
            str(_SCRIPTS_DIR),
            str(policy_root.resolve()),
            *extra_args,
        ]
    else:
        cmd = [sys.executable, _TODO_SYNC_SCRIPT] + extra_args
    result = subprocess.run(
        cmd,
        capture_output=True,
        text=True,
        timeout=60,
    )
    if result.returncode != 0:
        raise subprocess.CalledProcessError(
            result.returncode,
            cmd,
            output=result.stdout,
            stderr=result.stderr,
        )
    return (result.stdout + result.stderr).strip()
