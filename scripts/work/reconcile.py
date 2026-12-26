"""scripts/work/reconcile.py — Plan-vs-actual reconciliation for reflection loop.

Two-pass strategy:
  Pass 1 (match_by_id): deterministic exact CF_ID / task_id match — no LLM.
  Pass 2 (LLM-assisted): injectable matcher for fuzzy title similarity — mocked in tests.

The fuzzy match boundary is a Protocol so all unit tests stay LLM-free.

"""
from __future__ import annotations

from dataclasses import dataclass
from typing import List, Optional, Protocol, Tuple


# ---------------------------------------------------------------------------
# Data types
# ---------------------------------------------------------------------------

@dataclass
class PlannedItem:
    """An item that was planned or carried forward from a previous cycle."""
    title: str
    cf_id: Optional[str] = None    # e.g. "CF-20260328-001"
    task_id: Optional[str] = None  # e.g. ADO work-item ID


@dataclass
class ActualItem:
    """An item that was actually accomplished during the cycle."""
    title: str
    cf_id: Optional[str] = None
    task_id: Optional[str] = None
    completed: bool = False


@dataclass
class ReconcileResult:
    """Output of reconcile_plan_to_actual."""
    matched: List[Tuple[PlannedItem, ActualItem]]
    unmatched_planned: List[PlannedItem]
    unmatched_actual: List[ActualItem]


# ---------------------------------------------------------------------------
# LLM matcher protocol — inject a mock in unit tests
# ---------------------------------------------------------------------------

class LLMMatcher(Protocol):
    """Injectable semantic matcher. The real implementation calls an LLM.
    Unit tests inject a MockLLMMatcher so no real LLM is ever invoked."""

    def match(
        self,
        planned: List[PlannedItem],
        actual: List[ActualItem],
    ) -> List[Tuple[PlannedItem, ActualItem]]:
        ...


# ---------------------------------------------------------------------------
# Pass 1: deterministic ID match
# ---------------------------------------------------------------------------

def match_by_id(
    planned: List[PlannedItem],
    actual: List[ActualItem],
) -> ReconcileResult:
    """Pass 1: deterministic exact-ID match. No LLM. Fully unit-testable.

    Tries CF_ID first, then task_id. Each actual item can only be matched once.
    """
    matched: List[Tuple[PlannedItem, ActualItem]] = []
    remaining_planned: List[PlannedItem] = []
    remaining_actual: List[ActualItem] = list(actual)

    for p in planned:
        found: Optional[ActualItem] = None

        if p.cf_id:
            found = next(
                (a for a in remaining_actual if a.cf_id == p.cf_id),
                None,
            )
        if found is None and p.task_id:
            found = next(
                (a for a in remaining_actual if a.task_id == p.task_id),
                None,
            )

        if found is not None:
            matched.append((p, found))
            remaining_actual.remove(found)
        else:
            remaining_planned.append(p)

    return ReconcileResult(
        matched=matched,
        unmatched_planned=remaining_planned,
        unmatched_actual=remaining_actual,
    )


# ---------------------------------------------------------------------------
# Full two-pass reconciliation
# ---------------------------------------------------------------------------

def reconcile_plan_to_actual(
    planned: List[PlannedItem],
    actual: List[ActualItem],
    llm_matcher: Optional[LLMMatcher] = None,
) -> ReconcileResult:
    """Full two-pass reconciliation.

    Pass 1: deterministic ID match (always runs).
    Pass 2: LLM semantic match on remaining unmatched items (skip if llm_matcher is None).

    Inject llm_matcher=None in unit tests to stay LLM-free.
    """
    result = match_by_id(planned, actual)

    if llm_matcher and (result.unmatched_planned or result.unmatched_actual):
        extra = llm_matcher.match(result.unmatched_planned, result.unmatched_actual)
        matched_p_ids = {id(p) for p, _ in extra}
        matched_a_ids = {id(a) for _, a in extra}
        return ReconcileResult(
            matched=result.matched + extra,
            unmatched_planned=[p for p in result.unmatched_planned if id(p) not in matched_p_ids],
            unmatched_actual=[a for a in result.unmatched_actual if id(a) not in matched_a_ids],
        )

    return result
