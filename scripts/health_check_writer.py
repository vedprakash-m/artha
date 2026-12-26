#!/usr/bin/env python3
"""
scripts/health_check_writer.py — Atomic health-check frontmatter updater.

Updates state/health-check.md frontmatter with catch-up session metadata
and rotates old connector health log entries older than 7 days into
tmp/connector_health_log.md to keep health-check.md under roughly 100 lines.

Usage
-----
    python scripts/health_check_writer.py \\
        --last-catch-up 2026-03-15T23:35:00Z \\
        --email-count 21 \\
        --domains-processed finance,insurance,kids \\
        --mode normal|degraded|offline|read-only

All flags are optional; omitted values are left unchanged in the frontmatter.

Purpose
-------
Step 16 of finalize.md originally asked the AI to write the frontmatter
manually, which it often skipped under context pressure.  This script makes
the write deterministic and idempotent — safe to call multiple times.

Safety
------
- Uses the same vault lock guard (state/.artha-lock) as the main harness to
  prevent concurrent writes.
- Writes to a temp file then renames (atomic on POSIX).
- Non-fatal: exits 0 on lock contention (logs a warning but does not block
  the catch-up workflow).

Exit codes
----------
    0   Success (or skipped due to read-only / lock contention).
    1   Fatal I/O error.
"""
from __future__ import annotations

import argparse
import functools
import hashlib
import os
import re
import sys
import tempfile
import time
from datetime import datetime, timezone
from pathlib import Path

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
if hasattr(sys.stderr, "reconfigure"):
    sys.stderr.reconfigure(encoding="utf-8", errors="replace")

from lib.local_paths import audit_log_path, local_dir
from catchup_core.contracts import BRIEFING_FORMAT_CHOICES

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

STATE_DIR = _REPO_ROOT / "state"
TMP_DIR = _REPO_ROOT / "tmp"
CONFIG_DIR = _REPO_ROOT / "config"
HEALTH_CHECK_FILE = STATE_DIR / "health-check.md"
CATCH_UP_RUNS_FILE = STATE_DIR / "catch_up_runs.yaml"
CONNECTOR_LOG_FILE = TMP_DIR / "connector_health_log.md"
LOCK_FILE = local_dir() / "health-check.lock"

_CONNECTOR_HEALTH_RE = re.compile(r"^## Connector health —")
_CATCH_UP_ENTRY_RE = re.compile(r"^## (Health Catch-up|Connector health) —")
_LOG_ROTATION_DAYS = 7


def _health_template() -> Path:
    template = STATE_DIR.parent / "templates" / "state" / "health-check.md"
    return template if template.is_file() else STATE_DIR / "templates" / "health-check.md"


# ---------------------------------------------------------------------------
# Lock guard (non-blocking — fail-safe)
# ---------------------------------------------------------------------------

def record_completed(run, fetched_through, coverage_complete) -> None:
    """Publish one completed history row and then its health projection."""
    import checkpoint
    from lib.state_frontmatter import field_value, split_frontmatter, with_frontmatter_fields

    run_id = run["run_id"]
    checkpoint.require_current(run_id)
    if type(coverage_complete) is not bool or not isinstance(fetched_through, dict):
        raise ValueError("invalid Catch-up completion data")
    if (not isinstance(run.get("archive"), dict)
            or not isinstance(run["archive"].get("sha"), str)
            or not re.fullmatch(r"[0-9a-f]{64}", run["archive"]["sha"])):
        raise ValueError("Catch-up archive is unavailable")
    for connector, position in fetched_through.items():
        if not isinstance(connector, str) or not connector or not isinstance(position, str):
            raise ValueError("invalid Connector fetch position")
        _parse_iso8601(position)
    stamp = run["fetch_end_utc"]
    _parse_iso8601(stamp)
    rows = _load_catch_up_runs(CATCH_UP_RUNS_FILE)
    existing = next((row for row in rows if row.get("id") == run_id or row.get("run_id") == run_id), None)
    if existing is not None and existing.get("status") != "completed":
        raise ValueError("Catch-up history row is not completed")
    content, token, fields = _managed_health_snapshot()
    prior = fields.get("completion_id")
    count = int(fields.get("catch_up_count", "0"))
    if existing is not None and existing.get("status") == "completed":
        if (existing.get("fetched_through") != fetched_through
                or existing.get("coverage_complete") is not coverage_complete
                or existing.get("archive_sha256") != run["archive"]["sha"]):
            raise ValueError("completed Catch-up history disagrees with its run")
        stamp = existing["timestamp"]
    if prior is not None and prior != run_id:
        previous = next((row for row in rows if row.get("id") == prior or row.get("run_id") == prior), None)
        if previous is None or previous.get("status") != "completed":
            raise ValueError("previous completed Catch-up history is unavailable")
    if prior and prior != run_id and existing is not None:
        order = [row.get("id") or row.get("run_id") for row in rows]
        if order.index(prior) >= order.index(run_id):
            raise ValueError("a newer Catch-up is already completed")
    if existing is None:
        archive = run["archive"].get("path")
        if isinstance(archive, str):
            try:
                archive = Path(archive).relative_to(_REPO_ROOT).as_posix()
            except ValueError:
                pass
        entry = {
            "id": run_id, "run_id": run_id, "timestamp": stamp, "status": "completed",
            "schema_version": "1.1.0", "completion_id": run_id, "completed_at": stamp,
            "coverage_complete": coverage_complete, "fetched_through": fetched_through,
            "results": {name: str(value.get("status")) for name, value in (run.get("connectors") or {}).items()},
            "archive_sha256": run["archive"]["sha"], "archive": archive,
        }
        attempted = {name: value["since"] for name, value in (run.get("connectors") or {}).items()
                     if value.get("status") == "capped" and isinstance(value.get("since"), str)}
        if attempted:
            entry["attempted_since"] = attempted
        checkpoint.require_current(run_id)
        _upsert_managed_run(entry)
    if prior == run_id:
        if fields.get("last_catch_up") != stamp or fields.get("coverage_complete") != str(coverage_complete).lower():
            raise ValueError("completed Catch-up health disagrees with its history")
        return
    if existing is None or prior is not None:
        count += 1
    elif prior is None and count == 0:
        count = len([row for row in rows if row.get("status") == "completed"])
    updates = {
        "schema_version": "'1.1'", "domain": "health-check",
        "last_updated": run["local_date"], "completion_id": run_id,
        "last_catch_up": stamp, "completed_at": stamp,
        "coverage_complete": str(coverage_complete).lower(), "catch_up_count": str(count),
    }
    final = _remove_frontmatter_fields(with_frontmatter_fields(content, updates), {
        "pending_id", "pending_through", "coverage_complete_pending",
    })
    checkpoint.require_current(run_id)
    result = _write_managed_health(final, token, refusal_fenced=True, run_id=run_id)
    if result:
        raise RuntimeError(f"completed Catch-up health could not be written ({result})")
    checkpoint.require_current(run_id)
    if _managed_health_snapshot()[2].get("completion_id") != run_id:
        raise RuntimeError("completed Catch-up health did not match readback")


