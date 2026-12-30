from __future__ import annotations

import hashlib
import json
import os
from datetime import datetime, timezone
from pathlib import Path

import handoff
import pytest
from contextlib import nullcontext

from lib import local_paths


NOW = datetime(2026, 11, 19, 20, 0, tzinfo=timezone.utc)


@pytest.fixture(autouse=True)
def synthetic_host(monkeypatch):
    monkeypatch.setattr(handoff, "host_id", lambda: "TEST-HANDOFF-A")


def _targets(root: Path) -> tuple[Path, ...]:
    paths = (root / "state" / "goals.md", root / "state" / "finance.md.age")
    for index, path in enumerate(paths):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(f"synthetic-{index}".encode())
    return paths


def _matching_manifest(root: Path, targets: tuple[Path, ...] | None = None) -> None:
    targets = () if targets is None else targets
    (root / "state").mkdir(parents=True, exist_ok=True)
    files = {}
    for target in targets:
        digest = hashlib.sha256(target.read_bytes()).hexdigest()
        files[target.relative_to(root).as_posix()] = digest
    (root / "state" / ".handoff.json").write_text(
        json.dumps(
            {
                "schema_version": 1,
                "sealed_at": NOW.isoformat(timespec="seconds"),
                "host": "TEST-HANDOFF-A",
                "owner_confirmed_sync": True,
                "files": files,
            }
        ),
        encoding="utf-8",
    )


def test_open_run_message_is_read_only_and_names_start_laptop(tmp_path, monkeypatch):
    monkeypatch.setattr(handoff, "_PROJECT_ROOT", tmp_path)
    assert handoff.open_run_message() is None
    _matching_manifest(tmp_path)
    path = tmp_path / "state" / ".handoff.json"
    original = json.loads(path.read_text())
    today = datetime.now().date()
    run = f"{today:%Y%m%d}-1221-abcd"
    path.write_text(json.dumps({**original, "pending_run": run, "host": "TEST-HANDOFF-A"}))
    assert handoff.open_run_message() == ('A Catch-up started at 12:21 on this laptop and is still marked open. '
        'Wait for it. If it has stopped, say "brief" to recover it.')
    path.write_text(json.dumps({**original, "pending_run": "20200101-0905-abcd", "host": "OTHER"}))
    assert handoff.open_run_message() == ('A Catch-up started at 09:05 on 2020-01-01 on the other laptop and is still marked open. '
        'Finish it there, or say "brief" here to take over.')
    path.write_text(json.dumps({**original, "pending_run": "unusual", "host": "OTHER"}))
    assert handoff.open_run_message() == ('A Catch-up is still marked open on the other laptop. '
        'Finish it there, or say "brief" here to take over.')
    path.write_text(json.dumps({**original, "completed_run": run}))
    assert handoff.open_run_message() is None
    path.write_bytes(b"broken")
    with pytest.raises(ValueError, match="Expecting value"):
        handoff.open_run_message()


def test_review_missing_manifest_fields_are_normal_refusals(tmp_path, monkeypatch):
    monkeypatch.setattr(handoff, "_PROJECT_ROOT", tmp_path)
    path = tmp_path / "state" / ".handoff.json"
    path.parent.mkdir()
    path.write_text('{"schema_version":1}')
    with pytest.raises(ValueError, match="invalid handoff manifest: missing sealed_at"):
        handoff.open_run_message()


def _fake_local_home(tmp_path: Path, monkeypatch) -> Path:
    home = tmp_path / "fake-home"
    local = home / ".artha-local"
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("USERPROFILE", str(home))
    monkeypatch.setenv("ARTHA_LOCAL_DIR", str(local))
    return local


def _acceptance_file(root: Path, local: Path) -> Path:
    identity = hashlib.sha256(str(root.resolve()).encode("utf-8")).hexdigest()[:16]
    return local / "light-handoff" / f"{identity}.json"


def _progress_file(root: Path, local: Path) -> Path:
    return _acceptance_file(root, local).with_suffix(".progress.json")


def _forbid_writes(monkeypatch) -> None:
    from lib import local_paths

    monkeypatch.setattr(
        Path,
        "mkdir",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(AssertionError("directory creation attempted")),
    )
    original_local_dir = handoff.local_dir
    monkeypatch.setattr(
        handoff,
        "local_dir",
        lambda *, create=True: (
            original_local_dir(create=False)
            if not create
            else (_ for _ in ()).throw(AssertionError("machine-local directory creation attempted"))
        ),
    )
    monkeypatch.setattr(
        local_paths,
        "_validate_private_directory",
        lambda path, *, create: (
            None
            if not create and os.path.lexists(path)
            else (_ for _ in ()).throw(FileNotFoundError(path))
        ),
        raising=False,
    )
    monkeypatch.setattr(
        handoff,
        "_atomic_json",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(AssertionError("JSON write attempted")),
    )


def _accept_pending_manifest(root: Path, local: Path, *, pending: str, host: str) -> None:
    manifest = root / "state" / ".handoff.json"
    payload = json.loads(manifest.read_text(encoding="utf-8"))
    payload["seal_origin"] = "automatic"
    payload["host"] = host
    payload["pending_run"] = pending
    manifest.write_text(json.dumps(payload), encoding="utf-8")
    acceptance = _acceptance_file(root, local)
    acceptance.parent.mkdir(parents=True, exist_ok=True)
    acceptance.write_text(
        json.dumps(
            {
                "schema_version": 1,
                "manifest_revision": hashlib.sha256(manifest.read_bytes()).hexdigest(),
                "accepted_at": NOW.isoformat(timespec="seconds"),
                "host": host,
                "seal_origin": "automatic",
                "pending_run": pending,
            }
        ),
        encoding="utf-8",
    )
    _progress_file(root, local).write_text(
        json.dumps(
            {
                "schema_version": 1,
                "pending_run": pending,
                "host": host,
                "manifest_revision": hashlib.sha256(manifest.read_bytes()).hexdigest(),
            }
        ),
        encoding="utf-8",
    )


def test_t01_passive_only_verify_creates_nothing(tmp_path, monkeypatch):
    root = tmp_path / "workspace"
    local = _fake_local_home(tmp_path, monkeypatch)
    _matching_manifest(root)
    _forbid_writes(monkeypatch)

    result = handoff.verify(root, targets=(), now=NOW, passive=True)

    assert result.status == "unverified"
    assert "unknown" in result.message.lower()
    assert not local.exists()


def test_t01_record_false_only_verify_creates_nothing(tmp_path, monkeypatch):
    root = tmp_path / "workspace"
    local = _fake_local_home(tmp_path, monkeypatch)
    targets = _targets(root)
    _matching_manifest(root, targets)
    _forbid_writes(monkeypatch)

    result = handoff.verify(root, targets=targets, now=NOW, record=False)

    assert result.status == "unverified"
    assert "unknown" in result.message.lower()
    assert not local.exists()


@pytest.mark.parametrize("failure", [
    "belongs to another owner",
    "owner-private DACL permissions are broader or malformed",
    "reparse points are not permitted",
])
def test_t01_noncreating_verify_rejects_an_unsafe_local_root(
    tmp_path, monkeypatch, failure
):
    from lib import local_paths

    root = tmp_path / "workspace"
    local = _fake_local_home(tmp_path, monkeypatch)
    local.mkdir(parents=True)
    targets = _targets(root)
    _matching_manifest(root, targets)
    manifest = root / "state" / ".handoff.json"
    acceptance = _acceptance_file(root, local)
    acceptance.parent.mkdir(parents=True)
    acceptance.write_text(
        json.dumps({"manifest_revision": hashlib.sha256(manifest.read_bytes()).hexdigest()}),
        encoding="utf-8",
    )
    calls = []

    def refuse(path, *, create):
        calls.append((path, create))
        raise ValueError(failure)

    monkeypatch.setattr(
        local_paths, "_validate_private_directory", refuse, raising=False
    )

    result = handoff.verify(root, targets=targets, now=NOW, record=False)

    assert result.status == "refused"
    assert "unsafe" in result.message.lower()
    assert calls == [(local, False)]


def test_t01_noncreating_verify_reads_safe_acceptance_without_writing(tmp_path, monkeypatch):
    from lib import local_paths

    root = tmp_path / "workspace"
    local = _fake_local_home(tmp_path, monkeypatch)
    targets = _targets(root)
    _matching_manifest(root, targets)
    manifest = root / "state" / ".handoff.json"
    acceptance = _acceptance_file(root, local)
    acceptance.parent.mkdir(parents=True)
    acceptance.write_text(
        json.dumps({"manifest_revision": hashlib.sha256(manifest.read_bytes()).hexdigest()}),
        encoding="utf-8",
    )
    calls = []
    _forbid_writes(monkeypatch)
    monkeypatch.setattr(
        local_paths,
        "_validate_private_directory",
        lambda path, *, create: calls.append((path, create)),
    )

    result = handoff.verify(root, targets=targets, now=NOW, passive=True)

    assert result.status == "verified"
    assert calls == [(local, False)]


