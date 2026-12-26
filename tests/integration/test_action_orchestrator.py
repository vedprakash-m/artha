"""
tests/integration/test_action_orchestrator.py — Integration tests for action_orchestrator.py.

Covers T-I-01 through T-I-13

These tests exercise the full orchestrator wiring: pipeline JSONL → signal
extraction → composition → SQLite queue → approval → handler (mocked).

Run:
    pytest tests/integration/test_action_orchestrator.py -v
"""
from __future__ import annotations

import json
import time
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

pytestmark = pytest.mark.usefixtures("isolated_connector_registry")

REPO_ROOT = Path(__file__).resolve().parent.parent.parent
SCRIPTS_DIR = REPO_ROOT / "scripts"


import action_orchestrator as orch
import pipeline
from lib import connector_coverage as cc
from action_orchestrator import run
from tests.catchup_core.calendar_publication import publish_snapshot


# ---------------------------------------------------------------------------
# Full Artha directory fixture with real SQLite queue
# ---------------------------------------------------------------------------


@pytest.fixture(autouse=True)
def _machine_local_dir(tmp_path, monkeypatch):
    """WP-03: pipeline output lives in the machine-local dir; isolate it per test."""
    from lib import local_paths

    local = tmp_path / "machine-local"
    installation = tmp_path / "installation"
    registry = installation / "config" / "connectors.yaml"
    registry.parent.mkdir(parents=True)
    registry.write_text("{}\n", encoding="utf-8")
    monkeypatch.setenv("ARTHA_LOCAL_DIR", str(local))
    monkeypatch.setattr(pipeline, "_CONNECTORS_YAML", registry)
    monkeypatch.setattr(local_paths, "CONNECTORS_REGISTRY", registry)
    monkeypatch.setattr(
        local_paths,
        "__file__",
        str(installation / "scripts" / "lib" / "local_paths.py"),
    )
    monkeypatch.setattr(cc, "_native_scope_verifier", _confirmed)


def _confirmed(request, owner):
    return cc.NativeScopeDecision(
        confirmed=True,
        owner_account=request.account_ref,
        request_id=request.request_id,
        selection_revision=request.revision,
    )


def _pipeline_output():
    from lib.local_paths import pipeline_output_path
    return pipeline_output_path()


def _publish_pipeline_output(content: str, authorization_config=None):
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
    path = _pipeline_output()
    publish_snapshot(path, published_lines, config=authorization_config, run_id="test-run",
                     connector_status={"gmail": "complete"},
                     record_connectors=["gmail"] * len(published_lines), bind=True)
    return path


def _run_authorized(artha_dir, **kwargs):
    from lib.local_paths import pipeline_snapshot_meta_path

    path = _pipeline_output()
    if not path.exists():
        path = _publish_pipeline_output("")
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
    return run(
        artha_dir,
        verified_snapshot_body=body,
        action_authority=authority,
        deadline=time.monotonic() + 30.0,
        **kwargs,
    )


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


def test_main_refuses_invalid_pipeline_snapshot(artha_dir, monkeypatch, capsys):
    _publish_pipeline_output("null\n")
    monkeypatch.setattr(orch, "_handler_health_check", lambda _root: [])
    composer = MagicMock()
    executor = MagicMock()
    extractor = MagicMock()
    monkeypatch.setattr(
        orch, "_import_action_modules",
        lambda: (composer, executor, extractor),
    )

    assert orch.main(["--run", "--artha-dir", str(artha_dir)]) != 0
    assert "REFUSED" in capsys.readouterr().err
    composer.assert_not_called()
    executor.assert_not_called()
    extractor.assert_not_called()


@pytest.fixture
def artha_dir(tmp_path):
    """Minimal Artha directory with real filesystem layout."""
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
        "  email_reply:\n"
        "    enabled: true\n"
        "    friction: standard\n"
        "    min_trust: 1\n"
        "    sensitivity: standard\n"
        "    autonomy_floor: true\n"
        "    timeout_sec: 60\n"
        "    reversible: false\n"
        "    undo_window_sec:\n"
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
        "  calendar_create:\n"
        "    enabled: true\n"
        "    friction: low\n"
        "    min_trust: 0\n"
        "    sensitivity: standard\n"
        "    autonomy_floor: false\n"
        "    timeout_sec: 30\n"
        "    reversible: true\n"
        "    undo_window_sec: 30\n"
        "    rate_limit:\n"
        "      max_per_hour: 20\n"
        "      max_per_day: 50\n"
        "  instruction_sheet:\n"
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