def _acquire_lock(timeout_secs: float = 3.0, stale_secs: float = 60.0) -> bool:
    """Try to acquire the Artha write lock. Returns False if lock is held.

    Uses O_CREAT|O_EXCL for an atomic create, avoiding the TOCTOU race in the
    previous exists()+touch() pattern.  Stale locks older than *stale_secs*
    are removed automatically before each attempt.
    """
    deadline = time.monotonic() + timeout_secs
    while time.monotonic() < deadline:
        # Recover stale lock before attempting acquire
        try:
            if LOCK_FILE.stat().st_mtime < time.time() - stale_secs:
                LOCK_FILE.unlink(missing_ok=True)
        except FileNotFoundError:
            pass  # Already gone; proceed to create
        except OSError:
            pass
        # Atomic create: fails immediately if another process holds the lock
        try:
            fd = os.open(
                str(LOCK_FILE),
                os.O_CREAT | os.O_EXCL | os.O_WRONLY,
            )
            os.close(fd)
            return True
        except FileExistsError:
            pass
        time.sleep(0.2)
    return False


def _release_lock() -> None:
    try:
        LOCK_FILE.unlink(missing_ok=True)
    except OSError:
        pass


# ---------------------------------------------------------------------------
# Frontmatter helpers
# ---------------------------------------------------------------------------

_FRONTMATTER_RE = re.compile(r"^---\r?\n(.*?)\r?\n---", re.DOTALL)

_BOOTSTRAP_STUB_RE = re.compile(r"# Content\r?\nsome: value")


def _read_or_init() -> str:
    """Read health-check.md or return a fresh minimal skeleton."""
    if HEALTH_CHECK_FILE.exists():
        content = HEALTH_CHECK_FILE.read_text(encoding="utf-8")
        # Detect bootstrap stub — replace with proper template
        if _BOOTSTRAP_STUB_RE.search(content):
            template = _health_template()
            if template.exists():
                content = template.read_text(encoding="utf-8")
            else:
                content = "---\nschema_version: '1.1'\nlast_catch_up: never\ncatch_up_count: 0\n---\n\n## Catch-Up Run History\n\n## Connector Health\n"
        return content
    # File missing — create from template or minimal skeleton
    template = _health_template()
    if template.exists():
        return template.read_text(encoding="utf-8")
    return "---\nschema_version: '1.1'\nlast_catch_up: never\ncatch_up_count: 0\n---\n\n## Catch-Up Run History\n\n## Connector Health\n"


def _read_or_init_versioned() -> tuple[str, object]:
    from lib.state_writer import create_if_absent_token, read_versioned

    if HEALTH_CHECK_FILE.exists():
        return read_versioned(HEALTH_CHECK_FILE)
    return _read_or_init(), create_if_absent_token(HEALTH_CHECK_FILE)


def _update_frontmatter(content: str, updates: dict[str, object]) -> str:
    """Upsert YAML keys in the frontmatter block of *content*.

    Keys not in *updates* are preserved unchanged. If no frontmatter block
    exists, one is prepended.
    """
    m = _FRONTMATTER_RE.match(content)
    if not m:
        # No frontmatter — prepend one
        fm_lines = ["---"]
        for k, v in updates.items():
            fm_lines.append(f"{k}: {_yaml_scalar(v)}")
        fm_lines.append("---")
        return "\n".join(fm_lines) + "\n" + content

    fm_body = m.group(1)
    rest = content[m.end():]

    # Parse existing key: value lines (simple YAML — no nested structures)
    existing: dict[str, str] = {}
    order: list[str] = []
    for line in fm_body.splitlines():
        kv = re.match(r"^(\S+):\s*(.*)", line)
        if kv:
            key, val = kv.group(1), kv.group(2)
            existing[key] = val
            order.append(key)

    # Apply updates
    for k, v in updates.items():
        if k not in existing:
            order.append(k)
        existing[k] = _yaml_scalar(v)

    new_fm = "---\n" + "\n".join(f"{k}: {existing[k]}" for k in order) + "\n---"
    return new_fm + rest


def _yaml_scalar(value: object) -> str:
    """Format a Python value as a YAML scalar string."""
    if value is None:
        return "null"
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, (int, float)):
        return str(value)
    s = str(value)
    # Quote if it contains special chars or looks like a special value
    if any(c in s for c in (':', '#', '[', ']', '{', '}', ',', '&', '*', '!', '|', '>')):
        return f'"{s}"'
    return s


# ---------------------------------------------------------------------------
# Log rotation helpers
# ---------------------------------------------------------------------------

