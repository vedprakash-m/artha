"""tests/work/test_work_health.py — Focused tests for scripts/work/health.py

T3-21..26 per pay-debt.md §7.6
"""
from __future__ import annotations

import sys
from datetime import datetime, timezone
from pathlib import Path

import pytest
import yaml

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "scripts"))

import work.health
import work.helpers
from work.health import (
    _assess_provider_tier,
    _seniority_tier,
    _build_degraded_mode_report,
    cmd_health,
)


def _write_state(state_dir: Path, name: str, fm: dict, body: str = "") -> Path:
    p = state_dir / name
    content = "---\n" + yaml.dump(fm, default_flow_style=False) + "---\n\n" + body
    p.write_text(content, encoding="utf-8")
    return p


@pytest.fixture()
def work_dir(tmp_path):
    d = tmp_path / "work"
    d.mkdir()
    work.health._WORK_STATE_DIR = d
    work.helpers._WORK_STATE_DIR = d
    return d


# ---------------------------------------------------------------------------
# T3-21: _assess_provider_tier — returns string tier label
# _assess_provider_tier(graph_ok, ado_ok, workiq_ok, background_agent_ok) -> str
# ---------------------------------------------------------------------------

class TestAssessProviderTier:
    def test_all_connected(self):
        tier = _assess_provider_tier(True, True, True, True)
        assert isinstance(tier, str)
        assert len(tier) > 0

    def test_only_graph(self):
        tier = _assess_provider_tier(True, False, False, False)
        assert isinstance(tier, str)
        assert len(tier) > 0

    def test_none_connected(self):
        tier = _assess_provider_tier(False, False, False, False)
        assert isinstance(tier, str)
        assert len(tier) > 0

    def test_partial_connections(self):
        tier = _assess_provider_tier(True, True, False, False)
        assert isinstance(tier, str)
        assert len(tier) > 0


# ---------------------------------------------------------------------------
# T3-22: _seniority_tier keyword matching — returns (int, str) tuple
# ---------------------------------------------------------------------------

class TestSeniorityTier:
    def test_exec_keywords(self):
        for title in ("Director of Nursing", "VP Finance", "Engineering Director"):
            result = _seniority_tier(title)
            assert isinstance(result, tuple)
            rank, label = result
            assert isinstance(rank, int)
            assert isinstance(label, str)

    def test_senior_keywords(self):
        for title in ("Senior Accountant", "Lead Teacher", "Lead Engineer"):
            result = _seniority_tier(title)
            assert isinstance(result, tuple)

    def test_ic_keywords(self):
        for title in ("Staff Nurse", "Classroom Teacher", "Engineer", "Accountant"):
            result = _seniority_tier(title)
            assert isinstance(result, tuple)

    def test_empty_string(self):
        result = _seniority_tier("")
        assert isinstance(result, tuple)
        assert len(result) == 2


# ---------------------------------------------------------------------------
# T3-23: _build_degraded_mode_report formatting
# _build_degraded_mode_report(tier, graph_ok, ado_ok, workiq_ok) -> list[str]
# ---------------------------------------------------------------------------

def test_build_degraded_mode_report_structure():
    report = _build_degraded_mode_report("standard", False, False, False)
    assert isinstance(report, list)
    assert len(report) > 0
    assert all(isinstance(line, str) for line in report)


def test_build_degraded_mode_report_empty():
    report = _build_degraded_mode_report("standard", True, True, True)
    assert isinstance(report, list)


# ---------------------------------------------------------------------------
# T3-24: cmd_health output with degraded state (no state files)
# ---------------------------------------------------------------------------

def test_cmd_health_no_state(work_dir):
    out = cmd_health()
    assert isinstance(out, str)
    assert len(out) > 0
    # Should contain health heading
    assert any(kw in out.lower() for kw in ("health", "benefit", "coverage", "work health"))


def test_cmd_health_with_benefits_state(work_dir):
    fm = {
        "last_updated": datetime.now(timezone.utc).isoformat(),
        "employer": "Example Corp",
        "medical_plan": "Plan A",
        "dental_plan": "Plan B",
        "vision_plan": "Plan C",
    }
    _write_state(work_dir, "benefits.md", fm, body="# Benefits Overview\nSee plan comparison.\n")
    out = cmd_health()
    assert isinstance(out, str)
    assert len(out) > 0


# ---------------------------------------------------------------------------
# T3-25: cmd_health returns string (never raises)
# ---------------------------------------------------------------------------

