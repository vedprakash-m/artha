import base64
import io
import json
import sys
import time
import urllib.error
import threading
import os
import subprocess
import shutil
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from connectors import google_email as gmail
from lib import connector_coverage as cc


def _message(mid, *, multipart=False, delivered=False, newsletter=False):
    def data(text):
        return base64.urlsafe_b64encode(text.encode()).decode()
    headers = [
        {"name": "From", "value": "sender@example.invalid"},
        {"name": "To", "value": "owner@example.invalid"},
        {"name": "Subject", "value": "Synthetic"},
    ]
    if delivered:
        headers.append({"name": "Delivered-To", "value": "owner@example.invalid"})
    if newsletter:
        headers.append({"name": "List-Unsubscribe", "value": "<mailto:unsubscribe@example.invalid>"})
    payload = {"mimeType": "text/plain", "headers": headers, "body": {"data": data("synthetic body")}}
    if multipart:
        payload = {"mimeType": "multipart/alternative", "headers": headers, "parts": [
            {"mimeType": "text/html", "body": {"data": data("<p>synthetic body</p>")}},
            {"mimeType": "text/plain", "body": {"data": data("synthetic body")}},
        ]}
    return {"id": mid, "internalDate": "1791806400000", "labelIds": ["INBOX"],
            "payload": payload}


def _setup(monkeypatch, tmp_path):
    import pipeline
    path = tmp_path / "connectors.yaml"
    policy = {"connectors": {"gmail": {"enabled": True, "fetch": {
        "handler": "connectors.google_email", "admission": {
            "allowed_sender_domains": ["example.invalid"], "work_label_ids": [],
            "work_recipient_domains": [], "unknown_metadata": "hold",
        }, "account_ref": "owner@example.invalid", "account_scope": "personal",
        "collection": "mailbox", "subjects": ["owner"],
    }}}}
    path.write_text(json.dumps(policy), encoding="utf-8")
    monkeypatch.setattr(pipeline, "_CONNECTORS_YAML", path)
    monkeypatch.setenv("ARTHA_LOCAL_DIR", str(tmp_path))
    cc.CoverageStore().publish_current_run_id("v2-run")
    selection = policy["connectors"]["gmail"]["fetch"]
    gmail.publish_run_plan(selection, "2026-10-10T00:00:00Z", "2026-10-15T00:00:00Z")
    return selection


def _fetch(selection, **kwargs):
    return gmail.fetch(since="2026-10-10T00:00:00Z", until="2026-10-15T00:00:00Z",
                       auth_context={}, **{k: selection[k] for k in
                       ("admission", "account_ref", "account_scope", "collection", "subjects")}, **kwargs)


def test_gmail_default_paginates_beyond_200_and_short_provider_pages(monkeypatch, tmp_path):
    selection = _setup(monkeypatch, tmp_path)
    calls = []

    def request(operation, arguments, **_kwargs):
        if operation == "getProfile":
            return {"emailAddress": "owner@example.invalid"}
        if operation == "messages.list":
            calls.append(arguments)
            if "pageToken" not in arguments:
                return {"messages": [{"id": str(i)} for i in range(15)], "nextPageToken": "second"}
            if arguments["pageToken"] == "second":
                return {"messages": [{"id": str(i)} for i in range(15, 205)], "nextPageToken": "third"}
            assert arguments["pageToken"] == "third"
            return {"messages": [{"id": "205"}]}
        raise AssertionError(operation)

    monkeypatch.setattr(gmail, "_request_with_retry", request)
    monkeypatch.setattr(gmail, "_message_results", lambda refs, **_kwargs: (
        ({"id": ref["id"]}, "") for ref in refs
    ))
    with cc.CoverageCollector(["gmail"]).track("gmail") as observed:
        assert len(list(_fetch(selection))) == 206
    assert len(calls) == 3 and calls[1]["pageToken"] == "second"
    assert observed.scopes[-1].status == "complete"


def test_gmail_page_ceiling_is_only_truncated_when_another_page_exists(monkeypatch, tmp_path):
    selection = _setup(monkeypatch, tmp_path)
    monkeypatch.setattr(gmail, "MAX_PAGES", 2)

    def request(operation, arguments, **_kwargs):
        if operation == "getProfile":
            return {"emailAddress": "owner@example.invalid"}
        if operation == "messages.list":
            if "pageToken" not in arguments:
                return {"messages": [{"id": "one"}], "nextPageToken": "second"}
            return {"messages": [{"id": "two"}]}
        raise AssertionError(operation)

    monkeypatch.setattr(gmail, "_request_with_retry", request)
    monkeypatch.setattr(gmail, "_message_results", lambda refs, **_kwargs: (
        ({"id": ref["id"]}, "") for ref in refs
    ))
    with cc.CoverageCollector(["gmail"]).track("gmail") as observed:
        assert [r["id"] for r in _fetch(selection)] == ["one", "two"]
    assert observed.scopes[-1].status == "complete"


def test_gmail_explicit_record_ceiling_keeps_partial_and_reports_truncation(monkeypatch, tmp_path):
    selection = _setup(monkeypatch, tmp_path)

    def request(operation, arguments, **_kwargs):
        if operation == "getProfile":
            return {"emailAddress": "owner@example.invalid"}
        if operation == "messages.list":
            return {"messages": [{"id": str(i)} for i in range(arguments["maxResults"])],
                    "nextPageToken": "more"}
        raise AssertionError(operation)

    monkeypatch.setattr(gmail, "_request_with_retry", request)
    monkeypatch.setattr(gmail, "_message_results", lambda refs, **_kwargs: (
        ({"id": ref["id"]}, "") for ref in refs
    ))
    with cc.CoverageCollector(["gmail"]).track("gmail") as observed:
        assert len(list(_fetch(selection, max_results=15))) == 15
    assert observed.scopes[-1].status == "truncated"
    assert "remaining pages=True" in observed.scopes[-1].reason


def test_t55_fixed_cap_repeats_first_page_and_reports_same_durable_behind_since(monkeypatch, tmp_path):
    import health_check_writer
    import pipeline
    import yaml

    selection = _setup(monkeypatch, tmp_path)
    calls = []
    old = "2026-10-10T00:00:00Z"
    history = [{"status": "completed", "fetched_through": {"gmail": old}}]
    history_path = tmp_path / "catch_up_runs.yaml"
    monkeypatch.setattr(health_check_writer, "CATCH_UP_RUNS_FILE", history_path)

    def persist():
        history_path.write_text(yaml.safe_dump(history, sort_keys=False), encoding="utf-8")

    persist()

    def request(operation, arguments, **_kwargs):
        if operation == "getProfile":
            return {"emailAddress": "owner@example.invalid"}
        if operation == "messages.list":
            token = arguments.get("pageToken")
            calls.append(token)
            if token is None:
                return {"messages": [{"id": "one"}], "nextPageToken": "second"}
            assert token == "second"
            return {"messages": [{"id": "two"}]}
        raise AssertionError(operation)

    monkeypatch.setattr(gmail, "_request_with_retry", request)
    monkeypatch.setattr(gmail, "_message_results", lambda refs, **_kwargs: (
        ({"id": ref["id"]}, "") for ref in refs
    ))
    monkeypatch.setattr(gmail, "MAX_PAGES", 1)
    monkeypatch.setattr(gmail, "held_senders", lambda: [])

    def collect(_cfg, since, _sources, _exclusions, _output, _verbose, _deadline, *,
                collection_result, fetch_positions, fetch_end, gmail_store_full):
        assert gmail_store_full is False
        assert since == fetch_positions["gmail"] == old
        gmail.publish_run_plan(selection, since, fetch_end)
        with cc.CoverageCollector(["gmail"]).track("gmail") as observed:
            records = list(gmail.fetch(
                since=since, until=fetch_end, auth_context={}, max_results=10,
                **{key: selection[key] for key in
                   ("admission", "account_ref", "account_scope", "collection", "subjects")},
            ))
        assert [record["id"] for record in records] == ["one"]
        scope = observed.scopes[-1]
        assert scope.status == "truncated" and "remaining pages=True" in scope.reason
        collection_result["runs"] = [cc.ConnectorRun(
            "gmail", len(records), 0, [], None, observed.scopes, 0,
            window_start=since, window_end=fetch_end,
        )]

    monkeypatch.setattr(pipeline, "_plain_collect", collect)
    for number, end in enumerate(("2026-10-15T00:00:00Z", "2026-10-16T00:00:00Z",
                                  "2026-10-17T00:00:00Z"), 1):
        run = f"pagination-{number}"
        result = pipeline.collect({"run_id": run, "fetch_end_utc": end,
                                   "run_dir": str(tmp_path / "runs" / run)})
        assert result["blind"] == [f"gmail: capped; behind since {old}"]
        assert cc.fetch_starts(health_check_writer._load_catch_up_runs(history_path), end)["gmail"] == old
        positions = cc.positions_after(history, result["results"], end)
        assert positions["gmail"] == old
        history.append({"id": run, "status": "completed", "fetched_through": positions})
        persist()
    assert calls == [None, None, None]
    assert len(health_check_writer._load_catch_up_runs(history_path)) == 4


def test_pipeline_uses_gmail_default_ceiling_and_honors_explicit_limit():
    import pipeline

    values = []

    class Handler:
        def fetch(self, **kwargs):
            values.append(kwargs["max_results"])
            return iter(())

    for fetch in ({}, {"max_results": 15}):
        result = pipeline._fetch_one("gmail", Handler(), {}, fetch, {"max_attempts": 0},
                                     since="2026-10-10T00:00:00Z")
        assert result[3] is None
    assert values == [1000, 15]


