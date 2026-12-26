"""B3c synthetic Calendar occurrence reconciliation."""
from __future__ import annotations

import json
import shutil
from pathlib import Path

import pytest

import calendar_writer as writer
import pipeline
from connectors import google_calendar
from lib import connector_coverage as coverage
from lib import local_paths
from schemas.connector_record import validate_record


KEY = b"k" * 32
ACCOUNT = "synthetic-owner"
GRANT = "synthetic-grant"
START = "2030-01-01T10:00:00+00:00"
END = "2030-01-01T11:00:00+00:00"


def event(identifier="event", *, revision="2030-01-01T12:00:00Z", **changes):
    record = {
        "id": identifier, "source": "google_calendar", "account": ACCOUNT,
        "calendar_id": "calendar-a", "grant_revision": GRANT, "title": "Synthetic event",
        "start": START, "end": END, "all_day": False, "status": "confirmed",
        "version": revision,
    }
    record.update(changes)
    return record


def cancellation(identifier, revision="2030-01-02T12:00:00Z", **changes):
    record = event(identifier, revision=revision, status="cancelled", **changes)
    for field in ("start", "end", "title", "all_day"):
        record.pop(field)
    return record


def seed():
    return writer._fresh_skeleton() + "\n- **Authored event**\n  - Date: 2030-01-01\n"


@pytest.fixture
def snapshot(tmp_path, isolated_connector_registry):
    def publish(records, calendar_status=True):
        path = tmp_path / "local" / "pipeline.jsonl"
        store = coverage.CoverageStore()
        run = "synthetic-calendar"
        store.publish_current_run_id(run)
        store.record(coverage.ConnectorRun(
            "google_calendar", len(records), 0, [], None,
            [coverage.ScopeResult("calendar:calendar-a", "complete", records=len(records))],
            0, run_id=run, window_start="2030-01-01T00:00:00Z",
            window_end="2030-01-04T00:00:00Z", scope_revision="scope",
            full_listings={"calendar-a": ("2030-01-01T00:00:00Z", "2030-01-04T00:00:00Z")},
        ), run_id=run)
        meta = pipeline._write_pipeline_snapshot(
            path, [json.dumps(record) for record in records], "complete",
            authorization_config={}, connector_status={"google_calendar": "complete"} if calendar_status else {},
            record_connectors=["google_calendar"] * len(records),
            authorization_digest=local_paths.pipeline_authorization_digest({}),
            destination_intervals=[{
                "connector": "google_calendar", "run_id": run,
                "installation": str(path.parent.resolve()), "key": "synthetic",
                "window_start": "2030-01-01T00:00:00Z", "window_end": "2030-01-04T00:00:00Z",
                "scope_revision": "scope",
            }],
            run_id=run, attempt=1, coverage_store=store,
        )
        store.bind_run_snapshot(["google_calendar"], run_id=run, attempt=1,
                                descriptor_sha256=meta["jsonl_sha256"])
        return path
    return publish


@pytest.fixture
def installation(tmp_path, monkeypatch, isolated_connector_registry):
    local = tmp_path / "local"
    monkeypatch.setenv("ARTHA_LOCAL_DIR", str(local))
    installation = tmp_path / "installation"
    isolated_connector_registry.write_text("{}\n")
    from lib import common
    monkeypatch.setattr(common, "ARTHA_DIR", installation)
    from middleware import pii_middleware
    monkeypatch.setattr(pii_middleware, "ARTHA_DIR", installation)
    scripts = installation / "scripts"
    scripts.mkdir(parents=True)
    shutil.copyfile(Path(pipeline.__file__).with_name("pii_guard.py"), scripts / "pii_guard.py")
    state = tmp_path / "state"
    state.mkdir()
    target = state / "calendar.md"
    target.write_bytes(seed().encode())
    monkeypatch.setattr(writer, "STATE_DIR", state)
    monkeypatch.setattr(writer, "CALENDAR_FILE", target)
    return target


