#!/usr/bin/env python3
"""
backup.py — Artha GFS backup/restore manager
==============================================
Standalone CLI for archive management: snapshot, status, validate, restore,
install, and key disaster recovery (export-key / import-key).

Architecture:
  - All functions read paths from foundation._config at call time.
  - Backup-specific constants (BACKUP_DIR, BACKUP_MANIFEST) are also stored
    in _config so a single fixture patch covers all modules in tests.
  - Module-level BACKUP_DIR / BACKUP_MANIFEST aliases are frozen at import
    time and exist only for __all__ / external read access.
    NEVER use them inside function bodies — use _config["BACKUP_DIR"] instead.

GFS retention:
  Keep 7 daily, 4 weekly, 12 monthly, 4 quarterly and 3 yearly ZIPs.
  Rotate the published tier after the new archive is cataloged.

ZIP layout per snapshot:
  backups/{tier}/YYYY-MM-DD.zip
    manifest.json                     <- internal metadata + SHA-256 per file
    state/finance.md.age              <- state_encrypted: copied as-is
    state/goals.md.age                <- state_plain: encrypted on-the-fly
    config/user_profile.yaml.age      <- config: encrypted on-the-fly

"""

from __future__ import annotations

# Auto-relaunch inside the Artha venv if not already running there
import sys, os as _os
_scripts_dir = _os.path.dirname(_os.path.abspath(__file__))
_artha_dir   = _os.path.dirname(_scripts_dir)  # project root (parent of scripts/)
if _scripts_dir not in sys.path:
    sys.path.insert(0, _scripts_dir)
if _artha_dir not in sys.path:
    sys.path.insert(0, _artha_dir)
from _bootstrap import reexec_in_venv
reexec_in_venv()

import argparse
import ctypes
import errno
import hashlib
import io
import json
import os
import re
import sqlite3
import shutil
import stat
import subprocess
import sys
import tempfile
import threading
import time
import zipfile
from concurrent.futures import ThreadPoolExecutor, as_completed
from contextlib import contextmanager, redirect_stderr
from uuid import uuid4

from lib.backup_policy import BACKUP_SKIPPED_EXIT, GFS_RETENTION, dated_archives, publish_new_archive
from lib.local_paths import ensure_posix_private_directory
from datetime import date as _date_type, datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Iterator, NoReturn

OS_MANAGED_NAMED_STREAMS = frozenset({"sec.endpointdlp"})

try:
    import yaml as _yaml  # PyYAML — in requirements.txt
except ImportError:  # pragma: no cover
    _yaml = None  # type: ignore[assignment]

from foundation import (
    _config,
    SENSITIVE_FILES,
    _normalize_sensitive_files,
    log, die,
    get_public_key, get_private_key,
    check_age_installed, age_encrypt, age_decrypt,
    is_valid_age_file, _find_age_bin,
    KC_SERVICE, KC_ACCOUNT,
)

# ---------------------------------------------------------------------------
# Backup-specific config entries (extend foundation._config)
# ---------------------------------------------------------------------------

if "BACKUP_DIR" not in _config:
    _config["BACKUP_DIR"]      = _config["ARTHA_DIR"] / "backups"
    _config["BACKUP_MANIFEST"] = _config["BACKUP_DIR"] / "manifest.json"

# Module-level aliases (frozen at import time — for __all__ and external read access ONLY)
BACKUP_DIR      = _config["BACKUP_DIR"]
BACKUP_MANIFEST = _config["BACKUP_MANIFEST"]

BACKUP_DEFERRED = -1
_PUBLICATION_THREAD_LOCK = threading.RLock()
_PUBLICATION_HELD = threading.local()
_SOURCE_TYPES = {"state_encrypted", "state_plain", "config", "local_db"}
_SHA256_RE = re.compile(r"[0-9a-f]{64}\Z")


def _work_relative_path(value: Any) -> bool:
    normalized = _normalized_path_text(value)
    return normalized == "state/work" or normalized.startswith("state/work/")


def _normalized_path_text(value: Any) -> str:
    text = os.fspath(value)
    return os.path.normcase(os.path.normpath(text.replace("\\", "/"))).replace("\\", "/").casefold()


def _source_under_work(source: Path, state_dir: Path) -> bool:
    source_text = _normalized_path_text(_checkout_capture_path(source))
    work_text = _normalized_path_text(_checkout_capture_path(state_dir) / "work")
    return source_text == work_text or source_text.startswith(work_text + "/")


def _checkout_capture_path(path: Path) -> Path:
    from catchup_core.vault import checkout_relative_path

    root = Path(_config["ARTHA_DIR"])
    relative = checkout_relative_path(root, path)
    return root.resolve() / relative if relative is not None else path.absolute()


def _configured_capture_roots() -> list[Path]:
    roots = [
        Path(_config["STATE_DIR"]),
        Path(_config["CONFIG_DIR"]),
        Path(_config["ARTHA_LOCAL_DIR"]),
    ]
    try:
        from action_queue import ActionQueue

        action_db = Path(ActionQueue._resolve_db_path(_config["ARTHA_DIR"]))
        roots.append(action_db.parent)
    except (AttributeError, ImportError):
        pass
    return [_checkout_capture_path(root) for root in roots]


def _path_is_link(path: Path) -> bool:
    info = path.lstat()
    attributes = getattr(info, "st_file_attributes", 0)
    return path.is_symlink() or bool(attributes & getattr(
        stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400,
    ))


def _validate_source_path(
    candidate: Path,
    *,
    strict_work: bool = True,
    additional_roots: tuple[Path, ...] = (),
) -> Path:
    """Refuse links before resolving or reading a registered source."""
    if strict_work and _source_under_work(
        candidate, Path(_config["STATE_DIR"]),
    ):
        raise ValueError("WORK PROTECTION: source path is under state/work")
    candidate = _checkout_capture_path(candidate)
    configured_root = None
    for root in [*_configured_capture_roots(), *map(_checkout_capture_path, additional_roots)]:
        try:
            common = Path(os.path.commonpath([
                os.path.abspath(os.fspath(candidate)),
                os.fspath(root),
            ]))
        except ValueError:
            continue
        if common == root:
            configured_root = root
            break
    if configured_root is None:
        raise ValueError(f"backup source is outside configured roots: {candidate}")
    anchor = Path(_config["ARTHA_DIR"]).resolve()
    try:
        candidate.relative_to(anchor.absolute())
    except ValueError:
        walk_root = configured_root
    else:
        walk_root = anchor.absolute()
    walk_relative = Path(os.path.relpath(
        os.path.abspath(os.fspath(candidate)), walk_root,
    ))
    current = walk_root
    components = [] if str(walk_relative) == "." else list(walk_relative.parts)
    try:
        root_link = _path_is_link(current)
    except FileNotFoundError:
        root_link = False
    if root_link:
        raise ValueError(f"backup source has linked path component: {current}")
    for component in components:
        current = current / component
        try:
            linked = _path_is_link(current)
        except FileNotFoundError:
            continue
        if linked:
            raise ValueError(f"backup source has linked path component: {current}")
    normalized = Path(os.path.abspath(os.fspath(candidate)))
    if strict_work and _source_under_work(
        normalized.resolve(), Path(_config["STATE_DIR"]),
    ):
        raise ValueError(
            "WORK PROTECTION: resolved source path is under state/work",
        )
    return normalized


# ---------------------------------------------------------------------------
# Backup registry loader (moved from vault.py; now public API)
# ---------------------------------------------------------------------------

def load_backup_registry(*, scope: str = "combined-state-files") -> list:
    """Return the authoritative list of files to include in each backup snapshot.

    Reads config/user_profile.yaml → backup section. Falls back to
    SENSITIVE_FILES (all state_encrypted) when the section is absent or
    unreadable so that existing behaviour is preserved.

    Each entry is a dict with:
      name         — unique slug used as the manifest 'domain' field
      source_type  — 'state_encrypted' | 'state_plain' | 'config' | 'local_db'
      source_path  — absolute Path to the live file
      restore_path — path relative to ARTHA_DIR for restoration
    """
    state_dir  = _config["STATE_DIR"]
    config_dir = _config["CONFIG_DIR"]
    artha_dir  = _config["ARTHA_DIR"]
    from catchup_core.vault import (
        VaultError, has_state_registry_context, registered_ciphertexts, unregistered_ciphertexts,
    )
    from lib.state_targets import WORK_CAREER_STATE

    registered = None
    unknown = []
    if has_state_registry_context(artha_dir):
        try:
            registered = registered_ciphertexts(artha_dir)
            unknown = unregistered_ciphertexts(artha_dir)
            if scope == "combined-state-files":
                unknown += unregistered_ciphertexts(artha_dir, work=True)
        except VaultError as exc:
            raise ValueError(str(exc)) from exc

    backup_cfg = None
    try:
        from lib.config_loader import load_config  # noqa: PLC0415
        profile = load_config("user_profile")
        backup_cfg = profile.get("backup")
    except Exception:
        backup_cfg = None

    entries: list = []

    if backup_cfg:
        for sf in backup_cfg.get("state_files", []):
            name      = sf["name"]
            sensitive = sf.get("sensitive", False)
            if sensitive:
                entries.append({
                    "name":         name,
                    "source_type":  "state_encrypted",
                    "source_path":  state_dir / f"{name}.md.age",
                    "restore_path": f"state/{name}.md.age",
                })
            else:
                entries.append({
                    "name":         name,
                    "source_type":  "state_plain",
                    "source_path":  state_dir / f"{name}.md",
                    "restore_path": f"state/{name}.md",
                })
        for cfg_rel in backup_cfg.get("config_files", []):
            slug = "cfg__" + cfg_rel.replace("/", "__").replace(".", "_")
            entries.append({
                "name":         slug,
                "source_type":  "config",
                "source_path":  artha_dir / cfg_rel,
                "restore_path": cfg_rel,
            })

    if not entries:
        # Fallback: SENSITIVE_FILES list — all state_encrypted
        for domain, ext in _normalize_sensitive_files(_config["SENSITIVE_FILES"]):
            source = state_dir / f"{domain}{ext}.age"
            if registered is not None and artha_dir / "state" / source.name not in registered:
                continue
            entries.append({
                "name":         domain,
                "source_type":  "state_encrypted",
                "source_path":  source,
                "restore_path": f"state/{domain}{ext}.age",
            })

    # Include this private artifact even when the local profile overrides the defaults.
    inventory = state_dir / "mychronicles_inventory.md.age"
    if inventory.is_file() or any(entry["name"] == "mychronicles_inventory" for entry in entries):
        entries = [entry for entry in entries if entry["name"] != "mychronicles_inventory"]
        entries.append({
            "name": "mychronicles_inventory",
            "source_type": "state_encrypted",
            "source_path": inventory,
            "restore_path": "state/mychronicles_inventory.md.age",
        })

    library = state_dir / "learning_library.md"
    if library.is_file():
        entries = [entry for entry in entries if entry["restore_path"] != "state/learning_library.md"]
        entries.append({
            "name": "learning_library",
            "source_type": "state_plain",
            "source_path": library,
            "restore_path": "state/learning_library.md",
        })

    if scope == "combined-state-files":
        career = artha_dir / WORK_CAREER_STATE
        if career.is_file():
            if career.stat().st_size == 0:
                print(f"Skipped empty {WORK_CAREER_STATE}.", file=sys.stderr)
            else:
                entries.append({
                    "name": "work-career",
                    "source_type": "state_plain",
                    "source_path": career,
                    "restore_path": WORK_CAREER_STATE,
                })

    # Always include agent-learned procedures (AR-5, agentic-reloaded.md).
    # These are non-sensitive markdown files created by the agent from experience.
    proc_dir = artha_dir / "state" / "learned_procedures"
    if proc_dir.is_dir():
        for proc_file in sorted(proc_dir.glob("*.md")):
            if proc_file.name.lower() == "readme.md":
                continue  # README is tracked by git, not backup
            slug = "proc__" + proc_file.stem
            entries.append({
                "name":         slug,
                "source_type":  "state_plain",
                "source_path":  proc_file,
                "restore_path": f"state/learned_procedures/{proc_file.name}",
            })

    # artha-local-dbs (R8): SQLite databases in ~/.artha-local/ are excluded from
    # OneDrive sync to prevent WAL/SHM corruption, but must still be covered by GFS
    # backup snapshots.  Each *.db file is encrypted on-the-fly (same as state_plain).
    artha_local_dir = _config["ARTHA_LOCAL_DIR"]
    if artha_local_dir.is_dir():
        for db_file in sorted(artha_local_dir.glob("*.db")):
            slug = "localdb__" + db_file.stem
            entries.append({
                "name":         slug,
                "source_type":  "local_db",
                "source_path":  db_file,
                "restore_path": f".artha-local/{db_file.name}",
            })

    # §13.2 JSON state files (non-sensitive, not covered by state_files md list)
    _JSON_STATE_FILES = [
        "state/token_usage.json",
    ]
    for rel in _JSON_STATE_FILES:
        src = artha_dir / rel
        if src.exists():
            slug = "json__" + src.stem
            entries.append({
                "name": slug,
                "source_type": "state_plain",
                "source_path": src,
                "restore_path": rel,
            })

    # actions.db is host-local on macOS, Windows and Linux. It cannot be
    # discovered by scanning ARTHA_LOCAL_DIR because Windows uses a separate
    # LOCALAPPDATA root and test fixtures can override it explicitly.
    try:
        from action_queue import ActionQueue

        action_db_candidate = Path(ActionQueue._resolve_db_path(artha_dir))
        if scope == "personal-state-files" and _source_under_work(
            action_db_candidate, state_dir,
        ):
            raise PermissionError(
                "WORK PROTECTION: Personal scope cannot probe Work action database",
            )
        action_db = _validate_source_path(
            action_db_candidate,
            strict_work=scope != "combined-state-files",
        )
        try:
            action_db.lstat()
        except FileNotFoundError:
            pass
        except OSError:
            raise
        else:
            entries.append({
                "name": "actions",
                "source_type": "local_db",
                "source_path": action_db,
                "restore_path": ".artha-local/actions.db",
            })
    except (AttributeError, ImportError):
        pass

    unique = {}
    unavailable = _unregistered_backup_paths(artha_dir, entries)
    for entry in entries:
        if entry["restore_path"] not in unavailable:
            unique[str(entry["restore_path"])] = entry
    for path in sorted([*(registered or ()), *unknown]):
        relative = path.relative_to(artha_dir).as_posix()
        if scope == "personal-state-files" and _work_relative_path(relative):
            continue
        try:
            if path in unknown:
                _check_opaque_source_resident(path)
            if not path.is_symlink() and path.is_file():
                unique.setdefault(relative, {
                    "name": path.stem,
                    "source_type": "state_encrypted",
                    "source_path": path,
                    "restore_path": relative,
                })
        except OSError:
            if path not in unknown:
                raise
            _warn_opaque_copy_failed(relative)
    entries = sorted(unique.values(), key=lambda entry: entry["restore_path"])
    if scope == "personal-state-files":
        entries = [
            entry for entry in entries
            if not _work_relative_path(entry["restore_path"])
        ]
    elif scope != "combined-state-files":
        raise ValueError(f"unknown backup scope: {scope}")

    return entries


