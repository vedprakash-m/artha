"""Unit tests for scripts/pipeline.py — connector pipeline orchestrator."""
from __future__ import annotations

import json
import io
import sys
import subprocess
import textwrap
import os
import math
import shutil
import time
import types
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest
import yaml


# Ensure scripts/ is importable
_SCRIPTS = Path(__file__).resolve().parent.parent.parent / "scripts"


def test_t15_catchup_strict_before_dispatch(monkeypatch, tmp_path, capsys):
    import pipeline
    from lib import catchup

    monkeypatch.setenv("ARTHA_LOCAL_DIR", str(tmp_path))
    monkeypatch.setattr(catchup, "start", lambda **kwargs: pytest.fail("dispatch reached"))
    for args in (
        ["--catchup", "start", "--run-id", "old"],
        ["--catchup", "start", "--take-over", "--take-over"],
        ["--catchup", "write", "--run-id", "run", "--target", "state/../escape"],
        ["--catchup", "write", "--run-id", "run", "--target", "state/work/private.md"],
        ["--catchup", "finish", "--run-id", "run", "--briefing", "elsewhere"],
        ["--catchup", "write", "--run-id", "run", "--target", "state/goals.md",
         "--input", str(tmp_path / "catchup" / "other" / "draft.md")],
    ):
        assert pipeline.main(args) == 2
    for option in ("--resume", "--begin-publication", "--finish-publication", "--cancel-publication",
                   "--publication-proposal", "--composed-proposal"):
        assert pipeline.main([option]) == 2
    assert not list(tmp_path.iterdir())


def test_s4_strict_process_touches_no_paths(tmp_path):
    local = tmp_path / "missing"
    result = subprocess.run([sys.executable, str(_SCRIPTS / "pipeline.py"), "--catchup", "write",
                             "--run-id", "run", "--target", "state/../outside"],
                            env={**os.environ, "ARTHA_LOCAL_DIR": str(local)}, capture_output=True)
    assert result.returncode == 2
    assert not local.exists()


def test_t3_lock_wait_names_owner_and_retry_action(monkeypatch, capsys):
    import handoff
    import pipeline
    from catchup_core.session_lock import SessionBusy
    from lib import catchup

    def busy(**kwargs):
        raise SessionBusy("synthetic lock held")

    monkeypatch.setattr(catchup, "start", busy)
    monkeypatch.setattr(handoff, "active_pending", lambda: {"run_id": "owner-run", "host": "host-owner"})
    monkeypatch.setattr(pipeline.time, "sleep", lambda _seconds: None)
    assert pipeline.main(["--catchup", "start"]) == 3
    data = json.loads(capsys.readouterr().out)
    assert data["outcome"] == "read_only"
    assert data["owner"] == {"run_id": "owner-run", "host": "host-owner"}
    assert "retry start" in data["action"]


def test_s4_preflight_writes_require_current_run(monkeypatch):
    import checkpoint
    import preflight
    calls = []
    monkeypatch.setattr(checkpoint, "current_run", lambda: None)
    monkeypatch.setattr(preflight, "_compact_health_check", lambda: calls.append("health"))
    monkeypatch.setattr(preflight, "_write_device_context", lambda: calls.append("device"))
    preflight.run_owned_writes()
    assert calls == []
    monkeypatch.setattr(checkpoint, "current_run", lambda: {"run_id": "run"})
    preflight.run_owned_writes()
    assert calls == ["health", "device"]


def test_s4_checkpoint_per_file_and_current(monkeypatch, tmp_path):
    import checkpoint
    from lib import local_paths

    target = tmp_path / "pipeline-checkpoint.json"
    monkeypatch.setattr(local_paths, "pipeline_checkpoint_path", lambda: target)
    assert checkpoint.current_run() is None
    record = {
        "schema": 2, "run_id": "first", "host": "host", "started_utc": "now",
        "local_date": "today", "timezone": "UTC", "fetch_end_utc": "now",
        "start_digests": {}, "start_refs": {}, "writes": {}, "connectors": {},
        "archive": None, "history_done": False, "health_done": False,
        "protected": False, "warnings": [],
    }
    checkpoint.open_run(record)
    checkpoint.record_write("first", "state/a.md", intent_sha="abc", before_sha="old", result="intent")
    checkpoint.record_write("first", "state/b.md", intent_sha="def", before_sha="old", result="saved")
    assert set(checkpoint.current_run()["writes"]) == {"state/a.md", "state/b.md"}
    with pytest.raises(checkpoint.PipelineCheckpointConflict, match="a newer Catch-up replaced"):
        checkpoint.record_write("old", "state/a.md", result="saved")
    checkpoint.close_run("first")
    assert not target.exists()


def test_s4_start_and_old_writes(monkeypatch, tmp_path):
    import checkpoint
    from lib import catchup, local_paths
    import handoff
    import preflight
    import state_guard

    root = tmp_path / "repo"
    (root / "state").mkdir(parents=True)
    config = root / "config"
    config.mkdir()
    (config / "user_profile.yaml").write_text(
        "private_overrides:\n  device_suppress: []\n", encoding="utf-8",
    )
    local = tmp_path / "local"
    monkeypatch.setenv("ARTHA_LOCAL_DIR", str(local))
    monkeypatch.setattr(local_paths, "pipeline_checkpoint_path", lambda: local / "pipeline-checkpoint.json")
    monkeypatch.setattr(catchup, "_root", lambda: root)
    monkeypatch.setattr(handoff, "pending_owner", lambda: None)
    monkeypatch.setattr(handoff, "mark_pending", lambda run_id, host: None)
    monkeypatch.setattr(state_guard, "snapshot", lambda **kwargs: (0, "synthetic"))
    monkeypatch.setattr(catchup, "_eligibility", lambda: None)
    for guard in ("check_guardrails_yaml", "check_pii_guard", "check_vault_policy_enforcement", "check_eval_alerts"):
        monkeypatch.setattr(preflight, guard, lambda: preflight.CheckResult("fixture", "P0", True, "OK"))
    monkeypatch.setattr(catchup, "_preflight_writes", lambda: (None, False))
    monkeypatch.setattr(catchup, "_skills", lambda: None)
    monkeypatch.setattr(catchup, "_collect", lambda run: {"results": {}, "blind": []})
    monkeypatch.setattr(catchup, "_propose", lambda run: None)
    monkeypatch.setattr(catchup, "_backup_changed", lambda root: False)
    monkeypatch.setattr(catchup, "_history", lambda root: [])
    monkeypatch.setattr("profile_loader.get", lambda *args, **kwargs: "UTC")
    first = catchup.start()
    assert first["outcome"] == "ready"
    second = catchup.start()
    assert second["run_id"] != first["run_id"]
    assert catchup.write(run_id=first["run_id"], target="state/goals.md")["outcome"] == "refused"
    assert checkpoint.current_run()["run_id"] == second["run_id"]


def test_s4_write_per_file_stale_and_settle(monkeypatch, tmp_path):
    import checkpoint
    from lib import catchup, local_paths, state_writer

    root = tmp_path / "repo"
    (root / "state").mkdir(parents=True)
    (root / "config").mkdir()
    (root / "config" / "state_registry.yaml").write_text(
        "state_files:\n  - path: state/finance.md.age\n", encoding="utf-8")
    local = tmp_path / "local"
    monkeypatch.setenv("ARTHA_LOCAL_DIR", str(local))
    monkeypatch.setattr(local_paths, "pipeline_checkpoint_path", lambda: local / "pipeline-checkpoint.json")
    monkeypatch.setattr(catchup, "_root", lambda: root)
    run = {"schema": 2, "run_id": "run", "host": "host", "started_utc": "now",
           "local_date": "today", "timezone": "UTC", "fetch_end_utc": "now",
           "start_digests": {}, "start_refs": {}, "writes": {}, "connectors": {},
           "archive": None, "history_done": False, "health_done": False, "protected": False, "warnings": []}
    checkpoint.open_run(run)
    texts = {name: f"---\nschema_version: '1.0'\ndomain: {name}\nlast_updated: '2026-01-01'\n---\nold\n"
             for name in ("goals", "decisions")}
    for name, text in texts.items():
        (root / "state" / f"{name}.md").write_text(text, encoding="utf-8")
    revisions = {name: state_writer.read_versioned(root / "state" / f"{name}.md")[1].revision
                 for name in texts}
    catchup._private_directory(local / "catchup")
    catchup._private_directory(local / "catchup" / "run")
    for name, text in texts.items():
        draft = local / "catchup" / "run" / f"{name}.md"
        draft.write_text(text.replace("old", "new"), encoding="utf-8")
        assert catchup.write(run_id="run", target=f"state/{name}.md",
                              expected_revision=revisions[name], input_path=str(draft))["outcome"] == "saved"
    assert set(checkpoint.current_run()["writes"]) == {"state/goals.md", "state/decisions.md"}
    assert catchup.write(run_id="run", target="state/goals.md", expected_revision=revisions["goals"],
                          input_path=str(draft))["outcome"] == "refused"
    checkpoint.record_write("run", "state/goals.md", intent_sha="different", before_sha="old", result="intent")
    settled = catchup.settle(run_id="run")
    assert settled["outcome"] == "settled"
    assert "outside change kept" in settled["message"]
    assert not (local / "catchup" / "run").exists()


def test_s4_encrypted_writes_keep_both_files(monkeypatch, tmp_path):
    import checkpoint
    from lib import catchup, local_paths
    import foundation

    root = tmp_path / "repo"
    (root / "state").mkdir(parents=True)
    local = tmp_path / "local"
    monkeypatch.setenv("ARTHA_LOCAL_DIR", str(local))
    monkeypatch.setattr(local_paths, "pipeline_checkpoint_path", lambda: local / "pipeline-checkpoint.json")
    monkeypatch.setattr(catchup, "_root", lambda: root)
    monkeypatch.setattr(catchup, "_input", lambda run_id, path, **_kwargs: "plain")
    class Vault:
        def __init__(self):
            self.values = {}
        def revision_for(self, name):
            return name in self.values, "a" * 64 if name in self.values else ""
        def read(self, name):
            return self.values[name]
        def write(self, name, text, **kwargs):
            assert kwargs["run_id"] == "run"
            self.values[name] = text
            (root / "state" / f"{name}.md.age").write_text("cipher", encoding="utf-8")
    vault = Vault()
    monkeypatch.setattr(foundation, "get_age_vault", lambda **kwargs: vault)
    monkeypatch.setattr(sys, "stdin", io.TextIOWrapper(io.BytesIO(b"plain")))
    checkpoint.open_run({"schema": 2, "run_id": "run", "host": "host", "started_utc": "now",
                         "local_date": "today", "timezone": "UTC", "fetch_end_utc": "now",
                         "start_digests": {}, "start_refs": {}, "writes": {}, "connectors": {},
                         "archive": None, "history_done": False, "health_done": False,
                         "protected": False, "warnings": []})
    for name in ("goals", "decisions"):
        assert catchup.write(run_id="run", target=f"state/{name}.md.age")["outcome"] == "saved"
    assert set(checkpoint.current_run()["writes"]) == {"state/goals.md.age", "state/decisions.md.age"}


def test_s4_open_item_refs_refuse_reopen_and_allow_new():
    from lib.state_writer import StateWriteConflict, check_open_item_changes
    old = "- id: OI-1\n  status: closed\n  source_ref: gmail:old\n"
    new = "- id: OI-2\n  status: open\n  source_ref: gmail:old\n"
    with pytest.raises(StateWriteConflict):
        check_open_item_changes(Path("state/open_items.md"), old, new, {"gmail:old": 1})
    fresh = "- id: OI-3\n  status: open\n  source_ref: gmail:new\n"
    check_open_item_changes(Path("state/open_items.md"), old, old + fresh, {"gmail:old": 1})


def _write_registry(monkeypatch, tmp_path, connector):
    import pipeline

    connectors = connector if isinstance(connector, list) else [connector]
    registry = tmp_path / "connectors.yaml"
    registry.write_text(
        yaml.safe_dump({
            "connectors": {
                item["name"]: {
                    key: value for key, value in item.items() if key != "name"
                }
                for item in connectors
            },
        }),
        encoding="utf-8",
    )
    monkeypatch.setattr(pipeline, "_CONNECTORS_YAML", registry)
    return registry


def _isolated_registry(monkeypatch, tmp_path, connector):
    import pipeline

    root = tmp_path / "isolated"
    scripts = root / "scripts"
    shutil.copytree(_SCRIPTS, scripts)
    config = root / "config"
    config.mkdir()
    registry = config / "connectors.yaml"
    registry.write_text(
        yaml.safe_dump({
            "connectors": {
                connector["name"]: {
                    key: value
                    for key, value in connector.items()
                    if key != "name"
                },
            },
        }),
        encoding="utf-8",
    )
    monkeypatch.setattr(pipeline, "_REPO_ROOT", root)
    monkeypatch.setattr(pipeline, "_CONNECTORS_YAML", registry)
    monkeypatch.setattr(pipeline, "__file__", str(scripts / "pipeline.py"))
    return root, scripts, registry


def _synthetic_health_connector(**fetch):
    return {
        "name": "synthetic",
        "enabled": True,
        "surface": "personal",
        "operation": "fetch",
        "fetch": {"handler": "connectors.synthetic", **fetch},
        "health_check": {
            "handler": "connectors.synthetic",
            "non_refreshing_auth": True,
        },
    }


def _bounded_health_effects(
    monkeypatch, tmp_path, connector, *, loader=None, auth=None,
    before_import=None, after_import=None,
):
    import pipeline
    from lib.bounded_process import run_bounded

    _, scripts, registry = _isolated_registry(monkeypatch, tmp_path, connector)
    events = tmp_path / "worker-events"
    events.write_text("", encoding="utf-8")
    (tmp_path / "sitecustomize.py").write_text(textwrap.dedent(f"""\
        import builtins
        from pathlib import Path
        from lib import auth

        registry = Path({str(registry)!r})
        events = Path({str(events)!r})
        replacement = {before_import!r}
        original_open = builtins.open
        opens = 0

        def record(event):
            with original_open(events, "a", encoding="utf-8") as stream:
                stream.write(event + "\\n")

        def change(value):
            if value == "missing":
                registry.unlink()
            elif value == "unreadable":
                registry.write_text("connectors: [", encoding="utf-8")
            else:
                import yaml
                registry.write_text(yaml.safe_dump(value), encoding="utf-8")

        def registry_open(path, *args, **kwargs):
            global opens
            if Path(path) == registry:
                opens += 1
                if opens == 2 and replacement is not None:
                    change(replacement)
            return original_open(path, *args, **kwargs)

        def no_auth(*args, **kwargs):
            record("auth")
            raise AssertionError("authentication reached")

        builtins.open = registry_open
        auth.load_auth_context = no_auth
    """), encoding="utf-8")
    (scripts / "connectors" / "rss_feed.py").write_text(textwrap.dedent(f"""\
        from pathlib import Path

        registry = Path({str(registry)!r})
        events = Path({str(events)!r})
        with events.open("a", encoding="utf-8") as stream:
            stream.write("import\\n")
        replacement = {after_import!r}
        if replacement is not None:
            import yaml
            registry.write_text(yaml.safe_dump(replacement), encoding="utf-8")

        def health_check(auth):
            return True
    """), encoding="utf-8")
    monkeypatch.setenv(
        "PYTHONPATH", os.pathsep.join(filter(None, (
            str(tmp_path), str(scripts), os.environ.get("PYTHONPATH"),
        ))),
    )

    def observed(*args, **kwargs):
        result = run_bounded(*args, **kwargs)
        for event in events.read_text(encoding="utf-8").splitlines():
            if event == "import" and loader is not None:
                loader("connectors.rss_feed")
            if event == "auth" and auth is not None:
                auth()
        return result

    monkeypatch.setattr(pipeline, "run_bounded", observed)
    return registry


