"""scripts/work/health.py — Work OS connector diagnostics and health reporting.

Extracted from work_reader.py (TD-2 decomposition, Phase 3).
Contains: _seniority_tier, _assess_provider_tier, _build_degraded_mode_report,
_extract_exec_visibility_signals, cmd_health.

"""
from __future__ import annotations

import json
import re
import shutil
import subprocess
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional

from lib.private_overrides import private_override

from lib.work_state_integrity import (  # noqa: E402
    find_integrity_issues as _find_integrity_issues,
    refresh_blockers as _refresh_blockers,
)

_SCRIPTS_DIR = Path(__file__).resolve().parent.parent
_REPO_ROOT = _SCRIPTS_DIR.parent
_WORK_STATE_DIR = _REPO_ROOT / "state" / "work"
_CONFIG_DIR = _REPO_ROOT / "config"

_DEFAULT_STALENESS_HOURS = 18
_BORDER = "━" * 42

from work.helpers import (  # noqa: E402
    _parse_dt, _age_str, _age_hours,
    _read_frontmatter, _read_body, _staleness_header, _freshness_footer,
    work_record_assessments,
)

_SENIORITY_RANK: dict[str, int] = {
    "chief": 5, "executive": 5, "vice president": 4, "vp": 4,
    "director": 3, "manager": 2, "individual contributor": 1, "ic": 1,
}

_EXEC_TIER_KEYWORDS = ("Chief", "Executive", "Vice President", "VP", "Director")


def _seniority_tier(text: str) -> tuple[int, str]:
    """Return (rank, label) for the highest seniority keyword found in text."""
    t = text.lower()
    best_rank, best_label = 0, "unknown"
    ranks = private_override("work_seniority_ranks", {}) or _SENIORITY_RANK
    for key, rank in ranks.items():
        if key in t and rank > best_rank:
            best_rank, best_label = rank, key.upper()
    return best_rank, best_label


def _assess_provider_tier(
    graph_ok: bool, ado_ok: bool, workiq_ok: bool, additional_provider_ok: bool
) -> str:
    """Determine distribution tier from available providers (§6.4)."""
    if additional_provider_ok and workiq_ok:
        return private_override("work_enhanced_provider_tier", "") or "Enhanced"
    if ado_ok or additional_provider_ok:
        return "Enterprise"
    if graph_ok:
        return "Core M365"
    return "Offline — no providers available"


def _build_degraded_mode_report(
    tier: str, graph_ok: bool, ado_ok: bool, workiq_ok: bool
) -> list[str]:
    """Generate provider coverage and degraded-mode guidance per §6.5."""
    out: list[str] = ["", "Provider coverage:"]
    out.append(f"  Active tier:        {tier}")
    if not graph_ok:
        out.append("  ⚠ /work:           DEGRADED — MS Graph auth required")
        out.append("  ⚠ /work prep:      DEGRADED — no attendee context")
        out.append("  ⚠ /work return:    DEGRADED — no comms or calendar data")
        out.append("    → Fix: re-run setup to configure MS Graph token")
    else:
        out.append("  ✅ /work:           full briefing available")
        out.append("  ✅ /work prep:      attendee context available")
        out.append("  ✅ /work return:    comms + calendar available")
    if not ado_ok:
        out.append("  ⚠ /work sprint:    DEGRADED — no project provider")
        out.append("    → Fix: az login  then  az devops configure --defaults organization=<url>")
    else:
        out.append("  ✅ /work sprint:    full delivery health available")
    if not workiq_ok:
        out.append("  ℹ WorkIQ:          not available (Windows + npm required for Enhanced tier)")
    else:
        out.append("  ✅ WorkIQ:          active — Enhanced tier features enabled")
    return out


