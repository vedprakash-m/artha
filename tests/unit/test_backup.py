"""
test_backup.py — Tests for scripts/backup.py (GFS archive engine)
==================================================================
77+ tests covering:
  - GFS tier logic
  - Manifest round-trip
  - backup_snapshot (public API with registry parameter)
  - Pruning
  - Validation
  - Backup status
  - Backup registry loading (load_backup_registry)
  - Comprehensive multi-source-type snapshots
  - Restore (catalog-based)
  - Install (explicit ZIP)
  - --data-only mode
  - Structural guards (no circular import, _config propagation, function absence)
  - CLI subcommands
  - Key management (export-key, import-key)

Architecture note:
  All tests patch foundation._config via monkeypatch.setitem for consistent
  path redirection. backup.py imports _config from foundation (same object),
  so one fixture patch propagates to all modules. See bkp-rst.md §3.3.
"""

from __future__ import annotations

import hashlib
import io
import json
import os
import shutil
import sqlite3
import struct
import subprocess
import sys
import time
from tests._fixtures import wait_for
import zipfile
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from threading import Event
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

import backup as backup
import foundation as foundation
import vault as vault
from lib import backup_policy
from unit_helpers import _create_test_zip, _good_markdown


@pytest.mark.parametrize("scope,stores", [("personal-state-files", [False]), ("combined-state-files", [False, True])])
def test_graph_backup_and_drill_respect_scope(tmp_path, monkeypatch, scope, stores):
    from contextlib import closing
    from lib.knowledge_graph import KnowledgeGraph

    db = tmp_path / "graph.sqlite"
    monkeypatch.setenv("ARTHA_KB_PATH", str(db))
    monkeypatch.setenv("ARTHA_KB_BACKUP_DIR", str(tmp_path / "gfs"))
    for is_work in (False, True):
        with closing(KnowledgeGraph(work_store=is_work)) as kg:
            kg.add_episode("example", "work" if is_work else "inbox", "Synthetic content")
    assert backup._backup_knowledge_graphs("daily", scope) == stores
    personal = list((tmp_path / "gfs" / "daily").glob("*.sqlite"))
    work = list((tmp_path / "gfs" / "work" / "daily").glob("*.sqlite"))
    assert len(personal) == 1 and len(work) == int(True in stores)


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _fake_age_bytes(label: str = "test") -> bytes:
    """Return bytes that pass foundation.is_valid_age_file (header + padding)."""
    return ("age-encryption.org/v1\n-> X25519 fake\n" + "A" * 80 + f"\n--- {label}").encode()


@pytest.fixture
def synthetic_age_key():
    keygen = shutil.which("age-keygen")
    assert keygen
    result = subprocess.run([keygen], capture_output=True, text=True, check=True)
    secret = next(line for line in result.stdout.splitlines() if line.startswith("AGE-SECRET-KEY-"))
    public = next(line.split(": ", 1)[1] for line in result.stderr.splitlines() if "Public key:" in line)
    return secret, public


def _create_v3_zip(backup_dir: Path, date_str: str, records: dict, *, scope="combined-state-files") -> Path:
    """Create a synthetic version-3 ZIP; records map logical paths to payload tuples."""
    tier = "daily"
    tier_dir = backup_dir / tier
    tier_dir.mkdir(parents=True, exist_ok=True)
    zip_path = tier_dir / f"{date_str}.zip"
    files = {}
    payloads = {}
    for index, (restore_path, record) in enumerate(records.items(), start=1):
        source_type, name, data, streams = record
        data_entry = f"payload/{index:06d}.age"
        payloads[data_entry] = data
        files[restore_path] = {
            "restore_path": restore_path,
            "source_type": source_type,
            "name": name,
            "data": {
                "entry": data_entry,
                "sha256": hashlib.sha256(data).hexdigest(),
                "size": len(data),
            },
            "streams": {},
        }
        for stream_index, (stream_name, stream_data) in enumerate(streams.items(), start=1):
            entry = f"payload/{index:06d}-s{stream_index:04d}.age"
            payloads[entry] = stream_data
            files[restore_path]["streams"][stream_name] = {
                "entry": entry,
                "sha256": hashlib.sha256(stream_data).hexdigest(),
                "size": len(stream_data),
            }
    with zipfile.ZipFile(zip_path, "w", compression=zipfile.ZIP_DEFLATED) as archive:
        for entry, payload in payloads.items():
            archive.writestr(entry, payload)
        archive.writestr("manifest.json", json.dumps({
            "artha_backup_version": "3",
            "created": f"{date_str}T00:00:00+00:00",
            "date": date_str,
            "tier": tier,
            "files": files,
        }))
    manifest = backup._load_manifest(scope)
    manifest["snapshots"][f"{tier}/{zip_path.name}"] = {
        "date": date_str,
        "tier": tier,
        "sha256": backup._file_sha256(zip_path),
        "size": zip_path.stat().st_size,
        "file_count": len(files),
        "stream_count": sum(len(record["streams"]) for record in files.values()),
    }
    backup._save_manifest(manifest, scope)
    return zip_path


# ---------------------------------------------------------------------------
# Registry helper (minimal test registry)
# ---------------------------------------------------------------------------

def _make_test_registry(state_dir: Path, config_dir: Path = None) -> list:
    """Build a minimal backup registry for tests."""
    entries = [
        {"name": "finance", "source_type": "state_encrypted",
         "source_path": state_dir / "finance.md.age",
         "restore_path": "state/finance.md.age"},
        {"name": "goals", "source_type": "state_plain",
         "source_path": state_dir / "goals.md",
         "restore_path": "state/goals.md"},
    ]
    if config_dir is not None:
        entries.append({
            "name": "cfg__config__user_profile_yaml",
            "source_type": "config",
            "source_path": config_dir / "user_profile.yaml",
            "restore_path": "config/user_profile.yaml",
        })
    return entries


@pytest.mark.parametrize("body", [b"", b"headerless evidence " * 20, b"---\n---\none two three four five\n"])
def test_plain_work_career_and_legacy_ciphertext_are_protected_only_in_combined_scope(
    mock_backup_env, synthetic_age_key, monkeypatch, capsys, body,
):
    import state_guard
    import vault
    from preflight.passive_checks import check_registration

    root = mock_backup_env
    shutil.copyfile(Path(__file__).resolve().parents[2] / "config/state_registry.yaml",
                    root / "config/state_registry.yaml")
    state = root / "state"
    work = state / "work"
    work.mkdir()
    career = work / "work-career.md"
    career.write_bytes(body)
    legacy = career.with_suffix(".md.age")
    identity, recipient = synthetic_age_key
    original = b"synthetic legacy career evidence"
    legacy.write_bytes(backup._age_encrypt_bytes(recipient, original))
    legacy_bytes = legacy.read_bytes()
    finance = state / "finance.md.age"
    finance.write_bytes(backup._age_encrypt_bytes(recipient, b"---\ndomain: finance\n---\n" + b"fixture " * 40))
    monkeypatch.setattr(backup, "get_public_key", lambda: recipient)
    monkeypatch.setattr(backup, "get_private_key", lambda: identity)
    monkeypatch.setattr(foundation, "get_private_key", lambda: identity)
    monkeypatch.setitem(backup._config, "SENSITIVE_FILES", [])
    monkeypatch.setattr(state_guard, "ARTHA_DIR", root)
    monkeypatch.setattr(state_guard, "STATE_DIR", state)
    monkeypatch.setattr(state_guard, "STATIC_RECOVERY_CURSOR_PATHS", ())
    monkeypatch.setenv("ARTHA_STATE_BACKUP_DIR", str(root / "protection"))
    notice = next(check.message for check in check_registration(root, work=True)
                  if "state/work/work-career.md.age" in check.message)
    command = notice.split("`")[3]
    monkeypatch.setattr(vault, "ARTHA_DIR", root)
    monkeypatch.setattr(vault, "LOCK_FILE", root / ".artha-decrypted")
    vault.do_status()
    assert notice in capsys.readouterr().out
    result = subprocess.run(command.split(), cwd=root, input=identity.encode() + b"\n",
                            capture_output=True, check=True)
    assert result.stdout == original
    assert legacy.read_bytes() == legacy_bytes
    assert not any("work-career" in check.message for check in check_registration(root))
    personal = backup.load_backup_registry(scope="personal-state-files")
    assert [entry["source_path"] for entry in personal] == [finance]
    combined = backup.load_backup_registry()
    expected = {finance: "state_encrypted", legacy: "state_encrypted"}
    if body:
        expected[career] = "state_plain"
    assert {row["source_path"]: row["source_type"] for row in combined} == expected
    day = date(2026, 3, 9)
    assert backup.backup_snapshot(combined, today=day) == (3 if body else 2)
    warning = capsys.readouterr().err
    assert "work-career.md.age" in warning
    if not body:
        assert "Skipped empty state/work/work-career.md" in warning
    archive_path = backup._scope_directory("combined-state-files") / f"daily/{day}.zip"
    backup.do_validate_backup(date_str=day.isoformat(), registry=backup.load_backup_registry())
    with zipfile.ZipFile(archive_path) as zf:
        records = json.loads(zf.read("manifest.json"))["files"]
        if body:
            live_record = records["state/work/work-career.md"]
            assert backup._age_decrypt_bytes(identity, zf.read(live_record["data"]["entry"])) == career.read_bytes()
        else:
            assert "state/work/work-career.md" not in records
        old_record = records["state/work/work-career.md.age"]
        assert zf.read(old_record["data"]["entry"]) == legacy.read_bytes()
    scope = "personal-state-files"
    assert backup.backup_snapshot(personal, today=day, scope=scope) == 1
    code, message = state_guard.snapshot(state, scope=scope)
    assert code == 0, message
    assert not (state_guard.list_snapshots(scope=scope)[-1] / "state/work").exists()
    code, message = state_guard.snapshot(state)
    assert code == 0, message
    snapshot = state_guard.list_snapshots()[-1]
    assert (snapshot / "work/work-career.md").is_file() == bool(body)
    assert (snapshot / "work/work-career.md.age").read_bytes() == legacy.read_bytes()
    assert state_guard.verify()[0] == 0
    assert state_guard.drill(state)[0] == 0
    recovered = root / "state-restore"
    members = {"work/work-career.md.age"}
    if body:
        members.add("work/work-career.md")
    code, message = state_guard.restore(recovered, work_allowed=True, approved_members=members)
    assert code == 0, message
    assert (recovered / "work/work-career.md").is_file() == bool(body)
    assert not (recovered / "work/work-career.md.age").exists()
    career.unlink()
    backup._restore_from_zip(archive_path, None, dry_run=False, confirm=True)
    if body:
        assert career.read_bytes() == body
    else:
        assert not career.exists()
    capsys.readouterr()
    with pytest.raises(SystemExit) as result:
        backup._restore_from_zip(archive_path, legacy.stem, dry_run=False, confirm=True)
    assert result.value.code == 1
    notice = capsys.readouterr().out
    assert "Held for owner review, not restored: state/work/work-career.md.age" in notice
    assert "Restore complete" not in notice
    assert legacy.read_bytes() == legacy_bytes


@pytest.mark.parametrize("hash_invalid", [False, True])
def test_restore_skips_invalid_plain_shape_but_checks_all_hashes(
    mock_backup_env, synthetic_age_key, monkeypatch, capsys, hash_invalid,
):
    root = mock_backup_env
    identity, recipient = synthetic_age_key
    monkeypatch.setattr(backup, "get_private_key", lambda: identity)
    valid = b"---\ndomain: finance\n---\n" + b"fixture " * 40
    goals = root / "state/goals.md"
    original = b"unchanged live goals\n"
    goals.write_bytes(original)
    archive = _create_v3_zip(root / "backups", "2026-03-09", {
        "state/goals.md": ("state_plain", "goals", backup._age_encrypt_bytes(recipient, b"short"), {}),
        "state/finance.md": ("state_plain", "finance", backup._age_encrypt_bytes(recipient, valid), {}),
    })
    if hash_invalid:
        with zipfile.ZipFile(archive) as zf:
            files = {name: zf.read(name) for name in zf.namelist()}
        manifest = json.loads(files["manifest.json"])
        manifest["files"]["state/goals.md"]["data"]["sha256"] = "0" * 64
        files["manifest.json"] = json.dumps(manifest)
        with zipfile.ZipFile(archive, "w") as zf:
            for name, content in files.items():
                zf.writestr(name, content)
        with pytest.raises(SystemExit) as result:
            backup._restore_from_zip(archive, None, dry_run=False, confirm=True)
        assert result.value.code == 1
        assert "CHECKSUM" in capsys.readouterr().err
        assert not (root / "state/finance.md").exists()
    else:
        with pytest.raises(SystemExit) as result:
            backup._restore_from_zip(archive, None, dry_run=False, confirm=True)
        assert result.value.code == 1
        assert "Skipped state/goals.md" in capsys.readouterr().err
        assert (root / "state/finance.md").read_bytes() == valid
    assert goals.read_bytes() == original


@pytest.mark.parametrize("scope", ["combined-state-files", "personal-state-files"])
@pytest.mark.parametrize("route", ["restore", "install", "single"])
def test_restore_incomplete_preserves_unrestored_live_bytes(mock_backup_env, synthetic_age_key, monkeypatch,
                                                          capsys, scope, route):
    root = mock_backup_env
    identity, recipient = synthetic_age_key
    monkeypatch.setattr(backup, "get_private_key", lambda: identity)
    valid = b"---\ndomain: finance\n---\n" + b"fixture " * 40
    relative = "state/work/work-career.md" if scope == "combined-state-files" else "state/goals.md"
    domain = Path(relative).stem
    live = root / relative
    live.parent.mkdir(parents=True, exist_ok=True)
    original = b"keep this exact live copy\n"
    live.write_bytes(original)
    archive_path = _create_v3_zip(backup._scope_directory(scope), "2026-03-09", {
        relative: ("state_plain", domain, backup._age_encrypt_bytes(recipient, b""), {}),
        "state/finance.md": ("state_plain", "finance", backup._age_encrypt_bytes(recipient, valid), {}),
    }, scope=scope)
    if route == "install":
        args = ["install", str(archive_path), "--confirm"]
    else:
        args = ["restore", "--date", "2026-03-09", "--confirm"]
        if scope == "personal-state-files":
            args.append("--personal")
        if route == "single":
            args.extend(["--domain", domain])
    with pytest.raises(SystemExit) as result:
        backup.main(args)
    assert result.value.code == 1
    output = capsys.readouterr().out
    assert f"Restore incomplete: {relative}" in output
    assert "Restore complete" not in output
    assert live.read_bytes() == original
    if route != "single":
        assert (root / "state/finance.md").read_bytes() == valid


@pytest.mark.parametrize("scope", ["combined-state-files", "personal-state-files"])
@pytest.mark.parametrize("failure", ["stat", "offline", "read", "copy", "registered"])
def test_gfs_skips_only_unreadable_opaque_files(mock_backup_env, monkeypatch, capsys, scope, failure):
    root = mock_backup_env
    (root / "config/state_registry.yaml").write_text("state_files:\n  - path: state/finance.md.age\n")
    known = root / "state/finance.md.age"
    known.write_bytes(_fake_age_bytes())
    stray = root / "state/example_unregistered.md.age"
    stray.write_bytes(b"opaque fixture")
    monkeypatch.setitem(backup._config, "SENSITIVE_FILES", ["finance"])
    target = known if failure == "registered" else stray

    def fail_on(original):
        def blocked(path, *args, **kwargs):
            if Path(path) == target:
                raise PermissionError(path)
            return original(path, *args, **kwargs)
        return blocked

    if failure == "stat":
        monkeypatch.setattr(Path, "is_file", fail_on(Path.is_file))
    elif failure == "offline":
        from types import SimpleNamespace

        original = Path.lstat

        def offline(path, *args, **kwargs):
            info = original(path, *args, **kwargs)
            return SimpleNamespace(st_mode=info.st_mode, st_flags=0x40000000) if path == target else info

        monkeypatch.setattr(Path, "lstat", offline)
    elif failure == "copy":
        monkeypatch.setattr(backup.shutil, "copyfile", fail_on(backup.shutil.copyfile))
    else:
        monkeypatch.setattr(backup, "_file_sha256", fail_on(backup._file_sha256))
    registry = backup.load_backup_registry(scope=scope)
    day = date(2026, 3, 9)
    count = backup.backup_snapshot(registry, today=day, scope=scope)
    if failure == "registered":
        assert count == 0
    else:
        assert count == 1
        warning = capsys.readouterr().err
        assert stray.name in warning and "could not be copied" in warning
        with zipfile.ZipFile(backup._scope_directory(scope) / f"daily/{day}.zip") as zf:
            manifest = json.loads(zf.read("manifest.json"))
            assert set(manifest["files"]) == {"state/finance.md.age"}


@pytest.mark.parametrize("link_kind", ["checkout", "parent"])
def test_linked_checkout_keeps_vault_and_backups_working(
    mock_backup_env, synthetic_age_key, monkeypatch, capsys, link_kind,
):
    import sys

    import state_guard
    import state_restore
    import vault
    from catchup_core.vault import AgeVault, VaultError, registered_ciphertexts, unregistered_ciphertexts
    from tests._fixtures import write_test_state_registry

    real = mock_backup_env
    link = real / "linked"
    try:
        link.symlink_to(real if link_kind == "checkout" else real.parent, target_is_directory=True)
    except OSError as exc:
        pytest.skip(f"directory symlinks unavailable: {exc}")
    root = link if link_kind == "checkout" else link / real.name
    state = root / "state"
    monkeypatch.setitem(backup._config, "ARTHA_DIR", root)
    monkeypatch.setitem(backup._config, "STATE_DIR", state)
    monkeypatch.setitem(backup._config, "CONFIG_DIR", root / "config")
    monkeypatch.setitem(backup._config, "SENSITIVE_FILES", ["finance"])
    for module in (state_guard, vault):
        monkeypatch.setattr(module, "ARTHA_DIR", root)
        monkeypatch.setattr(module, "STATE_DIR", state)
    monkeypatch.setattr(state_guard, "STATIC_RECOVERY_CURSOR_PATHS", ())
    monkeypatch.setattr(state_restore, "ROOT", real)
    monkeypatch.setattr(state_restore, "STATE_DIR", real / "state")
    monkeypatch.setenv("ARTHA_STATE_BACKUP_DIR", str(real / "protection"))
    identity, recipient = synthetic_age_key
    for module in (vault, backup, foundation):
        monkeypatch.setattr(module, "get_private_key", lambda: identity)
    monkeypatch.setattr(vault, "get_public_key", lambda: recipient)
    write_test_state_registry(root, "state/finance.md.age", "state/linked.md.age")
    text = "---\ndomain: finance\n---\n" + "fixture " * 40 + "\n"
    monkeypatch.setattr(sys, "stdin", io.StringIO(text))
    vault.do_write("finance", expected_revision="")
    path = state / "finance.md.age"
    core = AgeVault(state, identity=lambda: identity, recipient=recipient)
    assert core.read("finance") == text
    assert path in registered_ciphertexts(root)
    assert unregistered_ciphertexts(root) == []
    assert [row[3] for row in vault._iter_sensitive_files()] == [path]
    monkeypatch.setitem(backup._config, "STATE_DIR", real / "state")
    assert [row[3] for row in vault._iter_sensitive_files()] == [path.resolve()]
    assert state_restore._target(str(path)) == path.resolve()
    vault.do_status()
    assert "[ENCRYPTED] finance.md.age" in capsys.readouterr().out
    monkeypatch.setattr(sys.stdout, "isatty", lambda: True)
    vault.do_read_file(str(path))
    assert capsys.readouterr().out == text

    for scope in ("personal-state-files", "combined-state-files"):
        registry = backup.load_backup_registry(scope=scope)
        assert backup.backup_snapshot(registry, today=date(2026, 3, 9), scope=scope) == 1
        code, message = state_guard.snapshot(state, scope=scope)
        assert code == 0, message
        code, message = state_guard.drill(state, scope=scope)
        assert code == 0, message

    linked = state / "linked.md.age"
    linked.symlink_to(path.resolve())
    with pytest.raises(VaultError, match="linked encrypted State File"):
        core.read("linked")
    with pytest.raises(VaultError, match="linked encrypted State File"):
        core.write("linked", text)
    with pytest.raises(ValueError, match="linked path component"):
        backup._validate_source_path(linked)
    with pytest.raises(ValueError, match="linked encrypted State File"):
        state_restore._target(str(linked))
    assert backup.do_file_snapshot(linked) != 0
    assert not linked.with_name(linked.name + ".pre-write.bak").exists()


@pytest.mark.parametrize("scope", ["combined-state-files", "personal-state-files"])
def test_gfs_keeps_unregistered_ciphertext_opaque(mock_backup_env, synthetic_age_key, monkeypatch, capsys, scope):
    root = mock_backup_env
    identity, recipient = synthetic_age_key
    monkeypatch.setattr(backup, "get_private_key", lambda: identity)
    monkeypatch.setenv("ARTHA_AGE_KEY", identity)
    monkeypatch.setitem(backup._config, "SENSITIVE_FILES", ["finance"])
    (root / "config/state_registry.yaml").write_text("state_files:\n  - path: state/finance.md.age\n")
    known = root / "state/finance.md.age"
    known.write_bytes(backup._age_encrypt_bytes(recipient, b"---\ndomain: finance\n---\n" + b"fixture " * 40))
    stray = root / "state/example_unregistered.md.age"
    stray.write_bytes(b"opaque fixture; not an age payload")
    registry = backup.load_backup_registry(scope=scope)
    day = date(2026, 3, 9)
    assert backup.backup_snapshot(registry, today=day, scope=scope) == 2
    assert capsys.readouterr().err.count(stray.name) == 1
    archive = backup._scope_directory(scope) / "daily/2026-03-09.zip"
    with zipfile.ZipFile(archive) as zf:
        record = json.loads(zf.read("manifest.json"))["files"]["state/" + stray.name]
        assert zf.read(record["data"]["entry"]) == stray.read_bytes()
    backup.do_validate_backup(date_str=day.isoformat(), registry=registry, scope=scope)
    original = known.read_bytes()
    known.unlink()
    backup._restore_from_zip(archive, None, dry_run=False, confirm=True, scope=scope)
    assert known.read_bytes() == original
    assert stray.read_bytes() == b"opaque fixture; not an age payload"
    assert stray.name in capsys.readouterr().err


# ---------------------------------------------------------------------------
# §1 GFS Tier Logic
# ---------------------------------------------------------------------------

class TestGFSTierLogic:
    """_get_backup_tier must promote dates to the correct tier."""

    def test_daily_monday(self):
        assert backup._get_backup_tier(date(2026, 3, 9)) == "daily"   # Monday

    def test_daily_saturday(self):
        assert backup._get_backup_tier(date(2026, 3, 14)) == "daily"  # Saturday

    def test_weekly_sunday_mid_month(self):
        assert backup._get_backup_tier(date(2026, 3, 8)) == "weekly"

    def test_monthly_beats_sunday(self):
        # Feb 28 2033 (non-leap Monday, last day of Feb): monthly wins over any day
        assert backup._get_backup_tier(date(2027, 2, 28)) == "monthly"

    def test_monthly_last_day_jan(self):
        assert backup._get_backup_tier(date(2026, 1, 31)) == "monthly"

    def test_monthly_last_day_april(self):
        assert backup._get_backup_tier(date(2026, 4, 30)) == "monthly"

    def test_monthly_feb28_non_leap(self):
        assert backup._get_backup_tier(date(2025, 2, 28)) == "monthly"

    def test_monthly_feb29_leap(self):
        assert backup._get_backup_tier(date(2028, 2, 29)) == "monthly"

    def test_yearly_dec31(self):
        assert backup._get_backup_tier(date(2025, 12, 31)) == "yearly"

    def test_yearly_beats_monthly_beats_sunday(self):
        assert backup._get_backup_tier(date(2023, 12, 31)) == "yearly"

    def test_not_daily_nov30(self):
        assert backup._get_backup_tier(date(2026, 11, 30)) == "monthly"


# ---------------------------------------------------------------------------
# §2 Manifest
# ---------------------------------------------------------------------------

class TestManifest:
    """_load_manifest / _save_manifest round-trip and error handling."""

    def test_load_returns_empty_when_missing(self, mock_backup_env):
        # Remove the pre-seeded manifest to test the empty case
        foundation._config["BACKUP_MANIFEST"].unlink(missing_ok=True)
        m = backup._load_manifest()
        assert m == {"last_validate": None, "snapshots": {}}

    def test_save_and_load_round_trip(self, mock_backup_env):
        manifest = {"snapshots": {"daily/2026-03-13.zip": {"sha256": "abc"}}, "last_validate": None}
        backup._save_manifest(manifest)
        loaded = backup._load_manifest()
        assert loaded["snapshots"]["daily/2026-03-13.zip"]["sha256"] == "abc"

    @pytest.mark.parametrize("content", [
        "{ not valid json }", "[]", '{"snapshots": []}',
        '{"snapshots": {"daily/example.zip": null}}', b"\xff",
    ])
    def test_invalid_catalog_is_not_treated_as_empty(self, mock_backup_env, content):
        manifest_path = foundation._config["BACKUP_MANIFEST"]
        original = content if isinstance(content, bytes) else content.encode("utf-8")
        manifest_path.write_bytes(original)
        with pytest.raises(RuntimeError, match="catalog"):
            backup._load_manifest()
        assert manifest_path.read_bytes() == original

    def test_unreadable_catalog_is_not_treated_as_missing(self, mock_backup_env):
        manifest_path = foundation._config["BACKUP_MANIFEST"]
        original = manifest_path.read_bytes()
        with patch.object(Path, "read_text", side_effect=PermissionError("synthetic")), \
             pytest.raises(RuntimeError, match="catalog"):
            backup._load_manifest()
        assert manifest_path.read_bytes() == original

    def test_failed_catalog_publication_is_not_success(self, mock_backup_env):
        manifest_path = foundation._config["BACKUP_MANIFEST"]
        original = manifest_path.read_bytes()
        with patch("backup.os.replace", side_effect=PermissionError("synthetic")), \
             pytest.raises(RuntimeError, match="catalog"):
            backup._save_manifest({"snapshots": {}, "last_validate": None})
        assert manifest_path.read_bytes() == original
        assert not Path(str(manifest_path) + ".tmp").exists()

    def test_save_is_atomic(self, mock_backup_env):
        backup._save_manifest({"snapshots": {}, "last_validate": None})
        tmp = Path(str(foundation._config["BACKUP_MANIFEST"]) + ".tmp")
        assert not tmp.exists()
        assert foundation._config["BACKUP_MANIFEST"].exists()


# ---------------------------------------------------------------------------
# §3 backup_snapshot
# ---------------------------------------------------------------------------

