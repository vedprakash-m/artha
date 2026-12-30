"""
tests/unit/test_goals_writer.py — Tests for scripts/goals_writer.py

Coverage:
  - create_goal: adds new goal to empty goals list
  - create_goal: adds new goal to existing goals list
  - create_goal: assigns correct fields
  - create_goal: adds metric sub-block when --metric-current/target provided
  - create_goal: rejects duplicate ID
  - update_goal: updates a scalar field (status)
  - update_goal: updates metric.current
  - update_goal: parks a goal (sets status=parked, parked_since, parked_reason)
  - update_goal: returns False for unknown goal ID
  - write uses atomic write (file is valid YAML after write)
  - Schema preserved: other goals untouched when updating one
"""
from __future__ import annotations

import sys
from pathlib import Path

import pytest
import yaml

_SCRIPTS = Path(__file__).resolve().parent.parent.parent / "scripts"

import goals_writer  # noqa: E402


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _write_goals_file(goals: list[dict], tmp_path: Path) -> Path:
    """Write a minimal goals.md with given goals list, return path."""
    fm = {
        "schema_version": "2.0",
        "domain": "goals",
        "last_updated": "2026-03-28",
        "goals": goals,
    }
    p = tmp_path / "goals.md"
    p.write_text("---\n" + yaml.dump(fm) + "---\n\n# Goals\n")
    return p


def _read_goals(p: Path) -> list[dict]:
    import re
    content = p.read_text()
    fm_m = re.match(r"---\s*\n(.*?)\n---", content, re.DOTALL)
    if not fm_m:
        return []
    fm = yaml.safe_load(fm_m.group(1)) or {}
    return fm.get("goals", [])


def test_learning_create_guidance_after_saved_only(tmp_path, capsys):
    path = _write_goals_file([], tmp_path)
    fields = {"id": "G-102", "title": "Mapping", "type": "outcome", "category": "learning",
              "target_date": "2031-05-05", "owner_saw_date": "2031-05-05"}
    assert goals_writer.create_goal(path, fields) == 0
    out = capsys.readouterr().out
    assert out.index("created") < out.index("If this Goal starts a roadmap stage, save the roadmap now with learning_records.py edit and put G-102 on its stage line.")
    assert goals_writer.create_goal(path, fields) == 0
    assert "If this Goal" not in capsys.readouterr().out


@pytest.mark.parametrize("status,target", [("parked", "paused"), ("dropped", "dropped")])
def test_learning_status_guidance_for_matching_roadmap(tmp_path, capsys, status, target):
    path = _write_goals_file([dict(BASE_GOAL, category="learning")], tmp_path)
    (tmp_path / "learning.md").write_text("## Roadmaps\n### R1 | Garden | active | 1\n- Stage S1: Garden | G-001\n")
    assert goals_writer.update_goal(path, "G-001", {"status": status}) == 0
    out = capsys.readouterr().out
    assert out.index("updated") < out.index(f"Roadmap R1 uses this Goal: set its status to {target} now, unless only the stage was named.")
    assert "Roadmap R1" not in (tmp_path / "learning.md").read_text()


def test_learning_date_guard_create_update_and_hidden_help(tmp_path, monkeypatch, capsys):
    path = _write_goals_file([], tmp_path)
    def cli(*args):
        monkeypatch.setattr(sys, "argv", ["goals_writer.py", "--file", str(path), *args])
        return goals_writer.main()
    create = ("--create", "--id", "G-102", "--title", "Compare", "--type", "outcome",
              "--category", "learning", "--target-date", "2027-01-18")
    message = ("Not saved. Did the owner see the exact date 2027-01-18 in your last answer, or say it themselves? "
               "If yes, repeat with --owner-saw-date 2027-01-18. "
               "If not, do not repeat: show them this exact date and wait for their answer.")
    before = path.read_bytes()
    assert cli(*create) == 2
    assert capsys.readouterr().err.strip() == message and path.read_bytes() == before
    assert cli(*create, "--owner-saw-date", "2027-01-19") == 2
    assert capsys.readouterr().err.strip() == message and path.read_bytes() == before
    assert cli(*create, "--owner-saw-date", "2027-01-18") == 0
    assert _read_goals(path)[0]["target_date"] == "2027-01-18"
    assert cli(*create) == 0
    assert "unchanged" in capsys.readouterr().out
    assert cli(*create, "--owner-saw-date", "2027-01-19") == 2
    assert capsys.readouterr().err.strip() == message
    assert cli("--update", "G-102", "--target-date", "2027-01-18") == 0
    assert cli("--update", "G-102", "--target-date", "2027-02-01") == 2
    assert "exact date 2027-02-01" in capsys.readouterr().err
    assert cli("--update", "G-102", "--target-date", "2027-02-01", "--owner-saw-date", "2027-02-01") == 0
    assert _read_goals(path)[0]["target_date"] == "2027-02-01"
    assert cli("--update", "G-102", "--title", "Renamed") == 0
    monkeypatch.setattr(sys, "argv", ["goals_writer.py", "--help"])
    assert goals_writer.main() == 2
    assert "owner-saw-date" not in capsys.readouterr().out
    monkeypatch.setattr(sys, "argv", ["goals_writer.py", "--update", "--help"])
    assert goals_writer.main() == 0
    assert "owner-saw-date" not in capsys.readouterr().out


def test_learning_date_guard_leaves_other_categories_unchanged(tmp_path, monkeypatch):
    path = _write_goals_file([{"id": "G-1", "title": "Fitness", "category": "fitness", "status": "active"}], tmp_path)
    monkeypatch.setattr(sys, "argv", ["goals_writer.py", "--file", str(path), "--update", "G-1",
                                      "--target-date", "2027-01-18"])
    assert goals_writer.main() == 0
    assert _read_goals(path)[0]["target_date"] == "2027-01-18"


