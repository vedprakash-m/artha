"""Standalone collection interruption diagnostics and Windows pipe reproduction."""
from __future__ import annotations

import json
import os
import shutil
import signal
import subprocess
import sys
import textwrap
import time
from pathlib import Path

import pytest


SCRIPTS = Path(__file__).resolve().parents[2] / "scripts"
REASON = "collection interrupted before finalization"


def _python(code, tmp_path):
    env = {**os.environ, "PYTHONPATH": str(SCRIPTS), "PYTHONIOENCODING": "utf-8",
           "ARTHA_LOCAL_DIR": str(tmp_path / "local")}
    return subprocess.run([sys.executable, "-B", "-c", code, str(tmp_path / "local" / "exit.jsonl")],
                          env=env, capture_output=True, text=True, timeout=15)


def _events(path):
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]


def _log(tmp_path):
    return tmp_path / "local" / "exit.jsonl"


def test_interpreter_exit_converts_zero_and_records_only_safe_fields(tmp_path):
    result = _python("""
import sys
from pathlib import Path
from lib.pipeline_exit import install
diagnostic = install(Path(sys.argv[1]))
diagnostic.start()
""", tmp_path)
    assert result.returncode == 3, result.stderr
    assert REASON in result.stderr
    events = _events(_log(tmp_path))
    assert [item["event"] for item in events] == ["interpreter_exit"]
    assert events[0]["source"] == "pipeline"
    assert events[0]["reason"] == REASON
    assert set(events[0]) == {"event", "timestamp", "reason", "source"}


def test_main_system_exit_zero_is_named_and_nonzero(tmp_path):
    result = _python("""
import sys
from pathlib import Path
from lib import pipeline_exit
from lib.pipeline_exit import install
diagnostic = install(Path(sys.argv[1]))
pipeline_exit.install = lambda path: diagnostic
def main():
    diagnostic.start()
    raise SystemExit(0)
raise SystemExit(pipeline_exit.run(main))
""", tmp_path)
    assert result.returncode == 3
    assert REASON in result.stderr
    events = _events(_log(tmp_path))
    assert events[0]["event"] == "main_exception"
    assert events[0]["type"] == "SystemExit"


def test_unmanaged_thread_exception_is_recorded_without_message(tmp_path):
    result = _python("""
import sys, threading
from pathlib import Path
from lib.pipeline_exit import install
diagnostic = install(Path(sys.argv[1]))
diagnostic.start()
def fail():
    raise RuntimeError("PRIVATE-CANARY")
thread = threading.Thread(target=fail)
thread.start()
thread.join()
raise SystemExit(3)
""", tmp_path)
    assert result.returncode == 3
    events = _events(_log(tmp_path))
    assert events[0]["event"] == "thread_exception"
    assert events[0]["type"] == "RuntimeError"
    assert events[0]["source"] == "thread"
    assert "PRIVATE-CANARY" not in _log(tmp_path).read_text(encoding="utf-8")


def test_finalized_collection_does_not_change_exit_or_write(tmp_path):
    result = _python("""
import sys
from pathlib import Path
from lib.pipeline_exit import install
diagnostic = install(Path(sys.argv[1]))
diagnostic.start()
diagnostic.finalize()
raise SystemExit(0)
""", tmp_path)
    assert result.returncode == 0
    assert not _log(tmp_path).exists()


def test_signal_is_named(tmp_path):
    result = _python("""
import sys, signal
from pathlib import Path
from lib.pipeline_exit import install
diagnostic = install(Path(sys.argv[1]))
diagnostic.start()
signal.raise_signal(signal.SIGTERM)
""", tmp_path)
    assert result.returncode == 3, result.stderr
    events = _events(_log(tmp_path))
    assert events[0]["event"] == "signal"
    assert events[0]["signal"] == "SIGTERM"


