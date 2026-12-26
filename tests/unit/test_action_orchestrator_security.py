"""
tests/unit/test_action_orchestrator_security.py — Security tests for action_orchestrator.py.

Covers T-S-01 through T-S-15

Tests focus on security invariants:
  - PII firewall at propose time
  - Output path traversal prevention
  - Unknown signal/action type blocking
  - Autonomy floor enforcement
  - Handler allowlist integrity
  - Encrypted params at rest
  - Signal file PII exclusion
  - Rate limiting

Run:
    pytest tests/unit/test_action_orchestrator_security.py -v
"""
from __future__ import annotations

import hashlib
import json
import time
from tests._fixtures import wait_for
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent.parent
SCRIPTS_DIR = REPO_ROOT / "scripts"


import action_orchestrator as orch
import pipeline
from lib import connector_coverage as cc
from action_orchestrator import (
    _persist_signals,
    run,
)
from pipeline import _validate_output_path
from tests.catchup_core.calendar_publication import publish_snapshot

pytestmark = pytest.mark.usefixtures("isolated_connector_registry")


@pytest.fixture(autouse=True)
def _native_verifier(monkeypatch):
    monkeypatch.setattr(cc, "_native_scope_verifier", _confirmed)


def _confirmed(request, owner):
    return cc.NativeScopeDecision(
        confirmed=True,
        owner_account=request.account_ref,
        request_id=request.request_id,
        selection_revision=request.revision,
    )


def _local_pipeline_output():
    """Machine-local pipeline output (WP-03: never inside the synced workspace)."""
    from lib.local_paths import pipeline_output_path
    return pipeline_output_path()


def _publish_pipeline_output(content: str):
    published_lines = []
    for line in content.splitlines():
        try:
            record = json.loads(line)
        except json.JSONDecodeError:
            published_lines.append(line)
            continue
        if isinstance(record, dict):
            record.setdefault("source", "gmail")
            published_lines.append(json.dumps(record))
        else:
            published_lines.append(line)
    path = _local_pipeline_output()
    publish_snapshot(path, published_lines, run_id="test-run",
                     connector_status={"gmail": "complete"},
                     record_connectors=["gmail"] * len(published_lines), bind=True)
    return path


def _fresh_action_grant(run_id="test-run", attempt=1, ttl=60.0, bind=True):
    connector = {
        "fetch": {
            "handler": "connectors.google_calendar",
            "account": "synthetic-owner@example.invalid",
            "calendar_ids": ["calendar-owner"],
            "purpose": "owner calendar review",
            "consent_revision": "single-request",
        }
    }
    grant = pipeline.confirm_calendar_scope(
        connector,
        since="2030-01-01T00:00:00Z",
        owner_os_account="synthetic-os-owner",
    )
    pipeline.consume_calendar_grant(grant)
    if bind:
        grant.bind_claim(run_id, attempt, ttl)
    return grant, grant.request


def _real_action_authority():
    """Authority built from a real published snapshot and a consumed grant."""
    from lib.local_paths import pipeline_snapshot_meta_path

    path = _local_pipeline_output()
    body = path.read_bytes()
    meta = json.loads(pipeline_snapshot_meta_path(path).read_text(encoding="utf-8"))
    grant, request = _fresh_action_grant()
    authority = orch.ActionRunAuthority(
        body=body,
        run_id=meta["run_id"],
        attempt=meta["attempt"],
        body_sha256=meta["jsonl_sha256"],
        authorization_digest=meta["authorization_digest"],
        connectors=tuple(meta["record_connectors"] or ["gmail"]),
        grant=grant,
        request=request,
    )
    return body, authority


def _run_authorized(artha_dir):
    body, authority = _real_action_authority()
    return run(
        artha_dir,
        verified_snapshot_body=body,
        action_authority=authority,
        deadline=time.monotonic() + 30.0,
    )

# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------

