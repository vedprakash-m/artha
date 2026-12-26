"""Machine-local, single-use writable admission for one trusted host session."""
from __future__ import annotations

import hashlib
import json
import os
import uuid
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path

from catchup_core.session_lock import SessionBusy, publication_fence

from .local_paths import local_dir
from .state_writer import write_atomic

MAX_AGE_SECONDS = 15 * 60


@dataclass(frozen=True)
class Admission:
    manifest_revision: str
    generation: str


def _record_path(session_id: str, *, create: bool) -> Path:
    token = hashlib.sha256(session_id.encode("utf-8")).hexdigest()
    return local_dir(create=create) / "session-modes" / f"{token}.json"


def _valid_id(session_id: object) -> bool:
    return isinstance(session_id, str) and bool(session_id.strip())


def host_session_id() -> str | None:
    host = os.environ.get("ARTHA_HOOK_SESSION_ID")
    if not _valid_id(host):
        return None
    return host


def _read(path: Path, session_id: str, now: datetime) -> Admission | None:
    try:
        payload = json.loads(path.read_bytes())
        if (
            not isinstance(payload, dict)
            or payload.get("schema_version") != 1
            or payload.get("session_id") != session_id
            or payload.get("mode") != "writable"
        ):
            return None
        revision = payload.get("manifest_revision")
        generation = payload.get("generation")
        recorded = datetime.fromisoformat(payload["recorded_at"].replace("Z", "+00:00"))
        age = (now - recorded).total_seconds()
        if (
            not isinstance(revision, str) or not revision
            or not isinstance(generation, str) or not generation
            or age < 0 or age > MAX_AGE_SECONDS
        ):
            return None
        return Admission(revision, generation)
    except (OSError, UnicodeError, ValueError, TypeError, KeyError, AttributeError):
        return None


def record(session_id: object, mode: str, manifest_revision: str | None = None) -> bool:
    if not _valid_id(session_id) or mode not in {"read-only", "writable"}:
        return False
    if mode == "writable" and (not isinstance(manifest_revision, str) or not manifest_revision):
        return False
    payload = {
        "schema_version": 1,
        "session_id": session_id,
        "mode": mode,
        "generation": uuid.uuid4().hex,
        "recorded_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
    }
    if mode == "writable":
        payload["manifest_revision"] = manifest_revision
    try:
        path = _record_path(session_id, create=True)
        with publication_fence(path):
            result = write_atomic(path, json.dumps(payload, sort_keys=True), durable=True)
        return result.success and not result.uncertain
    except (OSError, ValueError, SessionBusy):
        return False


def writable_admission(session_id: object, *, now: datetime | None = None) -> Admission | None:
    if not _valid_id(session_id):
        return None
    try:
        return _read(
            _record_path(session_id, create=False), session_id,
            now or datetime.now(timezone.utc),
        )
    except (OSError, ValueError):
        return None


def writable_revision(session_id: object, *, now: datetime | None = None) -> str | None:
    admission = writable_admission(session_id, now=now)
    return admission.manifest_revision if admission is not None else None


def consume_writable_revision(
    session_id: object, *, expected_generation: str | None = None,
    now: datetime | None = None,
) -> str | None:
    if not _valid_id(session_id):
        return None
    try:
        path = _record_path(session_id, create=False)
        with publication_fence(path):
            current = _read(path, session_id, now or datetime.now(timezone.utc))
            if (
                current is None
                or (expected_generation is not None and current.generation != expected_generation)
            ):
                return None
            path.unlink()
            return current.manifest_revision
    except (OSError, ValueError, SessionBusy):
        return None


def admit_verified(session_id: object, root: Path, *, write_authorized: bool) -> bool:
    if not write_authorized or not _valid_id(session_id):
        return False
    from handoff import verify

    admitted = verify(root, record=False, passive=True)
    if admitted.status != "verified" or admitted.permission is not True or not admitted.manifest_revision:
        return False
    return record(session_id, "writable", admitted.manifest_revision)
