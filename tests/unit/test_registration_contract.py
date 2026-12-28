from pathlib import Path

import pytest

import pipeline
from catchup_core.vault import AgeVault, VaultError
from lib.capability_scope import connector_eligibility, connector_registration_error


@pytest.mark.parametrize(("name", "handler"), [
    ("example_unregistered", "scripts/connectors/rss_feed.py"),
    ("RSS_FEED", "scripts/connectors/rss_feed.py"),
    ("rss_feed", "scripts/connectors/RSS_FEED.py"),
    ("rss_feed", "scripts/connectors/../connectors/rss_feed.py"),
    ("rss_feed", "/outside/connectors/rss_feed.py"),
])
def test_unregistered_connector_binding_is_held_by_name(name, handler):
    row = {"surface": "personal", "fetch": {"handler": handler}}
    _, decision = connector_eligibility(
        row, name=name, host="Linux", surface="personal", handler=handler, operation="fetch",
    )
    assert decision.status == "held"
    assert name in connector_registration_error(name, handler)
    assert decision.reason in ("unauthorized", connector_registration_error(name, handler))


def test_duplicate_connector_list_never_selects_either_binding(capsys):
    row = {"name": "rss_feed", "fetch": {"handler": "scripts/connectors/rss_feed.py"}}
    assert pipeline._normalize_connectors({"connectors": [row, row]}) == []
    assert "rss_feed" in capsys.readouterr().err


def test_duplicate_connector_yaml_never_reaches_dispatch(tmp_path, monkeypatch, capsys):
    path = tmp_path / "connectors.yaml"
    path.write_text("connectors:\n  rss_feed: {}\n  rss_feed: {}\n", encoding="utf-8")
    monkeypatch.setattr(pipeline, "_CONNECTORS_YAML", path)
    with pytest.raises(SystemExit) as caught:
        pipeline.load_connectors_config()
    assert caught.value.code == 2
    assert "rss_feed" in capsys.readouterr().err


def test_unregistered_platform_skip_cannot_publish_a_sentinel(monkeypatch, capsys):
    row = {"surface": "personal", "run_on": ["other-host"],
           "fetch": {"handler": "connectors.rss_feed"}}
    written = []
    monkeypatch.setattr(pipeline, "_write_platform_skip_sentinel", lambda name, *_: written.append(name))
    cfg = {"connectors": {"rss_feed": row, "example_unregistered": row}}
    assert pipeline._enabled_connectors(cfg, None) == []
    assert written == ["rss_feed"]
    assert "SKIP example_unregistered" in capsys.readouterr().err


def test_installed_vault_refuses_unknown_age_without_accessing_key(tmp_path):
    state = tmp_path / "state"
    state.mkdir()
    config = tmp_path / "config"
    config.mkdir()
    (config / "state_registry.yaml").write_text(
        "state_files:\n  - path: state/finance.md.age\n", encoding="utf-8",
    )
    unknown = state / "example_unregistered.md.age"
    unknown.write_bytes(b"example opaque bytes")
    vault = AgeVault(state, identity=lambda: pytest.fail("key was opened"), recipient="")
    assert vault.path_for("finance") == state / "finance.md.age"
    for access in (lambda: vault.path_for("example_unregistered"),
                   lambda: vault.read_artifact(unknown)):
        with pytest.raises(VaultError, match="example_unregistered.md.age"):
            access()
    assert unknown.read_bytes() == b"example opaque bytes"


def test_vault_checks_case_aliases_and_symlink_targets(tmp_path):
    (tmp_path / "config").mkdir()
    (tmp_path / "config/state_registry.yaml").write_text("state_files: []\n")
    state = tmp_path / "State"
    state.mkdir()
    unknown = state / "example_unregistered.md.age"
    unknown.touch()
    alias = tmp_path / "alias.age"
    alias.symlink_to(unknown)
    vault = AgeVault(state, identity=lambda: pytest.fail("key was opened"), recipient="")
    for path in (unknown, alias):
        with pytest.raises(VaultError, match=unknown.name):
            vault.read_artifact(path)


