"""Synthetic RSS and Atom Coverage contracts."""

import json
import urllib.error
from datetime import datetime, timezone

import pytest

from catchup_core.adapters import fetch_via_handler
from catchup_core.contracts import CoverageStatus
from connectors import rss_feed
from lib import connector_coverage as coverage


def _rss(*items):
    return '<rss version="2.0"><channel><title>Synthetic</title>' + "".join(items) + "</channel></rss>"


def _rss_channel(channel, *items):
    return '<rss version="2.0"><channel><title>Synthetic</title>' + channel + "".join(items) + "</channel></rss>"


def _rss_item(ident="1", date="Tue, 01 Dec 2026 00:00:00 GMT"):
    return (f"<item><title>Item</title><guid>{ident}</guid>"
            f"<pubDate>{date}</pubDate></item>")


def _atom(*entries):
    return ('<feed xmlns="http://www.w3.org/2005/Atom"><title>Synthetic</title>'
            + "".join(entries) + "</feed>")


def _atom_entry(ident="1", date="2026-12-01T00:00:00Z"):
    return (f"<entry><title>Item</title><id>{ident}</id>"
            f"<updated>{date}</updated></entry>")


def _feed(tag):
    return {"url": f"https://{tag}.example.invalid/feed", "tag": tag}


def _setup(tmp_path, monkeypatch, feeds):
    monkeypatch.setattr(coverage, "default_path", lambda: tmp_path / "coverage.json")
    monkeypatch.setattr(rss_feed, "_fetch_feed_text", lambda url, timeout=10: feeds[url.split("/")[2].split(".")[0]])


def _fetch(tags, max_results=25, since="2026-11-01"):
    return fetch_via_handler(
        "rss_feed", "personal", rss_feed.fetch, since=since,
        auth_context={"feeds": [_feed(tag) for tag in tags]}, fetch_kwargs={"max_results": max_results},
    )


def _stored(tmp_path):
    return json.loads(next((tmp_path / "catchup_coverage").glob("*.json")).read_text())


def test_rss_failure_names_feed_in_coverage_and_stderr(tmp_path, monkeypatch, capsys):
    def fetch(url, timeout=10):
        if "bad" in url:
            raise urllib.error.URLError("private transport details")
        return _rss(_rss_item())

    monkeypatch.setattr(coverage, "default_path", lambda: tmp_path / "coverage.json")
    monkeypatch.setattr(rss_feed, "_fetch_feed_text", fetch)
    result = _fetch(["good", "bad"])
    assert result.status == CoverageStatus.DEGRADED
    assert len(result.records) == 1
    assert result.blind_spots == ("rss:bad: failed (fetch error: URLError)",)
    stderr = capsys.readouterr().err
    assert "rss:bad" in stderr
    assert "private transport details" not in stderr
    assert "rss:good" in str(_stored(tmp_path)["connectors"]["rss_feed"]["last_run"]["scopes"])


@pytest.mark.parametrize("xml", ["<rss><channel>", "<html/>"])
def test_rss_parse_failure_is_named(tmp_path, monkeypatch, capsys, xml):
    _setup(tmp_path, monkeypatch, {"bad": xml, "good": _rss(_rss_item())})
    result = _fetch(["bad", "good"])
    assert result.status == CoverageStatus.DEGRADED
    assert result.blind_spots == ("rss:bad: failed (parse error: invalid feed XML)",)
    assert "rss:bad" in capsys.readouterr().err


@pytest.mark.parametrize(("xml", "expected"), [
    (_atom(_atom_entry(date="2026-12-01T01:30:00+02:00")), "2026-11-30T23:30:00+00:00"),
    (_atom(_atom_entry(date="2026-12-01T01:30:00.123456-03:00")), "2026-12-01T04:30:00.123456+00:00"),
    (_atom(_atom_entry(date="2026-12-01T01:30:00Z")), "2026-12-01T01:30:00+00:00"),
    (_atom(_atom_entry(date="2026-12-01T01:30:00")), "2026-12-01T01:30:00+00:00"),
    (_atom(_atom_entry(date="2026-12-01")), "2026-12-01T00:00:00+00:00"),
    (_rss(_rss_item(date="Tue, 01 Dec 2026 01:30:00 -0000")), "2026-12-01T01:30:00+00:00"),
])
def test_rss_dates_preserve_offsets_and_are_utc(tmp_path, monkeypatch, xml, expected):
    _setup(tmp_path, monkeypatch, {"good": xml})
    result = _fetch(["good"], since="2026-01-01")
    assert result.status == CoverageStatus.COMPLETE
    assert [item.occurred_at for item in result.records] == [expected]


