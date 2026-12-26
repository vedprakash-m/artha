"""scripts/work/discovery.py — Work OS people lookup, docs, sources, graph.

Extracted from work_reader.py (TD-2 decomposition, Phase 3).
Contains: cmd_people, cmd_docs, cmd_sources, cmd_sources_add,
cmd_graph, cmd_incidents, cmd_repos.

"""
from __future__ import annotations

import re
from datetime import datetime, date, timezone
from pathlib import Path
from typing import Optional

from lib.private_overrides import private_override

_SCRIPTS_DIR = Path(__file__).resolve().parent.parent
_REPO_ROOT = _SCRIPTS_DIR.parent
_WORK_STATE_DIR = _REPO_ROOT / "state" / "work"

_DEFAULT_STALENESS_HOURS = 18
_BORDER = "━" * 42

from work.helpers import (  # noqa: E402
    _parse_dt, _age_str, _age_hours,
    _read_frontmatter, _read_body, _extract_section, _freshness_footer,
)
from work.health import _seniority_tier  # noqa: E402
from lib import work_publication  # noqa: E402

_TRAJ_ICON: dict[str, str] = {
    "warming": "↑", "stable": "→", "cooling": "↓", "stale": "◌",
}
_TIER_NAMES: dict[int, str] = {
    5: "Executive", 4: "VP", 3: "Director", 2: "Manager", 1: "Individual Contributor", 0: "Unknown",
}


def cmd_people(query: str) -> str:
    """Person lookup from collaboration graph (§11)."""
    if not query:
        return "Usage: /work people <name>. Provide a person's name to look up."

    people_body = _read_body(_WORK_STATE_DIR / "work-people.md")
    summary = _read_frontmatter(_WORK_STATE_DIR / "work-summary.md")
    degraded = summary.get("degraded_providers") or []
    available = summary.get("providers_used")
    unavailable = [value for value in ("WorkIQ", "Graph") if isinstance(available, list)
                   and value.lower() not in [str(p).lower() for p in available]
                   or any(str(p).lower().startswith(value.lower()) for p in degraded)]
    provider_note = ""
    if "WorkIQ" in unavailable:
        provider_note = "WorkIQ provider unavailable"
    if "Graph" in unavailable:
        provider_note += ("; Graph unavailable" if provider_note else "Graph provider unavailable")

    query_lower = query.lower()
    lines = []
    lines.append(_BORDER)
    lines.append(f"WORK PEOPLE: {query}")
    lines.append(_BORDER)

    if not people_body:
        lines.append("No people data available.")
        if provider_note:
            lines.append(f"{provider_note}; the current refresh does not build people from Outlook or ADO.")
        else:
            lines.append("The current refresh does not build people from Outlook or ADO; use Work bootstrap import for the collaboration graph.")
        return "\n".join(lines)

    found = False
    in_section = False
    section_lines = []
    for line in people_body.split("\n"):
        if line.startswith("## ") or line.startswith("### "):
            if in_section and section_lines:
                lines.extend(section_lines)
                found = True
                section_lines = []
            in_section = query_lower in line.lower()
            if in_section:
                section_lines = [line]
        elif in_section:
            section_lines.append(line)
            if len(section_lines) > 15:
                break
    if in_section and section_lines:
        lines.extend(section_lines)
        found = True

    if not found:
        matching = [l for l in people_body.split("\n")
                    if query_lower in l.lower() and l.strip()]
        if matching:
            lines.append(f"Search results for '{query}':")
            for l in matching[:10]:
                lines.append(f"  {l}")
        else:
            lines.append(f"No match for '{query}' in work-people.")
            lines.append("This person may not be in the collaboration graph yet.")
            if provider_note:
                lines.append(f"{provider_note}; the current refresh does not build people from Outlook or ADO.")
            else:
                lines.append("The current refresh does not build people from Outlook or ADO; use Work bootstrap import for the collaboration graph.")
            lines.append("")
            if "WorkIQ" not in unavailable:
                lines.append(f"💡 Ask me directly: \"Who is {query}?\" — I can search M365 via WorkIQ")

    lines.append(_freshness_footer(["work-people"]))
    return "\n".join(lines)


