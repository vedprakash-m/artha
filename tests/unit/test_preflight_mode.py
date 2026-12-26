"""Request-local mode propagation for preflight checks."""
from __future__ import annotations

import sys
import threading
import types
import hashlib
import json
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import MagicMock, Mock

import pytest

_ROOT = Path(__file__).resolve().parents[2]
for _path in (str(_ROOT), str(_ROOT / "scripts")):
    if _path not in sys.path:
        sys.path.insert(0, _path)

import preflight as pf
import preflight.api_checks as api_checks
import preflight.oauth_checks as oauth_checks


class FileKeyring:
    def __init__(self, path):
        self.path = path
        self.writes = []
        self.forbid_writes = False

    def _read(self):
        if not self.path.exists():
            return {}
        return json.loads(self.path.read_text(encoding="utf-8"))

    def get_password(self, service, account):
        return self._read().get(f"{service}:{account}")

    def set_password(self, service, account, value):
        if self.forbid_writes:
            raise AssertionError("token file write attempted")
        self.writes.append((service, account))
        data = self._read()
        data[f"{service}:{account}"] = value
        self.path.write_text(json.dumps(data, sort_keys=True), encoding="utf-8")

    def delete_password(self, service, account):
        data = self._read()
        if f"{service}:{account}" in data:
            if self.forbid_writes:
                raise AssertionError("token file deletion attempted")
            self.writes.append((service, account))
            del data[f"{service}:{account}"]
            self.path.write_text(json.dumps(data, sort_keys=True), encoding="utf-8")

    def digest(self):
        return hashlib.sha256(self.path.read_bytes()).hexdigest()


@pytest.fixture
def probes(tmp_path, monkeypatch):
    from datetime import datetime, timedelta, timezone
    import requests
    from lib import credentials

    monkeypatch.setattr(pf, "ARTHA_DIR", str(tmp_path))
    monkeypatch.setattr(pf, "_load_operational_exports", lambda: None)
    for exports in pf._CHECK_EXPORTS.values():
        for name in exports:
            monkeypatch.setitem(
                pf.__dict__, name,
                lambda *_args, _name=name, **_kwargs: pf.CheckResult(_name, "P1", True, "synthetic"),
            )
    monkeypatch.setitem(pf.__dict__, "script_health_deadline", api_checks.script_health_deadline)
    monkeypatch.setitem(pf.__dict__, "check_script_health", api_checks.check_script_health)
    monkeypatch.setattr(oauth_checks, "ARTHA_DIR", str(tmp_path))
    monkeypatch.setattr(api_checks, "SCRIPTS_DIR", str(tmp_path))
    monkeypatch.setattr(api_checks, "ARTHA_DIR", str(tmp_path))
    monkeypatch.setitem(api_checks._SUBPROCESS_ENV, "ARTHA_PREFLIGHT_READ_ONLY", "ambient")
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("USERPROFILE", str(tmp_path))
    monkeypatch.setenv("ARTHA_LOCAL_DIR", str(tmp_path / ".artha-local"))
    config = tmp_path / "config"
    config.mkdir()
    (config / "connectors.yaml").write_text(
        "connectors:\n  gmail:\n    ownership: personal\n    operation: fetch\n"
        "    auth:\n      token_file: .tokens/gmail-oauth-token.json\n"
        "    fetch:\n      handler: connectors.google_email\n"
        "    health_check:\n      handler: connectors.google_email\n"
        "      non_refreshing_auth: true\n"
        "  outlook_email_personal:\n    ownership: personal\n    operation: fetch\n"
        "    auth:\n      token_file: .tokens/msgraph-token.json\n"
        "    fetch:\n      handler: connectors.msgraph_email\n"
        "    health_check:\n      handler: connectors.msgraph_email\n", encoding="utf-8",
    )
    backend = FileKeyring(tmp_path / "tokens.json")
    monkeypatch.setattr(credentials, "system_keyring", lambda: backend)
    backend.set_password("msgraph-client-id", "artha", "synthetic-client")
    store = credentials.CredentialStore()

    def seed(expired=False):
        expiry = (datetime.now(timezone.utc) + timedelta(hours=-1 if expired else 1)).isoformat()
        store.write("google.gmail-oauth-token", {
            "token": "synthetic-google-access", "refresh_token": "synthetic-google-refresh",
            "token_uri": "https://oauth2.googleapis.com/token", "client_id": "synthetic-client",
            "client_secret": "synthetic-secret", "scopes": [], "expiry": expiry,
        })
        store.write("msgraph.personal", {
            "access_token": "synthetic-graph-access", "refresh_token": "synthetic-graph-refresh",
            "expiry": expiry, "_artha_client_id": "synthetic-client",
        })
        backend.writes.clear()

    seed()
    calls = []

    def send(_session, request, **_kwargs):
        calls.append(request.url)
        response = requests.Response()
        response.status_code = 200
        response.url = request.url
        if "openid-configuration" in request.url or "discovery/instance" in request.url:
            payload = {
                "authorization_endpoint": "https://login.microsoftonline.com/example-tenant/oauth2/v2.0/authorize",
                "token_endpoint": "https://login.microsoftonline.com/example-tenant/oauth2/v2.0/token",
                "issuer": "https://login.microsoftonline.com/example-tenant/v2.0",
                "jwks_uri": "https://login.microsoftonline.com/example-tenant/discovery/v2.0/keys",
                "tenant_discovery_endpoint": "https://login.microsoftonline.com/example-tenant/v2.0/.well-known/openid-configuration",
                "metadata": [{"preferred_network": "login.microsoftonline.com",
                              "preferred_cache": "login.microsoftonline.com",
                              "aliases": ["login.microsoftonline.com"]}],
            }
        elif request.url.endswith("/token"):
            payload = {"access_token": "synthetic-refreshed", "refresh_token": "synthetic-graph-refresh",
                       "expires_in": 3600, "token_type": "Bearer", "scope": "User.Read"}
        else:
            raise AssertionError(f"unexpected network request: {request.url}")
        response._content = json.dumps(payload).encode()
        return response

    monkeypatch.setattr(requests.sessions.Session, "send", send)
    (tmp_path / "probe.py").write_text(
        "import os\nprint(os.environ.get('ARTHA_PREFLIGHT_READ_ONLY', 'unset'))\n",
        encoding="utf-8",
    )

    def observe():
        oauth = oauth_checks.check_msgraph_token(connector_name="outlook_email_personal")
        oauth_checks.check_token_freshness("Gmail", "gmail-oauth-token.json", connector_name="gmail")
        api = api_checks.check_script_health("probe.py", [])
        assert api.passed
        return oauth.message, api.message

    return types.SimpleNamespace(observe=observe, seed=seed, backend=backend, calls=calls, store=store)


