"""Work refresh: one projects writer under the write fence, direct ADO independent of the background agent."""
import ctypes
import os
import sys
import time

import pytest

import work_loop
from work_loop import LoopMode, WorkLoop

_FAKE_BACKGROUND_AGENT = '''
import os, pathlib, subprocess, sys, time
grand = ("import pathlib, sys, time; time.sleep(float(sys.argv[2])); "
         "pathlib.Path(sys.argv[1]).write_text('overwritten')")
child = subprocess.Popen([sys.executable, "-c", grand, os.environ["FAKE_PROJECTS"], "3.5"])
pathlib.Path(os.environ["FAKE_PID"]).write_text(str(child.pid))
time.sleep(60)
'''


def _pid_gone(pid, timeout):
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        if os.name == "nt":
            from ctypes import wintypes
            kernel = ctypes.WinDLL("kernel32", use_last_error=True)
            kernel.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
            kernel.OpenProcess.restype = wintypes.HANDLE
            kernel.GetExitCodeProcess.argtypes = [wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD)]
            handle = kernel.OpenProcess(0x1000, False, pid)
            if not handle:
                return True
            code = wintypes.DWORD()
            done = kernel.GetExitCodeProcess(handle, ctypes.byref(code)) and code.value != 259
            kernel.CloseHandle(handle)
            if done:
                return True
        else:
            try:
                os.kill(pid, 0)
            except OSError:
                return True
        time.sleep(0.05)
    return False


@pytest.fixture
def isolated(monkeypatch, tmp_path, background_policies):
    import pipeline

    state = tmp_path / "state" / "work"
    state.mkdir(parents=True)
    monkeypatch.setattr(work_loop, "_REPO_ROOT", tmp_path)
    monkeypatch.setattr(work_loop, "_WORK_STATE_DIR", state)
    monkeypatch.setattr(work_loop, "_BACKGROUND_AGENT_TRACKER_FILE", state / ".background_agent_tracker.json")
    monkeypatch.setattr(work_loop, "_AUDIT_FILE", state / "work-audit.md")
    monkeypatch.setattr(work_loop, "_BACKGROUND_AGENT_COMMAND", ("example-agent",))
    monkeypatch.setattr(work_loop.work_publication, "enrolled", lambda: False)
    monkeypatch.setattr(work_loop, "_background_agent_poison_path", lambda: state.parent.parent / "background-agent-unverified.json")
    monkeypatch.setattr(WorkLoop, "_load_graph_auth", lambda self: {})
    monkeypatch.setattr(WorkLoop, "_fire_knowledge_hub_async", lambda self: None)
    monkeypatch.setattr(WorkLoop, "_load_ado_config", lambda self: {})
    monkeypatch.setattr(WorkLoop, "_load_schedule_config", lambda self: {})
    monkeypatch.setattr(pipeline, "load_connectors_config", lambda: {"connectors": {}})
    return state


def _fake_background_agent(monkeypatch, tmp_path):
    script = tmp_path / "fake_background_agent.py"
    script.write_text(_FAKE_BACKGROUND_AGENT, encoding="utf-8")
    projects = tmp_path / "state" / "work" / "work-projects.md"
    marker = tmp_path / "grandchild.pid"
    monkeypatch.setenv("FAKE_PROJECTS", str(projects))
    monkeypatch.setenv("FAKE_PID", str(marker))
    monkeypatch.setattr(work_loop, "_BACKGROUND_AGENT_COMMAND", (sys.executable, str(script)))
    return projects, marker


def _background_agent_loop():
    loop = WorkLoop(mode=LoopMode.REFRESH, provider_timeout_sec=2)
    loop._result.providers.background_agent = True
    loop._result.providers.background_agent_agent = "synthetic"
    return loop


