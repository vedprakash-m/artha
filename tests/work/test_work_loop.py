"""
tests/work/test_work_loop.py — Unit tests for Work Operating Loop (§8.5).

Validates scripts/work_loop.py:
  - main() CLI: --mode read, --mode refresh, --state-dir, --quiet
  - main() exits 0 when no errors
  - main() missing --mode raises SystemExit(2)
  - run_read_loop() and run_refresh_loop() convenience factory functions
  - _update_learned_state() writes correct learning metrics to work-learned.md
  - Learning phase computation: calibration / prediction / anticipation
  - Atomic write: tmp file is cleaned up after update

Run: pytest tests/work/test_work_loop.py -v
"""
from __future__ import annotations

import json
import os
import sys
from datetime import datetime, timezone, timedelta
from pathlib import Path

import pytest

# Inject scripts into sys.path
sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "scripts"))

import work_loop  # type: ignore
from work_loop import (  # type: ignore
    WorkLoop,
    LoopMode,
    LoopResult,
    run_read_loop,
    run_refresh_loop,
    main,
)


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

@pytest.fixture(autouse=True)
def restore_work_loop_settings(monkeypatch):
    for name in ("_WORK_STATE_DIR", "_AUDIT_FILE", "_SUMMARY_FILE", "_METRICS_FILE",
                 "_DEFAULT_PROVIDER_TIMEOUT_SEC"):
        monkeypatch.setattr(work_loop, name, getattr(work_loop, name))


def _inject_state(tmp_path: Path) -> Path:
    """Point work_loop module at a temp state/work directory."""
    state = tmp_path / "state" / "work"
    state.mkdir(parents=True, exist_ok=True)
    (state / "eval").mkdir(exist_ok=True)
    work_loop._WORK_STATE_DIR = state
    work_loop._AUDIT_FILE = state / "work-audit.md"
    work_loop._SUMMARY_FILE = state / "work-summary.md"
    work_loop._METRICS_FILE = state / "eval" / "work-metrics.json"
    # Fast-fail provider timeout for tests: prevents real CLI tools (background agent,
    # npx, az) from blocking the test suite for their full 60s timeout.
    work_loop._DEFAULT_PROVIDER_TIMEOUT_SEC = 2
    return state


def test_background_refresh_audits_personal_state_write(tmp_path, monkeypatch, background_policies):
    state = tmp_path / "state"
    work = state / "work"
    work.mkdir(parents=True)
    personal = state / "learning.md"
    personal.write_text("Before\n", encoding="utf-8")
    old = personal.stat().st_mtime - 10
    os.utime(personal, (old, old))

    monkeypatch.setattr(work_loop, "_REPO_ROOT", tmp_path)
    monkeypatch.setattr(work_loop, "_WORK_STATE_DIR", work)
    monkeypatch.setattr(work_loop, "_BACKGROUND_AGENT_COMMAND", (
        sys.executable, "-c",
        "from pathlib import Path; Path('state/learning.md').write_text('Changed\\n', encoding='utf-8')",
    ))
    loop = WorkLoop(mode=LoopMode.REFRESH)
    loop._result.providers.background_agent_agent = "example-agent"

    loop._fetch_via_background_agent()

    changed = str(personal.relative_to(tmp_path))
    assert personal.read_text(encoding="utf-8") == "Changed\n"
    assert loop._result.errors == [f"isolation_violation:{changed}"]
    timestamp, event, agent, files = (state / "audit.md").read_text(encoding="utf-8").strip().split(" | ")
    assert datetime.fromisoformat(timestamp).utcoffset() == timedelta(0)
    assert (event, agent, files) == ("WORK_ISOLATION_VIOLATION", "agent:example-agent", f"files:{changed}")


