"""preflight/__init__.py — Artha pre-catch-up go/no-go health gate.

Usage:
  python -m preflight            — full check, exits 0/1
  python -m preflight --json     — machine-readable JSON output
  python -m preflight --quiet    — minimal output (only failures)
  python -m preflight --fix      — attempt common auto-fixes

Public API:
  run_preflight(auto_fix, quiet) -> list[CheckResult]
  format_results(checks, ...)    -> tuple[str, bool]
  CheckResult                    — dataclass
  main()                         — CLI entry point
"""
from __future__ import annotations

import argparse
import importlib
import inspect
import json
import os
import pathlib
import subprocess
import sys
import types

if "--read-only" in sys.argv or "--help" in sys.argv or "-h" in sys.argv:
    sys.dont_write_bytecode = True

from lib.cli_base import StrictArgumentParser

if __name__ == "scripts.preflight":
    sys.modules.setdefault("preflight", sys.modules[__name__])
    sys.modules.setdefault("lib", importlib.import_module("scripts.lib"))

from preflight._types import ARTHA_DIR, SCRIPTS_DIR, STATE_DIR, TOKEN_DIR, LOCK_FILE, WORKIQ_CACHE_FILE, _rel, CheckResult, _REQUIRED_DEPS, connected_mode, preflight_mode
from lib.capability_scope import PERSONAL_SURFACE
_CHECK_EXPORTS = {
    "vault_checks": (
        "check_keyring_backend", "check_vault_health", "check_vault_lock",
    ),
    "backup_checks": ("check_state_backup",),
    "oauth_checks": (
        "check_oauth_token", "check_token_freshness", "check_msgraph_token",
    ),
    "api_checks": ("check_script_health", "check_pii_guard", "script_health_deadline"),
    "coverage_checks": (
        "check_connector_coverage", "check_plaintext_in_sync_root",
    ),
    "footprint_checks": ("check_background_footprint",),
    "work_privacy_checks": (
        "check_work_privacy_drift", "check_work_state_integrity",
    ),
    "state_checks": (
        "check_state_directory", "check_state_templates", "check_open_items",
        "check_briefings_directory", "check_briefings_archive_coverage",
        "check_profile_completeness", "_is_bootstrap_stub",
        "check_prompt_size", "check_planning_signals", "check_stuck_items",
    ),
    "integration_checks": (
        "check_bridge_health", "check_workiq", "check_ado_auth",
        "check_ha_connectivity", "check_dep_freshness",
        "check_action_handlers", "check_ext_agent_discovery",
        "check_ext_agent_health",
    ),
    "runtime_checks": (
        "_clear_stale_pipeline_checkpoint", "_compact_health_check",
        "_detect_conflict_files", "_write_device_context",
        "check_briefing_quality_index", "check_cleanup_partials",
        "check_connector_registry", "check_device_policy",
        "check_eval_alerts", "check_eval_p1_alerts",
        "check_evidence_lake_ttl", "check_effective_cutover",
        "check_guardrails_rings", "check_guardrails_yaml",
        "check_heartbeat_zero_records", "check_home_export_staleness",
        "check_light_handoff", "check_mcp_discovery",
        "check_onedrive_conflicts", "check_skill_index",
        "check_sensitive_file_registry", "check_slo_burn_rate",
        "check_state_registry_staleness", "check_telemetry_integrity",
        "check_vault_policy_enforcement", "check_work_health_kusto_auth",
    ),
}
_OPERATIONAL_EXPORTS_LOADED = False


def _load_operational_exports() -> None:
    global _OPERATIONAL_EXPORTS_LOADED
    from importlib import import_module

    missing = {
        module_name: exports
        for module_name, exports in _CHECK_EXPORTS.items()
        if any(name not in globals() for name in exports)
    }
    if _OPERATIONAL_EXPORTS_LOADED and not missing:
        return
    for module_name, exports in missing.items():
        qualified = f"preflight.{module_name}"
        already_loaded = qualified in sys.modules
        try:
            module = import_module(qualified)
        except ModuleNotFoundError:
            if module_name == "work_privacy_checks" and not _work_included():
                continue
            raise
        if not already_loaded:
            for attr in _PROPAGATE_ATTRS:
                if hasattr(module, attr) and attr in globals():
                    setattr(module, attr, globals()[attr])
        for name in exports:
            if name not in globals():
                globals()[name] = getattr(module, name)
    _OPERATIONAL_EXPORTS_LOADED = True


def __getattr__(name: str):
    if any(name in exports for exports in _CHECK_EXPORTS.values()):
        _load_operational_exports()
        if name in globals():
            return globals()[name]
    raise AttributeError(name)

__all__ = [
    "CheckResult",
    "run_preflight",
    "format_results",
    "main",
]

_READ_ONLY = False

# ---------------------------------------------------------------------------
# Module attribute propagation for backward-compatible monkeypatching.
# When tests patch preflight.ARTHA_DIR (or STATE_DIR etc.), the new value
# automatically propagates to all submodules that use the same constant.
# ---------------------------------------------------------------------------

