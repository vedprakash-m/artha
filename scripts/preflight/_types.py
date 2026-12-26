"""preflight/_types.py — Shared dataclass, helpers, constants for the preflight package."""
from __future__ import annotations

import os
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
from pathlib import Path

try:
    from lib.workiq_release import WORKIQ_VERSION_PIN
except ModuleNotFoundError as exc:
    if exc.name != "lib.workiq_release":
        raise
    WORKIQ_VERSION_PIN = None

ARTHA_DIR   = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
SCRIPTS_DIR = os.path.join(ARTHA_DIR, "scripts")
STATE_DIR   = os.path.join(ARTHA_DIR, "state")
TOKEN_DIR   = os.path.join(ARTHA_DIR, ".tokens")
LOCK_FILE          = os.path.join(ARTHA_DIR, ".artha-decrypted")
WORKIQ_CACHE_FILE = ""  # Optional test override; default is resolved in machine-local Work storage.
WORKIQ_CACHE_MAX_AGE = 86400  # 24 hours
TOKEN_EXPIRY_WARN_SECONDS = 300  # Warn when token expires within 5 minutes

_SUBPROCESS_ENV = {**os.environ, "PYTHONIOENCODING": "utf-8"}
_REQUEST_READ_ONLY: ContextVar[bool | None] = ContextVar("preflight_read_only", default=None)
_REQUEST_CONNECTED: ContextVar[bool | None] = ContextVar("preflight_connected", default=None)


def read_only_mode(default: bool = False) -> bool:
    """Use the active request mode, falling back to a legacy check flag."""
    current = _REQUEST_READ_ONLY.get()
    return default if current is None else current


def connected_mode(default: bool = False) -> bool:
    current = _REQUEST_CONNECTED.get()
    return default if current is None else current


@contextmanager
def preflight_mode(requested: bool | None, default: bool = False, *, connected: bool = False):
    """Scope mode to this call without allowing nested calls to widen it."""
    outer_read_only = _REQUEST_READ_ONLY.get()
    outer_connected = _REQUEST_CONNECTED.get()
    effective_read_only = bool(default if requested is None else requested) or outer_read_only is True
    effective_connected = connected if outer_connected is None else outer_connected and connected
    token = _REQUEST_READ_ONLY.set(effective_read_only)
    connected_token = _REQUEST_CONNECTED.set(effective_connected)
    try:
        yield effective_read_only
    finally:
        _REQUEST_CONNECTED.reset(connected_token)
        _REQUEST_READ_ONLY.reset(token)

def _rel(path: str) -> str:
    """Return path relative to ARTHA_DIR (uses $ARTHA_DIR prefix for display).

    Avoids leaking username / absolute directory structure in console output.
    Falls back to the basename if the path isn't under ARTHA_DIR.
    """
    try:
        rel = os.path.relpath(path, ARTHA_DIR)
        # relpath on a different drive (Windows) may return an absolute path
        if rel.startswith("..") or os.path.isabs(rel):
            return os.path.basename(path)
        return "$ARTHA_DIR/" + rel.replace(os.sep, "/")
    except ValueError:
        return os.path.basename(path)


@dataclass
class CheckResult:
    name: str
    severity: str  # "P0" or "P1"
    passed: bool
    message: str
    fix_hint: str = ""
    auto_fixed: bool = False
    status: str = ""
    reason: str = ""
    observed_at: str | None = None

    @property
    def ok(self) -> bool:
        return self.passed


_REQUIRED_DEPS: dict[str, str] = {
    "yaml":       "pyyaml",
    "keyring":    "keyring",
    "bs4":        "beautifulsoup4",
    "requests":   "requests",
    "google":     "google-auth",
}