@pytest.mark.parametrize("invalid", ["redaction", "missing", "malformed", "escaping-path", "escaping-deny"])
def test_background_launch_refuses_unvalidated_policies(tmp_path, monkeypatch, background_policies, invalid):
    policy = background_policies
    if invalid == "redaction":
        (tmp_path / "config/user_profile.yaml").write_text("privacy: {}\n", encoding="utf-8")
    elif invalid == "missing":
        policy.unlink()
    elif invalid == "malformed":
        policy.write_text("read_paths: false\n", encoding="utf-8")
    else:
        import yaml
        rules = yaml.safe_load(policy.read_text(encoding="utf-8"))
        field = "write_paths" if invalid == "escaping-path" else "deny_paths"
        rules[field] = ["state/work/../finance.md"]
        policy.write_text(yaml.safe_dump(rules), encoding="utf-8")
    monkeypatch.setattr(work_loop, "_REPO_ROOT", tmp_path)
    monkeypatch.setattr(work_loop, "_BACKGROUND_AGENT_COMMAND", ("example",))
    monkeypatch.setattr(work_loop, "run_bounded", lambda *a, **k: pytest.fail("launched before validating policy"))
    loop = WorkLoop(mode=LoopMode.REFRESH)
    expected = r"privacy.redact_keywords.*config/user_profile.yaml" if invalid == "redaction" else "work_refresh_tools.yaml"
    with pytest.raises(RuntimeError, match=expected):
        loop._fetch_via_background_agent()


@pytest.mark.parametrize(("has_kusto", "sources"), [
    (False, [{"service_uri": "https://unused.example.invalid", "database": "unused"}]),
    (True, []),
    (True, [{"service_uri": "https://one.example.invalid", "database": "one"},
            {"service_uri": "https://two.example.invalid", "database": "two"}]),
])
def test_background_launch_passes_scoped_host_rules(tmp_path, monkeypatch, background_policies, has_kusto, sources):
    from stat import S_IFLNK
    from types import SimpleNamespace

    state = tmp_path / "state"
    (state / "new-folder").mkdir()
    (state / "work").mkdir()
    (state / "extensionless").touch()
    for name in ("goals (1).md", "goals-Example\u2019s Laptop.md", "goals\U0001f642.md", "goals-e\u0301.md"):
        (state / name).touch()
    link = state / "linked"
    link.touch()
    original_lstat = Path.lstat
    monkeypatch.setattr(Path, "lstat", lambda path: SimpleNamespace(st_mode=S_IFLNK)
                        if path == link else original_lstat(path))
    monkeypatch.setattr(work_loop, "_REPO_ROOT", tmp_path)
    monkeypatch.setattr(work_loop, "_BACKGROUND_AGENT_COMMAND", ("example", "wrapper-option"))
    monkeypatch.setattr(work_loop, "private_override", lambda _, default: default)
    monkeypatch.setattr(WorkLoop, "_projects_digest", staticmethod(lambda: "unchanged"))
    loop = WorkLoop(mode=LoopMode.REFRESH)
    loop._result.providers.background_agent_agent = "synthetic"
    loop._result.providers.kusto = has_kusto
    monkeypatch.setattr(loop, "_load_kusto_sources", lambda: sources)

    def launch(args, **kwargs):
        mcp = (["--mcp", "kusto --service-uri https://one.example.invalid --database one",
                "--mcp", "kusto --service-uri https://two.example.invalid --database two"]
               if has_kusto and sources else [])
        assert args == [
            "example", "wrapper-option", "copilot", *mcp, "--", "--agent", "synthetic",
            *(f"--allow-tool=read({(tmp_path / path).as_posix()})" for path in (
                "state/work/**", "config/channels.yaml", "config/connectors.yaml",
                "config/artha_config.yaml", "config/domain_registry.yaml", "config/actions.yaml")),
            f"--allow-tool=write({(tmp_path / 'state/work/**').as_posix()})",
            *(f"--allow-tool={server}" for server in ("ado", "m365", "workiq", "incidents", "code-search", "kusto")),
            "--deny-tool=shell",
            "--deny-tool=write(state/work/work-projects.md)",
            "--deny-tool=read(config/guardrails.yaml)",
            *(f"--deny-tool={operation}({(tmp_path / path).as_posix()})" for operation in ("read", "write")
              for path in ("briefings/**", "summaries/**", "backups/**", "config/user_profile.yaml", "inbox/**",
                           "knowledge/**", "obsidian/**", "visuals/**", "tmp/**", "config/Artha*.md")),
            *(f"--deny-tool={operation}(state/{path})" for operation in ("read", "write")
              for path in ("extensionless", "goals ?1?.md", "goals-Example?s Laptop.md", "goals-*.md",
                           "goals*.md", "linked", "linked/**", "new-folder/**")),
            "-p", "Run a work data refresh. For each available MCP provider (WorkIQ, Azure Data Explorer), "
            "fetch current data and write updated state to state/work/*.md files. Report what was "
            "refreshed and what failed. "
            "IMPORTANT: You may only write to state/work/ — do NOT read or write "
            "state/finance.md, state/immigration.md, state/health.md, or any "
            "personal state files. Do NOT read or write state/work/work-projects.md "
            "or fetch work items: another component owns it. Writes detected outside Work State are audited.",
        ]
        raise RuntimeError("synthetic launch intercepted")

    monkeypatch.setattr(work_loop, "run_bounded", launch)
    with pytest.raises(RuntimeError, match="synthetic launch intercepted"):
        loop._fetch_via_background_agent()


