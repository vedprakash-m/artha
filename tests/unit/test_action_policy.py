"""RA-24: refused by code, not by a model's judgement."""
from __future__ import annotations

import json
import hashlib
import importlib
import dataclasses
import sys
import types
import ast
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest

from lib import action_policy  # noqa: E402
from lib.action_policy import check_policy  # noqa: E402
from unit_helpers import create_evidence_case  # noqa: E402


@pytest.fixture
def evidence_case(tmp_path, admitted_personal_scope):
    case = create_evidence_case(tmp_path)
    try:
        yield case
    finally:
        case.ledger.close()

NOW = datetime(2026, 10, 20, 12, tzinfo=timezone.utc)


def proposal(action="email_send", sensitivity="standard", expires=None, **params):
    expires = expires or (NOW + timedelta(hours=1)).isoformat()
    return SimpleNamespace(action_type=action, sensitivity=sensitivity, parameters=params, expires_at=expires)


def _provider_module(name):
    if name == "actions.calendar_create":
        return importlib.import_module("actions.calendar_create")
    if name == "actions.calendar_modify":
        return importlib.import_module("actions.calendar_modify")
    if name == "actions.reminder_create":
        return importlib.import_module("actions.reminder_create")
    if name == "actions.slack_send":
        return importlib.import_module("actions.slack_send")
    if name == "actions.todoist_sync":
        return importlib.import_module("actions.todoist_sync")
    if name == "actions.whatsapp_send":
        return importlib.import_module("actions.whatsapp_send")
    if name == "actions.apple_reminders_sync":
        return importlib.import_module("actions.apple_reminders_sync")
    if name == "actions.email_send":
        return importlib.import_module("actions.email_send")
    if name == "actions.email_reply":
        return importlib.import_module("actions.email_reply")
    assert name == "actions.todo_sync_action"
    return importlib.import_module("actions.todo_sync_action")


def test_ordinary_approved_action_passes():
    assert check_policy(proposal(to="a@example.com"), "owner", NOW) == (True, "")


def test_hand_off_tier_is_never_executed_even_when_approved():
    for kind in ("payment_send", "bank_transfer", "password_reset", "delete_permanent_file", "legal_filing", "submit_tax"):
        ok, why = check_policy(proposal(kind), "owner", NOW)
        assert not ok and "hand-off only" in why, kind
    ok, why = check_policy(proposal("custom_thing"), "owner", NOW, handoff_types=frozenset({"custom_thing"}))
    assert not ok and "instruction sheet" in why


def test_expired_unreadable_or_stale_proposals_are_refused():
    assert not check_policy(proposal(expires="2026-10-20T11:00:00Z"), "owner", NOW)[0]
    assert "cannot be read" in check_policy(proposal(expires="soon"), "owner", NOW)[1]
    assert check_policy(proposal(expires="2026-10-20T13:00:00"), "owner", NOW)[0]            # naive means UTC


def test_standing_and_automatic_approvals_only_prepare():
    for who in ("standing:weekly", "system:executor", "auto"):
        ok, why = check_policy(proposal(to="a@example.com"), who, NOW)
        assert not ok and "preparation only" in why


def test_sensitive_content_needs_exactly_one_named_recipient():
    assert not check_policy(proposal(sensitivity="high", to="doc@example.com"), "owner", NOW)[0]
    assert check_policy(proposal(sensitivity="high", to="doc@example.com"), "owner", NOW,
                        named_recipients=frozenset({"doc@example.com"}))[0]
    for to in ("a@example.com, c@example.com", ["a@example.com", "c@example.com"], "all@example.com", "team@example.com", "", None):
        params = {"to": to} if to is not None else {}
        assert not check_policy(proposal(sensitivity="critical", **params), "owner", NOW)[0], to
    assert check_policy(proposal("reminder_create", sensitivity="critical"), "owner", NOW)[0]   # not outbound
    assert check_policy(proposal(sensitivity="standard", to="a@example.com, c@example.com"), "owner", NOW)[0]


