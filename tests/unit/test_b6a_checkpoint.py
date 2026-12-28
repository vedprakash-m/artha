import json
import hashlib
import time
import threading
import subprocess
import sys
from pathlib import Path

import pytest


def test_atomic_publication_uncertainty_is_not_reported_as_unpublished(tmp_path, monkeypatch):
    import checkpoint
    from types import SimpleNamespace

    monkeypatch.setattr(checkpoint, "_validate_pipeline_record", lambda record: record)
    monkeypatch.setattr(checkpoint, "_write_atomic",
                        lambda *_args, **_kwargs: SimpleNamespace(success=False, uncertain=True))
    with pytest.raises(checkpoint.PipelineCheckpointUnavailable, match="outcome is uncertain"):
        checkpoint._publish_pipeline_record(tmp_path / "checkpoint.json", {})


@pytest.fixture
def progress(tmp_path, monkeypatch):
    import checkpoint
    import pipeline
    from tests._fixtures import register_test_connectors

    register_test_connectors(monkeypatch, test_email="connectors.google_email", other_email="connectors.google_email")

    root = tmp_path / "installation"
    if sys.platform == "win32":
        from catchup_core.quarantine_fs_windows import ensure_private_directory
        ensure_private_directory(root)
    else:
        root.mkdir()
    monkeypatch.setenv("ARTHA_LOCAL_DIR", str(root))
    monkeypatch.setattr(checkpoint, "_continuity_identity", lambda: ("boot", 1000), raising=False)
    registry = tmp_path / "connectors.yaml"
    registry.write_text("connectors: {}\n", encoding="utf-8")
    monkeypatch.setattr(pipeline, "_CONNECTORS_YAML", registry)
    return checkpoint, root / "pipeline-checkpoint.json"


def verify_owner(record):
    return record.get("run_id") == "owned"


def frozen_fields(since, *names):
    return {"lower_utc": since, "fetch_windows": {
        name: {"lower_utc": since, "upper_utc": "2030-04-09T17:00:00Z", "coverage_gap": ""}
        for name in names
    }}


def begin(module, path, run="owned", budget=100):
    return module.begin_pipeline_progress(
        path=path, run_id=run, policy_revision="policy", plan_revision="plan",
        upper_utc="2030-04-09T17:00:00Z", archive_date="2030-04-09",
        timezone_name="UTC", budget_ms=budget,
    )


def transition(module, path, record, **overrides):
    evidence = path.parent / "evidence.jsonl"
    evidence.write_bytes(b"synthetic\n")
    reference = {"path": str(evidence), "size": evidence.stat().st_size,
                 "sha256": hashlib.sha256(evidence.read_bytes()).hexdigest()}
    args = dict(path=path, expected_run_id=record["run_id"],
                expected_attempt=record["attempt"], expected_generation=record["generation"],
                phase="evidence_ready", active_ms_delta=0, evidence_ref=reference)
    args.update(overrides)
    return module.transition_pipeline_progress(**args)


def test_owned_transition_and_cumulative_restart(progress):
    module, path = progress
    first = begin(module, path)
    assert first["phase"] == "collecting"
    assert first["generation"] == 1
    reserved = module.reserve_pipeline_budget(path=path, run_id="owned", attempt=1,
                                              generation=1, requested_ms=35)
    assert reserved["reserved_ms"] == 35
    resumed = module.resume_pipeline_progress(path=path, elapsed_ms=20, authority=verify_owner)
    assert resumed["active_ms"] == 20
    assert resumed["attempt"] == 2
    assert resumed["reserved_ms"] == 0
    assert module.pipeline_remaining_active_ms(resumed, 100) == 80
    ready = transition(module, path, resumed, active_ms_delta=10)
    assert ready["phase"] == "evidence_ready"
    assert ready["active_ms"] == 30
    assert ready["generation"] == resumed["generation"] + 1


def test_foreign_stale_and_exhausted_refuse_without_effect(progress):
    module, path = progress
    first = begin(module, path)
    original = path.read_bytes()
    with pytest.raises(module.PipelineCheckpointConflict, match="unresolved"):
        begin(module, path, run="foreign")
    assert path.read_bytes() == original
    with pytest.raises(module.PipelineCheckpointConflict, match="current"):
        transition(module, path, first, expected_run_id="foreign")
    assert path.read_bytes() == original
    ready = transition(module, path, first, active_ms_delta=100)
    assert ready["hold_reason"] == "budget_exhausted"
    assert ready["phase"] == "collecting"
    original = path.read_bytes()
    with pytest.raises(module.PipelineCheckpointConflict, match="current|terminal"):
        transition(module, path, first)
    assert path.read_bytes() == original
    assert not module.claim_pipeline_work_is_current(
        path=path, run_id="owned", attempt=1, generation=ready["generation"],
        active_ms_delta=0)
    assert module.publish_pipeline_result_if_current(
        path=path, run_id="owned", attempt=1, generation=ready["generation"],
        active_ms_delta=0, publish=lambda: pytest.fail("effect ran")) is None


@pytest.mark.parametrize("phase,intent,hold", [
    ("collecting", None, None), ("evidence_ready", None, None), ("publishing", None, None),
    ("collecting", {"operation": "FETCH"}, None), ("collecting", {"operation": "FETCH"}, "budget_exhausted"),
    ("evidence_ready", None, "budget_exhausted"),
])
def test_non_budget_or_intent_progress_refuses_automatic_start(progress, monkeypatch, capsys, phase, intent, hold):
    import pipeline
    from lib.connector_coverage import CoverageStore

    module, path = progress
    record = begin(module, path)
    record = module._publish_pipeline_record(path, {**record, "phase": phase, "intent": intent, "hold_reason": hold})
    store = CoverageStore(path.parent / "connector_coverage.json")
    store.publish_current_run_id("owned", 1)
    cfg = {"connectors": {}}
    assert pipeline.run_pipeline(cfg, since="2030-04-09T00:00:00Z", coverage_run_id="new") == 3
    assert module.read_pipeline_progress(path=path) == record
    assert store.current_run_claim() == ("owned", 1)
    assert "unresolved Pipeline progress" in capsys.readouterr().err


def test_budget_hold_refuses_when_pipeline_running_lock_is_held(progress, capsys):
    import pipeline
    from catchup_core.session_lock import session_lock
    from lib.connector_coverage import CoverageStore

    module, path = progress
    cfg = _supersede_config(progress)
    record = begin(module, path)
    record = module._publish_pipeline_record(path, _dead_process({**record, "hold_reason": "budget_exhausted"}))
    store = CoverageStore(path.parent / "connector_coverage.json")
    store.publish_current_run_id("owned", 1)
    with session_lock(path.parent / "pipeline-running.lock"):
        assert pipeline.run_pipeline(cfg, since="2030-04-09T00:00:00Z",
                                     coverage_run_id="new") == 3
    assert module.read_pipeline_progress(path=path) == record
    assert store.current_run_claim() == ("owned", 1)
    assert "pipeline-running" in capsys.readouterr().err


def _supersede_config(progress):
    import pipeline
    module, path = progress
    cfg = {"connectors": {"gmail": {"enabled": True, "auth": {"method": "none"},
                                     "fetch": {"handler": "connectors.google_email"}}}}
    pipeline._CONNECTORS_YAML.write_text(json.dumps(cfg), encoding="utf-8")
    return cfg


def _dead_process(record):
    return {**record, "process_pid": 2147483647, "process_created_at": "synthetic-dead"}


def test_budget_hold_without_process_identity_refuses_as_legacy(progress, capsys):
    import pipeline
    from lib.connector_coverage import CoverageStore

    module, path = progress
    cfg = _supersede_config(progress)
    record = begin(module, path)
    record.pop("process_pid", None)
    record.pop("process_created_at", None)
    record = module._publish_pipeline_record(path, {**record, "hold_reason": "budget_exhausted"})
    store = CoverageStore(path.parent / "connector_coverage.json")
    store.publish_current_run_id("owned", 1)
    assert pipeline.run_pipeline(cfg, since="2030-04-09T00:00:00Z", coverage_run_id="new") == 3
    assert module.read_pipeline_progress(path=path) == record
    assert store.current_run_claim() == ("owned", 1)
    assert "legacy held run; manual cancel required" in capsys.readouterr().err


def test_budget_hold_refuses_recorded_live_pid(progress, capsys):
    import os
    import pipeline
    from lib.connector_coverage import CoverageStore

    module, path = progress
    cfg = _supersede_config(progress)
    record = begin(module, path)
    record = module._publish_pipeline_record(path, {
        **record, "hold_reason": "budget_exhausted", "process_pid": os.getpid(),
        "process_created_at": module.process_identity(os.getpid())[1],
    })
    store = CoverageStore(path.parent / "connector_coverage.json")
    store.publish_current_run_id("owned", 1)
    assert pipeline.run_pipeline(cfg, since="2030-04-09T00:00:00Z", coverage_run_id="new") == 3
    assert module.read_pipeline_progress(path=path) == record
    assert store.current_run_claim() == ("owned", 1)
    assert "process is still alive" in capsys.readouterr().err


