"""Learning news and monthly digest cases."""

import json
from datetime import date

HINT = "Read `prompts/learning.md` before using this"
RESULTS = "## Recent Learning Activity"
NEWS_RULE = ("News alone changes nothing. At most one proposal, and only if there is no Decide question. "
             "It names source and date, uncertainty, affected steps, time, proof, cost, and what happens if I do nothing. "
             "If I decline, add a dated Declined line to that roadmap.")
INCOMPLETE_RULE = 'Do not say "nothing new".'
MONTH_RULE = ("Leave out a result this run disputes. If it is disputed, change its old line to the word disputed "
              "and put the old word in the note.")
MONTH_NEXT_RULE = "Its next step does not mention the review."


def _learning(*rows):
    return "\n".join(["# Learning", "", "## Roadmaps", *rows, ""])


def _road(identity="R1", title="Garden soil", status="active", goal="G-101", watch="soil probe; C++; v2.0"):
    lines = [f"### {identity} | {title} | {status} | 1", "- Why: G-100. A reason.",
             *([f"- Watch: {watch}"] if watch else []), f"- Stage S1: First | {goal}",
             "- 2031-03-01 | Declined | The expensive probe."]
    return lines


def _record(number, source, subject, **extra):
    return number, {"source": source, "subject": subject, **extra}


def _result(day, subject, word="finished"):
    return f"- {day} | {subject} | {word} | me"


def test_news_matches_all_titles_before_limit_with_whole_words_and_declined():
    from lib.learning_news import news_section

    records = [_record(1, "rss_feed", "soil probe"), _record(2, "rss_feed", "soil probes"),
               _record(3, "gmail", "A SOIL PROBE and C++"), _record(4, "gmail", "marketing soil probe",
                                                                         marketing=True),
               _record(5, "rss_feed", "soil probex"), _record(6, "rss_feed", "xC++"),
               _record(7, "rss_feed", "C++x"), _record(8, "rss_feed", "v2.0"),
               _record(9, "rss_feed", "v2.0x"), _record(10, "homeassistant", "soil probe"),
               _record(11, "gmail", "nothing", body="soil probe"),
               _record(12, "outlook_email_personal", "A (C++)!"),
               _record(13, "rss_feed", "éC++"), _record(14, "rss_feed", "C++_"),
               _record(40, "api_discovery", "The soil probe " + "full title " * 30),
               _record(41, "rss_feed", "C++ news", marketing=True)]
    text = "\n".join(news_section(records, _learning(*_road()), {"gmail": {"status": "complete"}},
                                   {"G-101"}))
    assert text.startswith("## News for active roadmaps\nCoverage: complete")
    assert "R1 | Garden soil" in text and "7 matches" in text
    assert all(f"- L{n} |" in text for n in (1, 3, 8, 12, 14, 40, 41))
    assert all(f"- L{n} |" not in text for n in (2, 4, 5, 6, 7, 9, 10, 11, 13))
    assert "full title " * 30 in text
    assert "2031-03-01 | Declined | The expensive probe." in text
    assert HINT in text


def test_news_caps_each_active_roadmap_and_total_even_with_inactive_goals():
    from lib.learning_news import news_section

    roads = _road() + _road("R2", "Mapping", goal="G-102", watch="soil probe") + _road(
        "R3", "Paused", "paused", "G-103", "soil probe") + _road(
        "R4", "No active Goal", goal="G-104", watch="soil probe")
    records = [_record(n, "rss_feed", f"{n} soil probe") for n in range(1, 301)]
    text = "\n".join(news_section(records, _learning(*roads), {}, {"G-101", "G-102", "G-103"}))
    assert text.count("- L") == 30
    assert text.count("300 matches") == 3 and "10" in text
    assert "Paused" not in text and "No active Goal" in text
    assert "- L10 |" in text and "- L11 |" not in text