# ── Fixtures ─────────────────────────────────────────────────────────────────

@pytest.fixture(autouse=True)
def _isolated_pipeline_progress(tmp_path, monkeypatch):
    import pipeline

    local = tmp_path / "local"
    monkeypatch.setenv("ARTHA_LOCAL_DIR", str(local))
    monkeypatch.setattr(pipeline, "_CHECKPOINT_JSON", local / "pipeline-checkpoint.json")
    monkeypatch.setattr(pipeline, "_CONNECTORS_YAML", tmp_path / "connectors.yaml")


@pytest.fixture
def sample_cfg(tmp_path, monkeypatch):
    """Minimal connectors config dict."""
    from lib import capability_scope

    monkeypatch.setitem(capability_scope._REVIEWED_CONNECTOR_HANDLERS, "test_email",
                        frozenset({"connectors.google_email", "connectors.synthetic"}))
    monkeypatch.setitem(capability_scope._REVIEWED_CONNECTOR_HANDLERS, "disabled_cal",
                        frozenset({"connectors.google_calendar"}))
    cfg = {
        "connectors": {
            "test_email": {
                "type": "email",
                "enabled": True,
                "ownership": "personal",
                "operation": "fetch",
                "fetch": {
                    "handler": "connectors.google_email",
                    "max_results": 50,
                },
                "health_check": {
                    "handler": "connectors.google_email",
                    "non_refreshing_auth": True,
                },
                "retry": {
                    "max_attempts": 2,
                    "base_delay_seconds": 0.01,
                    "backoff_multiplier": 1,
                    "max_delay_seconds": 0.1,
                },
            },
            "disabled_cal": {
                "type": "calendar",
                "enabled": False,
                "ownership": "personal",
                "operation": "fetch",
                "fetch": {"handler": "connectors.google_calendar"},
            },
        }
    }
    (tmp_path / "connectors.yaml").write_text(yaml.safe_dump(cfg), encoding="utf-8")
    return cfg


@pytest.fixture
def empty_cfg():
    return {"connectors": {}}


@pytest.mark.parametrize(
    ("argv", "read_only"),
    [
        (["--list"], False),
        (["--health"], True),
        (["--dry-run"], True),
    ],
)
def test_t01_passive_routes_bypass_writer_startup(
    argv, read_only, tmp_path, monkeypatch
):
    import pipeline

    pending = tmp_path / "tmp" / "briefing_incoming_test.md"
    pending.parent.mkdir()
    pending.write_text("synthetic pending briefing", encoding="utf-8")
    (tmp_path / "writer.lock").write_text("held", encoding="utf-8")

    fence = MagicMock(side_effect=AssertionError("writer fence reached"))
    ingest = MagicMock(side_effect=AssertionError("draft ingest reached"))
    monkeypatch.setattr(pipeline, "_REPO_ROOT", tmp_path)
    monkeypatch.setattr(pipeline, "writer_fence", fence)
    monkeypatch.setattr(pipeline, "_ingest_pending_briefs", ingest)
    monkeypatch.setattr(pipeline, "load_connectors_config", lambda: {"connectors": {}})
    monkeypatch.setattr(pipeline, "run_health_checks", lambda *a, **k: 0)
    monkeypatch.setattr(pipeline, "_passive_health_report", lambda *_args: 0)
    execute = MagicMock(side_effect=AssertionError("pipeline execution reached"))
    monkeypatch.setattr(pipeline, "run_pipeline", execute)
    if read_only:
        monkeypatch.setenv("ARTHA_PREFLIGHT_READ_ONLY", "1")

    assert pipeline.main(argv) == 0
    fence.assert_not_called()
    ingest.assert_not_called()
    execute.assert_not_called()
    assert pending.read_text(encoding="utf-8") == "synthetic pending briefing"


def test_t01_help_bypasses_writer_startup(tmp_path, monkeypatch):
    import pipeline

    pending = tmp_path / "tmp" / "briefing_incoming_test.md"
    pending.parent.mkdir()
    pending.write_text("synthetic pending briefing", encoding="utf-8")
    (tmp_path / "writer.lock").write_text("held", encoding="utf-8")

    fence = MagicMock(side_effect=AssertionError("writer fence reached"))
    ingest = MagicMock(side_effect=AssertionError("draft ingest reached"))
    monkeypatch.setattr(pipeline, "_REPO_ROOT", tmp_path)
    monkeypatch.setattr(pipeline, "writer_fence", fence)
    monkeypatch.setattr(pipeline, "_ingest_pending_briefs", ingest)

    with pytest.raises(SystemExit) as exc_info:
        pipeline.main(["--help"])

    assert exc_info.value.code == 0
    fence.assert_not_called()
    ingest.assert_not_called()
    assert pending.exists()


def test_lazy_auth_loader_defers_and_uses_auth_module(monkeypatch):
    import pipeline

    sentinel = {"token": "synthetic"}
    with patch("lib.auth.load_auth_context", return_value=sentinel) as load:
        assert pipeline.load_auth_context({"name": "synthetic"}) is sentinel
    load.assert_called_once_with({"name": "synthetic"})


def test_config_loader_reports_missing_yaml_without_guessing(monkeypatch, capsys):
    import builtins
    import pipeline

    original_import = builtins.__import__

    def blocked_import(name, *args, **kwargs):
        if name == "yaml":
            raise ModuleNotFoundError("synthetic missing yaml")
        return original_import(name, *args, **kwargs)

    monkeypatch.setattr(builtins, "__import__", blocked_import)
    with pytest.raises(SystemExit) as raised:
        pipeline.load_connectors_config()

    assert raised.value.code == 2
    assert "PyYAML not installed" in capsys.readouterr().err


@pytest.fixture
def unicode_connector_registry(monkeypatch, tmp_path):
    import pipeline

    registry = tmp_path / "connectors.yaml"
    registry.write_text(textwrap.dedent("""\
        connectors:
          gmail:
            description: Synthetic email — Unicode
            provider: google
            auth:
              method: oauth2
              token_file: gmail-token.json
            fetch:
              handler: connectors.google_email
              account: owner@example.invalid
            health_check:
              handler: connectors.google_email
              non_refreshing_auth: true
          google_calendar:
            description: Synthetic calendar — Unicode
            provider: google
            auth:
              method: oauth2
              token_file: gcal-token.json
            fetch:
              handler: connectors.google_calendar
              account: owner@example.invalid
              calendar_ids: [primary]
            health_check:
              handler: connectors.google_calendar
              non_refreshing_auth: true
        """), encoding="utf-8")
    monkeypatch.setattr(pipeline, "_CONNECTORS_YAML", registry)
    return registry


def test_connector_registry_and_health_binding_under_cp1252(
    monkeypatch, unicode_connector_registry,
):
    import builtins
    import locale
    import pipeline

    registry = unicode_connector_registry
    original_open = builtins.open
    monkeypatch.setattr(locale, "getpreferredencoding", lambda _do_setlocale=True: "cp1252")

    def cp1252_open(path, mode="r", *args, **kwargs):
        if Path(path) == registry and "b" not in mode and "encoding" not in kwargs:
            kwargs["encoding"] = "cp1252"
        return original_open(path, mode, *args, **kwargs)

    monkeypatch.setattr(builtins, "open", cp1252_open)
    with original_open(registry, encoding="utf-8") as stream:
        expected = yaml.safe_load(stream)
    assert "â€”" in original_open(registry, encoding="cp1252").read()
    assert pipeline.load_connectors_config() == expected

    loader = MagicMock(return_value=types.SimpleNamespace(health_check=lambda _auth, **_kwargs: True))
    auth = MagicMock(return_value={})
    monkeypatch.setattr(pipeline, "_load_handler", loader)
    monkeypatch.setattr(pipeline, "load_auth_context", auth)
    for name, entry in expected["connectors"].items():
        assert "—" in entry["description"]
        conn = pipeline._current_connector_binding(expected, name)
        assert pipeline._health_worker_binding(conn, name) == conn
        outcome = pipeline._run_health_worker(
            conn, entry["health_check"]["handler"], time.monotonic() + 5,
            allow_refresh=False,
        )
        assert outcome["ok"] is True, outcome
    assert loader.call_count == auth.call_count == 2


def test_connector_registry_and_health_binding_subprocess_without_python_utf8(
    unicode_connector_registry,
):
    registry = unicode_connector_registry
    code = textwrap.dedent("""\
        import builtins
        import locale
        import sys
        import time
        from pathlib import Path
        from types import SimpleNamespace
        import yaml
        import pipeline

        assert sys.flags.utf8_mode == 0
        registry = Path(sys.argv[1])
        pipeline._CONNECTORS_YAML = registry
        original_open = builtins.open
        locale.getpreferredencoding = lambda _do_setlocale=True: "cp1252"
        def cp1252_open(path, mode="r", *args, **kwargs):
            if Path(path) == registry and "b" not in mode and "encoding" not in kwargs:
                kwargs["encoding"] = "cp1252"
            return original_open(path, mode, *args, **kwargs)
        builtins.open = cp1252_open
        with original_open(registry, encoding="utf-8") as stream:
            expected = yaml.safe_load(stream)
        assert "â€”" in original_open(registry, encoding="cp1252").read()
        assert pipeline.load_connectors_config() == expected
        calls = []
        pipeline._load_handler = lambda path: calls.append(path) or SimpleNamespace(
            health_check=lambda _auth, **_kwargs: True)
        pipeline.load_auth_context = lambda *_args, **_kwargs: {}
        for name, entry in expected["connectors"].items():
            assert "—" in entry["description"]
            conn = pipeline._current_connector_binding(expected, name)
            assert pipeline._health_worker_binding(conn, name) == conn
            outcome = pipeline._run_health_worker(
                conn, entry["health_check"]["handler"], time.monotonic() + 5,
                allow_refresh=False)
            assert outcome["ok"] is True, outcome
        assert len(calls) == 2
        print("ok")
        """)
    env = {**os.environ, "PYTHONUTF8": "0", "PYTHONCOERCECLOCALE": "0",
           "PYTHONIOENCODING": "utf-8"}
    result = subprocess.run(
        [sys.executable, "-B", "-c", code, str(registry)],
        capture_output=True, text=True, encoding="utf-8", cwd=str(_SCRIPTS), env=env,
    )
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == "ok"


def test_main_continues_when_bootstrap_module_is_unavailable(monkeypatch):
    import contextlib
    import pipeline

    monkeypatch.setitem(sys.modules, "_bootstrap", None)
    monkeypatch.setattr(pipeline, "writer_fence", lambda _root: contextlib.nullcontext())
    monkeypatch.setattr(pipeline, "_ingest_pending_briefs", lambda: None)
    monkeypatch.setattr(pipeline, "load_connectors_config", lambda: {"connectors": {}})
    monkeypatch.setattr(pipeline, "run_pipeline", lambda *a, **k: 0)

    assert pipeline.main(["--dry-run"]) == 0


def test_main_digest_rejection_applies_to_direct_internal_entry(monkeypatch):
    import pipeline

    monkeypatch.setattr(
        pipeline,
        "_run_digest_mode",
        MagicMock(side_effect=AssertionError("digest dispatched")),
    )

    assert pipeline._main(["--mode", "digest", "--dry-run"]) == 2


@pytest.mark.parametrize(
    ("argv", "read_only"),
    [
        (["--mode", "digest", "--list"], False),
        (["--mode", "digest", "--dry-run"], False),
        (["--mode", "digest", "--health"], False),
        (["--mode", "digest"], True),
    ],
)
def test_t01_digest_rejects_passive_mix_before_dispatch(
    argv, read_only, monkeypatch
):
    import pipeline

    fence = MagicMock(side_effect=AssertionError("writer fence reached"))
    digest = MagicMock(side_effect=AssertionError("digest dispatched"))
    monkeypatch.setattr(pipeline, "writer_fence", fence)
    monkeypatch.setattr(pipeline, "_run_digest_mode", digest)
    if read_only:
        monkeypatch.setenv("ARTHA_PREFLIGHT_READ_ONLY", "1")

    assert pipeline.main(argv) == 2
    fence.assert_not_called()
    digest.assert_not_called()


def test_t01_cold_import_defers_bootstrap_yaml_and_logger():
    code = f"sys_path = {str(_SCRIPTS)!r}\n" + textwrap.dedent(
        """
        import importlib.abc
        import sys
        import types
        sys.path.insert(0, sys_path)

        class BlockYaml(importlib.abc.MetaPathFinder):
            def find_spec(self, fullname, path=None, target=None):
                if fullname == "yaml":
                    raise AssertionError("yaml imported before passive dispatch")
                return None

        bootstrap = types.ModuleType("_bootstrap")
        bootstrap.reexec_in_venv = lambda *a, **k: (_ for _ in ()).throw(
            AssertionError("bootstrap reached")
        )
        logger = types.ModuleType("lib.logger")
        logger.get_logger = lambda *a, **k: (_ for _ in ()).throw(
            AssertionError("logger initialized")
        )
        logger.begin_session_trace = logger.get_logger
        sys.modules["_bootstrap"] = bootstrap
        sys.modules["lib.logger"] = logger
        blocker = BlockYaml()
        sys.meta_path.insert(0, blocker)
        import pipeline
        assert "yaml" not in sys.modules
        sys.meta_path.remove(blocker)
        pipeline.load_connectors_config = lambda: {"connectors": {}}
        assert pipeline.main(["--list"]) == 0
        """
    )
    env = os.environ.copy()
    env["ARTHA_PREFLIGHT_READ_ONLY"] = "0"
    result = subprocess.run(
        [sys.executable, "-c", code],
        cwd=_SCRIPTS.parent,
        env=env,
        text=True,
        capture_output=True,
        check=False,
    )
    assert result.returncode == 0, result.stderr


