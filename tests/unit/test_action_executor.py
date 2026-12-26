"""
tests/unit/test_action_executor.py — Integration tests for ActionExecutor.

Tests the core execution engine: propose, approve, reject, defer, undo,
history, health checks, and PII firewall integration.

"""
import uuid
import dataclasses
import base64
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest


import action_executor
from action_executor import ActionExecutor
from actions.base import ActionProposal, ActionResult
from action_queue import compute_payload_hash
from catchup_core.session_lock import SessionBusy
from unit_helpers import designate_action_queue


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------

@pytest.fixture
def artha_dir(tmp_path):
    """Create a minimal Artha directory structure for executor testing."""
    (tmp_path / "state").mkdir()
    (tmp_path / "config").mkdir()
    (tmp_path / "state" / "audit.md").write_text("# Audit Log\n")

    # Minimal health-check.md with autonomy block
    (tmp_path / "state" / "health-check.md").write_text(
        "# Health Check\n\n"
        "## Autonomy State\n\n"
        "```yaml\n"
        "autonomy:\n"
        "  trust_level: 1\n"
        "  days_at_level: 10\n"
        "  acceptance_rate_90d: 0.85\n"
        "  critical_false_positives: 0\n"
        "  pre_approved_categories: []\n"
        "```\n"
    )

    # Minimal actions.yaml — dict-keyed format matching real config/actions.yaml
    (tmp_path / "config" / "actions.yaml").write_text(
        "schema_version: '2.0'\nlive_trial:\n"
        "  trial: [email_send, reminder_create]\n  held: []\nactions:\n"
        "  email_send:\n"
        "    enabled: true\n"
        "    friction: standard\n"
        "    min_trust: 1\n"
        "    sensitivity: standard\n"
        "    autonomy_floor: true\n"
        "    timeout_sec: 60\n"
        "    reversible: true\n"
        "    undo_window_sec: 30\n"
        "    rate_limit:\n"
        "      max_per_hour: 10\n"
        "      max_per_day: 20\n"
        "  reminder_create:\n"
        "    enabled: true\n"
        "    friction: low\n"
        "    min_trust: 0\n"
        "    sensitivity: standard\n"
        "    autonomy_floor: false\n"
        "    timeout_sec: 30\n"
        "    reversible: false\n"
        "    undo_window_sec:\n"
        "    rate_limit:\n"
        "      max_per_hour: 20\n"
        "      max_per_day: 50\n"
    )

    return tmp_path


@pytest.fixture
def executor(artha_dir, monkeypatch):
    local = artha_dir / "machine-local"
    monkeypatch.setenv("ARTHA_LOCAL_DIR", str(local))
    monkeypatch.setenv("ARTHA_ACTION_DESIGNATION", str(local / "action-dispatch-designation.json"))
    item = ActionExecutor(artha_dir)
    designate_action_queue(item.queue._db_path, artha_dir)  # noqa: SLF001
    return item


def test_checkpoint_fence_refuses_dispatch_without_claiming_the_action(executor):
    from catchup_core.session_lock import session_lock
    proposal = _make_proposal()
    executor.queue.propose(proposal)
    with session_lock(executor.queue._db_path.parent / 'installation.lock'):
        result = executor.approve(proposal.id, 'owner')
    assert result.status == 'failure' and 'checkpoint' in result.message
    assert executor.queue.get_raw(proposal.id)['status'] == 'pending'


def test_high_sensitivity_reminder_saves_verified_result_with_public_key(
    executor, monkeypatch
):
    from dataclasses import replace

    item = replace(
        _make_proposal(
            action_type="reminder_create", sensitivity="high",
            parameters={"title": "Synthetic sensitive reminder"},
        ),
        reversible=False,
        undo_window_sec=None,
    )
    encrypted = []
    monkeypatch.setattr(executor, "_get_pubkey", lambda: "synthetic-public-key")
    monkeypatch.setattr(executor, "_get_privkey", lambda: "synthetic-private-key")
    def encrypt(value, pubkey):
        encrypted.append((value, pubkey))
        return "age1:" + base64.b64encode(value.encode()).decode()
    monkeypatch.setattr(
        "action_queue._encrypt_field",
        encrypt,
    )
    monkeypatch.setattr(
        "action_queue._decrypt_field",
        lambda value, privkey: (
            base64.b64decode(value[5:]).decode() if value.startswith("age1:") else value
        ),
    )
    handler = MagicMock()
    handler.validate.return_value = (True, "")
    handler.execute.return_value = ActionResult(
        "success", "Synthetic reminder receipt",
        {"task_id": "task-high", "list_id": "list-high", "account_id_hash": "account"},
        False, None,
    )
    monkeypatch.setattr(executor, "_get_handler", lambda _kind: handler)
    executor.queue.propose(item, pubkey=executor._get_pubkey())
    reviewed = compute_payload_hash(executor.get_action(item.id))
    executor.queue.mark_preview_shown(item.id, "owner", payload_hash=reviewed)
    result = executor.approve(item.id, "owner", reviewed_payload_hash=reviewed)
    assert result.status == "success", result
    assert executor.queue.get_raw(item.id)["result_data"].startswith("age1:")
    assert encrypted[-1][1] == "synthetic-public-key"


