#!/usr/bin/env python3
"""
vault.py — Artha sensitive state encrypt/decrypt helper (cross-platform)
========================================================================
Python replacement for vault.sh — works on macOS, Windows, and Linux.
Uses `keyring` for credential storage and `age` CLI for encryption.

Usage:
  python scripts/vault.py read X    — decrypt one domain into memory
  python scripts/vault.py write X --expected-revision REV — encrypt from stdin
  python scripts/vault.py decrypt   — legacy bulk decrypt; refused in cloud-synced workspaces
  python scripts/vault.py encrypt   — encrypt all .md back to .age and remove plaintext
  python scripts/vault.py status    — show current encryption state
  python scripts/vault.py health    — exit 0 if vault is healthy; exit 1 otherwise

Stale lock handling:
  Same-host stale markers may enter verified recovery. Foreign-host markers are
  never PID-probed, deleted or auto-encrypted.

Security model:
  - Private key lives in system credential store (macOS Keychain / Windows Credential Manager)
    (service: age-key, account: artha)
  - Public key is read from user_profile.yaml → encryption.age_recipient
  - Lock file .artha-decrypted signals an active session

Ref: TS §8.5, T-1A.1.3
"""

from __future__ import annotations

# Auto-relaunch inside the Artha venv if not already running there
import sys, os as _os
if __name__ == "__main__" and any(arg in sys.argv for arg in ("status", "health")):
    sys.dont_write_bytecode = True
_scripts_dir = _os.path.dirname(_os.path.abspath(__file__))
_artha_dir   = _os.path.dirname(_scripts_dir)  # project root (parent of scripts/)
if _scripts_dir not in sys.path:
    sys.path.insert(0, _scripts_dir)
if _artha_dir not in sys.path:
    sys.path.insert(0, _artha_dir)
from _bootstrap import reexec_in_venv
reexec_in_venv()

import atexit
import hashlib
import json
import os
import re
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

import keyring

from catchup_core.vault import (
    _require_installed_ciphertext, checkout_relative_path, has_state_registry_context, require_registered_ciphertext,
)

# ---------------------------------------------------------------------------
# DEBT-001: Re-entrancy guard for cleanup handlers
# Prevents double-encrypt if both atexit and signal handler fire (e.g. SIGTERM
# received during normal shutdown).  Module-level singleton — set to True
# before encrypting, checked at handler entry.
# ---------------------------------------------------------------------------
_ENCRYPTING: bool = False

# Advisory lock support (POSIX: fcntl, Windows: msvcrt)
try:
    import fcntl as _fcntl
except ImportError:
    _fcntl = None  # type: ignore[assignment]
try:
    import msvcrt as _msvcrt
except ImportError:
    _msvcrt = None  # type: ignore[assignment]

# ---------------------------------------------------------------------------
# Foundation — shared constants, logging, and cryptographic primitives
# ---------------------------------------------------------------------------

from foundation import (
    _config,
    ARTHA_DIR, STATE_DIR, CONFIG_DIR, AUDIT_LOG, LOCK_FILE,
    SENSITIVE_FILES, KC_SERVICE, KC_ACCOUNT, STALE_THRESHOLD, LOCK_TTL,
    log, die,
    get_private_key, get_public_key,
    check_age_installed, get_age_bin, age_decrypt, age_encrypt,
    _normalize_sensitive_files,
)

_IMPORTED_ARTHA_DIR = ARTHA_DIR

# Transparent first-run encryption setup (Part VII — auto_vault).
# Graceful fallback if lib not importable during bootstrapping.
try:
    from lib.auto_vault import ensure_encryption_ready as _ensure_encryption_ready
except ImportError:
    def _ensure_encryption_ready() -> bool:  # type: ignore[misc]
        return True


def _iter_sensitive_files(*, include_missing=False):
    """Yield (domain, extension, plain_path, age_path) for each sensitive file.

    Handles both the new tuple format and legacy plain-string format from
    SENSITIVE_FILES.  This is the single canonical iteration helper — all
    vault loops MUST use this instead of building paths directly.
    """
    state_dir = _config["STATE_DIR"]
    root = Path(_config["ARTHA_DIR"])
    from catchup_core.vault import registered_ciphertexts

    relative_state = checkout_relative_path(root, state_dir)
    registered = (
        {path.relative_to(root).as_posix() for path in registered_ciphertexts(root)}
        if has_state_registry_context(root) and relative_state is not None
        and relative_state.parts[:1] == ("state",)
        else None
    )

    for domain, ext in _normalize_sensitive_files(_config["SENSITIVE_FILES"]):
        plain_file = state_dir / f"{domain}{ext}"
        age_file   = state_dir / f"{domain}{ext}.age"
        if registered is not None:
            relative = relative_state / f"{domain}{ext}.age"
            if relative.as_posix() not in registered:
                if not include_missing or plain_file.exists() or age_file.exists():
                    continue
            elif age_file.resolve().as_posix() != (root.resolve() / relative).as_posix():
                from catchup_core.vault import VaultError

                if not include_missing:
                    raise VaultError(f"{relative.as_posix()}: linked encrypted State File.")
                print(f"  [REFUSED] {relative.as_posix()}: linked encrypted State File")
                continue
        yield domain, ext, plain_file, age_file


# ---------------------------------------------------------------------------
# Lock file management
# ---------------------------------------------------------------------------

def _read_lock_data() -> dict:
    """Read JSON lock data from LOCK_FILE.  Returns {} on read/parse errors
    (handles legacy empty lock files created by vault.sh and older vault.py)."""
    try:
        content = LOCK_FILE.read_text(encoding="utf-8").strip()
        if content:
            return json.loads(content)
    except (OSError, json.JSONDecodeError):
        pass
    return {}


def _lock_host(lock_data: dict | None = None) -> tuple[str, str]:
    """Return marker host and local host without probing a PID."""
    from lib.light_mode import host_id

    data = lock_data if lock_data is not None else _read_lock_data()
    marker = str(data.get("machine") or data.get("host") or "")
    return (host_id(marker) if marker else "", host_id())


def _pid_running(pid: int) -> bool:
    """Return True if a process with *pid* is currently running on this machine.
    Uses POSIX os.kill(pid, 0) on Unix; falls back to subprocess on Windows."""
    if pid <= 0:
        return False
    try:
        if os.name == "nt":
            # Windows: use tasklist to check if PID exists
            result = subprocess.run(
                ["tasklist", "/FI", f"PID eq {pid}", "/NH"],
                capture_output=True, text=True,
            )
            return str(pid) in result.stdout
        else:
            # POSIX: signal 0 tests existence without sending a real signal
            os.kill(pid, 0)
            return True
    except (OSError, ProcessLookupError, PermissionError):
        # ProcessLookupError: process does not exist
        # PermissionError: process exists but not owned by us — still running
        return not isinstance(sys.exc_info()[1], (ProcessLookupError,))


def check_lock_state() -> int:
    """Check for active or stale session lock file.

    Returns:
        0 — no lock (proceed normally)
        1 — stale lock (auto-cleared; proceed with warning)
        2 — active lock (halt — another session is running)

    Staleness criteria (OR):
        a) Lock is older than LOCK_TTL (30 min) regardless of PID status.
        b) Lock is older than STALE_THRESHOLD (5 min) AND the locking PID
           is no longer running.
    """
    if not LOCK_FILE.exists():
        return 0

    lock_data  = _read_lock_data()
    lock_mtime = os.path.getmtime(LOCK_FILE)
    now        = time.time()
    lock_age   = int(now - lock_mtime)
    lock_age_m = lock_age // 60
    pid        = lock_data.get("pid", 0)
    marker_host, current_host = _lock_host(lock_data)
    if marker_host and marker_host != current_host:
        print(
            f"⛔ vault.py: Session marker belongs to host {marker_host} "
            f"(this host is {current_host}); its PID was not probed and the marker was not changed.",
        )
        log(f"DECRYPT_BLOCKED | reason: foreign_host | host: {marker_host} | age: {lock_age_m}m")
        return 2

    # Hard TTL: 30 min — stale regardless of PID
    hard_stale = lock_age > LOCK_TTL
    # Soft TTL: 5 min — stale IF the locking PID is no longer alive
    soft_stale = lock_age > STALE_THRESHOLD and pid > 0 and not _pid_running(pid)
    # Legacy empty lock (no JSON): treat as stale after STALE_THRESHOLD
    legacy_stale = lock_age > STALE_THRESHOLD and pid == 0

    if hard_stale or soft_stale or legacy_stale:
        reason = "hard TTL" if hard_stale else ("PID not running" if soft_stale else "legacy lock")
        print(f"  ⚠ Stale lock file detected (age: {lock_age_m}m, reason: {reason}).")
        print("  Previous session exited uncleanly. Attempting verified recovery.")
        if pid:
            print(f"  (locking PID was {pid})")
        # Re-encrypt before recovery, but never discard the lock or old ciphertext
        # if the same-operation recovery cannot be verified.
        try:
            print("  Attempting re-encryption of any plaintext domain files before clearing lock...")
            do_encrypt()
            if LOCK_FILE.exists():
                raise RuntimeError("re-encryption did not complete lock publication")
            print("  Re-encryption complete; lock removed by the verified encrypt path.")
        except BaseException as _enc_exc:  # noqa: BLE001 — preserve the lock on every failure
            print(
                f"  ⛔ Re-encryption failed: {_enc_exc} — preserving lock, plaintext and old ciphertext.",
                file=sys.stderr,
            )
            log(
                f"STALE_LOCK_RECOVERY_FAILED | age: {lock_age_m}m | reason: {reason} "
                f"| pid: {pid} | action: preserved"
            )
            return 2
        log(f"STALE_LOCK_RECOVERED | age: {lock_age_m}m | reason: {reason} | pid: {pid}")
        return 1

    # Active lock
    pid_str = f", locking PID: {pid}" if pid else ""
    print(f"⛔ vault.py: Active session lock detected (age: {lock_age_m}m{pid_str}).")
    print("  Another catch-up session may be in progress.")
    print("  Halt: running a duplicate session could corrupt state.")
    if (not marker_host or marker_host == current_host) and pid and _pid_running(pid):
        print(f"  Process {pid} is still running.")
    elif pid:
        print(f"  Process {pid} is no longer running — lock may be stale.")
        print(f"  To force-clear: python scripts/vault.py release-lock")
    else:
        print(f"  To force-clear: python scripts/vault.py release-lock")
    log(f"DECRYPT_BLOCKED | reason: active_lock | age: {lock_age_m}m | pid: {pid}")
    return 2


def do_release_lock(force: bool = True, expected_host: str | None = None) -> None:
    """Force-clear a stale session lock file (manual recovery command).

    Used when a previous catch-up session crashed while holding the lock,
    leaving a lock file whose owning PID is no longer running.

    Writes an audit log entry and exits 0 on success, 1 if no lock exists.
    """
    if not LOCK_FILE.exists():
        print("vault.py release-lock: No lock file present — nothing to clear.")
        sys.exit(0)

    lock_data  = _read_lock_data()
    lock_mtime = os.path.getmtime(LOCK_FILE)
    lock_age_m = int((time.time() - lock_mtime) / 60)
    pid        = lock_data.get("pid", 0)
    ts         = lock_data.get("timestamp", "unknown")
    marker_host, current_host = _lock_host(lock_data)
    if marker_host and marker_host != current_host and expected_host != marker_host:
        print(
            f"vault.py release-lock: marker belongs to {marker_host}, not {current_host}. "
            "Use `release-lock --host <exact-host>` from an owner terminal after inspection.",
            file=sys.stderr,
        )
        sys.exit(2)

    if (not marker_host or marker_host == current_host) and pid and _pid_running(pid):
        print(f"WARNING: Process {pid} (started {ts}) is still running.")
        print("  Releasing the lock while a live session is active could corrupt state.")
        print("  Only proceed if you are certain that session is defunct.")
        if not force:
            print("  Re-run with release-lock to confirm force-release.")
            sys.exit(1)

    print(f"Releasing vault lock (age: {lock_age_m}m, pid: {pid}, ts: {ts}) ...")
    LOCK_FILE.unlink(missing_ok=True)
    log(f"LOCK_RELEASED | manual | age: {lock_age_m}m | pid: {pid} | ts: {ts}")
    print("vault.py release-lock: Lock cleared. State files remain in current form.")
    print("  If catch-up data was being written, verify state files before proceeding.")
    sys.exit(0)


