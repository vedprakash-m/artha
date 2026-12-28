"""Passive stale banner checks."""
import stale_banner as sb
import pytest
NOW = "2026-10-11T20:00:00Z"

def test_fresh_catchup_has_single_line_no_warning():
    out = sb.build_banner(now=NOW, last_catch_up="2026-10-11T15:50:00Z", entries={})
    assert out.count("\n") == 0
    assert "4h ago" in out and "⚠" not in out


def test_old_catchup_warns_past_threshold():
    out = sb.build_banner(now=NOW, last_catch_up="2026-10-05T15:50:00Z", entries={})
    assert "⚠" in out and "6 days" in out


def test_exactly_at_threshold_is_not_a_warning():
    out = sb.build_banner(now="2026-10-13T15:50:00Z", last_catch_up="2026-10-11T15:50:00Z", entries={})
    assert "⚠" not in out


def test_missing_catchup_is_stated_not_hidden():
    out = sb.build_banner(now=NOW, last_catch_up=None, entries={})
    assert "no completed Catch-up" in out and "⚠" in out


def test_stale_source_listed_with_age():
    entries = {"google_calendar": {"last_success_at": "2026-08-30T00:00:00Z",
                                   "failing_since": "2026-08-31T00:00:00Z"},
               "gmail": {"last_success_at": "2026-10-11T15:50:00Z"}}
    out = sb.build_banner(now=NOW, last_catch_up="2026-10-11T15:50:00Z", entries=entries)
    assert "google_calendar" in out and "42 days" in out
    assert "gmail" not in out


def test_source_never_succeeded_is_listed():
    out = sb.build_banner(now=NOW, last_catch_up="2026-10-11T15:50:00Z",
                          entries={"icloud_email": {"failing_since": "2026-10-01T00:00:00Z"}})
    assert "icloud_email" in out and "never" in out


def test_read_last_catchup_from_health_check(tmp_path):
    hc = tmp_path / "health-check.md"
    hc.write_text('---\nschema_version: \'1.1\'\nlast_catch_up: "2031-04-01T15:50:00Z"\ncatch_up_count: 3\n---\nbody\n')
    assert sb.read_last_catch_up(hc) == "2031-04-01T15:50:00Z"


def test_read_last_catchup_missing_or_malformed(tmp_path):
    assert sb.read_last_catch_up(tmp_path / "nope.md") is None
    bad = tmp_path / "bad.md"
    bad.write_text("no frontmatter at all")
    assert sb.read_last_catch_up(bad) is None


def test_main_prints_banner_and_exits_zero(tmp_path, capsys):
    hc = tmp_path / "health-check.md"
    hc.write_text('---\nlast_catch_up: "2026-10-01T00:00:00Z"\n---\n')
    cov = tmp_path / "cov.json"
    cov.write_text('{"connectors": {}}')
    rc = sb.main(["--health-check", str(hc), "--coverage", str(cov), "--now", NOW])
    assert rc == 0
    assert "Last Catch-up" in capsys.readouterr().out


def test_core_catch_up_counts_when_authoritative_and_is_newer(tmp_path):
    import json
    import stale_banner as sb
    core = tmp_path / "health.json"
    core.write_text(json.dumps({"last_catch_up": "2026-10-20T10:00:00+00:00", "mode": "authoritative"}))
    assert sb.read_core_catch_up(core) == "2026-10-20T10:00:00+00:00"
    assert sb.latest("2026-10-11T15:50:00Z", sb.read_core_catch_up(core)) == "2026-10-20T10:00:00+00:00"


def test_shadow_or_unreadable_core_health_never_renews_freshness(tmp_path):
    import json
    import stale_banner as sb
    core = tmp_path / "health.json"
    core.write_text(json.dumps({"last_catch_up": "2026-10-20T10:00:00+00:00", "mode": "shadow"}))
    assert sb.read_core_catch_up(core) is None
    core.write_text("{not json")
    assert sb.read_core_catch_up(core) is None
    assert sb.read_core_catch_up(tmp_path / "missing.json") is None
    assert sb.latest(None, None) is None
    assert sb.latest("garbage", None) == "garbage"