@pytest.mark.parametrize("unsafe", ["work overlap", "inventory"])
def test_background_launch_refuses_unrepresentable_state(tmp_path, monkeypatch, background_policies, unsafe):
    state = tmp_path / "state"
    if unsafe == "work overlap":
        (state / "wor!").touch()
    else:
        original = Path.iterdir

        def iterdir(path):
            if path == state:
                raise PermissionError("synthetic")
            return original(path)

        monkeypatch.setattr(Path, "iterdir", iterdir)
    monkeypatch.setattr(work_loop, "_REPO_ROOT", tmp_path)
    monkeypatch.setattr(work_loop, "_BACKGROUND_AGENT_COMMAND", ("example",))
    monkeypatch.setattr(work_loop, "run_bounded", lambda *a, **k: pytest.fail("launched with incomplete denies"))
    with pytest.raises(RuntimeError, match="Cannot (protect|inspect) non-Work State"):
        WorkLoop(mode=LoopMode.REFRESH)._fetch_via_background_agent()


@pytest.mark.parametrize(("suffix", "limit"), [(".cmd", 8_000), (".bat", 8_000), (".exe", 32_000)])
def test_background_launch_stays_within_windows_command_limit(tmp_path, monkeypatch, background_policies, suffix, limit):
    from fnmatch import fnmatchcase
    from subprocess import list2cmdline

    state = tmp_path / "state"
    (state / "work").mkdir()
    names = [f"work-copy-{index:03d}.md" for index in range(150)]
    for name in names:
        (state / name).touch()
    monkeypatch.setattr(work_loop, "_REPO_ROOT", tmp_path)
    monkeypatch.setattr(work_loop, "_BACKGROUND_AGENT_COMMAND", ("example",))
    monkeypatch.setattr(work_loop, "private_override", lambda _, default: default)
    monkeypatch.setattr(work_loop.platform, "system", lambda: "Windows")
    monkeypatch.setattr(work_loop.shutil, "which", lambda _: str(tmp_path / f"example{suffix}"))

    def launch(args, **kwargs):
        assert len(list2cmdline(args).encode("utf-16-le")) // 2 <= limit
        for operation in ("read", "write"):
            prefix = f"--deny-tool={operation}(state/"
            patterns = [arg[len(prefix):-1] for arg in args
                        if arg.startswith(prefix) and arg != "--deny-tool=write(state/work/work-projects.md)"]
            assert all(any(fnmatchcase(name, pattern) for pattern in patterns) for name in names)
            assert not any(fnmatchcase("work", pattern.split("/")[0]) for pattern in patterns)
            assert len(patterns) == (1 if limit == 8_000 else len(names))
        raise RuntimeError("synthetic launch intercepted")

    monkeypatch.setattr(work_loop, "run_bounded", launch)
    with pytest.raises(RuntimeError, match="synthetic launch intercepted"):
        WorkLoop(mode=LoopMode.REFRESH)._fetch_via_background_agent()


