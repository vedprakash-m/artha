"""
scripts/work_domain_writers.py — Domain state file writers for Work OS.

Writes state/work/*.md domain files from normalized connector output.
Each writer uses atomic temp-then-replace to prevent partial writes.
All output respects §9.7 PII redaction rules — no email bodies, no Teams
message content, subject lines only with redact_keywords applied.

Writers:
  write_calendar_state(events, config, dest_path)  → work-calendar.md
  write_comms_state(emails, teams_msgs, dest_path) → work-comms.md
  write_projects_state(work_items, config, dest_path) → work-projects.md
  write_boundary_state(events, config, dest_path)  → work-boundary.md

Used by:
  scripts/work_loop.py (_stage_process, via WorkLoop.run())
  scripts/work_warm_start.py (supplementary update after warm-start)

Data contracts (connector output dicts):
  Calendar event:  id, summary, start, end, organizer, attendees, status,
                   recurring, is_online_meeting, all_day, location, source
  Email:           id, subject, from, received, snippet, needs_response,
                   is_read, importance, folder, source
  ADO work item:   id, title, state, type, priority, iteration_path,
                   area_path, assigned_to, tags, changed_date, source
"""
from __future__ import annotations

import logging
import os
import sys
from collections import defaultdict
from datetime import date, datetime, timezone, timedelta
from pathlib import Path
from typing import Any, Optional

from catchup_core.session_lock import require_active_installation, writer_fence
from lib import work_publication
from lib.work_publication import in_session
from lib.calendar_time import aware_calendar_time, system_zone as _system_calendar_zone
from lib.config_loader import load_config
from lib.private_overrides import private_override

log = logging.getLogger("artha.work_domain_writers")

_SCRIPTS_DIR = Path(__file__).resolve().parent
_REPO_ROOT = _SCRIPTS_DIR.parent

_DEFAULT_WORK_START = "08:30"
_DEFAULT_WORK_END = "17:00"

# Domains that indicate personal (non-work) email — filtered from work comms
_PERSONAL_DOMAINS: set[str] = {
    # Consumer mail
    "gmail.com", "yahoo.com", "hotmail.com", "outlook.com", "live.com",
    "aol.com", "icloud.com", "protonmail.com", "me.com",
    # Newsletters / marketing
    "linkedin.com", "medium.com", "substack.com",
}

# ---------------------------------------------------------------------------
# Internal helpers
# ---------------------------------------------------------------------------


def _is_work_email(sender: str, domains: set[str] = _PERSONAL_DOMAINS) -> bool:
    """Return True if sender looks like a work (non-personal) email."""
    if not sender:
        return False
    # Extract domain from "Name <user@domain>" or plain "user@domain"
    addr = sender
    if "<" in addr and ">" in addr:
        addr = addr.split("<")[1].split(">")[0]
    if "@" not in addr:
        # Display-name-only sender (no email address) — check if any
        # personal domain keyword appears in the name string.
        # E.g. "Example School" contains "example" for the configured example.org.
        lower = addr.lower()
        for domain in domains:
            keyword = domain.split(".")[0]
            if keyword in lower:
                return False
        return True  # No personal keyword found — keep it
    domain = addr.rsplit("@", 1)[1].strip().lower()
    # Walk up subdomains.
    parts = domain.split(".")
    for i in range(len(parts) - 1):
        check = ".".join(parts[i:])
        if check in domains:
            return False
    return True


@writer_fence()
def _atomic_write(path: Path, content: str, *, preserve_newlines: bool = False) -> None:
    """Write content to path atomically (temp-then-replace); journaled once Work is enrolled."""
    require_active_installation(path)
    if preserve_newlines:
        work_publication.publish({path: content.encode("utf-8")},
                                 legacy=lambda: _legacy_atomic_write(path, content, preserve_newlines=True))
        return
    work_publication.publish_text(path, content, legacy=lambda: _legacy_atomic_write(path, content))


def _legacy_atomic_write(path: Path, content: str, *, preserve_newlines: bool = False) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    try:
        with tmp.open("w", encoding="utf-8", newline="" if preserve_newlines else None) as target:
            target.write(content)
        tmp.replace(path)
    except Exception:
        tmp.unlink(missing_ok=True)
        raise


def _legacy_append(path: Path, text: str) -> None:
    with path.open("a", encoding="utf-8") as fh:
        fh.write(text)


def _now_utc() -> str:
    return datetime.now(timezone.utc).isoformat()


def _frontmatter(domain: str, extras: dict | None = None) -> str:
    """Build YAML frontmatter for a domain state file."""
    try:
        import yaml  # type: ignore[import]
    except ImportError:
        yaml = None
    meta: dict = {
        "schema_version": "1.0",
        "domain": domain,
        "last_updated": _now_utc(),
        "sensitivity": "elevated" if domain in ("work-comms", "work-performance") else "standard",
        "encrypted": False,
        "work_os": True,
        "generated_by": "work_domain_writers",
    }
    if extras:
        meta.update(extras)
    if yaml:
        return "---\n" + yaml.safe_dump(meta, default_flow_style=False, allow_unicode=True) + "---\n\n"
    # Fallback: manual key: value
    lines = ["---\n"]
    for k, v in meta.items():
        lines.append(f"{k}: {repr(v)}\n")
    lines.append("---\n\n")
    return "".join(lines)


def _parse_dt(dt_str: str) -> Optional[datetime]:
    """Parse ISO 8601 / 'Z'-ending timestamp to timezone-aware datetime."""
    if not dt_str:
        return None
    try:
        cleaned = dt_str.replace("Z", "+00:00")
        return datetime.fromisoformat(cleaned)
    except (ValueError, TypeError):
        return None


def _calendar_dt(value: str) -> Optional[datetime]:
    if not value:
        return None
    parsed = _parse_dt(value)
    if parsed is not None and parsed.tzinfo is None:
        parsed = _parse_dt(aware_calendar_time(value, _system_calendar_zone()))
    return parsed


def _to_local(dt: datetime, tz_name: str) -> datetime:
    """Convert UTC datetime to named timezone."""
    try:
        import zoneinfo
        tz = zoneinfo.ZoneInfo(tz_name)
        return dt.astimezone(tz)
    except Exception:
        return dt


def _fmt_time(dt: Optional[datetime], tz_name: str) -> str:
    """Format datetime as 9:00 AM in local tz."""
    if not dt:
        return "—"
    local = _to_local(dt, tz_name)
    # %-I is Linux-only; compute hour manually for Windows compatibility
    hour = local.hour % 12 or 12
    ampm = "AM" if local.hour < 12 else "PM"
    return f"{hour}:{local.minute:02d} {ampm}"


def _fmt_date(dt: Optional[datetime], tz_name: str) -> str:
    """Format datetime as Mon Mar 25."""
    if not dt:
        return "—"
    local = _to_local(dt, tz_name)
    return f"{local.strftime('%a %b')} {local.day}"


def _is_today(dt: datetime, tz_name: str) -> bool:
    """True if dt is in today's local calendar date."""
    today = _to_local(datetime.now(timezone.utc), tz_name).date()
    return _to_local(dt, tz_name).date() == today


def _is_this_week(dt: datetime, tz_name: str) -> bool:
    """True if dt falls in the upcoming 6 days (not today)."""
    today = _to_local(datetime.now(timezone.utc), tz_name).date()
    event_date = _to_local(dt, tz_name).date()
    return today < event_date <= (today + timedelta(days=6))


def _hours_between(
    start: Optional[datetime],
    end: Optional[datetime],
    max_hours: float = 16.0,
    *,
    is_all_day: bool = False,
) -> float:
    """Hours between two datetimes, clamped to *max_hours*.

    All-day events (``is_all_day=True`` or raw duration ≥ 23 h) return 0.0
    because they don't actually block calendar time the way timed meetings do.
    """
    if not start or not end:
        return 0.0
    raw = max(0.0, (end - start).total_seconds() / 3600)
    if is_all_day or raw >= 23.0:
        return 0.0
    return min(raw, max_hours)


