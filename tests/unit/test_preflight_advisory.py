"""
Unit tests for Phase 2 preflight.py additions:
  - Advisory mode (--advisory flag, exit codes, JSON output)
  - check_profile_completeness() (near-empty vs populated)
  - health-check.md template seeding (only seeds when missing or unstructured)

"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

_ARTHA_ROOT  = Path(__file__).resolve().parents[2]
_SCRIPTS_DIR = _ARTHA_ROOT / "scripts"
for _p in [str(_ARTHA_ROOT), str(_SCRIPTS_DIR)]:
    if _p not in sys.path:
        sys.path.insert(0, _p)

import preflight as pf


def test_health_names_malformed_work_knowledge_paths(tmp_path):
    from preflight.passive_checks import check_private_settings

    config = tmp_path / "config"
    config.mkdir()
    profile = config / "user_profile.yaml"
    profile.write_text("private_overrides: {work_knowledge_paths: false}\n", encoding="utf-8")
    checks = check_private_settings(tmp_path)
    assert any(not check.passed and "private_overrides.work_knowledge_paths" in check.message for check in checks)
    profile.write_text("private_overrides: {work_knowledge_paths: null}\n", encoding="utf-8")
    assert not any("work_knowledge_paths" in check.message for check in check_private_settings(tmp_path))

def test_preflight_help_runs_with_legacy_windows_encoding(tmp_path):
    env = os.environ.copy()
    env["PYTHONIOENCODING"] = "cp1252"
    result = subprocess.run(
        [sys.executable, str(_SCRIPTS_DIR / "preflight.py"), "--help"],
        cwd=tmp_path,
        env=env,
        capture_output=True,
        text=True,
        encoding="cp1252",
        timeout=15,
    )

    assert result.returncode == 0, result.stderr
    assert "--first-run" in result.stdout


def test_t01_read_only_cold_process_uses_real_cli_without_bytecode(tmp_path):
    env = os.environ.copy()
    env["ARTHA_LOCAL_DIR"] = str(tmp_path / "local")
    root = tmp_path / "root"
    shutil.copytree(_SCRIPTS_DIR, root / "scripts")
    (root / "config").mkdir(parents=True)
    (root / "config" / "user_profile.yaml").write_text(
        "schema_version: 1\n", encoding="utf-8"
    )
    (root / "state").mkdir()

    result = subprocess.run(
        [
            sys.executable,
            "-B",
            "-S",
            str(root / "scripts" / "preflight.py"),
            "--read-only",
            "--json",
        ],
        cwd=tmp_path,
        env=env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=15,
    )

    assert result.returncode in {0, 1, 3}, result.stderr
    data = json.loads(result.stdout)
    assert data["mode"] == "local"
    assert data["write_authorized"] is False
    assert data["checks"]


def test_t01_passive_library_import_stays_cold(tmp_path):
    env = os.environ.copy()
    env["ARTHA_LOCAL_DIR"] = str(tmp_path / "local")
    script = (
        "import sys; "
        f"sys.path.insert(0, {str(_SCRIPTS_DIR)!r}); "
        "import preflight; "
        "preflight.run_preflight(read_only=True); "
        "assert 'preflight.integration_checks' not in sys.modules; "
        "assert 'preflight.runtime_checks' not in sys.modules"
    )

    result = subprocess.run(
        [sys.executable, "-S", "-c", script],
        cwd=tmp_path,
        env=env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=15,
    )

    assert result.returncode == 0, result.stderr


def test_t01_preflight_supports_package_import():
    import importlib

    package = importlib.import_module("scripts.preflight")

    assert callable(package.run_preflight)


def test_t01_read_only_cold_start_json_keeps_passive_contract(monkeypatch, capsys, tmp_path):
    monkeypatch.setattr(pf, "ARTHA_DIR", str(tmp_path / "missing"))
    monkeypatch.setattr(sys, "argv", ["preflight.py", "--read-only", "--json"])

    with pytest.raises(SystemExit) as exc:
        pf.main()

    assert exc.value.code == 3
    assert json.loads(capsys.readouterr().out) == {
        "pre_flight_ok": False,
        "cold_start": True,
        "mode": "local",
        "write_authorized": False,
        "checks": [],
    }


@pytest.mark.parametrize("flag", ["--fix", "--force-no-guardrails"])
def test_t01_read_only_rejects_effect_flags(flag, monkeypatch, capsys):
    monkeypatch.setattr(pf, "run_preflight", lambda **_kwargs: [])
    monkeypatch.setattr(sys, "argv", ["preflight.py", "--read-only", flag])
    monkeypatch.setattr(pf, "ARTHA_DIR", str(Path.cwd()))

    with pytest.raises(SystemExit) as exc:
        pf.main()

    assert exc.value.code == 2
    assert "cannot be combined" in capsys.readouterr().err


# ---------------------------------------------------------------------------
# check_profile_completeness
# ---------------------------------------------------------------------------

class TestCheckProfileCompleteness:
    """Profile completeness check fires on near-empty, passes silently on full."""

    def test_missing_profile_passes_silently(self, tmp_path):
        with patch.object(pf, "ARTHA_DIR", str(tmp_path)):
            result = pf.check_profile_completeness()
        assert result.passed
        assert result.severity == "P1"

    def test_near_empty_profile_fails_with_hint(self, tmp_path):
        """A 4-line skeleton (schema_version + age_recipient only) should fail."""
        config_dir = tmp_path / "config"
        config_dir.mkdir()
        profile = config_dir / "user_profile.yaml"
        profile.write_text("schema_version: '1.0'\nage_recipient: 'age1abc'\n")
        with patch.object(pf, "ARTHA_DIR", str(tmp_path)):
            result = pf.check_profile_completeness()
        assert not result.passed
        assert result.severity == "P1"
        assert "near-empty" in result.message
        assert result.fix_hint

    def test_populated_profile_passes_silently(self, tmp_path):
        """A profile with >10 keys should pass without comment."""
        config_dir = tmp_path / "config"
        config_dir.mkdir()
        profile = config_dir / "user_profile.yaml"
        # Write a profile with plenty of keys
        profile.write_text(
            "schema_version: '1.0'\n"
            "family:\n"
            "  primary_user:\n"
            "    name: Alex Example\n"
            "    nickname: Alex\n"
            "    emails:\n"
            "      gmail: alex@example.com\n"
            "location:\n"
            "  city: ''\n"
            "  state: ''\n"
            "  timezone: UTC\n"
            "household:\n"
            "  type: single\n"
            "domains:\n"
            "  finance:\n"
            "    enabled: true\n"
        )
        with patch.object(pf, "ARTHA_DIR", str(tmp_path)):
            result = pf.check_profile_completeness()
        assert result.passed
        assert "populated" in result.message

    def test_missing_required_fields_listed_in_hint(self, tmp_path):
        """Missing name/email/timezone surfaced in fix_hint."""
        config_dir = tmp_path / "config"
        config_dir.mkdir()
        profile = config_dir / "user_profile.yaml"
        profile.write_text("schema_version: '1.0'\n")
        with patch.object(pf, "ARTHA_DIR", str(tmp_path)):
            result = pf.check_profile_completeness()
        assert not result.passed
        # Required fields should be in hint
        assert "family.primary_user.name" in result.fix_hint

    def test_unreadable_yaml_fails_gracefully(self, tmp_path):
        config_dir = tmp_path / "config"
        config_dir.mkdir()
        profile = config_dir / "user_profile.yaml"
        profile.write_text(":\t: invalid yaml ]]]\n")
        with patch.object(pf, "ARTHA_DIR", str(tmp_path)):
            result = pf.check_profile_completeness()
        assert not result.passed
        assert result.severity == "P1"


# ---------------------------------------------------------------------------
# Advisory mode — format_results
# ---------------------------------------------------------------------------

class TestAdvisoryMode:
    """Advisory mode reclassifies P0 failures as non-blocking ADVISORY."""

    def _make_p0_failure(self, name: str = "test check") -> pf.CheckResult:
        return pf.CheckResult(name, "P0", False, "something failed", "run this fix")

    def _make_p0_pass(self) -> pf.CheckResult:
        return pf.CheckResult("passing check", "P0", True, "all good")

    def test_advisory_exits_0_with_p0_failure(self):
        checks = [self._make_p0_failure()]
        _, all_passed = pf.format_results(checks, advisory=True)
        assert all_passed is True

    def test_strict_exits_1_with_p0_failure(self):
        checks = [self._make_p0_failure()]
        _, all_passed = pf.format_results(checks, advisory=False)
        assert all_passed is False

    def test_advisory_output_contains_advisory_prefix(self):
        checks = [self._make_p0_failure()]
        output, _ = pf.format_results(checks, advisory=True)
        assert "ADVISORY" in output

    def test_advisory_output_contains_warning_mode_header(self):
        checks = [self._make_p0_failure()]
        output, _ = pf.format_results(checks, advisory=True)
        assert "ADVISORY MODE" in output

    def test_non_advisory_output_shows_no_go(self):
        checks = [self._make_p0_failure()]
        output, _ = pf.format_results(checks, advisory=False)
        assert "NO-GO" in output

    def test_advisory_go_when_all_pass(self):
        checks = [self._make_p0_pass()]
        output, all_passed = pf.format_results(checks, advisory=True)
        assert all_passed is True

    def test_advisory_mode_note_in_summary_when_p0_failures(self):
        checks = [self._make_p0_failure()]
        output, _ = pf.format_results(checks, advisory=True)
        assert "advisory" in output.lower()

    def test_t01_read_only_handoff_with_absent_local_directory_is_unknown_and_unchanged(
        self, tmp_path, monkeypatch
    ):
        from datetime import datetime, timezone

        import handoff
        from preflight import runtime_checks

        root = tmp_path / "workspace"
        local = tmp_path / "fake-home" / ".artha-local"
        monkeypatch.setenv("HOME", str(local.parent))
        monkeypatch.setenv("USERPROFILE", str(local.parent))
        monkeypatch.setenv("ARTHA_LOCAL_DIR", str(local))
        monkeypatch.delenv("ARTHA_CUTOVER", raising=False)
        monkeypatch.setattr(runtime_checks, "ARTHA_DIR", str(root))
        state = root / "state"
        state.mkdir(parents=True)
        (state / ".handoff.json").write_text(
            json.dumps(
                {
                    "schema_version": 1,
                    "sealed_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
                    "host": "synthetic-host-a",
                    "owner_confirmed_sync": True,
                    "files": {},
                }
            ),
            encoding="utf-8",
        )
        monkeypatch.setattr(
            handoff,
            "local_dir",
            lambda *, create=True: (
                local
                if not create
                else (_ for _ in ()).throw(
                    AssertionError("machine-local directory creation attempted")
                )
            ),
        )
        monkeypatch.setattr(
            handoff,
            "_atomic_json",
            lambda *_args, **_kwargs: (_ for _ in ()).throw(AssertionError("JSON write attempted")),
        )

        result = runtime_checks.check_light_handoff(read_only=True)

        assert not result.passed
        assert "unknown" in result.message.lower()
        assert not local.exists()

    def test_t01_read_only_library_route_does_not_call_auth_checks(
        self, monkeypatch
    ):
        prohibited = (
            "check_keyring_backend",
            "check_vault_health",
            "check_oauth_token",
            "check_token_freshness",
            "check_msgraph_token",
            "check_workiq",
            "check_ado_auth",
            "check_ha_connectivity",
            "check_work_health_kusto_auth",
        )
        for name in prohibited:
            monkeypatch.setattr(
                pf,
                name,
                lambda *_args, _name=name, **_kwargs: (
                    (_ for _ in ()).throw(
                        AssertionError(f"{_name} was called during passive health")
                    )
                ),
            )

        checks = pf.run_preflight(read_only=True, quiet=True)

        assert checks
        assert all(check.name for check in checks)
        assert pf._READ_ONLY is False

    def test_t01_explicit_writable_library_route_overrides_stale_global(
        self, monkeypatch, tmp_path
    ):
        monkeypatch.setattr(pf, "ARTHA_DIR", str(tmp_path))
        monkeypatch.setattr(pf, "_load_operational_exports", lambda: None)
        for exports in pf._CHECK_EXPORTS.values():
            for name in exports:
                monkeypatch.setitem(
                    pf.__dict__,
                    name,
                    lambda *_args, _name=name, **_kwargs: pf.CheckResult(
                        _name, "P1", True, "active"
                    ),
                )
        monkeypatch.setattr(pf, "_READ_ONLY", True)

        checks = pf.run_preflight(read_only=False, quiet=True)

        assert any(check.name == "check_oauth_token" for check in checks)
        assert pf._READ_ONLY is True

    def test_t01_main_restores_global_after_read_only_system_exit(
        self, monkeypatch, tmp_path
    ):
        monkeypatch.setattr(pf, "ARTHA_DIR", str(tmp_path / "missing"))
        monkeypatch.setattr(pf, "_READ_ONLY", False)
        monkeypatch.setattr(sys, "argv", ["preflight.py", "--read-only", "--json"])

        with pytest.raises(SystemExit):
            pf.main()

        assert pf._READ_ONLY is False

    def test_t01_request_local_mode_survives_concurrent_call(self, monkeypatch, tmp_path):
        from concurrent.futures import ThreadPoolExecutor
        import threading

        from preflight.passive_checks import run_passive_checks

        root = tmp_path / "root"
        (root / "config").mkdir(parents=True)
        (root / "config" / "user_profile.yaml").write_text("schema_version: 1\n")
        (root / "state").mkdir()
        entered = threading.Barrier(2)

        monkeypatch.setattr(pf, "ARTHA_DIR", str(root))
        monkeypatch.setattr(pf, "_load_operational_exports", lambda: None)
        for exports in pf._CHECK_EXPORTS.values():
            for name in exports:
                monkeypatch.setitem(
                    pf.__dict__,
                    name,
                    lambda *_args, **_kwargs: pf.CheckResult(
                        "active", "P1", True, "active"
                    ),
                )

        def active_keyring(*_args, **_kwargs):
            entered.wait()
            return pf.CheckResult("active", "P0", True, "active")

        monkeypatch.setitem(pf.__dict__, "check_keyring_backend", active_keyring)

        def passive(*args, **kwargs):
            entered.wait()
            return run_passive_checks(*args, **kwargs)

        monkeypatch.setattr("preflight.passive_checks.run_passive_checks", passive)

        with ThreadPoolExecutor(max_workers=2) as pool:
            passive_result = pool.submit(pf.run_preflight, read_only=True, quiet=True)
            active_result = pool.submit(pf.run_preflight, read_only=False, quiet=True)
            passive_checks = passive_result.result()
            active_checks = active_result.result()

        assert any(check.name == "local State" for check in passive_checks)
        assert any(check.name == "active" for check in active_checks)
        assert pf._READ_ONLY is False


# ---------------------------------------------------------------------------
# Advisory mode — JSON output
# ---------------------------------------------------------------------------

class TestAdvisoryJsonOutput:
    """JSON output includes advisory_mode and degradation_list."""

    @pytest.mark.parametrize(
        ("checks", "extra_args", "expected"),
        [
            (
                [
                    pf.CheckResult("gate", "P0", True, "ok"),
                    pf.CheckResult(
                        "Light-mode handoff",
                        "P1",
                        True,
                        "verified",
                        status="verified",
                    ),
                ],
                ["--handoff-check"],
                True,
            ),
            (
                [
                    pf.CheckResult("gate", "P0", True, "ok"),
                    pf.CheckResult("Light-mode handoff", "P1", True, "verified", status="verified"),
                ],
                ["--handoff-check", "--session-id", "cli-claim"],
                True,
            ),
            (
                [
                    pf.CheckResult("gate", "P0", True, "ok"),
                    pf.CheckResult(
                        "Light-mode handoff",
                        "P1",
                        True,
                        "not required",
                        status="not_applicable",
                    ),
                ],
                ["--handoff-check"],
                True,
            ),
            ([pf.CheckResult("gate", "P0", False, "blocked")], [], False),
            ([pf.CheckResult("gate", "P0", False, "blocked")], ["--advisory"], False),
            (
                [pf.CheckResult("Light-mode handoff", "P1", False, "unresolved")],
                ["--handoff-check"],
                False,
            ),
        ],
    )
    def test_t01_write_authorized_requires_unblocked_strict_writable_run(
        self, checks, extra_args, expected, monkeypatch, capsys, tmp_path
    ):
        (tmp_path / "config").mkdir()
        (tmp_path / "config" / "user_profile.yaml").write_text(
            "schema_version: '1.0'\n", encoding="utf-8"
        )
        monkeypatch.setattr(pf, "ARTHA_DIR", str(tmp_path))
        monkeypatch.delenv("ARTHA_HOOK_SESSION_ID", raising=False)
        monkeypatch.setattr(pf, "run_preflight", lambda **_kwargs: checks)
        monkeypatch.setattr(pf, "_load_operational_exports", lambda: None)
        monkeypatch.setitem(
            pf.__dict__, "_clear_stale_pipeline_checkpoint", lambda: None
        )
        monkeypatch.setitem(pf.__dict__, "_compact_health_check", lambda: None)
        monkeypatch.setitem(pf.__dict__, "_write_device_context", lambda: None)
        monkeypatch.setattr(
            sys, "argv", ["preflight.py", "--json", *extra_args]
        )

        with pytest.raises(SystemExit):
            pf.main()

        assert json.loads(capsys.readouterr().out)["write_authorized"] is expected

    def test_t01_default_invocation_without_handoff_check_denies_write(
        self, monkeypatch, capsys, tmp_path
    ):
        (tmp_path / "config").mkdir()
        (tmp_path / "config" / "user_profile.yaml").write_text(
            "schema_version: '1.0'\n", encoding="utf-8"
        )
        monkeypatch.setattr(pf, "ARTHA_DIR", str(tmp_path))
        monkeypatch.setattr(
            pf,
            "run_preflight",
            lambda **_kwargs: [pf.CheckResult("gate", "P0", True, "ok")],
        )
        monkeypatch.setattr(pf, "_load_operational_exports", lambda: None)
        monkeypatch.setitem(
            pf.__dict__, "_clear_stale_pipeline_checkpoint", lambda: None
        )
        monkeypatch.setitem(pf.__dict__, "_compact_health_check", lambda: None)
        monkeypatch.setitem(pf.__dict__, "_write_device_context", lambda: None)
        monkeypatch.setattr(sys, "argv", ["preflight.py", "--json"])

        with pytest.raises(SystemExit):
            pf.main()

        assert json.loads(capsys.readouterr().out)["write_authorized"] is False

    def test_t01_cold_start_never_authorizes_writes(
        self, monkeypatch, capsys, tmp_path
    ):
        monkeypatch.setattr(pf, "ARTHA_DIR", str(tmp_path / "missing"))
        monkeypatch.setattr(sys, "argv", ["preflight.py", "--json"])

        with pytest.raises(SystemExit):
            pf.main()

        assert json.loads(capsys.readouterr().out)["write_authorized"] is False

    def _run_main_json_advisory(self, tmp_path, monkeypatch):
        """Run main() with --json --advisory and capture stdout."""
        import io
        from contextlib import ExitStack, redirect_stdout

        config_dir = tmp_path / "config"
        config_dir.mkdir()
        # Minimal valid profile
        (config_dir / "user_profile.yaml").write_text(
            "schema_version: '1.0'\n"
            "family:\n  primary_user:\n    name: Alex Example\n    emails:\n      gmail: alex@example.com\n"
            "location:\n  timezone: UTC\n"
        )
        monkeypatch.chdir(tmp_path)

        _ok = lambda name, pri="P1": pf.CheckResult(name, pri, True, "ok")  # noqa: E731
        patches = [
            patch.object(pf, "ARTHA_DIR", str(tmp_path)),
            patch.object(pf, "STATE_DIR",  str(tmp_path / "state")),
            patch.object(pf, "TOKEN_DIR",  str(tmp_path / ".tokens")),
            patch.object(pf, "SCRIPTS_DIR", str(tmp_path / "scripts")),
            patch("preflight.check_keyring_backend",   return_value=_ok("keyring backend", "P0")),
            patch("preflight.check_vault_health",
                  return_value=pf.CheckResult("vault.py health", "P0", False, "age missing")),
            patch("preflight.check_vault_lock",        return_value=_ok("vault lock state", "P0")),
            patch("preflight.check_oauth_token",       return_value=_ok("OAuth token", "P0")),
            patch("preflight.check_pii_guard",         return_value=_ok("pii_guard.py test", "P0")),
            patch("preflight.check_state_directory",   return_value=_ok("state directory", "P0")),
            patch("preflight.check_state_templates",   return_value=_ok("state templates")),
            patch("preflight.check_token_freshness",   return_value=_ok("token freshness")),
            patch("preflight.check_open_items",        return_value=_ok("open_items.md")),
            patch("preflight.check_briefings_directory", return_value=_ok("briefings directory")),
            patch("preflight.check_msgraph_token",     return_value=_ok("Microsoft Graph token")),
            patch("preflight.check_workiq",
                  return_value=pf.CheckResult("WorkIQ Calendar", "P1", True, "skipped")),
            patch("preflight.check_dep_freshness",     return_value=_ok("venv dependencies")),
            patch("preflight.check_profile_completeness",
                  return_value=_ok("user_profile completeness")),
            patch("sys.argv", ["preflight.py", "--json", "--advisory"]),
        ]

        buf = io.StringIO()
        with ExitStack() as stack:
            for p in patches:
                stack.enter_context(p)
            with pytest.raises(SystemExit) as exc_info:
                with redirect_stdout(buf):
                    pf.main()

        return exc_info.value.code, buf.getvalue()

    def test_advisory_json_exits_zero_with_p0_failure(self, tmp_path, monkeypatch):
        code, output = self._run_main_json_advisory(tmp_path, monkeypatch)
        assert code == 0

    def test_advisory_json_contains_advisory_mode_true(self, tmp_path, monkeypatch):
        _, output = self._run_main_json_advisory(tmp_path, monkeypatch)
        data = json.loads(output)
        assert data["advisory_mode"] is True

    def test_advisory_json_contains_degradation_list(self, tmp_path, monkeypatch):
        _, output = self._run_main_json_advisory(tmp_path, monkeypatch)
        data = json.loads(output)
        assert "degradation_list" in data
        assert isinstance(data["degradation_list"], list)
        # vault.py health failed → should appear in degradation_list
        assert "vault.py health" in data["degradation_list"]


# ---------------------------------------------------------------------------
# Health-check.md template seeding
# ---------------------------------------------------------------------------

class TestHealthCheckTemplateSeeding:
    """check_state_templates respects special health-check.md seeding logic."""

    def _make_templates_dir(self, tmp_path) -> Path:
        (tmp_path / "state").mkdir(exist_ok=True)
        templates = tmp_path / "templates" / "state"
        templates.mkdir(parents=True)
        # Create health-check.md template
        (templates / "health-check.md").write_text(
            "---\nschema_version: '1.1'\nlast_catch_up: never\ncatch_up_count: 0\n---\n"
        )
        return templates

    def test_seeds_health_check_when_absent(self, tmp_path):
        """Template is copied when state/health-check.md doesn't exist."""
        self._make_templates_dir(tmp_path)
        state_dir = tmp_path / "state"
        with patch.object(pf, "STATE_DIR", str(state_dir)):
            result = pf.check_state_templates(auto_fix=True)
        assert "health-check.md" in result.message or result.passed
        assert (state_dir / "health-check.md").exists()

    def test_does_not_overwrite_structured_health_check(self, tmp_path):
        """Existing health-check.md with last_catch_up: field is NOT overwritten."""
        self._make_templates_dir(tmp_path)
        state_dir = tmp_path / "state"
        # Create a "real" health-check with existing catch-up data
        existing_content = (
            "---\nschema_version: '1.1'\nlast_catch_up: 2026-03-14T22:00:00Z\n"
            "catch_up_count: 5\n---\n## History\n- Run 1\n"
        )
        (state_dir / "health-check.md").write_text(existing_content)
        with patch.object(pf, "STATE_DIR", str(state_dir)):
            pf.check_state_templates(auto_fix=True)
        # Original content should be preserved
        assert (state_dir / "health-check.md").read_text() == existing_content