def test_rss_since_compares_offset_aware_instants(tmp_path, monkeypatch):
    _setup(tmp_path, monkeypatch, {"good": _atom(
        _atom_entry("old", "2026-12-01T01:30:00+02:00"),
        _atom_entry("new", "2026-12-01T00:30:00Z"),
    )})
    result = _fetch(["good"], since="2026-12-01T00:00:00Z")
    assert [item.upstream_id for item in result.records] == ["new"]
    assert result.status == CoverageStatus.COMPLETE


@pytest.mark.parametrize("xml", [
    _rss(_rss_item("old", "Tue, 01 Dec 2026 00:00:00 GMT")),
    _atom(_atom_entry("old", "2026-12-01T00:00:00Z")),
])
def test_rss_since_excludes_older_items(tmp_path, monkeypatch, xml):
    _setup(tmp_path, monkeypatch, {"good": xml})
    result = _fetch(["good"], since="2026-12-02")
    assert result.status == CoverageStatus.COMPLETE
    assert not result.records


@pytest.mark.parametrize("xml", [
    _rss("<item><title>Undated</title><guid>undated</guid></item>"),
    _atom("<entry><title>Undated</title><id>undated</id></entry>"),
])
def test_rss_missing_dates_do_not_fail_a_well_formed_feed(tmp_path, monkeypatch, capsys, xml):
    _setup(tmp_path, monkeypatch, {"undated": xml})
    result = _fetch(["undated"])
    assert not result.records
    assert result.status == CoverageStatus.DEGRADED
    assert result.blind_spots == ("rss:undated: truncated (missing dates: 1)",)
    assert "rss:undated" in capsys.readouterr().err


def test_rss_invalid_date_and_invalid_id_are_named(tmp_path, monkeypatch, capsys):
    _setup(tmp_path, monkeypatch, {"bad": _rss(_rss_item("invalid", "not-a-date"), _rss_item("", "Tue, 01 Dec 2026 00:00:00 GMT"))})
    result = _fetch(["bad"])
    assert result.status == CoverageStatus.DEGRADED
    assert result.blind_spots == ("rss:bad: truncated (invalid dates: 1)", "rss:bad: truncated (record validation failed: missing id: 1)", "1 record(s) rejected by the validator")
    assert "rss:bad" in capsys.readouterr().err


@pytest.mark.parametrize("xml", [
    _rss(_rss_item(""), _rss_item(""), _rss_item("valid")),
    _atom(_atom_entry(""), _atom_entry(""), _atom_entry("valid")),
])
def test_rss_invalid_entries_do_not_fill_per_feed_or_global_cap(tmp_path, monkeypatch, capsys, xml):
    _setup(tmp_path, monkeypatch, {"bad": xml, "later": _rss(_rss_item("later"))})
    result = _fetch(["bad", "later"], max_results=1)
    assert [item.upstream_id for item in result.records] == ["valid"]
    assert result.status == CoverageStatus.DEGRADED
    assert result.blind_spots == (
        "rss:bad: truncated (record validation failed: missing id: 2)",
        "rss:later: truncated (max_results reached: 1)",
        "2 record(s) rejected by the validator",
    )
    assert "rss:bad" in capsys.readouterr().err
    assert _stored(tmp_path)["connectors"]["rss_feed"]["last_run"]["rejected"] == 2
    direct = list(rss_feed.fetch(since="2026-11-01", max_results=1,
                                 auth_context={"feeds": [_feed("bad")]}))
    assert [item["id"] for item in direct] == ["valid"]


@pytest.mark.parametrize("xml", [
    _rss(_rss_item(""), _rss_item(""), _rss_item("valid")),
    _atom(_atom_entry(""), _atom_entry(""), _atom_entry("valid")),
])
def test_rss_invalid_entries_before_valid_entry_with_cap_one(tmp_path, monkeypatch, xml):
    _setup(tmp_path, monkeypatch, {"bad": xml})
    result = _fetch(["bad"], max_results=1)
    assert [item.upstream_id for item in result.records] == ["valid"]
    assert result.blind_spots == (
        "rss:bad: truncated (record validation failed: missing id: 2)",
        "2 record(s) rejected by the validator",
    )


