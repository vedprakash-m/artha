"""Nightly and CI workflow contracts for available runners and real test files."""
import re
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[2]


def _workflow(name):
    return yaml.safe_load((ROOT / ".github" / "workflows" / name).read_text(encoding="utf-8"))


def test_macos_jobs_use_intel_and_pinned_age():
    ci = _workflow("ci.yml")["jobs"]["tests"]
    nightly = _workflow("nightly.yml")["jobs"]["macos-cross-version"]
    assert ci["runs-on"] == "${{ matrix.os }}"
    assert ci["timeout-minutes"] == 60
    assert ci["strategy"]["matrix"]["include"] == [
        {"os": "macos-26-intel", "python-version": "3.12", "shard": 1, "splits": 1}]
    assert nightly["runs-on"] == "macos-26-intel"
    assert nightly["timeout-minutes"] == 60
    assert nightly["strategy"]["matrix"]["python-version"] == ["3.11", "3.14"]
    for job in (ci, nightly):
        step = next(step for step in job["steps"] if step.get("name", "").startswith("Install age (macOS") or
                    step.get("name") == "Install age")
        assert "age-v1.4.0-darwin-amd64.tar.gz" in step["run"] and "shasum -a 256 -c" in step["run"]


def test_nightly_windows_duration_and_mutation_paths_are_current():
    jobs = _workflow("nightly.yml")["jobs"]
    assert jobs["windows-full-unit"]["timeout-minutes"] == 70
    assert "Refresh Windows .test_durations" in "\n".join(
        step.get("name", "") for step in jobs["windows-full-unit"]["steps"])
    duration = jobs["duration-ceiling"]
    assert duration["timeout-minutes"] == 20
    assert "900s CI budget" in duration["steps"][-1]["name"]
    assert 'test "$elapsed" -le 900' in duration["steps"][-1]["run"]
    mutation = jobs["mutmut-regression"]["steps"][-1]["run"]
    paths = re.findall(r"tests/[A-Za-z0-9_/-]+\.py", mutation)
    assert len(paths) == 4
    assert all((ROOT / path).is_file() for path in paths)
