from __future__ import annotations

from catchup_core import shadow as sh
from catchup_core.scorecard import score

BRIEFING = """ARTHA · Sunday
━━━━━━━━━━━━━━━━━━━━
🔴 CRITICAL
- Library card registration closes 10/19
- Museum membership renewal window opens
🟠 URGENT
• Choir rehearsal notice unread
1. Bicycle service booking
🟡 FYI
- Community newsletter
"""


def test_extracts_only_critical_and_urgent_bullets():
    assert sh.incumbent_items(BRIEFING) == [
        "Library card registration closes 10/19", "Museum membership renewal window opens",
        "Choir rehearsal notice unread", "Bicycle service booking"]


def test_no_sections_no_items():
    assert sh.incumbent_items("Nothing urgent.\n- a bullet") == []


def test_unlabeled_items_need_review_and_are_not_matched():
    items = sh.incumbent_items(BRIEFING)
    labels = {"Library card registration closes 10/19": "community:member1:registration"}
    c = sh.compare(["community:member1:registration", "community:member2:submission"], items, labels)
    assert c.matched == ("community:member1:registration",)
    assert c.core_only == ("community:member2:submission",)
    assert len(c.needs_review) == 3 and not c.clean


def test_labeled_item_the_core_missed_is_a_regression():
    items = ["Museum membership renewal window opens"]
    c = sh.compare([], items, {items[0]: "community:document_renewal"})
    assert c.incumbent_only == ("community:document_renewal",) and not c.clean
    case = sh.as_case("c1", c, quiet_claim=False, coverage_complete=True, citations_resolve=True)
    s = score([case])
    assert not s.passes and s.regressions_vs_incumbent == 1


def test_parity_scores_clean():
    items = ["Library card registration closes 10/19"]
    c = sh.compare(["community:member1:registration"], items, {items[0]: "community:member1:registration"})
    assert c.clean
    assert score([sh.as_case("c", c, quiet_claim=False, coverage_complete=True, citations_resolve=True)]).passes
