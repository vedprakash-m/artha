"""Interpreter-exit diagnostics for the standalone collection CLI."""
from __future__ import annotations

import atexit
import json
import os
import re
import signal
import stat
import sys
import threading
import time
from collections import deque
from datetime import datetime, timezone
from pathlib import Path


REASON = "collection interrupted before finalization"
EXIT_CODE = 3
MAX_BYTES = 64 * 1024
_active = None
_identifier = re.compile(r"[A-Za-z_][A-Za-z0-9_]{0,63}\Z")


def _type(exc):
    name = type(exc).__name__
    return name if _identifier.fullmatch(name) else "Exception"


def _source(tb):
    fallback = None
    while tb is not None:
        path = Path(tb.tb_frame.f_code.co_filename)
        if path.parent.name in {"connectors", "lib"} and path.stem != "pipeline_exit" and _identifier.fullmatch(path.stem):
            return path.stem
        if path.name == "pipeline.py":
            fallback = "pipeline"
        tb = tb.tb_next
    return fallback


def _row(event, timestamp=None):
    return {"event": event, "timestamp": timestamp or datetime.now(timezone.utc).isoformat(),
            "reason": REASON}


def _append(path, rows):
    from lib.local_paths import local_dir

    root = local_dir().absolute()
    path = Path(path).absolute()
    if path.parent != root or path.name in {"", ".", ".."}:
        return
    payload = b"".join((json.dumps(row, separators=(",", ":")) + "\n").encode("utf-8") for row in rows)
    if not payload or len(payload) > MAX_BYTES:
        return
    if os.name == "nt":
        from catchup_core.quarantine_fs_windows import (  # noqa: PLC0415
            QuarantineFilesystemError, WindowsQuarantineDirectory,
        )
        with WindowsQuarantineDirectory.open(root) as parent:
            try:
                opened = parent.create_file(path.name)
            except QuarantineFilesystemError:
                opened = parent.open_file(path.name, writable=True, private=False)
            with opened, opened.lock():
                size = opened.snapshot().size
                if size + len(payload) > MAX_BYTES:
                    return
                opened.seek(size)
                opened.write_all(payload)
                opened.flush()
        return
    if not hasattr(os, "O_NOFOLLOW"):
        return
    flags = os.O_WRONLY | os.O_APPEND | os.O_NOFOLLOW | os.O_NONBLOCK
    try:
        descriptor = os.open(path, flags | os.O_CREAT | os.O_EXCL, 0o600)
    except FileExistsError:
        descriptor = os.open(path, flags)
    try:
        import fcntl

        try:
            fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return
        metadata = os.fstat(descriptor)
        if not stat.S_ISREG(metadata.st_mode) or metadata.st_nlink != 1:
            return
        if metadata.st_size + len(payload) > MAX_BYTES:
            return
        remaining = memoryview(payload)
        while remaining:
            written = os.write(descriptor, remaining)
            if not written:
                return
            remaining = remaining[written:]
        os.fsync(descriptor)
    finally:
        os.close(descriptor)


