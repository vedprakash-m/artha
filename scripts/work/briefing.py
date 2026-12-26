"""scripts/work/briefing.py — Work OS daily briefing, pulse, sprint health.

Extracted from work_reader.py (TD-2 decomposition, Phase 3).
Contains: WorkBriefingConfig, cmd_work, cmd_pulse, cmd_sprint, cmd_day,
and supporting helpers (_build_influence_map, _read_org_calendar_milestones,
_build_briefing_config, _validate_work_state_schema, _collect_eval_metrics).

All public names are re-exported from work_reader.py for backward compatibility.

"""
from __future__ import annotations

import re
import json
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

# ---------------------------------------------------------------------------
# Path constants — each submodule defines its own so _inject_state_dir in
# tests can patch this module's _WORK_STATE_DIR directly.
# ---------------------------------------------------------------------------
_SCRIPTS_DIR = Path(__file__).resolve().parent.parent
_REPO_ROOT = _SCRIPTS_DIR.parent
_WORK_STATE_DIR = _REPO_ROOT / "state" / "work"
_ACTIONS_FILE = _REPO_ROOT / "tmp" / "work_actions.json"

_DEFAULT_STALENESS_HOURS = 18
_BORDER = "━" * 42

# ---------------------------------------------------------------------------
# Helpers — imported from work.helpers
# ---------------------------------------------------------------------------
from work.helpers import (  # noqa: E402
    _parse_dt, _age_str, _age_hours,
    _read_frontmatter, _read_body, _extract_section,
    _staleness_header, _freshness_footer,
    _load_profile, _dfs_label, _boundary_label,
    _pre_answer_quality_gate, _program_structure_filename,
)
from work.identifiers import background_agent_id, background_agent_label, review_milestone_type


# ---------------------------------------------------------------------------
# WorkBriefingConfig — adaptive briefing rules
# ---------------------------------------------------------------------------

@dataclass
class WorkBriefingConfig:
    flash_mode: bool = False                  # WB-1: suppress verbose output
    sprint_deadline_approaching: bool = False  # WB-3: sprint deadline ≤3 days
    promo_season_alert: bool = False           # WB-5: Promo nomination within alert window
    all_clear: bool = False                   # WB-6: no alerts, all data fresh

    def __post_init__(self) -> None:
        setattr(self, f"{review_milestone_type()}_season_alert", False)


def _build_influence_map() -> str:
    """
    Build a stakeholder influence map from visibility events in work-people.md.
    Returns a formatted section string for inclusion in review-prep output.
    Phase 3, §7.6.
    """
    people_path = _WORK_STATE_DIR / "work-people.md"
    if not people_path.exists():
        return ""
    try:
        body = _read_body(people_path)
        vis_events: list[dict[str, str]] = []
        in_vis = False
        for line in body.split("\n"):
            if line.startswith("## Visibility Events"):
                in_vis = True
                continue
            if in_vis and line.startswith("## "):
                in_vis = False
            if in_vis and line.startswith("| ") and "---" not in line and "Date" not in line:
                cols = [c.strip() for c in line.split("|") if c.strip()]
                if len(cols) >= 4:
                    vis_events.append({
                        "date": cols[0],
                        "stakeholder": cols[1],
                        "event_type": cols[2],
                        "context": cols[3],
                    })

        if not vis_events:
            return ""

        # Aggregate by stakeholder
        from collections import Counter  # noqa: PLC0415
        stakeholder_counts: Counter[str] = Counter(ev["stakeholder"] for ev in vis_events)
        most_recent_by_stakeholder: dict[str, str] = {}
        for ev in vis_events:
            s = ev["stakeholder"]
            if s not in most_recent_by_stakeholder or ev["date"] > most_recent_by_stakeholder[s]:
                most_recent_by_stakeholder[s] = ev["date"]

        lines = ["Stakeholder Influence Map (§7.6):"]
        lines.append(f"  {len(vis_events)} visibility events | {len(stakeholder_counts)} unique stakeholders")
        lines.append("")
        lines.append("  | Stakeholder | Events | Most Recent | Coverage |")
        lines.append("  | --- | --- | --- | --- |")
        for s, count in stakeholder_counts.most_common(8):
            last_date = most_recent_by_stakeholder.get(s, "—")
            # Evidence gap: no visibility in last 90 days
            try:
                from datetime import timedelta  # noqa: PLC0415
                last_dt = datetime.fromisoformat(last_date.replace("Z", "+00:00"))
                if last_dt.tzinfo is None:
                    last_dt = last_dt.replace(tzinfo=timezone.utc)
                gap_flag = "⚠ stale" if (datetime.now(timezone.utc) - last_dt).days > 90 else "✅ active"
            except (ValueError, TypeError):
                gap_flag = "—"
            lines.append(f"  | {s} | {count} | {last_date} | {gap_flag} |")

        # Evidence gap recommendations
        stale_stakeholders = []
        for s, last_date in most_recent_by_stakeholder.items():
            try:
                last_dt = datetime.fromisoformat(last_date.replace("Z", "+00:00"))
                if last_dt.tzinfo is None:
                    last_dt = last_dt.replace(tzinfo=timezone.utc)
                if (datetime.now(timezone.utc) - last_dt).days > 90:
                    stale_stakeholders.append(s)
            except (ValueError, TypeError):
                pass

        if stale_stakeholders:
            lines.append("")
            lines.append("  Evidence Gap Recommendations:")
            for s in stale_stakeholders[:3]:
                lines.append(
                    f"  - **{s}** has not engaged recently — consider inviting to a design review or key presentation"
                )

        return "\n".join(lines)
    except Exception:
        return ""