def test_signal_only_records_in_memory_and_propagates_without_lock_or_io(tmp_path, monkeypatch):
    from lib.pipeline_exit import CollectionExit

    diagnostic = CollectionExit(tmp_path / "exit.jsonl")
    diagnostic.start()

    class ForbiddenLock:
        def __enter__(self):
            raise AssertionError("signal took a lock")

        def acquire(self, *args, **kwargs):
            raise AssertionError("signal took a lock")

    diagnostic.lock = ForbiddenLock()
    monkeypatch.setattr(os, "fsync", lambda *_: (_ for _ in ()).throw(AssertionError("signal flushed")))

    def interrupt(*_):
        raise KeyboardInterrupt

    diagnostic.previous_signals[signal.SIGINT] = interrupt
    with pytest.raises(KeyboardInterrupt):
        diagnostic.signal(signal.SIGINT, None)
    assert not diagnostic.path.exists()
    assert list(diagnostic.pending)[0][:2] == ("signal", "SIGINT")


def test_ctrl_c_during_diagnostic_write_exits_promptly(tmp_path):
    started = time.monotonic()
    baseline = _python("import signal; signal.signal(signal.SIGINT, signal.default_int_handler); "
                       "signal.raise_signal(signal.SIGINT)", tmp_path)
    result = _python("""
import signal, sys, threading, time
from pathlib import Path
from lib.pipeline_exit import install
signal.signal(signal.SIGINT, signal.default_int_handler)
diagnostic = install(Path(sys.argv[1]))
diagnostic.start()
diagnostic.nonzero = True
marker = threading.Event()
if sys.platform == "win32":
    from catchup_core.quarantine_fs_windows import WindowsQuarantineFile
    original = WindowsQuarantineFile.flush
    def slow(self):
        marker.set()
        time.sleep(3)
        return original(self)
    WindowsQuarantineFile.flush = slow
else:
    original = __import__("os").fsync
    def slow(fd):
        marker.set()
        time.sleep(3)
        return original(fd)
    __import__("os").fsync = slow
diagnostic.event("interpreter_exit")
threading.Thread(target=diagnostic.at_exit, daemon=True).start()
assert marker.wait(3)
try:
    signal.raise_signal(signal.SIGINT)
except KeyboardInterrupt:
    print("interrupted", flush=True)
    raise
""", tmp_path)
    assert baseline.returncode != 0
    assert result.returncode == baseline.returncode
    assert "interrupted" in result.stdout
    assert time.monotonic() - started < 2.5


def test_owner_signal_system_exit_preserves_exact_status(tmp_path):
    result = _python("""
import signal, sys
from pathlib import Path
from lib.pipeline_exit import install
diagnostic = install(Path(sys.argv[1]))
diagnostic.start()
def owner_interrupt(*_):
    raise SystemExit(130)
diagnostic.previous_signals[signal.SIGINT] = owner_interrupt
signal.raise_signal(signal.SIGINT)
""", tmp_path)
    assert result.returncode == 130, result.stderr
    events = _events(_log(tmp_path))
    assert events[0]["event"] == "signal"
    assert events[0]["signal"] == "SIGINT"


def test_pipeline_wrapper_preserves_owner_interrupt_status(tmp_path):
    result = _python("""
import signal, sys
from pathlib import Path
from lib import pipeline_exit
diagnostic = pipeline_exit.install(Path(sys.argv[1]))
pipeline_exit.install = lambda path: diagnostic
def owner_interrupt(*_):
    raise SystemExit(130)
diagnostic.previous_signals[signal.SIGINT] = owner_interrupt
def main():
    diagnostic.start()
    signal.raise_signal(signal.SIGINT)
raise SystemExit(pipeline_exit.run(main))
""", tmp_path)
    assert result.returncode == 130, result.stderr
    events = _events(_log(tmp_path))
    assert any(item.get("type") == "SystemExit" for item in events)


def test_console_close_only_records_and_interrupts_main(tmp_path, monkeypatch):
    import _thread
    from lib.pipeline_exit import CollectionExit

    diagnostic = CollectionExit(tmp_path / "exit.jsonl")
    diagnostic.start()
    calls = []
    monkeypatch.setattr(_thread, "interrupt_main", lambda: calls.append("interrupt"))
    assert diagnostic.console_signal(2) is True
    assert calls == ["interrupt"]
    assert list(diagnostic.pending)[0][0:2] == ("signal", "CTRL_CLOSE_EVENT")
    assert not diagnostic.path.exists()