@pytest.mark.parametrize("create", [False, True])
def test_non_windows_private_directory_validation_accepts_real_directory(
    tmp_path, monkeypatch, create
):
    local = tmp_path / "local"
    if not create:
        local.mkdir()
    monkeypatch.setattr(local_paths.sys, "platform", "linux")

    local_paths._validate_private_directory(local, create=create)

    assert local.is_dir()


def test_non_windows_private_directory_validation_rejects_file(tmp_path, monkeypatch):
    local = tmp_path / "local"
    local.write_text("not a directory", encoding="utf-8")
    monkeypatch.setattr(local_paths.sys, "platform", "linux")

    with pytest.raises(ValueError, match="unsafe or unavailable"):
        local_paths._validate_private_directory(local, create=False)


def test_non_windows_private_directory_validation_wraps_lstat_error(
    tmp_path, monkeypatch
):
    monkeypatch.setattr(local_paths.sys, "platform", "linux")
    monkeypatch.setattr(
        local_paths.os,
        "lstat",
        lambda _path: (_ for _ in ()).throw(OSError("denied")),
    )

    with pytest.raises(ValueError, match="unsafe or unavailable"):
        local_paths._validate_private_directory(tmp_path / "local", create=False)


def test_t01_write_guard_denies_unsafe_local_acceptance(tmp_path, monkeypatch):
    from lib import local_paths
    import tool_guard

    root = tmp_path / "workspace"
    local = tmp_path / "local"
    (local / "light-handoff").mkdir(parents=True)
    targets = _targets(root)
    _matching_manifest(root, targets)
    monkeypatch.setenv("ARTHA_LOCAL_DIR", str(local))
    monkeypatch.setattr(tool_guard, "_workspace_root", lambda: root)
    monkeypatch.setattr(tool_guard, "_light_mode_enabled", lambda _root: True)
    monkeypatch.setattr("lib.state_targets.is_light_markdown_target", lambda *_args: True)
    monkeypatch.setattr("lib.sync_conflicts.find_conflicts", lambda *_args, **_kwargs: [])
    monkeypatch.setattr(handoff, "_targets", lambda _root, _targets: targets)
    monkeypatch.setattr(
        local_paths,
        "_validate_private_directory",
        lambda *_args, **_kwargs: (
            _ for _ in ()
        ).throw(ValueError("reparse points are not permitted")),
    )
    monkeypatch.setattr(
        handoff,
        "auto_seal",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(
            AssertionError("unsafe root must not be taken over")
        ),
    )

    reason = tool_guard._conflict_write_reason(["state/goals.md"])

    assert reason and "unsafe" in reason.lower()


def test_t01_write_guard_denies_an_access_denied_local_root_without_takeover(
    tmp_path, monkeypatch
):
    from lib import local_paths
    import tool_guard

    root = tmp_path / "workspace"
    local = tmp_path / "local"
    local.mkdir()
    targets = _targets(root)
    _matching_manifest(root, targets)
    monkeypatch.setenv("ARTHA_LOCAL_DIR", str(local))
    monkeypatch.setattr(tool_guard, "_workspace_root", lambda: root)
    monkeypatch.setattr(tool_guard, "_light_mode_enabled", lambda _root: True)
    monkeypatch.setattr("lib.state_targets.is_light_markdown_target", lambda *_args: True)
    monkeypatch.setattr("lib.sync_conflicts.find_conflicts", lambda *_args, **_kwargs: [])
    monkeypatch.setattr(handoff, "_targets", lambda _root, _targets: targets)
    calls = []

    def deny(_path, *, create):
        calls.append(create)
        raise PermissionError("denied")

    monkeypatch.setattr(
        local_paths,
        "_validate_private_directory",
        deny,
    )
    monkeypatch.setattr(
        handoff,
        "auto_seal",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(
            AssertionError("access-denied root must not be taken over")
        ),
    )

    reason = tool_guard._conflict_write_reason(["state/goals.md"])

    assert reason and "unsafe" in reason.lower()
    assert calls == [False]


def test_t01_passive_verify_rejects_an_existing_directory_without_acceptance(tmp_path, monkeypatch):
    root = tmp_path / "workspace"
    local = _fake_local_home(tmp_path, monkeypatch)
    (local / "light-handoff").mkdir(parents=True)
    targets = _targets(root)
    _matching_manifest(root, targets)
    _forbid_writes(monkeypatch)

    result = handoff.verify(root, targets=targets, now=NOW, passive=True)

    assert result.status == "unverified"
    assert "unknown" in result.message.lower()
    assert list(local.rglob("*")) == [local / "light-handoff"]


def test_t01_passive_verify_accepts_only_a_current_acceptance_record(tmp_path, monkeypatch):
    root = tmp_path / "workspace"
    local = _fake_local_home(tmp_path, monkeypatch)
    targets = _targets(root)
    _matching_manifest(root, targets)
    manifest = root / "state" / ".handoff.json"
    acceptance = _acceptance_file(root, local)
    acceptance.parent.mkdir(parents=True)
    acceptance.write_text(
        json.dumps({"manifest_revision": hashlib.sha256(manifest.read_bytes()).hexdigest()}),
        encoding="utf-8",
    )
    _forbid_writes(monkeypatch)

    result = handoff.verify(root, targets=targets, now=NOW, passive=True)

    assert result.status == "verified"
    assert list(local.rglob("*.json")) == [acceptance]


def test_t01_passive_verify_reports_stale_acceptance_as_unknown(tmp_path, monkeypatch):
    root = tmp_path / "workspace"
    local = _fake_local_home(tmp_path, monkeypatch)
    targets = _targets(root)
    _matching_manifest(root, targets)
    acceptance = _acceptance_file(root, local)
    acceptance.parent.mkdir(parents=True)
    acceptance.write_text(json.dumps({"manifest_revision": "stale"}), encoding="utf-8")
    _forbid_writes(monkeypatch)

    result = handoff.verify(root, targets=targets, now=NOW, passive=True)

    assert result.status == "unverified"
    assert "unknown" in result.message.lower()


def test_t01_passive_verify_reports_invalid_acceptance_as_unknown(tmp_path, monkeypatch):
    root = tmp_path / "workspace"
    local = _fake_local_home(tmp_path, monkeypatch)
    targets = _targets(root)
    _matching_manifest(root, targets)
    acceptance = _acceptance_file(root, local)
    acceptance.parent.mkdir(parents=True)
    acceptance.write_text("[]", encoding="utf-8")
    _forbid_writes(monkeypatch)

    result = handoff.verify(root, targets=targets, now=NOW, passive=True)

    assert result.status == "unverified"
    assert "unknown" in result.message.lower()


def test_t01_passive_verify_reports_unreadable_acceptance_as_unknown(tmp_path, monkeypatch):
    root = tmp_path / "workspace"
    local = _fake_local_home(tmp_path, monkeypatch)
    targets = _targets(root)
    _matching_manifest(root, targets)
    acceptance_dir = local / "light-handoff"
    acceptance_dir.mkdir(parents=True)
    (acceptance_dir / "accepted.json").write_text("unreadable", encoding="utf-8")
    _forbid_writes(monkeypatch)
    read_text = Path.read_text
    monkeypatch.setattr(
        Path,
        "read_text",
        lambda path, *args, **kwargs: (
            (_ for _ in ()).throw(PermissionError("denied"))
            if path.parent == acceptance_dir else read_text(path, *args, **kwargs)
        ),
    )

    result = handoff.verify(root, targets=targets, now=NOW, passive=True)

    assert result.status == "unverified"
    assert "unknown" in result.message.lower()


def test_t10_active_verify_records_a_matching_tracked_file(tmp_path, monkeypatch):
    root = tmp_path / "workspace"
    local = _fake_local_home(tmp_path, monkeypatch)
    targets = _targets(root)
    _matching_manifest(root, targets)
    manifest = root / "state" / ".handoff.json"
    revision = hashlib.sha256(manifest.read_bytes()).hexdigest()

    result = handoff.verify(root, targets=targets, now=NOW)

    assert result.status == "verified"
    assert "as far as this laptop can see" in result.message
    acceptance = json.loads(next((local / "light-handoff").glob("*.json")).read_text())
    assert acceptance["manifest_revision"] == revision


def test_active_verify_refuses_manifest_replaced_during_acceptance(
    tmp_path, monkeypatch
):
    root = tmp_path / "workspace"
    _fake_local_home(tmp_path, monkeypatch)
    targets = _targets(root)
    _matching_manifest(root, targets)
    manifest = root / "state" / ".handoff.json"
    original = manifest.read_bytes()
    changed = original.replace(b"TEST-HANDOFF-A", b"synthetic-host-b")
    reads = 0
    read_bytes = Path.read_bytes

    def replacement(path):
        nonlocal reads
        if path == manifest:
            reads += 1
            if reads == 2:
                return changed
        return read_bytes(path)

    monkeypatch.setattr(Path, "read_bytes", replacement)

    result = handoff.verify(root, targets=targets, now=NOW)

    assert result.status == "unverified"
    assert "changed while" in result.message


