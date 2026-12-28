#!/usr/bin/env python3
"""state_guard.py - off-repo State File snapshots, restore drill, and a loud freshness/shrink check.

Why this exists: the automatic backups lived inside the repo checkout, next to ``state/``, so one
deletion removed both, and nothing alarmed because the old check only fired when a backup ran and
failed.  This tool keeps its copies OUTSIDE the checkout and judges health by time and content, not
by whether a backup job reported an error.

Commands (all exit non-zero on a problem so callers cannot miss it):
  snapshot [--force]   copy State Files to <backup root>/<UTC stamp>/ with a sha256 manifest.
                       Refuses when state shrank >20% against the newest snapshot (so a wiped
                       state can never replace a good backup) unless --force.
                       After publishing, retain the newest 30 snapshots.
  verify [--no-decrypt] re-hash the newest snapshot and decrypt-test every .age file in memory.
  check [--snapshot-if-stale] [--max-age-hours N]
                       loud health check: FAIL when no snapshot exists, the newest is too old,
                       or the live state lost files against it.  With --snapshot-if-stale a healthy
                       but stale state is snapshotted first (self-healing, no scheduler needed).
  restore DEST         restore the newest snapshot into an EMPTY folder (never overwrites).
  drill [--no-decrypt] restore under the private backup root, hash-verify, decrypt every .age, compare
                       the exact pinned membership with live State, then discard; fails loudly on drift.
  mirror-gfs           copy the in-repo GFS catalog (backups/) to ~/.artha-local/gfs-mirror.
  status               one-line summary.
  changes [Nd]         compare Personal State File names and hashes in backup manifests.

Backup root: $ARTHA_STATE_BACKUP_DIR or ~/.artha-local/state-backups (outside the checkout, 0700).
"""
from __future__ import annotations

import base64
import hashlib
import json
import os
import re
import shutil
import stat
import subprocess
import sys
if __name__ == "__main__" and "check" in sys.argv:
    sys.dont_write_bytecode = True
import time
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path, PureWindowsPath
from typing import Any
from uuid import uuid4

from catchup_core.session_lock import session_lock
from lib.backup_policy import GFS_RETENTION, MAX_BACKUPS, dated_archives, publish_new_archive
from lib.cli_base import StrictArgumentParser
from lib.local_paths import ensure_posix_private_directory
from lib.state_writer import write_atomic

ARTHA_DIR = Path(__file__).resolve().parent.parent
STATE_DIR = ARTHA_DIR / "state"
SHRINK_LIMIT = 0.20          # refuse/alarm when live file count drops by more than this
DEFAULT_MAX_AGE_HOURS = 48
KEEP_SNAPSHOTS = MAX_BACKUPS
_INCLUDE_SUFFIXES = {".md", ".age", ".yaml", ".yml", ".json", ".txt", ".csv"}
_EXCLUDE_NAMES = {"telemetry.jsonl", "checkpoint.json", ".DS_Store", ".gitkeep"}
_EXCLUDE_PREFIXES = ("skills_cache.json", "personal_skills_cache.json")
_EXCLUDE_DIRS = {"traces", "connectors", "templates", "__pycache__"}   # regenerated, or legacy tracked templates
MAX_FILE_BYTES = 3 * 1024 * 1024    # keeps decks, images and other large work files out of every snapshot
INVENTORY_VERSION = 2
# connector_coverage.json is written by lib.connector_coverage.CoverageStore._write.
STATIC_RECOVERY_CURSOR_PATHS = (".artha-local/connector_coverage.json",)
DECRYPT_TIMEOUT_SECONDS = 60
COMBINED_SCOPE = "combined-state-files"
PERSONAL_SCOPE = "personal-state-files"
DEFAULT_SCOPE = COMBINED_SCOPE
_OWNER_MARKER = ".checkout-owner.json"


def warning_kind(warning) -> str | None:
    if isinstance(warning, dict):
        return warning.get("kind") if isinstance(warning.get("kind"), str) else None
    if isinstance(warning, str) and warning.startswith("GFS:"):
        return "gfs"
    if isinstance(warning, str) and warning.startswith("mirror:"):
        return "mirror"
    return None


def warning_message(warning) -> str:
    if isinstance(warning, dict):
        return str(warning.get("message") or warning.get("kind") or "")
    return str(warning)


def protect(run) -> dict:
    """Recheck the actual backup products, never an earlier run's receipt."""
    import checkpoint
    import backup

    run_id = run["run_id"]
    checkpoint.require_current(run_id)
    warnings = list(run.get("warnings", []))
    day = run["local_date"]
    date = datetime.fromisoformat(day).date()
    try:
        checkpoint.require_current(run_id)
        registry = backup.load_backup_registry()
        count = backup.backup_snapshot(registry, today=date, run_id=run_id)
        if count == 0:
            if not any(warning_kind(item) == "gfs" for item in warnings):
                warnings.append({"kind": "gfs", "message": "GFS: snapshot failed"})
        elif count == backup.BACKUP_DEFERRED:
            if not registry:
                if not any(warning_kind(item) == "gfs" for item in warnings):
                    warnings.append({"kind": "gfs", "message": "GFS: no verified same-day archive"})
        else:
            warnings = [warning for warning in warnings if warning_kind(warning) != "gfs"]
    except (OSError, RuntimeError, TypeError, ValueError) as exc:
        warning = {"kind": "gfs", "message": f"GFS: {exc}"}
        if not any(warning_kind(item) == "gfs" and warning_message(item) == warning["message"] for item in warnings):
            warnings.append(warning)
    try:
        checkpoint.require_current(run_id)
        code, message = snapshot(STATE_DIR, include_work=False, work_allowed=True, run_id=run_id)
        if code:
            warnings.append(message)
            run["warnings"] = warnings
            return {"protected": False, "reason": message or "snapshot protection failed", "warnings": warnings}
        checkpoint.require_current(run_id)
        code, message = drill(STATE_DIR, include_work=False)
        if code:
            warnings.append(message)
            run["warnings"] = warnings
            return {"protected": False, "reason": message or "restore drill failed", "warnings": warnings}
        checkpoint.require_current(run_id)
        code, message = mirror_gfs()
        if code:
            warning = {"kind": "mirror", "message": message}
            if not any(warning_kind(item) == "mirror" and warning_message(item) == message for item in warnings):
                warnings.append(warning)
        else:
            warnings = [warning for warning in warnings if warning_kind(warning) != "mirror"]
    except (OSError, RuntimeError, TypeError, ValueError) as exc:
        warnings.append(str(exc))
        run["warnings"] = warnings
        return {"protected": False, "reason": str(exc) or "backup protection failed", "warnings": warnings}
    checkpoint.require_current(run_id)
    run["warnings"] = warnings
    return {"protected": True, "warnings": warnings}


def backup_root() -> Path:
    env = os.environ.get("ARTHA_STATE_BACKUP_DIR")
    return Path(env) if env else Path.home() / ".artha-local" / "state-backups"


def _ensure_private_directory(path: Path) -> None:
    path = Path(path)
    if path.is_symlink():
        raise OSError("refusing linked private directory")
    if os.name == "nt":
        import backup
        from catchup_core.quarantine_fs_windows import (
            QuarantineFilesystemError, WindowsQuarantineDirectory, ensure_private_directory,
        )

        try:
            configured = os.environ.get("ARTHA_STATE_BACKUP_DIR")
            own_roots = (Path.home() / ".artha-local" / "state-backups",)
            configured_roots = (Path(configured),) if configured else ()
            owned = backup._directory_owned(
                path, own_roots=own_roots, configured_roots=configured_roots, checkout=ARTHA_DIR,
            )
            ensure_private_directory(path, repair_safe_inherited=owned, repair_authorized=owned)
            with WindowsQuarantineDirectory.open(path):
                pass
        except QuarantineFilesystemError as exc:
            raise OSError(f"private directory is unavailable or unsafe: {exc}") from exc
        return
    ensure_posix_private_directory(path)


def _ensure_private_backup_directory(path: Path) -> None:
    _ensure_private_directory(path)


class _HeldFolder:
    """A backup folder held from its ownership check until publication or rollback ends.

    Windows: the open handle stops the folder, and every parent, from being renamed or replaced.
    POSIX cannot lock a name: every step runs inside the held folder, and success requires that it still has its name.
    """

    def __init__(self, path: Path, fd: int | None = None):
        self.path, self.fd = path, fd

    def unchanged(self) -> bool:
        if self.fd is None:
            return True
        try:
            current = os.stat(self.path, follow_symlinks=False)
        except OSError:
            return False
        return os.path.samestat(os.fstat(self.fd), current)

    @contextmanager
    def entered(self):
        """Yield the path by which lasting steps must reach this folder.

        POSIX: the descriptor becomes the working directory, so a relative path cannot reach whatever takes
        over the folder's name. The working directory is process-wide; snapshot and drill are single-threaded.
        """
        if self.fd is None:
            yield self.path
            return
        previous = os.open(".", os.O_RDONLY)
        try:
            os.fchdir(self.fd)
            yield Path(".")
        finally:
            os.fchdir(previous)
            os.close(previous)


@contextmanager
def _held_folder(path: Path, *, name: Path | None = None):
    """Hold an existing folder without changing it; ``name`` is its configured path, if ``path`` is relative."""
    if path.is_symlink():
        raise OSError("refusing linked private directory")
    if os.name != "nt":
        fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            yield _HeldFolder(name or path, fd)
        finally:
            os.close(fd)
        return
    from catchup_core.quarantine_fs_windows import QuarantineFilesystemError, WindowsQuarantineDirectory

    try:
        handle = WindowsQuarantineDirectory.open(path, owner_private=False)
    except QuarantineFilesystemError as exc:
        raise OSError(f"private directory is unavailable or unsafe: {exc}") from exc
    with handle:
        yield _HeldFolder(name or path)


