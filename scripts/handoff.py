#!/usr/bin/env python3
"""Owner-attested one-laptop handoff manifest for Light mode."""
from __future__ import annotations

import argparse
import copy
import hashlib
import json
import os
import re
import sys
import tempfile
from contextlib import nullcontext
from dataclasses import dataclass, replace
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable, Iterable

sys.dont_write_bytecode = True
from lib.cli_base import StrictArgumentParser
from lib.light_mode import (
    SEAL_ORIGIN_AUTOMATIC,
    SEAL_ORIGIN_LEGACY,
    SEAL_ORIGIN_OWNER,
    configured_cutover,
    host_id,
    manifest_seal_origin,
    require_owner_terminal,
)
from lib.state_targets import light_markdown_targets, relative_name
from lib.sync_conflicts import ConflictScanUnknown, find_conflicts
from lib.local_paths import local_dir, local_dir_path, pipeline_checkpoint_path

MANIFEST_NAME = ".handoff.json"
MAX_AGE_HOURS = 168.0  # a weekend or a week away; the hash comparison is the real check
_MANIFEST_GENERATION_UNSET = object()
_OWNER_TAKEOVER = "run handoff.py seal --owner-confirmed on this device after confirming the other device is stopped and the sync folder is up to date"
_PROJECT_ROOT = Path(__file__).resolve().parent.parent


@dataclass(frozen=True)
class HandoffResult:
    status: str
    message: str
    changed: tuple[str, ...] = ()
    missing: tuple[str, ...] = ()
    age_hours: float | None = None
    seal_origin: str | None = None
    manifest_revision: str | None = None
    pending_run: str | None = None
    permission: bool | None = None
    scan_uncertain: bool = False
    acceptance_status: str | None = None


@dataclass(frozen=True)
class AcceptanceEvidence:
    status: str
    payload: dict[str, object] | None = None
    message: str | None = None


def seal_final(run) -> str | None:
    import checkpoint
    from catchup_core.session_lock import publication_fences

    run_id = run["run_id"]
    checkpoint.require_current(run_id)
    root = _PROJECT_ROOT
    manifest = _manifest_path(root)
    with publication_fences(pipeline_checkpoint_path(), manifest):
        current_run = checkpoint.require_current(run_id)
        require_owner(run_id, allow_completed=True)
        raw, payload, _, _ = _read_manifest_bytes(manifest)
        pending = _pending_run(payload)
        if payload.get("host") != host_id() or pending not in (None, run_id):
            raise ValueError("Catch-up handoff belongs to another run or laptop")
        selected = tuple(dict.fromkeys((*_targets(root, None), root / "state" / "health-check.md",
                                       root / "state" / "catch_up_runs.yaml")))
        stamp = datetime.now(timezone.utc)
        if pending is None:
            if payload.get("completed_run") != run_id:
                raise ValueError("Catch-up handoff has no matching pending marker")
            if current_run.get("final_manifest_revision") != hashlib.sha256(raw).hexdigest():
                return "The completed handoff does not match this run's recorded seal."
            clean, sealed = payload, raw
        else:
            if conflict := _manifest_conflicts(root, selected, manifest, payload):
                raise ValueError(conflict.message)
            clean = {**payload, "completed_run": run_id, "sealed_at": stamp.isoformat(timespec="seconds"),
                     "seal_origin": SEAL_ORIGIN_AUTOMATIC}
            clean.pop("pending_run", None)
            clean["files"] = {relative_name(path, root): _digest(path) for path in selected}
            sealed = _json_bytes(clean)
            checkpoint.update_run(run_id, lambda record: record.update(
                final_manifest_revision=hashlib.sha256(sealed).hexdigest(),
            ))
            checkpoint.require_current(run_id)
            _atomic_json(manifest, clean, expected_bytes=raw)
            if manifest.read_bytes() != sealed:
                raise RuntimeError("Catch-up handoff seal readback disagrees")

        if conflict := _manifest_conflicts(root, selected, manifest, clean):
            return conflict.message
        if clean["files"] != {relative_name(path, root): _digest(path) for path in selected}:
            return "State Files no longer match the completed handoff seal."
        try:
            acceptance_path = _acceptance_path(root)
            prior = acceptance_path.read_bytes() if acceptance_path.exists() else None
        except (OSError, ValueError):
            return "Machine-local handoff acceptance could not be read."
        acceptance = _read_acceptance(root, acceptance_path)
        if (acceptance.status == "unreadable"
                or (acceptance.payload or {}).get("pending_run") is not None
                or _read_private_progress(root, acceptance_path).status != "missing"):
            return "Existing pending or unreadable handoff evidence was preserved."
        checkpoint.require_current(run_id)
        try:
            failure = _record_exact_acceptance(
                root, manifest, sealed, clean, stamp=stamp, hostname=host_id(), expected_acceptance=prior,
            )
        except (OSError, RuntimeError, ValueError):
            return "Machine-local handoff acceptance could not be recorded."
        return failure.message if failure else None


def mark_pending(run_id, host):
    import checkpoint
    from catchup_core.session_lock import publication_fences

    local = checkpoint.current_run()
    if local is None or local.get("run_id") != run_id:
        raise checkpoint.PipelineCheckpointConflict("a newer Catch-up replaced this one")
    host = _host_binding(host)
    manifest = _manifest_path(_PROJECT_ROOT)
    with publication_fences(pipeline_checkpoint_path(), manifest):
        local = checkpoint.current_run()
        if local is None or local.get("run_id") != run_id:
            raise checkpoint.PipelineCheckpointConflict("a newer Catch-up replaced this one")
        if manifest.exists():
            raw, payload, _, _ = _read_manifest_bytes(manifest)
        else:
            raw = None
            payload = {
                "schema_version": 1, "sealed_at": datetime.now(timezone.utc).isoformat(),
                "files": {}, "owner_confirmed_sync": False, "host": host,
            }
        if _pending_run(payload) == run_id:
            if payload.get("host") != host:
                raise ValueError("Catch-up handoff belongs to another laptop")
            return
        payload = {**payload, "pending_run": run_id, "host": host,
                   "seal_origin": SEAL_ORIGIN_AUTOMATIC}
        _atomic_json(manifest, payload, expected_bytes=raw)
        if manifest.read_bytes() != _json_bytes(payload):
            raise RuntimeError("Catch-up handoff marker readback disagrees")
        checkpoint.require_current(run_id)


def pending_owner() -> dict | None:
    import checkpoint

    manifest = _manifest_path(_PROJECT_ROOT)
    try:
        local = checkpoint.current_run()
    except checkpoint.PipelineCheckpointUnavailable:
        local = None
    if not manifest.exists():
        if local is not None and local.get("host") == host_id():
            raise ValueError("Catch-up handoff has no matching pending marker")
        return None
    _, payload, _, _ = _read_manifest_bytes(manifest)
    run_id = _pending_run(payload)
    host = _host_binding(payload.get("host"))
    if run_id:
        if local is not None and local.get("run_id") == run_id and local.get("host") != host:
            raise ValueError("Catch-up handoff belongs to another laptop")
        return {"run_id": run_id, "host": host}
    completed = payload.get("completed_run")
    if (isinstance(completed, str) and completed and local is not None
            and local.get("run_id") != completed):
        return {"run_id": completed, "host": host}
    return None


def active_pending() -> dict | None:
    manifest = _manifest_path(_PROJECT_ROOT)
    if not manifest.exists():
        return None
    _, payload, _, _ = _read_manifest_bytes(manifest)
    run_id = _pending_run(payload)
    return {"run_id": run_id, "host": _host_binding(payload.get("host"))} if run_id else None


def open_run_message() -> str | None:
    """Describe a genuinely open run without changing the handoff."""
    owner = active_pending()
    if owner is None:
        return None
    local = owner["host"] == host_id()
    where = "this laptop" if local else "the other laptop"
    run = re.fullmatch(r"(\d{8})-(\d{4})-[A-Za-z0-9]+", owner["run_id"])
    started = ""
    if run:
        try:
            stamp = datetime.strptime(run[1] + run[2], "%Y%m%d%H%M")
        except ValueError:
            stamp = None
        if stamp:
            started = f" started at {stamp:%H:%M}"
            if stamp.date() != datetime.now().date():
                started += f" on {stamp:%Y-%m-%d}"
    if started:
        message = f"A Catch-up{started} on {where} and is still marked open."
    else:
        message = f"A Catch-up is still marked open on {where}."
    return message + (' Wait for it. If it has stopped, say "brief" to recover it.' if local else
                      ' Finish it there, or say "brief" here to take over.')


