from __future__ import annotations

import hashlib
import json
import os
import shutil
import subprocess
import sys
from tests._fixtures import wait_for, write_test_state_registry
from pathlib import Path

import pytest






def _protect_progress(path, *, pre_reconciliation=False):
    from lib.state_writer import _read_bytes_and_token

    record = json.loads(path.read_text(encoding="utf-8"))
    artifact = path.parent / "protection-receipt.bin"
    targets = sorted({
        entry["target"]
        for outcome in (
            *record.get("committed", {}).values(),
            record.get("intent"),
            record.get("publication_intent"),
        )
        if isinstance(outcome, dict)
        for entry in outcome.get("targets", [])
        if isinstance(entry, dict) and isinstance(entry.get("target"), str)
    })
    revisions = {
        entry["target"]: (
            None
            if pre_reconciliation
            else _read_bytes_and_token(Path(entry["target"]))[1].revision
        )
        for outcome in (
            *record.get("committed", {}).values(),
            record.get("intent"),
            record.get("publication_intent"),
        )
        if isinstance(outcome, dict)
        for entry in outcome.get("targets", [])
        if isinstance(entry, dict) and isinstance(entry.get("target"), str)
    }
    backups = {}
    for target_name, revision in revisions.items():
        if revision:
            backup_path = path.parent / (
                hashlib.sha256(target_name.encode("utf-8")).hexdigest()[:12] + ".backup"
            )
            backup_path.write_bytes(Path(target_name).read_bytes())
            backups[target_name] = str(backup_path.resolve())
    artifact.write_text(
        json.dumps({
            "run_id": record["run_id"],
            "targets": targets,
            "revisions": revisions,
            "backups": backups,
        }, sort_keys=True),
        encoding="utf-8",
    )
    record["protection"] = {
        "verified": True,
        "run_id": record["run_id"],
        "targets": targets,
        "reference": {
            "path": str(artifact.resolve()),
            "sha256": hashlib.sha256(artifact.read_bytes()).hexdigest(),
            "size": artifact.stat().st_size,
        },
    }
    record["generation"] += 1
    path.write_text(json.dumps(record), encoding="utf-8")
    return record

def _kwargs(run_id="synthetic-r2"):
    return {
        "run_id": run_id,
        "policy_revision": "rev-3",
        "plan_revision": "plan-7",
        "upper_utc": "2030-04-09T17:00:00Z",
        "archive_date": "2030-04-09",
        "timezone_name": "Etc/UTC",
    }


def _verify_resume(record):
    return isinstance(record, dict) and bool(record.get("run_id"))


def _workspace(tmp_path, monkeypatch):
    import checkpoint
    import handoff
    from lib import state_writer
    import tool_guard

    root = tmp_path / "workspace"
    target = root / "state" / "goals.md"
    target.parent.mkdir(parents=True)
    target.write_bytes(
        b"---\nschema_version: 1\ndomain: goals\nlast_updated: 2030-04-09\n---\noriginal\n"
    )
    config = root / "config"
    config.mkdir()
    (config / "light_mode.yaml").write_text(
        "cutover: false\ntargets:\n  - state/goals.md\n", encoding="utf-8"
    )
    write_test_state_registry(root, "state/goals.md", "state/goals.md.age", "state/second.md.age", "state/new.md.age")
    local = tmp_path / "local"
    monkeypatch.setenv("ARTHA_LOCAL_DIR", str(local))
    monkeypatch.setattr(handoff, "host_id", lambda: "synthetic-host-a")
    monkeypatch.setattr(tool_guard, "_workspace_root", lambda: root)
    monkeypatch.setattr(
        checkpoint,
        "__file__",
        str(root / "scripts" / "checkpoint.py"),
    )
    monkeypatch.setattr(
        state_writer,
        "__file__",
        str(root / "scripts" / "lib" / "state_writer.py"),
    )
    sealed = handoff.seal(
        root,
        targets=(target,),
        owner_confirmed_sync=True,
        hostname="synthetic-host-a",
    )
    assert sealed.status == "sealed", sealed.message
    verified = handoff.verify(
        root,
        targets=(target,),
        record=True,
        hostname="synthetic-host-a",
    )
    assert verified.status == "verified", verified.message
    return root, target


def _queue_fixture(path):
    import sqlite3

    path.parent.mkdir(parents=True, exist_ok=True)
    connection = sqlite3.connect(path)
    try:
        connection.execute(
            "CREATE TABLE IF NOT EXISTS actions "
            "(id TEXT, action_type TEXT, status TEXT, result_status TEXT, updated_at TEXT)"
        )
        connection.commit()
    finally:
        connection.close()


def _ready(tmp_path, monkeypatch):
    from checkpoint import begin_pipeline_progress, transition_pipeline_progress

    local = tmp_path / "local"
    workspace = tmp_path / "workspace"
    if workspace.exists():
        _queue_fixture(workspace / "state" / "actions.db")
    path = local / "pipeline-checkpoint.json"
    claim = begin_pipeline_progress(path=path, **_kwargs())
    evidence = local / "snapshot.jsonl"
    evidence.write_bytes(b"evidence\n")
    ref = {
        "path": str(evidence.resolve()),
        "size": evidence.stat().st_size,
        "sha256": hashlib.sha256(evidence.read_bytes()).hexdigest(),
    }
    ready = transition_pipeline_progress(
        path=path,
        expected_run_id=claim["run_id"],
        expected_attempt=claim["attempt"],
        expected_generation=claim["generation"],
        expected_phase="collecting",
        phase="evidence_ready",
        evidence_ref=ref,
    )
    return path, ready


