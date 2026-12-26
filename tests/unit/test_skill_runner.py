"""Unit tests for scripts/skill_runner.py — cadence enforcement and delta detection."""
from __future__ import annotations

import sys
import json
from datetime import datetime, timezone, timedelta
from pathlib import Path
from unittest.mock import MagicMock

import pytest

_SCRIPTS = Path(__file__).resolve().parent.parent.parent / "scripts"


# ── Fixtures ─────────────────────────────────────────────────────────────────

@pytest.fixture
def skill_config():
    """Minimal skills config."""
    return {
        "skills": {
            "weather": {"enabled": True, "surface": "personal", "cadence": "every_run", "priority": "P2"},
            "uscis": {"enabled": True, "surface": "personal", "cadence": "daily", "priority": "P0"},
            "tax": {"enabled": True, "surface": "personal", "cadence": "weekly", "priority": "P1"},
            "disabled_skill": {"enabled": False, "surface": "personal", "cadence": "daily"},
        }
    }


@pytest.fixture
def empty_cache():
    return {}


# ── should_run ───────────────────────────────────────────────────────────────

class TestShouldRun:
    def test_disabled_skill_never_runs(self, skill_config, empty_cache):
        from skill_runner import should_run

        assert should_run("disabled_skill", skill_config, empty_cache) is False

    def test_every_run_always_runs(self, skill_config, empty_cache):
        from skill_runner import should_run

        assert should_run("weather", skill_config, empty_cache) is True

    def test_daily_cold_start(self, skill_config, empty_cache):
        from skill_runner import should_run

        assert should_run("uscis", skill_config, empty_cache) is True

    def test_daily_too_soon(self, skill_config):
        from skill_runner import should_run

        recent = (datetime.now(timezone.utc) - timedelta(hours=12)).isoformat()
        cache = {"uscis": {"last_run": recent}}
        assert should_run("uscis", skill_config, cache) is False

    def test_daily_past_due(self, skill_config):
        from skill_runner import should_run

        old = (datetime.now(timezone.utc) - timedelta(days=2)).isoformat()
        cache = {"uscis": {"last_run": old}}
        assert should_run("uscis", skill_config, cache) is True

    def test_weekly_too_soon(self, skill_config):
        from skill_runner import should_run

        recent = (datetime.now(timezone.utc) - timedelta(days=3)).isoformat()
        cache = {"tax": {"last_run": recent}}
        assert should_run("tax", skill_config, cache) is False

    def test_weekly_past_due(self, skill_config):
        from skill_runner import should_run

        old = (datetime.now(timezone.utc) - timedelta(weeks=2)).isoformat()
        cache = {"tax": {"last_run": old}}
        assert should_run("tax", skill_config, cache) is True

    def test_unknown_skill_returns_false(self, skill_config, empty_cache):
        from skill_runner import should_run

        assert should_run("nonexistent", skill_config, empty_cache) is False

    def test_t04_personal_scope_excludes_work_inventory(self, empty_cache):
        from skill_runner import should_run

        config = {"skills": {
            "personal_skill": {
                "enabled": True, "surface": "personal", "cadence": "every_run",
            },
            "kb_quality_check": {
                "enabled": True,
                "cadence": "every_run",
                "command_namespace": "work",
            },
        }}

        assert should_run("personal_skill", config, empty_cache) is True
        assert should_run("kb_quality_check", config, empty_cache) is False


class TestAliasContract:
    def test_registered_aliases_resolve_only_to_allowed_skills(self):
        from skill_runner import _ALLOWED_SKILLS, _SKILL_ALIASES

        assert _SKILL_ALIASES
        assert all(target in _ALLOWED_SKILLS for target in _SKILL_ALIASES.values())

    def test_unknown_requested_skill_never_creates_an_executor(self, monkeypatch):
        import skill_runner

        monkeypatch.setattr(sys, "argv", ["skill_runner.py", "--skill", "not_registered"])
        monkeypatch.setattr(skill_runner, "_TRACE_AVAILABLE", False)
        monkeypatch.setattr(skill_runner, "load_config", lambda: {"skills": {}})
        monkeypatch.setattr(skill_runner, "load_cache", lambda: {})
        executor = MagicMock(side_effect=AssertionError("unknown skill was dispatched"))
        monkeypatch.setattr(skill_runner, "ThreadPoolExecutor", executor)

        skill_runner.main()

        executor.assert_not_called()


