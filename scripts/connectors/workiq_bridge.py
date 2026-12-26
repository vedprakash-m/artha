"""
scripts/connectors/workiq_bridge.py — WorkIQ multi-query connector.

Fetches M365 corporate data (calendar, email, Teams, people, documents)
via WorkIQ (npx @microsoft/workiq) using its own authentication.

Modes:
  calendar  — corporate calendar events (default: 7-day window)
  email     — inbox triage with priority + needs_response classification
  teams     — Teams DMs + channel messages needing action
  people    — person profile lookup with collaboration context
  documents — recently edited docs and shared Loop pages

Handler contract: implements fetch() and health_check() per connectors/base.py.

Auth: method=none — WorkIQ manages its own M365 enterprise auth via npx.

Cache: encrypted machine-local work/cache/workiq.json.age — tiered TTL per mode
  calendar:  4h    email: 1h    teams: 2h    people: 7d    documents: 4h

"""
from __future__ import annotations

import hashlib
import json
import os
import re
import subprocess
import sys
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, Iterator, List, Optional

from lib.connector_coverage import report_scope
from lib.private_overrides import private_override
from lib.workiq_release import WORKIQ_VERSION_PIN, find_npx as _find_npx
from lib.calendar_time import system_zone as _local_zone, workiq_calendar_time

# ---------------------------------------------------------------------------
# Constants
# ---------------------------------------------------------------------------
_SCRIPTS_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
_REPO_ROOT = os.path.dirname(_SCRIPTS_DIR)
_CACHE_IMPLEMENTATION = hashlib.sha256(Path(__file__).read_bytes()).hexdigest()

SUBPROCESS_TIMEOUT = 90   # seconds per WorkIQ query
TEAMS_AI_TOTAL_TIMEOUT = 300  # seconds across all channel queries
PARSE_RETRY_ONCE = True   # retry once with explicit format reminder if 0 items parsed

# Cache TTLs per mode (seconds)
_CACHE_TTL: dict[str, int] = {
    "calendar":  4 * 3600,    # 4 hours
    "email":     1 * 3600,    # 1 hour
    "teams":     2 * 3600,    # 2 hours
    "teams_ai":  6 * 3600,    # 6 hours — AI channel scan, less volatile
    "people":    7 * 86400,   # 7 days
    "documents": 4 * 3600,    # 4 hours
}

# Target channels for teams_ai mode — queried individually for best WorkIQ results.
# Empty by default; set private_overrides.teams_ai_channels in user_profile.yaml.
_TEAMS_AI_CHANNELS: list[str] = list(private_override("teams_ai_channels", []) or [])

# Query templates — NO user-specific data embedded here.
# All user context comes from user_profile.yaml or runtime parameters.
_QUERIES: dict[str, str] = {
    "calendar": (
        "List all my calendar events from {start_date} through {end_date}. "
        "Format each event as one line: "
        "DATE | START_TIME | END_TIME | TITLE | ORGANIZER | LOCATION | TEAMS(yes/no)"
    ),
    "email": (
        "List emails in my inbox from the last {lookback} hours that need a response from me. "
        "Format as one line per email: SENDER | SUBJECT | RECEIVED_DATE | NEEDS_RESPONSE(yes/no)"
    ),
    "teams": (
        "List my Teams messages from the last {lookback} hours that need my attention. "
        "Format as one line per message: SENDER | CHANNEL_OR_DM | MESSAGE_PREVIEW | NEEDS_ACTION(yes/no)"
    ),
    "teams_ai": (
        "What were the most recent messages posted in the {channel_name} channel "
        "in Teams during the last {lookback_days} days? Show up to 15 messages. "
        "Format each as one line: "
        "SENDER | MESSAGE_DATE(YYYY-MM-DD) | TOPIC_OR_SUBJECT | VERBATIM_FIRST_SENTENCE | TEAMS_PERMALINK_OR_LINK_SHARED"
        "\nIMPORTANT: VERBATIM_FIRST_SENTENCE must be a direct quote from the message, not a paraphrase."
    ),
    "people": (
        "Who is {person_name}? Include: job title, department, manager, "
        "how we have collaborated recently, and any shared documents or Loop pages."
    ),
    "documents": (
        "What documents and Loop pages did I edit or were shared with me "
        "in the last {lookback_days} days? "
        "Format as one line per item: TITLE | TYPE | LAST_MODIFIED | LINK"
    ),
}

