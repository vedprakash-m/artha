#!/usr/bin/env python3
"""
detect_environment.py — Artha runtime environment detection
============================================================
Probes the runtime environment and returns a JSON capability manifest.
This is a pure sensing module — it reports facts, makes no decisions.

Usage:
  python scripts/detect_environment.py           # prints JSON manifest
  python scripts/detect_environment.py --debug   # includes raw detection signals
  python scripts/detect_environment.py --no-cache  # force fresh probe (ignores cache)

Output JSON structure:
  {
    "environment": "local_mac" | "local_windows" | "local_linux" | "cowork_vm" | "unknown",
    "capabilities": {
      "filesystem_writable": bool,
      "age_installed": bool,
      "keyring_functional": bool,
      "network_google": bool,
      "network_microsoft": bool,
      "network_apple": bool
    },
    "degradations": ["vault_decrypt_unavailable", ...],
    "probed_at": "<ISO timestamp>"
  }

Cache: tmp/.env_manifest.json — 5-minute TTL. Cold probe cost: ~2s worst case.

"""

from __future__ import annotations

import argparse
import json
import os
import platform
import shutil
import socket
import stat
import sys
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Optional

# ---------------------------------------------------------------------------
# Constants
# ---------------------------------------------------------------------------

_ARTHA_DIR = Path(__file__).resolve().parent.parent
_STATE_DIR  = _ARTHA_DIR / "state"
_TMP_DIR    = _ARTHA_DIR / "tmp"
_CACHE_FILE = _TMP_DIR / ".env_manifest.json"
_CACHE_TTL_SECONDS = 300  # 5 minutes

_NETWORK_TIMEOUT = 3  # seconds, per TCP probe

# Cowork VM detection signals
_COWORK_MARKER_PATH = "/var/cowork"
_COWORK_ENV_VAR     = "COWORK_SESSION_ID"


# ---------------------------------------------------------------------------
# Data contract
# ---------------------------------------------------------------------------

@dataclass
class EnvironmentManifest:
    """Immutable snapshot of runtime capabilities."""
    environment: str          # "local_mac" | "local_windows" | "local_linux" | "cowork_vm" | "unknown"
    capabilities: dict        # capability flags
    degradations: list        # human-readable degradation strings
    detection_signals: dict   # raw probe values (populated in debug mode)
    probed_at: str            # ISO timestamp
    diagnostics: dict | None = None

    def to_dict(self, include_signals: bool = False) -> dict:
        d = {
            "environment":  self.environment,
            "capabilities": self.capabilities,
            "degradations": self.degradations,
            "probed_at":    self.probed_at,
        }
        if self.diagnostics:
            d["diagnostics"] = self.diagnostics
        if include_signals:
            d["detection_signals"] = self.detection_signals
        return d


# ---------------------------------------------------------------------------
# Probes — each returns (result: bool, raw_value: str)
# ---------------------------------------------------------------------------

def _probe_cowork_marker() -> tuple[bool, str]:
    """Check for Cowork VM marker directory or env var."""
    if os.path.isdir(_COWORK_MARKER_PATH):
        return True, f"dir:{_COWORK_MARKER_PATH}"
    session_id = os.environ.get(_COWORK_ENV_VAR, "")
    if session_id:
        return True, f"env:{_COWORK_ENV_VAR}={session_id[:8]}..."
    return False, "absent"


def _probe_filesystem_writable() -> tuple[bool, str]:
    """Check if state/ is writable via a transient write probe."""
    probe_path = _STATE_DIR / ".env_write_probe"
    try:
        _STATE_DIR.mkdir(parents=True, exist_ok=True)
        probe_path.write_text("probe", encoding="utf-8")
        # Cleanup is best-effort — some mounts (e.g. Cowork VM FUSE mounts)
        # allow writes but not deletes. A delete failure does NOT mean the
        # filesystem is read-only; Artha's state updates use write_text on
        # existing files, which works fine on such mounts.
        try:
            probe_path.unlink()
        except (OSError, PermissionError):
            pass
        return True, "writable"
    except (OSError, PermissionError) as exc:
        return False, f"read_only:{exc.__class__.__name__}"


def _is_local_resident_path(path: Path) -> bool:
    """Return whether a path can be probed without touching a network location."""
    raw = os.fspath(path)
    if raw.startswith(("\\\\", "//")):
        return False
    if sys.platform != "win32":
        return True

    drive = os.path.splitdrive(raw)[0]
    if not drive:
        return False
    try:
        import ctypes

        drive_type = ctypes.windll.kernel32.GetDriveTypeW(f"{drive}\\")
    except (AttributeError, OSError):
        return False
    # DRIVE_REMOVABLE, DRIVE_FIXED, DRIVE_CDROM, DRIVE_RAMDISK.
    return drive_type in {2, 3, 5, 6}