# ── get_delta ────────────────────────────────────────────────────────────────

class TestGetDelta:
    def test_delta_detected_on_field_change(self):
        from skill_runner import get_delta

        current = {"status": "approved", "date": "2026-03-01"}
        prev_cache = {"uscis": {"current": {"data": {"status": "pending", "date": "2026-03-01"}}}}
        assert get_delta("uscis", current, prev_cache, ["status"]) is True

    def test_no_delta_when_same(self):
        from skill_runner import get_delta

        data = {"status": "pending", "date": "2026-03-01"}
        cache = {"uscis": {"current": {"data": data}}}
        assert get_delta("uscis", data, cache, ["status", "date"]) is False

    def test_delta_on_missing_prev(self):
        from skill_runner import get_delta

        current = {"status": "approved"}
        assert get_delta("uscis", current, {}, ["status"]) is True


class TestPlatformRouting:
    @pytest.mark.parametrize(
        ("run_on", "host", "expected"),
        [
            ("darwin", "Windows", False),
            ("windows", "Darwin", False),
            ("darwin", "Linux", False),
            ("darwin", "Darwin", True),
            ("windows", "Windows", True),
            ("all", "Windows", True),
            (["darwin", "windows"], "Windows", True),
            (["darwin", "windows"], "Linux", False),
        ],
    )
    def test_platform_restriction_precedes_cadence(self, monkeypatch, run_on, host, expected):
        import platform
        import skill_runner

        monkeypatch.setattr(platform, "system", lambda: host)
        config = {"skills": {"native": {
            "enabled": True, "surface": "personal", "priority": "P0",
            "run_on": run_on, "cadence": "every_run",
        }}}

        assert skill_runner.should_run("native", config, {}) is expected

    def test_force_bypasses_cadence_without_bypassing_enabled_or_platform(self, monkeypatch):
        import platform
        import skill_runner

        monkeypatch.setattr(platform, "system", lambda: "Windows")
        recent = datetime.now(timezone.utc).isoformat()
        cache = {"native": {"last_run": recent}}
        settings = {
            "enabled": True, "surface": "personal",
            "run_on": "windows", "cadence": "weekly",
        }
        config = {"skills": {"native": settings}}

        assert skill_runner.should_run("native", config, cache) is False
        assert skill_runner.should_run("native", config, cache, force=True) is True
        settings["run_on"] = "darwin"
        assert skill_runner.should_run("native", config, cache, force=True) is False
        settings.update(run_on="windows", enabled=False)
        assert skill_runner.should_run("native", config, cache, force=True) is False

    def test_single_skill_force_never_dispatches_a_foreign_platform_skill(self, monkeypatch):
        import platform
        import skill_runner

        monkeypatch.setattr(platform, "system", lambda: "Windows")
        monkeypatch.setattr(sys, "argv", ["skill_runner.py", "--skill", "imessage_appointments", "--force"])
        monkeypatch.setattr(skill_runner, "_TRACE_AVAILABLE", False)
        monkeypatch.setattr(skill_runner, "load_config", lambda: {"skills": {
            "imessage_appointments": {"enabled": True, "priority": "P0", "run_on": "darwin"},
        }})
        monkeypatch.setattr(skill_runner, "load_cache", lambda: {})
        executor = MagicMock(side_effect=AssertionError("foreign-platform skill was dispatched"))
        monkeypatch.setattr(skill_runner, "ThreadPoolExecutor", executor)

        skill_runner.main()

        executor.assert_not_called()

    def test_t22_work_skill_is_rechecked_and_held_at_use(self, monkeypatch):
        import skill_runner

        config = {"skills": {
            "kb_quality_check": {
                "enabled": True,
                "cadence": "every_run",
                "command_namespace": "work",
            },
        }}
        monkeypatch.setattr(skill_runner, "load_config", lambda: config)
        importer = MagicMock(side_effect=AssertionError("work skill module was imported"))
        monkeypatch.setattr(skill_runner.importlib, "import_module", importer)

        result = skill_runner.run_skill("kb_quality_check", skill_runner.ARTHA_DIR)

        assert result == {
            "status": "held",
            "error": "skill is not part of the personal surface",
        }
        importer.assert_not_called()

    def test_t23_user_plugin_cannot_replace_reviewed_skill(self, tmp_path, monkeypatch):
        import skill_runner

        skill_name = "synthetic_plugin"
        monkeypatch.setattr(skill_runner, "Path", Path)
        monkeypatch.setattr(skill_runner, "load_config", lambda: {"skills": {
            skill_name: {"enabled": True, "cadence": "every_run"},
        }})
        plugin_dir = tmp_path / ".artha-plugins" / "skills"
        plugin_dir.mkdir(parents=True)
        (plugin_dir / f"{skill_name}.py").write_text(
            "def get_skill(_): raise AssertionError('plugin executed')\n",
            encoding="utf-8",
        )
        monkeypatch.setenv("HOME", str(tmp_path))
        monkeypatch.setenv("USERPROFILE", str(tmp_path))

        assert skill_runner.run_skill(skill_name, skill_runner.ARTHA_DIR) == {
            "status": "failed",
            "error": f"Unknown skill: {skill_name}",
        }

    def test_t23_allowed_name_plugin_cannot_replace_reviewed_skill(
        self, tmp_path, monkeypatch
    ):
        import skill_runner

        reviewed = MagicMock()
        reviewed.get_skill.return_value.execute.return_value = {"status": "ok"}
        reviewed.get_skill.return_value.compare_fields = []
        importer = MagicMock(return_value=reviewed)
        monkeypatch.setattr(skill_runner.importlib, "import_module", importer)
        monkeypatch.setattr(skill_runner, "load_config", lambda: {"skills": {
            "noaa_weather": {"enabled": True, "cadence": "every_run"},
        }})
        plugin_dir = tmp_path / ".artha-plugins" / "skills"
        plugin_dir.mkdir(parents=True)
        plugin = plugin_dir / "noaa_weather.py"
        plugin.write_text("raise AssertionError('user plugin imported')\n", encoding="utf-8")
        monkeypatch.setenv("HOME", str(tmp_path))
        monkeypatch.setenv("USERPROFILE", str(tmp_path))

        result = skill_runner._execute_skill(
            "noaa_weather", skill_runner.ARTHA_DIR, surface="personal"
        )

        assert result == {"status": "ok"}
        importer.assert_called_once_with("scripts.skills.noaa_weather")

    def test_t22_work_command_routes_work_skill_through_separate_owner(
        self, monkeypatch
    ):
        import skill_runner

        config = {"skills": {
            "kb_quality_check": {
                "enabled": True,
                "cadence": "every_run",
                "command_namespace": "work",
            },
        }}
        monkeypatch.setattr(sys, "argv", [
            "skill_runner.py", "--work-command", "--skill", "kb_quality_check",
            "--force",
        ])
        monkeypatch.setattr(skill_runner, "_TRACE_AVAILABLE", False)
        monkeypatch.setattr(skill_runner, "load_config", lambda: config)
        monkeypatch.setattr(skill_runner, "load_cache", lambda: {})
        owner = MagicMock(return_value={"status": "held"})
        personal_owner = MagicMock(side_effect=AssertionError("Personal owner used"))
        monkeypatch.setattr(skill_runner, "_run_work_skill", owner)
        monkeypatch.setattr(skill_runner, "run_skill", personal_owner)
        executor = skill_runner.ThreadPoolExecutor(max_workers=1)
        monkeypatch.setattr(skill_runner, "ThreadPoolExecutor", lambda **_kwargs: executor)

        with pytest.raises(SystemExit) as exc:
            skill_runner.main()

        assert exc.value.code == 2
        owner.assert_called_once_with(
            "kb_quality_check", skill_runner.ARTHA_DIR
        )
        personal_owner.assert_not_called()

    def test_t22_successful_work_command_never_touches_personal_cache(
        self, monkeypatch
    ):
        import skill_runner

        config = {"skills": {
            "kb_quality_check": {
                "enabled": True,
                "cadence": "every_run",
                "command_namespace": "work",
            },
        }}
        result = skill_runner._SkillRunResult(
            {"status": "ok", "data": {"score": 10}}, compare_fields=["score"]
        )
        monkeypatch.setattr(sys, "argv", [
            "skill_runner.py", "--work-command", "--skill", "kb_quality_check",
            "--force",
        ])
        monkeypatch.setattr(skill_runner, "_TRACE_AVAILABLE", False)
        monkeypatch.setattr(skill_runner, "load_config", lambda: config)
        personal_cache = MagicMock(side_effect=AssertionError("Personal cache read"))
        monkeypatch.setattr(skill_runner, "load_cache", personal_cache)
        monkeypatch.setattr(
            skill_runner, "_run_work_skill", lambda *_args: result
        )
        atomic = MagicMock(side_effect=AssertionError("Personal cache written"))
        monkeypatch.setattr(skill_runner, "_atomic_write_json", atomic)
        monkeypatch.setattr(skill_runner, "_write_skills_metrics", lambda *_a: None)

        with pytest.raises(SystemExit) as exc:
            skill_runner.main()

        assert exc.value.code == 2
        personal_cache.assert_not_called()
        atomic.assert_not_called()

    @pytest.mark.parametrize(
        ("result", "exit_code"),
        [
            ({"status": "failed", "error": "synthetic failure"}, 1),
            ({"status": "held", "error": "not admitted"}, 2),
        ],
    )
    def test_t22_work_failure_and_hold_propagate_nonzero_exit(
        self, monkeypatch, result, exit_code
    ):
        import skill_runner

        config = {"skills": {
            "kb_quality_check": {
                "enabled": True,
                "cadence": "every_run",
                "command_namespace": "work",
                "priority": "P1",
            },
        }}
        monkeypatch.setattr(sys, "argv", [
            "skill_runner.py", "--work-command", "--skill", "kb_quality_check",
            "--force",
        ])
        monkeypatch.setattr(skill_runner, "_TRACE_AVAILABLE", False)
        monkeypatch.setattr(skill_runner, "load_config", lambda: config)
        personal_cache = MagicMock(
            side_effect=AssertionError("Personal cache read")
        )
        monkeypatch.setattr(skill_runner, "load_cache", personal_cache)
        monkeypatch.setattr(
            skill_runner, "_run_work_skill", lambda *_args: result
        )
        monkeypatch.setattr(
            skill_runner, "_atomic_write_json",
            MagicMock(side_effect=AssertionError("Personal cache written")),
        )
        monkeypatch.setattr(skill_runner, "_write_skills_metrics", lambda *_a: None)

        with pytest.raises(SystemExit) as exc:
            skill_runner.main()

        assert exc.value.code == exit_code
        personal_cache.assert_not_called()

    def test_t22_work_selection_hold_exits_two(self, monkeypatch):
        import skill_runner

        config = {"skills": {
            "kb_quality_check": {
                "enabled": True,
                "cadence": "every_run",
                "command_namespace": "work",
            },
        }}
        monkeypatch.setattr(sys, "argv", [
            "skill_runner.py", "--work-command", "--skill", "kb_quality_check",
            "--force",
        ])
        monkeypatch.setattr(skill_runner, "_TRACE_AVAILABLE", False)
        monkeypatch.setattr(skill_runner, "load_config", lambda: config)
        monkeypatch.setattr(skill_runner, "should_run", lambda *_a, **_kw: False)
        personal_cache = MagicMock(
            side_effect=AssertionError("Personal cache read")
        )
        monkeypatch.setattr(skill_runner, "load_cache", personal_cache)
        executor = MagicMock(side_effect=AssertionError("held skill dispatched"))
        monkeypatch.setattr(skill_runner, "ThreadPoolExecutor", executor)

        with pytest.raises(SystemExit) as exc:
            skill_runner.main()

        assert exc.value.code == 2
        personal_cache.assert_not_called()
        executor.assert_not_called()

    def test_t22_revoked_skill_is_rechecked_before_import(self, monkeypatch):
        import skill_runner

        config = {"skills": {
            "noaa_weather": {"enabled": False, "cadence": "every_run"},
        }}
        monkeypatch.setattr(skill_runner, "load_config", lambda: config)
        importer = MagicMock(side_effect=AssertionError("revoked skill module was imported"))
        monkeypatch.setattr(skill_runner.importlib, "import_module", importer)

        assert skill_runner.run_skill("noaa_weather", skill_runner.ARTHA_DIR) == {
            "status": "disabled",
            "error": "entry is disabled",
        }
        importer.assert_not_called()

    def test_missing_skill_module_reports_not_installed(self, monkeypatch):
        import skill_runner

        config = {"skills": {"noaa_weather": {"enabled": True, "cadence": "every_run"}}}
        monkeypatch.setattr(skill_runner, "load_config", lambda: config)

        def missing(name):
            raise ModuleNotFoundError(name, name=name)

        monkeypatch.setattr(skill_runner.importlib, "import_module", missing)

        assert skill_runner._execute_skill("noaa_weather", skill_runner.ARTHA_DIR, surface="personal") == {
            "status": "not_installed",
            "error": "Skill not installed",
        }

    def test_t22_missing_skill_configuration_is_held_without_import(self, monkeypatch):
        import skill_runner

        monkeypatch.setattr(skill_runner, "load_config", lambda: {"skills": {}})
        importer = MagicMock(side_effect=AssertionError("unconfigured skill imported"))
        monkeypatch.setattr(skill_runner.importlib, "import_module", importer)

        assert skill_runner.run_skill("noaa_weather", skill_runner.ARTHA_DIR) == {
            "status": "held",
            "error": "skill configuration is unavailable",
        }
        importer.assert_not_called()

    def test_t22_denied_result_does_not_import_or_update_personal_cache(
        self, tmp_path, monkeypatch
    ):
        import skill_runner

        name = "noaa_weather"
        config = {"skills": {
            name: {"enabled": True, "cadence": "every_run", "priority": "P1"},
        }}
        cache_file = tmp_path / "personal_skills_cache.json"
        cache_file.write_text('{"kept": {"current": {"status": "ok"}}}', encoding="utf-8")
        importer = MagicMock(side_effect=AssertionError("denied skill module imported"))
        writer = MagicMock(side_effect=AssertionError("denied skill cache rewritten"))
        monkeypatch.setattr(sys, "argv", ["skill_runner.py"])
        monkeypatch.setattr(skill_runner, "_TRACE_AVAILABLE", False)
        monkeypatch.setattr(skill_runner, "load_config", lambda: config)
        monkeypatch.setattr(skill_runner, "load_cache", lambda: {})
        monkeypatch.setattr(skill_runner, "should_run", lambda *_args, **_kwargs: True)
        monkeypatch.setattr(
            skill_runner, "run_skill",
            lambda *_args, **_kwargs: {"status": "held", "error": "not admitted"},
        )
        monkeypatch.setattr(skill_runner.importlib, "import_module", importer)
        monkeypatch.setattr(skill_runner, "CACHE_FILE", cache_file)
        monkeypatch.setattr(skill_runner, "_atomic_write_json", writer)
        monkeypatch.setattr(skill_runner, "_SKILL_HEALTH_AVAILABLE", True)
        monkeypatch.setattr(skill_runner, "_write_occasion_tracker_output", lambda _cache: None)
        monkeypatch.setattr(skill_runner, "write_radar_content_cards", lambda: None)
        monkeypatch.setattr(skill_runner, "_write_skills_metrics", lambda *_args: None)

        with pytest.raises(SystemExit) as exc:
            skill_runner.main()

        assert exc.value.code == 0
        importer.assert_not_called()
        writer.assert_not_called()
        assert json.loads(cache_file.read_text(encoding="utf-8")) == {
            "kept": {"current": {"status": "ok"}}
        }

    def test_t22_admitted_result_uses_execution_metadata_for_cache(
        self, tmp_path, monkeypatch
    ):
        import skill_runner

        name = "noaa_weather"
        config = {"skills": {
            name: {"enabled": True, "cadence": "every_run", "priority": "P1"},
        }}
        reviewed = MagicMock()
        reviewed.execute.return_value = {
            "status": "ok",
            "data": {"temperature": 10},
        }
        result = skill_runner._SkillRunResult(
            reviewed.execute.return_value, compare_fields=["temperature"]
        )
        cache_file = tmp_path / "personal_skills_cache.json"
        writer = MagicMock()
        monkeypatch.setattr(sys, "argv", ["skill_runner.py"])
        monkeypatch.setattr(skill_runner, "_TRACE_AVAILABLE", False)
        monkeypatch.setattr(skill_runner, "load_config", lambda: config)
        monkeypatch.setattr(
            skill_runner, "load_cache",
            lambda: {
                name: {
                    "current": {"data": {"temperature": 9}},
                },
            },
        )
        monkeypatch.setattr(skill_runner, "should_run", lambda *_args, **_kwargs: True)
        monkeypatch.setattr(
            skill_runner, "run_skill", lambda *_args, **_kwargs: result
        )
        monkeypatch.setattr(skill_runner, "CACHE_FILE", cache_file)
        monkeypatch.setattr(skill_runner, "_atomic_write_json", writer)
        monkeypatch.setattr(skill_runner, "_SKILL_HEALTH_AVAILABLE", True)
        monkeypatch.setattr(skill_runner, "_write_occasion_tracker_output", lambda _cache: None)
        monkeypatch.setattr(skill_runner, "write_radar_content_cards", lambda: None)
        monkeypatch.setattr(skill_runner, "_write_skills_metrics", lambda *_args: None)
        importer = MagicMock(side_effect=AssertionError("metadata re-imported"))
        monkeypatch.setattr(skill_runner.importlib, "import_module", importer)

        with pytest.raises(SystemExit) as exc:
            skill_runner.main()

        assert exc.value.code == 0
        importer.assert_not_called()
        written = writer.call_args.args[1]
        assert written[name]["changed"] is True
        assert written[name]["current"] == result


