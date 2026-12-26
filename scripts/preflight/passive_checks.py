"""Standard-library-only local observations for passive health."""
from __future__ import annotations

import json
import os
import stat
from datetime import datetime, timezone
from pathlib import Path

from preflight._types import CheckResult


def _result(
    name: str,
    passed: bool,
    message: str,
    *,
    status: str | None = None,
) -> CheckResult:
    result = CheckResult(name, "P0", passed, message)
    result.status = status or ("verified" if passed else "failed")
    result.reason = message
    result.observed_at = datetime.now(timezone.utc).isoformat(timespec="seconds")
    return result


def _resident(path: Path, *, directory: bool = False) -> tuple[bool, str]:
    unsafe_attributes = 0
    for name, fallback in (
        ("FILE_ATTRIBUTE_REPARSE_POINT", 0x400),
        ("FILE_ATTRIBUTE_OFFLINE", 0x1000),
        ("FILE_ATTRIBUTE_RECALL_ON_OPEN", 0x40000),
        ("FILE_ATTRIBUTE_RECALL_ON_DATA_ACCESS", 0x400000),
    ):
        unsafe_attributes |= getattr(stat, name, fallback)

    ancestors = [path]
    while ancestors[-1].parent != ancestors[-1]:
        ancestors.append(ancestors[-1].parent)

    leaf = None
    for current in reversed(ancestors):
        try:
            metadata = os.lstat(current)
        except FileNotFoundError:
            return False, "absent" if current == path else "unavailable"
        except OSError:
            return False, "unavailable"
        if current == path:
            leaf = metadata
        attributes = getattr(metadata, "st_file_attributes", 0)
        if (
            stat.S_ISLNK(metadata.st_mode)
            or attributes & unsafe_attributes
        ):
            return False, "not resident"

    assert leaf is not None
    expected = stat.S_ISDIR(leaf.st_mode) if directory else stat.S_ISREG(leaf.st_mode)
    if not expected:
        return False, "wrong file type"
    return True, "resident"


def run_passive_checks(artha_dir: str | Path) -> list[CheckResult]:
    root = Path(artha_dir)
    checks: list[CheckResult] = []

    profile = root / "config" / "user_profile.yaml"
    profile_resident, profile_reason = _resident(profile)
    if profile_resident:
        checks.append(_result("local profile", True, "profile metadata is resident"))
    else:
        checks.append(_result(
            "local profile",
            False,
            f"profile metadata is {profile_reason}",
            status="unknown",
        ))

    state = root / "state"
    state_resident, state_reason = _resident(state, directory=True)
    if state_resident:
        checks.append(_result("local State", True, "resident State directory observed"))
    else:
        checks.append(_result(
            "local State",
            False,
            f"resident State directory is {state_reason}",
            status="unknown",
        ))

    local = Path(
        os.environ.get(
            "ARTHA_LOCAL_DIR",
            str(Path.home() / ".artha-local"),
        )
    ).expanduser()
    coverage = local / "connector_coverage.json"
    coverage_resident, coverage_reason = _resident(coverage)
    if not coverage_resident:
        checks.append(_result(
            "cached connector evidence",
            False,
            f"cached connector evidence is {coverage_reason}",
            status="unknown",
        ))
    else:
        try:
            payload = json.loads(coverage.read_text(encoding="utf-8"))
            count = len(payload.get("connectors", {}))
            checks.append(_result(
                "cached connector evidence",
                True,
                f"{count} cached connector record(s) observed",
            ))
        except (OSError, TypeError, ValueError, AttributeError):
            checks.append(_result(
                "cached connector evidence",
                False,
                "cached connector evidence is unavailable",
                status="unknown",
            ))

    checks[-1].severity = "P1"  # the ledger is diagnostic; a Catch-up records its result in the history

    history = state / "catch_up_runs.yaml"
    unsafe = [path.name for path in (history, state / "health-check.md")
              if os.path.lexists(path) and not _resident(path)[0]]
    if unsafe:
        found = _result("Connector coverage (last fetch)", False,
                        f"unknown — not resident: {', '.join(unsafe)}", status="unknown")
    else:
        from preflight.coverage_checks import check_connector_coverage
        check = check_connector_coverage(history=history)
        found = _result(check.name, check.passed, check.message)
        found.fix_hint = check.fix_hint
    found.severity = "P1"
    checks.append(found)

    checks.append(_result(
        "credential readiness",
        False,
        "credentials were not inspected in local health mode",
        status="not_applicable",
    ))
    checks.append(_result(
        "connected provider readiness",
        False,
        "connectivity is unknown until scoped connected diagnosis is requested",
        status="not_applicable",
    ))
    for check in checks[-2:]:
        check.severity = "P1"
    return checks