# ---------------------------------------------------------------------------
# Store private key in OS credential store
# ---------------------------------------------------------------------------

def do_store_key(keyfile: str) -> None:
    """Read an age private key from a file and store it in the OS credential store.

    Simplifies Step 4 of the quickstart:
      python scripts/vault.py store-key ~/age-key.txt
    """
    path = Path(os.path.expanduser(keyfile))
    if not path.exists():
        print(f"Error: key file not found: {path}", file=sys.stderr)
        sys.exit(1)
    try:
        key = path.read_text(encoding="utf-8").strip()
    except OSError as exc:
        print(f"Error reading key file: {exc}", file=sys.stderr)
        sys.exit(1)
    if not key:
        print("Error: key file is empty.", file=sys.stderr)
        sys.exit(1)
    try:
        keyring.set_password(KC_SERVICE, KC_ACCOUNT, key)
    except Exception as exc:
        print(f"Error storing key in credential store: {exc}", file=sys.stderr)
        sys.exit(1)
    log(f"STORE_KEY | keyfile: {path.name}")
    print(f"Key stored in credential store ({KC_SERVICE}/{KC_ACCOUNT}) ✓")
    print("You may now delete the key file:  rm " + str(path))


# ---------------------------------------------------------------------------
# Session-level backup helper — restore from GFS when live .age is corrupt
# ---------------------------------------------------------------------------

def _restore_bak(plain_file: Path, domain: str, reason: str) -> bool:
    """Restore .bak to plain_file if valid.  Returns True if restore succeeded.

    Guards against restoring a corrupt or partial backup by checking:
      - the .bak file exists
      - the .bak is non-empty
      - the .bak begins with YAML frontmatter ('---')
    If any check fails the failure is audit-logged and the function returns False
    so the caller can still count the error correctly.
    """
    bak = Path(str(plain_file) + ".bak")
    if not bak.exists():
        log(f"INTEGRITY_RESTORE_FAILED | file: {domain}.md | reason: {reason} | detail: no_backup")
        print(f"  WARNING: No backup available for {domain}.md — original .age file is intact",
              file=sys.stderr)
        return False
    if bak.stat().st_size == 0:
        log(f"INTEGRITY_RESTORE_FAILED | file: {domain}.md | reason: {reason} | detail: backup_empty")
        print(f"  WARNING: Backup for {domain}.md is empty — skipping restore", file=sys.stderr)
        return False
    try:
        backup_text = bak.read_text(encoding="utf-8", errors="replace")
        from lib.state_frontmatter import FrontmatterError, split_frontmatter
        try:
            parts = split_frontmatter(backup_text)
        except FrontmatterError:
            parts = None
        if domain != "audit" and parts is None:
            log(f"INTEGRITY_RESTORE_FAILED | file: {domain}.md | reason: {reason} | detail: backup_invalid_yaml")
            print(f"  WARNING: Backup for {domain}.md has invalid YAML — skipping restore", file=sys.stderr)
            return False
    except OSError as exc:
        log(f"INTEGRITY_RESTORE_FAILED | file: {domain}.md | reason: {reason} | detail: unreadable ({exc})")
        print(f"  WARNING: Cannot read backup for {domain}.md: {exc}", file=sys.stderr)
        return False
    shutil.move(str(bak), str(plain_file))
    log(f"INTEGRITY_RESTORE | file: {domain}.md | reason: {reason} | layer: 1")
    return True


def is_integrity_safe(plain_file: Path, age_file: Path) -> bool:
    """
    Net-Negative Write Guard (TS §8.5.1):
    Prevent data loss by checking if the new plaintext is significantly
    smaller than the existing encrypted version.
    Returns True if safe, False if potentially corrupted/truncated.

    RD-27: Per-domain thresholds read from config/guardrails.yaml
    (net_negative_write_guard.domain_thresholds). Domains like finance
    and health may have lower thresholds (e.g., 0.6) to reduce false positives
    for legitimate summarization.

    Override: set ARTHA_FORCE_SHRINK=1 (all domains) or
    ARTHA_FORCE_SHRINK=<domain> to accept a legitimate shrink.
    The old .age is pinned to .age.pre-shrink for recovery (#5).
    """
    if not age_file.exists():
        return True # New file, no baseline to compare

    new_size = plain_file.stat().st_size
    # age files have header/metadata, so they are slightly larger than plaintext.
    # We estimate based on file size. If new plaintext is < threshold of current .age,
    # it might be a truncated write unless confirmed by user.
    old_size = age_file.stat().st_size
    domain = plain_file.stem  # e.g. "finance"

    # RD-27: Read per-domain threshold from guardrails.yaml; fall back to 0.8
    threshold = 0.8
    try:
        import yaml as _yaml  # noqa: PLC0415
        _guardrails_path = CONFIG_DIR / "guardrails.yaml"
        if _guardrails_path.exists():
            _gr = _yaml.safe_load(_guardrails_path.read_text(encoding="utf-8")) or {}
            _wr = _gr.get("net_negative_write_guard", {})
            threshold = float(
                _wr.get("domain_thresholds", {}).get(domain)
                or _wr.get("default_threshold", 0.8)
            )
    except Exception:
        threshold = 0.8

    if new_size < (old_size * threshold):
        print(f"  ⚠ INTEGRITY ALERT: {plain_file.name} is significantly smaller than previous version.")
        print(f"    New size: {new_size} bytes | Old size: {old_size} bytes | Threshold: {threshold:.0%}")

        # Check for explicit override via environment variable
        force = os.environ.get("ARTHA_FORCE_SHRINK", "").strip()
        if force and (force == "1" or force == domain):
            pre_shrink = Path(str(age_file) + ".pre-shrink")
            if not pre_shrink.exists():
                shutil.copy2(str(age_file), str(pre_shrink))
            log(f"INTEGRITY_OVERRIDE | file: {domain}.md | new_size: {new_size} | old_size: {old_size} | pinned: {pre_shrink.name}")
            print(f"    Override accepted (ARTHA_FORCE_SHRINK). Old .age pinned to {pre_shrink.name}")
            return True

        print(f"    To override: ARTHA_FORCE_SHRINK=1 python scripts/vault.py encrypt")
        return False
    
    return True


# Re-export for backward compat and local use
from foundation import is_valid_age_file as _is_valid_age_file


# ---------------------------------------------------------------------------
# Advisory file lock — prevents concurrent vault operations (#10)
# ---------------------------------------------------------------------------

_op_lock_fd = None
_op_fence = None
_op_lock_owner = threading.local()


def _operation_lock_path() -> Path:
    from lib.local_paths import local_dir
    return local_dir() / "vault-operation.lock"


def _acquire_op_lock() -> bool:
    """Acquire OS-level advisory lock. Returns True if acquired.

    Uses fcntl.flock() on POSIX or msvcrt.locking() on Windows.
    The lock is automatically released when the file descriptor is closed
    (including on process exit or crash).
    """
    global _op_lock_fd, _op_fence
    depth = getattr(_op_lock_owner, "depth", 0)
    if depth:
        _op_lock_owner.depth = depth + 1
        return True
    lock_path = _operation_lock_path()
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    # Share the installation fence so a full-state checkpoint never captures a half-encrypted State File set.
    from contextlib import ExitStack  # noqa: PLC0415
    from catchup_core.session_lock import (  # noqa: PLC0415
        SessionBusy, default_installation_dir, installation_fence,
    )
    fence = ExitStack()
    try:
        fence.enter_context(installation_fence(default_installation_dir()))
    except (SessionBusy, OSError):
        return False
    try:
        fd = open(lock_path, "w")
        if _msvcrt is not None:
            _msvcrt.locking(fd.fileno(), _msvcrt.LK_NBLCK, 1)
        elif _fcntl is not None:
            _fcntl.flock(fd, _fcntl.LOCK_EX | _fcntl.LOCK_NB)
        else:
            # No advisory lock support — proceed without lock
            fd.close()
            _op_fence = fence
            _op_lock_owner.depth = 1
            return True
        _op_lock_fd = fd
        _op_fence = fence
        _op_lock_owner.depth = 1
        return True
    except (IOError, OSError):
        try:
            fd.close()
        except Exception:
            pass
        fence.close()
        return False


def _release_op_lock() -> None:
    """Release the advisory file lock."""
    global _op_lock_fd, _op_fence
    depth = getattr(_op_lock_owner, "depth", 0)
    if depth > 1:
        _op_lock_owner.depth = depth - 1
        return
    if depth == 1:
        _op_lock_owner.depth = 0
    if _op_lock_fd is not None:
        try:
            _op_lock_fd.close()
        except Exception:
            pass
        _op_lock_fd = None
    if _op_fence is not None:
        _op_fence.close()
        _op_fence = None


def _with_op_lock(func):
    """Decorator: acquire advisory lock before func, release after (even on exception)."""
    def wrapper(*args, **kwargs):
        if not _acquire_op_lock():
            print("\u26d4 Another vault operation is in progress. Aborting.", file=sys.stderr)
            log("OP_BLOCKED | reason: advisory_lock_held")
            sys.exit(1)
        try:
            return func(*args, **kwargs)
        finally:
            _release_op_lock()
    wrapper.__name__ = func.__name__
    wrapper.__doc__ = func.__doc__
    return wrapper


def _check_stale_lock() -> int:
    """Watchdog entry point; preserves active locks and uses verified stale recovery."""
    return check_lock_state()


# ---------------------------------------------------------------------------
# Sync-fence check — detect cloud sync in flight (#2)
# ---------------------------------------------------------------------------

_CLOUD_SYNC_MARKERS = ("CloudStorage", "OneDrive", "Dropbox", "Google Drive", "iCloud")


def _is_cloud_synced() -> bool:
    """Return True when the workspace is actually inside a known cloud-sync root."""
    workspace = Path(_config["ARTHA_DIR"]).expanduser().resolve()
    home = Path.home().resolve()
    roots = [
        home / "OneDrive",
        home / "Dropbox",
        home / "Library" / "CloudStorage",
        home / "Library" / "Mobile Documents",
        home / "Google Drive",
        home / "iCloud",
    ]
    roots.extend(
        Path(value).expanduser().resolve()
        for name in ("OneDrive", "OneDriveConsumer", "OneDriveCommercial")
        if (value := os.environ.get(name))
    )
    return (
        any(workspace == root or workspace.is_relative_to(root) for root in roots)
        or any(marker in workspace.parts for marker in _CLOUD_SYNC_MARKERS)
        or any(
            marker in workspace.as_posix()
            for marker in ("OneDrive -", "OneDriveCommercial", "OneDriveConsumer")
        )
    )


