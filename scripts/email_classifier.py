#!/usr/bin/env python3
"""
scripts/email_classifier.py — Rule-based email marketing/importance classifier.

Tags each pipeline email record with:
    marketing: true | false
    category:  newsletter | promotional | auto-notification | transactional | personal | system

Philosophy
----------
- Whitelist-first: trusted domains and important subjects override marketing rules.
- Deterministic: no API calls, no ML models — just patterns and rules.
- Configurable: sender patterns and subjects can be added in artha_config.yaml
  under ``email_classifier`` without code changes.
- Additive: the original record is passed through unchanged; ``marketing`` and
  ``category`` fields are added/updated.

Expected to reduce context pressure for catch-up by 40–60% when >30% of
emails are marketing.

Usage
-----
    # Inline with pipeline output:
    python scripts/pipeline.py | python scripts/email_classifier.py

    # Process a saved JSONL file:
    python scripts/email_classifier.py --input ~/.artha-local/pipeline_output.jsonl

    # Print summary statistics only:
    python scripts/email_classifier.py --stats

Exit codes
----------
    0   Success.
    1   Fatal error.
    3   Refusal before an unapproved destination write.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import stat
import sys
from pathlib import Path

# ---------------------------------------------------------------------------
# Bootstrap
# ---------------------------------------------------------------------------
_SCRIPTS_DIR = Path(__file__).resolve().parent
_REPO_ROOT = _SCRIPTS_DIR.parent

try:
    from _bootstrap import reexec_in_venv  # type: ignore[import]
    reexec_in_venv()
except ImportError:
    pass

# ---------------------------------------------------------------------------
# Built-in classification tables
# ---------------------------------------------------------------------------

# Trusted senders — overrides ALL marketing classification.
# These domains send a mix of marketing + transactional; always keep.
_IMPORTANT_SENDER_DOMAINS: frozenset[str] = frozenset({
    # Government / immigration
    "uscis.gov", "egov.uscis.gov", "travel.state.gov", "irs.gov", "dol.gov",
    "consulate.gov", "immigration.gov",
    # Banks / financial
    "bankofamerica.com", "capitalone.com",
    "paypal.com", "stripe.com", "ach.nacha.org",
    # Insurance / healthcare
    "cigna.com", "aetna.com", "unitedhealthgroup.com",
    "bluecross.com",
    # Mental health / behavioral wellness (CONNECT §5.1)
    "betterhelp.com", "talkspace.com", "cerebral.com",
    "springhealth.com", "lyrahealth.com", "ginger.io",
    "headspace.com", "calm.com", "mdlive.com", "teladoc.com",
    # Caregiving / elder care (CONNECT §5.2)
    "medicare.gov", "caringbridge.org",
    # HR platforms (employer-agnostic SaaS tools)
    "workday.com", "adp.com", "paychex.com", "bamboohr.com",
    # Add your sender domains in artha_config.yaml under email_classifier.whitelist_domains.
    # Utilities / essential services
    "usps.com", "ups.com", "fedex.com",
})

# Subject patterns that force a record to be kept as transactional/important
_IMPORTANT_SUBJECT_PATTERNS: list[re.Pattern] = [
    re.compile(p, re.IGNORECASE)
    for p in [
        r"\b(order|shipment|delivery|invoice|receipt|statement|payment|refund)\b",
        r"\b(account (alert|notice|update|statement))\b",
        r"\b(security|unauthorized|verification|OTP|2FA|one.time.password)\b",
        r"\b(case (update|status|notice|number|receipt))\b",
        r"\b(visa|i-485|i-130|i-140|i-131|EB-\d|priority date|noa)\b",
        r"\b(tax|w-2|1099|form (1040|1120|1065))\b",
        r"\b(appointment|schedule|confirm|reminder)\b",
        r"\b(urgent|action required|response needed)\b",
        r"\b(contract|offer letter|background check|onboarding)\b",
    ]
]

# Marketing sender domain patterns (partial match against sender domain)
_MARKETING_SENDER_PATTERNS: list[re.Pattern] = [
    re.compile(p, re.IGNORECASE)
    for p in [
        r"@.*\.(substack\.com|beehiiv\.com|convertkit\.com|mailchimp\.com|sendgrid\.net)",
        r"@.*\.(klaviyo\.com|hubspot\.com|marketo\.com|salesforce\.com|pardot\.com)",
        r"@(noreply|no-reply|donotreply|news|newsletter|promotions|marketing|info)\.",
        r"@.*\.(bulk-mailer|mailer|blast|campaign|email-marketing)\.",
        r"@e\.(amazon|bestbuy|target|walmart|costco)\.",
        r"@.*promo\.",
        r"@.*newsletter\.",
    ]
]

# Marketing subject patterns
_MARKETING_SUBJECT_PATTERNS: list[re.Pattern] = [
    re.compile(p, re.IGNORECASE)
    for p in [
        r"\b(unsubscribe|opt.out)\b",
        r"\b(\d{1,3}%\s+off|save \$\d+|free shipping|limited time)\b",
        r"\b(flash sale|ends tonight|ends today|sale ends|last chance)\b",
        r"\b(weekly (digest|roundup|newsletter|update))\b",
        r"\b(daily (digest|briefing|newsletter))\b",
        r"(Newsletter|Digest|Roundup)\s*#?\d*$",
        r"\b(new episode|new post|new video|new release|new issue)\b",
        r"\[?(newsletter|digest|weekly|daily)\]?",
    ]
]

# Headers that indicate marketing/bulk email
_MARKETING_HEADERS: frozenset[str] = frozenset({
    "list-unsubscribe",
    "list-id",
    "x-mailchimp",
    "x-campaign",
    "x-bulk",
    "precedence: bulk",
    "precedence: list",
})

# Auto-notification patterns (not marketing, but low-priority)
_AUTO_NOTIFICATION_PATTERNS: list[re.Pattern] = [
    re.compile(p, re.IGNORECASE)
    for p in [
        r"\b(GitHub|GitLab|Jira|Confluence|Slack)\b",
        r"\bnew (comment|mention|review|pull request|issue|commit)\b",
        r"\b(build (passed|failed|succeeded)|CI/CD|pipeline (passed|failed))\b",
        r"\b(calendar (invite|reminder)|meeting (request|reminder))\b",
    ]
]


# ---------------------------------------------------------------------------
# Classifier core
# ---------------------------------------------------------------------------

def _extract_sender_domain(sender: str) -> str:
    """Extract the domain from a sender string like 'Name <sender@example.com>'."""
    m = re.search(r"@([\w.\-]+)", sender)
    return m.group(1).lower() if m else sender.lower()


def classify_email(record: dict, custom_whitelist: list[str] | None = None) -> dict:
    """Classify a single email record in-place and return it.

    Adds/updates:
        marketing: bool
        marketing_category: str | None  — only set when marketing=True

    The original record is mutated and returned.
    """
    sender = record.get("sender", record.get("from", record.get("from_email", "")))
    subject = record.get("subject", record.get("title", ""))
    headers = record.get("headers", {})
    if isinstance(headers, str):
        headers = {}  # can't parse raw header string safely

    sender_domain = _extract_sender_domain(sender)

    # --- 1. Whitelist check (highest priority) ---
    if sender_domain in _IMPORTANT_SENDER_DOMAINS:
        record["marketing"] = False
        record.pop("marketing_category", None)
        return record

    if custom_whitelist:
        for domain in custom_whitelist:
            if domain.lower() in sender_domain:
                record["marketing"] = False
                record.pop("marketing_category", None)
                return record

    # --- 2. Important subject override ---
    for pat in _IMPORTANT_SUBJECT_PATTERNS:
        if pat.search(subject):
            record["marketing"] = False
            record.pop("marketing_category", None)
            return record

    # --- 3. Auto-notification (not marketing but not transactional) ---
    for pat in _AUTO_NOTIFICATION_PATTERNS:
        if pat.search(subject) or pat.search(sender):
            record["marketing"] = False
            record["marketing_category"] = "auto-notification"
            return record

    # --- 4. Marketing sender domain patterns ---
    for pat in _MARKETING_SENDER_PATTERNS:
        if pat.search(sender):
            record["marketing"] = True
            record["marketing_category"] = "newsletter"
            return record

    # --- 5. Marketing header presence ---
    header_str = json.dumps(headers).lower() if isinstance(headers, dict) else ""
    for h in _MARKETING_HEADERS:
        if h in header_str:
            record["marketing"] = True
            record["marketing_category"] = "newsletter"
            return record

    # --- 6. Marketing subject patterns ---
    for pat in _MARKETING_SUBJECT_PATTERNS:
        if pat.search(subject):
            record["marketing"] = True
            record["marketing_category"] = "promotional"
            return record

    # --- 7. Default: not marketing ---
    record["marketing"] = False
    record.pop("marketing_category", None)
    return record


def _load_custom_whitelist() -> list[str]:
    """Load custom whitelist from artha_config.yaml if present."""
    from lib.private_overrides import private_override
    private = private_override("email_sender_domains", [])
    private = private if isinstance(private, list) else []
    try:
        from lib.config_loader import load_config  # noqa: PLC0415
        cfg = load_config("artha_config")
        public = cfg.get("email_classifier", {}).get("whitelist_domains", [])
        return private + (public if isinstance(public, list) else [])
    except Exception:
        return private


def classify_records(records: list[dict]) -> list[dict]:
    """Classify a batch of pipeline records. Non-email records pass through."""
    whitelist = _load_custom_whitelist()
    for rec in records:
        rtype = rec.get("type", rec.get("record_type", ""))
        source = rec.get("source", rec.get("source_tag", ""))
        # Only classify email-type records
        if rtype in ("email", "message") or "email" in source or "mail" in source:
            classify_email(rec, custom_whitelist=whitelist)
    return records


# ---------------------------------------------------------------------------
# Stats
# ---------------------------------------------------------------------------

def print_stats(records: list[dict]) -> None:
    total = len(records)
    emails = [r for r in records if r.get("type", "") in ("email", "message") or "email" in r.get("source", "")]
    marketing = [r for r in emails if r.get("marketing")]
    non_marketing = [r for r in emails if not r.get("marketing")]
    categories: dict[str, int] = {}
    for r in marketing:
        cat = r.get("marketing_category", "unknown")
        categories[cat] = categories.get(cat, 0) + 1

    print(f"\n[email_classifier] Stats:")
    print(f"  Total records:   {total}")
    print(f"  Email records:   {len(emails)}")
    print(f"  Marketing:       {len(marketing)} ({100*len(marketing)//max(len(emails),1)}%)")
    print(f"  Non-marketing:   {len(non_marketing)}")
    if categories:
        print("  Marketing breakdown:")
        for cat, count in sorted(categories.items(), key=lambda x: -x[1]):
            print(f"    {cat}: {count}")


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------

def _destination_file_safe(path: Path) -> bool:
    path = path.absolute()
    for candidate in (path, *path.parents):
        try:
            info = candidate.lstat()
        except FileNotFoundError:
            continue
        except OSError:
            return False
        if (
            stat.S_ISLNK(info.st_mode)
            or getattr(info, "st_file_attributes", 0) & 0x400
            or (candidate == path and (
                not stat.S_ISREG(info.st_mode) or info.st_nlink > 1
            ))
        ):
            return False
    return True


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(
        prog="email_classifier.py",
        description="Tag pipeline email records as marketing=true/false",
    )
    p.add_argument("--input", "-i", metavar="JSONL", help="Input JSONL file (default: stdin)")
    p.add_argument("--output", "-o", metavar="JSONL", help="Output JSONL file (default: stdout)")
    p.add_argument("--stats", action="store_true", help="Print classification stats to stderr")
    p.add_argument("--stats-only", action="store_true", help="Print stats only, no output")
    p.add_argument("--verbose", "-v", action="store_true")
    args = p.parse_args(argv)

    # Read input
    records: list[dict] = []
    raw_lines: list[str] = []
    input_path: Path | None = None
    evidence = None
    if args.input:
        from lib.local_paths import (
            pipeline_snapshot_meta_path,
            pipeline_snapshot_was_refused,
            read_pipeline_snapshot_evidence,
        )
        input_path = Path(args.input)
        if not pipeline_snapshot_meta_path(input_path).exists():
            print(
                f"[email_classifier] REFUSED: missing pipeline descriptor "
                f"for {input_path}",
                file=sys.stderr,
            )
            return 3
        evidence = read_pipeline_snapshot_evidence(input_path)
        if evidence is None or pipeline_snapshot_was_refused(input_path):
            print(
                f"[email_classifier] REFUSED: invalid pipeline snapshot {input_path}",
                file=sys.stderr,
            )
            return 3 if args.output else 1
        records = list(evidence.records)
        raw_lines = [
            json.dumps(record, ensure_ascii=False, default=str)
            for record in records
        ]
    else:
        print(
            "[email_classifier] REFUSED: unchecked stdin is not a verified "
            "Pipeline descriptor",
            file=sys.stderr,
        )
        return 3

    # Classify
    classify_records(records)

    if args.stats or args.stats_only:
        print_stats(records)

    if args.stats_only:
        return 0

    rendered = "".join(
        (
            json.dumps(rec, ensure_ascii=False, default=str)
            if rec
            else raw
        ) + "\n"
        for rec, raw in zip(records, raw_lines)
    )
    if args.output:
        from lib.state_writer import write_atomic
        from lib.local_paths import (
            classified_output_path,
            pipeline_snapshot_coverage_matches,
        )
        try:
            if not _destination_file_safe(Path(args.output)):
                print("[email_classifier] REFUSED: unapproved classifier destination", file=sys.stderr)
                return 3
            output_path = Path(args.output).resolve()
            approved = classified_output_path()
        except (OSError, RuntimeError, ValueError):
            print("[email_classifier] REFUSED: unapproved classifier destination", file=sys.stderr)
            return 3
        protected = {input_path.resolve()}
        from lib.local_paths import pipeline_snapshot_meta_path
        protected.add(pipeline_snapshot_meta_path(input_path).resolve())
        if output_path in protected:
            print("[email_classifier] REFUSED: output aliases snapshot input", file=sys.stderr)
            return 3
        if output_path != approved:
            print("[email_classifier] REFUSED: unapproved classifier destination", file=sys.stderr)
            return 3
        from lib.connector_coverage import CoverageStore
        store = CoverageStore()
        protected.update({
            store.path.resolve(), store.run_record_path().resolve(),
            store.expected_run_record_path().resolve(), store.pending_run_record_path().resolve(),
        })
        try:
            aliases = output_path.exists() and any(
                path.exists() and os.path.samefile(output_path, path) for path in protected
            )
        except OSError:
            aliases = True
        if output_path in protected or aliases:
            print("[email_classifier] REFUSED: unapproved classifier destination", file=sys.stderr)
            return 3
        from lib.connector_coverage import (
            _coverage_publication_fence,
        )
        from catchup_core.session_lock import SessionBusy
        publication_text = rendered.replace("\n", os.linesep)
        intended_body = publication_text.encode("utf-8")
        intervals = evidence.metadata.get("destination_receipts", {}).get(
            "snapshot", {}
        ).get("intervals")
        destination_body = None
        try:
            with _coverage_publication_fence(store.path):
                try:
                    if (
                        store.require_consistent_run() != evidence.metadata.get("run_id")
                        or store.current_run_attempt() != evidence.metadata.get("attempt")
                        or hashlib.sha256(evidence.body).hexdigest() != evidence.metadata.get("sha256")
                        or not pipeline_snapshot_coverage_matches(
                            evidence.metadata, store.load().get("connectors", {})
                        )
                    ):
                        raise OSError("pipeline snapshot binding became stale")
                except (OSError, TypeError, ValueError, AttributeError) as exc:
                    print(f"[email_classifier] REFUSED: {exc}", file=sys.stderr)
                    return 3
                if not _destination_file_safe(output_path):
                    print("[email_classifier] REFUSED: unapproved classifier destination", file=sys.stderr)
                    return 3
                result = write_atomic(output_path, publication_text, durable=True)
                if getattr(result, "uncertain", False):
                    print("[email_classifier] REFUSED: output publication outcome is uncertain", file=sys.stderr)
                    return 3
                if not result.success:
                    print("[email_classifier] REFUSED: output publication failed", file=sys.stderr)
                    return 3
                try:
                    destination_body = output_path.read_bytes()
                except OSError:
                    print("[email_classifier] REFUSED: output publication cannot be verified", file=sys.stderr)
                    return 3
                if destination_body != intended_body:
                    print(
                        "[email_classifier] REFUSED: output publication changed during readback",
                        file=sys.stderr,
                    )
                    return 3
                if intervals:
                    try:
                        store.record_destination_receipt(
                            "email_classifier",
                            evidence.metadata,
                            snapshot_body=evidence.body,
                            destination_body=destination_body,
                            destination_path=output_path,
                        )
                    except (OSError, ValueError, json.JSONDecodeError) as exc:
                        print(
                            f"[email_classifier] destination receipt failed: {exc}",
                            file=sys.stderr,
                        )
                        return 3
        except SessionBusy as exc:
            print(f"[email_classifier] REFUSED: {exc}", file=sys.stderr)
            return 3
    else:
        print(rendered, file=sys.stdout, end="")
    return 0


if __name__ == "__main__":
    sys.exit(main())
