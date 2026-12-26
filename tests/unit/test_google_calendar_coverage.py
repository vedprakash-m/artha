"""WP-02: Google Calendar handler reports scope outcomes and fetches the upcoming window."""
from __future__ import annotations

import sys
import types
import http.client
import zlib
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import MagicMock

import pytest

SCRIPTS = Path(__file__).resolve().parents[2] / "scripts"

from lib import connector_coverage as cc  # noqa: E402
import connectors.google_calendar as gcal  # noqa: E402


def _evt(i, day="2026-10-14"):
    return {"id": f"e{i}", "status": "confirmed", "summary": f"Event {i}",
            "start": {"dateTime": f"{day}T10:00:00+11:00"}, "end": {"dateTime": f"{day}T11:00:00+11:00"},
            "updated": f"{day}T09:00:00+11:00"}


class _Exec:
    def __init__(self, fn):
        self._fn = fn

    def execute(self):
        return self._fn()


class _FakeService:
    """calendars().get / events().list with scripted per-calendar behaviour."""

    def __init__(self, pages_by_cal, failing=(), recorder=None):
        self.pages_by_cal = pages_by_cal
        self.failing = set(failing)
        self.recorder = recorder if recorder is not None else []

    def calendars(self):

        class _C:
            def get(self, calendarId):
                return _Exec(lambda: {"summary": f"name-{calendarId}"})
        return _C()

    def events(self):
        outer = self

        class _E:
            def list(self, calendarId, pageToken=None, **kw):
                outer.recorder.append({"calendarId": calendarId, "pageToken": pageToken, **kw})

                def run():
                    if calendarId in outer.failing:
                        raise RuntimeError("403 forbidden")
                    pages = outer.pages_by_cal[calendarId]
                    idx = 0 if pageToken is None else int(pageToken)
                    page = {"items": pages[idx]}
                    if idx + 1 < len(pages):
                        page["nextPageToken"] = str(idx + 1)
                    return page
                return _Exec(run)
        return _E()


@pytest.fixture
def patched(monkeypatch):
    def install(service):
        mod = types.ModuleType("google_auth")
        mod.build_service = lambda *a, **k: service
        monkeypatch.setitem(sys.modules, "google_auth", mod)
        import lib.retry as retry  # noqa: PLC0415
        monkeypatch.setattr(retry, "with_retry", lambda fn, **kw: fn())
    return install


def _fetch(**kw):
    coll = cc.CoverageCollector()
    if kw.get("sync_changes") is True:
        kw.setdefault("until", "2030-01-01T00:00:00Z")
    with coll.track("google_calendar") as tr:
        recs = list(gcal.fetch(since=kw.pop("since", "2026-10-10T00:00:00Z"), auth_context={}, **kw))
    return recs, tr


def test_failed_calendar_is_reported_and_others_still_yield(patched):
    svc = _FakeService({"primary": [[_evt(1)]], "family": [[_evt(2)]]}, failing={"family"})
    patched(svc)
    recs, tr = _fetch(calendar_ids=["primary", "family"])
    assert [r["id"] for r in recs] == ["e1"]
    by_scope = {s.scope: s for s in tr.scopes}
    assert by_scope["calendar:primary"].status == "complete"
    assert by_scope["calendar:primary"].change_complete is False
    assert by_scope["calendar:family"].status == "failed"
    assert by_scope["calendar:family"].reason == 'provider request failed'


def test_all_pages_are_followed(patched):
    svc = _FakeService({"primary": [[_evt(1), _evt(2)], [_evt(3)], [_evt(4)]]})
    patched(svc)
    recs, tr = _fetch(calendar_ids=["primary"])
    assert sorted(r["id"] for r in recs) == ["e1", "e2", "e3", "e4"]
    assert tr.scopes[0].status == "complete" and tr.scopes[0].records == 4
    assert tr.scopes[0].change_complete is False


def test_page_cap_marks_scope_truncated(patched, monkeypatch):
    monkeypatch.setattr(gcal, "MAX_PAGES", 2)
    svc = _FakeService({"primary": [[_evt(1)], [_evt(2)], [_evt(3)]]})
    patched(svc)
    recs, tr = _fetch(calendar_ids=["primary"])
    assert len(recs) == 2
    assert tr.scopes[0].status == "truncated"


def test_long_gap_still_covers_the_upcoming_window(patched):
    rec = []
    svc = _FakeService({"primary": [[]]}, recorder=rec)
    patched(svc)
    long_ago = (datetime.now(timezone.utc) - timedelta(days=40)).strftime("%Y-%m-%dT%H:%M:%SZ")
    _fetch(since=long_ago, calendar_ids=["primary"], window_days=14)
    time_max = datetime.fromisoformat(rec[0]["timeMax"])
    assert time_max > datetime.now(timezone.utc) + timedelta(days=10), "window must reach into the future"


def test_confirmed_scope_freezes_exact_provider_window(patched):
    recorder = []
    patched(_FakeService({"primary": [[]]}, recorder=recorder))
    selected_end = "2030-01-03T00:00:00+00:00"

    _fetch(
        since="2030-01-01T00:00:00Z",
        window_end=selected_end,
        calendar_ids=["primary"],
    )

    assert recorder[0]["timeMin"] == "2030-01-01T00:00:00+00:00"
    assert recorder[0]["timeMax"] == "2030-01-03T00:00:00+00:00"


@pytest.mark.parametrize("window_end,match", [
    ("bad", "ISO-8601"),
    ("2030-01-01T00:00:00Z", "later"),
    ("2030-01-02T00:00:00", "later"),
])
def test_confirmed_scope_rejects_invalid_provider_window(patched, window_end, match):
    patched(_FakeService({"primary": [[]]}))
    with pytest.raises(ValueError, match=match):
        _fetch(
            since="2030-01-01T00:00:00Z",
            window_end=window_end,
            calendar_ids=["primary"],
        )


def test_confirmed_request_has_exact_scope_and_field_mask(monkeypatch):
    credential = object()
    service_calls = []

    class _ConfirmedExec:
        def __init__(self, value):
            self.value = value

        def execute(self):
            return self.value

    class _Events:
        def list(self, **kwargs):
            service_calls.append(("events.list", kwargs))
            if "timeMin" not in kwargs:
                return _ConfirmedExec({"items": [], "nextSyncToken": "baseline"})
            return _ConfirmedExec({"items": [_evt(1)]})

    class _Service:
        def events(self):
            return _Events()

    service = _Service()
    session = gcal.ConfirmedCalendarSession(service, credential)
    request = cc.calendar_scope_request(
        {
            "fetch": {
                "handler": "connectors.google_calendar",
                "account": "synthetic-owner@example.invalid",
                "calendar_ids": ["calendar-owner"],
                "purpose": "owner calendar review",
                "consent_revision": "single-request",
                "window_days": 1,
            }
        },
        since="2030-01-01T00:00:00Z",
        owner_os_account="synthetic-os-owner",
        request_id="request-1",
        window_end="2030-01-02T00:00:00Z",
    )
    records = list(gcal.fetch_confirmed(
        verified_session=session, request=request, max_results=25,
        source_tag="google_calendar",
    ))

    assert records and records[0]["calendar_id"] == "calendar-owner"
    assert set(records[0]) <= {
        "id", "source", "calendar_id", "start", "end", "status", "all_day", "grant_revision",
    }
    assert records[0]["grant_revision"] == "single-request"
    assert "grant_revision" not in service_calls[0][1]["fields"]
    assert "updated" in service_calls[0][1]["fields"]
    event_calls = [kwargs for kind, kwargs in service_calls if kind == "events.list"]
    assert event_calls == [{
        "calendarId": "calendar-owner",
        "maxResults": 25,
        "singleEvents": True,
        "showDeleted": True,
        "timeMin": "2030-01-01T00:00:00+00:00",
        "timeMax": "2030-01-02T00:00:00+00:00",
        "orderBy": "startTime",
        "fields": "items(id,status,start(date,dateTime,timeZone),end(date,dateTime,timeZone),recurringEventId,originalStartTime(date,dateTime,timeZone),updated),nextPageToken,timeZone",
    }, {
        "calendarId": "calendar-owner", "maxResults": 25, "showDeleted": True,
        "fields": "items(id,status,start(date,dateTime,timeZone),end(date,dateTime,timeZone),recurringEventId,originalStartTime(date,dateTime,timeZone),updated,recurrence),nextPageToken,nextSyncToken,timeZone",
    }]
    assert all(kind != "calendars.get" for kind, _kwargs in service_calls)


@pytest.mark.parametrize("account,calendar", [
    ("", "calendar-owner"),
    ("owner@example.invalid", ""),
])
def test_confirmed_session_rejects_missing_identity(account, calendar):
    with pytest.raises(PermissionError):
        gcal.prepare_confirmed_session({}, account, calendar)


@pytest.mark.parametrize("entry,acl", [
    ({"id": "other", "accessRole": "owner"}, {"items": []}),
    ({"id": "calendar-owner", "accessRole": "reader"}, {"items": []}),
    ({"id": "calendar-owner", "accessRole": "owner"}, {"items": []}),
])
def test_confirmed_session_rejects_unproved_scope(monkeypatch, entry, acl):
    class _Exec:
        def __init__(self, value):
            self.value = value

        def execute(self):
            return self.value

    service = types.SimpleNamespace(
        calendarList=lambda: types.SimpleNamespace(
            get=lambda **_kwargs: _Exec(entry)
        ),
        acl=lambda: types.SimpleNamespace(
            list=lambda **_kwargs: _Exec(acl)
        ),
    )
    auth = types.ModuleType("google_auth")
    auth.get_calendar_credentials = lambda **_kwargs: object()
    auth.build_service = lambda *args, **kwargs: service
    monkeypatch.setitem(sys.modules, "google_auth", auth)

    with pytest.raises(PermissionError):
        gcal.prepare_confirmed_session(
            {}, "synthetic-owner@example.invalid", "calendar-owner"
        )


@pytest.mark.parametrize("credential", [
    types.SimpleNamespace(account="primary-owner@example.invalid"),
    types.SimpleNamespace(
        account=None, id_token={"email": "primary-owner@example.invalid"},
    ),
])
def test_confirmed_session_uses_primary_identity_without_acl(
    monkeypatch, credential,
):
    class _Exec:
        def __init__(self, value):
            self.value = value

        def execute(self):
            return self.value

    service = types.SimpleNamespace(
        calendarList=lambda: types.SimpleNamespace(
            get=lambda **kwargs: _Exec(
                {
                    "id": "primary-owner@example.invalid",
                    "accessRole": "owner",
                    "primary": True,
                }
            )
        ),
        acl=lambda: (_ for _ in ()).throw(AssertionError("ACL probe reached")),
    )
    auth = types.ModuleType("google_auth")
    auth.get_calendar_credentials = lambda **_kwargs: credential
    auth.build_service = lambda *args, **kwargs: service
    monkeypatch.setitem(sys.modules, "google_auth", auth)

    with pytest.raises(
        PermissionError, match="ACL scope not granted; owner re-consent required",
    ):
        gcal.prepare_confirmed_session(
            {}, "primary-owner@example.invalid", "primary",
        )


