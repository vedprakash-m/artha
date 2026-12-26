"""
scripts/work_reader.py — Work OS read-path CLI (§3.8, §8.5).

Implements all read-path /work commands as a pure Python CLI.
Read commands use pre-computed state/work/*.md files, not connectors.
Produces terminal-ready output in under 2 seconds.

Commands:
  work          — Full work briefing (§2.1)
  pulse         — 30-second snapshot (§5.2)
  prep          — Meeting prep with readiness scoring (§7.9)
  sprint        — Delivery feasibility + project health (§7)
  health        — Connector + policy health diagnostics (§5.2)
  return        — Absence recovery (§2.2, window="4d" etc.)
  review-cycle       — Evidence assembly for review cycle (§7.6)
  review-cycle-prep  — Performance review preparation and manager feedback log (§7.6)
  people        — Person lookup from collaboration graph (§11)
  docs          — Recent work artifacts (§5.2)
  sources       — Data source registry lookup (§7.7)
  sources-add   — Register a new data source (§7.7)
  newsletter    — Team newsletter draft via Narrative Engine (§7.8)
  deck          — Leadership presentation content via Narrative Engine (§7.8)
  memo          — Status/decision/escalation memo via Narrative Engine (§7.10)
  talking-points — Meeting-ready talking points via Narrative Engine (§7.10)
  promo-case    — Promotion readiness assessment via Narrative Engine (§7.11)
  promo-narrative — Full promotion narrative draft, written to work-promo-narrative.md (§7.11)
  journey       — Project timeline from work-project-journeys.md (§7.11)
  live          — Live meeting assist — during-meeting context card (§7.4)
  day           — Bridge-safe personal+work composite daily view (§5.4)
  standup       — Daily standup scaffold: Done / Doing / Blocked / People (FR-32.4)
  plan          — Weekly plan with 3-I filter (FR-32.3)
  11            — 1:1 preparation card for a person (FR-32.6)
  ops           — Read the cached ops dashboard; `ops refresh` uses the add-on.

CLI:
  python scripts/work_reader.py --command work
  python scripts/work_reader.py --command :  # work: discovery menu
  python scripts/work_reader.py --command pulse
  python scripts/work_reader.py --command sprint
  python scripts/work_reader.py --command health
  python scripts/work_reader.py --command return --window 4d
  python scripts/work_reader.py --command people --query "Alice"
  python scripts/work_reader.py --command sources --query "velocity"
  python scripts/work_reader.py --command sources-add --url "https://example.com" --context "sprint velocity"
  python scripts/work_reader.py --command review-cycle-prep
  python scripts/work_reader.py --command newsletter --period "Week of March 25"
  python scripts/work_reader.py --command deck --topic "architecture review"
  python scripts/work_reader.py --command memo --weekly
  python scripts/work_reader.py --command talking-points --topic "sprint planning"
  python scripts/work_reader.py --command promo-case
  python scripts/work_reader.py --command promo-narrative
  python scripts/work_reader.py --command journey --project "MyProject"
  python scripts/work_reader.py --command live --meeting-id 'architecture review'
  python scripts/work_reader.py --command day

Rules (§3.8):
  1. Reads use cached state; dashboard refresh must be requested separately.
  2. Every output includes a data-freshness footer.
  3. If state is >18h old, emits staleness warning.
  4. If state files are missing, degrades gracefully.
  5. Never reads personal state (state/ root, not state/work/) — except /day
     which reads only state/bridge/work_load_pulse.json + state/audit.md.
"""
from __future__ import annotations

import argparse
import json
import logging
import re
import sys
from dataclasses import dataclass, field
from datetime import datetime, date, timezone, timedelta
from importlib.util import find_spec
from pathlib import Path
from typing import Any, Optional

log = logging.getLogger("artha.work_reader")

_SCRIPTS_DIR = Path(__file__).resolve().parent
_REPO_ROOT = _SCRIPTS_DIR.parent
_WORK_STATE_DIR = _REPO_ROOT / "state" / "work"
_CONFIG_DIR = _REPO_ROOT / "config"
_TOKENS_DIR = _REPO_ROOT / ".tokens"

