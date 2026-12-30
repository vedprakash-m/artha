"""Learning library State File wiring and recovery, with synthetic data only."""

import ast
import json
import os
import shutil
import subprocess
import zipfile
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

import yaml

import backup
import foundation
import handoff
import kb_lint
import state_guard
from lib import state_targets
from preflight import state_checks


ROOT = Path(__file__).resolve().parents[2]
LIBRARY = "state/learning_library.md"
NOW = datetime(2026, 12, 30, 12, tzinfo=timezone.utc)


def _copy_config(root, filename):
    target = root / "config" / filename
    target.parent.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(ROOT / "config" / filename, target)
    return target


def _library_bytes():
    return (ROOT / "templates" / "state" / "learning_library.md").read_bytes()


def _age_key():
    keygen = shutil.which("age-keygen")
    assert keygen
    process = subprocess.run([keygen], capture_output=True, text=True, check=True)
    secret = next(line for line in process.stdout.splitlines() if line.startswith("AGE-SECRET-KEY-"))
    public = next(line.split(": ", 1)[1] for line in process.stderr.splitlines() if "Public key:" in line)
    return secret, public


def test_library_registry_template_and_first_run(tmp_path, monkeypatch):
    registry = yaml.safe_load((ROOT / "config/state_registry.yaml").read_text())["state_files"]
    entries = [entry for entry in registry if entry["path"] == LIBRARY]
    learning = next(entry for entry in registry if entry["path"] == "state/learning.md")
    assert len(entries) == 1
    assert entries[0]["sensitivity"] == "low"
    assert entries[0]["backup_tier"] == learning["backup_tier"]
    assert entries[0]["max_staleness_hours"] == 0
    allowlist = (ROOT / "config/light_mode.yaml").read_text()
    assert allowlist.splitlines().count(f"  - {LIBRARY}") == 1
    assert f"`{LIBRARY}`" in (ROOT / "config/registry.md").read_text()
    domain = yaml.safe_load((ROOT / "config/domain_registry.yaml").read_text())["domains"]["learning"]
    assert domain["state_file"] == "state/learning.md"
    assert domain["always_load"] is False

    template = _library_bytes()
    assert template.decode().startswith("---\n")
    fm = yaml.safe_load(template.decode().split("---", 2)[1])
    assert fm["domain"] == "learning_library" and fm["sensitivity"] == "reference"
    assert fm["schema_version"] == "1.0" and "last_updated" in fm
    assert [line for line in template.decode().splitlines() if line.startswith("## ")] == [
        "## Items", "## Copies", "## Modules",
    ]
    for heading in ("| ID | Kind | Title | By | Topic | Status |",
                    "| Item | Form | Place | Got | Access | Checked |",
                    "| Course | No | Module | Contains | Where |"):
        assert heading in template.decode()
    assert len([line for line in template.decode().splitlines() if line.startswith("|---")]) == 3
    assert not any(line.startswith("| LIB-") for line in template.decode().splitlines())

    state = tmp_path / "state"
    templates = tmp_path / "templates/state"
    state.mkdir()
    templates.mkdir(parents=True)
    (templates / "learning_library.md").write_bytes(template)
    monkeypatch.setattr(state_checks, "STATE_DIR", str(state))
    monkeypatch.setattr(state_checks, "_READ_ONLY", False)
    assert not state_checks.check_state_templates().passed
    assert state_checks.check_state_templates(auto_fix=True).passed
    assert (state / "learning_library.md").read_bytes() == template
    assert state_checks.check_state_templates(auto_fix=True).passed