def _rotate_connector_logs(content: str) -> str:
    """Move connector health log entries older than LOG_ROTATION_DAYS to tmp/.

    Rewrites *content* without the old entries and appends them to
    CONNECTOR_LOG_FILE (append-only archive).

    Returns the pruned content.
    """
    cutoff = time.time() - _LOG_ROTATION_DAYS * 86400
    lines = content.splitlines(keepends=True)
    kept: list[str] = []
    archived: list[str] = []
    current_block: list[str] = []
    in_connector_block = False
    block_ts: float | None = None

    for line in lines:
        if _CONNECTOR_HEALTH_RE.match(line):
            # Flush previous block
            if current_block:
                if block_ts is not None and block_ts < cutoff:
                    archived.extend(current_block)
                else:
                    kept.extend(current_block)
            current_block = [line]
            in_connector_block = True
            # Parse timestamp from header
            ts_m = re.search(r"(\d{4}-\d{2}-\d{2} \d{2}:\d{2} UTC)", line)
            if ts_m:
                try:
                    block_ts = datetime.strptime(ts_m.group(1), "%Y-%m-%d %H:%M UTC").replace(tzinfo=timezone.utc).timestamp()
                except ValueError:
                    block_ts = None
            else:
                block_ts = None
        elif in_connector_block and (line.startswith("##") or line.strip() == "---"):
            # End of the connector block
            if current_block:
                if block_ts is not None and block_ts < cutoff:
                    archived.extend(current_block)
                else:
                    kept.extend(current_block)
            current_block = []
            in_connector_block = False
            block_ts = None
            kept.append(line)
        elif in_connector_block:
            current_block.append(line)
        else:
            kept.append(line)

    # Flush any trailing block
    if current_block:
        if block_ts is not None and block_ts < cutoff:
            archived.extend(current_block)
        else:
            kept.extend(current_block)

    if archived:
        TMP_DIR.mkdir(exist_ok=True)
        ts = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
        with CONNECTOR_LOG_FILE.open("a", encoding="utf-8") as fh:
            fh.write(f"\n\n<!-- Rotated {ts} by health_check_writer.py -->\n")
            fh.writelines(archived)

    return "".join(kept)


# ---------------------------------------------------------------------------
# Catch-up run history (state/catch_up_runs.yaml)
# ---------------------------------------------------------------------------

def _compute_config_hash() -> str:
    """Return 12-char SHA-256 prefix of key config files (deterministic).

    Hash inputs: config/artha_config.yaml + config/Artha.md (sorted by name).
    Returns '000000000000' if neither file is readable.
    """
    h = hashlib.sha256()
    for fname in sorted(["artha_config.yaml", "Artha.md"]):
        p = CONFIG_DIR / fname
        try:
            h.update(p.read_bytes())
        except OSError:
            pass
    digest = h.hexdigest()
    return digest[:12] if any(b != 0 for b in h.digest()) else "000000000000"


def _append_catch_up_run(
    timestamp: str,
    artha_dir: "Path | str | None" = None,
    engagement_rate: float | None = None,
    user_ois: int | None = None,
    system_ois: int | None = None,
    items_surfaced: int | None = None,
    correction_count: int | None = None,
    briefing_format: str | None = None,
    email_count: int | None = None,
    domains_processed: list[str] | None = None,
    compliance_score: float | None = None,
    quality_score: float | None = None,
    session_id: str | None = None,
    model: str | None = None,
    calibration_skipped: bool | None = None,
    coaching_nudge: str | None = None,
    config_hash: str | None = None,
    weekend_planner_shown: bool | None = None,
    self_model_overlays: list[str] | None = None,
    planning_signal_tokens: int | None = None,
    items_resolved: int | None = None,
    outcome_corrections: int | None = None,
    outcome_items_resolved: int | None = None,
    outcome_queries: int | None = None,
    **_kwargs,
) -> None:
    """Append a structured catch-up run entry to state/catch_up_runs.yaml.

    This is a NEW function distinct from _update_frontmatter() — it writes
    a growing YAML list rather than scalar key-value frontmatter pairs.
    Uses the same atomic (tempfile + os.replace) pattern as health-check.md.

    Retention: keeps the last 100 entries (~77 days at 1.3 catch-ups/day).

    Field naming: uses 'engagement_rate' (float scalar) NOT 'signal_noise'
    (which is a compound object in Artha.core.md Step 16 schema). R2 reads
    'engagement_rate' with 'signal_noise' as legacy fallback.
    """
    try:
        import yaml
    except ImportError:
        return  # PyYAML not available; skip silently

    # Build entry dict — include only fields that were actually provided
    entry: dict = {"timestamp": timestamp, "schema_version": "1.0.0"}

    # DD-6 formula: (user_ois + corrections) / surfaced. Use caller-supplied value
    # when provided (allows pre-computed rates); fall back to formula when None.
    # When items_surfaced == 0, always store None (undefined rate).
    _surf = int(items_surfaced) if items_surfaced is not None else 0
    _ui = int(user_ois) if user_ois is not None else 0
    _cc = int(correction_count) if correction_count is not None else 0
    if _surf == 0:
        entry["engagement_rate"] = None  # YAML null — R2 skips null entries
        entry["correction_rate"] = None
    elif engagement_rate is not None:
        entry["engagement_rate"] = round(float(engagement_rate), 4)
        entry["correction_rate"] = round(_cc / _surf, 4)
    else:
        entry["engagement_rate"] = round((_ui + _cc) / _surf, 4)
        entry["correction_rate"] = round(_cc / _surf, 4)

    if user_ois is not None:
        entry["user_ois"] = _ui
    if system_ois is not None:
        entry["system_ois"] = int(system_ois)
    if items_surfaced is not None:
        entry["items_surfaced"] = _surf
    if correction_count is not None:
        entry["correction_count"] = _cc
    if briefing_format:
        entry["briefing_format"] = briefing_format
    if email_count is not None:
        entry["email_count"] = int(email_count)
    if domains_processed:
        entry["domains_processed"] = list(domains_processed)
    if items_resolved is not None:
        entry["items_resolved"] = int(items_resolved)
        entry["resolution_rate"] = round(int(items_resolved) / _surf, 4) if _surf > 0 else None

    # EV-3 additional observability fields
    if compliance_score is not None:
        entry["compliance_score"] = round(float(compliance_score), 4)
    if quality_score is not None:
        entry["quality_score"] = round(float(quality_score), 4)
    if session_id:
        entry["session_id"] = session_id
    if model:
        entry["model"] = model
    if calibration_skipped is not None:
        entry["calibration_skipped"] = bool(calibration_skipped)
    if coaching_nudge:
        entry["coaching_nudge"] = coaching_nudge
    if config_hash:
        entry["config_hash"] = config_hash
    if weekend_planner_shown is not None:
        entry["weekend_planner_shown"] = bool(weekend_planner_shown)
    if self_model_overlays:
        entry["self_model_overlays"] = list(self_model_overlays)
    # EV-11a outcome signals (backfilled by collect_outcome_signals)
    if outcome_corrections is not None:
        entry["outcome_corrections_next_session"] = int(outcome_corrections)
    if outcome_items_resolved is not None:
        entry["outcome_items_resolved_24h"] = int(outcome_items_resolved)
    if outcome_queries is not None:
        entry["outcome_user_queries_since"] = int(outcome_queries)

    # Determine file paths (override when artha_dir is provided)
    if artha_dir is not None:
        _state_dir = Path(artha_dir) / "state"
        _runs_file = _state_dir / "catch_up_runs.yaml"
    else:
        _state_dir = STATE_DIR
        _runs_file = CATCH_UP_RUNS_FILE

    # Read existing runs list
    existing: list[dict] = []
    if _runs_file.exists():
        try:
            raw = yaml.safe_load(_runs_file.read_text(encoding="utf-8"))
            if isinstance(raw, list):
                existing = raw
        except Exception:
            existing = []

    # Append and apply retention limit (last 100 entries)
    existing.append(entry)
    if len(existing) > 100:
        existing = existing[-100:]

    # Atomic write via tempfile + os.replace
    _state_dir.mkdir(exist_ok=True)
    fd, tmp_path = tempfile.mkstemp(
        dir=_state_dir, prefix=".catch_up_runs-", suffix=".tmp"
    )
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(
                "# state/catch_up_runs.yaml\n"
                "# Machine-parseable append-only run history.\n"
                "# Written by health_check_writer.py; read by briefing_adapter.py.\n"
                "# Field: engagement_rate (float) — NOT 'signal_noise' (compound object).\n"
                "---\n"
            )
            yaml.dump(existing, fh, allow_unicode=True, default_flow_style=False)
        os.replace(tmp_path, _runs_file)
    except Exception:
        try:
            os.unlink(tmp_path)
        except OSError:
            pass
        raise