@pytest.mark.parametrize("document", [
    "actions: {}\nactions:\n  reminder_create: {enabled: true}\n"
    "live_trial: {held: []}\n",
    "actions:\n  reminder_create:\n    enabled: true\n    enabled: false\n"
    "live_trial: {held: []}\n",
    "actions:\n  reminder_create: {enabled: true}\nlive_trial:\n"
    "  held: []\n  trial: []\n  trial: [reminder_create]\n",
], ids=["top-level", "action-controls", "trial-controls"])
def test_dispatch_policy_rejects_duplicate_mapping_keys(tmp_path, document):
    config_dir = tmp_path / "config"
    config_dir.mkdir()
    (config_dir / "actions.yaml").write_text(document)

    with pytest.raises(ValueError, match="duplicate"):
        action_policy.load_dispatch_policy(tmp_path, "reminder_create")


def test_dispatch_policy_rejects_repeated_merge_directives(tmp_path):
    config_dir = tmp_path / "config"
    config_dir.mkdir()
    (config_dir / "actions.yaml").write_text(
        "defaults: &defaults\n  enabled: false\n"
        "other: &other\n  pii_check: false\n"
        "actions:\n  reminder_create:\n"
        "    <<: *defaults\n    <<: *other\n"
        "live_trial: {held: []}\n"
    )

    with pytest.raises(ValueError, match="duplicate"):
        action_policy.load_dispatch_policy(tmp_path, "reminder_create")


def test_dispatch_policy_rejects_duplicates_in_inline_merge_source(tmp_path):
    config_dir = tmp_path / "config"
    config_dir.mkdir()
    (config_dir / "actions.yaml").write_text(
        "actions:\n  reminder_create:\n"
        "    <<: {enabled: true, enabled: false}\n"
        "live_trial: {held: []}\n"
    )

    with pytest.raises(ValueError, match="duplicate"):
        action_policy.load_dispatch_policy(tmp_path, "reminder_create")


def test_dispatch_policy_rejects_duplicates_in_merge_source_sequence(tmp_path):
    config_dir = tmp_path / "config"
    config_dir.mkdir()
    (config_dir / "actions.yaml").write_text(
        "actions:\n  reminder_create:\n"
        "    <<: [{enabled: true, pii_check: false}, {audit: true, audit: false}]\n"
        "live_trial: {held: []}\n"
    )

    with pytest.raises(ValueError, match="duplicate"):
        action_policy.load_dispatch_policy(tmp_path, "reminder_create")


def test_dispatch_policy_rejects_duplicates_in_anchored_merge_source(tmp_path):
    config_dir = tmp_path / "config"
    config_dir.mkdir()
    (config_dir / "actions.yaml").write_text(
        "container:\n  defaults_holder:\n"
        "    <<: &defaults\n"
        "      enabled: false\n"
        "      enabled: true\n"
        "actions:\n  reminder_create:\n    <<: *defaults\n"
        "live_trial: {held: []}\n"
    )

    with pytest.raises(ValueError, match="duplicate"):
        action_policy.load_dispatch_policy(tmp_path, "reminder_create")


def test_dispatch_policy_allows_explicit_override_of_merged_default(tmp_path):
    config_dir = tmp_path / "config"
    config_dir.mkdir()
    (config_dir / "actions.yaml").write_text(
        "defaults: &defaults\n  enabled: false\n  pii_check: true\n"
        "actions:\n  reminder_create:\n    <<: *defaults\n    enabled: true\n"
        "live_trial: {held: []}\n"
    )

    policy = action_policy.load_dispatch_policy(tmp_path, "reminder_create")

    assert policy.config == {"enabled": True, "pii_check": True}


def test_dispatch_policy_allows_override_anchor_as_merge_source_and_alias(tmp_path):
    config_dir = tmp_path / "config"
    config_dir.mkdir()
    (config_dir / "actions.yaml").write_text(
        "defaults: &defaults\n  enabled: false\n  pii_check: true\n"
        "actions:\n  reminder_create:\n"
        "    <<: &overridden\n"
        "      <<: *defaults\n"
        "      enabled: true\n"
        "ordinary: *overridden\n"
        "live_trial: {held: []}\n"
    )

    policy = action_policy.load_dispatch_policy(tmp_path, "reminder_create")
    ordinary = action_policy.load_action_policy_yaml(
        (config_dir / "actions.yaml").read_text()
    )

    expected = {"enabled": True, "pii_check": True}
    assert policy.config == expected
    assert ordinary["ordinary"] == expected