@pytest.mark.parametrize("url", [None, "", " ", 12, [], {}])
def test_rss_bad_url_does_not_abort_remaining_feeds(tmp_path, monkeypatch, capsys, url):
    _setup(tmp_path, monkeypatch, {"good": _rss(_rss_item("valid"))})
    feeds = [{"tag": "bad", "url": url}, _feed("good")]
    result = fetch_via_handler("rss_feed", "personal", rss_feed.fetch, since="2026-11-01",
                               auth_context={"feeds": feeds})
    assert [item.upstream_id for item in result.records] == ["valid"]
    assert result.status == CoverageStatus.DEGRADED
    reason = "feed URL missing" if url in (None, "", " ") else "feed URL invalid"
    assert result.blind_spots == (f"rss:bad: failed ({reason})",)
    assert "rss:bad" in capsys.readouterr().err
    assert rss_feed.health_check({"feeds": feeds})


def test_rss_truncation_is_per_feed_and_fair(tmp_path, monkeypatch, capsys):
    _setup(tmp_path, monkeypatch, {
        "first": _rss(*(_rss_item(str(n)) for n in range(4))),
        "empty": _rss(),
        "last": _rss(_rss_item("last")),
    })
    result = _fetch(["first", "empty", "last"], max_results=3)
    assert result.status == CoverageStatus.DEGRADED
    assert [item.upstream_id for item in result.records] == ["0", "last", "1"]
    assert result.blind_spots == ("rss:first: truncated (max_results reached: 2)",)
    assert "rss:first" in capsys.readouterr().err
    assert _stored(tmp_path)["connectors"]["rss_feed"]["last_run"]["scopes"][1]["status"] == "complete"


@pytest.mark.parametrize(("tags", "expected"), [
    (["first", "second"], ["first-0", "second-0"]),
    (["first", "second", "third"], ["first-0", "second-0", "third-0"]),
])
def test_rss_reserves_capacity_for_every_later_productive_feed(tmp_path, monkeypatch, tags, expected):
    _setup(tmp_path, monkeypatch, {
        tag: _rss(_rss_item(f"{tag}-0"), _rss_item(f"{tag}-1"), _rss_item(f"{tag}-2"))
        for tag in tags
    })
    result = _fetch(tags, max_results=len(tags))
    assert [item.upstream_id for item in result.records] == expected
    assert result.status == CoverageStatus.DEGRADED


@pytest.mark.parametrize("xml", [
    _rss(*(_rss_item(str(n)) for n in range(3))),
    _atom(*(_atom_entry(str(n)) for n in range(3))),
])
def test_rss_parser_bounds_and_reports_all_overflow(tmp_path, monkeypatch, xml):
    _setup(tmp_path, monkeypatch, {"good": xml})
    result = _fetch(["good"], max_results=1)
    assert [item.upstream_id for item in result.records] == ["0"]
    assert result.blind_spots == ("rss:good: truncated (max_results reached: 2)",)


def test_rss_empty_feed_and_unconfigured_scope_are_complete(tmp_path, monkeypatch, capsys):
    _setup(tmp_path, monkeypatch, {"empty": _rss()})
    result = _fetch(["empty"])
    assert result.status == CoverageStatus.COMPLETE
    assert result.records == ()
    assert not capsys.readouterr().err
    assert _fetch([]).status == CoverageStatus.COMPLETE
    assert rss_feed._parse_iso_date("not-a-date") is None
    assert rss_feed._parse_iso_date("") is None
    assert rss_feed._parse_rfc2822_date("") is None
    assert rss_feed._parse_rfc2822_date("not-a-date") is None
    assert rss_feed._since_to_datetime("") is None
    assert rss_feed._since_to_datetime("invalid") is None
    assert rss_feed._since_to_datetime("1d") < datetime.now(timezone.utc)


