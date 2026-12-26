"""B1: one owner-designated reminder queue, with claim and receipt continuity."""
from __future__ import annotations

import hashlib
import json
import os
import sqlite3
import subprocess
import sys
import threading
from tests._fixtures import wait_for

from datetime import datetime, timezone
from pathlib import Path
import pytest
from dataclasses import asdict

from action_queue import ActionQueue, compute_payload_hash
from actions.base import ActionProposal, ActionResult
from lib import action_process


@pytest.fixture(autouse=True)
def trusted_designation_path(tmp_path, monkeypatch):
    local = tmp_path / "machine-local"
    monkeypatch.setenv("ARTHA_LOCAL_DIR", str(local))
    monkeypatch.setenv("ARTHA_ACTION_DESIGNATION", str(local / "action-dispatch-designation.json"))


def _trusted_record() -> Path:
    return Path(os.environ["ARTHA_ACTION_DESIGNATION"])


def _proposal(action_id: str = "same-operation") -> ActionProposal:
    return ActionProposal(
        id=action_id,
        action_type="reminder_create",
        domain="calendar",
        title="Synthetic reminder",
        description="Synthetic",
        parameters={"title": "Synthetic reminder", "list_name": "provider_a list"},
        friction="high",
        min_trust=1,
        sensitivity="standard",
        reversible=False,
        undo_window_sec=None,
        expires_at="2999-01-01T00:00:00+00:00",
    )


def _policy(root: Path) -> Path:
    (root / "config").mkdir(parents=True, exist_ok=True)
    (root / "config" / "actions.yaml").write_text(
        "live_trial:\n  trial: [reminder_create]\n  held: []\nactions:\n  reminder_create:\n"
        "    enabled: true\n    timeout_sec: 30\n"
        "    autonomy_floor: true\n    rate_limit: {max_per_hour: 10, max_per_day: 20}\n",
        encoding="utf-8",
    )
    return root / "config" / "actions.yaml"


def _designate(queue: ActionQueue, policy_root: Path) -> Path:
    from lib.action_policy import designate_dispatch_queue

    return designate_dispatch_queue(
        queue._db_path, policy_root, owner_confirmed_initial=True  # noqa: SLF001
    )


def _claimed(queue: ActionQueue, policy_root: Path, item: ActionProposal) -> None:
    queue.propose(item)
    policy = _policy(policy_root)
    queue.mark_preview_shown(item.id, "owner", payload_hash=compute_payload_hash(item))
    queue._conn.execute("UPDATE actions SET preview_shown_at=? WHERE id=?",  # noqa: SLF001
                        (datetime.now(timezone.utc).isoformat(), item.id))
    queue._conn.commit()  # noqa: SLF001
    queue.transition(item.id, "approved", actor="owner")
    queue.transition(
        item.id,
        "executing",
        actor="system:executor",
        expected_payload_hash=compute_payload_hash(item),
        operation_key=hashlib.sha256(b"same-operation").hexdigest(),
        dispatch_policy=(str(policy_root.resolve()), hashlib.sha256(policy.read_bytes()).hexdigest()),
    )


def test_only_owner_designated_queue_can_claim_across_two_roots(tmp_path):
    roots = [tmp_path / "one", tmp_path / "two"]
    artha_root = tmp_path / "artha"
    queues = [ActionQueue(root) for root in roots]
    try:
        _designate(queues[0], artha_root)
        _claimed(queues[0], artha_root, _make_item := _proposal())
        with pytest.raises(ValueError, match="designat|authority|queue"):
            _claimed(queues[1], artha_root, _make_item)
        assert queues[0].get_raw(_make_item.id)["status"] == "executing"
        assert queues[1].get_raw(_make_item.id)["status"] == "approved"
    finally:
        for queue in queues:
            queue.close()


def test_second_installation_stays_preview_only_with_unresolved_first_claim(
    tmp_path, monkeypatch,
):
    from lib.action_policy import designation_record_path, require_dispatch_designation

    installations = [
        (tmp_path / "installation-one", tmp_path / "local-one", ActionQueue(tmp_path / "queue-one")),
        (tmp_path / "installation-two", tmp_path / "local-two", ActionQueue(tmp_path / "queue-two")),
    ]
    try:
        first_root, first_local, first_queue = installations[0]
        monkeypatch.setenv("ARTHA_LOCAL_DIR", str(first_local))
        _designate(first_queue, first_root)
        _claimed(first_queue, first_root, first_item := _proposal("unresolved-first"))
        assert first_queue.get_raw(first_item.id)["status"] == "executing"

        second_root, second_local, second_queue = installations[1]
        monkeypatch.setenv("ARTHA_LOCAL_DIR", str(second_local))
        from lib.action_policy import designate_dispatch_queue
        with pytest.raises(ValueError, match="provider|unresolved"):
            designate_dispatch_queue(
                second_queue._db_path, second_root,  # noqa: SLF001
                transferred_from_queue=first_queue._db_path,  # noqa: SLF001
                previous_provider_history_reconciled=False,
                source_record_path=first_local / "action-dispatch-designation.json",
            )
        with pytest.raises(ValueError, match="unresolved provider history"):
            designate_dispatch_queue(
                second_queue._db_path, second_root,  # noqa: SLF001
                transferred_from_queue=first_queue._db_path,  # noqa: SLF001
                previous_provider_history_reconciled=True,
                source_record_path=first_local / "action-dispatch-designation.json",
            )
        second_record = designation_record_path(second_root)
        assert not second_record.exists()
        with pytest.raises(ValueError, match="designation|unavailable|installation"):
            require_dispatch_designation(
                second_queue._db_path, second_root,  # noqa: SLF001
                {
                    "action_type": "reminder_create",
                    "authority_queue_id": second_queue.authority_state()["queue_id"],
                },
            )
        first_queue.record_result(
            first_item.id,
            ActionResult("success", "synthetic", {"task_id": "task-1"}, False, None),
            datetime.now(timezone.utc).isoformat(),
        )
        designate_dispatch_queue(
            second_queue._db_path, second_root,  # noqa: SLF001
            transferred_from_queue=first_queue._db_path,  # noqa: SLF001
            previous_provider_history_reconciled=True,
            source_record_path=first_local / "action-dispatch-designation.json",
        )
        source_document = json.loads(
            (first_local / "action-dispatch-designation.json").read_text(encoding="utf-8")
        )
        assert source_document["active"] is None
        with sqlite3.connect(first_queue._db_path) as db:  # noqa: SLF001
            assert db.execute(
                "SELECT former_host_revoked_at,retirement_json "
                "FROM queue_authority WHERE singleton_key=1"
            ).fetchone()[0]
        with pytest.raises(ValueError, match="designation|unavailable|revoked"):
            require_dispatch_designation(
                first_queue._db_path, first_root,  # noqa: SLF001
                {
                    "action_type": "reminder_create",
                    "authority_queue_id": first_queue.authority_state()["queue_id"],
                },
                record_path=first_local / "action-dispatch-designation.json",
            )
        require_dispatch_designation(
            second_queue._db_path, second_root,  # noqa: SLF001
            {
                "action_type": "reminder_create",
                "authority_queue_id": second_queue.authority_state()["queue_id"],
            },
        )
    finally:
        for _, _, queue in installations:
            queue.close()


