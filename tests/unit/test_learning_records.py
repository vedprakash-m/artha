"""Saving Learning results."""

import io
from datetime import date
from pathlib import Path

import pytest


HEADING = "## Recent Learning Activity"
OLD = "- 2031-03-12 | LIB-1 Seed Guide | finished | me | Late report"
NEW = "- 2031-05-05 | R1/S1.1 Two samples compared | shown | table | Two attempts needed"


def _text(*rows, newline="\n"):
    return newline.join(["# Learning", "", HEADING, *rows, "", "## Other", "unchanged", ""])


def _edit(old, new):
    return f"<<<<<<< FIND\n{old}\n=======\n{new}>>>>>>> END\n"


def test_parse_result_words_unknown_free_text_and_line_numbers():
    from lib.learning_records import RESULT_WORDS, parse_results

    assert RESULT_WORDS == ("finished", "partial", "produced", "shown", "used again", "led to", "sent", "accepted", "disputed")
    text = _text("- older free text", OLD, "- unknown | Soil Handbook | finished | me |",
                 "- 2031-99-01 | bad | shown | me", "- 2031-01-01 | bad | surprise | me",
                 "- 2031-01-02 | bad | shown | ", "- 2031-01-03 |  | shown | me")
    results, errors = parse_results(text)
    assert [(r.line, r.date, r.subject, r.word, r.source, r.note) for r in results] == [
        (5, date(2031, 3, 12), "LIB-1 Seed Guide", "finished", "me", "Late report"),
        (6, None, "Soil Handbook", "finished", "me", ""),
    ]
    assert [line for line, reason in errors] == [7, 8, 9, 10]
    assert all("bad" not in reason and "surprise" not in reason for _, reason in errors)
    assert parse_results("## Other\n" + OLD)[0] == []


def test_loss_correction_and_privacy_check_only_changed_lines():
    from lib.learning_records import check_learning_change

    old = _text("- historical x@example.com", OLD, NEW)
    assert any("established result" in reason for reason in check_learning_change(old, _text("- historical x@example.com", OLD)))
    assert any("result" in reason for reason in check_learning_change(old, _text("- historical x@example.com")))
    assert any("established result" in reason for reason in check_learning_change(old, old.replace("finished", "partial")))
    assert not check_learning_change(old, old.replace("finished", "partial").replace("Late report", "corrected: Late report"))
    assert any("word" in reason for reason in check_learning_change(old, old.replace("finished", "invented")))
    for private in ("person@example.com", "/Users/example/private", r"C:\Users\example\private"):
        assert any("privacy" in reason.lower() for reason in check_learning_change(old, old + "- " + private + "\n"))
        assert not check_learning_change(old, old + "- ordinary café 日本語\n")


def test_retry_drops_only_identical_result_lines_and_keeps_crlf():
    from lib.learning_records import drop_repeated_results, progress_date, parse_results

    old = _text(OLD, newline="\r\n")
    new = old.replace(OLD, OLD + "\r\n" + OLD + "\r\n" + NEW)
    assert drop_repeated_results(old, new) == old.replace(OLD, OLD + "\r\n" + NEW)
    assert drop_repeated_results(old, old) == old
    assert progress_date(parse_results(_text(OLD, NEW, "- 2031-06-01 | X | disputed | me"))[0]) == date(2031, 5, 5)


def test_every_standing_word_progress_and_second_source_does_not_add_progress():
    from lib.learning_records import RESULT_WORDS, parse_results, progress_date
    from scripts import learning_records

    for word in RESULT_WORDS:
        row = f"- 2031-04-03 | X | {word} | me"
        assert progress_date(parse_results(_text(row))[0]) == (None if word == "disputed" else date(2031, 4, 3))
    old = _text(OLD)
    assert learning_records._new_progress(old, old.replace("me |", "me 2031-04-03; certificate |")) is None
    assert learning_records._new_progress(old, old.replace("2031-03-12", "2031-03-13")) is None


def test_learning_edit_crlf_non_ascii_and_older_free_text(tmp_path, monkeypatch, capsys):
    from scripts import learning_records

    path = tmp_path / "learning.md"
    original = _text("- old café 日本語", "anchor", newline="\r\n")
    path.write_bytes(original.encode())
    monkeypatch.setattr(learning_records, "_target", lambda: path)
    assert learning_records.edit(_edit("anchor", "anchor\n" + NEW + "\n")) == 0
    saved = path.read_bytes()
    assert b"\n" not in saved.replace(b"\r\n", b"")
    assert "old café 日本語\r\n".encode() in saved and NEW.encode() in saved
    assert "progress: 2031-05-05" in capsys.readouterr().out


def test_learning_edit_saves_missing_heading_and_progress(tmp_path, monkeypatch, capsys):
    from scripts import learning_records

    path = tmp_path / "learning.md"
    path.write_bytes(b"# Learning\n\nold\n")
    monkeypatch.setattr(learning_records, "_target", lambda: path)
    assert learning_records.edit(_edit("old", "old\n" + NEW + "\n")) == 2
    assert f"put the result under `{HEADING}`; add that heading in the same edit if it is missing" in capsys.readouterr().out
    assert path.read_bytes() == b"# Learning\n\nold\n"
    assert learning_records.edit(_edit("old", "old\n" + HEADING + "\n" + NEW + "\n")) == 0
    assert capsys.readouterr().out.splitlines() == ["saved: Learning updated", "progress: 2031-05-05"]
    saved = path.read_bytes().decode()
    assert HEADING in saved and NEW in saved
    assert learning_records.edit(_edit("old", "old\n" + HEADING + "\n" + NEW + "\n")) == 0
    assert capsys.readouterr().out.splitlines() == ["unchanged: nothing to save"]
    assert path.read_text().count(HEADING) == path.read_text().count(NEW) == 1


def test_heading_only_judges_new_results_and_refuses_second_heading():
    from lib.learning_records import check_learning_change

    old = "# Learning\n- 2031-01-01 old dated bullet\n| A | B |\n"
    assert check_learning_change(old, old + "- 2031-01-02 ordinary dated bullet\n- ordinary edit\n") == []
    for new in (OLD, "- unknown | X | shown | me", "- 2031-99-01 | X | shown | me"):
        errors = check_learning_change(old, old + new + "\n")
        assert errors == [f"line 4: put the result under `{HEADING}`; add that heading in the same edit if it is missing"]
    assert check_learning_change(old, old + HEADING + "\n" + OLD + "\n") == []
    assert check_learning_change(old + HEADING + "\n" + OLD + "\n",
                                 old + HEADING + "\n" + OLD + "\n" + HEADING + "\n") == [
        "line 6: a second activity heading was added"]
    assert check_learning_change(old + HEADING + "\n" + OLD + "\n" + HEADING + "\n",
                                 old + HEADING + "\n" + OLD + "\n" + HEADING + "\n- ordinary\n") == []
    assert any("result" in reason for reason in check_learning_change(_text(), _text("- wrong | X | shown | me")))


def test_repeats_drop_only_inserted_parsed_results_and_keep_existing_position():
    from lib.learning_records import drop_repeated_results

    old = _text("anchor", OLD, "separator", "ordinary", "| A | B |")
    proposed = _text("anchor", OLD, OLD, "separator", OLD, "ordinary", "ordinary", "| A | B |", "| A | B |")
    assert drop_repeated_results(old, proposed) == _text("anchor", OLD, "separator", "ordinary", "ordinary",
                                                         "| A | B |", "| A | B |")
    proposed = _text("anchor", OLD, "new", "separator", "ordinary", "| A | B |")
    assert drop_repeated_results(old, proposed) == proposed
    proposed = _text("anchor", "- 2031-01-01 | X | surprise | me", OLD, "separator", "ordinary", "| A | B |")
    assert drop_repeated_results(old, proposed) == proposed
    proposed = _text("anchor", OLD, "marker", "separator", OLD, "ordinary", "| A | B |")
    assert drop_repeated_results(_text("anchor", "marker", "separator", OLD, "ordinary", "| A | B |"), proposed) == proposed.replace(OLD + "\nmarker", "marker")


def test_absolute_paths_are_private_but_ratios_references_and_urls_are_not():
    from lib.learning_records import check_learning_change

    old = _text("anchor")
    for value in ("/secret.txt", "/secret", r"C:\secret.txt", r"C:secret.txt", r"\\server\share\file",
                  "//server/share/file", "~/secret.txt"):
        assert any("privacy" in reason for reason in check_learning_change(old, old + f"- private {value}\n"))
    for value in ("7/8", "R1/S1.1", "and/or", "https://example.invalid/a/b", "https://example.invalid"):
        assert check_learning_change(old, old + f"- ordinary {value}\n") == []


def test_dated_result_missing_pipe_spaces_is_refused_with_shape(tmp_path, monkeypatch, capsys):
    from lib.learning_records import check_learning_change, parse_results
    from scripts import learning_records

    for row in ("- 2031-05-05 |Seed guide|shown|table", "- unknown|Seed guide|shown|table",
                "- 2031-05-05 | Seed guide|shown | table"):
        old = _text("anchor")
        new = _text("anchor", row)
        results, errors = parse_results(new)
        assert results == [] and errors[0][0] == 5
        assert "expected - DATE | subject | word | source" in errors[0][1]
        assert any("line 5" in reason and "expected" in reason for reason in check_learning_change(old, new))
    path = tmp_path / "learning.md"
    path.write_text(_text("anchor"))
    monkeypatch.setattr(learning_records, "_target", lambda: path)
    assert learning_records.edit(_edit("anchor", "anchor\n- 2031-05-05 |Seed guide|shown|table\n")) == 2
    assert "line 5" in capsys.readouterr().out and path.read_text() == _text("anchor")