def test_gmail_uses_remaining_budget_below_request_timeout(monkeypatch, tmp_path):
    from lib import bounded_process
    _setup(monkeypatch, tmp_path)
    calls = []
    def run(_command, **kwargs):
        calls.append(kwargs["timeout"])
        return bounded_process.BoundedProcessResult(
            0, b'{"ok":true,"result":{"ids":[]}}', b"", False, False)
    monkeypatch.setattr(bounded_process, "run_bounded", run)
    deadline = time.monotonic() + 3
    assert gmail._invoke_worker("messages.list", {"userId": "me"}, deadline=deadline,
                                context="synthetic", expected_digest=None) == {"ids": []}
    assert calls and 0 < calls[0] <= 3


def test_gmail_yields_completed_batch_before_later_budget_cutoff(monkeypatch, tmp_path):
    selection = _setup(monkeypatch, tmp_path)
    ids = [str(i) for i in range(32)]
    def request(operation, arguments, **_kwargs):
        if operation == "getProfile":
            return {"emailAddress": "owner@example.invalid"}
        if operation == "messages.list":
            return {"messages": [{"id": mid} for mid in ids]}
        raise AssertionError(operation)
    def batches(group, format_, _deadline):
        if format_ == "metadata":
            return [_message(mid) for mid in group]
        if "16" in group:
            return [{"error": "budget_exhausted"} if mid == "16" else _message(mid) for mid in group]
        return [_message(mid) for mid in group]
    monkeypatch.setattr(gmail, "_request_with_retry", request)
    monkeypatch.setattr(gmail, "_batch_requests", batches)
    monkeypatch.setattr(gmail, "_admit_message", lambda _auth, mid, **_k:
                        (False, "sender_domain_not_enrolled") if mid == "15" else (True, ""))
    monkeypatch.setattr(gmail, "_record_metadata_batch", lambda candidates: {})
    with cc.CoverageCollector(["gmail"]).track("gmail") as observed:
        assert [record["id"] for record in _fetch(selection, max_results=32)] == ids[:15]
    assert observed.scopes[-1].status == "truncated"
    assert "budget_exhausted" in observed.scopes[-1].reason
    assert "1 held" in observed.scopes[-1].reason


def test_gmail_later_batch_runtime_error_preserves_records_without_retry_duplicates(monkeypatch, tmp_path):
    import pipeline
    selection = _setup(monkeypatch, tmp_path)
    ids = [str(i) for i in range(32)]
    attempts = []
    def request(operation, arguments, **_kwargs):
        if operation == "getProfile":
            return {"emailAddress": "owner@example.invalid"}
        if operation == "messages.list":
            attempts.append("list")
            return {"messages": [{"id": mid} for mid in ids]}
        raise AssertionError(operation)
    def batches(group, format_, _deadline):
        if format_ == "metadata":
            return [_message(mid) for mid in group]
        if "16" in group:
            raise RuntimeError("synthetic later batch failure")
        return [_message(mid) for mid in group]
    monkeypatch.setattr(gmail, "_request_with_retry", request)
    monkeypatch.setattr(gmail, "_batch_requests", batches)
    monkeypatch.setattr(gmail, "_admit_message", lambda *_a, **_k: (True, ""))
    monkeypatch.setattr(gmail, "_record_metadata_batch", lambda candidates: {})
    collector = cc.CoverageCollector(["gmail"])
    result = pipeline._fetch_one("gmail", gmail, {}, {
        "handler": "connectors.google_email", **selection, "max_results": 32,
    }, {"max_attempts": 1}, since="2026-10-10T00:00:00Z", upper_bound="2026-10-15T00:00:00Z",
        coverage=collector)
    assert result[3] is None
    assert [json.loads(line)["id"] for line in result[1]] == ids[:16]
    assert attempts == ["list"] and collector.runs[0].status() == "degraded"
    assert collector.runs[0].scopes[-1].status == "truncated"


@pytest.mark.parametrize("token", ["", 0, None])
def test_gmail_falsey_present_continuation_is_invalid(monkeypatch, tmp_path, token):
    selection = _setup(monkeypatch, tmp_path)
    def request(operation, arguments, **_kwargs):
        if operation == "getProfile":
            return {"emailAddress": "owner@example.invalid"}
        if operation == "messages.list":
            return {"messages": [{"id": "one"}], "nextPageToken": token}
        raise AssertionError(operation)
    monkeypatch.setattr(gmail, "_request_with_retry", request)
    monkeypatch.setattr(gmail, "_message_results", lambda refs, **_kwargs: (({"id": ref["id"]}, "") for ref in refs))
    with cc.CoverageCollector(["gmail"]).track("gmail") as observed:
        assert [record["id"] for record in _fetch(selection)] == ["one"]
    assert observed.scopes[-1].status == "truncated"
    assert "pagination token is invalid" in observed.scopes[-1].reason
    assert observed.cursor is None


def test_gmail_truncation_rendering_distinguishes_holds_from_budget():
    held = cc.ConnectorRun("gmail", 15, 0, [], None, [
        cc.ScopeResult("mailbox", "truncated", 15, "explicit gap: 2 held;sender_domain_not_enrolled=2"),
    ], 0)
    assert "2 held" in held.describe() and "sender domain not enrolled" in held.describe()
    budget = cc.ConnectorRun("gmail", 15, 0, [], None, [
        cc.ScopeResult("mailbox", "truncated", 15, "budget_exhausted: collection cutoff"),
    ], 0)
    assert "budget_exhausted" in budget.describe()


@pytest.mark.parametrize("mode", ["empty", "held", "admitted", "scope", "label", "deadline"])
def test_real_pipeline_gmail_always_reports_terminal_scope(mode, monkeypatch, tmp_path):
    from gmail_transport import gmail_message, gmail_state, install_gmail_transport
    checkout = tmp_path / "checkout"
    shutil.copytree(Path(__file__).resolve().parents[2] / "scripts", checkout / "scripts",
                    ignore=shutil.ignore_patterns("__pycache__", "*.pyc"))
    (checkout / "tests").mkdir()
    shutil.copy2(Path(__file__).resolve().parents[1] / "gmail_transport.py", checkout / "tests" / "gmail_transport.py")
    (checkout / "config").mkdir()
    (checkout / "state").mkdir()
    (checkout / "tmp").mkdir()
    binding = checkout / "config" / "connectors.yaml"
    policy = {"connectors": {"gmail": {"enabled": True, "fetch": {
        "handler": "connectors.google_email", "admission": {
            "allowed_sender_domains": ["example.invalid"], "work_label_ids": [],
            "work_recipient_domains": [], "unknown_metadata": "hold",
        }, "account_ref": "owner@example.invalid", "account_scope": "personal",
        "collection": "mailbox", "subjects": ["owner"],
    }, "retry": {"max_attempts": 0}}}}
    if mode == "scope":
        policy["connectors"]["gmail"]["fetch"]["mailbox"] = "INBOX"
    if mode == "label":
        policy["connectors"]["gmail"]["fetch"]["label_filter"] = "school"
    binding.write_text(json.dumps(policy), encoding="utf-8")
    state = install_gmail_transport(monkeypatch, tmp_path, binding)
    message = gmail_message("one", body="synthetic body")
    message["internalDate"] = "1791806400000"
    message["payload"]["headers"] = [
        {"name": "Subject", "value": "Synthetic"},
        {"name": "From", "value": "sender@example.invalid" if mode == "admitted" else "sender@other.invalid"},
        {"name": "To", "value": "owner@example.invalid"},
    ]
    gmail_state(state, account="owner@example.invalid", listing=[] if mode == "empty" else ["one"],
                messages={"one": message})
    local = tmp_path / "local"
    output = local / "intake.jsonl"
    code = """
import json, os, sys, time
from pathlib import Path
import pipeline
from lib import local_paths
binding = Path(sys.argv[1])
checkout = Path.cwd()
real = Path(os.environ['REAL_CHECKOUT']).resolve()
assert Path(pipeline.__file__).resolve() == checkout / 'scripts' / 'pipeline.py'
real_writes = []
def audit(event, args):
    if event != 'open' or not isinstance(args[0], (str, bytes, os.PathLike)):
        return
    path = Path(os.fsdecode(args[0])).absolute()
    mode, flags = args[1:]
    writing = (isinstance(mode, str) and any(flag in mode for flag in 'wax+')
               or isinstance(flags, int) and flags & (os.O_WRONLY | os.O_RDWR | os.O_CREAT | os.O_TRUNC | os.O_APPEND))
    if writing and path.is_relative_to(real):
        real_writes.append(str(path))
sys.addaudithook(audit)
pipeline._CONNECTORS_YAML = local_paths.CONNECTORS_REGISTRY = binding
cfg = json.loads(binding.read_text(encoding='utf-8'))
pipeline.load_auth_context = lambda _conn: {}
if sys.argv[3] == 'deadline':
    from connectors import google_email
    google_email._admission_deadline = lambda _deadline: time.monotonic() - 1
result = pipeline.run_pipeline(cfg, since='2026-10-10T00:00:00Z', source_filter=['gmail'],
                               coverage_run_id='real-gmail', output_path=Path(sys.argv[2]),
                               deadline=time.monotonic() + 10 if sys.argv[3] == 'deadline' else None)
print('PIPELINE_RESULT', result)
assert not real_writes, real_writes
raise SystemExit(result)
"""
    site = tmp_path / "worker-site"
    env = {**os.environ, "ARTHA_LOCAL_DIR": str(local),
           "REAL_CHECKOUT": str(Path(__file__).resolve().parents[2]),
           "PYTHONPATH": os.pathsep.join((str(site), str(checkout / "scripts"), str(checkout / "tests")))}
    result = subprocess.run([sys.executable, "-B", "-c", code, str(binding), str(output), mode],
                            cwd=checkout, env=env,
                            capture_output=True, text=True, timeout=75)
    assert result.returncode == (3 if mode in {"held", "scope", "label", "deadline"} else 0), (result.stdout, result.stderr)
    assert (local / "connector_coverage.json").exists(), (result.stdout, result.stderr)
    coverage = json.loads((local / "connector_coverage.json").read_text(encoding="utf-8"))
    row = coverage["connectors"]["gmail"]["last_run"]
    assert row["scopes"], (row, result.stderr)
    assert all("no terminal outcome" not in scope.get("reason", "") for scope in row["scopes"])
    assert row["scopes"][0]["status"] in {"complete", "truncated", "failed", "unavailable"}
    assert row["records"] == (1 if mode == "admitted" else 0)
    if mode == "label":
        assert row["scopes"][0]["scope"] == "label:school"
    if mode == "scope":
        assert "unsupported or conflicting Gmail scope declaration" in result.stderr
        assert "unsupported or conflicting Gmail scope declaration" in row["scopes"][0].get("reason", "")
    if mode == "deadline":
        assert "deadline" in row["scopes"][0].get("reason", "") or "budget" in row["scopes"][0].get("reason", "")


