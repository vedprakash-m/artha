from __future__ import annotations

import base64
import io
import json
import os
import sys
import time
from datetime import datetime, timezone
from unittest.mock import MagicMock

import pytest
from gmail_transport import gmail_message, gmail_state, install_gmail_transport

from connectors import google_email
from lib import connector_coverage as cc


def _worker(envelope, monkeypatch, capsys):
    try:
        claim, binding = google_email._dispatch_selection()
    except PermissionError:
        claim, binding = None, None
    if claim is not None and binding is not None:
        envelope = {**envelope, "claim": list(claim), "binding_digest": binding}
    monkeypatch.setattr(sys, "stdin", io.TextIOWrapper(io.BytesIO(json.dumps(envelope).encode())))
    result = google_email._request_worker_main()
    response = json.loads(capsys.readouterr().out)
    response.pop("credential_digest", None); response.pop("credential_revision", None)
    return result, response


def _auth_module():
    import types
    module = types.ModuleType("google_auth")
    module.load_admission_credentials = MagicMock(return_value=(MagicMock(), "a" * 64, "b" * 64))
    return module


@pytest.mark.parametrize("operation,arguments", [
    ("getProfile", {"userId": "me"}),
    ("messages.list", {"userId": "me", "q": "synthetic"}),
    ("messages.get", {"userId": "me", "id": "synthetic", "format": "raw"}),
])
def test_well_formed_standalone_gmail_refuses_before_service(operation, arguments, monkeypatch, capsys, tmp_path):
    import pipeline
    monkeypatch.setenv("ARTHA_LOCAL_DIR", str(tmp_path))
    factory = MagicMock(side_effect=AssertionError("service construction is forbidden"))
    module = _auth_module()
    module.build_service = factory
    monkeypatch.setitem(sys.modules, "lib.gmail_admission", module)
    monkeypatch.setattr(pipeline, "_CONNECTORS_YAML", tmp_path / "connectors.yaml")
    code, response = _worker({"operation": operation, "arguments": arguments}, monkeypatch, capsys)
    assert code == 3
    assert response == {"ok": False, "error": {"status": 403}}
    factory.assert_not_called()


def _worker_policy(tmp_path, monkeypatch):
    import pipeline
    path = tmp_path / "connectors.yaml"
    monkeypatch.setattr(pipeline, "_CONNECTORS_YAML", path)
    monkeypatch.setenv("ARTHA_LOCAL_DIR", str(tmp_path))
    policy = {"connectors": {"gmail": {
        "enabled": True, "fetch": {
            "handler": "connectors.google_email", "admission": {
                "allowed_sender_domains": ["example.invalid"], "work_label_ids": [],
                "work_recipient_domains": [], "unknown_metadata": "hold",
            },
            "account_ref": "owner@example.invalid", "account_scope": "personal",
            "collection": "mailbox", "subjects": ["owner"],
        },
    }}}
    path.write_text(json.dumps(policy), encoding="utf-8")
    return path, policy


def test_well_formed_worker_uses_current_scoped_policy_before_service(monkeypatch, capsys, tmp_path):
    path, policy = _worker_policy(tmp_path, monkeypatch)
    factory = MagicMock()
    factory.return_value.users().getProfile().execute.return_value = {"emailAddress": "owner@example.invalid"}
    module = _auth_module()
    module.build_service = factory
    monkeypatch.setitem(sys.modules, "lib.gmail_admission", module)
    code, response = _worker({"operation": "getProfile", "arguments": {"userId": "me"}}, monkeypatch, capsys)
    assert code == 0
    assert response == {"ok": True, "result": {"emailAddress": "owner@example.invalid"}}
    factory.assert_called_once(); assert factory.call_args.args == ("gmail", "v1")
    policy["connectors"]["gmail"]["fetch"]["handler"] = "connectors.other"
    path.write_text(json.dumps(policy), encoding="utf-8")
    factory.reset_mock()
    code, response = _worker({"operation": "getProfile", "arguments": {"userId": "me"}}, monkeypatch, capsys)
    assert code == 3
    assert response == {"ok": False, "error": {"status": 403}}
    factory.assert_not_called()


def test_worker_provider_failure_injection_preserves_error_envelope(monkeypatch, capsys, tmp_path):
    _worker_policy(tmp_path, monkeypatch)
    factory = MagicMock(side_effect=RuntimeError("synthetic service failure"))
    module = _auth_module()
    module.build_service = factory
    monkeypatch.setitem(sys.modules, "lib.gmail_admission", module)
    code, response = _worker({"operation": "getProfile", "arguments": {"userId": "me"}}, monkeypatch, capsys)
    assert code == 0
    assert response == {"ok": False, "error": {"status": None}}
    factory.assert_called_once(); assert factory.call_args.args == ("gmail", "v1")


@pytest.mark.parametrize("operation,arguments", [
    ("getProfile", {"userId": "me"}),
    ("messages.list", {"userId": "me", "q": "after:1791590400 before:1792022401"}),
    ("messages.get", {"userId": "me", "id": "listed", "format": "metadata"}),
    ("messages.get", {"userId": "me", "id": "listed", "format": "full"}),
    ("messages.get", {"userId": "me", "id": "listed", "format": "raw"}),
    ("history.list", {"userId": "me", "startHistoryId": "1"}),
])
def test_worker_refuses_swapped_credentials_before_listing_or_message(
        operation, arguments, monkeypatch, capsys, tmp_path):
    _path, policy = _worker_policy(tmp_path, monkeypatch)
    _frozen_plan(tmp_path, monkeypatch, policy, admitted=["listed"], records=True)
    owner = MagicMock()
    owner.users.return_value.getProfile.return_value.execute.return_value = {"emailAddress": "owner@example.invalid"}
    swapped = MagicMock()
    swapped.users.return_value.getProfile.return_value.execute.return_value = {"emailAddress": "other@example.invalid"}
    factory = MagicMock(side_effect=[owner, swapped])
    module = _auth_module()
    module.build_service = factory
    monkeypatch.setitem(sys.modules, "lib.gmail_admission", module)
    code, response = _worker({"operation": "getProfile", "arguments": {"userId": "me"}},
                             monkeypatch, capsys)
    assert (code, response) == (0, {"ok": True, "result": {"emailAddress": "owner@example.invalid"}})
    assert google_email.record_metadata_admission("listed", _s6_metadata())
    code, response = _worker({"operation": operation, "arguments": arguments}, monkeypatch, capsys)
    assert (code, response) == (3, {"ok": False, "error": {"status": 403}})
    swapped.users.return_value.getProfile.assert_called_once_with(userId="me")
    swapped.users.return_value.messages.assert_not_called()
    swapped.users.return_value.history.assert_not_called()


def test_worker_casefolds_loaded_account_and_reuses_profile(monkeypatch, capsys, tmp_path):
    _path, policy = _worker_policy(tmp_path, monkeypatch)
    _frozen_plan(tmp_path, monkeypatch, policy)
    service = MagicMock()
    service.users.return_value.getProfile.return_value.execute.return_value = {"emailAddress": "OWNER@EXAMPLE.INVALID"}
    service.users.return_value.messages.return_value.list.return_value.execute.return_value = {"messages": []}
    factory = MagicMock(return_value=service)
    module = _auth_module()
    module.build_service = factory
    monkeypatch.setitem(sys.modules, "lib.gmail_admission", module)
    code, response = _worker({"operation": "getProfile", "arguments": {"userId": "me"}},
                             monkeypatch, capsys)
    assert (code, response) == (0, {"ok": True, "result": {"emailAddress": "OWNER@EXAMPLE.INVALID"}})
    service.users.return_value.getProfile.assert_called_once_with(userId="me")
    service.users.return_value.getProfile.return_value.execute.assert_called_once_with()
    code, response = _worker({"operation": "messages.list", "arguments": {
        "userId": "me", "q": "after:1791590400 before:1792022401",
    }}, monkeypatch, capsys)
    assert (code, response) == (0, {"ok": True, "result": {"messages": []}})
    assert service.users.return_value.getProfile.call_count == 2
    service.users.return_value.messages.return_value.list.assert_called_once()


@pytest.mark.parametrize("profile", [{}, {"emailAddress": "invalid"}, None])
def test_worker_refuses_unverifiable_loaded_account(profile, monkeypatch, capsys, tmp_path):
    _path, policy = _worker_policy(tmp_path, monkeypatch)
    _frozen_plan(tmp_path, monkeypatch, policy)
    service = MagicMock()
    service.users.return_value.getProfile.return_value.execute.return_value = profile
    factory = MagicMock(return_value=service)
    module = _auth_module()
    module.build_service = factory
    monkeypatch.setitem(sys.modules, "lib.gmail_admission", module)
    code, response = _worker({"operation": "messages.list", "arguments": {
        "userId": "me", "q": "after:1791590400 before:1792022401",
    }}, monkeypatch, capsys)
    assert (code, response) == (3, {"ok": False, "error": {"status": 403}})
    service.users.return_value.messages.assert_not_called()


def test_worker_profile_failure_refuses_before_listing(monkeypatch, capsys, tmp_path):
    _path, policy = _worker_policy(tmp_path, monkeypatch)
    _frozen_plan(tmp_path, monkeypatch, policy)
    service = MagicMock()
    service.users.return_value.getProfile.return_value.execute.side_effect = RuntimeError("synthetic profile failure")
    factory = MagicMock(return_value=service)
    module = _auth_module()
    module.build_service = factory
    monkeypatch.setitem(sys.modules, "lib.gmail_admission", module)
    code, response = _worker({"operation": "messages.list", "arguments": {
        "userId": "me", "q": "after:1791590400 before:1792022401",
    }}, monkeypatch, capsys)
    assert (code, response) == (3, {"ok": False, "error": {"status": 403}})
    service.users.return_value.messages.assert_not_called()


@pytest.mark.parametrize("format_", ["full", "raw"])
def test_worker_refuses_unlisted_message_before_service(format_, monkeypatch, capsys, tmp_path):
    _worker_policy(tmp_path, monkeypatch)
    factory = MagicMock()
    module = _auth_module()
    module.build_service = factory
    monkeypatch.setitem(sys.modules, "lib.gmail_admission", module)
    code, response = _worker({"operation": "messages.get", "arguments": {
        "userId": "me", "id": "not-listed", "format": format_,
    }}, monkeypatch, capsys)
    assert code == 3
    assert response == {"ok": False, "error": {"status": 403}}
    factory.assert_not_called()