def test_quoted_and_non_ascii_absolute_paths_are_refused():
    from lib.learning_records import check_learning_change

    old = _text("anchor")
    for value in ("`/secret.txt`", '"/secret.txt"', "'/secret.txt'", "“/秘密.txt”",
                  "/café/資料.txt", "`C:\\資料\\secret.txt`", '"\\\\server\\資料\\file"'):
        assert any("privacy" in reason for reason in check_learning_change(old, old + f"- private {value}\n"))
    for value in ("`7/8`", "'R1/S1.1'", '"and/or"', "`https://example.invalid/資料`"):
        assert check_learning_change(old, old + f"- ordinary {value}\n") == []


@pytest.mark.parametrize("newline", ["\n", "\r\n"])
def test_retry_first_heading_in_middle_preserves_bytes(tmp_path, monkeypatch, capsys, newline):
    from scripts import learning_records

    path = tmp_path / "learning.md"
    old = "# Learning\n\nbefore\nanchor\nmiddle\nafter\n\n## Other\nend\n".replace("\n", newline)
    path.write_bytes(old.encode())
    monkeypatch.setattr(learning_records, "_target", lambda: path)
    blocks = _edit("anchor\nmiddle", "anchor\n" + HEADING + "\n" + NEW + "\nmiddle\n")
    assert learning_records.edit(blocks) == 0
    saved = path.read_bytes()
    assert capsys.readouterr().out.splitlines() == ["saved: Learning updated", "progress: 2031-05-05"]
    assert learning_records.edit(blocks) == 0
    assert capsys.readouterr().out.splitlines() == ["unchanged: nothing to save"]
    assert path.read_bytes() == saved and saved.count(HEADING.encode()) == saved.count(NEW.encode()) == 1


def test_edit_rejects_damaged_text_like_catchup(tmp_path, monkeypatch, capsys):
    from scripts import learning_records

    path = tmp_path / "learning.md"
    original = _text("anchor")
    path.write_text(original)
    monkeypatch.setattr(learning_records, "_target", lambda: path)
    bad = _edit("anchor", "anchor\n- ????\n")
    assert learning_records.edit(bad) == 2
    assert "damaged" in capsys.readouterr().out
    assert path.read_text() == original
    input_path = tmp_path / "input"
    input_path.write_bytes(b"\xef\xbb\xbf" + _edit("anchor", "anchor\n- café\n").encode())
    monkeypatch.setattr(learning_records.sys, "argv", ["learning_records.py", "edit", "--input", str(input_path)])
    assert learning_records.main() == 0


def test_learning_edit_missing_twice_and_retry_after_uncertain(tmp_path, monkeypatch, capsys):
    from scripts import learning_records
    from lib import state_writer

    path = tmp_path / "learning.md"
    path.write_text(_text("anchor", "same", "same"), encoding="utf-8")
    monkeypatch.setattr(learning_records, "_target", lambda: path)
    before = path.read_bytes()
    assert learning_records.edit(_edit("missing", NEW + "\n")) == 2
    assert path.read_bytes() == before
    assert learning_records.edit(_edit("same", NEW + "\n")) == 2
    assert path.read_bytes() == before
    real = state_writer.write
    def uncertain(target, text, **kwargs):
        real(target, text, **kwargs)
        return state_writer.WriteResult(target, False, uncertain=True, middleware_log=["uncertain"])
    monkeypatch.setattr(state_writer, "write", uncertain)
    assert learning_records.edit(_edit("anchor", "anchor\n" + NEW + "\n")) == 3
    assert "uncertain" in capsys.readouterr().out
    monkeypatch.setattr(state_writer, "write", real)
    assert learning_records.edit(_edit("anchor", "anchor\n" + NEW + "\n")) == 0
    assert capsys.readouterr().out.splitlines() == ["unchanged: nothing to save"]
    assert path.read_text().count(NEW) == 1


def test_learning_edit_missing_file_and_real_handoff_refusal(tmp_path, monkeypatch, capsys):
    from scripts import learning_records
    import handoff

    path = tmp_path / "learning.md"
    monkeypatch.setattr(learning_records, "_target", lambda: path)
    assert learning_records.edit(_edit("anchor", NEW + "\n")) == 2
    assert not path.exists()
    path.write_text(_text("anchor"), encoding="utf-8")
    root = tmp_path / "install"
    (root / "state").mkdir(parents=True)
    (root / "state" / ".handoff.json").write_text('{"schema_version":1,"sealed_at":"2026-12-29T00:00:00Z",'
                                                  '"files":{},"owner_confirmed_sync":false,'
                                                  '"pending_run":"synthetic","host":"host"}')
    monkeypatch.setattr(handoff, "_PROJECT_ROOT", root)
    assert learning_records.edit(_edit("anchor", "anchor\n" + NEW + "\n")) == 2
    assert "finish or restart `brief` first" in capsys.readouterr().out


def test_cli_input_file_and_stdin(tmp_path, monkeypatch):
    import subprocess
    import sys
    from scripts import learning_records

    path = tmp_path / "learning.md"
    path.write_text(_text("anchor"), encoding="utf-8")
    input_path = tmp_path / "input.txt"
    input_path.write_text(_edit("anchor", "anchor\n" + NEW + "\n"), encoding="utf-8")
    monkeypatch.setattr(learning_records, "_target", lambda: path)
    monkeypatch.setattr(learning_records.sys, "argv", ["learning_records.py", "edit", "--input", str(input_path)])
    assert learning_records.main() == 0
    monkeypatch.setattr(learning_records.sys, "stdin", io.StringIO(_edit(NEW, NEW + "\n")))
    monkeypatch.setattr(learning_records.sys, "argv", ["learning_records.py", "edit"])
    assert learning_records.main() == 0
    assert subprocess.run([sys.executable, str(Path(learning_records.__file__)), "--help"],
                          capture_output=True).returncode == 0


def _garden():
    return """## Roadmaps
### R1 | Garden soil | active | 1
- Why: G-100. Stop guessing where water stands.
- Review: 2031-06-10
- Watch: soil probe; drainage kit
- Stage S1: First drainage test | G-101
- Stage S2: Plan the bed

| Step | Role | I can show | Proof | After | Use | Size | Cost |
|---|---|---|---|---|---|---|---|
| S1.1 | core | Two samples compared | Table with both times | - | LIB-1 ch. 4 | 3h | 40-60 EUR est |
| S1.2 | core | Result explained | One page, checked by a friend | S1.1 | LIB-2 m. 3 | 3h | 10-20 EUR est |
| S1.3 | optional | Kit compared | Same samples, both methods | - | - | 2h | 25-35 EUR est |
| S2.1 | core | Planting plan | Plan with drainage notes | S1.1, S1.2 | - | ? | ? |

- 2031-04-21 | Accepted | First stage only.
### R2 | Mapping | active | 2
- Stage S1: Map | G-102
| S1.1 | core | Mapping work | A map | - | - | 2h | - |
## Time and money
- Weekly: Mon 09:00-12:00
- Weekly: Tue 09:00-12:00
- Weekly: Wed 09:00-11:00
- Held: 2031-05-07 09:00-11:00 | R2
- Buffer: 15m
- Limit: 100 EUR | R1
"""


def _goals():
    return {"G-101": {"status": "active"}, "G-102": {"status": "active"}}


def test_parse_roadmap_fields_and_time_errors():
    from lib.learning_records import parse_roadmaps, parse_time
    roads, errors = parse_roadmaps(_garden())
    assert errors == []
    assert [(r.id, r.title, r.status, r.priority, r.line) for r in roads] == [
        ("R1", "Garden soil", "active", 1, 2), ("R2", "Mapping", "active", 2, 17)]
    road = roads[0]
    assert (road.why, road.review_date, road.watch_terms) == (
        "G-100. Stop guessing where water stands.", date(2031, 6, 10), ("soil probe", "drainage kit"))
    assert [(s.id, s.title, s.goal_id) for s in road.stages] == [
        ("S1", "First drainage test", "G-101"), ("S2", "Plan the bed", None)]
    assert [(s.id, s.size, s.line) for s in road.steps] == [
        ("S1.1", (180, 180), 11), ("S1.2", (180, 180), 12),
        ("S1.3", (120, 120), 13), ("S2.1", None, 14)]
    assert (road.dated_lines[0].date, road.dated_lines[0].kind, road.dated_lines[0].text) == (
        date(2031, 4, 21), "Accepted", "First stage only.")
    plan, errors = parse_time(_garden())
    assert not errors and plan.buffer == 15 and plan.limits == (("R1", 100, "EUR"),)
    assert [n for n, _ in parse_time("## Time and money\n- Weekly: Nope 09:00-11:00\n- Limit: ?\n")[1]] == [2, 3]
    assert parse_roadmaps("old notes")[0] == [] and parse_time("old notes")[1] == []


def test_roadmap_errors_and_older_faults_do_not_block_save():
    from lib.learning_records import check_learning_change, parse_roadmaps
    old = _garden()
    bad = old.replace("S1.1 | LIB-2", "S9.1 | LIB-2").replace("| 3h | 40-60", "| 3h | 40-60")
    assert any("missing" in reason for _, reason in parse_roadmaps(bad)[1])
    assert any("missing" in reason for reason in check_learning_change(old, bad))
    assert check_learning_change(bad, bad + "\n## Other\nolder edit\n") == []
    assert not check_learning_change(old, old.replace("Garden soil", "Garden soil revised"))
    assert any("disappear" in reason for reason in check_learning_change(old, old.replace("### R2 | Mapping | active | 2", "### R3 | Mapping | active | 2")))
    assert any("disappear" in reason for reason in check_learning_change(old, old.replace("| S1.3 | optional", "| S1.4 | optional")))