def test_copied_queue_with_same_id_is_not_designated(tmp_path, monkeypatch):
    from lib.action_policy import designation_record_path, require_dispatch_designation

    root = tmp_path / "installation"
    local = tmp_path / "local"
    monkeypatch.setenv("ARTHA_LOCAL_DIR", str(local))
    queue = ActionQueue(tmp_path / "queue")
    record = _designate(queue, root)
    identity = queue.authority_state()["queue_id"]
    with sqlite3.connect(queue._db_path) as source:  # noqa: SLF001
        source.backup(sqlite3.connect(copied := tmp_path / "copied-actions.db"))
    queue.close()
    assert designation_record_path(root) == record
    with pytest.raises(ValueError, match="does not bind|physical queue"):
        require_dispatch_designation(
            copied,
            root,
            {
                "action_type": "reminder_create",
                "authority_queue_id": identity,
            },
        )


def test_checkout_local_legacy_designation_is_discovered_read_only(
    tmp_path, monkeypatch,
):
    from lib.action_policy import (
        designation_record_path, require_dispatch_designation,
    )

    root = tmp_path / "installation"
    local = tmp_path / "machine-local"
    monkeypatch.setenv("ARTHA_LOCAL_DIR", str(local))
    queue = ActionQueue(tmp_path / "queue")
    legacy_dir = root / ".artha-local"
    legacy_dir.mkdir(parents=True)
    legacy = legacy_dir / "action-dispatch-designation.json"
    active = {
        "queue_id": queue.authority_state()["queue_id"],
        "queue_path": os.path.normcase(str(queue._db_path.resolve())),  # noqa: SLF001
        "queue_file_id": f"{queue._db_path.stat().st_dev}:{queue._db_path.stat().st_ino}",  # noqa: SLF001
        "policy_root": os.path.normcase(str(root.resolve())),
        "action_types": ["reminder_create"],
    }
    encoded = json.dumps({
        "schema": "artha.action-execution-designation.v3",
        "active": active, "retirements": [],
    })
    legacy.write_text(encoded, encoding="utf-8")
    try:
        assert designation_record_path(root) == legacy.resolve()
        assert designation_record_path(
            root, record_path=local / "action-dispatch-designation.json"
        ) == legacy.resolve()
        require_dispatch_designation(
            queue._db_path, root,  # noqa: SLF001
            {
                "action_type": "reminder_create",
                "authority_queue_id": active["queue_id"],
            },
        )
        assert legacy.read_text(encoding="utf-8") == encoded
        assert not (local / "action-dispatch-designation.json").exists()

        legacy.write_text("{}", encoding="utf-8")
        with pytest.raises(ValueError, match="designate_dispatch_queue"):
            require_dispatch_designation(
                queue._db_path, root,  # noqa: SLF001
                {
                    "action_type": "reminder_create",
                    "authority_queue_id": active["queue_id"],
                },
            )
    finally:
        queue.close()


def test_transfer_requires_exact_unrevoked_designated_source(
    tmp_path, monkeypatch,
):
    from lib.action_policy import designate_dispatch_queue

    monkeypatch.setenv("ARTHA_LOCAL_DIR", str(tmp_path / "source-local"))
    source_root = tmp_path / "source-root"
    source = ActionQueue(tmp_path / "source-queue")
    source_record = _designate(source, source_root)
    target_root = tmp_path / "target-root"
    target = ActionQueue(tmp_path / "target-queue")
    try:
        with pytest.raises(ValueError, match="source designation record"):
            designate_dispatch_queue(
                target._db_path, target_root,  # noqa: SLF001
                transferred_from_queue=source._db_path,  # noqa: SLF001
                previous_provider_history_reconciled=True,
            )
        document = json.loads(source_record.read_text(encoding="utf-8"))
        document["active"]["queue_id"] = "00000000-0000-4000-8000-000000000000"
        source_record.write_text(json.dumps(document), encoding="utf-8")
        with pytest.raises(ValueError, match="currently designated source"):
            designate_dispatch_queue(
                target._db_path, target_root,  # noqa: SLF001
                transferred_from_queue=source._db_path,  # noqa: SLF001
                previous_provider_history_reconciled=True,
                source_record_path=source_record,
            )
        document["active"]["queue_id"] = source.authority_state()["queue_id"]
        document["active"]["queue_file_id"] = "changed"
        source_record.write_text(json.dumps(document), encoding="utf-8")
        with pytest.raises(ValueError, match="physical queue binding"):
            designate_dispatch_queue(
                target._db_path, target_root,  # noqa: SLF001
                transferred_from_queue=source._db_path,  # noqa: SLF001
                previous_provider_history_reconciled=True,
                source_record_path=source_record,
            )
        document["active"] = None
        source_record.write_text(json.dumps(document), encoding="utf-8")
        with pytest.raises(ValueError, match="already revoked"):
            designate_dispatch_queue(
                target._db_path, target_root,  # noqa: SLF001
                transferred_from_queue=source._db_path,  # noqa: SLF001
                previous_provider_history_reconciled=True,
                source_record_path=source_record,
            )
    finally:
        source.close()
        target.close()


def test_transfer_refuses_existing_destination_history(tmp_path, monkeypatch):
    from lib.action_policy import designate_dispatch_queue

    source_root = tmp_path / "source-root"
    target_root = tmp_path / "target-root"
    source, target = ActionQueue(tmp_path / "source"), ActionQueue(tmp_path / "target")
    monkeypatch.setenv("ARTHA_LOCAL_DIR", str(tmp_path / "source-local"))
    source_record = _designate(source, source_root)
    monkeypatch.setenv("ARTHA_LOCAL_DIR", str(tmp_path / "target-local"))
    _designate(target, target_root)
    try:
        with pytest.raises(ValueError, match="destination already has designation history"):
            designate_dispatch_queue(
                target._db_path, target_root,  # noqa: SLF001
                transferred_from_queue=source._db_path,  # noqa: SLF001
                previous_provider_history_reconciled=True,
                source_record_path=source_record,
            )
    finally:
        source.close()
        target.close()


def test_transfer_verifies_legacy_source_and_preserves_existing_history(
    tmp_path, monkeypatch,
):
    from lib.action_policy import designate_dispatch_queue

    source_root = tmp_path / "source-root"
    target_root = tmp_path / "target-root"
    source, target = ActionQueue(tmp_path / "source"), ActionQueue(tmp_path / "target")
    source_record = tmp_path / "source-legacy.json"
    active = {
        "queue_id": source.authority_state()["queue_id"],
        "queue_path": os.path.normcase(str(source._db_path.resolve())),  # noqa: SLF001
        "queue_file_id": f"{source._db_path.stat().st_dev}:{source._db_path.stat().st_ino}",  # noqa: SLF001
        "policy_root": os.path.normcase(str(source_root.resolve())),
        "action_types": ["reminder_create"],
    }
    other = {
        **active,
        "queue_id": "00000000-0000-4000-8000-000000000000",
    }
    source_record.write_text(json.dumps({
        "schema": "artha.action-execution-designation.v3",
        "active": active,
        "retirements": [other],
    }), encoding="utf-8")
    monkeypatch.setenv("ARTHA_LOCAL_DIR", str(tmp_path / "target-local"))
    try:
        bad = {**active, "queue_path": str(tmp_path / "wrong.db")}
        source_record.write_text(json.dumps({
            "schema": "artha.action-execution-designation.v3",
            "active": bad, "retirements": [other],
        }), encoding="utf-8")
        with pytest.raises(ValueError, match="legacy binding"):
            designate_dispatch_queue(
                target._db_path, target_root,  # noqa: SLF001
                transferred_from_queue=source._db_path,  # noqa: SLF001
                previous_provider_history_reconciled=True,
                source_record_path=source_record,
            )
        source_record.write_text(json.dumps({
            "schema": "artha.action-execution-designation.v3",
            "active": active, "retirements": [other],
        }), encoding="utf-8")
        designate_dispatch_queue(
            target._db_path, target_root,  # noqa: SLF001
            transferred_from_queue=source._db_path,  # noqa: SLF001
            previous_provider_history_reconciled=True,
            source_record_path=source_record,
        )
        document = json.loads(source_record.read_text(encoding="utf-8"))
        assert [item["queue_id"] for item in document["retirements"]] == [
            other["queue_id"], active["queue_id"],
        ]
    finally:
        source.close()
        target.close()