# ── Rich prompt templates (narrative-first, no pipe-table constraints) ──────
# Used when context_depth="rich" — preserves thread context, decision arcs,
# urgency signals, and attendee roles that pipe-table format destroys.
_RICH_QUERIES: dict[str, str] = {
    "calendar": (
        "List every meeting on my calendar for the next {lookback_days} days. "
        "For each meeting include: title, date/time, duration, organizer name "
        "and role, full attendee list with their roles/titles if known, "
        "agenda items or pre-read links from the invite body, "
        "any decision context or background from prior meetings in the same "
        "series, and whether I accepted/declined/tentatively accepted. "
        "Group by day. Be thorough — include every detail from the invite body."
    ),
    "email": (
        "Summarize every important email thread from the last {lookback_days} days. "
        "For each thread include: subject, sender and all participants, "
        "the full discussion arc (who said what in what order), "
        "any action items requested of me or by me, "
        "urgency signals (deadlines mentioned, escalation language, exec involvement), "
        "and links or attachments referenced. "
        "Skip automated notifications, calendar accepts/declines, and newsletters. "
        "Preserve the narrative — do NOT compress into single-line summaries."
    ),
    "teams": (
        "Summarize every important Teams conversation from the last {lookback_days} days. "
        "For each conversation include: channel or chat name, participants, "
        "the full discussion arc with key quotes, "
        "decisions made or pending, unresolved questions, "
        "@mentions of me, action items assigned to me or by me, "
        "and any links/files shared. "
        "Skip trivial chats (greetings, acknowledgements). "
        "Preserve the narrative flow — do NOT compress into single-line summaries."
    ),
    # people + documents + teams_ai already produce good free-form output
    "people": _QUERIES["people"],
    "documents": _QUERIES["documents"],
    "teams_ai": _QUERIES.get("teams_ai", ""),
}

# Pre-filter patterns for email/Teams noise suppression
_PREFILTER_PATTERNS: list[str] = [
    r"(?i)^no-reply@",
    r"(?i)^noreply@",
    r"(?i)^donotreply@",
    r"(?i)calendar (accept|decline|tentative)",
    r"(?i)^accepted:",
    r"(?i)^declined:",
    r"(?i)^tentative:",
]


# ---------------------------------------------------------------------------
# Cache helpers
# ---------------------------------------------------------------------------

def _load_cache() -> dict:
    from catchup_core.work_cache import WorkCache
    return WorkCache().load()


def _save_cache(cache: dict) -> None:
    from catchup_core.work_cache import WorkCache
    WorkCache().update(cache)


def _cache_key_for_mode(mode: str, **params) -> str:
    """Build a cache key that includes mode + relevant params."""
    # Bind all result-affecting parameters; no secret auth material enters the key.
    scope = json.dumps([_CACHE_IMPLEMENTATION, params], sort_keys=True, ensure_ascii=False, default=str)
    suffix = hashlib.sha256(scope.encode()).hexdigest()
    return f"workiq_{mode}_{suffix}"


def _get_cached(
    mode: str, key: str, cache: dict, *, include_raw: bool = False,
) -> Optional[list] | tuple[Optional[list], Optional[str]]:
    """Return cached data if still fresh, else None.

    When *include_raw* is True, returns ``(records, raw_narrative)`` tuple
    so callers in rich/two-pass mode can access the original WorkIQ prose.
    """
    entry = cache.get(key)
    if not isinstance(entry, dict):
        return (None, None) if include_raw else None
    try:
        ts = datetime.fromisoformat(entry["cached_at"])
        age = (datetime.now(timezone.utc) - ts).total_seconds()
        if 0 <= age < _CACHE_TTL.get(mode, 3600):
            records = entry.get("data", [])
            if (entry.get("mode") != mode or not isinstance(records, list)
                    or any(not isinstance(record, dict) for record in records)
                    or not isinstance(entry.get("raw_narrative", ""), str)):
                return (None, None) if include_raw else None
            if include_raw:
                return records, entry.get("raw_narrative")
            return records
    except (KeyError, ValueError, TypeError):
        pass
    return (None, None) if include_raw else None


def _set_cached(
    mode: str, key: str, data: list, cache: dict, *,
    raw_narrative: Optional[str] = None,
) -> None:
    payload: dict = {
        "mode": mode,
        "cached_at": datetime.now(timezone.utc).isoformat(),
        "data": data,
    }
    if raw_narrative is not None:
        payload["raw_narrative"] = raw_narrative
    cache[key] = payload


# ---------------------------------------------------------------------------
# WorkIQ subprocess invocation
# ---------------------------------------------------------------------------