def test_worker_refuses_broadened_query_containing_configured_query(monkeypatch, capsys, tmp_path):
    path, policy = _worker_policy(tmp_path, monkeypatch)
    policy["connectors"]["gmail"]["fetch"]["query"] = "selected"
    path.write_text(json.dumps(policy), encoding="utf-8")
    factory = MagicMock()
    module = _auth_module()
    module.build_service = factory
    monkeypatch.setitem(sys.modules, "lib.gmail_admission", module)
    code, response = _worker({"operation": "messages.list", "arguments": {
        "userId": "me", "q": "after:1791590400 (selected) OR broadened",
    }}, monkeypatch, capsys)
    assert code == 3
    assert response == {"ok": False, "error": {"status": 403}}
    factory.assert_not_called()


def _frozen_plan(tmp_path, monkeypatch, policy, *, admitted=(), records=False):
    monkeypatch.setenv("ARTHA_LOCAL_DIR", str(tmp_path))
    store = cc.CoverageStore()
    store.publish_current_run_id("synthetic-run")
    fetch = policy["connectors"]["gmail"]["fetch"]
    google_email.publish_run_plan(fetch, "2026-10-10T00:00:00Z", "2026-10-15T00:00:00Z")
    google_email._remember_listing(["listed"])
    if records:
        for message_id in admitted:
            assert google_email.record_metadata_admission(message_id, _s6_metadata(message_id))
    return google_email._plan_path(store, "synthetic-run", 1)


def test_launcher_key_cannot_grant_message_authority(monkeypatch, capsys, tmp_path):
    _path, policy = _worker_policy(tmp_path, monkeypatch)
    _frozen_plan(tmp_path, monkeypatch, policy)
    google_email._begin_listing()
    google_email._remember_account("owner@example.invalid")
    google_email._remember_listing(["listed"])
    arguments = {"userId": "me", "id": "listed", "format": "full"}
    authority = {"account": "owner@example.invalid", "message_id": "listed", "signature": "0" * 64}
    monkeypatch.setenv("ARTHA_GMAIL_WORKER_KEY", "0" * 64)
    factory = MagicMock()
    factory.return_value.users().messages().get().execute.return_value = {"id": "listed"}
    module = _auth_module()
    module.build_service = factory
    monkeypatch.setitem(sys.modules, "lib.gmail_admission", module)
    code, response = _worker({"operation": "messages.get", "arguments": arguments,
                              "authority": authority}, monkeypatch, capsys)
    assert code == 3
    assert response == {"ok": False, "error": {"status": 403}}
    factory.assert_not_called()


def test_listed_but_failed_metadata_admission_refuses_before_service(monkeypatch, capsys, tmp_path):
    _path, policy = _worker_policy(tmp_path, monkeypatch)
    _frozen_plan(tmp_path, monkeypatch, policy)
    google_email._begin_listing()
    google_email._remember_account("owner@example.invalid")
    google_email._remember_listing(["listed"])
    arguments = {"userId": "me", "id": "listed", "format": "raw"}
    authority = {"account": "owner@example.invalid", "message_id": "listed", "signature": "0" * 64}
    monkeypatch.setenv("ARTHA_GMAIL_WORKER_KEY", "0" * 64)
    factory = MagicMock()
    factory.return_value.users().messages().get().execute.return_value = {"id": "listed"}
    module = _auth_module()
    module.build_service = factory
    monkeypatch.setitem(sys.modules, "lib.gmail_admission", module)
    code, response = _worker({"operation": "messages.get", "arguments": arguments,
                              "authority": authority}, monkeypatch, capsys)
    assert code == 3
    assert response == {"ok": False, "error": {"status": 403}}
    factory.assert_not_called()


def test_worker_uses_frozen_window_when_policy_omits_bounds(monkeypatch, capsys, tmp_path):
    _path, policy = _worker_policy(tmp_path, monkeypatch)
    _frozen_plan(tmp_path, monkeypatch, policy)
    factory = MagicMock()
    factory.return_value.users.return_value.getProfile.return_value.execute.return_value = {
        "emailAddress": "owner@example.invalid",
    }
    factory.return_value.users().messages().list().execute.return_value = {"messages": []}
    module = _auth_module()
    module.build_service = factory
    monkeypatch.setitem(sys.modules, "lib.gmail_admission", module)
    code, response = _worker({"operation": "messages.list", "arguments": {
        "userId": "me", "q": "after:1791504000 before:1792108800",
    }}, monkeypatch, capsys)
    assert code == 3
    assert response == {"ok": False, "error": {"status": 403}}
    factory.assert_not_called()
    code, response = _worker({"operation": "messages.list", "arguments": {
        "userId": "me", "q": "after:1791590400 before:1792022401",
    }}, monkeypatch, capsys)
    assert code == 0
    assert response == {"ok": True, "result": {"messages": []}}
    factory.assert_called_once(); assert factory.call_args.args == ("gmail", "v1")


def test_frozen_plan_publication_and_metadata_recording(monkeypatch, tmp_path):
    _path, policy = _worker_policy(tmp_path, monkeypatch)
    monkeypatch.setenv("ARTHA_LOCAL_DIR", str(tmp_path))
    store = cc.CoverageStore()
    store.publish_current_run_id("synthetic-run")
    fetch = policy["connectors"]["gmail"]["fetch"]
    google_email.publish_run_plan(fetch, "2026-10-10T00:00:00Z", "2026-10-15T00:00:00Z")
    google_email._begin_listing()
    google_email._remember_account("owner@example.invalid")
    google_email._remember_listing(["listed"])
    assert google_email.record_metadata_admission(
        "listed", _s6_metadata(), run_id="synthetic-run", attempt=1)
    plan = google_email._read_plan(fetch)
    assert plan["listed_ids"] == ["listed"]
    assert plan["admitted_ids"] == ["listed"]
    assert not google_email.record_metadata_admission("unlisted", _s6_metadata("unlisted"))
    assert not google_email._update_plan(admitted="unlisted")
    google_email._remember_account("other@example.invalid")
    assert "listed" not in google_email._LISTED_MESSAGES


def test_frozen_plan_refuses_missing_run_and_invalid_windows(monkeypatch, tmp_path):
    _path, policy = _worker_policy(tmp_path, monkeypatch)
    monkeypatch.setenv("ARTHA_LOCAL_DIR", str(tmp_path))
    fetch = policy["connectors"]["gmail"]["fetch"]
    with pytest.raises(PermissionError, match="run identity"):
        google_email.publish_run_plan(fetch, "2026-10-10T00:00:00Z", "2026-10-15T00:00:00Z")
    with pytest.raises(PermissionError, match="window unavailable"):
        google_email._window("invalid", "2026-10-15T00:00:00Z")
    with pytest.raises(PermissionError, match="window unavailable"):
        google_email._window("2026-10-10T00:00:00", "2026-10-15T00:00:00Z")


def test_frozen_plan_refuses_malformed_and_oversized_records(monkeypatch, tmp_path):
    _path, policy = _worker_policy(tmp_path, monkeypatch)
    path = _frozen_plan(tmp_path, monkeypatch, policy)
    fetch = policy["connectors"]["gmail"]["fetch"]
    path.write_bytes(b"x" * (256 * 1024 + 1))
    with pytest.raises(PermissionError, match="too large"):
        google_email._read_plan(fetch)
    path.write_bytes(b"{")
    with pytest.raises(PermissionError, match="invalid"):
        google_email._read_plan(fetch)


def test_worker_refuses_metadata_not_listed_and_history_requires_plan(monkeypatch, tmp_path):
    _path, policy = _worker_policy(tmp_path, monkeypatch)
    _frozen_plan(tmp_path, monkeypatch, policy)
    with pytest.raises(PermissionError, match="not listed"):
        google_email._worker_authority("messages.get", {
            "userId": "me", "id": "other", "format": "metadata",
        })
    google_email._worker_authority("history.list", {"userId": "me", "startHistoryId": "1"})


def test_list_message_ids_uses_frozen_upper_bound(monkeypatch, tmp_path):
    _path, policy = _worker_policy(tmp_path, monkeypatch)
    _frozen_plan(tmp_path, monkeypatch, policy)
    calls = []
    def request(operation, arguments, **_kwargs):
        calls.append((operation, arguments))
        return {"messages": []} if operation == "messages.list" else {"historyId": "1"}
    monkeypatch.setattr(google_email, "_request_with_retry", request)
    google_email.list_message_ids({}, query="", since="2026-10-10T00:00:00Z", max_results=1)
    assert [arguments["q"] for operation, arguments in calls if operation == "messages.list"] == [
        "after:1791590400 before:1792022401"]


def test_pipeline_bounded_listing_builds_and_verifies_same_frozen_query(monkeypatch, tmp_path):
    path, policy = _worker_policy(tmp_path, monkeypatch)
    policy["connectors"]["gmail"]["fetch"]["window_end"] = "2026-10-15T00:00:00Z"
    path.write_text(json.dumps(policy), encoding="utf-8")
    _frozen_plan(tmp_path, monkeypatch, policy)
    selection = policy["connectors"]["gmail"]["fetch"]
    calls = []
    verified = []
    def request(operation, arguments, **_kwargs):
        if operation == "getProfile":
            return {"emailAddress": "owner@example.invalid"}
        assert operation == "messages.list"
        calls.append(arguments["q"])
        google_email._worker_authority(operation, arguments)
        verified.append(arguments["q"])
        return {"messages": []}
    monkeypatch.setattr(google_email, "_request_with_retry", request)
    assert list(google_email.fetch(
        since="2026-10-10T00:00:00Z", until="2026-10-15T00:00:00Z",
        auth_context={}, **{key: selection[key] for key in (
            "admission", "account_ref", "account_scope", "collection", "subjects")},
    )) == []
    google_email.list_message_ids({}, query="", since="2026-10-10T00:00:00Z", max_results=1)
    assert calls == ["after:1791590400 before:1792022401"] * 2
    assert verified == calls


def test_windowed_sync_listing_uses_the_same_admitted_frozen_query(monkeypatch, tmp_path):
    path, policy = _worker_policy(tmp_path, monkeypatch)
    _frozen_plan(tmp_path, monkeypatch, policy)
    selection = policy["connectors"]["gmail"]["fetch"]
    state = install_gmail_transport(monkeypatch, tmp_path, path)
    gmail_state(state, account="owner@example.invalid", baseline=True)
    assert list(google_email.fetch(
        since="2026-10-10T00:00:00Z", sync_changes=True, auth_context={},
        **{key: selection[key] for key in (
            "admission", "account_ref", "account_scope", "collection", "subjects")},
    )) == []
    google_email.list_message_ids({}, query="", since="2026-10-10T00:00:00Z", max_results=1)
    observed = json.loads(state.read_text(encoding="utf-8"))
    assert [arguments["q"] for operation, arguments in observed["calls"] if operation == "messages.list"] == [
        "after:1791590400 before:1792022401"] * 2
    assert observed["profile_count"] == 2