_PROPAGATE_ATTRS = frozenset({
    "ARTHA_DIR", "SCRIPTS_DIR", "STATE_DIR", "TOKEN_DIR", "LOCK_FILE", "WORKIQ_CACHE_FILE",
    "_READ_ONLY",
})
_SUBMODULE_NAMES = (
    "vault_checks", "oauth_checks", "api_checks",
    "state_checks", "integration_checks", "runtime_checks", "_types",
)


class _PrefightModule(types.ModuleType):
    def __setattr__(self, name: str, value: object) -> None:
        super().__setattr__(name, value)
        if name in _PROPAGATE_ATTRS:
            for sub in _SUBMODULE_NAMES:
                mod = sys.modules.get(f"preflight.{sub}")
                if mod is not None and hasattr(mod, name):
                    object.__setattr__(mod, name, value)


sys.modules[__name__].__class__ = _PrefightModule


def _scoped_health_decisions(
    source_filter: list[str],
    *,
    surface: str = PERSONAL_SURFACE,
) -> list[tuple[str, dict, str] | CheckResult]:
    """Validate connector selections without importing handlers or loading auth."""
    from pipeline import (
        _google_health_binding,
        _google_health_selection,
        _normalize_connectors,
        load_connectors_config,
    )
    from lib.capability_scope import connector_eligibility

    try:
        cfg = load_connectors_config()
    except (Exception, SystemExit) as exc:  # noqa: BLE001
        return [CheckResult(
            "scoped connector health",
            "P0",
            False,
            f"connector health scope unavailable: {exc.__class__.__name__}",
        )]

    inventory = {
        conn["name"]: conn
        for conn in _normalize_connectors(cfg)
        if isinstance(conn, dict) and isinstance(conn.get("name"), str)
    }
    decisions: list[tuple[str, dict, str] | CheckResult] = []
    for name in source_filter:
        conn = inventory.get(name)
        if conn is None:
            decisions.append(CheckResult(
                f"{name} health", "P0", False, "connector is not configured"
            ))
            continue
        health_setting = conn.get("health_check")
        if health_setting is False:
            decisions.append(CheckResult(
                f"{name} health", "P0", False, "health check disabled"
            ))
            continue
        if not isinstance(health_setting, dict):
            decisions.append(CheckResult(
                f"{name} health", "P0", False,
                "health check setting unavailable",
            ))
            continue
        health_cfg = health_setting
        fetch_cfg = conn.get("fetch")
        fetch_handler = fetch_cfg.get("handler") if isinstance(fetch_cfg, dict) else ""
        handler_path = health_cfg.get("handler") or fetch_handler
        if not handler_path:
            decisions.append(CheckResult(
                f"{name} health", "P0", False, "no handler defined"
            ))
            continue
        handler_identity, decision = connector_eligibility(
            conn,
            name=name,
            host=__import__("platform").system(),
            surface=surface,
            handler=handler_path,
            operation="health",
        )
        if decision.status != "available":
            decisions.append(CheckResult(
                f"{name} health", "P0", False, decision.reason
            ))
            continue
        if health_cfg.get("non_refreshing_auth") is not True:
            decisions.append(CheckResult(
                f"{name} health",
                "P0",
                False,
                "non-refreshing credential support unavailable",
            ))
            continue
        if _google_health_selection(conn, handler_identity):
            try:
                _google_health_binding(conn, handler_identity)
            except PermissionError:
                decisions.append(CheckResult(
                    f"{name} health",
                    "P0",
                    False,
                    "selected Google credential binding is unavailable",
                ))
                continue
        decisions.append((name, conn, handler_identity))
    return decisions


def _scoped_decision_failures(
    decisions: list[tuple[str, dict, str] | CheckResult],
) -> list[CheckResult]:
    if not any(isinstance(item, CheckResult) for item in decisions):
        return []
    return [
        item
        if isinstance(item, CheckResult)
        else CheckResult(
            f"{item[0]} health", "P0", False,
            "scope validation failed; connector not probed",
        )
        for item in decisions
    ]


def _run_scoped_read_only_health(
    source_filter: list[str],
    deadline: float,
    *,
    surface: str = PERSONAL_SURFACE,
) -> list[CheckResult]:
    """Check only explicitly requested connectors without refreshing credentials."""
    decisions = _scoped_health_decisions(source_filter, surface=surface)
    failures = _scoped_decision_failures(decisions)
    if failures:
        return failures

    checks: list[CheckResult] = []
    for decision in decisions:
        name, conn, handler_identity = decision
        try:
            from pipeline import _run_health_stage_bounded

            healthy, error = _run_health_stage_bounded(
                conn,
                handler_identity,
                deadline,
                allow_refresh=False,
                selected_surface=surface,
            )
            if error:
                checks.append(CheckResult(
                    f"{name} health", "P0", False,
                    f"connector health check unavailable: {error}",
                ))
                continue
            checks.append(CheckResult(
                f"{name} health",
                "P0",
                healthy,
                "verified" if healthy else "connector reported unhealthy",
            ))
        except (Exception, SystemExit) as exc:  # noqa: BLE001
            checks.append(CheckResult(
                f"{name} health",
                "P0",
                False,
                f"connector health check failed: {exc.__class__.__name__}",
            ))
    return checks