def test_recurring_series_exception_cancellation_and_annotations():
    series = event("series", recurring=True, recurring_event_id="series", occurrence_id="series_1")
    exception = event("exception", recurring=True, recurring_event_id="series", occurrence_id="series_2")
    other = event("other", calendar_id="calendar-b")
    content, degraded = writer.reconcile_records(seed(), [series, exception, other], KEY)
    assert degraded == 0
    assert content.count("artha-calendar:managed:v1") == 3
    content = content.replace("<!-- artha-calendar:end -->", "owner note\n<!-- artha-calendar:end -->", 1)
    renamed = event("exception", revision="2030-01-02T12:00:00Z", recurring=True,
                    recurring_event_id="series", occurrence_id="series_2", title="Renamed")
    content, degraded = writer.reconcile_records(content, [renamed], KEY)
    assert degraded == 0 and "Renamed" in content and "owner note" in content
    removed = cancellation("exception", revision="2030-01-03T12:00:00Z",
                           recurring=True, recurring_event_id="series", occurrence_id="series_2")
    assert validate_record(removed).date_iso == ""
    content, degraded = writer.reconcile_records(content, [removed], KEY)
    assert degraded == 0 and content.count("artha-calendar:managed:v1") == 2
    assert content.count("artha-calendar:cancelled:v1") == 1
    assert "Authored event" in content and "Renamed" not in content
    again, degraded = writer.reconcile_records(content, [renamed], KEY)
    assert again == content and degraded == 0


def test_same_title_calendars_legacy_and_unknown_ownership():
    legacy = "- **Synthetic event**\n  - Date: " + START + "\nowner bytes\n"
    content = seed() + legacy
    reconciled, degraded = writer.reconcile_records(
        content, [event("a"), event("b", calendar_id="calendar-b")], KEY,
    )
    assert reconciled.count("artha-calendar:managed:v1") == 2
    assert legacy in reconciled and degraded == 2
    with pytest.raises(ValueError, match="account"):
        writer.reconcile_records(content, [event("a", account=None)], KEY)


def test_typed_cancellation_rejects_invalid_revision_and_identity():
    assert validate_record(cancellation("a")).id == "a"
    with pytest.raises(ValueError, match="offset-aware"):
        writer.reconcile_records(seed(), [cancellation("a", "2030-01-01T12:00:00")], KEY)
    with pytest.raises(ValueError, match="occurrence_id"):
        writer.reconcile_records(seed(), [cancellation("a", recurring=True, occurrence_id="")], KEY)


def test_verified_snapshot_reconciles_and_refuses_stale_and_unverified(installation, snapshot):
    installation.write_bytes(b"")
    path = snapshot([event("a")])
    assert writer.run(path, link_key=KEY, scope_verifier=lambda *_: True) == 0
    assert "Synthetic event" in installation.read_text()
    prior = installation.read_bytes()
    original = path.read_bytes()
    path.write_bytes(path.read_bytes() + b"x")
    assert writer.run(path, link_key=KEY, scope_verifier=lambda *_: True) == 1
    assert writer.main(["--input", str(path)]) == 3
    assert installation.read_bytes() == prior
    path.write_bytes(original)
    store = coverage.CoverageStore()
    store.publish_current_run_id("new", expected_claim=("synthetic-calendar", 1))
    assert writer.run(path, link_key=KEY, scope_verifier=lambda *_: True) == 3
    assert installation.read_bytes() == prior


def test_writer_refuses_legacy_owned_input_without_receipt(installation, snapshot):
    path = snapshot([event("a", account=None)])
    assert writer.run(path, link_key=KEY, scope_verifier=lambda *_: True) == 1
    assert writer.main(["--input", str(path)]) == 3
    assert installation.read_bytes() == seed().encode()
    assert not coverage.CoverageStore().destination_receipts_path("synthetic-calendar").exists()


def test_stale_snapshot_refusal_exit_three(installation, snapshot):
    path = snapshot([event("a")])
    store = coverage.CoverageStore()
    store.publish_current_run_id("new", expected_claim=("synthetic-calendar", 1))
    assert writer.run(path, link_key=KEY, scope_verifier=lambda *_: True) == 3
    assert installation.read_bytes() == seed().encode()
    assert not store.destination_receipts_path("synthetic-calendar").exists()


def test_cli_missing_local_binding_keeps_b3b_exit_one(installation, snapshot, tmp_path, monkeypatch):
    path = snapshot([event("a")])
    monkeypatch.setenv("ARTHA_LOCAL_DIR", str(tmp_path / "different-local"))
    assert writer.main(["--input", str(path), "--dry-run"]) == 1
    assert installation.read_bytes() == seed().encode()