def test_main_combines_health_check_core_run_and_stop_omissions(tmp_path, capsys):
    import json
    hc = tmp_path / "health-check.md"
    hc.write_text('---\nlast_catch_up: "2026-10-11T15:50:00Z"\n---\n')
    cov = tmp_path / "connector_coverage.json"
    cov.write_text(json.dumps({"connectors": {"gmail": {"last_success_at": "2026-10-01T00:00:00Z"},
                                              "calendar": {"failing_since": "2026-10-02T00:00:00Z"}}}))
    core = tmp_path / "core.json"
    core.write_text(json.dumps({"last_catch_up": "2026-10-20T10:00:00+00:00", "mode": "authoritative"}))
    (tmp_path / "stop-hook-failures.log").write_text("2026-10-19T00:00:00Z health record missing\n")
    assert sb.main(["--health-check", str(hc), "--coverage", str(cov), "--core-health", str(core),
                    "--now", "2026-10-20T12:00:00Z"]) == 0
    out = capsys.readouterr().out
    assert "Last Catch-up: 2h ago" in out or "2h ago" in out
    assert "per-source results unknown" in out and "gmail" not in out  # an old local ledger never stands in
    assert "Previous session ended with an omission: 2026-10-19T00:00:00Z health record missing" in out
    assert (tmp_path / "stop-hook-failures.log").exists()


def test_main_survives_missing_files_and_reports_the_coverage_line(tmp_path, capsys):
    assert sb.main(["--health-check", str(tmp_path / "none.md"), "--coverage", str(tmp_path / "none.json"),
                    "--core-health", str(tmp_path / "none2.json"), "--now", "2026-10-20T12:00:00Z"]) == 0
    assert "no completed Catch-up on record" in capsys.readouterr().out
    assert sb.main(["--coverage", str(tmp_path / "none.json"), "--coverage-line", "--now", "2026-10-20T12:00:00Z"]) == 0
    assert capsys.readouterr().out.strip().startswith("Coverage")


def test_age_wording_and_unreadable_timestamps():
    assert sb._age(0.2) == "under 1h ago" and sb._age(5) == "5h ago" and sb._age(100) == "4 days ago"
    text = sb.build_banner(now="2026-10-20T12:00:00Z", last_catch_up="garbage", entries={"x": {"last_success_at": "bad"}})
    assert "unreadable timestamp" in text


def test_sources_recorded_before_a_catch_up_elsewhere_are_not_reported_as_unfetched():
    """The coverage file is per machine; health-check.md is shared.  A newer Catch-up with no per-source record must
    not make this machine's old timestamps read as 'not fetched for days', nor be attributed to another machine."""
    entries = {"gmail": {"last_success_at": "2026-09-20T00:00:00Z", "last_run": {"at": "2026-09-20T00:00:00Z"}},
               "google_calendar": {"failing_since": "2026-09-20T00:00:00Z",
                                   "last_run": {"at": "2026-09-20T00:00:00Z"}}}
    out = sb.build_banner(now=NOW, last_catch_up="2026-10-11T15:50:00Z", entries=entries)
    assert "never fetched" not in out and "gmail 21 days" not in out
    assert "no per-source record" in out and "21 days ago" in out and "another machine" not in out


def _row(at="2026-10-11T00:00:00Z", positions=None, results=None, **extra):
    return {"status": "completed", "timestamp": at, "coverage_complete": False,
            "fetched_through": positions if positions is not None else {"rss": at},
            **({} if results is None else {"results": results}), **extra}


def _line(history, last=None):
    from lib.connector_coverage import CoverageStore, line_from_store

    class Store(CoverageStore):
        def load(self):
            return {"connectors": {}, "generated_at": "2026-10-12T00:00:00Z"}

        def current_run_id(self):
            return None
    return line_from_store(Store(), now=NOW, history=history, last_catch_up=last)


@pytest.mark.parametrize("latest", [
    {"status": "completed"},
    _row(results=["rss"]),
    _row(results={"rss": "complete", 3: "failed"}),
    _row(results={"rss": "invalid"}),
    _row(results={"rss": "complete"}, fetched_through=None),
    _row(at="yesterday"),
])
def test_an_unusable_latest_row_is_unknown_never_an_earlier_all_clear(latest):
    good = _row("2026-10-10T00:00:00Z", results={"rss": "complete"}, coverage_complete=True)
    line = _line([good, latest])
    assert "unknown" in line and "no all-clear" in line and "all required" not in line, line


def test_a_missing_history_row_is_unknown():
    good = _row(results={"rss": "complete"}, coverage_complete=True)
    assert "all required sources checked: rss." in _line([good], "2026-10-11T00:00:00Z")
    for history, last in (([good], "2026-10-11T12:00:00Z"), ([], None)):
        assert "unknown" in _line(history, last)


def test_complete_without_its_position_is_incomplete():
    line = _line([_row(positions={}, results={"rss": "complete"}, coverage_complete=True)])
    assert "rss incomplete" in line and "all required" not in line, line