def test_news_coverage_names_failed_capped_and_held_mail_even_when_complete():
    from lib.learning_news import news_section

    coverage = {"rss_feed": {"status": "capped"}, "gmail": {"status": "complete", "held": 2},
                "outlook_email_personal": {"status": "failed"},
                "api_discovery": {"status": "complete"},
                "google_calendar": {"status": "complete", "scopes": [{"status": "truncated"}]}}
    text = "\n".join(news_section([_record(1, "gmail", "soil probe", marketing=False)],
                                   _learning(*_road()), coverage, {"G-101"}))
    assert text.splitlines()[1].startswith("Coverage: incomplete")
    assert "rss_feed: capped" in text and "outlook_email_personal: failed" in text
    assert "gmail: held mail (2)" in text and "google_calendar: truncated" in text
    assert "api_discovery" not in text
    assert "held_senders" not in text


def test_news_coverage_recognizes_held_mail_in_scope_reasons():
    from lib.learning_news import news_section

    coverage = {"gmail": {"status": "degraded", "scopes": [
        {"status": "truncated", "reason": "explicit gap: 2 held; subject_scope_not_enrolled=2"}]}}
    text = "\n".join(news_section([], _learning(*_road()), coverage, {"G-101"}))
    assert "gmail: degraded, truncated, held mail (2)" in text
    assert "subject_scope_not_enrolled" not in text


def test_news_supports_mapping_records_and_no_watch_or_no_matches():
    from lib.learning_news import news_section

    assert news_section([], _learning(*_road(watch="")), {}, {"G-101"}) == []
    text = "\n".join(news_section({"rss_feed": [(8, {"subject": "different"})]},
                                   _learning(*_road()), {}, {"G-101"}))
    assert "0 matches" in text and "Coverage: complete" in text
    assert news_section([{"source": "rss_feed", "title": "soil probe", "line": 9}],
                        _learning(*_road()), {}, {"G-101"})[2:3] == ["- R1 | Garden soil | 1 shown, 1 match total"]


def test_month_lists_only_dated_previous_month_results_and_prints_exact_label(tmp_path):
    from lib.learning_news import month_section

    text = "\n".join([RESULTS, _result("2031-03-01", "First"), _result("2031-03-31", "Last", "led to"),
                      _result("2031-03-15", "Partial", "partial"), _result("2031-03-16", "Disputed", "disputed"),
                      _result("unknown", "Unknown"), _result("2031-99-01", "Invalid"),
                      _result("2031-04-01", "April"), _result("2031-02-28", "February")])
    lines = month_section(text, tmp_path, date(2031, 4, 2))
    assert lines == ["## Learning last month", "Learning, March 2031:",
                     _result("2031-03-01", "First"), _result("2031-03-31", "Last", "led to"),
                     "- Learning: unreadable lines 7 (L7)", HINT, MONTH_NEXT_RULE, MONTH_RULE]
    assert month_section(text, tmp_path, date(2031, 1, 1)) == []
    assert month_section(text, tmp_path, date(2031, 5, 2)) == [
        "## Learning last month", "Learning, April 2031:", _result("2031-04-01", "April"),
        "- Learning: unreadable lines 7 (L7)", HINT, MONTH_NEXT_RULE, MONTH_RULE]


def test_month_archive_reuses_decide_prefix_tolerance_and_exact_filename(tmp_path):
    from lib.learning_news import month_section

    text = RESULTS + "\n" + _result("2031-03-10", "First")
    archived = tmp_path / "2031-04-05.md"
    archived.write_text("A quote says Learning, March 2031: no\n> Learning, March 2031: no\n"
                        "Learning, March 2031x: no\n", encoding="utf-8")
    (tmp_path / "2031-04-06 (conflict).md").write_text("Learning, March 2031: conflict\n", encoding="utf-8")
    (tmp_path / "2031-04-07.md").write_text("Learning, March 2031: future\n", encoding="utf-8")
    (tmp_path / "2031-02-30.md").write_text("Learning, March 2031: invalid\n", encoding="utf-8")
    (tmp_path / "2031-04-04.md").write_bytes(b"\xff")
    assert month_section(text, tmp_path, date(2031, 4, 6))
    archived.write_text("- 2. **`Learning, March 2031:`** archived\n", encoding="utf-8")
    assert month_section(text, tmp_path, date(2031, 4, 6)) == []


def test_month_archived_label_and_unreadable_result_alone_never_open_section(tmp_path):
    from lib.learning_news import month_section

    invalid = RESULTS + "\n- 2031-99-01 | Bad | shown | me\n"
    today = date(2031, 4, 6)
    archive = tmp_path / "2031-04-05.md"
    archive.write_text("Learning, March 2031: archived\n", encoding="utf-8")
    assert month_section(invalid, tmp_path, today) == []
    archive.unlink()
    assert month_section(invalid, tmp_path, today) == []