def _work_included() -> bool:
    return (pathlib.Path(SCRIPTS_DIR) / "work_loop.py").is_file()


def run_preflight(
    auto_fix: bool = False,
    quiet: bool = False,
    force_no_guardrails: bool = False,
    read_only: bool | None = None,
    handoff_check: bool = False,
    source_filter: list[str] | None = None,
    connected: bool = False,
    surface: str = PERSONAL_SURFACE,
    backup_scope: str | None = None,
    *,
    skip_backup: bool = False,
) -> list[CheckResult]:
    """Run checks with request-local mode; nested calls cannot widen access."""
    with preflight_mode(read_only, _READ_ONLY, connected=connected) as effective_read_only:
        return _run_preflight(
            auto_fix, quiet, force_no_guardrails, effective_read_only,
            handoff_check, source_filter, connected_mode(), surface, backup_scope, skip_backup,
        )


def _run_preflight(
    auto_fix: bool,
    quiet: bool,
    force_no_guardrails: bool,
    effective_read_only: bool,
    handoff_check: bool,
    source_filter: list[str] | None,
    connected: bool,
    surface: str,
    backup_scope: str | None,
    skip_backup: bool = False,
) -> list[CheckResult]:
    requested_surface = surface.strip().lower() if isinstance(surface, str) else ""
    if requested_surface not in {"personal", "work"}:
        raise ValueError("surface must be personal or work")
    work_included = _work_included()
    if requested_surface == "work" and not work_included and backup_scope != "combined-state-files":
        return [CheckResult("Work", "P1", True, "Work is not included yet", status="not_applicable")]
    if effective_read_only:
        if connected and not source_filter:
            return [CheckResult(
                "Personal source scope",
                "P0",
                False,
                "connected diagnosis requires an explicit source",
            )]
        if backup_scope == "combined-state-files":
            return [CheckResult(
                "state backup", "P0", False,
                "🔴 NEW COMBINED BACKUP SCOPE REFUSED: verified Work recovery "
                "authority is unavailable",
            )]
        from preflight.api_checks import script_health_deadline as _script_health_deadline

        probe_deadline = _script_health_deadline()
        from preflight.passive_checks import run_passive_checks
        checks = run_passive_checks(ARTHA_DIR)
        if requested_surface == "work":
            from preflight.passive_checks import check_registration

            checks = [check for check in checks if check.name != "Encrypted State registration"]
            checks.extend(check for check in check_registration(pathlib.Path(ARTHA_DIR), work=True)
                          if check.name == "Encrypted State registration")
        if handoff_check:
            from preflight.runtime_checks import check_light_handoff
            checks.append(check_light_handoff(read_only=True))
        if connected and source_filter:
            checks.extend(_run_scoped_read_only_health(
                source_filter, probe_deadline, surface=requested_surface
            ))
        return checks
    explicit_personal_scope = (
        requested_surface == "personal" and source_filter is not None
    )
    raw_sources = source_filter or []
    requested_sources = {
        value for value in raw_sources if isinstance(value, str) and value.strip()
    }
    if explicit_personal_scope:
        supported_personal_sources = {
            "gmail", "google_calendar", "gmail_send", "icloud_email",
            "icloud_calendar", "canvas_lms", "homeassistant",
        }
        invalid_sources = [
            value
            for value in raw_sources
            if not isinstance(value, str) or not value.strip()
        ]
        unknown_sources = requested_sources - supported_personal_sources
        if invalid_sources or not requested_sources:
            return [CheckResult(
                "Personal source scope",
                "P0",
                False,
                "source scope is empty or invalid",
            )]
        if unknown_sources:
            return [
                CheckResult(
                    "Personal source scope",
                    "P0",
                    False,
                    f"requested source is unavailable: {source}",
                )
                for source in sorted(unknown_sources)
            ]
        if "gmail_send" in requested_sources:
            return [CheckResult(
                "gmail_send health",
                "P0",
                False,
                "scoped Gmail send health is unsupported",
            )]
        if quiet:
            return [CheckResult(
                "Personal source scope",
                "P0",
                False,
                "explicit connected checks cannot run with --quiet; omit --quiet",
            )]
    _load_operational_exports()
    probe_deadline = script_health_deadline()

    def run_script_health(script_name: str, args: list[str], severity: str = "P0") -> CheckResult:
        try:
            parameters = inspect.signature(check_script_health).parameters.values()
            supports_deadline = (
                "deadline" in inspect.signature(check_script_health).parameters
                or any(p.kind == inspect.Parameter.VAR_KEYWORD for p in parameters)
            )
        except (TypeError, ValueError):
            supports_deadline = False
        if supports_deadline:
            return check_script_health(
                script_name, args, severity=severity, deadline=probe_deadline,
            )
        return check_script_health(script_name, args, severity=severity)

    auto_fix = auto_fix and not effective_read_only
    checks: list[CheckResult] = []
    # The legacy no-argument call is the existing combined baseline. An
    # explicitly requested combined scope is not granted Work traversal by
    # check_work_privacy_drift; that check reports drift, not recovery custody.
    if backup_scope == "combined-state-files":
        checks.append(CheckResult(
            "state backup", "P0", False,
            "🔴 NEW COMBINED BACKUP SCOPE REFUSED: verified Work recovery "
            "authority is unavailable",
        ))

    # ── P0 — Hard blocks ──────────────────────────────────────────────────
    checks.append(check_keyring_backend())
    checks.append(check_vault_health())
    checks.append(check_vault_lock(auto_fix=auto_fix))
    if backup_scope != "combined-state-files" and not skip_backup:
        checks.append(check_state_backup(
            read_only=effective_read_only,
            scope=backup_scope,
            work_allowed=None,
        ))
    checks.append(check_pii_guard())
    checks.append(check_guardrails_yaml(force_no_guardrails=force_no_guardrails))
    checks.append(check_eval_alerts())
    p1_alert_result = check_eval_p1_alerts()
    if p1_alert_result is not None:
        checks.append(p1_alert_result)
    if explicit_personal_scope and any(
        result.severity == "P0" and not result.passed
        for result in checks
    ):
        return checks
    # Personal source filtering applies to every connected check and to
    # credentials which may refresh. Unfiltered and Work behavior is unchanged.
    def source_selected(source: str) -> bool:
        return (
            not explicit_personal_scope
            or source in requested_sources
        )

    if explicit_personal_scope:
        state_result = check_state_directory()
        checks.append(state_result)
        if not state_result.passed:
            return checks
        policy_result = check_vault_policy_enforcement()
        checks.append(policy_result)
        if not policy_result.passed:
            return checks
        google_sources = [
            name
            for name in raw_sources
            if name in {"gmail", "google_calendar"}
        ]
        if google_sources:
            google_failures = _scoped_decision_failures(
                _scoped_health_decisions(
                    google_sources, surface=requested_surface
                )
            )
            if google_failures:
                checks.extend(google_failures)
                return checks

    if requested_surface == "personal" and not quiet:
        if source_selected("gmail"):
            checks.append(check_token_freshness(
                "Gmail", "gmail-oauth-token.json", connector_name="gmail",
            ))
        if source_selected("google_calendar"):
            checks.append(check_token_freshness(
                "Calendar", "gcal-oauth-token.json", connector_name="google_calendar",
            ))
        try:
            if source_selected("gmail"):
                result = run_script_health(
                    "pipeline.py", ["--health", "--connected", "--source", "gmail"], severity="P0"
                )
                checks.append(result)
                if explicit_personal_scope and not result.passed:
                    return checks
            if source_selected("google_calendar"):
                result = run_script_health(
                    "pipeline.py", ["--health", "--connected", "--source", "google_calendar"], severity="P0"
                )
                checks.append(result)
                if explicit_personal_scope and not result.passed:
                    return checks
            if source_selected("gmail_send"):
                result = run_script_health(
                    "gmail_send.py", ["--health"], severity="P0"
                )
                checks.append(result)
                if explicit_personal_scope and not result.passed:
                    return checks
        except subprocess.TimeoutExpired:
            result = CheckResult(
                "API connectivity", "P0", False,
                "health probe timed out",
                fix_hint="Check network connectivity and OAuth credentials",
                status="unknown",
                reason="health probe timed out",
            )
            checks.append(result)
            if explicit_personal_scope:
                return checks
    if not explicit_personal_scope:
        checks.append(check_state_directory())
        checks.append(check_vault_policy_enforcement())

    # ── P1 — State file population from templates (first-run) ─────────────
    checks.append(check_state_templates(auto_fix=auto_fix))
    checks.append(check_onedrive_conflicts())
    if handoff_check:
        checks.append(check_effective_cutover())
        from preflight.runtime_checks import (
            check_light_handoff as writable_handoff,
        )
        checks.append(writable_handoff(read_only=False))

    # ── P1 — Warnings only ────────────────────────────────────────────────
    if not effective_read_only:
        if source_selected("gmail") or source_selected("gmail_send"):
            checks.append(check_oauth_token(
                "Gmail", "gmail-oauth-token.json", severity="P1",
                connector_name="gmail",
            ))
            if not explicit_personal_scope and (requested_surface != "personal" or quiet):
                checks.append(check_token_freshness(
                    "Gmail", "gmail-oauth-token.json", connector_name="gmail",
                ))
        if source_selected("google_calendar"):
            checks.append(check_oauth_token(
                "Calendar", "gcal-oauth-token.json", severity="P1",
                connector_name="google_calendar",
            ))
            if not explicit_personal_scope and (requested_surface != "personal" or quiet):
                checks.append(check_token_freshness(
                    "Calendar", "gcal-oauth-token.json",
                    connector_name="google_calendar",
                ))
    checks.append(check_open_items(auto_fix=auto_fix))
    checks.append(check_planning_signals())
    checks.append(check_briefings_directory())
    checks.append(check_briefings_archive_coverage())
    if not effective_read_only and requested_surface == "work":
        checks.append(check_msgraph_token(
            connector_name="outlook_email_personal",
        ))  # T-1B.6.1: non-blocking, To Do sync optional
    # Coverage (what the last fetch delivered) is reported apart from capability and is
    # advisory by design: it degrades a scope, it never stops a Catch-up (re-artha §6.13).
    checks.append(check_connector_coverage())
    checks.append(check_plaintext_in_sync_root())
    checks.append(check_sensitive_file_registry())
    checks.append(check_background_footprint())  # §6.12: PULL only — no jobs, no listeners
    if requested_surface == "work":
        checks.append(check_work_privacy_drift())
        checks.append(check_work_state_integrity())

    # ── P1 — Profile completeness (vm-hardening.md Phase 2.2) ─────────────
    checks.append(check_profile_completeness())
    if requested_surface == "personal" and not explicit_personal_scope:
        device_policy = check_device_policy()
        device_policy.severity = "P1"
        checks.append(device_policy)
    if (
        not effective_read_only
        and source_selected("homeassistant")
        and (pathlib.Path(SCRIPTS_DIR) / "addon_home_export.py").is_file()
    ):
        checks.append(check_home_export_staleness())

    # ── P2 — Prompt size ceiling (RD-38: compact Artha.md ≤ 25KB) ─────────
    checks.append(check_prompt_size())
    checks.append(check_stuck_items())

    # ── P1 — Action handler health checks + expiry sweep (Step 0c) ───────
    if not effective_read_only and not explicit_personal_scope:
        checks.append(check_action_handlers())

    # ── P1 — WorkIQ Calendar (v2.2 — Windows-only, non-blocking) ─────────
    if not effective_read_only and requested_surface == "work":
        checks.append(check_workiq())
        try:
            work_health_parameters = inspect.signature(
                check_work_health_kusto_auth
            ).parameters.values()
            work_health_supports_deadline = (
                "deadline" in inspect.signature(check_work_health_kusto_auth).parameters
                or any(
                    item.kind == inspect.Parameter.VAR_KEYWORD
                    for item in work_health_parameters
                )
            )
        except (TypeError, ValueError):
            work_health_supports_deadline = False
        checks.append(
            check_work_health_kusto_auth(deadline=script_health_deadline())
            if work_health_supports_deadline
            else check_work_health_kusto_auth()
        )

    # ── P1 — Bridge health (dual-setup.md — non-blocking; skipped if disabled) ──
    if not effective_read_only and requested_surface == "work":
        checks.append(check_bridge_health())

    # ── P1 — Home Assistant (ARTHA-IOT Wave 1 — non-blocking) ────────────
    if not effective_read_only and source_selected("homeassistant"):
        checks.append(check_ha_connectivity())

    # ── P1 — ADO auth (work-projects domain, opt-in, non-blocking) ────────
    if not effective_read_only and requested_surface == "work":
        checks.append(check_ado_auth())

    # ── P1 — Dependency freshness ─────────────────────────────────────────
    checks.append(check_dep_freshness())

    # ── P1 — External agent discovery + health (AR-9, non-blocking) ──────
    checks.append(check_ext_agent_discovery())
    checks.append(check_ext_agent_health())
    checks.append(check_state_registry_staleness())
    checks.append(check_heartbeat_zero_records())

    # ── P1 — Skill dependencies ───────────────────────────────────────────
    try:
        import bs4
        checks.append(CheckResult("BeautifulSoup", "P1", True, "beautifulsoup4 found"))
    except ImportError:
        checks.append(CheckResult(
            "BeautifulSoup", "P1", False,
            "beautifulsoup4 not installed — Data Skills will be disabled",
            fix_hint="pip install beautifulsoup4"
        ))

    # Career PDF feature — Playwright + Chromium (P1, non-blocking)
    # Spec FR-CS-3: "Preflight check validates Chromium binary availability"
    try:
        import playwright  # noqa: F401
        # Chromium browser cache location (cross-platform)
        if sys.platform == "darwin":
            _pw_cache = pathlib.Path.home() / "Library" / "Caches" / "ms-playwright"
        elif sys.platform == "win32":
            _pw_cache = pathlib.Path.home() / "AppData" / "Local" / "ms-playwright"
        else:
            _pw_cache = pathlib.Path.home() / ".cache" / "ms-playwright"
        _chromium_dirs = sorted(_pw_cache.glob("chromium-*")) if _pw_cache.exists() else []
        if _chromium_dirs:
            checks.append(CheckResult(
                "Playwright Chromium", "P1", True,
                f"playwright + Chromium ready ({_chromium_dirs[-1].name}) ✓",
            ))
        else:
            checks.append(CheckResult(
                "Playwright Chromium", "P1", False,
                "playwright installed but Chromium browser not found — career PDF generation will fail",
                fix_hint="Run: playwright install chromium  (or: make install-playwright)",
            ))
    except ImportError:
        checks.append(CheckResult(
            "Playwright", "P1", False,
            "playwright not installed — career PDF generation unavailable (non-blocking)",
            fix_hint="Run: make install-playwright  (or: pip install playwright && playwright install chromium)",
        ))

    # MS Graph live connectivity via unified pipeline.py (P1)
    if not quiet and not effective_read_only and requested_surface == "work":
        try:
            checks.append(run_script_health(
                "pipeline.py", ["--health", "--connected", "--source", "outlook_email"], severity="P1"
            ))
            checks.append(run_script_health(
                "pipeline.py", ["--health", "--connected", "--source", "outlook_calendar"], severity="P1"
            ))
        except subprocess.TimeoutExpired:
            checks.append(CheckResult(
                "MS Graph connectivity", "P1", False,
                "MS Graph health check timed out — Outlook data may be unavailable",
                fix_hint="Check network or rerun: python scripts/pipeline.py --health --connected --source outlook_email",
            ))

    # iCloud live connectivity via unified pipeline.py (P1)
    if (
        not quiet
        and not effective_read_only
        and (
            source_selected("icloud_email")
            or source_selected("icloud_calendar")
        )
    ):
        try:
            if source_selected("icloud_email"):
                checks.append(run_script_health(
                    "pipeline.py", ["--health", "--connected", "--source", "icloud_email"], severity="P1"
                ))
            if source_selected("icloud_calendar"):
                checks.append(run_script_health(
                    "pipeline.py", ["--health", "--connected", "--source", "icloud_calendar"], severity="P1"
                ))
        except subprocess.TimeoutExpired:
            checks.append(CheckResult(
                "iCloud connectivity", "P1", False,
                "iCloud health check timed out — iCloud data may be unavailable",
                fix_hint="Check network or rerun: python scripts/pipeline.py --health --connected --source icloud_email",
            ))

    # Canvas LMS via pipeline.py (P1 — only if configured)
    _canvas_configured = False
    if (
        not quiet
        and not effective_read_only
        and source_selected("canvas_lms")
    ):
        try:
            import sys as _sys
            if SCRIPTS_DIR not in _sys.path:
                _sys.path.insert(0, SCRIPTS_DIR)
            from profile_loader import children as _children, has_profile as _has_profile
            if _has_profile():
                for _child in _children():
                    _school = _child.get("school", {}) or {}
                    if _school.get("canvas_url") and _school.get("canvas_keychain_key"):
                        _canvas_configured = True
                        break
        except Exception:
            pass  # Non-critical — Canvas is an optional connector
    if _canvas_configured and not quiet:
        checks.append(run_script_health(
            "pipeline.py", ["--health", "--connected", "--source", "canvas_lms"], severity="P1"
        ))

    checks.append(check_telemetry_integrity())
    checks.append(check_briefing_quality_index())
    checks.append(check_cleanup_partials())
    if work_included:
        checks.append(check_evidence_lake_ttl())
    checks.append(check_slo_burn_rate())
    checks.append(check_guardrails_rings())
    checks.append(check_connector_registry())
    checks.append(check_mcp_discovery())
    checks.append(check_skill_index())

    return checks


