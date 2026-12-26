"""T14: skills run in bounded processes and never overwrite a failed cache."""

import json
import os
import sys
import time
from pathlib import Path

import pytest
import yaml

import skill_runner


def _fixture(tmp_path, monkeypatch):
    config = tmp_path / "skills.yaml"
    config.write_text(yaml.safe_dump({"skills": {
        "noaa_weather": {"enabled": True, "surface": "personal", "priority": "P1"},
    }}), encoding="utf-8")
    monkeypatch.setattr(skill_runner, "SKILLS_CONFIG", config)
    monkeypatch.setenv("ARTHA_NO_REEXEC", "1")
    monkeypatch.setenv("PYTHONPATH", str(tmp_path) + os.pathsep + os.environ.get("PYTHONPATH", ""))
    (tmp_path / "sitecustomize.py").write_text(
        """
import importlib.abc
import importlib.util
import os
import subprocess
import sys
import time
from pathlib import Path

class SyntheticSkill(importlib.abc.MetaPathFinder, importlib.abc.Loader):
    def find_spec(self, fullname, path=None, target=None):
        if fullname in {"scripts.skills.noaa_weather", "scripts.skills.subscription_monitor"}:
            return importlib.util.spec_from_loader(fullname, self)
    def create_module(self, spec):
        return None
    def exec_module(self, module):
        class Skill:
            compare_fields = ["value"]
            def execute(self):
                root = Path(os.environ["SYNTHETIC_SKILL_ROOT"])
                name = module.__name__.rsplit(".", 1)[-1]
                (root / (name + ".pid")).write_text(str(os.getpid()))
                if name == "noaa_weather":
                    (root / "skill.pid").write_text(str(os.getpid()))
                if os.environ.get("SYNTHETIC_SKILL_HANG"):
                    child = subprocess.Popen([sys.executable, "-c",
                        "import os,time; from pathlib import Path; "
                        "Path(os.environ['SYNTHETIC_SKILL_ROOT'], 'child.pid').write_text(str(os.getpid())); "
                        "time.sleep(60)"])
                    (root / "child-launched").write_text(str(child.pid))
                    time.sleep(60)
                if os.environ.get("SYNTHETIC_SKILL_OVERLAP"):
                    other = "subscription_monitor" if name == "noaa_weather" else "noaa_weather"
                    deadline = time.monotonic() + 5
                    while not (root / (other + ".pid")).exists() and time.monotonic() < deadline:
                        time.sleep(0.02)
                    if not (root / (other + ".pid")).exists():
                        raise RuntimeError("skills did not overlap")
                if os.environ.get("SYNTHETIC_SKILL_PRINT"):
                    print("synthetic skill stdout")
                return {"status": "ok", "data": {"value": 7}}
        module.get_skill = lambda _: Skill()

sys.meta_path.insert(0, SyntheticSkill())
""",
        encoding="utf-8",
    )
    monkeypatch.setenv("SYNTHETIC_SKILL_ROOT", str(tmp_path))


def _alive(pid):
    if os.name == "nt":
        import ctypes
        kernel = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel.OpenProcess.argtypes = [ctypes.c_uint, ctypes.c_int, ctypes.c_uint]
        kernel.OpenProcess.restype = ctypes.c_void_p
        kernel.CloseHandle.argtypes = [ctypes.c_void_p]
        kernel.CloseHandle.restype = ctypes.c_int
        handle = kernel.OpenProcess(0x1000, False, pid)
        if not handle:
            return False
        try:
            kernel.GetExitCodeProcess.argtypes = [ctypes.c_void_p, ctypes.POINTER(ctypes.c_ulong)]
            code = ctypes.c_ulong()
            return kernel.GetExitCodeProcess(handle, ctypes.byref(code)) and code.value == 259
        finally:
            kernel.CloseHandle(handle)
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    try:
        return not Path(f"/proc/{pid}/stat").read_text().split()[2] == "Z" if Path("/proc").exists() else True
    except FileNotFoundError:
        return False


def _stopped(pid, within=5):
    """A killed process can stay visible for a moment; an unstopped one here sleeps for 60 seconds."""
    deadline = time.monotonic() + within
    while _alive(pid):
        if time.monotonic() > deadline:
            return False
        time.sleep(0.02)
    return True


