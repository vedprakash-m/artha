"""
Tests for _program_health_oneliner() in work/briefing.py.

Verifies that the function correctly parses program-structure.md
and emits the expected one-liner format.
"""
from __future__ import annotations

import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "scripts"))

from work.briefing import _program_health_oneliner

# ---------------------------------------------------------------------------
# Fixture: minimal program-structure.md body
# ---------------------------------------------------------------------------

_PROGRAM_BODY_MEDIUM = """\
---
title: Example Program Structure
---

## Signal Summary

| Signal | Count | % |
|--------|-------|---|
| 🔴 Red | 14 | 18% |
| 🟡 Yellow | 48 | 63% |
| 🟢 Green | 14 | 18% |

Overall Program Risk Posture: 🟡 MEDIUM
"""

_PROGRAM_BODY_HIGH = """\
---
title: Example Program Structure
---

## Signal Summary

| Signal | Count | % |
|--------|-------|---|
| 🔴 Red | 30 | 40% |
| 🟡 Yellow | 20 | 27% |
| 🟢 Green | 24 | 32% |

Overall Program Risk Posture: 🔴 HIGH
"""

_PROGRAM_BODY_NO_SIGNALS = """\
---
title: Example Program Structure
---

## Overview
This document has no signal summary table.

Overall Program Risk Posture: 🟢 LOW
"""


class TestProgramHealthOneliner:
    """Test _program_health_oneliner with filesystem fixtures."""

    @pytest.fixture(autouse=True)
    def work_dir(self, tmp_path, monkeypatch):
        import work.briefing as mod
        self._state_dir = tmp_path / "state" / "work"
        self._state_dir.mkdir(parents=True)
        monkeypatch.setattr(mod, "_WORK_STATE_DIR", self._state_dir)

    def _write_program(self, content):
        (self._state_dir / "program-structure.md").write_text(
            content, encoding="utf-8"
        )

    def test_medium_risk(self):
        self._write_program(_PROGRAM_BODY_MEDIUM)
        result = _program_health_oneliner()
        assert "MEDIUM" in result
        assert "R:14" in result
        assert "Y:48" in result
        assert "G:14" in result

    def test_high_risk(self):
        self._write_program(_PROGRAM_BODY_HIGH)
        result = _program_health_oneliner()
        assert "HIGH" in result
        assert "R:30" in result
        assert "G:24" in result

    def test_missing_file_returns_empty(self):
        result = _program_health_oneliner()
        assert result == ""

    def test_no_signal_counts(self):
        self._write_program(_PROGRAM_BODY_NO_SIGNALS)
        result = _program_health_oneliner()
        assert "LOW" in result
        # Counts default to 0
        assert "R:0" in result

    def test_output_format(self):
        self._write_program(_PROGRAM_BODY_MEDIUM)
        result = _program_health_oneliner()
        assert result.startswith("Program health:")
        assert "(" in result and ")" in result
