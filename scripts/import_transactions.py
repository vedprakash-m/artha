#!/usr/bin/env python3
"""
import_transactions.py — Artha transaction importer

Parses configured CSV files and recognized bank/card exports from ~/Downloads/Transactions.
Built-in adapters (for example Chase, Citi, Discover, Fidelity and PayPal) illustrate
supported export formats; any institution can use a column-mapped CSV.
The importer normalises them into a single ledger, aggregates into Artha budget
categories, and writes:

  1. state/transactions.md   — full normalised ledger (vault-encrypted)
  2. state/finance.md        — updated ## Transaction History section
                              + updated ## Monthly Burn Rate Summary

Usage:
  python scripts/import_transactions.py --dry-run     # preview only
  python scripts/import_transactions.py               # write to state

Safety:
  - Net-negative write guard: aborts if changes would remove >20% of finance.md
  - No full account numbers stored (****XXXX format only)
  - Idempotent: replaces existing ## Transaction History if present
  - Does NOT touch state/finance.md frontmatter or any other section
"""

from __future__ import annotations

import csv
import io
import math
import os
import re
import sys
from collections import defaultdict
from datetime import date, datetime
from pathlib import Path
from typing import NamedTuple

sys.path.insert(0, str(Path(__file__).resolve().parent))
from lib import sealed_state
from lib.private_overrides import private_override  # noqa: E402

# ---------------------------------------------------------------------------
# Paths
# ---------------------------------------------------------------------------
ARTHA = Path(__file__).resolve().parent.parent
TRANSACTIONS_DIR = Path.home() / "Downloads" / "Transactions"
STATE_DIR = ARTHA / "state"

# ---------------------------------------------------------------------------
# Unified transaction record
# ---------------------------------------------------------------------------
def _spouse_label(config_dir: str | None = None) -> str:
    """Partner's first name from the local profile, when available."""
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    from lib.config_loader import load_config  # noqa: PLC0415
    try:
        name = load_config("user_profile", config_dir)["family"]["spouse"]["name"]
        return name.split()[0] if isinstance(name, str) and name.strip() else "Partner"
    except (KeyError, IndexError, TypeError, AttributeError):
        return "Partner"


def _owner_label(config_dir: str | None = None) -> str:
    """Account owner's first name from the git-ignored local profile; `Owner` when unavailable."""
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    from lib.config_loader import load_config  # noqa: PLC0415
    try:
        name = load_config("user_profile", config_dir)["family"]["primary_user"]["name"]
        return name.split()[0] if isinstance(name, str) and name.strip() else "Owner"
    except (KeyError, IndexError, TypeError, AttributeError):
        return "Owner"


def _account_owner(key: str | None, config_dir: str | None = None) -> str:
    owners = private_override("account_owners", {}, config_dir)
    return _spouse_label(config_dir) if isinstance(owners, dict) and owners.get(key) in ("spouse", "partner") else _owner_label(config_dir)


def _account_tag(key: str, config_dir: str | None = None) -> str:
    """Last four digits for an account key, from `private_overrides.account_last4` in the local profile."""
    mapping = private_override("account_last4", {}, config_dir)
    value = mapping.get(key) if isinstance(mapping, dict) else None
    return str(value)[-4:] if value else "0000"

class Txn(NamedTuple):
    date: date
    description: str      # truncated to 50 chars, no PII
    amount: float         # positive = spend/debit, negative = payment/credit
    raw_category: str
    account_last4: str    # e.g. "0000"
    institution: str
    owner: str            # account owner label from the local profile
    txn_type: str         # "debit" | "credit" | "payment" | "transfer"
    source_file: str      # basename of source file

# ---------------------------------------------------------------------------
# Budget category mapping
# ---------------------------------------------------------------------------
BUDGET_CATEGORIES = [
    "housing", "transportation", "groceries", "dining",
    "healthcare", "education", "subscriptions", "savings",
    "immigration", "personal", "travel", "other",
]