# ---------------------------------------------------------------------------
# Managed B8 projections
# ---------------------------------------------------------------------------

def _yaml_duplicate_check(loader):
    import yaml

    class UniqueKeyLoader(getattr(yaml, loader)):
        pass

    def construct_mapping(instance, node, deep=False):
        mapping = {}
        for key_node, value_node in node.value:
            key = instance.construct_object(key_node, deep=deep)
            if key in mapping:
                raise ValueError(f"duplicate YAML key: {key}")
            mapping[key] = instance.construct_object(value_node, deep=deep)
        return mapping

    UniqueKeyLoader.construct_mapping = construct_mapping
    return UniqueKeyLoader


def _parse_managed_history_bytes(raw_bytes: bytes) -> list[dict]:
    """Parse history from one pinned byte snapshot."""
    import yaml

    raw = raw_bytes.decode("utf-8")
    loader = _yaml_duplicate_check("SafeLoader")
    data = yaml.load(raw, Loader=loader)
    if data is None:
        return []
    if not isinstance(data, list) or any(not isinstance(row, dict) for row in data):
        raise ValueError("catch_up_runs.yaml is not a list of mappings")
    ids = [str(row.get("id") or row.get("run_id") or "") for row in data]
    named = [identity for identity in ids if identity]
    if len(set(named)) != len(named):
        raise ValueError("catch_up_runs.yaml contains duplicate run identities")
    return data


def _load_catch_up_runs(path: Path) -> list[dict]:
    path = Path(path)
    if not path.exists():
        return []
    return _parse_managed_history_bytes(path.read_bytes())


def _yaml_blocks(raw: str) -> tuple[list[tuple[int, int]], list[dict]]:
    import yaml

    starts = list(re.finditer(r"(?m)^- (?!-)", raw))
    if not starts:
        return [], _load_catch_up_runs(CATCH_UP_RUNS_FILE)
    blocks = [
        (start.start(), starts[index + 1].start() if index + 1 < len(starts) else len(raw))
        for index, start in enumerate(starts)
    ]
    rows = []
    for start, end in blocks:
        parsed = yaml.safe_load(raw[start:end])
        if not isinstance(parsed, list) or len(parsed) != 1 or not isinstance(parsed[0], dict):
            raise ValueError("catch_up_runs.yaml contains an unsupported list shape")
        rows.append(parsed[0])
    return blocks, rows


def _render_run_entry(entry: dict, newline: str) -> str:
    import yaml

    rendered = yaml.safe_dump(
        [entry],
        allow_unicode=True,
        default_flow_style=False,
        sort_keys=False,
    ).rstrip("\n")
    return rendered.replace("\n", newline) + newline


def _history_revision(path: Path | None = None) -> str:
    path = Path(path or CATCH_UP_RUNS_FILE)
    return (
        ""
        if not path.exists()
        else hashlib.sha256(path.read_bytes()).hexdigest()
    )


def _managed_refusal(path: Path, reason: str) -> None:
    from lib.write_refusals import record_refusal

    try:
        record_refusal(path, reason, fenced=True)
    except (OSError, RuntimeError, ValueError) as exc:
        print(f"[health_check_writer] refusal marker unavailable: {exc}", file=sys.stderr)


class ManagedProjectionUncertain(RuntimeError):
    """Publication may have committed before a post-write proof failed."""


class ManagedDeliveryProofMissing(ManagedProjectionUncertain):
    """The external delivery boundary did not provide its required proof."""


class ManagedProjectionRefused(RuntimeError):
    """A deterministic policy, identity, approval or proof mismatch."""


