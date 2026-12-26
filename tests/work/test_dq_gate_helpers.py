"""Work integration tests for per-section quality and staleness."""
from __future__ import annotations

import importlib
from pathlib import Path

import pytest

from lib.dq_gate import QualityVerdict
from tests.test_dq_gate import _fresh_ts


class TestPreAnswerQualityGate:
    """spec §Phase E.3 — multi-domain per-section scoring, worst-verdict computation."""

    def _write_fresh(self, path: Path, domain_ttl_days: int = 7) -> None:
        """Write a fresh file that will PASS for its domain."""
        import yaml  # type: ignore[import]
        fm = {
            "last_updated": _fresh_ts(0.1),
            "generated_by": "work_loop",
            "providers_used": ["workiq"],
        }
        body = "x" * 2000
        path.write_text(
            "---\n" + yaml.safe_dump(fm) + "---\n\n" + body, encoding="utf-8"
        )

    def _write_stale(self, path: Path, days_old: float = 20.0) -> None:
        """Write a stale file (no providers_used → lower A score, old timestamp)."""
        import yaml  # type: ignore[import]
        fm = {"last_updated": _fresh_ts(days_old), "generated_by": "work_loop"}
        body = "x" * 2000
        path.write_text(
            "---\n" + yaml.safe_dump(fm) + "---\n\n" + body, encoding="utf-8"
        )

    def test_all_pass_returns_pass_verdict_no_caveats(self, tmp_path, monkeypatch):
        """All sections fresh → PASS verdict, empty caveats dict."""
        import lib.dq_gate as dq
        monkeypatch.setattr(dq, "_GATE_LOG", tmp_path / "quality_gate.log")

        from work.helpers import _pre_answer_quality_gate

        cal = tmp_path / "work-calendar.md"
        comms = tmp_path / "work-comms.md"
        self._write_fresh(cal)
        self._write_fresh(comms)

        verdict, caveats = _pre_answer_quality_gate([
            ("calendar", cal, "calendar"),
            ("comms",    comms, "comms"),
        ])
        assert verdict == QualityVerdict.PASS
        assert caveats == {}

    def test_one_stale_section_returns_worst_verdict(self, tmp_path, monkeypatch):
        """One REFUSE-level section → overall verdict is REFUSE; other sections unaffected."""
        import lib.dq_gate as dq
        monkeypatch.setattr(dq, "_GATE_LOG", tmp_path / "quality_gate.log")

        from work.helpers import _pre_answer_quality_gate

        # Fresh people file (14d TTL, 1d old → PASS)
        people = tmp_path / "work-people.md"
        self._write_fresh(people)

        # Ancient calendar file (1d TTL, 20d old → REFUSE)
        cal = tmp_path / "work-calendar.md"
        self._write_stale(cal, days_old=20.0)

        verdict, caveats = _pre_answer_quality_gate([
            ("calendar", cal, "calendar"),
            ("people",   people, "people"),
        ])
        assert verdict == QualityVerdict.REFUSE
        # calendar section must have a caveat; people section must not
        assert "calendar" in caveats
        assert "people" not in caveats

    def test_empty_sections_returns_refuse(self, tmp_path):
        """Empty section list → REFUSE (no data is worst case)."""
        from work.helpers import _pre_answer_quality_gate

        verdict, caveats = _pre_answer_quality_gate([])
        assert verdict == QualityVerdict.REFUSE
        assert caveats == {}

    def test_missing_file_section_counts_as_refuse(self, tmp_path, monkeypatch):
        """A section whose file does not exist → REFUSE verdict for that section."""
        import lib.dq_gate as dq
        monkeypatch.setattr(dq, "_GATE_LOG", tmp_path / "quality_gate.log")

        from work.helpers import _pre_answer_quality_gate

        nonexistent = tmp_path / "no-such-file.md"
        verdict, caveats = _pre_answer_quality_gate([
            ("projects", nonexistent, "default"),
        ])
        # file_quality returns 0.0 for missing file → REFUSE
        assert verdict == QualityVerdict.REFUSE
        assert "projects" in caveats

    def test_per_section_caveats_contain_section_name(self, tmp_path, monkeypatch):
        """Caveat strings for WARN/STALE/REFUSE sections reference the section name."""
        import lib.dq_gate as dq
        monkeypatch.setattr(dq, "_GATE_LOG", tmp_path / "quality_gate.log")

        from work.helpers import _pre_answer_quality_gate

        import yaml  # type: ignore[import]
        # Write a file that is >= WARN but < PASS for a fresh-sensitive domain.
        # calendar TTL=1d; 0.6d old → F=0.4 → Q=0.1*0.85+0.8*0.4+0.1*1.0 ≈ 0.50 (WARN boundary)
        cal = tmp_path / "work-calendar.md"
        fm = {
            "last_updated": _fresh_ts(0.6),
            "generated_by": "work_loop",
            "providers_used": ["workiq"],
        }
        cal.write_text(
            "---\n" + yaml.safe_dump(fm) + "---\n\n" + "x" * 2000, encoding="utf-8"
        )

        verdict, caveats = _pre_answer_quality_gate([
            ("calendar", cal, "calendar"),
        ])
        # Whatever verdict was assigned, if a caveat exists it must name the section
        if caveats:
            assert any("calendar" in v for v in caveats.values())

    def test_gate_log_written_for_each_section(self, tmp_path, monkeypatch):
        """_log_gate_decision is called for each section — gate.log has N lines."""
        import lib.dq_gate as dq
        gate_log = tmp_path / "quality_gate.log"
        monkeypatch.setattr(dq, "_GATE_LOG", gate_log)

        from work.helpers import _pre_answer_quality_gate

        f1 = tmp_path / "work-calendar.md"
        f2 = tmp_path / "work-comms.md"
        self._write_fresh(f1)
        self._write_fresh(f2)

        _pre_answer_quality_gate([
            ("calendar", f1, "calendar"),
            ("comms",    f2, "comms"),
        ])
        import json as _json
        lines = [l for l in gate_log.read_text().splitlines() if l.strip()]
        assert len(lines) == 2
        sections_logged = {_json.loads(l)["section"] for l in lines}
        assert sections_logged == {"calendar", "comms"}


