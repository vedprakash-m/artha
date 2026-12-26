"""Credential selection must bind to the named connector before keyring access."""

import json
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock
from urllib.parse import parse_qs

import keyring
import pytest
from keyring.backend import KeyringBackend

import preflight
from preflight import oauth_checks


@pytest.fixture
def credential_registry(tmp_path, monkeypatch):
    config = tmp_path / "config"
    config.mkdir()
    registry = config / "connectors.yaml"
    connectors = {
        "gmail": {
            "enabled": True, "ownership": "personal", "operation": "fetch",
            "auth": {"token_file": ".tokens/gmail-oauth-token.json"},
            "fetch": {"handler": "connectors.google_email"},
            "health_check": {"handler": "connectors.google_email", "non_refreshing_auth": True},
        },
        "outlook_email_personal": {
            "enabled": True, "ownership": "personal", "operation": "fetch",
            "auth": {"token_file": ".tokens/msgraph-token.json"},
            "fetch": {"handler": "connectors.msgraph_email"},
            "health_check": {"handler": "connectors.msgraph_email"},
        },
    }
    monkeypatch.setattr(oauth_checks, "ARTHA_DIR", str(tmp_path))

    def save():
        registry.write_text(json.dumps({"connectors": connectors}), encoding="utf-8")

    save()
    return connectors, save


class _Keyring(KeyringBackend):
    priority = 1

    def __init__(self):
        self.values = {}
        self.events = []

    def get_password(self, service, account):
        self.events.append(("get", service, account))
        return self.values.get((service, account))

    def set_password(self, service, account, value):
        self.events.append(("set", service, account))
        self.values[service, account] = value

    def delete_password(self, service, account):
        self.events.append(("delete", service, account))
        self.values.pop((service, account), None)


_Keyring.__module__ = "keyring.backends.windows"


@pytest.fixture
def keyring_only(tmp_path, monkeypatch, keyring_backend_guard):
    import google_auth
    from catchup_core import crypto
    from lib.credentials import CredentialStore

    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("USERPROFILE", str(tmp_path))
    monkeypatch.setenv("ARTHA_LOCAL_DIR", str(tmp_path / ".artha-local"))
    monkeypatch.setattr(google_auth, "_STATUS_FILE", str(tmp_path / "oauth-status.json"))
    backend = _Keyring()
    monkeypatch.setattr(crypto, "_action_keyring", None)
    keyring.set_keyring(backend)
    yield CredentialStore(), backend


def _google_token(token="synthetic-original", scopes=None):
    from google_auth import GMAIL_READ_ONLY_SCOPES

    return {
        "token": token, "refresh_token": "synthetic-refresh",
        "token_uri": "https://oauth2.googleapis.com/token", "client_id": "synthetic-client",
        "client_secret": "synthetic-secret", "scopes": list(GMAIL_READ_ONLY_SCOPES if scopes is None else scopes),
        "expiry": (datetime.now(timezone.utc) - timedelta(hours=1)).isoformat(),
    }


def _transport(monkeypatch, scopes, *, failure=False):
    import google_auth

    calls = []

    def request(**kwargs):
        calls.append(kwargs)
        if failure:
            raise RuntimeError("synthetic transport failure")
        payload = {"access_token": "synthetic-refreshed", "expires_in": 3600}
        if scopes is not None:
            payload["scope"] = " ".join(scopes)
        return SimpleNamespace(status=200, data=json.dumps(payload).encode())

    monkeypatch.setattr(google_auth, "Request", lambda: request)
    return calls


def _graph_token(token="synthetic-original"):
    return {
        "access_token": token, "refresh_token": "synthetic-refresh",
        "expiry": (datetime.now(timezone.utc) - timedelta(hours=1)).isoformat(),
        "_artha_client_id": "synthetic-client",
    }


def _forbid_token_metadata(monkeypatch):
    original = Path.lstat

    def lstat(path, *args, **kwargs):
        if ".tokens" in path.parts:
            raise AssertionError("token file metadata accessed")
        return original(path, *args, **kwargs)

    monkeypatch.setattr(Path, "lstat", lstat)


