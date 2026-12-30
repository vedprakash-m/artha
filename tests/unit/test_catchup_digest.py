"""The digest is short, names every source and never hides what it leaves out."""
import json
from datetime import date
from pathlib import Path

import pytest
import yaml

from lib import catchup_digest


TODAY = date(2031, 6, 10)


def _evidence(tmp_path, records):
    path = tmp_path / "evidence.jsonl"
    path.write_text("".join(json.dumps(record) + "\n" for record in records) + "broken\n", encoding="utf-8")
    return path


def test_digest_lists_all_mail_and_counts_the_rest(tmp_path):
    (tmp_path / "state").mkdir()
    (tmp_path / "state" / "open_items.md").write_text(
        "## Active\n\n- id: OI-007\n  source_domain: home\n  description: Check the fixture\n  priority: P1\n  status: open\n"
        "  deadline: 2027-01-02\n- id: OI-041\n  source_domain: home\n  description: Old one\n  priority: P2\n"
        "  status: done\n", encoding="utf-8")
    mails = [{"source": "outlook_email_personal", "subject": f"Mail {n}", "from": "a@example.invalid",
              "date_iso": f"2026-12-{n + 1:02d}", "body": f"start {n} " + "word " * 400} for n in range(20)]
    news = [{"source": "rss_feed", "subject": f"News {n}"} for n in range(60)]
    home = [{"source": "homeassistant", "entity_id": "sensor.temp", "state": "20"},
            {"source": "homeassistant", "entity_id": "binary_sensor.example_a", "state": "on"}]
    text = catchup_digest.build(_evidence(tmp_path, mails + news + home), tmp_path)
    assert all(f"| Mail {n}\n" in text and f"start {n} " in text for n in range(20))
    assert "- L1 | 2026-12-01 | a@example.invalid | Mail 0" in text and "[cut]" in text
    assert "rss_feed: 60 records, 35 not listed here" in text
    assert "homeassistant: 2 records, 1 not listed here" in text and "binary_sensor.example_a: on" in text
    assert "OI-007 | P1 | due 2027-01-02 | home | Check the fixture" in text and "Old one" not in text
    assert "Next free number: OI-042" in text and "unreadable: 1 records" in text
    assert len(text) < 20_000


def test_digest_without_open_items_or_records(tmp_path):
    path = tmp_path / "evidence.jsonl"
    path.write_text("", encoding="utf-8")
    assert "- none" in catchup_digest.build(path, tmp_path)


def test_many_mails_get_shorter_entries_never_fewer(tmp_path):
    mails = [{"source": "gmail", "subject": f"Mail {n}", "from": "a@example.invalid", "body": "word " * 400}
             for n in range(600)]
    text = catchup_digest.build(_evidence(tmp_path, mails), tmp_path)
    assert all(f"| Mail {n}\n" in text for n in range(600)) and len(text) < 150_000


def _goals(tmp_path, *goals):
    state = tmp_path / "state"
    state.mkdir(exist_ok=True)
    path = state / "goals.md"
    path.write_text("---\n" + yaml.safe_dump({"goals": list(goals)}) + "---\n# Goals\n", encoding="utf-8")
    return path


def _goal(goal_id="G-101", **fields):
    return {"id": goal_id, "title": f"Goal {goal_id}", "status": "active", **fields}


def _briefing(tmp_path, day, text):
    folder = tmp_path / "briefings"
    folder.mkdir(exist_ok=True)
    path = folder / f"{day}.md"
    path.write_text(text, encoding="utf-8")
    return path


def _decisions(tmp_path, today=TODAY):
    evidence = tmp_path / "evidence.jsonl"
    if not evidence.exists():
        evidence.write_text("", encoding="utf-8")
    state = tmp_path / "state"
    state.mkdir(exist_ok=True)
    learning = state / "learning.md"
    if not learning.exists():
        learning.write_text("# Learning\n\n## Roadmaps\n", encoding="utf-8")
    return catchup_digest.build(evidence, tmp_path, local_date=today).split("## Decisions due\n", 1)[1].split("\n## ", 1)[0]


def _briefing_goals(tmp_path, today=TODAY):
    evidence = tmp_path / "evidence.jsonl"
    if not evidence.exists():
        evidence.write_text("", encoding="utf-8")
    text = catchup_digest.build(evidence, tmp_path, local_date=today)
    assert text.index("## Decisions due") < text.index("## Goals in this Briefing")
    return text.split("## Goals in this Briefing\n", 1)[1].split("\n## ", 1)[0]


_BRIEFING_GOAL_RULE = "Any Goal may be named when this run saved a result, a new number or another new fact about it. This covers every part of the Briefing."


def test_goal_due_boundaries_dates_and_source_metrics(tmp_path):
    _goals(tmp_path, _goal(last_progress="2031-05-12", target_date="2031-07-01"),
           _goal("G-102", last_progress="2031-05-11", target_date="2031-07-01"),
           _goal("G-103", target_date="2031-06-10", last_progress="2031-06-01"),
           _goal("G-104", target_date="2031-06-09", last_progress="2031-06-01"),
           _goal("G-105", target_date="2031-06-09", last_progress="2031-06-09"),
           _goal("G-106", target_date="2031-06-09", last_progress="2031-06-10"),
           _goal("G-107", target_date="2031-06-09", last_progress="2031-06-10",
                 metric={"kind": "outcome"}),
           _goal("G-108", last_progress="2031-01-01", metric={"kind": "habit"}),
           _goal("G-109", target_date="2031-06-09", metric={"kind": "habit"}),
           _goal("G-110", status="parked", created="2031-01-01"),
           _goal("G-111", status="done", created="2031-01-01"),
           _goal("G-112", status="dropped", created="2031-01-01"))
    text = _decisions(tmp_path)
    assert all(f"G-{i} " in text for i in (102, 104, 107, 109))
    assert all(f"G-{i} " not in text for i in (101, 103, 105, 106, 108, 110, 111, 112))
    assert "Decide G-102: Goal G-102 | target 2031-07-01 | last progress 2031-05-11 | due 2031-06-10" in text
    assert "Decide G-109: Goal G-109 | target 2031-06-09 | last progress none | due 2031-06-10" in text
    assert text.index("G-102") < text.index("G-104") < text.index("G-107") < text.index("G-109")
    assert "G-105 " not in _decisions(tmp_path, date(2031, 7, 8))
    assert "G-105 " in _decisions(tmp_path, date(2031, 7, 9))
    assert "G-106 " not in _decisions(tmp_path, date(2031, 7, 9))
    assert "G-106 " in _decisions(tmp_path, date(2031, 7, 10))


def test_goal_result_restarts_thirty_days_and_agreed_wait_caps_each_base(tmp_path):
    _goals(tmp_path, _goal(created="2031-01-01", last_progress="2031-05-11"),
           _goal("G-2", created="2031-04-01", next_action_date="2031-08-01"),
           _goal("G-3", target_date="2031-06-09", last_progress="2031-06-08",
                 review_date="2031-08-08"),
           _goal("G-4", target_date="2031-06-09", last_progress="2031-06-08",
                 next_action_date="2031-07-10", review_date="2031-08-10"),
           _goal("G-5", last_progress="2031-05-12", next_action_date="2031-06-10"),
           _goal("G-6", created="2031-04-01", next_action_date="2031-06-01",
                 review_date="2031-06-09"))
    assert "G-101 " in _decisions(tmp_path)
    assert "G-5 " not in _decisions(tmp_path)
    assert "G-5 " in _decisions(tmp_path, date(2031, 6, 11))
    assert "G-2 " not in _decisions(tmp_path, date(2031, 6, 29))
    assert "G-2 " in _decisions(tmp_path, date(2031, 6, 30))
    assert "G-3 " not in _decisions(tmp_path, date(2031, 8, 7))
    assert "G-3 " in _decisions(tmp_path, date(2031, 8, 8))
    assert "G-4 " not in _decisions(tmp_path, date(2031, 8, 8))
    assert "G-4 " in _decisions(tmp_path, date(2031, 8, 9))
    assert "G-6 " in _decisions(tmp_path)


def test_archived_questions_match_start_only_and_suppress_until_thirty_days(tmp_path):
    _goals(tmp_path, _goal(last_progress="2031-05-11"),
           _goal("G-102", last_progress="2031-05-11"),
           _goal("G-103", last_progress="2031-05-11"),
           _goal("G-104", last_progress="2031-05-11"),
           _goal("G-105", last_progress="2031-05-11"),
           _goal("G-106", last_progress="2031-05-11"))
    _briefing(tmp_path, "2031-06-10", "- **`Decide G-101:`** old question\n"
              "A quote says Decide G-102: no\n> Decide G-103: quote\n"
              "✅ Decide G-104: asked\nDecide G-1052: no\nDecide R1: roadmap\n"
              "Decide G-106: asked")
    _briefing(tmp_path, "2031-06-11", "Decide G-102: future\n")
    _briefing(tmp_path, "2031-06-10 (conflict)", "Decide G-103: conflict\n")
    assert _decisions(tmp_path) == "- none\n"
    text = _decisions(tmp_path, date(2031, 6, 12))
    assert "G-102 " not in text and "G-103 " in text and "G-105 " in text
    assert "G-101 " not in text and "G-104 " not in text and "G-106 " not in text
    assert "G-101 " not in _decisions(tmp_path, date(2031, 12, 1))