def _resume_snapshot(path, ready, *, scope_revision="scope", update_checkpoint=True):
    import pipeline
    from lib import connector_coverage as coverage
    from lib import local_paths

    config = pipeline.load_connectors_config()
    output = Path(ready["evidence_ref"]["path"])
    store = coverage.CoverageStore()
    if store.current_run_claim() != (ready["run_id"], ready["attempt"]):
        assert store.publish_current_run_id(
            ready["run_id"], ready["attempt"], expected_claim=store.current_run_claim(),
        )
    publication = pipeline._write_pipeline_snapshot(
        output, ['{"id":"synthetic","source":"synthetic"}'], "complete",
        authorization_config=config,
        authorization_digest=local_paths.pipeline_authorization_digest(config),
        connector_status={"synthetic": "complete"},
        record_connectors=["synthetic"],
        destination_intervals=[{
            "connector": "synthetic", "run_id": ready["run_id"],
            "installation": str(output.parent.resolve()),
            "window_start": "2030-04-09T00:00:00Z",
            "window_end": ready["upper_utc"], "scope_revision": scope_revision,
        }],
        run_id=ready["run_id"], attempt=ready["attempt"],
    )
    store.record(coverage.ConnectorRun(
        "synthetic", 1, 0, [], None,
        [coverage.ScopeResult("synthetic", "complete", records=1)],
        elapsed=0.0, window_start="2030-04-09T00:00:00Z",
        window_end=ready["upper_utc"], scope_revision=scope_revision,
    ), run_id=ready["run_id"], attempt=ready["attempt"])
    store.bind_run_snapshot(
        ["synthetic"], run_id=ready["run_id"], attempt=ready["attempt"],
        descriptor_sha256=publication["jsonl_sha256"],
    )
    assert local_paths.read_pipeline_snapshot(
        output, authorization_config=config, current_run_id=ready["run_id"],
    ) == [{"id": "synthetic", "source": "synthetic"}]
    if update_checkpoint:
        record = json.loads(path.read_text(encoding="utf-8"))
        record["evidence_ref"] = {
            "path": str(output.resolve()), "size": publication["jsonl_size"],
            "sha256": publication["jsonl_sha256"],
        }
        record["evidence_producer"] = {
            "run_id": publication["run_id"], "attempt": publication["attempt"],
            "plan_revision": publication["plan_revision"],
        }
        path.write_text(json.dumps(record), encoding="utf-8")
    return output, store


def _admitted_native(tmp_path, monkeypatch, *, root=None, target=None):
    import checkpoint
    import handoff
    from lib import state_writer

    if root is None or target is None:
        root, target = _workspace(tmp_path, monkeypatch)
    path, ready = _ready(tmp_path, monkeypatch)
    proposal = target.read_bytes().replace(b"original", b"proposed")
    intent = state_writer.capture_native_publication(
        [(target, proposal)],
        operation="native-edit",
        run_id=ready["run_id"],
        run_authority="authority-r2",
        human_confirmed=True,
    )
    bound = handoff.begin_pending_publication(
        root,
        run_id=ready["run_id"],
        attempt=ready["attempt"],
        run_authority="authority-r2",
        operation="native-edit",
        targets=[{
            "target": intent["targets"][0]["target"],
            "expected_revision": intent["targets"][0]["expected_revision"],
        }],
    )
    assert bound.status == "verified", bound.message
    publishing = checkpoint.begin_pipeline_publication(
        path=path,
        expected_run_id=ready["run_id"],
        expected_attempt=ready["attempt"],
        expected_generation=ready["generation"],
        intent=intent,
        run_authority="authority-r2",
    )
    record = json.loads(path.read_text(encoding="utf-8"))
    record["committed"]["FETCH"] = {
        "connectors_run": ["synthetic-source"],
        "targets": [],
    }
    record["generation"] += 1
    path.write_text(json.dumps(record), encoding="utf-8")
    coverage = tmp_path / "local" / "connector_coverage.json"
    coverage.write_text(json.dumps({
        "connectors": {
            "synthetic-source": {
                "last_run": {
                    "status": "complete", "records": 1, "rejected": 0,
                    "reasons": [], "error": None, "scopes": [], "delta": False,
                    "run_id": ready["run_id"], "attempt": ready["attempt"],
                    "descriptor_sha256": ready["evidence_ref"]["sha256"],
                    "cursor": "provider-synthetic-cursor",
                },
                "history": [],
            }
        }
    }), encoding="utf-8")
    publishing = checkpoint.read_pipeline_progress(path=path)

    return root, target, path, publishing, proposal, intent


