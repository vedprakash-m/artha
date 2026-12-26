"""preflight/coverage_checks.py — post-fetch coverage view (re-artha §6.13, WP-02).

Preflight answers two different questions and keeps them apart:

* **capability** — can this machine run the operation at all (keys, auth,
  storage safety)?  A failure blocks the affected operation.  That is the rest
  of this package.
* **coverage** — what did the last fetch actually deliver?  A failure degrades
  the exact scope and is always advisory (P1): it never stops a Catch-up, and a
  valid empty result is *complete*, not a failure.
"""
from __future__ import annotations

import json
from datetime import datetime, timezone
from pathlib import Path

from preflight._types import CheckResult

_BAD = {"degraded": "degraded", "unavailable": "unavailable", "anomaly": "returned nothing (usually returns data)"}


def _default_path() -> Path:
    import os  # noqa: PLC0415
    local = os.environ.get("ARTHA_LOCAL_DIR") or str(Path.home() / ".artha-local")
    return Path(local).expanduser() / "connector_coverage.json"


def _days(since: str, now: str | None) -> int:
    def parse(v: str) -> datetime:
        return datetime.fromisoformat(v.replace("Z", "+00:00"))
    current = parse(now) if now else datetime.now(timezone.utc)
    return max(0, (current - parse(since)).days)


def check_connector_coverage(path: Path | None = None, now: str | None = None,
                             history: Path | None = None) -> CheckResult:
    if path is None and history is None:
        from preflight._types import ARTHA_DIR  # noqa: PLC0415
        history = Path(ARTHA_DIR) / "state" / "catch_up_runs.yaml"
    name = "Connector coverage (last fetch)"
    hint = ("Scopes above get no all-clear in the Briefing. Re-run `brief`; "
            "see `python scripts/pipeline.py --health --source <name>`.")
    if history:
        from lib.connector_coverage import (  # noqa: PLC0415
            read_history, recorded_catch_up, recorded_gaps, skipped_text,
        )
        from stale_banner import read_last_catch_up  # noqa: PLC0415
        history = Path(history)
        recorded = recorded_catch_up(read_history(history), read_last_catch_up(history.parent / "health-check.md"))
        if recorded is None and path is None:
            # The local ledger is read only when a caller names it for diagnosis.
            return CheckResult(name, "P1", False, "unknown — no shared Catch-up history", fix_hint=hint)
        if recorded:
            gaps = recorded_gaps(recorded, now)
            if not gaps and not (recorded["complete"] and recorded["sources"]):
                gaps = ["the latest Catch-up recorded no complete coverage"]
            skipped = skipped_text(recorded.get("skipped", {}))
            if gaps:
                return CheckResult(name, "P1", False, "; ".join(filter(None, [*gaps, skipped])), fix_hint=hint)
            message = f"all {len(recorded['sources'])} connector(s) complete at the latest Catch-up"
            return CheckResult(name, "P1", True, "; ".join(filter(None, [message, skipped])))
    path = Path(path) if path else _default_path()
    try:
        connectors = json.loads(path.read_text(encoding="utf-8")).get("connectors", {})
    except (OSError, ValueError, AttributeError):
        return CheckResult(name, "P1", True, "no fetch recorded yet")
    if not connectors:
        return CheckResult(name, "P1", True, "no fetch recorded yet")

    gaps: list[str] = []
    for conn, entry in sorted(connectors.items()):
        run = (entry or {}).get("last_run") or {}
        status = run.get("status", "complete")
        if status not in _BAD:
            continue
        detail = _BAD[status]
        if status == "degraded" and run.get("rejected"):
            detail += f", {run['rejected']} record(s) rejected"
        if status == "unavailable" and run.get("error"):
            detail += f": {run['error']}"
        since = (entry or {}).get("failing_since")
        if since and status in ("degraded", "unavailable"):
            days = _days(since, now)
            if days >= 1:
                detail += f" — failing {days} days"
        gaps.append(f"{conn} {detail}")

    if not gaps:
        return CheckResult(name, "P1", True, f"all {len(connectors)} connector(s) complete at last fetch")
    return CheckResult(name, "P1", False, "; ".join(gaps), fix_hint=hint)


def check_plaintext_in_sync_root(artha_dir: Path | str | None = None) -> CheckResult:
    """Fetched content and vault markers must not sit in the synced workspace (P1).

    ``tmp/pipeline_output.jsonl`` holds fetched email bodies; the pipeline now
    writes it to the machine-local directory (WP-03).  A leftover copy, or a
    sync-conflict copy of the vault lock marker, is reported until removed.
    """
    from preflight._types import ARTHA_DIR  # noqa: PLC0415
    root = Path(artha_dir) if artha_dir else Path(ARTHA_DIR)
    found: list[str] = []
    sensitive_found: list[str] = []
    legacy = root / "tmp" / "pipeline_output.jsonl"
    if legacy.is_file():
        found.append("tmp/pipeline_output.jsonl")
    state = root / "state"
    try:
        from foundation import _normalize_sensitive_files, get_sensitive_domains
        sensitive = get_sensitive_domains()
        extensions = dict(_normalize_sensitive_files(
            __import__("foundation")._config["SENSITIVE_FILES"]
        ))
        for domain in sorted(sensitive):
            plain = state / f"{domain}{extensions.get(domain, '.md')}"
            sealed = state / f"{domain}{extensions.get(domain, '.md')}.age"
            if plain.is_file() and sealed.is_file():
                sensitive_found.append(str(plain.relative_to(root)))
    except (ImportError, KeyError, TypeError, ValueError, OSError):
        found.append("sensitive-file inventory unavailable")
    from lib.sync_conflicts import ConflictScanUnknown, find_conflicts
    try:
        if find_conflicts(root / ".artha-decrypted") or any(
            path.name != ".artha-decrypted"
            for path in root.glob("*.artha-decrypted")
            if path.is_file()
        ):
            found.append("sync-conflict copy of .artha-decrypted")
    except ConflictScanUnknown:
        found.append("vault marker conflict status unknown")
    name = "Plaintext in synced workspace"
    if not found and not sensitive_found:
        return CheckResult(name, "P1", True, "none found")
    severity = "P0" if sensitive_found else "P1"
    detail = []
    if sensitive_found:
        detail.append("sensitive plaintext twin(s): " + ", ".join(sensitive_found))
    detail.extend(found)
    return CheckResult(
        name, severity, False, "; ".join(detail),
        fix_hint="Inspect and preserve it, then seal sensitive plaintext with "
                 "`vault.py encrypt`; fetched content belongs in ~/.artha-local.",
    )
