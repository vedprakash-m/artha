"""
scripts/skills/imessage_appointments.py — iMessage appointment tracker (macOS only).

Design goal: PREVENT missed appointments, not just report them.

Every appointment confirmation or reminder found in iMessage is immediately
written to open_items.md as a real OI. That OI shows up in every catch-up
until the appointment date passes, at which point the skill auto-closes it.
No catch-up AI involvement needed — the OI is written directly by this skill.

Lifecycle:
  confirmation arrives → OI created with deadline = appointment date
  every catch-up       → OI visible in open items until appointment done
  day after appt       → skill auto-closes OI (status: done)

Lookback: 90 days — catches advance confirmations like "your <date> appointment"
received today, as well as same-day reminders.

Skills registry entry (config/skills.yaml):
  imessage_appointments:
    enabled: true
    priority: P0
    cadence: every_run
    safety_critical: true
    requires_vault: false

Ref: config/Artha.core.md §2 Step 4 (iMessage connector)
"""
from __future__ import annotations

import os
import platform
import re
import shutil
import sqlite3
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from lib.calendar_time import owner_zone
from lib.private_overrides import private_override

from .base_skill import BaseSkill

# ── Constants ────────────────────────────────────────────────────────────────

_IMESSAGE_DB = Path.home() / "Library" / "Messages" / "chat.db"
_TMP_DB = Path(os.environ.get("TMPDIR", "/tmp")) / "artha_appt_snap.sqlite"
_APPLE_EPOCH_OFFSET = 978_307_200
_NANOSECOND_THRESHOLD = 1_000_000_000_000
_LOOKBACK_DAYS = 90          # catch advance confirmations weeks/months in advance
_VIA_TAG = "imessage_appointments"   # marks OIs owned by this skill
_CLOSED_STATUSES = ("done", "closed", "not_proceeding", "expired")   # every status that means "finished"

# ── Appointment detection patterns ───────────────────────────────────────────

_APPT_SIGNAL_PHRASES = re.compile(
    r"\b(?:appointment|appt\.?|visit|consultation|check-?up|follow-?up"
    r"|scheduled|reminder|confirm(?:ation)?|rescheduled)\b",
    re.IGNORECASE,
)

_PROVIDER_SENDER_HINTS = re.compile(
    r"orthodontic|dental|dentist|pediatric|clinic|health|medical|hospital"
    r"|therapy|therapist|counselor|doctor|physician|optometry|vision"
    r"|urgent\s*care|surgery|ortho|chiropract|physical\s*therapy"
    r"|school|teacher|veterinary|vet\b",
    re.IGNORECASE,
)

_GREETING_RE = re.compile(
    r"\b(?:hi|hello|hey|dear|good\s+\w+)\s+([A-Z][a-z]{2,15})\b",
    re.IGNORECASE,
)

_DATE_PATTERNS: List[Tuple[str, str]] = [
    (r"(?P<month>Jan(?:uary)?|Feb(?:ruary)?|Mar(?:ch)?|Apr(?:il)?|May|Jun(?:e)?"
     r"|Jul(?:y)?|Aug(?:ust)?|Sep(?:tember)?|Oct(?:ober)?|Nov(?:ember)?|Dec(?:ember)?)"
     r"\s+(?P<day>\d{1,2})(?:st|nd|rd|th)?(?:,?\s*(?P<year>\d{4}))?",
     "month_day"),
    (r"(?P<day>\d{1,2})(?:st|nd|rd|th)?\s+(?:of\s+)?"
     r"(?P<month>Jan(?:uary)?|Feb(?:ruary)?|Mar(?:ch)?|Apr(?:il)?|May|Jun(?:e)?"
     r"|Jul(?:y)?|Aug(?:ust)?|Sep(?:tember)?|Oct(?:ober)?|Nov(?:ember)?|Dec(?:ember)?)"
     r"(?:,?\s*(?P<year>\d{4}))?",
     "day_month"),
    (r"(?P<month>\d{1,2})/(?P<day>\d{1,2})/(?P<year>\d{2,4})", "mdy"),
    (r"(?P<year>\d{4})-(?P<month>\d{2})-(?P<day>\d{2})", "iso"),
    (r"\b(?P<rel>today|tomorrow)\b", "relative"),
    (r"\b(?P<weekday>Monday|Tuesday|Wednesday|Thursday|Friday|Saturday|Sunday)\b", "weekday"),
]