def _parse_hhmm(time_str: str) -> float:
    """Convert 'HH:MM' to fractional hour (e.g. '09:30' → 9.5)."""
    try:
        h, m = time_str.split(":")
        return int(h) + int(m) / 60
    except (ValueError, AttributeError):
        return 0.0


def _short_name(email_or_display: str) -> str:
    """Extract displayable first + last name from 'Name <email>' or plain email."""
    if not email_or_display:
        return "—"
    if "<" in email_or_display:
        name_part = email_or_display.split("<")[0].strip()
        if name_part:
            parts = name_part.split()
            if len(parts) >= 2:
                return f"{parts[0]} {parts[-1]}"
            return name_part
    # It's a raw email address — use local part
    return email_or_display.split("@")[0]


def _truncate(s: str, n: int) -> str:
    """Truncate string to n characters, adding '…' if cut."""
    if not s:
        return ""
    return s if len(s) <= n else s[: n - 1] + "…"


def _after_hours_count(events: list[tuple[datetime, dict]], work_end: float, work_start: float, tz: str) -> int:
    """Count events that start before work_start OR end after work_end in local tz."""
    count = 0
    for start_dt, evt in events:
        local_start = _to_local(start_dt, tz)
        end_dt = _calendar_dt(evt.get("end", ""))
        local_end = _to_local(end_dt, tz) if end_dt else local_start
        start_h = local_start.hour + local_start.minute / 60
        end_h = local_end.hour + local_end.minute / 60
        if start_h < work_start or end_h > work_end:
            count += 1
    return count


def _find_conflicts(events: list[tuple[datetime, dict]]) -> list[tuple[dict, dict]]:
    """Return list of (evt_a, evt_b) pairs where time ranges overlap."""
    conflicts = []
    for i, (sa, a) in enumerate(events):
        ea = _calendar_dt(a.get("end", ""))
        for j, (sb, b) in enumerate(events):
            if j <= i:
                continue
            eb = _calendar_dt(b.get("end", ""))
            # A ends before B starts → no overlap
            if ea and sb and ea <= sb:
                continue
            # B ends before A starts → no overlap
            if eb and sa and eb <= sa:
                continue
            conflicts.append((a, b))
    return conflicts


def _back_to_back_count(events: list[tuple[datetime, dict]], gap_minutes: int = 5) -> int:
    """Count transitions where gap between consecutive events is < gap_minutes."""
    count = 0
    sorted_evts = sorted(events, key=lambda x: x[0])
    for i in range(len(sorted_evts) - 1):
        _, curr = sorted_evts[i]
        curr_end = _calendar_dt(curr.get("end", ""))
        next_start = sorted_evts[i + 1][0]
        if curr_end and (next_start - curr_end).total_seconds() < gap_minutes * 60:
            count += 1
    return count


def _apply_redact(text: str, keywords: list[str], replacement: str = "[REDACTED]") -> str:
    """Replace any keyword in text with the redaction marker."""
    keywords = [kw for kw in keywords if len(kw) > 2]
    if not keywords:
        return text
    import re
    pattern = "|".join(re.escape(kw) for kw in sorted(keywords, key=len, reverse=True))
    return re.sub(pattern, lambda _: replacement, text, flags=re.IGNORECASE)


class RedactionPolicyError(ValueError):
    """The Work redaction policy could not be validated."""


def _load_redact_keywords(
    override: Optional[list[str]] = None, *, profile_path: Path | None = None,
) -> list[str]:
    """Load the required profile policy and any additional caller keywords."""
    setting = "privacy.redact_keywords"

    def valid(value: Any) -> bool:
        return isinstance(value, list) and all(isinstance(kw, str) and kw.strip() for kw in value)

    try:
        if profile_path is None:
            data = load_config("user_profile", strict=True)
        else:
            import yaml
            data = yaml.safe_load(profile_path.read_text(encoding="utf-8"))
    except Exception:
        raise RedactionPolicyError(f"Cannot read {setting} from config/user_profile.yaml.") from None
    privacy = data.get("privacy") if isinstance(data, dict) else None
    keywords = privacy.get("redact_keywords") if isinstance(privacy, dict) else None
    if not valid(keywords):
        raise RedactionPolicyError(f"{setting} must be an explicit list of nonblank strings (or []).")
    if override is not None:
        if not valid(override):
            raise RedactionPolicyError(f"{setting} override must be a list of nonblank strings (or []).")
        return keywords + override
    return keywords


# ---------------------------------------------------------------------------
# Calendar state writer
# ---------------------------------------------------------------------------

@writer_fence()
@in_session
def write_calendar_state(
    events: list[dict[str, Any]],
    config: dict[str, Any],
    dest_path: Path,
) -> None:
    """
    Write work-calendar.md from a list of calendar event dicts.

    config keys used: timezone, work_start_time, work_end_time
    """
    require_active_installation(dest_path)
    keywords = _load_redact_keywords()

    def title_for(event: dict, default: str, limit: int) -> str:
        return _truncate(_apply_redact(event.get("summary") or event.get("subject") or default, keywords), limit)

    tz = config.get("timezone") or private_override("work_default_timezone") or "UTC"
    work_start = _parse_hhmm(config.get("work_start_time", _DEFAULT_WORK_START))
    work_end = _parse_hhmm(config.get("work_end_time", _DEFAULT_WORK_END))

    # Filter to non-cancelled confirmed events
    confirmed = [e for e in events if e.get("status", "confirmed") not in ("cancelled", "declined")]

    # Partition into today / this-week buckets
    today_evts: list[tuple[datetime, dict]] = []
    week_evts: list[tuple[datetime, dict]] = []
    for evt in confirmed:
        start = _calendar_dt(evt.get("start", ""))
        if not start:
            continue
        if evt.get("all_day"):
            continue  # skip all-day events for hour counts
        if _is_today(start, tz):
            today_evts.append((start, evt))
        elif _is_this_week(start, tz):
            week_evts.append((start, evt))

    today_evts.sort(key=lambda x: x[0])
    week_evts.sort(key=lambda x: x[0])

    # Compute metrics
    total_hours = min(
        sum(_hours_between(s, _calendar_dt(e.get("end", ""))) for s, e in today_evts),
        12.0,  # per-day sanity cap
    )
    after_hours = _after_hours_count(today_evts, work_end, work_start, tz)
    backtoback = _back_to_back_count(today_evts)
    conflicts = _find_conflicts(today_evts)

    fm = _frontmatter("work-calendar", {
        "meetings_today": len(today_evts),
        "hours_today": round(total_hours, 1),
        "after_hours_events": after_hours,
        "back_to_back_count": backtoback,
        "conflicts": len(conflicts),
        "providers_used": ["graph_calendar"],
        "source": "live_refresh",
    })

    lines = [fm]
    lines.append("# Work Calendar — Live Schedule\n\n")
    lines.append("<!-- pii-guard: apply-redact-keywords -->\n")
    lines.append("<!-- DLP: meeting titles only — no body content per §9.7. -->\n\n")

    # Today
    lines.append("## Today\n\n")
    if today_evts:
        status_parts = [f"**{len(today_evts)} meetings | {total_hours:.1f}h blocked**"]
        if conflicts:
            status_parts.append(f"⚠ {len(conflicts)} conflict(s)")
        if after_hours:
            status_parts.append(f"⚠ {after_hours} after-hours")
        if backtoback:
            status_parts.append(f"⚠ {backtoback} back-to-back")
        lines.append(" | ".join(status_parts) + "\n\n")
        lines.append("| Time | Meeting | Organizer | Att | Type |\n")
        lines.append("|------|---------|-----------|-----|------|\n")
        for start_dt, evt in today_evts:
            end_dt = _calendar_dt(evt.get("end", ""))
            time_str = f"{_fmt_time(start_dt, tz)}–{_fmt_time(end_dt, tz)}"
            title = title_for(evt, "(untitled)", 38)
            recur = " ♻" if evt.get("recurring") else ""
            org = _apply_redact(_short_name(evt.get("organizer", "")), keywords)
            att_count = str(len(evt.get("attendees", [])))
            meeting_type = "Teams" if evt.get("is_online_meeting") else (
                "In-person" if evt.get("location") else "—"
            )
            lines.append(f"| {time_str} | {title}{recur} | {org} | {att_count} | {meeting_type} |\n")
        lines.append("\n")
    else:
        lines.append("_No meetings scheduled today._\n\n")

    if conflicts:
        lines.append("### ⚠ Scheduling Conflicts Today\n\n")
        for a, b in conflicts:
            lines.append(
                f"- **{title_for(a, '?', 30)}** overlaps "
                f"**{title_for(b, '?', 30)}**\n"
            )
        lines.append("\n")

    # This week
    lines.append("## This Week\n\n")
    if week_evts:
        by_day: dict[str, list[tuple[datetime, dict]]] = defaultdict(list)
        for sd, evt in week_evts:
            key = _fmt_date(sd, tz)
            by_day[key].append((sd, evt))
        for day, day_evts in by_day.items():
            day_hours = min(
                sum(_hours_between(s, _calendar_dt(e.get("end", ""))) for s, e in day_evts),
                12.0,  # per-day sanity cap
            )
            lines.append(f"**{day}** — {len(day_evts)} meetings ({day_hours:.1f}h)\n")
            for sd, evt in day_evts[:6]:
                lines.append(f"  - {_fmt_time(sd, tz)}: {title_for(evt, '(untitled)', 40)}\n")
        lines.append("\n")
    else:
        lines.append("_No meetings scheduled later this week._\n\n")

    lines.append(f"_Refreshed: {_now_utc()}_\n")
    _atomic_write(dest_path, "".join(lines))
    log.info("work-calendar: wrote %d events to %s", len(confirmed), dest_path.name)