def _upsert_managed_run(
    entry: dict,
    *,
    expected_revision: str | None = None,
    expected_bytes: bytes | None = None,
) -> None:
    """Replace one bound history row while preserving all unrelated authored bytes."""
    from catchup_core.session_lock import publication_fence
    from lib.state_writer import write_atomic

    path = Path(CATCH_UP_RUNS_FILE)
    from lib.sync_conflicts import find_conflicts

    with publication_fence(path):
        try:
            if find_conflicts(path):
                raise RuntimeError("catch_up_runs conflict copy prevents publication")
        except (OSError, RuntimeError) as exc:
            _managed_refusal(path, str(exc))
            raise
        original = path.read_bytes() if path.exists() else b""
        if expected_bytes is not None and original != expected_bytes:
            reason = "catch_up_runs revision changed before publication"
            _managed_refusal(path, reason)
            raise RuntimeError(reason)
        revision = hashlib.sha256(original).hexdigest() if original else ""
        if expected_revision is not None and revision != expected_revision:
            reason = "catch_up_runs revision changed before publication"
            _managed_refusal(path, reason)
            raise RuntimeError(reason)
        try:
            raw = original.decode("utf-8")
        except UnicodeDecodeError as exc:
            raise ValueError("catch_up_runs.yaml is not valid UTF-8") from exc
        newline = "\r\n" if "\r\n" in raw else "\n"
        rows = _parse_managed_history_bytes(original)
        identity = str(entry["id"])
        matching = [
            index
            for index, row in enumerate(rows)
            if str(row.get("id") or row.get("run_id") or "") == identity
        ]
        if matching:
            if rows[matching[0]] == entry:
                return
            blocks, block_rows = _yaml_blocks(raw)
            if len(blocks) != len(rows) or block_rows[matching[0]] != rows[matching[0]]:
                raise ValueError("catch_up_runs.yaml layout cannot be updated safely")
            start, end = blocks[matching[0]]
            if "#" in raw[start:end]:
                raise ValueError("managed run row contains comments that cannot be preserved")
            updated = raw[:start] + _render_run_entry(entry, newline) + raw[end:]
        else:
            base = raw
            if rows:
                blocks, block_rows = _yaml_blocks(raw)
                if len(blocks) != len(rows) or block_rows != rows:
                    raise ValueError("catch_up_runs.yaml layout cannot be extended safely")
                if len(rows) >= 100:
                    oldest_start, oldest_end = blocks[0]
                    if "#" in raw[oldest_start:oldest_end]:
                        raise ValueError(
                            "oldest managed run row contains comments that cannot be rotated"
                        )
                    base = raw[:oldest_start] + raw[oldest_end:]
            prefix = base
            if not prefix:
                prefix = (
                    "# state/catch_up_runs.yaml\n"
                    "# Machine-parseable run history managed by health_check_writer.py.\n"
                    "---\n"
                ).replace("\n", newline)
            separator = "" if not prefix or prefix.endswith(("\n", "\r")) else newline
            updated = prefix + separator + _render_run_entry(entry, newline)
        def verify_original() -> None:
            current = path.read_bytes() if path.exists() else b""
            if current != original:
                raise RuntimeError("catch_up_runs.yaml changed before publication")

        verify_original()
        result = write_atomic(
            path,
            updated,
            durable=True,
            verify_before_replace=verify_original,
        )
        if getattr(result, "uncertain", False):
            raise ManagedProjectionUncertain("managed run history publication outcome is uncertain")
        if not result.success or (path.exists() and path.read_bytes() != updated.encode("utf-8")):
            reason = "managed run history could not be committed"
            _managed_refusal(path, reason)
            raise ManagedProjectionUncertain(reason)
        conflicts = find_conflicts(path)
        if conflicts:
            reason = "catch_up_runs conflict copy appeared after publication"
            _managed_refusal(path, reason)
            raise ManagedProjectionUncertain(reason)


def _remove_frontmatter_fields(content: str, fields: set[str]) -> str:
    from lib.state_frontmatter import FrontmatterError, split_frontmatter

    parts = split_frontmatter(content)
    if parts is None:
        raise ValueError("health-check.md has no frontmatter")
    metadata = parts.metadata
    for key in fields:
        pattern = re.compile(
            rf"^{re.escape(key)}\s*:.*?(?:\r?\n|$)",
            re.MULTILINE,
        )
        matches = list(pattern.finditer(metadata))
        if len(matches) > 1:
            raise FrontmatterError(f"duplicate frontmatter field: {key}")
        if matches:
            metadata = metadata[: matches[0].start()] + metadata[matches[0].end() :]
    return parts.render(metadata)


def _parse_iso8601(value: str) -> datetime:
    parsed = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)


def _managed_health_snapshot() -> tuple[str, object, dict[str, str]]:
    from lib.state_frontmatter import field_value, split_frontmatter
    from lib.state_writer import create_if_absent_token, read_versioned

    if HEALTH_CHECK_FILE.exists():
        content, token = read_versioned(HEALTH_CHECK_FILE)
    else:
        content, token = _read_or_init(), create_if_absent_token(HEALTH_CHECK_FILE)
    parts = split_frontmatter(content)
    if parts is None:
        raise ValueError("health-check.md has no frontmatter")
    fields = {}
    for key in (
        "completion_id",
        "last_catch_up",
        "catch_up_count",
        "coverage_complete",
    ):
        value = field_value(parts.metadata, key)
        if value is not None:
            fields[key] = value
    return content, token, fields


def _write_managed_health(
    content: str,
    expected_token: object,
    *,
    refusal_fenced: bool = False,
    run_id: str | None = None,
) -> int:
    from lib.state_writer import StateWriteConflict, write as state_write

    try:
        result = state_write(
            HEALTH_CHECK_FILE,
            content,
            domain="health-check",
            source="health_check_writer",
            expected_token=expected_token,
            pii_check=False,
            snapshot=run_id is None and HEALTH_CHECK_FILE.resolve().is_relative_to(_REPO_ROOT),
            _refusal_recording=not refusal_fenced,
            run_id=run_id,
        )
    except StateWriteConflict as exc:
        if refusal_fenced:
            _managed_refusal(HEALTH_CHECK_FILE, str(exc))
        return 20
    if result.uncertain:
        return 30
    if result.success:
        return 0
    if refusal_fenced:
        _managed_refusal(
            HEALTH_CHECK_FILE,
            "; ".join(result.middleware_log[-3:]) or "managed health write refused",
        )
        raise RuntimeError("; ".join(result.middleware_log[-3:]) or "managed health write refused")
    return 20


# ---------------------------------------------------------------------------
# Skill config helpers (R7 user-response writes)
# ---------------------------------------------------------------------------

