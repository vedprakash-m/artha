#!/usr/bin/env python3
# pii-guard: ignore-file — this source file contains PII pattern strings as code, not PII
"""
pii_guard.py — Artha pre-persist PII filter (Layer 1 of defense-in-depth)

Pure Python port of pii_guard.sh. Cross-platform (macOS, Windows, Linux).
Requires only the Python standard library — no third-party dependencies.

Usage:
    pii_guard.py scan   [file]   — detect only; exit 1 if PII found
    pii_guard.py filter [file]   — replace PII tokens; filtered text to stdout; exit 1 if found
    pii_guard.py test            — run built-in test suite
    pii_guard.py version         — print version and exit 0

stdin mode (no file arg):  reads from stdin
file mode:                 reads from the specified file path

Architecture:
    Layer 1 (this script): device-local Python regex, BEFORE writing to state files.
    Layer 2: AI semantic redaction, applied AFTER extraction.
    Together = defense-in-depth. If this script exits non-zero, catch-up HALTS.

Design: sentinel-based allowlist — protect USCIS/Amazon receipt numbers before
scanning, restore after. Substitution order matters (ITIN before SSN).

Behavioral contract (must be preserved across all versions):
    stderr format: PII_FOUND:<comma-separated types>  (e.g. PII_FOUND:SSN,CC)
    exit 0:        no PII detected
    exit 1:        PII detected — types on stderr, filtered text on stdout (filter mode)
    scan mode:     print PII_FOUND to stderr; stdout unchanged (clean text echoed)
    filter mode:   print filtered text to stdout; PII_FOUND on stderr if found
    test mode:     run 19+ test cases; exit 0 on all pass

Ref: TS §8.6, T-1A.1.5, standardization.md §7.6.1
"""

from __future__ import annotations

import os
import re
import sys
import unicodedata
from datetime import datetime, timezone
from itertools import chain
from pathlib import Path

VERSION = "1.0.0"

_ARTHA_DIR = Path(__file__).resolve().parent.parent
try:
    from lib.local_paths import audit_log_path as _audit_log_path
except ImportError:  # the privacy hooks load this module standalone, without scripts/lib
    _audit_log_path = None
# Machine-local audit log (never the synced state/ folder) whether or not scripts/lib is importable.
_AUDIT_LOG = (_audit_log_path(_ARTHA_DIR) if _audit_log_path is not None else
              Path(os.environ.get("ARTHA_LOCAL_DIR") or Path.home() / ".artha-local").expanduser() / "audit.md")
_EMAIL_ID = os.environ.get("ARTHA_EMAIL_ID", "unknown")

# ─────────────────────────────────────────────────────────────────────────────
# Allowlist: patterns that must NOT be treated as PII.
# Applied as sentinels BEFORE PII scanning (preserved through substitution).
# ─────────────────────────────────────────────────────────────────────────────

_ALLOWLIST_PATTERNS: list[re.Pattern] = [
    re.compile(r"IOE\d{10}"),          # USCIS receipt number (IOE)
    re.compile(r"SRC\d{10}"),          # USCIS receipt number (SRC)
    re.compile(r"LIN\d{10}"),          # USCIS receipt number (LIN)
    re.compile(r"EAC\d{10}"),          # USCIS receipt number (EAC)
    re.compile(r"WAC\d{10}"),          # USCIS receipt number (WAC)
    re.compile(r"NBC\d{10}"),          # USCIS receipt number (NBC)
    re.compile(r"MSC\d{10}"),          # USCIS receipt number (MSC)
    re.compile(r"ZLA\d{10}"),          # USCIS receipt number (ZLA)
    re.compile(r"\d{3}-\d{7}-\d{7}"),  # Amazon order number
    re.compile(r"\*{4}\d{4}"),         # Masked credit card (already redacted)
]

# ─────────────────────────────────────────────────────────────────────────────
# PII patterns (in substitution order — ITIN before SSN is critical)
# ─────────────────────────────────────────────────────────────────────────────