@pytest.mark.parametrize("read_only", [False, True])
@pytest.mark.parametrize("check", [oauth_checks.check_oauth_token, oauth_checks.check_token_freshness])
def test_gmail_cannot_access_a_different_google_token(monkeypatch, credential_registry, read_only, check):
    monkeypatch.setattr(preflight, "_READ_ONLY", read_only)
    read = Mock(side_effect=AssertionError("token read reached"))
    write = Mock(side_effect=AssertionError("token write reached"))
    monkeypatch.setattr("google_auth.load_stored_token", read)
    monkeypatch.setattr("google_auth.validate_token_freshness", write)
    result = check("Gmail", "gcal-oauth-token.json", connector_name="gmail")
    assert not result.passed
    read.assert_not_called()
    write.assert_not_called()


@pytest.mark.parametrize("read_only", [False, True])
@pytest.mark.parametrize("connector_name", ["gmail", "outlook_email_personal"])
def test_eligible_connector_cannot_access_mismatched_graph_token(monkeypatch, credential_registry, read_only, connector_name):
    connectors, save = credential_registry
    if connector_name == "outlook_email_personal":
        connectors[connector_name]["auth"]["token_file"] = ".tokens/msgraph-work-token.json"
        save()
    monkeypatch.setattr(preflight, "_READ_ONLY", read_only)
    read = Mock(side_effect=AssertionError("token read reached"))
    write = Mock(side_effect=AssertionError("token write reached"))
    monkeypatch.setattr("setup_msgraph_oauth._load_token", read)
    monkeypatch.setattr("setup_msgraph_oauth.ensure_valid_token", write)
    result = oauth_checks.check_msgraph_token(connector_name=connector_name)
    assert not result.passed
    read.assert_not_called()
    write.assert_not_called()


@pytest.mark.parametrize("read_only", [False, True])
def test_named_connector_without_declared_token_refuses_before_access(monkeypatch, credential_registry, read_only):
    connectors, save = credential_registry
    del connectors["gmail"]["auth"]
    del connectors["outlook_email_personal"]["auth"]
    save()
    monkeypatch.setattr(preflight, "_READ_ONLY", read_only)
    google_read = Mock(side_effect=AssertionError("Google token read reached"))
    graph_read = Mock(side_effect=AssertionError("Graph token read reached"))
    graph_write = Mock(side_effect=AssertionError("Graph token write reached"))
    monkeypatch.setattr("google_auth.load_stored_token", google_read)
    monkeypatch.setattr("setup_msgraph_oauth._load_token", graph_read)
    monkeypatch.setattr("setup_msgraph_oauth.ensure_valid_token", graph_write)
    assert not oauth_checks.check_oauth_token("Gmail", "gmail-oauth-token.json", connector_name="gmail").passed
    assert not oauth_checks.check_msgraph_token(connector_name="outlook_email_personal").passed
    google_read.assert_not_called()
    graph_read.assert_not_called()
    graph_write.assert_not_called()


def test_matching_google_alias_reaches_only_declared_record(monkeypatch, credential_registry):
    monkeypatch.setattr(preflight, "_READ_ONLY", False)
    read = Mock(return_value=None)
    monkeypatch.setattr("google_auth.load_stored_token", read)
    result = oauth_checks.check_oauth_token("Gmail", "gmail-token.json", connector_name="gmail")
    assert not result.passed and "missing" in result.message
    read.assert_called_once_with("gmail-oauth-token")


def test_bound_google_refresh_is_writable_only(monkeypatch, credential_registry):
    from google_auth import GMAIL_READ_ONLY_SCOPES

    connectors, save = credential_registry
    del connectors["gmail"]["health_check"]["non_refreshing_auth"]
    save()
    read = Mock(side_effect=AssertionError("token read reached"))
    write = Mock(return_value={"ok": True, "message": "synthetic", "refreshed": True})
    monkeypatch.setattr("google_auth.load_stored_token", read)
    monkeypatch.setattr("google_auth.validate_token_freshness", write)
    monkeypatch.setattr(preflight, "_READ_ONLY", True)
    assert not oauth_checks.check_token_freshness("Gmail", "gmail-token.json", connector_name="gmail",
                                                  connected=True).passed
    read.assert_not_called()
    write.assert_not_called()
    monkeypatch.setattr(preflight, "_READ_ONLY", False)
    result = oauth_checks.check_token_freshness("Gmail", "gmail-token.json", connector_name="gmail")
    assert result.passed and "refreshed" in result.message
    write.assert_called_once_with(
        token_service="gmail-oauth-token", warn_seconds=oauth_checks.TOKEN_EXPIRY_WARN_SECONDS,
        proactive_refresh=True, scopes=GMAIL_READ_ONLY_SCOPES,
    )