def _check_sync_fence() -> bool:
    """Wait until cloud-synced .age files are quiescent before decrypt.

    RD-06: Replaces the 2-second fixed sleep with a quiescence detection loop
    that polls mtime stability. Returns True if quiescent (safe to decrypt),
    False if the timeout elapses before stability is reached (warn but proceed).

    No-op (returns True immediately) for non-cloud-synced workspaces.
    """
    if not _is_cloud_synced():
        return True

    def _snapshot() -> dict[str, float]:
        return {
            str(age_f): age_f.stat().st_mtime
            for _, _, _, age_f in _iter_sensitive_files()
            if age_f.exists()
        }

    current = _snapshot()
    if not current:
        return True  # no .age files — nothing to fence

    timeout_sec = int(os.environ.get("ARTHA_SYNC_FENCE_TIMEOUT", "45"))
    poll_interval = 2    # seconds between samples
    stable_target = 3    # consecutive identical snapshots = quiescent
    stable_count = 0
    deadline = time.monotonic() + timeout_sec

    while time.monotonic() < deadline:
        time.sleep(poll_interval)
        new = _snapshot()
        if new == current:
            stable_count += 1
            if stable_count >= stable_target:
                return True  # quiescent — safe to proceed
        else:
            stable_count = 0
            current = new

    # Timed out — log and proceed (best-effort; don't block decrypt)
    try:
        import datetime as _dt
        ts = _dt.datetime.now(_dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        AUDIT_LOG.parent.mkdir(parents=True, exist_ok=True)
        with AUDIT_LOG.open("a", encoding="utf-8") as _af:
            _af.write(
                f"\nSYNC_FENCE_TIMEOUT: {ts} | "
                f"timeout_sec={timeout_sec} | "
                f"files_monitored={len(current)}\n"
            )
    except OSError:
        pass
    print(
        f"[VAULT-WARN] OneDrive sync appears incomplete after {timeout_sec}s. "
        "Proceeding — decrypt may fail if sync is in-flight. "
        "Re-run the read or write if errors occur.",
        file=sys.stderr,
    )
    return False


# ---------------------------------------------------------------------------
# RD-35 Phase 1: OneDrive selective-sync exclusion preflight
# ---------------------------------------------------------------------------

def _verify_sync_exclusion(path) -> bool:
    """Return True if *path* has OneDrive selective-sync exclusion set (macOS).

    Uses xattr to check for ``com.microsoft.OneDrive-Selective-Sync``.
    Returns False on any error or if the attribute is absent.
    Always returns True on non-macOS platforms (nothing to check).
    """
    import platform
    if platform.system() != "Darwin":
        return True  # Not macOS — no xattr check possible
    try:
        import subprocess
        result = subprocess.run(
            ["xattr", "-p", "com.microsoft.OneDrive-Selective-Sync", str(path)],
            capture_output=True,
            timeout=5,
        )
        return result.returncode == 0
    except Exception:
        return False  # conservative: assume not excluded


def _warn_if_sync_not_excluded(state_dir) -> None:
    """Emit a warning if state/ is not protected from OneDrive sync.

    Non-blocking — we warn but do not abort the decrypt. This follows Phase 1
    of the RD-35 fix: surface the configuration gap without breaking existing
    workflows. Phase 2 (moving plaintext out of state/) requires an ADR.
    """
    if not _verify_sync_exclusion(state_dir):
        print(
            "[VAULT-WARN] state/ does not have OneDrive selective-sync exclusion set. "
            "Decrypted sensitive files may sync to the cloud during the decrypt window. "
            "Run setup.sh to configure selective sync exclusion on state/.",
            file=sys.stderr,
        )
        log("VAULT_SYNC_EXCLUSION_MISSING | path: state/ | risk: cloud_sync_window")


# ---------------------------------------------------------------------------
# Encrypt failure lockdown — restrict permissions on exposed plaintext (#9)
# ---------------------------------------------------------------------------

def _lockdown_plaintext() -> None:
    """Remove read permissions on remaining plaintext files after encrypt failure.

    Prevents Spotlight indexing, cloud sync, and casual access while the user
    fixes the encrypt issue. Permissions are restored on next successful decrypt.
    """
    locked = 0
    for _domain, _ext, plain, _age in _iter_sensitive_files():
        if plain.exists():
            try:
                if os.name != "nt":
                    os.chmod(plain, 0o000)
                else:
                    # Windows: set hidden + system attributes
                    subprocess.run(
                        ["attrib", "+H", "+S", str(plain)],
                        capture_output=True, timeout=5,
                    )
                locked += 1
            except OSError:
                pass
    if locked:
        log(f"LOCKDOWN | files_locked: {locked}")
        print(f"  \u26a0 {locked} plaintext file(s) locked down (permissions removed).")
        print(f"    Fix the encrypt issue, then re-run: python scripts/vault.py encrypt")


def _unlock_plaintext() -> None:
    """Restore read/write permissions on plaintext files (called at decrypt start)."""
    for _domain, _ext, plain, _age in _iter_sensitive_files():
        if plain.exists():
            try:
                if os.name != "nt":
                    os.chmod(plain, 0o600)
                else:
                    subprocess.run(
                        ["attrib", "-H", "-S", str(plain)],
                        capture_output=True, timeout=5,
                    )
            except OSError:
                pass


def _quarantine_file(file_path: Path, domain: str, reason: str) -> None:
    """Move a corrupt file to state/.quarantine/ for manual inspection."""
    quarantine_dir = file_path.parent / ".quarantine"
    quarantine_dir.mkdir(exist_ok=True)
    ts = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S")
    dest = quarantine_dir / f"{file_path.name}.{ts}"
    shutil.move(str(file_path), str(dest))
    log(f"QUARANTINE | file: {domain} | reason: {reason} | dest: {dest.name}")
    print(f"  ⚠ Quarantined corrupt file: {file_path.name} → .quarantine/{dest.name}")


# ---------------------------------------------------------------------------
# Decrypt
# ---------------------------------------------------------------------------

@_with_op_lock
def do_decrypt() -> None:
    """Decrypt all sensitive .age files to plaintext .md.

    Corrupt .age files (invalid header / tiny stubs) are quarantined and
    skipped — they do not block decryption of healthy files.
    """
    if _is_cloud_synced():
        die(
            "bulk vault decrypt is refused inside a cloud-synced workspace; "
            "use `vault.py read` and `vault.py write` for in-memory access"
        )
    if has_state_registry_context(ARTHA_DIR):
        from catchup_core.vault import unregistered_ciphertexts

        unknown = unregistered_ciphertexts(ARTHA_DIR)
        if unknown:
            names = ", ".join(path.relative_to(ARTHA_DIR).as_posix() for path in unknown)
            print(f"Skipped unregistered encrypted State Files: {names}", file=sys.stderr)
    _ensure_encryption_ready()  # transparent first-run setup (Part VII)
    if not check_age_installed():
        die("'age' encryption tool not found. Install it:\n"
            "  macOS: brew install age\n"
            "  Windows: winget install FiloSottile.age  (or scoop install age)")

    lock_state = check_lock_state()
    if lock_state == 2:
        sys.exit(1)

    # Sync-fence: detect cloud sync in flight before touching .age files (#2)
    if not _check_sync_fence():
        print("  ⚠ Cloud sync in progress — .age file(s) changed during fence check.", file=sys.stderr)
        print("    Wait for sync to complete and retry.", file=sys.stderr)
        log("SYNC_FENCE_FAILED | reason: mtime_changed_during_fence")
        sys.exit(1)

    # RD-35 Phase 1: warn if state/ is not excluded from OneDrive sync
    _warn_if_sync_not_excluded(_config["STATE_DIR"])

    # Restore permissions if a prior encrypt failure locked down plaintext (#9)
    _unlock_plaintext()

    privkey = get_private_key()
    errors = 0
    quarantined = 0

    for domain, ext, plain_file, age_file in _iter_sensitive_files():
        filename = f"{domain}{ext}"
        age_filename = f"{domain}{ext}.age"

        if age_file.exists():
            # Pre-validation: detect corrupt stubs before wasting time on age CLI
            if not _is_valid_age_file(age_file):
                size = age_file.stat().st_size
                print(f"  ⚠ {age_filename} is corrupt (size={size}B, missing age header) — quarantining", file=sys.stderr)
                _quarantine_file(age_file, domain, f"invalid_age_file (size={size})")
                quarantined += 1
                continue

            # Layer 1: Pre-decrypt backup (atomic: copy to .bak.tmp then rename)
            if plain_file.exists():
                bak_tmp = Path(str(plain_file) + ".bak.tmp")
                bak = Path(str(plain_file) + ".bak")
                shutil.copy2(str(plain_file), str(bak_tmp))
                os.replace(str(bak_tmp), str(bak))
                log(f"INTEGRITY_BACKUP | file: {filename} | layer: 1_pre_decrypt")

            print(f"  Decrypting {age_filename} ...")
            # Atomic decrypt: write to temp file, validate, then rename
            tmp_plain = Path(str(plain_file) + ".tmp")
            if age_decrypt(privkey, age_file, tmp_plain):
                # Post-decrypt validation: empty?
                if not tmp_plain.exists() or tmp_plain.stat().st_size == 0:
                    print(f"  ERROR: Decrypted {filename} is empty — restoring backup", file=sys.stderr)
                    tmp_plain.unlink(missing_ok=True)
                    _restore_bak(plain_file, domain, "empty_decrypt")
                    errors += 1
                    continue

                # Post-decrypt validation: YAML frontmatter?
                # .md files start with '---'; .yaml files start with '#' or a YAML key.
                # For .yaml files we just check non-empty (already checked above).
                if ext == ".md" and domain != "audit":
                    decrypted_text = tmp_plain.read_text(encoding="utf-8", errors="replace")
                    from lib.state_frontmatter import FrontmatterError, split_frontmatter
                    try:
                        parts = split_frontmatter(decrypted_text)
                    except FrontmatterError:
                        parts = None
                    if parts is None:
                        print(f"  ERROR: Decrypted {filename} missing YAML frontmatter — restoring backup",
                              file=sys.stderr)
                        tmp_plain.unlink(missing_ok=True)
                        _restore_bak(plain_file, domain, "invalid_yaml")
                        errors += 1
                        continue

                # Atomic rename: tmp -> final (POSIX-atomic on same filesystem)
                os.replace(str(tmp_plain), str(plain_file))

                # Bootstrap detection (only relevant for .md state files)
                if ext == ".md":
                    text = plain_file.read_text(encoding="utf-8", errors="replace")
                    if "updated_by: bootstrap" in text:
                        log(f"BOOTSTRAP_DETECTED | file: {filename} | note: placeholder data — run /bootstrap {domain}")

                log(f"DECRYPT_OK | file: {filename}")
            else:
                tmp_plain.unlink(missing_ok=True)
                print(f"  ERROR: Failed to decrypt {age_filename}", file=sys.stderr)
                _restore_bak(plain_file, domain, "decrypt_failed")
                errors += 1
        elif plain_file.exists():
            print(f"  {filename} already exists as plaintext (no .age file). Leaving as-is.")

    if quarantined > 0:
        print(f"\n  ⚠ {quarantined} corrupt .age file(s) quarantined to state/.quarantine/")
        print(f"    Reconstruct the source data and re-encrypt to resolve.")

    if errors > 0:
        die(f"{errors} file(s) failed to decrypt. Aborting catch-up.")

    # Create lock file with PID + timestamp + operation metadata
    # DEBT-025: Use atomic tempfile+rename to prevent partial JSON on crash
    import tempfile as _tempfile  # noqa: PLC0415
    import socket as _socket  # noqa: PLC0415
    lock_data = {
        "pid":       os.getpid(),
        "timestamp": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "expires_at": (
            datetime.now(timezone.utc) + timedelta(seconds=LOCK_TTL)
        ).isoformat(timespec="seconds"),
        "operation": "decrypt",
        "machine":   _socket.gethostname().split(".", 1)[0],  # RD-14: machine identity for conflict detection
    }
    lock_content = json.dumps(lock_data) + "\n"
    lock_dir = LOCK_FILE.parent
    try:
        with _tempfile.NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            dir=str(lock_dir),
            prefix=".artha-decrypted-tmp-",
            delete=False,
        ) as _tmp:
            _tmp.write(lock_content)
            _tmp_path = _tmp.name
        os.replace(_tmp_path, str(LOCK_FILE))  # atomic rename on POSIX + Windows
    except Exception:  # noqa: BLE001
        # Fallback to non-atomic write on unexpected filesystem error
        LOCK_FILE.write_text(lock_content, encoding="utf-8")
    print("vault.py: Decrypt complete. Lock file created.")
    log(f"SESSION_START | lock_file: created | pid: {lock_data['pid']}")
    _register_cleanup_handlers()