def test_goals_changed_validation_helpers_and_refusals(tmp_path, capsys):
    from datetime import date
    from decimal import Decimal
    assert goals_writer._date(None) is None and goals_writer._date(date(2031, 5, 5)) == date(2031, 5, 5)
    assert goals_writer._same_date("2031-05-05", date(2031, 5, 5))
    assert not goals_writer._same_date("bad", "other")
    assert goals_writer._same_number(Decimal("1.0"), 1) and not goals_writer._same_number("bad", 1)
    assert goals_writer._same_sprint({"id": "S1"}, {"id": "S1"})
    assert goals_writer._same_sprint({"goal_ref": "G-1", "start": "a"}, {"goal_ref": "G-1", "start": "a"})
    assert not goals_writer._same_sprint({"id": "S1"}, {"id": "S2"})
    assert goals_writer._same_creation({"id": "G1", "metric": {"target": 2}}, {"metric_target": 2})
    assert not goals_writer._same_creation({"metric": {"target": 2}}, {"metric_target": 3})
    assert not goals_writer._same_creation({"metric": {"unit": "h"}}, {"metric_unit": "m"})
    assert not goals_writer._same_creation({"competes_with": ["G-1"]}, {"competes_with": "G-2"})
    assert not goals_writer._same_creation({"metric": {"kind": "manual"}}, {"metric_definition": {"kind": "source"}})
    assert goals_writer.check_goals_change("---\ngoals: [\n---", "")[0].startswith("goals:")
    assert goals_writer.check_goals_change("---\ngoals:\n - id: G-1\n   status: active\n---",
                                            "---\ngoals:\n - id: G-1\n---")
    path = _write_goals_file([dict(BASE_GOAL)], tmp_path)
    (tmp_path / "learning.md").write_text("## Roadmaps\n### R1 | Garden | paused | 1\n- Stage S1: Garden | G-001\n")
    assert goals_writer.update_goal(path, "G-001", {"status": "parked"}) == 0
    assert "Roadmap R1" not in capsys.readouterr().out


def test_goals_changed_sprint_and_goal_faults():
    def text(goals=(), sprints=()):
        return "---\n" + yaml.safe_dump({"goals": list(goals), "sprints": list(sprints)}) + "---\n"
    goal = {"id": "G-1", "status": "active", "title": "Goal", "target_date": "2031-05-05"}
    sprint = {"id": "S1", "goal_ref": "G-1", "status": "active", "start": "2031-05-01", "end": "2031-05-06"}
    assert any("ends after" in e for e in goals_writer.check_goals_change(text([goal]), text([goal], [sprint])))
    assert any("active Goal" in e for e in goals_writer.check_goals_change(text(), text([], [sprint])))
    assert any("disappeared" in e for e in goals_writer.check_goals_change(text([goal], [sprint]), text([goal])))
    assert any("invalid status" in e for e in goals_writer.check_goals_change(text([goal]), text([goal], [dict(sprint, status="bad")])))
    assert any("invalid date" in e for e in goals_writer.check_goals_change(text([goal]), text([goal], [dict(sprint, end="bad")])))
    assert any("invalid date" in e for e in goals_writer.check_goals_change(text([goal]), text([dict(goal, created="bad")])))
    assert any("invalid status" in e for e in goals_writer.check_goals_change(text([goal]), text([dict(goal, status="bad")])))
    assert any("identit" in e for e in goals_writer.check_goals_change(text(), text([{"status": "active"}])))
    assert any("source-backed" in e for e in goals_writer.check_goals_change(
        text([dict(goal, metric={"kind": "outcome", "current": 1})]),
        text([dict(goal, metric={"kind": "outcome", "current": 2})]), catchup=True))


def test_goals_changed_cli_and_title_sprint_updates(tmp_path, monkeypatch, capsys):
    path = _write_goals_file([dict(BASE_GOAL, category="learning")], tmp_path)
    monkeypatch.setattr(sys, "argv", ["goals_writer.py", "--file", str(path), "--update", "G-001",
                                      "--title", "New title", "--metric-target", "5", "--close-sprint"])
    assert goals_writer.main() == 0
    assert "updated" in capsys.readouterr().out
    fm = {"schema_version": "2.0", "domain": "goals", "goals": [dict(BASE_GOAL, category="learning")], "sprints": [
        {"id": "S1", "linked_goal": BASE_GOAL["title"], "status": "active"}]}
    path.write_text("---\n" + yaml.safe_dump(fm) + "---\n")
    assert goals_writer.update_goal(path, "G-001", {"title": "New title", "close_sprint": True}) == 0
    assert goals_writer._split_frontmatter(path.read_text())[0]["sprints"][0]["linked_goal"] == "New title"
    assert goals_writer.update_goal(path, "G-001", {"title": ""}) == 2


def test_goals_changed_remaining_lines_real_damage_and_refusals(tmp_path, monkeypatch, capsys):
    from lib import state_writer
    path = _write_goals_file([dict(BASE_GOAL)], tmp_path)
    content = path.read_text()
    def conflict(*a, **k):
        raise state_writer.StateWriteConflict("Catch-up pending")
    monkeypatch.setattr(state_writer, "write", conflict)
    with pytest.raises(ValueError, match="Catch-up pending"):
        goals_writer.write_state_atomic(path, content)
    assert goals_writer._split_frontmatter("---\ngoals: null\nsprints:\n - status: active\n---")[0]["goals"] == []
    assert goals_writer._same_sprint({"goal_ref": "G-1", "label": "a"}, {"goal_ref": "G-1", "label": "b"})
    assert not goals_writer._same_creation({"target_date": "2031-05-05"}, {"target_date": "2031-05-06"})
    (tmp_path / "open_items.md").write_text("- id: bad\n")
    goals_writer._status_guidance(path, "G-001", "dropped")
    assert "could not be read" in capsys.readouterr().out
    def text(goals=(), sprints=()):
        return "---\n" + yaml.safe_dump({"goals": list(goals), "sprints": list(sprints)}) + "---\n"
    goal = {"id": "G-1", "status": "active", "title": "Old", "target_date": "2031-05-05"}
    sprint = {"id": "S1", "linked_goal": "Old", "status": "active", "end": "2031-05-02"}
    assert any("invalid status" in e for e in goals_writer.check_goals_change(text(), text([{"id": "G-1"}])))
    assert goals_writer.check_goals_change(text([goal], [sprint]), text([dict(goal, title="New")], [sprint])) == []
    assert any("invalid date" in e for e in goals_writer.check_goals_change(
        text([goal], [sprint]), text([goal], [dict(sprint, end="bad")])))


