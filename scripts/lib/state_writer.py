#!/usr/bin/env python3
# pii-guard: ignore-file — infrastructure module, no personal data
"""
scripts/lib/state_writer.py — Canonical state write API for Artha.

ALL writes to ``state/*.md`` (and any other mutable state file outside
``tmp/``) MUST go through ``write()``.  Writes to ``tmp/`` (checkpoints,
ephemeral caches) use ``write_atomic()`` which skips middleware.

Architecture
------------
``write()`` composes the full middleware stack and performs an atomic write:

    current content → before_write pipeline → tempfile → os.replace() →
    after_write pipeline

``write_atomic()`` skips middleware — for low-risk, non-state tmp/ writes:

    tempfile → os.replace()

Thread-safety
-------------
``write()`` holds an installation fence and a machine-local target lock through
comparison, staging and publication.  Read/modify/write callers bind the
original ``read_versioned()`` token with ``expected_token``; the token is
rechecked immediately before replacement.  ``write_atomic()`` remains a
low-level no-lock utility for non-authoritative temporary data.

Reference implementations
--------------------------
- ``health_check_writer.py`` lines 604–620: tempfile + os.replace() pattern
- ``scripts/work/compaction_manifest.py``: crash-recovery manifest pattern

Shared write path for State Files.
"""
from __future__ import annotations

import functools
import hashlib
import math
import os
import re
import secrets
import stat
import sys
import tempfile
import time
import ctypes
from collections.abc import Callable
from collections import Counter
from contextlib import contextmanager, nullcontext
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Optional

from catchup_core.session_lock import publication_fence, publication_fences
from lib.local_paths import pipeline_checkpoint_path
from lib.write_refusals import RefusalStateUnknown

_PRELOCKED_STATE_WRITE = object()
_REPLACE_ATTEMPTS = 8
_REPLACE_BACKOFF = 0.025
_REPLACE_MAX_BACKOFF = 0.1

try:
    from .state_frontmatter import field_value, split_frontmatter, with_frontmatter_fields
except ImportError:  # scripts/lib is imported directly by legacy callers
    from state_frontmatter import field_value, split_frontmatter, with_frontmatter_fields


# ---------------------------------------------------------------------------
# Conflict tokens
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class StateWriteToken:
    """The target, native file generation and content read before a state update."""

    target: str
    revision: str
    native_identity: tuple[int, int, int, int, int, int] = (0, 0, 0, 0, 0, 0)


class StateWriteConflict(RuntimeError):
    """The file no longer matches the original read or create-if-absent token."""


class _PublicationUncertain(RuntimeError):
    """A replace reported failure but its outcome could not be verified as uncommitted."""


class _NativeRenameRefused(RuntimeError):
    def __init__(self, status: int, reason: str) -> None:
        self.status = status & 0xFFFFFFFF
        super().__init__(f"{reason} (0x{self.status:08x})")


def _native_failure_status(exc: BaseException) -> int | None:
    status = exc.status if isinstance(exc, _NativeRenameRefused) else getattr(exc, "winerror", None)
    if isinstance(status, int):
        return status & 0xFFFFFFFF
    from catchup_core.quarantine_fs_windows import QuarantineFilesystemError

    if isinstance(exc, QuarantineFilesystemError):
        match = re.search(r"\(NTSTATUS 0x([0-9a-f]{8})\)$", str(exc))
        if match:
            return int(match[1], 16)
    return None


@dataclass(frozen=True)
class HandoffAdmission:
    manifest_revision: str
    pending_run: str | None
    run_authority: str | None


# ---------------------------------------------------------------------------
# Migration-compatible frontmatter helpers (private)
# ---------------------------------------------------------------------------

def _extract_occ_version(content: str) -> int:
    """Extract a frontmatter version; absent, empty and malformed values are 0."""
    parts = split_frontmatter(content)
    if parts is None:
        return 0
    value = field_value(parts.metadata, "version")
    if not value:
        return 0
    try:
        return int(value)
    except ValueError:
        return 0


def _inject_occ_fields(content: str, version: int, source: str) -> str:
    """Losslessly update the legacy migration metadata for ``migrate_occ``."""
    now_iso = datetime.now(timezone.utc).isoformat()
    return with_frontmatter_fields(
        content,
        {
            "version": str(version),
            "last_written_by": source,
            "last_written_at": now_iso,
        },
    )


def _target_identity(path: Path) -> str:
    return os.path.normcase(str(path.absolute()))


def _native_file_identity(
    metadata: os.stat_result | None,
) -> tuple[int, int, int, int, int, int]:
    if metadata is None:
        return (0, 0, 0, 0, 0, 0)
    return (
        int(metadata.st_dev),
        int(metadata.st_ino),
        # Windows aliases birthtime to ctime and can change it across a rename.
        0 if sys.platform == "win32" else int(getattr(metadata, "st_birthtime_ns", 0) or 0),
        int(metadata.st_ctime_ns),
        int(metadata.st_mtime_ns),
        int(metadata.st_size),
    )


def _validate_state_target(path: Path, metadata: os.stat_result) -> None:
    if not stat.S_ISREG(metadata.st_mode) or metadata.st_nlink != 1:
        raise StateWriteConflict(f"State File target is not an ordinary unlinked file: {path}")
    if path.is_symlink() or getattr(metadata, "st_file_attributes", 0) & 0x400:
        raise StateWriteConflict(f"State File target is a link or reparse point: {path}")


def _token_for_bytes(
    path: Path,
    data: bytes | None,
    metadata: os.stat_result | None = None,
) -> StateWriteToken:
    if data is None:
        revision = ""
    else:
        digest = hashlib.sha256(_target_identity(path).encode("utf-8") + b"\0" + data)
        revision = digest.hexdigest()
    return StateWriteToken(
        _target_identity(path),
        revision,
        _native_file_identity(metadata),
    )


def _read_bytes_and_token(path: Path) -> tuple[bytes | None, StateWriteToken]:
    try:
        metadata = path.lstat()
    except FileNotFoundError:
        return None, _token_for_bytes(path, None)
    _validate_state_target(path, metadata)
    data = path.read_bytes()
    try:
        finished = path.lstat()
    except FileNotFoundError as exc:
        raise StateWriteConflict(f"State File changed while it was read: {path}") from exc
    _validate_state_target(path, finished)
    if _native_file_identity(metadata) != _native_file_identity(finished):
        raise StateWriteConflict(f"State File changed while it was read: {path}")
    return data, _token_for_bytes(path, data, finished)


def _normalized_connector_ref(value: str) -> str | None:
    if not re.fullmatch(r"[A-Za-z][A-Za-z0-9_-]*:.+", value):
        return None
    connector, source = value.split(":", 1)
    return f"{connector.casefold()}:{source}"


def _open_item_records(content: str) -> tuple[Counter[str], dict[str, str], list[dict[str, str]]]:
    counts: Counter[str] = Counter()
    items: dict[str, str] = {}
    rows: list[dict[str, str]] = []
    current: dict[str, str] | None = None
    for line in content.splitlines():
        if re.match(r"^\s*#{1,6}\s", line):
            current = None
            continue
        quote = None
        for index, char in enumerate(line):
            if char in "\"'" and (index == 0 or line[index - 1] != "\\"):
                if quote == char:
                    quote = None
                elif quote is None:
                    quote = char
            elif char == "#" and quote is None and (index == 0 or line[index - 1].isspace()):
                line = line[:index]
                break
        match = re.match(r"^\s*(-\s+)?([A-Za-z_]+):\s*(.*?)\s*$", line)
        if not match:
            continue
        if match.group(1):
            current = {}
            rows.append(current)
        if current is None:
            if match.group(2) not in {"id", "source_ref", "status"}:
                continue
            current = {}
            rows.append(current)
        key, value = match.group(2), match.group(3)
        if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
            value = value[1:-1]
        if key == "id":
            if re.fullmatch(r"OI-\d+", value):
                current[key] = value
        elif key == "status":
            current[key] = value.casefold()
        elif key == "source_ref":
            ref = _normalized_connector_ref(value)
            if ref is not None:
                current[key] = ref
                counts[ref] += 1
    for row in rows:
        if row.get("source_ref") and row.get("id"):
            items.setdefault(row["source_ref"], row["id"])
    return counts, items, rows


