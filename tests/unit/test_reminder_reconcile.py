"""reminder_create.reconcile: only the provider's presence evidence closes an unknown outcome."""
from __future__ import annotations

import sys
import hashlib
from contextlib import closing
from types import SimpleNamespace

import pytest

from actions import reminder_create as rc  # noqa: E402

SINCE = "2026-10-20T10:00:00Z"


@pytest.fixture
def verified_worker_dispatch(monkeypatch, tmp_path):
    from action_queue import ActionQueue, compute_payload_hash
    from lib import action_policy
    from unit_helpers import designate_action_queue

    local = tmp_path / "local"
    monkeypatch.setenv("ARTHA_LOCAL_DIR", str(local))
    policy_root = tmp_path / "policy"
    (policy_root / "config").mkdir(parents=True)
    policy = policy_root / "config" / "actions.yaml"
    policy.write_text(
        "live_trial: {trial: [reminder_create], held: []}\n"
        "actions: {reminder_create: {enabled: true}}\n",
        encoding="utf-8",
    )
    queue_path = tmp_path / "actions.db"
    with closing(ActionQueue(queue_path)) as queue:
        queue_id = queue.authority_state()["queue_id"]
    designate_action_queue(queue_path, policy_root)

    def mark(item):
        action_policy._mark_dispatch_verified({
            "action_id": item.id, "claim_id": CLAIM_ID,
            "payload_hash": compute_payload_hash(item), "policy_root": str(policy_root),
            "policy_sha256": hashlib.sha256(policy.read_bytes()).hexdigest(),
            "queue_path": str(queue_path), "authority_queue_id": queue_id,
        }, item.action_type)
        return item

    yield mark
    action_policy._VERIFIED_DISPATCH.set(None)


def proposal(title="Call school"):
    return SimpleNamespace(
        id="synthetic-action", action_type="reminder_create", domain="home",
        title=title, description="", parameters={"title": title, "list_name": "Artha"},
    )


ACCOUNT_HASH = hashlib.sha256(b"account-1").hexdigest()
CLAIM_ID = "claim-1"
PAYLOAD_HASH = "a" * 64


def receipt(title="Call school", **overrides):
    data = {
        "claim_id": CLAIM_ID,
        "payload_hash": PAYLOAD_HASH,
        "action_id": "synthetic-action",
        "task_id": "t1",
        "list_id": "L1",
        "title": title,
        "account_id_hash": ACCOUNT_HASH,
    }
    data.update(overrides)
    return data


@pytest.fixture
def provider(monkeypatch):
    state = {"task": None}
    monkeypatch.setattr(rc, "_get_token", lambda: "tok")
    monkeypatch.setattr(rc, "_resolve_account_hash", lambda _t: ACCOUNT_HASH)
    def fake(url, **_kw):
        state["url"] = url
        return state["task"] or {}
    monkeypatch.setattr(rc, "_graph_request", fake)
    return state


def test_exact_durable_task_receipt_confirms_the_effect(provider, verified_worker_dispatch):
    provider["task"] = {"id": "t1", "title": "It's due"}
    result = rc.reconcile(
        verified_worker_dispatch(proposal("It's due")), since=SINCE, receipt=receipt("It's due"),
        claim_id=CLAIM_ID, payload_hash=PAYLOAD_HASH, action_id="synthetic-action",
    )
    assert result.status == "success" and result.data["task_id"] == "t1"
    assert provider["url"].endswith("/lists/L1/tasks/t1")


def test_missing_or_unrelated_result_stays_unknown(provider, verified_worker_dispatch):
    assert rc.reconcile(
        verified_worker_dispatch(proposal()), since=SINCE, claim_id=CLAIM_ID,
        payload_hash=PAYLOAD_HASH, action_id="synthetic-action",
    ).status == "unknown"
    provider["task"] = {"id": "other", "title": proposal().parameters["title"]}
    result = rc.reconcile(
        verified_worker_dispatch(proposal()), since=SINCE, receipt=receipt(),
        claim_id=CLAIM_ID, payload_hash=PAYLOAD_HASH, action_id="synthetic-action",
    )
    assert result.status == "unknown" and "does not match" in result.message


def test_incomplete_receipt_and_changed_account_stay_unknown(provider, monkeypatch, verified_worker_dispatch):
    assert rc.reconcile(
        verified_worker_dispatch(proposal()), since=SINCE, receipt=[],
        claim_id=CLAIM_ID, payload_hash=PAYLOAD_HASH, action_id="synthetic-action",
    ).status == "unknown"
    assert rc.reconcile(
        verified_worker_dispatch(proposal()), since=SINCE, receipt={},
        claim_id=CLAIM_ID, payload_hash=PAYLOAD_HASH, action_id="synthetic-action",
    ).status == "unknown"
    monkeypatch.setattr(rc, "_resolve_account_hash", lambda _token: "changed")
    result = rc.reconcile(
        verified_worker_dispatch(proposal()), since=SINCE, receipt=receipt(),
        claim_id=CLAIM_ID, payload_hash=PAYLOAD_HASH, action_id="synthetic-action",
    )
    assert result.status == "unknown" and "ValueError" in result.message


