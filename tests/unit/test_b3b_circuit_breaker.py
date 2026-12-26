import copy
import json
import time
from contextlib import contextmanager
from unittest.mock import MagicMock

import pytest

import action_queue
import pipeline
from connectors import google_email, msgraph_email
from lib import connector_coverage as cc
from lib import local_paths

ARTHA_TEST_OWNER = {"requirements": ["RA-01", "RA-08", "RA-09", "RA-16"]}


def _grant(monkeypatch):
    connector = {"fetch": {
        "handler": "connectors.google_calendar", "account": "owner@example.invalid",
        "calendar_ids": ["calendar-owner"], "purpose": "synthetic",
        "consent_revision": "single-request",
    }}
    monkeypatch.setattr(cc, "_native_scope_verifier", lambda request, owner: cc.NativeScopeDecision(
        True, request.account_ref, request.request_id, request.revision,
    ))
    return cc.confirm_calendar_scope(
        connector, since="2030-01-01T00:00:00Z", owner_os_account="synthetic",
        request_id="request-1",
    )


@pytest.mark.parametrize("copier", [copy.copy, copy.deepcopy])
def test_rl2b_grant_copies_share_consumption(copier, monkeypatch):
    grant = _grant(monkeypatch)
    copied = copier(grant)
    grant.consume(grant.request)
    with pytest.raises(PermissionError, match="consumed"):
        copied.consume(copied.request)
    with pytest.raises(PermissionError, match="consumed"):
        grant.consume(grant.request)


def test_rl5b_unlock_failure_does_not_reenter_fence(tmp_path, monkeypatch):
    entered = []

    @contextmanager
    def fence(_path):
        entered.append("enter")
        try:
            yield
        finally:
            raise cc.SessionBusy("session lock release failed")

    monkeypatch.setattr(cc, "publication_fence", fence)
    with pytest.raises(cc.SessionBusy, match="release failed"):
        with cc._coverage_publication_fence(tmp_path / "coverage.json"):
            entered.append("effect")
    assert entered == ["enter", "effect"]


def _snapshot(tmp_path, monkeypatch, *, intervals):
    local = tmp_path / "local"
    monkeypatch.setenv("ARTHA_LOCAL_DIR", str(local))
    registry = tmp_path / "registry.yaml"
    cfg = {"connectors": {"gmail": {"enabled": True}}}
    registry.write_text(json.dumps(cfg), encoding="utf-8")
    monkeypatch.setattr(local_paths, "CONNECTORS_REGISTRY", registry)
    monkeypatch.setattr(pipeline, "_CONNECTORS_YAML", registry)
    cc.CoverageStore().publish_current_run_id("run")
    output = local / "pipeline_output.jsonl"
    publication = pipeline._write_pipeline_snapshot(
        output, ['{"id":"mail"}'], "complete", authorization_config=cfg,
        authorization_digest=local_paths.pipeline_authorization_digest(cfg),
        connector_status={"gmail": "complete"}, record_connectors=["gmail"],
        destination_intervals=intervals, run_id="run", attempt=1,
    )
    store = cc.CoverageStore()
    for interval in intervals:
        store.record(cc.ConnectorRun(
            interval["connector"], 1, 0, [], None,
            [cc.ScopeResult("mailbox", "complete", records=1)], elapsed=0.0,
            window_start=interval["window_start"], window_end=interval["window_end"],
            scope_revision=interval["scope_revision"],
        ), run_id="run")
    store.bind_run_snapshot([item["connector"] for item in intervals], run_id="run",
                            attempt=1, descriptor_sha256=publication["jsonl_sha256"])
    return output, cfg, publication


def test_rl4b_descriptor_uses_frozen_plan_revision(tmp_path, monkeypatch):
    interval = {"connector": "gmail", "run_id": "run", "installation": str(tmp_path),
                "window_start": "2030-01-01T00:00:00Z",
                "window_end": "2030-01-02T00:00:00Z", "scope_revision": "scope"}
    output, cfg, publication = _snapshot(tmp_path, monkeypatch, intervals=[interval])
    assert publication["plan_revision"] != publication["authorization_digest"]
    assert publication["plan_revision"] == pipeline._pipeline_plan_revision({
        "gmail": (interval["window_start"], interval["window_end"], "scope", ""),
    })
    assert local_paths.read_pipeline_snapshot(output, authorization_config=cfg)