# Each identifier has a label and shape, extra patterns, or both. Phases preserve precedence.
_NATIONAL_ID_FORMATS = (
    ('PAN', 'PAN|permanent\\s+account\\s+number', '[A-Z]{5}\\d{4}[A-Z]', (
        ('label_first', r"\b(PAN|permanent\s*account)\s*[:#]?\s*([A-Z]{5}\d{4}[A-Z])\b", re.IGNORECASE, r"\1:[PII-FILTERED-PAN]"),
    )),
    ('AADHAAR', None, None, (
        ('label_first', r"\b(aadhaar|aadhar|uid)\s*[:#]?\s*(\d{4}[\s-]?\d{4}[\s-]?\d{4})\b", re.IGNORECASE, r"\1:[PII-FILTERED-AADHAAR]"),
        ('script', r"(?:आधार(?:\s*कार्ड)?|aadhar|aadhaar|UID)\s*[:#]?\s*[\u0966-\u096F]{4}[\s\-]?[\u0966-\u096F]{4}[\s\-]?[\u0966-\u096F]{4}", re.IGNORECASE, r"[PII-FILTERED-AADHAAR]"),
    )),
    ('NINO', 'NI(?:NO)?|national\\s*insurance(?:\\s+number)?', '[A-Z]{2}[ ]?\\d{2}[ ]?\\d{2}[ ]?\\d{2}[ ]?[A-Z]', (
        ('label_rest', r"\b(NI(?:NO)?|national\s*insurance)\s*[:#]?\s*([A-Z]{2}\d{6}[A-Z])\b", re.IGNORECASE, r"\1:[PII-FILTERED-NINO]"),
    )),
    ('SIN', 'SIN|social\\s*insurance(?:\\s+number)?', '\\d{3}[ -]?\\d{3}[ -]?\\d{3}', (
        ('label_rest', r"\b(SIN|social\s*insurance)\s*[:#]?\s*(\d{3}[\s-]?\d{3}[\s-]?\d{3})\b", re.IGNORECASE, r"\1:[PII-FILTERED-SIN]"),
    )),
    ('TFN', 'TFN|tax\\s*file\\s*number', '\\d{8,9}', (
        ('label_rest', r"\b(TFN|tax\s*file\s*number)\s*[:#]?\s*(\d{8,9})\b", re.IGNORECASE, r"\1:[PII-FILTERED-TFN]"),
    )),
    ('UTR', 'UTR|unique\\s+taxpayer\\s+reference', '\\d{5}[ -]?\\d{5}', ()),
    ('STEUER_ID', 'Steuer[- ]?ID|Steueridentifikationsnummer|German\\s+tax\\s+ID', '\\d{2}[ ]?\\d{3}[ ]?\\d{3}[ ]?\\d{3}', ()),
    ('NUMERO_FISCAL', 'num[ée]ro\\s+fiscal|French\\s+tax\\s+ID', '\\d{2}[ ]?\\d{2}[ ]?\\d{3}[ ]?\\d{3}[ ]?\\d{3}', ()),
    ('CPF', 'CPF|cadastro\\s+de\\s+pessoas\\s+f[ií]sicas', '\\d{3}\\.?\\d{3}\\.?\\d{3}-?\\d{2}', ()),
    ('NRIC', 'NRIC|Singapore\\s+(?:national\\s+)?(?:ID|identity\\s+card)', '[STFGM]\\d{7}[A-Z]', ()),
    ('ITIN', None, None, (
        ('tax', r"\b9\d{2}-[789]\d-\d{4}\b", 0, r"[PII-FILTERED-ITIN]"),
    )),
    ('SSN', None, None, (
        ('tax', r"\b\d{3}-\d{2}-\d{4}\b", 0, r"[PII-FILTERED-SSN]"),
        ('tax', r"\b(SSN|social[ _]security(?:[ _]number)?|tax[ _]id)\s*[:#]?\s*\d{9}\b", re.IGNORECASE, r"\1:[PII-FILTERED-SSN]"),
    )),
    ('ANUM', None, None, (
        ('registration', r"\bA(\d{8,9})\b(?!\d)", 0, r"[PII-FILTERED-ANUM]"),
    )),
)


def _national_ids(phase: str):
    for kind, _labels, _shape, variants in _NATIONAL_ID_FORMATS:
        for stage, expression, flags, replacement in variants:
            if stage == phase:
                yield re.compile(expression, flags), replacement, kind


_STATE_LICENCE_FORMATS = (
    (r"CA|California", r"[A-Z]\d{7}"),
    (r"TX|Texas|CO|Colorado|OH|Ohio", r"\d{8}"),
    (r"NY|New[ \t]+York", r"\d{9}|[A-Z]{3}\d{6}"),
    (r"NJ|New[ \t]+Jersey", r"[A-Z]\d{14}"),
    (r"WI|Wisconsin", r"[A-Z]\d{13}"),
    (r"IL|Illinois", r"[A-Z]\d{11}"),
    (r"FL|Florida", r"[A-Z]\d{12}"),
    (r"WA|Washington", r"(?-i:WDL[A-Z0-9]{9})"),
)
_LICENCE_LABEL = r"(?:driver[’']?s?[ \t]+licen[sc]e|state[ \t]+ID|DL)(?:[ \t]+(?:number|no\.?))?"
_LICENCE_JURISDICTIONS = "|".join(states for states, _ in _STATE_LICENCE_FORMATS)

