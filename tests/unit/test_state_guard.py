"""state_guard: off-repo snapshots, shrink refusal, and the loud freshness check."""
from __future__ import annotations

import json
import os
import sqlite3
import subprocess
import sys
import zipfile
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

import state_guard as sg

REAL_DECRYPT_OK = sg._decrypt_ok


def _mirror_revision_source(path, content):
    with zipfile.ZipFile(path, "w") as archive:
        archive.writestr("synthetic", content)
    (path.parent.parent / "manifest.json").write_text(json.dumps({"snapshots": {
        f"daily/{path.name}": {"sha256": sg._sha256(path)},
    }}))


def _mirror_catalog(src):
    catalog = src / "manifest.json"
    data = json.loads(catalog.read_text()) if catalog.exists() else {"snapshots": {}}
    for archive in src.glob("*/*.zip"):
        key = f"{archive.parent.name}/{archive.name}"
        if key not in data["snapshots"] or data["snapshots"][key].get("sha256") == "auto":
            data["snapshots"][key] = {"sha256": sg._sha256(archive)}
    catalog.write_text(json.dumps(data))


@pytest.fixture
def env(tmp_path, monkeypatch):
    state = tmp_path / "state"
    state.mkdir()
    for n in ("goals.md", "memory.md", "finance.md.age", "open_items.md", "kids.md.age"):
        (state / n).write_text("---\ndomain: x\n---\nbody\n")
    (state / "telemetry.jsonl").write_text("noise")
    monkeypatch.setenv("ARTHA_STATE_BACKUP_DIR", str(tmp_path / "backups"))
    monkeypatch.setattr(sg, "_decrypt_ok", lambda *_a: (True, "synthetic key"))
    monkeypatch.setattr(sg, "STATIC_RECOVERY_CURSOR_PATHS", ())
    return state


def test_snapshot_copies_state_files_outside_the_checkout(env):
    code, _ = sg.snapshot(env)
    assert code == 0
    snap = sg.list_snapshots()[-1]
    man = json.loads((snap / "manifest.json").read_text())
    assert set(man["files"]) == {"goals.md", "memory.md", "finance.md.age", "open_items.md", "kids.md.age"}
    assert env not in snap.parents


@pytest.mark.parametrize("scope", [sg.COMBINED_SCOPE, sg.PERSONAL_SCOPE])
def test_empty_snapshot_member_leaves_live_copy_and_makes_restore_and_drill_incomplete(
    env, tmp_path, monkeypatch, scope,
):
    import backup

    empty = env / "goals.md"
    empty.write_bytes(b"")
    other = env / "memory.md"
    monkeypatch.setattr(backup, "load_backup_registry", lambda **_: [
        {"source_path": path, "restore_path": f"state/{path.name}", "source_type": "state_plain"}
        for path in (empty, other)
    ])
    code, message = sg.snapshot(env, scope=scope)
    assert code == 0, message
    current = b"live State File bytes\n"
    empty.write_bytes(current)
    relative = empty.name if scope == sg.COMBINED_SCOPE else f"state/{empty.name}"
    target = tmp_path / "restored"
    code, message = sg.restore(target, scope=scope, _state_dir=env)
    assert code == 1 and f"Restore incomplete: {relative}" in message
    assert not (target / relative).exists()
    assert (target / relative).with_name(other.name).read_bytes() == other.read_bytes()
    code, message = sg.drill(env, scope=scope)
    assert code == 1 and f"Restore incomplete: {relative}" in message
    assert empty.read_bytes() == current


def test_state_inventory_excludes_both_skill_cache_names(env):
    (env / "skills_cache.json").write_text("{}")
    (env / "personal_skills_cache.json").write_text("{}")
    assert set(path.name for path in sg._state_files(env)) == {
        "goals.md", "memory.md", "finance.md.age", "open_items.md", "kids.md.age",
    }


def test_empty_state_is_never_snapshotted(tmp_path, monkeypatch):
    monkeypatch.setenv("ARTHA_STATE_BACKUP_DIR", str(tmp_path / "b"))
    empty = tmp_path / "state"
    empty.mkdir()
    assert sg.snapshot(empty)[0] == 3
    assert sg.list_snapshots() == []


@pytest.mark.skipif(os.name != "nt", reason="Windows owner-private DACL contract")
def test_snapshot_refuses_an_inherited_nonprivate_backup_root(env, tmp_path, monkeypatch):
    unsafe = tmp_path / "unsafe-backups"
    unsafe.mkdir()
    result = subprocess.run(
        ["icacls", str(unsafe), "/grant", "*S-1-1-0:(OI)(CI)(R)"],
        check=False, capture_output=True,
    )
    assert result.returncode == 0
    monkeypatch.setenv("ARTHA_STATE_BACKUP_DIR", str(unsafe))

    with pytest.raises(OSError, match="private directory"):
        sg.snapshot(env)
    assert not any(unsafe.iterdir())


def test_a_wiped_state_cannot_replace_a_good_backup(env):
    assert sg.snapshot(env)[0] == 0
    for p in list(env.glob("*.md"))[:3]:
        p.unlink()
    code, msg = sg.snapshot(env)
    assert code == 3 and "REFUSED" in msg
    assert len(sg.list_snapshots()) == 1
    assert sg.snapshot(env, force=True)[0] == 0


def test_check_is_loud_when_no_backup_exists(env):
    code, msg = sg.check(env)
    assert code == 1 and "NO STATE BACKUP" in msg


def test_check_self_heals_when_asked_and_state_is_healthy(env):
    code, _ = sg.check(env, snapshot_if_stale=True)
    assert code == 0 and len(sg.list_snapshots()) == 1
    assert sg.check(env)[0] == 0


def test_check_fails_when_state_shrinks(env):
    sg.snapshot(env)
    for p in list(env.glob("*.md"))[:3]:
        p.unlink()
    code, msg = sg.check(env, snapshot_if_stale=True)
    assert code == 1 and "STATE SHRANK" in msg
    assert len(sg.list_snapshots()) == 1


def test_check_fails_when_snapshot_is_too_old(env):
    sg.snapshot(env)
    mf = sg.list_snapshots()[-1] / "manifest.json"
    man = json.loads(mf.read_text())
    man["created"] = (datetime.now(timezone.utc) - timedelta(hours=100)).isoformat(timespec="seconds")
    mf.write_text(json.dumps(man))
    code, msg = sg.check(env)
    assert code == 1 and "NO STATE BACKUP SINCE" in msg
    assert sg.check(env, snapshot_if_stale=True)[0] == 0


def test_verify_detects_tampering_and_passes_when_clean(env):
    sg.snapshot(env)
    assert sg.verify(decrypt=False)[0] == 0
    (sg.list_snapshots()[-1] / "goals.md").write_text("tampered")
    code, msg = sg.verify(decrypt=False)
    assert code == 1 and "goals.md" in msg


def test_restore_refuses_a_non_empty_destination_and_restores_into_an_empty_one(env, tmp_path):
    sg.snapshot(env)
    busy = tmp_path / "busy"
    busy.mkdir()
    (busy / "x.md").write_text("keep me")
    code, msg = sg.restore(busy)
    assert code == 1 and "REFUSED" in msg and (busy / "x.md").read_text() == "keep me"
    code, msg = sg.restore(tmp_path / "fresh")
    assert code == 0 and (tmp_path / "fresh" / "goals.md").read_text() == (env / "goals.md").read_text()


@pytest.mark.skipif(sys.platform != "win32", reason="requires native Windows named streams")
def test_snapshot_restores_distinct_named_stream_sidecars_in_same_directory(
    env, tmp_path,
):
    import backup

    folder = env / "nested"
    folder.mkdir()
    reserved = env / ".streams"
    reserved.mkdir()
    (reserved / "payload.md").write_bytes(b"not a sidecar")
    expected = {
        "nested/first.md": {"proof": b"first", "extra": b"\x00\xff"},
        "nested/second.md": {"proof": b"second"},
        "nested/third.md": {"proof": b"third"},
    }
    for relative, streams in expected.items():
        path = env / relative
        path.write_bytes(relative.encode())
        for name, content in streams.items():
            backup._write_named_stream(path, name, content)
    assert sg.snapshot(env)[0] == 0
    snapshot = sg.list_snapshots()[-1]
    files = sg._manifest(snapshot)["files"]
    mappings = {}
    for relative, streams in expected.items():
        for name, content in streams.items():
            descriptor = files[relative]["streams"][name]
            mappings[relative, name] = descriptor["path"]
            assert (snapshot / descriptor["path"]).read_bytes() == content
            assert descriptor["sha256"] == sg.hashlib.sha256(content).hexdigest()
            assert descriptor["size"] == len(content)
    assert len(set(mappings.values())) == len(mappings)
    assert all(Path(path).parts[0] != ".streams" for path in mappings.values())
    assert sg.verify(decrypt=False)[0] == 0
    destination = tmp_path / "restored"
    assert sg.restore(destination)[0] == 0
    assert (destination / ".streams" / "payload.md").read_bytes() == b"not a sidecar"
    for relative, streams in expected.items():
        target = destination / relative
        assert target.read_bytes() == (env / relative).read_bytes()
        assert backup._read_named_streams(target) == streams
    assert sg.snapshot(env)[0] == 0
    later = sg._manifest(sg.list_snapshots()[-1])["files"]
    assert {
        (relative, name): later[relative]["streams"][name]["path"]
        for relative, name in mappings
    } == mappings


@pytest.mark.skipif(os.name != "nt", reason="Windows named streams")
def test_dlp_stream_is_excluded_but_unknown_stream_fails_closed(env, tmp_path):
    import backup

    source = env / "goals.md"
    backup._write_named_stream(source, "sec.endpointdlp", b"driver-owned")
    assert Path(str(source) + ":sec.endpointdlp").read_bytes() == b"driver-owned"
    backup._write_named_stream(source, "UserProof", b"\x00\xff")
    assert backup._read_named_streams(source) == {"UserProof": b"\x00\xff"}
    assert sg.snapshot(env)[0] == 0
    snapshot = sg.list_snapshots()[-1]
    manifest = sg._manifest(snapshot)
    assert set(manifest["files"]["goals.md"]["streams"]) == {"UserProof"}
    backup._write_named_stream(source, "sec.endpointdlp", b"driver-changed")
    destination = tmp_path / "restored"
    assert sg.restore(destination)[0] == 0
    assert backup._read_named_streams(destination / "goals.md") == {"UserProof": b"\x00\xff"}
    assert sg.drill(env, decrypt=False)[0] == 0
    backup._write_named_stream(source, "Unknown", b"not in snapshot")
    assert backup._read_named_streams(source)["Unknown"] == b"not in snapshot"
    assert sg.snapshot(env)[0] == 0
    assert set(sg._manifest(sg.list_snapshots()[-1])["files"]["goals.md"]["streams"]) == {
        "UserProof", "Unknown",
    }
    assert sg.verify(decrypt=False)[0] == 0


@pytest.mark.skipif(os.name != "nt", reason="Windows named streams")
def test_old_snapshot_dlp_is_not_required_or_restored(env, tmp_path):
    import backup

    source = env / "goals.md"
    backup._write_named_stream(source, "UserProof", b"user")
    assert sg.snapshot(env)[0] == 0
    snapshot = sg.list_snapshots()[-1]
    manifest = sg._manifest(snapshot)
    member = manifest["files"]["goals.md"]
    member["streams"]["sec.endpointdlp"] = {
        "path": "not-present.bin", "sha256": "0" * 64, "size": 1,
    }
    (snapshot / "manifest.json").write_text(json.dumps(manifest))
    assert sg.verify(decrypt=False)[0] == 0
    destination = tmp_path / "restored"
    assert sg.restore(destination)[0] == 0
    target = destination / "goals.md"
    backup._write_named_stream(target, "sec.endpointdlp", b"target-tag")
    assert backup._read_named_streams(target) == {"UserProof": b"user"}
    assert Path(str(target) + ":sec.endpointdlp").read_bytes() == b"target-tag"


@pytest.mark.skipif(os.name != "nt", reason="Windows named streams")
def test_combined_restore_and_drill_compare_named_stream_bytes(env, tmp_path, monkeypatch):
    import backup

    source = env / "goals.md"
    backup._write_named_stream(source, "UserProof", b"user")
    assert sg.snapshot(env)[0] == 0
    assert sg.drill(env, decrypt=False)[0] == 0
    backup._write_named_stream(source, "UserProof", b"changed")
    code, message = sg.drill(env, decrypt=False)
    assert code == 1 and "restored stream set mismatch" in message
    backup._write_named_stream(source, "UserProof", b"user")
    original = backup._write_named_stream

    def alter_target(path, name, content):
        original(path, name, b"wrong" if path.is_relative_to(tmp_path / "restored") else content)

    monkeypatch.setattr(backup, "_write_named_stream", alter_target)
    code, message = sg.restore(tmp_path / "restored")
    assert code == 1 and "restored stream set mismatch" in message


@pytest.mark.skipif(os.name != "nt", reason="Windows owner-private DACL contract")
def test_state_guard_refuses_unmarked_configurable_root_rewrite(env, tmp_path, monkeypatch):
    from catchup_core import quarantine_fs_windows as windows_fs

    root = tmp_path / "configured"
    root.mkdir()
    native = windows_fs._native()
    monkeypatch.setenv("ARTHA_STATE_BACKUP_DIR", str(root))
    with windows_fs.WindowsQuarantineDirectory.open(root, owner_private=False) as opened:
        before = native.security_bytes(opened.handle)
    assert not before[1] & native.SECURITY_DESCRIPTOR_CONTROL_DACL_PROTECTED
    with pytest.raises(OSError, match="private directory"):
        sg.snapshot(env)
    assert not (root / sg._OWNER_MARKER).exists()
    with windows_fs.WindowsQuarantineDirectory.open(root, owner_private=False) as opened:
        assert native.security_bytes(opened.handle) == before
    monkeypatch.delenv("ARTHA_STATE_BACKUP_DIR")
    home = tmp_path / "default-home"
    own = home / ".artha-local" / "state-backups"
    own.mkdir(parents=True)
    monkeypatch.setattr(sg.Path, "home", classmethod(lambda _cls: home))
    with windows_fs.WindowsQuarantineDirectory.open(own, owner_private=False) as opened:
        assert not native.security_bytes(opened.handle)[1] & native.SECURITY_DESCRIPTOR_CONTROL_DACL_PROTECTED
    assert sg.snapshot(env)[0] == 0
    with windows_fs.WindowsQuarantineDirectory.open(own) as opened:
        assert opened.identity == native.owner_private_check(opened.handle, directory=True)