@pytest.mark.parametrize("missing", [False, True])
def test_rl4b_reader_refuses_null_or_missing_record_bounds(tmp_path, monkeypatch, missing):
    interval = {"connector": "gmail", "run_id": "run", "installation": str(tmp_path),
                "window_start": "2030-01-01T00:00:00Z",
                "window_end": "2030-01-02T00:00:00Z", "scope_revision": "scope"}
    output, cfg, publication = _snapshot(tmp_path, monkeypatch, intervals=[interval])
    meta = local_paths.pipeline_snapshot_meta_path(output)
    publication.pop("published_body")
    if missing:
        publication.pop("window_start")
    else:
        publication["window_start"] = None
    meta.write_text(json.dumps(publication), encoding="utf-8")
    assert local_paths.read_pipeline_snapshot(output, authorization_config=cfg) is None
    assert local_paths.pipeline_snapshot_was_refused(output)


def test_rl4b_writer_refuses_records_without_bounds(tmp_path, monkeypatch):
    with pytest.raises(OSError, match="bounds"):
        _snapshot(tmp_path, monkeypatch, intervals=[])


def test_rl4b_writer_refuses_explicit_plan_mismatch(tmp_path, monkeypatch):
    local = tmp_path / "local"
    monkeypatch.setenv("ARTHA_LOCAL_DIR", str(local))
    registry = tmp_path / "registry.yaml"
    cfg = {"connectors": {"gmail": {"enabled": True}}}
    registry.write_text(json.dumps(cfg), encoding="utf-8")
    monkeypatch.setattr(local_paths, "CONNECTORS_REGISTRY", registry)
    monkeypatch.setattr(pipeline, "_CONNECTORS_YAML", registry)
    cc.CoverageStore().publish_current_run_id("run")
    output = local / "pipeline_output.jsonl"
    with pytest.raises(OSError, match="plan revision mismatch"):
        pipeline._write_pipeline_snapshot(
            output, ['{"id":"mail"}'], "complete", authorization_config=cfg,
            authorization_digest=local_paths.pipeline_authorization_digest(cfg),
            connector_status={"gmail": "complete"}, record_connectors=["gmail"],
            destination_intervals=[{"connector": "gmail", "run_id": "run",
                "window_start": "2030-01-01T00:00:00Z",
                "window_end": "2030-01-02T00:00:00Z", "scope_revision": "scope"}],
            plan_revision="0" * 64, run_id="run", attempt=1,
        )
    assert not output.exists()


@pytest.mark.parametrize("outside_date,outside_sender", [
    ("1893456000000", "sender@example.invalid"),
    ("1893542400000", "sender@outside.invalid"),
], ids=["exact-since", "sender-domain"])
def test_rl7b_gmail_fetches_metadata_before_payload(
        monkeypatch, tmp_path, isolated_connector_registry, outside_date, outside_sender):
    calls = []
    local = tmp_path / "local"
    monkeypatch.setenv("ARTHA_LOCAL_DIR", str(local))
    fetch = {
        "handler": "connectors.google_email",
        "admission": {"allowed_sender_domains": ["example.invalid"], "work_label_ids": [],
                      "work_recipient_domains": [], "unknown_metadata": "hold"},
        "account_ref": "owner@example.invalid", "account_scope": "personal",
        "collection": "mailbox", "subjects": ["owner"],
    }
    isolated_connector_registry.write_text(json.dumps({
        "connectors": {"gmail": {"enabled": True, "fetch": fetch}},
    }), encoding="utf-8")
    cc.CoverageStore().publish_current_run_id("run")
    google_email.publish_run_plan(fetch, "2030-01-01T00:00:00Z", "2030-01-02T00:00:00Z")
    headers = [{"name": "From", "value": "sender@example.invalid"},
               {"name": "To", "value": "owner@example.invalid"},
               {"name": "Subject", "value": "Synthetic"}]

    def request(method, params, **_kwargs):
        calls.append((method, params))
        if method == "getProfile":
            return {"emailAddress": "owner@example.invalid"}
        if method == "messages.list":
            return {"messages": [{"id": "out"}, {"id": "in"}]}
        if params.get("format") == "metadata":
            message_headers = headers if params["id"] == "in" else [
                {"name": "From", "value": outside_sender}, *headers[1:],
            ]
            return {"id": params["id"], "internalDate": "1893542400000" if params["id"] == "in" else outside_date,
                    "labelIds": ["INBOX"], "payload": {"headers": message_headers}}
        return {"id": params["id"], "internalDate": "1893542400000", "payload": {"headers": headers}}

    monkeypatch.setattr(google_email, "_request_with_retry", request)
    records = list(google_email.fetch(
        since="2030-01-01T00:00:00Z", until="2030-01-02T00:00:00Z",
        auth_context={}, **{key: fetch[key] for key in (
            "admission", "account_ref", "account_scope", "collection", "subjects",
        )},
    ))
    assert [r["id"] for r in records] == ["in"]
    message_calls = [(p["id"], p["format"]) for m, p in calls if m == "messages.get"]
    assert [item for item in message_calls if item[0] == "out"] == [("out", "metadata")]
    assert [item for item in message_calls if item[0] == "in"] == [("in", "metadata"), ("in", "full")]