def test_high_sensitivity_reminder_real_worker_with_fake_transport(
    executor, monkeypatch
):
    import json
    import subprocess
    import sys
    import time
    from dataclasses import replace
    from pathlib import Path

    from actions import reminder_create
    from connectors import bounded_process
    from lib import action_credentials, action_process

    item = replace(
        _make_proposal(
            action_type="reminder_create", sensitivity="high",
            parameters={"title": "Synthetic worker reminder", "list_name": "Synthetic"},
        ),
        reversible=False,
        undo_window_sec=None,
    )
    monkeypatch.setattr(executor, "_get_pubkey", lambda: "synthetic-public-key")
    monkeypatch.setattr(executor, "_get_privkey", lambda: "synthetic-private-key")
    monkeypatch.setattr(executor, "_get_handler", lambda _kind: reminder_create)

    def encrypt(value, pubkey):
        assert pubkey == "synthetic-public-key"
        return "age1:" + base64.b64encode(value.encode()).decode()

    monkeypatch.setattr("action_queue._encrypt_field", encrypt)
    monkeypatch.setattr(
        "action_queue._decrypt_field",
        lambda value, key: base64.b64decode(value[5:]).decode()
        if value.startswith("age1:") else value,
    )
    monkeypatch.setattr(
        action_process, "_resolve_receipt_encryptor",
        lambda *_args: Path("C:\\synthetic\\age.exe"),
    )

    def credentials(module, proposal, timeout, *, operation="execute", since=""):
        now = time.time()
        return {
            "schema": "artha.action-credentials.v1", "module": module,
            "payload_hash": compute_payload_hash(proposal), "operation": operation,
            "since": since, "nonce": "b" * 32, "issued_at": now,
            "expires_at": now + timeout + 2,
            "records": {
                "msgraph.personal": {
                    "access_token": "synthetic-token",
                    "expiry": "2999-01-01T00:00:00+00:00",
                },
            },
            "api_keys": {},
        }

    monkeypatch.setattr(action_credentials, "prepare", credentials)
    bootstrap = r'''
import sys
sys.path.insert(0,sys.argv[1])
from actions import reminder_create
def fake(url, *, method="GET", body=None, access_token=""):
    if url.startswith("https://graph.microsoft.com/v1.0/me?$select=id"):
        return {"id":"synthetic-account"}
    if method=="GET":
        return {"value":[{"id":"list-1","displayName":"Synthetic"}]}
    if method=="POST":
        return {"id":"task-high"}
    raise AssertionError("unexpected transport")
reminder_create._graph_request=fake
from lib import action_process
action_process._encrypt_receipt=lambda value,pubkey,age_bin: "age1:synthetic-receipt"
action_process._worker()
'''

    def bounded(command, **kwargs):
        done = subprocess.run(
            [sys.executable, "-c", bootstrap, str(action_process._SCRIPTS)],
            input=kwargs["input"], capture_output=True,
            env=kwargs["env"], cwd=kwargs["cwd"], timeout=kwargs["timeout"], check=False,
        )
        return bounded_process.BoundedProcessResult(
            done.returncode, done.stdout, done.stderr, False, False
        )

    monkeypatch.setattr(bounded_process, "run_bounded", bounded)
    executor.queue.propose(item, pubkey=executor._get_pubkey())
    reviewed = compute_payload_hash(executor.get_action(item.id))
    executor.queue.mark_preview_shown(item.id, "owner", payload_hash=reviewed)
    result = executor.approve(item.id, "owner", reviewed_payload_hash=reviewed)
    assert result.status == "success", result
    row = executor.queue.get_raw(item.id)
    assert row["result_data"].startswith("age1:")
    assert json.loads(base64.b64decode(row["result_data"][5:]))["task_id"] == "task-high"


def test_environment_capability_failure_keeps_execution_read_only(artha_dir):
    with patch("detect_environment.detect", side_effect=RuntimeError("capability probe failed")):
        guarded = ActionExecutor(artha_dir)
    try:
        assert guarded._read_only is True  # noqa: SLF001
        guarded.queue.propose(_make_proposal())
        assert guarded.approve(next(iter(guarded.pending())).id, "owner").status == "failure"
    finally:
        guarded.close()


def _make_proposal(
    action_type: str = "email_send",
    domain: str = "test",
    title: str = "Test action",
    sensitivity: str = "standard",
    min_trust: int = 1,
    parameters: dict | None = None,
) -> ActionProposal:
    return ActionProposal(
        id=str(uuid.uuid4()),
        action_type=action_type,
        domain=domain,
        title=title,
        description="Test",
        parameters=parameters or {"to": "test@example.com", "subject": "Hi", "body": "Hello"},
        friction="standard",
        min_trust=min_trust,
        sensitivity=sensitivity,
        reversible=True,
        undo_window_sec=30,
        expires_at=None,
        source_step="12.5",
        source_skill="test",
        linked_oi=None,
    )


def _review(executor, proposal, viewer="user:test"):
    rendered_hash = compute_payload_hash(executor.get_action(proposal.id))
    executor.queue.mark_preview_shown(proposal.id, shown_by=viewer, payload_hash=rendered_hash)
    return rendered_hash


# ---------------------------------------------------------------------------
# Propose tests
# ---------------------------------------------------------------------------

class TestPropose:
    def test_propose_creates_pending(self, executor):
        with patch.object(executor, "_get_handler") as mock_handler:
            mock_h = MagicMock()
            mock_h.validate.return_value = (True, "")
            mock_handler.return_value = mock_h

            proposal = executor.propose(
                action_type="email_send",
                domain="test",
                title="Send test email",
                parameters={"to": "a@sender-1.example.com", "subject": "Hi", "body": "Hello"},
            )

        assert proposal.action_type == "email_send"
        assert proposal.id is not None
        # Verify it's in the queue
        pending = executor.pending()
        ids = [p.id for p in pending]
        assert proposal.id in ids

    def test_propose_validation_failure_raises(self, executor):
        with patch.object(executor, "_get_handler") as mock_handler:
            mock_h = MagicMock()
            mock_h.validate.return_value = (False, "Missing required field 'to'")
            mock_handler.return_value = mock_h

            with pytest.raises(ValueError, match="Handler validation failed"):
                executor.propose(
                    action_type="email_send",
                    domain="test",
                    title="Bad action",
                    parameters={"subject": "Hi"},  # missing 'to'
                )

    def test_propose_requires_non_empty_title(self, executor):
        with pytest.raises(ValueError, match=r"Invalid\ proposal:\ proposal\.title\ is\ required"):
            executor.propose(
                action_type="email_send",
                domain="test",
                title="",
                parameters={},
            )