def test_kb_lint_skips_only_todo_for_library(tmp_path, monkeypatch):
    state = tmp_path / "state"
    state.mkdir()
    library = state / "learning_library.md"
    template = _library_bytes().decode()
    stale = (datetime.now(timezone.utc) - timedelta(days=400)).date().isoformat()
    library.write_text(template.replace('last_updated: ""', f'last_updated: "{stale}"')
                       + "\n| LIB-1 | book | TODO TBD PLACEHOLDER | A | topic | - |\n")
    learning = state / "learning.md"
    learning.write_text("---\nschema_version: '1.0'\nlast_updated: 2026-01-01\n"
                        "sensitivity: low\n---\nTODO\n")
    monkeypatch.setattr(kb_lint, "_load_domain_registry", lambda: {})
    assert kb_lint.run_lint(state_dir=state, passes={"P3"}).findings[0].domain == "learning"
    result = kb_lint.run_lint(state_dir=state, domain_filter="learning_library", passes={"P1", "P2"})
    assert result.files_scanned == 1
    assert [finding.pass_id for finding in result.findings] == ["P2-stale"]
    recent = (datetime.now(timezone.utc) - timedelta(days=300)).date().isoformat()
    library.write_text(library.read_text().replace(stale, recent))
    assert not kb_lint.run_lint(state_dir=state, domain_filter="learning_library",
                                passes={"P1", "P2", "P3"}).findings


def test_registry_freshness_skips_missing_and_old_library(tmp_path, monkeypatch):
    from preflight import runtime_checks

    root = tmp_path / "checkout"
    (root / "state").mkdir(parents=True)
    _copy_config(root, "state_registry.yaml")
    monkeypatch.setattr(runtime_checks, "ARTHA_DIR", str(root))
    assert LIBRARY not in runtime_checks.check_state_registry_staleness().message
    library = root / LIBRARY
    library.write_bytes(_library_bytes())
    os.utime(library, (1, 1))
    assert LIBRARY not in runtime_checks.check_state_registry_staleness().message


def test_missing_library_handoff_and_views_work_until_first_catchup(tmp_path, monkeypatch):
    root = tmp_path / "checkout"
    (root / "state").mkdir(parents=True)
    config = _copy_config(root, "light_mode.yaml")
    _copy_config(root, "state_registry.yaml")
    config.write_text(config.read_text().replace(f"  - {LIBRARY}\n", ""))
    monkeypatch.setattr(handoff, "host_id", lambda: "SYNTHETIC-A")
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setenv("USERPROFILE", str(tmp_path / "home"))
    monkeypatch.setenv("ARTHA_LOCAL_DIR", str(tmp_path / "local"))
    from lib import write_refusals
    monkeypatch.setattr(write_refusals, "list_refusals", lambda: {})

    import domain_view
    monkeypatch.setattr(domain_view, "_STATE_DIR", root / "state")
    assert "No state file found" in domain_view._read_domain_file("learning")[0]
    assert not kb_lint.run_lint(state_dir=root / "state", passes={"P1", "P2", "P3"}).findings
    assert not (root / LIBRARY).exists()
    assert handoff.seal(root, owner_confirmed_sync=True, now=NOW).status == "sealed"
    assert handoff.verify(root, now=NOW, record=False).status == "verified"

    _copy_config(root, "light_mode.yaml")
    assert (root / LIBRARY) in state_targets.light_markdown_targets(root)
    assert handoff.verify(root, now=NOW, record=False).status == "unverified"
    assert handoff.verify(root, now=NOW, record=False).missing == (LIBRARY,)
    library = root / LIBRARY
    library.write_bytes(_library_bytes())
    assert handoff.verify(root, now=NOW, record=False).status == "unverified"
    assert handoff.seal(root, owner_confirmed_sync=True, now=NOW).status == "sealed"
    assert handoff.verify(root, now=NOW, record=False).status == "verified"
    assert library.read_bytes() == _library_bytes()


def test_backup_includes_existing_library_once_without_profile_change(mock_backup_env, monkeypatch):
    root = mock_backup_env
    (root / "config/user_profile.yaml").write_text(
        "backup:\n  state_files:\n    - name: learning\n      sensitive: false\n"
        "  config_files: []\n"
    )
    assert not any(entry["restore_path"] == LIBRARY for entry in backup.load_backup_registry())
    library = root / LIBRARY
    library.write_bytes(_library_bytes())
    for scope in ("combined-state-files", "personal-state-files"):
        entries = [entry for entry in backup.load_backup_registry(scope=scope)
                   if entry["restore_path"] == LIBRARY]
        assert len(entries) == 1
        assert entries[0]["source_type"] == "state_plain"
        assert entries[0]["source_path"] == library
    profile = root / "config/user_profile.yaml"
    profile.write_text("backup:\n  state_files:\n    - name: learning_library\n      sensitive: false\n")
    assert len([entry for entry in backup.load_backup_registry() if entry["restore_path"] == LIBRARY]) == 1


