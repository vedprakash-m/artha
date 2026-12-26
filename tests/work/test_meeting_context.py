"""
Tests for _program_meeting_context() and _PROGRAM_MEETING_KEYWORDS in work/meetings.py.

Validates keyword matching, program context extraction, and edge cases.
"""
from __future__ import annotations

import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "scripts"))

from work.meetings import _program_meeting_context, _PROGRAM_MEETING_KEYWORDS

# ---------------------------------------------------------------------------
# Fixture: program-structure.md with workstream metrics
# ---------------------------------------------------------------------------

_PROGRAM_BODY = """\
---
title: Example Program Structure
---

## Signal Summary

Overall Program Risk Posture: 🟡 MEDIUM

### WS1 — Library Catalogue

| ID | Metric Name | Current Value | Target | Signal | Source |
|----|-------------|---------------|--------|--------|--------|
| M01 | Indexed Branches | **14 branches** | 18 | 🟢 | Kusto |
| M05 | Returns Sorting P90 | **8 hrs** | 6 hrs | 🔴 | Kusto |

### WS3 — Bicycle Rental

| ID | Metric Name | Current Value | Target | Signal | Source |
|----|-------------|---------------|--------|--------|--------|
| M10 | Inspection % | **40%** | 80% | 🔴 | Manual |
"""


class TestProgramKeywords:
    def test_keywords_are_lowercase(self):
        for kw in _PROGRAM_MEETING_KEYWORDS:
            assert kw == kw.lower(), f"Keyword {kw!r} should be lowercase"

    def test_core_keywords_present(self):
        assert "program" in _PROGRAM_MEETING_KEYWORDS
        assert "workstream" in _PROGRAM_MEETING_KEYWORDS
        assert "delivery" in _PROGRAM_MEETING_KEYWORDS


class TestProgramMeetingContext:
    @pytest.fixture(autouse=True)
    def work_dir(self, tmp_path, monkeypatch, work_config_dir):
        import work.meetings as mod
        self._state_dir = tmp_path / "state" / "work"
        self._state_dir.mkdir(parents=True)
        monkeypatch.setattr(mod, "_WORK_STATE_DIR", self._state_dir)
        self._config_dir = work_config_dir

    def _write_program(self, content=_PROGRAM_BODY, filename="program-structure.md"):
        (self._state_dir / filename).write_text(
            content, encoding="utf-8"
        )

    def test_matching_title(self):
        self._write_program()
        result = _program_meeting_context("Program Weekly Standup")
        assert len(result) > 0
        assert any("Program Risk" in line for line in result)

    def test_case_insensitive(self):
        self._write_program()
        result = _program_meeting_context("program weekly standup")
        assert len(result) > 0

    def test_non_matching_title(self):
        self._write_program()
        result = _program_meeting_context("Budget Review Q2")
        assert result == []

    def test_missing_file(self):
        result = _program_meeting_context("Program Weekly")
        assert result == []

    def test_workstream_keyword(self):
        self._write_program()
        result = _program_meeting_context("Workstream Status Review")
        assert len(result) > 0

    def test_delivery_keyword(self):
        self._write_program()
        result = _program_meeting_context("Delivery Deep Dive")
        assert len(result) > 0

    def test_max_six_lines(self):
        self._write_program()
        result = _program_meeting_context("Program Library Catalogue Review")
        assert len(result) <= 6

    def test_includes_risk_posture(self):
        self._write_program()
        result = _program_meeting_context("Program Monthly Leadership")
        risk_lines = [l for l in result if "Risk" in l]
        assert len(risk_lines) >= 1

    def test_workstream_metric_keyword(self):
        self._write_program()
        result = _program_meeting_context("Bicycle Rental Status")
        assert result == []
        result = _program_meeting_context("Program Bicycle Rental Status")
        assert len(result) > 0
        assert any("Inspection %" in line for line in result)

    def test_empty_body(self):
        (self._state_dir / "program-structure.md").write_text(
            "---\ntitle: empty\n---\n", encoding="utf-8"
        )
        result = _program_meeting_context("Program Review")
        # Should not crash, may return empty or just risk line
        assert isinstance(result, list)

    def test_synthetic_profile_supplies_keywords_filename_and_label(self):
        (self._config_dir / "user_profile.yaml").write_text(
            "private_overrides:\n"
            "  work_program_meeting_keywords: [example library, example bicycles]\n"
            "  program_structure_stem: example-program-structure\n"
            "  work_program_label: Example\n", encoding="utf-8")
        self._write_program(filename="example-program-structure.md")
        assert _program_meeting_context("Program Weekly") == []
        assert any("Example Program Risk" in line for line in
                   _program_meeting_context("EXAMPLE LIBRARY Catalogue Review"))
        assert any("Inspection %" in line for line in
                   _program_meeting_context("Example Bicycles Bicycle Rental"))

    def test_empty_synthetic_settings_use_general_defaults(self):
        (self._config_dir / "user_profile.yaml").write_text(
            "private_overrides:\n"
            "  work_program_meeting_keywords: []\n"
            "  program_structure_stem: ''\n"
            "  work_program_label: ''\n", encoding="utf-8")
        self._write_program()
        assert any("Program Risk" in line for line in _program_meeting_context("Program Weekly"))