class TestBackupSnapshot:
    """backup_snapshot creates a single ZIP per GFS tier-day, updates outer manifest."""

    def _seed_age_files(self, state_dir, config_dir, domains=("immigration", "finance")):
        import yaml as _yaml
        state_files = [{"name": d, "sensitive": True} for d in domains]
        profile = {"backup": {"state_files": state_files, "config_files": []}}
        profile_path = config_dir / "user_profile.yaml"
        profile_path.parent.mkdir(parents=True, exist_ok=True)
        profile_path.write_text(_yaml.dump(profile), encoding="utf-8")
        for d in domains:
            (state_dir / f"{d}.md.age").write_bytes(_fake_age_bytes(d))

    def _make_registry(self, state_dir, domains):
        return [
            {"name": d, "source_type": "state_encrypted",
             "source_path": state_dir / f"{d}.md.age",
             "restore_path": f"state/{d}.md.age"}
            for d in domains
        ]

    def test_snapshot_creates_zip_in_daily_tier(self, mock_backup_env):
        state_dir  = foundation._config["STATE_DIR"]
        config_dir = foundation._config["CONFIG_DIR"]
        self._seed_age_files(state_dir, config_dir)
        registry = self._make_registry(state_dir, ["immigration", "finance"])
        count = backup.backup_snapshot(registry, today=date(2026, 3, 9))
        assert count == 2
        assert (foundation._config["BACKUP_DIR"] / "daily" / "2026-03-09.zip").exists()

    @pytest.mark.skipif(os.name != "nt", reason="Windows owner-private DACL contract")
    def test_snapshot_refuses_an_inherited_nonprivate_backup_root(
        self, mock_backup_env, monkeypatch,
    ):
        unsafe = foundation._config["ARTHA_DIR"] / "unsafe-backups"
        unsafe.mkdir()
        result = subprocess.run(
            ["icacls", str(unsafe), "/grant", "*S-1-1-0:(OI)(CI)(R)"],
            check=False, capture_output=True,
        )
        assert result.returncode == 0
        monkeypatch.setitem(foundation._config, "BACKUP_DIR", unsafe)
        monkeypatch.setitem(
            foundation._config, "BACKUP_MANIFEST", unsafe / "manifest.json",
        )

        assert backup.backup_snapshot([], today=date(2026, 3, 9)) == 0
        assert not (unsafe / "daily").exists()

    def test_snapshot_sunday_goes_to_weekly(self, mock_backup_env):
        state_dir  = foundation._config["STATE_DIR"]
        config_dir = foundation._config["CONFIG_DIR"]
        self._seed_age_files(state_dir, config_dir)
        registry = self._make_registry(state_dir, ["immigration", "finance"])
        backup.backup_snapshot(registry, today=date(2026, 3, 8))
        assert (foundation._config["BACKUP_DIR"] / "weekly" / "2026-03-08.zip").exists()
        assert not (foundation._config["BACKUP_DIR"] / "daily" / "2026-03-08.zip").exists()

    def test_snapshot_month_end_goes_to_monthly(self, mock_backup_env):
        state_dir  = foundation._config["STATE_DIR"]
        config_dir = foundation._config["CONFIG_DIR"]
        self._seed_age_files(state_dir, config_dir)
        registry = self._make_registry(state_dir, ["immigration", "finance"])
        backup.backup_snapshot(registry, today=date(2026, 2, 28))
        assert (foundation._config["BACKUP_DIR"] / "monthly" / "2026-02-28.zip").exists()

    def test_snapshot_dec31_goes_to_yearly(self, mock_backup_env):
        state_dir  = foundation._config["STATE_DIR"]
        config_dir = foundation._config["CONFIG_DIR"]
        self._seed_age_files(state_dir, config_dir)
        registry = self._make_registry(state_dir, ["immigration", "finance"])
        backup.backup_snapshot(registry, today=date(2025, 12, 31))
        assert (foundation._config["BACKUP_DIR"] / "yearly" / "2025-12-31.zip").exists()

    def test_snapshot_writes_outer_manifest_with_checksum(self, mock_backup_env):
        state_dir  = foundation._config["STATE_DIR"]
        config_dir = foundation._config["CONFIG_DIR"]
        self._seed_age_files(state_dir, config_dir)
        registry = self._make_registry(state_dir, ["immigration", "finance"])
        backup.backup_snapshot(registry, today=date(2026, 3, 9))
        m = backup._load_manifest()
        key = "daily/2026-03-09.zip"
        assert key in m["snapshots"]
        meta = m["snapshots"][key]
        assert len(meta["sha256"]) == 64
        assert meta["tier"] == "daily"
        assert meta["date"] == "2026-03-09"
        assert meta["file_count"] == 2

    def test_snapshot_zip_contains_internal_manifest(self, mock_backup_env):
        state_dir  = foundation._config["STATE_DIR"]
        config_dir = foundation._config["CONFIG_DIR"]
        self._seed_age_files(state_dir, config_dir)
        registry = self._make_registry(state_dir, ["immigration", "finance"])
        backup.backup_snapshot(registry, today=date(2026, 3, 9))
        zip_path = foundation._config["BACKUP_DIR"] / "daily" / "2026-03-09.zip"
        with zipfile.ZipFile(str(zip_path), "r") as zf:
            assert "manifest.json" in zf.namelist()

    def test_snapshot_is_atomic_no_tmp_remains(self, mock_backup_env):
        state_dir  = foundation._config["STATE_DIR"]
        config_dir = foundation._config["CONFIG_DIR"]
        self._seed_age_files(state_dir, config_dir)
        registry = self._make_registry(state_dir, ["immigration", "finance"])
        backup.backup_snapshot(registry, today=date(2026, 3, 9))
        assert list(foundation._config["BACKUP_DIR"].rglob("*.tmp")) == []

    def test_snapshot_preserves_valid_encrypted_file(self, mock_backup_env):
        state_dir  = foundation._config["STATE_DIR"]
        (state_dir / "immigration.md.age").write_bytes(_fake_age_bytes("immigration"))
        registry = [
            {"name": "immigration", "source_type": "state_encrypted",
             "source_path": state_dir / "immigration.md.age",
             "restore_path": "state/immigration.md.age"},
        ]
        count = backup.backup_snapshot(registry, today=date(2026, 3, 9))
        assert count == 1

    def test_snapshot_returns_zero_when_no_files(self, mock_backup_env):
        state_dir = foundation._config["STATE_DIR"]
        registry = [
            {"name": "finance", "source_type": "state_encrypted",
             "source_path": state_dir / "finance.md.age",
             "restore_path": "state/finance.md.age"},
        ]
        count = backup.backup_snapshot(registry, today=date(2026, 3, 9))
        assert count == 0

    def test_snapshot_rejects_partial_inventory_with_corrupt_age(self, mock_backup_env):
        """A corrupt .age file prevents publishing a partial registry snapshot."""
        state_dir = foundation._config["STATE_DIR"]
        # Write a corrupt sample file.
        (state_dir / "immigration.md.age").write_text("broken-sample")
        # Write a valid file to ensure mixed-health registries still work
        (state_dir / "finance.md.age").write_bytes(_fake_age_bytes("finance"))
        registry = [
            {"name": "immigration", "source_type": "state_encrypted",
             "source_path": state_dir / "immigration.md.age",
             "restore_path": "state/immigration.md.age"},
            {"name": "finance", "source_type": "state_encrypted",
             "source_path": state_dir / "finance.md.age",
             "restore_path": "state/finance.md.age"},
        ]
        count = backup.backup_snapshot(registry, today=date(2026, 3, 9))
        assert count == 0
        assert not (foundation._config["BACKUP_DIR"] / "daily" / "2026-03-09.zip").exists()


# ---------------------------------------------------------------------------
# §4 Pruning
# ---------------------------------------------------------------------------

class TestBackupCapacity:
    @pytest.mark.parametrize("catalog_fails", [False, True])
    def test_windows_publishes_without_hard_linking(self, mock_backup_env, monkeypatch, catalog_fails):
        source = foundation._config["STATE_DIR"] / "finance.md.age"
        source.write_bytes(_fake_age_bytes("Windows ZIP"))
        registry = [{
            "name": "finance", "source_type": "state_encrypted",
            "source_path": source, "restore_path": "state/finance.md.age",
        }]
        monkeypatch.setattr(backup, "_archive_recoverable", lambda *_args: True)
        monkeypatch.setitem(backup.GFS_RETENTION, "daily", 1)
        assert backup.backup_snapshot(registry, today=date(2026, 3, 6)) == 1
        renames = []

        def windows_rename(staged, destination):
            if destination.exists():
                raise FileExistsError(destination)
            renames.append(destination.name)
            os.rename(staged, destination)

        monkeypatch.setattr(backup_policy, "os", SimpleNamespace(name="nt"))
        monkeypatch.setattr(Path, "rename", windows_rename)
        if catalog_fails:
            monkeypatch.setattr(backup, "_save_manifest_unlocked",
                                MagicMock(side_effect=OSError("catalog is locked")))

        assert backup.backup_snapshot(registry, today=date(2026, 3, 9)) == (0 if catalog_fails else 1)
        assert renames == ["2026-03-09.zip"]
        date_kept = "2026-03-06" if catalog_fails else "2026-03-09"
        assert set(backup._load_manifest()["snapshots"]) == {f"daily/{date_kept}.zip"}
        assert [path.stem for path in foundation._config["BACKUP_DIR"].rglob("*.zip")] == [date_kept]

    def test_retires_only_oldest_archive_from_published_tier(self, mock_backup_env, monkeypatch):
        monkeypatch.setitem(backup.GFS_RETENTION, "daily", 2)
        monkeypatch.setattr(backup, "_archive_recoverable", lambda *_args: True)
        registry = [{
            "name": "finance", "source_type": "state_encrypted",
            "source_path": foundation._config["STATE_DIR"] / "finance.md.age",
            "restore_path": "state/finance.md.age",
        }]
        registry[0]["source_path"].write_bytes(_fake_age_bytes("backup rotation"))
        root = foundation._config["BACKUP_DIR"]
        for day in (6, 7, 8, 9):
            assert backup.backup_snapshot(registry, today=date(2026, 3, day)) == 1
        expected = {"daily/2026-03-07.zip", "daily/2026-03-09.zip", "weekly/2026-03-08.zip"}
        assert {p.relative_to(root).as_posix() for p in root.rglob("*.zip")} == expected
        assert backup._load_manifest()["snapshots"].keys() == expected

    def test_quarterly_snapshot_can_be_restored_by_date(self, mock_backup_env):
        source = foundation._config["STATE_DIR"] / "finance.md.age"
        source.write_bytes(_fake_age_bytes("quarterly backup"))
        registry = [{
            "name": "finance", "source_type": "state_encrypted",
            "source_path": source, "restore_path": "state/finance.md.age",
        }]
        assert backup.backup_snapshot(registry, today=date(2026, 3, 31)) == 1
        backup.do_restore(date_str="2026-03-31", dry_run=True)

    @pytest.mark.parametrize("quarter_end", [date(2026, 3, 31), date(2026, 6, 30), date(2026, 9, 30)])
    def test_quarter_end_is_quarterly(self, quarter_end):
        assert backup._get_backup_tier(quarter_end) == "quarterly"

    def test_same_day_archive_is_preserved(self, mock_backup_env):
        root = foundation._config["BACKUP_DIR"]
        daily = root / "daily"
        daily.mkdir(parents=True, exist_ok=True)
        existing = daily / "2026-03-09.zip"
        existing.write_bytes(b"existing archive")
        assert backup.backup_snapshot([], today=date(2026, 3, 9)) == backup.BACKUP_DEFERRED
        assert existing.read_bytes() == b"existing archive"


# ---------------------------------------------------------------------------
# §5 Validate Backup
# ---------------------------------------------------------------------------

class TestValidateBackup:
    """do_validate_backup — ZIP-based validation: happy path and all failure modes."""

    def _seed_zip(self, backup_dir,
                  tier="daily", date_str="2026-03-13",
                  source_type="state_encrypted", restore_path="state/immigration.md.age",
                  arc_path="state/immigration.md.age", name="immigration",
                  content=b"encrypted-content"):
        zip_path = _create_test_zip(backup_dir, tier, date_str, {
            arc_path: (content, source_type, restore_path, name),
        })
        sha256 = backup._file_sha256(zip_path)
        m = backup._load_manifest()
        m["snapshots"][f"{tier}/{date_str}.zip"] = {
            "created": f"{date_str}T00:00:00+00:00", "date": date_str, "tier": tier,
            "sha256": sha256, "size": zip_path.stat().st_size, "file_count": 1,
        }
        backup._save_manifest(m)
        return zip_path

    def test_validate_ok_happy_path(self, mock_backup_env, capsys):
        backup_dir = foundation._config["BACKUP_DIR"]
        self._seed_zip(backup_dir)

        with patch("backup.check_age_installed", return_value=True), \
             patch("backup.get_private_key", return_value="mock-key"), \
             patch("backup._age_decrypt_bytes", return_value=_good_markdown()):
            backup.do_validate_backup()

        out = capsys.readouterr().out
        assert "\u2713" in out
        assert "valid" in out.lower()
        assert backup._load_manifest()["last_validate"] is not None

    def test_validation_rejects_a_required_registry_member_missing_from_archive(
        self, mock_backup_env, capsys,
    ):
        backup_dir = foundation._config["BACKUP_DIR"]
        zip_path = self._seed_zip(backup_dir)
        required = foundation._config["STATE_DIR"] / "required.md"
        required.write_text("synthetic")
        registry = [{
            "name": "required",
            "source_type": "state_plain",
            "source_path": required,
            "restore_path": "state/required.md",
        }]

        with (
            patch("backup.check_age_installed", return_value=True),
            patch("backup.get_private_key", return_value="mock-key"),
            pytest.raises(SystemExit),
        ):
            backup.do_validate_backup(registry=registry)

        assert "MANIFEST COVERAGE FAIL" in capsys.readouterr().out
        assert zip_path.exists()

    def test_validate_fails_checksum_mismatch(self, mock_backup_env, capsys):
        backup_dir = foundation._config["BACKUP_DIR"]
        zip_path = self._seed_zip(backup_dir)
        zip_path.write_bytes(b"corrupted zip contents!!")

        with patch("backup.check_age_installed", return_value=True), \
             patch("backup.get_private_key", return_value="mock-key"), \
             pytest.raises(SystemExit):
            backup.do_validate_backup()

        assert "CHECKSUM" in capsys.readouterr().out

    def test_validate_fails_missing_file_in_zip(self, mock_backup_env, capsys):
        backup_dir = foundation._config["BACKUP_DIR"]
        tier_dir = backup_dir / "daily"
        tier_dir.mkdir(parents=True, exist_ok=True)
        zip_path = tier_dir / "2026-03-13.zip"
        with zipfile.ZipFile(str(zip_path), "w") as zf:
            zf.writestr("manifest.json", json.dumps({
                "artha_backup_version": "2", "created": "2026-03-13T00:00:00Z",
                "date": "2026-03-13", "tier": "daily",
                "files": {"state/immigration.md.age": {
                    "sha256": "a" * 64, "size": 100,
                    "source_type": "state_encrypted",
                    "restore_path": "state/immigration.md.age",
                    "name": "immigration",
                }},
            }))
        sha256 = backup._file_sha256(zip_path)
        m = backup._load_manifest()
        m["snapshots"]["daily/2026-03-13.zip"] = {
            "date": "2026-03-13", "tier": "daily", "sha256": sha256,
            "size": zip_path.stat().st_size, "file_count": 1,
        }
        backup._save_manifest(m)

        with patch("backup.check_age_installed", return_value=True), \
             patch("backup.get_private_key", return_value="mock-key"), \
             pytest.raises(SystemExit):
            backup.do_validate_backup()

        assert "MANIFEST COVERAGE FAIL" in capsys.readouterr().out

    def test_validate_fails_decrypt_error(self, mock_backup_env, capsys):
        backup_dir = foundation._config["BACKUP_DIR"]
        self._seed_zip(backup_dir)

        with patch("backup.check_age_installed", return_value=True), \
             patch("backup.get_private_key", return_value="mock-key"), \
             patch("backup._age_decrypt_bytes", side_effect=RuntimeError("synthetic decrypt failure")), \
             pytest.raises(SystemExit):
            backup.do_validate_backup()

        assert "DECRYPT" in capsys.readouterr().out

    def test_validate_fails_empty_content(self, mock_backup_env, capsys):
        backup_dir = foundation._config["BACKUP_DIR"]
        self._seed_zip(backup_dir)

        with patch("backup.check_age_installed", return_value=True), \
             patch("backup.get_private_key", return_value="mock-key"), \
             patch("backup._age_decrypt_bytes", return_value=b""), \
             pytest.raises(SystemExit):
            backup.do_validate_backup()

        assert "EMPTY" in capsys.readouterr().out

    def test_validate_fails_no_yaml_frontmatter(self, mock_backup_env, capsys):
        backup_dir = foundation._config["BACKUP_DIR"]
        self._seed_zip(backup_dir)

        with patch("backup.check_age_installed", return_value=True), \
             patch("backup.get_private_key", return_value="mock-key"), \
             patch("backup._age_decrypt_bytes",
                   return_value=("NO FRONTMATTER HERE\n" + "word " * 50).encode()), \
             pytest.raises(SystemExit):
            backup.do_validate_backup()

        assert "YAML" in capsys.readouterr().out

    def test_validate_fails_too_short(self, mock_backup_env, capsys):
        backup_dir = foundation._config["BACKUP_DIR"]
        self._seed_zip(backup_dir)

        with patch("backup.check_age_installed", return_value=True), \
             patch("backup.get_private_key", return_value="mock-key"), \
             patch("backup._age_decrypt_bytes", return_value=b"---\ndata: ok\n---\nfew words only"), \
             pytest.raises(SystemExit):
            backup.do_validate_backup()

        assert "SHORT" in capsys.readouterr().out.upper()

    def test_validate_domain_filter(self, mock_backup_env):
        backup_dir = foundation._config["BACKUP_DIR"]
        zip_path = _create_test_zip(backup_dir, "daily", "2026-03-13", {
            "state/immigration.md.age": (b"broken-sample", "state_encrypted", "state/immigration.md.age", "immigration"),
            "state/finance.md.age":     (b"enc-fin", "state_encrypted", "state/finance.md.age",     "finance"),
        })
        sha256 = backup._file_sha256(zip_path)
        m = backup._load_manifest()
        m["snapshots"]["daily/2026-03-13.zip"] = {
            "date": "2026-03-13", "tier": "daily", "sha256": sha256,
            "size": zip_path.stat().st_size, "file_count": 2,
        }
        backup._save_manifest(m)

        with patch("backup.check_age_installed", return_value=True), \
             patch("backup.get_private_key", return_value="mock-key"), \
             patch("backup._age_decrypt_bytes", return_value=_good_markdown()) as mock_d:
            backup.do_validate_backup(domain="immigration")
            assert mock_d.call_count == 1

    def test_validate_no_backups_exits_unsuccessfully(self, mock_backup_env, capsys):
        # Remove the pre-seeded manifest snapshots
        backup._save_manifest({"last_validate": None, "snapshots": {}})
        with patch("backup.check_age_installed", return_value=True), \
             patch("backup.get_private_key", return_value="mock-key"), \
             pytest.raises(SystemExit) as error:
            backup.do_validate_backup()

        assert error.value.code == 1
        assert "No backups" in capsys.readouterr().out
        assert backup._load_manifest()["last_validate_errors"] == 1

    def test_validation_never_replaces_a_corrupt_catalog_with_empty_history(
        self, mock_backup_env,
    ):
        manifest_path = foundation._config["BACKUP_MANIFEST"]
        original = b"{ broken catalog; preserve for recovery }"
        manifest_path.write_bytes(original)
        with (
            patch("backup.check_age_installed", return_value=True),
            patch("backup.get_private_key", return_value="synthetic-key"),
            pytest.raises((SystemExit, RuntimeError)),
        ):
            backup.do_validate_backup()
        assert manifest_path.read_bytes() == original

    @pytest.mark.parametrize("defect", [
        "empty_files", "missing_files", "invalid_files", "invalid_metadata",
        "catalog_count", "catalog_boolean", "extra_entry", "duplicate_entry",
        "missing_zip_checksum", "missing_file_checksum",
        "invalid_manifest", "invalid_json", "invalid_zip",
    ])
    def test_validation_requires_nonempty_complete_integrity_coverage(
        self, mock_backup_env, defect,
    ):
        zip_path = self._seed_zip(foundation._config["BACKUP_DIR"])
        with zipfile.ZipFile(zip_path) as archive:
            internal = json.loads(archive.read("manifest.json"))
        member = "state/immigration.md.age"
        if defect == "empty_files":
            internal["files"] = {}
        elif defect == "missing_files":
            del internal["files"]
        elif defect == "invalid_files":
            internal["files"] = [member]
        elif defect == "invalid_metadata":
            internal["files"][member] = None
        elif defect == "missing_file_checksum":
            del internal["files"][member]["sha256"]
        elif defect == "invalid_manifest":
            internal = []
        with zipfile.ZipFile(zip_path, "w") as archive:
            archive.writestr(member, b"encrypted-content")
            archive.writestr(
                "manifest.json", "not-json" if defect == "invalid_json" else json.dumps(internal),
            )
            if defect == "extra_entry":
                archive.writestr("state/unlisted.md.age", b"unlisted-ciphertext")
            elif defect == "duplicate_entry":
                with pytest.warns(UserWarning, match="Duplicate name"):
                    archive.writestr(member, b"encrypted-content")
        if defect == "invalid_zip":
            zip_path.write_bytes(b"not-a-zip")
        manifest = backup._load_manifest()
        previous = "2026-01-01T00:00:00+00:00"
        manifest["last_validate"] = previous
        catalog = manifest["snapshots"]["daily/2026-03-13.zip"]
        catalog["sha256"] = backup._file_sha256(zip_path)
        if defect == "catalog_count":
            catalog["file_count"] = 2
        elif defect == "catalog_boolean":
            catalog["file_count"] = True
        elif defect == "missing_zip_checksum":
            del catalog["sha256"]
        backup._save_manifest(manifest)

        with (
            patch("backup.check_age_installed", return_value=True),
            patch("backup.get_private_key", return_value="synthetic-key"),
            patch("backup._age_decrypt_bytes", return_value=_good_markdown()) as decrypt,
            pytest.raises(SystemExit) as error,
        ):
            backup.do_validate_backup()
        decrypt.assert_not_called()
        assert error.value.code == 1
        result = backup._load_manifest()
        assert result["last_validate"] == previous
        assert result["last_validate_errors"] >= 1

    @pytest.mark.parametrize("domain,fail_one", [(None, True), ("immigration", False)])
    def test_partial_or_filtered_validation_does_not_advance_full_success(
        self, mock_backup_env, domain, fail_one,
    ):
        backup_dir = foundation._config["BACKUP_DIR"]
        zip_path = _create_test_zip(backup_dir, "daily", "2026-03-13", {
            "state/immigration.md.age": (b"broken-sample", "state_encrypted", "state/immigration.md.age", "immigration"),
            "state/finance.md.age": (b"enc-fin", "state_encrypted", "state/finance.md.age", "finance"),
        })
        manifest = backup._load_manifest()
        previous = "2026-01-01T00:00:00+00:00"
        manifest["last_validate"] = previous
        manifest["snapshots"]["daily/2026-03-13.zip"] = {
            "date": "2026-03-13", "tier": "daily", "sha256": backup._file_sha256(zip_path),
            "size": zip_path.stat().st_size, "file_count": 2,
        }
        backup._save_manifest(manifest)

        def decrypt(_identity, ciphertext):
            if fail_one and ciphertext == b"enc-fin":
                raise RuntimeError("synthetic decrypt failure")
            return _good_markdown()

        with (
            patch("backup.check_age_installed", return_value=True),
            patch("backup.get_private_key", return_value="synthetic-key"),
            patch("backup._age_decrypt_bytes", side_effect=decrypt),
        ):
            if fail_one:
                with pytest.raises(SystemExit) as error:
                    backup.do_validate_backup(domain=domain)
                assert error.value.code == 1
            else:
                backup.do_validate_backup(domain=domain)

        current = backup._load_manifest()
        assert current["last_validate"] == previous
        if fail_one:
            assert current["last_validate_errors"] == 1


# ---------------------------------------------------------------------------
# §6 Backup Status
# ---------------------------------------------------------------------------

class TestBackupStatus:
    def test_status_shows_never_when_no_backups(self, mock_backup_env, capsys):
        backup._save_manifest({"last_validate": None, "snapshots": {}})
        backup.do_backup_status()
        out = capsys.readouterr().out
        assert "NEVER" in out or "No backups" in out

    def test_status_shows_tiers(self, mock_backup_env, capsys):
        backup_dir = foundation._config["BACKUP_DIR"]
        m = backup._load_manifest()
        for tier, d in [("daily", "2026-03-13"), ("weekly", "2026-03-08"),
                        ("monthly", "2026-02-28"), ("yearly", "2025-12-31")]:
            (backup_dir / tier).mkdir(parents=True, exist_ok=True)
            z = backup_dir / tier / f"{d}.zip"
            with zipfile.ZipFile(str(z), "w") as zf:
                zf.writestr("manifest.json", json.dumps({"date": d, "tier": tier, "files": {}}))
            m["snapshots"][f"{tier}/{d}.zip"] = {
                "date": d, "tier": tier, "file_count": 5,
                "sha256": "a" * 64, "size": 1024,
            }
        backup._save_manifest(m)
        backup.do_backup_status()
        out = capsys.readouterr().out
        assert "DAILY" in out
        assert "WEEKLY" in out
        assert "MONTHLY" in out
        assert "YEARLY" in out

    def test_status_warns_when_validation_overdue(self, mock_backup_env, capsys):
        old_ts = (datetime.now(timezone.utc) - timedelta(days=40)).isoformat(timespec="seconds")
        m = backup._load_manifest()
        m["last_validate"] = old_ts
        backup._save_manifest(m)
        backup.do_backup_status()
        out = capsys.readouterr().out
        assert "overdue" in out.lower() or "\u26a0" in out


# ---------------------------------------------------------------------------
# §7 Backup Registry
# ---------------------------------------------------------------------------

class TestBackupRegistry:
    """load_backup_registry reads user_profile.yaml and returns correct entries."""

    def _write_profile(self, config_dir, state_files, config_files=None):
        import yaml as _yaml
        profile = {"backup": {"state_files": state_files, "config_files": config_files or []}}
        profile_path = config_dir / "user_profile.yaml"
        profile_path.parent.mkdir(parents=True, exist_ok=True)
        profile_path.write_text(_yaml.dump(profile), encoding="utf-8")

    def test_loads_sensitive_state_entries(self, mock_backup_env):
        config_dir = foundation._config["CONFIG_DIR"]
        foundation._config["STATE_DIR"]
        self._write_profile(config_dir, [
            {"name": "finance", "sensitive": True},
            {"name": "health", "sensitive": True},
        ])
        entries = backup.load_backup_registry()
        names = {e["name"] for e in entries}
        assert "finance" in names
        assert "health" in names
        for e in entries:
            assert e["source_type"] == "state_encrypted"
            assert str(e["source_path"]).endswith(".md.age")
            assert e["restore_path"].endswith(".md.age")

    def test_loads_plain_state_entries(self, mock_backup_env):
        config_dir = foundation._config["CONFIG_DIR"]
        self._write_profile(config_dir, [
            {"name": "goals", "sensitive": False},
            {"name": "home", "sensitive": False},
        ])
        entries = backup.load_backup_registry()
        for e in entries:
            assert e["source_type"] == "state_plain"
            assert str(e["source_path"]).endswith(".md")
            assert e["restore_path"] == f"state/{e['name']}.md"

    def test_loads_config_entries(self, mock_backup_env):
        config_dir = foundation._config["CONFIG_DIR"]
        self._write_profile(config_dir, [], ["config/user_profile.yaml", "config/routing.yaml"])
        entries = backup.load_backup_registry()
        names = {e["name"] for e in entries}
        assert "cfg__config__user_profile_yaml" in names
        assert "cfg__config__routing_yaml" in names
        for e in entries:
            assert e["source_type"] == "config"
            assert e["restore_path"].startswith("config/")

    def test_fallback_when_no_profile(self, mock_backup_env):
        # No user_profile.yaml — only settings.md from fixture → fallback to SENSITIVE_FILES
        entries = backup.load_backup_registry()
        entry_names = {e["name"] for e in entries}
        for domain, _ext in foundation._normalize_sensitive_files(foundation._config["SENSITIVE_FILES"]):
            assert domain in entry_names
        for e in entries:
            assert e["source_type"] == "state_encrypted"

    def test_fallback_when_no_backup_section(self, mock_backup_env):
        import yaml as _yaml
        config_dir = foundation._config["CONFIG_DIR"]
        profile_path = config_dir / "user_profile.yaml"
        profile_path.parent.mkdir(parents=True, exist_ok=True)
        profile_path.write_text(_yaml.dump({"family": {"name": "Test"}}), encoding="utf-8")
        entries = backup.load_backup_registry()
        entry_names = {e["name"] for e in entries}
        for domain, _ext in foundation._normalize_sensitive_files(foundation._config["SENSITIVE_FILES"]):
            assert domain in entry_names

    def test_all_31_state_files_present_in_full_registry(self, mock_backup_env):
        """A full registry with 31 state + 4 config entries is loaded correctly."""
        config_dir = foundation._config["CONFIG_DIR"]
        state_files = (
            [{"name": n, "sensitive": True}
             for n in ["immigration", "finance", "insurance", "estate", "health",
                       "vehicle", "contacts", "occasions", "audit"]] +
            [{"name": n, "sensitive": False}
             for n in ["boundary", "calendar", "comms", "dashboard", "decisions",
                       "digital", "employment", "goals", "health-check",
                       "state_a", "home", "kids", "learning", "memory",
                       "state_b", "open_items", "scenarios", "shopping",
                       "social", "travel", "work-calendar", "state_c"]]
        )
        config_files = [
            "config/user_profile.yaml", "config/routing.yaml",
            "config/connectors.yaml",   "config/artha_config.yaml",
        ]
        self._write_profile(config_dir, state_files, config_files)
        entries = backup.load_backup_registry()
        assert len(entries) == len(state_files) + len(config_files)
        sensitive_count = sum(1 for e in entries if e["source_type"] == "state_encrypted")
        plain_count     = sum(1 for e in entries if e["source_type"] == "state_plain")
        config_count    = sum(1 for e in entries if e["source_type"] == "config")
        assert sensitive_count == 9
        assert plain_count     == 22
        assert config_count    == 4

    def test_native_action_queue_path_is_included_once(self, mock_backup_env, monkeypatch):
        queue = foundation._config["ARTHA_DIR"].parent / "native-private" / "actions.db"
        queue.parent.mkdir(parents=True)
        queue.write_bytes(b"SYNTHETIC-SQLITE")
        monkeypatch.setenv("ARTHA_LOCAL_DB", str(queue))

        entries = backup.load_backup_registry()
        matches = [entry for entry in entries if entry["source_path"] == queue]

        assert len(matches) == 1
        assert matches[0]["source_type"] == "local_db"
        assert matches[0]["restore_path"] == ".artha-local/actions.db"

    def test_native_action_queue_inventory_error_is_not_silenced(
        self, mock_backup_env, monkeypatch,
    ):
        queue = foundation._config["ARTHA_DIR"].parent / "native-private" / "actions.db"
        monkeypatch.setenv("ARTHA_LOCAL_DB", str(queue))
        real_lstat = Path.lstat

        def denied(path):
            if path == queue:
                raise PermissionError("synthetic denied queue")
            return real_lstat(path)

        monkeypatch.setattr(Path, "lstat", denied)

        with pytest.raises(PermissionError, match="synthetic denied queue"):
            backup.load_backup_registry()

    def test_action_queue_restore_destination_uses_host_resolver(
        self, mock_backup_env, monkeypatch,
    ):
        queue = foundation._config["ARTHA_DIR"].parent / "native-private" / "actions.db"
        monkeypatch.setenv("ARTHA_LOCAL_DB", str(queue))

        assert backup._restore_destination(
            foundation._config["ARTHA_DIR"], ".artha-local/actions.db",
        ) == queue


# ---------------------------------------------------------------------------
# §8 Snapshot: plain state + config file handling
# ---------------------------------------------------------------------------

