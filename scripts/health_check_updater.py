#!/usr/bin/env python3
"""health_check_updater.py — Channel health section writer.

Extracted from lib/common.py (TD-10: domain logic in shared library).
Updates the channel_health fenced YAML block in state/health-check.md.

Called by:
- preflight.check_channel_health() → updates last_check + healthy
- channel_push._write_push_marker() → updates last_push + push_count_today

"""
from __future__ import annotations

import re
from datetime import datetime, timezone
from pathlib import Path

from lib.common import STATE_DIR


def update_channel_health_md(
    channel: str,
    healthy: bool,
    last_push: str | None = None,
    push_count_today: int | None = None,
) -> None:
    """Update the channel_health section in state/health-check.md.

    The section is a fenced YAML block under '## Channel Health (Structured)'.
    If the section doesn't exist it is appended. If the channel sub-entry
    doesn't exist it is added. Existing fields are updated in-place.
    """
    health_md = STATE_DIR / "health-check.md"
    if not health_md.exists():
        return

    now_iso = datetime.now(timezone.utc).isoformat()

    # Build the replacement channel block (indented 2 spaces under channel_health:)
    block_lines = [f"  {channel}:"]
    block_lines.append(f'    last_check: "{now_iso}"')
    block_lines.append(f"    healthy: {str(healthy).lower()}")
    if last_push is not None:
        block_lines.append(f'    last_push: "{last_push}"')
    if push_count_today is not None:
        block_lines.append(f"    push_count_today: {push_count_today}")
    new_ch_block = "\n".join(block_lines)

    from lib.state_writer import (
        StateWriteConflict,
        managed_write_args,
        read_versioned,
        write,
    )

    try:
        content, expected_token = read_versioned(health_md)
    except (OSError, StateWriteConflict):
        return
    if not content.startswith("---"):
        content = (
            "---\nschema_version: '1.0'\ndomain: health-check\n"
            f"last_updated: '{now_iso[:10]}'\n---\n" + content
        )
    else:
        from lib.state_frontmatter import (
            FrontmatterError,
            field_value,
            split_frontmatter,
            with_frontmatter_fields,
        )

        try:
            parts = split_frontmatter(content)
            if parts is None:
                return
            required = {}
            if field_value(parts.metadata, "domain") is None:
                required["domain"] = "health-check"
            if field_value(parts.metadata, "last_updated") is None:
                required["last_updated"] = f"'{now_iso[:10]}'"
            if field_value(parts.metadata, "schema_version") is None:
                required["schema_version"] = "'1.0'"
            content = with_frontmatter_fields(content, required)
        except FrontmatterError:
            return

    newline = "\r\n" if "\r\n" in content else "\n"

    # Look for the entire channel_health fenced YAML block
    section_re = re.compile(
        r"(## Channel Health \(Structured\)\r?\n```yaml\r?\nchannel_health:\r?\n)(.*?)(```)",
        re.DOTALL,
    )

    m = section_re.search(content)
    if m:
        inner = m.group(2)
        lines = inner.splitlines(keepends=True)
        start = next(
            (
                index
                for index, line in enumerate(lines)
                if line.rstrip("\r\n") == f"  {channel}:"
            ),
            None,
        )
        if start is not None:
            end = start + 1
            while end < len(lines):
                stripped = lines[end].rstrip("\r\n")
                if re.match(r"^  \S[^:]*:", stripped):
                    break
                end += 1
            block = [line.rstrip("\r\n") for line in lines[start:end]]
            replacements = {
                "last_check": f'"{now_iso}"',
                "healthy": str(healthy).lower(),
            }
            if last_push is not None:
                replacements["last_push"] = f'"{last_push}"'
            if push_count_today is not None:
                replacements["push_count_today"] = str(push_count_today)
            kept: list[str] = [f"  {channel}:"]
            updated: set[str] = set()
            for line in block[1:]:
                match = re.match(r"^    ([A-Za-z0-9_]+):(?:.*)$", line)
                if match and match.group(1) in replacements:
                    key = match.group(1)
                    kept.append(f"    {key}: {replacements[key]}")
                    updated.add(key)
                else:
                    kept.append(line)
            for key, value in replacements.items():
                if key not in updated:
                    kept.append(f"    {key}: {value}")
            lines[start:end] = [line + newline for line in kept]
            inner = "".join(lines)
        else:
            inner = inner + new_ch_block.replace("\n", newline) + newline
        new_content = (
            content[: m.start()] + m.group(1) + inner + m.group(3) + content[m.end() :]
        )
    else:
        # Append new section at end of file
        append_block = (
            f"{newline}## Channel Health (Structured){newline}"
            f"```yaml{newline}channel_health:{newline}"
            f"{new_ch_block.replace(chr(10), newline)}{newline}```{newline}"
        )
        new_content = content.rstrip("\r\n") + append_block

    try:
        result = write(
            health_md,
            new_content,
            domain="health-check",
            source="health_check_updater",
            expected_token=expected_token,
            pii_check=False,
            snapshot=health_md.resolve().is_relative_to(
                Path(__file__).resolve().parent.parent
            ),
            **managed_write_args("health_check_updater"),
        )
        if not result.success:
            return
    except (OSError, StateWriteConflict):
        return  # Callers see the machine-local refusal marker; no success-shaped fallback.