def test_seal_then_verify_matches_as_far_as_this_laptop_can_see(tmp_path):
    targets = _targets(tmp_path)
    result = handoff.seal(
        tmp_path,
        targets=targets,
        owner_confirmed_sync=True,
        now=NOW,
        hostname="TEST-HANDOFF-A",
    )
    assert result.status == "sealed"

    verified = handoff.verify(tmp_path, targets=targets, now=NOW)
    assert verified.status == "verified"
    assert verified.changed == ()
    assert "as far as this laptop can see" in verified.message
    manifest = json.loads((tmp_path / "state" / ".handoff.json").read_text())
    assert manifest["seal_origin"] == "owner_terminal"


def test_seal_refuses_without_owner_confirmation(tmp_path):
    targets = _targets(tmp_path)
    result = handoff.seal(
        tmp_path,
        targets=targets,
        owner_confirmed_sync=False,
        now=NOW,
        hostname="TEST-HANDOFF-A",
    )
    assert result.status == "unverified"
    assert not (tmp_path / "state" / ".handoff.json").exists()


def test_verify_detects_changed_missing_and_stale_manifest(tmp_path):
    targets = _targets(tmp_path)
    handoff.seal(
        tmp_path,
        targets=targets,
        owner_confirmed_sync=True,
        now=NOW,
        hostname="TEST-HANDOFF-A",
    )
    targets[0].write_text("changed", encoding="utf-8")
    targets[1].unlink()

    result = handoff.verify(tmp_path, targets=targets, now=NOW)
    assert result.status == "unverified"
    assert "state/goals.md" in result.changed
    assert "state/finance.md.age" in result.missing

    manifest = json.loads((tmp_path / "state" / ".handoff.json").read_text())
    manifest["sealed_at"] = "2026-11-10T00:00:00+00:00"
    (tmp_path / "state" / ".handoff.json").write_text(json.dumps(manifest))
    stale = handoff.verify(tmp_path, targets=targets, now=NOW)
    assert stale.status == "unverified"
    assert "stale" in stale.message.lower()


def test_accepted_handoff_remains_active_for_local_changes(tmp_path):
    targets = _targets(tmp_path)
    handoff.seal(
        tmp_path,
        targets=targets,
        owner_confirmed_sync=True,
        now=NOW,
        hostname="TEST-HANDOFF-A",
    )
    assert handoff.verify(tmp_path, targets=targets, now=NOW).status == "verified"
    targets[0].write_text("local change", encoding="utf-8")
    result = handoff.verify(tmp_path, targets=targets, now=NOW)
    assert result.status == "verified"
    assert "active" in result.message


def test_seal_refuses_visible_conflict_copy(tmp_path):
    targets = _targets(tmp_path)
    (tmp_path / "state" / "goals-TEST-HANDOFF-A.md").write_text("conflict")
    result = handoff.seal(
        tmp_path,
        targets=targets,
        owner_confirmed_sync=True,
        now=NOW,
        hostname="TEST-HANDOFF-A",
    )
    assert result.status == "refused"
    assert "conflict" in result.message.lower()


def test_seal_and_clear_commands_need_an_owner_terminal(tmp_path, capsys, monkeypatch):
    import importlib.util
    import sys

    def _script(name):
        # Other tests put scripts/lib first on sys.path, where a same-named library module would win.
        if name == "state_restore":
            spec = importlib.util.spec_from_file_location(
                f"_script_{name}", Path(handoff.__file__).resolve().parent / "state_restore.py"
            )
        else:
            assert name == "write_refusals"
            spec = importlib.util.spec_from_file_location(
                f"_script_{name}", Path(handoff.__file__).resolve().parent / "write_refusals.py"
            )
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        return module

    state_restore = _script("state_restore")
    write_refusals = _script("write_refusals")

    monkeypatch.setattr(sys.stdin, "isatty", lambda: False, raising=False)
    assert handoff.main(["seal", "--owner-confirmed", "--root", str(tmp_path)]) == 20
    assert not (tmp_path / "state" / ".handoff.json").exists()
    assert write_refusals.main(["clear"]) == 20
    assert state_restore.main(["apply", "state/goals.md", "x"]) == 20
    assert "owner terminal" in capsys.readouterr().err


def test_a_weekend_old_manifest_still_verifies_when_the_files_match(tmp_path):
    targets = _targets(tmp_path)
    handoff.seal(tmp_path, targets=targets, owner_confirmed_sync=True, now=NOW, hostname="TEST-HANDOFF-A")
    monday = datetime(2026, 11, 22, 20, 0, tzinfo=timezone.utc)  # three days later
    assert handoff.verify(tmp_path, targets=targets, now=monday).status == "verified"


def test_verify_without_record_does_not_write_the_local_acceptance(tmp_path, monkeypatch):
    from lib.local_paths import local_dir

    monkeypatch.setenv("ARTHA_LOCAL_DIR", str(tmp_path / "local"))

    targets = _targets(tmp_path)
    handoff.seal(tmp_path, targets=targets, owner_confirmed_sync=True, now=NOW, hostname="TEST-HANDOFF-A")
    assert handoff.verify(tmp_path, targets=targets, now=NOW, record=False).status == "verified"
    assert not list((local_dir() / "light-handoff").glob("*.json"))


def test_seal_refuses_while_write_refusals_are_uninspected(tmp_path, monkeypatch):
    from lib import write_refusals

    targets = _targets(tmp_path)
    monkeypatch.setattr(write_refusals, "list_refusals", lambda **_k: {"state/goals.md": {"reason": "stale"}})
    result = handoff.seal(tmp_path, targets=targets, owner_confirmed_sync=True, now=NOW, hostname="TEST-HANDOFF-A")
    assert result.status == "refused" and "refusal" in result.message
    assert not (tmp_path / "state" / ".handoff.json").exists()


def _auto(tmp_path, targets, monkeypatch, **kwargs):
    monkeypatch.setenv("ARTHA_LOCAL_DIR", str(tmp_path / "local"))
    return handoff.auto_seal(tmp_path, targets=targets, now=NOW, hostname="TEST-HANDOFF-A", **kwargs)


def _owner(tmp_path, targets, monkeypatch):
    monkeypatch.setenv("ARTHA_LOCAL_DIR", str(tmp_path / "local"))
    return handoff.seal(tmp_path, targets=targets, owner_confirmed_sync=True,
                        now=NOW, hostname="TEST-HANDOFF-A")


def test_foreign_verify_requires_explicit_host_bound_takeover(tmp_path, monkeypatch):
    targets = _targets(tmp_path)
    manifest = tmp_path / "state" / ".handoff.json"
    local_a = tmp_path / "local-a"
    local_b = tmp_path / "local-b"
    monkeypatch.setenv("ARTHA_LOCAL_DIR", str(local_a))
    assert handoff.seal(tmp_path, targets=targets, owner_confirmed_sync=True,
                        now=NOW, hostname="TEST-HANDOFF-A").status == "sealed"
    assert handoff.verify(tmp_path, targets=targets, now=NOW,
                          hostname="TEST-HANDOFF-A").status == "verified"
    previous = manifest.read_bytes()
    monkeypatch.setenv("ARTHA_LOCAL_DIR", str(local_b))
    result = handoff.verify(tmp_path, targets=targets, now=NOW, hostname="synthetic-host-b")
    assert result.status == "unverified" and "seal --owner-confirmed" in result.message
    assert manifest.read_bytes() == previous
    assert handoff.auto_seal(tmp_path, targets=targets, now=NOW, hostname="synthetic-host-b").status == "sealed"
    assert manifest.read_bytes() != previous
    assert handoff.seal(tmp_path, targets=targets, owner_confirmed_sync=True, now=NOW,
                        hostname="synthetic-host-b").status == "sealed"
    assert manifest.read_bytes() != previous
    assert json.loads(manifest.read_bytes())["host"] == "synthetic-host-b"
    assert handoff.verify(tmp_path, targets=targets, now=NOW, hostname="synthetic-host-b").status == "verified"
    assert handoff.verify(tmp_path, targets=targets, now=NOW, passive=True,
                          hostname="synthetic-host-b").status == "verified"
    monkeypatch.setenv("ARTHA_LOCAL_DIR", str(local_a))
    previous_host = handoff.verify(tmp_path, targets=targets, now=NOW, passive=True,
                                   hostname="TEST-HANDOFF-A")
    assert previous_host.status == "unverified"
    assert "takeover" in previous_host.message.lower()
    assert "synthetic-host-b" in previous_host.message
    assert previous_host.permission is False


def test_foreign_verify_refuses_uninspected_takeover(tmp_path, monkeypatch):
    from lib.write_refusals import record_refusal

    targets = _targets(tmp_path)
    monkeypatch.setenv("ARTHA_LOCAL_DIR", str(tmp_path / "local-a"))
    assert handoff.seal(tmp_path, targets=targets, owner_confirmed_sync=True,
                        now=NOW, hostname="TEST-HANDOFF-A").status == "sealed"
    before = (tmp_path / "state" / ".handoff.json").read_bytes()
    monkeypatch.setenv("ARTHA_LOCAL_DIR", str(tmp_path / "local-b"))
    record_refusal(tmp_path / "state" / "other.md", "synthetic prior refusal")
    result = handoff.seal(tmp_path, targets=targets, owner_confirmed_sync=True, now=NOW,
                          hostname="synthetic-host-b")
    assert result.status == "refused" and "uninspected" in result.message
    assert (tmp_path / "state" / ".handoff.json").read_bytes() == before