def _unregistered_backup_paths(root: Path, entries: list) -> set[str]:
    from catchup_core.vault import VaultError, has_state_registry_context, registered_ciphertexts

    candidates = {path for entry in entries if isinstance(path := entry.get("restore_path"), str)
                  and path.split("/", 1)[0].casefold() == "state"
                  and Path(path).suffix.casefold() == ".age"}
    if not candidates or not has_state_registry_context(root):
        return set()
    try:
        registered = {path.relative_to(root).as_posix() for path in registered_ciphertexts(root)}
    except VaultError as exc:
        raise ValueError(str(exc)) from exc
    return candidates - registered


def _check_opaque_source_resident(path: Path) -> None:
    info = path.lstat()
    offline = 0x400 | 0x1000 | 0x40000 | 0x400000  # Windows reparse, offline and cloud recall flags.
    if (not stat.S_ISREG(info.st_mode)
            or getattr(info, "st_file_attributes", 0) & offline
            or getattr(info, "st_flags", 0) & getattr(stat, "SF_DATALESS", 0x40000000)):
        raise OSError(f"Opaque source is not resident: {path.name}")


def _warn_opaque_copy_failed(name: str) -> None:
    print(f"{name}: unregistered encrypted State File could not be copied.", file=sys.stderr)


def _require_registered_backup_entries(root: Path, entries: list) -> None:
    if unknown := _unregistered_backup_paths(root, entries):
        raise ValueError(f"Unregistered encrypted State Files: {', '.join(sorted(unknown))}.")


# ---------------------------------------------------------------------------
# Internal helpers
# ---------------------------------------------------------------------------

def _file_sha256(path: Path) -> str:
    """Return streaming SHA-256 hex digest of *path*."""
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


def _scope_directory(scope: str) -> Path:
    if scope == "combined-state-files":
        return Path(_config["BACKUP_DIR"])
    if scope == "personal-state-files":
        return Path(_config["BACKUP_DIR"]) / scope
    raise ValueError(f"unknown backup scope: {scope}")


def _scope_manifest_path(scope: str) -> Path:
    directory = _scope_directory(scope)
    if scope == "combined-state-files":
        return Path(_config["BACKUP_MANIFEST"])
    return directory / "manifest.json"


def _recheck_ownership(run_id: str | None) -> None:
    if not run_id:
        return
    import checkpoint
    import handoff

    try:
        current = checkpoint.current_run()
    except checkpoint.PipelineCheckpointUnavailable:
        current = None
    if current is not None:
        checkpoint.require_current(run_id)
        handoff.require_owner(run_id, allow_completed=True)
    elif handoff.pending_owner() is not None or handoff._manifest_path(handoff._PROJECT_ROOT).exists():
        handoff.require_owner(run_id, allow_completed=True)


@contextmanager
def _publication_lock(
    scope: str = "combined-state-files",
    *,
    root: Path | None = None,
    timeout: float = 10,
) -> Iterator[None]:
    """Serialize archive/catalog publication across threads and processes."""
    with _PUBLICATION_THREAD_LOCK:
        directory = Path(root) if root is not None else _scope_directory(scope)
        identity = os.path.normcase(str(directory.absolute()))
        held = getattr(_PUBLICATION_HELD, "roots", set())
        if identity in held:
            yield
            return
        lock_path = directory / ".publication.lock"
        lock_path.parent.mkdir(parents=True, exist_ok=True)
        with lock_path.open("a+b") as lock_file:
            if os.name == "nt":
                import msvcrt

                lock_file.seek(0)
                deadline = time.monotonic() + timeout
                while True:
                    try:
                        msvcrt.locking(lock_file.fileno(), msvcrt.LK_NBLCK, 1)
                        break
                    except OSError as exc:
                        if (exc.errno not in (errno.EACCES, errno.EAGAIN, errno.EDEADLK)
                                or time.monotonic() >= deadline):
                            raise
                        time.sleep(0.05)
                if os.fstat(lock_file.fileno()).st_size == 0:
                    lock_file.write(b"\0")
                    lock_file.flush()
                lock_file.seek(0)
                unlock = lambda: msvcrt.locking(lock_file.fileno(), msvcrt.LK_UNLCK, 1)
            else:
                import fcntl

                fcntl.flock(lock_file.fileno(), fcntl.LOCK_EX)
                unlock = lambda: fcntl.flock(lock_file.fileno(), fcntl.LOCK_UN)
            try:
                held.add(identity)
                _PUBLICATION_HELD.roots = held
                yield
            finally:
                try:
                    unlock()
                finally:
                    held.remove(identity)


@contextmanager
def source_publication_lock(
    scope: str = "combined-state-files", *, root: Path | None = None, timeout: float = 10,
) -> Iterator[None]:
    """Shared source lock, reentrant in its owning thread and exclusive across processes."""
    directory = Path(root) if root is not None else _scope_directory(scope)
    identity = os.path.normcase(str(directory.absolute()))
    if identity in getattr(_PUBLICATION_HELD, "roots", set()):
        yield
        return
    if timeout != 10:
        with _publication_lock(scope, root=directory, timeout=timeout):
            yield
    elif root is None or directory == _scope_directory(scope):
        with _publication_lock(scope):
            yield
    else:
        with _publication_lock(scope, root=directory):
            yield


def _save_manifest_unlocked(
    manifest: dict, scope: str = "combined-state-files",
) -> None:
    manifest_path = _scope_manifest_path(scope)
    manifest_path.parent.mkdir(parents=True, exist_ok=True)
    tmp = Path(str(manifest_path) + ".tmp")
    try:
        tmp.write_text(json.dumps(manifest, indent=2, sort_keys=True) + "\n", encoding="utf-8")
        os.replace(str(tmp), str(manifest_path))
    except OSError as exc:
        tmp.unlink(missing_ok=True)
        log(f"MANIFEST_SAVE_FAILED | error: {exc}")
        raise RuntimeError("Backup catalog publication failed.") from exc


def _safe_relative_path(value: Any) -> bool:
    if not isinstance(value, str) or not value or "\0" in value or "\\" in value:
        return False
    parts = value.split("/")
    return (
        not value.startswith("/")
        and all(part not in ("", ".", "..") and ":" not in part for part in parts)
        and Path(value).as_posix() == value
    )


def _safe_stream_name(value: Any) -> bool:
    return (
        isinstance(value, str)
        and bool(value)
        and value not in (".", "..")
        and not any(char in value for char in ':/\\\0<>\"|?*')
        and not any(ord(char) < 32 for char in value)
    )


def _is_os_managed_stream(name: str) -> bool:
    return name in OS_MANAGED_NAMED_STREAMS


def _directory_owned(path: Path, *, own_roots: tuple[Path, ...],
                     configured_roots: tuple[Path, ...] = (), checkout: Path) -> bool:
    path = Path(os.path.abspath(path))

    def relative(candidate: Path) -> bool:
        return os.path.normcase(str(path)).startswith(
            os.path.normcase(str(Path(os.path.abspath(candidate)))) + os.sep,
        ) or os.path.normcase(str(path)) == os.path.normcase(str(Path(os.path.abspath(candidate))))

    if any(relative(root) for root in own_roots):
        return True
    for root in (path, *(root for root in configured_roots if relative(root))):
        marker = root / ".checkout-owner.json"
        try:
            if marker.is_symlink() or getattr(marker.lstat(), "st_file_attributes", 0) & 0x400:
                continue
            payload = json.loads(marker.read_text(encoding="utf-8"))
            if (isinstance(payload, dict) and payload.get("schema_version") == 1
                    and Path(payload["checkout"]).resolve() == checkout.resolve()):
                return True
        except (OSError, UnicodeError, json.JSONDecodeError, KeyError, TypeError, ValueError):
            continue
    return False


def _inventory_without_os_managed_streams(inventory: dict) -> dict:
    if not isinstance(inventory, dict):
        raise ValueError("invalid pinned stream inventory")
    normalized = {}
    for name, item in inventory.items():
        if not isinstance(item, dict):
            raise ValueError("invalid pinned stream inventory")
        if "required_streams" not in item:
            normalized[name] = item
            continue
        hashes = _required_stream_hashes(item["required_streams"])
        normalized[name] = {
            **item,
            "required_streams": [
                {"name": stream, "sha256": hashes[stream]} for stream in sorted(hashes)
            ],
        }
    return normalized


def _required_stream_hashes(value: Any) -> dict[str, str]:
    if not isinstance(value, list):
        raise ValueError("invalid pinned stream inventory")
    seen = set()
    hashes = {}
    for item in value:
        if (not isinstance(item, dict) or set(item) != {"name", "sha256"}
                or not _safe_stream_name(item.get("name"))
                or not isinstance(item.get("sha256"), str)
                or not _SHA256_RE.fullmatch(item["sha256"])):
            raise ValueError("invalid pinned stream inventory")
        name = item["name"]
        if name in seen:
            raise ValueError(f"duplicate pinned stream: {name}")
        seen.add(name)
        if not _is_os_managed_stream(name):
            hashes[name] = item["sha256"]
    return hashes


def _is_link_or_reparse(path: Path) -> bool:
    try:
        info = path.lstat()
    except FileNotFoundError:
        return False
    if path.is_symlink():
        return True
    attributes = getattr(info, "st_file_attributes", 0)
    return bool(attributes & getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400))


def _safe_destination(root: Path, restore_path: str) -> Path:
    if not _safe_relative_path(restore_path):
        raise ValueError(f"unsafe restore path: {restore_path!r}")
    base = root.resolve()
    destination = root.joinpath(*restore_path.split("/"))
    if not destination.resolve(strict=False).is_relative_to(base):
        raise ValueError(f"restore path escapes root: {restore_path!r}")
    current = root
    for part in restore_path.split("/"):
        current = current / part
        if _is_link_or_reparse(current):
            raise ValueError(f"linked restore destination: {restore_path!r}")
    return destination


def _restore_destination(root: Path, restore_path: str) -> Path:
    if restore_path == ".artha-local/actions.db":
        from action_queue import ActionQueue

        destination = Path(ActionQueue._resolve_db_path(root))
        current = destination
        while True:
            if _is_link_or_reparse(current):
                raise ValueError("linked action database restore destination")
            if current == current.parent:
                break
            current = current.parent
        return destination
    return _safe_destination(root, restore_path)


