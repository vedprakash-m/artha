#!/usr/bin/env python3
"""
scripts/skills/mental_health_utilization.py — Benefit usage tracker.

Opt-in benefit usage and appointment cadence tracking.

Skill contract:
  - Reads the benefit-program table in the Behavioral Health section of state/health.md
  - Parses sessions used vs. limit
  - Alerts: 🟠 if sessions_used / session_limit >= 0.8
  - Alerts: 🟡 if last therapy appointment was >30 days ago and frequency is
    weekly/biweekly (possible care gap)
  - NEVER accesses or interprets clinical content
  - NEVER stores diagnosis, clinical notes, or treatment details

Requirements:
  - Feature flag: connect.domains.mental_health_extension: true
  - State: state/health.md.age must be decryptable (vault required)

"""
from __future__ import annotations

import re
import sys
from datetime import date, datetime, timezone, timedelta
from pathlib import Path
from typing import Any
from .base_skill import BaseSkill, read_state_text

_ARTHA_DIR = Path(__file__).resolve().parent.parent.parent
if str(_ARTHA_DIR) not in sys.path:
    sys.path.insert(0, str(_ARTHA_DIR))

# ---------------------------------------------------------------------------
# Feature flag guard
# ---------------------------------------------------------------------------

def _mental_health_enabled() -> bool:
    try:
        from lib.config_loader import load_config  # noqa: PLC0415
        cfg = load_config("artha_config")
        return bool(cfg.get("connect", {}).get("domains", {}).get("mental_health_extension", False))
    except Exception:
        return False


# ---------------------------------------------------------------------------
# State parsing helpers
# ---------------------------------------------------------------------------

def _parse_eap_section(health_text: str) -> list[dict]:
    """Parse ### EAP / Benefits table from health.md text."""
    records: list[dict] = []
    in_section = False
    in_table = False

    for line in health_text.splitlines():
        if line.strip() == "### EAP / Benefits":
            in_section = True
            in_table = False
            continue
        if in_section and line.startswith("### "):
            # Next subsection — stop
            break
        if in_section and line.startswith("| Benefit"):
            in_table = True
            continue  # header row
        if in_section and in_table and re.match(r"^\|[-| ]+\|", line):
            continue  # separator row
        if in_section and in_table and line.startswith("|"):
            parts = [p.strip() for p in line.split("|") if p.strip()]
            if len(parts) >= 4:
                try:
                    used = int(re.sub(r"[^\d]", "", parts[2]) or "0")
                    limit = int(re.sub(r"[^\d]", "", parts[3]) or "0")
                except ValueError:
                    used = 0
                    limit = 0
                records.append({
                    "benefit": parts[0],
                    "provider": parts[1],
                    "sessions_used": used,
                    "session_limit": limit,
                    "resets": parts[4] if len(parts) > 4 else "",
                })

    return records


def _parse_appointments_section(health_text: str) -> list[dict]:
    """Parse ### Appointments table from ## Behavioral Health section."""
    records: list[dict] = []
    in_bh = False
    in_section = False
    in_table = False

    for line in health_text.splitlines():
        if line.strip() == "## Behavioral Health":
            in_bh = True
            continue
        if in_bh and line.startswith("## ") and line.strip() != "## Behavioral Health":
            break  # left behavioral health section
        if in_bh and line.strip() == "### Appointments":
            in_section = True
            in_table = False
            continue
        if in_bh and in_section and line.startswith("### "):
            break
        if in_bh and in_section and line.startswith("| Person"):
            in_table = True
            continue
        if in_bh and in_section and in_table and re.match(r"^\|[-| ]+\|", line):
            continue
        if in_bh and in_section and in_table and line.startswith("|"):
            parts = [p.strip() for p in line.split("|") if p.strip()]
            if len(parts) >= 4:
                records.append({
                    "person": parts[0],
                    "provider": parts[1],
                    "type": parts[2],
                    "next_appointment": parts[3],
                    "frequency": parts[4] if len(parts) > 4 else "",
                })

    return records


def _days_since(date_str: str) -> int | None:
    """Parse a date string and return days elapsed since then. Returns None if unparseable."""
    for fmt in ("%Y-%m-%d", "%B %d, %Y", "%b %d, %Y", "%m/%d/%Y"):
        try:
            dt = datetime.strptime(date_str, fmt).date()
            return (date.today() - dt).days
        except ValueError:
            continue
    return None


# ---------------------------------------------------------------------------
# Main skill entry point
# ---------------------------------------------------------------------------

def run(artha_dir: Path) -> dict[str, Any]:
    """Execute the benefit usage tracker.

    Returns a dict with keys: alerts (list[str]), summary (str).
    Returns early if feature flag is disabled.
    """
    if not _mental_health_enabled():
        return {"alerts": [], "summary": "mental_health_extension: disabled (opt-in feature)"}

    if not (artha_dir / "state" / "health.md").exists() and not (artha_dir / "state" / "health.md.age").exists():
        return {"alerts": [], "summary": "health state file not found"}
    health_text = read_state_text(artha_dir, "health")
    if not health_text:
        return {"alerts": [], "summary": "health state unreadable"}

    alerts: list[str] = []

    # --- EAP utilization check ---
    eap_records = _parse_eap_section(health_text)
    for rec in eap_records:
        if rec["session_limit"] > 0:
            ratio = rec["sessions_used"] / rec["session_limit"]
            if ratio >= 0.8:
                pct = int(ratio * 100)
                alerts.append(
                    f"🟠 EAP ({rec['benefit']}): {rec['sessions_used']}/{rec['session_limit']} sessions used "
                    f"({pct}%) — limit approaching. Resets: {rec['resets'] or 'unknown'}."
                )

    # --- Therapy appointment cadence check ---
    appt_records = _parse_appointments_section(health_text)
    for rec in appt_records:
        freq = rec["frequency"].lower()
        if freq in ("weekly", "biweekly", "bi-weekly", "every 2 weeks"):
            # Check if last appointment was too long ago
            days = _days_since(rec["next_appointment"])
            if days is not None and days > 30:
                alerts.append(
                    f"🟡 Therapy care gap: last appointment for {rec['person']} "
                    f"was {days} days ago (frequency: {rec['frequency']}). "
                    "Consider scheduling a session."
                )

    if not eap_records and not appt_records:
        summary = "Behavioral Health section not yet populated in health state."
    else:
        eap_summary = (
            f"{len(eap_records)} EAP benefit(s) tracked"
            if eap_records else "No EAP records"
        )
        appt_summary = (
            f"{len(appt_records)} behavioral health appointment(s) tracked"
            if appt_records else "No behavioral health appointments"
        )
        summary = f"{eap_summary}. {appt_summary}."

    return {"alerts": alerts, "summary": summary}


class BenefitUsageTracker(BaseSkill):
    def __init__(self, artha_dir: Path):
        super().__init__(name="mental_health_utilization", priority="P1")
        self.artha_dir = artha_dir

    @property
    def compare_fields(self) -> list[str]:
        return ["alerts", "summary"]

    def pull(self) -> dict[str, Any]:
        return run(self.artha_dir)

    def parse(self, raw_data: dict[str, Any]) -> dict[str, Any]:
        return raw_data

    def to_dict(self) -> dict[str, Any]:
        return {"name": self.name, "priority": self.priority}


def get_skill(artha_dir: Path) -> BenefitUsageTracker:
    return BenefitUsageTracker(artha_dir)