def cmd_notes(meeting_id: str = "") -> str:
    """Post-meeting captures, weekly summaries, and document activity (§7.4)."""
    notes_body = _read_body(_WORK_STATE_DIR / "work-notes.md")

    lines = []
    lines.append(_BORDER)
    lines.append("WORK NOTES" + (f": {meeting_id}" if meeting_id else ""))
    lines.append(_BORDER)

    if not notes_body:
        lines.append("No notes data available — run /work refresh to populate.")
        lines.append("")
        lines.append("💡 Ask me directly about meeting notes — I can search M365 via WorkIQ")
        return "\n".join(lines)

    if meeting_id:
        # Search for specific meeting in notes
        mid_lower = meeting_id.lower()
        found_sections: list[str] = []
        in_match = False
        section_buf: list[str] = []

        for line in notes_body.split("\n"):
            if line.startswith("## ") or line.startswith("### "):
                if in_match and section_buf:
                    found_sections.extend(section_buf)
                in_match = mid_lower in line.lower()
                section_buf = [line] if in_match else []
            elif in_match:
                section_buf.append(line)
                if len(section_buf) > 30:
                    break

        if in_match and section_buf:
            found_sections.extend(section_buf)

        if found_sections:
            lines.extend(found_sections[:40])
        else:
            lines.append(f"No notes found matching '{meeting_id}'.")
            lines.append("")
            lines.append(f"💡 Ask me: \"What was discussed in {meeting_id}?\" — I'll search via WorkIQ")
    else:
        # Show recent captures and summaries (latest first, capped)
        sections = _extract_section(notes_body, "Post-Meeting Captures")
        if sections.strip() and "Populated by" not in sections[:80]:
            lines.append("## Recent Captures")
            lines.extend(sections.split("\n")[:20])
            lines.append("")

        weekly = _extract_section(notes_body, "Weekly Summaries")
        if weekly.strip():
            lines.append("## Weekly Summaries (latest)")
            # Show first 2 weekly summaries
            count = 0
            for wline in weekly.split("\n"):
                lines.append(wline)
                if wline.startswith("### "):
                    count += 1
                    if count >= 3:
                        lines.append("  _(use `/work notes <week>` for more)_")
                        break

    lines.append(_freshness_footer(["work-notes"]))
    return "\n".join(lines)


def cmd_docs() -> str:
    """Recent work artifacts (§5.2)."""
    notes_body = _read_body(_WORK_STATE_DIR / "work-notes.md")

    lines = []
    lines.append(_BORDER)
    lines.append("WORK DOCS")
    lines.append(_BORDER)

    if not notes_body:
        lines.append("No work artifacts captured yet.")
        lines.append("Use /work notes after meetings to capture decisions and artifacts.")
    else:
        artifacts_section = _extract_section(notes_body, "Recent Artifacts")
        meetings_section = _extract_section(notes_body, "Meeting Notes")

        if artifacts_section:
            lines.append("Recently active artifacts:")
            for l in artifacts_section.split("\n")[:6]:
                if l.strip():
                    lines.append(f"  {l}")
        if meetings_section:
            lines.append("")
            lines.append("Recent meeting notes:")
            for l in meetings_section.split("\n")[:6]:
                if l.strip():
                    lines.append(f"  {l}")
        if not artifacts_section and not meetings_section:
            for l in notes_body.split("\n")[1:8]:
                if l.strip():
                    lines.append(f"  {l}")

    lines.append(_freshness_footer(["work-notes"]))
    return "\n".join(lines)


