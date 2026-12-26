from __future__ import annotations

import hashlib
import json
from contextlib import nullcontext
from datetime import datetime, timezone
from pathlib import Path

import pytest

import handoff
import session_stop
from lib import state_writer
from lib.state_writer import StateWriteConflict
from lib.write_refusals import RefusalStateUnknown


NOW = datetime(2026, 11, 19, 20, 0, tzinfo=timezone.utc)


def _set_local(tmp_path: Path, monkeypatch) -> Path:
    local = tmp_path / "local"
    monkeypatch.setenv("ARTHA_LOCAL_DIR", str(local))
    return local


def _root_with_target(tmp_path: Path) -> tuple[Path, Path]:
    root = tmp_path / "workspace"
    target = root / "state" / "goals.md"
    target.parent.mkdir(parents=True)
    target.write_text("synthetic\n", encoding="utf-8")
    return root, target


def _manifest(root: Path, target: Path) -> Path:
    manifest = root / "state" / ".handoff.json"
    manifest.write_text(
        json.dumps({
            "schema_version": 1,
            "sealed_at": NOW.isoformat(),
            "host": "synthetic-host-a",
            "owner_confirmed_sync": True,
            "seal_origin": "automatic",
            "files": {"state/goals.md": hashlib.sha256(target.read_bytes()).hexdigest()},
        }),
        encoding="utf-8",
    )
    return manifest


@pytest.mark.parametrize("payload", [
    {"schema_version": 2},
    {"pending_run": ""},
    {"manifest_revision": ""},
    {"seal_origin": "future-origin"},
])
def test_handoff_rejects_invalid_acceptance_records(tmp_path, monkeypatch, payload):
    local = _set_local(tmp_path, monkeypatch)
    root = tmp_path / "workspace"
    acceptance = local / "light-handoff" / (
        hashlib.sha256(str(root.resolve()).encode()).hexdigest()[:16] + ".json"
    )
    acceptance.parent.mkdir(parents=True)
    acceptance.write_text(json.dumps(payload), encoding="utf-8")

    assert handoff._read_acceptance(root).status == "unreadable"


@pytest.mark.parametrize("payload", [
    {
        "schema_version": 1,
        "sealed_at": NOW.isoformat(),
        "host": "A",
        "owner_confirmed_sync": False,
        "files": {},
    },
    {
        "schema_version": 1,
        "sealed_at": NOW.isoformat(),
        "host": "A",
        "owner_confirmed_sync": True,
        "pending_run": "",
        "files": {},
    },
])
def test_handoff_rejects_invalid_manifest_fields(tmp_path, payload):
    path = tmp_path / ".handoff.json"
    path.write_text(json.dumps(payload), encoding="utf-8")

    with pytest.raises(ValueError, match="handoff"):
        handoff._read_manifest_bytes(path)


def test_handoff_acceptance_and_progress_include_pending_marker(tmp_path, monkeypatch):
    root, _target = _root_with_target(tmp_path)
    _set_local(tmp_path, monkeypatch)
    acceptance = handoff._acceptance_path(root)
    progress = acceptance.with_suffix(".progress.json")
    progress.parent.mkdir(parents=True, exist_ok=True)
    manifest_bytes = b"manifest"
    accepted = handoff._acceptance_payload(
        manifest_bytes,
        {"seal_origin": "automatic", "pending_run": "run-1", "host": "synthetic-host-a"},
        NOW,
        hostname="synthetic-host-a",
    )
    assert accepted["pending_run"] == "run-1"

    progress.write_text("not-json", encoding="utf-8")
    result = handoff._read_pending_progress(
        root,
        pending_run="run-1",
        manifest_revision="revision-1",
        current_host="synthetic-host-a",
    )
    assert result is not None and result.status == "unverified"

    progress.write_text(json.dumps({
        "schema_version": 1,
        "pending_run": "other-run",
        "manifest_revision": "revision-1",
        "host": "synthetic-host-a",
    }), encoding="utf-8")
    result = handoff._read_pending_progress(
        root,
        pending_run="run-1",
        manifest_revision="revision-1",
        current_host="synthetic-host-a",
    )
    assert result is not None and "does not match" in result.message

    progress.write_text("[]", encoding="utf-8")
    assert handoff._read_private_progress(root, acceptance).status == "unreadable"