_LOCALITY_LABELS = (
    r"dirección|calle|avenida|barrio|colonia|municipio|código postal|apartamento|pueblo",
    r"العنوان|الشارع|الحي|المدينة|القرية|المبنى|الشقة|المنطقة|الرمز البريدي",
    r"地址|街道|小区|社区|村庄|门牌号|楼栋|单元|邮政编码",
    r"адрес|улица|проспект|переулок|район|посёлок|деревня|квартира|индекс",
    r"địa chỉ|đường|phố|phường|quận|huyện|làng|căn hộ|mã bưu chính",
)

_PII_RULES: list[tuple[re.Pattern, str, str]] = [
    *(
        (re.compile(rf"\b((?:{labels})(?:[ \t]+(?:number|no\.?))?)[ \t]*[:#]?[ \t]*"
                    rf"((?:{shape}))\b", re.IGNORECASE),
         rf"\1:[PII-FILTERED-{kind}]", kind)
        for kind, labels, shape, _ in _NATIONAL_ID_FORMATS if labels is not None
    ),
    *(
        (re.compile(rf"\b((?:{states})[ \t]+{_LICENCE_LABEL}|"
                    rf"{_LICENCE_LABEL}[ \t]+(?:{states}))[ \t]*[:#]?[ \t]*(?:{shape})\b", re.IGNORECASE),
         r"\1:[PII-FILTERED-DL]", "DL")
        for states, shape in _STATE_LICENCE_FORMATS
    ),
    *(
        (re.compile(rf"\b{shape}\b"), "[PII-FILTERED-DL]", "DL")
        for _, shape in _STATE_LICENCE_FORMATS if shape.startswith("(?-i:")
    ),
    *(
        (re.compile(rf"(?<!\w)(?:{labels})[ \t]*[:：][ \t]*[^\W_]+(?:[-’'][^\W_]+)*", re.IGNORECASE),
         "[PII-FILTERED-ADDR]", "ADDR")
        for labels in _LOCALITY_LABELS
    ),
    *_national_ids('tax'),
    # Visa card: 4XXX XXXX XXXX XXXX
    (
        re.compile(r"\b4\d{3}[\s\-]?\d{4}[\s\-]?\d{4}[\s\-]?\d{4}\b"),
        "[PII-FILTERED-CC]",
        "CC",
    ),
    # Mastercard: 5[1-5]XX XXXX XXXX XXXX
    (
        re.compile(r"\b5[1-5]\d{2}[\s\-]?\d{4}[\s\-]?\d{4}[\s\-]?\d{4}\b"),
        "[PII-FILTERED-CC]",
        "CC",
    ),
    # Amex: 3[47]XX XXXXXX XXXXX
    (
        re.compile(r"\b3[47]\d{2}[\s\-]?\d{6}[\s\-]?\d{5}\b"),
        "[PII-FILTERED-CC]",
        "CC",
    ),
    # Discover: 6011 or 65XX XXXX XXXX XXXX
    (
        re.compile(r"\b6(?:011|5\d{2})[\s\-]?\d{4}[\s\-]?\d{4}[\s\-]?\d{4}\b"),
        "[PII-FILTERED-CC]",
        "CC",
    ),
    # Bank routing number (9 digits, in context)
    (
        re.compile(
            r"\b(routing|aba|transit)(\s*(?:number|no|#)?)\s*[:#]?\s*(\d{9})\b",
            re.IGNORECASE,
        ),
        r"\1\2:[PII-FILTERED-ROUTING]",
        "ROUTING",
    ),
    # Bank account number (in context)
    (
        re.compile(
            r"\b(account\s*(?:number|no|#))\s*[:#]?\s*(\d{8,17})\b",
            re.IGNORECASE,
        ),
        r"\1:[PII-FILTERED-ACCT]",
        "ACCT",
    ),
    # US Passport number: letter + 8 digits
    (
        re.compile(
            r"\b(passport\s*(?:number|no|#)?)\s*[:#]?\s*([A-Z]\d{8})\b",
            re.IGNORECASE,
        ),
        r"\1:[PII-FILTERED-PASSPORT]",
        "PASSPORT",
    ),
    *_national_ids('registration'),
    # Preserve the same-line context window for longer identifiers.
    (
        re.compile(
            rf"(?:driver.?s?\s*licen[sc]e|\bDL\b|\b(?:{_LICENCE_JURISDICTIONS})\b|state\s*id)"
            r"[^\n]{0,50}\b([A-Z]\d{12})\b",
            re.IGNORECASE,
        ),
        "[PII-FILTERED-DL]",
        "DL",
    ),
    # Explicit licence labels without a jurisdiction.
    (
        re.compile(
            r"\b(driver.?s?\s*licen[sc]e|state\s*id|state\s*identification|"
            r"id\s*(?:card|number|no)|DL\s*(?:number|no|#)?|"
            r"license\s*(?:number|no|#))\s*[:#]?\s*([A-Z]{0,3}\d{6,14}[A-Z0-9]{0,3})\b",
            re.IGNORECASE,
        ),
        r"\1:[PII-FILTERED-DL]",
        "DL",
    ),
    *_national_ids('label_first'),
    # Alternate passport length with an explicit label.
    (
        re.compile(
            r"\b(passport\s*(?:number|no|#)?)\s*[:#]?\s*([A-Z]\d{7})\b",
            re.IGNORECASE,
        ),
        r"\1:[PII-FILTERED-PASSPORT]",
        "PASSPORT",
    ),
    *_national_ids('label_rest'),
    # Existing script-specific phone, ID and address redactions.
    # These supplement the general language fence below.
    (
        re.compile(r"(?<![\u0966-\u096F])[\u0966-\u096F]{10}(?![\u0966-\u096F])"),
        "[PII-FILTERED-PHONE]",
        "PHONE",
    ),
    # Phone with keyword context.
    (
        re.compile(
            r"(?:फ़ोन|फोन|मोबाइल|call|tel|ph(?:one)?)\s*[:#]?\s*[+0]?[\u0966-\u096F][\u0966-\u096F\s\-]{8,13}",
            re.IGNORECASE,
        ),
        "[PII-FILTERED-PHONE]",
        "PHONE",
    ),
    *_national_ids('script'),
    # ── Contextual name patterns (RD-05) ───────────────────────────────────
    # DEBT-PII-003: Names in email subject context.
    # Matches First [Middle] Last capitalized names after "for", "re:", etc.
    # Gated by config/guardrails.yaml → pii_guard.contextual_name_scrubbing.
    # Loaded dynamically by _maybe_add_name_in_subject_pattern() at first call.
    # DO NOT activate unconditionally — may have FPs on org names.
    # This placeholder entry is replaced when the config flag is enabled.
    (
        re.compile(r"(?!x)x"),  # Placeholder — replaced by _maybe_add_name_in_subject_pattern()
        "[PII-NAME]",
        "NAME_IN_SUBJECT",
    ),
    # Locality keywords followed by a script-specific address token.
    (
        re.compile(
            r"(?:गली|मोहल्ला|नगर|कॉलोनी|कालोनी|सेक्टर|मकान|पता|गाँव|ग्राम)\s+[\u0900-\u097F]+",
            re.IGNORECASE,
        ),
        "[PII-FILTERED-ADDR]",
        "ADDR",
    ),
]


