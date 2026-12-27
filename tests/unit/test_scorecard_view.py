"""The Personal scorecard cannot read or render Work State."""
from pathlib import Path

import pytest

import scorecard_view as sv


@pytest.fixture
def guarded_state(monkeypatch, tmp_path):
    state = tmp_path / "state"
    work = state / "work"
    reflections = work / "reflections" / "weekly"
    reflections.mkdir(parents=True)
    (reflections / "2030-W02.md").write_text("Synthetic Work theme", encoding="utf-8")
    health = state / "health-check.md"
    health.write_text("# Health check\n", encoding="utf-8")
    monkeypatch.setattr(sv, "_HEALTH_FILE", health)
    monkeypatch.setattr(sv, "_GOALS_FILE", state / "goals.md")
    monkeypatch.setattr(sv, "_OPEN_ITEMS_FILE", state / "open_items.md")
    monkeypatch.setattr(sv, "_LOCK_FILE", tmp_path / "vault-unlocked")
    monkeypatch.setattr(sv, "_WORK_STATE_DIR", work, raising=False)
    original_open = Path.open

    def guarded_open(path, *args, **kwargs):
        if path.is_relative_to(work):
            pytest.fail(f"Personal scorecard opened Work State: {path.name}")
        return original_open(path, *args, **kwargs)

    monkeypatch.setattr(Path, "open", guarded_open)


@pytest.mark.parametrize("output_format", ["flash", "standard", "digest"])
def test_personal_scorecard_does_not_open_work_state(guarded_state, monkeypatch, capsys, output_format):
    monkeypatch.setattr(sv.sys, "argv", ["scorecard_view.py", "--format", output_format])
    assert sv.main() == 0
    out = capsys.readouterr().out
    assert "System Health" in out
    assert "Work Reflection" not in out
    assert "Synthetic Work theme" not in out


def test_scorecard_refuses_work_scope_before_reading_state(guarded_state, monkeypatch, capsys):
    monkeypatch.setattr(sv.sys, "argv", ["scorecard_view.py", "--scope", "work"])
    monkeypatch.setattr(sv, "_read", lambda _: pytest.fail("Personal State was read"))
    with pytest.raises(SystemExit) as exc:
        sv.main()
    assert exc.value.code == 2
    assert capsys.readouterr().out == ""