# ---------------------------------------------------------------------------
# Approve + execute tests
# ---------------------------------------------------------------------------

class TestApprove:
    def test_held_encrypted_todo_sync_does_not_fetch_key_or_decrypt(
        self, executor, monkeypatch
    ):
        proposal = _make_proposal(
            action_type="todo_sync", parameters={"mode": "push"}
        )
        executor.queue.propose(proposal)
        with executor.queue._conn:  # noqa: SLF001
            executor.queue._conn.execute(  # noqa: SLF001
                "UPDATE actions SET sensitivity='high',parameters='age1:sealed' WHERE id=?",
                (proposal.id,),
            )
        monkeypatch.setattr(
            executor, "_get_privkey",
            lambda: pytest.fail("held action fetched a decryption key"),
        )
        monkeypatch.setattr(
            action_executor, "load_dispatch_policy",
            lambda *_args: SimpleNamespace(
                held=frozenset({"todo_sync"}), trial=frozenset({"todo_sync"})
            ),
        )

        result = executor.approve(proposal.id, "user:test")

        assert result.status == "failure"
        assert result.message == "TODO_SYNC_HELD"

    @pytest.mark.parametrize(
        "failure",
        [SessionBusy, RuntimeError],
    )
    def test_todo_sync_pre_fence_installation_failure_returns_refusal(
        self, executor, monkeypatch, failure
    ):
        proposal = _make_proposal(
            action_type="todo_sync", parameters={"mode": "push"}
        )
        executor.queue.propose(proposal)
        monkeypatch.setattr(
            action_executor,
            "load_dispatch_policy",
            lambda *_args: (_ for _ in ()).throw(failure("restored")),
        )

        result = executor.approve(proposal.id, "user:test")

        assert result.status == "failure"
        assert "recovery or checkpoint" in result.message.lower()
        assert executor.queue.get_raw(proposal.id)["status"] == "pending"

    @pytest.mark.parametrize(("held","trial"), [(["todo_sync"],["todo_sync"]), ([],[])])
    def test_todo_sync_refuses_before_queue_fence_or_launch(
        self, executor, monkeypatch, held, trial
    ):
        import yaml

        path = executor._artha_dir / "config" / "actions.yaml"  # noqa: SLF001
        document = yaml.safe_load(path.read_text())
        document["live_trial"] = {"held": held, "trial": trial}
        document["actions"]["todo_sync"] = {
            "enabled": True,
            "preview_required": True,
            "timeout_sec": 30,
            "rate_limit": {"max_per_hour": 10, "max_per_day": 50},
        }
        path.write_text(yaml.safe_dump(document, sort_keys=False))
        proposal = dataclasses.replace(
            _make_proposal(action_type="todo_sync", parameters={"mode": "push"}),
            friction="low",
        )
        executor.queue.propose(proposal)
        before = executor.queue.get_raw(proposal.id)
        monkeypatch.setattr(
            executor.queue,
            "_mutation_fence",
            lambda: pytest.fail("todo_sync acquired the queue mutation fence"),
        )
        monkeypatch.setattr(
            action_executor,
            "_execute_with_timeout",
            lambda *_args, **_kwargs: pytest.fail("todo_sync launched a process"),
        )

        result = executor.approve(proposal.id, "user:test")

        assert result.status == "failure"
        assert "TODO_SYNC_HELD" in result.message
        assert executor.queue.get_raw(proposal.id) == before

    def test_todo_sync_refuses_real_malformed_policy_before_fence(
        self, executor, monkeypatch
    ):
        (executor._artha_dir / "config" / "actions.yaml").write_text(  # noqa: SLF001
            "live_trial: [malformed\n", encoding="utf-8"
        )
        proposal = _make_proposal(
            action_type="todo_sync", parameters={"mode": "push"}
        )
        executor.queue.propose(proposal)
        monkeypatch.setattr(
            executor.queue,
            "_mutation_fence",
            lambda: pytest.fail("malformed policy acquired the queue fence"),
        )

        result = executor.approve(proposal.id, "user:test")

        assert result.status == "failure"
        assert "TODO_SYNC_HELD" in result.message
        assert executor.queue.get_raw(proposal.id)["status"] == "pending"

    def test_todo_sync_rechecks_trial_membership_inside_fence(
        self, executor, monkeypatch
    ):
        proposal = _make_proposal(
            action_type="todo_sync", parameters={"mode": "push"}
        )
        executor.queue.propose(proposal)
        allowed = SimpleNamespace(
            held=frozenset(),
            trial=frozenset({"todo_sync"}),
            config={"enabled": True},
            root=str(executor._artha_dir),  # noqa: SLF001
            sha256="synthetic",
            handoff=frozenset(),
        )
        denied = SimpleNamespace(
            held=frozenset(),
            trial=frozenset(),
            config={"enabled": True},
            root=str(executor._artha_dir),  # noqa: SLF001
            sha256="synthetic",
            handoff=frozenset(),
        )
        policies = iter((allowed, denied))
        monkeypatch.setattr(
            action_executor, "load_dispatch_policy", lambda *_args: next(policies)
        )

        result = executor.approve(proposal.id, "user:test")

        assert result.status == "failure"
        assert "TODO_SYNC_HELD" in result.message
        assert executor.queue.get_raw(proposal.id)["status"] == "pending"

    def test_approve_calls_handler_execute(self, executor):
        with patch.object(executor, "_get_handler") as mock_get:
            mock_h = MagicMock()
            mock_h.validate.return_value = (True, "")
            mock_h.execute.return_value = ActionResult(
                status="success",
                message="Email sent",
                data={"message_id": "msg123"},
                reversible=True,
                reverse_action=None,
            )
            mock_get.return_value = mock_h

            proposal = executor.propose(
                action_type="email_send",
                domain="test",
                title="Send email",
                parameters={"to": "a@sender-1.example.com", "subject": "Hi", "body": "Hello"},
            )

        # Reset mock after propose
        with patch.object(executor, "_get_handler") as mock_get2:
            mock_h2 = MagicMock()
            mock_h2.execute.return_value = ActionResult(
                status="success",
                message="Email sent",
                data={"message_id": "msg123"},
                reversible=True,
                reverse_action=None,
            )
            mock_get2.return_value = mock_h2

            result = executor.approve(proposal.id, approved_by="user:test", reviewed_payload_hash=_review(executor, proposal))

        assert result.status == "success"
        assert "sent" in result.message.lower()

    def test_approve_unknown_id_returns_failure(self, executor):
        result = executor.approve("nonexistent-id", approved_by="user:test")
        assert result.status == "failure"
        assert "not found" in result.message.lower()

    def test_approve_autonomy_floor_auto_blocked(self, executor):
        """autonomy_floor=True actions must block auto: approvers."""
        with patch.object(executor, "_get_handler") as mock_get:
            mock_h = MagicMock()
            mock_h.validate.return_value = (True, "")
            mock_get.return_value = mock_h

            proposal = executor.propose(
                action_type="email_send",
                domain="test",
                title="Auto email",
                parameters={"to": "a@sender-1.example.com", "subject": "Hi", "body": "Hello"},
            )

        result = executor.approve(proposal.id, approved_by="auto:L2", reviewed_payload_hash=_review(executor, proposal))
        # auto: approver should be blocked for autonomy_floor actions
        assert result.status == "failure"
        assert "autonomy" in result.message.lower() or "floor" in result.message.lower()

    def test_composed_content_action_requires_preview_before_approve(self, executor):
        with patch.object(executor, "_get_handler") as mock_get:
            mock_h = MagicMock()
            mock_h.validate.return_value = (True, "")
            mock_h.execute.return_value = ActionResult(
                status="success",
                message="Email sent",
                data={"message_id": "msg123"},
                reversible=True,
                reverse_action=None,
            )
            mock_get.return_value = mock_h

            proposal = _make_proposal(
                action_type="email_send",
                title="Preview gated email",
                parameters={"to": "a@sender-1.example.com", "subject": "Hi", "body": "Hello"},
            )
            action_id = executor.propose_direct(proposal)

            blocked = executor.approve(action_id, approved_by="user:test")
            assert blocked.status == "failure"
            assert "preview required" in blocked.message.lower()

            reviewed = _review(executor, proposal)
            allowed = executor.approve(action_id, approved_by="user:test", reviewed_payload_hash=reviewed)
            assert allowed.status == "success"

    def test_ambiguous_provider_result_is_persisted_as_unknown(self, executor):
        handler = MagicMock()
        handler.validate.return_value = (True, "")
        handler.execute.return_value = ActionResult(
            status="unknown",
            message="Provider response was lost; reconcile before retrying.",
            data={"exception": "TimeoutError"},
            reversible=False,
            reverse_action=None,
        )
        with patch.object(executor, "_get_handler", return_value=handler):
            proposal = executor.propose(
                action_type="email_send",
                domain="test",
                title="Ambiguous email",
                parameters={"to": "a@sender-1.example.com", "subject": "Hi", "body": "Hello"},
            )
            reviewed = _review(executor, proposal)
            result = executor.approve(
                proposal.id, approved_by="user:test", reviewed_payload_hash=reviewed
            )

        assert result.status == "unknown"
        row = executor.queue.get_raw(proposal.id)
        assert row["status"] == "unknown"
        assert row["result_status"] == "unknown"

    def test_result_persistence_failure_recovers_dispatched_action_to_unknown(
        self, executor, monkeypatch
    ):
        handler = MagicMock()
        handler.validate.return_value = (True, "")
        handler.execute.return_value = ActionResult(
            status="success",
            message="Synthetic provider success",
            data={"message_id": "synthetic-message"},
            reversible=False,
            reverse_action=None,
        )

        with patch.object(executor, "_get_handler", return_value=handler):
            proposal = executor.propose(
                action_type="email_send",
                domain="test",
                title="Synthetic email",
                parameters={"to": "a@sender-1.example.com", "subject": "Hi", "body": "Hello"},
            )
            reviewed = _review(executor, proposal)
            monkeypatch.setattr(
                executor.queue,
                "record_result",
                lambda *_args, **_kwargs: (_ for _ in ()).throw(
                    RuntimeError("synthetic result persistence failure")
                ),
            )
            result = executor.approve(
                proposal.id, approved_by="user:test", reviewed_payload_hash=reviewed
            )

        assert result.status == "unknown"
        row = executor.queue.get_raw(proposal.id)
        assert row["status"] == "unknown"
        assert row["result_status"] == "unknown"
        assert "reconcile" in (row["result_message"] or "").lower()
        assert executor.queue.find_live_duplicate(proposal) is not None