def test_gmail_worker_system_exit_is_named(monkeypatch, tmp_path, capsys):
    import types
    _setup(monkeypatch, tmp_path)
    module = types.ModuleType("lib.gmail_admission")
    module.load_admission_credentials = MagicMock(return_value=("synthetic", "a" * 64, "b" * 64))
    module.build_service = MagicMock(side_effect=SystemExit(0))
    monkeypatch.setitem(sys.modules, "lib.gmail_admission", module)
    envelope = {"operation": "getProfile", "arguments": {"userId": "me"},
                "claim": ["v2-run", 1], "binding_digest": gmail._binding_digest(gmail._current_binding())}
    monkeypatch.setattr(sys, "stdin", io.TextIOWrapper(io.BytesIO(json.dumps(envelope).encode())))
    assert gmail._request_worker_main() == 3
    assert json.loads(capsys.readouterr().out)["reason"] == "gmail_worker_exit"


def test_gmail_configured_scope_is_exact_for_mailbox_and_label():
    base = {"name": "gmail", "fetch": {"collection": "mailbox"}}
    mailbox = cc.connector_inventory(base)["gmail"][0]
    assert mailbox.scope == "mailbox"
    label = cc.connector_inventory({**base, "fetch": {**base["fetch"], "label_filter": "school"}})["gmail"][0]
    assert label.scope == "label:school"
    collector = cc.CoverageCollector({"gmail": [mailbox]})
    collector.add(cc.ConnectorRun("gmail", 0, 0, [], None, [cc.ScopeResult("mailbox", "complete")], 0))
    assert collector.runs[-1].scopes[0].status == "complete"


@pytest.mark.parametrize("fetch", [
    {"collection": "INBOX"},
    {"collection": "archive"},
    {"collection": "mailbox", "mailbox": "INBOX"},
    {"collection": "mailbox", "label": "school"},
    {"collection": "mailbox", "folder_id": "school"},
    {"collection": "mailbox", "scope_hint": "school"},
    {"collection": "INBOX", "label_filter": "school"},
])
def test_gmail_unsupported_scope_declarations_refuse(fetch):
    with pytest.raises(PermissionError, match="unsupported or conflicting Gmail scope declaration"):
        cc.connector_inventory({"name": "gmail", "fetch": fetch})


def test_gmail_label_scope_is_verified_not_silently_dropped(monkeypatch, tmp_path):
    selection = _setup(monkeypatch, tmp_path)
    selection["label_filter"] = "school"
    assert cc.gmail_scope(selection) == "label:school"
    assert cc.gmail_scope({"collection": "INBOX", "label_filter": "INBOX"}) == "label:INBOX"
    with pytest.raises(PermissionError, match="unsupported or conflicting Gmail scope declaration"):
        gmail._scope_name("INBOX")
    label = cc.connector_inventory({"name": "gmail", "fetch": {
        "collection": "mailbox", "label_filter": "school"}})["gmail"][0]
    collector = cc.CoverageCollector({"gmail": [label]})
    collector.add(cc.ConnectorRun("gmail", 0, 0, [], None, [cc.ScopeResult("mailbox", "complete")], 0))
    assert collector.runs[-1].scopes[0].status != "complete"
    collector = cc.CoverageCollector({"gmail": [label]})
    collector.add(cc.ConnectorRun("gmail", 0, 0, [], None, [cc.ScopeResult("label:school", "complete")], 0))
    assert collector.runs[-1].scopes[0].status == "complete"


def test_named_worker_reason_survives_listing_and_message_handlers(monkeypatch):
    error = gmail._GmailWorkerExit()
    assert gmail._listing_failure_category(error) == "gmail_worker_exit"
    assert gmail._message_failure(error, "metadata") == "gmail_worker_exit"
    assert gmail._message_failure(error, "full") == "gmail_worker_exit"


@pytest.mark.parametrize("multipart,delivered,newsletter", [
    (True, False, False), (False, False, False), (True, False, True),
])
def test_realistic_messages_are_admitted_and_categorized(multipart, delivered, newsletter, monkeypatch, tmp_path):
    selection = _setup(monkeypatch, tmp_path)
    message = _message("one", multipart=multipart, delivered=delivered, newsletter=newsletter)
    def request(operation, arguments, **_kwargs):
        if operation == "getProfile":
            return {"emailAddress": "owner@example.invalid"}
        if operation == "messages.list":
            return {"messages": [{"id": "one"}]}
        return message
    monkeypatch.setattr(gmail, "_request_with_retry", request)
    import pii_guard
    monkeypatch.setattr(pii_guard, "scan", lambda _value: (False, []))
    with cc.CoverageCollector(["gmail"]).track("gmail") as observed:
        assert [r["id"] for r in _fetch(selection)] == ["one"]
    assert observed.scopes[-1].status == "complete"


def test_nested_plain_part_wins_over_outer_html():
    def data(text):
        return base64.urlsafe_b64encode(text.encode()).decode()
    payload = {"mimeType": "multipart/mixed", "parts": [
        {"mimeType": "text/html", "body": {"data": data("<p>fallback</p>")}},
        {"mimeType": "multipart/alternative", "parts": [
            {"mimeType": "text/plain", "body": {"data": data("nested plain")}},
        ]},
    ]}
    assert gmail._extract_body(payload) == "nested plain"


@pytest.mark.parametrize("raw,reason", [
    ({"id": "wrong"}, "metadata_identity_changed"),
    ({"id": "one", "payload": []}, "metadata_format_invalid"),
    ({"id": "one", "payload": {"headers": []}, "sizeEstimate": -1}, "metadata_format_invalid"),
])
def test_per_message_metadata_errors_are_named(raw, reason, monkeypatch, tmp_path, capsys):
    selection = _setup(monkeypatch, tmp_path)
    def request(operation, arguments, **_kwargs):
        if operation == "getProfile":
            return {"emailAddress": "owner@example.invalid"}
        if operation == "messages.list":
            return {"messages": [{"id": "one"}]}
        return raw
    monkeypatch.setattr(gmail, "_request_with_retry", request)
    with cc.CoverageCollector(["gmail"]).track("gmail") as observed:
        assert list(_fetch(selection)) == []
    assert reason in observed.scopes[-1].reason
    assert reason in capsys.readouterr().err


def test_hard_timeout_refuses_before_start(monkeypatch):
    from lib import bounded_process
    spy = MagicMock(side_effect=AssertionError("worker started"))
    monkeypatch.setattr(bounded_process, "run_bounded", spy)
    with pytest.raises(TimeoutError, match="deadline exhausted"):
        gmail._invoke_worker("messages.get", {"userId": "me", "id": "one", "format": "metadata"},
                             deadline=time.monotonic() - 0.01,
                             context="synthetic", expected_digest="a" * 64)
    spy.assert_not_called()


def test_lightweight_transport_shapes_and_errors(monkeypatch):
    from lib import gmail_admission as auth
    service = auth.build_service("gmail", "v1", credentials="synthetic")
    calls = []
    def open_(opener, request, **kwargs):
        calls.append((request.full_url, request.get_header("Authorization"), kwargs["timeout"]))
        if "bad" in request.full_url:
            raise urllib.error.HTTPError(request.full_url, 403, "synthetic", {}, io.BytesIO())
        if "large" in request.full_url:
            return io.BytesIO(b"x" * (32 * 1024 * 1024 + 1))
        return io.BytesIO(b'{"ok":true}')
    monkeypatch.setattr(urllib.request.OpenerDirector, "open", open_)
    assert service.users().getProfile(userId="me").execute() == {"ok": True}
    assert service.users().messages().list(userId="me", q="selected", includeSpamTrash=False).execute() == {"ok": True}
    assert service.users().history().list(userId="me", startHistoryId="1", historyTypes=["messageAdded"]).execute() == {"ok": True}
    assert service.users().messages().get(userId="me", id="one", format="metadata",
                                          metadataHeaders=["To", "Cc"]).execute() == {"ok": True}
    assert "includeSpamTrash=false" in calls[1][0]
    assert "historyTypes=messageAdded" in calls[2][0]
    assert "metadataHeaders=To&metadataHeaders=Cc" in calls[3][0]
    assert all(token == "Bearer synthetic" and timeout == 15 for _, token, timeout in calls)
    with pytest.raises(auth._ProviderError) as error:
        service.users().messages().get(userId="me", id="bad").execute()
    assert error.value.resp.status == 403
    with pytest.raises(ValueError, match="too large"):
        service.users().messages().get(userId="me", id="large").execute()
    with pytest.raises(PermissionError, match="credential_unavailable"):
        auth.build_service("calendar", "v3", credentials="synthetic")