# Keyword → category mapping (applied to description + raw_category, lowercased)
CATEGORY_RULES: list[tuple[list[str], str]] = [
    # Housing
    (["mortgage", "hoa", "electric",
      "water district", "city water",
      "gas company", "republic services", "waste management",
      "home depot", "lowes", "ace hardware", "plumber", "electrician",
      "roofer", "rent", "zillow", "property tax"], "housing"),
    # Transportation
    (["car payment", "auto loan", "auto insurance", "car insurance", "vehicle insurance",
      "exxon", "shell", "chevron", "bp ", "arco", "76 ", "costco gas",
      "parking", "toll", "uber", "lyft", "avis", "hertz", "enterprise",
      "national car", "zipcar", "metro", "ev charg", "electric vehicle charg"], "transportation"),
    # Groceries
    (["costco", "amazon fresh", "whole foods", "trader joe",
      "safeway", "kroger", "winco",
      "sprouts",
      "grocery", "supermarket", "supermarkets", "merchandise"], "groceries"),
    # Dining
    (["restaurant", "dining", "food & drink", "doordash", "ubereats",
      "grubhub", "instacart meals", "mcdonald", "starbucks", "chick-fil",
      "chipotle", "panera",
      "ihop", "olive garden", "sushi", "pizza", "burger", "cafe",
      "coffee"], "dining"),
    # Healthcare
    (["pharmacy", "cvs", "walgreens", "rite aid",
      "hospital", "medical", "doctor", "dental", "vision",
      "optometry", "lab ", "quest diagnostics", "labcorp",
      "fsa", "hsa", "health", "ymca", "gym", "fitness",
      "planet fitness", "24 hour fitness", "la fitness",
      "great clips", "haircut", "massage"], "healthcare"),
    # Education
    (["school", "tuition", "tutoring", "sat prep", "act prep",
      "canvas", "college board", "university", "ets gre",
      "udemy", "coursera", "pluralsight", "linkedin learning",
      "amazon kindle", "book", "library"], "education"),
    # Subscriptions
    (["netflix", "spotify", "hulu", "disney", "hbo", "max ", "peacock",
      "paramount", "apple.com/bill", "apple tv", "apple one",
      "microsoft xbox", "xbox game", "nintendo", "amazon prime",
      "amazon.com", "1password", "dropbox", "google one",
      "youtube premium", "audible", "kindle unlimited",
      "t-mobile", "tmobile", "verizon", "att ", "at&t",
      "comcast", "xfinity", "spectrum", "subscription",
      "saas", "software", "cloud"], "subscriptions"),
    # Savings / transfers
    (["payment thank you", "internet payment", "autopay",
      "401k", "403b", "ira", "529", "brokerage transfer", "investment"], "savings"),
    # Immigration
    (["immigration", "visa application", "residency permit", "work permit"], "immigration"),
    # Travel
    (["airline", "united airlines", "delta ", "american air",
      "alaska air", "southwest", "spirit air", "jetblue",
      "hotel", "marriott", "hilton", "hyatt", "ihg", "airbnb",
      "vrbo", "expedia", "booking.com", "priceline",
      "travel", "trip", "vacation", "cruise"], "travel"),
    # Personal
    (["amazon mktpl", "target", "walmart", "nordstrom", "macy",
      "gap ", "old navy", "h&m ", "zara", "clothing", "apparel",
      "personal", "gift", "paypal", "venmo", "banking", "fee",
      "annual fee", "late fee", "foreign transaction"], "personal"),
]


def categorize(description: str, raw_category: str, *, config_dir: str | None = None) -> str:
    """Map description + raw_category to an Artha budget category."""
    text = (description + " " + raw_category).lower()
    merchants = private_override("merchant_categories", {}, config_dir)
    if isinstance(merchants, dict):
        for cat, keywords in merchants.items():
            if cat in BUDGET_CATEGORIES and isinstance(keywords, list) and any(isinstance(k, str) and k.lower() in text for k in keywords):
                return cat
    overrides = private_override("transaction_category_keywords", {}, config_dir)
    for keywords, cat in CATEGORY_RULES:
        configured = overrides.get(cat) if isinstance(overrides, dict) else None
        if isinstance(configured, list) and configured and all(isinstance(kw, str) and kw.strip() for kw in configured):
            keywords = configured
        if any(kw.lower() in text for kw in keywords):
            return cat
    return "other"