def test_week_fictional_numbers_and_dependencies():
    from lib.learning_records import parse_roadmaps, parse_time, plan_week
    roads = parse_roadmaps(_garden())[0]
    plan = parse_time(_garden())[0]
    week = plan_week(roads, plan, _goals(), date(2031, 5, 5), date(2031, 5, 7))
    assert (week.core_short, week.total_short) == (0, 120)
    assert [(b.roadmap, b.step) for b in week.blocks] == [("R1", "S1.1"), ("R1", "S1.2"), ("R2", "S1.1")]
    assert [(s.step, s.reason) for s in week.not_placed] == [("S1.3", "fits in no single window")]
    assert week.not_counted == []
    week = plan_week(roads, plan, _goals(), date(2031, 5, 5), date(2031, 5, 7),
                     busy=["2031-05-05 09:00-12:00"])
    assert (week.core_short, week.total_short) == (180, 300)


def test_week_no_fit_and_three_hour_gap_and_unknown_size():
    from lib.learning_records import parse_roadmaps, parse_time, plan_week
    roads = parse_roadmaps(_garden())[0]
    plan = parse_time(_garden().replace("09:00-12:00", "09:00-11:00").replace("- Held: 2031-05-07 09:00-11:00 | R2\n", ""))[0]
    week = plan_week(roads, plan, _goals(), date(2031, 5, 5), date(2031, 5, 7))
    assert (week.core_short, week.total_short) == (120, 240)
    assert [(s.roadmap, s.step, s.reason) for s in week.not_placed] == [
        ("R1", "S1.1", "fits in no single window"), ("R1", "S1.2", "after S1.1")]
    assert [(b.roadmap, b.step) for b in week.blocks] == [("R2", "S1.1"), ("R1", "S1.3")]
    plan = parse_time("## Time and money\n- Extra: 2031-05-05 09:00-12:00\n- Extra: 2031-05-06 09:00-12:00")[0]
    text = _garden().replace("3h | 40-60", "3h | 40-60").replace("| S1.3 | optional", "| S1.3 | optional")
    roads = parse_roadmaps(text)[0][:1]
    week = plan_week(roads, plan, _goals(), date(2031, 5, 5), date(2031, 5, 6),
                     busy=["2031-05-05 10:00-11:00", "2031-05-05 11:15-11:45", "2031-05-06 10:00-11:00"])
    assert week.core_short == 150 and [s.step for s in week.not_placed] == ["S1.1", "S1.2", "S1.3"]
    text = _garden().split("| S1.2 |")[0] + "\n## Other\n"
    roads = parse_roadmaps(text)[0][:1]
    plan = parse_time("## Time and money\n- Extra: 2031-05-05 09:00-10:00\n- Extra: 2031-05-06 09:00-10:00\n- Extra: 2031-05-07 09:00-10:00")[0]
    week = plan_week(roads, plan, _goals(), date(2031, 5, 5), date(2031, 5, 7))
    assert week.core_short == 0 and [s.step for s in week.not_placed] == ["S1.1"]


def test_money_running_totals_shared_paid_unknown_and_limit():
    from lib.learning_records import parse_roadmaps, parse_time, roadmap_cost
    roads = parse_roadmaps(_garden())[0]
    plan = parse_time(_garden())[0]
    cost = roadmap_cost(roads[0], plan)
    assert [(row.step, row.low, row.high) for row in cost.running] == [
        ("S1.1", 40, 60), ("S1.2", 50, 80), ("S1.3", 75, 115)]
    assert cost.held == ["S1.3"] and cost.currency == "EUR" and cost.limit == 100
    assert (cost.core_low, cost.core_high, cost.total_low, cost.total_high) == (50, 80, 75, 115)
    text = _garden().replace("10-20 EUR est", "15 EUR paid").replace("25-35 EUR est", "with S1.1")
    cost = roadmap_cost(parse_roadmaps(text)[0][0], plan)
    assert (cost.core_low, cost.core_high, cost.total_low, cost.total_high) == (55, 75, 55, 75)
    assert not cost.held and cost.incomplete and cost.unknown == ["S2.1"]
    cost = roadmap_cost(parse_roadmaps(_garden().replace("25-35 EUR est", "?"))[0][0], plan)
    assert cost.incomplete and set(cost.unknown) == {"S1.3", "S2.1"}


def test_next_proof_replacement_outside_waits_and_active_goals():
    from lib.learning_records import next_steps, parse_results, parse_roadmaps
    roads = parse_roadmaps(_garden())[0]
    rows = parse_results(_text("- 2031-05-05 | R1/S1.1 Two samples | shown | table"))[0]
    result = next_steps(roads, _goals(), rows, minutes=45)
    assert result.ready == [] and result.blocked == []
    assert ("R1", "S1.2", "after S1.1") in next_steps(roads, _goals(), []).blocked
    assert next_steps(roads, {"G-101": {"status": "parked"}}, [], minutes=45).ready == []
    roads = parse_roadmaps(_garden().replace("3h | 40-60", "40m | 40-60"))[0]
    assert next_steps(roads, _goals(), [], minutes=45).ready[0].id == "S1.1"
    assert next_steps(roads, _goals(), [], minutes=20).ready == []
    rows = parse_results(_text("- 2031-05-05 | R1/S1.1 Two samples | shown | table",
                               "- 2031-05-06 | R1/S1.1 Two samples | disputed | table"))[0]
    assert next_steps(roads, _goals(), rows).ready[0].id == "S1.1"
    roads = parse_roadmaps(_garden().replace("S1.1 | LIB-2", "outside: friend | LIB-2"))[0]
    assert ("R1", "S1.2", "outside: friend") in next_steps(roads, _goals(), []).blocked


def test_step_proof_whole_id_replacement_and_stage_closure():
    from lib.learning_records import next_steps, parse_results, parse_roadmaps
    text = _garden().replace("3h | 40-60", "40m | 40-60")
    roads = parse_roadmaps(text)[0]
    def result(*rows):
        return parse_results(_text(*rows))[0]
    rows = result("- 2031-05-05 | R1/S1.10 Other | shown | table")
    assert next_steps(roads, _goals(), rows).ready[0].id == "S1.1"
    rows = result("- 2031-05-05 | R1/S1.1 First | shown | table",
                  "- 2031-05-06 | R1/S1.2 Second | shown | table")
    assert next_steps(roads, _goals(), rows).close == [("R1", "S1")]
    rows = result("- 2031-05-05 | R1/S1.1 First | accepted | table")
    assert not any(step.roadmap == "R1" and step.id == "S1.1" for step in next_steps(roads, _goals(), rows).ready)
    roads = parse_roadmaps(text.replace("S1.1 | core", "S1.1 | replaced by S1.4").replace(
        "| S1.3 | optional", "| S1.4 | core | New proof | Table | - | - | 40m | - |\n| S1.3 | optional"))[0]
    assert next_steps(roads, _goals(), []).blocked == [("R1", "S1.2", "after S1.4")]


def test_order_dates_held_conflict_dst_and_extra():
    from zoneinfo import ZoneInfo
    from lib.learning_records import next_steps, parse_roadmaps, parse_time, plan_week
    roads = parse_roadmaps(_garden().replace("| S1.3 | optional", "| S1.3 | optional"))[0]
    goals = _goals()
    goals["G-101"]["target_date"] = date(2031, 5, 12)
    assert next_steps(roads, goals, [], today=date(2031, 5, 5)).ready[0].id == "S1.1"
    plan = parse_time("## Time and money\n- Weekly: Sun 00:30-03:30\n- Extra: 2031-05-11 09:00-11:00\n- Not free: 2031-05-12\n- Held: 2031-05-11 09:00-10:00 | R2")[0]
    week = plan_week(roads, plan, _goals(), date(2031, 5, 11), date(2031, 5, 11),
                     busy=["2031-05-11 09:30-10:30"])
    assert week.conflicts and "nothing moves" in week.conflicts[0]
    for day, shortage in ((date(2031, 3, 9), 240), (date(2031, 11, 2), 120)):
        plan = parse_time("## Time and money\n- Weekly: Sun 00:30-03:30")[0]
        week = plan_week(roads[:1], plan, _goals(), day, day, zone=ZoneInfo("America/New_York"))
        assert week.core_short == shortage
    assert "America/New_York" == week.zone


def test_cli_roadmap_commands_are_read_only_and_register_library(tmp_path, monkeypatch, capsys):
    from scripts import learning_records
    path = tmp_path / "learning.md"
    path.write_text(_garden())
    monkeypatch.setattr(learning_records, "_target", lambda: path)
    before = path.read_bytes()
    assert learning_records.main(["check"]) == 0
    assert "no roadmap errors" in capsys.readouterr().out
    (tmp_path / "learning_library.md").write_text("## Items\n| ID | Kind | Title | By | Topic | Status |\n")
    assert learning_records.main(["check"]) == 0
    output = capsys.readouterr().out
    assert "missing library link LIB-1" in output and "missing library link LIB-2" in output
    assert learning_records.main(["next", "--minutes", "45"]) == 0
    assert "ready: none" in capsys.readouterr().out
    assert learning_records.main(["cost", "R1"]) == 0
    assert "75-115 EUR" in capsys.readouterr().out
    assert learning_records.main(["week", "--from", "2031-05-05", "--to", "2031-05-07"]) == 0
    assert "Work time not visible" in capsys.readouterr().out
    assert learning_records.main(["find", "--page", "1", "soil"]) == 0
    capsys.readouterr()
    assert path.read_bytes() == before


def test_unknown_size_outside_wait_overlap_and_four_pieces():
    from lib.learning_records import parse_roadmaps, parse_time, plan_week
    roads = parse_roadmaps(_garden().replace("3h | 40-60", "? | 40-60").replace(
        "S1.1 | LIB-2", "outside: friend | LIB-2"))[0][:1]
    plan = parse_time("## Time and money\n- Extra: 2031-05-05 09:00-11:00\n- Extra: 2031-05-05 10:00-12:00")[0]
    week = plan_week(roads, plan, _goals(), date(2031, 5, 5), date(2031, 5, 5))
    assert week.not_counted == [("R1", "S1.1", "unknown size"), ("R1", "S1.2", "outside: friend")]
    assert week.core_short == 0
    text = """## Roadmaps
### R1 | Four | active | 1
- Stage S1: Four | G-101
| S1.1 | core | One | A | - | - | 1h | - |
| S1.2 | core | Two | B | S1.1 | - | 1h | - |
| S1.3 | core | Three | C | S1.2 | - | 1h | - |
| S1.4 | optional | Four | D | - | - | 1h | - |
"""
    roads = parse_roadmaps(text)[0]
    plan = parse_time("## Time and money\n- Extra: 2031-05-05 09:00-10:00\n- Extra: 2031-05-06 09:00-11:00\n- Extra: 2031-05-07 09:00-10:00")[0]
    week = plan_week(roads, plan, _goals(), date(2031, 5, 5), date(2031, 5, 7))
    assert [(b.step, b.start.hour) for b in week.blocks] == [("S1.1", 9), ("S1.2", 9), ("S1.3", 10), ("S1.4", 9)]


