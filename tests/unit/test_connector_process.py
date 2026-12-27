from __future__ import annotations

import io
import inspect
import os
import subprocess
import sys
import threading
import time
import types
from concurrent.futures import ThreadPoolExecutor

import pytest

from connectors import bounded_process
from connectors.bounded_process import run_bounded


def test_drain_reads_available_pipe_bytes_without_waiting_for_fill():
    from lib.bounded_process import _drain

    class Pipe:
        def __init__(self):
            self.chunks = iter((b"synthetic", b""))

        def read(self, _size):
            raise AssertionError("buffered read waited for more bytes")

        def read1(self, _size):
            return next(self.chunks)

    state = {"data": b"", "truncated": False}
    _drain(Pipe(), 64, state)
    assert state == {"data": b"synthetic", "truncated": False}


def test_process_output_is_bounded_while_process_completes():
    result = run_bounded(
        [sys.executable, "-c", "import sys; sys.stdout.write('x' * 10000)"],
        timeout=5,
        stdout_limit=128,
    )
    assert len(result.stdout) == 128
    assert result.stdout_truncated is True


def test_simultaneous_output_is_capped_and_backpressured():
    child_code = (
        "import os,threading\n"
        "def flood(fd,byte):\n"
        " try:\n"
        "  while True: os.write(fd,byte*8192)\n"
        " except OSError: pass\n"
        "out=threading.Thread(target=flood,args=(1,b'o'),daemon=True);"
        "err=threading.Thread(target=flood,args=(2,b'e'),daemon=True);"
        "out.start();err.start();out.join();err.join()"
    )
    started = time.monotonic()

    result = run_bounded(
        [sys.executable, "-c", child_code],
        timeout=2,
        stdout_limit=96,
        stderr_limit=64,
    )

    assert time.monotonic() - started < 1.5
    assert len(result.stdout) <= 96
    assert len(result.stderr) <= 64
    assert result.stdout == b"o" * len(result.stdout)
    assert result.stderr == b"e" * len(result.stderr)
    assert result.stdout_truncated or result.stderr_truncated
    if result.stdout_truncated:
        assert len(result.stdout) == 96
    if result.stderr_truncated:
        assert len(result.stderr) == 64

    sibling = run_bounded(
        [sys.executable, "-c", "print('sibling')"],
        timeout=1,
    )
    assert sibling.returncode == 0
    expected = b"sibling\r\n" if os.name == "nt" else b"sibling\n"
    assert sibling.stdout == expected


def test_stream_overflow_terminates_descendant_before_timeout(tmp_path):
    marker = tmp_path / "overflow-descendant-pid"
    child_code = (
        "import os,subprocess,sys,time\n"
        "from pathlib import Path\n"
        "child=subprocess.Popen([sys.executable,'-c','import time; time.sleep(30)'],"
        "stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL)\n"
        f"Path({str(marker)!r}).write_text(str(child.pid),encoding='utf-8')\n"
        "while True:\n"
        " try: os.write(2,b'e'*8192)\n"
        " except OSError: time.sleep(30)\n"
    )
    started = time.monotonic()

    result = run_bounded(
        [sys.executable, "-c", child_code],
        timeout=4,
        stdout_limit=64,
        stderr_limit=32,
        cleanup_grace=1,
    )

    assert time.monotonic() - started < 2
    assert result.stderr == b"e" * 32
    assert result.stderr_truncated is True
    descendant_pid = int(marker.read_text(encoding="utf-8"))
    assert _pid_exits_within(descendant_pid, 1)


def test_noncooperative_process_expires_with_bounded_timeout():
    started = __import__("time").monotonic()
    with pytest.raises(subprocess.TimeoutExpired):
        run_bounded(
            [sys.executable, "-c", "import time; time.sleep(10)"],
            timeout=0.25,
            cleanup_grace=1.0,
        )
    assert __import__("time").monotonic() - started < 3.0


@pytest.mark.slow
def test_absolute_deadline_rejects_process_result_after_expiry(monkeypatch):
    deadline = time.monotonic() + 2.0
    real_popen = subprocess.Popen

    def slow_setup(*args, **kwargs):
        process = real_popen(*args, **kwargs)
        time.sleep(1.1)
        return process

    monkeypatch.setattr(bounded_process.subprocess, "Popen", slow_setup)

    with pytest.raises(subprocess.TimeoutExpired):
        run_bounded([sys.executable, "-c", "pass"], timeout=5, deadline=deadline)


def test_expired_absolute_deadline_is_refused_before_launch(monkeypatch):
    assert "deadline" in inspect.signature(bounded_process.run_bounded).parameters
    launched = []
    monkeypatch.setattr(
        bounded_process.subprocess,
        "Popen",
        lambda *args, **kwargs: launched.append((args, kwargs)),
    )

    with pytest.raises(subprocess.TimeoutExpired):
        run_bounded(
            [sys.executable, "-c", "pass"],
            timeout=5,
            deadline=time.monotonic() - 1,
        )

    assert launched == []