def test_cmd_health_never_raises(work_dir):
    # Even with partial corrupt state, must not raise
    corrupt = work_dir / "benefits.md"
    corrupt.write_text("this is not yaml frontmatter at all\njust random text", encoding="utf-8")
    try:
        out = cmd_health()
        assert isinstance(out, str)
    except Exception as exc:
        pytest.fail(f"cmd_health raised unexpectedly: {exc}")


# ---------------------------------------------------------------------------
# T3-26: coverage_summary state integration
# ---------------------------------------------------------------------------

def test_cmd_health_with_coverage(work_dir):
    fm = {
        "last_updated": datetime.now(timezone.utc).isoformat(),
        "plan_type": "PLAN-X",
        "deductible_individual": 100,
        "deductible_met": 25,
        "out_of_pocket_max": 500,
        "out_of_pocket_met": 25,
    }
    _write_state(
        work_dir,
        "coverage_summary.md",
        fm,
        body="## Coverage Details\nIn-network deductible: $100.\n",
    )
    out = cmd_health()
    assert isinstance(out, str)
    assert len(out) > 0


# ---------------------------------------------------------------------------
# Phase 4/5 merged cases (provider tier, degraded mode, exec signals, prompt linter)
# ---------------------------------------------------------------------------

class TestAssessProviderTierExact:
    def test_enhanced_tier(self):
        assert _assess_provider_tier(True, True, True, True) == "Enhanced"

    def test_configured_enhanced_tier(self, work_config_dir):
        (work_config_dir / "user_profile.yaml").write_text(
            "private_overrides:\n  work_enhanced_provider_tier: Example Enhanced\n", encoding="utf-8")
        assert _assess_provider_tier(True, True, True, True) == "Example Enhanced"

    def test_enterprise_tier_ado_only(self):
        assert _assess_provider_tier(True, True, False, False) == "Enterprise"

    def test_enterprise_tier_background_agent_only(self):
        assert _assess_provider_tier(True, False, False, True) == "Enterprise"

    def test_core_m365_tier(self):
        assert _assess_provider_tier(True, False, False, False) == "Core M365"

    def test_offline_tier(self):
        assert "Offline" in _assess_provider_tier(False, False, False, False)

    def test_workiq_alone_not_enhanced(self):
        assert _assess_provider_tier(True, True, True, False) == "Enterprise"


class TestBuildDegradedModeReportDetailed:
    def test_contains_provider_coverage_header(self):
        joined = "\n".join(_build_degraded_mode_report("Core M365", True, False, False))
        assert "Provider coverage:" in joined

    def test_degraded_graph_shows_warnings(self):
        joined = "\n".join(_build_degraded_mode_report("Offline — no providers available", False, False, False))
        assert "DEGRADED" in joined and "/work" in joined

    def test_healthy_graph_shows_checkmarks(self):
        joined = "\n".join(_build_degraded_mode_report("Enhanced", True, True, True))
        assert "✅" in joined and "full briefing available" in joined

    def test_ado_degraded_and_workiq_message(self):
        joined = "\n".join(_build_degraded_mode_report("Core M365", True, False, False))
        assert "/work sprint" in joined and "DEGRADED" in joined and "WorkIQ" in joined


class TestHealthProviderCoverage:
    def test_provider_coverage_and_active_tier_in_health_output(self, work_dir: Path):
        out = cmd_health()
        assert "Provider coverage:" in out
        assert "Active tier:" in out


class TestExtractExecVisibilitySignals:
    def test_no_people_no_comms_returns_empty(self):
        from work.health import _extract_exec_visibility_signals
        assert _extract_exec_visibility_signals("", "") == []

    def test_known_director_in_comms_produces_signal(self):
        from work.health import _extract_exec_visibility_signals
        people_body = "### Alex Example\ntier: Director\n"
        comms_body = "| alex example | Re: Q2 Budget Review | 2026-03-25 |\n"
        result = _extract_exec_visibility_signals(comms_body, people_body)
        assert len(result) >= 1
        assert "Alex Example" in result[0] or "Q2 Budget" in result[0]

    def test_exec_keyword_in_line_triggers_signal(self):
        from work.health import _extract_exec_visibility_signals
        comms_body = "| VP Robin Example | Strategic alignment meeting | 2026-03-25 |\n"
        assert len(_extract_exec_visibility_signals(comms_body, "")) >= 1

    def test_ic_in_comms_no_signal(self):
        from work.health import _extract_exec_visibility_signals
        people_body = "### Sam Example\ntier: IC\n"
        comms_body = "| sam example | Regular standup | 2026-03-25 |\n"
        assert _extract_exec_visibility_signals(comms_body, people_body) == []