def test_a_first_capped_fetch_says_behind_since():
    history = [_row(positions={"gmail": "2026-09-27T00:00:00Z"}, results={"gmail": "capped"})]
    assert "gmail capped (behind since 2026-09-27)" in _line(history)


def test_legacy_rows_never_claim_an_outcome():
    history = [_row("2026-10-11T00:00:00Z", {"gmail": "2026-10-11T00:00:00Z", "rss": "2026-09-27T00:00:00Z"},
                    coverage_complete=True)]
    assert _line(history) == (
        "Coverage (Catch-up 20h ago): outcomes were not recorded by that version, no all-clear; "
        "rss position did not advance; outcome unknown; fetched up to 2026-10-11 00:00 UTC: gmail.")


def test_banner_shows_problem_and_skipped_sources_whatever_their_age():
    from lib.connector_coverage import recorded_catch_up
    record = recorded_catch_up([_row(
        positions={"a": "2026-10-11T00:00:00Z", "b": "2026-10-10T00:00:00Z"},
        results={"a": "complete_with_held", "b": "failed", "c": "capped", "d": "disabled"})])
    out = sb.build_banner(now=NOW, last_catch_up="2026-10-11T00:00:00Z", entries={}, recorded=record)
    assert out.startswith("⚠ Last Catch-up: 20h ago; ") and "\n" not in out
    for text in ("a read, some mail held", "b failed", "c capped", "skipped: disabled d"):
        assert text in out


def test_catch_up_age_comes_from_history_when_health_is_missing_or_older(tmp_path, capsys):
    (tmp_path / "catch_up_runs.yaml").write_text(
        "- {status: completed, timestamp: '2026-10-11T19:00:00Z', coverage_complete: true,\n"
        "   fetched_through: {rss: '2026-10-11T19:00:00Z'}, results: {rss: complete}}\n", encoding="utf-8")
    health = tmp_path / "health-check.md"
    for text in (None, "---\nlast_catch_up: '2026-10-01T00:00:00Z'\n---\n"):
        if text:
            health.write_text(text, encoding="utf-8")
        assert sb.main(["--health-check", str(health), "--coverage", str(tmp_path / "none.json"),
                        "--core-health", str(tmp_path / "none2.json"), "--now", NOW]) == 0
        assert capsys.readouterr().out.strip() == "Last Catch-up: 1h ago."


def test_any_newer_health_record_means_the_row_is_missing():
    good = _row(results={"rss": "complete"}, coverage_complete=True)
    assert "unknown" in _line([good], "2026-10-11T00:00:01Z")


@pytest.mark.parametrize("status", ["failed", "capped", "refused", "unavailable"])
def test_a_non_success_result_is_never_a_fetch_whatever_the_position(status):
    from lib.connector_coverage import recorded_catch_up
    record = recorded_catch_up([_row(results={"rss": status})])
    assert record["sources"]["rss"] == (status, None)
    line = _line([_row(results={"rss": status})])
    assert line.startswith("Coverage (Catch-up 20h ago): ") and "fetched 20h" not in line, line


def test_capped_shows_the_retained_cursor_and_the_attempted_start():
    row = _row(positions={"gmail": "2026-08-01T00:00:00Z"}, results={"gmail": "capped"},
               attempted_since={"gmail": "2026-09-11T00:00:00Z"})
    assert "gmail capped (behind since 2026-08-01; attempted from 2026-09-11)" in _line([row])


def test_history_is_chosen_before_the_local_ledger_is_read():
    from lib.connector_coverage import CoverageStore, line_from_store

    class Broken(CoverageStore):
        def load(self):
            raise ValueError("ledger")
        current_run_id = load
    line = line_from_store(Broken(), now=NOW, history=[_row(results={"rss": "complete"}, coverage_complete=True)])
    assert line == "Coverage (fetched 20h ago): all required sources checked: rss.", line


def test_an_undecodable_health_file_still_reports_history(tmp_path, capsys):
    (tmp_path / "health-check.md").write_bytes(b"\xff\xfe\xfa")
    (tmp_path / "catch_up_runs.yaml").write_text(
        "- {status: completed, timestamp: '2026-10-11T19:00:00Z', coverage_complete: true,\n"
        "   fetched_through: {rss: '2026-10-11T19:00:00Z'}, results: {rss: complete}}\n", encoding="utf-8")
    assert sb.main(["--health-check", str(tmp_path / "health-check.md"), "--coverage", str(tmp_path / "none.json"),
                    "--core-health", str(tmp_path / "none2.json"), "--now", NOW]) == 0
    assert capsys.readouterr().out.strip() == "Last Catch-up: 1h ago."