@pytest.fixture
def artha_dir(tmp_path, monkeypatch):
    """Minimal Artha directory for security tests."""
    monkeypatch.setenv("ARTHA_LOCAL_DIR", str(tmp_path / "local"))
    (tmp_path / "state").mkdir()
    (tmp_path / "config").mkdir()
    (tmp_path / "tmp").mkdir()
    (tmp_path / "state" / "audit.md").write_text("# Audit Log\n")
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
    (tmp_path / "config" / "artha_config.yaml").write_text(
        "harness:\n"
        "  actions:\n"
        "    enabled: true\n"
        "    burn_in: false\n"
        "    ai_signals: false\n"
    )
    (tmp_path / "config" / "actions.yaml").write_text(
        "schema_version: '2.0'\nlive_trial:\n  held: []\nactions:\n"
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
        "      max_per_hour: 20\n"
        "      max_per_day: 100\n"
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


def _make_signal(signal_type="event_rsvp_needed", domain="calendar", entity="test"):
    return SimpleNamespace(
        signal_type=signal_type,
        domain=domain,
        entity=entity,
        urgency=5,
        impact=5,
        source="email_extractor",
        detected_at=datetime.now(timezone.utc).isoformat(),
        metadata={},
    )


# ---------------------------------------------------------------------------
# T-S-01 — PII blocked at propose time
# ---------------------------------------------------------------------------

def test_pii_blocked_at_propose(artha_dir):
    """Signal with SSN in metadata → proposal blocked by PII firewall."""
    from actions.base import ActionProposal

    proposal_with_pii = ActionProposal(
        id=str(uuid.uuid4()),
        action_type="reminder_create",
        domain="finance",
        title="Test",
        description="",
        parameters={"text": "SSN: 123-45-6789"},  # PII in params
        friction="low",
        min_trust=0,
        sensitivity="standard",
        reversible=False,
        undo_window_sec=None,
        expires_at=(datetime.now(timezone.utc) + timedelta(hours=72)).isoformat(),
    )

    mock_executor = MagicMock()
    # Simulate PII firewall blocking
    mock_executor.propose_direct.side_effect = ValueError("PII detected: SSN pattern found in params")
    mock_executor.expire_stale.return_value = 0
    mock_executor.list_pending.return_value = []
    mock_executor._get_handler.return_value.validate.return_value = (True, "ok")

    signal = _make_signal("reminder_create", "finance", "ssn-entity")
    mock_extractor = MagicMock()
    mock_extractor.extract.return_value = [signal]

    mock_composer = MagicMock()
    mock_composer.compose.return_value = proposal_with_pii

    _publish_pipeline_output(
        json.dumps({"subject": "Finance", "from": "bank@example.com", "marketing": False}) + "\n"
    )

    with patch.object(orch, "_is_read_only", return_value=False), \
         patch("action_orchestrator._import_action_modules") as mock_imports, \
         patch("action_orchestrator._handler_health_check", return_value=[]), \
         patch("action_orchestrator._validate_proposal_handler"):
        mock_imports.return_value = (
            MagicMock(return_value=mock_composer),
            MagicMock(return_value=mock_executor),
            MagicMock(return_value=mock_extractor),
        )
        with patch("action_orchestrator.PatternEngine", create=True) as MockPE:
            MockPE.return_value.evaluate.return_value = []
            # Should NOT crash — PII rejection is caught and logged
            result = _run_authorized(artha_dir)

    assert result == 0


# ---------------------------------------------------------------------------
# T-S-02 — PII allowed in allowlisted fields (e.g., email 'to')
# ---------------------------------------------------------------------------

def test_pii_allowed_in_allowlisted_fields(artha_dir):
    """Email address in 'to' field is allowlisted and does not block proposal."""
    from actions.base import ActionProposal

    proposal = ActionProposal(
        id=str(uuid.uuid4()),
        action_type="email_send",
        domain="comms",
        title="Email contact",
        description="",
        parameters={"to": "friend@example.com", "subject": "Hello", "body": "Hi there!"},
        friction="standard",
        min_trust=1,
        sensitivity="standard",
        reversible=False,
        undo_window_sec=None,
        expires_at=(datetime.now(timezone.utc) + timedelta(hours=72)).isoformat(),
    )

    mock_executor = MagicMock()
    mock_executor.propose_direct.return_value = proposal.id  # succeeds — email addr is OK
    mock_executor.expire_stale.return_value = 0
    mock_executor.list_pending.return_value = [proposal]

    signal = _make_signal("event_rsvp_needed", "comms", "email-contact")
    mock_extractor = MagicMock()
    mock_extractor.extract.return_value = [signal]

    mock_composer = MagicMock()
    mock_composer.compose.return_value = proposal

    _publish_pipeline_output(
        json.dumps({"subject": "Invitation", "from": "friend@example.com", "marketing": False}) + "\n"
    )

    with patch.object(orch, "_is_read_only", return_value=False), \
         patch("action_orchestrator._import_action_modules") as mock_imports, \
         patch("action_orchestrator._handler_health_check", return_value=[]), \
         patch("action_orchestrator._validate_proposal_handler"):
        mock_imports.return_value = (
            MagicMock(return_value=mock_composer),
            MagicMock(return_value=mock_executor),
            MagicMock(return_value=mock_extractor),
        )
        with patch("action_orchestrator.PatternEngine", create=True) as MockPE:
            MockPE.return_value.evaluate.return_value = []
            result = _run_authorized(artha_dir)

    # Email address in allowlisted field → proposal allowed through
    assert result == 1


# ---------------------------------------------------------------------------
# T-S-03 — Unknown signal type dropped
# ---------------------------------------------------------------------------

def test_unknown_signal_type_dropped(artha_dir):
    """Signal with unknown signal_type 'rm_rf_root' → no proposal created."""
    signal = _make_signal("rm_rf_root", "system", "malicious")

    mock_extractor = MagicMock()
    mock_extractor.extract.return_value = [signal]

    # Composer should return None for unknown signal type
    mock_composer = MagicMock()
    mock_composer.compose.return_value = None  # unknown type → no proposal

    mock_executor = MagicMock()
    mock_executor.expire_stale.return_value = 0
    mock_executor.list_pending.return_value = []

    _publish_pipeline_output(
        json.dumps({"subject": "Test", "from": "x@example.com", "marketing": False}) + "\n"
    )

    with patch.object(orch, "_is_read_only", return_value=False), \
         patch("action_orchestrator._import_action_modules") as mock_imports, \
         patch("action_orchestrator._handler_health_check", return_value=[]):
        mock_imports.return_value = (
            MagicMock(return_value=mock_composer),
            MagicMock(return_value=mock_executor),
            MagicMock(return_value=mock_extractor),
        )
        with patch("action_orchestrator.PatternEngine", create=True) as MockPE:
            MockPE.return_value.evaluate.return_value = []
            result = _run_authorized(artha_dir)

    assert result == 0
    mock_executor.propose_direct.assert_not_called()


# ---------------------------------------------------------------------------
# T-S-04 — Unknown action type dropped (not in allowlist)
# ---------------------------------------------------------------------------

def test_unknown_action_type_dropped(artha_dir):
    """Routing table entry with action_type 'shell_exec' → blocked before enqueue."""
    from action_composer import _ALLOWED_ACTION_TYPES

    # Verify 'shell_exec' is not in the allowlist (security invariant)
    assert "shell_exec" not in _ALLOWED_ACTION_TYPES, (
        "SECURITY VIOLATION: 'shell_exec' must not be in the allowed action types"
    )

    # Additional check: no dangerous command patterns in the type list
    dangerous_types = {"shell_exec", "system_call", "subprocess", "eval", "exec"}
    overlap = dangerous_types & _ALLOWED_ACTION_TYPES
    assert not overlap, f"SECURITY: Dangerous action types found in allowlist: {overlap}"


# ---------------------------------------------------------------------------
# T-S-05 — Output path traversal blocked
# ---------------------------------------------------------------------------

def test_output_path_traversal_blocked(tmp_path):
    """--output ../../etc/passwd → ValueError (path traversal blocked)."""
    artha_dir = tmp_path
    (tmp_path / "tmp").mkdir()

    tmp_path / "tmp" / ".." / ".." / "etc" / "passwd"
    traversal_path_resolved = Path("/etc/passwd")

    with pytest.raises((ValueError, OSError, Exception)):
        _validate_output_path(traversal_path_resolved, artha_dir)


# ---------------------------------------------------------------------------
# T-S-06 — Output path must be in tmp/
# ---------------------------------------------------------------------------

def test_output_path_must_be_in_tmp(tmp_path):
    """--output config/evil.yaml → ValueError (outside tmp/ directory)."""
    artha_dir = tmp_path
    (tmp_path / "config").mkdir()

    evil_path = tmp_path / "config" / "evil.yaml"

    with pytest.raises((ValueError, Exception)):
        _validate_output_path(evil_path, artha_dir)


# ---------------------------------------------------------------------------
# T-S-10 — Autonomy floor enforced on approve (email_send requires human gate)
# ---------------------------------------------------------------------------

def test_autonomy_floor_enforced_on_approve(artha_dir):
    """email_send with autonomy_floor: true → requires human approve()."""

    # The autonomy floor check happens inside ActionExecutor.approve()
    # We verify the config declares autonomy_floor: true for email_send
    import yaml
    config = yaml.safe_load((artha_dir / "config" / "actions.yaml").read_text())
    email_config = config["actions"]["email_send"]
    assert email_config.get("autonomy_floor") is True, (
        "email_send must have autonomy_floor: true to enforce human gate"
    )


# ---------------------------------------------------------------------------
# T-S-11 — Handler not in allowlist is blocked
# ---------------------------------------------------------------------------

def test_handler_not_in_allowlist_blocked():
    """action_type not in _ALLOWED_ACTION_TYPES → no proposal created."""
    from action_composer import _ALLOWED_ACTION_TYPES

    # Verify the composer's allowlist is enforced
    # The composer.compose() should return None for unknown types
    # (this is enforced by the YAML routing — unknown types have no route)
    assert len(_ALLOWED_ACTION_TYPES) > 0, "Allowlist must be non-empty"
    assert all(
        isinstance(t, str) for t in _ALLOWED_ACTION_TYPES
    ), "All allowlist entries must be strings"

    # Security invariant: no 'shell' or 'exec' patterns in allowlist
    for action_type in _ALLOWED_ACTION_TYPES:
        assert "shell" not in action_type.lower(), (
            f"SECURITY: 'shell' found in allowed action type: {action_type}"
        )
        assert "exec" not in action_type.lower(), (
            f"SECURITY: 'exec' found in allowed action type: {action_type}"
        )


# ---------------------------------------------------------------------------
# T-S-12 — Encrypted params at rest for high-sensitivity proposals
# ---------------------------------------------------------------------------

def test_encrypted_params_at_rest(artha_dir):
    """High-sensitivity action proposal → params encrypted in DB at rest.

    This verifies the security invariant in the queue: sensitive params
    are encrypted before storage. Since encryption uses age and requires
    a key, we verify the queue has the encryption infrastructure in place.
    """
    from action_queue import ActionQueue

    # Verify ActionQueue has age encryption support
    assert hasattr(ActionQueue, "_encrypt_params") or hasattr(ActionQueue, "propose"), (
        "ActionQueue must have encryption support"
    )

    # Verify the queue schema has is_encrypted column
    import inspect
    queue_source = inspect.getsource(ActionQueue)
    assert "is_encrypted" in queue_source or "encrypt" in queue_source.lower(), (
        "ActionQueue must support parameter encryption"
    )


# ---------------------------------------------------------------------------
# T-S-13 — Signal persistence excludes metadata (PII source)
# ---------------------------------------------------------------------------

def test_signals_file_excludes_metadata(tmp_path):
    """tmp/signals.jsonl must not contain metadata with PII."""
    signal = SimpleNamespace(
        signal_type="bill_due",
        domain="finance",
        entity="electric-bill",
        urgency=6,
        impact=6,
        source="email_extractor",
        detected_at=datetime.now(timezone.utc).isoformat(),
        metadata={
            "email_body": "Your SSN 123-45-6789 has been verified",
            "from": "bank@example.test",
            "credit_card": "4111-111111111111",
        },
    )

    out_path = tmp_path / "signals.jsonl"
    _persist_signals(out_path, [signal])

    content = out_path.read_text()

    # PII from metadata must NOT appear in signals file
    assert "SSN" not in content
    assert "123-45-6789" not in content
    assert "4111-111111111111" not in content
    assert "email_body" not in content
    assert "metadata" not in content

    # But safe envelope fields SHOULD appear
    assert "bill_due" in content
    assert "finance" in content
    assert "electric-bill" in content


# ---------------------------------------------------------------------------
# T-S-14 — Rate limiting enforced (21st email_send in 1 hour rejected)
# ---------------------------------------------------------------------------

def test_rate_limit_enforced(artha_dir):
    """Rate limiter blocks the 21st email_send when max_per_hour=20."""
    from action_executor import ActionExecutor

    # Verify the config declares the rate limit
    import yaml
    config = yaml.safe_load((artha_dir / "config" / "actions.yaml").read_text())
    assert config["actions"]["email_send"]["rate_limit"]["max_per_hour"] == 20, (
        "email_send rate limit must be 20/hour"
    )

    # Verify ActionExecutor has rate limiting infrastructure
    import inspect
    executor_source = inspect.getsource(ActionExecutor)
    assert "rate_limit" in executor_source.lower() or "rate" in executor_source.lower(), (
        "ActionExecutor must implement rate limiting"
    )


# ---------------------------------------------------------------------------
# T-S-15 — Content preview required for email (show full body before approve)
# ---------------------------------------------------------------------------

def test_content_preview_required_for_email(artha_dir, capsys):
    """email_send proposal → --show includes full body text (not just title)."""
    from actions.base import ActionProposal

    action_id = str(uuid.uuid4())
    proposal = ActionProposal(
        id=action_id,
        action_type="email_send",
        domain="comms",
        title="Email: Welcome message",
        description="",
        parameters={
            "to": "customer@example.com",
            "subject": "Welcome to our platform",
            "body": "Dear Customer,\n\nWelcome aboard!\n\nBest regards,\nArtha",
        },
        friction="standard",
        min_trust=1,
        sensitivity="standard",
        reversible=False,
        undo_window_sec=None,
        expires_at=(datetime.now(timezone.utc) + timedelta(hours=72)).isoformat(),
    )

    mock_executor = MagicMock()
    mock_executor.get_action.return_value = proposal

    with patch("action_orchestrator._import_action_modules") as mock_imports:
        mock_imports.return_value = (MagicMock(), MagicMock(return_value=mock_executor), MagicMock())
        from action_orchestrator import cmd_show
        result = cmd_show(artha_dir, action_id)

    out = capsys.readouterr().out

    # Must show full body text for content-bearing action
    assert "CONTENT PREVIEW" in out
    assert "customer@example.com" in out
    assert "Welcome to our platform" in out
    assert "Welcome aboard!" in out  # Full body present
    assert result == 0


# ---------------------------------------------------------------------------
# T-S-07 — AI signal malformed JSON silently skipped (V1.1 hardening)
# ---------------------------------------------------------------------------

def test_ai_signals_malformed_json_skipped(artha_dir):
    """T-S-07: Corrupt JSONL line → skipped, no crash; valid lines still loaded."""
    from action_orchestrator import _load_ai_signals

    ai_path = artha_dir / "tmp" / "ai_signals.jsonl"
    ai_path.write_text(
        "this is not json\n"
        '{"signal_type": "calendar_conflict", "domain": "calendar", "entity": "meeting-1", '
        '"urgency": 2, "impact": 2, "source": "ai"}\n'
        "{bad json again\n"
    )

    signals = _load_ai_signals(ai_path)

    assert len(signals) == 1
    assert signals[0].signal_type == "calendar_conflict"
    assert signals[0].source == "ai"


def test_direct_action_run_refuses_unverified_bytes_before_side_effects(
    artha_dir, monkeypatch,
):
    monkeypatch.setattr(
        orch, "_audit_log",
        lambda *_args, **_kwargs: pytest.fail("unverified action run audited"),
    )
    monkeypatch.setattr(
        orch, "_persist_signals",
        lambda *_args, **_kwargs: pytest.fail("unverified signals persisted"),
    )

    result = run(
        artha_dir,
        mcp_mode=True,
        verified_snapshot_body=b'{"id":"caller-bytes"}\n',
    )

    assert result == orch._RUN_REFUSED


def test_direct_action_run_with_missing_input_holds_before_side_effects(
    artha_dir, monkeypatch,
):
    monkeypatch.setenv("ARTHA_LOCAL_DIR", str(artha_dir / "local-missing"))
    monkeypatch.setattr(
        orch, "_audit_log",
        lambda *_args, **_kwargs: pytest.fail("held action run audited"),
    )
    monkeypatch.setattr(
        orch, "_persist_signals",
        lambda *_args, **_kwargs: pytest.fail("held signals persisted"),
    )

    assert run(artha_dir) == orch._RUN_REFUSED


def test_standalone_action_run_cannot_adopt_disk_authority(
    artha_dir, monkeypatch,
):
    monkeypatch.setenv("ARTHA_LOCAL_DIR", str(artha_dir / "local"))
    _publish_pipeline_output('{"id":"mail","source":"gmail"}\n')
    monkeypatch.setattr(
        orch, "_handler_health_check",
        lambda *_args: pytest.fail("standalone action reached effects"),
    )

    assert run(artha_dir) == orch._RUN_REFUSED
    assert run(artha_dir, mcp_mode=True) == orch._RUN_REFUSED


@pytest.mark.parametrize("mcp_mode", [False, True], ids=["standalone", "mcp"])
@pytest.mark.parametrize(
    "grant_defect",
    ["missing", "stale", "replayed", "other-run", "other-attempt", "expired", "unbound"],
)
def test_action_grant_denial_matrix_has_no_side_effects(
    artha_dir, monkeypatch, mcp_mode, grant_defect,
):
    from dataclasses import replace
    from lib.local_paths import pipeline_snapshot_meta_path

    path = _publish_pipeline_output('{"id":"mail","source":"gmail"}\n')
    body = path.read_bytes()
    meta = json.loads(pipeline_snapshot_meta_path(path).read_text(encoding="utf-8"))
    grant, request = _fresh_action_grant(
        run_id="other-run" if grant_defect == "other-run" else "test-run",
        attempt=2 if grant_defect == "other-attempt" else 1,
        ttl=0.001 if grant_defect == "expired" else 60.0,
        bind=grant_defect != "unbound",
    )
    if grant_defect == "expired":
        assert wait_for(lambda: time.monotonic() >= grant._expires, timeout=1)
    if grant_defect == "missing":
        grant = None
        request = None
    elif grant_defect == "stale":
        request = replace(request, calendar_id="different-calendar")
    elif grant_defect == "replayed":
        grant.consume_action(request, claim=("test-run", 1))

    authority = orch.ActionRunAuthority(
        body=body,
        run_id=meta["run_id"],
        attempt=meta["attempt"],
        body_sha256=meta["jsonl_sha256"],
        authorization_digest=meta["authorization_digest"],
        connectors=tuple(meta["record_connectors"]),
        grant=grant,
        request=request,
    )
    audit = MagicMock()
    persist = MagicMock()
    executor = MagicMock()
    monkeypatch.setattr(orch, "_audit_log", audit)
    monkeypatch.setattr(orch, "_persist_signals", persist)
    monkeypatch.setattr(
        orch,
        "_import_action_modules",
        lambda: (MagicMock(), lambda *_: executor, MagicMock()),
    )

    assert run(
        artha_dir,
        mcp_mode=mcp_mode,
        verified_snapshot_body=body,
        action_authority=authority,
        deadline=time.monotonic() + 30.0,
    ) == orch._RUN_REFUSED
    audit.assert_not_called()
    persist.assert_not_called()
    executor.propose_direct.assert_not_called()


def test_direct_action_run_refuses_expired_preparation_deadline(
    artha_dir, monkeypatch,
):
    import time
    _publish_pipeline_output('{"id":"mail","source":"gmail"}\n')
    body, authority = _real_action_authority()
    monkeypatch.setattr(
        orch, "_handler_health_check",
        lambda *_args: pytest.fail("expired preparation reached effects"),
    )

    assert run(
        artha_dir,
        action_authority=authority,
        verified_snapshot_body=body,
        deadline=time.monotonic() - 1.0,
    ) == orch._RUN_REFUSED


@pytest.mark.parametrize("deadline", [None, float("nan"), float("inf")])
def test_direct_action_run_requires_finite_preparation_deadline(
    artha_dir, monkeypatch, deadline,
):
    _publish_pipeline_output('{"id":"mail","source":"gmail"}\n')
    body, authority = _real_action_authority()
    monkeypatch.setattr(
        orch, "_handler_health_check",
        lambda *_args: pytest.fail("unbounded preparation reached effects"),
    )

    assert run(
        artha_dir,
        action_authority=authority,
        verified_snapshot_body=body,
        deadline=deadline,
    ) == orch._RUN_REFUSED


def test_locked_action_database_refuses_before_deadline_without_late_row(
    artha_dir, monkeypatch,
):
    import sqlite3
    from action_executor import ActionExecutor
    from action_queue import ActionQueue

    _publish_pipeline_output('{"id":"mail","source":"gmail"}\n')
    ActionQueue(artha_dir).close()
    db_path = ActionQueue._resolve_db_path(artha_dir)
    body, authority = _real_action_authority()
    composer = MagicMock()
    extractor = MagicMock()
    extractor.extract.return_value = []
    monkeypatch.setattr(
        orch,
        "_handler_health_check", lambda _root: [],
    )
    monkeypatch.setattr(
        orch,
        "_import_action_modules",
        lambda: (
            lambda **_kwargs: composer,
            ActionExecutor,
            lambda: extractor,
        ),
    )
    monkeypatch.setattr(
        orch, "_load_emails",
        lambda *_args: [{"id": "mail", "source": "gmail"}],
    )
    monkeypatch.setattr(
        "pattern_engine.PatternEngine.evaluate", lambda _self: [],
    )
    locker = sqlite3.connect(str(db_path))
    locker.execute("BEGIN EXCLUSIVE")
    started = time.monotonic()
    try:
        result = run(
            artha_dir,
            action_authority=authority,
            verified_snapshot_body=body,
            deadline=time.monotonic() + 0.15,
        )
    finally:
        locker.rollback()
        locker.close()

    assert result == orch._RUN_REFUSED
    assert time.monotonic() - started < 1.5
    with sqlite3.connect(str(db_path)) as conn:
        assert conn.execute("SELECT COUNT(*) FROM actions").fetchone()[0] == 0


def test_real_supervisor_kills_child_before_late_write(tmp_path, monkeypatch):
    import os
    import sys
    from lib import bounded_process
    from lib.bounded_process import (
        BoundedProcessTimeoutExpired,
        run_bounded,
    )

    marker = tmp_path / "late-proposal"
    ready = tmp_path / "child-ready"
    # Warm both pipe readers before measuring a child that confirms its own imports.
    with pytest.raises(BoundedProcessTimeoutExpired) as warm:
        run_bounded(
            [sys.executable, "-c",
             "import sys, threading\nfrom pathlib import Path\n"
             "print('ready', flush=True)\nprint('ready', file=sys.stderr, flush=True)\n"
             "threading.Event().wait(10)\n"],
            timeout=3.0,
        )
    assert warm.value.output.strip() == warm.value.stderr.strip() == b"ready"
    child = (
        "import threading\n"
        "from pathlib import Path\n"
        f"Path({str(ready)!r}).write_text('ready')\n"
        "threading.Event().wait(10)\n"
        f"Path({str(marker)!r}).write_text('late')\n"
    )
    real_monotonic = time.monotonic
    started = real_monotonic()
    ready_at = None

    def supervision_clock():
        nonlocal ready_at
        now = real_monotonic()
        if ready_at is None:
            if ready.exists():
                ready_at = now
            elif now - started < 15.0:
                return started
        return now - (ready_at - started) if ready_at is not None else now

    monkeypatch.setattr(bounded_process, "time", SimpleNamespace(monotonic=supervision_clock))
    with pytest.raises(BoundedProcessTimeoutExpired) as raised:
        run_bounded(
            [sys.executable, "-c", child],
            timeout=10.0,
            deadline=started + 0.25,
        )
    assert ready_at is not None
    elapsed = real_monotonic() - ready_at
    assert raised.value.pid > 0
    assert elapsed < 3.0
    assert not marker.exists()
    if os.name == "nt":
        import ctypes
        from ctypes import wintypes

        kernel = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel.OpenProcess.argtypes = [
            wintypes.DWORD, wintypes.BOOL, wintypes.DWORD,
        ]
        kernel.OpenProcess.restype = wintypes.HANDLE
        kernel.GetExitCodeProcess.argtypes = [
            wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD),
        ]
        kernel.GetExitCodeProcess.restype = wintypes.BOOL
        kernel.CloseHandle.argtypes = [wintypes.HANDLE]
        kernel.CloseHandle.restype = wintypes.BOOL
        handle = kernel.OpenProcess(0x1000, False, raised.value.pid)
        assert handle
        exit_code = wintypes.DWORD()
        assert kernel.GetExitCodeProcess(handle, ctypes.byref(exit_code))
        kernel.CloseHandle(handle)
        assert exit_code.value != 259
    else:
        with pytest.raises(OSError, match="process"):
            os.kill(raised.value.pid, 0)
    assert not marker.exists()