def test_background_launch_refuses_uncompressible_batch_command(tmp_path, monkeypatch, background_policies):
    monkeypatch.setattr(work_loop, "_REPO_ROOT", tmp_path)
    monkeypatch.setattr(work_loop, "_BACKGROUND_AGENT_COMMAND", ("example.cmd", "x" * 8_000))
    monkeypatch.setattr(work_loop.platform, "system", lambda: "Windows")
    monkeypatch.setattr(work_loop, "run_bounded", lambda *a, **k: pytest.fail("launched oversized batch command"))
    with pytest.raises(RuntimeError, match="Windows command-line limit.*8,000"):
        WorkLoop(mode=LoopMode.REFRESH)._fetch_via_background_agent()


def _write_learned(state: Path, days_since: int = 0) -> Path:
    """Write a minimal work-learned.md seed in the state dir."""
    # Compute a bootstrap timestamp matching the given days_since
    bootstrap_dt = datetime.now(timezone.utc) - timedelta(days=days_since)
    summary_content = (
        f"---\nschema_version: '1.0'\n"
        f"last_updated: '{bootstrap_dt.isoformat()}'\n---\n\n# Summary\n"
    )
    (state / "work-summary.md").write_text(summary_content, encoding="utf-8")

    learned_content = (
        "---\n"
        "schema_version: '1.0'\n"
        "domain: work-learned\n"
        "last_updated: null\n"
        "generated_by: work_loop\n"
        "learning_phase: calibration\n"
        "days_since_bootstrap: 0\n"
        "refresh_runs: 0\n"
        "---\n\n"
        "## Sender Importance Model\n- pending\n"
    )
    p = state / "work-learned.md"
    p.write_text(learned_content, encoding="utf-8")
    return p


def _write_metrics(state: Path, refresh_count: int = 3) -> None:
    """Write a minimal work-metrics.json with refresh run records."""
    runs = [{"run_id": f"run_{i}", "mode": "refresh", "providers": [], "degraded": [], "errors": 0, "stages": []}
            for i in range(refresh_count)]
    runs += [{"run_id": "run_read", "mode": "read", "providers": [], "degraded": [], "errors": 0, "stages": []}]
    data = {"schema_version": "1.0", "last_updated": datetime.now(timezone.utc).isoformat(), "runs": runs}
    metrics_dir = state / "eval"
    metrics_dir.mkdir(exist_ok=True)
    (metrics_dir / "work-metrics.json").write_text(json.dumps(data), encoding="utf-8")


# ===========================================================================
# main() — CLI dispatch
# ===========================================================================