@pytest.mark.parametrize("since,refused", [
    ("2026-10-12T00:00:00Z", True),
    ("2026-10-09T00:00:00Z", True),
    ("2026-10-10T00:00:00Z", False),
], ids=["narrower", "wider", "equal"])
@pytest.mark.parametrize("bounded", [False, True], ids=["implicit-upper", "explicit-upper"])
def test_fetch_refuses_lower_bound_mismatch_before_listing_or_body(
        since, refused, bounded, monkeypatch, tmp_path):
    path, policy = _worker_policy(tmp_path, monkeypatch)
    monkeypatch.setenv("ARTHA_LOCAL_DIR", str(tmp_path))
    store = cc.CoverageStore()
    store.publish_current_run_id("synthetic-run")
    selection = policy["connectors"]["gmail"]["fetch"]
    google_email.publish_run_plan(selection, "2026-10-10T00:00:00Z", "2026-10-15T00:00:00Z")
    state = install_gmail_transport(monkeypatch, tmp_path, path)
    message = gmail_message("listed")
    message["internalDate"] = str(int(datetime(2026, 10, 11, 12, tzinfo=timezone.utc).timestamp() * 1000))
    for header in message["payload"]["headers"]:
        if header["name"] == "From":
            header["value"] = "sender@example.invalid"
        elif header["name"] == "To":
            header["value"] = "owner@example.invalid"
    gmail_state(state, account="owner@example.invalid", listing=["listed"], messages={"listed": message})
    kwargs = {key: selection[key] for key in (
        "admission", "account_ref", "account_scope", "collection", "subjects")}
    if bounded:
        kwargs["until"] = "2026-10-15T00:00:00Z"
    if refused:
        with pytest.raises(PermissionError, match="window changed"):
            list(google_email.fetch(since=since, auth_context={}, **kwargs))
    else:
        assert [record["id"] for record in google_email.fetch(since=since, auth_context={}, **kwargs)] == ["listed"]
    observed = json.loads(state.read_text(encoding="utf-8"))
    calls = [(operation, arguments) for operation, arguments in observed["calls"]
             if operation in {"messages.list", "messages.get"}]
    if refused:
        assert calls == []
    else:
        assert [(operation, arguments.get("format")) for operation, arguments in calls] == [
            ("messages.list", None), ("messages.get", "metadata"), ("messages.get", "full"),
        ]
        assert calls[0][1]["q"] == "after:1791590400 before:1792022401"


@pytest.mark.parametrize("since,refused", [
    ("2026-10-12T00:00:00Z", True),
    ("2026-10-09T00:00:00Z", True),
    ("2026-10-10T00:00:00Z", False),
], ids=["narrower", "wider", "equal"])
def test_list_message_ids_refuses_lower_bound_mismatch_before_listing(since, refused, monkeypatch, tmp_path):
    path, policy = _worker_policy(tmp_path, monkeypatch)
    monkeypatch.setenv("ARTHA_LOCAL_DIR", str(tmp_path))
    store = cc.CoverageStore()
    store.publish_current_run_id("synthetic-run")
    selection = policy["connectors"]["gmail"]["fetch"]
    google_email.publish_run_plan(selection, "2026-10-10T00:00:00Z", "2026-10-15T00:00:00Z")
    state = install_gmail_transport(monkeypatch, tmp_path, path)
    gmail_state(state, account="owner@example.invalid", listing=["listed"])
    if refused:
        with pytest.raises(PermissionError, match="window changed"):
            google_email.list_message_ids({}, query="", since=since, max_results=1)
    else:
        assert google_email.list_message_ids({}, query="", since=since, max_results=1).message_ids == ["listed"]
    observed = json.loads(state.read_text(encoding="utf-8"))
    calls = [(operation, arguments) for operation, arguments in observed["calls"]
             if operation in {"messages.list", "messages.get"}]
    if refused:
        assert calls == []
    else:
        assert [operation for operation, _arguments in calls] == ["messages.list"]
        assert calls[0][1]["q"] == "after:1791590400 before:1792022401"


@pytest.mark.parametrize("bound", ["before", "until"])
@pytest.mark.parametrize("value,refused", [
    ("2026-10-14T00:00:00Z", True),
    ("2026-10-15T00:00:00Z", False),
    ("2026-10-16T00:00:00Z", True),
])
def test_fetch_refuses_upper_bound_mismatch_before_listing(bound, value, refused, monkeypatch, tmp_path):
    path, policy = _worker_policy(tmp_path, monkeypatch)
    _frozen_plan(tmp_path, monkeypatch, policy)
    selection = policy["connectors"]["gmail"]["fetch"]
    state = install_gmail_transport(monkeypatch, tmp_path, path)
    gmail_state(state, account="owner@example.invalid")
    kwargs = {key: selection[key] for key in (
        "admission", "account_ref", "account_scope", "collection", "subjects")}
    if refused:
        with pytest.raises(PermissionError, match="window changed"):
            list(google_email.fetch(since="2026-10-10T00:00:00Z", auth_context={}, **{bound: value}, **kwargs))
    else:
        assert list(google_email.fetch(
            since="2026-10-10T00:00:00Z", auth_context={}, **{bound: value}, **kwargs)) == []
    observed = json.loads(state.read_text(encoding="utf-8"))
    listings = [arguments["q"] for operation, arguments in observed["calls"] if operation == "messages.list"]
    assert listings == ([] if refused else ["after:1791590400 before:1792022401"])


@pytest.mark.parametrize("end", ["1792022400", "1792022402"])
def test_worker_refuses_frozen_query_one_second_either_way(end, monkeypatch, capsys, tmp_path):
    _path, policy = _worker_policy(tmp_path, monkeypatch)
    _frozen_plan(tmp_path, monkeypatch, policy)
    factory = MagicMock()
    module = _auth_module()
    module.build_service = factory
    monkeypatch.setitem(sys.modules, "lib.gmail_admission", module)
    code, response = _worker({"operation": "messages.list", "arguments": {
        "userId": "me", "q": f"after:1791590400 before:{end}",
    }}, monkeypatch, capsys)
    assert (code, response) == (3, {"ok": False, "error": {"status": 403}})
    factory.assert_not_called()


@pytest.mark.parametrize("format_", ["full", "raw"])
def test_worker_accepts_current_metadata_admission(format_, monkeypatch, capsys, tmp_path):
    _path, policy = _worker_policy(tmp_path, monkeypatch)
    _frozen_plan(tmp_path, monkeypatch, policy, admitted=["listed"], records=True)
    google_email._begin_listing()
    google_email._remember_account("owner@example.invalid")
    google_email._remember_listing(["listed"])
    arguments = {"userId": "me", "id": "listed", "format": format_}
    factory = MagicMock()
    factory.return_value.users.return_value.getProfile.return_value.execute.return_value = {
        "emailAddress": "owner@example.invalid",
    }
    factory.return_value.users().messages().get().execute.return_value = {"id": "listed"}
    module = _auth_module()
    module.build_service = factory
    monkeypatch.setitem(sys.modules, "lib.gmail_admission", module)
    code, response = _worker({"operation": "messages.get", "arguments": arguments}, monkeypatch, capsys)
    assert code == 0
    assert response == {"ok": True, "result": {"id": "listed"}}
    factory.assert_called_once(); assert factory.call_args.args == ("gmail", "v1")


def test_worker_refuses_message_for_wrong_bound_account(monkeypatch, capsys, tmp_path):
    _path, policy = _worker_policy(tmp_path, monkeypatch)
    plan = _frozen_plan(tmp_path, monkeypatch, policy, admitted=["listed"])
    data = json.loads(plan.read_text())
    data["account"] = "other@example.invalid"
    plan.write_text(json.dumps(data), encoding="utf-8")
    arguments = {"userId": "me", "id": "listed", "format": "full"}
    factory = MagicMock()
    module = _auth_module()
    module.build_service = factory
    monkeypatch.setitem(sys.modules, "lib.gmail_admission", module)
    code, response = _worker({"operation": "messages.get", "arguments": arguments}, monkeypatch, capsys)
    assert code == 3
    assert response == {"ok": False, "error": {"status": 403}}
    factory.assert_not_called()


def _s6_metadata(message_id="listed", **changes):
    return {
        "id": message_id, "from": "sender@example.invalid", "to": "owner@example.invalid",
        "labels": ["INBOX"], "internal_date": "1791806400000", **changes,
    }


def _s6_worker(format_, monkeypatch, capsys):
    factory = MagicMock()
    factory.return_value.users.return_value.getProfile.return_value.execute.return_value = {
        "emailAddress": "owner@example.invalid",
    }
    factory.return_value.users().messages().get().execute.return_value = {"id": "listed"}
    module = _auth_module()
    module.build_service = factory
    monkeypatch.setitem(sys.modules, "lib.gmail_admission", module)
    code, response = _worker({"operation": "messages.get", "arguments": {
        "userId": "me", "id": "listed", "format": format_,
    }}, monkeypatch, capsys)
    return code, response, factory


@pytest.mark.parametrize("format_", ["full", "raw"])
def test_s6_listing_alone_cannot_admit_id(format_, monkeypatch, capsys, tmp_path):
    _path, policy = _worker_policy(tmp_path, monkeypatch)
    path = _frozen_plan(tmp_path, monkeypatch, policy)
    plan = json.loads(path.read_text(encoding="utf-8"))
    plan["admitted_ids"] = ["listed"]
    path.write_text(json.dumps(plan), encoding="utf-8")
    assert not google_email.record_metadata_admission("listed")
    code, response, factory = _s6_worker(format_, monkeypatch, capsys)
    assert (code, response) == (3, {"ok": False, "error": {"status": 403}})
    factory.assert_not_called()