def format_results(
    checks: list[CheckResult],
    quiet: bool = False,
    first_run: bool = False,
    advisory: bool = False,
) -> tuple[str, bool]:
    """
    Format check results into terminal output.
    Returns (output_string, all_p0_passed).

    first_run=True: softer "Setup Checklist" display — OAuth failures shown
    as ○ (not yet configured) rather than ⛔ (hard block).

    advisory=True: P0 failures reclassified to ADVISORY in output; exit always 0.
    Use ONLY in sandboxed/VM environments where hard blocks are known and accepted.
    NEVER use on local machines.
    """
    _FIRST_RUN_OAUTH_HINTS = (
        "setup_google_oauth.py",
        "setup_msgraph_oauth.py",
        "setup_icloud_auth.py",
    )

    def _is_expected_on_first_run(c: CheckResult) -> bool:
        """True when a check failure is normal on a fresh install."""
        hint = c.fix_hint or ""
        msg  = c.message  or ""
        if any(h in hint for h in _FIRST_RUN_OAUTH_HINTS):
            return True
        if "Token file missing" in msg or "token file missing" in msg.lower():
            return True
        if c.name.startswith("pipeline.py") and not c.passed:
            return True
        if c.name == "gmail_send.py health" and not c.passed:
            return True
        return False

    if first_run:
        p0_failures = [
            c for c in checks
            if c.severity == "P0" and not c.passed and not _is_expected_on_first_run(c)
        ]
    else:
        p0_failures = [c for c in checks if c.severity == "P0" and not c.passed]

    p1_warnings = [c for c in checks if c.severity == "P1" and not c.passed]
    # In advisory mode, P0 failures become advisories — exit always 0
    all_passed  = advisory or not p0_failures

    lines: list[str] = []

    if not quiet:
        if advisory:
            lines.append("━━ ARTHA PRE-FLIGHT GATE (ADVISORY MODE) ━━━━━━━━━")
            lines.append("  ⚠️  Advisory mode active — P0 failures are non-blocking")
            lines.append("  ⚠️  Use ONLY in sandboxed/VM environments. NEVER on local Mac.")
        elif first_run:
            lines.append("━━ ARTHA SETUP CHECKLIST ━━━━━━━━━━━━━━━━━━━━━━━━━")
            lines.append("  first-run mode — OAuth failures are expected and not blocking")
        else:
            lines.append("━━ ARTHA PRE-FLIGHT GATE ━━━━━━━━━━━━━━━━━━━━━━━━")
        for c in checks:
            if quiet and c.passed:
                continue
            if first_run and not c.passed and _is_expected_on_first_run(c):
                lines.append(f"  ○ [{c.severity}] {c.name}: not yet configured")
                if c.fix_hint:
                    lines.append(f"       → {c.fix_hint}")
            elif advisory and not c.passed and c.severity == "P0":
                lines.append(f"  ⚠️  [ADVISORY] {c.name}: {c.message}")
                if c.fix_hint:
                    lines.append(f"       → {c.fix_hint}")
            else:
                icon = "✓" if c.passed else ("⛔" if c.severity == "P0" else "⚠")
                auto_note = " (auto-fixed)" if c.auto_fixed else ""
                lines.append(f"  {icon} [{c.severity}] {c.name}: {c.message}{auto_note}")
                if not c.passed and c.fix_hint:
                    lines.append(f"       → {c.fix_hint}")
        lines.append("")

    if all_passed:
        auto_fixed_count = sum(1 for c in checks if c.auto_fixed)
        notes = []
        if p1_warnings:
            notes.append(f"{len(p1_warnings)} warning(s)")
        if auto_fixed_count:
            notes.append(f"{auto_fixed_count} auto-fixed")
        if advisory and p0_failures:
            notes.append(f"{len(p0_failures)} advisory (non-blocking in this environment)")
        suffix = f" ({', '.join(notes)})" if notes else ""
        if advisory:
            lines.append(f"⚠️  Pre-flight: ADVISORY GO{suffix} — proceed with degraded catch-up")
        elif first_run:
            lines.append(f"✓ Setup checklist: ready{suffix} — open your AI CLI and say: catch me up")
        else:
            lines.append(f"✓ Pre-flight: GO{suffix} — proceed with catch-up")
    else:
        if first_run:
            lines.append(f"⛔ {len(p0_failures)} critical setup issue(s) need attention:")
        else:
            lines.append(f"⛔ Pre-flight: NO-GO — {len(p0_failures)} critical check(s) failed")
        for c in p0_failures:
            lines.append(f"   • {c.name}: {c.message}")
        lines.append("")
        if first_run:
            lines.append("Fix the above issues to proceed.")
        else:
            lines.append("Catch-up aborted. Fix the above issues and re-run.")

    if not quiet:
        lines.append("━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━")

    return "\n".join(lines), all_passed