def _is_payment(description: str, raw_category: str, txn_type: str, *, config_dir: str | None = None) -> bool:
    """Return True for payment/credit rows that should be excluded from spend."""
    if txn_type in ("payment", "credit"):
        return True
    d = description.lower()
    c = raw_category.lower()
    default_phrases = [
        "account transfer", "ach debit", "ach transfer", "ach withdrawal", "autopay payment",
        "bank deposit", "bill payment", "e-payment", "funding", "internet payment",
        "loan payment", "mortgage payment", "non reference credit", "online payment", "payment received",
        "payment thank you", "payments and credits", "refund", "return", "reversal", "reverse ach",
        "transfer from", "transfer to", "web pymt", "wire transfer",
    ]
    configured = private_override("transaction_payment_phrases", [], config_dir)
    payment_signals = configured if isinstance(configured, list) and configured else default_phrases
    # Bank checks from debit accounts are typically large transfers, not spend
    if re.match(r'^check \d+$', d.strip()):
        return True
    return any(phrase.lower() in d or phrase.lower() in c for phrase in payment_signals
               if isinstance(phrase, str) and phrase)


def _clean(s: str) -> str:
    """Normalise whitespace, strip HTML entities, cap at 50 chars."""
    s = re.sub(r'&[a-z]+;', ' ', s)
    s = ' '.join(s.split())
    return s[:50]


# ---------------------------------------------------------------------------
# Parsers
# ---------------------------------------------------------------------------

def _header_matches(fields: tuple[str, ...], mapping: dict) -> bool:
    header = tuple(mapping["header"])
    if mapping.get("allow_extra_columns"):
        return set(header) <= set(fields)
    return fields == header


def _parse_mapped_csv(path: Path, mapping: dict, *, config_dir: str | None = None) -> list[Txn]:
    columns = mapping.get("columns")
    if (not isinstance(columns, dict) or not {"date", "description"} <= columns.keys()
            or not ({"amount"} <= columns.keys() or {"debit", "credit"} <= columns.keys())
            or not all(isinstance(value, str) and value for value in columns.values())):
        raise ValueError("mapped CSV requires date, description and amount or debit/credit columns")
    date_format = mapping.get("date_format", "%Y-%m-%d")
    spend_sign = mapping.get("spend_sign", "positive")
    if not isinstance(date_format, str) or not date_format or spend_sign not in ("positive", "negative"):
        raise ValueError("mapped CSV requires a date format and positive or negative spend sign")
    last4 = mapping.get("account_tag") or _last4_from_filename(path.name, config_dir)
    owner = (_owner_label(config_dir) if "header" in mapping
             else _account_owner(_account_key(path.name, config_dir), config_dir))
    records = []
    with path.open(encoding="utf-8-sig", errors="replace" if "header" in mapping else "strict", newline="") as file:
        reader = csv.reader(file)
        fields = ()
        for row in reader:
            fields = tuple(field.strip() for field in row)
            if not mapping.get("preamble") or _header_matches(fields, mapping):
                break
        required = [columns[key] for key in ("date", "description", "amount", "debit", "credit") if key in columns]
        if not set(required) <= set(fields) or ("header" not in mapping and not set(columns.values()) <= set(fields)):
            raise ValueError("mapped CSV columns do not match the export header")
        for values in reader:
            row = dict(zip(fields, values))

            def cell(key: str) -> str:
                return row.get(columns.get(key, ""), "").strip()

            def number(value: str) -> float:
                return float(value.replace(",", "") or "0")

            try:
                if any(row.get(key, "").strip() != value for key, value in mapping.get("include", {}).items()):
                    continue
                if any(phrase in row.get(key, "").strip().lower()
                       for key, phrases in mapping.get("exclude_contains", {}).items() for phrase in phrases):
                    continue
                when = datetime.strptime(cell("date"), date_format).date()
                description = _clean(cell("description")) or mapping.get("description_default", "")
                category = cell("category") or mapping.get("category_default", "")
                if mapping.get("uppercase_category"):
                    category = category.upper()
                if "amount" in columns:
                    amount = number(cell("amount"))
                    is_spend = (amount < 0 if spend_sign == "negative" else amount > 0)
                    txn_type = "debit" if is_spend else mapping.get("nonspend_type", "credit")
                    rule = mapping.get("nonnegative_type")
                    if rule and amount >= 0:
                        txn_type = (rule["match"] if row.get(rule["column"], "").strip().upper() == rule["value"]
                                    else rule["other"])
                    amount = abs(amount)
                else:
                    debit = number(cell("debit"))
                    amount, txn_type = (debit, "debit") if debit else (number(cell("credit")), "credit")
                if not math.isfinite(amount) or (not amount and not mapping.get("keep_zero")):
                    continue
                if not description and "header" not in mapping:
                    continue
            except ValueError:
                continue
            records.append(Txn(
                when, description, amount, category, last4,
                str(mapping.get("institution") or "CSV import"), owner, txn_type, path.name,
            ))
    return records


