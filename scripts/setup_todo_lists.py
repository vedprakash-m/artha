#!/usr/bin/env python3
"""
setup_todo_lists.py — Artha: Create domain-tagged Microsoft To Do lists
=======================================================================
Idempotent script that creates To Do lists for enabled domains
via Microsoft Graph API, then writes the returned list IDs to
<checkout>/config/artha_config.yaml.

Usage:
  python scripts/setup_todo_lists.py          # Create lists (idempotent)
  python scripts/setup_todo_lists.py --dry-run # Print what would be created

Prerequisites:
  - setup_msgraph_oauth.py completed (valid token at {ARTHA_DIR}/.tokens/msgraph-token.json)

Ref: T-1B.6.2, TS §7.2, UX §10.5
"""

from __future__ import annotations

import sys
from pathlib import Path
# Ensure we run inside the Artha venv. Ref: standardization.md §7.3
from _bootstrap import reexec_in_venv; reexec_in_venv()

import argparse
import json
import os
import time
import urllib.error
import urllib.request
from typing import Optional

# ---------------------------------------------------------------------------
# Constants
# ---------------------------------------------------------------------------

ARTHA_DIR   = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
CONFIG_FILE = os.path.join(ARTHA_DIR, "config", "artha_config.yaml")

GRAPH_TODO_BASE = "https://graph.microsoft.com/v1.0/me/todo/lists"

def _todo_lists(config_dir: str | None = None) -> dict[str, str]:
    from lib.config_loader import load_config
    from lib.private_overrides import private_override

    configured = private_override("todo_list_names", {}, config_dir)
    if isinstance(configured, dict) and configured and all(
        isinstance(key, str) and isinstance(name, str) and name.strip()
        for key, name in configured.items()
    ):
        return configured
    domains = load_config("user_profile", config_dir).get("domains", {})
    lists = {"general": "Artha · General"}
    if isinstance(domains, dict):
        lists.update({
            key: f"Artha · {key.replace('_', ' ').replace('-', ' ').title()}"
            for key, domain in domains.items()
            if isinstance(key, str) and isinstance(domain, dict) and domain.get("enabled") is True
        })
    return lists

# ---------------------------------------------------------------------------
# HTTP helper
# ---------------------------------------------------------------------------

def _graph_request(
    url: str,
    method: str = "GET",
    body: Optional[dict] = None,
    access_token: str = "",
) -> dict:
    """Make an authenticated Graph API request. Returns parsed JSON dict."""
    data    = json.dumps(body).encode() if body else None
    headers = {
        "Authorization": f"Bearer {access_token}",
        "Content-Type":  "application/json",
        "Accept":        "application/json",
    }
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    with urllib.request.urlopen(req, timeout=15) as resp:
        return json.load(resp)


def _get_existing_lists(access_token: str) -> dict[str, str]:
    """Return {displayName: listId} for all existing To Do lists."""
    result   = _graph_request(GRAPH_TODO_BASE, access_token=access_token)
    existing = {}
    for item in result.get("value", []):
        existing[item["displayName"]] = item["id"]
    return existing


def _create_list(display_name: str, access_token: str) -> str:
    """Create a To Do list and return its ID."""
    from lib.action_policy import provider_call_refusal
    root = Path(__file__).resolve().parent.parent
    refusal = provider_call_refusal(
        root, "todo_sync", operation="create_list",
        destination=f"microsoft.todo:list:{display_name}",
    )
    if refusal == "TODO_SYNC_HELD":
        raise PermissionError(refusal)
    if refusal:
        raise ValueError(refusal)
    result = _graph_request(
        GRAPH_TODO_BASE,
        method="POST",
        body={"displayName": display_name},
        access_token=access_token,
    )
    return result["id"]


# ---------------------------------------------------------------------------
# Config file helpers (simple YAML-ish writer — no pyyaml dependency)
# ---------------------------------------------------------------------------

def _read_config() -> str:
    """Read existing artha_config.yaml, return empty string if missing."""
    if not os.path.exists(CONFIG_FILE):
        return ""
    with open(CONFIG_FILE) as f:
        return f.read()


def _write_todo_lists_section(list_ids: dict[str, str]) -> None:
    """
    Write/replace the todo_lists: section in artha_config.yaml.
    Preserves all other content.
    """
    os.makedirs(os.path.dirname(CONFIG_FILE), exist_ok=True)

    new_section_lines = ["todo_lists:\n"]
    for key, list_id in list_ids.items():
        new_section_lines.append(f"  {key}: \"{list_id}\"\n")
    new_section = "".join(new_section_lines)

    existing = _read_config()
    if not existing:
        # Fresh file
        header = (
            "# artha_config.yaml — Runtime configuration generated by Artha setup scripts\n"
            "# Do not edit manually — use the appropriate setup script.\n"
            "# Ref: TS §1.3\n\n"
        )
        with open(CONFIG_FILE, "w") as f:
            f.write(header + new_section)
        return

    # Replace existing todo_lists: block or append
    import re
    # Match todo_lists: followed by any indented lines
    pattern = re.compile(r"^todo_lists:\n(?:  [^\n]*\n)*", re.MULTILINE)
    if pattern.search(existing):
        updated = pattern.sub(new_section, existing)
    else:
        updated = existing.rstrip("\n") + "\n\n" + new_section

    with open(CONFIG_FILE, "w") as f:
        f.write(updated)