def test_u27_all_roadmap_errors_keep_line_numbers_and_other_roadmaps():
    from lib.learning_records import parse_roadmaps, parse_time
    text = _garden().replace("S1.1 | LIB-2", "S1.2 | LIB-2")
    text = text.replace("| S1.3 | optional", "| S1.1 | optional")
    text = text.replace("| S1.2 | core", "| S1.2 | invented")
    text = text.replace("### R2 | Mapping | active | 2", "### R1 | Mapping | active | 2")
    text = text.replace("A map | - | - | 2h", "A map | - | - | broken")
    roads, errors = parse_roadmaps(text)
    assert len(roads) == 2
    assert {reason for _, reason in errors} >= {"duplicate roadmap ID", "duplicate roadmap step ID",
                                                "unknown roadmap step role", "unreadable roadmap step size"}
    assert all(isinstance(line, int) for line, _ in errors)
    loop = _garden().replace("S1.1 | LIB-2", "S1.2 | LIB-2").replace(
        "| - | LIB-1", "| S1.2 | LIB-1")
    assert any("loop" in reason for _, reason in parse_roadmaps(loop)[1])
    _, errors = parse_time("## Time and money\n- Weekly: Nope 09:00-11:00\n- Limit: ?\n")
    assert [line for line, _ in errors] == [2, 3]


def test_u33_extra_not_free_overlap_and_real_elapsed():
    from lib.learning_records import parse_roadmaps, parse_time, plan_week
    roads = parse_roadmaps(_garden())[0][:1]
    plan = parse_time("""## Time and money
- Weekly: Mon 09:00-12:00
- Extra: 2031-05-05 09:00-10:00
- Not free: 2031-05-06
- Extra: 2031-05-06 09:00-12:00
- Extra: 2031-05-07 09:00-11:00
- Extra: 2031-05-07 10:00-12:00
""")[0]
    week = plan_week(roads, plan, _goals(), date(2031, 5, 5), date(2031, 5, 7))
    assert (week.core_short, week.total_short) == (120, 240)
    assert [(b.step, b.start.day, b.start.hour) for b in week.blocks] == [("S1.1", 7, 9)]


def test_u34_held_for_paused_roadmap_is_available_to_others():
    from lib.learning_records import parse_roadmaps, parse_time, plan_week
    roads = parse_roadmaps(_garden().replace("Mapping | active", "Mapping | paused"))[0]
    plan = parse_time(_garden())[0]
    week = plan_week(roads, plan, _goals(), date(2031, 5, 5), date(2031, 5, 7))
    assert (week.core_short, week.total_short) == (0, 0)
    assert [(b.roadmap, b.step) for b in week.blocks] == [("R1", "S1.1"), ("R1", "S1.2"), ("R1", "S1.3")]


def test_u35_u36_order_dates_prerequisite_and_stable_limit():
    from lib.learning_records import next_steps, parse_roadmaps
    text = """## Roadmaps
### R1 | Order | active | 1
- Stage S1: Order | G-101
| S1.1 | optional | Optional | Proof | - | - | 1m | - |
| S1.2 | core | Two | Proof | - | - | 40m | - |
| S1.3 | core | Three | Proof | S1.2 | - | 40m | - |
| S1.4 | core | Four | Proof | - | - | 40m | - |
| S1.5 | core | Five | Proof | - | - | 40m | - |
### R2 | Date | active | 2
- Stage S1: Date | G-102
| S1.1 | core | Dated | Proof | R1/S1.2 | - | 40m | - |
"""
    roads = parse_roadmaps(text)[0]
    goals = _goals()
    goals["G-102"]["target_date"] = date(2031, 5, 7)
    result = next_steps(roads, goals, [], today=date(2031, 5, 5))
    assert [(s.roadmap, s.id) for s in result.ready] == [("R1", "S1.2"), ("R1", "S1.4"), ("R1", "S1.5")]
    assert next_steps(roads, goals, [], minutes=20, today=date(2031, 5, 5)).ready[0].id == "S1.1"
    assert len(next_steps(roads, goals, [], today=date(2031, 5, 5)).ready) == 3


def test_u37_currency_core_limit_and_paid_replaces_estimate():
    from lib.learning_records import parse_roadmaps, parse_time, roadmap_cost
    roads, errors = parse_roadmaps(_garden().replace("10-20 EUR est", "10-20 USD est")) 
    assert any("two currencies" in reason for _, reason in errors)
    plan = parse_time(_garden().replace("100 EUR", "30 EUR"))[0]
    cost = roadmap_cost(roads[0], plan)
    assert cost.core_high == 0 and cost.error
    roads, _ = parse_roadmaps(_garden())
    cost = roadmap_cost(roads[0], plan)
    assert cost.core_high == 80 and cost.held == ["S1.3"]
    roads = parse_roadmaps(_garden().replace("40-60 EUR est", "50 EUR paid"))[0]
    cost = roadmap_cost(roads[0], parse_time(_garden())[0])
    assert (cost.core_low, cost.core_high) == (60, 70)


def test_u39_u40_u41_u42_proof_correction_replacement_and_shared_ids():
    from lib.learning_records import next_steps, parse_results, parse_roadmaps
    text = _garden().replace("3h | 40-60", "40m | 40-60")
    roads = parse_roadmaps(text)[0]
    rows = parse_results(_text("- 2031-05-05 | R1/S1.1 R2/S1.1 Trial 7/8 | shown | table"))[0]
    result = next_steps(roads, _goals(), rows)
    assert ("R1", "S1.2", "after S1.1") not in result.blocked
    assert not any(s.roadmap == "R1" and s.id == "S1.1" for s in result.ready)
    assert not any(s.roadmap == "R2" and s.id == "S1.1" for s in result.ready)
    rows = parse_results(_text("- 2031-05-05 | R1/S1.1 R2/S1.1 Trial 7/8 | shown | table",
                               "- 2031-05-06 | R1/S1.1 R2/S1.1 Trial 7/8 | disputed | table"))[0]
    assert next_steps(roads, _goals(), rows).ready[0].id == "S1.1"
    rows = parse_results(_text("- 2031-05-05 | R1/S1.2 Work | sent | me"))[0]
    assert ("R1", "S1.2", "after S1.1") in next_steps(roads, _goals(), rows).blocked
    rows = parse_results(_text("- 2031-05-05 | R1/S1.1 Skill | shown | me",
                               "- 2031-05-06 | R1/S1.2 Work | accepted | friend"))[0]
    assert next_steps(roads, _goals(), rows).close == [("R1", "S1")]
    changed = text.replace("S1.1 | core", "S1.1 | replaced by S1.4").replace(
        "| S1.3 | optional", "| S1.4 | replaced by S1.5 | New | Proof | - | - | 40m | - |\n"
        "| S1.5 | core | Newest | Proof | - | - | 40m | - |\n| S1.3 | optional")
    roads = parse_roadmaps(changed)[0]
    assert ("R1", "S1.2", "after S1.5") in next_steps(roads, _goals(), []).blocked


def test_u45_parked_goal_hides_steps_and_names_missing_roadmap_change(tmp_path, monkeypatch, capsys):
    from lib.learning_records import next_steps, parse_roadmaps
    from scripts import learning_records
    goals = _goals()
    goals["G-101"]["status"] = "parked"
    result = next_steps(parse_roadmaps(_garden())[0], goals, [])
    assert result.ready[0].roadmap == "R2"
    assert "roadmap still active" in result.warnings[0]
    path = tmp_path / "learning.md"
    path.write_text(_garden())
    (tmp_path / "goals.md").write_text("---\ngoals:\n  - id: G-101\n    status: parked\n---\n")
    monkeypatch.setattr(learning_records, "_target", lambda: path)
    assert learning_records.main(["next"]) == 0
    assert "roadmap still active" in capsys.readouterr().out


def test_u47_cli_reads_during_catchup_and_loss_refusal(tmp_path, monkeypatch, capsys):
    from scripts import learning_records
    from lib.learning_records import check_learning_change
    path = tmp_path / "learning.md"
    path.write_text(_garden())
    monkeypatch.setattr(learning_records, "_target", lambda: path)
    monkeypatch.setattr(learning_records, "_pending", lambda: True)
    assert learning_records.main(["next"]) == 0
    assert learning_records.main(["week", "--from", "2031-05-05", "--to", "2031-05-07"]) == 0
    assert learning_records.main(["cost", "R1"]) == 0
    assert learning_records.main(["check"]) == 0
    capsys.readouterr()
    old = _text(OLD, NEW, "- 2031-05-06 | Other | produced | me")
    assert "more than one result line disappeared" in check_learning_change(old, _text(OLD))


