#!/usr/bin/env python3
"""
scripts/mcp_server.py — Artha MCP Server

Transport:  stdio (local-only, never HTTP/SSE to remote hosts)
Protocol:   MCP SDK 1.x (FastMCP)

Security invariants (§3.9):
  1. Local-only transport — stdio only; FastMCP called with transport="stdio"
  2. PII guard on all artha_read_state responses (configurable, default True)
  3. Legacy effect tools are inert previews; they never enqueue or execute
  4. No raw vault key or token exposure in params or responses
  5. Audit logging — every invocation appended to state/audit.md
  6. Handler path validation — only connectors.* modules accepted in fetch pipeline
  7. Legacy State writes are not registered as MCP tools

Tools — Phase F1 (read-only):
  artha_fetch_data      Fetch from enabled connectors, returns structured records
  artha_health_check    Run local health unless connected is explicit
  artha_read_state      Read a domain state file (auto-decrypt .age, PII-guard)
  artha_pii_scan        Scan text for PII patterns without modifying it
  artha_preflight       Run pre-catch-up health gate
  artha_list_connectors List configured connectors from connectors.yaml
  artha_run_skills      Fixed denial until each skill has a reviewed capability

Tools — Phase F2 (inert proposals):
  artha_send_email      Return a local preview only
  artha_todo_sync       Return a local preview only

Ref: supercharge-reloaded.md §3.4–3.11
"""
from __future__ import annotations

import json
import platform
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

# ---------------------------------------------------------------------------
# Bootstrap: ensure scripts/ is on sys.path for sibling imports
# ---------------------------------------------------------------------------
_SCRIPTS_DIR = Path(__file__).resolve().parent
_REPO_ROOT = _SCRIPTS_DIR.parent
if str(_SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(_SCRIPTS_DIR))

# ---------------------------------------------------------------------------
# MCP SDK
# ---------------------------------------------------------------------------
from mcp.server.fastmcp import FastMCP  # type: ignore[import]

mcp = FastMCP("artha")

# ---------------------------------------------------------------------------
# Constants
# ---------------------------------------------------------------------------
_STATE_DIR = _REPO_ROOT / "state"
from lib.local_paths import audit_log_path
_AUDIT_LOG = audit_log_path(_STATE_DIR.parent)

from foundation import get_sensitive_domains

# Derived from the single sensitive-domain source used by the vault.
_ENCRYPTED_DOMAINS: frozenset[str] = get_sensitive_domains()

# Only connector modules from the connectors package are allowed (§3.9.6)
_CONNECTOR_PKG = "connectors"

import logging
_log = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# Rate limiting — stdlib token-bucket implementation (§3.9 hardening)
# ---------------------------------------------------------------------------
import time as _time
import threading as _threading

class _RateLimiter:
    """Simple token-bucket rate limiter. Thread-safe."""
    def __init__(self, max_calls: int, period_seconds: float):
        self._max = max_calls
        self._period = period_seconds
        self._calls: list[float] = []
        self._lock = _threading.Lock()

    def allow(self) -> bool:
        now = _time.monotonic()
        with self._lock:
            self._calls = [t for t in self._calls if now - t < self._period]
            if len(self._calls) >= self._max:
                return False
            self._calls.append(now)
            return True

_READ_LIMITER = _RateLimiter(max_calls=30, period_seconds=60)
_WRITE_LIMITER = _RateLimiter(max_calls=10, period_seconds=60)

def _check_rate_limit(tool: str, is_write: bool = False) -> str | None:
    """Return error JSON if rate-limited; None to proceed."""
    limiter = _WRITE_LIMITER if is_write else _READ_LIMITER
    if not limiter.allow():
        _audit(tool, {}, "rejected:rate_limited")
        return json.dumps({
            "error": "Rate limit exceeded. Try again shortly.",
            "tool": tool,
        })
    return None