def test_atomic_json_reports_unreadable_pinned_generation(tmp_path, monkeypatch):
    path = tmp_path / "manifest.json"
    path.write_bytes(b"old")
    original = Path.read_bytes

    def unreadable(candidate):
        if candidate == path:
            raise OSError("synthetic unreadable")
        return original(candidate)

    monkeypatch.setattr(Path, "read_bytes", unreadable)
    with pytest.raises(handoff.HandoffGenerationChanged, match="reread"):
        handoff._atomic_json(path, {"new": True}, expected_bytes=b"old")


@pytest.mark.parametrize("edge", [
    "origin",
    "generation-mismatch",
    "acceptance",
    "progress-unreadable",
    "progress-valid",
    "accepted-pending",
    "manifest-unreadable",
    "conflict-scan",
    "refusal-state",
    "publication-error",
])
def test_seal_refusal_edges(tmp_path, monkeypatch, edge):
    root, _target = _root_with_target(tmp_path)
    _set_local(tmp_path, monkeypatch)
    monkeypatch.setattr(handoff, "_targets", lambda *_args, **_kwargs: ())
    monkeypatch.setattr(
        "catchup_core.session_lock.publication_fence",
        lambda *_args, **_kwargs: nullcontext(),
    )
    manifest = root / "state" / ".handoff.json"
    kwargs = {"owner_confirmed_sync": True, "_already_fenced": True}

    if edge == "origin":
        kwargs["seal_origin"] = "future-origin"
    elif edge == "generation-mismatch":
        manifest.write_bytes(b"new")
        kwargs["_expected_manifest_bytes"] = b"old"
    elif edge == "acceptance":
        monkeypatch.setattr(
            handoff, "_read_acceptance",
            lambda *_args, **_kwargs: handoff.AcceptanceEvidence("unreadable", message="bad"),
        )
    elif edge == "progress-unreadable":
        monkeypatch.setattr(
            handoff, "_read_private_progress",
            lambda *_args, **_kwargs: handoff.AcceptanceEvidence("unreadable", message="bad"),
        )
    elif edge == "progress-valid":
        monkeypatch.setattr(
            handoff, "_read_private_progress",
            lambda *_args, **_kwargs: handoff.AcceptanceEvidence(
                "valid", {"pending_run": "run-1"}
            ),
        )
    elif edge == "accepted-pending":
        monkeypatch.setattr(handoff, "_accepted_pending", lambda _root: "run-1")
    elif edge == "manifest-unreadable":
        manifest.write_bytes(b"not-json")
    elif edge == "conflict-scan":
        monkeypatch.setattr(
            handoff, "find_conflicts",
            lambda *_args, **_kwargs: (_ for _ in ()).throw(
                handoff.ConflictScanUnknown("synthetic scan unknown")
            ),
        )
    elif edge == "refusal-state":
        monkeypatch.setattr(
            "lib.write_refusals.list_refusals",
            lambda: (_ for _ in ()).throw(RefusalStateUnknown("synthetic refusal unknown")),
        )
    elif edge == "publication-error":
        monkeypatch.setattr(handoff, "_atomic_json", lambda *_args, **_kwargs: (_ for _ in ()).throw(OSError("disk")))

    result = handoff.seal(root, **kwargs)
    assert result.status == "refused"


