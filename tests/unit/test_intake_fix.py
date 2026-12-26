import json
from datetime import datetime, timezone

import pytest

from gmail_transport import gmail_state, install_gmail_transport


def _gmail(tmp_path, monkeypatch):
    import pipeline
    from lib import local_paths

    root = tmp_path / "local"
    if __import__("sys").platform == "win32":
        from catchup_core.quarantine_fs_windows import ensure_private_directory
        ensure_private_directory(root)
    else:
        root.mkdir()
    monkeypatch.setenv("ARTHA_LOCAL_DIR", str(root))
    registry = tmp_path / "connectors.yaml"
    cfg = {"connectors": {"gmail": {"enabled": True, "provider": "google",
                                     "auth": {"method": "none"}, "fetch": {
        "handler": "connectors.google_email", "account_ref": "owner@example.invalid",
        "account_scope": "personal", "collection": "mailbox", "subjects": ["owner"],
        "admission": {"allowed_sender_domains": ["example.invalid"], "work_label_ids": [],
                      "work_recipient_domains": [], "unknown_metadata": "hold"},
    }}}}
    registry.write_text(json.dumps(cfg), encoding="utf-8")
    monkeypatch.setattr(pipeline, "_CONNECTORS_YAML", registry)
    monkeypatch.setattr(local_paths, "CONNECTORS_REGISTRY", registry)
    state = install_gmail_transport(monkeypatch, tmp_path, registry)
    gmail_state(state, account="owner@example.invalid")
    return cfg, state, root


def test_h0_real_worker_default_since_and_frozen_precision(tmp_path, monkeypatch, capsys):
    import pipeline
    from connectors import google_email
    from lib.connector_coverage import CoverageCollector, CoverageStore

    cfg, state, _ = _gmail(tmp_path, monkeypatch)

    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            value = datetime(2026, 10, 12, 12, 34, 56, 987654, tzinfo=timezone.utc)
            return value if tz is not None else value.replace(tzinfo=None)

    monkeypatch.setattr(pipeline, "datetime", Clock)
    since = pipeline._default_since()
    assert since == "2026-09-28T12:34:56.987654+00:00"
    store = CoverageStore()
    store.publish_current_run_id("synthetic")
    frozen = pipeline._effective_fetch_window({}, since, "2026-10-12T12:34:56Z")
    assert frozen[0] == "2026-09-28T12:34:56Z"
    fetch = cfg["connectors"]["gmail"]["fetch"]
    google_email.publish_run_plan(fetch, frozen[0], frozen[1])
    collector = CoverageCollector(["gmail"])
    result = pipeline._fetch_one("gmail", google_email, {}, fetch, {"max_attempts": 1},
                                 since=since, upper_bound=frozen[1], coverage=collector)
    assert result[3] == "Gmail listing window changed"
    assert any(scope.status == "failed" and "bound_mismatch" in scope.reason
               for scope in collector.runs[0].scopes)
    assert not any(operation in {"messages.list", "messages.get"}
                   for operation, _ in json.loads(state.read_text())["calls"])
    assert "bound_mismatch" in capsys.readouterr().err


def test_h0_full_pipeline_default_since(tmp_path, monkeypatch, capsys):
    import pipeline
    from lib.connector_coverage import CoverageStore

    cfg, state, _ = _gmail(tmp_path, monkeypatch)

    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            value = datetime(2026, 10, 12, 12, 34, 56, 987654, tzinfo=timezone.utc)
            return value if tz is not None else value.replace(tzinfo=None)

    monkeypatch.setattr(pipeline, "datetime", Clock)
    assert pipeline._default_since() == "2026-09-28T12:34:56.987654+00:00"
    assert pipeline.run_pipeline(cfg, coverage_run_id="synthetic") == 0
    scopes = CoverageStore().load()["connectors"]["gmail"]["last_run"]["scopes"]
    assert [(scope["status"], scope["reason"]) for scope in scopes] == [("complete", "")]
    assert [operation for operation, _ in json.loads(state.read_text())["calls"]].count("messages.list") == 1
    assert "provider listing failed" not in capsys.readouterr().err