def test_budget_hold_process_pid_reuse_is_not_live(progress, monkeypatch):
    import os
    import pipeline
    from lib.connector_coverage import CoverageStore

    module, path = progress
    cfg = _supersede_config(progress)
    record = begin(module, path)
    record = module._publish_pipeline_record(path, {
        **record, "hold_reason": "budget_exhausted", "process_pid": os.getpid(),
        "process_created_at": "different-process",
    })
    store = CoverageStore(path.parent / "connector_coverage.json")
    store.publish_current_run_id("owned", 1)
    monkeypatch.setattr(pipeline, "load_auth_context", lambda _conn: {})
    class Handler:
        def fetch(self, **kwargs):
            yield {"id": "synthetic", "source": "gmail", "subject": "Synthetic",
                   "body": "Synthetic", "date_iso": "2030-04-09T00:00:00Z"}
    monkeypatch.setattr(pipeline, "_load_handler", lambda _path: Handler())
    assert pipeline.run_pipeline(cfg, since="2030-04-09T00:00:00Z", coverage_run_id="new") == 0
    assert module.read_pipeline_progress(path=path)["run_id"] == "new"
    assert (path.parent / "pipeline-history" / "owned-1.json").exists()


def test_invalid_replacement_preserves_budget_hold(progress, monkeypatch, capsys):
    import pipeline
    from lib.connector_coverage import CoverageStore

    module, path = progress
    cfg = _supersede_config(progress)
    record = begin(module, path)
    record = module._publish_pipeline_record(path, _dead_process({**record, "hold_reason": "budget_exhausted"}))
    store = CoverageStore(path.parent / "connector_coverage.json")
    store.publish_current_run_id("owned", 1)
    monkeypatch.setattr(pipeline, "_current_connector_binding", lambda *_args: {"name": "gmail", "changed": True})
    assert pipeline.run_pipeline(cfg, since="2030-04-09T00:00:00Z", coverage_run_id="new") == 3
    assert module.read_pipeline_progress(path=path) == record
    assert store.current_run_claim() == ("owned", 1)
    assert "binding changed" in capsys.readouterr().err


def test_invalid_calendar_replacement_preserves_budget_hold(progress, capsys):
    import pipeline
    from lib.connector_coverage import CoverageStore

    module, path = progress
    cfg = {"connectors": {"google_calendar": {"enabled": True, "fetch": {
        "handler": "connectors.google_calendar", "account": "owner@example.invalid",
        "calendar_ids": ["synthetic"], "window_days": 1}}}}
    pipeline._CONNECTORS_YAML.write_text(json.dumps(cfg), encoding="utf-8")
    record = begin(module, path)
    record = module._publish_pipeline_record(path, _dead_process({**record, "hold_reason": "budget_exhausted"}))
    store = CoverageStore(path.parent / "connector_coverage.json")
    store.publish_current_run_id("owned", 1)
    assert pipeline.run_pipeline(cfg, source_filter=["google_calendar"], since="2000-01-01T00:00:00Z",
                                 coverage_run_id="new") == 3
    assert module.read_pipeline_progress(path=path) == record
    assert store.current_run_claim() == ("owned", 1)
    assert "calendar_window_override" in capsys.readouterr().err


def test_budget_supersede_refuses_generation_changed_under_fence(progress, monkeypatch, capsys):
    import pipeline
    from lib.connector_coverage import CoverageStore

    module, path = progress
    cfg = _supersede_config(progress)
    record = begin(module, path)
    record = module._publish_pipeline_record(path, _dead_process({**record, "hold_reason": "budget_exhausted"}))
    store = CoverageStore(path.parent / "connector_coverage.json")
    store.publish_current_run_id("owned", 1)
    real_cancel = module.cancel_pipeline_progress

    def changed(**kwargs):
        module._publish_pipeline_record(path, {**record, "generation": record["generation"] + 1})
        return real_cancel(**kwargs)

    monkeypatch.setattr(module, "cancel_pipeline_progress", changed)
    assert pipeline.run_pipeline(cfg, since="2030-04-09T00:00:00Z",
                                 coverage_run_id="new") == 3
    assert module.read_pipeline_progress(path=path)["generation"] == 2
    assert store.current_run_claim() == ("owned", 1)
    assert "changed before cancellation" in capsys.readouterr().err


def test_kill_between_transition_and_restart_twice(progress):
    module, path = progress
    first = begin(module, path)
    code = """
import json, os, sys
from pathlib import Path
sys.path.insert(0, sys.argv[1])
import checkpoint
def stop(path, record):
    os._exit(23)
checkpoint._publish_pipeline_record = stop
checkpoint.transition_pipeline_progress(path=Path(sys.argv[2]), expected_run_id='owned',
    expected_attempt=1, expected_generation=1, phase='evidence_ready', active_ms_delta=10,
    evidence_ref={'path': sys.argv[3], 'size': 10, 'sha256': sys.argv[4]})
"""
    evidence = path.parent / "evidence.jsonl"
    evidence.write_bytes(b"synthetic\n")
    process = subprocess.run(
        [sys.executable, "-B", "-c", code, str(Path(module.__file__).parent), str(path),
         str(evidence), hashlib.sha256(evidence.read_bytes()).hexdigest()],
        capture_output=True, check=False,
    )
    assert process.returncode == 23
    assert json.loads(path.read_text()) == first
    resumed = module.resume_pipeline_progress(path=path, elapsed_ms=10, authority=verify_owner)
    resumed = module.resume_pipeline_progress(path=path, elapsed_ms=10, authority=verify_owner)
    assert resumed["active_ms"] == 20
    assert resumed["attempt"] == 3
    ready = transition(module, path, resumed, active_ms_delta=10)
    assert ready["phase"] == "evidence_ready"
    assert ready["active_ms"] == 30
    with pytest.raises(module.PipelineCheckpointConflict, match="current"):
        transition(module, path, resumed)
    assert module.read_pipeline_progress(path=path) == ready


def test_pipeline_refusal_exit_three_before_coverage_or_consumer(progress, monkeypatch, capsys):
    import pipeline

    module, path = progress
    begin(module, path, run="foreign")
    monkeypatch.setattr(pipeline, "_CHECKPOINT_JSON", path)
    monkeypatch.setattr(pipeline, "_selected_connectors", lambda *_: pytest.fail("consumer selected"))
    assert pipeline.run_pipeline({}, since="2030-04-09T00:00:00Z",
                                 coverage_run_id="owned") == 3
    assert "unresolved" in capsys.readouterr().err
    assert module.read_pipeline_progress(path=path)["run_id"] == "foreign"


def test_pipeline_checkpoint_owner_preserves_foreign_progress(progress, monkeypatch):
    import pipeline

    module, path = progress
    original = begin(module, path, run="foreign")
    monkeypatch.setattr(pipeline, "_CHECKPOINT_JSON", path)
    assert not pipeline._write_checkpoint("owned", "FETCH", {})
    assert module.read_pipeline_progress(path=path) == original


def test_pipeline_exhausted_resume_refuses_exit_three_without_consumer(progress, monkeypatch, capsys):
    import pipeline

    module, path = progress
    first = begin(module, path, budget=10)
    transition(module, path, first, active_ms_delta=10)
    original = path.read_bytes()
    monkeypatch.setattr(pipeline, "_CHECKPOINT_JSON", path)
    monkeypatch.setattr(pipeline, "_selected_connectors", lambda *_: pytest.fail("consumer selected"))
    assert pipeline.run_pipeline({}, since="2030-04-09T00:00:00Z",
                                 coverage_run_id="owned", resume=True) == 3
    assert "exhausted" in capsys.readouterr().err
    assert module.read_pipeline_progress(path=path)["active_ms"] == 10
    assert path.read_bytes() == original


def test_unknown_legacy_hint_is_preserved_and_blocks_restart(progress):
    module, path = progress
    raw = '{"created_at":"2020-01-01T00:00:00Z"}'
    path.write_text(raw)
    module.clear_stale_pipeline_hint(path)
    assert not path.exists()
    assert path.with_name("pipeline-checkpoint.legacy.json").read_text() == raw
    with pytest.raises(module.PipelineCheckpointUnavailable, match="legacy"):
        module.read_pipeline_progress(path=path)