def test_t14_skill_is_one_real_process_and_preserves_metadata(tmp_path, monkeypatch):
    _fixture(tmp_path, monkeypatch)
    monkeypatch.setenv("SYNTHETIC_SKILL_PRINT", "1")
    result = skill_runner.run_skill("noaa_weather", tmp_path)
    assert result == {"status": "ok", "data": {"value": 7}}
    assert result.compare_fields == ["value"]
    pid = int((tmp_path / "skill.pid").read_text())
    assert pid != os.getpid()
    assert _stopped(pid)


def test_t14_timeout_stops_skill_and_child(tmp_path, monkeypatch):
    _fixture(tmp_path, monkeypatch)
    monkeypatch.setattr(skill_runner, "_SKILL_TIMEOUT", 3)
    monkeypatch.setenv("SYNTHETIC_SKILL_HANG", "1")
    start = time.monotonic()
    result = skill_runner.run_skill("noaa_weather", tmp_path)
    elapsed = time.monotonic() - start
    assert result["status"] == "failed"
    assert "timed out" in result["error"]
    assert elapsed < 8
    parent = int((tmp_path / "skill.pid").read_text())
    child = int((tmp_path / "child.pid").read_text())
    assert parent != child != os.getpid()
    assert _stopped(parent)
    assert _stopped(child)


def test_t14_sweep_uses_distinct_concurrent_processes(tmp_path, monkeypatch):
    _fixture(tmp_path, monkeypatch)
    config = tmp_path / "skills.yaml"
    config.write_text(yaml.safe_dump({"skills": {
        name: {"enabled": True, "surface": "personal", "priority": "P1"}
        for name in ("noaa_weather", "subscription_monitor")
    }}), encoding="utf-8")
    monkeypatch.setenv("SYNTHETIC_SKILL_OVERLAP", "1")
    monkeypatch.setattr(skill_runner, "_TRACE_AVAILABLE", False)
    monkeypatch.setattr(skill_runner, "load_cache", lambda: {})
    monkeypatch.setattr(skill_runner, "_write_occasion_tracker_output", lambda _: None)
    monkeypatch.setattr(skill_runner, "write_radar_content_cards", lambda: None)
    monkeypatch.setattr(skill_runner, "_write_skills_metrics", lambda *_: None)
    written = []
    monkeypatch.setattr(skill_runner, "_atomic_write_json", lambda _, cache: written.append(cache))
    monkeypatch.setattr(sys, "argv", ["skill_runner.py"])
    with pytest.raises(SystemExit) as exc:
        skill_runner.main()
    assert exc.value.code == 0
    assert set(written[0]) == {"noaa_weather", "subscription_monitor"}
    pids = [int((tmp_path / (name + ".pid")).read_text()) for name in written[0]]
    assert len(set([os.getpid(), *pids])) == 3
    assert not any(_alive(pid) for pid in pids)


def test_t14_failed_cache_write_keeps_old_bytes(tmp_path, monkeypatch):
    import lib.skill_health

    cache = tmp_path / "personal_skills_cache.json"
    old = b'{"old": {"current": {"status": "ok"}}}\n'
    cache.write_bytes(old)
    monkeypatch.setattr(skill_runner, "CACHE_FILE", cache)
    monkeypatch.setattr(skill_runner, "load_config", lambda: {"skills": {
        "noaa_weather": {"enabled": True, "surface": "personal", "priority": "P1"},
    }})
    monkeypatch.setattr(skill_runner, "_TRACE_AVAILABLE", False)
    monkeypatch.setattr(skill_runner, "run_skill", lambda *_: {
        "status": "ok", "data": {"value": 7},
    })
    monkeypatch.setattr(skill_runner, "_write_occasion_tracker_output", lambda _: None)
    monkeypatch.setattr(skill_runner, "write_radar_content_cards", lambda: None)
    monkeypatch.setattr(skill_runner, "_write_skills_metrics", lambda *_: None)
    monkeypatch.setattr(sys, "argv", ["skill_runner.py", "--skill", "noaa_weather", "--force"])
    original_replace = lib.skill_health.os.replace

    def refused(source, target):
        assert Path(target) == cache
        assert json.loads(Path(source).read_text())["noaa_weather"]["current"]["status"] == "ok"
        raise OSError("synthetic replace failure")

    monkeypatch.setattr(lib.skill_health.os, "replace", refused)
    try:
        with pytest.raises(SystemExit) as exc:
            skill_runner.main()
    finally:
        monkeypatch.setattr(lib.skill_health.os, "replace", original_replace)
    assert exc.value.code == 1
    assert cache.read_bytes() == old