def _acl_session(monkeypatch, pages, *, credential=None, entry=None):
    calls = []
    credential = credential if credential is not None else types.SimpleNamespace(
        account="synthetic-owner@example.invalid",
        scopes=["https://www.googleapis.com/auth/calendar.readonly",
                "https://www.googleapis.com/auth/calendar.acls.readonly"],
    )
    entry = entry if entry is not None else {"id": "calendar-owner", "accessRole": "owner"}
    pages = iter(pages)

    class _Exec:
        def __init__(self, value):
            self.value = value

        def execute(self):
            if isinstance(self.value, Exception):
                raise self.value
            return self.value

    def get(**kwargs):
        calls.append(("calendarList.get", kwargs))
        return _Exec(entry)

    def acl_list(**kwargs):
        calls.append(("acl.list", kwargs))
        return _Exec(next(pages))

    service = types.SimpleNamespace(
        calendarList=lambda: types.SimpleNamespace(get=get),
        acl=lambda: types.SimpleNamespace(list=acl_list),
    )
    auth = types.ModuleType("google_auth")
    auth.get_calendar_credentials = lambda **_kwargs: credential
    auth.build_service = MagicMock(return_value=service)
    monkeypatch.setitem(sys.modules, "google_auth", auth)
    return service, credential, calls, auth


def _owner_rule():
    return {"role": "owner", "scope": {"type": "user", "value": "synthetic-owner@example.invalid"}}


def test_confirmed_session_proves_owner_only_acl_on_same_service(monkeypatch):
    service, credential, calls, auth = _acl_session(monkeypatch, [{"items": [_owner_rule()]}])
    session = gcal.prepare_confirmed_session({}, "synthetic-owner@example.invalid", "calendar-owner")
    assert session.service is service and session.credential is credential
    auth.build_service.assert_called_once_with("calendar", "v3", read_only=True, credentials=credential)
    assert calls == [
        ("calendarList.get", {"calendarId": "calendar-owner", "fields": "id,accessRole,primary"}),
        ("acl.list", {"calendarId": "calendar-owner", "fields": "items(role,scope(type,value)),nextPageToken"}),
    ]


@pytest.mark.parametrize("rule", [
    {"role": "reader", "scope": {"type": "user", "value": "synthetic-owner@example.invalid"}},
    {"role": "owner", "scope": {"type": "user", "value": "other@example.invalid"}},
    {"role": "reader", "scope": {"type": "group", "value": "group@example.invalid"}},
    {"role": "reader", "scope": {"type": "domain", "value": "example.invalid"}},
    {"role": "reader", "scope": {"type": "default"}},
    {"role": "owner", "scope": {"type": "user"}},
])
def test_confirmed_session_refuses_any_rule_beyond_owner(monkeypatch, rule):
    _acl_session(monkeypatch, [{"items": [_owner_rule(), rule]}])
    with pytest.raises(PermissionError, match="calendar shared beyond owner"):
        gcal.prepare_confirmed_session({}, "synthetic-owner@example.invalid", "calendar-owner")


@pytest.mark.parametrize("pages", [
    [{"items": []}], [None], [{"items": "bad"}], [{"items": [_owner_rule()], "nextPageToken": "same"},
                                                 {"items": [], "nextPageToken": "same"}],
])
def test_confirmed_session_refuses_empty_malformed_or_repeated_acl(monkeypatch, pages):
    _acl_session(monkeypatch, pages)
    with pytest.raises(PermissionError, match="calendar ACL proof unavailable"):
        gcal.prepare_confirmed_session({}, "synthetic-owner@example.invalid", "calendar-owner")


def test_confirmed_session_checks_later_acl_pages(monkeypatch):
    _service, _credential, calls, _auth = _acl_session(monkeypatch, [
        {"items": [_owner_rule()], "nextPageToken": "next"},
        {"items": [{"role": "reader", "scope": {"type": "default"}}]},
    ])
    with pytest.raises(PermissionError, match="calendar shared beyond owner"):
        gcal.prepare_confirmed_session({}, "synthetic-owner@example.invalid", "calendar-owner")
    assert calls[-1][1]["pageToken"] == "next"


def test_confirmed_session_accepts_owner_only_rules_across_pages(monkeypatch):
    _service, _credential, calls, _auth = _acl_session(monkeypatch, [
        {"items": [_owner_rule()], "nextPageToken": "next"},
        {"items": [_owner_rule()]},
    ])
    assert gcal.prepare_confirmed_session({}, "synthetic-owner@example.invalid", "calendar-owner")
    assert calls[-1][1]["pageToken"] == "next"


def test_confirmed_session_maps_acl_forbidden_to_reconsent(monkeypatch):
    error = RuntimeError("synthetic forbidden")
    error.resp = types.SimpleNamespace(status=403)
    _acl_session(monkeypatch, [error])
    with pytest.raises(PermissionError, match="ACL scope not granted; owner re-consent required"):
        gcal.prepare_confirmed_session({}, "synthetic-owner@example.invalid", "calendar-owner")


def test_unexpected_acl_provider_failure_is_failed_pipeline_coverage(monkeypatch, tmp_path,
                                                                     isolated_connector_registry):
    import json
    import pipeline

    _acl_session(monkeypatch, [RuntimeError("unexpected synthetic provider failure")])
    cfg = {"connectors": {"google_calendar": {
        "enabled": True, "provider": "google", "fetch": {
            "handler": "connectors.google_calendar", "account": "synthetic-owner@example.invalid",
            "calendar_ids": ["calendar-owner"], "window_days": 1, "purpose": "owner calendar review",
            "consent_revision": "single-request"}, "retry": {"max_attempts": 0}}}}
    isolated_connector_registry.write_text(json.dumps(cfg), encoding="utf-8")
    monkeypatch.setattr(pipeline, "_load_handler", lambda _: gcal)
    monkeypatch.setattr(pipeline, "load_auth_context", lambda *_: {})
    monkeypatch.setattr(cc, "_native_scope_verifier", lambda request, owner: cc.NativeScopeDecision(
        True, request.account_ref, request.request_id, request.revision))
    collector = cc.CoverageCollector()
    monkeypatch.setattr(cc, "CoverageCollector", lambda *_args: collector)
    assert pipeline.run_pipeline(cfg, since="2030-01-01T00:00:00Z", output_path=tmp_path / "out.jsonl",
                                 confirm_scope=True, owner_os_account="synthetic-os-owner") == 3
    assert collector.runs[0].status() == "unavailable"
    assert "calendar ACL proof unavailable" in collector.runs[0].error
    assert not (tmp_path / "out.jsonl").read_text(encoding="utf-8")


def test_confirmed_session_refuses_missing_acl_scope_before_probe(monkeypatch):
    credential = types.SimpleNamespace(account="synthetic-owner@example.invalid",
                                       scopes=["https://www.googleapis.com/auth/calendar.readonly"])
    _service, _credential, calls, _auth = _acl_session(monkeypatch, [], credential=credential)
    with pytest.raises(PermissionError, match="ACL scope not granted; owner re-consent required"):
        gcal.prepare_confirmed_session({}, "synthetic-owner@example.invalid", "calendar-owner")
    assert not any(kind == "acl.list" for kind, _kwargs in calls)


def test_confirmed_session_refuses_legacy_token_before_service_or_metadata(monkeypatch):
    credential = types.SimpleNamespace(account="synthetic-owner@example.invalid",
                                       scopes=["https://www.googleapis.com/auth/calendar.readonly"])
    _service, _credential, calls, auth = _acl_session(monkeypatch, [], credential=credential)
    with pytest.raises(PermissionError, match="ACL scope not granted; owner re-consent required"):
        gcal.prepare_confirmed_session({}, "synthetic-owner@example.invalid", "calendar-owner")
    auth.build_service.assert_not_called()
    assert calls == []


class _ConfirmedResponse:
    def __init__(self, pages):
        self.pages = iter(pages)
        self.calls = []

    def events(self):
        outer = self

        class _Events:
            def list(self, **kwargs):
                outer.calls.append(kwargs)
                value = next(outer.pages, {"items": [], "nextSyncToken": "baseline"})
                if isinstance(value, Exception):
                    raise value
                return types.SimpleNamespace(execute=lambda: value)

        return _Events()


def _confirmed_request():
    return types.SimpleNamespace(
        calendar_id="calendar-owner",
        account_ref="synthetic-owner@example.invalid",
        window_start="2030-01-01T00:00:00+00:00",
        window_end="2030-01-02T00:00:00+00:00",
        fields=("id", "source", "start", "end", "status", "all_day", "calendar_id", "date_iso",
                "account", "updated", "version", "recurring", "occurrence_id"),
    )


def _run_confirmed_page(monkeypatch, page, *, max_pages=20):
    monkeypatch.setattr(gcal, "MAX_PAGES", max_pages)
    import lib.retry as retry

    monkeypatch.setattr(retry, "with_retry", lambda fn, **_kwargs: fn())
    service = _ConfirmedResponse(page if isinstance(page, list) else [page])
    session = gcal.ConfirmedCalendarSession(service, object())
    collector = cc.CoverageCollector()
    with collector.track("google_calendar") as tracker:
        records = list(gcal.fetch_confirmed(
            verified_session=session,
            request=_confirmed_request(),
            max_results=25,
            source_tag="google_calendar",
        ))
    return records, tracker, service


def test_confirmed_calendar_establishes_change_coverage_with_full_baseline(monkeypatch):
    from lib import retry

    calls = []
    pages = [
        {"items": [_evt(1)], "nextPageToken": "occupancy-next"},
        {"items": []},
        {"items": [], "nextPageToken": "baseline-next"},
        {"items": [], "nextSyncToken": "baseline-token"},
    ]

    def listing(**kwargs):
        calls.append(kwargs)
        page = pages.pop(0)
        return types.SimpleNamespace(execute=lambda: page)

    service = types.SimpleNamespace(events=lambda: types.SimpleNamespace(list=listing))
    session = gcal.ConfirmedCalendarSession(service, object())
    monkeypatch.setattr(retry, "with_retry", lambda fn, **_kwargs: fn())
    collector = cc.CoverageCollector()
    with collector.track("google_calendar") as tracker:
        records = list(gcal.fetch_confirmed(verified_session=session, request=_confirmed_request(),
                                            max_results=25, source_tag="google_calendar"))
    assert [record["id"] for record in records] == ["e1"]
    assert len(calls) == 4 and calls[1]["pageToken"] == "occupancy-next"
    assert calls[0]["timeMin"] and calls[0]["orderBy"] == "startTime"
    assert "timeMin" not in calls[2] and "timeMax" not in calls[2] and "orderBy" not in calls[2]
    assert "singleEvents" not in calls[2] and calls[2]["showDeleted"] is True
    assert "nextSyncToken" in calls[2]["fields"] and calls[3]["pageToken"] == "baseline-next"
    assert tracker.scopes[-1].status == "complete" and tracker.scopes[-1].change_complete is True
    assert tracker.collection_cursors == {"calendar-owner": "baseline-token"}


def test_confirmed_sync_applies_cancellation_missing_from_occupancy(monkeypatch):
    from lib import retry
    calls = []
    tombstone = {"id": "gone", "status": "cancelled", "updated": "2030-01-01T12:00:00Z",
                 "recurringEventId": "series",
                 "originalStartTime": {"dateTime": "2030-01-01T10:00:00Z"}}
    pages = [{"items": []}, {"items": [tombstone], "nextSyncToken": "token"}]
    def listing(**kwargs):
        calls.append(kwargs)
        page = pages.pop(0)
        return types.SimpleNamespace(execute=lambda: page)
    service = types.SimpleNamespace(events=lambda: types.SimpleNamespace(list=listing))
    monkeypatch.setattr(retry, "with_retry", lambda fn, **_kwargs: fn())
    collector = cc.CoverageCollector()
    with collector.track("google_calendar") as tracker:
        records = list(gcal.fetch_confirmed(
            verified_session=gcal.ConfirmedCalendarSession(service, object()), request=_confirmed_request(),
            max_results=25, source_tag="google_calendar", sync_cursor="old"))
    assert [record["id"] for record in records] == ["gone"]
    assert records[0]["status"] == "cancelled" and records[0]["occurrence_id"] == "gone"
    assert "updated" in calls[1]["fields"] and "originalStartTime" in calls[1]["fields"]
    assert tracker.scopes[-1].change_complete is True and tracker.scopes[-1].records == 1