def test_rl7b_graph_requests_exact_bounds_and_metadata_only(monkeypatch):
    from lib import msgraph

    calls = []

    def graph(_token, path, params):
        calls.append((path, params))
        if path.endswith("/messages"):
            return {"value": [{"id": "out", "receivedDateTime": "2030-01-03T00:00:00Z"},
                              {"id": "in", "receivedDateTime": "2030-01-01T12:00:00Z"}]}
        return {"id": "in", "receivedDateTime": "2030-01-01T12:00:00Z"}

    monkeypatch.setattr(msgraph, "_graph_get", graph)
    records = list(msgraph_email.fetch(
        since="2030-01-01T00:00:00Z", until="2030-01-02T00:00:00Z",
        auth_context={"access_token": "synthetic"},
    ))
    assert [r["id"] for r in records] == ["in"]
    assert calls[0][1]["$filter"] == (
        "receivedDateTime gt 2030-01-01T00:00:00Z and receivedDateTime le 2030-01-02T00:00:00Z"
    )
    assert set(calls[0][1]["$select"].split(",")) == {"id", "receivedDateTime"}
    assert [path for path, _ in calls] == ["/me/mailFolders/inbox/messages", "/me/messages/in"]


def test_rl9b_queue_init_rechecks_deadline_between_blocking_calls(tmp_path, monkeypatch):
    monkeypatch.setenv("ARTHA_LOCAL_DIR", str(tmp_path / "local"))
    now = [time.monotonic()]
    monkeypatch.setattr(action_queue.time, "monotonic", lambda: now[0])
    original = action_queue._open_db

    def open_db(path, **kwargs):
        conn = original(path, **kwargs)
        now[0] += 20
        return conn

    monkeypatch.setattr(action_queue, "_open_db", open_db)
    with pytest.raises(TimeoutError, match="deadline expired"):
        action_queue.ActionQueue(tmp_path, deadline=now[0] + 10)


def test_rl9b_list_propagates_absolute_deadline(tmp_path, monkeypatch):
    import action_orchestrator as orch

    queue = MagicMock()
    queue.list_pending_summary.return_value = []
    @contextmanager
    def readonly(*args, **kwargs):
        yield queue
    factory = MagicMock(side_effect=readonly)
    monkeypatch.setattr(action_queue.ActionQueue, "open_readonly", factory)
    deadline = time.monotonic() + 20
    assert orch.cmd_list(tmp_path, deadline=deadline) == 0
    factory.assert_called_once_with(tmp_path, deadline=deadline)