class TestBackupSnapshotComprehensive:
    """backup_snapshot encrypts plain/config on-the-fly and stores them inside the ZIP."""

    def _write_profile(self, config_dir, state_files, config_files=None):
        import yaml as _yaml
        profile = {"backup": {"state_files": state_files, "config_files": config_files or []}}
        p = config_dir / "user_profile.yaml"
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(_yaml.dump(profile), encoding="utf-8")

    def test_plain_state_file_is_encrypted_into_backup(self, mock_backup_env):
        foundation._config["CONFIG_DIR"]
        state_dir  = foundation._config["STATE_DIR"]
        (state_dir / "goals.md").write_text("---\n# Goals\nword " * 40)
        today = date(2026, 3, 9)
        registry = [
            {"name": "goals", "source_type": "state_plain",
             "source_path": state_dir / "goals.md",
             "restore_path": "state/goals.md"},
        ]

        def fake_encrypt(pk, src, dst):
            dst.write_bytes(b"encrypted-goals")
            return True

        with patch("backup.get_public_key", return_value="age1mock"), \
             patch("backup.age_encrypt", side_effect=fake_encrypt):
            count = backup.backup_snapshot(registry, today=today)

        assert count == 1
        zip_path = foundation._config["BACKUP_DIR"] / "daily" / "2026-03-09.zip"
        assert zip_path.exists()
        with zipfile.ZipFile(str(zip_path), "r") as zf:
            internal = json.loads(zf.read("manifest.json"))
        assert "state/goals.md" in internal["files"]
        meta = internal["files"]["state/goals.md"]
        assert meta["source_type"] == "state_plain"
        assert meta["restore_path"] == "state/goals.md"
        assert meta["data"]["entry"].startswith("payload/")

    def test_config_file_is_encrypted_into_backup(self, mock_backup_env):
        config_dir = foundation._config["CONFIG_DIR"]
        foundation._config["ARTHA_DIR"]
        (config_dir / "artha_config.yaml").write_text("todo_lists:\n  general: abc123\n")
        today = date(2026, 3, 9)
        registry = [
            {"name": "cfg__config__artha_config_yaml", "source_type": "config",
             "source_path": config_dir / "artha_config.yaml",
             "restore_path": "config/artha_config.yaml"},
        ]

        def fake_encrypt(pk, src, dst):
            dst.write_bytes(b"encrypted-config")
            return True

        with patch("backup.get_public_key", return_value="age1mock"), \
             patch("backup.age_encrypt", side_effect=fake_encrypt):
            count = backup.backup_snapshot(registry, today=today)

        assert count == 1
        zip_path = foundation._config["BACKUP_DIR"] / "daily" / "2026-03-09.zip"
        with zipfile.ZipFile(str(zip_path), "r") as zf:
            internal = json.loads(zf.read("manifest.json"))
        assert "config/artha_config.yaml" in internal["files"]
        meta = internal["files"]["config/artha_config.yaml"]
        assert meta["source_type"] == "config"
        assert meta["restore_path"] == "config/artha_config.yaml"

    def test_plain_file_skipped_when_no_pubkey(self, mock_backup_env):
        state_dir = foundation._config["STATE_DIR"]
        (state_dir / "goals.md").write_text("---\n# Goals\n")
        registry = [
            {"name": "goals", "source_type": "state_plain",
             "source_path": state_dir / "goals.md",
             "restore_path": "state/goals.md"},
        ]
        with patch("backup.get_public_key", side_effect=SystemExit(1)):
            count = backup.backup_snapshot(registry, today=date(2026, 3, 9))
        assert count == 0

    def test_mixed_registry_backs_up_all_types(self, mock_backup_env):
        state_dir  = foundation._config["STATE_DIR"]
        config_dir = foundation._config["CONFIG_DIR"]
        (state_dir / "finance.md.age").write_bytes(_fake_age_bytes("finance"))
        (state_dir / "goals.md").write_text("---\n# Goals\n")
        (config_dir / "artha_config.yaml").write_text("todo_lists:\n  general: abc\n")

        registry = [
            {"name": "finance", "source_type": "state_encrypted",
             "source_path": state_dir / "finance.md.age",
             "restore_path": "state/finance.md.age"},
            {"name": "goals", "source_type": "state_plain",
             "source_path": state_dir / "goals.md",
             "restore_path": "state/goals.md"},
            {"name": "cfg__config__artha_config_yaml", "source_type": "config",
             "source_path": config_dir / "artha_config.yaml",
             "restore_path": "config/artha_config.yaml"},
        ]

        def fake_encrypt(pk, src, dst):
            dst.write_bytes(b"encrypted")
            return True

        with patch("backup.get_public_key", return_value="age1mock"), \
             patch("backup.age_encrypt", side_effect=fake_encrypt):
            count = backup.backup_snapshot(registry, today=date(2026, 3, 9))

        assert count == 3
        zip_path = foundation._config["BACKUP_DIR"] / "daily" / "2026-03-09.zip"
        with zipfile.ZipFile(str(zip_path), "r") as zf:
            internal = json.loads(zf.read("manifest.json"))
        assert "state/finance.md.age" in internal["files"]
        assert "state/goals.md" in internal["files"]
        assert "config/artha_config.yaml" in internal["files"]

    def test_manifest_entry_has_restore_path_and_source_type(self, mock_backup_env):
        state_dir = foundation._config["STATE_DIR"]
        (state_dir / "immigration.md.age").write_bytes(_fake_age_bytes("immigration"))
        registry = [
            {"name": "immigration", "source_type": "state_encrypted",
             "source_path": state_dir / "immigration.md.age",
             "restore_path": "state/immigration.md.age"},
        ]
        backup.backup_snapshot(registry, today=date(2026, 3, 9))
        m = backup._load_manifest()
        key = "daily/2026-03-09.zip"
        assert key in m["snapshots"]
        zip_path = foundation._config["BACKUP_DIR"] / key
        with zipfile.ZipFile(str(zip_path), "r") as zf:
            internal = json.loads(zf.read("manifest.json"))
        meta = internal["files"]["state/immigration.md.age"]
        assert meta["source_type"]  == "state_encrypted"
        assert meta["restore_path"] == "state/immigration.md.age"


# ---------------------------------------------------------------------------
# §9 Restore (catalog-based)
# ---------------------------------------------------------------------------

class TestRestore:
    """do_restore finds the right ZIP from the catalog and reconstructs files."""

    def _seed_zip(self, backup_dir, tier="daily", date_str="2026-03-14"):
        files_dict = {
            "state/immigration.md.age": (b"broken-sample", "state_encrypted", "state/immigration.md.age", "immigration"),
            "state/goals.md.age":       (b"enc-goals", "state_plain",    "state/goals.md",           "goals"),
            "config/user_profile.yaml.age": (b"enc-cfg", "config",       "config/user_profile.yaml", "cfg_user_profile"),
        }
        zip_path = _create_test_zip(backup_dir, tier, date_str, files_dict)
        sha256 = backup._file_sha256(zip_path)
        m = backup._load_manifest()
        m["snapshots"][f"{tier}/{date_str}.zip"] = {
            "created": f"{date_str}T00:00:00+00:00", "date": date_str, "tier": tier,
            "sha256": sha256, "size": zip_path.stat().st_size, "file_count": 3,
        }
        backup._save_manifest(m)
        return zip_path

    def test_restore_dry_run_lists_files_without_writing(self, mock_backup_env, capsys):
        backup_dir = foundation._config["BACKUP_DIR"]
        self._seed_zip(backup_dir)
        with patch("backup.check_age_installed", return_value=True), \
             patch("backup.get_private_key", return_value="mock-priv"), \
             patch("backup.age_decrypt", return_value=True):
            backup.do_restore(date_str="2026-03-14", dry_run=True)

        out = capsys.readouterr().out
        assert "DRY RUN" in out
        assert "state/immigration.md.age" in out
        assert not (foundation._config["STATE_DIR"] / "immigration.md.age").exists()

    def test_restore_state_encrypted_copies_age_file(self, mock_backup_env):
        backup_dir = foundation._config["BACKUP_DIR"]
        self._seed_zip(backup_dir)
        with patch("backup.check_age_installed", return_value=True), \
             patch("backup.get_private_key", return_value="mock-priv"), \
             patch("backup._age_decrypt_bytes", side_effect=[
                 _good_markdown(), _good_markdown(), b"age_recipient: age1xxx\n",
             ]):
            backup.do_restore(date_str="2026-03-14", confirm=True)

        restored = foundation._config["STATE_DIR"] / "immigration.md.age"
        assert restored.exists()
        assert restored.read_bytes() == b"broken-sample"

    def test_restore_state_plain_decrypts_file(self, mock_backup_env):
        backup_dir = foundation._config["BACKUP_DIR"]
        self._seed_zip(backup_dir)

        with patch("backup.check_age_installed", return_value=True), \
             patch("backup.get_private_key", return_value="mock-priv"), \
             patch("backup._age_decrypt_bytes", side_effect=[
                 _good_markdown(), _good_markdown(), b"age_recipient: age1xxx\n",
             ]):
            backup.do_restore(date_str="2026-03-14", confirm=True)

        restored = foundation._config["STATE_DIR"] / "goals.md"
        assert restored.exists()
        assert restored.read_bytes() == _good_markdown()

    def test_restore_config_decrypts_to_config_dir(self, mock_backup_env):
        backup_dir = foundation._config["BACKUP_DIR"]
        self._seed_zip(backup_dir)

        with patch("backup.check_age_installed", return_value=True), \
             patch("backup.get_private_key", return_value="mock-priv"), \
             patch("backup._age_decrypt_bytes", side_effect=[
                 _good_markdown(), _good_markdown(), b"age_recipient: age1xxx\n",
             ]):
            backup.do_restore(date_str="2026-03-14", confirm=True)

        restored = foundation._config["CONFIG_DIR"] / "user_profile.yaml"
        assert restored.exists()
        assert "age1xxx" in restored.read_text()

    def test_restore_fails_on_checksum_mismatch(self, mock_backup_env, capsys):
        backup_dir = foundation._config["BACKUP_DIR"]
        tier_dir = backup_dir / "daily"
        tier_dir.mkdir(parents=True, exist_ok=True)
        zip_path = tier_dir / "2026-03-14.zip"
        with zipfile.ZipFile(str(zip_path), "w") as zf:
            zf.writestr("state/immigration.md.age", b"correct-content")
            zf.writestr("manifest.json", json.dumps({
                "artha_backup_version": "2", "created": "2026-03-14T00:00:00Z",
                "date": "2026-03-14", "tier": "daily",
                "files": {"state/immigration.md.age": {
                    "sha256": "a" * 64, "size": 15,
                    "source_type": "state_encrypted",
                    "restore_path": "state/immigration.md.age", "name": "immigration",
                }},
            }))
        sha256 = backup._file_sha256(zip_path)
        m = backup._load_manifest()
        m["snapshots"]["daily/2026-03-14.zip"] = {
            "date": "2026-03-14", "tier": "daily", "sha256": sha256,
            "size": zip_path.stat().st_size, "file_count": 1,
        }
        backup._save_manifest(m)

        with patch("backup.check_age_installed", return_value=True), \
             patch("backup.get_private_key", return_value="mock-priv"), \
             pytest.raises(SystemExit):
            backup.do_restore(date_str="2026-03-14", confirm=True)

        captured = capsys.readouterr()
        assert "CHECKSUM" in captured.out + captured.err

    def test_restore_no_backups_exits_gracefully(self, mock_backup_env, capsys):
        backup._save_manifest({"last_validate": None, "snapshots": {}})
        with patch("backup.check_age_installed", return_value=True), \
             patch("backup.get_private_key", return_value="mock-priv"):
            backup.do_restore(date_str="2026-03-14")

        assert "No backups" in capsys.readouterr().out


# ---------------------------------------------------------------------------
# §10 Install (explicit ZIP)
# ---------------------------------------------------------------------------

class TestInstall:
    """do_install restores from an explicit ZIP file (cold-start)."""

    def _make_zip(self, tmp_path):
        files_dict = {
            "state/immigration.md.age": (b"broken-sample", "state_encrypted", "state/immigration.md.age", "immigration"),
            "state/goals.md.age":       (b"enc-goals", "state_plain",    "state/goals.md",           "goals"),
            "config/artha_config.yaml.age": (b"enc-cfg", "config",       "config/artha_config.yaml", "artha_config"),
        }
        tier_dir = tmp_path / "export"
        return _create_test_zip(tier_dir, "daily", "2026-03-14", files_dict)

    def test_install_dry_run_previews_without_writing(self, mock_backup_env, tmp_path, capsys):
        zip_path = self._make_zip(tmp_path)
        with patch("backup.check_age_installed", return_value=True), \
             patch("backup.get_private_key", return_value="mock-priv"), \
             patch("backup.age_decrypt", return_value=True):
            backup.do_install(str(zip_path), dry_run=True)

        out = capsys.readouterr().out
        assert "DRY RUN" in out
        assert not (foundation._config["STATE_DIR"] / "immigration.md.age").exists()

    def test_install_state_encrypted_copied_directly(self, mock_backup_env, tmp_path):
        zip_path = self._make_zip(tmp_path)
        with patch("backup.check_age_installed", return_value=True), \
             patch("backup.get_private_key", return_value="mock-priv"), \
             patch("backup._age_decrypt_bytes", side_effect=[
                 _good_markdown(), _good_markdown(), b"todo_lists:\n  general: id123\n",
             ]):
            backup.do_install(str(zip_path), confirm=True)

        restored = foundation._config["STATE_DIR"] / "immigration.md.age"
        assert restored.exists()
        assert restored.read_bytes() == b"broken-sample"

    def test_install_state_plain_decrypted(self, mock_backup_env, tmp_path):
        zip_path = self._make_zip(tmp_path)

        with patch("backup.check_age_installed", return_value=True), \
             patch("backup.get_private_key", return_value="mock-priv"), \
             patch("backup._age_decrypt_bytes", side_effect=[
                 _good_markdown(), _good_markdown(), b"todo_lists:\n  general: id123\n",
             ]):
            backup.do_install(str(zip_path), confirm=True)

        restored = foundation._config["STATE_DIR"] / "goals.md"
        assert restored.read_bytes() == _good_markdown()

    def test_install_config_decrypted_to_config_dir(self, mock_backup_env, tmp_path):
        zip_path = self._make_zip(tmp_path)

        with patch("backup.check_age_installed", return_value=True), \
             patch("backup.get_private_key", return_value="mock-priv"), \
             patch("backup._age_decrypt_bytes", side_effect=[
                 _good_markdown(), _good_markdown(), b"todo_lists:\n  general: id123\n",
             ]):
            backup.do_install(str(zip_path), confirm=True)

        restored = foundation._config["CONFIG_DIR"] / "artha_config.yaml"
        assert "id123" in restored.read_text()

    def test_install_missing_zip_exits(self, mock_backup_env):
        with patch("backup.check_age_installed", return_value=True), \
             patch("backup.get_private_key", return_value="mock-priv"), \
             pytest.raises(SystemExit):
            backup.do_install("/nonexistent/path/2026-03-14.zip")


# ---------------------------------------------------------------------------
# §11 --data-only mode
# ---------------------------------------------------------------------------

class TestDataOnlyRestore:
    """--data-only flag skips config source_type entries in both restore and install."""

    def _make_full_zip(self, backup_dir):
        files_dict = {
            "state/immigration.md.age": (b"broken-sample", "state_encrypted", "state/immigration.md.age", "immigration"),
            "state/goals.md.age":       (b"enc-goals",  "state_plain",    "state/goals.md",             "goals"),
            "config/routing.yaml.age":  (b"enc-cfg",    "config",         "config/routing.yaml",        "routing"),
        }
        return _create_test_zip(backup_dir, "daily", "2026-03-14", files_dict)

    def _register_zip(self, zip_path, tier="daily", date_str="2026-03-14"):
        sha256 = backup._file_sha256(zip_path)
        m = backup._load_manifest()
        m["snapshots"][f"{tier}/{date_str}.zip"] = {
            "created": f"{date_str}T00:00:00+00:00", "date": date_str, "tier": tier,
            "sha256": sha256, "size": zip_path.stat().st_size, "file_count": 3,
        }
        backup._save_manifest(m)

    def test_restore_data_only_skips_config(self, mock_backup_env):
        backup_dir = foundation._config["BACKUP_DIR"]
        zip_path = self._make_full_zip(backup_dir)
        self._register_zip(zip_path)

        def fake_decrypt(_identity, ciphertext):
            return b"route: sample\n" if ciphertext == b"enc-cfg" else _good_markdown()

        with patch("backup.check_age_installed", return_value=True), \
             patch("backup.get_private_key", return_value="mock-priv"), \
             patch("backup._age_decrypt_bytes", side_effect=fake_decrypt):
            backup.do_restore(date_str="2026-03-14", data_only=True, confirm=True)

        assert (foundation._config["STATE_DIR"] / "immigration.md.age").exists()
        assert (foundation._config["STATE_DIR"] / "goals.md").exists()
        assert not (foundation._config["CONFIG_DIR"] / "routing.yaml").exists()

    def test_restore_full_includes_config(self, mock_backup_env):
        backup_dir = foundation._config["BACKUP_DIR"]
        zip_path = self._make_full_zip(backup_dir)
        self._register_zip(zip_path)

        def fake_decrypt(_identity, ciphertext):
            return b"route: sample\n" if ciphertext == b"enc-cfg" else _good_markdown()

        with patch("backup.check_age_installed", return_value=True), \
             patch("backup.get_private_key", return_value="mock-priv"), \
             patch("backup._age_decrypt_bytes", side_effect=fake_decrypt):
            backup.do_restore(date_str="2026-03-14", confirm=True)

        assert (foundation._config["STATE_DIR"] / "immigration.md.age").exists()
        assert (foundation._config["CONFIG_DIR"] / "routing.yaml").exists()

    def test_restore_data_only_dry_run_shows_scope(self, mock_backup_env, capsys):
        backup_dir = foundation._config["BACKUP_DIR"]
        zip_path = self._make_full_zip(backup_dir)
        self._register_zip(zip_path)

        with patch("backup.check_age_installed", return_value=True), \
             patch("backup.get_private_key", return_value="mock-priv"), \
             patch("backup._age_decrypt_bytes", return_value=_good_markdown()):
            backup.do_restore(date_str="2026-03-14", dry_run=True, data_only=True)

        out = capsys.readouterr().out
        assert "state only" in out.lower()
        assert "config skipped" in out.lower()

    def test_install_data_only_skips_config(self, mock_backup_env, tmp_path):
        foundation._config["BACKUP_DIR"]
        zip_path = self._make_full_zip(tmp_path)

        def fake_decrypt(_identity, ciphertext):
            return b"route: sample\n" if ciphertext == b"enc-cfg" else _good_markdown()

        with patch("backup.check_age_installed", return_value=True), \
             patch("backup.get_private_key", return_value="mock-priv"), \
             patch("backup._age_decrypt_bytes", side_effect=fake_decrypt):
            backup.do_install(str(zip_path), data_only=True, confirm=True)

        assert (foundation._config["STATE_DIR"] / "immigration.md.age").exists()
        assert (foundation._config["STATE_DIR"] / "goals.md").exists()
        assert not (foundation._config["CONFIG_DIR"] / "routing.yaml").exists()

    def test_install_full_includes_config(self, mock_backup_env, tmp_path):
        foundation._config["BACKUP_DIR"]
        zip_path = self._make_full_zip(tmp_path)

        def fake_decrypt(_identity, ciphertext):
            return b"route: sample\n" if ciphertext == b"enc-cfg" else _good_markdown()

        with patch("backup.check_age_installed", return_value=True), \
             patch("backup.get_private_key", return_value="mock-priv"), \
             patch("backup._age_decrypt_bytes", side_effect=fake_decrypt):
            backup.do_install(str(zip_path), confirm=True)

        assert (foundation._config["CONFIG_DIR"] / "routing.yaml").exists()


# ---------------------------------------------------------------------------
# §12 Structural guards
# ---------------------------------------------------------------------------

def test_no_circular_import():
    """All three modules can be imported in any order without ImportError."""
    import importlib
    # reload in both orders to verify no circular dependency
    importlib.reload(importlib.import_module("foundation"))
    importlib.reload(importlib.import_module("vault"))
    importlib.reload(importlib.import_module("backup"))


def test_config_propagates_to_all_modules(mock_backup_env):
    """foundation._config is the same object used by backup._config."""
    # backup.py does `from scripts.foundation import _config`
    # so backup._config IS foundation._config (same object reference)
    assert foundation._config is backup._config
    assert foundation._config["ARTHA_DIR"] == backup._config["ARTHA_DIR"]


def test_vault_has_no_backup_functions():
    """backup functions have not been removed from vault.py yet — this test
    is a placeholder that will be updated in Step 4 (removal phase).
    After Step 4, this will verify vault has NO backup functions.
    For now we just verify backup.py has the correct functions."""
    assert callable(backup.backup_snapshot)
    assert callable(backup.load_backup_registry)
    assert callable(backup.do_restore)
    assert callable(backup.do_install)
    assert callable(backup.do_validate_backup)
    assert callable(backup.get_health_summary)


# ---------------------------------------------------------------------------
# §13 Standalone CLI tests
# ---------------------------------------------------------------------------

class TestBackupCLI:
    def test_status_subcommand(self, mock_backup_env, capsys):
        """backup.do_backup_status() runs without error."""
        backup.do_backup_status()
        out = capsys.readouterr().out
        assert "VAULT BACKUP STATUS" in out

    def test_help_output(self):
        """backup.py --help shows all required subcommands."""
        result = subprocess.run(
            [sys.executable, "scripts/backup.py", "--help"],
            capture_output=True, text=True,
            cwd=str(foundation._config["ARTHA_DIR"]),
            env={**os.environ, "ARTHA_NO_REEXEC": "1"},
        )
        assert result.returncode == 0
        assert "status" in result.stdout
        assert "restore" in result.stdout
        assert "snapshot" in result.stdout
        assert "export-key" in result.stdout
        assert "import-key" in result.stdout
        assert "preflight" in result.stdout

    def test_snapshot_subcommand_via_main(self, mock_backup_env):
        """backup.main(['snapshot']) creates a ZIP when .age files exist."""
        state_dir  = foundation._config["STATE_DIR"]
        config_dir = foundation._config["CONFIG_DIR"]
        (state_dir / "finance.md.age").write_bytes(_fake_age_bytes("finance"))

        import yaml as _yaml
        profile = {"backup": {"state_files": [{"name": "finance", "sensitive": True}]}}
        (config_dir / "user_profile.yaml").write_text(_yaml.dump(profile), encoding="utf-8")

        backup.main(["snapshot"])
        backup_dir = foundation._config["BACKUP_DIR"]
        zips = list(backup_dir.rglob("*.zip"))
        assert len(zips) >= 1


# ---------------------------------------------------------------------------
# §14 Key management
# ---------------------------------------------------------------------------

class TestKeyManagement:
    def test_export_key_prints_key(self, mock_backup_env, capsys):
        with patch("keyring.get_password", return_value="AGE-SECRET-KEY-1FAKE"):
            backup.do_export_key()
        out = capsys.readouterr().out
        assert "AGE-SECRET-KEY-1FAKE" in out
        assert "EXTREME CARE" in out

    def test_export_key_fails_when_no_key(self):
        with patch("keyring.get_password", return_value=None), \
             pytest.raises(SystemExit):
            backup.do_export_key()

    def test_import_key_stores_valid_key(self, monkeypatch):
        import io
        monkeypatch.setattr("sys.stdin", io.StringIO("AGE-SECRET-KEY-1FAKE\n"))
        with patch("keyring.set_password") as mock_set:
            backup.do_import_key()
        mock_set.assert_called_once()
        args = mock_set.call_args[0]
        assert args[0] == "age-key"
        assert args[1] == "artha"
        assert args[2] == "AGE-SECRET-KEY-1FAKE"

    def test_import_key_rejects_invalid_format(self, monkeypatch):
        import io
        monkeypatch.setattr("sys.stdin", io.StringIO("not-a-valid-key\n"))
        with pytest.raises(SystemExit):
            backup.do_import_key()


# ---------------------------------------------------------------------------
# §15 Domain checksums in manifest (#6)
# ---------------------------------------------------------------------------

class TestDomainChecksums:
    """backup_snapshot stores per-domain checksums in the outer manifest."""

    def test_snapshot_records_domain_checksums(self, mock_backup_env):
        state_dir  = foundation._config["STATE_DIR"]
        config_dir = foundation._config["CONFIG_DIR"]
        (state_dir / "finance.md.age").write_bytes(_fake_age_bytes("finance"))

        import yaml as _yaml
        profile = {"backup": {"state_files": [{"name": "finance", "sensitive": True}]}}
        (config_dir / "user_profile.yaml").write_text(_yaml.dump(profile), encoding="utf-8")

        registry = backup.load_backup_registry()
        count = backup.backup_snapshot(registry)
        assert count > 0

        m = backup._load_manifest()
        snap = list(m["snapshots"].values())[0]
        assert "domain_checksums" in snap
        assert "finance" in snap["domain_checksums"]
        assert len(snap["domain_checksums"]["finance"]) == 64  # SHA-256 hex


# ---------------------------------------------------------------------------
# §17 Pre-restore backup (#7)
# ---------------------------------------------------------------------------

class TestPreRestoreBackup:
    """Restore creates a pre-restore backup of live files before overwriting."""

    def test_pre_restore_backup_created(self, mock_backup_env, capsys):
        """Live files are backed up to backups/pre-restore/ before restore writes."""
        backup_dir = foundation._config["BACKUP_DIR"]
        state_dir  = foundation._config["STATE_DIR"]

        # Create a live file that will be overwritten
        (state_dir / "immigration.md.age").write_bytes(_fake_age_bytes("live"))

        # Create a backup ZIP to restore from
        zip_path = _create_test_zip(
            backup_dir, "daily", "2026-03-14",
            {"state/immigration.md.age": (
                _fake_age_bytes("backup"), "state_encrypted",
                "state/immigration.md.age", "immigration",
            )},
        )
        sha = backup._file_sha256(zip_path)
        m = backup._load_manifest()
        m["snapshots"]["daily/2026-03-14.zip"] = {
            "date": "2026-03-14", "tier": "daily", "sha256": sha,
            "size": zip_path.stat().st_size, "file_count": 1,
        }
        backup._save_manifest(m)

        with patch("backup.check_age_installed", return_value=True), \
             patch("backup.get_private_key", return_value="mock-priv"), \
             patch("backup._age_decrypt_bytes", return_value=_good_markdown()):
            backup.do_restore(date_str="2026-03-14", confirm=True)

        # Pre-restore backup directory should exist with the live file
        pre_restore = backup_dir / "pre-restore"
        assert pre_restore.exists()
        backed_files = list(pre_restore.iterdir())
        assert len(backed_files) >= 1


# ---------------------------------------------------------------------------
# §18 Confirm gate (#7)
# ---------------------------------------------------------------------------

class TestConfirmGate:
    """Restore requires --confirm to write files (safety gate)."""

    def test_restore_without_confirm_shows_preview(self, mock_backup_env, capsys):
        """Without --confirm, restore shows preview without writing."""
        backup_dir = foundation._config["BACKUP_DIR"]
        state_dir  = foundation._config["STATE_DIR"]

        zip_path = _create_test_zip(
            backup_dir, "daily", "2026-03-14",
            {"state/immigration.md.age": (
                b"broken-sample", "state_encrypted",
                "state/immigration.md.age", "immigration",
            )},
        )
        sha = backup._file_sha256(zip_path)
        m = backup._load_manifest()
        m["snapshots"]["daily/2026-03-14.zip"] = {
            "date": "2026-03-14", "tier": "daily", "sha256": sha,
            "size": zip_path.stat().st_size, "file_count": 1,
        }
        backup._save_manifest(m)

        with patch("backup.check_age_installed", return_value=True), \
             patch("backup.get_private_key", return_value="mock-priv"):
            backup.do_restore(date_str="2026-03-14")  # no confirm

        out = capsys.readouterr().out
        assert "PREVIEW" in out
        assert "--confirm" in out
        assert not (state_dir / "immigration.md.age").exists()

    def test_install_without_confirm_shows_preview(self, mock_backup_env, tmp_path, capsys):
        """Install without --confirm shows preview."""
        zip_path = _create_test_zip(
            tmp_path / "export", "daily", "2026-03-14",
            {"state/immigration.md.age": (
                b"broken-sample", "state_encrypted",
                "state/immigration.md.age", "immigration",
            )},
        )

        with patch("backup.check_age_installed", return_value=True), \
             patch("backup.get_private_key", return_value="mock-priv"):
            backup.do_install(str(zip_path))  # no confirm

        out = capsys.readouterr().out
        assert "PREVIEW" in out
        assert "--confirm" in out


# ---------------------------------------------------------------------------
# §19 Key export timestamp (#3)
# ---------------------------------------------------------------------------

class TestKeyExportTimestamp:
    """export-key records a timestamp in the manifest for health check."""

    def test_export_records_timestamp(self, mock_backup_env):
        with patch("keyring.get_password", return_value="AGE-SECRET-KEY-1FAKE"):
            backup.do_export_key()

        m = backup._load_manifest()
        assert "last_key_export" in m
        assert m["last_key_export"].startswith("20")


