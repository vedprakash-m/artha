"""preflight/api_checks.py — API connectivity and PII guard checks."""
from __future__ import annotations

import os
import re
import sys
import subprocess
import time
import math
from numbers import Real
from pathlib import Path

from lib.bounded_process import BoundedProcessCleanupError, run_bounded
from preflight._types import (
    ARTHA_DIR, SCRIPTS_DIR, _SUBPROCESS_ENV, _rel, CheckResult, read_only_mode,
)

_WARNING_LINE = re.compile(r":\d+: \w*Warning: ")
_CHILD_HEALTH_TIMEOUT = re.compile(
    r"(?:"
    r"shared deadline exhausted(?:[^\n]*)|"
    r"health worker did not finish within the shared deadline|"
    r"health worker returned a late result|"
    r"health probe timed out|"
    r"(?:request|load|auth|probe) failed \((?:TimeoutError|TimeoutExpired)\))$"
)
_HEALTH_ERROR = re.compile(r"^\[health\] (ERROR|HOLD|SKIP) ([^\s:]+)(?:: | - | — )(.+)$")
_HEALTH_STATUS = re.compile(r"^\[health\] ([✓✗]) ([^\s:]+)$")
_HEALTH_FAILED = re.compile(r"^\[health\] FAILED: (.+)$")
_HEALTH_FAILURE_TEXT = re.compile(
    r"\b(?:error|failed|failure|refus\w*|denied|unauthori[sz]ed|authoriz\w*|permissionerror|"
    r"(?:auth(?:entication)?|permission) (?:required|refused|denied)|traceback|exception)\b",
    re.IGNORECASE,
)
_SCRIPT_HEALTH_TIMEOUT = 45
_HEALTH_RETRY_RESERVE = 15
_READ_ONLY = False


def script_health_deadline() -> float:
    return time.monotonic() + _SCRIPT_HEALTH_TIMEOUT


def _without_warnings(output: str) -> list[str]:
    """Drop Python warning lines and the source line echoed after each."""
    kept: list[str] = []
    skip_echo = False
    for line in output.strip().splitlines():
        if _WARNING_LINE.search(line):
            skip_echo = True
            continue
        if skip_echo and line.startswith((" ", "\t")):
            skip_echo = False
            continue
        skip_echo = False
        if line.strip():
            kept.append(line)
    return kept


def _health_outcomes(output: str, args: list[str], *, partial: bool = False) -> tuple[bool, str | None]:
    """Verify complete failures, or partial output without a reported failure."""
    lines = _without_warnings(output)
    errors: dict[str, str] = {}
    statuses: dict[str, str] = {}
    status_lines: dict[str, str] = {}
    failed: list[str] | None = None
    summary_line: str | None = None
    detail: str | None = None
    verified = bool(lines) or partial
    for index, line in enumerate(lines):
        error = _HEALTH_ERROR.fullmatch(line)
        status = _HEALTH_STATUS.fullmatch(line)
        summary = _HEALTH_FAILED.fullmatch(line)
        if error:
            kind, source, reason = error.groups()
            if source in errors:
                verified = False
            errors[source] = reason
            if kind != "ERROR" or not _CHILD_HEALTH_TIMEOUT.fullmatch(reason):
                detail = line
                verified = False
        elif status:
            mark, source = status.groups()
            if source in statuses or mark != "✗":
                verified = False
                detail = line
            statuses[source] = mark
            status_lines[source] = line
        elif summary and (partial or index == len(lines) - 1) and failed is None:
            failed = [name.strip() for name in summary.group(1).split(",")]
            summary_line = line
        elif partial and not _HEALTH_FAILURE_TEXT.search(line):
            continue
        else:
            verified = False
            if partial and detail is None:
                detail = line

    if failed is None:
        if partial:
            missing = set(statuses) - set(errors)
            if missing and detail is None:
                detail = status_lines[sorted(missing)[0]]
            return verified and not missing, detail
        return False, detail
    if not all(failed) or len(failed) != len(set(failed)):
        return False, detail or (summary_line if partial else None)
    sources = set(failed)
    if set(errors) != sources or not set(statuses).issubset(sources):
        return False, detail or (summary_line if partial else None)
    requested = set()
    for index, arg in enumerate(args):
        if arg == "--source" and index + 1 < len(args):
            requested.add(args[index + 1])
        elif arg.startswith("--source="):
            requested.add(arg.removeprefix("--source="))
    if requested and (not sources.issubset(requested) if partial else requested != sources):
        return False, detail
    return verified, detail