def _ask_workiq(question: str) -> str:
    """Invoke WorkIQ via npx and return the raw stdout response."""
    import platform
    npx = _find_npx()
    if not npx:
        raise RuntimeError(
            "[workiq_bridge] npx not found — Node.js is required. "
            "Install from https://nodejs.org/"
        )
    cmd = [npx, "-y", f"@microsoft/workiq@{WORKIQ_VERSION_PIN}", "ask", "-q", question]

    from lib.bounded_process import run_bounded  # noqa: PLC0415
    result = run_bounded(cmd, timeout=SUBPROCESS_TIMEOUT)
    if result.stdout_truncated or result.stderr_truncated:
        raise RuntimeError("[workiq_bridge] WorkIQ output exceeded its bound")
    rc = result.returncode
    stdout_text = result.stdout.decode("utf-8", errors="replace")
    stderr_text = result.stderr.decode("utf-8", errors="replace")

    if rc != 0:
        stderr_snippet = stderr_text.strip()[:200]
        if "auth" in stderr_snippet.lower() or "login" in stderr_snippet.lower():
            raise RuntimeError(
                "[workiq_bridge] WorkIQ M365 auth expired or not configured. "
                "Run: npx workiq logout  then  npx workiq login"
            )
        raise RuntimeError(
            f"[workiq_bridge] WorkIQ returned non-zero exit ({rc})"
        )
    return stdout_text


# ---------------------------------------------------------------------------
# Parsers per mode
# ---------------------------------------------------------------------------

def _parse_pipe_table(text: str, num_fields: int) -> list[list[str]]:
    """Parse a pipe-delimited table response.  Returns list of field lists."""
    rows = []
    for line in text.splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        parts = [p.strip() for p in line.split("|")]
        if len(parts) >= num_fields:
            rows.append(parts[:num_fields])
    return rows


def _apply_redact(text: str, keywords: list[str], replacement: str = "[REDACTED]") -> str:
    """Replace keyword substrings with replacement, case-insensitive."""
    for kw in keywords:
        if kw:
            text = re.sub(re.escape(kw), replacement, text, flags=re.IGNORECASE)
    return text


_UUID = r"[0-9a-f]{8}-(?:[0-9a-f]{4}-){3}[0-9a-f]{12}"
_OSC8_OPEN_RE = re.compile(
    r"\x1b\]8;;\S*?(?:" + _UUID + r"(?:&\w+=" + _UUID + r")*|%3d%3d)", re.IGNORECASE
)
_CAL_ROW_START_RE = re.compile(r"(?=\d{4}-\d{2}-\d{2} \|)")


def _normalize_calendar_text(raw: str) -> str:
    """Return one calendar row per line from WorkIQ output.

    WorkIQ sometimes wraps output at 80 columns and emits OSC-8 hyperlink
    escapes whose closing terminator is missing, so a row can span several
    lines with link text fused to the URL.  Unwrap, drop the links, and split
    again at each ``YYYY-MM-DD |`` row start.
    """
    if "\x1b" not in raw:
        return raw
    pieces: list[str] = []
    prev_full = False
    for line in raw.splitlines():
        stripped = line.strip()
        if not stripped:
            continue
        if pieces and prev_full:
            pieces[-1] += stripped
        else:
            pieces.append(stripped)
        prev_full = len(line) >= 78 and not line.endswith(" ")
    text = " ".join(pieces)
    text = text.replace("\x1b]8;;\x1b\\", "")
    text = _OSC8_OPEN_RE.sub("", text)
    text = re.sub(r"\x1b\[[0-9;]*m|[\x1b\x07]", "", text)
    return "\n".join(row.strip() for row in _CAL_ROW_START_RE.split(text) if row.strip())


def _parse_calendar(raw: str, redact_kws: list[str]) -> list[dict]:
    """Parse WorkIQ calendar response into structured event records."""
    rows = _parse_pipe_table(_normalize_calendar_text(raw), 7)
    events = []
    for row in rows:
        date_str, start, end, title, organizer, location, teams_raw = row
        # Skip header rows
        if "DATE" in date_str.upper() and "START" in start.upper():
            continue
        title = _apply_redact(title, redact_kws)
        is_teams = teams_raw.strip().lower() in ("yes", "true", "1")
        # Detect Teams meetings from location string if flag not set
        if not is_teams and location:
            is_teams = bool(re.search(
                r"microsoft teams|teams meeting|online meeting",
                location, re.IGNORECASE,
            ))
        events.append({
            "date": date_str.strip(),
            "start": workiq_calendar_time(date_str.strip(), start.strip(), _local_zone()),
            "end": workiq_calendar_time(date_str.strip(), end.strip(), _local_zone()),
            "title": title.strip(),
            "organizer": organizer.strip(),
            "location": location.strip(),
            "is_teams": is_teams,
            "source": "workiq",
        })
    return events


