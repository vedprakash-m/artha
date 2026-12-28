"""WP-02: the pipeline turns validator rejections into degraded coverage (WP02.AC1-AC4)."""
from __future__ import annotations

import io
import json
import sys
import copy
import builtins
import hashlib
import platform
import os
import subprocess
import shutil
import time
from tests._fixtures import wait_for
import types
import functools
import signal
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Iterator
from unittest.mock import MagicMock

import pytest
SCRIPTS = Path(__file__).resolve().parents[2] / "scripts"
pytestmark = pytest.mark.usefixtures("isolated_connector_registry")

import pipeline  # noqa: E402
from lib import connector_coverage as cc  # noqa: E402
from tests.catchup_core.calendar_publication import publish_snapshot


@pytest.fixture(autouse=True)
def _isolated_connector_policy(tmp_path, monkeypatch):
    from lib import local_paths
    from tests._fixtures import register_test_connectors

    register_test_connectors(monkeypatch, rss="connectors.rss_feed", mac_calendar="connectors.google_calendar")

    monkeypatch.setenv("ARTHA_LOCAL_DIR", str(tmp_path / "local"))
    installation = tmp_path / "installation"
    registry = installation / "config" / "connectors.yaml"
    registry.parent.mkdir(parents=True)
    registry.write_text("{}\n", encoding="utf-8")
    monkeypatch.setattr(pipeline, "_CONNECTORS_YAML", registry)
    monkeypatch.setattr(local_paths, "CONNECTORS_REGISTRY", registry)
    monkeypatch.setattr(
        local_paths,
        "__file__",
        str(installation / "scripts" / "lib" / "local_paths.py"),
    )


def _install_connector_policy(cfg):
    pipeline._CONNECTORS_YAML.write_text(
        json.dumps(cfg, separators=(",", ":")),
        encoding="utf-8",
    )


def _freeze_connector_policy(cfg):
    from lib.local_paths import pipeline_authorization_digest

    _install_connector_policy(cfg)
    return pipeline_authorization_digest(cfg)


@pytest.mark.parametrize("configured,expected", [(None, 55_000), (55, 55_000), (600, 600_000), (3600, 3_600_000)])
def test_collection_budget_setting_records_effective_budget(tmp_path, monkeypatch, configured, expected):
    import checkpoint

    monkeypatch.setenv("ARTHA_LOCAL_DIR", str(tmp_path))
    cfg = {"connectors": {"gmail": {
        "enabled": True, "fetch": {"handler": "connectors.google_email"},
    }}}
    if configured is not None:
        cfg["pipeline"] = {"collection_budget_seconds": configured}
    _install_connector_policy(cfg)
    assert pipeline.load_connectors_config() == cfg
    monkeypatch.setattr(pipeline, "_load_handler", lambda _path: types.SimpleNamespace(fetch=lambda **_kwargs: []))
    monkeypatch.setattr(pipeline, "load_auth_context", lambda _conn: {})
    deadlines = []
    real_completed = pipeline._completed_before

    def completed(futures, deadline):
        deadlines.append(deadline)
        return real_completed(futures, deadline)

    monkeypatch.setattr(pipeline, "_completed_before", completed)
    before = time.monotonic()
    assert pipeline.run_pipeline(cfg, since="2030-01-01T00:00:00Z", coverage_run_id="budget") == 0
    record = checkpoint.read_pipeline_progress(path=pipeline._progress_path())
    assert record["budget_ms"] == expected
    assert len(deadlines) == 1
    assert before + expected / 1000 - 3 <= deadlines[0] <= time.monotonic() + expected / 1000 - 3


@pytest.mark.parametrize("invalid", [0, 54, 3601, "600", True, 600.0, None])
def test_invalid_collection_budget_is_refused(tmp_path, monkeypatch, capsys, invalid):
    monkeypatch.setenv("ARTHA_LOCAL_DIR", str(tmp_path))
    cfg = {"connectors": {"gmail": {
        "enabled": True, "fetch": {"handler": "connectors.google_email"},
    }}, "pipeline": {"collection_budget_seconds": invalid}}
    _install_connector_policy(cfg)
    with pytest.raises(ValueError, match="invalid collection_budget_seconds"):
        pipeline.load_connectors_config()
    assert pipeline.run_pipeline(cfg, since="2030-01-01T00:00:00Z", coverage_run_id="invalid") == 3
    assert "invalid collection_budget_seconds" in capsys.readouterr().err
    assert not pipeline._progress_path().exists()


def test_resumed_collection_keeps_original_recorded_budget(tmp_path, monkeypatch):
    import checkpoint

    monkeypatch.setenv("ARTHA_LOCAL_DIR", str(tmp_path))
    cfg = {"connectors": {"gmail": {
        "enabled": True, "fetch": {"handler": "connectors.google_email"},
    }}, "pipeline": {"collection_budget_seconds": 600}}
    _install_connector_policy(cfg)
    monkeypatch.setattr(pipeline, "_load_handler", lambda _path: types.SimpleNamespace(fetch=lambda **_kwargs: []))
    monkeypatch.setattr(pipeline, "load_auth_context", lambda _conn: {})
    assert pipeline.run_pipeline(cfg, since="2030-01-01T00:00:00Z", coverage_run_id="retained") == 0
    path = pipeline._progress_path()
    assert checkpoint.read_pipeline_progress(path=path)["budget_ms"] == 600_000

    changed = {**cfg, "pipeline": {"collection_budget_seconds": 55}}
    _install_connector_policy(changed)
    assert pipeline.run_pipeline(changed, since="2030-01-01T00:00:00Z",
                                 coverage_run_id="retained", resume=True) == 0
    record = checkpoint.read_pipeline_progress(path=path)
    assert record["budget_ms"] == 600_000
    assert record["attempt"] == 2


def _snapshot_intervals(output, connector, run_id="run"):
    return [{
        "connector": connector, "run_id": run_id, "installation": str(output.parent.resolve()),
        "window_start": "2030-01-01T00:00:00Z", "window_end": "2030-01-02T00:00:00Z",
        "scope_revision": "scope",
    }]


class _Handler:
    """Minimal connector handler: yields the configured records, or raises."""

    def __init__(self, records: list[dict[str, Any]], raises: Exception | None = None,
                 scopes: list[tuple] | None = None):
        self._records = records
        self._raises = raises
        self._scopes = scopes or []

    def fetch(self, **_kw: Any) -> Iterator[dict[str, Any]]:
        for scope, status, kw in self._scopes:
            cc.report_scope(scope, status, **kw)
        for rec in self._records:
            yield rec
        if self._raises:
            raise self._raises

    def prepare_confirmed_session(self, _auth, _account, _calendar):
        return object()

    def fetch_confirmed(self, **_kw: Any) -> Iterator[dict[str, Any]]:
        yield from self.fetch()


def _cal(i: int, **over: Any) -> dict[str, Any]:
    rec = {"id": f"evt{i}", "calendar_id": "calendar-owner", "calendar": "Calendar A",
           "summary": "Synthetic event", "source": "google_calendar", "status": "confirmed",
           "start": "2026-10-14T15:30:00Z", "end": "2026-10-14T16:30:00Z", "all_day": False}
    rec.update(over)
    return rec


def _run(handler, name="google_calendar"):
    coll = cc.CoverageCollector()
    out = pipeline._fetch_one(name, handler, {}, {}, {"max_attempts": 1}, since="2026-10-10T00:00:00Z",
                              coverage=coll)
    return out, coll


def _selected_calendar_cfg(**fetch_overrides):
    fetch = {
        "handler": "connectors.google_calendar",
        "account": "synthetic-owner@example.invalid",
        "calendar_ids": ["calendar-owner"],
        "window_days": 1,
        "purpose": "owner calendar review",
        "consent_revision": "single-request",
    }
    fetch.update(fetch_overrides)
    cfg = {
        "connectors": {
            "google_calendar": {
                "enabled": True,
                "provider": "google",
                "fetch": fetch,
                "retry": {"max_attempts": 0},
            }
        }
    }
    _install_connector_policy(cfg)
    return cfg


def _phase_cli_process(tmp_path, mode):
    local = tmp_path / "local"
    checkout = tmp_path / "checkout"
    shutil.copytree(SCRIPTS, checkout / "scripts", ignore=shutil.ignore_patterns("__pycache__", "*.pyc"))
    (checkout / "config").mkdir()
    (checkout / "state").mkdir()
    (checkout / "tmp").mkdir()
    registry = checkout / "config" / "connectors.yaml"
    config = {"connectors": {
        "gmail": {"enabled": True, "fetch": {"handler": "connectors.google_email"},
                  "retry": {"max_attempts": 0}},
        "onenote": {"enabled": True, "fetch": {"handler": "connectors.onenote"},
                    "retry": {"max_attempts": 0}},
        "google_calendar": {"enabled": True, "fetch": {"handler": "connectors.google_calendar",
                            "account": "synthetic@example.invalid", "calendar_ids": ["synthetic-calendar"],
                            "purpose": "synthetic", "consent_revision": "synthetic"}},
    }}
    if mode.startswith(("mixed-live", "default-success", "wall-")):
        config["connectors"].pop("onenote")
        config["connectors"].update({
            "outlook_email_personal": {"enabled": True, "fetch": {"handler": "connectors.msgraph_email"}},
            "homeassistant": {"enabled": True, "fetch": {"handler": "connectors.homeassistant"}},
            "rss_feed": {"enabled": True, "fetch": {"handler": "connectors.rss_feed"}},
        })
    registry.write_text(json.dumps(config), encoding="utf-8")
    (checkout / "config" / "artha_config.yaml").write_text("{}\n", encoding="utf-8")
    (checkout / "config" / "guardrails.yaml").write_text("input: []\ntool: []\noutput: []\n",
                                                        encoding="utf-8")
    code = """
import os, sys
from pathlib import Path
import pipeline
from lib import local_paths, state_writer
checkout = Path.cwd()
assert Path(pipeline.__file__).resolve() == checkout / 'scripts' / 'pipeline.py'
real = Path(os.environ['REAL_CHECKOUT']).resolve()
real_writes = []
def audit(event, args):
    if event != 'open' or not isinstance(args[0], (str, bytes, os.PathLike)):
        return
    path = Path(os.fsdecode(args[0])).absolute()
    mode, flags = args[1:]
    writing = (isinstance(mode, str) and any(flag in mode for flag in 'wax+')
               or isinstance(flags, int) and flags & (os.O_WRONLY | os.O_RDWR | os.O_CREAT | os.O_TRUNC | os.O_APPEND))
    if writing and path.is_relative_to(real):
        real_writes.append(str(path))
sys.addaudithook(audit)
pipeline._CONNECTORS_YAML = local_paths.CONNECTORS_REGISTRY = Path(sys.argv[1])
class Handler:
    def fetch(self, **kwargs):
        if kwargs['source_tag'] == 'onenote':
            raise RuntimeError('synthetic unavailable')
        if sys.argv[2].startswith(('mixed-live', 'default-success', 'wall-')):
            tag = kwargs['source_tag']
            if sys.argv[2].startswith('wall-'):
                import time
                delays = {'gmail': 15, 'outlook_email_personal': 30, 'homeassistant': 5, 'rss_feed': 5}
                if sys.argv[2] == 'wall-interrupt':
                    delays = {'gmail': 1, 'outlook_email_personal': 30, 'homeassistant': 30, 'rss_feed': 30}
                time.sleep(delays[tag])
                if tag == 'rss_feed' and sys.argv[2] == 'wall-exit':
                    raise SystemExit(0)
            if tag == 'rss_feed':
                if sys.argv[2].startswith('mixed-live'):
                    from lib.connector_coverage import report_scope
                    report_scope('rss:hn_ai', 'failed', reason='HTTP 502')
            source = {'outlook_email_personal':'outlook', 'rss_feed':'rss', 'homeassistant':'homeassistant'}.get(tag, tag)
            yield {'id':tag, 'source':source, 'subject':'Synthetic', 'body':'Synthetic',
                   'date_iso':'2030-01-01T00:00:00Z'}
            return
        yield {'id':'synthetic', 'source':'gmail', 'subject':'Synthetic',
               'body':'Synthetic', 'date_iso':'2030-01-01T00:00:00Z'}
pipeline._load_handler = lambda _: Handler()
pipeline.load_auth_context = lambda _: {}
def actions(*args, **kwargs):
    (checkout / 'actions-called').write_text('called', encoding='utf-8')
    return 'REFUSED_SYNTHETIC'
pipeline._prepare_actions_from_snapshot = actions
if sys.argv[2] == 'fail':
    original = state_writer.write_atomic
    def write(path, data, *args, **kwargs):
        if Path(path).name.startswith('intake.jsonl.') and Path(path).suffix == '.pending' and data:
            raise OSError('synthetic snapshot staging failure: SYNTH-USER-CANARY/' + str(path))
        return original(path, data, *args, **kwargs)
    state_writer.write_atomic = write
if sys.argv[2] in {'bind-fail', 'bind-false', 'apply-fail'}:
    from lib.connector_coverage import CoverageStore
    method = 'apply_verified_interval' if sys.argv[2] == 'apply-fail' else 'bind_run_snapshot'
    def fault(*args, **kwargs):
        if sys.argv[2] == 'bind-false':
            return False
        raise OSError('synthetic ' + method + ' failure')
    setattr(CoverageStore, method, fault)
if sys.argv[2] == 'invalidated':
    original = pipeline._write_pipeline_snapshot
    def invalidate(path, lines, status, **kwargs):
        return original(path, lines, 'invalidated', **kwargs)
    pipeline._write_pipeline_snapshot = invalidate
if sys.argv[2] in {'held-oserror', 'held-runtime'}:
    def held_failure(*args, **kwargs):
        if sys.argv[2] == 'held-runtime':
            raise RuntimeError('synthetic held publication failure')
        raise OSError('synthetic held publication failure')
    pipeline._write_pipeline_snapshot = held_failure
if sys.argv[2] == 'wall-interrupt':
    import signal
    if os.name == 'nt':
        def interrupt(*_args):
            raise KeyboardInterrupt
        signal.signal(signal.SIGBREAK, interrupt)
    else:
        signal.signal(signal.SIGINT, signal.default_int_handler)
    pipeline._COLLECTION_BUDGET_MS = 6_000
    original_drain = pipeline._DaemonWorkers.drain
    def drain(self, futures, deadline):
        try:
            (checkout / 'tmp' / 'drain-entered').write_text('entered', encoding='utf-8')
            return original_drain(self, futures, deadline)
        except KeyboardInterrupt:
            (checkout / 'tmp' / 'interrupt-cancelled').write_text(str(self.cancelled.is_set()), encoding='utf-8')
            raise
    pipeline._DaemonWorkers.drain = drain
args = ['--source','gmail','--since','2030-01-01T00:00:00Z']
if sys.argv[2] == 'mixed':
    args.extend(['--source','onenote'])
if sys.argv[2].startswith('held'):
    args = ['--source','google_calendar','--since','2030-01-01T00:00:00Z']
if sys.argv[2].startswith(('mixed-live', 'default-success', 'wall-')):
    args = ['--since','2030-01-01T00:00:00Z']
if sys.argv[2] not in {'stdout','mixed'}:
    args.extend(['--output','tmp/intake.jsonl'])
if sys.argv[2] == 'path-invalid':
    args[-1] = '../SYNTH-USER-CANARY/intake.jsonl'
if sys.argv[2] not in {'stdout', 'mixed', 'path-invalid'}:
    original_pipeline = pipeline.run_pipeline
    def managed(*args, **kwargs):
        kwargs['managed'] = True
        return original_pipeline(*args, **kwargs)
    pipeline.run_pipeline = managed
result = pipeline.main(args)
assert not real_writes, real_writes
raise SystemExit(result)
"""
    command = [sys.executable, "-B", "-c", code, str(registry), mode]
    env = {**os.environ, "ARTHA_LOCAL_DIR": str(local),
           "PYTHONPATH": str(checkout / "scripts"),
           "REAL_CHECKOUT": str(Path(pipeline.__file__).resolve().parents[1])}
    mixed = mode in {"mixed-live", "wall-exit", "wall-success", "wall-interrupt"}
    if mode == "wall-interrupt":
        process = subprocess.Popen(command, cwd=checkout, env=env, stdout=subprocess.PIPE,
                                   stderr=subprocess.STDOUT, text=True,
                                   creationflags=subprocess.CREATE_NEW_PROCESS_GROUP if os.name == "nt" else 0)
        try:
            marker = checkout / "tmp" / "drain-entered"
            wait_for(lambda: marker.exists() or process.poll() is not None, timeout=15)
            assert marker.exists(), process.communicate(timeout=3)[0] if process.poll() is not None else "drain not entered"
            if os.name == "nt":
                os.kill(process.pid, signal.CTRL_BREAK_EVENT)
            else:
                process.send_signal(signal.SIGINT)
            stdout, stderr = process.communicate(timeout=8)
            result = subprocess.CompletedProcess(command, process.returncode, stdout, stderr)
        finally:
            if process.poll() is None:
                process.kill()
                process.communicate(timeout=3)
    else:
        result = subprocess.run(command, cwd=checkout, env=env, stdout=subprocess.PIPE,
                                stderr=subprocess.STDOUT if mixed else subprocess.PIPE,
                                text=True, check=False, timeout=75)
    if mode not in {"path-invalid", "wall-exit", "wall-interrupt", "stdout", "mixed"}:
        assert (checkout / "tmp" / "action_layer_status.txt").is_file(), result.stderr
    return result, local, checkout


def test_real_cli_supersedes_budget_hold_then_finalizes(tmp_path):
    checkout = tmp_path / "checkout"
    local = tmp_path / "local"
    shutil.copytree(SCRIPTS, checkout / "scripts", ignore=shutil.ignore_patterns("__pycache__", "*.pyc"))
    (checkout / "config").mkdir()
    (checkout / "state").mkdir()
    (checkout / "tmp").mkdir()
    registry = checkout / "config" / "connectors.yaml"
    registry.write_text(json.dumps({"connectors": {"gmail": {"enabled": True,
        "fetch": {"handler": "connectors.google_email"}, "retry": {"max_attempts": 0}}}}), encoding="utf-8")
    (checkout / "config" / "artha_config.yaml").write_text("{}\n", encoding="utf-8")
    (checkout / "config" / "guardrails.yaml").write_text("input: []\ntool: []\noutput: []\n", encoding="utf-8")
    code = """
import sys
from pathlib import Path
import pipeline
from lib import local_paths
pipeline._CONNECTORS_YAML = local_paths.CONNECTORS_REGISTRY = Path(sys.argv[1])
pipeline.load_auth_context = lambda _: {}
if sys.argv[2] == 'hold':
    pipeline._COLLECTION_BUDGET_MS = 2000
    pipeline._COLLECTION_DRAIN_SECONDS = 0
    pipeline._WORKER_RETURN_MARGIN_SECONDS = 0
    pipeline._COLLECTION_DRAIN_LIMIT_SECONDS = 0
class Handler:
    def fetch(self, **kwargs):
        if sys.argv[2] == 'hold':
            import time
            time.sleep(5)
        yield {'id':'synthetic', 'source':'gmail', 'subject':'Synthetic',
               'body':'Synthetic', 'date_iso':'2030-01-01T00:00:00Z'}
pipeline._load_handler = lambda _: Handler()
original_pipeline = pipeline.run_pipeline
def managed(*args, **kwargs):
    kwargs['managed'] = True
    return original_pipeline(*args, **kwargs)
pipeline.run_pipeline = managed
raise SystemExit(pipeline.main(['--source','gmail','--since','2030-01-01T00:00:00Z',
                                '--output','tmp/intake.jsonl']))
"""
    env = {**os.environ, "ARTHA_LOCAL_DIR": str(local), "PYTHONPATH": str(checkout / "scripts")}
    def run(mode):
        return subprocess.run([sys.executable, "-B", "-c", code, str(registry), mode],
                              cwd=checkout, env=env, capture_output=True, text=True, timeout=15)
    first = run("hold")
    assert first.returncode == 3, first.stderr
    checkpoint = local / "pipeline-checkpoint.json"
    held = json.loads(checkpoint.read_text(encoding="utf-8"))
    assert held["phase"] == "collecting" and held["hold_reason"] == "budget_exhausted"
    assert type(held["process_pid"]) is int and held["process_pid"] > 0
    assert isinstance(held["process_created_at"], str) and held["process_created_at"]
    from checkpoint import process_is_alive
    wait_for(lambda: not process_is_alive(held["process_pid"], held["process_created_at"]), timeout=5)
    assert not process_is_alive(held["process_pid"], held["process_created_at"])
    claim = local / "connector_coverage.json"
    marker = local / "coverage-current-run.json"
    assert json.loads(marker.read_text(encoding="utf-8"))["run_id"] == held["run_id"]
    second = run("success")
    assert second.returncode == 0, second.stderr
    assert f"[pipeline] superseded budget-held run {held['run_id']}" in second.stderr
    current = json.loads(checkpoint.read_text(encoding="utf-8"))
    assert current["run_id"] != held["run_id"] and current["phase"] == "evidence_ready"
    assert current.get("hold_reason") is None
    assert (current["process_pid"], current["process_created_at"]) != (held["process_pid"], held["process_created_at"])
    history = local / "pipeline-history" / f"{held['run_id']}-{held['attempt']}.json"
    assert json.loads(history.read_text(encoding="utf-8"))["cancellation"]["reason"] == "superseded: budget_exhausted hold"
    assert json.loads(marker.read_text(encoding="utf-8"))["run_id"] == current["run_id"]
    assert json.loads(claim.read_text(encoding="utf-8"))["current_run"]["run_id"] == current["run_id"]
    assert (local / "tmp" / "intake.jsonl").exists()


@pytest.mark.parametrize("mode", ["wall-success", "wall-exit"])
def test_real_wall_clock_workers_finish_before_main_exit(tmp_path, mode):
    started = time.monotonic()
    result, local, checkout = _phase_cli_process(tmp_path, mode)
    elapsed = time.monotonic() - started
    assert elapsed >= 30, (elapsed, result.stdout)
    assert result.returncode == (0 if mode == "wall-success" else 3), result.stdout
    assert "worker_exit" not in result.stdout if mode == "wall-success" else "worker_exit: rss_feed" in result.stdout
    checkpoint = json.loads((local / "pipeline-checkpoint.json").read_text(encoding="utf-8"))
    assert checkpoint["phase"] == "evidence_ready"
    assert checkpoint["collection_outcome"] == "degraded"
    assert checkpoint["evidence_ref"] is not None
    output = local / "tmp" / "intake.jsonl"
    records = [json.loads(line) for line in output.read_text(encoding="utf-8").splitlines() if line.startswith("{")]
    assert {record["id"] for record in records} >= {"gmail", "outlook_email_personal", "homeassistant"}
    if mode == "wall-success":
        assert "rss_feed" in {record["id"] for record in records}
    else:
        assert "rss_feed" not in {record["id"] for record in records}
    assert (checkout / "tmp" / "action_layer_status.txt").is_file()


def test_owner_signal_during_drain_propagates(tmp_path):
    started = time.monotonic()
    result, local, checkout = _phase_cli_process(tmp_path, "wall-interrupt")
    assert time.monotonic() - started < 12
    assert result.returncode != 0, result.stdout
    assert "KeyboardInterrupt" in result.stdout
    assert "worker_exit" not in result.stdout
    assert (checkout / "tmp" / "interrupt-cancelled").read_text(encoding="utf-8") == "True"
    checkpoint = json.loads((local / "pipeline-checkpoint.json").read_text(encoding="utf-8"))
    assert checkpoint["phase"] == "collecting"
    assert checkpoint["evidence_ref"] is None
    assert (local / "tmp" / "intake.jsonl").read_bytes() == b""


def test_default_cli_success_pins_and_writes_snapshot(tmp_path):
    result, local, checkout = _phase_cli_process(tmp_path, "default-success")
    assert result.returncode == 0, result.stderr
    records = [json.loads(line) for line in result.stdout.splitlines() if line.startswith("{")]
    assert {record["id"] for record in records} >= {"gmail", "outlook_email_personal", "homeassistant", "rss_feed"}
    output = local / "tmp" / "intake.jsonl"
    assert output.stat().st_size > 0
    checkpoint = json.loads((local / "pipeline-checkpoint.json").read_text(encoding="utf-8"))
    assert checkpoint["phase"] == "evidence_ready"
    assert checkpoint["collection_outcome"] == "degraded"
    assert checkpoint["evidence_ref"] is not None
    assert checkpoint["committed"]["FETCH"]["signal_count"] == 4
    descriptor = json.loads(output.with_name(output.name + ".meta.json").read_text(encoding="utf-8"))
    assert descriptor["status"] == "degraded"
    assert descriptor["sha256"] == checkpoint["evidence_ref"]["sha256"]
    assert descriptor["connector_status"]["google_calendar"] == "held"
    reader = subprocess.run(
        [sys.executable, "-B", "-m", "lib.local_paths", "--read-eligible", "--input", str(output)],
        cwd=checkout, env={**os.environ, "ARTHA_LOCAL_DIR": str(local),
                           "PYTHONPATH": str(checkout / "scripts")},
        capture_output=True, text=True, check=False,
    )
    assert reader.returncode == 0, reader.stderr
    assert "disposition=degraded" in reader.stderr
    assert "held=google_calendar" in reader.stderr
    assert len([line for line in reader.stdout.splitlines() if line.startswith("{")]) == 4


@pytest.mark.parametrize("fault", ["producer", "binding"])
def test_degraded_pin_requires_bound_producer_and_coverage(tmp_path, monkeypatch, fault):
    import checkpoint

    _result, local, checkout = _phase_cli_process(tmp_path, "default-success")
    path = local / "pipeline-checkpoint.json"
    record = checkpoint.read_pipeline_progress(path=path)
    reference = record["evidence_ref"]
    producer = record["evidence_producer"]
    reset = {**record, "phase": "collecting", "collection_outcome": None,
             "evidence_ref": None, "evidence_producer": None}
    checkpoint._publish_pipeline_record(path, reset)
    if fault == "binding":
        store = cc.CoverageStore()
        def unbind(data):
            for entry in data["connectors"].values():
                entry.get("last_run", {}).pop("descriptor_sha256", None)
        store.merge(unbind)
    with pytest.raises(checkpoint.PipelineCheckpointUnavailable):
        checkpoint.transition_pipeline_progress(
            path=path, expected_run_id=record["run_id"], expected_attempt=record["attempt"],
            expected_generation=record["generation"], phase="evidence_ready",
            collection_outcome="degraded", evidence_ref=reference,
            evidence_producer=None if fault == "producer" else producer,
            authorization_config=json.loads((checkout / "config" / "connectors.yaml").read_text()),
        )


def test_degraded_disposition_survives_publishing(tmp_path, monkeypatch):
    import checkpoint

    _result, local, _checkout = _phase_cli_process(tmp_path, "default-success")
    path = local / "pipeline-checkpoint.json"
    record = checkpoint.read_pipeline_progress(path=path)
    intent = {"schema_version": 1, "operation": "native-edit", "targets": [{
        "target": str(tmp_path / "state" / "goals.md"), "expected_identity": [0] * 6,
        "expected_revision": "0" * 64, "proposed_sha256": "1" * 64, "proposed_size": 1,
    }]}
    publishing = checkpoint.begin_pipeline_publication(
        path=path, expected_run_id=record["run_id"], expected_attempt=record["attempt"],
        expected_generation=record["generation"], intent=intent, run_authority="synthetic-authority",
    )
    assert publishing["phase"] == "publishing"
    assert publishing["collection_outcome"] == "degraded"
    assert publishing["evidence_ref"] == record["evidence_ref"]


def test_invalid_degraded_pin_refuses_before_handoff_marker(tmp_path, monkeypatch):
    import checkpoint
    import handoff

    _result, local, _checkout = _phase_cli_process(tmp_path, "default-success")
    path = local / "pipeline-checkpoint.json"
    record = checkpoint.read_pipeline_progress(path=path)
    checkpoint._publish_pipeline_record(path, {**record, "evidence_producer": None})
    monkeypatch.setattr(handoff, "begin_pending_publication",
                        lambda *_args, **_kwargs: pytest.fail("marker written before validation"))
    assert pipeline._main([
        "--begin-publication", "--run-id", record["run_id"], "--attempt", str(record["attempt"]),
        "--run-authority", "synthetic-authority", "--confirm-native-edit",
        "--publication-target", "state/goals.md", "--publication-proposal", "tmp/proposal.md",
    ]) == 2


@pytest.mark.parametrize("mode", ["mixed-live", "mixed-live-separate"])
def test_mixed_sources_never_leave_empty_snapshot_at_exit_zero(tmp_path, mode):
    result, local, _checkout = _phase_cli_process(tmp_path, mode)
    records = [json.loads(line) for line in result.stdout.splitlines() if line.startswith("{")]
    assert {record["id"] for record in records} >= {"gmail", "outlook_email_personal", "homeassistant", "rss_feed"}
    output = local / "tmp" / "intake.jsonl"
    checkpoint = json.loads((local / "pipeline-checkpoint.json").read_text(encoding="utf-8"))
    if result.returncode == 0:
        assert checkpoint["phase"] == "evidence_ready"
        assert checkpoint["collection_outcome"] is not None
        assert checkpoint["evidence_ref"] is not None
        assert output.stat().st_size > 0
    else:
        assert result.returncode == 3
        assert "rss_feed" in (result.stderr or result.stdout)


def test_checkpoint_wrapper_refuses_collecting_at_budget(tmp_path, monkeypatch):
    import checkpoint

    root = tmp_path / "local"
    monkeypatch.setenv("ARTHA_LOCAL_DIR", str(root))
    path = root / "pipeline-checkpoint.json"
    checkpoint.begin_pipeline_progress(
        path=path, run_id="owned", policy_revision="policy", plan_revision="plan",
        upper_utc="2030-01-02T00:00:00Z", archive_date="2030-01-02",
        timezone_name="UTC", budget_ms=10,
    )
    evidence = root / "evidence.jsonl"
    evidence.write_bytes(b"synthetic\n")
    reference = {"path": str(evidence), "size": evidence.stat().st_size,
                 "sha256": hashlib.sha256(evidence.read_bytes()).hexdigest()}
    assert pipeline._write_checkpoint(
        "owned", "FETCH", {}, attempt=1, generation=1, active_ms_delta=10,
        evidence_ref=reference,
    ) is False
    record = checkpoint.read_pipeline_progress(path=path)
    assert record["phase"] == "collecting"
    assert record["hold_reason"] == "budget_exhausted"


def test_checkpoint_hold_never_attaches_collection_outcome(tmp_path, monkeypatch):
    import checkpoint

    root = tmp_path / "local"
    monkeypatch.setenv("ARTHA_LOCAL_DIR", str(root))
    path = root / "pipeline-checkpoint.json"
    checkpoint.begin_pipeline_progress(
        path=path, run_id="owned", policy_revision="policy", plan_revision="plan",
        upper_utc="2030-01-02T00:00:00Z", archive_date="2030-01-02",
        timezone_name="UTC", budget_ms=10,
    )
    held = checkpoint.transition_pipeline_progress(
        path=path, expected_run_id="owned", expected_attempt=1, expected_generation=1,
        phase="evidence_ready", active_ms_delta=10, collection_outcome="degraded",
    )
    assert held["phase"] == "collecting"
    assert held["hold_reason"] == "budget_exhausted"
    assert held["collection_outcome"] is None
    assert checkpoint.read_pipeline_progress(path=path) == held


@pytest.mark.parametrize("output", [False, True])
@pytest.mark.parametrize("hard", [False, True])
def test_real_cutoff_drains_and_finalizes_or_holds(tmp_path, monkeypatch, capsys, output, hard):
    import checkpoint
    import threading

    monkeypatch.setenv("ARTHA_LOCAL_DIR", str(tmp_path))
    cfg = {"connectors": {
        "gmail": {"enabled": True, "fetch": {"handler": "connectors.google_email"}},
        "outlook_email_personal": {"enabled": True, "fetch": {"handler": "connectors.msgraph_email"}},
    }}
    _install_connector_policy(cfg)
    monkeypatch.setattr(pipeline, "load_auth_context", lambda _conn: {})
    monkeypatch.setattr(pipeline, "_COLLECTION_BUDGET_MS", 8_000)
    advance = _live_cov_fixed_clock(monkeypatch)
    started = pipeline.time.monotonic()
    cancelled = threading.Event()
    drains = []
    real_drain = pipeline._DaemonWorkers.drain

    def drain(self, futures, deadline):
        drains.append((len(futures), deadline))
        return real_drain(self, futures, deadline)

    monkeypatch.setattr(pipeline._DaemonWorkers, "drain", drain)

    class Handler:
        def fetch(self, **kwargs):
            yield _live_cov_record("verified")

    monkeypatch.setattr(pipeline, "_load_handler", lambda _path: Handler())
    real_fetch = pipeline._fetch_one

    def fetch(*args, **kwargs):
        if args[0] == "outlook_email_personal":
            if kwargs["cancel_event"].wait(30):
                cancelled.set()
            return args[0], [], 0.0, None
        return real_fetch(*args, **kwargs)

    monkeypatch.setattr(pipeline, "_fetch_one", fetch)
    real_completed = pipeline._completed_before

    def completed(futures, deadline):
        for future in real_completed(futures, deadline):
            yield future
            if futures[future] == "gmail":
                now = pipeline.time.monotonic()
                target = started + (8.0 if hard else 5.0)
                advance(max(0, target - now))
                return

    monkeypatch.setattr(pipeline, "_completed_before", completed)
    destination = tmp_path / "intake.jsonl" if output else None
    assert pipeline.run_pipeline(cfg, since="2030-01-01T00:00:00Z",
                                 coverage_run_id="cutoff", output_path=destination) == 3
    assert drains and drains[0][0] == 1
    assert cancelled.wait(30)
    assert "verified" in capsys.readouterr().out
    record = checkpoint.read_pipeline_progress(path=pipeline._progress_path())
    if hard:
        assert record["phase"] == "collecting"
        assert record["hold_reason"] == "budget_exhausted"
        assert record["collection_outcome"] is None
        assert record["evidence_ref"] is None
    else:
        assert record["phase"] == "evidence_ready"
        assert record["collection_outcome"] == "degraded"
        coverage = cc.CoverageStore().load()["connectors"]
        assert coverage["gmail"]["last_run"]["records"] == 1
        assert coverage["outlook_email_personal"]["last_run"]["scopes"][0]["status"] == "truncated"
        if output:
            assert [json.loads(line)["id"] for line in destination.read_text().splitlines()] == ["verified"]
            descriptor = json.loads(destination.with_name(destination.name + ".meta.json").read_text())
            assert descriptor["connector_status"]["outlook_email_personal"] == "truncated"
            reader = subprocess.run(
                [sys.executable, "-B", "-c",
                 "import sys; from pathlib import Path; from lib import local_paths; "
                 "local_paths.CONNECTORS_REGISTRY=Path(sys.argv[1]); "
                 "raise SystemExit(local_paths._main(['--read-eligible','--input',sys.argv[2]]))",
                 str(pipeline._CONNECTORS_YAML), str(destination)],
                env={**os.environ, "PYTHONPATH": str(SCRIPTS)}, capture_output=True, text=True, check=False,
            )
            assert reader.returncode == 0, reader.stderr
            assert "disposition=degraded" in reader.stderr
            assert "truncated=outlook_email_personal" in reader.stderr


@pytest.mark.parametrize("output", [False, True])
def test_stalled_worker_is_abandoned_before_publication(tmp_path, monkeypatch, capsys, output):
    import checkpoint
    import threading

    monkeypatch.setenv("ARTHA_LOCAL_DIR", str(tmp_path))
    cfg = {"connectors": {
        "gmail": {"enabled": True, "fetch": {"handler": "connectors.google_email"}},
        "outlook_email_personal": {"enabled": True, "fetch": {"handler": "connectors.msgraph_email"}},
    }}
    _install_connector_policy(cfg)
    monkeypatch.setattr(pipeline, "load_auth_context", lambda _conn: {})
    monkeypatch.setattr(pipeline, "_COLLECTION_BUDGET_MS", 8_000)
    advance = _live_cov_fixed_clock(monkeypatch)
    started = pipeline.time.monotonic()
    release = threading.Event()
    finished = threading.Event()
    drain_deadlines = []
    publications = []
    real_drain = pipeline._DaemonWorkers.drain
    real_record = pipeline._record_coverage

    def drain(self, futures, deadline):
        drain_deadlines.append(deadline)
        real_drain(self, futures, deadline)
        advance(.5)

    def record(*args, **kwargs):
        publications.append(pipeline.time.monotonic())
        return real_record(*args, **kwargs)

    monkeypatch.setattr(pipeline._DaemonWorkers, "drain", drain)
    monkeypatch.setattr(pipeline, "_record_coverage", record)

    class Handler:
        def fetch(self, **_kwargs):
            yield _live_cov_record("verified")

    monkeypatch.setattr(pipeline, "_load_handler", lambda _path: Handler())
    real_fetch = pipeline._fetch_one

    def fetch(*args, **kwargs):
        name = args[0]
        if name == "outlook_email_personal":
            coverage = kwargs["coverage"]
            coverage.begin_attempt(name, 0)
            release.wait(3)
            coverage.accept(name, json.dumps(_live_cov_record("late")), 0)
            coverage.add(cc.ConnectorRun(name, 1, 0, [], None, [], 0.0))
            finished.set()
            return name, [json.dumps(_live_cov_record("late"))], 0.0, None
        return real_fetch(*args, **kwargs)

    monkeypatch.setattr(pipeline, "_fetch_one", fetch)
    real_completed = pipeline._completed_before

    def completed(futures, deadline):
        for future in real_completed(futures, deadline):
            yield future
            if futures[future] == "gmail":
                advance(max(0, started + 5.0 - pipeline.time.monotonic()))
                return

    monkeypatch.setattr(pipeline, "_completed_before", completed)
    destination = tmp_path / "intake.jsonl" if output else None
    try:
        assert pipeline.run_pipeline(cfg, since="2030-01-01T00:00:00Z",
                                     coverage_run_id="stalled", output_path=destination) == 3
        assert drain_deadlines == [pytest.approx(started + 6.0, abs=1e-6)]
        assert publications and publications[0] <= started + 6.0
        assert "verified" in capsys.readouterr().out
        store = cc.CoverageStore()
        coverage = store.load()["connectors"]
        assert coverage["gmail"]["last_run"]["records"] == 1
        assert coverage["outlook_email_personal"]["last_run"]["scopes"][0]["status"] == "truncated"
        assert coverage["outlook_email_personal"]["last_run"]["records"] == 0
        record = checkpoint.read_pipeline_progress(path=pipeline._progress_path())
        assert (record["phase"], record["collection_outcome"]) == ("evidence_ready", "degraded")
        if output:
            assert [json.loads(line)["id"] for line in destination.read_text().splitlines()] == ["verified"]
        release.set()
        assert finished.wait(2)
        assert store.load()["connectors"] == coverage
        if output:
            assert [json.loads(line)["id"] for line in destination.read_text().splitlines()] == ["verified"]
    finally:
        release.set()


def test_worker_drain_has_one_global_second(monkeypatch):
    monkeypatch.setattr(time, "monotonic", lambda: 511.3)
    advance = _live_cov_fixed_clock(monkeypatch)
    timeouts = []

    class Stalled:
        def done(self):
            return False

        def result(self, timeout):
            timeouts.append(timeout)
            advance(timeout)
            raise TimeoutError

    workers = pipeline._DaemonWorkers(0)
    workers.drain([Stalled(), Stalled(), Stalled()], pipeline.time.monotonic() + 3)
    assert timeouts == pytest.approx([.5, .5], abs=1e-6)
    assert sum(timeouts) <= 1.0


def test_worker_pool_drains_on_early_exit_only_once(monkeypatch):
    from concurrent.futures import Future
    workers = pipeline._DaemonWorkers(0)
    future = Future()
    future.set_running_or_notify_cancel()
    workers.futures.append(future)
    drained = []
    monkeypatch.setattr(workers, "drain", lambda futures, deadline: drained.append((futures, deadline)))
    workers.__exit__(None, None, None)
    assert len(drained) == 1 and drained[0][0] == [future]
    assert workers.stopped.is_set() and workers.cancelled.is_set()
    workers.__exit__(None, None, None)
    assert len(drained) == 1


@pytest.mark.parametrize("failure", [SystemExit(0), KeyboardInterrupt(), GeneratorExit()])
def test_worker_exit_during_drain_is_named_result(failure):
    workers = pipeline._DaemonWorkers(1)
    def fail():
        time.sleep(.05)
        raise failure
    try:
        future = workers.submit(fail, source_name="rss_feed")
        workers.drain([future], pipeline.time.monotonic() + 1)
        name, lines, elapsed, error = future.result(timeout=2)
        assert (name, lines) == ("rss_feed", [])
        assert elapsed >= 0
        assert error == f"worker_exit: rss_feed ({type(failure).__name__})"
    finally:
        workers.__exit__(None, None, None)


def test_main_keyboard_interrupt_is_not_swallowed(monkeypatch):
    from concurrent.futures import Future
    workers = pipeline._DaemonWorkers(0)
    future = Future()
    future.set_running_or_notify_cancel()
    def interrupt(timeout):
        raise KeyboardInterrupt
    monkeypatch.setattr(future, "result", interrupt)
    with pytest.raises(KeyboardInterrupt):
        workers.drain([future], pipeline.time.monotonic() + 1)


def test_standalone_cli_resolves_relative_output_and_pins_evidence(tmp_path):
    result, local, checkout = _phase_cli_process(tmp_path, "success")
    assert result.returncode == 0, result.stderr
    assert json.loads(result.stdout)["id"] == "synthetic"
    assert "<local-output>" in result.stderr
    assert "intake.jsonl" not in result.stderr
    assert str(local) not in result.stderr
    assert all("SYNTH-USER-CANARY" not in line for line in result.stderr.splitlines()
               if "[pipeline] --output:" in line)
    assert (checkout / "actions-called").is_file()
    output = local / "tmp" / "intake.jsonl"
    assert json.loads(output.read_text(encoding="utf-8"))["id"] == "synthetic"
    checkpoint = json.loads((local / "pipeline-checkpoint.json").read_text(encoding="utf-8"))
    assert checkpoint["phase"] == "evidence_ready"
    assert checkpoint["evidence_ref"]["path"] == str(output.resolve())


def test_standalone_cli_snapshot_failure_is_nonzero_and_unresolved(tmp_path):
    result, local, checkout = _phase_cli_process(tmp_path, "fail")
    assert result.returncode == 3, result.stderr
    assert json.loads(result.stdout)["id"] == "synthetic"
    assert "snapshot publication failed" in result.stderr
    assert "synthetic snapshot staging failure" not in result.stderr
    assert "SYNTH-USER-CANARY" not in result.stderr
    assert "<local-output>" in result.stderr
    assert "intake.jsonl" not in result.stderr
    assert str(local) not in result.stderr
    assert not (checkout / "actions-called").exists()
    output = local / "tmp" / "intake.jsonl"
    assert output.read_text(encoding="utf-8") == ""
    checkpoint = json.loads((local / "pipeline-checkpoint.json").read_text(encoding="utf-8"))
    assert checkpoint["phase"] == "collecting"
    assert checkpoint["evidence_ref"] is None


def test_no_admitted_workers_is_named_and_nonzero(tmp_path):
    result, local, checkout = _phase_cli_process(tmp_path, "held")
    assert result.returncode == 3, result.stderr
    assert "no sources admitted" in result.stderr
    assert result.stdout == ""
    assert "<local-output>" in result.stderr
    assert not (checkout / "actions-called").exists()
    checkpoint = json.loads((local / "pipeline-checkpoint.json").read_text(encoding="utf-8"))
    assert checkpoint["collection_outcome"] == "unavailable"
    assert checkpoint["evidence_ref"] is None


@pytest.mark.parametrize("mode", ["held-oserror", "held-runtime"])
def test_no_workers_held_publication_failure_keeps_collecting(tmp_path, mode):
    result, local, checkout = _phase_cli_process(tmp_path, mode)
    assert result.returncode == 3, result.stderr
    assert "no sources admitted" in result.stderr
    assert "snapshot publication failed" in result.stderr
    assert "synthetic held publication failure" not in result.stderr
    assert not (checkout / "actions-called").exists()
    checkpoint = json.loads((local / "pipeline-checkpoint.json").read_text(encoding="utf-8"))
    assert checkpoint["phase"] == "collecting"
    assert checkpoint["collection_outcome"] is None
    assert checkpoint["evidence_ref"] is None


def test_invalid_output_path_is_redacted(tmp_path):
    result, _local, checkout = _phase_cli_process(tmp_path, "path-invalid")
    assert result.returncode == 2, result.stderr
    assert "ERROR: --output path refused" in result.stderr
    assert "SYNTH-USER-CANARY" not in result.stderr
    assert "intake.jsonl" not in result.stderr
    assert not (checkout / "tmp" / "action_layer_status.txt").exists()


def test_standalone_stdout_only_does_not_pin_durable_evidence(tmp_path):
    result, local, checkout = _phase_cli_process(tmp_path, "stdout")
    assert result.returncode == 0, result.stderr
    assert json.loads(result.stdout)["id"] == "synthetic"
    assert not (local / "tmp" / "intake.jsonl").exists()
    assert not (checkout / "actions-called").exists()
    assert not (local / "pipeline-checkpoint.json").exists()
    assert not (checkout / "tmp" / "action_layer_status.txt").exists()


@pytest.mark.parametrize("mode", ["bind-fail", "bind-false", "apply-fail"])
def test_post_descriptor_failure_never_advances_or_runs_actions(tmp_path, mode):
    result, local, checkout = _phase_cli_process(tmp_path, mode)
    assert result.returncode == 3, result.stderr
    assert json.loads(result.stdout)["id"] == "synthetic"
    output = local / "tmp" / "intake.jsonl"
    descriptor = output.with_name(output.name + ".meta.json")
    assert descriptor.is_file()
    metadata = json.loads(descriptor.read_text(encoding="utf-8"))
    assert metadata["status"] == "complete"
    assert json.loads(output.read_text(encoding="utf-8"))["id"] == "synthetic"
    assert "snapshot publication failed" in result.stderr
    assert "synthetic " not in result.stderr
    checkpoint = json.loads((local / "pipeline-checkpoint.json").read_text(encoding="utf-8"))
    assert checkpoint["phase"] == "collecting"
    assert checkpoint["evidence_ref"] is None
    assert not (checkout / "actions-called").exists()


def test_invalidated_snapshot_preserves_prior_semantics(tmp_path):
    result, local, checkout = _phase_cli_process(tmp_path, "invalidated")
    assert result.returncode == 3, result.stderr
    assert json.loads(result.stdout)["id"] == "synthetic"
    checkpoint = json.loads((local / "pipeline-checkpoint.json").read_text(encoding="utf-8"))
    assert (checkpoint["phase"], checkpoint["collection_outcome"]) == ("evidence_ready", "degraded")
    assert checkpoint["evidence_ref"] is None
    assert not (checkout / "actions-called").exists()


def test_explicit_unavailable_scope_can_close_stdout_collection(tmp_path):
    result, local, _registry = _phase_cli_process(tmp_path, "mixed")
    assert result.returncode == 3, result.stderr
    assert json.loads(result.stdout)["id"] == "synthetic"
    assert not (local / "pipeline-checkpoint.json").exists()


def _confirmed(request, owner_account):
    return cc.NativeScopeDecision(
        confirmed=True,
        owner_account=request.account_ref,
        request_id=request.request_id,
        selection_revision=request.revision,
    )


@pytest.fixture(autouse=True)
def _native_verifier_seam(monkeypatch):
    def wrap(function, keyword):
        @functools.wraps(function)
        def routed(*args, **kwargs):
            if keyword not in kwargs:
                return function(*args, **kwargs)
            verifier = kwargs.pop(keyword)
            if verifier is None:
                return function(*args, **kwargs)
            with monkeypatch.context() as patch:
                patch.setattr(cc, "_native_scope_verifier", verifier)
                if function.__name__ == "fetch_single" and kwargs.get("scope_grant") is None:
                    cfg = args[1] if len(args) > 1 else kwargs["cfg"]
                    conn = next((item for item in pipeline._normalize_connectors(cfg)
                                 if item["name"] == "google_calendar"), None)
                    if conn is not None and not any(key in kwargs for key in
                                                     ("calendar_ids", "requested_fields", "window_days")):
                        since = kwargs.get("since") or (pipeline.datetime.now(pipeline.timezone.utc)
                                                        - pipeline.timedelta(hours=48)).strftime("%Y-%m-%dT%H:%M:%SZ")
                        try:
                            pipeline.confirm_calendar_scope(conn, since=since)
                        except (PermissionError, ValueError):
                            pass
                return function(*args, **kwargs)
        return routed

    monkeypatch.setattr(pipeline, "run_pipeline", wrap(pipeline.run_pipeline, "scope_verifier"))
    monkeypatch.setattr(pipeline, "fetch_single", wrap(pipeline.fetch_single, "scope_verifier"))
    monkeypatch.setattr(pipeline, "confirm_calendar_scope", wrap(pipeline.confirm_calendar_scope, "verifier"))


def _native_console(monkeypatch, *, stdin=True, stdout=True, console=True, typed="calendar-owner"):
    handles = {0: stdin, 1: stdout}
    monkeypatch.setattr(pipeline.platform, "system", lambda: "Windows")
    monkeypatch.setattr(sys.stdin, "fileno", lambda: 0)
    monkeypatch.setattr(sys.stdout, "fileno", lambda: 1)
    monkeypatch.setattr(pipeline.os, "isatty", lambda fd: handles[fd])
    monkeypatch.setattr(pipeline, "_windows_console_mode", lambda fd: console, raising=False)
    read = MagicMock(return_value=typed)
    monkeypatch.setattr("builtins.input", read)
    return read


def _native_mac_terminal(monkeypatch, *, typed="calendar-owner"):
    terminals = {0: True, 1: True, 2: True}
    groups = {0: 42, 1: 42, 2: 42}
    monkeypatch.setattr(pipeline.platform, "system", lambda: "Darwin")
    for number, stream in enumerate((sys.stdin, sys.stdout, sys.stderr)):
        monkeypatch.setattr(stream, "fileno", lambda number=number: number)
    real_isatty = pipeline.os.isatty
    monkeypatch.setattr(pipeline.os, "isatty", lambda fd: terminals[fd] if fd in terminals else real_isatty(fd))

    def foreground(fd):
        if groups[fd] is None:
            raise OSError("not the controlling terminal")
        return groups[fd]

    monkeypatch.setattr(pipeline.os, "tcgetpgrp", foreground, raising=False)
    monkeypatch.setattr(pipeline.os, "getpgrp", lambda: 42, raising=False)
    read = MagicMock(return_value=typed)
    monkeypatch.setattr("builtins.input", read)
    return read, terminals, groups


@pytest.mark.parametrize("stream", [0, 1, 2])
@pytest.mark.parametrize("fault", ["redirected", "background", "not controlling", "closed"])
def test_mac_calendar_refuses_before_prompt_or_read(monkeypatch, capsys, stream, fault):
    read, terminals, groups = _native_mac_terminal(monkeypatch)
    if fault == "redirected":
        terminals[stream] = False
    elif fault == "closed":
        monkeypatch.setattr((sys.stdin, sys.stdout, sys.stderr)[stream], "fileno",
                            MagicMock(side_effect=ValueError("synthetic")))
    else:
        groups[stream] = 43 if fault == "background" else None
    request = cc.calendar_scope_request(
        _selected_calendar_cfg()["connectors"]["google_calendar"],
        since="2030-01-01T00:00:00Z", request_id="native-request",
    )
    with pytest.raises(PermissionError, match="terminal_required"):
        pipeline._native_calendar_verifier(request, "")
    read.assert_not_called()
    assert request.account_ref not in capsys.readouterr().err


@pytest.mark.skipif(os.name == "nt", reason="POSIX terminals only")
def test_foreground_terminal_with_a_real_terminal_and_a_pipe(tmp_path):
    script = tmp_path / "terminal.py"
    script.write_text("""
import os, pty, sys
import pipeline
child, master = pty.fork()
if child == 0:
    reader, writer = os.pipe()
    owned = pipeline._foreground_terminal((0, 1, 2))
    piped = pipeline._foreground_terminal((reader, 1, 2))
    other_master, other = pty.openpty()
    try:
        foreign = pipeline._foreground_terminal((other, 1, 2))
    except OSError:
        foreign = False
    os._exit(0 if owned and not piped and not foreign else 9)
_, status = os.waitpid(child, 0)
sys.exit(os.waitstatus_to_exitcode(status))
""", encoding="utf-8")
    result = subprocess.run([sys.executable, "-B", str(script)], capture_output=True, text=True, timeout=60,
                            env={**os.environ, "PYTHONPATH": str(SCRIPTS)}, stdin=subprocess.DEVNULL, check=False)
    assert result.returncode == 0, result.stderr


@pytest.mark.parametrize("typed,reason", [
    ("calendar-owner", None), ("Calendar-owner", "calendar_confirmation_mismatch"),
    ("", "calendar_confirmation_mismatch"), (EOFError(), "calendar_confirmation_cancelled"),
    (KeyboardInterrupt(), "calendar_confirmation_cancelled"),
])
def test_mac_calendar_prompt_requires_exact_bound_account_and_id(monkeypatch, capsys, typed, reason):
    read, _terminals, _groups = _native_mac_terminal(monkeypatch)
    if isinstance(typed, BaseException):
        read.side_effect = typed
    else:
        read.return_value = typed
    request = cc.calendar_scope_request(
        _selected_calendar_cfg()["connectors"]["google_calendar"],
        since="2030-01-01T00:00:00Z", request_id="native-request",
    )
    if reason:
        with pytest.raises(PermissionError, match=reason):
            pipeline._native_calendar_verifier(request, "caller-supplied")
    else:
        assert pipeline._native_calendar_verifier(request, "caller-supplied") == cc.NativeScopeDecision(
            True, request.account_ref, request.request_id, request.revision,
        )
    assert request.account_ref in capsys.readouterr().err
    read.assert_called_once_with("")


def test_mac_calendar_cli_persists_decision_for_later_catchup(tmp_path, monkeypatch):
    _selected_calendar_cfg(window_start="2030-01-01T00:00:00Z", window_end="2030-01-02T00:00:00Z")
    monkeypatch.setattr(pipeline, "_REPO_ROOT", tmp_path)
    monkeypatch.setattr(pipeline, "_load_handler", lambda _: _Handler([_cal(1)]))
    monkeypatch.setattr(pipeline, "load_auth_context", lambda _: {})
    read, _terminals, _groups = _native_mac_terminal(monkeypatch)
    args = ["--source", "google_calendar", "--confirm-scope", "--calendar-id", "calendar-owner"]
    assert pipeline._main(args) == 0
    receipt = cc.calendar_decision_path()
    assert json.loads(receipt.read_text(encoding="utf-8"))["calendar_id"] == "calendar-owner"
    assert pipeline.collect({"run_id": "platform-a-catchup", "fetch_end_utc": "2030-01-15T00:00:00Z"})[
        "results"]["google_calendar"]["status"] == "complete"
    assert pipeline._main(["--source", "google_calendar"]) == 0
    assert read.call_count == 1


@pytest.mark.parametrize("stdin,stdout,console", [
    (False, True, True), (True, False, True), (True, True, False),
])
def test_windows_calendar_refuses_non_console_before_read(monkeypatch, stdin, stdout, console):
    read = _native_console(monkeypatch, stdin=stdin, stdout=stdout, console=console)
    request = cc.calendar_scope_request(
        _selected_calendar_cfg()["connectors"]["google_calendar"],
        since="2030-01-01T00:00:00Z", owner_os_account="synthetic-owner@example.invalid",
        request_id="native-request",
    )
    with pytest.raises(PermissionError, match="windows_console_required"):
        pipeline._native_calendar_verifier(request, request.account_ref)
    read.assert_not_called()


def test_windows_calendar_prompt_requires_exact_bound_account_and_id(monkeypatch, capsys):
    read = _native_console(monkeypatch, typed="Calendar-owner")
    request = cc.calendar_scope_request(
        _selected_calendar_cfg()["connectors"]["google_calendar"],
        since="2030-01-01T00:00:00Z", owner_os_account="synthetic-owner@example.invalid",
        request_id="native-request",
    )
    with pytest.raises(PermissionError, match="calendar_confirmation_mismatch"):
        pipeline._native_calendar_verifier(request, request.account_ref)
    assert "synthetic-owner@example.invalid" in capsys.readouterr().err
    read.return_value = "calendar-owner"
    decision = pipeline._native_calendar_verifier(request, request.account_ref)
    assert decision == cc.NativeScopeDecision(True, request.account_ref, request.request_id, request.revision)
    assert read.call_count == 2


@pytest.mark.parametrize("system", ["Linux", "FreeBSD"])
def test_windows_calendar_verifier_rejects_wrong_owner_and_other_systems(monkeypatch, system):
    request = cc.calendar_scope_request(
        _selected_calendar_cfg()["connectors"]["google_calendar"],
        since="2030-01-01T00:00:00Z", owner_os_account="synthetic-owner@example.invalid",
        request_id="native-request",
    )
    monkeypatch.setattr(pipeline.platform, "system", lambda: system)
    with pytest.raises(PermissionError, match="unsupported_platform"):
        pipeline._native_calendar_verifier(request, request.account_ref)
    _native_console(monkeypatch)
    assert pipeline._native_calendar_verifier(request, "caller-supplied").owner_account == request.account_ref


def test_windows_calendar_verifier_refuses_missing_console_handle(monkeypatch):
    request = cc.calendar_scope_request(
        _selected_calendar_cfg()["connectors"]["google_calendar"],
        since="2030-01-01T00:00:00Z", owner_os_account="synthetic-owner@example.invalid",
        request_id="native-request",
    )
    _native_console(monkeypatch)
    monkeypatch.setattr(sys.stdin, "fileno", MagicMock(side_effect=OSError("synthetic")))
    with pytest.raises(PermissionError, match="windows_console_required"):
        pipeline._native_calendar_verifier(request, request.account_ref)


def test_windows_calendar_native_console_mode_checks_both_handles(monkeypatch):
    import ctypes
    import sys

    calls = []
    mode = MagicMock(side_effect=lambda handle, _mode: calls.append(handle.value) or handle.value == 10)
    fake = SimpleNamespace(get_osfhandle=lambda fd: fd + 10)
    monkeypatch.setitem(sys.modules, "msvcrt", fake)
    monkeypatch.setattr(ctypes, "WinDLL", lambda *_args, **_kwargs: SimpleNamespace(GetConsoleMode=mode),
                        raising=False)
    assert pipeline._windows_console_mode(0) is True
    assert pipeline._windows_console_mode(1) is False
    assert calls == [10, 11]


@pytest.mark.parametrize("typed", [EOFError(), KeyboardInterrupt(), ""])
def test_windows_calendar_prompt_refuses_interrupted_or_empty_input(monkeypatch, typed):
    read = _native_console(monkeypatch)
    if isinstance(typed, BaseException):
        read.side_effect = typed
    else:
        read.return_value = typed
    request = cc.calendar_scope_request(
        _selected_calendar_cfg()["connectors"]["google_calendar"],
        since="2030-01-01T00:00:00Z", owner_os_account="synthetic-owner@example.invalid",
        request_id="native-request",
    )
    with pytest.raises(PermissionError, match="calendar_confirmation_"):
        pipeline._native_calendar_verifier(request, request.account_ref)


def test_windows_calendar_cli_admits_only_the_bound_selection_once(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("ARTHA_LOCAL_DIR", str(tmp_path / "local"))
    monkeypatch.setattr(pipeline, "_REPO_ROOT", tmp_path)
    cfg = _selected_calendar_cfg()
    monkeypatch.setattr(pipeline, "_load_connectors_for_route", lambda _args: cfg)
    read = _native_console(monkeypatch)
    calls = []

    class Handler(_Handler):
        def prepare_confirmed_session(self, auth, account, calendar):
            calls.append((account, calendar))
            return object()

        def fetch_confirmed(self, **kwargs):
            assert kwargs["request"].account_ref == "synthetic-owner@example.invalid"
            assert kwargs["request"].calendar_id == "calendar-owner"
            calls.append("fetch")
            yield _cal(1)

    monkeypatch.setattr(pipeline, "_load_handler", lambda _: Handler([]))
    monkeypatch.setattr(pipeline, "load_auth_context", lambda _: {})
    args = ["--source", "google_calendar", "--confirm-scope", "--calendar-id", "calendar-owner",
            "--since", "2030-01-01T00:00:00Z"]
    assert pipeline._main(args) == 0
    assert calls == [("synthetic-owner@example.invalid", "calendar-owner"), "fetch"]
    assert read.call_count == 1
    assert json.loads(capsys.readouterr().out)["calendar_id"] == "calendar-owner"
    assert pipeline._main(args) == 3
    assert read.call_count == 1
    changed = list(args)
    changed[changed.index("calendar-owner")] = "other-calendar"
    assert pipeline._main(changed) == 3
    assert "unresolved Pipeline progress" in capsys.readouterr().err
    assert read.call_count == 1


@pytest.mark.parametrize("selection", ["other-calendar", "primary", "calendar-owner "])
def test_windows_calendar_cli_never_overrides_or_falls_back(monkeypatch, capsys, selection):
    cfg = _selected_calendar_cfg()
    monkeypatch.setattr(pipeline, "_load_connectors_for_route", lambda _args: cfg)
    read = _native_console(monkeypatch)
    auth = MagicMock(side_effect=AssertionError("auth reached"))
    monkeypatch.setattr(pipeline, "load_auth_context", auth)
    assert pipeline._main([
        "--source", "google_calendar", "--confirm-scope", "--calendar-id", selection,
    ]) == 3
    assert "calendar_selection_mismatch" in capsys.readouterr().err
    read.assert_not_called()
    auth.assert_not_called()


@pytest.mark.parametrize("selection", [None, "primary"])
def test_windows_calendar_cli_rejects_unbound_primary(monkeypatch, capsys, selection):
    cfg = _selected_calendar_cfg(calendar_ids=[selection] if selection else [])
    monkeypatch.setattr(pipeline, "_load_connectors_for_route", lambda _args: cfg)
    read = _native_console(monkeypatch)
    args = ["--source", "google_calendar", "--confirm-scope", "--calendar-id", selection or "primary"]
    assert pipeline._main(args) == 3
    assert "calendar_selection_" in capsys.readouterr().err
    read.assert_not_called()


@pytest.mark.parametrize("args", [
    ["--calendar-id", "calendar-owner"],
    ["--confirm-scope", "--calendar-id", "calendar-owner"],
    ["--source", "gmail", "--confirm-scope", "--calendar-id", "calendar-owner"],
    ["--source", "google_calendar", "--source", "gmail", "--confirm-scope", "--calendar-id", "calendar-owner"],
    ["--source", "google_calendar", "--confirm-scope"],
])
def test_windows_calendar_cli_rejects_invalid_argument_combinations(args, capsys):
    assert pipeline._main(args) == 2
    assert "calendar" in capsys.readouterr().err.lower()


def test_windows_calendar_rejects_changed_resume_selection():
    record = {"request_selection": {"calendar_id": "calendar-owner"}}
    with pytest.raises(ValueError, match="calendar_selection_mismatch"):
        pipeline._resume_selection({}, record, None, None, True, "", "", "other")
    assert pipeline._resume_selection({}, record, None, None, True, "", "")[-1] == "calendar-owner"
    assert pipeline._resume_selection({}, {"fetch_windows": {}}, None, None, True, "", "", "calendar-owner")[-1] == (
        "calendar-owner"
    )


def test_windows_calendar_fetch_single_refuses_caller_selection(monkeypatch):
    cfg = _selected_calendar_cfg()
    auth = MagicMock(side_effect=AssertionError("auth reached"))
    monkeypatch.setattr(pipeline, "load_auth_context", auth)
    lines, _elapsed, error = pipeline.fetch_single(
        "google_calendar", cfg, scope_verifier=_confirmed,
        owner_os_account="synthetic-os-owner", calendar_ids=["other"],
    )
    assert lines == [] and error == "calendar_selection_mismatch"
    auth.assert_not_called()


def test_windows_calendar_grant_rejects_another_run_and_expiry():
    conn = _selected_calendar_cfg()["connectors"]["google_calendar"]
    grant = pipeline.confirm_calendar_scope(
        conn, since="2030-01-01T00:00:00Z",
        owner_os_account="synthetic-os-owner", verifier=_confirmed,
    )
    with pytest.raises(PermissionError, match="not bound"):
        grant.consume(grant.request, claim=("run", 1))
    grant.bind_claim("run", 1, 60)
    with pytest.raises(PermissionError, match="not bound"):
        grant.consume(grant.request, claim=("different", 1))
    grant._expires = time.monotonic() - 1
    grant._claim_seal = cc._grant_seal("claim", grant.request.request_id, grant.request.revision,
                                       "run", 1, grant._expires)
    with pytest.raises(PermissionError, match="expired"):
        grant.consume(grant.request, claim=("run", 1))
    assert not grant.consumed


@pytest.mark.parametrize("mutation", [None, "remove", "replace"])
@pytest.mark.parametrize("with_output", [False, True])
def test_calendar_owner_decision_survives_two_processes_and_fetches_without_flag(tmp_path, mutation, with_output):
    _selected_calendar_cfg(window_start="2030-01-01T00:00:00Z", window_end="2030-01-02T00:00:00Z")
    root = tmp_path / "local"
    registry = pipeline._CONNECTORS_YAML
    code = """
import json, sys
import contextlib, io
from pathlib import Path
import pipeline
from lib import connector_coverage as cc, local_paths
pipeline._CONNECTORS_YAML = local_paths.CONNECTORS_REGISTRY = Path(sys.argv[1])
class Handler:
    def prepare_confirmed_session(self, auth, account, calendar):
        assert (account, calendar) == ('synthetic-owner@example.invalid', 'calendar-owner')
        return object()
    def fetch_confirmed(self, **kwargs):
        assert kwargs['request'].fields == ('id', 'source', 'start', 'end', 'status', 'all_day', 'calendar_id', 'date_iso')
        yield {'id':'event', 'source':'google_calendar', 'calendar_id':'calendar-owner',
               'status':'confirmed', 'start':'2030-01-01T00:00:00Z', 'end':'2030-01-01T01:00:00Z', 'all_day':False}
pipeline._load_handler = lambda _: Handler()
pipeline.load_auth_context = lambda _: {}
if sys.argv[2] == 'confirm':
    pipeline.platform.system = lambda: 'Windows'
    pipeline.os.isatty = lambda fd: True
    pipeline._windows_console_mode = lambda fd: True
    sys.stdin.fileno = lambda: 0
    sys.stdout.fileno = lambda: 1
    import builtins
    builtins.input = lambda prompt: 'calendar-owner'
    args = ['--source','google_calendar','--confirm-scope','--calendar-id','calendar-owner']
else:
    import builtins
    builtins.input = lambda prompt: (_ for _ in ()).throw(AssertionError('prompt replayed'))
    args = ['--source','google_calendar']
if sys.argv[3] != '-':
    args.extend(['--output', sys.argv[3]])
output = io.StringIO()
output.fileno = lambda: 1
errors = io.StringIO()
with contextlib.redirect_stdout(output), contextlib.redirect_stderr(errors):
    result = pipeline.main(args)
if sys.argv[2] == 'mutated':
    assert result == 3 and 'calendar_confirmation_' in errors.getvalue(), (result, errors.getvalue())
else:
    assert result == 0 and json.loads(output.getvalue())['calendar_id'] == 'calendar-owner', (result, output.getvalue())
"""
    env = dict(os.environ, ARTHA_LOCAL_DIR=str(root), PYTHONPATH=str(SCRIPTS))
    for mode in ("confirm", "mutated" if mutation else "fetch"):
        if mode != "confirm" and mutation:
            path = root / "calendar-scope-confirmation.json"
            if mutation == "remove":
                path.unlink()
            else:
                replacement = path.with_suffix(".replacement")
                replacement.write_bytes(path.read_bytes())
                os.replace(replacement, path)
        result = subprocess.run([sys.executable, "-B", "-c", code, str(registry), mode,
                                 str(root / "pipeline_output.jsonl") if with_output else "-"],
                                env=env, capture_output=True, text=True, check=False)
        assert result.returncode == 0, result.stderr
    assert (root / "calendar-scope-confirmation.json").is_file() is (mutation != "remove")


def test_calendar_cli_refuses_since_earlier_than_confirmed_range(tmp_path, monkeypatch, capsys):
    cfg = _selected_calendar_cfg(window_start="2030-01-01T00:00:00Z",
                                  window_end="2030-01-02T00:00:00Z")
    monkeypatch.setattr(pipeline, "_load_connectors_for_route", lambda _: cfg)
    monkeypatch.setattr(pipeline, "_REPO_ROOT", tmp_path)
    auth = MagicMock(side_effect=AssertionError("auth reached"))
    monkeypatch.setattr(pipeline, "load_auth_context", auth)
    assert pipeline._main(["--source", "google_calendar", "--since", "2029-12-31T00:00:00Z"]) == 3
    assert "calendar_window_override" in capsys.readouterr().err
    auth.assert_not_called()


@pytest.mark.parametrize("requested_offset", [None, 0, -1])
def test_calendar_admission_uses_one_clock_across_second_boundary(
    tmp_path, monkeypatch, capsys, requested_offset,
):
    from datetime import datetime, timedelta, timezone

    import checkpoint

    first = datetime(2030, 1, 2, 0, 0, 0, 900000, tzinfo=timezone.utc)
    lower = first.replace(microsecond=0) - timedelta(days=1)
    upper = lower + timedelta(days=2)

    class Clock(datetime):
        readings = 0

        @classmethod
        def now(cls, tz=None):
            cls.readings += 1
            return (first + timedelta(milliseconds=200 if cls.readings > 1 else 0)).astimezone(tz)

    monkeypatch.setattr(pipeline, "datetime", Clock)
    cfg = _selected_calendar_cfg()
    monkeypatch.setattr(pipeline, "_REPO_ROOT", tmp_path)
    monkeypatch.setattr(pipeline, "_load_connectors_for_route", lambda _args: cfg)
    read = _native_console(monkeypatch)
    requests = []

    class Handler(_Handler):
        def fetch_confirmed(self, **kwargs):
            requests.append(kwargs["request"])
            return super().fetch_confirmed(**kwargs)

    monkeypatch.setattr(pipeline, "_load_handler", lambda _: Handler([_cal(1)]))
    monkeypatch.setattr(pipeline, "load_auth_context", lambda _: {})
    args = ["--source", "google_calendar", "--confirm-scope", "--calendar-id", "calendar-owner",
            "--output", str(tmp_path / "local" / "pipeline_output.jsonl")]
    if requested_offset is not None:
        args += ["--since", (lower + timedelta(seconds=requested_offset)).isoformat()]
    result = pipeline._main(args)
    if requested_offset == -1:
        assert result == 3 and "calendar_window_override" in capsys.readouterr().err
        assert not requests
        read.assert_not_called()
        return
    assert result == 0, capsys.readouterr().err
    read.assert_called_once()
    request, = requests
    assert datetime.fromisoformat(request.window_start) == lower
    assert datetime.fromisoformat(request.window_end) == upper
    record = checkpoint.read_pipeline_progress(path=pipeline._progress_path())
    assert datetime.fromisoformat(record["upper_utc"]) == first.replace(microsecond=0)


def test_calendar_in_process_cli_recollects_pinned_confirmation(tmp_path, monkeypatch):
    cfg = _selected_calendar_cfg(window_start="2030-01-01T00:00:00Z",
                                 window_end="2030-01-02T00:00:00Z")
    monkeypatch.setattr(pipeline, "_REPO_ROOT", tmp_path)
    monkeypatch.setattr(pipeline, "_load_handler", lambda _: _Handler([_cal(1)]))
    monkeypatch.setattr(pipeline, "load_auth_context", lambda _: {})
    read = _native_console(monkeypatch)
    output = tmp_path / "local" / "pipeline_output.jsonl"
    first = ["--source", "google_calendar", "--confirm-scope", "--calendar-id", "calendar-owner",
             "--output", str(output)]
    assert pipeline._main(first) == 0
    assert pipeline._main(["--source", "google_calendar", "--output", str(output)]) == 0
    assert read.call_count == 1
    assert cfg["connectors"]["google_calendar"]["fetch"]["window_start"] == "2030-01-01T00:00:00Z"


@pytest.mark.parametrize("change,phase", [
    ("remove", "handler"), ("replace", "handler"), ("content", "handler"), ("replace", "auth"),
])
def test_calendar_receipt_revalidated_before_credential_and_metadata(tmp_path, monkeypatch, capsys, change, phase):
    cfg = _selected_calendar_cfg()
    monkeypatch.setattr(pipeline, "_REPO_ROOT", tmp_path)
    monkeypatch.setattr(cc, "_native_scope_verifier", _confirmed)
    auth = MagicMock(side_effect=AssertionError("credential reached"))
    monkeypatch.setattr(pipeline, "load_auth_context", auth)
    metadata = MagicMock(side_effect=AssertionError("metadata reached"))

    class Handler(_Handler):
        def prepare_confirmed_session(self, *_args):
            return metadata()

    def mutate(*_args):
        path = cc.calendar_decision_path()
        if change == "remove":
            path.unlink()
        elif change == "replace":
            replacement = path.with_suffix(".replacement")
            replacement.write_bytes(path.read_bytes())
            os.replace(replacement, path)
        else:
            path.write_bytes(path.read_bytes() + b" ")
        return Handler([])

    if phase == "handler":
        monkeypatch.setattr(pipeline, "_load_handler", mutate)
    else:
        monkeypatch.setattr(pipeline, "_load_handler", lambda _: Handler([]))
        monkeypatch.setattr(pipeline, "load_auth_context", lambda _: (mutate(), {})[1])
    assert pipeline.run_pipeline(cfg, since="2030-01-01T00:00:00Z", source_filter=["google_calendar"],
                                 confirm_scope=True, calendar_id="calendar-owner") == 3
    assert "calendar_confirmation_" in capsys.readouterr().err
    if phase == "handler":
        auth.assert_not_called()
    metadata.assert_not_called()


@pytest.mark.parametrize("change", [
    {"requested_fields": ["id"]}, {"window_days": 2}, {"account": "other@example.invalid"},
    {"calendar_ids": ["other-calendar"]},
])
def test_calendar_owner_decision_missing_and_mismatched_are_named(tmp_path, monkeypatch, change):
    cfg = _selected_calendar_cfg()
    conn = cfg["connectors"]["google_calendar"]
    monkeypatch.setattr(cc, "_native_scope_verifier", _confirmed, raising=False)
    with pytest.raises(PermissionError, match="calendar_confirmation_missing"):
        cc.load_calendar_scope(conn, since="2030-01-01T00:00:00Z", request_id="later")
    pipeline.confirm_calendar_scope(conn, since="2030-01-01T00:00:00Z")
    changed = copy.deepcopy(conn)
    changed["fetch"].update(change)
    with pytest.raises(PermissionError, match="calendar_confirmation_mismatch"):
        cc.load_calendar_scope(changed, since="2030-01-01T00:00:00Z", request_id="later")


def test_calendar_policy_refuses_caller_fields_and_window(monkeypatch):
    cfg = _selected_calendar_cfg(window_start="2030-01-01T00:00:00Z",
                                  window_end="2030-01-02T00:00:00Z")
    auth = MagicMock(side_effect=AssertionError("auth reached"))
    monkeypatch.setattr(pipeline, "load_auth_context", auth)
    for override in ({"requested_fields": ["id"]}, {"window_days": 2},
                     {"window_start": "2031-01-01T00:00:00Z"}, {"window_end": "2031-01-01T00:00:00Z"}):
        lines, _, error = pipeline.fetch_single("google_calendar", cfg, **override)
        assert lines == [] and error == "calendar_policy_override"
    with pytest.raises(ValueError, match="calendar_policy_override"):
        cc.calendar_scope_request(cfg["connectors"]["google_calendar"], since="2031-01-01T00:00:00Z",
                                  request_id="request", owner_os_account="")
    auth.assert_not_called()


def test_calendar_production_rejects_caller_verifier(monkeypatch):
    cfg = _selected_calendar_cfg()
    auth = MagicMock(side_effect=AssertionError("auth reached"))
    monkeypatch.setattr(pipeline, "load_auth_context", auth)
    lines, _, error = pipeline.fetch_single.__wrapped__("google_calendar", cfg, scope_verifier=_confirmed)
    assert lines == [] and error == "calendar_verifier_override"
    auth.assert_not_called()


def test_calendar_rechecks_all_authority_after_prompt_before_auth(tmp_path, monkeypatch, capsys):
    cfg = _selected_calendar_cfg()
    fact = tmp_path / "authority.json"
    fact.write_text('{"granted":true}', encoding="utf-8")
    cfg["authorization_sources"] = {"first": {"granted": True}, "second": str(fact)}
    _install_connector_policy(cfg)
    monkeypatch.setattr(pipeline, "_REPO_ROOT", tmp_path)
    monkeypatch.setattr(pipeline, "_load_handler", lambda _: _Handler([]))
    auth = MagicMock(side_effect=AssertionError("auth reached"))
    monkeypatch.setattr(pipeline, "load_auth_context", auth)

    def revoke(request, owner):
        fact.write_text('{"granted":false}', encoding="utf-8")
        return _confirmed(request, owner)

    monkeypatch.setattr(cc, "_native_scope_verifier", revoke, raising=False)
    assert pipeline.run_pipeline(cfg, since="2030-01-01T00:00:00Z", source_filter=["google_calendar"],
                                 confirm_scope=True, calendar_id="calendar-owner") == 3
    assert "calendar_authority_revoked" in capsys.readouterr().err
    auth.assert_not_called()


def test_calendar_rechecks_run_ownership_after_prompt_before_auth(tmp_path, monkeypatch, capsys):
    cfg = _selected_calendar_cfg()
    monkeypatch.setattr(pipeline, "_REPO_ROOT", tmp_path)
    monkeypatch.setattr(pipeline, "_load_handler", lambda _: _Handler([]))
    auth = MagicMock(side_effect=AssertionError("auth reached"))
    monkeypatch.setattr(pipeline, "load_auth_context", auth)
    observed = []

    def revoke(request, owner):
        store = cc.CoverageStore()
        claim = store.current_run_claim()
        published = store.publish_current_run_id("foreign", 1, expected_claim=claim)
        observed.extend([claim, published, store.current_run_claim()])
        return _confirmed(request, owner)

    monkeypatch.setattr(cc, "_native_scope_verifier", revoke)
    assert pipeline.run_pipeline(cfg, since="2030-01-01T00:00:00Z", source_filter=["google_calendar"],
                                 confirm_scope=True, calendar_id="calendar-owner") == 3
    assert observed[0] is not None and observed[1:3] == [True, ("foreign", 1)], observed
    assert "calendar_run_revoked" in capsys.readouterr().err
    auth.assert_not_called()


def test_calendar_planned_window_uses_stored_policy():
    conn = _selected_calendar_cfg(window_start="2030-01-01T00:00:00Z",
                                  window_end="2030-01-02T00:00:00Z")["connectors"]["google_calendar"]
    window = pipeline._planned_fetch_window(conn, {}, "2030-01-01T00:00:00Z", "2030-01-01T00:00:00Z")
    assert window["scope_window_end"] == "2030-01-02T00:00:00+00:00"
    with pytest.raises(ValueError, match="calendar_policy_override"):
        pipeline._planned_fetch_window(conn, {}, "2030-01-02T00:00:00Z", "2030-01-02T00:00:00Z")
    conn["fetch"].pop("window_end")
    assert pipeline._planned_fetch_window(conn, {}, "2030-01-01T00:00:00Z",
                                          "2030-01-01T00:00:00Z")["scope_window_end"].startswith("2030-01-02")
    conn["fetch"]["window_end"] = "2030-01-01T00:00:00Z"
    with pytest.raises(ValueError, match="calendar_policy_override"):
        pipeline._planned_fetch_window(conn, {}, "2030-01-01T00:00:00Z", "2030-01-01T00:00:00Z")


def test_calendar_window_days_lower_bound_refuses_earlier_caller():
    conn = _selected_calendar_cfg(window_days=2)["connectors"]["google_calendar"]
    with pytest.raises(ValueError, match="calendar_window_override"):
        pipeline._planned_fetch_window(conn, {}, "2029-12-29T00:00:00Z", "2030-01-01T00:00:00Z")
    window = pipeline._planned_fetch_window(conn, {}, "2030-01-01T00:00:00Z", "2030-01-01T00:00:00Z")
    assert window["lower_utc"] == "2029-12-30T00:00:00+00:00"


def test_calendar_production_rejects_verifier_and_forged_grant(monkeypatch):
    cfg = _selected_calendar_cfg()
    conn = cfg["connectors"]["google_calendar"]
    with pytest.raises(PermissionError, match="calendar_verifier_override"):
        pipeline.confirm_calendar_scope.__wrapped__(conn, since="2030-01-01T00:00:00Z", verifier=_confirmed)
    assert pipeline.run_pipeline.__wrapped__(cfg, calendar_id="wrong", source_filter=["gmail"],
                                             confirm_scope=True) == 3
    assert pipeline.run_pipeline.__wrapped__(cfg, scope_verifier=_confirmed) == 3
    grant = pipeline.confirm_calendar_scope(conn, since="2030-01-01T00:00:00Z", verifier=_confirmed)
    forged = cc.CalendarScopeGrant(grant.request, grant.decision)
    lines, _, error = pipeline.fetch_single.__wrapped__("google_calendar", cfg,
                                                        since="2030-01-01T00:00:00Z", scope_grant=forged)
    assert lines == [] and error == "calendar_confirmation_untrusted"


def test_calendar_authority_failure_is_named(monkeypatch):
    monkeypatch.setattr(pipeline, "load_connectors_config", MagicMock(side_effect=OSError("synthetic")))
    with pytest.raises(PermissionError, match="calendar_authority_revoked"):
        pipeline._calendar_pre_effect({}, "digest")


def test_calendar_stored_start_used_without_caller_since(monkeypatch):
    cfg = _selected_calendar_cfg(window_start="2030-01-01T00:00:00Z",
                                 window_end="2030-01-02T00:00:00Z")
    conn = cfg["connectors"]["google_calendar"]
    pipeline.confirm_calendar_scope(conn, since="2030-01-01T00:00:00Z", verifier=_confirmed)
    monkeypatch.setattr(pipeline, "_load_handler", lambda _: _Handler([_cal(1)]))
    monkeypatch.setattr(pipeline, "load_auth_context", MagicMock(side_effect=PermissionError("credential_revoked")))
    lines, _, error = pipeline.fetch_single("google_calendar", cfg)
    assert lines == [] and error == "credential_revoked"


def _bind_snapshot_fixture(store, meta, connectors):
    store.publish_current_run_id(meta["run_id"])
    intervals = {
        item["connector"]: item
        for item in meta.get("destination_receipts", {}).get("snapshot", {}).get("intervals", [])
    }
    for connector in connectors:
        interval = intervals.get(connector, {})
        store.record(
            cc.ConnectorRun(
                connector,
                int(meta.get("record_count") or 0),
                0,
                [],
                None,
                [cc.ScopeResult("calendar:calendar-owner" if connector == "google_calendar"
                                else f"{connector}:scope", "complete", records=1)],
                elapsed=0.0,
                window_start=interval.get("window_start"),
                window_end=interval.get("window_end"),
                scope_revision="scope",
                full_listings=({"calendar-owner": (interval.get("window_start"), interval.get("window_end"))}
                               if connector == "google_calendar" else None),
            ),
            run_id=meta["run_id"],
        )
    store.bind_run_snapshot(
        connectors,
        run_id=meta["run_id"],
        attempt=meta["attempt"],
        descriptor_sha256=meta["jsonl_sha256"],
    )


def _action_auth_fixtures(monkeypatch):
    import action_orchestrator as orch
    from pattern_engine import PatternEngine
    from actions.base import ActionProposal

    signal = SimpleNamespace(
        signal_type="event_rsvp_needed",
        domain="calendar",
        entity="calendar-owner",
        urgency=5,
        impact=5,
        source="pattern",
        detected_at="2026-10-10T00:00:00Z",
        metadata={},
    )
    proposal = ActionProposal(
        id="proposal-r8",
        action_type="reminder_create",
        domain="calendar",
        title="Synthetic proposal",
        description="",
        parameters={"text": "Synthetic reminder"},
        friction="low",
        min_trust=0,
        sensitivity="standard",
        reversible=False,
        undo_window_sec=None,
        expires_at="2030-01-01T00:00:00Z",
    )
    composer = MagicMock()
    composer.compose.return_value = proposal
    executor = MagicMock()
    executor.propose_direct.return_value = proposal.id
    executor.expire_stale.return_value = 0
    executor.list_pending.return_value = []
    extractor = MagicMock()
    extractor.extract.return_value = []
    monkeypatch.setattr(
        orch, "_import_action_modules",
        lambda: (
            lambda *_, **__: composer,
            lambda *_, **__: executor,
            lambda *_, **__: extractor,
        ),
    )
    monkeypatch.setattr(orch, "_handler_health_check", lambda *_: [])
    executor._get_handler.return_value.validate.return_value = (True, "ok")
    monkeypatch.setattr(PatternEngine, "evaluate", lambda _self: [signal])
    return executor


def test_cli_confirmed_scope_prepares_without_execution(tmp_path, monkeypatch):

    monkeypatch.setenv("ARTHA_LOCAL_DIR", str(tmp_path / "local"))
    monkeypatch.setattr(pipeline, "_REPO_ROOT", tmp_path)
    monkeypatch.setattr(pipeline, "_SCRIPTS_DIR", SCRIPTS)
    cfg = _selected_calendar_cfg()
    monkeypatch.setattr(pipeline, "_load_connectors_for_route", lambda _args: cfg)
    monkeypatch.setattr(pipeline, "_load_handler", lambda _path: _Handler([_cal(1)]))
    monkeypatch.setattr(
        pipeline, "load_auth_context",
        lambda _conn: {"account_identity": "synthetic-owner@example.invalid"},
    )
    _install_connector_policy(cfg)
    executor = _action_auth_fixtures(monkeypatch)
    args = pipeline._parse_args([
        "--source", "google_calendar",
        "--confirm-scope",
        "--calendar-id", "calendar-owner",
        "--verbose",
        "--since", "2030-01-01T00:00:00Z",
        "--output", "pipeline_output.jsonl",
    ])
    args.scope_verifier = _confirmed
    args.owner_os_account = "synthetic-os-owner"

    assert pipeline._main(args) == 0
    status = (tmp_path / "tmp" / "action_layer_status.txt").read_text(encoding="utf-8")
    assert status.startswith("PREPARED | proposals=1")
    assert executor.approve.call_count == 0


def test_run_pipeline_caps_action_budget_at_preparation_entry(
    tmp_path, monkeypatch,
):
    monkeypatch.setenv("ARTHA_LOCAL_DIR", str(tmp_path / "local"))
    monkeypatch.setattr(pipeline, "_REPO_ROOT", tmp_path)
    monkeypatch.setattr(pipeline, "_SCRIPTS_DIR", SCRIPTS)
    cfg = _selected_calendar_cfg()
    monkeypatch.setattr(
        pipeline, "_load_handler", lambda _path: _Handler([_cal(1)])
    )
    monkeypatch.setattr(
        pipeline,
        "load_auth_context",
        lambda _conn: {
            "account_identity": "synthetic-owner@example.invalid",
        },
    )
    _install_connector_policy(cfg)
    real_clock = time.monotonic()
    offset = 0.0
    monkeypatch.setattr(
        pipeline.time, "monotonic", lambda: real_clock + offset
    )
    write_checkpoint = pipeline._write_checkpoint

    def advance_after_publication(*args, **kwargs):
        result = write_checkpoint(*args, **kwargs)
        nonlocal offset
        offset = 61.0
        return result

    deadlines = []
    monkeypatch.setattr(
        pipeline, "_write_checkpoint", advance_after_publication
    )
    monkeypatch.setattr(
        pipeline,
        "_prepare_actions_from_snapshot",
        lambda *_args, **kwargs: deadlines.append(kwargs["deadline"]) or 0,
    )
    parent_deadline = real_clock + 180.0

    assert pipeline.run_pipeline(
        cfg,
        since="2030-01-01T00:00:00Z",
        output_path=tmp_path / "local" / "pipeline_output.jsonl",
        confirm_scope=True,
        scope_verifier=_confirmed,
        owner_os_account="synthetic-os-owner",
        deadline=parent_deadline,
    ) == 0
    assert len(deadlines) == 1
    assert deadlines[0] > real_clock + 60.0
    assert deadlines[0] == pytest.approx(real_clock + 121.0, abs=1e-6)


def test_policy_change_at_publication_prepares_no_actions(tmp_path, monkeypatch):
    from datetime import datetime, timezone

    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            fixed = datetime(2030, 1, 1, tzinfo=timezone.utc)
            return fixed.astimezone(tz) if tz is not None else fixed.replace(tzinfo=None)

    monkeypatch.setenv("ARTHA_LOCAL_DIR", str(tmp_path / "local"))
    monkeypatch.setattr(pipeline, "datetime", Clock)
    monkeypatch.setattr(pipeline, "_REPO_ROOT", tmp_path)
    monkeypatch.setattr(pipeline, "_SCRIPTS_DIR", SCRIPTS)
    cfg = _selected_calendar_cfg()
    monkeypatch.setattr(pipeline, "_load_connectors_for_route", lambda _args: cfg)
    monkeypatch.setattr(pipeline, "_load_handler", lambda _path: _Handler([_cal(1)]))
    monkeypatch.setattr(
        pipeline, "load_auth_context",
        lambda _conn: {"account_identity": "synthetic-owner@example.invalid"},
    )
    _install_connector_policy(cfg)
    executor = _action_auth_fixtures(monkeypatch)
    real_write = pipeline._write_pipeline_snapshot

    def revoke_during_publication(*args, **kwargs):
        cfg["connectors"]["google_calendar"]["fetch"]["purpose"] = "changed"
        _install_connector_policy(cfg)
        return real_write(*args, **kwargs)

    monkeypatch.setattr(pipeline, "_write_pipeline_snapshot", revoke_during_publication)
    args = pipeline._parse_args([
        "--source", "google_calendar",
        "--confirm-scope",
        "--calendar-id", "calendar-owner",
        "--since", "2030-01-01T00:00:00Z",
        "--output", "pipeline_output.jsonl",
    ])
    args.scope_verifier = _confirmed
    args.owner_os_account = "synthetic-os-owner"

    assert pipeline._main(args) == 3
    status = (tmp_path / "tmp" / "action_layer_status.txt").read_text(encoding="utf-8")
    assert status.startswith("REFUSED_SNAPSHOT_UNVERIFIED")
    executor.propose_direct.assert_not_called()


@pytest.mark.parametrize("mode", ["truncated", "rejected"])
def test_degraded_results_prepare_no_actions_or_progress(
    tmp_path, monkeypatch, mode,
):

    local = tmp_path / "local"
    output = local / "pipeline_output.jsonl"
    monkeypatch.setenv("ARTHA_LOCAL_DIR", str(local))
    monkeypatch.setattr(pipeline, "_REPO_ROOT", tmp_path)
    monkeypatch.setattr(pipeline, "_SCRIPTS_DIR", SCRIPTS)
    cfg = _selected_calendar_cfg()
    bad = _cal(2)
    if mode == "rejected":
        bad.pop("start")
        handler = _Handler([_cal(1), bad])
    else:
        handler = _Handler(
            [_cal(1)],
            scopes=[("calendar:calendar-owner", "truncated", {"records": 1})],
        )
    monkeypatch.setattr(pipeline, "_load_handler", lambda _path: handler)
    monkeypatch.setattr(
        pipeline, "load_auth_context",
        lambda _conn: {"account_identity": "synthetic-owner@example.invalid"},
    )
    _install_connector_policy(cfg)
    executor = _action_auth_fixtures(monkeypatch)
    applied = MagicMock()
    monkeypatch.setattr(cc.CoverageStore, "apply_verified_interval", applied)

    pipeline.run_pipeline(
        cfg, since="2030-01-01T00:00:00Z", output_path=output,
        confirm_scope=True, scope_verifier=_confirmed,
        owner_os_account="synthetic-os-owner",
    )
    meta = json.loads(output.with_name(output.name + ".meta.json").read_text(encoding="utf-8"))
    assert meta["connector_status"]["google_calendar"] == ("truncated" if mode == "truncated" else "degraded")
    assert meta["status"] == "degraded"
    if mode == "truncated":
        reader = subprocess.run(
            [sys.executable, "-B", "-c",
             "import sys; from pathlib import Path; from lib import local_paths; "
             "local_paths.CONNECTORS_REGISTRY=Path(sys.argv[1]); "
             "raise SystemExit(local_paths._main(['--read-eligible','--input',sys.argv[2]]))",
             str(pipeline._CONNECTORS_YAML), str(output)],
            env={**os.environ, "PYTHONPATH": str(SCRIPTS)}, capture_output=True, text=True, check=False,
        )
        assert reader.returncode == 0, reader.stderr
        assert "truncated=google_calendar" in reader.stderr
        assert json.loads(reader.stdout)["id"] == "evt1"
    applied.assert_not_called()
    executor.propose_direct.assert_not_called()


def test_qualified_calendar_occupancy_reaches_consumers_without_progress(
    tmp_path, monkeypatch,
):
    local = tmp_path / "local"
    output = local / "pipeline_output.jsonl"
    monkeypatch.setenv("ARTHA_LOCAL_DIR", str(local))
    monkeypatch.setattr(pipeline, "_REPO_ROOT", tmp_path)
    cfg = _selected_calendar_cfg()
    handler = _Handler(
        [_cal(1)],
        scopes=[(
            "calendar:calendar-owner",
            "complete",
            {"records": 1, "change_complete": False},
        )],
    )
    monkeypatch.setattr(pipeline, "_load_handler", lambda _path: handler)
    monkeypatch.setattr(
        pipeline, "load_auth_context",
        lambda _conn: {"account_identity": "synthetic-owner@example.invalid"},
    )
    _install_connector_policy(cfg)
    applied = MagicMock()
    monkeypatch.setattr(cc.CoverageStore, "apply_verified_interval", applied)

    pipeline.run_pipeline(
        cfg, since="2030-01-01T00:00:00Z", output_path=output,
        confirm_scope=True, scope_verifier=_confirmed,
        owner_os_account="synthetic-os-owner", coverage_run_id="qualified-run",
    )
    from lib.local_paths import read_pipeline_snapshot
    assert read_pipeline_snapshot(
        output, current_run_id="qualified-run", authorization_config=cfg
    )
    meta = json.loads(output.with_name(output.name + ".meta.json").read_text(encoding="utf-8"))
    assert meta["status"] == "qualified"
    assert meta["connector_status"]["google_calendar"] == "qualified"
    applied.assert_not_called()


@pytest.mark.parametrize("with_peer", [False, True])
def test_r11_calendar_timeout_preserves_verified_events(
    tmp_path, monkeypatch, with_peer,
):
    local = tmp_path / "local"
    output = local / "pipeline_output.jsonl"
    monkeypatch.setenv("ARTHA_LOCAL_DIR", str(local))
    monkeypatch.setattr(pipeline, "_REPO_ROOT", tmp_path)
    monkeypatch.setattr(pipeline, "_SCRIPTS_DIR", SCRIPTS)
    cfg = _selected_calendar_cfg()
    if with_peer:
        cfg["connectors"]["gmail"] = {
            "enabled": True,
            "provider": "google",
            "fetch": {"handler": "connectors.google_email"},
            "retry": {"max_attempts": 0},
        }

    class TimeoutAfterEvent(_Handler):
        def fetch_confirmed(self, **_kwargs):
            yield _cal(1)
            raise RuntimeError("synthetic timeout")

    def load_handler(path):
        return (
            TimeoutAfterEvent([])
            if path.endswith("google_calendar")
            else _Handler([{
                "id": "mail-1", "source": "gmail",
                "subject": "x", "body": "y",
                "date_iso": "2026-10-14T15:30:00Z",
            }])
        )

    monkeypatch.setattr(pipeline, "_load_handler", load_handler)
    monkeypatch.setattr(
        pipeline, "load_auth_context",
        lambda _conn: {"account_identity": "synthetic-owner@example.invalid"},
    )
    _install_connector_policy(cfg)
    applied = MagicMock()
    monkeypatch.setattr(cc.CoverageStore, "apply_verified_interval", applied)
    result = pipeline.run_pipeline(
        cfg, since="2030-01-01T00:00:00Z", output_path=output,
        confirm_scope=True, scope_verifier=_confirmed,
        owner_os_account="synthetic-os-owner",
    )
    assert result == 3
    from lib.local_paths import read_pipeline_snapshot
    records = read_pipeline_snapshot(
        output, current_run_id=cc.CoverageStore().current_run_id(),
        authorization_config=cfg,
    )
    assert any(record.get("id") == "evt1" for record in records)
    if with_peer:
        assert any(record.get("id") == "mail-1" for record in records)
    applied.assert_not_called()
    status = (
        tmp_path / "tmp" / "action_layer_status.txt"
    ).read_text(encoding="utf-8")
    assert status.startswith("REFUSED_")


def test_partial_output_is_held_when_binding_changes(tmp_path, monkeypatch, capsys):
    local = tmp_path / "local"
    output = local / "pipeline_output.jsonl"
    monkeypatch.setenv("ARTHA_LOCAL_DIR", str(local))
    monkeypatch.setattr(pipeline, "_REPO_ROOT", tmp_path)
    cfg = _selected_calendar_cfg()
    revoked_now = False

    class TimeoutAfterEvent(_Handler):
        def fetch_confirmed(self, **_kwargs):
            nonlocal revoked_now
            yield _cal(1)
            revoked_now = True
            raise RuntimeError("synthetic timeout")

    monkeypatch.setattr(pipeline, "_load_handler", lambda _path: TimeoutAfterEvent([]))
    monkeypatch.setattr(
        pipeline, "load_auth_context",
        lambda _conn: {"account_identity": "synthetic-owner@example.invalid"},
    )
    _install_connector_policy(cfg)
    original = pipeline._authorization_still_valid

    def revoked(*args):
        return False if revoked_now else original(*args)

    monkeypatch.setattr(pipeline, "_authorization_still_valid", revoked)
    assert pipeline.run_pipeline(
        cfg, since="2030-01-01T00:00:00Z", output_path=output,
        confirm_scope=True, scope_verifier=_confirmed,
        owner_os_account="synthetic-os-owner",
    ) == 3
    assert "partial output authorization revoked" in capsys.readouterr().err
    assert output.read_text(encoding="utf-8") == ""


@pytest.mark.parametrize("installed", [True, False], ids=["failure", "absent"])
def test_optional_home_export_is_nonblocking(
    tmp_path, monkeypatch, capsys, installed,
):
    module = types.ModuleType("addon_home_export")
    module.export_context = MagicMock(
        side_effect=RuntimeError("synthetic home export failure"),
    )
    monkeypatch.setitem(sys.modules, "addon_home_export", module if installed else None)
    telemetry = MagicMock()
    monkeypatch.setattr("lib.telemetry.emit", telemetry)
    monkeypatch.setattr(pipeline, "_REPO_ROOT", tmp_path)
    cfg = _selected_calendar_cfg()
    monkeypatch.setattr(pipeline, "_load_handler", lambda _path: _Handler([_cal(1)]))
    monkeypatch.setattr(
        pipeline, "load_auth_context",
        lambda _conn: {"account_identity": "synthetic-owner@example.invalid"},
    )
    assert pipeline.run_pipeline(
        cfg, since="2030-01-01T00:00:00Z",
        confirm_scope=True, scope_verifier=_confirmed,
        owner_os_account="synthetic-os-owner",
    ) == 0
    stderr = capsys.readouterr().err
    export_events = [event for event in telemetry.call_args_list if event.args[0] == "home.context_export"]
    if installed:
        module.export_context.assert_called_once_with(tmp_path, dry_run=False)
        assert "Home context export failed" in stderr
        assert [event.kwargs["extra"]["status"] for event in export_events] == ["fail"]
    else:
        assert "Home context export" not in stderr
        assert export_events == []


@pytest.mark.parametrize("failure", ["fetch", "publication"])
def test_failed_second_run_never_reuses_first_snapshot_actions(
    tmp_path, monkeypatch, failure,
):
    from lib.local_paths import read_pipeline_snapshot

    local = tmp_path / "local"
    output = local / "pipeline_output.jsonl"
    monkeypatch.setenv("ARTHA_LOCAL_DIR", str(local))
    monkeypatch.setattr(pipeline, "_REPO_ROOT", tmp_path)
    monkeypatch.setattr(pipeline, "_SCRIPTS_DIR", SCRIPTS)
    cfg = _selected_calendar_cfg()
    monkeypatch.setattr(pipeline, "load_auth_context",
                        lambda _conn: {"account_identity": "synthetic-owner@example.invalid"})
    _install_connector_policy(cfg)
    executor = _action_auth_fixtures(monkeypatch)
    monkeypatch.setattr(pipeline, "_load_handler", lambda _path: _Handler([_cal(1)]))

    assert pipeline.run_pipeline(
        cfg, since="2030-01-01T00:00:00Z", output_path=output,
        confirm_scope=True, scope_verifier=_confirmed,
        owner_os_account="synthetic-os-owner", coverage_run_id="run-one",
    ) == 0
    assert read_pipeline_snapshot(
        output, authorization_config=cfg, current_run_id="run-one"
    )
    executor.propose_direct.reset_mock()
    import checkpoint
    record = checkpoint.read_pipeline_progress()
    for phase in ("publishing", "composed", "staged", "archived", "protected", "completed"):
        record = checkpoint.transition_pipeline_progress(
            expected_run_id=record["run_id"], expected_attempt=record["attempt"],
            expected_generation=record["generation"], phase=phase, active_ms_delta=0,
        )

    if failure == "fetch":
        monkeypatch.setattr(
            pipeline, "_load_handler",
            lambda _path: _Handler([], raises=RuntimeError("synthetic fetch failure")),
        )
    else:
        monkeypatch.setattr(
            pipeline, "_write_pipeline_snapshot",
            MagicMock(side_effect=OSError("synthetic publication failure")),
        )

    pipeline.run_pipeline(
        cfg, since="2030-01-01T00:00:00Z", output_path=output,
        confirm_scope=True, scope_verifier=_confirmed,
        owner_os_account="synthetic-os-owner", coverage_run_id="run-two",
    )
    assert read_pipeline_snapshot(
        output, authorization_config=cfg, current_run_id="run-two"
    ) == []
    assert read_pipeline_snapshot(
        output, authorization_config=cfg, current_run_id="run-one"
    ) == []
    executor.propose_direct.assert_not_called()


@pytest.mark.parametrize("mode", ["cancel", "copied", "changed", "replay"])
def test_cli_refuses_unconfirmed_replay_variants(tmp_path, monkeypatch, mode):
    monkeypatch.setenv("ARTHA_LOCAL_DIR", str(tmp_path / "local"))
    monkeypatch.setattr(pipeline, "_REPO_ROOT", tmp_path)
    cfg = _selected_calendar_cfg()
    monkeypatch.setattr(pipeline, "_load_connectors_for_route", lambda _args: cfg)
    monkeypatch.setattr(pipeline, "_load_handler", lambda _path: _Handler([_cal(1)]))
    monkeypatch.setattr(
        pipeline, "load_auth_context",
        lambda _conn: {"account_identity": "synthetic-owner@example.invalid"},
    )
    _install_connector_policy(cfg)
    args = pipeline._parse_args([
        "--source", "google_calendar",
        "--calendar-id", "calendar-owner",
        "--since", "2030-01-01T00:00:00Z",
        "--output", "pipeline_output.jsonl",
    ])
    if mode != "copied":
        args.confirm_scope = True
    else:
        args.calendar_id = None
    args.owner_os_account = "synthetic-os-owner"
    if mode == "cancel":
        args.scope_verifier = lambda request, owner: cc.NativeScopeDecision(
            confirmed=False,
            owner_account=request.account_ref,
            request_id=request.request_id,
            selection_revision=request.revision,
        )
    elif mode == "changed":
        args.scope_verifier = lambda request, owner: cc.NativeScopeDecision(
            confirmed=True,
            owner_account=request.account_ref,
            request_id=request.request_id,
            selection_revision="changed",
        )
    elif mode == "replay":
        grant = pipeline.confirm_calendar_scope(
            cfg["connectors"]["google_calendar"],
            since=args.since,
            owner_os_account=args.owner_os_account,
            verifier=_confirmed,
        )
        pipeline.consume_calendar_grant(grant)
        args.scope_verifier = lambda *_args: grant.decision

    assert pipeline._main(args) in (0, 3)
    status = tmp_path / "tmp" / "action_layer_status.txt"
    if mode == "copied":
        assert not status.exists()
    else:
        assert status.read_text(encoding="utf-8").startswith(("REFUSED_", "FAILED"))


def test_t65_calendar_scope_rejects_missing_explicit_account_before_auth(monkeypatch):
    cfg = _selected_calendar_cfg(account="")
    auth = pytest.fail
    monkeypatch.setattr(pipeline, "load_auth_context", auth)

    lines, _elapsed, error = pipeline.fetch_single(
        "google_calendar", cfg, scope_verifier=_confirmed, owner_os_account="synthetic-os-owner",
    )

    assert lines == [] and "scope" in error.lower()
    assert "auth" not in error.lower()


def test_gap_backfill_is_not_used():
    assert pipeline._gap_backfill_window(
        "explicit gap 2026-10-01T00:00:00Z to 2026-10-10T00:00:00Z",
        authorized_lower="2026-10-05T00:00:00Z",
    ) == (None, None)


@pytest.mark.parametrize(
    "entry,since",
    [
        (None, "2026-10-10T00:00:00Z"),
        ({"last_run": {}}, "2026-10-10T00:00:00Z"),
        (
            {
                "last_run": {
                    "status": "complete",
                    "window_end": "not-a-date",
                }
            },
            "2026-10-10T00:00:00Z",
        ),
    ],
)
def test_coverage_gap_fails_closed(entry, since):
    assert pipeline._coverage_gap(entry, since) == ""


@pytest.mark.parametrize(
    "gap,lower",
    [
        ("not a gap", None),
        ("explicit gap bad to 2026-10-10T00:00:00Z", None),
        (
            "explicit gap 2026-10-10T00:00:00Z to 2026-10-09T00:00:00Z",
            None,
        ),
        (
            "explicit gap 2026-10-01T00:00:00Z to 2026-10-10T00:00:00Z",
            "bad",
        ),
        (
            "explicit gap 2026-10-01T00:00:00Z to 2026-10-10T00:00:00Z",
            "2026-10-11T00:00:00Z",
        ),
    ],
)
def test_gap_backfill_rejects_unprovable_windows(gap, lower):
    assert pipeline._gap_backfill_window(gap, authorized_lower=lower) == (
        None, None,
    )


def test_prepare_actions_rejects_missing_authority(tmp_path, monkeypatch):
    monkeypatch.setattr(pipeline, "_current_connector_binding", lambda *_: None)
    cfg = _selected_calendar_cfg()
    grant = pipeline.confirm_calendar_scope(
        cfg["connectors"]["google_calendar"],
        since="2030-01-01T00:00:00Z",
        owner_os_account="synthetic-os-owner",
        verifier=_confirmed,
    )
    pipeline.consume_calendar_grant(grant)
    _install_connector_policy(cfg)
    monkeypatch.setenv("ARTHA_LOCAL_DIR", str(tmp_path / "local"))
    cc.CoverageStore().publish_current_run_id("run-current")
    body = b"{}"
    from lib.local_paths import pipeline_authorization_digest
    publication = {
        "status": "complete",
        "run_id": "run-current",
        "attempt": 1,
        "authorization_digest": pipeline_authorization_digest(cfg),
        "jsonl_sha256": hashlib.sha256(body).hexdigest(),
    }
    assert pipeline._prepare_actions_from_snapshot(
        tmp_path, body, grant=grant, cfg=cfg,
        since="2030-01-01T00:00:00Z", owner_os_account="synthetic-os-owner",
        publication=publication,
        current_run_id="run-current",
        current_attempt=1,
    ) == "REFUSED_ACTION_PERMISSION"


def test_action_preparation_rejects_invalid_snapshot_bytes(tmp_path):
    import action_orchestrator

    assert action_orchestrator._load_emails(
        tmp_path / "missing.jsonl", b"\xff"
    ) == []


def test_action_publication_and_second_authorization_recheck_fail_closed(
    tmp_path, monkeypatch,
):
    from lib.local_paths import pipeline_authorization_digest

    cfg = _selected_calendar_cfg()
    monkeypatch.setenv("ARTHA_LOCAL_DIR", str(tmp_path / "local"))
    cc.CoverageStore().publish_current_run_id("run")
    body = b"{}"
    grant = pipeline.confirm_calendar_scope(
        cfg["connectors"]["google_calendar"],
        since="2030-01-01T00:00:00Z",
        owner_os_account="synthetic-os-owner",
        verifier=_confirmed,
    )
    pipeline.consume_calendar_grant(grant)
    publication = {
        "status": "complete",
        "run_id": "run",
        "attempt": 1,
        "authorization_digest": pipeline_authorization_digest(cfg),
        "jsonl_sha256": hashlib.sha256(body).hexdigest(),
    }
    assert pipeline._prepare_actions_from_snapshot(
        tmp_path, body, grant=grant, cfg=cfg,
        since="2030-01-01T00:00:00Z", owner_os_account="synthetic-os-owner",
        publication={**publication, "jsonl_sha256": "wrong"},
        current_run_id="run",
    ) == "REFUSED_SNAPSHOT_UNVERIFIED"
    _install_connector_policy(cfg)
    checks = iter([True, False])
    monkeypatch.setattr(
        pipeline, "_authorization_still_valid", lambda *_args: next(checks)
    )
    assert pipeline._prepare_actions_from_snapshot(
        tmp_path, body, grant=grant, cfg=cfg,
        since="2030-01-01T00:00:00Z", owner_os_account="synthetic-os-owner",
        publication=publication, current_run_id="run",
        current_attempt=1,
    ) == "REFUSED_ACTION_PERMISSION"


@pytest.mark.parametrize(
    "publication_attempt,current_attempt,progress,record_connectors,expected",
    [
        (
            None,
            1,
            {
                "run_id": "run",
                "attempt": 1,
                "evidence_ref": {},
            },
            ["google_calendar"],
            "REFUSED_CURRENT_RUN_AUTHORIZATION_UNAVAILABLE",
        ),
        (
            1,
            2,
            {
                "run_id": "other-run",
                "attempt": 1,
                "evidence_ref": {},
            },
            ["google_calendar"],
            "REFUSED_CURRENT_RUN_AUTHORIZATION_UNAVAILABLE",
        ),
        (
            1,
            1,
            {
                "run_id": "run",
                "attempt": 1,
                "evidence_ref": {},
            },
            [],
            "REFUSED_SNAPSHOT_UNVERIFIED",
        ),
    ],
    ids=["missing-attempt", "mismatched-progress", "empty-record-connectors"],
)
def test_action_preparation_refuses_unbound_publication_proof(
    tmp_path,
    monkeypatch,
    publication_attempt,
    current_attempt,
    progress,
    record_connectors,
    expected,
):
    from lib.local_paths import pipeline_authorization_digest

    cfg = _selected_calendar_cfg()
    monkeypatch.setenv("ARTHA_LOCAL_DIR", str(tmp_path / "local"))
    _install_connector_policy(cfg)
    cc.CoverageStore().publish_current_run_id("run")
    body = b"{}"
    digest = hashlib.sha256(body).hexdigest()
    grant = pipeline.confirm_calendar_scope(
        cfg["connectors"]["google_calendar"],
        since="2030-01-01T00:00:00Z",
        owner_os_account="synthetic-os-owner",
        verifier=_confirmed,
    )
    pipeline.consume_calendar_grant(grant)
    publication = {
        "status": "complete",
        "run_id": "run",
        "authorization_digest": pipeline_authorization_digest(cfg),
        "jsonl_sha256": digest,
        "record_connectors": record_connectors,
    }
    if publication_attempt is not None:
        publication["attempt"] = publication_attempt
    if "evidence_ref" in progress:
        progress["evidence_ref"] = {"sha256": digest}

    assert pipeline._prepare_actions_from_snapshot(
        tmp_path,
        body,
        grant=grant,
        cfg=cfg,
        since="2030-01-01T00:00:00Z",
        owner_os_account="synthetic-os-owner",
        publication=publication,
        current_run_id="run",
        current_attempt=current_attempt,
    ) == expected


def test_action_preparation_refuses_after_newer_run_starts(
    tmp_path, monkeypatch,
):
    from lib.local_paths import pipeline_authorization_digest

    cfg = _selected_calendar_cfg()
    body = b"{}"
    grant = pipeline.confirm_calendar_scope(
        cfg["connectors"]["google_calendar"],
        since="2030-01-01T00:00:00Z",
        owner_os_account="synthetic-os-owner",
        verifier=_confirmed,
    )
    pipeline.consume_calendar_grant(grant)
    monkeypatch.setenv("ARTHA_LOCAL_DIR", str(tmp_path / "local"))
    cc.CoverageStore().publish_current_run_id("newer")
    _install_connector_policy(cfg)
    publication = {
        "status": "complete",
        "run_id": "older",
        "authorization_digest": pipeline_authorization_digest(cfg),
        "jsonl_sha256": hashlib.sha256(body).hexdigest(),
    }
    executor = _action_auth_fixtures(monkeypatch)
    assert pipeline._prepare_actions_from_snapshot(
        tmp_path, body, grant=grant, cfg=cfg,
        since="2030-01-01T00:00:00Z", owner_os_account="synthetic-os-owner",
        publication=publication, current_run_id="older",
    ) == "REFUSED_CURRENT_RUN_SUPERSEDED"
    executor.propose_direct.assert_not_called()


@pytest.mark.parametrize("budget", [120.0, 0.5], ids=["hard-cap", "parent-cap"])
def test_action_preparation_deadline_preserves_parent_bound(
    tmp_path, monkeypatch, budget,
):
    import action_orchestrator as orch
    from lib.local_paths import pipeline_authorization_digest

    cfg = _selected_calendar_cfg()
    body = b"{}"
    monkeypatch.setenv("ARTHA_LOCAL_DIR", str(tmp_path / "local"))
    _install_connector_policy(cfg)
    cc.CoverageStore().publish_current_run_id("run")
    grant = pipeline.confirm_calendar_scope(
        cfg["connectors"]["google_calendar"],
        since="2030-01-01T00:00:00Z",
        owner_os_account="synthetic-os-owner",
        verifier=_confirmed,
    )
    pipeline.consume_calendar_grant(grant)
    deadlines = []
    monkeypatch.setattr(
        orch,
        "run",
        lambda *_args, **kwargs: deadlines.append(kwargs["deadline"]) or 0,
    )
    started = time.monotonic()
    caller_deadline = started + budget

    status = pipeline._prepare_actions_from_snapshot(
        tmp_path,
        body,
        grant=grant,
        cfg=cfg,
        since="2030-01-01T00:00:00Z",
        owner_os_account="synthetic-os-owner",
        publication={
            "status": "complete",
            "run_id": "run",
            "attempt": 1,
            "authorization_digest": pipeline_authorization_digest(cfg),
            "jsonl_sha256": hashlib.sha256(body).hexdigest(),
            "record_connectors": ["google_calendar"],
        },
        current_run_id="run",
        current_attempt=1,
        deadline=caller_deadline,
    )

    assert status == "PREPARED | proposals=0"
    assert len(deadlines) == 1
    if budget < 60.0:
        assert deadlines[0] == pytest.approx(caller_deadline, abs=1e-6)
    else:
        assert deadlines[0] <= started + 60.1
        assert deadlines[0] > started + 59.0
    assert deadlines[0] <= time.monotonic() + 60.0


def test_action_preparation_refuses_oversized_bytes(tmp_path):
    assert pipeline._prepare_actions_from_snapshot(
        tmp_path,
        b"x" * 2_000_001,
        grant=object(),
        cfg={},
        since="2030-01-01T00:00:00Z",
        owner_os_account="owner",
    ) == "REFUSED_SNAPSHOT_TOO_LARGE"


def test_gap_helpers_cover_complete_and_naive_inputs():
    with pytest.raises(ValueError, match="timezone-aware"):
        pipeline._parse_aware_datetime("2026-10-01T00:00:00", "bound")
    entry = {
        "last_run": {
            "status": "complete",
            "window_end": "2026-10-01T00:00:00Z",
            "verified_application": True,
            "application_receipts": {"destination": {}},
        }
    }
    assert pipeline._coverage_gap(entry, "2026-10-10T00:00:00Z") == ""
    assert pipeline._coverage_gap(entry, "2026-10-01T00:00:00Z") == ""


def test_r12_unapplied_observation_has_no_endpoint():
    entry = {
        "last_run": {
            "status": "complete",
            "window_end": "2026-10-01T00:00:00Z",
        }
    }
    assert pipeline._coverage_gap(
        entry, "2026-10-10T00:00:00Z"
    ) == ""


def test_prepare_actions_refuses_each_untrusted_stage(tmp_path, monkeypatch):

    cfg = _selected_calendar_cfg()
    monkeypatch.setenv("ARTHA_LOCAL_DIR", str(tmp_path / "local"))
    cc.CoverageStore().publish_current_run_id("run-current")
    _install_connector_policy(cfg)
    grant = pipeline.confirm_calendar_scope(
        cfg["connectors"]["google_calendar"],
        since="2030-01-01T00:00:00Z",
        owner_os_account="synthetic-os-owner",
        verifier=_confirmed,
    )
    pipeline.consume_calendar_grant(grant)
    body = b"{}"
    from lib.local_paths import pipeline_authorization_digest
    publication = {
        "status": "complete",
        "run_id": "run-current",
        "attempt": 1,
        "authorization_digest": pipeline_authorization_digest(cfg),
        "jsonl_sha256": hashlib.sha256(body).hexdigest(),
    }
    assert pipeline._prepare_actions_from_snapshot(
        tmp_path, b"{}", grant=None, cfg=cfg,
        since="2030-01-01T00:00:00Z", owner_os_account="synthetic-os-owner",
    ).startswith("REFUSED_")
    assert pipeline._prepare_actions_from_snapshot(
        tmp_path, "{}", grant=grant, cfg=cfg,
        since="2030-01-01T00:00:00Z", owner_os_account="synthetic-os-owner",
    ).startswith("REFUSED_")
    (tmp_path / "config").mkdir(exist_ok=True)
    (tmp_path / "config" / "artha_config.yaml").write_text(
        "harness:\n  actions:\n    enabled: false\n", encoding="utf-8",
    )
    assert pipeline._prepare_actions_from_snapshot(
        tmp_path, body, grant=grant, cfg=cfg,
        since="2030-01-01T00:00:00Z", owner_os_account="synthetic-os-owner",
        publication=publication,
        current_run_id="run-current",
        current_attempt=1,
    ) == "REFUSED_ACTION_PERMISSION"
    (tmp_path / "config" / "artha_config.yaml").write_text(
        "harness:\n  actions:\n    enabled: true\n", encoding="utf-8",
    )
    assert pipeline._prepare_actions_from_snapshot(
        tmp_path, body, grant=object(), cfg=cfg,
        since="2030-01-01T00:00:00Z", owner_os_account="synthetic-os-owner",
        publication=publication,
        current_run_id="run-current",
    ).startswith("REFUSED_")
    real_calendar_request = pipeline._calendar_request_for_connector
    monkeypatch.setattr(
        pipeline, "_calendar_request_for_connector",
        lambda *_args, **_kwargs: SimpleNamespace(revision="changed"),
    )
    assert pipeline._prepare_actions_from_snapshot(
        tmp_path, body, grant=grant, cfg=cfg,
        since="2030-01-01T00:00:00Z", owner_os_account="synthetic-os-owner",
        publication=publication,
        current_run_id="run-current",
        current_attempt=1,
    ) == "REFUSED_ACTION_PERMISSION"
    monkeypatch.setattr(
        pipeline, "_calendar_request_for_connector", real_calendar_request,
    )
    _install_connector_policy(cfg)
    monkeypatch.setenv("ARTHA_LOCAL_DIR", str(tmp_path / "local"))
    cc.CoverageStore().publish_current_run_id("run-current")
    grant.bind_claim("run-current", 1, 60.0)
    grant.consume_action(grant.request, claim=("run-current", 1))
    assert pipeline._prepare_actions_from_snapshot(
        tmp_path, body, grant=grant, cfg=cfg,
        since="2030-01-01T00:00:00Z", owner_os_account="synthetic-os-owner",
        publication=publication,
        current_run_id="run-current",
        current_attempt=1,
    ) == "REFUSED_ACTION_PERMISSION"


def test_oldest_persisted_gap_wins_over_latest_observation(tmp_path):
    store = cc.CoverageStore(tmp_path / "c.json")
    store.record(cc.ConnectorRun(
        "gmail", 0, 0, [], None, [],
        elapsed=0.0,
        coverage_gap="explicit gap 2026-10-01T00:00:00Z to 2026-10-03T00:00:00Z",
    ))
    store.record(cc.ConnectorRun(
        "gmail", 0, 0, [], None, [],
        elapsed=0.0,
        window_start="2026-10-09T00:00:00Z",
        window_end="2026-10-10T00:00:00Z",
    ))
    entry = store.load()["connectors"]["gmail"]
    assert pipeline._coverage_gap(entry, "2026-10-10T00:00:00Z") == ""


def test_r12a_earliest_history_gap_wins_over_newer_global_since():
    entry = {
        "last_run": {
            "status": "complete",
            "window_end": "2026-10-10T00:00:00Z",
            "coverage_gap": (
                "explicit gap 2026-10-08T00:00:00Z "
                "to 2026-10-09T00:00:00Z"
            ),
        },
        "history": [{
            "status": "degraded",
            "coverage_gap": (
                "explicit gap 2026-10-01T00:00:00Z "
                "to 2026-10-02T00:00:00Z"
            ),
        }],
    }
    assert pipeline._coverage_gap(
        entry, "2026-10-15T00:00:00Z"
    ) == ""
    assert pipeline._gap_backfill_window(
        pipeline._coverage_gap(entry, "2026-10-15T00:00:00Z")
    ) == (None, None)
    assert pipeline._effective_fetch_window(
        entry, "2026-10-15T00:00:00Z", "2026-10-16T00:00:00Z"
    )[:2] == (
        "2026-10-15T00:00:00Z",
        "2026-10-16T00:00:00Z",
    )


def test_reconciled_current_gap_supersedes_resolved_history(tmp_path):
    store = cc.CoverageStore(tmp_path / "c.json")
    store.record(cc.ConnectorRun(
        "gmail", 0, 0, [], None, [], elapsed=0.0,
        coverage_gap="explicit gap 2026-10-01T00:00:00Z to 2026-10-03T00:00:00Z",
    ), run_id="old")
    store.record(cc.ConnectorRun(
        "gmail", 1, 0, [], None, [], elapsed=0.0,
        coverage_gap="explicit gap 2026-10-02T00:00:00Z to 2026-10-03T00:00:00Z",
    ), run_id="current")

    entry = store.load()["connectors"]["gmail"]
    assert pipeline._coverage_gap(entry, "2026-10-03T00:00:00Z") == ""


def test_t65_calendar_scope_rejects_replay_without_reconfirmation(monkeypatch):
    cfg = _selected_calendar_cfg()
    handler = _Handler([_cal(1)])
    monkeypatch.setattr(pipeline, "_load_handler", lambda _: handler)
    monkeypatch.setattr(
        pipeline, "load_auth_context",
        lambda _: {"account_identity": "synthetic-owner@example.invalid"},
    )
    grant = pipeline.confirm_calendar_scope(
        cfg["connectors"]["google_calendar"],
        since="2030-01-01T00:00:00Z",
        owner_os_account="synthetic-os-owner",
        verifier=_confirmed,
    )

    assert pipeline.scope_allows_fetch(grant) is True
    pipeline.consume_calendar_grant(grant)
    with pytest.raises(PermissionError, match="consumed"):
        pipeline.consume_calendar_grant(grant)


def test_t65_changed_calendar_after_confirmation_rejects_before_auth(monkeypatch):
    conn = _selected_calendar_cfg()["connectors"]["google_calendar"]
    grant = pipeline.confirm_calendar_scope(
        conn,
        since="2030-01-01T00:00:00Z",
        owner_os_account="synthetic-os-owner",
        verifier=_confirmed,
    )
    changed = copy.deepcopy(conn)
    changed["fetch"]["calendar_ids"] = ["different-calendar"]
    _install_connector_policy({"connectors": {"google_calendar": changed}})
    monkeypatch.setattr(pipeline, "load_auth_context", pytest.fail)

    lines, _elapsed, error = pipeline.fetch_single(
        "google_calendar", {"connectors": {"google_calendar": changed}},
        scope_grant=grant, owner_os_account="synthetic-os-owner",
    )

    assert lines == [] and "selection changed" in error.lower()


def test_t65_confirmed_calendar_fixture_reaches_payload_without_engine(monkeypatch):
    cfg = _selected_calendar_cfg()
    calls = []

    class Handler:
        def prepare_confirmed_session(self, *_args):
            return object()

        def fetch_confirmed(self, **kwargs):
            return self.fetch(**kwargs)

        def fetch(self, **kwargs):
            calls.append(kwargs)
            yield _cal(1, description="https://example.invalid/secret",
                       attendees=[{"email": "hidden@example.invalid"}],
                       location="Private address")

    monkeypatch.setattr(pipeline, "_load_handler", lambda _: Handler())
    monkeypatch.setattr(
        pipeline, "load_auth_context",
        lambda _: {"account_identity": "synthetic-owner@example.invalid"},
    )
    lines, _elapsed, error = pipeline.fetch_single(
        "google_calendar", cfg,
        since="2030-01-01T00:00:00Z",
        scope_verifier=_confirmed,
        owner_os_account="synthetic-os-owner",
    )

    assert error is None and len(lines) == 1 and len(calls) == 1
    record = json.loads(lines[0])
    assert set(record) == {
        "id", "source", "start", "end", "status", "all_day",
        "calendar_id", "date_iso", "grant_revision",
    }
    assert record["grant_revision"] == "single-request"
    serialized = json.dumps(record)
    assert "hidden@example.invalid" not in serialized
    assert "https://example.invalid/secret" not in serialized
    assert "Private address" not in serialized


def test_t07_calendar_destination_withholds_when_scanner_unavailable(monkeypatch):
    cfg = _selected_calendar_cfg()
    monkeypatch.setattr(pipeline, "_load_handler", lambda _: _Handler([_cal(1)]))
    monkeypatch.setattr(
        pipeline, "load_auth_context",
        lambda _: {"account_identity": "synthetic-owner@example.invalid"},
    )
    monkeypatch.setattr(pipeline, "_scan_destination_record", lambda _record: None)

    lines, _elapsed, error = pipeline.fetch_single(
        "google_calendar", cfg, scope_verifier=_confirmed,
        owner_os_account="synthetic-os-owner",
    )

    assert lines == [] and "destination scan unavailable" in error.lower()


def test_direct_calendar_revocation_holds_before_body(monkeypatch):
    cfg = _selected_calendar_cfg()
    monkeypatch.setattr(pipeline, "_current_connector_binding", lambda _cfg, _name: None)
    monkeypatch.setattr(pipeline, "load_auth_context", pytest.fail)

    lines, _elapsed, error = pipeline.fetch_single(
        "google_calendar", cfg, scope_verifier=_confirmed,
        owner_os_account="synthetic-os-owner",
    )

    assert lines == [] and "binding" in error.lower()


def test_calendar_revocation_after_body_discards_payload(monkeypatch):
    cfg = _selected_calendar_cfg()
    conn = pipeline._normalize_connectors(cfg)[0]
    bindings = iter([conn, conn, None])
    monkeypatch.setattr(
        pipeline, "_current_connector_binding",
        lambda *_args: bindings.__next__(),
    )
    monkeypatch.setattr(pipeline, "_load_handler", lambda _: _Handler([_cal(1)]))
    monkeypatch.setattr(
        pipeline, "load_auth_context",
        lambda _: {"account_identity": "synthetic-owner@example.invalid"},
    )

    lines, _elapsed, error = pipeline.fetch_single(
        "google_calendar", cfg, scope_verifier=_confirmed,
        owner_os_account="synthetic-os-owner",
    )

    assert lines == [] and "no longer configured" in error.lower()


def test_t07_destination_projection_holds_incomplete_or_unsafe_record(monkeypatch):
    with pytest.raises(ValueError, match="projection rejected"):
        pipeline._project_calendar_record([])
    with pytest.raises(ValueError, match="projection rejected"):
        pipeline._project_calendar_record({"id": "event"})
    record = {key: _cal(1).get(key, "") for key in cc.CALENDAR_DESTINATION_FIELDS}
    record["date_iso"] = record["start"]
    monkeypatch.setattr(pipeline, "_scan_destination_record", lambda _record: False)
    with pytest.raises(ValueError, match="projection rejected"):
        pipeline._project_calendar_record(record)
    assert pipeline._fixed_record_rejection_reason(
        "projection", ValueError("destination scan unavailable")
    ) == "destination scan unavailable"


def test_calendar_projection_validates_after_policy_intersection(monkeypatch):
    record = _cal(1)
    record["date_iso"] = record["start"]
    fields = [field for field in cc.CALENDAR_DEFAULT_FIELDS if field != "id"]
    with pytest.raises(ValueError, match="calendar destination schema invalid"):
        pipeline._project_calendar_record(record, fields)

    class Handler:
        def prepare_confirmed_session(self, *_):
            return object()

        def fetch_confirmed(self, **_):
            yield record

    request = cc.calendar_scope_request(
        {"fetch": {"handler": "connectors.google_calendar", "account": "synthetic-owner@example.invalid",
                   "calendar_ids": ["calendar-owner"], "purpose": "synthetic", "consent_revision": "synthetic",
                   "requested_fields": fields}},
        since="2030-01-01T00:00:00Z", request_id="request", window_end="2030-01-02T00:00:00Z",
    )
    collector = cc.CoverageCollector()
    result = pipeline._fetch_one(
        "google_calendar", Handler(), {}, {}, {"max_attempts": 0}, since=request.window_start,
        coverage=collector, scope_request=request, scope_grant=types.SimpleNamespace(consume=lambda *_: None),
        adapter_identity="connectors.google_calendar",
    )
    assert result[1] == [] and result[3] is None
    assert collector.runs[0].rejected == 1
    assert "calendar destination schema invalid" in collector.runs[0].rejection_reasons


def test_t07_destination_scanner_import_failure_is_unknown(monkeypatch):
    original_import = builtins.__import__

    def blocked(name, *args, **kwargs):
        if name == "pii_guard":
            raise ImportError("synthetic missing scanner")
        return original_import(name, *args, **kwargs)

    monkeypatch.setattr(builtins, "__import__", blocked)
    assert pipeline._scan_destination_record({"id": "synthetic"}) is None


def test_t65_scope_helpers_reject_copied_and_changed_grants(monkeypatch):
    cfg = _selected_calendar_cfg()["connectors"]["google_calendar"]
    grant = pipeline.confirm_calendar_scope(
        cfg, since="2030-01-01T00:00:00Z",
        owner_os_account="synthetic-os-owner", verifier=_confirmed,
    )
    changed = copy.deepcopy(grant.request)
    with pytest.raises(PermissionError, match="selection changed"):
        grant.consume(
            cc.CalendarScopeRequest(
                request_id=changed.request_id,
                connector=changed.connector,
                handler=changed.handler,
                account_ref="changed@example.invalid",
                calendar_id=changed.calendar_id,
                purpose=changed.purpose,
                window_start=changed.window_start,
                window_end=changed.window_end,
                consent_revision=changed.consent_revision,
                fields=changed.fields,
                subjects=changed.subjects,
            )
        )
    with pytest.raises(PermissionError, match="unavailable"):
        pipeline.consume_calendar_grant(object())
    assert pipeline._calendar_request_for_connector(
        cfg, since="2030-01-01T00:00:00Z",
        owner_os_account="synthetic-os-owner",
    ).calendar_id == "calendar-owner"


def test_t65_binding_check_rejects_missing_changed_or_replayed_selection(monkeypatch):
    conn = _selected_calendar_cfg()["connectors"]["google_calendar"]
    cfg = {"connectors": {"google_calendar": conn}}
    request = cc.calendar_scope_request(
        conn, since="2030-01-01T00:00:00Z",
        owner_os_account="synthetic-os-owner", request_id="request-1",
    )
    monkeypatch.setattr(pipeline, "_current_connector_binding", lambda *_args: None)
    with pytest.raises(PermissionError, match="no longer"):
        pipeline._verify_calendar_binding(
            cfg, "google_calendar", conn, request.window_start,
            "synthetic-os-owner", request,
        )
    changed = copy.deepcopy(conn)
    changed["fetch"]["purpose"] = "different purpose"
    monkeypatch.setattr(pipeline, "_current_connector_binding", lambda *_args: changed)
    with pytest.raises(PermissionError, match="binding changed"):
        pipeline._verify_calendar_binding(
            cfg, "google_calendar", conn, request.window_start,
            "synthetic-os-owner", request,
        )
    replayed = cc.calendar_scope_request(
        changed, since=request.window_start,
        owner_os_account="synthetic-os-owner", request_id=request.request_id,
        window_end=request.window_end,
    )
    monkeypatch.setattr(pipeline, "_current_connector_binding", lambda *_args: conn)
    with pytest.raises(PermissionError, match="selection changed"):
        pipeline._verify_calendar_binding(
            cfg, "google_calendar", conn, request.window_start,
            "synthetic-os-owner", replayed,
        )


def test_t65_low_level_calendar_gate_rejects_incomplete_scope_and_identity():
    conn = _selected_calendar_cfg()["connectors"]["google_calendar"]
    grant = pipeline.confirm_calendar_scope(
        conn, since="2030-01-01T00:00:00Z",
        owner_os_account="synthetic-os-owner", verifier=_confirmed,
    )
    request = grant.request
    with pytest.raises(PermissionError, match="unavailable"):
        pipeline._fetch_one(
            "gmail", _Handler([]), {}, conn.get("fetch", {}), {},
            since=request.window_start, scope_request=request,
        )
    fresh = pipeline.confirm_calendar_scope(
        conn, since="2030-01-01T00:00:00Z",
        owner_os_account="synthetic-os-owner", verifier=_confirmed,
    )
    with pytest.raises(TypeError, match="callable"):
        pipeline._fetch_one(
            "google_calendar", _Handler([]),
            {"account_identity": request.account_ref}, conn["fetch"], {},
            since=request.window_start, scope_request=fresh.request,
            scope_grant=fresh, binding_check=object(),
        )
    other = pipeline.confirm_calendar_scope(
        conn, since="2030-01-01T00:00:00Z",
        owner_os_account="synthetic-os-owner", verifier=_confirmed,
    )

    class RejectingHandler(_Handler):
        def prepare_confirmed_session(self, *_args):
            raise PermissionError("provider account proof failed")

    with pytest.raises(PermissionError, match="provider account proof"):
        pipeline._fetch_one(
            "google_calendar", RejectingHandler([]),
            {"account_identity": "forged"},
            conn["fetch"], {}, since=request.window_start,
            scope_request=other.request, scope_grant=other,
        )


def test_low_level_post_fetch_binding_change_discards_lines():
    conn = _selected_calendar_cfg()["connectors"]["google_calendar"]
    grant = pipeline.confirm_calendar_scope(
        conn, since="2030-01-01T00:00:00Z",
        owner_os_account="synthetic-os-owner", verifier=_confirmed,
    )
    checks = iter([None, PermissionError("revoked")])

    def binding_check():
        result = next(checks)
        if isinstance(result, Exception):
            raise result

    out = pipeline._fetch_one(
        "google_calendar", _Handler([_cal(1)]),
        {"account_identity": grant.request.account_ref}, conn["fetch"], {},
        since=grant.request.window_start, scope_request=grant.request,
        scope_grant=grant, binding_check=binding_check,
    )

    assert out[1] == [] and "revoked" in out[3]


def test_t03_calendar_pipeline_holds_without_fresh_confirmation(monkeypatch):
    cfg = _selected_calendar_cfg()
    handler = MagicMock(side_effect=AssertionError("provider reached"))
    monkeypatch.setattr(pipeline, "_load_handler", handler)

    assert pipeline.run_pipeline(
        cfg, since="2030-01-01T00:00:00Z"
    ) == 0
    handler.assert_not_called()


def test_t03_calendar_pipeline_holds_failed_native_verification(monkeypatch):
    cfg = _selected_calendar_cfg()
    handler = MagicMock(side_effect=AssertionError("provider reached"))
    monkeypatch.setattr(pipeline, "_load_handler", handler)

    assert pipeline.run_pipeline(
        cfg, since="2030-01-01T00:00:00Z", confirm_scope=True,
        owner_os_account="synthetic-os-owner",
        scope_verifier=lambda *_args: (_ for _ in ()).throw(
            RuntimeError("synthetic native failure")
        ),
    ) == 3
    handler.assert_not_called()


def test_t65_alias_of_google_calendar_adapter_cannot_bypass_scope(monkeypatch):
    cfg = _selected_calendar_cfg()
    calendar = cfg["connectors"].pop("google_calendar")
    cfg["connectors"]["calendar_alias"] = calendar
    _install_connector_policy(cfg)
    auth = MagicMock(side_effect=AssertionError("auth reached without confirmation"))
    monkeypatch.setattr(pipeline, "load_auth_context", auth)

    assert pipeline.run_pipeline(
        cfg, since="2030-01-01T00:00:00Z"
    ) == 0
    auth.assert_not_called()


def test_t65_confirmed_adapter_uses_one_verified_session_and_dedicated_request():
    session = object()
    calls = []

    class Handler:
        def prepare_confirmed_session(self, auth_context, account_ref, calendar_id):
            calls.append(("prepare", auth_context, account_ref, calendar_id))
            return session

        def fetch_confirmed(self, *, verified_session, request, max_results, source_tag):
            calls.append(("fetch", verified_session, request, max_results, source_tag))
            yield _cal(1)

        def fetch(self, **_kwargs):
            raise AssertionError("legacy fetch must not run for confirmed scope")

    cfg = _selected_calendar_cfg()
    grant = pipeline.confirm_calendar_scope(
        cfg["connectors"]["google_calendar"],
        since="2030-01-01T00:00:00Z",
        owner_os_account="synthetic-os-owner", verifier=_confirmed,
    )
    result = pipeline._fetch_one(
        "calendar_alias", Handler(), {"account_identity": "forged"},
        cfg["connectors"]["google_calendar"]["fetch"], {"max_attempts": 0},
        since="2030-01-01T00:00:00Z",
        scope_request=grant.request, scope_grant=grant,
        adapter_identity="connectors.google_calendar",
    )

    assert result[3] is None
    assert calls[0][0] == "prepare" and calls[0][1] == {"account_identity": "forged"}
    assert calls[1][0:2] == ("fetch", session)
    assert calls[1][2].calendar_id == "calendar-owner"
    assert calls[1][2].window_end


def test_t07_rejection_output_never_contains_raw_record_values(
    monkeypatch, capsys,
):
    secret = "SYNTHETIC-RAW-SECRET"
    logs = []
    monkeypatch.setattr(
        pipeline, "_validate_connector_record",
        lambda _record: (_ for _ in ()).throw(
            ValueError(f"invalid field value: {secret}")
        ),
    )
    monkeypatch.setattr(
        pipeline, "_log",
        types.SimpleNamespace(
            warning=lambda *args, **kwargs: logs.append((args, kwargs)),
            error=lambda *_args, **_kwargs: None,
            info=lambda *_args, **_kwargs: None,
        ),
    )

    result = pipeline._fetch_one(
        "synthetic", _Handler([_cal(1, summary=secret)]), {}, {},
        {"max_attempts": 0}, since="2030-01-01T00:00:00Z",
    )

    emitted = capsys.readouterr()
    combined = emitted.out + emitted.err + repr(logs) + repr(result)
    assert secret not in combined
    assert "record validation failed" in combined


def test_t07_projection_rejects_nested_and_unexpected_allowed_types():
    record = json.loads(json.dumps(_cal(1)))
    record["id"] = {"nested": "synthetic"}
    with pytest.raises(ValueError, match="calendar destination projection rejected"):
        pipeline._project_calendar_record(record)

    record = json.loads(json.dumps(_cal(1)))
    record["all_day"] = "false"
    with pytest.raises(ValueError, match="calendar destination projection rejected"):
        pipeline._project_calendar_record(record)


def test_t04_connected_health_does_not_write_platform_sentinels(monkeypatch):
    cfg = {
        "connectors": {
            "synthetic": {
                "enabled": True,
                "surface": "personal",
                "run_on": "darwin",
                "fetch": {"handler": "connectors.google_email"},
                "health_check": {
                    "handler": "connectors.google_email",
                    "non_refreshing_auth": True,
                },
            }
        }
    }
    monkeypatch.setattr(platform, "system", lambda: "Windows")
    sentinel = MagicMock(side_effect=AssertionError("sentinel write reached"))
    monkeypatch.setattr(pipeline, "_write_platform_skip_sentinel", sentinel)

    assert pipeline.run_health_checks(
        cfg, source_filter=["synthetic"], deadline=time.monotonic() + 1
    ) == 1
    sentinel.assert_not_called()


def test_t04_connected_health_requires_declared_non_refreshing_auth(monkeypatch):
    cfg = {
        "connectors": {
            "synthetic": {
                "enabled": True,
                "surface": "personal",
                "fetch": {"handler": "connectors.google_email"},
                "health_check": {"handler": "connectors.google_email"},
            }
        }
    }
    probe = MagicMock(side_effect=AssertionError("provider probe reached"))
    monkeypatch.setattr(pipeline, "_run_health_stage_bounded", probe)

    assert pipeline.run_health_checks(
        cfg, source_filter=["synthetic"], deadline=time.monotonic() + 5
    ) == 1
    probe.assert_not_called()


@pytest.mark.parametrize(("error_class", "expected"), [
    ("AuthorizationRequiredHealthError", "authorization required"),
    ("UnsupportedHealthProbeError", "non-refreshing health probe unavailable"),
])
def test_t04_connected_health_reports_fixed_diagnostic(
    monkeypatch, error_class, expected,
):
    deadline = time.monotonic() + 5
    completed_at = time.monotonic()
    outcome = {
        "ok": False,
        "phase": "probe",
        "error_class": error_class,
        "completed_at": completed_at,
    }
    monkeypatch.setattr(
        pipeline,
        "run_bounded",
        lambda *_args, **_kwargs: types.SimpleNamespace(
            stdout=(
                pipeline._HEALTH_WORKER_PREFIX + json.dumps(outcome)
            ).encode(),
            stderr=b"",
            stdout_truncated=False,
            stderr_truncated=False,
            returncode=0,
        ),
    )

    conn = {
        "name": "google_calendar",
        "enabled": True,
        "surface": "personal",
        "provider": "google",
        "auth": {
            "method": "oauth2",
            "token_file": "gcal-oauth-token.json",
        },
        "fetch": {
            "handler": "connectors.google_calendar",
            "account": "owner@example.invalid",
            "calendar_ids": ["primary"],
        },
        "health_check": {
            "handler": "connectors.google_calendar",
            "non_refreshing_auth": True,
        },
    }
    transport = MagicMock(wraps=pipeline.run_bounded)
    monkeypatch.setattr(pipeline, "run_bounded", transport)

    healthy, error = pipeline._run_health_stage_bounded(
        conn,
        "connectors.google_calendar",
        deadline,
        allow_refresh=False,
        selected_surface="personal",
    )

    assert healthy is False and error == expected
    transport.assert_called_once()


def test_snapshot_destination_discards_revoked_connector_only(
    tmp_path, monkeypatch, capsys,
):
    cfg = _selected_calendar_cfg()
    output = tmp_path / "pipeline_output.jsonl"

    class Handler:
        def prepare_confirmed_session(self, *_args):
            return object()

        def fetch_confirmed(self, **_kwargs):
            yield _cal(1)

    monkeypatch.setattr(pipeline, "_load_handler", lambda _: Handler())
    monkeypatch.setattr(
        pipeline, "load_auth_context",
        lambda _: {"account_identity": "synthetic-owner@example.invalid"},
    )
    checks = iter([
        None, None, None, None,
        PermissionError("binding revoked before snapshot"),
    ])

    def destination_check(*_args, **_kwargs):
        result = next(checks)
        if isinstance(result, Exception):
            raise result

    monkeypatch.setattr(pipeline, "_verify_calendar_binding", destination_check)

    assert pipeline.run_pipeline(
        cfg, since="2030-01-01T00:00:00Z", output_path=output,
        confirm_scope=True, scope_verifier=_confirmed,
        owner_os_account="synthetic-os-owner",
    ) == 3
    assert '"id": "evt1"' in capsys.readouterr().out
    assert output.exists() and output.read_text(encoding="utf-8") == ""


def test_stdout_destination_discards_revoked_connector_only(
    monkeypatch, capsys,
):
    cfg = _selected_calendar_cfg()

    class Handler:
        def prepare_confirmed_session(self, *_args):
            return object()

        def fetch_confirmed(self, **_kwargs):
            yield _cal(1)

    monkeypatch.setattr(pipeline, "_load_handler", lambda _: Handler())
    monkeypatch.setattr(
        pipeline, "load_auth_context",
        lambda _: {"account_identity": "synthetic-owner@example.invalid"},
    )
    checks = iter([None, None, PermissionError("binding revoked before stdout")])

    def destination_check(*_args, **_kwargs):
        result = next(checks)
        if isinstance(result, Exception):
            raise result

    monkeypatch.setattr(pipeline, "_verify_calendar_binding", destination_check)

    assert pipeline.run_pipeline(
        cfg, since="2030-01-01T00:00:00Z", confirm_scope=True,
        scope_verifier=_confirmed, owner_os_account="synthetic-os-owner",
    ) == 3
    captured = capsys.readouterr()
    assert '"id": "evt1"' not in captured.out
    assert "binding revoked before stdout" in captured.err


def test_t65_fetch_single_requires_fresh_confirmation_before_auth(monkeypatch):
    cfg = _selected_calendar_cfg()
    auth = MagicMock(side_effect=AssertionError("auth reached"))
    monkeypatch.setattr(pipeline, "load_auth_context", auth)

    lines, _elapsed, error = pipeline.fetch_single(
        "google_calendar", cfg,
    )

    assert lines == [] and error == "calendar_confirmation_missing"
    auth.assert_not_called()


def test_t65_fetch_single_rejects_provider_identity_failure(monkeypatch):
    cfg = _selected_calendar_cfg()

    class Handler(_Handler):
        def prepare_confirmed_session(self, *_args):
            raise PermissionError("provider identity proof failed")

    monkeypatch.setattr(pipeline, "_load_handler", lambda _: Handler([]))
    monkeypatch.setattr(pipeline, "load_auth_context", lambda *_args: {})

    lines, _elapsed, error = pipeline.fetch_single(
        "google_calendar", cfg, scope_verifier=_confirmed,
        owner_os_account="synthetic-os-owner",
    )

    assert lines == [] and "provider identity proof failed" in error


def test_t65_binding_rechecked_after_probe_and_before_events_fetch():
    cfg = _selected_calendar_cfg()["connectors"]["google_calendar"]
    grant = pipeline.confirm_calendar_scope(
        cfg, since="2030-01-01T00:00:00Z",
        owner_os_account="synthetic-os-owner", verifier=_confirmed,
    )
    events = []
    checks = iter([None, None, None])
    order = []

    class Handler:
        def prepare_confirmed_session(self, *_args):
            order.append("probe")
            return object()

        def fetch_confirmed(self, **_kwargs):
            order.append("fetch")
            events.append("fetch")
            yield _cal(1)

    def binding_check():
        order.append("check")
        result = next(checks)
        if isinstance(result, Exception):
            raise result

    pipeline._fetch_one(
        "google_calendar", Handler(), {}, cfg["fetch"], {},
        since=grant.request.window_start, scope_request=grant.request,
        scope_grant=grant, binding_check=binding_check,
    )
    assert events == ["fetch"]
    assert order == ["check", "probe", "check", "fetch", "check"]


def test_binding_revoked_after_probe_prevents_events_fetch():
    cfg = _selected_calendar_cfg()["connectors"]["google_calendar"]
    grant = pipeline.confirm_calendar_scope(
        cfg, since="2030-01-01T00:00:00Z",
        owner_os_account="synthetic-os-owner", verifier=_confirmed,
    )
    events = MagicMock(side_effect=AssertionError("events reached"))
    calls = iter([None, PermissionError("binding revoked")])

    class Handler:
        def prepare_confirmed_session(self, *_args):
            return object()

        def fetch_confirmed(self, **_kwargs):
            events()
            yield _cal(1)

    def binding_check():
        result = next(calls)
        if isinstance(result, Exception):
            raise result

    result = pipeline._fetch_one(
        "google_calendar", Handler(), {}, cfg["fetch"], {},
        since=grant.request.window_start, scope_request=grant.request,
        scope_grant=grant, binding_check=binding_check,
    )
    assert result[1] == [] and "binding revoked" in result[3]
    events.assert_not_called()


def test_sole_held_connector_replaces_snapshot_with_held_status(
    tmp_path, monkeypatch,
):
    cfg = _selected_calendar_cfg()
    output = tmp_path / "pipeline_output.jsonl"
    output.write_text('{"id":"old-revoked"}\n', encoding="utf-8")

    class Handler:
        def prepare_confirmed_session(self, *_args):
            return object()

        def fetch_confirmed(self, **_kwargs):
            yield _cal(1)

    monkeypatch.setattr(pipeline, "_load_handler", lambda _: Handler())
    monkeypatch.setattr(pipeline, "load_auth_context", lambda *_args: {})
    checks = iter([
        None, None, None, PermissionError("revoked"),
    ])

    def destination_check(*_args, **_kwargs):
        current = next(checks)
        if isinstance(current, Exception):
            raise current

    monkeypatch.setattr(pipeline, "_verify_calendar_binding", destination_check)
    monkeypatch.setattr(pipeline.os, "chmod", MagicMock(side_effect=OSError))

    pipeline.run_pipeline(
        cfg, since="2030-01-01T00:00:00Z", output_path=output,
        confirm_scope=True, scope_verifier=_confirmed,
        owner_os_account="synthetic-os-owner",
    )

    assert output.read_text(encoding="utf-8") == ""
    meta = json.loads(output.with_name(output.name + ".meta.json").read_text(encoding="utf-8"))
    assert meta["status"] == "held" and meta["record_count"] == 0


def test_preworker_calendar_hold_invalidates_prior_snapshot(
    tmp_path, monkeypatch,
):
    cfg = _selected_calendar_cfg()
    output = tmp_path / "pipeline_output.jsonl"
    output.write_text('{"id":"revoked-before-worker"}\n', encoding="utf-8")
    probe = MagicMock(side_effect=AssertionError("worker reached"))
    monkeypatch.setattr(pipeline, "_load_handler", probe)

    result = pipeline.run_pipeline(
        cfg, since="2030-01-01T00:00:00Z", output_path=output,
        confirm_scope=False,
        owner_os_account="synthetic-os-owner",
    )

    assert result == 3
    probe.assert_not_called()
    assert output.read_text(encoding="utf-8") == ""
    meta = json.loads(output.with_name(output.name + ".meta.json").read_text(encoding="utf-8"))
    assert meta["status"] == "held" and meta["record_count"] == 0


def test_preworker_snapshot_failure_is_reported_without_reuse(
    tmp_path, monkeypatch, capsys,
):
    cfg = _selected_calendar_cfg()
    output = tmp_path / "pipeline_output.jsonl"
    output.write_text('{"id":"old"}\n', encoding="utf-8")
    monkeypatch.setattr(
        pipeline, "_write_pipeline_snapshot",
        MagicMock(side_effect=OSError("synthetic write failure")),
    )

    result = pipeline.run_pipeline(
        cfg, since="2030-01-01T00:00:00Z", output_path=output,
        confirm_scope=False, owner_os_account="synthetic-os-owner",
    )

    from action_orchestrator import _load_emails

    assert result == 3
    assert "snapshot publication failed" in capsys.readouterr().err
    assert _load_emails(output) is None


def test_quarantine_failure_still_returns_nonzero_and_hides_old_records(
    tmp_path, monkeypatch, capsys,
):
    cfg = _selected_calendar_cfg()
    output = tmp_path / "pipeline_output.jsonl"
    output.write_text('{"id":"old"}\n', encoding="utf-8")
    monkeypatch.setattr(
        pipeline, "_write_pipeline_snapshot",
        MagicMock(side_effect=OSError("synthetic write failure")),
    )

    def failed_after_quarantine(path, *_claim):
        pipeline.os.replace(path, path.with_suffix(f"{path.suffix}.held"))
        raise OSError("synthetic metadata failure")

    monkeypatch.setattr(
        pipeline, "_quarantine_pipeline_snapshot", failed_after_quarantine
    )

    result = pipeline.run_pipeline(
        cfg, since="2030-01-01T00:00:00Z", output_path=output,
        confirm_scope=False, owner_os_account="synthetic-os-owner",
    )

    from action_orchestrator import _load_emails

    assert result == 3
    assert _load_emails(output) is None
    assert "snapshot quarantine failed" in capsys.readouterr().err


def test_all_invalidation_writes_fail_and_all_snapshot_consumers_hold(
    tmp_path, monkeypatch, capsys,
):
    import action_orchestrator
    import calendar_writer
    import email_classifier

    cfg = _selected_calendar_cfg()
    output = tmp_path / "pipeline_output.jsonl"
    output.write_text(
        '{"id":"old","subject":"stale","source":"google_calendar"}\n',
        encoding="utf-8",
    )
    monkeypatch.setattr(
        pipeline, "_write_pipeline_snapshot",
        MagicMock(side_effect=OSError("snapshot write failed")),
    )
    monkeypatch.setattr(
        pipeline, "_quarantine_pipeline_snapshot",
        MagicMock(side_effect=OSError("quarantine failed")),
    )

    result = pipeline.run_pipeline(
        cfg, since="2030-01-01T00:00:00Z", output_path=output,
        confirm_scope=False, owner_os_account="synthetic-os-owner",
    )
    assert result == 3
    assert output.exists()
    assert action_orchestrator._load_emails(output) is None
    assert calendar_writer.run(input_path=output) == 1
    assert email_classifier.main(["--input", str(output)]) == 1
    assert capsys.readouterr().out == ""


def test_pending_marker_failure_blocks_fetch_and_revocation_read(
    tmp_path, monkeypatch,
):
    from lib import local_paths

    old_config = _selected_calendar_cfg()
    revoked_config = copy.deepcopy(old_config)
    revoked_config["connectors"]["google_calendar"]["enabled"] = False
    monkeypatch.setenv("ARTHA_LOCAL_DIR", str(tmp_path / "local"))
    output = tmp_path / "pipeline_output.jsonl"
    store = cc.CoverageStore()
    store.publish_current_run_id("old-run")
    store.record(
        cc.ConnectorRun(
            "google_calendar",
            1,
            0,
            [],
            None,
            [cc.ScopeResult("calendar-owner", "complete", records=1)],
            elapsed=0.0,
            window_start="2030-01-01T00:00:00Z", window_end="2030-01-02T00:00:00Z",
            scope_revision="scope",
        ),
        run_id="old-run",
    )
    publication = pipeline._write_pipeline_snapshot(
        output,
        ['{"id":"old","source":"google_calendar"}'],
        "complete",
        authorization_config=old_config,
        authorization_digest=_freeze_connector_policy(old_config),
        connector_status={"google_calendar": "complete"},
        record_connectors=["google_calendar"],
        destination_intervals=_snapshot_intervals(output, "google_calendar", "old-run"),
        run_id="old-run",
        attempt=1,
    )
    store.bind_run_snapshot(
        ["google_calendar"],
        run_id="old-run",
        attempt=1,
        descriptor_sha256=publication["jsonl_sha256"],
    )
    assert local_paths.read_pipeline_snapshot(
        output,
        authorization_config=old_config,
        current_run_id="old-run",
    ) == [{"id": "old", "source": "google_calendar"}]
    fetch = MagicMock(side_effect=AssertionError("fetch reached"))
    monkeypatch.setattr(pipeline, "_load_handler", fetch)
    monkeypatch.setattr(
        pipeline, "_mark_pipeline_snapshot_pending",
        MagicMock(side_effect=OSError("pending write failed")),
    )

    result = pipeline.run_pipeline(
        revoked_config,
        since="2030-01-01T00:00:00Z",
        output_path=output,
        confirm_scope=True,
        scope_verifier=_confirmed,
        owner_os_account="synthetic-os-owner",
    )

    assert result == 3
    fetch.assert_not_called()
    assert local_paths.read_pipeline_snapshot(
        output, authorization_config=revoked_config
    ) is None


def test_consent_withdrawal_without_yaml_invalidates_snapshot(
    tmp_path, monkeypatch,
):
    from lib import local_paths

    consent = tmp_path / "consent.json"
    consent.write_text('{"granted":true}', encoding="utf-8")
    cfg = _selected_calendar_cfg()
    cfg["authorization_sources"] = {"calendar_consent": str(consent)}
    _install_connector_policy(cfg)
    output = tmp_path / "pipeline_output.jsonl"
    publish_snapshot(
        output, ['{"id":"old","source":"alternate-calendar"}'], config=cfg,
        connector_status={"google_calendar": "complete"},
        record_connectors=["google_calendar"], bind=True,
    )
    assert local_paths.read_pipeline_snapshot(
        output, authorization_config=cfg, current_run_id="run",
    ) == [{"id": "old", "source": "alternate-calendar"}]
    consent.write_text('{"granted":false}', encoding="utf-8")
    fetch = MagicMock(side_effect=AssertionError("fetch reached"))
    monkeypatch.setattr(pipeline, "_load_handler", fetch)
    monkeypatch.setattr(
        pipeline, "_mark_pipeline_snapshot_pending",
        MagicMock(side_effect=OSError("pending write failed")),
    )

    result = pipeline.run_pipeline(
        cfg, since="2030-01-01T00:00:00Z", output_path=output,
        confirm_scope=True, scope_verifier=_confirmed,
        owner_os_account="synthetic-os-owner",
    )

    assert result == 3
    fetch.assert_not_called()
    assert local_paths.read_pipeline_snapshot(
        output, authorization_config=cfg
    ) is None


def test_pipeline_revoked_authorization_source_holds_before_fetch(
    tmp_path, monkeypatch,
):
    cfg = _selected_calendar_cfg()
    cfg["authorization_sources"] = {"calendar_consent": {"granted": False}}
    _install_connector_policy(cfg)
    fetch = MagicMock(side_effect=AssertionError("fetch reached"))
    monkeypatch.setattr(pipeline, "_load_handler", fetch)
    monkeypatch.setattr(
        pipeline, "_mark_pipeline_snapshot_pending",
        lambda *_args, **_kwargs: None,
    )

    result = pipeline.run_pipeline(
        cfg, since="2030-01-01T00:00:00Z",
        output_path=tmp_path / "pipeline_output.jsonl",
        confirm_scope=True, scope_verifier=_confirmed,
        owner_os_account="synthetic-os-owner",
    )

    assert result == 3
    fetch.assert_not_called()


def test_consent_revoked_after_fetch_publishes_invalidated_snapshot(
    tmp_path, monkeypatch,
):
    from lib import local_paths

    consent = tmp_path / "consent.json"
    consent.write_text('{"granted":true}', encoding="utf-8")
    cfg = _selected_calendar_cfg()
    cfg["authorization_sources"] = {"calendar_consent": str(consent)}
    _install_connector_policy(cfg)
    output = tmp_path / "pipeline_output.jsonl"

    class Handler(_Handler):
        def fetch_confirmed(self, **_kwargs):
            consent.write_text('{"granted":false}', encoding="utf-8")
            yield _cal(1)

    monkeypatch.setattr(pipeline, "_load_handler", lambda _: Handler([]))
    monkeypatch.setattr(pipeline, "load_auth_context", lambda *_args: {})

    result = pipeline.run_pipeline(
        cfg, since="2030-01-01T00:00:00Z", output_path=output,
        confirm_scope=True, scope_verifier=_confirmed,
        owner_os_account="synthetic-os-owner",
    )

    assert result == 3
    assert output.read_text(encoding="utf-8") == ""
    meta = json.loads(output.with_name(output.name + ".meta.json").read_text(encoding="utf-8"))
    assert meta["status"] == "invalidated"
    assert local_paths.read_pipeline_snapshot(
        output, authorization_config=cfg
    ) is None


@pytest.mark.parametrize("with_output", [False, True])
def test_revocation_before_stdout_exposes_no_records(
    tmp_path, monkeypatch, capsys, with_output,
):
    from lib import local_paths

    consent = tmp_path / "consent.json"
    consent.write_text('{"granted":true}', encoding="utf-8")
    cfg = _selected_calendar_cfg()
    cfg["authorization_sources"] = {"calendar_consent": str(consent)}
    _install_connector_policy(cfg)
    output = tmp_path / "pipeline_output.jsonl" if with_output else None

    class Handler(_Handler):
        def fetch_confirmed(self, **_kwargs):
            yield _cal(1)

    monkeypatch.setattr(pipeline, "_load_handler", lambda _: Handler([]))
    monkeypatch.setattr(pipeline, "load_auth_context", lambda *_args: {})

    def classify(lines, **_kwargs):
        consent.write_text('{"granted":false}', encoding="utf-8")
        return lines

    monkeypatch.setattr(pipeline, "_classify_email_lines", classify)

    result = pipeline.run_pipeline(
        cfg, since="2030-01-01T00:00:00Z", output_path=output,
        confirm_scope=True, scope_verifier=_confirmed,
        owner_os_account="synthetic-os-owner",
    )

    captured = capsys.readouterr()
    assert result == 3
    assert '"id": "evt1"' not in captured.out
    if output is not None:
        meta = json.loads(output.with_name(output.name + ".meta.json").read_text())
        assert meta["status"] == "invalidated"
        assert local_paths.read_pipeline_snapshot(
            output, authorization_config=cfg
        ) is None


def test_registry_repoint_revokes_before_stdout(monkeypatch, capsys):
    cfg = _selected_calendar_cfg()
    revoked = copy.deepcopy(cfg)
    revoked["authorization_sources"] = {
        "calendar_consent": {"granted": False}
    }

    class Handler(_Handler):
        def fetch_confirmed(self, **_kwargs):
            _install_connector_policy(revoked)
            yield _cal(1)

    monkeypatch.setattr(pipeline, "_load_handler", lambda _: Handler([]))
    monkeypatch.setattr(pipeline, "load_auth_context", lambda *_args: {})
    _install_connector_policy(cfg)

    result = pipeline.run_pipeline(
        cfg, since="2030-01-01T00:00:00Z",
        confirm_scope=True, scope_verifier=_confirmed,
        owner_os_account="synthetic-os-owner",
    )

    assert result == 3
    assert '"id": "evt1"' not in capsys.readouterr().out


def test_authorization_recheck_falls_closed_without_test_policy(
    monkeypatch,
):
    monkeypatch.setattr(pipeline, "_ALLOW_IN_MEMORY_POLICY", False)
    monkeypatch.delenv("PYTEST_CURRENT_TEST", raising=False)
    monkeypatch.setattr(
        pipeline, "load_connectors_config",
        MagicMock(side_effect=ValueError("registry unavailable")),
    )

    assert pipeline._authorization_still_valid({}, "frozen") is False


def test_authorization_recheck_never_uses_startup_policy(monkeypatch):
    cfg = _selected_calendar_cfg()
    from lib.local_paths import pipeline_authorization_digest
    frozen = pipeline_authorization_digest(cfg)
    monkeypatch.setattr(pipeline, "_ALLOW_IN_MEMORY_POLICY", False)
    monkeypatch.setenv("PYTEST_CURRENT_TEST", "synthetic")
    monkeypatch.setattr(
        pipeline, "load_connectors_config",
        MagicMock(side_effect=ValueError("registry unavailable")),
    )

    assert pipeline._authorization_still_valid(cfg, frozen) is False


def test_revocation_after_staging_leaves_old_snapshot_untouched(
    tmp_path, monkeypatch,
):
    cfg = {
        "connectors": {"gmail": {"enabled": True}},
        "authorization_sources": {"consent": {"granted": True}},
    }
    monkeypatch.setenv("ARTHA_LOCAL_DIR", str(tmp_path))
    _install_connector_policy(cfg)
    cc.CoverageStore().publish_current_run_id("run")
    frozen = pipeline._mark_pipeline_snapshot_pending(
        tmp_path / "pipeline_output.jsonl", cfg, "run", 1
    )
    output = tmp_path / "pipeline_output.jsonl"
    output.write_text('{"id":"old"}\n', encoding="utf-8")
    revoked = copy.deepcopy(cfg)
    revoked["authorization_sources"]["consent"]["granted"] = False
    real_fence = cc._coverage_publication_fence
    fence_count = 0

    @contextmanager
    def revoke_at_final_fence(path):
        nonlocal fence_count
        with real_fence(path):
            fence_count += 1
            if fence_count == 2:
                _install_connector_policy(revoked)
            yield

    monkeypatch.setattr(cc, "_coverage_publication_fence", revoke_at_final_fence)

    pipeline._write_pipeline_snapshot(
        output,
        [json.dumps({"id": "new", "source": "alias"})],
        "complete",
        authorization_config=cfg,
        authorization_digest=frozen,
        connector_status={"gmail": "complete"},
        record_connectors=["gmail"],
        run_id="run",
        attempt=1,
    )

    assert output.read_text(encoding="utf-8") == '{"id":"old"}\n'
    meta = json.loads(output.with_name(output.name + ".meta.json").read_text())
    assert meta["status"] == "invalidated"
    assert not output.with_suffix(".jsonl.pending").exists()
    assert fence_count == 2


def test_publishable_snapshot_without_frozen_digest_is_invalidated(
    tmp_path, monkeypatch,
):
    cfg = {
        "connectors": {"gmail": {"enabled": True}},
        "authorization_sources": {"consent": {"granted": True}},
    }
    _install_connector_policy(cfg)
    output = tmp_path / "pipeline_output.jsonl"

    pipeline._write_pipeline_snapshot(
        output,
        [json.dumps({"id": "new", "source": "gmail"})],
        "complete",
        authorization_config=cfg,
        connector_status={"gmail": "complete"},
        record_connectors=["gmail"],
    )

    meta = json.loads(output.with_name(output.name + ".meta.json").read_text())
    assert meta["status"] == "invalidated"
    assert not output.exists()


def test_recheck_exception_invalidates_and_cleans_staging(
    tmp_path, monkeypatch,
):
    cfg = {
        "connectors": {"gmail": {"enabled": True}},
        "authorization_sources": {"consent": {"granted": True}},
    }
    monkeypatch.setenv("ARTHA_LOCAL_DIR", str(tmp_path))
    cc.CoverageStore().publish_current_run_id("run")
    frozen = pipeline._mark_pipeline_snapshot_pending(
        tmp_path / "pipeline_output.jsonl", cfg, "run", 1
    )
    output = tmp_path / "pipeline_output.jsonl"
    output.write_text('{"id":"old"}\n', encoding="utf-8")
    monkeypatch.setattr(
        pipeline, "_authorization_still_valid",
        MagicMock(side_effect=TypeError("synthetic YAML date")),
    )

    pipeline._write_pipeline_snapshot(
        output,
        [json.dumps({"id": "new", "source": "alias"})],
        "complete",
        authorization_config=cfg,
        authorization_digest=frozen,
        connector_status={"gmail": "complete"},
        record_connectors=["gmail"],
        run_id="run",
        attempt=1,
    )

    assert output.read_text(encoding="utf-8") == '{"id":"old"}\n'
    meta = json.loads(output.with_name(output.name + ".meta.json").read_text())
    assert meta["status"] == "invalidated"
    assert not output.with_suffix(".jsonl.pending").exists()


def test_revocation_between_stdout_records_stops_further_exposure(
    monkeypatch, capsys,
):
    cfg = _selected_calendar_cfg()

    class Handler(_Handler):
        def fetch_confirmed(self, **_kwargs):
            yield _cal(1)
            yield _cal(2)

    monkeypatch.setattr(pipeline, "_load_handler", lambda _: Handler([]))
    monkeypatch.setattr(pipeline, "load_auth_context", lambda *_args: {})
    checks = iter([True, True, False])
    monkeypatch.setattr(
        pipeline, "_authorization_still_valid",
        lambda *_args: next(checks, False),
    )

    result = pipeline.run_pipeline(
        cfg, since="2030-01-01T00:00:00Z",
        confirm_scope=True, scope_verifier=_confirmed,
        owner_os_account="synthetic-os-owner",
    )

    captured = capsys.readouterr()
    assert result == 3
    assert '"id": "evt1"' in captured.out
    assert '"id": "evt2"' not in captured.out


def test_snapshot_complete_write_rechecks_frozen_authorization(
    tmp_path, monkeypatch,
):
    import lib.state_writer as state_writer
    from lib import local_paths

    cfg = {
        "connectors": {"gmail": {"enabled": True}},
        "authorization_sources": {"consent": {"granted": True}},
    }
    frozen = local_paths.pipeline_authorization_digest(cfg)
    checks = iter([False])
    monkeypatch.setattr(
        pipeline, "_authorization_still_valid",
        lambda *_args: next(checks, False),
    )
    original = state_writer.write_atomic
    monkeypatch.setattr(state_writer, "write_atomic", original)
    output = tmp_path / "pipeline_output.jsonl"

    pipeline._write_pipeline_snapshot(
        output,
        [json.dumps({"id": "mail", "source": "alias"})],
        "complete",
        authorization_config=cfg,
        authorization_digest=frozen,
        connector_status={"gmail": "complete"},
        record_connectors=["gmail"],
    )

    meta = json.loads(output.with_name(output.name + ".meta.json").read_text())
    assert meta["status"] == "invalidated"
    from lib.local_paths import read_pipeline_snapshot
    assert read_pipeline_snapshot(output, authorization_config=cfg) is None
    assert not output.exists()


def test_calendar_reconciliation_exercises_real_revision_branches():
    import calendar_writer

    key = b"synthetic-calendar-key"
    original = {
        "id": "event-1",
        "source": "google_calendar",
        "account": "synthetic@example.invalid",
        "calendar_id": "calendar-1",
        "title": "Original title",
        "summary": "ignored summary",
        "start": "2030-01-01T10:00:00Z",
        "end": "2030-01-01T11:00:00Z",
        "version": "2030-01-01T08:00:00Z",
        "status": "confirmed",
        "all_day": False,
    }
    first, degraded = calendar_writer.reconcile_records(
        calendar_writer._fresh_skeleton(), [original], key
    )
    assert degraded == 0 and "Original title" in first
    repeated, degraded = calendar_writer.reconcile_records(first, [original], key)
    assert repeated == first and degraded == 0

    annotated = first.replace(
        "<!-- artha-calendar:generated:end -->",
        "<!-- artha-calendar:generated:end -->\n  - Owner note\n",
        1,
    )
    updated = {
        **original,
        "title": "Updated title",
        "version": "2030-01-01T09:00:00Z",
    }
    second, degraded = calendar_writer.reconcile_records(
        annotated, [updated], key
    )
    assert degraded == 0
    assert "Updated title" in second and "Owner note" in second
    cancelled = {
        **updated,
        "status": "cancelled",
        "version": "2030-01-01T10:00:00Z",
    }
    tombstoned, degraded = calendar_writer.reconcile_records(
        second, [cancelled], key
    )
    assert degraded == 0 and "artha-calendar:cancelled" in tombstoned
    unchanged, degraded = calendar_writer.reconcile_records(
        tombstoned, [cancelled], key
    )
    assert unchanged == tombstoned and degraded == 0

    restored = {
        **cancelled,
        "status": "confirmed",
        "version": "2030-01-01T11:00:00Z",
    }
    restored_text, degraded = calendar_writer.reconcile_records(
        tombstoned, [restored], key
    )
    assert degraded == 0 and "Updated title" in restored_text

    with pytest.raises(calendar_writer.ReconciliationError, match="incomparable"):
        calendar_writer.reconcile_records(
            second,
            [{**updated, "title": "Conflicting title"}],
            key,
        )
    with pytest.raises(calendar_writer.ReconciliationError, match="unknown"):
        calendar_writer.reconcile_records(
            "<!-- artha-calendar:managed -->",
            [original],
            key,
        )
    duplicate = first + first[first.index("<!-- artha-calendar:managed"):]
    with pytest.raises(calendar_writer.ReconciliationError, match="identity"):
        calendar_writer.reconcile_records(duplicate, [original], key)


def test_calendar_projection_validates_event_shapes():
    import calendar_writer

    key = b"synthetic-calendar-key"
    base = {
        "id": "event",
        "source": "google_calendar",
        "account": "owner",
        "calendar_id": "primary",
        "title": "Event",
        "start": "2030-01-01",
        "end": "2030-01-02",
        "all_day": True,
        "version": "opaque-version",
        "status": "confirmed",
    }
    rendered, degraded = calendar_writer.reconcile_records(
        calendar_writer._fresh_skeleton(), [base], key
    )
    assert degraded == 0 and "2030-01-02" in rendered
    for defect in (
        {"title": ""},
        {"end": "2030-01-01"},
        {"start": "2030-01-01T10:00:00", "end": "2030-01-01T11:00:00Z",
         "all_day": False},
    ):
        with pytest.raises(calendar_writer.ReconciliationError):
            calendar_writer.reconcile_records(
                calendar_writer._fresh_skeleton(),
                [{**base, **defect}],
                key,
            )


def test_complete_snapshot_remains_readable_by_every_consumer(
    tmp_path, monkeypatch, capsys,
):
    import action_orchestrator
    import calendar_writer
    import email_classifier

    output = tmp_path / "pipeline_output.jsonl"
    from lib.local_paths import pipeline_snapshot_meta_path
    monkeypatch.setenv("ARTHA_LOCAL_DIR", str(tmp_path))
    publish_snapshot(output, ['{"id":"valid","subject":"current","source":"gmail"}'],
                     connector_status={"gmail": "complete"}, record_connectors=["gmail"])
    from lib.connector_coverage import CoverageStore
    snapshot_meta = json.loads(pipeline_snapshot_meta_path(output).read_text())
    _bind_snapshot_fixture(CoverageStore(), snapshot_meta, ["gmail"])
    assert action_orchestrator._load_emails(
        output, current_run_id="run"
    )[0]["id"] == "valid"
    assert calendar_writer.run(input_path=output) == 0
    assert email_classifier.main(["--input", str(output)]) == 0
    captured = capsys.readouterr()
    assert json.loads(captured.out)["id"] == "valid"
    assert "No pipeline records" in captured.err


def test_real_empty_publication_consumes_descriptor_before_refusal(
    tmp_path, monkeypatch, capsys,
):
    import calendar_writer
    from lib.local_paths import (
        pipeline_snapshot_meta_path,
        pipeline_snapshot_was_refused,
        read_pipeline_snapshot,
    )

    local = tmp_path / "local"
    output = local / "pipeline_output.jsonl"
    monkeypatch.setenv("ARTHA_LOCAL_DIR", str(local))
    cfg = _selected_calendar_cfg()
    store = cc.CoverageStore()
    store.publish_current_run_id("empty-run")
    store.record(
        cc.ConnectorRun(
            "google_calendar",
            0,
            0,
            [],
            None,
            [cc.ScopeResult("calendar-owner", "complete", records=0)],
            elapsed=0.0,
            window_start="2030-01-01T00:00:00Z",
            window_end="2030-01-02T00:00:00Z",
            scope_revision="scope",
            coverage_gap="no prior verified coverage",
            full_listings={"calendar-owner": ("2030-01-01T00:00:00Z", "2030-01-02T00:00:00Z")},
        ),
        run_id="empty-run",
    )
    publication = pipeline._write_pipeline_snapshot(
        output,
        [],
        "complete",
        authorization_config=cfg,
        authorization_digest=_freeze_connector_policy(cfg),
        connector_status={"google_calendar": "complete"},
        record_connectors=[],
        destination_intervals=[{
            "connector": "google_calendar",
            "run_id": "empty-run",
            "installation": str(local.resolve()),
            "window_start": "2030-01-01T00:00:00Z",
            "window_end": "2030-01-02T00:00:00Z",
            "scope_revision": "scope",
        }],
        run_id="empty-run",
        attempt=1,
    )
    store.bind_run_snapshot(
        ["google_calendar"],
        run_id="empty-run",
        attempt=1,
        descriptor_sha256=publication["jsonl_sha256"],
    )

    descriptor = pipeline_snapshot_meta_path(output)
    assert descriptor == output.with_name(output.name + ".meta.json")
    assert not output.with_suffix(".meta.json").exists()
    assert read_pipeline_snapshot(
        output, authorization_config=cfg, current_run_id="empty-run"
    ) == []
    assert not pipeline_snapshot_was_refused(output)
    assert calendar_writer.run(input_path=output) == 0

    receipt = json.loads(store.destination_receipts_path("empty-run").read_text())
    assert receipt["calendar_writer"]["disposition"] == "applied"
    descriptor_bytes = descriptor.read_bytes()
    descriptor.unlink()
    assert read_pipeline_snapshot(
        output, authorization_config=cfg, current_run_id="empty-run"
    ) == []
    assert pipeline_snapshot_was_refused(output)
    assert calendar_writer.run(input_path=output) == 3
    descriptor.write_bytes(descriptor_bytes)
    output.write_bytes(b"\xff")
    assert read_pipeline_snapshot(
        output, authorization_config=cfg, current_run_id="empty-run"
    ) == []
    assert pipeline_snapshot_was_refused(output)
    assert calendar_writer.run(input_path=output) == 1
    assert "No pipeline records" in capsys.readouterr().err


def test_empty_calendar_occupancy_snapshot_does_not_record_all_clear(
    tmp_path, monkeypatch,
):
    import calendar_writer

    local = tmp_path / "local"
    output = local / "pipeline_output.jsonl"
    monkeypatch.setenv("ARTHA_LOCAL_DIR", str(local))
    cfg = _selected_calendar_cfg()
    store = cc.CoverageStore()
    store.publish_current_run_id("occupancy-run")
    store.record(
        cc.ConnectorRun(
            "google_calendar",
            0,
            0,
            [],
            None,
            [cc.ScopeResult(
                "calendar-owner", "complete", records=0,
                change_complete=False,
            )],
            elapsed=0.0,
            window_start="2030-01-01T00:00:00Z",
            window_end="2030-01-02T00:00:00Z",
            scope_revision="scope",
            coverage_gap="no prior verified coverage",
        ),
        run_id="occupancy-run",
        attempt=1,
    )
    publication = pipeline._write_pipeline_snapshot(
        output,
        [],
        "qualified",
        authorization_config=cfg,
        authorization_digest=_freeze_connector_policy(cfg),
        connector_status={"google_calendar": "qualified"},
        record_connectors=[],
        destination_intervals=[{
            "connector": "google_calendar",
            "run_id": "occupancy-run",
            "installation": str(local.resolve()),
            "window_start": "2030-01-01T00:00:00Z",
            "window_end": "2030-01-02T00:00:00Z",
            "scope_revision": "scope",
        }],
        run_id="occupancy-run",
        attempt=1,
    )
    store.bind_run_snapshot(
        ["google_calendar"],
        run_id="occupancy-run",
        attempt=1,
        descriptor_sha256=publication["jsonl_sha256"],
    )

    assert calendar_writer.run(input_path=output) == 0
    assert not store.destination_receipts_path("occupancy-run").exists()
    last = store.load()["connectors"]["google_calendar"]["last_run"]
    assert last["coverage_gap"] == "no prior verified coverage"
    assert last["verified_application"] is False


def test_calendar_writer_reads_snapshot_once_after_validation(
    tmp_path, monkeypatch
):
    import calendar_writer
    from lib import local_paths

    output = tmp_path / "pipeline_output.jsonl"
    meta = local_paths.pipeline_snapshot_meta_path(output)
    monkeypatch.setenv("ARTHA_LOCAL_DIR", str(tmp_path))
    publish_snapshot(output, [
        '{"type":"event","title":"Synthetic","start":"2030-01-01",'
        '"end":"2030-01-02","id":"event-1","version":"2030-01-01T00:00:00Z",'
        '"source":"google_calendar","account":"owner@example.invalid",'
        '"calendar_id":"calendar-owner","grant_revision":"grant-1"}',
    ], connector_status={"google_calendar": "complete"},
        record_connectors=["google_calendar"])
    original = local_paths._eligible_snapshot_bytes
    calls = []

    def read_then_mutate(path, **kwargs):
        eligible = original(path, **kwargs)
        calls.append(path)
        output.write_text('{"changed":true}\n', encoding="utf-8")
        return eligible

    monkeypatch.setattr(local_paths, "_eligible_snapshot_bytes", read_then_mutate)
    monkeypatch.setattr(
        calendar_writer, "_read_calendar_versioned",
        lambda: ("# Calendar\n\n## Upcoming Events\n", object()),
    )
    writes = []
    monkeypatch.setattr(
        calendar_writer,
        "_state_write",
        lambda *_args, **_kwargs: writes.append(1) or SimpleNamespace(success=True),
    )
    _bind_snapshot_fixture(
        cc.CoverageStore(),
        json.loads(meta.read_text(encoding="utf-8")),
        ["google_calendar"],
    )

    assert calendar_writer.run(
        input_path=output,
        link_key=b"0123456789abcdef",
        scope_verifier=lambda *_args: True,
    ) == 0
    assert len(calls) == 1
    assert writes == [1]


def test_verified_calendar_publication_reconciles_then_records_no_change(
    tmp_path, monkeypatch,
):
    import calendar_writer
    local = tmp_path / "local"
    output = local / "pipeline_output.jsonl"
    monkeypatch.setenv("ARTHA_LOCAL_DIR", str(local))
    cfg = _selected_calendar_cfg()
    store = cc.CoverageStore()
    store.publish_current_run_id("calendar-run")
    line = json.dumps({
        "id": "event-1",
        "source": "google_calendar",
        "account": "owner@example.invalid",
        "calendar_id": "calendar-owner",
        "grant_revision": "scope",
        "title": "Synthetic",
        "start": "2030-01-01",
        "end": "2030-01-02",
        "version": "2030-01-01T00:00:00Z",
        "status": "confirmed",
        "all_day": True,
    })
    publication = pipeline._write_pipeline_snapshot(
        output,
        [line],
        "qualified",
        authorization_config=cfg,
        authorization_digest=_freeze_connector_policy(cfg),
        connector_status={"google_calendar": "qualified"},
        record_connectors=["google_calendar"],
        destination_intervals=[{
            "connector": "google_calendar",
            "run_id": "calendar-run",
            "installation": str(local.resolve()),
            "window_start": "2030-01-01T00:00:00Z",
            "window_end": "2030-01-02T00:00:00Z",
            "scope_revision": "scope",
        }],
        run_id="calendar-run",
        attempt=1,
    )
    store.record(
        cc.ConnectorRun(
            "google_calendar",
            1,
            0,
            [],
            None,
            [cc.ScopeResult(
                "calendar-owner",
                "complete",
                records=1,
                change_complete=False,
            )],
            elapsed=0.0,
            window_start="2030-01-01T00:00:00Z",
            window_end="2030-01-02T00:00:00Z",
            scope_revision="scope",
        ),
        run_id="calendar-run",
    )
    data = store.load()
    last = data["connectors"]["google_calendar"]["last_run"]
    last["attempt"] = 1
    last["descriptor_sha256"] = publication["jsonl_sha256"]
    store._write(data)
    state = {"body": "# Calendar\n\n## Upcoming Events\n"}
    writes = []
    monkeypatch.setattr(
        calendar_writer,
        "_read_calendar_versioned",
        lambda: (state["body"], object()),
    )

    def write(_path, body, **_kwargs):
        writes.append(body)
        state["body"] = body
        return SimpleNamespace(success=True)

    monkeypatch.setattr(calendar_writer, "_state_write", write)
    options = {
        "input_path": output,
        "link_key": b"0123456789abcdef",
        "scope_verifier": lambda *_args: True,
    }

    assert calendar_writer.run(**options) == 0
    assert writes
    assert calendar_writer.run(**options) == 0
    assert len(writes) == 1
    receipt = json.loads(
        store.destination_receipts_path("calendar-run").read_text()
    )
    assert receipt["calendar_writer"]["disposition"] == "applied"

    output.write_bytes(output.read_bytes() + b" ")
    assert calendar_writer.run(**options) == 1
    assert len(writes) == 1


def test_calendar_writer_accepts_valid_empty_snapshot(tmp_path, monkeypatch, capsys):
    import calendar_writer
    from lib import local_paths

    output = tmp_path / "pipeline_output.jsonl"
    monkeypatch.setenv("ARTHA_LOCAL_DIR", str(tmp_path))
    publish_snapshot(output, [], connector_status={"google_calendar": "complete"},
                     record_connectors=[])
    snapshot_meta = json.loads(
        local_paths.pipeline_snapshot_meta_path(output).read_text(encoding="utf-8")
    )
    _bind_snapshot_fixture(
        cc.CoverageStore(), snapshot_meta, ["google_calendar"],
    )
    monkeypatch.setattr(
        calendar_writer, "_state_write",
        lambda *_args, **_kwargs: pytest.fail("valid empty snapshot wrote state"),
    )

    assert calendar_writer.run(input_path=output) == 0
    assert "No pipeline records" in capsys.readouterr().err


def test_calendar_writer_refuses_malformed_snapshot_record(
    tmp_path, monkeypatch, capsys
):
    import calendar_writer

    output = tmp_path / "pipeline_output.jsonl"
    publish_snapshot(output, ["not-json"], connector_status={"gmail": "complete"},
                     record_connectors=["gmail"])
    monkeypatch.setattr(
        calendar_writer, "_state_write",
        lambda *_args, **_kwargs: pytest.fail("malformed snapshot wrote state"),
    )

    assert calendar_writer.run(input_path=output) == 1
    assert "REFUSED" in capsys.readouterr().err


def test_email_classifier_refuses_malformed_snapshot_record(
    tmp_path, capsys
):
    import email_classifier

    output = tmp_path / "pipeline_output.jsonl"
    publish_snapshot(output, ["null"], connector_status={"gmail": "complete"},
                     record_connectors=["gmail"])

    assert email_classifier.main(["--input", str(output)]) == 1
    assert "REFUSED" in capsys.readouterr().err


def test_pipeline_snapshot_keeps_complete_connectors_when_peer_is_held(
    tmp_path, monkeypatch,
):
    from lib.local_paths import read_pipeline_snapshot

    output = tmp_path / "pipeline_output.jsonl"
    config = {
        "connectors": {
            "gmail": {"enabled": True},
            "google_calendar": {"enabled": True},
        }
    }
    frozen = _freeze_connector_policy(config)
    lines = [
        json.dumps({"id": "mail", "source": "gmail"}),
    ]
    monkeypatch.setenv("ARTHA_LOCAL_DIR", str(tmp_path / "local"))
    cc.CoverageStore().publish_current_run_id("run")
    publication = pipeline._write_pipeline_snapshot(
        output,
        lines,
        "complete",
        authorization_config=config,
        authorization_digest=frozen,
        connector_status={
            "gmail": "complete",
            "google_calendar": "held",
        },
        record_connectors=["gmail"],
        destination_intervals=_snapshot_intervals(output, "gmail"),
        run_id="run",
        attempt=1,
    )
    _bind_snapshot_fixture(cc.CoverageStore(), publication, ["gmail"])
    assert read_pipeline_snapshot(
        output, authorization_config=config, current_run_id="run"
    ) == [{"id": "mail", "source": "gmail"}]


def test_pending_marker_write_failure_is_fatal(tmp_path, monkeypatch):
    import lib.state_writer as state_writer

    monkeypatch.setenv("ARTHA_LOCAL_DIR", str(tmp_path))
    cc.CoverageStore().publish_current_run_id("run")
    monkeypatch.setattr(
        state_writer, "write_atomic",
        lambda *_args, **_kwargs: types.SimpleNamespace(success=False),
    )

    with pytest.raises(OSError, match="pending marker failed"):
        pipeline._mark_pipeline_snapshot_pending(
            tmp_path / "pipeline_output.jsonl", {}, "run", 1
        )


def test_snapshot_consumers_keep_stdin_and_default_paths(
    tmp_path, monkeypatch, capsys,
):
    import calendar_writer
    import email_classifier

    monkeypatch.setenv("ARTHA_LOCAL_DIR", str(tmp_path / "local"))
    from lib.local_paths import pipeline_output_path
    output = pipeline_output_path()
    from lib.local_paths import pipeline_snapshot_meta_path
    publish_snapshot(output, ['{"id":"valid","source":"gmail"}'],
                     connector_status={"gmail": "complete"}, record_connectors=["gmail"])
    class TtyInput(io.StringIO):
        def isatty(self):
            return True
    monkeypatch.setattr(calendar_writer.sys, "stdin", TtyInput())
    assert calendar_writer.run() == 1
    pipeline_snapshot_meta_path(output).write_text("{}", encoding="utf-8")
    assert calendar_writer.run() == 1

    monkeypatch.setattr(email_classifier.sys, "stdin", io.StringIO("bad\n"))
    assert email_classifier.main([]) == 3
    assert "unchecked stdin" in capsys.readouterr().err


def test_calendar_writer_refuses_unchecked_stdin(monkeypatch, capsys):
    import calendar_writer
    monkeypatch.setattr(calendar_writer.sys, "stdin", io.StringIO("{}\n"))
    assert calendar_writer.run() == 1
    assert "unchecked stdin" in capsys.readouterr().err


def test_calendar_writer_no_change_receipt_and_failure(tmp_path, monkeypatch):
    import calendar_writer

    local = tmp_path / "local"
    output = local / "pipeline_output.jsonl"
    monkeypatch.setenv("ARTHA_LOCAL_DIR", str(local))
    store = cc.CoverageStore()
    store.publish_current_run_id("run")
    cfg = _selected_calendar_cfg()
    pipeline._write_pipeline_snapshot(
        output, ['{"id":"mail","source":"gmail"}'], "complete",
        authorization_config=cfg,
        authorization_digest=_freeze_connector_policy(cfg),
        connector_status={"google_calendar": "complete"},
        record_connectors=["google_calendar"],
        destination_intervals=[{
            "connector": "google_calendar",
            "run_id": "run",
            "installation": str(local.resolve()),
            "window_start": "2030-01-01T00:00:00Z",
            "window_end": "2030-01-02T00:00:00Z",
            "scope_revision": "scope",
        }],
        run_id="run",
        attempt=1,
    )
    _bind_snapshot_fixture(
        store,
        json.loads(output.with_name(output.name + ".meta.json").read_text(encoding="utf-8")),
        ["google_calendar"],
    )
    receipt = MagicMock(return_value=False)
    monkeypatch.setattr(
        cc.CoverageStore, "record_destination_receipt", receipt
    )
    assert calendar_writer.run(input_path=output) == 0
    receipt.assert_called_once()
    monkeypatch.setattr(
        cc.CoverageStore, "record_destination_receipt",
        MagicMock(side_effect=OSError("synthetic receipt failure")),
    )
    assert calendar_writer.run(input_path=output) == 3


@pytest.mark.parametrize("has_event", [False, True])
def test_calendar_writer_refuses_missing_snapshot_metadata(
    tmp_path, monkeypatch, has_event,
):
    import calendar_writer

    output = tmp_path / "pipeline_output.jsonl"
    records = [_cal(1)] if has_event else [{"id": "mail", "source": "gmail"}]
    output.write_text(
        "".join(f"{json.dumps(record)}\n" for record in records),
        encoding="utf-8",
    )
    write = MagicMock()
    monkeypatch.setattr(calendar_writer, "_state_write", write)

    assert calendar_writer.run(input_path=output) == 3
    write.assert_not_called()


def test_calendar_writer_legacy_refuses_unverified_scope(
    tmp_path, monkeypatch,
):
    import calendar_writer

    local = tmp_path / "local"
    output = local / "pipeline_output.jsonl"
    monkeypatch.setenv("ARTHA_LOCAL_DIR", str(local))
    cc.CoverageStore().publish_current_run_id("run")
    cfg = _selected_calendar_cfg()
    pipeline._write_pipeline_snapshot(
        output,
        [json.dumps(_cal(1))],
        "complete",
        authorization_config=cfg,
        authorization_digest=_freeze_connector_policy(cfg),
        connector_status={"google_calendar": "complete"},
        record_connectors=["google_calendar"],
        destination_intervals=_snapshot_intervals(output, "google_calendar"),
        run_id="run",
        attempt=1,
    )
    meta_path = output.with_name(output.name + ".meta.json")
    meta = json.loads(meta_path.read_text(encoding="utf-8"))
    from lib.local_paths import pipeline_authorization_digest
    meta["authorization_digest"] = pipeline_authorization_digest()
    meta_path.write_text(json.dumps(meta), encoding="utf-8")
    _bind_snapshot_fixture(
        cc.CoverageStore(), meta, ["google_calendar"],
    )
    write = MagicMock()
    receipt = MagicMock()
    monkeypatch.setattr(
        calendar_writer,
        "_read_calendar_versioned",
        lambda: (calendar_writer._fresh_skeleton(), object()),
    )
    monkeypatch.setattr(calendar_writer, "_state_write", write)
    monkeypatch.setattr(
        cc.CoverageStore, "record_destination_receipt", receipt,
    )

    assert calendar_writer.run(
        input_path=output,
        scope_verifier=lambda *_args: False,
    ) == 1
    write.assert_not_called()
    receipt.assert_not_called()


def test_calendar_writer_legacy_refuses_scope_revoked_before_write(
    tmp_path, monkeypatch,
):
    import calendar_writer

    local = tmp_path / "local"
    output = local / "pipeline_output.jsonl"
    monkeypatch.setenv("ARTHA_LOCAL_DIR", str(local))
    cc.CoverageStore().publish_current_run_id("run")
    cfg = _selected_calendar_cfg()
    pipeline._write_pipeline_snapshot(
        output,
        [json.dumps(_cal(
            1,
            account="synthetic-owner@example.invalid",
            grant_revision="scope",
        ))],
        "complete",
        authorization_config=cfg,
        authorization_digest=_freeze_connector_policy(cfg),
        connector_status={"google_calendar": "complete"},
        record_connectors=["google_calendar"],
        destination_intervals=_snapshot_intervals(output, "google_calendar"),
        run_id="run",
        attempt=1,
    )
    meta_path = output.with_name(output.name + ".meta.json")
    meta = json.loads(meta_path.read_text(encoding="utf-8"))
    from lib.local_paths import pipeline_authorization_digest
    meta["authorization_digest"] = pipeline_authorization_digest()
    meta_path.write_text(json.dumps(meta), encoding="utf-8")
    _bind_snapshot_fixture(
        cc.CoverageStore(), meta, ["google_calendar"],
    )
    answers = iter((True, False))
    write = MagicMock()
    monkeypatch.setattr(
        calendar_writer,
        "_read_calendar_versioned",
        lambda: (calendar_writer._fresh_skeleton(), object()),
    )
    monkeypatch.setattr(calendar_writer, "_state_write", write)

    assert calendar_writer.run(
        input_path=output,
        scope_verifier=lambda *_args: next(answers),
    ) == 1
    write.assert_not_called()


def test_email_classifier_records_bound_destination_receipt(
    tmp_path, monkeypatch, capsys,
):
    import email_classifier

    local = tmp_path / "local"
    output = local / "pipeline_output.jsonl"
    monkeypatch.setenv("ARTHA_LOCAL_DIR", str(local))
    store = cc.CoverageStore()
    store.publish_current_run_id("run")
    cfg = {"connectors": {"gmail": {"enabled": True}}}
    frozen = _freeze_connector_policy(cfg)
    pipeline._write_pipeline_snapshot(
        output,
        [json.dumps({
            "id": "mail", "source": "gmail", "subject": "x",
            "body": "y", "date_iso": "2030-01-01T00:00:00Z",
        })],
        "complete",
        authorization_config=cfg,
        authorization_digest=frozen,
        connector_status={"gmail": "complete"},
        record_connectors=["gmail"],
        destination_intervals=[{
            "connector": "gmail",
            "run_id": "run",
            "installation": str(local.resolve()),
            "window_start": "2030-01-01T00:00:00Z",
            "window_end": "2030-01-02T00:00:00Z",
            "scope_revision": "scope",
        }],
        run_id="run",
        attempt=1,
    )
    meta_path = output.with_name(output.name + ".meta.json")
    meta = json.loads(meta_path.read_text(encoding="utf-8"))
    from lib.local_paths import pipeline_authorization_digest
    meta["authorization_digest"] = pipeline_authorization_digest()
    meta_path.write_text(json.dumps(meta), encoding="utf-8")
    _bind_snapshot_fixture(store, meta, ["gmail"])
    receipt = MagicMock(return_value=False)
    monkeypatch.setattr(
        cc.CoverageStore, "record_destination_receipt", receipt
    )
    assert email_classifier.main(["--input", str(output)]) == 0
    receipt.assert_not_called()
    classified = local / "classified.jsonl"
    assert email_classifier.main([
        "--input", str(output), "--output", str(classified),
    ]) == 0
    receipt.assert_called_once()
    published = receipt.call_args.kwargs["destination_body"]
    assert published == classified.read_bytes()
    monkeypatch.setattr(
        cc.CoverageStore, "record_destination_receipt",
        MagicMock(side_effect=OSError("synthetic receipt failure")),
    )
    assert email_classifier.main([
        "--input", str(output), "--output", str(classified),
    ]) == 3


def test_classifier_readback_swap_refuses_before_receipt(
    tmp_path, monkeypatch, capsys,
):
    import email_classifier
    import lib.state_writer as state_writer

    local = tmp_path / "local"
    output = local / "pipeline_output.jsonl"
    classified = local / "classified.jsonl"
    monkeypatch.setenv("ARTHA_LOCAL_DIR", str(local))
    store = cc.CoverageStore()
    store.publish_current_run_id("run")
    cfg = {"connectors": {"gmail": {"enabled": True}}}
    frozen = _freeze_connector_policy(cfg)
    pipeline._write_pipeline_snapshot(
        output,
        [json.dumps({"id": "mail", "source": "gmail"})],
        "complete",
        authorization_config=cfg,
        authorization_digest=frozen,
        connector_status={"gmail": "complete"},
        record_connectors=["gmail"],
        destination_intervals=[{
            "connector": "gmail",
            "run_id": "run",
            "installation": str(local.resolve()),
            "window_start": "2030-01-01T00:00:00Z",
            "window_end": "2030-01-02T00:00:00Z",
            "scope_revision": "scope",
        }],
        run_id="run",
        attempt=1,
    )
    store.record(
        cc.ConnectorRun(
            "gmail", 1, 0, [], None,
            [cc.ScopeResult("mailbox", "complete", records=1)],
            elapsed=0.0, scope_revision="scope",
            window_start="2030-01-01T00:00:00Z", window_end="2030-01-02T00:00:00Z",
        ),
        run_id="run",
    )
    meta = json.loads(output.with_name(output.name + ".meta.json").read_text())
    from lib.local_paths import pipeline_authorization_digest
    meta["authorization_digest"] = pipeline_authorization_digest()
    output.with_name(output.name + ".meta.json").write_text(json.dumps(meta))
    store.bind_run_snapshot(
        ["gmail"], run_id="run", attempt=1,
        descriptor_sha256=meta["jsonl_sha256"],
    )
    original = state_writer.write_atomic

    def swap(path, content, **kwargs):
        result = original(path, content, **kwargs)
        Path(path).write_bytes(b'{"swapped":true}\n')
        return result

    monkeypatch.setattr(state_writer, "write_atomic", swap)
    receipt = MagicMock()
    monkeypatch.setattr(cc.CoverageStore, "record_destination_receipt", receipt)

    assert email_classifier.main([
        "--input", str(output), "--output", str(classified),
    ]) == 3
    receipt.assert_not_called()
    assert "changed during readback" in capsys.readouterr().err


def _classifier_snapshot(tmp_path, monkeypatch):
    local = tmp_path / "local"
    output = local / "pipeline_output.jsonl"
    monkeypatch.setenv("ARTHA_LOCAL_DIR", str(local))
    store = cc.CoverageStore()
    store.publish_current_run_id("run")
    cfg = {"connectors": {"gmail": {"enabled": True}}}
    frozen = _freeze_connector_policy(cfg)
    pipeline._write_pipeline_snapshot(
        output,
        [json.dumps({"id": "mail", "source": "gmail"})],
        "complete",
        authorization_config=cfg,
        authorization_digest=frozen,
        connector_status={"gmail": "complete"},
        record_connectors=["gmail"],
        destination_intervals=[{
            "connector": "gmail", "run_id": "run",
            "installation": str(local.resolve()),
            "window_start": "2030-01-01T00:00:00Z",
            "window_end": "2030-01-02T00:00:00Z", "scope_revision": "scope",
        }],
        run_id="run", attempt=1,
    )
    store.record(
        cc.ConnectorRun(
            "gmail", 1, 0, [], None,
            [cc.ScopeResult("mailbox", "complete", records=1)],
            elapsed=0.0, scope_revision="scope",
            window_start="2030-01-01T00:00:00Z", window_end="2030-01-02T00:00:00Z",
        ),
        run_id="run",
    )
    meta_path = output.with_name(output.name + ".meta.json")
    meta = json.loads(meta_path.read_text())
    from lib.local_paths import pipeline_authorization_digest
    meta["authorization_digest"] = pipeline_authorization_digest()
    meta_path.write_text(json.dumps(meta))
    store.bind_run_snapshot(
        ["gmail"], run_id="run", attempt=1, descriptor_sha256=meta["jsonl_sha256"],
    )
    return output, local / "classified.jsonl"


@pytest.mark.parametrize("failure,message", [
    ("write", "output publication failed"),
    ("readback", "cannot be verified"),
])
def test_classifier_refuses_unverifiable_output_publication(
    tmp_path, monkeypatch, capsys, failure, message,
):
    import email_classifier
    import lib.state_writer as state_writer

    output, classified = _classifier_snapshot(tmp_path, monkeypatch)
    original = state_writer.write_atomic

    def publish(path, content, **kwargs):
        if failure == "write":
            return SimpleNamespace(success=False)
        result = original(path, content, **kwargs)
        Path(path).unlink()
        Path(path).mkdir()
        return result

    monkeypatch.setattr(state_writer, "write_atomic", publish)
    receipt = MagicMock()
    monkeypatch.setattr(cc.CoverageStore, "record_destination_receipt", receipt)

    assert email_classifier.main([
        "--input", str(output), "--output", str(classified),
    ]) == 3
    receipt.assert_not_called()
    assert message in capsys.readouterr().err


def test_classifier_writes_and_records_its_receipt_under_the_commit_fence(
    tmp_path, monkeypatch,
):
    import email_classifier
    import lib.state_writer as state_writer
    import os

    output, classified = _classifier_snapshot(tmp_path, monkeypatch)
    store = cc.CoverageStore()
    key = os.path.normcase(str(store.path.absolute()))
    original = state_writer.write_atomic
    receipt = cc.CoverageStore.record_destination_receipt
    observed = {}

    def write(path, content, **kwargs):
        observed["write"] = key in cc._FENCE_HELD.keys
        return original(path, content, **kwargs)

    def record(self, *args, **kwargs):
        observed["receipt"] = key in cc._FENCE_HELD.keys
        return receipt(self, *args, **kwargs)

    monkeypatch.setattr(state_writer, "write_atomic", write)
    monkeypatch.setattr(cc.CoverageStore, "record_destination_receipt", record)

    assert email_classifier.main(["--input", str(output), "--output", str(classified)]) == 0
    assert observed == {"write": True, "receipt": True}
    stored = json.loads(store.destination_receipts_path("run").read_text())
    entry = stored["email_classifier"]
    assert entry["destination_revision"] == hashlib.sha256(classified.read_bytes()).hexdigest()
    assert entry["destination_path"] == str(classified.resolve())


def test_receipt_refuses_a_destination_that_differs_from_the_bytes_passed(
    tmp_path, monkeypatch,
):
    import email_classifier

    output, classified = _classifier_snapshot(tmp_path, monkeypatch)
    assert email_classifier.main(["--input", str(output), "--output", str(classified)]) == 0
    from lib.local_paths import read_pipeline_snapshot_evidence

    evidence = read_pipeline_snapshot_evidence(output)
    store = cc.CoverageStore()
    intended = classified.read_bytes()
    classified.write_bytes(b'{"swapped":true}\n')

    with pytest.raises(OSError, match="changed before commit"):
        store.record_destination_receipt(
            "email_classifier", evidence.metadata, snapshot_body=evidence.body,
            destination_body=intended, destination_path=classified,
        )


def test_classifier_stale_attempt_leaves_output_untouched(
    tmp_path, monkeypatch,
):
    import email_classifier

    local = tmp_path / "local"
    output = local / "pipeline_output.jsonl"
    classified = local / "classified.jsonl"
    classified.parent.mkdir(parents=True, exist_ok=True)
    classified.write_text("sentinel", encoding="utf-8")
    monkeypatch.setenv("ARTHA_LOCAL_DIR", str(local))
    store = cc.CoverageStore()
    store.publish_current_run_id("run")
    cfg = {"connectors": {"gmail": {"enabled": True}}}
    frozen = _freeze_connector_policy(cfg)
    publication = pipeline._write_pipeline_snapshot(
        output,
        [json.dumps({
            "id": "mail", "source": "gmail", "subject": "x",
        })],
        "complete",
        authorization_config=cfg,
        authorization_digest=frozen,
        connector_status={"gmail": "complete"},
        record_connectors=["gmail"],
        destination_intervals=_snapshot_intervals(output, "gmail"),
        run_id="run",
        attempt=1,
    )
    store.record(
        cc.ConnectorRun(
            "gmail", 1, 0, [], None,
            [cc.ScopeResult("mailbox", "complete", records=1)],
            elapsed=0.0, scope_revision="scope",
            window_start="2030-01-01T00:00:00Z", window_end="2030-01-02T00:00:00Z",
        ),
        run_id="run",
        attempt=1,
    )
    store.bind_run_snapshot(
        ["gmail"], run_id="run", attempt=1,
        descriptor_sha256=publication["jsonl_sha256"],
    )
    original = email_classifier.classify_records

    def supersede(records):
        original(records)
        assert store.publish_current_run_id(
            "run", attempt=2, expected_claim=("run", 1)
        )

    receipt = MagicMock()
    monkeypatch.setattr(email_classifier, "classify_records", supersede)
    monkeypatch.setattr(cc.CoverageStore, "record_destination_receipt", receipt)

    assert email_classifier.main([
        "--input", str(output), "--output", str(classified),
    ]) == 3
    assert classified.read_text(encoding="utf-8") == "sentinel"
    receipt.assert_not_called()


def test_email_classifier_refuses_snapshot_alias_output(
    tmp_path, monkeypatch, capsys,
):
    import email_classifier
    from lib.local_paths import pipeline_snapshot_meta_path

    local = tmp_path / "local"
    output = local / "pipeline_output.jsonl"
    monkeypatch.setenv("ARTHA_LOCAL_DIR", str(local))
    cc.CoverageStore().publish_current_run_id("run")
    cfg = {"connectors": {"gmail": {"enabled": True}}}
    frozen = _freeze_connector_policy(cfg)
    pipeline._write_pipeline_snapshot(
        output,
        [json.dumps({
            "id": "mail", "source": "gmail", "subject": "x",
        })],
        "complete",
        authorization_config=cfg,
        authorization_digest=frozen,
        connector_status={"gmail": "complete"},
        record_connectors=["gmail"],
        destination_intervals=_snapshot_intervals(output, "gmail"),
        run_id="run",
        attempt=1,
    )
    store = cc.CoverageStore()
    store.record(
        cc.ConnectorRun(
            "gmail", 1, 0, [], None,
            [cc.ScopeResult("mailbox", "complete", records=1)],
            elapsed=0.0, scope_revision="scope",
            window_start="2030-01-01T00:00:00Z", window_end="2030-01-02T00:00:00Z",
        ),
        run_id="run",
    )
    meta = json.loads(pipeline_snapshot_meta_path(output).read_text())
    from lib.local_paths import pipeline_authorization_digest
    meta["authorization_digest"] = pipeline_authorization_digest()
    pipeline_snapshot_meta_path(output).write_text(json.dumps(meta))
    store.bind_run_snapshot(
        ["gmail"],
        run_id="run",
        attempt=1,
        descriptor_sha256=meta["jsonl_sha256"],
    )

    assert email_classifier.main([
        "--input", str(output), "--output", str(output),
    ]) == 3
    assert email_classifier.main([
        "--input", str(output),
        "--output", str(pipeline_snapshot_meta_path(output)),
    ]) == 3
    assert output.read_text(encoding="utf-8")
    assert "aliases snapshot" in capsys.readouterr().err


def test_email_classifier_refuses_missing_snapshot_metadata(tmp_path, monkeypatch):
    import email_classifier

    output = tmp_path / "pipeline_output.jsonl"
    output.write_text("{}\n", encoding="utf-8")
    assert email_classifier.main(["--input", str(output)]) == 3


def test_calendar_writer_receipt_clears_applied_interval(tmp_path, monkeypatch):
    import calendar_writer

    local = tmp_path / "local"
    output = local / "pipeline_output.jsonl"
    monkeypatch.setenv("ARTHA_LOCAL_DIR", str(local))
    cfg = _selected_calendar_cfg()
    line = json.dumps(_cal(
        1,
        account="synthetic-owner@example.invalid",
        grant_revision="scope",
        version="2030-01-01T00:00:00Z",
    ))
    store = cc.CoverageStore()
    store.publish_current_run_id("run")
    pipeline._write_pipeline_snapshot(
        output, [line], "complete",
        authorization_config=cfg,
        authorization_digest=_freeze_connector_policy(cfg),
        connector_status={"google_calendar": "complete"},
        record_connectors=["google_calendar"],
        destination_intervals=[{
            "connector": "google_calendar",
            "run_id": "run",
            "installation": str(local.resolve()),
            "window_start": "2030-01-01T00:00:00Z",
            "window_end": "2030-01-02T00:00:00Z",
            "scope_revision": "scope",
        }],
        run_id="run",
        attempt=1,
    )
    meta_path = output.with_name(output.name + ".meta.json")
    from lib.local_paths import pipeline_authorization_digest
    meta = json.loads(meta_path.read_text(encoding="utf-8"))
    meta["authorization_digest"] = pipeline_authorization_digest()
    meta_path.write_text(json.dumps(meta), encoding="utf-8")
    store.record(
        cc.ConnectorRun(
            "google_calendar",
            1,
            0,
            [],
            None,
            [cc.ScopeResult("scope", "complete", records=1)],
            elapsed=0.0,
            window_start="2030-01-01T00:00:00Z",
            window_end="2030-01-02T00:00:00Z",
            scope_revision="scope",
            coverage_gap=(
                "explicit gap 2030-01-01T00:00:00Z "
                "to 2030-01-02T00:00:00Z"
            ),
        ),
        run_id="run",
    )
    store.bind_run_snapshot(
        ["google_calendar"],
        run_id="run",
        attempt=1,
        descriptor_sha256=meta["jsonl_sha256"],
    )
    monkeypatch.setattr(
        calendar_writer, "_read_calendar_versioned",
        lambda: (calendar_writer._fresh_skeleton(), object()),
    )
    monkeypatch.setattr(
        calendar_writer, "_state_write",
        lambda *_args, **_kwargs: SimpleNamespace(success=True),
    )
    assert calendar_writer.run(
        input_path=output,
        link_key=b"0123456789abcdef",
        scope_verifier=lambda *_args: True,
    ) == 0
    assert store.load()["connectors"]["google_calendar"]["last_run"]["coverage_gap"] == ""


def test_calendar_writer_event_receipt_failure_is_refused(tmp_path, monkeypatch):
    import calendar_writer
    from lib import local_paths
    from lib.local_paths import PipelineSnapshotEvidence

    output = tmp_path / "pipeline_output.jsonl"
    body = (json.dumps(_cal(1)) + "\n").encode()
    output.write_bytes(body)
    evidence = PipelineSnapshotEvidence(
        (_cal(1),),
        body,
        {
            "run_id": "run",
            "destination_receipts": {
                "snapshot": {
                    "intervals": [{"connector": "google_calendar"}],
                },
            },
        },
    )
    monkeypatch.setattr(
        local_paths, "read_pipeline_snapshot_evidence",
        lambda *_a, **_k: evidence,
    )
    monkeypatch.setattr(
        calendar_writer, "_read_calendar_versioned",
        lambda: (calendar_writer._fresh_skeleton(), object()),
    )
    monkeypatch.setattr(
        calendar_writer, "_state_write",
        lambda *_a, **_k: SimpleNamespace(success=True),
    )
    monkeypatch.setattr(
        cc.CoverageStore, "record_destination_receipt",
        MagicMock(side_effect=OSError("synthetic receipt failure")),
    )
    assert calendar_writer.run(input_path=output) == 3


def test_canonical_calendar_path_invalidates_before_worker(
    tmp_path, monkeypatch,
):
    cfg = _selected_calendar_cfg(
        handler="scripts/connectors/google_calendar.py",
    )
    output = tmp_path / "pipeline_output.jsonl"
    output.write_text('{"id":"old-script-path"}\n', encoding="utf-8")
    worker = MagicMock(side_effect=AssertionError("worker reached"))
    monkeypatch.setattr(pipeline, "_load_handler", worker)

    result = pipeline.run_pipeline(
        cfg, since="2030-01-01T00:00:00Z", output_path=output,
        confirm_scope=False, owner_os_account="synthetic-os-owner",
    )

    assert result == 3
    worker.assert_not_called()
    assert output.read_text(encoding="utf-8") == ""
    meta = json.loads(output.with_name(output.name + ".meta.json").read_text())
    assert meta["status"] == "held" and meta["record_count"] == 0


def test_dry_run_does_not_invalidate_existing_calendar_snapshot(
    tmp_path, monkeypatch,
):
    cfg = _selected_calendar_cfg()
    output = tmp_path / "pipeline_output.jsonl"
    output.write_text('{"id":"existing"}\n', encoding="utf-8")
    monkeypatch.setattr(pipeline, "_load_handler", lambda _: _Handler([]))
    monkeypatch.setattr(pipeline, "load_auth_context", lambda *_args: {})

    pipeline.run_pipeline(
        cfg, since="2030-01-01T00:00:00Z", output_path=output,
        dry_run=True, confirm_scope=True, scope_verifier=_confirmed,
        owner_os_account="synthetic-os-owner",
    )

    assert output.read_text(encoding="utf-8") == '{"id":"existing"}\n'
    assert not output.with_name(output.name + ".meta.json").exists()


@pytest.mark.parametrize("failed_call", [1, 2])
def test_snapshot_writer_reports_atomic_write_failure(
    tmp_path, monkeypatch, failed_call,
):
    import lib.state_writer as state_writer

    results = iter(
        types.SimpleNamespace(success=(call != failed_call))
        for call in (1, 2)
    )
    def write_atomic(path, content, **_kwargs):
        result = next(results)
        if result.success:
            path.write_text(content, encoding="utf-8")
        return result

    monkeypatch.setattr(state_writer, "write_atomic", write_atomic)

    with pytest.raises(OSError, match="pipeline snapshot"):
        pipeline._write_pipeline_snapshot(
            tmp_path / "pipeline_output.jsonl", [], "held",
            authorization_config={},
        )


def test_snapshot_writer_rejects_oversized_body(tmp_path):
    with pytest.raises(OSError, match="exceeds byte cap"):
        pipeline._write_pipeline_snapshot(
            tmp_path / "pipeline_output.jsonl",
            ["x" * 2_000_001],
            "complete",
            authorization_config={},
        )


def test_superseded_writer_cannot_publish_snapshot(tmp_path, monkeypatch):
    monkeypatch.setenv("ARTHA_LOCAL_DIR", str(tmp_path / "local"))
    store = cc.CoverageStore()
    store.publish_current_run_id("newer")
    with pytest.raises(OSError, match="superseded before publication"):
        pipeline._write_pipeline_snapshot(
            tmp_path / "pipeline_output.jsonl",
            [json.dumps({"id": "old", "source": "gmail"})],
            "complete",
            authorization_config={},
            run_id="older",
        )


@pytest.mark.parametrize(
    "run_id,attempt",
    [(None, None), ("current", None), ("current", 1)],
)
def test_bound_snapshot_requires_matching_run_and_attempt(
    tmp_path, monkeypatch, run_id, attempt,
):
    monkeypatch.setenv("ARTHA_LOCAL_DIR", str(tmp_path / "local"))
    store = cc.CoverageStore()
    store.publish_current_run_id("current", attempt=2)

    with pytest.raises(OSError, match="superseded before publication"):
        pipeline._write_pipeline_snapshot(
            tmp_path / "pipeline_output.jsonl",
            [json.dumps({"id": "current", "source": "gmail"})],
            "complete",
            authorization_config={},
            run_id=run_id,
            attempt=attempt,
            coverage_store=store,
        )


def test_unbound_snapshot_without_run_remains_supported(tmp_path, monkeypatch):
    monkeypatch.setenv("ARTHA_LOCAL_DIR", str(tmp_path / "local"))
    publication = pipeline._write_pipeline_snapshot(
        tmp_path / "pipeline_output.jsonl",
        [],
        "held",
        authorization_config={},
    )
    assert publication["status"] == "held"


def test_snapshot_writer_sets_permissions_under_publication_fence(
    tmp_path, monkeypatch,
):
    import lib.state_writer as state_writer
    from lib.local_paths import pipeline_snapshot_meta_path

    events = []
    real_chmod = pipeline.os.chmod

    def write_atomic(path, content, **_kwargs):
        events.append(("write", Path(path)))
        path.write_text(content, encoding="utf-8")
        return types.SimpleNamespace(success=True)

    monkeypatch.setattr(state_writer, "write_atomic", write_atomic)
    inside_fence = False
    real_fence = cc._coverage_publication_fence

    @contextmanager
    def tracked_fence(path):
        nonlocal inside_fence
        with real_fence(path):
            inside_fence = True
            try:
                yield
            finally:
                inside_fence = False

    monkeypatch.setattr(cc, "_coverage_publication_fence", tracked_fence)
    def chmod(path, mode):
        assert_inside_fence()
        events.append(("chmod", Path(path)))
        real_chmod(path, mode)

    chmod = MagicMock(side_effect=chmod)

    def assert_inside_fence():
        assert inside_fence

    monkeypatch.setattr(pipeline.os, "chmod", chmod)

    output = tmp_path / "pipeline_output.jsonl"
    pipeline._write_pipeline_snapshot(
        output, [], "held",
        authorization_config={},
    )

    assert chmod.call_count == 2
    assert events.index(("chmod", output)) < events.index(
        ("write", pipeline_snapshot_meta_path(output))
    )


def test_snapshot_writer_rejects_permission_failure(tmp_path, monkeypatch):
    import lib.state_writer as state_writer

    def write_atomic(path, content, **_kwargs):
        path.write_text(content, encoding="utf-8")
        return types.SimpleNamespace(success=True)

    monkeypatch.setattr(state_writer, "write_atomic", write_atomic)
    monkeypatch.setattr(
        pipeline.os,
        "chmod",
        MagicMock(side_effect=OSError("synthetic permission failure")),
    )

    with pytest.raises(OSError, match="synthetic permission failure"):
        pipeline._write_pipeline_snapshot(
            tmp_path / "pipeline_output.jsonl", [], "held",
            authorization_config={},
        )


def _claimed_store(tmp_path, monkeypatch, run_id="run", attempt=1):
    monkeypatch.setenv("ARTHA_LOCAL_DIR", str(tmp_path / "local"))
    store = cc.CoverageStore()
    store.publish_current_run_id(run_id, attempt)
    return store


def test_snapshot_quarantine_reports_metadata_write_failure(
    tmp_path, monkeypatch,
):
    import lib.state_writer as state_writer

    store = _claimed_store(tmp_path, monkeypatch)
    monkeypatch.setattr(
        state_writer, "write_atomic",
        lambda *_args, **_kwargs: types.SimpleNamespace(success=False),
    )

    with pytest.raises(OSError, match="quarantine metadata"):
        pipeline._quarantine_pipeline_snapshot(
            tmp_path / "pipeline_output.jsonl", "run", 1, coverage_store=store,
        )


def test_snapshot_quarantine_blanks_when_rename_fails(tmp_path, monkeypatch):
    import lib.state_writer as state_writer

    store = _claimed_store(tmp_path, monkeypatch)
    output = tmp_path / "pipeline_output.jsonl"
    output.write_text('{"id":"old"}\n', encoding="utf-8")
    monkeypatch.setattr(
        pipeline.os, "replace",
        MagicMock(side_effect=OSError("synthetic rename failure")),
    )
    writes = []

    def write_atomic(path, content, **_kwargs):
        writes.append((path, content))
        path.write_text(content, encoding="utf-8")
        return types.SimpleNamespace(success=True)

    monkeypatch.setattr(state_writer, "write_atomic", write_atomic)

    pipeline._quarantine_pipeline_snapshot(output, "run", 1, coverage_store=store)

    assert output.read_text(encoding="utf-8") == ""
    assert [content for path, content in writes if path == output] == [""]


def test_snapshot_quarantine_reports_double_write_failure(
    tmp_path, monkeypatch,
):
    import lib.state_writer as state_writer

    store = _claimed_store(tmp_path, monkeypatch)
    output = tmp_path / "pipeline_output.jsonl"
    output.write_text('{"id":"old"}\n', encoding="utf-8")
    monkeypatch.setattr(
        pipeline.os, "replace",
        MagicMock(side_effect=OSError("synthetic rename failure")),
    )
    monkeypatch.setattr(
        state_writer, "write_atomic",
        lambda *_args, **_kwargs: types.SimpleNamespace(success=False),
    )

    with pytest.raises(OSError, match="snapshot quarantine failed"):
        pipeline._quarantine_pipeline_snapshot(output, "run", 1, coverage_store=store)


def test_t03_worker_acl_hold_marks_snapshot_held(tmp_path, monkeypatch):
    cfg = _selected_calendar_cfg()
    output = tmp_path / "pipeline_output.jsonl"
    output.write_text('{"id":"revoked-by-acl-hold"}\n', encoding="utf-8")

    class Handler:
        def prepare_confirmed_session(self, *_args):
            raise PermissionError("owner-only proof requires ACL scope (held)")

    monkeypatch.setattr(pipeline, "_load_handler", lambda _: Handler())
    monkeypatch.setattr(pipeline, "load_auth_context", lambda *_args: {})

    result = pipeline.run_pipeline(
        cfg, since="2030-01-01T00:00:00Z", output_path=output,
        confirm_scope=True, scope_verifier=_confirmed,
        owner_os_account="synthetic-os-owner",
    )

    assert result == 3
    assert output.read_text(encoding="utf-8") == ""
    meta = json.loads(output.with_name(output.name + ".meta.json").read_text(encoding="utf-8"))
    assert meta["status"] == "held" and meta["record_count"] == 0


def test_native_calendar_records_pass_and_gain_derived_date_iso():
    (name, lines, _el, err), coll = _run(_Handler([_cal(1), _cal(2)]))
    assert err is None and len(lines) == 2
    rec = json.loads(lines[0])
    assert rec["date_iso"] == rec["start"]            # derived for consumers (D-21)
    run = coll.runs[0]
    assert run.status() == "complete" and run.records == 2 and run.rejected == 0


def test_rejected_record_degrades_scope_and_is_not_emitted():
    bad = _cal(3)
    bad.pop("start")
    (_n, lines, _e, err), coll = _run(_Handler([_cal(1), bad]))
    assert err is None
    assert len(lines) == 1
    run = coll.runs[0]
    assert run.rejected == 1 and run.status() == "degraded"
    assert run.quiet_claim_allowed() is False
    assert run.rejection_reasons == ["record validation failed"]


def test_every_record_rejected_is_degraded_never_complete_empty():
    """All rejected calendar records must degrade coverage rather than look complete."""
    old_shape = [{"id": "e1", "source": "google_calendar"}, {"id": "e2", "source": "google_calendar"}]
    (_n, lines, _e, err), coll = _run(_Handler(old_shape))
    assert lines == []
    assert coll.runs[0].status() == "degraded"
    assert coll.runs[0].rejected == 2


def test_id_only_cancelled_tombstone_is_rejected_and_degrades():
    """W03: an untyped tombstone cannot withdraw an occurrence or advance Coverage."""
    tomb = {"id": "evt9", "calendar_id": "primary", "status": "cancelled", "source": "google_calendar"}
    (_n, lines, _e, err), coll = _run(_Handler([_cal(1), tomb]))
    assert err is None and len(lines) == 1
    run = coll.runs[0]
    assert run.rejected == 1 and run.records == 1 and run.status() == "degraded"
    assert not any(scope.status == "failed" for scope in run.scopes)
    assert run.rejection_reasons == ["calendar cancellation identity unavailable"]


def test_full_cancelled_event_with_start_is_still_emitted():
    (_n, lines, _e, _err), coll = _run(_Handler([_cal(1, status="cancelled")]))
    assert len(lines) == 1 and json.loads(lines[0])["status"] == "cancelled"
    assert coll.runs[0].rejected == 0 and coll.runs[0].records == 1


def test_tombstone_without_id_and_active_event_without_start_still_degrade():
    no_id = {"calendar_id": "primary", "status": "cancelled", "source": "google_calendar"}
    active = _cal(2, status="confirmed")
    active.pop("start")
    (_n, lines, _e, _err), coll = _run(_Handler([no_id, active]))
    assert lines == []
    run = coll.runs[0]
    assert run.rejected == 2 and run.status() == "degraded"


def test_valid_empty_result_is_complete():
    (_n, lines, _e, err), coll = _run(_Handler([]))
    assert lines == [] and err is None
    assert coll.runs[0].status() == "complete"
    assert coll.runs[0].quiet_claim_allowed() is True


def test_fetch_exception_is_unavailable():
    (_n, _lines, _e, err), coll = _run(_Handler([], raises=RuntimeError("invalid_grant")))
    assert err and "invalid_grant" in err
    assert coll.runs[0].status() == "unavailable"


def test_handler_reported_failed_scope_degrades():
    handler = _Handler([_cal(1)], scopes=[
        ("calendar:primary", "complete", {"records": 1}),
        ("calendar:family", "failed", {"reason": "403"}),
    ])
    _out, coll = _run(handler)
    run = coll.runs[0]
    assert run.status() == "degraded"
    assert "calendar:family" in run.describe()


def test_without_collector_behaviour_is_unchanged():
    name, lines, _el, err = pipeline._fetch_one(
        "google_calendar", _Handler([_cal(1)]), {}, {}, {"max_attempts": 1}, since="2026-10-10T00:00:00Z")
    assert err is None and len(lines) == 1


@pytest.mark.parametrize("records,scopes,expected_error", [
    ([], [], None),
    ([_cal(1)], [], None),
    ([{"id": "bad", "source": "google_calendar"}], [], "rejected"),
    ([_cal(1), {"id": "bad", "source": "google_calendar"}], [], "rejected"),
    ([_cal(1)], [("calendar:secondary", "failed", {"reason": "unavailable"})], "failed"),
    ([], [("calendar:secondary", "truncated", {"reason": "limit"})], "truncated"),
])
def test_fetch_single_discloses_degraded_coverage(monkeypatch, records, scopes, expected_error):
    monkeypatch.setattr(pipeline, "_load_handler", lambda _: _Handler(records, scopes=scopes))
    cfg = _selected_calendar_cfg()
    lines, _elapsed, error = pipeline.fetch_single(
        "google_calendar", cfg,
        auth_ctx={"account_identity": "synthetic-owner@example.invalid"},
        scope_verifier=_confirmed, owner_os_account="synthetic-os-owner",
    )
    assert len(lines) == sum("start" in record for record in records)
    if expected_error is None:
        assert error is None
    else:
        assert error and expected_error in error


@pytest.mark.parametrize("configured,override,expected", [
    (None, None, "google_calendar"),
    ("configured_calendar", None, "configured_calendar"),
    ("configured_calendar", "caller_calendar", "caller_calendar"),
])
def test_fetch_single_forwards_one_source_tag_without_duplicate_keywords(
    monkeypatch, configured, override, expected,
):
    captured = []

    class Handler:
        def prepare_confirmed_session(self, *_args):
            return object()

        def fetch_confirmed(self, *, source_tag, **_kwargs):
            return self.fetch(source_tag=source_tag)

        def fetch(self, *, source_tag, **kwargs):
            captured.append(source_tag)
            yield _cal(1, source=source_tag)

    monkeypatch.setattr(pipeline, "_load_handler", lambda _: Handler())
    cfg = _selected_calendar_cfg(source_tag=configured or "google_calendar")
    kwargs = {} if override is None else {"source_tag": override}
    lines, _elapsed, error = pipeline.fetch_single(
        "google_calendar", cfg,
        auth_ctx={"account_identity": "synthetic-owner@example.invalid"},
        scope_verifier=_confirmed, owner_os_account="synthetic-os-owner",
        **kwargs,
    )
    assert error is None
    assert captured == [expected]
    assert json.loads(lines[0])["source"] == "google_calendar"


def test_fetch_single_workiq_undated_calendar_row_is_explicitly_rejected(monkeypatch):
    from connectors import workiq_bridge

    calls = []

    def query(question):
        calls.append(question)
        return "Today | 09:00 | 10:00 | Synthetic meeting | Example | Teams | yes"

    monkeypatch.setattr(pipeline, "_load_handler", lambda _: workiq_bridge)
    monkeypatch.setattr(workiq_bridge, "_load_cache", lambda: {})
    monkeypatch.setattr(workiq_bridge, "_save_cache", lambda _: None)
    monkeypatch.setattr(workiq_bridge, "_redact_keywords", lambda: [])
    monkeypatch.setattr(workiq_bridge, "_ask_workiq", query)
    cfg = {"connectors": {"workiq_bridge": {
        "fetch": {"handler": "connectors.workiq_bridge"}, "retry": {"max_attempts": 0},
    }}}
    _install_connector_policy(cfg)
    lines, _elapsed, error = pipeline.fetch_single(
        "workiq_bridge", cfg, auth_ctx={}, source_tag="workiq",
    )
    assert calls == []
    assert lines == []
    assert error == "work_isolated"


def test_record_runs_persists_history_and_returns_line(tmp_path):
    coll = cc.CoverageCollector()
    coll.add(cc.ConnectorRun("google_calendar", 0, 5, ["start missing"], None, [], 1.0))
    coll.add(cc.ConnectorRun("gmail", 40, 0, [], None, [], 2.0))
    store = cc.CoverageStore(tmp_path / "c.json")
    line = pipeline._record_coverage(coll, store, at="2026-10-11T00:00:00Z")
    assert "google_calendar" in line and "no all-clear" in line
    assert store.load()["connectors"]["gmail"]["last_success_at"] == "2026-10-11T00:00:00Z"


def test_collector_finalizes_pending_inventory_once():
    collector = cc.CoverageCollector(["gmail", "google_calendar"])
    assert collector.expected == ["gmail", "google_calendar"]
    collector.unavailable("gmail", "synthetic auth failure")
    collector.add(cc.ConnectorRun("gmail", 0, 0, [], "duplicate", [], 0.0))

    assert collector.finish_pending("synthetic missing worker outcome") == 1
    assert [run.connector for run in collector.runs] == ["gmail", "google_calendar"]
    assert all(run.status() == "unavailable" for run in collector.runs)


def test_pipeline_refuses_to_run_without_a_current_run_identity(monkeypatch, capsys):
    monkeypatch.setattr(
        cc.CoverageStore, "publish_current_run_id",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(
            OSError("synthetic publication failure")
        ),
    )

    assert pipeline.run_pipeline(
        {"connectors": {"gmail": {"enabled": True, "fetch": {}}}},
        since="2026-10-10T00:00:00Z",
    ) == 3
    assert "coverage run identity unavailable" in capsys.readouterr().err


def test_pending_marker_failure_aborts_before_fetch_and_preserves_prior_as_of(
    tmp_path, monkeypatch, capsys,
):
    from lib.state_writer import write_atomic

    monkeypatch.setenv("ARTHA_LOCAL_DIR", str(tmp_path))
    store = cc.CoverageStore()
    store.publish_current_run_id("synthetic-old")
    collector = cc.CoverageCollector(["gmail"])
    collector.add(cc.ConnectorRun("gmail", 0, 0, [], None, [], 0.0))
    pipeline._record_coverage(
        collector, store, at="2026-10-01T00:00:00Z", run_id="synthetic-old",
    )
    fetched = []
    effects = []
    monkeypatch.setattr(pipeline, "_load_handler", lambda _path: fetched.append(True))
    monkeypatch.setattr(
        pipeline, "_begin_session_trace", lambda: effects.append("session-trace"),
    )
    monkeypatch.setattr(
        "lib.state_writer.write_atomic",
        lambda path, content, **kwargs: fail_pending(
            path, content, effects, store, write_atomic, **kwargs,
        ),
    )
    monkeypatch.setattr(
        pipeline, "_generate_session_id", lambda _now: "synthetic-new",
    )
    cfg = {"connectors": {"gmail": {
        "enabled": True,
        "fetch": {"handler": "connectors.google_email"},
    }}}

    assert pipeline.run_pipeline(
        cfg, since="2026-10-10T00:00:00Z",
    ) == 3

    assert fetched == []
    assert effects == ["pending-write"]
    line = cc.line_from_store(
        store, now="2026-10-10T00:00:00Z",
    )
    assert "fetched 9 days ago" in line
    assert "all required sources checked" in line
    assert "coverage run identity unavailable" in capsys.readouterr().err


def fail_pending(path, content, effects, store, write_atomic, **kwargs):
    if path == store.pending_run_record_path():
        effects.append("pending-write")
        return SimpleNamespace(success=False)
    return write_atomic(path, content, **kwargs)


def test_collector_matches_reported_collection_to_frozen_key():
    inventory = cc.configured_inventory([{
        "name": "google_calendar",
        "fetch": {"calendar_ids": {"primary": "synthetic-primary"}},
    }])
    collector = cc.CoverageCollector(inventory)
    collector.add(cc.ConnectorRun(
        "google_calendar", 2, 0, [], None,
        [cc.ScopeResult("calendar:primary", "complete", records=2)], 0.0,
    ))

    run = collector.runs[0]
    assert run.status() == "complete"
    assert run.scopes[0].key == inventory["google_calendar"][0].key


def test_collector_does_not_hide_unmatched_calendar_failure():
    inventory = cc.configured_inventory([{
        "name": "google_calendar",
        "fetch": {"calendar_ids": ["primary", "family"]},
    }])
    collector = cc.CoverageCollector(inventory)
    collector.add(cc.ConnectorRun(
        "google_calendar", 2, 0, [], None,
        [cc.ScopeResult("calendar:primary", "complete", records=2)], 0.0,
    ))

    run = collector.runs[0]
    outcomes = {scope.scope: scope for scope in run.scopes}
    assert outcomes["primary"].status == "complete"
    assert outcomes["family"].status == "unavailable"
    assert run.status() == "degraded"


def test_scope_freshness_advances_only_for_completed_calendar(tmp_path):
    inventory = cc.configured_inventory([{
        "name": "google_calendar",
        "fetch": {"calendar_ids": ["primary", "family"]},
    }])
    collector = cc.CoverageCollector(inventory)
    collector.add(cc.ConnectorRun(
        "google_calendar", 2, 0, [], None,
        [cc.ScopeResult("calendar:primary", "complete", records=2)], 0.0,
    ))
    store = cc.CoverageStore(tmp_path / "connector_coverage.json")

    pipeline._record_coverage(
        collector, store, at="2026-10-10T00:00:00Z", run_id="synthetic-current",
    )

    entry = store.load()["connectors"]["google_calendar"]
    primary_key = inventory["google_calendar"][0].key
    family_key = inventory["google_calendar"][1].key
    assert entry["scope_success_at"] == {primary_key: "2026-10-10T00:00:00Z"}
    assert family_key not in entry["scope_success_at"]
    assert "last_success_at" not in entry


def test_failed_calendar_listing_degrades_complete_calendar_results(tmp_path):
    inventory = cc.configured_inventory([{
        "name": "google_calendar",
        "fetch": {"calendar_ids": ["primary", "family"]},
    }])
    collector = cc.CoverageCollector(inventory)
    collector.add(cc.ConnectorRun(
        "google_calendar", 2, 0, [], None,
        [
            cc.ScopeResult("calendars:list", "failed", reason="403 forbidden"),
            cc.ScopeResult("calendar:primary", "complete", records=1),
            cc.ScopeResult("calendar:family", "complete", records=1),
        ],
        0.0,
    ))
    store = cc.CoverageStore(tmp_path / "connector_coverage.json")

    pipeline._record_coverage(
        collector, store, at="2026-10-10T00:00:00Z", run_id="synthetic-current",
    )

    entry = store.load()["connectors"]["google_calendar"]
    assert entry["last_run"]["status"] == "degraded"
    assert not entry.get("scope_success_at")
    line = cc.line_from_store(
        store, now="2026-10-10T00:01:00Z", current_run_id="synthetic-current",
    )
    assert "calendars:list failed" in line
    assert "all required sources checked" not in line


def test_wildcard_empty_fetch_is_complete_in_worker_and_reader(tmp_path):
    inventory = cc.configured_inventory([{
        "name": "gmail",
        "fetch": {"handler": "connectors.google_email"},
    }])
    collector = cc.CoverageCollector(inventory)
    collector.add(cc.ConnectorRun("gmail", 0, 0, [], None, [], 0.0))
    store = cc.CoverageStore(tmp_path / "connector_coverage.json")

    run = collector.runs[0]
    assert run.status() == "complete"
    assert run.scopes[0].scope == "gmail"
    assert run.scopes[0].key == inventory["gmail"][0].key
    pipeline._record_coverage(
        collector, store, at="2026-10-10T00:00:00Z", run_id="synthetic-current",
    )
    line = cc.line_from_store(
        store, now="2026-10-10T00:01:00Z", current_run_id="synthetic-current",
    )
    assert "all required sources checked" in line


def test_wildcard_partial_children_do_not_advance_shared_freshness(tmp_path):
    inventory = cc.configured_inventory([{
        "name": "gmail",
        "fetch": {"handler": "connectors.google_email"},
    }])
    collector = cc.CoverageCollector(inventory)
    collector.add(cc.ConnectorRun(
        "gmail",
        0,
        0,
        [],
        None,
        [
            cc.ScopeResult("mailbox", "complete", records=0),
            cc.ScopeResult("admission-list", "failed", reason="synthetic failure"),
        ],
        0.0,
    ))
    store = cc.CoverageStore(tmp_path / "connector_coverage.json")

    pipeline._record_coverage(
        collector, store, at="2026-10-10T00:00:00Z", run_id="synthetic-current",
    )

    entry = store.load()["connectors"]["gmail"]
    assert entry.get("scope_success_at", {}) == {}


def test_wildcard_children_advance_shared_freshness_when_all_complete(tmp_path):
    inventory = cc.configured_inventory([{
        "name": "gmail",
        "fetch": {"handler": "connectors.google_email"},
    }])
    collector = cc.CoverageCollector(inventory)
    collector.add(cc.ConnectorRun(
        "gmail",
        0,
        0,
        [],
        None,
        [
            cc.ScopeResult("mailbox", "complete", records=0),
            cc.ScopeResult("admission-list", "complete", records=0),
        ],
        0.0,
    ))
    store = cc.CoverageStore(tmp_path / "connector_coverage.json")

    pipeline._record_coverage(
        collector, store, at="2026-10-10T00:00:00Z", run_id="synthetic-current",
    )

    key = inventory["gmail"][0].key
    assert store.load()["connectors"]["gmail"]["scope_success_at"] == {
        key: "2026-10-10T00:00:00Z",
    }


def test_real_gmail_empty_worker_carries_frozen_key(tmp_path, monkeypatch):
    from connectors import google_email

    monkeypatch.setenv("ARTHA_LOCAL_DIR", str(tmp_path))
    monkeypatch.setattr(pipeline, "_load_handler", lambda _path: google_email)
    monkeypatch.setattr(pipeline, "load_auth_context", lambda _conn: {})
    monkeypatch.setattr(
        google_email,
        "_request_with_retry",
        lambda operation, *_args, **_kwargs: (
            {"emailAddress": "owner@example.invalid"} if operation == "getProfile" else {"messages": []}
        ),
    )

    cfg = {"connectors": {"gmail": {
        "enabled": True,
        "fetch": {
            "handler": "connectors.google_email",
            "admission": {"allowed_sender_domains": ["example.invalid"], "work_label_ids": [],
                          "work_recipient_domains": [], "unknown_metadata": "hold"},
            "account_ref": "owner@example.invalid", "account_scope": "personal",
            "collection": "mailbox", "subjects": ["owner"],
        },
    }}}
    _install_connector_policy(cfg)

    assert pipeline.run_pipeline(cfg, since="2026-10-10T00:00:00Z") == 0

    data = cc.CoverageStore(tmp_path / "connector_coverage.json").load()
    scope = data["connectors"]["gmail"]["last_run"]["scopes"][0]
    assert scope["scope"] == "mailbox"
    assert scope["key"] == data["current_run"]["inventory"]["gmail"][0]["key"]
    line = cc.line_from_store(
        cc.CoverageStore(tmp_path / "connector_coverage.json"),
        now="2026-10-10T00:01:00Z",
        current_run_id=data["current_run"]["run_id"],
    )
    assert data["connectors"]["gmail"]["last_run"]["coverage_gap"] == ""
    assert "all required sources checked" in line


def test_gmail_frozen_plan_publication_failure_holds_before_fetch(tmp_path, monkeypatch):
    from connectors import google_email
    monkeypatch.setenv("ARTHA_LOCAL_DIR", str(tmp_path))
    monkeypatch.setattr(pipeline, "_load_handler", lambda _path: google_email)
    monkeypatch.setattr(pipeline, "load_auth_context", lambda _conn: {})
    fetch = MagicMock()
    monkeypatch.setattr(google_email, "fetch", fetch)
    monkeypatch.setattr(google_email, "publish_run_plan", MagicMock(side_effect=PermissionError("synthetic")))
    cfg = {"connectors": {"gmail": {
        "enabled": True,
        "fetch": {
            "handler": "connectors.google_email",
            "admission": {"allowed_sender_domains": ["example.invalid"], "work_label_ids": [],
                          "work_recipient_domains": [], "unknown_metadata": "hold"},
            "account_ref": "owner@example.invalid", "account_scope": "personal",
            "collection": "mailbox", "subjects": ["owner"],
        },
    }}}
    _install_connector_policy(cfg)
    assert pipeline.run_pipeline(cfg, since="2026-10-10T00:00:00Z") == 3
    fetch.assert_not_called()


def test_rejected_records_do_not_advance_scope_freshness(tmp_path):
    inventory = cc.configured_inventory([{
        "name": "google_calendar",
        "fetch": {"calendar_ids": ["primary"]},
    }])
    collector = cc.CoverageCollector(inventory)
    collector.add(cc.ConnectorRun(
        "google_calendar", 1, 1, ["start missing"], None,
        [cc.ScopeResult("calendar:primary", "complete", records=1)], 0.0,
    ))
    store = cc.CoverageStore(tmp_path / "connector_coverage.json")

    pipeline._record_coverage(
        collector, store, at="2026-10-10T00:00:00Z", run_id="synthetic-current",
    )

    entry = store.load()["connectors"]["google_calendar"]
    assert not entry.get("scope_success_at")
    assert entry["last_run"]["status"] == "degraded"


def test_profile_calendar_ids_seed_handler_compatible_inventory(monkeypatch):
    import profile_loader

    monkeypatch.setattr(
        profile_loader, "get",
        lambda key: ["synthetic-primary", "calendar_a"]
        if key == "integrations.google_calendar.calendar_ids" else None,
    )
    inventory = cc.configured_inventory([{
        "name": "google_calendar",
        "fetch": {"handler": "connectors.google_calendar"},
    }])

    assert {scope.scope for scope in inventory["google_calendar"]} == {
        "synthetic-primary", "calendar_a",
    }


def test_profile_calendar_failure_falls_back_to_primary(monkeypatch):
    import profile_loader

    monkeypatch.setattr(
        profile_loader, "get",
        lambda _key: (_ for _ in ()).throw(RuntimeError("synthetic profile failure")),
    )
    inventory = cc.configured_inventory([{
        "name": "google_calendar",
        "fetch": {"handler": "connectors.google_calendar"},
    }])

    assert [scope.scope for scope in inventory["google_calendar"]] == ["primary"]


def test_inventory_expands_nested_collection_lists():
    inventory = cc.configured_inventory([{
        "name": "google_calendar",
        "surface": "personal",
        "account": ["synthetic-owner@example.invalid"],
        "fetch": {
            "query": ["busy"],
            "calendar_ids": {"additional": ["calendar_a", "calendar_b"]},
        },
    }])

    scopes = inventory["google_calendar"]
    assert len(scopes) == 2
    assert {scope.scope for scope in scopes} == {
        "calendar_a", "calendar_b",
    }
    assert len({scope.key for scope in scopes}) == 2


def test_coverage_line_with_no_expected_scopes_never_claims_an_all_clear():
    line = cc.coverage_line([])

    assert "no required source scopes configured" in line
    assert "all required sources checked" not in line


def test_pipeline_records_a_missing_handler_as_unavailable(tmp_path, monkeypatch):
    monkeypatch.setenv("ARTHA_LOCAL_DIR", str(tmp_path))
    cfg = {"connectors": {"gmail": {"enabled": True, "fetch": {}}}}

    assert pipeline.run_pipeline(cfg, since="2026-10-10T00:00:00Z") == 3

    entry = cc.CoverageStore(tmp_path / "connector_coverage.json").load()["connectors"]["gmail"]
    assert entry["last_run"]["status"] == "unavailable"
    assert entry["last_run"]["error"] == "no_fetch_handler"


def test_pipeline_records_an_auth_failure_as_unavailable(tmp_path, monkeypatch):
    monkeypatch.setenv("ARTHA_LOCAL_DIR", str(tmp_path))
    monkeypatch.setattr(pipeline, "_load_handler", lambda _path: object())
    monkeypatch.setattr(
        pipeline, "load_auth_context",
        lambda _conn: (_ for _ in ()).throw(RuntimeError("synthetic auth failure")),
    )
    cfg = {"connectors": {"gmail": {
        "enabled": True,
        "fetch": {"handler": "connectors.google_email"},
    }}}
    _install_connector_policy(cfg)

    assert pipeline.run_pipeline(cfg, since="2026-10-10T00:00:00Z") == 3

    entry = cc.CoverageStore(tmp_path / "connector_coverage.json").load()["connectors"]["gmail"]
    assert entry["last_run"]["status"] == "unavailable"
    assert "auth failed" in entry["last_run"]["error"]


def test_collector_tracks_expected_source_until_a_terminal_failure(tmp_path, monkeypatch):
    monkeypatch.setenv("ARTHA_LOCAL_DIR", str(tmp_path))
    monkeypatch.setattr(pipeline, "_load_handler", lambda _path: (_ for _ in ()).throw(
        ImportError("synthetic import failure")
    ))
    cfg = {"connectors": {
        "gmail": {
            "enabled": True,
            "fetch": {"handler": "connectors.google_email"},
        },
        "google_calendar": {
            "enabled": True,
            "fetch": {"handler": "connectors.google_calendar"},
        },
    }}

    assert pipeline.run_pipeline(cfg, since="2026-10-10T00:00:00Z") == 3

    data = cc.CoverageStore(tmp_path / "connector_coverage.json").load()
    assert set(data["connectors"]) == {"gmail", "google_calendar"}
    assert all(
        entry["last_run"]["status"] == "unavailable"
        for entry in data["connectors"].values()
    )
    assert all("last_success_at" not in entry for entry in data["connectors"].values())
    line = cc.line_from_store(cc.CoverageStore(tmp_path / "connector_coverage.json"))
    assert "gmail unavailable" in line
    assert "google_calendar unavailable" in line
    assert "all required sources checked" not in line


def test_current_coverage_failure_line_stays_scoped_to_selected_sources(tmp_path, monkeypatch):
    monkeypatch.setenv("ARTHA_LOCAL_DIR", str(tmp_path))
    monkeypatch.setattr(pipeline, "_load_handler", lambda _path: (_ for _ in ()).throw(
        ImportError("synthetic import failure")
    ))
    store = cc.CoverageStore(tmp_path / "connector_coverage.json")
    store.record(
        cc.ConnectorRun("unselected_source", 4, 0, [], None, [], 0.0),
        at="2026-10-09T00:00:00Z",
    )
    cfg = {"connectors": {
        "gmail": {
            "enabled": True,
            "fetch": {"handler": "connectors.google_email"},
        },
        "unselected_source": {
            "enabled": True,
            "fetch": {"handler": "connectors.unknown"},
        },
    }}

    assert pipeline.run_pipeline(
        cfg, since="2026-10-10T00:00:00Z", source_filter=["gmail"],
    ) == 3

    line = cc.line_from_store(store, now="2026-10-10T00:01:00Z")
    assert "gmail unavailable" in line
    assert "unselected_source" not in line
    assert "all required sources checked" not in line
    assert "last_success_at" not in store.load()["connectors"]["gmail"]


def test_all_current_sources_unavailable_preserve_prior_success_without_quiet_claim(
    tmp_path, monkeypatch,
):
    monkeypatch.setenv("ARTHA_LOCAL_DIR", str(tmp_path))
    store = cc.CoverageStore(tmp_path / "connector_coverage.json")
    store.record(
        cc.ConnectorRun("gmail", 2, 0, [], None, [], 0.0),
        at="2026-10-01T00:00:00Z",
    )
    monkeypatch.setattr(
        pipeline, "_load_handler",
        lambda _path: (_ for _ in ()).throw(ImportError("synthetic import failure")),
    )
    cfg = {"connectors": {"gmail": {
        "enabled": True,
        "fetch": {"handler": "connectors.google_email"},
    }}}
    _install_connector_policy(cfg)

    assert pipeline.run_pipeline(cfg, since="2026-10-10T00:00:00Z") == 3

    entry = store.load()["connectors"]["gmail"]
    assert entry["last_success_at"] == "2026-10-01T00:00:00Z"
    assert entry["last_run"]["status"] == "unavailable"
    line = cc.line_from_store(store, now="2026-10-10T00:01:00Z")
    assert "gmail unavailable" in line
    assert "all required sources checked" not in line


def test_preworker_failure_records_every_configured_collection_as_unavailable(
    tmp_path, monkeypatch,
):
    monkeypatch.setenv("ARTHA_LOCAL_DIR", str(tmp_path))
    monkeypatch.setattr(
        pipeline, "load_auth_context",
        lambda _conn: (_ for _ in ()).throw(RuntimeError("synthetic auth failure")),
    )
    monkeypatch.setattr(pipeline, "confirm_calendar_scope", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(
        pipeline, "_calendar_request_for_connector", lambda *_args, **_kwargs: None,
    )
    cfg = {"connectors": {"google_calendar": {
        "enabled": True,
        "surface": "personal",
        "account": "synthetic-owner@example.invalid",
        "fetch": {
            "handler": "connectors.google_calendar",
            "query": "busy",
            "calendar_ids": ["synthetic-primary", "calendar_a"],
        },
    }}}

    assert pipeline.run_pipeline(
        cfg, since="2026-10-10T00:00:00Z",
        confirm_scope=True, scope_verifier=_confirmed,
        owner_os_account="synthetic-os-owner",
    ) == 3

    store = cc.CoverageStore(tmp_path / "connector_coverage.json")
    entry = store.load()["connectors"]["google_calendar"]
    assert entry["last_run"]["status"] == "unavailable"
    scopes = entry["last_run"]["scopes"]
    assert len(scopes) == 2
    assert {scope["status"] for scope in scopes} == {"unavailable"}
    assert {scope["scope"] for scope in scopes} == {
        "synthetic-primary", "calendar_a",
    }
    assert {scope["key"] for scope in scopes}
    line = cc.line_from_store(store, now="2026-10-10T00:01:00Z")
    assert "synthetic-primary" in line
    assert "calendar_a" in line
    assert "all required sources checked" not in line


def test_explicit_platform_skipped_source_is_stored_as_unavailable(
    tmp_path, monkeypatch,
):
    monkeypatch.setenv("ARTHA_LOCAL_DIR", str(tmp_path))
    monkeypatch.setattr(pipeline.platform, "system", lambda: "windows")
    cfg = {"connectors": {"mac_calendar": {
        "enabled": True,
        "ownership": "personal",
        "operation": "fetch",
        "run_on": "darwin",
        "fetch": {"handler": "connectors.google_calendar", "calendar_id": "mac-only"},
    }}}

    assert pipeline.run_pipeline(
        cfg, since="2026-10-10T00:00:00Z", source_filter=["mac_calendar"],
    ) == 3

    store = cc.CoverageStore(tmp_path / "connector_coverage.json")
    entry = store.load()["connectors"]["mac_calendar"]
    assert entry["last_run"]["error"] == "platform"
    assert entry["last_run"]["scopes"][0]["status"] == "unavailable"
    line = cc.line_from_store(store, now="2026-10-10T00:01:00Z")
    assert "mac_calendar unavailable" in line
    assert "platform" in line
    assert "all required sources checked" not in line


def test_explicit_disabled_source_is_stored_as_unavailable(tmp_path, monkeypatch):
    monkeypatch.setenv("ARTHA_LOCAL_DIR", str(tmp_path))
    cfg = {"connectors": {"gmail": {
        "enabled": False,
        "fetch": {"handler": "connectors.google_email"},
    }}}

    assert pipeline.run_pipeline(
        cfg, since="2026-10-10T00:00:00Z", source_filter=["gmail"],
    ) == 3

    store = cc.CoverageStore(tmp_path / "connector_coverage.json")
    line = cc.line_from_store(store, now="2026-10-10T00:01:00Z")
    entry = store.load()["connectors"]["gmail"]
    assert entry["last_run"]["error"] == "disabled"
    assert "disabled" in line
    assert "all required sources checked" not in line


def test_pipeline_inventory_excludes_unrequested_work_and_non_fetch_connectors(
    tmp_path, monkeypatch,
):
    from lib import connector_coverage as cc

    seen: list[str] = []
    original = cc.configured_inventory

    def capture(entries):
        seen.extend(entry["name"] for entry in entries)
        return original(entries)

    monkeypatch.setenv("ARTHA_LOCAL_DIR", str(tmp_path))
    monkeypatch.setattr(cc, "configured_inventory", capture)
    monkeypatch.setattr(
        pipeline, "load_auth_context",
        lambda _conn: (_ for _ in ()).throw(RuntimeError("synthetic auth failure")),
    )
    cfg = {"connectors": {
        "gmail": {
            "enabled": True,
            "fetch": {"handler": "connectors.google_email"},
        },
        "workiq_bridge": {
            "enabled": True,
            "fetch": {"handler": "connectors.workiq_bridge"},
        },
        "copilot_cowork": {
            "enabled": True,
            "mcp": {"tools": ["synthetic"]},
        },
        "m365_query": {
            "enabled": True,
            "mcp": {"tools": ["synthetic"]},
        },
        "kb": {
            "enabled": True,
            "mcp": {"tools": ["synthetic"]},
        },
    }}
    _install_connector_policy(cfg)

    assert pipeline.run_pipeline(cfg, since="2026-10-10T00:00:00Z") == 3
    assert seen == ["gmail"]
    data = cc.CoverageStore().load()
    assert set(data["current_run"]["inventory"]) == {"gmail"}
    assert set(data["connectors"]) == {"gmail", "copilot_cowork", "m365_query", "kb"}
    for name in ("copilot_cowork", "m365_query", "kb"):
        assert data["connectors"][name]["last_run"]["error"] == "expected_skip:non_fetch"


def test_pipeline_inventory_keeps_explicit_denials_with_true_reasons(
    tmp_path, monkeypatch,
):
    from lib import connector_coverage as cc

    seen: list[str] = []
    original = cc.configured_inventory

    def capture(entries):
        seen.extend(entry["name"] for entry in entries)
        return original(entries)

    monkeypatch.setenv("ARTHA_LOCAL_DIR", str(tmp_path))
    monkeypatch.setattr(cc, "configured_inventory", capture)
    cfg = {"connectors": {
        "workiq_bridge": {
            "enabled": True,
            "fetch": {"handler": "connectors.workiq_bridge"},
        },
        "copilot_cowork": {
            "enabled": True,
            "mcp": {"tools": ["synthetic"]},
        },
        "sharepoint_docs": {
            "enabled": True,
            "fetch": {"handler": "connectors.msgraph_sharepoint"},
        },
    }}
    _install_connector_policy(cfg)

    assert pipeline.run_pipeline(
        cfg,
        since="2026-10-10T00:00:00Z",
        source_filter=[
            "workiq_bridge",
            "copilot_cowork",
            "sharepoint_docs",
        ],
    ) == 3
    assert set(seen) == set(cfg["connectors"])
    store = cc.CoverageStore().load()["connectors"]
    assert store["workiq_bridge"]["last_run"]["error"] == "work_isolated"
    assert store["copilot_cowork"]["last_run"]["status"] == "unavailable"
    assert store["copilot_cowork"]["last_run"]["error"] == "no_fetch_handler"
    assert store["sharepoint_docs"]["last_run"]["error"] == "unknown_ownership"


def test_unrequested_disabled_source_remains_outside_inventory():
    cfg = {"connectors": {"gmail": {
        "enabled": False,
        "fetch": {"handler": "connectors.google_email"},
    }}}

    assert pipeline._selected_connectors(cfg, None) == []
    assert pipeline._selected_connectors(
        cfg, ["gmail"], ["gmail"],
    ) == []


def test_no_selected_sources_returns_without_coverage_write(tmp_path, monkeypatch):
    monkeypatch.setenv("ARTHA_LOCAL_DIR", str(tmp_path))

    assert pipeline.run_pipeline(
        {"connectors": {}}, since="2026-10-10T00:00:00Z",
    ) == 3
    assert not (tmp_path / "connector_coverage.json").exists()


def test_direct_unknown_selection_records_unavailable_coverage(
    tmp_path, monkeypatch
):
    monkeypatch.setenv("ARTHA_LOCAL_DIR", str(tmp_path))
    store = cc.CoverageStore()
    store.publish_current_run_id("synthetic-old")
    marker_paths = [
        store.pending_run_record_path(),
        store.expected_run_record_path(),
        store.run_record_path(),
    ]
    assert pipeline.run_pipeline(
        {"connectors": {"gmail": {"enabled": True, "fetch": {}}}},
        since="2026-10-10T00:00:00Z",
        source_filter=["unknown"],
    ) == 3
    entry = store.load()["connectors"]["unknown"]["last_run"]
    assert entry["status"] == "unavailable"
    assert entry["error"] == "requested source is unavailable"
    assert all(path.exists() for path in marker_paths)


def test_direct_dry_run_preserves_markers_and_briefings(tmp_path, monkeypatch):
    monkeypatch.setenv("ARTHA_LOCAL_DIR", str(tmp_path))
    store = cc.CoverageStore()
    store.publish_current_run_id("synthetic-old")
    marker_paths = [
        store.pending_run_record_path(),
        store.expected_run_record_path(),
        store.run_record_path(),
    ]
    originals = [path.read_bytes() for path in marker_paths]
    staged = tmp_path / "briefing_incoming_copilot.md"
    staged_bytes = b"Synthetic staged briefing\n"
    staged.write_bytes(staged_bytes)

    assert pipeline.run_pipeline(
        {"connectors": {"gmail": {
            "enabled": True,
            "fetch": {"handler": "connectors.google_email"},
        }}},
        since="2026-10-10T00:00:00Z",
        dry_run=True,
    ) == 0
    assert [path.read_bytes() for path in marker_paths] == originals
    assert staged.read_bytes() == staged_bytes


def test_direct_same_run_retry_increments_attempt(tmp_path, monkeypatch):
    monkeypatch.setenv("ARTHA_LOCAL_DIR", str(tmp_path))
    cfg = {"connectors": {"gmail": {"enabled": True, "fetch": {"handler": "connectors.google_email"}}}}
    _install_connector_policy(cfg)
    monkeypatch.setattr(pipeline, "_load_handler", lambda _path: types.SimpleNamespace(fetch=lambda **_kwargs: []))
    monkeypatch.setattr(pipeline, "load_auth_context", lambda _conn: {})

    assert pipeline.run_pipeline(
        cfg,
        since="2030-01-01T00:00:00Z",
        coverage_run_id="retry-run",
    ) == 0
    first = cc.CoverageStore().current_run_claim()
    assert pipeline.run_pipeline(
        cfg,
        since="2030-01-01T00:00:00Z",
        coverage_run_id="retry-run",
        resume=True,
    ) == 0
    second = cc.CoverageStore().current_run_claim()
    assert first == ("retry-run", 1)
    assert second == ("retry-run", 2)




def test_cancelled_pipeline_cannot_publish_after_newer_checkpoint_claim(tmp_path, monkeypatch, capsys):
    import checkpoint

    monkeypatch.setenv("ARTHA_LOCAL_DIR", str(tmp_path))
    cfg = {"connectors": {"gmail": {"enabled": True, "fetch": {"handler": "connectors.google_email"}}}}
    _install_connector_policy(cfg)
    monkeypatch.setattr(pipeline, "load_auth_context", lambda _conn: {})
    store = cc.CoverageStore()
    real_record = pipeline._record_coverage

    class Handler:
        def fetch(self, **_kwargs):
            return []

    def supersede_before_publication(*args, **kwargs):
        path = pipeline._progress_path()
        current = checkpoint.read_pipeline_progress(path=path)
        checkpoint.cancel_pipeline_progress(
            path=path, expected_run_id=current["run_id"],
            expected_attempt=current["attempt"], expected_generation=current["generation"],
            reason="synthetic supersession",
        )
        checkpoint.begin_pipeline_progress(
            path=path, run_id="newer", policy_revision="policy", plan_revision="plan",
            upper_utc="2030-01-02T00:00:00Z", archive_date="2030-01-02",
            timezone_name="UTC",
        )
        assert store.publish_current_run_id("newer", expected_claim=store.current_run_claim())
        return real_record(*args, **kwargs)

    monkeypatch.setattr(pipeline, "_load_handler", lambda _path: Handler())
    monkeypatch.setattr(pipeline, "_record_coverage", supersede_before_publication)
    assert pipeline.run_pipeline(
        cfg, since="2030-01-01T00:00:00Z", coverage_run_id="older",
    ) == 3
    assert "superseded before Coverage publication" in capsys.readouterr().err
    assert store.current_run_claim() == ("newer", 1)
    assert store.load().get("current_run") is None


def test_cancelled_pipeline_preserves_foreign_claim_and_retries_failed_release(tmp_path, monkeypatch):
    import checkpoint

    monkeypatch.setenv("ARTHA_LOCAL_DIR", str(tmp_path))
    path = pipeline._progress_path()
    store = cc.CoverageStore()
    assert store.publish_current_run_id("foreign", 2)
    current = checkpoint.begin_pipeline_progress(
        path=path, run_id="old", policy_revision="policy", plan_revision="plan",
        upper_utc="2030-01-02T00:00:00Z", archive_date="2030-01-02", timezone_name="UTC",
    )
    args = dict(path=path, expected_run_id="old", expected_attempt=1,
                expected_generation=current["generation"], reason="synthetic cancellation")
    original = cc.CoverageStore.release_current_run_id

    with pytest.raises(checkpoint.PipelineCheckpointConflict, match="owned by another run"):
        checkpoint.cancel_pipeline_progress(**args)
    assert store.current_run_claim() == ("foreign", 2)
    assert checkpoint.read_pipeline_progress(path=path) == current
    assert not (tmp_path / "pipeline-history" / "old-1.json").exists()
    assert store.release_current_run_id("foreign", 2)
    assert store.publish_current_run_id("old", 1)

    def fail(_self, _run, _attempt):
        raise OSError("synthetic release failure")

    monkeypatch.setattr(cc.CoverageStore, "release_current_run_id", fail)
    with pytest.raises(checkpoint.PipelineCheckpointUnavailable, match="claim could not be released"):
        checkpoint.cancel_pipeline_progress(**args)
    terminal = checkpoint.read_pipeline_progress(path=path)
    assert terminal["phase"] == "cancelled"
    assert terminal["generation"] == current["generation"] + 1
    assert store.current_run_claim() == ("old", 1)
    assert (tmp_path / "pipeline-history" / "old-1.json").is_file()
    monkeypatch.setattr(cc.CoverageStore, "release_current_run_id", original)
    assert checkpoint.cancel_pipeline_progress(
        **{**args, "expected_generation": terminal["generation"]}
    )["phase"] == "cancelled"
    assert checkpoint.read_pipeline_progress(path=path) is None
    assert store.current_run_claim() is None


def _live_cov_fixture(tmp_path, monkeypatch):
    monkeypatch.setenv("ARTHA_LOCAL_DIR", str(tmp_path))
    monkeypatch.setattr(pipeline, "_COLLECTION_BUDGET_MS", 800)
    monkeypatch.setattr(pipeline, "_COLLECTION_DRAIN_SECONDS", .2)
    monkeypatch.setattr(pipeline, "_SNAPSHOT_BINDING_SECONDS", 0)
    monkeypatch.setattr(pipeline, "_WORKER_DRAIN_SECONDS", .01)
    cfg = {"connectors": {"gmail": {
        "enabled": True, "fetch": {"handler": "connectors.google_email"},
        "retry": {"max_attempts": 0},
    }}}
    _install_connector_policy(cfg)
    monkeypatch.setattr(pipeline, "load_auth_context", lambda _conn: {})
    return cfg, tmp_path / "pipeline_output.jsonl"


def _live_cov_record(identifier):
    return {"id": identifier, "source": "gmail", "subject": "Synthetic",
            "body": "Synthetic", "date_iso": "2026-10-14T09:00:00Z"}


def _live_cov_fixed_clock(monkeypatch):
    from datetime import datetime, timezone

    fixed = datetime(2030, 1, 2, 12, tzinfo=timezone.utc)

    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return fixed.astimezone(tz) if tz is not None else fixed.replace(tzinfo=None)

    started = time.monotonic()
    offset = 0.0

    def advance(seconds):
        nonlocal offset
        offset += seconds

    monkeypatch.setattr(pipeline, "datetime", Clock)
    monkeypatch.setattr(pipeline, "time", types.SimpleNamespace(
        monotonic=lambda: started + offset, time=lambda: fixed.timestamp(),
    ))
    return advance


@pytest.mark.parametrize("mode", ["unprocessed", "late", "binding", "retry"])
def test_coverage_acceptance_rejects_raw_worker_buffers(tmp_path, monkeypatch, capsys, mode):
    import threading

    cfg, output = _live_cov_fixture(tmp_path, monkeypatch)
    advance = _live_cov_fixed_clock(monkeypatch)
    done = threading.Event()
    collectors = []
    raw_reads = []
    original_init = cc.CoverageCollector.__init__

    def init(self, *args, **kwargs):
        original_init(self, *args, **kwargs)
        collectors.append(self)

    monkeypatch.setattr(cc.CoverageCollector, "__init__", init)
    original_partial = cc.CoverageCollector.partial

    def partial(self, name):
        raw_reads.append(name)
        return original_partial(self, name)

    monkeypatch.setattr(cc.CoverageCollector, "partial", partial)
    if mode == "retry":
        cfg["connectors"]["gmail"]["retry"] = {"max_attempts": 1, "base_delay_seconds": 1}
        _install_connector_policy(cfg)

    def fetch(*args, **kwargs):
        name = args[0]
        coverage = kwargs["coverage"]
        coverage.begin_attempt(name, 0)
        coverage.accept(name, json.dumps(_live_cov_record("raw")), 0)
        if mode == "retry":
            coverage.abandon(name, 0)
        if mode == "binding":
            coverage.add(cc.ConnectorRun(name, 1, 0, [], None, [], 0.0))
        done.set()
        return name, [] if mode == "retry" else [json.dumps(_live_cov_record("raw"))], 0.0, None

    monkeypatch.setattr(pipeline, "_fetch_one", fetch)
    if mode == "binding":
        real_verify = pipeline._verify_calendar_binding

        def verify(*args, **kwargs):
            if threading.current_thread() is threading.main_thread():
                raise PermissionError("final binding failed")
            return real_verify(*args, **kwargs)

        monkeypatch.setattr(pipeline, "_verify_calendar_binding", verify)
    if mode in {"unprocessed", "late", "retry"}:
        real_completed = pipeline._completed_before

        def completed(futures, deadline):
            assert done.wait(2)
            if mode == "late":
                advance(max(0, deadline - pipeline.time.monotonic()) + .02)
            return iter(()) if mode != "late" else real_completed(futures, deadline)

        monkeypatch.setattr(pipeline, "_completed_before", completed)
    assert pipeline.run_pipeline(cfg, since="2030-01-01T00:00:00Z",
                                 coverage_run_id=mode, output_path=output) == 3
    assert output.read_text() == ""
    assert "raw" not in capsys.readouterr().out
    assert raw_reads == []
    assert collectors and original_partial(collectors[0], "gmail") == []
    row = cc.CoverageStore().load()["connectors"]["gmail"]["last_run"]
    assert row["records"] == 0


def test_coverage_cancel_checkpoint_failure_preserves_claim_and_history(tmp_path, monkeypatch):
    import checkpoint

    monkeypatch.setenv("ARTHA_LOCAL_DIR", str(tmp_path))
    path = pipeline._progress_path()
    store = cc.CoverageStore()
    assert store.publish_current_run_id("old", 1)
    current = checkpoint.begin_pipeline_progress(
        path=path, run_id="old", policy_revision="policy", plan_revision="plan",
        upper_utc="2030-01-02T00:00:00Z", archive_date="2030-01-02", timezone_name="UTC",
    )
    history = tmp_path / "pipeline-history" / "old-1.json"
    original = checkpoint._publish_pipeline_record

    def fail(target, record):
        if record["phase"] == "cancelled":
            raise checkpoint.PipelineCheckpointUnavailable("synthetic checkpoint failure")
        return original(target, record)

    monkeypatch.setattr(checkpoint, "_publish_pipeline_record", fail)
    with pytest.raises(checkpoint.PipelineCheckpointUnavailable, match="checkpoint failure"):
        checkpoint.cancel_pipeline_progress(
            path=path, expected_run_id="old", expected_attempt=1,
            expected_generation=current["generation"], reason="synthetic cancellation",
        )
    assert checkpoint.read_pipeline_progress(path=path) == current
    assert store.current_run_claim() == ("old", 1)
    assert not history.exists()


def test_coverage_cancel_orphan_claim_is_released_by_new_pipeline(tmp_path, monkeypatch):
    import checkpoint

    cfg, _output = _live_cov_fixture(tmp_path, monkeypatch)
    _live_cov_fixed_clock(monkeypatch)
    monkeypatch.setattr(pipeline, "_COLLECTION_BUDGET_MS", 8_000)
    path = pipeline._progress_path()
    store = cc.CoverageStore()
    assert store.publish_current_run_id("old", 1)
    current = checkpoint.begin_pipeline_progress(
        path=path, run_id="old", policy_revision="policy", plan_revision="plan",
        upper_utc="2030-01-02T00:00:00Z", archive_date="2030-01-02", timezone_name="UTC",
    )
    original = cc.CoverageStore.release_current_run_id

    def fail(_self, _run, _attempt):
        raise OSError("synthetic release failure")

    monkeypatch.setattr(cc.CoverageStore, "release_current_run_id", fail)
    with pytest.raises(checkpoint.PipelineCheckpointUnavailable, match="claim could not be released"):
        checkpoint.cancel_pipeline_progress(
            path=path, expected_run_id="old", expected_attempt=1,
            expected_generation=current["generation"], reason="synthetic cancellation",
        )
    assert checkpoint.read_pipeline_progress(path=path)["phase"] == "cancelled"
    assert store.current_run_claim() == ("old", 1)
    monkeypatch.setattr(cc.CoverageStore, "release_current_run_id", original)
    monkeypatch.setattr(pipeline, "_load_handler",
                        lambda _path: types.SimpleNamespace(fetch=lambda **_kwargs: []))
    assert pipeline.run_pipeline(cfg, since="2030-01-01T00:00:00Z",
                                 coverage_run_id="new") == 0
    assert store.current_run_claim() == ("new", 1)


def test_coverage_checkpoint_rejects_unverified_cancelled_claims(tmp_path, monkeypatch):
    import checkpoint

    monkeypatch.setenv("ARTHA_LOCAL_DIR", str(tmp_path))
    path = pipeline._progress_path()
    assert not checkpoint.coverage_claim_is_cancelled(path, "../foreign", 1)
    assert not checkpoint.coverage_claim_is_cancelled(path, "old", 0)
    current = checkpoint.begin_pipeline_progress(
        path=path, run_id="old", policy_revision="policy", plan_revision="plan",
        upper_utc="2030-01-02T00:00:00Z", archive_date="2030-01-02", timezone_name="UTC",
    )
    assert not checkpoint.coverage_claim_is_cancelled(path, "old", 1)
    assert not checkpoint.coverage_claim_is_cancelled(path, "missing", 1)
    checkpoint._publish_pipeline_record(path, {**current, "phase": "cancelled"})
    with pytest.raises(checkpoint.PipelineCheckpointConflict, match="terminal evidence"):
        checkpoint.begin_pipeline_progress(
            path=path, run_id="new", policy_revision="policy", plan_revision="plan",
            upper_utc="2030-01-02T00:00:00Z", archive_date="2030-01-02", timezone_name="UTC",
        )


def test_coverage_cancellation_restores_prior_history_and_checkpoint(tmp_path, monkeypatch):
    import checkpoint

    monkeypatch.setenv("ARTHA_LOCAL_DIR", str(tmp_path))
    target = tmp_path / "prior"
    target.write_bytes(b"prior")
    checkpoint._restore_cancel_writes(target, None)
    assert not target.exists()
    target.write_bytes(b"changed")
    checkpoint._restore_cancel_writes(target, b"prior")
    assert target.read_bytes() == b"prior"
    monkeypatch.setattr(checkpoint, "_write_atomic", lambda *_args, **_kwargs:
                        types.SimpleNamespace(success=False))
    with pytest.raises(checkpoint.PipelineCheckpointUnavailable, match="rollback failed"):
        checkpoint._restore_cancel_writes(target, b"changed")
    assert target.read_bytes() == b"prior"


@pytest.mark.parametrize("mode", ["write", "readback"])
def test_coverage_cancel_history_fault_leaves_checkpoint_and_claim(tmp_path, monkeypatch, mode):
    import checkpoint

    monkeypatch.setenv("ARTHA_LOCAL_DIR", str(tmp_path))
    path = pipeline._progress_path()
    store = cc.CoverageStore()
    assert store.publish_current_run_id("old", 1)
    current = checkpoint.begin_pipeline_progress(
        path=path, run_id="old", policy_revision="policy", plan_revision="plan",
        upper_utc="2030-01-02T00:00:00Z", archive_date="2030-01-02", timezone_name="UTC",
    )
    history = tmp_path / "pipeline-history" / "old-1.json"
    history.parent.mkdir()
    history.write_bytes(b"prior")
    real_write = checkpoint._write_atomic

    def write(target, data, **kwargs):
        if target == history:
            if mode == "write":
                return types.SimpleNamespace(success=False)
            if data != "prior":
                return real_write(target, "changed", **kwargs)
        return real_write(target, data, **kwargs)

    monkeypatch.setattr(checkpoint, "_write_atomic", write)
    with pytest.raises(checkpoint.PipelineCheckpointUnavailable, match="history"):
        checkpoint.cancel_pipeline_progress(
            path=path, expected_run_id="old", expected_attempt=1,
            expected_generation=current["generation"], reason="synthetic cancellation",
        )
    assert checkpoint.read_pipeline_progress(path=path) == current
    assert store.current_run_claim() == ("old", 1)
    assert history.read_bytes() == b"prior"


@pytest.mark.parametrize("mode", ["guardrail", "permission", "generic", "superseded"])
def test_coverage_worker_exceptions_discard_and_refuse(tmp_path, monkeypatch, capsys, mode):
    from middleware.guardrails import GuardrailViolation

    cfg, output = _live_cov_fixture(tmp_path, monkeypatch)
    _live_cov_fixed_clock(monkeypatch)
    monkeypatch.setattr(pipeline, "_COLLECTION_BUDGET_MS", 8_000)

    def fetch(*args, **kwargs):
        if mode == "guardrail":
            raise GuardrailViolation("synthetic", "worker failed")
        if mode == "permission":
            raise PermissionError("worker failed")
        if mode == "generic":
            raise RuntimeError("worker failed")
        return args[0], [json.dumps(_live_cov_record("raw"))], 0.0, None

    monkeypatch.setattr(pipeline, "_fetch_one", fetch)
    if mode == "superseded":
        real_gate = pipeline._gate_pipeline_effect
        monkeypatch.setattr(pipeline, "_verify_calendar_binding",
                            lambda *_args: (_ for _ in ()).throw(PermissionError("binding failed")))
        calls = 0

        def admission(claim, start, deadline, effect):
            nonlocal calls
            calls += 1
            return real_gate(claim, start, deadline, effect) if calls <= 2 else pipeline._EFFECT_REFUSED

        monkeypatch.setattr(pipeline, "_gate_pipeline_effect", admission)
    assert pipeline.run_pipeline(cfg, since="2030-01-01T00:00:00Z",
                                 coverage_run_id=mode, output_path=output) == 3
    assert "raw" not in capsys.readouterr().out


def test_w09_gmail_cutoff_publishes_partial_coverage_and_retains_admitted(tmp_path, monkeypatch, capsys):
    from connectors import google_email

    monkeypatch.setenv("ARTHA_LOCAL_DIR", str(tmp_path))
    monkeypatch.setattr(pipeline, "_COLLECTION_BUDGET_MS", 8_000)
    cfg = {"connectors": {"gmail": {
        "enabled": True, "fetch": {
            "handler": "connectors.google_email", "account_ref": "owner@example.invalid",
            "account_scope": "personal", "collection": "mailbox", "subjects": ["owner"],
            "admission": {"allowed_sender_domains": ["example.invalid"], "work_label_ids": [],
                          "work_recipient_domains": [], "unknown_metadata": "hold"},
        }, "retry": {"max_attempts": 1},
    }}}
    _install_connector_policy(cfg)
    monkeypatch.setattr(pipeline, "load_auth_context", lambda _conn: {})
    monkeypatch.setattr(pipeline, "_load_handler", lambda _path: google_email)
    calls = []
    ids = [f"message-{i}" for i in range(64)]

    def request(operation, arguments, *, deadline, context):
        calls.append((operation, arguments.get("format"), deadline, time.monotonic()))
        if operation == "getProfile":
            return {"emailAddress": "owner@example.invalid"}
        if operation == "messages.list":
            return {"messages": [{"id": mid} for mid in ids]}
        mid = arguments["id"]
        if arguments["format"] == "metadata":
            time.sleep(.2)
        return {
            "id": mid, "threadId": mid, "historyId": "1", "internalDate": "1791968400000",
            "labelIds": ["INBOX"], "payload": {"headers": [
                {"name": "Subject", "value": "Synthetic"}, {"name": "From", "value": "sender@example.invalid"},
                {"name": "To", "value": "owner@example.invalid"},
                {"name": "Date", "value": "Wed, 14 Oct 2026 09:00:00 +0000"},
            ], "mimeType": "text/plain", "body": {"data": "SGVsbG8="}},
        }

    monkeypatch.setattr(google_email, "_request_with_retry", request)
    output = tmp_path / "pipeline_output.jsonl"
    assert pipeline.run_pipeline(cfg, since="2026-10-01T00:00:00Z",
                                 coverage_run_id="slow", output_path=output) == 3
    store = cc.CoverageStore()
    data = store.load()
    assert data["current_run"]["run_id"] == "slow"
    row = data["connectors"]["gmail"]["last_run"]
    assert row["status"] == "degraded"
    assert row["scopes"][0]["status"] == "truncated"
    assert "budget_exhausted" in row["scopes"][0]["reason"]
    assert 0 < row["records"] < len(ids)
    assert len([call for call in calls if call[1] == "metadata"]) < len(ids)
    assert all(call[2] == calls[0][2] for call in calls)
    assert all(call[3] < call[2] for call in calls), [
        (call[0], call[1], call[3] - call[2]) for call in calls if call[3] >= call[2]
    ]
    assert len(output.read_text().splitlines()) == row["records"]
    assert json.loads(output.with_name(output.name + ".meta.json").read_text())["status"] == "degraded"
    assert "superseded" not in capsys.readouterr().err


def test_w09_blocked_worker_discards_unprocessed_records_and_rejects_late_mutation(tmp_path, monkeypatch):
    monkeypatch.setenv("ARTHA_LOCAL_DIR", str(tmp_path))
    monkeypatch.setattr(pipeline, "_COLLECTION_BUDGET_MS", 8_000)
    cfg = {"connectors": {"gmail": {"enabled": True, "fetch": {"handler": "connectors.google_email"},
                                    "retry": {"max_attempts": 1}}}}
    _install_connector_policy(cfg)
    monkeypatch.setattr(pipeline, "load_auth_context", lambda _conn: {})
    calls = []

    class Handler:
        def fetch(self, **_kwargs):
            calls.append("early")
            yield {"id": "early", "source": "gmail", "subject": "Synthetic", "body": "Synthetic",
                   "date_iso": "2026-10-14T09:00:00Z"}
            time.sleep(6)
            calls.append("late")
            yield {"id": "late", "source": "gmail", "subject": "Synthetic", "body": "Synthetic",
                   "date_iso": "2026-10-14T09:00:00Z"}

    monkeypatch.setattr(pipeline, "_load_handler", lambda _path: Handler())
    output = tmp_path / "pipeline_output.jsonl"
    assert pipeline.run_pipeline(cfg, since="2026-10-01T00:00:00Z",
                                 coverage_run_id="blocked", output_path=output) == 3
    store = cc.CoverageStore()
    assert store.load()["current_run"]["run_id"] == "blocked"
    row = store.load()["connectors"]["gmail"]["last_run"]
    assert (row["status"], row["records"]) == ("degraded", 0)
    assert row["scopes"][0]["status"] == "truncated"
    assert output.read_text() == ""
    wait_for(lambda: calls == ["early", "late"], timeout=8)
    assert calls == ["early", "late"]
    assert store.load()["connectors"]["gmail"]["last_run"] == row


def test_w09_abandoned_retry_record_is_not_published_at_cutoff(tmp_path, monkeypatch):
    monkeypatch.setenv("ARTHA_LOCAL_DIR", str(tmp_path))
    monkeypatch.setattr(pipeline, "_COLLECTION_BUDGET_MS", 8_000)
    cfg = {"connectors": {"gmail": {"enabled": True, "fetch": {"handler": "connectors.google_email"},
                                    "retry": {"max_attempts": 1, "base_delay_seconds": 6}}}}
    _install_connector_policy(cfg)
    monkeypatch.setattr(pipeline, "load_auth_context", lambda _conn: {})
    calls = []

    class Handler:
        def fetch(self, **_kwargs):
            calls.append("fetch")
            if len(calls) == 1:
                yield {"id": "stale", "source": "gmail", "subject": "Synthetic", "body": "Synthetic",
                       "date_iso": "2026-10-14T09:00:00Z"}
                raise RuntimeError("synthetic retry")
            yield {"id": "current", "source": "gmail", "subject": "Synthetic", "body": "Synthetic",
                   "date_iso": "2026-10-14T09:00:00Z"}

    monkeypatch.setattr(pipeline, "_load_handler", lambda _path: Handler())
    output = tmp_path / "pipeline_output.jsonl"
    assert pipeline.run_pipeline(cfg, since="2026-10-01T00:00:00Z",
                                 coverage_run_id="retry", output_path=output) == 3
    row = cc.CoverageStore().load()["connectors"]["gmail"]["last_run"]
    assert (row["status"], row["records"]) == ("degraded", 0)
    assert row["scopes"][0]["status"] == "truncated"
    assert output.read_text() == ""
    assert calls == ["fetch"]


def test_w09_current_retry_keeps_only_its_records(tmp_path, monkeypatch):
    import threading

    monkeypatch.setenv("ARTHA_LOCAL_DIR", str(tmp_path))
    monkeypatch.setattr(pipeline, "_COLLECTION_BUDGET_MS", 8_000)
    cfg = {"connectors": {"gmail": {"enabled": True, "fetch": {"handler": "connectors.google_email"},
                                    "retry": {"max_attempts": 1, "base_delay_seconds": 0}}}}
    _install_connector_policy(cfg)
    monkeypatch.setattr(pipeline, "load_auth_context", lambda _conn: {})
    calls = []
    current_accepted = threading.Event()
    real_accept = cc.CoverageCollector.accept

    def accept(self, name, line, attempt):
        real_accept(self, name, line, attempt)
        if name == "gmail" and attempt == 1 and json.loads(line)["id"] == "current":
            current_accepted.set()

    monkeypatch.setattr(cc.CoverageCollector, "accept", accept)

    class Handler:
        def fetch(self, **_kwargs):
            calls.append("fetch")
            if len(calls) == 1:
                yield {"id": "stale", "source": "gmail", "subject": "Synthetic", "body": "Synthetic",
                       "date_iso": "2026-10-14T09:00:00Z"}
                raise RuntimeError("synthetic retry")
            yield {"id": "current", "source": "gmail", "subject": "Synthetic", "body": "Synthetic",
                   "date_iso": "2026-10-14T09:00:00Z"}
            assert current_accepted.wait(2)

    monkeypatch.setattr(pipeline, "_load_handler", lambda _path: Handler())
    output = tmp_path / "pipeline_output.jsonl"
    assert pipeline.run_pipeline(cfg, since="2026-10-01T00:00:00Z",
                                 coverage_run_id="retry-current", output_path=output) == 0
    assert current_accepted.is_set()
    row = cc.CoverageStore().load()["connectors"]["gmail"]["last_run"]
    assert (row["status"], row["records"]) == ("complete", 1)
    assert [json.loads(line)["id"] for line in output.read_text().splitlines()] == ["current"]
    assert len(calls) == 2


def test_w09_cutoff_signals_workers_and_discards_late_completion(tmp_path, monkeypatch):
    import threading

    monkeypatch.setenv("ARTHA_LOCAL_DIR", str(tmp_path))
    monkeypatch.setattr(pipeline, "_COLLECTION_BUDGET_MS", 8_000)
    monkeypatch.setattr(pipeline, "_WORKER_DRAIN_SECONDS", .1, raising=False)
    cfg = {"connectors": {"gmail": {"enabled": True, "fetch": {"handler": "connectors.google_email"},
                                    "retry": {"max_attempts": 0}}}}
    _install_connector_policy(cfg)
    monkeypatch.setattr(pipeline, "load_auth_context", lambda _conn: {})
    started = threading.Event()
    release = threading.Event()
    returned = threading.Event()
    controls = []
    real_fetch = pipeline._fetch_one

    def fetch(*args, **kwargs):
        controls.append(kwargs.get("cancel_event"))
        return real_fetch(*args, **kwargs)

    class Handler:
        def fetch(self, **_kwargs):
            started.set()
            release.wait(10)
            returned.set()
            yield {"id": "late", "source": "gmail", "subject": "Synthetic", "body": "Synthetic",
                   "date_iso": "2026-10-14T09:00:00Z"}

    monkeypatch.setattr(pipeline, "_load_handler", lambda _path: Handler())
    monkeypatch.setattr(pipeline, "_fetch_one", fetch)
    output = tmp_path / "pipeline_output.jsonl"
    try:
        assert pipeline.run_pipeline(cfg, since="2026-10-01T00:00:00Z",
                                     coverage_run_id="late", output_path=output) == 3
        assert started.is_set() and not returned.is_set()
        assert len(controls) == 1 and controls[0] is not None and controls[0].is_set()
        row = cc.CoverageStore().load()["connectors"]["gmail"]["last_run"]
        assert (row["status"], row["records"]) == ("degraded", 0)
        assert output.read_text() == ""
        release.set()
        assert returned.wait(2)
        assert cc.CoverageStore().load()["connectors"]["gmail"]["last_run"] == row
        assert output.read_text() == ""
    finally:
        release.set()


def test_cancel_releases_matching_partial_coverage_claim(tmp_path, monkeypatch):
    import checkpoint

    monkeypatch.setenv("ARTHA_LOCAL_DIR", str(tmp_path))
    path = pipeline._progress_path()
    store = cc.CoverageStore()
    assert store.publish_current_run_id("old", 1)
    store.run_record_path().unlink()
    current = checkpoint.begin_pipeline_progress(
        path=path, run_id="old", policy_revision="policy", plan_revision="plan",
        upper_utc="2030-01-02T00:00:00Z", archive_date="2030-01-02", timezone_name="UTC",
    )
    assert checkpoint.cancel_pipeline_progress(
        path=path, expected_run_id="old", expected_attempt=1,
        expected_generation=current["generation"], reason="synthetic cancellation",
    )["phase"] == "cancelled"
    assert checkpoint.read_pipeline_progress(path=path) is None
    assert store.run_identity_state() is None


def test_dry_run_leaves_frozen_scope_without_false_failure(tmp_path, monkeypatch):
    monkeypatch.setenv("ARTHA_LOCAL_DIR", str(tmp_path))
    monkeypatch.setattr(pipeline, "_load_handler", lambda _path: object())
    monkeypatch.setattr(pipeline, "load_auth_context", lambda _conn: {})
    cfg = {"connectors": {"gmail": {
        "enabled": True,
        "fetch": {"handler": "connectors.google_email"},
    }}}

    assert pipeline.run_pipeline(
        cfg, since="2026-10-10T00:00:00Z", dry_run=True,
    ) == 0
    assert not (tmp_path / "connector_coverage.json").exists()


def test_any_handler_initialization_exception_is_stored_as_unavailable(
    tmp_path, monkeypatch,
):
    monkeypatch.setenv("ARTHA_LOCAL_DIR", str(tmp_path))
    monkeypatch.setattr(
        pipeline, "_load_handler",
        lambda _path: (_ for _ in ()).throw(ValueError("synthetic initialization failure")),
    )
    cfg = {"connectors": {"gmail": {
        "enabled": True,
        "fetch": {"handler": "connectors.google_email"},
    }}}
    _install_connector_policy(cfg)

    assert pipeline.run_pipeline(cfg, since="2026-10-10T00:00:00Z") == 3

    line = cc.line_from_store(
        cc.CoverageStore(tmp_path / "connector_coverage.json"),
        now="2026-10-10T00:01:00Z",
    )
    assert "gmail unavailable" in line
    assert "synthetic initialization failure" in line
    assert "all required sources checked" not in line


def test_failed_current_selection_update_never_uses_old_all_clear(tmp_path, monkeypatch):
    path = tmp_path / "connector_coverage.json"
    store = cc.CoverageStore(path)
    old = cc.CoverageCollector(["old_calendar"])
    old.add(cc.ConnectorRun("old_calendar", 2, 0, [], None, [], 0.0))
    pipeline._record_coverage(
        old, store, at="2026-10-01T00:00:00Z", run_id="synthetic-old",
    )
    current = cc.CoverageCollector(["gmail"])
    current.add(cc.ConnectorRun("gmail", 0, 0, [], "synthetic provider failure", [], 0.0))
    monkeypatch.setattr(
        store, "mark_current",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(OSError("synthetic selection failure")),
    )

    pipeline._record_coverage(
        current, store, at="2026-10-10T00:00:00Z", run_id="synthetic-current",
    )

    line = cc.line_from_store(
        store, now="2026-10-10T00:01:00Z", current_run_id="synthetic-current",
    )
    assert "current run" in line
    assert "old_calendar" not in line
    assert "all required sources checked" not in line


def test_first_write_failure_cannot_show_prior_all_clear(tmp_path, monkeypatch):
    store = cc.CoverageStore(tmp_path / "connector_coverage.json")
    old = cc.CoverageCollector(["gmail"])
    old.add(cc.ConnectorRun("gmail", 2, 0, [], None, [], 0.0))
    pipeline._record_coverage(
        old, store, at="2026-10-01T00:00:00Z", run_id="synthetic-old",
    )
    current = cc.CoverageCollector(["gmail"])
    current.add(cc.ConnectorRun("gmail", 0, 0, [], "synthetic auth failure", [], 0.0))
    monkeypatch.setattr(
        store, "_write",
        lambda _data: (_ for _ in ()).throw(OSError("synthetic first write failure")),
    )

    pipeline._record_coverage(
        current, store, at="2026-10-10T00:00:00Z", run_id="synthetic-current",
    )

    line = cc.line_from_store(
        store, now="2026-10-10T00:01:00Z", current_run_id="synthetic-current",
    )
    assert "synthetic auth failure" not in line
    assert "current run" in line
    assert "all required sources checked" not in line


@pytest.mark.parametrize("entry_present", [False, True])
def test_current_run_inventory_missing_outcome_is_incomplete(tmp_path, entry_present):
    inventory = [{"scope": "calendar_ids.primary", "key": "synthetic-key"}]
    data = {
        "generated_at": "2026-10-10T00:00:00Z",
        "latest_record_run_id": "synthetic-current",
        "current_run": {
            "at": "2026-10-10T00:00:00Z",
            "run_id": "synthetic-current",
            "inventory": {"google_calendar": inventory},
        },
        "connectors": {},
    }
    if entry_present:
        data["connectors"]["google_calendar"] = {
            "last_run": {
                "at": "2026-10-10T00:00:00Z",
                "run_id": "synthetic-current",
                "status": "complete",
                "records": 0,
                "rejected": 0,
                "reasons": [],
                "error": None,
                "scopes": [],
            },
        }
    path = tmp_path / "connector_coverage.json"
    path.write_text(json.dumps(data), encoding="utf-8")

    line = cc.line_from_store(
        cc.CoverageStore(path), now="2026-10-10T00:01:00Z",
    )

    assert "no all-clear" in line
    assert "all required sources checked" not in line
    assert "unavailable" in line or "incomplete" in line


def test_success_and_preworker_failure_create_partial_stored_line(tmp_path, monkeypatch):
    monkeypatch.setenv("ARTHA_LOCAL_DIR", str(tmp_path))
    handler = _Handler([_cal(1)])

    def load(path):
        if path == "connectors.google_email":
            raise RuntimeError("synthetic mail initialization failure")
        return handler

    monkeypatch.setattr(pipeline, "_load_handler", load)
    monkeypatch.setattr(pipeline, "load_auth_context", lambda _conn: {})
    cfg = {"connectors": {
        "gmail": {
            "enabled": True,
            "fetch": {"handler": "connectors.google_email"},
        },
        "google_calendar": {
            "enabled": True,
            "fetch": {"handler": "connectors.google_calendar"},
        },
    }}

    assert pipeline.run_pipeline(cfg, since="2026-10-10T00:00:00Z") == 3

    line = cc.line_from_store(
        cc.CoverageStore(tmp_path / "connector_coverage.json"),
        now="2026-10-10T00:01:00Z",
    )
    assert "gmail unavailable" in line
    assert "google_calendar ok" not in line
    assert "no all-clear" in line


def test_unfiltered_platform_skip_does_not_block_success(tmp_path, monkeypatch):
    monkeypatch.setenv("ARTHA_LOCAL_DIR", str(tmp_path))
    monkeypatch.setattr(pipeline.platform, "system", lambda: "windows")
    monkeypatch.setattr(pipeline, "_load_handler", lambda _path: _Handler([]))
    monkeypatch.setattr(pipeline, "load_auth_context", lambda _conn: {})

    store = cc.CoverageStore(tmp_path / "connector_coverage.json")
    prior_id = "synthetic-verified-prior"
    window_start = "2026-10-01T00:00:00Z"
    window_end = "2026-10-10T00:00:00Z"
    scope_revision = "gmail-mailbox"
    store.publish_current_run_id(prior_id)
    store.record(
        cc.ConnectorRun(
            "gmail", 2, 0, [], None,
            [cc.ScopeResult("mailbox", "complete", records=2)],
            elapsed=0.0,
            run_id=prior_id,
            window_start=window_start,
            window_end=window_end,
            scope_revision=scope_revision,
            coverage_gap="no prior verified coverage",
        ),
        at="2026-10-10T00:00:00Z",
        run_id=prior_id,
    )
    snapshot_digest = hashlib.sha256(b"synthetic-prior-snapshot").hexdigest()
    store.bind_run_snapshot(
        ["gmail"], run_id=prior_id, attempt=1, descriptor_sha256=snapshot_digest,
    )
    interval = {
        "connector": "gmail",
        "run_id": prior_id,
        "installation": str(store.path.parent.resolve()),
        "window_start": window_start,
        "window_end": window_end,
        "scope_revision": scope_revision,
    }
    receipts = {
        "snapshot": {
            "status": "complete",
            "run_id": prior_id,
            "attempt": 1,
            "snapshot_sha256": snapshot_digest,
            "installation": str(store.path.parent.resolve()),
            "disposition": "applied",
            "revision": "synthetic-snapshot",
            "intervals": [interval],
        },
        "email_classifier": {
            "status": "complete",
            "run_id": prior_id,
            "attempt": 1,
            "snapshot_sha256": snapshot_digest,
            "installation": str(store.path.parent.resolve()),
            "disposition": "applied",
            "revision": "synthetic-classifier",
            "intervals": [interval],
        },
    }
    assert store.apply_verified_interval(
        "gmail",
        window_start=window_start,
        window_end=window_end,
        scope_revision=scope_revision,
        destination_receipts=receipts,
        run_id=prior_id,
    )
    store.mark_current(
        {"gmail": [{"scope": "mailbox", "key": "gmail-mailbox"}]},
        at="2026-10-10T00:00:00Z",
        run_id=prior_id,
    )

    cfg = {"connectors": {
        "gmail": {
            "enabled": True,
            "fetch": {"handler": "connectors.google_email"},
        },
        "mac_calendar": {
            "enabled": True,
            "ownership": "personal",
            "operation": "fetch",
            "run_on": "darwin",
            "fetch": {"handler": "connectors.google_calendar"},
        },
    }}
    _install_connector_policy(cfg)

    assert pipeline.run_pipeline(cfg, since="2026-10-10T00:00:00Z") == 0

    line = cc.line_from_store(
        store,
        now="2026-10-10T00:01:00Z",
    )
    assert "all required sources checked" in line
    assert "no prior verified coverage" not in line
    assert "mac_calendar unavailable" not in line


def test_all_unrequested_platform_skips_replace_prior_all_clear(tmp_path, monkeypatch):
    monkeypatch.setenv("ARTHA_LOCAL_DIR", str(tmp_path))
    monkeypatch.setattr(pipeline.platform, "system", lambda: "windows")
    store = cc.CoverageStore(tmp_path / "connector_coverage.json")
    old = cc.CoverageCollector(["gmail"])
    old.add(cc.ConnectorRun("gmail", 2, 0, [], None, [], 0.0))
    pipeline._record_coverage(
        old, store, at="2026-10-01T00:00:00Z", run_id="synthetic-old",
    )
    cfg = {"connectors": {"mac_calendar": {
        "enabled": True,
        "ownership": "personal",
        "operation": "fetch",
        "run_on": "darwin",
        "fetch": {"handler": "connectors.google_calendar"},
    }}}

    assert pipeline.run_pipeline(cfg, since="2026-10-10T00:00:00Z") == 0

    data = store.load()
    assert data["connectors"]["mac_calendar"]["last_run"]["status"] == "expected_skip"
    line = cc.line_from_store(
        store, now="2026-10-10T00:01:00Z",
        current_run_id=data["current_run"]["run_id"],
    )
    assert "expected skip" in line
    assert "all required sources checked" not in line


def test_all_skipped_run_ignores_sentinel_cleanup_failure(tmp_path, monkeypatch):
    monkeypatch.setenv("ARTHA_LOCAL_DIR", str(tmp_path))
    monkeypatch.setattr(pipeline.platform, "system", lambda: "windows")
    monkeypatch.setattr(pipeline, "default_installation_dir", lambda: tmp_path)
    cfg = {"connectors": {"mac_calendar": {
        "enabled": True,
        "ownership": "personal",
        "operation": "fetch",
        "run_on": "darwin",
        "fetch": {"handler": "connectors.google_calendar"},
    }}}
    original_unlink = Path.unlink

    def unlink(path, *args, **kwargs):
        if path.name == "pipeline-running.lock":
            raise OSError("synthetic sentinel cleanup failure")
        return original_unlink(path, *args, **kwargs)

    monkeypatch.setattr(Path, "unlink", unlink)

    assert pipeline.run_pipeline(cfg, since="2026-10-10T00:00:00Z") == 0
    assert (tmp_path / "connector_coverage.json").exists()


def test_generic_scope_keeps_worker_reported_detail():
    inventory = cc.configured_inventory([{
        "name": "synthetic_connector",
        "fetch": {"handler": "connectors.synthetic"},
    }])
    collector = cc.CoverageCollector(inventory)
    collector.add(cc.ConnectorRun(
        "synthetic_connector", 0, 0, [], None,
        [cc.ScopeResult("calendar:family", "failed", reason="403 forbidden")], 0.0,
    ))

    run = collector.runs[0]
    assert run.status() == "degraded"
    assert "calendar:family failed" in run.describe()
    assert run.scopes == [
        cc.ScopeResult(
            "calendar:family", "failed", reason="403 forbidden",
            key=inventory["synthetic_connector"][0].key,
        ),
    ]


def test_fetch_output_preserves_jsonl_records(tmp_path, monkeypatch):
    import context_offloader

    monkeypatch.setattr(pipeline, "_load_handler", lambda _: _Handler([_cal(1), _cal(2)]))
    monkeypatch.setattr(
        pipeline, "load_auth_context",
        lambda _: {"account_identity": "synthetic-owner@example.invalid"},
    )
    monkeypatch.setattr(context_offloader, "compact_phase_output",
                        lambda *args, **kwargs: "COMPACTION HELD: fetch — ImportError")
    cfg = _selected_calendar_cfg()
    output = tmp_path / "local" / "pipeline_output.jsonl"

    assert pipeline.run_pipeline(
        cfg, since="2026-10-10T00:00:00Z", output_path=output,
        confirm_scope=True, scope_verifier=_confirmed,
        owner_os_account="synthetic-os-owner",
    ) == 0

    records = [json.loads(line) for line in output.read_text(encoding="utf-8").splitlines()]
    assert [record["id"] for record in records] == ["evt1", "evt2"]
    meta = json.loads(output.with_name(output.name + ".meta.json").read_text(encoding="utf-8"))
    assert meta["status"] == "complete"
    assert meta["jsonl_size"] == output.stat().st_size
    from lib.local_paths import pipeline_snapshot_sha256
    assert meta["jsonl_sha256"] == pipeline_snapshot_sha256(output)


def _run_verified_action_status(
    tmp_path,
    monkeypatch,
    *,
    list_rc: int = 0,
    malformed: bool = False,
    actions_disabled: bool = False,
    list_calls: list | None = None,
) -> str:
    import action_orchestrator as orch
    import lib.telemetry as telemetry

    if actions_disabled:
        (tmp_path / "config").mkdir(exist_ok=True)
        (tmp_path / "config" / "artha_config.yaml").write_text(
            "harness:\n  actions:\n    enabled: false\n", encoding="utf-8",
        )
    monkeypatch.setenv("ARTHA_LOCAL_DIR", str(tmp_path / "local"))
    monkeypatch.setattr(pipeline, "_REPO_ROOT", tmp_path)
    monkeypatch.setattr(pipeline, "_SCRIPTS_DIR", SCRIPTS)
    monkeypatch.setattr(
        pipeline, "_CHECKPOINT_JSON", tmp_path / "local" / "pipeline-checkpoint.json",
    )
    monkeypatch.setattr(telemetry, "set_session_id", lambda *_args: None)
    monkeypatch.setattr(telemetry, "emit", lambda *_args, **_kwargs: None)
    _action_auth_fixtures(monkeypatch)

    def list_actions(_root: Path, **_kwargs) -> int:
        if list_calls is not None:
            list_calls.append(_root)
        if malformed:
            b"\xff".decode("utf-8")
        print("PENDING ACTIONS (3) \U0001f680")
        print("LIST DIAGNOSTIC \u26a0", file=sys.stderr)
        return list_rc

    monkeypatch.setattr(orch, "cmd_list", list_actions)
    cfg = _selected_calendar_cfg()
    _install_connector_policy(cfg)
    monkeypatch.setattr(pipeline, "_load_connectors_for_route", lambda _args: cfg)
    monkeypatch.setattr(pipeline, "_load_handler", lambda _: _Handler([_cal(1)]))
    monkeypatch.setattr(
        pipeline, "load_auth_context",
        lambda _: {"account_identity": "synthetic-owner@example.invalid"},
    )
    args = pipeline._parse_args([
        "--source", "google_calendar",
        "--confirm-scope",
        "--calendar-id", "calendar-owner",
        "--since", "2030-01-01T00:00:00Z",
        "--output", "pipeline_output.jsonl",
    ])
    args.scope_verifier = _confirmed
    args.owner_os_account = "synthetic-os-owner"

    assert pipeline._main(args) == 0
    snapshot_paths = list(tmp_path.rglob("pipeline_output.jsonl"))
    assert snapshot_paths
    for path in snapshot_paths:
        assert all(
            json.loads(line)
            for line in path.read_bytes().decode("utf-8").splitlines()
        )
    return (tmp_path / "tmp" / "action_layer_status.txt").read_text(encoding="utf-8")


@pytest.mark.parametrize("list_rc,malformed,legacy_console", [
    (0, False, False), (4, False, False), (0, True, False), (0, False, True),
])
def test_pipeline_action_status_preserves_unicode_with_legacy_encoding(
    tmp_path, monkeypatch, list_rc, malformed, legacy_console,
):
    console = None
    if legacy_console:
        console = io.BytesIO()
        legacy_stdout = io.TextIOWrapper(
            console, encoding="cp1252", errors="strict", write_through=True,
        )
        monkeypatch.setattr(sys, "stdout", legacy_stdout)
    status = _run_verified_action_status(
        tmp_path, monkeypatch, list_rc=list_rc, malformed=malformed,
    )
    if malformed:
        assert status.startswith("FAILED | UnicodeDecodeError:")
        return
    assert "PREPARED | proposals=1 | 1 new proposals | 3 pending" in status
    assert "Proposals queued: 1" in status
    assert "PENDING ACTIONS (3) \U0001f680" in status
    assert "LIST DIAGNOSTIC \u26a0" in status
    assert (f" | DEGRADED list_rc={list_rc}" in status) is (list_rc != 0)
    if legacy_console:
        assert console is not None
        assert b"?" not in console.getvalue()


def test_rl1_refused_preparation_never_opens_the_action_queue(tmp_path, monkeypatch):
    calls = []
    status = _run_verified_action_status(
        tmp_path, monkeypatch, actions_disabled=True, list_calls=calls,
    )

    assert status.startswith("REFUSED_ACTION_PERMISSION")
    assert calls == []
    assert not list(tmp_path.rglob("actions.db"))


@pytest.mark.parametrize("existing", [False, True])
def test_personal_pipeline_does_not_create_or_modify_work_pulse(tmp_path, monkeypatch, existing):
    from schemas.bridge_schemas import make_work_load_pulse

    pulse = tmp_path / "state" / "bridge" / "work_load_pulse.json"
    pulse.parent.mkdir(parents=True)
    original = json.dumps(make_work_load_pulse("2026-03-16", 6.5, 2, 0.4, 0)).encode()
    if existing:
        pulse.write_bytes(original)
    monkeypatch.setattr(pipeline, "_REPO_ROOT", tmp_path)
    monkeypatch.setattr(pipeline, "_load_handler", lambda _: _Handler([_cal(1)]))
    monkeypatch.setattr(
        pipeline, "load_auth_context",
        lambda _: {"account_identity": "synthetic-owner@example.invalid"},
    )
    cfg = _selected_calendar_cfg()
    assert pipeline.run_pipeline(
        cfg, since="2026-03-10T00:00:00Z", confirm_scope=True,
        scope_verifier=_confirmed, owner_os_account="synthetic-os-owner",
    ) == 0
    assert pulse.exists() is existing
    if existing:
        assert pulse.read_bytes() == original


def test_missing_outlookctl_is_unavailable(monkeypatch):

    from connectors import outlookctl_bridge

    monkeypatch.setattr("platform.system", lambda: "Windows")
    monkeypatch.setattr(outlookctl_bridge, "_find_outlookctl", lambda: None)
    (_name, lines, _elapsed, error), collector = _run(outlookctl_bridge, name="outlookctl_bridge")

    assert lines == [] and error and "not found" in error
    assert collector.runs[0].status() == "unavailable"
    assert collector.runs[0].quiet_claim_allowed() is False

    monkeypatch.setattr(pipeline, "load_auth_context", lambda _: {})
    cfg = {"connectors": {"outlookctl_bridge": {
        "enabled": True,
        "fetch": {"handler": "connectors.outlookctl_bridge"},
        "retry": {"max_attempts": 0},
    }}}

    assert pipeline.run_pipeline(cfg, since="2026-10-10T00:00:00Z") == 0


@pytest.mark.parametrize("first,second,expected,failed", [
    ([_cal(1)], [_cal(1), _cal(2)], [_cal(1), _cal(2)], False),
    ([_cal(1)], [_cal(2)], [_cal(2)], False),
    ([_cal(1)], [], [], False),
    ([_cal(1)], [_cal(1), _cal(2)], [_cal(1), _cal(2)], True),
])
def test_retry_publishes_successful_snapshot_without_replaying_failed_prefix(first, second, expected, failed):
    from unittest.mock import Mock

    handler = Mock()
    handler.fetch.side_effect = [
        _Handler(first, raises=RuntimeError("503 temporary outage")).fetch(),
        _Handler(second, raises=RuntimeError("503 temporary outage") if failed else None).fetch(),
    ]
    collector = cc.CoverageCollector()

    _name, lines, _elapsed, error = pipeline._fetch_one(
        "google_calendar", handler, {}, {},
        {"max_attempts": 1, "base_delay_seconds": 0.0, "max_delay_seconds": 0.0},
        since="2026-10-10T00:00:00Z", coverage=collector,
    )

    assert [json.loads(line)["id"] for line in lines] == [record["id"] for record in expected]
    assert bool(error) is failed
    assert handler.fetch.call_count == 2
    assert collector.runs[0].records == len(expected)


# ── --exclude-source prerequisite ────────────────────────────────────────

def _cfg():
    return {"connectors": {
        "gmail": {"enabled": True, "type": "email", "surface": "personal", "fetch": {"handler": "connectors.google_email"}},
        "google_calendar": {"enabled": True, "type": "calendar", "surface": "personal", "fetch": {"handler": "connectors.google_calendar"}},
        "rss": {"enabled": True, "type": "feed", "surface": "personal", "operation": "fetch", "fetch": {"handler": "connectors.rss_feed"}},
    }}


def test_exclude_source_removes_named_connectors_after_include_filter():
    names = lambda c: sorted(x["name"] for x in c)    # noqa: E731
    assert names(pipeline._enabled_connectors(_cfg(), None)) == ["gmail", "google_calendar", "rss"]
    assert names(pipeline._enabled_connectors(_cfg(), None, ["google_calendar"])) == ["gmail", "rss"]
    assert names(pipeline._enabled_connectors(_cfg(), ["gmail", "rss"], ["rss"])) == ["gmail"]
    assert names(pipeline._enabled_connectors(_cfg(), None, [])) == ["gmail", "google_calendar", "rss"]


def test_dispatch_selection_requires_fetch_operation():
    cfg = {"connectors": {"synthetic_other": {
        "enabled": True,
        "ownership": "personal",
        "operation": "other",
        "fetch": {"handler": "connectors.google_email"},
    }}}
    assert pipeline._enabled_connectors(cfg, None) == []


def test_import_recheck_requires_fetch_operation(tmp_path, monkeypatch):
    monkeypatch.setenv("ARTHA_LOCAL_DIR", str(tmp_path))
    cfg = {"connectors": {"synthetic_other": {
        "enabled": True,
        "ownership": "personal",
        "operation": "invalid",
        "fetch": {"handler": "connectors.google_email"},
    }}}
    _install_connector_policy(cfg)
    monkeypatch.setattr(
        pipeline,
        "_load_handler",
        lambda _handler: (_ for _ in ()).throw(
            AssertionError("non-fetch connector reached import")
        ),
    )

    assert pipeline.run_pipeline(
        cfg, since="2026-10-10T00:00:00Z", source_filter=["synthetic_other"]
    ) == 3
    entry = cc.CoverageStore(tmp_path / "connector_coverage.json").load()[
        "connectors"
    ]["synthetic_other"]
    assert entry["last_run"]["error"] == "unsupported_scope"


def test_s5_available_connector_excluded_by_dispatch_is_unauthorized(tmp_path, monkeypatch):
    monkeypatch.setenv("ARTHA_LOCAL_DIR", str(tmp_path))
    cfg = {"connectors": {"gmail": {"enabled": True, "ownership": "personal", "operation": "fetch",
                                     "run_on": platform.system().title(), "fetch": {
        "handler": "connectors.google_email",
    }}}}
    _install_connector_policy(cfg)
    assert pipeline.run_pipeline(cfg, since="2026-10-10T00:00:00Z") == 3
    assert cc.CoverageStore().load()["connectors"]["gmail"]["last_run"]["error"] == "unauthorized"


def test_exclude_source_cli_flag_is_parsed(monkeypatch):
    seen = {}

    def fake_run(cfg, **kw):
        seen.update(kw)
        return 0
    monkeypatch.setattr(pipeline, "run_pipeline", fake_run)
    monkeypatch.setattr(pipeline, "load_connectors_config", lambda: _cfg())
    rc = pipeline.main(["--exclude-source", "google_calendar", "--exclude-source", "rss", "--since", "2026-10-01T00:00:00Z"])
    assert rc == 0 and seen["exclude_sources"] == ["google_calendar", "rss"]


def _calendar_event(**overrides):
    event = {
        "id": "e1", "source": "google_calendar", "account": "a@example.invalid",
        "calendar_id": "c", "grant_revision": "g", "title": "T",
        "start": "2030-01-01", "end": "2030-01-02",
        "version": "2030-01-01T00:00:00Z", "status": "confirmed", "all_day": True,
    }
    event.update(overrides)
    return event


_CALENDAR_BASE = "# Calendar\n\n## Upcoming Events\n"
_CALENDAR_KEY = b"0123456789abcdef"


def _reconcile(content, *events):
    import calendar_writer
    return calendar_writer.reconcile_records(content, list(events), _CALENDAR_KEY)


def test_calendar_reconciliation_orders_revisions_and_cancellations():
    import calendar_writer

    live, degraded = _reconcile(_CALENDAR_BASE, _calendar_event(delta_position=1))
    assert degraded == 0 and live.count("artha-calendar:managed") == 1
    newer, _ = _reconcile(live, _calendar_event(delta_position=2, title="T2"))
    assert "T2" in newer
    assert _reconcile(newer, _calendar_event(delta_position=1))[0] == newer
    cancelled, _ = _reconcile(newer, _calendar_event(delta_position=3, status="cancelled"))
    assert cancelled.count("cancelled:v1") == 1
    again, _ = _reconcile(cancelled, _calendar_event(delta_position=4, status="cancelled"))
    assert again.count("cancelled:v1") == 1
    revived, _ = _reconcile(cancelled, _calendar_event(delta_position=5, title="Back"))
    assert "Back" in revived and revived.count("cancelled:v1") == 0
    assert _reconcile(cancelled, _calendar_event(delta_position=2))[0] == cancelled
    fresh, degraded = _reconcile(
        _CALENDAR_BASE, _calendar_event(delta_position=1, status="cancelled"),
    )
    assert degraded == 1 and fresh.count("cancelled:v1") == 1
    with pytest.raises(calendar_writer.ReconciliationError, match="ambiguous"):
        _reconcile(cancelled, _calendar_event(version="2031-01-01T00:00:00Z"))
    duplicate = cancelled + cancelled[cancelled.index("<!-- artha-calendar:cancelled"):]
    with pytest.raises(calendar_writer.ReconciliationError, match="collision"):
        _reconcile(duplicate, _calendar_event(delta_position=9))


@pytest.mark.parametrize("second", [
    {"version": "2031-01-01T00:00:00Z"},
    {"delta_position": 2, "title": "Changed"},
])
def test_calendar_reconciliation_refuses_incomparable_revisions(second):
    import calendar_writer

    first, _ = _reconcile(_CALENDAR_BASE, _calendar_event(delta_position=2))
    with pytest.raises(calendar_writer.ReconciliationError, match="incomparable"):
        _reconcile(first, _calendar_event(**second))
    opaque, _ = _reconcile(_CALENDAR_BASE, _calendar_event(version="opaque-1"))
    with pytest.raises(calendar_writer.ReconciliationError, match="incomparable"):
        _reconcile(opaque, _calendar_event(version="opaque-2"))


def test_calendar_reconciliation_insert_locations_and_legacy_overlap():
    past, _ = _reconcile("# Calendar\n\n## Past Events\n", _calendar_event(delta_position=1))
    assert past.index("artha-calendar:managed") < past.index("## Past Events")
    appended, _ = _reconcile("# Calendar\n", _calendar_event(delta_position=1))
    assert "## Upcoming Events" in appended
    legacy = _CALENDAR_BASE + "\n- **T**\n  - Date: 2030-01-01\n"
    assert _reconcile(legacy, _calendar_event(delta_position=1))[1] == 1


@pytest.mark.parametrize("event,message", [
    ({"recurring": True}, "occurrence_id"),
    ({"version": ""}, "version"),
])
def test_calendar_occurrence_refusals(event, message):
    import calendar_writer

    with pytest.raises(ValueError, match=message):
        calendar_writer._occurrence(_calendar_event(**event), _CALENDAR_KEY)


def test_calendar_revision_kinds():
    import calendar_writer

    assert calendar_writer._revision(_calendar_event(delta_position=3)) == ("position", "3")
    assert calendar_writer._revision(
        _calendar_event(updated="2030-01-02T00:00:00Z")
    ) == ("time", "2030-01-02T00:00:00Z")


@pytest.mark.parametrize("meta,message", [
    ("{", "invalid"),
    ('{"ref": "x"}', "unknown shape"),
    ('{"ref":"zz","revision":"1","revision_kind":"time","content_hmac":"h"}', "reference"),
])
def test_calendar_managed_metadata_refusals(meta, message):
    import calendar_writer

    with pytest.raises(calendar_writer.ReconciliationError, match=message):
        calendar_writer._parse_meta(meta)


def test_calendar_annotations_keep_owner_text_in_each_block_shape():
    import calendar_writer

    assert calendar_writer._annotations(
        "<!-- artha-calendar:cancelled:v1 x -->\nowner\n"
    ) == ["owner\n"]
    assert calendar_writer._annotations(
        "<!-- artha-calendar:managed:v1 x -->\ng1\ng2\ng3\nowner\n"
        "<!-- artha-calendar:end -->\n"
    ) == ["owner\n"]


def test_calendar_link_key_validation_and_keyring(tmp_path, monkeypatch):
    import calendar_writer
    from catchup_core import crypto
    from tests.catchup_core.core_helpers import FakeKeyring

    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("USERPROFILE", str(tmp_path))
    with pytest.raises(calendar_writer.ReconciliationError, match="16 bytes"):
        calendar_writer._load_link_key(b"short")
    keyring = FakeKeyring()
    provider = crypto.KeyringKeyProvider("artha-ledger-ids", backend=keyring)
    provider.key(provider.current_version())
    monkeypatch.setattr(crypto, "system_keyring", lambda: keyring)
    assert len(calendar_writer._load_link_key(None)) >= 16


def test_calendar_default_scope_verifier_requires_the_stored_grant(monkeypatch):
    import calendar_writer

    stored = {}
    fake = types.ModuleType("google_auth")
    fake.load_stored_token = lambda _name: stored.get("info")
    monkeypatch.setitem(sys.modules, "google_auth", fake)
    verify = calendar_writer._default_scope_verifier
    assert verify("a@example.invalid", {"c"}, "g") is False
    stored["info"] = {
        "account": "A@example.invalid", "calendar_ids": ["c", "d"], "grant_revision": "g",
    }
    assert verify("a@example.invalid", {"c"}, "g") is True
    stored["info"]["grant_revision"] = "other"
    assert verify("a@example.invalid", {"c"}, "g") is False


def _published_calendar(tmp_path, monkeypatch, request, **options):
    import calendar_writer
    from tests.catchup_core.calendar_publication import publish_calendar_snapshot

    local = tmp_path / "local"
    monkeypatch.setenv("ARTHA_LOCAL_DIR", str(local))
    snapshot = publish_calendar_snapshot(local, pipeline._CONNECTORS_YAML, **options)
    calendar_file = tmp_path / "calendar.md"
    calendar_file.write_text(_CALENDAR_BASE, encoding="utf-8")
    monkeypatch.setattr(calendar_writer, "CALENDAR_FILE", calendar_file)
    monkeypatch.setattr(calendar_writer, "STATE_DIR", tmp_path)
    return calendar_writer, snapshot, calendar_file


def _calendar_run(calendar_writer, snapshot, **kwargs):
    return calendar_writer.run(
        input_path=snapshot, link_key=_CALENDAR_KEY,
        scope_verifier=lambda *_args: True, **kwargs,
    )


def test_calendar_run_dry_run_leaves_the_file_alone(
    tmp_path, monkeypatch, request, capsys,
):
    writer, snapshot, calendar_file = _published_calendar(tmp_path, monkeypatch, request)

    assert _calendar_run(writer, snapshot, dry_run=True, verbose=True) == 0
    assert calendar_file.read_text(encoding="utf-8") == _CALENDAR_BASE
    assert "Dry-run" in capsys.readouterr().err


@pytest.mark.parametrize("outcome,expected", [
    (SimpleNamespace(success=False), 1),
    (OSError("disk"), 1),
    ("busy", 3),
])
def test_calendar_run_reports_each_write_failure(
    tmp_path, monkeypatch, request, outcome, expected,
):
    from catchup_core.session_lock import SessionBusy

    writer, snapshot, calendar_file = _published_calendar(tmp_path, monkeypatch, request)

    def write(*_args, **_kwargs):
        if outcome == "busy":
            raise SessionBusy("another Catch-up owns this ledger")
        if isinstance(outcome, Exception):
            raise outcome
        return outcome

    monkeypatch.setattr(writer, "_state_write", write)

    assert _calendar_run(writer, snapshot) == expected
    assert calendar_file.read_text(encoding="utf-8") == _CALENDAR_BASE


def test_calendar_run_refuses_when_evidence_changes_before_commit(
    tmp_path, monkeypatch, request,
):
    writer, snapshot, calendar_file = _published_calendar(tmp_path, monkeypatch, request)
    checks = iter([True, False])
    monkeypatch.setattr(writer, "_snapshot_is_current", lambda *_args: next(checks))
    monkeypatch.setattr(
        writer, "_state_write",
        lambda *_a, **_k: pytest.fail("changed evidence reached the write"),
    )

    assert _calendar_run(writer, snapshot) == 3
    assert calendar_file.read_text(encoding="utf-8") == _CALENDAR_BASE


def test_calendar_run_refuses_when_scope_changes_before_commit(
    tmp_path, monkeypatch, request,
):
    writer, snapshot, calendar_file = _published_calendar(tmp_path, monkeypatch, request)
    answers = iter([True, False])
    monkeypatch.setattr(
        writer, "_state_write",
        lambda *_a, **_k: pytest.fail("changed scope reached the write"),
    )

    assert writer.run(
        input_path=snapshot, link_key=_CALENDAR_KEY,
        scope_verifier=lambda *_args: next(answers),
    ) == 1
    assert calendar_file.read_text(encoding="utf-8") == _CALENDAR_BASE


def test_calendar_run_refuses_a_failed_destination_receipt(
    tmp_path, monkeypatch, request,
):
    writer, snapshot, _calendar_file = _published_calendar(tmp_path, monkeypatch, request)
    monkeypatch.setattr(writer, "_state_write", lambda *_a, **_k: SimpleNamespace(success=True))
    monkeypatch.setattr(
        cc.CoverageStore, "record_destination_receipt",
        lambda *_a, **_k: (_ for _ in ()).throw(OSError("held")),
    )

    assert _calendar_run(writer, snapshot) == 3


def test_calendar_run_holds_when_occupancy_proof_is_not_change_complete(
    tmp_path, monkeypatch, request, capsys,
):
    writer, snapshot, _calendar_file = _published_calendar(
        tmp_path, monkeypatch, request,
        records=[{"id": "m1", "source": "gmail"}], status="qualified",
    )

    assert _calendar_run(writer, snapshot) == 0
    assert "not change-complete" in capsys.readouterr().err
    assert not cc.CoverageStore().destination_receipts_path("calendar-run").exists()


def test_calendar_run_refuses_when_coverage_cannot_be_read_for_empty_result(
    tmp_path, monkeypatch, request,
):
    writer, snapshot, _calendar_file = _published_calendar(
        tmp_path, monkeypatch, request,
        records=[{"id": "m1", "source": "gmail"}], status="qualified",
    )
    real_load = cc.CoverageStore.load
    calls = []

    def load(self):
        calls.append(1)
        if len(calls) > 1:
            raise OSError("held")
        return real_load(self)

    monkeypatch.setattr(cc.CoverageStore, "load", load)

    assert _calendar_run(writer, snapshot) == 3


def test_calendar_snapshot_currency_refusals(tmp_path, monkeypatch, request):
    writer, snapshot, _calendar_file = _published_calendar(tmp_path, monkeypatch, request)
    from lib.local_paths import read_pipeline_snapshot_evidence

    evidence = read_pipeline_snapshot_evidence(snapshot)
    assert writer._snapshot_is_current(evidence.metadata, evidence.body) is True
    assert writer._snapshot_is_current({}, evidence.body) is False
    monkeypatch.setattr(
        cc.CoverageStore, "load", lambda _self: (_ for _ in ()).throw(OSError("held")),
    )
    assert writer._snapshot_is_current(evidence.metadata, evidence.body) is False
    monkeypatch.undo()
    cc.CoverageStore().publish_current_run_id("newer-run")
    assert writer._snapshot_is_current(evidence.metadata, evidence.body) is False


def test_calendar_run_refuses_a_busy_ledger_and_main_refuses_a_missing_key(
    tmp_path, monkeypatch, request,
):
    from catchup_core.session_lock import SessionBusy

    writer, snapshot, _calendar_file = _published_calendar(tmp_path, monkeypatch, request)
    monkeypatch.setattr(
        writer, "_run", lambda *_a, **_k: (_ for _ in ()).throw(SessionBusy("busy")),
    )
    assert writer.run(input_path=snapshot) == 3
    monkeypatch.undo()
    assert writer.main(["--input", str(snapshot), "--dry-run"]) == 1
    assert writer.main([]) == 1


def test_rl8_dry_run_and_degraded_runs_record_no_destination_receipt(
    tmp_path, monkeypatch, request,
):
    writer, snapshot, calendar_file = _published_calendar(tmp_path, monkeypatch, request)
    receipts = cc.CoverageStore().destination_receipts_path("calendar-run")

    def write(_path, body, **_kwargs):
        calendar_file.write_text(body, encoding="utf-8")
        return SimpleNamespace(success=True)

    monkeypatch.setattr(writer, "_state_write", write)
    legacy = _CALENDAR_BASE + "\n- **Synthetic review**\n  - Date: 2030-01-02\n"
    calendar_file.write_text(legacy, encoding="utf-8")

    assert _calendar_run(writer, snapshot) == 2
    assert "Synthetic review" in calendar_file.read_text(encoding="utf-8")
    assert not receipts.exists()

    calendar_file.write_text(_CALENDAR_BASE, encoding="utf-8")
    assert _calendar_run(writer, snapshot) == 0
    assert receipts.exists()
    receipts.unlink()
    assert _calendar_run(writer, snapshot, dry_run=True) == 0
    assert not receipts.exists()


def test_rl8_dry_run_with_no_calendar_records_records_no_receipt(
    tmp_path, monkeypatch, request,
):
    writer, snapshot, _calendar_file = _published_calendar(
        tmp_path, monkeypatch, request, records=[{"id": "m1", "source": "gmail"}],
    )
    receipts = cc.CoverageStore().destination_receipts_path("calendar-run")

    assert _calendar_run(writer, snapshot, dry_run=True) == 0
    assert not receipts.exists()
    assert _calendar_run(writer, snapshot) == 0
    assert receipts.exists()


def test_rl10_registry_writes_stay_under_tmp_path(tmp_path, monkeypatch, request):
    from lib import local_paths
    from tests.catchup_core.calendar_publication import publish_calendar_snapshot

    checkout_registry = Path(local_paths.__file__).resolve().parents[2] / "config" / "connectors.yaml"
    before = checkout_registry.read_bytes() if checkout_registry.exists() else None
    monkeypatch.setenv("ARTHA_LOCAL_DIR", str(tmp_path / "local"))
    _install_connector_policy({"connectors": {"gmail": {"enabled": True}}})
    publish_calendar_snapshot(tmp_path / "local", pipeline._CONNECTORS_YAML)

    assert pipeline._CONNECTORS_YAML != checkout_registry
    assert tmp_path in pipeline._CONNECTORS_YAML.parents
    assert local_paths.CONNECTORS_REGISTRY == pipeline._CONNECTORS_YAML
    after = checkout_registry.read_bytes() if checkout_registry.exists() else None
    assert after == before


def test_rl3_quarantine_touches_files_only_for_the_exact_claim(tmp_path, monkeypatch):
    monkeypatch.setenv("ARTHA_LOCAL_DIR", str(tmp_path / "local"))
    store = cc.CoverageStore()
    store.publish_current_run_id("winner", 2)
    output = tmp_path / "local" / "pipeline_output.jsonl"
    meta = output.with_name(output.name + ".meta.json")
    output.parent.mkdir(parents=True, exist_ok=True)
    output.write_bytes(b'{"winner":true}\n')
    meta.write_bytes(b'{"status":"complete","attempt":2}')

    for run_id, attempt in (("winner", 1), ("loser", 2)):
        assert pipeline._quarantine_pipeline_snapshot(
            output, run_id, attempt, coverage_store=store,
        ) is False
        assert output.read_bytes() == b'{"winner":true}\n'
        assert meta.read_bytes() == b'{"status":"complete","attempt":2}'
        assert not output.with_name(output.name + ".held").exists()

    assert pipeline._quarantine_pipeline_snapshot(
        output, "winner", 2, coverage_store=store,
    ) is True
    held = json.loads(meta.read_text(encoding="utf-8"))
    assert (held["status"], held["run_id"], held["attempt"]) == ("held", "winner", 2)
    assert output.with_name(output.name + ".held").read_bytes() == b'{"winner":true}\n'


def _republish(output, status="complete"):
    cfg = {"connectors": {"gmail": {"enabled": True}}}
    return pipeline._write_pipeline_snapshot(
        output,
        [json.dumps({"id": "mail", "source": "gmail"})],
        status,
        authorization_config=cfg,
        authorization_digest=_freeze_connector_policy(cfg),
        connector_status={"gmail": "complete"},
        record_connectors=["gmail"],
        destination_intervals=[{
            "connector": "gmail", "run_id": "run",
            "installation": str(output.parent.resolve()),
            "window_start": "2030-01-01T00:00:00Z",
            "window_end": "2030-01-02T00:00:00Z", "scope_revision": "scope",
        }],
        run_id="run", attempt=1,
    )


def test_rl4_descriptor_carries_every_w03_field_and_matches_the_body(
    tmp_path, monkeypatch,
):
    output, _classified = _classifier_snapshot(tmp_path, monkeypatch)
    published = _republish(output)

    meta = json.loads(output.with_name(output.name + ".meta.json").read_text())
    body = output.read_bytes()
    assert meta["schema_version"] == 1
    assert meta["run_id"] == "run" and meta["attempt"] == 1
    assert meta["surface"] == "connector_snapshot"
    assert meta["plan_revision"] == pipeline._pipeline_plan_revision({
        "gmail": ("2030-01-01T00:00:00Z", "2030-01-02T00:00:00Z", "scope", ""),
    })
    assert meta["plan_revision"] != meta["authorization_digest"]
    assert meta["window_start"] == "2030-01-01T00:00:00Z"
    assert meta["window_end"] == "2030-01-02T00:00:00Z"
    assert meta["record_count"] == 1
    assert meta["byte_count"] == meta["jsonl_size"] == len(body)
    assert meta["sha256"] == meta["jsonl_sha256"] == hashlib.sha256(body).hexdigest()
    assert published["published_body"] == body


def test_rl4_descriptor_readback_must_match_exact_bytes(tmp_path, monkeypatch):
    import lib.state_writer as state_writer

    output, _classified = _classifier_snapshot(tmp_path, monkeypatch)
    original = state_writer.write_atomic

    def reformat(path, content, **kwargs):
        result = original(path, content, **kwargs)
        if str(path).endswith(".meta.json"):
            Path(path).write_text(
                json.dumps(json.loads(content), indent=1), encoding="utf-8",
            )
        return result

    monkeypatch.setattr(state_writer, "write_atomic", reformat)

    with pytest.raises(OSError, match="readback mismatch"):
        _republish(output)


def test_rl4_published_files_are_owner_private_and_a_loose_acl_is_refused(
    tmp_path, monkeypatch,
):
    output, _classified = _classifier_snapshot(tmp_path, monkeypatch)
    _republish(output)
    paths = (output, output.with_name(output.name + ".meta.json"))
    if sys.platform == "win32":
        from catchup_core.quarantine_fs_windows import open_owner_private_path

        for path in paths:
            with open_owner_private_path(path):
                pass
        monkeypatch.setattr(pipeline, "_harden_private_file", lambda _path: None)
        with pytest.raises(OSError, match="ACL"):
            _republish(output)
    else:
        for path in paths:
            assert path.stat().st_mode & 0o077 == 0
        for target in paths:
            def loosen(path):
                if path == target:
                    path.chmod(0o644)

            monkeypatch.setattr(pipeline, "_harden_private_file", loosen)
            with pytest.raises(OSError, match="permissions are not private"):
                _republish(output)


def _accept_args(coverage, publishable, **override):
    base = dict(
        attempt=1, current_attempt=1, processed=True, cutoff=float("inf"),
        binding_check=lambda _name: None, authority_check=lambda: True,
        classify=lambda records: list(records), publishable=publishable, coverage=coverage, truncated=set(),
    )
    base.update(override)
    return base


@pytest.mark.parametrize("lines", [[], ['{"id": "x"}']])
@pytest.mark.parametrize("failure", ["binding", "authority", "exception", "deadline", "classify"])
def test_coverage_gate_rechecks_every_outcome_including_zero_records(lines, failure):
    coverage = MagicMock()
    publishable = {"gmail": ["stale"]}
    future = SimpleNamespace(finished_at=0.0)
    override = {}
    if failure == "binding":
        def deny(_name):
            raise PermissionError("revoked")
        override["binding_check"] = deny
    elif failure == "authority":
        override["authority_check"] = lambda: False
    elif failure == "exception":
        def boom(_name):
            raise OSError("synthetic gate fault")
        override["binding_check"] = boom
    elif failure == "deadline":
        cutoff = time.monotonic() + 0.05

        def late():
            time.sleep(0.08)
            return True
        override["authority_check"] = late
        override["cutoff"] = cutoff
    else:
        def bad(_records):
            raise RuntimeError("synthetic classify fault")
        override["classify"] = bad
        if not lines:
            override = {}
    expect = failure == "classify" and not lines
    accepted = pipeline._accept_worker_records(
        future, "gmail", lines, **_accept_args(coverage, publishable, **override),
    )
    assert accepted is expect
    if not expect:
        assert "gmail" not in publishable
        coverage.discard.assert_called_with("gmail")


def test_coverage_gate_zero_record_success_passes_only_after_recheck():
    calls = []
    coverage = MagicMock()
    publishable = {}
    accepted = pipeline._accept_worker_records(
        SimpleNamespace(finished_at=0.0), "gmail", [], **_accept_args(
            coverage, publishable,
            binding_check=lambda name: calls.append(("binding", name)),
            authority_check=lambda: calls.append("authority") or True,
        ),
    )
    assert accepted and calls == [("binding", "gmail"), "authority"]
    assert publishable == {}


def test_coverage_zero_record_success_with_revoked_source_is_never_complete(tmp_path, monkeypatch, capsys):
    import threading

    cfg, output = _live_cov_fixture(tmp_path, monkeypatch)
    _live_cov_fixed_clock(monkeypatch)
    monkeypatch.setattr(pipeline, "_fetch_one", lambda name, *a, **k: (name, [], 0.0, None))
    real_verify = pipeline._verify_calendar_binding

    def verify(*args, **kwargs):
        if threading.current_thread() is threading.main_thread():
            raise PermissionError("source revoked")
        return real_verify(*args, **kwargs)

    monkeypatch.setattr(pipeline, "_verify_calendar_binding", verify)
    assert pipeline.run_pipeline(cfg, since="2030-01-01T00:00:00Z",
                                 coverage_run_id="zero", output_path=output) == 3
    row = cc.CoverageStore().load()["connectors"]["gmail"]["last_run"]
    assert row["records"] == 0
    assert "complete" not in str(row.get("status", "")).lower().replace("incomplete", "")
    assert "binding revoked" in str(row)


def _cancelled_claim(tmp_path, monkeypatch, run_id="old"):
    import checkpoint

    monkeypatch.setenv("ARTHA_LOCAL_DIR", str(tmp_path))
    path = pipeline._progress_path()
    store = cc.CoverageStore()
    assert store.publish_current_run_id(run_id, 1)
    current = checkpoint.begin_pipeline_progress(
        path=path, run_id=run_id, policy_revision="policy", plan_revision="plan",
        upper_utc="2030-01-02T00:00:00Z", archive_date="2030-01-02", timezone_name="UTC",
    )
    return checkpoint, path, store, dict(
        path=path, expected_run_id=run_id, expected_attempt=1,
        expected_generation=current["generation"], reason="synthetic cancellation",
    )


@pytest.mark.parametrize("survivors", [1, 2])
def test_coverage_cancel_failing_mid_release_leaves_recoverable_markers(tmp_path, monkeypatch, survivors):
    checkpoint, path, store, args = _cancelled_claim(tmp_path, monkeypatch)
    markers = [store.run_record_path(), store.expected_run_record_path(),
               store.pending_run_record_path()]
    original = Path.unlink
    removed = []

    def flaky(self, *a, **k):
        if self in markers and len(removed) >= 3 - survivors:
            raise OSError("synthetic unlink failure")
        if self in markers:
            removed.append(self)
        return original(self, *a, **k)

    monkeypatch.setattr(Path, "unlink", flaky)
    with pytest.raises(checkpoint.PipelineCheckpointUnavailable):
        checkpoint.cancel_pipeline_progress(**args)
    monkeypatch.setattr(Path, "unlink", original)
    assert sum(m.exists() for m in markers) == survivors
    assert checkpoint.read_pipeline_progress(path=path)["phase"] == "cancelled"
    assert store.run_identity_state() is None
    assert not any(m.exists() for m in markers)
    assert store.publish_current_run_id("new", 1)
    assert store.current_run_claim() == ("new", 1)


@pytest.mark.parametrize("uncertain_target", ["history", "checkpoint"])
def test_coverage_cancel_leaves_an_unverified_publication_alone(tmp_path, monkeypatch, uncertain_target):
    checkpoint, path, _store, args = _cancelled_claim(tmp_path, monkeypatch)
    before = path.read_bytes()
    real = checkpoint._write_atomic

    def write(target, content, **kwargs):
        if (Path(target) == path) == (uncertain_target == "checkpoint"):
            Path(target).parent.mkdir(exist_ok=True)
            Path(target).write_bytes(b"foreign")
            return SimpleNamespace(success=False, uncertain=True)
        return real(target, content, **kwargs)

    monkeypatch.setattr(checkpoint, "_write_atomic", write)
    with pytest.raises(checkpoint.PipelineCheckpointUncertain, match="outcome is uncertain"):
        checkpoint.cancel_pipeline_progress(**args)
    history = list((path.parent / "pipeline-history").glob("*.json"))
    assert len(history) == 1
    if uncertain_target == "history":
        assert history[0].read_bytes() == b"foreign"
        assert path.read_bytes() == before
    else:
        assert path.read_bytes() == b"foreign"


def test_coverage_cancel_retry_after_partial_release_finishes(tmp_path, monkeypatch):
    checkpoint, path, store, args = _cancelled_claim(tmp_path, monkeypatch)
    store.run_record_path().unlink()
    store.expected_run_record_path().unlink()
    terminal = checkpoint.cancel_pipeline_progress(**args)
    assert terminal["phase"] == "cancelled"
    assert store.run_identity_state() is None


def test_coverage_partial_markers_of_uncancelled_run_are_refused_by_name(tmp_path, monkeypatch):
    monkeypatch.setenv("ARTHA_LOCAL_DIR", str(tmp_path))
    store = cc.CoverageStore()
    assert store.publish_current_run_id("live", 1)
    store.run_record_path().unlink()
    with pytest.raises(OSError, match="partial and not durably cancelled"):
        store.run_identity_state()
    with pytest.raises(OSError, match="partial and not durably cancelled"):
        store.publish_current_run_id("new", 1, expected_claim=None)
    assert store.pending_run_record_path().exists()


def test_coverage_partial_markers_that_disagree_or_corrupt_are_refused(tmp_path, monkeypatch):
    monkeypatch.setenv("ARTHA_LOCAL_DIR", str(tmp_path))
    store = cc.CoverageStore()
    store.pending_run_record_path().write_text('{"run_id": "a", "attempt": 1}', encoding="utf-8")
    store.expected_run_record_path().write_text('{"run_id": "b", "attempt": 1}', encoding="utf-8")
    with pytest.raises(OSError, match="not durably cancelled"):
        store.run_identity_state()
    store.expected_run_record_path().write_text("not-json", encoding="utf-8")
    with pytest.raises(OSError, match="partial and corrupt"):
        store.run_identity_state()
    store.expected_run_record_path().write_text('{"run_id": "", "attempt": 1}', encoding="utf-8")
    with pytest.raises(OSError, match="partial and corrupt"):
        store.run_identity_state()


def test_coverage_partial_release_cleanup_failure_is_reported(tmp_path, monkeypatch):
    checkpoint, path, store, args = _cancelled_claim(tmp_path, monkeypatch)
    monkeypatch.setattr(cc.CoverageStore, "release_current_run_id",
                        lambda *_a: (_ for _ in ()).throw(OSError("synthetic")))
    with pytest.raises(checkpoint.PipelineCheckpointUnavailable):
        checkpoint.cancel_pipeline_progress(**args)
    monkeypatch.undo()
    monkeypatch.setenv("ARTHA_LOCAL_DIR", str(tmp_path))
    store.run_record_path().unlink()
    target = store.pending_run_record_path()
    original = Path.unlink
    monkeypatch.setattr(Path, "unlink", lambda self, *a, **k: None if self == target
                        else original(self, *a, **k))
    with pytest.raises(OSError, match="could not be released"):
        store.run_identity_state()


def test_coverage_crash_between_checkpoint_and_release_is_finished_by_next_claim(tmp_path, monkeypatch):
    checkpoint, path, store, args = _cancelled_claim(tmp_path, monkeypatch)
    monkeypatch.setattr(cc.CoverageStore, "release_current_run_id",
                        lambda *_a: (_ for _ in ()).throw(OSError("crash before release")))
    with pytest.raises(checkpoint.PipelineCheckpointUnavailable):
        checkpoint.cancel_pipeline_progress(**args)
    monkeypatch.undo()
    monkeypatch.setenv("ARTHA_LOCAL_DIR", str(tmp_path))
    assert store.current_run_claim() == ("old", 1)
    assert not store.publish_current_run_id("rival", 1, expected_claim=None)
    assert store.publish_current_run_id("new", 1, expected_claim=("old", 1))
    assert store.current_run_claim() == ("new", 1)

def test_coverage_classification_crossing_cutoff_adds_no_records_and_truncates_scope():
    coverage = cc.CoverageCollector(["gmail"])
    publishable = {}
    truncated = set()
    cutoff = time.monotonic() + 0.05

    def slow(records):
        time.sleep(0.08)
        return list(records)

    accepted = pipeline._accept_worker_records(
        SimpleNamespace(finished_at=0.0), "gmail", ['{"id": "x"}'], **_accept_args(
            coverage, publishable, cutoff=cutoff, classify=slow, truncated=truncated,
        ),
    )
    assert accepted is False
    assert publishable == {} and truncated == {"gmail"}
    run = next(run for run in coverage.runs if run.connector == "gmail")
    assert run.records == 0
    assert [scope.status for scope in run.scopes] == ["truncated"]
    assert "budget_exhausted" in run.scopes[0].reason


def test_coverage_classification_before_cutoff_inserts_once():
    publishable = {}
    truncated = set()
    assert pipeline._accept_worker_records(
        SimpleNamespace(finished_at=0.0), "gmail", ["a"], **_accept_args(
            MagicMock(), publishable, cutoff=time.monotonic() + 30, truncated=truncated,
        ),
    )
    assert publishable == {"gmail": ["a"]} and not truncated


def _hook_fence_entry(monkeypatch, hook):
    real = cc._coverage_publication_fence
    fired = []

    @contextmanager
    def fence(path):
        if not fired:
            fired.append(True)
            hook()
        with real(path):
            yield

    monkeypatch.setattr(cc, "_coverage_publication_fence", fence)


def test_coverage_other_claimant_finishes_cleanup_before_our_inventory(tmp_path, monkeypatch):
    checkpoint, path, store, args = _cancelled_claim(tmp_path, monkeypatch)
    monkeypatch.setattr(cc.CoverageStore, "release_current_run_id",
                        lambda *_a: (_ for _ in ()).throw(OSError("crash before release")))
    with pytest.raises(checkpoint.PipelineCheckpointUnavailable):
        checkpoint.cancel_pipeline_progress(**args)
    monkeypatch.undo()
    monkeypatch.setenv("ARTHA_LOCAL_DIR", str(tmp_path))
    store.run_record_path().unlink()

    def rival_cleans_up():
        for marker in (store.expected_run_record_path(), store.pending_run_record_path()):
            marker.unlink(missing_ok=True)

    _hook_fence_entry(monkeypatch, rival_cleans_up)
    assert store.run_identity_state() is None
    assert store.publish_current_run_id("new", 1, expected_claim=None)
    assert store.current_run_claim() == ("new", 1)


def test_coverage_inventory_and_checkpoint_consult_happen_under_the_fence(tmp_path, monkeypatch):
    checkpoint, path, store, args = _cancelled_claim(tmp_path, monkeypatch)
    monkeypatch.setattr(cc.CoverageStore, "release_current_run_id",
                        lambda *_a: (_ for _ in ()).throw(OSError("crash before release")))
    with pytest.raises(checkpoint.PipelineCheckpointUnavailable):
        checkpoint.cancel_pipeline_progress(**args)
    monkeypatch.undo()
    monkeypatch.setenv("ARTHA_LOCAL_DIR", str(tmp_path))
    store.run_record_path().unlink()
    held = []
    real = cc._coverage_publication_fence
    seen = []

    @contextmanager
    def fence(target):
        with real(target):
            held.append(True)
            try:
                yield
            finally:
                held.pop()

    monkeypatch.setattr(cc, "_coverage_publication_fence", fence)
    real_exists = Path.exists

    def exists(self):
        if self in (store.pending_run_record_path(), store.expected_run_record_path(),
                    store.run_record_path()):
            seen.append(bool(held))
        return real_exists(self)

    monkeypatch.setattr(Path, "exists", exists)
    assert store.run_identity_state() is None
    assert seen and all(seen)

def test_coverage_slow_classification_across_cutoff_truncates_in_pipeline(tmp_path, monkeypatch, capsys):
    cfg, output = _live_cov_fixture(tmp_path, monkeypatch)
    advance = _live_cov_fixed_clock(monkeypatch)
    monkeypatch.setattr(pipeline, "_COLLECTION_BUDGET_MS", 3_000)
    monkeypatch.setattr(pipeline, "_COLLECTION_DRAIN_SECONDS", 1.0)
    monkeypatch.setattr(pipeline, "_fetch_one", lambda name, *a, **k: (
        name, [json.dumps(_live_cov_record("slow"))], 0.0, None))

    def slow(records, **_kwargs):
        advance(2.3)
        return list(records)

    monkeypatch.setattr(pipeline, "_classify_email_lines", slow)
    assert pipeline.run_pipeline(cfg, since="2030-01-01T00:00:00Z",
                                 coverage_run_id="slow", output_path=output) == 3
    assert output.read_text() == ""
    assert "slow" not in capsys.readouterr().out
    run = cc.CoverageStore().load()["connectors"]["gmail"]["last_run"]
    assert run["records"] == 0
    assert "truncated" in str(run) and "budget_exhausted" in str(run)


def test_coverage_collector_truncate_branches():
    collector = cc.CoverageCollector()
    collector.truncate("a", "r")
    collector.truncate("a", "r")
    assert len([run for run in collector.runs if run.connector == "a"]) == 1
    collector.add(cc.ConnectorRun("b", 1, 0, [], None, [], 0.0))
    collector.truncate("b", "r")
    assert [run.connector for run in collector.runs].count("b") == 1


def test_coverage_publish_refuses_when_cancelled_release_finds_foreign_claim(tmp_path, monkeypatch):
    checkpoint, path, store, args = _cancelled_claim(tmp_path, monkeypatch)
    monkeypatch.setattr(cc.CoverageStore, "release_current_run_id",
                        lambda *_a: (_ for _ in ()).throw(OSError("crash before release")))
    with pytest.raises(checkpoint.PipelineCheckpointUnavailable):
        checkpoint.cancel_pipeline_progress(**args)
    monkeypatch.setattr(cc.CoverageStore, "release_current_run_id", lambda *_a: False)
    assert not store.publish_current_run_id("new", 1, expected_claim=("old", 1))
    assert store.current_run_claim() == ("old", 1)


def test_coverage_three_disagreeing_markers_are_refused(tmp_path, monkeypatch):
    monkeypatch.setenv("ARTHA_LOCAL_DIR", str(tmp_path))
    store = cc.CoverageStore()
    for marker, run in ((store.pending_run_record_path(), "a"), (store.expected_run_record_path(), "b"),
                        (store.run_record_path(), "c")):
        marker.write_text(json.dumps({"run_id": run, "attempt": 1}), encoding="utf-8")
    with pytest.raises(OSError, match="corrupt or disagree"):
        store.run_identity_state()


def test_coverage_cancel_refuses_unreadable_or_foreign_claim_at_ownership_check(tmp_path, monkeypatch):
    checkpoint, path, store, args = _cancelled_claim(tmp_path, monkeypatch)
    original = cc.CoverageStore.release_current_run_id
    monkeypatch.setattr(cc.CoverageStore, "release_current_run_id", lambda *_a: False)
    with pytest.raises(checkpoint.PipelineCheckpointConflict, match="owned by another run"):
        checkpoint.cancel_pipeline_progress(**args)
    monkeypatch.setattr(cc.CoverageStore, "release_current_run_id", original)
    store.pending_run_record_path().write_text("not-json", encoding="utf-8")
    after = {**args, "expected_generation": args["expected_generation"] + 1}
    with pytest.raises(checkpoint.PipelineCheckpointUnavailable, match="unreadable"):
        checkpoint.cancel_pipeline_progress(**after)


def test_coverage_restore_recreates_missing_cancel_file(tmp_path):
    import checkpoint

    target = tmp_path / "gone"
    checkpoint._restore_cancel_writes(target, b"prior")
    assert target.read_bytes() == b"prior"


def test_coverage_budget_hold_is_named_in_effect_refusal(tmp_path, monkeypatch):
    import checkpoint

    monkeypatch.setenv("ARTHA_LOCAL_DIR", str(tmp_path))
    path = pipeline._progress_path()
    current = checkpoint.begin_pipeline_progress(
        path=path, run_id="held", policy_revision="policy", plan_revision="plan",
        upper_utc="2030-01-02T00:00:00Z", archive_date="2030-01-02", timezone_name="UTC",
    )
    checkpoint._publish_pipeline_record(path, {**current, "hold_reason": "budget_exhausted"})
    held = checkpoint.read_pipeline_progress(path=path)
    assert pipeline._pipeline_effect_refusal(
        {"run_id": "held", "attempt": 1, "generation": held["generation"]},
        time.monotonic(), None,
    ) == "budget_exhausted"


def test_coverage_effect_refusal_names_unavailable_checkpoint(monkeypatch):
    import checkpoint

    def broken(**_kwargs):
        raise checkpoint.PipelineCheckpointUnavailable("synthetic")

    monkeypatch.setattr(checkpoint, "pipeline_effect_refusal", broken)
    assert pipeline._pipeline_effect_refusal(
        {"run_id": "x", "attempt": 1, "generation": 1}, time.monotonic(), None,
    ) == "checkpoint_unavailable"


def test_coverage_worker_drain_stops_at_expired_deadline():
    import threading

    release = threading.Event()
    with pipeline._DaemonWorkers(1) as workers:
        future = workers.submit(release.wait, 5)
        deadline = time.monotonic() - 1
        started = time.monotonic()
        workers.drain([future], deadline)
        assert time.monotonic() - started < 0.5
        release.set()


def test_coverage_gmail_admission_deadlines_raise_timeout(monkeypatch):
    from connectors import google_email as ge

    common = dict(admission={}, account_ref="owner@example.test", account_scope="scope",
                  collection="mailbox", query="", subjects=("subject",),
                  authorization_check=None)
    expired = time.monotonic() - 1
    with pytest.raises(TimeoutError):
        ge._admit_message({}, "m1", deadline=expired, **common)
    with pytest.raises(TimeoutError):
        ge.account_identity({}, deadline=expired)
    with pytest.raises(TimeoutError):
        ge.message_metadata({}, "m1", deadline=expired)
    monkeypatch.setattr(ge, "metadata_admission_claim", lambda: ("run", 1))
    monkeypatch.setattr(ge, "account_identity", lambda *_a, **_k: "owner@example.test")

    def slow(*_a, **_k):
        time.sleep(0.06)
        return {"id": "m1"}

    monkeypatch.setattr(ge, "message_metadata", slow)
    with pytest.raises(TimeoutError):
        ge._admit_message({}, "m1", deadline=time.monotonic() + 0.03, **common)

def test_coverage_fetch_stops_when_cancelled_before_or_during_a_record():
    import threading

    stop = threading.Event()
    stop.set()

    class Idle:
        def fetch(self, **_kwargs):
            yield _live_cov_record("never")

    before = pipeline._fetch_one("fake", Idle(), {}, {}, {"max_attempts": 0},
                                 since="2030-01-01T00:00:00Z", cancel_event=stop)
    assert before[1] == [] and before[3]
    during_event = threading.Event()

    class Racing:
        def fetch(self, **_kwargs):
            during_event.set()
            yield _live_cov_record("late")

    during = pipeline._fetch_one("fake", Racing(), {}, {}, {"max_attempts": 0},
                                 since="2030-01-01T00:00:00Z", cancel_event=during_event)
    assert during[1] == [] and during[3]

def test_coverage_fetch_stops_when_cancelled_while_a_record_is_validated(monkeypatch):
    import threading

    stop = threading.Event()
    real = pipeline._validate_connector_record

    def validate(record):
        stop.set()
        return real(record)

    monkeypatch.setattr(pipeline, "_validate_connector_record", validate)

    class Handler:
        def fetch(self, **_kwargs):
            yield _live_cov_record("late")

    result = pipeline._fetch_one("fake", Handler(), {}, {}, {"max_attempts": 0},
                                 since="2030-01-01T00:00:00Z", cancel_event=stop)
    assert result[1] == [] and result[3]


def _gmail_history(monkeypatch, *, deadline, request=None, admit=None, project=None):
    from connectors import google_email as ge

    scopes = []
    monkeypatch.setattr(cc, "report_scope", lambda *a, **k: scopes.append((a, k)))
    monkeypatch.setattr(cc, "report_delta", lambda: None)
    monkeypatch.setattr(ge, "_remember_listing", lambda _ids: None)
    page = {"history": [{"messagesAdded": [{"message": {"id": "m1"}}]}], "historyId": "7"}
    monkeypatch.setattr(ge, "_request_with_retry", request or (lambda *_a, **_k: page))
    if admit is not None:
        monkeypatch.setattr(ge, "_admit_message", admit)
    else:
        monkeypatch.setattr(ge, "_admit_message", lambda *_a, **_k: (True, ""))
    if project is not None:
        monkeypatch.setattr(ge, "_project_record", project)
    cursor = json.dumps({"v": 1, "kind": "gmail", "history_id": "5"}, sort_keys=True)
    records = list(ge._fetch_history(
        cursor, 10, "gmail", deadline, auth_context={}, admission={}, account_ref="a@example.test",
        account_scope="scope", collection="mailbox", subjects=("s",), authorization_check=None,
    ))
    return records, scopes


def _truncated_budget(scopes):
    return [kw["reason"] for args, kw in scopes
            if args[1] == "truncated" and "budget_exhausted" in kw.get("reason", "")]


def test_coverage_gmail_history_cutoffs_are_reported_as_truncated(monkeypatch):
    def timeout(*_a, **_k):
        raise TimeoutError("synthetic")

    records, scopes = _gmail_history(monkeypatch, deadline=time.monotonic() + 30, request=timeout)
    assert records == [] and _truncated_budget(scopes)
    records, scopes = _gmail_history(monkeypatch, deadline=time.monotonic() - 1)
    assert records == [] and _truncated_budget(scopes)
    records, scopes = _gmail_history(monkeypatch, deadline=time.monotonic() + 30, admit=timeout)
    assert records == [] and _truncated_budget(scopes)


def test_coverage_gmail_history_record_crossing_deadline_is_not_yielded(monkeypatch):
    from connectors import google_email as ge

    def request(operation, *_a, **_k):
        if operation == "history.list":
            return {"history": [{"messagesAdded": [{"message": {"id": "m1"}}]}], "historyId": "7"}
        return {"id": "m1", "labelIds": []}

    monkeypatch.setattr(ge, "_parse_message", lambda _msg: {})

    def slow(_record, _tag):
        time.sleep(0.06)
        return {"id": "m1"}

    records, scopes = _gmail_history(
        monkeypatch, deadline=time.monotonic() + 0.03, request=request, project=slow,
    )
    assert records == [] and _truncated_budget(scopes)