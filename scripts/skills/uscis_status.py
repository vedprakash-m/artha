import requests
import json
from typing import Dict, Any, List
import re
from pathlib import Path
from .base_skill import BaseSkill
from lib.private_overrides import private_override

class USCISStatusSkill(BaseSkill):
    """
    Skill to check case status using the public API.

    Example: receipt <RECEIPT>, case status pending.
    """
    
    API_URL = "https://egov.uscis.gov/csol-api/case-statuses/{receipt_number}"
    
    def __init__(self, receipt_numbers: List[str]):
        super().__init__(name="uscis_status", priority="P0")
        self.receipt_numbers = receipt_numbers

    def pull(self) -> Dict[str, Any]:
        """Fetch status for all receipt numbers."""
        results = {}
        headers = {
            "User-Agent": "Mozilla/5.0 AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36",
            "Accept": "application/json",
            "Referer": "https://egov.uscis.gov/casestatus/mycasestatus.do"
        }
        
        for receipt in self.receipt_numbers:
            url = self.API_URL.format(receipt_number=receipt)
            try:
                response = requests.get(url, headers=headers, timeout=10)
                if response.status_code == 200:
                    results[receipt] = response.json()
                elif response.status_code == 403:
                    results[receipt] = {
                        "error": (
                            "HTTP 403 — USCIS API is blocking requests from this IP address "
                            "or network (common on cloud/VPN). Check status manually at "
                            "https://egov.uscis.gov/casestatus/mycasestatus.do"
                        ),
                        "blocked": True,
                    }
                else:
                    results[receipt] = {
                        "error": f"HTTP {response.status_code}",
                        "text": response.text[:500],
                    }
            except Exception as e:
                results[receipt] = {"error": str(e)}
        
        return results

    def parse(self, raw_data: Dict[str, Any]) -> Dict[str, Any]:
        """Extract status and text from the API response."""
        parsed = {}
        for receipt, info in raw_data.items():
            if "error" in info:
                parsed[receipt] = {"status": "error", "message": info["error"]}
                continue
            
            # The API returns a CaseStatusResponse object
            # Path: CaseStatusResponse -> caseStatus -> statusAttributes -> [statusDetail, statusType]
            try:
                cs = info.get("CaseStatusResponse", {}).get("caseStatus", {})
                status_attr = cs.get("statusAttributes", {})
                
                parsed[receipt] = {
                    "status_type": status_attr.get("statusType"),
                    "status_details": status_attr.get("statusDetail"),
                    "last_updated": cs.get("statusDate"),
                    "form_type": cs.get("formType")
                }
            except Exception as e:
                parsed[receipt] = {"status": "parse_error", "message": str(e)}
                
        return parsed

    @property
    def compare_fields(self) -> list[str]:
        # A change in status_type or status_details is meaningful
        return ["status_type", "status_details"]

    def to_dict(self) -> Dict[str, Any]:
        return {
            "name": self.name,
            "priority": self.priority,
            "receipt_numbers": self.receipt_numbers
        }

_TERMINAL_STATUSES = re.compile(
    r"\b(approved|card\s+was\s+delivered|case\s+closed|granted|"
    r"permanently\s+resident|status:\s*approved|status:\s*closed|status:\s*done)\b",
    re.IGNORECASE,
)

def get_skill(artha_dir: Path) -> USCISStatusSkill:
    """Factory function to instantiate the skill with data from state files.

    Only includes receipt numbers where the surrounding context does NOT indicate
    an approved/closed/terminal status. Approved cases are never queried — there
    is no actionable information to retrieve once a case is approved.
    """
    immigration_state = artha_dir / "state" / "immigration.md"
    receipts = []
    configured_terminal = private_override("case_terminal_statuses", [])

    if immigration_state.exists():
        text = immigration_state.read_text(encoding="utf-8")
        lines = text.splitlines()

        prefixes = private_override("case_receipt_prefixes", [])
        prefix = "(?:" + "|".join(re.escape(p) for p in prefixes if isinstance(p, str) and p) + ")" if isinstance(prefixes, list) and prefixes else r"[A-Z]{3}"
        receipt_re = re.compile(rf"\b{prefix}\d{{10}}\b")

        # Two passes: first mark approved, then collect only those never marked approved
        approved: set[str] = set()
        found: set[str] = set()

        for i, line in enumerate(lines):
            for match in receipt_re.finditer(line):
                receipt = match.group()
                found.add(receipt)
                context_start = max(0, i - 3)
                context_end = min(len(lines), i + 4)
                context = "\n".join(lines[context_start:context_end])
                if _TERMINAL_STATUSES.search(context) or (isinstance(configured_terminal, list) and any(isinstance(term, str) and term and re.search(rf"\b{re.escape(term)}\b", context, re.I) for term in configured_terminal)):
                    approved.add(receipt)

        # Only check receipts that were NEVER seen in an approved context
        receipts = [r for r in found if r not in approved]

    return USCISStatusSkill(receipt_numbers=receipts)