# ---------------------------------------------------------------------------
# Audit logging (§3.9.5) — PII-scrubbed, never exposes keys/tokens
# ---------------------------------------------------------------------------
def _audit(tool: str, params: dict[str, Any], status: str) -> None:
    ts = datetime.now(timezone.utc).isoformat(timespec="seconds")
    # Substring matches for common secret patterns (e.g., 'api_key', 'oauth_token')
    _SENSITIVE_SUB = {"key", "password", "token", "secret"}
    # Exact matches for PII fields to avoid over-masking (e.g., 'to' shouldn't mask 'total')
    _SENSITIVE_EXACT = {"to", "email", "phone", "address", "ssn", "content"}

    safe = {
        k: "***" if (any(s in k.lower() for s in _SENSITIVE_SUB) or k.lower() in _SENSITIVE_EXACT) else v
        for k, v in params.items()
    }
    entry = (
        f"[{ts}] MCP | tool={tool} | "
        f"params={json.dumps(safe, default=str)} | status={status}\n"
    )
    try:
        with open(_AUDIT_LOG, "a", encoding="utf-8") as fh:
            fh.write(entry)
    except OSError as exc:
        _log.warning("audit_write_failed error=%s", exc)
        pass  # audit log not writable; don't crash the server


# ---------------------------------------------------------------------------
# Vault helpers — read/write state files with optional age encryption
# ---------------------------------------------------------------------------
def _read_state_file(domain: str) -> str:
    """Read state/{domain}.md, auto-decrypting .age if needed."""
    domain = domain.removesuffix(".md")
    plain = _STATE_DIR / f"{domain}.md"
    encrypted = _STATE_DIR / f"{domain}.md.age"

    if plain.exists():
        return plain.read_text(encoding="utf-8")

    if encrypted.exists():
        from foundation import get_age_vault
        return get_age_vault(state_dir=_STATE_DIR).read(domain)

    raise FileNotFoundError(f"No state file found for domain '{domain}'")


def _write_state_file(domain: str, content: str) -> bool:
    """Write content to state/{domain}.md. Returns True if encrypted afterwards."""
    domain = domain.removesuffix(".md")
    plain = _STATE_DIR / f"{domain}.md"
    encrypted = _STATE_DIR / f"{domain}.md.age"
    if domain in _ENCRYPTED_DOMAINS or encrypted.exists():
        from foundation import get_age_vault
        vault = get_age_vault(state_dir=_STATE_DIR)
        _, expected_revision = vault.read_versioned(domain)
        vault.write(domain, content, expected_revision=expected_revision)
        return True

    from lib.state_writer import create_if_absent_token, read_versioned, write
    expected_token = (
        read_versioned(plain)[1] if plain.exists() else create_if_absent_token(plain)
    )
    result = write(
        plain,
        content,
        domain=domain,
        source="mcp_server",
        expected_token=expected_token,
        snapshot=plain.resolve().is_relative_to(_REPO_ROOT),
    )
    if not result.success:
        raise RuntimeError(f"state write refused for domain '{domain}'")
    return False


def _known_domains() -> frozenset[str]:
    """Derive valid domain names from files currently present in state/."""
    domains: set[str] = set()
    for p in _STATE_DIR.iterdir():
        if p.name.endswith(".md.age"):
            domains.add(p.name[: -len(".md.age")])
        elif p.name.endswith(".md"):
            domains.add(p.name[: -len(".md")])
    return frozenset(domains)