def test_new_target_is_eligible_thirty_days_after_question_and_same_day_is_quiet(tmp_path):
    _goals(tmp_path, _goal(target_date="2031-06-10", last_progress="2031-06-01"),
           _goal("G-102", target_date="2031-06-10", last_progress="2031-06-01"))
    _briefing(tmp_path, "2031-06-05", "Decide G-101: earlier\n")
    assert "G-101 " not in _decisions(tmp_path, date(2031, 6, 11))
    _briefing(tmp_path, "2031-06-11", "Decide G-101: first\n")
    assert _decisions(tmp_path, date(2031, 6, 11)) == "- none\n"
    text = _decisions(tmp_path, date(2031, 6, 12))
    assert "G-101 " not in text and "G-102 " in text
    _goals(tmp_path, _goal(target_date="2031-06-13", last_progress="2031-06-01"),
           _goal("G-102", target_date="2031-06-10", last_progress="2031-06-01"))
    assert "G-101 " not in _decisions(tmp_path, date(2031, 6, 14))
    _briefing(tmp_path, "2031-06-12", "Decide G-101: latest\n")
    assert "G-101 " not in _decisions(tmp_path, date(2031, 7, 11))
    assert "G-101 " in _decisions(tmp_path, date(2031, 7, 12))


def test_bad_dates_files_and_no_mail_never_stop_digest(tmp_path, monkeypatch):
    _goals(tmp_path, _goal(target_date="", last_progress=None, created="bad"),
           _goal("G-102", target_date="not a date", last_progress="", created=date(2031, 5, 10)),
           _goal("G-103", target_date=date(2031, 6, 9), last_progress="garbage"),
           _goal("G-104", target_date="2031-06-09", last_progress="2031-06-01"))
    broken = _briefing(tmp_path, "2031-06-09", "")
    broken.write_bytes(b"\xff")
    assert "G-102 " in _decisions(tmp_path) and "G-103 " in _decisions(tmp_path) and "G-104 " in _decisions(tmp_path)
    path = tmp_path / "state" / "goals.md"
    for bad in ("---\ngoals: [\n---\n", "---\ngoals: nope\n---\n"):
        path.write_text(bad, encoding="utf-8")
        assert "Goals: unavailable" in _decisions(tmp_path)
    monkeypatch.setattr(catchup_digest, "_goal_rows", lambda root: 1 / 0)
    evidence = tmp_path / "evidence.jsonl"
    evidence.write_text('{"source":"gmail","subject":"still listed"}\n', encoding="utf-8")
    text = catchup_digest.build(evidence, tmp_path, local_date=TODAY)
    assert "Goals: unavailable" in text and "still listed" in text


def test_unquoted_impossible_yaml_date_is_missing_only_for_its_goal(tmp_path):
    path = _goals(tmp_path)
    path.write_text("""---
goals:
- id: G-101
  status: active
  title: Impossible target
  target_date: 2031-02-30
  last_progress: 2031-05-11
- id: G-102
  status: active
  title: Goal G-102
  target_date: 2031-06-09
  last_progress: 2031-02-30
- id: G-103
  status: active
  title: Goal G-103
  target_date: 2031-06-09
  last_progress: 2031-06-01
---
""", encoding="utf-8")
    text = _decisions(tmp_path)
    assert "Decide G-101: Impossible target | target none | last progress 2031-05-11 | due 2031-06-10" in text
    assert "Decide G-102: Goal G-102 | target 2031-06-09 | last progress none | due 2031-06-10" in text
    assert "Decide G-103: Goal G-103 | target 2031-06-09 | last progress 2031-06-01 | due 2031-06-10" in text
    assert "unavailable" not in text


def test_question_prefix_accepts_keycap_emoji_and_numbered_bullets(tmp_path):
    _goals(tmp_path, _goal(last_progress="2031-05-11"),
           _goal("G-102", last_progress="2031-05-11"),
           _goal("G-103", last_progress="2031-05-11"))
    _briefing(tmp_path, "2031-06-09", "1\ufe0f\u20e3 Decide G-101: keycap\n"
              "2. Decide G-102: numbered\n- 3. **Decide G-103:** nested numbered\n")
    assert _decisions(tmp_path) == "- none\n"
    _briefing(tmp_path, "2031-06-09", "1\ufe0f\u20e3Decide G-101: keycap without space\n"
              "2.Decide G-102: numbered without space\n3) Decide G-103: numbered\n")
    assert _decisions(tmp_path) == "- none\n"


def test_overflowing_goal_dates_leave_other_goals_listed(tmp_path):
    _goals(tmp_path, _goal(target_date="9999-12-31"),
           _goal("G-102", last_progress="9999-12-31"),
           _goal("G-103", target_date="2031-06-09"),
           _goal("G-104", last_progress="2031-05-11"))
    text = _decisions(tmp_path)
    assert "G-101 " not in text and "G-102 " not in text
    assert "G-103 " in text and "G-104 " in text and "unavailable" not in text


def test_representable_goal_near_max_date_does_not_overflow_its_cap(tmp_path):
    _goals(tmp_path, _goal(target_date="9999-12-31"),
           _goal("G-102", last_progress="9999-12-31"),
           _goal("G-103", target_date="9999-11-01"),
           _goal("G-104", target_date="9999-10-31", last_progress="9999-10-31",
                 next_action_date="9999-12-31"))
    text = _decisions(tmp_path, date(9999, 11, 2))
    assert "G-101 " not in text and "G-102 " not in text and "G-104 " not in text
    assert "Decide G-103: Goal G-103 | target 9999-11-01 | last progress none | due 9999-11-02" in text
    text = _decisions(tmp_path, date.max)
    assert "Decide G-104: Goal G-104 | target 9999-10-31 | last progress 9999-10-31 | due 9999-12-31" in text
    assert "unavailable" not in text


def test_decisions_reads_each_archive_once_and_lists_learning_hint_only_when_listed(tmp_path, monkeypatch):
    _goals(tmp_path, _goal(category="learning", last_progress="2031-05-11"),
           _goal("G-2", last_progress="2031-05-11"))
    original = Path.read_text
    reads = []

    def read(path, *args, **kwargs):
        if path.parent.name == "briefings":
            reads.append(path.name)
        return original(path, *args, **kwargs)

    monkeypatch.setattr(Path, "read_text", read)
    _briefing(tmp_path, "2031-06-09", "no decisions\n")
    text = _decisions(tmp_path)
    assert text.index("G-2 ") < text.index("G-101 ")
    assert text.count("Read `prompts/learning.md` before using this") == 1
    assert reads == ["2031-06-09.md"]
    _briefing(tmp_path, "2031-06-09", "Decide G-101: old\n")
    assert "Read `prompts/learning.md` before using this" not in _decisions(tmp_path)


def test_archive_recognizes_roadmap_question_without_implementing_roadmaps(tmp_path):
    _goals(tmp_path, _goal(last_progress="2031-05-11"))
    _briefing(tmp_path, "2031-06-10", "1. **Decide R12:** a later roadmap\n")
    assert _decisions(tmp_path) == "- none\n"


def test_decisions_local_date_is_passed_by_start_digest(tmp_path, monkeypatch):
    from lib import catchup
    _goals(tmp_path, _goal(target_date="2031-06-09"))
    evidence = tmp_path / "evidence.jsonl"
    evidence.write_text("", encoding="utf-8")
    directory = tmp_path / "run"
    directory.mkdir()
    path = catchup._write_digest(directory, evidence, tmp_path, local_date="2031-06-10")
    assert "G-101 " in Path(path).read_text(encoding="utf-8")
    text = Path(catchup._write_digest(directory, evidence, tmp_path, local_date="2031-06-09")).read_text(encoding="utf-8")
    decisions = text.split("## Decisions due\n", 1)[1].split("\n## ", 1)[0]
    assert "G-101 " not in decisions and "May be named: G-101 (target 2031-06-09)" in text


def test_learning_config_thresholds_and_routing_phrases():
    root = Path(__file__).resolve().parents[2]
    profile = yaml.safe_load((root / "config" / "user_profile.example.yaml").read_text(encoding="utf-8"))
    domains = yaml.safe_load((root / "config" / "domain_registry.yaml").read_text(encoding="utf-8"))["domains"]
    registry = yaml.safe_load((root / "config" / "state_registry.yaml").read_text(encoding="utf-8"))["state_files"]
    assert profile["alert_thresholds"]["goal_no_progress_days"] == 30
    assert {"course completion", "certificate of completion", "course enrollment"} <= set(domains["learning"]["routing_keywords"])
    assert all(len(phrase.split()) >= 2 for phrase in domains["learning"]["routing_keywords"])
    assert next(row for row in registry if row["path"] == "state/learning.md")["max_staleness_hours"] == 2160