@pytest.mark.parametrize("registry", [False, None, "paths: []\n"])
def test_installed_vault_refuses_missing_or_unusable_registry_by_name(tmp_path, registry):
    config = tmp_path / "config"
    if registry is False:
        (tmp_path / "scripts").mkdir()
        (tmp_path / "scripts/foundation.py").touch()
    else:
        config.mkdir()
        (config / "Artha.md").touch()
        if registry is not None:
            (config / "state_registry.yaml").write_text(registry)
    state = tmp_path / "state"
    state.mkdir()
    vault = AgeVault(state, identity=lambda: pytest.fail("key was opened"), recipient="")
    with pytest.raises(VaultError, match=r"finance\.md\.age: .*config/state_registry\.yaml"):
        vault.read("finance")


def test_every_encrypted_domain_state_file_is_registered():
    import yaml
    from catchup_core.vault import registered_ciphertexts

    root = Path(__file__).resolve().parents[2]
    domains = yaml.safe_load((root / "config/domain_registry.yaml").read_text())["domains"]
    declared = {root / row["state_file"] for row in domains.values()
                if str(row.get("state_file", "")).endswith(".age")}
    assert declared <= registered_ciphertexts(root)


def test_health_names_unregistered_state_and_connector_without_opening_state(tmp_path):
    from preflight.passive_checks import check_registration

    config = tmp_path / "config"
    config.mkdir()
    (config / "state_registry.yaml").write_text("state_files: []\n", encoding="utf-8")
    (config / "connectors.yaml").write_text(
        "connectors:\n  example_unregistered:\n    fetch: {handler: connectors.rss_feed}\n"
        "  example_disabled:\n    enabled: false\n    fetch: {handler: connectors.rss_feed}\n"
        "  apple_health:\n    fetch: {handler: connectors.apple_health}\n"
        "  slack:\n    fetch: {handler: mcp}\n",
        encoding="utf-8",
    )
    state = tmp_path / "state"
    state.mkdir()
    unknown = state / "example_unregistered.yaml.age"
    unknown.write_bytes(b"opaque fixture")
    assert all(not check.passed and check.severity == "P1" for check in check_registration(tmp_path))
    messages = [check.message for check in check_registration(tmp_path)]
    assert any("state/example_unregistered.yaml.age" in msg for msg in messages)
    assert any("Connector 'example_unregistered'" in msg for msg in messages)
    assert not any(name in msg for msg in messages for name in ("example_disabled", "apple_health", "slack"))


@pytest.mark.parametrize("scope", ["combined-state-files", "personal-state-files"])
def test_snapshot_and_recovery_keep_unknown_opaque(tmp_path, monkeypatch, scope):
    import backup
    import state_guard

    state = tmp_path / "state"
    state.mkdir()
    config = tmp_path / "config"
    config.mkdir()
    (config / "state_registry.yaml").write_text(
        "state_files:\n  - path: state/finance.md.age\n", encoding="utf-8",
    )
    known = state / "finance.md.age"
    known.write_bytes(b"registered fixture")
    unknown = state / "example_unregistered.yaml.age"
    unknown.write_bytes(b"opaque fixture")
    monkeypatch.setitem(backup._config, "ARTHA_DIR", tmp_path)
    monkeypatch.setitem(backup._config, "STATE_DIR", state)
    monkeypatch.setitem(backup._config, "SENSITIVE_FILES", ["finance"])
    monkeypatch.setattr(state_guard, "ARTHA_DIR", tmp_path)
    monkeypatch.setattr(state_guard, "STATE_DIR", state)
    monkeypatch.setattr(state_guard, "STATIC_RECOVERY_CURSOR_PATHS", ())
    monkeypatch.setenv("ARTHA_STATE_BACKUP_DIR", str(tmp_path / "protection"))
    registry = backup.load_backup_registry(scope=scope)
    assert {row["source_path"] for row in registry} >= {known, unknown}
    assert backup.do_file_snapshot(unknown) != 0
    assert not unknown.with_name(unknown.name + ".pre-write.bak").exists()
    def verify_age(path, *_):
        assert path.name == known.name
        return True, "ok"

    monkeypatch.setattr(state_guard, "_decrypt_ok", verify_age)
    code, message = state_guard.snapshot(state, scope=scope)
    assert code == 0, message
    newest = state_guard.list_snapshots(scope=scope)[-1]
    prefix = Path("state") if scope == "personal-state-files" else Path()
    assert (newest / prefix / unknown.name).read_bytes() == unknown.read_bytes()
    assert state_guard.drill(state, scope=scope)[0] == 0
    code, message = state_guard.verify(scope=scope)
    assert code == 0 and unknown.name in message
    code, message = state_guard.restore(tmp_path / "restore", scope=scope)
    assert code == 0 and unknown.name in message
    assert (tmp_path / "restore" / prefix / known.name).read_bytes() == known.read_bytes()
    assert not (tmp_path / "restore" / prefix / unknown.name).exists()