class TestWorkLoopCLI:

    def test_main_exists(self):
        """main() must be importable and callable."""
        assert callable(main)

    def test_main_mode_read_exits_zero_without_redaction_policy(self, tmp_path, capsys, work_config_dir):
        _inject_state(tmp_path)
        (work_config_dir / "user_profile.yaml").write_text("privacy: {}\n", encoding="utf-8")
        rc = main(["--mode", "read"])
        assert rc == 0
        assert "privacy.redact_keywords" not in capsys.readouterr().err

    def test_main_mode_refresh_exits_zero(self, tmp_path, capsys, monkeypatch):
        import pipeline
        state = _inject_state(tmp_path)
        monkeypatch.setattr(pipeline, "load_connectors_config", lambda: {"connectors": {}})
        monkeypatch.setattr(work_loop.platform, "system", lambda: "Windows")
        monkeypatch.setattr(WorkLoop, "_check_outlook_available", lambda self: True)
        monkeypatch.setattr(WorkLoop, "_check_ado_available", lambda self: True)
        monkeypatch.setattr(WorkLoop, "_fire_knowledge_hub_async", lambda self: None)
        def calendar(self):
            self._connector_data["calendar"] = []
            self._connector_data["email"] = []
        def projects(self):
            self._connector_data["ado"] = []
        monkeypatch.setattr(WorkLoop, "_run_outlookctl", calendar)
        monkeypatch.setattr(WorkLoop, "_run_ado", projects)
        rc = main(["--mode", "refresh"])
        assert rc == 0
        assert (state / "work-calendar.md").exists()
        assert (state / "work-boundary.md").exists()
        assert (state / "work-projects.md").exists()
        assert (state / "work-summary.md").exists()

    def test_main_quiet_suppresses_stdout(self, tmp_path, capsys):
        _inject_state(tmp_path)
        rc = main(["--mode", "read", "--quiet"])
        captured = capsys.readouterr()
        assert captured.out == ""
        assert rc == 0

    def test_main_without_quiet_prints_summary(self, tmp_path, capsys):
        _inject_state(tmp_path)
        main(["--mode", "read"])
        captured = capsys.readouterr()
        assert "Work loop" in captured.out
        assert "complete" in captured.out

    def test_main_missing_mode_raises_system_exit(self, tmp_path):
        _inject_state(tmp_path)
        with pytest.raises(SystemExit) as exc_info:
            main([])
        assert exc_info.value.code == 2  # argparse error

    def test_main_invalid_mode_raises_system_exit(self, tmp_path):
        _inject_state(tmp_path)
        with pytest.raises(SystemExit):
            main(["--mode", "bogus"])

    def test_main_state_dir_override(self, tmp_path, capsys):
        state = _inject_state(tmp_path)
        rc = main(["--mode", "read", "--state-dir", str(state)])
        assert rc == 0

    def test_main_m_shorthand(self, tmp_path, capsys):
        _inject_state(tmp_path)
        rc = main(["-m", "read", "--quiet"])
        assert rc == 0

    def test_main_q_shorthand(self, tmp_path, capsys):
        _inject_state(tmp_path)
        rc = main(["-m", "read", "-q"])
        captured = capsys.readouterr()
        assert captured.out == ""
        assert rc == 0


# ===========================================================================
# run_read_loop / run_refresh_loop convenience factories
# ===========================================================================

class TestConvenienceFactories:

    def test_run_read_loop_returns_loop_result(self, tmp_path):
        _inject_state(tmp_path)
        result = run_read_loop()
        assert isinstance(result, LoopResult)

    def test_run_refresh_loop_returns_loop_result(self, tmp_path):
        _inject_state(tmp_path)
        result = run_refresh_loop()
        assert isinstance(result, LoopResult)

    def test_run_read_loop_mode_is_read(self, tmp_path):
        _inject_state(tmp_path)
        result = run_read_loop()
        assert result.mode == LoopMode.READ

    def test_run_refresh_loop_mode_is_refresh(self, tmp_path):
        _inject_state(tmp_path)
        result = run_refresh_loop()
        assert result.mode == LoopMode.REFRESH


# ===========================================================================
# _update_learned_state — §8.8 learning model persistence
# ===========================================================================