def _read_org_calendar_milestones() -> list[dict[str, Any]]:
    """Parse the Milestone Schedule table from work-org-calendar.md."""
    path = _WORK_STATE_DIR / "work-org-calendar.md"
    if not path.exists():
        return []
    milestones: list[dict[str, Any]] = []
    try:
        text = path.read_text(encoding="utf-8")
        # Parse table rows: | Type | Date | Alert Lead (days) | Notes | Period |
        for line in text.splitlines():
            if not line.startswith("|") or "---" in line or "Type" in line:
                continue
            cols = [c.strip() for c in line.split("|") if c.strip()]
            if len(cols) >= 3:
                try:
                    alert_lead = int(cols[2].split()[0]) if cols[2].strip() else 30
                except (ValueError, IndexError):
                    alert_lead = 30
                milestones.append({
                    "type": cols[0].lower(),
                    "date": cols[1],
                    "alert_lead": alert_lead,
                    "notes": cols[3] if len(cols) > 3 else "",
                    "period": cols[4] if len(cols) > 4 else "",
                })
    except Exception:
        pass
    return milestones


def _build_briefing_config(
    profile: dict[str, Any],
    summary_fm: dict[str, Any],
    proj_fm: dict[str, Any],
    cal_fm: dict[str, Any],
) -> WorkBriefingConfig:
    """
    Derive the adaptive briefing configuration from profile + frontmatter state.
    Rules:
      WB-1: work.briefing_format == "flash" in user_profile.yaml
      WB-3: nearest sprint deadline within 72 hours
      WB-4: review submission milestone within alert_lead days (org-calendar)
      WB-5: promo_nomination milestone within alert_lead days (org-calendar)
      WB-6: no blocked items, no action-required comms, staleness < 18h
    """
    cfg = WorkBriefingConfig()

    # WB-1: flash format
    work_section = profile.get("work") or {}
    if str(work_section.get("briefing_format", "")).lower() == "flash":
        cfg.flash_mode = True

    # WB-3: sprint deadline approaching (≤3 days)
    try:
        deadline_str = (
            proj_fm.get("sprint_deadline")
            or proj_fm.get("next_deadline")
            or summary_fm.get("sprint_deadline")
        )
        if deadline_str:
            dl = datetime.fromisoformat(str(deadline_str).replace("Z", "+00:00"))
            if dl.tzinfo is None:
                dl = dl.replace(tzinfo=timezone.utc)
            days_to_deadline = (dl - datetime.now(timezone.utc)).days
            if 0 <= days_to_deadline <= 3:
                cfg.sprint_deadline_approaching = True
    except Exception:
        pass

    # WB-4 / WB-5: org-calendar-driven seasonal alerts
    try:
        milestones = _read_org_calendar_milestones()
        today_utc = datetime.now(timezone.utc).date()
        for ms in milestones:
            try:
                ms_date = datetime.fromisoformat(ms["date"]).date()
                days_until = (ms_date - today_utc).days
                alert_lead = int(ms.get("alert_lead", 30))
                if 0 <= days_until <= alert_lead:
                    ms_type = ms["type"]
                    review_type = review_milestone_type()
                    if review_type in ms_type:
                        setattr(cfg, f"{review_type}_season_alert", True)
                    if "promo" in ms_type or "nomination" in ms_type:
                        cfg.promo_season_alert = True
            except (ValueError, TypeError):
                pass
    except Exception:
        pass

    # WB-6: all-clear — no alerts and data is fresh
    try:
        blocked = int(summary_fm.get("blocked_items") or proj_fm.get("blocked_count") or 0)
        action_required = int(summary_fm.get("action_required_count") or 0)
        stale = _age_hours(_parse_dt(str(summary_fm.get("last_updated") or ""))) > _DEFAULT_STALENESS_HOURS
        if blocked == 0 and action_required == 0 and not stale:
            cfg.all_clear = True
    except Exception:
        pass

    return cfg


