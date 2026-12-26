#!/usr/bin/env python3
"""scripts/pipeline_audit.py — F-D2 citation sentinel audit.

Counts [src: ...] tokens and {{MISSING: ...}} sentinels in a briefing.
Validates OI-NNN IDs against state/open_items.md.
Writes one-line summary to state/audit.md (appended, never overwritten).
Library calls validate passive citation and claim evidence without writing.

Usage:
    python scripts/pipeline_audit.py briefings/YYYY-MM-DD.md
    python scripts/pipeline_audit.py --last    # most recent full briefing
    python scripts/pipeline_audit.py --all     # last 5 briefings, rolling view

Gate schedule (F-D2 spec):
    Days 0-14: warning-only (audit runs but never blocks)
    Day 15+:   soft-blocking if 5-briefing rolling compliance >= 80%

"""
from __future__ import annotations

import re
import sys
from hashlib import sha256
from datetime import date, datetime, timezone
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any

from lib.config_loader import load_config
from lib.context_budget import is_assembled_page, page_footer, page_header
from lib.local_paths import audit_log_path

_ROOT = Path(__file__).resolve().parent.parent
_OPEN_ITEMS = _ROOT / "state" / "open_items.md"
_AUDIT_FILE = audit_log_path(_ROOT)

# Citation token patterns — only these three forms are valid
_RX_SRC_OI = re.compile(r'\[src:\s*OI-(\d+)\]')
_RX_SRC_STATE = re.compile(r'\[src:\s*state:([a-z_]+)\]')
_RX_SRC_SIGNAL = re.compile(r'\[src:\s*signal:SIG-(\d+)\]')
_RX_MISSING = re.compile(r'\{\{MISSING:[^}]+\}\}')
_RX_ANY_SRC = re.compile(r'\[src:[^\]]+\]')
# Grammar violation: [src:...] that doesn't match any valid form
_RX_BAD_SRC = re.compile(
    r'\[src:(?!\s*(?:OI-\d+|state:[a-z_]+|signal:SIG-\d+))[^\]]+\]'
)


def _table_header_field(
    lines: list[str],
    row_index: int,
    cell_index: int,
) -> str | None:
    header_index = None
    for separator_index in range(row_index - 1, 0, -1):
        if re.fullmatch(
            r"\|?\s*:?-+:?\s*(?:\|\s*:?-+:?\s*)+\|?",
            lines[separator_index].strip(),
        ):
            header_index = separator_index - 1
            break
    if header_index is None:
        return None
    headers = [
        cell.strip().casefold()
        for cell in lines[header_index].strip().strip("|").split("|")
    ]
    if cell_index >= len(headers):
        return None
    aliases = {
        "amount": "amount",
        "value": "amount",
        "status": "status",
        "owner": "owner",
        "responsible": "owner",
        "due": "deadline",
        "due date": "deadline",
        "deadline": "deadline",
        "completed": "completion_date",
        "completion date": "completion_date",
    }
    return aliases.get(headers[cell_index])


# Factual verbs heuristic — lines with these verbs and no [src:] are flagged
_RX_FACT_VERB = re.compile(r'\b(is|has|will|was|are|have|were)\b', re.IGNORECASE)


def _valid_oi_ids() -> set[str]:
    if not _OPEN_ITEMS.exists():
        return set()
    return {
        m.group(1)
        for line in _OPEN_ITEMS.read_text(encoding="utf-8").splitlines()
        if (m := re.match(r'\s*-\s*id:\s*(OI-\d+)', line))
    }


def _valid_domain_ids(path: Path | None = None) -> set[str]:
    registry_path = path or _ROOT / "config" / "domain_registry.yaml"
    if not registry_path.exists():
        return set()
    loaded = load_config("domain_registry", _config_dir=str(registry_path.parent))
    domains = loaded.get("domains", {}) if isinstance(loaded, dict) else {}
    return set(domains) if isinstance(domains, dict) else set()