# ---------------------------------------------------------------------------
# check_vault_health — exit code 2 (soft warning) is P1, not P0
# ---------------------------------------------------------------------------

class TestVaultHealthExitCodes:
    """Verify preflight maps vault.py exit codes to correct severity."""

    def test_vault_health_exit2_is_p1_not_p0(self, tmp_path):
        """vault.py health exit 2 (soft warnings) must produce a P1 result, not a P0 block."""
        mock_proc = MagicMock()
        mock_proc.returncode = 2
        mock_proc.stdout = "⚠  Backup files: 3 orphaned .bak file(s) — run: python3 scripts/vault.py encrypt\nvault.py health: OK (warnings present)"
        mock_proc.stderr = ""
        with patch.object(pf, "ARTHA_DIR", str(tmp_path)), \
             patch("subprocess.run", return_value=mock_proc):
            result = pf.check_vault_health()
        assert result.severity == "P1", "exit 2 must be P1, not P0"
        assert not result.passed
        assert "python3 scripts/vault.py encrypt" in (result.fix_hint or "")

    def test_vault_health_exit1_is_p0(self, tmp_path):
        """vault.py health exit 1 (hard failure) must produce a P0 block."""
        mock_proc = MagicMock()
        mock_proc.returncode = 1
        mock_proc.stdout = "✗  age binary not found\nvault.py health: FAILED"
        mock_proc.stderr = ""
        with patch.object(pf, "ARTHA_DIR", str(tmp_path)), \
             patch("subprocess.run", return_value=mock_proc):
            result = pf.check_vault_health()
        assert result.severity == "P0"
        assert not result.passed

    def test_vault_key_mismatch_is_p0_blocking(self, tmp_path):
        mock_proc = MagicMock(returncode=1, stdout="Native key pair: ✗ mismatch\nvault.py health: FAILED", stderr="")
        with patch.object(pf, "ARTHA_DIR", str(tmp_path)), patch("subprocess.run", return_value=mock_proc):
            result = pf.check_vault_health()
        assert result.severity == "P0" and not result.passed
        assert "mismatch" in result.message

    def test_vault_health_exit0_is_p0_pass(self, tmp_path):
        """vault.py health exit 0 (fully healthy) must produce a P0 pass."""
        mock_proc = MagicMock()
        mock_proc.returncode = 0
        mock_proc.stdout = "vault.py health: OK"
        mock_proc.stderr = ""
        with patch.object(pf, "ARTHA_DIR", str(tmp_path)), \
             patch("subprocess.run", return_value=mock_proc):
            result = pf.check_vault_health()
        assert result.severity == "P0"
        assert result.passed