# ---------------------------------------------------------------------------
# Comms state writer
# ---------------------------------------------------------------------------

@writer_fence()
@in_session
def write_comms_state(
    emails: list[dict[str, Any]],
    teams_msgs: list[dict[str, Any]],
    dest_path: Path,
    redact_keywords: Optional[list[str]] = None,
) -> None:
    """
    Write work-comms.md from email + Teams message dicts.

    email dict keys: id, subject, from, received, snippet, needs_response,
                     is_read, importance, folder
    teams dict keys: id, sender, channel, preview, needs_action, received
    """
    require_active_installation(dest_path)
    redact_keywords = _load_redact_keywords(redact_keywords)

    # Filter out personal/non-work emails
    configured = private_override("work_personal_sender_domains", [])
    domains = _PERSONAL_DOMAINS.copy()
    if isinstance(configured, list):
        domains.update(domain.strip().lower() for domain in configured
                       if isinstance(domain, str) and domain.strip())
    pre_filter = len(emails)
    emails = [e for e in emails if _is_work_email(e.get("from", ""), domains)]
    filtered_count = pre_filter - len(emails)
    if filtered_count:
        log.info("work-comms: filtered %d personal emails from %d total", filtered_count, pre_filter)

    providers = list(dict.fromkeys(
        e["source"] for e in emails if isinstance(e.get("source"), str)
        and e["source"] in ("outlookctl_mail", "msgraph_email")
    ))
    if teams_msgs:
        providers.append("workiq")
    if not providers:
        providers = ["workiq", "graph_calendar"]

    # Separate action-required from informational
    action_required = [e for e in emails if e.get("needs_response")]
    unread = [e for e in emails if e.get("is_read") is False and not e.get("needs_response")]
    unknown_read = [e for e in emails if type(e.get("is_read")) is not bool]
    teams_action = [m for m in teams_msgs if m.get("needs_action")]

    def _age(dt_str: str) -> str:
        dt = _parse_dt(dt_str)
        if not dt:
            return "—"
        delta = datetime.now(timezone.utc) - dt
        hours = delta.total_seconds() / 3600
        if hours < 1:
            return f"{int(delta.total_seconds() / 60)}m"
        if hours < 24:
            return f"{int(hours)}h"
        return f"{int(hours / 24)}d"

    fm = _frontmatter("work-comms", {
        "sensitivity": "elevated",
        "action_required_count": len(action_required),
        "teams_action_count": len(teams_action),
        "unread_count": len(unread),
        "unknown_read_count": len(unknown_read),
        "providers_used": providers,
        "source": "live_refresh",
    })

    lines = [fm]
    lines.append("# Work Comms — Work OS State\n\n")
    lines.append("<!-- pii-guard: apply-redact-keywords -->\n")
    lines.append("<!-- DLP: subject + sender only. No email body stored per §9.7. -->\n\n")

    # Action required (needs response)
    lines.append("## Action Required\n\n")
    if action_required:
        lines.append("| Priority | Sender | Subject | Age | Channel |\n")
        lines.append("|----------|--------|---------|-----|--------|\n")
        # Sort: unread first, then by importance
        action_required.sort(
            key=lambda e: (
                0 if not e.get("is_read") else 1,
                0 if e.get("importance", "normal").lower() == "high" else 1,
            )
        )
        for e in action_required[:15]:
            priority = "🔴" if e.get("importance", "normal").lower() == "high" else "🟡"
            sender = _apply_redact(_short_name(e.get("from", "")), redact_keywords)
            subject = _truncate(_apply_redact(e.get("subject", "(no subject)") or "", redact_keywords), 45)
            age = _age(e.get("received", ""))
            channel = _apply_redact(e.get("folder") or "email", redact_keywords)
            lines.append(f"| {priority} | {sender} | {subject} | {age} | {channel} |\n")
        if len(action_required) > 15:
            lines.append(f"\n_+{len(action_required) - 15} more action-required emails_\n")
        lines.append("\n")
    else:
        lines.append("_No emails require response._\n\n")

    # Teams messages needing action
    if teams_action:
        lines.append("## Teams — Action Required\n\n")
        lines.append("| Sender | Channel | Preview | Age |\n")
        lines.append("|--------|---------|---------|-----|\n")
        for m in teams_action[:10]:
            sender = _apply_redact(_short_name(m.get("sender", "")), redact_keywords)
            channel = _apply_redact(m.get("channel") or "DM", redact_keywords)
            preview = _truncate(_apply_redact(m.get("preview") or "", redact_keywords), 50)
            age = _age(m.get("received", ""))
            lines.append(f"| {sender} | {channel} | {preview} | {age} |\n")
        lines.append("\n")

    # Unread informational
    lines.append("## Unread (FYI)\n\n")
    if unread:
        lines.append(f"_{len(unread)} unread emails, no response needed._\n\n")
        for e in unread[:8]:
            sender = _apply_redact(_short_name(e.get("from", "")), redact_keywords)
            subject = _truncate(_apply_redact(e.get("subject", "(no subject)") or "", redact_keywords), 50)
            age = _age(e.get("received", ""))
            lines.append(f"- {sender}: {subject} ({age})\n")
        if len(unread) > 8:
            lines.append(f"- _{len(unread) - 8} more unread_\n")
        lines.append("\n")
    else:
        lines.append("_No confirmed unread informational emails in this result._\n\n")
    if unknown_read:
        lines.append(f"_Read status unavailable for {len(unknown_read)} email(s); not counted as unread._\n\n")

    lines.append(f"_Refreshed: {_now_utc()}_\n")
    _atomic_write(dest_path, "".join(lines))
    log.info("work-comms: wrote %d emails, %d teams msgs to %s",
             len(emails), len(teams_msgs), dest_path.name)