def _value_key(field: str, value: Any) -> Any:
    if field == "amount":
        try:
            return Decimal(str(value))
        except (InvalidOperation, ValueError):
            return str(value)
    if isinstance(value, str):
        return value.strip().casefold()
    return value


def _field_error(field: str, actual: Any, expected: Any) -> str | None:
    if _value_key(field, actual) == _value_key(field, expected):
        return None
    return f"{field}:rendered value does not match bound evidence"


def _parse_time(value: Any) -> datetime | None:
    if value in (None, ""):
        return None
    text = str(value).strip()
    try:
        parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        try:
            parsed = datetime.fromisoformat(f"{text}T00:00:00+00:00")
        except ValueError:
            return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


def validate_claim(
    claim: dict[str, Any],
    evidence: dict[str, Any],
    evidence_index: dict[str, dict[str, Any]] | None = None,
    *,
    destination: str | None = None,
    revoked_references: set[str] | None = None,
) -> dict[str, Any]:
    """Validate a rendered claim against its permitted bound evidence."""
    errors: list[str] = []
    reference = str(claim.get("reference") or "")
    bound_reference = str(evidence.get("reference") or reference)
    if not reference or reference != bound_reference:
        errors.append("reference:claim is not bound to this evidence")
    if evidence.get("permitted") is not True:
        errors.append("permission:evidence is not permitted")
    if evidence.get("revoked") is True or evidence.get("superseded_by"):
        errors.append("permission:evidence is revoked or superseded")
    if reference in (revoked_references or set()):
        errors.append("permission:bound source is revoked")

    claim_revision = claim.get("revision")
    bound_revision = evidence.get("revision")
    if claim_revision is None or bound_revision is None or claim_revision != bound_revision:
        errors.append("revision:claim revision does not match evidence revision")

    purpose = claim.get("purpose")
    allowed_purposes = evidence.get("purposes") or []
    if not purpose:
        errors.append("purpose:claim purpose is missing")
    elif purpose not in allowed_purposes:
        errors.append("purpose:claim purpose is not permitted")
    audience = claim.get("audience")
    allowed_audiences = evidence.get("audiences") or []
    if not audience:
        errors.append("audience:claim audience is missing")
    elif audience not in allowed_audiences:
        errors.append("audience:claim audience is not permitted")
    if destination is not None and (
        audience != destination or destination not in allowed_audiences
    ):
        errors.append("destination:claim audience does not match the actual destination")

    as_of = _parse_time(claim.get("as_of"))
    valid_from_raw = evidence.get("valid_from")
    valid_to_raw = evidence.get("valid_to")
    if (valid_from_raw or valid_to_raw) and as_of is None:
        errors.append("effective_time:claim is missing a valid effective time")
    elif as_of is not None:
        valid_from = _parse_time(valid_from_raw)
        valid_to = _parse_time(valid_to_raw)
        if valid_from_raw and valid_from is None:
            errors.append("effective_time:evidence start is invalid")
        if valid_to_raw and valid_to is None:
            errors.append("effective_time:evidence end is invalid")
        if valid_from and as_of < valid_from:
            errors.append("effective_time:evidence is not yet effective")
        if valid_to and as_of > valid_to:
            if claim.get("temporal_scope") == "historical":
                pass
            else:
                errors.append("effective_time:evidence is no longer current")

    fields_raw = evidence.get("fields")
    fields = {} if fields_raw is None else fields_raw
    if not isinstance(fields, dict):
        errors.append("fields:evidence fields must be a mapping")
        fields = {}
    supported_fields = (
        "status",
        "deadline",
        "completion_date",
        "owner",
        "amount",
        "units",
        "required",
    )
    allowed_claim_keys = {
        "reference",
        "revision",
        "purpose",
        "audience",
        "as_of",
        "temporal_scope",
        "text",
        "text_digest",
        *supported_fields,
    }
    for undeclared in sorted(set(claim) - allowed_claim_keys):
        errors.append(f"{undeclared}:field is not declared for rendered claims")
    for field in supported_fields:
        if field not in claim:
            continue
        if field not in fields:
            errors.append(f"{field}:field is not supported by bound evidence")
            continue
        error = _field_error(field, claim[field], fields[field])
        if error:
            errors.append(error)

    for error in _parent_errors(
        evidence,
        evidence_index or {},
        purpose=purpose,
        audience=audience,
        seen=set(),
        revoked_references=revoked_references or set(),
    ):
        errors.append(error)

    return {
        "reference": reference,
        "line": 0,
        "supported": not errors,
        "withhold": bool(errors),
        "errors": errors,
    }