def _update_skill_in_config(skill_name: str, key: str, value: str, comment: str = "") -> bool:
    """Update a key in the given skill's block within config/skills.yaml.

    Uses line-by-line parsing to preserve comments and formatting.
    Returns True on success, False if skill not found.
    """
    config_path = CONFIG_DIR / "skills.yaml"
    if not config_path.exists():
        return False

    lines = config_path.read_text(encoding="utf-8").splitlines(keepends=True)
    in_target = False
    result: list[str] = []
    modified = False

    for line in lines:
        # Detect this skill's block start (2-space indent + name + colon)
        if re.match(rf'^  {re.escape(skill_name)}:', line):
            in_target = True
        elif re.match(r'^  \w', line) and in_target:
            # Next 2-space-indented key — exited target block
            in_target = False

        if in_target and re.match(rf'^    {re.escape(key)}:', line):
            suffix = f"  # {comment}" if comment else ""
            line = f"    {key}: {value}{suffix}\n"
            modified = True

        result.append(line)

    if modified:
        config_path.write_text("".join(result), encoding="utf-8")
    return modified


def _fenced(operation):
    """Writers of State Files and config are refused while a checkpoint is captured and in a restored installation."""
    @functools.wraps(operation)
    def run(*args, **kwargs):
        from catchup_core.session_lock import writer_fence  # noqa: PLC0415
        with writer_fence(HEALTH_CHECK_FILE, CONFIG_DIR / "skills.yaml"):
            return operation(*args, **kwargs)
    return run


@_fenced
def disable_skill(skill_name: str) -> bool:
    """Set enabled: false for a skill (R7 user-approved disable).

    Adds comment '# disabled by R7 — re-enable when needed' for traceability.
    Logged to state/audit.md per P6 earned-autonomy protocol.
    """
    ok = _update_skill_in_config(
        skill_name, "enabled", "false",
        comment="disabled by R7 — re-enable when needed"
    )
    if ok:
        # Append to audit log
        try:
            audit_path = audit_log_path(STATE_DIR.parent)
            ts = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
            audit_line = f"\n{ts} | skill_disabled | skill: {skill_name} | reason: R7 (user approved)\n"
            with audit_path.open("a", encoding="utf-8") as fh:
                fh.write(audit_line)
        except Exception:
            pass
    return ok


@_fenced
def suppress_skill_prompt(skill_name: str) -> bool:
    """Set suppress_zero_prompt: true for a skill (R7 user 'keep running').

    Prevents further R7 disable prompts for this skill.
    """
    # First check if key exists; if not, append it after the 'enabled:' line
    config_path = CONFIG_DIR / "skills.yaml"
    if not config_path.exists():
        return False

    ok = _update_skill_in_config(skill_name, "suppress_zero_prompt", "true")
    if not ok:
        # Key doesn't exist yet — inject after 'enabled:' line in skill block
        lines = config_path.read_text(encoding="utf-8").splitlines(keepends=True)
        in_target = False
        result: list[str] = []
        for line in lines:
            if re.match(rf'^  {re.escape(skill_name)}:', line):
                in_target = True
            elif re.match(r'^  \w', line) and in_target:
                in_target = False
            if in_target and re.match(r'^    enabled:', line):
                result.append(line)
                result.append("    suppress_zero_prompt: true\n")
                continue
            result.append(line)
        config_path.write_text("".join(result), encoding="utf-8")
        ok = True
    return ok


# ---------------------------------------------------------------------------
# Main write
# ---------------------------------------------------------------------------