# ─────────────────────────────────────────────────────────────────────────────
# Language fence — flags content in non-Latin scripts pending i18n validation
# (§10.1 Phase 0 safeguard; lifted after Phase 2 validation sign-off)
# ─────────────────────────────────────────────────────────────────────────────

SCRIPT_REVIEW = "PII_SCRIPT_REVIEW"


def _script_names(text: str):
    """Yield Unicode names for script-bearing characters."""
    for char in text:
        if char.isascii() or char in "µμΔΩπ":
            continue
        if "\u0900" <= char <= "\u097f":  # Preserve whole-block script detection.
            yield "DEVANAGARI"
            continue
        category = unicodedata.category(char)
        name = unicodedata.name(char, "")
        if category in {"Lu", "Ll", "Lt", "Lm", "Lo", "Nl"}:
            normalized = unicodedata.normalize("NFKD", char)
            if "LATIN" not in name and any(c.isalpha() and not c.isascii() and
                                            "LATIN" not in unicodedata.name(c, "") for c in normalized):
                yield "HAN" if name.startswith("CJK ") else name
        elif category == "Nd" and not unicodedata.normalize("NFKC", char).isascii():
            yield name


def has_non_latin_script(text: str) -> bool:
    """Identify script-bearing Unicode characters, not standalone symbols."""
    return next(_script_names(text), None) is not None


_CONFIGURED_NAME_RULES: tuple[tuple[re.Pattern, str], ...] | None = None
_BLOCKED_SCRIPTS: tuple[str, ...] = ()