def _parse_email(raw: str, redact_kws: list[str]) -> list[dict]:
    """Parse WorkIQ email triage response."""
    rows = _parse_pipe_table(raw, 4)
    emails = []
    for row in rows:
        sender, subject, received, needs_resp = row
        if "SENDER" in sender.upper():
            continue
        # Pre-filter noise
        if any(re.search(pat, sender) for pat in _PREFILTER_PATTERNS):
            continue
        subject = _apply_redact(subject, redact_kws)
        emails.append({
            "sender": sender.strip(),
            "subject": subject.strip(),
            "received": received.strip(),
            "needs_response": needs_resp.strip().lower() in ("yes", "true"),
            "source": "workiq_email",
        })
    return emails


def _parse_teams(raw: str, redact_kws: list[str]) -> list[dict]:
    """Parse WorkIQ Teams message response."""
    rows = _parse_pipe_table(raw, 4)
    messages = []
    for row in rows:
        sender, channel, preview, needs_action = row
        if "SENDER" in sender.upper():
            continue
        preview = _apply_redact(preview, redact_kws)
        messages.append({
            "sender": sender.strip(),
            "channel": channel.strip(),
            "preview": preview.strip(),
            "needs_action": needs_action.strip().lower() in ("yes", "true"),
            "source": "workiq_teams",
        })
    return messages


def _parse_teams_ai(raw: str, redact_kws: list[str],
                    channel_override: str = "") -> list[dict]:
    """Parse WorkIQ Teams AI channel scan response into radar-compatible records.

    Handles 5-field (SENDER|DATE|TOPIC|VERBATIM|URL), 4-field (SENDER|TOPIC|PREVIEW|URL),
    and 3-field (SENDER|TOPIC|PREVIEW) responses. Also handles free-form prose.
    Deduplicates by (sender, topic) before returning.
    """
    if not raw or not raw.strip():
        return []

    messages: list[dict] = []
    channel = channel_override

    # Try 5-field first (new format: SENDER|DATE|TOPIC|VERBATIM|URL)
    rows = _parse_pipe_table(raw, 5)
    for row in rows:
        sender, msg_date, topic, verbatim, url = row
        if "SENDER" in sender.upper() or "DATE" in sender.upper():
            continue
        verbatim = _apply_redact(verbatim, redact_kws)
        topic = _apply_redact(topic, redact_kws)
        # Validate date: must look like YYYY-MM-DD
        clean_date = msg_date.strip() if re.match(r"\d{4}-\d{2}-\d{2}", msg_date.strip()) else ""
        messages.append(_teams_ai_record(sender.strip(), channel, topic.strip(),
                                         verbatim.strip(), url.strip(), clean_date))

    # Try 4-field (SENDER|TOPIC|PREVIEW|URL) — legacy / fallback
    if not messages:
        rows = _parse_pipe_table(raw, 4)
        for row in rows:
            sender, topic, preview, url = row
            if "SENDER" in sender.upper() or "TOPIC" in sender.upper():
                continue
            preview = _apply_redact(preview, redact_kws)
            topic = _apply_redact(topic, redact_kws)
            messages.append(_teams_ai_record(sender.strip(), channel, topic.strip(),
                                             preview.strip(), url.strip(), ""))

    # Try 3-field (SENDER|TOPIC|PREVIEW)
    if not messages:
        rows = _parse_pipe_table(raw, 3)
        for row in rows:
            sender, topic, preview = row
            if "SENDER" in sender.upper():
                continue
            preview = _apply_redact(preview, redact_kws)
            topic = _apply_redact(topic, redact_kws)
            messages.append(_teams_ai_record(sender.strip(), channel, topic.strip(),
                                             preview.strip(), "", ""))

    # Fallback: extract numbered items from prose (1. **Name** — description)
    if not messages:
        for m in re.finditer(
            r"(?:^|\n)\s*\d+\.\s+\*{0,2}(.+?)\*{0,2}\s*(?:\n|$)",
            raw,
        ):
            line = m.group(1).strip()
            if len(line) > 10:
                parts = re.split(r"\s*[—–:]\s*", line, maxsplit=1)
                sender = parts[0].strip("* ") if len(parts) > 1 else ""
                topic = parts[-1].strip("* ")
                messages.append(_teams_ai_record(sender, channel, topic, topic, "", ""))

    # Deduplicate by (sender, topic prefix)
    seen: set[tuple[str, str]] = set()
    deduped: list[dict] = []
    for rec in messages:
        key = (rec.get("from", ""), rec.get("subject", "")[:40])
        if key not in seen:
            seen.add(key)
            deduped.append(rec)

    return deduped


