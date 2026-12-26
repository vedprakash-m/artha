"""G28: operation latency and missing observations, using synthetic records only."""

import importlib.util
import json
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
import yaml


ROOT = Path(__file__).resolve().parents[2]


def _module(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.fixture
def runner(tmp_path, monkeypatch):
    module = _module("g28_eval", ROOT / "scripts" / "eval_runner.py")
    monkeypatch.setattr(module, "__file__", str(tmp_path / "scripts" / "eval_runner.py"))
    config = tmp_path / "config" / "sla.yaml"
    config.parent.mkdir()
    config.write_text((ROOT / "config" / "sla.yaml").read_text(encoding="utf-8"), encoding="utf-8")
    for attr in ("_PIPELINE_METRICS", "_SKILLS_METRICS", "_CATCHUP_METRICS", "_SKILLS_CACHE",
                 "_OPERATION_METRICS", "_WORK_OPERATION_METRICS", "_EXT_AGENT_METRICS"):
        monkeypatch.setattr(module, attr, tmp_path / attr, raising=False)
    return module


def _timestamp(days=0):
    return (datetime.now(timezone.utc) - timedelta(days=days)).isoformat()


def _records(path, operation, durations, **extra):
    rows = []
    for index, duration in enumerate(durations):
        row = {"operation": operation, "timestamp": _timestamp(), **extra}
        if duration is not None:
            row["duration_seconds"] = duration
        if index % 2:
            row["outcome"] = "timeout"
        rows.append(row)
    path.write_text("".join(json.dumps(row) + "\n" for row in rows), encoding="utf-8")


def _targets(runner, names):
    path = Path(runner.__file__).parent.parent / "config" / "sla.yaml"
    config = yaml.safe_load(path.read_text(encoding="utf-8"))
    return {name: config["targets"][name] for name in names}


def _assertion(runner, monkeypatch, capsys, targets):
    path = Path(runner.__file__).parent.parent / "config" / "sla.yaml"
    path.write_text(yaml.safe_dump({"targets": targets}), encoding="utf-8")
    monkeypatch.setattr(runner, "analyze_accuracy", lambda: {})
    monkeypatch.setattr(runner, "analyze_freshness", lambda: {})
    code = runner._run_sla_assertion(as_json=True)
    return code, json.loads(capsys.readouterr().out)


def test_operation_fields_never_use_pipeline_or_catchup_proxies(runner):
    targets = _targets(runner, ("routing_decision_p95", "work_refresh_ack"))
    assert targets["routing_decision_p95"]["field"] == "operations.routing_decision.p95_seconds"
    assert targets["work_refresh_ack"]["field"] == "operations.work_refresh_ack.p95_seconds"
    assert targets["routing_decision_p95"]["proxy"] == "pipeline.p95_seconds"
    assert targets["work_refresh_ack"]["proxy"] == "catchup.avg_seconds"
    assert "status_query_p95" not in yaml.safe_load((Path(runner.__file__).parent.parent / "config" / "sla.yaml").read_text())["targets"]


def test_fast_mean_slow_tail_breaches_using_real_operation_samples(runner, monkeypatch, capsys):
    _records(runner._OPERATION_METRICS, "routing_decision", [0.1] * 94 + [5.0] * 6)
    targets = _targets(runner, ("routing_decision_p95",))
    code, report = _assertion(runner, monkeypatch, capsys, targets)
    assert code == 2
    assert report["overall"] == "BREACH"
    result = report["sla_results"][0]
    assert result["status"] == "BREACH"
    assert result["actual"] == 5.0
    assert result["observations"] == 100
    assert result["avg_seconds"] == 0.39
    assert result["max_seconds"] == 5.0


def test_missing_operation_is_not_pass_even_with_fast_proxy(runner, monkeypatch, capsys):
    runner._PIPELINE_METRICS.write_text(json.dumps([
        {"timestamp": _timestamp(), "wall_clock_seconds": 0.1} for _ in range(100)
    ]), encoding="utf-8")
    targets = _targets(runner, ("routing_decision_p95",))
    code, report = _assertion(runner, monkeypatch, capsys, targets)
    assert code == 2
    assert report["overall"] == "NO_DATA"
    assert report["sla_results"][0]["status"] == "NO_DATA"
    assert report["sla_results"][0]["proxy"] == {"field": "pipeline.p95_seconds", "actual": 0.1}


def test_missing_observations_and_insufficient_samples_do_not_count_as_passes(runner, monkeypatch, capsys):
    _records(runner._OPERATION_METRICS, "routing_decision", [0.1] * 99 + [None] * 5)
    targets = _targets(runner, ("routing_decision_p95",))
    code, report = _assertion(runner, monkeypatch, capsys, targets)
    assert code == 2
    assert report["overall"] == "NO_DATA"
    result = report["sla_results"][0]
    assert result["observations"] == 99
    assert result["missing_observations"] == 5
    assert result["actual"] is None


@pytest.mark.parametrize(("metric", "operation", "duration", "threshold"), [
    ("routing_decision_p95", "routing_decision", 0.254, 0.25),
    ("work_refresh_ack", "work_refresh_ack", 2.004, 2.0),
])
def test_exact_p95_threshold_uses_unrounded_duration(runner, monkeypatch, capsys,
                                                     metric, operation, duration, threshold):
    path = runner._WORK_OPERATION_METRICS if operation == "work_refresh_ack" else runner._OPERATION_METRICS
    _records(path, operation, [0.1] * 94 + [duration] * 6)
    targets = _targets(runner, (metric,))
    code, report = _assertion(runner, monkeypatch, capsys, targets)
    assert code == 2 and report["overall"] == "BREACH"
    result = report["sla_results"][0]
    assert result["actual"] == duration
    assert result["threshold"] == threshold
    assert result["status"] == "BREACH"


@pytest.mark.parametrize(("metric", "operation", "duration"), [
    ("routing_decision_p95", "routing_decision", 0.254),
    ("work_refresh_ack", "work_refresh_ack", 2.004),
])
def test_one_missing_after_100_valid_is_no_data(runner, monkeypatch, capsys, metric, operation, duration):
    path = runner._WORK_OPERATION_METRICS if operation == "work_refresh_ack" else runner._OPERATION_METRICS
    _records(path, operation, [0.1] * 100 + [None])
    targets = _targets(runner, (metric,))
    code, report = _assertion(runner, monkeypatch, capsys, targets)
    assert code == 2 and report["overall"] == "NO_DATA"
    result = report["sla_results"][0]
    assert result["status"] == "NO_DATA"
    assert result["observations"] == 100
    assert result["missing_observations"] == 1
    assert result["actual"] == 0.1
    _records(path, operation, [0.1] * 94 + [duration] * 6 + [None])
    code, report = _assertion(runner, monkeypatch, capsys, targets)
    assert code == 2 and report["overall"] == "NO_DATA"
    assert report["sla_results"][0]["status"] == "NO_DATA"
    assert report["sla_results"][0]["actual"] == duration


def test_nearest_rank_p95_and_no_data_for_legacy_series(runner):
    rows = [{"timestamp": _timestamp(), "wall_clock_seconds": x} for x in [0.1] * 94 + [4.0] * 6]
    assert runner._analyze_series(rows, "wall_clock_seconds", 7)["p95_seconds"] == 4.0
    boundary = [{"timestamp": _timestamp(), "wall_clock_seconds": x} for x in [0.1] * 95 + [4.0] * 5]
    assert runner._analyze_series(boundary, "wall_clock_seconds", 7)["p95_seconds"] == 0.1
    assert runner._analyze_series(rows[:99], "wall_clock_seconds", 7)["p95_seconds"] is None
    assert runner._analyze_series(rows[:20], "wall_clock_seconds", 7)["p95_seconds"] is None
    assert runner._analyze_series([], "wall_clock_seconds", 7)["p95_seconds"] is None


def test_operation_start_end_excludes_queue_and_separates_work(runner):
    start = datetime.now(timezone.utc)
    personal = [
        {"operation": "routing_decision", "timestamp": start.isoformat(),
         "queued_at": (start - timedelta(seconds=40)).isoformat(),
         "started_at": start.isoformat(), "ended_at": (start + timedelta(seconds=1)).isoformat()},
        {"operation": "work_refresh_ack", "timestamp": start.isoformat(), "duration_seconds": 0.1},
    ]
    work = [{"operation": "work_refresh_ack", "timestamp": start.isoformat(),
             "duration_ms": 1500}]
    runner._OPERATION_METRICS.write_text("\n".join(json.dumps(r) for r in personal), encoding="utf-8")
    runner._WORK_OPERATION_METRICS.write_text("\n".join(json.dumps(r) for r in work), encoding="utf-8")
    result = runner.analyze_performance()["operations"]
    assert result["routing_decision"]["avg_seconds"] == 1.0
    assert result["routing_decision"]["queue_avg_seconds"] == 40.0
    assert result["work_refresh_ack"]["avg_seconds"] == 1.5
    assert result["work_refresh_ack"]["runs"] == 1


def test_legacy_routing_ms_is_seconds_not_an_unrelated_proxy(runner):
    rows = [{"record_type": "routing_decision", "timestamp": _timestamp(), "routing_ms": 250}
            for _ in range(100)]
    runner._EXT_AGENT_METRICS.write_text("\n".join(json.dumps(r) for r in rows), encoding="utf-8")
    routing = runner.analyze_performance()["operations"]["routing_decision"]
    assert routing["p95_seconds"] == 0.25
    assert routing["runs"] == 100


def test_pass_breach_and_missing_precedence_and_exit_codes(runner, monkeypatch, capsys):
    _records(runner._OPERATION_METRICS, "routing_decision", [0.1] * 100)
    targets = _targets(runner, ("routing_decision_p95",))
    code, report = _assertion(runner, monkeypatch, capsys, targets)
    assert code == 0 and report["overall"] == "PASS"
    targets["missing"] = {"source": "performance", "field": "operations.missing.p95_seconds",
                          "threshold": 2}
    code, report = _assertion(runner, monkeypatch, capsys, targets)
    assert code == 2 and report["overall"] == "NO_DATA"
    targets["missing"]["field"] = "operations.routing_decision.avg_seconds"
    targets["missing"]["threshold"] = 0.01
    code, report = _assertion(runner, monkeypatch, capsys, targets)
    assert code == 2 and report["overall"] == "BREACH"
    targets["broken"] = {"source": "performance", "field": "operations.routing_decision.p95_seconds",
                         "threshold": 2, "comparator": "invalid"}
    code, report = _assertion(runner, monkeypatch, capsys, targets)
    assert code == 1 and report["overall"] == "ERROR"


def test_explicit_proxy_average_is_refused_not_used_as_pass(runner, monkeypatch, capsys):
    targets = {"status": {"source": "performance", "field": "pipeline.avg_seconds",
                          "threshold": 2, "comparator": "lte"}}
    runner._PIPELINE_METRICS.write_text(json.dumps([
        {"timestamp": _timestamp(), "wall_clock_seconds": 0.1} for _ in range(100)
    ]), encoding="utf-8")
    code, report = _assertion(runner, monkeypatch, capsys, targets)
    assert code == 1 and report["overall"] == "ERROR"
    assert report["sla_results"][0]["status"] == "ERROR"


def test_operation_clock_records_start_end_and_queue_without_payload(tmp_path):
    module = _module("g28_collection", ROOT / "scripts" / "lib" / "metrics_collection.py")
    path = tmp_path / "metrics.jsonl"
    start = datetime(2030, 1, 1, tzinfo=timezone.utc)
    clock = iter([start, start + timedelta(seconds=2)])
    with module.timed_operation("routing_decision", metrics_file=path, clock=lambda: next(clock),
                                queued_at=start - timedelta(seconds=8)):
        pass
    record = json.loads(path.read_text(encoding="utf-8"))
    assert record == {
        "operation": "routing_decision", "timestamp": (start + timedelta(seconds=2)).isoformat(),
        "started_at": start.isoformat(), "ended_at": (start + timedelta(seconds=2)).isoformat(),
        "queued_at": (start - timedelta(seconds=8)).isoformat(), "outcome": "ok",
    }


def test_operation_clock_keeps_timeouts_as_observations(tmp_path):
    module = _module("g28_collection", ROOT / "scripts" / "lib" / "metrics_collection.py")
    path = tmp_path / "metrics.jsonl"
    start = datetime(2030, 1, 1, tzinfo=timezone.utc)
    clock = iter([start, start + timedelta(seconds=3)])
    with pytest.raises(TimeoutError, match="fixture"):
        with module.timed_operation("routing_decision", metrics_file=path, clock=lambda: next(clock)):
            raise TimeoutError("fixture")
    record = json.loads(path.read_text(encoding="utf-8"))
    assert record["outcome"] == "timeout"
    assert "fixture" not in record


def test_items_view_does_not_time_passive_read(tmp_path, monkeypatch):
    module = _module("g28_items", ROOT / "scripts" / "items_view.py")
    path = tmp_path / "metrics.jsonl"
    monkeypatch.setattr(module, "_ITEMS_FILE", tmp_path / "items.md")
    (tmp_path / "items.md").write_text("No entries", encoding="utf-8")
    monkeypatch.setattr(module, "_OPERATION_METRICS", path, raising=False)
    monkeypatch.setattr("sys.argv", ["items_view.py"])
    assert module.main() == 0
    assert not path.exists()


def test_routing_times_actual_decision_even_without_a_match(tmp_path, monkeypatch):
    from lib import agent_router

    class Registry:
        def active_agents(self):
            return []

    path = tmp_path / "metrics.jsonl"
    monkeypatch.setattr(agent_router, "_OPERATION_METRICS", path, raising=False)
    result = agent_router.AgentRouter(Registry()).route("synthetic")
    assert result.match is None
    record = json.loads(path.read_text(encoding="utf-8"))
    assert record["operation"] == "routing_decision"
    assert record["started_at"] and record["ended_at"]


def test_malformed_and_legacy_missing_samples_are_not_silent(runner):
    runner._OPERATION_METRICS.write_text(
        "not-json\n[]\n" + json.dumps({"operation": "routing_decision", "timestamp": "invalid"}) + "\n",
        encoding="utf-8",
    )
    runner._EXT_AGENT_METRICS.write_text("\n".join(json.dumps(row) for row in [
        {"record_type": "invocation", "timestamp": _timestamp()},
        {"record_type": "routing_decision", "timestamp": _timestamp()},
        {"record_type": "routing_decision", "timestamp": _timestamp(20), "routing_ms": 20},
    ]), encoding="utf-8")
    operations = runner.analyze_performance()["operations"]
    assert "status_query" not in operations
    assert operations["routing_decision"]["missing_observations"] == 1


def test_invalid_config_targets_and_text_output(runner, monkeypatch, capsys):
    path = Path(runner.__file__).parent.parent / "config" / "sla.yaml"
    path.write_text("targets: [", encoding="utf-8")
    assert runner._run_sla_assertion() == 1
    assert "failed to parse" in capsys.readouterr().out
    assert runner._run_sla_assertion(as_json=True) == 1
    assert json.loads(capsys.readouterr().out)["status"] == "ERROR"
    path.write_text("targets: {}", encoding="utf-8")
    assert runner._run_sla_assertion() == 1
    assert "no targets" in capsys.readouterr().out
    path.write_text("targets:\n  invalid: []", encoding="utf-8")
    assert runner._run_sla_assertion(as_json=True) == 1
    assert json.loads(capsys.readouterr().out)["sla_results"][0]["error"] == "invalid target"
    targets = {
        "status": {"source": "performance", "field": "operations.routing_decision.p95_seconds",
                   "proxy": "pipeline.p95_seconds", "threshold": 2},
    }
    path.write_text(yaml.safe_dump({"targets": targets}), encoding="utf-8")
    _records(runner._OPERATION_METRICS, "routing_decision", [0.1] * 100)
    assert runner._run_sla_assertion() == 0
    output = capsys.readouterr().out
    assert "observations=100 avg=0.1 max=0.1" in output
    assert "legacy proxy (not asserted)" in output
    path.unlink()
    assert runner._run_sla_assertion() == 1
    assert "not found" in capsys.readouterr().out


def test_invalid_observations_and_non_timeout_errors(runner, monkeypatch, capsys, tmp_path):
    module = _module("g28_collection", ROOT / "scripts" / "lib" / "metrics_collection.py")
    path = tmp_path / "metrics.jsonl"
    with pytest.raises(ValueError, match="fixture"):
        with module.timed_operation("routing_decision", metrics_file=path):
            raise ValueError("fixture")
    assert json.loads(path.read_text(encoding="utf-8"))["outcome"] == "error"
    monkeypatch.setattr(runner, "analyze_performance", lambda days: {"value": True})
    target = {"status": {"source": "performance", "field": "value", "threshold": 2}}
    code, report = _assertion(runner, monkeypatch, capsys, target)
    assert code == 1 and report["sla_results"][0]["error"] == "non-numeric observation"
    monkeypatch.setattr(runner, "analyze_performance", lambda days: {"value": float("inf")})
    code, report = _assertion(runner, monkeypatch, capsys, target)
    assert code == 1 and report["sla_results"][0]["error"] == "non-finite observation"
