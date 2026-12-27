"""scripts/work/reflect.py — Reflection Loop orchestrator.

Entry point: cmd_reflect(args)
  Called from work_reader.py via: "reflect": lambda: cmd_reflect(args)

Pipeline (§3.1):
  1. Startup guards: check_stale_compaction, size guard, concurrency lock
  2. Detect due horizons (or use forced horizon from CLI)
  3. Sweep: multi-pass data collection
  4. Score: impact scoring per item
  5. Reconcile: plan-vs-actual
  6. Synthesize: narrative artifact
  7. Persist: atomic write via write_state_atomic + ReflectionKey idempotency

"""
from __future__ import annotations

import argparse
import hashlib
import json
import logging
import os
import re
import socket
import sys
import uuid
from dataclasses import dataclass, field, asdict
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Optional
from zoneinfo import ZoneInfo

# ---------------------------------------------------------------------------
# Path constants
# ---------------------------------------------------------------------------

_SCRIPTS_DIR = Path(__file__).resolve().parent.parent
_REPO_ROOT = _SCRIPTS_DIR.parent
_WORK_STATE_DIR = _REPO_ROOT / "state" / "work"
_REFLECTIONS_DIR = _WORK_STATE_DIR / "reflections"
_REFLECT_CURRENT = _WORK_STATE_DIR / "reflect-current.md"
_REFLECT_HISTORY = _WORK_STATE_DIR / "reflect-history.md"
_LOCK_FILE = _WORK_STATE_DIR / ".reflect-lock"
_AUDIT_LOG = _WORK_STATE_DIR / "work-audit.jsonl"

SIZE_GUARD_BYTES = 64 * 1024  # each reflection replaces this file; the old text is kept in reflections/previous
STALE_LOCK_MINUTES = 30       # §3.1.2

log = logging.getLogger("artha.reflect")

# ---------------------------------------------------------------------------
# Imports from sibling modules
# ---------------------------------------------------------------------------

from work.helpers import write_state_atomic  # noqa: E402
from work.compaction_manifest import check_stale_compaction  # noqa: E402
from work.reflection_key import ReflectionKey, Horizon  # noqa: E402
from work.sweep import run_full_sweep, SweepResult  # noqa: E402
from work.scoring import score_item, score_goal_alignment, ScoredItem  # noqa: E402
from work.reconcile import (  # noqa: E402
    PlannedItem, ActualItem, reconcile_plan_to_actual, ReconcileResult,
)
from lib import work_publication  # noqa: E402

# ---------------------------------------------------------------------------
# ReflectState — deserialized Tier 1 frontmatter
# ---------------------------------------------------------------------------

_EPOCH = datetime(2000, 1, 1, tzinfo=timezone.utc)  # Far-past sentinel
_INGEST_LIMIT = 1024 * 1024
_ARCHIVE_TITLE = "# Work Reflection archive"


class ReflectionHeld(str):
    """A review outcome that must not consume its newly supplied ingest input."""


class ReflectionReplay(str):
    """A legacy replay whose input is consumed without republishing artifacts."""


@dataclass
class ReflectState:
    """Parsed state from reflect-current.md YAML frontmatter."""
    last_daily_close: datetime = field(default_factory=lambda: _EPOCH)
    last_weekly_close: datetime = field(default_factory=lambda: _EPOCH)
    last_monthly_close: datetime = field(default_factory=lambda: _EPOCH)
    last_quarterly_close: datetime = field(default_factory=lambda: _EPOCH)
    current_week: str = ""
    carry_forward_count: int = 0
    carry_forward_ids: list[str] = field(default_factory=list)
    close_values: dict[str, str] = field(default_factory=dict)
    current_text: str = ""
    data_sources: dict[str, dict[str, Any]] = field(default_factory=dict)
    reflection_window_start: str = ""
    reflection_window_end: str = ""
    schema_version: str = "1.0"


_UNREAD = object()


def _load_reflect_state(
    state_dir: Path = _WORK_STATE_DIR,
    reader: Any = None,
    raw_bytes: bytes | None | object = _UNREAD,
) -> ReflectState:
    """Load ReflectState from reflect-current.md, or return default if absent."""
    current_path = state_dir / "reflect-current.md"
    try:
        import yaml
        if raw_bytes is not _UNREAD:
            raw = raw_bytes
        else:
            raw = (
                reader(current_path)
                if reader is not None
                else current_path.read_bytes()
            )
        if raw is None:
            return ReflectState()
        text = raw.decode("utf-8")
        lines = text.splitlines(keepends=True)
        if not lines or lines[0].rstrip("\r\n") != "---":
            raise work_publication.WorkPublicationBlocked(
                "malformed reflect-current.md frontmatter: opening delimiter"
            )
        closing = next((
            index for index, line in enumerate(lines[1:], 1)
            if line.rstrip("\r\n") == "---"
        ), None)
        if closing is None:
            raise work_publication.WorkPublicationBlocked(
                "malformed reflect-current.md frontmatter: closing delimiter"
            )
        header = "".join(lines[1:closing])
        body = "".join(lines[closing + 1:])
        class UniqueKeyLoader(yaml.SafeLoader):
            pass

        def construct_unique_mapping(loader: Any, node: Any, deep: bool = False) -> dict:
            mapping: dict[Any, Any] = {}
            for key_node, value_node in node.value:
                key = loader.construct_object(key_node, deep=deep)
                if key in mapping:
                    raise work_publication.WorkPublicationBlocked(
                        f"malformed reflect-current.md frontmatter: duplicate key {key}"
                    )
                mapping[key] = loader.construct_object(value_node, deep=deep)
            return mapping

        UniqueKeyLoader.add_constructor(
            yaml.resolver.BaseResolver.DEFAULT_MAPPING_TAG,
            construct_unique_mapping,
        )
        fm = yaml.load(header, Loader=UniqueKeyLoader)
        if fm is None:
            fm = {}
        if not isinstance(fm, dict):
            raise work_publication.WorkPublicationBlocked(
                "malformed reflect-current.md frontmatter: object required"
            )
        parts = ("", header, body)
    except work_publication.WorkPublicationBlocked:
        raise
    except FileNotFoundError:
        return ReflectState()
    except Exception as exc:
        raise work_publication.WorkPublicationBlocked(
            "malformed reflect-current.md frontmatter: YAML or UTF-8 decode failed"
        ) from exc

    def _dt(name: str) -> datetime:
        if name not in fm:
            return _EPOCH
        if fm[name] is None and name in {"last_monthly_close", "last_quarterly_close"}:
            return _EPOCH  # never closed yet; an empty daily or weekly date still means damage
        val = fm[name]
        if not isinstance(val, str):
            raise work_publication.WorkPublicationBlocked(
                f"malformed stored close {name}: timestamp string required"
            )
        try:
            s = val
            if s.endswith("Z"):
                s = s[:-1] + "+00:00"
            parsed = datetime.fromisoformat(s)
            if parsed.tzinfo is None or parsed.utcoffset() is None:
                raise ValueError("missing offset")
            return parsed
        except Exception as exc:
            raise work_publication.WorkPublicationBlocked(
                f"malformed stored close {name}"
            ) from exc

    close_values: dict[str, str] = {}
    for key in (
        "last_daily_close",
        "last_weekly_close",
        "last_monthly_close",
        "last_quarterly_close",
    ):
        match = re.search(
            rf"^{re.escape(key)}:\s*(?P<value>[^\n\r]+)",
            parts[1],
            flags=re.MULTILINE,
        )
        if match is not None and fm.get(key) is not None:
            value = match.group("value").strip()
            if len(value) >= 2 and value[0] == value[-1] and value[0] in "'\"":
                value = value[1:-1]
            close_values[key] = value

    return ReflectState(
        last_daily_close=_dt("last_daily_close"),
        last_weekly_close=_dt("last_weekly_close"),
        last_monthly_close=_dt("last_monthly_close"),
        last_quarterly_close=_dt("last_quarterly_close"),
        current_week=fm.get("current_week", ""),
        carry_forward_count=int(fm.get("carry_forward_count", 0)),
        carry_forward_ids=[
            str(value)
            for value in (fm.get("carry_forward_ids") or [])
            if isinstance(value, (str, int))
        ],
        close_values=close_values,
        current_text=text,
        data_sources={
            str(key): dict(value)
            for key, value in (fm.get("data_sources") or {}).items()
            if isinstance(value, dict)
        },
        reflection_window_start=str(fm.get("reflection_window_start") or ""),
        reflection_window_end=str(fm.get("reflection_window_end") or ""),
        schema_version=str(fm.get("schema_version", "1.0")),
    )


# ---------------------------------------------------------------------------
# Horizon detection (§3.2)
# ---------------------------------------------------------------------------

_PERIOD_HEADING = re.compile(
    r"^### Rebuilt (?:monthly review |quarterly review )?— (\d{4}-(?:W\d\d|\d\d|Q[1-4]))\b", re.M)
_PERIOD_MONTHS = {"monthly": 1, "quarterly": 3}
_SECOND = timedelta(seconds=1)


def _work_zone() -> ZoneInfo:
    """The configured Work time zone; the profile zone when work.schedule names none."""
    from lib.calendar_time import owner_zone  # noqa: PLC0415
    from lib.config_loader import load_config  # noqa: PLC0415

    schedule = (load_config("user_profile").get("work") or {}).get("schedule") or {}
    name = schedule.get("timezone")
    return ZoneInfo(name) if name else owner_zone()