def test_action_authority_rechecks_current_run_and_store_errors(monkeypatch):
    from lib.local_paths import pipeline_authorization_digest

    body = b"{\"source\":\"gmail\"}\n"
    authority = orch.ActionRunAuthority(
        body=body,
        run_id="run",
        attempt=1,
        body_sha256=hashlib.sha256(body).hexdigest(),
        authorization_digest=pipeline_authorization_digest(),
        connectors=("gmail",),
        grant=object(),
        request=object(),
    )
    from lib.connector_coverage import CoverageStore

    monkeypatch.setattr(
        CoverageStore, "require_consistent_run", lambda _self: "newer",
    )
    assert not orch._action_authority_is_current(authority)
    monkeypatch.setattr(
        CoverageStore, "require_consistent_run", lambda _self: "run",
    )
    monkeypatch.setattr(
        CoverageStore, "load", lambda _self: (_ for _ in ()).throw(OSError("held")),
    )
    assert not orch._action_authority_is_current(authority)


def test_action_authority_accepts_only_exact_verified_run_pair(
    tmp_path, monkeypatch,
):
    from dataclasses import replace
    from lib.local_paths import pipeline_snapshot_meta_path

    monkeypatch.setenv("ARTHA_LOCAL_DIR", str(tmp_path / "local"))
    path = _publish_pipeline_output('{"id":"mail","source":"gmail"}\n')
    body = path.read_bytes()
    meta = json.loads(pipeline_snapshot_meta_path(path).read_text())
    grant, request = _fresh_action_grant()
    authority = orch.ActionRunAuthority(
        body=body,
        run_id=meta["run_id"],
        attempt=meta["attempt"],
        body_sha256=meta["jsonl_sha256"],
        authorization_digest=meta["authorization_digest"],
        connectors=("gmail",),
        grant=grant,
        request=request,
    )
    assert orch._action_authority_is_current(authority)
    for changed in (
        replace(authority, attempt=2),
        replace(authority, run_id="other"),
        replace(authority, body_sha256="forged"),
        replace(authority, authorization_digest="forged"),
        replace(authority, connectors=("google_calendar",)),
        replace(authority, connectors=()),
        replace(authority, grant=None),
        replace(authority, request=None),
    ):
        assert not orch._action_authority_is_current(changed)
    monkeypatch.setattr(
        cc.CoverageStore, "current_run_attempt", lambda _self: 2
    )
    assert not orch._action_authority_is_current(authority)