def test_t01_connected_health_positive_control(monkeypatch, tmp_path):
    import pipeline

    cfg = {
        "connectors": {
            "test": {
                "enabled": True,
                "provider": "google",
                "auth": {
                    "method": "oauth2",
                    "token_file": "gmail-oauth-token.json",
                },
                "fetch": {
                    "handler": "connectors.google_email",
                    "account": "owner@example.invalid",
                },
                "health_check": {
                    "handler": "connectors.google_email",
                    "non_refreshing_auth": True,
                },
            }
        }
    }
    connector = {"name": "gmail", **cfg["connectors"]["test"]}
    _, scripts, _ = _isolated_registry(
        monkeypatch, tmp_path, connector
    )
    marker = tmp_path / "bounded-worker.marker"
    cold_marker = tmp_path / "cold-worker.marker"
    (tmp_path / "sitecustomize.py").write_text(
        "import sys, types\n"
        "from pathlib import Path\n"
        "from lib import auth\n"
        f"marker={str(marker)!r}\n"
        f"cold={str(cold_marker)!r}\n"
        "open(cold,'w').write('true' if sys.dont_write_bytecode else 'false')\n"
        "def load_auth_context(connector, *, allow_refresh=True):\n"
        " open(marker,'a').write(f'auth:{allow_refresh}\\n')\n"
        " return {'provider':'synthetic'}\n"
        "def health_check(context):\n"
        " open(marker,'a').write('handler\\n')\n"
        " return context['provider']=='synthetic'\n"
        "auth.load_auth_context=load_auth_context\n"
        "fake=types.ModuleType('connectors.google_email')\n"
        "fake.health_check=health_check\n"
        "sys.modules['connectors.google_email']=fake\n"
    )
    env = os.environ.copy()
    env["PYTHONPATH"] = (
        str(tmp_path) + os.pathsep + str(scripts) + os.pathsep
        + env.get("PYTHONPATH", "")
    )
    monkeypatch.setattr(os, "environ", env)
    deadline = time.monotonic() + 15.0

    ok, error = pipeline._run_health_stage_bounded(
        connector,
        "connectors.google_email",
        deadline,
        allow_refresh=False,
    )

    assert ok is True and error is None
    assert marker.read_text().splitlines() == ["auth:False", "handler"]
    assert cold_marker.read_text() == "true"


def test_t03_health_is_local_unless_connection_is_explicit(monkeypatch):
    import pipeline

    connected = MagicMock(side_effect=AssertionError("connected health reached"))
    local = MagicMock(return_value=0)
    monkeypatch.setattr(pipeline, "run_health_checks", connected)
    monkeypatch.setattr(pipeline, "_passive_health_report", local)
    monkeypatch.setattr(pipeline, "load_connectors_config", lambda: {"connectors": {}})

    assert pipeline._main(["--health", "--source", "google_calendar"]) == 0
    local.assert_called_once_with(["google_calendar"])
    connected.assert_not_called()


def test_t03_explicit_connected_health_requires_source(monkeypatch):
    import pipeline

    probe = MagicMock(side_effect=AssertionError("provider health reached"))
    monkeypatch.setattr(pipeline, "load_connectors_config", probe)

    assert pipeline._main(["--health", "--connected"]) == 2
    probe.assert_not_called()


def test_t03_connected_flag_requires_health_route(monkeypatch):
    import pipeline

    dispatch = MagicMock(side_effect=AssertionError("pipeline dispatch reached"))
    monkeypatch.setattr(pipeline, "run_pipeline", dispatch)

    assert pipeline._main(["--connected", "--source", "gmail"]) == 2
    dispatch.assert_not_called()


def test_t03_explicit_connected_health_reaches_scoped_probe(monkeypatch):
    import pipeline

    cfg = {"connectors": {"synthetic": {"enabled": True}}}
    probe = MagicMock(return_value=0)
    monkeypatch.setattr(pipeline, "load_connectors_config", lambda: cfg)
    monkeypatch.setattr(pipeline, "run_health_checks", probe)
    monkeypatch.setattr(
        pipeline, "_passive_health_report",
        MagicMock(side_effect=AssertionError("local route reached")),
    )

    assert pipeline._main(
        ["--health", "--connected", "--source", "synthetic"]
    ) == 0
    probe.assert_called_once_with(
        cfg, source_filter=["synthetic"], verbose=False
    )


def test_t65_confirm_scope_cli_flag_is_forwarded(monkeypatch):
    import pipeline

    run = MagicMock(return_value=0)
    monkeypatch.setattr(pipeline, "_ingest_pending_briefs", lambda: None)
    monkeypatch.setattr(pipeline, "load_connectors_config", lambda: {
        "connectors": {"google_calendar": {"enabled": True}},
    })
    monkeypatch.setattr(pipeline, "run_pipeline", run)

    assert pipeline._main([
        "--source", "google_calendar", "--confirm-scope", "--calendar-id", "calendar-owner",
    ]) == 0
    assert run.call_args.kwargs["confirm_scope"] is True
    assert run.call_args.kwargs["calendar_id"] == "calendar-owner"


def test_pipeline_auth_wrapper_forwards_refresh_policy(monkeypatch):
    import pipeline

    def load(connector, *, allow_refresh=True):
        return {"connector": connector, "allow_refresh": allow_refresh}

    monkeypatch.setattr("lib.auth.load_auth_context", load)

    assert pipeline.load_auth_context(
        {"name": "synthetic"}, allow_refresh=False,
    )["allow_refresh"] is False


def test_t01_passive_health_uses_cached_evidence_without_effects(
    tmp_path, monkeypatch, capsys
):
    import pipeline

    local = tmp_path / "local"
    local.mkdir()
    root = tmp_path / "root"
    (root / "config").mkdir(parents=True)
    (root / "config" / "user_profile.yaml").write_text(
        "schema_version: 1\n", encoding="utf-8"
    )
    (root / "state").mkdir()
    (local / "connector_coverage.json").write_text(
        '{"generated_at":"2026-12-12T00:00:00Z",'
        '"connectors":{"synthetic":{"last_run":{"status":"complete","records":1},'
        '"last_success_at":"2026-12-12T00:00:00Z"}}}',
        encoding="utf-8",
    )
    monkeypatch.setenv("ARTHA_LOCAL_DIR", str(local))
    monkeypatch.setenv("ARTHA_PREFLIGHT_READ_ONLY", "1")
    monkeypatch.setattr(pipeline, "_REPO_ROOT", root)
    monkeypatch.setattr(
        pipeline,
        "load_connectors_config",
        MagicMock(side_effect=AssertionError("connector config reached")),
    )
    monkeypatch.setattr(
        pipeline,
        "run_health_checks",
        MagicMock(side_effect=AssertionError("provider health reached")),
    )
    monkeypatch.setattr(
        pipeline,
        "load_auth_context",
        MagicMock(side_effect=AssertionError("credential load reached")),
    )
    bootstrap = MagicMock(side_effect=AssertionError("child launch reached"))
    monkeypatch.setitem(
        sys.modules,
        "_bootstrap",
        SimpleNamespace(reexec_in_venv=bootstrap),
    )
    state_writes = {
        name: MagicMock(side_effect=AssertionError(f"State write reached: {name}"))
        for name in ("mkdir", "write_text", "write_bytes", "touch", "unlink")
    }
    for name, spy in state_writes.items():
        monkeypatch.setattr(Path, name, spy)

    assert pipeline.main(["--health"]) == 0
    bootstrap.assert_not_called()
    for spy in state_writes.values():
        spy.assert_not_called()
    result = capsys.readouterr()
    assert '"mode": "local"' in result.out
    assert '"connectivity": "unknown"' in result.out


def test_t01_bare_live_health_uses_local_mode_without_provider(monkeypatch):
    import pipeline

    config = MagicMock(side_effect=AssertionError("connector config reached"))
    health = MagicMock(side_effect=AssertionError("provider health reached"))
    monkeypatch.delenv("ARTHA_PREFLIGHT_READ_ONLY", raising=False)
    monkeypatch.setattr(pipeline, "load_connectors_config", config)
    monkeypatch.setattr(pipeline, "run_health_checks", health)
    local = MagicMock(return_value=0)
    monkeypatch.setattr(pipeline, "_passive_health_report", local)

    assert pipeline.main(["--health"]) == 0
    local.assert_called_once_with(None)
    config.assert_not_called()
    config.assert_not_called()
    health.assert_not_called()


def test_t01_bare_dry_run_uses_local_catalog_without_auth(monkeypatch, capsys):
    import pipeline

    run = MagicMock(return_value=0)
    monkeypatch.delenv("ARTHA_PREFLIGHT_READ_ONLY", raising=False)
    monkeypatch.setattr(
        pipeline,
        "load_connectors_config",
        lambda **_kwargs: {"connectors": []},
    )
    monkeypatch.setattr(pipeline, "run_pipeline", run)
    monkeypatch.setattr(
        pipeline,
        "list_connectors",
        lambda cfg: print(f"catalog:{len(cfg['connectors'])}"),
    )

    assert pipeline._main(["--dry-run"]) == 0
    run.assert_not_called()
    assert "catalog:0" in capsys.readouterr().out


def test_t01_passive_list_denies_all_writes(monkeypatch):
    import pipeline

    monkeypatch.setattr(pipeline, "load_connectors_config", lambda: {"connectors": {}})
    writes = MagicMock(side_effect=AssertionError("write reached"))
    monkeypatch.setattr(Path, "mkdir", writes)
    monkeypatch.setattr(Path, "write_text", writes)
    monkeypatch.setattr(Path, "touch", writes)
    monkeypatch.setattr(Path, "unlink", writes)
    assert pipeline.main(["--list"]) == 0
    writes.assert_not_called()


@pytest.mark.parametrize(
    ("argv", "set_read_only"),
    [
        (["--list"], False),
        (["--dry-run"], True),
    ],
)
def test_t01_real_config_loader_reports_unknown_without_yaml(
    argv, set_read_only, monkeypatch, capsys
):
    import builtins
    import pipeline

    original_import = builtins.__import__

    def blocked_import(name, *args, **kwargs):
        if name == "yaml":
            raise ModuleNotFoundError("yaml blocked by synthetic bare interpreter")
        return original_import(name, *args, **kwargs)

    monkeypatch.setattr(builtins, "__import__", blocked_import)
    if set_read_only:
        monkeypatch.setenv("ARTHA_PREFLIGHT_READ_ONLY", "1")

    assert pipeline.main(argv) == 0
    output = capsys.readouterr()
    assert "unknown" in (output.out + output.err).lower()
    assert "pip install pyyaml" not in (output.out + output.err).lower()


def test_t01_passive_health_dry_run_rejects_unknown_catalog(
    monkeypatch, capsys
):
    import builtins
    import pipeline

    original_import = builtins.__import__

    def blocked_import(name, *args, **kwargs):
        if name == "yaml":
            raise ModuleNotFoundError("yaml blocked by synthetic bare interpreter")
        return original_import(name, *args, **kwargs)

    monkeypatch.setattr(builtins, "__import__", blocked_import)
    monkeypatch.setenv("ARTHA_PREFLIGHT_READ_ONLY", "1")

    assert pipeline.main(["--health", "--dry-run"]) == 0
    output = capsys.readouterr()
    combined = (output.out + output.err).lower()
    assert "unknown" in combined


# ── _normalize_connectors ────────────────────────────────────────────────────

class TestNormalizeConnectors:
    def test_dict_format(self, sample_cfg):
        from pipeline import _normalize_connectors

        result = _normalize_connectors(sample_cfg)
        assert isinstance(result, list)
        assert len(result) == 2
        names = {c["name"] for c in result}
        assert names == {"test_email", "disabled_cal"}

    def test_list_format_passthrough(self):
        from pipeline import _normalize_connectors

        cfg = {"connectors": [{"name": "a"}, {"name": "b"}]}
        result = _normalize_connectors(cfg)
        assert result == [{"name": "a"}, {"name": "b"}]

    def test_empty(self, empty_cfg):
        from pipeline import _normalize_connectors

        assert _normalize_connectors(empty_cfg) == []


class TestParserContract:
    def test_mode_parser_defaults_to_standard_and_accepts_digest(self):
        from pipeline import _parse_args

        assert _parse_args([]).mode == "standard"
        assert _parse_args(["--mode", "digest"]).mode == "digest"

    def test_mode_parser_rejects_unregistered_mode(self):
        from pipeline import _parse_args

        with pytest.raises(SystemExit):
            _parse_args(["--mode", "headline"])


# ── _enabled_connectors ─────────────────────────────────────────────────────

class TestEnabledConnectors:
    def test_excludes_disabled(self, sample_cfg):
        from pipeline import _enabled_connectors

        result = _enabled_connectors(sample_cfg, None)
        names = [c["name"] for c in result]
        assert "test_email" in names
        assert "disabled_cal" not in names

    def test_source_filter(self, sample_cfg):
        from pipeline import _enabled_connectors

        result = _enabled_connectors(sample_cfg, ["disabled_cal"])
        # disabled_cal is disabled, so even filter won't include it
        assert len(result) == 0

    def test_source_filter_match(self, sample_cfg):
        from pipeline import _enabled_connectors

        result = _enabled_connectors(sample_cfg, ["test_email"])
        assert len(result) == 1
        assert result[0]["name"] == "test_email"

    def test_no_filter_returns_all_enabled(self, sample_cfg):
        from pipeline import _enabled_connectors

        result = _enabled_connectors(sample_cfg, None)
        assert len(result) == 1


# ── Platform gating (run_on) ────────────────────────────────────────────────

class TestPlatformGating:
    """Test that run_on field gates connectors by platform."""

    @pytest.fixture(autouse=True)
    def registered_platform_fixtures(self, monkeypatch):
        from lib import capability_scope

        for name in ("mac_only", "win_only", "universal", "legacy", "multi", "imessage", "workiq"):
            monkeypatch.setitem(capability_scope._REVIEWED_CONNECTOR_HANDLERS, name,
                                frozenset({"connectors.google_email"}))

    def _cfg(self, *connectors):
        return {"connectors": {c["name"]: c for c in connectors}}

    def _conn(self, name, run_on="all", enabled=True):
        c = {"name": name, "type": "email", "enabled": enabled,
             "ownership": "personal", "operation": "fetch",
             "fetch": {"handler": "connectors.google_email"}}
        if run_on != "all":
            c["run_on"] = run_on
        return c

    @patch("platform.system", return_value="Darwin")
    def test_darwin_only_runs_on_mac(self, _mock):
        from pipeline import _enabled_connectors
        cfg = self._cfg(self._conn("mac_only", run_on="darwin"))
        assert len(_enabled_connectors(cfg, None)) == 1

    @patch("platform.system", return_value="Windows")
    def test_darwin_only_skipped_on_windows(self, _mock):
        from pipeline import _enabled_connectors
        cfg = self._cfg(self._conn("mac_only", run_on="darwin"))
        assert len(_enabled_connectors(cfg, None)) == 0

    @patch("platform.system", return_value="Windows")
    def test_windows_only_runs_on_windows(self, _mock):
        from pipeline import _enabled_connectors
        cfg = self._cfg(self._conn("win_only", run_on="windows"))
        assert len(_enabled_connectors(cfg, None)) == 1

    @patch("platform.system", return_value="Darwin")
    def test_windows_only_skipped_on_mac(self, _mock):
        from pipeline import _enabled_connectors
        cfg = self._cfg(self._conn("win_only", run_on="windows"))
        assert len(_enabled_connectors(cfg, None)) == 0

    @patch("platform.system", return_value="Darwin")
    def test_all_runs_everywhere(self, _mock):
        from pipeline import _enabled_connectors
        cfg = self._cfg(self._conn("universal", run_on="all"))
        assert len(_enabled_connectors(cfg, None)) == 1

    @patch("platform.system", return_value="Darwin")
    def test_missing_run_on_defaults_to_all(self, _mock):
        from pipeline import _enabled_connectors
        # No run_on field at all — must still be included
        c = {"name": "legacy", "type": "email", "enabled": True,
             "ownership": "personal", "operation": "fetch",
             "fetch": {"handler": "connectors.google_email"}}
        cfg = {"connectors": {"legacy": c}}
        assert len(_enabled_connectors(cfg, None)) == 1

    @patch("platform.system", return_value="Darwin")
    def test_list_run_on_match(self, _mock):
        from pipeline import _enabled_connectors
        cfg = self._cfg(self._conn("multi", run_on=["darwin", "windows"]))
        assert len(_enabled_connectors(cfg, None)) == 1

    @patch("platform.system", return_value="Linux")
    def test_list_run_on_no_match(self, _mock):
        from pipeline import _enabled_connectors
        cfg = self._cfg(self._conn("multi", run_on=["darwin", "windows"]))
        assert len(_enabled_connectors(cfg, None)) == 0

    @patch("platform.system", return_value="Darwin")
    def test_mixed_connectors_filtered(self, _mock):
        from pipeline import _enabled_connectors
        cfg = self._cfg(
            self._conn("gmail", run_on="all"),
            self._conn("imessage", run_on="darwin"),
            self._conn("workiq", run_on="windows"),
        )
        result = _enabled_connectors(cfg, None)
        names = [c["name"] for c in result]
        assert "gmail" in names
        assert "imessage" in names
        assert "workiq" not in names


