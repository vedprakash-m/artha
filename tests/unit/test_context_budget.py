"""
tests/unit/test_context_budget.py — Tests for lib.context_budget.
"""
from __future__ import annotations

from pathlib import Path

import pytest

from lib.context_budget import (
    CHARS_PER_TOKEN,
    ContextBudgetError,
    assemble_evidence_pages,
    check_budget,
    estimate_token_count,
)


def test_check_budget_allows_within_limit():
    """Text that fits within the budget returns True."""
    # 350 chars → ~100 tokens at CHARS_PER_TOKEN=3.5; budget=200 → should pass
    text = "a" * 350
    assert check_budget(text, budget_tokens=200) is True


def test_check_budget_enforces_limit():
    """Text exceeding the budget returns False."""
    # 7000 chars → 2000 tokens; budget=1000 → should fail
    text = "a" * 7000
    assert check_budget(text, budget_tokens=1000) is False


def test_check_budget_exact_boundary():
    """Text exactly at the boundary is allowed (≤, not <)."""
    budget_tokens = 500
    # Create text that estimates exactly to budget_tokens
    exact_chars = int(budget_tokens * CHARS_PER_TOKEN)
    text = "a" * exact_chars
    assert estimate_token_count(text) == budget_tokens
    assert check_budget(text, budget_tokens=budget_tokens) is True


def test_check_budget_empty_text():
    """Empty text is always within budget."""
    assert check_budget("", budget_tokens=1) is True


def test_check_budget_zero_budget():
    """Text whose estimated token count is nonzero exceeds a zero-token budget."""
    # 4 chars → int(4/3.5) = 1 token; 1 > 0 → False
    assert check_budget("xxxx", budget_tokens=0) is False


def test_check_budget_session_start_gate():
    """A synthetic estimate above budget returns False in warning mode."""
    token_estimate = 40_000
    text = "a" * int(token_estimate * CHARS_PER_TOKEN)
    assert check_budget(text, budget_tokens=35_000) is False


@pytest.mark.parametrize("filename", ["context_offloader.py", "prompt_composer.py", "session_summarizer.py"])
def test_no_hardcoded_chars_per_token_4_outside_budget(filename: str):
    scripts_dir = Path(__file__).resolve().parents[2] / "scripts"
    src = (scripts_dir / filename).read_text(encoding="utf-8")
    assert "_CHARS_PER_TOKEN = 4" not in src
    assert "CHARS_PER_TOKEN = 4" not in src


def test_chars_per_token_only_defined_in_context_budget():
    import ast

    scripts_dir = Path(__file__).resolve().parents[2] / "scripts"
    canonical = (scripts_dir / "lib" / "context_budget.py").resolve()
    violations = []
    for py_file in scripts_dir.rglob("*.py"):
        if py_file.resolve() == canonical:
            continue
        src = py_file.read_text(encoding="utf-8")
        if "context_budget" in src and "CHARS_PER_TOKEN" in src:
            continue
        try:
            tree = ast.parse(src)
        except SyntaxError:
            continue
        for node in ast.walk(tree):
            targets = node.targets if isinstance(node, ast.Assign) else ([node.target] if isinstance(node, ast.AnnAssign) else [])
            for target in targets:
                if isinstance(target, ast.Name) and "CHARS_PER_TOKEN" in target.id:
                    violations.append(f"{py_file.name}:{target.id}")
    assert violations == []


def test_assemble_evidence_pages_reserves_required_content_and_continues():
    result = assemble_evidence_pages(
        [
            {
                "id": "deadline",
                "rank": 2,
                "required": True,
                "text": "Deadline 2026-12-20 must remain visible. " + ("fact " * 30),
            },
            {
                "id": "controls",
                "rank": 1,
                "required": True,
                "text": "Use only the stated scope and preserve uncertainty.",
            },
            {
                "id": "history",
                "rank": 4,
                "required": False,
                "text": "Optional history. " + ("detail " * 30),
            },
        ],
        budget_tokens=18,
        title="Synthetic Briefing",
    )

    assert result["complete"] is True
    assert result["missing_required_ids"] == []
    assert result["required_ids"] == {"controls", "deadline"}
    assert len(result["pages"]) > 1
    rendered = "".join(result["pages"])
    assert "Deadline" in rendered
    assert "2026-12-20" in rendered
    assert all(term in rendered for term in ("Use", "stated", "scope"))
    assert "Optional history." not in rendered
    assert result["omitted_optional_ids"] == ["history"]
    assert all(estimate_token_count(page) <= 18 for page in result["pages"])
    assert result["pages"][0].startswith("Synthetic Briefing (1/")