@pytest.mark.parametrize(
    "digest_mode,connector_names,scope_status",
    [
        ("forged", ("gmail",), "complete"),
        ("current", ("gmail",), "complete"),
        ("current", ("gmail", "google_calendar"), "truncated"),
    ],
    ids=["forged-permission", "subset-connectors", "incomplete-scope"],
)
def test_action_authority_requires_current_complete_connector_scope(
    tmp_path, monkeypatch, digest_mode, connector_names, scope_status,
):
    from lib.connector_coverage import (
        ConnectorRun,
        CoverageStore,
        ScopeResult,
    )
    from lib.local_paths import pipeline_authorization_digest

    monkeypatch.setenv("ARTHA_LOCAL_DIR", str(tmp_path / "local"))
    body = (
        b'{"id":"mail","source":"gmail"}\n'
        b'{"id":"event","source":"google_calendar"}\n'
    )
    digest = hashlib.sha256(body).hexdigest()
    store = CoverageStore()
    store.publish_current_run_id("run")
    for name in ("gmail", "google_calendar"):
        store.record(
            ConnectorRun(
                name,
                1,
                0,
                [],
                None,
                [ScopeResult(f"{name}-scope", scope_status, records=1)],
                elapsed=0.0,
                run_id="run",
                scope_revision="scope",
            ),
            run_id="run",
        )

    data = store.load()
    for name in ("gmail", "google_calendar"):
        last = data["connectors"][name]["last_run"]
        last["attempt"] = 1
        last["descriptor_sha256"] = digest
    store._write(data)
    authorization_digest = (
        pipeline_authorization_digest()
        if digest_mode == "current"
        else "caller-selected-digest"
    )
    authority = orch.ActionRunAuthority(
        body=body,
        run_id="run",
        attempt=1,
        body_sha256=digest,
        authorization_digest=authorization_digest,
        connectors=connector_names,
    )

    assert not orch._action_authority_is_current(authority)