def _connector_item_refs(content: str) -> tuple[Counter[str], dict[str, str]]:
    counts, items, _ = _open_item_records(content)
    return counts, items


def _check_connector_item_refs(path: Path, current: str, proposed: str) -> None:
    if path.name.casefold() != "open_items.md":
        return
    baseline, existing = _connector_item_refs(current)
    proposed_counts, _ = _connector_item_refs(proposed)
    for ref, count in proposed_counts.items():
        if baseline[ref] and count > baseline[ref]:
            raise StateWriteConflict(
                f"Connector source_ref {ref!r} already belongs to Open Item {existing[ref]}"
                if ref in existing else f"Connector source_ref {ref!r} already exists"
            )


def check_open_item_changes(path: Path, current: str, proposed: str, baseline: dict[str, int]) -> None:
    if path.name.casefold() != "open_items.md":
        return
    _check_connector_item_refs(path, current, proposed)
    counts, _, new = _open_item_records(proposed)
    current_counts, _, old = _open_item_records(current)
    baseline_counts: Counter[str] = Counter()
    for ref, count in baseline.items():
        normalized = _normalized_connector_ref(ref)
        if normalized is not None:
            baseline_counts[normalized] += count
    for ref, count in counts.items():
        if baseline_counts.get(ref, 0) and count > current_counts.get(ref, 0):
            raise StateWriteConflict(f"Connector source_ref {ref!r} already existed when this Catch-up started")
    closed = {"closed", "done", "not_proceeding", "expired"}
    old_refs = {item["source_ref"] for item in old if item.get("source_ref") and item.get("status") in closed}
    old_ids = {item["id"]: item for item in old if item.get("id") and item.get("source_ref")
               and item.get("status") in closed}
    for item in new:
        ref = item.get("source_ref")
        if ref in old_refs and item.get("status") == "open":
            raise StateWriteConflict(f"Connector source_ref {ref!r} cannot reopen a closed item")
        if item.get("id") in old_ids and item.get("status") == "open" and ref == old_ids[item["id"]]["source_ref"]:
            raise StateWriteConflict(f"Connector source_ref {ref!r} cannot reopen {item['id']}")


def managed_target_is_committed(path: Path, revision: str, checkpoint_target: Path) -> bool:
    from checkpoint import _read_pipeline_record
    progress = _read_pipeline_record(checkpoint_target)
    return any(
        entry.get("target") == _target_identity(path)
        and entry.get("status") == "committed" and entry.get("revision") == revision
        for outcome in (progress or {}).get("committed", {}).values() if isinstance(outcome, dict)
        for entry in outcome.get("targets", []) if isinstance(entry, dict)
    )


def read_versioned(path: Path) -> tuple[str, StateWriteToken]:
    """Read exact UTF-8 bytes and return the token required by a later write."""
    path = Path(path)
    data, token = _read_bytes_and_token(path)
    if data is None:
        raise FileNotFoundError(f"State File is absent; use create_if_absent_token(): {path}")
    try:
        return data.decode("utf-8"), token
    except UnicodeDecodeError as exc:
        raise StateWriteConflict(f"State File is not valid UTF-8: {path}") from exc


def managed_write_args(operation: str, *, run_id: str | None = None,
                       attempt: int | str | None = None) -> dict[str, object]:
    """Return strict managed-write arguments from explicit or durable identity."""
    from checkpoint import read_pipeline_progress

    if run_id is None and attempt is None:
        progress = read_pipeline_progress()
        if progress is None or progress.get("phase") != "publishing":
            return {}
        run_id = progress["run_id"]
        attempt = progress["attempt"]
    if not run_id or attempt is None:
        raise StateWriteConflict("Managed scripted writer is missing run identity")
    try:
        if isinstance(attempt, bool):
            raise ValueError
        attempt = int(attempt)
    except (TypeError, ValueError) as exc:
        raise StateWriteConflict("Managed scripted writer attempt is invalid") from exc
    if attempt < 1:
        raise StateWriteConflict("Managed scripted writer attempt is invalid")
    progress = read_pipeline_progress()
    if (
        progress is None
        or progress.get("run_id") != run_id
        or progress.get("attempt") != attempt
        or progress.get("phase") != "publishing"
    ):
        raise StateWriteConflict(
            "Managed scripted writer does not match current publishing progress"
        )
    if progress.get("run_authority"):
        return {
            "managed_run_id": run_id,
            "managed_attempt": attempt,
            "managed_generation": progress["generation"],
            "managed_operation": operation,
            "managed_phase": "publishing",
        }
    raise StateWriteConflict("Managed publishing progress has no bound authority")


def create_if_absent_token(path: Path) -> StateWriteToken:
    """Return an explicit create token only while the target is absent."""
    path = Path(path)
    data, token = _read_bytes_and_token(path)
    if data is not None:
        raise StateWriteConflict(f"State File already exists; explicit create token unavailable: {path}")
    return token


def capture_native_publication(
    targets: list[tuple[Path, str | bytes]],
    *,
    operation: str,
    run_id: str,
    run_authority: str,
    human_confirmed: bool = False,
) -> dict[str, Any]:
    """Pin exact native-edit targets, original tokens and proposed results."""
    if not operation or not isinstance(operation, str):
        raise StateWriteConflict("Native publication operation is invalid")
    if not isinstance(run_id, str) or not run_id:
        raise StateWriteConflict("Native publication run ID is required")
    if not isinstance(run_authority, str) or not run_authority:
        raise StateWriteConflict("Native publication run authority is required")
    if human_confirmed is not True:
        raise StateWriteConflict("Native publication requires human confirmation")
    if not targets:
        raise StateWriteConflict("Native publication requires at least one target")
    from lib.sync_conflicts import ConflictScanUnknown, find_conflicts

    entries: list[dict[str, Any]] = []
    seen: set[str] = set()
    for raw_path, proposed in targets:
        path = Path(raw_path)
        identity = _target_identity(path)
        if identity in seen:
            raise StateWriteConflict(f"Native publication target is duplicated: {path}")
        if not isinstance(proposed, (str, bytes)):
            raise StateWriteConflict(f"Native publication proposal is invalid: {path}")
        seen.add(identity)
        admission = _require_current_handoff(path, run_authority=run_authority)
        if admission is None or admission.pending_run not in {None, run_id}:
            raise StateWriteConflict(
                "Native publication cannot bind a foreign managed handoff marker"
            )
        try:
            conflicts = find_conflicts(path)
        except ConflictScanUnknown as exc:
            raise StateWriteConflict(
                f"Native publication conflict status is unknown: {exc}"
            ) from exc
        if conflicts:
            raise StateWriteConflict(f"Native publication has conflict copies: {path}")
        current, token = read_versioned(path)
        proposed_bytes = proposed.encode("utf-8") if isinstance(proposed, str) else proposed
        try:
            proposed_text = proposed_bytes.decode("utf-8")
        except UnicodeDecodeError as exc:
            raise StateWriteConflict(
                f"Native publication proposal is not valid UTF-8: {path}"
            ) from exc
        from middleware.write_guard import WriteGuardMiddleware
        if WriteGuardMiddleware().before_write(
            path.stem, current, proposed_text
        ) is None:
            raise StateWriteConflict(
                f"Native publication proposal failed required guards: {path}"
            )
        entries.append(
            {
                "target": identity,
                "expected_revision": token.revision,
                "expected_identity": list(token.native_identity),
                "proposed_sha256": hashlib.sha256(proposed_bytes).hexdigest(),
                "proposed_size": len(proposed_bytes),
            }
        )
    return {"schema_version": 1, "operation": operation, "targets": entries}