def test_briefing_goals_names_dates_in_numeric_order_and_leaves_other_active_goals(tmp_path):
    today = date(2031, 1, 10)
    _goals(tmp_path, _goal("G-107", target_date="2030-12-28"),
           _goal("G-105", target_date="2031-01-23"),
           _goal("G-104", next_action_date="2031-01-02"),
           _goal("G-103"), _goal("G-102", target_date="2031-02-10"),
           _goal("G-2", target_date="2031-01-11"), _goal("G-10", next_action_date="2031-01-09"),
           _goal("G-106", target_date="2031-02-09"), _goal("G-108", target_date="2031-01-18"),
           _goal("G-109", status="parked", target_date="2031-01-10"),
           _goal("G-110", status="done", target_date="2031-01-10"))
    _briefing(tmp_path, "2030-12-27", "No decision questions\n")
    text = _briefing_goals(tmp_path, today)
    assert text == (
        "May be named: G-2 (target 2031-01-11); G-10 (next action 2031-01-09); "
        "G-104 (next action passed 2031-01-02, not named since); G-107 (target passed 2030-12-28, not named since)\n"
        "Date within 30 days: G-105 (target 2031-01-23); G-106 (target 2031-02-09); G-108 (target 2031-01-18). If someone else set it (an agency, exam board or court), show it as an Alert. If not, do not name it.\n"
        "Do not name, except in the Decide line or the weekly Goal Review: G-102, G-103\n"
        f"{_BRIEFING_GOAL_RULE}\n"
    )


def test_briefing_goals_seven_day_boundaries_and_archive_absence(tmp_path):
    today = date(2031, 1, 10)
    _goals(tmp_path, _goal("G-1", target_date="2031-01-03"),
           _goal("G-2", next_action_date="2031-01-17"),
           _goal("G-3", target_date="2031-01-02"),
           _goal("G-4", target_date="2031-01-18"),
           _goal("G-5", target_date="2031-01-10"),
           _goal("G-6", next_action_date="2031-01-02"))
    _briefing(tmp_path, "2031-01-09", "No question\n")
    text = _briefing_goals(tmp_path, today)
    assert "May be named: G-1 (target 2031-01-03); G-2 (next action 2031-01-17); G-5 (target 2031-01-10)" in text
    assert "Date within 30 days: G-4 (target 2031-01-18). If someone else set it (an agency, exam board or court), show it as an Alert. If not, do not name it." in text
    assert "Do not name, except in the Decide line or the weekly Goal Review: G-3, G-6" in text
    assert "not named since" not in text


def test_briefing_goals_no_archive_only_checks_seven_days_for_past_dates(tmp_path):
    today = date(2031, 1, 10)
    _goals(tmp_path, _goal("G-1", target_date="2030-12-28"),
           _goal("G-2", next_action_date="2031-01-03"),
           _goal("G-3", target_date="2031-01-23"))
    text = _briefing_goals(tmp_path, today)
    assert "May be named: G-2 (next action 2031-01-03)" in text
    assert "Date within 30 days: G-3 (target 2031-01-23). If someone else set it (an agency, exam board or court), show it as an Alert. If not, do not name it." in text
    assert "Do not name, except in the Decide line or the weekly Goal Review: G-1" in text
    assert "not named since" not in text


def test_briefing_goals_archive_dates_are_strict_and_unreadable_or_future_are_ignored(tmp_path):
    today = date(2031, 1, 10)
    _goals(tmp_path, _goal("G-1", target_date="2031-01-02"),
           _goal("G-2", next_action_date="2031-01-03"),
           _goal("G-3", target_date="2031-01-10"))
    _briefing(tmp_path, "2031-01-02", "No decisions\n")
    _briefing(tmp_path, "2031-01-09", "").write_bytes(b"\xff")
    _briefing(tmp_path, "2031-01-11", "Future\n")
    _briefing(tmp_path, "2031-01-09 (conflict)", "Conflict\n")
    text = _briefing_goals(tmp_path, today)
    assert "May be named: G-2 (next action 2031-01-03); G-3 (target 2031-01-10)" in text
    assert "Do not name, except in the Decide line or the weekly Goal Review: G-1" in text


def test_briefing_goals_empty_unavailable_and_independent_failures(tmp_path, monkeypatch):
    _goals(tmp_path)
    assert _briefing_goals(tmp_path) == f"none\n{_BRIEFING_GOAL_RULE}\n"
    _goals(tmp_path, _goal(target_date="2031-06-10"))
    assert _briefing_goals(tmp_path) == f"May be named: G-101 (target 2031-06-10)\n{_BRIEFING_GOAL_RULE}\n"
    path = tmp_path / "state" / "goals.md"
    path.write_text("---\ngoals: [\n---\n", encoding="utf-8")
    assert _briefing_goals(tmp_path) == f"unavailable\n{_BRIEFING_GOAL_RULE}\n"
    path.unlink()
    assert _briefing_goals(tmp_path) == f"unavailable\n{_BRIEFING_GOAL_RULE}\n"
    _goals(tmp_path, _goal(last_progress="2031-05-11"))
    monkeypatch.setattr(catchup_digest, "_briefing_goals", lambda *_args: 1 / 0)
    evidence = tmp_path / "evidence.jsonl"
    evidence.write_text('{"source":"gmail","subject":"still listed"}\n', encoding="utf-8")
    text = catchup_digest.build(evidence, tmp_path, local_date=TODAY)
    assert "Decide G-101: Goal G-101" in text and "still listed" in text
    assert "## Goals in this Briefing\nunavailable\n" in text


def test_goal_briefing_prose_points_to_digest_and_section_82():
    root = Path(__file__).resolve().parents[2]
    reason = (root / "config/workflow/reason.md").read_text(encoding="utf-8")
    formats = (root / "config/briefing-formats.md").read_text(encoding="utf-8")
    goals = (root / "prompts/goals.md").read_text(encoding="utf-8")
    required = "Follow `## Goals in this Briefing` in the digest; it has already applied the dates."
    step = next(line for line in reason.splitlines() if line.startswith("3. "))
    assert step.startswith(f"3. {required}") and "§8.2" in step
    assert "within 7 days" not in step and "within 30 days" not in step
    pulse = goals.split("## Briefing Format (Goal Pulse)", 1)[1].split("## Bar Scale", 1)[0]
    rule = next(line for line in pulse.splitlines() if line.startswith(required))
    assert "§8.2" in rule and "within 7 days" not in rule and "within 30 days" not in rule
    line = next(line for line in formats.splitlines() if "**Goal Briefing rule" in line)
    assert required in line and "within 7 days" in line and "within 30 days" in line


_DECISION_RULE = "Ask exactly one question today, about: Copy its first words exactly."
_WEEKLY_DECISION_RULE = "If today's Briefing is the weekly one: one Decide line for each of these, in the Goal Review, no Goal Heartbeat. In any other format: only the first. Copy its first words exactly."
_LATER_DECISION_RULE = "Leave these for another day. Use the next one only if this run changed or learned something new about the one above:"
_LEARNING_HINT = "Read `prompts/learning.md` before using this"
_DUE_RULE = ("Say that this is due, and its review or target date, only in the Decide line. "
             "Not in ONE THING, the Learning paragraph, a Domain summary or anywhere else. "
             "ONE THING is something other than this decision.")


def test_decisions_put_question_instruction_first_only_when_candidates_exist(tmp_path):
    _goals(tmp_path, _goal(last_progress="2031-05-11"))
    assert _decisions(tmp_path).splitlines() == [
        _DECISION_RULE, "- Decide G-101: Goal G-101 | target none | last progress 2031-05-11 | due 2031-06-10",
        _DUE_RULE,
    ]
    _briefing(tmp_path, "2031-06-10", "Decide G-101: already asked\n")
    assert _decisions(tmp_path) == "- none\n"
    _goals(tmp_path)
    assert _decisions(tmp_path) == "- none\n"


def test_decisions_nonweekly_places_only_first_before_later_candidates(tmp_path):
    _goals(tmp_path, _goal("G-10", last_progress="2031-05-11"),
           _goal("G-2", last_progress="2031-05-11"),
           _goal("G-101", last_progress="2031-05-11"))
    assert _decisions(tmp_path).splitlines() == [
        _DECISION_RULE,
        "- Decide G-2: Goal G-2 | target none | last progress 2031-05-11 | due 2031-06-10",
        _DUE_RULE,
        _LATER_DECISION_RULE,
        "- Decide G-10: Goal G-10 | target none | last progress 2031-05-11 | due 2031-06-10",
        "- Decide G-101: Goal G-101 | target none | last progress 2031-05-11 | due 2031-06-10",
    ]


def test_decisions_monday_without_todays_archive_shows_weekly_conditional(tmp_path):
    monday = date(2031, 6, 9)
    _goals(tmp_path, _goal("G-10", last_progress="2031-05-10"),
           _goal("G-2", last_progress="2031-05-10"))
    _briefing(tmp_path, "2031-06-08", "No question\n")
    assert _decisions(tmp_path, monday).splitlines() == [
        _WEEKLY_DECISION_RULE,
        "- Decide G-2: Goal G-2 | target none | last progress 2031-05-10 | due 2031-06-09",
        _DUE_RULE,
        "- Decide G-10: Goal G-10 | target none | last progress 2031-05-10 | due 2031-06-09",
        _DUE_RULE,
    ]


def test_decisions_monday_with_todays_archive_is_nonweekly_unless_already_asked(tmp_path):
    monday = date(2031, 6, 9)
    _goals(tmp_path, _goal("G-10", last_progress="2031-05-10"),
           _goal("G-2", last_progress="2031-05-10"))
    _briefing(tmp_path, "2031-06-09", "No question\n")
    text = _decisions(tmp_path, monday)
    assert text.splitlines()[0] == _DECISION_RULE and _LATER_DECISION_RULE in text
    _briefing(tmp_path, "2031-06-09", "").write_bytes(b"\xff")
    text = _decisions(tmp_path, monday)
    assert text.splitlines()[0] == _DECISION_RULE and _LATER_DECISION_RULE in text
    _briefing(tmp_path, "2031-06-09", "Decide G-2: already asked\n")
    assert _decisions(tmp_path, monday) == "- none\n"


