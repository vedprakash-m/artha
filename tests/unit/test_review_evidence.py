"""Review summaries resolve the ledger IDs listed on each goal's Evidence line."""
from __future__ import annotations

from pathlib import Path

import pytest

pytest.importorskip("work.helpers")  # optional review package

from narrative.review import generate_calibration_brief, generate_review_summary  # noqa: E402
from narrative._base import NarrativeEngineBase  # noqa: E402

PERFORMANCE = """---
review_period: H1
---
### Goal 1: Ship the widget
- Status: In progress
- Evidence: A-1, A-2, A-9
- Baseline / overlap review, not automatically new-period credit: A-3
- Qualification: draft figures only
"""

LEDGER = """---
schema_version: 1
---
| ID | Accomplishment | Impact | Program | Status | Source | Confidence |
|---|---|---|---|---|---|---|
| A-1 | Built the widget | big | P | DONE | [R1](https://example.invalid) | [live] |
| A-3 | Earlier period work | old | P | DONE | mail | [live] |

| ID | Accomplishment | Impact | Program | Status | Evidence |
|---|---|---|---|---|---|
| A-2 | Tested the widget | ok | P | OPEN | sent mail [signaled] [tag?] |
"""


def _engine(tmp_path: Path) -> NarrativeEngineBase:
    (tmp_path / "work-performance.md").write_text(PERFORMANCE, encoding="utf-8")
    (tmp_path / "work-accomplishments.md").write_text(LEDGER, encoding="utf-8")
    return NarrativeEngineBase(state_dir=tmp_path, profile={"profile": {}})


def test_summary_lists_and_counts_ledger_rows(tmp_path: Path) -> None:
    text = generate_review_summary(_engine(tmp_path))

    assert "(2 ledger, 0 milestone)" in text
    assert "GAP" not in text
    assert "A-1 — Built the widget (status: DONE; tag: [live])" in text
    assert "A-2 — Tested the widget (status: OPEN; tag: [signaled] [tag?])" in text
    assert "A-9 — **missing from ledger**" in text
    assert "Qualification: draft figures only" in text
    assert "A-3" not in text


def test_calibration_brief_counts_ledger_rows_not_bullets(tmp_path: Path) -> None:
    text = generate_calibration_brief(_engine(tmp_path))

    assert "★★☆☆☆ (2)" in text
    assert "A-9 — **missing from ledger**" in text
    assert "Qualification: draft figures only" in text
    assert "A-3" not in text