# ---------------------------------------------------------------------------
# DEBT-001: Cleanup handlers — re-encrypt on abnormal exit
# ---------------------------------------------------------------------------

def _atexit_encrypt() -> None:
    """Re-encrypt vault on normal Python exit if a lock file is present.

    Registered via atexit.register() after a successful decrypt so that
    normal process exit (sys.exit, end-of-script) triggers re-encryption.
    SIGKILL cannot be caught \u2014 the external watchdog handles that case.
    """
    global _ENCRYPTING  # noqa: PLW0603
    if _ENCRYPTING:
        return  # re-entrancy guard: another handler already encrypting
    lock_file = _config["LOCK_FILE"]
    if not lock_file.exists():
        return  # nothing to do \u2014 already encrypted or no active session
    _ENCRYPTING = True
    try:
        log("ATEXIT_ENCRYPT | trigger: normal_exit")
        do_encrypt()
    except Exception as exc:  # noqa: BLE001
        print(f"[VAULT] atexit encrypt failed: {exc}", file=sys.stderr)
    finally:
        _ENCRYPTING = False


def _signal_encrypt_handler(signum: int, frame: object) -> None:  # noqa: ARG001
    """Re-encrypt vault on SIGTERM/SIGINT then exit with the conventional code.

    Registered via signal.signal() after a successful decrypt.
    """
    global _ENCRYPTING  # noqa: PLW0603
    if _ENCRYPTING:
        sys.exit(128 + signum)
    lock_file = _config["LOCK_FILE"]
    if lock_file.exists():
        _ENCRYPTING = True
        try:
            log(f"SIGNAL_ENCRYPT | trigger: signal={signum}")
            do_encrypt()
        except Exception as exc:  # noqa: BLE001
            print(f"[VAULT] signal encrypt failed: {exc}", file=sys.stderr)
        finally:
            _ENCRYPTING = False
    sys.exit(128 + signum)


def _register_cleanup_handlers() -> None:
    """Register atexit + signal handlers after a successful decrypt.

    Called at the END of do_decrypt() (after the lock file is written) so the
    handlers are registered only when an active session exists.
    signal.signal() is only valid on the main thread \u2014 do_decrypt() is always
    called from a CLI main thread, so this is safe.
    """
    atexit.register(_atexit_encrypt)
    try:
        signal.signal(signal.SIGTERM, _signal_encrypt_handler)
        signal.signal(signal.SIGINT, _signal_encrypt_handler)
    except (OSError, ValueError):
        # Non-main thread (shouldn't happen for CLI) or unsupported platform
        pass


# ---------------------------------------------------------------------------
# Failure helper — records a backup miss in health-check.md
# ---------------------------------------------------------------------------

def _mark_backup_failure() -> None:
    """Append a BACKUP_FAILED sentinel line to health-check.md (non-fatal)."""
    hc_path = _config["STATE_DIR"] / "health-check.md"
    try:
        from lib.state_writer import _require_current_handoff

        _require_current_handoff(hc_path)
        lines = hc_path.read_text(encoding="utf-8").splitlines(keepends=True) if hc_path.exists() else []
        ts = datetime.now(timezone.utc).isoformat(timespec="seconds")
        lines.append(f"\nBACKUP_FAILED: {ts}\n")
        hc_path.write_text("".join(lines), encoding="utf-8")
    except OSError:
        pass  # non-fatal


def _publication_manifest() -> Path:
    return _config["STATE_DIR"] / ".vault-publication.json"


def _atomic_json_write(path: Path, payload: dict) -> None:
    fd, temporary = tempfile.mkstemp(
        dir=path.parent, prefix=f".{path.name}-", suffix=".tmp"
    )
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            json.dump(payload, stream, sort_keys=True)
            stream.write("\n")
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
    except BaseException:
        try:
            os.unlink(temporary)
        except OSError:
            pass
        raise


def _atomic_bytes_write(path: Path, content: bytes) -> None:
    fd, temporary = tempfile.mkstemp(
        dir=path.parent, prefix=f".{path.name}-", suffix=".tmp"
    )
    try:
        with os.fdopen(fd, "wb") as stream:
            stream.write(content)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
    except BaseException:
        try:
            os.unlink(temporary)
        except OSError:
            pass
        raise


def _publish_staged_ciphertext(
    target: Path,
    staged: Path,
    admission: object,
) -> bytes:
    """Publish one exact encrypted candidate under the global publication order."""
    from checkpoint import (
        begin_pipeline_effect,
        complete_pipeline_effect,
        read_pipeline_effect_claim,
    )
    from catchup_core.session_lock import publication_fences
    from lib.local_paths import pipeline_checkpoint_path
    from lib import state_writer

    root = Path(__file__).resolve().parent.parent
    handoff_manifest = root / "state" / ".handoff.json"
    managed = {}
    if getattr(admission, "pending_run", None) is not None:
        from checkpoint import read_pipeline_progress
        progress = read_pipeline_progress()
        managed = state_writer.managed_write_args(
            "vault", run_id=admission.pending_run,
            attempt=progress.get("attempt") if progress else None,
        )
    staged_bytes = staged.read_bytes()
    original, token = state_writer._read_bytes_and_token(target)
    paths = [handoff_manifest, target]
    if managed:
        checkpoint_target = pipeline_checkpoint_path()
        paths = [checkpoint_target, handoff_manifest, target]
    with publication_fences(*paths):
        if managed:
            authority = read_pipeline_effect_claim(
                expected_run_id=managed["managed_run_id"],
                expected_attempt=managed["managed_attempt"],
                expected_generation=managed["managed_generation"],
                phase="publishing",
                path=checkpoint_target,
            )
            state_writer._require_current_handoff(
                target, run_authority=authority
            )
            admitted = begin_pipeline_effect(
                expected_run_id=managed["managed_run_id"],
                expected_attempt=managed["managed_attempt"],
                expected_generation=managed["managed_generation"],
                phase="publishing",
                intent={
                    "schema_version": 1,
                    "operation": "vault",
                    "targets": [{
                        "target": os.path.normcase(str(target.absolute())),
                        "expected_revision": token.revision,
                        "expected_identity": list(token.native_identity),
                        "proposed_sha256": hashlib.sha256(staged_bytes).hexdigest(),
                        "proposed_size": len(staged_bytes),
                    }],
                },
                path=checkpoint_target,
                _fence_held=True,
            )
        else:
            state_writer._require_current_handoff(
                target, expected=admission,
                run_authority=admission.run_authority if admission else None,
            )
            admitted = None
        current, current_token = state_writer._read_bytes_and_token(target)
        if current != original or current_token != token:
            raise OSError("encrypted State File changed before publication")
        os.replace(staged, target)
        if target.read_bytes() != staged_bytes:
            raise OSError("encrypted State File publication readback changed")
        if admitted is not None:
            published, published_token = state_writer._read_bytes_and_token(target)
            complete_pipeline_effect(
                expected_run_id=managed["managed_run_id"],
                expected_attempt=managed["managed_attempt"],
                expected_generation=admitted["generation"],
                outcome={
                    "schema_version": 1,
                    "attempt": managed["managed_attempt"],
                    "status": "committed",
                    "targets": [{
                        "target": os.path.normcase(str(target.absolute())),
                        "status": "committed",
                        "revision": published_token.revision,
                        "sha256": hashlib.sha256(published or b"").hexdigest(),
                        "size": len(published or b""),
                        "producing_attempt": managed["managed_attempt"],
                    }],
                },
                path=checkpoint_target,
                _fence_held=True,
            )
    return staged_bytes


def _recover_pending_publication() -> bool:
    """Roll back an interrupted pre-commit publish or finish a committed one."""
    manifest_path = _publication_manifest()
    if not manifest_path.exists():
        return False
    try:
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        if manifest.get("schema") != 1 or manifest.get("phase") not in {"prepared", "committed"}:
            raise ValueError("unknown publication manifest")
        entries = manifest["entries"]
        if not isinstance(entries, list):
            raise ValueError("invalid publication entries")
        state_dir = _config["STATE_DIR"]
        parsed = []
        for entry in entries:
            if not isinstance(entry, dict):
                raise ValueError("invalid publication entry")
            target = state_dir / entry["target"]
            if target.parent != state_dir or not target.name.endswith(".age"):
                raise ValueError("unsafe publication target")
            backup = state_dir / entry["previous"]
            if (
                backup.parent != state_dir
                or not backup.name.endswith((".previous", ".publication-previous"))
            ):
                raise ValueError("unsafe publication backup")
            parsed.append((entry, target, backup))
        handoff_admissions = {}
        if manifest["phase"] == "prepared":
            from lib import state_writer
            from checkpoint import read_pipeline_progress
            progress = read_pipeline_progress()
            managed_identity = (
                {"run_id": progress["run_id"], "attempt": progress["attempt"]}
                if progress is not None and progress.get("phase") == "publishing"
                else {}
            )
            authority = progress.get("run_authority") if managed_identity else None

            for _entry, target, _backup in parsed:
                handoff_admissions[target] = state_writer._require_current_handoff(
                    target, run_authority=authority,
                )
        if manifest["phase"] == "prepared":
            for entry, _target, backup in parsed:
                if entry["had_previous"] and (
                    not backup.is_file()
                    or hashlib.sha256(backup.read_bytes()).hexdigest() != entry["previous_sha256"]
                ):
                    raise ValueError("publication backup is unavailable")
            for entry, target, backup in parsed:
                from lib import state_writer
                admission = handoff_admissions[target]
                root = Path(__file__).resolve().parent.parent
                handoff_manifest = root / "state" / ".handoff.json"
                from catchup_core.session_lock import publication_fences
                from checkpoint import read_pipeline_effect_claim
                from lib.local_paths import pipeline_checkpoint_path

                managed = state_writer.managed_write_args("vault", **managed_identity)
                paths = [handoff_manifest, target]
                if managed:
                    checkpoint_target = pipeline_checkpoint_path()
                    paths = [checkpoint_target, handoff_manifest, target]
                with publication_fences(*paths):
                    if managed:
                        read_pipeline_effect_claim(
                            expected_run_id=managed["managed_run_id"],
                            expected_attempt=managed["managed_attempt"],
                            expected_generation=managed["managed_generation"],
                            phase="publishing",
                            path=checkpoint_target,
                        )
                    state_writer._require_current_handoff(
                        target,
                        expected=admission,
                        run_authority=admission.run_authority
                        if admission is not None
                        else None,
                    )
                    current = (
                        hashlib.sha256(target.read_bytes()).hexdigest()
                        if target.is_file()
                        else None
                    )
                    permitted = {entry["published_sha256"]}
                    if entry["had_previous"]:
                        permitted.add(entry["previous_sha256"])
                    else:
                        permitted.add(None)
                    if current not in permitted:
                        raise ValueError(
                            "publication target conflicts with recovery intent"
                        )
                    if entry["had_previous"]:
                        _atomic_bytes_write(target, backup.read_bytes())
                    else:
                        target.unlink(missing_ok=True)
        else:
            for entry, target, _backup in parsed:
                current = (
                    hashlib.sha256(target.read_bytes()).hexdigest()
                    if target.is_file()
                    else None
                )
                if current != entry["published_sha256"]:
                    raise ValueError("committed publication no longer matches its receipt")
        for entry, _target, backup in parsed:
            backup.unlink(missing_ok=True)
        manifest_path.unlink()
        log(
            "VAULT_PUBLICATION_RECOVERED | phase: "
            f"{manifest['phase']} | files: {len(parsed)}"
        )
        return True
    except (OSError, ValueError, KeyError, TypeError, json.JSONDecodeError) as exc:
        print(
            f"[VAULT] Publication recovery is unresolved: {type(exc).__name__}. "
            "Lock and ciphertext were preserved.",
            file=sys.stderr,
        )
        die("Cannot continue with an unresolved encrypted publication")