def test_rss_http_and_missing_url_are_named(tmp_path, monkeypatch, capsys):
    calls = []
    def fetch(url, timeout=10):
        calls.append(url)
        raise urllib.error.HTTPError(url, 503, "private transport details", {}, None)

    monkeypatch.setattr(coverage, "default_path", lambda: tmp_path / "coverage.json")
    monkeypatch.setattr(rss_feed, "_fetch_feed_text", fetch)
    monkeypatch.setattr(rss_feed.time, "sleep", lambda delay: None)
    result = fetch_via_handler("rss_feed", "personal", rss_feed.fetch, since="2026-11-01",
                               auth_context={"feeds": [_feed("http"), {"tag": "missing"}]})
    assert calls == [_feed("http")["url"], _feed("http")["url"]]
    assert result.status == CoverageStatus.DEGRADED
    assert result.blind_spots == ("rss:http: failed (fetch error: HTTPError 503)",
                                  "rss:missing: failed (feed URL missing)")
    stderr = capsys.readouterr().err
    assert "rss:http" in stderr and "rss:missing" in stderr
    assert "private transport details" not in stderr


def test_rss_atom_link_and_health_check(tmp_path, monkeypatch):
    xml = _atom('<entry><title>Item</title><id>id</id><updated>2026-12-01T00:00:00Z</updated>'
                '<link href="https://example.invalid/first"/><link rel="alternate" href="https://example.invalid/second"/>'
                '<content>content</content></entry>')
    _setup(tmp_path, monkeypatch, {"good": xml})
    result = _fetch(["good"])
    assert result.status == CoverageStatus.COMPLETE
    assert result.records[0].text == "Item\ncontent"
    assert rss_feed.health_check({"feeds": [_feed("good")]})
    assert rss_feed.health_check({})
    assert not rss_feed.health_check({"feeds": [{"tag": "missing"}]})
    assert list(rss_feed.fetch(since="2026-11-01", auth_context={"feeds": [_feed("good")]},
                               source_tag=""))[0]["source"] == "good"


def test_rss_legacy_pipeline_keeps_named_validation_rejection(tmp_path, monkeypatch, capsys):
    import pipeline

    _setup(tmp_path, monkeypatch, {"bad": _rss(_rss_item(""))})
    collector = coverage.CoverageCollector()
    name, lines, elapsed, error = pipeline._fetch_one(
        "rss_feed", rss_feed, {"feeds": [_feed("bad")]}, {"max_results": 25}, {},
        since="2026-11-01", coverage=collector,
    )
    assert name == "rss_feed" and lines == [] and elapsed >= 0 and error is None
    run = collector.runs[0]
    assert run.status() == "degraded" and run.rejected == 1
    assert run.scopes[0].scope == "rss:bad"
    assert run.scopes[0].reason == "record validation failed: missing id: 1"
    assert run.rejection_reasons == ["rss:bad: record validation failed: missing id"]
    stderr = capsys.readouterr().err
    assert "rss:bad" in stderr and "record validation failed: missing id" in stderr


def test_rss_deadline_bounds_each_feed_and_names_unattempted_feeds(tmp_path, monkeypatch):
    from itertools import chain, repeat
    from unittest.mock import patch

    monkeypatch.setattr(coverage, "default_path", lambda: tmp_path / "coverage.json")
    calls = []

    def fetch(url, timeout):
        calls.append((url, timeout))
        if "first" in url:
            return _rss(_rss_item())
        raise TimeoutError("synthetic timeout")

    monkeypatch.setattr(rss_feed, "_fetch_feed_text", fetch)
    with patch("lib.retry.time.monotonic", side_effect=chain([10.0, 10.0, 10.5, 10.5, 10.5, 10.5, 10.5, 11.0, 11.0, 12.0], repeat(12.0))):
        result = fetch_via_handler("rss_feed", "personal", rss_feed.fetch, since="2026-11-01",
                                   auth_context={"feeds": [_feed("first"), _feed("second"), _feed("third")]},
                                   fetch_kwargs={"deadline": 12.0, "timeout_seconds": 10})
    assert [item.upstream_id for item in result.records] == ["1"]
    assert calls == [(_feed("first")["url"], 2.0), (_feed("second")["url"], 1.5),
                     (_feed("second")["url"], 1.0)]
    assert result.blind_spots == ("rss:second: failed (fetch error: TimeoutError)",
                                  "rss:third: truncated (collection deadline exhausted)")