def test_foreign_verify_refuses_when_takeover_acceptance_disappears(tmp_path, monkeypatch):
    targets = _targets(tmp_path)
    monkeypatch.setenv("ARTHA_LOCAL_DIR", str(tmp_path / "local-a"))
    assert handoff.seal(tmp_path, targets=targets, owner_confirmed_sync=True,
                        now=NOW, hostname="TEST-HANDOFF-A").status == "sealed"
    monkeypatch.setenv("ARTHA_LOCAL_DIR", str(tmp_path / "local-b"))
    real_atomic = handoff._atomic_json

    def fail_acceptance(path, payload, **kwargs):
        if path.parent.name == "light-handoff":
            raise OSError("synthetic acceptance loss")
        return real_atomic(path, payload, **kwargs)

    monkeypatch.setattr(handoff, "_atomic_json", fail_acceptance)
    assert handoff.seal(tmp_path, targets=targets, owner_confirmed_sync=True, now=NOW,
                        hostname="synthetic-host-b").status == "sealed"
    result = handoff.verify(tmp_path, targets=targets, now=NOW, hostname="synthetic-host-b")
    assert result.status == "unverified" and "could not be recorded" in result.message


@pytest.mark.parametrize("host", [None, "", " ", 3])
def test_hostless_manifest_cannot_be_verified_or_accepted(tmp_path, monkeypatch, host):
    targets = _targets(tmp_path)
    _matching_manifest(tmp_path, targets)
    manifest = tmp_path / "state" / ".handoff.json"
    payload = json.loads(manifest.read_bytes())
    if host is None:
        payload.pop("host")
    else:
        payload["host"] = host
    manifest.write_text(json.dumps(payload), encoding="utf-8")
    monkeypatch.setenv("ARTHA_LOCAL_DIR", str(tmp_path / "local"))
    for record in (False, True):
        result = handoff.verify(tmp_path, targets=targets, now=NOW, record=record)
        assert result.status == "refused" and "host binding" in result.message
    assert handoff.auto_seal(tmp_path, targets=targets, now=NOW).status == "refused"
    assert not list((tmp_path / "local" / "light-handoff").glob("*.json"))


def test_automatic_path_requires_host_binding(tmp_path, monkeypatch):
    targets = _targets(tmp_path)
    monkeypatch.setenv("ARTHA_LOCAL_DIR", str(tmp_path / "local"))
    result = handoff.auto_seal(tmp_path, targets=targets, now=NOW, hostname="TEST-HANDOFF-A")
    assert result.status == "sealed" and json.loads((tmp_path / "state" / ".handoff.json").read_text())["host"] == "TEST-HANDOFF-A"
    assert handoff.seal(tmp_path, targets=targets, owner_confirmed_sync=True, now=NOW,
                        hostname="").status == "refused"
    assert (tmp_path / "state" / ".handoff.json").exists()


def test_acceptance_rejects_foreign_host_binding(tmp_path):
    with pytest.raises(handoff.HandoffHostBindingError, match="does not match"):
        handoff._acceptance_payload(b"manifest", {"host": "synthetic-host-b"}, NOW,
                                     hostname="TEST-HANDOFF-A")


@pytest.mark.parametrize("progress", ["missing", "unreadable", "mismatched"])
def test_auto_seal_refuses_pending_without_matching_private_progress(tmp_path, monkeypatch, progress):
    targets = _targets(tmp_path)
    local = _fake_local_home(tmp_path, monkeypatch)
    assert handoff.seal(tmp_path, targets=targets, owner_confirmed_sync=True, now=NOW,
                        hostname="TEST-HANDOFF-A").status == "sealed"
    manifest = tmp_path / "state" / ".handoff.json"
    payload = json.loads(manifest.read_bytes())
    payload["pending_run"] = "pending-run"
    manifest.write_text(json.dumps(payload))
    before = manifest.read_bytes()
    progress_path = _progress_file(tmp_path, local)
    if progress != "missing":
        progress_path.parent.mkdir(parents=True, exist_ok=True)
        progress_path.write_text("{broken" if progress == "unreadable" else json.dumps({
            "schema_version": 1, "pending_run": "other-run", "manifest_revision": "other",
            "host": "TEST-HANDOFF-A",
        }))
    result = handoff.auto_seal(tmp_path, targets=targets, now=NOW, hostname="TEST-HANDOFF-A")
    assert result.status == "refused" and manifest.read_bytes() == before


def test_explicit_seal_refuses_hostless_existing_manifest(tmp_path):
    targets = _targets(tmp_path)
    _matching_manifest(tmp_path, targets)
    manifest = tmp_path / "state" / ".handoff.json"
    payload = json.loads(manifest.read_bytes())
    payload.pop("host")
    manifest.write_text(json.dumps(payload))
    result = handoff.seal(tmp_path, targets=targets, owner_confirmed_sync=True,
                          now=NOW, hostname="TEST-HANDOFF-A")
    assert result.status == "refused" and "host binding" in result.message


def test_missing_manifest_with_accepted_pending_blocks_auto(tmp_path, monkeypatch):
    targets = _targets(tmp_path)
    local = _fake_local_home(tmp_path, monkeypatch)
    handoff.local_dir()
    _matching_manifest(tmp_path, targets)
    manifest = tmp_path / "state" / ".handoff.json"
    _accept_pending_manifest(tmp_path, local, pending="pending-run", host="TEST-HANDOFF-A")
    manifest.unlink()
    result = handoff.auto_seal(tmp_path, targets=targets, now=NOW, hostname="TEST-HANDOFF-A")
    assert result.status == "refused" and "pending" in result.message


def test_auto_seal_refuses_passive_mode(tmp_path, monkeypatch):
    targets = _targets(tmp_path)
    monkeypatch.setenv("ARTHA_PREFLIGHT_READ_ONLY", "1")
    result = handoff.auto_seal(tmp_path, targets=targets, now=NOW, hostname="TEST-HANDOFF-A")
    assert result.status == "refused" and "read-only" in result.message


def test_auto_seal_refuses_prior_foreign_generation(tmp_path, monkeypatch):
    targets = _targets(tmp_path)
    local_a, local_b = tmp_path / "local-a", tmp_path / "local-b"
    monkeypatch.setenv("ARTHA_LOCAL_DIR", str(local_a))
    assert handoff.seal(tmp_path, targets=targets, owner_confirmed_sync=True, now=NOW,
                        hostname="TEST-HANDOFF-A").status == "sealed"
    assert handoff.verify(tmp_path, targets=targets, now=NOW, hostname="TEST-HANDOFF-A").status == "verified"
    monkeypatch.setenv("ARTHA_LOCAL_DIR", str(local_b))
    assert handoff.auto_seal(tmp_path, targets=targets, now=NOW, hostname="synthetic-host-b").status == "sealed"
    monkeypatch.setenv("ARTHA_LOCAL_DIR", str(local_a))
    result = handoff.auto_seal(tmp_path, targets=targets, now=NOW, hostname="TEST-HANDOFF-A")
    assert result.status == "refused" and "takeover" in result.message


@pytest.mark.parametrize("published", [False, True])
def test_auto_seal_refuses_unverified_post_seal_generation(tmp_path, monkeypatch, published):
    targets = _targets(tmp_path)
    manifest = tmp_path / "state" / ".handoff.json"

    def seal_without_verified_generation(*args, **kwargs):
        if published:
            manifest.write_text('{"host":"TEST-HANDOFF-A"}')
        return handoff.HandoffResult("sealed", "synthetic", manifest_revision="wrong")

    monkeypatch.setattr(handoff, "seal", seal_without_verified_generation)
    result = _auto(tmp_path, targets, monkeypatch)
    assert result.status == "refused"


def test_auto_seal_preserves_refused_verification_on_bound_manifest(tmp_path, monkeypatch):
    targets = _targets(tmp_path)
    assert handoff.seal(tmp_path, targets=targets, owner_confirmed_sync=True, now=NOW,
                        hostname="TEST-HANDOFF-A").status == "sealed"
    monkeypatch.setattr(handoff, "verify", lambda *_args, **_kwargs:
                        handoff.HandoffResult("refused", "synthetic verification refusal"))
    result = _auto(tmp_path, targets, monkeypatch)
    assert result.status == "refused" and "verification refusal" in result.message


def test_auto_seal_refuses_unreadable_pinned_manifest(tmp_path, monkeypatch):
    targets = _targets(tmp_path)
    assert handoff.seal(tmp_path, targets=targets, owner_confirmed_sync=True, now=NOW,
                        hostname="TEST-HANDOFF-A").status == "sealed"
    manifest = tmp_path / "state" / ".handoff.json"
    original = Path.read_bytes
    reads = 0

    def unreadable(path):
        nonlocal reads
        if path == manifest:
            reads += 1
            if reads == 2:
                raise OSError("synthetic unreadable")
        return original(path)

    monkeypatch.setattr(Path, "read_bytes", unreadable)
    monkeypatch.setattr(handoff, "verify", lambda *_args, **_kwargs:
                        handoff.HandoffResult("unverified", "synthetic"))
    result = _auto(tmp_path, targets, monkeypatch)
    assert result.status == "refused" and "could not be pinned" in result.message