def test_assemble_evidence_pages_fails_when_no_page_content_fits():
    result = assemble_evidence_pages(
        [{"id": "controls", "rank": 1, "required": True, "text": "scope"}],
        budget_tokens=1,
        title="Synthetic Briefing",
    )
    assert result["complete"] is False
    assert result["incomplete_required_ids"] == ["controls"]

    with pytest.raises(ContextBudgetError, match="header"):
        assemble_evidence_pages(
            [{"id": "controls", "required": True, "text": "scope"}],
            budget_tokens=0,
        )


@pytest.mark.parametrize(
    ("sections", "message"),
    [
        ([{"id": "", "required": True, "text": "value"}], "requires an id"),
        (
            [
                {"id": "duplicate", "required": True, "text": "one"},
                {"id": "duplicate", "required": True, "text": "two"},
            ],
            "duplicate",
        ),
        ([{"id": "bad", "required": True, "text": 7}], "requires text"),
        ([{"id": "blank", "required": True, "text": "   "}], "cannot fit"),
    ],
)
def test_assemble_evidence_pages_rejects_invalid_sections(sections, message):
    with pytest.raises(ContextBudgetError, match=message):
        assemble_evidence_pages(sections, budget_tokens=40)


def test_assemble_evidence_pages_splits_long_words_and_uses_optional_room():
    result = assemble_evidence_pages(
        [
            {"id": "required", "required": True, "text": "x" * 100},
            {"id": "optional", "required": False, "text": "ok"},
        ],
        budget_tokens=20,
    )

    assert "".join(result["pages"]).count("x") == 100
    assert all(estimate_token_count(page) <= 20 for page in result["pages"])
    assert "ok" in result["pages"][-1]


def test_assemble_evidence_pages_keeps_table_rows_intact():
    table = "| Item | Value |\n|---|---|\n| Fixture | 42 USD |"
    result = assemble_evidence_pages(
        [{"id": "table", "required": True, "text": table}],
        budget_tokens=40,
    )

    for row in table.splitlines():
        assert any(row in page for page in result["pages"])

    wide = assemble_evidence_pages(
        [{"id": "wide", "required": True, "text": "|" + ("x" * 100) + "|"}],
        budget_tokens=20,
    )
    assert wide["complete"] is False
    assert wide["incomplete_required_ids"] == ["wide"]

    optional = assemble_evidence_pages(
        [{"id": "optional", "required": False, "text": "Useful history"}],
        budget_tokens=20,
    )
    assert optional["complete"] is True
    assert "Useful history" in optional["pages"][0]


@pytest.mark.parametrize(
    "protected",
    [
        "Deadline 2026-12-20 remains pending",
        "Payment is pending [src: OI-001]",
        "| Claim | Value |\n|---|---|\n| Pending | 42 USD |",
    ],
)
def test_required_structures_are_not_split_and_report_incomplete(protected):
    result = assemble_evidence_pages(
        [{"id": "protected", "required": True, "text": protected}],
        budget_tokens=9,
        title="B",
    )

    assert result["complete"] is False
    assert result["missing_required_ids"] == ["protected"]
    assert result["pages"] == []


def test_every_page_reports_optional_omission_count_and_reason():
    result = assemble_evidence_pages(
        [
            {"id": "required", "required": True, "text": "x" * 140},
            {
                "id": "history",
                "required": False,
                "text": "optional " * 30,
            },
            {
                "id": "style",
                "required": False,
                "text": "style " * 30,
            },
        ],
        budget_tokens=40,
    )

    assert len(result["pages"]) > 1
    assert result["omission_reasons"] == {
        "history": "context budget",
        "style": "context budget",
    }
    assert all("Omitted: 2 (budget)." in page for page in result["pages"])
    assert result["complete"] is True