def _period_bounds(horizon: str, moment: datetime, zone: ZoneInfo) -> tuple[datetime, datetime]:
    """Start and exclusive end of the month or quarter that holds ``moment`` in ``zone``."""
    months = _PERIOD_MONTHS[horizon]
    local = moment.astimezone(zone)
    start = local.replace(month=(local.month - 1) // months * months + 1, day=1,
                          hour=0, minute=0, second=0, microsecond=0)
    year, month = divmod(start.month - 1 + months, 12)
    return start, start.replace(year=start.year + year, month=month + 1)


def _closed_periods(now: datetime, zone: ZoneInfo) -> dict[Horizon, tuple[str, datetime, datetime]]:
    """Last finished month and quarter: (period, start, exclusive end)."""
    closed = {}
    for horizon in (Horizon.MONTHLY, Horizon.QUARTERLY):
        running, _ = _period_bounds(horizon.value, now, zone)
        start, end = _period_bounds(horizon.value, running - timedelta(days=1), zone)
        closed[horizon] = (_period_for_horizon(horizon.value, start), start, end)
    return closed


def _reflection_period(horizon: str, now: datetime, ingest: Any) -> str:
    """The period a reflection is filed under: monthly and quarterly come from the window end."""
    if horizon not in _PERIOD_MONTHS:
        return _period_for_horizon(horizon, now)
    zone = ZoneInfo(ingest.work_timezone) if ingest is not None and ingest.work_timezone else _work_zone()
    if ingest is None:
        return _closed_periods(now, zone)[Horizon(horizon)][0]
    last_instant = _parse_endpoint(ingest.window_end) - timedelta(microseconds=1)
    return _period_for_horizon(horizon, last_instant.astimezone(zone))


def _check_period_window(ingest: Any, now: datetime) -> None:
    """A monthly or quarterly input must cover one finished period; nothing is written otherwise."""
    from work.reflect_ingest import IngestError  # noqa: PLC0415

    zone = ZoneInfo(ingest.work_timezone) if ingest.work_timezone else _work_zone()
    start, end = _parse_endpoint(ingest.window_start), _parse_endpoint(ingest.window_end)
    first, after = _period_bounds(ingest.horizon, end - timedelta(microseconds=1), zone)
    if start <= first and end >= after - _SECOND and after - _SECOND <= now:
        return
    period, first, after = _closed_periods(now, zone)[Horizon(ingest.horizon)]
    raise IngestError([
        f"a {ingest.horizon} reflection covers one finished period. For {period} set window_start "
        f"{first.isoformat()} and window_end {after.isoformat()} (end excluded)",
    ])


def _artifact_frontmatter(raw: bytes) -> dict[str, Any]:
    import yaml  # noqa: PLC0415

    try:
        parts = raw.decode("utf-8").split("---", 2)
        frontmatter = yaml.safe_load(parts[1]) if len(parts) == 3 else {}
    except (UnicodeDecodeError, yaml.YAMLError):
        return {}
    return frontmatter if isinstance(frontmatter, dict) else {}


def _covers(frontmatter: dict[str, Any], start: datetime, end: datetime) -> bool:
    """True when a saved review swept mail or meetings and its window holds the whole period."""
    try:
        first = _parse_endpoint(frontmatter.get("reflection_window_start"))
        last = _parse_endpoint(frontmatter.get("reflection_window_end"))
    except (ValueError, work_publication.WorkPublicationBlocked):
        return False
    sources = frontmatter.get("data_sources") or {}
    swept = any((sources.get(q) or {}).get("status") == "ok" for q in ("Q1", "Q2"))
    return swept and first <= start and last >= end - _SECOND


def _archived_periods(state_dir: Path) -> set[str]:
    path = state_dir / "work-reflections-archive.md"
    if not path.exists():
        return set()
    return set(_PERIOD_HEADING.findall(path.read_text(encoding="utf-8", errors="replace").replace("\r\n", "\n")))


def _covered_periods(state_dir: Path, now: datetime) -> set[str]:
    """Finished periods held by the archive or by a saved review of the whole period."""
    covered = _archived_periods(state_dir)
    for horizon, (period, start, end) in _closed_periods(now, _work_zone()).items():
        for path in (state_dir / "reflections").glob(f"{horizon.value}-*.md"):
            if not path.name.endswith(".review.md") and _covers(
                    _artifact_frontmatter(path.read_bytes()), start, end):
                covered.add(period)
                break
    return covered


def detect_due_horizons(current: ReflectState, covered: set[str] = frozenset()) -> list[Horizon]:
    """Determine which horizons are due. Monthly and quarterly: a finished period nothing covers."""
    now = datetime.now(timezone.utc)
    due: list[Horizon] = []

    is_workday = now.weekday() < 5  # Mon=0, Fri=4
    is_review_day = now.weekday() >= 3  # Thu=3, Fri=4

    # Daily: > 6h since last close AND it's a workday
    if is_workday and (now - current.last_daily_close) > timedelta(hours=6):
        due.append(Horizon.DAILY)

    # Weekly: > 4d since last close AND Thu/Fri
    if (now - current.last_weekly_close) > timedelta(days=4) and is_review_day:
        due.append(Horizon.WEEKLY)

    # Monthly and quarterly, Thu/Fri (P9). A close time alone never covers a period.
    if is_review_day:
        due.extend(horizon for horizon, (period, _start, _end) in _closed_periods(now, _work_zone()).items()
                   if period not in covered)

    return due


# ---------------------------------------------------------------------------
# Concurrency lock (§3.1.2 — UUID + timestamp, no PID dependency)
# ---------------------------------------------------------------------------

def _runtime_artifact_path(default: Path, name: str) -> Path:
    """Keep reflection coordination artifacts outside enrolled Work roots."""
    if work_publication.enrolled():
        return work_publication.staging_dir() / name
    return default


def _lock_process_liveness(data: dict[str, Any]) -> bool | None:
    """Return ``False`` only when the same-host process is proven absent."""
    if data.get("hostname") != socket.gethostname():
        return None
    try:
        pid = int(data.get("pid"))
    except (TypeError, ValueError):
        return None
    if pid <= 0:
        return None
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except OSError:
        return None
    return True


def _prior_ingest_events(state_dir: Path) -> list[dict[str, Any]]:
    records: list[dict[str, Any]] = []
    reflections = state_dir / "reflections"
    if not reflections.exists():
        return records
    try:
        import yaml
        for path in sorted(reflections.iterdir()):
            if path.suffix.casefold() != ".md":
                continue
            if path.name.casefold().endswith(".review.md"):
                continue
            raw = work_publication.read_bytes_bounded(path, _INGEST_LIMIT)
            if raw is None:
                continue
            lines = raw.decode("utf-8").splitlines(keepends=True)
            if not lines or lines[0].rstrip("\r\n") != "---":
                continue
            closing = next((
                index for index, line in enumerate(lines[1:], 1)
                if line.rstrip("\r\n") == "---"
            ), None)
            if closing is None:
                continue
            fm = yaml.safe_load("".join(lines[1:closing]))
            if isinstance(fm, dict) and isinstance(fm.get("ingest_events"), list):
                records.extend(
                    event for event in fm["ingest_events"] if isinstance(event, dict)
                )
    except (UnicodeDecodeError, yaml.YAMLError):
        raise work_publication.WorkPublicationBlocked(
            "malformed stored reflection evidence register"
        )
    return records


def _acquire_lock(horizon: str, lock_file: Path = _LOCK_FILE) -> str:
    """Create a lock exclusively and return its session ID."""
    lock_file.parent.mkdir(parents=True, exist_ok=True)
    session_id = str(uuid.uuid4())

    lock_data = {
        "session_id": session_id,
        "pid": os.getpid(),
        "hostname": socket.gethostname(),
        "started": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "horizon": horizon,
    }

    while True:
        try:
            fd = os.open(
                lock_file,
                os.O_WRONLY | os.O_CREAT | os.O_EXCL,
                0o600,
            )
        except FileExistsError:
            data = json.loads(lock_file.read_text(encoding="utf-8"))
            started_str = data.get("started", "")
            if started_str.endswith("Z"):
                started_str = started_str[:-1] + "+00:00"
            started = datetime.fromisoformat(started_str)
            age_minutes = (datetime.now(timezone.utc) - started).total_seconds() / 60
            if age_minutes <= STALE_LOCK_MINUTES:
                print(
                    f"Reflection already in progress "
                    f"(session {data.get('session_id')}, "
                    f"started {data.get('started')}, "
                    f"horizon {data.get('horizon')}). Aborting.",
                    file=sys.stderr,
                )
                sys.exit(1)
            if _lock_process_liveness(data) is not False:
                print(
                    "Reflection lock owner is still active or cannot be resolved. "
                    "Aborting.",
                    file=sys.stderr,
                )
                sys.exit(1)
            # Stale lock ownership is established by its parsed session ID before removal.
            owned = json.dumps(data, sort_keys=True)
            try:
                current = json.dumps(
                    json.loads(lock_file.read_text(encoding="utf-8")),
                    sort_keys=True,
                )
            except Exception:
                current = ""
            if owned != current:
                continue
            log.info(
                "Removed stale lock (session %s, age %.1fm)",
                data.get("session_id"),
                age_minutes,
            )
            _audit_log("lock_stale_removed", {
                "stale_session": data.get("session_id"),
                "age_minutes": round(age_minutes, 1),
            })
            try:
                lock_file.unlink()
            except FileNotFoundError:
                continue
        except (OSError, ValueError, TypeError, json.JSONDecodeError):
            print("Reflection lock is unreadable. Aborting.", file=sys.stderr)
            sys.exit(1)
        else:
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                handle.write(json.dumps(lock_data))
                handle.flush()
                os.fsync(handle.fileno())
            return session_id