def test_auto_seal_refuses_unreadable_local_evidence(tmp_path, monkeypatch):
    targets = _targets(tmp_path)
    assert handoff.seal(tmp_path, targets=targets, owner_confirmed_sync=True, now=NOW,
                        hostname="TEST-HANDOFF-A").status == "sealed"
    monkeypatch.setattr(handoff, "verify", lambda *_args, **_kwargs:
                        handoff.HandoffResult("unverified", "synthetic"))
    monkeypatch.setattr(handoff, "_read_acceptance", lambda *_args, **_kwargs:
                        handoff.AcceptanceEvidence("unreadable", message="synthetic evidence"))
    result = _auto(tmp_path, targets, monkeypatch)
    assert result.status == "refused" and "synthetic evidence" in result.message


def test_owner_command_refuses_when_seal_acceptance_is_not_verified(tmp_path, monkeypatch):
    targets = _targets(tmp_path)
    monkeypatch.setattr(handoff, "_targets", lambda root, selected: targets)
    monkeypatch.setattr(handoff, "require_owner_terminal", lambda command: True)
    monkeypatch.setattr(handoff, "verify", lambda *_args, **_kwargs:
                        handoff.HandoffResult("unverified", "synthetic acceptance unavailable"))
    assert handoff.main(["seal", "--root", str(tmp_path), "--owner-confirmed"]) == 20


def test_auto_seal_creates_initial_manifest_with_host_binding(tmp_path, monkeypatch):
    targets = _targets(tmp_path)
    assert _auto(tmp_path, targets, monkeypatch).status == "sealed"
    assert json.loads((tmp_path / "state" / ".handoff.json").read_text())["seal_origin"] == "automatic"
    assert _owner(tmp_path, targets, monkeypatch).status == "sealed"
    assert handoff.verify(tmp_path, targets=targets, now=NOW).status == "verified"
    targets[0].write_text("later local edit", encoding="utf-8")
    # The sealing laptop accepted its own manifest, so its later edits are not a mismatch.
    assert handoff.verify(tmp_path, targets=targets, now=NOW, record=False).status == "verified"
    manifest = json.loads((tmp_path / "state" / ".handoff.json").read_text())
    assert manifest["seal_origin"] == "owner_terminal"


def test_auto_seal_is_quiet_when_nothing_changed(tmp_path, monkeypatch):
    targets = _targets(tmp_path)
    assert _owner(tmp_path, targets, monkeypatch).status == "sealed"
    before = (tmp_path / "state" / ".handoff.json").read_bytes()
    result = _auto(tmp_path, targets, monkeypatch)
    assert result.status == "skipped"
    assert (tmp_path / "state" / ".handoff.json").read_bytes() == before


def test_auto_seal_holds_when_private_progress_is_unreadable(
    tmp_path, monkeypatch
):
    local = tmp_path / "local"
    targets = _targets(tmp_path)
    assert _owner(tmp_path, targets, monkeypatch).status == "sealed"
    assert handoff.verify(tmp_path, targets=targets, now=NOW).status == "verified"
    progress = _progress_file(tmp_path, local)
    progress.parent.mkdir(parents=True, exist_ok=True)
    progress.write_text("{broken", encoding="utf-8")
    before = (tmp_path / "state" / ".handoff.json").read_bytes()

    result = _auto(tmp_path, targets, monkeypatch)

    assert result.status == "refused"
    assert "private progress" in result.message.lower()
    assert (tmp_path / "state" / ".handoff.json").read_bytes() == before


def test_auto_seal_exact_match_with_fresh_local_root_reseals_foreign_manifest(
    tmp_path, monkeypatch
):
    targets = _targets(tmp_path)
    handoff.seal(
        tmp_path,
        targets=targets,
        owner_confirmed_sync=True,
        now=NOW,
        hostname="synthetic-host-b",
    )
    manifest = tmp_path / "state" / ".handoff.json"
    before = manifest.read_bytes()

    result = _auto(tmp_path, targets, monkeypatch)

    assert result.status == "sealed" and manifest.read_bytes() != before
    assert json.loads(manifest.read_bytes())["host"] == "TEST-HANDOFF-A"


def test_auto_seal_preserves_a_refused_verification(tmp_path, monkeypatch):
    monkeypatch.setattr(
        handoff,
        "verify",
        lambda *_args, **_kwargs: handoff.HandoffResult("refused", "unsafe local root"),
    )
    targets = _targets(tmp_path)
    (tmp_path / "state" / ".handoff.json").write_text("{}\n", encoding="utf-8")

    result = _auto(tmp_path, targets, monkeypatch)

    assert result.status == "refused"
    assert "unsafe" in result.message


def test_auto_seal_refuses_invalid_manifest_without_local_acceptance(
    tmp_path, monkeypatch
):
    monkeypatch.setattr(
        handoff,
        "verify",
        lambda *_args, **_kwargs: handoff.HandoffResult(
            "unverified",
            "handoff acceptance is unknown because this laptop's machine-local directory is missing",
        ),
    )
    targets = _targets(tmp_path)
    (tmp_path / "state" / ".handoff.json").write_text("{invalid", encoding="utf-8")

    result = _auto(tmp_path, targets, monkeypatch)

    assert result.status == "refused"
    assert (tmp_path / "state" / ".handoff.json").read_text() == "{invalid"


def test_auto_seal_records_refused_exact_match_when_acceptance_write_fails(
    tmp_path, monkeypatch
):
    targets = _targets(tmp_path)
    handoff.seal(
        tmp_path,
        targets=targets,
        owner_confirmed_sync=True,
        now=NOW,
        hostname="TEST-HANDOFF-A",
    )
    monkeypatch.setenv("ARTHA_LOCAL_DIR", str(tmp_path / "local"))
    atomic_json = handoff._atomic_json

    def fail_acceptance(path, payload, **kwargs):
        if path.parent.name == "light-handoff":
            raise OSError("denied")
        return atomic_json(path, payload, **kwargs)

    monkeypatch.setattr(handoff, "_atomic_json", fail_acceptance)

    result = handoff.auto_seal(
        tmp_path,
        targets=targets,
        now=NOW,
        hostname="TEST-HANDOFF-A",
    )

    assert result.status == "refused"
    assert "could not be recorded" in result.message


def test_auto_seal_does_not_accept_a_manifest_replaced_after_comparison(
    tmp_path, monkeypatch
):
    monkeypatch.setenv("ARTHA_LOCAL_DIR", str(tmp_path / "local"))
    targets = _targets(tmp_path)
    handoff.seal(
        tmp_path,
        targets=targets,
        owner_confirmed_sync=True,
        now=NOW,
        hostname="TEST-HANDOFF-A",
    )
    manifest = tmp_path / "state" / ".handoff.json"
    compared = manifest.read_bytes()
    replacement = json.loads(compared)
    replacement["host"] = "synthetic-host-c"
    unverified = json.dumps(replacement).encode()
    reads = 0
    read_bytes = Path.read_bytes

    def replacement_bytes(path):
        nonlocal reads
        if path == manifest:
            reads += 1
            if reads == 2:
                return unverified
        return read_bytes(path)

    monkeypatch.setattr(
        handoff,
        "verify",
        lambda *_args, **_kwargs: handoff.HandoffResult(
            "unverified",
            "handoff acceptance is unknown because this laptop's machine-local directory is missing",
        ),
    )
    monkeypatch.setattr(Path, "read_bytes", replacement_bytes)

    result = handoff.auto_seal(
        tmp_path,
        targets=targets,
        now=NOW,
        hostname="TEST-HANDOFF-A",
    )

    assert result.status in {"refused", "unverified"}
    assert not list((tmp_path / "local" / "light-handoff").glob("*.json"))


def test_auto_seal_reseals_after_this_laptop_changes_files(tmp_path, monkeypatch):
    targets = _targets(tmp_path)
    assert _owner(tmp_path, targets, monkeypatch).status == "sealed"
    assert handoff.verify(tmp_path, targets=targets, now=NOW).status == "verified"
    targets[0].write_text("work done here", encoding="utf-8")
    assert _auto(tmp_path, targets, monkeypatch).status == "sealed"
    assert _owner(tmp_path, targets, monkeypatch).status == "sealed"
    manifest = json.loads((tmp_path / "state" / ".handoff.json").read_text(encoding="utf-8"))
    assert manifest["files"]["state/goals.md"] != "x"
    monkeypatch.setenv("ARTHA_LOCAL_DIR", str(tmp_path / "other"))
    assert handoff.verify(tmp_path, targets=targets, now=NOW, hostname="synthetic-host-b").status == "unverified"