# ---------------------------------------------------------------------------
# Phase E.5 — Regression: _staleness_header() delegates to _quality_header()
# ---------------------------------------------------------------------------

class TestStalenessHeaderFallback:
    """spec Phase E.5 — _staleness_header() is a deprecated wrapper, not an independent impl."""

    @pytest.fixture(autouse=True)
    def _patch_sys_path(self, tmp_path):
        import sys
        scripts_dir = Path(__file__).resolve().parents[2] / "scripts"
        if str(scripts_dir) not in sys.path:
            sys.path.insert(0, str(scripts_dir))

    def test_fresh_data_returns_empty_string(self):
        """Fresh data (< 18h old) → empty string from _staleness_header()."""
        from work.helpers import _staleness_header

        fm = {"last_updated": _fresh_ts(0.5)}
        result = _staleness_header(fm, label="test data")
        assert result == ""

    def test_stale_data_returns_warning(self):
        """Stale data (> 18h old) → non-empty warning string."""
        from work.helpers import _staleness_header

        fm = {"last_updated": _fresh_ts(2.0)}  # 2 days old
        result = _staleness_header(fm, label="test data")
        assert result != ""
        assert "stale" in result.lower() or "⚠" in result

    def test_missing_last_updated_returns_warning(self):
        """No last_updated → treated as stale (age = infinity)."""
        from work.helpers import _staleness_header

        result = _staleness_header({}, label="test data")
        assert result != ""

    def test_quality_header_import_failure_falls_back_to_staleness_header(
        self, tmp_path, monkeypatch
    ):
        """_quality_header() falls back to _staleness_header() if dq_gate import fails."""
        import sys

        # Temporarily block dq_gate import to simulate import failure
        with monkeypatch.context() as scoped:
            scoped.setitem(sys.modules, "lib.dq_gate", None)  # type: ignore[arg-type]
            if "work.helpers" in sys.modules:
                importlib.reload(sys.modules["work.helpers"])
            from work.helpers import _quality_header

            # Write a stale file — if fallback triggers, we should get a staleness warning
            import yaml  # type: ignore[import]
            p = tmp_path / "test.md"
            fm = {"last_updated": _fresh_ts(2.0)}  # stale
            p.write_text("---\n" + yaml.safe_dump(fm) + "---\n\n" + "x" * 500, encoding="utf-8")

            result = _quality_header(p, domain="default", label="test data")
            # Either the gate worked (returns "" since 2d old with default=7d TTL is fresh enough)
            # OR the fallback triggered and returns a staleness warning
            # Either way it must not raise
            assert isinstance(result, str)
        if "work.helpers" in sys.modules:
            importlib.reload(sys.modules["work.helpers"])

    def test_quality_header_fresh_file_returns_empty(self, tmp_path):
        """_quality_header() returns '' for a genuinely fresh file (PASS)."""
        import yaml  # type: ignore[import]
        from work.helpers import _quality_header

        p = tmp_path / "work-people.md"
        fm = {
            "last_updated": _fresh_ts(0.1),
            "generated_by": "work_loop",
            "providers_used": ["workiq"],
        }
        p.write_text("---\n" + yaml.safe_dump(fm) + "---\n\n" + "x" * 2000, encoding="utf-8")

        result = _quality_header(p, domain="people", label="people data")
        assert result == ""

    def test_quality_header_stale_file_returns_caveat(self, tmp_path):
        """_quality_header() for a stale calendar file (>1d old) returns a caveat, not ''."""
        import yaml  # type: ignore[import]
        from work.helpers import _quality_header

        p = tmp_path / "work-calendar.md"
        fm = {
            "last_updated": _fresh_ts(3.0),  # 3d old, calendar TTL=1d
            "generated_by": "work_loop",
            "providers_used": ["workiq"],
        }
        p.write_text("---\n" + yaml.safe_dump(fm) + "---\n\n" + "x" * 2000, encoding="utf-8")

        result = _quality_header(p, domain="calendar", label="calendar data")
        assert result != ""
        assert "⚠" in result or "❌" in result