def test_batch_recorder_reasons_and_invalid_worker_shapes(monkeypatch, tmp_path, capsys):
    _setup(monkeypatch, tmp_path)
    assert gmail._record_metadata_batch({}) == {}
    monkeypatch.setattr(gmail, "metadata_admission_claim", lambda: None)
    assert gmail._record_metadata_batch({"one": {}}) == {"one": "metadata_admission_claim_invalid"}
    monkeypatch.undo()
    _setup(monkeypatch, tmp_path)
    gmail._remember_listing(["one"])
    assert gmail._record_metadata_batch({"one": {"id": "wrong"}}) == {
        "one": "metadata_admission_internal_date_invalid"}
    assert gmail._record_metadata_batch({"one": {"id": "one", "internal_date": "1791806400000",
                                                "from": "sender@other.invalid"}}) == {
        "one": "metadata_admission_policy_hold"}
    assert gmail._worker_authority("messages.batch", {"userId": "me", "ids": ["one"], "format": "metadata"})
    with pytest.raises(PermissionError, match="message selection"):
        gmail._worker_authority("messages.batch", {"userId": "me", "ids": [], "format": "metadata"})
    with pytest.raises(PermissionError, match="not listed"):
        gmail._worker_authority("messages.batch", {"userId": "me", "ids": ["other"], "format": "metadata"})


def test_worker_batch_budget_and_per_item_errors(monkeypatch, tmp_path, capsys):
    import types
    _setup(monkeypatch, tmp_path)
    gmail._remember_listing(["one", "two"])
    module = types.ModuleType("lib.gmail_admission")
    module.load_admission_credentials = MagicMock(return_value=("synthetic", "a" * 64, "b" * 64))
    service = MagicMock()
    service.users().messages().get().execute.side_effect = [{"id": "one"}, RuntimeError("synthetic")]
    module.build_service = MagicMock(return_value=service)
    monkeypatch.setitem(sys.modules, "lib.gmail_admission", module)
    envelope = {"operation": "messages.batch", "arguments": {"userId": "me", "ids": ["one", "two"],
                "format": "metadata"}, "expected_digest": "a" * 64, "deadline": time.monotonic() + 30,
                "claim": ["v2-run", 1], "binding_digest": gmail._binding_digest(gmail._current_binding())}
    monkeypatch.setattr(sys, "stdin", io.TextIOWrapper(io.BytesIO(json.dumps(envelope).encode())))
    assert gmail._request_worker_main() == 0
    assert json.loads(capsys.readouterr().out)["result"] == [{"id": "one"}, {"error": "provider_request_failed"}]
    envelope["deadline"] = time.monotonic() - 1
    monkeypatch.setattr(sys, "stdin", io.TextIOWrapper(io.BytesIO(json.dumps(envelope).encode())))
    assert gmail._request_worker_main() == 0
    assert json.loads(capsys.readouterr().out)["result"] == [{"error": "budget_exhausted"}] * 2


def test_batch_parent_categories_and_recorder(monkeypatch, tmp_path):
    selection = _setup(monkeypatch, tmp_path)
    gmail._remember_listing(["one", "two", "three", "four"])
    gmail._remember_account("owner@example.invalid")
    monkeypatch.setattr(gmail, "account_identity", lambda *_a, **_k: "owner@example.invalid")
    def batch(ids, format_, _deadline):
        if format_ == "metadata":
            return [_message("one"), {"error": 404}, {"error": "provider_request_failed"}, _message("four")]
        return [{"error": 404}, _message("four")]
    monkeypatch.setattr(gmail, "_batch_requests", batch)
    kwargs = {k: selection[k] for k in ("admission", "account_ref", "account_scope", "collection", "subjects")}
    kwargs.update(auth_context={}, query="", authorization_check=None, source_tag="", deadline=time.monotonic() + 30,
                  since="2026-10-10T00:00:00Z", until="2026-10-15T00:00:00Z")
    outcomes = list(gmail._batch_message_results([{"id": mid} for mid in ("one", "two", "three", "four")], **kwargs))
    assert [reason for _, reason in outcomes] == ["full_http_404", "metadata_http_404",
                                                   "metadata_request_failed", ""]
    assert list(gmail._batch_message_results([{}], **kwargs)) == [(None, "listing_identity_invalid")]
    monkeypatch.setattr(gmail, "_batch_requests", lambda _ids, _format, _deadline: [])
    assert gmail._batch_requests([], "metadata", time.monotonic() + 30) == []


@pytest.mark.parametrize("payload", [
    [], {"mimeType": 1}, {"mimeType": "text/plain", "body": []},
    {"mimeType": "text/plain", "body": {"data": 1}},
    {"mimeType": "multipart/mixed", "parts": [1]},
    {"mimeType": "multipart/mixed", "parts": [{"mimeType": "multipart/alternative", "parts": [1]}]},
])
def test_mime_failures_are_named(payload):
    with pytest.raises(ValueError, match="Gmail"):
        gmail._extract_body(payload)


def test_html_nested_and_invalid_headers():
    def data(text):
        return base64.urlsafe_b64encode(text.encode()).decode()
    assert gmail._extract_body({"mimeType": "multipart/mixed", "parts": [
        {"mimeType": "multipart/alternative", "parts": [
            {"mimeType": "text/html", "body": {"data": data("<p>nested</p>")}},
        ]},
    ]}) == "nested"
    with pytest.raises(ValueError, match="headers"):
        gmail._parse_message({"id": "one", "payload": {"headers": [1]}})
    with pytest.raises(ValueError, match="full response"):
        gmail._parse_message([])


@pytest.mark.parametrize("text,reason", [
    ("Gmail payload identity or timestamp changed", "payload_timestamp_changed"),
    ("Gmail internalDate is missing or invalid", "internal_date_invalid"),
    ("Gmail internalDate is outside the authorized window", "internal_date_outside_window"),
    ("Gmail bounds must be timezone-aware", "window_invalid"),
])
def test_named_payload_reasons(text, reason):
    assert gmail._message_failure(ValueError(text), "payload") == reason


def test_fetch_message_edge_failures(monkeypatch):
    kwargs = {"auth_context": {}, "admission": None, "account_ref": "", "account_scope": "",
              "collection": "", "query": "", "subjects": (), "authorization_check": None,
              "source_tag": "", "deadline": time.monotonic() + 30}
    assert gmail._fetch_message({}, **kwargs) == (None, "listing_identity_invalid")
    with pytest.raises(TimeoutError):
        gmail._fetch_message({"id": "one"}, **{**kwargs, "deadline": time.monotonic() - 1})
    assert gmail._fetch_message({"id": "one"}, **kwargs, admitted_input=True, full=[]) == (None, "payload_format_invalid")
    assert gmail._fetch_message({"id": "one"}, **kwargs, admitted_input=True, full={"error": 404}) == (None, "")
    assert gmail._fetch_message({"id": "one"}, **kwargs, admitted_input=True, full={"error": "provider_request_failed"}) == (
        None, "full_request_failed")
    with pytest.raises(TimeoutError):
        gmail._fetch_message({"id": "one"}, **kwargs, admitted_input=True, full={"error": "budget_exhausted"})
    monkeypatch.setattr(gmail, "_admit_message", MagicMock(side_effect=TimeoutError()))
    with pytest.raises(TimeoutError):
        gmail._fetch_message({"id": "one"}, **kwargs)
    monkeypatch.setattr(gmail, "_admit_message", MagicMock(side_effect=RuntimeError()))
    assert gmail._fetch_message({"id": "one"}, **kwargs) == (None, "metadata_request_failed")
    monkeypatch.setattr(gmail, "_admit_message", MagicMock(return_value=(True, "")))
    monkeypatch.setattr(gmail, "_request_with_retry", MagicMock(side_effect=RuntimeError()))
    assert gmail._fetch_message({"id": "one"}, **kwargs) == (None, "full_request_failed")
    assert list(gmail._message_results([], **kwargs)) == []
    monkeypatch.setattr(gmail, "_fetch_message", MagicMock(side_effect=TimeoutError()))
    with pytest.raises(TimeoutError):
        list(gmail._message_results([{"id": "one"}], **kwargs))


def test_plan_and_batch_recorder_failures(monkeypatch, tmp_path):
    _setup(monkeypatch, tmp_path)
    gmail._remember_listing(["one"])
    detail = {}
    assert not gmail._update_plan(admissions={"other": {}}, reason_out=detail)
    assert detail["reason"] == "metadata_admission_record_invalid"
    monkeypatch.setattr(gmail, "_current_binding", MagicMock(side_effect=PermissionError()))
    assert not gmail._update_plan(admitted="one", reason_out=detail)
    assert detail["reason"] == "metadata_admission_plan_unavailable"
    assert gmail._record_metadata_batch({"one": {}}) == {"one": "metadata_admission_policy_unavailable"}
    monkeypatch.undo()
    _setup(monkeypatch, tmp_path)
    gmail._remember_listing(["one"])
    metadata = {"one": {"id": "one", "internal_date": "1791806400000", "from": "sender@example.invalid",
                        "to": "owner@example.invalid", "labels": ["INBOX"]}}
    monkeypatch.setattr(gmail, "_update_plan", MagicMock(return_value=False))
    assert gmail._record_metadata_batch(metadata) == {"one": "metadata_admission_unavailable"}
    monkeypatch.setattr(gmail, "_request_with_retry", MagicMock(return_value=[]))
    with pytest.raises(ValueError, match="batch response"):
        gmail._batch_requests(["one"], "metadata", time.monotonic() + 30)
    assert gmail._batch_requests([], "metadata", time.monotonic() + 30) == []


def test_plan_retry_persistence_and_claim_failures(monkeypatch, tmp_path):
    from catchup_core.session_lock import SessionBusy
    import lib.state_writer
    _setup(monkeypatch, tmp_path)
    gmail._remember_listing(["one"])
    detail = {}
    record = {"run_id": "v2-run", "attempt": 1, "internal_date": "1791806400000"}
    original = gmail._decode_plan
    calls = 0
    def decode(*args):
        nonlocal calls
        calls += 1
        plan = original(*args)
        if calls == 2:
            plan["listed_ids"] = []
        return plan
    monkeypatch.setattr(gmail, "_decode_plan", decode)
    assert not gmail._update_plan(admitted="one", admission_record=record, reason_out=detail)
    assert detail["reason"] == "metadata_admission_record_invalid"
    monkeypatch.setattr(gmail, "_decode_plan", original)
    monkeypatch.setattr(lib.state_writer, "write_atomic", MagicMock(return_value=type("Result", (), {"success": False})()))
    assert not gmail._update_plan(admitted="one", admission_record=record, reason_out=detail)
    assert detail["reason"] == "metadata_admission_persistence_failed"
    monkeypatch.undo()
    _setup(monkeypatch, tmp_path)
    gmail._remember_listing(["one"])
    from contextlib import contextmanager
    import catchup_core.session_lock as locks
    @contextmanager
    def busy(*_args, **_kwargs):
        raise SessionBusy("synthetic")
        yield
    monkeypatch.setattr(locks, "publication_fence", busy)
    monkeypatch.setattr(gmail, "time", SimpleNamespace(monotonic=MagicMock(side_effect=[0.0, 3.0])))
    with pytest.raises(SessionBusy):
        with gmail._plan_fence(tmp_path):
            pass