def test_single_record_retires_previous_queue_before_switch(tmp_path):
    from lib.action_policy import (
        complete_dispatch_designation_retirement,
        designate_dispatch_queue,
        require_dispatch_designation,
    )

    common_root = tmp_path / "artha"
    first_root, second_root = tmp_path / "first", tmp_path / "second"
    first_policy = second_policy = _policy(common_root)
    first, second = ActionQueue(first_root), ActionQueue(second_root)
    from lib.action_policy import designation_record_path
    record = designation_record_path(common_root)
    first_item = _proposal("first")
    try:
        designate_dispatch_queue(  # noqa: SLF001
            first._db_path, common_root, owner_confirmed_initial=True
        )
        _claimed(first, common_root, first_item)
        designate_dispatch_queue(second._db_path, common_root)  # noqa: SLF001

        for queue in (first, second):
            with pytest.raises(ValueError, match="retirement|reconcil"):
                require_dispatch_designation(
                    queue._db_path, common_root,  # noqa: SLF001
                    queue.get_raw(first_item.id) or {"action_type": "reminder_create"},
                    record_path=record,
                )
        with pytest.raises(ValueError, match="in-flight|unknown"):
            complete_dispatch_designation_retirement(
                record_path=record, provider_history_reconciled=True,
                retired_queue_id=json.loads(record.read_text(encoding="utf-8"))["retirements"][0]["queue_id"],
                retired_queue_path=first._db_path,  # noqa: SLF001
            )

        first.record_result(
            first_item.id,
            ActionResult("success", "synthetic", {"task_id": "task-1"}, False, None),
            datetime.now(timezone.utc).isoformat(),
        )
        assert complete_dispatch_designation_retirement(
            record_path=record, provider_history_reconciled=True,
            retired_queue_id=json.loads(record.read_text(encoding="utf-8"))["retirements"][0]["queue_id"],
            retired_queue_path=first._db_path,  # noqa: SLF001
        )["retirements"] == []
        require_dispatch_designation(
            second._db_path, common_root,  # noqa: SLF001
            {"action_type": "reminder_create", "authority_queue_id": second.authority_state()["queue_id"]},
            record_path=record,
        )
        with pytest.raises(ValueError, match="designat|queue"):
            require_dispatch_designation(
                first._db_path, common_root, first.get_raw(first_item.id), record_path=record  # noqa: SLF001
            )
        assert first_policy.exists() and second_policy.exists()
    finally:
        first.close()
        second.close()


def test_two_simultaneously_active_designations_are_invalid(tmp_path):
    from lib.action_policy import designate_dispatch_queue, require_dispatch_designation

    root = tmp_path / "queue"
    queue = ActionQueue(root)
    record = _trusted_record()
    try:
        designate_dispatch_queue(  # noqa: SLF001
            queue._db_path, root, record_path=record, owner_confirmed_initial=True
        )
        document = json.loads(record.read_text(encoding="utf-8"))
        duplicate = dict(document["active"], queue_id="00000000-0000-4000-8000-000000000000")
        document["active_list"] = [document["active"], duplicate]
        record.write_text(json.dumps(document), encoding="utf-8")
        with pytest.raises(ValueError, match="schema|active|designation"):
            require_dispatch_designation(
                queue._db_path, root, {"action_type": "reminder_create"}, record_path=record  # noqa: SLF001
            )
    finally:
        queue.close()


def test_designation_record_validation_and_retirement_edges(tmp_path, monkeypatch):
    from lib import action_policy

    root = tmp_path / "queue"
    queue = ActionQueue(root)
    record = _trusted_record()
    designation = action_policy.designate_dispatch_queue(
        queue._db_path, root, record_path=record, owner_confirmed_initial=True  # noqa: SLF001
    )
    monkeypatch.setenv("ARTHA_ACTION_DESIGNATION", str(designation))
    assert action_policy.designation_record_path(root) == record.resolve()
    invalid_documents = [
        {"schema": "wrong", "active": None, "retirements": []},
        {"schema": action_policy._DESIGNATION_SCHEMA, "active": [], "retirements": []},  # noqa: SLF001
        {"schema": action_policy._DESIGNATION_SCHEMA, "active": None, "retirements": {}},  # noqa: SLF001
    ]
    for document in invalid_documents:
        record.write_text(json.dumps(document), encoding="utf-8")
        with pytest.raises(ValueError, match="schema|invalid"):
            action_policy._read_designation(record)  # noqa: SLF001
        with pytest.raises(ValueError, match="schema|invalid"):
            action_policy.designate_dispatch_queue(  # noqa: SLF001
                queue._db_path, root, record_path=record  # noqa: SLF001
            )

    with pytest.raises(ValueError, match="exceeds"):
        action_policy._write_designation(  # noqa: SLF001
            record, {
                "schema": action_policy._DESIGNATION_SCHEMA,  # noqa: SLF001
                "active": {"value": "x" * 20_000}, "retirements": [],
            }
        )
    designation.write_text(json.dumps({
        "schema": action_policy._DESIGNATION_SCHEMA,  # noqa: SLF001
        "active": None, "retirements": [],
    }), encoding="utf-8")
    with pytest.raises(ValueError, match="explicit owner"):
        action_policy.complete_dispatch_designation_retirement(
            record_path=designation, provider_history_reconciled=False,
            retired_queue_id="missing",
        )
    completed = action_policy.complete_dispatch_designation_retirement(
        record_path=designation, provider_history_reconciled=True,
        retired_queue_id="missing",
    )
    assert completed["retirements"] == []

    action_policy.designate_dispatch_queue(  # noqa: SLF001
        queue._db_path, root, record_path=designation, owner_confirmed_initial=True
    )
    document = json.loads(designation.read_text(encoding="utf-8"))
    document["retirements"] = [dict(document["active"])]
    designation.write_text(json.dumps(document), encoding="utf-8")
    with pytest.raises(ValueError, match="identity is unavailable"):
        action_policy.complete_dispatch_designation_retirement(
            record_path=designation, provider_history_reconciled=True,
            retired_queue_id=document["retirements"][0]["queue_id"],
            retired_queue_path=tmp_path / "missing.db",
        )
    queue.close()