def test_diagnostic_refuses_leaf_link(tmp_path, monkeypatch):
    from lib.local_paths import local_dir
    from lib.pipeline_exit import CollectionExit

    root = tmp_path / "local"
    monkeypatch.setenv("ARTHA_LOCAL_DIR", str(root))
    local_dir()
    path = root / "exit.jsonl"
    target = tmp_path / "target"
    if os.name == "nt":
        target.mkdir()
        linked = subprocess.run(["cmd.exe", "/c", "mklink", "/J", str(path), str(target)],
                                capture_output=True, text=True)
        assert linked.returncode == 0, linked.stderr
    else:
        target.write_text("sentinel", encoding="utf-8")
        path.symlink_to(target)
    diagnostic = CollectionExit(path)
    diagnostic.start()
    diagnostic.nonzero = True
    diagnostic.event("interpreter_exit")
    diagnostic.at_exit()
    if target.is_dir():
        assert not list(target.iterdir())
    else:
        assert target.read_text(encoding="utf-8") == "sentinel"


def test_diagnostic_refuses_append_at_size_cap(tmp_path, monkeypatch):
    from lib.local_paths import local_dir
    from lib.pipeline_exit import CollectionExit

    root = tmp_path / "local"
    monkeypatch.setenv("ARTHA_LOCAL_DIR", str(root))
    local_dir()
    path = root / "exit.jsonl"
    before = b"x" * (64 * 1024 - 1)
    path.write_bytes(before)
    diagnostic = CollectionExit(path)
    diagnostic.start()
    diagnostic.nonzero = True
    diagnostic.event("interpreter_exit")
    diagnostic.at_exit()
    assert path.read_bytes() == before


def test_diagnostic_refuses_paths_outside_validated_root(tmp_path, monkeypatch):
    from lib.local_paths import local_dir
    from lib.pipeline_exit import CollectionExit

    root = tmp_path / "local"
    outside = tmp_path / "outside.jsonl"
    monkeypatch.setenv("ARTHA_LOCAL_DIR", str(root))
    local_dir()
    diagnostic = CollectionExit(outside)
    diagnostic.start()
    diagnostic.nonzero = True
    diagnostic.event("interpreter_exit")
    diagnostic.at_exit()
    assert not outside.exists()


def _checkout(tmp_path):
    checkout = tmp_path / "checkout"
    shutil.copytree(SCRIPTS, checkout / "scripts", ignore=shutil.ignore_patterns("__pycache__", "*.pyc"))
    for name in ("config", "state", "tmp"):
        (checkout / name).mkdir()
    (checkout / "config" / "connectors.yaml").write_text(textwrap.dedent("""\
        connectors:
          rss_feed:
            enabled: true
            fetch: {handler: connectors.rss_feed}
            retry: {max_attempts: 0}
          homeassistant:
            enabled: true
            fetch: {handler: connectors.homeassistant}
            retry: {max_attempts: 0}
    """), encoding="utf-8")
    (checkout / "config" / "artha_config.yaml").write_text("{}\n", encoding="utf-8")
    (checkout / "config" / "guardrails.yaml").write_text("input: []\ntool: []\noutput: []\n", encoding="utf-8")
    (checkout / "scripts" / "sitecustomize.py").write_text(textwrap.dedent("""\
        import os
        from lib import auth
        auth.load_auth_context = lambda *args, **kwargs: {}
        if os.environ.get("SYNTHETIC_BASELINE") == "1":
            from lib import pipeline_exit
            pipeline_exit.run = lambda main: main()
            pipeline_exit.start = lambda: None
            pipeline_exit.finalize = lambda: None
    """), encoding="utf-8")
    fake = textwrap.dedent("""\
        import os
        import sys
        import time
        if os.environ.get("SYNTHETIC_FAULT") == "main-exit" and __name__ == "connectors.rss_feed":
            raise SystemExit(0)
        def fetch(*, source_tag, **kwargs):
            for index in range(140):
                print("synthetic stdout " + str(index), flush=True)
                print("synthetic stderr " + str(index), file=sys.stderr, flush=True)
                time.sleep(.008)
            source = "rss" if source_tag == "rss_feed" else source_tag
            yield {"id": "synthetic", "source": source, "subject": "Synthetic",
                   "body": "Synthetic", "date_iso": "2030-01-01T00:00:00Z"}
    """)
    for module in ("rss_feed", "homeassistant"):
        (checkout / "scripts" / "connectors" / f"{module}.py").write_text(fake, encoding="utf-8")
    return checkout