# ---------------------------------------------------------------------------
# Filename helpers
# ---------------------------------------------------------------------------

def _account_key(name: str, config_dir: str | None = None) -> str | None:
    aliases = private_override("account_aliases", {}, config_dir)
    if isinstance(aliases, dict):
        for fragment, key in aliases.items():
            if isinstance(fragment, str) and fragment and fragment.lower() in name.lower() and isinstance(key, str):
                return key
    return None


def _last4_from_filename(name: str, config_dir: str | None = None) -> str:
    """Use the configured account tag without exposing a full account number."""
    key = _account_key(name, config_dir)
    return _account_tag(key, config_dir) if key else 'XXXX'


# ---------------------------------------------------------------------------
# Main parser dispatcher
# ---------------------------------------------------------------------------

def parse_all_files(txn_dir: Path, *, config_dir: str | None = None) -> list[Txn]:
    from lib.config_loader import load_config

    if not txn_dir.is_dir():
        return []
    formats = load_config("bank_formats", str(ARTHA / "config")).get("formats", {})
    format_overrides = private_override("transaction_format_overrides", {}, config_dir)
    if isinstance(format_overrides, dict):
        formats = {
            name: {**spec, **format_overrides[name]}
            if isinstance(format_overrides.get(name), dict) else spec
            for name, spec in formats.items()
        }
    try:
        from addon_transaction_parsers import PARSERS as addon_parsers, detect as detect_addon
    except ModuleNotFoundError as exc:
        if exc.name != "addon_transaction_parsers":
            raise
        addon_parsers, detect_addon = {}, None
    configured = private_override("transaction_parsers", {}, config_dir)
    raw_mappings = private_override("transaction_csv_mappings", {}, config_dir)
    mappings = {
        prefix: mapping for prefix, mapping in raw_mappings.items()
        if isinstance(prefix, str) and prefix and isinstance(mapping, dict)
    } if isinstance(raw_mappings, dict) else {}
    parsers = {
        prefix: kind for prefix, kind in configured.items()
        if isinstance(prefix, str) and prefix and isinstance(kind, str) and (kind in formats or kind in addon_parsers)
    } if isinstance(configured, dict) else {}
    all_txns: list[Txn] = []
    deferred: list[Txn] = []
    for path in sorted(txn_dir.iterdir()):
        if not path.is_file():
            continue
        mapping = next((mappings[prefix] for prefix in sorted(mappings, key=len, reverse=True)
                        if path.name.startswith(prefix)), None)
        suffix = path.suffix.lower()
        try:
            kind = None
            if mapping is not None and suffix == ".csv":
                pass
            elif parsers:
                mapping = None
                if path.suffix == ".xls":
                    kind = next((kind for prefix, kind in parsers.items() if path.name.startswith(prefix)), None)
            elif suffix in {".xls", ".csv", ".html", ".htm"}:
                mapping = None
                with path.open(encoding="utf-8-sig", errors="replace") as source:
                    sample = source.read(65_536)
                if re.search(r"<t[dh]\b", sample, re.IGNORECASE):
                    kind = detect_addon(sample) if detect_addon else None
                else:
                    rows = [tuple(cell.strip() for cell in row) for row in csv.reader(io.StringIO(sample))]
                    candidates = [name for name, spec in formats.items() if any(
                        _header_matches(row, spec) for row in (rows if spec.get("preamble") else rows[:1])
                    )]
                    if len(candidates) == 1:
                        kind = candidates[0]
            else:
                mapping = None
            if kind in addon_parsers:
                parsed = addon_parsers[kind](path, config_dir=config_dir)
            else:
                if kind is not None:
                    mapping = formats[kind]
                if mapping is None:
                    print(f"Skipped {path.name}: set private_overrides.transaction_parsers")
                    continue
                parsed = _parse_mapped_csv(path, mapping, config_dir=config_dir)
            (deferred if mapping and mapping.get("append_last") else all_txns).extend(parsed)
            print(f"  Parsed {path.name}: {len(parsed)} rows")
        except (OSError, ValueError, UnicodeError, csv.Error) as exc:
            print(f"  WARNING: {path.name}: {exc}", file=sys.stderr)
    return all_txns + deferred


