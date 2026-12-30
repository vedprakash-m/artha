"""
_bootstrap.py — Artha cross-platform venv entry helper

Provides a single importable function that scripts call at their very top
to ensure they run inside the correct Python virtual environment.

Replaces ~30 lines of copy-pasted venv boilerplate in every script.

IMPORTANT: This module MUST use only stdlib (os, sys, pathlib, subprocess)
because it runs BEFORE the venv is activated — third-party packages are not
yet importable.

Usage in scripts:
    # Minimal (standard mode): re-exec in venv if not already there
    from _bootstrap import reexec_in_venv
    reexec_in_venv()

    # Preflight mode: create venv if missing, install requirements, then re-exec
    from _bootstrap import reexec_in_venv
    reexec_in_venv(mode="preflight")

    # Lightweight mode: only set ARTHA_DIR env var, no venv re-exec
    from _bootstrap import setup_artha_dir
    ARTHA_DIR = setup_artha_dir()

Modes:
    standard   — re-exec inside venv; abort if venv missing (scripts should not run raw)
    preflight  — create venv + install scripts/requirements.txt if absent, then re-exec
    lightweight — only resolve and return ARTHA_DIR (for scripts requiring no venv libs)

Ref: standardization.md §7.3, T-1A.2.x
"""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

# Canonical project root (two levels up from scripts/_bootstrap.py)
ARTHA_DIR: Path = Path(__file__).resolve().parent.parent

# Venv locations (outside the OneDrive sync folder — never inside the repo)
_VENV_POSIX: Path = Path.home() / ".artha-venvs" / ".venv"
_VENV_WIN: Path = Path.home() / ".artha-venvs" / ".venv-win"

_REQUIREMENTS: Path = ARTHA_DIR / "scripts" / "requirements.txt"


def _in_venv() -> bool:
    """Return True if running inside a virtual environment."""
    return (
        hasattr(sys, "real_prefix")
        or (hasattr(sys, "base_prefix") and sys.base_prefix != sys.prefix)
    )


def _venv_python() -> Path:
    """Return the venv Python executable path for the current platform."""
    override = os.environ.get("ARTHA_PYTHON")
    if override:
        return Path(override).expanduser()
    if sys.platform == "win32":
        return _VENV_WIN / "Scripts" / "python.exe"
    return _VENV_POSIX / "bin" / "python3"


def _launcher_key(path: Path) -> str:
    """Identify a launcher without resolving distinct virtualenv links."""
    return os.path.normcase(os.path.abspath(os.path.expanduser(os.fspath(path))))


def _same_venv_python(override: Path) -> bool:
    if _launcher_key(Path(sys.executable)) == _launcher_key(override):
        return True
    if not _in_venv():
        return False
    name = override.name.casefold()
    if name.endswith(".exe"):
        name = name[:-4]
    if name != "python" and name != "python3" and not (
        name.startswith("python3.") and name[len("python3."):].isdigit()
    ):
        return False
    if override.parent.name.casefold() not in {"bin", "scripts"}:
        return False
    return _launcher_key(override.parent.parent) == _launcher_key(Path(sys.prefix))


def _module_argv(original: list[str], args: list[str], spec: str | None) -> list[str] | None:
    index = 1
    while index < len(original):
        option = original[index]
        if option in {"-W", "-X", "--check-hash-based-pycs"}:
            index += 2
            continue
        if option.startswith("--check-hash-based-pycs="):
            index += 1
            continue
        if not option.startswith("-") or option.startswith("--") or option == "-":
            return None
        for offset, flag in enumerate(option[1:], start=2):
            if flag == "m":
                module = option[offset:]
                if not module:
                    index += 1
                    if index == len(original):
                        return None
                    module = original[index]
                if not module or (spec and spec not in {module, f"{module}.__main__"}):
                    return None
                if list(original[index + 1:]) != list(args):
                    return None
                return list(original[1:])
            if flag in {"W", "X"}:
                if offset == len(option):
                    index += 1
                break
            if flag not in "bBdEiIOPqRsSuvx":
                return None
        index += 1
    return None


