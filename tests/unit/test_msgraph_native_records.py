"""Native Graph fields retain their provider meaning."""
from datetime import datetime

import pytest

from connectors import msgraph_calendar, msgraph_email


@pytest.mark.parametrize("stamp", [
    "2026-11-03T09:00:00-05:00", "2026-11-03T09:00:00+01:00",
    "2026-11-03T17:00:00Z", "2026-11-03T17:00:00.1234567",
])
def test_calendar_preserves_real_timestamp_offsets(stamp):
    event = msgraph_calendar._parse_event({
        "id": "synthetic", "subject": "Synthetic meeting",
        "start": {"dateTime": stamp, "timeZone": "UTC"},
        "end": {"dateTime": stamp, "timeZone": "UTC"},
    })
    parsed = datetime.fromisoformat(event["start"].replace("Z", "+00:00"))
    expected = datetime.fromisoformat(stamp.replace("Z", "+00:00"))
    if expected.tzinfo is not None:
        assert parsed == expected
        assert parsed.utcoffset() == expected.utcoffset()
    else:
        assert parsed.utcoffset().total_seconds() == 0


def test_calendar_converts_supplied_windows_timezone_without_assuming_utc():
    event = msgraph_calendar._parse_event({
        "id": "synthetic",
        "start": {"dateTime": "2026-11-03T09:00:00", "timeZone": "W. Europe Standard Time"},
        "end": {"dateTime": "2026-11-03T10:00:00", "timeZone": "W. Europe Standard Time"},
    })
    assert event["start"] == "2026-11-03T09:00:00+01:00"
    assert event["end"] == "2026-11-03T10:00:00+01:00"


def test_calendar_refuses_unqualified_time_without_timezone_hint():
    with pytest.raises(ValueError, match="timezone"):
        msgraph_calendar._parse_event({
            "id": "synthetic",
            "start": {"dateTime": "2026-11-03T09:00:00"},
            "end": {"dateTime": "2026-11-03T10:00:00"},
        })


@pytest.mark.parametrize("read", [True, False])
def test_email_exposes_native_read_importance_folder_and_received_fields(read):
    record = msgraph_email._parse_message({
        "id": "synthetic", "subject": "Synthetic message",
        "receivedDateTime": "2026-11-03T17:00:00Z",
        "isRead": read, "importance": "high",
        "body": {"contentType": "text", "content": "Synthetic body"},
    }, folder="inbox")
    assert record["is_read"] is read
    assert record["importance"] == "high"
    assert record["folder"] == "inbox"
    assert record["received"] == record["date_iso"]
    assert "needs_response" not in record


def test_missing_email_read_status_is_unknown_not_unread():
    record = msgraph_email._parse_message({"id": "synthetic"})
    assert record["is_read"] is None


@pytest.mark.parametrize("bound", ["since", "before"])
def test_email_window_bounds_require_timezone(bound):
    bounds = {
        "since": "2026-11-03T00:00:00Z",
        "before": "2026-11-04T00:00:00Z",
    }
    bounds[bound] = bounds[bound].removesuffix("Z")
    with pytest.raises(ValueError, match="offset-aware"):
        list(msgraph_email.fetch(
            since=bounds["since"],
            before=bounds["before"],
            max_results=1,
            auth_context={"access_token": "synthetic"},
        ))


def test_email_rejects_returned_timestamp_outside_frozen_window(monkeypatch):
    from lib import msgraph
    from lib import connector_coverage as cc

    monkeypatch.setattr(msgraph, "_graph_get", lambda *_args, **_kwargs: {
        "value": [{
            "id": "late",
            "receivedDateTime": "2026-11-04T17:00:00Z",
        }],
    })
    collector = cc.CoverageCollector()
    with collector.track("outlook_email") as tracker:
        list(msgraph_email.fetch(
            since="2026-11-03T00:00:00Z",
            before="2026-11-04T00:00:00Z",
            max_results=1,
            auth_context={"access_token": "synthetic"},
        ))

    scope = tracker.scopes[0]
    assert scope.status == "truncated"
    assert scope.records == 1