def verify_native_publication(
    intent: dict[str, Any],
    *,
    run_id: str,
    run_authority: str,
    validator: Callable[[Path, bytes], bool] | None = None,
    manifest_fence_held: bool = False,
) -> dict[str, Any]:
    """Reconcile native edits without treating a changed hash as commitment."""
    from lib.sync_conflicts import ConflictScanUnknown, find_conflicts

    if (
        not isinstance(intent, dict)
        or intent.get("schema_version") != 1
        or not isinstance(intent.get("operation"), str)
        or not intent["operation"]
        or not isinstance(intent.get("targets"), list)
        or not intent["targets"]
    ):
        raise StateWriteConflict("Native publication intent is invalid")
    from handoff import _managed_progress, verify_managed_publication

    progress = _managed_progress(Path(__file__).resolve().parents[2])
    if progress.status != "valid" or progress.payload is None:
        raise StateWriteConflict("Native publication guarded evidence is unavailable")
    observations = progress.payload.get("guarded_observations")
    if not isinstance(observations, list):
        raise StateWriteConflict("Native publication guarded evidence is invalid")
    admitted = verify_managed_publication(
        Path(__file__).resolve().parents[2],
        run_id=run_id,
        attempt=progress.payload.get("attempt"),
        run_authority=run_authority,
        targets=[entry["target"] for entry in intent["targets"]],
    )
    if admitted.status != "verified":
        raise StateWriteConflict(admitted.message)
    outcomes: list[dict[str, Any]] = []
    for entry in intent["targets"]:
        allowed = {
            "expected_identity",
            "expected_revision",
            "proposed_sha256",
            "proposed_size",
            "target",
            "disposition",
            "scripted_revision",
            "scripted_attempt",
        }
        if (
            not isinstance(entry, dict)
            or not set(entry).issubset(allowed)
            or not {
                "expected_identity",
                "expected_revision",
                "proposed_sha256",
                "proposed_size",
                "target",
            }.issubset(entry)
            or not isinstance(entry["target"], str) or not entry["target"]
            or not isinstance(entry["expected_revision"], str)
            or len(entry["expected_revision"]) != 64
            or not isinstance(entry["expected_identity"], list)
            or len(entry["expected_identity"]) != 6
            or not all(isinstance(value, int) and not isinstance(value, bool)
                       for value in entry["expected_identity"])
            or not isinstance(entry["proposed_sha256"], str)
            or len(entry["proposed_sha256"]) != 64
            or not isinstance(entry["proposed_size"], int)
            or isinstance(entry["proposed_size"], bool)
            or entry["proposed_size"] < 0
        ):
            raise StateWriteConflict("Native publication target intent is invalid")
        path = Path(entry["target"])
        if _target_identity(path) != entry["target"]:
            raise StateWriteConflict("Native publication target identity changed")
        admission = _require_current_handoff(path, run_authority=run_authority)
        if admission is None or admission.pending_run != run_id:
            raise StateWriteConflict(
                "Native publication marker is missing during reconciliation"
            )
        try:
            if find_conflicts(path):
                raise StateWriteConflict(f"Native publication has conflict copies: {path}")
            actual_bytes, actual_token = _read_bytes_and_token(path)
            if actual_bytes is None:
                raise StateWriteConflict(f"Native publication target disappeared: {path}")
        except ConflictScanUnknown as exc:
            raise StateWriteConflict(
                f"Native publication conflict status is unknown: {exc}"
            ) from exc
        digest = hashlib.sha256(actual_bytes).hexdigest()
        original = (
            actual_token.revision == entry["expected_revision"]
            and list(actual_token.native_identity) == entry["expected_identity"]
        )
        matching_observations = [
            observation for observation in observations
            if isinstance(observation, dict)
            and observation.get("target") == entry["target"]
            and observation.get("original_revision") == entry["expected_revision"]
            and isinstance(observation.get("attempt"), int)
            and not isinstance(observation.get("attempt"), bool)
            and observation["attempt"] >= 1
        ]
        verified_observations = [
            observation for observation in matching_observations
            if observation.get("verified_revision") == actual_token.revision
        ]
        exact_proposal = (
            len(actual_bytes) == entry["proposed_size"]
            and digest == entry["proposed_sha256"]
            and (validator is None or validator(path, actual_bytes))
        )
        if (
            exact_proposal
            and matching_observations
            and not verified_observations
            and entry.get("disposition") != "scripted"
        ):
            from handoff import record_verified_native_edit

            observation_attempt = min(
                observation["attempt"] for observation in matching_observations
            )
            verified = record_verified_native_edit(
                Path(__file__).resolve().parents[2],
                run_id=run_id,
                attempt=observation_attempt,
                run_authority=run_authority,
                target=entry["target"],
                verified_revision=actual_token.revision,
                original_revision=entry["expected_revision"],
                _fence_held=manifest_fence_held,
            )
            if verified.status == "verified":
                verified_observations = matching_observations
        if original:
            status = "pending"
        elif (
            len(actual_bytes) == entry["proposed_size"]
            and digest == entry["proposed_sha256"]
            and (
                verified_observations
                or (
                    entry.get("disposition") == "scripted"
                    and entry.get("scripted_revision") == actual_token.revision
                )
            )
            and (validator is None or validator(path, actual_bytes))
        ):
            status = "committed"
        else:
            status = "uncertain"
        try:
            if find_conflicts(path):
                status = "uncertain"
        except ConflictScanUnknown as exc:
            raise StateWriteConflict(
                f"Native publication conflict recheck is unknown: {exc}"
            ) from exc
        _require_current_handoff(
            path, expected=admission, run_authority=run_authority
        )
        target_outcome = {
            "target": entry["target"],
            "status": status,
            "revision": actual_token.revision,
            "sha256": digest,
            "size": len(actual_bytes),
        }
        if status == "committed":
            target_outcome["producing_attempt"] = (
                entry["scripted_attempt"]
                if entry.get("disposition") == "scripted"
                else min(observation["attempt"] for observation in verified_observations)
            )
        outcomes.append(target_outcome)
    statuses = {entry["status"] for entry in outcomes}
    overall = (
        "uncertain" if "uncertain" in statuses
        else "committed" if statuses == {"committed"}
        else "pending"
    )
    return {"schema_version": 1, "status": overall, "targets": outcomes}


@dataclass
class WriteResult:
    """Result from a state write operation."""

    path: Path
    success: bool
    snapshot_path: Optional[Path] = None
    middleware_log: list[str] = field(default_factory=list)
    uncertain: bool = False
    conflicts_after_write: list[str] = field(default_factory=list)
    native_status: int | None = None
    failure_step: str | None = None