def test_credential_invalid_shapes_and_digest(monkeypatch):
    from lib import gmail_admission as auth
    store = MagicMock()
    monkeypatch.setattr(auth, "CredentialStore", lambda: store)
    for payload in (None, {"token": ""}, {"token": "synthetic", "token_uri": "other"}):
        store.read_snapshot.return_value = (payload, "b" * 64, b"synthetic")
        with pytest.raises(PermissionError, match="credential_unavailable"):
            auth.load_admission_credentials("gmail-oauth-token")
    with pytest.raises(PermissionError, match="credential_unavailable"):
        auth.load_admission_credentials("other")
    store.read_snapshot.return_value = ({"token": "synthetic", "expiry": "2999-01-01T00:00:00Z"}, "b" * 64, b"exact")
    assert auth.load_admission_credentials("gmail-oauth-token")[1] == __import__("hashlib").sha256(b"exact").hexdigest()


def test_full_payload_branches(monkeypatch):
    kwargs = {"auth_context": {}, "admission": None, "account_ref": "", "account_scope": "",
              "collection": "", "query": "", "subjects": (), "authorization_check": None,
              "source_tag": "", "deadline": time.monotonic() + 30, "since": "2026-10-10T00:00:00Z"}
    message = _message("one")
    assert gmail._fetch_message({"id": "one"}, **kwargs, admitted_input=True,
                                metadata_input={"internal_date": "1"}, full=message)[1] == "payload_timestamp_changed"
    assert gmail._fetch_message({"id": "one"}, **kwargs, admitted_input=True,
                                metadata_input={"internal_date": "1791806400000"},
                                full={**message, "labelIds": ["TRASH"]}) == (None, "")
    assert gmail._fetch_message({"id": "one"}, **{**kwargs, "since": "2026-10-13T00:00:00Z"},
                                admitted_input=True, metadata_input={"internal_date": "1791806400000"},
                                full=message)[1] == "internal_date_outside_window"
    assert gmail._extract_body({"mimeType": "multipart/mixed", "parts": [
        {"mimeType": "multipart/alternative", "parts": [{"mimeType": "application/octet-stream"}]},
    ]}) == ""
    with pytest.raises(ValueError, match="multipart"):
        gmail._extract_body({"mimeType": "multipart/mixed", "parts": [
            {"mimeType": "multipart/alternative", "parts": [{"mimeType": "multipart/alternative", "parts": [1]}]},
        ]})


def test_cached_profile_is_bound_to_claim_account_binding_and_revision(monkeypatch, tmp_path):
    from lib import bounded_process
    _setup(monkeypatch, tmp_path)
    monkeypatch.setattr(gmail, "_credential_revision", lambda: "b" * 64)
    gmail._begin_listing()
    calls = []
    def run(_command, **kwargs):
        envelope = json.loads(kwargs["input"])
        calls.append(envelope)
        result = {"emailAddress": "owner@example.invalid"}
        return bounded_process.BoundedProcessResult(
            0, json.dumps({"ok": True, "result": result, "credential_digest": "a" * 64,
                           "credential_revision": "b" * 64}).encode(), b"", False, False)
    monkeypatch.setattr(bounded_process, "run_bounded", run)
    assert gmail.account_identity({}) == "owner@example.invalid"
    assert gmail.account_identity({}) == "owner@example.invalid"
    assert len(calls) == 1
    import pipeline
    path = pipeline._CONNECTORS_YAML
    data = json.loads(path.read_text())
    data["connectors"]["gmail"]["fetch"]["query"] = "changed"
    path.write_text(json.dumps(data))
    assert gmail.account_identity({}) == "owner@example.invalid"
    assert len(calls) == 2
    data["connectors"]["gmail"]["fetch"]["account_ref"] = "other@example.invalid"
    path.write_text(json.dumps(data))
    with pytest.raises(PermissionError, match="account"):
        gmail.account_identity({})
    assert len(calls) == 3


def test_cached_profile_refuses_same_digest_new_revision(monkeypatch, tmp_path):
    from lib import bounded_process
    _setup(monkeypatch, tmp_path)
    monkeypatch.setattr(gmail, "_credential_revision", lambda: "b" * 64)
    gmail._begin_listing()
    calls = []
    def run(_command, **kwargs):
        envelope = json.loads(kwargs["input"])
        calls.append(envelope)
        if envelope["operation"] == "getProfile":
            result = {"emailAddress": "owner@example.invalid"}
            return bounded_process.BoundedProcessResult(
                0, json.dumps({"ok": True, "result": result, "credential_digest": "a" * 64,
                               "credential_revision": "b" * 64}).encode(), b"", False, False)
        assert envelope["expected_revision"] == "b" * 64
        return bounded_process.BoundedProcessResult(
            3, b'{"ok":false,"error":{"status":403},"reason":"credential_revision_changed"}', b"", False, False)
    monkeypatch.setattr(bounded_process, "run_bounded", run)
    assert gmail.account_identity({}) == "owner@example.invalid"
    with pytest.raises(PermissionError, match="credential_revision_changed"):
        gmail._execute_request("messages.get", {"userId": "me", "id": "one", "format": "metadata"},
                               deadline=time.monotonic() + 30, context="synthetic")
    assert calls[-1]["expected_digest"] == "a" * 64


def test_bounded_worker_receives_absolute_collection_deadline(monkeypatch):
    from lib import bounded_process
    monkeypatch.setattr(gmail, "_run_key", lambda: None)
    deadline = time.monotonic() + 30
    seen = {}
    def run(_command, **kwargs):
        seen.update(kwargs)
        return bounded_process.BoundedProcessResult(0, b'{"ok":true,"result":{}}', b"", False, False)
    monkeypatch.setattr(bounded_process, "run_bounded", run)
    gmail._invoke_worker("messages.get", {"userId": "me", "id": "one", "format": "metadata"},
                         deadline=deadline, context="synthetic", expected_digest="a" * 64)
    assert seen["deadline"] == deadline


def test_batch_revalidates_membership_under_exclusive_snapshot(monkeypatch, tmp_path):
    _setup(monkeypatch, tmp_path)
    gmail._remember_listing(["one"])
    original = gmail._decode_plan
    calls = 0
    def decode(*args):
        nonlocal calls
        calls += 1
        plan = original(*args)
        if calls == 2:
            plan["listed_ids"] = []
        return plan
    monkeypatch.setattr(gmail, "_decode_plan", decode)
    detail = {}
    assert not gmail._update_plan(admissions={"one": {
        "run_id": "v2-run", "attempt": 1, "internal_date": "1791806400000",
    }}, reason_out=detail)
    assert detail["reason"] == "metadata_admission_record_invalid"


def test_fake_workers_peak_exactly_four(monkeypatch, tmp_path):
    from lib import bounded_process
    selection = _setup(monkeypatch, tmp_path)
    monkeypatch.setattr(gmail, "_credential_revision", lambda: "b" * 64)
    state = {"active": 0, "peak": 0}
    lock = threading.Lock()
    barrier = threading.Barrier(4)
    def run(_command, **kwargs):
        envelope = json.loads(kwargs["input"])
        operation = envelope["operation"]
        if operation == "getProfile":
            result = {"emailAddress": "owner@example.invalid"}
            return bounded_process.BoundedProcessResult(
                0, json.dumps({"ok": True, "result": result, "credential_digest": "a" * 64,
                               "credential_revision": "b" * 64}).encode(), b"", False, False)
        if operation == "messages.list":
            result = {"messages": [{"id": str(i)} for i in range(64)]}
        else:
            assert operation == "messages.batch"
            with lock:
                state["active"] += 1
                state["peak"] = max(state["peak"], state["active"])
            try:
                barrier.wait(timeout=5)
                result = [_message(mid) for mid in envelope["arguments"]["ids"]]
            finally:
                with lock:
                    state["active"] -= 1
        return bounded_process.BoundedProcessResult(
            0, json.dumps({"ok": True, "result": result}).encode(), b"", False, False)
    monkeypatch.setattr(bounded_process, "run_bounded", run)
    assert len(list(_fetch(selection, max_results=64))) == 64
    assert state["peak"] == 4


def test_supplied_cutoff_drops_buffered_late_results(monkeypatch, tmp_path):
    selection = _setup(monkeypatch, tmp_path)
    def request(operation, arguments, **_kwargs):
        if operation == "getProfile":
            return {"emailAddress": "owner@example.invalid"}
        if operation == "messages.list":
            return {"messages": [{"id": "one"}, {"id": "two"}]}
        raise AssertionError(operation)
    monkeypatch.setattr(gmail, "_request_with_retry", request)
    deadline = time.monotonic() + 0.15
    clock = [deadline - 0.1]
    monkeypatch.setattr(gmail, "time", SimpleNamespace(monotonic=lambda: clock[0], sleep=time.sleep))
    def late(ref, **_kwargs):
        clock[0] = deadline + 1
        return {"id": ref["id"]}, ""
    monkeypatch.setattr(gmail, "_fetch_message", late)
    with cc.CoverageCollector(["gmail"]).track("gmail") as observed:
        assert list(_fetch(selection, deadline=deadline)) == []
    assert observed.scopes[-1].status == "truncated"
    assert "late_result_dropped" in observed.scopes[-1].reason