# ---------------------------------------------------------------------------
# Pipeline helpers — collect records in-memory (no stdout capture)
# ---------------------------------------------------------------------------
def _fetch_in_memory(
    since: str,
    source_filter: list[str] | None,
    max_results: int,
) -> list[dict]:
    """Run the connector pipeline, collecting records into a list."""
    from pipeline import (  # type: ignore[import]
        load_connectors_config,
        _enabled_connectors,
        _load_handler,
        _normalize_connectors,
    )
    from lib.auth import load_auth_context  # type: ignore[import]
    from lib.capability_scope import connector_eligibility
    from lib.retry import with_retry  # type: ignore[import]

    cfg = load_connectors_config()
    connectors = _enabled_connectors(cfg, source_filter)
    records: list[dict] = []

    for conn in connectors:
        if len(records) >= max_results:
            break

        name = conn["name"]
        handler_path = conn.get("fetch", {}).get("handler", "")
        if not handler_path:
            continue

        current = next(
            (item for item in _normalize_connectors(load_connectors_config())
             if item.get("name") == name),
            None,
        )
        if current is None or current != conn:
            continue
        handler_identity, decision = connector_eligibility(
            current,
            name=name,
            host=platform.system(),
            handler=handler_path,
            surface="personal",
            operation="fetch",
        )
        if decision.status != "available":
            continue

        try:
            handler = _load_handler(handler_identity)
            latest = next(
                (item for item in _normalize_connectors(load_connectors_config())
                 if item.get("name") == name),
                None,
            )
            if latest is None or latest != current:
                continue
            _, auth_decision = connector_eligibility(
                latest,
                name=name,
                host=platform.system(),
                handler=handler_path,
                surface="personal",
                operation="fetch",
            )
            if auth_decision.status != "available":
                continue
            auth_ctx = load_auth_context(latest)
        except Exception as exc:
            _log.warning("connector_load_failed name=%s error=%s", name, exc)
            continue

        fetch_cfg = conn.get("fetch", {})
        extra_kw: dict[str, Any] = {
            k: v for k, v in fetch_cfg.items() if k not in ("handler", "max_results")
        }
        cap = min(
            max_results - len(records),
            fetch_cfg.get("max_results", max_results),
        )
        retry_cfg = conn.get("retry", {})

        def _do(
            _h=handler, _s=since, _m=cap,
            _a=auth_ctx, _t=name, _kw=extra_kw,
        ) -> list[dict]:
            return list(_h.fetch(since=_s, max_results=_m, auth_context=_a,
                                 source_tag=_t, **_kw))

        try:
            batch: list[dict] = with_retry(
                _do,
                max_retries=retry_cfg.get("max_attempts", 3),
                base_delay=retry_cfg.get("base_delay_seconds", 1.0),
                backoff_mult=retry_cfg.get("backoff_multiplier", 2.0),
                max_delay=retry_cfg.get("max_delay_seconds", 30.0),
                context=f"mcp.{name}",
                label=name,
            )
            records.extend(batch)
        except Exception as exc:
            _log.warning("connector_fetch_failed name=%s error=%s", name, exc)
            continue

    return records


# ===========================================================================
# Phase F1 — Read-only tools
# ===========================================================================

@mcp.tool()
def artha_fetch_data(
    since: str,
    source: str | None = None,
    max_results: int = 200,
) -> str:
    """Return a fixed denial until trusted personal source classification is available."""
    return json.dumps({"error": "personal source classification unavailable"})