def _write_rollback_database(source: Path, destination: Path) -> None:
    """Create a verified standalone rollback image using SQLite's backup API."""
    checkpoint = sqlite3.connect(str(source), timeout=30)
    try:
        checkpoint.execute("PRAGMA busy_timeout=30000")
        result = checkpoint.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()
        if result and result[0] != 0:
            raise sqlite3.OperationalError("action database is busy")
    finally:
        checkpoint.close()
    image = _sqlite_online_snapshot(source)
    _validate_sqlite_image(image)
    fd = os.open(destination, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    try:
        with os.fdopen(fd, "wb") as stream:
            stream.write(image)
            stream.flush()
            os.fsync(stream.fileno())
    except BaseException:
        destination.unlink(missing_ok=True)
        raise


@contextmanager
def _restore_writer_fence(destination: Path, *, database: bool) -> Iterator[None]:
    if not database:
        yield
        return
    from catchup_core.session_lock import installation_fence

    with installation_fence(destination.parent.resolve(), exclusive=True):
        yield


def _ensure_private_directory(path: Path) -> None:
    path = Path(path)
    if path.is_symlink():
        raise OSError("refusing linked backup directory")
    if os.name == "nt":
        from catchup_core.quarantine_fs_windows import (
            QuarantineFilesystemError, WindowsQuarantineDirectory, ensure_private_directory,
        )

        try:
            checkout = Path(_config["ARTHA_DIR"])
            owned = _directory_owned(
                path, own_roots=(checkout / "backups",),
                configured_roots=(Path(_config["BACKUP_DIR"]),), checkout=checkout,
            )
            ensure_private_directory(path, repair_safe_inherited=owned, repair_authorized=owned)
            with WindowsQuarantineDirectory.open(path):
                pass
        except QuarantineFilesystemError as exc:
            raise OSError(f"private backup directory is unavailable or unsafe: {exc}") from exc
        return
    ensure_posix_private_directory(path)


@contextmanager
def _private_backup_stage(parent: Path) -> Iterator[Path]:
    _ensure_private_directory(parent)
    stage = parent / f".artha-backup-{uuid4().hex}"
    _ensure_private_directory(stage)
    try:
        yield stage
    finally:
        shutil.rmtree(stage)


def _age_encrypt_bytes(recipient: str, plaintext: bytes) -> bytes:
    age_cmd = _find_age_bin()
    if not age_cmd:
        raise RuntimeError("age CLI not found; cannot encrypt payload")
    result = subprocess.run(
        [age_cmd, "--recipient", recipient],
        input=plaintext,
        capture_output=True,
        timeout=60,
        check=False,
    )
    if result.returncode != 0 or not result.stdout:
        raise RuntimeError("age payload encryption failed")
    return result.stdout


def _age_decrypt_bytes(identity: str, ciphertext: bytes) -> bytes:
    age_cmd = _find_age_bin()
    if not age_cmd:
        raise RuntimeError("age CLI not found; cannot decrypt payload")
    with _private_backup_stage(_config["BACKUP_DIR"]) as stage:
        ciphertext_path = stage / "payload.age"
        ciphertext_path.write_bytes(ciphertext)
        result = subprocess.run(
            [age_cmd, "--decrypt", "--identity", "-", str(ciphertext_path)],
            input=(identity.rstrip() + "\n").encode("utf-8"),
            capture_output=True,
            timeout=60,
            check=False,
        )
        if result.returncode != 0:
            raise RuntimeError("age payload decryption failed")
        return result.stdout


def _sqlite_online_snapshot(source_path: Path) -> bytes:
    """Serialize a consistent read-only SQLite snapshot, including committed WAL data."""
    if not source_path.is_file():
        raise FileNotFoundError(source_path)
    source = target = None
    try:
        source_uri = source_path.resolve().as_uri() + "?mode=ro"
        source = sqlite3.connect(source_uri, uri=True, timeout=30)
        source.execute("PRAGMA query_only=ON")
        target = sqlite3.connect(":memory:")
        source.backup(target)
        image = target.serialize()
        if not image.startswith(b"SQLite format 3\0"):
            raise ValueError("online backup did not produce a SQLite image")
        if image[18:20] == b"\x02\x02":
            image = image[:18] + b"\x01\x01" + image[20:]
        return image
    finally:
        if target is not None:
            target.close()
        if source is not None:
            source.close()


def _validate_sqlite_image(content: bytes) -> None:
    connection = sqlite3.connect(":memory:")
    try:
        connection.deserialize(content)
        if connection.execute("PRAGMA integrity_check").fetchone() != ("ok",):
            raise ValueError("SQLite integrity check failed")
        if connection.execute("PRAGMA foreign_key_check").fetchone() is not None:
            raise ValueError("SQLite foreign key check failed")
    except sqlite3.Error as exc:
        raise ValueError(f"invalid SQLite image: {exc}") from exc
    finally:
        connection.close()


def _supports_named_streams() -> bool:
    return os.name == "nt"


def _read_named_streams(source_path: Path) -> dict[str, bytes]:
    if not _supports_named_streams():
        return {}
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)

    class StreamData(ctypes.Structure):
        _fields_ = [("size", ctypes.c_longlong), ("name", ctypes.c_wchar * 296)]

    find_first = kernel32.FindFirstStreamW
    find_first.argtypes = [ctypes.c_wchar_p, ctypes.c_int, ctypes.POINTER(StreamData), ctypes.c_uint]
    find_first.restype = ctypes.c_void_p
    find_next = kernel32.FindNextStreamW
    find_next.argtypes = [ctypes.c_void_p, ctypes.POINTER(StreamData)]
    find_next.restype = ctypes.c_int
    close_handle = kernel32.FindClose
    close_handle.argtypes = [ctypes.c_void_p]
    close_handle.restype = ctypes.c_int
    data = StreamData()
    handle = find_first(str(source_path), 0, ctypes.byref(data), 0)
    if handle == ctypes.c_void_p(-1).value:
        error = ctypes.get_last_error()
        if error == 38:
            return {}
        raise OSError(error, "Unable to enumerate NTFS streams", str(source_path))

    streams = {}
    try:
        while True:
            stream_name = data.name
            if stream_name != "::$DATA":
                match = re.fullmatch(r":(.+):\$DATA", stream_name)
                if not match or not _safe_stream_name(match.group(1)):
                    raise ValueError(f"unsupported NTFS stream name: {stream_name!r}")
                name = match.group(1)
                if not _is_os_managed_stream(name):
                    with open(f"{source_path}:{name}", "rb") as stream:
                        streams[name] = stream.read()
            if not find_next(handle, ctypes.byref(data)):
                error = ctypes.get_last_error()
                if error != 38:
                    raise OSError(error, "Unable to enumerate NTFS streams", str(source_path))
                break
    finally:
        close_handle(handle)
    return streams


def _write_named_stream(destination: Path, name: str, content: bytes) -> None:
    if not _supports_named_streams():
        raise OSError("native named-stream support is unavailable")
    if not _safe_stream_name(name):
        raise ValueError(f"unsafe NTFS stream name: {name!r}")
    with open(f"{destination}:{name}", "wb") as stream:
        stream.write(content)