def completed_owner() -> dict | None:
    manifest = _manifest_path(_PROJECT_ROOT)
    if not manifest.exists():
        return None
    _, payload, _, _ = _read_manifest_bytes(manifest)
    run_id = payload.get("completed_run")
    return {"run_id": run_id, "host": _host_binding(payload.get("host"))} if isinstance(run_id, str) and run_id else None


def require_owner(run_id: str, *, allow_completed: bool = False) -> dict:
    """Require the exact host and run for an unfinished effect."""
    manifest = _manifest_path(_PROJECT_ROOT)
    if not manifest.exists():
        raise ValueError("Catch-up handoff has no matching pending marker")
    _, payload, _, _ = _read_manifest_bytes(manifest)
    pending = _pending_run(payload)
    owner = {"run_id": pending, "host": _host_binding(payload.get("host"))} if pending else None
    if owner is None and allow_completed and payload.get("completed_run") == run_id:
        if _host_binding(payload.get("host")) != host_id():
            raise ValueError("Catch-up handoff belongs to another laptop")
        return {"run_id": run_id, "host": host_id()}
    if owner is None and pending is None and payload.get("completed_run") not in (None, run_id):
        raise ValueError("a newer Catch-up replaced this one")
    if owner is None or owner.get("run_id") != run_id:
        raise ValueError("Catch-up handoff has no matching pending marker")
    if owner.get("host") != host_id():
        raise ValueError("Catch-up handoff belongs to another laptop")
    return owner


def _manifest_path(root: Path) -> Path:
    return Path(root) / "state" / MANIFEST_NAME


def _acceptance_path(root: Path, *, create: bool = True) -> Path:
    identity = hashlib.sha256(str(Path(root).resolve()).encode("utf-8")).hexdigest()[:16]
    return local_dir(create=create) / "light-handoff" / f"{identity}.json"


def _targets(root: Path, targets: Iterable[Path] | None) -> tuple[Path, ...]:
    if targets is None:
        return light_markdown_targets(Path(root))
    return tuple(sorted((Path(path) for path in targets), key=lambda path: path.as_posix()))


def _digest(path: Path) -> str | None:
    if not path.is_file():
        return None
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1 << 20), b""):
            digest.update(chunk)
    return digest.hexdigest()


class HandoffGenerationChanged(OSError):
    """The pinned handoff generation changed before atomic replacement."""


class HandoffHostBindingError(ValueError):
    """A manifest cannot authorize acceptance without a host binding."""


def _host_binding(value: object) -> str:
    if not isinstance(value, str) or not value.strip():
        raise HandoffHostBindingError("handoff host binding is missing or invalid")
    return value


def _atomic_json(
    path: Path,
    payload: dict[str, object],
    *,
    expected_bytes: bytes | None | object = _MANIFEST_GENERATION_UNSET,
) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    data = _json_bytes(payload).decode("utf-8")
    descriptor, temporary = tempfile.mkstemp(
        dir=path.parent, prefix=f".{path.name}-", suffix=".tmp"
    )
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8", newline="") as handle:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        if expected_bytes is not _MANIFEST_GENERATION_UNSET:
            try:
                current = path.read_bytes() if path.exists() else None
            except OSError as exc:
                raise HandoffGenerationChanged(
                    "pinned handoff generation could not be reread after staging"
                ) from exc
            if current != expected_bytes:
                raise HandoffGenerationChanged(
                    "pinned handoff generation changed after staging"
                )
        os.replace(temporary, path)
        if os.name != "nt":
            directory = os.open(path.parent, os.O_RDONLY)
            try:
                os.fsync(directory)
            finally:
                os.close(directory)
    except BaseException:
        try:
            os.unlink(temporary)
        except OSError:
            pass
        raise


def _json_bytes(payload: dict[str, object]) -> bytes:
    return (json.dumps(payload, indent=2, sort_keys=True) + "\n").encode("utf-8")


def _read_manifest_bytes(path: Path) -> tuple[bytes, dict[str, object], datetime, str]:
    raw = path.read_bytes()
    payload = json.loads(raw)
    if not isinstance(payload, dict) or payload.get("schema_version") != 1:
        raise ValueError("unknown handoff manifest format")
    for key in ("sealed_at", "files", "owner_confirmed_sync"):
        if key not in payload:
            raise ValueError(f"invalid handoff manifest: missing {key}")
    sealed_at = datetime.fromisoformat(str(payload["sealed_at"]).replace("Z", "+00:00"))
    files = payload["files"]
    if (payload.get("owner_confirmed_sync") is not True
            and not (payload.get("owner_confirmed_sync") is False
                     and (_pending_run(payload) or payload.get("completed_run")))
            or not isinstance(files, dict)):
        raise ValueError("invalid handoff manifest")
    _host_binding(payload.get("host"))
    origin = manifest_seal_origin(payload)
    if "pending_run" in payload:
        pending = payload["pending_run"]
        if not isinstance(pending, str) or not pending:
            raise ValueError("unknown handoff pending marker format")
    return raw, payload, sealed_at, origin


def _pending_run(payload: dict[str, object]) -> str | None:
    value = payload.get("pending_run")
    return value if isinstance(value, str) and value else None


def passive_handoff() -> bool:
    module = sys.modules.get("preflight._types")
    return (
        os.environ.get("ARTHA_PREFLIGHT_READ_ONLY") == "1"
        or (module is not None and module.read_only_mode())
    )


def _acceptance_payload(
    manifest_bytes: bytes,
    payload: dict[str, object],
    stamp: datetime,
    *,
    hostname: str | None = None,
) -> dict[str, object]:
    host = _host_binding(hostname if hostname is not None else host_id())
    if _host_binding(payload.get("host")) != host:
        raise HandoffHostBindingError("handoff host binding does not match this laptop")
    accepted: dict[str, object] = {
        "schema_version": 1,
        "manifest_revision": hashlib.sha256(manifest_bytes).hexdigest(),
        "accepted_at": stamp.isoformat(timespec="seconds"),
        "host": host,
        "seal_origin": manifest_seal_origin(payload),
    }
    if pending_run := _pending_run(payload):
        accepted["pending_run"] = pending_run
    return accepted


def _progress_path(root: Path) -> Path:
    return _acceptance_path(root, create=False).with_suffix(".progress.json")


def _accepted_pending(root: Path) -> str | None:
    evidence = _read_acceptance(root)
    if evidence.status != "valid" or evidence.payload is None:
        return None
    pending = evidence.payload.get("pending_run")
    return pending if isinstance(pending, str) and pending else None