def _state_files(state_dir: Path, *, include_work: bool = True) -> list[Path]:
    """State Files at any depth: text-type, at most MAX_FILE_BYTES, outside excluded folders."""
    if not state_dir.is_dir():
        return []
    out: list[Path] = []

    def visit(directory: Path) -> None:
        with os.scandir(directory) as entries:
            for entry in entries:
                path = directory / entry.name
                if entry.is_dir(follow_symlinks=False):
                    if (entry.name in _EXCLUDE_DIRS or (entry.name == "work" and not include_work)
                            or getattr(path, "is_junction", lambda: False)()):
                        continue
                    visit(path)
                    continue
                if (path.name in _EXCLUDE_NAMES
                        or path.name.startswith(_EXCLUDE_PREFIXES)
                        or path.suffix not in _INCLUDE_SUFFIXES):
                    continue
                try:
                    if not entry.is_file(follow_symlinks=False):
                        continue
                    info = entry.stat(follow_symlinks=False)
                except OSError:
                    name = _rel(path, state_dir)
                    if not _unregistered_snapshot_members(state_dir, [name]):
                        raise
                    from backup import _warn_opaque_copy_failed

                    _warn_opaque_copy_failed(name)
                    continue
                if info.st_size <= MAX_FILE_BYTES:
                    out.append(path)

    visit(state_dir)
    return sorted(out)


def _work_members(names) -> set[str]:
    return {name for name in names if name.replace("\\", "/").split("/", 1)[0] == "work"}


def _snapshot_names(snap: Path) -> set[str] | None:
    try:
        return set(_manifest(snap)["files"])
    except (OSError, ValueError, KeyError, TypeError):
        return None  # damaged: no use as a comparison, and never rotated out


def _shrunk(
    snaps: list[Path], live: set[str], *, state_dir: Path, include_work: bool,
    omitted: frozenset[str] = frozenset(),
) -> tuple[Path, set[str], int, int] | None:
    """The snapshot to restore from, the missing files and both counts, when too many files are gone.

    Catch-up snapshots leave Work out, so Personal files are compared with the newest snapshot, and Work
    files, counted separately, with the newest snapshot that holds Work."""
    inventories = [(snap, _snapshot_names(snap) or set()) for snap in snaps]
    optional = omitted | _unregistered_snapshot_members(state_dir, live.union(*(names for _, names in inventories)))
    live = live - optional
    parts = [(lambda names: names - _work_members(names))] + ([_work_members] if include_work else [])
    for part in parts:
        for snap, names in reversed(inventories):
            required = part(names - optional)
            if required:
                have = part(live)
                if len(have) < len(required) * (1 - SHRINK_LIMIT):
                    return snap, required - live, len(have), len(required)
                break
    return None


def _same_snapshot(state_dir: Path, snap: Path, files: dict[str, Path], plan: list[dict], *, opaque=frozenset()) -> bool:
    manifest = _manifest(snap)
    if set(manifest.get("files", {})) != set(files):
        return False
    if _plan_without_os_managed_streams(manifest.get("plan", [])) != _plan_without_os_managed_streams(plan):
        return False
    for name, path in files.items():
        member = manifest["files"][name]
        plan_member = next((item for item in plan if item.get("restore_path") == name), None)
        try:
            if name in opaque:
                from backup import _check_opaque_source_resident

                _check_opaque_source_resident(path)
            if _source_revision(path, plan_member) != member.get("sha256"):
                return False
            streams = _source_streams(path)
        except OSError:
            if name in opaque:
                return False
            raise
        expected = {key: value.get("sha256") for key, value in _snapshot_streams(member).items()}
        if {key: hashlib.sha256(value).hexdigest() for key, value in streams.items()} != expected:
            return False
    return _verify_snapshot(snap, decrypt=False, required_plan=plan)[0] == 0


def _normalized_state_relative(value: str) -> str:
    return str(value).replace("\\", "/").strip("/").casefold()


def _is_held_work_member(value: str) -> bool:
    normalized = _normalized_state_relative(value)
    return (
        normalized in {"work", "state/work"}
        or normalized.startswith("work/")
        or normalized.startswith("state/work/")
    )


def _standalone_drill_files(state_dir: Path) -> list[Path]:
    """Return required drill members without descending into held Work."""
    if not state_dir.is_dir():
        return []
    out = []
    for current, dirs, names in os.walk(state_dir, topdown=True):
        current_path = Path(current)
        dirs[:] = sorted(
            name
            for name in dirs
            if name not in _EXCLUDE_DIRS
            and not _is_held_work_member(
                (current_path / name).relative_to(state_dir).as_posix(),
            )
        )
        for name in sorted(names):
            path = current_path / name
            if (
                name in _EXCLUDE_NAMES
                or name.startswith(_EXCLUDE_PREFIXES)
                or path.suffix not in _INCLUDE_SUFFIXES
            ):
                continue
            try:
                if path.is_file() and path.stat().st_size <= MAX_FILE_BYTES:
                    out.append(path)
            except OSError:
                continue
    return out


def _rel(p: Path, base: Path) -> str:
    return p.relative_to(base).as_posix()