@_fenced
def write_health_check(
    last_catch_up: str | None = None,
    email_count: int | None = None,
    domains_processed: list[str] | None = None,
    session_mode: str | None = None,
    briefing_format: str | None = None,
    engagement_rate: float | None = None,
    user_ois: int | None = None,
    system_ois: int | None = None,
    items_surfaced: int | None = None,
    correction_count: int | None = None,
    verbose: bool = False,
    compliance_score: float | None = None,
    quality_score: float | None = None,
    session_id: str | None = None,
    model: str | None = None,
    calibration_skipped: bool | None = None,
    coaching_nudge: str | None = None,
    config_hash: str | None = None,
    weekend_planner_shown: bool | None = None,
    self_model_overlays: list[str] | None = None,
    planning_signal_tokens: int | None = None,
    items_resolved: int | None = None,
    outcome_corrections: int | None = None,
    outcome_items_resolved: int | None = None,
    outcome_queries: int | None = None,
    run_id: str | None = None,
    attempt: int | None = None,
    managed_phase: str | None = None,
    coverage_complete: bool | None = None,
    coverage_path: "Path | str | None" = None,
) -> int:
    """Update health-check.md atomically and append to catch_up_runs.yaml.  Returns exit code."""
    if (run_id is None) != (attempt is None):
        return 20
    if run_id is not None:
        return 20

    if not _acquire_lock():
        print(
            "[health_check_writer] ⚠ Could not acquire write lock — health-check.md not updated.",
            file=sys.stderr,
        )
        return 0  # Non-fatal

    from lib.write_refusals import (
        RefusalStateUnknown,
        list_refusals,
        record_refusal,
        refusal_fence,
    )
    refusal_guard = refusal_fence()
    refusal_guard.__enter__()
    try:
        if last_catch_up:
            try:
                from lib.write_refusals import HOLD_REASON
                refusals = {name: row for name, row in list_refusals(fenced=True).items()
                            if not str(row.get("reason", "")).startswith(HOLD_REASON)}
            except RefusalStateUnknown as exc:
                print(f"[health_check_writer] REFUSED: {exc}", file=sys.stderr)
                return 20
            if refusals:
                print(
                    f"[health_check_writer] REFUSED: {len(refusals)} State File write refusal(s) "
                    "remain uninspected; last_catch_up was not advanced.",
                    file=sys.stderr,
                )
                return 20
        content, expected_token = _read_or_init_versioned()
        if _BOOTSTRAP_STUB_RE.search(content):
            template = _health_template()
            content = (
                template.read_text(encoding="utf-8")
                if template.exists()
                else "---\nschema_version: '1.1'\nlast_catch_up: never\ncatch_up_count: 0\n---\n\n"
                     "## Catch-Up Run History\n\n## Connector Health\n"
            )
        content = _rotate_connector_logs(content)

        # Build frontmatter updates
        updates: dict[str, object] = {}
        updates.setdefault("schema_version", "1.1")
        updates.setdefault(
            "last_updated",
            (last_catch_up or datetime.now(timezone.utc).isoformat())[:10],
        )
        updates.setdefault("domain", "health-check")
        if last_catch_up:
            updates["last_catch_up"] = last_catch_up
        if email_count is not None:
            updates["email_count"] = email_count
        if domains_processed is not None:
            updates["domains_processed"] = "[" + ", ".join(domains_processed) + "]"
        if session_mode:
            updates["session_mode"] = session_mode
        if planning_signal_tokens is not None:
            updates["planning_signal_tokens"] = planning_signal_tokens

        # Increment catch_up_count by 1
        m = _FRONTMATTER_RE.match(content)
        current_count = 0
        if m:
            cnt_m = re.search(r"^catch_up_count:\s*(\d+)", m.group(1), re.MULTILINE)
            if cnt_m:
                current_count = int(cnt_m.group(1))
        updates["catch_up_count"] = current_count + 1

        content = _update_frontmatter(content, updates)

        try:
            from lib.state_writer import (
                StateWriteConflict,
                managed_write_args,
                write as state_write,
            )

            result = state_write(
                HEALTH_CHECK_FILE,
                content,
                domain="health-check",
                source="health_check_writer",
                expected_token=expected_token,
                pii_check=False,
                snapshot=HEALTH_CHECK_FILE.resolve().is_relative_to(_REPO_ROOT),
                _refusal_recording=False,
                **managed_write_args("health_check_writer"),
            )
            if result.uncertain:
                return 30
            if not result.success:
                record_refusal(
                    HEALTH_CHECK_FILE,
                    "; ".join(result.middleware_log[-3:]) or "health-check write refused",
                    fenced=True,
                )
                return 20
        except StateWriteConflict as exc:
            record_refusal(HEALTH_CHECK_FILE, str(exc), fenced=True)
            print(
                "[health_check_writer] REFUSED: health-check.md changed or has a conflict",
                file=sys.stderr,
            )
            return 20

        if verbose:
            print(f"[health_check_writer] ✓ Updated {HEALTH_CHECK_FILE}", file=sys.stderr)
            if updates:
                for k, v in updates.items():
                    print(f"  {k}: {v}", file=sys.stderr)
        else:
            print("[health_check_writer] ✓ health-check.md updated", file=sys.stderr)

        # Append structured run entry to state/catch_up_runs.yaml
        # (non-fatal — health-check.md update already succeeded above)
        try:
            _append_catch_up_run(
                timestamp=last_catch_up or datetime.now(timezone.utc).isoformat(),
                engagement_rate=engagement_rate,
                user_ois=user_ois,
                system_ois=system_ois,
                items_surfaced=items_surfaced,
                correction_count=correction_count,
                briefing_format=briefing_format,
                email_count=email_count,
                domains_processed=domains_processed,
                compliance_score=compliance_score,
                quality_score=quality_score,
                session_id=session_id,
                model=model,
                calibration_skipped=calibration_skipped,
                coaching_nudge=coaching_nudge,
                config_hash=config_hash,
                weekend_planner_shown=weekend_planner_shown,
                self_model_overlays=self_model_overlays,
                items_resolved=items_resolved,
                outcome_corrections=outcome_corrections,
                outcome_items_resolved=outcome_items_resolved,
                outcome_queries=outcome_queries,
            )
            if verbose:
                print("[health_check_writer] ✓ catch_up_runs.yaml appended", file=sys.stderr)
        except Exception as run_exc:
            print(f"[health_check_writer] ⚠ catch_up_runs.yaml append failed: {run_exc}", file=sys.stderr)

        return 0

    except Exception as exc:
        print(f"[health_check_writer] ERROR: {exc}", file=sys.stderr)
        return 1
    finally:
        refusal_guard.__exit__(*sys.exc_info())
        _release_lock()


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------