@pytest.mark.parametrize("format_", ["full", "raw"])
@pytest.mark.parametrize("run_id,attempt", [("synthetic-run", 2), ("other-run", 1)])
def test_s6_previous_attempt_or_run_cannot_admit_current_id(
        format_, run_id, attempt, monkeypatch, capsys, tmp_path):
    _path, policy = _worker_policy(tmp_path, monkeypatch)
    _frozen_plan(tmp_path, monkeypatch, policy)
    google_email._begin_listing()
    google_email._remember_account("owner@example.invalid")
    google_email._remember_listing(["listed"])
    assert google_email.record_metadata_admission(
        "listed", _s6_metadata(), run_id="synthetic-run", attempt=1)
    store = cc.CoverageStore()
    assert store.publish_current_run_id(run_id, attempt, expected_claim=("synthetic-run", 1))
    google_email.publish_run_plan(policy["connectors"]["gmail"]["fetch"],
                                  "2026-10-10T00:00:00Z", "2026-10-15T00:00:00Z")
    google_email._remember_listing(["listed"])
    assert not google_email.record_metadata_admission(
        "listed", _s6_metadata(), run_id="synthetic-run", attempt=1)
    code, response, factory = _s6_worker(format_, monkeypatch, capsys)
    assert (code, response) == (3, {"ok": False, "error": {"status": 403}})
    factory.assert_not_called()


@pytest.mark.parametrize("format_", ["full", "raw"])
def test_s6_current_classified_admission_allows_worker(format_, monkeypatch, capsys, tmp_path):
    _path, policy = _worker_policy(tmp_path, monkeypatch)
    _frozen_plan(tmp_path, monkeypatch, policy)
    google_email._begin_listing()
    google_email._remember_account("owner@example.invalid")
    google_email._remember_listing(["listed"])
    assert google_email.record_metadata_admission(
        "listed", _s6_metadata(), run_id="synthetic-run", attempt=1)
    plan = google_email._read_plan(policy["connectors"]["gmail"]["fetch"])
    assert plan["admissions"]["listed"] == {
        "run_id": "synthetic-run", "attempt": 1, "internal_date": "1791806400000",
    }
    code, response, factory = _s6_worker(format_, monkeypatch, capsys)
    assert (code, response) == (0, {"ok": True, "result": {"id": "listed"}})
    factory.assert_called_once(); assert factory.call_args.args == ("gmail", "v1")


@pytest.mark.parametrize("metadata", [
    _s6_metadata(labels=["Work"]), _s6_metadata(internal_date=None),
    _s6_metadata(internal_date="invalid"), _s6_metadata(id="other"),
])
def test_s6_classification_failure_leaves_no_admission(metadata, monkeypatch, capsys, tmp_path):
    path, policy = _worker_policy(tmp_path, monkeypatch)
    policy["connectors"]["gmail"]["fetch"]["admission"]["work_label_ids"] = ["Work"]
    path.write_text(json.dumps(policy), encoding="utf-8")
    _frozen_plan(tmp_path, monkeypatch, policy)
    google_email._begin_listing()
    google_email._remember_account("owner@example.invalid")
    google_email._remember_listing(["listed"])
    assert not google_email.record_metadata_admission(
        "listed", metadata, run_id="synthetic-run", attempt=1)
    plan = google_email._read_plan(policy["connectors"]["gmail"]["fetch"])
    assert plan["admitted_ids"] == []
    assert plan.get("admissions", {}) == {}
    code, response, factory = _s6_worker("raw", monkeypatch, capsys)
    assert (code, response) == (3, {"ok": False, "error": {"status": 403}})
    factory.assert_not_called()


def test_s6_recorder_refuses_missing_claim_policy_and_persistence(monkeypatch, tmp_path):
    _path, policy = _worker_policy(tmp_path, monkeypatch)
    _frozen_plan(tmp_path, monkeypatch, policy)
    assert not google_email.record_metadata_admission("listed", _s6_metadata(), run_id="synthetic-run")
    assert not google_email.record_metadata_admission("listed", _s6_metadata(), attempt=1)
    assert not google_email.record_metadata_admission("listed", _s6_metadata(), run_id="wrong", attempt=1)
    monkeypatch.setattr(google_email, "metadata_admission_claim", lambda: None)
    assert not google_email.record_metadata_admission("listed", _s6_metadata())
    monkeypatch.undo()
    _path, policy = _worker_policy(tmp_path, monkeypatch)
    monkeypatch.setenv("ARTHA_LOCAL_DIR", str(tmp_path))
    monkeypatch.setattr(google_email, "_current_binding", MagicMock(side_effect=PermissionError))
    assert not google_email.record_metadata_admission("listed", _s6_metadata())
    monkeypatch.undo()
    _path, policy = _worker_policy(tmp_path, monkeypatch)
    monkeypatch.setenv("ARTHA_LOCAL_DIR", str(tmp_path))
    monkeypatch.setattr(google_email, "_update_plan", lambda **_kwargs: False)
    assert not google_email.record_metadata_admission("listed", _s6_metadata())


def test_s6_plan_refuses_unlisted_invalid_and_stale_records(monkeypatch, tmp_path):
    _path, policy = _worker_policy(tmp_path, monkeypatch)
    _frozen_plan(tmp_path, monkeypatch, policy)
    assert not google_email._update_plan(admitted="listed", admission_record={
        "run_id": "synthetic-run", "attempt": 1, "internal_date": "invalid",
    })
    assert not google_email._update_plan(admitted="other", admission_record={
        "run_id": "synthetic-run", "attempt": 1, "internal_date": "1791806400000",
    })
    assert not google_email._admission_matches({
        "listed_ids": ["listed"], "admitted_ids": ["listed"], "run_id": "synthetic-run",
        "attempt": 1, "admissions": {"listed": {
            "run_id": "synthetic-run", "attempt": True, "internal_date": "1791806400000",
        }},
    }, "listed")
    assert not google_email._admission_matches({
        "listed_ids": ["listed"], "admitted_ids": ["listed"], "run_id": "synthetic-run",
        "attempt": 1, "admissions": {"listed": {
            "run_id": "other-run", "attempt": 1, "internal_date": "1791806400000",
        }},
    }, "listed")
    assert google_email._internal_date(1791806400000) == "1791806400000"
    assert google_email._internal_date("9" * 100) is None


def test_s6_rechecks_listing_and_refuses_failed_recorder_before_full(monkeypatch, tmp_path):
    _path, policy = _worker_policy(tmp_path, monkeypatch)
    _frozen_plan(tmp_path, monkeypatch, policy)
    original = google_email._decode_plan
    calls = 0
    def decode(*args):
        nonlocal calls
        calls += 1
        plan = original(*args)
        if calls == 2:
            plan["listed_ids"] = []
        return plan
    monkeypatch.setattr(google_email, "_decode_plan", decode)
    assert not google_email._update_plan(admitted="listed", admission_record={
        "run_id": "synthetic-run", "attempt": 1, "internal_date": "1791806400000",
    })
    monkeypatch.setattr(google_email, "_decode_plan", original)
    calls, selection = _admission_fetch(monkeypatch, tmp_path)
    monkeypatch.setattr(google_email, "record_metadata_admission", lambda *_args, **_kwargs: False)
    assert list(google_email.fetch(since="2026-10-10T00:00:00Z",
                                   until="2026-10-15T00:00:00Z", auth_context={}, **selection)) == []
    assert [args.get("format") for operation, args in calls if operation == "messages.get"] == ["metadata"]


def _s6_window_client(monkeypatch, internal_date):
    calls = []
    def request(operation, arguments, **_kwargs):
        if operation == "getProfile":
            return {"emailAddress": "owner@example.invalid"}
        if operation == "messages.list":
            return {"messages": [{"id": "listed"}]}
        assert operation == "messages.get"
        google_email._worker_authority(operation, arguments)
        calls.append(arguments["format"])
        message = {
            "id": "listed", "internalDate": internal_date, "labelIds": ["INBOX"], "sizeEstimate": 10,
            "payload": {"headers": [
                {"name": "From", "value": "sender@example.invalid"},
                {"name": "To", "value": "owner@example.invalid"},
                {"name": "Subject", "value": "synthetic"},
            ]},
        }
        if arguments["format"] == "raw":
            message["raw"] = base64.urlsafe_b64encode(b"synthetic MIME").decode()
        return message
    monkeypatch.setattr(google_email, "_request_with_retry", request)
    return calls


@pytest.mark.parametrize("internal_date,allowed", [
    ("1791590399999", False), ("1791590400000", False), ("1791590400001", True),
    ("1791806400000", True), ("1792022400000", True), ("1792022400001", False),
])
@pytest.mark.parametrize("format_", ["full", "raw"])
def test_s6_frozen_window_precedes_body_request(
        internal_date, allowed, format_, monkeypatch, tmp_path):
    _path, policy = _worker_policy(tmp_path, monkeypatch)
    _frozen_plan(tmp_path, monkeypatch, policy)
    calls = _s6_window_client(monkeypatch, internal_date)
    selection = policy["connectors"]["gmail"]["fetch"]
    if format_ == "full":
        records = list(google_email.fetch(
            since="2026-10-10T00:00:00Z", until="2026-10-15T00:00:00Z",
            auth_context={}, **{key: selection[key] for key in (
                "admission", "account_ref", "account_scope", "collection", "subjects")}))
        assert [record["id"] for record in records] == (["listed"] if allowed else [])
    else:
        google_email._remember_listing(["listed"])
        admitted, _reason = google_email._admit_message(
            {}, "listed", admission=selection["admission"], account_ref=selection["account_ref"],
            account_scope=selection["account_scope"], collection=selection["collection"],
            query="", subjects=selection["subjects"], deadline=time.monotonic() + 5,
            authorization_check=None)
        assert admitted is allowed
        if allowed:
            assert google_email.raw_message({}, "listed") == b"synthetic MIME"
        else:
            with pytest.raises(PermissionError, match="metadata admission"):
                google_email.raw_message({}, "listed")
    assert calls == (["metadata", format_] if allowed else ["metadata"])
    plan = google_email._read_plan(selection)
    assert ("listed" in plan["admitted_ids"]) is allowed
    assert ("listed" in plan["admissions"]) is allowed


@pytest.mark.parametrize("format_", ["full", "raw"])
def test_s6_worker_refuses_persisted_outside_window_record(
        format_, monkeypatch, capsys, tmp_path):
    _path, policy = _worker_policy(tmp_path, monkeypatch)
    path = _frozen_plan(tmp_path, monkeypatch, policy, admitted=["listed"], records=True)
    plan = json.loads(path.read_text(encoding="utf-8"))
    plan["admissions"]["listed"]["internal_date"] = "1792022400001"
    path.write_text(json.dumps(plan), encoding="utf-8")
    code, response, factory = _s6_worker(format_, monkeypatch, capsys)
    assert (code, response) == (3, {"ok": False, "error": {"status": 403}})
    factory.assert_not_called()


def test_s6_frozen_window_refuses_missing_or_invalid_bounds():
    assert not google_email._in_frozen_window({}, "1791806400000")
    assert not google_email._in_frozen_window({
        "window_start": "invalid", "window_end": "2026-10-15T00:00:00Z",
    }, "1791806400000")
    assert not google_email._in_frozen_window({}, None)