# ── load_config / load_cache ────────────────────────────────────────────────

class TestLoadFunctions:
    def test_personal_cache_readers_share_the_separate_store(self, tmp_path, monkeypatch):
        import briefing_adapter
        import eval_runner
        import pr_manager

        assert briefing_adapter._SKILLS_CACHE_FILE.name == "personal_skills_cache.json"
        assert eval_runner._SKILLS_CACHE.name == "personal_skills_cache.json"

        state = tmp_path / "state"
        state.mkdir()
        (state / "personal_skills_cache.json").write_text(
            json.dumps({
                "occasion_tracker": {
                    "current": {"data": {"upcoming": []}},
                },
            }),
            encoding="utf-8",
        )
        monkeypatch.setattr(pr_manager, "_TMP_DIR", tmp_path / "tmp")
        monkeypatch.setattr(
            pr_manager, "_load_config",
            lambda: {"enhancements": {"pr_manager": True}},
        )
        monkeypatch.setattr(pr_manager, "_save_scored_moments", lambda _moments: None)
        monkeypatch.setattr(pr_manager, "_read_pr_body", lambda: "")
        monkeypatch.setattr(
            pr_manager, "write_derived_snapshot",
            lambda *_args, **_kwargs: True,
        )
        monkeypatch.setattr(pr_manager, "_stage_enabled", lambda _config: False)
        monkeypatch.setattr(
            pr_manager, "_TREND_SCAN_FILE", tmp_path / "missing_trends.json"
        )

        assert pr_manager.run_step8(
            occasions_file=tmp_path / "missing_occasions.json"
        ) == []

    def test_personal_skill_health_cli_reads_the_separate_store(
        self, tmp_path, monkeypatch, capsys
    ):
        import eval_runner

        monkeypatch.setattr(eval_runner, "_SKILLS_CACHE", tmp_path / "missing.json")
        assert eval_runner.main(["--skills"]) == 0
        assert "personal_skills_cache.json not found" in capsys.readouterr().out

    def test_load_config_missing_file(self, tmp_path, monkeypatch):
        from skill_runner import load_config
        import skill_runner

        monkeypatch.setattr(skill_runner, "SKILLS_CONFIG", tmp_path / "missing.yaml")
        result = load_config()
        assert result == {"skills": {}}

    def test_load_cache_missing_file(self, tmp_path, monkeypatch):
        from skill_runner import load_cache
        import skill_runner

        monkeypatch.setattr(skill_runner, "CACHE_FILE", tmp_path / "missing.json")
        result = load_cache()
        assert result == {}

    def test_load_cache_corrupt_json(self, tmp_path, monkeypatch):
        from skill_runner import load_cache
        import skill_runner

        bad_file = tmp_path / "bad.json"
        bad_file.write_text("not json at all")
        monkeypatch.setattr(skill_runner, "CACHE_FILE", bad_file)
        result = load_cache()
        assert result == {}

    def test_personal_cache_does_not_migrate_or_rewrite_mixed_cache(
        self, tmp_path, monkeypatch
    ):
        import skill_runner

        mixed = tmp_path / "skills_cache.json"
        personal = tmp_path / "personal_skills_cache.json"
        mixed_payload = {"kb_quality_check": {"current": {"status": "ok"}}}
        mixed.write_text(__import__("json").dumps(mixed_payload), encoding="utf-8")
        monkeypatch.setattr(skill_runner, "CACHE_FILE", personal)
        monkeypatch.setattr(skill_runner, "_CACHE_FILE_LEGACY", mixed)

        assert skill_runner.load_cache() == {}
        assert not personal.exists()
        assert json.loads(mixed.read_text(encoding="utf-8")) == mixed_payload


