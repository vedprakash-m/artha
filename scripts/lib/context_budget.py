"""
context_budget.py — Shared token-budget utilities
===================================================
Single source of truth for token estimation constants and helpers.

RD-50: Eliminates duplicated _CHARS_PER_TOKEN = 4 across three modules
       (session_summarizer.py, prompt_composer.py, context_offloader.py).
RD-21: Corrects the estimate from 4 to 3.5 chars/token (Claude tokenizer
       produces ~3.5 chars/token for English prose, not 4 — fixing the ~14%
       underestimate that caused proactive summarization to trigger too late).

All context-size estimators must import from here. The CI test
test_context_budget.py::test_chars_per_token_not_duplicated enforces this.

The page assembler reserves mandatory evidence, preserves complete Markdown
table rows, and makes omitted optional sections explicit.
"""

from __future__ import annotations

import re
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from typing import Any
from weakref import WeakSet

# ---------------------------------------------------------------------------
# Core constants
# ---------------------------------------------------------------------------

#: Claude 3.x character-to-token estimate.
#: Corrected from 4 → 3.5 per RD-21: Claude tokenizer benchmarks yield
#: ~3.5 chars/token for English prose, reducing context window underestimation
#: from ~14% to ~0%.
CHARS_PER_TOKEN: float = 3.5

#: Claude 3.x / 3.5 / 4 context window in tokens.
MAX_CONTEXT_TOKENS: int = 200_000

#: Total context window in characters (derived).
MAX_CONTEXT_CHARS: int = int(MAX_CONTEXT_TOKENS * CHARS_PER_TOKEN)


class ContextBudgetError(ValueError):
    """Raised when required evidence cannot be placed in bounded pages."""


@dataclass(frozen=True, eq=False, slots=True, weakref_slot=True)
class AssembledPage(Mapping[str, Any]):
    page_id: str
    index: int
    count: int
    header: str
    footer: str
    title: str | None = None

    def __getitem__(self, key: str) -> Any:
        if key not in ("page_id", "index", "count", "header", "footer", "title"):
            raise KeyError(key)
        return getattr(self, key)

    def __iter__(self):
        return iter(("page_id", "index", "count", "header", "footer", "title"))

    def __len__(self) -> int:
        return 6

    __eq__ = object.__eq__
    __hash__ = object.__hash__


_ASSEMBLED_PAGES: WeakSet[AssembledPage] = WeakSet()


def is_assembled_page(value: Any) -> bool:
    return isinstance(value, AssembledPage) and value in _ASSEMBLED_PAGES


# ---------------------------------------------------------------------------
# Utility functions
# ---------------------------------------------------------------------------

def estimate_token_count(text: str) -> int:
    """Return estimated token count for the given text.

    Uses the CHARS_PER_TOKEN heuristic. Suitable for threshold checks and
    budget planning; not a substitute for the actual tokenizer.
    """
    if not text:
        return 0
    return int(len(text) / CHARS_PER_TOKEN)


def estimate_context_pct(
    text: str,
    model_tokens: int = MAX_CONTEXT_TOKENS,
) -> float:
    """Return the estimated fraction of context window consumed (0.0–1.0).

    Args:
        text: The text whose token count to estimate.
        model_tokens: Context window size in tokens (default: 200K).

    Returns:
        A float in [0.0, ∞). Values > 1.0 indicate overflow.
    """
    if not text or model_tokens <= 0:
        return 0.0
    return estimate_token_count(text) / model_tokens


def chars_for_tokens(token_budget: int) -> int:
    """Return the maximum character count for a given token budget."""
    return int(token_budget * CHARS_PER_TOKEN)


def page_header(title: str, number: int, total: int) -> str:
    return f"{title} ({number}/{total})"


def page_footer(omitted: int) -> str:
    return f"Omitted: {omitted} (budget)."


def check_budget(text: str, budget_tokens: int) -> bool:
    """Return True if text fits within budget_tokens (S-30 context gate helper)."""
    return estimate_token_count(text) <= budget_tokens