def _inspect_launcher_location(path: Path) -> tuple[bool | None, str]:
    """Inspect launcher path components without following links or junctions."""
    parts = path.parts
    if not parts:
        return None, "location could not be verified"

    if sys.platform == "win32":
        current = Path(parts[0])
        leaf = None
        for part in parts[1:]:
            current /= part
            try:
                entries = os.scandir(current.parent)
                try:
                    items = list(entries)
                finally:
                    close = getattr(entries, "close", None)
                    if close is not None:
                        close()
            except OSError:
                return None, "inaccessible"
            entry = next((item for item in items if item.name == part), None)
            if entry is None:
                case_matches = [
                    item
                    for item in items
                    if item.name.casefold() == part.casefold()
                ]
                if len(case_matches) > 1:
                    return None, "location could not be verified"
                if not case_matches:
                    return None, "missing"
                entry = case_matches[0]
            current = Path(entry.path)
            try:
                if entry.is_symlink():
                    return None, "location could not be verified"
                leaf = entry.stat(follow_symlinks=False)
            except OSError:
                return None, "inaccessible"
            attributes = getattr(leaf, "st_file_attributes", 0)
            unsafe_attributes = 0
            for name, fallback in (
                ("FILE_ATTRIBUTE_REPARSE_POINT", 0x400),
                ("FILE_ATTRIBUTE_OFFLINE", 0x1000),
                ("FILE_ATTRIBUTE_RECALL_ON_OPEN", 0x40000),
                ("FILE_ATTRIBUTE_RECALL_ON_DATA_ACCESS", 0x400000),
            ):
                unsafe_attributes |= getattr(stat, name, fallback)
            if attributes & unsafe_attributes:
                return None, "location could not be verified"

        if leaf is None or not stat.S_ISREG(leaf.st_mode):
            return False, "not_regular_file"
        return True, "present"

    current = Path(parts[0])
    leaf = None
    for index, part in enumerate(parts):
        if index:
            current /= part
        try:
            leaf = os.lstat(current)
        except FileNotFoundError:
            return False, "missing"
        except OSError:
            return None, "inaccessible"
        if stat.S_ISLNK(leaf.st_mode):
            return None, "location could not be verified"

    if leaf is None or not stat.S_ISREG(leaf.st_mode):
        return False, "not_regular_file"
    return True, "present"


def _probe_age_installed(
    *,
    passive: bool = False,
) -> tuple[bool | None, str]:
    """Check for age without a PATH search during passive diagnosis."""
    if not passive:
        path = shutil.which("age")
        return bool(path), path or "not_found"

    candidates: list[tuple[Path, str]] = []
    try:
        if sys.platform == "win32":
            candidates.append(
                (Path.home() / ".artha-tools" / "age" / "age.exe", "portable")
            )
    except (RuntimeError, KeyError, OSError):
        return None, "unknown:inaccessible_profile"
    else:
        if sys.platform != "win32":
            candidates.extend(
                [
                    (Path("/opt/homebrew/bin/age"), "resident"),
                    (Path("/usr/local/bin/age"), "resident"),
                ]
            )

    for candidate, label in candidates:
        if not _is_local_resident_path(candidate):
            continue
        present, location_status = _inspect_launcher_location(candidate)
        if present:
            return True, label
        if present is None:
            return None, f"unknown:{location_status}"
    return None, "unknown:not_found_local"


def _expected_venv_python() -> Path:
    """Return the prescribed external venv interpreter for this platform."""
    override = os.environ.get("ARTHA_PYTHON")
    if override:
        return Path(override)
    root = Path.home() / ".artha-venvs"
    if sys.platform == "win32":
        return root / ".venv-win" / "Scripts" / "python.exe"
    return root / ".venv" / "bin" / "python3"