@pytest.mark.parametrize("since,expected", [
    ("2026-10-10T21:34:56.999999+09:00", False),
    ("2026-10-10T21:34:56+09:00", True),
    ("2026-10-10T12:34:56+00:00", True),
    ("2026-10-10T12:34:57.000001Z", False),
    ("2026-10-10T12:34:55.999999Z", False),
])
def test_h0_frozen_lower_refuses_other_seconds(tmp_path, monkeypatch, since, expected):
    from connectors import google_email
    from lib.connector_coverage import CoverageStore

    cfg, state, _ = _gmail(tmp_path, monkeypatch)
    CoverageStore().publish_current_run_id("synthetic")
    google_email.publish_run_plan(cfg["connectors"]["gmail"]["fetch"],
                                  "2026-10-10T12:34:56Z", "2026-10-12T12:34:56Z")
    if expected:
        assert google_email._listing_query(since).startswith("after:1791635696 ")
    else:
        with pytest.raises(PermissionError, match="window changed"):
            google_email._listing_query(since)
    assert json.loads(state.read_text())["calls"] == []


def test_h0_frozen_fractional_precision_and_naive_refusal(tmp_path, monkeypatch):
    from connectors import google_email
    from lib.connector_coverage import CoverageStore

    cfg, _, _ = _gmail(tmp_path, monkeypatch)
    CoverageStore().publish_current_run_id("synthetic")
    google_email.publish_run_plan(cfg["connectors"]["gmail"]["fetch"],
                                  "2026-10-10T12:34:56.100000Z", "2026-10-12T12:34:56Z")
    assert google_email._listing_query("2026-10-10T12:34:56.100000+00:00")
    with pytest.raises(PermissionError, match="window changed"):
        google_email._listing_query("2026-10-10T12:34:56.200000Z")
    with pytest.raises(ValueError, match="lower bound is invalid"):
        google_email._listing_query("2026-10-10T12:34:56")
    with pytest.raises(ValueError, match="timezone-aware"):
        google_email._same_frozen_lower("2026-10-10T12:34:56",
                                        datetime(2026, 10, 10, tzinfo=timezone.utc))


@pytest.mark.parametrize("page,category", [
    ({"error": 401}, "auth"),
    ({"error": {"code": 403, "message": "private-detail", "errors": []}}, "auth"),
    ({"error": 400}, "http_status_400"),
    ({"messages": "private-detail"}, "malformed_page"),
    ([], "malformed_page"),
    ({}, "empty"),
])
def test_d4_listing_failure_safe_category_and_stderr(tmp_path, monkeypatch, capsys, page, category):
    import pipeline
    from connectors import google_email
    from lib.connector_coverage import CoverageCollector, CoverageStore

    cfg, state, _ = _gmail(tmp_path, monkeypatch)
    gmail_state(state, account="owner@example.invalid", listing_pages=[page] * 5)
    CoverageStore().publish_current_run_id("synthetic")
    fetch = cfg["connectors"]["gmail"]["fetch"]
    google_email.publish_run_plan(fetch, "2026-10-10T12:34:56Z", "2026-10-12T12:34:56Z")
    collector = CoverageCollector(["gmail"])
    result = pipeline._fetch_one("gmail", google_email, {}, fetch, {"max_attempts": 1},
                                 since="2026-10-10T12:34:56Z", upper_bound="2026-10-12T12:34:56Z",
                                 coverage=collector)
    assert result[3] is None
    scope = collector.runs[0].scopes[0]
    stderr = capsys.readouterr().err
    if category == "empty":
        assert (scope.status, scope.reason) == ("complete", "")
        assert "provider listing failed" not in stderr
    else:
        assert scope.status == "failed"
        assert category in scope.reason
        assert category in stderr
        assert "private-detail" not in stderr


