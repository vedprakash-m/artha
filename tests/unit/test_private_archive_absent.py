from __future__ import annotations

import io
import sys
from importlib import import_module
from unittest.mock import Mock

import pytest

import backup
import stale_banner
import state_restore
import vault
from catchup_core import vault as age_vault
from unit_helpers import _FakeSnapshotVault, _create_test_zip, _good_markdown


ORDINARY = "finance"
ARCHIVE = "mychronicles_inventory"
TEXT = "# Synthetic State\n"


@pytest.fixture(autouse=True)
def without_archive(monkeypatch):
    for prefix in ("", "scripts."):
        for name in ("mychronicles", "catchup_core.mychronicles", "catchup_core.mychronicles_discovery"):
            monkeypatch.setitem(sys.modules, prefix + name, None)


@pytest.fixture
def reader(tmp_path, monkeypatch):
    backend = Mock(spec=age_vault.AgeVault)
    backend.read.return_value = TEXT
    backend.read_artifact.return_value = TEXT
    backend.write.return_value = tmp_path / f"{ORDINARY}.md.age"
    monkeypatch.setattr(age_vault, "AgeVault", lambda *args, **kwargs: backend)
    monkeypatch.setattr(vault, "get_private_key", lambda: "synthetic-identity")
    monkeypatch.setattr(vault, "get_public_key", lambda: "synthetic-recipient")
    monkeypatch.setattr(vault, "STATE_DIR", tmp_path)
    monkeypatch.setenv("ARTHA_LOCAL_DIR", str(tmp_path / "local"))
    return backend


def test_vault_read(reader, capsys):
    vault.do_read(ORDINARY)
    with pytest.raises(SystemExit) as exc:
        vault.do_read(ARCHIVE)
    assert exc.value.code == 1
    reader.read.assert_called_once_with(ORDINARY)
    out = capsys.readouterr()
    assert out.out == TEXT
    assert "requires private owner review" in out.err


def test_vault_read_file(tmp_path, monkeypatch, reader, capsys):
    ordinary = tmp_path / f"{ORDINARY}.md.age"
    archive = tmp_path / f"{ARCHIVE}.md.age"
    for path in (ordinary, archive):
        path.write_bytes(b"synthetic ciphertext")
    monkeypatch.setattr(sys.stdout, "isatty", lambda: True)
    vault.do_read_file(str(ordinary))
    with pytest.raises(SystemExit) as exc:
        vault.do_read_file(str(archive))
    assert exc.value.code == 1
    reader.read_artifact.assert_called_once_with(ordinary.resolve())
    out = capsys.readouterr()
    assert out.out == TEXT
    assert "requires private owner review" in out.err


def test_vault_write(monkeypatch, reader, capsys):
    monkeypatch.setattr(sys, "stdin", io.StringIO(TEXT))
    vault.do_write(ORDINARY)
    with pytest.raises(SystemExit) as exc:
        vault.do_write(ARCHIVE)
    assert exc.value.code == 1
    reader.write.assert_called_once_with(ORDINARY, TEXT, expected_revision=None)
    out = capsys.readouterr()
    assert out.out == f"committed {ORDINARY}.md.age\n"
    assert "requires its guarded writer" in out.err


def test_vault_cat(monkeypatch, reader, capsys):
    monkeypatch.delitem(sys.modules, "vault_cat", raising=False)
    try:
        vault_cat = import_module("vault_cat")
    finally:
        sys.modules.pop("vault_cat", None)
    assert vault_cat.main([ORDINARY], vault=reader) == 0
    assert vault_cat.main([ARCHIVE], vault=reader) == 3
    reader.read.assert_called_once_with(ORDINARY)
    out = capsys.readouterr()
    assert out.out == TEXT
    assert "requires private owner review" in out.err