def test_goals_changed_update_and_sprint_refusal_lines(tmp_path, monkeypatch, capsys):
    path = _write_goals_file([dict(BASE_GOAL, sprint={"status": "active"})], tmp_path)
    assert goals_writer.update_goal(path, "G-001", {"metric_target": "bad"}) == 2
    assert goals_writer.update_goal(path, "G-001", {"close_sprint": True}) == 0
    path.write_bytes(path.read_bytes().replace(b"\n", b"\r\n"))
    assert goals_writer.update_goal(path, "G-001", {"title": "New"}) == 0
    assert b"\n" not in path.read_bytes().replace(b"\r\n", b"")
    monkeypatch.setattr(goals_writer, "check_goals_change", lambda *a, **k: ["forced fault"])
    assert goals_writer.create_goal(path, {"id": "G-2", "title": "New", "type": "outcome", "category": "fitness"}) == 2
    assert goals_writer.add_sprint(path, {"id": "S1", "goal_ref": "G-001", "target": "1", "start": "2026-03-01", "end": "2026-03-02"}) == 2


BASE_GOAL = {
    "id": "G-001",
    "title": "Sample Fitness Goal",
    "type": "milestone",
    "category": "fitness",
    "status": "active",
    "next_action": "Register for hike",
    "last_progress": "2026-03-15",
    "created": "2026-01-01",
    "target_date": "2026-08-15",
    "leading_indicators": [],
}


# ---------------------------------------------------------------------------
# create_goal tests
# ---------------------------------------------------------------------------

class TestCreateGoal:
    def test_creates_goal_in_empty_list(self, tmp_path):
        p = _write_goals_file([], tmp_path)
        result = goals_writer.create_goal(p, {
            "id": "G-001",
            "title": "New Goal",
            "type": "milestone",
            "category": "fitness",
            "status": "active",
            "created": "2026-03-28",
        })
        assert result == 0
        goals = _read_goals(p)
        assert len(goals) == 1
        assert goals[0]["id"] == "G-001"
        assert goals[0]["title"] == "New Goal"

    def test_creates_goal_alongside_existing(self, tmp_path):
        p = _write_goals_file([dict(BASE_GOAL)], tmp_path)
        result = goals_writer.create_goal(p, {
            "id": "G-002",
            "title": "Lose Weight",
            "type": "outcome",
            "category": "health",
            "status": "active",
            "created": "2026-03-28",
        })
        assert result == 0
        goals = _read_goals(p)
        assert len(goals) == 2
        assert goals[1]["id"] == "G-002"

    def test_creates_goal_with_metric(self, tmp_path):
        p = _write_goals_file([], tmp_path)
        goals_writer.create_goal(p, {
            "id": "G-002",
            "title": "Lose Weight",
            "type": "outcome",
            "category": "health",
            "status": "active",
            "created": "2026-03-28",
            "metric_current": 200.0,
            "metric_target": 180.0,
            "metric_unit": "lb",
            "metric_direction": "down",
        })
        goals = _read_goals(p)
        assert goals[0]["metric"]["current"] == 200.0
        assert goals[0]["metric"]["target"] == 180.0
        assert goals[0]["metric"]["direction"] == "down"

    def test_rejects_duplicate_id(self, tmp_path):
        p = _write_goals_file([dict(BASE_GOAL)], tmp_path)
        result = goals_writer.create_goal(p, {
            "id": "G-001",
            "title": "Duplicate",
            "type": "milestone",
            "category": "other",
            "status": "active",
            "created": "2026-03-28",
        })
        assert result != 0
        goals = _read_goals(p)
        assert len(goals) == 1  # unchanged


# ---------------------------------------------------------------------------
# update_goal tests
# ---------------------------------------------------------------------------

class TestUpdateGoal:
    def test_updates_status(self, tmp_path):
        p = _write_goals_file([dict(BASE_GOAL)], tmp_path)
        result = goals_writer.update_goal(p, "G-001", {"status": "done"})
        assert result == 0
        goals = _read_goals(p)
        assert goals[0]["status"] == "done"

    def test_updates_metric_current(self, tmp_path):
        goal = dict(BASE_GOAL)
        goal["metric"] = {"current": 200.0, "target": 180, "unit": "lb", "direction": "down"}
        p = _write_goals_file([goal], tmp_path)
        result = goals_writer.update_goal(p, "G-001", {"metric_current": 179.5})
        assert result == 0
        goals = _read_goals(p)
        assert goals[0]["metric"]["current"] == 179.5

    def test_parks_goal_with_reason(self, tmp_path):
        p = _write_goals_file([dict(BASE_GOAL)], tmp_path)
        result = goals_writer.update_goal(p, "G-001", {
            "status": "parked",
            "parked_reason": "Schedule conflict",
        })
        assert result == 0
        goals = _read_goals(p)
        assert goals[0]["status"] == "parked"
        assert goals[0]["parked_reason"] == "Schedule conflict"
        assert "parked_since" in goals[0]

    def test_returns_false_for_unknown_id(self, tmp_path):
        p = _write_goals_file([dict(BASE_GOAL)], tmp_path)
        result = goals_writer.update_goal(p, "G-999", {"status": "done"})
        assert result != 0

    def test_other_goals_untouched(self, tmp_path):
        g2 = dict(BASE_GOAL)
        g2["id"] = "G-002"
        g2["title"] = "Other Goal"
        p = _write_goals_file([dict(BASE_GOAL), g2], tmp_path)
        goals_writer.update_goal(p, "G-001", {"status": "done"})
        goals = _read_goals(p)
        other = next(g for g in goals if g["id"] == "G-002")
        assert other["title"] == "Other Goal"
        assert other["status"] == "active"


# ---------------------------------------------------------------------------
# Atomic write test
# ---------------------------------------------------------------------------

class TestAtomicWrite:
    def test_file_valid_yaml_after_write(self, tmp_path):
        import re
        p = _write_goals_file([dict(BASE_GOAL)], tmp_path)
        goals_writer.update_goal(p, "G-001", {"status": "done"})
        content = p.read_text()
        fm_m = re.match(r"---\s*\n(.*?)\n---", content, re.DOTALL)
        assert fm_m is not None, "File must have valid YAML frontmatter after write"
        fm = yaml.safe_load(fm_m.group(1))
        assert isinstance(fm, dict)
        assert isinstance(fm.get("goals"), list)