def test_briefing_goals_external_next_action_and_both_dates_up_to_thirty_days(tmp_path):
    today = date(2031, 1, 10)
    _goals(tmp_path, _goal("G-1", next_action_date="2031-01-18"),
           _goal("G-2", next_action_date="2031-02-09"),
           _goal("G-3", next_action_date="2031-02-10"),
           _goal("G-4", target_date="2031-01-20", next_action_date="2031-01-25"))
    text = _briefing_goals(tmp_path, today)
    assert "Date within 30 days: G-1 (next action 2031-01-18); G-2 (next action 2031-02-09); G-4 (target 2031-01-20, next action 2031-01-25). If someone else set it (an agency, exam board or court), show it as an Alert. If not, do not name it." in text
    assert "Do not name, except in the Decide line or the weekly Goal Review: G-3" in text


def test_briefing_goals_keeps_missed_date_when_same_goal_has_near_date(tmp_path):
    today = date(2031, 1, 10)
    _goals(tmp_path, _goal("G-1", target_date="2030-12-28", next_action_date="2031-01-09"),
           _goal("G-2", target_date="2031-01-11", next_action_date="2030-12-29"))
    _briefing(tmp_path, "2030-12-27", "No questions\n")
    text = _briefing_goals(tmp_path, today)
    assert "G-1 (next action 2031-01-09, target passed 2030-12-28, not named since)" in text
    assert "G-2 (target 2031-01-11, next action passed 2030-12-29, not named since)" in text
    assert "Do not name" not in text


def test_unreadable_archive_filename_sets_latest_date_but_does_not_ask(tmp_path):
    today = date(2031, 1, 17)
    _goals(tmp_path, _goal(target_date="2031-01-08", last_progress="2030-12-18"))
    _briefing(tmp_path, "2031-01-02", "No questions\n")
    _briefing(tmp_path, "2031-01-09", "").write_bytes(b"Decide G-101:\xff")
    assert "Decide G-101: Goal G-101" in _decisions(tmp_path, today)
    text = _briefing_goals(tmp_path, today)
    assert "Do not name, except in the Decide line or the weekly Goal Review: G-101" in text
    assert "not named since" not in text


def test_learning_hint_is_printed_once_if_either_section_names_learning(tmp_path):
    _goals(tmp_path, _goal(category="learning", last_progress="2031-05-11"),
           _goal("G-2", category="learning", target_date="2031-06-10"))
    evidence = tmp_path / "evidence.jsonl"
    evidence.write_text("", encoding="utf-8")
    text = catchup_digest.build(evidence, tmp_path, local_date=TODAY)
    assert text.count(_LEARNING_HINT) == 1
    assert _LEARNING_HINT in _decisions(tmp_path)
    _briefing(tmp_path, "2031-06-10", "Decide G-101: already asked\n")
    text = catchup_digest.build(evidence, tmp_path, local_date=TODAY)
    assert text.count(_LEARNING_HINT) == 1 and _LEARNING_HINT in _briefing_goals(tmp_path)
    _goals(tmp_path, _goal(category="learning", status="parked", last_progress="2031-05-11"))
    assert _LEARNING_HINT not in catchup_digest.build(evidence, tmp_path, local_date=TODAY)


def test_deep_coaching_and_monthly_goal_progress_follow_section_82():
    root = Path(__file__).resolve().parents[2]
    text = (root / "config/briefing-formats.md").read_text(encoding="utf-8")
    deep = text.split("### 8.9 Deep Briefing", 1)[1].split("### 8.10", 1)[0]
    coaching = deep.split("COACHING", 1)[1].split("COMPOUND SIGNALS", 1)[0]
    assert "§8.2" in coaching and "only" in coaching.lower()
    monthly = text.split("### 8.10 Monthly Retrospective", 1)[1].split("### 8.11", 1)[0]
    progress = monthly.split("## Goal Progress", 1)[1].split("## Domain Highlights", 1)[0]
    assert "§8.2" in progress and "only" in progress.lower()


def test_weekly_goal_review_has_all_decisions_and_no_heartbeat():
    root = Path(__file__).resolve().parents[2]
    text = (root / "config/briefing-formats.md").read_text(encoding="utf-8")
    line = next(line for line in text.splitlines() if "**Where decisions go" in line)
    assert "GOAL REVIEW" in line and "one `Decide` line per Goal in `## Decisions due`" in line
    assert "no Goal Heartbeat" in line
    weekly = text.split("### 8.6 Weekly summary", 1)[1].split("### 8.7", 1)[0]
    assert "GOAL REVIEW" in weekly and "no Goal Heartbeat" in weekly


def test_goals_prompt_shows_real_update_flags_and_no_field_option():
    root = Path(__file__).resolve().parents[2]
    text = (root / "prompts/goals.md").read_text(encoding="utf-8")
    directive = text.split("### Directive 3", 1)[1]
    assert "goals_writer.py --update G-NNN --next-action" in directive
    assert "--target-date" in directive and "--field" not in directive


def test_learning_rows_skip_only_when_config_artha_omits_active_learning():
    root = Path(__file__).resolve().parents[2]
    for name in (".github/copilot-instructions.md", "CLAUDE.md", "GEMINI.md"):
        text = (root / name).read_text(encoding="utf-8")
        row = next(line for line in text.splitlines() if "is this course worth it?" in line)
        action = row.split("|")[-2].strip()
        assert "Skip only if `config/Artha.md` does not list Learning among the active Domains." in action
        assert "If the Learning Domain is enabled on this device:" not in action
        assert "prompts/learning.md" in action


def _roadmaps(tmp_path, *roads, results=()):
    state = tmp_path / "state"
    state.mkdir(exist_ok=True)
    lines = ["# Learning", "", "## Roadmaps"]
    for identity, title, status, review, stages, dated in roads:
        lines.extend(["", f"### {identity} | {title} | {status} | 1"])
        if review:
            lines.append(f"- Review: {review}")
        lines.extend(f"- Stage {stage}: Stage {stage}" + (f" | {goal}" if goal else "")
                     for stage, goal in stages)
        lines.extend(f"- {day} | {kind} | {note}" for day, kind, note in dated)
    lines.extend(["", "## Recent Learning Activity", *results, ""])
    (state / "learning.md").write_text("\n".join(lines), encoding="utf-8")


def test_roadmap_review_repeats_ninety_days_and_shares_one_question(tmp_path):
    _goals(tmp_path, _goal(last_progress="2031-05-11"))
    _roadmaps(tmp_path, ("R1", "Garden soil", "active", "2031-06-10", [], []))
    text = _decisions(tmp_path)
    assert text.index("Decide G-101:") < text.index("Decide R1:")
    assert "- Decide R1: Garden soil | review 2031-06-10 | last progress none | due 2031-06-10" in text
    assert _LEARNING_HINT in text
    _briefing(tmp_path, "2031-06-09", "Decide R1: before review\n")
    assert "Decide R1:" not in _decisions(tmp_path)
    assert "Decide R1:" in _decisions(tmp_path, date(2031, 7, 9))
    _briefing(tmp_path, "2031-06-10", "1. **Decide R1:** at review\n")
    assert _decisions(tmp_path) == "- none\n"
    assert "Decide R1:" not in _decisions(tmp_path, date(2031, 7, 9))
    assert "Decide R1:" not in _decisions(tmp_path, date(2031, 9, 7))
    assert "Decide R1:" in _decisions(tmp_path, date(2031, 9, 8))
    _roadmaps(tmp_path, ("R1", "Garden soil", "active", "2031-09-09", [], []))
    assert "Decide R1:" not in _decisions(tmp_path, date(2031, 9, 8))
    assert "Decide R1:" in _decisions(tmp_path, date(2031, 9, 9))


def test_roadmap_fallback_uses_latest_result_and_dated_line_only_without_active_stage(tmp_path):
    _goals(tmp_path, _goal("G-10", status="parked"), _goal("G-11", status="active"))
    _roadmaps(tmp_path,
              ("R2", "Older", "active", None, [("S1", "G-10")],
               [("2031-05-05", "Accepted", "start")]),
              ("R3", "Newer", "active", None, [("S1", "G-10")],
               [("2031-05-01", "Accepted", "start")]),
              ("R4", "Active stage", "active", None, [("S1", "G-11")],
               [("2031-05-01", "Accepted", "start")]),
              ("R5", "No stage goal", "active", None, [], []),
              ("R6", "Paused", "paused", "2031-05-01", [], [("2031-04-01", "Accepted", "start")]),
              ("R7", "Done", "done", "2031-05-01", [], [("2031-04-01", "Accepted", "start")]),
              ("R8", "Dropped", "dropped", "2031-05-01", [], [("2031-04-01", "Accepted", "start")]),
              results=("- 2031-05-02 | R2/S1.1 first | shown | me",
                       "- 2031-05-11 | R3/S1.1 first | partial | me",
                       "- 2031-06-01 | R3/S1.1 disputed | disputed | me",
                       "- 2031-05-20 | R20/S1.1 another roadmap | shown | me",
                       "- 2031-05-12 | R5/S1.1 no stage | shown | me"))
    text = _decisions(tmp_path)
    assert "Decide R3:" in text and "Decide R2:" in text and "Decide R5:" not in text
    assert "Decide R4:" not in text
    assert all(f"Decide R{number}:" not in text for number in (6, 7, 8, 20))
    assert "Decide R3: Newer | review none | last progress 2031-05-11 | due 2031-06-10" in text
    assert "Decide R2:" not in _decisions(tmp_path, date(2031, 6, 3))
    assert "Decide R2:" in _decisions(tmp_path, date(2031, 6, 4))
    assert "Decide R5:" in _decisions(tmp_path, date(2031, 6, 11))