def _load_todo_list_ids() -> dict[str, str]:
    """Read existing list IDs from artha_config.yaml. Returns {} if missing."""
    content = _read_config()
    if not content:
        return {}
    import re
    # Find the todo_lists: block
    m = re.search(r"^todo_lists:\n((?:  [^\n]*\n)*)", content, re.MULTILINE)
    if not m:
        return {}
    ids: dict[str, str] = {}
    for line in m.group(1).splitlines():
        parts = line.strip().split(":", 1)
        if len(parts) == 2:
            key = parts[0].strip()
            val = parts[1].strip().strip('"\'')
            if key and val:
                ids[key] = val
    return ids


def _write_todo_lists_to_profile(list_ids: dict[str, str]) -> None:
    """Write todo_lists into user_profile.yaml under integrations.microsoft_graph."""
    profile_path = os.path.join(ARTHA_DIR, "config", "user_profile.yaml")
    if not os.path.exists(profile_path):
        return  # profile not set up yet — skip silently
    try:
        import yaml  # noqa: PLC0415
    except ImportError:
        return  # pyyaml not available — skip
    with open(profile_path, encoding="utf-8") as f:
        data = yaml.safe_load(f) or {}
    integrations = data.setdefault("integrations", {})
    ms_graph = integrations.setdefault("microsoft_graph", {})
    ms_graph["todo_lists"] = dict(list_ids)
    with open(profile_path, "w", encoding="utf-8") as f:
        yaml.dump(data, f, default_flow_style=False, allow_unicode=True, sort_keys=False)


# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------

def main() -> None:
    parser = argparse.ArgumentParser(
        description="Create Artha domain task lists in Microsoft To Do (idempotent)."
    )
    parser.add_argument("--dry-run", action="store_true",
                        help="Print what would be created without calling API")
    args = parser.parse_args()
    todo_lists = _todo_lists()

    if args.dry_run:
        print("DRY RUN — would create the following To Do lists:")
        for key, name in todo_lists.items():
            print(f"  [{key}] {name}")
        print(f"\nConfig would be written to: {CONFIG_FILE}")
        return

    from lib.action_policy import provider_call_refusal
    root = Path(__file__).resolve().parent.parent
    refusal = provider_call_refusal(
        root, "todo_sync", operation="setup_lists", destination="microsoft.todo:lists",
    )
    if refusal:
        print(refusal, file=sys.stderr)
        sys.exit(3)

    # Load token
    scripts_dir = os.path.dirname(os.path.abspath(__file__))
    if scripts_dir not in sys.path:
        sys.path.insert(0, scripts_dir)

    try:
        from lib.credentials import CredentialStoreFull
        from setup_msgraph_oauth import ensure_valid_token
    except ImportError:
        print("ERROR: setup_msgraph_oauth.py not found in scripts/", file=sys.stderr)
        sys.exit(1)

    try:
        token_data   = ensure_valid_token()
        access_token = token_data["access_token"]
    except CredentialStoreFull as exc:
        print(exc.message, file=sys.stderr)
        sys.exit(1)
    except Exception as exc:
        print(f"ERROR: Could not get valid Graph token: {exc}", file=sys.stderr)
        print("Run: python scripts/setup_msgraph_oauth.py", file=sys.stderr)
        sys.exit(1)

    print("Fetching existing To Do lists...")
    try:
        existing = _get_existing_lists(access_token)
    except Exception as exc:
        print(f"ERROR: Could not fetch existing lists: {exc}", file=sys.stderr)
        sys.exit(1)

    print(f"  {len(existing)} existing list(s) found")

    list_ids: dict[str, str] = _load_todo_list_ids()  # pre-existing IDs from config
    created = 0
    skipped = 0

    for key, display_name in todo_lists.items():
        if display_name in existing:
            list_ids[key] = existing[display_name]
            print(f"  ✓ Already exists: '{display_name}'")
            skipped += 1
        else:
            print(f"  + Creating: '{display_name}'...", end=" ", flush=True)
            try:
                list_id     = _create_list(display_name, access_token)
                list_ids[key] = list_id
                print(f"✓ ({list_id[:12]}...)")
                created += 1
                time.sleep(0.3)  # gentle rate limiting
            except Exception as exc:
                print(f"✗ Failed: {exc}", file=sys.stderr)

    # Save to config file (legacy)
    _write_todo_lists_section(list_ids)
    print(f"\n✓ Done: {created} created, {skipped} already existed")
    print(f"  List IDs saved to: {CONFIG_FILE}")

    # Also write to user_profile.yaml (preferred location)
    _write_todo_lists_to_profile(list_ids)
    print(f"  List IDs also saved to: config/user_profile.yaml")

    # Print summary
    print("\nTo Do lists:")
    for key, name in todo_lists.items():
        list_id = list_ids.get(key, "MISSING")
        print(f"  [{key}] {name} → {list_id[:16]}...")


if __name__ == "__main__":
    main()