def _write_unfenced(
    path: Path,
    content: str,
    *,
    domain: str = "unknown",
    source: str = "system",
    snapshot: bool = True,
    pii_check: bool = True,
    ctx: Any | None = None,
    expected_token: StateWriteToken | None = None,
    refusal_recording: bool = True,
    run_authority: str | None = None,
    run_id: str | None = None,
    preapproved_content: str | None = None,
    preapproved_stack: Any | None = None,
    _handoff_fence_held: bool = False,
    deadline: float | None = None,
) -> WriteResult:
    """Canonical state write.  ALL ``state/*.md`` mutations MUST use this.

    Guarantees: middleware composition, atomic write (tempfile + os.replace),
    optional snapshot before overwrite.

    Args:
        path: Absolute or workspace-relative path to the state file.
        content: Full new file content (UTF-8 string).
        domain: Artha domain name (e.g. ``"finance"``, ``"health"``).
            Used by middleware for audit logging and PII routing.
        source: Identifying label for the caller (e.g. ``"calendar_writer"``,
            ``"fact_extractor"``).  Stored in middleware log.
        snapshot: If ``True`` and the file already exists, create one snapshot
            in ``tmp/state_snapshots/`` before overwriting.
        pii_check: If ``True``, run the PII middleware in the stack.
            Set ``False`` only for content already confirmed PII-free.
        ctx: Optional ``ArthaContext`` instance forwarded to middleware.
        expected_token: Exact ``read_versioned()`` token or create token.
        deadline: Optional finite absolute ``time.monotonic()`` publication deadline.
            Without one, publication makes a single replacement attempt.

    Returns:
        :class:`WriteResult` with ``success=True`` on success, ``False`` on
        middleware block or OS error.  ``snapshot_path`` is set when a
        pre-write snapshot was created.
    """
    if expected_token is None:
        raise TypeError(
            "expected_token is required; use read_versioned() for updates "
            "or create_if_absent_token() for creation"
        )
    if not isinstance(expected_token, StateWriteToken):
        raise TypeError(
            "expected_token must be returned by read_versioned() "
            "or create_if_absent_token()"
        )
    if deadline is not None and (
        isinstance(deadline, bool) or not isinstance(deadline, (int, float))
        or (isinstance(deadline, float) and not math.isfinite(deadline))
    ):
        raise StateWriteConflict("State File publication deadline is invalid")

    handoff_admission = (
        _catchup_handoff(Path(path), run_id) if run_id is not None
        else _require_current_handoff(Path(path), run_authority=run_authority,
                                      _fence_held=_handoff_fence_held)
    )

    result = WriteResult(path=path, success=False)
    log = result.middleware_log
    log.append(f"write called: domain={domain} source={source} path={path}")

    from lib.sync_conflicts import ConflictScanUnknown, find_conflicts

    _assert_no_conflicts(path, refusal_recording=refusal_recording)

    # ------------------------------------------------------------------ #
    # 1. Build current content (empty string for new files)               #
    # ------------------------------------------------------------------ #
    try:
        current_bytes, current_token = _read_bytes_and_token(path)
        current_content = "" if current_bytes is None else current_bytes.decode("utf-8")
    except (OSError, UnicodeDecodeError) as exc:
        log.append(f"ERROR reading current content: {exc}")
        return result

    if expected_token.target != current_token.target:
        raise StateWriteConflict(f"State File token belongs to another target: {path}")
    if (
        expected_token.native_identity != current_token.native_identity
        or expected_token.revision != current_token.revision
    ):
        state = "created" if not expected_token.revision and current_bytes is not None else "changed"
        raise StateWriteConflict(f"State File {state} after its original read: {path}")

    _check_connector_item_refs(path, current_content, content)
    try:
        stack = (
            preapproved_stack
            if preapproved_stack is not None
            else _build_middleware_stack(pii_check=pii_check)
        )
    except Exception as exc:  # noqa: BLE001
        log.append(f"BLOCKED: mandatory middleware unavailable: {exc}")
        return result
    approved = (
        preapproved_content
        if preapproved_content is not None
        else stack.before_write(domain, current_content, content, ctx)
    )
    if approved is None:
        log.append("BLOCKED by middleware before_write")
        return result  # success=False
    _check_connector_item_refs(path, current_content, approved)

    if snapshot and current_content:
        snap = _snapshot_current(path, domain, current_content)
        if snap is None:
            log.append("BLOCKED: pre-write snapshot failed")
            return result
        result.snapshot_path = snap
        log.append(f"snapshot created: {snap}")

    _assert_expected_token(path, expected_token)

    # ------------------------------------------------------------------ #
    # 2. Atomic write: tempfile → os.replace()                            #
    # ------------------------------------------------------------------ #
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_path_str = tempfile.mkstemp(
        dir=path.parent, prefix=f".{path.name}-", suffix=".tmp"
    )
    published = False
    try:
        proposed_bytes = approved.encode("utf-8")
        with os.fdopen(fd, "w", encoding="utf-8", newline="") as fh:
            fh.write(approved)
            fh.flush()
            os.fsync(fh.fileno())
        staged_bytes, staged_token = _read_bytes_and_token(Path(tmp_path_str))
        if staged_bytes != proposed_bytes:
            raise OSError("staged State File bytes changed before publication")
        staged_object_identity = staged_token.native_identity[:3]
        commit_fence = (
            nullcontext()
            if _handoff_fence_held
            else _handoff_commit_fence(path, handoff_admission)
        )
        with commit_fence:
            if run_id is not None:
                from checkpoint import require_current
                require_current(run_id)
                _catchup_handoff(Path(path), run_id)
            _replace_with_retry(
                path, tmp_path_str, expected_token, handoff_admission,
                proposed_bytes, staged_object_identity, deadline, refusal_recording, run_id=run_id,
            )
            published = True
            _fsync_directory(path.parent)
            published_bytes, published_token = _read_bytes_and_token(path)
            if published_token.native_identity[:3] != staged_object_identity:
                result.uncertain = True
                log.append(
                    "ERROR: post-publication native identity did not match the staged object"
                )
                return result
            if published_bytes != proposed_bytes:
                result.uncertain = True
                log.append("ERROR: post-publication readback did not match proposed bytes")
                return result
            _require_current_handoff(
                path, expected=handoff_admission,
                run_authority=handoff_admission.run_authority if handoff_admission is not None else None,
                _fence_held=_handoff_fence_held,
            ) if run_id is None else _catchup_handoff(Path(path), run_id)
            result.conflicts_after_write = [
                str(conflict) for conflict in find_conflicts(path)
            ]
            if result.conflicts_after_write:
                result.uncertain = True
                log.append(
                    "ERROR: conflict copy appeared after publication; result is uncertain"
                )
                return result
    except Exception as exc:  # noqa: BLE001
        try:
            os.unlink(tmp_path_str)
        except OSError:
            pass
        if published or isinstance(exc, _PublicationUncertain):
            result.uncertain = True
            log.append(f"ERROR: publication outcome uncertain: {exc}")
        else:
            if isinstance(exc, (StateWriteConflict, ConflictScanUnknown)):
                raise
            log.append(f"ERROR during atomic write: {exc}")
        return result  # success=False

    result.success = True
    log.append("write succeeded")

    # ------------------------------------------------------------------ #
    # 3. Run middleware after_write (non-fatal)                           #
    # ------------------------------------------------------------------ #
    try:
        stack.after_write(domain, path)
    except Exception as exc:  # noqa: BLE001
        log.append(f"WARN: after_write raised: {exc}")

    return result