def test_rl9b_list_refuses_expiry_and_bounds_secondary_reads(tmp_path, monkeypatch):
    import action_orchestrator as orch
    from types import SimpleNamespace

    now = [time.monotonic()]
    monkeypatch.setattr(orch.time, "monotonic", lambda: now[0])
    queue = MagicMock()
    queue.list_pending_summary.return_value = [SimpleNamespace(id="proposal", friction="standard")]
    @contextmanager
    def readonly(*args, **kwargs):
        yield queue
    factory = MagicMock(side_effect=readonly)
    monkeypatch.setattr(action_queue.ActionQueue, "open_readonly", factory)
    assert orch.cmd_list(tmp_path, deadline=now[0] - 1) == 3
    factory.assert_not_called()
    deadline = now[0] + 10
    conn = MagicMock()
    conn.execute.return_value.fetchone.return_value = None
    queue._conn = conn
    monkeypatch.setattr(orch, "_acceptance_rate_windowed", lambda *_args, **_kwargs: None)
    assert orch.cmd_list(tmp_path, deadline=deadline) == 0
    assert factory.call_args.kwargs["deadline"] == deadline
    queue.list_pending_summary.side_effect = lambda: (now.__setitem__(0, now[0] + 20) or [])
    assert orch.cmd_list(tmp_path, deadline=deadline) == 3


def test_rl9b_final_audit_refuses_expiry(tmp_path, monkeypatch):
    import action_orchestrator as orch

    now = [time.monotonic()]
    monkeypatch.setattr(orch.time, "monotonic", lambda: now[0])
    audit = MagicMock(side_effect=lambda *_args: now.__setitem__(0, now[0] + 20))
    monkeypatch.setattr(orch, "_audit_log", audit)
    assert orch._audit_before_deadline(tmp_path, "audit", now[0] + 10) is False
    assert orch._audit_before_deadline(tmp_path, "audit", now[0] - 1) is False
    assert audit.call_count == 1


@pytest.mark.parametrize("failure_at", [1, 2])
def test_rl9b_list_secondary_read_expiry_is_refused(tmp_path, monkeypatch, failure_at):
    import action_orchestrator as orch
    from types import SimpleNamespace

    now = [time.monotonic()]
    monkeypatch.setattr(orch.time, "monotonic", lambda: now[0])
    queue = MagicMock()
    queue.list_pending_summary.return_value = [SimpleNamespace(id="proposal", friction="standard")]
    @contextmanager
    def readonly(*args, **kwargs):
        yield queue
    monkeypatch.setattr(action_queue.ActionQueue, "open_readonly", readonly)
    if failure_at == 1:
        queue.list_pending_summary.side_effect = lambda: (now.__setitem__(0, now[0] + 20) or [])
    else:
        def rate(*_args, **_kwargs):
            now[0] += 20
            return None
        monkeypatch.setattr(orch, "_acceptance_rate_windowed", rate)
    assert orch.cmd_list(tmp_path, deadline=now[0] + 10) == 3


def test_rl9b_action_authority_store_failure_is_refused(monkeypatch):
    import action_orchestrator as orch
    import hashlib

    body = b'{"source":"gmail"}\n'
    authority = orch.ActionRunAuthority(
        body, "run", 1, hashlib.sha256(body).hexdigest(),
        local_paths.pipeline_authorization_digest(), ("gmail",), object(), object(),
    )
    monkeypatch.setattr(cc.CoverageStore, "require_consistent_run", lambda _self: (_ for _ in ()).throw(OSError("synthetic")))
    assert orch._action_authority_is_current(authority) is False


def test_rl5b_classifier_receipt_failure_refuses(tmp_path, monkeypatch, isolated_connector_registry):
    import email_classifier
    from tests.catchup_core.calendar_publication import publish_snapshot

    local = tmp_path / "local"
    monkeypatch.setenv("ARTHA_LOCAL_DIR", str(local))
    cfg = {"connectors": {"gmail": {"enabled": True}}}
    output = local / "pipeline_output.jsonl"
    publish_snapshot(output, ['{"id":"mail","source":"gmail","subject":"x"}'],
                     config=cfg, connector_status={"gmail": "complete"},
                     record_connectors=["gmail"], bind=True)
    monkeypatch.setattr(cc.CoverageStore, "record_destination_receipt",
                        lambda *_args, **_kwargs: (_ for _ in ()).throw(OSError("synthetic")))
    assert email_classifier.main(["--input", str(output), "--output", str(local / "classified.jsonl")]) == 3