def test_absolute_deadline_is_rechecked_after_cleanup(monkeypatch):
    assert "deadline" in inspect.signature(bounded_process.run_bounded).parameters
    deadline = time.monotonic() + 10
    closed_streams = 0
    closed_lock = threading.Lock()
    close_threads = []

    class Process:
        pid = 123
        returncode = 0
        stdin = None
        stdout = io.BytesIO(b"")
        stderr = io.BytesIO(b"")
        args = ["synthetic"]

        def poll(self):
            return 0

        def wait(self, timeout=None):
            return 0

        def kill(self):
            return None

    class Tree:
        def __init__(self, proc, deadline=None):
            pass

        def active(self):
            return False

        def terminate(self):
            return None

        def close(self):
            return None

    def clock():
        closed = len(close_threads) == 2 and all(
            not thread.is_alive() for thread in close_threads
        )
        return deadline + 1 if closed_streams == 2 and closed else deadline - 1

    def close_stream(stream):
        nonlocal closed_streams
        stream.close()
        with closed_lock:
            closed_streams += 1

    real_thread = bounded_process.threading.Thread

    def tracked_thread(*args, **kwargs):
        thread = real_thread(*args, **kwargs)
        if kwargs.get("target") is close_stream:
            close_threads.append(thread)
        return thread

    monkeypatch.setattr(bounded_process.subprocess, "Popen", lambda *args, **kwargs: Process())
    monkeypatch.setattr(bounded_process, "_ProcessTree", Tree)
    monkeypatch.setattr(bounded_process, "_close_stream", close_stream)
    monkeypatch.setattr(bounded_process.threading, "Thread", tracked_thread)
    monkeypatch.setattr(bounded_process.time, "monotonic", clock)

    with pytest.raises(subprocess.TimeoutExpired):
        run_bounded(["synthetic"], timeout=5, deadline=deadline)


@pytest.mark.skipif(os.name != "nt", reason="Windows suspended-child deadline regression")
@pytest.mark.slow
def test_windows_deadline_expires_before_resume(monkeypatch, tmp_path):
    assert "deadline" in inspect.signature(bounded_process.run_bounded).parameters
    marker = tmp_path / "child-ran"
    deadline = time.monotonic() + 0.15
    real_popen = bounded_process.subprocess.Popen

    def slow_popen(*args, **kwargs):
        process = real_popen(*args, **kwargs)
        time.sleep(0.2)
        return process

    monkeypatch.setattr(bounded_process.subprocess, "Popen", slow_popen)

    with pytest.raises(subprocess.TimeoutExpired):
        run_bounded(
            [
                sys.executable,
                "-c",
                f"from pathlib import Path; Path({str(marker)!r}).write_text('ran')",
            ],
            timeout=2,
            deadline=deadline,
        )

    assert not marker.exists()


def test_cleanup_refuses_to_report_timeout_without_termination_confirmation(monkeypatch):
    real_popen = subprocess.Popen
    real_wait = subprocess.Popen.wait

    def capture_popen(*args, **kwargs):
        process = real_popen(*args, **kwargs)

        def unconfirmed_wait(*args, **kwargs):
            if kwargs.get("timeout", 1) > 0.01:
                raise subprocess.TimeoutExpired(process.args, kwargs.get("timeout", 1))
            return real_wait(process, *args, **kwargs)

        process.wait = unconfirmed_wait
        return process

    monkeypatch.setattr(bounded_process.subprocess, "Popen", capture_popen)
    with pytest.raises(RuntimeError, match="termination could not be confirmed"):
        run_bounded(
            [sys.executable, "-c", "import time; time.sleep(10)"],
            timeout=0.1,
            cleanup_grace=0.2,
        )


def test_cleanup_reports_unfinished_close_threads(monkeypatch):
    release = threading.Event()

    def blocked_close(_stream):
        release.wait(2)

    monkeypatch.setattr(bounded_process, "_close_stream", blocked_close)
    try:
        with pytest.raises(RuntimeError, match="cleanup did not finish"):
            run_bounded(
                [sys.executable, "-c", "pass"],
                timeout=5,
                cleanup_grace=0.1,
            )
    finally:
        release.set()


def test_normal_parent_exit_cannot_hide_a_pipe_holding_descendant():
    parent_code = (
        "import subprocess,sys;"
        "subprocess.Popen([sys.executable,'-c',"
        "'import time; time.sleep(10)'],"
        "stdout=sys.stdout,stderr=sys.stderr)"
    )
    started = time.monotonic()
    with pytest.raises(subprocess.TimeoutExpired):
        run_bounded(
            [sys.executable, "-c", parent_code],
            timeout=0.25,
            cleanup_grace=1.0,
        )
    assert time.monotonic() - started < 3.0


def test_normal_parent_exit_terminates_a_grandchild_without_pipe_output():
    child_code = (
        "import subprocess,sys,time;"
        "subprocess.Popen([sys.executable,'-c','import time; time.sleep(10)'],"
        "stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL);"
        "time.sleep(10)"
    )
    parent_code = (
        "import subprocess,sys;"
        f"subprocess.Popen([sys.executable,'-c',{child_code!r}],"
        "stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL)"
    )
    started = time.monotonic()
    with pytest.raises(subprocess.TimeoutExpired):
        run_bounded(
            [sys.executable, "-c", parent_code],
            timeout=0.3,
            cleanup_grace=1.0,
        )
    assert time.monotonic() - started < 3.0