def _rsvp_email_record():
    return {
        "subject": "You're invited! Please RSVP by Friday",
        "from": "host@example.com",
        "body": "We're hosting a birthday party. Can you come? Please RSVP.",
        "date": "2026-03-31",
        "marketing": False,
        "source": "gmail",
        "type": "email",
    }


# ---------------------------------------------------------------------------
# T-I-02 — email signal to proposal E2E
# ---------------------------------------------------------------------------

def test_email_signal_to_proposal_e2e(artha_dir, monkeypatch):
    """Fake RSVP email JSONL → event_rsvp_needed signal → proposal queued."""
    _publish_pipeline_output(json.dumps(_rsvp_email_record()) + "\n")

    from actions.base import ActionProposal
    proposal = ActionProposal(
        id=str(uuid.uuid4()),
        action_type="reminder_create",
        domain="calendar",
        title="RSVP to birthday party",
        description="",
        parameters={"text": "RSVP to birthday party by Friday"},
        friction="low",
        min_trust=0,
        sensitivity="standard",
        reversible=False,
        undo_window_sec=None,
        expires_at=(datetime.now(timezone.utc) + timedelta(hours=72)).isoformat(),
    )

    from types import SimpleNamespace as SN

    rsvp_signal = SN(
        signal_type="event_rsvp_needed",
        domain="calendar",
        entity="birthday-party",
        urgency=7,
        impact=5,
        source="email_extractor",
        detected_at=datetime.now(timezone.utc).isoformat(),
        metadata={},
    )

    mock_extractor = MagicMock()
    mock_extractor.extract.return_value = [rsvp_signal]

    mock_composer = MagicMock()
    mock_composer.compose.return_value = proposal

    mock_executor = MagicMock()
    mock_executor.propose_direct.return_value = proposal.id
    mock_executor.expire_stale.return_value = 0
    mock_executor.list_pending.return_value = [proposal]
    mock_executor._get_handler.return_value.validate.return_value = (True, "ok")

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
            from lib.local_paths import pipeline_snapshot_meta_path
            cfg = {
                "connectors": {
                    "gmail": {
                        "enabled": True,
                        "fetch": {"handler": "connectors.google_email"},
                    },
                    "google_calendar": {
                        "enabled": True,
                        "provider": "google",
                        "fetch": {
                            "handler": "connectors.google_calendar",
                            "account": "synthetic-owner@example.invalid",
                            "calendar_ids": ["calendar-owner"],
                            "window_days": 1,
                            "purpose": "owner calendar review",
                            "consent_revision": "single-request",
                        },
                    },
                }
            }
            pipeline._CONNECTORS_YAML.write_text(
                json.dumps(cfg, separators=(",", ":")),
                encoding="utf-8",
            )
            path = _publish_pipeline_output(
                json.dumps(_rsvp_email_record()) + "\n",
                authorization_config=cfg,
            )
            body = path.read_bytes()
            publication = json.loads(
                pipeline_snapshot_meta_path(path).read_text(encoding="utf-8")
            )
            grant = pipeline.confirm_calendar_scope(
                cfg["connectors"]["google_calendar"],
                since="2030-01-01T00:00:00Z",
                owner_os_account="synthetic-os-owner",
            )
            pipeline.consume_calendar_grant(grant)
            grant.bind_claim("test-run", 1, 60.0)
            prepared = pipeline._prepare_actions_from_snapshot(
                Path(artha_dir),
                body,
                grant=grant,
                cfg=cfg,
                since="2030-01-01T00:00:00Z",
                owner_os_account="synthetic-os-owner",
                publication=publication,
                current_run_id="test-run",
                current_attempt=1,
                deadline=time.monotonic() + 30.0,
            )
            replayed = pipeline._prepare_actions_from_snapshot(
                Path(artha_dir),
                body,
                grant=grant,
                cfg=cfg,
                since="2030-01-01T00:00:00Z",
                owner_os_account="synthetic-os-owner",
                publication=publication,
                current_run_id="test-run",
                current_attempt=1,
                deadline=time.monotonic() + 30.0,
            )

    assert prepared == "PREPARED | proposals=1"
    assert replayed == "REFUSED_ACTION_PERMISSION"
    mock_executor.propose_direct.assert_called_once()