def test_rss_streams_completed_feed_before_later_timeout(monkeypatch):
    calls = []
    def fetch(url, timeout):
        calls.append(url)
        if "first" in url:
            return _rss(_rss_item("one"), _rss_item("two"))
        raise TimeoutError("synthetic timeout")

    monkeypatch.setattr(rss_feed, "_fetch_feed_text", fetch)
    records = rss_feed.fetch(since="2026-11-01", feeds=[_feed("first"), _feed("second")],
                             deadline=__import__("time").monotonic() + 10)
    assert next(records)["id"] == "one"
    assert calls == [_feed("first")["url"]]
    assert next(records)["id"] == "two"
    assert calls == [_feed("first")["url"]]
    assert list(records) == []
    assert len(calls) == 3


def test_rss_channel_date_fallback_is_marked_and_filtered(tmp_path, monkeypatch):
    channel = "<pubDate>Wed, 23 Dec 2026 06:46:52 GMT</pubDate>"
    undated = '<item><title>Trending</title><link>https://example.invalid/item</link></item>'
    _setup(tmp_path, monkeypatch, {"good": _rss_channel(channel, undated, _rss_item("own"))})
    direct = list(rss_feed.fetch(since="2026-12-02", feeds=[_feed("good")]))
    assert [(item["id"], item["date_iso"], item.get("date_basis")) for item in direct] == [
        ("https://example.invalid/item", "2026-12-23T06:46:52+00:00", "feed"),
    ]
    result = _fetch(["good"], since="2026-12-24")
    assert result.status == CoverageStatus.COMPLETE and not result.records


def test_rss_twenty_link_only_items_are_complete(tmp_path, monkeypatch):
    channel = "<pubDate>Wed, 23 Dec 2026 06:46:52 GMT</pubDate>"
    items = [f"<item><title>Item {n}</title><link>https://example.invalid/{n}</link></item>"
             for n in range(20)]
    _setup(tmp_path, monkeypatch, {"trending": _rss_channel(channel, *items)})
    direct = list(rss_feed.fetch(since="2026-12-23", feeds=[_feed("trending")]))
    assert len(direct) == 20
    assert all(item["date_basis"] == "feed" for item in direct)
    assert _fetch(["trending"]).status == CoverageStatus.COMPLETE


@pytest.mark.parametrize("channel", ["", "<pubDate>bad</pubDate>", "<lastBuildDate>Wed, 23 Dec 2026 06:46:52 GMT</lastBuildDate>"])
def test_rss_invalid_item_date_stays_an_issue_and_no_lastbuild_fallback(tmp_path, monkeypatch, channel):
    undated = '<item><title>Trending</title><link>https://example.invalid/item</link></item>'
    _setup(tmp_path, monkeypatch, {"bad": _rss_channel(channel, undated, _rss_item("invalid", "bad"))})
    result = _fetch(["bad"])
    assert not result.records
    assert result.blind_spots == ("rss:bad: truncated (missing dates: 1)",
                                  "rss:bad: truncated (invalid dates: 1)")


def test_rss_invalid_item_date_is_not_replaced_by_valid_channel(tmp_path, monkeypatch):
    channel = "<pubDate>Wed, 23 Dec 2026 06:46:52 GMT</pubDate>"
    _setup(tmp_path, monkeypatch, {"bad": _rss_channel(channel, _rss_item("invalid", "bad"))})
    result = _fetch(["bad"])
    assert not result.records
    assert result.blind_spots == ("rss:bad: truncated (invalid dates: 1)",)


def test_rss_dc_date_precedes_channel_and_invalid_dc_is_an_issue(tmp_path, monkeypatch):
    channel = "<pubDate>Wed, 23 Dec 2026 06:46:52 GMT</pubDate>"
    def item(ident, dc):
        return (f'<item><guid>{ident}</guid><dc:date>{dc}</dc:date></item>')
    xml = _rss_channel(channel, item("dc", "2026-12-22T01:30:00+02:00"),
                       item("invalid", "not-a-date"), item("empty", ""),
                       '<item><guid>fallback</guid></item>').replace(
                           '<rss version="2.0">', '<rss version="2.0" xmlns:dc="http://purl.org/dc/elements/1.1/">')
    _setup(tmp_path, monkeypatch, {"good": xml})
    direct = list(rss_feed.fetch(since="2026-12-01", feeds=[_feed("good")]))
    assert [(item["id"], item["date_iso"], item.get("date_basis")) for item in direct] == [
        ("dc", "2026-12-21T23:30:00+00:00", None),
        ("fallback", "2026-12-23T06:46:52+00:00", "feed"),
    ]
    assert _fetch(["good"]).blind_spots == ("rss:good: truncated (invalid dates: 2)",)


