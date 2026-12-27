"""Public starter templates and legacy fallback without live data."""
import os
from pathlib import Path
import shutil
import subprocess

import calendar_writer
import health_check_writer
import migrate_oi
import pytest
import yaml


def test_public_templates_preferred_with_legacy_fallback(tmp_path, monkeypatch):
    state = tmp_path / "state"
    public = tmp_path / "templates" / "state"
    legacy = state / "templates"
    for directory in (state, public, legacy):
        directory.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(calendar_writer, "STATE_DIR", state)
    monkeypatch.setattr(calendar_writer, "CALENDAR_FILE", state / "calendar.md")
    monkeypatch.setattr(health_check_writer, "STATE_DIR", state)
    monkeypatch.setattr(health_check_writer, "HEALTH_CHECK_FILE", state / "health-check.md")
    (legacy / "calendar.md").write_text("legacy calendar")
    (legacy / "health-check.md").write_text("legacy health")
    assert calendar_writer._read_or_init_calendar() == "legacy calendar"
    assert health_check_writer._read_or_init() == "legacy health"
    (public / "calendar.md").write_text("public calendar")
    (public / "health-check.md").write_text("public health")
    assert calendar_writer._read_or_init_calendar() == "public calendar"
    assert health_check_writer._read_or_init() == "public health"


def test_first_run_rss_and_profile_sources_are_generic():
    root = Path(__file__).resolve().parents[2]
    connectors = yaml.safe_load((root / "config" / "connectors.example.yaml").read_text(encoding="utf-8"))
    rss = connectors["connectors"]["rss_feed"]
    assert rss["enabled"] and rss["auth"]["method"] == "none"
    assert rss["fetch"]["handler"] == "scripts/connectors/rss_feed.py"
    assert rss["fetch"]["feeds"][0]["url"].startswith("https://")
    assert rss["fetch"]["feeds"][0]["domain"] == "learning"
    assert (root / "templates" / "state" / "goals.md").is_file()
    assert (root / "templates" / "learned_procedures" / "README.md").is_file()
    starter = yaml.safe_load((root / "config" / "user_profile.starter.yaml").read_text(encoding="utf-8"))
    assert starter["private_overrides"]["device_suppress"] == []
    assert starter["privacy"]["redact_keywords"] == []
    assert not starter["family"].get("children")
    assert all(not item["enabled"] for item in starter["integrations"].values())
    for name in ("setup.sh", "setup.ps1"):
        setup = (root / name).read_text(encoding="utf-8")
        assert "connectors.example.yaml" in setup
        assert "user_profile.starter.yaml" in setup
        assert "user_profile.example.yaml" not in setup
        assert "age-keygen" in setup
        assert "store-key" in setup
        assert "demo_catchup" not in setup


def test_migration_template_prefers_public_path(tmp_path, monkeypatch):
    state = tmp_path / "state"
    public = tmp_path / "templates" / "state" / "open_items.md"
    legacy = state / "templates" / "open_items.md"
    public.parent.mkdir(parents=True)
    legacy.parent.mkdir(parents=True)
    public.write_text("public open items")
    legacy.write_text("legacy open items")
    monkeypatch.setattr(migrate_oi, "STATE_DIR", state)
    monkeypatch.setattr(migrate_oi, "OPEN_ITEMS_FILE", state / "open_items.md")
    from lib import state_writer
    captured = []
    monkeypatch.setattr(state_writer, "write", lambda path, content, **kwargs:
                        captured.append(content) or type("Result", (), {"success": True})())
    migrate_oi._ensure_open_items_header()
    assert captured == ["public open items"]
    public.unlink()
    migrate_oi._ensure_open_items_header()
    assert captured[-1] == "legacy open items"


def test_preflight_template_directory_prefers_public_and_falls_back(tmp_path, monkeypatch):
    from preflight import state_checks

    state = tmp_path / "state"
    public = tmp_path / "templates" / "state"
    legacy = state / "templates"
    for directory in (state, public, legacy):
        directory.mkdir(parents=True, exist_ok=True)
    (public / "public.md").write_text("public")
    (legacy / "legacy.md").write_text("legacy")
    monkeypatch.setattr(state_checks, "STATE_DIR", state)
    result = state_checks.check_state_templates()
    assert "public.md" in result.message and "legacy.md" not in result.message
    (public / "public.md").unlink()
    public.rmdir()
    result = state_checks.check_state_templates()
    assert "legacy.md" in result.message


def test_setup_uses_legacy_when_public_folder_absent_and_exclusive_copy(tmp_path):
    root = Path(__file__).resolve().parents[2]
    shell = (root / "setup.sh").read_text(encoding="utf-8")
    powershell = (root / "setup.ps1").read_text(encoding="utf-8")
    assert "copy_if_absent config/user_profile.starter.yaml config/user_profile.yaml" in shell
    assert 'Join-Path $ScriptDir "config\\user_profile.starter.yaml"' in powershell
    assert "Copy-NewFile $StarterFile $ProfileFile" in powershell
    assert 'templates_dir=templates/state' in shell
    assert 'templates_dir=state/templates' in shell
    assert 'set -C' in shell
    assert 'ln "$temp" "$target"' in shell
    assert 'Join-Path $StateDir "templates"' in powershell
    assert 'FileMode]::CreateNew' in powershell
    assert '[System.IO.File]::Move($temp, $Target)' in powershell
    assert 'if ($created) { [System.IO.File]::Delete($temp) }' in powershell
    assert 'git config --get core.hooksPath' in powershell
    assert 'git config core.hooksPath .githooks' in powershell
    if os.name == "nt":
        git = shutil.which("git")
        bash = next((str(candidate) for parent in Path(git).resolve().parents
                     if (candidate := parent / "bin" / "bash.exe").is_file()), None) if git else None
    else:
        bash = shutil.which("bash")
    if not bash:
        pytest.skip("Bash unavailable (this setup helper needs Git Bash on Windows)")
    helper = shell.split("copy_if_absent() {", 1)[1].split("\n}", 1)[0]
    source = tmp_path / "source"
    target = tmp_path / "target"
    source.write_text("starter")
    target.write_text("existing")
    command = 'copy_if_absent() {' + helper + '\n}\ncopy_if_absent "$1" "$2"'
    paths = [source.as_posix(), target.as_posix()]
    subprocess.run([bash, "-c", command, "bash", *paths], check=True)
    assert target.read_text(encoding="utf-8") == "existing"
    target.unlink()
    subprocess.run([bash, "-c", command, "bash", *paths], check=True)
    assert target.read_text(encoding="utf-8") == "starter"
    target.unlink()
    source.unlink()
    failed = subprocess.run([bash, "-c", command, "bash", *paths],
                            capture_output=True, text=True)
    assert failed.returncode == 1 and "Setup copy failed" in failed.stderr
    assert not target.exists() and not list(tmp_path.glob("target.artha-setup-*"))
    source.write_text("starter")
    failed = subprocess.run([bash, "-c", 'cat() { return 1; }\n' + command, "bash",
                             *paths], capture_output=True, text=True)
    assert failed.returncode == 1 and "Setup copy failed" in failed.stderr
    assert not target.exists() and not list(tmp_path.glob("target.artha-setup-*"))
    raced = subprocess.run(
        [bash, "-c", 'ln() { printf concurrent > "$2"; command ln "$@"; }\n' + command, "bash",
         *paths], capture_output=True, text=True,
    )
    assert raced.returncode == 0 and target.read_text(encoding="utf-8") == "concurrent"
    assert not list(tmp_path.glob("target.artha-setup-*"))