def test_a_failed_lookup_is_not_evidence(monkeypatch, verified_worker_dispatch):
    def boom():
        raise RuntimeError("token expired")
    monkeypatch.setattr(rc, "_get_token", boom)
    result = rc.reconcile(
        verified_worker_dispatch(proposal()), since=SINCE, receipt=receipt(),
        claim_id=CLAIM_ID, payload_hash=PAYLOAD_HASH, action_id="synthetic-action",
    )
    assert result.status == "unknown" and "RuntimeError" in result.message


@pytest.mark.parametrize(
    ("field", "value"),
    [("claim_id", "other-claim"), ("payload_hash", "b" * 64), ("action_id", "other-action")],
)
def test_receipt_binding_mismatch_refuses_provider_query(monkeypatch, field, value, verified_worker_dispatch):
    calls = []
    monkeypatch.setattr(rc, "_get_token", lambda: calls.append("token") or "token")
    bound = dict(zip(("claim_id", "payload_hash", "action_id"), (
        CLAIM_ID, PAYLOAD_HASH, "synthetic-action",
    )))
    bound[field] = value
    result = rc.reconcile(
        verified_worker_dispatch(proposal()), since=SINCE, receipt=receipt(),
        claim_id=bound["claim_id"], payload_hash=bound["payload_hash"], action_id=bound["action_id"],
    )
    assert result.status == "unknown"
    assert "binding" in result.message.lower()
    assert calls == []


def test_execute_records_exact_account_and_task_receipt(monkeypatch, verified_worker_dispatch):
    monkeypatch.setattr(rc, "_get_token", lambda: "token")
    monkeypatch.setattr(rc, "_resolve_account_hash", lambda _token: ACCOUNT_HASH)
    monkeypatch.setattr(rc, "_resolve_list_id", lambda _token, _name: "L1")
    monkeypatch.setattr(rc, "_graph_request", lambda *_args, **_kwargs: {"id": "t1"})
    result = rc.execute(verified_worker_dispatch(proposal("Exact task")))
    assert result.status == "success"
    assert result.data["task_id"] == "t1"
    assert result.data["account_id_hash"] == ACCOUNT_HASH


def test_account_identity_requires_a_provider_identifier(monkeypatch):
    monkeypatch.setattr(rc, "_graph_request", lambda *_args, **_kwargs: {})
    with pytest.raises(RuntimeError, match="account identifier"):
        rc._resolve_account_hash("token")
    monkeypatch.setattr(rc, "_graph_request", lambda *_args, **_kwargs: {"id": "account-1"})
    assert rc._resolve_account_hash("token") == ACCOUNT_HASH


def test_list_resolution_requires_one_exact_existing_list(monkeypatch):
    monkeypatch.setattr(rc, "_graph_request", lambda *_args, **_kwargs: {
        "value": [
            {"id": "one", "displayName": "Artha"},
            {"id": "two", "displayName": "Artha"},
        ],
    })
    with pytest.raises(ValueError, match="unambiguous"):
        rc._resolve_list_id("token", "Artha")


def test_token_comes_from_the_refreshing_loader_and_fails_loudly(monkeypatch):
    import types
    fake_auth = types.SimpleNamespace(load_msgraph_token=lambda: {"access_token": "fresh"})
    monkeypatch.setitem(sys.modules, "lib.auth", fake_auth)
    assert rc._get_token() == "fresh"
    monkeypatch.setitem(sys.modules, "lib.auth", types.SimpleNamespace(load_msgraph_token=lambda: {}))
    with pytest.raises(RuntimeError, match="setup_msgraph_oauth"):
        rc._get_token()


@pytest.mark.parametrize("destination", [
    "https://evil.example/v1.0/me/todo/lists",
    "http://graph.microsoft.com/v1.0/me/todo/lists",
    "https://graph.microsoft.com.evil.example/v1.0/me/todo/lists",
    "https://graph.microsoft.com/v1.0/me/drive",
])
def test_graph_credentials_never_attach_to_unapproved_destination(monkeypatch, destination):
    opener = SimpleNamespace(open=lambda *_args, **_kwargs: pytest.fail("request reached opener"))
    monkeypatch.setattr(rc.urllib.request, "build_opener", lambda *_args: opener)
    with pytest.raises(ValueError, match="Graph destination"):
        rc._graph_request(destination, access_token="synthetic-token")


def test_graph_request_refuses_redirects_before_reusing_authorization():
    handler = rc._NoGraphRedirect()
    assert handler.redirect_request(
        SimpleNamespace(), SimpleNamespace(), 302, "Found", {}, "https://evil.example/receive",
    ) is None


def test_approved_graph_url_uses_one_bounded_nonredirecting_opener(monkeypatch):
    class Response:
        def __enter__(self):
            return self

        def __exit__(self, *_args):
            return False

        def read(self):
            return b'{"value": []}'

    class Opener:
        def open(self, request, *, timeout):
            assert request.full_url == f"{rc._GRAPH_TODO_BASE}?$top=10"
            assert request.get_header("Authorization") == "Bearer synthetic-token"
            assert timeout == 15
            return Response()

    monkeypatch.setattr(rc.urllib.request, "build_opener",
                        lambda handler: Opener() if isinstance(handler, rc._NoGraphRedirect) else None)
    assert rc._graph_request(f"{rc._GRAPH_TODO_BASE}?$top=10",
                             access_token="synthetic-token") == {"value": []}