# ---------------------------------------------------------------------------
# Encrypt
# ---------------------------------------------------------------------------

@_with_op_lock
def do_encrypt() -> None:
    """Encrypt all sensitive plaintext .md files back to .age and remove plaintext.

    Protections:
      - Post-encrypt size verification detects truncation from disk-full (#8)
      - Plaintext deletion is deferred until ALL encrypts succeed (#1)
      - On failure, remaining plaintext is locked down (permissions removed) (#9)
      - RD-14: Machine conflict detection — warns if another machine holds the lock
    """
    _ensure_encryption_ready()  # transparent first-run setup (Part VII)
    _recover_pending_publication()
    if not check_age_installed():
        die("'age' encryption tool not found. Install it:\n"
            "  macOS: brew install age\n"
            "  Windows: winget install FiloSottile.age  (or scoop install age)")

    # RD-14: Never mutate vault state owned by another host's marker.
    # CONCURRENT_VAULT_WARNING is retired: foreign markers now block with ENCRYPT_BLOCKED.
    try:
        lock_data = _read_lock_data()
        lock_machine, current_machine = _lock_host(lock_data)
        if lock_machine and lock_machine != current_machine:
            log(
                f"ENCRYPT_BLOCKED | reason:foreign_host | lock_machine:{lock_machine} | "
                f"current_machine:{current_machine}"
            )
            die(
                f"cannot encrypt while session marker belongs to {lock_machine}; "
                "inspect and force-release that exact host first"
            )
    except SystemExit:
        raise
    except Exception as exc:  # noqa: BLE001
        die(f"session marker could not be validated: {type(exc).__name__}")

    try:
        pubkey = get_public_key()
    except SystemExit:
        # Public key missing — cannot encrypt. Do NOT remove lock file.
        plaintext_count = sum(1 for _, _, plain, _ in _iter_sensitive_files() if plain.exists())
        print(f"\n  CRITICAL: Cannot encrypt — age_recipient public key not configured.", file=sys.stderr)
        print(f"  {plaintext_count} sensitive file(s) remain in PLAINTEXT.", file=sys.stderr)
        print(f"  Fix: Set encryption.age_recipient in config/user_profile.yaml", file=sys.stderr)
        print(f"  Then re-run: python scripts/vault.py encrypt", file=sys.stderr)
        log(f"ENCRYPT_BLOCKED | reason: no_public_key | plaintext_files: {plaintext_count}")
        _lockdown_plaintext()
        sys.exit(1)

    errors = 0
    encrypted_count = 0
    staged_files: list[tuple[str, str, Path, Path, Path]] = []
    handoff_admissions = {}

    for domain, ext, plain_file, age_file in _iter_sensitive_files():
        filename = f"{domain}{ext}"

        if plain_file.exists():
            from lib.state_writer import _require_current_handoff

            handoff_admissions[age_file] = _require_current_handoff(age_file)
            # Layer 3: Net-Negative Write Guard (P0)
            if not is_integrity_safe(plain_file, age_file):
                print(f"  ERROR: Integrity check failed for {filename}. Skipping encryption to prevent data loss.", file=sys.stderr)
                errors += 1
                continue

            print(f"  Encrypting {filename} ...")
            tmp_file = Path(str(age_file) + ".tmp")
            if age_encrypt(pubkey, plain_file, tmp_file):
                # Post-encrypt verification: detect truncation from disk-full (#8)
                try:
                    tmp_size = tmp_file.stat().st_size
                    plain_size = plain_file.stat().st_size
                except OSError:
                    tmp_size = 0
                    plain_size = 1
                if tmp_size < plain_size:
                    print(f"  ERROR: {filename}.age appears truncated "
                          f"({tmp_size}B < {plain_size}B plaintext) — possible disk full",
                          file=sys.stderr)
                    log(f"ENCRYPT_TRUNCATED | file: {filename} | age_size: {tmp_size} | plain_size: {plain_size}")
                    tmp_file.unlink(missing_ok=True)
                    errors += 1
                    continue

                staged_files.append((domain, ext, plain_file, age_file, tmp_file))
            else:
                tmp_file.unlink(missing_ok=True)
                print(f"  ERROR: Failed to encrypt {filename}", file=sys.stderr)
                errors += 1

    if errors > 0:
        for _domain, _ext, _plain, _age, staged in staged_files:
            staged.unlink(missing_ok=True)
        _lockdown_plaintext()
        die(f"{errors} file(s) failed to encrypt. CRITICAL: plaintext may remain on disk.")

    publication_entries: list[dict] = []
    try:
        for _domain, _ext, _plain, age_file, staged in staged_files:
            previous = age_file.read_bytes() if age_file.exists() else None
            backup = age_file.with_name(age_file.name + ".publication-previous")
            if previous is not None:
                _atomic_bytes_write(backup, previous)
                previous_sha256 = hashlib.sha256(previous).hexdigest()
            else:
                backup.unlink(missing_ok=True)
                previous_sha256 = None
            publication_entries.append({
                "target": age_file.name,
                "previous": backup.name,
                "had_previous": previous is not None,
                "previous_sha256": previous_sha256,
                "published_sha256": hashlib.sha256(staged.read_bytes()).hexdigest(),
            })
        _atomic_json_write(
            _publication_manifest(),
            {"schema": 1, "phase": "prepared", "entries": publication_entries},
        )
    except OSError as exc:
        for entry in publication_entries:
            (_config["STATE_DIR"] / entry["previous"]).unlink(missing_ok=True)
        for _domain, _ext, _plain, _age, staged in staged_files:
            staged.unlink(missing_ok=True)
        _lockdown_plaintext()
        die(f"Could not prepare encrypted publication: {exc.__class__.__name__}")

    try:
        for domain, ext, plain_file, age_file, staged in staged_files:
            admission = handoff_admissions[age_file]
            _publish_staged_ciphertext(age_file, staged, admission)
            encrypted_count += 1
            log(f"ENCRYPT_OK | file: {domain}{ext}")
    except BaseException:
        try:
            _recover_pending_publication()
            rollback_errors = 0
        except SystemExit:
            rollback_errors = 1
        for _domain, _ext, _plain, _age, staged in staged_files:
            staged.unlink(missing_ok=True)
        _lockdown_plaintext()
        detail = f"; {rollback_errors} rollback(s) incomplete" if rollback_errors else ""
        die(f"Encrypted State File publication failed{detail}. Plaintext and lock retained.")

    _atomic_json_write(
        _publication_manifest(),
        {"schema": 1, "phase": "committed", "entries": publication_entries},
    )

    # Deferred cleanup: remove plaintext + .bak only after ALL publications verified (#1)
    for domain, ext, plain_file, age_file, staged in staged_files:
        plain_file.unlink(missing_ok=True)
        bak = Path(str(plain_file) + ".bak")
        bak.unlink(missing_ok=True)

    _recover_pending_publication()

    # Clean up orphaned plaintext stubs leftover from interrupted encrypt cycles.
    for domain, ext, plain_file, age_file in _iter_sensitive_files():
        if plain_file.exists() and age_file.exists() and _is_valid_age_file(age_file):
            plain_file.unlink()
            filename = f"{domain}{ext}"
            log(f"ORPHAN_CLEANUP | file: {filename} | reason: plaintext_alongside_valid_age")
            print(f"  Cleaned orphaned plaintext: {filename}")

    # Remove lock file only after all files are safely encrypted
    LOCK_FILE.unlink(missing_ok=True)
    print(f"vault.py: Encrypt complete. {encrypted_count} files secured. Lock file removed.")
    log(f"SESSION_END | lock_file: removed | files_encrypted: {encrypted_count}")

    # GFS backup snapshot (§8.5.2) — delegate to backup.py
    from backup import backup_snapshot, load_backup_registry
    registry = load_backup_registry()
    count = backup_snapshot(registry, run_id=None, attempt=None, coverage_path=None)
    if count == 0:
        print("  ⚠ GFS backup FAILED — no files archived.")
        print("    Encryption was successful, but no backup was created.")
        print("    Fix: python scripts/backup.py status")
        log("BACKUP_FAILED | post_encrypt | file_count: 0")
        _mark_backup_failure()


# ---------------------------------------------------------------------------
# Status
# ---------------------------------------------------------------------------

def do_status() -> None:
    """Show current encryption state without changing anything."""
    from lib.state_targets import LEGACY_WORK_CAREER_CIPHERTEXT, LEGACY_WORK_CAREER_RECOVERY

    print("━" * 43)
    print(f"VAULT STATUS — {datetime.now().strftime('%Y-%m-%d %H:%M:%S')}")
    print("━" * 43)

    if LOCK_FILE.exists():
        try:
            mtime = datetime.fromtimestamp(os.path.getmtime(LOCK_FILE))
            print(f"SESSION: ACTIVE (lock file present, {mtime.strftime('%Y-%m-%d %H:%M:%S')})")
        except OSError:
            print("SESSION: ACTIVE (lock file present)")
    else:
        print("SESSION: INACTIVE (no vault lock file)")

    print()
    print("State files:")
    from catchup_core.vault import VaultError, unregistered_ciphertexts

    try:
        for path in unregistered_ciphertexts(ARTHA_DIR):
            print(f"  [REFUSED] {path.relative_to(ARTHA_DIR).as_posix()}: unregistered encrypted State File")
    except VaultError as exc:
        print(f"  [REFUSED] {exc}")
    try:
        (Path(ARTHA_DIR) / LEGACY_WORK_CAREER_CIPHERTEXT).lstat()
    except FileNotFoundError:
        pass
    except OSError:
        print(f"  Could not check {LEGACY_WORK_CAREER_CIPHERTEXT}.")
    else:
        print(f"  {LEGACY_WORK_CAREER_RECOVERY}")
    for domain, ext, plain_file, age_file in _iter_sensitive_files(include_missing=True):
        filename = f"{domain}{ext}"
        age_filename = f"{domain}{ext}.age"
        if plain_file.exists():
            print(f"  [PLAINTEXT] {filename}  ⚠ NOT encrypted")
        elif age_file.exists():
            print(f"  [ENCRYPTED] {age_filename} ✓")
        else:
            print(f"  [MISSING]   {domain} — no {ext} or {ext}.age found")

    print()
    if check_age_installed():
        print("age: ✓ installed (version unprobed)")
    else:
        print("age: ✗ NOT INSTALLED")

    try:
        key = keyring.get_password(KC_SERVICE, KC_ACCOUNT)
        if key:
            print("Credential store key: ✓ present")
        else:
            print("Credential store key: ✗ NOT found")
    except Exception:
        print("Credential store key: ✗ Cannot access credential store")

    print("━" * 43)


# ---------------------------------------------------------------------------
# Auto-lock (called by watchdog/cron — inactivity-based TTL enforce)
# ---------------------------------------------------------------------------