_DEFAULT_STALENESS_HOURS = 18
_BORDER = "━" * 42

# Ensure scripts/ dir is on sys.path so subpackages (work.*) are importable
# regardless of the caller's working directory or invocation context.
if str(_SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(_SCRIPTS_DIR))

# ---------------------------------------------------------------------------
# Helpers — imported from work.helpers (Phase 3 decomposition)
# Kept as re-exports for backward compat and existing test imports
# ---------------------------------------------------------------------------
from work.helpers import (  # noqa: E402, F401
    _parse_dt, _age_str, _age_hours,
    _read_frontmatter, _read_body, _extract_section,
    _staleness_header, _freshness_footer,
    _quality_header, _path_age_str,
    _load_profile, _dfs_label, _boundary_label,
    _pre_answer_quality_gate,
)


# ---------------------------------------------------------------------------
# Quality gate — pure function, called before every read-path command
# ---------------------------------------------------------------------------

# ---------------------------------------------------------------------------
# Submodule re-exports — all implementations live in scripts/work/
# Backward-compatible facade: existing importers continue to work.
# ---------------------------------------------------------------------------

from work.briefing import (  # noqa: F401
    WorkBriefingConfig, _build_influence_map, _read_org_calendar_milestones,
    _build_briefing_config, cmd_work, cmd_pulse, cmd_sprint,
    _WORK_STATE_SCHEMA, _validate_work_state_schema, _collect_eval_metrics,
)


from work.health import (  # noqa: F401
    _SENIORITY_RANK, _EXEC_TIER_KEYWORDS, _seniority_tier,
    _assess_provider_tier, _build_degraded_mode_report,
    _extract_exec_visibility_signals, cmd_health,
)

# ---------------------------------------------------------------------------
# Decisions submodule re-exports (Phase 3)
# ---------------------------------------------------------------------------
from work.decisions import (  # noqa: F401
    _ensure_decisions_header, _append_to_file, cmd_decide,
)

# ---------------------------------------------------------------------------
# Discovery submodule re-exports (Phase 3)
# ---------------------------------------------------------------------------
from work.discovery import (  # noqa: F401
    cmd_people, cmd_docs, cmd_sources, cmd_sources_add,
    cmd_graph, cmd_incidents, cmd_repos, cmd_notes,
    cmd_products, cmd_products_add,
    _TRAJ_ICON, _TIER_NAMES,
)

# ---------------------------------------------------------------------------
# Meetings submodule re-exports (Phase 3)
# ---------------------------------------------------------------------------
from work.meetings import (  # noqa: F401
    _MeetingEntry, _parse_meeting_start_dt, _parse_today_meetings,
    _extract_carry_forward_items, _readiness_score, _detect_decision_drift,
    _PREREAD_SECTION, _load_preread_markers, cmd_live, cmd_prep, cmd_mark_preread,
)

# ---------------------------------------------------------------------------
# Career submodule re-exports (Phase 3)
# ---------------------------------------------------------------------------
from work.career import (  # noqa: F401
    cmd_return, cmd_review_cycle, cmd_review_cycle_prep, cmd_promo_case, cmd_journey,
)
from lib.private_overrides import private_override

# ---------------------------------------------------------------------------
# Narrative submodule re-exports (Phase 3)
# ---------------------------------------------------------------------------
from work.narrative import (  # noqa: F401
    cmd_newsletter, cmd_deck, cmd_memo, cmd_talking_points,
)

# ---------------------------------------------------------------------------
# cmd_day re-export (Phase 3) — placed after local def so import wins
# ---------------------------------------------------------------------------
from work.briefing import cmd_day  # noqa: F401

# ---------------------------------------------------------------------------
# Reflect submodule (Phase 1 — reflection loop)
# ---------------------------------------------------------------------------
from work.reflect import cmd_reflect  # noqa: F401

# ---------------------------------------------------------------------------
# Daily cadence submodule (FR-32 Phase 2 — standup, plan, 11)
# ---------------------------------------------------------------------------
from work.daily import cmd_standup, cmd_plan, cmd_11  # noqa: F401