def test_dispatch_policy_allows_bare_equals_mapping_key(tmp_path):
    config_dir = tmp_path / "config"
    config_dir.mkdir()
    (config_dir / "actions.yaml").write_text(
        "actions:\n  reminder_create:\n"
        "    enabled: true\n    =: true\n"
        "live_trial: {held: []}\n"
    )

    policy = action_policy.load_dispatch_policy(tmp_path, "reminder_create")

    assert policy.config["="] is True


def test_action_policy_rejects_complex_mapping_keys_before_construction():
    with pytest.raises(ValueError, match="mapping key"):
        action_policy.load_action_policy_yaml(
            "actions: {? [--option, value]: {enabled: true}}\n"
            "live_trial: {held: []}\n"
        )
    with pytest.raises(ValueError, match="mapping keys"):
        action_policy.load_action_policy_yaml(
            "actions: {true: {enabled: true}}\n"
            "live_trial: {held: []}\n"
        )


def test_policy_readers_refuse_duplicate_revision_after_valid_read(tmp_path):
    import action_executor
    from lib import config_loader

    config_dir = tmp_path / "config"
    config_dir.mkdir()
    path = config_dir / "actions.yaml"
    path.write_text(
        "live_trial: {held: []}\n"
        "actions:\n  reminder_create: {enabled: true}\n"
    )

    action_policy.load_dispatch_policy(tmp_path, "reminder_create")
    assert config_loader.load_config("actions", str(config_dir), strict=True)
    assert action_executor._load_action_configs(tmp_path)["reminder_create"]["enabled"] is True  # noqa: SLF001
    assert action_executor._load_held_action_types(tmp_path) == frozenset()  # noqa: SLF001

    path.write_text(
        "live_trial:\n  held: []\n  held: [reminder_create]\n"
        "actions:\n  reminder_create: {enabled: true}\n"
    )

    with pytest.raises(ValueError, match="duplicate"):
        action_policy.load_dispatch_policy(tmp_path, "reminder_create")
    with pytest.raises(ValueError, match="duplicate"):
        config_loader.load_config("actions", str(config_dir), strict=True)
    assert action_executor._load_action_configs(tmp_path) == {}  # noqa: SLF001
    assert action_executor._load_held_action_types(tmp_path) == frozenset({"*"})  # noqa: SLF001


def test_repository_action_policy_preserves_original_appointment_controls():
    root = Path(__file__).resolve().parents[2]
    policy = action_policy.load_dispatch_policy(root, "appointment_book")

    assert policy.config["pii_check"] is True
    assert policy.config["audit"] is True
    assert "params" not in policy.config


@pytest.mark.parametrize('configured', [False, True])
def test_ledger_path_uses_only_the_canonical_external_namespace(tmp_path, monkeypatch, configured):
    root = tmp_path / 'installation'
    home = tmp_path / 'home'
    monkeypatch.setattr(Path, 'home', classmethod(lambda cls: home))
    monkeypatch.delenv('ARTHA_LOCAL_DIR', raising=False)
    base = home / '.artha-local'
    if configured:
        base = tmp_path / 'private'
        monkeypatch.setenv('ARTHA_LOCAL_DIR', str(base))
    expected = base / 'catchup_core/ledger.db'
    assert action_policy._resolve_ledger_path(root, {}) == expected
    assert action_policy._resolve_ledger_path(root, {'ledger_path': str(expected)}) == expected
    with pytest.raises(ValueError, match='differs from the canonical namespace'):
        action_policy._resolve_ledger_path(root, {'ledger_path': str(tmp_path / 'substitute.db')})
    assert not base.exists()


def test_ledger_path_refuses_storage_inside_the_installation(tmp_path, monkeypatch):
    monkeypatch.setenv('ARTHA_LOCAL_DIR', str(tmp_path / 'private'))
    with pytest.raises(ValueError, match='outside the installation'):
        action_policy._resolve_ledger_path(tmp_path, {})