def test_synchronized_processes_have_one_conditional_winner(progress):
    module, path = progress
    first = begin(module, path)
    evidence = path.parent / "evidence.jsonl"
    evidence.write_bytes(b"synthetic\n")
    reference = {"path": str(evidence), "size": 10,
                 "sha256": hashlib.sha256(evidence.read_bytes()).hexdigest()}
    code = """
import json, sys, time
from pathlib import Path
sys.path.insert(0, sys.argv[1])
import checkpoint
path, ready, go, result = map(Path, sys.argv[2:6])
ready.touch()
while not go.exists():
    time.sleep(.01)
try:
    checkpoint.transition_pipeline_progress(path=path, expected_run_id='owned', expected_attempt=1,
        expected_generation=1, expected_phase='collecting', phase='evidence_ready',
        active_ms_delta=0, evidence_ref=json.loads(sys.argv[6]))
    result.write_text('won')
except checkpoint.PipelineCheckpointConflict:
    result.write_text('stale')
"""
    children = []
    try:
        for index in range(2):
            ready = path.parent / f"ready{index}"
            result = path.parent / f"result{index}"
            children.append(subprocess.Popen(
                [sys.executable, "-B", "-c", code, str(Path(module.__file__).parent), str(path),
                 str(ready), str(path.parent / "go"), str(result), json.dumps(reference)],
                stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            ))
        for index in range(2):
            ready = path.parent / f"ready{index}"
            for _ in range(200):
                if ready.exists():
                    break
                threading.Event().wait(.01)
            assert ready.exists()
        (path.parent / "go").touch()
        for child in children:
            stdout, stderr = child.communicate(timeout=15)
            assert child.returncode == 0, stderr.decode()
        assert sorted((path.parent / f"result{index}").read_text() for index in range(2)) == ["stale", "won"]
        assert module.read_pipeline_progress(path=path)["generation"] == first["generation"] + 1
    finally:
        for child in children:
            if child.poll() is None:
                child.kill()


def test_checkpoint_validation_and_publication_fail_closed(progress, monkeypatch):
    module, path = progress
    with pytest.raises(module.PipelineCheckpointUnavailable, match="containment"):
        module.read_pipeline_progress(path=path.parent / "other.json")
    path.write_text("{")
    with pytest.raises(module.PipelineCheckpointUnavailable, match="malformed"):
        module.read_pipeline_progress(path=path)
    path.write_text("[]")
    with pytest.raises(module.PipelineCheckpointUnavailable, match="schema"):
        module.read_pipeline_progress(path=path)
    path.unlink()
    with pytest.raises(ValueError, match="budget"):
        begin(module, path, budget=-1)
    record = begin(module, path)
    with pytest.raises(ValueError, match="elapsed"):
        module.resume_pipeline_progress(path=path, elapsed_ms=-1, authority=verify_owner)
    with pytest.raises(ValueError, match="requested"):
        module.reserve_pipeline_budget(path=path, requested_ms=-1)
    with pytest.raises(module.PipelineCheckpointConflict, match="current"):
        module.reserve_pipeline_budget(path=path, run_id="foreign", attempt=1, generation=1, requested_ms=1)
    with pytest.raises(module.PipelineCheckpointConflict, match="exhausted"):
        module.reserve_pipeline_budget(path=path, run_id="owned", attempt=1, generation=1, requested_ms=101)
    with pytest.raises(ValueError, match="transition"):
        transition(module, path, record, phase="invalid")
    with pytest.raises(module.PipelineCheckpointConflict, match="current"):
        transition(module, path, record, expected_phase="publishing")
    with pytest.raises(module.PipelineCheckpointUnavailable, match="evidence"):
        transition(module, path, record, evidence_ref=None)
    with pytest.raises(module.PipelineCheckpointUnavailable, match="invalid"):
        transition(module, path, record, evidence_ref={"path": "missing", "size": 0, "sha256": "x"})
    with pytest.raises(module.PipelineCheckpointUnavailable, match="invalid"):
        module.pipeline_remaining_active_ms({}, 10)
    with pytest.raises(ValueError, match="budget"):
        module.pipeline_remaining_active_ms(record, -1)
    original = module._write_atomic
    monkeypatch.setattr(module, "_write_atomic", lambda *_a, **_kw: type("Result", (), {"success": False})())
    with pytest.raises(module.PipelineCheckpointUnavailable, match="published"):
        module._publish_pipeline_record(path, record)
    monkeypatch.setattr(module, "_write_atomic", lambda *_a, **_kw: type("Result", (), {
        "success": False, "native_status": 0xC0000022, "failure_step": "rename",
    })())
    with pytest.raises(module.PipelineCheckpointUnavailable, match=r"published \(rename, 0xc0000022\)$"):
        module._publish_pipeline_record(path, record)
    monkeypatch.setattr(module, "_write_atomic", lambda *_a, **_kw: type("Result", (), {
        "success": False, "failure_step": "staging",
    })())
    with pytest.raises(module.PipelineCheckpointUnavailable, match=r"published \(staging\)$"):
        module._publish_pipeline_record(path, record)
    monkeypatch.setattr(module, "_write_atomic",
                        lambda target, _content, **kw: original(target, "different", **kw))
    with pytest.raises(module.PipelineCheckpointUnavailable, match="readback"):
        module._publish_pipeline_record(path, record)
    monkeypatch.setattr(module, "_write_atomic", original)


def test_checkpoint_completion_and_effect_gates(progress):
    module, path = progress
    begin(module, path)
    evidence = path.parent / "evidence.jsonl"
    evidence.write_bytes(b"synthetic\n")
    ref = {"path": str(evidence), "size": 10, "sha256": hashlib.sha256(evidence.read_bytes()).hexdigest()}
    effect = path.parent / "effect.json"
    args = dict(path=path, run_id="owned", attempt=1, generation=1, active_ms_delta=0)
    assert module.claim_pipeline_work_is_current(**args)
    assert not module.claim_pipeline_work_is_current(**{**args, "active_ms_delta": -1})
    assert module.publish_pipeline_result_if_current(
        **args, publish=lambda: "published", effect_path=effect) == "published"
    assert module.publish_pipeline_result_if_current(
        **args, publish=lambda: "published", fence_held=True) == "published"
    assert module.publish_pipeline_result_if_current(
        **args, publish=lambda: "published", fence_held=True, effect_path=effect) == "published"
    assert module.publish_pipeline_result_if_current(
        **{**args, "active_ms_delta": lambda: None}, publish=lambda: pytest.fail("effect")) is None
    with pytest.raises(module.PipelineCheckpointConflict, match="current"):
        module.complete_pipeline_collection(path=path, expected_run_id="foreign", expected_attempt=1,
                                            expected_generation=1, active_ms_delta=0,
                                            committed_updates={}, evidence_writer=lambda: ref)
    with pytest.raises(module.PipelineCheckpointUnavailable, match="invalid"):
        module.complete_pipeline_collection(path=path, expected_run_id="owned", expected_attempt=1,
                                            expected_generation=1, active_ms_delta=0,
                                            committed_updates={}, evidence_writer=lambda: None)
    completed = module.complete_pipeline_collection(
        path=path, expected_run_id="owned", expected_attempt=1, expected_generation=1,
        active_ms_delta=10, committed_updates={"fake": True}, evidence_writer=lambda: ref)
    assert completed["phase"] == "evidence_ready"
    assert completed["evidence_ref"] == ref
    assert completed["committed"] == {"fake": True}
    with pytest.raises(module.PipelineCheckpointConflict, match="current"):
        module.transition_pipeline_progress(path=path, expected_run_id="owned", expected_attempt=1,
                                            expected_generation=completed["generation"], phase="completed",
                                            active_ms_delta=0)
    publishing = module.transition_pipeline_progress(
        path=path, expected_run_id="owned", expected_attempt=1, expected_generation=completed["generation"],
        expected_phase="evidence_ready", phase="publishing", active_ms_delta=0)
    assert publishing["phase"] == "publishing"


def test_restart_continuity_and_legacy_hint_branches(progress, monkeypatch):
    module, path = progress
    with pytest.raises(module.PipelineCheckpointUnavailable, match="No Pipeline"):
        module.resume_pipeline_progress(path=path, authority=verify_owner)
    for raw in ("{", "[]", '{"schema_version":1}', '{"run_id":"x"}', '{"session_id":"x"}',
                '{"created_at":1}', '{"created_at":"bad"}', '{"created_at":"2099-01-01T00:00:00Z"}'):
        path.write_text(raw)
        module.clear_stale_pipeline_hint(path)
    path.unlink()
    record = begin(module, path)
    monkeypatch.setattr(module, "_continuity_identity", lambda: ("new-boot", 900))
    resumed = module.resume_pipeline_progress(path=path, authority=verify_owner)
    assert resumed["hold_reason"] == "budget_exhausted"
    assert resumed["active_ms"] == record["budget_ms"]
    with pytest.raises(module.PipelineCheckpointConflict, match="terminal"):
        module.resume_pipeline_progress(path=path, authority=verify_owner)
    assert module.read_pipeline_progress(path=path) == resumed