def _timeout_text(value: bytes | str | None) -> str:
    return value.decode("utf-8", errors="replace") if isinstance(value, bytes) else value or ""


def check_script_health(
    script_name: str,
    args: list[str],
    severity: str = "P0",
    *,
    deadline: float | None = None,
) -> CheckResult:
    """
    Run a script with a health-check flag and inspect exit code.

    Args:
        script_name: filename relative to SCRIPTS_DIR.
        args:        extra CLI args to pass (e.g. ["--health"]).
        severity:    "P0" (default, hard-block) or "P1" (warning only).
    """
    check_name  = f"{script_name} health"
    script_path = os.path.join(SCRIPTS_DIR, script_name)
    if (
        deadline is not None
        and (
            not isinstance(deadline, Real)
            or isinstance(deadline, bool)
            or not math.isfinite(float(deadline))
        )
    ):
        return CheckResult(
            check_name, severity, False,
            f"{script_name} health failed: invalid shared deadline",
            fix_hint="Rerun preflight with a finite monotonic deadline",
        )

    if not os.path.exists(script_path):
        return CheckResult(
            check_name, severity, False,
            f"Script not found: {_rel(script_path)}",
            fix_hint=f"Restore {script_name} from source control",
        )

    local_deadline = script_health_deadline()
    deadline = local_deadline if deadline is None else min(float(deadline), local_deadline)
    child_env = dict(_SUBPROCESS_ENV)
    child_env["ARTHA_PIPELINE_DEADLINE"] = str(deadline)
    if read_only_mode(_READ_ONLY):
        child_env["ARTHA_PREFLIGHT_READ_ONLY"] = "1"
    else:
        child_env.pop("ARTHA_PREFLIGHT_READ_ONLY", None)

    command = [sys.executable, script_path] + args
    fix_hint = f"Run manually: python scripts/{script_name} {' '.join(args)}"

    def timed_out(attempts: int) -> CheckResult:
        return CheckResult(
            check_name, severity, False,
            f"{script_name} {' '.join(args)}: health probe timed out "
            f"({_SCRIPT_HEALTH_TIMEOUT}s shared allowance; {attempts} attempts)",
            fix_hint=fix_hint,
            status="unknown",
            reason="health probe timed out",
        )

    for attempt in range(2):
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return timed_out(attempt)
        timeout = min(_SCRIPT_HEALTH_TIMEOUT, remaining)
        if attempt == 0 and remaining >= 2:
            # Reserve a bounded retry when the shared budget equals the per-probe cap.
            reserve = min(_HEALTH_RETRY_RESERVE, remaining / 2)
            timeout = min(timeout, remaining - reserve)
        try:
            result = run_bounded(
                command,
                timeout=timeout,
                deadline=deadline,
                env=child_env,
                cwd=ARTHA_DIR,
            )
        except subprocess.TimeoutExpired as exc:
            output = _timeout_text(exc.output) + "\n" + _timeout_text(exc.stderr)
            retryable, detail = _health_outcomes(output, args, partial=True)
            if detail is not None:
                return CheckResult(
                    check_name, severity, False, f"{script_name} --health failed: {detail}",
                    fix_hint=fix_hint, status="failed",
                )
            if not retryable:
                return timed_out(attempt + 1)
            if attempt == 0:
                continue
            return timed_out(2)
        except BoundedProcessCleanupError:
            return CheckResult(
                check_name, severity, False,
                f"{script_name} health process cleanup could not be verified",
                fix_hint=fix_hint,
            )
        except (OSError, RuntimeError) as exc:
            return CheckResult(
                check_name, severity, False,
                f"{script_name} health process failed ({type(exc).__name__})",
                fix_hint=fix_hint,
            )
        if result.stdout_truncated or result.stderr_truncated:
            return CheckResult(
                check_name, severity, False, "Health probe output exceeded its limit",
                fix_hint=fix_hint,
            )
        stdout = result.stdout.decode("utf-8", errors="replace")
        stderr = result.stderr.decode("utf-8", errors="replace")
        retryable, detail = _health_outcomes(stdout + "\n" + stderr, args)
        if result.returncode == 1 and retryable:
            if attempt == 0:
                continue
            return timed_out(2)
        break

    if result.returncode == 0:
        all_output = (stdout or stderr or "").strip().splitlines()
        note = all_output[-1] if all_output else "OK"
        return CheckResult(check_name, severity, True, f"{note} ✓")

    error_lines = _without_warnings(stdout + stderr)
    brief = detail or (error_lines[-1] if error_lines else "exit code non-zero")
    return CheckResult(
        check_name, severity, False,
        f"{script_name} --health failed: {brief}",
        fix_hint=fix_hint,
    )