def _parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    p = argparse.ArgumentParser(
        prog="health_check_writer.py",
        description="Atomically update state/health-check.md after a catch-up session.",
    )
    p.add_argument(
        "--last-catch-up",
        metavar="ISO8601",
        help="Catch-up completion timestamp (default: now)",
    )
    p.add_argument(
        "--email-count",
        type=int,
        metavar="N",
        help="Number of emails processed this session",
    )
    p.add_argument(
        "--domains-processed",
        metavar="LIST",
        help="Comma-separated list of domains processed (e.g. finance,kids)",
    )
    p.add_argument(
        "--mode",
        dest="session_mode",
        choices=["normal", "degraded", "offline", "read-only"],
        help="Session mode (system health: normal|degraded|offline|read-only)",
    )
    p.add_argument(
        "--briefing-format",
        dest="briefing_format",
        choices=BRIEFING_FORMAT_CHOICES,
        help="Briefing format used this session (" + "|".join(BRIEFING_FORMAT_CHOICES) + ")",
    )
    p.add_argument(
        "--engagement-rate",
        dest="engagement_rate",
        type=float,
        metavar="RATE",
        help="Engagement rate: (user_ois + corrections) / items_surfaced (0.0–1.0)",
    )
    p.add_argument(
        "--user-ois",
        dest="user_ois",
        type=int,
        metavar="N",
        help="OIs explicitly created by the user this session (origin: user)",
    )
    p.add_argument(
        "--system-ois",
        dest="system_ois",
        type=int,
        metavar="N",
        help="OIs auto-extracted by the pipeline (origin: system)",
    )
    p.add_argument(
        "--items-surfaced",
        dest="items_surfaced",
        type=int,
        metavar="N",
        help="Count of P0/P1/P2 alerts surfaced during Steps 7–8",
    )
    p.add_argument(
        "--correction-count",
        dest="correction_count",
        type=int,
        metavar="N",
        help="Number of user corrections applied during Step 19 calibration",
    )
    p.add_argument(
        "--compliance-score",
        dest="compliance_score",
        type=float,
        metavar="SCORE",
        help="Compliance score (0.0–1.0) from audit_compliance.evaluate()",
    )
    p.add_argument(
        "--quality-score",
        dest="quality_score",
        type=float,
        metavar="SCORE",
        help="Briefing quality score (0.0–100.0) from eval_scorer.py",
    )
    p.add_argument(
        "--session-id",
        dest="session_id",
        metavar="HEX",
        help="Session trace ID (16-char hex from ArthaContext.session_id)",
    )
    p.add_argument(
        "--model",
        dest="model",
        metavar="NAME",
        help="LLM model name used this session (e.g. gpt-4o, claude-3-7-sonnet)",
    )
    p.add_argument(
        "--calibration-skipped",
        dest="calibration_skipped",
        action="store_true",
        default=None,
        help="Set if Step 19 calibration was skipped this session",
    )
    p.add_argument(
        "--coaching-nudge",
        dest="coaching_nudge",
        metavar="TEXT",
        help="Coaching nudge text surfaced this session (Step 19)",
    )
    p.add_argument(
        "--config-hash",
        dest="config_hash",
        metavar="HEX12",
        help="12-char SHA-256 prefix of config files (auto-computed if omitted)",
    )
    p.add_argument(
        "--weekend-planner-shown",
        dest="weekend_planner_shown",
        action="store_true",
        default=None,
        help="Set if the weekend planner was surfaced this session",
    )
    p.add_argument(
        "--self-model-overlays",
        dest="self_model_overlays",
        metavar="LIST",
        help="Comma-separated list of self-model overlay keys applied",
    )
    p.add_argument(
        "--planning-signal-tokens",
        dest="planning_signal_tokens",
        type=int,
        metavar="N",
        help="Estimated token cost of planning_signals.md loaded for Step 8t",
    )
    p.add_argument(
        "--items-resolved",
        dest="items_resolved",
        type=int,
        metavar="N",
        help="Number of open items resolved/closed during this session",
    )
    p.add_argument(
        "--outcome-corrections",
        dest="outcome_corrections",
        type=int,
        metavar="N",
        help="Count of user corrections in next session (EV-11a backfill)",
    )
    p.add_argument(
        "--outcome-items-resolved",
        dest="outcome_items_resolved",
        type=int,
        metavar="N",
        help="Open items resolved within 24h of briefing (EV-11a backfill)",
    )
    p.add_argument(
        "--outcome-queries",
        dest="outcome_queries",
        type=int,
        metavar="N",
        help="Ad-hoc queries made since last catch-up (EV-11a backfill)",
    )
    p.add_argument(
        "--disable-skill",
        dest="disable_skill",
        metavar="SKILL_NAME",
        help="Disable a skill in config/skills.yaml (R7 user-approved disable)",
    )
    p.add_argument(
        "--suppress-skill-prompt",
        dest="suppress_skill_prompt",
        metavar="SKILL_NAME",
        help="Set suppress_zero_prompt: true for a skill (R7 user 'keep running')",
    )
    p.add_argument("--verbose", "-v", action="store_true")
    p.add_argument("--run-id", help="Managed publication run identity")
    p.add_argument("--attempt", type=int, help="Managed publication attempt")
    p.add_argument(
        "--coverage-complete",
        action=argparse.BooleanOptionalAction,
        default=None,
        help="Whether this run has complete source coverage",
    )
    p.add_argument(
        "--coverage",
        type=Path,
        help="Private managed run Coverage store (test or supported local route)",
    )
    args = p.parse_args(argv)
    if (args.run_id is None) != (args.attempt is None):
        p.error("--run-id and --attempt must be supplied together")
    return args


def _main(argv: list[str] | None = None) -> int:
    args = _parse_args(argv)

    # Handle R7 skill config writes first (independent of health-check update)
    if args.disable_skill:
        ok = disable_skill(args.disable_skill)
        msg = "disabled" if ok else "not found (check skill name)"
        print(f"[health_check_writer] --disable-skill {args.disable_skill}: {msg}", file=sys.stderr)
        if not ok:
            return 1

    if args.suppress_skill_prompt:
        ok = suppress_skill_prompt(args.suppress_skill_prompt)
        msg = "suppress_zero_prompt set" if ok else "not found (check skill name)"
        print(f"[health_check_writer] --suppress-skill-prompt {args.suppress_skill_prompt}: {msg}", file=sys.stderr)

    # If only skill config flags were passed, exit without health-check update
    if args.disable_skill and not any([
        args.last_catch_up, args.email_count, args.domains_processed,
        args.session_mode, args.briefing_format, args.engagement_rate,
        args.user_ois, args.system_ois, args.items_surfaced, args.correction_count,
        args.compliance_score, args.quality_score, args.session_id, args.model,
        args.calibration_skipped, args.coaching_nudge, args.config_hash,
        args.weekend_planner_shown, args.self_model_overlays, args.items_resolved,
        args.planning_signal_tokens,
    ]):
        return 0

    last_catch_up = args.last_catch_up or datetime.now(timezone.utc).isoformat()
    domains = [d.strip() for d in args.domains_processed.split(",")] if args.domains_processed else None
    overlays = [o.strip() for o in args.self_model_overlays.split(",")] if args.self_model_overlays else None
    # Auto-compute config_hash if not supplied by caller
    cfg_hash = args.config_hash or _compute_config_hash()

    return write_health_check(
        last_catch_up=last_catch_up,
        email_count=args.email_count,
        domains_processed=domains,
        session_mode=args.session_mode,
        briefing_format=args.briefing_format,
        engagement_rate=args.engagement_rate,
        user_ois=args.user_ois,
        system_ois=args.system_ois,
        items_surfaced=args.items_surfaced,
        correction_count=args.correction_count,
        verbose=args.verbose,
        compliance_score=args.compliance_score,
        quality_score=args.quality_score,
        session_id=args.session_id,
        model=args.model,
        calibration_skipped=args.calibration_skipped,
        coaching_nudge=args.coaching_nudge,
        config_hash=cfg_hash,
        weekend_planner_shown=args.weekend_planner_shown,
        self_model_overlays=overlays,
        planning_signal_tokens=args.planning_signal_tokens,
        items_resolved=args.items_resolved,
        outcome_corrections=args.outcome_corrections,
        outcome_items_resolved=args.outcome_items_resolved,
        outcome_queries=args.outcome_queries,
        run_id=args.run_id,
        attempt=args.attempt,
        coverage_complete=args.coverage_complete,
        coverage_path=args.coverage,
    )


def main(argv: list[str] | None = None) -> int:
    from catchup_core.session_lock import SessionBusy  # noqa: PLC0415
    try:
        return _main(argv)
    except SessionBusy as exc:
        print(f"[health_check_writer] REFUSED: {exc}; nothing was written", file=sys.stderr)
        return 3


if __name__ == "__main__":
    sys.exit(main())