# ── _load_handler ────────────────────────────────────────────────────────────

class TestLoadHandler:
    def test_valid_dot_notation(self):
        from pipeline import _load_handler

        # google_email is in the allowlist and should be importable
        mod = _load_handler("connectors.google_email")
        assert mod is not None

    def test_filesystem_path_must_be_canonicalized_before_import(self):
        from pipeline import _load_handler

        with pytest.raises(ImportError, match="must be a canonical module identity"):
            _load_handler("scripts/connectors/google_email.py")

    def test_disallowed_module_raises(self):
        from pipeline import _load_handler

        with pytest.raises(ImportError, match="not in the connector allowlist"):
            _load_handler("connectors.nonexistent_42")


def test_current_binding_refuses_missing_policy_and_supports_synthetic_cfg(
    tmp_path, monkeypatch
):
    import pipeline

    cfg = {"connectors": {"gmail": {
        "enabled": True,
        "surface": "personal",
        "operation": "fetch",
        "fetch": {"handler": "connectors.google_email"},
    }}}
    monkeypatch.setattr(pipeline, "_CONNECTORS_YAML", tmp_path / "missing.yaml")
    assert pipeline._current_connector_binding(cfg, "gmail") is None
    registry = tmp_path / "connectors.yaml"
    registry.write_text(yaml.safe_dump(cfg), encoding="utf-8")
    monkeypatch.setattr(pipeline, "_CONNECTORS_YAML", registry)
    assert pipeline._current_connector_binding(cfg, "gmail")["name"] == "gmail"


def test_missing_registry_refuses_without_environment_selection(
    tmp_path, monkeypatch
):
    import pipeline

    monkeypatch.setattr(pipeline, "_CONNECTORS_YAML", tmp_path / "missing.yaml")
    assert pipeline._current_connector_binding({"connectors": {}}, "gmail") is None
    registry = tmp_path / "connectors.yaml"
    cfg = {"connectors": {"gmail": {
        "enabled": True,
        "surface": "personal",
        "operation": "fetch",
        "fetch": {"handler": "connectors.google_email"},
    }}}
    registry.write_text(yaml.safe_dump(cfg), encoding="utf-8")
    monkeypatch.setattr(pipeline, "_CONNECTORS_YAML", registry)
    assert pipeline._current_connector_binding(cfg, "gmail")["name"] == "gmail"


# ── run_pipeline ─────────────────────────────────────────────────────────────

class TestRunPipeline:
    def test_no_connectors_refuses(self, empty_cfg):
        from pipeline import run_pipeline

        assert run_pipeline(empty_cfg, since="2026-01-01T00:00:00Z") == 3

    def test_unknown_requested_connector_returns_nonzero(self, empty_cfg, capsys):
        from pipeline import run_pipeline

        assert run_pipeline(
            empty_cfg,
            since="2026-01-01T00:00:00Z",
            source_filter=["unknown_source"],
        ) != 0
        assert "unknown_source" in capsys.readouterr().err

    @patch("pipeline._load_handler")
    @patch("pipeline.load_auth_context")
    @patch("pipeline.with_retry")
    def test_happy_path_returns_zero(
        self, mock_retry, mock_auth, mock_handler, sample_cfg, tmp_path, monkeypatch,
    ):
        import pipeline
        from pipeline import run_pipeline

        registry = tmp_path / "connectors.yaml"
        registry.write_text(yaml.safe_dump(sample_cfg), encoding="utf-8")
        monkeypatch.setattr(pipeline, "_CONNECTORS_YAML", registry)
        mock_auth.return_value = {"token": "fake"}
        mock_retry.return_value = 5

        result = run_pipeline(sample_cfg, since="2026-01-01T00:00:00Z")
        assert result == 0
        mock_retry.assert_called_once()

    @patch("pipeline._load_handler")
    @patch("pipeline.load_auth_context")
    @patch("pipeline.with_retry")
    def test_checkpoint_follows_real_snapshot_publication(
        self, mock_retry, mock_auth, mock_handler, sample_cfg, tmp_path, monkeypatch,
    ):
        import pipeline
        from checkpoint import read_pipeline_progress

        registry = tmp_path / "connectors.yaml"
        registry.write_text(yaml.safe_dump(sample_cfg), encoding="utf-8")
        monkeypatch.setattr(pipeline, "_CONNECTORS_YAML", registry)
        mock_auth.return_value = {"token": "fake"}
        mock_retry.return_value = 0
        output = tmp_path / "local" / "pipeline_output.jsonl"
        assert pipeline.run_pipeline(sample_cfg, since="2026-01-01T00:00:00Z",
                                     coverage_run_id="synthetic-run", output_path=output) == 0
        progress = read_pipeline_progress(path=tmp_path / "local" / "pipeline-checkpoint.json")
        assert progress["phase"] == "evidence_ready"
        assert progress["evidence_ref"]["path"] == str(output.resolve())
        assert progress["evidence_ref"]["size"] == output.stat().st_size
        descriptor = json.loads(output.with_name(output.name + ".meta.json").read_text(encoding="utf-8"))
        assert progress["evidence_producer"] == {
            "run_id": "synthetic-run", "attempt": 1,
            "plan_revision": descriptor["plan_revision"],
        }

    def test_shared_deadline_rejects_blocked_fake_consumer(self, sample_cfg, tmp_path, monkeypatch):
        import threading
        import pipeline

        registry = tmp_path / "connectors.yaml"
        registry.write_text(yaml.safe_dump(sample_cfg), encoding="utf-8")
        monkeypatch.setattr(pipeline, "_CONNECTORS_YAML", registry)
        monkeypatch.setattr(pipeline, "_load_handler", lambda _path: object())
        monkeypatch.setattr(pipeline, "load_auth_context", lambda _conn: {})
        monkeypatch.setattr(pipeline, "_fetch_one",
                            lambda *_args, **_kwargs: (threading.Event().wait(2), ("fake", [], 2.0, None))[1])
        assert pipeline.run_pipeline(sample_cfg, since="2026-01-01T00:00:00Z",
                                     deadline=time.monotonic() + 1) == 3

    @pytest.mark.parametrize("fail_at", [1, 2, 3, 4, 5, 6, 7])
    def test_each_pipeline_publication_refuses_stale_generation(
        self, sample_cfg, tmp_path, monkeypatch, fail_at,
    ):
        import pipeline

        registry = tmp_path / "connectors.yaml"
        registry.write_text(yaml.safe_dump(sample_cfg), encoding="utf-8")
        monkeypatch.setattr(pipeline, "_CONNECTORS_YAML", registry)

        class Handler:
            def fetch(self, **_kwargs):
                return []

        monkeypatch.setattr(pipeline, "_load_handler", lambda _path: Handler())
        monkeypatch.setattr(pipeline, "load_auth_context", lambda _conn: {})
        original = pipeline._gate_pipeline_effect
        calls = 0

        def refuse(claim, start, deadline, effect):
            nonlocal calls
            calls += 1
            if calls == fail_at:
                return pipeline._EFFECT_REFUSED
            return original(claim, start, deadline, effect)

        monkeypatch.setattr(pipeline, "_gate_pipeline_effect", refuse)
        output = tmp_path / "local" / "pipeline_output.jsonl"
        assert pipeline.run_pipeline(sample_cfg, since="2026-01-01T00:00:00Z",
                                     coverage_run_id="synthetic-run", output_path=output) == 3
        assert calls == fail_at

    def test_ingest_effect_refusal_is_not_ignored(self, sample_cfg, tmp_path, monkeypatch):
        import pipeline

        registry = tmp_path / "connectors.yaml"
        registry.write_text(yaml.safe_dump(sample_cfg), encoding="utf-8")
        monkeypatch.setattr(pipeline, "_CONNECTORS_YAML", registry)
        original = pipeline._gate_pipeline_effect
        calls = 0

        def refuse(claim, start, deadline, effect):
            nonlocal calls
            calls += 1
            if calls == 2:
                return pipeline._EFFECT_REFUSED
            return original(claim, start, deadline, effect)

        monkeypatch.setattr(pipeline, "_gate_pipeline_effect", refuse)
        assert pipeline.run_pipeline(sample_cfg, since="2026-01-01T00:00:00Z",
                                     coverage_run_id="synthetic-run", ingest_briefs=True) == 3
        assert calls == 2

    def test_pending_snapshot_failure_refuses(self, sample_cfg, tmp_path, monkeypatch):
        import pipeline

        registry = tmp_path / "connectors.yaml"
        registry.write_text(yaml.safe_dump(sample_cfg), encoding="utf-8")
        monkeypatch.setattr(pipeline, "_CONNECTORS_YAML", registry)
        monkeypatch.setattr(pipeline, "_mark_pipeline_snapshot_pending",
                            lambda *_args: (_ for _ in ()).throw(OSError("synthetic")))
        output = tmp_path / "local" / "pipeline_output.jsonl"
        assert pipeline.run_pipeline(sample_cfg, since="2026-01-01T00:00:00Z",
                                     coverage_run_id="synthetic-run", output_path=output) == 3

    def test_checkpoint_admission_failure_refuses(self, sample_cfg, tmp_path, monkeypatch):
        import checkpoint
        import pipeline

        registry = tmp_path / "connectors.yaml"
        registry.write_text(yaml.safe_dump(sample_cfg), encoding="utf-8")
        monkeypatch.setattr(pipeline, "_CONNECTORS_YAML", registry)
        monkeypatch.setattr(checkpoint, "reserve_pipeline_budget",
                            lambda **_kwargs: (_ for _ in ()).throw(checkpoint.PipelineCheckpointConflict("synthetic")))
        assert pipeline.run_pipeline(sample_cfg, since="2026-01-01T00:00:00Z",
                                     coverage_run_id="synthetic-run") == 3

    def test_held_snapshot_refuses_stale_generation(self, tmp_path, monkeypatch):
        import pipeline

        cfg = {"connectors": {"google_calendar": {"enabled": True, "surface": "personal",
               "fetch": {"handler": "connectors.google_calendar"}}}}
        registry = tmp_path / "connectors.yaml"
        registry.write_text(yaml.safe_dump(cfg), encoding="utf-8")
        monkeypatch.setattr(pipeline, "_CONNECTORS_YAML", registry)
        original = pipeline._gate_pipeline_effect
        calls = 0

        def refuse(claim, start, deadline, effect):
            nonlocal calls
            calls += 1
            if calls == 3:
                return pipeline._EFFECT_REFUSED
            return original(claim, start, deadline, effect)

        monkeypatch.setattr(pipeline, "_gate_pipeline_effect", refuse)
        output = tmp_path / "local" / "pipeline_output.jsonl"
        assert pipeline.run_pipeline(cfg, since="2026-01-01T00:00:00Z",
                                     coverage_run_id="synthetic-run", output_path=output) == 3
        assert calls == 3

    def test_checkpoint_transition_failure_refuses_after_snapshot(self, sample_cfg, tmp_path, monkeypatch):
        import pipeline

        registry = tmp_path / "connectors.yaml"
        registry.write_text(yaml.safe_dump(sample_cfg), encoding="utf-8")
        monkeypatch.setattr(pipeline, "_CONNECTORS_YAML", registry)

        class Handler:
            def fetch(self, **_kwargs):
                return []

        monkeypatch.setattr(pipeline, "_load_handler", lambda _path: Handler())
        monkeypatch.setattr(pipeline, "load_auth_context", lambda _conn: {})
        monkeypatch.setattr(pipeline, "_write_checkpoint", lambda *_args, **_kwargs: False)
        output = tmp_path / "local" / "pipeline_output.jsonl"
        assert pipeline.run_pipeline(sample_cfg, since="2026-01-01T00:00:00Z",
                                     coverage_run_id="synthetic-run", output_path=output) == 3

    @patch("pipeline._load_handler")
    def test_handler_import_error_counts_as_error(self, mock_handler, sample_cfg):
        from pipeline import run_pipeline

        mock_handler.side_effect = ImportError("no module")
        result = run_pipeline(sample_cfg, since="2026-01-01T00:00:00Z")
        assert result == 3

    @patch("pipeline._load_handler")
    @patch("pipeline.load_auth_context")
    def test_auth_error_counts_as_error(self, mock_auth, mock_handler, sample_cfg):
        from pipeline import run_pipeline

        mock_auth.side_effect = RuntimeError("auth failed")
        result = run_pipeline(sample_cfg, since="2026-01-01T00:00:00Z")
        assert result == 3

    @patch("pipeline._load_handler")
    @patch("pipeline.load_auth_context")
    def test_dry_run_skips_fetch(self, mock_auth, mock_handler, sample_cfg):
        from pipeline import run_pipeline

        mock_auth.return_value = {"token": "fake"}
        result = run_pipeline(sample_cfg, since="2026-01-01T00:00:00Z", dry_run=True)
        assert result == 0

    @pytest.mark.parametrize("failure", ["guardrail", "runtime"])
    def test_worker_failures_are_recorded_as_pipeline_errors(
        self, sample_cfg, monkeypatch, failure
    ):
        from middleware.guardrails import GuardrailViolation
        import pipeline

        def fail_fetch(*_args, **_kwargs):
            if failure == "guardrail":
                raise GuardrailViolation("synthetic", "blocked")
            raise RuntimeError("synthetic worker failure")

        monkeypatch.setattr(pipeline, "_load_handler", lambda _path: object())
        monkeypatch.setattr(pipeline, "load_auth_context", lambda _conn: {})
        monkeypatch.setattr(pipeline, "_fetch_one", fail_fetch)

        assert pipeline.run_pipeline(
            sample_cfg,
            since="2026-01-01T00:00:00Z",
        ) == 3

    def test_run_pipeline_supports_missing_optional_guardrails(
        self, empty_cfg, monkeypatch
    ):
        import builtins
        import pipeline

        original_import = builtins.__import__

        def blocked_import(name, *args, **kwargs):
            if name in {"middleware.guardrail_registry", "middleware.guardrails"}:
                raise ImportError("synthetic optional guardrail unavailable")
            return original_import(name, *args, **kwargs)

        monkeypatch.setattr(builtins, "__import__", blocked_import)

        assert pipeline.run_pipeline(
            empty_cfg,
            since="2026-01-01T00:00:00Z",
        ) == 3