def _split_to_width(text: str, width: int) -> list[str]:
    """Split text without dropping characters."""
    table_spans: list[tuple[int, int]] = []
    offset = 0
    table_start: int | None = None
    for line in text.splitlines(keepends=True):
        is_table = line.lstrip().startswith("|")
        if is_table and table_start is None:
            table_start = offset
        if not is_table and table_start is not None:
            table_spans.append((table_start, offset))
            table_start = None
        offset += len(line)
    if table_start is not None:
        table_spans.append((table_start, len(text)))
    for start, end in table_spans:
        if end - start > width:
            raise ContextBudgetError("a required table row cannot fit in a page")
    protected = [
        *table_spans,
        *((match.start(), match.end()) for match in re.finditer(r"\d{4}-\d{2}-\d{2}", text)),
        *((match.start(), match.end()) for match in re.finditer(r"\[src:[^\]]+\]", text)),
        *((match.start(), match.end()) for match in re.finditer(r"\{\{MISSING:[^}]+\}\}", text)),
        *((match.start(), match.end()) for match in re.finditer(r"[-+]?\d{1,3}(?:,\d{3})+(?:\.\d+)?", text)),
    ]
    chunks: list[str] = []
    remaining = text.strip()
    consumed = len(text) - len(text.lstrip())
    while remaining:
        if len(remaining) <= width:
            chunks.append(remaining)
            break
        spans = [
            (start - consumed, end - consumed)
            for start, end in protected
            if end > consumed
        ]
        for start, end in spans:
            if start <= 0 < end and end > width:
                raise ContextBudgetError("a required protected structure cannot fit in a page")
        split_at = remaining.rfind("\n", 0, width + 1)
        if split_at <= 0:
            split_at = remaining.rfind(" ", 0, width + 1)
        for start, end in spans:
            if start < split_at < end:
                split_at = start
        if split_at <= 0:
            if any(start < width < end for start, end in spans):
                raise ContextBudgetError(
                    "a required protected structure cannot fit in a page"
                )
            split_at = width
        chunk = remaining[:split_at].rstrip()
        chunks.append(chunk)
        removed = len(remaining) - len(remaining[len(chunk):].lstrip())
        consumed += removed
        remaining = remaining[split_at:].lstrip()
    return chunks