def do_auto_lock() -> int:
    """Encrypt vault if lock file is older than LOCK_TTL. Used by watchdog.

    Called by the LaunchAgent/watchdog when the AI session process check is
    inconclusive. Provides a software-level safety net independent of the
    OS watchdog's process detection.

    Returns:
        0 — locked (either already locked or successfully encrypted)
        1 — lock file not present (nothing to do)
        2 — encryption failed
    """
    if not LOCK_FILE.exists():
        print("vault.py auto-lock: No lock file — vault already locked. Nothing to do.")
        return 1

    marker_host, current_host = _lock_host()
    if marker_host and marker_host != current_host:
        print(
            f"vault.py auto-lock: marker belongs to {marker_host}; "
            f"this host ({current_host}) did not probe or change it.",
            file=sys.stderr,
        )
        log(f"AUTO_LOCK_REFUSED | reason: foreign_host | host: {marker_host}")
        return 2

    lock_mtime = os.path.getmtime(LOCK_FILE)
    lock_age = int(time.time() - lock_mtime)
    ttl = LOCK_TTL  # 30 min by default

    if lock_age <= ttl:
        remaining = ttl - lock_age
        print(f"vault.py auto-lock: Lock age {lock_age}s ≤ TTL {ttl}s. {remaining}s remaining. No action.")
        return 0

    print(f"vault.py auto-lock: Lock age {lock_age}s > TTL {ttl}s. Auto-encrypting...")
    log(f"AUTO_LOCK_TRIGGER | lock_age: {lock_age}s | ttl: {ttl}s")

    # Mtime guard: don't auto-lock if state files are being actively written (#4)
    _ACTIVE_WRITE_THRESHOLD = 60  # seconds
    now = time.time()
    for domain, ext, plain_file, _age_file in _iter_sensitive_files():
        filename = f"{domain}{ext}"
        if plain_file.exists():
            try:
                md_age = now - os.path.getmtime(plain_file)
            except OSError:
                continue
            if md_age < _ACTIVE_WRITE_THRESHOLD:
                print(f"vault.py auto-lock: {filename} modified {int(md_age)}s ago — deferring.")
                log(f"AUTO_LOCK_DEFERRED | reason: active_write | file: {filename} | mod_age: {int(md_age)}s")
                # Refresh lock file mtime to extend the TTL
                LOCK_FILE.touch()
                return 0

    # Reuse do_encrypt() logic
    try:
        do_encrypt()
        return 0
    except SystemExit as e:
        return int(e.code or 2)


# ---------------------------------------------------------------------------
# Health check (used by preflight.py)
# ---------------------------------------------------------------------------

def do_health() -> None:
    """Exit 0 if vault is healthy (all hard checks pass, no warnings).
    Exit 1 if a hard failure: age not installed, credential key missing, or
    state dir inaccessible — these block catch-up.
    Exit 2 if soft warnings only (e.g. orphaned .bak files, GFS never
    validated, key never exported) — preflight treats these as P1 advisories,
    NOT hard P0 blocks.
    """
    ok = True

    # 1. age tool installed
    age_ready = False
    if check_age_installed():
        try:
            version = subprocess.run([get_age_bin(), "--version"], capture_output=True, text=True,
                                     timeout=10, check=False)
            if version.returncode == 0:
                print("  age: ✓ installed (version verified)")
                age_ready = True
            else:
                print("  age: ✗ FAILED (--version)")
                ok = False
        except (OSError, subprocess.SubprocessError) as exc:
            print(f"  age: ✗ FAILED ({type(exc).__name__})")
            ok = False
    else:
        print("  age: ✗ NOT installed")
        if os.name == "nt":
            print("        Install: winget install FiloSottile.age  (or scoop install age)")
        else:
            print("        Install: brew install age")
        ok = False

    # 2. Private key retrievable and well-formed (#3)
    native_key = ""
    try:
        key = keyring.get_password(KC_SERVICE, KC_ACCOUNT)
        if key:
            identities = [line for line in map(str.strip, key.splitlines())
                          if line and not line.startswith("#")]
            if len(identities) == 1 and identities[0].startswith("AGE-SECRET-KEY-"):
                print("  Credential store key: ✓ present (valid format)")
                native_key = identities[0]
            else:
                print("  Credential store key: ⚠ present but INVALID FORMAT (expected AGE-SECRET-KEY-...)")
                ok = False
        else:
            print("  Credential store key: ✗ NOT found")
            ok = False
    except Exception as exc:
        print(f"  Credential store key: ✗ Error: {type(exc).__name__}")
        ok = False

    # 3. Public key readable
    pubkey = ""
    try:
        pubkey = get_public_key()
        print(f"  Public key:   ✓ {pubkey[:20]}...")
    except SystemExit:
        print("  Public key:   ✗ NOT found — set encryption.age_recipient in config/user_profile.yaml")
        ok = False

    # 3b. Prove the native-store identity matches the configured recipient.
    if native_key and pubkey and age_ready:
        keygen = shutil.which("age-keygen")
        if not keygen:
            sibling = Path(get_age_bin()).with_name("age-keygen.exe" if os.name == "nt" else "age-keygen")
            if sibling.is_file():
                keygen = str(sibling)
        if not keygen:
            print("  Native key pair: key match not verified (age-keygen missing)")
            ok = False
        else:
            try:
                derived = subprocess.run([keygen, "-y"], input=native_key.rstrip() + "\n",
                                         capture_output=True, text=True, timeout=10, check=False)
                recipient = derived.stdout.strip() if derived.returncode == 0 else ""
                if recipient and recipient == pubkey.strip():
                    print("  Native key pair: ✓ configured recipient matches")
                elif recipient:
                    print("  Native key pair: ✗ mismatch")
                    ok = False
                else:
                    print("  Native key pair: key match not verified (age-keygen failed)")
                    ok = False
            except (OSError, subprocess.SubprocessError) as exc:
                print(f"  Native key pair: key match not verified ({type(exc).__name__})")
                ok = False

    # 4. State directory accessible
    if STATE_DIR.is_dir() and os.access(STATE_DIR, os.W_OK):
        print(f"  State dir:    ✓ {STATE_DIR}")
    else:
        print(f"  State dir:    ✗ NOT accessible: {STATE_DIR}")
        ok = False

    # 5. Lock file status
    if LOCK_FILE.exists():
        lock_mtime = os.path.getmtime(LOCK_FILE)
        lock_age_min = int((time.time() - lock_mtime) / 60)
        print(f"  Lock file:    ⚠ present (age: {lock_age_min}m)")
    else:
        print("  Lock file:    ✓ absent (state encrypted)")

    # 6. Orphaned .bak files — soft warning only (cleanup concern, not corruption)
    bak_count = sum(1 for _, _, p, _ in _iter_sensitive_files() if Path(str(p) + ".bak").exists())
    if bak_count > 0:
        print(f"  Backup files: ⚠ {bak_count} orphaned .bak file(s) — run: python3 scripts/vault.py encrypt")
        soft_warn = True
    else:
        soft_warn = False
        print("  Backup files: ✓ none (clean)")

    # 7. GFS backup catalog
    from backup import get_health_summary
    backup_count, last_validate, validate_errors = get_health_summary()
    if backup_count == 0:
        print("  GFS backups:  ⚠ none — run vault.py encrypt to create first backup")
        soft_warn = True
    else:
        if last_validate:
            try:
                last_dt    = datetime.fromisoformat(last_validate.replace("Z", "+00:00"))
                days_since = (datetime.now(timezone.utc) - last_dt).days
                err_note   = f" ({validate_errors} file(s) failed)" if validate_errors else ""
                if days_since > 35:
                    print(f"  GFS backups:  ⚠ {backup_count} snapshot(s) but validation overdue ({days_since}d){err_note}")
                    soft_warn = True
                else:
                    print(f"  GFS backups:  ✓ {backup_count} snapshot(s), validated {days_since}d ago{err_note}")
            except ValueError:
                print(f"  GFS backups:  ✓ {backup_count} snapshot(s) (validation: {last_validate})")
        else:
            print(f"  GFS backups:  ⚠ {backup_count} snapshot(s) but never validated — run vault.py validate-backup")
            soft_warn = True

    # 8. Key backup status — warn if private key has never been exported (#3)
    from backup import _load_manifest as _bkp_load_manifest
    bkp_manifest = _bkp_load_manifest()
    last_export = bkp_manifest.get("last_key_export")
    if last_export:
        print(f"  Key backup:   ✓ exported {last_export[:10]}")
    else:
        print("  Key backup:   ⚠ NEVER exported — run: backup.py export-key and store securely")
        soft_warn = True

    if ok and not soft_warn:
        print("vault.py health: OK")
        sys.exit(0)
    elif ok and soft_warn:
        # Hard capabilities intact — only cleanup/advisory items need attention
        print("vault.py health: OK (warnings present)")
        sys.exit(2)
    else:
        print("vault.py health: FAILED")
        sys.exit(1)


# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------

def _print_usage(exit_code: int = 1) -> None:
    print("Usage: vault.py {decrypt|encrypt|status|health|store-key|release-lock|auto-lock}")
    print("       backup commands → python scripts/backup.py {snapshot|status|validate|restore|install|…}")
    print()
    print("  decrypt      — legacy bulk decrypt; refused inside cloud-synced workspaces (prefer read/write)")
    print("  encrypt      — lock sensitive state files after catch-up + GFS backup")
    print("      read <dom> [--json] — decrypt in memory; --json also returns the CAS revision")
    print("  read-file <path> — owner-terminal in-memory read of an approved .age conflict artifact")
    print("  status       — show current encryption state (read-only)")
    print("  health       — exit 0 if vault is healthy; exit 1 otherwise (for preflight)")
    print("  store-key    — store age private key from a file into the OS credential store")
    print("  release-lock — force-clear a stale session lock (manual recovery)")
    print("  auto-lock    — encrypt if lock TTL exceeded (called by watchdog/cron)")
    sys.exit(exit_code)


def _select_lines(content: str, lines: str | None, find: str | None) -> str:
    """Return part of a long domain, so that a chat window never cuts it or stores it elsewhere."""
    rows = content.splitlines(keepends=True)
    if lines is not None:
        first, last = (int(part) for part in lines.split("-"))
        print(f"lines {first}-{min(last, len(rows))} of {len(rows)}", file=sys.stderr)
        return "".join(rows[max(first, 1) - 1:last])
    if find is not None:
        return "".join(f"{number}: {row}" for number, row in enumerate(rows, 1) if find.casefold() in row.casefold())
    return content


def do_read(domain: str, *, state_dir: Path | None = None, json_output: bool = False,
            lines: str | None = None, find: str | None = None) -> None:
    """Read and decrypt one domain in-memory via AgeVault (never touches disk)."""
    from catchup_core.private_archive_name import private_artifact

    if private_artifact(domain):
        die("MyChronicles requires private owner review.")
    try:
        from catchup_core.vault import AgeVault

        target_dir = Path(state_dir or STATE_DIR)
        ciphertext = (target_dir / f"{domain}.md.age").absolute()
        relative = checkout_relative_path(ARTHA_DIR, ciphertext)
        if relative is not None and relative.parts[:1] == ("state",):
            require_registered_ciphertext(ARTHA_DIR, ciphertext)
        pub = get_public_key()
        vault = AgeVault(state_dir or STATE_DIR, identity=get_private_key, recipient=pub)
        if json_output:
            content, revision = vault.read_versioned(domain)
            import json as _json
            sys.stdout.write(_json.dumps({"content": content, "revision": revision}, ensure_ascii=False))
        else:
            sys.stdout.write(_select_lines(vault.read(domain), lines, find))
    except Exception as exc:
        print(f"Error reading {domain}: {exc}", file=sys.stderr)
        sys.exit(1)