def _set_state_dir(state_dir: Path) -> None:
    """Point the facade and its implementations at the same isolated Work root."""
    global _WORK_STATE_DIR
    _WORK_STATE_DIR = state_dir
    from work import briefing, career, daily, decisions, discovery, health, helpers, meetings, narrative, reflect

    for module in (briefing, career, daily, decisions, discovery, health, helpers, meetings, narrative, reflect):
        module._WORK_STATE_DIR = state_dir
    discovery._PRODUCTS_DIR = state_dir / "products"


# Commands that only list, write or already print the context.
_NO_PROGRAM_CONTEXT = {"menu", ":", "context", "findings", "reflect", "preread", "sources-add", "products-add",
                       "program-add", "program-end", "weekly-priorities"}


def _program_context() -> str:
    """Every Work command shows the same programs, from the one work map."""
    from work import helpers, work_map  # noqa: PLC0415
    try:
        return work_map.context(helpers._WORK_STATE_DIR)
    except Exception as exc:  # shown, so that a damaged map is never taken for "no programs"
        return f"\n⚠ Work map not readable: {exc}"


def _owner_program(name: str, role: str = "", *, end: bool = False) -> str:
    from work import helpers, work_map  # noqa: PLC0415
    return work_map.owner_change(name or "", role or "", end=end, work=helpers._WORK_STATE_DIR)


def _save_weekly_priorities(extra: list[str]) -> str:
    if extra != ["--ingest", "-"]:
        raise ValueError("send the JSON on stdin with --ingest -")
    try:
        import work.addon_program_note as program_note  # noqa: PLC0415
    except ModuleNotFoundError as exc:
        if exc.name != "work.addon_program_note":
            raise
        return "Weekly priorities add-on: not installed."
    from work import helpers  # noqa: PLC0415
    return program_note.save(sys.stdin.buffer.read(2_000_001).decode("utf-8"), helpers._WORK_STATE_DIR)


def _save_findings(extra: list[str]) -> str:
    if extra != ["--ingest", "-"]:
        raise ValueError("send the summary on stdin with --ingest -")
    from work import helpers, live_sources  # noqa: PLC0415
    return live_sources.save_findings(sys.stdin.buffer.read(100_001).decode("utf-8"), helpers._WORK_STATE_DIR)


def cmd_menu() -> str:
    """List all documented Work commands without reading state."""
    groups = {
        "Daily": {"", "refresh", "pulse", "health", "work-health", "standup"},
        "Meetings": {"prep", "live", "notes", "decide", "oof"},
        "Delivery": {"sprint", "return", "query", "code", "products", "scope"},
        "People": {"people", "review-cycle", "review-cycle-prep"},
        "Writing": {"docs", "newsletter", "deck", "memo", "talking-points", "promo-case", "journey", "weekly-priorities"},
        "Reflection and planning": {"reflect", "plan", "11"},
        "Data and setup": {"sources", "bootstrap", "remember"},
    }
    text = (_CONFIG_DIR / "commands.md").read_text(encoding="utf-8")
    entries = []
    for line in text.splitlines():
        match = re.match(r"^## `/work(?: ([^`]+))?` — (.+)$", line)
        if not match:
            continue
        suffix = match.group(1) or ""
        label = suffix.split("[", 1)[0].split("<", 1)[0].strip()
        if label.startswith("sources add"):
            label = "sources add"
        if label.startswith("promo-case --narrative"):
            label = "promo-case --narrative"
        group = next((group for group, commands in groups.items() if label and label.split()[0] in commands),
                     "Data and setup")
        if not label:
            group = "Daily"
        description = match.group(2)
        entries.append((group, label, suffix, description))
    output = [_BORDER, "WORK COMMANDS", _BORDER]
    for group in groups:
        selected = [entry for entry in entries if entry[0] == group]
        if not selected:
            continue
        output.append(group + ":")
        selected.sort(key=lambda entry: 0 if entry[1] == "refresh" else 1)
        for _, _, suffix, description in selected:
            output.append(f"work{(' ' + suffix) if suffix else ''} - {description}")
    return "\n".join(output)