def test_library_mode_reaches_oauth_and_real_child_and_restores(probes, monkeypatch):
    observations = []

    def passive(_root):
        observations.append(probes.observe())
        return []

    def writable(*_args, **_kwargs):
        if _args[0] == "Gmail":
            observations.append(probes.observe())
        return pf.CheckResult("synthetic", "P1", True, "synthetic")

    monkeypatch.setattr("preflight.passive_checks.run_passive_checks", passive)
    monkeypatch.setitem(pf.__dict__, "check_oauth_token", writable)
    original = (pf._READ_ONLY, oauth_checks._READ_ONLY, api_checks._READ_ONLY)
    pf.run_preflight(read_only=True)
    pf.run_preflight(read_only=False, quiet=True)
    pf.run_preflight(read_only=True)

    assert "unverified" in observations[0][0]
    assert observations[0][1] == "1 ✓"
    assert "Valid for" in observations[1][0]
    assert observations[1][1] == "unset ✓"
    assert observations[2] == observations[0]
    assert (pf._READ_ONLY, oauth_checks._READ_ONLY, api_checks._READ_ONLY) == original
    assert probes.calls == []


def test_exception_restores_mode_for_next_library_call(probes, monkeypatch):
    observations = []

    def passive(_root):
        observations.append(probes.observe())
        raise RuntimeError("synthetic failure")

    def writable(*_args, **_kwargs):
        if _args[0] == "Gmail":
            observations.append(probes.observe())
        return pf.CheckResult("synthetic", "P1", True, "synthetic")

    monkeypatch.setattr("preflight.passive_checks.run_passive_checks", passive)
    monkeypatch.setitem(pf.__dict__, "check_oauth_token", writable)
    original = (pf._READ_ONLY, oauth_checks._READ_ONLY, api_checks._READ_ONLY)

    with pytest.raises(RuntimeError, match="synthetic failure"):
        pf.run_preflight(read_only=True)
    assert (pf._READ_ONLY, oauth_checks._READ_ONLY, api_checks._READ_ONLY) == original
    pf.run_preflight(read_only=False, quiet=True)
    assert observations[0][1] == "1 ✓"
    assert observations[1][1] == "unset ✓"