def test_auto_seal_takes_over_foreign_manifest_this_laptop_never_accepted(tmp_path, monkeypatch):
    targets = _targets(tmp_path)
    handoff.seal(tmp_path, targets=targets, owner_confirmed_sync=True, now=NOW, hostname="synthetic-host-b")
    targets[0].write_text("diverged", encoding="utf-8")
    assert handoff.verify(tmp_path, targets=targets, now=NOW, record=False).status == "unverified"
    assert _auto(tmp_path, targets, monkeypatch).status == "sealed"
    manifest = json.loads((tmp_path / "state" / ".handoff.json").read_text(encoding="utf-8"))
    assert manifest["host"] == "TEST-HANDOFF-A"
    assert handoff.verify(tmp_path, targets=targets, now=NOW, record=False).status == "verified"


def test_t54_active_pending_writer_survives_local_edits_and_stop_skip(
    tmp_path, monkeypatch
):
    local = _fake_local_home(tmp_path, monkeypatch)
    targets = _targets(tmp_path)
    handoff.seal(
        tmp_path,
        targets=targets,
        owner_confirmed_sync=True,
        now=NOW,
        hostname="TEST-HANDOFF-A",
    )
    _accept_pending_manifest(
        tmp_path, local, pending="opaque-run-54", host="TEST-HANDOFF-A"
    )
    before = (tmp_path / "state" / ".handoff.json").read_bytes()
    targets[0].write_text("local publication phase", encoding="utf-8")

    verified = handoff.verify(
        tmp_path,
        targets=targets,
        now=NOW,
        record=False,
        hostname="TEST-HANDOFF-A",
    )
    stopped = handoff.auto_seal(
        tmp_path,
        targets=targets,
        now=NOW,
        hostname="TEST-HANDOFF-A",
    )

    assert verified.status == "verified"
    assert stopped.status == "skipped"
    assert "pending" in stopped.message.lower()
    assert (tmp_path / "state" / ".handoff.json").read_bytes() == before


def test_t54_pending_permission_requires_matching_private_progress(
    tmp_path, monkeypatch
):
    local = _fake_local_home(tmp_path, monkeypatch)
    targets = _targets(tmp_path)
    handoff.seal(
        tmp_path,
        targets=targets,
        owner_confirmed_sync=True,
        now=NOW,
        hostname="TEST-HANDOFF-A",
    )
    _accept_pending_manifest(
        tmp_path, local, pending="opaque-run-54", host="TEST-HANDOFF-A"
    )
    _progress_file(tmp_path, local).unlink()

    result = handoff.verify(
        tmp_path,
        targets=targets,
        now=NOW,
        record=False,
        hostname="TEST-HANDOFF-A",
    )

    assert result.status == "unverified"
    assert result.permission is False
    assert "progress" in result.message.lower()


def test_t54_pending_permission_is_bound_to_the_current_host(
    tmp_path, monkeypatch
):
    local = _fake_local_home(tmp_path, monkeypatch)
    targets = _targets(tmp_path)
    handoff.seal(
        tmp_path,
        targets=targets,
        owner_confirmed_sync=True,
        now=NOW,
        hostname="TEST-HANDOFF-A",
    )
    _accept_pending_manifest(
        tmp_path, local, pending="opaque-run-54", host="TEST-HANDOFF-A"
    )
    monkeypatch.setattr(handoff, "host_id", lambda: "synthetic-host-b")

    result = handoff.verify(
        tmp_path,
        targets=targets,
        now=NOW,
        record=False,
    )

    assert result.status == "unverified"
    assert result.permission is False
    assert "host" in result.message.lower()


def test_t54_pending_permission_rejects_mismatched_private_run(
    tmp_path, monkeypatch
):
    local = _fake_local_home(tmp_path, monkeypatch)
    targets = _targets(tmp_path)
    handoff.seal(
        tmp_path,
        targets=targets,
        owner_confirmed_sync=True,
        now=NOW,
        hostname="TEST-HANDOFF-A",
    )
    _accept_pending_manifest(
        tmp_path, local, pending="opaque-run-54", host="TEST-HANDOFF-A"
    )
    progress = _progress_file(tmp_path, local)
    payload = json.loads(progress.read_text(encoding="utf-8"))
    payload["pending_run"] = "different-run"
    progress.write_text(json.dumps(payload), encoding="utf-8")

    result = handoff.verify(
        tmp_path,
        targets=targets,
        now=NOW,
        record=False,
        hostname="TEST-HANDOFF-A",
    )

    assert result.status == "unverified"
    assert "progress" in result.message.lower()


def test_t54_foreign_pending_manifest_blocks_takeover(tmp_path, monkeypatch):
    local = _fake_local_home(tmp_path, monkeypatch)
    targets = _targets(tmp_path)
    handoff.seal(
        tmp_path,
        targets=targets,
        owner_confirmed_sync=True,
        now=NOW,
        hostname="synthetic-host-b",
    )
    _accept_pending_manifest(
        tmp_path, local, pending="opaque-run-54", host="synthetic-host-b"
    )
    foreign_local = tmp_path / "foreign-local"
    monkeypatch.setenv("ARTHA_LOCAL_DIR", str(foreign_local))
    before = (tmp_path / "state" / ".handoff.json").read_bytes()

    result = handoff.auto_seal(
        tmp_path,
        targets=targets,
        now=NOW,
        hostname="TEST-HANDOFF-A",
    )

    assert result.status == "refused"
    assert "pending" in result.message.lower()
    assert (tmp_path / "state" / ".handoff.json").read_bytes() == before
    assert not list((foreign_local / "light-handoff").glob("*.json"))


def test_t54_replaced_pending_marker_blocks_active_writer(tmp_path, monkeypatch):
    local = _fake_local_home(tmp_path, monkeypatch)
    targets = _targets(tmp_path)
    handoff.seal(
        tmp_path,
        targets=targets,
        owner_confirmed_sync=True,
        now=NOW,
        hostname="TEST-HANDOFF-A",
    )
    _accept_pending_manifest(
        tmp_path, local, pending="opaque-run-54", host="TEST-HANDOFF-A"
    )
    manifest = tmp_path / "state" / ".handoff.json"
    payload = json.loads(manifest.read_text(encoding="utf-8"))
    payload["pending_run"] = "replacement-run"
    manifest.write_text(json.dumps(payload), encoding="utf-8")

    result = handoff.verify(
        tmp_path,
        targets=targets,
        now=NOW,
        record=False,
        hostname="TEST-HANDOFF-A",
    )

    assert result.status == "unverified"
    assert "pending" in result.message.lower()


def test_t54_lost_pending_marker_blocks_active_writer_and_reseal(
    tmp_path, monkeypatch
):
    local = _fake_local_home(tmp_path, monkeypatch)
    targets = _targets(tmp_path)
    handoff.seal(
        tmp_path,
        targets=targets,
        owner_confirmed_sync=True,
        now=NOW,
        hostname="TEST-HANDOFF-A",
    )
    _accept_pending_manifest(
        tmp_path, local, pending="opaque-run-54", host="TEST-HANDOFF-A"
    )
    manifest = tmp_path / "state" / ".handoff.json"
    payload = json.loads(manifest.read_text(encoding="utf-8"))
    payload.pop("pending_run")
    manifest.write_text(json.dumps(payload), encoding="utf-8")
    before = manifest.read_bytes()

    verified = handoff.verify(
        tmp_path,
        targets=targets,
        now=NOW,
        record=False,
        hostname="TEST-HANDOFF-A",
    )
    stopped = handoff.auto_seal(
        tmp_path,
        targets=targets,
        now=NOW,
        hostname="TEST-HANDOFF-A",
    )

    assert verified.status == "unverified"
    assert "pending" in verified.message.lower()
    assert stopped.status == "refused"
    assert manifest.read_bytes() == before


def test_t54_private_progress_independently_blocks_owner_terminal_seal(
    tmp_path, monkeypatch
):
    local = _fake_local_home(tmp_path, monkeypatch)
    targets = _targets(tmp_path)
    handoff.seal(
        tmp_path,
        targets=targets,
        owner_confirmed_sync=True,
        now=NOW,
        hostname="TEST-HANDOFF-A",
    )
    _accept_pending_manifest(
        tmp_path, local, pending="opaque-survivor", host="TEST-HANDOFF-A"
    )
    manifest = tmp_path / "state" / ".handoff.json"
    payload = json.loads(manifest.read_text(encoding="utf-8"))
    payload.pop("pending_run")
    manifest.write_text(json.dumps(payload), encoding="utf-8")
    _acceptance_file(tmp_path, local).unlink()
    before = manifest.read_bytes()

    result = handoff.seal(
        tmp_path,
        targets=targets,
        owner_confirmed_sync=True,
        now=NOW,
        hostname="TEST-HANDOFF-A",
    )

    assert result.status == "refused"
    assert "progress" in result.message.lower()
    assert manifest.read_bytes() == before