def _dated_definition():
    return {'kind':'outcome','domain':'goals','predicate':'goal_quantity','subject':'owner','sources':['capture:owner'],
            'target':'150.00','baseline':'100.00','unit':'USD','comparison':'at_least','period_days':30,'freshness_hours':48}


def test_source_metric_definition_uses_canonical_writer_and_preserves_body(tmp_path):
    p=_write_goals_file([],tmp_path)
    original_body=goals_writer._split_frontmatter(p.read_text())[1]
    definition=_dated_definition()
    assert goals_writer.create_goal(p,{'id':'G1','title':'Save','type':'outcome','category':'finance',
        'owner':'owner','metric_definition':definition})==0
    goal=_read_goals(p)[0]
    assert goal['owner']=='owner' and goal['metric']==definition
    assert goals_writer._split_frontmatter(p.read_text())[1]==original_body
    assert goals_writer.update_goal(p,'G1',{'metric_definition':dict(definition,target='150.00')})==0
    assert _read_goals(p)[0]['metric']['target']=='150.00'
    assert goals_writer._split_frontmatter(p.read_text())[1]==original_body


@pytest.mark.parametrize('change',[{'owner':''},{'metric_definition':{'kind':'outcome','target':True}},
    {'metric_definition':{'kind':'outcome','unit':'USD','surprise':True}}])
def test_invalid_source_metric_definition_never_changes_authored_goal(tmp_path,change):
    p=_write_goals_file([dict(BASE_GOAL,owner='owner')],tmp_path)
    before=p.read_bytes()
    fields={'metric_definition':_dated_definition(),**change}
    assert goals_writer.update_goal(p,'G-001',fields)==2
    assert p.read_bytes()==before


def test_goal_title_with_frontmatter_characters_is_valid_data(tmp_path):
    p=_write_goals_file([],tmp_path)
    assert goals_writer.create_goal(p,{'id':'G1','title':'A plan: --- keep the body','type':'outcome','category':'learning',
                                      'target_date':'2031-05-30','owner_saw_date':'2031-05-30'})==0
    assert _read_goals(p)[0]['title']=='A plan: --- keep the body'


def test_malformed_frontmatter_cannot_be_overwritten_as_an_empty_goal_list(tmp_path):
    p=tmp_path/'goals.md';p.write_text('---\ngoals: [unterminated\n---\n# Keep this body\n')
    original=p.read_bytes()
    assert goals_writer.create_goal(p,{'id':'G1','title':'New','type':'outcome','category':'learning'})==2
    assert p.read_bytes()==original

@pytest.fixture(autouse=True)
def private_writer_locks(tmp_path, monkeypatch):
    monkeypatch.setenv('ARTHA_LOCAL_DIR', str(tmp_path / 'local'))


@pytest.mark.parametrize('change', [
    {'kind': 'other'}, {'domain': ''}, {'subject': ''}, {'sources': []}, {'sources': ['']},
])
def test_full_source_definition_is_validated_before_publication(tmp_path, change):
    p = _write_goals_file([], tmp_path)
    original = p.read_bytes()
    definition = dict(_dated_definition(), **change)
    assert goals_writer.create_goal(p, {'id': 'G1', 'title': 'Save', 'type': 'outcome', 'category': 'finance',
                                       'owner': 'owner', 'metric_definition': definition}) == 2
    assert p.read_bytes() == original


def test_source_metric_requires_owner_and_cannot_accept_manual_current(tmp_path):
    p = _write_goals_file([], tmp_path)
    fields = {'id': 'G1', 'title': 'Save', 'type': 'outcome', 'category': 'finance',
              'metric_definition': _dated_definition()}
    assert goals_writer.create_goal(p, fields) == 2
    assert goals_writer.create_goal(p, dict(fields, owner='owner')) == 0
    original = p.read_bytes()
    assert goals_writer.update_goal(p, 'G1', {'metric_current': '125'}) == 2
    assert p.read_bytes() == original


def test_cli_saves_source_definition_and_refuses_unknown_flags(tmp_path):
    import json
    import subprocess
    p = _write_goals_file([], tmp_path)
    argv = [sys.executable, str(_SCRIPTS / 'goals_writer.py'), '--file', str(p), '--create', '--id', 'G1',
            '--title', 'Save', '--type', 'outcome', '--category', 'finance', '--owner', 'owner',
            '--metric-definition', json.dumps(_dated_definition())]
    result = subprocess.run(argv, capture_output=True, text=True)
    assert result.returncode == 0, result.stderr
    assert _read_goals(p)[0]['metric'] == _dated_definition()
    assert _read_goals(p)[0]['owner'] == 'owner'
    original = p.read_bytes()
    result = subprocess.run([sys.executable, str(_SCRIPTS / 'goals_writer.py'), '--file', str(p), '--update',
                             'G1', '--next-action', 'Read', '--typo', 'ignored'], capture_output=True)
    assert result.returncode == 2 and p.read_bytes() == original


def test_write_flushes_before_replace_and_refuses_intervening_edit(tmp_path, monkeypatch):
    p = _write_goals_file([dict(BASE_GOAL)], tmp_path)
    original = goals_writer._read_text(p)
    calls = []
    sync = goals_writer.os.fsync
    monkeypatch.setattr(goals_writer.os, 'fsync', lambda fd: (calls.append('sync'), sync(fd))[-1])
    goals_writer.write_state_atomic(p, original, expected_content=original)
    assert len(calls) >= 1
    p.write_text(original + '\nmanual edit\n')
    with pytest.raises(ValueError, match='changed'):
        goals_writer.write_state_atomic(p, original, expected_content=original)
    assert p.read_text().endswith('manual edit\n')