def _unique_json_pairs(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError(f"duplicate JSON key: {key}")
        result[key] = value
    return result


def _descriptor(value: Any, *, version: str) -> dict[str, Any]:
    if not isinstance(value, dict):
        raise ValueError("invalid payload descriptor")
    entry = value.get("entry")
    if version == "3":
        if not isinstance(entry, str) or not re.fullmatch(r"payload/[A-Za-z0-9_-]+\.age", entry):
            raise ValueError("unsafe version-3 payload entry")
    elif not _safe_relative_path(entry):
        raise ValueError("unsafe version-2 archive entry")
    digest = value.get("sha256")
    size = value.get("size")
    if not isinstance(digest, str) or not _SHA256_RE.fullmatch(digest):
        raise ValueError("invalid payload checksum")
    if type(size) is not int or size < 0:
        raise ValueError("invalid payload size")
    return {"entry": entry, "sha256": digest, "size": size}


def _archive_records(
    zf: zipfile.ZipFile,
    internal: Any,
    expected_catalog: dict | None = None,
) -> tuple[str, list[dict[str, Any]]]:
    if not isinstance(internal, dict):
        raise ValueError("invalid backup manifest")
    version = internal.get("artha_backup_version")
    if version not in ("2", "3"):
        raise ValueError(f"unsupported backup version: {version!r}")
    if (
        not isinstance(internal.get("created"), str)
        or not internal["created"]
        or not isinstance(internal.get("date"), str)
        or not isinstance(internal.get("tier"), str)
        or internal["tier"] not in GFS_RETENTION
    ):
        raise ValueError("invalid backup metadata")
    try:
        _date_type.fromisoformat(internal["date"])
    except ValueError as exc:
        raise ValueError("invalid backup date") from exc
    files = internal.get("files")
    if not isinstance(files, dict) or not files:
        raise ValueError("empty or invalid file manifest")
    inventory = internal.get("inventory")
    if inventory is not None:
        if internal.get("inventory_version") not in (1, 2) or not isinstance(inventory, dict):
            raise ValueError("invalid backup inventory")
        if set(inventory) != set(files):
            raise ValueError("MANIFEST COVERAGE FAIL: inventory mismatch")

    records: list[dict[str, Any]] = []
    archive_entries: list[str] = []
    restore_paths: set[str] = set()
    stream_count = 0
    for key, meta in files.items():
        if not isinstance(meta, dict):
            raise ValueError("invalid file record")
        source_type = meta.get("source_type")
        name = meta.get("name")
        restore_path = meta.get("restore_path")
        if source_type not in _SOURCE_TYPES or not isinstance(name, str) or not name:
            raise ValueError("invalid source type or file name")
        if not _safe_relative_path(restore_path) or restore_path in restore_paths:
            raise ValueError("unsafe or duplicate restore path")
        if inventory is not None:
            if not isinstance(inventory[restore_path], dict):
                raise ValueError("invalid backup inventory record")
            expected_name_type = {
                key: inventory[restore_path].get(key)
                for key in ("name", "source_type")
            }
            if expected_name_type != {"name": name, "source_type": source_type}:
                raise ValueError("inventory record mismatch")
            if internal.get("inventory_version") == 2:
                required = {
                    "owner", "class", "revision", "restore_path",
                    "backup_source", "required_streams",
                }
                if not required.issubset(inventory[restore_path]):
                    raise ValueError("inventory record is incomplete")
                if inventory[restore_path]["restore_path"] != restore_path:
                    raise ValueError("inventory restore path mismatch")
        if (
            (source_type in ("state_encrypted", "state_plain") and not restore_path.startswith("state/"))
            or (source_type == "state_encrypted" and Path(restore_path).suffix.casefold() != ".age")
            or (source_type == "config" and not restore_path.startswith("config/"))
            or (source_type == "local_db"
                and (not restore_path.startswith(".artha-local/")
                     or Path(restore_path).suffix.lower() not in (".db", ".sqlite", ".sqlite3")))
        ):
            raise ValueError("restore path does not match source type")
        restore_paths.add(restore_path)

        if version == "2":
            descriptor = _descriptor({
                "entry": key,
                "sha256": meta.get("sha256"),
                "size": meta.get("size"),
            }, version=version)
            expected_entry = restore_path if source_type == "state_encrypted" else restore_path + ".age"
            if descriptor["entry"] != expected_entry:
                raise ValueError("version-2 payload path does not match restore path")
            streams = {}
        else:
            if key != restore_path:
                raise ValueError("version-3 file key does not match restore path")
            descriptor = _descriptor(meta.get("data"), version=version)
            streams_value = meta.get("streams")
            if not isinstance(streams_value, dict):
                raise ValueError("invalid stream manifest")
            streams = {}
            for stream_name, stream_descriptor in streams_value.items():
                if not _safe_stream_name(stream_name):
                    raise ValueError("unsafe named-stream name")
                if stream_name in streams:
                    raise ValueError("duplicate named-stream name")
                streams[stream_name] = _descriptor(stream_descriptor, version=version)
            stream_count += len(streams)

        archive_entries.append(descriptor["entry"])
        archive_entries.extend(stream["entry"] for stream in streams.values())
        records.append({
            "restore_path": restore_path,
            "source_type": source_type,
            "name": name,
            "data": descriptor,
            "streams": streams,
            "inventory_entry": (
                inventory[restore_path] if inventory is not None else None
            ),
        })

    names = [info.filename for info in zf.infolist()]
    if any(info.is_dir() for info in zf.infolist()):
        raise ValueError("unexpected archive directory entry")
    if len(names) != len(set(names)) or len(archive_entries) != len(set(archive_entries)):
        raise ValueError("duplicate archive entry")
    if set(names) != set(archive_entries) | {"manifest.json"}:
        raise ValueError("MANIFEST COVERAGE FAIL: archive inventory mismatch")
    if expected_catalog is not None:
        file_count = expected_catalog.get("file_count")
        if type(file_count) is not int or file_count != len(records):
            raise ValueError("catalog file count mismatch")
        if expected_catalog.get("date") != internal["date"] or expected_catalog.get("tier") != internal["tier"]:
            raise ValueError("catalog metadata mismatch")
        if inventory is not None:
            if expected_catalog.get("inventory_version") != internal.get("inventory_version"):
                raise ValueError("catalog inventory version mismatch")
        catalog_stream_count = expected_catalog.get("stream_count", 0)
        if type(catalog_stream_count) is not int or catalog_stream_count != stream_count:
            raise ValueError("catalog stream count mismatch")
    return version, records


def _validate_content(source_type: str, restore_path: str, content: bytes) -> None:
    if source_type == "state_plain" and _work_relative_path(restore_path):
        return
    logical_path = restore_path[:-4] if source_type == "state_encrypted" and restore_path.endswith(".age") else restore_path
    suffix = Path(logical_path).suffix.lower()
    if source_type == "local_db":
        _validate_sqlite_image(content)
        return
    if suffix == ".md" and source_type in ("state_plain", "state_encrypted"):
        if not content:
            raise ValueError("EMPTY markdown payload")
        try:
            text = content.decode("utf-8")
        except UnicodeDecodeError as exc:
            raise ValueError("markdown payload is not UTF-8") from exc
        # The machine audit log and learned procedures are plain Markdown by design (no YAML frontmatter).
        frontmatter_exempt = logical_path == "state/audit.md" or logical_path.startswith("state/learned_procedures/")
        if not frontmatter_exempt and not text.lstrip().startswith("---"):
            raise ValueError("YAML frontmatter missing")
        if len(text.split()) < 30:
            raise ValueError("SHORT markdown payload")
        return
    if suffix == ".json":
        try:
            json.loads(content)
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise ValueError("invalid JSON payload") from exc
    elif suffix in (".yaml", ".yml"):
        if _yaml is None:
            raise ValueError("YAML validation is unavailable")
        try:
            _yaml.safe_load(content.decode("utf-8"))
        except (UnicodeDecodeError, _yaml.YAMLError) as exc:
            raise ValueError("invalid YAML payload") from exc
    elif not content:
        raise ValueError("empty payload")


def _verify_payloads(
    zf: zipfile.ZipFile,
    records: list[dict[str, Any]],
    identity: str,
    *,
    skipped_plain: dict[str, str] | None = None,
) -> list[dict[str, Any]]:
    opaque = _unregistered_backup_paths(_config["ARTHA_DIR"], records)
    verified = []
    for record in records:
        payload = record["data"]
        ciphertext = zf.read(payload["entry"])
        if len(ciphertext) != payload["size"] or hashlib.sha256(ciphertext).hexdigest() != payload["sha256"]:
            raise ValueError(f"CHECKSUM or SIZE FAIL: {payload['entry']}")
        if record["restore_path"] in opaque:
            continue
        try:
            plaintext = _age_decrypt_bytes(identity, ciphertext)
        except RuntimeError as exc:
            raise ValueError(f"DECRYPT FAIL: {payload['entry']}") from exc
        inventory = record.get("inventory_entry")
        if inventory is not None:
            captured = (
                payload["sha256"]
                if record["source_type"] == "state_encrypted"
                else hashlib.sha256(plaintext).hexdigest()
            )
            if captured != inventory.get("revision"):
                raise ValueError(
                    f"PINNED REVISION FAIL: {record['restore_path']}",
                )
        stream_values = {}
        if inventory is not None and "required_streams" in inventory:
            expected_streams = _required_stream_hashes(inventory["required_streams"])
            actual_names = {name for name in record["streams"] if not _is_os_managed_stream(name)}
            if actual_names != set(expected_streams):
                raise ValueError(f"PINNED STREAM SET FAIL: {record['restore_path']}")
        for stream_name, descriptor in record["streams"].items():
            if _is_os_managed_stream(stream_name):
                continue
            stream_ciphertext = zf.read(descriptor["entry"])
            if (len(stream_ciphertext) != descriptor["size"]
                    or hashlib.sha256(stream_ciphertext).hexdigest() != descriptor["sha256"]):
                raise ValueError(f"STREAM CHECKSUM or SIZE FAIL: {descriptor['entry']}")
            try:
                stream_values[stream_name] = _age_decrypt_bytes(identity, stream_ciphertext)
            except RuntimeError as exc:
                raise ValueError(f"STREAM DECRYPT FAIL: {descriptor['entry']}") from exc
            if inventory is not None:
                if "required_streams" in inventory and expected_streams.get(stream_name) != hashlib.sha256(
                    stream_values[stream_name],
                ).hexdigest():
                    raise ValueError(
                        f"PINNED STREAM FAIL: {record['restore_path']}:{stream_name}",
                    )
        try:
            _validate_content(record["source_type"], record["restore_path"], plaintext)
        except ValueError as exc:
            if skipped_plain is None or record["source_type"] not in {"state_plain", "config"}:
                raise
            skipped_plain[record["restore_path"]] = str(exc)
            continue
        verified.append({
            **record,
            "ciphertext": ciphertext,
            "plaintext": plaintext,
            "stream_values": stream_values,
        })
    return verified


def _load_manifest(scope: str = "combined-state-files") -> dict:
    """Load the catalog; only a genuinely missing file starts an empty history."""
    manifest_path = _scope_manifest_path(scope)
    try:
        manifest = json.loads(
            manifest_path.read_text(encoding="utf-8"),
            object_pairs_hook=_unique_json_pairs,
        )
    except FileNotFoundError:
        return {"last_validate": None, "snapshots": {}}
    except (OSError, UnicodeError, json.JSONDecodeError, ValueError) as exc:
        log(f"MANIFEST_READ_FAILED | error_type: {type(exc).__name__}")
        raise RuntimeError("Backup catalog could not be read; existing file left unchanged.") from exc
    if (
        not isinstance(manifest, dict)
        or not isinstance(manifest.get("snapshots", {}), dict)
        or any(not isinstance(meta, dict) for meta in manifest.get("snapshots", {}).values())
    ):
        log("MANIFEST_READ_FAILED | reason: invalid_catalog_structure")
        raise RuntimeError("Backup catalog structure is invalid; existing file left unchanged.")
    return manifest


def _save_manifest(
    manifest: dict, scope: str = "combined-state-files",
) -> None:
    """Atomically overwrite manifest.json via a .tmp sibling under the publication lock."""
    with _publication_lock(scope):
        _save_manifest_unlocked(manifest, scope)


def _get_backup_tier(d: "_date_type") -> str:
    """Return the GFS tier for date *d*.

    Priority (highest first):
      yearly  — December 31
      quarterly — March 31, June 30 and September 30
      monthly — last day of any month (next calendar day is a different month)
      weekly  — Sunday
      daily   — everything else
    """
    if d.month == 12 and d.day == 31:
        return "yearly"
    if (d + timedelta(days=1)).month != d.month:
        return "quarterly" if d.month % 3 == 0 else "monthly"
    if d.weekday() == 6:  # Sunday == 6
        return "weekly"
    return "daily"


def _configured_timezone() -> str | None:
    from profile_loader import get

    return get("location.timezone")


def _backup_date(now: datetime, owner: dict | None = None) -> tuple[_date_type, str | None]:
    from lib.calendar_time import owner_date

    if owner and isinstance(owner.get("archive_date"), str):
        return _date_type.fromisoformat(owner["archive_date"]), None
    zone = owner.get("timezone_name") if owner else _configured_timezone()
    day, _zone, warning = owner_date(now, zone)
    return _date_type.fromisoformat(day), warning


def _archive_recoverable(archive: Path, catalog: dict) -> bool:
    """Prove a published GFS archive is decryptable and structurally complete."""
    expected_digest = catalog.get("sha256")
    if (
        not isinstance(expected_digest, str)
        or not archive.is_file()
        or _file_sha256(archive) != expected_digest
    ):
        return False
    try:
        identity = get_private_key()
        with zipfile.ZipFile(archive) as zf:
            if zf.testzip() is not None:
                return False
            internal = json.loads(
                zf.read("manifest.json").decode("utf-8"),
                object_pairs_hook=_unique_json_pairs,
            )
            _version, records = _archive_records(zf, internal, catalog)
            if internal.get("inventory_version") != catalog.get("inventory_version"):
                return False
            _verify_payloads(zf, records, identity)
    except BaseException:
        return False
    return True


def _retire_old_archives(
    tier_dir: Path,
    newest: Path,
    outer: dict,
    scope: str = "combined-state-files",
) -> None:
    """Retire dated archives older than the just-published ZIP."""
    tier = tier_dir.name
    snapshots = outer["snapshots"]
    archives = dated_archives(tier_dir)
    overflow = max(0, len(archives) - GFS_RETENTION[tier])
    newest_key = f"{tier}/{newest.name}"
    if overflow and not _archive_recoverable(newest, outer["snapshots"][newest_key]):
        raise RuntimeError("new GFS archive is not recoverable; prior copies retained")
    for old in archives[:overflow]:
        if old.stem >= newest.stem or old.is_symlink():
            break
        key = f"{tier}/{old.name}"
        meta = snapshots.pop(key, None)
        if meta is not None:
            _save_manifest_unlocked(outer, scope)
        try:
            old.unlink()
        except OSError:
            if meta is not None:
                snapshots[key] = meta
                _save_manifest_unlocked(outer, scope)
            raise
        log(f"BACKUP_PRUNED | zip: {old.name} | tier: {tier}")


def _registry_inventory(registry: list, scope: str) -> dict[str, dict[str, Any]]:
    opaque = _unregistered_backup_paths(_config["ARTHA_DIR"], registry)
    inventory = {}
    for entry in registry:
        restore_path = str(entry["restore_path"])
        if scope == "personal-state-files" and _work_relative_path(restore_path):
            raise ValueError(
                "WORK PROTECTION: caller-supplied Work member in Personal scope",
            )
        candidate = Path(entry["source_path"])
        if (
            scope == "personal-state-files"
            and _source_under_work(candidate, Path(_config["STATE_DIR"]))
        ):
            raise ValueError(
                "WORK PROTECTION: Personal source path is under state/work",
            )
        try:
            if restore_path in opaque:
                _check_opaque_source_resident(candidate)
            source = _validate_source_path(
                candidate,
                strict_work=scope != "combined-state-files",
            )
            real_source = source.resolve()
        except OSError:
            if restore_path not in opaque:
                raise
            _warn_opaque_copy_failed(restore_path)
            continue
        if (
            scope == "personal-state-files"
            and _source_under_work(real_source, Path(_config["STATE_DIR"]))
        ):
            raise ValueError(
                "WORK PROTECTION: resolved source path is under state/work",
            )
        lexical_source, source = source, real_source
        source_type = str(entry["source_type"])
        try:
            if not source.is_file():
                raise FileNotFoundError(source)
        except OSError:
            if restore_path not in opaque:
                raise
            _warn_opaque_copy_failed(restore_path)
            continue
        if restore_path.startswith("state/"):
            allowed_root = Path(_config["STATE_DIR"]).resolve()
            expected = Path("state") / source.relative_to(allowed_root)
        elif restore_path.startswith("config/"):
            allowed_root = Path(_config["CONFIG_DIR"]).resolve()
            expected = Path("config") / source.relative_to(allowed_root)
        elif restore_path.startswith(".artha-local/"):
            local_roots = set(_configured_capture_roots())
            if not any(source.is_relative_to(root) for root in local_roots):
                raise ValueError(
                    f"backup source escapes local database roots: {source}",
                )
            expected = Path(".artha-local") / source.name
        else:
            raise ValueError(f"unsupported backup restore path: {restore_path}")
        if expected.as_posix() != restore_path:
            raise ValueError(
                f"backup source identity mismatch: {source} -> {restore_path}",
            )
        if os.name == "nt":
            if str(lexical_source) != str(source):
                raise ValueError(f"backup source case mismatch: {source}")
        if source_type == "local_db":
            revision = hashlib.sha256(_sqlite_online_snapshot(source)).hexdigest()
        else:
            try:
                revision = _file_sha256(source)
            except OSError:
                if restore_path not in opaque:
                    raise
                _warn_opaque_copy_failed(restore_path)
                continue
        streams = {} if restore_path in opaque else _read_named_streams(source)
        required_streams = [
            {"name": name, "sha256": hashlib.sha256(content).hexdigest()}
            for name, content in sorted(streams.items())
        ]
        inventory[restore_path] = {
            "name": str(entry["name"]),
            "source_type": source_type,
            "owner": "personal" if scope == "personal-state-files" else "combined",
            "class": source_type,
            "revision": revision,
            "restore_path": restore_path,
            "backup_source": str(source),
            "required_streams": required_streams,
        }
    return inventory


def _same_day_revisions(
    archive: Path,
    catalog: dict,
    expected_inventory: dict[str, dict[str, Any]],
) -> bool:
    try:
        if _file_sha256(archive) != catalog.get("sha256"):
            return False
        with zipfile.ZipFile(archive) as zf:
            if zf.testzip() is not None:
                return False
            internal = json.loads(
                zf.read("manifest.json").decode("utf-8"),
                object_pairs_hook=_unique_json_pairs,
            )
            _, records = _archive_records(zf, internal, catalog)
            archived = internal.get("inventory")
            if not isinstance(archived, dict):
                return archived == expected_inventory
            if (_inventory_without_os_managed_streams(archived)
                    != _inventory_without_os_managed_streams(expected_inventory)):
                return False
            identity = None
            for record in records:
                inventory = record["inventory_entry"]
                if inventory is None or "required_streams" not in inventory:
                    continue
                expected = _required_stream_hashes(inventory["required_streams"])
                actual = {name: descriptor for name, descriptor in record["streams"].items()
                          if not _is_os_managed_stream(name)}
                if set(actual) != set(expected):
                    return False
                for name, descriptor in actual.items():
                    ciphertext = zf.read(descriptor["entry"])
                    if (len(ciphertext) != descriptor["size"]
                            or hashlib.sha256(ciphertext).hexdigest() != descriptor["sha256"]):
                        return False
                    if identity is None:
                        identity = get_private_key()
                    plaintext = _age_decrypt_bytes(identity, ciphertext)
                    if hashlib.sha256(plaintext).hexdigest() != expected[name]:
                        return False
            return True
    except (OSError, RuntimeError, subprocess.SubprocessError, SystemExit, UnicodeError, json.JSONDecodeError,
            KeyError, TypeError, ValueError, zipfile.BadZipFile):
        return False


def _same_day_changed(archive: Path, catalog: dict, expected_inventory: dict) -> bool:
    """Require a readable, catalog-matching archive with a different pinned revision."""
    try:
        if _file_sha256(archive) != catalog.get("sha256"):
            return False
        with zipfile.ZipFile(archive) as zf:
            internal = json.loads(
                zf.read("manifest.json").decode("utf-8"),
                object_pairs_hook=_unique_json_pairs,
            )
            _archive_records(zf, internal, catalog)
            archived = internal.get("inventory")
            return (isinstance(archived, dict)
                    and _inventory_without_os_managed_streams(archived)
                    != _inventory_without_os_managed_streams(expected_inventory))
    except (OSError, RuntimeError, UnicodeError, json.JSONDecodeError,
            KeyError, TypeError, ValueError, zipfile.BadZipFile):
        return False


def _validate_staged_archive(
    archive: Path, expected_inventory: dict, catalog: dict, *, replacement: bool,
) -> None:
    """Validate exact staged inventory and all payload hashes before publication."""
    with zipfile.ZipFile(archive) as zf:
        if zf.testzip() is not None:
            raise ValueError("staged ZIP failed its integrity check")
        internal = json.loads(
            zf.read("manifest.json").decode("utf-8"),
            object_pairs_hook=_unique_json_pairs,
        )
        _, records = _archive_records(zf, internal, catalog)
        if (_inventory_without_os_managed_streams(internal.get("inventory"))
                != _inventory_without_os_managed_streams(expected_inventory)):
            raise ValueError("staged inventory differs from pinned inventory")
        for record in records:
            for descriptor in (record["data"], *record["streams"].values()):
                content = zf.read(descriptor["entry"])
                if (len(content) != descriptor["size"]
                        or hashlib.sha256(content).hexdigest() != descriptor["sha256"]):
                    raise ValueError(f"staged checksum or size mismatch: {descriptor['entry']}")
        if replacement or os.environ.get("ARTHA_AGE_KEY"):
            try:
                with redirect_stderr(io.StringIO()):
                    identity = get_private_key()
            except SystemExit as exc:
                if replacement:
                    raise ValueError("private key unavailable; replacement unverified") from exc
                identity = None
            if not identity and replacement:
                raise ValueError("private key unavailable; replacement unverified")
            if identity:
                _verify_payloads(zf, records, identity)


def _archive_integrity(archive: Path, catalog: dict) -> bool:
    """Check catalog hash and ZIP integrity, and decrypt if a key is available."""
    try:
        if not isinstance(catalog.get("sha256"), str) or _file_sha256(archive) != catalog["sha256"]:
            return False
        with zipfile.ZipFile(archive) as zf:
            if zf.testzip() is not None:
                return False
            if "manifest.json" not in zf.namelist() and not catalog.get("file_count"):
                return True
            internal = json.loads(zf.read("manifest.json").decode("utf-8"),
                                  object_pairs_hook=_unique_json_pairs)
            _, records = _archive_records(zf, internal, catalog)
            if not catalog.get("inventory_version") and not catalog.get("file_count"):
                return True
            try:
                with redirect_stderr(io.StringIO()):
                    identity = get_private_key()
            except SystemExit:
                return True
            if identity:
                _verify_payloads(zf, records, identity)
        return True
    except (OSError, RuntimeError, UnicodeError, json.JSONDecodeError, KeyError, TypeError,
            ValueError, zipfile.BadZipFile):
        return False


def _revision_paths(root: Path) -> tuple[Path, Path]:
    return root / ".revision-intent.json", root / ".revision-intent.tmp"


def _revision_step(step: str) -> None:
    """A synchronous boundary for crash tests; production has no effect here."""


def _revision_rename(source: Path, target: Path) -> None:
    for attempt in range(3):
        try:
            source.rename(target)
            return
        except OSError as exc:
            if attempt == 2 or not (isinstance(exc, PermissionError)
                                     or getattr(exc, "winerror", None) in (5, 32)):
                raise
            time.sleep(0.05 * (attempt + 1))


def _revision_replace(source: Path, target: Path) -> None:
    for attempt in range(3):
        try:
            os.replace(source, target)
            return
        except OSError as exc:
            if attempt == 2 or not (isinstance(exc, PermissionError)
                                     or getattr(exc, "winerror", None) in (5, 32)):
                raise
            time.sleep(0.05 * (attempt + 1))


def _revision_intent(root: Path, intent: dict) -> None:
    path, tmp = _revision_paths(root)
    if tmp.is_symlink():
        raise OSError("revision intent temporary path is linked")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as stream:
        json.dump(intent, stream, sort_keys=True)
        stream.write("\n")
        stream.flush()
        os.fsync(stream.fileno())
    _revision_replace(tmp, path)
    if os.name != "nt":
        fd = os.open(root, os.O_RDONLY)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)
    _revision_step("intent")