def test_roadmap_later_due_and_stage_goal_question_suppressions(tmp_path):
    _goals(tmp_path, _goal("G-10", last_progress="2031-05-11"),
           _goal("G-11", last_progress="2031-05-01"))
    _roadmaps(tmp_path,
              ("R1", "Goal due", "active", "2031-06-10", [("S1", "G-10")], []),
              ("R2", "Goal asked", "active", "2031-06-10", [("S1", "G-11")], []),
              ("R3", "Later fallback", "active", "2031-05-01", [("S1", "G-12")],
               [("2031-05-11", "Changed", "new")]),
              ("R4", "Later review", "active", "2031-06-10", [], [("2031-05-01", "Changed", "old")]))
    _briefing(tmp_path, "2031-06-09", "Decide G-11: asked\n")
    text = _decisions(tmp_path)
    assert "Decide R1:" not in text and "Decide R2:" not in text
    assert "Decide R3: Later fallback | review 2031-05-01 | last progress 2031-05-11 | due 2031-06-10" in text
    assert "Decide R4: Later review | review 2031-06-10 | last progress 2031-05-01 | due 2031-06-10" in text
    assert "Decide R2:" in _decisions(tmp_path, date(2031, 7, 9))


def test_unavailable_learning_leaves_goals_and_empty_sections_are_not_unavailable(tmp_path):
    _goals(tmp_path, _goal(category="learning", last_progress="2031-05-11"))
    evidence = tmp_path / "evidence.jsonl"
    evidence.write_text("", encoding="utf-8")
    text = catchup_digest.build(evidence, tmp_path, local_date=TODAY)
    assert "G-101 " in text and "- Roadmaps: unavailable" in text
    (tmp_path / "state" / "learning.md").write_bytes(b"\xff")
    text = catchup_digest.build(evidence, tmp_path, local_date=TODAY)
    assert "G-101 " in text and "- Roadmaps: unavailable" in text
    _roadmaps(tmp_path)
    assert "unavailable" not in _decisions(tmp_path)


def test_roadmap_only_passed_due_and_review_with_an_active_goal(tmp_path):
    _goals(tmp_path, _goal("G-1", status="active"))
    _roadmaps(tmp_path,
              ("R1", "Future review", "active", "2031-08-01", [],
               [("2031-05-11", "Changed", "old")]),
              ("R2", "Active stage review", "active", "2031-06-10", [("S1", "G-1")],
               [("2031-05-11", "Changed", "old")]),
              ("R3", "No date", "active", None, [], []))
    text = _decisions(tmp_path)
    assert "Decide R1: Future review | review 2031-08-01 | last progress 2031-05-11 | due 2031-06-10" in text
    assert "Decide R2: Active stage review | review 2031-06-10 | last progress 2031-05-11 | due 2031-06-10" in text
    assert "Decide R3:" not in text
    _roadmaps(tmp_path, ("R1", "Future fallback", "active", "2031-06-10", [],
                         [("2031-06-01", "Changed", "new")]))
    assert "Decide R1: Future fallback | review 2031-06-10 | last progress 2031-06-01 | due 2031-06-10" in _decisions(tmp_path)


def test_unavailable_goals_do_not_hide_known_roadmap_review(tmp_path):
    _roadmaps(tmp_path, ("R1", "Review known", "active", "2031-06-10", [("S1", "G-1")], []),
              ("R2", "Fallback unknown", "active", None, [("S1", "G-1")],
               [("2031-05-01", "Changed", "old")]))
    text = _decisions(tmp_path)
    assert "- Goals: unavailable" in text and "Decide R1: Review known" in text and "Decide R2:" not in text
    (tmp_path / "state" / "learning.md").write_text("## Roadmaps\n### broken\n", encoding="utf-8")
    assert "unreadable lines 2 (L2)" in _decisions(tmp_path)


def _notice_data(tmp_path):
    _goals(tmp_path, _goal("G-1", category="learning", status="active"),
           _goal("G-2", category="learning", status="parked"))
    _roadmaps(tmp_path, ("R1", "Garden soil", "active", None, [("S1", "G-1")], []),
              ("R2", "Paused", "paused", None, [("S1", "G-2")], []),
              results=("- 2031-05-10 | Seed Guide | finished | me",))
    path = tmp_path / "state" / "learning.md"
    text = path.read_text(encoding="utf-8").replace("- Stage S1:", "- Watch: soil probe; C++\n- Stage S1:")
    path.write_text(text, encoding="utf-8")
    evidence = tmp_path / "evidence.jsonl"
    records = [{"source": "rss_feed", "subject": f"Item {number}", "date_iso": f"2031-06-{number:02d}"}
               for number in range(1, 26)]
    records.extend([{"source": "rss_feed", "subject": "Old soil probe and C++ " + "full " * 30,
                     "date_iso": "2031-01-01"},
                    {"source": "gmail", "subject": "Marketing soil probe", "marketing": True}])
    evidence.write_text("".join(json.dumps(record) + "\n" for record in records), encoding="utf-8")
    return evidence


def test_digest_wires_both_sections_all_evidence_and_connector_coverage(tmp_path):
    evidence = _notice_data(tmp_path)
    coverage = {"gmail": {"status": "complete_with_held", "held": 2}, "rss_feed": {"status": "capped"}}
    text = catchup_digest.build(evidence, tmp_path, local_date=TODAY, coverage=coverage)
    assert "## News for active roadmaps\nCoverage: incomplete: gmail: held mail (2); rss_feed: capped" in text
    assert "- R1 | Garden soil | 1 shown, 1 match total\n- L26 | Old soil probe and C++ " + "full " * 30 in text
    news = text.split("## News for active roadmaps\n", 1)[1].split("\n## ", 1)[0]
    assert "L27 |" not in news and "Paused" not in news
    assert "rss_feed: 26 records, 1 not listed here" in text
    assert "## Learning last month\nLearning, May 2031:\n- 2031-05-10 | Seed Guide | finished | me" in text
    assert text.count(_LEARNING_HINT) == 1


@pytest.mark.parametrize("failing", ["news_section", "month_section"])
def test_digest_sections_fail_alone_with_unavailable_heading(tmp_path, monkeypatch, failing):
    from lib import learning_news

    evidence = _notice_data(tmp_path)
    def fail(*args):
        raise ValueError("synthetic section failure")
    monkeypatch.setattr(learning_news, failing, fail)
    text = catchup_digest.build(evidence, tmp_path, local_date=TODAY, coverage={})
    heading = "## News for active roadmaps" if failing == "news_section" else "## Learning last month"
    other = "## Learning last month" if failing == "news_section" else "## News for active roadmaps"
    assert f"{heading}\n- unavailable" in text and other in text
    assert "synthetic section failure" not in text and "Item 25" in text
    assert text.count(_LEARNING_HINT) == 1


def test_digest_sections_treat_unexpected_none_as_unavailable(tmp_path, monkeypatch):
    from lib import learning_news

    evidence = _notice_data(tmp_path)
    monkeypatch.setattr(learning_news, "news_section", lambda *args: None)
    monkeypatch.setattr(learning_news, "month_section", lambda *args: None)
    text = catchup_digest.build(evidence, tmp_path, local_date=TODAY)
    assert "## News for active roadmaps\n- unavailable" in text
    assert "## Learning last month\n- unavailable" in text


def test_digest_missing_learning_is_unavailable_but_empty_learning_is_quiet(tmp_path):
    evidence = tmp_path / "evidence.jsonl"
    evidence.write_text("", encoding="utf-8")
    text = catchup_digest.build(evidence, tmp_path, local_date=TODAY)
    assert "## News for active roadmaps\n- unavailable" in text
    assert "## Learning last month\n- unavailable" in text
    _roadmaps(tmp_path)
    text = catchup_digest.build(evidence, tmp_path, local_date=TODAY)
    assert "## News for active roadmaps" not in text and "## Learning last month" not in text


@pytest.mark.parametrize("broken", ["roadmaps", "results"])
def test_digest_damaged_learning_section_does_not_hide_the_other(tmp_path, broken):
    evidence = _notice_data(tmp_path)
    path = tmp_path / "state" / "learning.md"
    text = path.read_text(encoding="utf-8")
    if broken == "roadmaps":
        text = text.replace("### R1 | Garden soil | active | 1", "### broken")
    else:
        text += "- 2031-05-11 | Bad | nonsense | me\n"
    path.write_text(text, encoding="utf-8")
    output = catchup_digest.build(evidence, tmp_path, local_date=TODAY)
    if broken == "roadmaps":
        assert "## News for active roadmaps" in output and "unreadable lines" in output
        assert "## Learning last month\nLearning, May 2031:" in output
    else:
        assert "## News for active roadmaps\nCoverage: complete" in output
        assert "## Learning last month\nLearning, May 2031:" in output
        assert "unreadable lines" in output