@pytest.mark.parametrize("deadline", [None, 100.0])
def test_rss_retry_extra_time_is_shared_across_feeds(tmp_path, monkeypatch, deadline):
    monkeypatch.setattr(coverage, "default_path", lambda: tmp_path / "coverage.json")
    now = [0.0]
    calls = []
    monkeypatch.setattr(rss_feed.time, "monotonic", lambda: now[0])
    monkeypatch.setattr(rss_feed.time, "sleep", lambda delay: now.__setitem__(0, now[0] + delay))
    def fetch(url, timeout):
        calls.append((url, timeout))
        if len([call for call in calls if call[0] == url]) == 1:
            raise urllib.error.HTTPError(url, 502, "synthetic", {}, None)
        now[0] += min(timeout, 10)
        raise urllib.error.HTTPError(url, 502, "synthetic", {}, None)
    monkeypatch.setattr(rss_feed, "_fetch_feed_text", fetch)
    result = fetch_via_handler("rss_feed", "personal", rss_feed.fetch, since="2026-11-01",
                               auth_context={"feeds": [_feed(tag) for tag in ("one", "two", "three")]},
                               fetch_kwargs={"deadline": deadline} if deadline is not None else {})
    assert [call[0] for call in calls] == [_feed("one")["url"], _feed("one")["url"],
                                            _feed("two")["url"], _feed("two")["url"],
                                            _feed("three")["url"]]
    assert calls[1][1] == 10 and calls[3][1] == 9.5
    assert now[0] == 20
    assert result.blind_spots == tuple(f"rss:{tag}: failed (fetch error: HTTPError 502)"
                                       for tag in ("one", "two", "three"))


@pytest.mark.parametrize("failure", ["503", "502", "timeout", "404"])
def test_rss_retries_only_transient_errors_once(tmp_path, monkeypatch, failure):
    monkeypatch.setattr(coverage, "default_path", lambda: tmp_path / "coverage.json")
    sleeps = []
    calls = []
    monkeypatch.setattr(rss_feed.time, "sleep", sleeps.append)
    def fetch(url, timeout):
        calls.append((url, timeout))
        if len(calls) == 1:
            if failure == "timeout":
                raise TimeoutError("private timeout")
            raise urllib.error.HTTPError(url, int(failure), "private detail", {}, None)
        return _rss(_rss_item())
    monkeypatch.setattr(rss_feed, "_fetch_feed_text", fetch)
    result = _fetch(["retry"])
    if failure == "404":
        assert calls == [(_feed("retry")["url"], 10)] and not sleeps
        assert result.blind_spots == ("rss:retry: failed (fetch error: HTTPError 404)",)
    else:
        assert len(calls) == 2 and sleeps == [0.25]
        assert [item.upstream_id for item in result.records] == ["1"]
        assert result.status == CoverageStatus.COMPLETE


def test_rss_retry_exhaustion_is_named_and_bounded(tmp_path, monkeypatch):
    from itertools import chain, repeat
    from unittest.mock import patch
    monkeypatch.setattr(coverage, "default_path", lambda: tmp_path / "coverage.json")
    calls = []
    def fetch(url, timeout):
        calls.append((url, timeout))
        raise urllib.error.HTTPError(url, 502, "private", {}, None)
    monkeypatch.setattr(rss_feed, "_fetch_feed_text", fetch)
    monkeypatch.setattr(rss_feed.time, "sleep", lambda delay: None)
    with patch("lib.retry.time.monotonic", side_effect=chain([10.0, 10.0, 10.5, 11.0, 11.0], repeat(11.0))):
        result = fetch_via_handler("rss_feed", "personal", rss_feed.fetch, since="2026-11-01",
                                   auth_context={"feeds": [_feed("bad"), _feed("later")]},
                                   fetch_kwargs={"deadline": 11.0})
    assert calls == [(_feed("bad")["url"], 1.0)]
    assert result.blind_spots == ("rss:bad: failed (fetch error: HTTPError 502)",
                                  "rss:later: truncated (collection deadline exhausted)")