def check_pii_guard() -> CheckResult:
    """Verify pii_guard.py test suite passes.

    pii_guard.py is the cross-platform implementation. The legacy bash script
    has been archived to .archive/pii_guard.sh.
    """
    import shutil

    # ── Primary: Python implementation (cross-platform) ──────────────────
    py_script = os.path.join(SCRIPTS_DIR, "pii_guard.py")
    if os.path.exists(py_script):
        result = subprocess.run(
            [sys.executable, py_script, "test"],
            capture_output=True, text=True, cwd=ARTHA_DIR, timeout=15,
            env=_SUBPROCESS_ENV, encoding="utf-8", errors="replace",
        )
        if result.returncode == 0:
            output = result.stdout.strip().splitlines()
            summary = next((l for l in output if "pass" in l.lower()), "tests passed")
            return CheckResult("pii_guard.py test", "P0", True, f"{summary} ✓")
        error = (result.stdout + result.stderr).strip().splitlines()
        brief = error[-1] if error else "test failed"
        return CheckResult(
            "pii_guard.py test", "P0", False,
            f"PII guard test failed: {brief}",
            fix_hint="Catch-up MUST NOT run without a working PII filter. Fix pii_guard.py.",
        )

    # ── Fallback: legacy bash script ──────────────────────────────────────
    pii_script = os.path.join(SCRIPTS_DIR, "pii_guard.sh")
    if not os.path.exists(pii_script):
        return CheckResult(
            "pii_guard test", "P0", False,
            "Neither pii_guard.py nor pii_guard.sh found — catch-up cannot run without PII protection",
            fix_hint=f"Restore pii_guard.py to {SCRIPTS_DIR}",
        )

    bash_path = shutil.which("bash")
    if not bash_path:
        return CheckResult(
            "pii_guard.sh test", "P1", True,
            "bash not found — PII guard skipped on Windows (install Git Bash or use pii_guard.py) ✓",
        )

    if os.name != "nt" and not os.access(pii_script, os.X_OK):
        os.chmod(pii_script, 0o755)

    result = subprocess.run(
        [bash_path, pii_script, "test"],
        capture_output=True, text=True, cwd=ARTHA_DIR, timeout=15,
        env=_SUBPROCESS_ENV, encoding="utf-8", errors="replace",
    )
    if result.returncode == 0:
        output = result.stdout.strip().splitlines()
        summary = next((l for l in output if "pass" in l.lower()), "tests passed")
        return CheckResult("pii_guard.sh test (legacy)", "P0", True, f"{summary} ✓")

    error = (result.stdout + result.stderr).strip().splitlines()
    brief = error[-1] if error else "test failed"
    severity = "P1" if os.name == "nt" else "P0"
    return CheckResult(
        "pii_guard.sh test", severity, severity == "P1",
        f"PII guard test failed: {brief}" + (" (downgraded to warning on Windows)" if os.name == "nt" else ""),
        fix_hint="Catch-up MUST NOT run without a working PII filter." if severity == "P0" else "",
    )