def test_installation_identity_failures_hold_designation(tmp_path, monkeypatch):
    from lib import action_policy

    record = tmp_path / "local" / "action-dispatch-designation.json"
    identity = record.with_name(action_policy._INSTALLATION_FILE)  # noqa: SLF001
    record.parent.mkdir()
    with pytest.raises(ValueError, match="unavailable"):
        action_policy._installation_id(record, create=False)  # noqa: SLF001
    identity.mkdir()
    with pytest.raises(ValueError, match="ordinary"):
        action_policy._installation_id(record, create=True)  # noqa: SLF001
    identity.rmdir()
    monkeypatch.setattr(
        "lib.state_writer.write_atomic",
        lambda *_args, **_kwargs: type("WriteResult", (), {"success": False})(),
    )
    with pytest.raises(ValueError, match="committed"):
        action_policy._installation_id(record, create=True)  # noqa: SLF001
    with pytest.raises(ValueError, match="bound"):
        action_policy._write_local_json(  # noqa: SLF001
            record, {"value": "x" * 20_000}
        )
    monkeypatch.undo()

    identity.write_text("x" * 20_000, encoding="utf-8")
    with pytest.raises(ValueError, match="bound"):
        action_policy._installation_id(record, create=False)  # noqa: SLF001
    identity.write_text("{", encoding="utf-8")
    with pytest.raises(ValueError, match="unavailable"):
        action_policy._installation_id(record, create=False)  # noqa: SLF001
    identity.write_text(json.dumps({"schema": "wrong", "installation_id": "x"}))
    with pytest.raises(ValueError, match="malformed"):
        action_policy._installation_id(record, create=False)  # noqa: SLF001
    identity.write_text(json.dumps({
        "schema": action_policy._INSTALLATION_SCHEMA,  # noqa: SLF001
        "installation_id": "x" * 32,
    }))
    with pytest.raises(ValueError, match="malformed"):
        action_policy._installation_id(record, create=False)  # noqa: SLF001


def test_designation_rejects_unknown_binding_and_missing_retired_path(tmp_path):
    from lib.action_policy import (
        _DESIGNATION_SCHEMA, _read_designation,  # noqa: PLC0415
        complete_dispatch_designation_retirement,
    )

    record = tmp_path / "designation.json"
    record.write_text(json.dumps({
        "schema": _DESIGNATION_SCHEMA,
        "active": {
            "queue_id": "not-a-uuid",
            "queue_file_id": "1:2",
            "installation_id": "0" * 32,
            "action_types": ["reminder_create"],
        },
        "retirements": [],
    }))
    with pytest.raises(ValueError, match="active queue"):
        _read_designation(record)  # noqa: SLF001
    record.write_text(json.dumps({
        "schema": _DESIGNATION_SCHEMA,
        "active": None,
        "retirements": [{
            "queue_id": "00000000-0000-4000-8000-000000000000",
            "queue_file_id": "1:2",
            "installation_id": "00000000000000000000000000000000",
            "action_types": ["reminder_create"],
        }],
    }))
    with pytest.raises(ValueError, match="exact retired queue path"):
        complete_dispatch_designation_retirement(
            record_path=record, provider_history_reconciled=True,
            retired_queue_id="00000000-0000-4000-8000-000000000000",
        )


@pytest.mark.parametrize("schema,active,retirements", [
    ("artha.action-execution-designation.v2", None, []),
    ("artha.action-execution-designation.v3", {"queue_id": "00000000-0000-4000-8000-000000000000"}, []),
    ("artha.action-execution-designation.v4", {
        "queue_id": "00000000-0000-4000-8000-000000000000",
        "queue_file_id": "1:2", "installation_id": "invalid",
        "action_types": ["reminder_create"],
    }, []),
])
def test_designation_rejects_invalid_schema_and_binding_fields(tmp_path, schema, active, retirements):
    from lib.action_policy import _read_designation

    record = tmp_path / "designation.json"
    document = {"schema": schema, "active": active, "retirements": retirements}
    if schema.endswith(".v2"):
        document.pop("retirements")
        document["unexpected"] = []
    record.write_text(json.dumps(document), encoding="utf-8")
    with pytest.raises(ValueError, match="schema|active queue"):
        _read_designation(record)


def test_legacy_v3_designation_rejects_unexpected_fields(tmp_path):
    from lib.action_policy import _read_designation

    record = tmp_path / "designation.json"
    record.write_text(json.dumps({
        "schema": "artha.action-execution-designation.v3",
        "active": None, "retirements": [], "unexpected": [],
    }), encoding="utf-8")
    with pytest.raises(ValueError, match="invalid schema"):
        _read_designation(record)


@pytest.mark.parametrize("retirement", [pytest.param(None, id="missing"), [], "unverifiable", 7])
def test_v2_invalid_retirement_history_holds_dispatch(tmp_path, retirement):
    from lib.action_policy import _read_designation, require_dispatch_designation

    root = tmp_path / "queue"
    queue = ActionQueue(root)
    record = root / "designation-v2.json"
    active = {
        "queue_id": queue.authority_state()["queue_id"],
        "queue_path": os.path.normcase(str(queue._db_path.resolve())),  # noqa: SLF001
        "queue_file_id": f"{queue._db_path.stat().st_dev}:{queue._db_path.stat().st_ino}",  # noqa: SLF001
        "policy_root": os.path.normcase(str(root.resolve())),
        "action_types": ["reminder_create"],
    }
    document = {
        "schema": "artha.action-execution-designation.v2",
        "active": active,
    }
    if retirement is not None:
        document["retirement"] = retirement
    record.write_text(json.dumps(document), encoding="utf-8")
    try:
        with pytest.raises(ValueError, match="invalid schema|retirement history"):
            _read_designation(record)  # noqa: SLF001
        with pytest.raises(ValueError, match="invalid schema|retirement history"):
            require_dispatch_designation(
                queue._db_path, root,  # noqa: SLF001
                {"action_type": "reminder_create", "authority_queue_id": active["queue_id"]},
                record_path=record,
            )
    finally:
        queue.close()


@pytest.mark.parametrize("schema", ["artha.action-execution-designation.v2",
                                   "artha.action-execution-designation.v3"])
def test_fully_verifiable_legacy_designation_dispatches_without_migration(
    tmp_path, schema,
):
    from lib.action_policy import _read_designation, require_dispatch_designation

    root = tmp_path / "queue"
    queue = ActionQueue(root)
    record = root / f"{schema.rsplit('.', 1)[-1]}.json"
    active = {
        "queue_id": queue.authority_state()["queue_id"],
        "queue_path": os.path.normcase(str(queue._db_path.resolve())),  # noqa: SLF001
        "queue_file_id": f"{queue._db_path.stat().st_dev}:{queue._db_path.stat().st_ino}",  # noqa: SLF001
        "policy_root": os.path.normcase(str(root.resolve())),
        "action_types": ["reminder_create"],
    }
    document = {"schema": schema, "active": active}
    if schema.endswith(".v2"):
        document["retirement"] = None
    else:
        document["retirements"] = []
    encoded = json.dumps(document)
    record.write_text(encoded, encoding="utf-8")
    try:
        assert _read_designation(record)["schema"] == schema  # noqa: SLF001
        require_dispatch_designation(
            queue._db_path, root,  # noqa: SLF001
            {"action_type": "reminder_create", "authority_queue_id": active["queue_id"]},
            record_path=record,
        )
        assert record.read_text(encoding="utf-8") == encoded
    finally:
        queue.close()