@pytest.mark.skipif(os.name != "nt", reason="Windows owner-private DACL contract")
def test_state_guard_rewrites_configurable_root_only_with_matching_marker(env, tmp_path, monkeypatch):
    from catchup_core import quarantine_fs_windows as windows_fs

    root = tmp_path / "configured"
    root.mkdir()
    native = windows_fs._native()
    monkeypatch.setenv("ARTHA_STATE_BACKUP_DIR", str(root))
    marker = root / sg._OWNER_MARKER
    marker.write_text(json.dumps({"schema_version": 1, "checkout": str(tmp_path / "another")}))
    with windows_fs.WindowsQuarantineDirectory.open(root, owner_private=False) as opened:
        before = native.security_bytes(opened.handle)
    code, message = sg.snapshot(env)
    assert code == 1 and "OWNED BY ANOTHER CHECKOUT" in message
    with windows_fs.WindowsQuarantineDirectory.open(root, owner_private=False) as opened:
        assert native.security_bytes(opened.handle) == before
    marker.write_text(json.dumps({"schema_version": 1, "checkout": str(sg.ARTHA_DIR)}))
    assert sg.snapshot(env)[0] == 0
    with windows_fs.WindowsQuarantineDirectory.open(root) as opened:
        assert opened.identity == native.owner_private_check(opened.handle, directory=True)


@pytest.mark.skipif(os.name != "nt", reason="Windows junctions")
def test_junction_as_backup_root_is_refused_untouched(env, tmp_path, monkeypatch):
    target = tmp_path / "target"
    target.mkdir()
    link = tmp_path / "link"
    subprocess.run(["cmd", "/c", "mklink", "/J", str(link), str(target)], check=True, capture_output=True)
    monkeypatch.setenv("ARTHA_STATE_BACKUP_DIR", str(link))
    with pytest.raises(OSError, match="private directory"):
        sg.snapshot(env)
    assert not any(target.iterdir())


def test_ownership_lost_before_publication_publishes_nothing(env, monkeypatch):
    claim, calls = sg._claim_backup_root, []

    def lost_on_third_check(*args, **kwargs):
        calls.append(args)
        return (False, "synthetic ownership lost") if len(calls) == 3 else claim(*args, **kwargs)

    monkeypatch.setattr(sg, "_claim_backup_root", lost_on_third_check)
    assert sg.snapshot(env) == (1, "synthetic ownership lost")
    assert sg.list_snapshots() == [] and not list(sg.backup_root().glob(".tmp-*"))


def test_drill_checks_ownership_before_repairing_permissions(env, tmp_path):
    assert sg.snapshot(env)[0] == 0
    marker = sg.backup_root() / sg._OWNER_MARKER
    marker.write_text(json.dumps({"schema_version": 1, "checkout": str(tmp_path / "another")}))
    code, message = sg.drill(env, decrypt=False)
    assert code == 1 and "OWNED BY ANOTHER CHECKOUT" in message


@pytest.mark.parametrize("failing_check", [1, 2, 3, 4])
def test_folder_reported_changed_at_any_step_leaves_no_snapshot(env, monkeypatch, failing_check):
    """The refusal and rollback logic, on every platform; the POSIX swap tests cover the detection."""
    checks = []

    def unchanged(_folder):
        checks.append(1)
        return len(checks) < failing_check * 2 - 1  # two folders are asked at each step

    monkeypatch.setattr(sg._HeldFolder, "unchanged", unchanged)
    code, message = sg.snapshot(env)
    assert code == 1 and "CHANGED" in message
    assert not list(sg.backup_root().glob("*/manifest.json")) and not list(sg.backup_root().glob(".tmp-*"))


def test_verification_that_fails_to_run_rolls_the_publication_back(env, monkeypatch):
    def broken(*_args, **_kwargs):
        raise OSError("synthetic read failure")

    monkeypatch.setattr(sg, "_verify_snapshot", broken)
    with pytest.raises(OSError, match="synthetic read failure"):
        sg.snapshot(env)
    assert sg.list_snapshots() == []


def _sha_of(path: Path) -> str:
    return sg._sha256(path)


def test_only_the_newest_snapshot_counts_as_protection(env):
    import planning_signals as ps

    assert sg.snapshot(env)[0] == 0
    first = _sha_of(env / "goals.md")
    assert ps.backup_lookup()("state/goals.md", first)
    (env / "goals.md").write_text("---\ndomain: x\n---\nnewer\n")
    assert sg.snapshot(env)[0] == 0
    assert not ps.backup_lookup()("state/goals.md", first)  # the older snapshot can rotate away
    assert ps.backup_lookup()("state/goals.md", _sha_of(env / "goals.md"))


@pytest.mark.skipif(os.name != "nt", reason="Windows named streams")
def test_a_snapshot_with_a_damaged_stream_copy_protects_nothing(env):
    import planning_signals as ps

    Path(f"{env / 'goals.md'}:synthetic").write_bytes(b"stream")
    assert sg.snapshot(env)[0] == 0
    digest = _sha_of(env / "goals.md")
    assert ps.backup_lookup()("state/goals.md", digest)
    next((sg.list_snapshots()[-1] / ".streams").iterdir()).write_bytes(b"damaged")
    assert not ps.backup_lookup()("state/goals.md", digest)


def test_age_is_found_before_the_working_directory_changes(env, tmp_path, monkeypatch):
    import foundation

    program = tmp_path / "bin" / ("age.exe" if os.name == "nt" else "age")
    program.parent.mkdir()
    program.write_bytes(b"synthetic")
    program.chmod(0o700)
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(foundation, "get_age_bin", lambda: os.path.join("bin", program.name))
    seen = []
    monkeypatch.setattr(sg, "_decrypt_ok", lambda _path, age=None: (seen.append(age), (True, ""))[1])
    assert sg.snapshot(env)[0] == 0
    (env / "goals.md").write_text("---\ndomain: x\n---\nchanged\n")
    assert sg.snapshot(env)[0] == 0
    assert seen and set(seen) == {str(program)}


@pytest.mark.parametrize("scope", [sg.COMBINED_SCOPE, sg.PERSONAL_SCOPE])
def test_every_step_goes_through_the_held_folder(env, tmp_path, monkeypatch, scope):
    """Stands in for a POSIX folder swapped after the marker check: the held folder is no longer at its name."""
    if scope == sg.PERSONAL_SCOPE:
        monkeypatch.setattr(sg, "_scope_files", lambda *_a, **_kw: (
            {"state/goals.md": env / "goals.md"},
            [{"restore_path": "state/goals.md", "class": "state_plain",
              "revision": sg._sha256(env / "goals.md"), "required_streams": []}], ""))
    root = sg.backup_root()
    held = tmp_path / "held"
    sg._ensure_private_directory(held)

    @contextmanager
    def entered(folder):
        yield held / folder.path.relative_to(root)

    monkeypatch.setattr(sg._HeldFolder, "entered", entered, raising=False)
    code, _message = sg.snapshot(env, scope=scope)

    assert [path for path in root.rglob("*") if path.name not in {scope, ".lock"}] == []
    assert (held / sg._OWNER_MARKER).is_file()
    if os.name != "nt":  # the held folder really is not at its name, so no snapshot may be reported
        assert code == 1 and not list(held.rglob("manifest.json"))
    else:
        assert list(held.rglob("manifest.json"))


def test_unchanged_snapshot_is_not_reported_from_a_folder_that_was_swapped(env, monkeypatch):
    assert sg.snapshot(env)[0] == 0
    monkeypatch.setattr(sg._HeldFolder, "unchanged", lambda _folder: False)
    code, message = sg.snapshot(env)
    assert code == 1 and "CHANGED" in message


def _snapshot_killed_while_claiming(env: Path, stage: str) -> int:
    script = (
        "import os, sys, pathlib, state_guard as sg\n"
        "stage = sys.argv[2]\n"
        "def die(*_a, **_kw): os._exit(9)\n"
        "if stage == 'writing':\n"
        "    real = os.fdopen\n"
        "    os.fdopen = lambda fd, mode='r', *a, **kw: die() if mode == 'wb' else real(fd, mode, *a, **kw)\n"
        "else:\n"
        "    publish = sg.publish_new_archive\n"
        "    sg.publish_new_archive = lambda *a: (publish(*a), die())\n"
        "sg.snapshot(pathlib.Path(sys.argv[1]))\n"
    )
    return subprocess.run(
        [sys.executable, "-X", "utf8", "-c", script, str(env), stage],
        env={**os.environ, "PYTHONPATH": str(Path(sg.__file__).parent), "PYTHONDONTWRITEBYTECODE": "1"},
        capture_output=True, check=False,
    ).returncode


@pytest.mark.parametrize("stage", ["writing", "published"])
def test_a_kill_while_the_first_marker_is_made_does_not_lock_the_folder(env, stage):
    assert _snapshot_killed_while_claiming(env, stage) == 9
    code, message = sg.snapshot(env)
    assert code == 0, message
    assert sorted(path.name for path in sg.backup_root().glob(sg._OWNER_MARKER + "*")) == [sg._OWNER_MARKER]


def _marker_payload() -> bytes:
    return json.dumps({"schema_version": 1, "checkout": str(sg._resolved_checkout())}, indent=2).encode()


@pytest.mark.parametrize("length", [0, 1, 30, -1])
def test_a_partial_marker_in_an_empty_folder_is_replaced(env, length):
    root = sg.backup_root()
    sg._ensure_private_directory(root)
    (root / sg._OWNER_MARKER).write_bytes(_marker_payload()[:length])
    code, message = sg.snapshot(env)
    assert code == 0, message
    assert (root / sg._OWNER_MARKER).read_bytes() == _marker_payload()


@pytest.mark.parametrize("found", ["backup", "another"])
def test_a_partial_marker_stays_refused_when_the_folder_may_belong_to_another(env, tmp_path, found):
    root = sg.backup_root()
    sg._ensure_private_directory(root)
    content = _marker_payload()[:30]
    if found == "backup":
        (root / "20260101T000000000000Z").mkdir()
    else:
        content = b'{\n  "schema_version": 1,\n  "checkout": "Z:\\\\another'
    (root / sg._OWNER_MARKER).write_bytes(content)
    code, message = sg.snapshot(env)
    assert code == 1 and "OWNER INVALID" in message
    assert (root / sg._OWNER_MARKER).read_bytes() == content


def test_marker_publication_never_replaces_another_owner(env, tmp_path, monkeypatch):
    publish = sg.publish_new_archive
    other = json.dumps({"schema_version": 1, "checkout": str(tmp_path / "another")})

    def another_owner_first(staged, destination):
        destination.write_text(other)
        publish(staged, destination)

    monkeypatch.setattr(sg, "publish_new_archive", another_owner_first)
    code, message = sg.snapshot(env)
    assert code == 1 and "OWNED BY ANOTHER CHECKOUT" in message
    assert (sg.backup_root() / sg._OWNER_MARKER).read_text() == other


def _rename_from_another_process(folder: Path) -> bool:
    """True when a separate process could move the folder away (it is moved straight back)."""
    script = "import os,sys; s=sys.argv[1]; os.rename(s, s+'-moved'); os.rename(s+'-moved', s)"
    return subprocess.run([sys.executable, "-c", script, str(folder)], capture_output=True, check=False).returncode == 0


@pytest.mark.skipif(os.name != "nt", reason="Windows holds a folder against renaming")
@pytest.mark.parametrize("scope", [sg.COMBINED_SCOPE, sg.PERSONAL_SCOPE])
def test_backup_folders_cannot_be_moved_during_publication_or_rollback(env, monkeypatch, scope):
    if scope == sg.PERSONAL_SCOPE:
        monkeypatch.setattr(sg, "_scope_files", lambda *_a, **_kw: (
            {"state/goals.md": env / "goals.md"},
            [{"restore_path": "state/goals.md", "class": "state_plain",
              "revision": sg._sha256(env / "goals.md"), "required_streams": []}], ""))
    moved = []
    folders = [sg.backup_root()] + ([sg.backup_root() / scope] if scope == sg.PERSONAL_SCOPE else [])

    def probe(stage):
        moved.extend((stage, folder.name) for folder in folders if _rename_from_another_process(folder))

    claim = sg._claim_backup_root
    monkeypatch.setattr(sg, "_claim_backup_root",
                        lambda *a, **kw: (probe("ownership") if folders[-1].exists() else None, claim(*a, **kw))[1])

    def rejected(*_args, **_kwargs):
        probe("rollback")
        return 1, "synthetic verification failure"

    monkeypatch.setattr(sg, "_verify_snapshot", rejected)
    code, message = sg.snapshot(env, scope=scope)

    assert code == 1 and "no rotation" in message
    assert moved == []
    assert sg.list_snapshots(scope=scope) == []


@pytest.mark.skipif(os.name != "nt", reason="Windows holds a folder against renaming")
def test_configured_root_is_held_while_its_marker_authorizes_a_repair(env, monkeypatch):
    import backup

    root = sg.backup_root()
    root.mkdir()
    (root / sg._OWNER_MARKER).write_text(json.dumps({"schema_version": 1, "checkout": str(sg.ARTHA_DIR)}))
    moved = []
    owned = backup._directory_owned

    def probe(*args, **kwargs):
        moved.append(_rename_from_another_process(root))
        return owned(*args, **kwargs)

    monkeypatch.setattr(backup, "_directory_owned", probe)
    assert sg.snapshot(env)[0] == 0
    assert moved and not moved[0]


@pytest.mark.parametrize("marker", ["another", "damaged", "unmarked"])
def test_default_root_ownership_is_checked_before_permissions_change(env, tmp_path, monkeypatch, marker):
    home = tmp_path / "home"
    root = home / ".artha-local" / "state-backups"
    root.mkdir(parents=True)
    monkeypatch.delenv("ARTHA_STATE_BACKUP_DIR")
    monkeypatch.setattr(sg.Path, "home", classmethod(lambda _cls: home))
    if marker == "unmarked":
        (root / "old.zip").write_bytes(b"synthetic")
    else:
        (root / sg._OWNER_MARKER).write_text(
            json.dumps({"schema_version": 1, "checkout": str(tmp_path / marker)}) if marker == "another" else "{damaged")

    def permissions():
        if os.name != "nt":
            return root.stat().st_mode
        from catchup_core import quarantine_fs_windows as windows_fs
        with windows_fs.WindowsQuarantineDirectory.open(root, owner_private=False) as opened:
            return windows_fs._native().security_bytes(opened.handle)

    if os.name != "nt":
        root.chmod(0o755)
    before = permissions()
    code, message = sg.snapshot(env)
    assert code == 1 and "STATE BACKUP ROOT" in message
    drilled = sg.drill(env)
    assert drilled[0] == 1
    assert permissions() == before
    assert not list(root.glob("*/manifest.json"))