@pytest.mark.parametrize('stored', ['{', 'not-json'])
def test_malformed_stored_preconditions_fail_closed(stored):
    assert action_policy.verify_action_preconditions(
        proposal(), raw_row={'preconditions_json': stored}) == (False, 'action preconditions_json is malformed')


def test_caller_supplied_provider_versions_cannot_authorize_dispatch():
    item = proposal(preconditions={'provider_versions': {'synthetic-resource': 'v2'}})
    for versions in (None, {'synthetic-resource': 'v1'}, {'synthetic-resource': 'v2'}):
        ok, reason = action_policy.verify_action_preconditions(item, provider_versions=versions)
        assert not ok and 'trusted action worker' in reason
    assert action_policy.verify_action_preconditions(None, raw_row={}) == (True, '')
    ok, reason = action_policy.verify_action_preconditions(None, raw_row={
        'preconditions_json': json.dumps(item.parameters['preconditions'])},
        provider_versions={'synthetic-resource': 'v2'})
    assert not ok and 'trusted action worker' in reason


def test_core_preconditions_require_canonical_or_explicit_ledger_authority(evidence_case):
    item = evidence_case.proposal
    ok, reason = action_policy.verify_action_preconditions(item)
    assert not ok and 'canonical evidence authority' in reason
    assert action_policy.verify_action_preconditions(item, ledger=evidence_case.ledger) == (True, '')


def test_real_parent_verifier_is_selected_with_only_its_execution_context_replaced(evidence_case, monkeypatch):
    from lib import action_evidence
    entered = []

    @contextmanager
    def authorized(root):
        assert root == evidence_case.root
        entered.append(root)
        yield evidence_case.ledger, evidence_case.config, None

    monkeypatch.setattr(action_evidence, 'authorized_ledger', authorized)
    assert action_policy.verify_action_preconditions(evidence_case.proposal, evidence_case.root) == (True, '')
    consent_id = evidence_case.ledger.conn.execute('SELECT consent_id FROM consent').fetchone()[0]
    evidence_case.ledger.revoke_consent(consent_id)
    ok, reason = action_policy.verify_action_preconditions(evidence_case.proposal, evidence_case.root)
    assert not ok and 'permission generation' in reason
    assert entered == [evidence_case.root, evidence_case.root]


@pytest.mark.parametrize('missing', ['root', 'queue'])
def test_worker_context_requires_both_scoped_authorities(evidence_case, missing):
    root = None if missing == 'root' else evidence_case.root
    queue = None if missing == 'queue' else object()
    ok, reason = action_policy.verify_action_preconditions(evidence_case.proposal, root,
        evidence_context={}, evidence_queue=queue)
    assert not ok and reason == 'missing scoped action evidence authority'


def test_worker_receives_normalized_exact_review_binding(evidence_case, monkeypatch):
    from lib import action_evidence
    from catchup_core.actions import normalize_preconditions
    pre = dict(evidence_case.pre, subjects=['adult', 'adult'])
    item = SimpleNamespace(parameters={'preconditions': pre}, source_skill='catchup_core')
    stored = dict(evidence_case.pre, ledger_path=str(evidence_case.ledger._path))
    context, queue, reader = object(), object(), object()
    calls = []

    def verify(received, root, normalized, scoped, connection, head_reader):
        assert received is item and root == evidence_case.root
        assert normalized == normalize_preconditions(stored)
        assert scoped is context and connection is queue and head_reader is reader
        calls.append(normalized)

    monkeypatch.setattr(action_evidence, 'verify_worker', verify)
    assert action_policy.verify_action_preconditions(item, evidence_case.root,
        raw_row={'preconditions_json': json.dumps(stored)}, evidence_context=context,
        evidence_queue=queue, evidence_head_reader=reader) == (True, '')
    assert len(calls) == 1
    stored['permission_generation'] += 1
    ok, reason = action_policy.verify_action_preconditions(item, evidence_case.root,
        raw_row={'preconditions_json': json.dumps(stored)}, evidence_context=context, evidence_queue=queue)
    assert not ok and 'differs from the exact reviewed proposal' in reason
    assert len(calls) == 1


