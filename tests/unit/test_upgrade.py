from __future__ import annotations

import hashlib
from types import SimpleNamespace

import pytest

import upgrade
from lib.state_writer import StateWriteConflict


@pytest.mark.parametrize(("writer_name", "args", "replacement_args", "expected", "replacement"), [
    (
        "_write_connector_names",
        (["gmail", "calendar"],),
        (["gmail"],),
        "artha_connectors: ['gmail', 'calendar']",
        "artha_connectors: ['gmail']",
    ),
    (
        "_write_core_hash",
        ("0123456789abcdef",),
        ("fedcba9876543210",),
        "artha_core_hash: 0123456789abcdef",
        "artha_core_hash: fedcba9876543210",
    ),
    (
        "_write_stored_version",
        ("5.1.0",),
        ("5.2.0",),
        "artha_version: 5.1.0",
        "artha_version: 5.2.0",
    ),
])
def test_health_check_updates_are_held_during_pending_publication_then_write_normally(
    tmp_path, monkeypatch, writer_name, args, replacement_args, expected, replacement
):
    import handoff
    import lib.state_writer as state_writer
    from lib.write_refusals import list_refusals

    monkeypatch.setenv("ARTHA_LOCAL_DIR", str(tmp_path / "local"))
    root = tmp_path / "workspace"
    target = root / "state" / "health-check.md"
    target.parent.mkdir(parents=True)
    original = (
        "---\nschema_version: '1.1'\ndomain: health-check\n"
        "last_updated: '2026-11-01'\nartha_version: 5.0.0\n---\n"
    )
    target.write_text(original, encoding="utf-8")
    monkeypatch.setattr(upgrade, "_HEALTH_CHECK", target)
    monkeypatch.setattr(
        state_writer,
        "__file__",
        str(root / "scripts" / "lib" / "state_writer.py"),
    )
    monkeypatch.setattr("lib.light_mode.configured_cutover", lambda _root: False)
    monkeypatch.setattr(
        handoff,
        "verify",
        lambda *_args, **_kwargs: SimpleNamespace(
            status="refused", message="pending run requires run authority"
        ),
    )
    monkeypatch.setattr(state_writer, "_snapshot_current", lambda *_args: tmp_path / "snapshot")

    writer = getattr(upgrade, writer_name)
    with pytest.raises(StateWriteConflict, match="run authority"):
        writer(*args)
    assert list(list_refusals()) == [target.absolute().as_posix()]
    assert target.read_text(encoding="utf-8") == original

    manifest = root / "state" / ".handoff.json"
    manifest.write_text('{"schema_version": 1}\n', encoding="utf-8")
    revision = hashlib.sha256(manifest.read_bytes()).hexdigest()
    monkeypatch.setattr(
        handoff,
        "verify",
        lambda *_args, **_kwargs: SimpleNamespace(
            status="verified",
            message="active",
            manifest_revision=revision,
            pending_run=None,
        ),
    )
    writer(*args)
    assert expected in target.read_text(encoding="utf-8")
    writer(*replacement_args)
    assert replacement in target.read_text(encoding="utf-8")
    assert expected not in target.read_text(encoding="utf-8")


def test_missing_health_check_does_not_write(tmp_path, monkeypatch):
    missing = tmp_path / "state" / "health-check.md"
    monkeypatch.setattr(upgrade, "_HEALTH_CHECK", missing)

    upgrade._write_connector_names(["gmail"])

    assert not missing.exists()


def test_health_check_guard_reports_refused_write(tmp_path, monkeypatch):
    target = tmp_path / "state" / "health-check.md"
    target.parent.mkdir(parents=True)
    target.write_text("---\nkey: value\n---\n", encoding="utf-8")
    monkeypatch.setattr(upgrade, "_HEALTH_CHECK", target)
    monkeypatch.setattr(
        "lib.state_writer.write",
        lambda *_args, **_kwargs: SimpleNamespace(success=False),
    )

    with pytest.raises(OSError, match="connector names write was refused"):
        upgrade._write_connector_names(["gmail"])


@pytest.mark.parametrize("version", ["5.1.0"])
def test_health_check_guard_adds_absent_version(tmp_path, monkeypatch, version):
    target = tmp_path / "state" / "health-check.md"
    target.parent.mkdir(parents=True)
    target.write_text("---\nkey: value\n---\n", encoding="utf-8")
    monkeypatch.setattr(upgrade, "_HEALTH_CHECK", target)
    monkeypatch.setattr(
        "lib.state_writer.write",
        lambda _path, content, **_kwargs: SimpleNamespace(success=True, proposed=content),
    )

    upgrade._write_stored_version(version)