def test_cli_week_busy_buffer_dst_held_and_finish_lines(tmp_path, monkeypatch, capsys):
    from zoneinfo import ZoneInfo
    from lib import calendar_time
    from scripts import learning_records
    path = tmp_path / "learning.md"
    path.write_text(_garden())
    (tmp_path / "goals.md").write_text("---\ngoals:\n  - id: G-101\n    status: active\n  - id: G-102\n    status: active\n---\n")
    monkeypatch.setattr(learning_records, "_target", lambda: path)
    assert learning_records.main(["week", "--from", "2031-05-05", "--to", "2031-05-07",
                                  "--busy", "2031-05-05 10:00-10:30", "--busy", "2031-05-07 09:00-10:00"]) == 0
    out = capsys.readouterr().out
    assert "time zone used: UTC; Work time not visible; tentative" in out
    assert "conflict: held time R2" in out and "nothing moves" in out
    assert "short core: 2h 15m; short all: 4h 15m" in out
    assert "not placed: R1/S1.2" in out
    assert "Two samples compared | Table with both times" in out
    path.write_text(_garden().replace("- Buffer: 15m", "- Buffer: 15m"))
    for day, shortage in ((date(2031, 3, 9), 240), (date(2031, 11, 2), 120)):
        path.write_text(_garden().split("## Time and money")[0] + "## Time and money\n- Weekly: Sun 00:30-03:30\n")
        (tmp_path / "goals.md").write_text("---\ngoals:\n  - id: G-101\n    status: active\n---\n")
        monkeypatch.setattr(calendar_time, "owner_zone", lambda: ZoneInfo("America/New_York"))
        assert learning_records.main(["week", "--from", day.isoformat(), "--to", day.isoformat()]) == 0
        out = capsys.readouterr().out
        assert f"short core: {shortage // 60}h" in out and "time zone used: America/New_York" in out
    path.write_text(_garden())
    assert learning_records.main(["next"]) == 0
    assert "ready: R1/S1.1 Two samples compared | Table with both times" in capsys.readouterr().out
    assert learning_records.main(["cost", "R1"]) == 0
    assert "S1.3: 75-115 EUR" in capsys.readouterr().out


def test_u28_later_question_does_not_block_current_stage():
    from lib.learning_records import next_steps, parse_roadmaps
    roads = parse_roadmaps(_garden().replace("S1.1, S1.2 | - | ?", "outside: friend | - | ?"))[0]
    assert not any(road == "R1" and step == "S2.1" for road, step, _ in next_steps(roads, _goals(), []).blocked)
    assert ("R1", "S1.2", "after S1.1") in next_steps(roads, _goals(), []).blocked


def test_u39_u41_amount_correction_and_independent_proof_counts():
    from lib.learning_records import judge_step, latest_amount, parse_results
    from scripts import learning_records
    rows = ["- 2031-05-05 | Book | partial | me | 40 pages",
            "- 2031-05-06 | Book | partial | me | 60 pages",
            "- 2031-05-07 | Book | partial | me | 60 pages",
            "- 2031-05-08 | Book | partial | me | correction: 55 pages"]
    assert latest_amount(parse_results(_text(*rows))[0], "Book") == 55
    assert learning_records._new_progress(_text(*rows[:-1]), _text(*rows)) is None
    assert learning_records._new_progress(_text(rows[-1]), _text(rows[-1].replace("me |", "me; certificate |"))) is None
    assert judge_step("75% on each of two sets", [(7, 8), (5, 8)]) == "partial"
    assert judge_step("75% on each of two sets", [(6, 8), (6, 8)]) == "shown"
    assert judge_step("75%", [(7, 8)]) == "shown"
    assert judge_step("90%", [(7, 8)]) == "partial"
    assert judge_step("75%", [(7, None), (0, 0)]) == "unknown"


def test_next_access_end_is_shown_and_inherited_by_prerequisites(tmp_path, monkeypatch, capsys):
    from lib.learning_records import next_steps, parse_roadmaps, parse_time, plan_week
    from scripts import learning_records
    path = tmp_path / "learning.md"
    text = _garden().replace("Garden soil | active | 1", "Garden soil | active | 2").replace(
        "Mapping | active | 2", "Mapping | active | 1")
    path.write_text(text)
    (tmp_path / "goals.md").write_text("---\ngoals:\n  - id: G-101\n    status: active\n  - id: G-102\n    status: active\n---\n")
    library = """## Items
| ID | Kind | Title | By | Topic | Status |
| LIB-1 | book | One | Me | Soil | - |
| LIB-2 | book | Two | Me | Soil | - |
## Copies
| Item | Form | Place | Got | Access | Checked |
| LIB-1 | e-book | shelf | bought | until 2031-05-20 | 2031-05-01 |
| LIB-2 | e-book | shelf | bought | until 2031-05-09 | 2031-05-01 |
"""
    (tmp_path / "learning_library.md").write_text(library)
    monkeypatch.setattr(learning_records, "_target", lambda: path)
    roads = parse_roadmaps(text)[0]
    assert [s.roadmap for s in next_steps(roads, _goals(), [], today=date(2031, 5, 5)).ready] == ["R2", "R1", "R1"]
    result = next_steps(roads, _goals(), [], today=date(2031, 5, 5), library=library)
    assert [s.roadmap for s in result.ready] == ["R1", "R2", "R1"]
    assert result.access == [("R1/S1.1", "LIB-1", date(2031, 5, 20))]
    plan = parse_time("## Time and money\n- Extra: 2031-05-05 09:00-12:00")[0]
    week = plan_week(roads, plan, _goals(), date(2031, 5, 5), date(2031, 5, 5),
                     today=date(2031, 5, 5), library=library)
    assert [(b.roadmap, b.step) for b in week.blocks] == [("R1", "S1.1")]
    assert learning_records.main(["next"]) == 0
    assert "access ends: LIB-1 2031-05-20" in capsys.readouterr().out
    assert learning_records.main(["check"]) == 0
    assert "missing library link" not in capsys.readouterr().out


def _guidance_edit(tmp_path, monkeypatch, text, old, new):
    from scripts import learning_records
    path = tmp_path / "learning.md"
    path.write_text(text)
    monkeypatch.setattr(learning_records, "_target", lambda: path)
    return learning_records.edit(_edit(old, new))


def test_edit_guidance_all_core_steps_met_and_next_stage(tmp_path, monkeypatch, capsys):
    old = _garden() + "\n" + HEADING + "\n- 2031-05-05 | R1/S1.1 First | shown | table\n"
    row = "- 2031-05-06 | R1/S1.2 Second | shown | table"
    assert _guidance_edit(tmp_path, monkeypatch, old, "- 2031-05-05 | R1/S1.1 First | shown | table",
                          "- 2031-05-05 | R1/S1.1 First | shown | table\n" + row) == 0
    out = capsys.readouterr().out
    assert out.index("saved:") < out.index('All core steps of R1/S1 are met. Say so once and offer the next stage "Plan the bed" with a target date. Close nothing.')


def test_edit_guidance_wait_on_step_or_dependent(tmp_path, monkeypatch, capsys):
    old = _garden().replace("S1.1 | LIB-2", "S1.1, outside: friend | LIB-2") + "\n" + HEADING + "\nanchor\n"
    row = "- 2031-05-05 | R1/S1.1 First | accepted | table"
    assert _guidance_edit(tmp_path, monkeypatch, old, "anchor", "anchor\n" + row) == 0
    out = capsys.readouterr().out
    assert 'The wait "outside: friend" on R1/S1.2 is over: remove it from After in a second edit.' in out


def test_edit_guidance_second_standing_line_and_established_partial(tmp_path, monkeypatch, capsys):
    old = _garden() + "\n" + HEADING + "\n- 2031-05-05 | R1/S1.1 First | shown | table\n"
    row = "- 2031-05-06 | R1/S1.1 Second | shown | table"
    assert _guidance_edit(tmp_path, monkeypatch, old, "- 2031-05-05 | R1/S1.1 First | shown | table",
                          "- 2031-05-05 | R1/S1.1 First | shown | table\n" + row) == 0
    assert 'R1/S1.1 already has a result. A new total or a dispute changes the old line (put the old word in the note); only a new attempt is a new line, with "attempt 2" in its subject.' in capsys.readouterr().out
    old = _garden() + "\n" + HEADING + "\n- 2031-05-05 | R1/S1.1 First | finished | table\n"
    assert _guidance_edit(tmp_path, monkeypatch, old, "- 2031-05-05 | R1/S1.1 First | finished | table",
                          "- 2031-05-05 | R1/S1.1 First | partial | table") == 2
    assert "This would replace an established result" in capsys.readouterr().out


def test_edit_guidance_new_roadmap_without_goal_and_no_extra_writes(tmp_path, monkeypatch, capsys):
    old = "## Roadmaps\nanchor\n## Other\n"
    new = "### R2 | Mapping | active | 2\n- Stage S1: Mapping\n| S1.1 | core | Map | Proof | - | - | 1h | - |"
    assert _guidance_edit(tmp_path, monkeypatch, old, "anchor", "anchor\n" + new + "\n") == 0
    out = capsys.readouterr().out
    assert "Stage S1 of R2 has no Goal: create it with goals_writer.py --create, then add its ID to the stage line." in out
    assert "saved:" in out and out.count("saved:") == 1
    assert (tmp_path / "learning.md").read_text().count("### R2") == 1