def test_explicit_legacy_redesignation_preserves_retirement_history(tmp_path):
    from lib.action_policy import (
        complete_dispatch_designation_retirement,
        designate_dispatch_queue,
        _read_designation,  # noqa: PLC0415
    )

    root = tmp_path / "queue"
    queue = ActionQueue(root)
    record = tmp_path / "legacy.json"
    active = {
        "queue_id": queue.authority_state()["queue_id"],
        "queue_path": os.path.normcase(str(queue._db_path.resolve())),  # noqa: SLF001
        "queue_file_id": f"{queue._db_path.stat().st_dev}:{queue._db_path.stat().st_ino}",  # noqa: SLF001
        "policy_root": os.path.normcase(str(root.resolve())),
        "action_types": ["reminder_create"],
    }
    record.write_text(json.dumps({
        "schema": "artha.action-execution-designation.v3",
        "active": active,
        "retirements": [],
    }), encoding="utf-8")
    try:
        with pytest.raises(ValueError, match="explicitly re-designate"):
            designate_dispatch_queue(
                queue._db_path, root, record_path=record  # noqa: SLF001
            )
        designate_dispatch_queue(
            queue._db_path, root, record_path=record,  # noqa: SLF001
            reauthorize_legacy=True,
        )
        document = _read_designation(record)  # noqa: SLF001
        assert document["retirements"] == [active]
        wrong_path = ActionQueue(tmp_path / "other")
        try:
            with pytest.raises(ValueError, match="identity is unavailable"):
                complete_dispatch_designation_retirement(
                    record_path=record,
                    provider_history_reconciled=True,
                    retired_queue_id=active["queue_id"],
                    retired_queue_path=wrong_path._db_path,  # noqa: SLF001
                )
        finally:
            wrong_path.close()
        document["retirements"][0]["queue_file_id"] = "changed"
        record.write_text(json.dumps(document), encoding="utf-8")
        with pytest.raises(ValueError, match="identity is unavailable"):
            complete_dispatch_designation_retirement(
                record_path=record,
                provider_history_reconciled=True,
                retired_queue_id=active["queue_id"],
                retired_queue_path=queue._db_path,  # noqa: SLF001
            )
        document["retirements"][0]["queue_file_id"] = active["queue_file_id"]
        record.write_text(json.dumps(document), encoding="utf-8")
        completed = complete_dispatch_designation_retirement(
            record_path=record,
            provider_history_reconciled=True,
            retired_queue_id=active["queue_id"],
            retired_queue_path=queue._db_path,  # noqa: SLF001
        )
        assert completed["retirements"] == []
    finally:
        queue.close()


def test_legacy_designation_requires_explicit_management_and_exact_queue(tmp_path):
    from lib.action_policy import (
        complete_dispatch_designation_retirement,
        require_dispatch_designation,
        revoke_dispatch_designation,
    )

    root = tmp_path / "queue"
    queue = ActionQueue(root)
    record = tmp_path / "legacy.json"
    active = {
        "queue_id": queue.authority_state()["queue_id"],
        "queue_path": os.path.normcase(str(queue._db_path.resolve())),  # noqa: SLF001
        "queue_file_id": f"{queue._db_path.stat().st_dev}:{queue._db_path.stat().st_ino}",  # noqa: SLF001
        "policy_root": os.path.normcase(str(root.resolve())),
        "action_types": ["reminder_create"],
    }
    record.write_text(json.dumps({
        "schema": "artha.action-execution-designation.v3",
        "active": active, "retirements": [],
    }), encoding="utf-8")
    try:
        with pytest.raises(ValueError, match="explicit owner re-designation"):
            revoke_dispatch_designation(record_path=record)
        with pytest.raises(ValueError, match="explicit owner re-designation"):
            complete_dispatch_designation_retirement(
                record_path=record, provider_history_reconciled=True,
                retired_queue_id=active["queue_id"],
                retired_queue_path=queue._db_path,  # noqa: SLF001
            )
        changed = dict(active, queue_path=str(tmp_path / "other.db"))
        record.write_text(json.dumps({
            "schema": "artha.action-execution-designation.v3",
            "active": changed, "retirements": [],
        }), encoding="utf-8")
        with pytest.raises(ValueError, match="does not verify"):
            require_dispatch_designation(
                queue._db_path, root,  # noqa: SLF001
                {
                    "action_type": "reminder_create",
                    "authority_queue_id": active["queue_id"],
                },
                record_path=record,
            )
    finally:
        queue.close()


@pytest.mark.parametrize("change", [
    lambda document: {**document, "unexpected": True},
    lambda document: {
        **document,
        "active": {**document["active"], "installation_id": "invalid"},
    },
    lambda document: {
        **document,
        "active": {**document["active"], "queue_file_id": ""},
    },
])
def test_malformed_current_and_legacy_designation_bindings_hold_dispatch(
    tmp_path, change,
):
    from lib.action_policy import _DESIGNATION_SCHEMA, _read_designation

    base = {
        "schema": _DESIGNATION_SCHEMA,
        "active": {
            "queue_id": str(tmp_path) and "00000000-0000-4000-8000-000000000000",
            "installation_id": "0" * 32,
            "action_types": ["reminder_create"],
        },
        "retirements": [],
    }
    document = change(base)
    record = tmp_path / "malformed.json"
    record.write_text(json.dumps(document), encoding="utf-8")
    with pytest.raises(ValueError, match="schema|invalid|active queue"):
        _read_designation(record)  # noqa: SLF001

    legacy = {
        "schema": "artha.action-execution-designation.v3",
        "active": {
            "queue_id": "00000000-0000-4000-8000-000000000000",
            "queue_path": "",
            "queue_file_id": "1:2",
            "policy_root": str(tmp_path),
            "action_types": ["reminder_create"],
        },
        "retirements": [],
    }
    record.write_text(json.dumps(legacy), encoding="utf-8")
    with pytest.raises(ValueError, match="active queue"):
        _read_designation(record)  # noqa: SLF001


def test_fresh_designation_needs_explicit_owner_confirmation(tmp_path):
    from lib.action_policy import designate_dispatch_queue

    root = tmp_path / "queue"
    queue = ActionQueue(root)
    try:
        with pytest.raises(ValueError, match="initial owner designation"):
            designate_dispatch_queue(queue._db_path, root)  # noqa: SLF001
    finally:
        queue.close()


def test_duplicate_v2_retirement_keys_hold_dispatch(tmp_path):
    from lib.action_policy import _read_designation, require_dispatch_designation

    root = tmp_path / "queue"
    queue = ActionQueue(root)
    record = root / "duplicate-v2.json"
    record.write_text(
        '{"schema":"artha.action-execution-designation.v2","active":null,'
        '"retirement":{"queue_id":"pending"},'
        '"retirement":null}',
        encoding="utf-8",
    )
    try:
        with pytest.raises(ValueError, match="duplicate"):
            _read_designation(record)  # noqa: SLF001
        with pytest.raises(ValueError, match="duplicate"):
            require_dispatch_designation(
                queue._db_path, root,  # noqa: SLF001
                {
                    "action_type": "reminder_create",
                    "authority_queue_id": queue.authority_state()["queue_id"],
                },
                record_path=record,
            )
    finally:
        queue.close()


def test_duplicate_nested_key_also_holds_dispatch(tmp_path):
    from lib.action_policy import _read_designation

    record = tmp_path / "nested-duplicate.json"
    record.write_text(
        '{"schema":"artha.action-execution-designation.v3","active":null,'
        '"retirements":[{"queue_id":"first","queue_id":"last"}]}',
        encoding="utf-8",
    )
    with pytest.raises(ValueError, match="duplicate"):
        _read_designation(record)  # noqa: SLF001


def test_third_designation_waits_for_pending_retirement(tmp_path):
    from lib.action_policy import designate_dispatch_queue

    queues = [ActionQueue(tmp_path / name) for name in ("one", "two", "three")]
    record = _trusted_record()
    try:
        designate_dispatch_queue(  # noqa: SLF001
            queues[0]._db_path, tmp_path / "one", record_path=record,
            owner_confirmed_initial=True,
        )
        designate_dispatch_queue(queues[1]._db_path, tmp_path / "two", record_path=record)  # noqa: SLF001
        designate_dispatch_queue(  # noqa: SLF001
            queues[2]._db_path, tmp_path / "three", record_path=record  # noqa: SLF001
        )
        assert len(json.loads(record.read_text(encoding="utf-8"))["retirements"]) == 2
    finally:
        for queue in queues:
            queue.close()