class TestUpdateLearnedState:

    def test_updates_last_updated_timestamp(self, tmp_path):
        state = _inject_state(tmp_path)
        _write_learned(state, days_since=0)
        _write_metrics(state, refresh_count=2)

        loop = WorkLoop(mode=LoopMode.REFRESH)
        loop._update_learned_state()

        import yaml  # type: ignore
        text = (state / "work-learned.md").read_text(encoding="utf-8")
        end = text.find("---", 3)
        fm = yaml.safe_load(text[3:end])
        assert fm["last_updated"] is not None
        assert fm["last_updated"] != "null"

    def test_calibration_phase_when_day_0(self, tmp_path):
        state = _inject_state(tmp_path)
        _write_learned(state, days_since=0)
        _write_metrics(state)

        loop = WorkLoop(mode=LoopMode.REFRESH)
        loop._update_learned_state()

        import yaml  # type: ignore
        text = (state / "work-learned.md").read_text(encoding="utf-8")
        end = text.find("---", 3)
        fm = yaml.safe_load(text[3:end])
        assert fm["learning_phase"] == "calibration"

    def test_prediction_phase_when_day_35(self, tmp_path):
        state = _inject_state(tmp_path)
        _write_learned(state, days_since=35)
        _write_metrics(state)

        loop = WorkLoop(mode=LoopMode.REFRESH)
        loop._update_learned_state()

        import yaml  # type: ignore
        text = (state / "work-learned.md").read_text(encoding="utf-8")
        end = text.find("---", 3)
        fm = yaml.safe_load(text[3:end])
        assert fm["learning_phase"] == "prediction"

    def test_anticipation_phase_when_day_65(self, tmp_path):
        state = _inject_state(tmp_path)
        _write_learned(state, days_since=65)
        _write_metrics(state)

        loop = WorkLoop(mode=LoopMode.REFRESH)
        loop._update_learned_state()

        import yaml  # type: ignore
        text = (state / "work-learned.md").read_text(encoding="utf-8")
        end = text.find("---", 3)
        fm = yaml.safe_load(text[3:end])
        assert fm["learning_phase"] == "anticipation"

    def test_refresh_runs_count_is_correct(self, tmp_path):
        state = _inject_state(tmp_path)
        _write_learned(state, days_since=0)
        _write_metrics(state, refresh_count=7)

        loop = WorkLoop(mode=LoopMode.REFRESH)
        loop._update_learned_state()

        import yaml  # type: ignore
        text = (state / "work-learned.md").read_text(encoding="utf-8")
        end = text.find("---", 3)
        fm = yaml.safe_load(text[3:end])
        assert fm["refresh_runs"] == 7

    def test_body_content_preserved_after_update(self, tmp_path):
        state = _inject_state(tmp_path)
        _write_learned(state, days_since=5)
        _write_metrics(state)

        loop = WorkLoop(mode=LoopMode.REFRESH)
        loop._update_learned_state()

        text = (state / "work-learned.md").read_text(encoding="utf-8")
        assert "## Sender Importance Model" in text
        assert "pending" in text

    def test_no_learned_file_does_not_raise(self, tmp_path):
        _inject_state(tmp_path)
        # No work-learned.md — must not raise
        loop = WorkLoop(mode=LoopMode.REFRESH)
        loop._update_learned_state()  # should be a no-op

    def test_no_tmp_file_left_after_update(self, tmp_path):
        state = _inject_state(tmp_path)
        _write_learned(state, days_since=0)
        _write_metrics(state)

        loop = WorkLoop(mode=LoopMode.REFRESH)
        loop._update_learned_state()

        # No .md.tmp file should remain
        assert not (state / "work-learned.md.tmp").exists()

    def test_learn_stage_only_runs_on_refresh(self, tmp_path):
        """_update_learned_state must NOT fire on READ mode loops (no new data)."""
        state = _inject_state(tmp_path)
        _write_learned(state, days_since=0)

        # Run a READ loop — should not update work-learned.md
        before = (state / "work-learned.md").read_text(encoding="utf-8")
        loop = WorkLoop(mode=LoopMode.READ)
        loop._stage_learn_async()
        after = (state / "work-learned.md").read_text(encoding="utf-8")

        assert before == after  # unchanged

    def test_days_since_bootstrap_is_non_negative(self, tmp_path):
        state = _inject_state(tmp_path)
        _write_learned(state, days_since=10)
        _write_metrics(state)

        loop = WorkLoop(mode=LoopMode.REFRESH)
        loop._update_learned_state()

        import yaml  # type: ignore
        text = (state / "work-learned.md").read_text(encoding="utf-8")
        end = text.find("---", 3)
        fm = yaml.safe_load(text[3:end])
        assert fm["days_since_bootstrap"] >= 0