def test_worker_accepts_exact_configured_listing_query(monkeypatch, capsys, tmp_path):
    path, policy = _worker_policy(tmp_path, monkeypatch)
    policy["connectors"]["gmail"]["fetch"]["query"] = "selected"
    path.write_text(json.dumps(policy), encoding="utf-8")
    _frozen_plan(tmp_path, monkeypatch, policy)
    factory = MagicMock()
    factory.return_value.users.return_value.getProfile.return_value.execute.return_value = {
        "emailAddress": "owner@example.invalid",
    }
    factory.return_value.users().messages().list().execute.return_value = {"messages": []}
    module = _auth_module()
    module.build_service = factory
    monkeypatch.setitem(sys.modules, "lib.gmail_admission", module)
    code, response = _worker({"operation": "messages.list", "arguments": {
        "userId": "me", "q": "after:1791590400 before:1792022401 (selected)",
    }}, monkeypatch, capsys)
    assert code == 0
    assert response == {"ok": True, "result": {"messages": []}}
    factory.assert_called_once(); assert factory.call_args.args == ("gmail", "v1")


def test_parent_message_request_contains_no_launcher_authority(monkeypatch, tmp_path):
    from lib import bounded_process
    monkeypatch.setenv("ARTHA_LOCAL_DIR", str(tmp_path))
    google_email._begin_listing()
    google_email._remember_account("owner@example.invalid")
    arguments = {"userId": "me", "id": "listed", "format": "full"}
    google_email._remember_listing(["listed"])
    captured = {}
    def run(_command, **kwargs):
        captured.update(json.loads(kwargs["input"]))
        assert "env" not in kwargs
        if json.loads(kwargs["input"])["operation"] == "getProfile":
            return bounded_process.BoundedProcessResult(
                0, b'{"ok":true,"result":{"emailAddress":"owner@example.invalid"},"credential_digest":"'
                + b"a" * 64 + b'","credential_revision":"' + b"b" * 64 + b'"}', b"", False, False)
        return bounded_process.BoundedProcessResult(0, b'{"ok":true,"result":{}}', b"", False, False)
    monkeypatch.setattr(bounded_process, "run_bounded", run)
    assert google_email._execute_request("messages.get", arguments,
                                         deadline=time.monotonic() + 30, context="synthetic") == {}
    assert set(captured) == {"operation", "arguments", "expected_digest", "expected_revision"}


def test_worker_ignores_launcher_authority_without_frozen_plan(monkeypatch, tmp_path):
    _worker_policy(tmp_path, monkeypatch)
    monkeypatch.setenv("ARTHA_LOCAL_DIR", str(tmp_path))
    arguments = {"userId": "me", "id": "listed", "format": "full"}
    authority = {"account": "owner@example.invalid", "message_id": "listed", "signature": "0" * 64}
    with pytest.raises(PermissionError, match="frozen run plan unavailable"):
        google_email._worker_authority("messages.get", arguments, authority)


@pytest.mark.parametrize("fetch,query", [
    ({"query": None}, "after:1"),
    ({"query": ""}, "after:1 after:2"),
    ({"query": ""}, "after:1 label:a label:b"),
    ({"query": "", "window_start": "invalid"}, "after:1"),
    ({"query": "", "window_start": "2026-10-10T00:00:00Z"}, "after:1"),
    ({"query": "", "label_filter": "selected"}, "after:1 label:other"),
])
def test_worker_refuses_invalid_listing_scope(fetch, query):
    with pytest.raises(PermissionError, match="changed"):
        google_email._verify_listing_query(fetch, query, {
            "window_start": "2026-10-10T00:00:00Z", "window_end": "2026-10-15T00:00:00Z",
        })


@pytest.mark.parametrize("fetch,query", [
    ({"query": "", "window_start": "invalid"}, "after:1791590400 before:1792022401"),
    ({"query": "", "window_start": "2026-10-11T00:00:00Z"}, "after:1791590400 before:1792022401"),
    ({"query": "", "label_filter": "selected"}, "after:1791590400 before:1792022401 label:other"),
])
def test_worker_rejects_policy_window_or_label_mismatch(fetch, query):
    with pytest.raises(PermissionError, match="changed"):
        google_email._verify_listing_query(fetch, query, {
            "window_start": "2026-10-10T00:00:00Z", "window_end": "2026-10-15T00:00:00Z",
        })


def test_worker_accepts_exact_window_and_label():
    google_email._verify_listing_query({
        "query": "", "window_start": "2026-10-10T00:00:00Z", "label_filter": "selected",
    }, "after:1791590400 before:1792022401 label:selected", {
        "window_start": "2026-10-10T00:00:00Z", "window_end": "2026-10-15T00:00:00Z",
    })


@pytest.mark.parametrize("operation,arguments,reason", [
    ("unknown", {"userId": "me"}, "operation"),
    ("getProfile", {"userId": "other"}, "selected account"),
    ("messages.list", {"userId": "me"}, "listing selection"),
    ("messages.get", {"userId": "me", "id": "", "format": "full"}, "message selection"),
    ("history.list", {"userId": "me"}, "history selection"),
])
def test_worker_rejects_unbound_operation_shapes(operation, arguments, reason):
    with pytest.raises((ValueError, PermissionError), match=reason):
        google_email._worker_authority(operation, arguments)


@pytest.mark.parametrize("change,operation,arguments,reason", [
    (lambda fetch: fetch.pop("admission"), "getProfile", {"userId": "me"}, "policy unavailable"),
    (lambda fetch: fetch.update(admission={}), "getProfile", {"userId": "me"}, "policy incomplete"),
    (lambda fetch: fetch.update(subjects=[]), "getProfile", {"userId": "me"}, "scope selection"),
    (lambda fetch: fetch.update(query="selected"), "messages.list",
     {"userId": "me", "q": "other"}, "query changed"),
])
def test_worker_rejects_changed_policy(change, operation, arguments, reason, tmp_path, monkeypatch):
    path, policy = _worker_policy(tmp_path, monkeypatch)
    change(policy["connectors"]["gmail"]["fetch"])
    path.write_text(json.dumps(policy), encoding="utf-8")
    with pytest.raises(PermissionError, match=reason):
        google_email._worker_authority(operation, arguments)


def test_parent_propagates_worker_authority_refusal(monkeypatch, tmp_path):
    from lib import bounded_process
    monkeypatch.setenv("ARTHA_LOCAL_DIR", str(tmp_path))
    google_email._begin_listing()
    result = bounded_process.BoundedProcessResult(
        3, b'{"ok":false,"error":{"status":403}}', b"", False, False,
    )
    monkeypatch.setattr(bounded_process, "run_bounded", lambda *_args, **_kwargs: result)
    with pytest.raises(PermissionError, match="authority unavailable"):
        google_email._execute_request("getProfile", {"userId": "me"},
                                      deadline=time.monotonic() + 30, context="synthetic")


def test_pipeline_fetch_single_rechecks_gmail_binding_before_and_after_fetch(monkeypatch, tmp_path):
    import pipeline
    path, policy = _worker_policy(tmp_path, monkeypatch)
    handler = MagicMock()
    def fetch(**kwargs):
        kwargs["authorization_check"]()
        return iter(())
    handler.fetch.side_effect = fetch
    monkeypatch.setattr(pipeline, "_load_handler", lambda _path: handler)
    lines, _elapsed, error = pipeline.fetch_single("gmail", policy, auth_ctx={},
                                                   since="2026-10-10T00:00:00Z")
    assert lines == []
    assert error is None
    assert handler.fetch.call_args.kwargs["authorization_check"]
    path.write_text("{}", encoding="utf-8")
    handler.reset_mock()
    lines, _elapsed, error = pipeline.fetch_single("gmail", policy, auth_ctx={},
                                                   since="2026-10-10T00:00:00Z")
    assert lines == []
    assert "binding is no longer configured" in error
    handler.fetch.assert_not_called()


def test_standalone_malformed_worker_returns_error_without_service(monkeypatch, capsys):
    factory = MagicMock()
    module = _auth_module()
    module.build_service = factory
    monkeypatch.setitem(sys.modules, "lib.gmail_admission", module)
    code, response = _worker({"operation": "messages.get"}, monkeypatch, capsys)
    assert code == 0
    assert response == {"ok": False, "error": {"status": None}}
    factory.assert_not_called()


def test_standalone_unknown_operation_returns_error(monkeypatch, capsys):
    code, response = _worker({"operation": "unknown", "arguments": {}}, monkeypatch, capsys)
    assert code == 0
    assert response == {"ok": False, "error": {"status": None}}


def _service(monkeypatch, message):
    service = MagicMock()
    service.users().messages().get().execute.return_value = message
    _mock_service(monkeypatch, service)
    service.users().messages().get.reset_mock()
    return service


def _mock_service(monkeypatch, service):
    def request(operation, arguments, **_kwargs):
        return google_email._provider_request(service, operation, arguments).execute()
    monkeypatch.setattr(google_email, "_request_with_retry", request)


def _admission_fetch(monkeypatch, tmp_path, *, scan=None, metadata=None):
    _path, policy = _worker_policy(tmp_path, monkeypatch)
    _frozen_plan(tmp_path, monkeypatch, policy)
    calls = []
    data = metadata or {
        "id": "one", "labelIds": ["INBOX"], "sizeEstimate": 10, "internalDate": "1791806400000",
        "payload": {"headers": [
            {"name": "From", "value": "sender@example.invalid"},
            {"name": "To", "value": "owner@example.invalid"},
        ]},
    }
    def request(operation, arguments, **_kwargs):
        calls.append((operation, arguments))
        if operation == "getProfile":
            return {"emailAddress": "owner@example.invalid"}
        if operation == "messages.list":
            return {"messages": [{"id": "one"}]}
        if arguments.get("format") == "metadata":
            return data
        return {
            "id": "one", "internalDate": "1791806400000", "labelIds": ["INBOX"],
            "payload": {"headers": [{"name": "Subject", "value": "synthetic"}]},
        }
    monkeypatch.setattr(google_email, "_request_with_retry", request)
    if scan is not None:
        import pii_guard
        monkeypatch.setattr(pii_guard, "scan", scan)
    return calls, {
        "admission": {"allowed_sender_domains": ["example.invalid"], "work_label_ids": [],
                      "work_recipient_domains": [], "unknown_metadata": "hold"},
        "account_ref": "owner@example.invalid", "account_scope": "personal",
        "collection": "mailbox", "subjects": ["owner"],
    }