def test_verified_snapshot_reconciles_series_exception_and_cancellation(installation, snapshot):
    installation.write_bytes(b"")
    series = event("series", recurring=True, recurring_event_id="series", occurrence_id="series_1")
    exception = event("exception", recurring=True, recurring_event_id="series", occurrence_id="series_2")
    removed = cancellation("exception", revision="2030-01-03T12:00:00Z", recurring=True,
                           recurring_event_id="series", occurrence_id="series_2")
    unrelated = event("other", calendar_id="calendar-b")
    path = snapshot([series, exception, removed, unrelated])
    assert writer.run(path, link_key=KEY, scope_verifier=lambda *_: True) == 0
    content = installation.read_text()
    assert content.count("artha-calendar:managed:v1") == 2
    assert content.count("artha-calendar:cancelled:v1") == 1
    assert coverage.CoverageStore().destination_receipts_path("synthetic-calendar").exists()


def test_failed_atomic_replace_preserves_prior_bytes_and_receipt(installation, snapshot, monkeypatch):
    from lib import state_writer

    installation.write_bytes(b"")
    path = snapshot([event("a")])
    before = installation.read_bytes()
    replace = state_writer.os.replace
    attempts = []

    def refuse(source, target):
        if Path(target) == installation:
            attempts.append(True)
            raise OSError("synthetic atomic replacement failure")
        return replace(source, target)

    monkeypatch.setattr(state_writer.os, "replace", refuse)
    assert writer.run(path, link_key=KEY, scope_verifier=lambda *_: True) == 1
    assert attempts == [True]
    assert installation.read_bytes() == before
    assert not coverage.CoverageStore().destination_receipts_path("synthetic-calendar").exists()


def test_google_recurring_exception_and_startless_tombstone():
    raw = {"id": "exception", "recurringEventId": "series", "originalStartTime": {"date": "2030-01-01"},
           "updated": "2030-01-02T12:00:00Z", "status": "confirmed", "summary": "Synthetic",
           "start": {"dateTime": START}, "end": {"dateTime": END}}
    record = google_calendar._parse_event(raw)
    assert record["occurrence_id"] == "exception" and record["recurring_event_id"] == "series"
    assert record["occurrence_start"] == "2030-01-01"
    raw["status"] = "cancelled"
    raw.pop("start")
    raw.pop("end")
    tombstone = google_calendar._cancellation(raw, "calendar-a", "google_calendar")
    assert "start" not in tombstone and tombstone["version"] == raw["updated"]


def test_reconciliation_refuses_conflicts_and_bad_markers():
    content, _ = writer.reconcile_records(seed(), [event("a")], KEY)
    with pytest.raises(ValueError, match="equal or incomparable"):
        writer.reconcile_records(content, [event("a", title="Different")], KEY)
    with pytest.raises(ValueError, match="unknown cancellation marker"):
        writer.reconcile_records(content + "<!-- artha-calendar:cancelled:v9 -->", [event("b")], KEY)
    with pytest.raises(ValueError, match="delta position"):
        writer.reconcile_records(seed(), [event("a", delta_position=-1)], KEY)
    with pytest.raises(ValueError, match="series identity"):
        writer.reconcile_records(seed(), [event("a", recurring=True, occurrence_id="x",
                                               recurring_event_id="")], KEY)
    with pytest.raises(ValueError, match="discriminator"):
        writer.reconcile_records(seed(), [event("a", occurrence_id="")], KEY)
    with pytest.raises(ValueError, match="offset-aware"):
        writer.reconcile_records(seed(), [event("a", version="2030-01-01T12:00:00")], KEY)
    with pytest.raises(ValueError, match="offset-aware"):
        writer.reconcile_records(seed(), [event("a", updated="2030-01-01T12:00:00")], KEY)
    content, _ = writer.reconcile_records(seed(), [event("a", version="opaque")], KEY)
    assert "opaque" in content
    assert writer.reconcile_records(content, [event("a", version="opaque")], KEY)[0] == content
    with pytest.raises(ValueError, match="equal or incomparable"):
        writer.reconcile_records(content, [event("a", version="other")], KEY)
    with pytest.raises(ValueError, match="occurrence_id"):
        writer.reconcile_records(seed(), [event("a", recurring=True, occurrence_id="a") | {"occurrence_id": ""}], KEY)
    assert writer.reconcile_records(seed(), [event("a", recurring=True, occurrence_id="a")], KEY)[1] == 0
    tombstone = writer._format_cancelled(writer._occurrence(cancellation("a"), KEY))
    managed = writer._format_managed(writer._occurrence(event("a"), KEY))
    with pytest.raises(ValueError, match="managed and cancellation"):
        writer.reconcile_records(seed() + tombstone + managed, [event("a")], KEY)
    assert writer._compare({"revision_kind": "time", "revision": "2030-01-01T12:00:00",
                            "content_hmac": "x"}, writer._occurrence(event("a"), KEY)) == "conflict"