def test_timed_out_background_agent_tree_is_gone_before_the_fence_can_be_released(monkeypatch, tmp_path, isolated):
    projects, marker = _fake_background_agent(monkeypatch, tmp_path)
    monkeypatch.setattr(work_loop, "_BACKGROUND_AGENT_GRACE_SEC", 0.5)
    loop = _background_agent_loop()
    loop._fetch_parallel()

    assert not loop._background_agent_thread.is_alive()
    assert any("timeout" in error for error in loop._result.errors)
    assert "background_agent" in loop._result.degraded_providers
    assert _pid_gone(int(marker.read_text()), 3.0)
    time.sleep(4.0)
    assert not projects.exists()


def test_run_stops_a_live_background_agent_before_audit_and_fence_release(monkeypatch, tmp_path, isolated):
    projects, marker = _fake_background_agent(monkeypatch, tmp_path)
    loop = _background_agent_loop()
    seen = {}

    def fetch():
        loop._background_agent_attempted = True
        loop._background_agent_started_at = time.time()
        loop._background_agent_deadline = time.monotonic() + 2.5
        loop._fire_background_agent_async()
        deadline = time.monotonic() + 8
        while not marker.exists() and time.monotonic() < deadline:
            time.sleep(0.05)

    def process():
        raise RuntimeError("synthetic stage failure")

    monkeypatch.setattr(loop, "_stage_preflight", lambda: None)
    monkeypatch.setattr(loop, "_stage_fetch", fetch)
    monkeypatch.setattr(loop, "_stage_process", process)
    monkeypatch.setattr(loop, "_stage_audit", lambda **kw: seen.update(alive=loop._background_agent_thread.is_alive()))
    monkeypatch.setattr(loop, "_stage_learn_async", lambda: None)
    loop._run_fenced()

    assert seen == {"alive": False}
    assert not loop._background_agent_thread.is_alive()
    assert _pid_gone(int(marker.read_text()), 3.0)
    time.sleep(3.5)
    assert not projects.exists()


def test_unverified_background_agent_cleanup_aborts_the_refresh_before_any_write(monkeypatch, isolated):
    from lib.bounded_process import BoundedProcessCleanupError

    def unverified(*args, **kwargs):
        raise BoundedProcessCleanupError("synthetic")

    monkeypatch.setattr(work_loop, "run_bounded", unverified)
    loop = _background_agent_loop()
    monkeypatch.setattr(loop, "_stage_preflight", lambda: None)
    monkeypatch.setattr(loop, "_stage_process", lambda: pytest.fail("wrote after an unverified background agent stop"))
    monkeypatch.setattr(loop, "_stage_reason", lambda: pytest.fail("wrote after an unverified background agent stop"))
    monkeypatch.setattr(loop, "_stage_finalize", lambda: pytest.fail("wrote after an unverified background agent stop"))
    monkeypatch.setattr(loop, "_stage_audit", lambda **kw: pytest.fail("audited after an unverified background agent stop"))
    monkeypatch.setattr(loop, "_stage_learn_async", lambda: pytest.fail("learned after an unverified background agent stop"))
    loop._run_fenced()

    assert any("process cleanup unverified" in error for error in loop._result.errors)
    assert any("background_agent writer not verified stopped" in error for error in loop._result.errors)
    assert "process" not in loop._result.stages_completed


def test_cli_does_not_refresh_addons_after_unverified_stop(monkeypatch, isolated):
    from work import work_map

    loop, _ = _unverified_run(monkeypatch)
    monkeypatch.setattr(work_loop, "WorkLoop", lambda **_: loop)
    monkeypatch.setattr(work_map, "refresh", lambda *_: pytest.fail("refreshed after an unverified background agent stop"))
    assert work_loop.main(["--mode", "refresh", "--quiet"]) == 1
    assert loop._background_agent_writer_unverified