def test_confirmed_410_baseline_applies_in_window_cancellation(monkeypatch):
    from lib import retry
    gone = RuntimeError("synthetic gone")
    gone.resp = types.SimpleNamespace(status=410)
    tombstone = {"id": "gone", "status": "cancelled", "updated": "2030-01-01T12:00:00Z",
                 "originalStartTime": {"date": "2030-01-01"}}
    service = _ConfirmedResponse([{"items": []}, gone, {"items": [tombstone], "nextSyncToken": "new"}])
    monkeypatch.setattr(retry, "with_retry", lambda fn, **_kwargs: fn())
    records = list(gcal.fetch_confirmed(
        verified_session=gcal.ConfirmedCalendarSession(service, object()), request=_confirmed_request(),
        max_results=25, source_tag="google_calendar", sync_cursor="old"))
    assert [record["id"] for record in records] == ["gone"]


def test_confirmed_sync_applies_in_window_live_changes_and_holds_unknown_cancellations(monkeypatch):
    from lib import retry
    inside = {"id": "inside", "status": "confirmed", "summary": "Synthetic",
              "start": {"dateTime": "2030-01-01T10:00:00Z"}, "end": {"dateTime": "2030-01-01T11:00:00Z"},
              "updated": "2030-01-01T12:00:00Z"}
    outside = {**inside, "id": "outside", "start": {"dateTime": "2030-02-01T10:00:00Z"},
               "end": {"dateTime": "2030-02-01T11:00:00Z"}}
    unknown = {"id": "unknown", "status": "cancelled", "updated": "2030-01-01T12:00:00Z"}
    service = _ConfirmedResponse([{"items": []}, {"items": [inside, outside, unknown], "nextSyncToken": "token"}])
    monkeypatch.setattr(retry, "with_retry", lambda fn, **_kwargs: fn())
    collector = cc.CoverageCollector()
    with collector.track("google_calendar") as tracker:
        records = list(gcal.fetch_confirmed(
            verified_session=gcal.ConfirmedCalendarSession(service, object()), request=_confirmed_request(),
            max_results=25, source_tag="google_calendar", sync_cursor="old"))
    assert [record["id"] for record in records] == ["inside"]
    assert tracker.rejected == 1 and any("unresolvable calendar changes" in reason for reason in tracker.rejection_reasons)


def _window_event(identifier, day, **extra):
    return {"id": identifier, "status": "confirmed", "summary": "Synthetic",
            "start": {"dateTime": f"{day}T10:00:00Z"}, "end": {"dateTime": f"{day}T11:00:00Z"},
            "updated": "2030-01-01T12:00:00Z", **extra}


def test_personal_baseline_ignores_history_and_applies_represented_series(monkeypatch, tmp_path):
    import pipeline
    from lib import retry
    monkeypatch.setenv("ARTHA_LOCAL_DIR", str(tmp_path))
    monkeypatch.setattr(retry, "with_retry", lambda fn, **_kwargs: fn())
    instance = _window_event("instance", "2030-01-01", recurringEventId="series",
                             originalStartTime={"dateTime": "2030-01-01T10:00:00Z"})
    master = _window_event("series", "2020-01-01", recurrence=["RRULE:FREQ=DAILY"])
    old = [_window_event(f"past-{i}", "2020-01-01") for i in range(60)]
    future = [_window_event(f"future-{i}", "2035-01-01") for i in range(10)]
    cancelled = {"id": "cancelled", "status": "cancelled", "recurringEventId": "series",
                 "originalStartTime": {"dateTime": "2030-01-01T12:00:00Z"},
                 "updated": "2030-01-01T13:00:00Z"}
    old_cancelled = {"id": "old-cancelled", "status": "cancelled",
                     "originalStartTime": {"dateTime": "2020-01-01T10:00:00Z"}}
    all_day = {"id": "all-day", "status": "confirmed", "summary": "Synthetic",
               "start": {"date": "2030-01-01"}, "end": {"date": "2030-01-02"},
               "updated": "2030-01-01T12:00:00Z"}
    service = _ConfirmedResponse([{"items": [instance, all_day]},
                                  {"items": [*old, master, *future, cancelled, old_cancelled],
                                   "nextSyncToken": "baseline-token"},
                                  {"items": [instance, all_day]},
                                  {"items": [], "nextSyncToken": "incremental-token"}])
    request = cc.calendar_scope_request(
        {"fetch": {"handler": "connectors.google_calendar", "account": "owner@example.invalid",
                   "calendar_ids": ["calendar-owner"], "purpose": "synthetic", "consent_revision": "consent",
                   "requested_fields": list(_confirmed_request().fields), "window_days": 14}},
        since="2030-01-01T00:00:00Z", request_id="r", window_end="2030-01-15T00:00:00Z")
    monkeypatch.setattr(gcal, "prepare_confirmed_session",
                        lambda *_: gcal.ConfirmedCalendarSession(service, object()))
    collector = cc.CoverageCollector()
    result = pipeline._fetch_one("google_calendar", gcal, {}, {}, {"max_attempts": 0},
                                 since=request.window_start, coverage=collector, scope_request=request,
                                 scope_grant=types.SimpleNamespace(consume=lambda *_: None),
                                 adapter_identity="connectors.google_calendar")
    assert result[3] is None and collector.runs[0].rejected == 0
    assert collector.runs[0].status() == "complete"
    assert {record["id"] for record in map(__import__("json").loads, result[1])} == {"instance", "all-day", "cancelled"}
    store = cc.CoverageStore()
    store.publish_current_run_id("synthetic")
    store.record(collector.runs[0], run_id="synthetic")
    monkeypatch.setattr(cc, "shared_history", lambda: [{"id": "synthetic", "status": "completed"}])
    assert store.calendar_cursor("owner@example.invalid", "calendar-owner", "consent") == "baseline-token"
    second = cc.CoverageCollector()
    pipeline._fetch_one("google_calendar", gcal, {}, {}, {"max_attempts": 0},
                        since=request.window_start, coverage=second, scope_request=request,
                        scope_grant=types.SimpleNamespace(consume=lambda *_: None),
                        adapter_identity="connectors.google_calendar")
    assert service.calls[3]["syncToken"] == "baseline-token"
    assert second.runs[0].status() == "complete"


def test_unresolved_in_window_series_reports_count_and_blocks_cursor(monkeypatch):
    from lib import retry
    masters = [_window_event(f"master-{i}", "2020-01-01", recurrence=["RRULE:FREQ=DAILY"])
               for i in range(3)]
    service = _ConfirmedResponse([{"items": []}, {"items": masters, "nextSyncToken": "unsafe"}])
    monkeypatch.setattr(retry, "with_retry", lambda fn, **_kwargs: fn())
    collector = cc.CoverageCollector()
    with collector.track("google_calendar") as tracker:
        list(gcal.fetch_confirmed(
            verified_session=gcal.ConfirmedCalendarSession(service, object()), request=_confirmed_request(),
            max_results=25, source_tag="google_calendar", sync_cursor="old"))
    assert tracker.rejected == 3 and tracker.cursor is None
    assert "series expansion incomplete: 3" in tracker.scopes[-1].reason


def test_unexpected_series_provider_failure_is_incomplete_coverage(monkeypatch):
    from lib import retry

    master = _window_event("series", "2020-01-01", recurrence=["RRULE:FREQ=DAILY"])
    service = _ConfirmedResponse([{"items": []}, {"items": [master], "nextSyncToken": "unsafe"}])
    monkeypatch.setattr(retry, "with_retry", lambda fn, **_kwargs: fn())

    def unavailable(*_args):
        raise RuntimeError("unexpected synthetic provider failure")

    monkeypatch.setattr(gcal, "_expand_series", unavailable)
    collector = cc.CoverageCollector()
    with collector.track("google_calendar") as tracker:
        assert list(gcal.fetch_confirmed(
            verified_session=gcal.ConfirmedCalendarSession(service, object()), request=_confirmed_request(),
            max_results=25, source_tag="google_calendar", sync_cursor="old")) == []
    assert tracker.cursor is None and tracker.rejected == 1
    assert tracker.scopes[-1].change_complete is False
    assert "series expansion incomplete: 1" in tracker.scopes[-1].reason


@pytest.mark.parametrize("path", ["baseline", "acl", "series"])
@pytest.mark.parametrize("error", [
    pytest.param(lambda: http.client.IncompleteRead(b"partial", 10), id="IncompleteRead"),
    pytest.param(lambda: http.client.BadStatusLine("synthetic"), id="BadStatusLine"),
    pytest.param(lambda: http.client.LineTooLong("synthetic"), id="LineTooLong"),
    pytest.param(lambda: KeyError("synthetic"), id="KeyError"),
    pytest.param(lambda: IndexError("synthetic"), id="IndexError"),
    pytest.param(lambda: LookupError("synthetic"), id="LookupError"),
    pytest.param(lambda: zlib.error("synthetic"), id="zlib.error"),
    pytest.param(lambda: EOFError("synthetic"), id="EOFError"),
])
def test_provider_boundary_errors_degrade_only_their_scope(monkeypatch, tmp_path,
                                                            isolated_connector_registry, path, error):
    from lib import retry

    monkeypatch.setattr(retry, "with_retry", lambda fn, **_kwargs: fn())
    if path == "acl":
        import json
        import pipeline

        monkeypatch.setenv("ARTHA_LOCAL_DIR", str(tmp_path / "local"))
        _acl_session(monkeypatch, [error()])
        cfg = {"connectors": {"google_calendar": {
            "enabled": True, "provider": "google", "fetch": {
                "handler": "connectors.google_calendar", "account": "synthetic-owner@example.invalid",
                "calendar_ids": ["calendar-owner"], "window_days": 1, "purpose": "owner calendar review",
                "consent_revision": "single-request"}, "retry": {"max_attempts": 0}}}}
        isolated_connector_registry.write_text(json.dumps(cfg), encoding="utf-8")
        monkeypatch.setattr(pipeline, "_load_handler", lambda _: gcal)
        monkeypatch.setattr(pipeline, "load_auth_context", lambda *_: {})
        monkeypatch.setattr(cc, "_native_scope_verifier", lambda request, owner: cc.NativeScopeDecision(
            True, request.account_ref, request.request_id, request.revision))
        collector = cc.CoverageCollector()
        monkeypatch.setattr(cc, "CoverageCollector", lambda *_args: collector)
        assert pipeline.run_pipeline(cfg, since="2030-01-01T00:00:00Z", output_path=tmp_path / "out.jsonl",
                                     confirm_scope=True, owner_os_account="synthetic-os-owner") == 3
        assert len(collector.runs) == 1 and collector.runs[0].status() == "unavailable"
        assert collector.runs[0].error == "calendar ACL proof unavailable"
        assert not (tmp_path / "out.jsonl").read_text(encoding="utf-8")
        return

    occupancy = _window_event("occupancy", "2030-01-01")
    if path == "baseline":
        service = _ConfirmedResponse([{"items": [occupancy]}, error()])
    else:
        master = _window_event("series", "2020-01-01", recurrence=["RRULE:FREQ=DAILY"])
        other = _window_event("other", "2030-01-01")
        service = _ConfirmedResponse([{"items": [occupancy]},
                                      {"items": [master, other], "nextSyncToken": "unsafe"}])

        def unavailable(*_args):
            raise error()

        monkeypatch.setattr(gcal, "_expand_series", unavailable)
    collector = cc.CoverageCollector()
    with collector.track("google_calendar") as tracker:
        records = list(gcal.fetch_confirmed(
            verified_session=gcal.ConfirmedCalendarSession(service, object()), request=_confirmed_request(),
            max_results=25, source_tag="google_calendar", sync_cursor="old" if path == "series" else None))
    assert tracker.scopes[-1].scope == "calendar:calendar-owner"
    assert tracker.scopes[-1].change_complete is False
    assert tracker.cursor is None
    if path == "baseline":
        assert [record["id"] for record in records] == ["occupancy"]
        assert tracker.scopes[-1].status == "failed"
        assert tracker.scopes[-1].reason == "provider request failed"
    else:
        assert {record["id"] for record in records} == {"occupancy", "other"}
        assert tracker.rejected == 1
        assert tracker.scopes[-1].status == "complete"
        assert tracker.scopes[-1].reason == "series expansion incomplete: 1"