def test_known_occurrence_id_only_cancellation_retires_equal_revision():
    content, _ = writer.reconcile_records(seed(), [event("a")], KEY)
    result, degraded = writer.reconcile_records(content, [cancellation("a", revision="2030-01-01T12:00:00Z")], KEY)
    assert degraded == 0 and "artha-calendar:cancelled:v1" in result


def test_writer_no_input_and_no_descriptor_refuse(installation, tmp_path):
    assert writer.run(None, link_key=KEY) == 1
    assert writer.main([]) == 1
    assert writer.run(tmp_path / "missing.jsonl", link_key=KEY) == 3
    assert installation.read_bytes() == seed().encode()


def test_invalid_descriptor_refuses_without_effect(installation, tmp_path):
    path = tmp_path / "local" / "invalid.jsonl"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b"{}\n")
    local_paths.pipeline_snapshot_meta_path(path).write_bytes(b"{")
    assert writer.run(path, link_key=KEY) == 1
    assert installation.read_bytes() == seed().encode()


def test_writer_rechecks_scope_before_writing(installation, snapshot):
    path = snapshot([event("a")])
    decisions = iter([True, False])
    assert writer.run(path, link_key=KEY, scope_verifier=lambda *_: next(decisions)) == 1
    assert installation.read_bytes() == seed().encode()


def test_writer_dry_run_and_stale_revision(installation, snapshot):
    installation.write_bytes(b"")
    path = snapshot([event("a")])
    assert writer.run(path, dry_run=True, verbose=True, link_key=KEY, scope_verifier=lambda *_: True) == 0
    assert installation.read_bytes() == b""
    assert writer.run(path, link_key=KEY, scope_verifier=lambda *_: True) == 0
    prior = installation.read_bytes()
    assert writer.run(path, link_key=KEY, scope_verifier=lambda *_: True) == 0
    assert installation.read_bytes() == prior
    store = coverage.CoverageStore()
    store.publish_current_run_id("new", expected_claim=("synthetic-calendar", 1))
    assert writer.run(path, link_key=KEY, scope_verifier=lambda *_: True) == 3


def test_google_bounds_fields_and_account(monkeypatch):
    import sys
    import types
    from lib import retry

    calls = []
    status = ["confirmed"]

    class Service:
        def calendars(self):
            return types.SimpleNamespace(get=lambda **_: types.SimpleNamespace(execute=lambda: {}))

        def events(self):
            def list_events(**kwargs):
                calls.append(kwargs)
                raw = {"id": "a", "status": status[0], "summary": "Synthetic",
                       "start": {"dateTime": START}, "end": {"dateTime": END},
                       "updated": "2030-01-02T12:00:00Z"}
                if status[0] == "cancelled":
                    raw.pop("start")
                    raw.pop("end")
                return types.SimpleNamespace(execute=lambda: {"items": [raw]})
            return types.SimpleNamespace(list=list_events)

    auth = types.ModuleType("google_auth")
    auth.build_service = lambda *_: Service()
    monkeypatch.setitem(sys.modules, "google_auth", auth)
    monkeypatch.setattr(retry, "with_retry", lambda fn, **_: fn())
    base = {"since": "2030-01-01T00:00:00Z", "auth_context": {"account_identity": ACCOUNT},
            "calendar_ids": ["calendar-a"]}
    for options in (
        {"calendar_ids": None}, {"requested_fields": []}, {"requested_fields": ["attendees"]},
        {"since": "2030-01-01"}, {"until": "invalid"},
        {"until": "2030-01-01T00:00:00Z"}, {"view_start": START},
        {"view_start": "bad", "view_end": END},
        {"view_start": START, "view_end": START},
    ):
        with pytest.raises(ValueError, match="calendar|requested_fields|until|occupancy|view_start|ISO-8601"):
            list(google_calendar.fetch(**(base | options)))
    records = list(google_calendar.fetch(**base, requested_fields=["summary", "updated"],
                                         view_start=START, view_end=END,
                                         until="2030-01-03T00:00:00Z",
                                         grant_revision=GRANT))
    assert records[0]["account"] == ACCOUNT and records[0]["grant_revision"] == GRANT
    assert calls[-1]["timeMin"] == START and calls[-1]["timeMax"] == END
    assert "summary" in calls[-1]["fields"] and "updated" in calls[-1]["fields"]
    assert list(google_calendar.fetch(**base, until="2030-01-02T00:00:00Z")) == []
    status[0] = "cancelled"
    records = list(google_calendar.fetch(**base, grant_revision=GRANT))
    assert records[0]["account"] == ACCOUNT and records[0]["grant_revision"] == GRANT