# ---------------------------------------------------------------------------
# Ops Dashboard — read-path (cached snapshot)
# ---------------------------------------------------------------------------

def cmd_ops() -> str:
    """Display cached ops dashboard from state/work/ops-dashboard.md."""
    dash_path = _WORK_STATE_DIR / "ops-dashboard.md"
    if not dash_path.exists():
        if find_spec("work.addon_ops") is None:
            return "Ops dashboard add-on: not installed; no cached snapshot."
        return "⚠️ No ops dashboard found.\n\nRun `work ops refresh` to generate the first snapshot."

    text = dash_path.read_text(encoding="utf-8")

    # Check freshness from frontmatter last_updated field
    fm = _read_frontmatter(dash_path)
    last_updated_str = fm.get("last_updated", "") if fm else ""
    age_dt = _parse_dt(last_updated_str) if last_updated_str else None
    age_hrs = _age_hours(age_dt)
    if age_hrs > 24:
        header = f"⚠️ Dashboard is {age_hrs:.0f}h old — run `work ops refresh` for live data\n\n"
    else:
        header = ""

    return header + text


def _refresh_ops() -> str:
    try:
        import work.addon_ops as ops  # noqa: PLC0415
    except ModuleNotFoundError as exc:
        if exc.name != "work.addon_ops":
            raise
        return "Ops dashboard add-on: not installed."

    argv = sys.argv
    try:
        sys.argv = [argv[0], "--output", str(_WORK_STATE_DIR / "ops-dashboard.md")]
        ops.main()
    finally:
        sys.argv = argv
    return cmd_ops()


def _ops_command(extra: list[str]) -> str:
    if extra == ["refresh"]:
        return _refresh_ops()
    if extra:
        raise ValueError("use `work ops` to read the cache or `work ops refresh` to regenerate it")
    return cmd_ops()


# ---------------------------------------------------------------------------
# EA-3a: Consent gate helper
# ---------------------------------------------------------------------------

def _ext_agent_consent(
    agent_label: str,
    confirm_fn=None,  # callable() -> bool; if None, reads from stdin
) -> bool:
    """Ask the user to confirm before consulting an external agent.

    Returns True if the user confirms, False otherwise.
    """
    if confirm_fn is not None:
        return confirm_fn()
    try:
        import sys as _sys
        _sys.stdout.write(
            f"🤖 I can consult {agent_label} to help answer this. Proceed? [y/N] "
        )
        _sys.stdout.flush()
        answer = input().strip().lower()
        return answer in ("y", "yes")
    except (EOFError, KeyboardInterrupt):
        return False


# ---------------------------------------------------------------------------
# Main dispatch
# ---------------------------------------------------------------------------