def test_recurrence_pruning_uses_full_occurrence_duration_and_until():
    lower = datetime.fromisoformat("2030-01-07T00:00:00+00:00")
    upper = datetime.fromisoformat("2030-01-07T02:00:00+00:00")
    event = {"start": {"dateTime": "2029-12-30T23:00:00Z"},
             "end": {"dateTime": "2029-12-31T01:00:00Z"},
             "recurrence": ["RRULE:FREQ=WEEKLY;BYDAY=SU;UNTIL=20300106T230000Z"]}
    assert gcal._series_may_intersect(event, lower, upper) is True


def test_recurrence_until_padding_is_conservative():
    lower = datetime.fromisoformat("2030-01-07T00:00:00+00:00")
    upper = datetime.fromisoformat("2030-01-07T02:00:00+00:00")
    event = {"start": {"dateTime": "2029-12-30T23:00:00Z"},
             "end": {"dateTime": "2029-12-31T01:00:00Z"},
             "recurrence": ["RRULE:FREQ=WEEKLY;BYDAY=SU;UNTIL=20300106T100000Z"]}
    assert gcal._series_may_intersect(event, lower, upper) is True


def test_recurrence_bymonth_checks_every_month_in_window():
    lower = datetime.fromisoformat("2030-01-31T00:00:00+00:00")
    upper = datetime.fromisoformat("2030-04-01T00:00:00+00:00")
    event = {"start": {"dateTime": "2020-01-01T10:00:00Z"},
             "end": {"dateTime": "2020-01-01T11:00:00Z"},
             "recurrence": ["RRULE:FREQ=YEARLY;BYMONTH=2"]}
    assert gcal._series_may_intersect(event, lower, upper) is True


@pytest.mark.parametrize("rule", ["RRULE:FREQ=MONTHLY;BYMONTHDAY=5", "RRULE:FREQ=WEEKLY;BYDAY=MO"])
def test_recurrence_day_predicates_pad_both_boundaries(rule):
    lower = datetime.fromisoformat("2030-01-06T02:00:00+00:00")
    upper = datetime.fromisoformat("2030-01-06T03:00:00+00:00")
    event = {"start": {"dateTime": "2020-01-01T10:00:00Z"},
             "end": {"dateTime": "2020-01-01T11:00:00Z"}, "recurrence": [rule]}
    assert gcal._series_may_intersect(event, lower, upper) is True


@pytest.mark.parametrize("occupancy_status", ["confirmed", "cancelled"])
def test_master_newer_than_occupancy_instances_degrades(monkeypatch, occupancy_status):
    from lib import retry
    instance = _window_event("instance", "2030-01-01", recurringEventId="series",
                             status=occupancy_status, updated="2030-01-01T09:00:00Z")
    master = _window_event("series", "2020-01-01", recurrence=["RRULE:FREQ=DAILY"],
                           updated="2030-01-01T12:00:00Z")
    service = _ConfirmedResponse([{"items": [instance]}, {"items": [master], "nextSyncToken": "unsafe"}])
    monkeypatch.setattr(retry, "with_retry", lambda fn, **_kwargs: fn())
    collector = cc.CoverageCollector()
    with collector.track("google_calendar") as tracker:
        list(gcal.fetch_confirmed(
            verified_session=gcal.ConfirmedCalendarSession(service, object()), request=_confirmed_request(),
            max_results=25, source_tag="google_calendar", sync_cursor="old"))
    assert tracker.rejected == 1 and tracker.cursor is None
    assert "series expansion incomplete: 1" in tracker.scopes[-1].reason


def test_stale_master_expands_instances_with_consented_fields(monkeypatch):
    from lib import retry
    instance = _window_event("instance", "2030-01-01", recurringEventId="series",
                             updated="2030-01-01T09:00:00Z")
    master = _window_event("series", "2020-01-01", recurrence=["RRULE:FREQ=DAILY"],
                           updated="2030-01-01T12:00:00Z")
    fresh = {**instance, "updated": "2030-01-01T13:00:00Z"}
    cancelled = {"id": "cancelled", "status": "cancelled", "recurringEventId": "series",
                 "originalStartTime": {"dateTime": "2030-01-01T14:00:00Z"},
                 "updated": "2030-01-01T14:00:00Z"}
    calls = []
    class Service:
        def events(self):
            def list_(**kwargs):
                if kwargs.get("timeMin"):
                    return types.SimpleNamespace(execute=lambda: {"items": [instance]})
                return types.SimpleNamespace(execute=lambda: {"items": [master], "nextSyncToken": "token"})
            def instances(**kwargs):
                calls.append(kwargs)
                return types.SimpleNamespace(execute=lambda: {"items": [fresh, cancelled]})
            return types.SimpleNamespace(list=list_, instances=instances)
    monkeypatch.setattr(retry, "with_retry", lambda fn, **_kwargs: fn())
    collector = cc.CoverageCollector()
    with collector.track("google_calendar") as tracker:
        records = list(gcal.fetch_confirmed(
            verified_session=gcal.ConfirmedCalendarSession(Service(), object()), request=_confirmed_request(),
            max_results=25, source_tag="google_calendar", sync_cursor="old"))
    assert {record["id"] for record in records} >= {"instance", "cancelled"}
    assert calls[0]["calendarId"] == "calendar-owner" and calls[0]["eventId"] == "series"
    assert calls[0]["showDeleted"] is True and calls[0]["timeMin"] and calls[0]["timeMax"]
    assert "updated" in calls[0]["fields"] and "attendees" not in calls[0]["fields"]
    assert tracker.rejected == 0 and tracker.cursor is not None


def test_expansion_bound_degrades_without_cursor(monkeypatch):
    from lib import retry
    masters = [_window_event(f"series-{i}", "2020-01-01", recurrence=["RRULE:FREQ=DAILY"])
               for i in range(3)]
    base = _ConfirmedResponse([{"items": []}, {"items": masters, "nextSyncToken": "unsafe"}])
    class Service:
        def events(self):
            return types.SimpleNamespace(list=base.events().list,
                instances=lambda **_kwargs: types.SimpleNamespace(execute=lambda: {"items": []}))
    service = Service()
    monkeypatch.setattr(retry, "with_retry", lambda fn, **_kwargs: fn())
    monkeypatch.setattr(gcal, "MAX_SERIES_EXPANSIONS", 1)
    collector = cc.CoverageCollector()
    with collector.track("google_calendar") as tracker:
        list(gcal.fetch_confirmed(
            verified_session=gcal.ConfirmedCalendarSession(service, object()), request=_confirmed_request(),
            max_results=25, source_tag="google_calendar", sync_cursor="old"))
    assert tracker.cursor is None and "series expansion incomplete: 2" in tracker.scopes[-1].reason


def test_until_only_prunes_master_without_rdate():
    lower = datetime.fromisoformat("2030-01-07T00:00:00+00:00")
    upper = datetime.fromisoformat("2030-01-08T00:00:00+00:00")
    event = {"start": {"dateTime": "2020-01-01T10:00:00Z"}, "end": {"dateTime": "2020-01-01T11:00:00Z"},
             "recurrence": ["RRULE:FREQ=DAILY;UNTIL=20200102T100000Z"]}
    assert gcal._series_may_intersect(event, lower, upper) is False
    event["recurrence"].append("RDATE;VALUE=DATE-TIME:20300107T100000Z")
    assert gcal._series_may_intersect(event, lower, upper) is True


def test_rdate_before_dtstart_and_count_are_not_hand_pruned():
    lower = datetime.fromisoformat("2030-01-07T00:00:00+00:00")
    upper = datetime.fromisoformat("2030-01-08T00:00:00+00:00")
    event = {"start": {"dateTime": "2035-01-01T10:00:00Z"}, "end": {"dateTime": "2035-01-01T11:00:00Z"},
             "recurrence": ["RDATE;VALUE=DATE-TIME:20300107T100000Z"]}
    assert gcal._series_may_intersect(event, lower, upper) is True
    event["start"] = {"dateTime": "2020-01-01T10:00:00Z"}
    event["end"] = {"dateTime": "2020-01-01T11:00:00Z"}
    event["recurrence"] = ["RRULE:FREQ=YEARLY;COUNT=2"]
    assert gcal._series_may_intersect(event, lower, upper) is True
    event["end"] = {}
    event["recurrence"] = ["RRULE:FREQ=DAILY;UNTIL=20200102T100000Z"]
    assert gcal._series_may_intersect(event, lower, upper) is True


def test_system_zone_fallback_preserves_dst(monkeypatch):
    monkeypatch.setenv("TZ", "Australia/Sydney")
    summer = gcal._window_instant({"date": "2030-01-01"})
    winter = gcal._window_instant({"date": "2030-07-01"})
    assert summer.utcoffset() == timedelta(hours=11)
    assert winter.utcoffset() == timedelta(hours=10)


def test_moved_out_known_id_and_moved_in_unknown_id_are_emitted(monkeypatch):
    from lib import retry
    known = _window_event("known", "2030-01-01")
    moved_out = _window_event("known", "2030-02-01", updated="2030-01-01T13:00:00Z")
    moved_in = _window_event("new", "2030-01-01", originalStartTime={"dateTime": "2030-02-01T10:00:00Z"})
    service = _ConfirmedResponse([{"items": [known]}, {"items": [moved_out, moved_in], "nextSyncToken": "token"}])
    monkeypatch.setattr(retry, "with_retry", lambda fn, **_kwargs: fn())
    collector = cc.CoverageCollector()
    with collector.track("google_calendar") as tracker:
        records = list(gcal.fetch_confirmed(
            verified_session=gcal.ConfirmedCalendarSession(service, object()), request=_confirmed_request(),
            max_results=25, source_tag="google_calendar", sync_cursor="old"))
    assert any(record["id"] == "known" and record["start"].startswith("2030-02-01") for record in records)
    assert any(record["id"] == "new" and record["start"].startswith("2030-01-01") for record in records)
    assert tracker.rejected == 0 and tracker.cursor is not None