_TIME_RE = re.compile(
    r"\b(?P<hour>\d{1,2})(?::(?P<minute>\d{2}))?\s*(?P<ampm>[AaPp]\.?[Mm]\.?)\b"
    r"|\b(?P<hour24>\d{1,2}):(?P<minute24>\d{2})\b"
)

_MONTH_MAP = {
    "jan": 1, "feb": 2, "mar": 3, "apr": 4, "may": 5, "jun": 6,
    "jul": 7, "aug": 8, "sep": 9, "oct": 10, "nov": 11, "dec": 12,
    "january": 1, "february": 2, "march": 3, "april": 4, "june": 6,
    "july": 7, "august": 8, "september": 9, "october": 10,
    "november": 11, "december": 12,
}

_WEEKDAY_MAP = {
    "monday": 0, "tuesday": 1, "wednesday": 2, "thursday": 3,
    "friday": 4, "saturday": 5, "sunday": 6,
}

_PROVIDER_AT_RE = re.compile(
    r"(?:appointment|visit|scheduled)\s+(?:at|with|for)\s+([A-Z][^.,\n]{3,60}?)"
    r"(?:\s+in\s+\w+)?\s*(?:on|at|\.|,|$)",
    re.IGNORECASE,
)
# ── Date / time helpers ───────────────────────────────────────────────────────

def _ts_to_dt(ts: int | float | None) -> Optional[datetime]:
    if ts is None or ts == 0:
        return None
    try:
        if abs(ts) > _NANOSECOND_THRESHOLD:
            ts = ts / 1_000_000_000
        return datetime.fromtimestamp(ts + _APPLE_EPOCH_OFFSET, tz=timezone.utc)
    except (OSError, OverflowError, ValueError):
        return None


def _parse_date(text: str, ref: date) -> Optional[date]:
    for pattern, fmt in _DATE_PATTERNS:
        m = re.search(pattern, text, re.IGNORECASE)
        if not m:
            continue
        try:
            if fmt == "relative":
                return ref if m.group("rel").lower() == "today" else ref + timedelta(days=1)
            if fmt == "weekday":
                wd = _WEEKDAY_MAP[m.group("weekday").lower()]
                delta = (wd - ref.weekday()) % 7 or 7
                return ref + timedelta(days=delta)
            if fmt in ("month_day", "day_month"):
                month = _MONTH_MAP[m.group("month").lower()[:3]]
                day = int(m.group("day"))
                year = int(m.group("year")) if m.group("year") else ref.year
                d = date(year, month, day)
                if (d - ref).days < -30:
                    d = date(year + 1, month, day)
                return d
            if fmt == "mdy":
                mo, dy, yr = int(m.group("month")), int(m.group("day")), int(m.group("year"))
                return date(yr + (2000 if yr < 100 else 0), mo, dy)
            if fmt == "iso":
                return date(int(m.group("year")), int(m.group("month")), int(m.group("day")))
        except (ValueError, KeyError):
            continue
    return None


def _parse_time(text: str) -> Optional[str]:
    m = _TIME_RE.search(text)
    if not m:
        return None
    try:
        if m.group("ampm"):
            h, mn = int(m.group("hour")), int(m.group("minute") or 0)
            ampm = m.group("ampm").replace(".", "").upper()
            if ampm == "PM" and h != 12:
                h += 12
            elif ampm == "AM" and h == 12:
                h = 0
            return f"{h:02d}:{mn:02d}"
        return f"{int(m.group('hour24')):02d}:{int(m.group('minute24')):02d}"
    except (ValueError, TypeError):
        return None


def _extract_provider(text: str, phone: str, known: Optional[str]) -> str:
    if known:
        return known
    m = _PROVIDER_AT_RE.search(text)
    if m:
        return m.group(1).strip().rstrip(".")
    return phone or "Unknown Provider"


def _extract_person(text: str) -> Optional[str]:
    clean = text.encode("ascii", "ignore").decode("ascii")
    m = _GREETING_RE.search(clean)
    if m:
        name = m.group(1)
        if name.lower() not in {"there", "you", "all", "everyone", "team", "sir", "ma", "dear"}:
            return name
    return None


def _severity(appt_date: date, today: date) -> str:
    delta = (appt_date - today).days
    if delta < 0:
        return "past"
    if delta == 0:
        return "🔴"
    if delta <= 2:
        return "🟠"
    if delta <= 7:
        return "🟡"
    return "📅"


