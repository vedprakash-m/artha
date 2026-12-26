"""Bounded health probe for Classic Outlook, run once before any outlookctl query."""
from __future__ import annotations

import json
import os
import re
import shutil
import subprocess

from lib.bounded_process import run_bounded

PROBE_TIMEOUT = 10
_PROCESS_QUERY = (
    "$p = @(Get-Process -Name OUTLOOK -ErrorAction SilentlyContinue | ForEach-Object { "
    "@{pid=$_.Id; responding=$_.Responding; "
    "command=(Get-CimInstance Win32_Process -Filter \"ProcessId=$($_.Id)\").CommandLine} }); "
    "ConvertTo-Json -Compress -InputObject $p"
)


def _outlook_processes() -> list[dict] | None:
    """Running OUTLOOK.EXE processes, or None when they cannot be listed."""
    powershell = os.path.join(os.environ.get("SystemRoot", r"C:\Windows"),
                              "System32", "WindowsPowerShell", "v1.0", "powershell.exe")
    try:
        result = run_bounded(
            [powershell, "-NoProfile", "-NonInteractive", "-Command", _PROCESS_QUERY], timeout=PROBE_TIMEOUT)
        if result.returncode != 0:
            return None
        payload = json.loads(result.stdout.decode("utf-8", errors="replace"))
    except (OSError, subprocess.TimeoutExpired, ValueError):
        return None
    return payload if isinstance(payload, list) else None


def hung_outlook(timeout: float = PROBE_TIMEOUT) -> str | None:
    """None when Outlook may be queried; otherwise how to fix a running Outlook that does not answer.

    A closed Outlook is not probed: `doctor` would start it, and a start can take longer than the probe.
    No process is ever ended here.
    """
    cmd = shutil.which("outlookctl")
    if not cmd or _outlook_processes() == []:
        return None
    try:
        run_bounded([cmd, "doctor"], timeout=timeout)
    except subprocess.TimeoutExpired:
        for process in _outlook_processes() or []:
            if (process.get("responding") is False
                    and re.search(r"[-/]Embedding\b", str(process.get("command") or ""), re.I)):
                return (f"Fix: end OUTLOOK.EXE process {int(process['pid'])} (started by automation, "
                        "not responding) in Task Manager, then refresh again.")
        return "Fix: unlock the screen, close any Outlook dialog or restart Outlook, then refresh again."
    except OSError:
        return None
    return None