def _read_acceptance(
    root: Path,
    acceptance_path: Path | None = None,
) -> AcceptanceEvidence:
    if acceptance_path is None:
        try:
            acceptance = _acceptance_path(root, create=False)
        except FileNotFoundError:
            return AcceptanceEvidence("missing")
        except (OSError, ValueError) as exc:
            return AcceptanceEvidence(
                "unreadable", message=f"unsafe machine-local directory: {exc}"
            )
    else:
        acceptance = acceptance_path
    try:
        payload = json.loads(acceptance.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return AcceptanceEvidence("missing")
    except (OSError, UnicodeDecodeError, ValueError, json.JSONDecodeError) as exc:
        return AcceptanceEvidence("unreadable", message=f"acceptance could not be read: {type(exc).__name__}")
    if not isinstance(payload, dict):
        return AcceptanceEvidence("unreadable", message="acceptance has an invalid record shape")
    schema_version = payload.get("schema_version", 1)
    if schema_version != 1:
        return AcceptanceEvidence("unreadable", message="acceptance has an unknown future format")
    pending = payload.get("pending_run")
    if pending is not None and (not isinstance(pending, str) or not pending):
        return AcceptanceEvidence("unreadable", message="acceptance has an invalid pending run")
    revision = payload.get("manifest_revision")
    if revision is not None and (not isinstance(revision, str) or not revision):
        return AcceptanceEvidence("unreadable", message="acceptance has an invalid manifest revision")
    if "seal_origin" in payload:
        try:
            manifest_seal_origin(payload)
        except ValueError as exc:
            return AcceptanceEvidence("unreadable", message=str(exc))
    return AcceptanceEvidence("valid", payload)


def _read_pending_progress(
    root: Path,
    *,
    pending_run: str,
    manifest_revision: str,
    current_host: str,
    run_authority: str | None = None,
    require_run_authority: bool = False,
) -> HandoffResult | None:
    try:
        payload = json.loads(_progress_path(root).read_text(encoding="utf-8"))
    except FileNotFoundError:
        return HandoffResult(
            "unverified",
            "pending managed publication has no private run progress",
            manifest_revision=manifest_revision,
            pending_run=pending_run,
            permission=False,
            acceptance_status="valid",
        )
    except (OSError, UnicodeDecodeError, ValueError, json.JSONDecodeError) as exc:
        return HandoffResult(
            "unverified",
            f"pending managed publication progress is unreadable: {type(exc).__name__}",
            manifest_revision=manifest_revision,
            pending_run=pending_run,
            permission=False,
            acceptance_status="unreadable",
        )
    if (
        not isinstance(payload, dict)
        or payload.get("schema_version") != 1
        or payload.get("pending_run") != pending_run
        or payload.get("manifest_revision") != manifest_revision
        or payload.get("host") != current_host
    ):
        return HandoffResult(
            "unverified",
            "pending managed publication progress does not match the accepted run and generation",
            manifest_revision=manifest_revision,
            pending_run=pending_run,
            permission=False,
            acceptance_status="valid",
        )
    if (
        require_run_authority
        and (
            not isinstance(run_authority, str)
            or not run_authority
            or payload.get("run_authority") != run_authority
        )
    ):
        return HandoffResult(
            "unverified",
            "pending managed publication run authority does not match the admitted caller",
            manifest_revision=manifest_revision,
            pending_run=pending_run,
            permission=False,
            acceptance_status="valid",
        )
    return None


def _read_private_progress(
    root: Path,
    acceptance_path: Path | None = None,
) -> AcceptanceEvidence:
    try:
        progress_path = (
            acceptance_path.with_suffix(".progress.json")
            if acceptance_path is not None
            else _progress_path(root)
        )
        payload = json.loads(progress_path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return AcceptanceEvidence("missing")
    except (OSError, UnicodeDecodeError, ValueError, json.JSONDecodeError) as exc:
        return AcceptanceEvidence(
            "unreadable",
            message=f"private progress could not be read: {type(exc).__name__}",
        )
    if (
        not isinstance(payload, dict)
        or payload.get("schema_version") != 1
        or not isinstance(payload.get("pending_run"), str)
        or not payload["pending_run"]
        or not isinstance(payload.get("manifest_revision"), str)
        or not payload["manifest_revision"]
        or not isinstance(payload.get("host"), str)
        or not payload["host"]
        or (
            "run_authority" in payload
            and (
                not isinstance(payload["run_authority"], str)
                or not payload["run_authority"]
            )
        )
    ):
        return AcceptanceEvidence(
            "unreadable",
            message="private progress has an invalid record shape",
        )
    return AcceptanceEvidence("valid", payload)


def begin_pending_publication(
    root: Path,
    *,
    run_id: str,
    attempt: int,
    run_authority: str,
    targets: list[dict[str, object]],
    operation: str,
    hostname: str | None = None,
    stamp: datetime | None = None,
    validate: Callable[[], str | None] | None = None,
) -> HandoffResult:
    """Bind one managed publication to the handoff marker and this laptop."""
    from catchup_core.session_lock import publication_fences

    root = Path(root)
    if (
        not isinstance(run_id, str) or not run_id
        or not isinstance(attempt, int) or isinstance(attempt, bool) or attempt < 1
        or not isinstance(run_authority, str) or not run_authority
        or not isinstance(operation, str) or not operation
        or not isinstance(targets, list) or not targets
    ):
        return HandoffResult("refused", "managed publication admission is invalid")
    manifest = _manifest_path(root)
    current_host = hostname or host_id()

    with publication_fences(pipeline_checkpoint_path(), manifest):
        try:
            old_bytes, payload, _sealed_at, _origin = _read_manifest_bytes(manifest)
        except (OSError, UnicodeDecodeError, KeyError, TypeError, ValueError) as exc:
            return HandoffResult(
                "refused", f"managed publication has no verified handoff: {type(exc).__name__}"
            )
        if _pending_run(payload) is not None:
            progress = _managed_progress(root)
            existing = progress.payload if progress.status == "valid" else None
            if (
                existing is not None
                and existing.get("pending_run") == run_id
                and existing.get("attempt") == attempt
                and existing.get("run_authority") == run_authority
                and existing.get("operation") == operation
                and existing.get("manifest_revision")
                == hashlib.sha256(old_bytes).hexdigest()
                and {
                    (
                        entry.get("target"),
                        entry.get("expected_revision"),
                    )
                    for entry in existing.get("targets", [])
                    if isinstance(entry, dict)
                }
                == {
                    (
                        entry.get("target"),
                        entry.get("expected_revision"),
                    )
                    for entry in targets
                    if isinstance(entry, dict)
                }
            ):
                checked = verify(
                    root,
                    record=False,
                    expected_pending_run=run_id,
                    run_authority=run_authority,
                    require_run_authority=True,
                )
                if checked.status == "verified":
                    return checked
            return HandoffResult(
                "refused", "managed publication marker belongs to another or mismatched run",
                pending_run=_pending_run(payload),
            )
        current = verify(root, record=False, hostname=current_host)
        if current.status != "verified":
            return HandoffResult(
                "refused", f"managed publication cannot bind an inactive handoff: {current.message}"
            )
        normalized: list[dict[str, object]] = []
        seen: set[str] = set()
        for entry in targets:
            if not isinstance(entry, dict) or sorted(entry) != [
                "expected_revision", "target"
            ]:
                return HandoffResult("refused", "managed publication target declaration is invalid")
            target_name = entry["target"]
            expected_revision = entry["expected_revision"]
            if not isinstance(target_name, str) or not target_name or target_name in seen:
                return HandoffResult("refused", "managed publication target identity is invalid")
            if not isinstance(expected_revision, str) or len(expected_revision) != 64:
                return HandoffResult("refused", "managed publication target revision is invalid")
            target = Path(target_name)
            if not target.is_relative_to(root / "state") or not target.is_file():
                return HandoffResult("refused", "managed publication target is not an exact State File")
            if _state_target_revision(target) != expected_revision:
                return HandoffResult("refused", "managed publication target changed before admission")
            if find_conflicts(target):
                return HandoffResult("refused", "managed publication target has a conflict copy")
            seen.add(target_name)
            normalized.append({
                "target": target_name,
                "expected_revision": expected_revision,
            })
        pending_payload = {**payload, "pending_run": run_id}
        pending_bytes = _json_bytes(pending_payload)
        pending_revision = hashlib.sha256(pending_bytes).hexdigest()
        now = (stamp or datetime.now(timezone.utc)).astimezone(timezone.utc)
        progress = {
            "schema_version": 1,
            "pending_run": run_id,
            "manifest_revision": pending_revision,
            "prior_manifest_revision": hashlib.sha256(old_bytes).hexdigest(),
            "host": current_host,
            "run_authority": run_authority,
            "attempt": attempt,
            "operation": operation,
            "targets": normalized,
            "guarded_observations": [],
            "bound_at": now.isoformat(timespec="seconds"),
        }
        try:
            if validate is not None:
                reason = validate()
                if reason is not None:
                    return HandoffResult("refused", reason)
            _atomic_json(_progress_path(root), progress)
            _atomic_json(manifest, pending_payload, expected_bytes=old_bytes)
            if manifest.read_bytes() != pending_bytes:
                return HandoffResult("refused", "managed publication marker readback changed")
            accepted = _acceptance_payload(pending_bytes, pending_payload, now, hostname=current_host)
            _atomic_json(_acceptance_path(root), accepted)
            stored = verify(
                root,
                record=False,
                hostname=current_host,
                run_authority=run_authority,
                require_run_authority=True,
            )
            if stored.status != "verified":
                return HandoffResult(
                    "refused", f"managed publication binding could not be verified: {stored.message}"
                )
        except (HandoffGenerationChanged, OSError, UnicodeDecodeError, ValueError) as exc:
            return HandoffResult(
                "refused", f"managed publication marker could not be bound: {type(exc).__name__}"
            )
    return HandoffResult(
        "verified",
        "managed publication marker is bound to this run and laptop",
        manifest_revision=pending_revision,
        pending_run=run_id,
        permission=True,
        acceptance_status="valid",
    )


def _state_target_revision(path: Path) -> str:
    from lib.state_writer import _read_bytes_and_token

    body, token = _read_bytes_and_token(Path(path))
    if body is None:
        raise FileNotFoundError(f"managed State File disappeared: {path}")
    return token.revision


def _managed_progress(root: Path) -> AcceptanceEvidence:
    progress = _read_private_progress(root)
    if progress.status != "valid" or progress.payload is None:
        return progress
    payload = progress.payload
    if (
        not isinstance(payload.get("attempt"), int)
        or isinstance(payload.get("attempt"), bool)
        or payload["attempt"] < 1
        or not isinstance(payload.get("operation"), str)
        or not payload["operation"]
        or not isinstance(payload.get("targets"), list)
        or not payload["targets"]
        or not isinstance(payload.get("guarded_observations"), list)
    ):
        return AcceptanceEvidence("unreadable", message="private progress has invalid managed fields")
    return progress


def verify_managed_publication(
    root: Path,
    *,
    run_id: str,
    attempt: int,
    run_authority: str,
    targets: list[str] | None = None,
    original_only: bool = False,
) -> HandoffResult:
    """Verify marker, authority and exact admitted targets for a native boundary."""
    root = Path(root)
    result = verify(
        root,
        record=False,
        expected_pending_run=run_id,
        run_authority=run_authority,
        require_run_authority=True,
    )
    if result.status != "verified" or result.pending_run != run_id:
        return result
    progress = _managed_progress(root)
    if progress.status != "valid" or progress.payload is None:
        return HandoffResult(
            "unverified", f"managed publication progress is not usable: {progress.message}",
            pending_run=run_id, permission=False,
        )
    payload = progress.payload
    if payload.get("pending_run") != run_id or payload.get("attempt") != attempt:
        return HandoffResult(
            "unverified", "managed publication authority or attempt changed",
            pending_run=run_id, permission=False,
        )
    declared = {os.path.normcase(str(entry.get("target"))): str(entry.get("expected_revision"))
                for entry in payload["targets"] if isinstance(entry, dict)}
    requested = (
        [os.path.normcase(str(target)) for target in targets]
        if targets is not None else sorted(declared)
    )
    if not requested or not set(requested).issubset(set(declared)):
        return HandoffResult(
            "unverified", "managed publication targets do not match the exact declaration",
            pending_run=run_id, permission=False,
        )
    for target_name in requested:
        expected = declared[target_name]
        target = Path(target_name)
        try:
            actual = _state_target_revision(target)
        except (OSError, RuntimeError) as exc:
            return HandoffResult(
                "unverified", f"managed publication target cannot be read: {type(exc).__name__}",
                pending_run=run_id, permission=False,
            )
        if original_only and actual != expected:
            return HandoffResult(
                "unverified", "managed publication target changed before its guarded edit",
                pending_run=run_id, permission=False,
            )
    return result


def record_guarded_native_edit(
    root: Path,
    *,
    run_id: str,
    attempt: int,
    run_authority: str,
    target: str,
) -> HandoffResult:
    """Record the pre-edit observation required to reconcile a native write."""
    from catchup_core.session_lock import publication_fences

    root = Path(root)
    target = os.path.normcase(str(Path(target).absolute()))
    manifest = _manifest_path(root)

    with publication_fences(pipeline_checkpoint_path(), manifest):
        checked = verify_managed_publication(
            root, run_id=run_id, attempt=attempt, run_authority=run_authority,
            targets=[target], original_only=True,
        )
        if checked.status != "verified":
            return checked
        from checkpoint import _read_pipeline_record

        progress_record = _read_pipeline_record(pipeline_checkpoint_path())
        if (
            progress_record is None
            or progress_record.get("run_id") != run_id
            or progress_record.get("attempt") != attempt
            or progress_record.get("phase") != "publishing"
            or progress_record.get("run_authority") != run_authority
        ):
            return HandoffResult(
                "unverified",
                "managed marker and checkpoint disagree; native edit authorization held",
                pending_run=run_id,
                permission=False,
            )
        progress = _managed_progress(root)
        if progress.status != "valid" or progress.payload is None:
            return HandoffResult("unverified", "guarded edit progress is unavailable")
        payload = dict(progress.payload)
        observations = list(payload["guarded_observations"])
        observations.append({
            "attempt": attempt,
            "target": target,
            "original_revision": next(
                entry["expected_revision"] for entry in payload["targets"]
                if entry["target"] == target
            ),
        })
        payload["guarded_observations"] = observations
        try:
            _atomic_json(_progress_path(root), payload)
        except OSError as exc:
            return HandoffResult(
                "refused", f"guarded edit evidence could not be published: {type(exc).__name__}"
            )
    return HandoffResult(
        "verified", "native edit has guarded pre-edit evidence",
        manifest_revision=checked.manifest_revision,
        pending_run=run_id,
        permission=True,
    )


def record_verified_native_edit(
    root: Path,
    *,
    run_id: str,
    attempt: int,
    run_authority: str,
    target: str,
    verified_revision: str,
    original_revision: str,
    _fence_held: bool = False,
) -> HandoffResult:
    """Record that the native proposal was re-read and verified after the edit."""
    from catchup_core.session_lock import publication_fence

    if (
        not isinstance(verified_revision, str) or len(verified_revision) != 64
        or not isinstance(original_revision, str) or len(original_revision) != 64
    ):
        return HandoffResult("unverified", "native post-edit revision is invalid")
    root = Path(root)
    target = os.path.normcase(str(Path(target).absolute()))
    fence = nullcontext() if _fence_held else publication_fence(_manifest_path(root))
    with fence:
        progress = _managed_progress(root)
        if (
            progress.status != "valid"
            or progress.payload is None
            or progress.payload.get("pending_run") != run_id
            or not isinstance(progress.payload.get("attempt"), int)
            or progress.payload["attempt"] < attempt
            or progress.payload.get("run_authority") != run_authority
        ):
            return HandoffResult(
                "unverified",
                f"native post-edit progress no longer matches: "
                f"{progress.payload.get('pending_run') if progress.payload else None}/"
                f"{progress.payload.get('attempt') if progress.payload else None}/"
                f"{bool(progress.payload.get('run_authority')) if progress.payload else False}",
            )
        payload = copy.deepcopy(progress.payload)
        matched = False
        for observation in payload.get("guarded_observations", []):
            if (
                isinstance(observation, dict)
                and observation.get("attempt") == attempt
                and observation.get("target") == target
                and observation.get("original_revision") == original_revision
            ):
                observation["verified_revision"] = verified_revision
                matched = True
        if not matched:
            return HandoffResult("unverified", "native pre-edit observation is missing")
        try:
            _atomic_json(_progress_path(root), payload)
        except OSError as exc:
            return HandoffResult(
                "refused",
                f"native post-edit evidence could not be published: {type(exc).__name__}",
            )
    return HandoffResult(
        "verified", "native post-edit evidence verified", pending_run=run_id, permission=True
    )


def advance_pending_publication(
    root: Path,
    *,
    run_id: str,
    from_attempt: int,
    to_attempt: int,
    run_authority: str,
    _fence_held: bool = False,
) -> HandoffResult:
    """Advance the private marker attempt without rewriting provenance evidence."""
    from catchup_core.session_lock import publication_fences

    root = Path(root)
    if to_attempt != from_attempt + 1:
        return HandoffResult("refused", "managed publication attempt advance is not contiguous")

    fence = (
        nullcontext()
        if _fence_held
        else publication_fences(pipeline_checkpoint_path(), _manifest_path(root))
    )
    with fence:
        checked = verify_managed_publication(
            root,
            run_id=run_id,
            attempt=from_attempt,
            run_authority=run_authority,
        )
        if checked.status != "verified":
            current = _managed_progress(root)
            if (
                current.status == "valid"
                and current.payload is not None
                and current.payload.get("pending_run") == run_id
                and current.payload.get("attempt") == to_attempt
            ):
                return HandoffResult(
                    "verified",
                    "managed publication marker is already at the requested attempt",
                    manifest_revision=(
                        checked.manifest_revision
                        or (
                            current.payload.get("manifest_revision")
                            if isinstance(current.payload.get("manifest_revision"), str)
                            else None
                        )
                    ),
                    pending_run=run_id,
                    permission=True,
                )
            return checked
        progress = _managed_progress(root)
        if progress.status != "valid" or progress.payload is None:
            return HandoffResult("unverified", "managed publication progress is unavailable")
        payload = dict(progress.payload)
        payload["attempt"] = to_attempt
        try:
            _atomic_json(_progress_path(root), payload)
        except OSError as exc:
            return HandoffResult(
                "refused", f"managed publication attempt could not advance: {type(exc).__name__}"
            )
        verified = verify(
            root,
            record=False,
            run_authority=run_authority,
            require_run_authority=True,
        )
        if verified.status != "verified":
            return HandoffResult("refused", verified.message)
    return HandoffResult(
        "verified", "managed publication attempt advanced with original evidence retained",
        manifest_revision=checked.manifest_revision,
        pending_run=run_id,
        permission=True,
    )


def release_pending_publication(
    root: Path,
    *,
    run_id: str,
    attempt: int,
    run_authority: str,
    targets: Iterable[Path] | None = None,
) -> HandoffResult:
    """Release only a terminal, exactly bound managed publication marker."""
    from catchup_core.session_lock import publication_fences

    root = Path(root)
    manifest = _manifest_path(root)
    selected = _targets(root, targets)
    with publication_fences(pipeline_checkpoint_path(), manifest):
        checked = verify_managed_publication(
            root, run_id=run_id, attempt=attempt, run_authority=run_authority
        )
        if checked.status != "verified":
            return checked
        try:
            old_bytes, payload, _sealed_at, origin = _read_manifest_bytes(manifest)
            if (
                _pending_run(payload) != run_id
                or hashlib.sha256(old_bytes).hexdigest() != checked.manifest_revision
            ):
                return HandoffResult(
                    "unverified",
                    "managed publication marker was replaced before release",
                    pending_run=_pending_run(payload),
                    permission=False,
                )
            conflicts = _manifest_conflicts(root, selected, manifest, payload)
        except (OSError, UnicodeDecodeError, KeyError, TypeError, ValueError) as exc:
            return HandoffResult("refused", f"managed publication release cannot pin State: {type(exc).__name__}")
        if conflicts is not None:
            return conflicts
        clean = {
            "schema_version": 1,
            "sealed_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
            "host": host_id(),
            "owner_confirmed_sync": True,
            "seal_origin": origin,
            "files": {relative_name(path, root): _digest(path) for path in selected},
        }
        clean_bytes = _json_bytes(clean)
        try:
            _atomic_json(manifest, clean, expected_bytes=old_bytes)
            if manifest.read_bytes() != clean_bytes:
                return HandoffResult("refused", "managed publication release readback changed")
            _progress_path(root).unlink(missing_ok=True)
            accepted = _acceptance_payload(clean_bytes, clean, datetime.now(timezone.utc))
            _atomic_json(_acceptance_path(root), accepted)
        except OSError as exc:
            return HandoffResult(
                "refused", f"managed publication marker could not be released: {type(exc).__name__}"
            )
    return HandoffResult(
        "sealed", "managed publication marker was released after reconciled terminal disposition",
        manifest_revision=hashlib.sha256(clean_bytes).hexdigest(), permission=True,
    )


def seal(
    root: Path,
    *,
    targets: Iterable[Path] | None = None,
    owner_confirmed_sync: bool,
    now: datetime | None = None,
    hostname: str | None = None,
    seal_origin: str = SEAL_ORIGIN_OWNER,
    _already_fenced: bool = False,
    _expected_manifest_bytes: bytes | None | object = _MANIFEST_GENERATION_UNSET,
    _allow_invalid_manifest_replace: bool = False,
) -> HandoffResult:
    """Seal a local handoff manifest after the owner confirms sync is complete."""
    if owner_confirmed_sync is not True:
        return HandoffResult(
            "unverified",
            "owner confirmation is required after OneDrive shows up to date; no manifest written",
        )
    if seal_origin not in {SEAL_ORIGIN_AUTOMATIC, SEAL_ORIGIN_OWNER}:
        return HandoffResult("refused", "unknown handoff seal origin")
    try:
        current_host = _host_binding(hostname if hostname is not None else host_id())
    except HandoffHostBindingError as exc:
        return HandoffResult("refused", str(exc))
    root = Path(root)
    selected = _targets(root, targets)
    manifest = _manifest_path(root)
    from catchup_core.session_lock import publication_fence

    fence = nullcontext() if _already_fenced else publication_fence(manifest)
    with fence:
        try:
            pinned_manifest_bytes = (
                manifest.read_bytes() if manifest.exists() else None
            )
        except OSError as exc:
            return HandoffResult(
                "refused",
                f"handoff manifest generation could not be pinned: {type(exc).__name__}",
            )
        if _expected_manifest_bytes is _MANIFEST_GENERATION_UNSET:
            _expected_manifest_bytes = pinned_manifest_bytes
        elif pinned_manifest_bytes != _expected_manifest_bytes:
            return HandoffResult(
                "refused",
                "handoff manifest changed before guarded publication; seal was not changed",
            )
        acceptance = _read_acceptance(root)
        if acceptance.status == "unreadable":
            return HandoffResult(
                "refused",
                f"local handoff acceptance is unreadable or inconsistent: {acceptance.message}",
                permission=False,
                acceptance_status="unreadable",
            )
        progress = _read_private_progress(root)
        if progress.status == "unreadable":
            return HandoffResult(
                "refused",
                f"local handoff private progress is unreadable or inconsistent: {progress.message}",
                permission=False,
            )
        if progress.status == "valid":
            return HandoffResult(
                "refused",
                "local handoff private progress prevents an unguarded seal",
                pending_run=(
                    progress.payload.get("pending_run")
                    if progress.payload is not None
                    else None
                ),
                permission=False,
            )
        accepted_pending = _accepted_pending(root)
        if accepted_pending is not None:
            return HandoffResult(
                "refused",
                "accepted pending managed publication prevents an unguarded seal",
                pending_run=accepted_pending,
            )
        if manifest.exists():
            try:
                _, current_manifest, _, _ = _read_manifest_bytes(manifest)
            except HandoffHostBindingError as exc:
                return HandoffResult("refused", str(exc))
            except (OSError, UnicodeDecodeError, KeyError, TypeError, ValueError, json.JSONDecodeError):
                if not _allow_invalid_manifest_replace:
                    return HandoffResult(
                        "refused",
                        "existing handoff manifest has an unreadable or unknown future format",
                    )
                current_manifest = None
            if current_manifest is not None and _pending_run(current_manifest) is not None:
                return HandoffResult(
                    "refused",
                    "handoff manifest has a pending managed publication; seal was not changed",
                    pending_run=_pending_run(current_manifest),
                )
        if _expected_manifest_bytes is not _MANIFEST_GENERATION_UNSET:
            try:
                current_bytes = manifest.read_bytes() if manifest.exists() else None
            except OSError as exc:
                return HandoffResult(
                    "refused",
                    f"handoff manifest generation could not be pinned: {type(exc).__name__}",
                )
            if current_bytes != _expected_manifest_bytes:
                return HandoffResult(
                    "refused",
                    "handoff manifest changed before guarded publication; seal was not changed",
                )
        try:
            for target in (*selected, manifest):
                conflicts = find_conflicts(
                    target,
                    canonical_targets=(*selected, manifest),
                    hostnames=(current_host,),
                )
                if conflicts:
                    return HandoffResult(
                        "refused",
                        f"conflict copy present for {relative_name(target, root)}: "
                        + ", ".join(relative_name(path, root) for path in conflicts),
                    )
        except ConflictScanUnknown as exc:
            return HandoffResult("refused", str(exc))

        from lib.write_refusals import RefusalStateUnknown, list_refusals

        try:
            from lib.write_refusals import HOLD_REASON
            refusals = {name: row for name, row in list_refusals().items()
                        if not str(row.get("reason", "")).startswith(HOLD_REASON)}
        except RefusalStateUnknown as exc:
            return HandoffResult("refused", str(exc))
        if refusals:
            return HandoffResult(
                "refused",
                f"{len(refusals)} State File write refusal(s) are uninspected; inspect and clear them "
                "(write_refusals.py list|clear) before sealing",
            )
        stamp = (now or datetime.now(timezone.utc)).astimezone(timezone.utc)
        files = {
            relative_name(path, root): _digest(path)
            for path in selected
        }
        payload: dict[str, object] = {
            "schema_version": 1,
            "sealed_at": stamp.isoformat(timespec="seconds"),
            "host": current_host,
            "owner_confirmed_sync": True,
            "seal_origin": seal_origin,
            "files": files,
        }
        try:
            if _expected_manifest_bytes is not _MANIFEST_GENERATION_UNSET:
                latest_bytes = manifest.read_bytes() if manifest.exists() else None
                if latest_bytes != _expected_manifest_bytes:
                    return HandoffResult(
                        "refused",
                        "handoff manifest changed immediately before guarded seal publication",
                    )
            expected_bytes = _json_bytes(payload)
            _atomic_json(
                manifest,
                payload,
                expected_bytes=_expected_manifest_bytes,
            )
            if manifest.read_bytes() != expected_bytes:
                return HandoffResult(
                    "refused",
                    "handoff manifest readback did not match the exact guarded seal",
                )
        except HandoffGenerationChanged:
            return HandoffResult(
                "refused",
                "handoff manifest changed after staging; seal was not changed",
            )
        except OSError as exc:
            return HandoffResult(
                "refused",
                f"handoff manifest could not be written: {type(exc).__name__}",
            )
    return HandoffResult(
        "sealed",
        f"handoff sealed for {len(files)} in-scope State Files",
        seal_origin=seal_origin,
        manifest_revision=hashlib.sha256(_json_bytes(payload)).hexdigest(),
    )


def verify(
    root: Path,
    *,
    targets: Iterable[Path] | None = None,
    now: datetime | None = None,
    record: bool = True,
    passive: bool = False,
    hostname: str | None = None,
    run_authority: str | None = None,
    require_run_authority: bool = False,
    expected_pending_run: str | None = None,
) -> HandoffResult:
    """Compare the selected State Files with the latest handoff manifest.

    ``record=False`` (hooks) never writes the machine-local acceptance record.
    ``passive=True`` also avoids creating the machine-local directory and reports
    acceptance as unknown when this laptop has no local handoff state.
    """
    root = Path(root)
    selected = _targets(root, targets)
    manifest = _manifest_path(root)
    if not manifest.is_file():
        prior = _read_acceptance(root)
        pending = prior.payload.get("pending_run") if prior.payload else None
        if conflicts := _manifest_conflicts(root, (), manifest, {}):
            if isinstance(pending, str) and pending:
                return replace(conflicts, message=f"{conflicts.message}; accepted pending managed publication marker is missing",
                               pending_run=pending)
            return conflicts
        if isinstance(pending, str) and pending:
            return HandoffResult(
                "unverified", "accepted pending managed publication marker is missing",
                pending_run=pending, permission=False, acceptance_status="valid",
            )
        return HandoffResult(
            "unverified",
            (
                "handoff manifest missing; prior local acceptance cannot authorize writes"
                if prior.status == "valid"
                else "no handoff manifest; stop writes until the other laptop is confirmed stopped and synced"
            ),
            permission=False,
            acceptance_status="stale" if prior.status == "valid" else prior.status,
        )
    try:
        manifest_bytes, payload, sealed_at, seal_origin = _read_manifest_bytes(manifest)
        files = payload["files"]
    except HandoffHostBindingError as exc:
        return HandoffResult("refused", str(exc), permission=False)
    except (OSError, UnicodeDecodeError, KeyError, TypeError, ValueError, json.JSONDecodeError):
        return HandoffResult(
            "unverified",
            "handoff manifest is unreadable or has an unknown future format",
            permission=False,
        )
    manifest_revision = hashlib.sha256(manifest_bytes).hexdigest()
    pending_run = _pending_run(payload)
    if expected_pending_run is not None and pending_run != expected_pending_run:
        return HandoffResult(
            "unverified",
            "managed publication pending run does not match the requested run",
            seal_origin=seal_origin,
            manifest_revision=hashlib.sha256(manifest_bytes).hexdigest(),
            pending_run=pending_run,
            permission=False,
        )
    acceptance = None
    try:
        acceptance = _acceptance_path(root, create=record and not passive)
    except FileNotFoundError:
        pass
    except ValueError:
        return HandoffResult(
            "refused",
            "machine-local directory is unsafe; handoff acceptance is not trusted",
            permission=False,
        )
    evidence = (
        _read_acceptance(root, acceptance) if acceptance is not None else AcceptanceEvidence("missing")
    )
    if evidence.status == "unreadable":
        return HandoffResult(
            "unverified",
            f"handoff acceptance is unknown because local evidence is unreadable or inconsistent: {evidence.message}",
            seal_origin=seal_origin,
            manifest_revision=manifest_revision,
            pending_run=pending_run,
            permission=False,
            acceptance_status="unreadable",
        )
    accepted = evidence.payload if evidence.status == "valid" else None
    accepted_pending = (
        accepted.get("pending_run") if isinstance(accepted, dict) else None
    )
    current_host = hostname or host_id()
    manifest_host = payload.get("host")
    foreign_host = (
        isinstance(manifest_host, str) and bool(manifest_host) and manifest_host != current_host
    )
    prior_host = accepted.get("host") if isinstance(accepted, dict) else None
    prior_stale = (
        isinstance(accepted, dict)
        and accepted.get("manifest_revision") != manifest_revision
    )
    def conflicts_for() -> HandoffResult | None:
        conflict = _manifest_conflicts(root, selected, manifest, payload)
        if conflict is not None and pending_run is not None:
            conflict = replace(conflict, message=f"{conflict.message}; pending managed publication: {pending_run}",
                               pending_run=pending_run)
        if conflict is not None and conflict.scan_uncertain and (
            (prior_stale and foreign_host)
            or (isinstance(accepted, dict)
                and accepted.get("manifest_revision") == manifest_revision
                and (foreign_host or (isinstance(prior_host, str) and prior_host != current_host)))
        ):
            return replace(conflict, acceptance_status="foreign")
        return conflict

    if (
        isinstance(accepted, dict)
        and accepted.get("manifest_revision") == manifest_revision
        and (foreign_host or (isinstance(prior_host, str) and prior_host != current_host))
    ):
        if conflicts := conflicts_for():
            return conflicts
        return HandoffResult(
            "unverified",
            f"handoff takeover observed: manifest host {manifest_host} supersedes this laptop's acceptance",
            seal_origin=seal_origin, manifest_revision=manifest_revision, permission=False,
            acceptance_status="foreign",
        )
    if prior_stale and pending_run is None and not accepted_pending and (passive or not record):
        if conflicts := conflicts_for():
            return conflicts
        return HandoffResult(
            "unverified",
            f"handoff takeover observed: manifest host {manifest_host} supersedes prior local acceptance; current acceptance is unknown"
            if foreign_host else "handoff generation superseded prior local acceptance; it is unknown",
            seal_origin=seal_origin, manifest_revision=manifest_revision, permission=False,
            acceptance_status="foreign" if foreign_host else "stale",
        )
    private_progress = (
        _read_private_progress(root, acceptance) if acceptance is not None else AcceptanceEvidence("missing")
    )
    if private_progress.status == "unreadable":
        return HandoffResult(
            "unverified",
            f"handoff private run progress is unreadable or inconsistent: {private_progress.message}",
            seal_origin=seal_origin,
            manifest_revision=manifest_revision,
            pending_run=pending_run,
            permission=False,
            acceptance_status="unreadable",
        )
    if private_progress.status == "valid":
        progress_payload = private_progress.payload or {}
        if (
            progress_payload.get("pending_run") != pending_run
            or progress_payload.get("manifest_revision") != manifest_revision
            or progress_payload.get("host") != (hostname or host_id())
            or progress_payload.get("pending_run") != accepted_pending
            or (
                isinstance(accepted, dict)
                and accepted.get("manifest_revision") != manifest_revision
            )
        ):
            return HandoffResult(
                "unverified",
                "pending managed publication private progress host, run or generation "
                "disagrees with the manifest or acceptance",
                seal_origin=seal_origin,
                manifest_revision=manifest_revision,
                pending_run=pending_run
                or (
                    progress_payload.get("pending_run")
                    if isinstance(progress_payload.get("pending_run"), str)
                    else None
                ),
                permission=False,
                acceptance_status=evidence.status,
            )
    if (
        isinstance(accepted_pending, str)
        and accepted_pending
        and accepted_pending != pending_run
    ):
        return HandoffResult(
            "unverified",
            "accepted pending managed publication marker is missing or was replaced",
            seal_origin=seal_origin,
            manifest_revision=manifest_revision,
            pending_run=accepted_pending,
            permission=False,
            acceptance_status="valid",
        )
    if isinstance(accepted, dict) and accepted.get("manifest_revision") == manifest_revision:
        if conflicts := conflicts_for():
            return conflicts
        if pending_run is not None:
            current_host = hostname or host_id()
            if (
                accepted_pending != pending_run
                or accepted.get("host") != payload.get("host")
                or accepted.get("host") != current_host
                or payload.get("host") != current_host
                or accepted.get("seal_origin") != seal_origin
                or seal_origin == SEAL_ORIGIN_LEGACY
            ):
                return HandoffResult(
                    "unverified",
                    "pending managed publication has no matching accepted authority on this host",
                    seal_origin=seal_origin,
                    manifest_revision=manifest_revision,
                    pending_run=pending_run,
                    permission=False,
                    acceptance_status="valid",
                )
            if progress_failure := _read_pending_progress(
                root,
                pending_run=pending_run,
                manifest_revision=manifest_revision,
                current_host=current_host,
                run_authority=run_authority,
                require_run_authority=require_run_authority,
            ):
                return progress_failure
        return HandoffResult(
            "verified",
            "handoff verified and active on this laptop; local changes are allowed",
            seal_origin=seal_origin,
            manifest_revision=manifest_revision,
            pending_run=pending_run,
            permission=True,
            acceptance_status=evidence.status,
        )
    if pending_run is not None:
        if conflicts := conflicts_for():
            return conflicts
        return HandoffResult(
            "unverified",
            "pending managed publication is held until this laptop accepts the exact marker revision",
            seal_origin=seal_origin,
            manifest_revision=manifest_revision,
            pending_run=pending_run,
            permission=False,
            acceptance_status=evidence.status,
        )
    if conflicts := conflicts_for():
        return conflicts
    stamp = (now or datetime.now(timezone.utc)).astimezone(timezone.utc)
    age_hours = (stamp - sealed_at).total_seconds() / 3600
    if age_hours < 0 or age_hours > MAX_AGE_HOURS:
        return HandoffResult(
            "unverified",
            "handoff manifest is stale or has a future timestamp",
            age_hours=age_hours,
            seal_origin=seal_origin,
            manifest_revision=manifest_revision,
            permission=False,
        )

    expected = {relative_name(path, root) for path in selected}
    recorded = set(files)
    extra = tuple(sorted(recorded - expected))
    missing_targets = tuple(sorted(expected - recorded))
    changed: list[str] = []
    missing: list[str] = []
    for target in selected:
        name = relative_name(target, root)
        recorded_digest = files.get(name)
        if not target.is_file():
            if recorded_digest is not None:
                missing.append(name)
            continue
        current = _digest(target)
        if current != recorded_digest:
            changed.append(name)
    if extra or missing_targets:
        missing.extend(missing_targets)
    if changed or missing or extra:
        detail = "; ".join(
            part
            for part in (
                f"changed: {', '.join(changed)}" if changed else "",
                f"missing: {', '.join(missing)}" if missing else "",
                f"extra entries: {', '.join(extra)}" if extra else "",
            )
            if part
        )
        return HandoffResult(
            "unverified",
            f"handoff differs from this laptop ({detail})",
            changed=tuple(sorted(changed)),
            missing=tuple(sorted(missing)),
            age_hours=age_hours,
            seal_origin=seal_origin,
            manifest_revision=manifest_revision,
            permission=False,
            acceptance_status="mismatch",
        )
    if passive:
        return HandoffResult(
            "unverified",
            "handoff acceptance is unknown because this laptop's machine-local directory is missing"
            if evidence.status == "missing" else "handoff acceptance is unknown because this laptop has no valid current acceptance record",
            permission=False,
            acceptance_status=evidence.status,
        )
    if not record:
        if evidence.status == "missing" and acceptance is None:
            return HandoffResult("unverified",
                                 "handoff acceptance is unknown because this laptop's machine-local directory is missing",
                                 permission=False, acceptance_status="missing")
        return HandoffResult(
            "verified",
            "handoff verified as far as this laptop can see",
            age_hours=age_hours,
            seal_origin=seal_origin,
            manifest_revision=manifest_revision,
            permission=True,
            acceptance_status=evidence.status,
        )
    if foreign_host:
        return HandoffResult(
            "unverified", f"handoff takeover requires owner confirmation; {_OWNER_TAKEOVER}",
            seal_origin=seal_origin, manifest_revision=manifest_revision, permission=False,
            acceptance_status=evidence.status,
        )
    try:
        from catchup_core.session_lock import publication_fence

        with publication_fence(manifest):
            if failure := _record_exact_acceptance(
                root,
                manifest,
                manifest_bytes,
                payload,
                stamp=stamp,
                hostname=hostname,
            ):
                return HandoffResult(
                    "unverified",
                    failure.message,
                    seal_origin=seal_origin,
                    manifest_revision=manifest_revision,
                    permission=False,
                )
    except OSError as exc:
        return HandoffResult(
            "unverified",
            f"handoff matched but local acceptance could not be recorded: {type(exc).__name__}",
        )
    return HandoffResult(
        "verified",
        "handoff verified as far as this laptop can see",
        age_hours=age_hours,
        seal_origin=seal_origin,
        manifest_revision=manifest_revision,
        permission=True,
    )


def _manifest_conflicts(
    root: Path,
    selected: tuple[Path, ...],
    manifest: Path,
    payload: dict[str, object],
) -> HandoffResult | None:
    try:
        source_host = str(payload.get("host") or "")
        for target in (*selected, manifest):
            conflicts = find_conflicts(
                target,
                canonical_targets=(*selected, manifest),
                hostnames=(host_id(), source_host),
            )
            if conflicts:
                return HandoffResult(
                    "unverified",
                    f"conflict copy present for {relative_name(target, root)}: "
                    + ", ".join(relative_name(path, root) for path in conflicts),
                    permission=False,
                    acceptance_status="foreign",
                )
    except ConflictScanUnknown as exc:
        return HandoffResult("unverified", str(exc), scan_uncertain=True, permission=False)
    return None


def _record_exact_acceptance(
    root: Path,
    manifest: Path,
    manifest_bytes: bytes,
    payload: dict[str, object],
    *,
    stamp: datetime,
    hostname: str | None,
    expected_acceptance: bytes | None | object = _MANIFEST_GENERATION_UNSET,
) -> HandoffResult | None:
    try:
        acceptance_payload = _acceptance_payload(
            manifest_bytes, payload, stamp, hostname=hostname,
        )
        if manifest.read_bytes() != manifest_bytes:
            return HandoffResult(
                "refused",
                "handoff manifest changed while local acceptance was being published",
            )
        _atomic_json(_acceptance_path(root), acceptance_payload, expected_bytes=expected_acceptance)
        accepted = _read_acceptance(root)
        if (
            manifest.read_bytes() != manifest_bytes
            or accepted.status != "valid"
            or accepted.payload is None
            or accepted.payload.get("manifest_revision")
            != hashlib.sha256(manifest_bytes).hexdigest()
        ):
            return HandoffResult(
                "refused",
                "handoff generation changed or acceptance readback did not match the exact publication",
            )
    except (OSError, UnicodeDecodeError, ValueError) as exc:
        return HandoffResult(
            "refused",
            f"local acceptance could not be recorded for the exact manifest: {type(exc).__name__}",
        )
    return None


def auto_seal(
    root: Path,
    *,
    targets: Iterable[Path] | None = None,
    now: datetime | None = None,
    hostname: str | None = None,
    expected_manifest_revision: str | None = None,
    consume_session_id: str | None = None,
    expected_session_generation: str | None = None,
    _already_fenced: bool = False,
    passive: bool = False,
) -> HandoffResult:
    root = Path(root)
    if passive or passive_handoff():
        return HandoffResult("refused", "handoff automatic takeover is unavailable in passive/read-only mode")
    if configured_cutover(root):
        return HandoffResult("skipped", "the Engine is enabled; Light-mode handoff does not apply")
    from catchup_core.session_lock import publication_fence

    fence = nullcontext() if _already_fenced else publication_fence(_manifest_path(root))
    with fence:
        if expected_manifest_revision is not None or consume_session_id is not None:
            if consume_session_id is not None:
                from lib.session_mode import consume_writable_revision, writable_admission

                admission = writable_admission(consume_session_id)
                if (
                    admission is None
                    or (expected_session_generation is not None
                        and admission.generation != expected_session_generation)
                    or (expected_manifest_revision is not None
                        and admission.manifest_revision != expected_manifest_revision)
                ):
                    return HandoffResult("refused", "writable session admission is missing, stale or replaced")
                expected_session_generation = admission.generation
                if expected_manifest_revision is None:
                    expected_manifest_revision = admission.manifest_revision
            if _admitted_manifest_mismatch(root, expected_manifest_revision):
                return HandoffResult("refused", "writable session admission manifest changed")
            if consume_session_id is not None:
                revision = consume_writable_revision(
                    consume_session_id, expected_generation=expected_session_generation,
                )
                if revision is None or revision != expected_manifest_revision:
                    return HandoffResult("refused", "writable session admission is missing, stale or replaced")
        return _auto_seal_fenced(
            root,
            targets=targets,
            now=now,
            hostname=hostname,
            expected_manifest_revision=expected_manifest_revision,
        )


def _admitted_manifest_mismatch(root: Path, expected_revision: str | None) -> bool:
    if expected_revision is None:
        return True
    try:
        return hashlib.sha256(_manifest_path(root).read_bytes()).hexdigest() != expected_revision
    except OSError:
        return True


def _auto_seal_fenced(
    root: Path,
    *,
    targets: Iterable[Path] | None = None,
    now: datetime | None = None,
    hostname: str | None = None,
    expected_manifest_revision: str | None = None,
) -> HandoffResult:
    """D-10 automatic takeover; only pending publication and durable refusals hold it."""
    root = Path(root)
    selected = _targets(root, targets)
    manifest = _manifest_path(root)
    if expected_manifest_revision is not None and _admitted_manifest_mismatch(root, expected_manifest_revision):
        return HandoffResult("refused", "writable session admission manifest changed")
    current_host = hostname if hostname is not None else host_id()
    try:
        current_host = _host_binding(current_host)
    except HandoffHostBindingError as exc:
        return HandoffResult("refused", str(exc))
    observed_bytes = None
    payload = None
    origin = SEAL_ORIGIN_LEGACY
    if manifest.is_file():
        try:
            observed_bytes, payload, sealed_at, origin = _read_manifest_bytes(manifest)
        except HandoffHostBindingError as exc:
            return HandoffResult("refused", str(exc))
        except (OSError, UnicodeDecodeError, KeyError, TypeError, ValueError) as exc:
            state = verify(root, targets=selected, now=now, record=False, hostname=current_host)
            if state.status == "refused":
                return state
            return HandoffResult("refused", f"handoff manifest is unreadable or has an unknown future format: {type(exc).__name__}")
    state = verify(root, targets=selected, now=now, record=False, hostname=current_host)
    if state.status == "refused":
        return state
    if getattr(state, "scan_uncertain", False):
        return replace(state, status="refused")
    if getattr(state, "acceptance_status", None) == "unreadable":
        return HandoffResult("refused", state.message, acceptance_status="unreadable")
    if state.status == "unverified" and "conflict copy present" in state.message:
        return HandoffResult("refused", state.message, acceptance_status="foreign")
    pending = _pending_run(payload) if payload is not None else None
    if pending is not None:
        if state.status == "verified":
            return HandoffResult(
                "skipped", "pending managed publication keeps the accepted writer active; clean seal skipped",
                seal_origin=origin, manifest_revision=state.manifest_revision, pending_run=pending,
            )
        return HandoffResult("refused", f"pending managed publication blocks automatic takeover: {state.message}",
                             seal_origin=origin, pending_run=pending)
    if getattr(state, "pending_run", None) is not None:
        return HandoffResult("refused", f"accepted pending managed publication blocks automatic takeover: {state.message}",
                             seal_origin=origin, pending_run=state.pending_run)
    if getattr(state, "acceptance_status", None) == "foreign":
        return HandoffResult("refused", state.message, acceptance_status="foreign")
    if payload is not None:
        if conflicts := _manifest_conflicts(root, selected, manifest, payload):
            return HandoffResult("refused", conflicts.message, scan_uncertain=conflicts.scan_uncertain,
                                 acceptance_status=conflicts.acceptance_status)
        stamp = (now or datetime.now(timezone.utc)).astimezone(timezone.utc)
        age = (stamp - sealed_at).total_seconds() / 3600
        current = {relative_name(path, root): _digest(path) for path in selected}
        if payload["host"] == current_host and payload["files"] == current and 0 <= age <= MAX_AGE_HOURS:
            try:
                if manifest.read_bytes() != observed_bytes:
                    return HandoffResult("refused", "handoff manifest changed during guarded verification; no acceptance was published")
            except OSError:
                return HandoffResult("refused", "handoff manifest could not be pinned for automatic verification")
            evidence = _read_acceptance(root)
            if evidence.status == "unreadable":
                return HandoffResult("refused", f"local handoff acceptance is unreadable: {evidence.message}")
            revision = hashlib.sha256(observed_bytes).hexdigest()
            if evidence.status != "valid" or evidence.payload is None or evidence.payload.get("manifest_revision") != revision:
                if failure := _record_exact_acceptance(
                    root, manifest, observed_bytes, payload, stamp=stamp, hostname=current_host,
                ):
                    return failure
            return HandoffResult("skipped", "nothing changed since the last seal", manifest_revision=revision)
    result = seal(
        root, targets=selected, owner_confirmed_sync=True, now=now, hostname=current_host,
        seal_origin=SEAL_ORIGIN_AUTOMATIC, _already_fenced=True,
        _expected_manifest_bytes=observed_bytes,
    )
    if result.status != "sealed":
        return result
    stamp = (now or datetime.now(timezone.utc)).astimezone(timezone.utc)
    try:
        manifest_bytes = manifest.read_bytes()
        published = json.loads(manifest_bytes)
        if manifest.read_bytes() != manifest_bytes or result.manifest_revision != hashlib.sha256(manifest_bytes).hexdigest():
            return HandoffResult("refused", "manifest changed after sealing; local acceptance was not recorded")
        if failure := _record_exact_acceptance(
            root, manifest, manifest_bytes, published, stamp=stamp, hostname=current_host,
        ):
            return failure
    except (OSError, ValueError) as exc:
        return HandoffResult("refused", f"sealed, but local acceptance could not be recorded: {type(exc).__name__}")
    return result


def _auto_seal_log_path(root: Path, *, create: bool = True) -> Path:
    return _acceptance_path(root, create=create).with_suffix(".auto-seal.json")


def _record_auto_seal(root: Path, result: HandoffResult) -> None:
    """Keep the last auto-seal outcome on this laptop so preflight can explain a refusal."""
    if passive_handoff():
        return
    try:
        _atomic_json(
            _auto_seal_log_path(root),
            {
                "schema_version": 1,
                "at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
                "status": result.status,
                "message": result.message,
            },
        )
    except OSError:
        pass


def last_auto_seal(root: Path) -> str:
    """One line describing the last auto-seal on this laptop, or an empty string."""
    try:
        record = json.loads(_auto_seal_log_path(root, create=False).read_text(encoding="utf-8"))
        return f"last auto-seal here: {record['status']} at {record['at']} ({record['message']})"
    except (OSError, UnicodeDecodeError, ValueError, KeyError):
        return "no auto-seal has run on this laptop (the end-of-turn hook may not be firing)"


def main(argv: list[str] | None = None) -> int:
    parser = StrictArgumentParser(description="Light-mode device handoff")
    parser.add_argument(
        "command", choices=("seal", "verify", "auto-seal")
    )
    parser.add_argument("--root", type=Path, default=Path(__file__).resolve().parent.parent)
    parser.add_argument(
        "--owner-confirmed",
        action="store_true",
        help="seal only after the owner confirms the sync folder is up to date",
    )
    parser.add_argument("--passive", "--read-only", action="store_true")
    args = parser.parse_args(argv)
    if args.command == "verify" and args.owner_confirmed:
        parser.error("verify accepts only --root and --passive/--read-only")
    if args.command == "seal" and args.passive:
        parser.error("seal accepts only --root and --owner-confirmed")
    if args.command == "auto-seal" and args.owner_confirmed:
        parser.error("auto-seal accepts only --root and --passive/--read-only")
    if args.command == "seal":
        if not require_owner_terminal("handoff.py seal"):
            return 20
        result = seal(args.root, owner_confirmed_sync=args.owner_confirmed)
        if result.status == "sealed":
            accepted = verify(args.root)
            if accepted.status != "verified":
                result = HandoffResult(
                    "refused", f"handoff seal did not publish verified local acceptance: {accepted.message}",
                )
    elif args.command == "auto-seal":
        # Runs from the session-end hook: never fails the session, quiet unless something needs attention.
        result = auto_seal(args.root, passive=args.passive)
        if not args.passive and not passive_handoff():
            _record_auto_seal(args.root, result)
        # A skip because this laptop never accepted the manifest leaves writes refused; say so.
        if result.status == "sealed" or (
            result.status == "skipped" and "not the active laptop" not in result.message
        ):
            return 0
        print(f"handoff not sealed ({result.status}): {result.message}", file=sys.stderr)
        return 0
    else:
        result = verify(args.root, record=False, passive=True)
    stream = sys.stdout if result.status in {"sealed", "verified"} else sys.stderr
    print(f"{result.status}: {result.message}", file=stream)
    if result.status == "unavailable":
        return 3
    return 0 if result.status in {"sealed", "verified"} else 20


if __name__ == "__main__":
    raise SystemExit(main())