def test_news_section_ends_with_proposal_and_incomplete_rules_only_when_needed():
    from lib.learning_news import news_section

    match = [_record(1, "rss_feed", "soil probe")]
    assert news_section(match, _learning(*_road()), {}, {"G-101"})[-2:] == [HINT, NEWS_RULE]
    assert news_section(match, _learning(*_road()), {"gmail": {"status": "failed"}}, {"G-101"})[-3:] == [
        HINT, NEWS_RULE, INCOMPLETE_RULE]
    assert news_section([], _learning(*_road()), {}, {"G-101"})[-1] == HINT
    assert NEWS_RULE not in news_section([], _learning(*_road()), {}, {"G-101"})
    assert news_section([], _learning(*_road()), {"gmail": {"status": "failed"}}, {"G-101"})[-1] == INCOMPLETE_RULE


def test_month_section_ends_with_dispute_rule(tmp_path):
    from lib.learning_news import month_section

    text = RESULTS + "\n" + _result("2031-03-10", "First")
    assert month_section(text, tmp_path, date(2031, 4, 6))[-3:] == [HINT, MONTH_NEXT_RULE, MONTH_RULE]


def test_month_section_next_step_does_not_mention_review(tmp_path):
    from lib.learning_news import month_section

    text = RESULTS + "\n" + _result("2031-03-10", "First")
    lines = month_section(text, tmp_path, date(2031, 4, 6))
    assert MONTH_NEXT_RULE in lines
    assert lines[-1] == MONTH_RULE


def test_news_damaged_record_shapes_are_ignored_without_losing_valid_evidence():
    from lib.learning_news import news_section

    records = [None, ("bad", {"source": "rss_feed", "subject": "soil probe"}),
               _record(2, "rss_feed", None), _record(3, "rss_feed", "soil probe")]
    text = "\n".join(news_section(records, _learning(*_road()), {}, {"G-101"}))
    assert "- L3 | soil probe" in text and "1 match" in text and "- L2 |" not in text
    text = "\n".join(news_section({"source_tag": "rss_feed", "summary": "soil probe", "line_number": 4},
                                  _learning(*_road()), {}, {"G-101"}))
    assert "- L4 | soil probe" in text


def test_news_coverage_refusals_and_real_connector_objects_are_named():
    from types import SimpleNamespace
    from lib.learning_news import news_section

    coverage = {"results": {
        "gmail": {"status": "complete", "held_senders": [{"sender": "example.invalid"}]},
        "outlook_email_personal": {"status": "held"},
        "rss_feed": {"status": "complete", "failed": 1, "scopes": [{"status": "failed"}]},
        "api_discovery": {"status": "unknown"},
        "google_calendar": {"status": "complete", "scopes": [{"status": "held"}]},
        "homeassistant": {"status": "held"},
    }}
    text = "\n".join(news_section([], _learning(*_road()), coverage, {"G-101"}))
    assert "gmail: held mail" in text and "outlook_email_personal: held mail" in text
    assert "rss_feed: failed" in text and "api_discovery: unknown" in text
    assert "homeassistant: held" in text
    assert "google_calendar" not in text
    objects = [SimpleNamespace(connector="gmail", status=lambda: "complete", reason="held sender"),
               SimpleNamespace(name="rss_feed", status="complete", scopes=[
                   SimpleNamespace(status="complete"), SimpleNamespace(status="truncated")]),
               SimpleNamespace(status="failed")]
    text = "\n".join(news_section([], _learning(*_road()), objects, {"G-101"}))
    assert "gmail: held mail" in text and "rss_feed: truncated" in text


def test_news_marketing_markers_and_invalid_month_dates_are_refused():
    from lib.learning_news import month_section, news_section

    records = [_record(1, "gmail", "soil probe", marketing="true"),
               _record(2, "gmail", "soil probe", marketing="false"),
               _record(3, "gmail", "soil probe", marketing_category="auto-notification"),
               _record(4, "gmail", "soil probe", marketing_category="promotional")]
    text = "\n".join(news_section(records, _learning(*_road()), {}, {"G-101"}))
    assert "- L1 |" not in text and "- L4 |" not in text and "- L2 |" in text and "- L3 |" in text
    assert month_section("", briefings_dir=None, today="bad") == []
    assert month_section("", briefings_dir=None, today=date(1, 1, 1)) == []


