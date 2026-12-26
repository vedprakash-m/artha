"""Graph readiness must validate the credential, not just its expiry field."""
from datetime import datetime, timedelta, timezone
from unittest.mock import Mock

import pytest

import preflight
from preflight import oauth_checks
import setup_msgraph_oauth as graph


@pytest.mark.parametrize("check", [preflight.check_msgraph_token, oauth_checks.check_msgraph_token])
@pytest.mark.parametrize("access", [None, "", 42])
def test_future_expiry_without_access_token_cannot_pass(monkeypatch, check, access, msgraph_health_registry):
    token = {"access_token": access, "expiry": (datetime.now(timezone.utc) + timedelta(hours=1)).isoformat()}
    monkeypatch.setattr(graph, "_load_token", lambda **_: token)
    monkeypatch.setattr(graph, "ensure_valid_token", Mock(side_effect=RuntimeError("synthetic unavailable")))
    import detect_environment
    monkeypatch.setattr(detect_environment, "detect", lambda **_: Mock(capabilities={"network_microsoft": True}))
    result = check(connector_name=msgraph_health_registry)
    assert not result.passed and result.severity == "P1"
    assert "unverified" in result.message


@pytest.mark.parametrize("access", [None, "", 42])
def test_expiry_only_refresh_response_cannot_pass(monkeypatch, access, msgraph_health_registry):
    expired = {"access_token": "synthetic-old", "expiry": (datetime.now(timezone.utc) - timedelta(hours=1)).isoformat()}
    monkeypatch.setattr(graph, "_load_token", lambda **_: expired)
    monkeypatch.setattr(graph, "ensure_valid_token", lambda **_: {
        "access_token": access, "expiry": (datetime.now(timezone.utc) + timedelta(hours=1)).isoformat(),
    })
    import detect_environment
    monkeypatch.setattr(detect_environment, "detect", lambda **_: Mock(capabilities={"network_microsoft": True}))
    assert not preflight.check_msgraph_token(connector_name=msgraph_health_registry).passed


@pytest.mark.parametrize("expiry", [None, "invalid"])
def test_unknown_expiry_attempts_existing_refresh(monkeypatch, expiry, msgraph_health_registry):
    token = {"access_token": "synthetic", "expiry": expiry}
    monkeypatch.setattr(graph, "_load_token", lambda **_: token)
    refresh = Mock(return_value={
        "access_token": "synthetic-refreshed",
        "expiry": (datetime.now(timezone.utc) + timedelta(hours=1)).isoformat(),
    })
    monkeypatch.setattr(graph, "ensure_valid_token", refresh)
    result = preflight.check_msgraph_token(connector_name=msgraph_health_registry)
    assert result.passed and "refreshed" in result.message
    refresh.assert_called_once()


def test_writable_unflagged_msgraph_refreshes_expired_token(monkeypatch, msgraph_health_registry):
    monkeypatch.setattr(preflight, "_READ_ONLY", False)
    token = {"access_token": "synthetic-old"}
    refreshed = {"access_token": "synthetic-new"}
    read = Mock(return_value=token)
    refresh = Mock(return_value=refreshed)
    monkeypatch.setattr(graph, "_load_token", read)
    monkeypatch.setattr(graph, "_token_lifetime", lambda value: -10 if value is token else 3600)
    monkeypatch.setattr(graph, "ensure_valid_token", refresh)

    result = preflight.check_msgraph_token(connector_name=msgraph_health_registry)

    assert result.passed and "refreshed" in result.message
    read.assert_called_once_with(token_service="msgraph.personal")
    refresh.assert_called_once_with(warn_seconds=oauth_checks.TOKEN_EXPIRY_WARN_SECONDS,
                                    token_service="msgraph.personal")


def test_read_only_unflagged_msgraph_refuses_before_token_read(monkeypatch, msgraph_health_registry):
    monkeypatch.setattr(preflight, "_READ_ONLY", True)
    read = Mock(side_effect=AssertionError("token read reached"))
    refresh = Mock(side_effect=AssertionError("token refresh reached"))
    monkeypatch.setattr(graph, "_load_token", read)
    monkeypatch.setattr(graph, "ensure_valid_token", refresh)

    result = preflight.check_msgraph_token(connector_name=msgraph_health_registry, connected=True)

    assert not result.passed and "non-refreshing" in result.message
    read.assert_not_called()
    refresh.assert_not_called()


@pytest.mark.parametrize("read_only", [False, True])
@pytest.mark.parametrize("connector_name", [None, "unknown"])
def test_unknown_or_unscoped_msgraph_refuses_before_token_read(
    monkeypatch, msgraph_health_registry, read_only, connector_name,
):
    monkeypatch.setattr(preflight, "_READ_ONLY", read_only)
    read = Mock(side_effect=AssertionError("token read reached"))
    refresh = Mock(side_effect=AssertionError("token refresh reached"))
    monkeypatch.setattr(graph, "_load_token", read)
    monkeypatch.setattr(graph, "ensure_valid_token", refresh)

    result = preflight.check_msgraph_token(connector_name=connector_name)

    assert not result.passed and "scope" in result.name
    read.assert_not_called()
    refresh.assert_not_called()