def _python_runtime_diagnostics() -> dict:
    """Describe the running interpreter and prescribed launcher independently."""
    raw_executable = sys.executable
    try:
        expected = _expected_venv_python()
    except (RuntimeError, KeyError, OSError):
        expected = None
    running_path = Path(raw_executable)
    running: dict = {
        "path": raw_executable,
        "ok": None,
        "status": "unknown",
        "present": None,
        "ready": None,
    }
    prescribed: dict = {
        "path": str(expected) if expected is not None else None,
        "ok": None,
        "status": "inaccessible_profile" if expected is None else "unknown",
        "present": None,
        "ready": None,
    }

    if running_path.is_absolute() and _is_local_resident_path(running_path):
        running["present"], running["status"] = _inspect_launcher_location(
            running_path
        )
        running["ok"] = running["present"]
    else:
        running["status"] = "unverified_nonlocal_or_alias"

    if expected is not None:
        if _is_local_resident_path(expected):
            prescribed["present"], prescribed["status"] = _inspect_launcher_location(
                expected
            )
            prescribed["ok"] = prescribed["present"]
        else:
            prescribed["status"] = "unverified_nonlocal"

    return {"running_python": running, "prescribed_python": prescribed}


def _probe_python_runtime() -> tuple[bool, str]:
    """Diagnose launcher readiness without repairing or replacing it."""
    running_path = Path(sys.executable)
    if (
        not running_path.is_absolute()
        or not _is_local_resident_path(running_path)
    ):
        return False, "unknown"
    details = _python_runtime_diagnostics()
    running = details["running_python"]
    prescribed = details["prescribed_python"]
    if (
        running["status"] in {"inaccessible", "inaccessible_profile"}
        or prescribed["status"] in {"inaccessible", "inaccessible_profile"}
    ):
        return False, "inaccessible_profile"
    if (
        running["status"] == "location could not be verified"
        or prescribed["status"] == "location could not be verified"
    ):
        return False, "location could not be verified"
    if prescribed["path"] is None:
        return False, "inaccessible_profile"
    same_as_prescribed = Path(running["path"]) == Path(prescribed["path"])
    if same_as_prescribed and running["ok"] is False:
        return False, "broken_venv_redirect"
    if running["ok"] is not True:
        return False, "unknown"
    if prescribed["ok"] is not True:
        return (
            (False, "prescribed_venv_missing")
            if prescribed["ok"] is False
            else (False, "unknown")
        )

    if same_as_prescribed:
        return True, "venv"
    if sys.prefix != sys.base_prefix:
        return True, "alternate_venv"
    return True, "executable_interpreter"


def _probe_keyring_functional() -> tuple[bool, str]:
    """Check whether the credential store exposes the vault key."""
    try:
        import keyring as _kr
        backend_value = _kr.get_password(
            "artha-keyring-probe", "detect-environment"
        )
        key = _kr.get_password("age-key", "artha")
        if key is None:
            return False, "age_key_missing"
        decrypt_ok, decrypt_raw = _probe_synthetic_decrypt(key)
        if not decrypt_ok:
            return False, decrypt_raw
        return True, "functional"
    except ImportError:
        return False, "keyring_not_installed"
    except SystemExit as exc:
        return False, f"backend_error:{exc.__class__.__name__}"
    except Exception as exc:
        return False, f"backend_error:{exc.__class__.__name__}"


def _probe_synthetic_decrypt(key: str) -> tuple[bool, str]:
    """Prove that the keyring key can decrypt a newly encrypted synthetic value."""
    try:
        from foundation import (
            age_decrypt_string,
            age_encrypt_string,
            get_public_key,
        )

        ciphertext = age_encrypt_string(
            get_public_key(),
            "artha-keyring-synthetic-decrypt",
        )
        plaintext = age_decrypt_string(key, ciphertext)
        if plaintext != "artha-keyring-synthetic-decrypt":
            return False, "synthetic_decrypt_mismatch"
        return True, "synthetic_decrypt_verified"
    except (Exception, SystemExit) as exc:
        return False, f"synthetic_decrypt_failed:{exc.__class__.__name__}"


def _probe_network(host: str, port: int) -> tuple[bool, str]:
    """TCP SYN probe. No data sent, no credentials transmitted."""
    try:
        with socket.create_connection((host, port), timeout=_NETWORK_TIMEOUT):
            return True, f"reachable:{host}:{port}"
    except (OSError, socket.timeout) as exc:
        return False, f"blocked:{exc.__class__.__name__}"


# ---------------------------------------------------------------------------
# Classification — defensive: ambiguity defaults to strict mode
# ---------------------------------------------------------------------------

def _classify_environment(signals: dict) -> str:
    """Classify the runtime environment from probe signals."""
    if signals.get("cowork_marker"):
        return "cowork_vm"

    sys_platform = signals.get("platform", "")

    if sys_platform == "Darwin":
        return "local_mac"
    elif sys_platform == "Windows":
        return "local_windows"
    elif sys_platform == "Linux":
        if signals.get("filesystem_writable") is False:
            return "cowork_vm"   # Strong signal: read-only FS + Linux
        if (signals.get("age_installed")
                and signals.get("keyring_functional")
                and signals.get("filesystem_writable")):
            return "local_linux"
        return "unknown"         # Defensive: don't auto-downgrade
    else:
        return "unknown"