def assemble_evidence_pages(
    sections: Iterable[Mapping[str, Any]],
    budget_tokens: int,
    *,
    title: str = "Briefing",
    required_ids: Iterable[str] | None = None,
) -> dict[str, Any]:
    """Assemble complete evidence sections into bounded continuation pages.

    Required sections always precede optional sections. If an individual
    required section is larger than one page, its text is split at word
    boundaries. The logical title and page number are part of every page's
    budget. Optional sections that do not fit are omitted with visible IDs in
    the result.
    """
    items = [dict(section) for section in sections]
    if budget_tokens <= 0:
        raise ContextBudgetError("page budget cannot fit a briefing header")

    seen: set[str] = set()
    mandatory = set(required_ids or [])
    for section in items:
        section_id = str(section.get("id") or "").strip()
        if not section_id:
            raise ContextBudgetError("every evidence section requires an id")
        if section_id in seen:
            raise ContextBudgetError(f"duplicate evidence section id: {section_id}")
        seen.add(section_id)
        if section_id in mandatory:
            section["required"] = True
        if section.get("required"):
            mandatory.add(section_id)
        if not isinstance(section.get("text"), str):
            raise ContextBudgetError(f"evidence section {section_id} requires text")
    if "" in mandatory:
        raise ContextBudgetError("mandatory evidence requires an id")

    required = sorted(
        (section for section in items if bool(section.get("required"))),
        key=lambda section: (int(section.get("rank", 100)), str(section["id"])),
    )
    optional = sorted(
        (section for section in items if not bool(section.get("required"))),
        key=lambda section: (int(section.get("rank", 100)), str(section["id"])),
    )

    total_chars = chars_for_tokens(budget_tokens)
    header_reserve = len(page_header(title, 999, 999) + "\n")
    max_omitted = len(optional)
    footer_reserve = len(page_footer(max_omitted) + "\n")
    content_width = total_chars - header_reserve - footer_reserve
    if content_width <= 0:
        omitted = [str(section["id"]) for section in optional]
        return {
            "pages": [],
            "body": "",
            "page_ids": [],
            "page_sections": [],
            "page_objects": [],
            "required_ids": mandatory,
            "missing_required_ids": sorted(mandatory),
            "omitted_optional_ids": omitted,
            "omission_reasons": {
                section_id: "context budget" for section_id in omitted
            },
            "incomplete_required_ids": sorted(mandatory),
            "complete": not mandatory,
            "budget_overflow_pages": ["page-1"] if mandatory else [],
        }

    chunks: list[tuple[str, str]] = []
    incomplete = []
    for section in required:
        try:
            text_chunks = _split_to_width(str(section["text"]), content_width)
        except ContextBudgetError:
            incomplete.append(str(section["id"]))
            continue
        if not text_chunks:
            raise ContextBudgetError(
                f"required evidence section {section['id']} cannot fit in a page"
            )
        chunks.extend((str(section["id"]), chunk) for chunk in text_chunks)

    page_parts: list[list[tuple[str, str]]] = []
    current: list[tuple[str, str]] = []
    current_chars = 0
    for section_id, chunk in chunks:
        needed = len(chunk) + (1 if current else 0)
        if current and current_chars + needed > content_width:
            page_parts.append(current)
            current = []
            current_chars = 0
        current.append((section_id, chunk))
        current_chars += len(chunk) + (1 if len(current) > 1 else 0)
    if current:
        page_parts.append(current)
    omitted: list[str] = []
    omission_reasons: dict[str, str] = {}
    for section in optional:
        text = str(section["text"]).strip()
        footer = page_footer(len(optional))
        if not page_parts and text:
            if estimate_token_count(
                f"{page_header(title, 1, 1)}\n{text}\n{footer}"
            ) <= budget_tokens:
                page_parts.append([(str(section["id"]), text)])
            else:
                omitted.append(str(section["id"]))
                omission_reasons[str(section["id"])] = "context budget"
            continue
        if (
            page_parts
            and estimate_token_count(
                f"{page_header(title, 999, 999)}\n"
                + "\n".join(part for _, part in page_parts[-1])
                + "\n"
                + text
                + "\n"
                + footer
            )
            <= budget_tokens
        ):
            page_parts[-1].append((str(section["id"]), text))
        else:
            omitted.append(str(section["id"]))
            omission_reasons[str(section["id"])] = "context budget"

    page_count = len(page_parts)
    omission_footer = page_footer(len(omitted))
    page_ids = [f"page-{number}" for number in range(1, page_count + 1)]
    page_objects = [
        AssembledPage(page_id, number, page_count, page_header(title, number, page_count), omission_footer, title)
        for number, page_id in enumerate(page_ids, 1)
    ]
    _ASSEMBLED_PAGES.update(page_objects)
    pages = [
        f"{page_objects[number - 1]['header']}\n"
        + "\n".join(text for _, text in parts)
        + "\n"
        + omission_footer
        for number, parts in enumerate(page_parts, 1)
    ]
    budget_overflow_pages = [
        page_ids[index]
        for index, page in enumerate(pages)
        if estimate_token_count(page) > budget_tokens
    ]
    included = {section_id for page in page_parts for section_id, _ in page}
    missing = sorted(
        set(incomplete)
        | (mandatory - included)
    )
    return {
        "pages": pages,
        "body": "\n".join(pages),
        "page_ids": page_ids,
        "page_sections": page_parts,
        "page_objects": page_objects,
        "required_ids": mandatory,
        "missing_required_ids": missing,
        "omitted_optional_ids": omitted,
        "omission_reasons": omission_reasons,
        "incomplete_required_ids": sorted(incomplete),
        "complete": not missing and not budget_overflow_pages,
        "budget_overflow_pages": budget_overflow_pages,
    }