def test_fetch_guardrail_denial_is_added_to_coverage(monkeypatch):
    import pipeline
    from middleware.guardrails import TripwireResult

    class Collector:
        def __init__(self):
            self.runs = []

        def add(self, run):
            self.runs.append(run)

    registry = MagicMock()
    registry.run_tool_guardrails.return_value = types.SimpleNamespace(
        result=TripwireResult.HALT,
        message="synthetic hold",
    )
    collector = Collector()
    handler = MagicMock()

    name, lines, _elapsed, error = pipeline._fetch_one(
        "synthetic",
        handler,
        {},
        {"handler": "connectors.synthetic"},
        {},
        since="2026-01-01T00:00:00Z",
        registry=registry,
        coverage=collector,
    )

    assert (name, lines) == ("synthetic", [])
    assert error.startswith("guardrail:halt")
    assert collector.runs[0].error == error
    handler.fetch.assert_not_called()


def test_digest_audit_append_is_best_effort(tmp_path, monkeypatch):
    import pipeline

    audit = tmp_path / "audit.md"
    monkeypatch.setattr(
        "lib.local_paths.audit_log_path",
        lambda _root: audit,
    )

    pipeline._digest_append_audit("synthetic event")

    assert audit.read_text(encoding="utf-8") == "synthetic event\n"


# ── run_health_checks ────────────────────────────────────────────────────────