def _extract_exec_visibility_signals(comms_body: str, people_body: str) -> list[str]:
    """
    Cross-reference work-comms.md senders with work-people.md seniority tiers.
    Returns strings describing senior stakeholder engagement signals (Phase 5 §11.1).
    """
    seniority_map: dict[str, tuple[int, str]] = {}
    for sec in re.split(r"(?m)^### ", people_body):
        if not sec.strip():
            continue
        header = sec.split("\n")[0].strip().lower()
        body = "\n".join(sec.split("\n")[1:])
        tier_m = re.search(r"tier[:\s]+([a-zA-Z_\s]+)", body, re.IGNORECASE)
        src = tier_m.group(1) if tier_m else body[:200]
        rank, label = _seniority_tier(src)
        if rank >= 3:
            seniority_map[header] = (rank, label)

    keywords = private_override("work_exec_visibility_keywords", []) or _EXEC_TIER_KEYWORDS
    signals: list[str] = []
    for line in comms_body.split("\n"):
        if not line.startswith("| "):
            continue
        parts = [p.strip() for p in line.split("|")]
        if len(parts) < 3:
            continue
        sender = parts[1].lower()
        subject = parts[2] if len(parts) > 2 else ""
        if sender in seniority_map:
            rank, label = seniority_map[sender]
            signals.append(f"[{label}] {parts[1].title()}: {subject[:60]}")
        else:
            for kw in keywords:
                if kw.lower() in line.lower():
                    signals.append(f"[VP+] {parts[1].title()}: {subject[:60]}")
                    break
    return signals


def _quality_report() -> str:
    """Per-domain quality scores for /work health --quality."""
    try:
        import lib.dq_gate as dq  # noqa: PLC0415
        from lib.knowledge_graph import _DQ_GATE_PASS, _DQ_GATE_WARN  # noqa: PLC0415
    except ImportError:
        return "\n\u26a0 Quality gate module not available \u2014 check dq_gate.py\n"

    _DOMAIN_FILES = [
        ("calendar",        "work-calendar.md",       1,   "calendar"),
        ("comms",           "work-comms.md",           1,   "comms"),
        ("incidents",       "work-incidents.md",       1,   "incidents"),
        ("projects",        "work-projects.md",        7,   "default"),
        ("people",          "work-people.md",          14,  "people"),
        ("accomplishments", "work-accomplishments.md", 14,  "accomplishments"),
        ("golden_queries",  "golden-queries.md",       14,  "golden_queries"),
        ("decisions",       "work-decisions.md",       14,  "decisions"),
        ("scope",           "work-scope.md",           30,  "default"),
        ("performance",     "work-performance.md",     30,  "default"),
    ]

    lines = ["", "Domain Quality Scores:"]
    scores: list[float] = []
    stale_domains: list[str] = []

    for label, filename, ttl, domain_key in _DOMAIN_FILES:
        path = _WORK_STATE_DIR / filename
        if not path.exists():
            lines.append(f"  {label:<18} \u2753 (file not found)")
            continue
        score = dq.file_quality(path, domain_key)
        scores.append(score)
        fm = _read_frontmatter(path)
        last = _parse_dt(str(fm.get("last_updated", "")))
        age = _age_str(last) if last else "unknown"
        if score >= _DQ_GATE_PASS:
            emoji = "\u2705"
        elif score >= _DQ_GATE_WARN:
            emoji = "\U0001f7e1"
        else:
            emoji = "\u274c"
            stale_domains.append(label)
        lines.append(f"  {label:<18} {score:.2f} {emoji} (last updated {age}, TTL={ttl}d)")

    if scores:
        overall = sum(scores) / len(scores)
        health_emoji = (
            "\u2705" if overall >= _DQ_GATE_PASS
            else ("\U0001f7e1" if overall >= _DQ_GATE_WARN else "\U0001f534")
        )
        lines.append("")
        lines.append(f"  Overall Brain Health: {overall:.2f} {health_emoji}")
        if stale_domains:
            lines.append(
                f"  Recommendation: Run /work refresh to update "
                f"{', '.join(stale_domains[:5])}"
            )
    return "\n".join(lines)