def test_revoking_pending_switch_preserves_retired_queue(tmp_path):
    from lib.action_policy import designate_dispatch_queue, revoke_dispatch_designation

    first, second = ActionQueue(tmp_path / "one"), ActionQueue(tmp_path / "two")
    record = _trusted_record()
    try:
        designate_dispatch_queue(  # noqa: SLF001
            first._db_path, tmp_path / "one", record_path=record,
            owner_confirmed_initial=True,
        )
        old = json.loads(record.read_text(encoding="utf-8"))["active"]
        designate_dispatch_queue(second._db_path, tmp_path / "two", record_path=record)  # noqa: SLF001
        revoke_dispatch_designation(record_path=record)
        revoked = json.loads(record.read_text(encoding="utf-8"))
        assert revoked["active"] is None
        assert [item["queue_id"] for item in revoked["retirements"]] == [
            old["queue_id"], second.authority_state()["queue_id"],
        ]
    finally:
        first.close()
        second.close()


def test_each_queue_cannot_choose_its_own_designation_record(tmp_path, monkeypatch):
    from lib.action_policy import designate_dispatch_queue, designation_record_path

    queues = [ActionQueue(tmp_path / name) for name in ("one", "two")]
    alternate = tmp_path / "second-owner-record.json"
    try:
        designate_dispatch_queue(  # noqa: SLF001
            queues[0]._db_path, tmp_path / "one", owner_confirmed_initial=True
        )
        monkeypatch.delitem(sys.modules, "pytest")
        with pytest.raises(ValueError, match="test designation record seam"):
            designate_dispatch_queue(  # noqa: SLF001
                queues[1]._db_path, tmp_path / "two", record_path=alternate  # noqa: SLF001
            )
        with pytest.raises(ValueError, match="test designation record seam"):
            designation_record_path(queues[1]._db_path, alternate)  # noqa: SLF001
    finally:
        for queue in queues:
            queue.close()


def test_designation_path_uses_only_validated_machine_local_environment(tmp_path, monkeypatch):
    from lib.action_policy import designation_record_path

    artha_root = tmp_path / "artha"
    monkeypatch.setenv("ARTHA_ACTION_DESIGNATION", str(tmp_path / "other-one.json"))
    monkeypatch.setenv("ARTHA_LOCAL_DIR", str(tmp_path / "local-one"))
    first = designation_record_path(artha_root)
    monkeypatch.setenv("ARTHA_ACTION_DESIGNATION", str(tmp_path / "other-two.json"))
    monkeypatch.setenv("ARTHA_LOCAL_DIR", str(tmp_path / "local-two"))
    monkeypatch.setenv("HOME", str(tmp_path / "home-two"))
    second = designation_record_path(artha_root)
    assert first == (tmp_path / "local-one" / "action-dispatch-designation.json").resolve()
    assert second == (tmp_path / "local-two" / "action-dispatch-designation.json").resolve()
    assert not first.is_relative_to(artha_root.resolve())


def test_switch_back_preserves_all_unreconciled_retirements(tmp_path):
    from lib.action_policy import (
        complete_dispatch_designation_retirement,
        designate_dispatch_queue,
        require_dispatch_designation,
        revoke_dispatch_designation,
    )

    common_root = tmp_path / "artha"
    _policy(common_root)
    queues = [ActionQueue(tmp_path / name) for name in ("A", "B")]
    record = common_root / "owner-designation.test.json"
    try:
        designate_dispatch_queue(  # noqa: SLF001
            queues[0]._db_path, common_root, record_path=record,
            owner_confirmed_initial=True,
        )
        designation_b = designate_dispatch_queue(queues[1]._db_path, common_root, record_path=record)  # noqa: SLF001
        designation_a = designate_dispatch_queue(queues[0]._db_path, common_root, record_path=record)  # noqa: SLF001
        assert designation_a == designation_b == record
        retirements = json.loads(record.read_text(encoding="utf-8"))["retirements"]
        assert len(retirements) == 2
        revoke_dispatch_designation(record_path=record)
        complete_dispatch_designation_retirement(
            record_path=record, retired_queue_id=retirements[1]["queue_id"],
            provider_history_reconciled=True, retired_queue_path=queues[1]._db_path,  # noqa: SLF001
        )
        with pytest.raises(ValueError, match="all|reconciled"):
            require_dispatch_designation(
                queues[0]._db_path, common_root, {  # noqa: SLF001
                    "action_type": "reminder_create",
                    "authority_queue_id": queues[0].authority_state()["queue_id"],
                }, record_path=record,
            )
        assert len(json.loads(record.read_text(encoding="utf-8"))["retirements"]) == 1
        complete_dispatch_designation_retirement(
            record_path=record, retired_queue_id=retirements[0]["queue_id"],
            provider_history_reconciled=True, retired_queue_path=queues[0]._db_path,  # noqa: SLF001
        )
        assert json.loads(record.read_text(encoding="utf-8"))["retirements"] == []
    finally:
        for queue in queues:
            queue.close()


@pytest.mark.parametrize("change", ["identity", "path", "history", "restore"])
def test_unverifiable_designation_is_inert(tmp_path, change):
    root = tmp_path / "queue"
    queue = ActionQueue(root)
    try:
        designation = _designate(queue, root)
        queue.propose(_proposal())
        queue.mark_preview_shown("same-operation", "owner", payload_hash=compute_payload_hash(_proposal()))
        queue.transition("same-operation", "approved", actor="owner")
        policy = _policy(root)
        if change == "identity":
            queue._conn.execute("UPDATE queue_authority SET queue_id='changed'")  # noqa: SLF001
        elif change == "path":
            document = json.loads(designation.read_text(encoding="utf-8"))
            document["queue_path"] = str(tmp_path / "other.db")
            designation.write_text(json.dumps(document), encoding="utf-8")
        elif change == "history":
            queue._conn.execute("UPDATE actions SET authority_queue_id=NULL")  # noqa: SLF001
        else:
            (root / ".artha-restored.json").write_text("{}", encoding="utf-8")
        queue._conn.commit()  # noqa: SLF001
        with pytest.raises((ValueError, RuntimeError), match="identity|designat|authority|restored|claim"):
            queue.transition(
                "same-operation", "executing", actor="system:executor",
                expected_payload_hash=compute_payload_hash(_proposal()),
                operation_key="operation",
                dispatch_policy=(str(root.resolve()), hashlib.sha256(policy.read_bytes()).hexdigest()),
            )
    finally:
        queue.close()