# ---------------------------------------------------------------------------
# Projects state writer
# ---------------------------------------------------------------------------

def check_work_items(work_items: list[dict[str, Any]]) -> tuple[list[dict[str, Any]], list[str]]:
    """Split ADO rows into usable ones and named reasons for the rest, before sorting or publishing."""
    usable, skipped = [], []
    for item in work_items:
        row = {key: value for key, value in item.items() if value not in (None, "")}
        reason = ""
        try:
            if "priority" in row:
                if isinstance(row["priority"], bool):
                    raise ValueError
                row["priority"] = int(str(row["priority"]))
        except (ValueError, TypeError):
            reason = f"unreadable priority {str(row['priority'])[:20]!r}"
        for key in ("title", "state", "tags", "iteration_path", "area_path", "assigned_to", "changed_date"):
            if key in row and row[key] != [] and not isinstance(row[key], str):
                reason = reason or f"unreadable {key}"
        if not reason and not str(row.get("title") or "").strip():
            reason = "blank title"
        if not reason:
            usable.append(row)
            continue
        note = f"projects: skipped work item {item.get('id', '?')} ({reason})"
        log.warning(note)
        skipped.append(note)
    return usable, skipped


@writer_fence()
@in_session
def write_projects_state(
    work_items: list[dict[str, Any]],
    config: dict[str, Any],
    dest_path: Path,
) -> None:
    """
    Write work-projects.md from ADO work item dicts.

    work_item dict keys: id, title, state, type, priority, iteration_path,
                         area_path, assigned_to, tags, changed_date, source
    """
    require_active_installation(dest_path)
    keywords = _load_redact_keywords()
    rows, work_items = work_items, check_work_items(work_items)[0]
    if rows and not work_items:
        raise ValueError("every work item was malformed; previous projects file kept")
    # Classify items
    active = [i for i in work_items if i.get("state", "").lower() in ("active", "in progress", "committed")]
    blocked = [i for i in work_items if "blocked" in (i.get("tags", "") or "").lower()]
    completed_recent = []
    for item in work_items:
        if item.get("state", "").lower() not in ("closed", "resolved", "completed"):
            continue
        changed = _parse_dt(item.get("changed_date", ""))
        if changed is None:
            continue
        if changed.tzinfo is None:  # the Connector keeps only the date: UTC midnight
            changed = changed.replace(tzinfo=timezone.utc)
        if (datetime.now(timezone.utc) - changed).days <= 14:
            completed_recent.append(item)

    # Group active by sprint (iteration_path last segment)
    by_sprint: dict[str, list[dict]] = defaultdict(list)
    for item in active:
        iter_path = item.get("iteration_path", "—")
        sprint = iter_path.split("\\")[-1] if "\\" in iter_path else iter_path
        by_sprint[sprint].append(item)

    def _priority_icon(p: Any) -> str:
        p_int = int(p) if str(p).isdigit() else 2
        return {1: "🔴", 2: "🟠", 3: "🟡", 4: "🟢"}.get(p_int, "—")

    fm = _frontmatter("work-projects", {
        "active_count": len(active),
        "blocked_count": len(blocked),
        "completed_recent_count": len(completed_recent),
        "sprint_count": len(by_sprint),
        "providers_used": ["ado_workitems"],
        "source": "live_refresh",
    })

    lines = [fm]
    lines.append("# Work Projects — Sprint & Delivery State\n\n")
    lines.append("<!-- pii-guard: apply-redact-keywords -->\n\n")

    lines.append(f"**Active: {len(active)}** | **Blocked: {len(blocked)}** | "
                 f"**Completed (14d): {len(completed_recent)}**\n\n")

    # Active by sprint
    lines.append("## Active Items by Sprint\n\n")
    if by_sprint:
        for sprint, items in sorted(by_sprint.items()):
            lines.append(f"### {_apply_redact(sprint, keywords)} ({len(items)} items)\n\n")
            lines.append("| P | ID | Title | State | Assigned |\n")
            lines.append("|---|----|-------|-------|----------|\n")
            for item in sorted(items, key=lambda i: int(i.get("priority", 2) or 2)):
                p_icon = _priority_icon(item.get("priority", 2))
                item_id = str(item.get("id", "—"))
                title = _truncate(_apply_redact(item.get("title", "(untitled)"), keywords), 42)
                state = item.get("state", "—")
                assigned = _apply_redact(_short_name(item.get("assigned_to", "—")), keywords)
                lines.append(f"| {p_icon} | {item_id} | {title} | {state} | {assigned} |\n")
            lines.append("\n")
    else:
        lines.append("_No active items found._\n\n")

    # Blocked items
    if blocked:
        lines.append("## ⚠ Blocked Items\n\n")
        for item in blocked:
            title = _truncate(_apply_redact(item.get("title", "(untitled)"), keywords), 50)
            item_id = item.get("id", "—")
            lines.append(f"- **#{item_id}**: {title}\n")
        lines.append("\n")

    # Recently completed
    if completed_recent:
        lines.append("## Recently Completed (last 14 days)\n\n")
        for item in completed_recent[:10]:
            title = _truncate(_apply_redact(item.get("title", "(untitled)"), keywords), 50)
            item_id = item.get("id", "—")
            closed = _parse_dt(item.get("changed_date", ""))
            date_str = f"{closed.strftime('%b')} {closed.day}" if closed else "—"
            lines.append(f"- ✅ **#{item_id}**: {title} ({date_str})\n")
        lines.append("\n")

    lines.append(f"_Refreshed: {_now_utc()}_\n")
    _atomic_write(dest_path, "".join(lines))
    log.info("work-projects: wrote %d items to %s", len(work_items), dest_path.name)


# ---------------------------------------------------------------------------
# Boundary state writer
# ---------------------------------------------------------------------------