def _pid_exits_within(pid: int, timeout: float) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if os.name == "nt":
            import ctypes
            from ctypes import wintypes

            kernel = ctypes.WinDLL("kernel32", use_last_error=True)
            kernel.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
            kernel.OpenProcess.restype = wintypes.HANDLE
            kernel.GetExitCodeProcess.argtypes = [wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD)]
            kernel.GetExitCodeProcess.restype = wintypes.BOOL
            kernel.CloseHandle.argtypes = [wintypes.HANDLE]
            kernel.CloseHandle.restype = wintypes.BOOL
            handle = kernel.OpenProcess(0x1000, False, pid)
            if not handle:
                return True
            exit_code = wintypes.DWORD()
            running = bool(kernel.GetExitCodeProcess(handle, ctypes.byref(exit_code))) and exit_code.value == 259
            kernel.CloseHandle(handle)
            if not running:
                return True
        else:
            try:
                os.kill(pid, 0)
            except OSError:
                return True
        threading.Event().wait(0.02)
    return False


def _file_appears_within(path, timeout: float) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if path.exists():
            return True
        threading.Event().wait(0.02)
    return False


def _process_ids_appear_within(path, count: int, timeout: float) -> list[int]:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        try:
            fields = path.read_text(encoding="utf-8").split()
            if len(fields) == count:
                return [int(field) for field in fields]
        except (FileNotFoundError, ValueError):
            pass
        threading.Event().wait(0.02)
    return []


def _open_windows_process(pid: int):
    import ctypes
    from ctypes import wintypes

    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    kernel.OpenProcess.restype = wintypes.HANDLE
    handle = kernel.OpenProcess(0x1000, False, pid)
    assert handle
    return kernel, handle


def _windows_handle_exited(kernel, handle) -> bool:
    import ctypes
    from ctypes import wintypes

    kernel.GetExitCodeProcess.argtypes = [wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD)]
    kernel.GetExitCodeProcess.restype = wintypes.BOOL
    exit_code = wintypes.DWORD()
    return bool(kernel.GetExitCodeProcess(handle, ctypes.byref(exit_code))) and exit_code.value != 259


def _windows_handle_exits_within(kernel, handle, timeout: float) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if _windows_handle_exited(kernel, handle):
            return True
        threading.Event().wait(0.02)
    return False


def test_close_stream_ignores_oserror():
    class FailingStream:
        @staticmethod
        def close():
            raise OSError("synthetic close failure")

    bounded_process._close_stream(FailingStream())


def test_drain_tolerates_close_failure_after_truncation():
    class FailingStream:
        @staticmethod
        def read(_size):
            return b"abc"

        @staticmethod
        def close():
            raise OSError("synthetic close failure")

    state = {}

    bounded_process._drain(FailingStream(), 2, state)

    assert state == {"data": b"ab", "truncated": True}


def test_timeout_tolerates_process_tree_termination_failure(monkeypatch):
    class Process:
        pid = 42
        args = ["synthetic"]
        returncode = None
        stdin = io.BytesIO()
        stdout = io.BytesIO()
        stderr = io.BytesIO()

        @staticmethod
        def poll():
            return None

        @staticmethod
        def wait(*_args, **_kwargs):
            raise subprocess.TimeoutExpired(Process.args, 0.01)

    class Tree:
        def __init__(self, _process):
            pass

        @staticmethod
        def active():
            return True

        @staticmethod
        def terminate():
            raise OSError("synthetic termination failure")

        @staticmethod
        def close():
            pass

    monkeypatch.setattr(bounded_process.subprocess, "Popen", lambda *_a, **_k: Process())
    monkeypatch.setattr(bounded_process, "_ProcessTree", Tree)

    with pytest.raises(RuntimeError, match="termination could not be confirmed"):
        run_bounded(["synthetic"], timeout=0.01, cleanup_grace=0.01)


def test_close_process_handle_closes_only_an_open_windows_handle(monkeypatch):
    closed = []

    class Handle:
        def Close(self):
            closed.append(True)

        @property
        def closed(self):
            return False

    process = type("Process", (), {"_handle": Handle()})()
    monkeypatch.setattr(bounded_process.os, "name", "nt")

    bounded_process._close_process_handle(process)

    assert closed == [True]


def test_process_tree_rejects_unsupported_host(monkeypatch):
    monkeypatch.setattr(bounded_process.os, "name", "unsupported")

    with pytest.raises(RuntimeError, match="unsupported host"):
        bounded_process._ProcessTree(type("Process", (), {"pid": 42})())


def test_windows_native_failures_report_contract_breaks(monkeypatch):
    import ctypes
    from ctypes import wintypes

    tree = bounded_process._ProcessTree.__new__(bounded_process._ProcessTree)
    tree._proc = type("Process", (), {"pid": 42, "_handle": 84})()
    tree._job = 12
    monkeypatch.setattr(ctypes, "get_last_error", lambda: 5, raising=False)
    if not hasattr(ctypes, "WinError"):
        monkeypatch.setattr(ctypes, "WinError", lambda code: OSError(code, "synthetic"), raising=False)

    class Kernel:
        @staticmethod
        def AssignProcessToJobObject(_job, _handle):
            return False

        @staticmethod
        def OpenThread(_access, _inherit, _thread_id):
            return 0

        @staticmethod
        def ResumeThread(_thread):
            return 0xFFFFFFFF

        @staticmethod
        def QueryInformationJobObject(*_args):
            return False

        @staticmethod
        def CreateToolhelp32Snapshot(*_args):
            return wintypes.HANDLE(-1).value

    tree._kernel = Kernel()

    with pytest.raises(OSError, match="Access is denied|synthetic"):
        tree._assign_windows_process()
    with pytest.raises(OSError, match="Access is denied|synthetic"):
        tree._open_windows_thread(1)
    with pytest.raises(OSError, match="Access is denied|synthetic"):
        tree._resume_windows_thread(1)
    with pytest.raises(OSError, match="could not be inspected"):
        tree._windows_process_summary()
    with pytest.raises(OSError, match="Access is denied|synthetic"):
        tree._resume_windows_process()