def _revision_target(root: Path, key: Any) -> Path:
    if (not _safe_relative_path(key) or len(key.split("/")) != 2
            or key.split("/")[0] not in GFS_RETENTION
            or not re.fullmatch(r"\d{4}-\d{2}-\d{2}\.zip", key.split("/")[1])):
        raise ValueError("invalid revision key")
    return root / key


def _revision_temp(root: Path, key: str, name: Any) -> Path:
    target = _revision_target(root, key)
    if (not isinstance(name, str) or not name.startswith("." + target.name + ".")
            or not name.endswith(".tmp") or Path(name).name != name):
        raise ValueError("invalid revision temp name")
    return target.parent / name


def _revision_catalog(root: Path, scope: str) -> dict:
    if root != _scope_directory(scope):
        path = root / "manifest.json"
        if not path.exists():
            return {"snapshots": {}}
        return json.loads(path.read_text(encoding="utf-8"), object_pairs_hook=_unique_json_pairs)
    return _load_manifest(scope)


def _revision_catalog_entry(root: Path, scope: str, key: str, catalog: dict | None = None) -> dict:
    return (catalog if catalog is not None else _revision_catalog(root, scope)).get("snapshots", {}).get(key, {})


def _revision_old_valid(path: Path, digest: str) -> bool:
    if not path.is_file() or _file_sha256(path) != digest:
        return False
    try:
        with zipfile.ZipFile(path) as archive:
            return archive.testzip() is None
    except (OSError, zipfile.BadZipFile):
        return False


def reconcile_revisions(scope: str = "combined-state-files", *, root: Path | None = None,
                        catalog: dict | None = None) -> None:
    """Acquire the source publication lock and recover a revision or refuse ambiguity."""
    root = Path(root) if root is not None else _scope_directory(scope)
    if not root.is_dir():
        return
    with source_publication_lock(scope, root=root):
        _reconcile_revisions_locked(scope, root=root, catalog=catalog)


def _reconcile_revisions_locked(scope: str, *, root: Path, catalog: dict | None = None) -> None:
    intent_path, _ = _revision_paths(root)
    intent = None
    if intent_path.exists():
        intent = json.loads(intent_path.read_text(encoding="utf-8"), object_pairs_hook=_unique_json_pairs)
        if not isinstance(intent, dict) or not all(isinstance(intent.get(k), str) for k in
                                                     ("key", "old_sha", "new_sha", "temp_name")):
            raise RuntimeError("revision intent is malformed; prior copies retained")
        if any(not _SHA256_RE.fullmatch(intent[k]) for k in ("old_sha", "new_sha")):
            raise RuntimeError("revision intent has invalid digests; prior copies retained")
        _revision_target(root, intent["key"])
        _revision_temp(root, intent["key"], intent["temp_name"])
    previous = sorted(path for tier in GFS_RETENTION for path in (root / tier).glob("*.zip.prev"))
    if intent is not None:
        target = _revision_target(root, intent["key"])
        if target.with_name(target.name + ".prev") not in previous and not previous:
            entry = _revision_catalog_entry(root, scope, intent["key"], catalog)
            if (entry.get("sha256") == intent["new_sha"] and target.is_file()
                    and _archive_recoverable(target, entry)):
                intent_path.unlink()
                _revision_temp(root, intent["key"], intent["temp_name"]).unlink(missing_ok=True)
                return
            if (entry.get("sha256") == intent["old_sha"] and target.is_file()
                    and _revision_old_valid(target, intent["old_sha"])):
                intent_path.unlink()
                _revision_temp(root, intent["key"], intent["temp_name"]).unlink(missing_ok=True)
                return
            raise RuntimeError(f"revision intent has no matching archive or previous copy: {intent['key']}")
        if any(path != target.with_name(target.name + ".prev") for path in previous):
            raise RuntimeError("multiple revision previous copies; prior copies retained")
    elif len(previous) > 1:
        raise RuntimeError("multiple revision previous copies; prior copies retained")
    if not previous:
        return
    prev = previous[0]
    target = prev.with_name(prev.name.removesuffix(".prev"))
    key = f"{prev.parent.name}/{target.name}"
    _revision_target(root, key)
    entry = _revision_catalog_entry(root, scope, key, catalog)
    digest = entry.get("sha256")
    if not isinstance(digest, str):
        raise RuntimeError(f"revision catalog is missing: {key}; prior copies retained")
    if target.is_file() and _file_sha256(target) == digest:
        if not _archive_recoverable(target, entry):
            raise RuntimeError(f"revision final archive unvalidated: {key}; prior copies retained")
        prev.unlink()
        if intent is not None:
            intent_path.unlink()
            _revision_temp(root, key, intent["temp_name"]).unlink(missing_ok=True)
        return
    if _revision_old_valid(prev, digest):
        if intent is not None and digest != intent["old_sha"]:
            raise RuntimeError(f"revision catalog disagrees with intent: {key}; prior copies retained")
        if target.exists() and _file_sha256(target) == digest:
            prev.unlink()
        else:
            _revision_replace(prev, target)
        if intent is not None:
            intent_path.unlink()
            _revision_temp(root, key, intent["temp_name"]).unlink(missing_ok=True)
        return
    raise RuntimeError(f"revision catalog matches neither final nor previous: {key}; prior copies retained")


def _revision_rollback(root: Path, scope: str) -> None:
    reconcile_revisions(scope, root=root)




def _zip_archive_path(entry: dict) -> str:
    """Return the path of this entry's file inside the backup ZIP archive.

    state_encrypted: restore_path is already '.age' — use as-is.
    state_plain / config / local_db: restore_path ends without '.age' —
        append '.age' because we encrypt on-the-fly before storing.
    """
    if entry["source_type"] == "state_encrypted":
        return entry["restore_path"]      # e.g. 'state/finance.md.age'
    return entry["restore_path"] + ".age" # e.g. 'state/goals.md.age' | '.artha-local/cashflow.db.age'


# ---------------------------------------------------------------------------
# Core backup operations
# ---------------------------------------------------------------------------