# ---------------------------------------------------------------------------
# Reject & Defer tests
# ---------------------------------------------------------------------------

class TestRejectDefer:
    def test_reject_moves_to_rejected(self, executor):
        with patch.object(executor, "_get_handler") as mock_get:
            mock_h = MagicMock()
            mock_h.validate.return_value = (True, "")
            mock_get.return_value = mock_h

            proposal = executor.propose(
                action_type="reminder_create",
                domain="test",
                title="Create reminder",
                parameters={"title": "Doctor appointment"},
            )

        executor.reject(proposal.id, reason="not needed")
        row = executor._queue.get_raw(proposal.id)
        assert row["status"] == "rejected"

    def test_reject_records_feedback_reason(self, executor):
        with patch.object(executor, "_get_handler") as mock_get:
            mock_h = MagicMock()
            mock_h.validate.return_value = (True, "")
            mock_get.return_value = mock_h

            proposal = executor.propose(
                action_type="reminder_create",
                domain="test",
                title="Create reminder",
                parameters={"title": "Doctor appointment"},
            )

        executor.reject(proposal.id, reason="not useful")
        row = executor._queue._conn.execute(  # noqa: SLF001 - test-only DB inspection
            "SELECT feedback FROM trust_metrics ORDER BY proposed_at DESC LIMIT 1"
        ).fetchone()
        assert row["feedback"] == "not useful"

    def test_defer_moves_to_deferred(self, executor):
        with patch.object(executor, "_get_handler") as mock_get:
            mock_h = MagicMock()
            mock_h.validate.return_value = (True, "")
            mock_get.return_value = mock_h

            proposal = executor.propose(
                action_type="reminder_create",
                domain="test",
                title="Create reminder",
                parameters={"title": "Doctor appointment"},
            )

        executor.defer(proposal.id, until="+24h")
        row = executor._queue.get_raw(proposal.id)
        assert row["status"] == "deferred"