def test_digest_invalid_utf8_and_json_evidence_names_lines_and_keeps_good_records(tmp_path):
    evidence = _notice_data(tmp_path)
    path = evidence
    data = path.read_bytes().splitlines(keepends=True)
    path.write_bytes(data[0] + b'{"source":"gmail","subject":"\xff"}\n' + b"broken\n" + data[2])
    text = catchup_digest.build(path, tmp_path, local_date=TODAY, coverage={})
    assert "Coverage: incomplete: evidence: unreadable lines L2, L3" in text
    assert "unreadable: 2 records" in text and "L1 | Item 1" in text and "L4 | Item 3" in text


def test_roadmap_review_repeat_and_fallback_are_independent_due_dates(tmp_path):
    _goals(tmp_path)
    _roadmaps(tmp_path, ("R1", "Garden soil", "active", "2031-05-01", [],
                         [("2031-05-15", "Changed", "new")]))
    _briefing(tmp_path, "2031-05-02", "Decide R1: first question\n")
    text = _decisions(tmp_path, date(2031, 6, 10))
    assert "Decide R1: Garden soil | review 2031-05-01 | last progress 2031-05-15 | due 2031-06-14" in _decisions(tmp_path, date(2031, 6, 14))
    assert "Decide R1:" not in text
    _roadmaps(tmp_path, ("R1", "Garden soil", "active", "2031-05-01", [],
                         [("2031-06-20", "Changed", "newer")]))
    text = _decisions(tmp_path, date(2031, 7, 1))
    assert "Decide R1:" not in text
    assert "Decide R1: Garden soil | review 2031-05-01 | last progress 2031-06-20 | due 2031-07-20" in _decisions(tmp_path, date(2031, 7, 20))


def test_bad_old_rows_preserve_good_rows_and_warn_even_after_same_day_question(tmp_path):
    _goals(tmp_path, _goal("G-1", category="learning", last_progress="2031-05-11"))
    _roadmaps(tmp_path, ("R1", "Good", "active", "2031-06-10", [], []),
              ("R2", "Also good", "active", "2031-06-10", [], []),
              results=("- 2031-05-10 | Good result | finished | me",))
    path = tmp_path / "state" / "learning.md"
    text = path.read_text(encoding="utf-8")
    text = text.replace("### R2", "### broken\n### R2").replace("- Watch:", "- Watch:")
    text = text.replace("### R1 | Good | active | 1", "### R1 | Good | active | 1\n- Watch: soil probe")
    text += "- 2031-05-11 | Bad | nonsense | me\n"
    path.write_text(text, encoding="utf-8")
    bad = [number for number, line in enumerate(text.splitlines(), 1) if "broken" in line or "nonsense" in line]
    evidence = tmp_path / "evidence.jsonl"
    evidence.write_text(json.dumps({"source": "rss_feed", "subject": "soil probe"}) + "\n", encoding="utf-8")
    output = catchup_digest.build(evidence, tmp_path, local_date=TODAY)
    assert "Decide R1: Good" in output and "Decide R2: Also good" in output and "Good result" in output
    assert "L1 | soil probe" in output
    notice = f"- Learning: unreadable lines {', '.join(map(str, bad))} ({', '.join(f'L{n}' for n in bad)})"
    assert notice in output
    _briefing(tmp_path, "2031-06-10", "Decide G-1: today\n")
    decisions = _decisions(tmp_path)
    assert "- none" in decisions and notice in decisions


def test_digest_decision_lines_start_with_exact_briefing_words(tmp_path):
    _goals(tmp_path, _goal("G-101", title="Garden Goal", last_progress="2031-05-11"))
    _roadmaps(tmp_path, ("R1", "Garden soil", "active", "2031-06-10", [], []))
    text = _decisions(tmp_path)
    assert text.splitlines()[0] == "Ask exactly one question today, about: Copy its first words exactly."
    assert "- Decide G-101: Garden Goal | target none | last progress 2031-05-11 | due 2031-06-10" in text
    assert "- Decide R1: Garden soil | review 2031-06-10 | last progress none | due 2031-06-10" in text


def test_digest_due_rule_is_directly_under_selected_decisions_and_in_format_rules(tmp_path):
    _goals(tmp_path, _goal("G-101", title="Garden Goal", last_progress="2031-05-11"),
           _goal("G-102", title="Later Goal", last_progress="2031-05-11"))
    lines = _decisions(tmp_path).splitlines()
    assert lines[2] == _DUE_RULE
    assert lines[3] == _LATER_DECISION_RULE
    assert lines.count(_DUE_RULE) == 1
    monday = date(2031, 6, 9)
    _goals(tmp_path, _goal("G-101", title="Garden Goal", last_progress="2031-05-10"),
           _goal("G-102", title="Later Goal", last_progress="2031-05-10"))
    lines = _decisions(tmp_path, monday).splitlines()
    assert lines[2] == _DUE_RULE and lines[4] == _DUE_RULE
    assert lines.count(_DUE_RULE) == 2
    root = Path(__file__).resolve().parents[2]
    formats = (root / "config" / "briefing-formats.md").read_text(encoding="utf-8")
    section = formats.split("### 8.2 Design rules", 1)[1].split("### 8.3", 1)[0]
    assert _DUE_RULE in section


def test_digest_archive_detection_never_reads_digest_itself(tmp_path, monkeypatch):
    evidence = _notice_data(tmp_path)
    archive = tmp_path / "briefings"
    archive.mkdir()
    digest = archive / "digest.md"
    digest.write_text("Decide G-1: wrong\nLearning, May 2031: wrong\n", encoding="utf-8")
    linked = archive / "2031-06-10.md"
    linked.symlink_to(digest)
    real = Path.read_text
    reads = []
    def tracked(path, *args, **kwargs):
        if path.parent == archive:
            reads.append(path.name)
        return real(path, *args, **kwargs)
    monkeypatch.setattr(Path, "read_text", tracked)
    text = catchup_digest.build(evidence, tmp_path, local_date=TODAY)
    assert "## Learning last month\nLearning, May 2031:" in text
    assert "digest.md" not in reads and "2031-06-10.md" not in reads


def _library():
    return "\n".join(["---", "schema_version: '1.0'", "domain: learning_library", "last_updated: 2031-04-01",
                      "sensitivity: reference", "---", "# Learning library", "", "## Items", "",
                      "| ID | Kind | Title | By | Topic | Status |", "|---|---|---|---|---|---|",
                      "| LIB-1 | book | Seed Guide | A. Moss | soil | - |",
                      "| LIB-2 | course | Soil Course | B. Fern | soil | - |", "", "## Copies", "",
                      "| Item | Form | Place | Got | Access | Checked |", "|---|---|---|---|---|---|",
                      "| LIB-1 | print | shelf | bought 2030-02 | open | 2031-04-01 |", "", "## Modules", "",
                      "| Course | No | Module | Contains | Where |", "|---|---|---|---|---|",
                      "| LIB-2 | 3 | Lab drainage | 1 notebook | OneDrive: Courses/Soil/03 |", ""])


@pytest.mark.parametrize("edit", [False, True])
def test_catchup_library_lifecycle_refuses_lost_rows_and_saves_one_changed_row(catchup_workspace, edit):
    from lib import catchup

    root, _ = catchup_workspace
    config = Path(catchup.__file__).resolve().parents[2] / "config" / "state_registry.yaml"
    (root / "config" / "state_registry.yaml").write_bytes(config.read_bytes())
    path = root / "state" / "learning_library.md"
    old = _library()
    path.write_text(old, encoding="utf-8")
    run = catchup.start()
    assert run["outcome"] == "ready", run
    revision = run["revisions"]["state/learning_library.md"]
    draft = Path(run["run_dir"]) / "draft.md"

    def save(original, proposed, token):
        body = (f"<<<<<<< FIND\n{original}\n=======\n{proposed}>>>>>>> END\n" if edit else proposed)
        draft.write_text(body, encoding="utf-8")
        return catchup.write(run_id=run["run_id"], target="state/learning_library.md",
                              expected_revision=token, input_path=str(draft), edit=edit)

    for row, kind in ((next(line for line in old.splitlines() if line.startswith("| LIB-1 |")), "items"),
                      (next(line for line in old.splitlines() if line.startswith("| LIB-1 | print")), "copies"),
                      (next(line for line in old.splitlines() if line.startswith("| LIB-2 | 3")), "modules")):
        if kind == "items":
            row = next(line for line in old.splitlines() if line.startswith("| LIB-1 | book"))
        result = save(row, "" if edit else old.replace(row + "\n", ""), revision)
        assert result["outcome"] == "refused" and f"{kind} row disappeared" in result["reason"], result
        assert path.read_text(encoding="utf-8") == old
    row = next(line for line in old.splitlines() if line.startswith("| LIB-1 | book"))
    changed = row.replace("Seed Guide", "Seed Guide Revised")
    result = save(row, changed + "\n" if edit else old.replace(row, changed), revision)
    assert result["outcome"] == "saved", result
    assert path.read_text(encoding="utf-8") == old.replace("2031-04-01", date.today().isoformat(), 1).replace(row, changed)


