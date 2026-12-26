"""preflight/backup_checks.py - P0 State File backup freshness and shrink check (state_guard)."""
from __future__ import annotations

import sys

from preflight._types import SCRIPTS_DIR, CheckResult


def check_state_backup(
    read_only: bool = False,
    *,
    scope: str | None = None,
    work_allowed: bool | None = None,
) -> CheckResult:
    """Check backup health without creating or refreshing snapshots.

    Missing snapshots and State File shrinkage are P0. Protection repair belongs
    to the explicit backup owner, not preflight.
    """
    if SCRIPTS_DIR not in sys.path:
        sys.path.insert(0, SCRIPTS_DIR)
    legacy_default = scope is None
    selected_scope = scope or "combined-state-files"
    if work_allowed is None:
        work_allowed = legacy_default
    try:
        import state_guard
        code, msg = state_guard.check(
            scope=selected_scope,
            snapshot_if_stale=False,
            work_allowed=work_allowed,
        )
    except Exception as exc:  # a broken guard must itself be loud
        return CheckResult("state backup", "P0", False,
                           f"🔴 state_guard failed: {type(exc).__name__}: {str(exc)[:100]}",
                           fix_hint="python3 scripts/state_guard.py check")
    if code == 0:
        # A stale GFS registry makes every snapshot abort on the first missing source, so catch it here.
        try:
            import backup
            missing = [
                e["name"] for e in backup.load_backup_registry(
                    scope=selected_scope,
                )
                if not e["source_path"].exists()
            ]
        except Exception as exc:
            return CheckResult("state backup", "P0", False,
                               f"🔴 GFS backup registry unreadable: {type(exc).__name__}: {str(exc)[:100]}",
                               fix_hint="python3 scripts/backup.py snapshot")
        if missing:
            return CheckResult(
                "state backup", "P0", False,
                f"🔴 GFS BACKUP WILL ABORT: registry sources missing on disk: {', '.join(missing[:6])}",
                fix_hint="Fix config/user_profile.yaml -> backup.state_files (encrypted domains need sensitive: true), "
                         "then run: python3 scripts/backup.py snapshot",
            )
        return CheckResult("state backup", "P0", True, msg)
    return CheckResult(
        "state backup", "P0", False, msg,
        fix_hint=("Restore missing files from the newest snapshot under ~/.artha-local/state-backups/, "
                  "then use the explicit backup command after an owner-reviewed repair"),
    )