def cmd_sources(query: str = "") -> str:
    """Data source registry lookup (§7.7)."""
    sources_body = _read_body(_WORK_STATE_DIR / "work-sources.md")

    lines = []
    lines.append(_BORDER)
    lines.append("WORK SOURCES")
    lines.append(_BORDER)

    if not sources_body or len(sources_body.strip()) < 20:
        lines.append("No sources registered yet.")
        lines.append("Register a source: /work sources add <url> [what it answers]")
        lines.append(_freshness_footer(["work-sources"]))
        return "\n".join(lines)

    query_lower = query.lower()

    entries = []
    current: dict[str, str] = {}
    for line in sources_body.split("\n"):
        if line.startswith("### ") or line.startswith("## Source:"):
            if current:
                entries.append(current)
            current = {"title": line.strip("# ").strip()}
        elif ": " in line and current:
            k, _, v = line.partition(": ")
            current[k.strip("- ").strip().lower()] = v.strip()
    if current and current.get("title"):
        entries.append(current)

    if not entries:
        for line in sources_body.split("\n"):
            if line.strip().startswith("- ") and ("http" in line or "url" in line.lower()):
                entries.append({"title": line.strip("- ").strip(), "url": line.strip()})

    if query_lower:
        entries = [
            e for e in entries
            if query_lower in (e.get("title", "") + e.get("what_it_answers", "") + " ".join(e.values())).lower()
        ]

    count = len(entries)
    lines.append(f"{count} source{'s' if count != 1 else ''} registered" + (f" for '{query}'" if query else ""))
    lines.append("")

    if not entries:
        lines.append(f"No sources match '{query}'. Try a different search term.")
    else:
        for entry in entries[:10]:
            title = entry.get("title", "—")
            url = entry.get("url", entry.get("source", ""))
            answers = entry.get("what_it_answers", entry.get("what it answers", ""))
            shared = entry.get("shared_by", entry.get("shared by", ""))
            referenced = entry.get("last_referenced", "")

            lines.append(f"{title}")
            if answers:
                lines.append(f"  Answers: {answers}")
            if url:
                lines.append(f"  URL: {url}")
            if shared:
                lines.append(f"  Shared by: {shared}" + (f" | Last ref: {referenced}" if referenced else ""))
            lines.append("")

    lines.append(_freshness_footer(["work-sources"]))
    return "\n".join(lines)


@work_publication.in_session
def cmd_sources_add(url: str, context: str = "") -> str:
    """Register a new data source in work-sources.md (§7.7)."""
    if not url or not url.strip():
        return "Usage: /work sources add <url> [what it answers]\nURL must not be empty."

    url = url.strip()
    context = context.strip()
    sources_path = _WORK_STATE_DIR / "work-sources.md"
    today = date.today().isoformat()

    title = url.split("//")[-1].split("/")[0]
    notes = context if context else "—"
    new_row = f"| {today} | {title} | {url} | | {notes} |"

    def prepare(existing: str | None) -> str:
        if existing is None:
            text = (
                "---\n"
                f"schema_version: \"1.0\"\n"
                f"domain: work-sources\n"
                f"last_updated: \"{datetime.now(timezone.utc).isoformat()}\"\n"
                "work_os: true\n"
                "---\n\n"
                "# Work Sources — Data & Document Registry\n\n"
                "## Manually Registered Sources\n\n"
                "| Date | Title | URL | Tags | Notes |\n"
                "|------|-------|-----|------|-------|\n"
            )
        else:
            text = existing

        table_header = "| Date | Title | URL | Tags | Notes |"
        if table_header in text:
            sep_marker = "|------|-------|-----|------|-------|"
            if sep_marker in text:
                insert_pos = text.index(sep_marker) + len(sep_marker)
                text = text[:insert_pos] + "\n" + new_row + text[insert_pos:]
            else:
                insert_pos = text.index(table_header) + len(table_header)
                text = text[:insert_pos] + "\n|------|-------|-----|------|-------|\n" + new_row + text[insert_pos:]
        else:
            text = text.rstrip() + (
                "\n\n## Manually Registered Sources\n\n"
                "| Date | Title | URL | Tags | Notes |\n"
                "|------|-------|-----|------|-------|\n"
                f"{new_row}\n"
            )
        return text

    def legacy() -> None:
        existing = sources_path.read_text(encoding="utf-8") if sources_path.exists() else None
        updated = prepare(existing)
        sources_path.parent.mkdir(parents=True, exist_ok=True)
        tmp_path = sources_path.with_suffix(".tmp")
        tmp_path.write_text(updated, encoding="utf-8")
        tmp_path.replace(sources_path)

    try:
        with work_publication.batch():
            work_publication.update_text(sources_path, prepare, legacy=legacy)
    except work_publication.WorkPublicationBlocked:
        return "Held: source was not published because Work publication is unavailable."
    except OSError as exc:
        return f"Error: could not write to work-sources.md — {exc}"

    lines = []
    lines.append(_BORDER)
    lines.append("SOURCE REGISTERED")
    lines.append(_BORDER)
    lines.append(f"URL:     {url}")
    if context:
        lines.append(f"Context: {context}")
    lines.append(f"Date:    {today}")
    lines.append("")
    lines.append("Run `/work sources` to view the full registry.")
    lines.append(_freshness_footer(["work-sources"]))
    return "\n".join(lines)