def test_digest_passes_start_connector_results_without_replacing_missed_sources(tmp_path, monkeypatch):
    from lib import catchup, catchup_digest

    evidence = tmp_path / "evidence.jsonl"
    evidence.write_text(json.dumps({"source": "gmail", "subject": "A record"}) + "\n", encoding="utf-8")
    directory = tmp_path / "run"
    directory.mkdir()
    calls = []
    def build(path, root, local_date=None, coverage=None):
        calls.append(coverage)
        return "digest"
    monkeypatch.setattr(catchup_digest, "build", build)
    assert catchup._write_digest(directory, evidence, tmp_path, "2031-04-02",
                                 {"gmail": {"status": "complete_with_held", "held": 3}})
    assert calls == [{"gmail": {"status": "complete_with_held", "held": 3}}]
    assert (directory / "digest.md").read_text(encoding="utf-8") == "digest"


def test_start_forwards_the_original_connector_results(catchup_workspace, monkeypatch):
    from lib import catchup

    results = {"gmail": {"status": "complete_with_held", "held": 3},
               "rss_feed": {"status": "failed"}}
    seen = []
    monkeypatch.setattr(catchup, "_collect", lambda run: {"results": results, "blind": []})
    monkeypatch.setattr(catchup, "_write_digest",
                        lambda directory, evidence, root, local_date=None, coverage=None: seen.append(coverage))
    assert catchup.start()["outcome"] == "ready"
    assert seen == [results]


def test_news_includes_active_between_stages_and_ignores_paused_status():
    from lib.learning_news import news_section

    roads = _road() + _road("R2", "Between stages", goal="G-102", watch="soil probe")
    roads += ["### R3 | No stage Goal | active | 2", "- Watch: soil probe",
              "- Stage S1: Outline", "### R4 | Paused | paused | 3", "- Watch: soil probe"]
    text = "\n".join(news_section([_record(1, "rss_feed", "soil probe")], _learning(*roads), {}, set()))
    assert "R1 | Garden soil" in text and "R2 | Between stages" in text and "R3 | No stage Goal" in text
    assert "R4" not in text


def test_news_classifies_unmarked_real_collect_mail_before_matching():
    from lib.learning_news import news_section

    records = [
        _record(1, "gmail", "Soil probe weekly newsletter", **{"from": "sender@example.invalid"}),
        _record(2, "gmail", "Soil probe release", **{"from": "sender@example.invalid"}),
        _record(3, "gmail", "Soil probe flash sale", **{"from": "sender@example.invalid"}),
        _record(4, "gmail", "Soil probe note", **{"from": "sender@newsletter.example.invalid"}),
        _record(5, "gmail", "Soil probe explicit", **{"from": "sender@example.invalid"}, marketing=False),
        _record(6, "rss_feed", "Soil probe weekly newsletter"),
        _record(7, "gmail", "Soil probe without sender", **{"from": None}),
    ]
    text = "\n".join(news_section(records, _learning(*_road()), {}, {"G-101"}))
    assert "- L1 |" not in text and "- L3 |" not in text and "- L4 |" not in text
    assert "- L2 |" in text and "- L5 |" in text and "- L6 |" in text and "- L7 |" in text
    assert "4 matches" in text and "marketing" not in records[0][1]


def test_news_coverage_names_declared_gaps_item_limits_and_unreadable_evidence():
    from lib.learning_news import news_section

    coverage = {"google_calendar": {"status": "complete", "coverage_gap": "cursor reset"},
                "rss_feed": {"status": "complete", "note": "newest items only"}}
    records = [_record(2, "unreadable", "unreadable record"), _record(4, "unreadable", "unreadable record")]
    text = "\n".join(news_section(records, _learning(*_road()), coverage, {"G-101"}))
    assert "Coverage: incomplete" in text
    assert "google_calendar: coverage gap" in text and "rss_feed: newest items only" in text
    assert "evidence: unreadable lines L2, L4" in text