def test_nested_writable_call_cannot_downgrade_outer_read_only(probes, monkeypatch):
    observations = []
    nested = False

    def passive(_root):
        nonlocal nested
        observations.append(probes.observe())
        if not nested:
            nested = True
            pf.run_preflight(read_only=False, quiet=True)
            nested = False
            observations.append(probes.observe())
        return []

    monkeypatch.setattr("preflight.passive_checks.run_passive_checks", passive)

    pf.run_preflight(read_only=True)
    assert len(observations) == 3
    assert all("unverified" in oauth for oauth, _api in observations)
    assert all(api == "1 ✓" for _oauth, api in observations)


def test_outer_passive_rejects_nested_connected_probe_and_keyring(probes, monkeypatch):
    nested = False
    observations = []
    read = Mock(wraps=probes.backend.get_password)
    probe = Mock(return_value=[])
    monkeypatch.setattr(probes.backend, "get_password", read)
    monkeypatch.setattr(pf, "_run_scoped_read_only_health", probe)

    def passive(_root):
        nonlocal nested
        observations.append(oauth_checks.check_oauth_token(
            "Gmail", "gmail-oauth-token.json", connector_name="gmail",
        ))
        observations.append(oauth_checks.check_oauth_token(
            "Gmail", "gmail-oauth-token.json", connector_name="gmail", connected=True,
        ))
        if not nested:
            nested = True
            assert pf.run_preflight(read_only=True, connected=True, source_filter=["gmail"]) == []
        return []

    monkeypatch.setattr("preflight.passive_checks.run_passive_checks", passive)

    assert pf.run_preflight(read_only=True) == []
    assert len(observations) == 4
    assert all(not result.passed and "unverified" in result.message for result in observations)
    probe.assert_not_called()
    read.assert_not_called()


def test_outer_connected_restores_after_nested_passive(probes, monkeypatch):
    nested = False
    observations = []
    read = Mock(wraps=probes.backend.get_password)
    probe = Mock(return_value=[])
    monkeypatch.setattr(probes.backend, "get_password", read)
    monkeypatch.setattr(pf, "_run_scoped_read_only_health", probe)

    def oauth():
        return oauth_checks.check_oauth_token("Gmail", "gmail-oauth-token.json", connector_name="gmail")

    def passive(_root):
        nonlocal nested
        if not nested:
            nested = True
            assert pf.run_preflight(read_only=True, source_filter=["gmail"]) == []
            observations.append(oauth())
        else:
            observations.append(oauth())
        return []

    monkeypatch.setattr("preflight.passive_checks.run_passive_checks", passive)

    assert pf.run_preflight(read_only=True, connected=True, source_filter=["gmail"]) == []
    assert not observations[0].passed and "unverified" in observations[0].message
    assert observations[1].passed
    probe.assert_called_once()
    assert probe.call_args.args[0] == ["gmail"]
    assert [call.args[1] for call in read.call_args_list
            if call.args[1] == "google.gmail-oauth-token"] == ["google.gmail-oauth-token"]


def test_concurrent_library_modes_are_independent(probes, monkeypatch):
    barrier = threading.Barrier(2)
    observations = {}

    def observe(key):
        barrier.wait(timeout=10)
        observations[key] = probes.observe()

    def passive(_root):
        observe("read-only")
        return []

    def writable(*_args, **_kwargs):
        if _args[0] == "Gmail":
            observe("writable")
        return pf.CheckResult("synthetic", "P1", True, "synthetic")

    monkeypatch.setattr("preflight.passive_checks.run_passive_checks", passive)
    monkeypatch.setitem(pf.__dict__, "check_oauth_token", writable)

    with ThreadPoolExecutor(max_workers=2) as pool:
        readonly = pool.submit(pf.run_preflight, read_only=True)
        active = pool.submit(pf.run_preflight, read_only=False, quiet=True)
        readonly.result(timeout=15)
        active.result(timeout=15)

    assert "unverified" in observations["read-only"][0]
    assert observations["read-only"][1] == "1 ✓"
    assert "Valid for" in observations["writable"][0]
    assert observations["writable"][1] == "unset ✓"