def test_pipeline_projection_and_typed_cancellation(monkeypatch):
    record = event("a", date_iso=START)
    assert pipeline._project_calendar_record(record, coverage.CALENDAR_DESTINATION_FIELDS)["account"] == ACCOUNT
    with pytest.raises(ValueError, match="projection rejected"):
        pipeline._project_calendar_record(event("a", status="cancelled", start=None, version=None),
                                          coverage.CALENDAR_DESTINATION_FIELDS)
    with pytest.raises(ValueError, match="projection rejected"):
        pipeline._project_calendar_record(record | {"account": 1}, coverage.CALENDAR_DESTINATION_FIELDS)
    with pytest.raises(ValueError, match="projection rejected"):
        pipeline._project_calendar_record(record | {"recurring": "true"}, coverage.CALENDAR_DESTINATION_FIELDS)
    cfg = {"fetch": {"handler": "connectors.google_calendar", "account": ACCOUNT,
                     "calendar_ids": ["calendar-a"], "purpose": "synthetic",
                     "consent_revision": GRANT, "requested_fields": []}}
    with pytest.raises(ValueError, match="requested fields"):
        coverage.calendar_scope_request(cfg, since=START, owner_os_account="synthetic", request_id="r")

    class Handler:
        def fetch(self, **_):
            yield cancellation("a")

    result = pipeline._fetch_one("google_calendar", Handler(), {}, {}, {"max_attempts": 0}, since=START)
    assert json.loads(result[1][0])["status"] == "cancelled"
    for record in (cancellation("a", account=None), cancellation("a", calendar_id=None),
                   cancellation("a", version=None), cancellation("a", occurrence_id="")):
        with pytest.raises(ValueError, match="Calendar cancellation"):
            validate_record(record)
    with pytest.raises(ValueError, match="version is invalid"):
        validate_record({"id": "a", "source": "google_calendar", "status": "cancelled",
                         "account": ACCOUNT, "calendar_id": "calendar-a", "version": ""})
    with pytest.raises(ValueError, match="comparable revision"):
        validate_record({"id": "a", "source": "google_calendar", "status": "cancelled",
                         "account": ACCOUNT, "calendar_id": "calendar-a"})
    cfg["fetch"]["requested_fields"] = [*coverage.CALENDAR_DEFAULT_FIELDS, "account", "grant_revision"]
    request = coverage.calendar_scope_request(cfg, since=START, owner_os_account="synthetic", request_id="r")
    grant = coverage.CalendarScopeGrant(request, coverage.NativeScopeDecision(
        confirmed=True, owner_account="synthetic", request_id="r", selection_revision=request.revision,
    ))

    class ConfirmedHandler:
        def prepare_confirmed_session(self, *_):
            return object()

        def fetch_confirmed(self, **_):
            yield event("a")

    result = pipeline._fetch_one("google_calendar", ConfirmedHandler(), {}, cfg["fetch"],
                                 {"max_attempts": 0}, since=START, scope_request=request, scope_grant=grant)
    assert json.loads(result[1][0])["account"] == ACCOUNT