@writer_fence()
@in_session
def write_boundary_state(
    events: list[dict[str, Any]],
    config: dict[str, Any],
    dest_path: Path,
) -> None:
    """
    Write work-boundary.md computed from today's calendar events.

    Computes boundary_score (0–100, higher = better):
      - After-hours meetings subtract 10 per event (min 30)
      - Back-to-back stretches subtract 5 per transition (min 40)
      - >8h meeting load subtracts 15 (min 30)
      - Weekend work subtracts 20 per event (min 20)
    """
    require_active_installation(dest_path)
    tz = config.get("timezone") or private_override("work_default_timezone") or "UTC"
    work_start = _parse_hhmm(config.get("work_start_time", _DEFAULT_WORK_START))
    work_end = _parse_hhmm(config.get("work_end_time", _DEFAULT_WORK_END))
    weekend_days = set(config.get("weekend_days", ["Saturday", "Sunday"]))

    confirmed = [e for e in events if e.get("status", "confirmed") not in ("cancelled", "declined")]
    today_evts: list[tuple[datetime, dict]] = []
    for evt in confirmed:
        start = _calendar_dt(evt.get("start", ""))
        if start and not evt.get("all_day") and _is_today(start, tz):
            today_evts.append((start, evt))

    total_hours = min(
        sum(_hours_between(s, _calendar_dt(e.get("end", ""))) for s, e in today_evts),
        12.0,  # per-day sanity cap
    )
    after_h = _after_hours_count(today_evts, work_end, work_start, tz)
    btb = _back_to_back_count(today_evts)

    # Weekend work
    today_local = _to_local(datetime.now(timezone.utc), tz)
    weekend_events = len(today_evts) if today_local.strftime("%A") in weekend_days else 0

    # Score computation
    score = 100.0
    score = max(score - (after_h * 10), 30.0)
    score = max(score - (btb * 5), 40.0)
    if total_hours > 8:
        score = max(score - 15, 30.0)
    if weekend_events:
        score = max(score - (weekend_events * 20), 20.0)
    boundary_score = int(score)

    focus_capacity_pct = max(0.0, min(1.0, 1.0 - total_hours / 8.0)) if total_hours < 8 else 0.0

    fm = _frontmatter("work-boundary", {
        "boundary_score": boundary_score,
        "after_hours_count": after_h,
        "back_to_back_count": btb,
        "total_hours_today": round(total_hours, 1),
        "focus_availability_pct": round(focus_capacity_pct, 2),
        "weekend_work_events": weekend_events,
        "providers_used": ["graph_calendar"],
        "source": "live_refresh",
    })

    lines = [fm]
    lines.append("# Work Boundary — Work OS State\n\n")
    lines.append("<!-- No PII stored here — scores, counts, and thresholds only. -->\n\n")

    trend_icon = "→"
    if boundary_score >= 80:
        trend_icon = "✅"
    elif boundary_score >= 60:
        trend_icon = "⚠"
    else:
        trend_icon = "🔴"

    lines.append(f"## Today — Boundary Score: {boundary_score}/100 {trend_icon}\n\n")
    lines.append(f"| Metric | Value |\n|--------|-------|\n")
    lines.append(f"| Total meeting hours | {total_hours:.1f}h |\n")
    lines.append(f"| After-hours events | {after_h} |\n")
    lines.append(f"| Back-to-back transitions | {btb} |\n")
    lines.append(f"| Weekend work events | {weekend_events} |\n")
    lines.append(f"| Focus availability | {int(focus_capacity_pct * 100)}% |\n\n")

    if after_h:
        lines.append(f"⚠ **{after_h} meeting(s)** outside work hours — boundary risk elevated.\n\n")
    if btb >= 3:
        lines.append(f"⚠ **{btb} back-to-back transitions** — no recovery time between meetings.\n\n")
    if total_hours > 7:
        lines.append(f"⚠ **{total_hours:.1f}h meeting load** — focus time critically low.\n\n")

    lines.append(f"_Refreshed: {_now_utc()}_\n")
    _atomic_write(dest_path, "".join(lines))
    log.info("work-boundary: score=%d events=%d to %s", boundary_score, len(confirmed), dest_path.name)


# ---------------------------------------------------------------------------
# Career state writer (minimal — primarily warm-start populated)
# ---------------------------------------------------------------------------

@writer_fence()
@in_session
def append_career_evidence(
    evidence_item: dict[str, Any],
    dest_path: Path,
    redact_keywords: Optional[list[str]] = None,
) -> None:
    """
    Append a single career evidence item to work-career.md.
    Non-destructive — appends to existing content.

    evidence_item keys: date, event_type, description, attendee_count, impact_signal
    """
    require_active_installation(dest_path)
    redact_keywords = _load_redact_keywords(redact_keywords)

    dest_path.parent.mkdir(parents=True, exist_ok=True)

    date_str = evidence_item.get("date", _now_utc()[:10])
    event_type = _apply_redact(evidence_item.get("event_type", "general"), redact_keywords)
    description = _apply_redact(evidence_item.get("description", ""), redact_keywords)
    att = evidence_item.get("attendee_count", 0)
    impact = _apply_redact(evidence_item.get("impact_signal", ""), redact_keywords)

    entry = (
        f"\n## {date_str} — {event_type}\n\n"
        f"- Description: {description}\n"
    )
    if att:
        entry += f"- Audience: {att} attendees\n"
    if impact:
        entry += f"- Impact signal: {impact}\n"

    work_publication.append_text(dest_path, entry, legacy=lambda: _legacy_append(dest_path, entry))


# ---------------------------------------------------------------------------
# Sources state writer
# ---------------------------------------------------------------------------

@writer_fence()
@in_session
def add_source(
    source: dict[str, Any],
    dest_path: Path,
) -> None:
    """
    Append a data source entry to work-sources.md.
    Non-destructive — appends to existing registry.

    source keys: url, title, what_it_answers, shared_by, first_seen, tags
    """
    require_active_installation(dest_path)
    dest_path.parent.mkdir(parents=True, exist_ok=True)

    url = source.get("url", "")
    title = source.get("title", url)
    what = source.get("what_it_answers", "")
    shared_by = source.get("shared_by", "")
    first_seen = source.get("first_seen", _now_utc()[:10])
    tags = ", ".join(source.get("tags", []))

    entry = (
        f"\n## {title}\n\n"
        f"- URL: {url}\n"
        f"- What it answers: {what}\n"
        f"- First seen: {first_seen}\n"
    )
    if shared_by:
        entry += f"- Shared by: {shared_by}\n"
    if tags:
        entry += f"- Tags: {tags}\n"
    entry += f"- Last referenced: {_now_utc()[:10]}\n"

    work_publication.append_text(dest_path, entry, legacy=lambda: _legacy_append(dest_path, entry))


# ---------------------------------------------------------------------------
# Project journeys writer (§8.8 v2.3.0)
# ---------------------------------------------------------------------------

def _append_evidence_row(
    dest_path: Path, heading: str, table_header: str, table_divider: str, row: str,
) -> None:
    def update(current: str | None) -> str | None:
        lines = (current or "").splitlines(keepends=True)
        start = next((i for i, line in enumerate(lines) if line.rstrip("\r\n") == heading), None)
        if start is None:
            return (current or "").rstrip() + f"\n\n{heading}\n\n{table_header}\n{table_divider}\n{row}\n"
        end = next((i for i in range(start + 1, len(lines)) if lines[i].startswith("## ")), len(lines))
        section = lines[start:end]
        if any(line.rstrip("\r\n") == row for line in section):
            return None
        divider = next((i for i in range(start + 1, end)
                        if lines[i].rstrip("\r\n") == table_divider), None)
        if divider is not None:
            lines[divider] = lines[divider].rstrip("\r\n") + "\n"
            lines.insert(divider + 1, row + "\n")
        else:
            lines.insert(end, f"\n{table_header}\n{table_divider}\n{row}\n\n")
        return "".join(lines)

    def legacy() -> None:
        current = dest_path.read_text(encoding="utf-8") if dest_path.exists() else None
        updated = update(current)
        if updated is not None:
            _legacy_atomic_write(dest_path, updated)

    work_publication.update_text(dest_path, update, legacy=legacy)


@writer_fence()
@in_session
def append_project_journey(
    entry: dict[str, Any],
    dest_path: Path,
    redact_keywords: Optional[list[str]] = None,
) -> None:
    """
    Append a milestone row to a project timeline table in work-project-journeys.md.
    Creates the section heading + table if the project doesn't already have one.

    entry keys:
      project  — project name (used as section heading anchor)
      date     — YYYY-MM or Mon YYYY
      milestone — one-line description (max 120 chars)
      evidence  — URL or reference string (optional)
      impact    — one-line impact note (optional)
    """
    if not isinstance(entry, dict):
        raise ValueError("project journey must be an object")
    for key in ("project", "date", "milestone"):
        if not isinstance(entry.get(key), str) or not entry[key].strip():
            raise ValueError(f"project journey requires explicit {key}")
    require_active_installation(dest_path)
    redact_keywords = _load_redact_keywords(redact_keywords)

    dest_path.parent.mkdir(parents=True, exist_ok=True)

    project = _apply_redact(entry["project"], redact_keywords)
    date_str = entry["date"]
    milestone = _apply_redact(entry["milestone"], redact_keywords)[:120]
    evidence = _apply_redact(entry.get("evidence", ""), redact_keywords)
    impact = _apply_redact(entry.get("impact", ""), redact_keywords)

    row = f"| **{date_str}** | {milestone} | {evidence} | {impact} |"

    section_header = f"## {project}"
    table_header = "| Date | Milestone | Evidence | Impact |"
    table_divider = "| --- | --- | --- | --- |"

    _append_evidence_row(dest_path, section_header, table_header, table_divider, row)


