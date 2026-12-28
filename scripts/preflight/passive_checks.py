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


def check_private_settings(root: Path) -> list[CheckResult]:
    """Report local policy faults without opening nonresident files or authorizing writes."""
    from lib.private_overrides import WorkKnowledgePaths, read_device_policy, read_work_redaction_policy

    work_included = (root / "scripts/work_loop.py").is_file()
    policies = [
        ("Device suppression policy", "private_overrides.device_suppress", read_device_policy),
        ("Work knowledge source policy", "private_overrides.work_knowledge_paths",
         lambda config_dir: WorkKnowledgePaths(Path(config_dir).parent)),
    ]
    if work_included:
        policies.append(("Work redaction policy", "privacy.redact_keywords", read_work_redaction_policy))
    if not os.path.lexists(root / "config/user_profile.yaml"):
        policies = []  # A first run has no settings to check yet.
    profile_resident, _ = _resident(root / "config/user_profile.yaml")
    guardrails = root / "config/guardrails.yaml"
    checks = []
    for name, key, reader in policies:
        hint = f"Check {key} in config/user_profile.yaml."
        if not profile_resident:
            checks.append(CheckResult(name, "P1", False, f"Profile is not resident. {hint}"))
            continue
        if reader is read_device_policy and os.path.lexists(guardrails) and not _resident(guardrails)[0]:
            checks.append(CheckResult(name, "P1", False, f"config/guardrails.yaml is not resident. {hint}"))
            continue
        try:
            reader(str(root / "config"))
        except (ImportError, ValueError):
            checks.append(CheckResult(name, "P1", False, f"Policy is missing, invalid or unreadable. {hint}"))
    if work_included and _resident(root / "state/work/work-people.md")[0]:
        checks.append(CheckResult(
            "Work People encryption", "P1", False,
            "state/work/work-people.md is plaintext and requires encryption. Plan the Work vault migration before replacing it.",
        ))
    return checks


def check_registration(root: Path, *, work: bool = False) -> list[CheckResult]:
    """Observe registration without loading handlers, keys or State File bodies."""
    results = []
    registry = root / "config/state_registry.yaml"
    if _resident(registry)[0]:
        from catchup_core.vault import VaultError, unregistered_ciphertexts

        try:
            unknown = unregistered_ciphertexts(root, work=work)
        except (ImportError, VaultError):
            results.append(CheckResult("Encrypted State registration", "P1", False,
                                       "Could not check config/state_registry.yaml."))
        else:
            for path in unknown:
                results.append(CheckResult(
                    "Encrypted State registration", "P1", False,
                    f"{path.relative_to(root)}: unregistered encrypted State File.",
                    fix_hint="Review the file and config/state_registry.yaml; do not delete or move it to clear the warning.",
                ))
    elif (root / "config/Artha.md").is_file() or registry.exists():
        results.append(CheckResult("Encrypted State registration", "P1", False,
                                   "Could not check config/state_registry.yaml."))
    path = root / "config/connectors.yaml"
    if _resident(path)[0]:
        from lib.action_policy import load_action_policy_yaml
        from lib.capability_scope import _NON_PIPELINE_HANDLERS, connector_registration_error, normalize_handler_path

        try:
            cfg = load_action_policy_yaml(path.read_text(encoding="utf-8"))
            raw = cfg["connectors"]
            rows = list(raw.items()) if isinstance(raw, dict) else [(row["name"], row) for row in raw]
        except ValueError as exc:
            message = str(exc)
            if "contains duplicate key" not in message:
                message = "Could not check config/connectors.yaml."
            results.append(CheckResult("Connector registration", "P1", False, message))
        except Exception:
            results.append(CheckResult("Connector registration", "P1", False,
                                       "Could not check config/connectors.yaml."))
        else:
            names = [name.casefold() for name, _ in rows if isinstance(name, str)]
            for name, row in rows:
                if isinstance(row, dict) and not row.get("enabled", True):
                    continue
                handlers = [section.get("handler") for key in ("fetch", "health_check")
                            if isinstance(section := row.get(key), dict) and "handler" in section
                            ] if isinstance(row, dict) else []
                handlers = [handler for handler in handlers
                            if normalize_handler_path(handler) not in _NON_PIPELINE_HANDLERS]
                if not handlers and isinstance(row, dict):
                    continue
                error = connector_registration_error(name)
                if not error and names.count(name.casefold()) > 1:
                    error = f"Duplicate Connector {name!r}."
                if not isinstance(row, dict) or row.get("name", name) != name:
                    error = f"Connector {name!r} has an invalid or conflicting registration."
                if not error:
                    for handler in handlers:
                        error = connector_registration_error(name, handler)
                        if error:
                            break
                if error:
                    results.append(CheckResult("Connector registration", "P1", False, error,
                                               fix_hint="Review config/connectors.yaml."))
    return results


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
    checks.extend(check_private_settings(root))
    checks.extend(check_registration(root))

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
