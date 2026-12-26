"""Provider CLI token acquisition runs under bounded process-tree supervision."""
from __future__ import annotations

import ctypes
import os
import sys
import time
from tests._fixtures import wait_for
from ctypes import wintypes
from pathlib import Path

import pytest

from lib import auth
from lib.bounded_process import BoundedProcessCleanupError


def _pid_gone(pid: int, timeout: float) -> bool:
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    kernel.OpenProcess.restype = wintypes.HANDLE
    kernel.GetExitCodeProcess.argtypes = [wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD)]
    kernel.GetExitCodeProcess.restype = wintypes.BOOL
    def gone():
        handle = kernel.OpenProcess(0x1000, False, pid)
        if not handle:
            return True
        code = wintypes.DWORD()
        done = kernel.GetExitCodeProcess(handle, ctypes.byref(code)) and code.value != 259
        kernel.CloseHandle(handle)
        return bool(done)
    return wait_for(gone, timeout=timeout)


@pytest.mark.skipif(os.name != "nt", reason="Windows az.cmd launcher contract")
def test_az_cmd_process_tree_is_gone_when_the_shared_deadline_expires(tmp_path, monkeypatch):
    marker = tmp_path / "child.pid"
    child = tmp_path / "child.py"
    child.write_text(
        "import os, pathlib, sys, time\n"
        "pathlib.Path(sys.argv[1]).write_text(str(os.getpid()))\n"
        "time.sleep(60)\n",
        encoding="utf-8",
    )
    provider_cmd = tmp_path / "provider_cli.cmd"
    provider_cmd.write_text(f'@echo off\r\n"{sys.executable}" "{child}" "{marker}"\r\n', encoding="ascii")
    monkeypatch.setattr(auth, "_az_candidates", lambda: [str(provider_cmd)])

    started = time.monotonic()
    with pytest.raises(TimeoutError, match="shared collection deadline exhausted"):
        auth.load_az_cli_token("synthetic", deadline=started + 4)
    assert time.monotonic() - started < 8

    child_pid = int(Path(marker).read_text())
    assert _pid_gone(child_pid, 3.0)


def test_az_cli_cleanup_failure_is_a_named_error(monkeypatch):
    def unverified(*_args, **_kwargs):
        raise BoundedProcessCleanupError("synthetic")

    monkeypatch.setattr(auth, "_az_candidates", lambda: ["synthetic-provider"])
    monkeypatch.setattr(auth, "run_bounded", unverified)
    with pytest.raises(RuntimeError, match="Azure CLI process cleanup unverified"):
        auth.load_az_cli_token("synthetic")


def test_az_cli_truncated_output_is_rejected(monkeypatch):
    from lib.bounded_process import BoundedProcessResult

    monkeypatch.setattr(auth, "_az_candidates", lambda: ["synthetic-provider"])
    monkeypatch.setattr(
        auth, "run_bounded",
        lambda *_a, **_k: BoundedProcessResult(0, b'{"accessToken":"x"', b"", True, False),
    )
    with pytest.raises(RuntimeError, match="unexpected token format"):
        auth.load_az_cli_token("synthetic")