def test_t54_private_progress_independently_blocks_automatic_takeover(
    tmp_path, monkeypatch
):
    local = _fake_local_home(tmp_path, monkeypatch)
    targets = _targets(tmp_path)
    handoff.seal(
        tmp_path,
        targets=targets,
        owner_confirmed_sync=True,
        now=NOW,
        hostname="TEST-HANDOFF-A",
    )
    _accept_pending_manifest(
        tmp_path, local, pending="opaque-survivor", host="TEST-HANDOFF-A"
    )
    manifest = tmp_path / "state" / ".handoff.json"
    payload = json.loads(manifest.read_text(encoding="utf-8"))
    payload["pending_run"] = "replacement-run"
    manifest.write_text(json.dumps(payload), encoding="utf-8")
    _acceptance_file(tmp_path, local).unlink()
    before = manifest.read_bytes()

    result = handoff.auto_seal(
        tmp_path,
        targets=targets,
        now=NOW,
        hostname="TEST-HANDOFF-A",
    )

    assert result.status == "refused"
    assert "progress" in result.message.lower()
    assert manifest.read_bytes() == before


def test_t54_auto_seal_refuses_foreign_generation_arriving_during_verify(
    tmp_path, monkeypatch
):
    monkeypatch.setenv("ARTHA_LOCAL_DIR", str(tmp_path / "local"))
    targets = _targets(tmp_path)
    handoff.seal(
        tmp_path,
        targets=targets,
        owner_confirmed_sync=True,
        now=NOW,
        hostname="TEST-HANDOFF-A",
    )
    manifest = tmp_path / "state" / ".handoff.json"
    before = json.loads(manifest.read_text(encoding="utf-8"))

    def verify_then_foreign(*_args, **_kwargs):
        replacement = dict(before)
        replacement["host"] = "synthetic-host-c"
        replacement["pending_run"] = "foreign-run"
        manifest.write_text(json.dumps(replacement), encoding="utf-8")
        return handoff.HandoffResult(
            "verified",
            "handoff verified as far as this laptop can see",
            manifest_revision=hashlib.sha256(manifest.read_bytes()).hexdigest(),
            permission=True,
        )

    monkeypatch.setattr(handoff, "verify", verify_then_foreign)

    result = handoff.auto_seal(
        tmp_path,
        targets=targets,
        now=NOW,
        hostname="TEST-HANDOFF-A",
    )

    assert result.status == "refused"
    assert json.loads(manifest.read_text(encoding="utf-8"))["pending_run"] == "foreign-run"
    assert not list((tmp_path / "local" / "light-handoff").glob("*.json"))


def test_t54_auto_seal_does_not_accept_generation_changed_before_acceptance(
    tmp_path, monkeypatch
):
    monkeypatch.setenv("ARTHA_LOCAL_DIR", str(tmp_path / "local"))
    targets = _targets(tmp_path)
    handoff.seal(
        tmp_path,
        targets=targets,
        owner_confirmed_sync=True,
        now=NOW,
        hostname="TEST-HANDOFF-A",
    )
    manifest = tmp_path / "state" / ".handoff.json"
    original = handoff._acceptance_payload

    monkeypatch.setattr(
        handoff,
        "verify",
        lambda *_args, **_kwargs: handoff.HandoffResult(
            "unverified",
            "handoff acceptance is unknown because this laptop's machine-local directory is missing",
        ),
    )

    changed = False

    def payload_then_replace(*args, **kwargs):
        nonlocal changed
        result = original(*args, **kwargs)
        if not changed:
            changed = True
            replacement = json.loads(manifest.read_text(encoding="utf-8"))
            replacement["pending_run"] = "late-foreign-run"
            manifest.write_text(json.dumps(replacement), encoding="utf-8")
        return result

    monkeypatch.setattr(handoff, "_acceptance_payload", payload_then_replace)

    result = handoff.auto_seal(
        tmp_path,
        targets=targets,
        now=NOW,
        hostname="TEST-HANDOFF-A",
    )

    assert result.status == "refused"
    assert changed
    assert not list((tmp_path / "local" / "light-handoff").glob("*.json"))


def test_t54_owner_seal_pins_generation_through_guarded_replace(
    tmp_path, monkeypatch
):
    monkeypatch.setenv("ARTHA_LOCAL_DIR", str(tmp_path / "local"))
    targets = _targets(tmp_path)
    handoff.seal(
        tmp_path,
        targets=targets,
        owner_confirmed_sync=True,
        now=NOW,
        hostname="synthetic-host-b",
    )
    targets[0].write_text("takeover content", encoding="utf-8")
    manifest = tmp_path / "state" / ".handoff.json"
    original_digest = handoff._digest
    calls = 0

    def digest_then_arrive(path):
        nonlocal calls
        calls += 1
        if calls == 2:
            replacement = json.loads(manifest.read_text(encoding="utf-8"))
            replacement["pending_run"] = "late-foreign-run"
            manifest.write_text(json.dumps(replacement), encoding="utf-8")
        return original_digest(path)

    monkeypatch.setattr(handoff, "_digest", digest_then_arrive)

    result = handoff.seal(
        tmp_path,
        targets=targets,
        owner_confirmed_sync=True,
        now=NOW,
        hostname="TEST-HANDOFF-A",
    )

    assert result.status == "refused"
    assert json.loads(manifest.read_text(encoding="utf-8"))["pending_run"] == (
        "late-foreign-run"
    )


def test_t54_owner_terminal_seal_compares_pinned_generation_after_staging(
    tmp_path, monkeypatch
):
    targets = _targets(tmp_path)
    handoff.seal(
        tmp_path,
        targets=targets,
        owner_confirmed_sync=True,
        now=NOW,
        hostname="TEST-HANDOFF-A",
    )
    manifest = tmp_path / "state" / ".handoff.json"
    before = manifest.read_bytes()
    original_atomic = handoff._atomic_json
    changed = False

    def replace_after_staging(path, payload, **kwargs):
        nonlocal changed
        if Path(path) == manifest and kwargs.get("expected_bytes") is not None:
            changed = True
            replacement = json.loads(before)
            replacement["pending_run"] = "foreign-during-stage"
            manifest.write_text(json.dumps(replacement), encoding="utf-8")
        return original_atomic(path, payload, **kwargs)

    monkeypatch.setattr(handoff, "_atomic_json", replace_after_staging)
    result = handoff.seal(
        tmp_path,
        targets=targets,
        owner_confirmed_sync=True,
        now=NOW,
        hostname="TEST-HANDOFF-A",
    )

    assert result.status == "refused"
    assert changed
    assert json.loads(manifest.read_text(encoding="utf-8"))["pending_run"] == (
        "foreign-during-stage"
    )


def test_t54_owner_seal_compares_pinned_generation_after_staging(
    tmp_path, monkeypatch
):
    _fake_local_home(tmp_path, monkeypatch)
    targets = _targets(tmp_path)
    handoff.seal(
        tmp_path,
        targets=targets,
        owner_confirmed_sync=True,
        now=NOW,
        hostname="synthetic-host-b",
    )
    targets[0].write_text("takeover content", encoding="utf-8")
    manifest = tmp_path / "state" / ".handoff.json"
    original_atomic = handoff._atomic_json
    changed = False

    def replace_after_staging(path, payload, **kwargs):
        nonlocal changed
        if Path(path) == manifest and kwargs.get("expected_bytes") is not None:
            changed = True
            replacement = json.loads(manifest.read_text(encoding="utf-8"))
            replacement["pending_run"] = "foreign-during-auto-stage"
            manifest.write_text(json.dumps(replacement), encoding="utf-8")
        return original_atomic(path, payload, **kwargs)

    monkeypatch.setattr(handoff, "_atomic_json", replace_after_staging)
    result = handoff.seal(
        tmp_path,
        targets=targets,
        owner_confirmed_sync=True,
        now=NOW,
        hostname="TEST-HANDOFF-A",
    )

    assert result.status == "refused"
    assert changed
    assert json.loads(manifest.read_text(encoding="utf-8"))["pending_run"] == (
        "foreign-during-auto-stage"
    )


def test_t54_unreadable_acceptance_holds_auto_seal(
    tmp_path, monkeypatch
):
    local = _fake_local_home(tmp_path, monkeypatch)
    targets = _targets(tmp_path)
    handoff.seal(
        tmp_path,
        targets=targets,
        owner_confirmed_sync=True,
        now=NOW,
        hostname="TEST-HANDOFF-A",
    )
    acceptance = _acceptance_file(tmp_path, local)
    acceptance.parent.mkdir(parents=True)
    acceptance.write_text("{broken", encoding="utf-8")
    before = (tmp_path / "state" / ".handoff.json").read_bytes()

    result = handoff.auto_seal(
        tmp_path,
        targets=targets,
        now=NOW,
        hostname="TEST-HANDOFF-A",
    )

    assert result.status == "refused"
    assert "acceptance" in result.message.lower()
    assert (tmp_path / "state" / ".handoff.json").read_bytes() == before