@pytest.mark.parametrize("outcome", ["ok", "error", None])
@pytest.mark.parametrize("preflight_ado", [False, True])
def test_direct_ado_runs_and_writes_projects_whatever_background_agent_reported(
    monkeypatch, isolated, outcome, preflight_ado,
):
    import yaml
    import pipeline

    monkeypatch.setattr(pipeline, "load_connectors_config", lambda: {"connectors": {
        "ado_workitems": {"enabled": True},
    }})
    record = {"id": "42", "source": "ado", "date_iso": "2026-03-01",
              "title": "Synthetic project", "state": "Active"}
    loop = _background_agent_loop()
    loop._result.providers.ado = preflight_ado
    calls = []

    def fire(self):
        self._background_agent_outcome = outcome
        if outcome == "error":
            self._background_agent_error = "synthetic background agent failure"

    def ado():
        calls.append("ado")
        loop._connector_data["ado"] = [record]

    monkeypatch.setattr(WorkLoop, "_fire_background_agent_async", fire)
    monkeypatch.setattr(loop, "_run_ado", ado)
    loop._fetch_parallel()
    loop._write_domain_files_from_connector_data()

    assert calls == ["ado"]
    text = (isolated / "work-projects.md").read_text(encoding="utf-8")
    assert "Synthetic project" in text
    assert yaml.safe_load(text.split("---", 2)[1])["providers_used"] == ["ado_workitems"]
    assert "projects" in loop._result.domains_refreshed
    assert bool(loop._result.errors) is (outcome != "ok")
    assert ("background_agent" in loop._result.degraded_providers) is (outcome != "ok")
    loop._result.domains_refreshed.extend(["calendar", "comms"])
    monkeypatch.setattr(WorkLoop, "run", lambda self: loop._result)
    assert work_loop.main(["--mode", "refresh", "--quiet"]) == 0


def test_unconfigured_ado_without_a_passing_preflight_is_not_scheduled(monkeypatch, isolated):
    loop = _background_agent_loop()
    monkeypatch.setattr(WorkLoop, "_fire_background_agent_async", lambda self: setattr(self, "_background_agent_outcome", "ok"))
    monkeypatch.setattr(loop, "_run_ado", lambda: pytest.fail("ADO scheduled without a binding"))
    loop._fetch_parallel()
    assert not loop._result.errors


def test_direct_ado_does_not_wait_for_background_agent_and_shares_the_refresh_deadline(monkeypatch, isolated):
    import pipeline

    monkeypatch.setattr(pipeline, "load_connectors_config", lambda: {"connectors": {
        "ado_workitems": {"enabled": True},
    }})
    seen = []
    monkeypatch.setattr(pipeline, "fetch_work_single",
                        lambda name, cfg, **kw: (seen.append((name, kw, time.monotonic())) or [], 0, None))
    loop = _background_agent_loop()
    release = []

    def fire(self):
        self._background_agent_outcome = "ok"
        release.append(time.monotonic())

    monkeypatch.setattr(WorkLoop, "_fire_background_agent_async", fire)
    started = time.monotonic()
    loop._fetch_parallel()
    assert [name for name, _kw, _t in seen] == ["ado_workitems"]
    assert seen[0][1]["deadline"] == loop._fetch_deadline
    assert seen[0][2] - started < 1.0


def _recording_stages(loop, calls):
    for name in ("preflight", "fetch", "process", "reason", "finalize"):
        setattr(loop, f"_stage_{name}", lambda n=name: calls.append(n))
    loop._stage_audit = lambda **kw: calls.append("audit")
    loop._stage_learn_async = lambda: calls.append("learn")


def _unverified_run(monkeypatch):
    from lib.bounded_process import BoundedProcessCleanupError

    def unverified(*args, **kwargs):
        raise BoundedProcessCleanupError("synthetic")

    monkeypatch.setattr(work_loop, "run_bounded", unverified)
    loop = _background_agent_loop()
    calls = []
    _recording_stages(loop, calls)
    loop._stage_fetch = lambda: loop_fetch(loop)
    return loop, calls


def loop_fetch(loop):
    WorkLoop._stage_fetch(loop)