def test_handoff_verify_and_acceptance_fail_closed_edges(tmp_path, monkeypatch):
    root, target = _root_with_target(tmp_path)
    _set_local(tmp_path, monkeypatch)
    monkeypatch.setattr(handoff, "_targets", lambda *_args, **_kwargs: (target,))

    assert handoff.verify(root, record=False).status == "unverified"
    manifest = _manifest(root, target)
    manifest_bytes = manifest.read_bytes()
    acceptance = handoff._acceptance_path(root)
    acceptance.parent.mkdir(parents=True, exist_ok=True)
    acceptance.write_text(
        json.dumps(handoff._acceptance_payload(
            manifest_bytes,
            json.loads(manifest_bytes),
            NOW,
            hostname="synthetic-host-a",
        )),
        encoding="utf-8",
    )
    monkeypatch.setattr(
        handoff,
        "find_conflicts",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(
            handoff.ConflictScanUnknown("synthetic scan unknown")
        ),
    )
    result = handoff.verify(root, record=False)
    assert result.scan_uncertain is True

    monkeypatch.setattr(
        handoff,
        "_read_acceptance",
        lambda *_args, **_kwargs: handoff.AcceptanceEvidence("missing"),
    )
    original = Path.read_bytes
    monkeypatch.setattr(Path, "read_bytes", lambda path: b"changed" if path == manifest else original(path))
    result = handoff._record_exact_acceptance(
        root,
        manifest,
        manifest_bytes,
        json.loads(manifest_bytes),
        stamp=NOW,
        hostname="synthetic-host-a",
    )
    assert result is not None and result.status == "refused"

    monkeypatch.undo()
    _set_local(tmp_path, monkeypatch)
    with monkeypatch.context() as patch:
        patch.setattr(handoff, "_atomic_json", lambda *_args, **_kwargs: (_ for _ in ()).throw(OSError("disk")))
        result = handoff._record_exact_acceptance(
            root,
            manifest,
            manifest_bytes,
            json.loads(manifest_bytes),
            stamp=NOW,
            hostname="synthetic-host-a",
        )
    assert result is not None and "OSError" in result.message


def test_auto_seal_edges_before_and_after_publication(tmp_path, monkeypatch):
    root, _target = _root_with_target(tmp_path)
    _set_local(tmp_path, monkeypatch)
    monkeypatch.setattr(handoff, "_targets", lambda *_args, **_kwargs: ())
    manifest = root / "state" / ".handoff.json"
    manifest.write_bytes(b"observed")
    payload = {
        "schema_version": 1,
        "sealed_at": NOW.isoformat(),
        "host": "synthetic-host-a",
        "owner_confirmed_sync": True,
        "files": {},
    }
    monkeypatch.setattr(handoff, "_read_manifest_bytes", lambda _path: (b"observed", payload, NOW, "automatic"))
    monkeypatch.setattr(
        handoff, "verify", lambda *_args, **_kwargs: handoff.HandoffResult("unverified", "synthetic")
    )
    original = Path.read_bytes
    monkeypatch.setattr(Path, "read_bytes", lambda path: (_ for _ in ()).throw(OSError("disk")) if path == manifest else original(path))
    assert handoff._auto_seal_fenced(root).status == "refused"

    monkeypatch.undo()
    _set_local(tmp_path, monkeypatch)
    manifest.unlink()
    monkeypatch.setattr(handoff, "_targets", lambda *_args, **_kwargs: ())

    def sealed(*_args, **_kwargs):
        manifest.write_bytes(b"{}")
        return handoff.HandoffResult("sealed", "synthetic",
                                     manifest_revision=hashlib.sha256(b"{}").hexdigest())

    monkeypatch.setattr(handoff, "seal", sealed)
    monkeypatch.setattr(
        handoff,
        "_record_exact_acceptance",
        lambda *_args, **_kwargs: handoff.HandoffResult("refused", "synthetic acceptance refusal"),
    )
    assert handoff._auto_seal_fenced(root).message == "synthetic acceptance refusal"