def _teams_ai_record(sender: str, channel: str, topic: str,
                     preview: str, url: str, msg_date: str = "") -> dict:
    """Build a radar-compatible record from a Teams AI channel message.

    msg_date: actual message date (YYYY-MM-DD) from WorkIQ response if available.
              If empty, date_iso is left blank — do NOT substitute run-time clock.
    """
    clean_url = url if url.startswith("http") else ""
    # Confidence: bump to "medium" only if we have a real link (verifiable source)
    confidence = "medium" if clean_url else "low"
    return {
        "subject": topic or preview,
        "from": f"{sender} via {channel}" if sender else channel,
        "body": preview or topic,
        "date_iso": f"{msg_date}T00:00:00Z" if msg_date else "",  # blank if unknown
        "fetched_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "link": clean_url,
        "source": "workiq_teams_ai",
        "summary_source": "workiq_llm",   # marks as AI-summarized, not verbatim
        "verbatim": False,                 # downstream consumers must not treat as quoted
        "confidence": confidence,
        "channel": channel,
        "tag": f"teams:{channel.lower().replace(' ', '_').replace('-', '_')}",
    }


def _parse_people(raw: str, name_query: str) -> list[dict]:
    """Parse WorkIQ person profile response — returns a single-item list."""
    if not raw.strip():
        return []
    return [{
        "name": name_query,
        "profile": raw.strip(),
        "source": "workiq_people",
    }]


def _parse_documents(raw: str, redact_kws: list[str]) -> list[dict]:
    """Parse WorkIQ document activity response."""
    rows = _parse_pipe_table(raw, 4)
    docs = []
    for row in rows:
        title, doc_type, last_modified, link = row
        if "TITLE" in title.upper():
            continue
        title = _apply_redact(title, redact_kws)
        docs.append({
            "title": title.strip(),
            "type": doc_type.strip(),
            "last_modified": last_modified.strip(),
            "link": link.strip(),
            "source": "workiq_documents",
        })
    return docs


_IDENTITY_FIELDS = ("date", "start", "end", "title", "organizer", "sender", "subject",
                    "received", "channel", "preview", "name", "last_modified", "link")
_LEADING_DATE_RE = re.compile(r"\d{4}-\d{2}-\d{2}")


def _with_identity(record: dict) -> dict:
    """Add the stable ``id`` and ISO ``date_iso`` the pipeline schema requires.

    Records that already carry an ``id`` or ``date_iso`` are left unchanged.  A
    record with no recognizable date keeps ``date_iso`` unset so the schema gate
    still rejects it instead of receiving a made-up date.
    """
    if not record.get("id"):
        basis = "|".join(str(record.get(k, "")) for k in _IDENTITY_FIELDS)
        digest = hashlib.sha256(f"{record.get('source', '')}|{basis}".encode("utf-8")).hexdigest()[:16]
        record["id"] = f"{record.get('source', 'workiq')}:{digest}"
    if not record.get("date_iso"):
        for key in ("date", "received", "last_modified"):
            match = _LEADING_DATE_RE.match(str(record.get(key, "")).strip())
            if match:
                record["date_iso"] = match.group(0)
                break
    return record


# ---------------------------------------------------------------------------
# Profile helpers
# ---------------------------------------------------------------------------

def _get_profile_value(path: str, default=None):
    """Read a dot-notation path from user_profile.yaml."""
    try:
        sys.path.insert(0, _SCRIPTS_DIR)
        from profile_loader import load_profile  # type: ignore[import]
        profile = load_profile() or {}
        parts = path.split(".")
        node = profile
        for p in parts:
            if not isinstance(node, dict):
                return default
            node = node.get(p, default)
            if node is None:
                return default
        return node
    except Exception:
        return default


def _redact_keywords() -> list[str]:
    return _get_profile_value("integrations.workiq.redact_keywords", []) or []


def _redact_replacement() -> str:
    return _get_profile_value("integrations.workiq.redact_replacement", "[REDACTED]") or "[REDACTED]"


# ---------------------------------------------------------------------------
# Public connector interface
# ---------------------------------------------------------------------------

