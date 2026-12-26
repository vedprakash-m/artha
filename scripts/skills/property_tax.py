"""
property_tax.py — Generic property tax status skill

Reads the parcel ID and provider URL from the user profile
(location.property_tax_url) or falls back to state/home.md.

Ref: standardization.md §7.5.3, T-2.2.x
"""

import re
from pathlib import Path
from typing import Any, Dict, List

import requests
from bs4 import BeautifulSoup

from .base_skill import BaseSkill

_DUE_DATE = (
    r"(?P<date>(?:January|February|March|April|May|June|July|August|September|October|November|December|"
    r"Jan|Feb|Mar|Apr|Jun|Jul|Aug|Sep|Sept|Oct|Nov|Dec)\.?\s+\d{1,2},?\s*\d{4}"
    r"|\d{4}-\d{2}-\d{2}|\d{1,2}/\d{1,2}/\d{4})"
)
_DUE_LABEL = re.compile(
    rf"\b(?:due(?:\s+date)?|payment\s+due(?:\s+date)?|pay(?:ment)?\s+by|deadline)\b"
    rf"\s*(?::|[-–])?\s*(?:on\s+)?{_DUE_DATE}",
    re.IGNORECASE,
)


class PropertyTaxSkill(BaseSkill):
    """
    Generic property tax lookup skill.

    Fetches assessed value and payment due dates from the local county/city
    assessor web portal. Set `location.property_tax_url` in the user profile
    to the portal URL; use `{parcel_id}` as the placeholder for the parcel.
    """

    def __init__(self, parcel_id: str, provider_url: str = ""):
        super().__init__(name="property_tax", priority="P1")
        self.parcel_id = parcel_id.replace("-", "")
        self.provider_url = provider_url

    @property
    def compare_fields(self) -> List[str]:
        return ["next_due_date", "amount_due", "assessed_value"]

    def pull(self) -> str:
        headers = {
            "User-Agent": (
                "Mozilla/5.0 "
                "AppleWebKit/537.36 (KHTML, like Gecko) "
                "Chrome/120.0.0.0 Safari/537.36"
            )
        }
        if not self.provider_url:
            raise ValueError("location.property_tax_url is not configured")
        url = self.provider_url.format(parcel_id=self.parcel_id)
        response = requests.get(url, headers=headers, timeout=15)
        response.raise_for_status()
        return response.text

    def parse(self, raw_data: str) -> Dict[str, Any]:
        soup = BeautifulSoup(raw_data, "html.parser")
        parsed: Dict[str, Any] = {
            "parcel_id": self.parcel_id,
            "next_due_date": None,
            "amount_due": None,
            "assessed_value": None,
            "last_sale_price": None,
            "status": "not_found",
        }
        try:
            body_text = soup.get_text(" ", strip=True)

            from lib.private_overrides import private_override
            pattern = private_override("property_tax_due_pattern", "")
            if isinstance(pattern, str) and pattern.strip():
                date_matches = re.findall(pattern, body_text)
                if date_matches:
                    parsed["next_due_date"] = date_matches[0]
            else:
                due = _DUE_LABEL.search(body_text)
                if due:
                    parsed["next_due_date"] = due.group("date")

            symbol = private_override("currency_symbol", "")
            currency = re.escape(symbol) if isinstance(symbol, str) and symbol else r"[$€£¥]"
            amount_matches = re.findall(rf"{currency}\s*([0-9,]+\.[0-9]{{2}})", body_text)
            if amount_matches:
                parsed["amount_due"] = amount_matches[0]
                parsed["status"] = "extracted"

            val_match = re.search(
                rf"Assessed Value.*?{currency}\s*([0-9,]+)", body_text, re.IGNORECASE | re.DOTALL
            )
            if val_match:
                parsed["assessed_value"] = val_match.group(1).replace(",", "")

            sale_match = re.search(
                rf"Sale Price.*?{currency}\s*([0-9,]+)", body_text, re.IGNORECASE | re.DOTALL
            )
            if sale_match:
                parsed["last_sale_price"] = sale_match.group(1).replace(",", "")

        except Exception as exc:
            parsed["status"] = "parse_error"
            parsed["error"] = str(exc)

        return parsed

    def to_dict(self) -> Dict[str, Any]:
        return {
            "name": self.name,
            "priority": self.priority,
            "parcel_id": self.parcel_id,
            "provider_url": self.provider_url,
        }


def get_skill(artha_dir: Path) -> PropertyTaxSkill:
    """Factory: resolve parcel_id and optional provider URL from profile or state."""
    import sys as _sys
    _sys.path.insert(0, str(artha_dir / "scripts"))

    parcel_id = ""
    provider_url = ""

    # 1. Try profile first
    try:
        from profile_loader import get as _pget, has_profile as _has_profile
        if _has_profile():
            parcel_id = _pget("location.parcel_id", "") or _pget("location.property_parcel_id", "") or ""
            provider_url = _pget("location.property_tax_url", "") or ""
    except Exception:
        pass

    # 2. Fall back to state/home.md for backward compatibility
    if not parcel_id:
        home_state = artha_dir / "state" / "home.md"
        if home_state.exists():
            try:
                text = home_state.read_text()
                labels = ["Parcel ID", "Parcel #"]
                from lib.private_overrides import private_override
                extra = private_override("property_tax_account_label", "", str(artha_dir / "config"))
                if isinstance(extra, str) and extra.strip():
                    labels.append(extra.strip())
                alt = "|".join(re.escape(l) for l in labels)
                match = re.search(rf"(?:{alt}):\s*([\d-]+)", text, re.IGNORECASE)
                if match:
                    parcel_id = match.group(1)
            except Exception:
                pass

    return PropertyTaxSkill(parcel_id=parcel_id, provider_url=provider_url)