@functools.wraps(_write_unfenced)
def write(
    path: Path,
    content: str,
    *,
    _already_fenced: bool = False,
    managed_run_id: str | None = None,
    managed_attempt: int | None = None,
    managed_generation: int | None = None,
    managed_operation: str | None = None,
    managed_phase: str = "publishing",
    run_id: str | None = None,
    **kwargs: Any,
) -> WriteResult:
    """Fenced State File write, optionally bound to recoverable managed intent."""
    def perform() -> WriteResult:
        from lib.sync_conflicts import ConflictScanUnknown
        refusal_recording = kwargs.pop("_refusal_recording", True)
        try:
            result = _write_unfenced(
                path,
                content,
                refusal_recording=refusal_recording,
                **kwargs,
            )
        except StateWriteConflict as exc:
            if refusal_recording:
                _record_refusal(Path(path), str(exc))
            raise
        except ConflictScanUnknown as exc:
            if refusal_recording:
                _record_refusal(Path(path), str(exc))
            raise StateWriteConflict(f"State File conflict status unknown: {exc}") from exc
        if refusal_recording and not result.success and not result.uncertain:
            _record_refusal(
                Path(path),
                "; ".join(result.middleware_log[-3:]) or "State File write refused",
            )
        return result

    _ensure_scripts_on_path()
    if run_id is not None:
        from checkpoint import require_current
        require_current(run_id)
        if managed_run_id is not None or managed_attempt is not None or managed_generation is not None:
            raise StateWriteConflict("Catch-up write cannot mix legacy managed identity")
        if _already_fenced is not False and _already_fenced is not _PRELOCKED_STATE_WRITE:
            raise StateWriteConflict("State File target locks cannot be supplied by the caller")
        fence = (nullcontext() if _already_fenced is _PRELOCKED_STATE_WRITE else
                 publication_fences(Path(__file__).resolve().parents[2] / "state" / ".handoff.json", Path(path)))
        with fence:
            kwargs["_handoff_fence_held"] = True
            kwargs["run_id"] = run_id
            result = perform()
            require_current(run_id)
            return result
    if Path(path).resolve().is_relative_to((Path(__file__).resolve().parents[2] / "state").resolve()):
        from checkpoint import PipelineCheckpointUnavailable, current_run
        try:
            if current_run() is not None:
                raise StateWriteConflict("Catch-up State File writes require a current run ID")
        except PipelineCheckpointUnavailable:
            pass
    managed = any(value is not None for value in (
        managed_run_id, managed_attempt, managed_generation, managed_operation
    ))
    if not managed:
        from handoff import _managed_progress

        progress = _managed_progress(Path(__file__).resolve().parents[2])
        if progress.status == "valid":
            admission = _require_current_handoff(
                Path(path), run_authority=kwargs.get("run_authority")
            )
            if admission is not None and admission.pending_run is not None:
                raise StateWriteConflict(
                    "Managed publication State File writes require checkpoint intent"
                )
    if managed and not (
        isinstance(managed_run_id, str) and managed_run_id
        and isinstance(managed_attempt, int) and not isinstance(managed_attempt, bool)
        and managed_attempt >= 1
        and isinstance(managed_generation, int) and not isinstance(managed_generation, bool)
        and managed_generation >= 1
        and isinstance(managed_operation, str) and managed_operation
    ):
        raise StateWriteConflict("Managed State File write identity is incomplete")
    if managed:
        from checkpoint import (
            begin_pipeline_effect,
            complete_pipeline_effect,
            refuse_pipeline_effect,
        )
        from handoff import verify_managed_publication
        expected_token = kwargs.get("expected_token")
        if not isinstance(expected_token, StateWriteToken):
            raise StateWriteConflict("Managed State File write requires the original token")
        checkpoint_target = pipeline_checkpoint_path()
        manifest_target = (
            Path(__file__).resolve().parents[2] / "state" / ".handoff.json"
        )
        with publication_fences(checkpoint_target, manifest_target, Path(path)):
            from checkpoint import read_pipeline_effect_claim

            try:
                authority = read_pipeline_effect_claim(
                    expected_run_id=managed_run_id,
                    expected_attempt=managed_attempt,
                    expected_generation=managed_generation,
                    phase=managed_phase,
                    path=checkpoint_target,
                )
            except RuntimeError as exc:
                raise StateWriteConflict(str(exc)) from exc
            kwargs["run_authority"] = authority
            kwargs["_handoff_fence_held"] = True
            admission = _require_current_handoff(
                Path(path), run_authority=authority
            )
            if admission is None or admission.pending_run != managed_run_id:
                raise StateWriteConflict(
                    "Managed State File write requires its exact pending run marker"
                )
            previous = managed_target_is_committed(Path(path), expected_token.revision, checkpoint_target)
            declared = verify_managed_publication(
                Path(__file__).resolve().parents[2],
                run_id=managed_run_id,
                attempt=managed_attempt,
                run_authority=authority,
                targets=[_target_identity(Path(path))],
                original_only=not previous,
            )
            if declared.status != "verified":
                raise StateWriteConflict(declared.message)
            original, original_token = _read_bytes_and_token(Path(path))
            if original is None or original_token != expected_token:
                raise StateWriteConflict(
                    "Managed State File changed before middleware admission"
                )
            _check_connector_item_refs(
                Path(path), original.decode("utf-8"), content
            )
            caller_bytes = content.encode("utf-8")
            admitted = begin_pipeline_effect(
                expected_run_id=managed_run_id,
                expected_attempt=managed_attempt,
                expected_generation=managed_generation,
                phase=managed_phase,
                intent={
                    "schema_version": 1,
                    "operation": managed_operation,
                    "targets": [{
                        "target": _target_identity(Path(path)),
                        "expected_revision": expected_token.revision,
                        "expected_identity": list(expected_token.native_identity),
                        "proposed_sha256": hashlib.sha256(caller_bytes).hexdigest(),
                        "proposed_size": len(caller_bytes),
                    }],
                },
                path=checkpoint_target,
                _fence_held=True,
            )
            stack = _build_middleware_stack(pii_check=kwargs.get("pii_check", True))
            approved = stack.before_write(
                kwargs.get("domain", "unknown"),
                original.decode("utf-8"),
                content,
                kwargs.get("ctx"),
            )
            if approved is None:
                refuse_pipeline_effect(
                    expected_run_id=managed_run_id,
                    expected_attempt=managed_attempt,
                    expected_generation=admitted["generation"],
                    path=checkpoint_target,
                    _fence_held=True,
                )
                raise StateWriteConflict(
                    "Managed State File middleware refused the exact proposal"
                )
            _check_connector_item_refs(
                Path(path), original.decode("utf-8"), approved
            )
            approved_bytes = approved.encode("utf-8")
            if approved_bytes != caller_bytes:
                refused = refuse_pipeline_effect(
                    expected_run_id=managed_run_id,
                    expected_attempt=managed_attempt,
                    expected_generation=admitted["generation"],
                    path=checkpoint_target,
                    _fence_held=True,
                )
                admitted = begin_pipeline_effect(
                    expected_run_id=managed_run_id,
                    expected_attempt=managed_attempt,
                    expected_generation=refused["generation"],
                    phase=managed_phase,
                    intent={
                        "schema_version": 1,
                        "operation": managed_operation,
                        "targets": [{
                            "target": _target_identity(Path(path)),
                            "expected_revision": expected_token.revision,
                            "expected_identity": list(expected_token.native_identity),
                            "proposed_sha256": hashlib.sha256(
                                approved_bytes
                            ).hexdigest(),
                            "proposed_size": len(approved_bytes),
                        }],
                    },
                    path=checkpoint_target,
                    _fence_held=True,
                )
            kwargs["preapproved_content"] = approved
            kwargs["preapproved_stack"] = stack
            try:
                result = perform()
            except StateWriteConflict:
                refuse_pipeline_effect(
                    expected_run_id=managed_run_id,
                    expected_attempt=managed_attempt,
                    expected_generation=admitted["generation"],
                    path=checkpoint_target,
                    _fence_held=True,
                )
                raise
            if result.success:
                published_bytes, published_token = _read_bytes_and_token(Path(path))
                if published_bytes != approved_bytes:
                    raise StateWriteConflict(
                        "Managed State File readback changed after publication"
                    )
                complete_pipeline_effect(
                    expected_run_id=managed_run_id,
                    expected_attempt=managed_attempt,
                    expected_generation=admitted["generation"],
                    outcome={
                        "schema_version": 1,
                        "attempt": managed_attempt,
                        "status": "committed",
                        "targets": [{
                            "target": _target_identity(Path(path)),
                            "status": "committed",
                            "revision": published_token.revision,
                            "sha256": hashlib.sha256(published_bytes).hexdigest(),
                            "size": len(published_bytes),
                            "producing_attempt": managed_attempt,
                        }],
                    },
                    path=checkpoint_target,
                    _fence_held=True,
                )
            elif result.uncertain:
                raise StateWriteConflict("Managed State File publication remains uncertain")
            else:
                refuse_pipeline_effect(
                    expected_run_id=managed_run_id,
                    expected_attempt=managed_attempt,
                    expected_generation=admitted["generation"],
                    path=checkpoint_target,
                    _fence_held=True,
                )
            return result
    if _already_fenced:
        if _already_fenced is not _PRELOCKED_STATE_WRITE:
            raise StateWriteConflict(
                "State File target locks cannot be supplied by the caller"
            )
        kwargs["_handoff_fence_held"] = True
        return perform()
    root = Path(__file__).resolve().parents[2]
    manifest = root / "state" / ".handoff.json"
    try:
        Path(path).resolve().relative_to((root / "state").resolve())
    except ValueError:
        with publication_fence(Path(path)):
            return perform()
    with publication_fences(manifest, Path(path)):
        kwargs["_handoff_fence_held"] = True
        return perform()


