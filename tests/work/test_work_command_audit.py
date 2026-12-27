"""Synthetic subprocess UAT for the Work command surface."""

from datetime import datetime, timedelta, timezone
import os
from pathlib import Path
import subprocess
import sys
from unittest.mock import patch

import pytest
import yaml


requires_work_member_mutation = pytest.mark.skipif(
    os.name != "nt", reason="Work member replacement and deletion require native Windows",
)


ROOT = Path(__file__).resolve().parents[2]
COMMANDS = {
    "work": ("work_reader", "work", "WORK OS"),
    "work prep": ("work_reader", "prep", "WORK PREP"),
    "work sprint": ("work_reader", "sprint", "SPRINT HEALTH"),
    "work people": ("work_reader", "people", "WORK PEOPLE"),
    "work memo": ("work_reader", "memo", "WORK MEMO"),
    "work review-cycle-prep": ("work_reader", "review-cycle-prep", "WORK REVIEW-PREP"),
    "work remember": ("work_notes", "remember", "Captured"),
    "work health": ("work_reader", "health", "WORK HEALTH"),
    "work:": ("work_reader", "menu", "WORK COMMANDS"),
}

RUNNER = r"""
from pathlib import Path
import sys
from types import SimpleNamespace
import subprocess
entry, state, local, mode = sys.argv[1:5]
args = sys.argv[5:]
sys.path.insert(0, str(Path('scripts').resolve()))
import foundation
foundation._config['CONFIG_DIR'] = Path(local) / 'config'
import work_loop
for name in ('background_agent', 'workiq', 'outlook', 'ado', 'graph', 'kusto', 'm365_mcp', 'knowledge_hub'):
    method = '_check_' + name + '_available'
    setattr(work_loop.WorkLoop, method, lambda self, name=name: (False, '') if name == 'background_agent' else False)
work_loop._TMP_DIR = Path(local) / 'tmp'
work_loop._BRIDGE_DIR = Path(local) / 'bridge'
work_loop._AUDIT_FILE = Path(state) / 'work-audit.md'
work_loop._METRICS_FILE = Path(state) / 'eval' / 'work-metrics.json'
work_loop._BACKGROUND_AGENT_TRACKER_FILE = Path(state) / '.background_agent_tracker.json'
work_loop._SUMMARY_FILE = Path(state) / 'work-summary.md' if mode == 'controlled' else Path(local) / 'empty' / 'work-summary.md'
work_loop._background_agent_poison_path = lambda: Path(local) / 'work-background_agent-unverified.json'
import lib.config_loader
original_config = lib.config_loader.load_config
def config(name, *args, **kwargs):
    if name == 'artha_config':
        return {'harness': {'agentic': {'external_agents': {'enabled': False}}}}
    return original_config(name, *args, **kwargs)
lib.config_loader.load_config = config
if entry == 'work_reader':
    import work_reader
    if args[0] == 'health':
        subprocess.run = lambda *a, **kw: SimpleNamespace(returncode=1, stdout=b'')
    if args[0] == 'work':
        import lib.dq_gate
        lib.dq_gate._GATE_LOG = Path(local) / 'quality_gate.log'
    code = work_reader.main(['--command', *args, '--state-dir', state])
elif entry == 'work_notes':
    import work_notes
    code = work_notes.main(['--remember', args[0], '--state-dir', state])
else:
    if mode == 'refresh':
        work_loop.WorkLoop._check_outlook_available = lambda self: True
        work_loop.WorkLoop._check_ado_available = lambda self: True
        def calendar(self):
            self._connector_data['calendar'] = []
            self._connector_data['email'] = []
        def projects(self):
            self._connector_data['ado'] = []
        work_loop.WorkLoop._run_outlookctl = calendar
        import lib.outlook_probe
        lib.outlook_probe.hung_outlook = lambda: None
        work_loop.WorkLoop._run_ado = projects
        work_loop.WorkLoop._fire_knowledge_hub_async = lambda self: None
        import pipeline
        pipeline.load_connectors_config = lambda: {'connectors': {}}
        import sys
        sys.modules['kb_bootstrap'] = SimpleNamespace(bootstrap_structured=lambda **_: {})
    code = work_loop.main(['--mode', args[0], '--state-dir', state])
raise SystemExit(code)
"""


def _run(entry, state, local, args, mode="controlled"):
    config = local / "config"
    config.mkdir(exist_ok=True)
    (config / "user_profile.yaml").write_text("privacy: {redact_keywords: []}\n", encoding="utf-8")
    env = dict(os.environ, PYTHONIOENCODING="utf-8", ARTHA_LOCAL_DIR=str(local))
    env.pop("CI", None)
    return subprocess.run(
        [sys.executable, "-B", "-c", RUNNER, entry, str(state), str(local), mode, *args],
        cwd=ROOT, env=env, capture_output=True, text=True, encoding="utf-8", timeout=90,
    )