def _configured_name_rules() -> tuple[tuple[re.Pattern, str], ...]:
    """Load the profile's names and outbound script policy."""
    global _BLOCKED_SCRIPTS, _CONFIGURED_NAME_RULES
    if _CONFIGURED_NAME_RULES is not None:
        return _CONFIGURED_NAME_RULES
    rules = []
    try:
        from lib.config_loader import load_config  # noqa: PLC0415
        config = load_config("user_profile").get("pii_guard") or {}
        scripts = config.get("blocking_scripts")
        _BLOCKED_SCRIPTS = tuple(
            " ".join(value.replace("_", " ").replace("-", " ").upper().split())
            for value in scripts if isinstance(value, str) and value.strip()
        ) if isinstance(scripts, list) else ()
        names = config.get("known_names")
        if isinstance(names, list):
            escaped = [re.escape(n.strip()) for n in names if isinstance(n, str) and n.strip()]
            if escaped:
                rules.append((re.compile(r"(?:" + "|".join(escaped) + r")"), "KNOWN_NAME"))
    except Exception:  # noqa: BLE001 — degrade gracefully
        pass
    _CONFIGURED_NAME_RULES = tuple(rules)
    return _CONFIGURED_NAME_RULES


_NAME_IN_SUBJECT_LOADED = False


def _maybe_add_name_in_subject_pattern() -> None:
    """Activate the NAME_IN_SUBJECT rule if config/guardrails.yaml enables it.

    RD-05 / DEBT-PII-003: Contextual name scrubbing for email subjects.
    Gated behind `pii_guard.contextual_name_scrubbing: true` in guardrails.yaml
    to allow opt-out if FP rate on org names is too high.

    Replaces the NAME_IN_SUBJECT placeholder in _PII_RULES with a live regex
    that matches First [Middle] Last capitalized names preceded by contextual
    keywords ("for", "re:", "fw:", "appointment for", etc.).
    """
    global _NAME_IN_SUBJECT_LOADED  # noqa: PLW0603
    if _NAME_IN_SUBJECT_LOADED:
        return
    _NAME_IN_SUBJECT_LOADED = True

    try:
        from lib.config_loader import load_config  # noqa: PLC0415
        guardrails = load_config("guardrails")
        enabled = (guardrails.get("pii_guard") or {}).get("contextual_name_scrubbing", False)
    except Exception:  # noqa: BLE001
        enabled = False

    if not enabled:
        return  # placeholder stays as never-matching pattern — no-op

    name_re = re.compile(
        r"(?:(?:for|re:|fw:|fwd:|appointment\s+for|scheduled\s+for)\s+)"
        r"([A-Z][a-z]{1,15}(?:\s+[A-Z][a-z]{1,15}){1,2})\b",
        re.IGNORECASE,
    )
    for idx, (_pat, _repl, ptype) in enumerate(_PII_RULES):
        if ptype == "NAME_IN_SUBJECT":
            _PII_RULES[idx] = (name_re, "[PII-NAME]", "NAME_IN_SUBJECT")
            break


# ─────────────────────────────────────────────────────────────────────────────
# Core filter function
# ─────────────────────────────────────────────────────────────────────────────

_EMAIL_ONLY_RULES = ("NAME_IN_SUBJECT", "PII_UNVERIFIED_SCRIPT", SCRIPT_REVIEW)


def _has_blocking_findings(found: dict[str, int]) -> bool:
    return any(kind != SCRIPT_REVIEW for kind in found)


def _apply_filter(text: str, *, document: bool = False, keep_names: bool = False) -> tuple[str, dict[str, int]]:
    """Apply allowlist sentinels, PII substitutions, and restore sentinels.

    Returns:
        (filtered_text, found_types_dict)
        found_types_dict: {pii_type: count} — empty if no PII detected
    """
    original_text = text  # preserved for language-fence check

    # Step 1: protect allowlisted patterns with reversible sentinels
    sentinels: list[str] = []

    def _protect(m: re.Match) -> str:
        idx = len(sentinels)
        sentinels.append(m.group(0))
        return f"__AL{idx}LA__"

    for pattern in _ALLOWLIST_PATTERNS:
        text = pattern.sub(_protect, text)

    # Step 2: apply PII substitutions (order matters — ITIN before SSN)
    # RD-05: Activate contextual name pattern if guardrails.yaml enables it
    _maybe_add_name_in_subject_pattern()
    found: dict[str, int] = {}
    for compiled_re, replacement, pii_type in _PII_RULES:
        if keep_names and pii_type == "NAME_IN_SUBJECT":
            continue
        new_text, n = compiled_re.subn(replacement, text)
        if n > 0:
            found[pii_type] = found.get(pii_type, 0) + n
            text = new_text

    for pattern, kind in (() if keep_names else _configured_name_rules()):
        new_text, n = pattern.subn("[PII-FILTERED-NAME]", text)
        if n > 0:
            found[kind] = found.get(kind, 0) + n
            text = new_text

    # Step 3: restore sentinels
    for idx, original in enumerate(sentinels):
        text = text.replace(f"__AL{idx}LA__", original)

    scripts = _script_names(original_text)
    if (first := next(scripts, None)) is not None:
        blocking = any(name == script or name.startswith(script + " ")
                       for name in chain((first,), scripts) for script in _BLOCKED_SCRIPTS)
        found["PII_UNVERIFIED_SCRIPT" if blocking else SCRIPT_REVIEW] = 1

    # Contextual-name and script checks apply to messages, not ordinary repository prose.
    if document or os.environ.get("ARTHA_PII_DOC_SCAN"):
        for noisy in _EMAIL_ONLY_RULES:
            found.pop(noisy, None)

    return text, found