def test_windows_verification_refuses_missing_process_or_threads(monkeypatch):
    tree = bounded_process._ProcessTree.__new__(bounded_process._ProcessTree)
    tree._proc = type("Process", (), {"pid": 42})()
    tree._windows_process_summary = lambda: (1, [7])

    with pytest.raises(RuntimeError, match="could not be verified in Job Object"):
        tree._verify_windows_process()

    class Kernel:
        @staticmethod
        def CreateToolhelp32Snapshot(*_args):
            return 1

        @staticmethod
        def Thread32First(*_args):
            return False

        @staticmethod
        def Thread32Next(*_args):
            return False

        @staticmethod
        def CloseHandle(_handle):
            return True

    tree._kernel = Kernel()
    with pytest.raises(RuntimeError, match="primary thread could not be verified"):
        tree._resume_windows_process()


def test_run_bounded_rejects_missing_pipes(monkeypatch):
    class Process:
        pid = 42
        stdin = None
        stdout = None
        stderr = None
        args = ["synthetic"]

        @staticmethod
        def poll():
            return 0

        @staticmethod
        def wait(*_args, **_kwargs):
            return 0

    class Tree:
        def __init__(self, _process):
            pass

        @staticmethod
        def active():
            return False

        @staticmethod
        def terminate():
            pass

        @staticmethod
        def close():
            pass

    monkeypatch.setattr(bounded_process.subprocess, "Popen", lambda *_a, **_k: Process())
    monkeypatch.setattr(bounded_process, "_ProcessTree", Tree)

    with pytest.raises(RuntimeError, match="process pipes unavailable"):
        run_bounded(["synthetic"], timeout=1)


def test_run_bounded_reports_unfinished_output_collection(monkeypatch):
    release = threading.Event()
    monkeypatch.setattr(bounded_process, "_drain", lambda *_args: release.wait(10))
    try:
        with pytest.raises(RuntimeError, match="output could not be collected"):
            run_bounded([sys.executable, "-c", "pass"], timeout=2, cleanup_grace=0.05)
    finally:
        release.set()


def test_run_bounded_reports_unfinished_input_feed(monkeypatch):
    release = threading.Event()
    monkeypatch.setattr(bounded_process, "_feed", lambda *_args: release.wait(2))
    try:
        with pytest.raises(RuntimeError, match="input could not be closed"):
            run_bounded(
                [sys.executable, "-c", "pass"],
                timeout=2,
                cleanup_grace=0.05,
                input=b"synthetic",
            )
    finally:
        release.set()


@pytest.mark.skipif(os.name != "nt", reason="Windows Job Object contract")
def test_windows_launch_stays_suspended_until_containment(monkeypatch, tmp_path):
    marker = tmp_path / "started"
    child_code = (
        "from pathlib import Path;"
        f"Path({str(marker)!r}).write_text('started',encoding='utf-8')"
    )
    real_popen = subprocess.Popen
    child_started_before_return = False

    def inspect_launch(*args, **kwargs):
        nonlocal child_started_before_return
        process = real_popen(*args, **kwargs)
        child_started_before_return = _file_appears_within(marker, 0.2)
        return process

    monkeypatch.setattr(bounded_process.subprocess, "Popen", inspect_launch)

    result = run_bounded([sys.executable, "-c", child_code], timeout=10)

    assert result.returncode == 0
    assert marker.exists()
    assert child_started_before_return is False


@pytest.mark.skipif(os.name != "nt", reason="Windows Job Object contract")
def test_windows_specific_job_handle_terminates_process_tree(tmp_path):
    marker = tmp_path / "grandchild-pid"
    child_code = (
        "import subprocess,sys,time;"
        "from pathlib import Path;"
        "child=subprocess.Popen([sys.executable,'-c',"
        "'import time; time.sleep(10)'],"
        "stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL);"
        f"Path({str(marker)!r}).write_text(str(child.pid),encoding='utf-8');"
        "time.sleep(10)"
    )
    process = subprocess.Popen(
        [
            sys.executable,
            "-c",
            child_code,
        ],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        creationflags=bounded_process._CREATE_SUSPENDED,
    )
    tree = None
    grandchild_pid = None
    try:
        tree = bounded_process._ProcessTree(process)
        grandchild_pids = _process_ids_appear_within(marker, 1, 8.0)
        assert grandchild_pids
        grandchild_pid = grandchild_pids[0]
        tree.close()
        process.wait(timeout=3)
        assert _pid_exits_within(grandchild_pid, 2.0)
    finally:
        if tree is not None and tree._job is not None:
            tree.terminate()
            tree.close()
        if process.poll() is None:
            process.kill()
            process.wait(timeout=3)
        if grandchild_pid is not None and not _pid_exits_within(grandchild_pid, 0.1):
            os.kill(grandchild_pid, 9)