def backup_snapshot(
    registry: list, today: "_date_type | None" = None, *,
    tier: str | None = None, scope: str = "combined-state-files",
    run_id: str | None = None, attempt: int | None = None, coverage_path: Path | None = None,
) -> int:
    """Create one ZIP snapshot containing all registered files for today's GFS tier.

    *registry* is the list returned by load_backup_registry() (passed as a
    parameter for testability — callers supply it).

    Called automatically at the end of a successful vault.py encrypt cycle, and
    available as the ``backup.py snapshot`` CLI command.

    ZIP layout:
      backups/{tier}/YYYY-MM-DD.zip
        manifest.json           <- internal metadata + SHA-256 per archived file
        state/finance.md.age    <- state_encrypted: copied directly
        state/goals.md.age      <- state_plain: encrypted on-the-fly
        config/...yaml.age      <- config: encrypted on-the-fly

    Returns the number of files packed, 0 on failure, or BACKUP_DEFERRED for a protected skip.

    Auto-validation: after a successful snapshot, if last_validate is absent or
    > 7 days old, do_validate_backup() is triggered automatically (~3s, non-fatal
    on failure — see bkp-rst.md §4 Step 2 item 6 and R11).
    """
    if today is None:
        today, warning = _backup_date(datetime.now(timezone.utc))
        if warning:
            print(f"GFS backup: {warning}", file=sys.stderr)
    tier = tier or _get_backup_tier(today)
    if tier not in GFS_RETENTION:
        raise ValueError("unknown backup tier")
    if scope not in ("combined-state-files", "personal-state-files"):
        raise ValueError("unknown backup scope")
    opaque = _unregistered_backup_paths(_config["ARTHA_DIR"], registry)
    if opaque:
        print(f"Opaque backup only: {', '.join(sorted(opaque))}", file=sys.stderr)
        if any(entry["restore_path"] in opaque and entry["source_type"] != "state_encrypted"
               for entry in registry):
            raise ValueError("Unregistered encrypted State must be copied as raw bytes.")
    backup_dir = _scope_directory(scope)
    date_str = today.isoformat()
    tier_dir = backup_dir / tier
    zip_name = f"{date_str}.zip"
    dest = tier_dir / zip_name
    key = f"{tier}/{zip_name}"
    previous_catalog = None
    try:
        if backup_dir.is_dir():
            with _publication_lock(scope):
                _reconcile_revisions_locked(scope, root=backup_dir)
        managed = bool(run_id)
    except (OSError, RuntimeError, TypeError, ValueError, json.JSONDecodeError) as exc:
        log(f"BACKUP_ABORT | reason: revision_recovery_or_authority_failed | error: {exc}")
        return 0
    try:
        planned_inventory = _registry_inventory(registry, scope)
    except (KeyError, OSError, sqlite3.Error, ValueError, RuntimeError):
        log("BACKUP_ABORT | reason: inventory_capture_failed")
        return 0
    from lib.state_targets import WORK_CAREER_STATE

    career = planned_inventory.get(WORK_CAREER_STATE)
    if career is not None and career["revision"] == hashlib.sha256(b"").hexdigest():
        print(f"Skipped empty {WORK_CAREER_STATE}.", file=sys.stderr)
        del planned_inventory[WORK_CAREER_STATE]
        registry = [entry for entry in registry if entry["restore_path"] != WORK_CAREER_STATE]
    if os.path.lexists(dest):
        if not managed:
            if not registry:
                print("GFS backup already exists for this date and tier.")
                return BACKUP_DEFERRED
            try:
                catalog = _load_manifest(scope).get("snapshots", {}).get(key)
            except (OSError, RuntimeError):
                print("GFS backup already exists for this date and tier.")
                return BACKUP_DEFERRED
            if catalog and _same_day_revisions(dest, catalog, planned_inventory):
                return BACKUP_DEFERRED
            if catalog and _same_day_changed(dest, catalog, planned_inventory):
                print("GFS backup already exists for this date and tier.")
                return BACKUP_DEFERRED
            if not catalog:
                print("GFS backup already exists for this date and tier.")
                return BACKUP_DEFERRED
            log("BACKUP_ABORT | reason: same_day_archive_unverified")
            return 0
        try:
            catalog = _load_manifest(scope).get("snapshots", {}).get(key)
        except (OSError, RuntimeError) as exc:
            log(f"BACKUP_PUBLISH_FAILED | error: {exc}")
            return 0
        if catalog and _same_day_revisions(dest, catalog, planned_inventory):
            print("GFS backup already exists for this date, tier and pinned revision.")
            return len(planned_inventory)
        if not catalog or not _same_day_changed(dest, catalog, planned_inventory):
            log("BACKUP_ABORT | reason: same_day_revision_changed")
            return 0
        previous_catalog = catalog
    try:
        if tier_dir.is_symlink():
            raise OSError("backup tier is a symlink")
        _ensure_private_directory(backup_dir)
        _ensure_private_directory(tier_dir)
    except OSError as exc:
        log(f"BACKUP_MKDIR_FAILED | tier: {tier} | error: {exc}")
        return 0

    try:
        with _publication_lock(scope):
            if os.path.lexists(dest):
                catalog = _load_manifest(scope).get("snapshots", {}).get(key)
                if catalog and _same_day_revisions(dest, catalog, planned_inventory):
                    return len(planned_inventory) if managed else BACKUP_DEFERRED
                if (not previous_catalog or catalog != previous_catalog
                        or not _same_day_changed(dest, catalog, planned_inventory)):
                    log("BACKUP_ABORT | reason: concurrent_revision_changed")
                    return 0
    except (OSError, RuntimeError) as exc:
        log(f"BACKUP_PUBLISH_FAILED | error: {exc}")
        return 0

    restore_paths = [e.get("restore_path") for e in registry]
    if (
        any(not _safe_relative_path(path) for path in restore_paths)
        or len(restore_paths) != len(set(restore_paths))
        or any(e.get("source_type") not in _SOURCE_TYPES for e in registry)
    ):
        log("BACKUP_ABORT | reason: invalid_registry")
        return 0

    need_encrypt = any(e["source_type"] != "state_encrypted" for e in registry)
    pubkey: "str | None" = None
    if need_encrypt:
        try:
            pubkey = get_public_key()
        except SystemExit:
            log("BACKUP_ABORT | reason: age_recipient_missing")
            return 0

    dest_tmp = dest.with_name(f".{zip_name}.{uuid4().hex}.tmp")
    rollback = dest.with_name(f"{zip_name}.prev") if previous_catalog else None

    internal_files: dict[str, dict[str, Any]] = {}
    captured_streams: dict[str, dict[str, str]] = {}
    staged_payloads: list[Path] = []
    encryptions = {}
    stream_count = 0
    payload_number = 0

    def completed(pool):
        try:
            yield from as_completed(encryptions)
        except KeyboardInterrupt:
            pool.shutdown(wait=True, cancel_futures=True)
            raise

    try:
        with _private_backup_stage(backup_dir) as staging_path, ThreadPoolExecutor(max_workers=4) as pool:

            def put_payload(content: bytes, *, encrypt: bool) -> dict[str, Any]:
                nonlocal payload_number
                payload_number += 1
                entry_name = f"payload/{payload_number:08d}.age"
                staged = staging_path / entry_name
                _ensure_private_directory(staged.parent)
                payload = _age_encrypt_bytes(pubkey or "", content) if encrypt else content
                staged.write_bytes(payload)
                staged_payloads.append(staged)
                return {
                    "entry": entry_name,
                    "sha256": hashlib.sha256(payload).hexdigest(),
                    "size": len(payload),
                }

            for entry in registry:
                name = entry["name"]
                source_type = entry["source_type"]
                source_path = Path(entry["source_path"])
                restore_path = entry["restore_path"]
                if restore_path not in planned_inventory:
                    continue
                if restore_path not in opaque and not source_path.exists():
                    log(f"BACKUP_ABORT | name: {name} | reason: missing_source")
                    return 0
                if (source_type == "state_encrypted" and restore_path not in opaque
                        and not is_valid_age_file(source_path)):
                    log(f"BACKUP_ABORT | name: {name} | reason: invalid_age_file")
                    return 0

                if source_type == "local_db":
                    try:
                        database_image = _sqlite_online_snapshot(source_path)
                        _validate_sqlite_image(database_image)
                        data_descriptor = put_payload(database_image, encrypt=True)
                    except (OSError, sqlite3.Error, ValueError, RuntimeError) as exc:
                        log(f"BACKUP_ABORT | name: {name} | reason: sqlite_snapshot_failed | error: {exc}")
                        return 0
                elif source_type == "state_encrypted":
                    payload_number += 1
                    entry_name = f"payload/{payload_number:08d}.age"
                    staged = staging_path / entry_name
                    _ensure_private_directory(staged.parent)
                    try:
                        if restore_path in opaque:
                            _check_opaque_source_resident(source_path)
                        shutil.copyfile(source_path, staged)
                    except OSError:
                        if restore_path not in opaque:
                            raise
                        staged.unlink(missing_ok=True)
                        del planned_inventory[restore_path]
                        _warn_opaque_copy_failed(restore_path)
                        continue
                    staged_payloads.append(staged)
                    data_descriptor = {
                        "entry": entry_name,
                        "sha256": _file_sha256(staged),
                        "size": staged.stat().st_size,
                    }
                    if (restore_path in opaque
                            and data_descriptor["sha256"] != planned_inventory[restore_path]["revision"]):
                        staged_payloads.pop()
                        staged.unlink()
                        del planned_inventory[restore_path]
                        _warn_opaque_copy_failed(restore_path)
                        continue
                else:
                    payload_number += 1
                    entry_name = f"payload/{payload_number:08d}.age"
                    staged = staging_path / entry_name
                    _ensure_private_directory(staged.parent)
                    if not pubkey:
                        log(f"BACKUP_ABORT | name: {name} | reason: encrypt_failed")
                        return 0
                    staged_payloads.append(staged)
                    data_descriptor = {"entry": entry_name}
                    future = pool.submit(age_encrypt, pubkey, source_path, staged)
                    encryptions[future] = (name, staged, data_descriptor)

                try:
                    named_streams = {} if restore_path in opaque else _read_named_streams(source_path)
                    user_streams = {
                        name: content for name, content in named_streams.items()
                        if not _is_os_managed_stream(name)
                    }
                    if user_streams and not pubkey:
                        pubkey = get_public_key()
                    stream_descriptors = {}
                    captured_streams[restore_path] = {}
                    for stream_name, stream_content in user_streams.items():
                        if not _safe_stream_name(stream_name):
                            raise ValueError(f"unsafe named-stream name: {stream_name!r}")
                        if not pubkey:
                            raise RuntimeError("age recipient is unavailable for named-stream encryption")
                        stream_descriptors[stream_name] = put_payload(stream_content, encrypt=True)
                        captured_streams[restore_path][stream_name] = hashlib.sha256(stream_content).hexdigest()
                        stream_count += 1
                except (OSError, RuntimeError, ValueError, SystemExit) as exc:
                    log(f"BACKUP_ABORT | name: {name} | reason: named_stream_capture_failed | error: {exc}")
                    return 0

                internal_files[restore_path] = {
                    "restore_path": restore_path,
                    "source_type": source_type,
                    "name": name,
                    "data": data_descriptor,
                    "streams": stream_descriptors,
                }
                if source_type in {"state_encrypted", "local_db"}:
                    log(f"BACKUP_OK | name: {name} | tier: {tier} | date: {date_str}")

            for future in completed(pool):
                name, staged, descriptor = encryptions[future]
                error = future.exception()
                if error is not None or not future.result() or not staged.is_file():
                    pool.shutdown(wait=True, cancel_futures=True)
                    if isinstance(error, KeyboardInterrupt):
                        raise error
                    log(f"BACKUP_ABORT | name: {name} | reason: encrypt_failed")
                    return 0
                descriptor.update(sha256=_file_sha256(staged), size=staged.stat().st_size)
                log(f"BACKUP_OK | name: {name} | tier: {tier} | date: {date_str}")
            if not internal_files:
                return 0
            if any(
                captured_streams[path] != _required_stream_hashes(item["required_streams"])
                for path, item in planned_inventory.items()
            ):
                log("BACKUP_ABORT | reason: captured_streams_differ_from_pinned_inventory")
                return 0
            registered_entries = [entry for entry in registry if entry["restore_path"] not in opaque]
            registered_inventory = {path: item for path, item in planned_inventory.items() if path not in opaque}
            if (_inventory_without_os_managed_streams(_registry_inventory(registered_entries, scope))
                    != _inventory_without_os_managed_streams(registered_inventory)):
                log("BACKUP_ABORT | reason: source_revision_changed_during_capture")
                return 0

            internal_manifest = {
                "artha_backup_version": "3",
                "created": datetime.now(timezone.utc).isoformat(timespec="seconds"),
                "date": date_str,
                "tier": tier,
                "files": internal_files,
                "inventory_version": 2,
                "scope": scope,
                "inventory": {
                    restore_path: record
                    for restore_path, record in planned_inventory.items()
                },
            }
            manifest_path = staging_path / "manifest.json"
            manifest_path.write_text(json.dumps(internal_manifest, indent=2, sort_keys=True) + "\n",
                                     encoding="utf-8")
            with zipfile.ZipFile(dest_tmp, "w", compression=zipfile.ZIP_DEFLATED) as archive:
                for staged in sorted(staged_payloads):
                    archive.write(staged, staged.relative_to(staging_path).as_posix())
                archive.write(manifest_path, "manifest.json")
    except (OSError, RuntimeError, ValueError, sqlite3.Error) as exc:
        dest_tmp.unlink(missing_ok=True)
        log(f"BACKUP_ZIP_FAILED | tier: {tier} | date: {date_str} | error: {exc}")
        return 0

    try:
        zip_sha256 = _file_sha256(dest_tmp)
        new_catalog = {
            "created": datetime.now(timezone.utc).isoformat(timespec="seconds"),
            "date": date_str,
            "file_count": len(internal_files),
            "stream_count": stream_count,
            "sha256": zip_sha256,
            "size": dest_tmp.stat().st_size,
            "tier": tier,
            "domain_checksums": {
                item["name"]: item["data"]["sha256"] for item in internal_files.values()
            },
            "inventory_version": internal_manifest["inventory_version"],
            "scope": scope,
        }
        _validate_staged_archive(dest_tmp, planned_inventory, new_catalog, replacement=bool(previous_catalog))
        with _publication_lock(scope):
            _recheck_ownership(run_id)
            outer = _load_manifest(scope)
            outer.setdefault("snapshots", {})
            if os.path.lexists(dest):
                existing_catalog = outer["snapshots"].get(key)
                if (
                    existing_catalog
                    and not previous_catalog
                    and _same_day_revisions(
                        dest, existing_catalog, planned_inventory,
                    )
                ):
                    print(
                        "GFS backup already exists for this date, tier "
                        "and pinned revision.",
                    )
                    return len(planned_inventory) if managed else BACKUP_DEFERRED
                if (not previous_catalog or existing_catalog != previous_catalog
                        or _file_sha256(dest) != previous_catalog.get("sha256")):
                    log("BACKUP_ABORT | reason: concurrent_revision_changed")
                    return 0
                if rollback is None:
                    raise RuntimeError("same-day rollback path unavailable")
            elif previous_catalog:
                log("BACKUP_ABORT | reason: concurrent_revision_changed")
                return 0
            outer["snapshots"][key] = new_catalog
            staged_identity = dest_tmp.stat()
            try:
                if previous_catalog:
                    if rollback.exists() or _revision_paths(backup_dir)[0].exists():
                        raise RuntimeError("revision intent or previous copy already exists")
                    _revision_intent(backup_dir, {
                        "key": key, "old_sha": previous_catalog["sha256"],
                        "new_sha": zip_sha256, "temp_name": dest_tmp.name,
                    })
                    _revision_rename(dest, rollback)
                    _revision_step("prev")
                    _revision_rename(dest_tmp, dest)
                    _revision_step("publish")
                else:
                    publish_new_archive(dest_tmp, dest)
            except FileExistsError:
                existing_catalog = _load_manifest(scope).get(
                    "snapshots", {},
                ).get(key)
                if (
                    existing_catalog
                    and _same_day_revisions(
                        dest, existing_catalog, planned_inventory,
                    )
                ):
                    print(
                        "GFS backup already exists for this date, tier "
                        "and pinned revision.",
                    )
                    return len(planned_inventory) if managed else BACKUP_DEFERRED
                log("BACKUP_ABORT | reason: publish_race_revision_changed")
                return 0
            try:
                _save_manifest_unlocked(outer, scope)
                if previous_catalog:
                    _revision_step("catalog")
            except Exception:
                if previous_catalog:
                    _revision_rollback(backup_dir, scope)
                elif os.path.lexists(dest) and os.path.samestat(dest.lstat(), staged_identity):
                    dest.unlink()
                raise
            if previous_catalog:
                if not _archive_recoverable(dest, new_catalog):
                    raise RuntimeError("new revision is not recoverable; prior copy retained")
                rollback.unlink()
                _revision_paths(backup_dir)[0].unlink()
                _revision_step("cleanup")
                log(f"BACKUP_REVISED | {key} | {previous_catalog['sha256']} | {zip_sha256}")
            _recheck_ownership(run_id)
            try:
                _retire_old_archives(tier_dir, dest, outer, scope)
            except (OSError, RuntimeError) as exc:
                print(f"GFS rotation incomplete for {tier}: {exc}", file=sys.stderr)
    except (ValueError, KeyError, zipfile.BadZipFile) as exc:
        log(f"BACKUP_ABORT | reason: staged_archive_invalid | error: {exc}")
        return 0
    except Exception as exc:
        if previous_catalog and _revision_paths(backup_dir)[0].exists():
            try:
                _revision_rollback(backup_dir, scope)
            except Exception as recovery_exc:
                log(f"BACKUP_RECOVERY_FAILED | error: {recovery_exc}")
        log(f"BACKUP_PUBLISH_FAILED | tier: {tier} | date: {date_str} | error: {exc}")
        return 0
    finally:
        if not _revision_paths(backup_dir)[0].exists():
            dest_tmp.unlink(missing_ok=True)

    backed_up = len(internal_files)

    print(f"  GFS backup: {backed_up} file(s) -> {tier}/{zip_name}")

    # Auto-validate if overdue (>7 days since last validation) — non-fatal on failure
    # bkp-rst.md R11: wrap in try/except SystemExit to prevent aborting the caller
    manifest = _load_manifest(scope)
    last_validate = manifest.get("last_validate")
    validation_options = {"_reported_opaque": opaque} if opaque else {}
    if last_validate and backed_up > 0:
        try:
            last_dt    = datetime.fromisoformat(last_validate.replace("Z", "+00:00"))
            days_since = (datetime.now(timezone.utc) - last_dt).days
            if days_since > 7:
                log(f"AUTO_VALIDATE | reason: overdue | days_since: {days_since}")
                try:
                    do_validate_backup(registry=registry, scope=scope, **validation_options)
                except SystemExit:
                    log("AUTO_VALIDATE_FAILED | non_fatal | snapshot_was_created_successfully")
        except ValueError:
            pass
    elif not last_validate and backed_up > 0:
        # Never validated — trigger first validation
        log("AUTO_VALIDATE | reason: never_validated")
        try:
            do_validate_backup(registry=registry, scope=scope, **validation_options)
        except SystemExit:
            log("AUTO_VALIDATE_FAILED | non_fatal | snapshot_was_created_successfully")

    _backup_knowledge_graphs(tier, scope)

    return backed_up


def _backup_knowledge_graphs(tier: str, scope: str) -> list[bool]:
    from contextlib import closing

    from lib.knowledge_graph import KnowledgeGraph

    root = Path(_config["ARTHA_DIR"])
    try:
        personal = KnowledgeGraph._resolve_db_path(root)
    except Exception as exc:
        log(f"KB_BACKUP_FAILED | tier: {tier} | error: {exc}")
        return []
    stores = []
    for work_store in ((False, True) if scope == "combined-state-files" else (False,)):
        path = KnowledgeGraph._work_db_path(personal) if work_store else personal
        if not path.is_file():
            continue
        try:
            with closing(KnowledgeGraph(artha_dir=root, work_store=work_store)) as graph:
                graph.backup(tier=tier)
            stores.append(work_store)
            log(f"KB_BACKUP_OK | tier: {tier} | work: {work_store}")
        except Exception as exc:
            log(f"KB_BACKUP_FAILED | tier: {tier} | work: {work_store} | error: {exc}")
    return stores


def _select_backup_zip(date_str: "str | None", manifest: dict) -> "str | None":
    """Return the outer-manifest key (e.g. 'daily/2030-01-01.zip') to use.

    date_str given → find first matching ZIP across any tier.
    Otherwise      → newest ZIP by date field.
    """
    snapshots = {
        key: meta for key, meta in manifest.get("snapshots", {}).items()
        if _safe_relative_path(key)
        and len(key.split("/")) == 2
        and key.split("/", 1)[0] in GFS_RETENTION
        and key.lower().endswith(".zip")
        and isinstance(meta.get("date"), str)
    }
    if not snapshots:
        return None
    if date_str:
        matches = [k for k, v in snapshots.items() if v.get("date") == date_str]
        return matches[0] if matches else None
    def creation(key):
        try:
            stamp = datetime.fromisoformat(snapshots[key].get("created") or snapshots[key]["date"])
        except (TypeError, ValueError):
            stamp = datetime.fromisoformat(snapshots[key]["date"])
        return stamp.replace(tzinfo=timezone.utc) if stamp.tzinfo is None else stamp
    return max(snapshots, key=creation)