# ── open_items.md management ─────────────────────────────────────────────────

_OI_BLOCK_RE = re.compile(
    r"^(- id: OI-\d+.*?)(?=^- id: OI-|\Z)",
    re.MULTILINE | re.DOTALL,
)
_OI_FIELD_RE = re.compile(r"^(?:- |  )(\w+): (.+)$", re.MULTILINE)


def _parse_oi_blocks(text: str) -> List[Dict[str, str]]:
    """Extract all OI dicts from open_items.md text."""
    items = []
    for m in _OI_BLOCK_RE.finditer(text):
        block = m.group(1)
        item: Dict[str, str] = {"_block": block}
        for fm in _OI_FIELD_RE.finditer(block):
            item[fm.group(1)] = fm.group(2).strip().strip('"')
        if "id" in item:
            items.append(item)
    return items


def _next_oi_id(items: List[Dict[str, str]]) -> str:
    ids = []
    for it in items:
        m = re.match(r"OI-(\d+)", it.get("id", ""))
        if m:
            ids.append(int(m.group(1)))
    return f"OI-{max(ids) + 1:03d}" if ids else "OI-001"


def _oi_description(appt: Dict[str, Any]) -> str:
    who = f"{appt['person']} — " if appt["person"] else ""
    when = f" at {appt['time']}" if appt["time"] else ""
    return f"{who}{appt['provider']} appointment on {appt['date']}{when}. Source: iMessage confirmation."


def _oi_matches_appt(oi: Dict[str, str], appt: Dict[str, Any]) -> bool:
    """True if this OI was created for this appointment (provider + date match)."""
    if oi.get("via", "").strip() != _VIA_TAG:
        return False
    desc = oi.get("description", "").lower()
    provider_key = appt["provider"].lower()[:25]
    date_key = appt["date"] or ""
    if provider_key in desc and date_key in desc:
        return True
    # The provider text may have been edited (for example a phone number replaced by a name):
    # the same date and clock time on a skill-owned item is still the same appointment.
    time_key = appt.get("time")
    return bool(time_key and date_key and date_key in desc and f"at {time_key}" in desc)


def _sync_ois(
    oi_path: Path,
    appointments: List[Dict[str, Any]],
    today: date,
) -> Tuple[int, int]:
    """
    Sync open_items.md with detected appointments.
    - Creates OIs for appointments that don't have one yet.
    - Marks OIs done when the appointment date has passed (day after).
    Returns (created_count, closed_count).
    """
    if not oi_path.exists():
        return 0, 0

    text = oi_path.read_text(encoding="utf-8")
    items = _parse_oi_blocks(text)
    created = 0
    closed = 0

    # Auto-close past appointment OIs (appointment was yesterday or earlier)
    modified_text = text
    for oi in items:
        if oi.get("via", "").strip() != _VIA_TAG:
            continue
        if oi.get("status", "").strip() in _CLOSED_STATUSES:
            continue
        deadline_str = oi.get("deadline", "").strip()
        if not deadline_str:
            continue
        try:
            dl = date.fromisoformat(deadline_str)
        except ValueError:
            continue
        if dl < today:  # appointment date has passed
            old_block = oi["_block"]
            new_block = (
                old_block
                .replace("\n  status: open", f"\n  status: done")
                + f"  closed_date: {today.isoformat()}\n"
                + f'  closed_notes: "Appointment date passed — auto-closed by imessage_appointments skill."\n'
            )
            modified_text = modified_text.replace(old_block, new_block, 1)
            closed += 1

    # Re-parse after closures to get current state for dedup check
    items_after_close = _parse_oi_blocks(modified_text)

    # Create new OIs for appointments not yet tracked
    new_entries: List[str] = []
    for appt in appointments:
        if not appt.get("date"):
            continue
        already_tracked = any(_oi_matches_appt(oi, appt) for oi in items_after_close)
        if already_tracked:
            continue

        new_id = _next_oi_id(items_after_close)
        appt_date_obj = date.fromisoformat(appt["date"])
        priority = "P0" if (appt_date_obj - today).days <= 0 else "P1"
        desc = _oi_description(appt)

        entry = (
            f"\n- id: {new_id}\n"
            f"  date_added: {today.isoformat()}\n"
            f"  source_domain: calendar\n"
            f'  description: "{desc}"\n'
            f"  deadline: {appt['date']}\n"
            f"  priority: {priority}\n"
            f"  status: open\n"
            f"  via: {_VIA_TAG}\n"
            f'  todo_id: ""\n'
        )
        new_entries.append(entry)
        # Add synthetic entry so next_id increments correctly
        items_after_close.append({"id": new_id, "via": _VIA_TAG})
        created += 1

    if new_entries or closed:
        # Insert new OIs after the "## Active" header
        if new_entries:
            active_marker = "## Active\n"
            if active_marker in modified_text:
                modified_text = modified_text.replace(
                    active_marker,
                    active_marker + "".join(new_entries),
                    1,
                )
            else:
                modified_text += "".join(new_entries)
        from lib.state_writer import write_current

        write_current(oi_path, modified_text, domain="open_items", source="imessage_appointments")

    return created, closed