def test_real_process_claim_race_consumes_once_and_receipt_replay_is_closed(tmp_path):
    root = tmp_path / "queue"
    queue = ActionQueue(root)
    try:
        _designate(queue, root)
        _claimed(queue, root, item := _proposal())
        code = """
import json,sys
from pathlib import Path
sys.path.insert(0, sys.argv[1])
from actions.base import ActionProposal
from lib import action_process
item=ActionProposal(**json.loads(sys.argv[3]))
try:
    action_process._authorize(Path(sys.argv[2]), item, 'execute', consume=True)
    print('claimed')
except Exception:
    print('refused')
"""
        command = [
            sys.executable,
            "-c",
            code,
            str(Path(action_process.__file__).resolve().parents[1]),
            str(queue._db_path),  # noqa: SLF001
            json.dumps(asdict(item)),
        ]
        races = [
            subprocess.Popen(command, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
            for _ in range(2)
        ]
        results = [process.communicate(timeout=15) for process in races]
        assert all(process.returncode == 0 for process in races), results
        assert sorted(out.strip() for out, _ in results) == ["claimed", "refused"]
        with pytest.raises(action_process._NoReceipt, match="consumed"):
            action_process._authorize(queue._db_path, item, "execute", consume=False)  # noqa: SLF001
    finally:
        queue.close()


def test_one_fake_provider_send_across_designated_and_secondary_roots(tmp_path, monkeypatch):
    from lib import action_credentials

    def synthetic_credentials(module, item, timeout, *, operation="execute", since=""):
        now = datetime.now(timezone.utc).timestamp()
        return {
            "schema": "artha.action-credentials.v1", "module": module,
            "payload_hash": compute_payload_hash(item), "operation": operation, "since": since,
            "nonce": "b" * 32, "issued_at": now, "expires_at": now + timeout + 2,
            "records": {
                "msgraph.personal": {
                    "access_token": "synthetic-token",
                    "expiry": "2999-01-01T00:00:00+00:00",
                },
            },
            "api_keys": {},
        }

    monkeypatch.setattr(action_credentials, "prepare", synthetic_credentials)
    roots = [tmp_path / "owner", tmp_path / "secondary"]
    artha_root = tmp_path / "artha"
    queues = [ActionQueue(root) for root in roots]
    provider_runs = []
    try:
        item = _proposal("shared-provider-operation")
        _designate(queues[0], artha_root)
        _claimed(queues[0], artha_root, item)
        with pytest.raises(ValueError, match="designat|authority"):
            _claimed(queues[1], artha_root, item)

        bootstrap = r'''
import sys
sys.path.insert(0, sys.argv[1])
from actions import reminder_create
def fake(url, *, method="GET", body=None, access_token=""):
    if url.startswith("https://graph.microsoft.com/v1.0/me?$select=id"):
        return {"id":"synthetic-account"}
    if method == "GET":
        return {"value":[{"id":"list-1","displayName":"provider_a list"}]}
    if method == "POST":
        return {"id":"task-1"}
    raise AssertionError("unexpected provider operation")
reminder_create._graph_request = fake
from lib.action_process import _worker
_worker()
'''

        def provider_runner(_command, **kwargs):
            provider_runs.append(json.loads(kwargs["input"])["proposal"]["id"])
            return subprocess.run(
                [sys.executable, "-c", bootstrap, str(action_process._SCRIPTS)],
                input=kwargs["input"], capture_output=True, text=True,
                env=kwargs["env"], cwd=kwargs["cwd"], timeout=kwargs["timeout"],
                check=False,
            )

        first = action_process.execute(
            "actions.reminder_create", item, 30, queue_path=queues[0]._db_path, runner=provider_runner,
        )
        secondary = action_process.execute(
            "actions.reminder_create", item, 30, queue_path=queues[1]._db_path, runner=provider_runner,
        )
        replay = action_process.execute(
            "actions.reminder_create", item, 30, queue_path=queues[0]._db_path, runner=provider_runner,
        )
        assert first.status == "success", first
        assert secondary.status in {"failure", "unknown"}
        assert replay.status == "unknown"
        assert provider_runs == [item.id]
    finally:
        for queue in queues:
            queue.close()


def test_revocation_waits_for_real_worker_effect_and_receipt(tmp_path, monkeypatch, keyring_backend_guard):
    import io
    import time

    from lib.action_policy import designate_dispatch_queue, revoke_dispatch_designation

    root = tmp_path / "queue"
    queue = ActionQueue(root)
    from lib.action_policy import designation_record_path
    record = designation_record_path(root)
    item = _proposal("fenced")
    designate_dispatch_queue(  # noqa: SLF001
        queue._db_path, root, owner_confirmed_initial=True
    )
    _claimed(queue, root, item)
    now = time.time()
    capability = {
        "schema": "artha.action-credentials.v1", "module": "actions.reminder_create",
        "payload_hash": compute_payload_hash(item), "operation": "execute", "since": "",
        "nonce": "b" * 32, "issued_at": now, "expires_at": now + 7,
        "records": {
            "msgraph.personal": {
                "access_token": "synthetic-token",
                "expiry": "2999-01-01T00:00:00+00:00",
            },
        },
        "api_keys": {},
    }
    envelope = {
        "module": "actions.reminder_create", "proposal": asdict(item), "parent": os.getpid(),
        "timeout": 5, "operation": "execute", "since": "", "queue_path": str(queue._db_path),  # noqa: SLF001
        "credentials": capability, "evidence": None, "receipt": None,
        "designation_path": str(record),
        "policy_root": str(root),
    }
    entered = threading.Event()
    release = threading.Event()
    revoked = threading.Event()
    from actions import reminder_create

    def transport(url, *, method="GET", body=None, access_token=""):
        assert access_token == "synthetic-token"
        if url.startswith("https://graph.microsoft.com/v1.0/me?$select=id"):
            return {"id": "synthetic-account"}
        if method == "GET":
            return {"value": [{"id": "list-1", "displayName": "provider_a list"}]}
        if method == "POST":
            entered.set()
            assert release.wait(10)
            return {"id": "task-fenced"}
        pytest.fail(f"unexpected provider transport: {url}")

    monkeypatch.setattr(action_process.sys, "stdin", io.StringIO(json.dumps(envelope)))
    monkeypatch.setattr(action_process, "_start_lifetime", lambda *_args: None)
    monkeypatch.setattr(action_process, "restrict_network", lambda *_args: None)
    monkeypatch.setattr(reminder_create, "_graph_request", transport)
    from lib import action_evidence
    monkeypatch.setattr(action_evidence, "verify_provider", lambda *_args: None)
    worker = threading.Thread(target=action_process._worker)  # noqa: SLF001
    worker.start()
    assert entered.wait(10)
    revoker = threading.Thread(
        target=lambda: (revoke_dispatch_designation(record_path=record), revoked.set())
    )
    revoker.start()
    assert not wait_for(revoked.is_set, timeout=0.2)
    release.set()
    worker.join(10)
    revoker.join(10)
    assert not worker.is_alive() and revoked.is_set()
    with sqlite3.connect(queue._db_path) as db:  # noqa: SLF001
        receipt = db.execute(
            "SELECT receipt FROM action_dispatch_receipts WHERE action_id=?", (item.id,)
        ).fetchone()[0]
    assert json.loads(receipt)["claim_id"]
    queue.close()


def test_held_action_stays_held_before_designation_or_provider(tmp_path, monkeypatch):
    from action_executor import ActionExecutor
    from actions.base import ActionResult

    root = tmp_path / "held"
    _policy(root)
    policy = root / "config" / "actions.yaml"
    policy.write_text(policy.read_text(encoding="utf-8").replace("held: []", "held: [reminder_create]"), encoding="utf-8")
    (root / "state").mkdir()
    (root / "state" / "audit.md").write_text("", encoding="utf-8")
    monkeypatch.setattr("detect_environment.detect", lambda **_kw: type(
        "Environment", (), {"capabilities": {"filesystem_writable": True}})())
    executor = ActionExecutor(root)
    calls = []
    handler = type("Handler", (), {
        "validate": staticmethod(lambda _item: (True, "")),
        "execute": staticmethod(lambda _item: calls.append(True) or ActionResult("success", "sent")),
    })()
    monkeypatch.setattr(executor, "_get_handler", lambda _kind: handler)
    try:
        item = _proposal("held")
        executor.queue.propose(item)
        result = executor.approve(item.id, "owner")
        assert result.status == "failure"
        assert "held" in result.message
        assert calls == []
        assert executor.queue.get_raw(item.id)["status"] == "pending"
    finally:
        executor.close()


def test_nondesignated_executor_keeps_preview_inert_and_reconciliation_local(tmp_path, monkeypatch):
    from action_executor import ActionExecutor
    from actions.base import ActionResult

    root = tmp_path / "executor"
    _policy(root)
    (root / "state").mkdir()
    (root / "state" / "audit.md").write_text("", encoding="utf-8")
    monkeypatch.setattr("detect_environment.detect", lambda **_kw: type(
        "Environment", (), {"capabilities": {"filesystem_writable": True}})())
    executor = ActionExecutor(root)
    calls = []
    handler = type("Handler", (), {
        "validate": staticmethod(lambda _item: (True, "")),
        "execute": staticmethod(lambda _item: calls.append("execute") or ActionResult("success", "sent")),
        "reconcile": staticmethod(
            lambda _item, **_kw: calls.append("reconcile") or ActionResult("success", "confirmed")),
    })()
    monkeypatch.setattr(executor, "_get_handler", lambda _kind: handler)
    try:
        item = _proposal("nondesignated")
        executor.queue.propose(item)
        assert executor.approve(item.id, "owner").status == "failure"
        assert executor.queue.get_raw(item.id)["status"] == "pending"
        executor.queue._conn.execute("UPDATE actions SET status='unknown' WHERE id=?", (item.id,))  # noqa: SLF001
        executor.queue._conn.commit()  # noqa: SLF001
        outcome = executor.reconcile(item.id)
        assert outcome.status == "unknown"
        assert calls == []
    finally:
        executor.close()


def test_queue_designation_refusals_are_fail_closed(tmp_path):
    from lib import action_policy

    missing = tmp_path / "missing.db"
    with pytest.raises(ValueError, match="unavailable"):
        action_policy.queue_identity(missing)
    with sqlite3.connect(tmp_path / "invalid.db") as db:
        db.execute("CREATE TABLE queue_authority(singleton_key INTEGER,queue_id TEXT)")
        db.execute("INSERT INTO queue_authority VALUES(1,'invalid')")
    with pytest.raises(ValueError, match="invalid"):
        action_policy.queue_identity(tmp_path / "invalid.db")
    with pytest.raises(ValueError, match="ordinary"):
        action_policy._queue_file_id(tmp_path)  # noqa: SLF001

    queue_root = tmp_path / "queue"
    queue = ActionQueue(queue_root)
    try:
        row = queue.get_raw("missing")
        assert row is None
        designation = _trusted_record()
        designation.mkdir()
        with pytest.raises(ValueError, match="ordinary"):
            action_policy.require_dispatch_designation(
                queue._db_path, queue_root,  # noqa: SLF001
                {"action_type": "reminder_create"}, record_path=designation,
            )
        designation.rmdir()
        designation.write_text("x" * 20_000, encoding="utf-8")
        with pytest.raises(ValueError, match="exceeds"):
            action_policy.require_dispatch_designation(
                queue._db_path, queue_root,  # noqa: SLF001
                {"action_type": "reminder_create"}, record_path=designation,
            )
        designation.write_text("{}", encoding="utf-8")
        with pytest.raises(ValueError, match="schema"):
            action_policy.require_dispatch_designation(
                queue._db_path, queue_root,  # noqa: SLF001
                {"action_type": "reminder_create"}, record_path=designation,
            )
        designation.unlink()
        _designate(queue, queue_root)
        with pytest.raises(ValueError, match="approval history"):
            action_policy.require_dispatch_designation(
                queue._db_path, queue_root,  # noqa: SLF001
                {"action_type": "reminder_create", "authority_queue_id": "wrong"},
            )
    finally:
        queue.close()


def test_queue_migrates_legacy_receipt_table(tmp_path):
    path = tmp_path / "legacy-actions.db"
    with sqlite3.connect(path) as db:
        db.execute("CREATE TABLE action_dispatch_receipts(operation_key TEXT,action_id TEXT PRIMARY KEY)")
    queue = ActionQueue(path)
    try:
        columns = {row[1] for row in queue._conn.execute("PRAGMA table_info(action_dispatch_receipts)")}  # noqa: SLF001
        assert "receipt" in columns
    finally:
        queue.close()


def test_existing_queue_authority_gets_one_durable_identity(tmp_path):
    path = tmp_path / "legacy-authority.db"
    with sqlite3.connect(path) as db:
        db.execute(
            "CREATE TABLE queue_authority(singleton_key INTEGER PRIMARY KEY,generation INTEGER,host TEXT,"
            "promoted_at TEXT,former_host_revoked_at TEXT,transfer_pending INTEGER,transfer_json TEXT,"
            "retirement_json TEXT,queue_id TEXT)"
        )
        db.execute("INSERT INTO queue_authority VALUES(1,1,NULL,'x',NULL,0,NULL,NULL,NULL)")
    first = ActionQueue(path)
    first_id = first.authority_state()["queue_id"]
    first.close()
    second = ActionQueue(path)
    try:
        assert second.authority_state()["queue_id"] == first_id
    finally:
        second.close()


def test_queue_authority_migration_rolls_back_on_identity_publish_failure(tmp_path):
    queue = ActionQueue(tmp_path / "queue")
    inner = queue._conn  # noqa: SLF001

    class FailingIdentity:
        def execute(self, sql, *args, **kwargs):
            if "UPDATE queue_authority SET queue_id" in sql:
                raise RuntimeError("synthetic identity publication failure")
            return inner.execute(sql, *args, **kwargs)

        def __getattr__(self, name):
            return getattr(inner, name)

    queue._conn = FailingIdentity()  # noqa: SLF001
    try:
        with pytest.raises(RuntimeError, match="identity publication"):
            queue._migrate_schema_if_needed()  # noqa: SLF001
        assert not inner.in_transaction
    finally:
        queue._conn = inner  # noqa: SLF001
        queue.close()


def test_changed_authority_generation_refuses_existing_claim(tmp_path):
    root = tmp_path / "queue"
    queue = ActionQueue(root)
    _designate(queue, root)
    try:
        queue.propose(_proposal())
        queue.transition("same-operation", "approved", actor="owner")
        queue._conn.execute("UPDATE queue_authority SET generation=2")  # noqa: SLF001
        queue._conn.commit()  # noqa: SLF001
        with pytest.raises(ValueError, match="generation changed"):
            queue.transition("same-operation", "executing", actor="executor")
    finally:
        queue.close()


def test_executor_forwards_public_key_to_real_isolated_handler(monkeypatch):
    from action_executor import _execute_with_timeout
    from actions import reminder_create
    from lib import action_process

    seen = {}

    def execute(module, proposal, timeout, **kwargs):
        seen.update(kwargs)
        return ActionResult("success", "synthetic", None, False, None)

    monkeypatch.setattr(action_process, "execute", execute)
    result = _execute_with_timeout(
        reminder_create, _proposal(), 5, queue_path=Path("actions.db"),
        receipt_pubkey="public-key",
    )
    assert result.status == "success"
    assert seen == {"queue_path": Path("actions.db"), "receipt_pubkey": "public-key"}


def test_reminder_reconcile_never_confirms_by_title(monkeypatch):
    from actions import reminder_create

    monkeypatch.setattr(reminder_create, "_get_token", lambda: "synthetic")
    monkeypatch.setattr(reminder_create, "_resolve_list_id", lambda *_args: "stable-list")
    calls = []

    def request(url, **_kwargs):
        calls.append(url)
        return {"value": [{"id": "unrelated", "title": _proposal().parameters["title"]}]}

    monkeypatch.setattr(reminder_create, "_graph_request", request)
    result = reminder_create.reconcile(_proposal(), since="2026-10-20T00:00:00Z", receipt=None)
    assert result.status == "unknown"
    assert calls == []