# ===========================================================================
# Career velocity + meeting quality signals (§8.8 v2.3.0)
# ===========================================================================

class TestCareerVelocitySignals:
    """career_velocity_trajectory and career_velocity_events_90d written to frontmatter."""

    def test_trajectory_field_written(self, tmp_path):
        state = _inject_state(tmp_path)
        _write_learned(state, days_since=10)
        _write_metrics(state)

        loop = WorkLoop(mode=LoopMode.REFRESH)
        loop._update_learned_state()

        import yaml  # type: ignore
        text = (state / "work-learned.md").read_text(encoding="utf-8")
        end = text.find("---", 3)
        fm = yaml.safe_load(text[3:end])
        assert "career_velocity_trajectory" in fm
        assert fm["career_velocity_trajectory"] in ("expanding", "stable")

    def test_events_90d_field_non_negative(self, tmp_path):
        state = _inject_state(tmp_path)
        _write_learned(state, days_since=10)
        _write_metrics(state)

        loop = WorkLoop(mode=LoopMode.REFRESH)
        loop._update_learned_state()

        import yaml  # type: ignore
        text = (state / "work-learned.md").read_text(encoding="utf-8")
        end = text.find("---", 3)
        fm = yaml.safe_load(text[3:end])
        assert fm.get("career_velocity_events_90d", -1) >= 0

    def test_stable_trajectory_with_no_journeys_file(self, tmp_path):
        state = _inject_state(tmp_path)
        _write_learned(state, days_since=10)
        _write_metrics(state)
        # No work-project-journeys.md — should default to stable

        loop = WorkLoop(mode=LoopMode.REFRESH)
        loop._update_learned_state()

        import yaml  # type: ignore
        text = (state / "work-learned.md").read_text(encoding="utf-8")
        end = text.find("---", 3)
        fm = yaml.safe_load(text[3:end])
        assert fm["career_velocity_trajectory"] == "stable"


class TestMeetingQualitySignals:
    """meeting_quality_strategic_fraction and meeting_quality_total written to frontmatter."""

    def test_meeting_quality_fields_written(self, tmp_path):
        state = _inject_state(tmp_path)
        _write_learned(state, days_since=10)
        _write_metrics(state)

        loop = WorkLoop(mode=LoopMode.REFRESH)
        loop._update_learned_state()

        import yaml  # type: ignore
        text = (state / "work-learned.md").read_text(encoding="utf-8")
        end = text.find("---", 3)
        fm = yaml.safe_load(text[3:end])
        assert "meeting_quality_strategic_fraction" in fm
        assert "meeting_quality_total" in fm

    def test_fraction_is_between_0_and_1(self, tmp_path):
        state = _inject_state(tmp_path)
        _write_learned(state, days_since=10)
        _write_metrics(state)

        loop = WorkLoop(mode=LoopMode.REFRESH)
        loop._update_learned_state()

        import yaml  # type: ignore
        text = (state / "work-learned.md").read_text(encoding="utf-8")
        end = text.find("---", 3)
        fm = yaml.safe_load(text[3:end])
        frac = fm.get("meeting_quality_strategic_fraction", 0.0)
        assert 0.0 <= frac <= 1.0

    def test_total_meetings_zero_with_no_calendar_file(self, tmp_path):
        state = _inject_state(tmp_path)
        _write_learned(state, days_since=10)
        _write_metrics(state)
        # No work-calendar.md — total should be 0

        loop = WorkLoop(mode=LoopMode.REFRESH)
        loop._update_learned_state()

        import yaml  # type: ignore
        text = (state / "work-learned.md").read_text(encoding="utf-8")
        end = text.find("---", 3)
        fm = yaml.safe_load(text[3:end])
        assert fm.get("meeting_quality_total", 0) == 0
