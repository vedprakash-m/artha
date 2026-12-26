"""Bounded subprocess execution for connector command adapters."""
from __future__ import annotations

import os
import signal
import subprocess
import threading
import time
import math
from dataclasses import dataclass
from numbers import Real
from typing import BinaryIO, Mapping, Sequence

_CHUNK_SIZE = 16 * 1024
_CREATE_SUSPENDED = 0x00000004


@dataclass(frozen=True)
class BoundedProcessResult:
    returncode: int
    stdout: bytes
    stderr: bytes
    stdout_truncated: bool
    stderr_truncated: bool


class BoundedProcessCleanupError(RuntimeError):
    """Raised when process-tree cleanup cannot be verified."""


class BoundedProcessTimeoutExpired(subprocess.TimeoutExpired):
    """TimeoutExpired with the launched root process identifier."""

    def __init__(
        self,
        command: Sequence[str],
        timeout: float,
        *,
        pid: int,
        output: bytes | None = None,
        stderr: bytes | None = None,
    ) -> None:
        super().__init__(command, timeout, output=output, stderr=stderr)
        self.pid = pid


def _drain(
    stream: BinaryIO,
    limit: int,
    state: dict[str, object],
    overflow: threading.Event | None = None,
) -> None:
    data = bytearray()
    truncated = False
    try:
        while True:
            remaining = limit - len(data)
            read = getattr(stream, "read1", stream.read)
            chunk = read(min(_CHUNK_SIZE, remaining + 1))
            if not chunk:
                break
            if len(chunk) > remaining:
                data.extend(chunk[:remaining])
                truncated = True
                break
            data.extend(chunk)
    except (OSError, ValueError):
        pass
    finally:
        if truncated:
            try:
                stream.close()
            except OSError:
                pass
        state["data"] = bytes(data)
        state["truncated"] = truncated
        if truncated and overflow is not None:
            overflow.set()


def _feed(stream: BinaryIO, data: bytes) -> None:
    try:
        pending = memoryview(data)
        while pending:
            written = stream.write(pending)
            if written is None:
                break
            pending = pending[written:]
    except (BrokenPipeError, OSError, ValueError):
        pass
    finally:
        try:
            stream.close()
        except OSError:
            pass


def _close_stream(stream: BinaryIO) -> None:
    try:
        stream.close()
    except OSError:
        pass


def _close_process_handle(proc: subprocess.Popen[bytes]) -> None:
    if os.name == "nt":
        handle = getattr(proc, "_handle", None)
        if handle is not None and not handle.closed:
            handle.Close()