# ---------------------------------------------------------------------------
# Visibility event writer (§8.6 v2.3.0)
# ---------------------------------------------------------------------------

@writer_fence()
@in_session
def append_visibility_event(
    event: dict[str, Any],
    dest_path: Path,
    redact_keywords: Optional[list[str]] = None,
) -> None:
    """
    Append a visibility event to work-people.md.
    Visibility events are immutable once recorded — append-only (§8.6).
    Each event marks a moment when a senior stakeholder engaged with the user's work.

    event keys:
      date         — YYYY-MM-DD (when the event occurred)
      stakeholder  — alias or role label; never a full name (PII-safe)
      event_type   — "replied" | "at_mentioned" | "cited_doc" |
                     "invited_to_meeting" | "presented_about"
      context      — max 100-char free-text note (PII redacted)
      source_domain — origin domain, e.g. "work-comms" | "work-calendar"
    """
    if not isinstance(event, dict):
        raise ValueError("visibility event must be an object")
    for key in ("date", "stakeholder", "event_type", "context", "source_domain"):
        if not isinstance(event.get(key), str) or not event[key].strip():
            raise ValueError(f"visibility event requires explicit {key}")
    try:
        event_date = date.fromisoformat(event["date"])
    except ValueError:
        raise ValueError("visibility event requires a YYYY-MM-DD date") from None
    if event_date.isoformat() != event["date"]:
        raise ValueError("visibility event requires a YYYY-MM-DD date")
    if event["event_type"] not in {
        "replied", "at_mentioned", "cited_doc", "invited_to_meeting", "presented_about",
    }:
        raise ValueError("visibility event requires a supported event_type")
    if not event["source_domain"].startswith("work-"):
        raise ValueError("visibility event requires a Work source_domain")
    require_active_installation(dest_path)
    redact_keywords = _load_redact_keywords(redact_keywords)

    dest_path.parent.mkdir(parents=True, exist_ok=True)

    date_str = event["date"]
    stakeholder = _apply_redact(event["stakeholder"], redact_keywords)
    event_type = event["event_type"]
    context = _apply_redact(event["context"], redact_keywords)[:100]
    source = event["source_domain"]

    row = f"| {date_str} | {stakeholder} | {event_type} | {context} | {source} |"

    section_heading = "## Visibility Events"
    table_header = "| Date | Stakeholder | Type | Context | Source |"
    table_divider = "| --- | --- | --- | --- | --- |"

    _append_evidence_row(dest_path, section_heading, table_header, table_divider, row)
    log.debug("visibility_event appended: type=%s source=%s", event_type, source)


# ---------------------------------------------------------------------------
# Kusto metrics writer — updates the program metrics table in-place
# ---------------------------------------------------------------------------

def _kusto_ts() -> str:
    """Cross-platform compact date: '3/27' style."""
    now = datetime.now(timezone.utc)
    return f"{now.month}/{now.day}"


def _kusto_value(row: dict, *keys: str, default: Any = "?") -> Any:
    return next((row[key] for key in keys if row.get(key) is not None), default)


def _kusto_rows(kusto_data: dict[str, dict], qid: str) -> list[dict]:
    result = kusto_data.get(qid)
    if not isinstance(result, dict) or result.get("error") is not None:
        raise ValueError(f"Kusto {qid}: query unavailable or failed")
    rows = result.get("rows")
    if not isinstance(rows, list) or not all(isinstance(row, dict) for row in rows):
        raise ValueError(f"Kusto {qid}: invalid or missing rows")
    return rows


def _extract_fleet_size(rows: list[dict]) -> list[tuple[str, str]]:
    """service health metric → M01."""
    if not rows:
        return []
    r = rows[0]
    breakdown = private_override("work_fleet_tenant_breakdown", {})
    fields = breakdown.get("fields") if isinstance(breakdown, dict) else None
    parts = []
    if isinstance(fields, list):
        for field in fields:
            if not isinstance(field, dict):
                continue
            names, label = field.get("columns"), field.get("label")
            if not isinstance(names, list) or not names or not all(isinstance(n, str) for n in names):
                continue
            if not isinstance(label, str) or not label:
                continue
            value = _kusto_value(r, *names, default=None)
            if value is not None or not field.get("optional"):
                parts.append(f"{value if value is not None else '?'} {label}")
    display = ", ".join(parts) or f"service health metric: {_kusto_value(r, 'value', 'metric_value')}"
    return [("M01", f"**{display}** (Kusto live {_kusto_ts()})")]


def _extract_velocity(rows: list[dict]) -> list[tuple[str, str]]:
    """deployment velocity percentiles → M04, M05."""
    updates = []
    ts = _kusto_ts()
    for r in rows:
        pctl = str(r.get("Percentile", "")).upper()
        hrs = _kusto_value(r, "Hours", "hours", "DurationHours")
        if "50" in pctl:
            updates.append(("M04", f"**{hrs} hrs** (Kusto live {ts})"))
        elif "90" in pctl:
            updates.append(("M05", f"**{hrs} hrs** (Kusto live {ts})"))
    return updates


def _extract_throughput(rows: list[dict]) -> list[tuple[str, str]]:
    """deployment throughput → M06."""
    if not rows:
        return []
    r = rows[0]
    total = _kusto_value(r, "TotalDeploys", "total_deploys", "Deploys")
    ts = _kusto_ts()
    return [("M06", f"**{total} deploys/7d** (Kusto live {ts})")]


def _extract_incidents(rows: list[dict]) -> list[tuple[str, str]]:
    """active Sev 0-2 incidents → M20."""
    if not rows:
        return [("M20", "**0 active** (Kusto live)")]
    count = len(rows)
    sev_summary = {}
    for r in rows:
        sev = str(_kusto_value(r, "Severity", "severity"))
        sev_summary[sev] = sev_summary.get(sev, 0) + 1
    parts = [f"Sev{k}:{v}" for k, v in sorted(sev_summary.items())]
    ts = _kusto_ts()
    return [("M20", f"**{count} active** ({', '.join(parts)}) (Kusto live {ts})")]


def _stamp_metrics_header(content: str, stamp: str) -> str | None:
    import re
    newline = "\r\n" if "\r\n" in content else "\n"
    if not content.startswith("---"):
        return f"---{newline}last_updated: \"{stamp}\"{newline}---{newline}{newline}" + content
    marker = re.compile(r"(?m)^---(?:\r?\n|$)")
    opening = marker.match(content)
    if opening is None:
        return None
    closing = marker.search(content, opening.end())
    if closing is None:
        return None
    header = content[opening.end():closing.start()]
    try:
        import yaml
    except ImportError:
        yaml = None
    if yaml is not None:
        try:
            value = yaml.safe_load(header)
        except (ValueError, yaml.YAMLError):
            return None
        if value is not None and not isinstance(value, dict):
            return None
    lines = header.splitlines(keepends=True)
    timestamps = [i for i, line in enumerate(lines) if line.startswith("last_updated:")]
    if len(timestamps) > 1:
        return None
    if timestamps:
        index = timestamps[0]
        ending = "\r\n" if lines[index].endswith("\r\n") else "\n" if lines[index].endswith("\n") else ""
        lines[index] = f'last_updated: "{stamp}"{ending}'
    else:
        if lines and not lines[-1].endswith(("\r", "\n")):
            lines[-1] += newline
        lines.append(f'last_updated: "{stamp}"{newline}')
    return content[:opening.end()] + "".join(lines) + content[closing.start():]