def _selection_binding(selection):
    import pipeline
    path = pipeline._CONNECTORS_YAML
    policy = json.loads(path.read_text(encoding="utf-8"))
    fetch = policy["connectors"]["gmail"]["fetch"]
    fetch["admission"] = selection["admission"]
    path.write_text(json.dumps(policy), encoding="utf-8")
    google_email.publish_run_plan(fetch, "2026-10-10T00:00:00Z", "2026-10-15T00:00:00Z")


def test_gmail_metadata_admission_precedes_full_and_scans_before_yield(monkeypatch, tmp_path):
    scan = MagicMock(return_value=(False, []))
    calls, selection = _admission_fetch(monkeypatch, tmp_path, scan=scan)
    records = list(google_email.fetch(since="2026-10-10T00:00:00Z",
                                      until="2026-10-15T00:00:00Z", auth_context={}, **selection))
    assert [record["id"] for record in records] == ["one"]
    assert [args.get("format") for operation, args in calls if operation == "messages.get"] == [
        "metadata", "full",
    ]
    scan.assert_called_once()


def test_gmail_metadata_refusal_never_requests_full(monkeypatch, tmp_path):
    calls, selection = _admission_fetch(monkeypatch, tmp_path, metadata={
        "id": "one", "labelIds": ["INBOX"], "sizeEstimate": 10,
        "payload": {"headers": [{"name": "From", "value": "sender@example.invalid"},
                                {"name": "To", "value": "other@example.invalid"}]},
    })
    assert list(google_email.fetch(since="2026-10-10T00:00:00Z",
                                   until="2026-10-15T00:00:00Z", auth_context={}, **selection)) == []
    assert [args.get("format") for operation, args in calls if operation == "messages.get"] == ["metadata"]


@pytest.mark.parametrize("field", ["To", "Cc", "Bcc", "Delivered-To"])
def test_gmail_owner_recipient_alias_is_admitted(field, monkeypatch, tmp_path):
    calls, selection = _admission_fetch(monkeypatch, tmp_path, metadata={
        "id": "one", "labelIds": ["INBOX"], "sizeEstimate": 10, "internalDate": "1791806400000",
        "payload": {"headers": [{"name": "From", "value": "sender@example.invalid"},
                                {"name": field, "value": "Alias <ALIAS@EXAMPLE.INVALID>"}]},
    })
    selection["admission"]["owner_recipients"] = ["Alias@Example.Invalid"]
    _selection_binding(selection)
    assert len(list(google_email.fetch(since="2026-10-10T00:00:00Z",
                                       until="2026-10-15T00:00:00Z", auth_context={}, **selection))) == 1
    assert [args.get("format") for operation, args in calls if operation == "messages.get"] == [
        "metadata", "full",
    ]


@pytest.mark.parametrize(("recipients", "work_domains", "reason"), [
    (["alias@example.invalid"], [], "recipient_not_owner_account"),
    (["alias@example.invalid"], ["work.example.invalid"], "work_recipient"),
    (None, [], "recipient_not_owner_account"),
])
def test_gmail_owner_recipient_unlisted_and_work_hold(recipients, work_domains, reason, monkeypatch, tmp_path):
    calls, selection = _admission_fetch(monkeypatch, tmp_path, metadata={
        "id": "one", "labelIds": ["INBOX"], "sizeEstimate": 10,
        "payload": {"headers": [{"name": "From", "value": "sender@example.invalid"},
                                {"name": "To", "value": "unlisted@example.invalid" if recipients
                                 and not work_domains else "alias@example.invalid"},
                                {"name": "Cc", "value": "person@work.example.invalid" if work_domains
                                 else "other@example.invalid"}]},
    })
    if recipients is not None:
        selection["admission"]["owner_recipients"] = recipients
    selection["admission"]["work_recipient_domains"] = work_domains
    _selection_binding(selection)
    selection.update(message_id="one", query="", deadline=time.monotonic() + 5,
                     auth_context={}, authorization_check=None)
    assert google_email._admit_message(**selection) == (False, reason)
    assert list(google_email.fetch(since="2026-10-10T00:00:00Z",
                                   until="2026-10-15T00:00:00Z",
                                   **{k: v for k, v in selection.items()
                                      if k not in {"message_id", "deadline", "authorization_check"}})) == []
    assert [args.get("format") for operation, args in calls if operation == "messages.get"] == [
        "metadata", "metadata",
    ]


@pytest.mark.parametrize("invalid", [
    "alias@example.invalid", [None], ["missing-at"], ["two@@example.invalid"],
    ["@example.invalid"], ["alias@"], ["a b@example.invalid"], ["alias@exam ple.invalid"],
    ["*@example.invalid"], ["alias@*.invalid"], ["a?@example.invalid"],
    [" alias@example.invalid"], ["alias@example.invalid "], ["alias@example.invalid\n"],
    ["\talias@example.invalid"], ["alias@example.invalid", " other@example.invalid"],
])
def test_gmail_invalid_owner_recipients_refuse_binding(invalid, monkeypatch, capsys, tmp_path):
    path, policy = _worker_policy(tmp_path, monkeypatch)
    fetch = policy["connectors"]["gmail"]["fetch"]
    fetch["admission"]["owner_recipients"] = invalid
    path.write_text(json.dumps(policy), encoding="utf-8")
    code, response = _worker({"operation": "getProfile", "arguments": {"userId": "me"}}, monkeypatch, capsys)
    assert (code, response) == (3, {"ok": False, "error": {"status": 403}})
    _calls, selection = _admission_fetch(monkeypatch, tmp_path)
    selection["admission"]["owner_recipients"] = invalid
    selection.update(message_id="one", query="", deadline=time.monotonic() + 5,
                     auth_context={}, authorization_check=None)
    assert google_email._admit_message(**selection) == (False, "owner_recipients_invalid")


@pytest.mark.parametrize("field", ["To", "Cc", "Bcc", "Delivered-To"])
def test_gmail_repeated_recipient_headers_include_every_address(field, monkeypatch, tmp_path):
    headers = [{"name": "From", "value": "sender@example.invalid"},
               {"name": field, "value": "other@example.invalid"},
               {"name": field.lower(), "value": "alias@example.invalid, second@example.invalid"},
               {"name": field.upper(), "value": "person@work.example.invalid"}]
    calls, selection = _admission_fetch(monkeypatch, tmp_path, metadata={
        "id": "one", "labelIds": ["INBOX"], "sizeEstimate": 10, "internalDate": "1791806400000",
        "payload": {"headers": headers},
    })
    selection["admission"]["owner_recipients"] = ["alias@example.invalid", "second@example.invalid"]
    selection["admission"]["work_recipient_domains"] = ["work.example.invalid"]
    _selection_binding(selection)
    selection.update(message_id="one", query="", deadline=time.monotonic() + 5,
                     auth_context={}, authorization_check=None)
    assert google_email._admit_message(**selection) == (False, "work_recipient")
    selection["admission"]["work_recipient_domains"] = []
    _selection_binding(selection)
    google_email._remember_listing(["one"])
    headers.pop()
    headers[1]["value"] = "first@example.invalid"
    assert google_email._admit_message(**selection) == (True, "")
    assert [args.get("format") for operation, args in calls if operation == "messages.get"] == [
        "metadata", "metadata",
    ]


def test_gmail_later_delivered_to_work_address_holds_alias(monkeypatch, tmp_path):
    calls, selection = _admission_fetch(monkeypatch, tmp_path, metadata={
        "id": "one", "labelIds": ["INBOX"], "sizeEstimate": 10, "internalDate": "1791806400000",
        "payload": {"headers": [
            {"name": "From", "value": "sender@example.invalid"},
            {"name": "Delivered-To", "value": "alias@example.invalid"},
            {"name": "Delivered-To", "value": "person@work.example.invalid"},
        ]},
    })
    selection["admission"]["owner_recipients"] = ["alias@example.invalid"]
    selection["admission"]["work_recipient_domains"] = ["work.example.invalid"]
    _selection_binding(selection)
    assert list(google_email.fetch(since="2026-10-10T00:00:00Z",
                                   until="2026-10-15T00:00:00Z", auth_context={}, **selection)) == []
    assert [args.get("format") for operation, args in calls if operation == "messages.get"] == ["metadata"]


@pytest.mark.parametrize("malformed", [
    "malformed", "broken@@example.invalid", "bad@",
    "alias@example.invalid, malformed", "alias@example.invalid,",
    "bad fragment <broken", "   ",
])
def test_gmail_malformed_recipient_header_holds_despite_alias_and_work(malformed, monkeypatch, tmp_path):
    calls, selection = _admission_fetch(monkeypatch, tmp_path, metadata={
        "id": "one", "labelIds": ["INBOX"], "sizeEstimate": 10, "internalDate": "1791806400000",
        "payload": {"headers": [
            {"name": "From", "value": "sender@example.invalid"},
            {"name": "To", "value": "alias@example.invalid"},
            {"name": "Delivered-To", "value": malformed},
            {"name": "Delivered-To", "value": "person@work.example.invalid"},
        ]},
    })
    selection["admission"]["owner_recipients"] = ["alias@example.invalid"]
    selection["admission"]["work_recipient_domains"] = ["work.example.invalid"]
    _selection_binding(selection)
    selection.update(message_id="one", query="", deadline=time.monotonic() + 5,
                     auth_context={}, authorization_check=None)
    assert google_email._admit_message(**selection) == (False, "metadata_ambiguous")
    assert [args.get("format") for operation, args in calls if operation == "messages.get"] == ["metadata"]


@pytest.mark.parametrize("header", [
    {"name": "Delivered-To", "value": None},
    {"name": "Delivered-To", "value": 42},
    {"name": "Delivered-To", "value": {"address": "person@work.example.invalid"}},
    {"name": "Delivered-To", "value": ["person@work.example.invalid"]},
    {"name": "Delivered-To"},
])
def test_gmail_wrong_shape_recipient_header_holds_alias(header, monkeypatch, tmp_path):
    calls, selection = _admission_fetch(monkeypatch, tmp_path, metadata={
        "id": "one", "labelIds": ["INBOX"], "sizeEstimate": 10, "internalDate": "1791806400000",
        "payload": {"headers": [
            {"name": "From", "value": "sender@example.invalid"},
            {"name": "To", "value": "alias@example.invalid"},
            {"name": "Delivered-To", "value": "person@work.example.invalid"}, header,
        ]},
    })
    selection["admission"]["owner_recipients"] = ["alias@example.invalid"]
    _selection_binding(selection)
    selection.update(message_id="one", query="", deadline=time.monotonic() + 5,
                     auth_context={}, authorization_check=None)
    assert google_email._admit_message(**selection) == (False, "metadata_ambiguous")
    assert [args.get("format") for operation, args in calls if operation == "messages.get"] == ["metadata"]