def _build_degradations(capabilities: dict) -> list[str]:
    """Translate False capability flags into human-readable degradation strings."""
    degradations: list[str] = []
    if capabilities.get("filesystem_writable") is False:
        degradations.append("vault_decrypt_unavailable")
        degradations.append("state_writes_disabled")
        degradations.append("audit_log_disabled")
    if capabilities.get("age_installed") is False:
        degradations.append("encrypted_state_inaccessible")
    if capabilities.get("keyring_functional") is False:
        degradations.append("credential_store_unavailable")
    if capabilities.get("network_microsoft") is False:
        degradations.append("outlook_mail_unavailable")
        degradations.append("ms_todo_sync_unavailable")
    if capabilities.get("network_apple") is False:
        degradations.append("icloud_mail_unavailable")
        degradations.append("icloud_calendar_unavailable")
    return degradations


# ---------------------------------------------------------------------------
# Public API
# ---------------------------------------------------------------------------

def detect(
    skip_network: bool = False,
    *,
    passive: bool = False,
) -> EnvironmentManifest:
    """
    Run all environment probes and return an EnvironmentManifest.

    Idempotent and side-effect-free (write probe file is created and immediately
    removed). Safe to call in any context.

    Args:
        skip_network: Skip TCP connectivity probes (faster, for unit tests).
                      When skipped, network capabilities optimistically report True.
    """
    from datetime import datetime, timezone as _tz
    probed_at = datetime.now(_tz.utc).isoformat()

    # --- Run probes ---
    cowork_marker, cowork_raw = _probe_cowork_marker()
    fs_writable = fs_raw = None
    if not passive:
        fs_writable, fs_raw = _probe_filesystem_writable()
    if passive:
        age_installed, age_raw = _probe_age_installed(passive=True)
    else:
        age_installed, age_raw = _probe_age_installed()
    keyring_ok = keyring_raw = None
    if not passive:
        keyring_ok, keyring_raw = _probe_keyring_functional()
    python_ok = None
    python_raw = None
    if passive:
        _, python_raw = _probe_python_runtime()
        python_diagnostics = _python_runtime_diagnostics()

    if passive:
        net_google, net_google_raw = None, "not_probed:passive"
        net_ms,     net_ms_raw     = None, "not_probed:passive"
        net_apple,  net_apple_raw  = None, "not_probed:passive"
    elif skip_network:
        net_google, net_google_raw = True,  "skipped"
        net_ms,     net_ms_raw     = True,  "skipped"
        net_apple,  net_apple_raw  = True,  "skipped"
    else:
        net_google, net_google_raw = _probe_network("gmail.googleapis.com", 443)
        net_ms,     net_ms_raw     = _probe_network("graph.microsoft.com",  443)
        net_apple,  net_apple_raw  = _probe_network("imap.mail.me.com",     993)

    # --- Signals for classification ---
    signals = {
        "cowork_marker":       cowork_marker,
        "filesystem_writable": fs_writable,
        "age_installed":       age_installed,
        "keyring_functional":  keyring_ok,
        "network_google":      net_google,
        "network_microsoft":   net_ms,
        "network_apple":       net_apple,
        "platform":            platform.system(),
    }

    environment = _classify_environment(signals)

    capabilities = {
        "filesystem_writable": fs_writable,
        "age_installed":       age_installed,
        "keyring_functional":  keyring_ok,
        "network_google":      net_google,
        "network_microsoft":   net_ms,
        "network_apple":       net_apple,
    }

    detection_signals = {
        "cowork_marker_raw":     cowork_raw,
        "filesystem_raw":        fs_raw if fs_raw is not None else "not_probed:passive",
        "age_raw":               age_raw,
        "keyring_raw":           keyring_raw if keyring_raw is not None else "not_probed:passive",
        "network_google_raw":    net_google_raw,
        "network_microsoft_raw": net_ms_raw,
        "network_apple_raw":     net_apple_raw,
        "platform_raw":          (
            "not_probed:passive"
            if passive
            else platform.platform()
        ),
    }
    if keyring_raw is not None:
        detection_signals.update({
            "keyring_backend_available": not keyring_raw.startswith(
                ("backend_error:", "keyring_not_installed")
            ),
            "keyring_key_present": (
                False
                if keyring_raw == "age_key_missing"
                else True
                if keyring_raw == "functional"
                or keyring_raw.startswith("synthetic_decrypt_")
                else None
            ),
            "keyring_synthetic_decrypt_ok": keyring_ok is True,
        })
    else:
        detection_signals.update({
            "keyring_backend_available": None,
            "keyring_key_present": None,
            "keyring_synthetic_decrypt_ok": None,
        })
    if passive:
        detection_signals["python_runtime_raw"] = python_raw

    return EnvironmentManifest(
        environment=environment,
        capabilities=capabilities,
        degradations=_build_degradations(capabilities),
        detection_signals=detection_signals,
        probed_at=probed_at,
        diagnostics=(
            {
                "age_runtime": {
                    "ok": age_installed,
                    "status": age_raw,
                },
                "python_runtime": python_raw,
                "python_runtime_ok": python_ok,
                **python_diagnostics,
            }
            if passive
            else None
        ),
    )