# ─────────────────────────────────────────────────────────────────────────────
# Public API (importable by safe_cli.py and other scripts)
# ─────────────────────────────────────────────────────────────────────────────

def scan(text: str) -> tuple[bool, dict[str, int]]:
    """Scan text for PII patterns without modifying it.

    Returns:
        (blocking_pii_found: bool, found_types: dict including advisory flags)
    """
    _, found = _apply_filter(text)
    return _has_blocking_findings(found), found


def scan_document(text: str, *, keep_names: bool = False) -> tuple[bool, dict[str, int]]:
    """Scan document prose without email-only contextual name rules."""
    _, found = _apply_filter(text, document=True, keep_names=keep_names)
    return bool(found), found


def filter_text(text: str, *, keep_names: bool = False) -> tuple[str, dict[str, int]]:
    """Filter PII from text, replacing with typed placeholders.

    Returns:
        (filtered_text: str, found_types: dict)
    """
    return _apply_filter(text, keep_names=keep_names)


# Action-payload fields to scan (order preserved for deterministic output)
_PAYLOAD_FIELDS: tuple[str, ...] = (
    "recipient", "payee", "body", "subject",
    "notes", "description", "memo",
)


def scan_action_payload(payload: dict) -> list[str]:
    """Scan an action proposal payload dict for PII patterns.

    Scans the following fields (if present and non-empty):
        recipient, payee, body, subject, notes, description, memo

    Returns a list of unique PII type labels found across all fields
    (e.g. ["SSN", "CC"]).  Empty list means no PII detected.
    Non-destructive — scan-only, payload is never modified.
    Emits ``pii.scan_hit`` telemetry on detection (non-fatal).
    """
    all_found: dict[str, int] = {}

    for field in _PAYLOAD_FIELDS:
        value = payload.get(field)
        if not isinstance(value, str) or not value:
            continue
        _, found = _apply_filter(value)
        for pii_type, count in found.items():
            all_found[pii_type] = all_found.get(pii_type, 0) + count

    labels: list[str] = sorted(all_found.keys() - {SCRIPT_REVIEW})

    if all_found:
        try:
            from lib.telemetry import emit  # lazy, non-fatal
            emit(
                "pii.scan_hit",
                extra={
                    "fields_scanned": [
                        f for f in _PAYLOAD_FIELDS if payload.get(f)
                    ],
                    "pii_labels": sorted(all_found),
                },
            )
        except Exception:
            pass

    return labels


# ─────────────────────────────────────────────────────────────────────────────
# Logging
# ─────────────────────────────────────────────────────────────────────────────

def _log_to_audit(pii_types: str, action: str) -> None:
    timestamp = datetime.now(timezone.utc).isoformat()
    entry = (
        f"[{timestamp}] PII_FILTER | email_id: {_EMAIL_ID} | "
        f"type: {pii_types} | action: {action}"
    )
    try:
        with open(_AUDIT_LOG, "a", encoding="utf-8") as f:
            f.write(entry + "\n")
    except OSError:
        pass  # audit log not writable; don't crash
    print(entry, file=sys.stderr)


# ─────────────────────────────────────────────────────────────────────────────
# CLI modes
# ─────────────────────────────────────────────────────────────────────────────

_IGNORE_DIRECTIVE = "pii-guard: ignore-file"


def _is_ignored_file(file_path: Path) -> bool:
    """Return True if the file contains the pii-guard: ignore-file directive in its first 5 lines.

    Use this to mark system source files whose content contains PII-like string
    literals as code/documentation rather than as actual PII.  Example:
        # pii-guard: ignore-file
    """
    try:
        with open(file_path, encoding="utf-8", errors="ignore") as f:
            for i, line in enumerate(f):
                if _IGNORE_DIRECTIVE in line:
                    return True
                if i >= 4:  # only scan first 5 lines
                    break
    except OSError:
        pass
    return False