@pytest.mark.parametrize("check", [oauth_checks.check_oauth_token, oauth_checks.check_token_freshness])
def test_google_resolves_alias_once_and_reuses_authorized_service(monkeypatch, credential_registry, check):
    from google_auth import GMAIL_READ_ONLY_SCOPES
    from lib import auth

    monkeypatch.setattr(preflight, "_READ_ONLY", False)
    resolver = Mock(wraps=auth.resolve_google_token_service)
    monkeypatch.setattr(auth, "resolve_google_token_service", resolver)
    read = Mock(return_value=None)
    freshness = Mock(return_value={"ok": True, "message": "synthetic"})
    monkeypatch.setattr("google_auth.load_stored_token", read)
    monkeypatch.setattr("google_auth.validate_token_freshness", freshness)
    check("Gmail", "gmail-token.json", connector_name="gmail")
    resolver.assert_called_once_with("gmail-oauth-token.json")
    if check is oauth_checks.check_oauth_token:
        read.assert_called_once_with("gmail-oauth-token")
    else:
        freshness.assert_called_once_with(
            token_service="gmail-oauth-token", warn_seconds=oauth_checks.TOKEN_EXPIRY_WARN_SECONDS,
            proactive_refresh=True, scopes=GMAIL_READ_ONLY_SCOPES,
        )


@pytest.mark.parametrize("connector, service, token, display", [
    ("gmail", "gmail-oauth-token", "gmail-token.json", "Gmail"),
    ("google_calendar", "gcal-oauth-token", "gcal-token.json", "Calendar"),
])
def test_flagged_google_fetch_binding_refreshes_only_in_writable_mode(
    monkeypatch, credential_registry, keyring_only, connector, service, token, display,
):
    import google_auth

    connectors, save = credential_registry
    if connector == "google_calendar":
        connectors[connector] = {
            "enabled": True, "ownership": "personal", "operation": "fetch",
            "auth": {"token_file": ".tokens/gcal-token.json"},
            "fetch": {"handler": "connectors.google_calendar"},
            "health_check": {"non_refreshing_auth": True},
        }
    else:
        del connectors[connector]["health_check"]["handler"]
    save()
    store, backend = keyring_only
    scopes = google_auth.GMAIL_READ_ONLY_SCOPES if connector == "gmail" else google_auth.CALENDAR_READ_ONLY_SCOPES
    store.write("google." + service, _google_token(scopes=scopes))
    store.write("google." + ("gcal-oauth-token" if connector == "gmail" else "gmail-oauth-token"),
                _google_token("other-connector"))
    backend.events.clear()
    monkeypatch.setattr(preflight, "_READ_ONLY", True)
    calls = _transport(monkeypatch, scopes)
    result = oauth_checks.check_token_freshness(display, token, connector_name=connector)
    assert not result.passed and "unverified" in result.message
    assert backend.events == []
    result = oauth_checks.check_token_freshness(display, token, connector_name=connector, connected=True)
    assert not result.passed and "expired" in result.message
    assert all(event[0] == "get" for event in backend.events)
    assert calls == []

    monkeypatch.setattr(preflight, "_READ_ONLY", False)
    backend.events.clear()
    result = oauth_checks.check_token_freshness(display, token, connector_name=connector)
    assert result.passed and "refreshed" in result.message
    assert len(calls) == 1
    assert parse_qs(calls[0]["body"].decode())["scope"] == [" ".join(scopes)]
    written = [event[2] for event in backend.events if event[0] == "set"]
    assert "google." + service in written
    assert all(key == "google." + service or key.startswith("google." + service + ".") for key in written)
    assert store.read("google." + service)["token"] == "synthetic-refreshed"
    assert store.read("google." + service)["scopes"] == scopes