def _parent_errors(
    record: dict[str, Any],
    evidence_index: dict[str, dict[str, Any]],
    *,
    purpose: Any,
    audience: Any,
    seen: set[str],
    revoked_references: set[str],
) -> list[str]:
    errors: list[str] = []
    parents = record.get("parent_refs") or []
    for parent in parents:
        if not isinstance(parent, dict):
            errors.append("parent:invalid parent reference")
            continue
        parent_reference = str(parent.get("reference") or "")
        if not parent_reference or parent_reference in seen:
            errors.append(f"parent:{parent_reference or 'missing'} cannot be resolved")
            continue
        parent_record = evidence_index.get(parent_reference)
        if parent_record is None:
            errors.append(f"parent:{parent_reference} is missing")
            continue
        expected_revision = parent.get("revision")
        if (
            not expected_revision
            or parent_reference in revoked_references
            or parent_record.get("revision") != expected_revision
            or parent_record.get("permitted") is not True
            or parent_record.get("revoked") is True
            or parent_record.get("superseded_by")
            or purpose not in (parent_record.get("purposes") or [])
            or audience not in (parent_record.get("audiences") or [])
        ):
            errors.append(f"parent:{parent_reference} is revoked, changed or not permitted")
            continue
        errors.extend(
            _parent_errors(
                parent_record,
                evidence_index,
                purpose=purpose,
                audience=audience,
                seen={*seen, parent_reference},
                revoked_references=revoked_references,
            )
        )
    return errors


def _uncited_facts(lines: list[str]) -> list[int]:
    uncited: list[int] = []
    in_fence = False
    for line_no, raw in enumerate(lines, 1):
        stripped = raw.strip()
        if stripped.startswith("```"):
            in_fence = not in_fence
            continue
        if in_fence or not stripped or stripped.startswith(("#", "---")):
            continue
        if stripped.startswith("|---") or re.fullmatch(r"[\s|:-]+", stripped):
            continue
        cells = [cell.strip() for cell in stripped.strip("|").split("|")]
        for cell in cells:
            cell = re.sub(r"^(?:[-*+]|\d+[.)])\s+", "", cell)
            marker_free = _without_missing_markers(cell)
            if _RX_FACT_VERB.search(marker_free) and not _RX_ANY_SRC.search(marker_free):
                uncited.append(line_no)
                break
    return uncited


_STATUS_WORDS = (
    "pending",
    "completed",
    "proposed",
    "executed",
    "confirmed",
    "inferred",
)

_MISSING_VALUE_LABELS = frozenset({
    "amount",
    "completed",
    "completion date",
    "deadline",
    "due",
    "due date",
    "owner",
    "responsible",
    "status",
    "value",
})


def _normalize_rendered_claim(text: str) -> str:
    text = _RX_ANY_SRC.sub("", text)
    text = re.sub(r"^(?:[-*+]|\d+[.)])\s+", "", text.strip())
    text = re.sub(r"\s+", " ", text).strip(" |")
    text = re.sub(r"\s+([.,;:])", r"\1", text)
    return text.rstrip(" .!?")


def _without_missing_markers(text: str) -> str:
    return re.sub(r"\s+", " ", _RX_MISSING.sub("", text)).strip()