def cmd_graph() -> str:
    """Stakeholder relationship graph visualization (Phase 5 §7, §8.6)."""
    people_body = _read_body(_WORK_STATE_DIR / "work-people.md")

    lines: list[str] = [_BORDER, "STAKEHOLDER GRAPH", _BORDER]
    lines.append("(Source: work-people.md — update via /work refresh)")
    lines.append("")

    sections = re.split(r"(?m)^### ", people_body)
    entries: list[dict] = []
    for sec in sections:
        if not sec.strip():
            continue
        header = sec.split("\n")[0].strip()
        body = "\n".join(sec.split("\n")[1:])

        tier_m = re.search(r"tier[:\s]+([a-zA-Z_\s]+)", body, re.IGNORECASE)
        src = tier_m.group(1) if tier_m else body[:200]
        rank, tier_label = _seniority_tier(src)

        traj_m = re.search(r"trajectory[:\s]+([a-zA-Z]+)", body, re.IGNORECASE)
        trajectory = traj_m.group(1).lower() if traj_m else "stable"

        last_m = re.search(r"last_interaction[:\s]+(\S+)", body, re.IGNORECASE)
        last_interaction = last_m.group(1) if last_m else ""

        vis_count = len(re.findall(r"\[V\]|visibility", body, re.IGNORECASE))

        entries.append({
            "name": header,
            "tier_label": tier_label,
            "rank": rank,
            "trajectory": trajectory,
            "last_interaction": last_interaction,
            "visibility_count": vis_count,
        })

    if not entries:
        lines.append("  No stakeholder data found in work-people.md.")
        lines.append("  Run /work bootstrap or /work refresh to populate.")
        lines.append(_freshness_footer(["work-people"]))
        return "\n".join(lines)

    tier_groups: dict[int, list[dict]] = {}
    for e in entries:
        tier_groups.setdefault(e["rank"], []).append(e)

    tier_names = private_override("work_stakeholder_tier_labels", {}) or {}
    for rank in sorted(tier_groups.keys(), reverse=True):
        group = tier_groups[rank]
        label = tier_names.get(str(rank)) or tier_names.get(rank) or _TIER_NAMES.get(rank, "Unknown")
        lines.append(f"Tier: {label} ({len(group)})")
        for e in sorted(group, key=lambda x: x["name"]):
            icon = _TRAJ_ICON.get(e["trajectory"], "→")
            vis = f"  [V:{e['visibility_count']}]" if e["visibility_count"] else ""
            last = f" | last: {e['last_interaction']}" if e["last_interaction"] else ""
            lines.append(f"  {icon} {e['name'][:32]:<32} {e['trajectory']:<8}{last}{vis}")
        lines.append("")

    total = len(entries)
    warming = sum(1 for e in entries if e["trajectory"] == "warming")
    cooling = sum(1 for e in entries if e["trajectory"] in ("stale", "cooling"))
    vis_total = sum(e["visibility_count"] for e in entries)
    lines.append(
        f"Network: {total} stakeholders | {warming} warming | {cooling} cooling/stale"
        f" | {vis_total} visibility events"
    )
    lines.append(_freshness_footer(["work-people"]))

    # KB graph visualization (§7, Phase 3)
    try:
        work_publication.refuse_unmediated("KB graph visualization")
        import subprocess as _sp
        import sys as _sys
        _scripts_dir = Path(__file__).resolve().parent.parent
        _viz_result = _sp.run(
            [_sys.executable, str(_scripts_dir / "kg_visualize.py"), "--domain", "work"],
            capture_output=True, text=True, timeout=30,
        )
        if _viz_result.returncode == 0:
            _viz_line = _viz_result.stdout.strip().split("\n")[0] if _viz_result.stdout else ""
            lines.append("")
            lines.append(f"KB Graph: {_viz_line}" if _viz_line else "KB Graph: rendered")
    except work_publication.WorkPublicationBlocked:
        lines.append("")
        lines.append("KB Graph: held — journaled Work publication is unavailable")
    except Exception:
        # Non-blocking visualization never suppresses the textual graph.
        pass

    return "\n".join(lines)