def test_unverified_stop_poisons_the_fence_until_the_supervisor_is_gone(monkeypatch, tmp_path, isolated):
    import json
    import subprocess

    poison = work_loop._background_agent_poison_path()
    loop, calls = _unverified_run(monkeypatch)
    loop._run_fenced()
    # No Work write (audit, learn, later stages) follows an unverified stop.
    assert calls == ["preflight"]
    assert json.loads(poison.read_text())["supervisor_pid"] == os.getpid()

    holder = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"])
    try:
        poison.write_text(json.dumps({"supervisor_pid": holder.pid, "run_id": "synthetic"}))
        audit = isolated / "work-audit.md"
        before = audit.read_bytes() if audit.exists() else None
        refused = WorkLoop(mode=LoopMode.REFRESH)
        refused_calls = []
        _recording_stages(refused, refused_calls)
        refused._run_fenced()
        assert refused_calls == []
        assert any("background_agent writer not verified stopped" in e for e in refused._result.errors)
        assert refused._result.stages_completed == []
        assert (audit.read_bytes() if audit.exists() else None) == before
    finally:
        holder.kill()
        holder.wait(timeout=10)
    assert _pid_gone(holder.pid, 5.0)

    cleared = WorkLoop(mode=LoopMode.REFRESH)
    cleared_calls = []
    _recording_stages(cleared, cleared_calls)
    cleared._run_fenced()
    assert cleared_calls[:2] == ["preflight", "fetch"] and "audit" in cleared_calls
    assert not cleared._result.errors
    assert not poison.exists()


def test_unreadable_poison_marker_refuses(isolated):
    work_loop._background_agent_poison_path().write_text("{not json")
    loop = WorkLoop(mode=LoopMode.REFRESH)
    calls = []
    _recording_stages(loop, calls)
    loop._run_fenced()
    assert calls == []
    assert any("background_agent writer not verified stopped" in e for e in loop._result.errors)


_FAKE_PROJECT_WRITER = '''
import os, pathlib
pathlib.Path(os.environ["FAKE_PROJECTS"]).write_text("background agent wrote this")
'''


def test_background_agent_cannot_change_the_projects_file(monkeypatch, tmp_path, isolated):
    import pipeline

    projects = isolated / "work-projects.md"
    projects.write_text("before", encoding="utf-8")
    script = tmp_path / "writer.py"
    script.write_text(_FAKE_PROJECT_WRITER, encoding="utf-8")
    monkeypatch.setenv("FAKE_PROJECTS", str(projects))
    monkeypatch.setattr(work_loop, "_BACKGROUND_AGENT_COMMAND", (sys.executable, str(script)))
    monkeypatch.setattr(pipeline, "load_connectors_config", lambda: {"connectors": {
        "ado_workitems": {"enabled": True},
    }})
    loop = _background_agent_loop()
    loop._connector_data["ado"] = []
    calls = []
    _recording_stages(loop, calls)
    loop._stage_fetch = lambda: loop_fetch(loop)
    monkeypatch.setattr(loop, "_run_ado", lambda: None)
    loop._run_fenced()

    assert any("background_agent modified work-projects.md" in e for e in loop._result.errors)
    assert "process" not in calls
    assert "background_agent" in loop._result.degraded_providers


def test_background_agent_is_not_given_ado_or_projects(monkeypatch, isolated):
    from lib.bounded_process import BoundedProcessResult

    seen = {}

    def run(command, **kwargs):
        seen["command"] = list(command)
        return BoundedProcessResult(0, b"", b"", False, False)

    monkeypatch.setattr(work_loop, "run_bounded", run)
    _background_agent_loop()._fetch_via_background_agent()
    command = seen["command"]
    prompt = command[command.index("-p") + 1]
    mcp = [command[i + 1] for i, arg in enumerate(command) if arg == "--mcp"]
    assert not any(value.startswith("ado") for value in mcp)
    assert "ADO" not in prompt
    assert "Do NOT read or write state/work/work-projects.md" in prompt