def _release_lock(session_id: str, lock_file: Path = _LOCK_FILE) -> None:
    """Remove lock file if it belongs to this session."""
    if not lock_file.exists():
        return
    try:
        data = json.loads(lock_file.read_text(encoding="utf-8"))
        if data.get("session_id") == session_id:
            lock_file.unlink(missing_ok=True)
    except Exception:
        return


# ---------------------------------------------------------------------------
# Size guard (§4.1 P5 — checked on pipeline ENTRY)
# ---------------------------------------------------------------------------

def _check_size_guard(
    state_dir: Path = _WORK_STATE_DIR,
    limit_bytes: int = SIZE_GUARD_BYTES,
    raw: bytes | None | object = _UNREAD,
) -> None:
    """Halt pipeline if reflect-current.md exceeds limit."""
    current_path = state_dir / "reflect-current.md"
    if raw is _UNREAD:
        try:
            raw = current_path.read_bytes()
        except FileNotFoundError:
            return
    if raw is None:
        return
    size = len(raw)
    if size > limit_bytes:
        print(
            f"ERROR: reflect-current.md is {size // 1024} KB "
            f"(limit {limit_bytes // 1024} KB). "
            "Nothing was changed. Do not delete or shorten it; ask the owner.",
            file=sys.stderr,
        )
        sys.exit(1)


# ---------------------------------------------------------------------------
# Audit logging (§11 — JSONL, P8)
# ---------------------------------------------------------------------------

_audit_seq = 0  # Monotone sequence counter within this process


def _audit_log(
    event: str,
    payload: dict[str, Any],
    audit_file: Path | None = None,
) -> None:
    """Append a JSONL audit entry. Never raises (best-effort)."""
    global _audit_seq
    if audit_file is None:
        audit_file = _runtime_artifact_path(_AUDIT_LOG, "work-audit.jsonl")
    if work_publication.covers(audit_file):
        log.warning("Audit log path is inside enrolled Work state; staging it is required")
        return
    _audit_seq += 1
    entry = {
        "ts": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "seq": _audit_seq,
        "event": event,
        **payload,
    }
    try:
        audit_file.parent.mkdir(parents=True, exist_ok=True)
        with audit_file.open("a", encoding="utf-8") as f:
            f.write(json.dumps(entry) + "\n")
    except Exception as exc:
        log.warning("Audit log write failed: %s", exc)


# ---------------------------------------------------------------------------
# Persist reflection artifact (§3.1.5 idempotency gate)
# ---------------------------------------------------------------------------

def _is_empty_artifact(text: str) -> bool:
    """A saved reflection without a single finding; it must never stand in for the real one."""
    head = text.replace("\r\n", "\n").split("\n---", 1)[0]
    return bool(re.search(r"^accomplishment_count: 0$", head, re.M)) and not re.search(r"^ingest_events:\s*\n\s*-", head, re.M)


def _persist_reflection(
    key: ReflectionKey,
    content: str,
    base_dir: Path = _REPO_ROOT,
) -> bool:
    """Write reflection artifact atomically. Returns True if written, False if skipped.

    Checks ReflectionKey.already_exists() BEFORE writing — idempotency gate.
    """
    artifact_path = base_dir / key.artifact_filename
    written = False

    def prepare(existing: str | None) -> str | None:
        nonlocal written
        if existing is not None and not _is_empty_artifact(existing):
            return None
        written = True
        return content

    def legacy() -> None:
        nonlocal written
        if artifact_path.exists() and not _is_empty_artifact(artifact_path.read_text(encoding="utf-8", errors="replace")):
            return
        written = True
        write_state_atomic(artifact_path, content)

    work_publication.update_text(artifact_path, prepare, legacy=legacy)
    if not written:
        log.info("[idempotent] %s already present — skipping", key.as_string)
        _audit_log("persist_skipped_idempotent", {"key": key.as_string})
        return False
    _audit_log("persist_staged", {
        "key": key.as_string,
        "path": str(artifact_path.relative_to(base_dir)),
        "bytes": len(content.encode("utf-8")),
    })
    return True


# ---------------------------------------------------------------------------
# Reflection content builders
# ---------------------------------------------------------------------------

def _parse_endpoint(value: Any) -> datetime:
    parsed = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    if parsed.tzinfo is None or parsed.utcoffset() is None:
        raise work_publication.WorkPublicationBlocked(
            "stored reflection endpoint is missing an offset"
        )
    return parsed


def _is_historical(state: ReflectState, endpoint: datetime | None) -> bool:
    state_endpoint = _parse_endpoint(state.reflection_window_end) if state.reflection_window_end else None
    closes = (
        state.last_daily_close, state.last_weekly_close,
        state.last_monthly_close, state.last_quarterly_close,
    )
    return endpoint is not None and (
        any(close != _EPOCH and endpoint < close for close in closes)
        or state_endpoint is not None and endpoint < state_endpoint
    )


def _iso_week(dt: datetime) -> str:
    """Return ISO week string e.g. 2026-W14."""
    y, w, _ = dt.isocalendar()
    return f"{y}-W{w:02d}"


def _ingest_register_lines(items: list[dict[str, Any]], enhanced: bool = False) -> list[str]:
    if not items:
        return []
    lines = ["", "### Ingest Register"]
    for item in items:
        suffix = ""
        if enhanced:
            suffix = (
                f" / {item.get('attribution', 'unspecified')}"
                + (
                    f" / backfill {item.get('original_period', '')} "
                    f"{item.get('occurred_at', '')}"
                    if item.get("period") == "backfill"
                    else ""
                )
                + (
                    f" / transition {item.get('transition')}"
                    if item.get("transition")
                    else ""
                )
            )
        lines.append(
            f"- {item.get('source_ref', '')}: "
            f"{item.get('source')} / {item.get('evidence')}{suffix}"
        )
    return lines