def _graph_until_run(monkeypatch, received):
    from lib import msgraph
    from lib import connector_coverage as cc

    filters = []

    def graph_get(*args, **_kwargs):
        params = next((a for a in args if isinstance(a, dict)), {})
        filters.append(params.get("$filter"))
        if args[1] == "/me/messages/m":
            return {"id": "m", "receivedDateTime": received}
        return {"value": [{"id": "m", "receivedDateTime": received}]}

    monkeypatch.setattr(msgraph, "_graph_get", graph_get)
    collector = cc.CoverageCollector()
    with collector.track("outlook_email") as tracker:
        records = list(msgraph_email.fetch(
            since="2026-11-03T00:00:00Z",
            until="2026-11-04T00:00:00Z",
            max_results=5,
            auth_context={"access_token": "synthetic"},
        ))
    return filters, records, tracker.scopes[0]


def test_rl7_outlook_until_is_enforced_in_query_and_records(monkeypatch):
    filters, records, scope = _graph_until_run(monkeypatch, "2026-11-04T00:00:00Z")
    assert "receivedDateTime gt 2026-11-03T00:00:00Z" in filters[0]
    assert "receivedDateTime le 2026-11-04T00:00:00Z" in filters[0]
    assert [record["id"] for record in records] == ["m"]
    assert scope.status == "complete"


@pytest.mark.parametrize("received", [
    "2026-11-04T00:00:01Z",
    "2026-11-03T00:00:00Z",
])
def test_rl7_outlook_records_outside_the_frozen_window_mark_it_incomplete(
    monkeypatch, received,
):
    _filters, records, scope = _graph_until_run(monkeypatch, received)
    assert records == []
    assert scope.status == "truncated"


def test_rl7_outlook_until_requires_an_offset(monkeypatch):
    with pytest.raises(ValueError, match="offset-aware"):
        list(msgraph_email.fetch(
            since="2026-11-03T00:00:00Z", until="2026-11-04T00:00:00",
            max_results=1, auth_context={"access_token": "synthetic"},
        ))


def test_outlook_deadline_bounds_graph_requests_and_retries(monkeypatch):
    from itertools import chain, repeat
    from unittest.mock import patch
    from lib import msgraph

    calls = []

    def graph_get(*args, **kwargs):
        calls.append(kwargs)
        if len(calls) == 1:
            exc = Exception("429 Too Many Requests (Retry-After: 60s)")
            exc.status_code = 429
            exc.headers = {"Retry-After": "60"}
            raise exc
        return {"value": []}

    monkeypatch.setattr(msgraph, "_graph_get", graph_get)
    with patch("lib.retry.time.monotonic", side_effect=chain([10.0, 10.0, 10.5], repeat(11.0))):
        list(msgraph_email.fetch(since="2026-11-03T00:00:00Z", max_results=1,
                                 auth_context={"access_token": "synthetic"}, deadline=11.0))
    assert len(calls) == 1 and calls[0]["timeout"] == 1.0


def test_graph_429_exposes_retry_after_and_bounds_real_request(monkeypatch):
    from unittest.mock import MagicMock, patch
    from lib import msgraph, retry

    response = MagicMock(status_code=429, headers={"Retry-After": "5"}, text="synthetic")
    get = MagicMock(return_value=response)
    monkeypatch.setattr("requests.get", get)
    with patch("lib.retry.time.monotonic", return_value=10.0):
        with pytest.raises(Exception, match="429 Too Many Requests") as caught:
            msgraph._graph_get("synthetic", "/me", deadline=12.0)
    assert get.call_args.kwargs["timeout"] == 2.0
    assert retry._http_status(caught.value) == 429
    assert retry._retry_after_seconds(caught.value, 10.0) == 5.0


@pytest.mark.parametrize("operation", ["json", "content", "redirect"])
def test_graph_deadline_bounds_slow_drip_response(monkeypatch, operation):
    from lib import msgraph

    now = [10.0]
    class Response:
        status_code = 200
        headers = {}
        def iter_content(self, chunk_size):
            yield b"x"
            now[0] += 2.0
            yield b"y"
        def close(self):
            pass
    monkeypatch.setattr(msgraph, "_raise_graph_response_error", lambda response, **kwargs: None)
    monkeypatch.setattr("requests.get", lambda *a, **k: Response())
    monkeypatch.setattr("lib.retry.time.monotonic", lambda: now[0])
    calls = {
        "json": lambda: msgraph._graph_get("synthetic", "/me", deadline=11.0),
        "content": lambda: msgraph._graph_get_content("synthetic", "/me", deadline=11.0),
        "redirect": lambda: msgraph._graph_get_full_url(
            "synthetic", "https://graph.microsoft.com/v1.0/me", deadline=11.0),
    }
    with pytest.raises(TimeoutError, match="deadline"):
        calls[operation]()