def test_learning_damage_boundaries_and_guidance_branches(tmp_path, monkeypatch, capsys):
    from lib.learning_records import _day, _duration, _named_steps, edit_guidance, parse_results, parse_roadmaps, parse_time, read_goals
    assert _day("2031-99-01") is None and _duration("3-2h") is None
    assert read_goals("bad") is None and read_goals("---\nbad") is None
    assert read_goals("---\ngoals: [\n---") is None and read_goals("---\ngoals: {}\n---") is None
    assert read_goals("---\ngoals:\n - nope\n - id: G-1\n---") == {"G-1": {"id": "G-1"}}
    text = """## Roadmaps
### broken
ignore
### R1 | Bad | surprise | 1
- Stage broken
- Stage S1: Good | G-101
- Stage S1: Duplicate | G-101
- Source: outline
- Stop if: no value
- Review: bad
- 2031-99-01 | Changed | bad
| broken |
| S1.1 | core |  | Proof | - | - | 1h | - |
| S1.2 | core | Title | Proof | bad | - | 1h | - |
| S1.3 | core | Title | Proof | - | - | 1h | 60-40 EUR est |
| S1.4 | core | Title | Proof | - | - | 1h | with S9.1 |
| S1.5 | replaced by S9.1 | Title | Proof | - | - | 1h | - |
| S2.1 | core | Title | Proof | - | - | 1h | - |
### R2 | Good | active | 2
- Stage S1: Good | G-102
| S1.1 | core | Good | Proof | - | - | 1h | - |
"""
    roads, errors = parse_roadmaps(text)
    assert len(roads) == 2 and len(errors) >= 10
    assert roads[1].steps[0].title == "Good"
    assert not _named_steps(parse_results(_text("- 2031-05-05 | Plain | shown | me"))[0][0], roads)
    assert edit_guidance("", _garden()) == []
    for bad in ("- Buffer: 1-2h", "- Held: 2031-05-05 09:00-10:00", "- Not free: bad",
                "- Extra: 2031-05-05 25:00-26:00", "- Weekly: Nope 09:00-10:00"):
        assert parse_time("## Time and money\n" + bad)[1]


def test_learning_retry_damage_and_header_branches():
    from lib.learning_records import retry_heading_edits, with_updated_date
    assert retry_heading_edits("anchor", "not a block") is None
    assert retry_heading_edits("anchor", _edit("", NEW)) is None
    assert retry_heading_edits("same\nsame", _edit("same", "same")) is None
    assert retry_heading_edits("anchor", _edit("anchor", "new")) is None
    assert retry_heading_edits("anchor", _edit("anchor", HEADING + "\n" + NEW)) is None
    assert retry_heading_edits("anchor", _edit("anchor\nmiddle", "anchor\n" + HEADING + "\n- bad\nmiddle")) is None
    assert with_updated_date("---\nother: yes\n---\nbody", date(2031, 5, 5)).startswith("---\nother: yes\nlast_updated:")
    assert with_updated_date("---\nlast_updated: old\n---\nbody", date(2031, 5, 5)).endswith("body")
    for text in ("---\nno end", "---\nlast_updated: a\nlast_updated: b\n---"):
        with pytest.raises(ValueError, match="frontmatter|last_updated"):
            with_updated_date(text, date(2031, 5, 5))


def test_learning_cli_refusals_and_unavailable_outputs(tmp_path, monkeypatch, capsys):
    from scripts import learning_records
    path = tmp_path / "learning.md"
    path.write_text(_garden())
    monkeypatch.setattr(learning_records, "_target", lambda: path)
    assert learning_records.main(["next", "--minutes", "0"]) == 2
    assert "positive" in capsys.readouterr().out
    assert learning_records.main(["cost", "R9"]) == 2
    assert "not found" in capsys.readouterr().out
    assert learning_records.main(["week", "--from", "bad", "--to", "2031-05-05"]) == 2
    assert "valid dates" in capsys.readouterr().out
    assert learning_records.main(["week", "--from", "2031-05-06", "--to", "2031-05-05"]) == 2
    capsys.readouterr()
    path.write_text(_garden().replace("10-20 EUR est", "10-20 USD est"))
    assert learning_records.main(["cost", "R1"]) == 0
    assert "no total" in capsys.readouterr().out
    path.write_text(_garden().replace("100 EUR", "30 EUR").replace("25-35 EUR est", "?"))
    assert learning_records.main(["cost", "R1"]) == 0
    out = capsys.readouterr().out
    assert "total incomplete" in out and "core work alone" in out
    path.write_text(_garden().replace("2h | 25-35", "bad | 25-35"))
    assert learning_records.main(["cost", "R1"]) == 0
    assert "unreadable roadmap rows" in capsys.readouterr().out


def test_learning_scheduler_damage_and_dependency_edges():
    from lib.learning_records import plan_week
    roads, plan = _review_plan(_garden().replace("S1.1 | LIB-2", "R9/S1.1 | LIB-2"))
    week = plan_week(roads, plan, _goals(), date(2031, 5, 5), date(2031, 5, 7), busy=["bad"])
    assert "unreadable busy time" in week.conflicts
    assert any("missing step" in row.reason for row in week.not_placed)
    roads, plan = _review_plan(_garden() + "\n- Held: 2031-05-05 09:00-10:00 | other\n")
    week = plan_week(roads, plan, _goals(), date(2031, 5, 5), date(2031, 5, 7))
    assert week.core_short >= 0


def test_learning_real_refusals_and_damage_keep_bytes(tmp_path, monkeypatch, capsys):
    from scripts import learning_records
    from lib import state_writer
    path = tmp_path / "learning.md"
    path.write_text(_text("anchor"))
    monkeypatch.setattr(learning_records, "_target", lambda: path)
    original = path.read_bytes()
    real = state_writer.write
    monkeypatch.setattr(state_writer, "write", lambda *a, **k: state_writer.WriteResult(path, False, middleware_log=["refused"]))
    assert learning_records.edit(_edit("anchor", "anchor\n" + NEW)) == 2
    assert "refused" in capsys.readouterr().out and path.read_bytes() == original
    monkeypatch.setattr(state_writer, "write", real)
    def conflict(*a, **k):
        raise state_writer.StateWriteConflict("Catch-up pending")
    monkeypatch.setattr(state_writer, "write", conflict)
    assert learning_records.edit(_edit("anchor", "anchor\n" + NEW)) == 2
    assert "finish or restart" in capsys.readouterr().out
    monkeypatch.setattr(state_writer, "write", lambda *a, **k: (_ for _ in ()).throw(OSError("disk")))
    assert learning_records.edit(_edit("anchor", "anchor\n" + NEW)) == 3
    assert "disk" in capsys.readouterr().out
    monkeypatch.setattr(state_writer, "write", real)
    assert learning_records.main(["edit", "--input", str(tmp_path / "missing")]) == 2
    assert "refused" in capsys.readouterr().out
    path.write_text(_text("anchor"))
    assert learning_records.edit(_edit("anchor", "anchor\n- 2031-99-01 | broken | shown | me")) == 2
    assert "invalid result date" in capsys.readouterr().out


def test_learning_guidance_noop_and_dependency_edges():
    from lib.learning_records import _depends_on, edit_guidance, parse_roadmaps
    roads = parse_roadmaps(_garden())[0]
    assert _depends_on(roads, "R1/S1.2", "R1/S1.1")
    assert not _depends_on(roads, "R1/S1.2", "R1/S1.9")
    assert not _depends_on(roads, "R9/S1.1", "R1/S1.1")
    assert not _depends_on(roads, "R1/S1.2", "R1/S1.2", {"R1/S1.2"})
    old = _garden() + "\n" + HEADING + "\n- 2031-05-05 | R1/S1.1 First | shown | me\n"
    new = old + "- 2031-05-06 | R1/S1.1 attempt 2 | shown | me\n"
    assert edit_guidance(old, new) == []


_ROADMAP_EXAMPLE = """## Roadmaps

### R1 | Garden soil | active | 1
- Why: G-100. Stop guessing where water stands.
- Source: Garden course outline, version 2, seen 2031-04-20
- Stop if: the first test tells me nothing new
- Review: 2031-06-10
- Watch: soil probe; drainage kit
- Stage S1: First drainage test | G-101
- Stage S2: Plan the bed

| Step | Role | I can show | Proof | After | Use | Size | Cost |
|---|---|---|---|---|---|---|---|
| S1.1 | core | Two samples compared | Table with both times | - | LIB-1 ch. 4 | 3h | 40-60 EUR est |
| S1.2 | core | Result explained | One page, checked by a friend | S1.1 | LIB-2 m. 3 | 3h | 10-20 EUR est |
| S1.3 | optional | Kit compared | Same samples, both methods | - | - | 2h | 25-35 EUR est |
| S2.1 | core | Planting plan | Plan with drainage notes | S1.1, S1.2 | - | ? | ? |

- 2031-04-21 | Accepted | First stage only.
- 2031-05-02 | Declined | Probe upgrade. Costs more and changes nothing.
"""


def _save_surface(surface, tmp_path, monkeypatch, catchup_workspace, old, new, capsys):
    from scripts import learning_records
    if surface == "edit":
        path = tmp_path / "learning.md"
        path.write_text(old)
        monkeypatch.setattr(learning_records, "_target", lambda: path)
        draft = tmp_path / "draft.md"
        draft.write_text(_edit(old.rstrip("\n"), new.rstrip("\n") + "\n"))
        code = learning_records.main(["edit", "--input", str(draft)])
        return code == 0, capsys.readouterr().out, path.read_text()
    from lib import catchup
    root, _ = catchup_workspace
    registry = Path(catchup.__file__).resolve().parents[2] / "config" / "state_registry.yaml"
    (root / "config" / "state_registry.yaml").write_bytes(registry.read_bytes())
    path = root / "state" / "learning.md"
    path.write_text(old)
    run = getattr(catchup, "_save_test_run", None)
    if run is None:
        run = catchup.start()
        assert run["outcome"] == "ready", run
        monkeypatch.setattr(catchup, "_save_test_run", run, raising=False)
    draft = Path(run["run_dir"]) / "draft.md"
    draft.write_text(new)
    result = catchup.write(run_id=run["run_id"], target="state/learning.md",
                           expected_revision=catchup._observe(root)[1].get("state/learning.md"), input_path=str(draft))
    return result["outcome"] == "saved", result.get("reason", ""), path.read_text()


@pytest.mark.parametrize("surface", ["edit", "catchup"])
def test_save_01_verbatim_roadmap_history_is_not_a_result(surface, tmp_path, monkeypatch, catchup_workspace, capsys):
    old = "# Learning\n\n## Roadmaps\nanchor\n"
    new = "# Learning\n\n" + _ROADMAP_EXAMPLE
    ok, output, saved = _save_surface(surface, tmp_path, monkeypatch, catchup_workspace, old, new, capsys)
    assert ok, output
    assert _ROADMAP_EXAMPLE in saved
    new = saved + "- 2031-05-03 | Changed | New outline.\n"
    ok, output, saved = _save_surface(surface, tmp_path, monkeypatch, catchup_workspace, saved, new, capsys)
    assert ok, output
    assert "Changed | New outline" in saved