def test_state_writer_handoff_admission_failures(tmp_path, monkeypatch):
    root, target = _root_with_target(tmp_path)
    monkeypatch.setattr(state_writer, "__file__", str(root / "scripts" / "lib" / "state_writer.py"))
    monkeypatch.setattr("lib.light_mode.configured_cutover", lambda _root: False)

    assert state_writer._require_current_handoff(tmp_path / "outside.md") is None
    monkeypatch.setattr("lib.light_mode.configured_cutover", lambda _root: True)
    assert state_writer._require_current_handoff(target) is None
    monkeypatch.setattr("lib.light_mode.configured_cutover", lambda _root: False)
    monkeypatch.setattr("handoff.verify", lambda *_args, **_kwargs: handoff.HandoffResult("refused", "no authority"))
    with pytest.raises(state_writer.StateWriteConflict, match="no authority"):
        state_writer._require_current_handoff(target)

    monkeypatch.setattr(
        "handoff.verify",
        lambda *_args, **_kwargs: handoff.HandoffResult(
            "verified", "active", manifest_revision="", pending_run=None
        ),
    )
    with pytest.raises(state_writer.StateWriteConflict, match="pinned manifest revision"):
        state_writer._require_current_handoff(target)

    revision = "0" * 64
    monkeypatch.setattr(
        "handoff.verify",
        lambda *_args, **_kwargs: handoff.HandoffResult(
            "verified", "active", manifest_revision=revision, pending_run=None
        ),
    )
    with pytest.raises(state_writer.StateWriteConflict, match="could not be read back"):
        state_writer._require_current_handoff(target)

    manifest = root / "state" / ".handoff.json"
    manifest.write_bytes(b"different")
    with pytest.raises(state_writer.StateWriteConflict, match="changed during verification"):
        state_writer._require_current_handoff(target)

    current_revision = hashlib.sha256(manifest.read_bytes()).hexdigest()
    monkeypatch.setattr(
        "handoff.verify",
        lambda *_args, **_kwargs: handoff.HandoffResult(
            "verified", "active", manifest_revision=current_revision, pending_run=None
        ),
    )
    with pytest.raises(state_writer.StateWriteConflict, match="generation changed"):
        state_writer._require_current_handoff(
            target,
            expected=state_writer.HandoffAdmission("old", None, None),
        )