# ---------------------------------------------------------------------------
# check_vault_lock — stale locks are auto-cleared without --fix
# ---------------------------------------------------------------------------

class TestVaultLockAutoClean:
    """Stale locks are cleared unconditionally; active locks require --fix."""

    def _write_lock(self, path: Path, pid: int = 0, age_seconds: int = 0) -> None:
        import json, time
        past_ts = time.time() - age_seconds
        path.write_text(json.dumps({"pid": pid, "ts": past_ts}))
        # Backdate the file's mtime so os.path.getmtime() matches the JSON ts
        os.utime(path, (past_ts, past_ts))

    def test_stale_lock_by_age_auto_cleared_no_fix_flag(self, tmp_path):
        """A lock older than 30m is removed unconditionally (auto_fix=False)."""
        lock_path = tmp_path / ".artha-decrypted"
        self._write_lock(lock_path, pid=0, age_seconds=3600)  # 60m old
        with patch.object(pf, "LOCK_FILE", str(lock_path)):
            result = pf.check_vault_lock(auto_fix=False)
        assert result.passed, "stale lock should auto-clear even without --fix"
        assert result.auto_fixed
        assert not lock_path.exists()

    def test_stale_lock_by_dead_pid_auto_cleared(self, tmp_path):
        """A lock held by a dead PID is removed unconditionally."""
        lock_path = tmp_path / ".artha-decrypted"
        self._write_lock(lock_path, pid=999999999, age_seconds=10)  # recent but dead pid
        with patch.object(pf, "LOCK_FILE", str(lock_path)):
            result = pf.check_vault_lock(auto_fix=False)
        assert result.passed
        assert result.auto_fixed
        assert not lock_path.exists()

    def test_no_lock_file_passes(self, tmp_path):
        """No lock file → immediate P0 pass."""
        lock_path = tmp_path / ".artha-decrypted"
        with patch.object(pf, "LOCK_FILE", str(lock_path)):
            result = pf.check_vault_lock()
        assert result.passed
        assert result.severity == "P0"