@pytest.mark.parametrize("surface", ["edit", "catchup"])
@pytest.mark.parametrize("word", ["shown", "finished", "accepted"])
def test_save_02_established_result_requires_corrected(surface, word, tmp_path, monkeypatch, catchup_workspace, capsys):
    old = _text(f"- 2031-05-05 | R1/S1.1 Trial | {word} | me")
    new = old.replace(f"| {word} |", "| partial |")
    ok, output, saved = _save_surface(surface, tmp_path, monkeypatch, catchup_workspace, old, new, capsys)
    assert not ok and "This would replace an established result" in output and saved == old
    new = old.replace(f"| {word} | me", "| partial | me | corrected")
    ok, output, saved = _save_surface(surface, tmp_path, monkeypatch, catchup_workspace, old, new, capsys)
    assert ok, output
    ok, output, saved = _save_surface(surface, tmp_path, monkeypatch, catchup_workspace, old, _text(), capsys)
    assert not ok and "This would replace an established result" in output
    ok, output, _ = _save_surface(surface, tmp_path, monkeypatch, catchup_workspace, old, old.replace(f"| {word} |", "| disputed |"), capsys)
    assert ok, output


@pytest.mark.parametrize("surface", ["edit", "catchup"])
def test_save_03_progress_same_result_and_corrected_number(surface, tmp_path, monkeypatch, catchup_workspace, capsys):
    old = _text("- 2031-05-05 | Book | partial | me | 40 pages")
    new = old.replace("2031-05-05", "2031-05-06")
    ok, output, _ = _save_surface(surface, tmp_path, monkeypatch, catchup_workspace, old, new, capsys)
    assert ok, output
    if surface == "edit":
        assert "progress: none (an existing result changed; it is not new progress)" in output
    new = old.replace("| me |", "| certificate |")
    ok, output, _ = _save_surface(surface, tmp_path, monkeypatch, catchup_workspace, old, new, capsys)
    assert ok, output
    if surface == "edit":
        assert "progress: none (an existing result changed; it is not new progress)" in output
    new = old.replace("40 pages", "corrected: 55 pages")
    ok, output, _ = _save_surface(surface, tmp_path, monkeypatch, catchup_workspace, old, new, capsys)
    assert ok, output
    if surface == "edit":
        assert "progress: none (an existing result changed; it is not new progress)" in output


@pytest.mark.parametrize("surface", ["edit", "catchup"])
def test_save_04_replacement_number_hint(surface, tmp_path, monkeypatch, catchup_workspace, capsys):
    old = _garden()
    new = old.replace("S1.1 | core", "S1.1 | replaced by S1.4", 1)
    ok, output, _ = _save_surface(surface, tmp_path, monkeypatch, catchup_workspace, old, new, capsys)
    assert not ok and "Next free number in S1 is S1.4" in output
    new = new.replace("| S1.3 | optional", "| S1.4 | core | New | Proof | - | - | 1h | - |\n| S1.3 | optional")
    ok, output, _ = _save_surface(surface, tmp_path, monkeypatch, catchup_workspace, old, new, capsys)
    assert ok, output
    assert "Next free number" not in output
    base = old.replace(next(line for line in old.splitlines() if line.startswith("| S1.3 |")) + "\n", "")
    skipped = base.replace("S1.1 | core", "S1.1 | replaced by S1.4", 1).replace(
        "| S2.1 | core", "| S1.4 | core | New | Proof | - | - | 1h | - |\n| S2.1 | core")
    ok, output, _ = _save_surface(surface, tmp_path, monkeypatch, catchup_workspace, base, skipped, capsys)
    if surface == "edit":
        assert ok and "Next free number in S1 is S1.3" in output
    else:
        assert not ok and "Next free number in S1 is S1.3" in output


def test_progress_only_added_lines_and_existing_change_recompute(tmp_path, monkeypatch, capsys):
    from scripts import learning_records
    path = tmp_path / "learning.md"
    monkeypatch.setattr(learning_records, "_target", lambda: path)
    first = "- 2031-05-05 | First | shown | me"
    second = "- 2031-05-06 | Second | partial | me"
    path.write_text(_text(first, second))
    assert learning_records.edit(_edit(second, second.replace("2031-05-06", "2031-05-07"))) == 0
    assert "progress: none (an existing result changed; it is not new progress)" in capsys.readouterr().out
    path.write_text(_text(first, second))
    assert learning_records.edit(_edit(second, second.replace("partial", "disputed"))) == 0
    assert "progress: recompute from the newest result that still stands: 2031-05-05" in capsys.readouterr().out
    path.write_text(_text(first, second))
    assert learning_records.edit(_edit(second, second.replace("2031-05-06", "2031-05-04") + " | corrected")) == 0
    assert "progress: recompute from the newest result that still stands: 2031-05-05" in capsys.readouterr().out
    path.write_text(_text(first))
    assert learning_records.edit(_edit(first, first + "\n" + second)) == 0
    assert "progress: 2031-05-06" in capsys.readouterr().out


@pytest.mark.parametrize("surface", ["edit", "catchup"])
def test_final_save_corrections_table(surface, tmp_path, monkeypatch, catchup_workspace, capsys):
    base = _garden()
    old_result = _text("- 2031-05-05 | R1/S1.1 Trial | shown | me")
    cases = [
        ("history-accepted", "## Roadmaps\nanchor\n", "## Roadmaps\n- 2031-05-02 | Accepted | First stage.\n", True, None),
        ("history-changed", "## Roadmaps\nanchor\n", "## Roadmaps\n- 2031-05-02 | Changed | New outline.\n", True, None),
        ("history-declined", "## Roadmaps\nanchor\n", "## Roadmaps\n- 2031-05-02 | Declined | Not now.\n", True, None),
        ("result-shaped", "## Roadmaps\nanchor\n", "## Roadmaps\n- 2031-05-02 | R1/S1.1 Trial | shown | me\n", False, "put the result under"),
        ("existing-target", base, base.replace("S1.1 | core", "S1.1 | replaced by S1.3", 1), True, None),
        ("two-targets", base, base.replace("S1.1 | core", "S1.1 | replaced by S1.4", 1).replace(
            "S1.2 | core", "S1.2 | replaced by S1.5", 1).replace("| S2.1 | core",
            "| S1.4 | core | Four | Proof | - | - | 1h | - |\n| S1.5 | core | Five | Proof | - | - | 1h | - |\n| S2.1 | core"), True, None),
        ("same-save-numbers", base.replace(next(line for line in base.splitlines() if line.startswith("| S1.2 |")) + "\n", "").replace(
            next(line for line in base.splitlines() if line.startswith("| S1.3 |")) + "\n", ""),
            base.replace("S1.1 | core", "S1.1 | replaced by S1.3", 1), True, None),
        ("changed-subject-corrected", old_result, _text("- 2031-05-05 | R2/S1.1 Trial | partial | me | corrected"), True, None),
        ("changed-subject-unfixed", old_result, _text("- 2031-05-05 | R2/S1.1 Trial | partial | me"), False, "established result"),
        ("older-corrected", _text("- 2031-05-04 | Older | partial | me | corrected", "- 2031-05-05 | R1/S1.1 Trial | shown | me"),
            _text("- 2031-05-04 | Older | partial | me | corrected"), False, "established result"),
        ("new-date-standing", old_result, _text("- 2031-05-06 | R1/S1.1 Trial | shown | me"), False, "established result"),
        ("same-date-source", old_result, _text("- 2031-05-05 | R1/S1.1 Trial | shown | certificate"), True, None),
        ("same-date-note", old_result, _text("- 2031-05-05 | R1/S1.1 Trial | shown | me | extended"), True, None),
        ("disputed", old_result, _text("- 2031-05-05 | R1/S1.1 Trial | disputed | me"), True, None),
        ("word-newer", _text("- 2031-05-05 | Trial | partial | me"), _text("- 2031-05-06 | Trial | shown | me"), True, "progress: 2031-05-06"),
        ("note-newer", _text("- 2031-05-05 | Trial | partial | me | 40 pages"), _text("- 2031-05-06 | Trial | partial | me | 55 pages"), True, "progress: 2031-05-06"),
        ("date-only", _text("- 2031-05-05 | Trial | partial | me"), _text("- 2031-05-06 | Trial | partial | me"), True, "progress: none"),
        ("restore-disputed", _text("- 2031-05-05 | Trial | disputed | me"), _text("- 2031-05-06 | Trial | shown | me"), True, "progress: recompute from the newest result that still stands: 2031-05-06"),
    ]
    for name, old, new, expected, phrase in cases:
        ok, output, _ = _save_surface(surface, tmp_path, monkeypatch, catchup_workspace, old, new, capsys)
        assert ok is expected, (name, output)
        if phrase and (surface == "edit" or not phrase.startswith("progress:")):
            assert phrase in output, (name, output)