def test_real_expired_tokens_only_refresh_in_writable_library_mode(probes, monkeypatch):
    import google_auth
    import setup_msgraph_oauth

    probes.seed(expired=True)
    original = probes.backend.digest()
    probes.backend.forbid_writes = True
    observed = []

    def passive(_root):
        assert google_auth.load_stored_token("gmail-oauth-token")["token"] == "synthetic-google-access"
        google = oauth_checks.check_token_freshness("Gmail", "gmail-oauth-token.json", connector_name="gmail")
        assert not google.passed and "unverified" in google.message
        observed.append(oauth_checks.check_msgraph_token(connector_name="outlook_email_personal"))
        assert probes.backend.digest() == original
        assert probes.backend.writes == []
        assert probes.calls == []
        return []

    def writable(*_args, **_kwargs):
        if _args[0] == "Gmail":
            observed.append(oauth_checks.check_msgraph_token(connector_name="outlook_email_personal"))
        return pf.CheckResult("synthetic", "P1", True, "synthetic")

    monkeypatch.setattr("preflight.passive_checks.run_passive_checks", passive)
    monkeypatch.setitem(pf.__dict__, "check_oauth_token", writable)
    pf.run_preflight(read_only=True)
    assert not observed[0].passed and "unverified" in observed[0].message
    assert probes.backend.digest() == original
    assert probes.calls == []
    with pytest.raises(AssertionError, match="token file write"):
        probes.backend.set_password("synthetic", "tripwire", "x")
    with pytest.raises(AssertionError, match="token file deletion"):
        probes.backend.delete_password("msgraph-client-id", "artha")

    probes.backend.forbid_writes = False
    pf.run_preflight(read_only=False, quiet=True)
    assert observed[1].passed
    assert setup_msgraph_oauth._load_token()["access_token"] == "synthetic-refreshed"
    assert probes.backend.digest() != original
    assert probes.backend.writes
    assert sum(url.endswith("/token") for url in probes.calls) == 1


def test_real_refresh_failure_keeps_token_bytes(probes, monkeypatch):
    import requests

    probes.seed(expired=True)
    original = probes.backend.digest()
    send = requests.sessions.Session.send

    def fail(_session, request, **kwargs):
        if not request.url.endswith("/token"):
            return send(_session, request, **kwargs)
        probes.calls.append(request.url)
        response = requests.Response()
        response.status_code = 400
        response.url = request.url
        response._content = b'{"error":"invalid_grant","error_description":"synthetic"}'
        return response

    monkeypatch.setattr(requests.sessions.Session, "send", fail)
    result = oauth_checks.check_msgraph_token(connector_name="outlook_email_personal")
    assert not result.passed and "could not be verified" in result.message
    assert probes.backend.digest() == original
    assert probes.backend.writes == []
    assert sum(url.endswith("/token") for url in probes.calls) == 1


@pytest.mark.parametrize("stale", [False, True])
def test_workiq_cache_miss_never_launches_in_read_only(tmp_path, monkeypatch, stale):
    import platform
    import shutil
    import subprocess
    from preflight import integration_checks
    from preflight._types import preflight_mode

    receipt = tmp_path / "receipt.json"
    if stale:
        receipt.write_text(json.dumps({
            "available": True, "auth_valid": True, "platform": "Windows",
            "checked_at": "2000-01-01T00:00:00+00:00",
        }), encoding="utf-8")
    original = receipt.read_bytes() if stale else None
    monkeypatch.setattr(integration_checks, "ARTHA_DIR", str(tmp_path))
    monkeypatch.setattr(integration_checks, "WORKIQ_CACHE_FILE", str(receipt))
    monkeypatch.setattr(platform, "system", lambda: "Windows")
    monkeypatch.setattr(shutil, "which", lambda *_args, **_kwargs: "npx")
    def unavailable_registry(*_args):
        raise OSError("synthetic registry unavailable")
    monkeypatch.setitem(sys.modules, "winreg", types.SimpleNamespace(
        HKEY_LOCAL_MACHINE=1, HKEY_CURRENT_USER=2, OpenKey=unavailable_registry,
    ))
    from lib import workiq_health
    writer = Mock()
    monkeypatch.setattr(workiq_health, "write_receipt", writer)
    launches = Mock(side_effect=AssertionError("subprocess launched in read-only"))
    monkeypatch.setattr(subprocess, "Popen", launches)

    with preflight_mode(True):
        result = integration_checks.check_workiq()
    assert not result.passed
    assert result.status == "unknown"
    assert "unverified" in result.message.lower()
    launches.assert_not_called()
    writer.assert_not_called()
    assert (receipt.read_bytes() if receipt.exists() else None) == original

    process = MagicMock()
    process.__enter__.return_value = process
    process.communicate.return_value = ("synthetic", "")
    process.poll.return_value = 0
    process.returncode = 0
    launches.side_effect = None
    launches.return_value = process
    with preflight_mode(False):
        writable = integration_checks.check_workiq()
    assert writable.passed
    launches.assert_called_once()
    writer.assert_called_once_with(receipt, available=True, auth_valid=True)