class TestRunHealthChecks:
    @pytest.fixture(autouse=True)
    def bounded_health_worker(self, monkeypatch, sample_cfg, tmp_path):
        import pipeline
        from lib import capability_scope

        monkeypatch.setitem(capability_scope._REVIEWED_CONNECTOR_HANDLERS, "synthetic",
                            frozenset({"connectors.synthetic", "connectors.rss_feed"}))
        for name in ("one", "two", "three"):
            monkeypatch.setitem(capability_scope._REVIEWED_CONNECTOR_HANDLERS, name,
                                frozenset({f"connectors.{name}"}))
        monkeypatch.setitem(capability_scope._REVIEWED_CONNECTOR_HANDLERS, "calendar",
                            frozenset({"connectors.google_email", "connectors.workiq_bridge"}))
        test_email = sample_cfg["connectors"]["test_email"]
        test_email["surface"] = "personal"
        test_email["fetch"]["handler"] = "connectors.synthetic"
        test_email["health_check"]["handler"] = "connectors.synthetic"
        _write_registry(
            monkeypatch,
            tmp_path,
            [
                {"name": "test_email", **test_email},
                _synthetic_health_connector(),
            ],
        )

        def run(*args, deadline=None, **kwargs):
            completed_at = time.monotonic()
            if deadline is not None:
                completed_at = min(completed_at, deadline)
            return types.SimpleNamespace(
                returncode=0,
                stdout=(
                    b'ARTHA_HEALTH_WORKER_RESULT:'
                    b'{"ok":true,"phase":"probe","error_class":null,'
                    + f'"completed_at":{completed_at}'.encode()
                    + b'}\n'
                ),
                stderr=b"",
                stdout_truncated=False,
                stderr_truncated=False,
            )

        monkeypatch.setattr(pipeline, "run_bounded", run, raising=False)

    def test_expired_in_process_deadline_does_not_start_work(self, monkeypatch):
        import pipeline

        runner = MagicMock(side_effect=AssertionError("expired request reached launch"))
        run_stage = getattr(pipeline, "_run_health_stage_bounded", None)
        assert run_stage is not None
        monkeypatch.setattr(pipeline, "run_bounded", runner, raising=False)

        completed, error = run_stage(
            {"name": "synthetic", "fetch": {}},
            "connectors.synthetic",
            time.monotonic() - 1,
        )

        assert completed is False
        assert "deadline" in error
        runner.assert_not_called()

    def test_health_stage_uses_supervised_process_boundary(
        self, sample_cfg, monkeypatch,
    ):
        import pipeline

        runner = MagicMock(return_value=types.SimpleNamespace(
            returncode=0,
            stdout=(
                b'ARTHA_HEALTH_WORKER_RESULT:'
                b'{"ok":true,"phase":"probe","error_class":null,'
                + f'"completed_at":{time.monotonic()}'.encode()
                + b'}\n'
            ),
            stderr=b"",
            stdout_truncated=False,
            stderr_truncated=False,
        ))
        load = MagicMock()
        authenticate = MagicMock()
        monkeypatch.setattr(pipeline, "run_bounded", runner, raising=False)
        monkeypatch.setattr(pipeline, "_load_handler", load)
        monkeypatch.setattr(pipeline, "load_auth_context", authenticate)
        monkeypatch.delenv("ARTHA_BOUNDED_PROCESS", raising=False)

        assert pipeline.run_health_checks(sample_cfg) == 0

        runner.assert_called_once()
        assert runner.call_args.kwargs["deadline"] > time.monotonic()
        assert runner.call_args.kwargs["isolate_process_group"] is True
        load.assert_not_called()
        authenticate.assert_not_called()

    def test_posix_nested_health_worker_is_held_without_spawn(
        self, monkeypatch,
    ):
        import pipeline

        runner = MagicMock(side_effect=AssertionError("nested worker spawned"))
        monkeypatch.setattr(pipeline, "run_bounded", runner)
        monkeypatch.setattr(pipeline.os, "name", "posix")
        monkeypatch.setenv("ARTHA_BOUNDED_PROCESS", "1")

        ok, error = pipeline._run_health_stage_bounded(
            _synthetic_health_connector(),
            "connectors.synthetic",
            time.monotonic() + 1,
        )

        assert ok is False
        assert error == "nested POSIX health worker unavailable"
        runner.assert_not_called()

    def test_health_stage_timeout_is_not_retried_in_parent(
        self, sample_cfg, monkeypatch,
    ):
        import pipeline

        runner = MagicMock(side_effect=subprocess.TimeoutExpired("worker", 1))
        load = MagicMock()
        authenticate = MagicMock()
        monkeypatch.setattr(pipeline, "run_bounded", runner, raising=False)
        monkeypatch.setattr(pipeline, "_load_handler", load)
        monkeypatch.setattr(pipeline, "load_auth_context", authenticate)

        assert pipeline.run_health_checks(sample_cfg) == 1

        runner.assert_called_once()
        load.assert_not_called()
        authenticate.assert_not_called()

    def test_health_worker_string_false_fails_closed(self, monkeypatch):
        import pipeline

        runner = MagicMock(return_value=types.SimpleNamespace(
            returncode=0,
            stdout=(
                b'ARTHA_HEALTH_WORKER_RESULT:'
                b'{"ok":"false","phase":"probe","error_class":null,'
                + f'"completed_at":{time.monotonic()}'.encode()
                + b'}' + bytes([10])
            ),
            stderr=b"",
            stdout_truncated=False,
            stderr_truncated=False,
        ))
        monkeypatch.setattr(pipeline, "run_bounded", runner)

        ok, error = pipeline._run_health_stage_bounded(
            _synthetic_health_connector(),
            "connectors.synthetic",
            time.monotonic() + 1,
            allow_refresh=False,
        )

        assert ok is False
        assert error == "health worker returned an invalid result"

    def test_unserializable_handler_request_fails_closed(self, monkeypatch):
        import pipeline

        run_stage = getattr(pipeline, "_run_health_stage_bounded", None)
        assert run_stage is not None
        runner = MagicMock(side_effect=AssertionError("unsupervised launch"))
        monkeypatch.setattr(pipeline, "run_bounded", runner)

        ok, error = run_stage(
            _synthetic_health_connector(opaque=object()),
            "connectors.synthetic",
            time.monotonic() + 1,
        )

        assert ok is False
        assert "connectors.synthetic" in error
        runner.assert_not_called()

    def test_health_worker_process_fails_closed_for_unallowed_handler(
        self, monkeypatch, tmp_path,
    ):
        import pipeline
        from lib.bounded_process import run_bounded

        run_stage = getattr(pipeline, "_run_health_stage_bounded", None)
        assert run_stage is not None
        monkeypatch.setattr(pipeline, "run_bounded", run_bounded)

        connector = {
            "name": "apple_health",
            "surface": "personal",
            "fetch": {"handler": "connectors.apple_health"},
            "health_check": {
                "handler": "connectors.apple_health",
                "non_refreshing_auth": True,
            },
        }
        _isolated_registry(monkeypatch, tmp_path, connector)
        ok, error = run_stage(
            connector,
            "connectors.apple_health",
            time.monotonic() + 10,
            allow_refresh=False,
        )

        assert ok is False
        assert error == "load failed (ImportError)"

    def test_health_worker_success_passes_bounded_options(self, monkeypatch, tmp_path):
        import pipeline

        observed = {}

        def health_check(auth, *, permitted, timeout):
            observed.update(auth=auth, permitted=permitted, timeout=timeout)
            return True

        handler = types.SimpleNamespace(health_check=health_check)
        monkeypatch.setattr(pipeline, "_load_handler", lambda _path: handler)
        monkeypatch.setattr(pipeline, "load_auth_context", lambda _conn: {"token": "synthetic"})

        conn = {"name": "synthetic", "ownership": "personal", "operation": "fetch",
                "health_check": {"handler": "connectors.synthetic"},
                "fetch": {"handler": "connectors.synthetic", "max_results": 2,
                          "permitted": "yes", "discarded": "no"}}
        _write_registry(monkeypatch, tmp_path, conn)
        outcome = pipeline._run_health_worker(
            conn,
            "connectors.synthetic",
            time.monotonic() + 1,
        )

        assert outcome["ok"] is True
        assert outcome["error_class"] is None
        assert observed["auth"] == {"token": "synthetic"}
        assert observed["permitted"] == "yes"
        assert observed["timeout"] > 0

    @pytest.mark.parametrize("health", [False, {"handler": "connectors.workiq_bridge"}])
    def test_s5_health_worker_rejects_revoked_or_mismatched_binding(self, monkeypatch, health):
        import pipeline

        loader = MagicMock(side_effect=AssertionError("handler import reached"))
        auth = MagicMock(side_effect=AssertionError("authentication reached"))
        monkeypatch.setattr(pipeline, "_load_handler", loader)
        monkeypatch.setattr(pipeline, "load_auth_context", auth)
        outcome = pipeline._run_health_worker(
            {"name": "gmail", "health_check": health,
             "fetch": {"handler": "connectors.google_email"}},
            "connectors.workiq_bridge" if health else "connectors.google_email",
            time.monotonic() + 1,
        )
        assert outcome["ok"] is False
        assert outcome["error_class"] == "PermissionError"
        loader.assert_not_called()
        auth.assert_not_called()

    def test_s5_health_worker_requires_name_and_enforces_host_policy(self, monkeypatch, tmp_path):
        import pipeline

        outcome = pipeline._run_health_worker(
            {}, "connectors.synthetic", time.monotonic() + 1,
        )
        assert outcome["error_class"] == "PermissionError"
        cfg = {"name": "synthetic", "ownership": "personal", "operation": "fetch", "run_on": "not-this-platform",
               "fetch": {"handler": "connectors.synthetic"},
               "health_check": {"handler": "connectors.synthetic"}}
        _write_registry(monkeypatch, tmp_path, cfg)
        monkeypatch.setattr(pipeline, "_load_handler", lambda _identity: MagicMock())
        auth = MagicMock(side_effect=AssertionError("authentication reached"))
        monkeypatch.setattr(pipeline, "load_auth_context", auth)
        outcome = pipeline._run_health_worker(
            cfg, "connectors.synthetic", time.monotonic() + 1,
        )
        assert outcome["error_class"] == "PermissionError"
        auth.assert_not_called()

    def test_s5_registry_revoked_during_import_refuses_exit_three(
        self, monkeypatch, tmp_path,
    ):
        import pipeline

        cfg = {"connectors": {"rss_feed": {
            "enabled": True, "ownership": "personal", "operation": "fetch",
            "fetch": {"handler": "connectors.rss_feed"},
            "health_check": {"handler": "connectors.rss_feed", "non_refreshing_auth": True},
        }}}
        auth = MagicMock(side_effect=AssertionError("credential access reached"))
        loader = MagicMock()
        _bounded_health_effects(
            monkeypatch, tmp_path, {"name": "rss_feed", **cfg["connectors"]["rss_feed"]},
            loader=loader, auth=auth, after_import={"connectors": {}},
        )
        assert pipeline.run_health_checks(cfg, ["rss_feed"]) == 3
        loader.assert_called_once_with("connectors.rss_feed")
        auth.assert_not_called()

    @pytest.mark.parametrize(
        ("field", "value", "imported"),
        [
            ("name", "other", False),
            ("fetch.handler", "connectors.other", False),
            ("health_check.handler", "connectors.other", False),
            ("auth.method", "none", False),
            ("auth.token_file", "different-token.json", False),
            ("fetch.account", "other@example.invalid", False),
            ("fetch.scopes", ["other"], False),
            ("enabled", False, False),
            ("health_check.non_refreshing_auth", False, False),
            ("auth.token_file", "different-token.json", True),
        ],
    )
    def test_s5_health_worker_rechecks_authority_before_import_and_auth(
        self, monkeypatch, tmp_path, field, value, imported,
    ):
        import pipeline

        conn = _synthetic_health_connector(account="owner@example.invalid", scopes=["read"])
        conn["name"] = "rss_feed"
        conn["fetch"]["handler"] = conn["health_check"]["handler"] = "connectors.rss_feed"
        conn["auth"] = {"method": "oauth2", "token_file": "selected-token.json"}
        changed = json.loads(json.dumps(conn))
        target = changed
        parts = field.split(".")
        for part in parts[:-1]:
            target = target[part]
        target[parts[-1]] = value
        cfg = {"connectors": {"rss_feed": {
            key: val for key, val in conn.items() if key != "name"
        }}}
        replacement = {"connectors": {
            changed["name"]: {key: val for key, val in changed.items() if key != "name"},
        }}
        loader = MagicMock()
        auth = MagicMock(side_effect=AssertionError("credential access reached"))
        _bounded_health_effects(
            monkeypatch, tmp_path, conn, loader=loader, auth=auth,
            before_import=None if imported else replacement,
            after_import=replacement if imported else None,
        )
        assert pipeline.run_health_checks(cfg, ["rss_feed"]) == 3
        assert loader.call_count == int(imported)
        auth.assert_not_called()

    def test_s5_identical_health_binding_proceeds(self, monkeypatch, tmp_path):
        import pipeline

        conn = _synthetic_health_connector(account="owner@example.invalid", scopes=["read"])
        conn["auth"] = {"method": "oauth2", "token_file": "selected-token.json"}
        _write_registry(monkeypatch, tmp_path, conn)
        loader = MagicMock(return_value=types.SimpleNamespace(health_check=lambda _auth: True))
        auth = MagicMock(return_value={})
        monkeypatch.setattr(pipeline, "_load_handler", loader)
        monkeypatch.setattr(pipeline, "load_auth_context", auth)

        outcome = pipeline._run_health_worker(
            conn, "connectors.synthetic", time.monotonic() + 5, allow_refresh=False,
        )

        assert outcome["ok"] is True
        loader.assert_called_once_with("connectors.synthetic")
        auth.assert_called_once_with(conn, allow_refresh=False)

    def test_s5_health_worker_refuses_initial_policy_before_import(self, monkeypatch, tmp_path):
        import pipeline

        conn = _synthetic_health_connector()
        conn["run_on"] = "unavailable"
        _write_registry(monkeypatch, tmp_path, conn)
        loader = MagicMock(side_effect=AssertionError("handler import reached"))
        auth = MagicMock(side_effect=AssertionError("credential access reached"))
        monkeypatch.setattr(pipeline, "_load_handler", loader)
        monkeypatch.setattr(pipeline, "load_auth_context", auth)

        outcome = pipeline._run_health_worker(
            conn, "connectors.synthetic", time.monotonic() + 5, allow_refresh=False,
        )

        assert outcome["phase"] == "load"
        assert outcome["error_class"] == "PermissionError"
        loader.assert_not_called()
        auth.assert_not_called()

    @pytest.mark.parametrize("gate", ["initial", "auth"])
    def test_s5_unknown_ownership_unsupported_scope_refuses_before_effects(
        self, monkeypatch, tmp_path, gate,
    ):
        import pipeline
        from lib.capability_scope import connector_eligibility, connector_surface

        conn = {
            "name": "synthetic",
            "fetch": {"handler": "connectors.synthetic"},
            "health_check": {"handler": "connectors.synthetic", "non_refreshing_auth": True},
        }
        if gate == "auth":
            conn.update(ownership="personal", operation="fetch")
        registry = _write_registry(monkeypatch, tmp_path, conn)
        loader = MagicMock(side_effect=AssertionError("handler import reached"))
        auth = MagicMock(side_effect=AssertionError("credential access reached"))
        monkeypatch.setattr(pipeline, "_load_handler", loader)
        monkeypatch.setattr(pipeline, "load_auth_context", auth)

        def decision():
            current = yaml.safe_load(registry.read_text(encoding="utf-8"))["connectors"]["synthetic"]
            current = {"name": "synthetic", **current}
            return connector_eligibility(
                current, name="synthetic", host=pipeline.platform.system(),
                handler="connectors.synthetic",
                surface=connector_surface(current, name="synthetic"), operation="health",
            )[1]

        if gate == "auth":
            assert decision().status == "available"

            def revoke(_handler):
                revoked = {key: value for key, value in conn.items()
                           if key not in ("name", "ownership")}
                registry.write_text(yaml.safe_dump({"connectors": {"synthetic": revoked}}),
                                    encoding="utf-8")
                revoked_decision = decision()
                assert revoked_decision.status == "held"
                assert revoked_decision.reason == "unsupported_scope"
                assert pipeline._health_worker_binding(conn, "synthetic") is None
                return types.SimpleNamespace(health_check=lambda _auth: True)

            loader.side_effect = revoke
        else:
            initial_decision = decision()
            assert initial_decision.status == "held"
            assert initial_decision.reason == "unsupported_scope"

        outcome = pipeline._run_health_worker(
            conn, "connectors.synthetic", time.monotonic() + 5, allow_refresh=False,
        )

        assert outcome["ok"] is False
        assert outcome["error_class"] == "PermissionError"
        # The exact binding comparison precedes the worker's auth eligibility gate.
        assert outcome["phase"] == ("load" if gate == "initial" else "binding_changed")
        assert loader.call_count == (0 if gate == "initial" else 1)
        auth.assert_not_called()

    def test_s5_health_registry_disappears_between_binding_checks(self, monkeypatch, tmp_path):
        import pipeline

        conn = _synthetic_health_connector()
        registry = _write_registry(monkeypatch, tmp_path, conn)
        auth = MagicMock(side_effect=AssertionError("credential access reached"))
        monkeypatch.setattr(pipeline, "load_auth_context", auth)

        def remove(_handler):
            registry.unlink()
            return types.SimpleNamespace(health_check=lambda _auth: True)

        loader = MagicMock(side_effect=remove)
        monkeypatch.setattr(pipeline, "_load_handler", loader)

        outcome = pipeline._run_health_worker(
            conn, "connectors.synthetic", time.monotonic() + 5, allow_refresh=False,
        )

        assert outcome["phase"] == "binding_changed"
        assert outcome["error_class"] == "PermissionError"
        loader.assert_called_once_with("connectors.synthetic")
        auth.assert_not_called()

    def test_s5_health_registry_is_read_once_without_existence_fallback(self, monkeypatch, tmp_path):
        import builtins
        import pipeline

        conn = _synthetic_health_connector()
        registry = _write_registry(monkeypatch, tmp_path, conn)
        real_open = builtins.open
        real_exists = Path.exists
        existence = []
        reads = []

        def exists(path):
            if path == registry:
                existence.append(path)
                if len(existence) == 2:
                    registry.unlink()
                    return False
            return real_exists(path)

        def open_registry(path, *args, **kwargs):
            if Path(path) == registry:
                reads.append(path)
                if real_exists(registry):
                    registry.unlink()
            return real_open(path, *args, **kwargs)

        monkeypatch.setattr(Path, "exists", exists)
        monkeypatch.setattr(builtins, "open", open_registry)
        assert pipeline._health_worker_binding(conn, "synthetic") is None
        assert existence == []
        assert reads == [registry]

    @pytest.mark.parametrize("failure", ["missing", "unreadable"])
    def test_s5_health_registry_unavailable_before_import_refuses(
        self, monkeypatch, tmp_path, failure,
    ):
        import pipeline

        conn = _synthetic_health_connector()
        registry = _write_registry(monkeypatch, tmp_path, conn)
        if failure == "missing":
            registry.unlink()
        else:
            registry.write_text("connectors: [", encoding="utf-8")
        loader = MagicMock(side_effect=AssertionError("handler import reached"))
        auth = MagicMock(side_effect=AssertionError("credential access reached"))
        monkeypatch.setattr(pipeline, "_load_handler", loader)
        monkeypatch.setattr(pipeline, "load_auth_context", auth)

        outcome = pipeline._run_health_worker(
            conn, "connectors.synthetic", time.monotonic() + 5, allow_refresh=False,
        )

        assert outcome["phase"] == "binding_changed"
        assert outcome["error_class"] == "PermissionError"
        loader.assert_not_called()
        auth.assert_not_called()

    @pytest.mark.parametrize("failure", ["missing", "unreadable"])
    def test_s5_registry_unavailable_before_worker_reread_refuses_exit_three(
        self, monkeypatch, tmp_path, failure,
    ):
        import pipeline

        cfg = {"connectors": {"rss_feed": {
            "enabled": True, "ownership": "personal", "operation": "fetch",
            "fetch": {"handler": "connectors.rss_feed"},
            "health_check": {"handler": "connectors.rss_feed", "non_refreshing_auth": True},
        }}}
        auth = MagicMock(side_effect=AssertionError("credential access reached"))
        _bounded_health_effects(
            monkeypatch, tmp_path, {"name": "rss_feed", **cfg["connectors"]["rss_feed"]},
            auth=auth, before_import=failure,
        )
        assert pipeline.run_health_checks(cfg, ["rss_feed"]) == 3
        auth.assert_not_called()

    @pytest.mark.parametrize("phase", ["load", "auth", "probe"])
    def test_health_worker_failure_is_typed(self, monkeypatch, phase, tmp_path):
        import pipeline

        def health_check(_auth):
            raise RuntimeError("probe failed")

        handler = types.SimpleNamespace(health_check=health_check)
        monkeypatch.setattr(
            pipeline,
            "_load_handler",
            (lambda _path: (_ for _ in ()).throw(RuntimeError("load failed")))
            if phase == "load" else lambda _path: handler,
        )
        monkeypatch.setattr(
            pipeline,
            "load_auth_context",
            (lambda _conn: (_ for _ in ()).throw(RuntimeError("auth failed")))
            if phase == "auth" else lambda _conn: {},
        )

        conn = {"name": "synthetic", "ownership": "personal", "operation": "fetch",
                "health_check": {"handler": "connectors.synthetic"}, "fetch": {}}
        _write_registry(monkeypatch, tmp_path, conn)
        outcome = pipeline._run_health_worker(
            conn,
            "connectors.synthetic", time.monotonic() + 1,
        )

        assert outcome["ok"] is False
        assert outcome["phase"] == phase
        assert outcome["error_class"] == "RuntimeError"

    def test_health_worker_main_serializes_failure(
        self, monkeypatch, capsys, tmp_path,
    ):
        import pipeline

        conn = {
            "name": "gmail",
            "enabled": True,
            "surface": "personal",
            "provider": "google",
            "auth": {
                "method": "oauth2",
                "token_file": "gmail-oauth-token.json",
            },
            "fetch": {
                "handler": "connectors.google_email",
                "account": "owner@example.invalid",
            },
            "health_check": {
                "handler": "connectors.google_email",
                "non_refreshing_auth": True,
            },
        }
        request = json.dumps({
            "connector": conn, "handler": "connectors.google_email",
            "deadline": time.monotonic() + 1,
            "allow_refresh": False,
            "selected_surface": "personal",
        }).encode("utf-8")
        _write_registry(monkeypatch, tmp_path, conn)
        monkeypatch.setattr(
            pipeline.sys, "stdin", types.SimpleNamespace(buffer=io.BytesIO(request)),
        )
        monkeypatch.setattr(
            pipeline, "_run_health_worker",
            lambda *_args, **_kwargs: {"ok": True, "phase": "probe",
                                       "error_class": None,
                                       "completed_at": time.monotonic()},
        )

        assert pipeline._health_worker_main() == 0
        output = capsys.readouterr().out.strip()
        assert output.startswith(pipeline._HEALTH_WORKER_PREFIX)
        assert json.loads(output.removeprefix(pipeline._HEALTH_WORKER_PREFIX))["ok"] is True

    @pytest.mark.parametrize("allow_refresh", [True, "false", 1, None])
    def test_health_worker_request_refuses_refresh_widening(
        self, monkeypatch, capsys, allow_refresh,
    ):
        import pipeline

        conn = {
            "name": "gmail",
            "enabled": True,
            "surface": "personal",
            "provider": "google",
            "auth": {
                "method": "oauth2",
                "token_file": "gmail-oauth-token.json",
            },
            "fetch": {
                "handler": "connectors.google_email",
                "account": "owner@example.invalid",
            },
            "health_check": {
                "handler": "connectors.google_email",
                "non_refreshing_auth": True,
            },
        }
        request = json.dumps({
            "connector": conn,
            "handler": "connectors.google_email",
            "deadline": time.monotonic() + 1,
            "allow_refresh": allow_refresh,
        }).encode()
        monkeypatch.setattr(
            pipeline.sys,
            "stdin",
            types.SimpleNamespace(buffer=io.BytesIO(request)),
        )
        worker = MagicMock(side_effect=AssertionError("worker reached"))
        monkeypatch.setattr(pipeline, "_run_health_worker", worker)

        assert pipeline._health_worker_main() == 0
        outcome = json.loads(
            capsys.readouterr().out.removeprefix(
                pipeline._HEALTH_WORKER_PREFIX
            )
        )
        assert outcome["ok"] is False
        assert outcome["phase"] == "request"
        worker.assert_not_called()

    @pytest.mark.parametrize("opt_in", [None, False, "false", 1])
    def test_health_worker_request_requires_literal_non_refreshing_opt_in(
        self, monkeypatch, tmp_path, opt_in,
    ):
        import pipeline

        conn = {
            "name": "gmail",
            "enabled": True,
            "surface": "personal",
            "provider": "google",
            "auth": {
                "method": "oauth2",
                "token_file": "gmail-oauth-token.json",
            },
            "fetch": {
                "handler": "connectors.google_email",
                "account": "owner@example.invalid",
            },
            "health_check": {
                "handler": "connectors.google_email",
            },
        }
        if opt_in is not None:
            conn["health_check"]["non_refreshing_auth"] = opt_in
        if opt_in is True:
            conn["health_check"]["non_refreshing_auth"] = True
        _write_registry(monkeypatch, tmp_path, conn)

        with pytest.raises(PermissionError, match="non-refreshing"):
            pipeline._admit_health_worker_request(
                conn,
                "connectors.google_email",
                False,
                selected_surface="personal",
            )

    def test_health_worker_request_refuses_registry_drift(
        self, monkeypatch, tmp_path,
    ):
        import pipeline

        conn = {
            "name": "gmail",
            "enabled": True,
            "surface": "personal",
            "provider": "google",
            "auth": {
                "method": "oauth2",
                "token_file": "gmail-oauth-token.json",
            },
            "fetch": {
                "handler": "connectors.google_email",
                "account": "owner@example.invalid",
            },
            "health_check": {
                "handler": "connectors.google_email",
                "non_refreshing_auth": True,
            },
        }
        drifted = {**conn, "enabled": False}
        _write_registry(monkeypatch, tmp_path, drifted)

        with pytest.raises(PermissionError, match="binding changed"):
            pipeline._admit_health_worker_request(
                conn,
                "connectors.google_email",
                False,
                selected_surface="personal",
            )

    def test_health_stage_does_not_read_registry_before_launch(
        self, monkeypatch, tmp_path,
    ):
        import pipeline

        conn = {
            "name": "gmail",
            "enabled": True,
            "surface": "personal",
            "provider": "google",
            "auth": {
                "method": "oauth2",
                "token_file": "gmail-oauth-token.json",
            },
            "fetch": {
                "handler": "connectors.google_email",
                "account": "owner@example.invalid",
            },
            "health_check": {
                "handler": "connectors.google_email",
                "non_refreshing_auth": True,
            },
        }
        _isolated_registry(monkeypatch, tmp_path, conn)
        registry_read = MagicMock(
            side_effect=AssertionError("parent read registry")
        )
        monkeypatch.setattr(pipeline, "load_connectors_config", registry_read)
        runner = MagicMock(return_value=types.SimpleNamespace(
            returncode=0,
            stdout=(
                pipeline._HEALTH_WORKER_PREFIX.encode()
                + (
                    '{"ok":false,"phase":"request",'
                    '"error_class":"PermissionError",'
                    f'"completed_at":{time.monotonic()}'
                    + "}\n"
                ).encode()
            ),
            stderr=b"",
            stdout_truncated=False,
            stderr_truncated=False,
        ))
        monkeypatch.setattr(pipeline, "run_bounded", runner)

        ok, _error = pipeline._run_health_stage_bounded(
            conn,
            "connectors.google_email",
            time.monotonic() + 1,
            allow_refresh=False,
            selected_surface="personal",
        )

        assert ok is False
        runner.assert_called_once()
        registry_read.assert_not_called()

    @pytest.mark.parametrize("drift", ["missing", "connector", "surface"])
    def test_real_health_worker_refuses_post_admission_registry_drift(
        self, monkeypatch, tmp_path, drift,
    ):
        import pipeline

        conn = {
            "name": "gmail",
            "enabled": True,
            "surface": "personal",
            "provider": "google",
            "auth": {
                "method": "oauth2",
                "token_file": "gmail-oauth-token.json",
            },
            "fetch": {
                "handler": "connectors.google_email",
                "account": "owner@example.invalid",
            },
            "health_check": {
                "handler": "connectors.google_email",
                "non_refreshing_auth": True,
            },
        }
        _, scripts, registry = _isolated_registry(
            monkeypatch, tmp_path, conn
        )
        marker = tmp_path / "child-launched"
        auth_marker = tmp_path / "credential-lookup"
        import_marker = tmp_path / "handler-import"
        child_results = []
        (scripts / "lib" / "auth.py").write_text(
            "def load_auth_context(_connector, *, allow_refresh=True):\n"
            f" open({str(auth_marker)!r}, 'w').write('auth')\n"
            " return {'provider':'google','token_service':'gmail-oauth-token'}\n"
            "def resolve_google_token_service(_token_file, *, expected_service=None):\n"
            " return 'gmail-oauth-token'\n",
            encoding="utf-8",
        )
        (scripts / "connectors" / "google_email.py").write_text(
            f"open({str(import_marker)!r}, 'w').write('import')\n"
            "def health_check(_auth, **_kwargs):\n"
            " return True\n",
            encoding="utf-8",
        )

        # Warm the interpreter and the isolated pipeline import set; the measured call is unchanged.
        subprocess.run(
            [sys.executable, "-B", "-c", "import pipeline"],
            env={**os.environ, "PYTHONPATH": str(scripts) + os.pathsep + os.environ.get("PYTHONPATH", "")},
            cwd=scripts, check=True, capture_output=True, timeout=60,
        )

        def isolated_run(*args, **kwargs):
            assert args[0][2] == str(scripts / "pipeline.py")
            env = dict(kwargs["env"])
            env["PYTHONPATH"] = (
                str(scripts) + os.pathsep + env.get("PYTHONPATH", "")
            )
            if drift == "missing":
                registry.unlink()
            elif drift == "connector":
                registry.write_text("connectors: {}", encoding="utf-8")
            else:
                changed = {
                    key: value for key, value in conn.items() if key != "name"
                }
                changed["surface"] = "work"
                registry.write_text(
                    yaml.safe_dump({"connectors": {"gmail": changed}}),
                    encoding="utf-8",
                )
            marker.write_text("yes", encoding="utf-8")
            result = original_run(*args, **{**kwargs, "env": env})
            child_results.append(result)
            return result

        from lib.bounded_process import run_bounded as original_run
        monkeypatch.setattr(pipeline, "run_bounded", isolated_run)

        ok, error = pipeline._run_health_stage_bounded(
            conn,
            "connectors.google_email",
            time.monotonic() + 5,
            allow_refresh=False,
            selected_surface="personal",
        )

        assert ok is False, child_results[0].stdout.decode()
        assert error == "request failed (PermissionError)"
        assert marker.read_text(encoding="utf-8") == "yes"
        assert len(child_results) == 1
        assert child_results[0].returncode == 0
        assert not auth_marker.exists()
        assert not import_marker.exists()
        parsed = json.loads(
            next(
                line.removeprefix(pipeline._HEALTH_WORKER_PREFIX)
                for line in child_results[0].stdout.decode().splitlines()
                if line.startswith(pipeline._HEALTH_WORKER_PREFIX)
            )
        )
        assert parsed["phase"] == "request"
        assert parsed["error_class"] == "PermissionError"

    def test_standalone_well_formed_google_worker_requires_admission(
        self, monkeypatch, capsys,
    ):
        import pipeline

        conn = {
            "name": "gmail",
            "enabled": True,
            "surface": "personal",
            "provider": "google",
            "auth": {
                "method": "oauth2",
                "token_file": "gmail-oauth-token.json",
            },
            "fetch": {
                "handler": "connectors.google_email",
                "account": "owner@example.invalid",
            },
            "health_check": {
                "handler": "connectors.google_email",
                "non_refreshing_auth": True,
            },
        }
        request = json.dumps({
            "connector": conn,
            "handler": "connectors.google_email",
            "deadline": time.monotonic() + 1,
            "allow_refresh": False,
            "selected_surface": "personal",
        }).encode()
        monkeypatch.setattr(
            pipeline.sys,
            "stdin",
            types.SimpleNamespace(buffer=io.BytesIO(request)),
        )
        worker = MagicMock(side_effect=AssertionError("worker reached"))
        monkeypatch.setattr(pipeline, "_run_health_worker", worker)

        assert pipeline._health_worker_main() == 0
        outcome = json.loads(
            capsys.readouterr().out.removeprefix(
                pipeline._HEALTH_WORKER_PREFIX
            )
        )
        assert outcome["ok"] is False
        assert outcome["phase"] == "request"
        assert outcome["error_class"] == "PermissionError"
        worker.assert_not_called()

    def test_health_stage_launches_cold_worker(self, monkeypatch, tmp_path):
        import pipeline

        conn = {
            "name": "gmail",
            "enabled": True,
            "surface": "personal",
            "provider": "google",
            "auth": {
                "method": "oauth2",
                "token_file": "gmail-oauth-token.json",
            },
            "fetch": {
                "handler": "connectors.google_email",
                "account": "owner@example.invalid",
            },
            "health_check": {
                "handler": "connectors.google_email",
                "non_refreshing_auth": True,
            },
        }
        _write_registry(monkeypatch, tmp_path, conn)
        runner = MagicMock(return_value=types.SimpleNamespace(
            returncode=1,
            stdout=b"",
            stderr=b"",
            stdout_truncated=False,
            stderr_truncated=False,
        ))
        monkeypatch.setattr(pipeline, "run_bounded", runner)

        pipeline._run_health_stage_bounded(
            conn,
            "connectors.google_email",
            time.monotonic() + 1,
            allow_refresh=False,
        )

        assert runner.call_args.args[0][1] == "-B"

    @pytest.mark.parametrize(
        ("failure", "message"),
        [
            ("timeout", "deadline"),
            ("cleanup", "cleanup"),
            ("launch", "launch"),
        ],
    )
    def test_health_worker_launch_failures_are_bounded(self, monkeypatch, failure, message):
        import pipeline

        if failure == "timeout":
            error = subprocess.TimeoutExpired("worker", 1)
        elif failure == "cleanup":
            from lib.bounded_process import BoundedProcessCleanupError
            error = BoundedProcessCleanupError("cleanup")
        else:
            error = RuntimeError("launch")
        monkeypatch.setattr(pipeline, "run_bounded", MagicMock(side_effect=error))

        ok, result_error = pipeline._run_health_stage_bounded(
            _synthetic_health_connector(),
            "connectors.synthetic",
            time.monotonic() + 1,
            allow_refresh=False,
        )

        assert ok is False
        assert message in result_error
    @pytest.mark.parametrize("stdout", [b"", b"not-json"])
    def test_health_worker_invalid_output_fails_closed(self, monkeypatch, stdout):
        import pipeline

        monkeypatch.setattr(pipeline, "run_bounded", MagicMock(return_value=types.SimpleNamespace(
            returncode=0, stdout=stdout, stderr=b"", stdout_truncated=False,
            stderr_truncated=False,
        )))

        ok, error = pipeline._run_health_stage_bounded(
            _synthetic_health_connector(),
            "connectors.synthetic",
            time.monotonic() + 1,
            allow_refresh=False,
        )

        assert ok is False
        assert "result" in error

    @pytest.mark.parametrize(
        ("phase", "times"),
        [
            ("initial", [2]),
            ("load", [0, 2]),
            ("auth", [0, 0, 2]),
            ("probe", [0, 0, 0, 2]),
        ],
    )
    def test_health_worker_refuses_deadline_at_every_phase(
        self, monkeypatch, phase, times, tmp_path,
    ):
        import pipeline

        clock = iter(times)
        monkeypatch.setattr(pipeline.time, "monotonic", lambda: next(clock))
        handler = types.SimpleNamespace(health_check=lambda _auth: True)
        monkeypatch.setattr(pipeline, "_load_handler", lambda _path: handler)
        monkeypatch.setattr(pipeline, "load_auth_context", lambda _conn: {})
        conn = {"name": "synthetic", "ownership": "personal", "operation": "fetch",
                "health_check": {"handler": "connectors.synthetic"}, "fetch": {}}
        _write_registry(monkeypatch, tmp_path, conn)

        with pytest.raises(TimeoutError, match="deadline"):
            pipeline._run_health_worker(
                conn,
                "connectors.synthetic", 1,
            )

    def test_health_worker_accepts_uninspectable_health_probe(self, monkeypatch, tmp_path):
        import pipeline

        handler = types.SimpleNamespace(health_check=lambda _auth: True)
        monkeypatch.setattr(pipeline, "_load_handler", lambda _path: handler)
        monkeypatch.setattr(pipeline, "load_auth_context", lambda _conn: {})
        monkeypatch.setattr(
            pipeline.inspect, "signature",
            MagicMock(side_effect=ValueError("opaque signature")),
        )

        conn = {"name": "synthetic", "ownership": "personal", "operation": "fetch",
                "health_check": {"handler": "connectors.synthetic"}, "fetch": {}}
        _write_registry(monkeypatch, tmp_path, conn)
        outcome = pipeline._run_health_worker(
            conn,
            "connectors.synthetic", time.monotonic() + 1,
        )
        assert outcome["ok"] is True

    def test_health_worker_rejects_nonpositive_probe_timeout(self, monkeypatch, tmp_path):
        import pipeline

        clock = iter([0, 0, 0, 2])
        monkeypatch.setattr(pipeline.time, "monotonic", lambda: next(clock))
        handler = types.SimpleNamespace(health_check=lambda _auth, **_kwargs: True)
        monkeypatch.setattr(pipeline, "_load_handler", lambda _path: handler)
        monkeypatch.setattr(pipeline, "load_auth_context", lambda _conn: {})
        conn = {"name": "synthetic", "ownership": "personal", "operation": "fetch",
                "health_check": {"handler": "connectors.synthetic"}, "fetch": {}}
        _write_registry(monkeypatch, tmp_path, conn)

        with pytest.raises(TimeoutError, match="deadline"):
            pipeline._run_health_worker(
                conn,
                "connectors.synthetic", 1,
            )

    def test_health_worker_main_rejects_oversized_request(self, monkeypatch, capsys):
        import pipeline

        monkeypatch.setattr(
            pipeline.sys, "stdin",
            types.SimpleNamespace(buffer=io.BytesIO(b"x" * 2_000_001)),
        )

        assert pipeline._health_worker_main() == 0
        output = capsys.readouterr().out.strip()
        outcome = json.loads(output.removeprefix(pipeline._HEALTH_WORKER_PREFIX))
        assert outcome["ok"] is False
        assert outcome["phase"] == "request"

    def test_health_worker_main_rejects_invalid_request_shape(self, monkeypatch, capsys):
        import pipeline

        request = json.dumps({
            "connector": [],
            "handler": "connectors.synthetic",
            "deadline": time.monotonic() + 1,
        }).encode("utf-8")
        monkeypatch.setattr(
            pipeline.sys, "stdin", types.SimpleNamespace(buffer=io.BytesIO(request)),
        )

        assert pipeline._health_worker_main() == 0
        output = capsys.readouterr().out.strip()
        outcome = json.loads(output.removeprefix(pipeline._HEALTH_WORKER_PREFIX))
        assert outcome["ok"] is False
        assert outcome["phase"] == "request"

    def test_health_stage_refuses_deadline_exhausted_during_serialization(self, monkeypatch):
        import pipeline

        clock = iter([0, 2])
        monkeypatch.setattr(pipeline.time, "monotonic", lambda: next(clock))

        ok, error = pipeline._run_health_stage_bounded(
            _synthetic_health_connector(),
            "connectors.synthetic",
            1,
            allow_refresh=False,
        )

        assert ok is False
        assert error == "shared deadline exhausted"

    def test_health_stage_rejects_invalid_prefixed_result(self, monkeypatch):
        import pipeline

        monkeypatch.setattr(pipeline, "run_bounded", MagicMock(return_value=types.SimpleNamespace(
            returncode=0,
            stdout=pipeline._HEALTH_WORKER_PREFIX.encode() + b"{}\n",
            stderr=b"",
            stdout_truncated=False,
            stderr_truncated=False,
        )))

        ok, error = pipeline._run_health_stage_bounded(
            _synthetic_health_connector(),
            "connectors.synthetic",
            time.monotonic() + 1,
            allow_refresh=False,
        )

        assert ok is False
        assert error == "health worker returned an invalid result"
    def test_expired_connector_deadline_is_not_started(self, monkeypatch, capsys):
        import pipeline

        cfg = {"connectors": {"one": {
            "enabled": True, "surface": "personal", "run_on": "all",
            "fetch": {"handler": "connectors.one"},
        }}}
        runner = MagicMock(side_effect=AssertionError("worker started"))
        monkeypatch.setattr(pipeline, "run_bounded", runner)

        assert pipeline.run_health_checks(cfg, deadline=time.monotonic() - 1) == 1
        assert "shared deadline exhausted" in capsys.readouterr().err
        runner.assert_not_called()

    def test_main_dispatches_health_worker(self, monkeypatch):
        import pipeline

        worker = MagicMock(return_value=0)
        monkeypatch.setattr(pipeline, "_health_worker_main", worker)

        assert pipeline.main(["--health-worker"]) == 0
        worker.assert_called_once_with()

    def test_no_connectors_returns_zero(self, empty_cfg):
        from pipeline import run_health_checks

        assert run_health_checks(empty_cfg) == 0

    @patch("pipeline._load_handler")
    @patch("pipeline.load_auth_context")
    def test_healthy_returns_zero(self, mock_auth, mock_handler, sample_cfg):
        from pipeline import run_health_checks

        handler_mod = MagicMock()
        handler_mod.health_check.return_value = True
        mock_handler.return_value = handler_mod
        mock_auth.return_value = {"token": "fake"}

        result = run_health_checks(sample_cfg)
        assert result == 0

    @patch("pipeline._load_handler")
    @patch("pipeline.load_auth_context")
    def test_unhealthy_returns_one(
        self, mock_auth, mock_handler, sample_cfg, monkeypatch,
    ):
        import pipeline
        from pipeline import run_health_checks

        monkeypatch.setattr(
            pipeline,
            "run_bounded",
            MagicMock(return_value=types.SimpleNamespace(
                returncode=0,
                stdout=(
                    b'ARTHA_HEALTH_WORKER_RESULT:'
                    b'{"ok":false,"phase":"probe","error_class":null,'
                    + f'"completed_at":{time.monotonic()}'.encode()
                    + b'}\n'
                ),
                stderr=b"",
                stdout_truncated=False,
                stderr_truncated=False,
            )),
        )

        result = run_health_checks(sample_cfg)
        assert result == 1
        mock_handler.assert_not_called()
        mock_auth.assert_not_called()

    @patch("pipeline._write_health_report")
    @patch("pipeline._load_handler")
    @patch("pipeline.load_auth_context")
    def test_read_only_preflight_does_not_write_health_report(
        self, mock_auth, mock_handler, mock_report, sample_cfg, monkeypatch
    ):
        from pipeline import run_health_checks

        handler_mod = MagicMock()
        handler_mod.health_check.return_value = True
        mock_handler.return_value = handler_mod
        mock_auth.return_value = {"token": "fake"}
        monkeypatch.setenv("ARTHA_PREFLIGHT_READ_ONLY", "1")

        assert run_health_checks(sample_cfg) == 0
        mock_report.assert_not_called()

    @patch("pipeline._load_handler")
    @patch("pipeline.load_auth_context")
    def test_healthy_connector_always_printed_without_verbose(self, mock_auth, mock_handler, sample_cfg, capsys):
        """A passing connector must appear in stderr even without --verbose.

        Rationale: silence is ambiguous in automated health gates (preflight).
        check_script_health() captures stderr to use as note text, so a silent
        success falls back to 'OK' with no connector name visible.
        """
        from pipeline import run_health_checks

        handler_mod = MagicMock()
        handler_mod.health_check.return_value = True
        mock_handler.return_value = handler_mod
        mock_auth.return_value = {"token": "fake"}

        run_health_checks(sample_cfg, verbose=False)
        captured = capsys.readouterr()
        assert "[health] ✓ test_email" in captured.err

    @patch("pipeline._load_handler")
    @patch("pipeline.load_auth_context")
    def test_summary_line_always_printed_on_success(self, mock_auth, mock_handler, sample_cfg, capsys):
        """The 'All N connectors healthy' summary must appear without --verbose."""
        from pipeline import run_health_checks

        handler_mod = MagicMock()
        handler_mod.health_check.return_value = True
        mock_handler.return_value = handler_mod
        mock_auth.return_value = {"token": "fake"}

        run_health_checks(sample_cfg, verbose=False)
        captured = capsys.readouterr()
        assert "connectors healthy" in captured.err

    @patch("pipeline._load_handler")
    def test_health_check_false_skips_connector(self, mock_handler, capsys):
        """health_check: false must skip the connector without attempting to load its handler.

        Regression test for: when health_check=False (bool), the code previously fell
        through to fetch.handler ('mcp'), which is not a Python module, causing a
        security allowlist error and exit 1.
        """
        from pipeline import run_health_checks

        cfg = {"connectors": {"slack": {
            "enabled": True,
            "run_on": "all",
            "fetch": {"handler": "mcp"},  # not a real Python module
            "health_check": False,
        }}}

        result = run_health_checks(cfg)
        assert result == 0
        mock_handler.assert_not_called()
        captured = capsys.readouterr()
        assert "SKIP slack" in captured.err

    def test_named_held_health_check_exits_nonzero_without_healthy_summary(
        self, monkeypatch, capsys, tmp_path
    ):
        import pipeline

        cfg = {"connectors": {"calendar": {
            "enabled": True,
            "ownership": "personal",
            "operation": "fetch",
            "fetch": {"handler": "connectors.google_email"},
            "health_check": {"handler": "connectors.workiq_bridge", "non_refreshing_auth": True},
        }}}
        _write_registry(monkeypatch, tmp_path, {"name": "calendar", **cfg["connectors"]["calendar"]})
        stage = MagicMock(side_effect=AssertionError("held handler reached worker"))
        monkeypatch.setattr(pipeline, "_run_health_stage_bounded", stage)

        assert pipeline.run_health_checks(cfg, ["calendar"]) == 1
        output = capsys.readouterr().err
        assert "HOLD calendar" in output
        assert "FAILED: calendar" in output
        assert "All" not in output
        stage.assert_not_called()

    def test_named_health_policy_deletion_is_incomplete(
        self, monkeypatch, capsys
    ):
        import pipeline

        cfg = {"connectors": {"gmail": {
            "enabled": True,
            "surface": "personal",
            "fetch": {"handler": "connectors.google_email"},
            "health_check": {"handler": "connectors.google_email"},
        }}}
        monkeypatch.setattr(
            pipeline, "_current_connector_binding", lambda *_args: None
        )
        stage = MagicMock(side_effect=AssertionError("deleted policy dispatched"))
        monkeypatch.setattr(pipeline, "_run_health_stage_bounded", stage)

        assert pipeline.run_health_checks(cfg, ["gmail"]) == 1
        output = capsys.readouterr().err
        assert "binding changed or is unavailable" in output
        assert "FAILED: gmail" in output
        stage.assert_not_called()

    @patch("pipeline._load_handler")
    @patch("pipeline.load_auth_context")
    def test_t64_compliant_health_segments_share_one_deadline(
        self, mock_auth, mock_handler, monkeypatch, tmp_path,
    ):
        import pipeline

        cfg = {
            "connectors": {
                name: {
                    "enabled": True,
                    "surface": "personal",
                    "run_on": "all",
                    "fetch": {"handler": f"connectors.{name}"},
                    "health_check": {
                        "handler": f"connectors.{name}",
                        "non_refreshing_auth": True,
                    },
                }
                for name in ("one", "two", "three")
            },
        }
        _write_registry(
            monkeypatch,
            tmp_path,
            [
                {"name": name, **entry}
                for name, entry in cfg["connectors"].items()
            ],
        )
        clock = [0.0]
        allowances: list[float] = []

        monkeypatch.setattr(pipeline, "_HEALTH_CHECK_TIMEOUT", 1.0)
        monkeypatch.setattr(pipeline.time, "monotonic", lambda: clock[0])

        def run(*args, timeout, deadline, **kwargs):
            allowances.append(deadline - clock[0])
            clock[0] += 0.4
            return types.SimpleNamespace(
                returncode=0,
                stdout=(
                    b'ARTHA_HEALTH_WORKER_RESULT:'
                    b'{"ok":true,"phase":"probe","error_class":null,'
                    + f'"completed_at":{clock[0]}'.encode()
                    + b'}\n'
                ),
                stderr=b"",
                stdout_truncated=False,
                stderr_truncated=False,
            )

        monkeypatch.setattr(pipeline, "run_bounded", run)
        report = MagicMock()
        monkeypatch.setattr(pipeline, "_write_health_report", report)

        assert pipeline.run_health_checks(cfg) == 1
        assert allowances == pytest.approx([1.0, 0.6, 0.2])
        report.assert_not_called()
        mock_handler.assert_not_called()
        mock_auth.assert_not_called()

    @pytest.mark.parametrize("deadline", [math.nan, math.inf, -math.inf, "invalid"])
    @patch("pipeline._load_handler")
    @patch("pipeline.load_auth_context")
    def test_invalid_inherited_deadline_fails_before_auth_or_load(
        self, mock_auth, mock_handler, monkeypatch, deadline,
    ):
        import pipeline

        cfg = {
            "connectors": {
                "one": {
                    "enabled": True,
                    "surface": "personal",
                    "run_on": "all",
                    "fetch": {"handler": "connectors.one"},
                    "health_check": {
                        "handler": "connectors.one",
                        "non_refreshing_auth": True,
                    },
                }
            },
        }
        monkeypatch.setenv("ARTHA_PIPELINE_DEADLINE", str(deadline))

        assert pipeline.run_health_checks(cfg) == 1
        mock_auth.assert_not_called()
        mock_handler.assert_not_called()

    @patch("pipeline._load_handler")
    @patch("pipeline.load_auth_context")
    def test_late_auth_result_is_discarded_before_probe(
        self, mock_auth, mock_handler, monkeypatch, tmp_path,
    ):
        import pipeline

        cfg = {
            "connectors": {
                "one": {
                    "enabled": True,
                    "surface": "personal",
                    "run_on": "all",
                    "fetch": {"handler": "connectors.one"},
                    "health_check": {
                        "handler": "connectors.one",
                        "non_refreshing_auth": True,
                    },
                }
            },
        }
        _write_registry(
            monkeypatch,
            tmp_path,
            [{"name": "one", **cfg["connectors"]["one"]}],
        )
        report = MagicMock()
        monkeypatch.setattr(pipeline, "_write_health_report", report)
        deadline = time.monotonic() + 0.02
        monkeypatch.setattr(
            pipeline,
            "run_bounded",
            MagicMock(return_value=types.SimpleNamespace(
                returncode=0,
                stdout=(
                    b'ARTHA_HEALTH_WORKER_RESULT:'
                    b'{"ok":true,"phase":"auth","error_class":null,'
                    + f'"completed_at":{deadline + 0.01}'.encode()
                    + b'}\n'
                ),
                stderr=b"",
                stdout_truncated=False,
                stderr_truncated=False,
            )),
        )

        assert pipeline.run_health_checks(cfg, deadline=deadline) == 1
        mock_auth.assert_not_called()
        mock_handler.assert_not_called()
        report.assert_not_called()