# ---------------------------------------------------------------------------
# History & pending
# ---------------------------------------------------------------------------

class TestHistory:
    def test_pending_empty_initially(self, executor):
        assert executor.pending() == []

    def test_history_returns_list(self, executor):
        history = executor.history()
        assert isinstance(history, list)


# ---------------------------------------------------------------------------
# Proposal quality gate
# ---------------------------------------------------------------------------

class TestProposalQualityGate:
    def test_empty_instruction_sheet_rejected_before_enqueue(self, executor):
        proposal = _make_proposal(
            action_type="instruction_sheet",
            domain="goals",
            title="Generate guide: empty",
            min_trust=0,
            parameters={"task": "Empty", "service": "Test", "context": {}},
        )

        with pytest.raises(ValueError, match="instruction_sheet_empty_context"):
            executor.propose_direct(proposal)

        assert executor.pending() == []

    def test_notes_only_instruction_sheet_rejected_before_enqueue(self, executor):
        proposal = _make_proposal(
            action_type="instruction_sheet",
            domain="social",
            title="Generate guide: notes only",
            min_trust=0,
            parameters={
                "task": "Content Moment",
                "service": "Social",
                "context": {"description": "", "steps": [], "notes": ["Signal detected"]},
            },
        )

        with pytest.raises(ValueError, match="instruction_sheet_empty_context"):
            executor.propose_direct(proposal)

        assert executor.pending() == []

    def test_low_quality_pending_sweep_expires_legacy_proposal(self, executor):
        proposal = _make_proposal(
            action_type="instruction_sheet",
            domain="social",
            title="Generate guide: legacy notes only",
            min_trust=0,
            parameters={
                "task": "Content Moment",
                "service": "Social",
                "context": {"description": "", "steps": [], "notes": ["Signal detected"]},
            },
        )
        executor._queue.propose(proposal)  # noqa: SLF001 - bypass gate to model legacy data

        assert executor.expire_low_quality_pending() == 1
        assert executor._queue.get_raw(proposal.id)["status"] == "expired"  # noqa: SLF001

    def test_low_quality_pending_sweep_releases_queue_idempotency_hold(self, executor, artha_dir):
        proposal = _make_proposal(
            action_type="instruction_sheet",
            domain="social",
            title="Generate guide: legacy notes only",
            min_trust=0,
            parameters={
                "task": "Content Moment",
                "service": "Social",
                "context": {"description": "", "steps": [], "notes": ["Signal detected"]},
            },
        )
        executor._queue.propose(proposal)  # noqa: SLF001 - bypass gate to model legacy data

        assert executor.expire_low_quality_pending() == 1
        assert executor._queue.find_live_duplicate(proposal) is None  # noqa: SLF001

    def test_low_quality_sweep_releases_existing_expired_queue_hold(self, executor, artha_dir):
        proposal = _make_proposal(
            action_type="instruction_sheet",
            domain="social",
            title="Generate guide: already expired notes only",
            min_trust=0,
            parameters={
                "task": "Content Moment",
                "service": "Social",
                "context": {"description": "", "steps": [], "notes": ["Signal detected"]},
            },
        )
        executor._queue.propose(proposal)  # noqa: SLF001 - bypass gate to model legacy data
        executor._queue.transition(proposal.id, "expired", actor="system:expiry")  # noqa: SLF001

        assert executor.expire_low_quality_pending() == 0
        assert executor._queue.find_live_duplicate(proposal) is None  # noqa: SLF001

    def test_failed_direct_enqueue_releases_idempotency_reservation(self, executor, artha_dir):
        from lib.idempotency import CompositeKey, IdempotencyStore

        proposal = _make_proposal(
            action_type="instruction_sheet",
            domain="social",
            title="Generate guide: enqueue failure",
            min_trust=0,
            parameters={
                "task": "Content Moment",
                "service": "Social",
                "context": {"description": "Useful plan", "steps": ["Review it"]},
                "signal_type": "content_moment_missed",
            },
        )
        key = CompositeKey.compute(
            "social",
            proposal.title.strip().lower()[:80],
            proposal.action_type,
            signal_type="content_moment_missed",
        )
        store = IdempotencyStore(artha_dir / "state" / "idempotency_keys.json")

        with patch.object(executor._queue, "propose", side_effect=ValueError("queue duplicate")):  # noqa: SLF001
            with pytest.raises(ValueError, match="queue duplicate"):
                executor.propose_direct(proposal)

        assert store.check_or_reserve(key, proposal.action_type) == "ok"

    def test_direct_enqueue_recovers_orphan_pending_idempotency_key(self, executor, artha_dir):
        from lib.idempotency import CompositeKey, IdempotencyStore

        proposal = _make_proposal(
            action_type="instruction_sheet",
            domain="social",
            title="Generate guide: orphan idempotency",
            min_trust=0,
            parameters={
                "task": "Content Moment",
                "service": "Social",
                "context": {"description": "Useful plan", "steps": ["Review it"]},
                "signal_type": "content_moment_missed",
            },
        )
        key = CompositeKey.compute(
            "social",
            proposal.title.strip().lower()[:80],
            proposal.action_type,
            signal_type="content_moment_missed",
        )
        store = IdempotencyStore(artha_dir / "state" / "idempotency_keys.json")
        assert store.check_or_reserve(key, proposal.action_type) == "ok"

        executor.propose_direct(proposal)

        assert executor._queue.get_raw(proposal.id)["status"] == "pending"  # noqa: SLF001

    def test_stale_delivery_reminder_rejected_before_enqueue(self, executor):
        past = datetime.now(timezone.utc) - timedelta(days=1)
        title = f"Carrier Expected Delivery on {past.strftime('%A, %B %d, %Y')} arriving"
        proposal = _make_proposal(
            action_type="reminder_create",
            domain="shopping",
            title=f"Create reminder: {title}",
            min_trust=0,
            parameters={"title": title, "due_date": "", "body": ""},
        )

        with pytest.raises(ValueError, match="stale_delivery_reminder"):
            executor.propose_direct(proposal)

        assert executor.pending() == []