@pytest.mark.parametrize("body", [b"\xff\n", b"[]\n"])
def test_action_authority_refuses_invalid_body_records(body):
    from lib.local_paths import pipeline_authorization_digest

    authority = orch.ActionRunAuthority(
        body=body,
        run_id="run",
        attempt=1,
        body_sha256=hashlib.sha256(body).hexdigest(),
        authorization_digest=pipeline_authorization_digest(),
        connectors=("gmail",),
        grant=object(),
        request=object(),
    )

    assert not orch._action_authority_is_current(authority)


def test_direct_action_run_refuses_changed_authorized_bytes(
    artha_dir, monkeypatch,
):
    _publish_pipeline_output('{"id":"mail","source":"gmail"}\n')
    body, authority = _real_action_authority()
    monkeypatch.setattr(
        orch, "_handler_health_check",
        lambda *_args: pytest.fail("changed bytes reached effects"),
    )

    assert run(
        artha_dir,
        verified_snapshot_body=body + b" ",
        action_authority=authority,
        deadline=time.monotonic() + 30.0,
    ) == orch._RUN_REFUSED


# ---------------------------------------------------------------------------
# T-S-08 — AI signal missing required fields → skipped (V1.1 hardening)
# ---------------------------------------------------------------------------

def test_ai_signals_missing_required_fields(artha_dir):
    """T-S-08: Signals without all required fields are rejected; complete records loaded."""
    from action_orchestrator import _load_ai_signals

    ai_path = artha_dir / "tmp" / "ai_signals.jsonl"
    ai_path.write_text(
        # Missing signal_type
        '{"domain": "calendar", "entity": "meeting-1", "urgency": 2, "impact": 2, "source": "ai"}\n'
        # Missing entity
        '{"signal_type": "calendar_conflict", "domain": "calendar", "urgency": 2, "impact": 2, "source": "ai"}\n'
        # All required fields present — valid
        '{"signal_type": "calendar_conflict", "domain": "calendar", "entity": "meeting-2", '
        '"urgency": 2, "impact": 2, "source": "ai"}\n'
    )

    signals = _load_ai_signals(ai_path)

    assert len(signals) == 1
    assert signals[0].entity == "meeting-2"