def test_all_day_uses_calendar_list_timezone_and_falls_back_to_system(monkeypatch):
    from lib import retry
    from lib.calendar_time import system_zone
    event = {"id": "all-day", "status": "confirmed", "summary": "Synthetic",
             "start": {"date": "2030-01-01"}, "end": {"date": "2030-01-02"}}
    request = _confirmed_request()
    request.window_start = "2030-01-01T00:00:00Z"
    request.window_end = "2030-01-01T01:00:00Z"
    service = _ConfirmedResponse([{"items": [], "timeZone": "Pacific/Kiritimati"},
                                  {"items": [event], "timeZone": "Pacific/Kiritimati", "nextSyncToken": "token"}])
    monkeypatch.setattr(retry, "with_retry", lambda fn, **_kwargs: fn())
    collector = cc.CoverageCollector()
    with collector.track("google_calendar") as tracker:
        records = list(gcal.fetch_confirmed(
            verified_session=gcal.ConfirmedCalendarSession(service, object()), request=request,
            max_results=25, source_tag="google_calendar", sync_cursor="old"))
    assert [record["id"] for record in records] == ["all-day"]
    assert tracker.rejected == 0
    assert "timeZone" in service.calls[0]["fields"] and "timeZone" in service.calls[1]["fields"]
    actual = gcal._window_instant({"date": "2030-01-01"}).tzinfo
    expected = system_zone()
    assert actual.utcoffset(datetime(2030, 1, 1)) == expected.utcoffset(datetime(2030, 1, 1))
    assert actual.utcoffset(datetime(2030, 7, 1)) == expected.utcoffset(datetime(2030, 7, 1))


def test_id_only_sync_cancellation_uses_known_occupancy_revision(monkeypatch):
    from lib import retry
    live = {"id": "known", "status": "confirmed", "summary": "Synthetic",
            "start": {"dateTime": "2030-01-01T10:00:00Z"}, "end": {"dateTime": "2030-01-01T11:00:00Z"},
            "updated": "2030-01-01T09:00:00Z"}
    service = _ConfirmedResponse([{"items": [live]}, {"items": [{"id": "known", "status": "cancelled"}],
                                                       "nextSyncToken": "token"}])
    monkeypatch.setattr(retry, "with_retry", lambda fn, **_kwargs: fn())
    records = list(gcal.fetch_confirmed(
        verified_session=gcal.ConfirmedCalendarSession(service, object()), request=_confirmed_request(),
        max_results=25, source_tag="google_calendar", sync_cursor="old"))
    assert any(record["id"] == "known" and record["status"] == "cancelled"
               and record["updated"] == live["updated"] for record in records)


@pytest.mark.parametrize("delta", [
    {"id": "master", "status": "confirmed", "recurrence": ["RRULE:FREQ=DAILY"],
     "start": {"dateTime": "2030-01-01T10:00:00Z"}, "end": {"dateTime": "2030-01-01T11:00:00Z"}},
    {"id": "unknown", "status": "cancelled"},
])
def test_skipped_sync_delta_degrades_and_does_not_advance_cursor(monkeypatch, delta):
    from lib import retry
    service = _ConfirmedResponse([{"items": []}, {"items": [delta], "nextSyncToken": "unsafe"}])
    monkeypatch.setattr(retry, "with_retry", lambda fn, **_kwargs: fn())
    collector = cc.CoverageCollector()
    with collector.track("google_calendar") as tracker:
        list(gcal.fetch_confirmed(
            verified_session=gcal.ConfirmedCalendarSession(service, object()), request=_confirmed_request(),
            max_results=25, source_tag="google_calendar", sync_cursor="old"))
    assert tracker.rejected == 1 and tracker.cursor is None
    assert tracker.scopes[-1].change_complete is False


def test_410_relists_occupancy_before_proving_absent_deletion(monkeypatch):
    from lib import retry
    calls = []
    gone = RuntimeError("synthetic gone")
    gone.resp = types.SimpleNamespace(status=410)
    pages = [{"items": []}, gone, {"items": []}, {"items": [], "nextSyncToken": "new"}]
    def listing(**kwargs):
        calls.append(kwargs)
        page = pages.pop(0)
        if isinstance(page, Exception):
            raise page
        return types.SimpleNamespace(execute=lambda: page)
    service = types.SimpleNamespace(events=lambda: types.SimpleNamespace(list=listing))
    monkeypatch.setattr(retry, "with_retry", lambda fn, **_kwargs: fn())
    collector = cc.CoverageCollector()
    with collector.track("google_calendar") as tracker:
        assert list(gcal.fetch_confirmed(
            verified_session=gcal.ConfirmedCalendarSession(service, object()), request=_confirmed_request(),
            max_results=25, source_tag="google_calendar", sync_cursor="old")) == []
    assert [bool(call.get("timeMin")) for call in calls] == [True, False, True, False]
    assert tracker.scopes[-1].status == "complete" and tracker.cursor is not None


def test_410_failed_relisting_cannot_prove_absent_deletion(monkeypatch):
    from lib import retry
    gone = RuntimeError("synthetic gone")
    gone.resp = types.SimpleNamespace(status=410)
    service = _ConfirmedResponse([{"items": []}, gone, RuntimeError("synthetic relist failure")])
    monkeypatch.setattr(retry, "with_retry", lambda fn, **_kwargs: fn())
    collector = cc.CoverageCollector()
    with collector.track("google_calendar") as tracker:
        assert list(gcal.fetch_confirmed(
            verified_session=gcal.ConfirmedCalendarSession(service, object()), request=_confirmed_request(),
            max_results=25, source_tag="google_calendar", sync_cursor="old")) == []
    assert tracker.scopes[-1].status == "failed" and tracker.cursor is None


def test_confirmed_calendar_reuses_bound_cursor_and_410_restarts_baseline(monkeypatch):
    from lib import retry
    calls = []
    pages = [
        {"items": []}, {"items": [], "nextSyncToken": "delta-token"},
        {"items": []}, RuntimeError("synthetic gone"), {"items": []},
        {"items": [], "nextSyncToken": "replacement-token"},
    ]
    def listing(**kwargs):
        calls.append(kwargs)
        page = pages.pop(0)
        if isinstance(page, Exception):
            page.resp = types.SimpleNamespace(status=410)
            raise page
        return types.SimpleNamespace(execute=lambda: page)
    service = types.SimpleNamespace(events=lambda: types.SimpleNamespace(list=listing))
    monkeypatch.setattr(retry, "with_retry", lambda fn, **_kwargs: fn())
    request = _confirmed_request()
    request.account_ref = "owner@example.invalid"
    request.consent_revision = "consent-a"
    for cursor, expected in (("old-token", "delta-token"), ("delta-token", "replacement-token")):
        collector = cc.CoverageCollector()
        with collector.track("google_calendar") as tracker:
            list(gcal.fetch_confirmed(
                verified_session=gcal.ConfirmedCalendarSession(service, object()), request=request,
                max_results=25, source_tag="google_calendar", sync_cursor=cursor))
        assert tracker.collection_cursors == {"calendar-owner": expected}
        assert tracker.scopes[-1].status == "complete"
    assert calls[1]["syncToken"] == "old-token"
    assert calls[3]["syncToken"] == "delta-token"
    assert calls[4]["timeMin"] and "syncToken" not in calls[5]


def test_confirmed_calendar_410_clears_cursor_when_baseline_fails(monkeypatch):
    from lib import retry
    calls = []
    gone = RuntimeError("synthetic gone")
    gone.resp = types.SimpleNamespace(status=410)
    pages = [{"items": []}, gone, {"items": []}, {"items": []}]
    def listing(**kwargs):
        calls.append(kwargs)
        page = pages.pop(0)
        if isinstance(page, Exception):
            raise page
        return types.SimpleNamespace(execute=lambda: page)
    service = types.SimpleNamespace(events=lambda: types.SimpleNamespace(list=listing))
    monkeypatch.setattr(retry, "with_retry", lambda fn, **_kwargs: fn())
    collector = cc.CoverageCollector()
    with collector.track("google_calendar") as tracker:
        list(gcal.fetch_confirmed(
            verified_session=gcal.ConfirmedCalendarSession(service, object()), request=_confirmed_request(),
            max_results=25, source_tag="google_calendar", sync_cursor="old-token"))
    assert calls[1]["syncToken"] == "old-token" and "syncToken" not in calls[2]
    assert tracker.cursor is None and tracker.cursor_binding is None
    assert tracker.scopes[-1].change_complete is False


def test_calendar_cursor_persistence_is_bound_to_account_calendar_and_consent(tmp_path, monkeypatch):
    monkeypatch.setenv("ARTHA_LOCAL_DIR", str(tmp_path))
    monkeypatch.setattr(cc, "shared_history", lambda: [{"id": "synthetic", "status": "completed"}])
    store = cc.CoverageStore()
    store.publish_current_run_id("synthetic")
    run = cc.ConnectorRun("google_calendar", 0, 0, [], None, [], 0, run_id="synthetic",
                          cursor='{"version":1,"collections":{"calendar-a":"token"}}',
                          cursor_binding={"account": "owner@example.invalid", "calendar": "calendar-a",
                                          "consent_revision": "consent-a"})
    store.record(run, run_id="synthetic")
    assert store.calendar_cursor("owner@example.invalid", "calendar-a", "consent-a") == "token"
    assert store.calendar_cursor("other@example.invalid", "calendar-a", "consent-a") is None
    assert store.calendar_cursor("owner@example.invalid", "calendar-b", "consent-a") is None
    assert store.calendar_cursor("owner@example.invalid", "calendar-a", "consent-b") is None


def test_pipeline_persists_confirmed_calendar_cursor_binding(tmp_path, monkeypatch):
    import pipeline
    from lib import retry
    monkeypatch.setenv("ARTHA_LOCAL_DIR", str(tmp_path))
    monkeypatch.setattr(retry, "with_retry", lambda fn, **_kwargs: fn())
    service = _ConfirmedResponse([{"items": []}, {"items": [], "nextSyncToken": "token"}])
    monkeypatch.setattr(gcal, "prepare_confirmed_session",
                        lambda *_: gcal.ConfirmedCalendarSession(service, object()))
    request = cc.calendar_scope_request(
        {"fetch": {"handler": "connectors.google_calendar", "account": "owner@example.invalid",
                   "calendar_ids": ["calendar-a"], "purpose": "synthetic", "consent_revision": "consent-a"}},
        since="2030-01-01T00:00:00Z", request_id="r", window_end="2030-01-02T00:00:00Z")
    collector = cc.CoverageCollector()
    result = pipeline._fetch_one("google_calendar", gcal, {}, {}, {"max_attempts": 0},
                                 since=request.window_start, coverage=collector, scope_request=request,
                                 scope_grant=types.SimpleNamespace(consume=lambda *_: None),
                                 adapter_identity="connectors.google_calendar")
    assert result[3] is None
    store = cc.CoverageStore()
    store.publish_current_run_id("synthetic")
    store.record(collector.runs[0], run_id="synthetic")
    monkeypatch.setattr(cc, "shared_history", lambda: [{"id": "synthetic", "status": "completed"}])
    assert store.calendar_cursor("owner@example.invalid", "calendar-a", "consent-a") == "token"


@pytest.mark.parametrize("baseline", [
    {"items": []},
    {"items": [], "nextPageToken": "again"},
    {"items": [None], "nextSyncToken": "bad"},
    RuntimeError("synthetic baseline failure"),
])
def test_confirmed_calendar_holds_unknown_change_coverage(monkeypatch, baseline):
    from lib import retry

    calls = []
    pages = [{"items": []}, baseline]

    def listing(**kwargs):
        calls.append(kwargs)
        page = pages.pop(0)
        if isinstance(page, Exception):
            raise page
        return types.SimpleNamespace(execute=lambda: page)

    service = types.SimpleNamespace(events=lambda: types.SimpleNamespace(list=listing))
    monkeypatch.setattr(retry, "with_retry", lambda fn, **_kwargs: fn())
    monkeypatch.setattr(gcal, "MAX_PAGES", 1)
    collector = cc.CoverageCollector()
    with collector.track("google_calendar") as tracker:
        assert list(gcal.fetch_confirmed(
            verified_session=gcal.ConfirmedCalendarSession(service, object()),
            request=_confirmed_request(), max_results=25, source_tag="google_calendar",
        )) == []
    assert len(calls) == 2 and tracker.cursor is None
    assert tracker.scopes[-1].change_complete is False
    assert tracker.scopes[-1].status in {"complete", "failed", "truncated"}
    if isinstance(baseline, RuntimeError):
        assert tracker.scopes[-1].status == "failed"
        assert tracker.scopes[-1].reason == "provider request failed"