def _is_labelled_missing_value(text: str) -> bool:
    markers = list(_RX_MISSING.finditer(text))
    if len(markers) != 1 or not re.fullmatch(r"[\s|.,;:!?-]*", text[markers[0].end():]):
        return False
    label = text[:markers[0].start()]
    label = re.sub(r"^(?:[-*+]|\d+[.)])\s+", "", label.strip())
    label = label.strip(" |.,;:")
    words = label.casefold().split()
    forbidden_words = {*_STATUS_WORDS, "required", "optional"}
    label_fields, label_errors = _extract_rendered_fields(label, {"fields": {}})
    has_no_claim_fields = not label_fields
    return bool(
        words
        and len(words) <= 6
        and words[-1] in _MISSING_VALUE_LABELS
        and has_no_claim_fields
        and not label_errors
        and not any(
            word in forbidden_words or _RX_FACT_VERB.fullmatch(word)
            for word in words
        )
    )


def _claim_digest(text: str) -> str:
    return sha256(_normalize_rendered_claim(text).encode("utf-8")).hexdigest()


_PAGE_HEADER = re.compile(r"^(.+) \(([1-9]\d*)/([1-9]\d*)\)$")
_PAGE_FOOTER = re.compile(r"^Omitted: (\d+) \(budget\)\.?$")
_STRUCTURAL_LABELS = {"briefing", "page"}


def _assembler_exemptions(
    lines: list[str], assembler_pages: list[dict[str, Any]] | None,
) -> set[int]:
    if isinstance(assembler_pages, dict):
        assembler_pages = assembler_pages.get("page_objects")
    if not isinstance(assembler_pages, (list, tuple)):
        return set()
    pages = {}
    for page in assembler_pages:
        if not is_assembled_page(page):
            continue
        index, count = page.get("index"), page.get("count")
        header = page.get("header")
        if (type(index) is not int or type(count) is not int or not 1 <= index <= count
                or page.get("page_id") != f"page-{index}" or not isinstance(header, str)):
            continue
        match = _PAGE_HEADER.fullmatch(header)
        if (not match or int(match.group(2)) != index or int(match.group(3)) != count
                or header != page_header(match.group(1), index, count)):
            continue
        if index not in pages:
            pages[index] = page
        elif pages[index] != page:
            pages[index] = None
    exemptions = set()
    active = None
    for position, line in enumerate(lines):
        if position == 0 or active is None or (position and position - 1 in exemptions
                                                and _PAGE_FOOTER.fullmatch(lines[position - 1])):
            matches = [page for page in pages.values() if page and page["header"] == line]
            if len(matches) == 1 and (active is None or matches[0]["index"] == active["index"] + 1):
                active = matches[0]
                exemptions.add(position)
                continue
        if active and line == active.get("footer") and isinstance(active.get("footer"), str):
            footer = _PAGE_FOOTER.fullmatch(line)
            if footer and line == page_footer(int(footer.group(1))):
                exemptions.add(position)
    return exemptions


def _is_non_claim_line(
    text: str,
    non_claim_allowlist: set[str] | None = None,
) -> bool:
    return not _without_missing_markers(text)