# ── Entrypoint guard ───────────────────────────────────────────────────────────────────────────

class TestEntrypointGuard:
    """skill_runner.py must be directly executable (the Gemini CLI ran it as a script)."""

    def test_main_block_executes_without_error(self, tmp_path, monkeypatch):
        """Running skill_runner with no enabled skills must exit 0, not NameError."""
        import subprocess
        result = subprocess.run(
            [sys.executable, str(_SCRIPTS / "skill_runner.py")],
            capture_output=True, text=True,
            env={**__import__("os").environ, "ARTHA_NO_REEXEC": "1"},
        )
        # No skills enabled = exits cleanly (0 or non-zero for P0 failures is ok,
        # but we must NOT get an uncaught ImportError or NameError)
        assert "NameError" not in result.stderr
        assert "ImportError" not in result.stderr

    def test_importlib_util_accessible_at_module_scope(self):
        """importlib.util must be a module-level import, not scoped inside run_skill().

        Gemini bug: 'import importlib.util' was inside run_skill(), creating a
        local binding that shadowed the global 'importlib' and caused
        UnboundLocalError when spec_from_file_location was called.
        """
        import skill_runner
        # If importlib.util is at module scope, skill_runner.importlib.util is accessible
        assert hasattr(skill_runner, "importlib")
        assert hasattr(skill_runner.importlib, "util")
        assert callable(getattr(skill_runner.importlib.util, "spec_from_file_location", None))