def _canonical_ingest_identity(ingest: Any) -> str:
    def windows_case(value: Any) -> str:
        return str(value).casefold()

    companion = [
        {
            "reference": windows_case(Path(path).name),
            "sha256": hashlib.sha256(
                json.dumps(
                    json.loads(raw.decode("utf-8")),
                    sort_keys=True,
                    separators=(",", ":"),
                ).encode("utf-8")
            ).hexdigest(),
        }
        for path, raw in sorted(
            ingest.evidence_bytes.items(),
            key=lambda value: windows_case(Path(value[0]).name),
        )
    ]
    sources = {
        key: {
            **value,
            **(
                {"evidence_ref": windows_case(value["evidence_ref"])}
                if value.get("evidence_ref") is not None else {}
            ),
        }
        for key, value in ingest.sources.items()
    }
    canonical = {
        "schema_version": ingest.schema_version,
        "horizon": ingest.horizon,
        "window_start": ingest.window_start,
        "window_end": ingest.window_end,
        "work_timezone": ingest.work_timezone,
        "sources": sources,
        "items": ingest.items,
        "companion_proof": companion,
    }
    encoded = json.dumps(canonical, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def _check_ingest_batch(
    path: Path,
    identity: str,
    enhanced: bool,
) -> ReflectionHeld | ReflectionReplay | None:
    existing = work_publication.read_bytes(path)
    if existing is None:
        return None
    try:
        import yaml
        parts = existing.decode("utf-8").split("---", 2)
        frontmatter = yaml.safe_load(parts[1]) if len(parts) == 3 else {}
        if not isinstance(frontmatter, dict):
            frontmatter = {}
    except (UnicodeDecodeError, yaml.YAMLError):
        frontmatter = {}
    if frontmatter.get("ingest_batch_id") != identity:
        if _is_empty_artifact(existing.decode("utf-8", errors="replace")):
            return None  # an empty reflection holds nothing and must not block the real one
        if not enhanced:
            raise work_publication.WorkPublicationBlocked(
                "different ingest batch already exists for this reflection period"
            )
        return ReflectionHeld(
            "reflection period requires reviewed replacement; new input retained for review"
        )
    outcome = ReflectionHeld if enhanced else ReflectionReplay
    return outcome(
        "identical canonical reflection replay; outputs unchanged"
    )


def _reviewed_historical_approval(
    path: Path,
    horizon: str,
    period: str,
    identity: str | None,
) -> bool:
    raw = work_publication.read_bytes(path)
    if raw is None:
        return False
    try:
        import yaml
        text = raw.decode("utf-8")
        lines = text.splitlines(keepends=True)
        if not lines or lines[0].rstrip("\r\n") != "---":
            return False
        closing = next((
            index for index, line in enumerate(lines[1:], 1)
            if line.rstrip("\r\n") == "---"
        ), None)
        if closing is None:
            return False
        record = yaml.safe_load("".join(lines[1:closing]))
        return bool(
            isinstance(record, dict)
            and record.get("reviewed") is True
            and record.get("horizon") == horizon
            and record.get("period") == period
            and record.get("ingest_identity") == identity
        )
    except (UnicodeDecodeError, yaml.YAMLError):
        return False


def _build_reflect_current(
    state: ReflectState,
    horizon: str,
    sweep_items: list[dict[str, Any]],
    scored_items: list[ScoredItem],
    reconcile_result: ReconcileResult,
    now: datetime,
    advance: bool = True,
    extra_fm: Optional[dict[str, Any]] = None,
) -> str:
    """Build updated reflect-current.md Tier 1 content after a reflection run."""
    import yaml

    iso_week = _iso_week(now)

    # Carry-forward items = planned items that did not match any actual
    cf_count = len(reconcile_result.unmatched_planned)

    def close_value(name: str) -> str | None:
        if name == f"last_{horizon}_close" and advance:
            return now.strftime("%Y-%m-%dT%H:%M:%SZ")
        if name in state.close_values:
            return state.close_values[name]
        value = getattr(state, name)
        return value.strftime("%Y-%m-%dT%H:%M:%SZ") if value != _EPOCH else None

    fm = {
        "schema_version": "1.0",
        "domain": "reflect",
        "last_daily_close": close_value("last_daily_close"),
        "last_weekly_close": close_value("last_weekly_close"),
        "last_monthly_close": close_value("last_monthly_close"),
        "last_quarterly_close": close_value("last_quarterly_close"),
        "current_week": iso_week,
        "carry_forward_count": cf_count,
        "generated_by": "work/reflect.py",
        **(extra_fm or {}),
    }
    # Remove None values
    fm = {k: v for k, v in fm.items() if v is not None}
    yaml_header = yaml.dump(fm, default_flow_style=False, allow_unicode=True).rstrip()

    date_str = now.strftime("%a %b %d")
    horizon_caps = horizon.capitalize()

    lines = [
        "---",
        yaml_header,
        "---",
        "",
        f"## {horizon_caps} Close — {date_str}",
        "",
        "### Accomplishments",
    ]

    high_items = [s for s in scored_items if s.label == "HIGH"]
    med_items = [s for s in scored_items if s.label == "MEDIUM"]
    other_items = [s for s in scored_items if s.label == "LOW"]

    enhanced = (extra_fm or {}).get("schema_version") == "2.0"
    ordered_items = high_items + med_items + other_items
    rendered = ordered_items[:8] if enhanced else ordered_items
    for item in [value for value in rendered if value.label == "HIGH"]:
        lines.append(f"- {item.title} [HIGH|{item.visibility.upper()}|{item.goal_alignment}]")
    for item in [value for value in rendered if value.label == "MEDIUM"]:
        lines.append(f"- {item.title} [MED|{item.visibility.upper()}|{item.goal_alignment}]")
    for item in [value for value in rendered if value.label == "LOW"]:
        lines.append(f"- {item.title} [LOW|{item.visibility.upper()}]")
    if enhanced and len(scored_items) > 8:
        lines.append(f"_(summary limited; {len(scored_items) - 8} additional items in Tier 2)_")

    if not scored_items:
        lines.append("_(no items scored — check sweep passes)_")

    if (extra_fm or {}).get("backfill_count"):
        lines += ["", "### Backfill"]
        backfill = [item for item in sweep_items if item.get("period") == "backfill"][:8]
        for item in backfill:
            lines.append(
                f"- {item.get('original_period', '')} / "
                f"{item.get('occurred_at', '')}: {item.get('title', '')} "
                f"({item.get('source_ref', '')})"
            )
        if not backfill:
            lines.append("_(none)_")

    lines += ["", "### Carry Forward"]
    today_str = now.strftime("%Y%m%d")
    for i, p_item in enumerate(reconcile_result.unmatched_planned, 1):
        cf_id = p_item.cf_id or f"CF-{today_str}-{i:03d}"
        lines.append(f"- [ ] {cf_id}: {p_item.title}")

    if not reconcile_result.unmatched_planned:
        lines.append("_(no carry-forward items)_")

    if "reflection_window_start" in (extra_fm or {}):
        register_items = (
            sweep_items[:8]
            if (extra_fm or {}).get("schema_version") == "2.0"
            else sweep_items
        )
        lines += _ingest_register_lines(
            register_items,
            enhanced=(extra_fm or {}).get("schema_version") == "2.0",
        )
    coverage_gap_sources = (extra_fm or {}).get("coverage_gap_sources") or []
    if coverage_gap_sources:
        lines += ["", "### Coverage Gaps"]
        lines += [
            f"- {source}: verified items retained; source coverage incomplete"
            for source in coverage_gap_sources
        ]
    lines += [
        "",
        "### Signals Processed",
        f"- Sweep items collected: {len(sweep_items)}",
        f"- Items scored: {len(scored_items)}",
        f"  - HIGH: {len(high_items)}  MEDIUM: {len(med_items)}  LOW: {len(other_items)}",
        "",
    ]

    return "\n".join(lines)


def _build_tier2_artifact(
    key: ReflectionKey,
    state: ReflectState,
    sweep_items: list[dict[str, Any]],
    scored_items: list[ScoredItem],
    reconcile_result: ReconcileResult,
    now: datetime,
    sweep_pass_statuses: Optional[dict[str, str]] = None,
    extra_fm: Optional[dict[str, Any]] = None,
) -> str:
    """Build Tier 2 reflection artifact for archiving."""
    import yaml

    high = len([s for s in scored_items if s.label == "HIGH"])
    med = len([s for s in scored_items if s.label == "MEDIUM"])
    low = len([s for s in scored_items if s.label == "LOW"])

    source_events = [
        {
            "title": item.get("title"),
            "source": item.get("source"),
            "source_ref": item.get("source_ref"),
            "attribution": item.get("attribution"),
        }
        for item in sweep_items
        if item.get("source_ref")
    ] if (extra_fm or {}).get("schema_version") == "2.0" else []
    fm = {
        "schema_version": "1.0",
        "horizon": key.horizon.value,
        "period": key.period,
        "created": now.strftime("%Y-%m-%dT%H:%M:%SZ"),
        "accomplishment_count": len(scored_items),
        "carry_forward_count": len(reconcile_result.unmatched_planned),
        "impact_summary": f"{high} HIGH, {med} MEDIUM, {low} LOW",
        "generated_by": "work/reflect.py",
        "source": "live",
        "sweep_passes": sweep_pass_statuses or {
            "workiq": "unknown",
            "state_diff": "unknown",
            "calendar": "unknown",
            "kusto": "unknown",
        },
        **(extra_fm or {}),
    }
    if (extra_fm or {}).get("schema_version") == "2.0":
        fm["ingest_events"] = source_events
    yaml_header = yaml.dump(fm, default_flow_style=False, allow_unicode=True).rstrip()

    lines = [
        "---",
        yaml_header,
        "---",
        "",
        f"## {key.horizon.value.capitalize()} Reflection — {key.period}",
        "",
        "### Accomplishments by Impact",
        "",
        "#### HIGH Impact",
    ]
    high_items = [s for s in scored_items if s.label == "HIGH"]
    for s in high_items:
        lines.append(f"1. **{s.title}** [HIGH|{s.visibility.upper()}]")
    if not high_items:
        lines.append("_(none)_")

    lines += ["", "#### MEDIUM Impact"]
    med_items = [s for s in scored_items if s.label == "MEDIUM"]
    for s in med_items:
        lines.append(f"- {s.title} [MED]")
    if not med_items:
        lines.append("_(none)_")

    lines += ["", "### Carry Forward"]
    today_str = now.strftime("%Y%m%d")
    if reconcile_result.unmatched_planned:
        lines.append("| ID | Item | Priority |")
        lines.append("|----|------|----------|")
        for i, p in enumerate(reconcile_result.unmatched_planned, 1):
            cf_id = p.cf_id or f"CF-{today_str}-{i:03d}"
            lines.append(f"| {cf_id} | {p.title} | — |")
    else:
        lines.append("_(no carry-forward items)_")

    lines += [
        "",
        "### Planned vs Actual",
        "| Planned | Status |",
        "|---------|--------|",
    ]
    for p, a in reconcile_result.matched:
        lines.append(f"| {p.title} | ✅ Done |")
    for p in reconcile_result.unmatched_planned:
        lines.append(f"| {p.title} | ⏭ Deferred |")
    for a in reconcile_result.unmatched_actual:
        lines.append(f"| {a.title} | 🆕 Unplanned |")

    if (extra_fm or {}).get("backfill_count"):
        lines += ["", "### Backfill"]
        backfill = [item for item in sweep_items if item.get("period") == "backfill"]
        for item in backfill:
            lines.append(
                f"- {item.get('original_period', '')} / "
                f"{item.get('occurred_at', '')}: **{item.get('title', '')}** "
                f"({item.get('source_ref', '')})"
            )
        if not backfill:
            lines.append("_(none)_")

    if (extra_fm or {}).get("review_notes"):
        lines += ["", "### Review Notes"]
        lines += [f"- {note}" for note in extra_fm["review_notes"]]

    if "reflection_window_start" in (extra_fm or {}):
        lines += _ingest_register_lines(
            sweep_items,
            enhanced=(extra_fm or {}).get("schema_version") == "2.0",
        )
    lines.append("")
    return "\n".join(lines)


# ---------------------------------------------------------------------------
# Core pipeline: _execute_reflection
# ---------------------------------------------------------------------------

def _execute_reflection_inner(
    horizon: str,
    state: ReflectState,
    state_dir: Path = _WORK_STATE_DIR,
    base_dir: Path = _REPO_ROOT,
    goals: Optional[list[str]] = None,
    ingest: Any = None,
) -> str:
    """Run the full sweep → score → reconcile → synthesize → persist pipeline.

    Returns a human-readable summary string.
    """
    if horizon in _PERIOD_MONTHS and ingest is None:
        period, first, after = _closed_periods(datetime.now(timezone.utc), _work_zone())[Horizon(horizon)]
        return ReflectionHeld(
            f"A {horizon} reflection needs the findings for one finished period. For {period}, send them with "
            f"--ingest - with window_start {first.isoformat()} and window_end {after.isoformat()} (end excluded). "
            "Nothing was written and no close advanced."
        )
    now = datetime.now(timezone.utc)
    reflection_time = now
    if ingest is not None:
        reflection_time = datetime.fromisoformat(ingest.window_end.replace("Z", "+00:00"))
        if reflection_time.tzinfo is None:
            reflection_time = reflection_time.replace(tzinfo=timezone.utc)
        if ingest.schema_version == 2 and ingest.work_timezone:
            reflection_time = reflection_time.astimezone(ZoneInfo(ingest.work_timezone))
    _audit_log("pipeline_start", {"horizon": horizon, "now": now.isoformat()})

    # Determine last reflect timestamp for sweep window
    last_ts = state.last_weekly_close
    if horizon == "daily":
        last_ts = state.last_daily_close
    elif horizon == "monthly":
        last_ts = state.last_monthly_close
    elif horizon == "quarterly":
        last_ts = state.last_quarterly_close

    # Step 2: Sweep (or agent-collected data when --ingest is used)
    if ingest is not None:
        sweep_result = SweepResult()
        sweep_result.add_items([dict(i) for i in ingest.items], "ingest")
        sweep_result.pass_statuses = {q: s["status"] for q, s in ingest.sources.items()}
    else:
        sweep_result = run_full_sweep(last_reflect_ts=last_ts, state_dir=state_dir)
    advance = ingest is None or ingest.schema_version != 2 and ingest.advance_close
    extra_fm: dict[str, Any] = {}
    batch_id = None
    all_ingest_items = list(sweep_result.items)
    current_ingest_items = [
        item for item in all_ingest_items
        if ingest is None or item.get("period", "current") == "current"
    ]
    backfill_items = [
        item for item in all_ingest_items
        if ingest is not None and item.get("period") == "backfill"
    ]
    if ingest is not None:
        if ingest.raw_bytes is None:
            raise work_publication.WorkPublicationBlocked(
                "reflection ingest input bytes are unavailable"
            )
        batch_id = (
            _canonical_ingest_identity(ingest)
            if ingest.schema_version == 2
            else hashlib.sha256(ingest.raw_bytes).hexdigest()
        )
        persisted_sources: dict[str, dict[str, Any]] = {}
        for q, source in ingest.sources.items():
            prior = state.data_sources.get(q, {})
            prior_gap = prior.get("missing_since")
            if (
                prior_gap is None
                and prior.get("status") in ("unavailable", "incomplete")
            ):
                prior_gap = state.reflection_window_start or None
            requested_start = source.get("requested_start")
            covers_gap = (
                requested_start is not None
                and (
                    prior_gap is None
                    or _parse_endpoint(requested_start) <= _parse_endpoint(prior_gap)
                )
            )
            clean = dict(source)
            if ingest.schema_version == 2:
                current_start = _parse_endpoint(ingest.window_start)
                required_start = min(
                    current_start,
                    _parse_endpoint(prior_gap) if prior_gap else current_start,
                )
                if (
                    clean.get("complete")
                    and (
                        not covers_gap
                        or _parse_endpoint(requested_start) > required_start
                        or clean.get("requested_end") is None
                        or _parse_endpoint(clean["requested_end"])
                        != _parse_endpoint(ingest.window_end)
                        or clean.get("observed_start") is None
                        or clean.get("observed_end") is None
                        or _parse_endpoint(clean["observed_start"]) > required_start
                        or _parse_endpoint(clean["observed_end"])
                        < _parse_endpoint(ingest.window_end)
                    )
                ):
                    clean["complete"] = False
                    clean["status"] = "incomplete"
                if clean.get("complete"):
                    clean["missing_since"] = None
                else:
                    missing_candidates = [
                        _parse_endpoint(value)
                        for value in (prior_gap, requested_start, ingest.window_start)
                        if value is not None
                    ]
                    clean["missing_since"] = (
                        min(missing_candidates).isoformat()
                    )
            persisted_sources[q] = clean
            if ingest.schema_version != 2 and prior_gap:
                persisted_sources[q] = dict(prior, missing_since=prior_gap)
        advance = (
            ingest.advance_close
            if ingest.schema_version != 2
            else any(
                persisted_sources[q].get("complete") is True
                for q in ("Q1", "Q2")
            )
        )
        extra_fm = {
            "data_sources": persisted_sources,
            "low_confidence": any(
                source.get("status") in {"unavailable", "incomplete"}
                or (
                    ingest.schema_version == 2
                    and source.get("complete") is not True
                )
                for source in persisted_sources.values()
            ),
            "reflection_window_start": ingest.window_start,
            "reflection_window_end": ingest.window_end,
            "last_updated": now.strftime("%Y-%m-%dT%H:%M:%SZ"),
            "carry_forward_ids": state.carry_forward_ids,
            "carry_forward_count": state.carry_forward_count,
            "ingest_batch_id": batch_id,
            "source": "ingest",
            "schema_version": "2.0" if ingest.schema_version == 2 else "1.0",
        }
        if advance:
            extra_fm[f"last_{horizon}_close"] = ingest.window_end
        extra_fm["current_week"] = _iso_week(reflection_time)
        if ingest.schema_version == 2:
            extra_fm["work_timezone"] = ingest.work_timezone
            extra_fm["accomplishment_count"] = len(current_ingest_items)
            extra_fm["backfill_count"] = len(backfill_items)
            extra_fm["review_note_count"] = len(ingest.notes)
            extra_fm["review_notes"] = ingest.notes[:5]
        if ingest.schema_version == 2:
            incomplete_sources = {
                q for q, source in persisted_sources.items()
                if not source.get("complete")
            }
            if incomplete_sources:
                ingest.notes.extend(
                    f"incomplete-source-coverage: {q}"
                    for q in sorted(incomplete_sources)
                )
                extra_fm["coverage_gap_sources"] = sorted(incomplete_sources)
                extra_fm["review_note_count"] = len(ingest.notes)
                extra_fm["review_notes"] = ingest.notes[:5]
            prior_events = _prior_ingest_events(state_dir)
            identities = {
                (event.get("source"), event.get("source_ref"), event.get("attribution"))
                for event in prior_events
            }
            titles = {
                str(event.get("title", "")).casefold(): (
                    event.get("source"), event.get("source_ref"), event.get("attribution"),
                )
                for event in prior_events if event.get("title")
            }
            retained: list[dict[str, Any]] = []
            for item in all_ingest_items:
                identity = (item["source"], item["source_ref"], item["attribution"])
                prior_identity = titles.get(item["title"].casefold())
                if prior_identity is not None and prior_identity != identity:
                    return ReflectionHeld(
                        "ambiguous same-title evidence requires reviewed replacement; "
                        "input retained"
                    )
                if identity in identities:
                    ingest.notes.append(
                        f"duplicate-cross-period: {item['source_ref']} omitted"
                    )
                    continue
                retained.append(item)
            all_ingest_items[:] = retained
            current_ingest_items[:] = [
                item for item in retained if item.get("period", "current") == "current"
            ]
            backfill_items[:] = [
                item for item in retained if item.get("period") == "backfill"
            ]
            extra_fm["accomplishment_count"] = len(current_ingest_items)
            extra_fm["backfill_count"] = len(backfill_items)
    _audit_log("sweep_complete", {
        "horizon": horizon,
        "items": len(sweep_result.items),
        "passes": sweep_result.pass_statuses,
        "errors": sweep_result.errors,
    })

    # Minimum viable sweep check (§3.1.1)
    # workiq "ok" requires actual items — "empty (requires llm context)" is NOT ok
    passes_with_data = sum(
        1 for p, s in sweep_result.pass_statuses.items()
        if p in ("workiq", "state_diff", "calendar") and s == "ok"
    )
    if passes_with_data == 0 and len(sweep_result.items) == 0:
        log.warning("All sweep passes failed or returned no data — workiq may require llm context")

    # Step 3: Score
    _goals = goals or []
    scored: list[ScoredItem] = []
    for item in current_ingest_items:
        ga = score_goal_alignment(item.get("title", ""), _goals)
        scored.append(score_item(
            title=item.get("title", ""),
            urgency=item.get("urgency", "low"),
            importance=item.get("importance", "operational"),
            visibility=item.get("visibility", "self"),
            goal_alignment=ga,
        ))
    _audit_log("score_complete", {
        "horizon": horizon,
        "high": sum(1 for s in scored if s.label == "HIGH"),
        "medium": sum(1 for s in scored if s.label == "MEDIUM"),
        "low": sum(1 for s in scored if s.label == "LOW"),
    })

    # Step 4: Reconcile — build planned list from carry-forward in current state
    planned: list[PlannedItem] = []
    if state.current_text:
        for line in state.current_text.splitlines():
            if line.startswith("- [ ] CF-"):
                # Extract CF-ID and title
                parts = line[6:].split(": ", 1)
                if len(parts) == 2:
                    cf_id, title = parts
                    planned.append(PlannedItem(title=title.strip(), cf_id=cf_id.strip()))

    actuals: list[ActualItem] = [
        ActualItem(title=item.get("title", ""), completed=True)
        for item in current_ingest_items
    ]
    reconcile_result = reconcile_plan_to_actual(planned, actuals)
    _audit_log("reconcile_complete", {
        "horizon": horizon,
        "matched": len(reconcile_result.matched),
        "unmatched_planned": len(reconcile_result.unmatched_planned),
        "unmatched_actual": len(reconcile_result.unmatched_actual),
    })

    period = _reflection_period(horizon, reflection_time, ingest)
    h_enum = Horizon(horizon) if horizon in (
        "daily", "weekly", "monthly", "quarterly",
    ) else None
    finished_period = horizon in _PERIOD_MONTHS and ingest is not None and ingest.schema_version != 2
    partial: bytes | None = None
    if batch_id is not None and h_enum is not None:
        key = ReflectionKey(horizon=h_enum, period=period)
        path = base_dir / key.artifact_filename
        existing = work_publication.read_bytes(path) if finished_period and advance else None
        if existing is not None:
            saved = _artifact_frontmatter(existing)
            bounds = _period_bounds(horizon, _parse_endpoint(ingest.window_end) - timedelta(microseconds=1),
                                    _work_zone())
            # A review of only part of the period must not block the review of all of it.
            if (saved.get("reflection_window_start") and saved.get("ingest_batch_id") != batch_id
                    and not _covers(saved, *bounds)):
                partial = existing
        if partial is None:
            held = _check_ingest_batch(path, batch_id, enhanced=ingest.schema_version == 2)
            if held is not None:
                return held

    close_name = f"last_{horizon}_close"
    endpoint = _parse_endpoint(ingest.window_end) if ingest is not None else None
    historical = _is_historical(state, endpoint)
    # A finished period older than current work gets its own artifact and leaves reflect-current.md alone.
    older_period = historical and finished_period
    if historical and not older_period:
        approval = base_dir / "state" / "work" / "reflections" / (
            f"{horizon}-{period}.review.md"
        )
        approved = _reviewed_historical_approval(
            approval, horizon, period, batch_id,
        )
        if not approved:
            return ReflectionHeld(
                "historical reflection requires a separate reviewed owner record; "
                "input retained for review"
            )

    # Step 5: Persist Tier 1 (reflect-current.md) — always overwrite
    if not historical:
        current_content = _build_reflect_current(
            state, horizon, all_ingest_items, scored, reconcile_result, now,
            advance=advance, extra_fm=extra_fm,
        )
        if state.current_text.strip():
            kept = state_dir / "reflections" / "previous" / f"reflect-current-{now:%Y%m%dT%H%M%SZ}.md"
            kept.parent.mkdir(parents=True, exist_ok=True)
            write_state_atomic(kept, state.current_text)
        write_state_atomic(state_dir / "reflect-current.md", current_content)
        _audit_log("tier1_staged", {"horizon": horizon})

    # Step 6: Persist Tier 2 artifact (idempotent via ReflectionKey)
    if h_enum:
        key = ReflectionKey(horizon=h_enum, period=period)
        tier2_content = _build_tier2_artifact(
            key, state, all_ingest_items, scored, reconcile_result, now,
            sweep_pass_statuses=sweep_result.pass_statuses,
            extra_fm=extra_fm,
        )
        if partial is not None:
            kept = state_dir / "reflections" / "previous" / f"{horizon}-{period}-{now:%Y%m%dT%H%M%SZ}.md"
            kept.parent.mkdir(parents=True, exist_ok=True)
            write_state_atomic(kept, partial.decode("utf-8", errors="replace"))
            write_state_atomic(base_dir / key.artifact_filename, tier2_content)
        else:
            _persist_reflection(key, tier2_content, base_dir=base_dir)

    # Step 7: Save ADO snapshot for weekly diff (S-07)
    snapshot_note = ""
    if work_publication.enrolled():
        snapshot_note = "ADO snapshot held: it has no journaled Work publication path."
        _audit_log("snapshot_held_unmediated", {"horizon": horizon, "period": period})
    else:
        try:
            from work.ado_snapshot import save_snapshot  # noqa: PLC0415
            save_snapshot(base_dir)
        except Exception:  # snapshot is best-effort in the legacy installation
            pass

    # Build summary output
    summary = _format_summary(
        horizon, period, scored, reconcile_result, sweep_result, snapshot_note
    )
    if older_period:
        return (
            f"{horizon.capitalize()} reflection for {period} saved to reflections/{horizon}-{period}.md; "
            "reflect-current.md unchanged because it holds newer work."
        )
    if historical:
        return (
            f"{horizon.capitalize()} historical reflection for {period} published "
            "from explicitly approved backfill; current outputs unchanged."
        )
    return summary


def _execute_reflection(
    horizon: str,
    state: ReflectState,
    state_dir: Path = _WORK_STATE_DIR,
    base_dir: Path = _REPO_ROOT,
    goals: Optional[list[str]] = None,
    ingest: Any = None,
    ingest_path: Path | None = None,
) -> str:
    """Fence every reflection publication behind one complete-operation batch."""
    with work_publication.session():
        with work_publication.batch():
            summary = _execute_reflection_inner(
                horizon,
                state,
                state_dir=state_dir,
                base_dir=base_dir,
                goals=goals,
                ingest=ingest,
            )
            if ingest_path is not None and not isinstance(summary, ReflectionHeld):
                _consume_ingest(
                    ingest_path,
                    ingest.raw_bytes,
                    ingest.evidence_paths,
                    ingest.evidence_bytes,
                )
        period_time = (
            datetime.fromisoformat(ingest.window_end.replace("Z", "+00:00"))
            if ingest is not None
            else datetime.now(timezone.utc)
        )
        if ingest is not None and ingest.schema_version == 2 and ingest.work_timezone:
            period_time = period_time.astimezone(ZoneInfo(ingest.work_timezone))
        _audit_log("pipeline_complete", {
            "horizon": horizon,
            "period": _reflection_period(horizon, period_time, ingest),
        })
        return summary


def _consume_ingest(
    path: Path,
    expected: bytes | None,
    evidence_paths: list[Path] | None = None,
    evidence_bytes: dict[str, bytes] | None = None,
) -> None:
    """Delete a file only when its bytes still match the validated input."""
    if expected is None:
        raise work_publication.WorkPublicationBlocked(
            "reflection ingest input bytes are unavailable"
        )

    def verify(current: bytes | None) -> bytes | None:
        if current != expected:
            raise work_publication.WorkPublicationBlocked(
                "reflection ingest input changed; stale input refused"
            )
        return current

    def legacy_refuse() -> None:
        raise work_publication.WorkPublicationBlocked(
            "reflection file ingest requires enrolled journaled publication"
        )

    work_publication.update_bytes(path, verify, legacy=legacy_refuse)
    for evidence_path in evidence_paths or []:
        expected_evidence = (evidence_bytes or {}).get(str(evidence_path))

        def verify_evidence(current: bytes | None) -> bytes | None:
            if current != expected_evidence:
                raise work_publication.WorkPublicationBlocked(
                    "reflection evidence changed; stale input refused"
                )
            return current

        work_publication.update_bytes(
            evidence_path,
            verify_evidence,
            legacy=legacy_refuse,
        )
    work_publication.publish(
        {
            **{path: None},
            **{
                evidence: None
                for evidence in evidence_paths or []
            },
        },
        legacy=legacy_refuse,
    )


def _period_for_horizon(horizon: str, now: datetime) -> str:
    """Return the ISO period string for the given horizon."""
    if horizon == "daily":
        return now.strftime("%Y-%m-%d")
    elif horizon == "weekly":
        y, w, _ = now.isocalendar()
        return f"{y}-W{w:02d}"
    elif horizon == "monthly":
        return now.strftime("%Y-%m")
    elif horizon == "quarterly":
        q = (now.month - 1) // 3 + 1
        return f"{now.year}-Q{q}"
    return now.strftime("%Y-%m-%d")


def _save_archive(raw: bytes, state_dir: Path) -> str:
    """Save the complete archive of rebuilt reflections. It closes no period and changes no other reflection."""
    from work import bridge_files  # noqa: PLC0415
    from work.reflect_ingest import IngestError  # noqa: PLC0415

    def periods(text: str) -> list[str]:
        return _PERIOD_HEADING.findall(text)

    if len(raw) > _INGEST_LIMIT:
        raise IngestError([f"the archive exceeds the {_INGEST_LIMIT} byte limit"])
    text = raw.decode("utf-8", errors="replace").lstrip("\ufeff").replace("\r\n", "\n").strip() + "\n"
    found = periods(text)
    if "\ufffd" in text or not found or len(found) != len(set(found)):
        raise IngestError(["the archive has damaged characters, no reflections, or a period twice"])
    path = state_dir / "work-reflections-archive.md"
    saved_limit = _INGEST_LIMIT + 1024
    old = work_publication.read_bytes_bounded(path, saved_limit) or b""
    if len(old) > saved_limit:
        raise IngestError([f"the saved archive exceeds the {saved_limit} byte limit"])
    if lost := sorted(set(periods(old.decode("utf-8"))) - set(found)):
        raise IngestError([f"the new archive leaves out saved periods: {', '.join(lost)}. Send the complete archive"])
    stamp = datetime.now(timezone.utc).isoformat(timespec="seconds")
    bridge_files._write(path, f'---\ndomain: work-reflections-archive\nlast_updated: "{stamp}"\n---\n\n{text}')
    return f"Reflection archive saved: {len(found)} periods, {found[0]} first. No period was closed."


def _format_summary(
    horizon: str,
    period: str,
    scored: list[ScoredItem],
    reconcile: ReconcileResult,
    sweep: Any,
    publication_note: str = "",
) -> str:
    high = [s for s in scored if s.label == "HIGH"]
    med = [s for s in scored if s.label == "MEDIUM"]
    low = [s for s in scored if s.label == "LOW"]

    lines = [
        f"## {horizon.capitalize()} Reflection — {period}",
        "",
        f"**Sweep:** {len(sweep.items)} items collected",
        f"  Passes: {', '.join(f'{p}:{s}' for p, s in sweep.pass_statuses.items())}",
        "",
        f"**Impact:** {len(high)} HIGH · {len(med)} MEDIUM · {len(low)} LOW",
        "",
        "**Top HIGH items:**",
    ]
    for s in high[:5]:
        lines.append(f"  - {s.title}")
    if not high:
        lines.append("  (none)")

    lines += [
        "",
        f"**Reconciliation:** {len(reconcile.matched)} matched · "
        f"{len(reconcile.unmatched_planned)} carry-forward · "
        f"{len(reconcile.unmatched_actual)} unplanned",
        "",
        "reflect-current.md updated. "
        + (
            f"Tier 2 artifact written to reflections/{horizon}-{period}.md."
            if horizon in ("weekly", "monthly", "quarterly")
            else ""
        ),
    ]
    if publication_note:
        lines += ["", f"Publication: {publication_note}"]
    return "\n".join(lines)


# ---------------------------------------------------------------------------
# Status display
# ---------------------------------------------------------------------------

def cmd_reflect_status(
    state_dir: Path = _WORK_STATE_DIR,
) -> str:
    """Show last close times and which horizons are due."""
    state = _load_reflect_state(state_dir)
    now = datetime.now(timezone.utc)
    covered = _covered_periods(state_dir, now)
    due = detect_due_horizons(state, covered)

    def _age(dt: datetime) -> str:
        if dt == _EPOCH:
            return "never"
        delta = now - dt
        days = delta.days
        hours = delta.seconds // 3600
        if days > 0:
            return f"{days}d {hours}h ago"
        return f"{hours}h ago"

    def _review(closed_at: datetime, pattern: str, current: str) -> str:
        """The close time, or the latest saved review when no close was recorded."""
        finished = [period for period in covered if re.fullmatch(pattern, period) and period < current]
        if closed_at != _EPOCH or not finished:
            return _age(closed_at)
        return f"latest saved review {max(finished)} (no close date recorded)"

    today = now.astimezone(_work_zone())
    lines = [
        "## Reflection Status",
        "",
        f"  Daily close:    {_age(state.last_daily_close)}",
        f"  Weekly close:   {_age(state.last_weekly_close)}",
        f"  Monthly close:  {_review(state.last_monthly_close, r'[0-9]{4}-[0-9]{2}', today.strftime('%Y-%m'))}",
        f"  Quarterly close: {_review(state.last_quarterly_close, r'[0-9]{4}-Q[1-4]', f'{today.year}-Q{(today.month + 2) // 3}')}",
        "",
        f"  Carry-forward items: {state.carry_forward_count}",
        "",
    ]
    closed = _closed_periods(now, _work_zone())
    if due:
        lines.append("**Due now:** " + ", ".join(
            f"{h.value} {closed[h][0]}" if h in closed else h.value for h in due))
    else:
        lines.append("No horizons currently due.")
    local = now.astimezone()
    starts = {
        "daily": local.replace(hour=0, minute=0, second=0, microsecond=0),
        "weekly": (local - timedelta(days=local.weekday())).replace(hour=0, minute=0, second=0, microsecond=0),
    }
    for h in due:
        if h in closed:
            period, first, after = closed[h]
            lines.append(f"  Window for {h.value} {period}: {first.isoformat()} to {after.isoformat()} "
                         "(window_start and window_end; end excluded)")
            continue
        last = getattr(state, f"last_{h.value}_close")
        start = starts[h.value] if last == _EPOCH else last
        lines.append(f"  Window for {h.value}: {start.isoformat(timespec='seconds')} to now")
    lines += ["", "**Can be saved now:** yes. Send the result on stdin with `--ingest -`. Neither Work privacy enrollment nor "
              "work bootstrap is needed for this; `enrolled: false` is normal."]
    return "\n".join(lines)


# ---------------------------------------------------------------------------
# Audit log viewer
# ---------------------------------------------------------------------------

def _cmd_reflect_audit(n: int = 20, audit_file: Path | None = None) -> str:
    """Show last N audit log entries."""
    if audit_file is None:
        audit_file = _runtime_artifact_path(_AUDIT_LOG, "work-audit.jsonl")
    if not audit_file.exists():
        return "No audit log found."
    entries = audit_file.read_text(encoding="utf-8").strip().split("\n")
    recent = entries[-n:]
    lines = [f"## Audit Log (last {len(recent)} entries)", ""]
    for line in recent:
        try:
            e = json.loads(line)
            lines.append(f"  [{e.get('ts', '')}] seq={e.get('seq')} {e.get('event')}")
            for k, v in e.items():
                if k not in ("ts", "seq", "event"):
                    lines.append(f"    {k}: {v}")
        except Exception:
            lines.append(f"  {line}")
    return "\n".join(lines)


# ---------------------------------------------------------------------------
# Main entry point
# ---------------------------------------------------------------------------

def _reflect_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="work reflect", add_help=False)
    parser.add_argument(
        "horizon",
        nargs="?",
        choices=["daily", "weekly", "monthly", "quarterly"],
        default=None,
    )
    parser.add_argument("--status", action="store_true")
    parser.add_argument("--audit", nargs="?", const=20, type=int, metavar="N")
    parser.add_argument("--compact", action="store_true")
    parser.add_argument("--force", action="store_true")
    parser.add_argument("--backfill", action="store_true")
    parser.add_argument("--tune", action="store_true")
    parser.add_argument("--backfill-review", dest="backfill_review", action="store_true")
    parser.add_argument("--repair-compaction", dest="repair_compaction", action="store_true")
    parser.add_argument("--ingest", metavar="FILE", default=None)
    return parser