def test_d4_bound_mismatch_is_visible_and_no_private_error(tmp_path, monkeypatch, capsys):
    import pipeline
    from connectors import google_email
    from lib.connector_coverage import CoverageCollector, CoverageStore

    cfg, state, _ = _gmail(tmp_path, monkeypatch)
    CoverageStore().publish_current_run_id("synthetic")
    fetch = cfg["connectors"]["gmail"]["fetch"]
    google_email.publish_run_plan(fetch, "2026-10-10T12:34:56Z", "2026-10-12T12:34:56Z")
    collector = CoverageCollector(["gmail"])
    result = pipeline._fetch_one("gmail", google_email, {}, fetch, {"max_attempts": 1},
                                 since="2026-10-10T12:34:57Z", upper_bound="2026-10-12T12:34:56Z",
                                 coverage=collector)
    assert result[3] == "Gmail listing window changed"
    assert any(scope.status == "failed" and "bound_mismatch" in scope.reason
               for scope in collector.runs[0].scopes)
    assert "bound_mismatch" in capsys.readouterr().err
    assert not any(operation == "messages.list" for operation, _ in json.loads(state.read_text())["calls"])


def test_d4_safe_fallback_for_unknown_provider_error():
    from connectors.google_email import _listing_failure_category

    assert _listing_failure_category(RuntimeError("private-detail")) == "provider_request_failed"
    assert _listing_failure_category(PermissionError("private-detail")) == "auth"


def _simple_cfg(tmp_path, monkeypatch):
    return _gmail(tmp_path, monkeypatch)






def test_d1_resume_refuses_checkpoint_without_lower(tmp_path, monkeypatch, capsys):
    import pipeline

    cfg, _, root = _simple_cfg(tmp_path, monkeypatch)
    assert pipeline.run_pipeline(cfg, since="2026-10-10T12:34:56Z", coverage_run_id="owned") == 0
    path = root / "pipeline-checkpoint.json"
    record = json.loads(path.read_text())
    record["lower_utc"] = None
    path.write_text(json.dumps(record), encoding="utf-8")
    assert pipeline.run_pipeline(cfg, resume=True) == 3
    assert "checkpoint lower bound unavailable" in capsys.readouterr().err


def test_d1_cli_rejects_empty_selection(tmp_path, monkeypatch, capsys):
    import pipeline

    _simple_cfg(tmp_path, monkeypatch)
    assert pipeline._main(["--source", "missing"]) == 2
    assert "no connectors match" in capsys.readouterr().err


def test_d2_terminal_unavailable_snapshot_refusal_and_reconciliation(tmp_path, monkeypatch, capsys):
    import checkpoint
    import pipeline
    from lib.connector_coverage import CoverageStore
    from lib.local_paths import read_pipeline_snapshot

    cfg, state, root = _gmail(tmp_path, monkeypatch)
    gmail_state(state, account="owner@example.invalid", listing_pages=[{"error": 400}])
    output = root / "pipeline_output.jsonl"
    assert pipeline.run_pipeline(cfg, since="2026-10-10T12:34:56.987654+00:00",
                                 output_path=output, coverage_run_id="owned") == 3
    err = capsys.readouterr().err
    assert "http_status_400" in err
    assert "bounds are unavailable" in err
    path = root / "pipeline-checkpoint.json"
    record = checkpoint.read_pipeline_progress(path=path)
    assert (record["phase"], record["collection_outcome"], record["evidence_ref"]) == (
        "evidence_ready", "unavailable", None,
    )
    assert record["fetch_windows"]["gmail"]["lower_utc"] == "2026-10-10T12:34:56Z"
    assert read_pipeline_snapshot(output) is None
    with pytest.raises(checkpoint.PipelineCheckpointUnavailable, match="durable evidence|pinned"):
        checkpoint.transition_pipeline_progress(path=path, expected_run_id="owned",
            expected_attempt=1, expected_generation=record["generation"], phase="publishing")
    gmail_state(state, account="owner@example.invalid")
    assert pipeline.run_pipeline(cfg, resume=True, output_path=output) == 0
    record = checkpoint.read_pipeline_progress(path=path)
    assert record["attempt"] == 2
    assert record["evidence_ref"] is not None
    assert record["collection_outcome"] is None
    assert CoverageStore().load()["connectors"]["gmail"]["last_run"]["status"] == "complete"
    assert pipeline.run_pipeline(cfg, resume=True, output_path=output) == 0
    assert checkpoint.read_pipeline_progress(path=path)["attempt"] == 3