# ---------------------------------------------------------------------------
# Command: /work — full briefing
# ---------------------------------------------------------------------------

def _workiq_display_section(workiq_blocks: Any = None, workiq_gaps: Any = None) -> str:
    """Render same-refresh WorkIQ display blocks; never persisted or parsed."""
    blocks = list(workiq_blocks or [])
    gaps = [str(g) for g in (workiq_gaps or [])]
    if not blocks and not gaps:
        return ""
    lines = ["", "WorkIQ (display only — this refresh, coverage unverified)"]
    for block in blocks:
        lines.append(f"- {block.surface} [{block.status}, {block.coverage}]: {block.content}")
        for gap in block.gaps:
            lines.append(f"  gap: {gap}")
    for gap in gaps:
        lines.append(f"- gap: {gap}")
    return "\n".join(lines)


def _open_actions_section(summary: dict[str, Any]) -> str:
    """Render journaled optional-provider availability without suggesting a futile retry."""
    provider_names = summary.get("providers_used")
    degraded = summary.get("degraded_providers") or []
    degraded = [str(value).lower() for value in degraded] if isinstance(degraded, list) else []
    available = [str(value).lower() for value in provider_names] if isinstance(provider_names, list) else []
    agent = background_agent_id()

    def is_provider(value: str) -> bool:
        return value.startswith((agent, "workiq"))
    usable = any(
        is_provider(value) and not any(
            value == bad or value.startswith(bad + "(") or bad.startswith(value + "_")
            for bad in degraded
        ) for value in available
    ) if isinstance(provider_names, list) else None
    if usable is None and any(is_provider(value) for value in degraded):
        usable = False
    try:
        data = json.loads(_ACTIONS_FILE.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        data = None
    if isinstance(data, dict):
        stamp = data.get("fetched_at") or data.get("last_updated") or data.get("generated_at")
        actions = data.get("actions")
        if isinstance(actions, list) and stamp:
            age = _age_hours(_parse_dt(str(stamp)))
            if age <= 24:
                lines = [f"§ My Open Actions [{len(actions)} total]"]
                if not actions:
                    lines.append("✅ No open actions found in last 7 days")
                for action in actions:
                    if isinstance(action, dict):
                        label = action.get("action") or action.get("title") or action.get("summary")
                        if label:
                            lines.append(f"- {label}")
                return "\n".join(lines)
    message = "The transcript-derived list is missing or stale."
    if usable is False:
        specific = [value for value in degraded if is_provider(value)]
        label = background_agent_label()
        provider = label if specific and all(value.startswith(agent) for value in specific) else (
            "WorkIQ" if specific and all(value.startswith("workiq") for value in specific) else f"{label}/WorkIQ"
        )
        message += f" {provider} provider unavailable."
    elif usable is True:
        message += " To update it, run work refresh."
    else:
        message += " Transcript provider availability is unknown."
    return "§ My Open Actions\n" + message


def _question_link_section() -> str:
    try:
        import work.addon_question_link as link
        return link.section(_WORK_STATE_DIR)
    except ModuleNotFoundError as exc:
        if exc.name == "work.addon_question_link":
            return "\nQuestion link: not installed.\n"
        return "\nQuestion link: unavailable.\n"
    except Exception:
        return "\nQuestion link: unavailable.\n"


def cmd_work(workiq_blocks: Any = None, workiq_gaps: Any = None) -> str:
    """Full work briefing (§2.1). Reads all work state files."""
    lines = []
    summary_fm = _read_frontmatter(_WORK_STATE_DIR / "work-summary.md")
    cal_fm = _read_frontmatter(_WORK_STATE_DIR / "work-calendar.md")
    comms_fm = _read_frontmatter(_WORK_STATE_DIR / "work-comms.md")
    proj_fm = _read_frontmatter(_WORK_STATE_DIR / "work-projects.md")
    boundary_fm = _read_frontmatter(_WORK_STATE_DIR / "work-boundary.md")

    # Quality gate — prepend caveats, never blocks execution
    try:
        _verdict, _caveats = _pre_answer_quality_gate([
            ("calendar", _WORK_STATE_DIR / "work-calendar.md", "calendar"),
            ("comms",    _WORK_STATE_DIR / "work-comms.md",    "comms"),
            ("projects", _WORK_STATE_DIR / "work-projects.md", "default"),
            ("boundary", _WORK_STATE_DIR / "work-boundary.md", "default"),
        ])
        for _caveat in _caveats.values():
            lines.append(_caveat)
    except Exception:
        pass

    profile = _load_profile()
    cfg = _build_briefing_config(profile, summary_fm, proj_fm, cal_fm)

    # WB-1: flash mode — return pulse-only output
    workiq_section = _workiq_display_section(workiq_blocks, workiq_gaps)
    if cfg.flash_mode:
        return cmd_pulse() + (workiq_section + "\n" if workiq_section else "") + _open_actions_section(summary_fm)

    # Phase 3 §8.7: auto-refresh-on-stale advisory (opt-in)
    try:
        work_refresh = profile.get("work", {}).get("refresh", {})
        if work_refresh.get("auto_refresh_on_stale", False):
            _KEY_DOMAINS = ["work-summary", "work-calendar", "work-comms", "work-projects"]
            stale_domains = []
            for _domain in _KEY_DOMAINS:
                _fm = _read_frontmatter(_WORK_STATE_DIR / f"{_domain}.md")
                if _age_hours(_parse_dt(str(_fm.get("last_updated", "")))) > _DEFAULT_STALENESS_HOURS:
                    stale_domains.append(_domain)
            if len(stale_domains) >= 2:
                lines.append(
                    f"⚠ AUTO-REFRESH ADVISORY: {len(stale_domains)} domains stale "
                    f"({', '.join(d.replace('work-', '') for d in stale_domains[:3])}) — "
                    "run `/work refresh` to update all domains\n"
                )
    except Exception:
        pass

    # Staleness check
    stale_warn = _staleness_header(summary_fm)
    if stale_warn:
        lines.append(stale_warn)

    lines.append(_BORDER)
    lines.append("WORK OS")
    lines.append(_BORDER)

    # WB-3: sprint deadline within 3 days — lead with sprint section
    if cfg.sprint_deadline_approaching:
        dfs = summary_fm.get("delivery_feasibility_score") or proj_fm.get("delivery_feasibility_score")
        active = int(summary_fm.get("active_items") or proj_fm.get("active_count") or 0)
        blocked = int(summary_fm.get("blocked_items") or proj_fm.get("blocked_count") or 0)
        deadline_str = (
            proj_fm.get("sprint_deadline")
            or proj_fm.get("next_deadline")
            or summary_fm.get("sprint_deadline")
            or "—"
        )
        blocked_str = f", {blocked} blocked 🔴" if blocked else ""
        dfs_str = f" — DFS {_dfs_label(dfs)}" if dfs is not None else ""
        lines.append(f"⚠ SPRINT DEADLINE APPROACHING: {deadline_str}")
        lines.append(f"- Sprint: {active} active{blocked_str}{dfs_str}")
        lines.append("")

    # Calendar
    meetings = int(cal_fm.get("meetings_today") or 0)
    hours = float(cal_fm.get("hours_today") or 0.0)
    conflicts = int(cal_fm.get("conflicts") or 0)
    after_hours = int(cal_fm.get("after_hours_events") or 0)
    b2b = int(cal_fm.get("back_to_back_count") or 0)

    cal_body = _read_body(_WORK_STATE_DIR / "work-calendar.md")
    today_section = _extract_section(cal_body, "Today")

    if meetings:
        conflict_str = f", {conflicts} conflict{'s' if conflicts != 1 else ''}" if conflicts else ""
        b2b_str = f", {b2b} back-to-back" if b2b else ""
        lines.append(f"- {meetings} meetings today, {hours:.1f}h blocked{conflict_str}{b2b_str}")
    else:
        lines.append("- Calendar: no meetings loaded (run /work refresh)")

    # Comms
    action_required = int(comms_fm.get("action_required_count") or 0)
    oldest_age = comms_fm.get("oldest_action_required_age_hours")
    if action_required:
        age_str = f", oldest {int(oldest_age or 0)}h" if oldest_age and int(oldest_age) > 0 else ""
        lines.append(f"- {action_required} work comm{'s' if action_required != 1 else ''} need response{age_str}")
    else:
        lines.append("- Comms: no action items (or run /work refresh)")

    # Projects / DFS
    dfs = summary_fm.get("delivery_feasibility_score") or proj_fm.get("delivery_feasibility_score")
    active = int(summary_fm.get("active_items") or proj_fm.get("active_count") or 0)
    blocked = int(summary_fm.get("blocked_items") or proj_fm.get("blocked_count") or 0)
    if active or blocked or dfs is not None:
        blocked_str = f", {blocked} blocked 🔴" if blocked else ""
        dfs_str = f" — DFS {_dfs_label(dfs)}" if dfs is not None else ""
        lines.append(f"- Sprint: {active} active{blocked_str}{dfs_str}")
    else:
        proj_body = _read_body(_WORK_STATE_DIR / "work-projects.md")
        active_projects = [
            l.strip() for l in proj_body.split("\n")
            if l.startswith("## ") and "Status: active" not in l
        ]
        if active_projects:
            lines.append(f"- Projects: {', '.join(p.strip('#').strip() for p in active_projects[:3])}")

    # Boundary
    b_score = boundary_fm.get("boundary_score")
    if b_score is not None:
        b_label = _boundary_label(b_score)
        ah_str = f" ({after_hours} after-hours)" if after_hours else ""
        lines.append(f"- Boundary: {b_label}{ah_str}")
    elif after_hours:
        lines.append(f"- Boundary: {after_hours} after-hours meetings today")

    # Recommended next move
    try:
        from work import work_map
        open_work = work_map.attention(_WORK_STATE_DIR)
    except Exception as exc:
        open_work = f"work map not readable: {exc}"
    lines.append("")
    if blocked:
        lines.append("→ Recommended: unblock the blocked sprint item before EOD")
    elif b_score is not None and b_score < 60:
        lines.append("→ Recommended: protect focus time — boundary score is at-risk")
    elif conflicts:
        lines.append("→ Recommended: resolve the meeting conflict")
    elif action_required:
        lines.append("→ Recommended: respond to the oldest pending work comm")
    else:
        lines.append(f"→ No urgent mail or meetings; {open_work}" if open_work
                     else "→ All clear — consider a focused work block")

    # WB-6: all-clear shortcut — no alerts + fresh data → compact one-liner
    if cfg.all_clear and not blocked and not action_required and not conflicts and not open_work:
        meetings_str = (
            f"{meetings} meeting{'s' if meetings != 1 else ''} today"
            if meetings else "no meetings loaded"
        )
        return f"✅ Work OS all clear — {meetings_str}, no action items.\n" + (
            workiq_section + "\n" if workiq_section else ""
        ) + _freshness_footer(["work-summary", "work-calendar", "work-comms", "work-projects"]) + (
            "\n" + _open_actions_section(summary_fm) + "\n"
        ) + _question_link_section()

    if workiq_section:
        lines.append(workiq_section)
    lines.append("")
    # Reflection Loop status nudge (FW-19) — shows "weekly review due" on Fridays
    try:
        review_footer = reflect_status_footer(_WORK_STATE_DIR)
        if review_footer:
            lines.append(review_footer.rstrip())
    except Exception:
        pass  # non-blocking — reflection footer is advisory only
    lines.append(_freshness_footer(["work-summary", "work-calendar", "work-comms", "work-projects"]))
    lines.append(_open_actions_section(summary_fm))
    lines.append(_question_link_section())
    return "\n".join(lines)


# ---------------------------------------------------------------------------
# Command: /work pulse — 30-second snapshot
# ---------------------------------------------------------------------------

def _program_health_oneliner() -> str:
    """Read program health from the work map or the legacy metrics file."""
    try:
        from work import work_map
        if line := work_map.health_line(_WORK_STATE_DIR):
            return line
    except Exception as exc:
        return f"⚠ Work map not readable: {exc}"
    legacy_path = _WORK_STATE_DIR / _program_structure_filename()
    if not legacy_path.exists():
        return ""
    try:
        body = _read_body(legacy_path)
        posture = ""
        red = yellow = green = 0
        for line in body.split("\n"):
            if "Overall Program Risk Posture" in line:
                m = re.search(r":\s*\S*\s*(\w+(?:[- ]\w+)?)", line)
                if m:
                    posture = m.group(1).strip()
            elif line.startswith("| ") and "Red" in line and "|" in line:
                m = re.search(r"\|\s*(\d+)\s*\|", line.split("Red")[1])
                if m:
                    red = int(m.group(1))
            elif line.startswith("| ") and "Yellow" in line and "|" in line:
                m = re.search(r"\|\s*(\d+)\s*\|", line.split("Yellow")[1])
                if m:
                    yellow = int(m.group(1))
            elif line.startswith("| ") and "Green" in line and "|" in line:
                m = re.search(r"\|\s*(\d+)\s*\|", line.split("Green")[1])
                if m:
                    green = int(m.group(1))
        if posture:
            return f"Program health:       {posture} (R:{red} Y:{yellow} G:{green})"
    except Exception:
        pass
    return ""

def cmd_pulse() -> str:
    """30-second work status snapshot (§5.2)."""
    lines_prefix: list[str] = []
    summary_fm = _read_frontmatter(_WORK_STATE_DIR / "work-summary.md")
    cal_fm = _read_frontmatter(_WORK_STATE_DIR / "work-calendar.md")
    comms_fm = _read_frontmatter(_WORK_STATE_DIR / "work-comms.md")
    boundary_fm = _read_frontmatter(_WORK_STATE_DIR / "work-boundary.md")

    # Quality gate — prepend caveats, never blocks execution
    try:
        _verdict, _caveats = _pre_answer_quality_gate([
            ("calendar", _WORK_STATE_DIR / "work-calendar.md", "calendar"),
            ("comms",    _WORK_STATE_DIR / "work-comms.md",    "comms"),
            ("projects", _WORK_STATE_DIR / "work-projects.md", "default"),
        ])
        for _caveat in _caveats.values():
            lines_prefix.append(_caveat)
    except Exception:
        pass

    stale_warn = _staleness_header(summary_fm)

    meetings = int(cal_fm.get("meetings_today") or 0)
    hours = float(cal_fm.get("hours_today") or 0.0)
    action_req = int(comms_fm.get("action_required_count") or 0)
    b_score = boundary_fm.get("boundary_score") or summary_fm.get("boundary_score")
    dfs = summary_fm.get("delivery_feasibility_score")

    lines = []
    if stale_warn:
        lines.append(stale_warn)
    lines.append(_BORDER)
    lines.append("WORK PULSE")
    lines.append(_BORDER)
    lines.append(f"Meeting hours today:  {hours:.1f}h ({meetings} meetings)")
    lines.append(f"Comms needing action: {action_req}")
    lines.append(f"Boundary score:       {_boundary_label(b_score)}")
    if dfs is not None:
        lines.append(f"Delivery feasibility: {_dfs_label(dfs)}")

    # Program health from the work map or legacy metrics.
    program_line = _program_health_oneliner()
    if program_line:
        lines.append(program_line)

    lines.append(_freshness_footer(["work-summary", "work-calendar"]))
    return "\n".join(lines_prefix + lines)


# ---------------------------------------------------------------------------
# Command: /work sprint — delivery health
# ---------------------------------------------------------------------------

def cmd_sprint() -> str:
    """Sprint and delivery health (§7). Delivery Feasibility Score."""
    lines_prefix: list[str] = []
    proj_fm = _read_frontmatter(_WORK_STATE_DIR / "work-projects.md")
    proj_body = _read_body(_WORK_STATE_DIR / "work-projects.md")
    summary_fm = _read_frontmatter(_WORK_STATE_DIR / "work-summary.md")

    # Quality gate — prepend caveats, never blocks execution
    try:
        _verdict, _caveats = _pre_answer_quality_gate([
            ("projects", _WORK_STATE_DIR / "work-projects.md", "default"),
        ])
        for _caveat in _caveats.values():
            lines_prefix.append(_caveat)
    except Exception:
        pass

    stale_warn = _staleness_header(proj_fm, "project data")

    active = int(proj_fm.get("active_count") or summary_fm.get("active_items") or 0)
    blocked = int(proj_fm.get("blocked_count") or summary_fm.get("blocked_items") or 0)
    completed = int(proj_fm.get("completed_recent_count") or 0)
    dfs = summary_fm.get("delivery_feasibility_score")

    has_ado = any(
        kw in proj_body.lower()
        for kw in ("sprint", "iteration", "work item", "ado", "jira", "active items")
    )
    generated_by = proj_fm.get("generated_by", "")

    lines = []
    if stale_warn:
        lines.append(stale_warn)
    lines.append(_BORDER)
    lines.append("SPRINT HEALTH")
    lines.append(_BORDER)

    if not proj_body and not active:
        lines.append("No project provider configured.")
        lines.append("Run `/work health` to set up ADO, Jira, or GitHub.")
        lines.append(_freshness_footer(["work-projects"]))
        return "\n".join(lines_prefix + lines)

    if dfs is not None:
        lines.append(f"Delivery Feasibility Score: {_dfs_label(dfs)}")
    lines.append(f"Active:    {active}")
    if blocked:
        lines.append(f"Blocked:   {blocked} 🔴")
    if completed:
        lines.append(f"Completed (last 14d): {completed}")

    active_section = _extract_section(proj_body, "Active Sprint")
    blocked_section = _extract_section(proj_body, "Blocked")
    completed_section = _extract_section(proj_body, "Recently Completed")

    if not active_section and not blocked_section:
        project_lines = []
        for line in proj_body.split("\n"):
            if line.startswith("## ") or (line.startswith("- Status:") and "active" in line):
                project_lines.append(line)
        if project_lines:
            lines.append("")
            lines.append("Active projects:")
            for pl in project_lines[:8]:
                lines.append(f"  {pl}")

    if active_section:
        lines.append("")
        lines.append("Active sprint items:")
        for l in active_section.split("\n")[:6]:
            if l.strip():
                lines.append(f"  {l}")

    if blocked_section:
        lines.append("")
        lines.append("⚠ Blocked:")
        for l in blocked_section.split("\n")[:4]:
            if l.strip():
                lines.append(f"  {l}")

    if not has_ado and "ado" not in generated_by:
        lines.append("")
        lines.append("ℹ  Project data from warm-start. Run `/work refresh` for live sprint board.")

    lines.append(_freshness_footer(["work-projects"]))
    return "\n".join(lines_prefix + lines)


# ---------------------------------------------------------------------------
# Phase 4: State schema validation helpers
# ---------------------------------------------------------------------------

_WORK_STATE_SCHEMA: dict[str, list[str]] = {
    "work-calendar": ["domain", "last_updated"],
    "work-comms": ["domain", "last_updated"],
    "work-projects": ["domain", "last_updated"],
    "work-boundary": ["domain", "last_updated"],
    "work-notes": ["domain", "last_updated"],
    "work-people": ["domain", "last_updated"],
    "work-performance": ["domain", "last_updated"],
    "work-sources": ["domain", "last_updated"],
    "work-decisions": ["domain", "last_updated"],
    "work-open-items": ["domain", "last_updated"],
    "work-learned": ["domain", "last_updated"],
    "work-products": ["domain", "last_updated"],
    "work-incidents": ["domain", "last_updated"],
}


def _validate_work_state_schema() -> list[str]:
    """
    Validate required frontmatter fields exist in each work state file.
    Returns a list of validation error strings (empty = all OK).
    Phase 4 observability (§19).
    """
    errors: list[str] = []
    for domain, required_keys in _WORK_STATE_SCHEMA.items():
        path = _WORK_STATE_DIR / f"{domain}.md"
        if not path.exists():
            continue
        fm = _read_frontmatter(path)
        for key in required_keys:
            if key not in fm or not fm[key]:
                errors.append(f"{domain}.md: missing required key '{key}'")
    return errors


def _collect_eval_metrics() -> dict[str, int]:
    """
    Collect operational counters from work state files (§19 Phase 4).
    Returns a dict with counts useful for health dashboarding.
    """
    metrics: dict[str, int] = {}

    decisions_body = _read_body(_WORK_STATE_DIR / "work-decisions.md")
    metrics["decisions_total"] = sum(
        1 for ln in decisions_body.split("\n") if ln.strip().startswith("| D-")
    )
    open_count = sum(
        1 for ln in decisions_body.split("\n")
        if ln.strip().startswith("| D-") and "open" in ln.lower()
    )
    metrics["decisions_open"] = open_count

    oi_body = _read_body(_WORK_STATE_DIR / "work-open-items.md")
    metrics["open_items_total"] = sum(
        1 for ln in oi_body.split("\n") if re.search(r"\|\s*OI-\d+", ln)
    )

    learned_fm = _read_frontmatter(_WORK_STATE_DIR / "work-learned.md")
    metrics["refresh_runs"] = int(learned_fm.get("refresh_runs", 0))
    metrics["days_since_bootstrap"] = int(learned_fm.get("days_since_bootstrap", 0))

    career_body = _read_body(_WORK_STATE_DIR / "work-career.md")
    metrics["visibility_events"] = sum(
        1 for ln in career_body.split("\n") if "[V]" in ln or "visibility" in ln.lower()
    )

    return metrics


# ---------------------------------------------------------------------------
# reflect_status_footer — weekly review nudge for Friday briefings (§3.3)
# ---------------------------------------------------------------------------

def reflect_status_footer(state_dir: Path = _WORK_STATE_DIR) -> str:
    """Return a Friday-briefing block surfacing reflection status.

    Called by cmd_work() on review days (Thu/Fri) to remind the user that
    a weekly reflection is due and how many carry-forward items are pending.

    Returns an empty string on non-review days or if no reflection data exists.
    """
    from datetime import timezone
    now = datetime.now(timezone.utc)
    is_review_day = now.weekday() >= 3  # Thu = 3, Fri = 4

    if not is_review_day:
        return ""

    current_path = state_dir / "reflect-current.md"
    if not current_path.exists():
        return (
            "\n---\n"
            "📋 **Weekly review available** — Run `/work reflect` to start.\n"
        )

    fm = _read_frontmatter(current_path)
    last_weekly = fm.get("last_weekly_close", "")
    cf_count = int(fm.get("carry_forward_count", 0))

    # Check if weekly reflection is due (>4d since last close)
    from datetime import timedelta
    weekly_due = True
    if last_weekly:
        try:
            s = str(last_weekly).replace("Z", "+00:00")
            last_weekly_dt = datetime.fromisoformat(s)
            if last_weekly_dt.tzinfo is None:
                last_weekly_dt = last_weekly_dt.replace(tzinfo=timezone.utc)
            weekly_due = (now - last_weekly_dt) > timedelta(days=4)
        except Exception:
            pass

    if not weekly_due:
        return ""

    cf_note = f" · {cf_count} carry-forward item{'s' if cf_count != 1 else ''}" if cf_count else ""
    return (
        "\n---\n"
        f"📋 **Weekly review due**{cf_note} — Run `/work reflect weekly` to start.\n"
    )


# ---------------------------------------------------------------------------
# Command: /work day — bridge-safe personal+work composite daily view
# ---------------------------------------------------------------------------

def cmd_day() -> str:
    """
    Bridge-safe personal+work composite daily view (Phase 3, §5.4).

    Hard separation guarantee: reads work_load_pulse.json bridge artifact
    ONLY (never reads state/work/ or personal State Files directly).
    """
    lines = []
    lines.append(_BORDER)
    lines.append("DAILY PULSE — Personal + Work")
    lines.append(_BORDER)

    _now = datetime.now(timezone.utc)
    today_readable = f"{_now.strftime('%A')}, {_now.strftime('%B')} {_now.day}, {_now.year}"
    lines.append(f"Today: {today_readable}")
    lines.append("")

    # ── Work pulse from bridge artifact (§9.3 — bridge ONLY, never state/work/) ──
    lines.append("Work:")
    bridge_path = _REPO_ROOT / "state" / "bridge" / "work_load_pulse.json"
    if bridge_path.exists():
        try:
            import json as _json
            from schemas.bridge_schemas import validate_bridge_artifact
            bridge_data = _json.loads(bridge_path.read_text(encoding="utf-8"))
            validate_bridge_artifact("work_load_pulse", bridge_data)
            payload = bridge_data
            observed = datetime.fromisoformat(payload["generated_at"].replace("Z", "+00:00"))
            if observed.tzinfo is None or observed > datetime.now(timezone.utc):
                raise ValueError("Invalid Work bridge provenance")
            meeting_hours = payload["total_meeting_hours"]
            boundary_score = payload["boundary_score"]
            after_hours = payload["after_hours_count"]
            focus_pct = payload["focus_availability_score"]
            phase = payload.get("phase", "")
            advisory = payload.get("advisory", "")

            b_score = round(boundary_score * 100)
            b_label = "✅" if b_score >= 80 else ("⚠" if b_score >= 60 else "🔴")

            lines.append(f"  Meeting load: {meeting_hours:.1f}h | Boundary: {b_score}/100 {b_label}")
            if after_hours:
                lines.append(f"  After-hours incidents: {after_hours}")
            if focus_pct < 0.3:
                lines.append("  ⚠ Focus time critically low today")
            if phase:
                lines.append(f"  Org phase: {phase}")
            if advisory:
                lines.append(f"  Advisory: {advisory}")

            generated_at = bridge_data.get("generated_at", "")
            if generated_at:
                age = _age_hours(_parse_dt(generated_at))
                age_label = _age_str(_parse_dt(generated_at))
                if age > _DEFAULT_STALENESS_HOURS:
                    lines.append(f"  ⚠ Work data stale ({age_label}) — run /catch-up or /work refresh")
                else:
                    lines.append(f"  Data: {age_label}")
        except (OSError, ValueError, TypeError, KeyError):
            lines.append("  Work pulse unavailable — invalid or unreadable bridge artifact")
    else:
        lines.append("  Work pulse not available — run /catch-up to generate work state")
        lines.append("  (state/bridge/work_load_pulse.json not found)")

    lines.append("")

    lines.append("Personal:")
    lines.append("  Run /catch-up for personal briefing")

    lines.append("")
    lines.append("Next actions:")
    lines.append("  /work prep    — meeting readiness for next 4 hours")
    lines.append("  /work pulse   — 30-second work status")
    lines.append("  /catch-up     — full personal + work refresh")
    lines.append("")
    lines.append("_Note: /day reads only the bridge artifact for work data — hard separation preserved (§5.4, §9)._")
    lines.append("")
    lines.append(f"_Bridge freshness: {'available' if bridge_path.exists() else 'not yet generated'}_")
    return "\n".join(lines)