@pytest.mark.parametrize("page", [
    "not-a-mapping",
    {"items": "not-a-list"},
    {"items": [None]},
    {"items": [{"status": "confirmed"}]},
    {"items": [{"id": "event", "status": 3}]},
    {"items": [{"id": "event", "status": "confirmed", "start": None, "end": {}}]},
    {"items": [{
        "id": "event", "status": "confirmed",
        "start": {}, "end": {},
    }]},
])
def test_confirmed_request_degrades_malformed_pages(monkeypatch, page):
    records, tracker, _service = _run_confirmed_page(monkeypatch, page)
    assert records == []
    assert tracker.scopes[-1].status == "failed"


def test_confirmed_request_covers_cancellation_without_attendee_data(monkeypatch):
    records, tracker, _service = _run_confirmed_page(
        monkeypatch,
        {"items": [{"id": "cancelled", "status": "cancelled", "updated": "2030-01-01T00:00:00Z"}]},
    )
    assert records == [{
        "id": "cancelled",
        "calendar_id": "calendar-owner",
        "status": "cancelled",
        "source": "google_calendar",
        "updated": "2030-01-01T00:00:00Z",
        "version": "2030-01-01T00:00:00Z",
        "account": "synthetic-owner@example.invalid",
    }]
    assert tracker.scopes[-1].status == "complete"
    assert tracker.scopes[-1].change_complete is True


def test_confirmed_google_records_match_pipeline_schema_and_keep_scope_on_bad_cancellation(monkeypatch):
    import json
    import pipeline

    account = "synthetic-owner@example.invalid"
    items = [
        {"id": "all-day", "status": "confirmed", "summary": "All day",
         "start": {"date": "2030-01-01"}, "end": {"date": "2030-01-02"}, "updated": "2030-01-01T00:00:00Z"},
        {"id": "timed", "status": "confirmed", "summary": "Timed",
         "start": {"dateTime": "2030-01-01T10:00:00", "timeZone": "Australia/Sydney"},
         "end": {"dateTime": "2030-01-01T11:00:00", "timeZone": "Australia/Sydney"},
         "updated": "2030-01-01T00:00:00Z"},
        {"id": "instance", "status": "confirmed", "recurringEventId": "series",
         "originalStartTime": {"dateTime": "2030-01-01T10:00:00+11:00"},
         "start": {"dateTime": "2030-01-01T10:00:00+11:00"},
         "end": {"dateTime": "2030-01-01T11:00:00+11:00"}, "updated": "2030-01-01T00:00:00Z"},
        {"id": "cancelled", "status": "cancelled", "recurringEventId": "series",
         "originalStartTime": {"dateTime": "2030-01-01T10:00:00+11:00"},
         "updated": "2030-01-01T00:00:00Z"},
        {"id": "invalid-cancelled", "status": "cancelled"},
    ]
    calls = []

    class Service:
        def events(self):
            def list_events(**kwargs):
                calls.append(kwargs)
                return types.SimpleNamespace(execute=lambda: {"items": items})
            return types.SimpleNamespace(list=list_events)

    service = Service()
    monkeypatch.setattr(gcal, "prepare_confirmed_session", lambda *_: gcal.ConfirmedCalendarSession(service, object()))
    request = cc.calendar_scope_request(
        {"fetch": {"handler": "connectors.google_calendar", "account": account,
                   "calendar_ids": ["calendar-owner"], "purpose": "synthetic", "consent_revision": "synthetic",
                   "requested_fields": ["id", "source", "start", "end", "status", "all_day", "calendar_id",
                                        "date_iso", "account", "updated", "recurring", "occurrence_id",
                                        "recurring_event_id", "title"]}},
        since="2030-01-01T00:00:00Z", request_id="request", window_end="2030-01-02T00:00:00Z",
    )
    collector = cc.CoverageCollector()
    result = pipeline._fetch_one(
        "google_calendar", gcal, {}, {}, {"max_attempts": 0},
        since=request.window_start, coverage=collector, scope_request=request,
        scope_grant=types.SimpleNamespace(consume=lambda *_: None),
        adapter_identity="connectors.google_calendar",
    )
    assert result[3] is None
    records = [json.loads(line) for line in result[1]]
    assert [record["id"] for record in records] == ["all-day", "timed", "instance", "cancelled"]
    assert records[0]["start"] == "2030-01-01" and records[0]["end"] == "2030-01-02"
    assert records[0]["all_day"] is True and records[0]["date_iso"] == "2030-01-01"
    assert records[1]["start"] == "2030-01-01T10:00:00+11:00"
    assert records[1]["end"] == "2030-01-01T11:00:00+11:00"
    assert records[2]["title"] == "(no title)" and records[2]["occurrence_id"] == "instance"
    assert records[3]["status"] == "cancelled" and records[3]["account"] == account
    assert records[3]["occurrence_id"] == "cancelled" and records[3]["updated"] == "2030-01-01T00:00:00Z"
    assert collector.runs[0].rejected == 1
    assert collector.runs[0].scopes[-1].status == "complete"
    assert any("calendar cancellation revision unavailable" in reason for reason in collector.runs[0].rejection_reasons)
    assert "updated" in calls[0]["fields"] and "recurringEventId" in calls[0]["fields"]


def test_confirmed_cancellation_parse_error_is_counted_and_valid_event_continues(monkeypatch):
    account = "synthetic-owner@example.invalid"
    items = [
        {"id": "bad", "status": "cancelled", "updated": "2030-01-01T00:00:00Z",
         "recurringEventId": "series", "originalStartTime": {"dateTime": "2030-01-01T10:00:00", "timeZone": "Bad/Zone"}},
        {"id": "good", "status": "confirmed", "start": {"date": "2030-01-01"}, "end": {"date": "2030-01-02"}},
    ]
    class Service:
        def events(self):
            return types.SimpleNamespace(list=lambda **_: types.SimpleNamespace(execute=lambda: {"items": items}))
    monkeypatch.setattr(gcal, "prepare_confirmed_session",
                        lambda *_: gcal.ConfirmedCalendarSession(Service(), object()))
    request = cc.calendar_scope_request(
        {"fetch": {"handler": "connectors.google_calendar", "account": account,
                   "calendar_ids": ["calendar-owner"], "purpose": "synthetic", "consent_revision": "synthetic",
                   "requested_fields": ["id", "source", "start", "end", "status", "all_day", "calendar_id",
                                        "date_iso", "account", "updated", "recurring", "occurrence_id"]}},
        since="2030-01-01T00:00:00Z", request_id="request", window_end="2030-01-02T00:00:00Z",
    )
    collector = cc.CoverageCollector()
    with collector.track("google_calendar") as tracker:
        records = list(gcal.fetch_confirmed(
            verified_session=gcal.ConfirmedCalendarSession(Service(), object()), request=request,
            max_results=25, source_tag="google_calendar",
        ))
    assert [record["id"] for record in records] == ["good"]
    assert tracker.rejected == 1 and tracker.scopes[-1].status == "complete"
    assert any("calendar cancellation parse unavailable" in reason for reason in tracker.rejection_reasons)


@pytest.mark.parametrize("zone", [None, "Bad/Zone"])
def test_confirmed_offsetless_timezone_is_rejected_and_valid_event_continues(monkeypatch, zone):
    start = {"dateTime": "2030-01-01T10:00:00"}
    if zone is not None:
        start["timeZone"] = zone
    records, tracker, _service = _run_confirmed_page(monkeypatch, {"items": [
        {"id": "bad", "status": "confirmed", "start": start, "end": {"dateTime": "2030-01-01T11:00:00+11:00"}},
        {"id": "good", "status": "confirmed", "start": {"date": "2030-01-01"}, "end": {"date": "2030-01-02"}},
    ]})
    assert [record["id"] for record in records] == ["good"]
    assert tracker.rejected == 1 and tracker.scopes[-1].status == "complete"
    assert any("calendar event timezone unavailable" in reason for reason in tracker.rejection_reasons)


def test_confirmed_recurrence_parse_error_is_counted_and_valid_event_continues(monkeypatch):
    records, tracker, _service = _run_confirmed_page(monkeypatch, {"items": [
        {"id": "bad", "status": "confirmed", "recurringEventId": "series",
         "originalStartTime": {"dateTime": "2030-01-01T10:00:00"},
         "start": {"dateTime": "2030-01-01T10:00:00+11:00"},
         "end": {"dateTime": "2030-01-01T11:00:00+11:00"}},
        {"id": "good", "status": "confirmed", "start": {"date": "2030-01-01"}, "end": {"date": "2030-01-02"}},
    ]})
    assert [record["id"] for record in records] == ["good"]
    assert tracker.rejected == 1 and tracker.scopes[-1].status == "complete"
    assert any("calendar event recurrence unavailable" in reason for reason in tracker.rejection_reasons)


def test_confirmed_policy_masks_provider_fields_and_excludes_unpublishable_tombstones(monkeypatch):
    import json
    import pipeline

    account = "synthetic-owner@example.invalid"
    raw = [
        {"id": "live", "status": "confirmed", "summary": "Private label",
         "start": {"dateTime": "2030-01-01T10:00:00", "timeZone": "Australia/Sydney"},
         "end": {"dateTime": "2030-01-01T11:00:00", "timeZone": "Australia/Sydney"}},
        {"id": "gone", "status": "cancelled", "recurringEventId": "series",
         "originalStartTime": {"dateTime": "2030-01-01T10:00:00+11:00"},
         "updated": "2030-01-01T00:00:00Z"},
    ]
    calls = []

    class Service:
        def events(self):
            def list_events(**kwargs):
                mask = kwargs["fields"]
                calls.append(mask)
                items = []
                for event in raw:
                    item = {key: value for key, value in event.items()
                            if key in {"id", "status", "start", "end"}
                            or key in {"summary", "updated", "recurringEventId", "originalStartTime"} and key in mask}
                    for key in ("start", "end"):
                        if key in item and "timeZone" not in mask:
                            item[key] = {name: value for name, value in item[key].items() if name != "timeZone"}
                    items.append(item)
                return types.SimpleNamespace(execute=lambda: {"items": items})
            return types.SimpleNamespace(list=list_events)

    monkeypatch.setattr(gcal, "prepare_confirmed_session",
                        lambda *_: gcal.ConfirmedCalendarSession(Service(), object()))
    request = cc.calendar_scope_request(
        {"fetch": {"handler": "connectors.google_calendar", "account": account,
                   "calendar_ids": ["calendar-owner"], "purpose": "synthetic", "consent_revision": "synthetic"}},
        since="2030-01-01T00:00:00Z", request_id="request", window_end="2030-01-02T00:00:00Z",
    )
    collector = cc.CoverageCollector()
    result = pipeline._fetch_one(
        "google_calendar", gcal, {}, {}, {"max_attempts": 0}, since=request.window_start,
        coverage=collector, scope_request=request, scope_grant=types.SimpleNamespace(consume=lambda *_: None),
        adapter_identity="connectors.google_calendar",
    )
    assert result[3] is None
    records = [json.loads(line) for line in result[1]]
    assert len(records) == 1 and set(records[0]) == {
        "id", "source", "start", "end", "status", "all_day", "calendar_id", "date_iso", "grant_revision",
    }
    assert records[0]["grant_revision"] == "synthetic" and "grant_revision" not in calls[0]
    assert "title" not in records[0] and "summary" not in records[0] and "account" not in records[0]
    assert "summary" not in calls[0] and "updated" in calls[0]
    assert "recurringEventId" in calls[0] and "originalStartTime" in calls[0]
    assert "start(date,dateTime,timeZone)" in calls[0] and "end(date,dateTime,timeZone)" in calls[0]
    assert collector.runs[0].rejected == 1 and collector.runs[0].scopes[-1].status == "complete"
    assert any("calendar cancellation policy unavailable" in reason for reason in collector.runs[0].rejection_reasons)