def _require_current_handoff(
    path: Path,
    *,
    expected: HandoffAdmission | None = None,
    run_authority: str | None = None,
    _fence_held: bool = False,
) -> HandoffAdmission | None:
    """Require the exact accepted Light handoff before a canonical State write."""
    root = Path(__file__).resolve().parents[2]
    try:
        path.resolve().relative_to((root / "state").resolve())
    except ValueError:
        return None

    from lib.light_mode import configured_cutover, effective_cutover

    if effective_cutover(
        configured=configured_cutover(root),
        environment=os.environ.get("ARTHA_CUTOVER"),
    ):
        return None
    from handoff import auto_seal, passive_handoff, verify

    result = verify(
        root,
        record=False,
        passive=True,
        run_authority=run_authority,
        require_run_authority=True,
    )
    if (
        result.status == "unverified"
        and expected is None
        and getattr(result, "acceptance_status", None) not in {"foreign", "unreadable"}
        and getattr(result, "pending_run", None) is None
    ):
        if passive_handoff():
            raise StateWriteConflict("State File write refused: handoff automatic takeover is unavailable in passive/read-only mode")
        takeover = auto_seal(root, _already_fenced=_fence_held)
        if takeover.status not in {"sealed", "skipped"}:
            raise StateWriteConflict(f"State File write refused: handoff automatic takeover failed: {takeover.message}")
        result = verify(root, record=False, passive=True, run_authority=run_authority,
                        require_run_authority=True)
        if result.status != "verified":
            raise StateWriteConflict(
                f"State File write refused: handoff automatic takeover did not establish acceptance: {takeover.message}; {result.message}"
            )
    if result.status != "verified":
        raise StateWriteConflict(
            f"State File write refused: Light-mode handoff is not active: {result.message}"
        )
    revision = result.manifest_revision
    if not revision:
        raise StateWriteConflict(
            "State File write refused: verified handoff has no pinned manifest revision"
        )
    try:
        current_bytes = (root / "state" / ".handoff.json").read_bytes()
    except OSError as exc:
        raise StateWriteConflict(
            f"State File write refused: Light-mode handoff could not be read back: {type(exc).__name__}"
        ) from exc
    if hashlib.sha256(current_bytes).hexdigest() != revision:
        raise StateWriteConflict(
            "State File write refused: Light-mode handoff changed during verification"
        )
    admission = HandoffAdmission(
        revision,
        result.pending_run,
        run_authority if result.pending_run is not None else None,
    )
    if expected is not None and admission != expected:
        raise StateWriteConflict(
            "State File write refused: Light-mode handoff pending generation changed after admission"
        )
    return admission


def _catchup_handoff(path: Path, run_id: str) -> HandoffAdmission | None:
    from checkpoint import require_current
    from handoff import pending_owner
    from lib.light_mode import host_id

    require_current(run_id)
    try:
        path.resolve().relative_to((Path(__file__).resolve().parents[2] / "state").resolve())
    except ValueError:
        return None
    owner = pending_owner()
    if owner is None or owner.get("run_id") != run_id or owner.get("host") != host_id():
        raise StateWriteConflict("Catch-up write requires its exact pending run marker")
    return None


@contextmanager
def _handoff_commit_fence(path: Path, admission: HandoffAdmission | None):
    if admission is None:
        yield
        return
    root = Path(__file__).resolve().parents[2]
    with publication_fence(root / "state" / ".handoff.json"):
        yield


def _record_refusal(path: Path, reason: str) -> None:
    repository = Path(__file__).resolve().parents[2]
    try:
        if not Path(path).resolve().is_relative_to(repository / "state"):
            return
        from lib.write_refusals import record_refusal
        record_refusal(Path(path), reason)
    except (OSError, RefusalStateUnknown) as exc:
        print(
            f"[state_writer] refusal marker unavailable: {type(exc).__name__}",
            file=sys.stderr,
        )


def write_current(path: Path, content: str, *, domain: str, source: str, **kwargs: Any) -> WriteResult:
    """Write with the token read now, for whole-file writers that hold no earlier token.

    The conflict check, refusal marker, atomic publication and readback still apply. A
    stale-read race is only as narrow as the time between this read and the write.
    Raises StateWriteConflict when refused so callers cannot treat a refusal as success.
    """
    path = Path(path)
    token = read_versioned(path)[1] if path.exists() else create_if_absent_token(path)
    kwargs.setdefault("pii_check", False)
    kwargs.setdefault("snapshot", path.resolve().is_relative_to(Path(__file__).resolve().parents[2]))
    result = write(path, content, domain=domain, source=source, expected_token=token, **kwargs)
    if result.uncertain or not result.success:
        raise StateWriteConflict(f"{path.name} write was not committed: " + "; ".join(result.middleware_log[-2:]))
    return result


def write_atomic(
    path: Path,
    content: str,
    *,
    durable: bool = False,
    precommit: Callable[[], bool] | None = None,
    refuse_existing: bool = False,
    verify_before_replace: Any | None = None,
    verify_directory: Any | None = None,
    managed_staging_root: Path | None = None,
    **_kwargs: Any,
) -> WriteResult:
    """Low-level atomic write WITHOUT middleware.

    Use this for ``tmp/`` files (checkpoints, ephemeral caches) where
    middleware overhead is undesirable and state guarantees are not required.

    Args:
        path: Target file path.
        content: Full content to write (UTF-8 string).
        refuse_existing: Fail rather than replace a target created during the write.
        verify_before_replace: Optional identity check called immediately before publication.
        verify_directory: Optional identity check run after temp creation and before body write.

    Returns:
        :class:`WriteResult` with ``success=True`` on success.
    """
    result = WriteResult(path=path, success=False)
    published = False
    staging_root = Path(managed_staging_root) if managed_staging_root else None
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        expected_destination = _read_bytes_and_token(path) if os.name == "nt" else None
        expected_digest = hashlib.sha256(content.encode("utf-8")).digest()
        _cleanup_stale_atomic_directories(
            path.parent.absolute(), staging_root
        )
        if staging_root is not None and not _same_volume(
            path.parent.absolute(), staging_root.absolute()
        ):
            raise ValueError(
                "managed staging is held because the off-sync volume "
                "does not match the destination volume"
            )
        expected_destination_identity = _destination_directory_identity(path.parent)
        private_dir = _new_private_atomic_directory(
            path.parent.absolute(), managed_staging_root=staging_root
        )
        fd, tmp_path_str = tempfile.mkstemp(dir=private_dir, prefix=".body-", suffix=".tmp")
    except Exception as exc:
        result.failure_step = "staging"
        result.native_status = _native_failure_status(exc)
        result.middleware_log.append(f"ERROR during atomic staging: {exc}")
        return result
    held_temp = None
    step = "staging"
    try:
        temp_identity = os.fstat(fd)
        if os.name != "nt":
            held_temp = os.dup(fd)

        def temp_matches_handle() -> bool:
            entry = os.stat(tmp_path_str, follow_symlinks=False)
            return (
                entry.st_dev == temp_identity.st_dev
                and entry.st_ino == temp_identity.st_ino
                and entry.st_mode == temp_identity.st_mode
            )

        if not temp_matches_handle():
            raise ValueError("temporary path changed before verification")
        if verify_directory is not None:
            verify_directory()
        if not temp_matches_handle():
            raise ValueError("temporary path changed before body write")
        fh = os.fdopen(fd, "w", encoding="utf-8", newline="")
        fd = -1
        with fh:
            fh.write(content)
            if durable:
                fh.flush()
                os.fsync(fh.fileno())
        if precommit is not None and not precommit():
            result.failure_step = step
            result.middleware_log.append(
                "REFUSED: precommit gate denied atomic publication"
            )
            if _unlink_verified_temp(tmp_path_str, temp_identity):
                _remove_writer_marker(private_dir)
                try:
                    os.rmdir(private_dir)
                except OSError:
                    pass
            return result
        step = "rename"

        def verify_attempt() -> None:
            if verify_before_replace is not None:
                verify_before_replace()
            if not temp_matches_handle() or (
                expected_destination is not None and _read_bytes_and_token(path) != expected_destination
            ):
                raise StateWriteConflict("Atomic publication target or temporary path changed before replace")

        if os.name != "nt":
            verify_attempt()

        _publish_private_temp(
            tmp_path_str,
            path,
            refuse_existing=refuse_existing,
            expected_destination_identity=expected_destination_identity,
            durable=durable,
            before_attempt=verify_attempt,
        )
        published = True
        step = "readback"
        destination_fd = os.open(
            path,
            os.O_RDONLY
            | getattr(os, "O_BINARY", 0)
            | getattr(os, "O_NOFOLLOW", 0),
        )
        try:
            published_identity = os.fstat(destination_fd)
            if (
                published_identity.st_dev != temp_identity.st_dev
                or published_identity.st_ino != temp_identity.st_ino
            ):
                raise ValueError("published path no longer matches temporary handle")
            with os.fdopen(os.dup(destination_fd), "rb") as published_file:
                published_digest = hashlib.file_digest(published_file, "sha256").digest()
        finally:
            os.close(destination_fd)
        if published_digest != expected_digest:
            raise ValueError("published path content does not match the verified temporary body")
        if durable and os.name == "posix":
            directory = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
            try:
                os.fsync(directory)
            finally:
                os.close(directory)
    except Exception as exc:  # noqa: BLE001
        result.failure_step = "readback" if isinstance(exc, _PublicationUncertain) else step
        result.middleware_log.append(f"ERROR during atomic write: {exc}")
        result.native_status = _native_failure_status(exc.__cause__ or exc) if isinstance(
            exc, _PublicationUncertain
        ) else _native_failure_status(exc)
        if published or isinstance(exc, _PublicationUncertain):
            result.uncertain = True
        if fd >= 0:
            try:
                os.close(fd)
            except OSError:
                pass
        temp_removed = _unlink_verified_temp(
            tmp_path_str, temp_identity if "temp_identity" in locals() else None
        )
        if temp_removed:
            _remove_writer_marker(private_dir)
        try:
            os.rmdir(private_dir)
        except OSError:
            pass
        return result
    finally:
        if held_temp is not None:
            os.close(held_temp)

    result.success = True
    if not Path(tmp_path_str).exists():
        _remove_writer_marker(private_dir)
    try:
        os.rmdir(private_dir)
    except OSError:
        pass
    return result