def test_d4_truncated_required_scope_exits_three(tmp_path, monkeypatch, capsys):
    import pipeline
    from lib.connector_coverage import CoverageStore

    cfg, state, _ = _gmail(tmp_path, monkeypatch)
    gmail_state(state, account="owner@example.invalid", listing_pages=[{"messages": [{}]}])
    assert pipeline.run_pipeline(cfg, since="2026-10-10T12:34:56Z", coverage_run_id="owned") == 3
    run = CoverageStore().load()["connectors"]["gmail"]["last_run"]
    assert run["scopes"][0]["status"] == "truncated"
    assert "gmail" in capsys.readouterr().err


def test_d2_early_terminal_unavailable_without_workers(tmp_path, monkeypatch):
    import checkpoint
    import pipeline

    _, _, root = _simple_cfg(tmp_path, monkeypatch)
    cfg = {"connectors": {"gmail": {"enabled": True, "fetch": {}}}}
    assert pipeline.run_pipeline(cfg, since="2026-10-10T12:34:56Z", coverage_run_id="owned") == 3
    record = checkpoint.read_pipeline_progress(path=root / "pipeline-checkpoint.json")
    assert (record["phase"], record["collection_outcome"]) == ("evidence_ready", "unavailable")


def test_d2_terminal_positive_without_snapshot_is_degraded(tmp_path, monkeypatch):
    import checkpoint
    import pipeline
    from lib.connector_coverage import ConnectorRun, CoverageCollector

    cfg, _, root = _simple_cfg(tmp_path, monkeypatch)
    assert pipeline.run_pipeline(cfg, since="2026-10-10T12:34:56Z", coverage_run_id="owned") == 0
    record = checkpoint.read_pipeline_progress(path=root / "pipeline-checkpoint.json")
    assert (record["phase"], record["collection_outcome"]) == ("evidence_ready", "degraded")
    empty = CoverageCollector(["gmail"])
    assert pipeline._terminal_collection_outcome(empty) is None
    empty.add(ConnectorRun("gmail", 1, 0, [], None, [], 0))
    assert pipeline._terminal_collection_outcome(empty) == "degraded"


def test_d2_checkpoint_rejects_invalid_terminal_outcomes(tmp_path, monkeypatch):
    import checkpoint

    _, _, root = _simple_cfg(tmp_path, monkeypatch)
    path = root / "pipeline-checkpoint.json"
    record = checkpoint.begin_pipeline_progress(path=path, run_id="owned", policy_revision="policy",
        plan_revision="plan", upper_utc="2026-10-12T12:34:56Z", archive_date="2026-10-12",
        timezone_name="UTC")
    common = {"path": path, "expected_run_id": record["run_id"],
              "expected_attempt": record["attempt"], "expected_generation": record["generation"],
              "phase": "evidence_ready"}
    with pytest.raises(ValueError, match="invalid Pipeline collection outcome"):
        checkpoint.transition_pipeline_progress(**common, collection_outcome="invalid")
    with pytest.raises(checkpoint.PipelineCheckpointUnavailable, match="cannot pin evidence"):
        checkpoint.transition_pipeline_progress(**common, collection_outcome="unavailable",
                                                evidence_ref={"path": "synthetic"})


def _non_fetch(cfg):
    for name in ("copilot_cowork", "m365_identity", "m365_write", "m365_query", "kb"):
        cfg["connectors"][name] = {"enabled": True, "mcp": {"tools": ["synthetic"]}}


def test_d3_non_fetch_entries_are_visible_skips_not_fetch_keys(tmp_path, monkeypatch, capsys):
    import checkpoint
    import pipeline
    from lib.connector_coverage import CoverageStore

    cfg, _, root = _gmail(tmp_path, monkeypatch)
    _non_fetch(cfg)
    registry = pipeline._CONNECTORS_YAML
    registry.write_text(json.dumps(cfg), encoding="utf-8")
    assert pipeline.run_pipeline(cfg, since="2026-10-10T12:34:56Z", coverage_run_id="owned") == 0
    err = capsys.readouterr().err
    assert "0 errors" in err
    assert "no_degraded_or_unavailable_scope" not in err
    data = CoverageStore().load()
    assert set(data["current_run"]["inventory"]) == {"gmail"}
    for name in ("copilot_cowork", "m365_identity", "m365_write", "m365_query", "kb"):
        assert data["connectors"][name]["last_run"]["status"] == "expected_skip"
        assert data["connectors"][name]["last_run"]["error"] == "expected_skip:non_fetch"
        assert name in err
    record = checkpoint.read_pipeline_progress(path=root / "pipeline-checkpoint.json")
    assert set(record["fetch_windows"]) == {"gmail"}