def _consumer_source_text() -> str:
    """Concatenate the code that reads Work state files, for the orphan scan."""
    parts: list[str] = []
    for pattern_dir, pattern in (
        (_SCRIPTS_DIR, "work_*.py"),
        (_SCRIPTS_DIR / "work", "*.py"),
        (_SCRIPTS_DIR / "lib", "*.py"),
    ):
        for src in pattern_dir.glob(pattern):
            try:
                parts.append(src.read_text(encoding="utf-8"))
            except Exception:
                continue
    return "\n".join(parts)


def cmd_health(quality: bool = False) -> str:
    """Work health diagnostics (§5.2)."""
    # Import these from briefing to avoid circular — they live there post-Phase 3
    from work.briefing import _validate_work_state_schema, _collect_eval_metrics  # noqa: PLC0415

    lines = []
    lines.append(_BORDER)
    lines.append("WORK HEALTH")
    lines.append(_BORDER)

    lines.append("Providers:")

    ado_ok = False
    additional_provider_ok = False
    workiq_ok = False
    from work_loop import WorkLoop  # noqa: PLC0415

    graph_ok = bool(WorkLoop._work_token("msgraph.work"))
    graph_status = (
        "unexpired Work credential — provider access not tested"
        if graph_ok else "Work credential unavailable — run setup_msgraph_oauth.py --work --reauth"
    )
    lines.append(f"  MS Graph:  {graph_status}")

    try:
        r = subprocess.run([shutil.which("az") or "az", "account", "show", "--query", "name", "-o", "tsv"],
                           capture_output=True, timeout=5)
        ado_ok = r.returncode == 0
        ado_name = r.stdout.decode("utf-8", errors="replace").strip()[:40] if ado_ok else ""
        lines.append(f"  ADO:       {'✅ az CLI logged in' if ado_ok else '❌ not logged in'}" +
                     (f" ({ado_name})" if ado_name else ""))
    except Exception:
        lines.append("  ADO:       ⚠ az CLI not available")

    provider_cli = private_override("work_health_provider_cli", "")
    if isinstance(provider_cli, str) and re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]*", provider_cli):
        provider_label = private_override("work_health_provider_label", "") or "Additional provider"
        try:
            r = subprocess.run([provider_cli, "--version"], capture_output=True, timeout=5)
            additional_provider_ok = r.returncode == 0
            lines.append(f"  {provider_label}:    {'✅ available' if additional_provider_ok else '❌ not available'}")
        except Exception:
            lines.append(f"  {provider_label}:    ❌ not installed")

    try:
        from lib.workiq_release import WORKIQ_VERSION_PIN, find_npx  # noqa: PLC0415
        npx = find_npx()
        if not npx:
            raise FileNotFoundError("npx unavailable")
        r = subprocess.run([npx, "--offline", "--no-install", f"@microsoft/workiq@{WORKIQ_VERSION_PIN}", "--version"],
                           capture_output=True, timeout=10)
        workiq_ok = r.returncode == 0
        lines.append(
            "  WorkIQ:    CLI available — authentication and record compatibility not tested"
            if workiq_ok else "  WorkIQ:    existing package unavailable — not installed by health check"
        )
    except Exception:
        lines.append("  WorkIQ:    ❌ not available (or npm not installed)")

    # Circuit breaker FSM state (§4.3)
    _breaker_file = _REPO_ROOT / "tmp" / ".workiq_breaker.json"
    if _breaker_file.exists():
        try:
            _bdata = json.loads(_breaker_file.read_text(encoding="utf-8"))
            _bstate = _bdata.get("state", "unknown").upper()
            _bfails = _bdata.get("failure_count", 0)
            lines.append(f"  Breaker:   {_bstate} (failures: {_bfails})")
        except Exception:
            lines.append("  Breaker:   unknown (state file unreadable)")
    else:
        lines.append("  Breaker:   not observed (no state file)")

    lines.extend(_build_degraded_mode_report(
        _assess_provider_tier(graph_ok, ado_ok, workiq_ok, additional_provider_ok),
        graph_ok, ado_ok, workiq_ok,
    ))

    lines.append("")
    lines.append("Work record custody:")
    for record in work_record_assessments(_WORK_STATE_DIR):
        lines.append(
            f"  {record.domain}: protection={record.declared_protection}, "
            f"authority={record.resolved_authority}, format={record.observed_format}, "
            f"availability={record.availability}, provider={record.recognized_provider}, "
            f"verification_age={record.verification_age}"
        )

    lines.append("")
    lines.append("State freshness:")
    domains = [
        "work-calendar", "work-comms", "work-projects", "work-boundary",
        "work-notes", "work-people", "work-performance", "work-sources",
    ]
    for domain in domains:
        path = _WORK_STATE_DIR / f"{domain}.md"
        if path.exists():
            fm = _read_frontmatter(path)
            last = _parse_dt(str(fm.get("last_updated", "")))
            age = _age_str(last)
            stale = _age_hours(last) > _DEFAULT_STALENESS_HOURS
            flag = " ⚠ STALE" if stale else ""
            lines.append(f"  {domain:<25} {age}{flag}")
        else:
            lines.append(f"  {domain:<25} ❌ missing — run /work refresh")

    lines.append("")
    lines.append("Policy:")
    bootstrap_done: Optional[bool] = None
    try:
        from lib.config_loader import load_config  # type: ignore[import]  # noqa: PLC0415
        profile = load_config("user_profile")
        privacy = profile.get("privacy", {})
        kw_count = len(privacy.get("redact_keywords", []))
        work_section = profile.get("work", {})
        bootstrap_done = bool(work_section.get("bootstrap_status", {}).get("completed"))
        lines.append(f"  redact_keywords:   {kw_count} keywords {'✅' if kw_count >= 3 else '⚠ run /work bootstrap'}")
        lines.append(f"  bootstrap:         {'✅ complete' if bootstrap_done else '⚠ not completed — run /work bootstrap'}")
    except Exception:
        lines.append("  Policy:            ⚠ could not read user_profile.yaml")

    # RD-13: Surface connector platform-skip staleness
    # Reads state/connectors/*_platform_skipped.json sentinels written by pipeline.py
    _sentinel_dir = _REPO_ROOT / "state" / "connectors"
    if _sentinel_dir.exists():
        _configured: Optional[set[str]] = None
        try:
            from lib.config_loader import load_config  # noqa: PLC0415
            _cfg = load_config("connectors", str(_CONFIG_DIR), strict=True)
            _configured = set((_cfg.get("connectors") or {}).keys())
        except Exception:
            pass
        _skipped_connectors: list[tuple[str, str, str, str, bool]] = []
        for sf in sorted(_sentinel_dir.glob("*_platform_skipped.json")):
            try:
                _data = json.loads(sf.read_text(encoding="utf-8"))
                _name = _data.get("connector", sf.stem.replace("_platform_skipped", ""))
                if _configured is not None and _name not in _configured:
                    continue
                _platform = _data.get("skipped_on_platform", "unknown")
                _run_on = ", ".join(_data.get("run_on", []))
                _skipped_at_str = _data.get("skipped_at", "")
                _skipped_at = _parse_dt(_skipped_at_str)
                _age = _age_str(_skipped_at) if _skipped_at else "unknown"
                _age_h = _age_hours(_skipped_at) if _skipped_at else 0
                _stale = _age_h > 36  # >36h is notable
                _skipped_connectors.append((_name, _platform, _run_on, _age, _stale))
            except Exception:
                pass
        if _skipped_connectors:
            lines.append("")
            lines.append("Platform-skipped connectors (cross-device sync info):")
            for _name, _platform, _run_on, _age, _stale in _skipped_connectors:
                _flag = " ⚠ stale — run on supported platform" if _stale else ""
                lines.append(
                    f"  ⚠ {_name}: skipped on {_platform} — "
                    f"runs on: {_run_on}; last skip {_age} ago{_flag}"
                )

    lines.append("  Hard separation:   required (§9); enforcement not tested by this diagnostic")
    lines.append("  Bridge schemas:    not checked by this diagnostic")

    _integrity = _find_integrity_issues(_WORK_STATE_DIR)
    lines.append("")
    if _integrity:
        lines.append("State integrity: ⚠ issues found")
        lines.extend(f"  {issue}" for issue in _integrity)
    else:
        lines.append("State integrity:   ✅ frontmatter parses, no doubled carriage returns")

    _blockers = _refresh_blockers(graph_ok, bootstrap_done)
    if _blockers:
        lines.append("")
        lines.append("Refresh blocked:")
        lines.extend(f"  ⛔ {b}" for b in _blockers)

    _consumer_text = _consumer_source_text()
    orphan_files: list[str] = []
    if _WORK_STATE_DIR.exists():
        for md_file in sorted(_WORK_STATE_DIR.glob("*.md")):
            if md_file.stem in _consumer_text:
                continue
            try:
                fm = _read_frontmatter(md_file)
                domain_key = str(fm.get("domain", "")).strip()
                if domain_key:
                    orphan_files.append(f"{md_file.name} (domain: {domain_key})")
            except Exception:
                pass

    if orphan_files:
        lines.append("")
        lines.append("⚠ Orphan state files (not consumed by any command):")
        for of in orphan_files:
            lines.append(f"  {of}")
        lines.append("  → Run `/work bootstrap import <file>` to migrate content into canonical domains.")
        lines.append("  → Or delete if no longer needed.")

    audit_path = _WORK_STATE_DIR / "work-audit.md"
    if audit_path.exists():
        # Rolling 7-day fallback count (§4.3)
        try:
            from datetime import timedelta as _timedelta  # noqa: PLC0415
            _cutoff = (datetime.now(timezone.utc) - _timedelta(days=7)).strftime("%Y-%m-%d")
            _fallback_7d = 0
            for _al in audit_path.read_text(encoding="utf-8").splitlines():
                if _al.startswith("[mcp-hybrid]") and "outcome: fallback" in _al:
                    _parts = _al.split("|", 2)
                    if len(_parts) >= 2:
                        _date = _parts[0].replace("[mcp-hybrid]", "").strip()
                        if _date >= _cutoff:
                            _fallback_7d += 1
            _fb_flag = " ⚠ HIGH — WorkIQ degraded" if _fallback_7d > 3 else ""
            lines.append(f"  Fallback 7d: {_fallback_7d}{_fb_flag}")
        except Exception:
            pass
        lines.append("")
        lines.append("Last loop runs:")
        try:
            audit_lines = audit_path.read_text(encoding="utf-8").strip().split("\n")
            for al in reversed(audit_lines[-5:]):
                if al.strip() and (al.startswith("|") or al.startswith("[")):
                    lines.append(f"  {al[:80]}")
        except Exception:
            pass

    schema_errors = _validate_work_state_schema()
    lines.append("")
    lines.append("State schema:")
    if schema_errors:
        lines.append(f"  ⚠ {len(schema_errors)} validation error(s):")
        for err in schema_errors[:5]:
            lines.append(f"    {err}")
    else:
        lines.append("  ✅ all present state files pass schema check")

    try:
        metrics = _collect_eval_metrics()
        lines.append("")
        lines.append("Operational metrics:")
        lines.append(f"  Decisions tracked:   {metrics.get('decisions_total', 0)} "
                     f"({metrics.get('decisions_open', 0)} open)")
        lines.append(f"  Open items:          {metrics.get('open_items_total', 0)}")
        lines.append(f"  Visibility events:   {metrics.get('visibility_events', 0)}")
        lines.append(f"  Refresh runs:        {metrics.get('refresh_runs', 0)}")
        days_boot = metrics.get("days_since_bootstrap", 0)
        if days_boot:
            lines.append(f"  Days since bootstrap:{days_boot}")
    except Exception:
        pass

    lines.append(_freshness_footer(["work-summary"]))
    if quality:
        lines.append(_quality_report())
    return "\n".join(lines)