def test_gmail_classifier_refusal_never_requests_full(monkeypatch, tmp_path):
    calls, selection = _admission_fetch(monkeypatch, tmp_path, metadata={
        "id": "one", "labelIds": ["Work"], "sizeEstimate": 10,
        "payload": {"headers": [{"name": "From", "value": "sender@example.invalid"},
                                {"name": "To", "value": "owner@example.invalid"}]},
    })
    selection["admission"]["work_label_ids"] = ["Work"]
    assert list(google_email.fetch(since="2026-10-10T00:00:00Z",
                                   until="2026-10-15T00:00:00Z", auth_context={}, **selection)) == []
    assert [args.get("format") for operation, args in calls if operation == "messages.get"] == ["metadata"]


def test_gmail_fetch_refuses_account_mismatch_before_listing(monkeypatch, tmp_path):
    calls, selection = _admission_fetch(monkeypatch, tmp_path)
    selection["account_ref"] = "other@example.invalid"
    assert list(google_email.fetch(since="2026-10-10T00:00:00Z",
                                   until="2026-10-15T00:00:00Z", auth_context={}, **selection)) == []
    assert [operation for operation, _args in calls] == ["getProfile"]


def test_gmail_scan_failure_never_yields(monkeypatch, tmp_path):
    scan = MagicMock(side_effect=RuntimeError("synthetic scan failure"))
    calls, selection = _admission_fetch(monkeypatch, tmp_path, scan=scan)
    assert list(google_email.fetch(since="2026-10-10T00:00:00Z",
                                   until="2026-10-15T00:00:00Z", auth_context={}, **selection)) == []
    assert [args.get("format") for operation, args in calls if operation == "messages.get"] == [
        "metadata", "full",
    ]
    scan.assert_called_once()


def test_gmail_scan_rejection_never_yields(monkeypatch, tmp_path):
    scan = MagicMock(return_value=(True, ["synthetic"]))
    _calls, selection = _admission_fetch(monkeypatch, tmp_path, scan=scan)
    assert list(google_email.fetch(since="2026-10-10T00:00:00Z",
                                   until="2026-10-15T00:00:00Z", auth_context={}, **selection)) == []
    scan.assert_called_once()


def test_gmail_admission_scope_failures_and_callback(monkeypatch, tmp_path):
    _calls, selection = _admission_fetch(monkeypatch, tmp_path)
    selection.update(message_id="one", query="", deadline=time.monotonic() + 5,
                     auth_context={}, authorization_check=None)
    assert google_email._admit_message(**{**selection, "account_ref": ""})[1] == "Gmail scope selection unavailable"
    assert google_email._admit_message(**{**selection, "admission": {
        **selection["admission"], "account_ref": "other",
    }})[1] == "Gmail scope selection changed"
    assert google_email._admit_message(**{**selection, "subjects": [""]})[1] == "Gmail subject selection unavailable"
    assert google_email._admit_message(**{**selection, "account_ref": "other@example.invalid"})[1] == (
        "Gmail account identity changed"
    )
    assert google_email._admit_message(**{**selection, "message_id": "other"})[1] == "metadata_identity_changed"
    monkeypatch.setattr(google_email, "message_metadata", lambda *_args, **_kwargs: {"id": "other"})
    assert google_email._admit_message(**selection)[1] == "Gmail metadata identity changed"
    monkeypatch.undo()
    _calls, selection = _admission_fetch(monkeypatch, tmp_path)
    selection.update(message_id="one", query="", deadline=time.monotonic() + 5,
                     auth_context={}, authorization_check=MagicMock(side_effect=PermissionError()))
    assert google_email._admit_message(**selection)[1] == "authorization_refused"


def test_gmail_history_admission_and_full_identity(monkeypatch, tmp_path):
    calls, selection = _admission_fetch(monkeypatch, tmp_path, scan=MagicMock(return_value=(False, [])))
    original = google_email._request_with_retry
    def request(operation, arguments, **kwargs):
        if operation == "history.list":
            return {"historyId": "2", "history": [{"messagesAdded": [{"message": {"id": "one"}}]}]}
        if arguments.get("format") == "full":
            return {"id": "wrong"}
        return original(operation, arguments, **kwargs)
    monkeypatch.setattr(google_email, "_request_with_retry", request)
    cursor = google_email._cursor_text("1")
    assert list(google_email.fetch(since="2026-10-10T00:00:00Z", auth_context={},
                                   sync_changes=True, sync_cursor=cursor, **selection)) == []
    assert [args.get("format") for operation, args in calls if operation == "messages.get"] == ["metadata"]
    monkeypatch.setattr(google_email, "_request_with_retry", original)
    def denied(operation, arguments, **kwargs):
        if operation == "history.list":
            return {"historyId": "2", "history": [{"messagesAdded": [{"message": {"id": "one"}}]}]}
        return original(operation, arguments, **kwargs)
    monkeypatch.setattr(google_email, "_request_with_retry", denied)
    assert list(google_email.fetch(since="2026-10-10T00:00:00Z", auth_context={},
                                   sync_changes=True, sync_cursor=cursor, **{
                                       **selection, "subjects": [],
                                   })) == []
    assert len(list(google_email.fetch(since="2026-10-10T00:00:00Z", auth_context={},
                                      sync_changes=True, sync_cursor=cursor, **selection))) == 1


@pytest.mark.parametrize("full", [{"id": "wrong"}, {"id": "one", "labelIds": ["TRASH"]}])
def test_gmail_full_identity_and_trash_never_yield(full, monkeypatch, tmp_path):
    _calls, selection = _admission_fetch(monkeypatch, tmp_path)
    original = google_email._request_with_retry
    def request(operation, arguments, **kwargs):
        if arguments.get("format") == "full":
            return full
        return original(operation, arguments, **kwargs)
    monkeypatch.setattr(google_email, "_request_with_retry", request)
    assert list(google_email.fetch(since="2026-10-10T00:00:00Z",
                                   until="2026-10-15T00:00:00Z", auth_context={}, **selection)) == []


def test_message_metadata_uses_metadata_only_and_preserves_provider_identity(monkeypatch):
    service = _service(monkeypatch, {
        "id": "msg-1",
        "threadId": "thread-1",
        "historyId": "7",
        "sizeEstimate": 12,
        "labelIds": ["INBOX"],
        "payload": {"headers": [
            {"name": "From", "value": "Sender <sender@example.invalid>"},
            {"name": "To", "value": "owner@example.invalid"},
        ]},
    })

    result = google_email.message_metadata({}, "msg-1")

    assert result["id"] == "msg-1"
    assert result["thread_id"] == "thread-1"
    assert result["from"] == "Sender <sender@example.invalid>"
    assert result["labels"] == ["INBOX"]
    service.users().messages().get.assert_called_once()
    assert service.users().messages().get.call_args.kwargs["format"] == "metadata"
    assert "raw" not in str(service.users().messages().get.call_args)


def test_raw_message_uses_raw_only_and_rejects_changed_identity(monkeypatch):
    encoded = base64.urlsafe_b64encode(b"synthetic MIME").decode().rstrip("=")
    service = _service(monkeypatch, {"id": "different", "raw": encoded})

    with pytest.raises(ValueError, match="identity changed"):
        google_email.raw_message({}, "msg-1")
    assert service.users().messages().get.call_args.kwargs["format"] == "raw"


def test_list_message_ids_rejects_repeated_continuation_token(monkeypatch):
    service = MagicMock()
    service.users().messages().list().execute.side_effect = [
        {"messages": [{"id": "one"}], "nextPageToken": "same"},
        {"messages": [{"id": "two"}], "nextPageToken": "same"},
    ]
    _mock_service(monkeypatch, service)

    with pytest.raises(ValueError, match="continuation token"):
        google_email.list_message_ids(
            {}, query="from:sender@example.invalid", since="2026-01-01T00:00:00Z", max_results=10
        )


def test_list_message_ids_stops_at_result_bound(monkeypatch):
    service = MagicMock()
    service.users().messages().list().execute.return_value = {
        "messages": [{"id": "one"}, {"id": "two"}],
        "nextPageToken": "unused",
    }
    service.users().getProfile().execute.return_value = {"historyId": "99"}
    service.users().messages().list.reset_mock()
    service.users().getProfile.reset_mock()
    _mock_service(monkeypatch, service)

    listing = google_email.list_message_ids(
        {}, query="from:sender@example.invalid", since="2026-01-01T00:00:00Z", max_results=1
    )

    ids_, cursor = listing
    assert ids_ == ["one"]
    assert cursor is None
    assert listing.complete is False
    assert listing.truncation_reason == "max_results"
    assert service.users().messages().list.call_count == 1


def test_list_message_ids_at_result_bound_is_complete_without_continuation(monkeypatch):
    service = MagicMock()
    service.users().messages().list().execute.return_value = {
        "messages": [{"id": "one"}],
    }
    service.users().getProfile().execute.return_value = {"historyId": "99"}
    _mock_service(monkeypatch, service)

    listing = google_email.list_message_ids(
        {}, query="from:sender@example.invalid", since="2026-01-01T00:00:00Z", max_results=1)

    assert listing.message_ids == ["one"]
    assert listing.complete is True
    assert listing.cursor == "99"
    assert listing.truncation_reason is None


def test_fetch_applies_upper_bound_to_gmail_query(monkeypatch):
    calls = []

    def request(method, params, **_kwargs):
        calls.append((method, params))
        if method == "messages.list":
            return {"messages": []}
        raise AssertionError(method)

    monkeypatch.setattr(google_email, "_request_with_retry", request)
    list(google_email.fetch(
        since="2026-10-10T00:00:00Z",
        until="2026-10-15T00:00:00Z",
        max_results=10,
        auth_context={},
    ))
    query = calls[0][1]["q"]
    assert f"after:{int(google_email.datetime.fromisoformat('2026-10-10T00:00:00+00:00').timestamp())}" in query
    assert f"before:{int(google_email.datetime.fromisoformat('2026-10-15T00:00:00+00:00').timestamp()) + 1}" in query