def cmd_incidents() -> str:
    """Active incidents from the Work snapshot."""
    path = _WORK_STATE_DIR / "work-incidents.md"
    lines: list[str] = [_BORDER, "WORK INCIDENTS", _BORDER]

    messages = private_override("work_incident_discovery_messages", {}) or {}
    if not path.exists():
        lines.append(messages.get("unavailable", "  Not available — configure a Work provider for incident data."))
        if messages.get("configure"):
            lines.append(messages["configure"])
        lines.append("  Then run /work refresh to fetch incident data.")
        if messages.get("guide"):
            lines.append(messages["guide"])
        return "\n".join(lines)

    fm = _read_frontmatter(path)
    body = _read_body(path)
    last = _parse_dt(str(fm.get("last_updated", "")))
    stale = _age_hours(last) > _DEFAULT_STALENESS_HOURS

    if not body.strip():
        lines.append(messages.get("empty", "  No active incidents."))
    else:
        for ln in body.strip().split("\n")[:40]:
            lines.append(ln)

    if stale:
        lines.append(f"\n⚠ Incident data is stale ({_age_str(last)}) — run /work refresh")
    lines.append(_freshness_footer(["work-incidents"]))
    return "\n".join(lines)


def cmd_repos() -> str:
    """Code repository pulse from the Work snapshot."""
    path = _WORK_STATE_DIR / "work-repos.md"
    lines: list[str] = [_BORDER, "WORK REPOS", _BORDER]

    messages = private_override("work_repository_discovery_messages", {}) or {}
    if not path.exists():
        lines.append(messages.get("unavailable", "  Not available — configure a Work provider for repo pulse data."))
        if messages.get("configure"):
            lines.append(messages["configure"])
        lines.append("  Then run /work refresh to fetch repo pulse data.")
        if messages.get("guide"):
            lines.append(messages["guide"])
        return "\n".join(lines)

    fm = _read_frontmatter(path)
    body = _read_body(path)
    last = _parse_dt(str(fm.get("last_updated", "")))
    stale = _age_hours(last) > _DEFAULT_STALENESS_HOURS

    if not body.strip():
        lines.append(messages.get("empty", "  No repository data."))
    else:
        for ln in body.strip().split("\n")[:40]:
            lines.append(ln)

    if stale:
        lines.append(f"\n⚠ Repo data is stale ({_age_str(last)}) — run /work refresh")
    lines.append(_freshness_footer(["work-repos"]))
    return "\n".join(lines)