@mcp.tool()
def artha_health_check(
    source: str | None = None,
    connected: bool = False,
) -> str:
    """Run local health, or a scoped connected check when explicitly requested.

    Args:
        source: Connector name required for an explicit connected check.
        connected: Allow a scoped provider health check when true.

    Returns JSON object mapping connector name → {healthy: bool, error?: str}.
    """
    if not connected:
        try:
            from detect_environment import detect_cached

            manifest = detect_cached(skip_network=True, passive=True)
            return json.dumps({
                "mode": "local",
                "write_authorized": False,
                "environment": manifest.environment,
                "capabilities": manifest.capabilities,
                "degradations": manifest.degradations,
                "connectivity": "unknown",
            })
        except Exception:
            return json.dumps({"error": "local health unavailable"})
    if source is None or not isinstance(source, str) or not source.strip():
        return json.dumps({
            "error": "connected health requires an explicit source",
            "status": "authorization_required",
        })
    source = source.strip()

    rejection = _check_rate_limit("artha_health_check")
    if rejection:
        return rejection
    params: dict[str, Any] = {"source": source}
    try:
        from pipeline import (  # type: ignore[import]
            _resolve_health_deadline,
            _run_health_stage_bounded,
            load_connectors_config,
            _normalize_connectors,
        )
        from lib.capability_scope import connector_eligibility

        cfg = load_connectors_config()
        conn = next(
            (
                item
                for item in _normalize_connectors(cfg)
                if item.get("name") == source
            ),
            None,
        )
        if conn is None:
            return json.dumps({
                source: {
                    "healthy": None,
                    "status": "unknown",
                    "error": "connector is not configured",
                }
            })
        health_cfg = conn.get("health_check") or {}
        handler_path = (
            health_cfg.get("handler")
            or conn.get("fetch", {}).get("handler", "")
        )
        if not handler_path:
            return json.dumps({
                source: {"healthy": None, "error": "no handler defined"}
            })
        _handler_identity, decision = connector_eligibility(
            conn,
            name=source,
            host=platform.system(),
            handler=handler_path,
            surface="personal",
            operation="health",
        )
        if decision.status != "available":
            return json.dumps({
                source: {
                    "healthy": None,
                    "status": decision.status,
                    "error": decision.reason,
                }
            })
        if not health_cfg.get("non_refreshing_auth", False):
            return json.dumps({
                source: {
                    "healthy": None,
                    "error": "non-refreshing credential support unavailable",
                }
            })
        deadline = _resolve_health_deadline(None)
        if deadline is None:
            out = {
                source: {
                    "healthy": None,
                    "error": "invalid shared health deadline",
                }
            }
        else:
            healthy, error = _run_health_stage_bounded(
                conn, _handler_identity, deadline, allow_refresh=False,
            )
            out = {
                source: (
                    {"healthy": healthy}
                    if error is None
                    else {"healthy": False, "error": error}
                )
            }

        _audit("artha_health_check", params, "ok")
        return json.dumps(out, ensure_ascii=False)
    except Exception:
        _audit("artha_health_check", params, "error")
        return json.dumps({"error": "connector health checks unavailable"})


@mcp.tool()
def artha_read_state(domain: str, pii_redact: bool = True) -> str:
    """Return a fixed denial until trusted personal State classification is available."""
    return json.dumps({"error": "personal State classification unavailable"})


@mcp.tool()
def artha_pii_scan(text: str) -> str:
    """Scan text for PII patterns without modifying it.

    Args:
        text: Text to scan.

    Returns JSON: {"found": bool, "types": {type_name: count}}.
    """
    rejection = _check_rate_limit("artha_pii_scan")
    if rejection:
        return rejection
    params: dict[str, Any] = {"text_length": len(text)}
    if len(text) > 100_000:
        return json.dumps({"error": "input exceeds the configured limit"})
    try:
        from pii_guard import scan  # type: ignore[import]
        found, type_counts = scan(text)
        _audit("artha_pii_scan", params, f"ok:found={found}")
        return json.dumps({"found": found, "types": type_counts})
    except Exception:
        _audit("artha_pii_scan", params, "error")
        return json.dumps({"error": "PII scanner unavailable"})