def _read_input(args: list[str]) -> str:
    """Read from file argument or stdin."""
    if args:
        file_path = Path(args[0])
        if not file_path.exists():
            print(f"ERROR: file not found: {file_path}", file=sys.stderr)
            sys.exit(1)
        return file_path.read_text(encoding="utf-8", errors="replace")
    return sys.stdin.read()


def do_scan(args: list[str]) -> None:
    """Scan mode: detect PII, exit 1 if found. Does not modify text."""
    if args and _is_ignored_file(Path(args[0])):
        sys.exit(0)  # file marked as known-safe; skip scanning
    text = _read_input(args)
    pii_found, found_types = scan(text)
    if pii_found:
        types_str = ",".join(sorted(found_types.keys()))
        print(f"PII_FOUND:{types_str}", file=sys.stderr)
        _log_to_audit(types_str, "scan_blocked")
        sys.exit(1)
    if SCRIPT_REVIEW in found_types:
        print(f"PII_REVIEW:{SCRIPT_REVIEW}", file=sys.stderr)
    sys.exit(0)


def do_filter(args: list[str]) -> None:
    """Filter mode: replace PII tokens, print filtered text to stdout."""
    if args and _is_ignored_file(Path(args[0])):
        # File is marked as known-safe; pass through unchanged, exit 0.
        print(_read_input(args), end="")
        sys.exit(0)
    text = _read_input(args)
    filtered, found_types = filter_text(text)
    print(filtered, end="")
    if _has_blocking_findings(found_types):
        types_str = ",".join(sorted(found_types.keys()))
        print(f"PII_FOUND:{types_str}", file=sys.stderr)
        _log_to_audit(types_str, "filtered")
        sys.exit(1)
    if SCRIPT_REVIEW in found_types:
        print(f"PII_REVIEW:{SCRIPT_REVIEW}", file=sys.stderr)
    sys.exit(0)


# ─────────────────────────────────────────────────────────────────────────────
# Built-in test suite (mirrors pii_guard.sh do_test() exactly)
# ─────────────────────────────────────────────────────────────────────────────

def do_test() -> None:
    """Run built-in test suite. Exit 0 on all pass, exit 1 on any failure."""
    passed = 0
    failed = 0

    def check(description: str, text: str, expect_blocked: bool, expect_token: str = "") -> None:
        nonlocal passed, failed
        _, found = _apply_filter(text)
        pii_found = bool(found)

        if expect_blocked and not pii_found:
            print(f"  ✗ FAIL (no block): {description}")
            print(f"         Input:  {text}")
            failed += 1
            return

        if not expect_blocked and pii_found:
            print(f"  ✗ FAIL (false block): {description}")
            print(f"         Input:  {text}")
            print(f"         Found:  {found}")
            failed += 1
            return

        if expect_blocked and expect_token:
            filtered, _ = _apply_filter(text)
            if expect_token not in filtered:
                print(f"  ✗ FAIL (token missing): {description}")
                print(f"         Expected: {expect_token}")
                print(f"         Input:    {text}")
                print(f"         Output:   {filtered}")
                failed += 1
                return

        print(f"  ✓ PASS: {description}")
        passed += 1

    print("━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━")
    print("pii_guard.py built-in test suite")
    print("━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━")

    print("")
    print("── Section A: PII Detection ────────────────")
    check("SSN with dashes",      "Your SSN is 123-45-6789",               True,  "[PII-FILTERED-SSN]")
    check("SSN in statement",     "Social Security: 987-65-4321 on file",  True,  "[PII-FILTERED-SSN]")
    check("Visa (spaces)",        "Card: 4111 1111 1111 1111 charged",     True,  "[PII-FILTERED-CC]")
    check("Visa (dashes)",        "Card: 4111-1111-1111-1111 expired",     True,  "[PII-FILTERED-CC]")
    check("Mastercard",           "Card: 5500 0000 0000 0004 approved",    True,  "[PII-FILTERED-CC]")
    check("Amex",                 "Card: 3714 496353 98431 active",        True,  "[PII-FILTERED-CC]")
    check("Discover",             "Card: 6011 1111 1111 1117 active",      True,  "[PII-FILTERED-CC]")
    check("A-number",             "Alien Registration: A123456789 filed",  True,  "[PII-FILTERED-ANUM]")
    check("ITIN",                 "ITIN: 999-99-9999 on record",           True,  "[PII-FILTERED-ITIN]")
    check("Bank routing",         "routing number: 000000000 active",      True,  "[PII-FILTERED-ROUTING]")
    check("US Passport",          "Passport number: A12345678 verified",   True,  "[PII-FILTERED-PASSPORT]")
    check("Generic driver licence", "Driver licence: 00000000",           True,  "[PII-FILTERED-DL]")
    # Jurisdiction-specific licence formats
    check("FL Driver License",    "FL DL: G123456789012 on file",           True,  "[PII-FILTERED-DL]")
    check("CA DL in context",     "Driver's License: A1234567 CA",         True,  "[PII-FILTERED-DL]")
    check("TX DL in context",     "DL number: 12345678",                   True,  "[PII-FILTERED-DL]")
    check("NY DL in context",     "license number: ABC123456",             True,  "[PII-FILTERED-DL]")
    check("State ID in context",  "State ID: B98765432 issued",            True,  "[PII-FILTERED-DL]")
    check("WA Driver License",    "License: WDLTEST1234A issued",           True,  "[PII-FILTERED-DL]")
    check("DL no. keyword",       "License No: 98765432 valid",            True,  "[PII-FILTERED-DL]")

    print("")
    print("── Section B: Allowlist (must NOT block) ───")
    check("USCIS IOE receipt",    "Receipt: IOE0000000000 received",       False)
    check("USCIS SRC receipt",    "Case: SRC0000000000 pending",           False)
    check("USCIS LIN receipt",    "Receipt LIN0000000000 approved",        False)
    check("Amazon order",         "Order: 112-3456789-1234567 shipped",    False)
    check("Masked account",       "Account ****1234 charged 47.99",        False)

    print("")
    print("── Section C: Mixed / Edge cases ──────────")
    check("A-number + USCIS receipt", "Receipt SRC0000000000 for A000000000",  True, "[PII-FILTERED-ANUM]")
    check("ITIN distinct from SSN",   "ITIN 999-99-9999 is not an SSN",        True, "[PII-FILTERED-ITIN]")

    print("")
    print("── Section D: Non-US PII Patterns ─────────")
    check("India PAN",             "PAN: XXXXX0000X on file",               True, "[PII-FILTERED-PAN]")
    check("India Aadhaar",         "Aadhaar: 0000 0000 0000 verified",      True, "[PII-FILTERED-AADHAAR]")
    check("India Passport",        "Passport number: X0000000 issued",      True, "[PII-FILTERED-PASSPORT]")
    check("UK NI Number",          "NINO: AB123456C active",                True, "[PII-FILTERED-NINO]")
    check("Canada SIN",            "SIN: 123-456-789 on record",            True, "[PII-FILTERED-SIN]")
    check("Australia TFN",         "TFN: 123456789 registered",             True, "[PII-FILTERED-TFN]")

    print("")
    print(f"Results: {passed} passed, {failed} failed")
    print("━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━")

    sys.exit(0 if failed == 0 else 1)