def do_read_file(path: str) -> None:
    """Owner-terminal in-memory read of one encrypted conflict artifact."""
    if not sys.stdout.isatty():
        print(
            "read-file is owner-terminal only; use vault.py read <domain> for agent surfaces",
            file=sys.stderr,
        )
        sys.exit(20)
    from catchup_core.vault import AgeVault, VaultError
    from lib.local_paths import local_dir

    requested = Path(path).expanduser().absolute()
    selected = requested.resolve()
    from catchup_core.private_archive_name import private_artifact

    if private_artifact(selected.name):
        die("MyChronicles requires private owner review.")
    allowed = (
        STATE_DIR.resolve(),
        (local_dir() / "conflict-quarantine").resolve(),
    )
    if not any(selected.is_relative_to(root) for root in allowed):
        print("read-file path is outside the permitted state/conflict locations", file=sys.stderr)
        sys.exit(20)
    if not selected.name.endswith(".age") or not selected.is_file():
        print("read-file requires an existing .age artifact", file=sys.stderr)
        sys.exit(20)
    try:
        relative = checkout_relative_path(ARTHA_DIR, requested)
        if ((relative is not None and relative.parts[:1] == ("state",))
                or selected.is_relative_to((ARTHA_DIR / "state").resolve())):
            _require_installed_ciphertext(requested)
            require_registered_ciphertext(ARTHA_DIR, selected)
        key, pub = get_private_key(), get_public_key()
        reader = AgeVault(selected.parent, identity=lambda: key, recipient=pub)
        sys.stdout.write(reader.read_artifact(selected))
    except VaultError as exc:
        print(str(exc), file=sys.stderr)
        sys.exit(20)
    except Exception as exc:
        print(f"encrypted artifact read failed: {type(exc).__name__}", file=sys.stderr)
        sys.exit(1)


def do_write(domain: str, *, expected_revision: str | None = None) -> None:
    """Encrypt stdin as one domain in memory (validated, versioned, atomic); no plaintext file is created."""
    from catchup_core.vault import AgeVault, VaultError, VaultUncertain
    from catchup_core.private_archive_name import private_artifact

    if private_artifact(domain):
        die("MyChronicles requires its guarded writer.")
    try:
        ciphertext = (Path(STATE_DIR) / f"{domain}.md.age").absolute()
        relative = checkout_relative_path(ARTHA_DIR, ciphertext)
        if relative is not None and relative.parts[:1] == ("state",):
            require_registered_ciphertext(ARTHA_DIR, ciphertext)
        pub = get_public_key()
        key = get_private_key()          # needed to validate the replacement against the previous version
        vault = AgeVault(STATE_DIR, identity=lambda: key, recipient=pub)
        path = vault.write(domain, sys.stdin.read(), expected_revision=expected_revision)
        print(f"committed {path.name}")
    except VaultUncertain as exc:
        print(f"uncertain: {exc}", file=sys.stderr)
        sys.exit(30)
    except VaultError as exc:  # conflict, stale revision, key unavailable, destructive write: AgeVault recorded it
        print(f"refused: {exc}", file=sys.stderr)
        sys.exit(20)
    except Exception as exc:
        print(f"Error writing {domain}: {exc}", file=sys.stderr)
        sys.exit(1)


def main() -> None:
    if len(sys.argv) < 2:
        _print_usage(exit_code=1)

    cmd = sys.argv[1].lower()
    if cmd in ("--help", "-h", "help"):
        _print_usage(exit_code=0)
    if cmd == "decrypt":
        if len(sys.argv) > 2:
            print(
                "vault.py decrypt no longer accepts --offline-edit; use `vault.py read` "
                "and `vault.py write` instead.",
                file=sys.stderr,
            )
            sys.exit(2)
        do_decrypt()
    elif cmd == "encrypt":
        do_encrypt()
    elif cmd == "status":
        if len(sys.argv) != 2:
            print("Usage: vault.py status", file=sys.stderr)
            sys.exit(2)
        do_status()
    elif cmd == "health":
        if len(sys.argv) != 2:
            print("Usage: vault.py health", file=sys.stderr)
            sys.exit(2)
        do_health()
    elif cmd == "write":
        args = sys.argv[3:]
        if len(sys.argv) < 3 or args and (len(args) != 2 or args[0] != "--expected-revision"):
            print(
                "Usage: vault.py write <domain> [--expected-revision <token>] "
                "(new content on stdin)",
                file=sys.stderr,
            )
            sys.exit(2)
        do_write(sys.argv[2], expected_revision=args[1] if args else None)
    elif cmd in ("read", "cat"):
        if len(sys.argv) < 3:
            print("Usage: vault.py read <domain>", file=sys.stderr)
            sys.exit(1)
        selected_state_dir = None
        args = sys.argv[3:]
        json_output = False
        lines = find = None
        while args:
            if args[0] == "--state-dir" and len(args) >= 2:
                selected_state_dir = Path(args[1])
                args = args[2:]
            elif args[0] == "--json":
                json_output = True
                args = args[1:]
            elif args[0] == "--lines" and len(args) >= 2 and re.fullmatch(r"\d{1,7}-\d{1,7}", args[1]):
                lines, args = args[1], args[2:]
            elif args[0] == "--find" and len(args) >= 2 and args[1]:
                find, args = args[1], args[2:]
            else:
                print("Usage: vault.py read <domain> [--json | --lines A-B | --find TEXT] [--state-dir PATH]",
                      file=sys.stderr)
                sys.exit(2)
        if json_output + (lines is not None) + (find is not None) > 1:
            print("vault.py read takes only one of --json, --lines and --find", file=sys.stderr)
            sys.exit(2)
        do_read(sys.argv[2], state_dir=selected_state_dir, json_output=json_output, lines=lines, find=find)
    elif cmd == "read-file":
        if len(sys.argv) != 3:
            print("Usage: vault.py read-file <path-to-age-artifact>", file=sys.stderr)
            sys.exit(2)
        do_read_file(sys.argv[2])
    elif cmd in ("store-key", "store_key"):
        if len(sys.argv) < 3:
            print("Usage: vault.py store-key <keyfile>", file=sys.stderr)
            sys.exit(1)
        do_store_key(sys.argv[2])
    elif cmd in ("backup-status", "backup_status"):
        from backup import do_backup_status as _bkp_status
        _bkp_status()
    elif cmd in ("validate-backup", "validate_backup"):
        args     = sys.argv[2:]
        domain   = None
        date_str = None
        i = 0
        while i < len(args):
            if args[i] == "--domain" and i + 1 < len(args):
                domain = args[i + 1]; i += 2
            elif args[i] == "--date" and i + 1 < len(args):
                date_str = args[i + 1]; i += 2
            else:
                i += 1
        from backup import do_validate_backup as _bkp_validate
        _bkp_validate(domain=domain, date_str=date_str)
    elif cmd == "restore":
        args      = sys.argv[2:]
        domain    = None
        date_str  = None
        dry_run   = False
        data_only = False
        confirm   = False
        i = 0
        while i < len(args):
            if args[i] == "--domain" and i + 1 < len(args):
                domain = args[i + 1]; i += 2
            elif args[i] == "--date" and i + 1 < len(args):
                date_str = args[i + 1]; i += 2
            elif args[i] == "--dry-run":
                dry_run = True; i += 1
            elif args[i] == "--data-only":
                data_only = True; i += 1
            elif args[i] == "--confirm":
                confirm = True; i += 1
            else:
                i += 1
        from backup import do_restore as _bkp_restore
        _bkp_restore(date_str=date_str, domain=domain, dry_run=dry_run,
                     data_only=data_only, confirm=confirm)
    elif cmd == "install":
        args      = sys.argv[2:]
        dry_run   = False
        data_only = False
        confirm   = False
        zip_arg   = None
        i = 0
        while i < len(args):
            if args[i] == "--dry-run":
                dry_run = True; i += 1
            elif args[i] == "--data-only":
                data_only = True; i += 1
            elif args[i] == "--confirm":
                confirm = True; i += 1
            else:
                zip_arg = args[i]; i += 1
        if not zip_arg:
            print("Usage: vault.py install <zipfile> [--data-only] [--dry-run] [--confirm]")
            sys.exit(1)
        from backup import do_install as _bkp_install
        _bkp_install(zip_arg, dry_run=dry_run, data_only=data_only, confirm=confirm)
    elif cmd in ("release-lock", "release_lock", "--release-lock"):
        args = sys.argv[2:]
        expected_host = None
        if args:
            if len(args) != 2 or args[0] != "--host":
                print("Usage: vault.py release-lock [--host EXACT_HOST]", file=sys.stderr)
                sys.exit(2)
            expected_host = args[1]
        do_release_lock(expected_host=expected_host)
    elif cmd in ("auto-lock", "auto_lock"):
        sys.exit(do_auto_lock())
    elif cmd in ("watchdog",):
        # RD-40: The scheduler runs the vault watchdog every 5 minutes.
        # Checks for stale locks and re-encrypts plaintext if the locking PID
        # is no longer running. This bounds post-crash plaintext exposure to ≤5 min.
        result = _check_stale_lock()
        if result == 1:
            # Stale lock was recovered by a verified encryption publication.
            log("VAULT_WATCHDOG_ENCRYPT | trigger: stale_lock_cleared")
            sys.exit(0)
        elif result == 0:
            # No lock — vault is clean (no active or stale session)
            sys.exit(0)
        else:
            # result == 2: active lock (session in progress) — nothing to do
            sys.exit(0)
    else:
        print(f"Unknown command: {cmd}", file=sys.stderr)
        _print_usage(exit_code=1)


if __name__ == "__main__":
    main()


# ---------------------------------------------------------------------------
# F-C2: Merged from vault_guard.py — vault-aware file readability check
# The old vault guard shim is not needed for this migration.
# ---------------------------------------------------------------------------

_MIN_READABLE_BYTES = 64  # Minimum bytes for a non-placeholder state file
_STATIC_SENSITIVE = [
    "immigration", "finance", "insurance", "estate",
    "health", "audit", "vehicle", "contacts", "occasions",
]

def _load_sensitive_records() -> dict[str, dict]:
    """Load vault-sensitive and Work custody records from the registry."""
    try:
        from lib.config_loader import load_config  # noqa: PLC0415
        reg = load_config("domain_registry")
        domains = reg.get("domains", {})
        if not isinstance(domains, dict):
            return {}
        return {
            str(name): dict(cfg)
            for name, cfg in domains.items()
            if isinstance(cfg, dict)
            and (
                cfg.get("requires_vault") is True
                or cfg.get("sensitivity") in ("high", "critical")
                or (
                    isinstance(cfg.get("state_file"), str)
                    and tuple(
                        part.casefold()
                        for part in Path(cfg["state_file"].replace("\\", "/")).parts[:2]
                    ) == ("state", "work")
                )
            )
        }
    except Exception:
        return {}


def _load_sensitive_domains() -> list[str]:
    """Load sensitive domain names from the registry or the legacy static fallback."""
    records = _load_sensitive_records()
    if records:
        return list(records)
    return _STATIC_SENSITIVE


def _normalized_path(path: Path) -> Path:
    """Return a resolved, platform-normalized path for custody comparisons."""
    return Path(os.path.normcase(str(path.resolve())))


def _normalized_location(path: Path) -> Path:
    """Normalize a location without resolving links or junctions."""
    return Path(os.path.normcase(os.path.abspath(str(path))))


def _path_under_work(root: Path, path: Path) -> bool:
    """Return whether normalized locations place path below state/work."""
    try:
        relative = path.relative_to(root)
    except ValueError:
        return False
    parts = tuple(part.casefold() for part in relative.parts)
    return len(parts) >= 2 and parts[:2] == ("state", "work")


def _work_boundary_locations(root: Path, path: Path) -> tuple[Path, Path, bool, bool]:
    """Return requested and resolved locations plus their Work classifications."""
    requested_root = _normalized_location(root)
    requested_path = _normalized_location(path if path.is_absolute() else requested_root / path)
    resolved_root = _normalized_path(root)
    resolved_path = _normalized_path(requested_path)
    return (
        requested_path,
        resolved_path,
        _path_under_work(requested_root, requested_path),
        _path_under_work(resolved_root, resolved_path),
    )