@mcp.tool()
def artha_preflight(
    quiet: bool = True,
    read_only: bool = True,
    source: str | None = None,
) -> str:
    """Run pre-catch-up health gate checks.

    Args:
        quiet: Reduce output and skip optional connected checks.
        read_only: Use local observations only and never write audit records.
        source: Connector name required for an operational preflight.

    Returns JSON array of check results:
        [{name, severity, passed, message, fix_hint?}]
    """
    source = source.strip() if isinstance(source, str) else ""
    if not read_only and not source:
        return json.dumps({
            "error": "operational preflight requires an explicit source",
            "status": "authorization_required",
        })
    params: dict[str, Any] = {"quiet": quiet, "read_only": read_only}
    if source:
        params["source"] = source
    rejection = None
    if not read_only:
        rejection = _check_rate_limit("artha_preflight")
        if rejection:
            return rejection
    try:
        from preflight import run_preflight  # type: ignore[import]
        scoped = bool(source)
        connected = scoped and not read_only
        run_kwargs: dict[str, Any] = {
            "read_only": True if scoped else read_only,
            "quiet": quiet,
        }
        if connected:
            run_kwargs["connected"] = True
        if source:
            run_kwargs["source_filter"] = [source]
        results = run_preflight(**run_kwargs)
        out = []
        for r in results:
            item: dict[str, Any] = {
                "name": r.name,
                "severity": r.severity,
                "passed": r.passed,
                "message": r.message,
                "status": (
                    getattr(r, "status", "")
                    or ("verified" if r.passed else "failed")
                ),
                "reason": getattr(r, "reason", "") or r.message,
                "observed_at": getattr(r, "observed_at", None),
            }
            if r.fix_hint:
                item["fix_hint"] = r.fix_hint
            out.append(item)
        failed_count = sum(1 for r in results if not r.passed)
        if not read_only and not scoped:
            _audit("artha_preflight", params, f"ok:{failed_count}_failed")
        return json.dumps(out, ensure_ascii=False)
    except Exception:
        if not read_only and not bool(source):
            _audit("artha_preflight", params, "error")
        return json.dumps({"error": "preflight unavailable"})


@mcp.tool()
def artha_list_connectors() -> str:
    """List all configured connectors with name, type, enabled status, and handler.

    Returns JSON array of connector descriptors.
    """
    try:
        from pipeline import load_connectors_config  # type: ignore[import]
        cfg = load_connectors_config(allow_unknown=True)
        from lib.capability_scope import resolve_capability

        raw = cfg.get("connectors", [])
        if isinstance(raw, list):
            connectors = raw
        elif isinstance(raw, dict):
            connectors = [
                {"name": name, **entry}
                for name, entry in raw.items()
                if isinstance(entry, dict)
            ]
        else:
            connectors = []
        out = []
        for c in connectors:
            decision = resolve_capability(
                c, kind="connector", name=c["name"], host=platform.system()
            )
            if decision.surface != "personal":
                continue
            item: dict[str, Any] = {
                "name": c["name"],
                "type": c.get("type", ""),
                "enabled": c.get("enabled", True),
                "handler": c.get("fetch", {}).get("handler", ""),
            }
            if "mcp" in c:
                item["mcp"] = c["mcp"]
            out.append(item)
        return json.dumps(out, ensure_ascii=False)
    except Exception:
        return json.dumps({"error": "connector discovery unavailable"})


@mcp.tool()
def artha_run_skills(skill_name: str | None = None) -> str:
    """Return a fixed denial until every skill has a reviewed capability."""
    _audit("artha_run_skills", {"skill_name": skill_name}, "denied:capability_held")
    return json.dumps({"error": "skill execution is held"})


# ===========================================================================
# Phase F2 — inert legacy effect previews (no queue write or execution)
# ===========================================================================

def artha_write_state(
    domain: str,
    content: str,
    approved: bool = False,
) -> str:
    """Return a fixed denial until trusted personal State classification is available."""
    return json.dumps({"error": "personal State classification unavailable"})


@mcp.tool()
def artha_send_email(
    to: str,
    subject: str,
    body: str,
    approved: bool = False,
    archive: bool = False,
) -> str:
    """Refuse held email while preserving the legacy tool signature.

    Args:
        to:       Recipient email address(es), comma-separated.
        subject:  Subject line.
        body:     Plain-text body.
        approved: Retained only for caller compatibility; it grants no MCP effect.
        archive: Retained for caller compatibility; no archive write occurs.

    MCP never enqueues or executes this effect.
    """
    return json.dumps({"status": "error", "error": "EMAIL_SEND_HELD", "archived": False})