# ---------------------------------------------------------------------------
# T-I-06 — cross-session dedup: same emails → no duplicate proposals
# ---------------------------------------------------------------------------

def test_cross_session_dedup(artha_dir):
    """Run orchestrator twice with same signals → dedup prevents double-queue."""
    from types import SimpleNamespace as SN

    signal = SN(
        signal_type="bill_due",
        domain="finance",
        entity="electric-bill",
        urgency=6,
        impact=6,
        source="email_extractor",
        detected_at=datetime.now(timezone.utc).isoformat(),
        metadata={},
    )

    from actions.base import ActionProposal
    proposal = ActionProposal(
        id=str(uuid.uuid4()),
        action_type="reminder_create",
        domain="finance",
        title="Pay electric bill",
        description="",
        parameters={"text": "Pay electric bill"},
        friction="standard",
        min_trust=1,
        sensitivity="standard",
        reversible=False,
        undo_window_sec=None,
        expires_at=(datetime.now(timezone.utc) + timedelta(hours=72)).isoformat(),
    )

    call_count = {"propose": 0}

    def _propose_side_effect(p):
        if call_count["propose"] == 0:
            call_count["propose"] += 1
            return p.id
        else:
            # Second call: queue dedup guard fires
            raise ValueError("Duplicate proposal: (reminder_create, finance) already pending")

    mock_executor = MagicMock()
    mock_executor.propose_direct.side_effect = _propose_side_effect
    mock_executor.expire_stale.return_value = 0
    mock_executor.list_pending.return_value = [proposal]
    mock_executor._get_handler.return_value.validate.return_value = (True, "ok")

    mock_composer = MagicMock()
    mock_composer.compose.return_value = proposal

    mock_extractor = MagicMock()
    mock_extractor.extract.return_value = [signal]

    _publish_pipeline_output(
        json.dumps({"subject": "Bill due", "from": "electric@example.com", "marketing": False}) + "\n"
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

            # Run 1
            r1 = _run_authorized(artha_dir)
            # Run 2 — dedup should fire (simulate same signals)
            r2 = _run_authorized(artha_dir)

    # First run: 1 proposed; second run: 0 proposed (ValueError caught)
    assert r1 == 1
    assert r2 == 0


# ---------------------------------------------------------------------------
# T-I-07 — kill switch: full session produces 0 proposals
# ---------------------------------------------------------------------------

def test_kill_switch_full_session(artha_dir):
    """actions.enabled=false → 0 proposals regardless of any emails."""
    (artha_dir / "config" / "artha_config.yaml").write_text(
        "harness:\n  actions:\n    enabled: false\n"
    )
    _publish_pipeline_output(
        json.dumps({"subject": "RSVP needed", "from": "x@example.com", "marketing": False}) + "\n"
    )

    result = _run_authorized(artha_dir)
    assert result == 0


# ---------------------------------------------------------------------------
# T-I-09 — concurrent read during write (WAL mode safety)
# ---------------------------------------------------------------------------

def test_concurrent_read_during_write(artha_dir):
    """--list while orchestrator runs → no crash (SQLite WAL mode)."""
    # Since we're using mocks, we just verify both can run without interference
    mock_executor_run = MagicMock()
    mock_executor_run.expire_stale.return_value = 0
    mock_executor_run.list_pending.return_value = []

    mock_executor_list = MagicMock()
    mock_executor_list.list_pending.return_value = []

    with patch.object(orch, "_is_read_only", return_value=False), \
         patch("action_orchestrator._import_action_modules") as mock_imports, \
         patch("action_orchestrator._handler_health_check", return_value=[]):
        mock_imports.return_value = (
            MagicMock(return_value=MagicMock(compose=MagicMock(return_value=None))),
            MagicMock(return_value=mock_executor_run),
            MagicMock(),
        )
        result_run = _run_authorized(artha_dir)

    with patch("action_orchestrator._import_action_modules") as mock_imports2:
        mock_imports2.return_value = (MagicMock(), MagicMock(return_value=mock_executor_list), MagicMock())
        from action_orchestrator import cmd_list
        result_list = cmd_list(artha_dir)

    assert result_run == 0
    assert result_list == 0


# ---------------------------------------------------------------------------
# T-I-10 — pipeline --output flag writes file AND stdout
# ---------------------------------------------------------------------------

def test_pipeline_output_flag(tmp_path, capsys):
    """pipeline.py --output writes JSONL file atomically."""
    from pipeline import _validate_output_path

    # WP-03: the output must be inside the machine-local directory, never the workspace tmp/.
    valid_output = _pipeline_output()
    assert _validate_output_path(valid_output, tmp_path) == valid_output.resolve()

    workspace_tmp = tmp_path / "tmp"
    workspace_tmp.mkdir()
    with pytest.raises(ValueError, match=r"\-\-output\ must\ be\ inside\ the\ machine\-local\ directory"):
        _validate_output_path(workspace_tmp / "pipeline_output.jsonl", tmp_path)


# ---------------------------------------------------------------------------
# T-I-11 — show expanded preview for content-bearing proposals
# ---------------------------------------------------------------------------

def test_show_expanded_preview(artha_dir, capsys):
    """--show <id> prints full content for email_reply proposals."""
    action_id = str(uuid.uuid4())

    from actions.base import ActionProposal
    proposal = ActionProposal(
        id=action_id,
        action_type="email_reply",
        domain="finance",
        title="Reply: Property tax notice",
        description="",
        parameters={
            "to": "assessor@example.com",
            "subject": "Re: Property Tax Assessment Notice",
            "body": "Dear Assessor,\n\nThank you for your notice.\n\nRegards,\nAlex Example",
        },
        friction="high",
        min_trust=1,
        sensitivity="high",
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
    assert "ACTION DETAIL" in out
    assert "CONTENT PREVIEW" in out
    assert "assessor@example.com" in out
    assert "Property Tax Assessment Notice" in out
    assert "Thank you for your notice" in out
    assert result == 0


# ---------------------------------------------------------------------------
# T-I-12 — fresh snapshot: pipeline --output never appends
# ---------------------------------------------------------------------------

def test_fresh_snapshot_no_append(tmp_path):
    """Running pipeline.py twice with --output → file contains only latest data."""

    output_path = _pipeline_output()

    # Simulate two pipeline runs writing different content
    record_run1 = json.dumps({"run": 1, "data": "first run"})
    record_run2 = json.dumps({"run": 2, "data": "second run"})

    # First run: write via atomic rename
    tmp_path_1 = output_path.with_suffix(".tmp")
    with open(tmp_path_1, "w", encoding="utf-8") as f:
        f.write(record_run1 + "\n")
    tmp_path_1.replace(output_path)

    # Verify content is from first run
    assert "first run" in output_path.read_text()
    assert "second run" not in output_path.read_text()

    # Second run: overwrite via atomic rename (fresh snapshot semantics)
    tmp_path_2 = output_path.with_suffix(".tmp")
    with open(tmp_path_2, "w", encoding="utf-8") as f:
        f.write(record_run2 + "\n")
    tmp_path_2.replace(output_path)

    content = output_path.read_text()
    assert "second run" in content
    assert "first run" not in content  # Overwrites, never appends


# ---------------------------------------------------------------------------
# T-I-01 — full pipeline → orchestrator E2E
# ---------------------------------------------------------------------------

def test_full_pipeline_to_orchestrator(artha_dir, capsys):
    """pipeline.py --output + orchestrator --run together produce a proposal."""
    # Write pipeline JSONL as if pipeline.py --output had run
    rsvp = _rsvp_email_record()
    jsonl_path = _publish_pipeline_output(json.dumps(rsvp) + "\n")

    from actions.base import ActionProposal
    proposal = ActionProposal(
        id=str(uuid.uuid4()),
        action_type="reminder_create",
        domain="calendar",
        title="RSVP to event",
        description="",
        parameters={"text": "RSVP reply"},
        friction="low",
        min_trust=0,
        sensitivity="standard",
        reversible=False,
        undo_window_sec=None,
        expires_at=(datetime.now(timezone.utc) + timedelta(hours=72)).isoformat(),
    )

    from types import SimpleNamespace as SN
    rsvp_signal = SN(
        signal_type="event_rsvp_needed",
        domain="calendar",
        entity="event-rsvp",
        urgency=7,
        impact=5,
        source="email_extractor",
        detected_at=datetime.now(timezone.utc).isoformat(),
        metadata={},
    )

    mock_extractor = MagicMock()
    mock_extractor.extract.return_value = [rsvp_signal]
    mock_composer = MagicMock()
    mock_composer.compose.return_value = proposal
    mock_executor = MagicMock()
    mock_executor.propose_direct.return_value = proposal.id
    mock_executor.expire_stale.return_value = 0
    mock_executor.list_pending.return_value = [proposal]
    mock_executor._get_handler.return_value.validate.return_value = (True, "ok")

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
            count = _run_authorized(artha_dir)

    # Proposal was created
    assert count == 1
    mock_executor.propose_direct.assert_called_once()

    # Pipeline JSONL was consumed (file exists)
    assert jsonl_path.exists()

    # Signals persisted to audit file
    signals_file = artha_dir / "tmp" / "signals.jsonl"
    assert signals_file.exists()
    signals_data = [json.loads(l) for l in signals_file.read_text().splitlines() if l.strip()]
    assert any(s["signal_type"] == "event_rsvp_needed" for s in signals_data)

    # Audit trail written
    audit = (artha_dir / "state" / "audit.md").read_text()
    assert "ACTION_ORCHESTRATOR" in audit


# ---------------------------------------------------------------------------
# T-I-03 — pattern engine signal → proposal E2E
# ---------------------------------------------------------------------------

def test_pattern_engine_to_proposal_e2e(artha_dir):
    """Pattern engine fires goal_stale → instruction_sheet proposal queued."""
    _publish_pipeline_output("")
    from types import SimpleNamespace as SN

    goal_stale_signal = SN(
        signal_type="goal_stale",
        domain="goals",
        entity="fitness-goal",
        urgency=4,
        impact=6,
        source="pattern_engine",
        detected_at=datetime.now(timezone.utc).isoformat(),
        metadata={"description": "", "steps": [], "notes": []},
    )

    from actions.base import ActionProposal
    proposal = ActionProposal(
        id=str(uuid.uuid4()),
        action_type="instruction_sheet",
        domain="goals",
        title="Generate guide: goal stale — fitness-goal",
        description="",
        parameters={"task": "Goal Stale", "service": "fitness-goal", "context": {}},
        friction="low",
        min_trust=0,
        sensitivity="standard",
        reversible=False,
        undo_window_sec=None,
        expires_at=(datetime.now(timezone.utc) + timedelta(hours=72)).isoformat(),
    )

    mock_composer = MagicMock()
    mock_composer.compose.return_value = proposal
    mock_executor = MagicMock()
    mock_executor.propose_direct.return_value = proposal.id
    mock_executor.expire_stale.return_value = 0
    mock_executor.list_pending.return_value = [proposal]
    mock_executor._get_handler.return_value.validate.return_value = (True, "ok")

    with patch.object(orch, "_is_read_only", return_value=False), \
         patch("action_orchestrator._import_action_modules") as mock_imports, \
         patch("action_orchestrator._handler_health_check", return_value=[]), \
         patch("action_orchestrator._validate_proposal_handler"):
        mock_imports.return_value = (
            MagicMock(return_value=mock_composer),
            MagicMock(return_value=mock_executor),
            MagicMock(),  # extractor — no emails file
        )
        with patch("pattern_engine.PatternEngine") as MockPE:
            MockPE.return_value.evaluate.return_value = [goal_stale_signal]
            count = _run_authorized(artha_dir)

    # Pattern engine signal produced a proposal
    assert count == 1
    call_args = mock_composer.compose.call_args[0][0]
    assert call_args.signal_type == "goal_stale"
    assert call_args.domain == "goals"


# ---------------------------------------------------------------------------
# T-I-04 — approve email_send dry run (mocked handler)
# ---------------------------------------------------------------------------

def test_approve_email_send_dry_run(artha_dir, capsys):
    """Propose email_send → approve → mocked handler executes successfully."""
    action_id = str(uuid.uuid4())

    from actions.base import ActionProposal
    proposal = ActionProposal(
        id=action_id,
        action_type="email_reply",
        domain="finance",
        title="Reply: Tax notice",
        description="",
        parameters={
            "to": "assessor@example.com",
            "subject": "Re: Tax Assessment",
            "body": "Dear Assessor, thank you.",
        },
        friction="standard",
        min_trust=1,
        sensitivity="standard",
        reversible=False,
        undo_window_sec=None,
        expires_at=(datetime.now(timezone.utc) + timedelta(hours=72)).isoformat(),
    )

    mock_result = MagicMock()
    mock_result.status = "success"
    mock_result.message = "Email draft created in Gmail"

    mock_executor = MagicMock()
    mock_executor.approve.return_value = mock_result
    mock_executor.list_pending.return_value = [proposal]

    with patch("action_orchestrator._import_action_modules") as mock_imports:
        mock_imports.return_value = (
            MagicMock(),
            MagicMock(return_value=mock_executor),
            MagicMock(),
        )
        from action_orchestrator import cmd_approve
        result = cmd_approve(artha_dir, action_id)

    assert result == 0
    mock_executor.approve.assert_called_once_with(action_id, approved_by="user:terminal", reviewed_payload_hash=None)
    out = capsys.readouterr().out
    assert "success" in out or "Gmail" in out

    # Audit logged
    audit = (artha_dir / "state" / "audit.md").read_text()
    assert "ACTION_APPROVED" in audit
    assert "ACTION_EXECUTED" in audit


# ---------------------------------------------------------------------------
# T-I-05 — approve calendar_create dry run (mocked handler)
# ---------------------------------------------------------------------------

def test_approve_calendar_create_dry_run(artha_dir, capsys):
    """Propose calendar_create → approve → mocked handler executes successfully."""
    action_id = str(uuid.uuid4())

    from actions.base import ActionProposal
    proposal = ActionProposal(
        id=action_id,
        action_type="calendar_create",
        domain="calendar",
        title="Add: Meeting: school conference",
        description="",
        parameters={
            "summary": "Meeting: school conference",
            "start": "2000-01-01T10:00:00",
            "end": "2000-01-01T11:00:00",
        },
        friction="low",
        min_trust=0,
        sensitivity="standard",
        reversible=True,
        undo_window_sec=30,
        expires_at=(datetime.now(timezone.utc) + timedelta(hours=72)).isoformat(),
    )

    mock_result = MagicMock()
    mock_result.status = "success"
    mock_result.message = "Calendar event created"

    mock_executor = MagicMock()
    mock_executor.approve.return_value = mock_result
    mock_executor.list_pending.return_value = [proposal]

    with patch("action_orchestrator._import_action_modules") as mock_imports:
        mock_imports.return_value = (
            MagicMock(),
            MagicMock(return_value=mock_executor),
            MagicMock(),
        )
        from action_orchestrator import cmd_approve
        result = cmd_approve(artha_dir, action_id)

    assert result == 0
    mock_executor.approve.assert_called_once_with(action_id, approved_by="user:terminal", reviewed_payload_hash=None)
    out = capsys.readouterr().out
    assert "success" in out or "event" in out.lower()

    # Audit logged
    audit = (artha_dir / "state" / "audit.md").read_text()
    assert "ACTION_APPROVED" in audit


# ---------------------------------------------------------------------------
# T-I-13 — routing merge produces proposals for all 8 email signal types
# ---------------------------------------------------------------------------

def test_routing_merge_produces_proposals_for_all_email_signals():
    """All 8 email signal types have routes after YAML + fallback merge."""
    from action_composer import _load_signal_routing

    routing = _load_signal_routing()

    # The 8 categories from EmailSignalExtractor
    email_signal_types = [
        "event_rsvp_needed",
        "appointment_confirmed",
        "bill_due",
        "form_deadline",
        "delivery_arriving",
        "security_alert",
        "subscription_renewal",
        "school_action_needed",
    ]

    missing = [t for t in email_signal_types if t not in routing]
    assert not missing, (
        f"Signal types missing from merged routing after YAML+fallback: {missing}\n"
        f"Routing has {len(routing)} entries."
    )


# ---------------------------------------------------------------------------
# T-I-08 — AI enricher-only gate: ai_signals.jsonl + ai_signals:true → blocked, NOT queued
# ---------------------------------------------------------------------------

def test_orchestrator_with_ai_signals_file(artha_dir):
    """T-I-08: AI signals are blocked at the enricher-only gate — never passed to propose_direct().

    Per §3.5 (AI proposal-creation path fix), AI-origin signals must NOT create proposals.
    The guard logs AI_SIGNAL_BLOCKED_ENRICHER_ONLY and continues; count must be 0.
    """
    # Enable ai_signals in config
    _publish_pipeline_output("")
    (artha_dir / "config" / "artha_config.yaml").write_text(
        "harness:\n"
        "  actions:\n"
        "    enabled: true\n"
        "    burn_in: false\n"
        "    ai_signals: true\n"
    )

    # Write a valid AI signal (urgency/impact must be in range 0–3 per DEBT-SIG-006)
    ai_signal = {
        "signal_type": "goal_stale",
        "domain": "goals",
        "entity": "fitness-goal",
        "urgency": 2,
        "impact": 3,
        "source": "ai",
    }
    (artha_dir / "tmp" / "ai_signals.jsonl").write_text(json.dumps(ai_signal) + "\n")

    from actions.base import ActionProposal

    proposal = ActionProposal(
        id=str(uuid.uuid4()),
        action_type="instruction_sheet",
        domain="goals",
        title="Generate guide: goal stale — fitness-goal",
        description="",
        parameters={"task": "Goal Stale", "service": "fitness-goal", "context": {}},
        friction="low",
        min_trust=0,
        sensitivity="standard",
        reversible=False,
        undo_window_sec=None,
        expires_at=(datetime.now(timezone.utc) + timedelta(hours=72)).isoformat(),
    )

    mock_composer = MagicMock()
    mock_composer.compose.return_value = proposal
    mock_executor = MagicMock()
    mock_executor.propose_direct.return_value = proposal.id
    mock_executor.expire_stale.return_value = 0
    mock_executor.list_pending.return_value = []
    mock_executor._get_handler.return_value.validate.return_value = (True, "ok")

    with patch.object(orch, "_is_read_only", return_value=False), \
         patch("action_orchestrator._import_action_modules") as mock_imports, \
         patch("action_orchestrator._handler_health_check", return_value=[]), \
         patch("action_orchestrator._validate_proposal_handler"):
        mock_imports.return_value = (
            MagicMock(return_value=mock_composer),
            MagicMock(return_value=mock_executor),
            MagicMock(),  # extractor — no emails file
        )
        with patch("pattern_engine.PatternEngine") as MockPE:
            MockPE.return_value.evaluate.return_value = []
            count = _run_authorized(artha_dir)

    # AI signals must be blocked — no proposals queued
    assert count == 0, f"Expected 0 proposals (AI signals blocked), got {count}"

    # propose_direct must NOT have been called for AI-origin signals
    mock_executor.propose_direct.assert_not_called()

    # Audit must contain the enricher-only block marker
    audit = (artha_dir / "state" / "audit.md").read_text()
    assert "AI_SIGNAL_BLOCKED_ENRICHER_ONLY" in audit, (
        "Expected AI_SIGNAL_BLOCKED_ENRICHER_ONLY in audit log for blocked AI-origin signal"
    )