@pytest.mark.parametrize("connector, service, token, display", [
    ("gmail", "gmail-oauth-token", "gmail-token.json", "Gmail"),
    ("google_calendar", "gcal-oauth-token", "gcal-token.json", "Calendar"),
])
@pytest.mark.parametrize("mismatch", ["stored-broad", "stored-missing", "returned-broad", "returned-missing",
                                     "returned-omitted"])
def test_google_refresh_rejects_scope_mismatch_without_writing(
    monkeypatch, credential_registry, keyring_only, connector, service, token, display, mismatch,
):
    import google_auth

    connectors, save = credential_registry
    if connector == "google_calendar":
        connectors[connector] = {
            "enabled": True, "ownership": "personal", "operation": "fetch",
            "auth": {"token_file": ".tokens/gcal-token.json"},
            "fetch": {"handler": "connectors.google_calendar"},
            "health_check": {"non_refreshing_auth": True},
        }
    save()
    scopes = google_auth.GMAIL_READ_ONLY_SCOPES if connector == "gmail" else google_auth.CALENDAR_READ_ONLY_SCOPES
    stored = list(scopes)
    returned = list(scopes)
    if mismatch == "stored-broad":
        stored += google_auth.DRIVE_SCOPES
    elif mismatch == "stored-missing":
        stored = []
    elif mismatch == "returned-broad":
        returned += google_auth.DRIVE_SCOPES
    elif mismatch == "returned-missing":
        returned = []
    elif mismatch == "returned-omitted":
        returned = None
    store, backend = keyring_only
    store.write("google." + service, _google_token(scopes=stored))
    backend.events.clear()
    monkeypatch.setattr(preflight, "_READ_ONLY", False)
    calls = _transport(monkeypatch, returned)
    result = oauth_checks.check_token_freshness(display, token, connector_name=connector)
    assert not result.passed
    assert result.reason == "credential_refresh_failed"
    assert result.message == "credential_refresh_failed: scope mismatch"
    assert len(calls) == (0 if mismatch.startswith("stored") else 1)
    if calls:
        assert parse_qs(calls[0]["body"].decode())["scope"] == [" ".join(scopes)]
    assert not any(event[0] == "set" for event in backend.events)
    assert store.read("google." + service)["token"] == "synthetic-original"


def test_google_refresh_checks_locked_revision_not_earlier_snapshot(monkeypatch, credential_registry, keyring_only):
    import google_auth

    store, backend = keyring_only
    store.write("google.gmail-oauth-token", _google_token(scopes=google_auth.GMAIL_SCOPES))
    monkeypatch.setattr(google_auth, "_load_token", lambda _: google_auth._credentials_from_info(_google_token()))
    monkeypatch.setattr(preflight, "_READ_ONLY", False)
    calls = _transport(monkeypatch, google_auth.GMAIL_READ_ONLY_SCOPES)
    backend.events.clear()
    result = oauth_checks.check_token_freshness("Gmail", "gmail-token.json", connector_name="gmail")
    assert result.reason == "credential_refresh_failed"
    assert result.message == "credential_refresh_failed: scope mismatch"
    assert calls == []
    assert not any(event[0] == "set" for event in backend.events)


@pytest.mark.parametrize("failure", ["exception", "missing_grant"])
def test_google_refresh_failure_is_named_and_does_not_write(
    monkeypatch, credential_registry, keyring_only, failure,
):
    import google_auth

    store, backend = keyring_only
    token = _google_token()
    if failure == "missing_grant":
        token.pop("refresh_token")
    store.write("google.gmail-oauth-token", token)
    backend.events.clear()
    monkeypatch.setattr(preflight, "_READ_ONLY", False)
    calls = _transport(monkeypatch, google_auth.GMAIL_READ_ONLY_SCOPES, failure=True)
    result = oauth_checks.check_token_freshness("Gmail", "gmail-token.json", connector_name="gmail")
    assert not result.passed
    assert result.reason == "credential_refresh_failed"
    assert not any(event[0] == "set" for event in backend.events)
    assert len(calls) == (1 if failure == "exception" else 0)