class _ProcessTree:
    """Native process-tree handle that remains valid after the root exits."""

    def __init__(
        self,
        proc: subprocess.Popen[bytes],
        deadline: float | None = None,
        isolate_process_group: bool = True,
    ) -> None:
        self._proc = proc
        self._job: int | None = None
        self._kernel = None
        self._pgid = proc.pid
        self._deadline = deadline
        self._isolate_process_group = isolate_process_group
        if os.name == "nt":
            self._contain_windows()
        elif os.name != "posix":
            raise RuntimeError(f"bounded process unsupported host: {os.name}")

    def _contain_windows(self) -> None:
        import ctypes
        from ctypes import wintypes

        class SecurityAttributes(ctypes.Structure):
            _fields_ = [
                ("length", wintypes.DWORD),
                ("security_descriptor", ctypes.c_void_p),
                ("inherit_handle", wintypes.BOOL),
            ]

        class BasicLimitInformation(ctypes.Structure):
            _fields_ = [
                ("per_process_user_time_limit", ctypes.c_longlong),
                ("per_job_user_time_limit", ctypes.c_longlong),
                ("limit_flags", wintypes.DWORD),
                ("minimum_working_set_size", ctypes.c_size_t),
                ("maximum_working_set_size", ctypes.c_size_t),
                ("active_process_limit", wintypes.DWORD),
                ("affinity", ctypes.c_size_t),
                ("priority_class", wintypes.DWORD),
                ("scheduling_class", wintypes.DWORD),
            ]

        class IoCounters(ctypes.Structure):
            _fields_ = [
                ("read_operation_count", ctypes.c_ulonglong),
                ("write_operation_count", ctypes.c_ulonglong),
                ("other_operation_count", ctypes.c_ulonglong),
                ("read_transfer_count", ctypes.c_ulonglong),
                ("write_transfer_count", ctypes.c_ulonglong),
                ("other_transfer_count", ctypes.c_ulonglong),
            ]

        class ExtendedLimitInformation(ctypes.Structure):
            _fields_ = [
                ("basic_limit_information", BasicLimitInformation),
                ("io_info", IoCounters),
                ("process_memory_limit", ctypes.c_size_t),
                ("job_memory_limit", ctypes.c_size_t),
                ("peak_process_memory_used", ctypes.c_size_t),
                ("peak_job_memory_used", ctypes.c_size_t),
            ]

        self._kernel = ctypes.WinDLL("kernel32", use_last_error=True)
        self._kernel.CreateJobObjectW.argtypes = [ctypes.c_void_p, wintypes.LPCWSTR]
        self._kernel.CreateJobObjectW.restype = wintypes.HANDLE
        self._kernel.SetInformationJobObject.argtypes = [
            wintypes.HANDLE, ctypes.c_int, ctypes.c_void_p, wintypes.DWORD,
        ]
        self._kernel.SetInformationJobObject.restype = wintypes.BOOL
        self._kernel.AssignProcessToJobObject.argtypes = [wintypes.HANDLE, wintypes.HANDLE]
        self._kernel.AssignProcessToJobObject.restype = wintypes.BOOL
        self._kernel.TerminateJobObject.argtypes = [wintypes.HANDLE, wintypes.UINT]
        self._kernel.TerminateJobObject.restype = wintypes.BOOL
        self._kernel.QueryInformationJobObject.argtypes = [
            wintypes.HANDLE, ctypes.c_int, ctypes.c_void_p, wintypes.DWORD,
            ctypes.POINTER(wintypes.DWORD),
        ]
        self._kernel.QueryInformationJobObject.restype = wintypes.BOOL
        self._kernel.ResumeThread.argtypes = [wintypes.HANDLE]
        self._kernel.ResumeThread.restype = wintypes.DWORD
        self._kernel.CreateToolhelp32Snapshot.argtypes = [wintypes.DWORD, wintypes.DWORD]
        self._kernel.CreateToolhelp32Snapshot.restype = wintypes.HANDLE
        self._kernel.Thread32First.argtypes = [wintypes.HANDLE, ctypes.c_void_p]
        self._kernel.Thread32First.restype = wintypes.BOOL
        self._kernel.Thread32Next.argtypes = [wintypes.HANDLE, ctypes.c_void_p]
        self._kernel.Thread32Next.restype = wintypes.BOOL
        self._kernel.OpenThread.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
        self._kernel.OpenThread.restype = wintypes.HANDLE
        self._kernel.GetProcessIdOfThread.argtypes = [wintypes.HANDLE]
        self._kernel.GetProcessIdOfThread.restype = wintypes.DWORD
        self._kernel.CloseHandle.argtypes = [wintypes.HANDLE]
        self._kernel.CloseHandle.restype = wintypes.BOOL
        security = SecurityAttributes(
            length=ctypes.sizeof(SecurityAttributes),
            security_descriptor=None,
            inherit_handle=False,
        )
        self._job = self._kernel.CreateJobObjectW(ctypes.byref(security), None)
        if not self._job:
            raise ctypes.WinError(ctypes.get_last_error())
        try:
            limits = ExtendedLimitInformation()
            limits.basic_limit_information.limit_flags = 0x2000
            if not self._kernel.SetInformationJobObject(
                self._job, 9, ctypes.byref(limits), ctypes.sizeof(limits),
            ):
                raise ctypes.WinError(ctypes.get_last_error())
            self._assign_windows_process()
            self._verify_windows_process()
            if (getattr(self, "_deadline", None) is not None
                    and time.monotonic() >= self._deadline):
                raise subprocess.TimeoutExpired(self._proc.args, 0)
            self._resume_windows_process()
        except BaseException:
            self.close()
            raise

    def _assign_windows_process(self) -> None:
        import ctypes

        if not self._kernel.AssignProcessToJobObject(self._job, int(self._proc._handle)):
            raise ctypes.WinError(ctypes.get_last_error())

    def _verify_windows_process(self) -> None:
        if self._proc.pid not in self._windows_process_summary()[1]:
            raise RuntimeError("Windows child could not be verified in Job Object")

    def _resume_windows_process(self) -> None:
        import ctypes
        from ctypes import wintypes

        class ThreadEntry(ctypes.Structure):
            _fields_ = [
                ("size", wintypes.DWORD),
                ("usage", wintypes.DWORD),
                ("thread_id", wintypes.DWORD),
                ("owner_process_id", wintypes.DWORD),
                ("base_priority", wintypes.LONG),
                ("delta_priority", wintypes.LONG),
                ("flags", wintypes.DWORD),
            ]

        snapshot = self._kernel.CreateToolhelp32Snapshot(0x00000004, 0)
        if snapshot == wintypes.HANDLE(-1).value:
            raise ctypes.WinError(ctypes.get_last_error())
        thread_ids: list[int] = []
        try:
            entry = ThreadEntry(size=ctypes.sizeof(ThreadEntry))
            found = self._kernel.Thread32First(snapshot, ctypes.byref(entry))
            while found:
                if entry.owner_process_id == self._proc.pid:
                    thread_ids.append(entry.thread_id)
                found = self._kernel.Thread32Next(snapshot, ctypes.byref(entry))
        finally:
            self._close_windows_handle(snapshot)
        if len(thread_ids) != 1:
            raise RuntimeError("Windows child primary thread could not be verified")
        thread = self._open_windows_thread(thread_ids[0])
        try:
            self._verify_windows_thread(thread)
            self._resume_windows_thread(thread)
        finally:
            self._close_windows_handle(thread)

    def _open_windows_thread(self, thread_id: int) -> int:
        import ctypes

        thread = self._kernel.OpenThread(0x0802, False, thread_id)
        if not thread:
            raise ctypes.WinError(ctypes.get_last_error())
        return thread

    def _verify_windows_thread(self, thread: int) -> None:
        if self._kernel.GetProcessIdOfThread(thread) != self._proc.pid:
            raise RuntimeError("Windows child primary thread belongs to another process")

    def _resume_windows_thread(self, thread: int) -> None:
        import ctypes

        if (getattr(self, "_deadline", None) is not None
                and time.monotonic() >= self._deadline):
            raise subprocess.TimeoutExpired(self._proc.args, 0)
        previous_suspend_count = self._kernel.ResumeThread(thread)
        if previous_suspend_count == 0xFFFFFFFF:
            raise ctypes.WinError(ctypes.get_last_error())
        if previous_suspend_count != 1:
            raise RuntimeError("Windows child primary thread had unexpected suspend count")

    def _windows_process_summary(self) -> tuple[int, list[int]]:
        import ctypes
        from ctypes import wintypes

        class ProcessIdList(ctypes.Structure):
            _fields_ = [
                ("assigned_processes", wintypes.DWORD),
                ("listed_processes", wintypes.DWORD),
                ("process_ids", ctypes.c_size_t * 1024),
            ]

        processes = ProcessIdList()
        returned = wintypes.DWORD()
        if not self._kernel.QueryInformationJobObject(
            self._job, 3, ctypes.byref(processes), ctypes.sizeof(processes),
            ctypes.byref(returned),
        ):
            raise OSError("connector process tree could not be inspected")
        return (
            processes.assigned_processes,
            list(processes.process_ids[:processes.listed_processes]),
        )

    def active(self) -> bool:
        if self._job is not None:
            assigned_processes, process_ids = self._windows_process_summary()
            if assigned_processes > len(process_ids):
                return True
            root_running = self._proc.poll() is None
            return any(
                pid != self._proc.pid or root_running
                for pid in process_ids
            )
        if not self._isolate_process_group:
            return self._proc.poll() is None
        try:
            os.killpg(self._pgid, 0)
        except ProcessLookupError:
            return False
        except PermissionError:
            return True
        return True

    def terminate(self) -> None:
        if self._job is not None:
            if self._kernel.TerminateJobObject(self._job, 1):
                return
            raise OSError("connector process tree could not be terminated")
        if not self._isolate_process_group:
            try:
                self._proc.kill()
            except ProcessLookupError:
                pass
            return
        try:
            os.killpg(self._pgid, signal.SIGKILL)
        except ProcessLookupError:
            pass

    def close(self) -> None:
        if self._job is not None:
            job = self._job
            self._job = None
            self._close_windows_handle(job)

    def _close_windows_handle(self, handle: int) -> None:
        self._kernel.CloseHandle(handle)