# ---------------------------------------------------------------------------
# Aggregation
# ---------------------------------------------------------------------------

def aggregate(txns: list[Txn], *, config_dir: str | None = None) -> dict:
    """Return monthly_spend[YYYY-MM][category] and paypal_yearly[YYYY]."""
    monthly_spend: dict[str, dict[str, float]] = defaultdict(lambda: defaultdict(float))
    paypal_yearly: dict[int, float] = defaultdict(float)

    for t in txns:
        if _is_payment(t.description, t.raw_category, t.txn_type, config_dir=config_dir):
            continue
        ym = t.date.strftime('%Y-%m')
        cat = categorize(t.description, t.raw_category)
        monthly_spend[ym][cat] += t.amount
        if t.institution == 'PayPal' and t.txn_type == 'debit':
            paypal_yearly[t.date.year] += t.amount

    return {
        'monthly_spend': dict(monthly_spend),
        'paypal_yearly': dict(paypal_yearly),
    }


def rolling_avg(monthly_spend: dict, months: int = 3) -> dict[str, float]:
    """3-month rolling average for the most recent N months with data."""
    sorted_months = sorted(monthly_spend.keys())
    recent = sorted_months[-months:] if len(sorted_months) >= months else sorted_months
    totals: dict[str, float] = defaultdict(float)
    for ym in recent:
        for cat, amt in monthly_spend[ym].items():
            totals[cat] += amt
    n = len(recent)
    return {cat: round(v / n, 2) for cat, v in totals.items()}


# ---------------------------------------------------------------------------
# Rendering
# ---------------------------------------------------------------------------

def render_monthly_table(monthly_spend: dict) -> str:
    """Markdown table of monthly spending by category (last 24 months)."""
    sorted_months = sorted(monthly_spend.keys())
    recent_24 = sorted_months[-24:]

    # Find categories that appear in at least one month
    active_cats = sorted({
        cat for ym in recent_24 for cat in monthly_spend.get(ym, {})
    })

    header = "| Month | " + " | ".join(c.capitalize() for c in active_cats) + " | Total |"
    sep = "|---|" + "---|" * (len(active_cats) + 1)
    rows_md = [header, sep]

    for ym in reversed(recent_24):
        data = monthly_spend.get(ym, {})
        total = sum(data.get(c, 0) for c in active_cats)
        cells = [f"${data.get(c, 0):,.0f}" for c in active_cats]
        rows_md.append(f"| {ym} | " + " | ".join(cells) + f" | ${total:,.0f} |")

    return "\n".join(rows_md)