def test_keyring_only_google_refresh_uses_pinned_key(monkeypatch, credential_registry, keyring_only, tmp_path):
    import google_auth

    connectors, save = credential_registry
    del connectors["gmail"]["health_check"]["non_refreshing_auth"]
    save()
    store, backend = keyring_only
    store.write("google.gmail-oauth-token", _google_token())
    store.write("google.gcal-oauth-token", _google_token("synthetic-calendar"))
    backend.events.clear()
    monkeypatch.setattr(preflight, "_READ_ONLY", False)
    _forbid_token_metadata(monkeypatch)

    calls = _transport(monkeypatch, google_auth.GMAIL_READ_ONLY_SCOPES)
    result = oauth_checks.check_token_freshness("Gmail", "gmail-token.json", connector_name="gmail")

    assert result.passed and "refreshed" in result.message
    assert len(calls) == 1
    assert not (tmp_path / ".tokens").exists()
    assert any(event[0] == "set" and event[2] == "google.gmail-oauth-token" for event in backend.events)
    assert not any(event[2].startswith("google.gcal") for event in backend.events)
    assert store.read("google.gmail-oauth-token")["token"] == "synthetic-refreshed"


def test_keyring_only_graph_alias_refreshes_pinned_personal_key(monkeypatch, credential_registry, keyring_only, tmp_path):
    import msal
    from lib import auth

    connectors, save = credential_registry
    connectors["outlook_email_personal"]["auth"]["token_file"] = ".tokens/msgraph-personal-token.json"
    save()
    resolver = Mock(wraps=auth.resolve_msgraph_token_service)
    monkeypatch.setattr(auth, "resolve_msgraph_token_service", resolver)
    store, backend = keyring_only
    store.write("msgraph.personal", _graph_token())
    store.write("msgraph.work", _graph_token("synthetic-work"))
    backend.events.clear()
    monkeypatch.setattr(preflight, "_READ_ONLY", False)
    _forbid_token_metadata(monkeypatch)
    monkeypatch.setattr(msal.PublicClientApplication, "__init__", lambda self, *args, **kwargs: None)
    monkeypatch.setattr(msal.PublicClientApplication, "acquire_token_by_refresh_token",
                        lambda self, **kwargs: {"access_token": "synthetic-refreshed", "expires_in": 3600})

    result = oauth_checks.check_msgraph_token(connector_name="outlook_email_personal")

    assert result.passed and "refreshed" in result.message
    resolver.assert_called_once_with("msgraph-personal-token.json")
    assert not (tmp_path / ".tokens").exists()
    assert any(event[0] == "set" and event[2] == "msgraph.personal" for event in backend.events)
    assert not any(event[2].startswith("msgraph.work") for event in backend.events)
    assert store.read("msgraph.personal")["access_token"] == "synthetic-refreshed"


@pytest.mark.parametrize("provider", ["google", "graph"])
def test_keyring_only_read_only_refuses_before_backend_access(monkeypatch, credential_registry, keyring_only, provider):
    connectors, save = credential_registry
    del connectors["gmail"]["health_check"]["non_refreshing_auth"]
    save()
    store, backend = keyring_only
    store.write("google.gmail-oauth-token", _google_token())
    store.write("msgraph.personal", _graph_token())
    backend.events.clear()
    monkeypatch.setattr(preflight, "_READ_ONLY", True)
    _forbid_token_metadata(monkeypatch)

    if provider == "google":
        result = oauth_checks.check_token_freshness("Gmail", "gmail-token.json", connector_name="gmail", connected=True)
    else:
        result = oauth_checks.check_msgraph_token(connector_name="outlook_email_personal", connected=True)

    assert not result.passed and "non-refreshing" in result.message
    assert backend.events == []