# ── Subprocess smoke test ────────────────────────────────────────────────────
# These tests run pipeline.py as a *subprocess* — the exact invocation path
# that preflight.py uses.  This catches import-path bugs (Bug 3) that only
# manifest when sys.path differs from an in-process import.

class TestPipelineSubprocess:
    """Verify pipeline.py is importable and runnable as a subprocess."""

    def test_pipeline_imports_cleanly_as_subprocess(self):
        """All connector handler modules must import without error."""
        import subprocess
        result = subprocess.run(
            [sys.executable, "-c", "import pipeline; print('ok')"],
            capture_output=True, text=True,
            cwd=str(_SCRIPTS),
        )
        assert result.returncode == 0, f"pipeline import failed: {result.stderr}"
        assert "ok" in result.stdout

    def test_all_connector_modules_importable(self):
        """Each connector module in the allowlist must import without error."""
        import subprocess
        from pipeline import _ALLOWED_MODULES

        for mod_name in sorted(_ALLOWED_MODULES):
            result = subprocess.run(
                [sys.executable, "-c", f"import {mod_name}; print('ok')"],
                capture_output=True, text=True,
                cwd=str(_SCRIPTS),
            )
            assert result.returncode == 0, (
                f"{mod_name} failed to import as subprocess: {result.stderr}"
            )