@pytest.mark.parametrize('origin', [{'origin': 'catchup_core'}, {'source_skill': 'catchup_core'}])
def test_stored_core_origin_cannot_omit_evidence(origin):
    ok, reason = action_policy.verify_action_preconditions(proposal(), raw_row=origin)
    assert not ok and 'require bound evidence preconditions' in reason


def test_unavailable_parent_evidence_returns_only_a_sanitized_refusal(evidence_case, monkeypatch):
    from lib import action_evidence

    def unavailable(root):
        raise RuntimeError('synthetic-sensitive-diagnostic')

    monkeypatch.setattr(action_evidence, 'authorized_ledger', unavailable)
    ok, reason = action_policy.verify_action_preconditions(evidence_case.proposal, evidence_case.root)
    assert not ok and reason == 'current evidence authorization is unavailable; review after local maintenance'
    with pytest.raises(ValueError, match='current evidence authorization is unavailable'):
        action_policy.require_action_preconditions(evidence_case.proposal, evidence_case.root)


@pytest.mark.parametrize('approver', [None, '', '   ', 7])
def test_enabled_unheld_policy_requires_an_accountable_approver(tmp_path, approver):
    policy = action_policy.DispatchPolicy(str(tmp_path), 'synthetic', {'enabled': True}, frozenset(), frozenset())
    with pytest.raises(ValueError, match='accountable approver'):
        action_policy.authorize_dispatch_policy(policy, proposal(), approver, NOW)


@pytest.mark.parametrize("change", ["disabled", "held", "unlisted", "malformed"])
def test_provider_eligibility_requires_one_complete_policy_decision(tmp_path, change):
    controls = {"trial": ["reminder_create"], "held": []}
    enabled = True
    if change == "disabled":
        enabled = False
    elif change == "held":
        controls["held"] = ["reminder_create"]
    elif change == "unlisted":
        controls["trial"] = []
    config = tmp_path / "config"
    config.mkdir()
    source = (
        f"live_trial: {json.dumps(controls)}\n"
        f"actions: {{reminder_create: {{enabled: {str(enabled).lower()}}}}}\n"
    )
    if change == "malformed":
        source = "live_trial: [malformed\n"
    (config / "actions.yaml").write_text(source, encoding="utf-8")

    assert action_policy.is_action_type_held(tmp_path, "reminder_create") is True


def test_provider_eligibility_refuses_malformed_type_and_changed_revision():
    policy = action_policy.DispatchPolicy(
        "synthetic", "current", {"enabled": True}, frozenset(), frozenset(),
        frozenset({"reminder_create"}),
    )
    with pytest.raises(ValueError, match="malformed"):
        action_policy.require_action_dispatch_eligibility(policy, " reminder_create")
    with pytest.raises(ValueError, match="changed after approval"):
        action_policy.require_action_dispatch_eligibility(
            policy, "reminder_create", expected_sha256="withdrawn",
        )


def test_verified_direct_handler_refuses_policy_changed_after_claim(tmp_path):
    config = tmp_path / "config"
    config.mkdir()
    path = config / "actions.yaml"
    path.write_text(
        "live_trial: {trial: [reminder_create], held: []}\n"
        "actions: {reminder_create: {enabled: true}}\n",
        encoding="utf-8",
    )
    revision = hashlib.sha256(path.read_bytes()).hexdigest()
    authority = {
        "action_id": "synthetic",
        "claim_id": "claim",
        "payload_hash": "hash",
        "policy_root": str(tmp_path),
        "policy_sha256": revision,
        "queue_path": str(tmp_path / "actions.db"),
        "authority_queue_id": "queue",
    }
    action_policy._mark_dispatch_verified(  # noqa: SLF001
        authority, "reminder_create"
    )
    path.write_text(path.read_text(encoding="utf-8") + "# withdrawn\n")

    assert action_policy.is_action_type_held(tmp_path, "reminder_create") is True
    action_policy._mark_dispatch_verified(  # noqa: SLF001
        {**authority, "policy_root": str(tmp_path / "missing")},
        "reminder_create",
    )
    assert action_policy.is_action_type_held(tmp_path, "reminder_create") is True