@pytest.mark.parametrize("edit", [False, True])
def test_catchup_library_size_guard_applies_to_both_inputs(catchup_workspace, edit):
    from lib import catchup
    from lib.learning_library import MAX_BYTES

    root, _ = catchup_workspace
    config = Path(catchup.__file__).resolve().parents[2] / "config" / "state_registry.yaml"
    (root / "config" / "state_registry.yaml").write_bytes(config.read_bytes())
    path = root / "state" / "learning_library.md"
    old = _library()
    path.write_text(old, encoding="utf-8")
    run = catchup.start()
    revision = run["revisions"]["state/learning_library.md"]
    draft = Path(run["run_dir"]) / "draft.md"
    padding = "x" * (MAX_BYTES + 1)
    proposed = old + padding
    body = f"<<<<<<< FIND\n# Learning library\n=======\n# Learning library\n{padding}\n>>>>>>> END\n" if edit else proposed
    draft.write_text(body, encoding="utf-8")
    result = catchup.write(run_id=run["run_id"], target="state/learning_library.md",
                           expected_revision=revision, input_path=str(draft), edit=edit)
    assert result["outcome"] == "refused" and "2.5 MiB" in result["reason"]
    assert path.read_text(encoding="utf-8") == old


def test_g5_catchup_learning_returns_same_review_notes(catchup_workspace):
    from lib import catchup
    from lib.learning_records import review_learning_change

    root, _ = catchup_workspace
    config = Path(catchup.__file__).resolve().parents[2] / "config" / "state_registry.yaml"
    (root / "config" / "state_registry.yaml").write_bytes(config.read_bytes())
    path = root / "state" / "learning.md"
    old = "# Learning\n\n## Recent Learning Activity\n- 2031-05-05 | Trial | shown | me\n"
    new = old.replace("| shown | me", "| disputed | me | shown")
    path.write_text(old)
    run = catchup.start()
    draft = Path(run["run_dir"]) / "draft.md"
    draft.write_text(new)
    result = catchup.write(run_id=run["run_id"], target="state/learning.md",
                           expected_revision=run["revisions"]["state/learning.md"], input_path=str(draft))
    assert result["outcome"] == "saved", result
    assert result["notes"] == review_learning_change(old, path.read_text())[1]
    assert "progress: use the newest standing result of this Goal" in result["notes"]


def test_g5_catchup_skipped_step_number_and_dispute_share_notes(catchup_workspace):
    from lib import catchup
    from lib.learning_records import review_learning_change

    root, _ = catchup_workspace
    config = Path(catchup.__file__).resolve().parents[2] / "config" / "state_registry.yaml"
    (root / "config" / "state_registry.yaml").write_bytes(config.read_bytes())
    path = root / "state" / "learning.md"
    old = ("# Learning\n## Roadmaps\n### R1 | Garden | active | 1\n- Stage S1: One\n- Stage S2: Two\n"
           "| Step | Role | I can show | Proof | After | Use | Size | Cost |\n|---|---|---|---|---|---|---|---|\n"
           "| S1.1 | core | One | Proof | - | - | 1h | - |\n| S2.1 | core | Two | Proof | - | - | 1h | - |\n"
           "\n## Recent Learning Activity\n- 2031-05-05 | Trial | shown | me\n")
    new = old.replace("S1.1 | core", "S1.1 | replaced by S1.5").replace(
        "| S2.1 | core", "| S1.5 | core | Five | Proof | - | - | 1h | - |\n| S2.1 | core").replace(
        "| shown | me", "| disputed | me | shown")
    path.write_text(old)
    run = catchup.start()
    draft = Path(run["run_dir"]) / "draft.md"
    draft.write_text(new)
    result = catchup.write(run_id=run["run_id"], target="state/learning.md",
                           expected_revision=run["revisions"]["state/learning.md"], input_path=str(draft))
    assert result["outcome"] == "saved", result
    assert result["notes"] == review_learning_change(old, path.read_text())[1]
    assert any("Next free number" in note for note in result["notes"])
    assert "progress: use the newest standing result of this Goal" in result["notes"]


def test_g25_shared_result_is_activity_for_each_roadmap(tmp_path):
    _goals(tmp_path)
    _roadmaps(tmp_path, ("R1", "First", "active", None, [], []),
              ("R2", "Second", "active", None, [], []),
              results=("- 2031-05-11 | R1/S1.1, R2/S1.1 Trial | shown | me",))
    assert "Decide R1:" in _decisions(tmp_path, date(2031, 6, 10))
    assert "Decide R2:" in _decisions(tmp_path, date(2031, 6, 10))
    path = tmp_path / "state" / "learning.md"
    path.write_text(path.read_text().replace("| shown |", "| disputed |"))
    assert "Decide R1:" not in _decisions(tmp_path, date(2031, 6, 10))
    assert "Decide R2:" not in _decisions(tmp_path, date(2031, 6, 10))


@pytest.mark.parametrize("target", ["learning.md", "learning_library.md", "goals.md"])
@pytest.mark.parametrize("reason", ["another Catch-up owns this ledger", "lock must be an ordinary unlinked file"])
def test_g18_catchup_busy_and_unsafe_locks_refuse_without_writes(catchup_workspace, monkeypatch, target, reason):
    from catchup_core.session_lock import SessionBusy
    from lib import catchup

    root, _ = catchup_workspace
    config = Path(catchup.__file__).resolve().parents[2] / "config" / "state_registry.yaml"
    (root / "config" / "state_registry.yaml").write_bytes(config.read_bytes())
    path = root / "state" / target
    if not path.is_file():
        path.write_text(_library() if target == "learning_library.md" else "# Learning\n")
    old = path.read_bytes()
    run = catchup.start()
    draft = Path(run["run_dir"]) / "draft.md"
    draft.write_text(old.decode() + "\n# changed\n")
    def fail(*args, **kwargs):
        raise SessionBusy(reason)
    monkeypatch.setattr("catchup_core.session_lock.publication_fences", fail)
    result = catchup.write(run_id=run["run_id"], target=f"state/{target}",
                           expected_revision=run["revisions"][f"state/{target}"], input_path=str(draft))
    assert result["outcome"] == "refused" and reason in result["reason"] and "nothing was written" in result["reason"]
    assert path.read_bytes() == old


def test_g18_catchup_confirmed_save_survives_post_write_cleanup_failure(catchup_workspace, monkeypatch):
    from lib import catchup

    root, _ = catchup_workspace
    config = Path(catchup.__file__).resolve().parents[2] / "config" / "state_registry.yaml"
    (root / "config" / "state_registry.yaml").write_bytes(config.read_bytes())
    path = root / "state" / "learning.md"
    path.write_text("# Learning\n")
    run = catchup.start()
    draft = Path(run["run_dir"]) / "draft.md"
    draft.write_text("# Learning\n# changed\n")
    monkeypatch.setattr(catchup, "_note_revision", lambda *args: (_ for _ in ()).throw(OSError("notes unavailable")))
    result = catchup.write(run_id=run["run_id"], target="state/learning.md",
                           expected_revision=run["revisions"]["state/learning.md"], input_path=str(draft))
    assert result["outcome"] == "saved" and "notes unavailable" in " ".join(result["notes"])
    assert path.read_text().endswith("# Learning\n# changed\n")


def test_g24_catchup_library_updates_last_updated_only_for_changed_rows(catchup_workspace):
    from lib import catchup

    root, _ = catchup_workspace
    config = Path(catchup.__file__).resolve().parents[2] / "config" / "state_registry.yaml"
    (root / "config" / "state_registry.yaml").write_bytes(config.read_bytes())
    path = root / "state" / "learning_library.md"
    old = _library()
    path.write_text(old)
    run = catchup.start()
    draft = Path(run["run_dir"]) / "draft.md"
    row = next(line for line in old.splitlines() if line.startswith("| LIB-1 | print"))
    changed = row.replace("open", "lent")
    draft.write_text(f"<<<<<<< FIND\n{row}\n=======\n{changed}\n>>>>>>> END\n")
    result = catchup.write(run_id=run["run_id"], target="state/learning_library.md",
                           expected_revision=run["revisions"]["state/learning_library.md"], input_path=str(draft), edit=True)
    assert result["outcome"] == "saved", result
    assert path.read_text() == old.replace("2031-04-01", date.today().isoformat(), 1).replace(row, changed)


def test_g1_catchup_first_library_save_calls_creation_guard(catchup_workspace, monkeypatch):
    from lib import catchup, learning_library

    root, _ = catchup_workspace
    config = Path(catchup.__file__).resolve().parents[2] / "config" / "state_registry.yaml"
    (root / "config" / "state_registry.yaml").write_bytes(config.read_bytes())
    run = catchup.start()
    draft = Path(run["run_dir"]) / "draft.md"
    draft.write_text(learning_library._template())
    seen = []
    def guard(path, *, in_run=False):
        seen.append((path, in_run))
        return "A library existed before and its file is missing here. Wait for OneDrive, or restore it from a backup. Nothing was created."
    monkeypatch.setattr(learning_library, "check_library_creation", guard)
    result = catchup.write(run_id=run["run_id"], target="state/learning_library.md", input_path=str(draft))
    assert result["outcome"] == "refused" and "Nothing was created" in result["reason"]
    assert seen == [(root, True)] and not (root / "state" / "learning_library.md").exists()