def _report(label, scenario, result):
    freshness = [line for line in result.stdout.splitlines() if "freshness" in line.lower() or "stale" in line.lower()]
    freshness += [line for line in result.stderr.splitlines() if "stale" in line.lower()]
    error = next((line for line in result.stderr.splitlines() if "Error" in line or "Traceback" in line), "")
    print(f"AUDIT {label} | {scenario} | rc={result.returncode} | nonempty={bool(result.stdout.strip())}"
          f" | freshness={' / '.join(freshness)[:240] or 'n/a'} | error={error or 'none'}")


def _state(tmp_path):
    state = tmp_path / "synthetic-work"
    local = tmp_path / "synthetic-local"
    state.mkdir()
    local.mkdir()
    (local / "empty").mkdir()
    return state, local


def _seed(state, stale=False, *, now=None):
    import work_domain_writers
    from work_domain_writers import (
        write_boundary_state, write_calendar_state, write_comms_state, write_projects_state,
    )
    now = datetime.now(timezone.utc) if now is None else now
    start = now.replace(hour=12, minute=0, second=0, microsecond=0)
    event = {"id": "synthetic-event", "summary": "Synthetic review", "start": start.isoformat(),
             "end": (start + timedelta(hours=1)).isoformat(), "status": "confirmed", "organizer": "Alex Example"}
    email = {"id": "synthetic-email", "subject": "Synthetic action", "from": "sam@example.com",
             "received": now.isoformat(), "needs_response": True, "is_read": False}
    item = {"id": "SYN-1", "title": "Synthetic item", "state": "Active", "priority": 2,
            "iteration_path": "Synthetic Sprint", "assigned_to": "Alex Example"}
    class SeedClock(datetime):
        @classmethod
        def now(cls, tz=None):
            return now.astimezone(tz) if tz is not None else now.astimezone().replace(tzinfo=None)

    with patch.object(work_domain_writers, "datetime", SeedClock):
        write_calendar_state([event], {"timezone": "UTC"}, state / "work-calendar.md")
    write_comms_state([email], [], state / "work-comms.md", redact_keywords=[])
    write_projects_state([item], {}, state / "work-projects.md")
    with patch.object(work_domain_writers, "datetime", SeedClock):
        write_boundary_state([event], {"timezone": "UTC"}, state / "work-boundary.md")
    for name, body in {
        "work-summary": "# Work Summary\n\nSynthetic summary\n",
        "work-people": "# People\n\n## Alex Example\n- Role: synthetic reviewer\n",
        "work-notes": "# Notes\n\nSynthetic notes\n",
        "work-performance": "# Performance\n\nSynthetic goals\n",
        "work-career": "# Career\n\nSynthetic evidence\n",
        "work-decisions": "# Decisions\n\nSynthetic decisions\n",
    }.items():
        fm = {"domain": name, "last_updated": now.isoformat(), "generated_by": "work_loop"}
        (state / f"{name}.md").write_text("---\n" + yaml.safe_dump(fm) + "---\n\n" + body, encoding="utf-8")
    if stale:
        old = (now - timedelta(days=2)).isoformat()
        for path in state.glob("work-*.md"):
            text = path.read_text(encoding="utf-8")
            if path.name == "work-boundary.md" or not text.startswith("---"):
                continue
            data, rest = text.split("---", 2)[1:]
            fm = yaml.safe_load(data)
            fm["last_updated"] = old
            path.write_text("---\n" + yaml.safe_dump(fm) + "---" + rest, encoding="utf-8")


def test_calendar_fixture_keeps_one_meeting_today_near_midnight(tmp_path):
    state, _ = _state(tmp_path)
    _seed(state, now=datetime(2030, 1, 2, 23, 55, tzinfo=timezone.utc))
    metadata = yaml.safe_load((state / "work-calendar.md").read_text(encoding="utf-8").split("---", 2)[1])
    assert metadata["meetings_today"] == 1
    assert metadata["hours_today"] == 1.0