@pytest.mark.skipif(os.name == "nt", reason="POSIX cannot hold a name; the held folder is rechecked")
@pytest.mark.parametrize("when", ["after_marker_check", "before_publication", "after_publication"])
def test_swapped_root_gets_no_snapshot(env, monkeypatch, when):
    root = sg.backup_root()
    moved = root.with_name("moved")
    claim, revision, verify = sg._claim_backup_root, sg._inventory_revision, sg._verify_snapshot

    def swap(stage):
        if when == stage and not moved.exists():
            root.rename(moved)
            root.mkdir(mode=0o755)

    def claim_then_swap(*args, **kwargs):
        result = claim(*args, **kwargs)
        swap("after_marker_check")
        return result

    def revision_then_swap(*args, **kwargs):
        swap("before_publication")
        return revision(*args, **kwargs)

    def verify_then_swap(*args, **kwargs):
        result = verify(*args, **kwargs)
        swap("after_publication")
        return result

    monkeypatch.setattr(sg, "_claim_backup_root", claim_then_swap)
    monkeypatch.setattr(sg, "_inventory_revision", revision_then_swap)
    monkeypatch.setattr(sg, "_verify_snapshot", verify_then_swap)
    code, message = sg.snapshot(env)
    assert code == 1 and "CHANGED" in message
    assert not list(root.iterdir()) and root.stat().st_mode & 0o777 == 0o755
    assert not list(moved.glob("*/manifest.json")) and not list(moved.glob(".tmp-*"))


def _long_paths_off() -> bool:
    if os.name != "nt":
        return False
    import ctypes

    enabled = ctypes.windll.ntdll.RtlAreLongPathsEnabled
    enabled.restype = ctypes.c_ubyte
    return not enabled()


def _snapshot_process(tmp_path: Path, root: Path, member_length: int) -> subprocess.CompletedProcess:
    """Run the real ``snapshot`` command over one synthetic State File with a name of the given length."""
    state = tmp_path / "s"
    state.mkdir()
    (state / ("m" * (member_length - 3) + ".md")).write_text("---\ndomain: x\n---\nbody\n")
    script = (
        "import sys, pathlib, state_guard as sg; sg.STATE_DIR = pathlib.Path(sys.argv[1]); "
        "code = sg.main(['snapshot']); code or print(sg.drill(sg.STATE_DIR, decrypt=False)[1]); sys.exit(code)"
    )
    return subprocess.run(
        [sys.executable, "-X", "utf8", "-c", script, str(state)],
        env={**os.environ, "ARTHA_STATE_BACKUP_DIR": str(root), "PYTHONPATH": str(Path(sg.__file__).parent),
             "PYTHONDONTWRITEBYTECODE": "1"},
        capture_output=True, text=True, encoding="utf-8", check=False,
    )


@pytest.mark.skipif(not _long_paths_off(), reason="needs the Windows 260-character limit")
@pytest.mark.parametrize("excess", [0, 1, 60])
def test_long_backup_root_is_refused_before_anything_changes(tmp_path, excess):
    root = tmp_path / ("r" * 39)
    member_length = 259 - len(str(root)) - len(".tmp-20261224T000000000000Z") - 2 + excess

    result = _snapshot_process(tmp_path, root, member_length)

    assert "Traceback" not in result.stderr, result.stderr
    if not excess:
        assert result.returncode == 0 and "restore drill OK" in result.stdout, result.stdout
        return
    assert result.returncode == 3, result.stdout
    assert "TOO LONG" in result.stdout and f"at most {len(str(root)) - excess} characters" in result.stdout
    assert not root.exists()


@pytest.mark.skipif(not _long_paths_off(), reason="needs the Windows 260-character limit")
def test_long_root_leaves_no_room_even_for_a_short_name(tmp_path):
    root = tmp_path / ("r" * (200 - len(str(tmp_path))))

    result = _snapshot_process(tmp_path, root, 8)

    assert result.returncode == 3 and "TOO LONG" in result.stdout, result.stdout + result.stderr
    assert not root.exists()


@pytest.mark.skipif(not _long_paths_off(), reason="needs the Windows 260-character limit")
def test_long_root_is_measured_from_the_personal_registry(env, tmp_path, monkeypatch):
    import backup

    root = tmp_path / ("r" * (200 - len(str(tmp_path))))
    monkeypatch.setattr(backup, "load_backup_registry", lambda **_kw: [{"restore_path": "state/goals.md"}])
    refused = sg._long_path_refusal(env, root, scope=sg.PERSONAL_SCOPE, include_work=True)
    assert "TOO LONG" in refused

    def unavailable(**_kwargs):
        raise OSError("synthetic registry failure")

    monkeypatch.setattr(backup, "load_backup_registry", unavailable)
    # The snapshot itself reports an unavailable registry or an unknown scope.
    assert sg._long_path_refusal(env, root, scope=sg.PERSONAL_SCOPE, include_work=True) == ""
    assert sg._long_path_refusal(env, root, scope="unknown", include_work=True) == ""


@pytest.mark.skipif(os.name != "nt", reason="Windows named streams")
def test_personal_drill_excludes_target_dlp_but_rejects_unknown_stream(env, tmp_path, monkeypatch):
    import backup

    monkeypatch.setattr(backup, "load_backup_registry", lambda **_kw: [{
        "name": "goals", "source_type": "state_plain",
        "source_path": env / "goals.md", "restore_path": "state/goals.md",
    }])
    backup._write_named_stream(env / "goals.md", "sec.endpointdlp", b"source-tag")
    backup._write_named_stream(env / "goals.md", "UserProof", b"user")
    assert sg.snapshot(env, scope=sg.PERSONAL_SCOPE)[0] == 0
    assert sg.drill(env, decrypt=False, scope=sg.PERSONAL_SCOPE)[0] == 0
    original = backup._read_named_streams

    def with_target_stream(path):
        streams = original(path)
        if path.is_relative_to(sg.backup_root()):
            streams["sec.endpointdlp"] = b"target-tag"
        return streams

    monkeypatch.setattr(backup, "_read_named_streams", with_target_stream)
    assert sg.drill(env, decrypt=False, scope=sg.PERSONAL_SCOPE)[0] == 0

    def with_unknown(path):
        streams = with_target_stream(path)
        if path.is_relative_to(sg.backup_root()):
            streams["Unknown"] = b"unexpected"
        return streams

    monkeypatch.setattr(backup, "_read_named_streams", with_unknown)
    code, message = sg.drill(env, decrypt=False, scope=sg.PERSONAL_SCOPE)
    assert code == 1 and "restored stream set mismatch" in message


@pytest.mark.parametrize("invalid", ["streams", "descriptor", "size", "digest"])
def test_snapshot_stream_metadata_rejects_invalid_payloads(env, tmp_path, invalid):
    assert sg.snapshot(env)[0] == 0
    snapshot = sg.list_snapshots()[-1]
    manifest = sg._manifest(snapshot)
    descriptor = {
        "path": "goals.md", "size": (env / "goals.md").stat().st_size,
        "sha256": sg._sha256(env / "goals.md"),
    }
    if invalid == "streams":
        manifest["files"]["goals.md"]["streams"] = []
    elif invalid == "descriptor":
        manifest["files"]["goals.md"]["streams"] = {"proof": None}
    elif invalid == "size":
        descriptor["size"] += 1
        manifest["files"]["goals.md"]["streams"] = {"proof": descriptor}
    else:
        descriptor["sha256"] = "invalid"
        manifest["files"]["goals.md"]["streams"] = {"proof": descriptor}
    (snapshot / "manifest.json").write_text(json.dumps(manifest))
    assert sg.verify(decrypt=False)[0] == 1
    assert sg.restore(tmp_path / "restored")[0] == 1