def test_confirmed_request_follows_bounded_page_and_rejects_bad_token(monkeypatch):
    records, tracker, service = _run_confirmed_page(
        monkeypatch,
        [
            {"items": [], "nextPageToken": "page-2"},
            {"items": []},
        ],
    )
    assert (
        records == []
        and tracker.scopes[-1].status == "complete"
        and tracker.scopes[-1].change_complete is True
    )
    assert len(service.calls) == 3 and service.calls[1]["pageToken"] == "page-2"

    _records, bad_tracker, _service = _run_confirmed_page(
        monkeypatch, {"items": [], "nextPageToken": ""},
    )
    assert bad_tracker.scopes[-1].status == "truncated"


def test_confirmed_request_stops_at_page_cap(monkeypatch):
    _records, tracker, _service = _run_confirmed_page(
        monkeypatch,
        {"items": [], "nextPageToken": "next"},
        max_pages=1,
    )
    assert tracker.scopes[-1].status == "truncated"


def test_confirmed_request_reports_provider_failure(monkeypatch):
    records, tracker, _service = _run_confirmed_page(
        monkeypatch, RuntimeError("synthetic provider failure")
    )
    assert records == [] and tracker.scopes[-1].status == "failed"


def test_confirmed_retry_context_hides_calendar_identity(monkeypatch):
    contexts = []
    service = _ConfirmedResponse([{"items": []}])
    session = gcal.ConfirmedCalendarSession(service, object())
    import lib.retry as retry

    def run(fn, **kwargs):
        contexts.append(kwargs["context"])
        return fn()

    monkeypatch.setattr(retry, "with_retry", run)
    list(gcal.fetch_confirmed(
        verified_session=session,
        request=_confirmed_request(),
        max_results=25,
        source_tag="google_calendar",
    ))
    assert contexts == ["confirmed-events.list", "confirmed-events.baseline"]


def test_health_check_rejects_expired_or_unsupported_nonrefreshing_probe(monkeypatch):
    read = MagicMock(side_effect=AssertionError("unbound credential read"))
    monkeypatch.setattr("google_auth._load_token", read)
    with pytest.raises(gcal.AuthorizationRequiredHealthError):
        gcal.health_check({})
    read.assert_not_called()

    monkeypatch.setattr(
        "google_auth.request_google_health_metadata",
        lambda **_kwargs: (_ for _ in ()).throw(PermissionError("expired synthetic grant")),
    )
    with pytest.raises(gcal.AuthorizationRequiredHealthError):
        gcal.health_check(
            {"provider": "google", "token_service": "gcal-oauth-token"},
            account="owner@example.invalid",
            calendar_id="primary",
        )

    with pytest.raises(gcal.UnsupportedHealthProbeError):
        gcal.health_check(
            {"provider": "google", "token_service": "gcal-oauth-token"},
            account="owner@example.invalid",
            calendar_id="calendar-other",
        )


@pytest.mark.parametrize("max_results,request_obj", [
    (True, _confirmed_request()),
    (0, _confirmed_request()),
    (1, types.SimpleNamespace(
        calendar_id="", window_start="2030-01-01T00:00:00Z",
        window_end="2030-01-02T00:00:00Z",
    )),
])
def test_confirmed_request_rejects_invalid_request(max_results, request_obj):
    with pytest.raises((ValueError, PermissionError)):
        list(gcal.fetch_confirmed(
            verified_session=gcal.ConfirmedCalendarSession(object(), object()),
            request=request_obj,
            max_results=max_results,
            source_tag="google_calendar",
        ))


def test_empty_calendar_is_a_complete_scope(patched):
    svc = _FakeService({"primary": [[]]})
    patched(svc)
    recs, tr = _fetch(calendar_ids=["primary"])
    assert (
        recs == []
        and tr.scopes[0].status == "complete"
        and tr.scopes[0].change_complete is False
        and tr.scopes[0].records == 0
    )


@pytest.mark.parametrize('malformed', [None, 'bad page', {}, [None, _evt(2)]])
def test_malformed_google_page_preserves_other_valid_calendar_data(patched, malformed):
    patched(_FakeService({'primary': [[_evt(1)], malformed], 'other': [[_evt(3)]]}))
    recs, tr = _fetch(calendar_ids=['primary', 'other'])
    assert {'e1', 'e3'} <= {r['id'] for r in recs}
    assert {s.scope: s.status for s in tr.scopes} == {'calendar:primary': 'failed', 'calendar:other': 'complete'}
    assert next(s for s in tr.scopes if s.scope == 'calendar:other').change_complete is False
    if isinstance(malformed, list):
        assert 'e2' in {r['id'] for r in recs}


@pytest.mark.parametrize('limit', [0, -1, True, 2.5])
def test_google_invalid_result_limit_is_rejected(patched, limit):
    patched(_FakeService({'primary': [[]]}))
    with pytest.raises(ValueError, match='max_results'):
        _fetch(calendar_ids=['primary'], max_results=limit)


@pytest.mark.parametrize('calendars', [[], '', {}, [''], [1], ['a', 'a']])
def test_google_invalid_explicit_scope_is_rejected(patched, calendars):
    patched(_FakeService({}))
    with pytest.raises(ValueError, match='calendar_ids'):
        _fetch(calendar_ids=calendars)


@pytest.mark.parametrize('days', [0, -1, True, 1.5])
def test_google_invalid_future_window_is_rejected(patched, days):
    patched(_FakeService({'primary': [[]]}))
    with pytest.raises(ValueError, match='window_days'):
        _fetch(calendar_ids=['primary'], window_days=days)


def test_actual_handler_cancellation_withdraws_only_its_calendar(
    patched, tmp_path, monkeypatch, admitted_personal_scope
):
    from catchup_core import adapters, crypto, ids, ledger as lg
    monkeypatch.setenv('ARTHA_LOCAL_DIR', str(tmp_path / 'local'))
    patched(_FakeService({'a': [[_evt(1)]], 'b': [[_evt(1)]]}))
    got = adapters.fetch_via_handler('calendar', 'personal', gcal.fetch, since='2026-10-10T00:00:00Z',
                                    fetch_kwargs={'calendar_ids': ['a', 'b']})
    assert len({r.upstream_id for r in got.records}) == 2
    cipher = crypto.EnvelopeCipher(crypto.StaticKeyProvider({1: b'7' * 32}))
    with lg.Ledger(tmp_path / 'ledger.db', id_key=ids.HmacKey(1, b'i' * 32), cipher=cipher).open() as led:
        led.migrate()
        facts = []
        for index, record in enumerate(got.records):
            sid, _ = led.upsert_signal(lg.SignalInput('calendar', 'personal', record.upstream_id, 'v1',
                                       '2026-10-12T00:00:00Z', f'h{index}', f'blob{index}'))
            facts.append(led.put_fact(lg.FactInput('kids_school', 'test_date', '2026-10-14', 'kid1',
                '2026-10-12T00:00:00Z', evidence=((sid, 0, 4),), obligation_key=f'obligation{index}')))
        patched(_FakeService({'a': [[{'id': 'e1', 'status': 'cancelled'}]], 'b': [[_evt(1)]]}))
        cancelled = adapters.fetch_via_handler('calendar', 'personal', gcal.fetch, since='2026-10-10T00:00:00Z',
                                              fetch_kwargs={'calendar_ids': ['a', 'b']})
        assert cancelled.cancelled == (got.records[0].upstream_id,)
        for upstream in cancelled.cancelled:
            led.cancel_calendar('calendar', 'personal', upstream)
        assert led.get_fact(facts[0], 'owner').status == 'unknown'
        assert led.get_fact(facts[1], 'owner').status == 'current'


class _SyncService(_FakeService):
    def calendarList(self):  # noqa: N802 - provider method name
        return types.SimpleNamespace(get=lambda calendarId, **kwargs: _Exec(lambda: {'id': calendarId}))

    def events(self):
        outer = self

        class _Events:
            def list(self, calendarId, pageToken=None, **kwargs):
                outer.recorder.append({'calendarId': calendarId, 'pageToken': pageToken, **kwargs})

                def execute():
                    page = outer.pages_by_cal[calendarId][int(pageToken or 0)]
                    if isinstance(page, Exception):
                        raise page
                    return page

                return _Exec(execute)

        return _Events()


def test_bounded_google_query_never_publishes_a_sync_cursor(patched):
    patched(_SyncService({'a': [{'items': [], 'nextSyncToken': 'not-a-window-cursor'}]}))
    _, tracker = _fetch(calendar_ids=['a'])
    assert tracker.cursor is None


def test_google_change_feed_preserves_per_calendar_tokens_and_query_contract(patched, tmp_path, monkeypatch):
    import json
    from catchup_core.adapters import fetch_via_handler

    monkeypatch.setenv('ARTHA_LOCAL_DIR', str(tmp_path))
    service = _SyncService({'a': [{'items': [_evt(1)], 'nextSyncToken': ' next-a '}],
                            'b': [{'items': [{'id': 'e2', 'status': 'cancelled',
                                              'updated': '2026-10-14T09:00:00+11:00'}],
                                   'nextSyncToken': 'next-b'}]})
    patched(service)
    result = fetch_via_handler('calendar', 'personal', gcal.fetch, since='2026-10-10T00:00:00Z',
        fetch_kwargs={'calendar_ids': ['a', 'b'], 'sync_changes': True,
                      'sync_tokens': {'a': ' old-a ', 'b': 'old-b'}, 'until': '2030-01-01T00:00:00Z'})
    assert result.status.value == 'complete'
    assert json.loads(result.cursor) == {'version': 1, 'collections': {'a': ' next-a ', 'b': 'next-b'}}
    assert result.cancelled == ('calendar:["b","e2"]',)
    assert all('syncToken' not in call for call in service.recorder)
    assert all({'updatedMin', 'orderBy'} <= call.keys() for call in service.recorder)
    assert all('timeMin' not in call and 'timeMax' not in call for call in service.recorder)
    assert all('updated' in call['fields'] for call in service.recorder)


@pytest.mark.parametrize('last_page', [
    {'items': [None], 'nextSyncToken': 'bad'},
    {'items': [], 'nextPageToken': '1'},
    {'items': [], 'nextPageToken': '', 'nextSyncToken': 'bad'},
    RuntimeError('secret-native-error'),
])
def test_google_incomplete_change_feed_keeps_partial_evidence_without_cursor(patched, last_page, capsys):
    service = _SyncService({'a': [{'items': [_evt(1), {'id': 'gone', 'status': 'cancelled',
                                                       'updated': '2026-10-14T09:00:00+11:00'}],
                                  'nextPageToken': '1'}, last_page]})
    patched(service)
    records, tracker = _fetch(calendar_ids=['a'], sync_changes=True)
    assert {record['id'] for record in records} == {'e1', 'gone'}
    assert tracker.cursor is None
    assert any(scope.status in {'failed', 'truncated'} for scope in tracker.scopes)
    assert 'secret-native-error' not in capsys.readouterr().err
    assert 'secret-native-error' not in str(tracker.scopes)