def test_guard_and_long_term_backup_restore_same_library_bytes(mock_backup_env, monkeypatch, tmp_path):
    root = mock_backup_env
    state = root / "state"
    library = root / LIBRARY
    (root / "config/user_profile.yaml").write_text("backup:\n  state_files: []\n  config_files: []\n")
    identity, public = _age_key()
    monkeypatch.setattr(backup, "get_public_key", lambda: public)
    monkeypatch.setattr(backup, "get_private_key", lambda: identity)
    monkeypatch.setattr(foundation, "get_private_key", lambda: identity)
    monkeypatch.setitem(backup._config, "SENSITIVE_FILES", [])
    monkeypatch.setattr(state_guard, "ARTHA_DIR", root)
    monkeypatch.setattr(state_guard, "STATE_DIR", state)
    monkeypatch.setattr(state_guard, "STATIC_RECOVERY_CURSOR_PATHS", ())
    monkeypatch.setenv("ARTHA_STATE_BACKUP_DIR", str(tmp_path / "guard"))
    assert state_guard.snapshot(state)[0] == 0
    assert "learning_library.md" not in (state_guard.list_snapshots()[-1] / "manifest.json").read_text()
    library.write_bytes(_library_bytes())
    original = library.read_bytes()
    assert state_guard.snapshot(state)[0] == 0
    snap = state_guard.list_snapshots()[-1]
    assert (snap / "learning_library.md").read_bytes() == original
    day = date(2026, 12, 30)
    entries = backup.load_backup_registry()
    assert backup.backup_snapshot(entries, today=day, tier="daily") == 1
    archive = root / "backups/daily/2026-12-30.zip"
    with zipfile.ZipFile(archive) as handle:
        assert LIBRARY in json.loads(handle.read("manifest.json"))["files"]
    library.write_bytes(b"changed")
    guard_dest = tmp_path / "guard-restored"
    assert state_guard.restore(guard_dest)[0] == 0
    assert (guard_dest / "learning_library.md").read_bytes() == original
    backup._restore_from_zip(archive, "learning_library", dry_run=False, confirm=True)
    assert library.read_bytes() == (guard_dest / "learning_library.md").read_bytes() == original


def test_home_export_receives_root_not_learning_files():
    tree = ast.parse((ROOT / "scripts/pipeline.py").read_text())
    calls = [node for node in ast.walk(tree) if isinstance(node, ast.Call)
             and isinstance(node.func, ast.Attribute) and node.func.attr == "export_context"
             and isinstance(node.func.value, ast.Name) and node.func.value.id == "_home_addon"]
    assert len(calls) == 1
    assert [arg.id for arg in calls[0].args] == ["_REPO_ROOT"]
    assert [(keyword.arg, keyword.value.id) for keyword in calls[0].keywords] == [("dry_run", "dry_run")]


def test_library_creation_refuses_recorded_hash_and_unreadable_handoff(tmp_path):
    from lib.learning_library import check_library_creation
    root = tmp_path
    state = root / "state"
    state.mkdir()
    manifest = state / ".handoff.json"
    manifest.write_text(json.dumps({"files": {"state/learning_library.md": "old-hash"}}))
    assert "A library existed before" in check_library_creation(root)
    manifest.write_text("{broken")
    assert "handoff record is unreadable" in check_library_creation(root)
    manifest.write_text(json.dumps({"files": {"state/learning_library.md": None}}))
    (state / "learning.md").write_text("LIB-42")
    assert "A library existed before" in check_library_creation(root)