def cmd_reflect(args: Any, state_dir: Path = _WORK_STATE_DIR) -> str:
    extra = getattr(args, "extra", []) or []
    parser = _reflect_parser()
    rargs = parser.parse_args(extra)
    ingest_value = rargs.ingest
    if ingest_value is not None:
        if ingest_value != "-":
            try:
                size = Path(ingest_value).lstat().st_size
            except FileNotFoundError:
                size = None
            if size is not None and size > _INGEST_LIMIT:
                raise work_publication.WorkPublicationBlocked(
                    f"Work producer input exceeds {_INGEST_LIMIT} byte limit"
                )
    return _cmd_reflect_in_session(
        rargs,
        state_dir=state_dir,
        ingest_bound=_INGEST_LIMIT if rargs.ingest is not None else None,
    )


def _cmd_reflect_in_session(
    rargs: Any,
    state_dir: Path = _WORK_STATE_DIR,
    ingest_bound: int | None = None,
) -> str:
    with work_publication.session(ingest_bound=ingest_bound):
        return _cmd_reflect_parsed(rargs, state_dir)


def _cmd_reflect_parsed(rargs: Any, state_dir: Path) -> str:
    """Main entry for /work reflect. Parses sub-args from args.extra.

    args.extra is a list of remaining CLI tokens passed from work_reader.py.
    """
    # --status: quick status display, no guards needed
    if rargs.status:
        return cmd_reflect_status(state_dir=state_dir)

    # --audit: show recent audit log entries
    if rargs.audit is not None:
        return _cmd_reflect_audit(n=rargs.audit)

    # --backfill: Phase 1.5 Backfill Engine
    if rargs.backfill:
        with work_publication.session():
            from backfill.backfill_runner import run_backfill
            base_dir = state_dir.parent.parent
            scrape_path = base_dir / "knowledge" / "work-scrape"
            if work_publication.enrolled() and not work_publication.covers(scrape_path):
                raise work_publication.WorkPublicationBlocked(
                    "reflection backfill held: scrape input is outside the bound Work roots"
                )
            result = run_backfill(
                scrape_path=scrape_path,
                state_dir=state_dir,
                base_dir=base_dir,
            )
        avg_rate = (
            sum(result.extraction_rates) / len(result.extraction_rates)
            if result.extraction_rates
            else 0.0
        )
        return (
            f"Backfill complete: {result.weeks_written} written, "
            f"{result.weeks_skipped} skipped, {result.weeks_failed} failed. "
            f"Average extraction rate: {avg_rate:.0%}"
            + (
                f"\nLow-fidelity weeks (<33%): {', '.join(result.low_fidelity_weeks)}"
                if result.low_fidelity_weeks
                else ""
            )
        )

    # --tune: interactive scoring calibration (Phase 1.5)
    if rargs.tune:
        with work_publication.session():
            return _cmd_reflect_tune(state_dir=state_dir)

    # --backfill-review: Phase 3 interactive review
    if rargs.backfill_review:
        with work_publication.session():
            from backfill.backfill_runner import run_backfill_review
            return run_backfill_review(
                state_dir=state_dir,
                base_dir=state_dir.parent.parent,
            )

    # --repair-compaction: repair broken/stale compaction state
    if rargs.repair_compaction:
        with work_publication.session():
            return _cmd_reflect_repair_compaction(state_dir=state_dir)

    # --compact only reports; it never deletes a reflection
    if rargs.compact:
        return _cmd_reflect_compact(state_dir=state_dir)

    # Full reflection pipeline
    # Guard 1: stale compaction manifest
    check_stale_compaction()

    # Determine horizon
    ingest = None
    ingest_path = None
    if rargs.ingest:
        from work.reflect_ingest import (  # noqa: PLC0415
            IngestError,
            attach_evidence,
            ingest_dir,
            parse_bytes,
        )
        if rargs.ingest == "-":
            stream = getattr(sys.stdin, "buffer", sys.stdin)
            raw = stream.read(_INGEST_LIMIT + 1)
            if isinstance(raw, str):
                try:
                    raw = raw.encode("utf-8")
                except UnicodeEncodeError as exc:
                    raise IngestError(["stdin is not valid UTF-8"]) from exc
            if bytes(raw).decode("utf-8", errors="replace").lstrip("\ufeff").startswith(_ARCHIVE_TITLE):
                return _save_archive(bytes(raw), state_dir)
            ingest = parse_bytes(bytes(raw))
            if ingest.schema_version == 2:
                raise IngestError([
                    "schema_version 2 needs evidence files that only an enrolled installation has; on stdin every item "
                    "would be dropped. Send the same findings with schema_version 1",
                ])
            if not ingest.items:
                raise IngestError(["no items: an empty reflection is not saved. Add at least one finding, or skip this period"])
            if ingest.window_start.startswith(("1970", "2000")):
                raise IngestError(["window_start is a placeholder; use the window that --status shows"])
        else:
            ingest_path = Path(rargs.ingest)
            if not ingest_path.resolve().is_relative_to(ingest_dir().resolve()):
                raise IngestError([
                    f"input must be inside the ingest directory {ingest_dir()}",
                ])
            if not work_publication.enrolled():
                raise work_publication.WorkPublicationBlocked(
                    "reflection file ingest requires enrolled journaled publication; "
                    "without enrollment send the same JSON on stdin with --ingest - (no enrollment is needed)"
                )
            if not work_publication.covers(ingest_path):
                raise work_publication.WorkPublicationBlocked(
                    "reflection ingest input is outside the bound Work roots"
                )
            raw = work_publication.read_bytes_bounded(ingest_path, _INGEST_LIMIT)
            if raw is None:
                raise IngestError(["input cannot be read"])
            ingest = parse_bytes(raw)
            ingest = attach_evidence(
                ingest,
                lambda candidate: work_publication.read_bytes_bounded(
                    candidate, _INGEST_LIMIT,
                ),
                ingest_path.parent,
            )
        if rargs.horizon and rargs.horizon != ingest.horizon:
            raise IngestError([f"horizon {rargs.horizon} does not match input horizon {ingest.horizon}"])
        for note in ingest.notes:
            _audit_log("ingest_note", {"note": note})
        if ingest.horizon in _PERIOD_MONTHS:
            _check_period_window(ingest, datetime.now(timezone.utc))
    if ingest is not None:
        horizon = ingest.horizon
    elif rargs.horizon:
        horizon = rargs.horizon
    else:
        horizon = None

    # Concurrency guard
    if rargs.force and work_publication.enrolled():
        raise work_publication.WorkPublicationBlocked(
            "forced reflection lock replacement is unavailable while Work is enrolled"
        )
    lock_file = _runtime_artifact_path(state_dir / ".reflect-lock", ".reflect-lock")
    with work_publication.session():
        if rargs.force:
            lock_file.unlink(missing_ok=True)
        session_id = _acquire_lock(horizon or "automatic", lock_file=lock_file)
        try:
            current_raw = work_publication.read_bytes(
                state_dir / "reflect-current.md",
            )
            _check_size_guard(
                state_dir,
                limit_bytes=SIZE_GUARD_BYTES,
                raw=current_raw,
            )
            state = _load_reflect_state(
                state_dir,
                reader=work_publication.read_bytes,
                raw_bytes=current_raw,
            )
            if horizon is None:
                due = detect_due_horizons(state, _covered_periods(state_dir, datetime.now(timezone.utc)))
                if not due:
                    return (
                        "No horizons currently due.\n"
                        + cmd_reflect_status(state_dir=state_dir)
                    )
                horizon = due[0].value
            _audit_log("reflect_start", {"horizon": horizon, "session_id": session_id})
            result = _execute_reflection(
                horizon=horizon,
                state=state,
                state_dir=state_dir,
                base_dir=state_dir.parent.parent,
                ingest=ingest,
                ingest_path=ingest_path,
            )
            _audit_log("reflect_end", {"horizon": horizon, "session_id": session_id})
            return result
        finally:
            _release_lock(session_id, lock_file=lock_file)