def test_single_file_restore(tmp_path, monkeypatch, reader, capsys):
    from tests._fixtures import write_test_state_registry

    state = tmp_path / "state"
    state.mkdir()
    write_test_state_registry(tmp_path, f"state/{ORDINARY}.md.age")
    monkeypatch.setattr(state_restore, "ROOT", tmp_path)
    monkeypatch.setattr(state_restore, "STATE_DIR", state)
    monkeypatch.setattr(state_restore, "require_owner_terminal", lambda _: True)
    snapshot_backend = _FakeSnapshotVault()
    monkeypatch.setattr(state_restore, "read_snapshot",
                        lambda _path, snapshot: snapshot_backend.read_artifact(snapshot))
    monkeypatch.setattr(state_restore, "get_age_vault", lambda **kwargs: reader)
    reader.revision_for.return_value = False, None
    ordinary = state / f"{ORDINARY}.md.age"
    archive = state / f"{ARCHIVE}.md.age"
    previous = ordinary.with_name(f"{ordinary.name}.v1")
    archive_previous = archive.with_name(f"{archive.name}.v1")
    for path in (previous, archive_previous):
        path.write_bytes(snapshot_backend.encrypt_artifact(TEXT))
    assert state_restore.main(["apply", str(ordinary), previous.name]) == 0
    assert state_restore.main(["apply", str(archive), archive_previous.name]) == 20
    assert "inventory-aware restore" in capsys.readouterr().err
    assert state_restore.apply_snapshot(ordinary, archive_previous) == 20
    reader.write.assert_called_once_with(
        ORDINARY, TEXT, previous=TEXT, expected_revision=None, approved_removals=(),
    )
    assert not archive.exists()


@pytest.mark.parametrize("damaged", [False, True])
@pytest.mark.parametrize("private_handler_installed", [False, True])
def test_backup_restore(mock_backup_env, monkeypatch, capsys, damaged, private_handler_installed):
    from tests._fixtures import write_test_state_registry

    root = mock_backup_env
    state = root / "state"
    date = "2099-01-01"
    private_handler = Mock()
    if private_handler_installed:
        monkeypatch.setitem(sys.modules, "mychronicles", private_handler)
    unregistered = "synthetic_opaque"
    write_test_state_registry(root, *(f"state/{domain}.md.age" for domain in (ORDINARY, ARCHIVE)))
    records = {
        f"state/{domain}.md.age": (domain.encode(), "state_encrypted", f"state/{domain}.md.age", domain)
        for domain in (ORDINARY, ARCHIVE, unregistered)
    }
    if damaged:
        records["state/goals.md.age"] = (b"goals", "state_plain", "state/goals.md", "goals")
    snapshot = _create_test_zip(root / "backups", "daily", date, records)
    manifest = backup._load_manifest()
    manifest["snapshots"][f"daily/{date}.zip"] = {
        "created": f"{date}T00:00:00+00:00", "date": date, "tier": "daily",
        "sha256": backup._file_sha256(snapshot), "size": snapshot.stat().st_size, "file_count": len(records),
    }
    backup._save_manifest(manifest)
    monkeypatch.setattr(backup, "check_age_installed", lambda: True)
    monkeypatch.setattr(backup, "get_private_key", lambda: "synthetic-identity")
    monkeypatch.setattr(backup, "_age_decrypt_bytes",
                        lambda _key, data: b"bad shape" if data == b"goals" else _good_markdown())
    if damaged:
        with pytest.raises(SystemExit) as result:
            backup.do_restore(date_str=date, confirm=True)
        assert result.value.code == 1
    else:
        backup.do_restore(date_str=date, confirm=True)
    assert (state / f"{ORDINARY}.md.age").read_bytes() == ORDINARY.encode()
    assert not (state / f"{ARCHIVE}.md.age").exists()
    assert not (state / f"{unregistered}.md.age").exists()
    private_handler.assert_not_called()
    assert private_handler.mock_calls == []
    output = capsys.readouterr().out
    assert "requires an inventory-aware rebaseline" in output
    held = f"Held for owner review, not restored: state/{ARCHIVE}.md.age, state/{unregistered}.md.age"
    assert held in output
    assert output.rstrip().endswith("Restore incomplete: state/goals.md" if damaged else held)


@pytest.mark.parametrize("options", [
    ["--mychronicles-coverage"],
    ["--coverage-line", "--check-mychronicles"],
    ["--mychronicles-coverage", "--discover-mychronicles"],
    ["--mychronicles-coverage", "--backfill-mychronicles"],
])
def test_coverage_reports_archive_not_installed(tmp_path, monkeypatch, capsys, options):
    monkeypatch.setenv("ARTHA_LOCAL_DIR", str(tmp_path))
    health = str(tmp_path / "health-check.md")
    coverage = str(tmp_path / "coverage.json")
    assert stale_banner.main(["--health-check", health, "--coverage", coverage, *options]) == 0
    assert "MyChronicles not installed" in capsys.readouterr().out
    assert stale_banner.main(["--health-check", health, "--coverage", coverage, "--coverage-line"]) == 0
    assert "not installed" not in capsys.readouterr().out