@writer_fence()
@in_session
def write_kusto_metrics_state(
    kusto_data: dict[str, dict],
    dest_path: Path,
) -> bool:
    """
    Update program metric values in-place from Kusto results.

    kusto_data is keyed by configured query ID, with each result having
    "rows" and "card" keys (from kusto_runner.run_refresh_set).

    Only updates metric cells that have new Kusto data — leaves everything
    else untouched to preserve manually-curated content.
    """
    require_active_installation(dest_path)
    query_metrics = private_override("work_kusto_query_metrics", {})
    if not query_metrics:
        log.warning("Kusto metrics not updated: set private_overrides.work_kusto_query_metrics to map query IDs to metric formats.")
        return False
    formats = {
        "fleet_size": _extract_fleet_size,
        "velocity": _extract_velocity,
        "throughput": _extract_throughput,
        "incidents": _extract_incidents,
    }
    if not isinstance(query_metrics, dict) or not all(
        isinstance(qid, str) and qid.strip() and isinstance(mode, str) and mode in formats
        for qid, mode in query_metrics.items()
    ):
        raise ValueError("Invalid private_overrides.work_kusto_query_metrics query-to-format mapping")
    if not dest_path.exists():
        log.warning("kusto_metrics: %s not found — skipping", dest_path)
        return False

    with dest_path.open(encoding="utf-8", newline="") as stream:
        content = stream.read()
    updates_applied = 0

    for qid in kusto_data:
        extractor = formats.get(query_metrics.get(qid))
        if not extractor:
            continue
        rows = _kusto_rows(kusto_data, qid)
        try:
            metric_updates = extractor(rows)
        except Exception as exc:
            log.warning("kusto_metrics: extractor %s failed: %s", qid, exc)
            continue

        for metric_id, new_value in metric_updates:
            # Match table row: | M04 | ... | <old value> | <target> | <signal> | <source> |
            import re as _re
            pattern = _re.compile(
                rf"^(\| {_re.escape(metric_id)} \| [^|]+ \| )([^|]+)(\| [^|]+ \| [^|]+ \| [^|]+ \|)",
                _re.MULTILINE,
            )
            match = pattern.search(content)
            if match:
                old_val = match.group(2).strip()
                replacement = f"{match.group(1)}{new_value} {match.group(3)}"
                content = content[:match.start()] + replacement + content[match.end():]
                updates_applied += 1
                log.debug("kusto_metrics: %s → %s (was: %s)", metric_id, new_value, old_val[:50])

    if updates_applied > 0:
        stamped = _stamp_metrics_header(content, _now_utc())
        if stamped is None:
            log.warning("kusto_metrics: malformed frontmatter in %s; leaving unchanged", dest_path.name)
            return False
        _atomic_write(dest_path, stamped, preserve_newlines=True)
        log.info("kusto_metrics: updated %d metrics in %s", updates_applied, dest_path.name)
        return True
    return False


# ---------------------------------------------------------------------------
# Incident State Writer
# ---------------------------------------------------------------------------


@writer_fence()
@in_session
def write_incidents_state(
    kusto_data: dict[str, dict],
    dest_path: Path,
) -> None:
    """
    Write state/work/work-incidents.md from Kusto query results.

    Uses GQ-050 (active incidents), GQ-051 (severity summary), GQ-052 (by team),
    GQ-053 (MTTR). Creates a complete incident state file consumable by /work incidents.
    """
    require_active_installation(dest_path)
    keywords = _load_redact_keywords()
    active_rows = _kusto_rows(kusto_data, "GQ-050")
    optional_ids = ("GQ-051", "GQ-052", "GQ-053", "GQ-054")
    summary_rows, team_rows, mttr_rows, trend_rows = (
        _kusto_rows(kusto_data, qid) if qid in kusto_data else [] for qid in optional_ids
    )

    sev_counts: dict[str, int] = {}
    for row in summary_rows:
        for k, v in row.items():
            if k.lower().startswith("sev") and isinstance(v, (int, float)):
                sev_counts[k] = int(v)

    source = private_override("work_incident_source", {})
    source = source if isinstance(source, dict) else {}
    columns = source.get("columns")
    columns = columns if isinstance(columns, dict) else {}
    generic_columns = {
        "id": ("IncidentId", "Incident_Id"),
        "team": ("Owner", "TeamName", "OwnerName"),
        "status": ("State",),
        "created": ("CreateDate", "CreatedDate", "CreatedAt", "CreationDate"),
        "closed": ("CloseDate", "ClosedDate", "ClosedAt", "ClosureDate", "ResolvedAt"),
        "url": ("Link",),
        "count": ("IncidentCount",),
        "hours": ("MTTRHours", "MTTR_Hours"),
        "average_age": ("AverageAge", "AverageAgeDays"),
    }

    def value(row: dict, field: str, default: Any = "—") -> Any:
        names = columns.get(field)
        if isinstance(names, str):
            names = [names]
        if isinstance(names, list) and names and all(isinstance(name, str) for name in names):
            return next((row[name] for name in names if name in row), default)
        normalized = {key.casefold(): value for key, value in row.items() if isinstance(key, str)}
        return next((normalized[name] for alias in (field, *generic_columns.get(field, ()))
                     if (name := alias.casefold()) in normalized), default)

    fm = _frontmatter("work-incidents", extras={
        "active_count": len(active_rows),
        "sev_summary": sev_counts if sev_counts else {},
        "data_source": source.get("data_source") or "kusto",
        "providers_used": ["kusto_incidents"],
    })

    lines = [fm]
    lines.append(f"# Work Incidents — {source.get('tracker_label') or 'Incident Tracker'}\n\n")
    missing = [qid for qid in optional_ids if qid not in kusto_data]
    if missing:
        lines.append(f"_Optional query results unavailable: {', '.join(missing)}._\n\n")

    # Active incidents table
    lines.append("## Active Incidents (Sev 0–2)\n\n")
    if active_rows:
        details = not columns and any(
            value(row, field, None) is not None
            for row in active_rows[:30] for field in ("status", "created", "closed")
        )
        lines.append("| ID | Severity | Title | Age | Owning Team | Region | Link |"
                     + (" Status | Created | Closed |" if details else "") + "\n")
        lines.append("|----|----------|-------|-----|-------------|--------|------|"
                     + ("--------|---------|--------|" if details else "") + "\n")
        for row in active_rows[:30]:  # Cap at 30
            inc_id = value(row, "id")
            sev = value(row, "severity")
            title = _apply_redact(str(value(row, "title")), keywords)[:80]
            age = value(row, "age")
            team = _apply_redact(str(value(row, "team")), keywords)
            region = value(row, "region")
            url = value(row, "url", "")
            link = f"[link]({url})" if url else "—"
            extra = (f" {value(row, 'status')} | {value(row, 'created')} | {value(row, 'closed')} |"
                     if details else "")
            lines.append(f"| {inc_id} | {sev} | {title} | {age} | {team} | {region} | {link} |{extra}\n")
    else:
        lines.append("_No active Sev 0–2 incidents._ ✅\n")
    lines.append("\n")

    # Summary table
    lines.append("## Incident Summary (90-day)\n\n")
    lines.append("| Metric | Value | Source |\n")
    lines.append("|--------|-------|--------|\n")
    if summary_rows:
        row = summary_rows[0]
        for k, v in row.items():
            lines.append(f"| {k} | {v} | GQ-051 |\n")
    # MTTR
    if mttr_rows:
        for row in mttr_rows:
            sev = value(row, "severity", "?")
            mttr_val = value(row, "hours")
            lines.append(f"| MTTR Sev {sev} | {mttr_val}h | GQ-053 |\n")
    lines.append("\n")

    # Trend
    if trend_rows:
        lines.append("## Incident Trend (Weekly)\n\n")
        lines.append("| Week | Count |\n")
        lines.append("|------|-------|\n")
        for row in trend_rows[-12:]:  # Last 12 weeks
            week = value(row, "week")
            count = value(row, "count")
            lines.append(f"| {week} | {count} |\n")
        lines.append("\n")

    # By team
    if team_rows:
        lines.append("## Top Owning Teams (90-day)\n\n")
        lines.append("| Team | Total | Sev 0-1 | Sev 2 | Avg Age (days) |\n")
        lines.append("|------|-------|---------|-------|----------------|\n")
        for row in team_rows[:10]:  # Top 10
            team = _apply_redact(str(value(row, "team")), keywords)
            total = value(row, "total")
            sev01 = value(row, "critical")
            sev2 = value(row, "major")
            avg_age = value(row, "average_age")
            lines.append(f"| {team} | {total} | {sev01} | {sev2} | {avg_age} |\n")
        lines.append("\n")

    _atomic_write(dest_path, "".join(lines))
    log.info("incidents_state: wrote %d active incidents to %s", len(active_rows), dest_path.name)