def test_independent_writer_refuses_live_lock_then_retry_preserves_both_changes(tmp_path):
    import subprocess
    p = _write_goals_file([dict(BASE_GOAL)], tmp_path)
    child = r'''
import sys
from pathlib import Path
sys.path.insert(0,sys.argv[1])
import goals_writer as g
write=g.write_state_atomic
def paused(*a,**kw):
 print('ready',flush=True)
 sys.stdin.readline()
 return write(*a,**kw)
g.write_state_atomic=paused
raise SystemExit(g.update_goal(Path(sys.argv[2]),'G-001',{'next_action':'first change'}))
'''
    proc = subprocess.Popen([sys.executable, '-c', child, str(_SCRIPTS), str(p)], stdin=subprocess.PIPE,
                            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    try:
        assert proc.stdout.readline().strip() == 'ready'
        assert goals_writer.update_goal(p, 'G-001', {'review_date': '2026-11-01'}) == 2
        out, err = proc.communicate('\n', timeout=10)
        assert proc.returncode == 0, (out, err)
    finally:
        if proc.poll() is None:
            proc.kill(); proc.communicate()
    assert goals_writer.update_goal(p, 'G-001', {'review_date': '2026-11-01'}) == 0
    saved = _read_goals(p)[0]
    assert saved['next_action'] == 'first change' and saved['review_date'] == '2026-11-01'


# ── authored competes_with and per-Sprint tolerance ──────────────────────────────────────────────────────────────────

def _two_goals(tmp_path):
    return _write_goals_file([BASE_GOAL, {**BASE_GOAL, "id": "G-002", "title": "Rest more"}], tmp_path)


def test_given_two_goals_when_competes_with_is_set_then_it_is_stored_as_an_authored_list(tmp_path):
    p = _two_goals(tmp_path)
    assert goals_writer.update_goal(p, "G-001", {"competes_with": "G-002"}) == 0
    assert _read_goals(p)[0]["competes_with"] == ["G-002"]
    assert goals_writer.update_goal(p, "G-001", {"competes_with": ""}) == 0
    assert "competes_with" not in _read_goals(p)[0]


@pytest.mark.parametrize("value", ["G-001", "G-404", "G-002,G-002", "G-002,,", 7])
def test_given_a_bad_competes_with_when_updated_then_nothing_changes(tmp_path, value):
    p = _two_goals(tmp_path)
    before = p.read_bytes()
    assert goals_writer.update_goal(p, "G-001", {"competes_with": value}) == 2
    assert p.read_bytes() == before


def test_given_a_new_goal_when_created_with_competes_with_then_it_must_name_an_existing_goal(tmp_path):
    p = _write_goals_file([BASE_GOAL], tmp_path)
    base = {"id": "G-009", "title": "New", "type": "milestone", "category": "x"}
    assert goals_writer.create_goal(p, {**base, "competes_with": "G-404"}) == 2
    assert goals_writer.create_goal(p, {**base, "competes_with": "G-001"}) == 0
    assert _read_goals(p)[1]["competes_with"] == ["G-001"]


def _sprint(**extra):
    return {"id": "s1", "goal_ref": "G-001", "start": "2026-06-01", "end": "2026-06-30", "target": "x", **extra}


def test_given_a_sprint_tolerance_when_added_then_it_is_kept_as_authored_text(tmp_path):
    p = _two_goals(tmp_path)
    assert goals_writer.add_sprint(p, _sprint(tolerance="0.10")) == 0
    assert yaml.safe_load(p.read_text().split("---")[1])["sprints"][0]["tolerance"] == "0.10"


@pytest.mark.parametrize("value", ["abc", "-0.1", "1.5", "nan", "inf"])
def test_given_a_bad_sprint_tolerance_when_added_then_the_file_is_unchanged(tmp_path, value):
    p = _two_goals(tmp_path)
    before = p.read_bytes()
    assert goals_writer.add_sprint(p, _sprint(tolerance=value)) == 2
    assert p.read_bytes() == before


def test_given_no_tolerance_when_a_sprint_is_added_then_none_is_invented(tmp_path):
    p = _two_goals(tmp_path)
    assert goals_writer.add_sprint(p, _sprint()) == 0
    assert "tolerance" not in yaml.safe_load(p.read_text().split("---")[1])["sprints"][0]


def test_given_the_command_line_when_competes_with_and_tolerance_are_passed_then_they_are_saved(tmp_path):
    import subprocess
    p = _two_goals(tmp_path)
    run = lambda *a: subprocess.run([sys.executable, str(_SCRIPTS / "goals_writer.py"), "--file", str(p), *a],  # noqa: E731
                                    capture_output=True, text=True)
    assert run("--update", "G-001", "--competes-with", "G-002").returncode == 0
    assert run("--create", "--id", "G-003", "--title", "T", "--type", "milestone", "--category", "c",
               "--competes-with", "G-001,G-002").returncode == 0
    assert run("--add-sprint", "--id", "s1", "--goal-ref", "G-001", "--start", "2026-06-01", "--end", "2026-06-30",
               "--target", "x", "--tolerance", "0.2").returncode == 0
    data = yaml.safe_load(p.read_text().split("---")[1])
    assert data["goals"][0]["competes_with"] == ["G-002"] and data["goals"][2]["competes_with"] == ["G-001", "G-002"]
    assert data["sprints"][0]["tolerance"] == "0.2"


def _learning_goals(goal=None, sprints=None):
    return "---\n" + yaml.safe_dump({"schema_version": "2.0", "domain": "goals", "last_updated": "2026-03-28",
                                     "goals": [goal or dict(BASE_GOAL)], "sprints": sprints or []},
                                   sort_keys=False) + "---\n# Goals\n"


def test_goal_check_refuses_disappearance_and_only_new_faults():
    old = _learning_goals({**BASE_GOAL, "status": "bad", "review_date": "not-a-date"})
    assert goals_writer.check_goals_change(old, old.replace("Sample Fitness Goal", "Changed")) == []
    assert any("Goal" in reason for reason in goals_writer.check_goals_change(old, old.replace("- id: G-001", "- id: G-002")))
    valid = _learning_goals()
    assert any("status" in reason for reason in goals_writer.check_goals_change(valid, valid.replace("active", "bad")))
    assert any("date" in reason for reason in goals_writer.check_goals_change(valid, valid.replace("2026-08-15", "2026-99-15")))


def test_learning_goal_requires_target_date_but_other_modes_keep_working(tmp_path):
    p = _write_goals_file([], tmp_path)
    fields = {"id": "G-101", "title": "Finish", "type": "milestone", "category": "learning"}
    assert goals_writer.create_goal(p, fields) == 2
    assert _read_goals(p) == []
    assert goals_writer.create_goal(p, {**fields, "target_date": "2031-05-30", "owner_saw_date": "2031-05-30"}) == 0
    assert goals_writer.create_goal(p, {**fields, "id": "G-102", "category": "fitness"}) == 0


def test_source_backed_numbers_are_checked_only_for_catchup():
    goal = {**BASE_GOAL, "metric": _dated_definition()}
    old = _learning_goals(goal)
    new = _learning_goals({**goal, "metric": {**goal["metric"], "target": "151.00"}})
    assert goals_writer.check_goals_change(old, new) == []
    assert any("source" in reason for reason in goals_writer.check_goals_change(old, new, catchup=True))
    assert goals_writer.check_goals_change(old, _learning_goals({**goal, "metric": {**goal["metric"], "target": 150}}),
                                           catchup=True) == []


def test_update_title_target_current_progress_and_source_refusal(tmp_path):
    goal = {**BASE_GOAL, "metric": {"current": 12, "target": 15}}
    p = tmp_path / "goals.md"
    p.write_text(_learning_goals(goal))
    assert goals_writer.update_goal(p, "G-001", {"title": "Smaller", "metric_target": "2"}) == 0
    assert _read_goals(p)[0]["title"] == "Smaller" and _read_goals(p)[0]["metric"]["target"] == 2
    assert goals_writer.update_goal(p, "G-001", {"metric_current": "13"}) == 0
    assert str(_read_goals(p)[0]["last_progress"]) == str(goals_writer.date.today())
    assert goals_writer.update_goal(p, "G-001", {"metric_current": "13", "last_progress": "2026-04-01"}) == 0
    assert str(_read_goals(p)[0]["last_progress"]) == "2026-04-01"
    assert goals_writer.update_goal(p, "G-001", {"metric_current": "13"}) == 0
    assert str(_read_goals(p)[0]["last_progress"]) == "2026-04-01"
    assert goals_writer.update_goal(p, "G-001", {"metric_current": "14", "last_progress": "2026-03-01"}) == 0
    assert str(_read_goals(p)[0]["last_progress"]) == "2026-03-01"
    p.write_text(_learning_goals({**BASE_GOAL, "metric": _dated_definition()}))
    before = p.read_bytes()
    assert goals_writer.update_goal(p, "G-001", {"title": "Smaller", "metric_target": "2"}) == 2
    assert p.read_bytes() == before


def test_goal_sprint_date_and_close_are_atomic(tmp_path):
    sprint = _sprint(status="active")
    p = tmp_path / "goals.md"
    p.write_text(_learning_goals(sprints=[sprint, {**sprint, "id": "s2"}]))
    original = p.read_bytes()
    assert goals_writer.update_goal(p, "G-001", {"target_date": "2026-06-15"}) == 2
    assert p.read_bytes() == original
    assert goals_writer.update_goal(p, "G-001", {"target_date": "2026-06-15", "close_sprint": True}) == 0
    sprints = yaml.safe_load(p.read_text().split("---")[1])["sprints"]
    assert [s["status"] for s in sprints] == ["complete", "complete"]


def test_goal_sprint_close_keeps_other_goals_and_existing_fault(tmp_path):
    sprint = _sprint(status="active")
    p = tmp_path / "goals.md"
    text = _learning_goals(sprints=[sprint])
    text = text.replace("sprints:", "- id: G-002\n  status: broken\nsprints:")
    p.write_text(text)
    assert goals_writer.update_goal(p, "G-001", {"status": "dropped"}) == 2
    assert goals_writer.update_goal(p, "G-001", {"status": "dropped", "close_sprint": True}) == 0
    assert _read_goals(p)[1]["status"] == "broken"


def test_update_cli_accepts_title_target_and_close_sprint(tmp_path):
    import subprocess
    p = tmp_path / "goals.md"
    p.write_text(_learning_goals(sprints=[_sprint(status="active")]))
    args = [sys.executable, str(_SCRIPTS / "goals_writer.py"), "--file", str(p), "--update", "G-001",
            "--title", "Small", "--metric-target", "2", "--target-date", "2026-06-15", "--close-sprint"]
    assert subprocess.run(args, capture_output=True).returncode == 0
    data = yaml.safe_load(p.read_text().split("---")[1])
    assert data["goals"][0]["title"] == "Small" and data["goals"][0]["metric"]["target"] == 2
    assert data["sprints"][0]["status"] == "complete"


def test_goal_check_refuses_active_sprint_removal_and_missing_status_but_reads_legacy(tmp_path):
    old = _learning_goals(sprints=[_sprint(status="active")])
    assert any("Sprint" in reason for reason in goals_writer.check_goals_change(old, _learning_goals()))
    assert any("status" in reason for reason in goals_writer.check_goals_change(old, old.replace("  status: active\n", "", 1)))
    legacy = old.replace("- id: s1\n  goal_ref:", "- goal_ref:")
    assert goals_writer.check_goals_change(legacy, legacy.replace("Sample Fitness Goal", "Changed")) == []
    assert any("Sprint" in reason for reason in goals_writer.check_goals_change(legacy, _learning_goals()))
    empty = old.split("sprints:")[0] + "sprints:\n---\n# Goals\n"
    assert goals_writer.check_goals_change(empty, empty.replace("Sample Fitness Goal", "Changed")) == []
    p = tmp_path / "goals.md"
    p.write_text(legacy)
    assert goals_writer.update_goal(p, "G-001", {"title": "Changed"}) == 0


def test_goal_check_requires_valid_learning_target_for_new_goal_only():
    old = "---\nschema_version: '2.0'\ndomain: goals\nlast_updated: '2026-03-28'\ngoals: []\nsprints: []\n---\n"
    for value in ("", "invalid", "2031-02-30"):
        goal = {"id": "G-002", "title": "New", "status": "active", "category": "learning", "target_date": value}
        proposed = _learning_goals(goal)
        assert _TARGET_REASON in goals_writer.check_goals_change(old, proposed, catchup=True)
    goal = {"id": "G-002", "title": "New", "status": "active", "category": "learning", "target_date": "2031-05-30"}
    assert goals_writer.check_goals_change(old, _learning_goals(goal)) == []


def test_done_goal_keeps_finish_date_when_metric_changes_and_status_does_not_set_it(tmp_path):
    p = tmp_path / "goals.md"
    p.write_text(_learning_goals({**BASE_GOAL, "status": "done", "metric": {"current": 12}}))
    assert goals_writer.update_goal(p, "G-001", {"metric_current": "13"}) == 0
    assert str(_read_goals(p)[0]["last_progress"]) == "2026-03-15"
    p.write_text(_learning_goals({**BASE_GOAL, "last_progress": None}))
    assert goals_writer.update_goal(p, "G-001", {"status": "done"}) == 0
    assert _read_goals(p)[0]["last_progress"] is None


def test_sprint_old_title_is_resolved_before_goal_rename(tmp_path):
    p = tmp_path / "goals.md"
    sprint = {"id": "s1", "linked_goal": BASE_GOAL["title"], "sprint_start": "2026-06-01",
              "sprint_end": "2026-06-30", "status": "active"}
    p.write_text(_learning_goals(sprints=[sprint]))
    assert goals_writer.update_goal(p, "G-001", {"title": "Renamed", "close_sprint": True}) == 0
    data = yaml.safe_load(p.read_text().split("---")[1])
    assert data["sprints"][0]["status"] == "complete"
    assert data["sprints"][0]["linked_goal"] == "Renamed"


def test_goals_writer_open_catchup_names_brief_not_stale_file(tmp_path, monkeypatch, capsys):
    import handoff

    p = tmp_path / "goals.md"
    p.write_text(_learning_goals())
    root = tmp_path / "install"
    (root / "state").mkdir(parents=True)
    (root / "state" / ".handoff.json").write_text('{"schema_version":1,"sealed_at":"2026-12-29T00:00:00Z",'
                                                  '"files":{},"owner_confirmed_sync":false,'
                                                  '"pending_run":"synthetic","host":"host"}')
    monkeypatch.setattr(handoff, "_PROJECT_ROOT", root)
    assert goals_writer.update_goal(p, "G-001", {"title": "Changed"}) == 2
    output = capsys.readouterr().err
    assert "A Catch-up is still marked open" in output and "Goal file changed" not in output


def test_g18_goals_busy_lock_refuses_and_post_save_guidance_stays_saved(tmp_path, monkeypatch, capsys):
    from catchup_core.session_lock import SessionBusy

    path = tmp_path / "goals.md"
    path.write_text(_learning_goals({**BASE_GOAL, "category": "learning"}))
    def busy(*args, **kwargs):
        raise SessionBusy("another Catch-up owns this ledger")
    with monkeypatch.context() as patch:
        patch.setattr("catchup_core.session_lock.session_lock", busy)
        assert goals_writer.update_goal(path, "G-001", {"title": "Changed"}) == 2
    assert "nothing was written" in capsys.readouterr().err
    def broken(*args):
        raise ValueError("guidance unavailable")
    monkeypatch.setattr(goals_writer, "_title_guidance", broken)
    assert goals_writer.update_goal(path, "G-001", {"title": "Changed"}) == 0
    assert "guidance unavailable" in capsys.readouterr().out
    assert "Changed" in path.read_text()


def test_g18_goals_writer_distinguishes_refusal_and_unconfirmed_write(tmp_path, monkeypatch, capsys):
    from lib import state_writer

    path = tmp_path / "goals.md"
    path.write_text(_learning_goals())
    def result(*args, **kwargs):
        return state_writer.WriteResult(path, False, middleware_log=["synthetic refusal"], uncertain=False)
    monkeypatch.setattr(state_writer, "write", result)
    assert goals_writer.update_goal(path, "G-001", {"title": "Changed"}) == 2
    assert "synthetic refusal" in capsys.readouterr().err
    monkeypatch.setattr(state_writer, "write", lambda *args, **kwargs:
                        state_writer.WriteResult(path, False, middleware_log=["synthetic uncertainty"], uncertain=True))
    assert goals_writer.update_goal(path, "G-001", {"title": "Changed"}) == 3
    assert "uncertain" in capsys.readouterr().err


def test_g17_goals_sync_and_unreadable_handoff_keep_real_reasons(tmp_path, monkeypatch, capsys):
    from lib import state_writer
    import handoff

    path = tmp_path / "goals.md"
    path.write_text(_learning_goals())
    def conflict(*args, **kwargs):
        raise state_writer.StateWriteConflict("sync conflict: synthetic")
    monkeypatch.setattr(state_writer, "write", conflict)
    assert goals_writer.update_goal(path, "G-001", {"title": "Changed"}) == 2
    assert "Goal file changed" in capsys.readouterr().err
    def unreadable():
        raise ValueError("handoff record unreadable")
    monkeypatch.setattr(handoff, "active_pending", unreadable)
    assert goals_writer.update_goal(path, "G-001", {"title": "Changed"}) == 2
    assert "handoff record unreadable" in capsys.readouterr().err


def test_g18_goals_create_guidance_failure_keeps_confirmed_save(tmp_path, monkeypatch, capsys):
    path = _write_goals_file([], tmp_path)
    fields = {"id": "G-102", "title": "Mapping", "type": "outcome", "category": "learning",
              "target_date": "2031-05-05", "owner_saw_date": "2031-05-05"}
    def broken(*args):
        raise ValueError("guidance unavailable")
    monkeypatch.setattr(goals_writer, "_title_guidance", broken)
    assert goals_writer.create_goal(path, fields) == 0
    assert "guidance unavailable" in capsys.readouterr().out
    assert "G-102" in path.read_text()


def test_yes_twice_same_create_gives_one_goal(tmp_path):
    p = _write_goals_file([], tmp_path)
    fields = {"id": "G-101", "title": "Finish", "type": "milestone", "category": "learning",
              "target_date": "2031-05-30", "owner_saw_date": "2031-05-30"}
    assert goals_writer.create_goal(p, fields) == 0
    before = p.read_bytes()
    assert goals_writer.create_goal(p, {k: v for k, v in fields.items() if k != "owner_saw_date"}) == 0
    assert p.read_bytes() == before and len(_read_goals(p)) == 1


def test_bare_goals_and_sprints_are_empty_lists_when_read_and_created(tmp_path):
    old = "---\nschema_version: '2.0'\ndomain: goals\nlast_updated: '2026-03-28'\ngoals:\nsprints:\n---\n"
    assert goals_writer._split_frontmatter(old)[0]["goals"] == []
    assert goals_writer._split_frontmatter(old)[0]["sprints"] == []
    assert goals_writer.check_goals_change(old, old) == []
    p = tmp_path / "goals.md"
    p.write_text(old)
    fields = {"id": "G-101", "title": "Finish", "type": "milestone", "category": "learning",
              "target_date": "2031-05-30", "owner_saw_date": "2031-05-30"}
    assert goals_writer.create_goal(p, fields) == 0
    assert _read_goals(p)[0]["id"] == "G-101"


def test_active_sprint_losing_status_is_still_active_when_goal_drops(tmp_path):
    old = _learning_goals(sprints=[_sprint(status="active")])
    proposed = old.replace("  status: active\n", "  status: dropped\n", 1)
    proposed = proposed.rsplit("  status: active\n", 1)[0] + proposed.rsplit("  status: active\n", 1)[1]
    assert any("active Sprint" in reason for reason in goals_writer.check_goals_change(old, proposed))
    p = tmp_path / "goals.md"
    p.write_text(old)
    assert goals_writer.update_goal(p, "G-001", {"status": "dropped"}) == 2


_TARGET_REASON = "a learning Goal needs a target date the owner has seen; do not choose one yourself: propose it and wait"


def test_learning_target_refusal_has_identical_writer_and_shared_guidance(tmp_path, capsys):
    p = _write_goals_file([], tmp_path)
    fields = {"id": "G-102", "title": "Finish", "type": "milestone", "category": "learning"}
    assert goals_writer.create_goal(p, fields) == 2
    assert capsys.readouterr().err.strip() == f"error: {_TARGET_REASON}"
    old = p.read_text()
    proposed = old.replace("goals: []", "goals:\n- id: G-102\n  status: active\n  category: learning")
    assert goals_writer.check_goals_change(old, proposed) == [_TARGET_REASON]
    assert goals_writer.check_goals_change(old, proposed, catchup=True) == [_TARGET_REASON]


def _open_items(tmp_path):
    path = tmp_path / "open_items.md"
    path.write_text(
        "# Open Items\n\n"
        "- id: OI-101\n  description: Prepare G-001\n  status: open\n"
        "- id: OI-102\n  description: G-001 from mail\n  status: open\n  source_ref: gmail:synthetic\n"
        "- id: OI-103\n  description: G-0010 is a different Goal\n  status: open\n"
        "- id: OI-104\n  description: XG-001 is not this Goal\n  status: open\n"
        "- id: OI-105\n  description: G-001 already closed\n  status: closed\n"
        "- id: OI-106\n  description: G-001 already done\n  status: done\n"
        "- id: OI-107\n  description: G-001 expired\n  status: expired\n"
        "- id: OI-108\n  description: G-001 not proceeding\n  status: not_proceeding\n"
        "- id: OI-109\n  description: G-001 cancelled\n  status: cancelled\n"
        "- id: OI-110\n  description: G-001 empty source\n  status: open\n  source_ref:\n"
        "- id: OI-111\n  description: unrelated\n  status: open\n"
        "- id: OI-112\n  description: G-001 blank status\n  status:\n  source_ref: gmail:another\n"
    )
    return path


@pytest.mark.parametrize(("status", "own"), [
    ("dropped", 'status: closed, closed_date: {today}, closed_notes: "Dropped"'),
    ("done", "status: done if it asked for the same thing"),
    ("parked", None),
])
def test_saved_status_guides_only_its_open_items_without_writing_them(tmp_path, capsys, status, own):
    p = _write_goals_file([dict(BASE_GOAL)], tmp_path)
    items = _open_items(tmp_path)
    before = items.read_bytes()
    assert goals_writer.update_goal(p, "G-001", {"status": status}) == 0
    output = capsys.readouterr().out.splitlines()
    assert output[0] == f"updated G-001: ['status']"
    if own:
        own = own.format(today=goals_writer.date.today())
        assert output[1:] == [
            f"Open Item OI-101 is this Goal's own step: set {own}",
            "Open Item OI-102 came from a Connector: leave it open and name it",
            f"Open Item OI-110 is this Goal's own step: set {own}",
            "Open Item OI-112 came from a Connector: leave it open and name it",
        ]
    else:
        assert output[1:] == []
    assert items.read_bytes() == before


@pytest.mark.parametrize("status", ["dropped", "done", "parked"])
@pytest.mark.parametrize("kind", ["missing", "invalid"])
def test_saved_status_reports_unreadable_open_items_without_failing(tmp_path, capsys, status, kind):
    p = _write_goals_file([dict(BASE_GOAL)], tmp_path)
    items = tmp_path / "open_items.md"
    if kind == "invalid":
        items.write_bytes(b"\xff")
    assert goals_writer.update_goal(p, "G-001", {"status": status}) == 0
    assert capsys.readouterr().out.splitlines() == [
        f"updated G-001: ['status']", "Open Items could not be read: check them yourself",
    ]


def test_learning_create_and_title_guidance_uses_real_id_after_success(tmp_path, capsys):
    p = _write_goals_file([], tmp_path)
    fields = {"id": "G-102", "title": "Finish", "type": "milestone", "category": "learning",
              "target_date": "2031-05-30", "owner_saw_date": "2031-05-30"}
    assert goals_writer.create_goal(p, fields) == 0
    output = capsys.readouterr().out.splitlines()
    assert output[0] == "created 'G-102': 'Finish'"
    assert output[1] == ("This title and any Open Item reach the home view: no employer, role, interview or job search. "
                         "An Open Item for this Goal needs G-102 in its description. Save it with your file editing tool, not with Python, then read it back.")
    assert goals_writer.create_goal(p, fields) == 0
    assert capsys.readouterr().out.splitlines() == ["unchanged 'G-102': goal already exists"]
    assert goals_writer.update_goal(p, "G-102", {"title": "Smaller"}) == 0
    assert capsys.readouterr().out.splitlines() == [
        "updated G-102: ['title']", output[1],
    ]
    assert goals_writer.update_goal(p, "G-102", {"next_action": "Read"}) == 0
    assert capsys.readouterr().out.splitlines() == ["updated G-102: ['next_action']"]


def test_nonlearning_and_failed_saves_print_no_title_guidance(tmp_path, capsys):
    p = _write_goals_file([dict(BASE_GOAL)], tmp_path)
    assert goals_writer.update_goal(p, "G-001", {"title": "Changed"}) == 0
    assert capsys.readouterr().out.splitlines() == ["updated G-001: ['title']"]
    assert goals_writer.update_goal(p, "G-999", {"title": "Missing"}) != 0
    assert "reach the home view" not in capsys.readouterr().out