# ---------------------------------------------------------------------------
# Product Knowledge (FW-18)
# ---------------------------------------------------------------------------

_PRODUCTS_DIR = _WORK_STATE_DIR / "products"


def cmd_products(query: str = "") -> str:
    """Product knowledge index or deep file lookup (FW-18)."""
    lines: list[str] = []
    lines.append(_BORDER)
    lines.append("PRODUCT KNOWLEDGE")
    lines.append(_BORDER)

    index_path = _WORK_STATE_DIR / "work-products.md"

    # If a specific product is queried, look for its deep file
    if query and query.strip():
        slug = query.strip().lower().replace(" ", "-")
        deep_path = _PRODUCTS_DIR / f"{slug}.md"
        if not deep_path.exists():
            # Try fuzzy match on index
            if index_path.exists():
                body = _read_body(index_path)
                for line in body.split("\n"):
                    if line.startswith("- Slug: ") and query.lower() in line.lower():
                        slug = line.split(": ", 1)[1].strip()
                        deep_path = _PRODUCTS_DIR / f"{slug}.md"
                        break

        if deep_path.exists():
            fm = _read_frontmatter(deep_path)
            body = _read_body(deep_path)
            name = fm.get("product", slug)
            layer = fm.get("layer", "—")
            team = fm.get("team", "—")
            last = _parse_dt(str(fm.get("last_updated", "")))

            lines.append(f"### {name} — Deep Knowledge")
            lines.append(f"Layer: {layer} | Team: {team}")
            if last:
                lines.append(f"Last updated: {_age_str(last)}")
            lines.append("")

            # Show body (capped at 60 lines for readability)
            for ln in body.strip().split("\n")[:60]:
                lines.append(ln)

            if last and _age_hours(last) > 4320:  # 180 days
                lines.append(f"\n⚠ Product knowledge is stale ({_age_str(last)}) — consider updating")
            lines.append(_freshness_footer(["work-products"]))
            return "\n".join(lines)
        else:
            lines.append(f"No deep file found for '{query}'.")
            lines.append(f"Tried: products/{slug}.md")
            lines.append("\nAvailable products:")
            # Fall through to list mode

    # List mode: show index
    if not index_path.exists():
        lines.append("No product knowledge index yet.")
        lines.append("Create one: /work products add <product-name>")
        return "\n".join(lines)

    fm = _read_frontmatter(index_path)
    body = _read_body(index_path)
    count = fm.get("product_count", 0)
    last = _parse_dt(str(fm.get("last_updated", "")))

    lines.append(f"Products tracked: {count}")
    if last:
        lines.append(f"Last updated: {_age_str(last)}")
    lines.append("")

    # Build a summary table from index entries
    table_lines: list[str] = []
    table_lines.append("| Product | Layer | Team | Active Projects | Status |")
    table_lines.append("|---------|-------|------|-----------------|--------|")

    current_product: dict[str, str] = {}
    for line in body.split("\n"):
        if line.startswith("## ") and not line.startswith("## Product"):
            if current_product and current_product.get("name"):
                table_lines.append(
                    f"| {current_product.get('name', '—')} "
                    f"| {current_product.get('layer', '—')} "
                    f"| {current_product.get('team', '—')} "
                    f"| {current_product.get('active projects', '—')} "
                    f"| {current_product.get('status', '—')} |"
                )
            current_product = {"name": line.strip("# ").strip()}
        elif line.startswith("- ") and ": " in line and current_product:
            k, _, v = line[2:].partition(": ")
            current_product[k.strip().lower()] = v.strip()

    # Flush last product
    if current_product and current_product.get("name"):
        table_lines.append(
            f"| {current_product.get('name', '—')} "
            f"| {current_product.get('layer', '—')} "
            f"| {current_product.get('team', '—')} "
            f"| {current_product.get('active projects', '—')} "
            f"| {current_product.get('status', '—')} |"
        )

    if len(table_lines) > 2:  # More than just header + separator
        lines.extend(table_lines)
    else:
        lines.append("No products registered yet.")
        lines.append("Create one: /work products add <product-name>")

    lines.append(_freshness_footer(["work-products"]))
    return "\n".join(lines)