# ─────────────────────────────────────────────────────────────────────────────
# Entry point
# ─────────────────────────────────────────────────────────────────────────────

def main() -> None:
    # Ensure UTF-8 output on Windows (subprocess/pytest may default to cp1252)
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    if hasattr(sys.stderr, "reconfigure"):
        sys.stderr.reconfigure(encoding="utf-8", errors="replace")

    # The config-driven rules load lazily and import foundation, which re-execs into the Artha venv when the
    # interpreter is not the venv one. A re-exec after stdin has been read would hand the new process an empty
    # stream, so the filter would print nothing and exit 0. Re-exec first, while stdin is still unread.
    if len(sys.argv) > 1 and sys.argv[1].lower() in ("scan", "filter"):
        try:
            from _bootstrap import reexec_in_venv  # noqa: PLC0415
        except ImportError:
            reexec_in_venv = None
        if reexec_in_venv is not None:
            reexec_in_venv()

    if len(sys.argv) < 2:
        print(
            "Usage: pii_guard.py {scan|filter|test|version} [file]\n"
            "\n"
            "  scan    — detect PII from stdin or file; exit 1 if any found\n"
            "  filter  — replace PII in stdin or file; filtered text to stdout; exit 1 if found\n"
            "  test    — run built-in test suite\n"
            "  version — print version\n"
            "\n"
            "  ARTHA_EMAIL_ID=<id>  — set email ID for accurate audit logging\n",
            file=sys.stderr,
        )
        sys.exit(1)

    cmd = sys.argv[1].lower()
    args = sys.argv[2:]

    if cmd == "scan":
        do_scan(args)
    elif cmd == "filter":
        do_filter(args)
    elif cmd == "test":
        do_test()
    elif cmd == "version":
        print(f"pii_guard.py {VERSION}")
        sys.exit(0)
    else:
        print(f"ERROR: unknown command '{cmd}'", file=sys.stderr)
        print("Valid commands: scan, filter, test, version", file=sys.stderr)
        sys.exit(1)


if __name__ == "__main__":
    main()