@pytest.mark.parametrize(
    ("module_name", "action_type"),
    [
        ("actions.calendar_create", "calendar_create"),
        ("actions.calendar_modify", "calendar_modify"),
        ("actions.reminder_create", "reminder_create"),
        ("actions.slack_send", "slack_send"),
        ("actions.todoist_sync", "todoist_sync"),
        ("actions.whatsapp_send", "whatsapp_send"),
        ("actions.apple_reminders_sync", "apple_reminders_sync"),
        ("actions.email_send", "email_send"),
        ("actions.email_reply", "email_reply"),
        ("actions.todo_sync_action", "todo_sync"),
    ],
)
def test_direct_provider_handlers_refuse_without_verified_worker_claim(
    module_name, action_type,
):
    module = _provider_module(module_name)
    result = module.execute(
        SimpleNamespace(id="synthetic", action_type=action_type, parameters={})
    )

    assert result.status == "failure"
    if action_type == "reminder_create":
        assert "VERIFIED_WORKER_CLAIM" in result.data["error"]
    else:
        assert "HELD" in result.data["error"]


@pytest.mark.parametrize(
    ("module_name", "action_type"),
    [
        ("actions.calendar_create", "calendar_create"),
        ("actions.calendar_modify", "calendar_modify"),
        ("actions.slack_send", "slack_send"),
        ("actions.todoist_sync", "todoist_sync"),
        ("actions.whatsapp_send", "whatsapp_send"),
    ],
)
def test_direct_provider_handlers_preserve_held_refusal(
    module_name, action_type,
):
    module = _provider_module(module_name)

    result = module.execute(
        SimpleNamespace(id="synthetic", action_type=action_type, parameters={})
    )

    assert result.status == "failure"
    assert action_type in result.data["error"].lower()


def test_direct_reminder_refuses_missing_worker_claim_before_token_access(monkeypatch):
    from actions import reminder_create

    monkeypatch.setattr(
        reminder_create, "_get_token",
        lambda: pytest.fail("missing worker claim reached credentials"),
    )

    result = reminder_create.execute(SimpleNamespace(
        id="synthetic", action_type="reminder_create", parameters={}
    ))

    assert result.status == "failure"
    assert "VERIFIED_WORKER_CLAIM" in result.data["error"]


def test_unregistered_direct_provider_surfaces_are_held_before_effect(monkeypatch):
    import gmail_send
    import publish_google_doc
    import setup_slack
    import setup_todo_lists
    from actions import whatsapp_cloud_send

    monkeypatch.setattr(
        whatsapp_cloud_send, "_get_credential",
        lambda _key: pytest.fail("WhatsApp Cloud credential access"),
    )
    monkeypatch.setattr(
        publish_google_doc, "build_service",
        lambda *_args: pytest.fail("Google Doc provider access"),
    )
    monkeypatch.setattr(
        setup_todo_lists, "_graph_request",
        lambda *_args, **_kwargs: pytest.fail("To Do provider access"),
    )

    whatsapp = whatsapp_cloud_send.WhatsAppCloudHandler().execute(
        SimpleNamespace(
            id="synthetic",
            action_type="whatsapp_cloud_send",
            parameters={},
        )
    )
    assert whatsapp.data == {"error": "WHATSAPP_CLOUD_SEND_HELD"}
    assert gmail_send.send_email("to@example.test", "Synthetic", "body")[
        "error"
    ] == "EMAIL_SEND_HELD"
    with pytest.raises(SystemExit):
        publish_google_doc.publish_to_gdoc("missing.md")
    with pytest.raises(PermissionError, match="TODO_SYNC_HELD"):
        setup_todo_lists._create_list("Synthetic", "token")  # noqa: SLF001
    assert setup_slack._send_test_message("token", "channel") is False  # noqa: SLF001


def test_unregistered_direct_provider_claims_refuse_before_effect(monkeypatch):
    import setup_slack
    import setup_todo_lists
    import publish_google_doc

    assert setup_slack._send_test_message("token", "channel") is False  # noqa: SLF001
    with pytest.raises(PermissionError, match="TODO_SYNC_HELD"):
        setup_todo_lists._create_list("Synthetic", "token")  # noqa: SLF001
    with pytest.raises(SystemExit):
        publish_google_doc.publish_to_gdoc("missing.md")