def _rendered_claims(
    lines: list[str],
    *,
    non_claim_allowlist: set[str] | None = None,
    assembler_pages: list[dict[str, Any]] | None = None,
) -> list[dict[str, Any]]:
    claims: list[dict[str, Any]] = []
    in_fence = False
    exemptions = _assembler_exemptions(lines, assembler_pages)
    pages = assembler_pages.get("page_objects") if isinstance(assembler_pages, dict) else assembler_pages
    titles = {
        page["header"]: page.get("title")
        for page in (pages if isinstance(pages, (list, tuple)) else [])
        if is_assembled_page(page)
    }
    for index, raw in enumerate(lines):
        line_no = index + 1
        stripped = raw.strip()
        title = None
        if index in exemptions:
            title = titles.get(raw)
            if title is None or title.strip().casefold() in _STRUCTURAL_LABELS:
                continue
            stripped = title
        if title is None:
            if stripped.startswith("```"):
                in_fence = not in_fence
                continue
            if in_fence or not stripped or stripped.startswith(("#", "---")):
                continue
        is_table = title is None and stripped.startswith("|")
        if is_table:
            next_line = lines[index + 1].strip() if index + 1 < len(lines) else ""
            if re.fullmatch(r"[\s|:-]+", stripped) or re.fullmatch(
                r"\|?\s*:?-+:?\s*(?:\|\s*:?-+:?\s*)+\|?", next_line
            ):
                continue
            if _is_labelled_missing_value(stripped):
                continue
            rendered = _normalize_rendered_claim(
                " | ".join(cell.strip() for cell in stripped.strip("|").split("|"))
            )
            rendered = _normalize_rendered_claim(
                _without_missing_markers(rendered)
            )
            if _is_non_claim_line(rendered, non_claim_allowlist):
                continue
            cells = [
                cell.strip()
                for cell in stripped.strip("|").split("|")
            ]
            claims.append({
                "line": line_no,
                "text": rendered,
                "references": [
                    token[5:-1].strip()
                    for token in sorted(
                        set(_RX_ANY_SRC.findall(_without_missing_markers(raw)))
                    )
                ],
                "column_fields": {
                    field: _normalize_rendered_claim(value)
                    for cell_index, value in enumerate(cells)
                    if (field := _table_header_field(lines, index, cell_index))
                },
                "status": next(
                    (
                        word
                        for word in _STATUS_WORDS
                        if re.search(rf"\b{word}\b", rendered, re.IGNORECASE)
                    ),
                    None,
                ),
            })
            continue
        for sentence in re.split(r"(?<=[.!?])\s+", stripped):
            if _is_labelled_missing_value(sentence):
                continue
            rendered = _normalize_rendered_claim(
                _without_missing_markers(sentence)
            )
            if not rendered or _is_non_claim_line(rendered, non_claim_allowlist):
                continue
            claims.append({
                "line": line_no,
                "text": rendered,
                "references": [
                    token[5:-1].strip()
                    for token in sorted(
                        set(
                            _RX_ANY_SRC.findall(
                                _without_missing_markers(sentence)
                            )
                        )
                    )
                ],
                "column_fields": {},
                "status": next(
                    (
                        word
                        for word in _STATUS_WORDS
                        if re.search(rf"\b{word}\b", rendered, re.IGNORECASE)
                    ),
                    None,
                ),
            })
    return claims