@pytest.mark.parametrize("provider", ["google_structure", "google_freshness", "graph"])
def test_keyring_only_passive_read_only_never_reads(monkeypatch, credential_registry, keyring_only, provider):
    store, backend = keyring_only
    store.write("google.gmail-oauth-token", _google_token())
    store.write("msgraph.personal", _graph_token())
    backend.events.clear()
    monkeypatch.setattr(preflight, "_READ_ONLY", True)
    _forbid_token_metadata(monkeypatch)

    if provider == "google_structure":
        result = oauth_checks.check_oauth_token("Gmail", "gmail-token.json", connector_name="gmail")
    elif provider == "google_freshness":
        result = oauth_checks.check_token_freshness("Gmail", "gmail-token.json", connector_name="gmail")
    else:
        result = oauth_checks.check_msgraph_token(connector_name="outlook_email_personal")

    assert not result.passed and "unverified" in result.message
    assert backend.events == []


@pytest.mark.parametrize("provider", ["google_structure", "google_freshness", "graph"])
def test_keyring_only_connected_read_only_reads_pinned_record_once(monkeypatch, credential_registry, keyring_only, provider):
    connectors, save = credential_registry
    connectors["outlook_email_personal"]["health_check"]["non_refreshing_auth"] = True
    save()
    store, backend = keyring_only
    google = _google_token()
    google["expiry"] = (datetime.now(timezone.utc) + timedelta(hours=1)).isoformat()
    graph = _graph_token()
    graph["expiry"] = google["expiry"]
    store.write("google.gmail-oauth-token", google)
    store.write("msgraph.personal", graph)
    backend.events.clear()
    monkeypatch.setattr(preflight, "_READ_ONLY", True)
    refresh = Mock(side_effect=AssertionError("refresh reached"))
    monkeypatch.setattr("google_auth._refresh_existing", refresh)
    monkeypatch.setattr("setup_msgraph_oauth.ensure_valid_token", refresh)
    _forbid_token_metadata(monkeypatch)

    if provider == "google_structure":
        result = oauth_checks.check_oauth_token("Gmail", "gmail-token.json", connector_name="gmail", connected=True)
        key = "google.gmail-oauth-token"
    elif provider == "google_freshness":
        result = oauth_checks.check_token_freshness("Gmail", "gmail-token.json", connector_name="gmail", connected=True)
        key = "google.gmail-oauth-token"
    else:
        result = oauth_checks.check_msgraph_token(connector_name="outlook_email_personal", connected=True)
        key = "msgraph.personal"

    assert result.passed
    assert [event for event in backend.events if event[0] == "get" and event[2] == key] == [
        ("get", "artha.credentials.v1", key),
    ]
    assert all(event[0] == "get" and event[2].startswith(key + ".chunk.") for event in backend.events
               if event[2] != key)
    refresh.assert_not_called()


def test_graph_refresh_never_reads_separate_client_key(monkeypatch, credential_registry, keyring_only):
    import msal

    store, backend = keyring_only
    token = _graph_token()
    token["_artha_client_id"] = "synthetic-pinned-client"
    store.write("msgraph.personal", token)
    backend.values[("msgraph-client-id", "artha")] = "synthetic-different-client"
    backend.events.clear()
    monkeypatch.setattr(preflight, "_READ_ONLY", False)
    seen = []
    monkeypatch.setattr(msal.PublicClientApplication, "__init__", lambda self, client_id, **kwargs: seen.append(client_id))
    monkeypatch.setattr(msal.PublicClientApplication, "acquire_token_by_refresh_token",
                        lambda self, **kwargs: {"access_token": "synthetic-refreshed", "expires_in": 3600})

    result = oauth_checks.check_msgraph_token(connector_name="outlook_email_personal")

    assert result.passed
    assert seen == ["synthetic-pinned-client"]
    assert not any(event[1] == "msgraph-client-id" for event in backend.events)


def test_graph_refresh_refuses_missing_pinned_client_id(monkeypatch, credential_registry, keyring_only):
    store, backend = keyring_only
    token = _graph_token()
    del token["_artha_client_id"]
    store.write("msgraph.personal", token)
    backend.values[("msgraph-client-id", "artha")] = "synthetic-different-client"
    backend.events.clear()
    monkeypatch.setattr(preflight, "_READ_ONLY", False)
    refresh = Mock(side_effect=AssertionError("refresh reached"))
    monkeypatch.setattr("setup_msgraph_oauth._acquire_token_silent", refresh)
    monkeypatch.setattr("detect_environment.detect", Mock(return_value=Mock(capabilities={"network_microsoft": True})))

    result = oauth_checks.check_msgraph_token(connector_name="outlook_email_personal")

    assert not result.passed
    assert not any(event[1] == "msgraph-client-id" or event[0] == "set" for event in backend.events)
    refresh.assert_not_called()