def detect_cached(
    force_refresh: bool = False,
    skip_network: bool = False,
    passive: bool = False,
) -> EnvironmentManifest:
    """
    Return a cached manifest if fresh (< 5 min), otherwise re-probe.
    Cache stored in tmp/.env_manifest.json.
    """
    if not passive and not force_refresh and _CACHE_FILE.exists():
        try:
            cache_mtime = _CACHE_FILE.stat().st_mtime
            if (time.time() - cache_mtime) < _CACHE_TTL_SECONDS:
                data = json.loads(_CACHE_FILE.read_text(encoding="utf-8"))
                return EnvironmentManifest(
                    environment=data["environment"],
                    capabilities=data["capabilities"],
                    degradations=data["degradations"],
                    detection_signals=data.get("detection_signals", {}),
                    probed_at=data.get("probed_at", ""),
                    diagnostics=data.get("diagnostics"),
                )
        except (json.JSONDecodeError, KeyError, OSError):
            pass  # Stale or corrupt — fall through to fresh probe

    manifest = detect(skip_network=skip_network, passive=passive)

    # Write cache (non-critical: failures are silently ignored)
    if passive:
        return manifest
    try:
        _TMP_DIR.mkdir(parents=True, exist_ok=True)
        _CACHE_FILE.write_text(
            json.dumps(manifest.to_dict(include_signals=True), indent=2),
            encoding="utf-8",
        )
    except OSError:
        pass

    return manifest


def detect_json(
    debug: bool = False,
    skip_network: bool = False,
    passive: bool = False,
) -> str:
    """CLI entry point — returns manifest as JSON string (always fresh probe).

    Output is compact (no indentation) when stdout is not a TTY (i.e. piped
    to a script or tool), and pretty-printed when writing to an interactive
    terminal.  Pass --pretty to force indented output regardless.
    """
    manifest = detect_cached(
        force_refresh=True,
        skip_network=skip_network,
        passive=passive,
    )
    indent = 2 if sys.stdout.isatty() else None
    sep = None if indent else (',', ':')
    return json.dumps(manifest.to_dict(include_signals=debug), indent=indent, separators=sep)


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------

def main() -> None:
    parser = argparse.ArgumentParser(
        description="Detect Artha runtime environment and print capability manifest as JSON."
    )
    parser.add_argument(
        "--debug",
        action="store_true",
        help="Include raw detection signals in output",
    )
    parser.add_argument(
        "--pretty",
        action="store_true",
        help="Force indented (pretty-print) JSON output even when piped",
    )
    parser.add_argument(
        "--no-cache",
        action="store_true",
        help="Force fresh probe, ignoring cached result",
    )
    parser.add_argument(
        "--skip-network",
        action="store_true",
        help="Skip network connectivity probes (faster, skips TCP probes)",
    )
    parser.add_argument(
        "--passive",
        action="store_true",
        help="Use local observations only and do not write a cache",
    )
    args = parser.parse_args()
    passive = args.passive or os.environ.get("ARTHA_PREFLIGHT_READ_ONLY") == "1"

    if args.no_cache:
        manifest = detect(skip_network=args.skip_network, passive=passive)
        indent = 2 if (args.pretty or sys.stdout.isatty()) else None
        sep = None if indent else (',', ':')
        print(json.dumps(manifest.to_dict(include_signals=args.debug), indent=indent, separators=sep))
    else:
        output = detect_json(
            debug=args.debug,
            skip_network=args.skip_network,
            passive=passive,
        )
        if args.pretty and '\n' not in output:
            # Re-indent if compact form was returned
            output = json.dumps(json.loads(output), indent=2)
        print(output)


if __name__ == "__main__":
    main()