def _ask_workiq_mcp(question: str) -> Optional[str]:
    """Direct MCP path for interactive Copilot sessions.

    When running inside a Copilot agent session the MCP tool
    ``workiq-ask_work_iq`` can be invoked directly — bypassing the npx
    subprocess entirely.  This is faster, more reliable, and preserves
    richer response fidelity.

    Returns the raw response string, or *None* if the MCP path is
    unavailable (e.g. running in batch mode from ``work_loop.py``).
    """
    # Stub — the MCP tool is only callable from the Copilot agent runtime.
    # In batch/CLI contexts this always returns None so the subprocess path
    # is used instead.  A future integration layer will detect the runtime
    # and delegate automatically.
    return None


_DISPLAY_SCOPES: dict[str, str] = {
    "calendar": "my calendar meetings for today and the next 2 days",
    "email": "my important unread or flagged work email from the last 48 hours",
    "teams": "Teams messages from the last 48 hours that mention me or need my reply",
}
_DISPLAY_STATUSES = frozenset({"summary", "empty", "partial", "truncated"})


def fetch_display(*, auth_context: dict, mode: str) -> dict[str, str]:
    """Return a same-refresh WorkIQ display block ``{status, content}``.

    Display-only: never reads or writes the cache and never produces records.
    Invalid provider output raises ValueError without echoing provider text.
    """
    if mode not in _DISPLAY_SCOPES:
        raise ValueError("WorkIQ display mode is not an approved Work scope")
    prompt = (
        f"Summarize {_DISPLAY_SCOPES[mode]}. Respond with only a JSON object: "
        '{"status": "summary" | "empty" | "partial" | "truncated", "content": "<nonempty text>"}. '
        'Use "empty" with a short sentence when there is nothing, "partial" or "truncated" '
        "when you could not cover everything."
    )
    raw = _ask_workiq(prompt)
    text = (raw or "").strip()
    fenced = re.match(r"^```(?:json)?\s*(.*?)\s*```$", text, re.DOTALL)
    if fenced:
        text = fenced.group(1)
    try:
        data = json.loads(text)
    except (TypeError, ValueError):
        raise ValueError("WorkIQ display response is not valid JSON") from None
    if not isinstance(data, dict):
        raise ValueError("WorkIQ display response is not a JSON object")
    status, content = data.get("status"), data.get("content")
    if not isinstance(status, str) or status not in _DISPLAY_STATUSES:
        raise ValueError("WorkIQ display response has an invalid status")
    if not isinstance(content, str) or not content.strip():
        raise ValueError("WorkIQ display response has no content")
    return {"status": status, "content": _apply_redact(content, _redact_keywords(), _redact_replacement())}