def _extract_rendered_fields(
    text: str,
    evidence: dict[str, Any],
    column_fields: dict[str, str] | None = None,
) -> tuple[dict[str, Any], list[str]]:
    fields: dict[str, Any] = {}
    errors: list[str] = []
    amount = re.search(r"(?<!\w)([-+]?\d+(?:\.\d+)?)\s+([A-Za-z]{3})\b", text)
    if amount:
        fields["amount"] = Decimal(amount.group(1))
        fields["units"] = amount.group(2).upper()
    dates = list(re.finditer(r"\b\d{4}-\d{2}-\d{2}\b", text))
    explicit_date_roles = {
        field: _normalize_rendered_claim(value)
        for field, value in (column_fields or {}).items()
        if field in {"deadline", "completion_date"}
    }
    for day in dates:
        clause_start = max(
            text.rfind(",", 0, day.start()),
            text.rfind(";", 0, day.start()),
            text.rfind(".", 0, day.start()),
            -1,
        ) + 1
        clause = text[clause_start:day.start()]
        role_matches = [
            (match.start(), role)
            for pattern, role in (
                (r"\b(?:due|deadline|by)\b", "deadline"),
                (r"\b(?:completed|finished|completion)\b", "completion_date"),
            )
            for match in re.finditer(pattern, clause, re.IGNORECASE)
        ]
        role = max(role_matches, default=(None, None))[1]
        if role is None:
            role = next(
                (
                    field
                    for field, value in explicit_date_roles.items()
                    if day.group(0) in value
                ),
                None,
            )
        if role is None:
            errors.append("date:ambiguous date role")
        else:
            fields[role] = day.group(0)
    status = next(
        (
            word
            for word in _STATUS_WORDS
            if re.search(rf"\b{word}\b", text, re.IGNORECASE)
        ),
        None,
    )
    if status:
        fields["status"] = status
    negation_pattern = (
        r"(?:\b(?:not|no|never)\b|n['’]t\b|\bun(?:required|optional|"
        r"pending|completed|proposed|executed|confirmed|inferred)\b)"
    )
    requirement_pattern = r"(?:pending|completed|proposed|executed|confirmed|inferred|required|optional)"
    if any(
        re.search(negation_pattern, clause, re.IGNORECASE)
        and re.search(requirement_pattern, clause, re.IGNORECASE)
        for clause in re.split(r"[,;.!?]", text)
    ):
        errors.append("negation:status or requirement is negated")
    if re.search(r"\boptional\b", text, re.IGNORECASE):
        fields["required"] = False
    elif re.search(r"\brequired\b", text, re.IGNORECASE):
        fields["required"] = True
    explicit_owner = re.search(
        r"\bowner\s*:\s*([^|,.;]+)",
        text,
        re.IGNORECASE,
    )
    assigned_owner = re.search(
        r"\bassigned\s+to\s+([^|,.;]+?)(?=\s+(?:due|by|deadline)\b|$)",
        text,
        re.IGNORECASE,
    )
    ownership_claim = re.search(
        r"^(?:[-*+]|\d+[.)])?\s*([^|,.;]+?)\s+"
        r"(?:owns|is\s+responsible\s+for)\b",
        text,
        re.IGNORECASE,
    )
    owner = explicit_owner or assigned_owner or ownership_claim or re.search(
        r"\b(?:for|owner:?)\s+([^|,.]+?)(?=\s+(?:due|by|completed)\b|$)",
        text,
        re.IGNORECASE,
    )
    if owner:
        fields["owner"] = owner.group(1).strip()
    for field, value in (column_fields or {}).items():
        if field == "amount":
            match = re.search(r"([-+]?\d+(?:\.\d+)?)\s+([A-Za-z]{3})", value)
            if match:
                fields["amount"] = Decimal(match.group(1))
                fields["units"] = match.group(2).upper()
        elif field in {"deadline", "completion_date"}:
            match = re.search(r"\b\d{4}-\d{2}-\d{2}\b", value)
            if match:
                fields[field] = match.group(0)
        elif field == "owner":
            fields["owner"] = value
        elif field == "status":
            fields["status"] = value
    if not explicit_owner:
        bound_fields = evidence.get("fields") or {}
        for field in ("owner", "completion_date"):
            value = bound_fields.get(field)
            if (
                field not in fields
                and value is not None
                and str(value).casefold() in text.casefold()
            ):
                fields[field] = value
    return fields, errors


def _verify_rendered_claims(
    claims: list[dict[str, Any]],
    evidence: dict[str, dict[str, Any]],
    *,
    as_of: str | None,
    destination: str | None = None,
    revoked_references: set[str] | None = None,
) -> list[dict[str, Any]]:
    errors: list[dict[str, Any]] = []
    for rendered in claims:
        references = rendered["references"]
        if len(references) != 1:
            errors.append({
                "reference": "rendered:unbound",
                "supported": False,
                "withhold": True,
                "errors": ["rendered:claim must have exactly one bound reference"],
                "line": rendered["line"],
            })
            continue
        reference = references[0]
        record = evidence.get(reference)
        bound_claims = record.get("claims", []) if record else []
        rendered_fields, field_errors = _extract_rendered_fields(
            rendered["text"],
            record or {},
            rendered.get("column_fields"),
        )
        normalized_text = _normalize_rendered_claim(rendered["text"])
        matches = [
            candidate
            for candidate in bound_claims
            if (
                _normalize_rendered_claim(str(candidate.get("text") or ""))
                == normalized_text
                or (
                    candidate.get("text_digest")
                    and str(candidate.get("text_digest")) == _claim_digest(normalized_text)
                )
            )
        ]
        if not record or not matches or field_errors:
            errors.append({
                "reference": f"rendered:{reference}" if record else "rendered:unbound",
                "supported": False,
                "withhold": True,
                "errors": field_errors or [
                    "rendered:full claim text or normalized digest is not bound"
                ],
                "line": rendered["line"],
            })
            continue
        candidate = dict(matches[0])
        if rendered["status"]:
            candidate["status"] = rendered["status"]
        if as_of and "as_of" not in candidate:
            candidate["as_of"] = as_of
        for field, value in rendered_fields.items():
            candidate[field] = value
        verified = validate_claim(
            candidate,
            record,
            evidence,
            destination=destination,
            revoked_references=revoked_references,
        )
        if not verified["supported"]:
            verified["reference"] = f"rendered:{reference}"
            verified["line"] = rendered["line"]
            errors.append(verified)
    return errors