def test_confirmed_adapter_carries_recurrence_and_revision_to_real_writer(installation, snapshot):
    import types

    calls = []
    live = {
        "id": "exception", "status": "confirmed", "summary": "Synthetic event",
        "start": {"dateTime": START}, "end": {"dateTime": END},
        "updated": "2030-01-01T12:00:00Z", "recurringEventId": "series",
        "originalStartTime": {"dateTime": START},
    }
    cancelled = {
        "id": "exception", "status": "cancelled", "updated": "2030-01-02T12:00:00Z",
        "recurringEventId": "series", "originalStartTime": {"dateTime": START},
    }

    class Service:
        def events(self):
            def list_events(**kwargs):
                calls.append(kwargs)
                return types.SimpleNamespace(execute=lambda: {"items": [live, cancelled]})
            return types.SimpleNamespace(list=list_events)

    request = coverage.calendar_scope_request(
        {"fetch": {"handler": "connectors.google_calendar", "account": ACCOUNT,
                   "calendar_ids": ["calendar-a"], "purpose": "synthetic", "consent_revision": GRANT,
                   "requested_fields": ["summary", "updated", "recurringEventId", "originalStartTime",
                                        "account", "grant_revision", "recurring", "occurrence_id",
                                        "recurring_event_id"]}},
        since=START, owner_os_account="synthetic", request_id="request", window_end=END,
    )
    records = list(google_calendar.fetch_confirmed(
        verified_session=google_calendar.ConfirmedCalendarSession(Service(), object()),
        request=request, max_results=25, source_tag="google_calendar",
    ))
    assert "recurringEventId" in calls[0]["fields"] and "updated" in calls[0]["fields"]
    assert records[0]["recurring"] is True and records[0]["occurrence_id"] == "exception"
    assert records[0]["version"] == live["updated"] and records[0]["title"] == "Synthetic event"
    assert records[0]["account"] == ACCOUNT and records[0]["grant_revision"] == GRANT
    installation.write_bytes(b"")
    path = snapshot(records)
    assert writer.run(path, link_key=KEY, scope_verifier=lambda *_: True) == 0
    content = installation.read_text()
    assert content.count("artha-calendar:cancelled:v1") == 1
    assert "artha-calendar:managed:v1" not in content


def test_pipeline_id_only_cancellation_is_rejected_and_degrades_scope():
    trackers = []

    class Handler:
        def fetch(self, **_):
            coverage.report_scope("calendar:calendar-a", "complete", records=0)
            coverage.report_cursor("candidate")
            trackers.append(coverage._current.get())
            yield {"id": "gone", "status": "cancelled", "source": "google_calendar"}

    collector = coverage.CoverageCollector()
    result = pipeline._fetch_one("google_calendar", Handler(), {}, {}, {"max_attempts": 0},
                                 since=START, coverage=collector)
    assert result[1] == [] and result[3] is None
    run = collector.runs[0]
    assert run.rejected == 1 and run.status() == "degraded"
    assert all(scope.status == "complete" for scope in run.scopes)
    assert run.rejection_reasons == ["calendar cancellation identity unavailable"]
    assert trackers[0].cursor is None
    assert run.window_end is None


def test_writer_holds_when_requested_fields_omit_internal_grant_revision(installation, snapshot):
    record = event("a")
    record.pop("grant_revision")
    before = installation.read_bytes()
    path = snapshot([record])
    assert writer.run(path, link_key=KEY, scope_verifier=lambda *_: True) == 1
    assert writer.LAST_CALENDAR_HOLD == "calendar_grant_unestablished"
    assert installation.read_bytes() == before


def test_empty_calendar_snapshot_without_complete_window_cannot_earn_receipt(installation, snapshot):
    path = snapshot([])
    store = coverage.CoverageStore()
    store.merge(lambda data: data["connectors"]["google_calendar"]["last_run"].pop("full_listings", None))
    assert writer.run(path, link_key=KEY, scope_verifier=lambda *_: True) == 0
    assert not store.destination_receipts_path("synthetic-calendar").exists()


def test_empty_calendar_snapshot_with_complete_window_earns_receipt(installation, snapshot):
    path = snapshot([])
    assert writer.run(path, link_key=KEY, scope_verifier=lambda *_: True) == 0
    assert coverage.CoverageStore().destination_receipts_path("synthetic-calendar").exists()