def test_d3_explicit_non_fetch_is_an_error_and_calendar_hold_remains(tmp_path, monkeypatch, capsys):
    import pipeline
    from lib.connector_coverage import CoverageStore

    cfg, _, _ = _gmail(tmp_path, monkeypatch)
    _non_fetch(cfg)
    cfg["connectors"]["google_calendar"] = {
        "enabled": True, "fetch": {"handler": "connectors.google_calendar"},
    }
    pipeline._CONNECTORS_YAML.write_text(json.dumps(cfg), encoding="utf-8")
    assert pipeline.run_pipeline(cfg, since="2026-10-10T12:34:56Z",
                                 source_filter=["copilot_cowork", "google_calendar"],
                                 coverage_run_id="owned") == 3
    err = capsys.readouterr().err
    assert "no_fetch_handler" in err
    assert "calendar_selection_unavailable" in err
    data = CoverageStore().load()["connectors"]
    assert data["copilot_cowork"]["last_run"]["status"] == "unavailable"
    assert data["google_calendar"]["last_run"]["status"] == "unavailable"
    assert data["google_calendar"]["last_run"]["error"] == "calendar_selection_unavailable"
    assert "no all-clear" in err


def test_d3_qualified_calendar_with_non_fetch_skips_stays_qualified(tmp_path, monkeypatch):
    import httplib2
    import pipeline
    from googleapiclient.discovery import build
    from connectors.google_calendar import ConfirmedCalendarSession, fetch_confirmed
    from lib.connector_coverage import ConnectorRun, CoverageCollector, calendar_scope_request

    _, _, _ = _gmail(tmp_path, monkeypatch)
    calls = []

    def calendar_http(_http, uri, method="GET", body=None, headers=None, **kwargs):
        calls.append(uri)
        response = httplib2.Response({"status": "200", "content-type": "application/json"})
        return response, json.dumps({"items": []}).encode("utf-8")

    monkeypatch.setattr(httplib2.Http, "request", calendar_http)
    service = build("calendar", "v3", http=httplib2.Http(), static_discovery=True, cache_discovery=False)
    request = calendar_scope_request(
        {"name": "google_calendar", "fetch": {
            "handler": "connectors.google_calendar", "account": "owner@example.invalid",
            "calendar_ids": ["synthetic-calendar"], "purpose": "synthetic", "consent_revision": "synthetic",
        }}, since="2026-10-10T12:34:56Z", window_end="2026-10-12T12:34:56Z",
        owner_os_account="synthetic-owner", request_id="synthetic",
    )
    coverage = CoverageCollector(["google_calendar"])
    with coverage.track("google_calendar") as tracker:
        assert list(fetch_confirmed(verified_session=ConfirmedCalendarSession(service, None),
                                    request=request, max_results=100, source_tag="google_calendar")) == []
    assert len(calls) == 2
    assert "timeMin=" in calls[0] and "timeMax=" in calls[0]
    assert "timeMin=" not in calls[1] and "timeMax=" not in calls[1]
    assert tracker.scopes[0].change_complete is False
    coverage.add(ConnectorRun("google_calendar", 0, 0, [], None, tracker.scopes, 0))
    coverage.expected_skip("copilot_cowork", "non_fetch")
    qualified = {"google_calendar"}
    assert pipeline._snapshot_disposition(coverage.runs, qualified, set(), False) == "qualified"
    assert coverage.runs[1].status() == "expected_skip"


def test_collection_workers_execute_eight_connectors_in_parallel():
    import threading
    import pipeline

    barrier = threading.Barrier(8, timeout=3)
    with pipeline._DaemonWorkers(8) as workers:
        futures = [workers.submit(lambda: barrier.wait()) for _ in range(8)]
        assert sorted(future.result(timeout=4) for future in futures) == list(range(8))