def render_transactions_md(txns: list[Txn]) -> str:
    """Full normalised ledger as Markdown."""
    lines = [
        "---",
        'schema_version: "1.0"',
        f'last_updated: "{date.today()}"',
        "updated_by: import_transactions",
        "sensitivity: high",
        "encrypted: true",
        "---",
        "# Transaction Ledger",
        "",
        "> Normalised from bank/card CSV+HTML exports. Covers all accounts.",
        "> Payments and internal transfers excluded from spend columns.",
        "> Encrypted at rest — do not commit plaintext.",
        "",
        "## All Transactions",
        "",
        "| Date | Description | Amount | Category | Account | Institution | Owner | Type |",
        "|---|---|---|---|---|---|---|---|",
    ]
    for t in sorted(txns, key=lambda x: x.date, reverse=True):
        cat = categorize(t.description, t.raw_category)
        is_pay = _is_payment(t.description, t.raw_category, t.txn_type)
        amt_str = f"-${t.amount:,.2f}" if is_pay else f"${t.amount:,.2f}"
        lines.append(
            f"| {t.date} | {t.description} | {amt_str} | {cat} "
            f"| ****{t.account_last4} | {t.institution} | {t.owner} | {t.txn_type} |"
        )
    return "\n".join(lines) + "\n"


def render_finance_section(
    monthly_spend: dict, avg: dict[str, float], paypal_yearly: dict, txns: list[Txn],
) -> str:
    """Markdown block to insert/replace in finance.md."""
    today = date.today()
    dates = [txn.date for txn in txns]
    coverage = f" ({min(dates)} to {max(dates)})" if dates else ""
    lines = [
        f"## Transaction History",
        "",
        f"> Imported {today} from bank/card exports{coverage}.",
        "> Payments and credits excluded. All amounts in USD.",
        "",
        "### Monthly Spending by Category (last 24 months)",
        "",
        render_monthly_table(monthly_spend),
        "",
        "### 3-Month Rolling Averages (most recent 3 months)",
        "",
        "| Category | Avg/Month |",
        "|---|---|",
    ]
    total_avg = 0.0
    for cat in BUDGET_CATEGORIES:
        v = avg.get(cat, 0)
        if v > 0:
            lines.append(f"| {cat.capitalize()} | ${v:,.0f} |")
            total_avg += v
    lines.append(f"| **Total** | **${total_avg:,.0f}** |")
    lines.append("")

    lines.append("### Payment Platform Activity")
    lines.append("")
    lines.append("| Year | PayPal Debit Volume (USD) | Reference Amount (USD) | Status |")
    lines.append("|---|---|---|---|")
    for yr in sorted(paypal_yearly.keys(), reverse=True):
        vol = paypal_yearly[yr]
        threshold = 5000
        if vol > 20000:
            status = "🔴 Above upper reference amount"
        elif vol > 5000:
            status = "🟠 Above lower reference amount"
        elif vol > 0:
            status = "🟡 Below threshold"
        else:
            status = "🔵 No activity"
        lines.append(f"| {yr} | ${vol:,.0f} | ${threshold:,} | {status} |")
    lines.append("")
    return "\n".join(lines)


# ---------------------------------------------------------------------------
# State file update
# ---------------------------------------------------------------------------

NET_NEGATIVE_GUARD = 0.20   # abort if replacing section removes >20% of file