@pytest.mark.parametrize("origin", ["legacy_unknown", "automatic", "owner_terminal"])
def test_t19_pending_manifest_round_trips_through_both_readers(
    tmp_path, origin
):
    from lib.light_mode import manifest_seal_origin

    manifest = tmp_path / "manifest.json"
    payload = {
        "schema_version": 1,
        "sealed_at": NOW.isoformat(timespec="seconds"),
        "host": "TEST-HANDOFF-A",
        "owner_confirmed_sync": True,
        "files": {},
        "pending_run": "opaque-round-trip",
    }
    if origin != "legacy_unknown":
        payload["seal_origin"] = origin
    manifest.write_text(json.dumps(payload), encoding="utf-8")

    _, parsed, _, read_origin = handoff._read_manifest_bytes(manifest)
    independently_parsed = json.loads(manifest.read_text(encoding="utf-8"))

    assert manifest_seal_origin(parsed) == origin
    assert manifest_seal_origin(independently_parsed) == origin
    assert read_origin == origin
    assert parsed["pending_run"] == "opaque-round-trip"
    assert independently_parsed["pending_run"] == "opaque-round-trip"


@pytest.mark.parametrize(
    ("name", "content"),
    [
        ("readiness.md", "---\nschema_version: readiness-v1\n---\nsynthetic\n"),
        ("logistics.yaml", "items: []\nschema_version: logistics-v1\n"),
        ("content_stage.json", '{"cards": [], "schema_version": "content-stage-v1"}\n'),
    ],
)
def test_t19_pending_manifest_preserves_specialized_record_bytes(
    tmp_path, name, content
):
    target = tmp_path / "state" / name
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(content, encoding="utf-8")
    result = handoff.seal(
        tmp_path,
        targets=(target,),
        owner_confirmed_sync=True,
        now=NOW,
        hostname="TEST-HANDOFF-A",
    )
    assert result.status == "sealed"
    manifest = tmp_path / "state" / ".handoff.json"
    payload = json.loads(manifest.read_text(encoding="utf-8"))
    payload["pending_run"] = f"opaque-{name}"
    manifest.write_text(json.dumps(payload), encoding="utf-8")

    _, parsed, _, _ = handoff._read_manifest_bytes(manifest)
    independent = json.loads(manifest.read_text(encoding="utf-8"))

    assert parsed["pending_run"] == independent["pending_run"]
    assert target.read_text(encoding="utf-8") == content


def test_t54_ordinary_acceptance_is_published_under_manifest_fence(
    tmp_path, monkeypatch
):
    monkeypatch.setenv("ARTHA_LOCAL_DIR", str(tmp_path / "local"))
    targets = _targets(tmp_path)
    handoff.seal(
        tmp_path,
        targets=targets,
        owner_confirmed_sync=True,
        now=NOW,
        hostname="TEST-HANDOFF-A",
    )
    active = False
    real_atomic = handoff._atomic_json

    class Fence:
        def __enter__(self):
            nonlocal active
            active = True

        def __exit__(self, *_args):
            nonlocal active
            active = False

    monkeypatch.setattr(
        "catchup_core.session_lock.publication_fence",
        lambda path: Fence() if Path(path).name == ".handoff.json" else nullcontext(),
    )

    def atomic(path, payload, **kwargs):
        if Path(path).name.endswith(".json") and Path(path).name != ".handoff.json":
            assert active
        return real_atomic(path, payload, **kwargs)

    monkeypatch.setattr(handoff, "_atomic_json", atomic)
    result = handoff.verify(
        tmp_path,
        targets=targets,
        now=NOW,
        hostname="TEST-HANDOFF-A",
    )

    assert result.status == "verified"


def test_t54_unknown_manifest_generation_cannot_be_resealed(tmp_path, monkeypatch):
    targets = _targets(tmp_path)
    handoff.seal(
        tmp_path,
        targets=targets,
        owner_confirmed_sync=True,
        now=NOW,
        hostname="synthetic-host-b",
    )
    manifest = tmp_path / "state" / ".handoff.json"
    payload = json.loads(manifest.read_text())
    payload["schema_version"] = 2
    manifest.write_text(json.dumps(payload), encoding="utf-8")
    before = manifest.read_bytes()

    result = handoff.auto_seal(
        tmp_path,
        targets=targets,
        now=NOW,
        hostname="TEST-HANDOFF-A",
    )

    assert result.status == "refused"
    assert "format" in result.message.lower()
    assert manifest.read_bytes() == before


def test_t28_pending_manifest_cannot_be_overwritten_by_guarded_seal(tmp_path):
    targets = _targets(tmp_path)
    handoff.seal(
        tmp_path,
        targets=targets,
        owner_confirmed_sync=True,
        now=NOW,
        hostname="TEST-HANDOFF-A",
    )
    manifest = tmp_path / "state" / ".handoff.json"
    payload = json.loads(manifest.read_text())
    payload["seal_origin"] = "owner_terminal"
    payload["pending_run"] = "opaque-run-28"
    manifest.write_text(json.dumps(payload), encoding="utf-8")
    before = manifest.read_bytes()

    result = handoff.seal(
        tmp_path,
        targets=targets,
        owner_confirmed_sync=True,
        now=NOW,
        hostname="TEST-HANDOFF-A",
    )

    assert result.status == "refused"
    assert "pending" in result.message.lower()
    assert manifest.read_bytes() == before


def test_takeover_still_stops_at_a_conflict_copy(tmp_path, monkeypatch):
    targets = _targets(tmp_path)
    handoff.seal(tmp_path, targets=targets, owner_confirmed_sync=True, now=NOW, hostname="synthetic-host-b")
    (tmp_path / "state" / "goals-synthetic-host-b-Q7.md").write_text("copy", encoding="utf-8")
    assert _auto(tmp_path, targets, monkeypatch).status == "refused"


def test_auto_seal_does_nothing_when_the_engine_is_enabled(tmp_path, monkeypatch):
    targets = _targets(tmp_path)
    (tmp_path / "config").mkdir()
    (tmp_path / "config" / "catchup_core.yaml").write_text("cutover: true\n", encoding="utf-8")
    result = _auto(tmp_path, targets, monkeypatch)
    assert result.status == "skipped"
    assert not (tmp_path / "state" / ".handoff.json").exists()


def test_auto_seal_still_refuses_a_conflict_copy(tmp_path, monkeypatch):
    targets = _targets(tmp_path)
    (tmp_path / "state" / "goals-REMOTE-HOST-Q7.md").write_text("copy", encoding="utf-8")
    assert _auto(tmp_path, targets, monkeypatch).status == "refused"


def test_auto_seal_command_never_fails_the_session_and_needs_no_terminal(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("ARTHA_LOCAL_DIR", str(tmp_path / "local"))
    monkeypatch.setattr(handoff, "_targets", lambda root, targets: _targets(tmp_path))
    assert handoff.seal(tmp_path, owner_confirmed_sync=True, now=NOW,
                        hostname="TEST-HANDOFF-A").status == "sealed"
    assert handoff.main(["auto-seal", "--root", str(tmp_path)]) == 0
    assert (tmp_path / "state" / ".handoff.json").exists()
    (tmp_path / "state" / "goals-REMOTE-HOST-Q7.md").write_text("copy", encoding="utf-8")
    (tmp_path / "state" / "goals.md").write_text("changed", encoding="utf-8")
    assert handoff.main(["auto-seal", "--root", str(tmp_path)]) == 0
    assert "refused" in capsys.readouterr().err


def test_auto_seal_command_records_its_outcome(tmp_path, monkeypatch):
    monkeypatch.setenv("ARTHA_LOCAL_DIR", str(tmp_path / "local"))
    targets = _targets(tmp_path)
    monkeypatch.setattr(handoff, "_targets", lambda root, selected: targets)
    assert handoff.seal(tmp_path, owner_confirmed_sync=True, now=NOW,
                        hostname="TEST-HANDOFF-A").status == "sealed"
    assert handoff.main(["auto-seal", "--root", str(tmp_path)]) == 0
    assert "sealed" in handoff.last_auto_seal(tmp_path)


def test_passive_auto_seal_command_leaves_machine_local_log_unchanged(tmp_path, monkeypatch):
    local = tmp_path / "local"
    monkeypatch.setenv("ARTHA_LOCAL_DIR", str(local))
    handoff.local_dir()
    log = handoff._auto_seal_log_path(tmp_path)
    log.parent.mkdir(parents=True, exist_ok=True)
    log.write_bytes(b"synthetic prior log\n")
    monkeypatch.setenv("ARTHA_PREFLIGHT_READ_ONLY", "1")
    assert handoff.main(["auto-seal", "--root", str(tmp_path)]) == 0
    assert log.read_bytes() == b"synthetic prior log\n"
    handoff._record_auto_seal(tmp_path, handoff.HandoffResult("refused", "synthetic"))
    assert log.read_bytes() == b"synthetic prior log\n"
    log.unlink()
    assert handoff.main(["auto-seal", "--root", str(tmp_path)]) == 0
    assert not log.exists()
    monkeypatch.delenv("ARTHA_PREFLIGHT_READ_ONLY")
    assert handoff.main(["auto-seal", "--root", str(tmp_path), "--passive"]) == 0
    assert not log.exists()


def test_last_auto_seal_reports_when_the_hook_never_ran(tmp_path, monkeypatch):
    monkeypatch.setenv("ARTHA_LOCAL_DIR", str(tmp_path / "local"))
    assert "no auto-seal has run" in handoff.last_auto_seal(tmp_path)