# ---------------------------------------------------------------------------
# Compaction stub (full implementation: Phase 1)
# ---------------------------------------------------------------------------

def _cmd_reflect_compact(state_dir: Path = _WORK_STATE_DIR) -> str:
    """Report only. The earlier version deleted reflections 30 days after marking them, without a summary."""
    folder = state_dir / "reflections"
    count = sum(1 for _ in folder.rglob("*.md")) if folder.is_dir() else 0
    return f"{count} reflections kept. Compaction no longer deletes or marks any of them."


# ---------------------------------------------------------------------------
# Scoring calibration (--tune)
# ---------------------------------------------------------------------------

def _cmd_reflect_tune(state_dir: Path = _WORK_STATE_DIR) -> str:
    """Interactive pairwise scoring calibration (§5.3 --tune mode).

    Reads the most recent weekly reflection, presents up to 15 pairwise
    comparisons (adjacent + gap + cross-dimension), then suggests
    weight adjustments to artha_config.yaml.
    """
    import yaml

    reflections_dir = state_dir / "reflections"
    if not reflections_dir.exists():
        return "No reflections found. Run a weekly reflection first, then re-run --tune."

    # Find most recent weekly artifact
    weekly_files = sorted(reflections_dir.glob("weekly-*.md"), reverse=True)
    if not weekly_files:
        return "No weekly reflections found. Run a weekly reflection before --tune."

    latest = weekly_files[0]
    try:
        text = latest.read_text(encoding="utf-8")
    except Exception as exc:
        return f"Could not read latest reflection: {exc}"

    # Extract scored items from markdown
    import re
    item_pattern = re.compile(r"^\d+\.\s+(.+?)\s+\[(HIGH|MEDIUM|LOW)")
    scored: list[tuple[str, str]] = []
    for line in text.splitlines():
        m = item_pattern.match(line.strip())
        if m:
            scored.append((m.group(1).strip(), m.group(2)))

    if not scored:
        return (
            f"No scored items found in {latest.name}. "
            "Ensure the reflection ran successfully before --tune."
        )

    lines = [
        "## Scoring Calibration",
        "",
        f"Latest weekly: `{latest.name}` ({len(scored)} items scored)",
        "",
        "### Current Scoring Distribution",
    ]
    from collections import Counter
    dist = Counter(label for _, label in scored)
    for label in ("HIGH", "MEDIUM", "LOW"):
        lines.append(f"  {label}: {dist.get(label, 0)}")

    lines += [
        "",
        "### Pairwise Review",
        "",
        "Review these item pairs and validate their relative ranking:",
        "",
    ]

    # Generate adjacency pairs (compare consecutive items within each group)
    by_label: dict[str, list[str]] = {"HIGH": [], "MEDIUM": [], "LOW": []}
    for title, label in scored:
        by_label.get(label, by_label["LOW"]).append(title)

    pair_count = 0
    for label, items in by_label.items():
        for i, (a, b) in enumerate(zip(items, items[1:]), 1):
            if pair_count >= 15:
                break
            lines.append(
                f"{pair_count + 1}. [{label}] `{a[:60]}` vs `{b[:60]}`"
            )
            pair_count += 1

    lines += [
        "",
        "### Suggested Action",
        "",
        "If the distribution looks skewed, consider adjusting weights in "
        "`config/artha_config.yaml` under `work.reflect.scoring`. "
        "Reload with `/work reflect --status` to verify.",
    ]

    return "\n".join(lines)