def test_session_stop_ignores_auto_seal_error(tmp_path, monkeypatch):
    from lib import session_mode

    root, _target = _root_with_target(tmp_path)
    manifest = _manifest(root, _target)
    revision = hashlib.sha256(manifest.read_bytes()).hexdigest()
    _set_local(tmp_path, monkeypatch)
    monkeypatch.setattr(handoff, "host_id", lambda: "synthetic-host-a")
    assert handoff.verify(root, targets=(_target,), now=NOW, record=True,
                          hostname="synthetic-host-a").status == "verified"
    assert session_mode.record("session-b5", "writable", revision)
    monkeypatch.setenv("ARTHA_HOOK_SESSION_ID", "session-b5")
    monkeypatch.setattr(session_stop, "ROOT", root)
    monkeypatch.setattr(
        "catchup_core.session_lock.publication_fence",
        lambda *_args, **_kwargs: nullcontext(),
    )
    monkeypatch.setattr(session_stop, "record", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(handoff, "auto_seal",
                        lambda *_args, **_kwargs: (_ for _ in ()).throw(RuntimeError("synthetic")))
    assert session_stop.main() == 0


@pytest.mark.parametrize("writer", [
    "migrate-state",
    "migrate-occ",
    "preflight-templates",
    "preflight-open-items",
    "kb-init",
    "kb-fix",
    "vault-backup-failure",
    "vault-publication",
    "core-vault",
])
def test_direct_state_writers_require_pending_handoff_authority(
    tmp_path, monkeypatch, writer
):
    target = tmp_path / "state" / "goals.md"
    target.parent.mkdir(parents=True)
    target.write_text("---\nlast_updated: 2026-03-01\n---\nbody\n", encoding="utf-8")
    seen = []

    def refuse(path, **_kwargs):
        seen.append(Path(path))
        raise StateWriteConflict("pending handoff authority required")

    monkeypatch.setattr(state_writer, "_require_current_handoff", refuse)

    if writer == "migrate-state":
        import migrate_state
        with pytest.raises(StateWriteConflict, match="pending handoff"):
            migrate_state.migrate_file(target, "1.0", "1.1")
    elif writer == "migrate-occ":
        import migrate_occ
        with pytest.raises(StateWriteConflict, match="pending handoff"):
            migrate_occ._atomic_write(target, "replacement")
    elif writer.startswith("preflight"):
        from preflight import state_checks
        templates = target.parent / "templates"
        templates.mkdir()
        (templates / "goals.md").write_text("template\n", encoding="utf-8")
        monkeypatch.setattr(state_checks, "STATE_DIR", str(target.parent))
        if writer == "preflight-templates":
            (target).unlink()
            result = state_checks.check_state_templates(auto_fix=True)
            assert not result.passed and "held" in result.message
        else:
            open_items = target.parent / "open_items.md"
            (templates / "open_items.md").write_text("template\n", encoding="utf-8")
            result = state_checks.check_open_items(auto_fix=True)
            assert not result.passed and "held" in result.message
            assert not open_items.exists()
    elif writer.startswith("kb-"):
        import kb_lint
        if writer == "kb-init":
            with pytest.raises(StateWriteConflict, match="pending handoff"):
                kb_lint._atomic_write(target, "replacement")
        else:
            with pytest.raises(StateWriteConflict, match="pending handoff"):
                kb_lint._atomic_write_with_verify(
                    target,
                    "---\nschema_version: 1\n---\nreplacement\n",
                    "goals",
                )
    elif writer == "vault-backup-failure":
        import vault
        monkeypatch.setitem(vault._config, "STATE_DIR", target.parent)
        with pytest.raises(StateWriteConflict, match="pending handoff"):
            vault._mark_backup_failure()
    elif writer == "vault-publication":
        import vault
        age = target.with_name("goals.md.age")
        age.write_bytes(b"old")
        monkeypatch.setitem(vault._config, "STATE_DIR", target.parent)
        monkeypatch.setitem(vault._config, "SENSITIVE_FILES", [("goals", ".md")])
        monkeypatch.setattr(vault, "_ensure_encryption_ready", lambda: True)
        monkeypatch.setattr(vault, "_recover_pending_publication", lambda: False)
        monkeypatch.setattr(vault, "check_age_installed", lambda: True)
        monkeypatch.setattr(vault, "_read_lock_data", lambda: None)
        monkeypatch.setattr(vault, "_lock_host", lambda _data: ("", "synthetic-host"))
        monkeypatch.setattr(vault, "get_public_key", lambda: "recipient")
        monkeypatch.setattr(vault, "is_integrity_safe", lambda *_args: True)
        monkeypatch.setattr(vault, "_lockdown_plaintext", lambda: None)
        monkeypatch.setattr(vault, "_atomic_json_write", lambda *_args: None)
        def encrypt(_key, _source, destination):
            destination.write_bytes(b"new" * 100)
            return True

        monkeypatch.setattr(vault, "age_encrypt", encrypt)
        monkeypatch.setattr(vault, "_acquire_op_lock", lambda: True)
        monkeypatch.setattr(vault, "_release_op_lock", lambda: None)
        with pytest.raises(StateWriteConflict, match="pending handoff"):
            vault.do_encrypt()
        assert age.read_bytes() == b"old"
    else:
        from catchup_core.vault import AgeVault
        vault_store = AgeVault(
            target.parent,
            identity=lambda: "unused",
            recipient="unused",
            age_bin="/bin/true",
        )
        monkeypatch.setattr(vault_store, "_encrypt", lambda _text: b"ciphertext")
        with pytest.raises(StateWriteConflict, match="pending handoff"):
            vault_store._write("goals", "replacement", "goals", (), None, None)

    if target.exists():
        assert target.read_text(encoding="utf-8").startswith("---\n")
    assert seen


def test_core_vault_refuses_generation_change_immediately_before_replace(
    tmp_path, monkeypatch
):
    from catchup_core.vault import AgeVault

    target = tmp_path / "state" / "goals.md.age"
    target.parent.mkdir(parents=True)
    target.write_bytes(b"old")
    admission = state_writer.HandoffAdmission("revision-1", "run-1", "authority")
    calls = []

    def require(_path, *, expected=None, run_authority=None):
        calls.append((expected, run_authority))
        if expected is not None:
            raise StateWriteConflict("pending handoff generation changed")
        return admission

    monkeypatch.setattr(state_writer, "_require_current_handoff", require)
    monkeypatch.setattr(state_writer, "_handoff_commit_fence", lambda *_args: nullcontext())
    store = AgeVault(
        target.parent,
        identity=lambda: "unused",
        recipient="unused",
        age_bin="/bin/true",
    )
    monkeypatch.setattr(store, "_encrypt", lambda _text: b"new")
    with pytest.raises(StateWriteConflict, match="generation changed"):
        store._write(
            "goals",
            "---\ndomain: goals\n---\nbody\nnew\n",
            "goals",
            (),
            "---\ndomain: goals\n---\nbody\n",
            None,
        )

    assert len(calls) == 2
    assert target.read_bytes() == b"old"


def test_legacy_vault_refuses_generation_change_during_ciphertext_rollback(
    tmp_path, monkeypatch
):
    import vault

    state = tmp_path / "state"
    state.mkdir()
    target = state / "goals.md.age"
    target.write_bytes(b"published")
    backup = state / "goals.md.age.publication-previous"
    backup.write_bytes(b"previous")
    manifest = state / ".vault-publication.json"
    manifest.write_text(json.dumps({
        "schema": 1,
        "phase": "prepared",
        "entries": [{
            "target": target.name,
            "previous": backup.name,
            "had_previous": True,
            "previous_sha256": hashlib.sha256(b"previous").hexdigest(),
            "published_sha256": hashlib.sha256(b"published").hexdigest(),
        }],
    }), encoding="utf-8")
    admission = state_writer.HandoffAdmission("revision-1", "run-1", "authority")

    def require(_path, *, expected=None, run_authority=None):
        if expected is not None:
            raise StateWriteConflict("pending handoff generation changed")
        return admission

    monkeypatch.setitem(vault._config, "STATE_DIR", state)
    monkeypatch.setattr(state_writer, "_require_current_handoff", require)
    monkeypatch.setattr(state_writer, "_handoff_commit_fence", lambda *_args: nullcontext())
    with pytest.raises(StateWriteConflict, match="generation changed"):
        vault._recover_pending_publication()

    assert target.read_bytes() == b"published"
    assert backup.exists()
    assert manifest.exists()


def test_legacy_encrypt_generation_change_keeps_plaintext(
    tmp_path, monkeypatch
):
    import vault

    state = tmp_path / "state"
    state.mkdir()
    plain = state / "goals.md"
    plain.write_text("---\ndomain: goals\n---\nbody\n", encoding="utf-8")
    age = state / "goals.md.age"
    admission = state_writer.HandoffAdmission("revision-1", "run-1", "authority")

    def require(_path, *, expected=None, run_authority=None):
        if expected is not None:
            raise StateWriteConflict("pending handoff generation changed")
        return admission

    monkeypatch.setitem(vault._config, "STATE_DIR", state)
    monkeypatch.setitem(vault._config, "SENSITIVE_FILES", [("goals", ".md")])
    monkeypatch.setattr(vault, "_ensure_encryption_ready", lambda: True)
    monkeypatch.setattr(vault, "_recover_pending_publication", lambda: False)
    monkeypatch.setattr(vault, "check_age_installed", lambda: True)
    monkeypatch.setattr(vault, "_read_lock_data", lambda: None)
    monkeypatch.setattr(vault, "_lock_host", lambda _data: ("", "synthetic-host"))
    monkeypatch.setattr(vault, "get_public_key", lambda: "recipient")
    monkeypatch.setattr(vault, "is_integrity_safe", lambda *_args: True)
    monkeypatch.setattr(vault, "_lockdown_plaintext", lambda: None)
    monkeypatch.setattr(vault, "_atomic_json_write", lambda *_args: None)
    monkeypatch.setattr(state_writer, "_require_current_handoff", require)
    monkeypatch.setattr(state_writer, "_handoff_commit_fence", lambda *_args: nullcontext())

    def encrypt(_key, _source, destination):
        destination.write_bytes(b"ciphertext" * 20)
        return True

    monkeypatch.setattr(vault, "age_encrypt", encrypt)
    monkeypatch.setattr(vault, "_acquire_op_lock", lambda: True)
    monkeypatch.setattr(vault, "_release_op_lock", lambda: None)
    with pytest.raises(SystemExit):
        vault.do_encrypt()

    assert plain.exists()
    assert not age.exists()


def test_core_vault_refusal_does_not_rotate_recovery_copy(
    tmp_path, monkeypatch
):
    from catchup_core.vault import AgeVault

    target = tmp_path / "state" / "goals.md.age"
    target.parent.mkdir(parents=True)
    target.write_bytes(b"old")
    recovery = target.with_name(f"{target.name}.v1")
    recovery.write_bytes(b"recoverable")
    admission = state_writer.HandoffAdmission("revision-1", "run-1", "authority")
    calls = 0

    def require(_path, *, expected=None, run_authority=None):
        nonlocal calls
        calls += 1
        if expected is not None:
            raise StateWriteConflict("pending handoff generation changed")
        return admission

    monkeypatch.setattr(state_writer, "_require_current_handoff", require)
    monkeypatch.setattr(state_writer, "_handoff_commit_fence", lambda *_args: nullcontext())
    store = AgeVault(
        target.parent,
        identity=lambda: "unused",
        recipient="unused",
        age_bin="/bin/true",
    )
    monkeypatch.setattr(store, "_encrypt", lambda _text: b"new")
    with pytest.raises(StateWriteConflict, match="generation changed"):
        store._write(
            "goals",
            "---\ndomain: goals\n---\nbody\nnew\n",
            "goals",
            (),
            "---\ndomain: goals\n---\nbody\n",
            None,
        )

    assert calls == 2
    assert recovery.read_bytes() == b"recoverable"
    assert target.read_bytes() == b"old"


def test_rollback_rechecks_ciphertext_under_target_lock_before_restore(
    tmp_path, monkeypatch
):
    import threading
    from tests._fixtures import wait_for

    import vault
    from catchup_core.session_lock import SessionBusy, publication_fence

    state = tmp_path / "state"
    state.mkdir()
    target = state / "goals.md.age"
    target.write_bytes(b"published")
    backup = state / "goals.md.age.publication-previous"
    backup.write_bytes(b"previous")
    manifest = state / ".vault-publication.json"
    manifest.write_text(json.dumps({
        "schema": 1,
        "phase": "prepared",
        "entries": [{
            "target": target.name,
            "previous": backup.name,
            "had_previous": True,
            "previous_sha256": hashlib.sha256(b"previous").hexdigest(),
            "published_sha256": hashlib.sha256(b"published").hexdigest(),
        }],
    }), encoding="utf-8")
    admission = state_writer.HandoffAdmission("revision-1", "run-1", "authority")
    worker_started = threading.Event()
    restore_started = threading.Event()
    worker_done = threading.Event()
    completed = []

    monkeypatch.setitem(vault._config, "STATE_DIR", state)
    monkeypatch.setattr(state_writer, "_require_current_handoff", lambda *_a, **_k: admission)
    monkeypatch.setattr(state_writer, "_handoff_commit_fence", lambda *_a: nullcontext())
    original_restore = vault._atomic_bytes_write

    def observed_restore(path, content):
        restore_started.set()
        assert worker_started.wait(2)
        worker_done.wait(0.2)
        return original_restore(path, content)

    monkeypatch.setattr(vault, "_atomic_bytes_write", observed_restore)

    def concurrent_write():
        assert restore_started.wait(2)
        worker_started.set()
        def attempt():
            try:
                with publication_fence(target):
                    target.write_bytes(b"concurrent-new")
                    completed.append(True)
                    worker_done.set()
                    return True
            except SessionBusy:
                return False
        assert wait_for(attempt, timeout=3)

    worker = threading.Thread(target=concurrent_write)
    worker.start()
    assert vault._recover_pending_publication()
    worker.join(3)
    assert completed == [True]
    assert target.read_bytes() == b"concurrent-new"