def test_rss_held_cap_repeats_the_same_window_and_ids(tmp_path, monkeypatch):
    items = [_rss_item(str(n), "Wed, 23 Dec 2026 06:46:52 GMT") for n in range(101)]
    _setup(tmp_path, monkeypatch, {"large": _rss(*items)})
    from lib.connector_coverage import ConnectorRun, positions_after
    old = "2026-12-20T00:00:00Z"
    end = "2026-12-24T00:00:00Z"
    for _ in range(2):
        collector = coverage.CoverageCollector()
        with collector.track("rss_feed") as tracker:
            records = list(rss_feed.fetch(since=old, max_results=100, feeds=[_feed("large")]))
        assert [item["id"] for item in records] == [str(n) for n in range(100)]
        run = ConnectorRun("rss_feed", len(records), 0, [], None, tracker.scopes, 0)
        assert run.status() == "degraded"
        assert [(scope.status, scope.reason) for scope in run.scopes] == [
            ("truncated", "max_results reached: 1"),
        ]
        positions = positions_after([{"status": "completed", "fetched_through": {"rss_feed": old}}],
                                    {"rss_feed": run}, end)
        assert positions["rss_feed"] == old


def test_rss_lost_items_survive_retry_until_acknowledged(tmp_path, monkeypatch):
    items = [_rss_item(str(n), "Wed, 23 Dec 2026 06:46:52 GMT") for n in range(105)]
    _setup(tmp_path, monkeypatch, {"large": _rss(*items)})
    monkeypatch.setenv("ARTHA_LOCAL_DIR", str(tmp_path))
    store = coverage.CoverageStore()
    for _ in range(2):
        collector = coverage.CoverageCollector()
        with collector.track("rss_feed"):
            assert len(list(rss_feed.fetch(since="2026-12-20T00:00:00Z", max_results=100,
                                          feeds=[_feed("large")]))) == 100
    pending = store.rss_loss_notices()
    assert list(pending.values()) == ["RSS large: at least 5 items lost from collection at the item limit"]
    assert store.rss_loss_notices() == pending
    store.acknowledge_rss_loss(pending)
    assert not store.rss_loss_notices()


@pytest.mark.parametrize("returns_skipped_items", [True, False])
def test_rss_recovery_distinguishes_recovered_from_rolled_off_items(tmp_path, monkeypatch, returns_skipped_items):
    items = [_rss_item(str(n), "Wed, 23 Dec 2026 06:46:52 GMT") for n in range(105)]
    feeds = {"news": _rss(*items)}
    _setup(tmp_path, monkeypatch, feeds)
    store = coverage.CoverageStore()
    kwargs = {"since": "2026-12-20T00:00:00Z", "max_results": 100, "feeds": [_feed("news")]}
    list(rss_feed.fetch(**kwargs))
    assert "at least 5 items lost" in coverage.line_from_store(store)
    feeds.pop("news")  # Synthetic fetch error during the held window.
    assert list(rss_feed.fetch(**kwargs)) == []
    assert store.rss_loss_notices()
    feeds["news"] = _rss(*(items[100:] if returns_skipped_items else items[:100]))
    list(rss_feed.fetch(**kwargs))
    assert bool(store.rss_loss_notices()) is not returns_skipped_items


def test_rss_does_not_report_previously_emitted_items_as_lost(tmp_path, monkeypatch):
    date = "Wed, 23 Dec 2026 06:46:52 GMT"
    feeds = {"news": _rss(_rss_item("old", date))}
    _setup(tmp_path, monkeypatch, feeds)
    config = {"since": "2026-12-20T00:00:00Z", "max_results": 1, "feeds": [_feed("news")]}
    list(rss_feed.fetch(**config))
    feeds["news"] = _rss(_rss_item("new", date), _rss_item("old", date))
    assert [item["id"] for item in rss_feed.fetch(**config)] == ["new"]
    assert not coverage.CoverageStore().rss_loss_notices()