def fetch(
    *,
    since: str = "",
    max_results: int = 200,
    auth_context: dict,
    source_tag: str = "workiq",
    mode: str = "calendar",
    lookback: str = "48",
    lookback_days: int = 7,
    start_date: str = "",
    end_date: str = "",
    person_name: str = "",
    context_depth: str = "brief",
    **kwargs: Any,
) -> Iterator[dict]:
    """Fetch work M365 data via WorkIQ.

    Args:
        mode:          One of: calendar | email | teams | people | documents
        lookback:      Hours to look back (email, teams).  Default "48".
        lookback_days: Days to look back (documents, calendar fallback).
        start_date:    YYYY-MM-DD — calendar range start (default: today).
        end_date:      YYYY-MM-DD — calendar range end (default: today + 6d).
        person_name:   Name to look up (required for mode=people).
        context_depth: "brief" (default, backward-compatible pipe-table) or
                       "rich" (two-pass: narrative + structured).  "rich"
                       caches the full WorkIQ narrative alongside parsed
                       records so downstream consumers can access the
                       uncompressed context.
    """
    redact_kws = _redact_keywords()
    repl = _redact_replacement()

    if mode not in _QUERIES:
        raise ValueError(f"[workiq_bridge] Unknown mode: {mode!r}")
    if mode == "people" and (not isinstance(person_name, str) or not person_name.strip()):
        raise ValueError("WorkIQ people mode requires a nonempty person_name")
    from catchup_core.work_cache import WorkCacheArchiveMissing

    try:
        cache = _load_cache()
    except WorkCacheArchiveMissing:
        raise RuntimeError("encrypted Work cache unavailable: retired archive is missing") from None
    except RuntimeError:
        raise RuntimeError("encrypted Work cache unavailable; review storage or legacy migration") from None

    # Resolve calendar date range
    if mode == "calendar":
        today = date.today()
        if not start_date:
            start_date = today.strftime("%Y-%m-%d")
        if not end_date:
            end_date = (today + timedelta(days=lookback_days - 1)).strftime("%Y-%m-%d")

    cache_key = _cache_key_for_mode(
        mode, start_date=start_date, end_date=end_date, person_name=person_name,
        since=since, max_results=max_results, lookback=lookback, lookback_days=lookback_days,
        context_depth=context_depth, channels=kwargs.get("channels", _TEAMS_AI_CHANNELS), source_tag=source_tag,
        account_id=auth_context.get("account_id", ""), tenant_id=auth_context.get("tenant_id", ""),
        redaction_policy={"keywords": redact_kws, "replacement": repl},
    )

    # ------------------------------------------------------------------
    # Determine whether to use rich (narrative-first) or brief (pipe-table)
    # prompts.  Rich mode = two-pass: first a narrative call (cached as
    # raw_narrative), then a structured call for parseable records.
    # ------------------------------------------------------------------
    use_rich = context_depth == "rich" and mode in _RICH_QUERIES
    query_bank = _RICH_QUERIES if use_rich else _QUERIES

    # Try MCP direct path first (interactive sessions only)
    use_mcp = kwargs.get("use_mcp", False)

    # Cache — in rich mode also return any stored narrative
    if use_rich:
        cache_result = _get_cached(mode, cache_key, cache, include_raw=True)
        if cache_result is not None:
            cached_records, _cached_narrative = cache_result
            if cached_records is not None:
                for record in cached_records:
                    yield _with_identity(record)
                return
    else:
        cached = _get_cached(mode, cache_key, cache)
        if cached is not None:
            for record in cached:
                yield _with_identity(record)
            return

    raw_narrative: Optional[str] = None  # populated by rich pass 1
    query_incomplete = False

    def _call_workiq(question: str) -> str:
        """Call WorkIQ via MCP (if available) or subprocess fallback."""
        try:
            if use_mcp:
                mcp_result = _ask_workiq_mcp(question)
                if mcp_result is not None:
                    return mcp_result
            return _ask_workiq(question)
        except subprocess.TimeoutExpired as exc:
            add_note = getattr(exc, "add_note", None)
            if add_note is not None:
                add_note(f"workiq mode={mode}")
            raise

    # Build query from template
    if mode == "teams_ai":
        # Multi-channel strategy: query each channel separately for better
        # WorkIQ hit rate (combined topic+channel queries return 0 results).
        channels = kwargs.get("channels", _TEAMS_AI_CHANNELS)
        records: list[dict] = []
        _teams_ai_deadline = datetime.now(timezone.utc).timestamp() + TEAMS_AI_TOTAL_TIMEOUT
        for ch_name in channels:
            if datetime.now(timezone.utc).timestamp() > _teams_ai_deadline:
                print(
                    f"[workiq_bridge] teams_ai total timeout ({TEAMS_AI_TOTAL_TIMEOUT}s) "
                    f"reached — skipping remaining channels after {len(records)} records.",
                    file=sys.stderr,
                )
                query_incomplete = True
                report_scope("teams_ai:remaining", "truncated", reason="query_budget_exhausted")
                break
            ch_query = _QUERIES["teams_ai"].format(
                channel_name=ch_name, lookback_days=lookback_days,
            )
            try:
                ch_raw = _call_workiq(ch_query)
            except (RuntimeError, subprocess.TimeoutExpired) as exc:
                print(f"[workiq_bridge] teams_ai channel {ch_name!r} failed: {exc}",
                      file=sys.stderr)
                query_incomplete = True
                report_scope(f"teams_ai:{ch_name}", "failed", reason="query_failed")
                continue
            ch_records = _parse_teams_ai(ch_raw, redact_kws, channel_override=ch_name)
            records.extend(ch_records)
    else:
        # Standard single-query modes
        if mode == "calendar":
            query = query_bank["calendar"].format(start_date=start_date, end_date=end_date, lookback_days=lookback_days)
        elif mode == "email":
            query = query_bank["email"].format(lookback=lookback, lookback_days=lookback_days)
        elif mode == "teams":
            query = query_bank["teams"].format(lookback=lookback, lookback_days=lookback_days)
        elif mode == "people":
            query = query_bank["people"].format(person_name=person_name)
        elif mode == "documents":
            query = query_bank["documents"].format(lookback_days=lookback_days)
        else:
            raise ValueError(f"[workiq_bridge] Unknown mode: {mode!r}")

        # ---- Two-pass prompting (rich mode) ----
        # Pass 1: narrative call with rich prompt → raw_narrative
        # Pass 2: structured call with pipe-table prompt → records
        if use_rich:
            try:
                raw_narrative = _call_workiq(query)
            except (RuntimeError, subprocess.TimeoutExpired) as exc:
                print(f"[workiq_bridge] rich pass-1 failed ({mode}): {exc}",
                      file=sys.stderr)
                query_incomplete = True
                report_scope(f"{mode}:narrative", "failed", reason="query_failed")
                # Graceful degradation: fall through to structured-only
            if not query_incomplete and (not raw_narrative or not raw_narrative.strip()):
                query_incomplete = True
                report_scope(f"{mode}:narrative", "failed", reason="empty_narrative")

            # Pass 2 always uses the structured _QUERIES template
            structured_query: str
            if mode == "calendar":
                structured_query = _QUERIES["calendar"].format(
                    start_date=start_date, end_date=end_date)
            elif mode == "email":
                structured_query = _QUERIES["email"].format(lookback=lookback)
            elif mode == "teams":
                structured_query = _QUERIES["teams"].format(lookback=lookback)
            elif mode == "people":
                structured_query = _QUERIES["people"].format(person_name=person_name)
            elif mode == "documents":
                structured_query = _QUERIES["documents"].format(
                    lookback_days=lookback_days)
            else:
                structured_query = query  # fallback

            try:
                raw = _call_workiq(structured_query)
            except RuntimeError as exc:
                print(f"[workiq_bridge] rich pass-2 failed ({mode}): {exc}",
                      file=sys.stderr)
                raise
        else:
            # ---- Single-pass (brief mode, backward-compatible) ----
            try:
                raw = _call_workiq(query)
            except RuntimeError as exc:
                print(f"[workiq_bridge] fetch failed ({mode}): {exc}",
                      file=sys.stderr)
                raise

        # Parse
        records = []
        if mode == "calendar":
            records = _parse_calendar(raw, redact_kws)
            if not records and raw.strip() and PARSE_RETRY_ONCE:
                # Retry with explicit format reminder
                explicit_query = query + (
                    " IMPORTANT: Do NOT include a header row. "
                    "Each line must have exactly 7 fields separated by pipes."
                )
                raw2 = _call_workiq(explicit_query)
                records = _parse_calendar(raw2, redact_kws)
                if not records:
                    print(
                        "[workiq_bridge] calendar parse still 0 after retry — "
                        "possible WorkIQ format change.",
                        file=sys.stderr,
                    )
            if not records and raw.strip():
                raise RuntimeError("WorkIQ calendar response could not be parsed")
        elif mode == "email":
            records = _parse_email(raw, redact_kws)
        elif mode == "teams":
            records = _parse_teams(raw, redact_kws)
        elif mode == "people":
            records = _parse_people(raw, person_name)
        elif mode == "documents":
            records = _parse_documents(raw, redact_kws)

    if source_tag:
        for r in records:
            r.setdefault("source", source_tag)

    if query_incomplete:
        if not records:
            raise RuntimeError("WorkIQ query coverage incomplete; no usable records")
        for record in records:
            record.setdefault("processing_gaps", []).append("workiq_query_coverage_incomplete")
            yield _with_identity(record)
        return

    # Cache and yield — include raw_narrative when available
    _set_cached(mode, cache_key, records, cache, raw_narrative=raw_narrative)
    try:
        _save_cache({cache_key: cache[cache_key]})
    except RuntimeError:
        print("[workiq_bridge] encrypted cache persistence failed; fresh records are uncached.", file=sys.stderr)
        for record in records:
            record.setdefault("processing_gaps", []).append("work_cache_persistence_failed")

    for record in records:
        yield _with_identity(record)


def health_check(auth_context: dict) -> bool:
    """Verify WorkIQ is available and M365 auth is valid.

    Uses a simple identity check ("What is my name?") as the probe.
    Non-Windows platforms always return True (graceful degradation).
    """
    import platform
    if platform.system() != "Windows":
        return True  # Mac / Linux: graceful skip

    npx = _find_npx()
    if not npx:
        print("[workiq_bridge] health_check: npx not found", file=sys.stderr)
        return False

    try:
        from lib.bounded_process import run_bounded  # noqa: PLC0415
        result = run_bounded(
            [npx, "-y", f"@microsoft/workiq@{WORKIQ_VERSION_PIN}",
             "ask", "-q", "What is my name?"],
            timeout=30,
        )
        stdout = result.stdout.decode("utf-8", errors="replace")
        ok = (
            result.returncode == 0
            and not result.stdout_truncated
            and not result.stderr_truncated
            and len(stdout.strip()) > 5
        )
        if not ok:
            print(
                f"[workiq_bridge] health_check failed (exit {result.returncode})",
                file=sys.stderr,
            )
        return ok
    except Exception as exc:
        print(f"[workiq_bridge] health_check error: {exc}", file=sys.stderr)
        return False
