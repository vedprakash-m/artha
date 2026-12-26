"""
scripts/skills/passport_expiry.py — Document expiry tracker skill.

Reads passport expiry dates from the decrypted immigration state file
(``state/immigration.md.age`` → ``state/immigration.md``) and computes
days-to-expiry for each passport on file.

Raises alerts:
  - Configurable critical, urgent and standard alert windows

``requires_vault: true`` — this skill cannot run unless the vault is decrypted.
It exits gracefully (non-blocking) when the decrypted state file is absent.

Skills registry entry (config/skills.yaml):
  passport_expiry:
    enabled: true
    priority: P1
    cadence: every_run
    requires_vault: true
    safety_critical: false

"""
from __future__ import annotations

import re
import sys
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Any

from .base_skill import BaseSkill, read_state_text
from lib.private_overrides import private_override

# Days-to-expiry thresholds
_CRITICAL_DAYS = 30
_URGENT_DAYS = 60
_STANDARD_DAYS = 90

# Regex patterns to find passport expiry in immigration.md markdown content
_EXPIRY_PATTERNS = [
    # "passport_expiry: 2000-01-01" (YAML front-matter or inline YAML)
    re.compile(r"passport_expiry:\s*(\d{4}-\d{2}-\d{2})", re.IGNORECASE),
    # "Expires: January 1, 2000" or "expiry: Jan 1, 2000"
    re.compile(r"(?:expir(?:y|es|ation)[:\s]+)(\w+ \d{1,2},?\s*\d{4})", re.IGNORECASE),
    # "valid through: 01/01/2000"
    re.compile(r"valid\s+through[:\s]+(\d{1,2}/\d{1,2}/\d{4})", re.IGNORECASE),
    # "expires 2000-01-01"
    re.compile(r"\bexpires?\s+(\d{4}-\d{2}-\d{2})\b", re.IGNORECASE),
]

# Patterns for passport holder name (to label alerts)
_HOLDER_PATTERNS = [
    # "passport_holder: Example Person" or "holder: Primary User"
    re.compile(r"passport_holder:\s*(.+)", re.IGNORECASE),
    re.compile(r"holder:\s*(.+)", re.IGNORECASE),
]


def _parse_date(date_str: str) -> date | None:
    """Try multiple date formats. Returns None if unparseable."""
    formats = [
        "%Y-%m-%d",             # ISO: 2000-01-01
        "%B %d, %Y",            # "January 1, 2000"
        "%B %d %Y",             # "January 1 2000"
        "%b %d, %Y",            # "Jan 1, 2000"
        "%b %d %Y",             # "Jan 1 2000"
        "%m/%d/%Y",             # 01/01/2000
        "%d/%m/%Y",             # 01/01/2000 (international format)
    ]
    date_str = date_str.strip().rstrip(".")
    for fmt in formats:
        try:
            return datetime.strptime(date_str, fmt).date()
        except ValueError:
            continue
    return None


def _extract_passports(text: str) -> list[dict]:
    """Parse immigration.md text and extract passport expiry records.

    Returns list of dicts:
        {"holder": str, "expiry_date": date, "days_remaining": int, "alert_level": str}
    """
    entries: list[dict] = []

    # Split content into blocks — look for YAML-like passport blocks
    # Pattern: look for "passport:" sections potentially wrapped by "---"
    # Also handle free-form markdown with inline expiry mentions

    # Try extracting holder separately to label results
    # Find all expiry dates first
    found_expiries: list[date] = []
    for pattern in _EXPIRY_PATTERNS:
        for m in pattern.finditer(text):
            d = _parse_date(m.group(1))
            if d is not None and d not in found_expiries:
                found_expiries.append(d)

    # Try to find holders to label them
    found_holders: list[str] = []
    for pattern in _HOLDER_PATTERNS:
        for m in pattern.finditer(text):
            name = m.group(1).strip()
            if name and name not in found_holders:
                found_holders.append(name)

    for i, expiry_date in enumerate(found_expiries):
        holder = found_holders[i] if i < len(found_holders) else ("Primary" if i == 0 else f"Person {i+1}")
        entries.append({"holder": holder, **_expiry_alert(expiry_date)})
    return entries