@pytest.mark.skipif(os.name != "nt", reason="Windows Job Object contract")
def test_windows_cleanup_kills_grandchild():
    child_code = (
        "import subprocess,sys,time;"
        "child=subprocess.Popen([sys.executable,'-c',"
        "'import time; time.sleep(10)'],"
        "stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL);"
        "print(child.pid,flush=True);time.sleep(10)"
    )

    with pytest.raises(subprocess.TimeoutExpired) as raised:
        run_bounded([sys.executable, "-c", child_code], timeout=5.0, cleanup_grace=1.0)

    grandchild_pid = int(raised.value.output.strip().splitlines()[-1])
    assert _pid_exits_within(grandchild_pid, 2.0)


@pytest.mark.skipif(os.name != "nt", reason="Windows Job Object contract")
def test_windows_job_kills_descendant_when_supervisor_dies(tmp_path):
    marker = tmp_path / "grandchild-pid"
    worker_code = (
        "import os,subprocess,sys,time;"
        "from pathlib import Path;"
        "child=subprocess.Popen([sys.executable,'-c',"
        "'import time; time.sleep(10)'],"
        "stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL);"
        f"Path({str(marker)!r}).write_text(f'{{os.getpid()}} {{child.pid}}',encoding='utf-8');"
        "time.sleep(10)"
    )
    supervisor_code = (
        "import os,sys;"
        "sys.path.insert(0,os.path.join(os.getcwd(),'scripts'));"
        "from lib.bounded_process import run_bounded;"
        f"run_bounded([sys.executable,'-c',{worker_code!r}],timeout=20)"
    )
    supervisor = subprocess.Popen(
        [sys.executable, "-c", supervisor_code],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    descendant_pids: list[int] = []
    try:
        descendant_pids = _process_ids_appear_within(marker, 2, 8.0)
        assert len(descendant_pids) == 2
        supervisor.terminate()
        supervisor.wait(timeout=3)
        assert all(_pid_exits_within(pid, 2.0) for pid in descendant_pids)
    finally:
        if supervisor.poll() is None:
            supervisor.kill()
            supervisor.wait(timeout=3)
        for pid in descendant_pids:
            if not _pid_exits_within(pid, 0.1):
                try:
                    os.kill(pid, 9)
                except OSError:
                    pass


@pytest.mark.skipif(os.name != "nt", reason="Windows Job Object contract")
def test_windows_job_kills_during_pipe_drain_when_supervisor_dies(tmp_path):
    marker = tmp_path / "drain-pids"
    release = tmp_path / "release"
    drain_started = tmp_path / "drain-started"
    worker_code = (
        "import os,subprocess,sys;"
        "from pathlib import Path;"
        "child=subprocess.Popen([sys.executable,'-c',"
        "'import time; time.sleep(10)'],stdout=sys.stdout,stderr=sys.stderr);"
        f"Path({str(marker)!r}).write_text(f'{{os.getpid()}} {{child.pid}}',encoding='utf-8');"
        f"release=Path({str(release)!r});"
        "import time;"
        "exec('while not release.exists(): time.sleep(.02)')"
    )
    supervisor_code = (
        "import os,sys\n"
        "from pathlib import Path\n"
        "sys.path.insert(0,os.path.join(os.getcwd(),'scripts'))\n"
        "import lib.bounded_process as bounded_process\n"
        "real_drain=bounded_process._drain\n"
        f"drain_marker=Path({str(drain_started)!r})\n"
        "def signaled_drain(*args):\n"
        " drain_marker.write_text('draining',encoding='utf-8')\n"
        " real_drain(*args)\n"
        "bounded_process._drain=signaled_drain\n"
        "from lib.bounded_process import run_bounded\n"
        f"run_bounded([sys.executable,'-c',{worker_code!r}],timeout=20)"
    )
    supervisor = subprocess.Popen(
        [sys.executable, "-c", supervisor_code],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    retained: list[tuple[object, int]] = []
    descendant_pids: list[int] = []
    try:
        descendant_pids = _process_ids_appear_within(marker, 2, 8.0)
        assert len(descendant_pids) == 2
        retained = [_open_windows_process(pid) for pid in descendant_pids]
        release.write_text("release", encoding="utf-8")
        assert _pid_exits_within(descendant_pids[0], 3.0)
        assert supervisor.poll() is None
        assert _file_appears_within(drain_started, 1.0)
        assert not _pid_exits_within(descendant_pids[1], 0.1)
        supervisor.terminate()
        supervisor.wait(timeout=3)
        assert all(
            _windows_handle_exits_within(kernel, handle, 2.0)
            for kernel, handle in retained
        )
    finally:
        if supervisor.poll() is None:
            supervisor.kill()
            supervisor.wait(timeout=3)
        for kernel, handle in retained:
            kernel.CloseHandle(handle)
        for pid in descendant_pids:
            if not _pid_exits_within(pid, 0.1):
                try:
                    os.kill(pid, 9)
                except OSError:
                    pass


@pytest.mark.skipif(os.name != "nt", reason="Windows Job Object contract")
def test_windows_cancellation_terminates_tree_with_retained_handle(monkeypatch):
    launched: list[subprocess.Popen[bytes]] = []
    retained: list[tuple[object, int]] = []
    real_popen = subprocess.Popen
    real_wait = subprocess.Popen.wait

    def capture_popen(*args, **kwargs):
        process = real_popen(*args, **kwargs)
        launched.append(process)
        retained.append(_open_windows_process(process.pid))
        process.wait = lambda *args, **kwargs: cancel_wait(process, *args, **kwargs)
        return process

    def cancel_wait(self, *args, **kwargs):
        if self is launched[0]:
            raise KeyboardInterrupt
        return real_wait(self, *args, **kwargs)

    monkeypatch.setattr(bounded_process.subprocess, "Popen", capture_popen)
    try:
        with pytest.raises(KeyboardInterrupt):
            run_bounded(
                [sys.executable, "-c", "import time; time.sleep(10)"],
                timeout=5,
            )
        assert len(retained) == 1
        assert _windows_handle_exits_within(*retained[0], 2.0)
    finally:
        for kernel, handle in retained:
            kernel.CloseHandle(handle)
        for process in launched:
            if process.poll() is None:
                process.kill()
                real_wait(process, timeout=3)


@pytest.mark.skipif(os.name != "nt", reason="Windows Job Object contract")
def test_windows_cleanup_closes_job_before_pipes(monkeypatch):
    events: list[str] = []
    launched: list[subprocess.Popen[bytes]] = []
    retained: list[tuple[object, int]] = []
    real_popen = subprocess.Popen
    real_close = bounded_process._ProcessTree.close

    class TrackedStream:
        def __init__(self, stream, name):
            self._stream = stream
            self._name = name

        def read(self, size=-1):
            return self._stream.read(size)

        def write(self, data):
            return self._stream.write(data)

        def close(self):
            events.append(f"{self._name}-close")
            self._stream.close()

    def capture_popen(*args, **kwargs):
        process = real_popen(*args, **kwargs)
        process.stdout = TrackedStream(process.stdout, "stdout")
        process.stderr = TrackedStream(process.stderr, "stderr")
        process.stdin = TrackedStream(process.stdin, "stdin")
        launched.append(process)
        retained.append(_open_windows_process(process.pid))

        def cancel_wait(*_args, **_kwargs):
            raise KeyboardInterrupt

        process.wait = cancel_wait
        return process

    def track_job_close(self):
        events.append("job-close")
        real_close(self)

    monkeypatch.setattr(bounded_process.subprocess, "Popen", capture_popen)
    monkeypatch.setattr(bounded_process._ProcessTree, "close", track_job_close)
    try:
        with pytest.raises(KeyboardInterrupt):
            run_bounded(
                [sys.executable, "-c", "import time; time.sleep(10)"],
                timeout=5,
                input=b"x" * 2_000_000,
            )
        assert events.index("job-close") < min(
            events.index(name)
            for name in ("stdout-close", "stderr-close", "stdin-close")
            if name in events
        )
        assert {"stdout-close", "stderr-close", "stdin-close"} <= set(events)
        assert all(_windows_handle_exits_within(kernel, handle, 2.0) for kernel, handle in retained)
    finally:
        for kernel, handle in retained:
            kernel.CloseHandle(handle)


@pytest.mark.skipif(os.name != "nt", reason="Windows Job Object contract")
def test_windows_parallel_runs_keep_pipes_and_jobs_isolated(monkeypatch, tmp_path):
    launched: list[subprocess.Popen[bytes]] = []
    retained: list[tuple[object, int]] = []
    assignments: list[tuple[int, int]] = []
    first_started = tmp_path / "first-started"
    first_release = tmp_path / "first-release"
    second_started = tmp_path / "second-started"
    lock = threading.Lock()
    real_popen = subprocess.Popen
    real_assign = bounded_process._ProcessTree._assign_windows_process

    def capture_popen(*args, **kwargs):
        process = real_popen(*args, **kwargs)
        opened = _open_windows_process(process.pid)
        with lock:
            launched.append(process)
            retained.append(opened)
        return process

    def capture_assign(self):
        with lock:
            assignments.append((int(self._job), self._proc.pid))
        real_assign(self)

    monkeypatch.setattr(bounded_process.subprocess, "Popen", capture_popen)
    monkeypatch.setattr(bounded_process._ProcessTree, "_assign_windows_process", capture_assign)
    first_command = [
        sys.executable,
        "-c",
        (
            "import time;from pathlib import Path;import sys;"
            f"Path({str(first_started)!r}).write_text('ready',encoding='utf-8');"
            f"release=Path({str(first_release)!r});"
            "exec('while not release.exists(): time.sleep(.02)');"
            "sys.stdout.write('first-out');sys.stderr.write('first-err')"
        ),
    ]
    second_command = [
        sys.executable,
        "-c",
        (
            "from pathlib import Path;import sys;"
            f"Path({str(second_started)!r}).write_text('ready',encoding='utf-8');"
            "sys.stdout.write('second-out');sys.stderr.write('second-err')"
        ),
    ]
    try:
        with ThreadPoolExecutor(max_workers=2) as pool:
            first_future = pool.submit(run_bounded, first_command, timeout=10)
            assert _file_appears_within(first_started, 8.0)
            second_future = pool.submit(run_bounded, second_command, timeout=10)
            assert _file_appears_within(second_started, 8.0)
            second_result = second_future.result(timeout=8)
            assert launched[0].poll() is None
            first_release.write_text("release", encoding="utf-8")
            first_result = first_future.result(timeout=8)
        results = [first_result, second_result]
        assert [(result.stdout, result.stderr) for result in results] == [
            (b"first-out", b"first-err"),
            (b"second-out", b"second-err"),
        ]
        assert len({pid for _, pid in assignments}) == 2
        assert len({job for job, _ in assignments}) == 2
        assert all(_windows_handle_exits_within(kernel, handle, 2.0) for kernel, handle in retained)
    finally:
        for kernel, handle in retained:
            kernel.CloseHandle(handle)


@pytest.mark.skipif(os.name != "nt", reason="Windows Job Object contract")
def test_windows_assignment_failure_terminates_suspended_child(monkeypatch):
    import ctypes

    launched: list[subprocess.Popen[bytes]] = []
    retained: list[tuple[object, int]] = []
    real_popen = subprocess.Popen

    def capture_popen(*args, **kwargs):
        process = real_popen(*args, **kwargs)
        launched.append(process)
        retained.append(_open_windows_process(process.pid))
        return process

    def fail_assignment(_self):
        raise ctypes.WinError(5, "synthetic job assignment failure")

    monkeypatch.setattr(bounded_process.subprocess, "Popen", capture_popen)
    monkeypatch.setattr(
        bounded_process._ProcessTree,
        "_assign_windows_process",
        fail_assignment,
    )
    try:
        with pytest.raises(OSError, match="synthetic job assignment failure"):
            run_bounded(
                [sys.executable, "-c", "import time;time.sleep(10)"],
                timeout=5,
                cleanup_grace=1,
            )
        assert len(launched) == 1
        assert _windows_handle_exits_within(*retained[0], 2.0)
        assert launched[0].poll() is not None
        assert launched[0]._handle.closed
    finally:
        for kernel, handle in retained:
            kernel.CloseHandle(handle)
        for process in launched:
            if process.poll() is None:
                process.kill()
                process.wait(timeout=3)

@pytest.mark.skipif(os.name != "nt", reason="Windows Job Object contract")
@pytest.mark.parametrize(
    "failure",
    ["assign", "verification", "open_thread", "wrong_thread", "resume_thread"],
)
def test_windows_containment_failure_kills_child_and_closes_handles(monkeypatch, failure):
    import ctypes

    launched: list[subprocess.Popen[bytes]] = []
    closed_handles: list[int] = []
    job_handles: list[int] = []
    real_popen = subprocess.Popen
    real_close = bounded_process._ProcessTree.close
    real_close_handle = bounded_process._ProcessTree._close_windows_handle

    def capture_popen(*args, **kwargs):
        process = real_popen(*args, **kwargs)
        launched.append(process)
        return process

    def track_close(self):
        if self._job is not None:
            job_handles.append(int(self._job))
        real_close(self)

    def track_close_handle(self, handle):
        closed_handles.append(int(handle))
        real_close_handle(self, handle)

    monkeypatch.setattr(bounded_process.subprocess, "Popen", capture_popen)
    monkeypatch.setattr(bounded_process._ProcessTree, "close", track_close)
    monkeypatch.setattr(
        bounded_process._ProcessTree,
        "_close_windows_handle",
        track_close_handle,
    )
    method = {
        "assign": "_assign_windows_process",
        "verification": "_verify_windows_process",
        "open_thread": "_open_windows_thread",
        "resume_thread": "_resume_windows_thread",
        "wrong_thread": "_open_windows_thread",
    }[failure]
    if failure == "wrong_thread":
        real_open = bounded_process._ProcessTree._open_windows_thread

        def open_wrong_thread(self, _thread_id):
            kernel = ctypes.WinDLL("kernel32", use_last_error=True)
            kernel.GetCurrentThreadId.restype = ctypes.c_ulong
            return real_open(self, kernel.GetCurrentThreadId())

        monkeypatch.setattr(bounded_process._ProcessTree, method, open_wrong_thread)
    elif failure == "resume_thread":
        real_resume = bounded_process._ProcessTree._resume_windows_thread

        def unexpected_suspend_count(self, thread):
            native_resume = self._kernel.ResumeThread
            self._kernel.ResumeThread = lambda _handle: 0
            try:
                real_resume(self, thread)
            finally:
                self._kernel.ResumeThread = native_resume

        monkeypatch.setattr(bounded_process._ProcessTree, method, unexpected_suspend_count)
    else:
        monkeypatch.setattr(
            bounded_process._ProcessTree,
            method,
            lambda *args, **kwargs: (_ for _ in ()).throw(RuntimeError(f"{failure} failed")),
        )

    error_match = {
        "assign": "assign failed",
        "verification": "verification failed",
        "open_thread": "open_thread failed",
        "wrong_thread": "belongs to another process",
        "resume_thread": "unexpected suspend count",
    }[failure]
    with pytest.raises(RuntimeError, match=error_match):
        run_bounded([sys.executable, "-c", "import time; time.sleep(10)"], timeout=3)

    assert len(launched) == 1
    assert _pid_exits_within(launched[0].pid, 2.0)
    assert launched[0]._handle.closed
    assert len(job_handles) == 1
    assert job_handles[0] in closed_handles


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX only; unobserved on this host")
def test_posix_cancellation_kills_worker_and_blocked_grandchild():
    worker_code = (
        "import os,subprocess,sys,time;"
        "child=subprocess.Popen([sys.executable,'-c','import time; time.sleep(30)'],"
        "stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL);"
        "print(os.getpid(),child.pid,flush=True);time.sleep(30)"
    )

    with pytest.raises(subprocess.TimeoutExpired) as raised:
        run_bounded([sys.executable, "-c", worker_code], timeout=4.0, cleanup_grace=1.0)

    output = raised.value.output
    assert output and len(output.split()) == 2, "both processes must start before the timeout"
    worker_pid, grandchild_pid = map(int, output.split())
    assert _pid_exits_within(worker_pid, 2.0)
    assert _pid_exits_within(grandchild_pid, 2.0)


def test_posix_inherited_marker_still_isolates_process_group(monkeypatch):
    launches = []
    group_signals = []

    def capture_launch(*args, **kwargs):
        launches.append((args, kwargs))
        raise RuntimeError("synthetic launch stop")

    def capture_killpg(pgid, sig):
        group_signals.append((pgid, sig))

    monkeypatch.setenv("ARTHA_BOUNDED_PROCESS", "1")
    monkeypatch.setattr(bounded_process.os, "name", "posix")
    monkeypatch.setattr(bounded_process.subprocess, "Popen", capture_launch)
    monkeypatch.setattr(bounded_process.os, "killpg", capture_killpg, raising=False)
    monkeypatch.setattr(bounded_process.signal, "SIGKILL", 9, raising=False)

    with pytest.raises(RuntimeError, match="synthetic launch stop"):
        run_bounded([sys.executable, "-c", "pass"], timeout=1)

    process = types.SimpleNamespace(pid=4321)
    bounded_process._ProcessTree(process).terminate()

    assert len(launches) == 1
    assert launches[0][1]["start_new_session"] is True
    assert group_signals == [(4321, 9)]


def test_nonisolated_tree_uses_direct_process_only(monkeypatch):
    kills = []
    process = types.SimpleNamespace(
        pid=4321,
        poll=lambda: None,
        kill=lambda: kills.append(True),
    )
    monkeypatch.setattr(bounded_process.os, "name", "posix")
    tree = bounded_process._ProcessTree(process, isolate_process_group=False)

    assert tree.active() is True
    tree.terminate()
    assert kills == [True]


def test_posix_refuses_shared_process_group_before_launch(monkeypatch):
    monkeypatch.setattr(bounded_process.os, "name", "posix")
    monkeypatch.setattr(
        bounded_process.subprocess,
        "Popen",
        lambda *args, **kwargs: (_ for _ in ()).throw(AssertionError("launch reached")),
    )

    with pytest.raises(RuntimeError, match="isolated process group"):
        run_bounded(
            [sys.executable, "-c", "pass"],
            timeout=1,
            isolate_process_group=False,
        )
@pytest.mark.skipif(os.name != "nt", reason="Windows Job Object contract")
def test_windows_cancellation_kills_blocked_nested_grandchild(tmp_path):
    marker = tmp_path / "nested-grandchild-pids"
    worker_code = (
        "import os,subprocess,sys,time;"
        "sys.path.insert(0,os.path.join(os.getcwd(),'scripts'));"
        "from lib.bounded_process import run_bounded;"
        "child=subprocess.Popen([sys.executable,'-c',"
        "'import time; time.sleep(30)'],"
        "stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL);"
        "from pathlib import Path;"
        f"Path({str(marker)!r}).write_text(f'{{os.getpid()}} {{child.pid}}',encoding='utf-8');"
        "run_bounded([sys.executable,'-c','import time; time.sleep(30)'],"
        "timeout=20)"
    )
    supervisor_code = (
        "import os,sys;"
        "sys.path.insert(0,os.path.join(os.getcwd(),'scripts'));"
        "from lib.bounded_process import run_bounded;"
        f"run_bounded([sys.executable,'-c',{worker_code!r}],timeout=20)"
    )
    supervisor = subprocess.Popen(
        [sys.executable, "-c", supervisor_code],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    descendant_pids: list[int] = []
    try:
        descendant_pids = _process_ids_appear_within(marker, 2, 8.0)
        assert len(descendant_pids) == 2
        supervisor.terminate()
        supervisor.wait(timeout=3)
        assert all(_pid_exits_within(pid, 2.0) for pid in descendant_pids)
    finally:
        if supervisor.poll() is None:
            supervisor.kill()
            supervisor.wait(timeout=3)
        for pid in descendant_pids:
            if not _pid_exits_within(pid, 0.1):
                try:
                    os.kill(pid, 9)
                except OSError:
                    pass


def test_unsupported_host_refuses_before_launch(monkeypatch):
    def unexpected_popen(*args, **kwargs):
        raise AssertionError("unsupported host reached Popen")

    monkeypatch.setattr(bounded_process.os, "name", "unsupported")
    monkeypatch.setattr(bounded_process.subprocess, "Popen", unexpected_popen)

    with pytest.raises(RuntimeError, match="unsupported host"):
        bounded_process.run_bounded([sys.executable, "-c", "pass"], timeout=1)