def _powershell(checkout, local, capture, *, baseline=False, fault=None, verbose=False):
    env = {**os.environ, "PYTHONPATH": str(checkout / "scripts"), "PYTHONIOENCODING": "utf-8",
           "ARTHA_LOCAL_DIR": str(local), "ARTHA_NO_REEXEC": "1", "ARTHA_PREFLIGHT_READ_ONLY": "1"}
    if baseline:
        env["SYNTHETIC_BASELINE"] = "1"
    if fault:
        env["SYNTHETIC_FAULT"] = fault
    args = "--since 2030-01-01T00:00:00Z --output tmp/intake.jsonl"
    if verbose:
        args += " --verbose"
    command = (f"$o = & '{sys.executable}' -B scripts\\pipeline.py {args} 2>&1; "
               f"$rc = $LASTEXITCODE; $o | Set-Content -LiteralPath '{capture}' -Encoding utf8; exit $rc")
    return subprocess.run(["powershell.exe", "-NoProfile", "-Command", command], cwd=checkout, env=env,
                          capture_output=True, text=True, timeout=35)


@pytest.mark.skipif(sys.platform != "win32", reason="requires Windows PowerShell 5 native pipe behavior")
@pytest.mark.timeout(300)
def test_windows_powershell_merged_pipe_twenty_baseline_and_twenty_diagnostic(tmp_path):
    checkout = _checkout(tmp_path)
    counts = {"baseline": 0, "diagnostic": 0, "early_zero": 0,
              "early_diagnostic": 0, "diagnostic_verified": 0}
    for baseline in (True, False):
        for iteration in range(20):
            local = tmp_path / f"local-{baseline}-{iteration}"
            capture = tmp_path / f"capture-{baseline}-{iteration}.txt"
            result = _powershell(checkout, local, capture, baseline=baseline, verbose=iteration % 2 == 0)
            assert result.returncode in (0, 3), (result.returncode, result.stderr, capture.read_text(encoding="utf-8"))
            output = capture.read_text(encoding="utf-8-sig")
            assert "synthetic stdout" in output and "synthetic stderr" in output
            checkpoint = local / "pipeline-checkpoint.json"
            diagnostic = local / "pipeline-exit-diagnostics.jsonl"
            if "Done:" not in output:
                if baseline:
                    counts["early_zero"] += result.returncode == 0
                else:
                    counts["early_diagnostic"] += 1
                    assert result.returncode == 3, (iteration, result.returncode, output)
                    assert diagnostic.is_file(), (iteration, output)
                    assert any(item["reason"] == REASON for item in _events(diagnostic))
                    counts["diagnostic_verified"] += 1
            else:
                assert not checkpoint.exists()
                assert result.returncode == 0, (result.returncode, output)
                assert not diagnostic.exists()
            counts["baseline" if baseline else "diagnostic"] += 1
    assert counts["baseline"] == counts["diagnostic"] == 20
    assert counts["early_zero"] == 0, counts
    assert counts["early_diagnostic"] == counts["diagnostic_verified"], counts
    print(f"PowerShell iterations: {counts}")


@pytest.mark.skipif(sys.platform != "win32", reason="requires Windows PowerShell 5 native pipe behavior")
def test_windows_pipeline_main_system_exit_zero_is_rewritten(tmp_path):
    checkout = _checkout(tmp_path)
    local = tmp_path / "local"
    capture = tmp_path / "capture.txt"
    result = _powershell(checkout, local, capture, fault="main-exit")
    assert result.returncode == 3, result.stderr
    events = _events(local / "pipeline-exit-diagnostics.jsonl")
    assert events[0]["event"] == "main_exception"
    assert events[0]["type"] == "SystemExit"
    assert events[0]["source"] == "rss_feed"
    assert "Done:" not in capture.read_text(encoding="utf-8-sig")