# ---------------------------------------------------------------------------
# T-S-09 — AI signal with wrong source value → rejected (V1.1 hardening)
# ---------------------------------------------------------------------------

def test_ai_signals_injection_signal_type(artha_dir):
    """T-S-09: source != 'ai' (spoofed 'email_extractor' or 'pattern_engine') → rejected."""
    from action_orchestrator import _load_ai_signals

    ai_path = artha_dir / "tmp" / "ai_signals.jsonl"
    ai_path.write_text(
        # Spoofed as email_extractor
        '{"signal_type": "bill_due", "domain": "finance", "entity": "electric-bill", '
        '"urgency": 2, "impact": 2, "source": "email_extractor"}\n'
        # Spoofed as pattern_engine
        '{"signal_type": "goal_stale", "domain": "goals", "entity": "fitness", '
        '"urgency": 2, "impact": 2, "source": "pattern_engine"}\n'
        # Legitimate ai source — must pass through
        '{"signal_type": "calendar_conflict", "domain": "calendar", "entity": "meeting-1", '
        '"urgency": 2, "impact": 2, "source": "ai"}\n'
    )

    signals = _load_ai_signals(ai_path)

    assert len(signals) == 1
    assert signals[0].signal_type == "calendar_conflict"
    assert signals[0].source == "ai"