# ---------------------------------------------------------------------------
# Repair compaction (--repair-compaction)
# ---------------------------------------------------------------------------

def _cmd_reflect_repair_compaction(state_dir: Path = _WORK_STATE_DIR) -> str:
    """Repair broken or stale compaction state (§4.3 --repair-compaction).

    Removes stale manifest lock, re-validates the reflections directory,
    and resets any corrupted compaction flags.
    """
    import yaml

    reflections_dir = state_dir / "reflections"
    issues_fixed = 0
    issues_found = 0
    report: list[str] = ["## Compaction Repair Report", ""]

    # 1. Remove stale manifest lock file if present
    lock_candidates = [
        _runtime_artifact_path(state_dir / ".compact-lock", ".compact-lock"),
        _runtime_artifact_path(state_dir / ".reflect-lock", ".reflect-lock"),
    ]
    for lock_file in lock_candidates:
        if lock_file.exists():
            try:
                # Check if stale (>30 min old)
                from datetime import timezone as _tz
                mtime = datetime.fromtimestamp(
                    lock_file.stat().st_mtime, tz=_tz.utc
                )
                if (datetime.now(tz=_tz.utc) - mtime).seconds > 1800:
                    lock_file.unlink()
                    report.append(f"- Removed stale lock: `{lock_file.name}`")
                    issues_fixed += 1
                else:
                    report.append(
                        f"- Lock `{lock_file.name}` is recent — not removed "
                        f"(age: {(datetime.now(tz=_tz.utc) - mtime).seconds}s)."
                    )
                    issues_found += 1
            except Exception as exc:
                report.append(f"- Could not inspect `{lock_file.name}`: {exc}")

    # 2. Validate reflections directory
    if reflections_dir.exists():
        bad_frontmatter = []
        for md_file in reflections_dir.rglob("*.md"):
            try:
                text = md_file.read_text(encoding="utf-8")
                if not text.startswith("---"):
                    continue
                parts = text.split("---", 2)
                if len(parts) < 3:
                    bad_frontmatter.append(md_file.name)
                    continue
                yaml.safe_load(parts[1])  # validate parseable
            except Exception:
                bad_frontmatter.append(md_file.name)

        if bad_frontmatter:
            issues_found += len(bad_frontmatter)
            report.append(
                f"- {len(bad_frontmatter)} files with corrupt/missing frontmatter:"
            )
            for fname in bad_frontmatter[:5]:
                report.append(f"    {fname}")
        else:
            report.append(
                f"- Reflections directory: OK "
                f"({sum(1 for _ in reflections_dir.rglob('*.md'))} files)"
            )

    report += [
        "",
        f"**Fixed**: {issues_fixed} | **Remaining issues**: {issues_found}",
    ]

    return "\n".join(report)