@work_publication.in_session
def cmd_products_add(name: str, layer: str = "", team: str = "") -> str:
    """Register a new product in the index and create a deep file stub (FW-18)."""
    if not name or not name.strip():
        return "Usage: /work products add <product-name>\nProduct name must not be empty."

    name = name.strip()
    slug = re.sub(r"[^a-z0-9]+", "-", name.lower()).strip("-")
    layer = layer.strip() if layer else "unknown"
    team = team.strip() if team else "—"
    today = datetime.now(timezone.utc).strftime("%Y-%m-%d")

    # Write deep file stub
    deep_dir = _PRODUCTS_DIR
    deep_path = deep_dir / f"{slug}.md"
    deep_dir_was_absent = not deep_dir.exists()

    if deep_path.exists():
        return f"Product '{name}' already exists at products/{slug}.md"

    index_path = _WORK_STATE_DIR / "work-products.md"
    entry = (
        f"\n## {name}\n"
        f"- Slug: {slug}\n"
        f"- Layer: {layer}\n"
        f"- Status: active\n"
        f"- Team: {team}\n"
        f"- Active Projects: —\n"
        f"- Deep File: products/{slug}.md\n"
        f"- Summary: —\n"
        f"- Last Updated: {today}\n"
    )

    def prepare_index(existing: str | None) -> str:
        if existing is None:
            text = (
                "---\nschema_version: \"1.0\"\ndomain: work-products\n"
                f"last_updated: \"{datetime.now(timezone.utc).isoformat()}\"\n"
                "work_os: true\ngenerated_by: work_domain_writers\n"
                "encrypted: false\nproduct_count: 0\nlayer_summary: {}\n"
                "---\n\n# Work Product Knowledge Index\n\n## Product Index\n\n"
            )
        else:
            text = existing
        text = text.rstrip() + "\n" + entry

        count_match = re.search(r"product_count:\s*(\d+)", text)
        if count_match:
            old_count = int(count_match.group(1))
            text = text[:count_match.start()] + f"product_count: {old_count + 1}" + text[count_match.end():]
        return text

    def legacy_index() -> None:
        existing = index_path.read_text(encoding="utf-8") if index_path.exists() else None
        updated = prepare_index(existing)
        index_path.parent.mkdir(parents=True, exist_ok=True)
        tmp = index_path.with_suffix(".tmp")
        tmp.write_text(updated, encoding="utf-8")
        tmp.replace(index_path)

    def remove_empty_deep_dir() -> None:
        if deep_dir_was_absent:
            try:
                deep_dir.rmdir()
            except OSError:
                pass

    try:
        with work_publication.batch():
            from work_domain_writers import write_product_deep  # type: ignore[import]
            write_product_deep(
                {"name": name, "slug": slug, "layer": layer, "team": team, "summary": ""},
                deep_dir,
            )
            work_publication.update_text(index_path, prepare_index, legacy=legacy_index)
    except work_publication.WorkPublicationBlocked:
        remove_empty_deep_dir()
        return "Held: product registration was not published because Work publication is unavailable."
    except Exception as exc:
        remove_empty_deep_dir()
        return f"Error registering product: {exc}"

    lines = [_BORDER, "PRODUCT REGISTERED", _BORDER]
    lines.append(f"Name:      {name}")
    lines.append(f"Slug:      {slug}")
    lines.append(f"Layer:     {layer}")
    lines.append(f"Team:      {team}")
    lines.append(f"Deep file: products/{slug}.md")
    lines.append("")
    lines.append(f"Edit deep file to add architecture, components, dependencies.")
    lines.append("Run `/work products` to view the full index.")
    return "\n".join(lines)