def _sha256(p: Path) -> str:
    h = hashlib.sha256()
    with p.open("rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def _inventory_revision(entries: dict) -> str:
    payload = json.dumps(entries, ensure_ascii=True, sort_keys=True).encode("utf-8")
    return hashlib.sha256(payload).hexdigest()


def _source_revision(path: Path, plan_member: dict | None = None) -> str:
    if (
        (plan_member is not None and plan_member.get("class") == "local_db")
        or path.suffix.lower() in {".db", ".sqlite", ".sqlite3"}
    ):
        import backup

        return hashlib.sha256(backup._sqlite_online_snapshot(path)).hexdigest()
    return _sha256(path)


def _source_streams(path: Path) -> dict[str, bytes]:
    if os.name != "nt":
        return {}
    import backup

    return backup._read_named_streams(path)


def list_snapshots(
    root: Path | None = None, *, scope: str = DEFAULT_SCOPE,
) -> list[Path]:
    root = root or backup_root()
    if scope != COMBINED_SCOPE:
        root = root / scope
    if not root.is_dir():
        return []
    return sorted(p for p in root.iterdir()
                  if re.fullmatch(r"\d{8}T\d{6,12}Z", p.name)
                  and not p.is_symlink() and p.is_dir() and (p / "manifest.json").is_file())


def _manifest(snap: Path) -> dict:
    return json.loads((snap / "manifest.json").read_text(encoding="utf-8"))


def changes(period: str | None = None) -> tuple[int, str]:
    """Compare saved Personal inventory entries, without opening snapshot payloads."""
    if period is not None and not re.fullmatch(r"[1-9]\d{0,3}d", period):
        return 2, "Use a period such as 7d or 30d."

    def stamp(path: Path) -> datetime:
        return datetime.strptime(path.name.removesuffix("Z").ljust(21, "0"), "%Y%m%dT%H%M%S%f")

    def snapshot_manifest(folder: Path) -> dict:
        manifest = folder / "manifest.json"
        if manifest.is_symlink():
            raise ValueError
        result = _manifest(folder)
        if not isinstance(result["files"], dict):
            raise ValueError
        return result

    def effective_scope(folder: Path, manifest: dict) -> str:
        return manifest.get("scope", PERSONAL_SCOPE if folder.parent.name == PERSONAL_SCOPE else COMBINED_SCOPE)

    def personal_files(files: dict) -> dict:
        result = {}
        for name, row in files.items():
            path = PureWindowsPath(name)
            if "work" in {part.casefold() for part in path.parts}:
                continue
            if (not name or not name.isprintable() or path.drive or path.anchor or ".." in path.parts
                    or "\\" in name or not isinstance(row, dict)
                    or not re.fullmatch(r"[0-9a-f]{64}", str(row.get("sha256", "")))):
                raise ValueError
            result[name] = (row["sha256"], {
                key: meta.get("sha256") for key, meta in _snapshot_streams(row).items()
            })
        return result

    try:
        root = backup_root()
        snapshots = sorted((*list_snapshots(root), *list_snapshots(root, scope=PERSONAL_SCOPE)), key=stamp)
        newest, *old = reversed(snapshots)
        newest_manifest = snapshot_manifest(newest)
        scope = effective_scope(newest, newest_manifest)
        cutoff = stamp(newest) - timedelta(days=int(period[:-1])) if period else stamp(newest)
        baseline = next((manifest for path in old if stamp(path) <= cutoff and stamp(path) < stamp(newest)
                         and effective_scope(path, manifest := snapshot_manifest(path)) == scope), None)
        if baseline is None:
            return 1, "No State File backup snapshot of the same scope before the requested period."
        previous, current = personal_files(baseline["files"]), personal_files(newest_manifest["files"])
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        return 1, "State File backup comparison is unavailable."
    rows = [
        *(f"Changed: {name}" for name in sorted(previous.keys() & current.keys()) if previous[name] != current[name]),
        *(f"New: {name}" for name in sorted(current.keys() - previous.keys())),
        *(f"Missing: {name}" for name in sorted(previous.keys() - current.keys())),
    ]
    return 0, "\n".join(rows) if rows else "No Personal State File changes between the snapshots."


def _manifest_member(snap: Path, name: str) -> Path:
    candidate = Path(name)
    if (
        candidate.is_absolute()
        or bool(candidate.drive)
        or bool(PureWindowsPath(name).drive)
        or bool(candidate.anchor)
        or bool(candidate.root)
        or ".." in candidate.parts
        or "." in candidate.parts
    ):
        raise ValueError(f"unsafe snapshot member path: {name}")
    current = snap
    for part in candidate.parts:
        current = current / part
        info = current.lstat()
        attributes = getattr(info, "st_file_attributes", 0)
        if current.is_symlink() or attributes & getattr(
            stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400,
        ):
            raise ValueError(f"linked snapshot member: {name}")
    return current


def _snapshot_streams(metadata: dict) -> dict:
    import backup

    streams = metadata.get("streams", {})
    if not isinstance(streams, dict):
        raise ValueError("invalid snapshot streams")
    return {
        name: descriptor for name, descriptor in streams.items()
        if not backup._is_os_managed_stream(name)
    }


def _plan_without_os_managed_streams(plan: list[dict]) -> list[dict]:
    import backup

    return [
        {
            **item,
            "required_streams": [
                stream for stream in item["required_streams"]
                if not backup._is_os_managed_stream(stream["name"])
            ],
        } if isinstance(item, dict) and isinstance(item.get("required_streams"), list) else item
        for item in plan
    ]


def _snapshot_stream_payload(snap: Path, descriptor: dict) -> bytes:
    if (
        not isinstance(descriptor, dict)
        or not isinstance(descriptor.get("path"), str)
        or type(descriptor.get("size")) is not int
        or not isinstance(descriptor.get("sha256"), str)
        or not re.fullmatch(r"[0-9a-f]{64}", descriptor["sha256"])
    ):
        raise ValueError("invalid snapshot stream descriptor")
    payload = _manifest_member(snap, descriptor["path"]).read_bytes()
    if (
        len(payload) != descriptor["size"]
        or hashlib.sha256(payload).hexdigest() != descriptor["sha256"]
    ):
        raise ValueError("snapshot stream payload mismatch")
    return payload


def _age_hours(manifest: dict, now: datetime | None = None) -> float:
    created = datetime.fromisoformat(manifest["created"])
    return ((now or datetime.now(timezone.utc)) - created).total_seconds() / 3600


def _scope_files(
    state_dir: Path, *, scope: str, work_allowed: bool, include_work: bool = True,
) -> tuple[dict[str, Path], list[dict], str]:
    if scope == COMBINED_SCOPE:
        if not work_allowed:
            return {}, [], "🔴 STATE PROTECTION UNAVAILABLE: Work recovery is not authorized"
        files = _state_files(state_dir, include_work=include_work)
        return {_rel(path, state_dir): path for path in files}, [], ""
    if scope != PERSONAL_SCOPE:
        return {}, [], f"unknown protection scope: {scope}"

    import backup

    plan = []
    files = {}
    try:
        registry = backup.load_backup_registry(scope=scope)
        opaque = backup._unregistered_backup_paths(state_dir.absolute().parent, registry)
    except BaseException as exc:
        return {}, [], f"backup registry is unavailable: {type(exc).__name__}"
    state_root = Path(state_dir).resolve()
    for entry in registry:
        restore_path = str(entry.get("restore_path", ""))
        candidate = Path(entry.get("source_path", ""))
        if not restore_path or not candidate.parts:
            return {}, [], "invalid backup registry member"
        normalized_restore = os.path.normcase(restore_path).replace(
            "\\", "/",
        ).casefold()
        if (
            normalized_restore == "state/work"
            or normalized_restore.startswith("state/work/")
        ):
            return files, plan, (
                "🔴 WORK PROTECTION: caller-supplied Work member in Personal scope"
            )
        try:
            if restore_path in opaque:
                backup._check_opaque_source_resident(candidate)
            candidate = backup._validate_source_path(
                candidate,
                additional_roots=(Path(state_dir), ARTHA_DIR / "config"),
            )
            if not candidate.is_file():
                if restore_path not in opaque:
                    return files, plan, f"missing planned member: {restore_path}"
                raise FileNotFoundError(candidate)
        except OSError as exc:
            if restore_path in opaque:
                backup._warn_opaque_copy_failed(restore_path)
                continue
            return files, plan, f"source validation failed: {exc}"
        except ValueError as exc:
            return files, plan, f"source validation failed: {exc}"
        candidate_absolute = candidate.absolute()
        source = candidate.resolve()
        try:
            relative_source = source.relative_to(state_root)
        except ValueError:
            config_root = (ARTHA_DIR.resolve() / "config")
            local_root = Path(getattr(backup, "_config", {}).get(
                "ARTHA_LOCAL_DIR", backup._config["ARTHA_DIR"],
            )).resolve()
            try:
                config_relative = source.relative_to(config_root)
                expected = Path("config") / config_relative
            except ValueError:
                expected = None
            if expected is None and source.is_relative_to(local_root):
                expected = Path(".artha-local") / source.name
            if expected is None:
                try:
                    from action_queue import ActionQueue  # noqa: PLC0415

                    if source == Path(
                        ActionQueue._resolve_db_path(ARTHA_DIR),
                    ).resolve():
                        expected = Path(".artha-local") / source.name
                except (AttributeError, ImportError):
                    pass
            if expected is None:
                return {}, [], f"planned member escapes authorized roots: {restore_path}"
            if expected.as_posix() != restore_path:
                return {}, [], f"planned member identity mismatch: {restore_path}"
        else:
            expected = Path("state") / relative_source
            if restore_path != expected.as_posix():
                return {}, [], f"planned member identity mismatch: {restore_path}"
        if os.name == "nt":
            if str(candidate_absolute) != str(source):
                return {}, [], f"planned member case mismatch: {restore_path}"
        try:
            source_revision = _source_revision(
                source, {"class": str(entry.get("source_type", ""))},
            )
        except OSError:
            if restore_path not in opaque:
                raise
            backup._warn_opaque_copy_failed(restore_path)
            continue
        plan_entry = {
            "owner": "personal",
            "class": str(entry.get("source_type", "")),
            "revision": source_revision,
            "restore_path": restore_path,
            "backup_source": str(source),
            "required_streams": [],
        }
        if os.name == "nt":
            try:
                streams = backup._read_named_streams(source)
            except OSError:
                if restore_path not in opaque:
                    raise
                backup._warn_opaque_copy_failed(restore_path)
                continue
            plan_entry["required_streams"] = [
                {"name": name, "sha256": hashlib.sha256(streams[name]).hexdigest()}
                for name in sorted(streams)
            ]
        files[restore_path] = source
        plan.append(plan_entry)
    if not plan:
        return {}, [], "no Personal State Files planned - nothing to snapshot"
    return files, plan, ""


def _resolved_checkout() -> Path:
    return ARTHA_DIR.resolve()


def _claim_backup_root(root: Path, *, write: bool = True, shown: Path | None = None) -> tuple[bool, str]:
    """Check, and with ``write`` record, that this checkout owns the backup root."""
    marker = root / _OWNER_MARKER
    label = (shown or root) / _OWNER_MARKER
    owner = str(_resolved_checkout())
    payload = json.dumps({"schema_version": 1, "checkout": owner}, indent=2)
    invalid = f"🔴 STATE BACKUP ROOT OWNER INVALID: {label}"

    if marker.is_symlink():
        return False, invalid
    try:
        existing = marker.read_text(encoding="utf-8")
    except FileNotFoundError:
        existing = None
    except OSError as exc:
        return False, f"{invalid} ({exc})"
    # Empty or cut short is what an interrupted first claim leaves. It is ours to replace only while the folder
    # holds nothing else, so nothing in it can be another owner's.
    partial = existing is not None and existing != payload and payload.startswith(existing)
    debris, others = [], []
    if existing is None or partial or write:
        for item in root.iterdir():
            if re.fullmatch(re.escape(_OWNER_MARKER) + r"\.[0-9a-f]{32}\.tmp", item.name):
                debris.append(item)
            elif item.name not in {_OWNER_MARKER, ".snapshot.lock"}:
                others.append(item)
    if write:  # only a killed claim leaves these, and every claim is made under the lock
        for item in debris:
            item.unlink(missing_ok=True)
    if existing is None and others:
        return False, (
            "🔴 STATE BACKUP ROOT IS POPULATED WITHOUT AN OWNER MARKER; "
            "migration needs owner approval; rotated nothing"
        )
    if existing is None or (partial and not others):
        if not write:
            return True, ""
        staged = root / f"{_OWNER_MARKER}.{uuid4().hex}.tmp"
        try:
            fd = os.open(staged, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            with os.fdopen(fd, "wb") as stream:
                stream.write(payload.encode("utf-8"))
                stream.flush()
                os.fsync(stream.fileno())
            if partial:
                staged.replace(marker)
            else:
                publish_new_archive(staged, marker)  # never replaces an owner that appeared meanwhile
            return True, ""
        except FileExistsError:
            try:
                existing = marker.read_text(encoding="utf-8")
            except OSError:
                return False, invalid
        except BaseException:
            return False, f"🔴 STATE BACKUP ROOT OWNER MARKER FAILED: {label}"
        finally:
            staged.unlink(missing_ok=True)
    try:
        current = json.loads(existing)
        if current.get("schema_version") != 1:
            return False, invalid
        claimed = Path(current["checkout"]).resolve()
    except (UnicodeError, json.JSONDecodeError, KeyError, ValueError):
        return False, invalid
    if claimed != _resolved_checkout():
        return False, (
            "🔴 STATE BACKUP ROOT OWNED BY ANOTHER CHECKOUT: "
            f"{claimed} (current {owner}); rotated nothing"
        )
    return True, ""


def _long_path_refusal(state_dir: Path, scoped_root: Path, *, scope: str, include_work: bool) -> str:
    """Say why this backup root is too long for Windows, before the snapshot changes anything."""
    if os.name != "nt":
        return ""
    import ctypes

    enabled = ctypes.windll.ntdll.RtlAreLongPathsEnabled
    enabled.restype = ctypes.c_ubyte
    if enabled():
        return ""
    # Names only: hashing and stream reads belong to the snapshot itself, which also reports bad input.
    if scope == COMBINED_SCOPE:
        names = [_rel(path, state_dir) for path in _state_files(state_dir, include_work=include_work)]
    elif scope == PERSONAL_SCOPE:
        import backup

        try:
            names = [str(entry.get("restore_path", "")) for entry in backup.load_backup_registry(scope=scope)]
        except BaseException:
            return ""
    else:
        return ""
    if not names:
        return ""
    # Below <root>\.tmp-<stamp>\ go each State File, the manifest's staging file (48) and stream copies (56).
    longest = max(56, *(len(name) for name in names))
    root = os.path.abspath(scoped_root)
    excess = len(root) + len("\\.tmp-20261224T000000000000Z\\") + longest - 259
    if excess <= 0:
        return ""
    return (f"🔴 STATE BACKUP FOLDER PATH IS TOO LONG for Windows: {root} ({len(root)} characters) must be at most "
            f"{len(root) - excess} characters; choose a shorter ARTHA_STATE_BACKUP_DIR. Nothing was changed.")


def snapshot(
    state_dir: Path = STATE_DIR, *,
    force: bool = False,
    work_allowed: bool | None = None,
    scope: str = DEFAULT_SCOPE,
    include_work: bool = True,
    run_id: str | None = None,
    attempt: int | None = None,
    coverage_path: Path | None = None,
) -> tuple[int, str]:
    if work_allowed is None:
        work_allowed = run_id is None
    if run_id is None and scope == COMBINED_SCOPE and not work_allowed:
        return 1, "🔴 STATE PROTECTION UNAVAILABLE: Work recovery is not authorized"
    root = backup_root().absolute()
    state_dir = Path(state_dir).absolute()
    age = _age_binary()
    scoped_root = root if scope == COMBINED_SCOPE else root / scope
    if refused := _long_path_refusal(state_dir, scoped_root, scope=scope, include_work=include_work):
        return 3, refused
    if root.is_symlink() or not root.exists():
        _ensure_private_directory(root)
    with _held_folder(root) as owner, owner.entered() as here:
        ok, reason = _claim_backup_root(here, shown=root, write=False)
        if not ok:
            return 1, reason
        _ensure_private_directory(here)
        with session_lock(here / ".snapshot.lock"):
            ok, reason = _claim_backup_root(here, shown=root)
            if not ok:
                return 1, reason
            inside = here if scope == COMBINED_SCOPE else here / scope
            _ensure_private_directory(inside)
            with _held_folder(inside, name=scoped_root) as scoped, scoped.entered() as target:
                return _snapshot_locked(
                    state_dir, target, force=force,
                    work_allowed=work_allowed, scope=scope, include_work=include_work,
                    owner=owner, held=scoped, run_id=run_id, age=age,
                )


def _snapshot_locked(
    state_dir: Path, root: Path, *, force: bool,
    work_allowed: bool = True, scope: str = DEFAULT_SCOPE, include_work: bool = True,
    approved_inventory: dict | None = None,
    owner: _HeldFolder | None = None, held: _HeldFolder | None = None, run_id: str | None = None,
    age: str | None = None,
) -> tuple[int, str]:
    import backup

    held = held or _HeldFolder(root)

    def changed() -> tuple[int, str] | None:
        if all(folder is None or folder.unchanged() for folder in (owner, held)):
            return None
        return 1, "🔴 STATE BACKUP ROOT CHANGED while the snapshot was being taken; no snapshot is reported"

    def recheck() -> tuple[int, str] | None:
        if refused := changed():
            return refused
        if owner is not None:
            with owner.entered() as here:
                ok, reason = _claim_backup_root(here, shown=owner.path)
            if not ok:
                return 1, reason
        try:
            backup._recheck_ownership(run_id)
        except (OSError, RuntimeError, ValueError) as exc:
            return 1, str(exc)
        return None

    file_map, plan, error = _scope_files(
        state_dir, scope=scope, work_allowed=work_allowed, include_work=include_work,
    )
    if (
        error
        and not (
            approved_inventory is not None
            and scope == COMBINED_SCOPE
            and not work_allowed
        )
    ):
        return 3, error
    if approved_inventory is not None:
        if error:
            file_map = {}
            plan = []
            for relative in approved_inventory:
                path = Path(relative)
                if (
                    path.is_absolute()
                    or path.drive
                    or path.anchor
                    or path.root
                    or ".." in path.parts
                    or "." in path.parts
                    or _is_held_work_member(relative)
                ):
                    return 3, "REFUSED: approved inventory escapes the current scope"
                file_map[relative] = state_dir / path
        if any(relative not in file_map for relative in approved_inventory):
            return 3, "REFUSED: approved inventory is outside the current scope"
        file_map = {
            relative: file_map[relative] for relative in approved_inventory
        }
        plan = [
            item
            for item in plan
            if item.get("restore_path") in approved_inventory
        ]
    from catchup_core.vault import VaultError, has_state_registry_context, unregistered_ciphertexts
    from lib.state_targets import WORK_CAREER_STATE

    omitted = frozenset()
    career_name = WORK_CAREER_STATE.removeprefix("state/")
    if scope == COMBINED_SCOPE and (career := file_map.get(career_name)) is not None and career.stat().st_size == 0:
        del file_map[career_name]
        omitted = frozenset({career_name})
        print(f"Skipped empty {WORK_CAREER_STATE}.", file=sys.stderr)
    checkout = state_dir.absolute().parent
    try:
        opaque = _unregistered_snapshot_members(state_dir, file_map)
        unknown = opaque
        if state_dir.name == "state" and has_state_registry_context(checkout):
            observed = unregistered_ciphertexts(checkout)
            if include_work and scope == COMBINED_SCOPE:
                observed += unregistered_ciphertexts(checkout, work=True)
            unknown |= frozenset(path.relative_to(state_dir.absolute()).as_posix() for path in observed)
    except VaultError as exc:
        return 3, f"REFUSED: {exc}"
    if unknown:
        names = ", ".join(sorted(unknown))
        print(f"Opaque recovery copy only; unregistered encrypted State Files: {names}", file=sys.stderr)
        if held_out := unknown - opaque:
            print(f"Not in the recovery copy: {', '.join(sorted(held_out))}", file=sys.stderr)
    files = sorted(file_map.values(), key=lambda path: str(path))
    if not files:
        return 3, "no State Files found - nothing to snapshot (is state/ wiped?)"
    if approved_inventory is not None:
        observed = {
            relative: _source_revision(path)
            for relative, path in file_map.items()
        }
        if observed != approved_inventory:
            return 3, "REFUSED: State changed after managed admission"
    snaps = list_snapshots(root, scope=COMBINED_SCOPE)
    if snaps and not force:
        prev = _manifest(snaps[-1])
        if lost := _shrunk(snaps, set(file_map), state_dir=state_dir, include_work=include_work, omitted=omitted):
            return 3, (f"REFUSED: state has {lost[2]} files, snapshot {lost[0].name} has {lost[3]} "
                       f"(lost >{int(SHRINK_LIMIT * 100)}%). Investigate; use --force only if intended.")
        if (
            datetime.fromisoformat(prev["created"]).date() == datetime.now(timezone.utc).date()
            and _same_snapshot(state_dir, snaps[-1], file_map, plan, opaque=opaque)
        ):
            return changed() or (0, f"snapshot {snaps[-1].name}: {len(files)} files unchanged")
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S%fZ")
    tmp = root / f".tmp-{stamp}"
    _ensure_private_directory(tmp)
    entries = {}
    skipped = set()
    stream_root = ".streams"
    member_roots = {Path(name).parts[0].casefold() for name in file_map}
    while stream_root.casefold() in member_roots:
        stream_root += "_"
    try:
        for p in files:
            rel = _rel(Path(p), state_dir) if scope == COMBINED_SCOPE else next(
                item["restore_path"] for item in plan if file_map[item["restore_path"]] == p
            )
            dest = tmp / rel
            _ensure_private_directory(dest.parent)
            plan_member = next(
                (item for item in plan if item["restore_path"] == rel),
                None,
            )
            opaque_revision = None
            opaque_streams = {}
            if (
                (plan_member and plan_member["class"] == "local_db")
                or p.suffix.lower() in {".db", ".sqlite", ".sqlite3"}
            ):
                import backup

                image = backup._sqlite_online_snapshot(p)
                with dest.open("xb") as stream:
                    stream.write(image)
                    stream.flush()
                    os.fsync(stream.fileno())
            else:
                try:
                    if rel in opaque:
                        backup._check_opaque_source_resident(p)
                    shutil.copy2(p, dest)
                    if rel in opaque:
                        opaque_revision = _source_revision(p, plan_member)
                        opaque_streams = _source_streams(p)
                except OSError:
                    if rel not in opaque:
                        raise
                    dest.unlink(missing_ok=True)
                    skipped.add(rel)
                    backup._warn_opaque_copy_failed(rel)
                    continue
                os.chmod(dest, 0o600)
            digest = _sha256(dest)
            if rel == career_name and scope == COMBINED_SCOPE and dest.stat().st_size == 0:
                dest.unlink()
                skipped.add(rel)
                print(f"Skipped empty {WORK_CAREER_STATE}.", file=sys.stderr)
                continue
            if rel in opaque and (opaque_revision != digest or (plan_member and plan_member["revision"] != digest)):
                dest.unlink()
                skipped.add(rel)
                backup._warn_opaque_copy_failed(rel)
                continue
            if plan_member is not None:
                if digest != plan_member["revision"]:
                    raise OSError("State File snapshot changed during capture")
            elif rel not in opaque and _source_revision(p) != digest:
                raise OSError("State File snapshot checksum mismatch")
            entries[rel] = {"sha256": digest, "size": dest.stat().st_size}
            if os.name == "nt":
                stream_meta = {}
                streams = opaque_streams if rel in opaque else _source_streams(p)
                for name, content in sorted(streams.items()):
                    identity = hashlib.sha256(
                        f"{rel}\0{name}".encode("utf-8"),
                    ).digest()
                    stream_key = base64.urlsafe_b64encode(identity).decode("ascii").rstrip("=")
                    stream_path = tmp / stream_root / f"{stream_key}.bin"
                    _ensure_private_directory(stream_path.parent)
                    handle = stream_path.open("xb")
                    try:
                        with handle as stream:
                            stream.write(content)
                            stream.flush()
                            os.fsync(stream.fileno())
                    except BaseException:
                        stream_path.unlink(missing_ok=True)
                        raise
                    stream_meta[name] = {
                        "path": _rel(stream_path, tmp),
                        "sha256": hashlib.sha256(content).hexdigest(),
                        "size": len(content),
                    }
                if stream_meta or scope == PERSONAL_SCOPE:
                    entries[rel]["streams"] = stream_meta
        if not entries:
            shutil.rmtree(tmp)
            return 3, "no readable State Files found - nothing to snapshot"
        plan = [item for item in plan if item["restore_path"] not in skipped]
        body = {
            "created": datetime.now(timezone.utc).isoformat(timespec="seconds"),
            "inventory_revision": _inventory_revision(entries),
            "inventory_version": INVENTORY_VERSION,
            "snapshot_id": stamp,
            "scope": scope,
            "files": entries,
        }
        if plan:
            body["plan"] = plan
        # Written in place: the whole staging folder is published by one rename.
        with (tmp / "manifest.json").open("x", encoding="utf-8", newline="") as stream:
            stream.write(json.dumps(body, indent=1))
            stream.flush()
            os.fsync(stream.fileno())
        final = root / stamp
        if refused := recheck():
            shutil.rmtree(tmp)
            return refused
        for attempt in range(3):
            try:
                tmp.rename(final)
                break
            except PermissionError:
                if os.name != "nt" or attempt == 2:
                    raise
                time.sleep(0.05)
    except Exception:
        shutil.rmtree(tmp, ignore_errors=True)
        if refused := changed():
            return refused
        raise
    try:
        rejected = None if changed() else _verify_snapshot(
            final, decrypt=bool(snaps), required_plan=plan, age=age, opaque=opaque)[0] != 0
    except Exception:
        shutil.rmtree(final, ignore_errors=True)
        if not (refused := changed()):
            raise
        return refused
    if refused := changed():
        shutil.rmtree(final)
        return refused
    if rejected:
        shutil.rmtree(final)
        return 1, f"snapshot {final.name} failed recoverability verification; no rotation"
    if refused := recheck():
        if changed():
            shutil.rmtree(final)
        return refused
    # Snapshots with and without Work rotate separately, so daily Catch-ups never push out the last Work copy.
    has_work = bool(_work_members(entries))
    same_kind = [snap for snap in snaps if (names := _snapshot_names(snap)) is not None
                 and bool(_work_members(names)) == has_work]
    for old in sorted([*same_kind, final])[:-KEEP_SNAPSHOTS]:
        if old >= final:
            break
        try:
            shutil.rmtree(old)
        except OSError as exc:
            print(f"State File snapshot rotation incomplete: {exc}", file=sys.stderr)
            break
    return changed() or (0, f"snapshot {final.name}: {len(entries)} files -> {held.path}")


def _age_binary() -> str | None:
    """The absolute path of ``age``, found while relative settings still mean what the caller meant."""
    try:
        import foundation

        found = shutil.which(foundation.get_age_bin())
    except BaseException:  # verification reports a missing key or program itself
        return None
    return os.path.abspath(found) if found else None


def _decrypt_ok(path: Path, age: str | None = None) -> tuple[bool, str]:
    sys.path.insert(0, str(ARTHA_DIR / "scripts"))
    try:
        import foundation as f
        key, age = f.get_private_key(), age or f.get_age_bin()
    except BaseException as exc:  # SystemExit from a missing key must not kill the caller
        return False, f"key unavailable ({type(exc).__name__})"
    r = subprocess.run([age, "--decrypt", "--identity", "-", str(path)],
                       input=(key.rstrip() + "\n").encode(),
                       capture_output=True, timeout=DECRYPT_TIMEOUT_SECONDS)
    if r.returncode != 0:
        return False, "decrypt failed"
    # Only domain Markdown carries YAML frontmatter; the audit log and YAML stores do not.
    needs_frontmatter = path.name.endswith(".md.age") and not path.name.startswith("audit.")
    if needs_frontmatter and not r.stdout.startswith(b"---"):
        return False, "no frontmatter"
    return True, "ok"


def _verify_snapshot(
    snap: Path, *, decrypt: bool, required_plan: list[dict] | None = None, age: str | None = None,
    opaque: frozenset[str] = frozenset(),
) -> tuple[int, str]:
    man, bad = _manifest(snap), []
    plan = man.get("plan") or []
    if required_plan is not None and _plan_without_os_managed_streams(plan) != _plan_without_os_managed_streams(required_plan):
        bad.append("pinned plan mismatch")
    for name, meta in man["files"].items():
        plan_member = next(
            (item for item in plan
             if isinstance(item, dict) and item.get("restore_path") == name),
            None,
        )
        if plan_member is not None and meta["sha256"] != plan_member["revision"]:
            bad.append(f"{name}: pinned revision mismatch")
        try:
            p = _manifest_member(snap, name)
        except (OSError, ValueError):
            bad.append(f"{name}: unsafe or missing")
            continue
        if not p.is_file() or _sha256(p) != meta["sha256"]:
            bad.append(f"{name}: hash mismatch or missing")
        elif decrypt and name.endswith(".age") and name not in opaque:
            ok, why = _decrypt_ok(p, age)
            if not ok:
                bad.append(f"{name}: {why}")
        try:
            streams = _snapshot_streams(meta)
        except ValueError:
            bad.append(f"{name}: invalid streams")
            continue
        for stream_name, descriptor in streams.items():
            try:
                _snapshot_stream_payload(snap, descriptor)
            except (OSError, ValueError):
                bad.append(f"{name}:{stream_name}: invalid stream payload")
        if plan_member is not None:
            expected_streams = {
                item["name"]: item["sha256"]
                for item in _plan_without_os_managed_streams([plan_member])[0]["required_streams"]
            }
            actual_streams = {
                stream_name: descriptor.get("sha256")
                for stream_name, descriptor in streams.items()
                if isinstance(descriptor, dict)
            }
            if actual_streams != expected_streams:
                bad.append(f"{name}: pinned stream set mismatch")
    if bad:
        return 1, f"VERIFY FAILED for {snap.name}: " + "; ".join(bad[:5])
    return 0, f"verified {snap.name}: {len(man['files'])} files"


def verify(*, decrypt: bool = True, scope: str = DEFAULT_SCOPE) -> tuple[int, str]:
    snaps = list_snapshots(scope=scope)
    if not snaps:
        return 1, "NO SNAPSHOT to verify"
    snap = snaps[-1]
    from catchup_core.vault import VaultError

    try:
        unknown = _unregistered_snapshot_members(STATE_DIR, _manifest(snap)["files"])
    except VaultError as exc:
        return 1, f"REFUSED: {exc}"
    code, msg = _verify_snapshot(snap, decrypt=decrypt, opaque=unknown)
    if code == 0:
        msg += " (hashes + decrypt)" if decrypt else " (hashes)"
    if unknown:
        msg += f"; opaque bytes only: {', '.join(sorted(unknown))}"
    return code, msg


def _unregistered_snapshot_members(state_dir: Path, members) -> frozenset[str]:
    from catchup_core.vault import has_state_registry_context, registered_ciphertexts

    root = state_dir.absolute().parent
    if not has_state_registry_context(root):
        return frozenset()

    registered = {path.relative_to(root).as_posix() for path in registered_ciphertexts(root)}
    return frozenset(name for name in members if Path(name).suffix.casefold() == ".age"
                     and (name if name.startswith("state/") else f"state/{name}") not in registered)


def restore(
    dest: Path, *,
    snapshot_name: str | None = None,
    scope: str = DEFAULT_SCOPE,
    approved_members: set[str] | None = None,
    work_allowed: bool = False,
    _state_dir: Path | None = None,
) -> tuple[int, str]:
    """Copy a snapshot (default: newest) into an EMPTY destination folder, verifying every hash."""
    snaps = list_snapshots(scope=scope)
    snap = next((s for s in snaps if s.name == snapshot_name), None) if snapshot_name else (snaps[-1] if snaps else None)
    if snap is None:
        return 1, "NO SNAPSHOT to restore"
    dest = Path(dest)
    if dest.exists() and any(dest.iterdir()):
        return 1, f"REFUSED: {dest} is not empty; restore never overwrites existing files"
    man, bad = _manifest(snap), []
    plan = man.get("plan") or []
    members = set(man["files"]) if approved_members is None else approved_members
    if not members <= set(man["files"]):
        return 1, "RESTORE FAILED approved inventory is not present in snapshot"
    from catchup_core.vault import VaultError

    try:
        unknown = _unregistered_snapshot_members(_state_dir or STATE_DIR, members)
    except VaultError as exc:
        return 1, f"REFUSED: {exc}"
    members = members - unknown
    held_members = {name for name in members if _is_held_work_member(name)}
    if held_members and not (
        scope == COMBINED_SCOPE
        and work_allowed
        and approved_members is not None
    ):
        return 1, "REFUSED: Work recovery is not explicitly authorized"
    _ensure_private_directory(dest)
    skipped = []
    for name in sorted(members):
        meta = man["files"][name]
        plan_member = next(
            (item for item in plan
             if isinstance(item, dict) and item.get("restore_path") == name),
            None,
        )
        try:
            source = _manifest_member(snap, name)
        except (OSError, ValueError):
            return 1, f"REFUSED: snapshot contains unsafe member path: {name}"
        target = dest / name
        destination_root = dest.resolve()
        if not target.resolve().is_relative_to(destination_root):
            return 1, f"REFUSED: restore destination escapes its root: {name}"
        _ensure_private_directory(target.parent)
        if not target.resolve().is_relative_to(dest.resolve()):
            return 1, f"REFUSED: restore destination escapes its root: {name}"
        shutil.copy2(source, target)
        os.chmod(target, 0o600)
        if _sha256(target) != meta["sha256"]:
            bad.append(name)
        elif plan_member and meta["sha256"] != plan_member["revision"]:
            bad.append(f"{name}: pinned revision")
        try:
            streams = _snapshot_streams(meta)
        except ValueError:
            bad.append(f"{name}: invalid streams")
            continue
        for stream_name, descriptor in streams.items():
            try:
                content = _snapshot_stream_payload(snap, descriptor)
            except (OSError, ValueError):
                bad.append(f"{name}:{stream_name}")
                continue
            if plan_member:
                expected_streams = {
                    item["name"]: item["sha256"]
                    for item in _plan_without_os_managed_streams([plan_member])[0]["required_streams"]
                }
                if expected_streams.get(stream_name) != descriptor["sha256"]:
                    bad.append(f"{name}:{stream_name}: pinned stream")
                    continue
            if os.name == "nt":
                import backup

                backup._write_named_stream(
                    target, stream_name, content,
                )
        if os.name == "nt":
            import backup

            actual_streams = backup._read_named_streams(target)
            expected_streams = ({
                item["name"]: item["sha256"]
                for item in _plan_without_os_managed_streams([plan_member])[0]["required_streams"]
            } if plan_member else {
                stream_name: descriptor["sha256"] for stream_name, descriptor in streams.items()
                if isinstance(descriptor, dict) and "sha256" in descriptor
            })
            actual_hashes = {
                stream_name: hashlib.sha256(content).hexdigest()
                for stream_name, content in actual_streams.items()
                if not backup._is_os_managed_stream(stream_name)
            }
            if actual_hashes != expected_streams:
                bad.append(f"{name}: restored stream set mismatch")
        if not target.stat().st_size and (scope == COMBINED_SCOPE or name.startswith("state/")):
            relative = name if scope == COMBINED_SCOPE else name.removeprefix("state/")
            live = (_state_dir or STATE_DIR) / relative
            if live.is_file() and live.stat().st_size:
                target.unlink()
                skipped.append(name)
    if bad:
        return 1, f"RESTORE FAILED hash check for: {', '.join(bad[:5])}"
    warning = f"; skipped unregistered encrypted State Files: {', '.join(sorted(unknown))}" if unknown else ""
    if skipped:
        return 1, f"Restore incomplete: {', '.join(skipped)}{warning}"
    return 0, f"restored {len(members)} files from {snap.name} to {dest}{warning}"


def drill(
    state_dir: Path = STATE_DIR, *,
    decrypt: bool = True,
    work_allowed: bool | None = None,
    scope: str = DEFAULT_SCOPE,
    include_work: bool = True,
    run_id: str | None = None,
    attempt: int | None = None,
    coverage_path: Path | None = None,
) -> tuple[int, str]:
    """Restore the newest snapshot into a scratch folder, verify it, and compare it with live state."""
    if work_allowed is None:
        work_allowed = run_id is None
    if run_id is None and scope == COMBINED_SCOPE and not work_allowed:
        return 1, "🔴 RESTORE DRILL FAILED: Work recovery is not authorized"
    snaps = list_snapshots(scope=scope)
    if not snaps:
        return 1, "🔴 RESTORE DRILL FAILED: NO SNAPSHOT to restore"
    root = backup_root().absolute()
    if root.is_symlink() or not root.exists():
        _ensure_private_directory(root)
    with _held_folder(root) as held, held.entered() as here:
        ok, reason = _claim_backup_root(here, shown=root, write=False)
        if not ok:
            return 1, f"🔴 RESTORE DRILL FAILED: {reason}"
        _ensure_private_directory(here)
    scratch_root = root / ".drill"
    if not _off_sync(scratch_root):
        return 1, "🔴 RESTORE DRILL FAILED: scratch root is sync-backed"
    _ensure_private_directory(scratch_root)
    scratch = scratch_root / uuid4().hex[:16]
    _ensure_private_directory(scratch)
    restored = scratch / "r"
    result: tuple[int, str]
    def cleanup() -> tuple[int, str] | None:
        try:
            if scratch.exists():
                shutil.rmtree(scratch)
        except OSError as exc:
            return 1, f"🔴 RESTORE DRILL FAILED: scratch cleanup failed: {exc}"
        return None
    try:
        snap = snaps[-1]
        if snap is None:
            return cleanup() or (1, "🔴 RESTORE DRILL FAILED: receipted snapshot is unavailable")
        manifest = _manifest(snap)
        manifest_files = manifest.get("files")
        if not isinstance(manifest_files, dict):
            return cleanup() or (1, "🔴 RESTORE DRILL FAILED: snapshot inventory is invalid")
        approved_members = {
            relative for relative in manifest_files
            if not (scope == COMBINED_SCOPE and _is_held_work_member(relative))
            and relative.rsplit("/", 1)[-1] != ".handoff.json"
        }
        opaque = _unregistered_snapshot_members(state_dir, approved_members)
        code, msg = restore(
            restored,
            snapshot_name=snap.name,
            scope=scope,
            approved_members=approved_members - opaque,
            work_allowed=work_allowed,
            _state_dir=state_dir,
        )
        if code:
            result = (1, "🔴 RESTORE DRILL FAILED: " + msg)
        else:
            files = [
                restored / relative
                for relative in sorted(approved_members)
                if (restored / relative).is_file()
            ]
            bad = []
            if decrypt:
                for p in files:
                    if p.name.endswith(".age") and _rel(p, restored) not in opaque:
                        ok, why = _decrypt_ok(p)
                        if not ok:
                            bad.append(f"{_rel(p, restored)}: {why}")
            live, plan, plan_error = _scope_files(
                state_dir, scope=scope, work_allowed=work_allowed, include_work=include_work,
            )
            if plan_error:
                raise ValueError(plan_error)
            if scope == COMBINED_SCOPE:
                live = {relative: path for relative, path in live.items()
                        if not _is_held_work_member(relative)}
            live = {name: path for name, path in live.items()
                    if name.rsplit("/", 1)[-1] != ".handoff.json"}
            restored_by_name = {_rel(p, restored): p for p in files}
            ignored = opaque | _unregistered_snapshot_members(state_dir, live)
            live = {name: path for name, path in live.items() if name not in ignored}
            expected = approved_members - ignored
            old_plan = [item for item in manifest.get("plan", []) if item.get("restore_path") not in ignored]
            plan = [item for item in plan if item["restore_path"] not in ignored]
            if _plan_without_os_managed_streams(old_plan) != _plan_without_os_managed_streams(plan):
                bad.append("live pinned plan no longer matches snapshot")
            expected_cursor_paths = sorted(
                expected_cursor_paths_from_inventory(
                    [*live.items(), *((
                        item["restore_path"], Path(item["backup_source"])
                    ) for item in plan)],
                )
            )
            recovery = _recovery_report(
                restored,
                state_dir,
                expected_cursor_paths=expected_cursor_paths,
            )
            if recovery["gap"]:
                bad.append(f"recovery gap: {recovery['reason']}")
            reconstructable_progress_missing = recovery.get(
                "reconstructable_progress_missing", [],
            )
            for item in plan:
                restored_path = restored / item["restore_path"]
                expected_streams = {
                    stream["name"]: stream["sha256"]
                    for stream in _plan_without_os_managed_streams([item])[0]["required_streams"]
                }
                if os.name == "nt":
                    import backup

                    actual = backup._read_named_streams(restored_path)
                    actual_hashes = {
                        name: hashlib.sha256(content).hexdigest()
                        for name, content in actual.items()
                        if not backup._is_os_managed_stream(name)
                    }
                    if actual_hashes != expected_streams:
                        bad.append(
                            f"{item['restore_path']}: restored stream set mismatch",
                        )
            if not plan and os.name == "nt":
                import backup

                for name in sorted(expected & set(live) & set(restored_by_name)):
                    expected_streams = {
                        stream_name: descriptor["sha256"]
                        for stream_name, descriptor in _snapshot_streams(manifest_files[name]).items()
                    }
                    for path in (restored_by_name[name], live[name]):
                        actual = backup._read_named_streams(path)
                        hashes = {
                            stream_name: hashlib.sha256(content).hexdigest()
                            for stream_name, content in actual.items()
                            if not backup._is_os_managed_stream(stream_name)
                        }
                        if hashes != expected_streams:
                            bad.append(f"{name}: restored stream set mismatch")
                            break
            if plan:
                changed = sorted(
                    item["restore_path"]
                    for item in plan
                    if item["restore_path"] in restored_by_name
                    and _sha256(restored_by_name[item["restore_path"]])
                    != item["revision"]
                )
            else:
                changed = sorted(
                    name
                    for name in expected & set(live) & set(restored_by_name)
                    if _sha256(restored_by_name[name]) != _sha256(live[name])
                )
            gone = sorted(expected - set(live))
            extra = sorted(set(live) - expected)
            if bad or changed or gone or extra:
                counts = (
                    f"{len(changed)} changed required, {len(gone)} missing "
                    f"required and {len(extra)} unprotected live members"
                )
                defects = [
                    *bad,
                    *(f"{name}: changed since snapshot" for name in changed),
                    *(f"{name}: absent from live state" for name in gone),
                    *(f"{name}: unprotected live member" for name in extra),
                ]
                result = (
                    1,
                    f"🔴 RESTORE DRILL FAILED: {counts}"
                    + (f"; examples: {', '.join(defects[:5])}" if defects else ""),
                )
            else:
                result = (
                    0,
                    f"restore drill OK: {len(files)} files restored and verified"
                    f"{' (decrypted)' if decrypt else ''}; 0 changed and 0 absent"
                    f"; reconstructable_progress_missing={reconstructable_progress_missing}",
                )
                if ignored:
                    result = (0, result[1] + f"; opaque bytes only: {', '.join(sorted(ignored))}")
    except (OSError, ValueError, RuntimeError, KeyError, subprocess.SubprocessError) as exc:
        result = (1, f"🔴 RESTORE DRILL FAILED: {type(exc).__name__}: {exc}")
    finally:
        cleanup_error = cleanup()
        if cleanup_error:
            result = cleanup_error
    return result


def expected_cursor_paths_from_inventory(
    inventory: list[tuple[str, Path | str]] | dict[str, Path | str],
) -> set[str]:
    """Derive required cursors from the live source plan, never snapshot membership."""
    items = inventory.items() if isinstance(inventory, dict) else inventory
    return {
        str(relative).replace("\\", "/")
        for relative, _source in items
        if (
            str(relative).replace("\\", "/").casefold().endswith("cursor.json")
            or str(relative).replace("\\", "/").casefold().endswith(
                "connector_coverage.json",
            )
        )
    }


def expected_cursor_paths(
    inventory: (
        list[tuple[str, Path | str]] | dict[str, Path | str]
    ) = (),
) -> list[str]:
    return sorted(expected_cursor_paths_from_inventory(inventory))


def recovery_bounds(
    restored: Path,
    live: Path,
    *,
    expected_cursor_paths: list[str] | tuple[str, ...] = (),
) -> dict[str, Any]:
    """Report recovered cursor bounds without claiming a complete interval."""
    files = sorted(
        path for path in Path(restored).rglob("*.json") if path.is_file()
    )
    restored_names = {
        path.relative_to(restored).as_posix() for path in files
    }
    static_missing = sorted(
        path for path in STATIC_RECOVERY_CURSOR_PATHS
        if path not in restored_names
    )
    protected_expected = [
        expected for expected in expected_cursor_paths
        if expected not in STATIC_RECOVERY_CURSOR_PATHS
    ]
    for expected in protected_expected:
        if expected not in restored_names:
            return {
                "files": len(files),
                "gap": True,
                "reason": f"missing restored cursor: {expected}",
                "reconstructable_progress_missing": static_missing,
            }
    for path in files:
        try:
            restored_data = json.loads(path.read_text(encoding="utf-8"))
            relative = path.relative_to(restored)
            live_path = Path(live) / relative
        except (OSError, UnicodeError, json.JSONDecodeError, ValueError):
            continue
        if "next" not in restored_data:
            continue
        if not live_path.is_file():
            return {
                "files": len(files),
                "gap": True,
                "reason": f"missing live cursor: {relative.as_posix()}",
                "reconstructable_progress_missing": static_missing,
            }
        try:
            live_data = json.loads(live_path.read_text(encoding="utf-8"))
        except (OSError, UnicodeError, json.JSONDecodeError):
            return {
                "files": len(files),
                "gap": True,
                "reason": f"unreadable live cursor: {relative.as_posix()}",
                "reconstructable_progress_missing": static_missing,
            }
        live_next = live_data.get("next")
        restored_next = restored_data.get("next")
        if not isinstance(live_next, int) or not isinstance(restored_next, int):
            return {
                "files": len(files),
                "gap": True,
                "reason": f"invalid cursor bounds: {relative.as_posix()}",
                "reconstructable_progress_missing": static_missing,
            }
        if live_next > restored_next:
            return {
                "files": len(files),
                "gap": True,
                "reason": (
                    f"live cursor ahead of restored State: "
                    f"{live_next}>{restored_next}"
                ),
                "reconstructable_progress_missing": static_missing,
            }
    return {
        "files": len(files),
        "gap": False,
        "reason": "bounded",
        "reconstructable_progress_missing": static_missing,
    }


def _recovery_report(
    restored: Path,
    live: Path,
    *,
    expected_cursor_paths: list[str] | tuple[str, ...] = (),
) -> dict[str, Any]:
    """Caller-facing recovery result used by the restore drill."""
    return recovery_bounds(
        restored,
        live,
        expected_cursor_paths=expected_cursor_paths,
    )


def mirror_gfs(
    dest: Path | None = None,
    *,
    run_id: str | None = None,
    attempt: int | None = None,
    coverage_path: Path | None = None,
    state_dir: Path = STATE_DIR,
    scope: str = DEFAULT_SCOPE,
    work_allowed: bool = False,
) -> tuple[int, str]:
    """Mirror GFS archives off-repo and rotate each tier after a verified copy."""
    from catchup_core.session_lock import SessionBusy, publication_fence

    if run_id is None:
        import checkpoint
        try:
            current = checkpoint.current_run()
        except checkpoint.PipelineCheckpointUnavailable:
            import handoff
            if handoff.active_pending() is not None:
                return 3, "REFUSED: a Catch-up is open but its progress is unreadable; run brief first"
            current = None
        if current is not None:
            run_id = current["run_id"]
    src = ARTHA_DIR / "backups"
    dest = Path(dest or (backup_root().parent / "gfs-mirror"))
    if dest.is_symlink():
        return 3, "REFUSED: managed mirror destination is linked"
    dest = dest.resolve()
    if not src.is_dir():
        return 1, "🔴 no backups/ catalog to mirror"
    try:
        import backup

        from contextlib import ExitStack
        with ExitStack() as locks:
            try:
                locks.enter_context(backup.source_publication_lock(root=src, timeout=0.5))
            except OSError:
                from catchup_core.session_lock import publication_fence_busy

                if publication_fence_busy(dest):
                    return 3, "REFUSED: another mirror owns this destination"
                locks.enter_context(backup.source_publication_lock(root=src))
            locks.enter_context(publication_fence(dest))
            catalog_snapshot = _mirror_catalog_snapshot(src)
            if catalog_snapshot[1] is None:
                return 1, "🔴 mirror catalog could not be read"
            try:
                backup.reconcile_revisions(root=src, catalog=catalog_snapshot[1])
            except (OSError, RuntimeError, TypeError, ValueError, json.JSONDecodeError) as exc:
                return 1, f"🔴 revision recovery failed: {exc}"
            _ensure_private_directory(dest)
            code, message = _mirror_locked(src, dest, catalog_snapshot=catalog_snapshot,
                                            allow_unlisted=False, run_id=run_id)
    except SessionBusy:
        return 3, "REFUSED: another mirror owns this destination"
    except OSError as exc:
        return 1, f"🔴 mirror publication failed: {exc}"
    return code, message


def _mirror_catalog_snapshot(src: Path) -> tuple[str | None, dict | None]:
    catalog_path = src / "manifest.json"
    if not catalog_path.is_file() or catalog_path.is_symlink():
        return None, {}
    try:
        text = catalog_path.read_text(encoding="utf-8")
        catalog = json.loads(text)
    except (OSError, UnicodeError, json.JSONDecodeError):
        return None, None
    if not isinstance(catalog, dict) or not isinstance(catalog.get("snapshots"), dict):
        return None, None
    return text, catalog


def _mirror_locked(src: Path, dest: Path, *,
                   catalog_snapshot: tuple[str | None, dict | None] | None = None,
                   allow_unlisted: bool = False, run_id: str | None = None) -> tuple[int, str]:
    import backup

    with backup.source_publication_lock(root=src):
        snapshot = catalog_snapshot if catalog_snapshot is not None else _mirror_catalog_snapshot(src)
        if snapshot[1] is None:
            return 1, "🔴 mirror catalog could not be read"
        return _mirror_locked_generation(src, dest, snapshot, allow_unlisted, run_id=run_id)


def _mirror_locked_generation(src: Path, dest: Path,
                              catalog_snapshot: tuple[str | None, dict | None],
                              allow_unlisted: bool, *, run_id: str | None = None) -> tuple[int, str]:
    import backup

    def recheck() -> tuple[int, str] | None:
        try:
            backup._recheck_ownership(run_id)
        except (OSError, RuntimeError, ValueError) as exc:
            return 1, str(exc)
        return None

    catalog_path = src / "manifest.json"
    catalog_text, catalog = catalog_snapshot
    if catalog is None:
        return 1, "🔴 mirror catalog could not be read"
    copied = revised = 0
    if refused := recheck():
        return refused
    for tier, limit in GFS_RETENTION.items():
        source_tier, mirror_tier = src / tier, dest / tier
        if source_tier.is_symlink() or mirror_tier.is_symlink():
            return 1, f"🔴 mirror refuses symlinked backup tier: {tier}"
        for p in dated_archives(source_tier)[-limit:]:
            if p.is_symlink():
                continue
            target = mirror_tier / p.name
            _ensure_private_directory(target.parent)
            digest = _sha256(p)
            entry = catalog.get("snapshots", {}).get(f"{tier}/{p.name}")
            replacing = False
            old_digest = None
            if os.path.lexists(target):
                if target.is_symlink():
                    return 1, f"🔴 mirror refuses symlinked archive: {target.name}"
                old_digest = _sha256(target)
                if old_digest == digest:
                    continue
                replacing = True
            if not isinstance(entry, dict) or entry.get("sha256") != digest:
                if allow_unlisted and catalog_text is None and not replacing:
                    entry = {}
                else:
                    label = ("revised source unverified" if replacing else "mirror catalog unavailable")
                    if replacing and not allow_unlisted:
                        label += " (mirror source unverified)"
                    return 1, f"🔴 {label}: {tier}/{p.name}"
            if replacing and entry:
                if not backup._archive_integrity(p, entry):
                    label = "revised source unverified" if allow_unlisted else "revised source unverified (mirror source unverified)"
                    return 1, f"🔴 {label}: {tier}/{p.name}"
            elif entry.get("file_count") and not backup._archive_integrity(p, entry):
                return 1, f"🔴 mirror source unverified: {tier}/{p.name}"
            staged = target.with_suffix(f".{uuid4().hex}.tmp")
            try:
                shutil.copy2(p, staged)
                if _sha256(staged) != digest:
                    return 1, "🔴 mirror archive checksum mismatch"
                if refused := recheck():
                    return refused
                if replacing:
                    if _sha256(p) != digest:
                        return 1, "🔴 mirror source changed during copy"
                    if not os.path.lexists(target):
                        return 1, "🔴 mirror destination changed during copy"
                    current_digest = _sha256(target)
                    if current_digest == digest:
                        continue
                    if current_digest != old_digest:
                        return 1, "🔴 mirror destination changed during copy"
                    backup._revision_replace(staged, target)
                else:
                    publish_new_archive(staged, target)
            finally:
                staged.unlink(missing_ok=True)
            if refused := recheck():
                return refused
            overflow = max(0, len(dated_archives(mirror_tier)) - limit)
            if overflow:
                recoverable = _mirror_recoverable(target, entry)
                if not recoverable:
                    return 1, "🔴 mirror replacement is not recoverable; prior copies retained"
            for old in dated_archives(mirror_tier)[:-limit]:
                if old.stem >= target.stem or old.is_symlink():
                    break
                try:
                    old.unlink()
                except OSError as exc:
                    print(f"GFS mirror rotation incomplete for {tier}: {exc}", file=sys.stderr)
                    break
            if replacing:
                revised += 1
            else:
                copied += 1
    if catalog_text is not None:
        if not write_atomic(dest / catalog_path.name, catalog_text).success:
            return 1, "🔴 mirror catalog could not be written"
    return 0, f"gfs mirror: {copied} new, {revised} revised files copied to {dest}"


def _mirror_recoverable(staged: Path, catalog: dict) -> bool:
    import backup

    return backup._archive_recoverable(staged, catalog)


def _sync_roots() -> tuple[Path, ...]:
    roots = []
    for variable in ("OneDrive", "OneDriveConsumer", "OneDriveCommercial"):
        value = os.environ.get(variable)
        if value:
            roots.append(Path(value).resolve())
    roots.append((Path.home() / "OneDrive").resolve())
    return tuple(dict.fromkeys(roots))


def _off_sync(path: Path) -> bool:
    candidate = Path(path).resolve()
    for root in _sync_roots():
        try:
            candidate.relative_to(root)
        except ValueError:
            continue
        return False
    return True


def check(state_dir: Path = STATE_DIR, *, max_age_hours: float = DEFAULT_MAX_AGE_HOURS,
          snapshot_if_stale: bool = False, work_allowed: bool = True,
          scope: str = DEFAULT_SCOPE) -> tuple[int, str]:
    snaps = list_snapshots(scope=scope)
    if not snaps:
        if snapshot_if_stale and work_allowed:
            live, _plan, plan_error = _scope_files(
                state_dir, scope=scope, work_allowed=work_allowed,
            )
            if not plan_error and live:
                code, msg = snapshot(
                    state_dir, work_allowed=work_allowed, scope=scope,
                )
                return code, (
                    ("first snapshot taken: " + msg)
                    if code == 0 else ("NO BACKUP and snapshot failed: " + msg)
                )
        return 1, "🔴 NO STATE BACKUP EXISTS - run: python3 scripts/state_guard.py snapshot"
    if scope == COMBINED_SCOPE and not work_allowed:
        return 1, "🔴 STATE PROTECTION UNAVAILABLE: Work recovery is not authorized"
    live, _plan, plan_error = _scope_files(
        state_dir, scope=scope, work_allowed=work_allowed,
    )
    man = _manifest(snaps[-1])
    if plan_error:
        missing = sorted(set(man["files"]) - set(live))
        if missing:
            return 1, (
                f"🔴 STATE SHRANK: missing required members from snapshot "
                f"{snaps[-1].name}; missing e.g. {', '.join(missing[:6])}. "
                f"Do NOT proceed; restore from {snaps[-1]}"
            )
        return 1, f"🔴 STATE PROTECTION UNAVAILABLE: {plan_error}"
    prev_n = len(man["files"])
    from catchup_core.vault import VaultError

    try:
        lost = _shrunk(snaps, set(live), state_dir=state_dir, include_work=True)
    except VaultError as exc:
        return 1, f"🔴 STATE PROTECTION UNAVAILABLE: {exc}"
    if lost:
        snap, missing, have, had = lost
        return 1, (f"🔴 STATE SHRANK: {have} files now vs {had} in snapshot {snap.name}; "
                   f"missing e.g. {', '.join(sorted(missing)[:6])}. Do NOT proceed; restore from "
                   f"{snap}")
    age = _age_hours(man)
    if age > max_age_hours:
        if snapshot_if_stale:
            code, msg = snapshot(
                state_dir, work_allowed=work_allowed, scope=scope,
            )
            return code, ("refreshed stale snapshot: " + msg) if code == 0 else ("🔴 snapshot failed: " + msg)
        return 1, f"🔴 NO STATE BACKUP SINCE {man['created']} ({age:.0f}h old, limit {max_age_hours:.0f}h)"
    return 0, f"state backup fresh: {snaps[-1].name} ({age:.1f}h old, {prev_n} files)"


def main(argv: list[str]) -> int:
    scope = PERSONAL_SCOPE if "--personal" in argv else DEFAULT_SCOPE
    run_id = None
    attempt = None
    coverage_path = None
    managed_requested = False
    it = iter(argv)
    cleaned: list[str] = []
    for arg in it:
        if arg == "--run-id":
            managed_requested = True
            run_id = next(it, None)
        elif arg == "--attempt":
            managed_requested = True
            try:
                attempt = int(next(it, ""))
            except ValueError:
                attempt = 0
        elif arg == "--coverage":
            managed_requested = True
            coverage_path = Path(next(it, ""))
        elif arg != "--personal":
            cleaned.append(arg)
    if (
        (run_id is None) != (attempt is None)
        or attempt == 0
        or (managed_requested and (not run_id or not attempt))
    ):
        print("managed protection requires complete --run-id ID --attempt N")
        return 2
    argv = cleaned
    cmd = argv[0] if argv else "status"
    if cmd == "changes":
        if len(argv) > 2 or managed_requested:
            return 2
        code, msg = changes(argv[1] if len(argv) == 2 else None)
    elif cmd == "snapshot":
        code, msg = snapshot(
            state_dir=STATE_DIR,
            force="--force" in argv,
            scope=scope,
            run_id=run_id,
            attempt=attempt,
            coverage_path=coverage_path,
        )
    elif cmd == "verify":
        code, msg = verify(decrypt="--no-decrypt" not in argv, scope=scope)
    elif cmd == "check":
        parser = StrictArgumentParser(prog="state_guard.py check")
        parser.add_argument("--max-age-hours", type=float)
        parser.add_argument("--snapshot-if-stale", action="store_true")
        try:
            options = parser.parse_args(argv[1:])
        except SystemExit:
            return 2
        hours = DEFAULT_MAX_AGE_HOURS
        if options.max_age_hours is not None:
            hours = options.max_age_hours
        code, msg = check(
            state_dir=STATE_DIR,
            max_age_hours=hours,
            snapshot_if_stale=options.snapshot_if_stale,
            scope=scope,
        )
    elif cmd == "drill":
        code, msg = drill(
            state_dir=STATE_DIR,
            decrypt="--no-decrypt" not in argv,
            scope=scope,
            run_id=run_id,
            attempt=attempt,
            coverage_path=coverage_path,
        )
    elif cmd == "restore":
        if len(argv) < 2:
            print("usage: state_guard.py restore EMPTY_DEST_DIR")
            return 2
        code, msg = restore(Path(argv[1]), scope=scope)
    elif cmd == "mirror-gfs":
        if run_id is None:
            code, msg = mirror_gfs()
        else:
            code, msg = mirror_gfs(
                run_id=run_id,
                attempt=attempt,
                coverage_path=coverage_path,
                scope=scope,
            )
    elif cmd == "status":
        code, msg = check(state_dir=STATE_DIR, scope=scope)
    else:
        print(__doc__)
        return 2
    print(msg)
    return code


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