def test_pipeline_wrapper_and_fake_worker_deadline(progress, monkeypatch):
    import pipeline

    module, path = progress
    record = begin(module, path)
    record = module.reserve_pipeline_budget(path=path, run_id="owned", attempt=1, generation=1, requested_ms=50)
    evidence = path.parent / "evidence.jsonl"
    evidence.write_bytes(b"synthetic\n")
    ref = {"path": str(evidence), "size": 10, "sha256": hashlib.sha256(evidence.read_bytes()).hexdigest()}
    monkeypatch.setattr(pipeline, "_CHECKPOINT_JSON", path)
    pipeline._write_checkpoint("owned", "FETCH", {"FETCH": {}}, attempt=1,
                               generation=record["generation"], evidence_ref=ref)
    assert module.read_pipeline_progress(path=path)["phase"] == "evidence_ready"
    pipeline._write_checkpoint("owned", "FETCH", {})
    assert pipeline._fetch_one("fake", object(), {}, {}, {}, since="2030-01-01T00:00:00Z",
                               deadline=time.monotonic() - 1)[3] == "shared collection deadline exhausted"
    with pipeline._DaemonWorkers(1) as workers:
        future = workers.submit(lambda: 7)
        assert future.result(timeout=2) == 7
        future = workers.submit(lambda: (_ for _ in ()).throw(RuntimeError("synthetic")))
        with pytest.raises(RuntimeError, match="synthetic"):
            future.result(timeout=2)
    assert list(pipeline._completed_before([], time.monotonic() - 1)) == []


def test_checkpoint_faults_and_invalid_claims(progress, monkeypatch):
    module, path = progress
    record = begin(module, path)
    for key, value in (("attempt", 0), ("run_id", ""), ("delivery", "wrong")):
        invalid = dict(record, **{key: value})
        with pytest.raises(module.PipelineCheckpointUnavailable, match="schema"):
            module._validate_pipeline_record(invalid)
    with pytest.raises(ValueError, match="non-negative"):
        module._charge(record, -1)
    held = dict(record, hold_reason="budget_exhausted")
    with pytest.raises(module.PipelineCheckpointConflict, match="terminal"):
        module._charge(held, 0)
    path.write_text(json.dumps(held))
    with pytest.raises(module.PipelineCheckpointConflict, match="terminal"):
        module.reserve_pipeline_budget(path=path, run_id="owned", attempt=1, generation=1, requested_ms=1)
    path.write_text(json.dumps(dict(record, phase="completed")))
    with pytest.raises(module.PipelineCheckpointConflict, match="completed"):
        module.resume_pipeline_progress(path=path, authority=verify_owner)
    path.write_text(json.dumps(record))
    original = Path.read_text
    monkeypatch.setattr(Path, "read_text", lambda self, *a, **k: (_ for _ in ()).throw(OSError("synthetic")))
    with pytest.raises(module.PipelineCheckpointUnavailable, match="unreadable"):
        module._read_pipeline_record(path)
    monkeypatch.setattr(Path, "read_text", original)
    monkeypatch.setattr(Path, "read_text", lambda self, *a, **k: (_ for _ in ()).throw(OSError("synthetic")))
    with pytest.raises(module.PipelineCheckpointUnavailable, match="read back"):
        module._publish_pipeline_record(path, record)
    monkeypatch.setattr(Path, "read_text", original)


def test_checkpoint_evidence_and_exhausted_completion(progress):
    module, path = progress
    record = begin(module, path)
    evidence = path.parent / "evidence.jsonl"
    evidence.write_bytes(b"synthetic\n")
    ref = {"path": str(evidence), "size": 10, "sha256": hashlib.sha256(evidence.read_bytes()).hexdigest()}
    assert not module._validate_evidence_ref({"path": str(evidence), "size": True, "sha256": ref["sha256"]})
    assert not module._validate_evidence_ref({"path": str(path.parent / "missing"), "size": 0,
                                             "sha256": ref["sha256"]})
    assert not module._validate_evidence_ref({"path": str(evidence), "size": 11, "sha256": ref["sha256"]})
    assert not module._validate_evidence_ref({"path": str(path), "size": 0, "sha256": ref["sha256"]})
    held = module.complete_pipeline_collection(
        path=path, expected_run_id="owned", expected_attempt=1, expected_generation=1,
        active_ms_delta=100, committed_updates={"fake": True},
        evidence_writer=lambda: pytest.fail("evidence ran after exhaustion"))
    assert held["hold_reason"] == "budget_exhausted"
    with pytest.raises(module.PipelineCheckpointConflict, match="terminal"):
        module.complete_pipeline_collection(path=path, expected_run_id="owned", expected_attempt=1,
                                            expected_generation=held["generation"], active_ms_delta=0,
                                            committed_updates={}, evidence_writer=lambda: ref)
    assert record["active_ms"] == 0


def test_pipeline_deadline_and_reserved_output_controls(progress):
    import pipeline
    from concurrent.futures import Future

    module, path = progress
    with pytest.raises(ValueError, match="reserved"):
        pipeline._validate_output_path(str(path), path.parent)
    assert pipeline._validate_output_path(str(path.parent / "output.jsonl"), path.parent).name == "output.jsonl"
    assert list(pipeline._completed_before([Future()], time.monotonic() - 1)) == []
    workers = pipeline._DaemonWorkers(0)
    future = workers.submit(lambda: None)
    future.cancel()
    thread = threading.Thread(target=workers._worker, daemon=True)
    thread.start()
    threading.Event().wait(.05)
    workers.stopped.set()
    thread.join(timeout=2)
    assert not thread.is_alive()

    class Handler:
        def fetch(self, **_kwargs):
            yield {}
            threading.Event().wait(.05)
            yield {}

    result = pipeline._fetch_one("fake", Handler(), {}, {}, {"max_attempts": 1},
                                 since="2030-01-01T00:00:00Z", deadline=time.monotonic() + .02)
    assert result[3]
    assert module.read_pipeline_progress(path=path) is None


def test_pipeline_resume_refuses_missing_foreign_and_corrupt_claims(progress, monkeypatch, capsys):
    import pipeline

    module, path = progress
    monkeypatch.setattr(pipeline, "_CHECKPOINT_JSON", path)
    assert pipeline.run_pipeline({}, since="2030-01-01T00:00:00Z", resume=True) == 3
    assert "no recoverable" in capsys.readouterr().err
    begin(module, path, run="owned")
    assert pipeline.run_pipeline({}, since="2030-01-01T00:00:00Z", resume=True,
                                 coverage_run_id="foreign") == 3
    assert "foreign" in capsys.readouterr().err
    path.write_text("{")
    assert pipeline.run_pipeline({}, since="2030-01-01T00:00:00Z", resume=True) == 3
    assert "recovery refused" in capsys.readouterr().err


def test_pipeline_wrapper_claim_mismatches_and_cleanup_failure(progress, monkeypatch, capsys):
    import pipeline
    from preflight import runtime_checks

    module, path = progress
    monkeypatch.setattr(pipeline, "_CHECKPOINT_JSON", path)
    assert not pipeline._write_checkpoint("fresh", "fetch", {})
    assert module.read_pipeline_progress(path=path)["run_id"] == "fresh"
    assert not pipeline._write_checkpoint("fresh", "FETCH", {}, attempt=2)
    assert not pipeline._write_checkpoint("fresh", "FETCH", {}, generation=2)
    assert not pipeline._write_checkpoint("fresh", "FETCH", {})
    monkeypatch.setattr(runtime_checks, "local_dir", lambda: (_ for _ in ()).throw(OSError("synthetic")))
    runtime_checks._clear_stale_pipeline_checkpoint()
    assert "synthetic" not in capsys.readouterr().err


def test_pipeline_resume_exhausts_lost_continuity(progress, monkeypatch, capsys):
    import pipeline
    from lib.local_paths import pipeline_authorization_digest

    module, path = progress
    digest = pipeline_authorization_digest({})
    module.begin_pipeline_progress(
        path=path, run_id="owned", policy_revision=digest, plan_revision=digest,
        upper_utc="2030-04-09T17:00:00Z", archive_date="2030-04-09",
        timezone_name="UTC", budget_ms=100,
        plan_digest=pipeline._pipeline_plan_digest("2030-01-01T00:00:00Z", None, None, [], False, ""),
        **frozen_fields("2030-01-01T00:00:00Z"),
    )
    monkeypatch.setattr(pipeline, "_CHECKPOINT_JSON", path)
    monkeypatch.setattr(module, "_continuity_identity", lambda: ("other-boot", 1000))
    assert pipeline.run_pipeline({}, since="2030-01-01T00:00:00Z", resume=True,
                                 coverage_run_id="owned") == 3
    assert "exhausted" in capsys.readouterr().err
    assert module.read_pipeline_progress(path=path)["hold_reason"] == "budget_exhausted"