def test_learning_cli_branch_outputs_and_refusals(tmp_path, monkeypatch, capsys):
    from scripts import learning_records
    assert learning_records._target().name == "learning.md"
    path = tmp_path / "learning.md"
    path.write_text(_garden())
    monkeypatch.setattr(learning_records, "_target", lambda: path)
    (tmp_path / "goals.md").write_text("---\ngoals:\n - id: G-101\n   status: active\n - id: G-102\n   status: active\n---")
    text = _garden().replace("2h | 25-35", "? | 25-35")
    path.write_text(text)
    assert learning_records.main(["week", "--from", "2031-05-05", "--to", "2031-05-07"]) == 0
    assert "not counted: R1/S1.3: unknown size" in capsys.readouterr().out
    path.write_text(_garden().replace("2h | 25-35", "bad | 25-35").replace("S1.1, S1.2 | - | ? | ?", "S1.1, S1.2 | - | ? | -"))
    assert learning_records.main(["cost", "R1"]) == 0
    assert "unreadable roadmap rows" in capsys.readouterr().out
    path.write_text(_garden())
    rows = "- 2031-05-05 | R1/S1.1 First | shown | me\n- 2031-05-05 | R1/S1.2 Second | shown | me\n"
    path.write_text(_garden() + "\n" + HEADING + "\n" + rows)
    assert learning_records.main(["next"]) == 0
    assert "stage can close: R1/S1" in capsys.readouterr().out
    path.write_text(_garden() + "\n" + HEADING + "\n- 2031-99-01 | bad | shown | me\n")
    assert learning_records.edit(_edit("### R1 | Garden soil | active | 1", "### R1 | Garden soil revised | active | 1\n")) == 0
    assert "existing line" in capsys.readouterr().out
    path.write_text("---\nlast_updated: " + str(date.today()) + "\n---\n# Learning\nanchor\n")
    assert learning_records.edit(_edit("last_updated: " + str(date.today()), "last_updated: 2000-01-01\n")) == 0
    assert "unchanged" in capsys.readouterr().out
    from lib import state_writer
    monkeypatch.setattr(state_writer, "write", lambda *a, **k: (_ for _ in ()).throw(state_writer.StateWriteConflict("other conflict")))
    assert learning_records.edit(_edit("anchor", "anchor\nnew")) == 2
    assert "other conflict" in capsys.readouterr().out


def test_limit_fault_identity_includes_roadmap_id():
    from lib.learning_records import check_learning_change
    old = _garden().replace("100 EUR | R1", "100 USD | R1").replace("2h | - |", "2h | 5 EUR est |")
    new = old.replace("100 USD | R1", "100 USD | R2")
    assert any("two currencies" in reason for reason in check_learning_change(old, new))


def test_replaced_prerequisites_are_not_loop_edges():
    from lib.learning_records import parse_roadmaps
    text = _garden().replace("S1.1 | core", "S1.1 | replaced by S1.4").replace(
        "| - | LIB-1", "| S1.2 | LIB-1").replace(
        "| S1.3 | optional", "| S1.4 | core | New | Proof | - | - | 1h | - |\n| S1.3 | optional")
    assert not any("loop" in reason for _, reason in parse_roadmaps(text)[1])


def _review_plan(text):
    from lib.learning_records import parse_roadmaps, parse_time
    return parse_roadmaps(text)[0], parse_time(text)[0]


def test_review_01_week_uses_parsed_results():
    from lib.learning_records import parse_results, plan_week
    roads, plan = _review_plan(_garden())
    result = parse_results(_text("- 2031-05-05 | R1/S1.1 Trial | shown | table"))[0]
    week = plan_week(roads, plan, _goals(), date(2031, 5, 5), date(2031, 5, 7), results=result)
    assert not any(b.roadmap == "R1" and b.step == "S1.1" for b in week.blocks)
    assert (week.core_short, week.total_short) == (0, 0)


def test_review_02_all_prerequisites_end_before_dependent():
    from lib.learning_records import plan_week
    text = _garden().replace("S1.1 | LIB-2", "S1.1, S1.3 | LIB-2").replace("2h | 25-35", "4h | 25-35")
    roads, plan = _review_plan(text)
    week = plan_week(roads, plan, _goals(), date(2031, 5, 5), date(2031, 5, 7))
    assert any(row.roadmap == "R1" and row.step == "S1.2" and row.reason == "after S1.3" for row in week.not_placed)
    assert not any(b.roadmap == "R1" and b.step == "S1.2" for b in week.blocks)


def test_review_03_interval_model_holds_overlap_events_and_paused():
    from lib.learning_records import plan_week
    roads, plan = _review_plan(_garden().replace("Mapping | active", "Mapping | paused") +
                                "\n- Held: 2031-05-05 09:00-10:00 | R1\n- Held: 2031-05-05 09:00-10:00 | R1\n")
    week = plan_week(roads, plan, _goals(), date(2031, 5, 5), date(2031, 5, 7),
                     busy=["2031-05-05 09:00-10:00"])
    assert (week.core_short, week.total_short) == (0, 75)
    assert sum(b.start.day == 5 for b in week.blocks) == 0
    assert any("held time R1" in value for value in week.conflicts)


def test_review_04_all_active_stages_count():
    from lib.learning_records import next_steps, plan_week
    roads, plan = _review_plan(_garden().replace("Stage S2: Plan the bed", "Stage S2: Plan the bed | G-103"))
    goals = _goals() | {"G-103": {"status": "active"}}
    result = next_steps(roads, goals, [])
    assert any(s[1] == "S2.1" for s in result.blocked)
    week = plan_week(roads, plan, goals, date(2031, 5, 5), date(2031, 5, 7))
    assert ("R1", "S2.1", "unknown size") in week.not_counted


def test_review_05_bare_step_id_requires_unique_roadmap():
    from lib.learning_records import next_steps, parse_results
    roads, _ = _review_plan(_garden())
    rows = parse_results(_text("- 2031-05-05 | S1.1 Trial | shown | table"))[0]
    result = next_steps(roads, _goals(), rows)
    assert any(s.roadmap == "R1" and s.id == "S1.1" for s in result.ready)
    assert any(s.roadmap == "R2" and s.id == "S1.1" for s in result.ready)
    rows = parse_results(_text("- 2031-05-05 | R1/S1.1 Trial | shown | table"))[0]
    assert not any(s.roadmap == "R1" and s.id == "S1.1" for s in next_steps(roads, _goals(), rows).ready)


def test_review_06_disputed_only_same_subject():
    from lib.learning_records import next_steps, parse_results
    roads, _ = _review_plan(_garden())
    rows = parse_results(_text("- 2031-05-05 | R1/S1.1 First | shown | table",
                               "- 2031-05-06 | R1/S1.1 Second | disputed | table"))[0]
    assert not any(s.roadmap == "R1" and s.id == "S1.1" for s in next_steps(roads, _goals(), rows).ready)


def test_review_07_accepted_naming_always_meets_step():
    from lib.learning_records import next_steps, parse_results
    roads, _ = _review_plan(_garden())
    rows = parse_results(_text("- 2031-05-05 | R1/S1.1 Trial | accepted | me"))[0]
    assert not any(s.roadmap == "R1" and s.id == "S1.1" for s in next_steps(roads, _goals(), rows).ready)


def test_review_08_unreadable_rows_prevent_close_and_say_why():
    from lib.learning_records import next_steps, parse_results
    roads, _ = _review_plan(_garden().replace("2h | 25-35", "bad | 25-35"))
    rows = parse_results(_text("- 2031-05-05 | R1/S1.1 Trial | shown | me",
                               "- 2031-05-05 | R1/S1.2 Trial | shown | me"))[0]
    result = next_steps(roads, _goals(), rows)
    assert not result.close and any("unreadable" in value for value in result.warnings)


def test_review_09_cost_all_stages_replaced_paid_and_mixed_currency():
    from lib.learning_records import roadmap_cost
    text = _garden().replace("S1.1 | core", "S1.1 | replaced by S1.4").replace(
        "40-60 EUR est", "50 EUR paid").replace(
        "| S1.3 | optional", "| S1.4 | core | New | Proof | - | - | 1h | 5 EUR booked |\n| S1.3 | optional").replace(
        "S1.1, S1.2 | - | ? | ?", "S1.1, S1.2 | - | 1h | 10 EUR est")
    roads, plan = _review_plan(text)
    cost = roadmap_cost(roads[0], plan)
    assert (cost.core_low, cost.core_high, cost.total_low, cost.total_high) == (75, 85, 100, 120)
    assert cost.held == ["S1.3"]
    roads, _ = _review_plan(text.replace("10-20 EUR est", "10-20 USD est"))
    cost = roadmap_cost(roads[0], plan)
    assert cost.currency == "" and cost.total_low == cost.total_high == 0


def test_review_10_fault_identity_survives_unrelated_row_edits():
    from lib.learning_records import check_learning_change
    old = _garden().replace("S1.1 | LIB-2", "S9.1 | LIB-2")
    new = old.replace("Result explained", "Result explained better")
    assert check_learning_change(old, new) == []
    assert any("loop" in value for value in check_learning_change("", _garden().replace(
        "S1.1 | core", "S1.1 | replaced by S1.2").replace("S1.1 | LIB-2", "S1.1 | LIB-2")))


def test_review_11_unreadable_goals_are_unavailable(tmp_path, monkeypatch, capsys):
    from scripts import learning_records
    path = tmp_path / "learning.md"
    path.write_text(_garden())
    (tmp_path / "goals.md").write_text("---\ngoals: [\n---\n")
    monkeypatch.setattr(learning_records, "_target", lambda: path)
    assert learning_records.main(["next"]) == 0
    assert "Goals are unavailable" in capsys.readouterr().out
    assert learning_records.main(["week", "--from", "2031-05-05", "--to", "2031-05-07"]) == 0
    assert "Goals are unavailable" in capsys.readouterr().out


def test_review_12_damaged_rows_keep_good_roadmaps_and_results(tmp_path, monkeypatch, capsys):
    from lib.learning_records import parse_results, parse_roadmaps
    from scripts import learning_records
    text = _garden().replace("2h | 25-35", "bad | 25-35")
    roads, errors = parse_roadmaps(text)
    assert len(roads) == 2 and errors
    text = _text("- 2031-99-01 | bad | shown | me", "- 2031-05-07 broken", OLD, NEW)
    assert len(parse_results(text)[0]) == 2 and len(parse_results(text)[1]) == 2
    path = tmp_path / "learning.md"
    path.write_text(text)
    monkeypatch.setattr(learning_records, "_target", lambda: path)
    assert learning_records.main(["check"]) == 0
    assert "invalid result date" in capsys.readouterr().out