def _sound_fixture(tmp_path, monkeypatch):
    import checkpoint
    import handoff
    from lib import state_writer

    root, plain = _workspace(tmp_path, monkeypatch)
    paths = [plain, root / "state" / "second.md",
             root / "state" / "goals.md.age", root / "state" / "second.md.age"]
    paths[1].write_text("---\ndomain: second\n---\nold\n", encoding="utf-8")
    from catchup_core.vault import AgeVault
    keygen = shutil.which("age-keygen")
    assert keygen, "age-keygen must be installed"
    key = subprocess.run([keygen], capture_output=True, text=True, check=True)
    secret = next(line for line in key.stdout.splitlines() if line.startswith("AGE-SECRET-KEY-"))
    public = next(line for line in key.stderr.splitlines() if "Public key" in line).split(": ")[1]
    vault = AgeVault(root / "state", identity=lambda: secret, recipient=public)
    for name in ("goals", "second"):
        vault.write(name, f"---\ndomain: {name}\n---\nold\n- OI-100\n")
    path, ready = _ready(tmp_path, monkeypatch)
    targets = []
    for target in paths:
        _, token = state_writer._read_bytes_and_token(target)
        targets.append({"target": token.target, "expected_revision": token.revision,
                        "expected_identity": list(token.native_identity),
                        "proposed_sha256": "0" * 64, "proposed_size": 0})
    intent = {"schema_version": 1, "operation": "native-edit", "targets": targets}
    bound = handoff.begin_pending_publication(
        root, run_id=ready["run_id"], attempt=ready["attempt"], run_authority="authority-r2",
        operation="native-edit",
        targets=[{"target": entry["target"], "expected_revision": entry["expected_revision"]}
                  for entry in targets],
    )
    assert bound.status == "verified", bound.message
    record = checkpoint.begin_pipeline_publication(
        path=path, expected_run_id=ready["run_id"], expected_attempt=ready["attempt"],
        expected_generation=ready["generation"], intent=intent, run_authority="authority-r2",
    )
    record["intent"] = None
    record["intent_attempt"] = None
    record["generation"] += 1
    path.write_text(json.dumps(record), encoding="utf-8")
    return root, paths, path, record, vault


def _sound_args(record, operation="vault"):
    return {"managed_run_id": record["run_id"], "managed_attempt": record["attempt"],
            "managed_generation": record["generation"], "managed_operation": operation}


def test_sound_encrypted_and_plain_writes_keep_every_target(tmp_path, monkeypatch):
    import checkpoint
    from lib import state_writer

    _, paths, path, record, vault = _sound_fixture(tmp_path, monkeypatch)
    for name in ("goals", "second"):
        old, revision = vault.read_versioned(name)
        vault.write(name, old.replace("old", "new"), expected_revision=revision,
                    **_sound_args(record))
        record = checkpoint.read_pipeline_progress(path=path)
    for target in (paths[0], paths[1], paths[0]):
        old, token = state_writer.read_versioned(target)
        state_writer.write(target, old + "updated\n", expected_token=token, snapshot=False,
                           pii_check=False, **_sound_args(record, "plain"))
        record = checkpoint.read_pipeline_progress(path=path)
    for operation, targets in (("vault", paths[2:]), ("plain", paths[:2])):
        entries = record["committed"][operation]["targets"]
        assert {entry["target"] for entry in entries} == {
            os.path.normcase(str(target.absolute())) for target in targets
        }
        assert len(entries) == 2
    assert record["committed"]["plain"]["targets"][0]["revision"] != record["committed"]["plain"]["targets"][1]["revision"]
    assert record["committed"]["plain"]["targets"][0]["revision"] == state_writer.read_versioned(paths[0])[1].revision


@pytest.mark.parametrize("point", ["after-read", "after-encrypt", "before-replace"])
def test_sound_managed_vault_refuses_stale_edits(tmp_path, monkeypatch, point):
    _, paths, _, record, vault = _sound_fixture(tmp_path, monkeypatch)
    from catchup_core import vault as module
    old, revision = vault.read_versioned("goals")
    target = paths[2]
    def intervene():
        target.write_bytes(vault.encrypt_artifact(old.replace("old", "foreign")))
    if point == "after-read":
        intervene()
    elif point == "after-encrypt":
        real = vault._encrypt
        def encrypt(text):
            blob = real(text)
            target.write_bytes(real(old.replace("old", "foreign")))
            return blob
        monkeypatch.setattr(vault, "_encrypt", encrypt)
    else:
        real = module.os.fsync
        called = False
        def sync(fd):
            nonlocal called
            if not called:
                called = True
                intervene()
            return real(fd)
        monkeypatch.setattr(module.os, "fsync", sync)
    with pytest.raises(module.VaultConflict):
        vault.write("goals", old.replace("old", "new"), expected_revision=revision,
                    **_sound_args(record))
    assert vault.read("goals") == old.replace("old", "foreign")


@pytest.mark.parametrize("failure", ["structure", "removed", "conflict"])
def test_sound_managed_vault_keeps_safety_checks(tmp_path, monkeypatch, failure):
    from catchup_core import vault as module
    _, paths, _, record, vault = _sound_fixture(tmp_path, monkeypatch)
    old, revision = vault.read_versioned("goals")
    candidate = old.replace("old", "new")
    if failure == "structure":
        candidate = "bad"
    elif failure == "removed":
        candidate = old.replace("OI-100", "new")
    else:
        (paths[2].parent / "goals-HOST.md.age").write_bytes(b"conflict")
    with pytest.raises(module.VaultError):
        vault.write("goals", candidate, expected_revision=revision, **_sound_args(record))
    assert vault.read("goals") == old