def _expiry_alert(expiry_date: date) -> dict:
    thresholds = private_override("passport_expiry_thresholds", {})
    if not isinstance(thresholds, dict):
        thresholds = {}
    critical = thresholds.get("critical")
    urgent = thresholds.get("urgent")
    standard = thresholds.get("standard")
    critical = critical if isinstance(critical, int) else _CRITICAL_DAYS
    urgent = urgent if isinstance(urgent, int) else _URGENT_DAYS
    standard = standard if isinstance(standard, int) else _STANDARD_DAYS
    remaining = (expiry_date - date.today()).days
    level = ("critical" if remaining <= critical else "urgent" if remaining <= urgent
             else "standard" if remaining <= standard else "ok")
    return {"expiry_date": expiry_date.isoformat(), "days_remaining": remaining, "alert_level": level}


def _extract_permits(text: str) -> list[dict]:
    fields = r"(work_permit|study_permit|residence_permit|family_permit|visitor_permit)_expiry"
    permits = []
    seen = set()
    for match in re.finditer(rf"^[ \t]*(?:-[ \t]+)?{fields}:[ \t]*['\"]?([^'\"\r\n#]+)",
                             text, flags=re.IGNORECASE | re.MULTILINE):
        kind, raw_date = match.groups()
        expiry = _parse_date(raw_date)
        key = (kind.lower(), expiry)
        if expiry is not None and key not in seen:
            seen.add(key)
            permits.append({"kind": key[0], **_expiry_alert(expiry)})
    return permits


class PassportExpirySkill(BaseSkill):
    """Check passport expiry dates from decrypted immigration state."""

    def __init__(self, artha_dir: Path) -> None:
        super().__init__(name="passport_expiry", priority="P1")
        self._artha_dir = artha_dir
        self._state_file = artha_dir / "state" / "immigration.md"

    def pull(self) -> str:
        """Read the immigration state (plaintext if present, else decrypted in memory)."""
        return read_state_text(self._artha_dir, "immigration")

    def parse(self, raw_data: str) -> dict[str, Any]:
        """Extract passport expiry records from the state file content."""
        if not raw_data:
            return {"passports": [], "vault_required": True, "message": "immigration.md not found (vault may be locked)"}

        passports = _extract_passports(raw_data)
        permits = _extract_permits(raw_data)
        if not passports and not permits:
            # Finding nothing is not the same as "ok": say so, instead of giving false assurance.
            return {
                "passports": [],
                "expiring_soon_count": 0,
                "highest_alert": "unknown",
                "message": "no passport expiry dates recognized in the immigration state; check travel state or the passports",
            }
        documents = passports + permits
        expiring_soon = [p for p in documents if p["alert_level"] != "ok"]
        any_critical = any(p["alert_level"] == "critical" for p in documents)
        any_urgent = any(p["alert_level"] == "urgent" for p in documents)

        return {
            "passports": passports,
            **({"permits": permits} if permits else {}),
            "expiring_soon_count": len(expiring_soon),
            "highest_alert": "critical" if any_critical else ("urgent" if any_urgent else ("standard" if expiring_soon else "ok")),
        }

    @property
    def compare_fields(self) -> list[str]:
        # Alert if any passport's alert_level changes or days_remaining crosses a threshold
        return ["expiring_soon_count", "highest_alert"]

    def to_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "priority": self.priority,
            "requires_vault": True,
            "state_file": str(self._state_file),
        }


def get_skill(artha_dir: Path) -> PassportExpirySkill:
    """Factory function — instantiate the skill for the given Artha root."""
    return PassportExpirySkill(artha_dir=artha_dir)