def _record_reference(reference: str, source: dict[str, Any]) -> dict[str, Any]:
    record = dict(source)
    record.setdefault("reference", reference)
    return record


def audit_text(
    text: str,
    *,
    file: str = "<text>",
    registry_path: Path | None = None,
    evidence: dict[str, dict[str, Any]] | None = None,
    claims: list[dict[str, Any]] | None = None,
    as_of: str | None = None,
    destination: str | None = None,
    revoked_references: set[str] | None = None,
    non_claim_allowlist: set[str] | None = None,
    assembler_pages: list[dict[str, Any]] | None = None,
    page_objects: list[dict[str, Any]] | None = None,
) -> dict:
    """Validate in-memory fixture or briefing text without writing an audit."""
    lines = text.splitlines()
    marker_free_text = _without_missing_markers(text)

    oi_nums = _RX_SRC_OI.findall(marker_free_text)
    state_domains = _RX_SRC_STATE.findall(marker_free_text)
    signal_nums = _RX_SRC_SIGNAL.findall(marker_free_text)
    missing = _RX_MISSING.findall(text)
    bad = _RX_BAD_SRC.findall(marker_free_text)

    valid_ids = set() if evidence is not None else _valid_oi_ids()
    references = {
        *(f"OI-{n}" for n in oi_nums),
        *(f"state:{domain}" for domain in state_domains),
        *(f"signal:SIG-{n}" for n in signal_nums),
    }
    invalid_oi = [f"OI-{n}" for n in oi_nums if f"OI-{n}" not in valid_ids]
    valid_domains = _valid_domain_ids(registry_path)
    invalid_domains = sorted({domain for domain in state_domains if domain not in valid_domains})

    invalid_references: list[str] = []
    if evidence is not None:
        invalid_oi = []
        claim_items = claims if claims is not None else [
            claim
            for record in evidence.values()
            for claim in record.get("claims", [])
            if str(claim.get("reference") or "") in references
        ]
        historical = {
            str(claim.get("reference"))
            for claim in claim_items
            if claim.get("temporal_scope") == "historical"
        }
        for reference in sorted(references):
            record = evidence.get(reference)
            if (
                record is None
                or not record.get("revision")
                or str(record.get("reference") or reference) != reference
                or record.get("permitted") is not True
                or record.get("revoked") is True
                or record.get("superseded_by")
                or reference in (revoked_references or set())
            ):
                invalid_references.append(reference)
                continue
            if as_of:
                as_of_time = _parse_time(as_of)
                valid_from = _parse_time(record.get("valid_from"))
                valid_to = _parse_time(record.get("valid_to"))
                if (
                    as_of_time is None
                    or (record.get("valid_from") and valid_from is None)
                    or (record.get("valid_to") and valid_to is None)
                    or (valid_from and as_of_time < valid_from)
                    or (valid_to and as_of_time > valid_to and reference not in historical)
                ):
                    invalid_references.append(reference)
            elif record.get("valid_from") or record.get("valid_to"):
                invalid_references.append(reference)
        claim_errors = [
            result
            for claim in claim_items
            if (result := validate_claim(
                {**claim, **({"as_of": as_of} if as_of and "as_of" not in claim else {})},
                _record_reference(
                    str(claim.get("reference") or ""),
                    evidence.get(str(claim.get("reference") or ""), {}),
                ),
                evidence,
                destination=destination,
                revoked_references=revoked_references,
            ))["withhold"]
        ]
        claim_errors.extend(
            _verify_rendered_claims(
                _rendered_claims(
                    lines,
                    non_claim_allowlist=non_claim_allowlist,
                    assembler_pages=assembler_pages if assembler_pages is not None else page_objects,
                ),
                evidence,
                as_of=as_of,
                destination=destination,
                revoked_references=revoked_references,
            )
        )
    else:
        invalid_references = list(invalid_oi)
        claim_errors = []
    if not destination:
        claim_errors.append({
            "reference": "destination",
            "supported": False,
            "withhold": True,
            "errors": ["destination:actual destination is required"],
            "line": 0,
        })

    return {
        "file": file,
        "oi": len(oi_nums),
        "state": len(state_domains),
        "signal": len(signal_nums),
        "missing": len(missing),
        "bad": bad,
        "invalid_oi": invalid_oi,
        "invalid_domains": invalid_domains,
        "invalid_references": invalid_references,
        "destination": destination,
        "claim_errors": claim_errors,
        "withheld": bool(
            bad
            or invalid_oi
            or invalid_domains
            or invalid_references
            or any(result["withhold"] for result in claim_errors)
        ),
        "uncited": len(_uncited_facts(lines)),
        "total_src": len(oi_nums) + len(state_domains) + len(signal_nums),
    }