def test_rl5b_classifier_fence_busy_refuses(tmp_path, monkeypatch, isolated_connector_registry):
    import email_classifier
    from tests.catchup_core.calendar_publication import publish_snapshot

    local = tmp_path / "local"
    monkeypatch.setenv("ARTHA_LOCAL_DIR", str(local))
    cfg = {"connectors": {"gmail": {"enabled": True}}}
    output = local / "pipeline_output.jsonl"
    publish_snapshot(output, ['{"id":"mail","source":"gmail","subject":"x"}'],
                     config=cfg, connector_status={"gmail": "complete"},
                     record_connectors=["gmail"], bind=True)

    @contextmanager
    def busy(_path):
        raise cc.SessionBusy("synthetic")
        yield

    monkeypatch.setattr(cc, "_coverage_publication_fence", busy)
    assert email_classifier.main(["--input", str(output), "--output", str(local / "classified.jsonl")]) == 3


def test_rl9b_open_closes_connection_on_unexpected_failure(tmp_path, monkeypatch):
    conn = MagicMock()
    conn.execute.side_effect = RuntimeError("synthetic")
    monkeypatch.setattr(action_queue.sqlite3, "connect", lambda *_args, **_kwargs: conn)
    with pytest.raises(RuntimeError, match="synthetic"):
        action_queue._open_db(tmp_path / "actions.db", deadline=time.monotonic() + 10)
    conn.close.assert_called_once()


@pytest.mark.parametrize("change", ["snapshot", "attempt", "status", "hash", "interval", "name", "end"])
def test_rl4b_reader_refuses_inconsistent_receipt_parts(tmp_path, monkeypatch, change):
    interval = {"connector": "gmail", "run_id": "run", "installation": str(tmp_path),
                "window_start": "2030-01-01T00:00:00Z",
                "window_end": "2030-01-02T00:00:00Z", "scope_revision": "scope"}
    output, cfg, publication = _snapshot(tmp_path, monkeypatch, intervals=[interval])
    publication.pop("published_body")
    receipt = publication["destination_receipts"]["snapshot"]
    if change == "snapshot":
        publication["destination_receipts"]["snapshot"] = []
    elif change == "attempt":
        receipt["attempt"] = 2
    elif change == "status":
        receipt["status"] = "held"
    elif change == "hash":
        receipt["snapshot_sha256"] = "0" * 64
    elif change == "interval":
        receipt["intervals"] = [None]
    elif change == "name":
        receipt["intervals"][0]["connector"] = ""
    else:
        receipt["intervals"][0]["window_end"] = ""
    local_paths.pipeline_snapshot_meta_path(output).write_text(json.dumps(publication), encoding="utf-8")
    assert local_paths.read_pipeline_snapshot(output, authorization_config=cfg) is None


@pytest.mark.parametrize("failure", ["missing", "identity", "payload"])
def test_rl7b_gmail_refuses_unverifiable_metadata_or_payload(monkeypatch, failure):
    def request(method, params, **_kwargs):
        if method == "messages.list":
            return {"messages": [{"id": "in"}]}
        if params["format"] == "metadata":
            if failure == "missing":
                return {"id": "in"}
            if failure == "identity":
                return {"id": "other", "internalDate": "1893542400000"}
            return {"id": "in", "internalDate": "1893542400000"}
        return {"id": "in", "internalDate": "1893542401000", "payload": {}}

    monkeypatch.setattr(google_email, "_request_with_retry", request)
    assert list(google_email.fetch(
        since="2030-01-01T00:00:00Z", until="2030-01-02T00:00:00Z", auth_context={},
    )) == []


@pytest.mark.parametrize("failure", ["missing", "identity", "timestamp"])
def test_rl7b_graph_refuses_unverifiable_payload(monkeypatch, failure):
    from lib import msgraph

    def graph(_token, path, _params):
        if path.endswith("/messages"):
            return {"value": [{"id": "in", "receivedDateTime": "2030-01-01T12:00:00Z"}]}
        if failure == "missing":
            raise ValueError("missing")
        if failure == "identity":
            return {"id": "other", "receivedDateTime": "2030-01-01T12:00:00Z"}
        return {"id": "in", "receivedDateTime": "2030-01-01T13:00:00Z"}

    monkeypatch.setattr(msgraph, "_graph_get", graph)
    assert list(msgraph_email.fetch(
        since="2030-01-01T00:00:00Z", until="2030-01-02T00:00:00Z",
        auth_context={"access_token": "synthetic"},
    )) == []