def _restore_from_zip(
    zip_path:  Path,
    domain:    "str | None",
    dry_run:   bool,
    data_only: bool = False,
    confirm:   bool = False,
    expected_catalog: dict | None = None,
    scope: str = "combined-state-files",
) -> None:
    """Core restore logic shared by do_restore() and do_install().

    For each file in the ZIP's internal manifest:
      state_encrypted → write .age file directly to restore_path
      state_plain     → age_decrypt to restore_path (plain .md)
      config          → age_decrypt to restore_path (original config file)

    data_only=True skips config files — restores only state_encrypted and
    state_plain entries.  Useful when you want to load personal data onto an
    already-configured system without overwriting its config.

    confirm=True is required to actually write files (unless dry_run).
    If neither dry_run nor confirm is set, a preview is shown and the user is
    told to add --confirm (#7).

    SHA-256 verified before writing. Existing files overwritten.
    """
    from catchup_core.private_archive_name import private_artifact

    artha_dir = _config["ARTHA_DIR"]
    if not zip_path.exists():
        die(f"Backup ZIP not found: {zip_path}")
    if expected_catalog is not None:
        expected_digest = expected_catalog.get("sha256")
        try:
            actual_digest = _file_sha256(zip_path)
        except OSError:
            die(f"Backup ZIP not found: {zip_path}")
        if not isinstance(expected_digest, str) or actual_digest != expected_digest:
            die(f"Backup ZIP checksum failed: {zip_path.name}")
    try:
        zf_context = zipfile.ZipFile(zip_path, "r")
    except zipfile.BadZipFile as exc:
        die(f"Corrupt ZIP file {zip_path.name}: {exc}")

    with zf_context as zf:
        try:
            if zf.testzip() is not None:
                die(f"Backup ZIP integrity failed: {zip_path.name}")
            internal = json.loads(zf.read("manifest.json").decode("utf-8"),
                                  object_pairs_hook=_unique_json_pairs)
            version, records = _archive_records(zf, internal, expected_catalog)
            opaque = _unregistered_backup_paths(artha_dir, records)
            requested = [
                record for record in records
                if (not data_only or record["source_type"] != "config")
                and (not domain or record["name"] == domain)
            ]
            requested_paths = {record["restore_path"] for record in requested}
            private = {path for path in requested_paths if private_artifact(path)}
            held = private | (requested_paths & opaque)
            selected = [record for record in requested if record["restore_path"] not in held]
            for record in selected:
                _restore_destination(artha_dir, record["restore_path"])
            if any(
                name not in OS_MANAGED_NAMED_STREAMS
                for record in selected for name in record["streams"]
            ) and not _supports_named_streams():
                raise ValueError("native named-stream support is unavailable; refusing stream-bearing restore")
        except (KeyError, OSError, UnicodeError, json.JSONDecodeError, ValueError, zipfile.BadZipFile) as exc:
            die(f"Backup archive validation failed: {exc}")

        if domain and not requested:
            print(f"No files for domain {domain!r} in {zip_path.name}.")
            sys.exit(1)
        held_notice = f"Held for owner review, not restored: {', '.join(sorted(held))}" if held else ""
        if domain and requested_paths and requested_paths <= opaque:
            print(held_notice)
            sys.exit(1)

        snap_date = internal.get("date", "unknown")
        snap_tier = internal.get("tier", "unknown")
        scope_note = " (state only — config skipped)" if data_only else ""
        if dry_run or not confirm:
            label = "DRY RUN" if dry_run else "PREVIEW"
            print(f"{label} — snapshot {snap_tier}/{snap_date} ({zip_path.name}){scope_note}\n")
            for record in sorted(selected, key=lambda item: item["restore_path"]):
                action = "copy" if record["source_type"] == "state_encrypted" else "decrypt"
                print(f"  would {action}: {record['restore_path']!s:<55} -> {record['restore_path']}")
                for stream_name in record["streams"]:
                    if not _is_os_managed_stream(stream_name):
                        print(f"    named stream: {stream_name}")
            if not dry_run:
                print("\n  Add --confirm to execute this restore.")
            if held_notice:
                print(held_notice)
            return

        if private:
            print("Skipped MyChronicles: live restore requires an inventory-aware rebaseline.")
        if held and not selected:
            print(held_notice)
            return

        skipped: set[str] = set()
        if not check_age_installed():
            die("'age' not installed.")
        identity = get_private_key()
        skipped_plain: dict[str, str] = {}
        try:
            verified = _verify_payloads(zf, records, identity, skipped_plain=skipped_plain)
        except (OSError, ValueError, RuntimeError, sqlite3.Error, zipfile.BadZipFile) as exc:
            die(f"Backup archive validation failed; no files were restored: {exc}")

        selected_paths = {record["restore_path"] for record in selected}
        selected_verified = [record for record in verified if record["restore_path"] in selected_paths]
        for path in sorted(selected_paths & skipped_plain.keys()):
            print(f"Skipped {path}: {skipped_plain[path]}; original bytes remain in the archive.", file=sys.stderr)
            skipped.add(path)
        pre_restore_parent = _scope_directory(scope) / "pre-restore"
        pre_restore_dir = pre_restore_parent / (
            datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S%fZ")
            + f"-{uuid4().hex}"
        )
        if os.path.lexists(pre_restore_dir):
            die("Pre-restore rollback target already exists; refusing restore.")
        _ensure_private_directory(pre_restore_parent)
        if _is_link_or_reparse(pre_restore_dir):
            die("Pre-restore backup directory is linked; refusing restore.")
        _ensure_private_directory(pre_restore_dir)
        backed = 0
        try:
            for record in selected_verified:
                live = _restore_destination(artha_dir, record["restore_path"])
                if not live.is_file() or record["source_type"] == "local_db":
                    continue
                old_streams = _read_named_streams(live)
                dest_bak = pre_restore_dir.joinpath(
                    *record["restore_path"].split("/"),
                )
                if os.path.lexists(dest_bak):
                    raise ValueError(
                        f"rollback target collision: {record['restore_path']}",
                    )
                _ensure_private_directory(dest_bak.parent)
                shutil.copy2(live, dest_bak)
                for stream_name, stream_content in old_streams.items():
                    if not _is_os_managed_stream(stream_name):
                        _write_named_stream(dest_bak, stream_name, stream_content)
                backed += 1
        except (OSError, ValueError) as exc:
            die(f"Pre-restore protection failed; no files were restored: {exc}")
        if backed:
            log(
                f"PRE_RESTORE_BACKUP | files: {backed} | "
                f"dir: pre-restore/{pre_restore_dir.name}"
            )
            print(f"  Pre-restore backup: {backed} live file(s) saved to backups/pre-restore/")

        restored = 0
        for record in selected_verified:
            destination = _restore_destination(artha_dir, record["restore_path"])
            destination.parent.mkdir(parents=True, exist_ok=True)
            if _is_link_or_reparse(destination):
                print(f"  \u2717 WRITE FAILED: linked destination {record['restore_path']}")
                skipped.add(record["restore_path"])
                continue
            staged = None
            try:
                with _restore_writer_fence(
                    destination, database=record["source_type"] == "local_db",
                ):
                    if (not record["plaintext"] and destination.is_file()
                            and destination.stat().st_size > 0):
                        skipped.add(record["restore_path"])
                        continue
                    if record["source_type"] == "local_db" and destination.is_file():
                        rollback = pre_restore_dir.joinpath(
                            *record["restore_path"].split("/"),
                        )
                        if os.path.lexists(rollback):
                            raise ValueError(
                                f"rollback target collision: "
                                f"{record['restore_path']}",
                            )
                        _ensure_private_directory(rollback.parent)
                        _write_rollback_database(destination, rollback)
                    fd, staged_name = tempfile.mkstemp(
                        prefix=".artha-restore-", suffix=".tmp", dir=destination.parent,
                    )
                    staged = Path(staged_name)
                    content = (
                        record["ciphertext"]
                        if record["source_type"] == "state_encrypted"
                        else record["plaintext"]
                    )
                    if record["source_type"] == "local_db":
                        _validate_sqlite_image(content)
                    with os.fdopen(fd, "wb") as stream:
                        stream.write(content)
                        stream.flush()
                        os.fsync(stream.fileno())
                    for stream_name, stream_content in record["stream_values"].items():
                        if not _is_os_managed_stream(stream_name):
                            _write_named_stream(staged, stream_name, stream_content)
                    os.replace(staged, destination)
                    if record["source_type"] == "local_db":
                        for suffix in ("-wal", "-shm"):
                            Path(str(destination) + suffix).unlink(missing_ok=True)
            except (OSError, ValueError) as exc:
                if staged is not None:
                    staged.unlink(missing_ok=True)
                print(f"  \u2717 WRITE FAILED: {record['restore_path']}: {exc}")
                log(f"RESTORE_FAIL | zip: {zip_path.name} | file: {record['restore_path']} | reason: write_error")
                skipped.add(record["restore_path"])
                continue
            print(f"  \u2713 {record['restore_path']}")
            log(f"RESTORE_OK | zip: {zip_path.name} | file: {record['restore_path']} "
                f"| type: {record['source_type']} | streams: {len(record['streams'])}")
            restored += 1

    print()
    if skipped:
        if held_notice:
            print(held_notice)
        print(f"Restore incomplete: {', '.join(sorted(skipped))}")
        sys.exit(1)
    if held_notice:
        print(f"Restored {restored} file(s) from {zip_path.name} (version {version}).")
        print(held_notice)
    else:
        print(f"Restore complete: {restored} file(s) restored from {zip_path.name} (version {version}).")


# ---------------------------------------------------------------------------
# Public backup operations
# ---------------------------------------------------------------------------

def get_health_summary() -> tuple:
    """Return (snapshot_count, last_validate_iso, validation_errors) for vault health check."""
    manifest = _load_manifest()
    return (
        len(manifest.get("snapshots", {})),
        manifest.get("last_validate"),
        manifest.get("last_validate_errors", 0),
    )


def do_backup_status(scope: str = "combined-state-files") -> None:
    """Show GFS backup catalog: ZIP names, tier counts, and last validation date."""
    manifest      = _load_manifest(scope)
    snapshots     = manifest.get("snapshots", {})
    last_validate = manifest.get("last_validate")

    print("\u2501" * 60)
    print(f"VAULT BACKUP STATUS \u2014 {datetime.now().strftime('%Y-%m-%d %H:%M:%S')}")
    print("\u2501" * 60)

    if last_validate:
        try:
            last_dt    = datetime.fromisoformat(last_validate.replace("Z", "+00:00"))
            days_since = (datetime.now(timezone.utc) - last_dt).days
            if days_since <= 35:
                status = f"\u2713 {days_since}d ago"
            else:
                status = f"\u26a0 {days_since}d ago (overdue \u2014 run: backup.py validate)"
        except ValueError:
            status = last_validate
        print(f"  Last validation : {status}")
    else:
        print("  Last validation : \u26a0 NEVER \u2014 run: backup.py validate")

    print()
    if not snapshots:
        print("  No backups found. Run backup.py snapshot (or vault.py encrypt) to create the first backup.")
    else:
        for tier in reversed(GFS_RETENTION):
            tier_snaps = {k: v for k, v in snapshots.items() if v.get("tier") == tier}
            if not tier_snaps:
                continue
            print(f"  {tier.upper():<8}  {len(tier_snaps)} snapshot(s)")
            for key in sorted(tier_snaps, key=lambda k: tier_snaps[k].get("date", ""), reverse=True)[:3]:
                meta = tier_snaps[key]
                size_kb = meta.get("size", 0) / 1024
                print(f"            {meta['date']}  {Path(key).name:<30} {meta.get('file_count', '?')} files  {size_kb:.1f} KB")
            if len(tier_snaps) > 3:
                print(f"            \u2026 and {len(tier_snaps) - 3} older snapshot(s)")
    print("\u2501" * 60)


def do_validate_backup(
    domain:   "str | None" = None,
    date_str: "str | None" = None,
    registry: list | None = None,
    scope: str = "combined-state-files",
    *,
    _reported_opaque: frozenset[str] | set[str] = frozenset(),
) -> None:
    """Validate selected encrypted payloads entirely in memory."""
    backup_dir = _scope_directory(scope)
    if backup_dir.is_dir():
        try:
            with _publication_lock(scope):
                _reconcile_revisions_locked(scope, root=backup_dir)
        except (OSError, RuntimeError, ValueError) as exc:
            die(f"Revision recovery failed: {exc}")

    if not check_age_installed():
        die("'age' not installed.")
    privkey  = get_private_key()
    manifest = _load_manifest(scope)

    def fail_validation(message: str, reason: str) -> NoReturn:
        print(message)
        log(f"BACKUP_VALIDATE_FAIL | reason: {reason}")
        manifest["last_validate_errors"] = 1
        _save_manifest(manifest, scope)
        sys.exit(1)

    if not manifest.get("snapshots"):
        fail_validation(
            "No backups found. Run backup.py snapshot first to create initial backups.",
            "no_backups",
        )

    zip_key = _select_backup_zip(date_str, manifest)
    if not zip_key:
        print(f"No matching backup snapshot found (date={date_str!r}).")
        sys.exit(1)

    zip_path = backup_dir / zip_key

    # Verify outer ZIP checksum first
    expected_zip_sha256 = manifest["snapshots"][zip_key].get("sha256", "")
    if not expected_zip_sha256 or _file_sha256(zip_path) != expected_zip_sha256:
        fail_validation(
            f"  \u2717 ZIP CHECKSUM FAIL: {zip_key}",
            f"zip_checksum_missing_or_mismatch | zip: {zip_key}",
        )

    try:
        with zipfile.ZipFile(zip_path, "r") as zf:
            internal = json.loads(zf.read("manifest.json").decode("utf-8"),
                                  object_pairs_hook=_unique_json_pairs)
            version, records = _archive_records(
                zf, internal, manifest["snapshots"][zip_key],
            )
            opaque = _unregistered_backup_paths(_config["ARTHA_DIR"], records)
            if unreported := opaque - _reported_opaque:
                print(f"Opaque backup bytes only: {', '.join(sorted(unreported))}", file=sys.stderr)
            if registry is not None:
                expected = {entry["restore_path"] for entry in registry} - _unregistered_backup_paths(
                    _config["ARTHA_DIR"], registry,
                )
                actual = {record["restore_path"] for record in records} - opaque
                if expected != actual:
                    missing = sorted(expected - actual)
                    extra = sorted(actual - expected)
                    details = []
                    if missing:
                        details.append("missing=" + ",".join(missing))
                    if extra:
                        details.append("extra=" + ",".join(extra))
                    fail_validation(
                        f"  \u2717 MANIFEST COVERAGE FAIL: {zip_key}: {'; '.join(details)}",
                        f"inventory_mismatch | zip: {zip_key}",
                    )
            selected = records
            if domain:
                selected = [record for record in records if record["name"] == domain]
                if not selected:
                    print(f"No files for domain {domain!r} in {zip_key}.")
                    sys.exit(1)
            verified = _verify_payloads(zf, selected, privkey)
    except (OSError, UnicodeError, json.JSONDecodeError, ValueError, RuntimeError,
            KeyError, zipfile.BadZipFile, sqlite3.Error) as exc:
        fail_validation(
            f"  \u2717 BACKUP VALIDATION FAIL: {zip_key}: {exc}",
            f"archive_or_payload_invalid | zip: {zip_key}",
        )

    for record in verified:
        digest = record["data"]["sha256"]
        log(f"BACKUP_VALIDATE_OK | zip: {zip_key} | file: {record['restore_path']} "
            f"| type: {record['source_type']} | streams: {len(record['streams'])} | sha256: {digest[:16]}")
        print(f"  \u2713 {record['restore_path']} type={record['source_type']} "
              f"streams={len(record['streams'])} sha256={digest[:14]}...")

    if domain is None:
        manifest["last_validate"] = datetime.now(timezone.utc).isoformat(timespec="seconds")
        manifest.pop("last_validate_errors", None)
        _save_manifest(manifest, scope)
    print(f"Backup validation: \u2713 {len(verified)} file(s) valid  [{zip_key}]"
          f" (version {version})")