def _new_private_atomic_directory(
    destination_parent: Path,
    *,
    managed_staging_root: Path | None = None,
) -> Path:
    destination_parent = Path(destination_parent)
    if managed_staging_root is not None:
        root = Path(managed_staging_root)
        if os.name != "nt":  # pragma: no cover - POSIX platform branch
            root.mkdir(parents=True, mode=0o700, exist_ok=True)
        _verify_private_directory(root)
        private_dir = _create_private_run_directory(
            root, prefix=".artha-stage-"
        )
    elif os.name == "nt":
        private_dir = _create_private_run_directory(
            destination_parent, prefix=".artha-tmp-"
        )
        if not private_dir.is_dir():
            raise ValueError("private atomic directory disappeared after creation")
    else:
        private_dir = _create_private_run_directory(
            destination_parent, prefix=".artha-tmp-"
        )
    try:
        _verify_private_directory(private_dir)
    except Exception:
        try:
            os.rmdir(private_dir)
        except OSError:
            pass
        raise
    # Known limitation: another process running as the same user can alter this
    # directory and is outside the stated threat model.
    return private_dir


def _create_private_run_directory(
    root: Path, *, prefix: str = ".artha-tmp-"
) -> Path:
    path = root / f"{prefix}{secrets.token_hex(8)}"
    if os.name == "nt":
        from catchup_core.quarantine_fs_windows import (
            WindowsQuarantineDirectory,
        )

        with WindowsQuarantineDirectory.create(path, lock_file=False):
            pass
    else:
        os.mkdir(path, mode=0o700)
    (path / ".artha-writer-owner").write_text(
        f"state-writer:pid={os.getpid()}\n",
        encoding="utf-8",
    )
    return path


def _verify_private_directory(path: Path) -> None:
    if os.name == "nt":
        from catchup_core.quarantine_fs_windows import ensure_private_directory

        ensure_private_directory(path)
        return
    metadata = path.lstat()
    if (
        stat.S_ISLNK(metadata.st_mode)
        or not stat.S_ISDIR(metadata.st_mode)
        or metadata.st_uid != os.getuid()
        or stat.S_IMODE(metadata.st_mode) != 0o700
    ):
        raise ValueError("private atomic directory is unsafe")


def _unlink_verified_temp(path: str, identity: Any | None) -> bool:
    if identity is None:
        return False
    try:
        observed = os.stat(path, follow_symlinks=False)
        if (
            observed.st_dev != identity.st_dev
            or observed.st_ino != identity.st_ino
        ):
            return False
        os.unlink(path)
        return True
    except OSError:
        return False


def _remove_writer_marker(directory: Path) -> None:
    try:
        marker = Path(directory) / ".artha-writer-owner"
        marker_text = marker.read_text(encoding="utf-8")
        if marker_text.startswith("state-writer:pid="):
            marker.unlink()
    except OSError:
        pass


def _publish_private_temp(
    source: str,
    destination: Path,
    *,
    refuse_existing: bool,
    expected_destination_identity: Any | None = None,
    durable: bool = False,
    before_attempt: Callable[[], None] | None = None,
) -> None:
    if os.name == "nt":
        _publish_private_temp_windows(
            Path(source),
            destination,
            replace_existing=not refuse_existing,
            expected_destination_identity=expected_destination_identity,
            durable=durable,
            before_attempt=before_attempt,
        )
        return
    if refuse_existing:
        os.link(source, destination)
        identity = os.stat(source, follow_symlinks=False)
        _unlink_verified_temp(source, identity)
    else:
        os.replace(source, destination)


def _publish_private_temp_windows(
    source: Path,
    destination: Path,
    *,
    replace_existing: bool,
    expected_destination_identity: Any | None = None,
    durable: bool = False,
    before_attempt: Callable[[], None] | None = None,
) -> None:
    from catchup_core.quarantine_fs_windows import (
        WindowsQuarantineDirectory,
        _FileRenameInfo,
        _IoStatusBlock,
    )

    source = source.absolute()
    destination = destination.absolute()
    with WindowsQuarantineDirectory.open(
        destination.parent, owner_private=False
    ) as destination_directory:
        if (
            expected_destination_identity is not None
            and destination_directory.identity != expected_destination_identity
        ):
            raise ValueError("destination directory identity changed")
        with WindowsQuarantineDirectory.open(source.parent) as private_directory:
            with private_directory.open_file(
                source.name, writable=True, rename=True, private=False
            ) as staged:
                staged.flush()
                encoded = destination.name.encode("utf-16-le")
                offset = _FileRenameInfo.FileName.offset
                buffer = ctypes.create_string_buffer(offset + len(encoded))
                info = ctypes.cast(
                    buffer, ctypes.POINTER(_FileRenameInfo)
                ).contents
                info.ReplaceIfExists = int(replace_existing)
                info.RootDirectory = destination_directory.handle
                info.FileNameLength = len(encoded)
                ctypes.memmove(
                    ctypes.addressof(info) + offset, encoded, len(encoded)
                )
                io_status = _IoStatusBlock()
                def rename() -> int:
                    return staged._native.ntdll.NtSetInformationFile(
                        staged.handle,
                        ctypes.byref(io_status),
                        buffer,
                        len(buffer),
                        staged._native.FILE_RENAME_INFO,
                    )

                status = rename() if before_attempt is None else _retry_windows_rename(rename, before_attempt)
                if status < 0:
                    raise _NativeRenameRefused(status, "handle-relative publication refused")
                if durable:
                    try:
                        staged.flush()
                    except Exception as exc:
                        raise _PublicationUncertain("native rename succeeded but flush failed") from exc


def _replace_backoff(attempt: int) -> float:
    return min(_REPLACE_BACKOFF * (2 ** attempt), _REPLACE_MAX_BACKOFF)