def test_g1_catchup_first_library_save_accepts_template_only(catchup_workspace, monkeypatch):
    from types import SimpleNamespace
    from lib import catchup, learning_library
    import handoff

    root, _ = catchup_workspace
    config = Path(catchup.__file__).resolve().parents[2] / "config" / "state_registry.yaml"
    (root / "config" / "state_registry.yaml").write_bytes(config.read_bytes())
    monkeypatch.setattr(handoff, "verify", lambda *args, **kwargs: SimpleNamespace(status="verified", message="verified"))
    run = catchup.start()
    draft = Path(run["run_dir"]) / "draft.md"
    draft.write_text("# arbitrary\n")
    result = catchup.write(run_id=run["run_id"], target="state/learning_library.md", input_path=str(draft))
    assert result["outcome"] == "refused" and "template" in result["reason"]
    assert not (root / "state" / "learning_library.md").exists()
    draft.write_text(learning_library._template())
    result = catchup.write(run_id=run["run_id"], target="state/learning_library.md", input_path=str(draft))
    assert result["outcome"] == "saved", result
    assert (root / "state" / "learning_library.md").exists()


def test_g5_catchup_workflow_tells_artha_to_act_on_notes():
    root = Path(__file__).resolve().parents[2]
    text = (root / "config" / "workflow" / "catchup.md").read_text()
    assert "If write returns notes, do what they say before you go on." in text


@pytest.mark.parametrize("target", ["learning.md", "learning_library.md", "goals.md"])
def test_g17_catchup_sync_and_unreadable_handoff_keep_real_reasons(catchup_workspace, monkeypatch, target):
    from lib import catchup, state_writer
    import handoff

    root, _ = catchup_workspace
    config = Path(catchup.__file__).resolve().parents[2] / "config" / "state_registry.yaml"
    (root / "config" / "state_registry.yaml").write_bytes(config.read_bytes())
    path = root / "state" / target
    if not path.is_file():
        path.write_text(_library() if target == "learning_library.md" else "# Learning\n")
    run = catchup.start()
    draft = Path(run["run_dir"]) / "draft.md"
    draft.write_text(path.read_text() + "\n# changed\n")
    def conflict(*args, **kwargs):
        raise state_writer.StateWriteConflict("sync conflict: synthetic")
    monkeypatch.setattr(state_writer, "write", conflict)
    result = catchup.write(run_id=run["run_id"], target=f"state/{target}",
                           expected_revision=run["revisions"][f"state/{target}"], input_path=str(draft))
    assert result["outcome"] == "refused" and "sync conflict: synthetic" in result["reason"]
    if target == "goals.md":
        assert "Goal file changed" in result["reason"]
    def unreadable():
        raise ValueError("handoff record unreadable")
    monkeypatch.setattr(handoff, "open_run_message", unreadable)
    monkeypatch.setattr(state_writer, "write", lambda *args, **kwargs:
                        (_ for _ in ()).throw(state_writer.StateWriteConflict("handoff record unreadable")))
    result = catchup.write(run_id=run["run_id"], target=f"state/{target}",
                           expected_revision=run["revisions"][f"state/{target}"], input_path=str(draft))
    assert result["outcome"] == "refused" and "handoff record unreadable" in result["reason"]
    assert "nothing was written" in result["reason"]


def test_review_refused_learning_write_has_no_notes(catchup_workspace, monkeypatch):
    from lib import catchup, learning_records

    root, _ = catchup_workspace
    config = Path(catchup.__file__).resolve().parents[2] / "config" / "state_registry.yaml"
    (root / "config" / "state_registry.yaml").write_bytes(config.read_bytes())
    path = root / "state" / "learning.md"
    path.write_text("# Learning\n")
    run = catchup.start()
    draft = Path(run["run_dir"]) / "draft.md"
    draft.write_text("# Learning\n# changed\n")
    monkeypatch.setattr(learning_records, "review_learning_change", lambda *args, **kwargs:
                        (["synthetic refusal"], ["synthetic note"]))
    result = catchup.write(run_id=run["run_id"], target="state/learning.md",
                           expected_revision=run["revisions"]["state/learning.md"], input_path=str(draft))
    assert result == {"outcome": "refused", "reason": "synthetic refusal"}


def test_review_goal_validation_refusal_is_not_a_file_conflict(catchup_workspace, monkeypatch):
    from lib import catchup
    import goals_writer

    root, _ = catchup_workspace
    config = Path(catchup.__file__).resolve().parents[2] / "config" / "state_registry.yaml"
    (root / "config" / "state_registry.yaml").write_bytes(config.read_bytes())
    run = catchup.start()
    draft = Path(run["run_dir"]) / "draft.md"
    draft.write_text("# changed\n")
    monkeypatch.setattr(goals_writer, "check_goals_change", lambda *args, **kwargs: ["invalid status"])
    result = catchup.write(run_id=run["run_id"], target="state/goals.md",
                           expected_revision=run["revisions"]["state/goals.md"], input_path=str(draft))
    assert result == {"outcome": "refused", "reason": "invalid status"}


@pytest.mark.parametrize("phase", ["backup", "backup_value", "revision"])
def test_review_backup_refuses_but_revision_failure_keeps_saved(catchup_workspace, monkeypatch, phase):
    import checkpoint
    from lib import catchup

    root, _ = catchup_workspace
    config = Path(catchup.__file__).resolve().parents[2] / "config" / "state_registry.yaml"
    (root / "config" / "state_registry.yaml").write_bytes(config.read_bytes())
    target = "learning_library.md" if phase == "revision" else "learning.md"
    path = root / "state" / target
    old = _library() if phase == "revision" else "# Learning\n"
    path.write_text(old)
    run = catchup.start()
    draft = Path(run["run_dir"]) / "draft.md"
    draft.write_text(old.replace("open", "lent") if phase == "revision" else old + "# changed\n")
    old = path.read_bytes()
    if phase.startswith("backup"):
        def backup(*args):
            raise (ValueError if phase == "backup_value" else OSError)("backup copy failed")
        monkeypatch.setattr(catchup, "_keep_before_replacing", backup)
    else:
        original = checkpoint.record_write
        def record(*args, **kwargs):
            if kwargs.get("result") == "saved":
                raise OSError("revision record failed")
            return original(*args, **kwargs)
        monkeypatch.setattr(checkpoint, "record_write", record)
    result = catchup.write(run_id=run["run_id"], target=f"state/{target}",
                           expected_revision=run["revisions"][f"state/{target}"], input_path=str(draft))
    if phase.startswith("backup"):
        assert result["outcome"] == "refused" and "backup copy failed" in result["reason"]
        assert "nothing was written" in result["reason"] and path.read_bytes() == old
    else:
        assert result["outcome"] == "saved" and result["notes"] == ["after saved: revision record failed"]
        assert path.read_bytes() != old


def test_review_library_size_warning_is_a_note_not_a_refusal(catchup_workspace):
    from lib import catchup
    from lib.learning_library import WARN_BYTES

    root, _ = catchup_workspace
    config = Path(catchup.__file__).resolve().parents[2] / "config" / "state_registry.yaml"
    (root / "config" / "state_registry.yaml").write_bytes(config.read_bytes())
    path = root / "state" / "learning_library.md"
    old = _library()
    path.write_text(old)
    run = catchup.start()
    draft = Path(run["run_dir"]) / "draft.md"
    draft.write_text(old.replace("## Items", "x" * (WARN_BYTES + 1) + "\n\n## Items"))
    result = catchup.write(run_id=run["run_id"], target="state/learning_library.md",
                           expected_revision=run["revisions"]["state/learning_library.md"], input_path=str(draft))
    assert result["outcome"] == "saved", result
    assert result["notes"] == ["library passes 2 MiB"]


def test_review_library_creation_guard_receives_admitted_run(catchup_workspace, monkeypatch):
    from lib import catchup, learning_library

    root, _ = catchup_workspace
    config = Path(catchup.__file__).resolve().parents[2] / "config" / "state_registry.yaml"
    (root / "config" / "state_registry.yaml").write_bytes(config.read_bytes())
    run = catchup.start()
    draft = Path(run["run_dir"]) / "draft.md"
    draft.write_text(learning_library._template())
    seen = []
    def guard(path, *, in_run=False):
        seen.append((path, in_run))
        return None
    monkeypatch.setattr(learning_library, "check_library_creation", guard)
    result = catchup.write(run_id=run["run_id"], target="state/learning_library.md", input_path=str(draft))
    assert result["outcome"] == "saved", result
    assert seen == [(root, True)]


@pytest.mark.parametrize("target", ["state/learning.md", "state/learning_library.md", "state/goals.md", "state/memory.md"])
@pytest.mark.parametrize("failure", ["read", "write"])
def test_revision_note_io_failure_keeps_saved_with_one_warning(tmp_path, monkeypatch, target, failure):
    from types import SimpleNamespace
    from lib import catchup, state_writer

    run = tmp_path / "run"
    run.mkdir()
    (run / "start.json").write_text('{"revisions":{}}', encoding="utf-8")
    monkeypatch.setattr(catchup, "_run_dir", lambda run_id: run)
    if failure == "read":
        original = Path.read_text
        def read(path, *args, **kwargs):
            if path == run / "start.json":
                raise OSError("revision read failed")
            return original(path, *args, **kwargs)
        monkeypatch.setattr(Path, "read_text", read)
    else:
        monkeypatch.setattr(state_writer, "write_atomic", lambda *args, **kwargs: SimpleNamespace(success=False))
    result = {"outcome": "saved", "revision": "abc123"}
    assert catchup._note_revision("synthetic", target, result) == {
        "outcome": "saved", "revision": "abc123",
        "notes": ["after saved: revision note failed: revision read failed" if failure == "read" else
                  "after saved: could not write start.json revision"],
    }