class TestGFSVersion3:
    def test_managed_backup_ignores_unsupported_current_progress(self, mock_backup_env, monkeypatch):
        import checkpoint
        import handoff

        def unavailable():
            raise checkpoint.PipelineCheckpointUnavailable("old schema")

        monkeypatch.setattr(checkpoint, "current_run", unavailable)
        monkeypatch.setattr(handoff, "pending_owner", lambda: None)
        monkeypatch.setattr(handoff, "_manifest_path", lambda _root: mock_backup_env / "missing-handoff")
        backup._recheck_ownership("synthetic")

    def _revision_registry(self):
        source = foundation._config["STATE_DIR"] / "sample.md"
        source.write_bytes(_good_markdown())
        return [{
            "name": "sample", "source_type": "state_plain",
            "source_path": source, "restore_path": "state/sample.md",
        }]

    def _revision_crypto(self, monkeypatch):
        monkeypatch.setattr(backup, "get_public_key", lambda: "synthetic")
        monkeypatch.setattr(backup, "get_private_key", lambda: "synthetic")
        monkeypatch.setattr(backup, "age_encrypt", lambda _key, source, target: (
            target.write_bytes(source.read_bytes()) or True
        ))
        monkeypatch.setattr(backup, "_age_encrypt_bytes", lambda _key, data: data)
        monkeypatch.setattr(backup, "_age_decrypt_bytes", lambda _key, data: data)
        monkeypatch.setattr(backup, "check_age_installed", lambda: True)

    def _managed(self):
        return {"run_id": "synthetic"}

    @pytest.mark.parametrize("fault", ["catalog", "missing-source"])
    def test_unmanaged_cli_keeps_base_skip_on_bad_catalog_or_missing_source(self, mock_backup_env, monkeypatch, fault):
        registry = self._revision_registry()
        self._revision_crypto(monkeypatch)
        day = date(2026, 3, 9)
        monkeypatch.setattr(backup, "_backup_date", lambda *_args: (day, None))
        monkeypatch.setattr(backup, "load_backup_registry", lambda: registry)
        assert backup.backup_snapshot(registry, today=day) == 1
        if fault == "catalog":
            foundation._config["BACKUP_MANIFEST"].write_text("{invalid", encoding="utf-8")
        else:
            registry[0]["source_path"].unlink()
            registry.clear()
        with pytest.raises(SystemExit) as exc:
            backup.main(["snapshot"])
        assert exc.value.code == backup.BACKUP_SKIPPED_EXIT

    def test_managed_catalog_and_restore_recovery_errors_are_clean(self, mock_backup_env, monkeypatch):
        registry = self._revision_registry()
        self._revision_crypto(monkeypatch)
        day = date(2026, 3, 9)
        monkeypatch.setattr(backup, "_backup_date", lambda *_args: (day, None))
        monkeypatch.setattr(backup, "load_backup_registry", lambda: registry)
        assert backup.backup_snapshot(registry, today=day) == 1
        catalog = foundation._config["BACKUP_MANIFEST"].read_bytes()
        foundation._config["BACKUP_MANIFEST"].write_text("{invalid", encoding="utf-8")
        with pytest.raises(SystemExit) as exc:
            backup.main(["snapshot", "--run-id", "synthetic", "--attempt", "1", "--coverage", "coverage.json"])
        assert exc.value.code == 1
        foundation._config["BACKUP_MANIFEST"].write_bytes(catalog)
        def failed(*_args, **_kwargs):
            raise RuntimeError("recovery failed")
        monkeypatch.setattr(backup, "_reconcile_revisions_locked", failed)
        backup.do_restore(date_str=day.isoformat())

    @pytest.mark.parametrize("record", ["malformed", "unreadable"])
    def test_restore_skips_damaged_recovery_record_but_verifies_archive(self, mock_backup_env, monkeypatch, capsys, record):
        registry = self._revision_registry()
        self._revision_crypto(monkeypatch)
        day = date(2026, 3, 9)
        assert backup.backup_snapshot(registry, today=day) == 1
        root = foundation._config["BACKUP_DIR"]
        intent = root / ".revision-intent.json"
        intent.write_bytes(b"{invalid")
        if record == "unreadable":
            original = backup._reconcile_revisions_locked
            def unreadable(*args, **kwargs):
                raise OSError("recovery record unreadable")
            monkeypatch.setattr(backup, "_reconcile_revisions_locked", unreadable)
        registry[0]["source_path"].write_bytes(b"lost")
        backup.do_restore(date_str=day.isoformat(), confirm=True)
        assert registry[0]["source_path"].read_bytes() == _good_markdown()
        assert intent.read_bytes() == b"{invalid"
        assert "recovery" in capsys.readouterr().err.lower()
        archive = root / "daily" / "2026-03-09.zip"
        original = archive.read_bytes()
        archive.write_bytes(b"corrupt")
        with pytest.raises(SystemExit) as exc:
            backup.do_restore(date_str=day.isoformat(), confirm=True)
        assert exc.value.code == 1
        raw = bytearray(original)
        with zipfile.ZipFile(io.BytesIO(original)) as zf:
            entry = next(info for info in zf.infolist() if info.filename != "manifest.json")
        offset = raw.find(b"PK\x01\x02")
        while raw[offset + 46:offset + 46 + struct.unpack_from("<H", raw, offset + 28)[0]].decode() != entry.filename:
            offset = raw.find(b"PK\x01\x02", offset + 4)
        raw[offset + 16] ^= 1
        archive.write_bytes(raw)
        manifest = backup._load_manifest()
        manifest["snapshots"]["daily/2026-03-09.zip"]["sha256"] = backup._file_sha256(archive)
        backup._save_manifest(manifest)
        with pytest.raises(SystemExit) as exc:
            backup.do_restore(date_str=day.isoformat(), confirm=True)
        assert exc.value.code == 1
        assert "integrity" in capsys.readouterr().err.lower()

    def test_restore_dry_run_reports_pending_recovery_without_writes(self, mock_backup_env, monkeypatch, capsys):
        registry = self._revision_registry()
        self._revision_crypto(monkeypatch)
        day = date(2026, 3, 9)
        assert backup.backup_snapshot(registry, today=day) == 1
        root = foundation._config["BACKUP_DIR"]
        intent = root / ".revision-intent.json"
        intent.write_bytes(b"{invalid")
        before = {path.relative_to(root): path.read_bytes() for path in root.rglob("*") if path.is_file()}
        monkeypatch.setattr(backup, "_reconcile_revisions_locked", lambda *_a, **_k: pytest.fail("dry run reconciled"))
        backup.do_restore(date_str=day.isoformat(), dry_run=True)
        assert before == {path.relative_to(root): path.read_bytes() for path in root.rglob("*") if path.is_file()}
        assert "would" in capsys.readouterr().out.lower()

    @pytest.mark.parametrize("created", [None, "not-a-date", 42])
    def test_default_restore_falls_back_for_unreadable_creation(self, created):
        manifest = {"snapshots": {
            "daily/2026-03-09.zip": {"date": "2026-03-09", "created": created},
            "daily/2026-03-08.zip": {"date": "2026-03-08", "created": "2026-03-08T23:00:00Z"},
        }}
        assert backup._select_backup_zip(None, manifest) == "daily/2026-03-09.zip"

    @pytest.fixture
    def encryption_shutdown(self, monkeypatch):
        release = Event()

        class ControlledPool(ThreadPoolExecutor):
            def shutdown(self, wait=True, *, cancel_futures=False):
                if cancel_futures:
                    super().shutdown(wait=False, cancel_futures=True)
                release.set()
                return super().shutdown(wait=wait, cancel_futures=cancel_futures)

        monkeypatch.setattr(backup, "ThreadPoolExecutor", ControlledPool)
        return release

    def test_encryption_interrupt_cancels_and_logs_only_known_results(
        self, mock_backup_env, monkeypatch, capsys, encryption_shutdown,
    ):
        self._revision_crypto(monkeypatch)
        registry = []
        for index in range(8):
            path = foundation._config["STATE_DIR"] / f"sample{index}.md"
            path.write_bytes(_good_markdown())
            registry.append({"name": f"sample{index}", "source_type": "state_plain",
                             "source_path": path, "restore_path": f"state/{path.name}"})
        invoked = []
        def interrupt(_key, source, target):
            invoked.append(source.name)
            if source.name == "sample0.md":
                raise KeyboardInterrupt
            encryption_shutdown.wait()
            target.write_bytes(source.read_bytes())
            return True
        monkeypatch.setattr(backup, "age_encrypt", interrupt)
        with pytest.raises(KeyboardInterrupt):
            backup.backup_snapshot(registry, today=date(2026, 3, 9))
        assert len(invoked) < len(registry)
        assert not list(foundation._config["BACKUP_DIR"].glob(".artha-backup-*"))
        assert "BACKUP_OK | name: sample0" not in capsys.readouterr().out

    def test_main_thread_interrupt_cancels_encryption_queue(self, mock_backup_env, monkeypatch, encryption_shutdown):
        self._revision_crypto(monkeypatch)
        registry = []
        for index in range(8):
            path = foundation._config["STATE_DIR"] / f"sample{index}.md"
            path.write_bytes(_good_markdown())
            registry.append({"name": f"sample{index}", "source_type": "state_plain",
                             "source_path": path, "restore_path": f"state/{path.name}"})
        invoked = []
        def encrypt(_key, source, target):
            invoked.append(source.name)
            encryption_shutdown.wait()
            target.write_bytes(source.read_bytes())
            return True
        def interrupted(_futures):
            raise KeyboardInterrupt
            yield
        monkeypatch.setattr(backup, "age_encrypt", encrypt)
        monkeypatch.setattr(backup, "as_completed", interrupted)
        with pytest.raises(KeyboardInterrupt):
            backup.backup_snapshot(registry, today=date(2026, 3, 9))
        assert len(invoked) < len(registry)
        assert not list(foundation._config["BACKUP_DIR"].glob(".artha-backup-*"))

    @pytest.mark.parametrize("mutation", ["truncated", "valid-other", "missing-member", "crc"])
    def test_same_day_real_archive_mutations_never_count(self, mock_backup_env, monkeypatch, mutation):
        registry = self._revision_registry()
        self._revision_crypto(monkeypatch)
        day = date(2026, 3, 9)
        assert backup.backup_snapshot(registry, today=day) == 1
        archive = foundation._config["BACKUP_DIR"] / "daily" / "2026-03-09.zip"
        original = archive.read_bytes()
        if mutation == "truncated":
            archive.write_bytes(original[:len(original) // 2])
        elif mutation == "valid-other":
            with zipfile.ZipFile(archive, "w") as zf:
                zf.writestr("other", b"valid but foreign")
        elif mutation == "missing-member":
            with zipfile.ZipFile(io.BytesIO(original)) as source, zipfile.ZipFile(archive, "w") as target:
                for name in source.namelist():
                    if name == "manifest.json":
                        target.writestr(name, source.read(name))
        else:
            with zipfile.ZipFile(archive) as zf:
                entry = next(info for info in zf.infolist() if info.filename != "manifest.json")
            raw = bytearray(original)
            offset = raw.find(b"PK\x01\x02")
            while raw[offset + 46:offset + 46 + struct.unpack_from("<H", raw, offset + 28)[0]].decode() != entry.filename:
                offset = raw.find(b"PK\x01\x02", offset + 4)
            raw[offset + 16] ^= 1
            archive.write_bytes(raw)
            with zipfile.ZipFile(archive) as zf:
                assert zf.testzip() == entry.filename
        if mutation != "truncated":
            manifest = backup._load_manifest()
            manifest["snapshots"]["daily/2026-03-09.zip"]["sha256"] = backup._file_sha256(archive)
            backup._save_manifest(manifest)
        assert backup.backup_snapshot(registry, today=day, **self._managed()) == 0
        assert archive.read_bytes() != original

    def test_default_restore_uses_recorded_creation_not_archive_name(self, mock_backup_env, monkeypatch):
        manifest = {"snapshots": {
            "daily/2026-03-09.zip": {"date": "2026-03-09", "created": "2026-03-09T01:00:00+00:00"},
            "daily/2026-03-08.zip": {"date": "2026-03-08", "created": "2026-03-09T02:00:00+00:00"},
        }}
        assert backup._select_backup_zip(None, manifest) == "daily/2026-03-08.zip"

    @pytest.mark.parametrize("step", ["prev", "publish", "catalog"])
    def test_restore_immediately_reconciles_real_kill(self, mock_backup_env, monkeypatch, step):
        registry = self._revision_registry()
        self._revision_crypto(monkeypatch)
        day = date(2026, 3, 9)
        assert backup.backup_snapshot(registry, today=day) == 1
        root = mock_backup_env
        old = _good_markdown()
        registry[0]["source_path"].write_bytes(old + b"new revision")
        code = """
import os, sys
from datetime import date
from pathlib import Path
import backup, foundation, state_guard
root=Path(sys.argv[1]); step=sys.argv[2]
for name,path in {'ARTHA_DIR':root,'STATE_DIR':root/'state','CONFIG_DIR':root/'config',
 'BACKUP_DIR':root/'backups','BACKUP_MANIFEST':root/'backups'/'manifest.json',
 'AUDIT_LOG':root/'state'/'audit.md'}.items(): foundation._config[name]=path
backup.get_public_key=lambda: 'synthetic'
backup.get_private_key=lambda: 'synthetic'
backup.age_encrypt=lambda key,source,target: (target.write_bytes(source.read_bytes()) or True)
backup._age_decrypt_bytes=lambda key,data: data
backup._revision_step=lambda current: os._exit(86) if current==step else None
source=root/'state'/'sample.md'
registry=[{'name':'sample','source_type':'state_plain','source_path':source,'restore_path':'state/sample.md'}]
backup.backup_snapshot(registry,today=date(2026,3,9),run_id='synthetic',attempt=1,coverage_path=root/'coverage')
"""
        child = subprocess.run([sys.executable, "-B", "-c", code, str(root), step],
                               env={**os.environ, "PYTHONPATH": str(Path(backup.__file__).parent)},
                               capture_output=True, check=False)
        assert child.returncode == 86, child.stderr
        assert (root / "backups" / ".revision-intent.json").exists()
        registry[0]["source_path"].write_bytes(b"lost")
        backup.do_restore(date_str=day.isoformat(), confirm=True)
        assert registry[0]["source_path"].read_bytes() == (old + b"new revision" if step == "catalog" else old)
        assert not (root / "backups" / ".revision-intent.json").exists()

    def test_encryption_pool_preserves_order_and_cleans_failure(self, mock_backup_env, monkeypatch):
        import threading

        self._revision_crypto(monkeypatch)
        registry = []
        for index in range(8):
            path = foundation._config["STATE_DIR"] / f"sample{index}.md"
            path.write_bytes(_good_markdown() + str(index).encode())
            registry.append({"name": f"sample{index}", "source_type": "state_plain",
                             "source_path": path, "restore_path": f"state/{path.name}"})
        active = peak = 0
        lock = threading.Lock()
        def encrypt(_key, source, target):
            nonlocal active, peak
            with lock:
                active += 1
                peak = max(peak, active)
            time.sleep(0.04)
            target.write_bytes(source.read_bytes())
            with lock:
                active -= 1
            return True
        monkeypatch.setattr(backup, "age_encrypt", encrypt)
        assert backup.backup_snapshot(registry, today=date(2026, 3, 9)) == 8
        assert peak == 4
        archive = foundation._config["BACKUP_DIR"] / "daily" / "2026-03-09.zip"
        with zipfile.ZipFile(archive) as zf:
            manifest = json.loads(zf.read("manifest.json"))
            assert list(manifest["files"]) == [entry["restore_path"] for entry in registry]
            assert [item["data"]["entry"] for item in manifest["files"].values()] == [
                f"payload/{index:08d}.age" for index in range(1, 9)]
        invoked = []
        def fail_first(_key, source, target):
            invoked.append(source.name)
            if source.name == "sample0.md":
                return False
            time.sleep(0.04)
            target.write_bytes(source.read_bytes())
            return True
        monkeypatch.setattr(backup, "age_encrypt", fail_first)
        assert backup.backup_snapshot(registry, today=date(2026, 3, 10)) == 0
        assert len(invoked) < len(registry)
        assert not (archive.parent / "2026-03-10.zip").exists()
        assert not list(archive.parent.glob("*.tmp"))
        assert not list(foundation._config["BACKUP_DIR"].glob(".artha-backup-*"))

    def test_managed_unchanged_same_day_is_success(self, mock_backup_env, monkeypatch):
        registry = self._revision_registry()
        self._revision_crypto(monkeypatch)
        today = date(2026, 3, 9)
        assert backup.backup_snapshot(registry, today=today) == 1
        archive = foundation._config["BACKUP_DIR"] / "daily" / "2026-03-09.zip"
        old = archive.read_bytes()
        assert backup.backup_snapshot(registry, today=today, **self._managed()) == 1
        assert archive.read_bytes() == old
        archive.write_bytes(b"corrupt")
        assert backup.backup_snapshot(registry, today=today, **self._managed()) == 0

    def test_unmanaged_date_uses_configured_zone_and_keeps_utc_archives(self, mock_backup_env, monkeypatch):
        registry = self._revision_registry()
        self._revision_crypto(monkeypatch)
        class Clock(datetime):
            @classmethod
            def now(cls, tz=None):
                return cls(2026, 3, 9, 0, 30, tzinfo=timezone.utc)
        monkeypatch.setattr(backup, "datetime", Clock)
        monkeypatch.setattr(backup, "_configured_timezone", lambda: "America/New_York")
        assert backup.backup_snapshot(registry) == 1
        root = foundation._config["BACKUP_DIR"]
        assert (root / "weekly" / "2026-03-08.zip").exists()
        assert not (root / "daily" / "2026-03-09.zip").exists()
        assert backup._load_manifest()["snapshots"]["weekly/2026-03-08.zip"]["date"] == "2026-03-08"
        monkeypatch.setattr(backup, "_configured_timezone", lambda: "invalid/zone")
        assert backup.backup_snapshot(registry) == 1
        assert (root / "daily" / "2026-03-09.zip").exists()
        import state_guard
        monkeypatch.setattr(state_guard, "ARTHA_DIR", mock_backup_env)
        monkeypatch.setattr(state_guard, "STATIC_RECOVERY_CURSOR_PATHS", ())
        monkeypatch.setenv("ARTHA_STATE_BACKUP_DIR", str(mock_backup_env / "state-backups"))
        for day in (2, 3, 4, 5, 6, 7, 10):
            assert backup.backup_snapshot(registry, today=date(2026, 3, day)) == 1
        assert not (root / "daily" / "2026-03-02.zip").exists()
        assert (root / "daily" / "2026-03-09.zip").exists()
        assert (root / "weekly" / "2026-03-08.zip").exists()
        mirror = mock_backup_env / "mirror"
        assert state_guard.mirror_gfs(mirror)[0] == 0
        assert (mirror / "daily" / "2026-03-09.zip").exists()
        assert (mirror / "weekly" / "2026-03-08.zip").exists()

    @pytest.mark.parametrize("instant,expected,tier", [
        ("2026-12-23T01:30:00+00:00", "2026-12-22", "daily"),
        ("2026-12-23T04:58:00+00:00", "2026-12-22", "daily"),
        ("2026-12-23T05:03:00+00:00", "2026-12-23", "daily"),
        ("2026-03-08T06:30:00+00:00", "2026-03-08", "weekly"),
        ("2026-03-08T07:30:00+00:00", "2026-03-08", "weekly"),
        ("2026-11-01T05:30:00+00:00", "2026-11-01", "weekly"),
        ("2026-11-01T06:30:00+00:00", "2026-11-01", "weekly"),
        ("2026-03-01T01:00:00+00:00", "2026-02-28", "monthly"),
        ("2026-03-02T01:00:00+00:00", "2026-03-01", "weekly"),
    ])
    def test_t13_owner_dates_tiers_and_fixed_run(self, instant, expected, tier, monkeypatch):
        import pipeline
        from lib.calendar_time import owner_date

        now = datetime.fromisoformat(instant)
        assert owner_date(now, "America/New_York")[:2] == (expected, "America/New_York")
        assert backup._get_backup_tier(date.fromisoformat(expected)) == tier
        assert backup._backup_date(now, {"archive_date": "2026-01-01", "timezone_name": "UTC"})[0] == date(2026, 1, 1)
        monkeypatch.setattr("profile_loader.get", lambda _key: "America/New_York")
        assert pipeline._pipeline_date(now) == (expected, "America/New_York")

    def test_missing_and_invalid_timezone_are_reported(self):
        from lib.calendar_time import owner_date

        now = datetime(2026, 3, 9, 0, 30, tzinfo=timezone.utc)
        assert owner_date(now, None) == ("2026-03-09", "UTC", "timezone missing; using UTC")
        assert owner_date(now, "not/a-zone") == ("2026-03-09", "UTC", "timezone invalid; using UTC")

    def test_managed_snapshot_cli_real_process_retries_and_restores(self, mock_backup_env, monkeypatch):
        registry = self._revision_registry()
        self._revision_crypto(monkeypatch)
        root = mock_backup_env
        code = """
import sys
from pathlib import Path
import backup, foundation, state_guard
root=Path(sys.argv[1]); attempt=int(sys.argv[2]); run=sys.argv[3]
for name,path in {'ARTHA_DIR':root,'STATE_DIR':root/'state','CONFIG_DIR':root/'config',
 'BACKUP_DIR':root/'backups','BACKUP_MANIFEST':root/'backups'/'manifest.json',
 'AUDIT_LOG':root/'state'/'audit.md'}.items(): foundation._config[name]=path
backup.get_public_key=lambda: 'synthetic'
backup.get_private_key=lambda: 'synthetic'
backup.age_encrypt=lambda key,source,target: (target.write_bytes(source.read_bytes()) or True)
backup._age_encrypt_bytes=lambda key,data: data
backup._age_decrypt_bytes=lambda key,data: data
backup.load_backup_registry=lambda: [{'name':'sample','source_type':'state_plain',
 'source_path':root/'state'/'sample.md','restore_path':'state/sample.md'}]
backup._configured_timezone=lambda: 'UTC'
backup._backup_date=lambda *args: (date(2026,3,9), None)
backup.main(['snapshot','--run-id',run,'--attempt',str(attempt),'--coverage',str(root/'coverage')])
"""
        code = "from datetime import date\n" + code
        def cli(attempt, run):
            return subprocess.run([sys.executable, "-B", "-c", code, str(root), str(attempt), run],
                                  env={**os.environ, "PYTHONPATH": str(Path(backup.__file__).parent)},
                                  capture_output=True, check=False)
        assert cli(1, "one").returncode == 0
        archive = root / "backups" / "daily" / "2026-03-09.zip"
        old = archive.read_bytes()
        assert cli(2, "one").returncode == 0
        assert archive.read_bytes() == old
        assert cli(1, "two").returncode == 0
        assert archive.read_bytes() == old
        registry[0]["source_path"].write_bytes(_good_markdown() + b"changed")
        assert cli(2, "two").returncode == 0
        assert archive.read_bytes() != old
        assert backup._select_backup_zip("2026-03-09", backup._load_manifest()) == "daily/2026-03-09.zip"
        registry[0]["source_path"].write_bytes(b"lost")
        backup.do_restore(date_str="2026-03-09", confirm=True)
        assert registry[0]["source_path"].read_bytes() == _good_markdown() + b"changed"
        archive.write_bytes(b"corrupt")
        assert cli(3, "two").returncode == 1

    def test_managed_same_day_revision_replaces_and_validates(self, mock_backup_env, monkeypatch, capsys):
        import state_guard

        registry = self._revision_registry()
        self._revision_crypto(monkeypatch)
        today = date(2026, 3, 9)
        assert backup.backup_snapshot(registry, today=today) == 1
        root = foundation._config["BACKUP_DIR"]
        archive = root / "daily" / "2026-03-09.zip"
        old_sha = backup._file_sha256(archive)
        monkeypatch.setattr(state_guard, "ARTHA_DIR", mock_backup_env)
        monkeypatch.setenv("ARTHA_STATE_BACKUP_DIR", str(mock_backup_env / "state-backups"))
        monkeypatch.setattr(state_guard, "STATIC_RECOVERY_CURSOR_PATHS", ())
        mirror = mock_backup_env / "mirror"
        assert state_guard.mirror_gfs(mirror)[0] == 0
        registry[0]["source_path"].write_bytes(_good_markdown() + b"new revision")
        assert backup.backup_snapshot(registry, today=today, **self._managed()) == 1
        new_sha = backup._file_sha256(archive)
        assert old_sha != new_sha
        assert backup._load_manifest()["snapshots"]["daily/2026-03-09.zip"]["sha256"] == new_sha
        assert f"BACKUP_REVISED | daily/2026-03-09.zip | {old_sha} | {new_sha}" in capsys.readouterr().out
        assert [p.name for p in archive.parent.glob("*.zip")] == [archive.name]
        assert backup._archive_recoverable(archive, backup._load_manifest()["snapshots"]["daily/2026-03-09.zip"])
        backup.do_validate_backup(registry=registry, date_str=today.isoformat())
        assert backup.backup_snapshot(registry, today=today) == backup.BACKUP_DEFERRED
        assert "0 new, 1 revised" in state_guard.mirror_gfs(mirror)[1]
        assert (mirror / "daily" / archive.name).read_bytes() == archive.read_bytes()
        assert state_guard.snapshot(foundation._config["STATE_DIR"])[0] == 0
        assert state_guard.drill(foundation._config["STATE_DIR"], decrypt=False)[0] == 0

    def test_managed_same_day_validation_failure_preserves_old_bytes(self, mock_backup_env, monkeypatch, capsys):
        registry = self._revision_registry()
        self._revision_crypto(monkeypatch)
        today = date(2026, 3, 9)
        assert backup.backup_snapshot(registry, today=today) == 1
        root = foundation._config["BACKUP_DIR"]
        archive = root / "daily" / "2026-03-09.zip"
        catalog = root / "manifest.json"
        old_archive, old_catalog = archive.read_bytes(), catalog.read_bytes()
        registry[0]["source_path"].write_bytes(_good_markdown() + b"new revision")
        original = backup._archive_records
        def invalid(archive, internal, *args):
            if internal["inventory"]["state/sample.md"]["revision"] != hashlib.sha256(_good_markdown()).hexdigest():
                raise ValueError("synthetic validation failure")
            return original(archive, internal, *args)
        monkeypatch.setattr(backup, "_archive_records", invalid)
        assert backup.backup_snapshot(registry, today=today, **self._managed()) == 0
        assert "staged_archive_invalid" in capsys.readouterr().out
        assert archive.read_bytes() == old_archive
        assert catalog.read_bytes() == old_catalog

    def test_same_day_crash_between_build_and_replace_keeps_old(self, mock_backup_env, monkeypatch, capsys):
        registry = self._revision_registry()
        self._revision_crypto(monkeypatch)
        today = date(2026, 3, 9)
        assert backup.backup_snapshot(registry, today=today) == 1
        root = foundation._config["BACKUP_DIR"]
        archive = root / "daily" / "2026-03-09.zip"
        catalog = root / "manifest.json"
        old_archive, old_catalog = archive.read_bytes(), catalog.read_bytes()
        registry[0]["source_path"].write_bytes(_good_markdown() + b"new revision")
        def crash(staged, target):
            assert staged.is_file() and target.read_bytes() == old_archive
            raise subprocess.SubprocessError("simulated crash before replace")
        monkeypatch.setattr(backup.os, "replace", crash)
        assert backup.backup_snapshot(registry, today=today, **self._managed()) == 0
        assert "BACKUP_PUBLISH_FAILED" in capsys.readouterr().out
        assert archive.read_bytes() == old_archive
        assert catalog.read_bytes() == old_catalog
        assert list(archive.parent.glob("*.tmp")) == []

    def test_same_day_real_process_crash_keeps_old(self, mock_backup_env, monkeypatch):
        registry = self._revision_registry()
        self._revision_crypto(monkeypatch)
        today = date(2026, 3, 9)
        assert backup.backup_snapshot(registry, today=today) == 1
        root = foundation._config["BACKUP_DIR"]
        archive = root / "daily" / "2026-03-09.zip"
        catalog = root / "manifest.json"
        old_archive, old_catalog = archive.read_bytes(), catalog.read_bytes()
        registry[0]["source_path"].write_bytes(_good_markdown() + b"new revision")
        code = """
import os, sys
from datetime import date
from pathlib import Path
import backup, foundation
root = Path(sys.argv[1])
for name, path in {'ARTHA_DIR': root, 'STATE_DIR': root / 'state',
                   'CONFIG_DIR': root / 'config', 'BACKUP_DIR': root / 'backups',
                   'BACKUP_MANIFEST': root / 'backups' / 'manifest.json',
                   'AUDIT_LOG': root / 'state' / 'audit.md'}.items():
    foundation._config[name] = path
backup.get_public_key = lambda: 'synthetic'
backup.get_private_key = lambda: 'synthetic'
backup.age_encrypt = lambda _key, source, target: target.write_bytes(source.read_bytes()) or True
backup._age_decrypt_bytes = lambda _key, data: data
import state_guard
backup._revision_step = lambda step: os._exit(86) if step == 'intent' else None
source = root / 'state' / 'sample.md'
registry = [{'name': 'sample', 'source_type': 'state_plain',
             'source_path': source, 'restore_path': 'state/sample.md'}]
backup.backup_snapshot(registry, today=date(2026, 3, 9), run_id='synthetic', attempt=1, coverage_path=root/'coverage')
"""
        result = subprocess.run(
            [sys.executable, "-B", "-c", code, str(mock_backup_env)],
            env={**os.environ, "PYTHONPATH": str(Path(backup.__file__).parent)},
            capture_output=True, check=False,
        )
        assert result.returncode == 86, result.stderr
        assert archive.read_bytes() == old_archive
        assert catalog.read_bytes() == old_catalog
        assert backup.backup_snapshot(registry, today=today, **self._managed()) == 1
        assert not (root / ".revision-intent.json").exists()

    def test_unmanaged_retry_defers_after_managed_revision(self, mock_backup_env, monkeypatch):
        registry = self._revision_registry()
        self._revision_crypto(monkeypatch)
        today = date(2026, 3, 9)
        assert backup.backup_snapshot(registry, today=today) == 1
        registry[0]["source_path"].write_bytes(_good_markdown() + b"new revision")
        assert backup.backup_snapshot(registry, today=today, **self._managed()) == 1
        root = foundation._config["BACKUP_DIR"]
        archive = root / "daily" / "2026-03-09.zip"
        catalog = root / "manifest.json"
        old_archive, old_catalog = archive.read_bytes(), catalog.read_bytes()
        registry[0]["source_path"].write_bytes(_good_markdown() + b"not managed")
        assert backup.backup_snapshot(registry, today=today) == backup.BACKUP_DEFERRED
        assert archive.read_bytes() == old_archive
        assert catalog.read_bytes() == old_catalog

    def test_vault_auto_backup_cannot_replace_changed_revision(self, mock_backup_env, monkeypatch):
        registry = self._revision_registry()
        self._revision_crypto(monkeypatch)
        today = datetime.now(timezone.utc).date()
        assert backup.backup_snapshot(registry, today=today) == 1
        root = foundation._config["BACKUP_DIR"]
        archive = root / backup._get_backup_tier(today) / f"{today.isoformat()}.zip"
        old = archive.read_bytes()
        registry[0]["source_path"].write_bytes(_good_markdown() + b"vault change")
        monkeypatch.setattr(backup, "load_backup_registry", lambda: registry)
        monkeypatch.setattr(vault, "LOCK_FILE", mock_backup_env / ".artha-decrypted")
        monkeypatch.setattr(vault, "_ensure_encryption_ready", lambda: None)
        monkeypatch.setattr(vault, "_recover_pending_publication", lambda: None)
        monkeypatch.setattr(vault, "_iter_sensitive_files", lambda: ())
        monkeypatch.setattr(vault, "check_age_installed", lambda: True)
        monkeypatch.setattr(vault, "get_public_key", lambda: "synthetic")
        seen = []
        original = backup.backup_snapshot
        def snapshot(entries, **kwargs):
            result = original(entries, **kwargs)
            seen.append((result, kwargs))
            return result
        monkeypatch.setattr(backup, "backup_snapshot", snapshot)
        vault.do_encrypt()
        assert seen == [(backup.BACKUP_DEFERRED, {"run_id": None, "attempt": None, "coverage_path": None})]
        assert archive.read_bytes() == old

    def test_same_day_missing_key_refuses_replacement(self, mock_backup_env, monkeypatch):
        registry = self._revision_registry()
        self._revision_crypto(monkeypatch)
        today = date(2026, 3, 9)
        assert backup.backup_snapshot(registry, today=today) == 1
        root = foundation._config["BACKUP_DIR"]
        archive = root / "daily" / "2026-03-09.zip"
        catalog = root / "manifest.json"
        old_archive, old_catalog = archive.read_bytes(), catalog.read_bytes()
        registry[0]["source_path"].write_bytes(_good_markdown() + b"new revision")
        monkeypatch.setattr(backup, "get_private_key", lambda: (_ for _ in ()).throw(SystemExit(1)))
        assert backup.backup_snapshot(registry, today=today, **self._managed()) == 0
        assert archive.read_bytes() == old_archive
        assert catalog.read_bytes() == old_catalog

    @pytest.mark.parametrize("step", ["intent", "prev", "publish", "catalog"])
    def test_revision_real_child_crash_reconciles_each_effect(self, mock_backup_env, monkeypatch,
                                                               synthetic_age_key, step):

        secret, public = synthetic_age_key
        monkeypatch.setattr(backup, "get_public_key", lambda: public)
        monkeypatch.setattr(backup, "get_private_key", lambda: secret)
        registry = self._revision_registry()
        today = date(2026, 3, 9)
        assert backup.backup_snapshot(registry, today=today) == 1
        root = foundation._config["BACKUP_DIR"]
        archive = root / "daily" / "2026-03-09.zip"
        old_sha = backup._file_sha256(archive)
        registry[0]["source_path"].write_bytes(_good_markdown() + b"new revision")
        code = """
import os, sys
from datetime import date
from pathlib import Path
import backup, foundation, state_guard
root=Path(sys.argv[1]); secret=sys.argv[2]; public=sys.argv[3]; step=sys.argv[4]
for name,path in {'ARTHA_DIR':root,'STATE_DIR':root/'state','CONFIG_DIR':root/'config',
 'BACKUP_DIR':root/'backups','BACKUP_MANIFEST':root/'backups'/'manifest.json',
 'AUDIT_LOG':root/'state'/'audit.md'}.items(): foundation._config[name]=path
backup.get_public_key=lambda: public
backup.get_private_key=lambda: secret
backup._revision_step=lambda current: os._exit(86) if current==step else None
source=root/'state'/'sample.md'
registry=[{'name':'sample','source_type':'state_plain','source_path':source,'restore_path':'state/sample.md'}]
backup.backup_snapshot(registry,today=date(2026,3,9),run_id='synthetic',attempt=1,coverage_path=root/'coverage')
"""
        child = subprocess.run([sys.executable, "-B", "-c", code, str(mock_backup_env),
                                secret, public, step],
                               env={**os.environ, "PYTHONPATH": str(Path(backup.__file__).parent)},
                               capture_output=True, check=False)
        assert child.returncode == 86, child.stderr
        intent = root / ".revision-intent.json"
        prev = archive.with_name(archive.name + ".prev")
        assert intent.exists()
        assert prev.exists() == (step in ("prev", "publish", "catalog"))
        if step in ("intent", "prev"):
            assert backup._load_manifest()["snapshots"]["daily/2026-03-09.zip"]["sha256"] == old_sha
        if step == "catalog":
            assert backup._load_manifest()["snapshots"]["daily/2026-03-09.zip"]["sha256"] != old_sha
        count = backup.backup_snapshot(registry, today=today, **self._managed())
        assert count == 1
        assert not intent.exists() and not prev.exists()
        assert backup._archive_recoverable(archive, backup._load_manifest()["snapshots"]["daily/2026-03-09.zip"])
        assert backup._file_sha256(archive) != old_sha

    @pytest.mark.parametrize("operation", ["mirror", "reconcile"])
    def test_source_lock_blocks_mirror_and_recovery_mid_publish(self, mock_backup_env, monkeypatch, operation):
        import state_guard

        registry = self._revision_registry()
        self._revision_crypto(monkeypatch)
        today = date(2026, 3, 9)
        assert backup.backup_snapshot(registry, today=today) == 1
        root = foundation._config["BACKUP_DIR"]
        archive = root / "daily" / "2026-03-09.zip"
        old = archive.read_bytes()
        monkeypatch.setattr(state_guard, "ARTHA_DIR", mock_backup_env)
        mirror = mock_backup_env / "mirror"
        assert state_guard.mirror_gfs(mirror)[0] == 0
        registry[0]["source_path"].write_bytes(_good_markdown() + b"new revision")
        ready, release = mock_backup_env / "ready", mock_backup_env / "release"
        code = """
import os, sys, time
from datetime import date
from pathlib import Path
import backup, foundation, state_guard
root=Path(sys.argv[1]); ready=root/'ready'; release=root/'release'
for name,path in {'ARTHA_DIR':root,'STATE_DIR':root/'state','CONFIG_DIR':root/'config',
 'BACKUP_DIR':root/'backups','BACKUP_MANIFEST':root/'backups'/'manifest.json',
 'AUDIT_LOG':root/'state'/'audit.md'}.items(): foundation._config[name]=path
backup.get_public_key=lambda: 'synthetic'
backup.get_private_key=lambda: 'synthetic'
backup.age_encrypt=lambda _key,source,target: target.write_bytes(source.read_bytes()) or True
backup._age_decrypt_bytes=lambda _key,data: data
def hold(step):
    if step == 'publish':
        ready.write_text('ready')
        deadline=time.monotonic()+15
        while not release.exists() and time.monotonic()<deadline: time.sleep(.01)
        if not release.exists(): os._exit(87)
backup._revision_step=hold
source=root/'state'/'sample.md'
registry=[{'name':'sample','source_type':'state_plain','source_path':source,'restore_path':'state/sample.md'}]
assert backup.backup_snapshot(registry,today=date(2026,3,9),run_id='synthetic',attempt=1,coverage_path=root/'coverage') == 1
"""
        child = subprocess.Popen([sys.executable, "-B", "-c", code, str(mock_backup_env)],
                                 env={**os.environ, "PYTHONPATH": str(Path(backup.__file__).parent)},
                                 stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        try:
            assert wait_for(lambda: ready.exists() or child.poll() is not None, timeout=8)
            assert ready.exists()
            assert archive.read_bytes() != old
            assert archive.with_name(archive.name + ".prev").read_bytes() == old
            assert backup._load_manifest()["snapshots"]["daily/2026-03-09.zip"]["sha256"] == backup.hashlib.sha256(old).hexdigest()
            with ThreadPoolExecutor(max_workers=1) as pool:
                operation_call = (lambda: state_guard.mirror_gfs(mirror)) if operation == "mirror" else backup.reconcile_revisions
                future = pool.submit(operation_call)
                assert not wait_for(future.done, timeout=.3)
                assert archive.read_bytes() != old
                assert archive.with_name(archive.name + ".prev").exists()
                release.write_text("release")
                assert child.wait(timeout=8) == 0, child.stderr.read()
                result = future.result(timeout=8)
                if operation == "mirror":
                    assert result[0] == 0
                    assert (mirror / "daily" / archive.name).read_bytes() == archive.read_bytes()
                else:
                    assert result is None
            assert not archive.with_name(archive.name + ".prev").exists()
        finally:
            release.touch()
            if child.poll() is None:
                child.terminate()
                child.wait(timeout=5)

    def test_exception_rollback_reacquires_source_lock(self, mock_backup_env, monkeypatch):
        registry = self._revision_registry()
        self._revision_crypto(monkeypatch)
        today = date(2026, 3, 9)
        assert backup.backup_snapshot(registry, today=today) == 1
        root = foundation._config["BACKUP_DIR"]
        archive = root / "daily" / "2026-03-09.zip"
        old = archive.read_bytes()
        registry[0]["source_path"].write_bytes(_good_markdown() + b"new revision")
        original = backup._reconcile_revisions_locked
        calls = []
        def recovery(scope, *, root, catalog=None):
            identity = os.path.normcase(str(root.absolute()))
            calls.append(identity in getattr(backup._PUBLICATION_HELD, "roots", set()))
            return original(scope, root=root, catalog=catalog)
        def fail(step):
            if step == "publish":
                raise RuntimeError("synthetic publication failure")
        monkeypatch.setattr(backup, "_reconcile_revisions_locked", recovery)
        monkeypatch.setattr(backup, "_revision_step", fail)
        assert backup.backup_snapshot(registry, today=today, **self._managed()) == 0
        assert calls and all(calls)
        assert archive.read_bytes() == old

    @pytest.mark.parametrize("rename", ["prev", "publish", "rollback"])
    def test_revision_renames_retry_sharing_and_keep_previous(self, mock_backup_env, monkeypatch, rename):
        registry = self._revision_registry()
        self._revision_crypto(monkeypatch)
        today = date(2026, 3, 9)
        assert backup.backup_snapshot(registry, today=today) == 1
        root = foundation._config["BACKUP_DIR"]
        archive = root / "daily" / "2026-03-09.zip"
        old = archive.read_bytes()
        registry[0]["source_path"].write_bytes(_good_markdown() + b"new revision")
        real_rename, real_replace = os.rename, os.replace
        calls = []
        def sharing(source, target):
            source, target = Path(source), Path(target)
            if ((rename == "prev" and target.name.endswith(".prev"))
                    or (rename == "publish" and source.name.endswith(".tmp") and target == archive)
                    or (rename == "rollback" and source.name.endswith(".tmp") and target == archive)):
                calls.append(target.name)
                raise PermissionError(5, "synthetic sharing violation")
            return real_rename(source, target)
        def replace(source, target):
            source, target = Path(source), Path(target)
            if rename == "rollback" and source.name.endswith(".prev"):
                calls.append(source.name)
                raise OSError(32, "synthetic sharing violation")
            return real_replace(source, target)
        monkeypatch.setattr(backup.os, "rename", sharing)
        monkeypatch.setattr(backup.os, "replace", replace)
        monkeypatch.setattr(backup.time, "sleep", lambda _seconds: None)
        assert backup.backup_snapshot(registry, today=today, **self._managed()) == 0
        assert len(calls) >= 3
        prev = archive.with_name(archive.name + ".prev")
        assert (archive.read_bytes() if archive.exists() else prev.read_bytes()) == old
        monkeypatch.setattr(backup.os, "rename", real_rename)
        monkeypatch.setattr(backup.os, "replace", real_replace)
        assert backup.backup_snapshot(registry, today=today, **self._managed()) == 1
        assert not prev.exists()

    def test_managed_same_day_refuses_concurrent_replacement(self, mock_backup_env, monkeypatch):
        registry = self._revision_registry()
        self._revision_crypto(monkeypatch)
        today = date(2026, 3, 9)
        assert backup.backup_snapshot(registry, today=today) == 1
        root = foundation._config["BACKUP_DIR"]
        archive = root / "daily" / "2026-03-09.zip"
        catalog = root / "manifest.json"
        old_catalog = catalog.read_bytes()
        registry[0]["source_path"].write_bytes(_good_markdown() + b"new revision")
        original = backup._publication_lock
        from contextlib import contextmanager
        @contextmanager
        def race(scope):
            with original(scope):
                if archive.exists() and archive.read_bytes() != b"concurrent":
                    if registry[0]["source_path"].read_bytes() != _good_markdown():
                        archive.write_bytes(b"concurrent")
                yield
        monkeypatch.setattr(backup, "_publication_lock", race)
        assert backup.backup_snapshot(registry, today=today, **self._managed()) == 0
        assert archive.read_bytes() == b"concurrent"
        assert catalog.read_bytes() == old_catalog

    def test_same_day_catalog_failure_rolls_back_replacement(self, mock_backup_env, monkeypatch):
        registry = self._revision_registry()
        self._revision_crypto(monkeypatch)
        today = date(2026, 3, 9)
        assert backup.backup_snapshot(registry, today=today) == 1
        root = foundation._config["BACKUP_DIR"]
        archive = root / "daily" / "2026-03-09.zip"
        catalog = root / "manifest.json"
        old_archive, old_catalog = archive.read_bytes(), catalog.read_bytes()
        registry[0]["source_path"].write_bytes(_good_markdown() + b"new revision")
        monkeypatch.setattr(backup, "_save_manifest_unlocked", lambda *_args: (_ for _ in ()).throw(OSError("catalog")))
        assert backup.backup_snapshot(registry, today=today, **self._managed()) == 0
        assert archive.read_bytes() == old_archive
        assert catalog.read_bytes() == old_catalog
        assert list(archive.parent.glob("*.tmp")) == []

    def test_same_day_decrypt_failure_preserves_old_archive(self, mock_backup_env, monkeypatch):
        registry = self._revision_registry()
        self._revision_crypto(monkeypatch)
        today = date(2026, 3, 9)
        assert backup.backup_snapshot(registry, today=today) == 1
        root = foundation._config["BACKUP_DIR"]
        archive = root / "daily" / "2026-03-09.zip"
        catalog = root / "manifest.json"
        old_archive, old_catalog = archive.read_bytes(), catalog.read_bytes()
        registry[0]["source_path"].write_bytes(_good_markdown() + b"new revision")
        monkeypatch.setattr(backup, "_age_decrypt_bytes", lambda *_args: (_ for _ in ()).throw(RuntimeError("decrypt")))
        assert backup.backup_snapshot(registry, today=today, **self._managed()) == 0
        assert archive.read_bytes() == old_archive
        assert catalog.read_bytes() == old_catalog

    @pytest.mark.parametrize("failure", ["timeout", "subprocess", "os"])
    def test_same_day_retry_refuses_age_runner_failures(self, mock_backup_env, monkeypatch, failure):
        source = foundation._config["STATE_DIR"] / "private.md.age"
        source.write_bytes(_fake_age_bytes("stable"))
        registry = [{
            "name": "private", "source_type": "state_encrypted",
            "source_path": source, "restore_path": "state/private.md.age",
        }]
        monkeypatch.setattr(backup, "_read_named_streams", lambda _path: {"UserProof": b"user"})
        monkeypatch.setattr(backup, "get_public_key", lambda: "synthetic")
        monkeypatch.setattr(backup, "get_private_key", lambda: "synthetic")
        monkeypatch.setattr(backup, "_age_encrypt_bytes", lambda _key, data: data)
        assert backup.backup_snapshot(registry, today=date(2026, 3, 9)) == 1
        archive = foundation._config["BACKUP_DIR"] / "daily" / "2026-03-09.zip"
        original = archive.read_bytes()
        monkeypatch.setattr(backup, "_find_age_bin", lambda: "synthetic-age")

        def fail_runner(command, **_kwargs):
            assert "--decrypt" in command
            if failure == "timeout":
                raise subprocess.TimeoutExpired(command, 60)
            if failure == "subprocess":
                raise subprocess.CalledProcessError(1, command)
            raise OSError("synthetic age runner failure")

        monkeypatch.setattr(backup.subprocess, "run", fail_runner)
        assert backup.backup_snapshot(registry, today=date(2026, 3, 9)) == 0
        assert archive.read_bytes() == original

    @pytest.mark.parametrize("dropped", [True, False])
    def test_capture_drop_or_change_blocks_publication_even_when_inventory_reads_match(
        self, mock_backup_env, monkeypatch, dropped,
    ):
        source = foundation._config["STATE_DIR"] / "private.md.age"
        source.write_bytes(_fake_age_bytes("stable"))
        registry = [{
            "name": "private", "source_type": "state_encrypted",
            "source_path": source, "restore_path": "state/private.md.age",
        }]
        reads = iter([{"UserProof": b"user"}, {} if dropped else {"UserProof": b"wrong"},
                      {"UserProof": b"user"}])
        monkeypatch.setattr(backup, "_read_named_streams", lambda _path: next(reads))
        monkeypatch.setattr(backup, "get_public_key", lambda: "synthetic")
        monkeypatch.setattr(backup, "_age_encrypt_bytes", lambda _key, data: data)
        assert backup.backup_snapshot(registry, today=date(2026, 3, 9)) == 0
        assert not (foundation._config["BACKUP_DIR"] / "daily" / "2026-03-09.zip").exists()

    @pytest.mark.parametrize("defect", ["missing", "changed"])
    def test_same_day_retry_rejects_archive_stream_capture_mismatch(
        self, mock_backup_env, monkeypatch, defect,
    ):
        source = foundation._config["STATE_DIR"] / "private.md.age"
        source.write_bytes(_fake_age_bytes("stable"))
        registry = [{
            "name": "private", "source_type": "state_encrypted",
            "source_path": source, "restore_path": "state/private.md.age",
        }]
        monkeypatch.setattr(backup, "_read_named_streams", lambda _path: {"UserProof": b"user"})
        monkeypatch.setattr(backup, "get_public_key", lambda: "synthetic")
        monkeypatch.setattr(backup, "get_private_key", lambda: "synthetic")
        monkeypatch.setattr(backup, "_age_encrypt_bytes", lambda _key, data: data)
        monkeypatch.setattr(backup, "_age_decrypt_bytes", lambda _key, data: data)
        assert backup.backup_snapshot(registry, today=date(2026, 3, 9)) == 1
        assert backup.backup_snapshot(registry, today=date(2026, 3, 9)) == backup.BACKUP_DEFERRED
        archive = foundation._config["BACKUP_DIR"] / "daily" / "2026-03-09.zip"
        with zipfile.ZipFile(archive) as zf:
            manifest = json.loads(zf.read("manifest.json"))
            record = manifest["files"]["state/private.md.age"]
            payloads = {item.filename: zf.read(item.filename) for item in zf.infolist()
                        if item.filename != "manifest.json"}
        descriptor = record["streams"]["UserProof"]
        if defect == "missing":
            del payloads[descriptor["entry"]]
            del record["streams"]["UserProof"]
        else:
            payloads[descriptor["entry"]] = b"wrong"
            descriptor["sha256"] = hashlib.sha256(b"wrong").hexdigest()
            descriptor["size"] = len(b"wrong")
        with zipfile.ZipFile(archive, "w") as zf:
            for name, content in payloads.items():
                zf.writestr(name, content)
            zf.writestr("manifest.json", json.dumps(manifest))
        catalog = backup._load_manifest()
        catalog["snapshots"]["daily/2026-03-09.zip"].update({
            "sha256": backup._file_sha256(archive),
            "stream_count": len(record["streams"]),
        })
        backup._save_manifest(catalog)
        assert backup.backup_snapshot(registry, today=date(2026, 3, 9)) == 0

    @pytest.mark.parametrize("malformed", [None, ["bad"], [{}], [{"name": "UserProof"}],
                                           [{"name": 42, "sha256": "0" * 64}]])
    def test_same_day_retry_refuses_malformed_required_streams_cleanly(
        self, mock_backup_env, monkeypatch, malformed,
    ):
        source = foundation._config["STATE_DIR"] / "private.md.age"
        source.write_bytes(_fake_age_bytes("stable"))
        registry = [{
            "name": "private", "source_type": "state_encrypted",
            "source_path": source, "restore_path": "state/private.md.age",
        }]
        monkeypatch.setattr(backup, "_read_named_streams", lambda _path: {})
        assert backup.backup_snapshot(registry, today=date(2026, 3, 9)) == 1
        archive = foundation._config["BACKUP_DIR"] / "daily" / "2026-03-09.zip"
        with zipfile.ZipFile(archive) as zf:
            manifest = json.loads(zf.read("manifest.json"))
            payloads = {item.filename: zf.read(item.filename) for item in zf.infolist()
                        if item.filename != "manifest.json"}
        manifest["inventory"]["state/private.md.age"]["required_streams"] = malformed
        with zipfile.ZipFile(archive, "w") as zf:
            for name, content in payloads.items():
                zf.writestr(name, content)
            zf.writestr("manifest.json", json.dumps(manifest))
        catalog = backup._load_manifest()
        catalog["snapshots"]["daily/2026-03-09.zip"]["sha256"] = backup._file_sha256(archive)
        backup._save_manifest(catalog)
        assert backup.backup_snapshot(registry, today=date(2026, 3, 9)) == 0
        with pytest.raises(ValueError, match="pinned stream"):
            backup._inventory_without_os_managed_streams(manifest["inventory"])

    def test_required_stream_missing_from_archive_fails_validation_and_restore(self, mock_backup_env, tmp_path):
        archive = _create_v3_zip(foundation._config["BACKUP_DIR"], "2026-03-14", {
            "state/example.bin": ("state_plain", "example", b"encrypted-file", {}),
        })
        with zipfile.ZipFile(archive) as zf:
            manifest = json.loads(zf.read("manifest.json"))
            record = manifest["files"]["state/example.bin"]
            inventory = {
                "state/example.bin": {
                    "name": "example", "source_type": "state_plain", "owner": "combined",
                    "class": "state_plain", "revision": hashlib.sha256(b"restored").hexdigest(),
                    "restore_path": "state/example.bin", "backup_source": str(tmp_path / "source"),
                    "required_streams": [{"name": "UserProof", "sha256": hashlib.sha256(b"user").hexdigest()}],
                },
            }
            manifest.update({"inventory_version": 2, "inventory": inventory})
            data = zf.read(record["data"]["entry"])
        with zipfile.ZipFile(archive, "w") as zf:
            zf.writestr(record["data"]["entry"], data)
            zf.writestr("manifest.json", json.dumps(manifest))
        catalog = backup._load_manifest()
        catalog["snapshots"]["daily/2026-03-14.zip"].update({
            "sha256": backup._file_sha256(archive), "inventory_version": 2,
        })
        backup._save_manifest(catalog)
        target = foundation._config["STATE_DIR"] / "example.bin"
        with (
            patch("backup.check_age_installed", return_value=True),
            patch("backup.get_private_key", return_value="synthetic"),
            patch("backup._age_decrypt_bytes", return_value=b"restored"),
        ):
            with pytest.raises(SystemExit) as validation:
                backup.do_validate_backup()
            assert validation.value.code == 1
            with pytest.raises(SystemExit) as restore:
                backup.do_install(str(archive), confirm=True)
            assert restore.value.code == 1
        assert not target.exists()

    def test_shipped_os_managed_stream_is_wired(self):
        assert backup.OS_MANAGED_NAMED_STREAMS
        shipped = next(iter(backup.OS_MANAGED_NAMED_STREAMS))
        assert backup._is_os_managed_stream(shipped)
        assert not backup._is_os_managed_stream(shipped + ".extra")
        assert backup._required_stream_hashes([
            {"name": shipped, "sha256": "0" * 64},
            {"name": shipped + ".extra", "sha256": "1" * 64},
        ]) == {shipped + ".extra": "1" * 64}

    def test_same_day_legacy_policy_stream_is_ignored_but_user_stream_changes_are_not(self, mock_backup_env, monkeypatch):
        monkeypatch.setattr(backup, "OS_MANAGED_NAMED_STREAMS", frozenset({"policy_stream_a"}))
        source = foundation._config["STATE_DIR"] / "example.bin"
        source.write_bytes(b"source")
        registry = [{
            "name": "example", "source_type": "state_plain",
            "source_path": source, "restore_path": "state/example.bin",
        }]
        expected = backup._registry_inventory(registry, "combined-state-files")
        legacy = {key: {**item, "required_streams": [*item["required_streams"], {
            "name": "policy_stream_a", "sha256": "0" * 64,
        }]} for key, item in expected.items()}
        archive = _create_v3_zip(foundation._config["BACKUP_DIR"], "2026-03-14", {
            "state/example.bin": ("state_plain", "example", b"source", {"policy_stream_a": b"old"}),
        })
        with zipfile.ZipFile(archive) as zf:
            manifest = json.loads(zf.read("manifest.json"))
            record = manifest["files"]["state/example.bin"]
            data = zf.read(record["data"]["entry"])
            stream = zf.read(record["streams"]["policy_stream_a"]["entry"])
        manifest.update({"inventory_version": 2, "inventory": legacy})
        with zipfile.ZipFile(archive, "w") as zf:
            zf.writestr(record["data"]["entry"], data)
            zf.writestr(record["streams"]["policy_stream_a"]["entry"], stream)
            zf.writestr("manifest.json", json.dumps(manifest))
        catalog = backup._load_manifest()
        catalog["snapshots"]["daily/2026-03-14.zip"].update({
            "sha256": backup._file_sha256(archive), "inventory_version": 2,
        })
        backup._save_manifest(catalog)
        assert backup._same_day_revisions(archive, catalog["snapshots"]["daily/2026-03-14.zip"], expected)
        expected["state/example.bin"]["required_streams"] = [
            {"name": "UserProof", "sha256": hashlib.sha256(b"new").hexdigest()},
        ]
        legacy["state/example.bin"]["required_streams"].append(
            {"name": "UserProof", "sha256": hashlib.sha256(b"old").hexdigest()},
        )
        assert not backup._same_day_revisions(archive, catalog["snapshots"]["daily/2026-03-14.zip"], expected)

    @pytest.mark.skipif(os.name != "nt", reason="Windows named streams")
    def test_capture_excludes_only_exact_policy_stream_and_restore_leaves_target_tag(
        self, mock_backup_env, monkeypatch,
    ):
        monkeypatch.setattr(backup, "OS_MANAGED_NAMED_STREAMS", frozenset({"policy_stream_a"}))
        source = foundation._config["STATE_DIR"] / "private.md.age"
        source.write_bytes(_fake_age_bytes("already-encrypted"))
        backup._write_named_stream(source, "policy_stream_a", b"driver")
        backup._write_named_stream(source, "policy_stream_a.extra", b"similar")
        backup._write_named_stream(source, "Zone.Identifier", b"zone")
        assert backup._read_named_streams(source) == {
            "policy_stream_a.extra": b"similar", "Zone.Identifier": b"zone",
        }
        registry = [{
            "name": "private", "source_type": "state_encrypted",
            "source_path": source, "restore_path": "state/private.md.age",
        }]
        with (
            patch("backup.get_public_key", return_value="age1synthetic"),
            patch("backup._age_encrypt_bytes", side_effect=lambda _key, data: data),
        ):
            assert backup.backup_snapshot(registry, today=date(2026, 3, 9)) == 1
        archive = foundation._config["BACKUP_DIR"] / "daily" / "2026-03-09.zip"
        with zipfile.ZipFile(archive) as zf:
            manifest = json.loads(zf.read("manifest.json"))
            assert set(manifest["files"]["state/private.md.age"]["streams"]) == {
                "policy_stream_a.extra", "Zone.Identifier",
            }
        writes = []
        monkeypatch.setattr(
            backup, "_age_decrypt_bytes",
            lambda _key, data: _good_markdown() if data == source.read_bytes() else data,
        )
        monkeypatch.setattr(backup, "get_private_key", lambda: "synthetic")
        monkeypatch.setattr(backup, "check_age_installed", lambda: True)
        original = backup._write_named_stream

        def track_write(path, name, data):
            writes.append((name, data))
            original(path, name, data)

        monkeypatch.setattr(backup, "_write_named_stream", track_write)
        backup._restore_from_zip(archive, domain=None, dry_run=False, confirm=True)
        assert ("policy_stream_a", b"driver") not in writes
        assert backup._read_named_streams(source) == {
            "policy_stream_a.extra": b"similar", "Zone.Identifier": b"zone",
        }

    @pytest.mark.skipif(os.name != "nt", reason="Windows named streams")
    def test_old_archive_policy_stream_is_not_decrypted_or_restored(self, mock_backup_env, tmp_path, monkeypatch):
        monkeypatch.setattr(backup, "OS_MANAGED_NAMED_STREAMS", frozenset({"policy_stream_a"}))
        archive = _create_v3_zip(tmp_path / "source", "2026-03-14", {
            "state/example.bin": (
                "state_plain", "example", b"encrypted-file",
                {"policy_stream_a": b"old-tag"},
            ),
        })
        target = foundation._config["STATE_DIR"] / "example.bin"
        target.write_bytes(b"old")
        backup._write_named_stream(target, "policy_stream_a", b"target-tag")
        with (
            patch("backup.check_age_installed", return_value=True),
            patch("backup.get_private_key", return_value="synthetic"),
            patch("backup._age_decrypt_bytes", return_value=b"restored") as decrypt,
            patch("backup._write_named_stream", wraps=backup._write_named_stream) as write,
        ):
            backup.do_install(str(archive), confirm=True)
        assert decrypt.call_count == 1
        assert not any(call.args[1] == "policy_stream_a" for call in write.call_args_list)
        assert target.read_bytes() == b"restored"

    def test_snapshot_uses_named_encrypted_payloads_and_preserves_state_age_bytes(
        self, mock_backup_env,
    ):
        state_dir = foundation._config["STATE_DIR"]
        source = state_dir / "private.md.age"
        source.write_bytes(_fake_age_bytes("already-encrypted"))
        registry = [{
            "name": "private",
            "source_type": "state_encrypted",
            "source_path": source,
            "restore_path": "state/private.md.age",
        }]
        encrypted_streams = []

        def encrypt_bytes(recipient, data):
            encrypted_streams.append(data)
            return b"age-ciphertext:" + data

        with (
            patch("backup.get_public_key", return_value="age1synthetic"),
            patch("backup._read_named_streams", return_value={
                "Zone.Identifier": b"label-bytes",
                "Empty": b"",
            }),
            patch("backup._age_encrypt_bytes", side_effect=encrypt_bytes),
        ):
            assert backup.backup_snapshot(registry, today=date(2026, 3, 9)) == 1

        archive_path = foundation._config["BACKUP_DIR"] / "daily" / "2026-03-09.zip"
        with zipfile.ZipFile(archive_path) as archive:
            manifest = json.loads(archive.read("manifest.json"))
            assert manifest["artha_backup_version"] == "3"
            assert set(manifest["files"]) == {"state/private.md.age"}
            item = manifest["files"]["state/private.md.age"]
            assert item["restore_path"] == "state/private.md.age"
            assert item["data"]["entry"].startswith("payload/")
            assert archive.read(item["data"]["entry"]) == source.read_bytes()
            assert item["streams"]["Zone.Identifier"]["entry"].startswith("payload/")
            assert item["streams"]["Empty"]["size"] == len(b"age-ciphertext:")
            assert all(name.startswith("payload/") for name in archive.namelist()
                       if name != "manifest.json")
        assert encrypted_streams == [b"label-bytes", b""]
        catalog = backup._load_manifest()["snapshots"]["daily/2026-03-09.zip"]
        assert catalog["file_count"] == 1
        assert catalog["stream_count"] == 2

    def test_local_database_snapshot_includes_uncheckpointed_wal_rows(
        self, mock_backup_env,
    ):
        import sqlite3 as sqlite

        source = foundation._config["ARTHA_LOCAL_DIR"] / "wal.db"
        source.parent.mkdir(parents=True, exist_ok=True)
        writer = sqlite.connect(source)
        writer.execute("PRAGMA journal_mode=WAL")
        writer.execute("PRAGMA wal_autocheckpoint=0")
        writer.execute("CREATE TABLE sample (value TEXT)")
        writer.execute("INSERT INTO sample VALUES ('committed-in-wal')")
        writer.commit()
        assert Path(str(source) + "-wal").exists()
        captured = []

        def encrypt_bytes(recipient, data):
            captured.append(data)
            return b"ciphertext"

        registry = [{
            "name": "localdb__wal",
            "source_type": "local_db",
            "source_path": source,
            "restore_path": ".artha-local/wal.db",
        }]
        try:
            with (
                patch("backup.get_public_key", return_value="age1synthetic"),
                patch("backup._read_named_streams", return_value={}),
                patch("backup._age_encrypt_bytes", side_effect=encrypt_bytes),
            ):
                assert backup.backup_snapshot(registry, today=date(2026, 3, 9)) == 1
        finally:
            writer.close()

        assert len(captured) == 1
        image = sqlite.connect(":memory:")
        image.deserialize(captured[0])
        assert image.execute("PRAGMA integrity_check").fetchone() == ("ok",)
        assert image.execute("SELECT value FROM sample").fetchone() == ("committed-in-wal",)
        image.close()

    def test_v3_validation_is_in_memory_and_accepts_empty_file_and_stream(
        self, mock_backup_env,
    ):
        _create_v3_zip(foundation._config["BACKUP_DIR"], "2026-03-13", {
            "config/empty.yaml": (
                "config", "empty_config", b"encrypted-empty-file",
                {"Empty": b"encrypted-empty-stream"},
            ),
        })

        with (
            patch("backup.check_age_installed", return_value=True),
            patch("backup.get_private_key", return_value="synthetic-key"),
            patch("backup.age_decrypt", side_effect=AssertionError("file-based decrypt used")),
            patch("backup._age_decrypt_bytes", side_effect=[
                b"", b"",
            ]) as decrypt,
            patch("backup.tempfile.TemporaryDirectory",
                  side_effect=AssertionError("plaintext validation directory created")),
        ):
            backup.do_validate_backup()

        assert decrypt.call_count == 2
        assert backup._load_manifest()["last_validate"] is not None

    @pytest.mark.parametrize(
        "defect",
        [
            "unsupported_version", "unlisted_payload", "bad_hash",
            "bad_stream_hash", "stream_decrypt_failure",
        ],
    )
    def test_v3_validation_rejects_bad_archive_before_decrypt(
        self, mock_backup_env, defect,
    ):
        archive_path = _create_v3_zip(foundation._config["BACKUP_DIR"], "2026-03-13", {
            "state/example.md.age": (
                "state_encrypted", "example", b"synthetic-age",
                {"Zone.Identifier": b"synthetic-stream"},
            ),
        })
        with zipfile.ZipFile(archive_path) as archive:
            manifest = json.loads(archive.read("manifest.json"))
            payload = archive.read(manifest["files"]["state/example.md.age"]["data"]["entry"])
        if defect == "unsupported_version":
            manifest["artha_backup_version"] = "99"
        elif defect == "bad_hash":
            manifest["files"]["state/example.md.age"]["data"]["sha256"] = "0" * 64
        elif defect == "bad_stream_hash":
            manifest["files"]["state/example.md.age"]["streams"]["Zone.Identifier"]["sha256"] = "0" * 64
        with zipfile.ZipFile(archive_path, "w") as archive:
            entry = manifest["files"]["state/example.md.age"]["data"]["entry"]
            archive.writestr(entry, payload)
            stream = manifest["files"]["state/example.md.age"]["streams"]["Zone.Identifier"]
            archive.writestr(stream["entry"], b"synthetic-stream")
            if defect == "unlisted_payload":
                archive.writestr("payload/unlisted.age", b"unlisted")
            archive.writestr("manifest.json", json.dumps(manifest))
        catalog = backup._load_manifest()
        catalog["snapshots"]["daily/2026-03-13.zip"]["sha256"] = backup._file_sha256(archive_path)
        previous = "2026-01-01T00:00:00+00:00"
        catalog["last_validate"] = previous
        backup._save_manifest(catalog)

        with (
            patch("backup.check_age_installed", return_value=True),
            patch("backup.get_private_key", return_value="synthetic-key"),
            patch(
                "backup._age_decrypt_bytes",
                side_effect=(
                    [_good_markdown(), RuntimeError("synthetic stream decrypt failure")]
                    if defect == "stream_decrypt_failure" else None
                ),
                return_value=_good_markdown() if defect == "bad_stream_hash" else None,
            ) as decrypt,
            pytest.raises(SystemExit) as error,
        ):
            backup.do_validate_backup()

        assert error.value.code == 1
        if defect == "stream_decrypt_failure":
            assert decrypt.call_count == 2
        elif defect == "bad_stream_hash":
            assert decrypt.call_count == 1
        else:
            decrypt.assert_not_called()
        assert backup._load_manifest()["last_validate"] == previous

    def test_stream_restore_refuses_unsupported_host_before_any_write(
        self, mock_backup_env, tmp_path,
    ):
        archive_path = _create_v3_zip(tmp_path / "source", "2026-03-14", {
            "state/example.md": (
                "state_plain", "example", b"encrypted-file",
                {"Zone.Identifier": b"encrypted-stream"},
            ),
        })
        target = foundation._config["STATE_DIR"] / "example.md"
        with (
            patch("backup.check_age_installed", return_value=True),
            patch("backup.get_private_key", return_value="synthetic-key"),
            patch("backup._supports_named_streams", return_value=False),
            patch("backup._age_decrypt_bytes", return_value=b"restored"),
            pytest.raises(SystemExit) as error,
        ):
            backup.do_install(str(archive_path), confirm=True)

        assert error.value.code == 1
        assert not target.exists()
        assert not (foundation._config["BACKUP_DIR"] / "pre-restore").exists()

    def test_v3_restore_preserves_file_and_named_stream_bytes(
        self, mock_backup_env, tmp_path,
    ):
        archive_path = _create_v3_zip(tmp_path / "source", "2026-03-14", {
            "state/example.bin": (
                "state_plain", "example", b"encrypted-file",
                {"Zone.Identifier": b"encrypted-stream"},
            ),
        })
        target = foundation._config["STATE_DIR"] / "example.bin"
        stream_writes = []
        with (
            patch("backup.check_age_installed", return_value=True),
            patch("backup.get_private_key", return_value="synthetic-key"),
            patch("backup._supports_named_streams", return_value=True),
            patch("backup._age_decrypt_bytes", side_effect=[b"\x00file\xff", b"\x00stream\xfe"]),
            patch("backup._write_named_stream",
                  side_effect=lambda path, name, data: stream_writes.append((path, name, data))),
        ):
            backup.do_install(str(archive_path), confirm=True)

        assert target.read_bytes() == b"\x00file\xff"
        assert [(name, data) for _, name, data in stream_writes] == [
            ("Zone.Identifier", b"\x00stream\xfe"),
        ]

    def test_v3_restore_does_not_follow_existing_staging_symlink(
        self, mock_backup_env, tmp_path,
    ):
        archive_path = _create_v3_zip(tmp_path / "source", "2026-03-14", {
            "state/example.bin": ("state_plain", "example", b"encrypted-file", {}),
        })
        target = foundation._config["STATE_DIR"] / "example.bin"
        outside = tmp_path / "outside.bin"
        outside.write_bytes(b"untouched")
        try:
            Path(str(target) + ".tmp").symlink_to(outside)
        except OSError:
            pytest.skip("file symlinks are unavailable")

        with (
            patch("backup.check_age_installed", return_value=True),
            patch("backup.get_private_key", return_value="synthetic-key"),
            patch("backup._age_decrypt_bytes", return_value=b"restored"),
        ):
            backup.do_install(str(archive_path), confirm=True)

        assert target.read_bytes() == b"restored"
        assert outside.read_bytes() == b"untouched"

    def test_v3_restore_prevalidates_every_payload_before_writing(
        self, mock_backup_env, tmp_path,
    ):
        archive_path = _create_v3_zip(tmp_path / "source", "2026-03-14", {
            "state/first.md": ("state_plain", "first", b"encrypted-first", {}),
            "state/second.md": ("state_plain", "second", b"encrypted-second", {}),
        })
        with zipfile.ZipFile(archive_path) as archive:
            manifest = json.loads(archive.read("manifest.json"))
        manifest["files"]["state/second.md"]["data"]["sha256"] = "0" * 64
        with zipfile.ZipFile(archive_path, "w") as archive:
            for record in manifest["files"].values():
                archive.writestr(record["data"]["entry"], b"payload")
            archive.writestr("manifest.json", json.dumps(manifest))

        with (
            patch("backup.check_age_installed", return_value=True),
            patch("backup.get_private_key", return_value="synthetic-key"),
            patch("backup._age_decrypt_bytes", return_value=b"---\n# Restored\n"),
            pytest.raises(SystemExit),
        ):
            backup.do_install(str(archive_path), confirm=True)

        assert not (foundation._config["STATE_DIR"] / "first.md").exists()
        assert not (foundation._config["STATE_DIR"] / "second.md").exists()

    def test_snapshot_catalog_failure_preserves_previous_generation(self, mock_backup_env, monkeypatch):
        monkeypatch.setitem(backup.GFS_RETENTION, "daily", 1)
        state_dir = foundation._config["STATE_DIR"]
        source = state_dir / "finance.md.age"
        old_bytes = _fake_age_bytes("previous-generation")
        source.write_bytes(old_bytes)
        registry = [{
            "name": "finance",
            "source_type": "state_encrypted",
            "source_path": source,
            "restore_path": "state/finance.md.age",
        }]
        archive_path = foundation._config["BACKUP_DIR"] / "daily" / "2026-03-09.zip"
        if os.name == "nt":
            from catchup_core.quarantine_fs_windows import ensure_private_directory

            ensure_private_directory(archive_path.parent)
        else:
            archive_path.parent.mkdir(parents=True, exist_ok=True)
        previous_zip = _create_test_zip(
            foundation._config["BACKUP_DIR"], "daily", "2026-03-09",
            {"state/finance.md.age": (
                old_bytes, "state_encrypted", "state/finance.md.age", "finance",
            )},
        )
        original_zip = previous_zip.read_bytes()
        original_catalog = backup._load_manifest()
        original_catalog["snapshots"]["daily/2026-03-09.zip"] = {
            "date": "2026-03-09", "tier": "daily",
            "sha256": backup._file_sha256(previous_zip),
            "size": previous_zip.stat().st_size, "file_count": 1,
        }
        backup._save_manifest(original_catalog)
        original_catalog_bytes = foundation._config["BACKUP_MANIFEST"].read_bytes()

        with patch("backup._save_manifest_unlocked",
                   side_effect=RuntimeError("synthetic catalog publish failure")):
            assert backup.backup_snapshot(registry, today=date(2026, 3, 10)) == 0

        assert archive_path.read_bytes() == original_zip
        assert not archive_path.with_name("2026-03-10.zip").exists()
        assert foundation._config["BACKUP_MANIFEST"].read_bytes() == original_catalog_bytes

    def test_snapshot_rejects_missing_source_and_invalid_registry(self, mock_backup_env):
        state_dir = foundation._config["STATE_DIR"]
        missing = [{
            "name": "missing", "source_type": "state_encrypted",
            "source_path": state_dir / "missing.md.age",
            "restore_path": "state/missing.md.age",
        }]
        unsafe = [{**missing[0], "restore_path": "../missing.md.age"}]
        duplicate = [missing[0], {**missing[0], "name": "other"}]

        assert backup.backup_snapshot(missing, today=date(2026, 3, 9)) == 0
        assert backup.backup_snapshot(unsafe, today=date(2026, 3, 9)) == 0
        assert backup.backup_snapshot(duplicate, today=date(2026, 3, 9)) == 0

    def test_snapshot_aborts_on_encryption_or_stream_capture_failure(self, mock_backup_env):
        state_dir = foundation._config["STATE_DIR"]
        source = state_dir / "public.md"
        source.write_text("---\nkind: synthetic\n---\n" + "word " * 40, encoding="utf-8")
        plain_registry = [{
            "name": "public", "source_type": "state_plain", "source_path": source,
            "restore_path": "state/public.md",
        }]
        with patch("backup.get_public_key", return_value="age1synthetic"), \
             patch("backup.age_encrypt", return_value=False):
            assert backup.backup_snapshot(plain_registry, today=date(2026, 3, 9)) == 0

        encrypted = state_dir / "private.md.age"
        encrypted.write_bytes(_fake_age_bytes())
        encrypted_registry = [{
            "name": "private", "source_type": "state_encrypted", "source_path": encrypted,
            "restore_path": "state/private.md.age",
        }]
        with patch("backup._read_named_streams", side_effect=OSError("synthetic stream denial")):
            assert backup.backup_snapshot(encrypted_registry, today=date(2026, 3, 10)) == 0
        with patch("backup._read_named_streams", return_value={"bad/name": b"stream"}):
            assert backup.backup_snapshot(encrypted_registry, today=date(2026, 3, 11)) == 0
        with (
            patch("backup._read_named_streams", return_value={"Zone.Identifier": b"stream"}),
            patch("backup.get_public_key", return_value=""),
        ):
            assert backup.backup_snapshot(encrypted_registry, today=date(2026, 3, 12)) == 0

    def test_snapshot_aborts_on_database_and_archive_creation_failures(self, mock_backup_env):
        source = foundation._config["ARTHA_LOCAL_DIR"] / "state.db"
        source.parent.mkdir(parents=True, exist_ok=True)
        source.write_bytes(b"synthetic database")
        registry = [{
            "name": "localdb__state", "source_type": "local_db", "source_path": source,
            "restore_path": ".artha-local/state.db",
        }]
        with (
            patch("backup.get_public_key", return_value="age1synthetic"),
            patch("backup._sqlite_online_snapshot", side_effect=sqlite3.DatabaseError("synthetic failure")),
        ):
            assert backup.backup_snapshot(registry, today=date(2026, 3, 9)) == 0
        assert backup.backup_snapshot([], today=date(2026, 3, 9)) == 0

        encrypted = foundation._config["STATE_DIR"] / "finance.md.age"
        encrypted.write_bytes(_fake_age_bytes())
        registry = [{
            "name": "finance", "source_type": "state_encrypted", "source_path": encrypted,
            "restore_path": "state/finance.md.age",
        }]
        with patch("backup.zipfile.ZipFile", side_effect=OSError("synthetic archive failure")):
            assert backup.backup_snapshot(registry, today=date(2026, 3, 10)) == 0

    def test_snapshot_closes_knowledge_graph_after_backup(self, mock_backup_env):
        from lib.knowledge_graph import KnowledgeGraph

        source = foundation._config["STATE_DIR"] / "finance.md.age"
        source.write_bytes(_fake_age_bytes())
        registry = [{
            "name": "finance", "source_type": "state_encrypted", "source_path": source,
            "restore_path": "state/finance.md.age",
        }]
        knowledge_graph = MagicMock()
        db = mock_backup_env / "personal.sqlite"
        db.touch()
        knowledge_graph.backup.side_effect = [None, RuntimeError("synthetic KB backup failure")]
        with (
            patch("lib.knowledge_graph.KnowledgeGraph", return_value=knowledge_graph) as factory,
            patch("backup._read_named_streams", return_value={}),
            patch("backup.do_validate_backup"),
        ):
            factory._resolve_db_path.return_value = db
            factory._work_db_path.side_effect = KnowledgeGraph._work_db_path
            assert backup.backup_snapshot(registry, today=date(2026, 3, 9)) == 1
            assert backup.backup_snapshot(registry, today=date(2026, 3, 10)) == 1
        assert knowledge_graph.backup.call_count == 2
        assert knowledge_graph.close.call_count == 2

    def test_snapshot_catalog_failure_removes_new_archive(self, mock_backup_env):
        source = foundation._config["STATE_DIR"] / "finance.md.age"
        source.write_bytes(_fake_age_bytes())
        registry = [{
            "name": "finance", "source_type": "state_encrypted", "source_path": source,
            "restore_path": "state/finance.md.age",
        }]
        archive_path = foundation._config["BACKUP_DIR"] / "daily" / "2026-03-09.zip"
        with patch("backup._save_manifest_unlocked", side_effect=RuntimeError("synthetic failure")):
            assert backup.backup_snapshot(registry, today=date(2026, 3, 9)) == 0
        assert not archive_path.exists()

    def test_restore_checksum_mismatch_fails_before_decryption(self, mock_backup_env, tmp_path):
        archive_path = _create_v3_zip(tmp_path / "source", "2026-03-14", {
            "state/example.bin": ("state_plain", "example", b"encrypted-file", {}),
        })
        with (
            patch("backup._age_decrypt_bytes") as decrypt,
            pytest.raises(SystemExit),
        ):
            backup._restore_from_zip(
                archive_path, None, False, confirm=True,
                expected_catalog={"sha256": "0" * 64},
            )
        decrypt.assert_not_called()
        assert not (foundation._config["STATE_DIR"] / "example.bin").exists()

    def test_restore_rejects_missing_catalog_file_and_domain(self, mock_backup_env, tmp_path):
        archive_path = _create_v3_zip(tmp_path / "source", "2026-03-14", {
            "state/example.bin": ("state_plain", "example", b"encrypted-file", {}),
        })
        with patch("backup._file_sha256", side_effect=OSError("synthetic read failure")), \
             pytest.raises(SystemExit):
            backup._restore_from_zip(
                archive_path, None, False, confirm=True,
                expected_catalog={"sha256": "0" * 64},
            )
        with pytest.raises(SystemExit):
            backup._restore_from_zip(archive_path, "missing", False)

    def test_restore_preview_shows_streams_and_execution_requires_age(
        self, mock_backup_env, tmp_path, capsys,
    ):
        archive_path = _create_v3_zip(tmp_path / "source", "2026-03-14", {
            "state/example.bin": (
                "state_plain", "example", b"encrypted-file",
                {"Zone.Identifier": b"encrypted-stream"},
            ),
        })
        with patch("backup._supports_named_streams", return_value=True):
            backup._restore_from_zip(archive_path, None, True, confirm=False)
        assert "Zone.Identifier" in capsys.readouterr().out
        with (
            patch("backup._supports_named_streams", return_value=True),
            patch("backup.check_age_installed", return_value=False),
            pytest.raises(SystemExit),
        ):
            backup._restore_from_zip(archive_path, None, False, confirm=True)

    def test_restore_write_failure_is_reported_and_staging_is_removed(
        self, mock_backup_env, tmp_path,
    ):
        archive_path = _create_v3_zip(tmp_path / "source", "2026-03-14", {
            "state/example.bin": ("state_plain", "example", b"encrypted-file", {}),
        })
        with (
            patch("backup.check_age_installed", return_value=True),
            patch("backup.get_private_key", return_value="synthetic-key"),
            patch("backup._age_decrypt_bytes", return_value=b"restored"),
            patch("backup.os.replace", side_effect=PermissionError("synthetic write denial")),
            pytest.raises(SystemExit) as error,
        ):
            backup.do_install(str(archive_path), confirm=True)

        assert error.value.code == 1
        state_dir = foundation._config["STATE_DIR"]
        assert not (state_dir / "example.bin").exists()
        assert not list(state_dir.glob(".artha-restore-*.tmp"))


class TestArchiveSafetyHelpers:
    def test_safe_paths_and_stream_names_reject_ambiguous_values(self):
        assert backup._safe_relative_path("state/example.md")
        assert backup._safe_stream_name("Zone.Identifier")
        for value in (None, "", "/absolute", "../escape", "state//file", "state\\file", "C:/file"):
            assert not backup._safe_relative_path(value)
        for value in ("", ".", "..", "stream:name", "stream/name", "stream\\name", "bad*name"):
            assert not backup._safe_stream_name(value)

    def test_destination_rejects_escape_and_linked_ancestor(self, tmp_path):
        with pytest.raises(ValueError, match="unsafe restore path"):
            backup._safe_destination(tmp_path, "../escape")
        linked = tmp_path / "linked"
        target = tmp_path / "target"
        target.mkdir()
        try:
            linked.symlink_to(target, target_is_directory=True)
        except OSError:
            pytest.skip("directory symlinks are unavailable")
        with pytest.raises(ValueError, match="linked restore destination"):
            backup._safe_destination(tmp_path, "linked/file")

    def test_payload_descriptor_and_duplicate_json_keys_are_rejected(self):
        valid = {
            "entry": "payload/1.age",
            "sha256": hashlib.sha256(b"x").hexdigest(),
            "size": 1,
        }
        assert backup._descriptor(valid, version="3") == valid
        for broken in (
            {**valid, "entry": "payload/../file.age"},
            {**valid, "sha256": "not-a-digest"},
            {**valid, "size": True},
            {**valid, "size": -1},
        ):
            with pytest.raises(ValueError, match=r"invalid\ payload\ checksum|invalid\ payload\ size|unsafe\ version\-3\ payload\ entry"):
                backup._descriptor(broken, version="3")
        with pytest.raises(ValueError, match="duplicate JSON key"):
            backup._unique_json_pairs([("version", "2"), ("version", "3")])

    @pytest.mark.parametrize(
        "defect",
        [
            "invalid_date", "invalid_source_type", "unsafe_restore_path",
            "restore_path_mismatch", "missing_streams", "unsafe_stream_name",
            "bad_payload_size", "duplicate_payload_entry", "catalog_file_count",
            "catalog_stream_count", "empty_manifest",
        ],
    )
    def test_archive_records_reject_invalid_manifest_and_catalog(self, mock_backup_env, defect):
        archive_path = _create_v3_zip(foundation._config["BACKUP_DIR"], "2026-03-13", {
            "state/example.bin": (
                "state_plain", "example", b"encrypted-file",
                {"Zone.Identifier": b"encrypted-stream"},
            ),
        })
        catalog = backup._load_manifest()["snapshots"]["daily/2026-03-13.zip"]
        with zipfile.ZipFile(archive_path) as archive:
            internal = json.loads(archive.read("manifest.json"))
            file_record = internal["files"]["state/example.bin"]
            if defect == "invalid_date":
                internal["date"] = "not-a-date"
            elif defect == "invalid_source_type":
                file_record["source_type"] = "unknown"
            elif defect == "unsafe_restore_path":
                file_record["restore_path"] = "../outside"
            elif defect == "restore_path_mismatch":
                file_record["restore_path"] = "state/other.bin"
            elif defect == "missing_streams":
                file_record["streams"] = None
            elif defect == "unsafe_stream_name":
                file_record["streams"]["bad/name"] = file_record["streams"].pop("Zone.Identifier")
            elif defect == "bad_payload_size":
                file_record["data"]["size"] = True
            elif defect == "duplicate_payload_entry":
                file_record["streams"]["Zone.Identifier"]["entry"] = file_record["data"]["entry"]
            elif defect == "catalog_file_count":
                catalog = {**catalog, "file_count": 2}
            elif defect == "catalog_stream_count":
                catalog = {**catalog, "stream_count": 0}
            else:
                internal["files"] = {}

            with pytest.raises(ValueError, match=r"catalog\ file\ count\ mismatch|catalog\ stream\ count\ mismatch|duplicate\ archive\ entry|empty\ or\ invalid\ file\ manifest|invalid\ backup\ date|invalid\ payload\ size|invalid\ source\ type\ or\ file\ name|invalid\ stream\ manifest|unsafe\ named\-stream\ name|unsafe\ or\ duplicate\ restore\ path|version\-3\ file\ key\ does\ not\ match\ restore\ path"):
                backup._archive_records(archive, internal, catalog)

    def test_archive_records_reject_directory_entries(self, mock_backup_env):
        archive_path = _create_v3_zip(foundation._config["BACKUP_DIR"], "2026-03-13", {
            "state/example.bin": ("state_plain", "example", b"encrypted-file", {}),
        })
        with zipfile.ZipFile(archive_path, "a") as archive:
            archive.writestr("payload/", b"")
        with zipfile.ZipFile(archive_path) as archive:
            internal = json.loads(archive.read("manifest.json"))
            with pytest.raises(ValueError, match="directory entry"):
                backup._archive_records(archive, internal)

    def test_archive_records_reject_source_and_catalog_mismatches(self, mock_backup_env):
        archive_path = _create_v3_zip(foundation._config["BACKUP_DIR"], "2026-03-13", {
            "state/example.bin": ("state_plain", "example", b"encrypted-file", {}),
        })
        with zipfile.ZipFile(archive_path) as archive:
            internal = json.loads(archive.read("manifest.json"))
            internal["files"]["state/example.bin"]["restore_path"] = "config/example.bin"
            with pytest.raises(ValueError, match="does not match source type"):
                backup._archive_records(archive, internal)

        with zipfile.ZipFile(archive_path) as archive:
            internal = json.loads(archive.read("manifest.json"))
            catalog = backup._load_manifest()["snapshots"]["daily/2026-03-13.zip"]
            catalog["date"] = "2026-03-12"
            with pytest.raises(ValueError, match="catalog metadata"):
                backup._archive_records(archive, internal, catalog)

    def test_version_two_descriptor_and_payload_path_are_rejected(self, mock_backup_env):
        with pytest.raises(ValueError, match="unsafe version-2"):
            backup._descriptor({
                "entry": "../outside.age",
                "sha256": hashlib.sha256(b"x").hexdigest(),
                "size": 1,
            }, version="2")

        archive_path = _create_test_zip(
            foundation._config["BACKUP_DIR"], "daily", "2026-03-12",
            {"state/wrong.md.age": (
                _fake_age_bytes(), "state_encrypted", "state/example.md.age", "example",
            )},
        )
        with zipfile.ZipFile(archive_path) as archive:
            internal = json.loads(archive.read("manifest.json"))
            with pytest.raises(ValueError, match="version-2 payload path"):
                backup._archive_records(archive, internal)

    def test_content_validation_covers_database_markdown_and_missing_yaml(self, monkeypatch):
        connection = sqlite3.connect(":memory:")
        connection.execute("CREATE TABLE sample (value TEXT)")
        image = connection.serialize()
        connection.close()
        backup._validate_content("local_db", ".artha-local/sample.db", image)
        with pytest.raises(ValueError, match="not UTF-8"):
            backup._validate_content("state_plain", "state/example.md", b"\xff")
        monkeypatch.setattr(backup, "_yaml", None)
        with pytest.raises(ValueError, match="unavailable"):
            backup._validate_content("config", "config/example.yaml", b"enabled: true\n")

    def test_source_type_validation_handles_structured_and_binary_payloads(self):
        backup._validate_content("config", "config/settings.yaml", b"enabled: true\n")
        backup._validate_content("config", "config/settings.json", b'{"enabled": true}')
        backup._validate_content("config", "config/blob.bin", b"\x00\xff")
        backup._validate_content("state_plain", "state/blob.bin", b"\x00\xff")
        with pytest.raises(ValueError, match="invalid JSON"):
            backup._validate_content("config", "config/settings.json", b"{")
        with pytest.raises(ValueError, match="invalid YAML"):
            backup._validate_content("config", "config/settings.yaml", b"\xff")
        with pytest.raises(ValueError, match="empty payload"):
            backup._validate_content("config", "config/blob.bin", b"")
        with pytest.raises(ValueError, match="frontmatter"):
            backup._validate_content("state_plain", "state/example.md", b"# Missing frontmatter")

    def test_sqlite_snapshot_rejects_missing_source_and_invalid_image(self, tmp_path):
        with pytest.raises(FileNotFoundError):
            backup._sqlite_online_snapshot(tmp_path / "missing.db")
        with pytest.raises(ValueError, match="invalid SQLite image"):
            backup._validate_sqlite_image(b"not a database")

    def test_read_named_streams_enumerates_and_reads_stream(self, monkeypatch, tmp_path):
        source = tmp_path / "source.bin"
        source.write_bytes(b"file")
        calls = [0]

        class FakeFunction:
            def __init__(self, function):
                self.function = function

            def __call__(self, *args):
                return self.function(*args)

        class FakeKernel:
            pass

        def find_first(_path, _level, data, _size):
            data._obj.name = "::$DATA"
            data._obj.size = 4
            return 1

        def find_next(_handle, data):
            calls[0] += 1
            if calls[0] == 1:
                data._obj.name = ":Zone.Identifier:$DATA"
                data._obj.size = 5
                return 1
            return 0

        kernel = FakeKernel()
        kernel.FindFirstStreamW = FakeFunction(find_first)
        kernel.FindNextStreamW = FakeFunction(find_next)
        kernel.FindClose = FakeFunction(lambda _handle: 1)
        monkeypatch.setattr(backup, "_supports_named_streams", lambda: True)
        monkeypatch.setattr(backup.ctypes, "WinDLL", lambda *_args, **_kwargs: kernel, raising=False)
        monkeypatch.setattr(backup.ctypes, "get_last_error", lambda: 38, raising=False)
        with patch("builtins.open", return_value=io.BytesIO(b"label")) as open_stream:
            assert backup._read_named_streams(source) == {"Zone.Identifier": b"label"}
        open_stream.assert_called_once_with(f"{source}:Zone.Identifier", "rb")

    def test_read_named_streams_reports_enumeration_errors(self, monkeypatch, tmp_path):
        source = tmp_path / "source.bin"
        source.write_bytes(b"file")
        monkeypatch.setattr(backup, "_supports_named_streams", lambda: True)

        def fake_kernel(name, handle, error):
            kernel = MagicMock()

            def find_first(_path, _level, data, _size):
                data._obj.name = name
                return handle

            kernel.FindFirstStreamW.side_effect = find_first
            kernel.FindNextStreamW.return_value = 0
            monkeypatch.setattr(
                backup.ctypes, "WinDLL", lambda *_args, **_kwargs: kernel, raising=False,
            )
            monkeypatch.setattr(
                backup.ctypes, "get_last_error", lambda: error, raising=False,
            )
            return kernel

        invalid_handle = backup.ctypes.c_void_p(-1).value
        fake_kernel("::$DATA", invalid_handle, 38)
        assert backup._read_named_streams(source) == {}
        fake_kernel("::$DATA", invalid_handle, 5)
        with pytest.raises(OSError, match="enumerate NTFS streams"):
            backup._read_named_streams(source)

        kernel = fake_kernel(":bad/name:$DATA", 1, 0)
        with pytest.raises(ValueError, match="unsupported NTFS stream"):
            backup._read_named_streams(source)
        kernel.FindClose.assert_called_once_with(1)

        fake_kernel("::$DATA", 1, 0)
        monkeypatch.setattr(backup.ctypes, "get_last_error", lambda: 5, raising=False)
        with pytest.raises(OSError, match="enumerate NTFS streams"):
            backup._read_named_streams(source)

    def test_write_named_stream_uses_native_stream_path(self, monkeypatch):
        monkeypatch.setattr(backup, "_supports_named_streams", lambda: True)
        stream = MagicMock()
        stream.__enter__.return_value = stream
        with patch("builtins.open", return_value=stream) as open_stream:
            backup._write_named_stream(Path("restored.bin"), "Zone.Identifier", b"label")
        open_stream.assert_called_once_with("restored.bin:Zone.Identifier", "wb")
        stream.write.assert_called_once_with(b"label")

    def test_write_named_stream_rejects_unsafe_name_before_open(self, monkeypatch):
        monkeypatch.setattr(backup, "_supports_named_streams", lambda: True)
        with patch("builtins.open") as open_stream, pytest.raises(ValueError, match="unsafe NTFS stream"):
            backup._write_named_stream(Path("restored.bin"), "bad:name", b"label")
        open_stream.assert_not_called()

    def test_age_byte_helpers_use_memory_for_plaintext_and_stage_ciphertext_only(
        self, mock_backup_env, tmp_path,
    ):
        completed = subprocess.CompletedProcess(args=[], returncode=0, stdout=b"encrypted")
        with patch("backup._find_age_bin", return_value="age.exe"), \
             patch("backup.subprocess.run", return_value=completed) as run:
            assert backup._age_encrypt_bytes("age1synthetic", b"plain") == b"encrypted"
            args, kwargs = run.call_args
            assert args[0] == ["age.exe", "--recipient", "age1synthetic"]
            assert kwargs["input"] == b"plain"

        seen = {}

        def decrypt_process(args, **kwargs):
            staged = Path(args[-1])
            seen["staged"] = staged
            seen["ciphertext"] = staged.read_bytes()
            seen["identity"] = kwargs["input"]
            return subprocess.CompletedProcess(args=args, returncode=0, stdout=b"plain")

        with patch("backup._find_age_bin", return_value="age.exe"), \
             patch("backup.subprocess.run", side_effect=decrypt_process):
            assert backup._age_decrypt_bytes("AGE-IDENTITY", b"ciphertext") == b"plain"
        assert seen["ciphertext"] == b"ciphertext"
        assert seen["identity"] == b"AGE-IDENTITY\n"
        assert not seen["staged"].exists()

    def test_age_byte_helpers_report_missing_or_failed_age_process(self):
        with patch("backup._find_age_bin", return_value=None), pytest.raises(RuntimeError, match="not found"):
            backup._age_encrypt_bytes("age1synthetic", b"plain")
        failed = subprocess.CompletedProcess(args=[], returncode=1, stdout=b"")
        with patch("backup._find_age_bin", return_value="age.exe"), \
             patch("backup.subprocess.run", return_value=failed), \
             pytest.raises(RuntimeError, match="encryption failed"):
            backup._age_encrypt_bytes("age1synthetic", b"plain")

    def test_age_decrypt_failure_removes_ciphertext_stage(
        self, mock_backup_env, tmp_path,
    ):
        seen = []
        def fail_decrypt(args, **_kwargs):
            seen.append(Path(args[-1]))
            return subprocess.CompletedProcess(args=args, returncode=1, stdout=b"")
        with patch("backup._find_age_bin", return_value="age.exe"), \
             patch("backup.subprocess.run", side_effect=fail_decrypt), \
             pytest.raises(RuntimeError, match="decryption failed"):
            backup._age_decrypt_bytes("AGE-IDENTITY", b"ciphertext")
        assert seen and not seen[0].exists()
        assert seen[0].is_relative_to(foundation._config["BACKUP_DIR"])

    def test_age_decrypt_fails_when_age_is_unavailable(self):
        with patch("backup._find_age_bin", return_value=None), \
             pytest.raises(RuntimeError, match="age CLI not found"):
            backup._age_decrypt_bytes("synthetic-key", b"ciphertext")

    def test_publication_lock_serializes_catalog_writes(self):
        with backup._publication_lock():
            assert (foundation._config["BACKUP_DIR"] / ".publication.lock").exists()

    def test_unsupported_host_refuses_named_stream_io(self, tmp_path):
        source = tmp_path / "source.bin"
        source.write_bytes(b"synthetic")
        with patch("backup._supports_named_streams", return_value=False):
            assert backup._read_named_streams(source) == {}
            with pytest.raises(OSError, match="unavailable"):
                backup._write_named_stream(source, "Zone.Identifier", b"label")



class TestB4RoundTwo:
    def test_retirement_verifies_replacement_before_deleting_last_good(self, mock_backup_env, monkeypatch):
        tier_dir = foundation._config["BACKUP_DIR"] / "daily"
        tier_dir.mkdir(exist_ok=True)
        old = tier_dir / "2026-03-01.zip"
        new = tier_dir / "2026-03-02.zip"
        old.write_bytes(b"old")
        new.write_bytes(b"new")
        outer = {"snapshots": {"daily/2026-03-01.zip": {}, "daily/2026-03-02.zip": {}}}
        monkeypatch.setitem(backup.GFS_RETENTION, "daily", 1)
        monkeypatch.setattr(backup, "_archive_recoverable", lambda *_args, **_kwargs: False)
        with pytest.raises(RuntimeError, match="recoverable"):
            backup._retire_old_archives(tier_dir, new, outer)
        assert old.exists()

    def test_action_database_restore_fences_writers_and_preserves_rollback_image(
        self, mock_backup_env, monkeypatch,
    ):
        import action_queue
        live = foundation._config["ARTHA_DIR"] / "state" / "actions.db"
        live.parent.mkdir(exist_ok=True)
        connection = sqlite3.connect(live)
        connection.execute("CREATE TABLE sample (value TEXT)")
        connection.execute("INSERT INTO sample VALUES (?)", ("live",))
        connection.commit()
        connection.close()
        monkeypatch.setattr(action_queue.ActionQueue, "_resolve_db_path", staticmethod(lambda root: live))
        source = sqlite3.connect(":memory:")
        source.execute("CREATE TABLE sample (value TEXT)")
        source.execute("INSERT INTO sample VALUES (?)", ("backup",))
        source.commit()
        image = source.serialize()
        source.close()
        zip_path = _create_v3_zip(foundation._config["BACKUP_DIR"], "2026-03-13", {
            ".artha-local/actions.db": ("local_db", "actions", b"encrypted-db", {}),
        })
        catalog = backup._load_manifest()["snapshots"]["daily/2026-03-13.zip"]
        fenced = []
        from contextlib import contextmanager
        @contextmanager
        def fence(_path, **kwargs):
            fenced.append(kwargs.get("exclusive"))
            yield
        monkeypatch.setattr("catchup_core.session_lock.installation_fence", fence)
        with (
            patch("backup.check_age_installed", return_value=True),
            patch("backup.get_private_key", return_value="mock"),
            patch("backup._age_decrypt_bytes", return_value=image),
            patch("backup.os.replace", side_effect=OSError("synthetic replace failure")),
            pytest.raises(SystemExit),
        ):
            backup._restore_from_zip(zip_path, None, False, confirm=True, expected_catalog=catalog)
        assert fenced == [True]
        connection = sqlite3.connect(live)
        assert connection.execute("SELECT value FROM sample").fetchone() == ("live",)
        connection.close()
        assert list(
            (foundation._config["BACKUP_DIR"] / "pre-restore").rglob(
                "actions.db",
            ),
        )



class TestB4BackupCoverageEdges:
    def test_registry_scope_filters_work_and_rejects_unknown(self, mock_backup_env, monkeypatch):
        with pytest.raises(ValueError, match="unknown"):
            backup.load_backup_registry(scope="bad")

    def test_restore_destination_rejects_linked_action_path(self, mock_backup_env, monkeypatch):
        import action_queue
        live = mock_backup_env / "linked" / "actions.db"
        monkeypatch.setattr(action_queue.ActionQueue, "_resolve_db_path", staticmethod(lambda _root: live))
        monkeypatch.setattr(backup, "_is_link_or_reparse", lambda path: path == live)
        with pytest.raises(ValueError, match="linked action"):
            backup._restore_destination(mock_backup_env, ".artha-local/actions.db")

    def test_rollback_database_refuses_busy_checkpoint_and_preserves_source(
        self, mock_backup_env, monkeypatch,
    ):
        source = mock_backup_env / "source.db"
        with sqlite3.connect(source) as db:
            db.execute("CREATE TABLE sample (value TEXT)")
        class Busy:
            def execute(self, sql):
                class Cursor:
                    def fetchone(self): return (1, 1, 0)
                return Cursor()
            def close(self): pass
        monkeypatch.setattr(backup.sqlite3, "connect", lambda *_a, **_kw: Busy())
        with pytest.raises(sqlite3.OperationalError, match="busy"):
            backup._write_rollback_database(source, mock_backup_env / "rollback.db")
        assert source.exists()

    def test_v3_inventory_version_two_requires_pinned_fields(self, mock_backup_env):
        archive_path = _create_v3_zip(foundation._config["BACKUP_DIR"], "2026-03-13", {
            "state/example.bin": ("state_plain", "example", b"encrypted-file", {}),
        })
        with zipfile.ZipFile(archive_path) as archive:
            internal = json.loads(archive.read("manifest.json"))
            internal["inventory_version"] = 2
            internal["inventory"] = {"state/example.bin": {
                "name": "example", "source_type": "state_plain",
            }}
            with pytest.raises(ValueError, match="incomplete"):
                backup._archive_records(archive, internal)

    def test_archive_recoverability_checks_digest_inventory_decrypt_and_payload(
        self, mock_backup_env,
    ):
        archive_path = _create_v3_zip(foundation._config["BACKUP_DIR"], "2026-03-13", {
            "state/example.bin": ("state_plain", "example", b"encrypted-file", {}),
        })
        catalog = backup._load_manifest()["snapshots"]["daily/2026-03-13.zip"]
        assert not backup._archive_recoverable(archive_path.with_name("missing.zip"), catalog)
        bad_catalog = {**catalog, "sha256": "0" * 64}
        assert not backup._archive_recoverable(archive_path, bad_catalog)
        with patch("backup.get_private_key", return_value="key"), \
             patch("backup._verify_payloads", return_value=[]):
            assert backup._archive_recoverable(archive_path, catalog)
        with patch("backup.get_private_key", side_effect=SystemExit):
            assert not backup._archive_recoverable(archive_path, catalog)

    def test_snapshot_rejects_bad_scope_tier_registry_and_linked_tier(self, mock_backup_env):
        with pytest.raises(ValueError, match="scope"):
            backup.backup_snapshot([], scope="bad", today=date(2026, 3, 9))
        with pytest.raises(ValueError, match="tier"):
            backup.backup_snapshot([], tier="bad", today=date(2026, 3, 9))
        assert backup.backup_snapshot([{"restore_path": "../bad", "source_type": "state_plain"}],
                                      today=date(2026, 3, 9)) == 0
        tier = foundation._config["BACKUP_DIR"] / "daily"
        real_is_symlink = Path.is_symlink
        with patch.object(
            Path, "is_symlink",
            lambda path: path == tier or real_is_symlink(path),
        ):
            assert backup.backup_snapshot([], today=date(2026, 3, 9)) == 0

    def test_restore_writer_fence_only_applies_to_database(self, tmp_path, monkeypatch):
        with backup._restore_writer_fence(tmp_path / "plain", database=False):
            pass
        from contextlib import contextmanager
        seen = []
        @contextmanager
        def fence(path, **kwargs):
            seen.append((path, kwargs.get("exclusive")))
            yield
        monkeypatch.setattr("catchup_core.session_lock.installation_fence", fence)
        with backup._restore_writer_fence(tmp_path / "db", database=True):
            pass
        assert seen == [((tmp_path / "db").parent.resolve(), True)]

    def test_action_restore_replaces_database_and_removes_sidecars(
        self, mock_backup_env, monkeypatch,
    ):
        import action_queue
        destination = mock_backup_env / "state" / "actions.db"
        connection = sqlite3.connect(destination)
        connection.execute("CREATE TABLE old (value TEXT)")
        connection.commit()
        connection.close()
        monkeypatch.setattr(action_queue.ActionQueue, "_resolve_db_path",
                            staticmethod(lambda _root: destination))
        image = sqlite3.connect(":memory:")
        image.execute("CREATE TABLE current (value TEXT)")
        image.execute("INSERT INTO current VALUES ('new')")
        image.commit()
        payload = image.serialize()
        image.close()
        archive_path = _create_v3_zip(foundation._config["BACKUP_DIR"], "2026-03-14", {
            ".artha-local/actions.db": ("local_db", "actions", b"cipher", {}),
        })
        catalog = backup._load_manifest()["snapshots"]["daily/2026-03-14.zip"]
        Path(str(destination) + "-wal").write_bytes(b"stale")
        Path(str(destination) + "-shm").write_bytes(b"stale")
        real_rename = os.rename
        def replace_database(staged, target):
            Path(target).unlink(missing_ok=True)
            real_rename(staged, target)
        with patch("backup.check_age_installed", return_value=True), \
             patch("backup.get_private_key", return_value="key"), \
             patch("backup._age_decrypt_bytes", return_value=payload), \
             patch("backup._write_rollback_database"), \
             patch("backup.os.replace", side_effect=replace_database):
            backup._restore_from_zip(archive_path, None, False, confirm=True,
                                     expected_catalog=catalog)
        connection = sqlite3.connect(destination)
        assert connection.execute("SELECT value FROM current").fetchone() == ("new",)
        connection.close()
        assert not Path(str(destination) + "-wal").exists()
        assert not Path(str(destination) + "-shm").exists()



class TestB4BackupCoverageTail:
    def test_load_registry_personal_scope_ignores_missing_action_path(
        self, mock_backup_env, monkeypatch,
    ):
        import action_queue
        missing = mock_backup_env / "missing" / "actions.db"
        monkeypatch.setattr(action_queue.ActionQueue, "_resolve_db_path",
                            staticmethod(lambda _root: missing))
        assert all(not entry["restore_path"].startswith("state/work/")
                   for entry in backup.load_backup_registry(scope="personal-state-files"))

    def test_linked_destination_and_rollback_write_failure_are_refused(
        self, mock_backup_env, monkeypatch,
    ):
        monkeypatch.setattr(backup, "_is_link_or_reparse", lambda path: path.name == "linked")
        with pytest.raises(ValueError, match="linked restore"):
            backup._safe_destination(mock_backup_env, "linked/file")
        source = mock_backup_env / "source.db"
        connection = sqlite3.connect(source)
        connection.execute("CREATE TABLE sample (value TEXT)")
        connection.commit()
        connection.close()
        destination = mock_backup_env / "rollback.db"
        monkeypatch.setattr(backup, "_sqlite_online_snapshot", lambda _p: b"SQLite format 3\0bad")
        with pytest.raises(ValueError, match="SQLite image"):
            backup._write_rollback_database(source, destination)

    def test_v3_inventory_rejects_name_and_restore_path_mismatch(self, mock_backup_env):
        archive_path = _create_v3_zip(foundation._config["BACKUP_DIR"], "2026-03-13", {
            "state/example.bin": ("state_plain", "example", b"encrypted-file", {}),
        })
        with zipfile.ZipFile(archive_path) as archive:
            internal = json.loads(archive.read("manifest.json"))
            record = internal["files"]["state/example.bin"]
            internal["inventory_version"] = 2
            internal["inventory"] = {"state/example.bin": {
                "name": "wrong", "source_type": "state_plain",
                "owner": "personal", "class": "state_plain", "revision": "x",
                "restore_path": "state/example.bin", "backup_source": "x",
                "required_streams": [],
            }}
            with pytest.raises(ValueError, match="inventory record mismatch"):
                backup._archive_records(archive, internal)
            internal["inventory"]["state/example.bin"]["name"] = record["name"]
            internal["inventory"]["state/example.bin"]["restore_path"] = "state/other.bin"
            with pytest.raises(ValueError, match="restore path mismatch"):
                backup._archive_records(archive, internal)

    def test_archive_recoverability_rejects_catalog_inventory_version(self, mock_backup_env):
        archive_path = _create_v3_zip(foundation._config["BACKUP_DIR"], "2026-03-13", {
            "state/example.bin": ("state_plain", "example", b"encrypted-file", {}),
        })
        catalog = backup._load_manifest()["snapshots"]["daily/2026-03-13.zip"]
        with patch("backup.get_private_key", return_value="key"), \
             patch("backup._verify_payloads", return_value=[]), \
             patch.object(backup, "_archive_records", return_value=("3", [])):
            changed = {**catalog, "inventory_version": 999}
            assert not backup._archive_recoverable(archive_path, changed)

    def test_snapshot_publication_lock_failure_returns_zero(self, mock_backup_env, monkeypatch):
        from contextlib import contextmanager
        @contextmanager
        def unavailable(_scope="combined-state-files"):
            raise OSError("locked")
            yield
        monkeypatch.setattr(backup, "_publication_lock", unavailable)
        assert backup.backup_snapshot([], today=date(2026, 3, 9)) == 0



class TestB4FinalBackupCoverage:
    def test_archive_rejects_inventory_shape_and_catalog_version(self, mock_backup_env):
        archive_path = _create_v3_zip(foundation._config["BACKUP_DIR"], "2026-03-13", {
            "state/example.bin": ("state_plain", "example", b"encrypted-file", {}),
        })
        catalog = backup._load_manifest()["snapshots"]["daily/2026-03-13.zip"]
        with zipfile.ZipFile(archive_path) as archive:
            internal = json.loads(archive.read("manifest.json"))
            internal["inventory_version"] = 1
            internal["inventory"] = []
            with pytest.raises(ValueError, match="invalid backup inventory"):
                backup._archive_records(archive, internal)
            internal["inventory"] = {"state/other.bin": {
                "name": "example", "source_type": "state_plain",
            }}
            with pytest.raises(ValueError, match="MANIFEST COVERAGE"):
                backup._archive_records(archive, internal)
            internal["inventory"] = {"state/example.bin": {
                "name": "example", "source_type": "state_plain",
            }}
            changed = {**catalog, "inventory_version": 999}
            with pytest.raises(ValueError, match="catalog inventory"):
                backup._archive_records(archive, internal, changed)

    @pytest.mark.parametrize("last_validate", [None, "2000-01-01T00:00:00+00:00"])
    def test_snapshot_auto_validation_branches(self, mock_backup_env, monkeypatch, last_validate):
        manifest = backup._load_manifest()
        manifest["last_validate"] = last_validate
        backup._save_manifest(manifest)
        source = foundation._config["STATE_DIR"] / "finance.md.age"
        source.write_bytes(_fake_age_bytes("automatic validation"))
        registry = [{"name": "finance", "source_type": "state_encrypted",
                     "source_path": source, "restore_path": "state/finance.md.age"}]
        called = []
        monkeypatch.setattr(backup, "do_validate_backup", lambda **kw: called.append(kw))
        assert backup.backup_snapshot(registry, today=date(2026, 3, 9)) == 1
        assert called == [{
            "registry": registry,
            "scope": "combined-state-files",
        }]

    def test_validate_command_passes_registry(self, mock_backup_env, monkeypatch):
        seen = []
        monkeypatch.setattr(
            backup, "load_backup_registry",
            lambda **_kw: [{"name": "x"}],
        )
        monkeypatch.setattr(backup, "do_validate_backup", lambda **kw: seen.append(kw))
        backup.main(["validate", "--domain", "x", "--date", "2026-03-13"])
        assert seen == [{
            "domain": "x",
            "date_str": "2026-03-13",
            "registry": [{"name": "x"}],
            "scope": "combined-state-files",
        }]


class TestB4RoundThree:
    def test_authorized_combined_work_override_loads_and_captures(
        self, mock_backup_env, monkeypatch,
    ):
        import action_queue

        work = foundation._config["STATE_DIR"] / "work"
        work.mkdir()
        database = work / "actions.db"
        connection = sqlite3.connect(database)
        connection.execute("CREATE TABLE sample (value TEXT)")
        connection.execute("INSERT INTO sample VALUES ('combined')")
        connection.commit()
        connection.close()
        monkeypatch.setattr(
            action_queue.ActionQueue,
            "_resolve_db_path",
            staticmethod(lambda _root: database),
        )
        registry = backup.load_backup_registry(scope="combined-state-files")
        actions = next(
            entry for entry in registry if entry["name"] == "actions"
        )
        assert actions["source_path"] == database
        actions_only = [actions]
        with (
            patch("backup.get_public_key", return_value="key"),
            patch("backup._age_encrypt_bytes", return_value=b"cipher"),
            patch("backup.is_valid_age_file", return_value=True),
        ):
            assert backup.backup_snapshot(
                actions_only,
                today=date(2026, 3, 9),
                scope="combined-state-files",
            ) == 1
    def test_direct_work_override_refuses_before_any_path_probe(
        self, mock_backup_env, monkeypatch,
    ):
        import action_queue

        target = foundation._config["STATE_DIR"] / "work" / "actions.db"
        work_paths = {
            os.path.normcase(os.path.normpath(os.fspath(path)))
            for path in (target.parent.absolute(), target.parent.resolve())
        }
        monkeypatch.setattr(
            action_queue.ActionQueue,
            "_resolve_db_path",
            staticmethod(lambda _root: target),
        )
        touched = []
        real_lstat = os.lstat
        real_stat = os.stat

        def observer(original):
            def observe(path, *args, **kwargs):
                if not isinstance(path, int):
                    text = os.path.normcase(os.path.normpath(os.fsdecode(path)))
                    if any(text == work or text.startswith(work + os.sep) for work in work_paths):
                        touched.append(text)
                return original(path, *args, **kwargs)
            return observe

        monkeypatch.setattr(os, "lstat", observer(real_lstat))
        monkeypatch.setattr(os, "stat", observer(real_stat))
        with pytest.raises(PermissionError, match="WORK PROTECTION"):
            backup.load_backup_registry(scope="personal-state-files")
        assert touched == []

    def test_different_drive_queue_is_nonmatching_not_a_crash(
        self, mock_backup_env, monkeypatch,
    ):
        queue = mock_backup_env / "queue.db"
        real_commonpath = os.path.commonpath
        monkeypatch.setattr(
            backup.os.path,
            "commonpath",
            lambda paths: (
                (_ for _ in ()).throw(ValueError("different drives"))
                if any(Path(path).parts[0] == os.fspath(queue.parent)
                       for path in paths)
                else real_commonpath(paths)
            ),
        )
        with pytest.raises(ValueError, match="outside configured roots"):
            backup._validate_source_path(queue)

    def test_commonpath_value_error_continues_to_matching_root(
        self, mock_backup_env, monkeypatch,
    ):
        source = foundation._config["STATE_DIR"] / "goals.md"
        source.write_text("synthetic")
        calls = [0]
        real_commonpath = os.path.commonpath
        def commonpath(paths):
            calls[0] += 1
            if calls[0] == 1:
                raise ValueError("different drives")
            return real_commonpath(paths)
        monkeypatch.setattr(backup.os.path, "commonpath", commonpath)
        assert backup._validate_source_path(source) == source.resolve()
        assert calls[0] > 1

    def test_absent_localappdata_queue_is_an_absent_registry_entry(
        self, mock_backup_env, monkeypatch, tmp_path,
    ):
        import action_queue

        real_root = mock_backup_env / "real-root"
        (real_root / "config").mkdir(parents=True)
        (real_root / "config" / "artha_config.yaml").write_text("{}\n")
        monkeypatch.setitem(backup._config, "ARTHA_DIR", real_root)
        monkeypatch.delenv("ARTHA_LOCAL_DB", raising=False)
        monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "missing-local"))
        monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path / "missing-local"))
        monkeypatch.setenv("HOME", str(tmp_path / "missing-home"))
        queue = action_queue.ActionQueue._resolve_db_path(real_root)
        assert not queue.parent.exists()
        registry = backup.load_backup_registry(scope="personal-state-files")
        assert not any(entry["name"] == "actions" for entry in registry)

    def test_validate_reports_missing_date_snapshot(
        self, mock_backup_env, capsys,
    ):
        manifest = backup._load_manifest()
        manifest["snapshots"] = {
            "daily/2026-03-13.zip": {
                "date": "2026-03-13",
                "tier": "daily",
            },
        }
        backup._save_manifest(manifest)
        with patch("backup.check_age_installed", return_value=True), \
             patch("backup.get_private_key", return_value="key"), \
             pytest.raises(SystemExit):
            backup.do_validate_backup(date_str="2026-03-14")
        assert "No matching backup snapshot" in capsys.readouterr().out

    def test_registry_includes_json_state_without_lstat_work(
        self, mock_backup_env, monkeypatch,
    ):
        token = foundation._config["ARTHA_DIR"] / "state" / "token_usage.json"
        token.write_text("{}\n")
        registry = backup.load_backup_registry(scope="combined-state-files")
        assert any(
            entry["source_path"] == token for entry in registry
        )

    def test_rollback_cleanup_failure_preserves_attempt(
        self, mock_backup_env, monkeypatch,
    ):
        destination = mock_backup_env / "rollback.db"
        destination.parent.mkdir(exist_ok=True)
        source = mock_backup_env / "source.db"
        connection = sqlite3.connect(source)
        connection.execute("CREATE TABLE sample (value TEXT)")
        connection.commit()
        connection.close()
        monkeypatch.setattr(
            backup, "_sqlite_online_snapshot", lambda _path: b"image",
        )
        monkeypatch.setattr(
            backup, "_validate_sqlite_image", lambda _data: None,
        )
        real_fdopen = backup.os.fdopen
        class Failing:
            def __init__(self, stream): self.stream = stream
            def __enter__(self): return self
            def __exit__(self, *_a): self.stream.close()
            def write(self, _data): raise OSError("synthetic")
            def flush(self): pass
            def fileno(self): return self.stream.fileno()
        monkeypatch.setattr(
            backup.os, "fdopen",
            lambda fd, *args, **kwargs: Failing(real_fdopen(fd, *args, **kwargs)),
        )
        with pytest.raises(OSError, match="synthetic"):
            backup._write_rollback_database(source, destination)
        assert not destination.exists()

    @pytest.mark.skipif(os.name != "nt", reason="Windows junction proof")
    def test_registry_loading_refuses_junction_before_action_db_probe(
        self, mock_backup_env, monkeypatch, tmp_path,
    ):
        import action_queue

        work = foundation._config["STATE_DIR"] / "work"
        work.mkdir()
        database = work / "actions.db"
        database.write_bytes(b"must-not-read")
        junction = tmp_path / "queue-junction"
        result = subprocess.run([
            "cmd", "/c", "mklink", "/J", str(junction), str(work),
        ], capture_output=True, text=True)
        if result.returncode != 0:
            pytest.skip("directory junction creation unavailable")
        monkeypatch.setattr(
            action_queue.ActionQueue,
            "_resolve_db_path",
            staticmethod(lambda _root: junction / "actions.db"),
        )
        touched = []
        real_lstat = os.lstat
        def observe_lstat(path, *args, **kwargs):
            touched.append(Path(path))
            return real_lstat(path, *args, **kwargs)
        monkeypatch.setattr(os, "lstat", observe_lstat)
        with pytest.raises(ValueError, match="WORK PROTECTION|linked"):
            backup.load_backup_registry(scope="personal-state-files")
        assert database not in touched

    def test_state_guard_source_probe_uses_shared_validator_first(
        self, mock_backup_env, monkeypatch,
    ):
        import state_guard

        target = foundation._config["STATE_DIR"] / "work" / "actions.db"
        touched = []
        monkeypatch.setattr(
            backup, "load_backup_registry",
            lambda **_kw: [{
                "name": "actions",
                "source_type": "local_db",
                "source_path": target,
                "restore_path": ".artha-local/actions.db",
            }],
        )
        monkeypatch.setattr(
            backup,
            "_validate_source_path",
            lambda path, **_kw: touched.append(path) or (
                (_ for _ in ()).throw(
                    ValueError("linked path component"),
                )
            ),
        )
        files, plan, error = state_guard._scope_files(
            foundation._config["STATE_DIR"],
            scope="personal-state-files",
            work_allowed=False,
        )
        assert files == {} and plan == [] and "linked path" in error
        assert touched == [target]

    @pytest.mark.skipif(os.name != "nt", reason="Windows default queue root")
    def test_localappdata_default_action_queue_is_captured(
        self, mock_backup_env, monkeypatch, tmp_path,
    ):
        import action_queue

        real_root = mock_backup_env / "real-root"
        (real_root / "config").mkdir(parents=True)
        (real_root / "config" / "artha_config.yaml").write_text("{}\n")
        monkeypatch.delenv("ARTHA_LOCAL_DB", raising=False)
        monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "localapp"))
        monkeypatch.setitem(
            backup._config, "ARTHA_DIR", real_root,
        )
        queue = action_queue.ActionQueue._resolve_db_path(real_root)
        queue.parent.mkdir(parents=True)
        queue.write_bytes(b"database")
        registry = backup.load_backup_registry(scope="personal-state-files")
        actions = next(
            entry for entry in registry if entry["name"] == "actions"
        )
        assert actions["source_path"] == queue
        assert queue.parent in backup._configured_capture_roots()

    def test_configured_override_root_is_used_without_resolved_db_parent(
        self, mock_backup_env, monkeypatch,
    ):
        local = mock_backup_env.parent / "custom-local"
        local.mkdir()
        database = local / "actions.db"
        database.write_bytes(b"database")
        monkeypatch.setenv("ARTHA_LOCAL_DB", str(database))
        assert local.resolve() in backup._configured_capture_roots()
        assert backup._validate_source_path(database) == database.resolve()
        missing = local / "missing" / "actions.db"
        assert backup._validate_source_path(missing) == missing.resolve()

    def test_source_walk_rejects_reparse_at_allowed_root(
        self, mock_backup_env, monkeypatch,
    ):
        source = foundation._config["STATE_DIR"] / "goals.md"
        source.write_text("synthetic")
        monkeypatch.setattr(
            backup, "_path_is_link",
            lambda path: path == foundation._config["ARTHA_DIR"],
        )
        with pytest.raises(ValueError, match="linked path component"):
            backup._validate_source_path(source)

    def test_source_lexical_work_refusal_precedes_root_walk(
        self, mock_backup_env,
    ):
        target = (
            foundation._config["STATE_DIR"]
            / "work"
            / "actions.db"
        )
        with pytest.raises(ValueError, match="under state/work"):
            backup._validate_source_path(target)

    def test_source_validator_refuses_resolved_work_even_outside_lexical(
        self, mock_backup_env, monkeypatch,
    ):
        target = foundation._config["STATE_DIR"] / "safe.db"
        monkeypatch.setattr(
            Path, "resolve",
            lambda path, **_kw: (
                foundation._config["STATE_DIR"] / "work" / "actions.db"
                if path == target
                else Path(path)
            ),
        )
        with pytest.raises(ValueError, match="resolved source path"):
            backup._validate_source_path(target)

    def test_resolved_work_realpath_is_refused_after_safe_lexical_path(
        self, mock_backup_env, monkeypatch,
    ):
        safe = foundation._config["STATE_DIR"] / "safe.db"
        work = foundation._config["STATE_DIR"] / "work" / "actions.db"
        safe.write_bytes(b"safe")
        monkeypatch.setattr(
            backup, "_validate_source_path",
            lambda _path, **_kw: work,
        )
        with pytest.raises(ValueError, match="resolved source path"):
            backup._registry_inventory([{
                "name": "actions",
                "source_type": "local_db",
                "source_path": safe,
                "restore_path": ".artha-local/actions.db",
            }], "personal-state-files")

    @pytest.mark.skipif(os.name != "nt", reason="Windows junction proof")
    def test_personal_refuses_real_junction_into_work(
        self, mock_backup_env, tmp_path,
    ):
        work = foundation._config["STATE_DIR"] / "work"
        work.mkdir()
        (work / "actions.db").write_bytes(b"must-not-read")
        junction = foundation._config["STATE_DIR"] / "work-junction"
        result = subprocess.run([
            "cmd", "/c", "mklink", "/J", str(junction), str(work),
        ], capture_output=True, text=True)
        if result.returncode != 0:
            pytest.skip("directory junction creation unavailable")
        with pytest.raises(ValueError, match="linked path component|Work"):
            backup._registry_inventory([{
                "name": "actions",
                "source_type": "local_db",
                "source_path": junction / "actions.db",
                "restore_path": ".artha-local/actions.db",
            }], "personal-state-files")

    @pytest.mark.skipif(os.name != "nt", reason="Windows symlink proof")
    def test_personal_refuses_real_symlink_into_work(
        self, mock_backup_env, tmp_path,
    ):
        work = foundation._config["STATE_DIR"] / "work"
        work.mkdir(exist_ok=True)
        (work / "secret.db").write_bytes(b"must-not-read")
        link = foundation._config["STATE_DIR"] / "work-link"
        try:
            link.symlink_to(work, target_is_directory=True)
        except OSError:
            pytest.skip("directory symlink creation unavailable")
        with pytest.raises(ValueError, match="linked path component|Work"):
            backup._registry_inventory([{
                "name": "secret",
                "source_type": "local_db",
                "source_path": link / "secret.db",
                "restore_path": ".artha-local/secret.db",
            }], "personal-state-files")

    @pytest.mark.parametrize("raw", [
        "state/sub/../work/actions.db",
        r"state\Sub\..\WORK\x",
    ])
    def test_personal_source_normalizes_traversal_before_any_probe(
        self, mock_backup_env, monkeypatch, raw,
    ):
        source = foundation._config["STATE_DIR"].parent / raw
        probe = []
        monkeypatch.setattr(
            Path,
            "lstat",
            lambda path, *_a, **_kw: probe.append(path)
            or (_ for _ in ()).throw(AssertionError("lstat reached")),
        )
        with pytest.raises(ValueError, match="WORK PROTECTION"):
            backup._registry_inventory([{
                "name": "work",
                "source_type": "local_db",
                "source_path": source,
                "restore_path": ".artha-local/actions.db",
            }], "personal-state-files")
        assert probe == []

    def test_personal_registry_refuses_work_action_path_before_lstat(
        self, mock_backup_env, monkeypatch,
    ):
        import action_queue

        work_db = foundation._config["STATE_DIR"] / "Work" / "actions.db"
        monkeypatch.setattr(
            action_queue.ActionQueue,
            "_resolve_db_path",
            staticmethod(lambda _root: work_db),
        )
        with pytest.raises(PermissionError, match="WORK PROTECTION"):
            backup.load_backup_registry(scope="personal-state-files")

    @pytest.mark.parametrize("work_case", [
        "work/actions.db",
        "Work/actions.db",
        "WORK/actions.db",
    ])
    def test_personal_source_path_rejects_work_before_probe(
        self, mock_backup_env, monkeypatch, work_case,
    ):
        source = foundation._config["STATE_DIR"] / work_case
        source.parent.mkdir(parents=True, exist_ok=True)
        source.write_bytes(b"must-not-read")
        read_calls = []
        monkeypatch.setattr(
            backup, "_sqlite_online_snapshot",
            lambda _path: read_calls.append(True) or b"image",
        )
        with pytest.raises(ValueError, match="WORK PROTECTION"):
            backup._registry_inventory([{
                "name": "actions",
                "source_type": "local_db",
                "source_path": source,
                "restore_path": ".artha-local/actions.db",
            }], "personal-state-files")
        assert read_calls == []

    @pytest.mark.parametrize("work_path", [
        "state/Work/x.md",
        "state/WORK/",
    ])
    def test_personal_registry_rejects_work_in_any_case(
        self, mock_backup_env, work_path,
    ):
        entry = {
            "name": "work",
            "source_type": "state_plain",
            "source_path": foundation._config["STATE_DIR"] / "work.md",
            "restore_path": work_path,
        }
        entry["source_path"].write_text("work")
        with pytest.raises(ValueError, match="WORK PROTECTION"):
            backup._registry_inventory(
                [entry], "personal-state-files",
            )

    def test_rollback_paths_are_collision_free_and_exclusive(
        self, mock_backup_env, tmp_path, capsys,
    ):
        state_dir = foundation._config["STATE_DIR"]
        one = state_dir / "a" / "b.md"
        two = state_dir / "a__b.md"
        one.parent.mkdir(parents=True)
        one.write_text("---\n" + "word " * 30)
        two.write_text("---\n" + "word " * 30)
        records = {
            "state/a/b.md": (
                "state_plain", "nested", b"nested-cipher", {},
            ),
            "state/a__b.md": (
                "state_plain", "flat", b"flat-cipher", {},
            ),
        }
        archive_path = _create_v3_zip(
            foundation._config["BACKUP_DIR"], "2026-03-14", records,
        )
        catalog = backup._load_manifest()["snapshots"][
            "daily/2026-03-14.zip"
        ]
        original = backup._restore_destination
        backup._restore_destination = lambda root, restore_path: (
            state_dir / restore_path.removeprefix("state/")
        )
        try:
            with (
                patch("backup.check_age_installed", return_value=True),
                patch("backup.get_private_key", return_value="key"),
                patch(
                    "backup._age_decrypt_bytes",
                    return_value=b"---\n" + b"word " * 30,
                ),
            ):
                backup._restore_from_zip(
                    archive_path,
                    None,
                    False,
                    confirm=True,
                    expected_catalog=catalog,
                )
            rollback = (
                foundation._config["BACKUP_DIR"] / "pre-restore"
            ).rglob("*")
            files = [path for path in rollback if path.is_file()]
            assert {path.name for path in files} >= {
                "b.md",
                "a__b.md",
            }
            assert len({path.resolve() for path in files}) == len(files)
        finally:
            backup._restore_destination = original

    def test_restore_refuses_preexisting_rollback_directory(
        self, mock_backup_env, monkeypatch,
    ):
        archive_path = _create_v3_zip(
            foundation._config["BACKUP_DIR"],
            "2026-03-14",
            {
                "state/goals.md": (
                    "state_plain", "goals", b"cipher", {},
                ),
            },
        )
        catalog = backup._load_manifest()["snapshots"][
            "daily/2026-03-14.zip"
        ]
        fixed = datetime(2026, 3, 14, tzinfo=timezone.utc)
        monkeypatch.setattr(
            backup,
            "datetime",
            SimpleNamespace(now=lambda _tz: fixed),
        )
        monkeypatch.setattr(
            backup,
            "uuid4",
            lambda: SimpleNamespace(hex="fixed"),
        )
        occupied = (
            foundation._config["BACKUP_DIR"]
            / "pre-restore"
            / "20260314T000000000000Z-fixed"
        )
        backup._ensure_private_directory(occupied.parent)
        backup._ensure_private_directory(occupied)
        with (
            patch("backup.check_age_installed", return_value=True),
            patch("backup.get_private_key", return_value="key"),
            patch(
                "backup._age_decrypt_bytes",
                return_value=b"---\n" + b"word " * 30,
            ),
            pytest.raises(SystemExit),
        ):
            backup._restore_from_zip(
                archive_path,
                None,
                False,
                confirm=True,
                expected_catalog=catalog,
            )
        assert list(occupied.iterdir()) == []

    def test_publish_race_compares_pinned_inventory(
        self, mock_backup_env, monkeypatch,
    ):
        source = foundation._config["STATE_DIR"] / "goals.md"
        source.write_text("---\n" + "word " * 30)
        registry = [{
            "name": "goals",
            "source_type": "state_plain",
            "source_path": source,
            "restore_path": "state/goals.md",
        }]
        destination = (
            foundation._config["BACKUP_DIR"]
            / "daily"
            / "2026-03-09.zip"
        )
        from contextlib import contextmanager
        @contextmanager
        def racing_lock(_scope="combined-state-files"):
            destination.parent.mkdir(parents=True, exist_ok=True)
            destination.write_bytes(b"foreign")
            yield
        monkeypatch.setattr(backup, "_publication_lock", racing_lock)
        monkeypatch.setattr(
            backup, "_load_manifest",
            lambda _scope="combined-state-files": {
                "snapshots": {
                    "daily/2026-03-09.zip": {
                        "sha256": hashlib.sha256(b"foreign").hexdigest(),
                    },
                },
            },
        )
        monkeypatch.setattr(
            backup, "_same_day_revisions",
            lambda *_args: False,
        )
        with (
            patch("backup.get_public_key", return_value="key"),
            patch("backup.age_encrypt", return_value=True),
        ):
            assert backup.backup_snapshot(
                registry, today=date(2026, 3, 9),
            ) == 0

    @pytest.mark.parametrize("same_revision,expected", [
        (True, backup.BACKUP_DEFERRED),
        (False, 0),
    ])
    def test_second_publication_lock_compares_concurrent_inventory(
        self, mock_backup_env, monkeypatch, same_revision, expected,
    ):
        source = foundation._config["STATE_DIR"] / "private.md.age"
        source.write_bytes(_fake_age_bytes("race-during-stage"))
        registry = [{
            "name": "private",
            "source_type": "state_encrypted",
            "source_path": source,
            "restore_path": "state/private.md.age",
        }]
        destination = (
            foundation._config["BACKUP_DIR"]
            / "daily"
            / "2026-03-09.zip"
        )
        entries = [0]
        from contextlib import contextmanager
        @contextmanager
        def racing_lock(_scope="combined-state-files"):
            entries[0] += 1
            if entries[0] == 2:
                destination.write_bytes(b"winner")
            yield
        monkeypatch.setattr(backup, "_publication_lock", racing_lock)
        monkeypatch.setattr(
            backup, "_load_manifest",
            lambda _scope="combined-state-files": {
                "snapshots": {
                    "daily/2026-03-09.zip": {
                        "sha256": hashlib.sha256(b"winner").hexdigest(),
                    },
                },
            },
        )
        monkeypatch.setattr(
            backup,
            "_same_day_revisions",
            lambda *_args: same_revision,
        )
        assert backup.backup_snapshot(
            registry, today=date(2026, 3, 9),
        ) == expected

    @pytest.mark.parametrize("same_revision,expected", [
        (False, 0),
        (True, backup.BACKUP_DEFERRED),
    ])
    def test_publish_file_exists_race_checks_inventory(
        self, mock_backup_env, monkeypatch, same_revision, expected,
    ):
        source = foundation._config["STATE_DIR"] / "private.md.age"
        source.write_bytes(_fake_age_bytes("publish-race"))
        registry = [{
            "name": "private",
            "source_type": "state_encrypted",
            "source_path": source,
            "restore_path": "state/private.md.age",
        }]
        destination = (
            foundation._config["BACKUP_DIR"]
            / "daily"
            / "2026-03-09.zip"
        )

        def race_publish(_staged, target):
            target.write_bytes(b"winner")
            raise FileExistsError

        monkeypatch.setattr(backup, "publish_new_archive", race_publish)
        monkeypatch.setattr(
            backup, "_load_manifest",
            lambda _scope="combined-state-files": {
                "snapshots": {
                    "daily/2026-03-09.zip": {
                        "sha256": hashlib.sha256(b"winner").hexdigest(),
                    },
                },
            },
        )
        monkeypatch.setattr(
            backup, "_same_day_revisions", lambda *_args: same_revision,
        )
        assert backup.backup_snapshot(
            registry, today=date(2026, 3, 9),
        ) == expected
        assert destination.read_bytes() == b"winner"
    def test_personal_and_combined_gfs_storage_catalog_and_rotation_are_separate(
        self, mock_backup_env, monkeypatch,
    ):
        source = foundation._config["STATE_DIR"] / "goals.md"
        source.write_text("---\nschema_version: '1'\n---\n" + "word " * 40)
        registry = [{
            "name": "goals",
            "source_type": "state_plain",
            "source_path": source,
            "restore_path": "state/goals.md",
        }]
        monkeypatch.setitem(backup.GFS_RETENTION, "daily", 1)
        monkeypatch.setattr(backup, "_archive_recoverable", lambda *_a, **_kw: True)
        with (
            patch(
                "backup.age_encrypt",
                side_effect=lambda _key, _src, dst: (dst.write_bytes(b"encrypted") or True),
            ),
            patch("backup._age_encrypt_bytes", return_value=b"encrypted"),
            patch("backup.get_public_key", return_value="age-key"),
        ):
            assert backup.backup_snapshot(
                registry, today=date(2026, 3, 9),
            ) == 1
            assert backup.backup_snapshot(
                registry,
                today=date(2026, 3, 9),
                scope="personal-state-files",
            ) == 1
            assert backup.backup_snapshot(
                registry,
                today=date(2026, 3, 10),
                scope="personal-state-files",
            ) == 1
        base = foundation._config["BACKUP_DIR"]
        assert (base / "daily" / "2026-03-09.zip").exists()
        assert (
            base / "personal-state-files" / "daily" / "2026-03-10.zip"
        ).exists()
        assert not (
            base / "personal-state-files" / "daily" / "2026-03-09.zip"
        ).exists()
        assert set(
            backup._load_manifest(scope="combined-state-files")["snapshots"],
        ) == {"daily/2026-03-09.zip"}
        assert set(
            backup._load_manifest(scope="personal-state-files")["snapshots"],
        ) == {"daily/2026-03-10.zip"}

    def test_same_day_database_change_replaces_unprotected_image(
        self, mock_backup_env, monkeypatch,
    ):
        monkeypatch.setattr(backup, "get_private_key", lambda: "synthetic")
        monkeypatch.setattr(backup, "_age_decrypt_bytes", lambda _key, data: data)
        source = foundation._config["ARTHA_LOCAL_DIR"] / "actions.db"
        source.parent.mkdir(exist_ok=True)
        connection = sqlite3.connect(source)
        connection.execute("CREATE TABLE sample (value TEXT)")
        connection.execute("INSERT INTO sample VALUES ('one')")
        connection.commit()
        connection.close()
        registry = [{
            "name": "actions",
            "source_type": "local_db",
            "source_path": source,
            "restore_path": ".artha-local/actions.db",
        }]
        with (
            patch("backup.get_public_key", return_value="key"),
            patch("backup._age_encrypt_bytes", side_effect=lambda _key, data: data),
        ):
            assert backup.backup_snapshot(
                registry, today=date(2026, 3, 9),
            ) == 1
        connection = sqlite3.connect(source)
        connection.execute("INSERT INTO sample VALUES ('two')")
        connection.commit()
        connection.close()
        with (
            patch("backup.get_public_key", return_value="key"),
            patch("backup._age_encrypt_bytes", side_effect=lambda _key, data: data),
        ):
            assert backup.backup_snapshot(
                registry, today=date(2026, 3, 9), run_id="synthetic", attempt=1,
                coverage_path=mock_backup_env / "coverage",
            ) == 1

    def test_process_shared_writer_blocks_exclusive_restore_fence(self, tmp_path):
        from catchup_core.session_lock import SessionBusy

        ready = tmp_path / "ready"
        release = tmp_path / "release"
        child_code = "\n".join([
            "from pathlib import Path",
            "from catchup_core.session_lock import installation_fence",
            "import sqlite3,sys,time",
            "root=Path(sys.argv[1]); ready=Path(sys.argv[2]); release=Path(sys.argv[3])",
            "root.mkdir(parents=True,exist_ok=True)",
            "with installation_fence(root):",
            " db=sqlite3.connect(root/'actions.db')",
            " db.execute('PRAGMA journal_mode=WAL')",
            " db.execute('CREATE TABLE IF NOT EXISTS writer (value TEXT)')",
            " db.execute('BEGIN IMMEDIATE')",
            " db.execute(\"INSERT INTO writer VALUES ('held')\")",
            " ready.write_text('ready')",
            " while not release.exists(): time.sleep(0.02)",
            " db.commit(); db.close()",
        ])
        env = {
            **os.environ,
            "PYTHONPATH": str(Path(backup.__file__).parent),
        }
        child = subprocess.Popen([
            sys.executable,
            "-c",
            child_code,
            str(tmp_path / "runtime"),
            str(ready),
            str(release),
        ], env=env)
        try:
            assert wait_for(ready.exists, timeout=10)
            with pytest.raises(SessionBusy):
                with backup._restore_writer_fence(
                    tmp_path / "runtime" / "actions.db",
                    database=True,
                ):
                    pass
        finally:
            release.write_text("done")
            child.wait(timeout=10)

    @pytest.mark.parametrize(
        "entry,error",
        [
            (
                {
                    "name": "x",
                    "source_type": "state_plain",
                    "source_path": "missing",
                    "restore_path": "state/x.md",
                },
                "missing",
            ),
            (
                {
                    "name": "x",
                    "source_type": "state_plain",
                    "source_path": "present",
                    "restore_path": "unknown/x.md",
                },
                "outside configured roots",
            ),
        ],
    )
    def test_registry_inventory_rejects_unbound_source_identities(
        self, mock_backup_env, entry, error,
    ):
        root = foundation._config["ARTHA_DIR"]
        if entry["source_path"] == "present":
            source = root / "present"
            source.write_text("present")
            entry["source_path"] = source
        else:
            entry["source_path"] = root / entry["source_path"]
        with pytest.raises((FileNotFoundError, ValueError), match=error):
            backup._registry_inventory([entry], "combined-state-files")

    def test_payload_verification_enforces_revision_and_stream_plan(
        self, mock_backup_env,
    ):
        record = {
            "restore_path": "state/example.md",
            "source_type": "state_plain",
            "name": "example",
            "data": {
                "entry": "payload/1.age",
                "sha256": hashlib.sha256(b"cipher").hexdigest(),
                "size": len(b"cipher"),
            },
            "streams": {
                "tag": {
                    "entry": "payload/2.age",
                    "sha256": hashlib.sha256(b"stream-cipher").hexdigest(),
                    "size": len(b"stream-cipher"),
                },
            },
            "inventory_entry": {
                "revision": hashlib.sha256(_good_markdown()).hexdigest(),
                "required_streams": [{
                    "name": "tag",
                    "sha256": hashlib.sha256(b"stream").hexdigest(),
                }],
            },
        }
        archive_path = foundation._config["BACKUP_DIR"] / "payload.zip"
        with zipfile.ZipFile(archive_path, "w") as archive:
            archive.writestr("payload/1.age", b"cipher")
            archive.writestr("payload/2.age", b"stream-cipher")
        with zipfile.ZipFile(archive_path) as loaded:
            with patch(
                "backup._age_decrypt_bytes",
                side_effect=[_good_markdown(), b"stream"],
            ):
                assert backup._verify_payloads(loaded, [record], "key")[0][
                    "stream_values"
                ] == {"tag": b"stream"}

        bad_revision = {**record, "inventory_entry": {
            **record["inventory_entry"], "revision": "0" * 64,
        }}
        with zipfile.ZipFile(archive_path) as loaded, patch(
            "backup._age_decrypt_bytes",
            side_effect=[_good_markdown(), b"stream"],
        ), pytest.raises(ValueError, match="PINNED REVISION"):
            backup._verify_payloads(loaded, [bad_revision], "key")

        bad_stream = {**record, "inventory_entry": {
            **record["inventory_entry"],
            "required_streams": [{"name": "tag", "sha256": "0" * 64}],
        }}
        with zipfile.ZipFile(archive_path) as loaded, patch(
            "backup._age_decrypt_bytes",
            side_effect=[_good_markdown(), b"stream"],
        ), pytest.raises(ValueError, match="PINNED STREAM"):
            backup._verify_payloads(loaded, [bad_stream], "key")

    def test_same_day_exact_revision_defers_and_corrupt_is_refused(
        self, mock_backup_env,
    ):
        source = foundation._config["STATE_DIR"] / "private.md.age"
        source.write_bytes(_fake_age_bytes("same-day"))
        registry = [{
            "name": "private",
            "source_type": "state_encrypted",
            "source_path": source,
            "restore_path": "state/private.md.age",
        }]
        assert backup.backup_snapshot(
            registry, today=date(2026, 3, 9),
        ) == 1
        archive = (
            foundation._config["BACKUP_DIR"]
            / "daily"
            / "2026-03-09.zip"
        )
        assert backup.backup_snapshot(
            registry, today=date(2026, 3, 9),
        ) == backup.BACKUP_DEFERRED
        archive.write_bytes(b"corrupt")
        assert backup.backup_snapshot(
            registry, today=date(2026, 3, 9),
        ) == 0

    def test_snapshot_refuses_source_change_during_capture(
        self, mock_backup_env, monkeypatch,
    ):
        source = foundation._config["STATE_DIR"] / "private.md.age"
        source.write_bytes(_fake_age_bytes("stable"))
        registry = [{
            "name": "private",
            "source_type": "state_encrypted",
            "source_path": source,
            "restore_path": "state/private.md.age",
        }]
        plans = [backup._registry_inventory(registry, "combined-state-files")]
        original = backup._registry_inventory
        monkeypatch.setattr(
            backup,
            "_registry_inventory",
            lambda registry, scope: plans.pop(0) if plans else {
                **original(registry, scope),
                "state/private.md.age": {"revision": "changed"},
            },
        )
        assert backup.backup_snapshot(
            registry, today=date(2026, 3, 9),
        ) == 0

    def test_personal_status_and_failed_retirement_are_scoped(
        self, mock_backup_env, monkeypatch,
    ):
        monkeypatch.setattr(backup, "_archive_recoverable", lambda *_a: False)
        personal = foundation._config["BACKUP_DIR"] / "personal-state-files" / "daily"
        personal.mkdir(parents=True)
        old = personal / "2026-03-01.zip"
        new = personal / "2026-03-02.zip"
        old.write_bytes(b"old")
        new.write_bytes(b"new")
        outer = {"snapshots": {
            "daily/2026-03-01.zip": {},
            "daily/2026-03-02.zip": {},
        }}
        monkeypatch.setitem(backup.GFS_RETENTION, "daily", 1)
        with pytest.raises(RuntimeError, match="recoverable"):
            backup._retire_old_archives(
                personal, new, outer, "personal-state-files",
            )
        assert old.exists()
        backup.do_backup_status(scope="personal-state-files")
        backup.main(["status", "--personal"])

    @pytest.mark.skipif(os.name != "nt", reason="Windows source case proof")
    def test_registry_inventory_rejects_case_alias(
        self, mock_backup_env,
    ):
        source = foundation._config["STATE_DIR"] / "GOALS.md"
        source.write_text("synthetic")
        registry = [{
            "name": "goals",
            "source_type": "state_plain",
            "source_path": Path(str(source).lower()),
            "restore_path": "state/GOALS.md",
        }]
        with pytest.raises(ValueError, match="case"):
            backup._registry_inventory(registry, "combined-state-files")

    def test_registry_inventory_rejects_external_and_mismatched_paths(
        self, mock_backup_env, monkeypatch,
    ):
        outside = foundation._config["ARTHA_DIR"] / "outside.db"
        outside.write_bytes(b"database")
        monkeypatch.setitem(sys.modules, "action_queue", None)
        with pytest.raises(ValueError, match="outside configured roots"):
            backup._registry_inventory([{
                "name": "outside",
                "source_type": "local_db",
                "source_path": outside,
                "restore_path": ".artha-local/outside.db",
            }], "combined-state-files")

        config = foundation._config["CONFIG_DIR"] / "settings.yaml"
        config.write_text("enabled: true\n")
        with pytest.raises(ValueError, match="identity mismatch"):
            backup._registry_inventory([{
                "name": "config",
                "source_type": "config",
                "source_path": config,
                "restore_path": "config/wrong.yaml",
            }], "combined-state-files")

        local = foundation._config["ARTHA_LOCAL_DIR"] / "local.db"
        local.parent.mkdir(exist_ok=True)
        local.write_bytes(b"database")
        with pytest.raises(ValueError, match="identity mismatch|SQLite"):
            backup._registry_inventory([{
                "name": "local",
                "source_type": "local_db",
                "source_path": local,
                "restore_path": ".artha-local/wrong.db",
            }], "combined-state-files")

    def test_same_day_corrupt_archive_with_matching_digest_is_refused(
        self, mock_backup_env,
    ):
        archive = foundation._config["BACKUP_DIR"] / "bad.zip"
        archive.write_bytes(b"not-a-zip")
        assert not backup._same_day_revisions(
            archive,
            {"sha256": hashlib.sha256(b"not-a-zip").hexdigest()},
            {},
        )

    def test_publication_lock_race_refuses_changed_same_day(
        self, mock_backup_env, monkeypatch,
    ):
        source = foundation._config["STATE_DIR"] / "private.md.age"
        source.write_bytes(_fake_age_bytes("race"))
        registry = [{
            "name": "private",
            "source_type": "state_encrypted",
            "source_path": source,
            "restore_path": "state/private.md.age",
        }]
        destination = (
            foundation._config["BACKUP_DIR"]
            / "daily"
            / "2026-03-09.zip"
        )
        from contextlib import contextmanager
        @contextmanager
        def racing_lock(_scope="combined-state-files"):
            destination.parent.mkdir(parents=True, exist_ok=True)
            destination.write_bytes(b"winner")
            yield
        monkeypatch.setattr(backup, "_publication_lock", racing_lock)
        monkeypatch.setattr(
            backup, "_load_manifest",
            lambda _scope="combined-state-files": {
                "snapshots": {"daily/2026-03-09.zip": {"sha256": "winner"}},
            },
        )
        assert backup.backup_snapshot(
            registry, today=date(2026, 3, 9),
        ) == 0
