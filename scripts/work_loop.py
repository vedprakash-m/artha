"""
scripts/work_loop.py — Work Operating Loop (§8.5).

Implements the 7-stage Work OS execution loop:
  work-preflight → work-fetch → work-process → work-reason
  → work-finalize → work-audit → work-learn

Three execution paths (§3.8, §21.1):
  - READ PATH  (normal /work commands): reads state/work/*.md — no network I/O.
  - REFRESH PATH — BACKGROUND_AGENT (optional on Windows): delegates to a configured agent.
  - REFRESH PATH — DIRECT (fallback): runs connectors via pipeline.py.

Runtime selection (§21.1):
  If configured and available on Windows, /work refresh delegates to the
  background agent.
  When Background agent is unavailable, the system falls back to direct connector
  execution with Graph-first providers.

Usage (library):
  from scripts.work_loop import WorkLoop, LoopMode

  # Fast read path (for /work, /work pulse, /work prep, etc.)
  loop = WorkLoop(mode=LoopMode.READ)
  summary = loop.run()

  # Live refresh path (/work refresh) — auto-selects Background agent or direct
  loop = WorkLoop(mode=LoopMode.REFRESH)
  summary = loop.run()

Usage (CLI):
  python scripts/work_loop.py --mode refresh
  python scripts/work_loop.py --mode read --quiet
"""
from __future__ import annotations

import json
import os
import argparse
import logging
import platform
import re
import shutil
import stat
import sys
import time
import threading
import contextvars
import math
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass, field
from datetime import datetime, timezone, timedelta
from enum import Enum
from fnmatch import fnmatchcase
from pathlib import Path
from typing import Any, Optional
from unicodedata import category

from lib import work_publication
from lib.private_overrides import private_override
from lib.bounded_process import (
    BoundedProcessCleanupError,
    BoundedProcessTimeoutExpired,
    run_bounded,
)
from work.identifiers import background_agent_id, knowledge_hub_id, knowledge_hub_server

# ---------------------------------------------------------------------------
# Constants
# ---------------------------------------------------------------------------

_REPO_ROOT = Path(__file__).resolve().parent.parent
_WORK_STATE_DIR = _REPO_ROOT / "state" / "work"
_BRIDGE_DIR = _REPO_ROOT / "state" / "bridge"
_TMP_DIR = _REPO_ROOT / "tmp"
_AUDIT_FILE = _WORK_STATE_DIR / "work-audit.md"
_SUMMARY_FILE = _WORK_STATE_DIR / "work-summary.md"
_METRICS_FILE = _WORK_STATE_DIR / "eval" / "work-metrics.json"

_DEFAULT_STALENESS_HOURS = 18
_DEFAULT_PROVIDER_TIMEOUT_SEC = 120  # a cold Classic Outlook or a first Azure token needs more than 60
_REQUIRED_REFRESH_DOMAINS = ("calendar", "comms", "projects")
_BACKGROUND_AGENT_DISCOVERY_TIMEOUT_SEC = 20
_BACKGROUND_AGENT_TRACKER_FILE: Path | None = None
_BACKGROUND_AGENT_TRACKER_HISTORY_MAX = 10

# Per-provider timeout budget (seconds).  Right-sized so a slow provider
# doesn't starve others when running in parallel.
_PROVIDER_TIMEOUTS: dict[str, int] = {
    "background_agent":           480,  # Allow for multiple sequential provider queries.
    "workiq_bridge":    90,
    "kusto_metrics":    15,   # KQL is fast; 15s is generous
    "ado_workitems":    60,   # REST API over az CLI token; the first token can take over 15s
    "msgraph_calendar": 20,
    "msgraph_email":    20,
    "outlookctl_bridge": 75,  # Classic Outlook may have to start first.
    "outlookctl_mail": 110,
}

# Windows process creation flag for clean subprocess group cleanup.
def _background_agent_poison_path() -> Path:
    from catchup_core.session_lock import default_installation_dir  # noqa: PLC0415
    return default_installation_dir() / f"work-{background_agent_id()}-unverified.json"


def _background_agent_tracker_path() -> Path:
    return _BACKGROUND_AGENT_TRACKER_FILE or _WORK_STATE_DIR / f".{background_agent_id()}_tracker.json"


def _knowledge_hub_audit_pattern() -> str:
    return f".{knowledge_hub_id()}_audit_*.json"


def _pid_running(pid: int) -> bool:
    if sys.platform == "win32":
        import ctypes  # noqa: PLC0415
        from ctypes import wintypes  # noqa: PLC0415
        kernel = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
        kernel.OpenProcess.restype = wintypes.HANDLE
        kernel.GetExitCodeProcess.argtypes = [wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD)]
        kernel.GetExitCodeProcess.restype = wintypes.BOOL
        handle = kernel.OpenProcess(0x1000, False, pid)
        if not handle:
            # Access denied means the process exists; only an absent pid is gone.
            return ctypes.get_last_error() != 87
        try:
            code = wintypes.DWORD()
            return not kernel.GetExitCodeProcess(handle, ctypes.byref(code)) or code.value == 259
        finally:
            kernel.CloseHandle(handle)
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except OSError:
        return True
    return True


_BACKGROUND_AGENT_COMMAND: tuple[str, ...] = ()
# Background agent may outlive the direct-provider deadline by this long before it is cancelled.
_BACKGROUND_AGENT_GRACE_SEC = 30.0
_BACKGROUND_AGENT_STOP_MARGIN_SEC = 15.0

log = logging.getLogger("artha.work_loop")


def _background_agent_command() -> tuple[str, ...]:
    if _BACKGROUND_AGENT_COMMAND:
        return _BACKGROUND_AGENT_COMMAND
    command = private_override("work_background_agent_command", "")
    return (command.strip(),) if isinstance(command, str) and command.strip() else ()


# ---------------------------------------------------------------------------
# DC-3 Reflect Audit Gate — snapshot / restore helpers
# These are standalone module-level functions, NOT part of WorkLoop.
# Called by the agent reflect protocol before and after state-file writes.
# Config: config/guardrails.yaml → audit_gate
# ---------------------------------------------------------------------------

_REFLECT_SNAPSHOT_BASE = _REPO_ROOT / "tmp" / "reflect-snapshots"

_REFLECT_STATE_FILES: list[Path] = [
    _WORK_STATE_DIR / "work-accomplishments.md",
    _WORK_STATE_DIR / "work-open-items.md",
    _WORK_STATE_DIR / "ops-dashboard.md",
    _WORK_STATE_DIR / "reflect-current.md",
    _WORK_STATE_DIR / "reflect-history.md",
    _WORK_STATE_DIR / "work-summary.md",
]


def snapshot_reflect_files(timestamp: str | None = None) -> Path:
    """Pre-write snapshot for DC-3 audit gate.

    Call this before the first state-file write in a reflect run.
    Returns the snapshot directory path (to pass to restore/cleanup later).

    Args:
        timestamp: Optional YYYYMMDD-HHMMSS string. Defaults to current UTC time.

    Returns:
        Path to the timestamped directory under tmp/reflect-snapshots/.
    """
    work_publication.refuse_unmediated("DC-3 reflect snapshot (agent reflect copies and rewrites state/work directly)")
    ts = timestamp or datetime.now(timezone.utc).strftime("%Y%m%d-%H%M%S")
    snap_dir = _REFLECT_SNAPSHOT_BASE / ts
    snap_dir.mkdir(parents=True, exist_ok=True)
    for src in _REFLECT_STATE_FILES:
        if src.exists():
            shutil.copy2(src, snap_dir / src.name)
    log.info("DC-3 snapshot created: %s (%d files)", snap_dir, len(list(snap_dir.iterdir())))
    return snap_dir


def restore_reflect_snapshot(snapshot_dir: Path) -> None:
    """Restore state files from a snapshot after audit gate failure.

    Args:
        snapshot_dir: Path returned by snapshot_reflect_files().
    """
    work_publication.refuse_unmediated("DC-3 reflect restore (copies snapshots into state/work directly)")
    restored = 0
    for snap_file in snapshot_dir.iterdir():
        original = _WORK_STATE_DIR / snap_file.name
        shutil.copy2(snap_file, original)
        restored += 1
    log.warning("DC-3 rollback: restored %d files from %s", restored, snapshot_dir)


def cleanup_reflect_snapshot(snapshot_dir: Path) -> None:
    """Delete snapshot directory after a successful audit pass.

    Args:
        snapshot_dir: Path returned by snapshot_reflect_files().
    """
    shutil.rmtree(snapshot_dir, ignore_errors=True)
    log.info("DC-3 snapshot cleaned up: %s", snapshot_dir)





def _legacy_append_audit(line: str) -> None:
    try:
        _AUDIT_FILE.parent.mkdir(parents=True, exist_ok=True)
        with _AUDIT_FILE.open("a", encoding="utf-8") as fh:
            fh.write(line)
    except OSError as exc:
        log.warning("mcp_hybrid_audit_write_failed error=%s", exc)


# ---------------------------------------------------------------------------
# Types
# ---------------------------------------------------------------------------

class LoopMode(str, Enum):
    READ    = "read"     # reads pre-computed state only (§3.8 background-first)
    REFRESH = "refresh"  # full loop with live provider calls (/work refresh)


@dataclass
class ProviderAvailability:
    """Result of work-preflight stage."""
    background_agent:  bool = False
    background_agent_agent: str = ""
    workiq:  bool = False
    graph:   bool = False
    ado:     bool = False
    outlook: bool = False
    kusto:   bool = False
    m365_mcp: bool = False   # F4: direct M365 MCP servers (m365-mail/calendar/teams/me)
    knowledge_hub_mcp: bool = False  # F25: engineering knowledge enrichment via MCP

    @property
    def any_available(self) -> bool:
        return any([self.background_agent, self.workiq, self.graph, self.ado, self.outlook, self.kusto, self.m365_mcp, self.knowledge_hub_mcp])

    @property
    def names(self) -> list[str]:
        available = []
        if self.background_agent:    available.append(f"{background_agent_id()}({self.background_agent_agent})")
        if self.workiq:    available.append("workiq")
        if self.graph:     available.append("graph")
        if self.ado:       available.append("ado")
        if self.outlook:   available.append("outlook")
        if self.kusto:     available.append("kusto")
        if self.m365_mcp:  available.append("m365_mcp")
        if self.knowledge_hub_mcp: available.append(f"{knowledge_hub_id()}_mcp")
        return available


@dataclass
class LoopResult:
    """
    Aggregated result of a Work Operating Loop run.
    Passed to command handlers to produce user-visible output.
    """
    mode: LoopMode
    run_id: str
    started_at: str
    finished_at: Optional[str] = None
    providers: ProviderAvailability = field(default_factory=ProviderAvailability)
    state_freshness_hours: Optional[float] = None
    is_stale: bool = True
    degraded_providers: list[str] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)
    # Skipped records: shown to the owner, but the refresh still counts
    warnings: list[str] = field(default_factory=list)
    # Required domains Outlook left unrefreshed, its queries that timed out, and failures with no error message
    outlook_omitted: set[str] = field(default_factory=set)
    outlook_timeouts: set[str] = field(default_factory=set)
    failed_sources: list[str] = field(default_factory=list)
    stages_completed: list[str] = field(default_factory=list)
    # Same-refresh WorkIQ display blocks and gaps; held in memory only
    workiq_blocks: list[Any] = field(default_factory=list)
    workiq_gaps: list[str] = field(default_factory=list)
    # Synthesized state for command output
    summary: dict[str, Any] = field(default_factory=dict)
    # Per-domain freshness (domain_name → hours since last update)
    domain_freshness: dict[str, Optional[float]] = field(default_factory=dict)
    domains_refreshed: list[str] = field(default_factory=list)

    @property
    def freshness_footer(self) -> str:
        """Returns the §3.8 data freshness footer line for command output."""
        required = ("calendar", "comms", "projects")
        hours = (max(self.domain_freshness[name] for name in required)
                 if all(isinstance(self.domain_freshness.get(name), (int, float)) for name in required)
                 else self.state_freshness_hours)
        if hours is None:
            age_str = "unknown"
        elif hours < 1:
            age_str = f"{int(hours * 60)}m ago"
        else:
            age_str = f"{hours:.1f}h ago"

        providers_str = ", ".join(self.providers.names) if self.providers.names else "cached only"
        degraded_str = ""
        if self.degraded_providers:
            degraded_str = f" | degraded: {', '.join(self.degraded_providers)}"

        stale_warning = ""
        if self.is_stale and hours is not None and hours > _DEFAULT_STALENESS_HOURS:
            stale_warning = "\n⚠ Work data is stale — run `/work refresh` or check `/work health`"
        elif self.is_stale and hours is None:
            stale_warning = "\n⚠ Work data is stale — run `/work refresh` or check `/work health`"

        return f"_Data freshness: last refresh {age_str} | providers: {providers_str}{degraded_str}_{stale_warning}"

    @property
    def freshness_table(self) -> str:
        """Returns a per-domain freshness table for briefing output (v2.8)."""
        if not self.domain_freshness:
            return ""
        lines = ["📊 **Data Sources**"]
        for domain, hours in sorted(self.domain_freshness.items()):
            if hours is None:
                icon = "❌"
                age = "no data"
            elif hours < 1:
                icon = "✅"
                age = f"{int(hours * 60)}m ago"
            elif hours <= _DEFAULT_STALENESS_HOURS:
                icon = "✅"
                age = f"{hours:.1f}h ago"
            else:
                icon = "⚠️"
                age = f"{hours:.0f}h ago (stale)"
            lines.append(f"  {icon} {domain}: {age}")
        degraded = [p for p in self.degraded_providers if p not in ("kusto_partial",)]
        if degraded:
            for p in degraded:
                lines.append(f"  ❌ {p}: failed")
        return "\n".join(lines)


def _optional_provider(name: str) -> str | None:
    agent = background_agent_id()
    hub = knowledge_hub_id()
    if re.fullmatch(rf"{re.escape(agent)}(?:\([^)]*\))?", name):
        return agent
    if name in {hub, f"{hub}_mcp", f"{hub}_manager"}:
        return hub
    return None


def _optional_error(error: str) -> tuple[str, str] | None:
    provider, separator, reason = error.partition(":")
    optional = _optional_provider(provider.strip())
    if not separator or not optional:
        return None
    if optional == background_agent_id() and any(marker in error.lower() for marker in (
        "writer not verified stopped", "process cleanup unverified", "modified work-projects",
        "refus", "fence", "isolation_violation",
    )):
        return None
    return optional, reason.strip()


def _refresh_failed(result: LoopResult) -> bool:
    if any(_optional_error(error) is None for error in result.errors):
        return True
    if any(_optional_provider(provider) is None for provider in result.degraded_providers):
        return True
    if not set(_REQUIRED_REFRESH_DOMAINS).issubset(result.domains_refreshed):
        return True
    return any(
        domain in result.domain_freshness
        and (result.domain_freshness[domain] is None
             or result.domain_freshness[domain] > _DEFAULT_STALENESS_HOURS)
        for domain in _REQUIRED_REFRESH_DOMAINS
    )


def _refresh_exit_code(result: LoopResult) -> int:
    """0 complete; 3 the only failure is Outlook and what depends on it; 1 failed."""
    omitted = result.outlook_omitted
    required = set(_REQUIRED_REFRESH_DOMAINS)
    if not _refresh_failed(result) and not result.failed_sources:
        return 0
    timed_out = result.outlook_timeouts
    if (
        (omitted or timed_out)
        and not result.failed_sources
        and result.domains_refreshed
        and all(_optional_error(error) is not None or error.partition(":")[0] in timed_out
                for error in result.errors)
        and all(_optional_provider(provider) is not None or provider in timed_out
                for provider in result.degraded_providers)
        and required - set(result.domains_refreshed) <= omitted
        and all(
            result.domain_freshness[domain] is not None
            and result.domain_freshness[domain] <= _DEFAULT_STALENESS_HOURS
            for domain in required - omitted if domain in result.domain_freshness
        )
    ):
        return 3
    return 1


def _refresh_warnings(result: LoopResult) -> list[str]:
    optional_errors: dict[str, list[str]] = {}
    for error in result.errors:
        match = _optional_error(error)
        if match:
            provider, reason = match
            optional_errors.setdefault(provider, []).append(reason)
    providers = dict.fromkeys(
        optional for provider in result.degraded_providers if (optional := _optional_provider(provider))
    )
    providers.update({provider: None for provider in optional_errors})
    warnings = []
    for provider in providers:
        reasons = optional_errors.get(provider, [])
        if not reasons and any(error.startswith(provider) for error in result.errors):
            continue
        reason = next((reason for reason in reasons if "timeout" in reason.lower()), None)
        if reason is not None:
            reason = "timeout"
        else:
            reason = reasons[0] if reasons else "failed"
        warnings.append(f"⚠ optional provider degraded: {provider.replace('_', ' ')} ({reason})")
    for provider in result.degraded_providers:
        if _optional_provider(provider) is None and not any(provider in error for error in result.errors):
            warnings.append(f"⚠  {provider}: failed")
    return warnings