# ---------------------------------------------------------------------------
# _ALLOWED_MODULES security boundary test (formerly _FALLBACK_HANDLER_MAP parity)
# ---------------------------------------------------------------------------

class TestFallbackHandlerMapParity:
    """Verify the _ALLOWED_MODULES security boundary is intact.

    _FALLBACK_HANDLER_MAP was removed.
    The security boundary is now solely the explicit _ALLOWED_MODULES frozenset.
    These tests verify the frozenset is present, non-empty, and sane.
    """

    def test_allowed_modules_exists_and_is_frozenset(self):
        """_ALLOWED_MODULES must exist as a frozenset (security boundary)."""
        if str(_SCRIPTS) not in sys.path:
            sys.path.insert(0, str(_SCRIPTS))
        from pipeline import _ALLOWED_MODULES  # type: ignore[import]

        assert isinstance(_ALLOWED_MODULES, frozenset), (
            "_ALLOWED_MODULES must be a frozenset — it is the sole security boundary "
            "for connector module loading."
        )
        assert len(_ALLOWED_MODULES) > 0, (
            "_ALLOWED_MODULES is empty — no connectors can be loaded."
        )

    def test_fallback_map_no_longer_exists(self):
        """_FALLBACK_HANDLER_MAP must NOT exist — it was dead code removed in v3.35.0."""
        if str(_SCRIPTS) not in sys.path:
            sys.path.insert(0, str(_SCRIPTS))
        import pipeline  # type: ignore[import]

        assert not hasattr(pipeline, "_FALLBACK_HANDLER_MAP"), (
            "_FALLBACK_HANDLER_MAP was removed in v3.35.0 (simplify.md Phase 6). "
            "If it was re-added, remove it — it was dead code causing maintenance burden."
        )

    def test_allowed_modules_all_start_with_scripts_prefix(self):
        """All _ALLOWED_MODULES entries must follow a dotted-module or scripts/ path pattern."""
        if str(_SCRIPTS) not in sys.path:
            sys.path.insert(0, str(_SCRIPTS))
        from pipeline import _ALLOWED_MODULES  # type: ignore[import]

        for module_path in _ALLOWED_MODULES:
            # Entries are Python import-style (e.g. "connectors.google_email")
            # or path-style (e.g. "scripts/connectors/google_email.py")
            valid = (
                module_path.startswith("connectors.")
                or module_path.startswith("scripts/")
                or module_path.startswith("scripts.")
            )
            assert valid, (
                f"_ALLOWED_MODULES entry '{module_path}' does not follow the expected "
                "import-style ('connectors.*') or path-style ('scripts/*') format — "
                "may allow loading of unexpected modules."
            )


def test_t01_dry_run_health_never_runs_live_checks(monkeypatch):
    import pipeline

    monkeypatch.setattr(pipeline, "load_connectors_config", lambda: {"connectors": {}})
    monkeypatch.setattr(pipeline, "list_connectors", lambda cfg: None)
    live = MagicMock(side_effect=AssertionError("live health reached"))
    monkeypatch.setattr(pipeline, "run_health_checks", live)

    assert pipeline._main(["--health", "--dry-run", "--source", "gmail"]) == 0
    live.assert_not_called()


def test_passive_health_report_updates_cached_scope(monkeypatch, capsys):
    import pipeline

    from preflight._types import CheckResult

    result = CheckResult("cached connector evidence", "P0", True, "cached")
    result.status = "verified"
    result.reason = "one record"
    monkeypatch.setattr(
        "preflight.passive_checks.run_passive_checks", lambda root: [result]
    )

    assert pipeline._passive_health_report(["gmail"]) == 0
    report = json.loads(capsys.readouterr().out)
    assert report["scope"] == ["gmail"]
    assert report["checks"][0]["reason"] == "one record"


def test_digest_route_dispatches_without_connector_setup(monkeypatch):
    import pipeline

    digest = MagicMock(return_value=0)
    monkeypatch.setattr(pipeline, "_run_digest_mode", digest)

    assert pipeline._main(["--mode", "digest"]) == 0
    digest.assert_called_once_with()


def test_health_unknown_catalog_reports_reason(monkeypatch, capsys):
    import pipeline

    monkeypatch.setattr(pipeline, "load_connectors_config", lambda: {
        "connectors": {}, "_catalog_status": "unknown", "_catalog_reason": "synthetic"
    })

    assert pipeline._main([
        "--health", "--connected", "--source", "gmail"
    ]) == 1
    assert "synthetic" in capsys.readouterr().err