def audit(
    path: Path,
    **options: Any,
) -> dict:
    return audit_text(path.read_text(encoding="utf-8"), file=path.name, **options)


def _append_audit(r: dict) -> None:
    today = date.today().isoformat()
    summary = (
        f"{today} | {r['file']} | "
        f"src={r['total_src']} (OI={r['oi']} state={r['state']} sig={r['signal']}) | "
        f"missing={r['missing']} | uncited={r['uncited']} | "
        f"bad={len(r['bad'])} | invalid_oi={len(r['invalid_oi'])}\n"
    )
    with open(_AUDIT_FILE, "a", encoding="utf-8") as fh:
        fh.write(summary)


def main() -> int:
    args = sys.argv[1:]
    if not args or args[0] in ("-h", "--help"):
        print(__doc__)
        return 0

    if args[0] == "--last":
        candidates = sorted(
            _ROOT.glob("briefings/*.md"),
            key=lambda p: p.stat().st_mtime,
            reverse=True,
        )
        targets = [p for p in candidates if "digest" not in p.name][:1]
    elif args[0] == "--all":
        candidates = sorted(
            _ROOT.glob("briefings/*.md"),
            key=lambda p: p.stat().st_mtime,
            reverse=True,
        )
        targets = [p for p in candidates if "digest" not in p.name][:5]
    else:
        targets = [Path(a) for a in args]

    rc = 0
    for target in targets:
        if not target.exists():
            print(f"[audit] ERROR: {target} not found", file=sys.stderr)
            rc = 1
            continue
        r = audit(target, destination="owner")
        _append_audit(r)
        flag = "✓" if not (r["uncited"] or r["bad"] or r["invalid_oi"]) else "⚠"
        extras = ""
        if r["invalid_oi"]:
            extras += f" INVALID_OI={r['invalid_oi']}"
        if r["bad"]:
            extras += f" BAD={r['bad'][:2]}"
        print(
            f"{flag} {r['file']}: src={r['total_src']} "
            f"missing={r['missing']} uncited={r['uncited']}{extras}"
        )
    return rc


if __name__ == "__main__":
    sys.exit(main())