def test_revoked_resume_preserves_checkpoint_bytes_before_authority_check(progress, monkeypatch):
    import pipeline
    from lib.local_paths import pipeline_authorization_digest

    module, path = progress
    allowed = {"connectors": {}, "authorization_sources": {"synthetic": {"granted": True}}}
    revoked = {"connectors": {}, "authorization_sources": {"synthetic": {"granted": False}}}
    digest = pipeline_authorization_digest(allowed)
    module.begin_pipeline_progress(
        path=path, run_id="owned", policy_revision=digest, plan_revision=digest,
        upper_utc="2030-04-09T17:00:00Z", archive_date="2030-04-09",
        timezone_name="UTC", budget_ms=100,
        plan_digest=pipeline._pipeline_plan_digest("2030-04-09T00:00:00Z", None, None, [], False, ""),
        **frozen_fields("2030-04-09T00:00:00Z"),
    )
    original = path.read_bytes()
    monkeypatch.setattr(pipeline, "_CHECKPOINT_JSON", path)
    assert pipeline.run_pipeline(revoked, since="2030-04-09T00:00:00Z",
                                 resume=True, coverage_run_id="owned") == 3
    assert path.read_bytes() == original


def test_changed_plan_refuses_resume_without_checkpoint_mutation(progress, monkeypatch):
    import pipeline
    from lib.local_paths import pipeline_authorization_digest

    module, path = progress
    allowed = {"connectors": {}, "authorization_sources": {"synthetic": {"granted": True}}}
    changed = {"connectors": {"other": {}}, "authorization_sources": {"synthetic": {"granted": True}}}
    digest = pipeline_authorization_digest(allowed)
    module.begin_pipeline_progress(
        path=path, run_id="owned", policy_revision=digest, plan_revision=digest,
        upper_utc="2030-04-09T17:00:00Z", archive_date="2030-04-09",
        timezone_name="UTC", budget_ms=100,
        plan_digest=pipeline._pipeline_plan_digest(
            "2030-04-09T00:00:00Z", None, None, [{"name": "other"}], False, ""),
        **frozen_fields("2030-04-09T00:00:00Z", "other"),
    )
    original = path.read_bytes()
    monkeypatch.setattr(pipeline, "_CHECKPOINT_JSON", path)
    assert pipeline.run_pipeline(changed, since="2030-04-09T00:00:00Z",
                                 resume=True, coverage_run_id="owned") == 3
    assert path.read_bytes() == original


def test_old_process_cannot_publish_after_new_owner_resumes(progress, tmp_path):
    module, path = progress
    registry = tmp_path / "connectors.yaml"
    registry.write_text(
        "connectors:\n  test_email:\n    enabled: true\n    surface: personal\n"
        "    fetch:\n      handler: connectors.google_email\n",
        encoding="utf-8",
    )
    output = path.parent / "pipeline_output.jsonl"
    ready = path.parent / "old-ready"
    go = path.parent / "old-go"
    old_code = """
import json, sys, time
from pathlib import Path
sys.path.insert(0, sys.argv[1])
import pipeline
from tests._fixtures import register_test_connectors
register_test_connectors(test_email="connectors.google_email")
path, registry, output, ready, go = map(Path, sys.argv[2:7])
pipeline._CHECKPOINT_JSON = path
pipeline._CONNECTORS_YAML = registry
class Handler:
    def fetch(self, **kwargs):
        return []
pipeline._load_handler = lambda _name: Handler()
pipeline.load_auth_context = lambda _conn: {}
record = pipeline._record_coverage
def pause(*args, **kwargs):
    ready.touch()
    while not go.exists():
        time.sleep(.01)
    return record(*args, **kwargs)
pipeline._record_coverage = pause
cfg = {'connectors': {'test_email': {'enabled': True, 'surface': 'personal',
       'fetch': {'handler': 'connectors.google_email'}}}}
raise SystemExit(pipeline.run_pipeline(cfg, since='2030-04-09T00:00:00Z',
    coverage_run_id='owned', output_path=output))
"""
    new_code = """
import sys
from pathlib import Path
sys.path.insert(0, sys.argv[1])
import checkpoint
checkpoint.resume_pipeline_progress(path=Path(sys.argv[2]), elapsed_ms=0, continuity_reliable=True,
    authority=lambda record: record.get('run_id') == 'owned')
"""
    old = subprocess.Popen(
        [sys.executable, "-B", "-c", old_code, str(Path(module.__file__).parent), str(path),
         str(registry), str(output), str(ready), str(go)],
        stdout=subprocess.PIPE, stderr=subprocess.PIPE,
    )
    try:
        for _ in range(500):
            if ready.exists() or old.poll() is not None:
                break
            threading.Event().wait(.01)
        assert ready.exists(), old.communicate(timeout=5)[1].decode()
        snapshot_before = output.read_bytes()
        meta = output.with_name(output.name + ".meta.json")
        meta_before = meta.read_bytes()
        coverage = path.parent / "connector_coverage.json"
        coverage_before = coverage.read_bytes() if coverage.exists() else None
        new = subprocess.run(
            [sys.executable, "-B", "-c", new_code, str(Path(module.__file__).parent), str(path)],
            capture_output=True, check=False, timeout=15,
        )
        assert new.returncode == 0, new.stderr.decode()
        assert module.read_pipeline_progress(path=path)["attempt"] == 2
        go.touch()
        _, stderr = old.communicate(timeout=15)
        assert old.returncode == 3, stderr.decode()
        assert output.read_bytes() == snapshot_before
        assert meta.read_bytes() == meta_before
        assert (coverage.read_bytes() if coverage.exists() else None) == coverage_before
    finally:
        if old.poll() is None:
            old.kill()


def test_pipeline_effect_gate_rechecks_generation_and_deadline(progress):
    import pipeline

    module, path = progress
    claim = begin(module, path)
    effects = []
    assert pipeline._gate_pipeline_effect(
        claim, time.monotonic(), None, lambda: effects.append("owned")
    ) is None
    assert effects == ["owned"]
    assert pipeline._gate_pipeline_effect(
        claim, time.monotonic(), time.monotonic() - 1, lambda: effects.append("late")
    ) is pipeline._EFFECT_REFUSED
    module.resume_pipeline_progress(path=path, elapsed_ms=0, authority=verify_owner)
    assert pipeline._gate_pipeline_effect(
        claim, time.monotonic(), None, lambda: effects.append("stale")
    ) is pipeline._EFFECT_REFUSED
    assert effects == ["owned"]


def test_pipeline_effect_refusal_names_checkpoint_and_budget(progress):
    module, path = progress
    begin(module, path)
    args = dict(path=path, run_id="owned", attempt=1, generation=1, active_ms_delta=0)
    assert module.pipeline_effect_refusal(**{**args, "run_id": "foreign"}) == "superseded"
    assert module.pipeline_effect_refusal(**{**args, "attempt": 2}) == "attempt_changed"
    assert module.pipeline_effect_refusal(**{**args, "generation": 2}) == "generation_changed"
    assert module.pipeline_effect_refusal(**{**args, "active_ms_delta": 101}) == "budget_exhausted"
    assert module.pipeline_effect_refusal(**{**args, "active_ms_delta": None}) == "budget_exhausted"
    assert module.pipeline_effect_refusal(**args) == "superseded"
    module.transition_pipeline_progress(path=path, expected_run_id="owned", expected_attempt=1,
                                        expected_generation=1, phase="evidence_ready",
                                        collection_outcome="unavailable")
    assert module.pipeline_effect_refusal(**args) == "generation_changed"
    assert module.pipeline_effect_refusal(**{**args, "generation": 2}) == "phase_changed:evidence_ready"


def test_expired_collection_deadline_refuses_coverage_and_snapshot_publication(progress, tmp_path,
                                                                             monkeypatch, capsys):
    import pipeline
    import yaml

    _, path = progress
    cfg = {"connectors": {"test_email": {"enabled": True, "surface": "personal",
           "fetch": {"handler": "connectors.google_email"}}}}
    registry = tmp_path / "connectors.yaml"
    registry.write_text(yaml.safe_dump(cfg), encoding="utf-8")
    monkeypatch.setattr(pipeline, "_CHECKPOINT_JSON", path)
    monkeypatch.setattr(pipeline, "_load_handler", lambda _path: type(
        "Handler", (), {"fetch": lambda self, **_kwargs: []})())
    monkeypatch.setattr(pipeline, "load_auth_context", lambda _conn: {})
    real_clock = time.monotonic()
    offset = 0
    monkeypatch.setattr(pipeline.time, "monotonic", lambda: real_clock + offset)
    record_coverage = pipeline._record_coverage

    def expire_before_publication(*args, **kwargs):
        nonlocal offset
        offset = pipeline._COLLECTION_BUDGET_MS / 1000 + 1
        return record_coverage(*args, **kwargs)

    monkeypatch.setattr(pipeline, "_record_coverage", expire_before_publication)
    snapshot_writes = []
    snapshot = pipeline._write_pipeline_snapshot

    def write_snapshot(*args, **kwargs):
        snapshot_writes.append(args)
        return snapshot(*args, **kwargs)

    monkeypatch.setattr(pipeline, "_write_pipeline_snapshot", write_snapshot)
    output = path.parent / "pipeline_output.jsonl"
    assert pipeline.run_pipeline(cfg, since="2030-04-09T00:00:00Z",
                                 coverage_run_id="owned", output_path=output) == 3
    assert not (path.parent / "connector_coverage.json").exists()
    assert snapshot_writes == []
    assert output.read_bytes() == b""
    assert json.loads(output.with_name(output.name + ".meta.json").read_text())["status"] == "pending"
    assert "reason=budget_exhausted" in capsys.readouterr().err