@pytest.mark.parametrize("check", [oauth_checks.check_oauth_token, oauth_checks.check_token_freshness])
def test_keyring_only_unknown_alias_refuses(monkeypatch, credential_registry, keyring_only, check):
    connectors, save = credential_registry
    connectors["gmail"]["auth"]["token_file"] = ".tokens/gmail.json"
    save()
    store, backend = keyring_only
    store.write("google.gmail-oauth-token", _google_token())
    backend.events.clear()
    monkeypatch.setattr(preflight, "_READ_ONLY", False)
    _forbid_token_metadata(monkeypatch)

    result = check("Gmail", "gmail.json", connector_name="gmail")

    assert not result.passed
    assert backend.events == []


def test_keyring_only_connector_a_cannot_read_key_b(monkeypatch, credential_registry, keyring_only):
    store, backend = keyring_only
    store.write("google.gmail-oauth-token", _google_token())
    store.write("google.gcal-oauth-token", _google_token("synthetic-calendar"))
    backend.events.clear()
    monkeypatch.setattr(preflight, "_READ_ONLY", False)
    _forbid_token_metadata(monkeypatch)

    result = oauth_checks.check_oauth_token("Gmail", "gcal-token.json", connector_name="gmail")

    assert not result.passed
    assert backend.events == []


def test_keyring_only_google_structure_uses_pinned_key(monkeypatch, credential_registry, keyring_only):
    store, backend = keyring_only
    store.write("google.gmail-oauth-token", _google_token())
    store.write("google.gcal-oauth-token", _google_token("synthetic-calendar"))
    backend.events.clear()
    monkeypatch.setattr(preflight, "_READ_ONLY", False)
    _forbid_token_metadata(monkeypatch)

    result = oauth_checks.check_oauth_token("Gmail", "gmail-token.json", connector_name="gmail")

    assert result.passed
    assert any(event[0] == "get" and event[2] == "google.gmail-oauth-token" for event in backend.events)
    assert not any(event[2].startswith("google.gcal") for event in backend.events)


@pytest.mark.parametrize("alias", [".tokens/msgraph-work-token.json", ".tokens/unknown-token.json"])
def test_keyring_only_graph_refuses_other_or_unknown_key(monkeypatch, credential_registry, keyring_only, alias):
    connectors, save = credential_registry
    connectors["outlook_email_personal"]["auth"]["token_file"] = alias
    save()
    store, backend = keyring_only
    store.write("msgraph.personal", _graph_token())
    store.write("msgraph.work", _graph_token("synthetic-work"))
    backend.events.clear()
    monkeypatch.setattr(preflight, "_READ_ONLY", False)
    _forbid_token_metadata(monkeypatch)

    result = oauth_checks.check_msgraph_token(connector_name="outlook_email_personal")

    assert not result.passed
    assert backend.events == []


def test_writable_explicit_false_allows_bound_refresh(monkeypatch, credential_registry):
    from google_auth import GMAIL_READ_ONLY_SCOPES

    connectors, save = credential_registry
    connectors["gmail"]["health_check"]["non_refreshing_auth"] = False
    save()
    monkeypatch.setattr(preflight, "_READ_ONLY", False)
    refresh = Mock(return_value={"ok": True, "message": "synthetic", "refreshed": True})
    monkeypatch.setattr("google_auth.validate_token_freshness", refresh)

    assert oauth_checks.check_token_freshness("Gmail", "gmail-token.json", connector_name="gmail").passed
    refresh.assert_called_once_with(token_service="gmail-oauth-token", warn_seconds=oauth_checks.TOKEN_EXPIRY_WARN_SECONDS,
                                    proactive_refresh=True, scopes=GMAIL_READ_ONLY_SCOPES)