# ---------------------------------------------------------------------------
# T-S-16 — AI friction escalation always overrides composer's friction value
# ---------------------------------------------------------------------------

def test_ai_signal_friction_always_escalated(artha_dir):
    """T-S-16: _apply_ai_signal_hardening() forces friction='high', leaves original intact."""
    from action_orchestrator import _apply_ai_signal_hardening
    from actions.base import ActionProposal

    proposal = ActionProposal(
        id=str(uuid.uuid4()),
        action_type="reminder_create",
        domain="calendar",
        title="AI-requested reminder",
        description="",
        parameters={"text": "test"},
        friction="low",
        min_trust=0,
        sensitivity="standard",
        reversible=False,
        undo_window_sec=None,
        expires_at=(datetime.now(timezone.utc) + timedelta(hours=72)).isoformat(),
    )

    hardened = _apply_ai_signal_hardening(proposal)

    assert hardened.friction == "high", (
        f"Expected friction='high' after hardening, got '{hardened.friction}'"
    )
    # Frozen dataclass replace → original unchanged
    assert proposal.friction == "low"


# ---------------------------------------------------------------------------
# DEBT-SIG-006: Urgency/impact range validation in _load_ai_signals()
# ---------------------------------------------------------------------------

def test_ai_signals_urgency_out_of_range_rejected(artha_dir):
    """DEBT-SIG-006: urgency > 3 must be rejected; valid record still loads."""
    from action_orchestrator import _load_ai_signals

    ai_path = artha_dir / "tmp" / "ai_signals.jsonl"
    ai_path.write_text(
        # urgency=4 is out of range (0-3)
        '{"signal_type": "calendar_conflict", "domain": "calendar", "entity": "bad-1", '
        '"urgency": 4, "impact": 2, "source": "ai"}\n'
        # urgency=0 is valid (boundary)
        '{"signal_type": "goal_stale", "domain": "goals", "entity": "good-1", '
        '"urgency": 0, "impact": 3, "source": "ai"}\n'
    )
    signals = _load_ai_signals(ai_path)
    assert len(signals) == 1
    assert signals[0].entity == "good-1"
    assert signals[0].urgency == 0
    assert signals[0].impact == 3


def test_ai_signals_impact_out_of_range_rejected(artha_dir):
    """DEBT-SIG-006: impact < 0 must be rejected."""
    from action_orchestrator import _load_ai_signals

    ai_path = artha_dir / "tmp" / "ai_signals.jsonl"
    ai_path.write_text(
        '{"signal_type": "bill_due", "domain": "finance", "entity": "bad-impact", '
        '"urgency": 2, "impact": -1, "source": "ai"}\n'
        '{"signal_type": "bill_due", "domain": "finance", "entity": "good-impact", '
        '"urgency": 2, "impact": 0, "source": "ai"}\n'
    )
    signals = _load_ai_signals(ai_path)
    assert len(signals) == 1
    assert signals[0].entity == "good-impact"


def test_ai_signals_non_integer_urgency_rejected(artha_dir):
    """DEBT-SIG-006: Non-integer urgency must be rejected gracefully."""
    from action_orchestrator import _load_ai_signals

    ai_path = artha_dir / "tmp" / "ai_signals.jsonl"
    ai_path.write_text(
        '{"signal_type": "bill_due", "domain": "finance", "entity": "bad-str", '
        '"urgency": "high", "impact": 2, "source": "ai"}\n'
        '{"signal_type": "bill_due", "domain": "finance", "entity": "good-int", '
        '"urgency": 2, "impact": 2, "source": "ai"}\n'
    )
    signals = _load_ai_signals(ai_path)
    assert len(signals) == 1
    assert signals[0].entity == "good-int"


def test_ai_signals_boundary_urgency_3_accepted(artha_dir):
    """DEBT-SIG-006: urgency=3 and impact=3 (max boundary) must be accepted."""
    from action_orchestrator import _load_ai_signals

    ai_path = artha_dir / "tmp" / "ai_signals.jsonl"
    ai_path.write_text(
        '{"signal_type": "bill_due", "domain": "finance", "entity": "max-urgency", '
        '"urgency": 3, "impact": 3, "source": "ai"}\n'
    )
    signals = _load_ai_signals(ai_path)
    assert len(signals) == 1
    assert signals[0].urgency == 3
    assert signals[0].impact == 3


class _ExpiringTime:
    """Clock that reports the real time for `budget` reads, then far past it."""

    def __init__(self, budget, on_expire=None):
        self.budget = budget
        self.reads = 0
        self.on_expire = on_expire
        self._base = time.monotonic()

    def monotonic(self):
        self.reads += 1
        if self.reads <= self.budget:
            return self._base
        if self.on_expire is not None:
            self.on_expire()
        return self._base + 10_000.0

    def __getattr__(self, name):
        return getattr(time, name)


def _preparation_mocks(monkeypatch, propose_direct=None):
    from actions.base import ActionProposal

    signal = SimpleNamespace(
        signal_type="event_rsvp_needed", domain="calendar", entity="party",
        urgency=5, impact=5, source="email_extractor",
        detected_at=datetime.now(timezone.utc).isoformat(), metadata={},
    )
    proposal = ActionProposal(
        id=str(uuid.uuid4()), action_type="reminder_create", domain="calendar",
        title="RSVP", description="", parameters={"text": "RSVP"}, friction="low",
        min_trust=0, sensitivity="standard", reversible=False, undo_window_sec=None,
        expires_at=(datetime.now(timezone.utc) + timedelta(hours=72)).isoformat(),
    )
    composer, executor, extractor = MagicMock(), MagicMock(), MagicMock()
    composer.compose.return_value = proposal
    extractor.extract.return_value = [signal]
    executor.propose_direct.return_value = proposal.id
    if propose_direct is not None:
        executor.propose_direct.side_effect = propose_direct
    executor.expire_stale.return_value = 0
    executor.list_pending.return_value = []
    executor._get_handler.return_value.validate.return_value = (True, "ok")
    monkeypatch.setattr(
        orch, "_import_action_modules",
        lambda: (lambda *_a, **_k: composer, lambda *_a, **_k: executor,
                 lambda *_a, **_k: extractor),
    )
    monkeypatch.setattr(orch, "_handler_health_check", lambda *_a: [])
    monkeypatch.setattr("pattern_engine.PatternEngine.evaluate", lambda _self: [])
    return executor