# ---------------------------------------------------------------------------
# Stage implementations
# ---------------------------------------------------------------------------

def _milestone_month(item: dict[str, Any]) -> str:
    """YYYY-MM of an ADO change date; a time without a zone is read in the profile zone."""
    from lib.calendar_time import aware_source_date  # noqa: PLC0415
    source = item.get("changed_date_iso") or item.get("date_iso") or item.get("changed_date")
    changed_at = aware_source_date(source)
    if changed_at is None:
        from lib.calendar_time import configured_owner_zone  # noqa: PLC0415
        from lib.config_loader import load_config  # noqa: PLC0415
        try:
            naive = datetime.fromisoformat(str(source or ""))
        except ValueError:
            raise ValueError(f"missing or unreadable change date {str(source)[:40]!r}") from None
        location = load_config("user_profile").get("location") or {}
        changed_at = naive.replace(tzinfo=configured_owner_zone(location.get("timezone"))[0])
    return changed_at.strftime("%Y-%m")


class WorkLoop:
    """
    Work Operating Loop (§8.5).

    Instantiate with a LoopMode, call run(), receive a LoopResult.
    The loop is designed to never raise — all errors are captured in
    result.errors and result.degraded_providers.
    """

    def __init__(
        self,
        mode: LoopMode = LoopMode.READ,
        staleness_threshold_hours: int = _DEFAULT_STALENESS_HOURS,
        provider_timeout_sec: Optional[int] = None,
    ) -> None:
        self.mode = mode
        self.staleness_threshold_hours = staleness_threshold_hours
        # Read module-level constant at call time so tests can patch it.
        self.provider_timeout_sec = (
            provider_timeout_sec
            if provider_timeout_sec is not None
            else _DEFAULT_PROVIDER_TIMEOUT_SEC
        )
        self._start_ts = datetime.now(timezone.utc)
        self._result = LoopResult(
            mode=mode,
            run_id=self._start_ts.strftime("%Y%m%dT%H%M%SZ"),
            started_at=self._start_ts.isoformat(),
        )
        # Connector data collected during REFRESH path (keyed by connector name)
        # Used by _stage_process to call domain writers.
        self._connector_data: dict[str, list[dict[str, Any]]] = {}
        # [mcp-hybrid] events buffered for audit (§4.3) — flushed in _stage_audit
        self._mcp_hybrid_events: list[dict] = []
        self._mail_deadline: float | None = None
        self._mail_timeout = _PROVIDER_TIMEOUTS["outlookctl_mail"]
        self._mail_timeout_override = provider_timeout_sec
        self._background_agent_attempted = False
        self._background_agent_started_at: float | None = None
        self._background_agent_outcome: str | None = None
        self._background_agent_error = ""
        self._background_agent_deadline: float | None = None
        self._background_agent_writer_unverified = False
        self._refresh_policy_blocked = False
        self._projects_snapshot: str | None = None
        self._background_agent_projects_violation = False
        self._fetch_deadline: float | None = None
        self._outlook_fix = ""
        self._outlook_skipped_domains: set[str] = set()

    def run(self) -> LoopResult:
        """Execute the loop under the shared installation fence and return the result.

        The fence is held for the whole run because every stage, including audit and learn, writes state/work.
        While a checkpoint is being captured, or in a restored installation, nothing runs and nothing is written.
        """
        from catchup_core.session_lock import SessionBusy, writer_fence  # noqa: PLC0415
        try:
            with writer_fence(_WORK_STATE_DIR), work_publication.session():
                return self._run_fenced()
        except SessionBusy as exc:
            self._result.errors.append(f"refused by the installation fence: {exc}")
            self._result.finished_at = datetime.now(timezone.utc).isoformat()
            return self._result
        except work_publication.WorkPublicationBlocked as exc:
            self._result.errors.append(f"refused by Work publication: {exc}")
            self._result.finished_at = datetime.now(timezone.utc).isoformat()
            return self._result

    def _run_fenced(self) -> LoopResult:
        if self.mode == LoopMode.REFRESH:
            from foundation import get_config
            from lib.private_overrides import read_work_redaction_policy

            try:
                read_work_redaction_policy(get_config()["CONFIG_DIR"])
            except ValueError:
                self._refresh_policy_blocked = True
                self._result.errors.append("privacy.redact_keywords is missing in config/user_profile.yaml")
                self._result.finished_at = datetime.now(timezone.utc).isoformat()
                return self._result

        reason = self._background_agent_poison_reason()
        if reason:
            # An earlier Background agent may still be writing: nothing, including audit, may write state/work.
            self._background_agent_writer_unverified = True
            self._result.errors.append(reason)
            self._result.finished_at = datetime.now(timezone.utc).isoformat()
            return self._result
        t0 = time.monotonic()
        stage_timings: dict[str, float] = {}
        stage_name = "preflight"
        try:
            for stage_name, stage_fn in [
                ("preflight", self._stage_preflight),
                ("fetch",     self._stage_fetch),
                ("process",   self._stage_process),
                ("reason",    self._stage_reason),
                ("finalize",  self._stage_finalize),
            ]:
                ts = time.monotonic()
                stage_fn()
                stage_timings[stage_name] = time.monotonic() - ts
        except Exception as exc:  # pragma: no cover
            log.exception("Work Operating Loop encountered unexpected error: %s", exc)
            self._result.errors.append(f"{stage_name}: {exc}")
        finally:
            # Background agent writes state/work directly: it must be stopped before audit and before the fence is released.
            if not self._stop_background_agent():
                self._background_agent_writer_unverified = True
                self._note_background_agent_unverified()
                self._poison_background_agent_fence()
            self._result.finished_at = datetime.now(timezone.utc).isoformat()
            if not self._background_agent_writer_unverified:
                elapsed = time.monotonic() - t0
                self._stage_audit(elapsed_sec=elapsed, stage_timings=stage_timings)
                # work-learn runs async — fire and forget, non-blocking
                self._stage_learn_async()
        return self._result

    def _poison_background_agent_fence(self) -> None:
        """Record that an Background agent writer may outlive this run; later runs refuse until it is gone.

        The bounded child lives in a kill-on-close Job Object owned by this process, so once this
        process has exited the tree is gone. The marker names this process as the supervisor.
        """
        path = _background_agent_poison_path()
        record = {"supervisor_pid": os.getpid(), "run_id": self._result.run_id,
                  "recorded_at": datetime.now(timezone.utc).isoformat()}
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            tmp = path.with_suffix(".tmp")
            tmp.write_text(json.dumps(record), encoding="utf-8")
            tmp.replace(path)
        except OSError as exc:
            log.error("work-fetch: could not record the Background agent stop failure: %s", exc)

    @staticmethod
    def _background_agent_poison_reason() -> str:
        """Return a refusal reason while a recorded unverified Background agent may still run; clear it once verified."""
        path = _background_agent_poison_path()
        try:
            raw = path.read_text(encoding="utf-8")
        except FileNotFoundError:
            return ""
        except OSError:
            return f"{background_agent_id()} writer not verified stopped; fence marker unreadable"
        try:
            pid = json.loads(raw)["supervisor_pid"]
            if isinstance(pid, bool) or not isinstance(pid, int) or pid <= 0:
                raise ValueError(pid)
        except (ValueError, KeyError, TypeError):
            return f"{background_agent_id()} writer not verified stopped; fence marker unreadable"
        if _pid_running(pid):
            return f"{background_agent_id()} writer not verified stopped; supervisor process {pid} is still running"
        try:
            path.unlink()
        except OSError:
            return f"{background_agent_id()} writer not verified stopped; fence marker could not be cleared"
        return ""

    # -----------------------------------------------------------------------
    # Stage 1 — work-preflight
    # -----------------------------------------------------------------------

    def _stage_preflight(self) -> None:
        """
        Verify connector health, token freshness, cache validity.
        Produces a ProviderAvailability map. Follows §8.4 error protocol.

        Background agent is checked first on Windows. Direct providers remain independent:
        Background agent availability does not prove that its refresh can run or succeed.

        Background agent discovery has its own bounded timeout within the refresh budget.
        """
        if self.mode == LoopMode.REFRESH and self._fetch_deadline is None:
            self._fetch_deadline = time.monotonic() + max(0, self.provider_timeout_sec)
        avail = ProviderAvailability()

        # Platform check — Background agent, WorkIQ, and Outlook bridge are Windows-only
        is_windows = platform.system() == "Windows"

        # Check Background agent first without suppressing independent direct providers.
        if is_windows:
            avail.background_agent, avail.background_agent_agent = self._check_background_agent_available()

        if avail.background_agent:
            # WorkIQ runs in parallel as a fallback: background_agent may
            # time out during a Windows cold start, leaving zero data.
            # When both succeed, domain writers merge/dedup idempotently.
            avail.graph   = self._check_graph_available()
            if is_windows:
                avail.outlook = self._check_outlook_available()
                avail.workiq  = self._check_workiq_available()
            log.debug("Background agent available (%s) — WorkIQ runs in parallel as fallback", avail.background_agent_agent)
        else:
            # Background agent not available — fall back to individual provider checks (§21.1 fallback)
            if is_windows:
                avail.workiq  = self._check_workiq_available()
                avail.outlook = self._check_outlook_available()
            avail.graph = self._check_graph_available()

        avail.ado = self._check_ado_available()

        # Kusto is independent of Background agent — always check.
        avail.kusto = self._check_kusto_available()

        # M365 MCP availability — independent of Graph token check (different token scope)
        avail.m365_mcp = self._check_m365_mcp_available()

        # The engineering knowledge provider manages its own authentication.
        avail.knowledge_hub_mcp = self._check_knowledge_hub_available()

        self._result.providers = avail

        # Compute state file freshness
        self._result.state_freshness_hours = self._compute_state_freshness()
        self._result.is_stale = (
            self._result.state_freshness_hours is None
            or self._result.state_freshness_hours > self.staleness_threshold_hours
        )

        self._result.stages_completed.append("preflight")
        log.debug(
            "Preflight: providers=%s freshness=%.1fh stale=%s",
            avail.names,
            self._result.state_freshness_hours or -1,
            self._result.is_stale,
        )

    def _check_background_agent_available(self) -> tuple[bool, str]:
        """
        Check if Background agent CLI is installed and determine the agent tier (§21.5).

        Returns (available, agent_name). Agent tier is selected based on
        which MCP servers Background agent can reach:
          - WorkIQ or a configured provider → configured agent, if set
          - ado only             → artha-work-enterprise
          - neither              → artha-work (baseline, Background agent still useful for orchestration)
        """
        command = _background_agent_command()
        if not command:
            return False, ""
        try:
            from lib.config_loader import load_config  # noqa: PLC0415
            runtime = (load_config("user_profile").get("work") or {}).get("runtime") or {}
            if runtime.get(f"prefer_{background_agent_id()}") is False:
                return False, ""  # owner setting: the open-ended background agent takes no part
        except Exception as exc:
            log.debug("background_agent_preference_unavailable error=%s", exc)
        try:
            import subprocess
            result = subprocess.run(
                [*command, "--version"],
                capture_output=True, timeout=5
            )
            if result.returncode != 0:
                return False, ""

            # Background agent is installed — determine tier by checking MCP availability.
            # We use a lightweight probe (list available MCPs) instead of
            # invoking the full agent; the shared refresh deadline still caps it.
            # Read as bytes to avoid encoding issues with emoji in Background agent output.
            tier = "artha-work"  # baseline
            try:
                timeout = self._background_agent_discovery_timeout()
                if timeout <= 0:
                    log.warning("background_agent_mcp_list_failed reason=shared refresh deadline exhausted")
                    return True, tier
                mcp_result = subprocess.run(
                    [*command, "mcp", "list"],
                    capture_output=True, timeout=timeout
                )
                if mcp_result.returncode != 0:
                    log.warning("background_agent_mcp_list_failed reason=exit %s", mcp_result.returncode)
                    return True, tier
                mcp_output = mcp_result.stdout.decode("utf-8", errors="replace").lower() if mcp_result.returncode == 0 else ""
                has_ado = "ado" in mcp_output
                has_workiq = "workiq" in mcp_output
                settings = private_override("work_background_agent", {})
                settings = settings if isinstance(settings, dict) else {}
                private_agent = settings.get("agent")
                private_provider = settings.get("probe_provider")
                if isinstance(private_agent, str) and private_agent.strip() and (
                    has_workiq or (
                        isinstance(private_provider, str)
                        and private_provider.strip()
                        and private_provider.strip().lower() in mcp_output
                    )
                ):
                    tier = private_agent.strip()
                elif has_ado:
                    tier = "artha-work-enterprise"
            except subprocess.TimeoutExpired as exc:
                log.warning("background_agent_mcp_list_failed reason=timeout after %ss", exc.timeout)
            except Exception as exc:
                log.warning("background_agent_mcp_list_failed error=%s", exc)
                pass  # MCP list failed — use baseline tier

            return True, tier
        except FileNotFoundError as exc:
            log.warning("background_agent_not_installed error=%s", exc)
            return False, ""
        except Exception as exc:
            log.warning("background_agent_check_failed error=%s", exc)
            return False, ""

    def _background_agent_discovery_timeout(self) -> float:
        from lib.config_loader import load_config  # noqa: PLC0415
        configured = _BACKGROUND_AGENT_DISCOVERY_TIMEOUT_SEC
        try:
            profile = load_config("user_profile")
            work = profile.get("work", {})
            refresh = work.get("refresh", {})
            runtime = work.get("runtime", {})
            key = f"{background_agent_id()}_discovery_timeout_sec"
            value = refresh.get(key, runtime.get(key, work.get(key)))
            if type(value) in (int, float) and math.isfinite(value):
                configured = min(60, max(5, value))
        except Exception:
            pass
        deadline = self._fetch_deadline
        if deadline is not None:
            return max(0.0, min(configured, deadline - time.monotonic()))
        return min(configured, max(0, self.provider_timeout_sec))

    def _check_workiq_available(self) -> bool:
        """Check the existing WorkIQ package without network access or installation."""
        try:
            import subprocess
            from lib.workiq_release import find_npx, WORKIQ_VERSION_PIN
            npx = find_npx()
            if not npx:
                log.debug("workiq_check_failed reason=npx_unavailable")
                return False
            result = subprocess.run(
                [npx, "--offline", "--no-install", f"@microsoft/workiq@{WORKIQ_VERSION_PIN}", "--version"],
                capture_output=True, timeout=10, text=True
            )
            return result.returncode == 0
        except Exception as exc:
            log.debug("workiq_check_failed error=%s", exc)
            return False

    def _check_graph_available(self) -> bool:
        """Check the separate Work OS credential without contacting a provider."""
        return bool(self._load_graph_auth())

    def _check_ado_available(self) -> bool:
        """Check if Azure CLI is installed and logged in."""
        try:
            import subprocess
            result = subprocess.run(
                [shutil.which("az") or "az", "account", "show", "--query", "id", "-o", "tsv"],
                capture_output=True, timeout=5, text=True
            )
            return result.returncode == 0 and bool(result.stdout.strip())
        except Exception as exc:
            log.debug("ado_check_failed error=%s", exc)
            return False

    def _check_outlook_available(self) -> bool:
        """Check if outlookctl bridge is usable (Windows only)."""
        try:
            import subprocess
            result = subprocess.run(
                ["outlookctl", "--version"],
                capture_output=True, timeout=3, text=True
            )
            return result.returncode == 0
        except Exception as exc:
            log.debug("outlook_check_failed error=%s", exc)
            return False

    def _check_kusto_available(self) -> bool:
        """Check if Kusto is reachable via DefaultAzureCredential."""
        try:
            kusto_sources = self._load_kusto_sources()
            if not kusto_sources:
                log.debug("Kusto preflight skipped: no kusto_sources configured")
                return False
            probe = kusto_sources[0]
            probe_table = probe.get("probe_table", "")
            if not probe_table:
                log.debug("Kusto preflight skipped: no probe_table in first kusto source")
                return False
            from kusto_runner import KustoRunner
            runner = KustoRunner()
            rows, _ = runner.execute(
                probe["service_uri"],
                probe["database"],
                f"{probe_table} | take 1",
            )
            return len(rows) >= 0  # even 0 rows = schema accessible
        except Exception as exc:
            log.debug("Kusto preflight failed: %s", exc)
            return False

    def _check_m365_mcp_available(self) -> bool:
        """Stored, unexpired Work-MCP credentials are available; reachability is unverified."""
        return bool(self._work_token('msgraph.work-mcp'))

    def _check_knowledge_hub_available(self) -> bool:
        """Check if the engineering knowledge server is configured.

        Authentication lives in the Node.js subprocess (G9); this check only
        reads the local MCP configuration.
        """
        try:
            mcp_config = _REPO_ROOT / ".vscode" / "mcp.json"
            if not mcp_config.exists():
                return False
            import json as _json
            data = _json.loads(mcp_config.read_text(encoding="utf-8"))
            servers = data.get("servers", {})
            return knowledge_hub_server() in servers
        except Exception as exc:
            log.debug("knowledge_hub_check_failed error=%s", exc)
            return False

    def _compute_state_freshness(self) -> Optional[float]:
        """Return the summary's recorded age, never its filesystem-copy time."""
        try:
            summary = self._read_work_summary()
            stamp = summary.get("last_updated") if isinstance(summary, dict) else None
            if not stamp:
                return None
            updated = datetime.fromisoformat(str(stamp).replace("Z", "+00:00"))
            if updated.tzinfo is None:
                raise ValueError("Work summary timestamp has no timezone")
            age = (datetime.now(timezone.utc) - updated).total_seconds() / 3600
            if age < 0:
                raise ValueError("Work summary timestamp is in the future")
            return age
        except (OSError, ValueError, TypeError) as exc:
            log.warning("compute_state_freshness_failed error=%s", exc)
        return None

    # -----------------------------------------------------------------------
    # Stage 2 — work-fetch
    # -----------------------------------------------------------------------

    def _stage_fetch(self) -> None:
        """
        READ PATH:  reads existing state/work/*.md files — no I/O.
        REFRESH PATH: runs ALL available providers in parallel.

        Architecture (v2 — parallel providers):
          All providers run concurrently via ThreadPoolExecutor.
          Each provider has its own timeout.  One hung provider cannot
          block others.  Background agent is one provider among many, not a gate.

        Budget (read): <2s. Budget (refresh): max(provider timeouts) ≈ 90s.
        """
        if self.mode == LoopMode.READ:
            self._fetch_from_state()
        else:
            self._fetch_parallel()
            if self._background_agent_writer_unverified:
                raise RuntimeError(f"{background_agent_id()} writer not verified stopped; refresh aborted")
            if self._background_agent_projects_violation:
                raise RuntimeError(f"{background_agent_id()} modified work-projects.md; refresh aborted")
        self._result.stages_completed.append("fetch")

    def _fetch_parallel(self) -> None:
        """
        Run all available providers in parallel (v2 architecture).

        Each provider is independent: its own timeout, error handling, and
        data path.  Results are merged into self._connector_data.
        Provider-level failures are captured in result.degraded_providers.

        Background agent runs in a worker thread beside the direct providers and records
        its outcome in .background_agent_tracker.json.  The refresh joins it, with its
        process tree cancelled and verified at the Background agent deadline, before the
        process stage runs and before the Work write fence is released.
        """
        avail = self._result.providers
        if self._fetch_deadline is None:
            self._fetch_deadline = time.monotonic() + max(0, self.provider_timeout_sec)
        if self._background_agent_deadline is None:
            self._background_agent_deadline = time.monotonic() + max(0, self.provider_timeout_sec) + _BACKGROUND_AGENT_GRACE_SEC

        # Fire background_agent in background (non-blocking) before launching direct
        # providers so it gets maximum wall-clock time.
        if avail.background_agent:
            if work_publication.enrolled():
                # The Background agent subprocess writes state/work itself; no host mechanism confines it to staging.
                self._result.degraded_providers.append(background_agent_id())
                self._result.errors.append(
                    f"{background_agent_id()}: refused while Work privacy is enrolled — its subprocess writes "
                    "state/work directly, outside journaled publication"
                )
            else:
                self._background_agent_attempted = True
                self._background_agent_started_at = time.time()
                self._fire_background_agent_async()

        # Build provider task list: (name, callable) — direct providers only
        tasks: list[tuple[str, Any]] = []

        # Consult work_connector_policy.yaml for per-surface routing decisions (F3/F13).
        # route_connector() is the single policy authority — no inline if/else routing.
        try:
            from lib.work_connector_router import route_connector as _route_connector
            _cal_spec  = _route_connector("m365", "calendar_briefing")
            _mail_spec = _route_connector("m365", "mail_briefing")
            log.debug(
                "work-fetch: policy routing — calendar=%s/%s mail=%s/%s",
                _cal_spec.primary, _cal_spec.fallback,
                _mail_spec.primary, _mail_spec.fallback,
            )
        except Exception as _exc:
            log.debug("work-fetch: route_connector unavailable, using defaults: %s", _exc)
            _cal_spec = _mail_spec = None  # type: ignore[assignment]

        # Direct providers run IN ADDITION to Background agent (not as fallback).
        # Background agent writes state files directly; direct providers populate
        # _connector_data for _stage_process.  Duplicate data is harmless
        # (domain writers are idempotent), and ensures maximum recall.
        #
        # Routing policy drives connector selection (B7/F3/F13):
        #   calendar_briefing → primary=workiq, fallback=m365_query
        #   mail_briefing     → primary=workiq, fallback=m365_query
        #   teams_triage      → primary=workiq, fallback=null (SC-6)
        graph_auth = self._load_graph_auth()
        import pipeline as _pipeline
        try:
            _, mail_binding = self._load_outlookctl_mail_binding()
        except RuntimeError:
            mail_binding = None
            if not avail.graph or not graph_auth.get("access_token"):
                self._result.errors.append("outlookctl_mail: invalid binding")
        mail_selected = (
            mail_binding is not None
            and not _pipeline.outlookctl_mail_eligibility(mail_binding, platform.system())[1]
        )
        # Probe before choosing fallbacks, so Graph replaces what a hung Outlook cannot supply.
        outlook_selected = bool(avail.outlook) and platform.system() == "Windows"
        skipped: set[str] = set()
        if (outlook_selected or mail_selected) and self._skip_hung_outlook():
            skipped = {name for name, chosen in (("calendar", outlook_selected), ("comms", mail_selected)) if chosen}
            self._outlook_skipped_domains = skipped
            outlook_selected = mail_selected = False
        if avail.graph and graph_auth.get("access_token"):
            # Add graph tasks only when routing policy includes m365_query as fallback,
            # or when workiq is unavailable (graph becomes primary path).
            _cal_needs_graph = (
                "calendar" in skipped
                or not avail.workiq
                or _cal_spec is None
                or getattr(_cal_spec, "fallback", None) == "m365_query"
            )
            _mail_needs_graph = (
                not avail.workiq
                or _mail_spec is None
                or getattr(_mail_spec, "fallback", None) == "m365_query"
            )
            if mail_selected:
                _mail_needs_graph = False
            else:
                _mail_needs_graph = True
            if _cal_needs_graph:
                tasks.append(("msgraph_calendar", lambda: self._run_graph_calendar(graph_auth)))
            if _mail_needs_graph:
                tasks.append(("msgraph_email", lambda: self._run_graph_email(graph_auth)))
        if outlook_selected:
            tasks.append(("outlookctl_bridge", self._run_outlookctl))
        if mail_selected:
            tasks.append(("outlookctl_mail", self._run_outlookctl_mail))
        # Background agent exit status proves nothing about projects, so direct ADO never defers to it.
        # It runs when the stored binding enables it or preflight passed, and fails with a named reason.
        if avail.ado or self._ado_configured():
            tasks.append(("ado_workitems", self._run_ado))
        if avail.workiq:
            tasks.append(("workiq_bridge", self._run_workiq))

        def record_missing_teams() -> None:
            if avail.workiq or self._background_agent_writer_unverified:
                return
            # SC-6: teams_triage has null fallback — log to work-audit.md when workiq unavailable
            try:
                _teams_spec = _route_connector("m365", "teams_triage") if _cal_spec is not None else None
            except Exception:
                _teams_spec = None
            if _teams_spec is None or getattr(_teams_spec, "fallback", None) is None:
                _audit_file = _AUDIT_FILE
                from datetime import datetime as _dt, timezone as _tz
                _ts = _dt.now(_tz.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
                _sc6 = (
                    f"- {_ts} [SC-6] teams_triage has null fallback and workiq unavailable "
                    f"— Teams data unavailable for this refresh\n"
                )

                def _legacy_sc6() -> None:
                    try:
                        _audit_file.parent.mkdir(parents=True, exist_ok=True)
                        with open(_audit_file, "a", encoding="utf-8") as _fh:
                            _fh.write(_sc6)
                    except OSError:
                        pass
                try:
                    work_publication.append_text(_audit_file, _sc6, legacy=_legacy_sc6)
                except work_publication.WorkPublicationBlocked as exc:
                    self._result.errors.append(f"work-audit: {exc}")

        if avail.kusto:
            tasks.append(("kusto_metrics", self._run_kusto_metrics))

        if not tasks:
            from schemas.work_connector_protocol import (  # type: ignore
                ConnectorFailureMode, log_connector_failure
            )
            if not avail.background_agent:
                log_connector_failure("*", ConnectorFailureMode.ALL_DOWN, audit_path=_AUDIT_FILE)
                self._result.degraded_providers.append("fetch")
                self._result.errors.append("fetch: all providers down")
            else:
                self._settle_background_agent()
            record_missing_teams()
            return

        log.info("work-fetch: launching %d providers in parallel: %s",
                 len(tasks), [t[0] for t in tasks])

        # Run all providers concurrently.  Each provider manages its own
        # timeout via _PROVIDER_TIMEOUTS.
        with ThreadPoolExecutor(max_workers=len(tasks)) as pool:
            # Each provider joins this run's Work publication session via its own context copy.
            future_map = {
                pool.submit(contextvars.copy_context().run, self._run_provider_safe, name, fn): name
                for name, fn in tasks
            }
            for future in as_completed(future_map):
                name = future_map[future]
                try:
                    future.result()  # propagate logged but not raised
                except Exception as exc:
                    log.warning("work-fetch: provider %s raised: %s", name, exc)
                    if name not in self._result.degraded_providers:
                        self._result.degraded_providers.append(name)
                    self._result.errors.append(f"{name}: {exc}")

        # Allow the background agent to finish its tracker before proceeding.
        self._settle_background_agent()
        if self._background_agent_writer_unverified:
            return
        record_missing_teams()

        # Pass 2: asynchronous engineering knowledge enrichment (G10/F23).
        # Must NOT be in the ThreadPoolExecutor — separate daemon thread only.
        try:
            self._fire_knowledge_hub_async()
        except Exception as exc:
            self._note_knowledge_hub_failure(exc)

    def _skip_hung_outlook(self) -> bool:
        """Probe Outlook once; a running one that does not answer is left out of this refresh."""
        try:
            from lib import outlook_probe  # noqa: PLC0415
            fix = outlook_probe.hung_outlook()
        except Exception as exc:  # noqa: BLE001 - without a probe the queries report their own failure
            log.warning("outlook_probe_failed error=%s", exc)
            return False
        if not fix:
            return False
        self._outlook_fix = fix
        return True

    def _note_outlook_skip(self) -> None:
        """One line, written after publishing: only domains that nothing refreshed still show cached data."""
        omitted = self._outlook_skipped_domains - set(self._result.domains_refreshed)
        omitted |= {
            domain for provider, domain in (("outlookctl_bridge", "calendar"), ("outlookctl_mail", "comms"))
            if provider in self._result.outlook_timeouts and domain not in self._result.domains_refreshed
        }
        self._result.outlook_omitted = omitted
        if not self._outlook_fix:
            return
        cached = []
        for label, domain in (("calendar", "calendar"), ("mail", "comms")):
            if domain in omitted:
                stamp = str(self._load_domain_frontmatter(f"work-{domain}").get("last_updated") or "")
                cached.append(f"{label} from {stamp[:16].replace('T', ' ')} UTC" if stamp
                              else f"no earlier {label} data")
        outcome = f"cached data kept ({', '.join(cached)})" if cached else "other sources supplied its data"
        self._result.warnings.append(
            f"Outlook did not answer a 10 s health check and was skipped; {outcome}. {self._outlook_fix}"
        )

    def _fire_knowledge_hub_async(self) -> None:
        """Start engineering knowledge enrichment without blocking refresh.

        Derives query from today's work context.  Skips if cache is fresh.
        Auth (MSAL) stays in Node.js subprocess — Python never handles tokens (G9).
        """
        try:
            from lib.addon_knowledge_hub import fire_async as _knowledge_hub_fire
        except ModuleNotFoundError as exc:
            if exc.name == "lib.addon_knowledge_hub":
                self._result.warnings.append("Knowledge hub add-on: not installed.")
                return
            self._note_knowledge_hub_failure(exc)
            return
        except ImportError as exc:
            self._note_knowledge_hub_failure(exc)
            return

        # Build a lightweight context query from available briefing state
        query = "recent engineering work and service updates"
        if _SUMMARY_FILE.exists():
            try:
                text = _SUMMARY_FILE.read_text(encoding="utf-8")
                first_line = next(
                    (ln.lstrip("#").strip() for ln in text.splitlines() if ln.strip()),
                    None,
                )
                if first_line:
                    query = first_line[:200]
            except OSError:
                pass

        try:
            _knowledge_hub_fire(query=query, timeout_s=15)
        except Exception as exc:
            self._note_knowledge_hub_failure(exc)
            return
        log.info("work-fetch: knowledge_hub async enrichment fired")

    def _note_knowledge_hub_failure(self, exc: Exception) -> None:
        if knowledge_hub_id() not in self._result.degraded_providers:
            self._result.degraded_providers.append(knowledge_hub_id())
        error = f"{knowledge_hub_id()}: {exc}"
        if error not in self._result.errors:
            self._result.errors.append(error)

    def _run_provider_safe(self, name: str, fn: Any) -> None:
        """Wrapper with 1 retry + backoff for transient failures.

        Transient errors (TimeoutError, ConnectionError, OSError, subprocess timeout,
        HTTP 5xx) are retried once.  HTTP 4xx errors are terminal (no retry).
        Providers publish through side effects and return None on normal completion.
        Handled failures must explicitly record their degraded status and errors.
        """
        import subprocess as _sp
        from urllib.error import HTTPError as _HTTPError
        _TRANSIENT = (TimeoutError, _sp.TimeoutExpired, ConnectionError, OSError)

        max_attempts = 2
        for attempt in range(1, max_attempts + 1):
            try:
                result = fn()
                # BriefingBlock schema validation (F20): must have surface + content
                if isinstance(result, dict):
                    if not (result.get("surface") and result.get("content")):
                        log.warning(
                            "work-fetch: %s BriefingBlock missing surface/content fields — "
                            "treating as degraded (F20 schema violation)", name
                        )
                        self._result.degraded_providers.append(name)
                return
            except _TRANSIENT as exc:
                # HTTPError is an OSError: classify terminal responses before retrying.
                if isinstance(exc, _HTTPError) and exc.code and exc.code < 500:
                    log.warning("work-fetch: %s HTTP %d (terminal, no retry): %s", name, exc.code, exc)
                    self._result.degraded_providers.append(name)
                    self._result.errors.append(f"{name}: HTTP {exc.code}")
                    return
                if attempt < max_attempts:
                    wait = 2 ** attempt
                    log.info("work-fetch: %s transient failure (attempt %d), retry in %ds: %s",
                             name, attempt, wait, exc)
                    time.sleep(wait)
                else:
                    log.warning("work-fetch: %s failed after %d attempts: %s", name, max_attempts, exc)
                    self._result.degraded_providers.append(name)
                    self._result.errors.append(f"{name}: {exc}")
            except Exception as exc:
                log.warning("work-fetch: %s non-transient failure: %s", name, exc)
                self._result.degraded_providers.append(name)
                self._result.errors.append(f"{name}: {exc}")
                return

    def _fetch_from_state(self) -> None:
        """Load domain state from pre-computed files (background-first path)."""
        # In the read path, we trust that state files are fresh enough.
        # The stale warning in preflight tells the user to run /work refresh.
        # Nothing to do here — state files are read on-demand by finalize.
        pass

    # ------------------------------------------------------------------
    # Background agent fire-and-forget (async decoupled)
    # ------------------------------------------------------------------

    def _fire_background_agent_async(self) -> None:
        """Spawn the Background agent refresh in a worker thread.

        The refresh joins it in _stop_background_agent before the write fence is released.
        Results (success/failure) are tracked in .background_agent_tracker.json.
        """
        agent = self._result.providers.background_agent_agent
        log.info("work-fetch: firing background_agent '%s' async", agent)

        # Write "in_progress" immediately so we always know background_agent was attempted,
        # even if the daemon thread is killed before completion.
        self._update_background_agent_tracker("in_progress", run_id=self._result.run_id)

        def _background_agent_worker() -> None:
            t0 = time.monotonic()
            try:
                self._fetch_via_background_agent()
                dur = round(time.monotonic() - t0, 1)
                self._background_agent_outcome = "ok"
                self._update_background_agent_tracker("ok", duration_s=dur, run_id=self._result.run_id)
                log.info("work-fetch: background_agent async completed OK in %.1fs", dur)
            except Exception as exc:
                dur = round(time.monotonic() - t0, 1)
                self._background_agent_outcome = "error"
                self._background_agent_error = str(exc)[:300]
                if not self._background_agent_writer_unverified:
                    self._update_background_agent_tracker("error", duration_s=dur,
                                                error=str(exc)[:300], run_id=self._result.run_id)
                log.warning("work-fetch: background_agent async failed after %.1fs: %s",
                            dur, exc)

        t = threading.Thread(target=_background_agent_worker, daemon=True,
                             name="background_agent-async")
        t.start()
        self._background_agent_thread = t  # stored for join at end of refresh

    @staticmethod
    def _update_background_agent_tracker(status: str, *,
                               duration_s: float = 0,
                               error: str = "", run_id: str = "") -> None:
        """Append a run record to .background_agent_tracker.json (atomic)."""
        tracker_path = _background_agent_tracker_path()
        try:
            if tracker_path.exists():
                data = json.loads(tracker_path.read_text(encoding="utf-8"))
            else:
                data = {"last_run": None, "status": None,
                        "failure_streak": 0, "last_error": "",
                        "duration_s": 0, "history": []}
        except (json.JSONDecodeError, OSError):
            data = {"last_run": None, "status": None,
                    "failure_streak": 0, "last_error": "",
                    "duration_s": 0, "history": []}

        now_iso = datetime.now(timezone.utc).isoformat()
        record = {"ts": now_iso, "status": status,
                  "duration_s": duration_s, "error": error, "run_id": run_id}

        data["last_run"] = now_iso
        data["status"] = status
        data["duration_s"] = duration_s
        data["run_id"] = run_id

        if status == "ok":
            data["failure_streak"] = 0
            data["last_error"] = ""
        else:
            data["failure_streak"] = data.get("failure_streak", 0) + 1
            data["last_error"] = error

        history = data.get("history", [])
        history.append(record)
        data["history"] = history[-_BACKGROUND_AGENT_TRACKER_HISTORY_MAX:]

        # Warn on sustained failures
        if data["failure_streak"] >= 3:
            log.warning(
                "work-fetch: background_agent failure streak = %d — investigate "
                "%s", data["failure_streak"], tracker_path.name)

        try:
            tracker_path.parent.mkdir(parents=True, exist_ok=True)
            from lib.state_writer import write_atomic
            written = write_atomic(tracker_path, json.dumps(data, indent=2))
            if not written.success:
                log.debug("background_agent_tracker write failed: %s", written.middleware_log)
        except OSError as exc:
            log.debug("background_agent_tracker write failed: %s", exc)

    def _background_agent_status(self) -> tuple[str | None, str]:
        status = self._background_agent_outcome
        error = self._background_agent_error
        try:
            tracker_path = _background_agent_tracker_path()
            tracker = json.loads(tracker_path.read_text(encoding="utf-8"))
            if isinstance(tracker, dict):
                run_id = tracker.get("run_id")
                current = run_id == self._result.run_id if run_id else (
                    self._background_agent_started_at is not None
                    and tracker_path.stat().st_mtime >= self._background_agent_started_at
                )
                if current or tracker.get("status") in ("error", "fail", "failed"):
                    status = tracker.get("status")
                    error = str(tracker.get("last_error") or tracker.get("error") or "")
                    if not error and isinstance(tracker.get("history"), list) and tracker["history"]:
                        latest = tracker["history"][-1]
                        if isinstance(latest, dict):
                            error = str(latest.get("error") or "")
        except (OSError, ValueError):
            pass
        return status, error

    def _stop_background_agent(self) -> bool:
        """Wait for the Background agent worker; its bounded child is cancelled at the Background agent deadline.

        Background agent writes state/work itself, so the Work write fence must not be released while it may run.
        Returns False when the worker cannot be shown to have stopped.
        """
        thread = getattr(self, "_background_agent_thread", None)
        if thread is None:
            return not self._background_agent_writer_unverified
        if thread.is_alive():
            budget = (
                self._background_agent_deadline - time.monotonic()
                if self._background_agent_deadline is not None
                else _PROVIDER_TIMEOUTS.get("background_agent", 30)
            )
            thread.join(timeout=max(0.0, budget) + _BACKGROUND_AGENT_STOP_MARGIN_SEC)
        if thread.is_alive():
            self._background_agent_writer_unverified = True
        return not self._background_agent_writer_unverified

    def _settle_background_agent(self) -> bool:
        if not self._background_agent_attempted:
            return False
        stopped = self._stop_background_agent()
        if self._background_agent_writer_unverified:
            self._note_background_agent_unverified()
        else:
            self._check_background_agent_left_projects_alone()
        status, error = self._background_agent_status()
        if stopped and status in ("ok", "success"):
            return True
        if status in ("error", "fail", "failed"):
            reason = f"{background_agent_id()}: tracker failed{': ' + error[:300] if error else ''}"
        else:
            reason = f"{background_agent_id()}: no confirmed success outcome"
        if background_agent_id() not in self._result.degraded_providers:
            self._result.degraded_providers.append(background_agent_id())
        if reason not in self._result.errors:
            self._result.errors.append(reason)
        return False

    @staticmethod
    def _projects_digest() -> str:
        import hashlib  # noqa: PLC0415
        try:
            return hashlib.sha256((_WORK_STATE_DIR / "work-projects.md").read_bytes()).hexdigest()
        except FileNotFoundError:
            return "absent"
        except OSError as exc:
            raise RuntimeError(f"{background_agent_id()}: work-projects.md snapshot unavailable") from exc

    def _check_background_agent_left_projects_alone(self) -> None:
        if self._projects_snapshot is None:
            return
        try:
            changed = self._projects_digest() != self._projects_snapshot
        except RuntimeError:
            changed = True
        if changed:
            self._background_agent_projects_violation = True
            reason = f"{background_agent_id()} modified work-projects.md; refresh aborted"
            if background_agent_id() not in self._result.degraded_providers:
                self._result.degraded_providers.append(background_agent_id())
            if reason not in self._result.errors:
                self._result.errors.append(reason)

    def _note_background_agent_unverified(self) -> None:
        reason = f"{background_agent_id()} writer not verified stopped; refresh aborted"
        if background_agent_id() not in self._result.degraded_providers:
            self._result.degraded_providers.append(background_agent_id())
        if reason not in self._result.errors:
            self._result.errors.append(reason)

    @staticmethod
    def _ado_configured() -> bool:
        import pipeline
        try:
            cfg = pipeline.load_connectors_config()
        except (OSError, SystemExit):
            return False
        connectors = cfg.get("connectors", {})
        if isinstance(connectors, dict):
            binding = connectors.get("ado_workitems")
        elif isinstance(connectors, list):
            binding = next((entry for entry in connectors if isinstance(entry, dict)
                            and entry.get("name") == "ado_workitems"), None)
        else:
            binding = None
        return isinstance(binding, dict) and bool(binding.get("enabled", True))
    # ------------------------------------------------------------------
    # Background agent blocking implementation (called from _fire_background_agent_async)
    # ------------------------------------------------------------------

    def _fetch_via_background_agent(self) -> None:
        """
        Background agent refresh path: delegate to Background agent CLI agent.

        Background agent uses configured MCP providers.
        The agent reads connector data and writes state/work/*.md files, but never
        work-projects.md: direct ADO is its only publisher and the file is checked after Background agent stops.

        Uses process group creation + explicit tree kill on Windows for clean
        termination when the timeout fires.
        """
        agent = self._result.providers.background_agent_agent
        background_agent_timeout = _PROVIDER_TIMEOUTS.get("background_agent", 30)
        log.info("work-fetch: delegating to background agent '%s' (timeout=%ds)", agent, background_agent_timeout)

        try:
            from lib.action_policy import load_action_policy_yaml
            from lib.private_overrides import read_work_redaction_policy

            read_work_redaction_policy(_REPO_ROOT / "config")
            tools_file = _REPO_ROOT / "config/agents/work_refresh_tools.yaml"
            tools_error = "Missing or invalid tool policy: edit config/agents/work_refresh_tools.yaml."
            try:
                rules = load_action_policy_yaml(tools_file.read_text(encoding="utf-8"))
            except Exception:
                raise ValueError(tools_error) from None
            readable_paths = {
                "state/work/**", "config/channels.yaml", "config/connectors.yaml",
                "config/artha_config.yaml", "config/domain_registry.yaml", "config/actions.yaml",
            }
            if (not isinstance(rules, dict) or set(rules) != {"read_paths", "write_paths", "deny_paths", "mcp_servers"}
                    or any(not isinstance(items, list) or any(not isinstance(item, str) for item in items)
                           for items in rules.values())
                    or not set(rules["read_paths"]) <= readable_paths
                    or any(path != "state/work/**" for path in rules["write_paths"])
                    or not rules["deny_paths"]
                    or any(not re.fullmatch(r"[a-zA-Z0-9_./*?-]+", path)
                           or path.startswith("/") or ".." in path.split("/")
                           for path in rules["deny_paths"])
                    or any(not re.fullmatch(r"[a-zA-Z0-9_-]+", server)
                           or server.lower() in {"all", "shell", "read", "write", "memory", "url"}
                           for server in rules["mcp_servers"])):
                raise ValueError(tools_error)
            tool_args = [
                f"--allow-tool={operation}({(_REPO_ROOT / path).as_posix()})"
                for operation in ("read", "write") for path in rules[f"{operation}_paths"]
            ]
            tool_args += [f"--allow-tool={server}" for server in rules["mcp_servers"]]
            tool_args += [
                "--deny-tool=shell",
                "--deny-tool=write(state/work/work-projects.md)",
                "--deny-tool=read(config/guardrails.yaml)",
            ]
            tool_args += [
                f"--deny-tool={operation}({(_REPO_ROOT / path).as_posix()})"
                for operation in ("read", "write") for path in rules["deny_paths"]
            ]
            _state_dir = _REPO_ROOT / "state"
            if re.search(r'[()\[\]*?\\\"\x00-\x1f\x7f]', _state_dir.as_posix()):
                raise ValueError("Cannot protect non-Work State: the State path cannot be used in Copilot permission rules.")
            state_entries: list[tuple[str, bool]] = []
            try:
                inventory = _state_dir.lstat()
                if not stat.S_ISDIR(inventory.st_mode) or getattr(inventory, "st_reparse_tag", 0) == 0xA0000003:
                    raise OSError("State must be a real directory")
                for child in sorted(_state_dir.iterdir()):
                    info = child.lstat()
                    directory = stat.S_ISDIR(info.st_mode)
                    link = stat.S_ISLNK(info.st_mode) or getattr(info, "st_reparse_tag", 0) == 0xA0000003
                    if child.name == "work" and directory and not link:
                        continue
                    pieces: list[str] = []
                    for character in child.name:
                        if re.fullmatch(r"[A-Za-z0-9._ -]", character):
                            pieces.append(character)
                        elif category(character).startswith("M"):
                            # A composed form may consume the preceding character as well.
                            if pieces and pieces[-1] not in ("?", "*"):
                                pieces.pop()
                            pieces.append("*")
                        else:
                            pieces.append("*" if ord(character) > 0xFFFF else "?")
                    pattern = re.sub(r"[?*]*\*[?*]*", "*", "".join(pieces))
                    if fnmatchcase("work", pattern.lower()):
                        raise ValueError("Cannot protect non-Work State: a deny pattern would also match state/work.")
                    state_entries.append((pattern, directory and not link))
                    if link:
                        state_entries.append((pattern, True))
            except OSError:
                raise ValueError("Cannot inspect non-Work State: the State directory could not be inventoried.") from None
            # Direct ADO is the only publisher of work-projects.md, so Background agent gets no ADO server.
            mcp_args: list[str] = []
            if self._result.providers.kusto:
                for src in self._load_kusto_sources():
                    kusto_mcp = f"kusto --service-uri {src['service_uri']} --database {src['database']}"
                    mcp_args.extend(["--mcp", kusto_mcp])

            self._projects_snapshot = self._projects_digest()

            # RD-36: Pre-run snapshot of state/ mtimes for post-run isolation check.
            # Compare after the subprocess to detect writes outside state/work/.
            _pre_run_mtimes: dict[str, float] = {}
            try:
                for _f in _state_dir.iterdir():
                    if _f.is_file():
                        _pre_run_mtimes[_f.name] = _f.stat().st_mtime
            except OSError:
                pass

            # Tool rules do not replace workspace isolation or provider permissions.
            settings = private_override("work_background_agent", {})
            settings = settings if isinstance(settings, dict) else {}
            sources = settings.get("named_providers") or "(WorkIQ, Azure Data Explorer)"
            metrics = settings.get("metrics")
            metric_instructions = f"{metrics.strip()} " if isinstance(metrics, str) and metrics.strip() else ""
            _refresh_prompt = (
                "Run a work data refresh. For each available MCP provider "
                f"{sources}, fetch current data and write "
                f"updated state to state/work/*.md files. {metric_instructions}Report what was "
                "refreshed and what failed. "
                "IMPORTANT: You may only write to state/work/ — do NOT read or write "
                "state/finance.md, state/immigration.md, state/health.md, or any "
                "personal state files. Do NOT read or write state/work/work-projects.md "
                "or fetch work items: another component owns it. "
                "Writes detected outside Work State are audited."
            )

            # The bounded runner kills the whole process tree at the deadline and verifies it before returning,
            # so Background agent cannot keep writing state/work after the Work write fence is released.
            command = _background_agent_command()
            if not command:
                raise RuntimeError("background agent not configured")

            def invocation(patterns: list[str]) -> list[str]:
                return [
                    *command, "copilot", *mcp_args, "--",
                    "--agent", agent,
                    *tool_args,
                    *(f"--deny-tool={operation}(state/{pattern})"
                      for operation in ("read", "write") for pattern in patterns),
                    "-p", _refresh_prompt,
                ]

            args = invocation(list(dict.fromkeys(
                name + ("/**" if directory else "") for name, directory in state_entries
            )))
            if platform.system() == "Windows":
                from subprocess import list2cmdline

                launcher = Path(shutil.which(command[0]) or command[0])
                batch = {".cmd", ".bat"}
                limit = 8_000 if {launcher.suffix.lower(), launcher.resolve().suffix.lower()} & batch else 32_000

                def command_length(argv: list[str]) -> int:
                    return len(list2cmdline([str(launcher), *argv[1:]]).encode("utf-16-le")) // 2

                if command_length(args) > limit:
                    # Group by the shortest prefix whose single-segment glob does not match work.
                    compact = {}
                    for name, directory in state_entries:
                        prefixes = (name[:end].rstrip("*") + "*" for end in range(1, len(name) + 1))
                        prefix = next((p for p in prefixes if not fnmatchcase("work", p.lower())), name)
                        compact[prefix + ("/**" if directory else "")] = None
                    args = invocation(list(compact))
                    if command_length(args) > limit:
                        raise ValueError(f"Cannot protect non-Work State within the Windows command-line limit ({limit:,}).")
            proc = run_bounded(
                args,
                timeout=background_agent_timeout,
                deadline=self._background_agent_deadline,
                cwd=str(_REPO_ROOT),
            )
            stderr = proc.stderr

            # RD-36: Post-run isolation validation — detect writes outside state/work/
            _isolation_violations: list[str] = []
            try:
                for _f in _state_dir.iterdir():
                    if _f.is_file() and not _f.name.startswith("work"):
                        _post_mtime = _f.stat().st_mtime
                        _pre_mtime = _pre_run_mtimes.get(_f.name, 0.0)
                        if _post_mtime > _pre_mtime + 1.0:  # 1s tolerance for filesystem granularity
                            _isolation_violations.append(str(_f.relative_to(_REPO_ROOT)))
            except OSError:
                pass
            if _isolation_violations:
                _violation_str = ", ".join(_isolation_violations)
                log.error("work-fetch: WORK_ISOLATION_VIOLATION detected: %s", _violation_str)
                from lib.local_paths import audit_log_path  # noqa: PLC0415
                try:
                    with audit_log_path(_REPO_ROOT).open("a", encoding="utf-8") as _audit:
                        _audit.write(
                            f"{datetime.now(timezone.utc).isoformat()} | WORK_ISOLATION_VIOLATION | "
                            f"agent:{agent} | files:{_violation_str}\n"
                        )
                except OSError as exc:
                    log.error("work-fetch: could not write the isolation audit line: %s", type(exc).__name__)
                self._result.errors.append(f"isolation_violation:{_violation_str}")

            if proc.returncode == 0:
                log.info("work-fetch: Background agent refresh succeeded via %s", agent)
                return
            else:
                stderr_text = stderr.decode("utf-8", errors="replace").strip()[:200] if stderr else ""
                log.warning("work-fetch: Background agent returned exit %d: %s", proc.returncode, stderr_text)
                self._result.errors.append(f"{background_agent_id()}({agent}): exit {proc.returncode}")
                self._result.degraded_providers.append(f"{background_agent_id()}({agent})")
                raise RuntimeError(f"{background_agent_id()}({agent}): exit {proc.returncode}")
        except BoundedProcessCleanupError:
            self._background_agent_writer_unverified = True
            log.error("work-fetch: Background agent process-tree cleanup could not be verified")
            self._result.degraded_providers.append(f"{background_agent_id()}({agent})")
            reason = f"{background_agent_id()}({agent}): process cleanup unverified"
            self._result.errors.append(reason)
            raise RuntimeError(reason)
        except BoundedProcessTimeoutExpired:
            log.warning("work-fetch: Background agent timed out — process tree terminated and verified")
            self._result.degraded_providers.append(f"{background_agent_id()}({agent})")
            reason = f"{background_agent_id()}({agent}): timeout, process tree terminated"
            self._result.errors.append(reason)
            raise RuntimeError(reason)
        except FileNotFoundError:
            log.warning("work-fetch: Background agent CLI not found at runtime")
            self._result.degraded_providers.append(f"{background_agent_id()}({agent})")
            self._result.errors.append(f"{background_agent_id()}({agent}): CLI not found")
            raise RuntimeError(f"{background_agent_id()}({agent}): CLI not found")
        except Exception as exc:
            if isinstance(exc, RuntimeError) and str(exc) in self._result.errors:
                raise
            log.warning("work-fetch: Background agent invocation failed: %s", exc)
            self._result.degraded_providers.append(f"{background_agent_id()}({agent})")
            reason = f"{background_agent_id()}({agent}): {exc}"
            if reason not in self._result.errors:
                self._result.errors.append(reason)
            raise RuntimeError(reason) from exc

    # _fetch_from_providers() removed in v2.8 — replaced by _fetch_parallel()
    # which runs all providers concurrently via ThreadPoolExecutor.

    @staticmethod
    def _work_token(record: str) -> dict[str, Any]:
        """Work never borrows personal credentials or infers freshness from file presence."""
        try:
            from setup_msgraph_oauth import _credential_store
            data = _credential_store().read(record) or {}
            token = data.get('access_token')
            if not isinstance(token, str) or not token:
                return {}
            expiry = data.get('expiry')
            if expiry:
                deadline = datetime.fromisoformat(str(expiry).replace('Z', '+00:00'))
                if deadline.tzinfo is None:
                    deadline = deadline.replace(tzinfo=timezone.utc)
                valid = deadline > datetime.now(timezone.utc)
            else:
                valid = float(data.get('expires_at', 0)) > datetime.now(timezone.utc).timestamp()
            return {'access_token': token} if valid else {}
        except (OSError, RuntimeError, ValueError, TypeError):
            return {}

    def _load_graph_auth(self) -> dict[str, Any]:
        """Load only the unexpired Work Graph record from the platform store."""
        return self._work_token('msgraph.work')

    def _run_graph_calendar(self, auth: dict[str, Any]) -> None:
        """Fetch calendar events via the restricted Work dispatch."""
        import pipeline as _pipeline  # type: ignore[import]
        cfg = _pipeline.load_connectors_config()
        since = datetime.now(timezone.utc).strftime("%Y-%m-%dT00:00:00Z")
        lines, _elapsed, err = _pipeline.fetch_work_single(
            "outlook_calendar",
            cfg,
            auth_ctx=auth,
            since=since,
            max_results=100,
            window_days=7,
        )
        if err:
            err_lower = str(err).lower()
            if "401" in err_lower or "unauthorized" in err_lower or "invalidauthenticationtoken" in err_lower:
                raise RuntimeError(
                    f"msgraph_calendar auth expired (401). "
                    f"Run: python scripts/setup_msgraph_oauth.py --work --reauth\n  Detail: {err}"
                )
            raise RuntimeError(f"msgraph_calendar fetch failed: {err}")
        events = [json.loads(ln) for ln in lines if ln.strip()]
        self._connector_data.setdefault("calendar", []).extend(events)
        log.info("work-fetch: msgraph_calendar: %d events", len(events))

    def _run_graph_email(self, auth: dict[str, Any]) -> None:
        """Fetch email via the restricted Work dispatch."""
        import pipeline as _pipeline  # type: ignore[import]
        cfg = _pipeline.load_connectors_config()
        since = (datetime.now(timezone.utc) - timedelta(days=2)).strftime("%Y-%m-%dT00:00:00Z")
        lines, _elapsed, err = _pipeline.fetch_work_single(
            "outlook_email",
            cfg,
            auth_ctx=auth,
            since=since,
            max_results=50,
            folder="inbox",
        )
        if err:
            err_lower = str(err).lower()
            if "401" in err_lower or "unauthorized" in err_lower or "invalidauthenticationtoken" in err_lower:
                raise RuntimeError(
                    f"msgraph_email auth expired (401). "
                    f"Run: python scripts/setup_msgraph_oauth.py --work --reauth\n  Detail: {err}"
                )
            raise RuntimeError(f"msgraph_email fetch failed: {err}")
        emails = [json.loads(ln) for ln in lines if ln.strip()]
        self._connector_data.setdefault("email", []).extend(emails)
        log.info("work-fetch: msgraph_email: %d emails", len(emails))

    def _note_outlook_timeout(self, provider: str, error: str) -> None:
        if re.search(r"timeout|timed out", error, re.IGNORECASE):
            self._result.outlook_timeouts.add(provider)

    def _run_outlookctl(self) -> None:
        """Fetch the allowlisted Outlook Connector without Personal Pipeline finalizers."""
        import pipeline as _pipeline
        cfg = _pipeline.load_connectors_config()
        lines, _elapsed, err = _pipeline.fetch_work_single("outlookctl_bridge", cfg)
        if err:
            self._note_outlook_timeout("outlookctl_bridge", str(err))
            raise RuntimeError(f"outlookctl_bridge fetch failed: {err}")
        events = [json.loads(line) for line in lines if line.strip()]
        self._connector_data.setdefault("calendar", []).extend(events)
        log.info("work-fetch: outlookctl_bridge: %d events", len(events))

    def _run_outlookctl_mail(self) -> None:
        """Fetch Work-only Inbox metadata; never route it through Personal finalizers."""
        import pipeline as _pipeline
        cfg, binding = self._load_outlookctl_mail_binding()
        if binding is None:
            raise RuntimeError("outlookctl_mail: binding missing")
        _identity, reason = _pipeline.outlookctl_mail_eligibility(binding, platform.system())
        if reason:
            raise RuntimeError(reason)
        since = (datetime.now(timezone.utc) - timedelta(days=2)).isoformat()
        if self._mail_deadline is None:
            fetch = binding.get("fetch")
            value = binding.get("timeout_seconds", binding.get("timeout"))
            if value is None and isinstance(fetch, dict):
                value = fetch.get("timeout_seconds", fetch.get("timeout"))
            if value is None:
                value = self._mail_timeout_override if self._mail_timeout_override is not None else _PROVIDER_TIMEOUTS["outlookctl_mail"]
            if type(value) not in (int, float) or not math.isfinite(value) or not 1 <= value <= 120:
                raise RuntimeError("outlookctl_mail: timeout_seconds must be between 1 and 120")
            self._mail_timeout = float(value)
            self._mail_deadline = time.monotonic() + self._mail_timeout
        lines, _elapsed, err = _pipeline.fetch_work_single(
            "outlookctl_mail", cfg, since=since, max_results=50, auth_ctx={},
            folders=["inbox"], deadline=self._mail_deadline, timeout=self._mail_timeout,
        )
        if err:
            self._note_outlook_timeout("outlookctl_mail", err)
            stamp = str(self._load_domain_frontmatter("work-comms").get("last_updated") or "")
            age = (f"work comms still shows data from {stamp[:16].replace('T', ' ')} UTC"
                   if stamp else "no earlier work comms data")
            raise RuntimeError(
                f"outlookctl_mail: {err.removeprefix('outlookctl_mail: ')}; work mail not refreshed, {age}"
            )
        emails = [json.loads(line) for line in lines if line.strip()]
        self._connector_data.setdefault("email", []).extend(emails)
        log.info("work-fetch: outlookctl_mail: %d emails", len(emails))

    @staticmethod
    def _load_outlookctl_mail_binding() -> tuple[dict[str, Any], dict[str, Any] | None]:
        import pipeline as _pipeline
        try:
            cfg = _pipeline.load_connectors_config()
        except (OSError, SystemExit):
            return {}, None
        connectors = cfg.get("connectors", {})
        if isinstance(connectors, dict):
            if "outlookctl_mail" not in connectors:
                return cfg, None
            binding = connectors["outlookctl_mail"]
        elif isinstance(connectors, list):
            binding = next((entry for entry in connectors if isinstance(entry, dict)
                            and entry.get("name") == "outlookctl_mail"), None)
        else:
            binding = None
        if binding is not None and not isinstance(binding, dict):
            raise RuntimeError("outlookctl_mail: invalid binding")
        return cfg, binding

    def _run_ado(self) -> None:
        """Fetch ADO work items via the restricted Work dispatch."""
        import pipeline as _pipeline  # type: ignore[import]
        try:
            cfg = _pipeline.load_connectors_config()
        except SystemExit as exc:
            raise RuntimeError("ado_workitems: connector registry unavailable") from exc
        ado_config = self._load_ado_config()
        since = (datetime.now(timezone.utc) - timedelta(days=14)).strftime("%Y-%m-%dT00:00:00Z")
        lines, _elapsed, err = _pipeline.fetch_work_single(
            "ado_workitems",
            cfg,
            since=since,
            max_results=200,
            deadline=self._fetch_deadline if self._fetch_deadline is not None else (
                time.monotonic() + _PROVIDER_TIMEOUTS["ado_workitems"]
            ),
            **ado_config,
        )
        if err:
            raise RuntimeError(f"ado_workitems fetch failed: {err}")
        items = [json.loads(ln) for ln in lines if ln.strip()]
        self._connector_data.setdefault("ado", []).extend(items)
        log.info("work-fetch: ado_workitems: %d items", len(items))

    def _load_ado_config(self) -> dict[str, Any]:
        """Load ADO config from user_profile.yaml."""
        try:
            from lib.config_loader import load_config  # noqa: PLC0415
            profile = load_config("user_profile")
            work = profile.get("work", {})
            org_cfg = work.get("org", {})
            return {
                "organization_url": org_cfg.get("ado_org_url", ""),
                "project": org_cfg.get("ado_project", ""),
                "area_path": org_cfg.get("ado_area_path", ""),
            }
        except Exception as exc:
            log.warning("load_ado_config_failed error=%s", exc)
            return {}

    def _load_kusto_sources(self) -> list[dict[str, str]]:
        """Load Kusto cluster URIs + databases from user_profile.yaml."""
        try:
            from lib.config_loader import load_config  # noqa: PLC0415
            profile = load_config("user_profile")
            work = profile.get("work", {})
            sources = work.get("kusto_sources", [])
            if not isinstance(sources, list):
                return []
            return [s for s in sources if s.get("service_uri") and s.get("database")]
        except Exception as exc:
            log.warning("load_kusto_sources_failed error=%s", exc)
            return []

    def _run_workiq(self) -> None:
        """Run WorkIQ as display-only, same-refresh briefing blocks.

        WorkIQ output is unverified narrative text: it is shown in this refresh
        only and never parsed into records, cached, or passed to domain writers.
        Provider text is never copied into errors, gaps, or logs.
        """
        from lib.workiq_circuit_breaker import (  # lazy import
            should_attempt, record_failure, record_incomplete,
        )
        from schemas.briefing_block import validate_briefing_block  # lazy import

        attempt, is_probe = should_attempt()
        breaker_state = "half_open" if is_probe else ("closed" if attempt else "open")
        if not attempt:
            log.info("work-fetch: workiq skipped — circuit breaker OPEN")
            self._result.degraded_providers.append("workiq_bridge")
            self._result.errors.append("workiq_bridge: skipped — circuit breaker OPEN")
            self._result.workiq_gaps.append(
                "WorkIQ skipped: circuit breaker is open after repeated failures."
            )
            # F17 write-before-attempt: record skip to work-audit.md before fallback
            # providers run, so a crash during fallback is still observable.
            self._write_mcp_hybrid_line(
                date_str=datetime.now(timezone.utc).strftime("%Y-%m-%d"),
                route="workiq", surface="all",
                duration_ms=0, outcome="skip", cache="n/a", breaker="open",
            )
            return

        import pipeline as _pipeline  # type: ignore[import]

        cfg = _pipeline.load_connectors_config()
        verified_failure = False
        for mode in ("calendar", "email", "teams"):
            _t0 = time.monotonic()
            failure: Optional[str] = None
            try:
                raw, _elapsed, err = _pipeline.fetch_workiq_display(cfg, mode=mode)
                if err:
                    failure = "unavailable"
                else:
                    raw = raw if isinstance(raw, dict) else {}
                    status = raw.get("status")
                    gaps = ["Source coverage is unverified."]
                    if status in ("partial", "truncated"):
                        gaps.append(f"Provider reported {status} results.")
                    block = validate_briefing_block({
                        "surface": mode, "content": raw.get("content"), "status": status,
                        "coverage": "unverified", "gaps": gaps,
                    })
                    if block is None:
                        failure = "invalid display response"
                    else:
                        self._result.workiq_blocks.append(block)
                        if status in ("partial", "truncated"):
                            failure = f"{status} results"
            except Exception as exc:
                failure = f"query failed ({type(exc).__name__})"
            _dur_ms = round((time.monotonic() - _t0) * 1000)
            if failure:
                verified_failure = True
                log.warning("work-fetch: workiq %s mode degraded: %s", mode, failure)
                self._result.errors.append(f"workiq_bridge {mode}: {failure}")
                self._result.workiq_gaps.append(f"{mode}: WorkIQ {failure}.")
            self._log_mcp_hybrid_event(
                route="workiq", surface=mode, duration_ms=_dur_ms,
                outcome="fallback" if failure else "ok", cache="n/a", breaker=breaker_state,
            )

        if verified_failure:
            record_failure(error="one or more WorkIQ modes degraded", is_probe=is_probe)
            self._result.degraded_providers.append("workiq_bridge")
        else:
            record_incomplete(is_probe=is_probe)
        log.info("work-fetch: workiq_bridge(display): %d blocks, %d gaps",
                 len(self._result.workiq_blocks), len(self._result.workiq_gaps))

    def _run_kusto_metrics(self) -> None:
        """Run legacy metrics queries when the work map does not exist."""
        if (_WORK_STATE_DIR / "work-map.yaml").exists():
            return
        try:
            from kusto_runner import run_refresh_set  # type: ignore[import]
            results = run_refresh_set()
            if not results:
                raise RuntimeError("no query outcomes returned")
            successes = {qid: r for qid, r in results.items() if r["error"] is None}
            failures = {qid: r["error"] for qid, r in results.items() if r["error"] is not None}
            if failures:
                log.warning("Kusto: %d/%d queries failed: %s", len(failures), len(results), list(failures))
                self._result.degraded_providers.append("kusto_partial")
                self._result.errors.extend(f"kusto {qid}: query failed" for qid in failures)
            self._connector_data["kusto"] = successes
            log.info("work-fetch: kusto_metrics ok=%d fail=%d", len(successes), len(failures))
        except Exception as exc:
            log.warning("work-fetch: kusto_metrics failed: %s", exc)
            self._result.degraded_providers.append("kusto_metrics")
            self._result.errors.append(f"kusto_metrics: {exc}")

    # -----------------------------------------------------------------------
    # Stage 3 — work-process
    # -----------------------------------------------------------------------

    def _stage_process(self) -> None:
        """
        Normalize fetched data into domain state files.

        READ PATH: reads work-summary.md frontmatter into result.summary.
        REFRESH PATH: calls domain writers with self._connector_data to write
          state/work/*.md files, THEN reads summary.
        Budget: <5s.
        """
        if self.mode == LoopMode.REFRESH and self._connector_data:
            self._write_domain_files_from_connector_data()
        self._note_outlook_skip()
        try:
            self._result.summary = self._read_work_summary()
        except Exception as exc:
            log.warning("stage_process_failed error=%s", exc)
            self._result.errors.append(f"process: {exc}")
        self._result.stages_completed.append("process")

    def _write_domain_files_from_connector_data(self) -> None:
        """Call domain writers for each type of connector data collected."""
        try:
            from work_domain_writers import (  # type: ignore[import]
                write_calendar_state, write_comms_state,
                write_projects_state, write_boundary_state, check_work_items,
            )
            schedule_config = self._load_schedule_config()

            rows = self._connector_data.get("ado", [])
            ado_items, skipped_rows = check_work_items(rows)
            self._result.warnings.extend(skipped_rows)
            if "ado" in self._connector_data:
                self._connector_data["ado"] = ado_items
            calendar_events = self._connector_data.get("calendar", [])
            if "calendar" in self._connector_data:
                write_calendar_state(
                    calendar_events, schedule_config,
                    _WORK_STATE_DIR / "work-calendar.md"
                )
                self._result.domains_refreshed.append("calendar")
                write_boundary_state(
                    calendar_events, schedule_config,
                    _WORK_STATE_DIR / "work-boundary.md"
                )
                self._result.domains_refreshed.append("boundary")

            emails = self._connector_data.get("email", [])
            teams = self._connector_data.get("teams", [])
            if "email" in self._connector_data or "teams" in self._connector_data:
                write_comms_state(
                    emails, teams,
                    _WORK_STATE_DIR / "work-comms.md"
                )
                self._result.domains_refreshed.append("comms")

            if rows and not ado_items:
                self._result.errors.append(
                    "domain_writers: every work item was malformed; previous projects file kept")
            elif "ado" in self._connector_data:
                write_projects_state(
                    ado_items, schedule_config,
                    _WORK_STATE_DIR / "work-projects.md"
                )
                self._result.domains_refreshed.append("projects")

            # Kusto metrics for the legacy program summary.
            kusto_data = self._connector_data.get("kusto", {})
            if kusto_data:
                try:
                    from work.helpers import _program_structure_filename
                    from work_domain_writers import write_kusto_metrics_state  # type: ignore[import]
                    path = _WORK_STATE_DIR / _program_structure_filename()
                    if write_kusto_metrics_state(kusto_data, path):
                        self._result.domains_refreshed.append(path.stem)
                except Exception as exc:
                    log.warning("kusto domain writer failed: %s", exc)
                    self._result.errors.append(f"kusto_writer: {exc}")

                # Incidents are taken from the same query results.
                try:
                    from work_domain_writers import write_incidents_state  # type: ignore[import]
                    write_incidents_state(
                        kusto_data,
                        _WORK_STATE_DIR / "work-incidents.md"
                    )
                    self._result.domains_refreshed.append("incidents")
                except Exception as exc:
                    log.warning("incidents writer failed: %s", exc)
                    self._result.errors.append(f"incidents_writer: {exc}")
        except Exception as exc:
            log.warning("domain writers failed: %s", exc)
            self._result.errors.append(f"domain_writers: {exc}")

        # ── Phase 2 item 23: project journey append path ──────────────────
        # Extract milestone evidence from completed high-priority ADO items
        # and append to work-project-journeys.md (§8.5 work-process stage)
        ado_items = self._connector_data.get("ado", [])
        if ado_items:
            try:
                from work_domain_writers import append_project_journey  # type: ignore[import]
                journeys_path = _WORK_STATE_DIR / "work-project-journeys.md"
                for item in ado_items:
                    try:
                        state_lower = str(item.get("state", "")).lower()
                        priority = int(item.get("priority") or 3)
                        title = str(item.get("title", ""))[:120]
                        if state_lower not in ("closed", "done", "completed") or priority > 2:
                            continue
                        changed = _milestone_month(item)
                    except (ValueError, TypeError) as exc_row:
                        note = f"project_journey: skipped work item {item.get('id', '?')} ({exc_row})"
                        log.warning(note)
                        self._result.warnings.append(note)
                        continue
                    iteration = str(item.get("iteration_path") or "")
                    iter_parts = [p for p in re.split(r"[/\\]", iteration) if p]
                    if iter_parts:
                        project_name = iter_parts[-1]
                    else:
                        area = str(item.get("area_path", "") or "")
                        ap = [p for p in re.split(r"[/\\]", area) if p]
                        project_name = ap[-1] if ap else "Unknown"
                    append_project_journey(
                        {
                            "project": project_name,
                            "date": changed,
                            "milestone": title,
                            "evidence": str(item.get("source", "")),
                            "impact": f"P{priority} {item.get('type', '')}".strip(),
                        },
                        journeys_path,
                    )
            except Exception as exc_j:
                log.warning("project_journey append failed: %s", exc_j)
                self._result.errors.append(f"project_journey: {exc_j}")

    def _load_schedule_config(self) -> dict[str, Any]:
        """Load schedule+org config from user_profile.yaml for domain writers."""
        try:
            from lib.config_loader import load_config  # noqa: PLC0415
            data = load_config("user_profile")
            work = data.get("work", {})
            sched = work.get("schedule", {})
            org = work.get("org", {})
            return {
                "timezone": (sched.get("timezone") or private_override("work_default_timezone", "")
                             or (data.get("location") or {}).get("timezone") or "UTC"),
                "work_start_time": sched.get("work_start_time", "08:30"),
                "work_end_time": sched.get("work_end_time", "17:00"),
                "weekend_days": sched.get("weekend_days", ["Saturday", "Sunday"]),
                "ado_org_url": org.get("ado_org_url", ""),
                "ado_project": org.get("ado_project", ""),
            }
        except Exception as exc:
            log.warning("load_schedule_config_failed error=%s", exc)
            return {}

    def _read_work_summary(self) -> dict[str, Any]:
        """Read the fast-cache work-summary.md into a dict."""
        if not _SUMMARY_FILE.exists():
            return {}
        # Parse YAML frontmatter from summary file
        try:
            import yaml  # type: ignore
            text = _SUMMARY_FILE.read_text(encoding="utf-8")
            if text.startswith("---"):
                end = text.find("---", 3)
                if end > 0:
                    return yaml.safe_load(text[3:end]) or {}
        except Exception as exc:
            log.warning("read_work_summary_failed error=%s", exc)
            pass
        return {}

    # -----------------------------------------------------------------------
    # Stage 4 — work-reason
    # -----------------------------------------------------------------------

    def _stage_reason(self) -> None:
        """
        Execute cross-domain reasoning pairs (§11.5).
        Computes Delivery Feasibility Score, boundary risk, stale flags.
        Budget: <2s (reads state files only, no I/O).
        """
        try:
            self._compute_delivery_feasibility()
            self._compute_boundary_risk()
        except Exception as exc:
            log.warning("reason stage failed: %s", exc)
            self._result.errors.append(f"reason: {exc}")
        self._result.stages_completed.append("reason")

    def _compute_delivery_feasibility(self) -> None:
        """
        Delivery Feasibility Score (DFS, §11.5):
          100 = fully feasible. Subtracts:
            20 per blocked item | 15 if meeting load > 7h/day
            10 per degraded/missing provider
        """
        proj_fm = self._load_domain_frontmatter("work-projects")
        cal_fm = self._load_domain_frontmatter("work-calendar")

        for key in ("delivery_feasibility_score", "active_items", "blocked_items"):
            self._result.summary.pop(key, None)
        blocked = proj_fm.get("blocked_count")
        active = proj_fm.get("active_count")
        hours_today = cal_fm.get("hours_today")
        if (
            any(type(value) is not int or value < 0 for value in (blocked, active))
            or type(hours_today) not in (int, float)
            or not math.isfinite(hours_today)
            or hours_today < 0
        ):
            log.warning("delivery_feasibility: unavailable or invalid domain metrics")
            if "calendar" in self._result.outlook_omitted and type(blocked) is int and type(active) is int:
                return  # today's meeting load is missing only because Outlook was skipped
            self._result.errors.append("delivery_feasibility: unavailable or invalid domain metrics")
            return
        degraded_count = len(self._result.degraded_providers)

        score = 100
        score -= blocked * 20
        if hours_today > 7:
            score -= 15
        score -= degraded_count * 10
        score = max(0, min(100, score))

        self._result.summary["delivery_feasibility_score"] = score
        self._result.summary["active_items"] = active
        self._result.summary["blocked_items"] = blocked
        log.debug("DFS=%d blocked=%d hours=%.1f", score, blocked, hours_today)

    def _compute_boundary_risk(self) -> None:
        """Read boundary scores from domain state into result.summary."""
        boundary_fm = self._load_domain_frontmatter("work-boundary")
        for key in ("boundary_score", "after_hours_count", "boundary_at_risk"):
            self._result.summary.pop(key, None)
        score = boundary_fm.get("boundary_score")
        after_hours = boundary_fm.get("after_hours_count")
        if (
            type(score) not in (int, float)
            or not math.isfinite(score)
            or not 0 <= score <= 100
            or type(after_hours) is not int
            or after_hours < 0
        ):
            log.warning("boundary_risk: unavailable or invalid domain metrics")
            if "calendar" in self._result.outlook_omitted:
                return
            self._result.errors.append("boundary_risk: unavailable or invalid domain metrics")
            return
        self._result.summary["boundary_score"] = score
        self._result.summary["after_hours_count"] = after_hours
        self._result.summary["boundary_at_risk"] = score < 60

    # -----------------------------------------------------------------------
    # Stage 5 — work-finalize
    # -----------------------------------------------------------------------

    def _stage_finalize(self) -> None:
        """
        Synthesize workflow answers from reasoned domain state.
        Generate bridge artifacts. Update work-summary.md atomically.
        Compute per-domain freshness for provenance table (v2.8).
        KB incremental refresh on REFRESH path (Phase 0 hook).
        Budget: <2s (KB refresh is non-blocking — failures are non-fatal).
        """
        try:
            self._compute_domain_freshness()
            self._write_summary_atomic()
            self._write_bridge_pulse()
        except Exception as exc:
            log.warning("stage_finalize_failed error=%s", exc)
            self._result.errors.append(f"finalize: {exc}")

        # KB incremental refresh — keeps knowledge graph in sync with state files.
        # Non-fatal: if KB bootstrap fails, the briefing still works.
        if self.mode == LoopMode.REFRESH:
            try:
                from kb_bootstrap import bootstrap_structured
                stats = bootstrap_structured(
                    artha_dir=_REPO_ROOT, incremental=True,
                )
                log.info("kb_incremental_refresh stats=%s", stats)
            except Exception as exc:
                log.warning("kb_incremental_refresh failed (non-fatal): %s", exc)

        self._result.stages_completed.append("finalize")

    def _compute_domain_freshness(self) -> None:
        """Compute per-domain data age for the freshness provenance table (v2.8)."""
        _KEY_WORK_DOMAINS = [
            "work-calendar", "work-comms", "work-projects",
            "work-people", "work-incidents", "work-open-items",
            "work-career", "work-products",
        ]
        now = datetime.now(timezone.utc)
        for d in _KEY_WORK_DOMAINS:
            fm = self._load_domain_frontmatter(d)
            last_up = fm.get("last_updated")
            if last_up:
                try:
                    dt = datetime.fromisoformat(str(last_up).replace("Z", "+00:00"))
                    if dt.tzinfo is None or dt.utcoffset() is None or dt > now:
                        raise ValueError("unusable domain freshness timestamp")
                    age_h = (now - dt).total_seconds() / 3600
                    short_name = d.replace("work-", "")
                    self._result.domain_freshness[short_name] = round(age_h, 1)
                except (ValueError, TypeError):
                    short_name = d.replace("work-", "")
                    self._result.domain_freshness[short_name] = None
            else:
                short_name = d.replace("work-", "")
                self._result.domain_freshness[short_name] = None

    def _write_summary_atomic(self) -> None:
        """Write work-summary.md atomically with computed metrics (temp-then-replace, §8.7)."""
        if self.mode != LoopMode.REFRESH:
            return
        if _refresh_failed(self._result) or not self._connector_data:
            log.info("work-summary: incomplete refresh retains the previous successful generation")
            return
        import yaml  # type: ignore
        summary_data = {
            "schema_version": "1.0",
            "domain": "work-summary",
            "last_updated": self._result.finished_at or datetime.now(timezone.utc).isoformat(),
            "sensitivity": "standard",
            "encrypted": False,
            "work_os": True,
            "generated_by": "work_loop",
            "run_id": self._result.run_id,
            "providers_used": self._result.providers.names,
            "degraded_providers": self._result.degraded_providers,
            "staleness_threshold_hours": self.staleness_threshold_hours,
            "is_stale": False,  # just refreshed
        }
        # Include computed metrics from _stage_reason if available
        computed_keys = (
            "delivery_feasibility_score", "active_items", "blocked_items",
            "boundary_score", "after_hours_count", "boundary_at_risk",
        )
        for k in computed_keys:
            if k in self._result.summary:
                summary_data[k] = self._result.summary[k]

        frontier = "---\n" + yaml.safe_dump(summary_data, default_flow_style=False, allow_unicode=True) + "---\n\n"
        frontier += "# Work Summary — Fast-Access Cache\n\n"
        frontier += "_Updated by work_loop. See individual domain files for detail._\n"

        # Add computed quick-read section when metrics are available
        dfs = self._result.summary.get("delivery_feasibility_score")
        boundary = self._result.summary.get("boundary_score")
        blocked = self._result.summary.get("blocked_items", 0)
        active = self._result.summary.get("active_items", 0)
        if dfs is not None or boundary is not None:
            frontier += "\n## Quick Read\n\n"
            if dfs is not None:
                dfs_label = "✅" if dfs >= 80 else ("⚠" if dfs >= 60 else "🔴")
                frontier += f"- Delivery Feasibility Score: **{dfs}/100** {dfs_label}\n"
            if active:
                frontier += f"- Active items: {active}"
                if blocked:
                    frontier += f" | **{blocked} blocked ⚠**"
                frontier += "\n"
            if boundary is not None:
                b_label = "✅" if boundary >= 80 else ("⚠" if boundary >= 60 else "🔴")
                frontier += f"- Boundary score: **{boundary}/100** {b_label}\n"

        providers_str = ", ".join(self._result.providers.names) if self._result.providers.names else "none"
        degraded_str = ""
        if self._result.degraded_providers:
            degraded_str = f" | degraded: {', '.join(self._result.degraded_providers)}"
        frontier += f"\n_Providers: {providers_str}{degraded_str}_\n"

        work_publication.publish_text(_SUMMARY_FILE, frontier, legacy=lambda: self._legacy_write_summary(frontier))
        self._result.summary.update(summary_data)
        self._result.state_freshness_hours = 0.0
        self._result.is_stale = False

    @staticmethod
    def _legacy_write_summary(frontier: str) -> None:
        tmp = _SUMMARY_FILE.with_suffix(".md.tmp")
        try:
            _SUMMARY_FILE.parent.mkdir(parents=True, exist_ok=True)
            tmp.write_text(frontier, encoding="utf-8")
            tmp.replace(_SUMMARY_FILE)  # os.replace is atomic on Windows
        except Exception:
            if tmp.exists():
                tmp.unlink(missing_ok=True)
            raise

    def _write_bridge_pulse(self) -> None:
        """Write work_load_pulse.json bridge artifact from boundary state."""
        try:
            from schemas.bridge_schemas import make_work_load_pulse, write_bridge_artifact  # type: ignore
            boundary_state = self._load_domain_frontmatter("work-boundary")
            if not boundary_state and not (_BRIDGE_DIR / "work_load_pulse.json").exists():
                return  # Fresh installation. Once a pulse was published, missing data is an error.
            updated = datetime.fromisoformat(str(boundary_state["last_updated"]).replace("Z", "+00:00"))
            if updated.tzinfo is None:
                raise ValueError("Work boundary timestamp has no timezone")
            age = (datetime.now(timezone.utc) - updated).total_seconds() / 3600
            if not 0 <= age <= self.staleness_threshold_hours:
                raise ValueError("Work boundary provenance is stale or in the future")
            for key, maximum in (
                ("total_hours_today", math.inf), ("boundary_score", 100),
                ("focus_availability_pct", 1),
            ):
                value = boundary_state[key]
                if (isinstance(value, bool) or not isinstance(value, (int, float))
                        or not math.isfinite(value) or not 0 <= value <= maximum):
                    raise ValueError(f"Invalid Work boundary metric: {key}")
            after_hours = boundary_state["after_hours_count"]
            if isinstance(after_hours, bool) or not isinstance(after_hours, int) or after_hours < 0:
                raise ValueError("Invalid Work boundary metric: after_hours_count")
            pulse = make_work_load_pulse(
                date=updated.date().isoformat(),
                total_meeting_hours=boundary_state["total_hours_today"],
                after_hours_count=after_hours,
                boundary_score=boundary_state["boundary_score"] / 100,
                focus_availability_score=boundary_state["focus_availability_pct"],
            )
            # Republishing cached scores must not renew their data freshness.
            pulse["generated_at"] = updated.isoformat()
            _BRIDGE_DIR.mkdir(parents=True, exist_ok=True)
            write_bridge_artifact(
                _BRIDGE_DIR / "work_load_pulse.json",
                "work_load_pulse",
                pulse,
            )
        except (OSError, ValueError, TypeError, KeyError, RuntimeError) as exc:
            log.warning("Could not write work_load_pulse bridge artifact: %s", exc)
            if "calendar" not in self._result.outlook_omitted:
                self._result.errors.append(f"work_load_pulse: {exc}")

    def _load_domain_frontmatter(self, domain: str) -> dict[str, Any]:
        """Parse YAML frontmatter from a domain state file."""
        try:
            import yaml  # type: ignore
            path = _WORK_STATE_DIR / f"{domain}.md"
            if not path.exists():
                return {}
            text = path.read_text(encoding="utf-8")
            if text.startswith("---"):
                end = text.find("---", 3)
                if end > 0:
                    return yaml.safe_load(text[3:end]) or {}
        except Exception as exc:
            log.warning("load_domain_frontmatter_failed domain=%s error=%s", domain, exc)
            pass
        return {}

    # -----------------------------------------------------------------------
    # Stage 6 — work-audit
    # -----------------------------------------------------------------------

    def _log_mcp_hybrid_event(
        self,
        *,
        route: str,
        surface: str,
        duration_ms: int,
        outcome: str,
        cache: str = "n/a",
        breaker: str = "closed",
    ) -> None:
        """Buffer a [mcp-hybrid] event for audit logging (§4.3). Flushed by _stage_audit()."""
        self._mcp_hybrid_events.append({
            "date": datetime.now(timezone.utc).strftime("%Y-%m-%d"),
            "route": route,
            "surface": surface,
            "duration_ms": duration_ms,
            "outcome": outcome,
            "cache": cache,
            "breaker": breaker,
        })

    def _write_mcp_hybrid_line(
        self,
        *,
        date_str: str,
        route: str,
        surface: str,
        duration_ms: int,
        outcome: str,
        cache: str,
        breaker: str,
    ) -> None:
        """Write a single [mcp-hybrid] line to work-audit.md immediately (F17). Non-blocking."""
        line = (
            f"[mcp-hybrid] {date_str} | route: {route} | surface: {surface} | "
            f"duration_ms: {duration_ms} | outcome: {outcome} | cache: {cache} | "
            f"breaker: {breaker}\n"
        )
        try:
            work_publication.append_text(_AUDIT_FILE, line, legacy=lambda: _legacy_append_audit(line))
        except work_publication.WorkPublicationBlocked as exc:
            self._result.errors.append(f"work-audit: {exc}")

    def _count_fallback_7d(self) -> int:
        """Count [mcp-hybrid] fallback events in the last 7 days (§4.3 fallback_count_7d)."""
        try:
            cutoff = (datetime.now(timezone.utc) - timedelta(days=7)).strftime("%Y-%m-%d")
            count = 0
            if _AUDIT_FILE.exists():
                for line in _AUDIT_FILE.read_text(encoding="utf-8").splitlines():
                    if not line.startswith("[mcp-hybrid]"):
                        continue
                    # [mcp-hybrid] YYYY-MM-DD | ... | outcome: fallback | ...
                    parts = line.split("|", 2)
                    if len(parts) < 2:
                        continue
                    date_part = parts[0].replace("[mcp-hybrid]", "").strip()
                    if date_part >= cutoff and "outcome: fallback" in line:
                        count += 1
            # Include buffered events from this run (not yet written to file)
            count += sum(1 for e in self._mcp_hybrid_events if e.get("outcome") == "fallback")
            return count
        except OSError:
            return 0

    def _stage_audit(self, elapsed_sec: float, stage_timings: dict[str, float] | None = None) -> None:
        """
        Log run metadata to state/work/work-audit.md.
        Runs after every loop, including failed runs. Non-blocking.
        """
        try:
            ts = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
            mode_str = self.mode.value
            providers = ",".join(self._result.providers.names) or "none"
            degraded = ",".join(self._result.degraded_providers) or "—"
            errors = len(self._result.errors)
            timing_str = ""
            if stage_timings:
                timing_str = " stages=" + ",".join(
                    f"{k}:{v:.2f}s" for k, v in stage_timings.items() if v > 0.01
                )
            # Compute rolling 7-day fallback count (§4.3) before writing events
            fallback_7d = self._count_fallback_7d()
            if fallback_7d > 3:
                log.warning("mcp_hybrid: fallback_count_7d=%d exceeds threshold (>3)", fallback_7d)
            summary_line = (
                f"| {ts} | work_loop | {mode_str} | providers={providers} "
                f"degraded={degraded} errors={errors} "
                f"fallback_count_7d={fallback_7d} "
                f"elapsed={elapsed_sec:.1f}s{timing_str} |\n"
            )
            # Emit buffered [mcp-hybrid] events (§4.3)
            audit_text = "".join(
                f"[mcp-hybrid] {ev['date']} | route: {ev['route']} | "
                f"surface: {ev['surface']} | duration_ms: {ev['duration_ms']} | "
                f"outcome: {ev['outcome']} | cache: {ev['cache']} | "
                f"breaker: {ev['breaker']}\n"
                for ev in self._mcp_hybrid_events
            ) + summary_line

            def _legacy() -> None:
                _AUDIT_FILE.parent.mkdir(parents=True, exist_ok=True)
                with _AUDIT_FILE.open("a", encoding="utf-8") as fh:
                    fh.write(audit_text)
            work_publication.append_text(_AUDIT_FILE, audit_text, legacy=_legacy)
        except OSError as exc:
            log.warning("stage_audit_write_failed error=%s", exc)
            pass  # audit failure must never block the user
        except work_publication.WorkPublicationBlocked as exc:
            self._result.errors.append(f"work-audit: {exc}")

        # G12/F26: merge pending enrichment audit entries from prior runs.
        self._merge_knowledge_hub_audit()

    def _merge_knowledge_hub_audit(self) -> None:
        """G12/F26: Merge per-run enrichment audit files into state/work/work-audit.md.

        Reads all per-run audit files produced by the engineering knowledge provider,
        appends each entry as a JSON line to work-audit.md (atomic temp-then-replace),
        then deletes the source audit files.

        Runs in _stage_audit() on the main thread. The enrichment thread writes
        only its per-run audit file.
        Non-blocking: all errors are swallowed to never delay the work loop.
        """
        audit_files = sorted(_TMP_DIR.glob(_knowledge_hub_audit_pattern()))
        if not audit_files:
            return

        entries: list[str] = []
        for af in audit_files:
            try:
                data = json.loads(af.read_text(encoding="utf-8"))
                if isinstance(data, list):
                    for entry in data:
                        entries.append(json.dumps(entry, separators=(",", ":")))
                elif isinstance(data, dict):
                    if "log_line" in data:
                        # New format (§8.9): pre-formatted log line
                        entries.append(data["log_line"])
                    else:
                        entries.append(json.dumps(data, separators=(",", ":")))
            except (json.JSONDecodeError, OSError) as exc:
                log.warning("knowledge_hub_audit_read_failed file=%s error=%s", af.name, exc)

        if entries:
            def _merged(existing: Optional[str]) -> str:
                return (existing or "").rstrip("\n") + "\n" + "\n".join(entries) + "\n"

            def _legacy() -> None:
                _AUDIT_FILE.parent.mkdir(parents=True, exist_ok=True)
                existing = _AUDIT_FILE.read_text(encoding="utf-8") if _AUDIT_FILE.exists() else ""
                tmp = _AUDIT_FILE.with_suffix(".md.tmp")
                tmp.write_text(_merged(existing), encoding="utf-8")
                tmp.replace(_AUDIT_FILE)  # atomic on Windows (os.replace)
            try:
                work_publication.update_text(_AUDIT_FILE, _merged, legacy=_legacy)
            except (OSError, work_publication.WorkPublicationBlocked) as exc:
                log.warning("knowledge_hub_audit_merge_write_failed error=%s", exc)
                return  # Don't delete source files if merge write failed

        # Delete source files only after successful merge (or if they were all unreadable)
        for af in audit_files:
            try:
                af.unlink(missing_ok=True)
            except OSError as exc:
                log.debug("knowledge_hub_audit_delete_failed file=%s error=%s", af.name, exc)

    # -----------------------------------------------------------------------
    # Stage 7 — work-learn  (async / non-blocking)
    # -----------------------------------------------------------------------

    def _stage_learn_async(self) -> None:
        """
        Update work-learn state (§8.8) and eval metrics after every loop.
        Non-blocking — errors are silently swallowed to never block the user.

        Phase 1 (30-day calibration): updates work-learned.md frontmatter with:
          - days_since_bootstrap (computed from work-summary.md)
          - learning_phase (calibration / prediction / anticipation)
          - refresh_runs (total refresh loops run since bootstrap)
          - last_updated timestamp

        Phase 2+ will extend this with model accuracy metrics, user correction
        counts, and prediction confidence — once 30 days of data are available.
        """
        try:
            self._update_eval_metrics()
        except Exception as exc:
            log.warning("update_eval_metrics_failed error=%s", exc)
            pass

        # Only update learned state on REFRESH runs (meaningful new data)
        if self.mode == LoopMode.REFRESH:
            try:
                self._update_learned_state()
            except Exception as exc:
                log.warning("update_learned_state_failed error=%s", exc)
                pass  # learning updates must never block the user

    def _update_learned_state(self) -> None:
        """
        Update state/work/work-learned.md frontmatter with current learning metrics.
        Implements the §8.8 Learning Contract persistence model.
        Atomic write — preserves existing file on any error.
        """
        learned_path = _WORK_STATE_DIR / "work-learned.md"
        if not learned_path.exists():
            return

        try:
            import yaml  # type: ignore
        except ImportError:
            return

        try:
            text = learned_path.read_text(encoding="utf-8")
            if not text.startswith("---"):
                return
            end = text.find("---", 3)
            if end < 0:
                return
            fm = yaml.safe_load(text[3:end]) or {}
            body = text[end + 3:]   # everything after the closing ---

            # ── Compute days since bootstrap ──────────────────────────────
            days_since = 0
            try:
                if _SUMMARY_FILE.exists():
                    summary_text = _SUMMARY_FILE.read_text(encoding="utf-8")
                    if summary_text.startswith("---"):
                        se = summary_text.find("---", 3)
                        if se > 0:
                            sfm = yaml.safe_load(summary_text[3:se]) or {}
                            bootstrap_ts = (
                                sfm.get("bootstrap_completed_at")
                                or sfm.get("last_updated")
                            )
                            if bootstrap_ts:
                                # Parse ISO-8601; handle Z suffix and offset-naive
                                ts_str = str(bootstrap_ts).replace("Z", "+00:00")
                                try:
                                    from datetime import timezone as _tz
                                    bdt = datetime.fromisoformat(ts_str)
                                    if bdt.tzinfo is None:
                                        bdt = bdt.replace(tzinfo=_tz.utc)
                                    days_since = max(
                                        0,
                                        (datetime.now(timezone.utc) - bdt).days,
                                    )
                                except ValueError as exc:
                                    log.warning("bootstrap_ts_parse_failed error=%s", exc)
                                    pass
            except Exception as exc:
                log.warning("days_since_bootstrap_failed error=%s", exc)
                pass

            # ── Count total refresh runs from eval metrics ────────────────
            refresh_runs = 0
            try:
                if _METRICS_FILE.exists():
                    metrics = json.loads(_METRICS_FILE.read_text(encoding="utf-8"))
                    refresh_runs = sum(
                        1 for r in metrics.get("runs", [])
                        if r.get("mode") == LoopMode.REFRESH.value
                    )
            except Exception as exc:
                log.warning("refresh_runs_count_failed error=%s", exc)
                pass

            # ── Determine learning phase per §8.8 30/60/90-day trajectory ─
            if days_since < 30:
                phase = "calibration"
            elif days_since < 60:
                phase = "prediction"
            else:
                phase = "anticipation"

            # ── Career velocity: scope expansion signals (§8.8 v2.3.0) ─────
            trajectory = "stable"
            scope_events_90d = 0
            try:
                journeys_path = _WORK_STATE_DIR / "work-project-journeys.md"
                if journeys_path.exists():
                    cutoff = datetime.now(timezone.utc) - timedelta(days=90)
                    _MONTH_ABBREVS = {
                        m: i for i, m in enumerate(
                            ["Jan","Feb","Mar","Apr","May","Jun",
                             "Jul","Aug","Sep","Oct","Nov","Dec"], 1
                        )
                    }
                    _DATE_RE = re.compile(
                        r"\*\*([A-Z][a-z]+(?:[–-][A-Z][a-z]+)?\s+\d{4})\*\*"
                    )
                    jtext = journeys_path.read_text(encoding="utf-8")
                    for table_row in jtext.splitlines():
                        if not table_row.strip().startswith("|"):
                            continue
                        mat = _DATE_RE.search(table_row)
                        if not mat:
                            continue
                        raw_date = mat.group(1).split()
                        if len(raw_date) == 2:
                            month_key = raw_date[0].split("\u2013")[-1].split("-")[-1][:3]
                            year_part = raw_date[1]
                            month_num = _MONTH_ABBREVS.get(month_key)
                            if month_num and year_part.isdigit():
                                try:
                                    row_dt = datetime(
                                        int(year_part), month_num, 1,
                                        tzinfo=timezone.utc
                                    )
                                    if row_dt >= cutoff:
                                        scope_events_90d += 1
                                except ValueError as exc:
                                    log.warning("scope_event_date_parse_failed error=%s", exc)
                                    pass
                    if scope_events_90d > 1:
                        trajectory = "expanding"
            except Exception as exc:
                log.warning("scope_events_trajectory_failed error=%s", exc)
                pass

            # ── Meeting quality signals (§8.8 v2.3.0) ────────────────────
            strategic_fraction = 0.0
            total_meetings = 0
            try:
                cal_path = _WORK_STATE_DIR / "work-calendar.md"
                if cal_path.exists():
                    _TIME_ROW_RE = re.compile(r"^\|\s*\d{1,2}:\d{2}")
                    _STRATEGIC_KW = re.compile(
                        r"design|planning|review|proposal|decision|"
                        r"architecture|roadmap|strategy|retrospect",
                        re.IGNORECASE,
                    )
                    extra_words = private_override("work_meeting_quality_extra_skip_words", [])
                    extra_patterns = [
                        re.escape(word).replace(r"\-", ".") for word in extra_words
                        if isinstance(word, str) and word
                    ] if isinstance(extra_words, list) else []
                    _SKIP_KW = re.compile("|".join([
                        r"standup|sync|daily|weekly|lunch|personal|celebration|debrief", *extra_patterns,
                    ]), re.IGNORECASE)
                    cal_text = cal_path.read_text(encoding="utf-8")
                    strategic_count = 0
                    for line in cal_text.splitlines():
                        if not _TIME_ROW_RE.match(line.strip()):
                            continue
                        total_meetings += 1
                        if _STRATEGIC_KW.search(line) and not _SKIP_KW.search(line):
                            strategic_count += 1
                    if total_meetings > 0:
                        strategic_fraction = strategic_count / total_meetings
            except Exception as exc:
                log.warning("meeting_quality_signals_failed error=%s", exc)
                pass

            # ── Write updated frontmatter back ────────────────────────────
            fm["last_updated"] = datetime.now(timezone.utc).isoformat()
            fm["days_since_bootstrap"] = days_since
            fm["learning_phase"] = phase
            fm["refresh_runs"] = refresh_runs
            fm["career_velocity_trajectory"] = trajectory
            fm["career_velocity_events_90d"] = scope_events_90d
            fm["meeting_quality_strategic_fraction"] = round(strategic_fraction, 2)
            fm["meeting_quality_total"] = total_meetings

            # ── 60-day prediction signals (§8.8 Phase 2) ─────────────────
            # Collect signals that will feed prediction models once enough
            # data accumulates (calibration → prediction phase at 30+ days).

            # Prep effort: count notes with prep-related keywords in last 30 days
            prep_notes_30d = 0
            try:
                notes_path = _WORK_STATE_DIR / "work-notes.md"
                if notes_path.exists():
                    _PREP_KW_RE = re.compile(r"\bprep\w*|reviewed|prepared\b", re.IGNORECASE)
                    _DATE_SECTION_RE = re.compile(r"^##\s+(\d{4}-\d{2}-\d{2})", re.MULTILINE)
                    cutoff_30 = datetime.now(timezone.utc) - timedelta(days=30)
                    notes_text = notes_path.read_text(encoding="utf-8")
                    in_recent = False
                    for line in notes_text.splitlines():
                        dm = _DATE_SECTION_RE.match(line)
                        if dm:
                            try:
                                note_dt = datetime.fromisoformat(dm.group(1)).replace(tzinfo=timezone.utc)
                                in_recent = note_dt >= cutoff_30
                            except ValueError:
                                in_recent = False
                        if in_recent and _PREP_KW_RE.search(line):
                            prep_notes_30d += 1
            except Exception as exc:
                log.warning("prediction_prep_notes_failed error=%s", exc)
                pass

            # Action-required precision: flagged emails vs. notes captured
            action_required_count = 0
            try:
                comms_path = _WORK_STATE_DIR / "work-comms.md"
                if comms_path.exists():
                    comms_text = comms_path.read_text(encoding="utf-8")
                    if comms_text.startswith("---"):
                        cfm_end = comms_text.find("---", 3)
                        if cfm_end > 0:
                            cfm = yaml.safe_load(comms_text[3:cfm_end]) or {}
                            action_required_count = int(cfm.get("action_required_count") or 0)
            except Exception as exc:
                log.warning("prediction_action_required_failed error=%s", exc)
                pass

            # Sprint pattern: current velocity (completed items last 14 days)
            sprint_velocity = 0
            try:
                proj_path = _WORK_STATE_DIR / "work-projects.md"
                if proj_path.exists():
                    proj_text = proj_path.read_text(encoding="utf-8")
                    if proj_text.startswith("---"):
                        pfm_end = proj_text.find("---", 3)
                        if pfm_end > 0:
                            pfm = yaml.safe_load(proj_text[3:pfm_end]) or {}
                            sprint_velocity = int(pfm.get("completed_recent_count") or 0)
            except Exception as exc:
                log.warning("prediction_sprint_velocity_failed error=%s", exc)
                pass

            fm["prediction_prep_notes_30d"] = prep_notes_30d
            fm["prediction_action_required"] = action_required_count
            fm["prediction_sprint_velocity"] = sprint_velocity

            # ── 90-day anticipation signals (§8.8 Phase 3 item 14) ───────
            # Only materialize when system has been running 60+ days
            # (anticipation phase)
            if phase == "anticipation":

                # Prep themes: dominant keywords from notes (what you're working on)
                anticipation_prep_themes: list[str] = []
                try:
                    notes_path = _WORK_STATE_DIR / "work-notes.md"
                    if notes_path.exists():
                        extra_words = private_override("work_extra_review_theme_words", [])
                        review_words = [
                            word for word in extra_words if isinstance(word, str) and word
                        ] if isinstance(extra_words, list) else []
                        _THEME_KW = [
                            "design", "architecture", "roadmap", "planning",
                            "strategy", "review", "proposal", *review_words, "promo",
                            "delivery", "leadership",
                        ]
                        notes_text = notes_path.read_text(encoding="utf-8")
                        theme_counts: dict[str, int] = {}
                        for kw in _THEME_KW:
                            count = notes_text.lower().count(kw)
                            if count > 0:
                                theme_counts[kw] = count
                        top_themes = sorted(theme_counts.items(), key=lambda x: x[1], reverse=True)[:3]
                        anticipation_prep_themes = [t for t, _ in top_themes]
                except Exception as exc:
                    log.warning("anticipation_prep_themes_failed error=%s", exc)
                    pass

                # Commitment risk: overdue OI-NNN open items
                anticipation_commitment_risk = 0
                try:
                    oi_path = _WORK_STATE_DIR / "work-open-items.md"
                    if oi_path.exists():
                        oi_text = oi_path.read_text(encoding="utf-8")
                        today_str = datetime.now(timezone.utc).strftime("%Y-%m-%d")
                        _DUE_RE = re.compile(r"\|\s*(\d{4}-\d{2}-\d{2})\s*\|")
                        for line in oi_text.splitlines():
                            if not line.startswith("|"):
                                continue
                            if "open" in line.lower() or "in progress" in line.lower():
                                mat = _DUE_RE.search(line)
                                if mat and mat.group(1) < today_str:
                                    anticipation_commitment_risk += 1
                except Exception as exc:
                    log.warning("anticipation_commitment_risk_failed error=%s", exc)
                    pass

                # Narrative themes: dominant categories in decision history
                anticipation_narrative_themes: list[str] = []
                try:
                    dec_path = _WORK_STATE_DIR / "work-decisions.md"
                    if dec_path.exists():
                        dec_text = dec_path.read_text(encoding="utf-8")
                        _DEC_THEME_KW = [
                            "technical", "organizational", "process", "people",
                            "delivery", "roadmap", "resourcing", "priority",
                        ]
                        dec_theme_counts: dict[str, int] = {}
                        for kw in _DEC_THEME_KW:
                            count = dec_text.lower().count(kw)
                            if count > 0:
                                dec_theme_counts[kw] = count
                        top_dec = sorted(dec_theme_counts.items(), key=lambda x: x[1], reverse=True)[:3]
                        anticipation_narrative_themes = [t for t, _ in top_dec]
                except Exception as exc:
                    log.warning("anticipation_narrative_themes_failed error=%s", exc)
                    pass

                fm["anticipation_prep_themes"] = anticipation_prep_themes
                fm["anticipation_commitment_risk"] = anticipation_commitment_risk
                fm["anticipation_narrative_themes"] = anticipation_narrative_themes

            new_text = (
                "---\n"
                + yaml.dump(fm, default_flow_style=False, allow_unicode=True)
                + "---"
                + body
            )
            def _legacy() -> None:
                tmp = learned_path.with_suffix(".md.tmp")
                tmp.write_text(new_text, encoding="utf-8")
                tmp.replace(learned_path)   # os.replace is atomic on Windows
            work_publication.publish_text(learned_path, new_text, legacy=_legacy)

        except Exception as exc:
            log.warning("learned_state_update_failed error=%s", exc)
            pass    # silently swallow — never block for learning updates

    def _update_eval_metrics(self) -> None:
        """Append a run record and compute aggregate metrics in work-metrics.json."""
        if not _METRICS_FILE.exists():
            return
        try:
            data = json.loads(_METRICS_FILE.read_text(encoding="utf-8"))
            runs: list = data.get("runs", [])
            runs.append({
                "run_id": self._result.run_id,
                "mode": self.mode.value,
                "providers": self._result.providers.names,
                "degraded": self._result.degraded_providers,
                "errors": len(self._result.errors),
                "stages": self._result.stages_completed,
            })
            data["runs"] = runs[-100:]  # keep last 100 runs only
            data["last_updated"] = self._result.finished_at

            # ── Compute aggregate metrics from run history ──
            recent = runs[-30:]  # last 30 runs for aggregation
            if recent:
                total_runs = len(recent)
                error_runs = sum(1 for r in recent if r.get("errors", 0) > 0)
                refresh_runs = [r for r in recent if r.get("mode") == "refresh"]
                read_runs = [r for r in recent if r.get("mode") == "read"]

                # Provider coverage: how many distinct providers appeared
                all_providers: set = set()
                for r in recent:
                    for p in r.get("providers", []):
                        all_providers.add(p)

                # Stage completion rate
                full_stage_runs = sum(
                    1 for r in recent
                    if len(r.get("stages", [])) >= 5  # all 5 stages
                )

                data["aggregate_metrics"] = {
                    "window": f"last_{total_runs}_runs",
                    "total_runs": total_runs,
                    "refresh_runs": len(refresh_runs),
                    "read_runs": len(read_runs),
                    "error_rate": round(error_runs / total_runs, 3) if total_runs else 0,
                    "stage_completion_rate": round(full_stage_runs / total_runs, 3) if total_runs else 0,
                    "distinct_providers": sorted(all_providers),
                    "provider_count": len(all_providers),
                    "last_refresh_run": refresh_runs[-1]["run_id"] if refresh_runs else None,
                    "last_read_run": read_runs[-1]["run_id"] if read_runs else None,
                }

            metrics_text = json.dumps(data, indent=2, ensure_ascii=False)

            def _legacy() -> None:
                tmp = _METRICS_FILE.with_suffix(".json.tmp")
                tmp.write_text(metrics_text, encoding="utf-8")
                tmp.replace(_METRICS_FILE)  # os.replace is atomic and works on Windows
            work_publication.publish_text(_METRICS_FILE, metrics_text, legacy=_legacy)
        except Exception as exc:
            log.warning("eval_metrics_update_failed error=%s", exc)
            pass

    def _resolve_entity_id(self, semantic_ref: str, surface: str) -> str | None:
        """Two-step entity ID resolution (G7/F21).

        Step 1: Check cache (tmp/.m365_query_cache.json) with TTL from
                entity_cache_ttl_hours in work_connector_policy.yaml.
        Step 2: If cache miss or expired, perform targeted MCP query → concrete ID.
        Step 3: Write result back to cache.

        Returns the resolved concrete entity ID, or None on failure.
        """
        import time as _time

        _ENTITY_CACHE_FILE = _REPO_ROOT / "tmp" / ".m365_query_cache.json"

        # Load policy TTL (default 4h per B1/G7)
        try:
            from lib.work_connector_router import load_policy as _load_policy  # type: ignore
            policy = _load_policy()
            ttl_hours = float(policy.get("entity_cache_ttl_hours", 4))
        except Exception:
            ttl_hours = 4.0
        ttl_secs = ttl_hours * 3600

        # Step 1: Check cache
        cache: dict = {}
        if _ENTITY_CACHE_FILE.exists():
            try:
                cache = json.loads(_ENTITY_CACHE_FILE.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                cache = {}
        entry = cache.get(semantic_ref)
        if entry and isinstance(entry, dict):
            resolved_at = float(entry.get("resolved_at", 0))
            if (_time.time() - resolved_at) < ttl_secs:
                return entry.get("id")

        # Step 2: Targeted MCP query → concrete ID (G7: semantic ref → targeted query → concrete ID)
        # OQ-1 (P0 BLOCKING): MCP batch token unresolved — log and return None until resolved.
        log.warning(
            "entity_id_resolution_blocked ref=%r surface=%r "
            "(OQ-1: Python batch MCP token unresolved — targeted query skipped)",
            semantic_ref, surface,
        )
        return None

        # --- Post-OQ-1: when MCP token is available, replace above with: ---
        # concrete_id = _run_targeted_mcp_query(semantic_ref, surface)
        # if concrete_id:
        #     cache[semantic_ref] = {
        #         "id": concrete_id,
        #         "resolved_at": _time.time(),
        #         "surface": surface,
        #     }
        #     _ENTITY_CACHE_FILE.parent.mkdir(parents=True, exist_ok=True)
        #     _tmp = _ENTITY_CACHE_FILE.with_suffix(".json.tmp")
        #     _tmp.write_text(json.dumps(cache, indent=2), encoding="utf-8")
        #     _tmp.replace(_ENTITY_CACHE_FILE)  # atomic write (G5)
        # return concrete_id


# ---------------------------------------------------------------------------
# Convenience factory functions
# ---------------------------------------------------------------------------

def run_read_loop() -> LoopResult:
    """Run the fast read path. Use for /work, /work pulse, /work prep, etc."""
    return WorkLoop(mode=LoopMode.READ).run()


def run_refresh_loop() -> LoopResult:
    """Run the live refresh path. Use for /work refresh only."""
    return WorkLoop(mode=LoopMode.REFRESH).run()


# ---------------------------------------------------------------------------
# CLI entry point  (§8.7 fallback path: python scripts/work_loop.py --mode refresh)
# ---------------------------------------------------------------------------

def _render_refresh_briefing(result: LoopResult, state_dir: Path) -> str:
    """Render the work briefing with same-refresh WorkIQ blocks from state_dir only."""
    from work import briefing, helpers  # lazy import

    saved = (briefing._WORK_STATE_DIR, helpers._WORK_STATE_DIR)
    briefing._WORK_STATE_DIR = helpers._WORK_STATE_DIR = state_dir
    try:
        return briefing.cmd_work(
            workiq_blocks=result.workiq_blocks, workiq_gaps=result.workiq_gaps,
        )
    finally:
        briefing._WORK_STATE_DIR, helpers._WORK_STATE_DIR = saved


def _refresh_status(result: LoopResult, exit_code: int) -> tuple[str, list[str]]:
    domains = dict.fromkeys((*_REQUIRED_REFRESH_DOMAINS, *result.domains_refreshed))
    labels = {name: "messages" if name == "comms" else name for name in domains}
    saved = [label for name, label in labels.items() if name in result.domains_refreshed]
    missing = [label for name, label in labels.items() if name not in result.domains_refreshed]
    missing.extend(result.failed_sources)
    parts = [f"NOT SAVED: {', '.join(missing)}."] if missing else []
    if exit_code and not missing:
        parts.append("REFRESH FAILED.")
    if saved:
        parts.append(f"SAVED: {', '.join(saved)}.")
    reasons = []
    if exit_code:
        reasons = [error for error in result.errors if _optional_error(error) is None]
        if not reasons:
            reasons = [warning for warning in result.warnings] or [
                f"{provider}: failed" for provider in result.degraded_providers if _optional_provider(provider) is None
            ]
        if not reasons:
            reasons = ["required Work data was not refreshed or is stale"]
        parts.append(f"Reason: {' '.join('; '.join(reasons).split())}")
    return " ".join(parts), reasons


def main(argv: Optional[list[str]] = None) -> int:
    """
    CLI entry point for the Work Operating Loop.

    This is the direct fallback for /work refresh when Background agent CLI is
    unavailable (§21.1, refresh.md fallback path).

    Usage:
      python scripts/work_loop.py --mode refresh
      python scripts/work_loop.py --mode read --quiet
    """
    global _WORK_STATE_DIR, _SUMMARY_FILE, _AUDIT_FILE, _METRICS_FILE  # noqa: PLW0603

    parser = argparse.ArgumentParser(
        description=(
            "Artha Work OS — operating loop (§8.5). "
            "Primary /work refresh fallback when Background agent is unavailable."
        )
    )
    parser.add_argument(
        "--mode", "-m",
        choices=["read", "refresh"],
        required=True,
        help="Execution mode: 'read' (fast, from cached state) or 'refresh' (live connector run)",
    )
    parser.add_argument(
        "--state-dir",
        default=str(_WORK_STATE_DIR),
        help="Override state/work/ directory (for testing)",
    )
    parser.add_argument(
        "--quiet", "-q",
        action="store_true",
        help="Suppress output to stdout; exit code indicates success (0) or errors (1)",
    )
    args = parser.parse_args(argv)

    # Allow test override of state dir
    if args.state_dir != str(_WORK_STATE_DIR):
        _WORK_STATE_DIR = Path(args.state_dir)
        _SUMMARY_FILE = _WORK_STATE_DIR / "work-summary.md"
        _AUDIT_FILE = _WORK_STATE_DIR / "work-audit.md"
        _METRICS_FILE = _WORK_STATE_DIR / "eval" / "work-metrics.json"

    mode = LoopMode(args.mode)
    t0 = time.monotonic()
    loop = WorkLoop(mode=mode)
    result = loop.run()
    elapsed = time.monotonic() - t0

    link_note = live_note = ""
    if mode == LoopMode.REFRESH and not (loop._refresh_policy_blocked or loop._background_agent_writer_unverified):
        try:
            import work.addon_question_link as link  # noqa: PLC0415
            link_note = link.refresh(_WORK_STATE_DIR)
        except ModuleNotFoundError as exc:
            link_note = ("Question link: not installed." if exc.name == "work.addon_question_link"
                         else f"Question link: request not written ({type(exc).__name__})")
        except Exception as exc:  # noqa: BLE001 - the link is optional
            link_note = f"Question link: request not written ({type(exc).__name__})"
        try:
            from work import live_sources, work_map  # noqa: PLC0415
            live_note = work_map.refresh(_WORK_STATE_DIR)
            if failed := work_map.failing(work_map.load(_WORK_STATE_DIR)):
                if len(failed) == len(work_map.load(_WORK_STATE_DIR)["queries"]):  # single queries only warn
                    result.failed_sources.append("work map")
                result.warnings.append(f"Work map: queries failed: {', '.join(failed)}")
            if asked := live_sources.questions(_WORK_STATE_DIR):
                live_note += f"\nMicrosoft 365 questions to ask now:\n{asked}"
        except Exception as exc:  # noqa: BLE001 - reported, and the rest of the refresh still counts
            result.failed_sources.append("work map")
            result.warnings.append(f"Work map and live data: not refreshed ({type(exc).__name__}: {exc})")
            live_note = ""
    refresh_code = None
    quiet_reasons = []
    if mode == LoopMode.REFRESH:
        refresh_code = _refresh_exit_code(result)
        if not args.quiet or refresh_code:
            status_line, reasons = _refresh_status(result, refresh_code)
            if args.quiet:
                quiet_reasons = reasons
                print(status_line, file=sys.stderr)
            else:
                print(status_line, flush=True)
        if not args.quiet:
            if link_note:
                print(link_note)
            if live_note:
                print(live_note)

    if not args.quiet:
        providers_str = ", ".join(result.providers.names) or "none"
        stages_str = ", ".join(result.stages_completed) or "none"
        status = "failed" if refresh_code else "complete"
        print(
            f"Work loop ({mode.value}) {status} — "
            f"stages: {stages_str} | "
            f"providers: {providers_str} | "
            f"elapsed: {elapsed:.1f}s"
        )
        for err in result.errors:
            if mode != LoopMode.REFRESH or _optional_error(err) is None:
                print(f"⚠  {err}", file=sys.stderr)
        if mode == LoopMode.REFRESH:
            for warning in _refresh_warnings(result) + [f"⚠  {note}" for note in result.warnings]:
                print(warning, file=sys.stderr)
            print(f"Domains refreshed: {', '.join(result.domains_refreshed) or 'none'}")
            if result.freshness_table:
                print(result.freshness_table)
            print(_render_refresh_briefing(result, _WORK_STATE_DIR))
        if mode == LoopMode.READ:
            if result.is_stale:
                print("⚠  Work data is stale — run with --mode refresh to update.", file=sys.stderr)
            else:
                print(_render_refresh_briefing(result, _WORK_STATE_DIR))
    elif mode == LoopMode.REFRESH:
        for err in result.errors:
            if _optional_error(err) is None and err not in quiet_reasons:
                print(f"⚠  {err}", file=sys.stderr)
        for warning in _refresh_warnings(result) + [f"⚠  {note}" for note in result.warnings if note not in quiet_reasons]:
            print(warning, file=sys.stderr)

    if refresh_code is not None:
        return refresh_code
    fatal_errors = [e for e in result.errors if not any(
        tag in e for tag in result.degraded_providers
    )]
    return 1 if (fatal_errors and not result.stages_completed) else 0


if __name__ == "__main__":
    sys.exit(main())
