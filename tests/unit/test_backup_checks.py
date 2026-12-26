"""The preflight wrapper turns state_guard results into a loud P0."""
from __future__ import annotations

import state_guard
import pytest
from functools import partial
from preflight.backup_checks import check_state_backup


def test_a_failing_guard_is_a_p0_failure(monkeypatch):
    monkeypatch.setattr(state_guard, "check", lambda **kw: (1, "🔴 STATE SHRANK: 3 files"))
    r = check_state_backup()
    assert r.severity == "P0" and not r.passed and "STATE SHRANK" in r.message and r.fix_hint


def test_a_healthy_guard_passes_and_read_only_never_snapshots(monkeypatch):
    import backup
    monkeypatch.setattr(backup, "load_backup_registry", lambda **_kw: [])
    seen = {}
    monkeypatch.setattr(state_guard, "check", lambda **kw: seen.update(kw) or (0, "fresh"))
    assert check_state_backup(read_only=True).passed
    assert seen["snapshot_if_stale"] is False


def test_a_stale_gfs_registry_is_a_p0_failure(monkeypatch, tmp_path):
    import backup
    monkeypatch.setattr(state_guard, "check", lambda **kw: (0, "fresh"))
    gone = tmp_path / "state" / "employment.md"
    monkeypatch.setattr(
        backup, "load_backup_registry",
        lambda **_kw: [{"name": "employment", "source_path": gone}],
    )
    r = check_state_backup()
    assert not r.passed and r.severity == "P0" and "GFS BACKUP WILL ABORT" in r.message and "employment" in r.message


def test_a_complete_gfs_registry_passes(monkeypatch, tmp_path):
    import backup
    here = tmp_path / "a.age"
    here.write_text("x")
    monkeypatch.setattr(state_guard, "check", lambda **kw: (0, "fresh"))
    monkeypatch.setattr(
        backup, "load_backup_registry",
        lambda **_kw: [{"name": "a", "source_path": here}],
    )
    assert check_state_backup().passed


def test_a_crashing_guard_is_loud_not_silent(monkeypatch):
    def boom(**kw):
        raise RuntimeError("disk")
    monkeypatch.setattr(state_guard, "check", boom)
    r = check_state_backup()
    assert not r.passed and r.severity == "P0" and "state_guard failed" in r.message



def test_preflight_never_creates_or_refreshes_a_snapshot(monkeypatch):
    seen = []
    monkeypatch.setattr(state_guard, "check", lambda **kwargs: seen.append(kwargs) or (1, "NO STATE BACKUP"))
    result = check_state_backup(read_only=False)
    assert not result.passed
    assert seen == [{
        "scope": "combined-state-files",
        "snapshot_if_stale": False,
        "work_allowed": True,
    }]
    assert "--force" not in result.fix_hint


def test_default_legacy_combined_baseline_is_accepted(
    tmp_path, monkeypatch,
):
    import backup

    state = tmp_path / "state"
    state.mkdir()
    (state / "goals.md").write_text("synthetic legacy state")
    monkeypatch.setenv("ARTHA_STATE_BACKUP_DIR", str(tmp_path / "backups"))
    monkeypatch.setattr(
        backup, "load_backup_registry",
        lambda **_kw: [{
            "name": "goals",
            "source_type": "state_plain",
            "source_path": state / "goals.md",
            "restore_path": "state/goals.md",
        }],
    )
    assert state_guard.snapshot(state)[0] == 0
    monkeypatch.setattr(
        state_guard, "check", partial(state_guard.check, state_dir=state)
    )
    result = check_state_backup(read_only=True)
    assert result.passed and "NO STATE BACKUP" not in result.message


def test_explicit_new_combined_scope_refuses_before_work_read(monkeypatch):
    seen = []
    monkeypatch.setattr(
        state_guard, "check",
        lambda **kwargs: seen.append(kwargs) or (
            1,
            "🔴 STATE PROTECTION UNAVAILABLE: Work recovery is not authorized",
        ),
    )
    result = check_state_backup(
        read_only=True,
        scope="combined-state-files",
    )
    assert not result.passed and "UNAVAILABLE" in result.message
    assert seen == [{
        "scope": "combined-state-files",
        "snapshot_if_stale": False,
        "work_allowed": False,
    }]


@pytest.mark.parametrize("scope,work_allowed", [
    ("combined-state-files", True),
    ("personal-state-files", False),
])
def test_preflight_passes_verified_scope_authority(
    monkeypatch, scope, work_allowed,
):
    seen = []
    monkeypatch.setattr(
        state_guard, "check",
        lambda **kwargs: seen.append(kwargs) or (1, "🔴 NO STATE BACKUP"),
    )
    result = check_state_backup(
        read_only=True, scope=scope, work_allowed=work_allowed,
    )
    assert not result.passed and "NO STATE BACKUP" in result.message
    assert seen == [{
        "scope": scope,
        "snapshot_if_stale": False,
        "work_allowed": work_allowed,
    }]


def test_preflight_preserves_state_shrank_for_personal_scope(monkeypatch):
    monkeypatch.setattr(
        state_guard, "check",
        lambda **_kwargs: (1, "🔴 STATE SHRANK: missing goals.md"),
    )
    result = check_state_backup(
        scope="personal-state-files", work_allowed=False,
    )
    assert not result.passed and "STATE SHRANK" in result.message