# ── Skill class ───────────────────────────────────────────────────────────────

class IMessageAppointmentsSkill(BaseSkill):
    """
    iMessage appointment tracker.

    On every run:
    1. Scans iMessage DB (90-day lookback) for appointment confirmations/reminders.
    2. Creates OIs in open_items.md for any new appointment not yet tracked.
    3. Auto-closes OIs whose appointment date has passed.
    4. Returns a summary of all open upcoming appointments.
    """

    def __init__(self, artha_dir: Optional[str] = None) -> None:
        super().__init__(name="imessage_appointments")
        self._artha_dir = Path(artha_dir) if artha_dir else Path.cwd()

    @property
    def _oi_path(self) -> Path:
        return self._artha_dir / "state" / "open_items.md"

    def pull(self) -> List[Dict[str, Any]]:
        if platform.system() != "Darwin":
            return []
        if not _IMESSAGE_DB.exists():
            return []

        shutil.copy2(_IMESSAGE_DB, _TMP_DB)
        cutoff = datetime.now(timezone.utc) - timedelta(days=_LOOKBACK_DAYS)
        cutoff_ns = int((cutoff.timestamp() - _APPLE_EPOCH_OFFSET) * 1_000_000_000)

        rows: List[Dict[str, Any]] = []
        try:
            con = sqlite3.connect(str(_TMP_DB))
            con.row_factory = sqlite3.Row
            cur = con.cursor()
            cur.execute(
                """
                SELECT
                    m.ROWID         AS rowid,
                    m.date          AS ts,
                    m.text          AS body,
                    m.is_from_me    AS sent,
                    COALESCE(h.id, '') AS phone
                FROM message m
                LEFT JOIN handle h ON m.handle_id = h.ROWID
                WHERE m.date > ?
                  AND m.text IS NOT NULL
                  AND LENGTH(TRIM(m.text)) > 10
                ORDER BY m.date DESC
                LIMIT 5000
                """,
                (cutoff_ns,),
            )
            rows = [dict(r) for r in cur.fetchall()]
            con.close()
        except sqlite3.Error as exc:
            raise RuntimeError(f"iMessage DB read failed: {exc}") from exc
        finally:
            _TMP_DB.unlink(missing_ok=True)
        return rows

    def parse(self, rows: List[Dict[str, Any]]) -> Dict[str, Any]:
        config_dir = str(self._artha_dir / "config")
        zone = owner_zone(config_dir)
        today = datetime.now(zone).date()
        providers = private_override("imessage_appointment_providers", {}, config_dir) or {}
        suppressed = private_override("imessage_appointment_suppress_senders", [], config_dir) or []
        extra_hints = private_override("imessage_appointment_provider_hints", [], config_dir) or []
        providers = providers if isinstance(providers, dict) else {}
        suppressed = suppressed if isinstance(suppressed, list) else []
        hints = [h.lower() for h in extra_hints if isinstance(h, str) and h] if isinstance(extra_hints, list) else []
        appointments: List[Dict[str, Any]] = []
        seen: set[str] = set()

        for row in rows:
            phone = str(row.get("phone") or "").strip()
            body = str(row.get("body") or "").strip()
            if row.get("sent") or phone in suppressed:
                continue
            if not _APPT_SIGNAL_PHRASES.search(body):
                continue
            known = providers.get(phone)
            known = known if isinstance(known, str) else None
            if (not known and not _PROVIDER_SENDER_HINTS.search(body)
                    and not any(hint in body.lower() for hint in hints)):
                continue

            # "today", "tomorrow" and weekday names are relative to when the text was SENT, not to today.
            sent_at = _ts_to_dt(row.get("ts"))
            ref_date = sent_at.astimezone(zone).date() if sent_at else today
            appt_date = _parse_date(body, ref_date)
            appt_time = _parse_time(body)
            provider = _extract_provider(body, phone, known)
            person = _extract_person(body)

            dedup = f"{provider.lower()[:30]}|{appt_date}"
            if dedup in seen:
                continue
            seen.add(dedup)

            # Skip appointments more than 1 day in the past (already done)
            if appt_date and (appt_date - today).days < -1:
                continue

            appointments.append({
                "provider": provider,
                "person": person,
                "date": appt_date.isoformat() if appt_date else None,
                "time": appt_time,
                "severity": _severity(appt_date, today) if appt_date else "📅",
                "phone": phone,
                "snippet": body[:300],
                "received_at": (sent_at or datetime.now(timezone.utc)).isoformat(),
                "days_until": (appt_date - today).days if appt_date else None,
            })

        appointments.sort(key=lambda x: (x["days_until"] is None, x["days_until"] or 9999))

        # Sync OIs: create for new, close for past
        created, closed = 0, 0
        if self._oi_path.exists():
            try:
                created, closed = _sync_ois(self._oi_path, appointments, today)
            except Exception as exc:
                # Non-fatal: log but don't fail the skill
                import logging
                logging.warning(f"imessage_appointments: OI sync failed: {exc}")

        # Read back all open appointment OIs to build the authoritative upcoming list
        open_appt_ois = self._read_open_appt_ois()

        return {
            "appointments_detected": len(appointments),
            "ois_created": created,
            "ois_closed": closed,
            "open_appointments": open_appt_ois,
            "checked_on": today.isoformat(),
            "lookback_days": _LOOKBACK_DAYS,
        }

    def _read_open_appt_ois(self) -> List[Dict[str, str]]:
        """Return all open OIs managed by this skill, sorted by deadline."""
        if not self._oi_path.exists():
            return []
        items = _parse_oi_blocks(self._oi_path.read_text(encoding="utf-8"))
        result = []
        for oi in items:
            if oi.get("via", "").strip() != _VIA_TAG:
                continue
            if oi.get("status", "open").strip() in _CLOSED_STATUSES:
                continue
            result.append({
                "id": oi.get("id", ""),
                "description": oi.get("description", ""),
                "deadline": oi.get("deadline", ""),
                "priority": oi.get("priority", "P1"),
            })
        # Sort by deadline ascending
        result.sort(key=lambda x: x["deadline"] or "9999-99-99")
        return result

    def execute(self) -> Dict[str, Any]:
        result = super().execute()
        if result.get("status") == "success":
            result["summary"] = self._build_summary(result["data"])
        return result

    def _build_summary(self, data: Dict[str, Any]) -> str:
        open_ois = data.get("open_appointments", [])
        if not open_ois:
            return "✅ No upcoming appointments tracked in iMessage."

        today = date.fromisoformat(data["checked_on"])
        lines = [f"📅 Upcoming appointments ({len(open_ois)})"]
        for oi in open_ois:
            dl = oi["deadline"]
            try:
                dl_date = date.fromisoformat(dl)
                days = (dl_date - today).days
                if days < 0:
                    label = f"PAST ({dl})"
                elif days == 0:
                    label = "TODAY 🔴"
                elif days == 1:
                    label = "tomorrow 🟠"
                else:
                    label = f"{dl} ({days}d) {_severity(dl_date, today)}"
            except ValueError:
                label = dl
            lines.append(f"  · {oi['id']} — {oi['description'][:80]}  [{label}]")

        created = data.get("ois_created", 0)
        closed = data.get("ois_closed", 0)
        if created or closed:
            lines.append(f"  (this run: +{created} created, {closed} auto-closed)")
        return "\n".join(lines)

    def to_dict(self) -> Dict[str, Any]:
        result = self.execute()
        return result

    @property
    def compare_fields(self) -> List[str]:
        return ["appointments_detected", "checked_on"]


def get_skill(artha_dir: Optional[str] = None) -> IMessageAppointmentsSkill:
    """Factory called by skill_runner to instantiate this skill."""
    return IMessageAppointmentsSkill(artha_dir=artha_dir)