@pytest.mark.parametrize(
    ("held", "reason"),
    [(True, "TODO_SYNC_HELD"), (False, "TODO_SYNC_HELD")],
)
def test_setup_todo_lists_main_refuses_before_token_or_provider(
    monkeypatch, capsys, held, reason,
):
    import setup_todo_lists

    monkeypatch.setattr(sys, "argv", ["setup_todo_lists.py"])
    fake_oauth = types.ModuleType("setup_msgraph_oauth")
    fake_oauth.ensure_valid_token = lambda: pytest.fail("token acquired")
    monkeypatch.setitem(sys.modules, "setup_msgraph_oauth", fake_oauth)
    monkeypatch.setattr(
        setup_todo_lists,
        "_get_existing_lists",
        lambda _token: pytest.fail("provider read"),
    )

    with pytest.raises(SystemExit) as exc:
        setup_todo_lists.main()

    assert exc.value.code == 3
    assert reason in capsys.readouterr().err


def test_setup_todo_lists_dry_run_stays_inert(monkeypatch, capsys):
    import setup_todo_lists

    monkeypatch.setattr(sys, "argv", ["setup_todo_lists.py", "--dry-run"])

    setup_todo_lists.main()

    assert "DRY RUN" in capsys.readouterr().out


def test_verified_worker_authority_rejects_incomplete_or_changed_claim(
    tmp_path, monkeypatch,
):
    from action_queue import compute_payload_hash
    from actions.base import ActionProposal

    item = ActionProposal(
        "synthetic", "reminder_create", "home", "Synthetic", "",
        {"title": "Synthetic"}, "high", 1, "standard", False, None, None,
    )
    with pytest.raises(ValueError, match="incomplete"):
        action_policy._mark_dispatch_verified(  # noqa: SLF001
            {"action_id": item.id}, item.action_type
        )
    authority = {
        "action_id": item.id,
        "claim_id": "claim",
        "payload_hash": compute_payload_hash(item),
        "policy_root": str(tmp_path),
        "policy_sha256": "revision",
        "queue_path": str(tmp_path / "actions.db"),
        "authority_queue_id": "queue",
    }
    action_policy._mark_dispatch_verified(authority, "other")  # noqa: SLF001
    with pytest.raises(ValueError, match="exact approved operation"):
        action_policy.require_verified_worker_dispatch(item)
    action_policy._mark_dispatch_verified(authority, item.action_type)  # noqa: SLF001
    with pytest.raises(ValueError, match="payload changed"):
        action_policy.require_verified_worker_dispatch(
            dataclasses.replace(item, parameters={"title": "Changed"})
        )
    with pytest.raises(ValueError, match="To Do authority is incomplete"):
        action_policy._mark_dispatch_verified(authority, "todo_sync")  # noqa: SLF001


def test_verified_worker_call_matches_and_consumes_exact_context(tmp_path):
    config = tmp_path / "config"
    config.mkdir()
    policy = config / "actions.yaml"
    policy.write_text(
        "live_trial: {trial: [reminder_create], held: []}\n"
        "actions: {reminder_create: {enabled: true}}\n",
        encoding="utf-8",
    )
    authority = {
        "action_type": "reminder_create",
        "approved_operation": "create",
        "destination": "microsoft.todo",
        "action_id": "synthetic",
        "claim_id": "claim",
        "payload_hash": "hash",
        "policy_root": str(tmp_path),
        "policy_sha256": hashlib.sha256(policy.read_bytes()).hexdigest(),
        "queue_path": str(tmp_path / "actions.db"),
        "authority_queue_id": "queue",
    }
    action_policy._mark_dispatch_verified(authority, "reminder_create")  # noqa: SLF001
    with pytest.raises(ValueError, match="not bound"):
        action_policy.require_verified_worker_call(
            "reminder_create", operation="create", destination="microsoft.other"
        )
    assert action_policy.require_verified_worker_call(
        "reminder_create",
        operation="create",
        destination="microsoft.todo",
        consume=True,
    ) == authority
    with pytest.raises(ValueError, match="verified worker claim"):
        action_policy.require_verified_worker_call(
            "reminder_create",
            operation="create",
            destination="microsoft.todo",
        )