# ---------------------------------------------------------------------------
# Handler loading
# ---------------------------------------------------------------------------

class TestHandlerLoading:
    def test_unknown_action_type_raises(self, executor):
        with pytest.raises((ValueError, KeyError, ImportError)):
            executor._get_handler("nonexistent_action_type_xyz")

    def test_handler_map_restricts_loading(self, executor):
        """Handler map is an allowlist — arbitrary module paths are blocked."""
        from actions import _HANDLER_MAP
        assert "email_send" in _HANDLER_MAP
        assert "calendar_create" in _HANDLER_MAP
        # No path traversal possible
        for k, v in _HANDLER_MAP.items():
            assert ".." not in v
            assert v.startswith("actions.")

    def test_registered_handler_without_current_config_is_refused(self, executor):
        executor._action_configs.pop("reminder_create")  # noqa: SLF001
        with pytest.raises(ValueError, match="not registered in current action policy"):
            executor._get_handler("reminder_create")


class TestPolicyGuardWiring:
    def test_a_policy_refusal_stops_execution_before_any_state_change(self, executor, monkeypatch):
        import action_executor as ae
        with patch.object(executor, "_get_handler") as mock_get:
            mock_h = MagicMock()
            mock_h.validate.return_value = (True, "")
            mock_get.return_value = mock_h
            proposal = executor.propose(action_type="email_send", domain="test", title="Mail",
                                        parameters={"to": "a@sender-1.example.com", "subject": "Hi", "body": "Hello"})
        monkeypatch.setattr(ae, "check_policy", lambda *_a, **_k: (False, "hand-off only"))
        result = executor.approve(proposal.id, approved_by="owner", reviewed_payload_hash=_review(executor, proposal, "owner"))
        assert result.status == "failure" and "Policy guard blocked: hand-off only" in result.message
        assert executor._queue.get_raw(proposal.id)["status"] == "pending"


class TestUnknownReconciliation:
    """RA-05: an uncertain effect closes only on provider confirmation or a person's decision."""

    def _unknown(self, executor):
        with patch.object(executor, "_get_handler") as mock_get:
            mock_h = MagicMock()
            mock_h.validate.return_value = (True, "")
            mock_get.return_value = mock_h
            proposal = executor.propose(action_type="reminder_create", domain="test", title="Remind",
                                        parameters={"title": "Call school"})
        with executor._queue._conn:
            executor._queue._conn.execute("UPDATE actions SET status='unknown' WHERE id=?", (proposal.id,))
        return proposal

    def test_provider_confirmation_closes_the_action_as_succeeded(self, executor):
        from actions.base import ActionResult
        proposal = self._unknown(executor)
        handler = MagicMock()
        handler.reconcile.return_value = ActionResult(status="success", message="Confirmed", data={"task_id": "t1"},
                                                      reversible=False, reverse_action=None)
        executor.queue._conn.execute("UPDATE actions SET sensitivity='high' WHERE id=?", (proposal.id,))
        executor.queue._conn.commit()
        original_record = executor.queue.record_result
        seen = []

        def record(*args, **kwargs):
            seen.append(kwargs.get("pubkey"))
            return original_record(*args, **kwargs)

        executor.queue.record_result = record
        with patch.object(executor, "_get_handler", return_value=handler):
            with patch.object(executor, "_get_pubkey", return_value="synthetic-public-key"):
                with patch("action_queue._encrypt_field", return_value="age1:encrypted-result"):
                    result = executor.reconcile(proposal.id)
        assert result.status == "success" and executor._queue.get_raw(proposal.id)["status"] == "succeeded"
        assert seen == ["synthetic-public-key"]

    def test_reconcile_recovers_a_consumed_dispatch_left_executing(self, executor):
        from actions.base import ActionResult
        proposal = self._unknown(executor)
        with executor.queue._conn:  # noqa: SLF001
            executor.queue._conn.execute(  # noqa: SLF001
                "UPDATE actions SET status='executing' WHERE id=?", (proposal.id,)
            )
            executor.queue._conn.execute(  # noqa: SLF001
                "INSERT INTO action_dispatch_receipts(operation_key,action_id) VALUES(?,?)",
                ("synthetic-consumed-operation", proposal.id),
            )
        handler = MagicMock()
        handler.reconcile.return_value = ActionResult(
            status="success",
            message="Confirmed after recovery",
            data={"task_id": "synthetic-task"},
            reversible=False,
            reverse_action=None,
        )

        with patch.object(executor, "_get_handler", return_value=handler):
            result = executor.reconcile(proposal.id)

        assert result.status == "success"
        assert executor.queue.get_raw(proposal.id)["status"] == "succeeded"

    def test_absence_or_a_handler_without_reconcile_stays_unknown(self, executor):
        from actions.base import ActionResult
        proposal = self._unknown(executor)
        handler = MagicMock()
        handler.reconcile.return_value = ActionResult(status="unknown", message="no match", data=None,
                                                      reversible=False, reverse_action=None)
        with patch.object(executor, "_get_handler", return_value=handler):
            assert executor.reconcile(proposal.id).status == "unknown"
        with patch.object(executor, "_get_handler", return_value=MagicMock(spec=[])):
            assert "resolve it by hand" in executor.reconcile(proposal.id).message
        assert executor._queue.get_raw(proposal.id)["status"] == "unknown"

    def test_only_unknown_actions_can_be_reconciled_or_resolved(self, executor):
        with patch.object(executor, "_get_handler") as mock_get:
            mock_get.return_value = MagicMock(validate=MagicMock(return_value=(True, "")))
            pending = executor.propose(action_type="reminder_create", domain="test", title="R",
                                       parameters={"title": "x"})
        assert executor.reconcile(pending.id).status == "failure"
        assert executor.resolve_unknown(pending.id, "failed", "owner").status == "failure"

    def test_resolution_is_human_only_and_failed_releases_the_duplicate_guard(self, executor):
        proposal = self._unknown(executor)
        for who in ("system:executor", "standing:weekly", "auto"):
            assert executor.resolve_unknown(proposal.id, "failed", who).status == "failure"
        assert executor.resolve_unknown(proposal.id, "maybe", "owner").status == "failure"
        assert executor.resolve_unknown(proposal.id, "failed", "owner").status == "failure"      # a person decides: no effect
        assert executor._queue.get_raw(proposal.id)["status"] == "failed"