# ---------------------------------------------------------------------------
# Product Knowledge Writers (FW-18)
# ---------------------------------------------------------------------------


@writer_fence()
@in_session
def write_products_index(
    products: list[dict[str, Any]],
    dest_path: Path,
) -> None:
    """
    Write or update work-products.md index from a list of product dicts.

    product dict keys: name, slug, layer, status, team, active_projects,
                       summary, deep_file
    """
    require_active_installation(dest_path)
    if not products:
        log.info("products_index: no products to write")
        return

    layer_counts: dict[str, int] = defaultdict(int)
    for p in products:
        layer_counts[p.get("layer", "unknown")] += 1

    fm = _frontmatter("work-products", extras={
        "product_count": len(products),
        "layer_summary": dict(layer_counts),
        "providers_used": ["knowledge_base"],
    })

    lines = [fm]
    lines.append("# Work Product Knowledge Index\n\n")

    # Taxonomy tree
    layers: dict[str, list[dict]] = defaultdict(list)
    for p in products:
        layers[p.get("layer", "unknown")].append(p)

    lines.append("## Product Taxonomy\n\n```\n")
    for layer_name, layer_products in sorted(layers.items()):
        lines.append(f"├── {layer_name}\n")
        for i, p in enumerate(layer_products):
            prefix = "└──" if i == len(layer_products) - 1 else "├──"
            lines.append(f"│   {prefix} {p.get('name', '?')} → products/{p.get('slug', '?')}.md\n")
    lines.append("```\n\n")

    # Per-product entries
    lines.append("## Product Index\n\n")
    for p in products:
        name = p.get("name", "Unknown")
        slug = p.get("slug", "unknown")
        layer = p.get("layer", "unknown")
        status = p.get("status", "active")
        team = p.get("team", "—")
        active_projects = p.get("active_projects", "—")
        summary = p.get("summary", "—")
        last_updated = p.get("last_updated", _now_utc()[:10])

        lines.append(f"## {name}\n")
        lines.append(f"- Slug: {slug}\n")
        lines.append(f"- Layer: {layer}\n")
        lines.append(f"- Status: {status}\n")
        lines.append(f"- Team: {team}\n")
        lines.append(f"- Active Projects: {active_projects}\n")
        lines.append(f"- Deep File: products/{slug}.md\n")
        lines.append(f"- Summary: {summary}\n")
        lines.append(f"- Last Updated: {last_updated}\n\n")

    _atomic_write(dest_path, "".join(lines))
    log.info("products_index: wrote %d products to %s", len(products), dest_path.name)


@writer_fence()
@in_session
def write_product_deep(
    product: dict[str, Any],
    dest_dir: Path,
) -> None:
    """
    Write a single product deep knowledge file to products/<slug>.md.

    product dict keys: name, slug, layer, team, summary, components,
                       dependencies, stakeholders, data_sources, metrics
    """
    require_active_installation(dest_dir)
    slug = product.get("slug", "unknown")
    name = product.get("name", "Unknown Product")
    dest_dir.mkdir(parents=True, exist_ok=True)
    dest_path = dest_dir / f"{slug}.md"

    fm = _frontmatter("work-product-deep", extras={
        "product": name,
        "slug": slug,
        "layer": product.get("layer", "unknown"),
        "team": product.get("team", "—"),
        "providers_used": ["knowledge_base"],
    })

    lines = [fm]
    lines.append(f"# {name}\n\n")

    # Architecture Overview
    summary = product.get("summary", "")
    lines.append("## Architecture Overview\n\n")
    lines.append(f"{summary}\n\n" if summary else "_No architecture overview yet. "
                 "Update via `/work products add` or meeting context capture._\n\n")

    # Components table
    lines.append("## Components\n\n")
    lines.append("| Component | Purpose | Owner | Status |\n")
    lines.append("|-----------|---------|-------|--------|\n")
    for comp in product.get("components", []):
        lines.append(f"| {comp.get('name', '—')} | {comp.get('purpose', '—')} "
                     f"| {comp.get('owner', '—')} | {comp.get('status', 'active')} |\n")
    lines.append("\n")

    # Dependencies table
    lines.append("## Dependencies\n\n")
    lines.append("| Dependency | Type | Direction | Notes |\n")
    lines.append("|-----------|------|-----------|-------|\n")
    for dep in product.get("dependencies", []):
        lines.append(f"| {dep.get('name', '—')} | {dep.get('type', '—')} "
                     f"| {dep.get('direction', '—')} | {dep.get('notes', '—')} |\n")
    lines.append("\n")

    # Team & Stakeholders
    lines.append("## Team & Stakeholders\n\n")
    lines.append("| Role | Person | Context |\n")
    lines.append("|------|--------|----------|\n")
    for s in product.get("stakeholders", []):
        lines.append(f"| {s.get('role', '—')} | {s.get('person', '—')} "
                     f"| {s.get('context', '—')} |\n")
    lines.append("\n")

    # Data Sources
    lines.append("## Data Sources & Observability\n\n")
    lines.append("| Source | Type | Cluster/URL | Notes |\n")
    lines.append("|--------|------|-------------|-------|\n")
    for ds in product.get("data_sources", []):
        lines.append(f"| {ds.get('name', '—')} | {ds.get('type', '—')} "
                     f"| {ds.get('url', '—')} | {ds.get('notes', '—')} |\n")
    lines.append("\n")

    # Related Projects
    lines.append("## Related Projects\n\n")
    lines.append("| Project | Relationship | Status |\n")
    lines.append("|---------|-------------|--------|\n")
    for proj in product.get("projects", []):
        lines.append(f"| {proj.get('name', '—')} | {proj.get('relationship', '—')} "
                     f"| {proj.get('status', '—')} |\n")
    lines.append("\n")

    # Key Metrics
    lines.append("## Key Metrics\n\n")
    lines.append("| Metric | Current Value | Source | Last Updated |\n")
    lines.append("|--------|---------------|--------|-------------|\n")
    for m in product.get("metrics", []):
        lines.append(f"| {m.get('name', '—')} | {m.get('value', '—')} "
                     f"| {m.get('source', '—')} | {m.get('updated', '—')} |\n")
    lines.append("\n")

    # Knowledge Log
    lines.append("## Knowledge Log\n\n")
    today = _now_utc()[:10]
    lines.append(f"### {today}\n")
    lines.append("Initial product knowledge entry created.\n")

    _atomic_write(dest_path, "".join(lines))
    log.info("product_deep: wrote %s to %s", name, dest_path)