def _reexec_argv() -> list[str] | None:
    """Keep module and interpreter options when Python supplied the original argv."""
    if not sys.argv or sys.argv[0] in {"", "-", "-c"}:
        return None
    original = list(getattr(sys, "orig_argv", ()))
    if sys.argv[0] == "-m":
        # Python sets this placeholder while importing a package's __init__.
        return _module_argv(original, sys.argv[1:], None) if original else None
    main = sys.modules.get("__main__")
    main_file = getattr(main, "__file__", None)
    if original and main_file and _launcher_key(Path(sys.argv[0])) == _launcher_key(Path(main_file)):
        spec = getattr(getattr(main, "__spec__", None), "name", None)
        if spec:
            return _module_argv(original, sys.argv[1:], spec)
        return original[1:]
    if main_file and _launcher_key(Path(sys.argv[0])) == _launcher_key(Path(main_file)):
        if getattr(getattr(main, "__spec__", None), "name", None):
            return None
    return sys.argv


def _validated_override() -> Path | None:
    raw = os.environ.get("ARTHA_PYTHON")
    if not raw:
        return None
    override = Path(raw).expanduser()
    try:
        regular = override.is_file()
    except OSError:
        regular = False
    if not regular:
        print(
            f"ERROR: ARTHA_PYTHON is not a regular file: {override}",
            file=sys.stderr,
        )
        raise SystemExit(1)
    return override


def _create_venv_and_install() -> None:
    """Create the venv (if absent) and install requirements.txt."""
    if os.environ.get("ARTHA_PYTHON"):
        print(
            f"ERROR: ARTHA_PYTHON does not exist: {_venv_python()}",
            file=sys.stderr,
        )
        raise SystemExit(1)
    venv_dir = _VENV_WIN if sys.platform == "win32" else _VENV_POSIX
    venv_dir.parent.mkdir(parents=True, exist_ok=True)

    if not venv_dir.exists():
        print(f"Creating venv at {venv_dir} …", file=sys.stderr)
        subprocess.run(
            [sys.executable, "-m", "venv", str(venv_dir)],
            check=True,
        )

    venv_py = _venv_python()
    if not venv_py.exists():
        print(
            f"ERROR: venv created but Python not found at {venv_py}",
            file=sys.stderr,
        )
        sys.exit(1)

    if _REQUIREMENTS.exists():
        print("Installing requirements …", file=sys.stderr)
        subprocess.run(
            [str(venv_py), "-m", "pip", "install", "--quiet", "-r", str(_REQUIREMENTS)],
            check=True,
        )


def _ensure_deps_installed() -> None:
    """Verify critical project dependencies are importable. If any are missing,
    run `pip install -r requirements.txt` to repair the venv in-place.

    Called only in 'preflight' mode to avoid slowing down normal script startup.
    Uses only stdlib (importlib.util + subprocess) — safe to call pre-import.
    Fails with a nonzero exit if requirements cannot be installed or remain unavailable.
    """
    import importlib.util

    # Minimal check set — these packages cause the most common cascade failures
    _CHECK_MODULES = ["yaml", "keyring", "bs4", "requests"]
    missing = [m for m in _CHECK_MODULES if importlib.util.find_spec(m) is None]

    if not missing:
        return  # venv is healthy

    print(
        f"[bootstrap] Missing packages detected: {missing}\n"
        f"[bootstrap] Repairing venv — running pip install -r requirements.txt ...",
        file=sys.stderr,
    )
    if _REQUIREMENTS.exists():
        result = subprocess.run(
            [sys.executable, "-m", "pip", "install", "--quiet", "-r", str(_REQUIREMENTS)],
            check=False,
        )
        if result.returncode != 0:
            print(
                f"[bootstrap] ERROR: pip install failed with exit code {result.returncode}.\n"
                f"[bootstrap] Fix: pip install -r {_REQUIREMENTS}",
                file=sys.stderr,
            )
            raise SystemExit(1)
    else:
        print(
            f"[bootstrap] ERROR: requirements.txt not found at {_REQUIREMENTS}.\n"
            "[bootstrap] Cannot auto-repair venv. Install packages manually.",
            file=sys.stderr,
        )
        raise SystemExit(1)

    still_missing = [m for m in _CHECK_MODULES if importlib.util.find_spec(m) is None]
    if still_missing:
        print(
            f"[bootstrap] ERROR: dependencies remain unavailable after install: {still_missing}",
            file=sys.stderr,
        )
        raise SystemExit(1)