def test_external_effect_cannot_opt_out_of_exact_preview(executor):
    import yaml
    path = executor._artha_dir / 'config/actions.yaml'
    document = yaml.safe_load(path.read_text())
    document['live_trial'] = {'held': [], 'trial': ['todo_sync']}
    document['actions']['todo_sync'] = {'handler': 'scripts/actions/todo_sync_action.py',
                                      'enabled': True, 'preview_required': False}
    path.write_text(yaml.safe_dump(document))
    proposal = _make_proposal(action_type='todo_sync')
    executor.queue.propose(proposal)
    with patch.object(executor, '_get_handler') as provider:
        result = executor.approve(proposal.id, approved_by='user:test')
    assert result.status == 'failure' and 'preview' in result.message.lower()
    assert executor.queue.get_raw(proposal.id)['status'] == 'pending'
    provider.assert_not_called()


def test_timeout_connection_loss_and_bridge_status_handling():
    import threading
    import action_executor as ae

    gate = threading.Event()

    class Slow:
        def execute(self, prop):
            gate.wait(timeout=5)

    prop = _make_proposal()
    try:
        res_to = ae._execute_with_timeout(Slow(), prop, 0.05)
    finally:
        gate.set()
    assert res_to.status == "unknown" and res_to.data == {"timed_out": True}
    assert "may or may not" in res_to.message and "No changes were committed" not in res_to.message

    class Lost:
        def execute(self, prop):
            raise ConnectionError("reset by peer")

    class Bad:
        def execute(self, prop):
            raise ValueError("invalid recipient")

    assert ae._execute_with_timeout(Lost(), prop, 5).status == "unknown"
    r_bad = ae._execute_with_timeout(Bad(), prop, 5)
    assert r_bad.status == "failure" and "ValueError" in r_bad.message
    assert ae._bridge_final_status("success") == "succeeded"
    assert ae._bridge_final_status("unknown") == "unknown"
    assert ae._bridge_final_status("failure") == "failed"
    assert ae._bridge_final_status("partial") == "unknown"


def test_live_trial_hold_blocks_outbound_communication(tmp_path, monkeypatch):
    import dataclasses
    from pathlib import Path
    import yaml
    import action_executor as ae

    (tmp_path / "config").mkdir()
    assert ae._load_held_action_types(tmp_path) == frozenset({"*"})
    (tmp_path / "config" / "actions.yaml").write_text("live_trial:\n  held: [email_send, slack_send]\nactions: {}\n")
    assert ae._load_held_action_types(tmp_path) == {"email_send", "slack_send"}
    (tmp_path / "config" / "actions.yaml").write_text("live_trial: not-a-mapping\nactions: {}\n")
    assert ae._load_held_action_types(tmp_path) == frozenset({"*"})

    repo_cfg = yaml.safe_load((Path(__file__).resolve().parents[2] / "config" / "actions.yaml").read_text())
    held = set(repo_cfg["live_trial"]["held"])
    assert "reminder_create" in repo_cfg["live_trial"]["trial"]
    assert {
        "email_send", "email_reply", "calendar_create", "calendar_modify",
        "todo_sync", "todoist_sync", "instruction_sheet", "whatsapp_send",
        "slack_send", "apple_reminders_sync",
    } <= held
    assert "reminder_create" not in held
    assert repo_cfg["actions"]["reminder_create"]["autonomy_floor"] is True
    assert repo_cfg["actions"]["reminder_create"]["reversible"] is False
    assert repo_cfg["actions"]["reminder_create"].get("undo_window_sec") is None
    assert all(t in repo_cfg["actions"] for t in held)

    monkeypatch.setenv("ARTHA_LOCAL_DB", str(tmp_path / "actions.db"))
    (tmp_path / "state").mkdir()
    (tmp_path / "config" / "actions.yaml").write_text(
        "schema_version: '2.0'\nlive_trial:\n  held: [email_send]\nactions:\n  email_send:\n"
        "    handler: scripts/actions/email_send.py\n    enabled: true\n    min_trust: 1\n"
    )
    ex = ae.ActionExecutor(tmp_path)
    try:
        held_prop = dataclasses.replace(_make_proposal(action_type="email_send"), id="h-1", friction="low")
        ex._queue.propose(held_prop)
        result = ex.approve("h-1", approved_by="user:test")
        assert result.status == "failure" and "held until promoted" in result.message
        assert ex._queue.get_raw("h-1")["status"] == "pending"
    finally:
        ex.close()


