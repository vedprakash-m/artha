#!/usr/bin/env python3
"""
dashboard_view.py — Script-backed /dashboard command renderer
=============================================================
Deterministic dashboard renderer. Reads encrypted state in memory and never
changes vault state. The LLM calls this script.

Usage:
  python scripts/dashboard_view.py
  python scripts/dashboard_view.py --format flash
  python scripts/dashboard_view.py --format standard   (default)
  python scripts/dashboard_view.py --format digest

Output: Markdown formatted dashboard ready for display.

Exit codes:
  0 — success
  1 — partial failure (vault unavailable, some domains skipped)
  2 — fatal error (state directory missing)

"""
from __future__ import annotations

import sys
from datetime import datetime, timezone
from pathlib import Path

sys.dont_write_bytecode = True
from lib.cli_base import StrictArgumentParser

_SCRIPTS_DIR = Path(__file__).resolve().parent
_ARTHA_DIR = _SCRIPTS_DIR.parent
_STATE_DIR = _ARTHA_DIR / "state"
_CONFIG_DIR = _ARTHA_DIR / "config"
_LOCK_FILE = _ARTHA_DIR / ".artha-decrypted"

# Domains to include in dashboard, in display order
_DASHBOARD_DOMAINS = [
    "immigration", "finance", "kids", "health", "calendar",
    "comms", "goals", "home", "employment", "travel",
    "digital", "learning", "social", "boundary", "decisions",
]

# DEBT-002: Derive from foundation.py single source of truth.
try:
    from foundation import get_sensitive_domains as _get_sensitive_domains
    _SENSITIVE_DOMAINS = _get_sensitive_domains()
except Exception:  # noqa: BLE001
    _SENSITIVE_DOMAINS = {
        "immigration", "finance", "insurance", "estate",
        "health", "audit", "vehicle", "contacts", "occasions",
        "transactions", "kids",
    }


def _read_state_file(domain: str) -> str | None:
    """Return missing-file text, or None when an existing file cannot be read."""
    path = _STATE_DIR / f"{domain}.md"
    if not path.exists():
        if domain in _SENSITIVE_DOMAINS and path.with_suffix(".md.age").exists():
            try:
                from foundation import get_age_vault
                return get_age_vault(state_dir=_STATE_DIR).read_passive(domain)
            except Exception:  # noqa: BLE001
                return None
        return f"_No state file found for {domain}._"
    try:
        return path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        return None


def _extract_frontmatter_value(content: str, key: str) -> str:
    """Extract a value from YAML frontmatter (key: value)."""
    for line in content.split("\n"):
        line = line.strip()
        if line.startswith(f"{key}:"):
            value = line[len(f"{key}:"):].strip().strip('"\'')
            return value
    return ""


def _format_flash(domain_data: dict[str, str | None]) -> str:
    """Flash format: just the life pulse summary (1-2 lines per domain)."""
    lines = ["# Artha Dashboard — Flash\n"]
    has_alerts = False
    unavailable = False
    for domain, content in domain_data.items():
        if content is None:
            unavailable = True
            lines.append(f"⬜ **{domain.title()}**: not available")
            continue
        status = _extract_frontmatter_value(content, "status") or "grey"
        if status in ("red", "yellow"):
            has_alerts = True
            icon = "🔴" if status == "red" else "🟡"
            lines.append(f"{icon} **{domain.title()}** — check full briefing")
    if not has_alerts:
        lines.append("No active alerts observed." if unavailable else "✅ All domains nominal. No active alerts.")
    lines.append(f"\n_Generated: {datetime.now(timezone.utc).strftime('%Y-%m-%d %H:%M UTC')}_")
    return "\n".join(lines)


def _format_standard(domain_data: dict[str, str | None]) -> str:
    """Standard format: dashboard.md content + per-domain last_updated."""
    # First show the dashboard state file if it exists
    dashboard_content = _read_state_file("dashboard")
    if dashboard_content is None:
        dashboard_content = "_dashboard: not available._"
    lines = [dashboard_content, "\n---\n", "## Domain Status\n"]
    for domain, content in domain_data.items():
        if content is None:
            lines.append(f"⬜ **{domain.title()}**: not available")
            continue
        status = _extract_frontmatter_value(content, "status") or "grey"
        last_updated = _extract_frontmatter_value(content, "last_updated") or "never"
        icon = {"green": "✅", "yellow": "🟡", "red": "🔴", "grey": "⬜"}.get(status, "⬜")
        lines.append(f"{icon} **{domain.title()}** · last updated: {last_updated}")
    lines.append(f"\n_Generated: {datetime.now(timezone.utc).strftime('%Y-%m-%d %H:%M UTC')}_")
    return "\n".join(lines)


def _format_digest(domain_data: dict[str, str | None]) -> str:
    """Digest format: full content of dashboard.md + all domain summaries."""
    dashboard_content = _read_state_file("dashboard")
    if dashboard_content is None:
        dashboard_content = "_dashboard: not available._"
    lines = [dashboard_content, "\n---\n"]
    for domain, content in domain_data.items():
        lines.append(f"\n### {domain.title()}\n")
        if content is None:
            lines.append("not available")
            continue
        # Extract first non-frontmatter section (up to 10 lines)
        in_frontmatter = False
        section_lines = []
        for line in content.split("\n"):
            if line.strip() == "---":
                in_frontmatter = not in_frontmatter
                continue
            if in_frontmatter:
                continue
            if section_lines or line.strip():
                section_lines.append(line)
            if len(section_lines) >= 10:
                section_lines.append("_...truncated for digest_")
                break
        lines.extend(section_lines)
    lines.append(f"\n_Generated: {datetime.now(timezone.utc).strftime('%Y-%m-%d %H:%M UTC')}_")
    return "\n".join(lines)


def main() -> int:
    parser = StrictArgumentParser(description="Artha Dashboard Viewer")
    parser.add_argument(
        "--format", choices=["flash", "standard", "digest"], default="standard",
        help="Output density (default: standard)"
    )
    args = parser.parse_args()

    if not _STATE_DIR.exists():
        print("ERROR: state/ directory not found. Is this an Artha directory?", file=sys.stderr)
        return 2

    domain_data = {}
    for domain in _DASHBOARD_DOMAINS:
        if (_STATE_DIR / f"{domain}.md").exists() or (_STATE_DIR / f"{domain}.md.age").exists():
            domain_data[domain] = _read_state_file(domain)
    if not domain_data:
        print("_No domain state files found. Run a catch-up first._")
        return 0
    if args.format == "flash":
        output = _format_flash(domain_data)
    elif args.format == "digest":
        output = _format_digest(domain_data)
    else:
        output = _format_standard(domain_data)
    print(output)
    dashboard = _STATE_DIR / "dashboard.md"
    return 1 if any(content is None for content in domain_data.values()) or (
        dashboard.exists() and _read_state_file("dashboard") is None
    ) else 0


if __name__ == "__main__":
    sys.exit(main())