def test_provider_call_refusal_requires_current_claim(tmp_path):
    config = tmp_path / "config"
    config.mkdir()
    policy = config / "actions.yaml"
    policy.write_text(
        "live_trial: {trial: [reminder_create], held: []}\n"
        "actions: {reminder_create: {enabled: true}}\n",
        encoding="utf-8",
    )
    assert action_policy.provider_call_refusal(
        tmp_path, "reminder_create", operation="create", destination="microsoft.todo",
    ) == "REMINDER_CREATE_REQUIRES_VERIFIED_WORKER_CLAIM"
    action_policy._mark_dispatch_verified({
        "action_type": "reminder_create", "approved_operation": "create",
        "destination": "microsoft.todo", "action_id": "synthetic",
        "claim_id": "claim", "payload_hash": "hash", "policy_root": str(tmp_path),
        "policy_sha256": hashlib.sha256(policy.read_bytes()).hexdigest(),
        "queue_path": str(tmp_path / "actions.db"), "authority_queue_id": "queue",
    }, "reminder_create")
    assert action_policy.provider_call_refusal(
        tmp_path, "reminder_create", operation="create", destination="microsoft.todo",
    ) is None


def test_verified_worker_call_refuses_incomplete_current_claim():
    action_policy._VERIFIED_DISPATCH.set({
        "action_type": "reminder_create", "approved_operation": "create",
        "destination": "microsoft.todo",
    })
    try:
        with pytest.raises(ValueError, match="incomplete"):
            action_policy.require_verified_worker_call(
                "reminder_create", operation="create", destination="microsoft.todo",
            )
    finally:
        action_policy._VERIFIED_DISPATCH.set(None)


def test_reminder_handler_refuses_a_real_synthetic_hold(tmp_path, monkeypatch):
    from actions import reminder_create

    scripts = tmp_path / "scripts"
    (tmp_path / "config").mkdir()
    (tmp_path / "config/actions.yaml").write_text(
        "live_trial: {trial: [reminder_create], held: [reminder_create]}\n"
        "actions: {reminder_create: {enabled: true}}\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(reminder_create, "_SCRIPTS_DIR", scripts)
    result = reminder_create.execute(SimpleNamespace(
        id="synthetic", action_type="reminder_create", parameters={}
    ))
    assert result.data == {"error": "REMINDER_CREATE_HELD"}


def test_held_controls_do_not_stub_worker_claim_success():
    for name in ("test_setup_slack.py", "test_whatsapp_cloud_send.py"):
        source = Path(__file__).with_name(name).read_text(encoding="utf-8")
        for node in ast.walk(ast.parse(source)):
            if not isinstance(node, ast.Call) or not isinstance(node.func, ast.Name):
                continue
            if node.func.id != "patch" or not node.args or not isinstance(node.args[0], ast.Constant):
                continue
            target = node.args[0].value
            if target not in {
                "lib.action_policy.require_verified_worker_call",
                "lib.action_policy.require_verified_worker_dispatch",
            }:
                continue
            assert not any(
                keyword.arg == "return_value" and isinstance(keyword.value, ast.Dict)
                and not keyword.value.keys
                for keyword in node.keywords
            ), f"{name} substitutes synthetic worker-claim success"
    todo_source = Path(__file__).with_name("test_todo_sync_exit.py").read_text(encoding="utf-8")
    for node in ast.walk(ast.parse(todo_source)):
        if not isinstance(node, ast.FunctionDef) or node.name not in {
            "test_permitted_pull_uses_provider_path_only_after_policy",
            "test_held_pull_refuses_with_verified_claim_before_graph",
        }:
            continue
        for call in ast.walk(node):
            if not isinstance(call, ast.Call) or not isinstance(call.func, ast.Attribute):
                continue
            if call.func.attr != "setattr" or len(call.args) < 2:
                continue
            if (
                isinstance(call.args[0], ast.Name) and call.args[0].id == "action_policy"
                and isinstance(call.args[1], ast.Constant)
                and call.args[1].value in {"load_dispatch_policy", "require_verified_worker_call"}
            ):
                pytest.fail("held To Do pull substitutes policy or worker-claim success")