def test_rl7_gmail_upper_bound_is_inclusive_of_its_own_second(monkeypatch, tmp_path):
    _path, policy = _worker_policy(tmp_path, monkeypatch)
    _frozen_plan(tmp_path, monkeypatch, policy)
    google_email._remember_listing(["edge", "late"])
    selection = policy["connectors"]["gmail"]["fetch"]
    def request(method, params, **_kwargs):
        if method == "getProfile":
            return {"emailAddress": "owner@example.invalid"}
        if method == "messages.list":
            return {"messages": [{"id": "edge"}, {"id": "late"}]}
        stamp = "2026-10-15T00:00:00Z" if params["id"] == "edge" else "2026-10-15T00:00:01Z"
        return {
            "id": params["id"], "labelIds": ["INBOX"], "sizeEstimate": 10,
            "internalDate": str(int(datetime.fromisoformat(stamp.replace("Z", "+00:00")).timestamp() * 1000)),
            "payload": {"headers": [
                {"name": "From", "value": "sender@example.invalid"},
                {"name": "To", "value": "owner@example.invalid"},
            ]},
        }

    monkeypatch.setattr(google_email, "_request_with_retry", request)
    monkeypatch.setattr(
        google_email, "_parse_message",
        lambda msg: {
            "id": msg["id"],
            "date_iso": (
                "2026-10-15T00:00:00Z" if msg["id"] == "edge"
                else "2026-10-15T00:00:01Z"
            ),
        },
    )
    with cc.CoverageCollector(["gmail"]).track("gmail") as observed:
        records = list(google_email.fetch(
            since="2026-10-10T00:00:00Z", until="2026-10-15T00:00:00Z",
            max_results=10, auth_context={}, **{key: selection[key] for key in (
                "admission", "account_ref", "account_scope", "collection", "subjects")},
        ))
    assert [record["id"] for record in records] == ["edge"]
    assert observed.scopes[-1].status == "truncated"


@pytest.mark.parametrize("since,until,reason", [
    ("invalid", "", "lower bound"),
    ("2026-10-10T00:00:00Z", "invalid", "upper bound"),
])
def test_fetch_rejects_unprovable_gmail_bounds(monkeypatch, since, until, reason):
    monkeypatch.setattr(
        google_email, "_request_with_retry",
        lambda *_args, **_kwargs: {"messages": []},
    )
    with pytest.raises(ValueError, match=reason):
        list(google_email.fetch(
            since=since,
            until=until,
            max_results=10,
            auth_context={},
        ))


@pytest.mark.parametrize("since,until", [
    ("2026-10-10T00:00:00", "2026-10-15T00:00:00Z"),
    ("2026-10-10T00:00:00Z", "2026-10-15T00:00:00"),
])
def test_fetch_rejects_timezone_naive_gmail_bounds(since, until):
    with pytest.raises(ValueError, match="bound"):
        list(google_email.fetch(
            since=since,
            until=until,
            max_results=10,
            auth_context={},
        ))


def test_fetch_rejects_naive_gmail_upper_bound(monkeypatch):
    calls = []

    def request(method, params, **_kwargs):
        calls.append((method, params))
        return {"messages": []}

    monkeypatch.setattr(google_email, "_request_with_retry", request)
    with pytest.raises(ValueError, match="upper bound"):
        list(google_email.fetch(
            since="2026-10-10T00:00:00Z",
            until="2026-10-15T00:00:00",
            max_results=10,
            auth_context={},
        ))


def test_fetch_rejects_naive_gmail_before_bound():
    with pytest.raises(ValueError, match="upper bound|timezone"):
        list(google_email.fetch(
            since="2026-10-10T00:00:00Z",
            before="2026-10-15T00:00:00",
            max_results=10,
            auth_context={},
        ))


def test_gmail_coverage_never_uses_history_mode(monkeypatch):
    calls = []

    def request(method, params, **_kwargs):
        calls.append(method)
        return {"messages": []}

    monkeypatch.setattr(google_email, "_request_with_retry", request)
    list(google_email.fetch(
        since="2026-10-10T00:00:00Z",
        until="2026-10-15T00:00:00Z",
        max_results=10,
        auth_context={},
        sync_changes=True,
        sync_cursor="history-token",
    ))
    assert calls == ["messages.list"]


def test_gmail_record_timestamp_comes_from_internal_date():
    record = google_email._parse_message({
        "id": "one",
        "historyId": "2",
        "internalDate": str(
            int(datetime(2026, 10, 12, tzinfo=timezone.utc).timestamp() * 1000)
        ),
        "payload": {
            "headers": [
                {"name": "Subject", "value": "synthetic"},
                {"name": "Date", "value": "Tue, 01 Jan 2030 00:00:00 +0000"},
            ],
        },
    })
    assert record["date_iso"].startswith("2026-10-12T00:00:00")


def test_gmail_capped_listing_reports_explicit_partial_gap(monkeypatch):
    tracker = cc.CoverageCollector(["gmail"])
    with tracker.track("gmail") as observed:
        responses = [
            {"messages": [{"id": "one"}], "nextPageToken": "more"},
            {"id": "one", "internalDate": "1791763200000"},
            {"id": "one", "internalDate": "1791763200000", "payload": {}},
        ]
        monkeypatch.setattr(
            google_email, "_request_with_retry",
            MagicMock(side_effect=responses),
        )
        list(google_email.fetch(
            since="2026-10-10T00:00:00Z",
            until="2026-10-15T00:00:00Z",
            max_results=1,
            auth_context={},
        ))
    assert observed.scopes[-1].status == "truncated"
    assert "gap" in observed.scopes[-1].reason


def test_gmail_rejects_internal_dates_outside_both_bounds(monkeypatch):
    def request(method, params, **_kwargs):
        if method == "messages.list":
            return {"messages": [{"id": "old"}, {"id": "new"}]}
        stamp = "2026-10-09T00:00:00Z" if params["id"] == "old" else "2026-10-16T00:00:00Z"
        return {"id": params["id"], "internalDate": str(int(
            datetime.fromisoformat(stamp.replace("Z", "+00:00")).timestamp() * 1000
        ))}

    monkeypatch.setattr(google_email, "_request_with_retry", request)
    monkeypatch.setattr(
        google_email,
        "_parse_message",
        lambda msg: {
            "id": msg["id"],
            "date_iso": (
                "2026-10-09T00:00:00"
                if msg["id"] == "old"
                else "2026-10-16T00:00:00Z"
            ),
        },
    )
    with cc.CoverageCollector(["gmail"]).track("gmail") as observed:
        records = list(google_email.fetch(
            since="2026-10-10T00:00:00Z",
            until="2026-10-15T00:00:00Z",
            max_results=10,
            auth_context={},
        ))
    assert records == []
    assert observed.scopes[-1].status == "truncated"
    assert "2 failed" in observed.scopes[-1].reason


def test_execute_request_terminates_worker_before_timeout_returns(monkeypatch, tmp_path):
    monkeypatch.setenv("ARTHA_LOCAL_DIR", str(tmp_path))
    command = [
        sys.executable,
        "-c",
        "import os,sys,time; "
        "print(os.getpid(), file=sys.stderr, flush=True); "
        "time.sleep(10)",
    ]
    monkeypatch.setattr(
        google_email, "_request_worker_command", lambda: command, raising=False)
    monkeypatch.setattr(google_email, "GMAIL_REQUEST_TIMEOUT_SECONDS", 1.0)
    started = time.monotonic()
    with pytest.raises(TimeoutError, match="Gmail admission") as raised:
        google_email._invoke_worker("messages.list", {"userId": "me"}, deadline=started + 2.0,
                                    context="synthetic", expected_digest=None)

    assert time.monotonic() - started < 4.0
    timeout = raised.value.__cause__
    assert timeout is not None
    worker_pid = int(bytes(timeout.stderr).strip())
    if os.name == "nt":
        import ctypes

        kernel = ctypes.WinDLL("kernel32", use_last_error=True)
        handle = kernel.OpenProcess(0x00100000, False, worker_pid)
        if handle:
            running = kernel.WaitForSingleObject(handle, 1000) == 0x00000102
            kernel.CloseHandle(handle)
            assert running is False
        else:
            assert ctypes.get_last_error() == 87
    else:
        with pytest.raises(ProcessLookupError):
            os.kill(worker_pid, 0)


def test_execute_request_timeout_reports_worker_without_stderr(monkeypatch, tmp_path):
    monkeypatch.setenv("ARTHA_LOCAL_DIR", str(tmp_path))
    command = [sys.executable, "-c", "import time; time.sleep(10)"]
    monkeypatch.setattr(
        google_email, "_request_worker_command", lambda: command, raising=False
    )
    monkeypatch.setattr(google_email, "GMAIL_REQUEST_TIMEOUT_SECONDS", 0.5)
    started = time.monotonic()
    with pytest.raises(TimeoutError, match="Gmail admission") as raised:
        google_email._invoke_worker("messages.list", {"userId": "me"}, deadline=started + 1,
                                    context="synthetic", expected_digest=None)
    timeout = raised.value.__cause__
    assert timeout.stderr == b""
    assert timeout.pid > 0
    worker_pid = timeout.pid
    if os.name == "nt":
        import ctypes

        kernel = ctypes.WinDLL("kernel32", use_last_error=True)
        handle = kernel.OpenProcess(0x00100000, False, worker_pid)
        if handle:
            running = kernel.WaitForSingleObject(handle, 0) == 0x00000102
            kernel.CloseHandle(handle)
            assert running is False
        else:
            assert ctypes.get_last_error() == 87
    else:
        with pytest.raises(ProcessLookupError):
            os.kill(worker_pid, 0)


def test_bounded_worker_honors_tiny_stderr_limit_without_changing_response():
    from lib.bounded_process import run_bounded

    response = b'{"ok":true,"result":{"ids":[]}}'
    command = [
        sys.executable,
        "-c",
        "import sys; "
        f"sys.stdout.buffer.write({response!r}); sys.stdout.flush(); "
        "sys.stderr.buffer.write(b'tiny-limit-exceeded'); sys.stderr.flush()",
    ]
    completed = run_bounded(
        command,
        timeout=1.5,
        cleanup_grace=1.0,
        stderr_limit=4,
    )
    assert completed.stdout == response
    assert completed.stderr == b"tiny"
    assert len(completed.stderr) == 4
    assert completed.stderr_truncated is True

    control = run_bounded(
        command,
        timeout=1.5,
        cleanup_grace=1.0,
        stderr_limit=128,
    )
    assert control.stdout == response
    assert control.stderr == b"tiny-limit-exceeded"
    assert control.stderr_truncated is False
def test_gmail_provider_retry_after_survives_worker_error():
    from connectors import google_email
    from lib.retry import _retry_after_seconds

    failure = google_email._GmailProviderError(429, "60")
    assert _retry_after_seconds(failure, 10.0) == 60.0