def update_finance_md(new_section: str, dry_run: bool) -> None:
    original = sealed_state.read_domain("finance", STATE_DIR)
    original_len = len(original)

    # Replace existing ## Transaction History section, or append before ## Archive
    section_pattern = re.compile(
        r'^## Transaction History\n.*?(?=^## |\Z)',
        re.MULTILINE | re.DOTALL,
    )
    if section_pattern.search(original):
        updated = section_pattern.sub(new_section + '\n', original)
    else:
        # Insert before ## Archive (last section)
        archive_pos = original.rfind('\n## Archive')
        if archive_pos != -1:
            updated = original[:archive_pos] + '\n\n' + new_section + '\n' + original[archive_pos:]
        else:
            updated = original.rstrip() + '\n\n' + new_section + '\n'

    # Also update ## Monthly Burn Rate Summary with real burn rate
    avg_section_start = updated.find('\n## Monthly Burn Rate Summary\n')
    if avg_section_start != -1:
        # Find total line
        total_match = re.search(r'^\*\*Total\*\* \| \*\*\$[\d,]+\*\*', new_section, re.MULTILINE)
        if total_match:
            total_str = re.search(r'\$[\d,]+', total_match.group()).group()
            # Replace placeholder burn rate line if it exists
            updated = re.sub(
                r'(Monthly estimated burn rate[^\n]*)',
                f'Monthly estimated burn rate: {total_str}/mo (3-month rolling avg, import {date.today()})',
                updated,
            )

    # Net-negative guard
    removed = original_len - len(updated)
    if removed > 0 and removed / original_len > NET_NEGATIVE_GUARD:
        print(f"\n⛔ NET-NEGATIVE GUARD: write would remove {removed/original_len:.1%} of finance.md. Aborting.")
        sys.exit(1)

    if dry_run:
        print(f"\n  [DRY RUN] finance.md: +{len(updated) - original_len:+,} bytes")
        print(f"  [DRY RUN] Would insert ## Transaction History ({len(new_section)} chars)")
    else:
        sealed_state.write_domain("finance", updated, STATE_DIR)
        print(f"  ✓ finance.md updated (+{len(updated) - original_len:+,} bytes)")


def write_transactions_md(content: str, dry_run: bool) -> None:
    if dry_run:
        lines = content.count('\n')
        print(f"  [DRY RUN] transactions.md: would create ({lines} lines, {len(content):,} bytes)")
    else:
        sealed_state.write_domain("transactions", content, STATE_DIR)
        print(f"  ✓ transactions written ({len(content.encode()):,} bytes, encrypted)")


# ---------------------------------------------------------------------------
# Preview / dry-run display
# ---------------------------------------------------------------------------