def test_revoked_authority_is_checked_under_checkpoint_fence(progress, tmp_path, monkeypatch):
    import pipeline
    from lib.local_paths import pipeline_authorization_digest

    module, path = progress
    revoked = {"connectors": {}, "authorization_sources": {"synthetic": {"granted": False}}}
    registry = tmp_path / "connectors.yaml"
    registry.write_text(
        "connectors: {}\nauthorization_sources:\n  synthetic:\n    granted: false\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(pipeline, "_CONNECTORS_YAML", registry)
    digest = pipeline_authorization_digest(revoked)
    module.begin_pipeline_progress(
        path=path, run_id="owned", policy_revision=digest, plan_revision=digest,
        upper_utc="2030-04-09T17:00:00Z", archive_date="2030-04-09",
        timezone_name="UTC", budget_ms=100,
        plan_digest=pipeline._pipeline_plan_digest("2030-04-09T00:00:00Z", None, None, [], False, ""),
        **frozen_fields("2030-04-09T00:00:00Z"),
    )
    original = path.read_bytes()
    monkeypatch.setattr(pipeline, "_CHECKPOINT_JSON", path)
    assert pipeline.run_pipeline(revoked, since="2030-04-09T00:00:00Z",
                                 resume=True, coverage_run_id="owned") == 3
    assert path.read_bytes() == original


def test_coverage_helper_keeps_standalone_fallback(progress):
    import pipeline
    from lib.connector_coverage import CoverageCollector

    assert pipeline._record_coverage(CoverageCollector(), run_id="owned").startswith("Coverage:")


def test_checkpoint_advance_requires_authority_verifier(progress):
    module, path = progress
    begin(module, path)
    original = path.read_bytes()
    with pytest.raises((TypeError, module.PipelineCheckpointConflict)):
        module.resume_pipeline_progress(path=path, elapsed_ms=0)
    with pytest.raises(TypeError, match="verifier"):
        module.resume_pipeline_progress(path=path, elapsed_ms=0, authority=None)
    assert path.read_bytes() == original


def test_policy_file_changed_after_start_refuses_resume(progress, tmp_path, monkeypatch):
    import pipeline
    from lib.local_paths import pipeline_authorization_digest

    module, path = progress
    registry = tmp_path / "connectors.yaml"
    original_cfg = {"connectors": {}, "authorization_sources": {"synthetic": {"granted": True}}}
    registry.write_text(
        "connectors: {}\nauthorization_sources:\n  synthetic:\n    granted: true\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(pipeline, "_CONNECTORS_YAML", registry)
    monkeypatch.setattr(pipeline, "_CHECKPOINT_JSON", path)
    digest = pipeline_authorization_digest(original_cfg)
    module.begin_pipeline_progress(
        path=path, run_id="owned", policy_revision=digest, plan_revision=digest,
        upper_utc="2030-04-09T17:00:00Z", archive_date="2030-04-09",
        timezone_name="UTC", budget_ms=100,
        plan_digest=pipeline._pipeline_plan_digest("2030-04-09T00:00:00Z", None, None, [], False, ""),
        **frozen_fields("2030-04-09T00:00:00Z"),
    )
    original = path.read_bytes()
    registry.write_text(
        "connectors: {}\nauthorization_sources:\n  synthetic:\n    granted: false\n",
        encoding="utf-8",
    )
    assert pipeline.run_pipeline(original_cfg, since="2030-04-09T00:00:00Z",
                                 resume=True, coverage_run_id="owned") == 3
    assert path.read_bytes() == original


def test_missing_policy_source_refuses_resume_without_mutation(progress, tmp_path, monkeypatch):
    import pipeline
    from lib.local_paths import pipeline_authorization_digest

    module, path = progress
    registry = tmp_path / "connectors.yaml"
    digest = pipeline_authorization_digest({})
    module.begin_pipeline_progress(
        path=path, run_id="owned", policy_revision=digest, plan_revision=digest,
        upper_utc="2030-04-09T17:00:00Z", archive_date="2030-04-09",
        timezone_name="UTC", budget_ms=100,
        plan_digest=pipeline._pipeline_plan_digest("2030-04-09T00:00:00Z", None, None, [], False, ""),
        **frozen_fields("2030-04-09T00:00:00Z"),
    )
    original = path.read_bytes()
    registry.unlink()
    monkeypatch.setattr(pipeline, "_CHECKPOINT_JSON", path)
    assert pipeline.run_pipeline({}, since="2030-04-09T00:00:00Z",
                                 resume=True, coverage_run_id="owned") == 3
    assert path.read_bytes() == original


def test_quarantine_requires_current_snapshot_owner(progress):
    import pipeline
    from lib.connector_coverage import CoverageStore
    from lib.local_paths import pipeline_snapshot_meta_path

    module, path = progress
    claim = begin(module, path)
    output = path.parent / "pipeline_output.jsonl"
    store = CoverageStore()
    assert store.publish_current_run_id("owned", 1)
    pipeline._mark_pipeline_snapshot_pending(output, {}, "owned", 1)
    assert pipeline._quarantine_owned_snapshot(output, {**claim, "run_id": "foreign"}) is False
    assert output.exists()
    assert pipeline._quarantine_owned_snapshot(output, claim) is True
    assert not output.exists()
    pipeline._mark_pipeline_snapshot_pending(output, {}, "owned", 1)
    pipeline_snapshot_meta_path(output).unlink()
    assert pipeline._quarantine_owned_snapshot(output, claim) is False


def test_held_snapshot_error_preserves_successor_snapshot(progress, tmp_path, monkeypatch):
    import pipeline
    from lib.connector_coverage import CoverageStore
    from lib.local_paths import pipeline_authorization_digest

    module, path = progress
    registry = tmp_path / "connectors.yaml"
    cfg = {"connectors": {"google_calendar": {"enabled": True, "surface": "personal",
           "fetch": {"handler": "connectors.google_calendar"}}}}
    registry.write_text(
        "connectors:\n  google_calendar:\n    enabled: true\n    surface: personal\n"
        "    fetch:\n      handler: connectors.google_calendar\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(pipeline, "_CONNECTORS_YAML", registry)
    monkeypatch.setattr(pipeline, "_CHECKPOINT_JSON", path)
    output = path.parent / "pipeline_output.jsonl"
    real_snapshot = pipeline._write_pipeline_snapshot
    real_quarantine = pipeline._quarantine_pipeline_snapshot
    real_gate = pipeline._gate_pipeline_effect
    successor_done = threading.Event()
    successor_errors = []
    successor_bytes = []
    gate_calls = 0

    def successor():
        try:
            module.resume_pipeline_progress(
                path=path, elapsed_ms=0, continuity_reliable=True,
                authority=lambda record: record.get("run_id") == "owned",
            )
            store = CoverageStore()
            assert store.publish_current_run_id("owned", 2, expected_claim=("owned", 1))
            real_snapshot(output, ["successor"], "complete", authorization_config=cfg,
                          authorization_digest=pipeline_authorization_digest(cfg),
                          run_id="owned", attempt=2, destination_intervals=[{
                              "connector": "google_calendar", "run_id": "owned",
                              "installation": str(output.parent.resolve()),
                              "window_start": "2030-04-09T00:00:00Z",
                              "window_end": "2030-04-10T00:00:00Z",
                              "scope_revision": "synthetic",
                          }])
            successor_bytes.append(output.read_bytes())
        except BaseException as exc:
            successor_errors.append(exc)
        finally:
            successor_done.set()

    thread = threading.Thread(target=successor, daemon=True)

    def fail_old(*_args, **_kwargs):
        thread.start()
        assert successor_done.wait(5)
        raise OSError("synthetic held snapshot failure")

    def quarantine_after_successor(target, *args):
        real_quarantine(target, *args)

    def release_before_error(claim, start, deadline, effect):
        nonlocal gate_calls
        gate_calls += 1
        if gate_calls == 3:
            return effect()
        return real_gate(claim, start, deadline, effect)

    monkeypatch.setattr(pipeline, "_write_pipeline_snapshot", fail_old)
    monkeypatch.setattr(pipeline, "_quarantine_pipeline_snapshot", quarantine_after_successor)
    monkeypatch.setattr(pipeline, "_gate_pipeline_effect", release_before_error)
    assert pipeline.run_pipeline(cfg, since="2030-04-09T00:00:00Z",
                                 coverage_run_id="owned", output_path=output) == 3
    assert successor_done.wait(5)
    thread.join(timeout=5)
    assert not successor_errors
    assert successor_bytes and successor_bytes[0]
    assert output.read_bytes() == successor_bytes[0]
    assert json.loads(output.with_name(output.name + ".meta.json").read_text())["attempt"] == 2


def test_blocked_stdout_releases_checkpoint_fence_for_second_process(progress, tmp_path, monkeypatch):
    import builtins
    import pipeline

    module, path = progress
    registry = tmp_path / "connectors.yaml"
    cfg = {"connectors": {"test_email": {"enabled": True, "surface": "personal",
           "fetch": {"handler": "connectors.google_email"}}}}
    registry.write_text(
        "connectors:\n  test_email:\n    enabled: true\n    surface: personal\n"
        "    fetch:\n      handler: connectors.google_email\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(pipeline, "_CONNECTORS_YAML", registry)
    monkeypatch.setattr(pipeline, "_CHECKPOINT_JSON", path)
    monkeypatch.setattr(pipeline, "_load_handler", lambda _path: object())
    monkeypatch.setattr(pipeline, "load_auth_context", lambda _conn: {})
    monkeypatch.setattr(pipeline, "_fetch_one",
                        lambda name, *_args, **_kwargs: (name, ["synthetic-output"], 0.0, None))
    started = threading.Event()
    release = threading.Event()
    result = []

    def stdout(*args, **kwargs):
        if args == ("synthetic-output",) and "file" not in kwargs:
            started.set()
            assert release.wait(5)
            return None
        return builtins.print(*args, **kwargs)

    monkeypatch.setattr(pipeline, "print", stdout, raising=False)
    worker = threading.Thread(
        target=lambda: result.append(pipeline.run_pipeline(
            cfg, since="2030-04-09T00:00:00Z", coverage_run_id="owned",
        )),
        daemon=True,
    )
    worker.start()
    try:
        assert started.wait(5)
        code = """
import sys
from pathlib import Path
sys.path.insert(0, sys.argv[1])
import checkpoint
checkpoint.resume_pipeline_progress(path=Path(sys.argv[2]), elapsed_ms=0, continuity_reliable=True,
    authority=lambda record: record.get('run_id') == 'owned')
"""
        second = subprocess.run(
            [sys.executable, "-B", "-c", code, str(Path(module.__file__).parent), str(path)],
            capture_output=True, timeout=3, check=False,
        )
        assert second.returncode == 0, second.stderr.decode()
    finally:
        release.set()
        worker.join(timeout=5)
    assert not worker.is_alive()
    assert result


@pytest.mark.parametrize("change", ["since", "sources", "filter", "identical"])
def test_resume_binds_frozen_request_filters(progress, tmp_path, monkeypatch, change):
    import pipeline
    import yaml
    from lib.connector_coverage import ConnectorRun

    module, path = progress
    cfg = {"connectors": {
        name: {"enabled": True, "surface": "personal",
               "fetch": {"handler": "connectors.google_email"}}
        for name in ("test_email", "other_email")
    }}
    registry = tmp_path / "connectors.yaml"
    registry.write_text(yaml.safe_dump(cfg), encoding="utf-8")
    monkeypatch.setattr(pipeline, "_CHECKPOINT_JSON", path)
    monkeypatch.setattr(pipeline, "_load_handler", lambda _path: object())
    monkeypatch.setattr(pipeline, "load_auth_context", lambda _conn: {})
    def fetch(name, *_args, **kwargs):
        kwargs["coverage"].add(ConnectorRun(name, 0, 0, [], None, [], 0.0))
        return name, [], 0.0, None
    monkeypatch.setattr(pipeline, "_fetch_one", fetch)
    request = {"since": "2030-04-09T00:00:00Z",
               "source_filter": ["test_email", "other_email"], "exclude_sources": []}
    assert pipeline.run_pipeline(cfg, coverage_run_id="owned", **request) == 0
    before = path.read_bytes()
    if change == "since":
        request["since"] = "2030-04-08T00:00:00Z"
    elif change == "sources":
        request["source_filter"] = ["test_email"]
    elif change == "filter":
        request["exclude_sources"] = ["missing"]
    elif change == "identical":
        request["source_filter"] = list(reversed(request["source_filter"]))
    result = pipeline.run_pipeline(cfg, coverage_run_id="owned", resume=True, **request)
    if change == "identical":
        assert result == 0
        assert module.read_pipeline_progress(path=path)["attempt"] == 2
    else:
        assert result == 3
        assert path.read_bytes() == before




@pytest.mark.parametrize("gap", [False, True])
def test_resume_uses_checkpoint_window_after_clock_and_coverage_change(progress, tmp_path,
                                                                      monkeypatch, gap):
    import pipeline
    import yaml
    from datetime import datetime, timezone
    from lib.connector_coverage import CoverageStore

    module, path = progress
    cfg = {"connectors": {"test_email": {"enabled": True, "surface": "personal",
           "fetch": {"handler": "connectors.google_email"}}}}
    registry = tmp_path / "connectors.yaml"
    registry.write_text(yaml.safe_dump(cfg), encoding="utf-8")
    monkeypatch.setattr(pipeline, "_CHECKPOINT_JSON", path)
    monkeypatch.setattr(pipeline, "load_auth_context", lambda _conn: {})

    class Clock(datetime):
        current = datetime(2030, 4, 10, 12, tzinfo=timezone.utc)

        @classmethod
        def now(cls, tz=None):
            return cls.current if tz is not None else cls.current.replace(tzinfo=None)

    monkeypatch.setattr(pipeline, "datetime", Clock)
    store = CoverageStore()

    def coverage_gap(start, end):
        store.path.write_text(json.dumps({"connectors": {"test_email": {
            "last_run": {"status": "degraded", "coverage_gap": f"explicit gap {start} to {end}"},
            "history": [],
        }}}), encoding="utf-8")

    if gap:
        coverage_gap("2030-04-07T00:00:00Z", "2030-04-08T00:00:00Z")
    windows = []

    class Handler:
        def fetch(self, **kwargs):
            windows.append((kwargs["since"], kwargs["until"]))
            return []

    monkeypatch.setattr(pipeline, "_load_handler", lambda _path: Handler())
    since = "2030-04-09T00:00:00Z"
    assert pipeline.run_pipeline(cfg, since=since, coverage_run_id="owned") == 0
    expected = (since, "2030-04-10T12:00:00Z")
    assert windows == [expected]
    assert module.read_pipeline_progress(path=path)["upper_utc"] == "2030-04-10T12:00:00Z"
    Clock.current = datetime(2030, 4, 12, 12, tzinfo=timezone.utc)
    if gap:
        coverage_gap("2030-04-08T00:00:00Z", "2030-04-09T00:00:00Z")
    assert pipeline.run_pipeline(cfg, since=since, coverage_run_id="owned", resume=True) == 0
    assert windows == [expected, expected]


def test_resume_keeps_calendar_scope_window_pinned(progress, tmp_path, monkeypatch):
    import pipeline
    import yaml
    from datetime import datetime, timezone
    from lib.connector_coverage import NativeScopeDecision

    module, path = progress
    cfg = {"connectors": {"google_calendar": {"enabled": True, "surface": "personal",
           "fetch": {"handler": "connectors.google_calendar", "account": "synthetic@example.invalid",
                     "calendar_ids": ["synthetic-calendar"], "window_days": 2,
                     "window_start": "2030-04-09T00:00:00Z",
                     "purpose": "synthetic", "consent_revision": "synthetic"}}}}
    registry = tmp_path / "connectors.yaml"
    registry.write_text(yaml.safe_dump(cfg), encoding="utf-8")
    monkeypatch.setattr(pipeline, "_CHECKPOINT_JSON", path)
    monkeypatch.setattr(pipeline, "load_auth_context", lambda _conn: {})

    class Clock(datetime):
        current = datetime(2030, 4, 10, 12, tzinfo=timezone.utc)

        @classmethod
        def now(cls, tz=None):
            return cls.current if tz is not None else cls.current.replace(tzinfo=None)

    monkeypatch.setattr(pipeline, "datetime", Clock)
    windows = []

    class Handler:
        def prepare_confirmed_session(self, *_args):
            return object()

        def fetch_confirmed(self, **kwargs):
            request = kwargs["request"]
            windows.append((request.window_start, request.window_end))
            return []

    def verifier(request, owner):
        return NativeScopeDecision(True, request.account_ref, request.request_id, request.revision)

    from lib import connector_coverage
    monkeypatch.setattr(connector_coverage, "_native_scope_verifier", verifier)
    monkeypatch.setattr(pipeline, "_load_handler", lambda _path: Handler())
    since = "2030-04-09T00:00:00Z"
    args = {"since": since, "coverage_run_id": "owned", "confirm_scope": True,
            "owner_os_account": "synthetic-owner"}
    assert pipeline.run_pipeline(cfg, **args) == 0
    Clock.current = datetime(2030, 4, 12, 12, tzinfo=timezone.utc)
    assert pipeline.run_pipeline(cfg, resume=True, **args) == 0
    assert windows == [("2030-04-09T00:00:00+00:00", "2030-04-12T12:00:00+00:00")] * 2


def test_unverified_checkpoint_windows_refuse_without_mutation(progress, tmp_path, monkeypatch):
    import pipeline
    import yaml
    from lib.local_paths import pipeline_authorization_digest

    module, path = progress
    cfg = {"connectors": {"test_email": {"enabled": True, "surface": "personal",
           "fetch": {"handler": "connectors.google_email"}}}}
    registry = tmp_path / "connectors.yaml"
    registry.write_text(yaml.safe_dump(cfg), encoding="utf-8")
    monkeypatch.setattr(pipeline, "_CHECKPOINT_JSON", path)
    monkeypatch.setattr(pipeline, "_load_handler", lambda _path: pytest.fail("provider reached"))
    since = "2030-04-09T00:00:00Z"
    digest = pipeline_authorization_digest(cfg)
    module.begin_pipeline_progress(
        path=path, run_id="owned", policy_revision=digest, plan_revision=digest,
        upper_utc="2030-04-10T00:00:00Z", archive_date="2030-04-10", timezone_name="UTC",
        plan_digest=pipeline._pipeline_plan_digest(since, None, None, [{"name": "test_email"}], False, ""),
    )
    original = path.read_bytes()
    assert pipeline.run_pipeline(cfg, since=since, resume=True, coverage_run_id="owned") == 3
    assert path.read_bytes() == original

    window = {"lower_utc": since, "upper_utc": "2030-04-10T00:00:00Z", "coverage_gap": ""}
    record = {"lower_utc": since, "upper_utc": window["upper_utc"],
              "fetch_windows": {"test_email": window}}
    connectors = [{"name": "test_email"}]
    assert pipeline._valid_checkpoint_windows(record, since, connectors)
    assert not pipeline._valid_checkpoint_windows({**record, "fetch_windows": {}}, since, connectors)
    assert not pipeline._valid_checkpoint_windows({**record, "fetch_windows": {"test_email": []}},
                                                  since, connectors)
    assert not pipeline._valid_checkpoint_windows(
        {**record, "fetch_windows": {"test_email": {**window, "lower_utc": "2030-04-11T00:00:00Z"}}},
        since, connectors,
    )
    assert not pipeline._valid_checkpoint_windows(
        {**record, "fetch_windows": {"test_email": {**window, "scope_window_end": "wrong"}}},
        since, connectors,
    )
    assert not pipeline._valid_checkpoint_windows(
        {**record, "fetch_windows": {"test_email": {**window, "lower_utc": "wrong"}}}, since, connectors,
    )
    assert not pipeline._valid_checkpoint_windows({**record, "lower_utc": None}, since, connectors)


def test_invalid_frozen_window_refuses_admission(progress, tmp_path, monkeypatch):
    import pipeline
    import yaml

    _, path = progress
    cfg = {"connectors": {"test_email": {"enabled": True, "surface": "personal",
           "fetch": {"handler": "connectors.google_email"}}}}
    registry = tmp_path / "connectors.yaml"
    registry.write_text(yaml.safe_dump(cfg), encoding="utf-8")
    monkeypatch.setattr(pipeline, "_CHECKPOINT_JSON", path)
    assert pipeline.run_pipeline(cfg, since="invalid", coverage_run_id="owned") == 3
    assert not path.exists()


@pytest.mark.parametrize("loss", ["successor", "deadline"])
def test_blocked_stdout_stops_old_process_after_ownership_or_deadline(progress, tmp_path, loss):
    module, path = progress
    registry = tmp_path / "connectors.yaml"
    registry.write_text(
        "connectors:\n  test_email:\n    enabled: true\n    surface: personal\n"
        "    fetch:\n      handler: connectors.google_email\n",
        encoding="utf-8",
    )
    ready = tmp_path / "stdout-ready"
    old_code = """
import builtins, json, sys, time
from pathlib import Path
sys.path.insert(0, sys.argv[1])
import pipeline
from lib.connector_coverage import ConnectorRun
from tests._fixtures import register_test_connectors
register_test_connectors(test_email="connectors.google_email")
path, registry, ready = map(Path, sys.argv[2:5])
pipeline._CHECKPOINT_JSON = path
pipeline._CONNECTORS_YAML = registry
pipeline._load_handler = lambda _name: object()
pipeline.load_auth_context = lambda _conn: {}
rows = [json.dumps({'i': i, 'pad': 'x' * 131072}) for i in range(1, 21)]
def fetch(name, *_args, **kwargs):
    kwargs['coverage'].add(ConnectorRun(name, len(rows), 0, [], None, [], 0.0))
    return name, rows, 0.0, None
pipeline._fetch_one = fetch
def stdout(*args, **kwargs):
    if args and not kwargs.get('file') and args[0].startswith('{'):
        if json.loads(args[0])['i'] == 1:
            ready.write_text(str(deadline), encoding='utf-8')
    return builtins.print(*args, **kwargs)
pipeline.print = stdout
cfg = {'connectors': {'test_email': {'enabled': True, 'surface': 'personal',
       'fetch': {'handler': 'connectors.google_email'}}}}
deadline = time.monotonic() + (8 if sys.argv[5] == 'deadline' else 15)
raise SystemExit(pipeline.run_pipeline(cfg, since='2030-04-09T00:00:00Z',
    coverage_run_id='owned', deadline=deadline))
"""
    new_code = """
import sys
from pathlib import Path
sys.path.insert(0, sys.argv[1])
import checkpoint
checkpoint.resume_pipeline_progress(path=Path(sys.argv[2]), elapsed_ms=0, continuity_reliable=True,
    authority=lambda record: record.get('run_id') == 'owned')
"""
    old = subprocess.Popen(
        [sys.executable, "-B", "-c", old_code, str(Path(module.__file__).parent), str(path),
         str(registry), str(ready), loss],
        stdout=subprocess.PIPE, stderr=subprocess.PIPE,
    )
    try:
        for _ in range(1000):
            if ready.exists() or old.poll() is not None:
                break
            threading.Event().wait(.01)
        assert ready.exists(), old.communicate(timeout=5)[1].decode()
        assert old.poll() is None
        threading.Event().wait(.2)
        if loss == "successor":
            successor = subprocess.run(
                [sys.executable, "-B", "-c", new_code, str(Path(module.__file__).parent), str(path)],
                capture_output=True, check=False, timeout=5,
            )
            assert successor.returncode == 0, successor.stderr.decode()
            assert module.read_pipeline_progress(path=path)["attempt"] == 2
        else:
            deadline = float(ready.read_text(encoding="utf-8"))
            threading.Event().wait(max(0, deadline - time.monotonic()) + .1)
        output, errors = old.communicate(timeout=15)
        assert old.returncode == 3, errors.decode()
        records = [json.loads(line)["i"] for line in output.splitlines()]
        assert records == [1]
    finally:
        if old.poll() is None:
            old.kill()


@pytest.mark.parametrize(("partial", "loss"), [
    (False, "gate"), (True, "none"), (True, "gate"), (True, "authorization"),
])
def test_stdout_rechecks_each_partial_or_successful_record(progress, tmp_path, monkeypatch, capsys,
                                                           partial, loss):
    import builtins
    import pipeline
    import yaml
    from lib.connector_coverage import ConnectorRun

    module, path = progress
    cfg = {"connectors": {"test_email": {"enabled": True, "surface": "personal",
           "fetch": {"handler": "connectors.google_email"}}}}
    registry = tmp_path / "connectors.yaml"
    registry.write_text(yaml.safe_dump(cfg), encoding="utf-8")
    monkeypatch.setattr(pipeline, "_CHECKPOINT_JSON", path)
    monkeypatch.setattr(pipeline, "_load_handler", lambda _path: object())
    monkeypatch.setattr(pipeline, "load_auth_context", lambda _conn: {})

    def fetch(name, *_args, **kwargs):
        kwargs["coverage"].add(ConnectorRun(name, 2, 0, [], "synthetic" if partial else None, [], 0.0))
        return name, ["synthetic-first", "synthetic-second"], 0.0, "synthetic" if partial else None

    monkeypatch.setattr(pipeline, "_fetch_one", fetch)
    revoked = False
    monkeypatch.setattr(pipeline, "_authorization_still_valid", lambda *_args: not revoked)

    def stdout(*args, **kwargs):
        nonlocal revoked
        if args == ("synthetic-first",) and "file" not in kwargs:
            if loss == "gate":
                module.resume_pipeline_progress(path=path, elapsed_ms=0, authority=verify_owner)
            elif loss == "authorization":
                revoked = True
        return builtins.print(*args, **kwargs)

    monkeypatch.setattr(pipeline, "print", stdout, raising=False)
    assert pipeline.run_pipeline(cfg, since="2030-04-09T00:00:00Z", coverage_run_id="owned") == (
        3 if partial or loss != "none" else 0
    )
    output = capsys.readouterr().out
    assert "synthetic-first" in output
    assert ("synthetic-second" in output) == (loss == "none")