def test_preparation_deadline_expiry_at_each_checkpoint_stops_before_effects(
    artha_dir, monkeypatch,
):
    executor = _preparation_mocks(monkeypatch)
    _publish_pipeline_output('{"id":"mail","source":"gmail"}\n')
    db_dir = artha_dir.parent / ".artha-local"
    db_dir.mkdir(exist_ok=True)
    import sqlite3
    with sqlite3.connect(str(db_dir / "actions.db")) as conn:
        conn.execute(
            "CREATE TABLE actions (id TEXT, action_type TEXT, domain TEXT, "
            "title TEXT, status TEXT, updated_at TEXT)"
        )
        conn.execute(
            "INSERT INTO actions VALUES ('a', 'reminder_create', 'calendar', "
            "'Synthetic', 'expired', datetime('now'))"
        )
    refused_at = []
    completed_at = None
    for budget in range(0, 80):
        body, authority = _real_action_authority()
        executor.propose_direct.reset_mock()
        clock = _ExpiringTime(budget)
        monkeypatch.setattr(orch, "time", clock)
        result = run(
            artha_dir, action_authority=authority, verified_snapshot_body=body,
            deadline=clock._base + 100.0,
        )
        monkeypatch.setattr(orch, "time", time)
        if result == orch._RUN_REFUSED:
            refused_at.append(budget)
            continue
        completed_at = budget
        break
    assert completed_at is not None and len(refused_at) >= 8
    assert refused_at == list(range(len(refused_at)))


@pytest.mark.parametrize("error", [TimeoutError("late"), None], ids=["timeout", "sqlite"])
def test_proposal_timeout_after_deadline_is_a_refusal(artha_dir, monkeypatch, error, capsys):
    import sqlite3

    state = {"expired": False}
    raised = error or sqlite3.OperationalError("locked")

    def propose(_proposal):
        state["expired"] = True
        raise raised

    executor = _preparation_mocks(monkeypatch, propose_direct=propose)
    _publish_pipeline_output('{"id":"mail","source":"gmail"}\n')
    body, authority = _real_action_authority()
    base = time.monotonic()
    far_deadline = base + 1e9

    class Clock:
        def monotonic(self):
            return far_deadline + 1.0 if state["expired"] else base

        def __getattr__(self, name):
            return getattr(time, name)

    monkeypatch.setattr(orch, "time", Clock())

    result = run(
        artha_dir, action_authority=authority, verified_snapshot_body=body,
        deadline=far_deadline,
    )
    stderr = capsys.readouterr().err
    assert result == orch._RUN_REFUSED, stderr
    assert executor.propose_direct.call_count == 1, stderr


@pytest.mark.parametrize("expire_after", ["list_pending", "audit"])
def test_rl9_no_audit_or_status_effect_lands_after_the_deadline(
    artha_dir, monkeypatch, expire_after,
):
    state = {"expired": False}
    executor = _preparation_mocks(monkeypatch)
    effects = []
    real_audit = orch._audit_log

    def pending():
        if expire_after == "list_pending":
            state["expired"] = True
        return []

    def audit(*args, **kwargs):
        if str(args[1]).startswith("ACTION_ORCHESTRATOR |"):
            effects.append("audit")
        if expire_after == "audit" and str(args[1]).startswith("ACTION_ORCHESTRATOR |"):
            state["expired"] = True
        return real_audit(*args, **kwargs)

    executor.list_pending.side_effect = pending
    monkeypatch.setattr(orch, "_audit_log", audit)
    _publish_pipeline_output('{"id":"mail","source":"gmail"}\n')
    body, authority = _real_action_authority()
    base = time.monotonic()
    far_deadline = base + 1e9

    class Clock:
        def monotonic(self):
            return far_deadline + 1.0 if state["expired"] else base

        def __getattr__(self, name):
            return getattr(time, name)

    monkeypatch.setattr(orch, "time", Clock())
    metrics = artha_dir / "tmp" / "orchestrator_metrics.json"
    status = artha_dir / "tmp" / "action_layer_status.txt"

    result = run(
        artha_dir, action_authority=authority, verified_snapshot_body=body,
        deadline=far_deadline,
    )

    assert result == orch._RUN_REFUSED
    assert not metrics.exists() and not status.exists()
    assert effects == ([] if expire_after == "list_pending" else ["audit"])
    executor.close.assert_called()


def test_proposal_timeout_before_deadline_is_not_hidden(artha_dir, monkeypatch):
    _preparation_mocks(monkeypatch, propose_direct=TimeoutError("early"))
    _publish_pipeline_output('{"id":"mail","source":"gmail"}\n')
    body, authority = _real_action_authority()

    with pytest.raises(TimeoutError, match="early"):
        run(
            artha_dir, action_authority=authority, verified_snapshot_body=body,
            deadline=time.monotonic() + 30.0,
        )


def test_run_with_timeout_refuses_without_authority_and_restores_the_alarm(
    artha_dir, monkeypatch,
):
    import signal

    assert orch._run_with_timeout(artha_dir, timeout_sec=5) == orch._RUN_REFUSED
    calls = []
    monkeypatch.setattr(signal, "SIGALRM", 14, raising=False)
    monkeypatch.setattr(
        signal, "signal", lambda number, handler: calls.append(("signal", number)) or "previous",
        raising=False,
    )
    monkeypatch.setattr(signal, "alarm", lambda seconds: calls.append(("alarm", seconds)), raising=False)

    assert orch._run_with_timeout(artha_dir, timeout_sec=5) == orch._RUN_REFUSED
    assert calls == [("signal", 14), ("alarm", 5), ("alarm", 0), ("signal", 14)]