@pytest.mark.parametrize("point", ["intent", "replacement", "result"])
def test_sound_real_process_kill_classifies_ciphertext(tmp_path, monkeypatch, point):
    import checkpoint
    root, paths, path, record, vault = _sound_fixture(tmp_path, monkeypatch)
    old, revision = vault.read_versioned("goals")
    key = vault._identity()
    child = """
import os, sys
from pathlib import Path
import checkpoint, handoff
from lib import state_writer
from catchup_core.vault import AgeVault
root, checkpoint_path, point, key, recipient, revision = sys.argv[1:]
checkpoint.__file__ = str(Path(root)/'scripts'/'checkpoint.py')
state_writer.__file__ = str(Path(root)/'scripts'/'lib'/'state_writer.py')
handoff.host_id = lambda: 'synthetic-host-a'
record = checkpoint.read_pipeline_progress(path=Path(checkpoint_path))
vault = AgeVault(Path(root)/'state', identity=lambda:key, recipient=recipient)
def kill(*args, **kwargs):
    os._exit(86)
if point == 'intent':
    real = checkpoint.begin_pipeline_effect
    def begin(**kwargs):
        result = real(**kwargs)
        kill()
    checkpoint.begin_pipeline_effect = begin
elif point == 'replacement':
    real = os.replace
    def replace(src, dst):
        real(src, dst)
        if Path(dst).name == 'goals.md.age':
            kill()
    os.replace = replace
else:
    checkpoint.complete_pipeline_effect = kill
vault.write('goals', '---\\ndomain: goals\\n---\\nnew\\n- OI-100\\n', expected_revision=revision,
 managed_run_id=record['run_id'], managed_attempt=record['attempt'],
 managed_generation=record['generation'], managed_operation='vault')
"""
    result = subprocess.run([sys.executable, "-c", child, str(root), str(path), point,
                             key, vault._recipient, revision],
                            env={**os.environ, "PYTHONPATH": str(Path(__file__).resolve().parents[2] / "scripts")},
                            capture_output=True, text=True, timeout=60)
    assert result.returncode == 86, result.stderr
    current = checkpoint.read_pipeline_progress(path=path)
    assert current["intent"] is not None
    if point == "intent":
        assert vault.read("goals") == old
        assert checkpoint._reconcile_pipeline_intent(current, run_authority="authority-r2")["status"] == "pending"
    else:
        assert vault.read("goals") == old.replace("old", "new")
        assert checkpoint._reconcile_pipeline_intent(current, run_authority="authority-r2")["status"] == "committed"
    paths[2].write_bytes(vault.encrypt_artifact(old.replace("old", "other")))
    with pytest.raises(checkpoint.PipelineCheckpointConflict, match="uncertain"):
        checkpoint._reconcile_pipeline_intent(current, run_authority="authority-r2")


@pytest.mark.parametrize("step", ["encrypted-1", "encrypted-2", "plain-1", "plain-2", "plain-update"])
def test_sound_kill_after_each_write_keeps_all_results(tmp_path, monkeypatch, step):
    import checkpoint
    from lib import state_writer
    root, paths, path, record, vault = _sound_fixture(tmp_path, monkeypatch)
    order = ["encrypted-1", "encrypted-2", "plain-1", "plain-2", "plain-update"]
    for item in order[:order.index(step)]:
        if item.startswith("encrypted"):
            name = "goals" if item == "encrypted-1" else "second"
            old, revision = vault.read_versioned(name)
            vault.write(name, old.replace("old", "new"), expected_revision=revision,
                        **_sound_args(record))
        else:
            target = paths[1] if item == "plain-2" else paths[0]
            old, token = state_writer.read_versioned(target)
            state_writer.write(target, old + "updated\n", expected_token=token,
                               snapshot=False, pii_check=False, **_sound_args(record, "plain"))
        record = checkpoint.read_pipeline_progress(path=path)
    child = """
import os, sys
from pathlib import Path
import checkpoint, handoff
from lib import state_writer
from catchup_core.vault import AgeVault
root, checkpoint_path, step, key, recipient = sys.argv[1:]
checkpoint.__file__ = str(Path(root)/'scripts'/'checkpoint.py')
state_writer.__file__ = str(Path(root)/'scripts'/'lib'/'state_writer.py')
handoff.host_id = lambda: 'synthetic-host-a'
record = checkpoint.read_pipeline_progress(path=Path(checkpoint_path))
args = dict(managed_run_id=record['run_id'], managed_attempt=record['attempt'],
            managed_generation=record['generation'], managed_operation='vault' if step.startswith('encrypted') else 'plain')
real = checkpoint.complete_pipeline_effect
def complete(**kwargs):
    real(**kwargs)
    os._exit(86)
checkpoint.complete_pipeline_effect = complete
if step.startswith('encrypted'):
    vault = AgeVault(Path(root)/'state', identity=lambda:key, recipient=recipient)
    name = ('goals' if step == 'encrypted-1' else 'second')
    old, revision = vault.read_versioned(name)
    vault.write(name, old.replace('old', 'new'), expected_revision=revision, **args)
else:
    target = Path(root)/'state'/('second.md' if step == 'plain-2' else 'goals.md')
    old, token = state_writer.read_versioned(target)
    state_writer.write(target, old+'updated\\n', expected_token=token, snapshot=False, pii_check=False, **args)
"""
    result = subprocess.run([sys.executable, "-c", child, str(root), str(path), step,
                             vault._identity(), vault._recipient],
                            env={**os.environ, "PYTHONPATH": str(Path(__file__).resolve().parents[2] / "scripts")},
                            capture_output=True, text=True, timeout=60)
    assert result.returncode == 86, result.stderr
    committed = checkpoint.read_pipeline_progress(path=path)["committed"]
    expected = {"vault": [], "plain": []}
    for item in order[:order.index(step) + 1]:
        operation = "vault" if item.startswith("encrypted") else "plain"
        target = paths[3 if item == "encrypted-2" else 2] if operation == "vault" else paths[1 if item == "plain-2" else 0]
        expected[operation].append(os.path.normcase(str(target.absolute())))
    for operation, targets in expected.items():
        assert {entry["target"] for entry in committed.get(operation, {}).get("targets", [])} == set(targets)
        assert len(committed.get(operation, {}).get("targets", [])) == len(set(targets))