def test_context_budget_protected_edges_and_optional_only_omission():
    citation = assemble_evidence_pages(
        [{"id": "citation", "required": True, "text": "[src: signal:SIG-123456789]"}],
        budget_tokens=12,
        title="B",
    )
    assert citation["complete"] is False
    assert citation["incomplete_required_ids"] == ["citation"]

    table = "| A | B |\n|---|---|\n| one | two |"
    followed = assemble_evidence_pages(
        [{"id": "table", "required": True, "text": table + "\nFollowing prose " * 3}],
        budget_tokens=30,
        title="B",
    )
    assert followed["complete"] is True
    assert table in "".join(followed["pages"])

    omitted = assemble_evidence_pages(
        [{"id": "large", "required": False, "text": "optional " * 100}],
        budget_tokens=20,
        title="B",
    )
    assert omitted["omission_reasons"] == {"large": "context budget"}


def test_hard_cut_marks_protected_section_incomplete():
    result = assemble_evidence_pages(
        [{"id": "citation", "required": True, "text": "prefix" + ("x" * 30) + "[src: OI-001]"}],
        budget_tokens=14,
    )

    assert result["complete"] is False
    assert result["incomplete_required_ids"] == ["citation"]

    long_token = assemble_evidence_pages(
        [{
            "id": "long-citation",
            "required": True,
            "text": "xxxxxxxxxx[src: " + ("reference" * 10) + "]",
        }],
        budget_tokens=14,
        title="B",
    )
    assert long_token["incomplete_required_ids"] == ["long-citation"]


def test_optional_footer_fit_never_suppresses_required_page():
    result = assemble_evidence_pages(
        [
            {"id": "required", "required": True, "text": "R" * 80},
            {
                "id": "optional",
                "required": False,
                "text": "optional context history " * 4,
            },
        ],
        budget_tokens=28,
    )

    assert result["complete"] is True
    assert "R" in "".join(result["pages"])
    assert "optional" not in "".join(result["pages"])
    assert result["omission_reasons"] == {"optional": "context budget"}
    assert all(estimate_token_count(page) <= 28 for page in result["pages"])


def test_footer_uses_final_count_and_overflow_is_incomplete():
    result = assemble_evidence_pages(
        [
            {"id": "required", "required": True, "text": "R" * 72},
            {"id": "optional", "required": False, "text": "optional " * 30},
        ],
        budget_tokens=28,
        title="B",
    )

    assert result["complete"] is True
    assert all("Omitted: 1 (budget)." in page for page in result["pages"])
    assert all(estimate_token_count(page) <= 28 for page in result["pages"])

    incomplete = assemble_evidence_pages(
        [{"id": "required", "required": True, "text": "R" * 72}],
        budget_tokens=15,
        title="Briefing header that consumes the page",
    )
    assert incomplete["complete"] is False
    assert incomplete["budget_overflow_pages"]


def test_t18_explicit_mandatory_ids_cannot_be_lost_from_sections():
    result = assemble_evidence_pages(
        [
            {"id": "optional", "text": "optional detail", "required": False},
            {"id": "critical", "text": "critical fact", "required": False},
        ],
        budget_tokens=100,
        required_ids=["critical", "absent"],
    )

    assert result["required_ids"] == {"critical", "absent"}
    assert result["missing_required_ids"] == ["absent"]
    assert result["complete"] is False
    assert "critical fact" in result["pages"][0]
    assert result["omitted_optional_ids"] == []

    narrow = assemble_evidence_pages(
        [{"id": "critical", "text": "critical fact"}],
        budget_tokens=1,
        required_ids=["critical"],
    )
    assert narrow["missing_required_ids"] == ["critical"]

    with pytest.raises(ContextBudgetError, match="requires an id"):
        assemble_evidence_pages([], budget_tokens=100, required_ids=[""])


def test_t18_pages_preserve_missing_markers_and_exact_numbers():
    marker = "{{MISSING: date}}"
    number = "1,234.50"
    result = assemble_evidence_pages(
        [{"id": "critical", "required": True, "text": f"x {'x' * 45} {marker} {number}"}],
        budget_tokens=15,
        title="B",
    )
    assert result["complete"] is True
    assert marker in "".join(result["pages"])
    assert number in "".join(result["pages"])