def _work_path_under_root(root: Path, path: Path) -> bool:
    """Return whether a path is inside the root's state/work boundary."""
    _, _, requested_work, resolved_work = _work_boundary_locations(root, path)
    return requested_work or resolved_work


def _work_link(path: Path) -> bool:
    return path.is_symlink() or (hasattr(path, "is_junction") and path.is_junction())


def _work_boundary_crossing(root: Path, path: Path) -> dict | None:
    """Reject a link whose requested and resolved Work custody differ."""
    requested, _resolved, requested_work, resolved_work = _work_boundary_locations(
        root, path
    )
    if requested_work == resolved_work:
        return None
    root_location = _normalized_location(root)
    plaintext = requested.with_suffix("") if requested.name.endswith(".age") else requested
    try:
        result_path = plaintext.relative_to(root_location).as_posix()
    except ValueError:
        result_path = str(plaintext)
    return {
        "readable": False,
        "path": result_path,
        "reason": "work_boundary_crossing",
        "hint": (
            "A linked Work path crosses the Work custody boundary. "
            "Resolve the link before reading."
        ),
    }


def _unresolved_work_policy(root: Path, path: Path) -> dict:
    """Describe a Work path that cannot be admitted without registry policy."""
    normalized_root = _normalized_path(root)
    normalized_path = _normalized_path(path)
    plaintext = (
        normalized_path.with_suffix("")
        if normalized_path.name.endswith(".age")
        else normalized_path
    )
    try:
        result_path = plaintext.relative_to(normalized_root).as_posix()
    except ValueError:
        original_plaintext = path.with_suffix("") if path.name.endswith(".age") else path
        result_path = str(original_plaintext)
    return {
        "readable": False,
        "path": result_path,
        "reason": "policy_unavailable",
        "hint": (
            "Work custody policy is unavailable. "
            "Resolve the state registry before reading."
        ),
    }


def _check_sensitive_custody(
    root: Path,
    cfg: dict,
    *,
    requested_path: Path | None = None,
) -> tuple[Path | None, dict | None]:
    """Resolve one registry record before any plaintext reader is used."""
    state_file = str(cfg.get("state_file", "")).replace("\\", "/")
    declared = Path(state_file)
    if not state_file or declared.is_absolute() or ".." in declared.parts:
        return None, None

    requested_target = _normalized_location(root / declared)
    crossing = _work_boundary_crossing(root, requested_target)
    target = _normalized_path(requested_target)
    age_declared = target.name.endswith(".md.age")
    requested_plaintext = (
        requested_target.with_suffix("")
        if requested_target.name.endswith(".age")
        else requested_target
    )
    requested_encrypted = (
        requested_target
        if requested_target.name.endswith(".age")
        else requested_target.with_name(requested_target.name + ".age")
    )
    requires_vault = cfg.get("requires_vault") is True
    plaintext = target.with_suffix("") if age_declared else target
    encrypted = target if age_declared else target.with_name(target.name + ".age")
    if crossing is not None:
        return requested_plaintext, crossing

    if requested_path is not None:
        normalized_request = _normalized_location(requested_path)
        candidates = {
            requested_plaintext,
            requested_encrypted,
        }
        if normalized_request not in candidates:
            return None, None

    result_path = (
        plaintext.relative_to(_normalized_path(root)).as_posix()
        if plaintext.is_relative_to(_normalized_path(root))
        else str(plaintext)
    )
    if requires_vault and not age_declared:
        return plaintext, {
            "readable": False,
            "path": result_path,
            "reason": "declared_protection_conflict",
            "hint": (
                "Encrypted Work custody is inconsistent. "
                "Declare a .md.age state file before reading."
            ),
        }

    plaintext_exists = plaintext.is_file()
    encrypted_exists = encrypted.is_file()
    plaintext_recheck = plaintext.is_file() if requires_vault or age_declared else False
    if (requires_vault or age_declared) and (plaintext_exists or plaintext_recheck):
        return plaintext, {
            "readable": False,
            "path": result_path,
            "reason": (
                "both_copies_present"
                if encrypted_exists
                else "plaintext_without_encrypted"
            ),
            "hint": (
                "Encrypted Work custody is inconsistent. "
                "Resolve the custody conflict before reading plaintext."
            ),
        }
    if requires_vault or age_declared:
        if encrypted_exists:
            return plaintext, {"readable": True, "path": result_path, "sealed": True}
        return plaintext, {
            "readable": False,
            "path": result_path,
            "reason": "file_missing",
            "hint": (
                "File does not exist. "
                "Check vault status: python scripts/vault.py status"
            ),
        }
    if plaintext_exists and encrypted_exists:
        return plaintext, {
            "readable": False,
            "path": result_path,
            "reason": "both_copies_present",
            "hint": (
                "Encrypted Work custody is inconsistent. "
                "Resolve the custody conflict before reading plaintext."
            ),
        }
    if _work_path_under_root(root, plaintext) and encrypted_exists:
        from lib.state_targets import LEGACY_WORK_CAREER_CIPHERTEXT, LEGACY_WORK_CAREER_RECOVERY

        return plaintext, {
            "readable": False,
            "path": result_path,
            "reason": "legacy_work_ciphertext",
            "hint": LEGACY_WORK_CAREER_RECOVERY if f"{result_path}.age" == LEGACY_WORK_CAREER_CIPHERTEXT
            else f"{encrypted.name} is legacy ciphertext. Keep it for owner recovery; the active Work record is plain text.",
        }
    return plaintext, None


def check_file_readable(filepath: str) -> dict:
    """Check if a state file is genuinely readable or a locked placeholder.

    Args:
        filepath: Path string (absolute or relative to ARTHA_DIR).

    Returns:
        dict with keys:
          - readable (bool)
          - path (str)
          - reason (str, only when not readable)
          - hint (str, only when not readable)
    """
    path = Path(filepath)
    artha_dir = Path(
        ARTHA_DIR
        if ARTHA_DIR != _IMPORTED_ARTHA_DIR
        else _config["ARTHA_DIR"]
    )
    if not path.is_absolute():
        path = artha_dir / path
    requested_path = _normalized_location(path)
    crossing = _work_boundary_crossing(artha_dir, requested_path)
    if crossing is not None:
        return crossing
    path = _normalized_path(requested_path)
    artha_dir = _normalized_path(artha_dir)

    result_path = (
        requested_path.relative_to(_normalized_location(artha_dir)).as_posix()
        if requested_path.is_relative_to(_normalized_location(artha_dir))
        else str(requested_path)
    )

    matched_policy = False
    plaintext_policy = False
    for cfg in _load_sensitive_records().values():
        plaintext, custody = _check_sensitive_custody(
            artha_dir, cfg, requested_path=requested_path
        )
        if plaintext is not None:
            matched_policy = True
            plaintext_policy = (
                _work_path_under_root(artha_dir, plaintext)
                and cfg.get("requires_vault") is not True
                and not plaintext.with_name(plaintext.name + ".age").is_file()
                and not plaintext.name.endswith(".age")
            )
        if custody is not None:
            return custody

    if _work_path_under_root(artha_dir, path) and not matched_policy:
        return _unresolved_work_policy(artha_dir, path)

    if plaintext_policy and path.is_file():
        return {"readable": True, "path": result_path}

    if not path.exists() and path.with_name(path.name + ".age").is_file():
        return {"readable": True, "path": result_path, "sealed": True}   # read in memory with `vault.py read`

    if not path.exists():
        return {
            "readable": False,
            "path": result_path,
            "reason": "file_missing",
            "hint": "File does not exist. Check vault status: python scripts/vault.py status",
        }

    # If this path is not a sensitive domain, skip the placeholder check.
    sensitive_domains = _load_sensitive_domains()
    stem = path.stem.replace(".md", "")  # handles both "finance.md" and "finance"
    # Normalise: strip .md from stem in case path is "finance.md"
    if stem.endswith(".md"):
        stem = stem[:-3]

    domain_name = stem
    is_sensitive = any(domain_name == d or path.stem == f"{d}.md" for d in sensitive_domains)

    size = path.stat().st_size

    if not is_sensitive:
        # Non-sensitive file: only check existence
        return {"readable": True, "path": result_path}

    # Sensitive file checks
    # 1. Empty file — clear placeholder
    if size == 0:
        return {
            "readable": False,
            "path": result_path,
            "reason": "empty_placeholder",
            "hint": "File is empty. Vault may be locked. Run: python scripts/vault.py read <domain>",
        }

    # 2. Very small file — likely a stub/placeholder written by vault.py when locked
    if size < _MIN_READABLE_BYTES:
        # Check if the vault lock file exists — if it does, state is locked
        if not LOCK_FILE.exists():
            return {
                "readable": False,
                "path": result_path,
                "reason": "locked_placeholder",
                "hint": (
                    f"File is {size} bytes (too small to be meaningful). "
                    "Vault appears locked. Run: python scripts/vault.py read <domain>"
                ),
            }

    # 3. If vault is unlocked but file is tiny, flag as suspicious
    if size < _MIN_READABLE_BYTES and LOCK_FILE.exists():
        return {
            "readable": False,
            "path": result_path,
            "reason": "suspicious_size",
            "hint": (
                f"File is {size} bytes even though vault is unlocked. "
                "This may indicate a write error. Check state integrity."
            ),
        }

    # 4. File is large enough — check it starts with YAML frontmatter (---) or markdown (#)
    try:
        with open(path, "r", encoding="utf-8", errors="replace") as f:
            first_line = f.readline().strip()
        if first_line and not first_line.startswith(("---", "#", ">")):
            # Could be encrypted ciphertext (age files start with "age-encryption...")
            if first_line.startswith(("age-encryption", "-> X25519")):
                return {
                    "readable": False,
                    "path": result_path,
                    "reason": "encrypted_ciphertext",
                    "hint": "File contains encrypted data (not decrypted). Run: python scripts/vault.py read <domain>",
                }
    except OSError:
        pass  # File readable check: if we can't read it, report not readable

    return {"readable": True, "path": result_path}


def check_all_sensitive() -> list[dict]:
    """Check all sensitive domain state files. Returns list of results."""
    records = _load_sensitive_records()
    root = Path(_config["ARTHA_DIR"])
    handled_work_paths: set[Path] = set()
    if records:
        results = []
        for cfg in records.values():
            plaintext, custody = _check_sensitive_custody(root, cfg)
            if plaintext is None:
                continue
            if _work_path_under_root(root, plaintext):
                handled_work_paths.add(_normalized_location(plaintext))
            if custody is not None:
                results.append(custody)
                continue
            results.append(check_file_readable(str(plaintext)))
    else:
        results = []
        for domain in _load_sensitive_domains():
            path = Path(_config["STATE_DIR"]) / f"{domain}.md"
            results.append(check_file_readable(str(path)))

    work_root = root / "state" / "work"
    if _work_link(work_root):
        crossing = _work_boundary_crossing(root, work_root)
        if crossing is not None and _normalized_location(work_root) not in handled_work_paths:
            results.append(crossing)
        return results
    if work_root.is_dir():
        candidates = []
        for parent, directories, files in os.walk(work_root, followlinks=False):
            for name in directories[:]:
                path = Path(parent) / name
                if _work_link(path):
                    candidates.append(path)
                    directories.remove(name)
            candidates.extend(path for name in files if (path := Path(parent) / name).match("*.md"))
        seen: set[Path] = set()
        for path in candidates:
            location = _normalized_location(path)
            if location in seen:
                continue
            seen.add(location)
            if not path.is_file():
                if not _work_link(path):
                    continue
            crossing = _work_boundary_crossing(root, path)
            if crossing is not None:
                if location not in handled_work_paths:
                    results.append(crossing)
                continue
            if location not in handled_work_paths:
                results.append(_unresolved_work_policy(root, path))
    return results