def test_installed_backup_refuses_missing_encrypted_state_registry(tmp_path, monkeypatch):
    import backup
    import state_guard
    from preflight.passive_checks import check_registration

    state = tmp_path / "state"
    state.mkdir()
    config = tmp_path / "config"
    config.mkdir()
    (config / "Artha.md").touch()
    (state / "example_unregistered.md.age").write_bytes(b"opaque fixture")
    monkeypatch.setitem(backup._config, "ARTHA_DIR", tmp_path)
    monkeypatch.setattr(state_guard, "ARTHA_DIR", tmp_path)
    monkeypatch.setattr(state_guard, "STATE_DIR", state)
    monkeypatch.setenv("ARTHA_STATE_BACKUP_DIR", str(tmp_path / "protection"))
    with pytest.raises(ValueError, match="config/state_registry.yaml"):
        backup.load_backup_registry()
    code, message = state_guard.snapshot(state)
    assert code and "config/state_registry.yaml" in message
    assert any(not check.passed and "config/state_registry.yaml" in check.message
               for check in check_registration(tmp_path))


@pytest.mark.parametrize("scope", ["combined-state-files", "personal-state-files"])
@pytest.mark.parametrize("failure", ["offline", "read", "copy", "registered"])
def test_snapshot_skips_only_unreadable_opaque_files(tmp_path, monkeypatch, capsys, scope, failure):
    import backup
    import state_guard

    state = tmp_path / "state"
    state.mkdir()
    config = tmp_path / "config"
    config.mkdir()
    (config / "state_registry.yaml").write_text("state_files:\n  - path: state/finance.md.age\n")
    known = state / "finance.md.age"
    stray = state / "example_unregistered.md.age"
    known.write_bytes(b"registered fixture")
    stray.write_bytes(b"opaque fixture")
    monkeypatch.setitem(backup._config, "ARTHA_DIR", tmp_path)
    monkeypatch.setitem(backup._config, "STATE_DIR", state)
    monkeypatch.setitem(backup._config, "SENSITIVE_FILES", ["finance"])
    monkeypatch.setattr(state_guard, "ARTHA_DIR", tmp_path)
    monkeypatch.setattr(state_guard, "STATE_DIR", state)
    monkeypatch.setenv("ARTHA_STATE_BACKUP_DIR", str(tmp_path / "protection"))
    target = known if failure == "registered" else stray
    if failure == "read":
        monkeypatch.setattr(state_guard, "_decrypt_ok", lambda *_: (True, "ok"))
        code, message = state_guard.snapshot(state, scope=scope)
        assert code == 0, message
        capsys.readouterr()

    def fail_on(original):
        def blocked(path, *args, **kwargs):
            if Path(path) == target:
                raise PermissionError(path)
            return original(path, *args, **kwargs)
        return blocked

    if failure == "copy":
        monkeypatch.setattr(state_guard.shutil, "copy2", fail_on(state_guard.shutil.copy2))
    elif failure == "offline":
        from types import SimpleNamespace

        original = Path.lstat

        def offline(path, *args, **kwargs):
            info = original(path, *args, **kwargs)
            return SimpleNamespace(st_mode=info.st_mode, st_file_attributes=0x1000) if path == target else info

        monkeypatch.setattr(Path, "lstat", offline)
    else:
        monkeypatch.setattr(state_guard, "_source_revision", fail_on(state_guard._source_revision))
    if failure == "registered":
        with pytest.raises(PermissionError):
            state_guard.snapshot(state, scope=scope)
        return
    if failure == "read":
        code, message = state_guard.check(state, scope=scope)
        assert code == 0, message
        capsys.readouterr()
    code, message = state_guard.snapshot(state, scope=scope)
    assert code == 0, message
    warning = capsys.readouterr().err
    assert stray.name in warning and "could not be copied" in warning
    newest = state_guard.list_snapshots(scope=scope)[-1]
    prefix = Path("state") if scope == "personal-state-files" else Path()
    assert (newest / prefix / known.name).read_bytes() == known.read_bytes()
    assert not (newest / prefix / stray.name).exists()