def do_restore(
    date_str:  "str | None" = None,
    domain:    "str | None" = None,
    dry_run:   bool = False,
    data_only: bool = False,
    confirm:   bool = False,
    scope: str = "combined-state-files",
) -> None:
    """Restore from the GFS backup catalog — finds the right ZIP automatically.

    backup.py restore [--date YYYY-MM-DD] [--domain DOMAIN] [--dry-run]
                      [--data-only] [--confirm]

    --data-only  Restore state files only (skip config files).  Use this when
                 Artha is already configured on the running system and you only
                 want to refresh personal data from the backup.
    --confirm    Required to actually write files (safety gate #7).
    """
    backup_dir = _scope_directory(scope)
    if dry_run:
        if _revision_paths(backup_dir)[0].exists() or any(
            path.is_file() for tier in GFS_RETENTION for path in (backup_dir / tier).glob("*.zip.prev")
        ):
            print("Restore dry run: would reconcile pending revision; no files changed.")
    elif backup_dir.is_dir():
        try:
            with _publication_lock(scope):
                _reconcile_revisions_locked(scope, root=backup_dir)
        except (OSError, RuntimeError, ValueError) as exc:
            print(f"Revision recovery skipped: {exc}; archive will be verified.", file=sys.stderr)
    manifest = _load_manifest(scope)

    if not manifest.get("snapshots"):
        print("No backups found. Run backup.py snapshot first to create initial backups.")
        return

    zip_key = _select_backup_zip(date_str, manifest)
    if not zip_key:
        print(f"No matching backup snapshot (date={date_str!r}).")
        sys.exit(1)

    zip_path = backup_dir / zip_key
    scope_label = "state only" if data_only else "state + config"
    print(f"Restoring from {zip_key} ({scope_label}) ...")
    _restore_from_zip(
        zip_path, domain, dry_run, data_only=data_only, confirm=confirm,
        expected_catalog=manifest["snapshots"][zip_key],
        scope=scope,
    )


def do_install(
    zip_path_str: str,
    dry_run:   bool = False,
    data_only: bool = False,
    confirm:   bool = False,
) -> None:
    """Restore from an explicit backup ZIP file — for cold-start on a new machine.

    backup.py install <path/to/YYYY-MM-DD.zip> [--dry-run] [--data-only] [--confirm]

    The ZIP is self-contained: it carries its own internal manifest with SHA-256
    checksums and restore paths for every file.  No catalog access needed.

    --data-only  Restore state files only (skip config files).
    --confirm    Required to actually write files (safety gate #7).
    """
    zip_path = Path(zip_path_str).expanduser().resolve()
    scope = "state only" if data_only else "state + config"
    print(f"Installing from backup: {zip_path.name} ({scope}) ...")
    _restore_from_zip(zip_path, domain=None, dry_run=dry_run, data_only=data_only, confirm=confirm)


# ---------------------------------------------------------------------------
# Key management
# ---------------------------------------------------------------------------

def do_export_key() -> None:
    """Print the age private key to stdout with security warnings.

    The age private key is the single point of failure — without it every
    backup ZIP is permanently unrecoverable. Export and store securely in a
    password manager or printed safe copy. Never commit or email this key.
    """
    import keyring as _kr
    key = _kr.get_password(_config["KC_SERVICE"], _config["KC_ACCOUNT"])
    if not key:
        die("No private key found in credential store.")
    print("=" * 60)
    print("\u26a0  AGE PRIVATE KEY \u2014 HANDLE WITH EXTREME CARE")
    print("=" * 60)
    print()
    print("Store this key securely (password manager, printed safe copy).")
    print("Anyone with this key can decrypt ALL your Artha state files.")
    print("Do NOT commit this to git, email it, or store it in cloud notes.")
    print()
    print(key)
    print()
    print("=" * 60)
    log("KEY_EXPORTED | action: private_key_displayed_to_stdout")

    # Record export timestamp in manifest for health check (#3)
    manifest = _load_manifest()
    manifest["last_key_export"] = datetime.now(timezone.utc).isoformat(timespec="seconds")
    _save_manifest(manifest)


def do_import_key() -> None:
    """Read an age private key from stdin and store in the credential store.

    Reads from stdin (not command-line argument) to avoid the key appearing
    in shell history.
    """
    import keyring as _kr
    svc  = _config["KC_SERVICE"]
    acct = _config["KC_ACCOUNT"]
    print("Paste your age private key (starts with AGE-SECRET-KEY-1...):")
    print("Press Enter, then Ctrl-D (macOS/Linux) or Ctrl-Z+Enter (Windows) when done.")
    key = sys.stdin.read().strip()
    if not key.startswith("AGE-SECRET-KEY-"):
        die("Invalid key format. Age private keys start with 'AGE-SECRET-KEY-'.")
    _kr.set_password(svc, acct, key)
    print(f"\u2713 Private key stored in credential store (service={svc}, account={acct}).")
    log("KEY_IMPORTED | action: private_key_stored_in_credential_store")


# ---------------------------------------------------------------------------
# Preflight delegation
# ---------------------------------------------------------------------------

def do_file_snapshot(file_path: Path) -> int:
    """Create a lightweight `.pre-write.bak` copy of a single file.

    Used by Step 8t (Ambient Intent Buffer) as a pre-write guard before
    materializing planning objects. The .bak file provides a one-step rollback
    if post-write YAML validation fails.

    Returns 0 on success, 1 on failure.
    Silently succeeds when the file does not yet exist (first write).
    """
    from catchup_core.vault import VaultError, _require_installed_ciphertext, checkout_relative_path

    root = Path(_config["ARTHA_DIR"]).resolve()
    source = file_path.resolve()
    try:
        relative = checkout_relative_path(Path(_config["ARTHA_DIR"]), file_path)
        if ((relative is not None and relative.parts[:1] == ("state",))
                or source.is_relative_to(root / "state")):
            if any(path.suffix.casefold() == ".age" for path in (file_path, source)):
                _require_installed_ciphertext(file_path)
        if source.is_relative_to(root / "state"):
            _require_registered_backup_entries(root, [{"restore_path": source.relative_to(root).as_posix()}])
    except (ValueError, VaultError) as exc:
        print(f"REFUSED: {exc}", file=sys.stderr)
        return 1
    if not file_path.exists():
        # First write to a new file — nothing to snapshot, not an error
        return 0
    bak_path = Path(str(file_path) + ".pre-write.bak")
    try:
        shutil.copy2(str(file_path), str(bak_path))
        log(f"FILE_SNAPSHOT | source: {file_path} | bak: {bak_path.name}")
        print(f"snapshot: {file_path.name} → {bak_path.name}")
        return 0
    except OSError as exc:
        log(f"FILE_SNAPSHOT_FAILED | source: {file_path} | error: {exc}")
        print(f"error: snapshot failed for {file_path}: {exc}", file=sys.stderr)
        return 1


def _do_preflight() -> None:
    """Check prerequisites for backup/restore by delegating to vault.py health.

    Delegates to `vault.py health` to avoid duplicating health-check logic.
    bkp-rst.md §4.8: testing this subprocess call is out of scope — covered by
    the test_help_output check that the subcommand appears in --help.
    """
    artha_dir = _config["ARTHA_DIR"]
    result = subprocess.run(
        [sys.executable, str(artha_dir / "scripts" / "vault.py"), "health"],
        capture_output=True, text=True, cwd=str(artha_dir),
        env={**os.environ, "ARTHA_NO_REEXEC": "1"},
    )
    print(result.stdout, end="")
    if result.stderr:
        print(result.stderr, end="", file=sys.stderr)
    sys.exit(result.returncode)


# ---------------------------------------------------------------------------
# CLI entry point
# ---------------------------------------------------------------------------

def main(argv: "list[str] | None" = None) -> None:
    """CLI entry point.

    Pass argv for programmatic/test invocation; None reads sys.argv.
    """
    parser = argparse.ArgumentParser(
        prog="backup.py",
        description="Artha GFS backup manager — archive, restore, validate, and manage state snapshots.",
    )
    sub = parser.add_subparsers(dest="command")

    # ── Archive operations ──
    snap = sub.add_parser("snapshot", help="Create a GFS backup snapshot now")
    snap.add_argument(
        "--tier",
        choices=GFS_RETENTION,
        help="Force a specific tier (default: auto from today's date)",
    )
    snap.add_argument("--personal", action="store_true")
    snap.add_argument("--run-id", help="Managed publication run identity")
    snap.add_argument("--attempt", type=int, help="Managed publication attempt")
    snap.add_argument("--coverage", type=Path, help="Private managed run Coverage store")

    status = sub.add_parser("status", help="Show backup catalog and validation status")
    status.add_argument("--personal", action="store_true")

    val = sub.add_parser(
        "validate",
        help="Validate backup integrity and exact current registry coverage",
    )
    val.add_argument("--domain", help="Validate one domain only")
    val.add_argument("--date", help="Validate a specific date (YYYY-MM-DD)")
    val.add_argument("--personal", action="store_true")

    # ── Restore operations ──
    rst = sub.add_parser("restore", help="Restore from GFS backup catalog")
    rst.add_argument("--domain", help="Restore one domain only")
    rst.add_argument("--date", help="Restore a specific date (YYYY-MM-DD)")
    rst.add_argument("--dry-run", action="store_true", help="Preview without writing files")
    rst.add_argument("--data-only", action="store_true", help="Restore state files only (skip config)")
    rst.add_argument("--confirm", action="store_true", help="Required to actually write files (safety gate)")
    rst.add_argument("--personal", action="store_true")

    inst = sub.add_parser("install", help="Restore from an explicit backup ZIP file")
    inst.add_argument("zipfile", help="Path to the backup ZIP file")
    inst.add_argument("--dry-run", action="store_true", help="Preview without writing files")
    inst.add_argument("--data-only", action="store_true", help="Restore state files only (skip config)")
    inst.add_argument("--confirm", action="store_true", help="Required to actually write files (safety gate)")

    # ── Single-file snapshot ──
    fs = sub.add_parser(
        "file-snapshot",
        help="Copy a single file to <file>.pre-write.bak (pre-write guard for Step 8t)",
    )
    fs.add_argument("file", help="Path to the file to snapshot")

    # ── Key management ──
    sub.add_parser("export-key", help="Display the age private key (for secure backup)")
    sub.add_parser("import-key", help="Store an age private key in the credential store")

    # ── Diagnostics ──
    sub.add_parser("preflight", help="Check prerequisites (delegates to vault.py health)")

    args = parser.parse_args(argv)
    scope = (
        "personal-state-files"
        if getattr(args, "personal", False)
        else "combined-state-files"
    )

    if args.command == "snapshot":
        try:
            registry = (
                load_backup_registry()
                if scope == "combined-state-files"
                else load_backup_registry(scope=scope)
            )
        except ValueError as exc:
            die(f"Backup refused: {exc}")
        today, warning = _backup_date(datetime.now(timezone.utc))
        if warning:
            print(f"GFS backup: {warning}", file=sys.stderr)
        count = backup_snapshot(registry, today=today, tier=args.tier, scope=scope,
                                run_id=args.run_id)
        if count == BACKUP_DEFERRED:
            raise SystemExit(BACKUP_SKIPPED_EXIT)
        if count == 0:
            die("Snapshot failed — no files archived.")
    elif args.command == "status":
        do_backup_status(scope=scope)
    elif args.command == "validate":
        try:
            registry = load_backup_registry(scope=scope)
        except ValueError as exc:
            die(f"Backup validation refused: {exc}")
        do_validate_backup(
            domain=args.domain,
            date_str=args.date,
            registry=registry,
            scope=scope,
        )
    elif args.command == "restore":
        do_restore(
            date_str=args.date, domain=args.domain,
            dry_run=args.dry_run, data_only=args.data_only,
            confirm=args.confirm, scope=scope,
        )
    elif args.command == "install":
        do_install(args.zipfile, dry_run=args.dry_run, data_only=args.data_only,
                   confirm=args.confirm)
    elif args.command == "file-snapshot":
        sys.exit(do_file_snapshot(Path(args.file)))
    elif args.command == "export-key":
        do_export_key()
    elif args.command == "import-key":
        do_import_key()
    elif args.command == "preflight":
        _do_preflight()
    else:
        parser.print_help()
        sys.exit(1)


# ---------------------------------------------------------------------------
# Public API
# ---------------------------------------------------------------------------

__all__ = [
    # Config (backup-specific entries are stored in foundation._config)
    "BACKUP_DIR", "BACKUP_MANIFEST",
    # Registry
    "load_backup_registry",
    # Core operations
    "backup_snapshot", "get_health_summary",
    # User-facing commands
    "do_backup_status", "do_validate_backup", "do_restore", "do_install",
    # Key management
    "do_export_key", "do_import_key",
]


if __name__ == "__main__":
    main()