def test_google_410_is_explicit_reset_not_deletion(patched):
    error = RuntimeError('private provider response')
    error.resp = types.SimpleNamespace(status=410)
    patched(_SyncService({'a': [error]}))
    records, tracker = _fetch(calendar_ids=['a'], sync_changes=True, sync_tokens={'a': 'expired'})
    assert not records and tracker.cursor_reset and not tracker.deleted_collections


@pytest.mark.parametrize('kwargs', [
    {'sync_changes': 'true'},
    {'sync_changes': True, 'sync_tokens': {'other': 'token'}},
    {'sync_changes': True, 'sync_tokens': {'a': ''}},
    {'sync_tokens': {'a': 'token'}},
])
def test_google_invalid_sync_scope_is_rejected_before_provider(patched, kwargs):
    patched(_SyncService({}))
    with pytest.raises(ValueError, match='sync'):
        _fetch(calendar_ids=['a'], **kwargs)


def test_google_404_cannot_prove_collection_deletion(patched):
    error = RuntimeError('secret-native-error')
    error.resp = types.SimpleNamespace(status=404)
    patched(_SyncService({'a': [error]}))
    _, tracker = _fetch(calendar_ids=['a'], sync_changes=True)
    assert not tracker.deleted_collections and tracker.cursor is None
    assert tracker.scopes[0].status == 'failed'


def test_google_validator_rejection_cannot_publish_completed_cursor(patched, tmp_path, monkeypatch):
    from catchup_core.adapters import fetch_via_handler

    monkeypatch.setenv('ARTHA_LOCAL_DIR', str(tmp_path))
    bad = _evt(2)
    bad['start']['dateTime'] = 'not-an-instant'
    patched(_SyncService({'a': [{'items': [_evt(1), bad], 'nextSyncToken': 'uncommittable'}]}))
    result = fetch_via_handler('calendar', 'personal', gcal.fetch, since='2026-10-10T00:00:00Z',
        fetch_kwargs={'calendar_ids': ['a'], 'sync_changes': True, 'until': '2030-01-01T00:00:00Z'})
    assert result.status.value == 'degraded' and len(result.records) == 1
    assert result.cursor is None


def test_google_later_calendar_failure_invalidates_earlier_calendar_cursor(patched):
    patched(_SyncService({'a': [{'items': [_evt(1)], 'nextSyncToken': 'next-a'}],
                         'b': [RuntimeError('secret-native-error')]}))
    records, tracker = _fetch(calendar_ids=['a', 'b'], sync_changes=True)
    assert len(records) == 1 and tracker.cursor is None


def test_google_initial_change_feed_requires_terminal_cursor(patched):
    patched(_SyncService({'a': [{'items': [_evt(1)]}]}))
    records, tracker = _fetch(calendar_ids=['a'], sync_changes=True)
    assert len(records) == 1 and tracker.cursor is None
    assert tracker.scopes[0].status == 'failed'


class _RevisionService(_SyncService):
    def __init__(self, events, *, reject_updated=False):
        super().__init__({'a': []})
        self.changes = events
        self.reject_updated = reject_updated

    def events(self):
        outer = self

        class _Events:
            def list(self, calendarId, pageToken=None, **kwargs):
                outer.recorder.append({'calendarId': calendarId, 'pageToken': pageToken, **kwargs})

                def execute():
                    if outer.reject_updated and 'updatedMin' in kwargs:
                        raise RuntimeError('provider rejected updatedMin')
                    if 'updated' not in kwargs['fields']:
                        events = [{key: value for key, value in event.items() if key != 'updated'}
                                  for event in outer.changes]
                    else:
                        events = list(outer.changes)
                    if 'timeMin' in kwargs or 'timeMax' in kwargs:
                        events = [event for event in events if event.get('start', {}).get('dateTime')
                                  and (not kwargs.get('timeMin') or event['start']['dateTime'] >= kwargs['timeMin'])
                                  and (not kwargs.get('timeMax') or event['start']['dateTime'] < kwargs['timeMax'])]
                    return {'items': events, 'nextSyncToken': 'revision-cursor'}

                return _Exec(execute)

        return _Events()


def _change_event(identifier, *, revision='2030-01-02T12:00:00Z', day='2030-02-20', **extra):
    return {
        'id': identifier, 'status': 'confirmed', 'summary': 'Synthetic occurrence',
        'start': {'dateTime': f'{day}T10:00:00Z'}, 'end': {'dateTime': f'{day}T11:00:00Z'},
        'recurringEventId': 'series', 'originalStartTime': {'dateTime': f'{day}T10:00:00Z'},
        'updated': revision, **extra,
    }


def _revision_fetch(**kwargs):
    return _fetch(since='2030-01-01T10:00:00.123456Z', until='2030-01-03T10:00:00Z',
                  calendar_ids=['a'], sync_changes=True, **kwargs)


def test_google_revision_interval_reconciles_edited_future_occurrence(patched):
    import calendar_writer

    service = _RevisionService([_change_event('future')])
    patched(service)
    records, tracker = _revision_fetch()
    assert [record['id'] for record in records] == ['future']
    assert records[0]['occurrence_id'] == 'future' and records[0]['recurring_event_id'] == 'series'
    assert tracker.scopes[-1].status == 'complete' and tracker.cursor is not None
    assert service.recorder[0]['updatedMin'] == '2030-01-01T10:00:00.123456Z'
    assert 'timeMin' not in service.recorder[0] and 'timeMax' not in service.recorder[0]
    assert 'updated' in service.recorder[0]['fields'] and 'attendees' not in service.recorder[0]['fields']
    raw = records[0] | {'account': 'synthetic-owner', 'grant_revision': 'synthetic-grant'}
    content, degraded = calendar_writer.reconcile_records(calendar_writer._fresh_skeleton(), [raw], b'k' * 32)
    assert degraded == 0 and '2030-02-20' in content and 'artha-calendar:managed:v1' in content


def test_google_revision_interval_excludes_late_records_without_failing(patched):
    service = _RevisionService([
        _change_event('late', revision='2030-01-03T10:00:00.000001Z'),
        _change_event('edge', revision='2030-01-03T10:00:00Z'),
    ])
    patched(service)
    records, tracker = _revision_fetch()
    assert [record['id'] for record in records] == ['edge']
    assert tracker.scopes[-1].status == 'complete' and tracker.cursor is not None


@pytest.mark.parametrize('revision', [None, '', 'not-a-revision', '2030-01-02T12:00:00',
                                     '2030-01-01T10:00:00.123456Z', '2030-01-01T10:00:00Z'])
def test_google_revision_interval_rejects_missing_unparseable_or_old_revision(patched, revision):
    raw = _change_event('invalid')
    if revision is None:
        raw.pop('updated')
    else:
        raw['updated'] = revision
    service = _RevisionService([_change_event('valid'), raw])
    patched(service)
    records, tracker = _revision_fetch()
    assert [record['id'] for record in records] == ['valid']
    assert tracker.scopes[-1].status == 'failed' and tracker.cursor is None


def test_google_revision_interval_forces_updated_in_restricted_field_mask(patched):
    service = _RevisionService([_change_event('future')])
    patched(service)
    records, tracker = _revision_fetch(requested_fields=['id'])
    assert [record['id'] for record in records] == ['future']
    assert 'updated' not in records[0] and 'updated' in service.recorder[0]['fields']
    assert tracker.scopes[-1].status == 'complete' and tracker.cursor is not None


def test_google_revision_interval_provider_rejection_leaves_no_cursor(patched):
    service = _RevisionService([_change_event('future')], reject_updated=True)
    patched(service)
    records, tracker = _revision_fetch()
    assert records == [] and tracker.cursor is None
    assert tracker.scopes[-1].status == 'failed'
    assert service.recorder[0]['updatedMin'] == '2030-01-01T10:00:00.123456Z'


@pytest.mark.parametrize('selected', [('a',), ('primary',), ('a', 'primary')])
def test_google_change_collection_never_lists_account_calendars(patched, selected):
    import calendar_writer

    endpoints = []

    class Service:
        def calendars(self):
            def get(calendarId, **kwargs):
                endpoints.append(('calendars.get', calendarId))
                return _Exec(lambda: {'summary': calendarId, 'description': 'not authorized'})
            return types.SimpleNamespace(get=get)

        def calendarList(self):  # noqa: N802 - provider method name
            def list_calendars(**kwargs):
                endpoints.append(('calendarList.list', kwargs))
                return _Exec(lambda: {'items': [{'id': 'unselected', 'deleted': True}]})

            def get(calendarId, **kwargs):
                endpoints.append(('calendarList.get', calendarId))
                return _Exec(lambda: {'id': calendarId, 'primary': calendarId == 'primary', 'deleted': False})

            return types.SimpleNamespace(list=list_calendars, get=get)

        def events(self):
            def list_events(calendarId, **kwargs):
                endpoints.append(('events.list', calendarId))
                return _Exec(lambda: {'items': [_change_event(f'future-{calendarId}')],
                                      'nextSyncToken': f'cursor-{calendarId}'})
            return types.SimpleNamespace(list=list_events)

    patched(Service())
    records, tracker = _fetch(since='2030-01-01T10:00:00Z', until='2030-01-03T10:00:00Z',
                              calendar_ids=list(selected), sync_changes=True)
    assert {record['calendar_id'] for record in records} == set(selected)
    assert tracker.cursor is not None and not tracker.deleted_collections
    assert all(scope.status == 'complete' for scope in tracker.scopes)
    assert not any(endpoint == 'calendarList.list' for endpoint, _ in endpoints)
    assert not any(endpoint == 'calendars.get' for endpoint, _ in endpoints)
    assert {identifier for endpoint, identifier in endpoints if endpoint == 'events.list'} == set(selected)
    assert all(identifier in selected for endpoint, identifier in endpoints if endpoint != 'calendarList.list')
    raw = [record | {'account': 'synthetic-owner', 'grant_revision': 'synthetic-grant'} for record in records]
    content, degraded = calendar_writer.reconcile_records(calendar_writer._fresh_skeleton(), raw, b'k' * 32)
    assert degraded == 0 and content.count('artha-calendar:managed:v1') == len(selected)


@pytest.mark.parametrize('entry', [None, {}, {'id': 'unselected', 'deleted': True},
                                   {'id': 'owner', 'deleted': True}])
def test_google_selected_calendar_metadata_refuses_invalid_identity(patched, entry):
    class Service(_SyncService):
        def calendarList(self):  # noqa: N802 - provider method name
            return types.SimpleNamespace(get=lambda **kwargs: _Exec(lambda: entry))

    service = Service({'primary': [{'items': [_evt(1)], 'nextSyncToken': 'cursor'}]})
    patched(service)
    records, tracker = _fetch(calendar_ids=['primary'], sync_changes=True)
    assert [record['id'] for record in records] == ['e1']
    assert tracker.deleted_collections == [] and tracker.cursor is None
    assert tracker.scopes[0].scope == 'calendar:primary' and tracker.scopes[0].status == 'failed'


def test_google_selected_primary_metadata_accepts_explicit_bound_deletion(patched):
    class Service(_SyncService):
        def calendarList(self):  # noqa: N802 - provider method name
            return types.SimpleNamespace(get=lambda **kwargs: _Exec(lambda: {
                'id': 'owner', 'primary': True, 'deleted': True,
            }))

    service = Service({})
    patched(service)
    records, tracker = _fetch(calendar_ids=['primary'], sync_changes=True)
    assert records == [] and tracker.deleted_collections == ['primary']
    assert tracker.scopes[0].status == 'complete' and service.recorder == []