def test_same_credential_bytes_new_revision_refuses_before_provider(monkeypatch, tmp_path):
    from gmail_transport import gmail_state, install_gmail_transport, GmailCredentialBackend
    from lib.credentials import CredentialStore
    import pipeline
    _setup(monkeypatch, tmp_path)
    state = install_gmail_transport(monkeypatch, tmp_path, pipeline._CONNECTORS_YAML)
    gmail_state(state, account="owner@example.invalid", listing=["one"], messages={"one": _message("one")})
    assert gmail.account_identity({}) == "owner@example.invalid"
    store = CredentialStore(backend=GmailCredentialBackend(tmp_path / "credentials.json"), local=tmp_path / "local")
    payload, revision = store.read_versioned("google.gmail-oauth-token")
    store.write("google.gmail-oauth-token", payload)
    assert store.read_versioned("google.gmail-oauth-token")[1] != revision
    with pytest.raises(PermissionError, match="credential_revision_changed"):
        gmail.list_message_ids({}, query="", since="2026-10-10T00:00:00Z", max_results=1)
    observed = json.loads(state.read_text())
    assert observed["profile_count"] == 1
    assert observed["calls"] == []


def test_new_run_claim_never_reuses_previous_profile(monkeypatch, tmp_path):
    from lib import bounded_process
    _setup(monkeypatch, tmp_path)
    monkeypatch.setattr(gmail, "_credential_revision", lambda: "b" * 64)
    key = ("synthetic", ("run-one", 1))
    monkeypatch.setattr(gmail, "_run_key", lambda: key)
    calls = []
    def run(_command, **kwargs):
        calls.append(json.loads(kwargs["input"]))
        return bounded_process.BoundedProcessResult(
            0, json.dumps({"ok": True, "result": {"emailAddress": "owner@example.invalid"},
                           "credential_digest": "a" * 64, "credential_revision": "b" * 64}).encode(),
            b"", False, False)
    monkeypatch.setattr(bounded_process, "run_bounded", run)
    assert gmail.account_identity({}) == "owner@example.invalid"
    key = ("synthetic", ("run-two", 1))
    assert gmail.account_identity({}) == "owner@example.invalid"
    assert len(calls) == 2


def test_profile_proof_refuses_missing_selection_revision_and_identity(monkeypatch, tmp_path):
    from lib import bounded_process
    _setup(monkeypatch, tmp_path)
    original = gmail._current_binding
    monkeypatch.setattr(gmail, "_current_binding", lambda: {"account_ref": ""})
    with pytest.raises(PermissionError, match="account selection"):
        gmail._proof_selection(("synthetic", ("run", 1)))
    monkeypatch.setattr(gmail, "_current_binding", original)
    def response(payload):
        return bounded_process.BoundedProcessResult(0, json.dumps(payload).encode(), b"", False, False)
    for payload, reason in [
        ({"ok": True, "result": {}, "credential_digest": "a" * 64}, "credential_revision_unavailable"),
        ({"ok": True, "result": {}, "credential_digest": "a" * 64,
          "credential_revision": "b" * 64}, "credential account unavailable"),
    ]:
        monkeypatch.setattr(bounded_process, "run_bounded", lambda *_a, **_k: response(payload))
        with pytest.raises(PermissionError, match=reason):
            gmail._invoke_worker("getProfile", {"userId": "me"}, deadline=time.monotonic() + 30,
                                 context="gmail.admission.identity", expected_digest=None)


def test_late_buffered_batch_and_history_results_are_dropped(monkeypatch, tmp_path):
    selection = _setup(monkeypatch, tmp_path)
    gmail._remember_account("owner@example.invalid")
    gmail._remember_listing(["one", "two", "three", "four"])
    monkeypatch.setattr(gmail, "account_identity", lambda *_a, **_k: "owner@example.invalid")
    kwargs = {k: selection[k] for k in ("admission", "account_ref", "account_scope", "collection", "subjects")}
    kwargs.update(auth_context={}, query="", authorization_check=None, source_tag="", deadline=time.monotonic() + 30)
    monkeypatch.setattr(gmail, "_batch_requests", lambda ids, format_, deadline: [_message(mid) for mid in ids])
    original = gmail._fetch_message
    real = time.monotonic
    expired = False
    monkeypatch.setattr(gmail, "time", SimpleNamespace(monotonic=lambda: kwargs["deadline"] + 1 if expired else real()))
    def late(*args, **kw):
        nonlocal expired
        result = original(*args, **kw)
        expired = True
        return result
    monkeypatch.setattr(gmail, "_fetch_message", late)
    with pytest.raises(TimeoutError, match="late_result_dropped"):
        list(gmail._batch_message_results([{"id": mid} for mid in ("one", "two", "three", "four")], **kwargs))
    monkeypatch.undo()
    selection = _setup(monkeypatch, tmp_path)
    monkeypatch.setattr(gmail, "_request_with_retry", lambda operation, arguments, **kw: {
        "historyId": "2", "history": [{"messagesAdded": [{"message": {"id": "one"}}]}],
    })
    monkeypatch.setattr(gmail, "_message_results", lambda *_a, **_k: iter([({"id": "one"}, "")]))
    with cc.CoverageCollector(["gmail"]).track("gmail") as observed:
        assert list(gmail._fetch_history(gmail._cursor_text("1"), 1, "", time.monotonic() - 1,
                                         auth_context={}, **{k: selection[k] for k in (
                                             "admission", "account_ref", "account_scope", "collection", "subjects")},
                                         authorization_check=None)) == []
    assert "late_result_dropped" in observed.scopes[-1].reason