def print_preview(txns: list[Txn], agg: dict) -> None:
    monthly_spend = agg['monthly_spend']
    paypal_yearly = agg['paypal_yearly']
    avg = rolling_avg(monthly_spend)

    spend_txns = [t for t in txns if not _is_payment(t.description, t.raw_category, t.txn_type)]
    all_months = sorted({txn.date.strftime('%Y-%m') for txn in txns})

    print("\n" + "━" * 62)
    print("  ARTHA TRANSACTION IMPORT — PREVIEW")
    print("━" * 62)
    print(f"  Files parsed:     {len(set(t.source_file for t in txns))} source files")
    print(f"  Total rows:       {len(txns):,} transactions")
    print(f"  Spend rows:       {len(spend_txns):,} (payments/credits excluded)")
    print(f"  Date range:       {min(t.date for t in txns)} → {max(t.date for t in txns)}")
    print(f"  Months covered:   {len(all_months)} ({all_months[0]} to {all_months[-1]})")
    print()

    # Recent 6 months summary
    recent_months = sorted(monthly_spend.keys())[-6:]
    cats_shown = [c for c in BUDGET_CATEGORIES if any(monthly_spend.get(m, {}).get(c, 0) > 0 for m in recent_months)]
    print("  Monthly spend — last 6 months:")
    col_w = 11
    header = f"  {'Month':<9}" + "".join(f"{c.capitalize()[:9]:>{col_w}}" for c in cats_shown) + f"{'Total':>{col_w}}"
    print(header)
    print("  " + "-" * (9 + col_w * (len(cats_shown) + 1)))
    for ym in reversed(recent_months):
        data = monthly_spend.get(ym, {})
        total = sum(data.get(c, 0) for c in cats_shown)
        row = f"  {ym:<9}" + "".join(f"${data.get(c,0):>9,.0f}" for c in cats_shown) + f"${total:>9,.0f}"
        print(row)
    print()

    # Rolling averages
    total_avg = sum(avg.values())
    print(f"  3-month rolling avg burn rate:  ${total_avg:,.0f}/mo")
    top = sorted(avg.items(), key=lambda x: x[1], reverse=True)[:5]
    for cat, v in top:
        print(f"    {cat.capitalize():<18} ${v:>7,.0f}/mo")
    print()

    # PayPal 1099-K
    print("  PayPal volume (USD, debit spend only):")
    for yr in sorted(paypal_yearly.keys(), reverse=True):
        vol = paypal_yearly[yr]
        flag = " 🟠 >$5K" if vol > 5000 else ""
        if vol > 20000: flag = " 🔴 >$20K"
        print(f"    {yr}: ${vol:,.0f}{flag}")
    print()

    # Top merchants
    from collections import Counter
    top_merchants = Counter(t.description for t in spend_txns
                            if t.description.lower() not in ('', 'paypal', 'payment'))
    print("  Top 10 merchants by transaction count:")
    for merchant, count in top_merchants.most_common(10):
        print(f"    {count:3d}x  {merchant}")
    print()
    print("━" * 62)
    print(f"  Output: state/transactions.md  (~{len(spend_txns):,} rows)")
    print(f"  Output: state/finance.md       (## Transaction History added/updated)")
    print("━" * 62)


# ---------------------------------------------------------------------------
# Entry point
# ---------------------------------------------------------------------------

def main() -> None:
    dry_run = '--dry-run' in sys.argv or '-n' in sys.argv

    if dry_run:
        print("  Mode: DRY RUN (no files will be modified)")
    else:
        print("  Mode: WRITE (state files will be updated)")

    # Ensure vault is decrypted
    if not sealed_state.available("finance", STATE_DIR):
        print("\n⛔ the finance State File cannot be read. Check: python scripts/vault.py health")
        sys.exit(1)

    print(f"\nParsing files in {TRANSACTIONS_DIR} ...")
    txns = parse_all_files(TRANSACTIONS_DIR)

    if not txns:
        print("⛔ No transactions parsed. Check that files exist in ~/Downloads/Transactions")
        sys.exit(1)

    print(f"\nTotal transactions parsed: {len(txns):,}")

    agg = aggregate(txns)
    monthly_spend = agg['monthly_spend']
    paypal_yearly = agg['paypal_yearly']
    avg = rolling_avg(monthly_spend)

    print_preview(txns, agg)

    if dry_run:
        print("\n  Dry run complete. Re-run without --dry-run to write state.")
        return

    # Confirm before writing
    print("\nProceed with writing to state? [y/N] ", end='', flush=True)
    answer = input().strip().lower()
    if answer != 'y':
        print("Aborted.")
        sys.exit(0)

    print("\nWriting state files...")
    finance_section = render_finance_section(monthly_spend, avg, paypal_yearly, txns)
    txns_content = render_transactions_md(txns)

    from catchup_core.session_lock import SessionBusy, writer_fence  # noqa: PLC0415
    try:
        with writer_fence(STATE_DIR):  # both State Files change under one fence, so a capture never sees half an import
            update_finance_md(finance_section, dry_run=False)
            write_transactions_md(txns_content, dry_run=False)
    except SessionBusy as exc:
        print(f"\n⛔ REFUSED: {exc}; no State File was written")
        sys.exit(3)

    print("\n✓ Import complete.")
    print("  Next steps:")
    print("    python scripts/backup.py snapshot ← add transactions.md to GFS backup")


if __name__ == '__main__':
    main()