_PROCESS_TREE_CLASS = _ProcessTree


def run_bounded(
    command: Sequence[str],
    *,
    timeout: float,
    deadline: float | None = None,
    stdout_limit: int = 1024 * 1024,
    stderr_limit: int = 128 * 1024,
    cleanup_grace: float = 1.0,
    input: bytes | None = None,
    env: Mapping[str, str] | None = None,
    cwd: str | None = None,
    isolate_process_group: bool = True,
) -> BoundedProcessResult:
    """Run a command with bounded lifetime and drained, capped pipe output."""
    supervision_started = time.monotonic()
    if (
        not isinstance(timeout, Real)
        or not isinstance(cleanup_grace, Real)
        or isinstance(timeout, bool)
        or isinstance(cleanup_grace, bool)
        or not math.isfinite(float(timeout))
        or not math.isfinite(float(cleanup_grace))
        or not isinstance(stdout_limit, int)
        or not isinstance(stderr_limit, int)
        or timeout <= 0
        or cleanup_grace <= 0
        or (
            deadline is not None
            and (
                not isinstance(deadline, Real)
                or isinstance(deadline, bool)
                or not math.isfinite(float(deadline))
            )
        )
        or isinstance(stdout_limit, bool)
        or isinstance(stderr_limit, bool)
        or not isinstance(isolate_process_group, bool)
        or stdout_limit < 0
        or stderr_limit < 0
        or (input is not None and len(input) > 2_000_000)
    ):
        raise ValueError("process bounds must be positive")
    if os.name not in {"nt", "posix"}:
        raise RuntimeError(f"bounded process unsupported host: {os.name}")
    if os.name == "posix" and not isolate_process_group:
        raise RuntimeError("POSIX bounded process requires an isolated process group")
    absolute_deadline = float(deadline) if deadline is not None else None
    if (
        absolute_deadline is not None
        and absolute_deadline <= time.monotonic()
    ):
        raise subprocess.TimeoutExpired(list(command), float(timeout))
    cleanup_reserve = float(cleanup_grace)
    if absolute_deadline is not None:
        cleanup_reserve = min(
            cleanup_reserve,
            max(0.0, (absolute_deadline - supervision_started) / 2),
        )
    execution_deadline = min(
        supervision_started + float(timeout),
        (
            absolute_deadline - cleanup_reserve
            if absolute_deadline is not None
            else math.inf
        ),
    )
    creationflags = 0
    start_new_session = False
    if os.name == "nt":
        # Popen has no creation-time Job association; supervisor death before assignment leaves an inert suspended child.
        creationflags = (
            _CREATE_SUSPENDED
            | getattr(subprocess, "CREATE_NO_WINDOW", 0)
            | getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
        )
    else:
        start_new_session = isolate_process_group
    process_env = dict(os.environ) if env is None else dict(env)
    process_env["ARTHA_BOUNDED_PROCESS"] = "1"
    proc = subprocess.Popen(
        list(command),
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        stdin=subprocess.PIPE if input is not None else subprocess.DEVNULL,
        env=process_env,
        cwd=cwd,
        close_fds=True,
        creationflags=creationflags,
        start_new_session=start_new_session,
    )
    tree: _ProcessTree | None = None
    try:
        if isolate_process_group:
            try:
                tree = _ProcessTree(proc, absolute_deadline)
            except TypeError as exc:
                if _ProcessTree is not _PROCESS_TREE_CLASS:
                    tree = _ProcessTree(proc)
                    tree._deadline = absolute_deadline
                else:
                    raise exc
        else:
            tree = _ProcessTree(proc, absolute_deadline, isolate_process_group=False)
    except BaseException as setup_error:
        setup_cleanup_failed = False
        try:
            proc.kill()
            cleanup_limit = cleanup_grace
            if absolute_deadline is not None:
                cleanup_limit = min(
                    cleanup_limit,
                    max(0.0, absolute_deadline - time.monotonic()),
                )
            proc.wait(timeout=cleanup_limit)
        except subprocess.TimeoutExpired as exc:
            setup_cleanup_failed = True
            cleanup_error = exc
        except BaseException as exc:
            setup_cleanup_failed = True
            cleanup_error = exc
        finally:
            try:
                for stream in (proc.stdin, proc.stdout, proc.stderr):
                    if stream is not None:
                        stream.close()
            finally:
                _close_process_handle(proc)
        if setup_cleanup_failed:
            raise BoundedProcessCleanupError(
                "connector process cleanup did not finish during setup"
            ) from cleanup_error
        raise setup_error
    stdout_state: dict[str, object] = {"data": b"", "truncated": False}
    stderr_state: dict[str, object] = {"data": b"", "truncated": False}
    overflow = threading.Event()
    threads: list[threading.Thread] = []
    started_threads: list[threading.Thread] = []
    writer = None
    writer_started = False
    propagating = False
    try:
        if proc.stdout is None or proc.stderr is None or (input is not None and proc.stdin is None):
            raise RuntimeError("process pipes unavailable")
        threads = [
            threading.Thread(
                target=_drain,
                args=(proc.stdout, stdout_limit, stdout_state, overflow),
                daemon=True,
            ),
            threading.Thread(
                target=_drain,
                args=(proc.stderr, stderr_limit, stderr_state, overflow),
                daemon=True,
            ),
        ]
        for thread in threads:
            thread.start()
            started_threads.append(thread)
        if input is not None:
            writer = threading.Thread(target=_feed, args=(proc.stdin, input), daemon=True)
            writer.start()
            writer_started = True

        timed_out = False
        overflowed = False
        while proc.poll() is None:
            remaining = execution_deadline - time.monotonic()
            if remaining <= 0:
                timed_out = True
                break
            if overflow.is_set():
                overflowed = True
                break
            try:
                returncode = proc.wait(timeout=min(0.01, remaining))
            except subprocess.TimeoutExpired:
                continue
        returncode = proc.returncode
        if not timed_out and not overflowed:
            while any(thread.is_alive() for thread in threads):
                remaining = execution_deadline - time.monotonic()
                if remaining <= 0:
                    timed_out = True
                    break
                if overflow.is_set():
                    overflowed = True
                    break
                for thread in threads:
                    thread.join(min(0.05, remaining))
            while not timed_out and not overflowed and tree.active():
                remaining = execution_deadline - time.monotonic()
                if remaining <= 0:
                    timed_out = True
                    break
                if overflow.wait(min(0.01, remaining)):
                    overflowed = True
        if not timed_out and not overflowed and time.monotonic() > execution_deadline:
            timed_out = True
        if timed_out or overflowed:
            try:
                tree.terminate()
            except Exception:
                pass
    except BaseException:
        propagating = True
        raise
    finally:
        cleanup_deadline = min(
            time.monotonic() + cleanup_grace,
            absolute_deadline if absolute_deadline is not None else math.inf,
        )
        cleanup_errors: list[str] = []
        active = proc.poll() is None
        try:
            active = active or tree.active()
        except Exception:
            active = True
        if active:
            try:
                tree.terminate()
            except Exception:
                pass
        tree.close()
        try:
            returncode = proc.wait(timeout=max(0.0, cleanup_deadline - time.monotonic()))
        except subprocess.TimeoutExpired:
            cleanup_errors.append("termination could not be confirmed")
        except BaseException:
            cleanup_errors.append("termination could not be confirmed")
        all_threads = [*started_threads, *([writer] if writer_started else [])]
        for thread in all_threads:
            thread.join(max(0.0, cleanup_deadline - time.monotonic()))
        close_threads = [
            threading.Thread(target=_close_stream, args=(stream,), daemon=True)
            for stream in (proc.stdout, proc.stderr, proc.stdin)
            if stream is not None
        ]
        for thread in close_threads:
            thread.start()
        for thread in close_threads:
            thread.join(max(0.0, cleanup_deadline - time.monotonic()))
        for thread in all_threads:
            thread.join(max(0.0, cleanup_deadline - time.monotonic()))
        if any(thread.is_alive() for thread in started_threads):
            cleanup_errors.append("output could not be collected")
        if writer_started and writer.is_alive():
            cleanup_errors.append("input could not be closed")
        if any(thread.is_alive() for thread in close_threads):
            cleanup_errors.append("stream close did not finish")
        if cleanup_errors and not propagating:
            raise BoundedProcessCleanupError(
                "connector process cleanup did not finish: "
                + "; ".join(cleanup_errors)
            )
    if absolute_deadline is not None and time.monotonic() >= absolute_deadline:
        timed_out = True
    if timed_out:
        raise BoundedProcessTimeoutExpired(
            list(command),
            timeout,
            pid=proc.pid,
            output=stdout_state["data"],
            stderr=stderr_state["data"],
        )
    return BoundedProcessResult(
        returncode=returncode,
        stdout=bytes(stdout_state["data"]),
        stderr=bytes(stderr_state["data"]),
        stdout_truncated=bool(stdout_state["truncated"]),
        stderr_truncated=bool(stderr_state["truncated"]),
    )