def test_changes_compares_pinned_manifests_without_exposing_work_or_contents(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(sg, "backup_root", lambda: tmp_path)
    for stamp, files in (
        ("20300101T000000Z", {"changed.md": "a", "missing.md": "b", "work/old.md": "c"}),
        ("20300108T000000Z", {"changed.md": "d", "new.md": "e", "WORK/new.md": "f"}),
    ):
        snapshot = tmp_path / stamp
        snapshot.mkdir()
        (snapshot / "manifest.json").write_text(json.dumps({
            "files": {path: {"sha256": letter * 64} for path, letter in files.items()},
        }), encoding="utf-8")
    assert sg.main(["changes", "7d"]) == 0
    result = capsys.readouterr().out
    assert "Changed: changed.md" in result and "New: new.md" in result and "Missing: missing.md" in result
    assert "work/" not in result.casefold() and "aaaa" not in result
    assert sg.main(["changes", "30d"]) == 1
    assert "before" in capsys.readouterr().out


def test_changes_uses_a_baseline_from_the_newest_snapshot_scope(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(sg, "backup_root", lambda: tmp_path)
    for stamp, scope, files in (
        ("20300101T000000Z", sg.PERSONAL_SCOPE, {"goals.md": "a"}),
        ("20300107T000000Z", sg.COMBINED_SCOPE, {"goals.md": "b", "extra.md": "c", "work/note.md": "d"}),
        ("20300108T000000Z", sg.PERSONAL_SCOPE, {"goals.md": "a"}),
    ):
        parent = tmp_path / scope if scope == sg.PERSONAL_SCOPE else tmp_path
        snapshot = parent / stamp
        snapshot.mkdir(parents=True)
        (snapshot / "manifest.json").write_text(json.dumps({
            "scope": scope,
            "files": {path: {"sha256": letter * 64} for path, letter in files.items()},
        }), encoding="utf-8")
    assert sg.main(["changes"]) == 0
    assert capsys.readouterr().out.strip() == "No Personal State File changes between the snapshots."


def test_restore_with_no_snapshot_fails(env, tmp_path):
    assert sg.restore(tmp_path / "d")[0] == 1


def test_restore_refuses_snapshot_manifest_path_traversal(env, tmp_path):
    sg.snapshot(env)
    manifest_path = sg.list_snapshots()[-1] / "manifest.json"
    manifest = json.loads(manifest_path.read_text())
    name, metadata = next(iter(manifest["files"].items()))
    del manifest["files"][name]
    manifest["files"]["../outside.md"] = metadata
    manifest_path.write_text(json.dumps(manifest))

    assert sg.verify(decrypt=False)[0] == 1
    assert sg.restore(tmp_path / "out")[0] == 1
    assert not (tmp_path / "outside.md").exists()


def test_drill_passes_and_reports_exact_current_members(env):
    sg.snapshot(env)
    assert sg.drill(env, decrypt=False)[0] == 0
    code, msg = sg.drill(env, decrypt=False)
    assert code == 0 and "0 changed and 0 absent" in msg


def test_drill_fails_when_a_required_live_member_changes(env):
    sg.snapshot(env)
    (env / "goals.md").write_text("changed after the snapshot")
    code, msg = sg.drill(env, decrypt=False)
    assert code == 1 and "RESTORE DRILL FAILED" in msg and "goals.md" in msg


def test_drill_fails_when_a_required_live_member_disappears(env):
    sg.snapshot(env)
    (env / "memory.md").unlink()
    code, msg = sg.drill(env, decrypt=False)
    assert code == 1 and "RESTORE DRILL FAILED" in msg and "memory.md" in msg


def test_drill_scratch_stays_under_the_private_backup_root(env, monkeypatch):
    sg.snapshot(env)
    destinations = []
    restore = sg.restore

    def inspect_restore(dest, **kwargs):
        destinations.append(Path(dest))
        assert Path(dest).resolve().is_relative_to(sg.backup_root().resolve())
        return restore(dest, **kwargs)

    monkeypatch.setattr(sg, "restore", inspect_restore)
    assert sg.drill(env, decrypt=False)[0] == 0
    assert destinations and all(not path.exists() for path in destinations)


def test_drill_fails_loudly_when_the_snapshot_is_corrupt(env):
    sg.snapshot(env)
    (sg.list_snapshots()[-1] / "goals.md").write_text("corrupted")
    code, msg = sg.drill(env, decrypt=False)
    assert code == 1 and "RESTORE DRILL FAILED" in msg and "goals.md" in msg


def test_drill_with_no_snapshot_fails_loudly(env):
    code, msg = sg.drill(env, decrypt=False)
    assert code == 1 and "RESTORE DRILL FAILED" in msg


def test_mirror_keeps_archives_below_the_retention_limit(tmp_path, monkeypatch):
    fake = tmp_path / "repo"
    (fake / "backups" / "daily").mkdir(parents=True)
    (fake / "backups" / "daily" / "2026-03-06.zip").write_text("1")
    _mirror_catalog(fake / "backups")
    monkeypatch.setattr(sg, "ARTHA_DIR", fake)
    mirror = tmp_path / "mirror"
    assert sg.mirror_gfs(mirror) == (0, f"gfs mirror: 1 new, 0 revised files copied to {mirror}")
    (fake / "backups" / "daily" / "2026-03-06.zip").unlink()
    (fake / "backups" / "daily" / "2026-03-07.zip").write_text("2")
    _mirror_catalog(fake / "backups")
    assert sg.mirror_gfs(mirror)[1].startswith("gfs mirror: 1 new")
    assert (mirror / "daily" / "2026-03-06.zip").exists() and (mirror / "daily" / "2026-03-07.zip").exists()


@pytest.mark.skipif(os.name == "nt", reason="POSIX ownership and mode repair")
def test_mirror_repairs_owned_0755_destination_and_ignores_legacy_progress(tmp_path, monkeypatch):
    import checkpoint

    repo = tmp_path / "repo"
    tier = repo / "backups" / "daily"
    tier.mkdir(parents=True)
    (tier / "2026-03-06.zip").write_bytes(b"synthetic archive")
    _mirror_catalog(repo / "backups")
    monkeypatch.setattr(sg, "ARTHA_DIR", repo)
    progress = tmp_path / "pipeline-checkpoint.json"
    progress.write_text('{"schema_version": 1, "run_id": "old"}', encoding="utf-8")
    original = progress.read_bytes()
    monkeypatch.setattr(checkpoint, "_pipeline_path", lambda _path: progress)
    mirror = tmp_path / "mirror"
    mirror.mkdir(mode=0o755)
    mirror.chmod(0o755)
    assert sg.mirror_gfs(mirror)[0] == 0
    assert mirror.stat().st_mode & 0o777 == 0o700
    assert (mirror / "daily" / "2026-03-06.zip").read_bytes() == b"synthetic archive"
    assert progress.read_bytes() == original


@pytest.mark.parametrize("pending", [False, True])
def test_hand_run_mirror_with_unreadable_progress_refuses_only_beside_an_open_run(
    env, tmp_path, monkeypatch, pending,
):
    import checkpoint
    import handoff

    repo = tmp_path / "repo"
    (repo / "backups" / "daily").mkdir(parents=True)
    (repo / "backups" / "daily" / "2026-03-06.zip").write_bytes(b"synthetic archive")
    _mirror_catalog(repo / "backups")
    monkeypatch.setattr(sg, "ARTHA_DIR", repo)
    progress = tmp_path / "pipeline-checkpoint.json"
    progress.write_text("damaged", encoding="utf-8")
    monkeypatch.setattr(checkpoint, "_pipeline_path", lambda _path: progress)
    monkeypatch.setattr(handoff, "active_pending",
                        lambda: {"run_id": "open", "host": "HOST"} if pending else None)
    code, message = sg.mirror_gfs()
    copied = list((sg.backup_root().parent / "gfs-mirror").rglob("*.zip"))
    assert (code, bool(copied)) == ((3, False) if pending else (0, True)), message
    assert progress.read_text(encoding="utf-8") == "damaged"


def test_drill_shortens_scratch_for_long_member_paths(env, monkeypatch):
    sg.snapshot(env)
    destinations = []
    restore = sg.restore

    def inspect_restore(dest, **kwargs):
        destinations.append(Path(dest))
        assert dest.parent.parent.name == ".drill"
        assert len(dest.parent.name) == 16 and dest.name == "r"
        return restore(dest, **kwargs)

    monkeypatch.setattr(sg, "restore", inspect_restore)
    assert sg.drill(env, decrypt=False)[0] == 0
    assert destinations and not destinations[0].exists()
    relative = "state/" + "x" * 161 + ".md"
    assert len(relative) == 170
    real_root = r"C:\Users\example\.artha-local\state-backups"
    assert len(real_root) + len(r"\.drill\0123456789abcdef\r") + len(relative) < 260


@pytest.mark.skipif(os.name == "nt", reason="POSIX long-path filesystem contract")
def test_drill_restores_170_character_member_under_owned_root(tmp_path, monkeypatch):
    state = tmp_path / "state"
    state.mkdir()
    relative = "nested/" + "x" * 160 + ".md"
    assert len(relative) == 170
    path = state / relative
    path.parent.mkdir()
    path.write_bytes(b"synthetic long member")
    monkeypatch.setenv("ARTHA_STATE_BACKUP_DIR", str(tmp_path / "backups"))
    assert sg.snapshot(state)[0] == 0
    assert sg.drill(state, decrypt=False)[0] == 0


@pytest.mark.parametrize("catalog_present", [False, True])
def test_mirror_identical_legacy_archive_needs_no_catalog(tmp_path, monkeypatch, catalog_present):
    repo = tmp_path / "repo"
    tier = repo / "backups" / "monthly"
    tier.mkdir(parents=True)
    archive = tier / "2026-02-28.zip"
    archive.write_bytes(b"legacy archive")
    if catalog_present:
        (repo / "backups" / "manifest.json").write_text(json.dumps({"snapshots": {}}))
    monkeypatch.setattr(sg, "ARTHA_DIR", repo)
    mirror = tmp_path / "mirror"
    target = mirror / "monthly" / archive.name
    sg._ensure_private_directory(target.parent)
    target.write_bytes(archive.read_bytes())
    original_mtime = target.stat().st_mtime_ns
    monkeypatch.setattr(sg.shutil, "copy2", lambda *_args: pytest.fail("identical copy must not run"))
    assert sg.mirror_gfs(mirror) == (0, f"gfs mirror: 0 new, 0 revised files copied to {mirror}")
    assert target.read_bytes() == archive.read_bytes()
    assert target.stat().st_mtime_ns == original_mtime


def test_mirror_different_legacy_archive_still_requires_catalog(tmp_path, monkeypatch):
    repo = tmp_path / "repo"
    tier = repo / "backups" / "monthly"
    tier.mkdir(parents=True)
    archive = tier / "2026-02-28.zip"
    archive.write_bytes(b"source revision")
    (repo / "backups" / "manifest.json").write_text(json.dumps({"snapshots": {}}))
    monkeypatch.setattr(sg, "ARTHA_DIR", repo)
    mirror = tmp_path / "mirror"
    target = mirror / "monthly" / archive.name
    sg._ensure_private_directory(target.parent)
    target.write_bytes(b"old mirror")
    code, message = sg.mirror_gfs(mirror)
    assert code == 1 and "revised source unverified" in message
    assert target.read_bytes() == b"old mirror"


def test_mirror_new_uncataloged_archive_keeps_standalone_refusal(tmp_path, monkeypatch):
    repo = tmp_path / "repo"
    tier = repo / "backups" / "monthly"
    tier.mkdir(parents=True)
    archive = tier / "2026-02-28.zip"
    archive.write_bytes(b"legacy archive")
    monkeypatch.setattr(sg, "ARTHA_DIR", repo)
    mirror = tmp_path / "mirror"
    code, message = sg.mirror_gfs(mirror)
    assert code == 1 and "mirror catalog unavailable" in message
    assert not (mirror / "monthly" / archive.name).exists()
    assert sg._mirror_locked(repo / "backups", mirror, allow_unlisted=True)[0] == 0
    assert (mirror / "monthly" / archive.name).read_bytes() == archive.read_bytes()


def test_mirror_replaces_a_same_named_file_when_content_changes(tmp_path, monkeypatch):
    fake = tmp_path / "repo"
    (fake / "backups" / "daily").mkdir(parents=True)
    z = fake / "backups" / "daily" / "2026-03-06.zip"
    z.write_text("version one")
    _mirror_catalog(fake / "backups")
    monkeypatch.setattr(sg, "ARTHA_DIR", fake)
    mirror = tmp_path / "mirror"
    assert sg.mirror_gfs(mirror)[0] == 0
    assert sg.mirror_gfs(mirror)[1].startswith("gfs mirror: 0 new, 0 revised")
    z.write_text("version two, rewritten later the same day")
    code, msg = sg.mirror_gfs(mirror)
    assert code == 1 and "revised source unverified" in msg
    assert (mirror / "daily" / z.name).read_text() == "version one"
    _mirror_revision_source(z, "version two")
    (fake / "backups" / "manifest.json").write_text(json.dumps({"snapshots": {
        "daily/2026-03-06.zip": {"sha256": "0" * 64},
    }}))
    assert sg.mirror_gfs(mirror)[0] == 1
    assert (mirror / "daily" / z.name).read_text() == "version one"
    z.write_text("invalid ZIP")
    (fake / "backups" / "manifest.json").write_text(json.dumps({"snapshots": {
        "daily/2026-03-06.zip": {"sha256": sg._sha256(z)},
    }}))
    assert sg.mirror_gfs(mirror)[0] == 1
    _mirror_revision_source(z, "version two")
    code, msg = sg.mirror_gfs(mirror)
    assert code == 0 and "0 new, 1 revised" in msg
    copies = sorted(p.name for p in (mirror / "daily").iterdir())
    assert copies == [z.name]
    assert (mirror / "daily" / z.name).read_bytes() == z.read_bytes()
    assert sg.mirror_gfs(mirror)[1].startswith("gfs mirror: 0 new, 0 revised")


def test_mirror_revised_copy_failure_keeps_old_bytes(tmp_path, monkeypatch):
    repo = tmp_path / "repo"
    tier = repo / "backups" / "daily"
    tier.mkdir(parents=True)
    archive = tier / "2026-03-06.zip"
    archive.write_bytes(b"old")
    _mirror_catalog(repo / "backups")
    monkeypatch.setattr(sg, "ARTHA_DIR", repo)
    mirror = tmp_path / "mirror"
    assert sg.mirror_gfs(mirror)[0] == 0
    _mirror_revision_source(archive, b"revised")
    monkeypatch.setattr(sg.shutil, "copy2", lambda _source, staged: staged.write_bytes(b"incomplete"))
    assert sg.mirror_gfs(mirror)[0] == 1
    assert (mirror / "daily" / archive.name).read_bytes() == b"old"
    assert list((mirror / "daily").glob("*.tmp")) == []


def test_mirror_revised_replace_failure_keeps_old_bytes(tmp_path, monkeypatch):
    repo = tmp_path / "repo"
    tier = repo / "backups" / "daily"
    tier.mkdir(parents=True)
    archive = tier / "2026-03-06.zip"
    archive.write_bytes(b"old")
    _mirror_catalog(repo / "backups")
    monkeypatch.setattr(sg, "ARTHA_DIR", repo)
    mirror = tmp_path / "mirror"
    assert sg.mirror_gfs(mirror)[0] == 0
    _mirror_revision_source(archive, b"revised")
    def crash(staged, target):
        assert sg._sha256(staged) == sg._sha256(archive)
        assert target.read_bytes() == b"old"
        raise OSError("synthetic replace failure")
    monkeypatch.setattr(sg.os, "replace", crash)
    code, message = sg.mirror_gfs(mirror)
    assert code == 1 and "synthetic replace failure" in message
    assert (mirror / "daily" / archive.name).read_bytes() == b"old"
    assert list((mirror / "daily").glob("*.tmp")) == []


def test_mirror_reads_one_catalog_generation_for_revised_source(tmp_path, monkeypatch):
    repo = tmp_path / "repo"
    src = repo / "backups"
    tier = src / "daily"
    tier.mkdir(parents=True)
    archive = tier / "2026-03-06.zip"
    archive.write_bytes(b"old")
    _mirror_catalog(src)
    monkeypatch.setattr(sg, "ARTHA_DIR", repo)
    mirror = tmp_path / "mirror"
    assert sg.mirror_gfs(mirror)[0] == 0
    _mirror_revision_source(archive, b"new")
    catalog = src / "manifest.json"
    first = catalog.read_text()
    calls = []
    original = Path.read_text
    def read(path, *args, **kwargs):
        if path == catalog:
            calls.append(path)
            if len(calls) > 1:
                return json.dumps({"snapshots": {"daily/2026-03-06.zip": {"sha256": "0" * 64}}})
        return original(path, *args, **kwargs)
    monkeypatch.setattr(Path, "read_text", read)
    assert sg.mirror_gfs(mirror)[0] == 0
    assert len(calls) == 1
    assert (mirror / "manifest.json").read_text() == first


def test_mirror_acquires_source_before_destination_without_deadlock(tmp_path, monkeypatch):
    import backup
    import checkpoint
    from catchup_core import session_lock

    src = tmp_path / "repo" / "backups"
    src.mkdir(parents=True)
    mirror = tmp_path / "mirror"
    monkeypatch.setattr(sg, "ARTHA_DIR", src.parent)
    order = []
    original = backup._publication_lock
    def source(*args, **kwargs):
        order.append("source")
        return original(*args, **kwargs)
    fence = session_lock.publication_fence
    assert checkpoint.publication_fence is fence
    def destination(*args, **kwargs):
        assert order and order[-1] == "source"
        order.append("destination")
        return fence(*args, **kwargs)
    monkeypatch.setattr(backup, "_publication_lock", source)
    monkeypatch.setattr(session_lock, "publication_fence", destination)
    with ThreadPoolExecutor(max_workers=1) as pool:
        assert pool.submit(sg.mirror_gfs, mirror).result(timeout=3)[0] == 0
    assert order == ["source", "destination"]


def test_mirror_at_capacity_rotates_after_copy(tmp_path, monkeypatch):
    repo = tmp_path / "repo"
    source = repo / "backups" / "daily"
    source.mkdir(parents=True)
    (source / "2026-03-06.zip").write_bytes(b"first version")
    (source.parent / "weekly").mkdir()
    (source.parent / "weekly" / "2026-03-01.zip").write_bytes(b"weekly version")
    _mirror_catalog(source.parent)
    monkeypatch.setattr(sg, "ARTHA_DIR", repo)
    monkeypatch.setitem(sg.GFS_RETENTION, "daily", 1)
    monkeypatch.setattr(sg, "_mirror_recoverable", lambda *_a, **_kw: True)
    mirror = tmp_path / "mirror"
    assert sg.mirror_gfs(mirror)[0] == 0
    (source / "2026-03-07.zip").write_bytes(b"second version")
    _mirror_catalog(source.parent)

    assert sg.mirror_gfs(mirror)[0] == 0
    archived = {path.name: path.read_bytes() for path in mirror.rglob("*.zip")}
    assert archived == {"2026-03-07.zip": b"second version", "2026-03-01.zip": b"weekly version"}


def test_mirror_failed_copy_keeps_oldest_archive(tmp_path, monkeypatch):
    repo = tmp_path / "repo"
    source = repo / "backups" / "daily"
    source.mkdir(parents=True)
    (source / "2026-03-06.zip").write_bytes(b"first version")
    _mirror_catalog(source.parent)
    monkeypatch.setattr(sg, "ARTHA_DIR", repo)
    monkeypatch.setitem(sg.GFS_RETENTION, "daily", 1)
    mirror = tmp_path / "mirror"
    assert sg.mirror_gfs(mirror)[0] == 0
    (source / "2026-03-07.zip").write_bytes(b"second version")
    _mirror_catalog(source.parent)
    monkeypatch.setattr(sg.shutil, "copy2", lambda _source, staged: staged.write_bytes(b"incomplete"))

    assert sg.mirror_gfs(mirror)[0] == 1
    assert {archive.name for archive in mirror.rglob("*.zip")} == {"2026-03-06.zip"}


def test_nested_files_are_snapshotted_restored_and_drilled_but_big_and_binary_files_are_not(env, tmp_path):
    (env / "traces").mkdir()
    (env / "traces" / "t.md").write_text("ephemeral")
    (env / "huge.md").write_bytes(b"x" * (sg.MAX_FILE_BYTES + 1))
    sg.snapshot(env)
    man = json.loads((sg.list_snapshots()[-1] / "manifest.json").read_text())
    assert not {"traces/t.md", "huge.md"} & set(man["files"])
    assert sg.restore(tmp_path / "out")[0] == 0 and (tmp_path / "out" / "goals.md").is_file()
    code, msg = sg.drill(env, decrypt=False)
    assert code == 0 and "0 changed and 0 absent" in msg


def test_state_inventory_never_descends_into_work(env, monkeypatch):
    work = env / "work"
    work.mkdir()
    (work / "notes.md").write_text("synthetic Work")
    real_scandir = os.scandir
    denied_calls = []

    def denied(path):
        if Path(path).resolve() == work.resolve():
            denied_calls.append(Path(path))
            raise PermissionError("synthetic denied Work root")
        return real_scandir(path)

    monkeypatch.setattr(os, "scandir", denied)
    assert sg._state_files(env, include_work=False) and denied_calls == []
    assert sg.snapshot(env, work_allowed=False)[0] == 1
    assert sg.drill(env, work_allowed=False)[0] == 1
    assert denied_calls == []


def test_default_combined_inventory_preserves_work_members(env):
    work = env / "work"
    work.mkdir()
    (work / "notes.md").write_text("synthetic Work")

    assert sg.snapshot(env)[0] == 0
    manifest = json.loads((sg.list_snapshots()[-1] / "manifest.json").read_text())
    assert "work/notes.md" in manifest["files"]
    assert manifest["scope"] == "combined-state-files"


def test_full_snapshot_store_refreshes_and_retires_oldest(env, monkeypatch):
    monkeypatch.setattr(sg, "KEEP_SNAPSHOTS", 2)
    assert sg.snapshot(env)[0] == 0
    (env / "goals.md").write_text("synthetic changed")
    assert sg.snapshot(env)[0] == 0
    originals = sg.list_snapshots()
    (env / "goals.md").write_text("synthetic changed again")
    assert sg.check(env, max_age_hours=-1, snapshot_if_stale=True)[0] == 0
    current = sg.list_snapshots()
    assert len(current) == 2 and current[0] == originals[1]
    assert not originals[0].exists()


class TestPersonalScopeR2:
    def test_personal_scope_uses_pinned_registry_without_descending_work(self, env, monkeypatch):
        work = env / "work"
        work.mkdir()
        (work / "held.md").write_text("synthetic Work")
        registry = [{
            "name": "goals", "source_type": "state_plain",
            "source_path": env / "goals.md", "restore_path": "state/goals.md",
        }]
        import backup
        monkeypatch.setattr(backup, "load_backup_registry", lambda *args, **kwargs: registry)
        real_scandir = os.scandir
        denied = []
        def guarded(path):
            if isinstance(path, (str, os.PathLike)) and Path(path).resolve() == work.resolve():
                denied.append(path)
                raise PermissionError("forbidden Work open")
            return real_scandir(path)
        monkeypatch.setattr(os, "scandir", guarded)
        assert sg.snapshot(env, scope="personal-state-files", work_allowed=False)[0] == 0
        manifest = json.loads((sg.list_snapshots(scope="personal-state-files")[-1] / "manifest.json").read_text())
        assert manifest["scope"] == "personal-state-files"
        assert manifest["inventory_version"] == 2
        assert set(manifest["files"]) == {"state/goals.md"}
        assert sg.check(env, scope="personal-state-files", work_allowed=False)[0] == 0
        assert sg.drill(env, scope="personal-state-files", work_allowed=False, decrypt=False)[0] == 0
        assert denied == []

    def test_combined_baseline_remains_separate_and_live_default(self, env, monkeypatch):
        work = env / "work"
        work.mkdir()
        (work / "held.md").write_text("synthetic Work")
        assert sg.snapshot(env)[0] == 0
        combined = sg.list_snapshots()[-1]
        import backup
        monkeypatch.setattr(backup, "load_backup_registry", lambda *args, **kwargs: [{
            "name": "goals", "source_type": "state_plain",
            "source_path": env / "goals.md", "restore_path": "state/goals.md",
        }])
        assert sg.snapshot(env, scope="personal-state-files", work_allowed=False)[0] == 0
        assert sg.list_snapshots() == [combined]
        assert json.loads((combined / "manifest.json").read_text())["scope"] == "combined-state-files"

    def test_personal_snapshot_refuses_missing_planned_member(self, env, monkeypatch):
        import backup
        monkeypatch.setattr(backup, "load_backup_registry", lambda *args, **kwargs: [{
            "name": "required", "source_type": "state_plain",
            "source_path": env / "missing.md", "restore_path": "state/missing.md",
        }])
        code, message = sg.snapshot(env, scope="personal-state-files", work_allowed=False)
        assert code != 0 and "missing planned member" in message

    def test_drill_cleans_scratch_when_restore_raises(self, env, monkeypatch):
        sg.snapshot(env)
        monkeypatch.setattr(sg, "restore", lambda *_a, **_kw: (_ for _ in ()).throw(OSError("synthetic")))
        assert sg.drill(env, decrypt=False)[0] == 1
        scratch_root = sg.backup_root() / ".drill"
        assert scratch_root.exists() and not any(scratch_root.iterdir())



class TestCheckoutOwnership:
    def _home_without_override(self, tmp_path, monkeypatch):
        home = tmp_path / "owner-home"
        home.mkdir()
        monkeypatch.delenv("ARTHA_STATE_BACKUP_DIR", raising=False)
        monkeypatch.setenv("HOME", str(home))
        monkeypatch.setenv("USERPROFILE", str(home))
        return home / ".artha-local" / "state-backups"

    def test_snapshot_records_checkout_owner_before_rotation(self, tmp_path, monkeypatch):
        root = self._home_without_override(tmp_path, monkeypatch)
        state = tmp_path / "state"
        state.mkdir()
        (state / "goals.md").write_text("synthetic")
        checkout = tmp_path / "checkout-a"
        checkout.mkdir()
        monkeypatch.setattr(sg, "ARTHA_DIR", checkout)

        assert sg.snapshot(state)[0] == 0
        marker = json.loads((root / ".checkout-owner.json").read_text())
        assert Path(marker["checkout"]).resolve() == checkout.resolve()

    def test_other_checkout_refuses_and_rotates_nothing(self, tmp_path, monkeypatch):
        root = self._home_without_override(tmp_path, monkeypatch)
        state = tmp_path / "state"
        state.mkdir()
        for name in ("goals.md", "memory.md"):
            (state / name).write_text("synthetic")
        first = tmp_path / "checkout-a"
        second = tmp_path / "checkout-b"
        first.mkdir()
        second.mkdir()
        monkeypatch.setattr(sg, "ARTHA_DIR", first)
        assert sg.snapshot(state)[0] == 0
        before = sorted(path.name for path in sg.list_snapshots(root))
        monkeypatch.setattr(sg, "ARTHA_DIR", second)
        code, message = sg.snapshot(state, force=True)
        assert code != 0 and "ANOTHER CHECKOUT" in message
        assert sorted(path.name for path in sg.list_snapshots(root)) == before

    def test_check_allows_legacy_backups_without_owner_marker(self, tmp_path, monkeypatch):
        root = self._home_without_override(tmp_path, monkeypatch)
        state = tmp_path / "state"
        state.mkdir()
        (state / "goals.md").write_text("synthetic")
        checkout = tmp_path / "checkout-a"
        checkout.mkdir()
        monkeypatch.setattr(sg, "ARTHA_DIR", checkout)
        assert sg.snapshot(state)[0] == 0
        (root / ".checkout-owner.json").unlink()
        assert sg.check(state)[0] == 0
        assert not (root / ".checkout-owner.json").exists()



class TestB4CoverageEdges:
    def test_scope_plan_rejects_unknown_unavailable_invalid_and_empty(self, env, monkeypatch):
        assert "unknown" in sg._scope_files(env, scope="bad", work_allowed=True)[2]
        import backup
        monkeypatch.setattr(backup, "load_backup_registry", lambda **_kw: (_ for _ in ()).throw(OSError("denied")))
        assert "unavailable" in sg._scope_files(env, scope=sg.PERSONAL_SCOPE, work_allowed=True)[2]
        monkeypatch.setattr(backup, "load_backup_registry", lambda **_kw: [{}])
        assert "invalid" in sg._scope_files(env, scope=sg.PERSONAL_SCOPE, work_allowed=True)[2]
        monkeypatch.setattr(backup, "load_backup_registry", lambda **_kw: [])
        assert "nothing" in sg._scope_files(env, scope=sg.PERSONAL_SCOPE, work_allowed=True)[2]

    def test_personal_plan_revisions_and_windows_streams_are_pinned(self, env, monkeypatch):
        import backup
        source = env / "outside.md"
        source.write_text("outside plan")
        registry = [{"name": "outside", "source_type": "state_plain", "source_path": source,
                     "restore_path": "state/outside.md"}]
        monkeypatch.setattr(backup, "load_backup_registry", lambda **_kw: registry)
        monkeypatch.setattr(backup, "_read_named_streams", lambda _p: {"Zone.Identifier": b"tag"})
        files, plan, error = sg._scope_files(env, scope=sg.PERSONAL_SCOPE, work_allowed=True)
        assert error == "" and files and plan[0]["revision"]
        if os.name == "nt":
            assert plan[0]["required_streams"] == [{
                "name": "Zone.Identifier", "sha256": sg.hashlib.sha256(b"tag").hexdigest(),
            }]

    def test_owner_marker_corruption_and_exclusive_race_refuse(self, tmp_path, monkeypatch):
        root = tmp_path / "root"
        sg._ensure_private_directory(root)
        monkeypatch.delenv("ARTHA_STATE_BACKUP_DIR", raising=False)
        marker = root / sg._OWNER_MARKER
        marker.write_text("not-json")
        assert sg._claim_backup_root(root)[0] is False
        marker.unlink()
        monkeypatch.setattr(sg.os, "open", lambda *_a, **_kw: (_ for _ in ()).throw(FileExistsError()))
        assert sg._claim_backup_root(root)[0] is False

    def test_owner_marker_write_failure_is_reported_and_removed(self, tmp_path, monkeypatch):
        root = tmp_path / "root"
        sg._ensure_private_directory(root)
        monkeypatch.delenv("ARTHA_STATE_BACKUP_DIR", raising=False)
        class Broken:
            def __enter__(self): return self
            def __exit__(self, *_a): pass
            def write(self, _data): raise OSError("synthetic")
            def flush(self): pass
            def fileno(self): return 1
        monkeypatch.setattr(sg.os, "open", lambda *_a, **_kw: 99)
        monkeypatch.setattr(sg.os, "fdopen", lambda *_a, **_kw: Broken())
        assert sg._claim_backup_root(root)[0] is False
        assert not (root / sg._OWNER_MARKER).exists()

    def test_snapshot_refuses_failed_recoverability_and_rotation_error_is_reported(
        self, env, monkeypatch, capsys,
    ):
        monkeypatch.setattr(sg, "_verify_snapshot", lambda *_a, **_kw: (1, "bad"))
        assert sg.snapshot(env)[0] == 1
        monkeypatch.setattr(sg, "_verify_snapshot", lambda *_a, **_kw: (0, "ok"))
        monkeypatch.setattr(sg, "KEEP_SNAPSHOTS", 1)
        assert sg.snapshot(env)[0] == 0
        (env / "goals.md").write_text("synthetic changed")
        assert sg.snapshot(env)[0] == 0
        monkeypatch.setattr(sg.shutil, "rmtree", lambda *_a, **_kw: (_ for _ in ()).throw(OSError("busy")))
        (env / "goals.md").write_text("synthetic changed again")
        assert sg.snapshot(env)[0] == 0
        assert "rotation incomplete" in capsys.readouterr().err

    def test_verify_reports_stream_plan_and_missing_member_defects(self, env, monkeypatch):
        sg.snapshot(env)
        snap = sg.list_snapshots()[-1]
        manifest = json.loads((snap / "manifest.json").read_text())
        name = next(iter(manifest["files"]))
        manifest["files"][name]["streams"] = {"Zone.Identifier": {
            "path": "missing.bin", "sha256": "0" * 64, "size": 1,
        }}
        (snap / "manifest.json").write_text(json.dumps(manifest))
        assert sg.verify(decrypt=False)[0] == 1
        manifest["plan"] = [{"wrong": True}]
        (snap / "manifest.json").write_text(json.dumps(manifest))
        assert sg._verify_snapshot(snap, decrypt=False, required_plan=[])[0] == 1

    def test_restore_reports_stream_hash_failure(self, env, tmp_path):
        sg.snapshot(env)
        snap = sg.list_snapshots()[-1]
        manifest = json.loads((snap / "manifest.json").read_text())
        name = next(iter(manifest["files"]))
        (snap / "stream.bin").write_bytes(b"x")
        manifest["files"][name]["streams"] = {"tag": {
            "path": "stream.bin", "sha256": "0" * 64, "size": 1,
        }}
        (snap / "manifest.json").write_text(json.dumps(manifest))
        assert sg.restore(tmp_path / "restore")[0] == 1

    def test_drill_covers_decrypt_plan_error_restore_error_and_cleanup_error(
        self, env, monkeypatch,
    ):
        sg.snapshot(env)
        monkeypatch.setattr(sg, "restore", lambda *_a, **_kw: (1, "bad"))
        assert sg.drill(env, decrypt=False)[0] == 1
        monkeypatch.setattr(sg, "restore", lambda *_a, **_kw: (0, "ok"))
        monkeypatch.setattr(sg, "_scope_files", lambda *_a, **_kw: ({}, [], "unavailable"))
        assert sg.drill(env, decrypt=False)[0] == 1
        monkeypatch.setattr(sg, "_scope_files", sg._state_files if False else lambda *_a, **_kw: ({}, [], ""))
        monkeypatch.setattr(sg.shutil, "rmtree", lambda *_a, **_kw: (_ for _ in ()).throw(OSError("cleanup")))
        assert "cleanup failed" in sg.drill(env, decrypt=False)[1]

    def test_decrypt_and_check_failure_messages(self, env, monkeypatch):
        path = env / "private.md.age"
        path.write_bytes(b"ciphertext")
        monkeypatch.setattr(sg.sys, "path", [])
        monkeypatch.setattr(sg, "ARTHA_DIR", env.parent)
        monkeypatch.setattr(sg, "_decrypt_ok", REAL_DECRYPT_OK)
        real_import = __import__
        def fake_import(name, *args, **kwargs):
            if name == "foundation":
                raise RuntimeError("no key")
            return real_import(name, *args, **kwargs)
        monkeypatch.setattr("builtins.__import__", fake_import)
        assert "key unavailable" in sg._decrypt_ok(path)[1]
        monkeypatch.setattr(sg, "snapshot", lambda *_a, **_kw: (1, "failed"))
        assert sg.check(env, max_age_hours=-1, snapshot_if_stale=True)[0] == 1

    def test_main_routes_and_usage(self, env, monkeypatch, capsys):
        routes = ["snapshot", "verify", "check", "drill", "mirror-gfs", "status"]
        monkeypatch.setattr(sg, "snapshot", lambda **_kw: (0, "ok"))
        monkeypatch.setattr(sg, "verify", lambda **_kw: (0, "ok"))
        monkeypatch.setattr(sg, "check", lambda **_kw: (0, "ok"))
        monkeypatch.setattr(sg, "drill", lambda **_kw: (0, "ok"))
        monkeypatch.setattr(sg, "mirror_gfs", lambda: (0, "ok"))
        monkeypatch.setattr(sg, "restore", lambda *_a, **_kw: (0, "ok"))
        for command in routes:
            assert sg.main([command]) == 0
        assert sg.main(["restore"]) == 2
        assert sg.main(["restore", str(env / "dest")]) == 0
        assert sg.main(["unknown"]) == 2



class TestB4CoverageTail:
    def test_scope_refuses_work_without_traversal_and_skips_planned_work(self, env, monkeypatch):
        assert sg._scope_files(env, scope=sg.COMBINED_SCOPE, work_allowed=False)[2]
        import backup
        monkeypatch.setattr(backup, "load_backup_registry", lambda **_kw: [
            {"restore_path": "state/work/held.md", "source_path": env / "work" / "held.md"},
            {"restore_path": "state/goals.md", "source_path": env / "goals.md",
             "source_type": "state_plain"},
        ])
        files, plan, error = sg._scope_files(env, scope=sg.PERSONAL_SCOPE, work_allowed=False)
        assert "WORK PROTECTION" in error and files == {} and plan == []
        monkeypatch.setattr(backup, "load_backup_registry", lambda **_kw: [{
            "restore_path": "state/x.md", "source_path": env.parent / "outside.md",
            "source_type": "state_plain",
        }])
        (env.parent / "outside.md").write_text("outside")
        assert "outside configured roots" in sg._scope_files(
            env, scope=sg.PERSONAL_SCOPE, work_allowed=False,
        )[2]

    def test_private_directory_and_inventory_skip_unexpected_entries(self, env, tmp_path):
        linked = tmp_path / "linked"
        try:
            linked.symlink_to(tmp_path / "target", target_is_directory=True)
        except OSError:
            pass
        else:
            with pytest.raises(OSError, match="linked"):
                sg._ensure_private_directory(linked)
        assert sg._state_files(env.parent / "missing") == []
        unsupported = env / "binary.bin"
        unsupported.write_bytes(b"x")
        assert unsupported not in sg._state_files(env)

    def test_owner_marker_same_checkout_and_read_failure(self, tmp_path, monkeypatch):
        root = tmp_path / "root"
        sg._ensure_private_directory(root)
        monkeypatch.delenv("ARTHA_STATE_BACKUP_DIR", raising=False)
        assert sg._claim_backup_root(root)[0]
        assert sg._claim_backup_root(root)[0]
        marker = root / sg._OWNER_MARKER
        original = Path.read_text
        monkeypatch.setattr(Path, "read_text", lambda path, *a, **kw: (
            (_ for _ in ()).throw(PermissionError("denied")) if path == marker
            else original(path, *a, **kw)
        ))
        assert "OWNER INVALID" in sg._claim_backup_root(root)[1]

    def test_owner_marker_rejects_unknown_schema_and_link(self, tmp_path, monkeypatch):
        root = tmp_path / "root"
        sg._ensure_private_directory(root)
        monkeypatch.delenv("ARTHA_STATE_BACKUP_DIR", raising=False)
        marker = root / sg._OWNER_MARKER
        marker.write_text(json.dumps({"schema_version": 2, "checkout": str(tmp_path)}))
        assert "OWNER INVALID" in sg._claim_backup_root(root)[1]
        marker.unlink()
        target = tmp_path / "marker-target"
        target.write_text(json.dumps({
            "schema_version": 1, "checkout": str(sg._resolved_checkout()),
        }))
        try:
            marker.symlink_to(target)
        except OSError:
            return
        assert "OWNER INVALID" in sg._claim_backup_root(root)[1]

    @pytest.mark.skipif(os.name != "nt", reason="named-stream contract is Windows-specific")
    def test_personal_snapshot_captures_and_restores_named_stream_payloads(
        self, env, tmp_path, monkeypatch,
    ):
        import backup
        registry = [{
            "name": "goals", "source_type": "state_plain",
            "source_path": env / "goals.md", "restore_path": "state/goals.md",
        }]
        monkeypatch.setattr(backup, "load_backup_registry", lambda **_kw: registry)
        monkeypatch.setattr(backup, "_read_named_streams", lambda _p: {"Zone.Identifier": b"tag"})
        seen = []
        monkeypatch.setattr(backup, "_write_named_stream", lambda path, name, data: seen.append((path, name, data)))
        assert sg.snapshot(env, scope=sg.PERSONAL_SCOPE, work_allowed=False)[0] == 0
        manifest = json.loads((sg.list_snapshots(scope=sg.PERSONAL_SCOPE)[-1] / "manifest.json").read_text())
        assert manifest["files"]["state/goals.md"]["streams"]
        assert sg.restore(tmp_path / "restored", scope=sg.PERSONAL_SCOPE)[0] == 0
        assert seen == [(tmp_path / "restored" / "state" / "goals.md", "Zone.Identifier", b"tag")]

    def test_snapshot_cleans_stage_on_copy_error_and_verifies_member_hash_failure(
        self, env, monkeypatch,
    ):
        original = sg._sha256
        calls = [0]
        def changed(path):
            calls[0] += 1
            return ("0" * 64) if calls[0] == 2 else original(path)
        monkeypatch.setattr(sg, "_sha256", changed)
        with pytest.raises(OSError, match="checksum"):
            sg.snapshot(env)
        assert not list(sg.backup_root().glob(".tmp-*"))

    def test_verify_restore_plan_and_check_errors_are_terminal(self, env, tmp_path, monkeypatch):
        assert sg.verify(decrypt=False)[0] == 1
        sg.snapshot(env)
        snap = sg.list_snapshots()[-1]
        man = json.loads((snap / "manifest.json").read_text())
        man["files"][next(iter(man["files"]))]["streams"] = {"bad": {
            "path": "../escape", "sha256": "0" * 64, "size": 1,
        }}
        (snap / "manifest.json").write_text(json.dumps(man))
        assert sg.verify(decrypt=False)[0] == 1
        monkeypatch.setattr(sg, "_scope_files", lambda *_a, **_kw: ({}, [], "unavailable"))
        assert "STATE SHRANK" in sg.check(env)[1]
        assert "STATE SHRANK" in sg.check(
            env, snapshot_if_stale=True,
        )[1]

    def test_check_preserves_work_authority_stop_and_drill_plan_mismatch(self, env, monkeypatch):
        sg.snapshot(env)
        assert "UNAVAILABLE" in sg.check(env, work_allowed=False)[1]
        snap = sg.list_snapshots()[-1]
        manifest = json.loads((snap / "manifest.json").read_text())
        manifest["plan"] = [{"snapshot": True}]
        (snap / "manifest.json").write_text(json.dumps(manifest))
        assert "plan no longer matches" in sg.drill(env, decrypt=False)[1]



class TestB4FinalCoverage:
    def test_marker_link_snapshot_link_and_decrypt_verification(self, env, tmp_path, monkeypatch):
        root = tmp_path / "root"
        sg._ensure_private_directory(root)
        monkeypatch.delenv("ARTHA_STATE_BACKUP_DIR", raising=False)
        marker = root / sg._OWNER_MARKER
        real_is_symlink = Path.is_symlink
        monkeypatch.setattr(Path, "is_symlink", lambda path: path == marker or real_is_symlink(path))
        assert "OWNER INVALID" in sg._claim_backup_root(root)[1]
        monkeypatch.setattr(Path, "is_symlink", real_is_symlink)
        sg.snapshot(env)
        snap = sg.list_snapshots()[-1]
        victim = snap / "linked.md"
        victim.write_text("linked")
        real_is_symlink = Path.is_symlink
        monkeypatch.setattr(Path, "is_symlink", lambda path: path == victim or real_is_symlink(path))
        manifest = json.loads((snap / "manifest.json").read_text())
        manifest["files"]["linked.md"] = manifest["files"]["goals.md"]
        (snap / "manifest.json").write_text(json.dumps(manifest))
        with pytest.raises(ValueError, match="linked snapshot"):
            sg._manifest_member(snap, "linked.md")

    def test_decrypt_helpers_and_drill_cover_age_failures(self, env, monkeypatch):
        source = env / "finance.md.age"
        source.write_bytes(b"ciphertext")
        foundation = type("Foundation", (), {})
        foundation.get_private_key = staticmethod(lambda: "key")
        foundation.get_age_bin = staticmethod(lambda: "age")
        monkeypatch.setitem(__import__("sys").modules, "foundation", foundation)
        monkeypatch.setattr(sg, "_decrypt_ok", REAL_DECRYPT_OK)
        successful = sg.subprocess.CompletedProcess([], 0, stdout=b"---\nbody")
        monkeypatch.setattr(sg.subprocess, "run", lambda *_a, **_kw: successful)
        assert sg._decrypt_ok(source) == (True, "ok")
        monkeypatch.setattr(
            sg.subprocess, "run",
            lambda *_a, **_kw: sg.subprocess.CompletedProcess([], 0, stdout=b"bad"),
        )
        assert sg._decrypt_ok(source) == (False, "no frontmatter")
        sg.snapshot(env)
        monkeypatch.setattr(sg, "_decrypt_ok", lambda *_a: (False, "synthetic"))
        assert "finance.md.age" in sg.verify(decrypt=True)[1]
        assert "synthetic" in sg.drill(env, decrypt=True)[1]

    def test_main_parses_explicit_max_age(self, monkeypatch):
        seen = []
        monkeypatch.setattr(sg, "check", lambda **kwargs: seen.append(kwargs) or (0, "ok"))
        assert sg.main(["check", "--max-age-hours", "12"]) == 0
        assert seen[0]["max_age_hours"] == 12


class TestB4RoundThree:
    def test_mirror_refuses_links_and_preserves_old_on_rotation_failure(
        self, tmp_path, monkeypatch, capsys,
    ):
        src = tmp_path / "repo" / "backups"
        daily = src / "daily"
        daily.mkdir(parents=True)
        archive = daily / "2026-03-06.zip"
        archive.write_bytes(b"archive")
        _mirror_catalog(src)
        mirror = tmp_path / "mirror"
        sg._ensure_private_directory(mirror)
        monkeypatch.setitem(sg.GFS_RETENTION, "daily", 1)
        monkeypatch.setattr(sg, "_mirror_recoverable", lambda *_a: True)
        real_link = Path.is_symlink
        monkeypatch.setattr(
            Path, "is_symlink",
            lambda path: path == daily or real_link(path),
        )
        assert sg._mirror_locked(src, mirror)[0] == 1
        monkeypatch.setattr(Path, "is_symlink", real_link)
        monkeypatch.setattr(
            sg, "_mirror_recoverable",
            lambda *_a: True,
        )
        assert sg._mirror_locked(src, mirror)[0] == 0
        newer = daily / "2026-03-07.zip"
        newer.write_bytes(b"newer")
        _mirror_catalog(src)
        real_unlink = Path.unlink
        monkeypatch.setattr(
            Path, "unlink",
            lambda path, *a, **kw: (
                (_ for _ in ()).throw(OSError("busy"))
                if path.name == "2026-03-06.zip"
                and path.parent == mirror / "daily"
                else real_unlink(path, *a, **kw)
            ),
        )
        assert sg._mirror_locked(src, mirror)[0] == 0
        assert "rotation incomplete" in capsys.readouterr().err

    def test_mirror_refuses_catalog_publication_failure(
        self, tmp_path, monkeypatch,
    ):
        src = tmp_path / "repo" / "backups"
        daily = src / "daily"
        daily.mkdir(parents=True)
        (daily / "2026-03-06.zip").write_bytes(b"archive")
        _mirror_catalog(src)
        mirror = tmp_path / "mirror"
        sg._ensure_private_directory(mirror)
        monkeypatch.setattr(
            sg, "_mirror_recoverable", lambda *_a: True,
        )
        monkeypatch.setattr(
            sg, "write_atomic",
            lambda *_a, **_kw: type(
                "Result", (), {"success": False},
            )(),
        )
        code, message = sg._mirror_locked(src, mirror)
        assert code == 1 and "catalog" in message

    def test_check_reports_plan_unavailable_without_members(
        self, env, monkeypatch,
    ):
        sg.snapshot(env)
        monkeypatch.setattr(
            sg, "_scope_files",
            lambda *_a, **_kw: ({}, [], "unavailable registry"),
        )
        code, message = sg.check(env)
        assert code == 1 and (
            "STATE SHRANK" in message or "UNAVAILABLE" in message
        )

    def test_personal_plan_rejects_unknown_nonlocal_root(
        self, env, monkeypatch, tmp_path,
    ):
        import backup

        outside = tmp_path / "outside.db"
        outside.write_bytes(b"database")
        monkeypatch.setitem(sg.sys.modules, "action_queue", None)
        monkeypatch.setitem(
            backup._config, "ARTHA_LOCAL_DIR", tmp_path / "local",
        )
        monkeypatch.setattr(backup, "load_backup_registry", lambda **_kw: [{
            "name": "outside",
            "source_type": "local_db",
            "source_path": outside,
            "restore_path": ".artha-local/outside.db",
        }])
        _files, _plan, error = sg._scope_files(
            env, scope=sg.PERSONAL_SCOPE, work_allowed=False,
        )
        assert "outside configured roots" in error

    def test_rotation_requires_decryption_before_pruning(
        self, env, monkeypatch,
    ):
        monkeypatch.setattr(sg, "KEEP_SNAPSHOTS", 1)
        assert sg.snapshot(env)[0] == 0
        old = sg.list_snapshots()[-1]
        seen = []
        monkeypatch.setattr(
            sg,
            "_verify_snapshot",
            lambda _snap, *, decrypt, **_kw:
                seen.append(decrypt) or (1, "key unavailable"),
        )
        (env / "goals.md").write_text("synthetic changed")
        code, message = sg.snapshot(env)
        assert code == 1 and "recoverability" in message
        assert seen == [True]
        assert old.exists()

    def test_personal_rejects_work_paths_case_insensitively_before_access(
        self, env, monkeypatch,
    ):
        import backup

        for spelling in ("state/Work/x.md", "state/WORK/"):
            monkeypatch.setattr(
                backup,
                "load_backup_registry",
                lambda spelling=spelling, **_kw: [{
                    "name": "work",
                    "source_type": "state_plain",
                    "source_path": env / "missing.md",
                    "restore_path": spelling,
                }],
            )
            assert "WORK PROTECTION" in sg.snapshot(
                env, scope=sg.PERSONAL_SCOPE, work_allowed=False,
            )[1]

    @pytest.mark.skipif(os.name != "nt", reason="Windows named-stream readback")
    def test_drill_rejects_missing_extra_and_changed_restored_streams(
        self, env, monkeypatch,
    ):
        import backup

        monkeypatch.setattr(backup, "load_backup_registry", lambda **_kw: [{
            "name": "goals",
            "source_type": "state_plain",
            "source_path": env / "goals.md",
            "restore_path": "state/goals.md",
        }])
        monkeypatch.setattr(
            backup, "_read_named_streams",
            lambda _path: {
                "Zone.Identifier": b"tag",
                "Required": b"value",
            },
        )
        written = {}
        monkeypatch.setattr(
            backup,
            "_write_named_stream",
            lambda path, name, data: written.setdefault(
                (path, name), data,
            ),
        )
        assert sg.snapshot(
            env, scope=sg.PERSONAL_SCOPE, work_allowed=False,
        )[0] == 0
        def incomplete_read(path):
            if path.name == "goals.md":
                return {"Zone.Identifier": b"tag"}
            return {}
        monkeypatch.setattr(backup, "_read_named_streams", incomplete_read)
        code, message = sg.drill(
            env, scope=sg.PERSONAL_SCOPE,
            work_allowed=False, decrypt=False,
        )
        assert code == 1 and "stream set" in message

        monkeypatch.setattr(
            backup,
            "_read_named_streams",
            lambda path: (
                {
                    "Zone.Identifier": b"tag",
                    "Required": b"value",
                    "Extra": b"not-planned",
                }
                if path.name == "goals.md"
                else {}
            ),
        )
        code, message = sg.drill(
            env, scope=sg.PERSONAL_SCOPE,
            work_allowed=False, decrypt=False,
        )
        assert code == 1 and "stream set" in message

    def test_t50_restore_reports_cursor_bounds_and_gap(
        self, env, tmp_path, monkeypatch,
    ):
        cursor = env / "connector-cursor.json"
        cursor.write_text(json.dumps({"next": 10, "upper": 20}))
        assert sg.snapshot(env)[0] == 0
        destination = tmp_path / "restored"
        assert sg.restore(destination)[0] == 0
        restored_cursor = destination / "connector-cursor.json"
        assert restored_cursor.exists()
        bounds = sg.recovery_bounds(destination, env)
        assert bounds["files"] == 1
        assert bounds["gap"] is False
        cursor.write_text(json.dumps({"next": 25, "upper": 20}))
        bounds = sg.recovery_bounds(destination, env)
        assert bounds["gap"] is True and "ahead" in bounds["reason"]
        cursor.unlink()
        bounds = sg.recovery_bounds(destination, env)
        assert bounds["gap"] is True and "missing live cursor" in bounds["reason"]

    def test_normal_drill_lists_reconstructable_progress_without_failure(
        self, env, monkeypatch,
    ):
        monkeypatch.setattr(
            sg, "STATIC_RECOVERY_CURSOR_PATHS",
            (".artha-local/connector_coverage.json",),
        )
        assert sg.snapshot(env)[0] == 0
        report = sg._recovery_report(env, env)
        assert report["gap"] is False
        assert ".artha-local/connector_coverage.json" in (
            report["reconstructable_progress_missing"]
        )
        assert sg.drill(env, decrypt=False)[0] == 0

    def test_t50_absent_restored_expected_cursor_is_gap_through_recovery(
        self, env, tmp_path, monkeypatch,
    ):
        destination = tmp_path / "restored"
        destination.mkdir()
        (destination / "goals.md").write_text("restored")
        expected = ["connector-cursor.json"]
        bounds = sg.recovery_bounds(
            destination, env, expected_cursor_paths=expected,
        )
        assert bounds["gap"] is True
        assert "missing restored cursor" in bounds["reason"]
        monkeypatch.setattr(sg, "_scope_files", lambda *_a, **_kw: ({
            "goals.md": env / "goals.md",
        }, [], ""))
        report = sg._recovery_report(
            destination, env, expected_cursor_paths=expected,
        )
        assert report["gap"] is True

    def test_snapshot_omitting_known_cursor_reports_recovery_gap(
        self, env, tmp_path, monkeypatch,
    ):
        (env / "connector-cursor.json").write_text(
            json.dumps({"next": 10}),
        )
        assert sg.snapshot(env)[0] == 0
        snap = sg.list_snapshots()[-1]
        manifest = json.loads((snap / "manifest.json").read_text())
        manifest["files"].pop("connector-cursor.json")
        (snap / "manifest.json").write_text(json.dumps(manifest))
        (snap / "connector-cursor.json").unlink()
        monkeypatch.setattr(
            sg, "STATIC_RECOVERY_CURSOR_PATHS",
            (".artha-local/connector_coverage.json",),
        )
        restored = tmp_path / "restored"
        assert sg.restore(restored)[0] == 0
        expected = sg.expected_cursor_paths(
            [("connector-cursor.json", env / "connector-cursor.json")],
        )
        report = sg._recovery_report(
            restored, env, expected_cursor_paths=expected,
        )
        assert report["gap"] is True
        assert report["reason"].startswith("missing restored cursor")

    def test_static_cursor_is_required_without_live_or_snapshot_member(
        self, env, tmp_path, monkeypatch,
    ):
        monkeypatch.setattr(
            sg, "STATIC_RECOVERY_CURSOR_PATHS",
            (".artha-local/connector_coverage.json",),
        )
        (tmp_path / "restored").mkdir()
        report = sg._recovery_report(
            tmp_path / "restored",
            env,
            expected_cursor_paths=sg.expected_cursor_paths([]),
        )
        assert report["gap"] is False
        assert ".artha-local/connector_coverage.json" in (
            report["reconstructable_progress_missing"]
        )

    def test_drill_caller_reports_missing_expected_cursor(
        self, env, monkeypatch, tmp_path,
    ):
        (env / "connector-cursor.json").write_text(
            json.dumps({"next": 10}),
        )
        assert sg.snapshot(env)[0] == 0
        original_restore = sg.restore
        def drop_cursor(dest, **kwargs):
            code, message = original_restore(dest, **kwargs)
            restored = Path(dest) / "connector-cursor.json"
            restored.unlink(missing_ok=True)
            return code, message
        monkeypatch.setattr(sg, "restore", drop_cursor)
        code, message = sg.drill(env, decrypt=False)
        assert code == 1 and "missing restored cursor" in message

    def test_drill_scratch_is_private_and_off_sync(
        self, env, tmp_path, monkeypatch,
    ):
        backup_root = tmp_path / "local-backups"
        monkeypatch.setenv("ARTHA_STATE_BACKUP_DIR", str(backup_root))
        monkeypatch.setattr(
            sg,
            "_sync_roots",
            lambda: (tmp_path / "OneDrive",),
        )
        sg._ensure_private_directory(backup_root)
        assert sg._off_sync(backup_root / ".drill" / "scratch")
        onedrive = tmp_path / "OneDrive" / "backup"
        assert not sg._off_sync(onedrive)

    def test_drill_refuses_sync_backed_scratch(
        self, env, monkeypatch,
    ):
        assert sg.snapshot(env)[0] == 0
        monkeypatch.setattr(sg, "_off_sync", lambda _path: False)
        code, message = sg.drill(env, decrypt=False)
        assert code == 1 and "sync-backed" in message

    def test_recovery_bounds_reports_malformed_invalid_and_cursorless_files(
        self, env, tmp_path,
    ):
        restored = tmp_path / "restored"
        restored.mkdir()
        malformed = restored / "cursor.json"
        malformed.write_text("{")
        assert sg.recovery_bounds(restored, env)["gap"] is False
        malformed.write_text(json.dumps({"upper": 20}))
        assert sg.recovery_bounds(restored, env)["gap"] is False
        malformed.write_text(json.dumps({"next": "invalid"}))
        live = env / "cursor.json"
        live.write_text(json.dumps({"next": 1}))
        bounds = sg.recovery_bounds(restored, env)
        assert bounds["gap"] is True and "invalid cursor" in bounds["reason"]
        live.write_text("{")
        bounds = sg.recovery_bounds(restored, env)
        assert bounds["gap"] is True and "unreadable" in bounds["reason"]

    @pytest.mark.skipif(os.name != "nt", reason="Windows named streams")
    def test_drill_rechecks_restored_stream_set_after_restore(
        self, env, monkeypatch,
    ):
        import backup

        monkeypatch.setattr(backup, "load_backup_registry", lambda **_kw: [{
            "name": "goals",
            "source_type": "state_plain",
            "source_path": env / "goals.md",
            "restore_path": "state/goals.md",
        }])
        reads = [0]
        def stream_reader(path):
            reads[0] += 1
            if reads[0] >= 5:
                return {"Required": b"value", "Extra": b"value"}
            return {"Required": b"value"}
        monkeypatch.setattr(backup, "_read_named_streams", stream_reader)
        monkeypatch.setattr(backup, "_write_named_stream", lambda *_args: None)
        assert sg.snapshot(
            env, scope=sg.PERSONAL_SCOPE, work_allowed=False,
        )[0] == 0
        original_restore = sg.restore
        monkeypatch.setattr(
            sg, "restore",
            lambda *args, **kwargs: (
                original_restore(*args, **kwargs)
            ),
        )
        code, message = sg.drill(
            env, scope=sg.PERSONAL_SCOPE,
            work_allowed=False, decrypt=False,
        )
        assert code == 1 and "stream set" in message
    def test_process_refuses_populated_unmarked_root_even_with_override(self, tmp_path):
        root = tmp_path / "legacy-root"
        sg._ensure_private_directory(root)
        sentinel = root / "20260101T000000Z" / "manifest.json"
        sentinel.parent.mkdir()
        sentinel.write_text('{"created":"2030-01-01T00:00:00+00:00","files":{}}')
        state = tmp_path / "state"
        state.mkdir()
        (state / "goals.md").write_text("synthetic")
        code = (
            "import state_guard as sg; from pathlib import Path; "
            f"sg.ARTHA_DIR=Path({str(tmp_path / 'foreign-checkout')!r}); "
            f"code,msg=sg.snapshot(Path({str(state)!r})); print(msg); raise SystemExit(code)"
        )
        env = {
            **os.environ,
            "PYTHONPATH": str(Path(sg.__file__).parent),
            "ARTHA_STATE_BACKUP_DIR": str(root),
            "PYTHONIOENCODING": "utf-8",
        }
        result = sg.subprocess.run(
            [sg.sys.executable, "-c", code], env=env, capture_output=True, text=True,
        )
        assert result.returncode != 0
        assert "owner approval" in result.stdout
        assert sentinel.exists()
        assert sorted(
            p.name for p in root.iterdir() if p.name != ".snapshot.lock"
        ) == ["20260101T000000Z"]

    def test_state_rotation_keeps_old_when_replacement_unrecoverable(
        self, env, monkeypatch,
    ):
        monkeypatch.setattr(sg, "KEEP_SNAPSHOTS", 1)
        assert sg.snapshot(env)[0] == 0
        old = sg.list_snapshots()[-1]
        monkeypatch.setattr(
            sg, "_verify_snapshot", lambda *_a, **_kw: (1, "bad replacement"),
        )
        assert sg.snapshot(env)[0] == 1
        assert old.exists()

    def test_mirror_rotation_keeps_old_when_new_copy_unrecoverable(
        self, tmp_path, monkeypatch,
    ):
        repo = tmp_path / "repo"
        source = repo / "backups" / "daily"
        source.mkdir(parents=True)
        (source / "2026-03-06.zip").write_bytes(b"old")
        (source / "2026-03-07.zip").write_bytes(b"new")
        _mirror_catalog(source.parent)
        monkeypatch.setattr(sg, "ARTHA_DIR", repo)
        monkeypatch.setitem(sg.GFS_RETENTION, "daily", 1)
        monkeypatch.setattr(sg, "_mirror_recoverable", lambda *_a, **_kw: False)
        mirror = tmp_path / "mirror"
        sg._ensure_private_directory(mirror)
        sg._ensure_private_directory(mirror / "daily")
        (mirror / "daily" / "2026-03-06.zip").write_bytes(b"old mirror")
        assert sg._mirror_locked(repo / "backups", mirror)[0] == 1
        assert list(mirror.rglob("2026-03-06.zip"))
        assert list(mirror.rglob("2026-03-07.zip"))

    def test_process_claim_contention_has_one_valid_owner(self, tmp_path):
        root = tmp_path / "owned-root"
        state = tmp_path / "state"
        state.mkdir()
        (state / "goals.md").write_text("synthetic")
        checkout = tmp_path / "checkout"
        checkout.mkdir()
        program = (
            "import state_guard as sg,sys; from pathlib import Path; "
            f"sg.ARTHA_DIR=Path({str(checkout)!r}); "
            f"code,msg=sg.snapshot(Path({str(state)!r})); print(msg); sys.exit(code)"
        )
        env = {
            **os.environ,
            "PYTHONPATH": str(Path(sg.__file__).parent),
            "ARTHA_STATE_BACKUP_DIR": str(root),
            "PYTHONIOENCODING": "utf-8",
        }
        children = [
            sg.subprocess.Popen(
                [sg.sys.executable, "-c", program],
                env=env,
                stdout=sg.subprocess.PIPE,
                stderr=sg.subprocess.PIPE,
                text=True,
            )
            for _ in range(2)
        ]
        results = [
            child.communicate(timeout=15) + (child.returncode,)
            for child in children
        ]
        assert sum(result[2] == 0 for result in results) >= 1
        marker = json.loads((root / ".checkout-owner.json").read_text())
        assert Path(marker["checkout"]) == checkout.resolve()

    @pytest.mark.parametrize("cursor", [None, {"next": 11}])
    def test_t50_restore_cursor_missing_or_ahead_reports_gap(self, env, cursor):
        path = env / "cursor.json"
        path.write_text(json.dumps({"next": 10}))
        assert sg.snapshot(env)[0] == 0
        if cursor is None:
            path.unlink()
        else:
            path.write_text(json.dumps(cursor))
        code, message = sg.drill(env, decrypt=False)
        assert code == 1 and "cursor.json" in message

    def test_personal_check_reports_missing_planned_member_as_state_shrank(
        self, env, monkeypatch,
    ):
        import backup

        registry = [{
            "name": "goals",
            "source_type": "state_plain",
            "source_path": env / "goals.md",
            "restore_path": "state/goals.md",
        }]
        monkeypatch.setattr(backup, "load_backup_registry", lambda **_kw: registry)
        assert sg.snapshot(
            env, scope=sg.PERSONAL_SCOPE, work_allowed=False,
        )[0] == 0
        (env / "goals.md").unlink()
        code, message = sg.check(
            env, scope=sg.PERSONAL_SCOPE, work_allowed=False,
        )
        assert code == 1 and "STATE SHRANK" in message

    @pytest.mark.skipif(os.name != "nt", reason="Windows ACL denial proof")
    def test_real_os_denied_work_is_never_descended(
        self, env, monkeypatch,
    ):
        import backup

        work = env / "work"
        work.mkdir()
        (work / "held.md").write_text("synthetic Work")
        sid_row = sg.subprocess.run(
            ["whoami", "/user", "/fo", "csv", "/nh"],
            capture_output=True, text=True, check=True,
        ).stdout
        sid = sid_row.rstrip().split(",")[-1].strip().strip('"')
        denied = sg.subprocess.run([
            "icacls",
            str(work),
            "/deny",
            f"*{sid}:(OI)(CI)(RD)",
        ], capture_output=True, text=True)
        assert denied.returncode == 0
        try:
            with pytest.raises(PermissionError):
                sg._state_files(work)
            monkeypatch.setattr(
                backup,
                "load_backup_registry",
                lambda **_kw: [{
                    "name": "goals",
                    "source_type": "state_plain",
                    "source_path": env / "goals.md",
                    "restore_path": "state/goals.md",
                }],
            )
            assert sg.snapshot(
                env, scope=sg.PERSONAL_SCOPE, work_allowed=False,
            )[0] == 0
            assert sg.drill(
                env, scope=sg.PERSONAL_SCOPE,
                work_allowed=False, decrypt=False,
            )[0] == 0
        finally:
            sg.subprocess.run([
                "icacls",
                str(work),
                "/remove:d",
                f"*{sid}",
            ], check=False, capture_output=True)

    @pytest.mark.skipif(os.name != "nt", reason="Windows process wrapper proof")
    def test_drill_cleans_scratch_after_real_age_process_timeout(
        self, env, monkeypatch, tmp_path,
    ):
        (env / "private.md.age").write_bytes(b"ciphertext")
        assert sg.snapshot(env)[0] == 0
        wrapper = tmp_path / "slow-age.cmd"
        wrapper.write_text(
            f'@"{sg.sys.executable}" -c "import time; time.sleep(2)"\n',
            encoding="utf-8",
        )
        foundation = type("Foundation", (), {})  # synthetic process identity
        foundation.get_private_key = staticmethod(lambda: "key")
        foundation.get_age_bin = staticmethod(lambda: str(wrapper))
        monkeypatch.setitem(sg.sys.modules, "foundation", foundation)
        monkeypatch.setattr(sg, "DECRYPT_TIMEOUT_SECONDS", 0.05)
        monkeypatch.setattr(sg, "_decrypt_ok", REAL_DECRYPT_OK)
        code, message = sg.drill(env, decrypt=True)
        assert code == 1 and "TimeoutExpired" in message
        scratch_root = sg.backup_root() / ".drill"
        assert not any(scratch_root.iterdir())

    def test_populated_unmarked_root_refuses_without_process(
        self, env, tmp_path, monkeypatch,
    ):
        root = tmp_path / "legacy"
        sg._ensure_private_directory(root)
        (root / "old.zip").write_bytes(b"old")
        monkeypatch.delenv("ARTHA_STATE_BACKUP_DIR", raising=False)
        code, message = sg._claim_backup_root(root)
        assert code is False and "owner approval" in message

    @pytest.mark.skipif(os.name != "nt", reason="Windows case identity")
    def test_personal_plan_rejects_wrong_case_and_external_member(
        self, env, monkeypatch, tmp_path,
    ):
        import backup

        source = env / "goals.md"
        wrong_case = Path(str(source).upper())
        monkeypatch.setattr(backup, "load_backup_registry", lambda **_kw: [{
            "name": "goals",
            "source_type": "state_plain",
            "source_path": wrong_case,
            "restore_path": "state/goals.md",
        }])
        assert "case mismatch" in sg._scope_files(
            env, scope=sg.PERSONAL_SCOPE, work_allowed=False,
        )[2]
        outside = tmp_path / "outside.md"
        outside.write_text("outside")
        monkeypatch.setattr(backup, "load_backup_registry", lambda **_kw: [{
            "name": "outside",
            "source_type": "state_plain",
            "source_path": outside,
            "restore_path": "state/outside.md",
        }])
        assert "outside configured roots" in sg._scope_files(
            env, scope=sg.PERSONAL_SCOPE, work_allowed=False,
        )[2]

    def test_config_and_local_database_plans_are_bound_to_restore_identity(
        self, env, monkeypatch, tmp_path,
    ):
        import backup

        repo = tmp_path / "repo"
        config = repo / "config"
        config.mkdir(parents=True)
        config_file = config / "settings.yaml"
        config_file.write_text("enabled: true\n")
        local = tmp_path / "local"
        local.mkdir()
        database = local / "actions.db"
        connection = sqlite3.connect(database)
        connection.execute("CREATE TABLE sample (value TEXT)")
        connection.commit()
        connection.close()
        monkeypatch.setattr(sg, "ARTHA_DIR", repo)
        monkeypatch.setitem(backup._config, "ARTHA_LOCAL_DIR", local)
        monkeypatch.setattr(backup, "load_backup_registry", lambda **_kw: [
            {
                "name": "config",
                "source_type": "config",
                "source_path": config_file,
                "restore_path": "config/settings.yaml",
            },
            {
                "name": "actions",
                "source_type": "local_db",
                "source_path": database,
                "restore_path": ".artha-local/actions.db",
            },
        ])
        files, plan, error = sg._scope_files(
            env, scope=sg.PERSONAL_SCOPE, work_allowed=False,
        )
        assert error == "" and set(files) == {
            "config/settings.yaml", ".artha-local/actions.db",
        }
        assert plan[1]["revision"] == sg.hashlib.sha256(
            backup._sqlite_online_snapshot(database),
        ).hexdigest()

        snapshots = []
        original = backup._sqlite_online_snapshot
        def changing_snapshot(path):
            if not snapshots:
                snapshots.append(True)
                return original(path)
            return b"changed-during-capture"
        monkeypatch.setattr(backup, "_sqlite_online_snapshot", changing_snapshot)
        with pytest.raises(OSError, match="changed during capture"):
            sg._snapshot_locked(
                env, sg.backup_root(),
                force=True, work_allowed=False, scope=sg.PERSONAL_SCOPE,
            )

    def test_pinned_plan_tampering_reaches_verify_and_restore_failures(
        self, env, tmp_path, monkeypatch,
    ):
        import backup

        registry = [{
            "name": "goals",
            "source_type": "state_plain",
            "source_path": env / "goals.md",
            "restore_path": "state/goals.md",
        }]
        monkeypatch.setattr(
            backup, "load_backup_registry", lambda **_kw: registry,
        )
        assert sg.snapshot(
            env, scope=sg.PERSONAL_SCOPE, work_allowed=False,
        )[0] == 0
        snap = sg.list_snapshots(scope=sg.PERSONAL_SCOPE)[-1]
        manifest = json.loads((snap / "manifest.json").read_text())
        manifest["plan"][0]["revision"] = "0" * 64
        manifest["plan"][0]["required_streams"] = [{
            "name": "unexpected", "sha256": "0" * 64,
        }]
        (snap / "manifest.json").write_text(json.dumps(manifest))
        assert sg._verify_snapshot(snap, decrypt=False)[0] == 1
        assert sg.restore(
            tmp_path / "restored", scope=sg.PERSONAL_SCOPE,
        )[0] == 1

    def test_mirror_catalog_is_verified_through_backup_recovery(
        self, tmp_path, monkeypatch,
    ):
        import backup

        archive = tmp_path / "copy.zip"
        archive.write_bytes(b"copy")
        seen = []
        monkeypatch.setattr(
            backup, "_archive_recoverable",
            lambda path, catalog: seen.append((path, catalog)) or True,
        )
        assert sg._mirror_recoverable(archive, {"sha256": "x"})
        assert seen == [(archive, {"sha256": "x"})]

    def test_personal_external_action_identity_and_state_mapping_are_pinned(
        self, env, monkeypatch, tmp_path,
    ):
        import backup

        outside = tmp_path / "external.db"
        outside.write_bytes(b"database")
        monkeypatch.setitem(sg.sys.modules, "action_queue", None)
        monkeypatch.setattr(backup, "load_backup_registry", lambda **_kw: [{
            "name": "outside",
            "source_type": "local_db",
            "source_path": outside,
            "restore_path": ".artha-local/external.db",
        }])
        assert "outside configured roots" in sg._scope_files(
            env, scope=sg.PERSONAL_SCOPE, work_allowed=False,
        )[2]

        monkeypatch.setattr(backup, "load_backup_registry", lambda **_kw: [{
            "name": "goals",
            "source_type": "state_plain",
            "source_path": env / "goals.md",
            "restore_path": "state/wrong.md",
        }])
        assert "identity mismatch" in sg._scope_files(
            env, scope=sg.PERSONAL_SCOPE, work_allowed=False,
        )[2]

        repo = tmp_path / "repo"
        config = repo / "config"
        config.mkdir(parents=True)
        settings = config / "settings.yaml"
        settings.write_text("enabled: true\n")
        monkeypatch.setattr(sg, "ARTHA_DIR", repo)
        monkeypatch.setattr(backup, "load_backup_registry", lambda **_kw: [{
            "name": "settings",
            "source_type": "config",
            "source_path": settings,
            "restore_path": "config/wrong.yaml",
        }])
        assert "identity mismatch" in sg._scope_files(
            env, scope=sg.PERSONAL_SCOPE, work_allowed=False,
        )[2]

    @pytest.mark.skipif(os.name != "nt", reason="Windows named streams")
    def test_restore_rejects_pinned_stream_hash_mismatch(
        self, env, monkeypatch, tmp_path,
    ):
        import backup

        monkeypatch.setattr(backup, "load_backup_registry", lambda **_kw: [{
            "name": "goals",
            "source_type": "state_plain",
            "source_path": env / "goals.md",
            "restore_path": "state/goals.md",
        }])
        monkeypatch.setattr(
            backup, "_read_named_streams",
            lambda _path: {"Zone.Identifier": b"tag"},
        )
        monkeypatch.setattr(
            backup, "_write_named_stream", lambda *_args: None,
        )
        assert sg.snapshot(
            env, scope=sg.PERSONAL_SCOPE, work_allowed=False,
        )[0] == 0
        snap = sg.list_snapshots(scope=sg.PERSONAL_SCOPE)[-1]
        manifest = json.loads((snap / "manifest.json").read_text())
        manifest["plan"][0]["required_streams"][0]["sha256"] = "0" * 64
        (snap / "manifest.json").write_text(json.dumps(manifest))
        code, message = sg.restore(
            tmp_path / "restored", scope=sg.PERSONAL_SCOPE,
        )
        assert code == 1 and "pinned stream" in message

    def test_mirror_rotation_reads_catalog_before_prune(
        self, tmp_path, monkeypatch,
    ):
        src = tmp_path / "repo" / "backups"
        tier = src / "daily"
        tier.mkdir(parents=True)
        (tier / "2026-03-06.zip").write_bytes(b"old")
        (tier / "2026-03-07.zip").write_bytes(b"new")
        (src / "manifest.json").write_text(json.dumps({
            "snapshots": {
                "daily/2026-03-07.zip": {"sha256": sg._sha256(tier / "2026-03-07.zip")},
            },
        }))
        mirror = tmp_path / "mirror"
        sg._ensure_private_directory(mirror / "daily")
        (mirror / "daily" / "2026-03-06.zip").write_bytes(b"old mirror")
        monkeypatch.setitem(sg.GFS_RETENTION, "daily", 1)
        seen = []
        monkeypatch.setattr(
            sg, "_mirror_recoverable",
            lambda path, catalog: seen.append((path.name, catalog)) or True,
        )
        assert sg._mirror_locked(src, mirror)[0] == 0
        assert seen == [(
            "2026-03-07.zip",
            {"sha256": sg._sha256(tier / "2026-03-07.zip")},
        )]


def _add_work(env, count=10):
    (env / "work").mkdir()
    for number in range(count):
        (env / "work" / f"w{number}.md").write_text(f"work {number}\n")


def test_a_personal_snapshot_after_a_full_one_is_not_a_loss(env):
    _add_work(env)
    assert sg.snapshot(env)[0] == 0
    code, message = sg.snapshot(env, include_work=False)
    assert code == 0, message
    assert not sg._work_members(sg._manifest(sg.list_snapshots()[-1])["files"])
    assert sg.check(env)[0] == 0
    assert sg.snapshot(env)[0] == 0


def test_lost_files_are_still_refused_in_both_kinds(env):
    _add_work(env)
    assert sg.snapshot(env)[0] == 0 and sg.snapshot(env, include_work=False)[0] == 0
    for path in (env / "work").iterdir():
        path.unlink()
    code, message = sg.check(env)
    assert code == 1 and "SHRANK" in message and "work/" in message.replace("\\", "/")
    assert sg.list_snapshots()[0].name in message  # the copy that can bring Work back
    assert sg.snapshot(env)[0] == 3
    for name in ("goals.md", "memory.md"):
        (env / name).unlink()
    assert sg.snapshot(env, include_work=False)[0] == 3


def test_personal_snapshots_never_rotate_out_the_work_copy(env, monkeypatch):
    monkeypatch.setattr(sg, "KEEP_SNAPSHOTS", 2)
    _add_work(env)
    assert sg.snapshot(env)[0] == 0
    for number in range(5):
        (env / "goals.md").write_text(f"change {number}\n")
        assert sg.snapshot(env, include_work=False)[0] == 0
    kinds = [bool(sg._work_members(sg._manifest(snap)["files"])) for snap in sg.list_snapshots()]
    assert kinds == [True, False, False]


def test_a_damaged_old_record_is_skipped_and_kept(env, monkeypatch):
    monkeypatch.setattr(sg, "KEEP_SNAPSHOTS", 1)
    assert sg.snapshot(env)[0] == 0
    first = sg.list_snapshots()[0]
    (env / "goals.md").write_text("second\n")
    monkeypatch.setattr(sg, "KEEP_SNAPSHOTS", 2)
    assert sg.snapshot(env)[0] == 0
    (first / "manifest.json").write_text("{broken", encoding="utf-8")
    monkeypatch.setattr(sg, "KEEP_SNAPSHOTS", 1)
    (env / "goals.md").write_text("third\n")
    assert sg.snapshot(env)[0] == 0
    assert len(sg.list_snapshots()) == 2 and first in sg.list_snapshots()


def test_a_personal_loss_is_not_hidden_by_many_work_files(env):
    _add_work(env, 40)
    assert sg.snapshot(env)[0] == 0
    for name in ("goals.md", "memory.md"):
        (env / name).unlink()
    assert sg.snapshot(env)[0] == 3 and sg.check(env)[0] == 1