def test_duplicate_policy_holds_before_dispatch(executor):
    path = executor._artha_dir / "config/actions.yaml"  # noqa: SLF001
    path.write_text(
        "schema_version: '2.0'\n"
        "live_trial:\n"
        "  held: [email_send]\n"
        "  held: []\n"
        "actions:\n"
        "  email_send:\n"
        "    enabled: true\n"
        "    autonomy_floor: true\n"
        "    preview_required: true\n"
    )
    proposal = _make_proposal()
    executor.queue.propose(proposal)
    reviewed = _review(executor, proposal)

    with patch.object(executor, "_get_handler") as provider:
        result = executor.approve(proposal.id, approved_by="user:test", reviewed_payload_hash=reviewed)

    assert result.status == "failure"
    assert "policy" in result.message.lower()
    assert executor.queue.get_raw(proposal.id)["status"] == "pending"
    provider.assert_not_called()


def test_composite_key_signal_type_scoped_to_instruction_sheet():
    from lib.idempotency import CompositeKey

    key_a = CompositeKey.compute("org_name", "renew_subscription", "instruction_sheet", signal_type="subscription_renewal")
    key_b = CompositeKey.compute("org_name", "renew_subscription", "instruction_sheet", signal_type="form_deadline")
    assert len(key_a) == 64
    assert key_a != key_b

    assert CompositeKey.compute("r", "intent", "instruction_sheet", signal_type="") == CompositeKey.compute(
        "r", "intent", "instruction_sheet"
    )
    assert CompositeKey.compute("payee", "transfer", "financial", signal_type="some_signal") == CompositeKey.compute(
        "payee", "transfer", "financial", signal_type=""
    )


def test_external_effect_cannot_disable_required_pii_scan(executor):
    executor._action_configs["reminder_create"]["pii_check"] = False  # noqa: SLF001
    with patch.object(executor, "_get_handler") as provider, \
         patch("action_executor._pii_scan_params", return_value=(False, ["field='body' types=SSN"])) as scan:
        provider.return_value.validate.return_value = (True, "")
        with pytest.raises(ValueError, match="PII detected"):
            executor.propose(
                "reminder_create", "health", "Synthetic reminder",
                {"title": "Reminder", "body": "synthetic sensitive value"},
            )
    scan.assert_called_once()
    assert executor.pending() == []


def test_external_effect_scans_nested_parameter_values(executor):
    def scan(value):
        return (value == "synthetic sensitive value"), ({"SSN": 1} if value == "synthetic sensitive value" else {})

    with patch.object(executor, "_get_handler") as provider, \
         patch("pii_guard.scan", side_effect=scan):
        provider.return_value.validate.return_value = (True, "")
        with pytest.raises(ValueError, match="PII detected"):
            executor.propose(
                "reminder_create", "home", "Nested reminder",
                {"title": "Reminder", "metadata": {"note": "synthetic sensitive value"}},
            )


def test_health_checks_do_not_touch_held_handlers(executor):
    executor._held_types = {"reminder_create"}  # noqa: SLF001
    with patch.object(executor, "_get_handler", side_effect=AssertionError("held handler loaded")):
        results = executor.run_health_checks()
    assert "reminder_create" not in results


def test_nonreversible_policy_overrides_handler_claim_and_refuses_undo(executor):
    proposal = _make_proposal(
        action_type="reminder_create",
        title="Synthetic reminder",
        parameters={"title": "Synthetic reminder"},
    )
    handler = MagicMock()
    handler.validate.return_value = (True, "")
    handler.execute.return_value = ActionResult(
        status="success",
        message="synthetic provider success",
        data={"task_id": "synthetic-task"},
        reversible=True,
        reverse_action=None,
    )
    with patch.object(executor, "_get_handler", return_value=handler):
        proposal_id = executor.propose_direct(proposal)
        reviewed_hash = _review(executor, proposal, "owner")
        result = executor.approve(proposal_id, approved_by="owner",
                                  reviewed_payload_hash=reviewed_hash)

    assert result.status == "success"
    assert result.reversible is False
    assert executor.queue.get_raw(proposal_id)["reversible"] == 0
    with patch.object(executor, "_get_handler", side_effect=AssertionError("undo handler loaded")):
        undone = executor.undo(proposal_id)
    assert undone.status == "failure"
    assert "non-reversible" in undone.message


def test_propose_direct_invokes_pre_enqueue_gate(executor):
    from actions.base import ActionProposal
    import uuid

    calls = []

    def spy_gate(prop):
        calls.append(prop.id)
        return (False, "test_gate_called")

    executor._pre_enqueue_gate = spy_gate  # noqa: SLF001
    proposal = ActionProposal(
        id=str(uuid.uuid4()),
        action_type="send_email",
        domain="comms",
        title="Test",
        description="Gate spy",
        parameters={"to": "x@sender-2.example.com", "body": "hi"},
        friction="low",
        sensitivity="low",
        min_trust=0,
        reversible=True,
        undo_window_sec=0,
        expires_at=None,
        source_step="test",
        source_skill="test",
        linked_oi=None,
    )
    try:
        executor.propose_direct(proposal)
    except Exception:
        pass
    assert calls == [proposal.id]