def test_sound_two_processes_contend_for_one_encrypted_target(tmp_path, monkeypatch):
    root, paths, path, record, vault = _sound_fixture(tmp_path, monkeypatch)
    _, revision = vault.read_versioned("goals")
    child = """
import os, sys, time
from pathlib import Path
import checkpoint, handoff
from lib import state_writer
from catchup_core.vault import AgeVault
root, checkpoint_path, key, recipient, revision, marker, role, run_id, attempt, generation = sys.argv[1:]
checkpoint.__file__ = str(Path(root)/'scripts'/'checkpoint.py')
state_writer.__file__ = str(Path(root)/'scripts'/'lib'/'state_writer.py')
handoff.host_id = lambda: 'synthetic-host-a'
record = dict(run_id=run_id, attempt=int(attempt), generation=int(generation))
vault = AgeVault(Path(root)/'state', identity=lambda:key, recipient=recipient)
if role == 'first':
    real = checkpoint.begin_pipeline_effect
    def begin(**kwargs):
        result = real(**kwargs)
        Path(marker).touch()
        while not Path(marker+'.release').exists(): time.sleep(.01)
        return result
    checkpoint.begin_pipeline_effect = begin
try:
    vault.write('goals', '---\\ndomain: goals\\n---\\n'+role+'\\n- OI-100\\n', expected_revision=revision,
      managed_run_id=record['run_id'], managed_attempt=record['attempt'],
      managed_generation=record['generation'], managed_operation='vault')
except Exception as exc:
    print(type(exc).__name__+': '+str(exc))
    sys.exit(20)
"""
    marker = tmp_path / "ready"
    args = [str(root), str(path), vault._identity(), vault._recipient, revision, str(marker)]
    env = {**os.environ, "PYTHONPATH": str(Path(__file__).resolve().parents[2] / "scripts")}
    first = subprocess.Popen([sys.executable, "-c", child, *args, "first", record["run_id"],
                              str(record["attempt"]), str(record["generation"])], env=env,
                             stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    try:
        assert wait_for(marker.exists, timeout=3)
        second = subprocess.run([sys.executable, "-c", child, *args, "second", record["run_id"],
                                 str(record["attempt"]), str(record["generation"])], env=env,
                                capture_output=True, text=True, timeout=60)
        assert second.returncode == 20
        assert "busy" in second.stdout + second.stderr
    finally:
        Path(str(marker) + ".release").touch()
        stdout, stderr = first.communicate(timeout=60)
    assert first.returncode == 0, stdout + stderr
    assert "first" in vault.read("goals")


def test_sound_vault_auto_binds_pending_checkpoint(tmp_path, monkeypatch):
    import checkpoint
    _, _, path, _, vault = _sound_fixture(tmp_path, monkeypatch)
    old, revision = vault.read_versioned("goals")
    vault.write("goals", old.replace("old", "new"), expected_revision=revision)
    record = checkpoint.read_pipeline_progress(path=path)
    assert record["committed"]["vault"]["targets"][0]["status"] == "committed"


def test_sound_managed_vault_creation_reconciles_absent_original(tmp_path, monkeypatch):
    import checkpoint
    _, paths, path, record, vault = _sound_fixture(tmp_path, monkeypatch)
    real = checkpoint.begin_pipeline_effect
    def begin(**kwargs):
        result = real(**kwargs)
        assert checkpoint._reconcile_pipeline_intent(result, run_authority="authority-r2")["status"] == "pending"
        return result
    monkeypatch.setattr(checkpoint, "begin_pipeline_effect", begin)
    target = paths[2].parent / "new.md.age"
    assert not target.exists()
    vault.write("new", "---\ndomain: new\n---\ncreated\n", expected_revision="", **_sound_args(record))
    assert vault.read("new").endswith("created\n")
    assert checkpoint.read_pipeline_progress(path=path)["committed"]["vault"]["targets"][0]["target"] == os.path.normcase(str(target.absolute()))


@pytest.mark.parametrize("failure", ["identity", "authority", "marker", "busy", "handoff"])
def test_sound_managed_vault_maps_refusals(tmp_path, monkeypatch, failure):
    import checkpoint
    from catchup_core import vault as module
    from lib import state_writer
    _, _, _, record, vault = _sound_fixture(tmp_path, monkeypatch)
    old, revision = vault.read_versioned("goals")
    args = _sound_args(record)
    if failure == "identity":
        args = {"managed_run_id": record["run_id"]}
    elif failure == "authority":
        def unavailable(**_kwargs):
            raise RuntimeError("synthetic authority")
        monkeypatch.setattr(checkpoint, "read_pipeline_effect_claim", unavailable)
    elif failure == "marker":
        monkeypatch.setattr(state_writer, "_require_current_handoff",
                            lambda *_args, **_kwargs: state_writer.HandoffAdmission("r", "other", "authority"))
    elif failure == "busy":
        def busy(*_args):
            raise module.SessionBusy("synthetic lock")
        monkeypatch.setattr(module, "publication_fences", busy)
    else:
        def handoff(*_args, **_kwargs):
            raise state_writer.StateWriteConflict("synthetic handoff")
        monkeypatch.setattr(state_writer, "_require_current_handoff", handoff)
    with pytest.raises(module.VaultConflict):
        vault.write("goals", old.replace("old", "new"), expected_revision=revision, **args)
    assert vault.read("goals") == old


def test_sound_committed_target_moves_between_operations(tmp_path, monkeypatch):
    import checkpoint
    from lib import state_writer
    _, paths, path, record, _ = _sound_fixture(tmp_path, monkeypatch)
    target = paths[0]
    for operation in ("health_check_writer", "health_check_updater"):
        old, token = state_writer.read_versioned(target)
        assert state_writer.write(target, old + operation + "\n", expected_token=token,
                                  snapshot=False, pii_check=False, **_sound_args(record, operation)).success
        record = checkpoint.read_pipeline_progress(path=path)
    resumed = checkpoint.resume_pipeline_progress(path=path, authority=_verify_resume,
                                                  run_authority="authority-r2", continuity_reliable=True)
    committed = resumed["committed"]
    assert committed["health_check_writer"]["targets"] == []
    assert [item["target"] for item in committed["health_check_updater"]["targets"]] == [
        os.path.normcase(str(target.absolute()))]
    protected = _protect_progress(path)
    checkpoint._verify_protection_record(protected)


def test_sound_partial_cancel_does_not_replace_committed_target(tmp_path):
    import checkpoint
    target = str((tmp_path / "goals.md").absolute()).lower()
    committed = {"schema_version": 1, "attempt": 1, "status": "committed", "targets": [{
        "target": target, "status": "committed", "revision": "1" * 64}]}
    pending = {"schema_version": 1, "attempt": 2, "status": "partial", "targets": [{
        "target": target, "status": "pending", "revision": "2" * 64}]}
    record = {"committed": {}}
    checkpoint._store_committed(record, "writer", committed)
    checkpoint._store_committed(record, "writer", pending)
    assert record["committed"]["writer"]["targets"] == committed["targets"]


def test_sound_checkpoint_fence_waits_through_a_legal_short_contention(tmp_path, monkeypatch):
    import checkpoint
    from contextlib import contextmanager, nullcontext
    attempts = 0
    @contextmanager
    def blocked():
        raise checkpoint.SessionBusy("synthetic contention")
        yield
    def fence(*_args, **_kwargs):
        nonlocal attempts
        attempts += 1
        if attempts <= 30:
            return blocked()
        return nullcontext()
    monkeypatch.setattr(checkpoint, "publication_fence", fence)
    with checkpoint._checkpoint_fence(tmp_path / "checkpoint"):
        pass
    assert attempts == 31


def test_sound_checkpoint_fence_exhausts_only_after_bounded_retries(tmp_path, monkeypatch):
    import checkpoint
    from contextlib import contextmanager
    attempts = 0
    @contextmanager
    def blocked():
        raise checkpoint.SessionBusy("synthetic contention")
        yield
    def fence(*_args, **_kwargs):
        nonlocal attempts
        attempts += 1
        return blocked()
    monkeypatch.setattr(checkpoint, "publication_fence", fence)
    with pytest.raises(checkpoint.SessionBusy):
        with checkpoint._checkpoint_fence(tmp_path / "checkpoint"):
            pass
    assert attempts == 100


def test_sound_managed_vault_refuses_undeclared_existing_target(tmp_path, monkeypatch):
    import checkpoint
    from catchup_core import vault as module
    _, paths, _, record, vault = _sound_fixture(tmp_path, monkeypatch)
    old, revision = vault.read_versioned("goals")
    target = paths[2]
    record_path = tmp_path / "local" / "pipeline-checkpoint.json"
    from handoff import _progress_path
    progress = _progress_path(tmp_path / "workspace")
    data = json.loads(progress.read_text(encoding="utf-8"))
    data["targets"] = [entry for entry in data["targets"] if entry["target"] != os.path.normcase(str(target.absolute()))]
    progress.write_text(json.dumps(data), encoding="utf-8")
    with pytest.raises(module.VaultConflict, match="targets do not match"):
        vault.write("goals", old.replace("old", "new"), expected_revision=revision, **_sound_args(record))
    assert checkpoint.read_pipeline_progress(path=record_path)["intent"] is None


def test_sound_managed_vault_readback_is_one_observation(tmp_path, monkeypatch):
    import checkpoint
    from catchup_core import vault as module
    from lib import state_writer
    _, paths, path, record, vault = _sound_fixture(tmp_path, monkeypatch)
    old, revision = vault.read_versioned("goals")
    real = state_writer._read_bytes_and_token
    changed = False
    intent = False
    real_begin = checkpoint.begin_pipeline_effect
    def begin(**kwargs):
        nonlocal intent
        result = real_begin(**kwargs)
        intent = True
        return result
    monkeypatch.setattr(checkpoint, "begin_pipeline_effect", begin)
    def read(target):
        nonlocal changed
        if Path(target) == paths[2] and not changed and intent:
            changed = True
            Path(target).write_bytes(b"foreign")
        return real(target)
    monkeypatch.setattr(state_writer, "_read_bytes_and_token", read)
    with pytest.raises(module.VaultUncertain):
        vault.write("goals", old.replace("old", "new"), expected_revision=revision, **_sound_args(record))
    assert "vault" not in checkpoint.read_pipeline_progress(path=path)["committed"]


def test_sound_existing_vault_requires_revision_but_creation_does_not(tmp_path):
    from catchup_core import vault as module
    vault = module.AgeVault(tmp_path, identity=lambda: "unused", recipient="unused")
    monkeypatch_encrypt = lambda text: text.encode()
    vault._encrypt = monkeypatch_encrypt
    vault.write("goals", "---\ndomain: goals\n---\nold\n")
    with pytest.raises(module.VaultConflict, match="expected revision"):
        vault.write("goals", "---\ndomain: goals\n---\nnew\n")
    assert vault.path_for("goals").read_bytes().endswith(b"old\n")


def test_sound_vault_refuses_invalid_revision_and_creation_race(tmp_path, monkeypatch):
    from catchup_core import vault as module
    vault = module.AgeVault(tmp_path, identity=lambda: "unused", recipient="unused")
    target = vault.path_for("goals")
    with pytest.raises(module.VaultConflict, match="invalid"):
        vault.write("goals", "---\ndomain: goals\n---\nold\n", expected_revision="invalid")
    def encrypt(_text):
        target.write_bytes(b"foreign")
        return b"candidate"
    monkeypatch.setattr(vault, "_encrypt", encrypt)
    with pytest.raises(module.VaultConflict, match="created|changed"):
        vault.write("goals", "---\ndomain: goals\n---\nnew\n")
    assert target.read_bytes() == b"foreign"


def test_sound_vault_cli_allows_revision_omission_for_creation_only(monkeypatch):
    import vault
    calls = []
    monkeypatch.setattr(vault, "do_write", lambda domain, *, expected_revision: calls.append((domain, expected_revision)))
    monkeypatch.setattr(vault.sys, "argv", ["vault.py", "write", "goals"])
    vault.main()
    assert calls == [("goals", None)]


@pytest.mark.parametrize("point", ["encrypt", "final", "publish"])
def test_sound_create_only_token_survives_every_race(tmp_path, monkeypatch, point):
    from catchup_core import vault as module
    vault = module.AgeVault(tmp_path, identity=lambda: "unused", recipient="unused")
    target = vault.path_for("goals")
    real_prepare = vault._prepare
    seen = []
    def prepare(*args):
        seen.append(args[5])
        return real_prepare(*args)
    monkeypatch.setattr(vault, "_prepare", prepare)
    def encrypt(_text):
        if point == "encrypt":
            target.write_bytes(b"foreign")
        return b"candidate"
    monkeypatch.setattr(vault, "_encrypt", encrypt)
    if point == "final":
        real = module.os.fsync
        called = False
        def sync(fd):
            nonlocal called
            if not called:
                called = True
                target.write_bytes(b"foreign")
            return real(fd)
        monkeypatch.setattr(module.os, "fsync", sync)
    if point == "publish":
        real = module.os.link
        def link(src, dst):
            target.write_bytes(b"foreign")
            return real(src, dst)
        monkeypatch.setattr(module.os, "link", link)
    with pytest.raises(module.VaultConflict):
        vault.write("goals", "---\ndomain: goals\n---\nnew\n")
    assert seen == [""]
    assert target.read_bytes() == b"foreign"


@pytest.mark.parametrize("point", ["automatic", "effect"])
def test_sound_vault_maps_checkpoint_conflicts_with_cause(tmp_path, monkeypatch, point):
    import checkpoint
    from catchup_core import vault as module
    from lib import state_writer
    _, _, _, record, vault = _sound_fixture(tmp_path, monkeypatch)
    old, revision = vault.read_versioned("goals")
    if point == "automatic":
        def fail(*_args, **_kwargs):
            raise state_writer.StateWriteConflict("synthetic binding")
        monkeypatch.setattr(state_writer, "managed_write_args", fail)
        kwargs = {}
        error = state_writer.StateWriteConflict
    else:
        def fail(*_args, **_kwargs):
            raise checkpoint.PipelineCheckpointConflict("synthetic effect")
        monkeypatch.setattr(checkpoint, "begin_pipeline_effect", fail)
        kwargs = _sound_args(record)
        error = checkpoint.PipelineCheckpointConflict
    with pytest.raises(module.VaultConflict) as raised:
        vault.write("goals", old.replace("old", "new"), expected_revision=revision, **kwargs)
    assert isinstance(raised.value.__cause__, error)


def test_sound_rotation_keeps_old_versions_when_current_already_in_v1(tmp_path):
    from catchup_core import vault as module
    vault = module.AgeVault(tmp_path, identity=lambda: "unused", recipient="unused")
    target = vault.path_for("goals")
    target.write_bytes(b"current")
    target.with_name(target.name + ".v1").write_bytes(b"current")
    target.with_name(target.name + ".v2").write_bytes(b"older")
    vault._rotate_versions(target)
    assert target.with_name(target.name + ".v1").read_bytes() == b"current"
    assert target.with_name(target.name + ".v2").read_bytes() == b"older"


def test_sound_unmanaged_crypto_precedes_locks(tmp_path, monkeypatch):
    from catchup_core import vault as module
    vault = module.AgeVault(tmp_path, identity=lambda: "unused", recipient="unused")
    target = vault.path_for("goals")
    target.write_bytes(b"old")
    calls = []
    monkeypatch.setattr(vault, "read_artifact", lambda _path: calls.append("decrypt") or "---\ndomain: goals\n---\nold\n")
    monkeypatch.setattr(vault, "_encrypt", lambda _text: calls.append("encrypt") or b"new")
    real = module.publication_fences
    def fences(*args):
        calls.append("locks")
        return real(*args)
    monkeypatch.setattr(module, "publication_fences", fences)
    vault.write("goals", "---\ndomain: goals\n---\nnew\n", expected_revision=vault.revision_for("goals")[1])
    assert calls == ["decrypt", "encrypt", "locks"]


def test_sound_unlocked_edit_immediately_before_replace_is_accepted(tmp_path, monkeypatch):
    from catchup_core import vault as module
    _, paths, _, record, vault = _sound_fixture(tmp_path, monkeypatch)
    old, revision = vault.read_versioned("goals")
    target = paths[2]
    real = module.os.replace
    changed = False
    def replace(src, dst):
        nonlocal changed
        if Path(dst) == target and not changed:
            changed = True
            target.write_bytes(vault.encrypt_artifact(old.replace("old", "foreign")))
        return real(src, dst)
    monkeypatch.setattr(module.os, "replace", replace)
    vault.write("goals", old.replace("old", "new"), expected_revision=revision, **_sound_args(record))
    assert vault.read("goals") == old.replace("old", "new")
    assert vault.read_artifact(target.with_name(target.name + ".v1")) == old


def test_sound_failed_managed_write_closes_intent_when_unchanged(tmp_path, monkeypatch):
    import checkpoint
    from catchup_core import vault as module
    _, _, path, record, vault = _sound_fixture(tmp_path, monkeypatch)
    old, revision = vault.read_versioned("goals")
    def fail(_path):
        raise OSError("synthetic rotation")
    monkeypatch.setattr(vault, "_rotate_versions", fail)
    with pytest.raises(module.VaultError, match="synthetic rotation"):
        vault.write("goals", old.replace("old", "new"), expected_revision=revision, **_sound_args(record))
    assert checkpoint.read_pipeline_progress(path=path)["intent"] is None


@pytest.mark.parametrize("ordinal", [1, 2])
@pytest.mark.parametrize("point", ["intent", "rotation", "replacement", "result"])
def test_sound_retry_after_real_kills_on_same_target(tmp_path, monkeypatch, ordinal, point):
    import checkpoint
    root, _, path, record, vault = _sound_fixture(tmp_path, monkeypatch)
    if ordinal == 2:
        old, revision = vault.read_versioned("goals")
        vault.write("goals", old.replace("old", "first"), expected_revision=revision, **_sound_args(record))
        record = checkpoint.read_pipeline_progress(path=path)
    old, revision = vault.read_versioned("goals")
    child = """
import os, sys
from pathlib import Path
import checkpoint, handoff
from lib import state_writer
from catchup_core.vault import AgeVault
root, cp, point, key, recipient, revision = sys.argv[1:]
checkpoint.__file__=str(Path(root)/'scripts'/'checkpoint.py')
state_writer.__file__=str(Path(root)/'scripts'/'lib'/'state_writer.py')
handoff.host_id=lambda:'synthetic-host-a'
record=checkpoint.read_pipeline_progress(path=Path(cp))
vault=AgeVault(Path(root)/'state', identity=lambda:key, recipient=recipient)
def kill(*args, **kwargs): os._exit(86)
if point=='intent':
    real=checkpoint.begin_pipeline_effect
    def begin(**kwargs):
        result=real(**kwargs); kill()
    checkpoint.begin_pipeline_effect=begin
elif point=='rotation':
    real=vault._rotate_versions
    def rotate(target): real(target); kill()
    vault._rotate_versions=rotate
elif point=='replacement':
    real=os.replace
    def replace(src,dst):
        real(src,dst)
        if Path(dst).name=='goals.md.age': kill()
    os.replace=replace
else: checkpoint.complete_pipeline_effect=kill
vault.write('goals','---\\ndomain: goals\\n---\\nsecond\\n- OI-100\\n',expected_revision=revision,
 managed_run_id=record['run_id'],managed_attempt=record['attempt'],
 managed_generation=record['generation'],managed_operation='vault')
"""
    result = subprocess.run([sys.executable, "-c", child, str(root), str(path), point,
                             vault._identity(), vault._recipient, revision],
                            env={**os.environ, "PYTHONPATH": str(Path(__file__).resolve().parents[2] / "scripts")},
                            capture_output=True, text=True, timeout=60)
    assert result.returncode == 86, result.stderr
    if point in {"intent", "rotation"}:
        assert vault.read("goals") == old
        record = checkpoint.read_pipeline_progress(path=path)
        vault.write("goals", old.replace("old", "retry").replace("first", "retry"), expected_revision=revision,
                    **_sound_args(record))
    else:
        assert "second" in vault.read("goals")
        resumed = checkpoint.resume_pipeline_progress(path=path, authority=_verify_resume,
                                                      run_authority="authority-r2", continuity_reliable=True)
        assert resumed["committed"]["vault"]["targets"][0]["status"] == "committed"
        current, revision = vault.read_versioned("goals")
        vault.write("goals", current.replace("second", "retry"), expected_revision=revision, **_sound_args(resumed))
    assert "retry" in vault.read("goals")