def test_empty_snapshot_without_calendar_status_cannot_earn_receipt(installation, snapshot):
    path = snapshot([], calendar_status=False)
    assert writer.run(path, link_key=KEY, scope_verifier=lambda *_: True) == 3
    assert not coverage.CoverageStore().destination_receipts_path("synthetic-calendar").exists()


def test_confirmed_projection_keeps_internal_grant_without_requesting_provider_field():
    fields = [*coverage.CALENDAR_DEFAULT_FIELDS, "account"]
    record = event("a")
    assert pipeline._project_calendar_record(record, fields, grant_revision=GRANT)["grant_revision"] == GRANT
    assert "grant_revision" not in fields
    assert "grant_revision" not in pipeline._project_calendar_record(
        {key: value for key, value in record.items() if key != "grant_revision"}, fields)


@pytest.mark.parametrize("trusted", [None, 7, GRANT])
def test_provider_grant_revision_is_never_projected(trusted):
    fields = [*coverage.CALENDAR_DEFAULT_FIELDS, "account", "grant_revision"]
    record = event("a", grant_revision="forged")
    projected = pipeline._project_calendar_record(record, fields, grant_revision=trusted)
    assert projected.get("grant_revision") == (trusted if isinstance(trusted, str) else None)
    assert projected.get("grant_revision") != "forged"


@pytest.mark.parametrize("trusted", [None, GRANT])
def test_pipeline_never_surfaces_provider_grant_revision(trusted):
    import types
    request = types.SimpleNamespace(
        window_start=START, window_end=END, fields=coverage.CALENDAR_DESTINATION_FIELDS,
        account_ref=ACCOUNT, consent_revision=trusted, calendar_id="calendar-a",
    )
    class Handler:
        def prepare_confirmed_session(self, *_):
            return object()
        def fetch_confirmed(self, **_):
            yield event("a", grant_revision="forged")
    result = pipeline._fetch_one("google_calendar", Handler(), {}, {}, {"max_attempts": 0},
                                 since=START, scope_request=request,
                                 scope_grant=types.SimpleNamespace(consume=lambda *_: None),
                                 adapter_identity="connectors.google_calendar")
    assert result[3] is None
    record = json.loads(result[1][0])
    assert record.get("grant_revision") == trusted
    assert record.get("grant_revision") != "forged"


def test_change_collection_requires_frozen_until_and_excludes_late_revisions(monkeypatch):
    import sys
    import types
    from lib import retry

    calls = []
    updated = ["2030-01-03T12:00:00Z"]

    class Service:
        def calendarList(self):
            return types.SimpleNamespace(get=lambda calendarId, **_: types.SimpleNamespace(
                execute=lambda: {"id": calendarId}))

        def calendars(self):
            return types.SimpleNamespace(get=lambda **_: types.SimpleNamespace(execute=lambda: {}))

        def events(self):
            def list_events(**kwargs):
                calls.append(kwargs)
                event = {"id": "late", "status": "confirmed", "summary": "Synthetic",
                         "start": {"dateTime": START}, "end": {"dateTime": END},
                         "updated": updated[0]}
                if updated[0] is None:
                    event.pop("updated")
                return types.SimpleNamespace(execute=lambda: {"items": [event], "nextSyncToken": "cursor"})
            return types.SimpleNamespace(list=list_events)

    auth = types.ModuleType("google_auth")
    auth.build_service = lambda *_: Service()
    monkeypatch.setitem(sys.modules, "google_auth", auth)
    monkeypatch.setattr(retry, "with_retry", lambda fn, **_: fn())
    base = {"since": START, "auth_context": {}, "calendar_ids": ["calendar-a"], "sync_changes": True}
    with pytest.raises(ValueError, match="until"):
        list(google_calendar.fetch(**base))
    assert calls == []
    collector = coverage.CoverageCollector()
    with collector.track("google_calendar") as tracker:
        assert list(google_calendar.fetch(**base, until="2030-01-02T00:00:00Z")) == []
    assert calls[0]["updatedMin"] == START
    assert "timeMin" not in calls[0] and "timeMax" not in calls[0]
    assert tracker.cursor is not None and tracker.scopes[-1].status == "complete"
    updated[0] = None
    with coverage.CoverageCollector().track("google_calendar") as tracker:
        assert list(google_calendar.fetch(**base, until="2030-01-04T00:00:00Z")) == []
    assert tracker.cursor is None and tracker.scopes[-1].status == "failed"