def reexec_in_venv(mode: str = "standard") -> None:
    """
    Ensure this script runs inside the Artha venv.

    Args:
        mode: "standard" (default) | "preflight" | "lightweight"

    In "standard" mode:
        - If already in a venv, do nothing (assume correct venv).
        - If venv exists, os.execv into it with the same invocation when replayable.
        - If venv missing, print an error and sys.exit(1).

    In "preflight" mode:
        - If already in a venv, do nothing.
        - If venv missing, create it and install requirements.txt first.
        - Then os.execv into the venv Python.

    In "lightweight" mode:
        - Never re-exec; just return ARTHA_DIR for caller's use.
        - Useful for scripts that only need ARTHA_DIR, not venv packages.
    """
    if mode == "lightweight":
        os.environ.setdefault("ARTHA_DIR", str(ARTHA_DIR))
        return

    # CI / container environments: skip venv re-exec when deps are already installed
    if os.environ.get("ARTHA_NO_REEXEC"):
        os.environ.setdefault("ARTHA_DIR", str(ARTHA_DIR))
        return

    override = _validated_override()
    override_matches_running = False
    if override is not None:
        override_matches_running = _same_venv_python(override)
    reexec_target = os.environ.get("ARTHA_BOOTSTRAP_REEXEC_TARGET")
    if (
        override is not None
        and reexec_target
        and reexec_target == _launcher_key(override)
    ):
        os.environ.setdefault("ARTHA_DIR", str(ARTHA_DIR))
        return
    if override_matches_running:
        os.environ.setdefault("ARTHA_DIR", str(ARTHA_DIR))
        if mode == "preflight":
            _ensure_deps_installed()
        return
    if _in_venv() and override is None:
        # Already in a venv — verify critical dependencies are installed.
        # This guards against stale venvs after a `git pull` that added new deps.
        os.environ.setdefault("ARTHA_DIR", str(ARTHA_DIR))
        if mode == "preflight":
            _ensure_deps_installed()
        return

    venv_py = _venv_python()

    reexec_argv = _reexec_argv()
    if reexec_argv is None:
        print(
            f"ERROR: nothing was run or saved; run this command with {venv_py}.",
            file=sys.stderr,
        )
        raise SystemExit(1)

    if mode == "preflight":
        if not venv_py.exists():
            _create_venv_and_install()
    elif not venv_py.exists():
        print(
            f"ERROR: Artha venv not found at {venv_py}\n"
            f"  Run setup first: python scripts/preflight.py\n"
            f"  Or: python -m venv ~/.artha-venvs/.venv && "
            f"pip install -r scripts/requirements.txt",
            file=sys.stderr,
        )
        sys.exit(1)

    # Re-exec this invocation inside the venv Python, preserving module options.
    os.environ["ARTHA_BOOTSTRAP_REEXEC_TARGET"] = _launcher_key(venv_py)
    os.execv(str(venv_py), [str(venv_py)] + reexec_argv)


def setup_artha_dir() -> Path:
    """
    Lightweight helper: resolve ARTHA_DIR and set the env var.
    Does NOT trigger venv re-exec. For scripts requiring stdlib only.

    Returns:
        Resolved Path to the Artha project root.
    """
    os.environ.setdefault("ARTHA_DIR", str(ARTHA_DIR))
    return ARTHA_DIR