@mcp.tool()
def artha_todo_sync(
    approved: bool = False,
    dry_run: bool = False,
) -> str:
    """Return an inert To Do sync preview; MCP never enqueues or executes it.

    Args:
        approved: Retained only for caller compatibility; it grants no MCP effect.
        dry_run: Retained in the preview payload; previewing never contacts a provider.

    This preview is inert and has no apply path.
    """
    _audit("artha_todo_sync", {"dry_run": dry_run}, "preview")
    return json.dumps({
        "status": "preview",
        "action_type": "todo_sync",
        "effect": "none",
        "payload": {"dry_run": dry_run},
    })


# ===========================================================================
# Knowledge Graph tools
# ===========================================================================

@mcp.tool()
def artha_kb_query(
    entity_id: str,
    token_budget: int = 950,
) -> str:
    """Return a fixed denial because no authorized MCP viewer is available.

    Args:
        entity_id: The stable entity ID (e.g. 'example-entity').
        token_budget: Approximate token limit for the returned context block.
    """
    _audit("artha_kb_query", {}, "denied:viewer_unavailable")
    return json.dumps({"error": "knowledge graph read authorization unavailable"})


@mcp.tool()
def artha_kb_context(
    entity_name: str,
    depth: int = 2,
    token_budget: int = 950,
) -> str:
    """Return a fixed denial because no authorized MCP viewer is available.

    Args:
        entity_name: Human-readable name to search for (case-insensitive).
        depth: BFS hop depth (1–3 recommended).
        token_budget: Approximate token limit for the returned context block.
    """
    _audit("artha_kb_context", {}, "denied:viewer_unavailable")
    return json.dumps({"error": "knowledge graph read authorization unavailable"})


@mcp.tool()
def artha_kb_search(
    query: str,
    domain: str = "",
    limit: int = 10,
) -> str:
    """Return a fixed denial because no authorized MCP viewer is available.

    Args:
        query: Search terms (FTS5 — supports phrase and prefix queries).
        domain: Filter results to this domain (leave empty for all domains).
        limit: Maximum results to return.
    """
    _audit("artha_kb_search", {}, "denied:viewer_unavailable")
    return json.dumps({"error": "knowledge graph read authorization unavailable"})


@mcp.tool()
def artha_kb_recent_changes(
    domain: str = "",
    days: int = 30,
) -> str:
    """Return a fixed denial because no authorized MCP viewer is available.

    Args:
        domain: Filter to a specific domain (empty = all).
        days: Look-back window in days.
    """
    _audit("artha_kb_recent_changes", {}, "denied:viewer_unavailable")
    return json.dumps({"error": "knowledge graph read authorization unavailable"})


@mcp.tool()
def artha_kb_stale(
    domain: str = "",
) -> str:
    """Return a fixed denial because no authorized MCP viewer is available.

    Args:
        domain: Filter to a specific domain (empty = all).
    """
    _audit("artha_kb_stale", {}, "denied:viewer_unavailable")
    return json.dumps({"error": "knowledge graph read authorization unavailable"})


@mcp.tool()
def artha_kb_global(
    question: str,
    max_tokens: int = 800,
) -> str:
    """Return a fixed denial because no authorized MCP viewer is available.

    No question, token budget or result is processed.
    """
    _audit("artha_kb_global", {}, "denied:viewer_unavailable")
    return json.dumps({"error": "knowledge graph read authorization unavailable"})


@mcp.tool()
def artha_kb_episodes(
    entity_mentions: str = "",
    since_days: int = 30,
) -> str:
    """Return a fixed denial because no authorized MCP viewer is available.

    Args:
        entity_mentions: Optional comma-separated entity IDs to filter by.
        since_days: How many days back to look.
    """
    _audit("artha_kb_episodes", {}, "denied:viewer_unavailable")
    return json.dumps({"error": "knowledge graph read authorization unavailable"})


# ===========================================================================
# Entry point
# ===========================================================================
if __name__ == "__main__":
    mcp.run(transport="stdio")
