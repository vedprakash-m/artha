"""The document expiry skill must not report "ok" when it found no expiry dates."""
from __future__ import annotations

from pathlib import Path
from datetime import date, timedelta

import pytest

from skills.passport_expiry import PassportExpirySkill


def test_no_recognized_dates_is_unknown_not_ok():
    out = PassportExpirySkill(Path(".")).parse("- **Document**: [REDACTED]\nnothing with a date\n")
    assert out["highest_alert"] == "unknown" and out["passports"] == [] and "message" in out


def test_a_recognized_far_future_date_is_still_ok():
    out = PassportExpirySkill(Path(".")).parse("passport_expiry: 2099-01-01\nholder: Test\n")
    assert out["highest_alert"] == "ok" and len(out["passports"]) == 1
    assert out["passports"][0]["holder"] == "Test"


def test_empty_state_keeps_the_vault_hint():
    assert PassportExpirySkill(Path(".")).parse("")["vault_required"] is True


@pytest.mark.parametrize("kind", ["work_permit", "study_permit", "residence_permit", "family_permit", "visitor_permit"])
def test_permit_paths_share_the_same_expiry_alert(kind):
    expiry = (date.today() + timedelta(days=20)).isoformat()
    out = PassportExpirySkill(Path(".")).parse(f"{kind}_expiry: {expiry}\n")
    assert out["passports"] == []
    assert out["permits"] == [{
        "kind": kind, "expiry_date": expiry, "days_remaining": 20, "alert_level": "critical",
    }]
    assert out["highest_alert"] == "critical" and out["expiring_soon_count"] == 1