@pytest.mark.parametrize("stale", [False, True])
def test_work_reader_state_dir_in_subprocess(tmp_path, stale):
    state, local = _state(tmp_path)
    _seed(state, stale)
    for label, (entry, command, heading) in COMMANDS.items():
        if entry != "work_reader" or command == "menu":
            continue
        args = [command]
        if command == "people":
            args += ["--query", "Alex Example"]
        result = _run(entry, state, local, args)
        assert result.returncode == 0, (label, result.stderr)
        assert heading in result.stdout, (label, result.stdout)
        assert "Traceback" not in result.stderr, (label, result.stderr)
        assert "Data freshness:" in result.stdout, (label, result.stdout)
        assert ("2d ago" if stale else "0m ago") in result.stdout, (label, result.stdout)
        if command == "people":
            assert "synthetic reviewer" in result.stdout
        if command == "work":
            assert "Synthetic" not in result.stdout
            assert ("is stale" in result.stdout) is stale
            assert "Calendar: no meetings loaded" not in result.stdout
        if command == "sprint":
            assert "Active:    1" in result.stdout
            assert ("is stale" in result.stdout) is stale
        if command == "prep":
            assert ("is stale" in result.stdout) is stale
        if command == "memo":
            assert "Memo generation failed" not in result.stdout
        if command == "review-cycle-prep":
            assert "Narrative Engine unavailable" not in result.stdout
        if command in ("people", "memo", "review-cycle-prep"):
            assert ("Data is stale" in result.stdout) is stale, (label, result.stdout)
        if command == "health":
            assert ("STALE" in result.stdout) is stale, (label, result.stdout)
        _report(label, "stale" if stale else "fresh", result)


@pytest.mark.parametrize("stale", [False, True])
def test_work_menu_in_subprocess(tmp_path, stale):
    state, local = _state(tmp_path)
    _seed(state, stale)
    for command in ("menu", ":"):
        result = _run("work_reader", state, local, [command])
        assert result.returncode == 0, result.stderr
        assert "WORK COMMANDS" in result.stdout
        for name in ("prep", "sprint", "people", "memo", "review-cycle-prep", "remember", "health"):
            assert f"work {name}" in result.stdout
        if command == ":":
            _report("work:", "stale" if stale else "fresh", result)


@requires_work_member_mutation
def test_work_loop_known_stale_and_successful_synthetic_refresh(tmp_path):
    state, local = _state(tmp_path)
    _seed(state)
    direct = _run("work_loop", state, local, ["read"], "direct")
    assert direct.returncode == 0
    assert "Work data is stale" not in direct.stderr
    _report("work_loop --mode read (known)", "fresh direct --state-dir", direct)
    controlled = _run("work_loop", state, local, ["read"])
    assert controlled.returncode == 0
    assert "Work data is stale" not in controlled.stderr
    _report("work_loop --mode read (controlled)", "fresh", controlled)
    refreshed = _run("work_loop", state, local, ["refresh"], "refresh")
    assert refreshed.returncode == 0, refreshed.stderr
    for name in ("calendar", "comms", "projects", "summary"):
        assert (state / f"work-{name}.md").exists()
    after = _run("work_loop", state, local, ["read"])
    assert after.returncode == 0
    assert "Work data is stale" not in after.stderr
    _report("work_loop --mode read (controlled)", "after synthetic refresh", after)
    _seed(state, True)
    stale = _run("work_loop", state, local, ["read"])
    assert stale.returncode == 0
    assert "Work data is stale" in stale.stderr
    _report("work_loop --mode read (controlled)", "stale", stale)


def test_remember_in_subprocess(tmp_path):
    state, local = _state(tmp_path)
    _seed(state)
    for stale in (False, True):
        if stale:
            _seed(state, True)
        result = _run("work_notes", state, local, ["synthetic capture"])
        assert result.returncode == 0, result.stderr
        assert "Captured" in result.stdout
        assert "Traceback" not in result.stderr
        assert "synthetic capture" in (state / "work-notes.md").read_text(encoding="utf-8")
        _report("work remember", "stale" if stale else "fresh", result)


@pytest.mark.parametrize("command", ["findings", "weekly-priorities", "program-add", "program-end"])
def test_missing_input_is_reported_without_a_traceback(command, tmp_path, capsys, caplog):
    import work_reader
    assert work_reader.main(["--command", command, "--state-dir", str(tmp_path)]) == 1
    assert capsys.readouterr().err.startswith(f"Error running /work {command}: ")
    assert not [record for record in caplog.records if record.exc_info]


def test_documented_narrative_flag_is_accepted(monkeypatch, tmp_path):
    import work_reader
    seen = []
    monkeypatch.setattr(work_reader, "cmd_promo_case", lambda narrative: seen.append(narrative) or "ok")
    assert work_reader.main(["--command", "promo-case", "--narrative", "--state-dir", str(tmp_path)]) == 0
    assert seen == [True]