def writable_authorized(strict_ok: bool, read_only: bool, advisory: bool,
                        handoff_authorized: bool) -> bool:
    return strict_ok and not read_only and not advisory and handoff_authorized


def run_owned_writes() -> None:
    """Only a current Catch-up may invoke preflight's lasting maintenance."""
    from checkpoint import PipelineCheckpointUnavailable, current_run
    try:
        if current_run() is None:
            return
    except PipelineCheckpointUnavailable:
        return
    _load_operational_exports()
    _compact_health_check()
    _write_device_context()


def main() -> None:
    parser = StrictArgumentParser(
        prog="preflight.py",
        description=(
            "Artha pre-catch-up health gate. "
            "Exits 0 if all P0 checks pass, 1 if any P0 check fails."
        )
    )
    parser.add_argument(
        "--json",
        action="store_true",
        help="Output results as JSON (for scripting)",
    )
    parser.add_argument(
        "--quiet",
        action="store_true",
        help="Minimal output — only show failures. Skips live API connectivity checks.",
    )
    parser.add_argument(
        "--fix",
        action="store_true",
        help="Auto-fix safe issues (e.g. clear stale lock file, fix token file permissions)",
    )
    parser.add_argument(
        "--first-run",
        action="store_true",
        help=(
            "First-run / setup-checklist mode: OAuth and connector failures are shown as "
            "'not yet configured' rather than hard blocks. "
            "Exits 0 when only expected setup steps remain."
        ),
    )
    parser.add_argument(
        "--advisory",
        action="store_true",
        help=(
            "Advisory mode: run all checks but report P0 failures as ADVISORY instead of "
            "NO-GO. Exits 0 regardless of P0 failures. "
            "Use ONLY in sandboxed/VM environments where hard blocks are known and accepted. "
            "NEVER use on local machines."
        ),
    )
    parser.add_argument(
        "--read-only",
        action="store_true",
        help="Report health without writes, queue expiry, enrollment, or credential refresh.",
    )
    parser.add_argument(
        "--connected",
        action="store_true",
        help="Perform an explicitly scoped, non-refreshing connected diagnosis.",
    )
    parser.add_argument(
        "--source",
        metavar="ID",
        action="append",
        dest="sources",
        help="Limit checks to one connector source (repeatable).",
    )
    parser.add_argument(
        "--force-no-guardrails",
        action="store_true",
        help=(
            "Override the guardrails P0 check and write an audit event. "
            "Unavailable in --read-only mode. Expert use only."
        ),
    )
    parser.add_argument(
        "--handoff-check",
        action="store_true",
        help="Add the owner-attested Light-mode handoff and effective-mode checks.",
    )
    parser.add_argument("--session-id", help="Optional display or matching claim; never authority")
    parser.add_argument(
        "--surface",
        choices=("personal", "work"),
        default=PERSONAL_SURFACE,
        help="Admit checks for the Personal or Work command surface.",
    )
    parser.add_argument(
        "--backup-scope",
        choices=("personal-state-files",),
        help=(
            "Opt in to isolated Personal backup verification. "
            "Omitting it preserves the legacy combined baseline."
        ),
    )

    args = parser.parse_args()
    if args.read_only and (args.fix or args.force_no_guardrails):
        parser.error(
            "--read-only cannot be combined with --fix or --force-no-guardrails"
        )
    if args.connected and not args.read_only:
        parser.error("--connected requires --read-only")
    if args.connected and not args.sources:
        parser.error("--connected requires an explicit --source ID")
    from lib.session_mode import host_session_id

    session_id = host_session_id()
    # Cold-start detection: exit 3 if user_profile.yaml is missing (first run)
    profile_path = pathlib.Path(ARTHA_DIR) / "config" / "user_profile.yaml"
    if not profile_path.exists() and (args.surface != "work" or _work_included()):
        if args.json:
            print(json.dumps({
                "pre_flight_ok": False,
                "cold_start": True,
                "mode": "local" if args.read_only else "writable",
                "write_authorized": False,
                "checks": [],
            }))
        else:
            print("⛔ Cold start detected — config/user_profile.yaml not found.")
            print("   Run /bootstrap or say 'catch me up' to start guided setup.")
        sys.exit(3)

    advisory = getattr(args, "advisory", False)
    checks = run_preflight(
        auto_fix=args.fix,
        quiet=args.quiet,
        force_no_guardrails=args.force_no_guardrails,
        read_only=args.read_only,
        handoff_check=args.handoff_check,
        surface=args.surface,
        backup_scope=args.backup_scope,
        source_filter=args.sources,
        connected=args.connected,
    )
    strict_ok = all(c.passed for c in checks if c.severity == "P0")
    all_ok = advisory or strict_ok
    handoff_results = [c for c in checks if c.name == "Light-mode handoff"]
    handoff_authorized = (
        len(handoff_results) == 1
        and handoff_results[0].passed
        and handoff_results[0].status in {"verified", "not_applicable"}
    )
    write_authorized = writable_authorized(strict_ok, args.read_only, advisory, handoff_authorized)

    if args.json:
        output = {
            "pre_flight_ok":  all_ok,
            "advisory_mode":  advisory,
            "read_only":      bool(args.read_only),
            "mode": (
                "connected"
                if args.read_only and args.connected
                else ("local" if args.read_only else "writable")
            ),
            "write_authorized": write_authorized,
            "degradation_list": [
                c.name for c in checks if c.severity == "P0" and not c.passed
            ] if advisory else [],
            "checks": [
                {
                    "name":       c.name,
                    "severity":   c.severity,
                    "passed":     c.passed,
                    "message":    c.message,
                    "fix_hint":   c.fix_hint,
                    "auto_fixed": c.auto_fixed,
                    "status": (
                        c.status
                        or ("verified" if c.passed else "failed")
                    ),
                    "reason": c.reason or c.message,
                    "observed_at": c.observed_at,
                }
                for c in checks
            ],
        }
        print(json.dumps(output, indent=2))
    else:
        formatted, first_run_ok = format_results(
            checks, quiet=args.quiet, first_run=args.first_run, advisory=advisory
        )
        print(formatted)
        # In first-run mode use the softer exit-code logic
        if args.first_run:
            all_ok = first_run_ok

    failed_explicit_personal_scope = (
        args.surface == "personal"
        and bool(args.sources)
        and not strict_ok
    )
    device_policy_ok = all(c.passed for c in checks if c.name == "Device suppression policy")
    if (not args.read_only and not failed_explicit_personal_scope
            and (args.surface != "work" or _work_included())):
        _load_operational_exports()
        if device_policy_ok:
            run_owned_writes()
        if session_id:
            from lib.session_mode import admit_verified

            admit_verified(
                session_id, pathlib.Path(ARTHA_DIR),
                write_authorized=(
                    write_authorized and bool(handoff_results)
                    and handoff_results[0].status == "verified"
                ),
            )
    sys.exit(0 if all_ok else 1)



if __name__ == '__main__':
    main()