def test_bounded_token_read_is_replaced_and_checks_both_revision_bounds(monkeypatch):
    import sys
    import types
    from lib import retry

    calls = []
    updated = ["2030-01-01T09:00:00Z"]

    class Service:
        def calendarList(self):
            return types.SimpleNamespace(get=lambda calendarId, **_: types.SimpleNamespace(
                execute=lambda: {"id": calendarId}))

        def calendars(self):
            return types.SimpleNamespace(get=lambda **_: types.SimpleNamespace(execute=lambda: {}))

        def events(self):
            def list_events(**kwargs):
                calls.append(kwargs)
                raw = {"id": "outside", "status": "confirmed", "summary": "Synthetic",
                       "start": {"dateTime": START}, "end": {"dateTime": END}, "updated": updated[0]}
                return types.SimpleNamespace(execute=lambda: {"items": [raw], "nextSyncToken": "cursor"})
            return types.SimpleNamespace(list=list_events)

    auth = types.ModuleType("google_auth")
    auth.build_service = lambda *_: Service()
    monkeypatch.setitem(sys.modules, "google_auth", auth)
    monkeypatch.setattr(retry, "with_retry", lambda fn, **_: fn())
    with coverage.CoverageCollector().track("google_calendar") as tracker:
        records = list(google_calendar.fetch(
            since=START, until=END, auth_context={}, calendar_ids=["calendar-a"],
            sync_changes=True, sync_tokens={"calendar-a": "old-token"},
        ))
    assert records == [] and tracker.cursor is None
    assert tracker.scopes[-1].status == "failed"
    assert "syncToken" not in calls[0]
    assert "timeMin" not in calls[0] and "timeMax" not in calls[0]
    assert calls[0]["updatedMin"] == START


def test_full_listing_requires_explicit_window_and_cannot_mix_change():
    base = {"since": START, "auth_context": {}, "calendar_ids": ["calendar-a"]}
    with pytest.raises(ValueError, match="boolean"):
        list(google_calendar.fetch(**base, full_listing="yes"))
    with pytest.raises(ValueError, match="cannot be combined"):
        list(google_calendar.fetch(**base, full_listing=True, sync_changes=True, until=END))
    with pytest.raises(ValueError, match="explicit occupancy window"):
        list(google_calendar.fetch(**base, full_listing=True))


def test_authorized_etag_is_carried_without_attendee_fields():
    raw = {"id": "a", "etag": "opaque", "start": {"dateTime": START}, "end": {"dateTime": END}}
    assert google_calendar._parse_event(raw, fields={"etag"})["version"] == "opaque"


def test_default_fetch_mask_never_requests_or_parses_attendees(monkeypatch):
    import sys
    import types
    from lib import retry

    calls = []

    class GuardedEvent(dict):
        def get(self, key, default=None):
            if key == "attendees":
                raise AssertionError("unauthorized attendees parsed")
            return super().get(key, default)

    raw = GuardedEvent(id="a", status="confirmed", summary="Synthetic",
                       start={"dateTime": START}, end={"dateTime": END},
                       attendees=[{"email": "hidden@example.invalid"}])

    class Service:
        def calendars(self):
            return types.SimpleNamespace(get=lambda **_: types.SimpleNamespace(execute=lambda: {}))

        def events(self):
            def list_events(**kwargs):
                calls.append(kwargs)
                return types.SimpleNamespace(execute=lambda: {"items": [raw]})
            return types.SimpleNamespace(list=list_events)

    auth = types.ModuleType("google_auth")
    auth.build_service = lambda *_: Service()
    monkeypatch.setitem(sys.modules, "google_auth", auth)
    monkeypatch.setattr(retry, "with_retry", lambda fn, **_: fn())
    records = list(google_calendar.fetch(since=START, auth_context={}, calendar_ids=["calendar-a"]))
    assert "fields" in calls[0] and "attendees" not in calls[0]["fields"]
    assert "attendees" not in records[0]