def test_request_mode_reaches_other_effect_guards(tmp_path, monkeypatch):
    import os
    import shutil

    from preflight import integration_checks, runtime_checks, state_checks, vault_checks
    from preflight._types import preflight_mode

    state = tmp_path / "state"
    state.mkdir()
    monkeypatch.setattr(state_checks, "STATE_DIR", str(state))
    monkeypatch.setattr(state_checks, "ARTHA_DIR", str(tmp_path))
    monkeypatch.setattr(runtime_checks, "ARTHA_DIR", str(tmp_path))
    monkeypatch.setattr(integration_checks, "ARTHA_DIR", str(tmp_path))
    lock = tmp_path / "lock"
    monkeypatch.setattr(vault_checks, "LOCK_FILE", str(lock))
    writer = Mock(side_effect=AssertionError("unexpected write"))
    monkeypatch.setitem(sys.modules, "mcp_discovery", types.SimpleNamespace(
        discover_mcp=lambda _root: {}, write_discovery=writer,
    ))
    monkeypatch.setitem(sys.modules, "skill_index", types.SimpleNamespace(
        build_skill_index=lambda _root: {}, write_skill_index=writer,
    ))
    monkeypatch.setitem(sys.modules, "action_bridge", types.SimpleNamespace(
        get_bridge_dir=lambda _root: tmp_path / "bridge",
        detect_role=lambda _config: "mac",
        check_health_staleness=writer,
        load_artha_config=writer,
    ))
    config = tmp_path / "config"
    config.mkdir()
    (config / "artha_config.yaml").write_text(
        "multi_machine:\n  bridge_enabled: true\nharness:\n  actions:\n    enabled: true\n",
        encoding="utf-8",
    )
    (config / "channels.yaml").write_text("{}\n", encoding="utf-8")
    shutil.copy2(_ROOT / "config" / "actions.yaml", config / "actions.yaml")
    import foundation
    monkeypatch.setitem(foundation.get_config(), "CONFIG_DIR", config)
    with preflight_mode(True):
        assert "suppressed" in state_checks.check_state_directory().message
        assert not state_checks.check_state_templates(auto_fix=True).passed
        assert not state_checks.check_open_items(auto_fix=True).passed
        assert "suppressed" in state_checks.check_briefings_directory().message
        state_checks._write_audit_event_sc("synthetic", {})
        assert "unavailable" in runtime_checks.check_guardrails_yaml(force_no_guardrails=True).message
        runtime_checks._audit_guardrail_force_override("synthetic")
        assert runtime_checks.check_mcp_discovery().passed
        assert runtime_checks.check_skill_index().passed
        assert "suppressed" in runtime_checks.check_cleanup_partials().message
        assert "suppressed" in runtime_checks.check_evidence_lake_ttl().message
        runtime_checks._clear_stale_pipeline_checkpoint()
        runtime_checks._compact_health_check()
        runtime_checks._write_device_context()
        assert "suppressed" in integration_checks.check_bridge_health().message
        assert "suppressed" in integration_checks.check_action_handlers().message
        lock.write_text('{"pid": 0}', encoding="utf-8")
        os.utime(lock, (1, 1))
        assert "suppressed" in vault_checks.check_vault_lock().message
        lock.write_text('{"pid": 0}', encoding="utf-8")
        os.utime(lock, None)
        assert "cannot be cleared" in vault_checks.check_vault_lock(auto_fix=True).message
        assert lock.exists()

    expired = Mock(return_value=0)
    monkeypatch.setitem(sys.modules, "action_executor", types.SimpleNamespace(
        ActionExecutor=lambda _root: types.SimpleNamespace(
            expire_stale=expired, run_health_checks=lambda: {},
        ),
    ))
    with preflight_mode(False):
        assert integration_checks.check_action_handlers().passed
    expired.assert_called_once()
    writer.assert_not_called()