def test_legacy_gmail_failure_shapes(monkeypatch):
    gmail._set_request_timeout(object(), 1)
    assert gmail._decode_b64("x") == ""
    assert gmail._decode_b64("!!!!") == ""
    with pytest.raises(ValueError, match="not supported"):
        gmail._provider_request(MagicMock(), "other", {})
    with pytest.raises(ValueError, match="message ID"):
        gmail.raw_message({}, "bad id")
    with pytest.raises(ValueError, match="cursor"):
        gmail._load_cursor("{}")
    assert gmail._listing_failure_category(ValueError()) == "malformed_page"
    assert gmail._listing_failure_category(RuntimeError()) == "provider_request_failed"
    assert gmail._listing_failure_category(PermissionError("Gmail listing window changed")) == "bound_mismatch"
    assert gmail._listing_failure_category(PermissionError()) == "auth"
    assert gmail._listing_failure_category(gmail._GmailProviderError(401)) == "auth"
    assert gmail._listing_failure_category(gmail._GmailProviderError(500)) == "http_status_500"
    monkeypatch.setattr(gmail, "_request_with_retry", lambda *_a, **_k: {"id": "one", "raw": None})
    with pytest.raises(ValueError, match="missing"):
        gmail.raw_message({}, "one")
    monkeypatch.setattr(gmail, "_request_with_retry", lambda *_a, **_k: {"id": "one", "raw": "x" * (4 * ((gmail._ADMISSION_MAX_RAW_BYTES + 2) // 3) + 1)})
    with pytest.raises(ValueError, match="outside"):
        gmail.raw_message({}, "one")
    with pytest.raises(TimeoutError):
        gmail.account_identity({}, deadline=time.monotonic() - 1)


@pytest.mark.parametrize("change", ["claim", "binding"])
def test_profile_inflight_selection_change_discards_proof(change, monkeypatch, tmp_path):
    from lib import bounded_process
    import pipeline
    selection = _setup(monkeypatch, tmp_path)
    gmail._begin_listing()
    before = gmail._binding_digest(selection)
    seen = []
    def run(_command, **kwargs):
        envelope = json.loads(kwargs["input"])
        seen.append(envelope)
        if change == "claim":
            monkeypatch.setattr(gmail, "_run_key", lambda: (str(tmp_path), ("changed-run", 2)))
        else:
            path = pipeline._CONNECTORS_YAML
            data = json.loads(path.read_text())
            data["connectors"]["gmail"]["fetch"]["query"] = "changed"
            path.write_text(json.dumps(data))
        return bounded_process.BoundedProcessResult(
            0, json.dumps({"ok": True, "result": {"emailAddress": "owner@example.invalid"},
                           "credential_digest": "a" * 64, "credential_revision": "b" * 64}).encode(),
            b"", False, False)
    monkeypatch.setattr(bounded_process, "run_bounded", run)
    with pytest.raises(PermissionError, match="claim changed|binding changed"):
        gmail.account_identity({})
    assert seen[0]["claim"] == ["v2-run", 1]
    assert seen[0]["binding_digest"] == before
    assert gmail._RUN_AUTH is None


def test_followup_worker_receives_and_verifies_selection(monkeypatch, tmp_path):
    from lib import bounded_process
    selection = _setup(monkeypatch, tmp_path)
    gmail._begin_listing()
    calls = []
    def run(_command, **kwargs):
        envelope = json.loads(kwargs["input"])
        calls.append(envelope)
        if envelope["operation"] == "getProfile":
            result = {"emailAddress": "owner@example.invalid"}
            return bounded_process.BoundedProcessResult(
                0, json.dumps({"ok": True, "result": result, "credential_digest": "a" * 64,
                               "credential_revision": "b" * 64}).encode(), b"", False, False)
        return bounded_process.BoundedProcessResult(0, b'{"ok":true,"result":{}}', b"", False, False)
    monkeypatch.setattr(bounded_process, "run_bounded", run)
    monkeypatch.setattr(gmail, "_credential_revision", lambda: "b" * 64)
    assert gmail.account_identity({}) == "owner@example.invalid"
    assert gmail._execute_request("messages.list", {"userId": "me", "q": "synthetic"},
                                  deadline=time.monotonic() + 30, context="synthetic") == {}
    assert calls[-1]["claim"] == ["v2-run", 1]
    assert calls[-1]["binding_digest"] == gmail._binding_digest(selection)
    with pytest.raises(PermissionError, match="claim changed"):
        gmail._verify_worker_selection({"claim": ["other", 1], "binding_digest": calls[-1]["binding_digest"]})
    with pytest.raises(PermissionError, match="binding changed"):
        gmail._verify_worker_selection({"claim": ["v2-run", 1], "binding_digest": "a" * 64})


@pytest.mark.parametrize("change", ["claim", "binding"])
def test_worker_rejects_stale_selection_before_service(change, monkeypatch, tmp_path, capsys):
    import types
    _setup(monkeypatch, tmp_path)
    module = types.ModuleType("lib.gmail_admission")
    module.load_admission_credentials = MagicMock()
    module.build_service = MagicMock()
    monkeypatch.setitem(sys.modules, "lib.gmail_admission", module)
    envelope = {"operation": "getProfile", "arguments": {"userId": "me"},
                "claim": ["v2-run", 1], "binding_digest": gmail._binding_digest(gmail._current_binding())}
    if change == "claim":
        envelope["claim"] = ["old", 1]
    else:
        envelope["binding_digest"] = "a" * 64
    monkeypatch.setattr(sys, "stdin", io.TextIOWrapper(io.BytesIO(json.dumps(envelope).encode())))
    assert gmail._request_worker_main() == 3
    module.load_admission_credentials.assert_not_called()
    module.build_service.assert_not_called()
    assert json.loads(capsys.readouterr().out)["ok"] is False


def test_selection_unavailable_and_postflight_binding_failure(monkeypatch, tmp_path):
    from lib import bounded_process
    _setup(monkeypatch, tmp_path)
    with pytest.raises(PermissionError, match="selection unavailable"):
        gmail._verify_worker_selection({"claim": ["v2-run", 1]})
    monkeypatch.setattr(gmail, "_dispatch_selection", MagicMock(side_effect=PermissionError("synthetic")))
    with pytest.raises(PermissionError, match="synthetic"):
        gmail._verify_worker_selection({"claim": ["v2-run", 1], "binding_digest": "a" * 64})
    with pytest.raises(PermissionError, match="synthetic"):
        gmail._verify_worker_selection({})
    monkeypatch.undo()
    _setup(monkeypatch, tmp_path)
    calls = 0
    def dispatch():
        nonlocal calls
        calls += 1
        if calls == 2:
            raise PermissionError("synthetic")
        return (("v2-run", 1), "a" * 64)
    monkeypatch.setattr(gmail, "_dispatch_selection", dispatch)
    monkeypatch.setattr(bounded_process, "run_bounded", lambda *_a, **_k: bounded_process.BoundedProcessResult(
        0, json.dumps({"ok": True, "result": {"emailAddress": "owner@example.invalid"},
                       "credential_digest": "a" * 64, "credential_revision": "b" * 64}).encode(),
        b"", False, False))
    with pytest.raises(PermissionError, match="binding changed"):
        gmail._invoke_worker("getProfile", {"userId": "me"}, deadline=time.monotonic() + 30,
                             context="gmail.admission.identity", expected_digest=None)
    assert gmail._RUN_AUTH is None
    monkeypatch.setattr(bounded_process, "run_bounded", lambda *_a, **_k: bounded_process.BoundedProcessResult(
        3, b'{"ok":false,"error":{"status":403},"reason":"claim_changed"}', b"", False, False))
    with pytest.raises(PermissionError, match="claim changed"):
        gmail._invoke_worker("messages.get", {"userId": "me", "id": "one", "format": "metadata"},
                             deadline=time.monotonic() + 30, context="synthetic", expected_digest="a" * 64)


def test_short_budget_keeps_individual_request_contract(monkeypatch, tmp_path):
    selection = _setup(monkeypatch, tmp_path)
    calls = []
    def request(operation, arguments, **kwargs):
        calls.append(operation)
        if operation == "getProfile":
            return {"emailAddress": "owner@example.invalid"}
        if operation == "messages.list":
            return {"messages": [{"id": str(i)} for i in range(8)]}
        assert operation == "messages.get"
        return _message(arguments["id"])
    monkeypatch.setattr(gmail, "_request_with_retry", request)
    assert len(list(_fetch(selection, max_results=8, deadline=time.monotonic() + 2))) == 8
    assert "messages.batch" not in calls


def test_stale_global_account_cannot_skip_deadline(monkeypatch):
    __import__("catchup_core.admitted_ingest")
    monkeypatch.setattr(gmail, "_VERIFIED_ACCOUNT", "other@example.invalid")
    monkeypatch.setattr(gmail, "metadata_admission_claim", lambda: ("run", 1))
    monkeypatch.setattr(gmail, "account_identity", lambda *_a, **_k: "owner@example.test")
    def slow(*_a, **_k):
        time.sleep(0.3)
        return {"id": "m1"}
    monkeypatch.setattr(gmail, "message_metadata", slow)
    with pytest.raises(TimeoutError):
        gmail._admit_message({}, "m1", admission={}, account_ref="owner@example.test",
                             account_scope="scope", collection="mailbox", query="", subjects=("subject",),
                             authorization_check=None, deadline=time.monotonic() + 0.2)


def test_claimed_run_revoked_binding_refuses_at_worker(monkeypatch, tmp_path, capsys):
    import pipeline
    import types
    selection = _setup(monkeypatch, tmp_path)
    gmail._begin_listing()
    envelope = {"operation": "getProfile", "arguments": {"userId": "me"},
                "claim": ["v2-run", 1], "binding_digest": gmail._binding_digest(selection)}
    pipeline._CONNECTORS_YAML.unlink()
    module = types.ModuleType("lib.gmail_admission")
    module.load_admission_credentials = MagicMock()
    module.build_service = MagicMock()
    monkeypatch.setitem(sys.modules, "lib.gmail_admission", module)
    monkeypatch.setattr(sys, "stdin", io.TextIOWrapper(io.BytesIO(json.dumps(envelope).encode())))
    assert gmail._request_worker_main() == 3
    assert json.loads(capsys.readouterr().out)["reason"] == "binding_unavailable"
    module.load_admission_credentials.assert_not_called()
    module.build_service.assert_not_called()
    with pytest.raises(PermissionError, match="Gmail binding unavailable"):
        gmail._proof_selection(gmail._run_key())
    with pytest.raises(PermissionError, match="Gmail binding unavailable"):
        gmail._dispatch_selection()


def test_failed_first_identity_retries_and_blocks_provider_reads(monkeypatch, tmp_path):
    from gmail_transport import gmail_state, install_gmail_transport
    import pipeline
    selection = _setup(monkeypatch, tmp_path)
    state = install_gmail_transport(monkeypatch, tmp_path, pipeline._CONNECTORS_YAML)
    gmail_state(state, account="owner@example.invalid", listing=["one"], messages={"one": _message("one")},
                identity_error={"error": 500})
    with cc.CoverageCollector(["gmail"]).track("gmail"):
        with pytest.raises(PermissionError, match="identity unavailable"):
            list(_fetch(selection))
    observed_state = json.loads(state.read_text())
    assert observed_state["profile_count"] >= 2
    assert not [call for call in observed_state["calls"] if call[0] in {"messages.list", "messages.get"}]
    assert gmail._RUN_AUTH is None


def test_metadata_recorder_and_payload_failures_have_named_reasons(monkeypatch, tmp_path, capsys):
    selection = _setup(monkeypatch, tmp_path)
    message = _message("one")
    def request(operation, arguments, **_kwargs):
        if operation == "getProfile":
            return {"emailAddress": "owner@example.invalid"}
        if operation == "messages.list":
            return {"messages": [{"id": "one"}]}
        if arguments.get("format") == "metadata":
            return message
        return {**message, "payload": []}
    monkeypatch.setattr(gmail, "_request_with_retry", request)
    with cc.CoverageCollector(["gmail"]).track("gmail") as observed:
        assert list(_fetch(selection)) == []
    assert "payload_format_invalid" in observed.scopes[-1].reason
    assert "payload_format_invalid" in capsys.readouterr().err


def test_recorder_failure_is_not_a_policy_hold(monkeypatch, tmp_path, capsys):
    selection = _setup(monkeypatch, tmp_path)
    message = _message("one")
    def request(operation, arguments, **_kwargs):
        if operation == "getProfile":
            return {"emailAddress": "owner@example.invalid"}
        if operation == "messages.list":
            return {"messages": [{"id": "one"}]}
        return message
    monkeypatch.setattr(gmail, "_request_with_retry", request)
    monkeypatch.setattr(gmail, "record_metadata_admission", lambda *_a, **_k: False)
    with cc.CoverageCollector(["gmail"]).track("gmail") as observed:
        assert list(_fetch(selection)) == []
    assert "metadata_admission_unavailable" in observed.scopes[-1].reason
    assert "HOLD" not in capsys.readouterr().err


def test_held_rejected_and_failed_are_separate(monkeypatch, tmp_path, capsys):
    selection = _setup(monkeypatch, tmp_path)
    messages = {mid: _message(mid) for mid in ("held", "rejected", "failed")}
    messages["held"]["payload"]["headers"][0]["value"] = "sender@other.invalid"
    def request(operation, arguments, **_kwargs):
        if operation == "getProfile":
            return {"emailAddress": "owner@example.invalid"}
        if operation == "messages.list":
            return {"messages": [{"id": mid} for mid in messages]}
        if arguments.get("format") == "full" and arguments["id"] == "failed":
            raise RuntimeError("synthetic provider failure")
        return messages[arguments["id"]]
    monkeypatch.setattr(gmail, "_request_with_retry", request)
    import pii_guard
    monkeypatch.setattr(pii_guard, "scan", lambda _value: (True, []) if "rejected" in _value else (False, []))
    with cc.CoverageCollector(["gmail"]).track("gmail") as observed:
        assert list(_fetch(selection)) == []
    reason = observed.scopes[-1].reason
    assert "1 held" in reason and "sender_domain_not_enrolled" in reason
    assert "1 rejected" in reason and "destination_scan_rejected" in reason
    assert "1 failed" in reason and "full_request_failed" in reason
    error = capsys.readouterr().err
    assert "full_request_failed" in error and "destination_scan_rejected" in error


def test_parallel_workers_and_one_profile(monkeypatch, tmp_path, record_property):
    from gmail_transport import gmail_state, install_gmail_transport
    import pipeline
    selection = _setup(monkeypatch, tmp_path)
    state = install_gmail_transport(monkeypatch, tmp_path, pipeline._CONNECTORS_YAML)
    monkeypatch.setenv("ARTHA_TEST_GMAIL_TIMING", "1")
    messages = {str(i): _message(str(i)) for i in range(64)}
    gmail_state(state, account="owner@example.invalid", listing=list(messages), messages=messages)
    data = json.loads(state.read_text())
    data["delay"] = 0.2
    state.write_text(json.dumps(data))
    original = gmail._invoke_worker
    errors = []
    durations = []
    def invoke(operation, arguments, **kwargs):
        start = time.monotonic()
        try:
            return original(operation, arguments, **kwargs)
        except Exception as exc:
            errors.append((operation, arguments.get("id") or arguments.get("ids", [])[:1],
                           type(exc).__name__, str(exc),
                           getattr(exc.__cause__, "stderr", b"").decode()[-300:]))
            raise
        finally:
            durations.append((operation, arguments.get("format"), arguments.get("ids", [])[:1],
                              round(time.monotonic() - start, 2)))
    monkeypatch.setattr(gmail, "_invoke_worker", invoke)
    started = time.monotonic()
    records = list(_fetch(selection, max_results=64))
    elapsed = time.monotonic() - started
    record_property("synthetic_seconds", round(elapsed, 2))
    print(f"GMAIL_V2_SYNTHETIC_SECONDS={elapsed:.2f}", file=sys.stderr, flush=True)
    observed = json.loads(state.read_text())
    assert len(records) == 64, (round(elapsed, 2), observed["profile_count"], len(observed["calls"]),
                                 errors[:3], durations, {fmt: sum(1 for op, arg in observed["calls"]
                                 if op == "messages.get" and arg.get("format") == fmt) for fmt in ("metadata", "full")})
    assert elapsed < 45, elapsed
    assert observed["profile_count"] == 1
    assert len([call for call in observed["calls"] if call[0] == "messages.get"]) == 128


def test_expired_token_refuses_without_writes(monkeypatch, tmp_path):
    from lib import gmail_admission
    from gmail_transport import GmailCredentialBackend
    from lib.credentials import CredentialStore
    path = tmp_path / "credentials.json"
    backend = GmailCredentialBackend(path)
    store = CredentialStore(backend=backend, local=tmp_path / "local")
    monkeypatch.setattr(gmail_admission, "CredentialStore", lambda: store)
    store.write("google.gmail-oauth-token", {"token": "synthetic", "expiry": "2000-01-01T00:00:00Z"})
    before = path.read_bytes()
    backend.set_password = MagicMock(side_effect=AssertionError("keyring write"))
    monkeypatch.setattr(store, "write", MagicMock(side_effect=AssertionError("token file write")))
    monkeypatch.setattr(gmail_admission, "build_service", MagicMock(side_effect=AssertionError("service")))
    with pytest.raises(PermissionError, match="credential_expired"):
        gmail_admission.load_admission_credentials("gmail-oauth-token")
    assert path.read_bytes() == before
    backend.set_password.assert_not_called()
    store.write.assert_not_called()


def test_worker_swap_refuses_before_provider_call(monkeypatch, tmp_path):
    from gmail_transport import gmail_state, install_gmail_transport
    import pipeline
    _setup(monkeypatch, tmp_path)
    state = install_gmail_transport(monkeypatch, tmp_path, pipeline._CONNECTORS_YAML)
    gmail_state(state, account="owner@example.invalid", listing=["one"], messages={"one": _message("one")})
    assert gmail.account_identity({}) == "owner@example.invalid"
    from gmail_transport import GmailCredentialBackend
    from lib.credentials import CredentialStore
    path = tmp_path / "credentials.json"
    store = CredentialStore(backend=GmailCredentialBackend(path), local=tmp_path / "local")
    store.write("google.gmail-oauth-token", {"token": "different", "expiry": "2999-01-01T00:00:00Z"})
    with pytest.raises(PermissionError, match="credential_changed"):
        gmail.list_message_ids({}, query="", since="2026-10-10T00:00:00Z", max_results=1)
    observed = json.loads(state.read_text())
    assert observed["profile_count"] == 1
    assert observed["calls"] == []


def test_history_credential_mismatch_refuses(monkeypatch, tmp_path):
    from gmail_transport import gmail_state, install_gmail_transport
    import pipeline
    selection = _setup(monkeypatch, tmp_path)
    state = install_gmail_transport(monkeypatch, tmp_path, pipeline._CONNECTORS_YAML)
    gmail_state(state, account="owner@example.invalid", history=[{"historyId": "2", "history": []}])
    assert gmail.account_identity({}) == "owner@example.invalid"
    from gmail_transport import GmailCredentialBackend
    from lib.credentials import CredentialStore
    store = CredentialStore(backend=GmailCredentialBackend(tmp_path / "credentials.json"), local=tmp_path / "local")
    store.write("google.gmail-oauth-token", {"token": "different", "expiry": "2999-01-01T00:00:00Z"})
    with cc.CoverageCollector(["gmail"]).track("gmail") as observed:
        assert list(gmail.fetch(since="2026-10-10T00:00:00Z", auth_context={}, sync_changes=True,
                                sync_cursor=gmail._cursor_text("1"), **{
                                    k: selection[k] for k in
                                    ("admission", "account_ref", "account_scope", "collection", "subjects")})) == []
    assert "credential_changed" in observed.scopes[-1].reason
    assert json.loads(state.read_text())["calls"] == []


@pytest.mark.parametrize("field,value", [
    ("nextPageToken", ""), ("nextPageToken", 0), ("nextPageToken", None),
    ("historyId", ""), ("historyId", 0), ("historyId", None),
])
def test_history_falsey_present_continuation_degrades_without_repeat(monkeypatch, tmp_path, field, value):
    _setup(monkeypatch, tmp_path)
    calls = []
    def request(operation, arguments, **_kwargs):
        calls.append(arguments)
        assert operation == "history.list"
        return {"history": [], field: value}
    monkeypatch.setattr(gmail, "_request_with_retry", request)
    with cc.CoverageCollector(["gmail"]).track("gmail") as observed:
        assert list(gmail._fetch_history(gmail._cursor_text("1"), 10, "", time.monotonic() + 30,
                                         auth_context={}, admission=None, account_ref="", account_scope="",
                                         collection="mailbox", subjects=(), authorization_check=None)) == []
    assert len(calls) == 1 and observed.cursor is None
    assert observed.scopes[-1].status in {"failed", "truncated"}


def test_private_details_are_masked_and_the_mail_is_kept():
    record = {"id": "a1", "subject": "Card 4111 111111111111", "from": "Bank <a@example.invalid>",
              "to": "owner@example.invalid", "body": "SSN 123-45-6789, amount $84.10 due January 5",
              "snippet": "SSN 123-45-6789", "labels": ["INBOX"], "date_iso": "2026-12-20T00:00:00+00:00"}
    kept = gmail._project_record(record, "gmail")
    text = json.dumps(kept)
    assert "4111" not in text and "123-45-6789" not in text
    assert "amount $84.10 due January 5" in kept["body"] and kept["from"] == record["from"]
    with pytest.raises(ValueError, match="rejected"):  # not a masked field: still refused as a whole
        gmail._project_record({**record, "labels": ["123-45-6789"]}, "gmail")


@pytest.mark.parametrize("blocking_scripts", [[], ["Devanagari"]])
def test_mail_script_policy_keeps_only_masked_details_when_allowed(tmp_path, monkeypatch, blocking_scripts):
    import foundation
    import pii_guard

    name = "Alex Example"
    identifier = "123-45-6789"
    script_text = "\u0928\u092e\u0938\u094d\u0924\u0947"
    (tmp_path / "user_profile.yaml").write_text(json.dumps({
        "pii_guard": {"blocking_scripts": blocking_scripts, "known_names": [name]},
    }), encoding="utf-8")
    monkeypatch.setitem(foundation._config, "CONFIG_DIR", tmp_path)
    monkeypatch.setattr(pii_guard, "_CONFIGURED_NAME_RULES", None)
    monkeypatch.setattr(pii_guard, "_BLOCKED_SCRIPTS", ())
    record = {"id": "synthetic", "body": f"{script_text} {name}. SSN: {identifier}."}

    if blocking_scripts:
        with pytest.raises(ValueError, match=r"^Gmail destination scan rejected$"):
            gmail._project_record(record, "gmail")
    else:
        assert gmail._project_record(record, "gmail") == {
            "id": "synthetic",
            "body": f"{script_text} [PII-FILTERED-NAME]. SSN: [PII-FILTERED-SSN].",
            "source": "gmail",
        }


def test_held_senders_are_domains_and_counts_only():
    gmail._HELD_SENDERS.clear()
    for sender in ("Shop <x@shop.invalid>", "y@shop.invalid"):
        gmail._note_held({"from": sender, "subject": "private subject"}, "sender_domain_not_enrolled")
    gmail._note_held({"from": "z@club.invalid"}, "recipient_not_owner_account")
    gmail._note_held({"from": "w@example.invalid"}, "work_label")
    assert gmail.held_senders() == [{"domain": "shop.invalid", "why": "sender not approved", "count": 2},
                                    {"domain": "club.invalid", "why": "not addressed to you", "count": 1}]
    gmail._HELD_SENDERS.clear()
    gmail._note_held({"from": "x@123-45-6789.example"}, "sender_domain_not_enrolled")
    assert gmail.held_senders()[0]["domain"] == "unknown"
    gmail._HELD_SENDERS.clear()