def _retry_windows_rename(rename: Callable[[], int], verify: Callable[[], None]) -> int:
    """Retry only explicit pre-rename access or sharing failures."""
    status = 0
    for attempt in range(_REPLACE_ATTEMPTS):
        try:
            verify()
        except (OSError, ValueError, RuntimeError) as exc:
            if not attempt:
                raise
            raise _NativeRenameRefused(status, "handle-relative retry could not verify the original target") from exc
        status = rename()
        if status & 0xFFFFFFFF not in {0xC0000022, 0xC0000043, 0xC0000056}:
            return status
        if attempt + 1 < _REPLACE_ATTEMPTS:
            time.sleep(_replace_backoff(attempt))
    return status


def _destination_directory_identity(path: Path) -> Any | None:
    if os.name != "nt":
        return None
    from catchup_core.quarantine_fs_windows import (
        WindowsQuarantineDirectory,
    )

    with WindowsQuarantineDirectory.open(path, owner_private=False) as directory:
        return directory.identity


def _destination_volume(path: Path) -> Any:
    path = Path(path)
    if os.name == "nt":
        identity = _destination_directory_identity(path)
        if identity is None:
            raise ValueError("destination volume identity is unavailable")
        return identity.volume_serial
    return path.stat().st_dev  # pragma: no cover - POSIX platform branch


def _same_volume(left: Path, right: Path) -> bool:
    right = Path(right)
    if right.parent and not right.exists():
        if os.name == "nt":
            from catchup_core.quarantine_fs_windows import ensure_private_directory

            ensure_private_directory(right)
        else:
            right.mkdir(parents=True, mode=0o700, exist_ok=True)
    return _destination_volume(left) == _destination_volume(right)


def _cleanup_stale_atomic_directories(
    destination_parent: Path,
    managed_staging_root: Path | None = None,
    *,
    now: float | None = None,
) -> None:
    current = time.time() if now is None else now
    targets = [
        (Path(destination_parent), re.compile(r"^\.artha-tmp-[0-9a-f]{16}$")),
    ]
    if managed_staging_root is not None:
        targets.append((
            Path(managed_staging_root),
            re.compile(r"^\.artha-stage-[0-9a-f]{16}$"),
        ))
    for root, pattern in targets:
        if not root.exists() or not root.is_dir() or root.is_symlink():
            continue
        for candidate in root.iterdir():
            if (
                not pattern.fullmatch(candidate.name)
                or candidate.is_symlink()
                or not candidate.is_dir()
            ):
                continue
            try:
                metadata = candidate.lstat()
                if current - metadata.st_mtime < 3600:
                    continue
                if _is_posix():
                    if (  # pragma: no cover - POSIX platform branch
                        metadata.st_uid != os.getuid()
                        or stat.S_IMODE(metadata.st_mode) != 0o700
                    ):
                        continue
                else:
                    _verify_private_directory(candidate)
                marker = candidate / ".artha-writer-owner"
                if not marker.is_file() or marker.is_symlink():
                    continue
                marker_text = marker.read_text(encoding="utf-8")
                if not marker_text.startswith(("state-writer:pid=", "state-writer:pid\n")):
                    continue
                for child in candidate.iterdir():
                    if re.fullmatch(r"\.body-[A-Za-z0-9_-]+\.tmp", child.name):
                        if child.is_file() and not child.is_symlink():
                            child.unlink()
                marker.unlink()
                os.rmdir(candidate)
            except (OSError, ValueError):
                print(
                    f"[state_writer] stale private directory retained: {candidate}",
                    file=sys.stderr,
                )
                continue


def _is_posix() -> bool:
    return os.name != "nt"


# ---------------------------------------------------------------------------
# Internal helpers
# ---------------------------------------------------------------------------

def _build_middleware_stack(*, pii_check: bool = True):
    """Build the default middleware composition for state writes.

    Imports are deferred to avoid circular dependency during bootstrap.
    """
    try:
        # Add scripts/ directory to path so middleware imports resolve from
        # wherever state_writer.py is imported (scripts/lib/ is one level deep)
        _ensure_scripts_on_path()

        from middleware import compose_middleware  # noqa: PLC0415
        from middleware.write_guard import WriteGuardMiddleware  # noqa: PLC0415
        from middleware.audit_middleware import AuditMiddleware  # noqa: PLC0415

        middlewares: list = [WriteGuardMiddleware(), AuditMiddleware()]

        if pii_check:
            from middleware.pii_middleware import PIIMiddleware  # noqa: PLC0415
            middlewares.insert(0, PIIMiddleware())

        return compose_middleware(middlewares, mandatory=True)
    except Exception:
        raise RuntimeError("required write middleware could not be loaded") from None


def _ensure_scripts_on_path() -> None:
    """Add the ``scripts/`` directory to sys.path if not already present."""
    # state_writer.py lives at scripts/lib/state_writer.py
    # so parent.parent is scripts/
    scripts_dir = str(Path(__file__).resolve().parent.parent)
    if scripts_dir not in sys.path:
        sys.path.insert(0, scripts_dir)


def _snapshot_current(path: Path, domain: str, content: str) -> Path | None:
    from lib.state_snapshot import snapshot

    repository = Path(__file__).resolve().parents[2]
    try:
        path.resolve().relative_to(repository)
    except ValueError:
        root = path.parent
    else:
        root = repository
    return snapshot(domain, content, artha_dir=root, target=path)


def _assert_expected_token(path: Path, expected: StateWriteToken) -> bytes | None:
    data, current = _read_bytes_and_token(path)
    if current != expected:
        state = "created" if not expected.revision and current.revision else "changed"
        raise StateWriteConflict(f"State File {state} after its original read: {path}")
    return data


def _assert_no_conflicts(path: Path, *, refusal_recording: bool) -> None:
    from lib.sync_conflicts import find_conflicts

    conflicts = find_conflicts(path)
    if conflicts:
        if refusal_recording:
            _record_refusal(
                path,
                "conflict copy present: " + ", ".join(conflict.name for conflict in conflicts),
            )
        raise StateWriteConflict(
            f"State File write refused: conflict copy present for {path}: "
            + ", ".join(str(conflict) for conflict in conflicts)
        )


def _replace_with_retry(
    path: Path, staged: str, expected: StateWriteToken,
    admission: HandoffAdmission | None, proposed: bytes,
    staged_identity: tuple[int, int, int], deadline: float | None,
    refusal_recording: bool, *, run_id: str | None = None,
) -> None:
    """Retry only verified pre-commit Windows sharing/access failures."""
    original = None
    for attempt in range(_REPLACE_ATTEMPTS):
        _assert_no_conflicts(path, refusal_recording=refusal_recording)
        if run_id is None:
            _require_current_handoff(
                path, expected=admission,
                run_authority=admission.run_authority if admission is not None else None,
            )
        else:
            from checkpoint import require_current
            require_current(run_id)
            _catchup_handoff(path, run_id)
        current = _assert_expected_token(path, expected)
        if attempt == 0:
            original = current
        if deadline is not None and time.monotonic() >= deadline:
            raise TimeoutError("State File publication deadline expired")
        try:
            os.replace(staged, path)
            return
        except OSError as exc:
            if sys.platform != "win32" or getattr(exc, "winerror", None) not in (5, 32):
                raise
            try:
                actual, token = _read_bytes_and_token(path)
            except OSError as verification:
                raise _PublicationUncertain("target could not be verified after replace") from verification
            if token != expected or actual != original:
                if actual == proposed and token.native_identity[:3] == staged_identity:
                    raise _PublicationUncertain("replace reported failure after committing") from exc
                raise StateWriteConflict(f"State File changed after its original read: {path}") from exc
            if deadline is None or attempt + 1 == _REPLACE_ATTEMPTS:
                raise
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError("State File publication deadline expired") from exc
            time.sleep(min(_replace_backoff(attempt), remaining))


def _fsync_directory(path: Path) -> None:
    if os.name == "nt":
        return
    descriptor = os.open(path, os.O_RDONLY)
    try:
        os.fsync(descriptor)
    finally:
        os.close(descriptor)