def test_sources_recorded_with_the_latest_catch_up_are_still_listed():
    entries = {"gmail": {"last_success_at": "2026-10-09T00:00:00Z", "last_run": {"at": "2026-10-11T15:50:00Z"}},
               "google_calendar": {"failing_since": "2026-10-10T00:00:00Z",
                                   "last_run": {"at": "2026-10-11T15:50:00Z"}}}
    out = sb.build_banner(now=NOW, last_catch_up="2026-10-11T15:50:00Z", entries=entries)
    assert "gmail 2 days" in out and "google_calendar never fetched successfully" in out
    assert "another machine" not in out


def test_banner_handles_invalid_recorded_run_and_source_timestamps():
    entries = {"gmail": {"last_run": {"at": "invalid"}, "last_success_at": "invalid"},
               "calendar": {"last_success_at": "2026-10-01T00:00:00Z",
                            "last_run": {"at": "2026-10-11T00:00:00Z"}}}
    out = sb.build_banner(now=NOW, last_catch_up="2026-10-11T15:50:00Z", entries=entries)
    assert "calendar" in out and "gmail" not in out
    out = sb.build_banner(now=NOW, last_catch_up="invalid",
                          entries={"calendar": {"last_run": {"at": "2026-10-11T00:00:00Z"}}})
    assert "unreadable timestamp" in out and "another machine" not in out


@pytest.mark.parametrize("args", [
    ["--coverage-line", "--mychronicles-coverage"],
    ["--mychronicles-coverage", "--discover-mychronicles", "--backfill-mychronicles"],
    ["--check-mychronicles"],
])
def test_main_refuses_conflicting_or_unscoped_coverage_modes(args):
    with pytest.raises(SystemExit) as raised:
        sb.main(args)
    assert raised.value.code == 2


def test_main_reports_coverage_and_banner_failures_without_raising(tmp_path, monkeypatch, capsys):
    def fail(*_args, **_kwargs):
        raise RuntimeError("synthetic")
    monkeypatch.setattr(sb, "build_banner", fail)
    assert sb.main(["--health-check", str(tmp_path / "missing"), "--coverage", str(tmp_path / "missing")]) == 0
    assert "Last Catch-up: unknown (RuntimeError)" in capsys.readouterr().out
    from lib import connector_coverage
    monkeypatch.setattr(connector_coverage, "line_from_store", fail)
    assert sb.main(["--coverage", str(tmp_path / "missing"), "--coverage-line"]) == 0
    assert "Coverage: unknown (RuntimeError)" in capsys.readouterr().out


@pytest.mark.parametrize("option", [
    "--discover-mychronicles", "--backfill-mychronicles",
])
def test_main_dispatches_archive_coverage_options(tmp_path, monkeypatch, capsys, option):
    import sys
    from types import SimpleNamespace

    from lib import connector_coverage

    calls = []
    monkeypatch.setitem(sys.modules, "mychronicles", SimpleNamespace(
        catchup_coverage=lambda **kwargs: calls.append(kwargs) or "synthetic",
    ))
    monkeypatch.setattr(connector_coverage, "line_from_store",
                        lambda _store, **kwargs: kwargs["archive_result"])
    assert sb.main(["--coverage", str(tmp_path / "missing"), "--mychronicles-coverage", option]) == 0
    assert calls == [{"discover": True} if option.startswith("--discover") else {"backfill": True}]
    assert capsys.readouterr().out.strip() == "synthetic"


def test_archive_alias_is_local_opt_in(monkeypatch, capsys):
    from lib import connector_coverage
    from types import SimpleNamespace
    import sys

    monkeypatch.setattr(sb, "private_override", lambda *_: "")
    with pytest.raises(SystemExit) as refused:
        sb.main(["--mychronicles-coverage", "--discover-archivelegacy"])
    assert refused.value.code == 2
    monkeypatch.setattr(sb, "private_override", lambda *_: "archivelegacy")
    monkeypatch.setitem(sys.modules, "mychronicles", SimpleNamespace(
        catchup_coverage=lambda *, discover: "local alias routed" if discover else "",
    ))
    monkeypatch.setattr(connector_coverage, "line_from_store",
                        lambda _store, **kwargs: kwargs["archive_result"])
    assert sb.main(["--mychronicles-coverage", "--discover-archivelegacy"]) == 0
    assert capsys.readouterr().out.strip() == "local alias routed"