# ---------------------------------------------------------------------------
# State integrity, refresh blockers, diagnostics labels
# ---------------------------------------------------------------------------

class TestStateIntegrity:
    def test_clean_state_has_no_issues(self, work_dir):
        _write_state(work_dir, "work-comms.md", {"domain": "work-comms"})
        assert work.health._find_integrity_issues(work_dir) == []

    def test_doubled_carriage_returns_are_reported(self, work_dir):
        (work_dir / "work-comms.md").write_bytes(b"---\r\r\ndomain: work-comms\r\r\n---\r\r\nbody\r\r\n")
        issues = work.health._find_integrity_issues(work_dir)
        assert any("doubled carriage returns" in i for i in issues)

    def test_missing_and_invalid_frontmatter_are_reported(self, work_dir):
        (work_dir / "a.md").write_text("no frontmatter\n", encoding="utf-8")
        (work_dir / "b.md").write_text("---\ndomain: [unclosed\n---\nbody\n", encoding="utf-8")
        (work_dir / "c.md").write_text("---\njust a string\n---\nbody\n", encoding="utf-8")
        issues = work.health._find_integrity_issues(work_dir)
        assert any(i.startswith("a.md") and "missing frontmatter" in i for i in issues)
        assert any(i.startswith("b.md") and "not valid YAML" in i for i in issues)
        assert any(i.startswith("c.md") and "not a mapping" in i for i in issues)

    def test_missing_directory_has_no_issues(self, tmp_path):
        assert work.health._find_integrity_issues(tmp_path / "absent") == []


class TestRefreshBlockers:
    def test_missing_credential_names_the_fix(self):
        blockers = work.health._refresh_blockers(False, True)
        assert len(blockers) == 1
        assert "setup_msgraph_oauth.py --work" in blockers[0]

    def test_incomplete_bootstrap_is_reported(self):
        blockers = work.health._refresh_blockers(True, False)
        assert blockers == ["Work bootstrap not completed — run: work bootstrap"]

    def test_unknown_bootstrap_state_is_not_a_blocker(self):
        assert work.health._refresh_blockers(True, None) == []


class TestPlatformSkipDiagnostics:
    def _sentinel(self, directory: Path, name: str) -> None:
        directory.mkdir(parents=True, exist_ok=True)
        (directory / f"{name}_platform_skipped.json").write_text(
            '{"connector": "%s", "skipped_on_platform": "windows", "run_on": ["darwin"],'
            ' "skipped_at": "2026-11-20T00:00:00Z"}' % name,
            encoding="utf-8",
        )

    def test_label_names_skip_platform_and_ignores_unconfigured_connectors(self, work_dir, tmp_path, monkeypatch):
        repo = tmp_path / "repo"
        (repo / "config").mkdir(parents=True)
        (repo / "config" / "connectors.yaml").write_text(
            "connectors:\n  imessage_local:\n    enabled: true\n", encoding="utf-8")
        self._sentinel(repo / "state" / "connectors", "imessage_local")
        self._sentinel(repo / "state" / "connectors", "mac_only")
        monkeypatch.setattr(work.health, "_REPO_ROOT", repo)
        monkeypatch.setattr(work.health, "_CONFIG_DIR", repo / "config")
        out = cmd_health()
        assert "imessage_local: skipped on windows — runs on: darwin" in out
        assert "mac_only" not in out
        assert "darwin-only connector" not in out


class TestOrphanScan:
    def test_file_read_by_code_is_not_an_orphan(self, work_dir, monkeypatch):
        _write_state(work_dir, "consumed-file.md", {"domain": "consumed-file"})
        _write_state(work_dir, "unused-file.md", {"domain": "unused-file"})
        monkeypatch.setattr(work.health, "_consumer_source_text", lambda: "reads state/work/consumed-file.md")
        out = cmd_health()
        assert "unused-file.md" in out
        assert "consumed-file.md" not in out



class TestPreflightWorkIntegrity:
    def test_reports_integrity_issue_with_fix_hint(self, tmp_path):
        from preflight.work_privacy_checks import check_work_state_integrity
        (tmp_path / "work-comms.md").write_text("no frontmatter\n", encoding="utf-8")
        result = check_work_state_integrity(state_dir=tmp_path)
        assert not result.passed
        assert "missing frontmatter" in result.message
        assert "work_reader.py --command health" in result.fix_hint

    def test_clean_state_passes(self, tmp_path):
        from preflight.work_privacy_checks import check_work_state_integrity
        _write_state(tmp_path, "work-comms.md", {"domain": "work-comms"})
        assert check_work_state_integrity(state_dir=tmp_path).passed