class CollectionExit:
    def __init__(self, path: Path):
        self.path = path
        self.started = False
        self.finalized = False
        self.nonzero = False
        self.interrupted = False
        self.lock = threading.Lock()
        self.pending = deque(maxlen=64)
        self.previous_thread = None
        self.previous_exception = None
        self.previous_signals = {}
        self.close_handler = None

    def start(self):
        self.started = True

    def finalize(self):
        self.finalized = True

    def event(self, event, *, exception=None, tb=None):
        if not self.started or self.finalized:
            return
        row = _row(event)
        if event in {"return", "interpreter_exit"}:
            row["source"] = "pipeline"
        elif event == "thread_exception":
            row["source"] = "thread"
        if exception is not None:
            row["type"] = _type(exception)
            source = _source(tb)
            if source:
                row["source"] = source
        self.pending.append(row)

    def report(self):
        try:
            print(f"[pipeline] ERROR: {REASON}", file=sys.stderr)
        except (OSError, ValueError):
            pass

    def main_exception(self, exc):
        if not self.started or self.finalized:
            return
        self.event("main_exception", exception=exc, tb=exc.__traceback__)
        if isinstance(exc, SystemExit):
            self.nonzero = exc.code is not None and exc.code != 0
        else:
            self.nonzero = True

    def exit_status(self, status):
        if self.started and not self.finalized:
            if status == 0:
                self.event("return", exception=SystemExit(0))
                self.report()
                self.nonzero = True
                return EXIT_CODE
            if status is not None and status != 0:
                self.nonzero = True
        return status

    def thread_exception(self, args):
        self.event("thread_exception", exception=args.exc_value, tb=args.exc_traceback)
        if self.previous_thread is not None:
            self.previous_thread(args)

    def interpreter_exception(self, kind, value, tb):
        self.main_exception(value)
        if self.previous_exception is not None:
            self.previous_exception(kind, value, tb)

    def signal(self, signum, frame):
        if self.started and not self.finalized:
            self.interrupted = True
            self.pending.append(("signal", signal.Signals(signum).name, time.time_ns()))
        if not self.started or self.finalized:
            previous = self.previous_signals.get(signum, signal.SIG_DFL)
            if callable(previous):
                previous(signum, frame)
            elif previous == signal.SIG_DFL:
                signal.signal(signum, previous)
                signal.raise_signal(signum)
            return
        previous = self.previous_signals.get(signum, signal.SIG_DFL)
        if callable(previous):
            previous(signum, frame)
        elif signum == getattr(signal, "SIGINT", None):
            raise KeyboardInterrupt
        elif signum in (getattr(signal, "SIGTERM", None), getattr(signal, "SIGBREAK", None)):
            raise SystemExit(EXIT_CODE)

    def install(self):
        self.previous_thread = threading.excepthook
        self.previous_exception = sys.excepthook
        threading.excepthook = self.thread_exception
        sys.excepthook = self.interpreter_exception
        atexit.register(self.at_exit)
        for name in ("SIGINT", "SIGTERM", "SIGBREAK"):
            signum = getattr(signal, name, None)
            if signum is not None:
                try:
                    self.previous_signals[signum] = signal.signal(signum, self.signal)
                except (OSError, ValueError):
                    pass
        if sys.platform == "win32":
            self._install_console_close()

    def console_signal(self, event):
        if event not in (2, 5, 6):  # CLOSE, LOGOFF, SHUTDOWN
            return False
        if not self.started or self.finalized:
            return False
        name = {2: "CTRL_CLOSE_EVENT", 5: "CTRL_LOGOFF_EVENT", 6: "CTRL_SHUTDOWN_EVENT"}[event]
        self.interrupted = True
        self.pending.append(("signal", name, time.time_ns()))
        import _thread

        _thread.interrupt_main()
        return True

    def _install_console_close(self):
        import ctypes
        from ctypes import wintypes

        handler_type = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.DWORD)

        @handler_type
        def close(event):
            return self.console_signal(event)

        library = ctypes.WinDLL("kernel32", use_last_error=True)
        install = library.SetConsoleCtrlHandler
        install.argtypes = (handler_type, wintypes.BOOL)
        install.restype = wintypes.BOOL
        if install(close, True):
            self.close_handler = close

    def at_exit(self):
        if not self.started or self.finalized:
            return
        self.event("interpreter_exit")
        try:
            if self.lock.acquire(timeout=0.1):
                try:
                    rows = []
                    while self.pending:
                        entry = self.pending.popleft()
                        if isinstance(entry, tuple):
                            _, name, stamp = entry
                            timestamp = datetime.fromtimestamp(stamp / 1_000_000_000, timezone.utc).isoformat()
                            rows.append({**_row("signal", timestamp), "signal": name})
                        else:
                            rows.append(entry)
                    try:
                        _append(self.path, rows)
                    except (OSError, ValueError, RuntimeError):
                        pass
                finally:
                    self.lock.release()
        finally:
            if self.interrupted or not self.nonzero:
                self.report()
                if not self.interrupted and not self.nonzero:
                    # atexit cannot change a pending zero status by returning or raising.
                    os._exit(EXIT_CODE)


def install(path: Path) -> CollectionExit:
    global _active
    _active = CollectionExit(path)
    _active.install()
    return _active


def start():
    if _active is not None:
        _active.start()


def finalize():
    if _active is not None:
        _active.finalize()


def run(main):
    from lib.local_paths import local_dir_path

    diagnostics = install(local_dir_path() / "pipeline-exit-diagnostics.jsonl")
    try:
        status = main()
    except BaseException as exc:
        diagnostics.main_exception(exc)
        if isinstance(exc, SystemExit) and exc.code in (None, 0) and diagnostics.started and not diagnostics.finalized:
            diagnostics.nonzero = True
            diagnostics.report()
            raise SystemExit(EXIT_CODE) from None
        raise
    return diagnostics.exit_status(status)