def main(argv: Optional[list[str]] = None) -> int:
    global _WORK_STATE_DIR
    # Briefings contain emoji; a redirected/piped stdout on Windows defaults to cp1252 and would crash on print.
    for _stream in (sys.stdout, sys.stderr):
        try:
            _stream.reconfigure(encoding="utf-8", errors="replace")
        except (AttributeError, ValueError):
            pass
    parser = argparse.ArgumentParser(
        description="Artha Work OS — read-path command runner (§3.8, §8.5)"
    )
    aliases = private_override("work_command_aliases", {})
    aliases = {
        alias: command for alias, command in aliases.items()
        if command in ("review-cycle", "review-cycle-prep")
    } if isinstance(aliases, dict) else {}
    parser.add_argument(
        "--command", "-c",
        type=lambda command: aliases.get(command, command),
        choices=["work", "menu", ":", "pulse", "sprint", "health", "return", "review-cycle",
                 "review-cycle-prep", "review", "review-prep", "people", "docs", "sources", "sources-add",
                 "prep", "live", "newsletter", "deck", "memo", "talking-points",
                 "promo-case", "promo-narrative", "journey", "day", "decide",
                 "graph", "preread", "incidents", "repos", "notes",
                 "products", "products-add", "reflect", "ops",
                 "standup", "plan", "11", "context", "findings",
                 "program-add", "program-end", "weekly-priorities", "query", "code", "scope"],

        required=True,
        help="Work command to run",
    )
    parser.add_argument(
        "--window", "-w",
        default="1d",
        help="Window for /work return (e.g. 4d, 1w)",
    )
    parser.add_argument(
        "--query", "-q",
        default="",
        help="Query string for /work people or /work sources",
    )
    parser.add_argument(
        "--url",
        default="",
        help="URL for /work sources-add",
    )
    parser.add_argument(
        "--context",
        default="",
        help="Context/description for /work sources-add",
    )
    parser.add_argument(
        "--topic",
        default="",
        help="Topic for /work deck or /work talking-points",
    )
    parser.add_argument(
        "--period",
        default="",
        help="Period label for /work newsletter or /work memo (e.g. 'Week of March 25')",
    )
    parser.add_argument(
        "--weekly",
        action="store_true",
        default=False,
        help="Generate a weekly memo (/work memo --weekly)",
    )
    parser.add_argument(
        "--mode",
        default="",
        help="Mode for /work review-prep (e.g. 'calibration' — Phase 3)",
    )
    parser.add_argument(
        "--project",
        default="",
        help="Project filter for /work journey",
    )
    parser.add_argument(
        "--meeting-id",
        default="",
        dest="meeting_id",
        help="Meeting title or partial ID for /work live",
    )
    parser.add_argument(
        "--preread-id",
        default="",
        dest="preread_id",
        help="Meeting title or partial ID for /work preread",
    )
    parser.add_argument(
        "--decide-context",
        default="",
        dest="decide_context",
        help="Decision context for /work decide",
    )
    parser.add_argument(
        "--escalation-context",
        default="",
        dest="escalation_context",
        help="Escalation context for /work memo --escalation (Phase 3)",
    )
    parser.add_argument(
        "--decision-id",
        default="",
        dest="decision_id",
        help="Decision ID (D-NNN) for /work memo --decision (Phase 3)",
    )
    parser.add_argument(
        "--quality",
        action="store_true",
        default=False,
        help="Include per-domain quality scores (/work health --quality)",
    )
    parser.add_argument(
        "--state-dir",
        default=str(_WORK_STATE_DIR),
        help="Override state/work/ directory (for testing)",
    )
    parser.add_argument(
        "--extra",
        nargs="*",
        default=[],
        help="Sub-arguments passed to /work reflect (e.g. daily --force)",
    )
    parser.add_argument("--narrative", action="store_true", help="Full narrative for /work promo-case")
    args, unknown = parser.parse_known_args(argv)

    # Pass subcommand arguments via args.extra
    if unknown and args.command in ("reflect", "findings", "weekly-priorities", "ops", "query", "scope"):
        args.extra = (args.extra or []) + unknown
    elif unknown:
        parser.error(f"unrecognized arguments: {' '.join(unknown)}")

    # Allow test override of state dir
    if args.state_dir != str(_WORK_STATE_DIR):
        _set_state_dir(Path(args.state_dir))

    if args.command == "work" and not _WORK_STATE_DIR.is_dir():
        profile = _load_profile()
        settings = profile.get("work") or {}
        if not isinstance(settings, dict) or not (settings.get("employer") or settings.get("bootstrap_status")):
            print("Work setup is not complete. Type work bootstrap in your AI app before your first Work Briefing.")
            return 0

    dispatch = {
        "work": lambda: cmd_work(),
        "menu": cmd_menu,
        ":": cmd_menu,
        "pulse": lambda: cmd_pulse(),
        "sprint": lambda: cmd_sprint(),
        "health": lambda: cmd_health(quality=args.quality),
        "return": lambda: cmd_return(window=args.window),
        "review-cycle": lambda: cmd_review_cycle(),
        "review-cycle-prep": lambda: cmd_review_cycle_prep(mode=args.mode),
        "review": lambda: cmd_review_cycle(),
        "review-prep": lambda: cmd_review_cycle_prep(mode=args.mode),
        "people": lambda: cmd_people(query=args.query),
        "docs": lambda: cmd_docs(),
        "sources": lambda: cmd_sources(query=args.query),
        "sources-add": lambda: cmd_sources_add(url=args.url, context=args.context),
        "prep": lambda: cmd_prep(),
        "live": lambda: cmd_live(meeting_id=args.meeting_id),
        "newsletter": lambda: cmd_newsletter(period=args.period),
        "deck": lambda: cmd_deck(topic=args.topic),
        "memo": lambda: cmd_memo(
            period=args.period,
            weekly=args.weekly,
            escalation_context=args.escalation_context,
            decision_id=args.decision_id,
        ),
        "talking-points": lambda: cmd_talking_points(topic=args.topic),
        "promo-case": lambda: cmd_promo_case(narrative=args.narrative),
        "promo-narrative": lambda: cmd_promo_case(narrative=True),
        "journey": lambda: cmd_journey(project=args.project),
        "day": lambda: cmd_day(),
        "decide": lambda: cmd_decide(context=args.decide_context),
        "graph": lambda: cmd_graph(),
        "preread": lambda: cmd_mark_preread(meeting_id=args.preread_id),
        "incidents": lambda: cmd_incidents(),
        "repos": lambda: cmd_repos(),
        "notes": lambda: cmd_notes(meeting_id=args.meeting_id),
        "products": lambda: cmd_products(query=args.query),
        "products-add": lambda: cmd_products_add(name=args.query, layer=args.topic, team=args.context),
        "reflect": lambda: cmd_reflect(args),
        "ops": lambda: _ops_command(args.extra),
        # FR-32 Phase 2 — daily cadence (thin dispatch, §3.5 Pattern 2)
        "standup": lambda: cmd_standup(fmt="teams" if args.query == "teams" else "default"),
        "plan": lambda: cmd_plan(),
        "11": lambda: cmd_11(person=args.query),
        "context": lambda: _program_context() or "The work map is empty: run work refresh.",
        "scope": lambda: (
            "Editing ownership areas and viewing their history are not available in the terminal. "
            "Use work program-add or work program-end to update the program map."
            if args.extra else _program_context() or "No Work programs yet. Use work program-add to add one."
        ),
        "query": lambda: ("Work query execution requires a configured query runner. "
                          "Use work sources for saved sources or work refresh for configured map queries."),
        "code": lambda: ("Work code search requires a code-search server in your AI client. "
                         "Configure it in .vscode/mcp.json, or use work sources for saved resources."),
        "findings": lambda: _save_findings(args.extra),
        "weekly-priorities": lambda: _save_weekly_priorities(args.extra),
        "program-add": lambda: _owner_program(args.query, args.context),
        "program-end": lambda: _owner_program(args.query, end=True),
    }

    # ── EAR-8: Agent Fleet Heartbeat (preflight, non-blocking) ───────────
    _fleet_alerts_header: str = ""
    try:
        from lib.agent_registry import AgentRegistry as _AgentRegistry  # noqa: PLC0415
        from lib.agent_health import AgentHeartbeat as _AgentHeartbeat  # noqa: PLC0415
        _hb_reg = _AgentRegistry.load(str(_REPO_ROOT / "config"))
        _hb_alerts = _AgentHeartbeat(_hb_reg).check()
        if _hb_alerts:
            _alert_lines = "\n".join(a.format_line() for a in _hb_alerts)
            _fleet_alerts_header = f"\n§ Agent Fleet Health\n{_alert_lines}\n"
    except Exception:
        pass  # Non-blocking — never prevent work command

    # ── AR-9 External Agent Routing Gate ──────────────────────────────────
    # When a text query is provided (--query / --topic / --meeting-id), and
    # the external agent routing feature is enabled, probe the agent router.
    # If a match is found and the user consents, the pre-invocation pipeline
    # runs (compose prompt) and outputs a delegation block.  The LLM agent
    # bridges to runSubagent, then calls agent_manager.py delegate for
    # post-invocation (verify + integrate + cache + health).
    # Non-blocking: failures are logged but never prevent the normal command.
    _routing_header: str = ""
    _effective_query = args.query or args.topic or args.meeting_id or ""
    if _effective_query:
        try:
            import sys as _sys
            _lib_dir = str(Path(__file__).resolve().parent)
            if _lib_dir not in _sys.path:
                _sys.path.insert(0, _lib_dir)
            from lib.config_loader import load_config as _load_config  # noqa: PLC0415
            _cfg = _load_config("artha_config")
            _ext_cfg = (
                _cfg.get("harness", {})
                .get("agentic", {})
                .get("external_agents", {})
            )
            _routing_ok = (
                _ext_cfg.get("enabled", False)
                and _ext_cfg.get("routing", {}).get("enabled", True)
            )
            if _routing_ok:
                from lib.agent_registry import AgentRegistry  # noqa: PLC0415
                from lib.agent_router import AgentRouter       # noqa: PLC0415
                _reg = AgentRegistry.load(str(_REPO_ROOT / "config"))
                _cache_dir = str(_REPO_ROOT / "tmp" / "ext-agent-cache")
                _router = AgentRouter(_reg, _cache_dir)
                _route_result = _router.route(_effective_query)
                # EAR-12: Detect and persist user corrections (fire-and-forget)
                if _route_result.match:
                    try:
                        from lib.correction_tracker import CorrectionTracker as _CorrT  # noqa: PLC0415
                        _corr = _CorrT.detect_correction(_effective_query)
                        if _corr:
                            _CorrT(_route_result.match.agent_name).save_correction(_corr)
                    except Exception:
                        pass
                # EA-15a: read burn_in flag from config
                _burn_in: bool = bool(_ext_cfg.get("burn_in", False))
                _invocation_enabled: bool = bool(
                    _ext_cfg.get("invocation", {}).get("enabled", True)
                )
                if _route_result.match:
                    _m = _route_result.match
                    # Resolve full agent object from registry (RoutingMatch only stores agent_name)
                    _agent_obj = _reg.get(_m.agent_name)
                    _agent_label = getattr(_agent_obj, "label", _m.agent_name)
                    _auto = getattr(_agent_obj, "invocation", None) if _agent_obj else None
                    _auto_dispatch = (
                        getattr(_auto, "auto_dispatch", False) if _auto else False
                    )
                    # EA-3a: Consent gate — ask user to confirm before dispatching
                    if not _auto_dispatch:
                        _confirmed = _ext_agent_consent(
                            agent_label=_agent_label,
                            confirm_fn=None,  # uses stdin in production
                        )
                        if _confirmed:
                            _auto_dispatch = True

                    # ── Pre-invocation pipeline: compose delegation prompt ──
                    _delegation_prompt: str = ""
                    if _auto_dispatch and _invocation_enabled and _agent_obj:
                        try:
                            from lib.prompt_composer import PromptComposer  # noqa: PLC0415
                            # R-7: Collect context fragments from knowledge/ files
                            _knowledge_dir = _REPO_ROOT / "knowledge"
                            _context_frags: list[tuple[str, str | None]] = []
                            if _knowledge_dir.is_dir():
                                for _kb_file in sorted(_knowledge_dir.glob("*.md")):
                                    try:
                                        _kb_text = _kb_file.read_text(encoding="utf-8")[:2000]
                                        if _kb_text.strip():
                                            _context_frags.append((_kb_text, str(_kb_file.name)))
                                    except OSError:
                                        pass
                            _composer = PromptComposer(_agent_obj)
                            _composition = _composer.compose(
                                query=_effective_query,
                                context_fragments=_context_frags,
                            )
                            if _composition.injection_detected:
                                log.warning("AR-9: injection detected in composed prompt — delegation blocked")
                                _auto_dispatch = False
                            else:
                                _delegation_prompt = _composition.prompt
                        except Exception as _ce:
                            log.debug("AR-9 compose error (non-blocking): %s", _ce)

                    # Build routing header
                    _debug_tag = "[DEBUG] " if _burn_in else ""
                    _label_line = (
                        f"\n> {_debug_tag}📡 **External Agent Match** — {_agent_label}\n"
                        if not _burn_in
                        else f"\n> [DEBUG] External Agent: {_agent_label}\n"
                    )
                    _conf_line = f"> Confidence: {_m.confidence:.2f} | Topic: {', '.join(_m.matched_keywords[:3])}\n"
                    if _auto_dispatch and _delegation_prompt:
                        _status_line = (
                            f"> ⚡ Delegation ready — call `runSubagent` with agent "
                            f"`{_m.agent_name}`, then verify via:\n"
                            f">   `python scripts/agent_manager.py delegate "
                            f"--agent {_m.agent_name} --query \"{_effective_query}\"`\n"
                        )
                        _prompt_block = (
                            f"> ─────────────────────────────────────────\n"
                            f"> **Delegation Prompt** (pass to runSubagent):\n"
                            f">\n"
                        )
                        # Indent each line of the prompt under blockquote
                        for _pline in _delegation_prompt.splitlines():
                            _prompt_block += f"> {_pline}\n"
                        _prompt_block += f"> ─────────────────────────────────────────\n"
                        _routing_header = _label_line + _conf_line + _status_line + _prompt_block
                    elif _auto_dispatch:
                        _routing_header = (
                            _label_line + _conf_line
                            + f"> ⚡ Auto-dispatching…\n"
                            + f"> ─────────────────────────────────────────\n"
                        )
                    else:
                        _routing_header = (
                            _label_line + _conf_line
                            + f"> ℹ️  Route available — re-run with --query to consult this expert\n"
                            + f"> ─────────────────────────────────────────\n"
                        )
                    # EA-9 observability: routing_decision metric + EXT_AGENT_ROUTED audit (fire-and-forget)
                    try:
                        from lib.metrics_collection import write_routing_decision as _wrm  # noqa: PLC0415
                        from lib.ext_agent_audit import write_ext_agent_event as _wae  # noqa: PLC0415
                        _wrm(
                            matched_agent=_m.agent_name,
                            dispatched=_auto_dispatch,
                            confidence=_m.confidence,
                            matched_keywords=_m.matched_keywords,
                            routing_ms=_route_result.routing_ms,
                        )
                        _wae(
                            "EXT_AGENT_ROUTED",
                            _m.agent_name,
                            f"confidence={_m.confidence:.2f} "
                            f"keywords={','.join(_m.matched_keywords[:3])} "
                            f"auto_dispatch={_auto_dispatch}",
                        )
                    except Exception:  # pragma: no cover
                        pass
        except Exception as _re:
            log.debug("AR-9 routing gate error (non-blocking): %s", _re)

    try:
        output = dispatch[args.command]()
        if _fleet_alerts_header:
            print(_fleet_alerts_header)
        if _routing_header:
            print(_routing_header)
        print(output)
        if args.command not in _NO_PROGRAM_CONTEXT:
            print(_program_context())
        return 0
    except Exception as exc:
        if args.command == "reflect":
            from work.reflect_ingest import IngestError
            if isinstance(exc, IngestError):
                print(f"/work reflect refused the input: {exc}", file=sys.stderr)
                return 1
        if type(exc).__name__ in {"WorkPrivacyBlocked", "WorkPublicationBlocked"}:
            # Expected guard refusal: one actionable message, no stack trace.
            print(f"/work {args.command} refused by the Work privacy guard: {exc}", file=sys.stderr)
            if "drift" in str(exc).lower():
                print(
                    "Work state changed outside journaled publication. Nothing was written. In an owner "
                    "terminal, from scripts/: python -m catchup_core.checkpoint_cli "
                    "work-privacy-reconcile-preview --details, then work-privacy-reconcile --sha256 "
                    "<digest> --reviewed. Never edit state/work with file tools.",
                    file=sys.stderr,
                )
            log.debug("work_reader command refused: %s", exc, exc_info=True)
            return 1
        print(f"Error running /work {args.command}: {exc}", file=sys.stderr)
        if isinstance(exc, ValueError) and args.command in ("findings", "weekly-priorities", "program-add", "program-end"):
            return 1  # missing input: the message says what to send
        log.exception("work_reader command failed: %s", exc)
        return 1


if __name__ == "__main__":
    sys.exit(main())