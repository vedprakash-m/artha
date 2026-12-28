import json
import time
import types
import urllib.error
from datetime import datetime, timedelta, timezone
from unittest.mock import MagicMock

import pytest


@pytest.fixture(autouse=True)
def synthetic_health_registry(monkeypatch, tmp_path):
    import pipeline

    account = "owner@example.invalid"
    registry = tmp_path / "connectors.yaml"
    connectors = {
        "gmail": {
            "provider": "google",
            "auth": {"method": "oauth2", "token_file": "gmail-token.json"},
            "fetch": {"handler": "connectors.google_email", "account": account},
            "health_check": {"non_refreshing_auth": True},
        },
        "google_calendar": {
            "provider": "google",
            "auth": {"method": "oauth2", "token_file": "gcal-token.json"},
            "fetch": {"handler": "connectors.google_calendar", "account": account,
                      "calendar_ids": [account]},
            "health_check": {"non_refreshing_auth": True},
        },
        "drive": {
            "provider": "google",
            "ownership": "personal",
            "operation": "fetch",
            "fetch": {"handler": "connectors.google_drive", "path": "synthetic"},
            "health_check": {"handler": "connectors.google_drive", "non_refreshing_auth": True},
        },
    }
    registry.write_text(json.dumps({"connectors": connectors}), encoding="utf-8")
    monkeypatch.setattr(pipeline, "_CONNECTORS_YAML", registry)


def _credentials(scopes):
    return types.SimpleNamespace(
        token="synthetic-access-token",
        scopes=scopes,
        granted_scopes=scopes,
        expiry=datetime.now(timezone.utc).replace(tzinfo=None) + timedelta(minutes=10),
    )


def test_gmail_connected_health_uses_profile_only_and_binds_account(monkeypatch):
    import connectors.google_email as gmail
    import google_auth

    observed = {}

    def metadata(**kwargs):
        observed.update(kwargs)
        return {"emailAddress": "Owner@Example.Invalid"}

    monkeypatch.setattr(google_auth, "request_google_health_metadata", metadata)
    assert gmail.health_check(
        {"provider": "google", "token_service": "gmail-oauth-token"},
        account="owner@example.invalid", timeout=5.0,
    ) is True
    assert observed == {
        "service": "gmail", "token_service": "gmail-oauth-token",
        "account": "owner@example.invalid", "timeout": 5.0,
    }


def test_gmail_connected_health_refuses_account_mismatch(monkeypatch):
    import connectors.google_email as gmail
    import google_auth

    monkeypatch.setattr(
        google_auth, "request_google_health_metadata",
        lambda **_kwargs: {"emailAddress": "other@example.invalid"},
    )
    with pytest.raises(gmail.AuthorizationRequiredHealthError, match="account"):
        gmail.health_check(
            {"provider": "google", "token_service": "gmail-oauth-token"},
            account="owner@example.invalid", timeout=5.0,
        )


def test_calendar_connected_health_verifies_selected_id_and_owner(monkeypatch):
    import connectors.google_calendar as calendar
    import google_auth

    monkeypatch.setattr(
        google_auth, "request_google_health_metadata",
        lambda **_kwargs: {
            "id": "owner@example.invalid", "accessRole": "owner", "primary": True,
        },
    )
    assert calendar.health_check(
        {"provider": "google", "token_service": "gcal-oauth-token"},
        account="owner@example.invalid",
        calendar_id="primary", timeout=5.0,
    ) is True


@pytest.mark.parametrize(
    "entry",
    [
        {"id": "other@example.invalid", "accessRole": "owner", "primary": True},
        {"id": "owner@example.invalid", "accessRole": "reader", "primary": True},
    ],
)
def test_calendar_connected_health_refuses_unbound_scope(monkeypatch, entry):
    import connectors.google_calendar as calendar
    import google_auth

    monkeypatch.setattr(
        google_auth, "request_google_health_metadata", lambda **_kwargs: entry,
    )
    with pytest.raises(calendar.AuthorizationRequiredHealthError):
        calendar.health_check(
            {"provider": "google", "token_service": "gcal-oauth-token"},
            account="owner@example.invalid",
            calendar_id="primary", timeout=5.0,
        )


def test_google_metadata_transport_is_bounded_nonrefreshing_and_no_redirect(monkeypatch):
    import google_auth

    credential = _credentials(google_auth.GMAIL_READ_ONLY_SCOPES)
    monkeypatch.setattr(google_auth, "_load_token", lambda service: credential)
    monkeypatch.setattr(
        google_auth, "_refresh_existing",
        lambda *_args, **_kwargs: pytest.fail("refresh attempted"),
    )
    monkeypatch.setattr(
        google_auth, "check_stored_credentials",
        lambda: pytest.fail("other credentials read"),
    )

    class Response:
        def __enter__(self):
            return self

        def __exit__(self, *_args):
            return False

        def read(self, _limit=-1):
            return b'{"emailAddress":"owner@example.invalid"}'

    observed = {}

    class Opener:
        def open(self, request, timeout):
            observed["url"] = request.full_url
            observed["timeout"] = timeout
            observed["authorization"] = request.get_header("Authorization")
            return Response()

    monkeypatch.setattr(google_auth, "_build_no_redirect_opener", Opener)
    result = google_auth.request_google_health_metadata(
        service="gmail", token_service="gmail-oauth-token",
        account="owner@example.invalid", timeout=2.5,
    )
    assert result == {"emailAddress": "owner@example.invalid"}
    assert observed == {
        "url": "https://gmail.googleapis.com/gmail/v1/users/me/profile?fields=emailAddress",
        "timeout": 2.5,
        "authorization": "Bearer synthetic-access-token",
    }
    with pytest.raises(RuntimeError, match="redirect"):
        google_auth._NoRedirectHandler().redirect_request(
            None, None, None, None, None, None,
        )


def test_calendar_metadata_transport_verifies_credential_account_and_selection(monkeypatch):
    import google_auth

    credential = _credentials(google_auth.CALENDAR_READ_ONLY_SCOPES)
    monkeypatch.setattr(google_auth, "_load_token", lambda _service: credential)
    observed = []

    def read(**kwargs):
        observed.append(kwargs["url"])
        if kwargs["url"].endswith("/primary?fields=id,accessRole,primary"):
            return {"id": "owner@example.invalid", "accessRole": "owner", "primary": True}
        return {"id": "owner@example.invalid", "accessRole": "owner", "primary": True}

    monkeypatch.setattr(google_auth, "_request_read_only_json", read)
    selected = google_auth.request_google_health_metadata(
        service="calendar", token_service="gcal-oauth-token",
        account="owner@example.invalid",
        calendar_id="primary", timeout=3.0,
    )
    assert selected["id"] == "owner@example.invalid"
    assert observed == [
        "https://www.googleapis.com/calendar/v3/users/me/calendarList/"
        "primary?fields=id,accessRole,primary"
    ]


def test_calendar_metadata_uses_exact_selected_owner_id(monkeypatch):
    import google_auth

    credential = _credentials(google_auth.CALENDAR_READ_ONLY_SCOPES)
    monkeypatch.setattr(google_auth, "_load_token", lambda _service: credential)
    observed = []

    def read(**kwargs):
        observed.append(kwargs["url"])
        return {
            "id": "owner@example.invalid", "accessRole": "owner", "primary": True,
        }

    monkeypatch.setattr(google_auth, "_request_read_only_json", read)
    result = google_auth.request_google_health_metadata(
        service="calendar",
        token_service="gcal-oauth-token",
        account="owner@example.invalid",
        calendar_id="owner@example.invalid",
        timeout=1,
    )
    assert result["id"] == "owner@example.invalid"
    assert observed == [
        "https://www.googleapis.com/calendar/v3/users/me/calendarList/"
        "owner%40example.invalid?fields=id,accessRole,primary"
    ]


def test_calendar_metadata_refuses_nonprimary_without_credential_lookup(monkeypatch):
    import google_auth

    monkeypatch.setattr(
        google_auth, "_load_token",
        lambda _service: pytest.fail("out-of-scope grant lookup"),
    )
    with pytest.raises(PermissionError, match="unsupported"):
        google_auth.request_google_health_metadata(
            service="calendar", token_service="gcal-oauth-token",
            account="owner@example.invalid", calendar_id="calendar_a",
            timeout=1,
        )


@pytest.mark.parametrize(
    ("service", "token_service"),
    [
        ("gmail", "gcal-oauth-token"),
        ("calendar", "gmail-oauth-token"),
    ],
)
def test_metadata_refuses_swapped_token_service_before_lookup(
    monkeypatch, service, token_service,
):
    import google_auth

    monkeypatch.setattr(
        google_auth, "_load_token",
        lambda _service: pytest.fail("swapped grant lookup"),
    )
    with pytest.raises(PermissionError, match="does not match"):
        google_auth.request_google_health_metadata(
            service=service, token_service=token_service,
            account="owner@example.invalid",
            calendar_id="primary" if service == "calendar" else None,
            timeout=1,
        )


@pytest.mark.parametrize(
    "credentials",
    [
        types.SimpleNamespace(
            token="expired", scopes=["https://www.googleapis.com/auth/gmail.readonly"],
            granted_scopes=["https://www.googleapis.com/auth/gmail.readonly"],
            expiry=datetime.now(timezone.utc).replace(tzinfo=None) - timedelta(minutes=1),
        ),
        types.SimpleNamespace(
            token="expanded", scopes=[
                "https://www.googleapis.com/auth/gmail.readonly",
                "https://www.googleapis.com/auth/gmail.send",
            ], granted_scopes=[
                "https://www.googleapis.com/auth/gmail.readonly",
                "https://www.googleapis.com/auth/gmail.send",
            ], expiry=datetime.now(timezone.utc).replace(tzinfo=None) + timedelta(minutes=10),
        ),
    ],
)
def test_google_metadata_transport_refuses_unsupported_credentials(monkeypatch, credentials):
    import google_auth

    monkeypatch.setattr(google_auth, "_load_token", lambda _service: credentials)
    monkeypatch.setattr(
        google_auth, "_build_no_redirect_opener",
        lambda: pytest.fail("provider request reached"),
    )
    with pytest.raises((PermissionError, RuntimeError)):
        google_auth.request_google_health_metadata(
            service="gmail", token_service="gmail-oauth-token", account="owner@example.invalid", timeout=2.5,
        )


def test_scoped_nonrefreshing_auth_names_only_selected_grant(monkeypatch):
    import google_auth
    from lib.auth import load_auth_context

    reads = []
    monkeypatch.setattr(
        google_auth, "load_stored_token",
        lambda service: reads.append(service) or {"token": "synthetic"},
    )
    monkeypatch.setattr(
        google_auth, "check_stored_credentials",
        lambda: pytest.fail("all-service credential status read"),
    )
    result = load_auth_context({
        "provider": "google",
        "auth": {"method": "oauth2", "token_file": "gcal-oauth-token.json"},
    }, allow_refresh=False)
    assert result["token_service"] == "gcal-oauth-token"
    assert reads == []


@pytest.mark.parametrize(
    ("token_file", "expected"),
    [
        ("gmail-token.json", "gmail-oauth-token"),
        ("gmail-oauth-token.json", "gmail-oauth-token"),
        ("gcal-token.json", "gcal-oauth-token"),
        ("gcal-oauth-token.json", "gcal-oauth-token"),
    ],
)
def test_real_google_service_resolver_accepts_tracked_aliases(token_file, expected):
    from lib.auth import resolve_google_token_service

    expected_service = "gmail" if expected.startswith("gmail") else "gcal"
    assert resolve_google_token_service(
        token_file, expected_service=expected_service,
    ) == expected


@pytest.mark.parametrize(
    ("token_file", "expected_service"),
    [
        ("gmail-token.json", "gcal"),
        ("gcal-token.json", "gmail"),
    ],
)
def test_real_google_service_resolver_rejects_swapped_aliases(
    token_file, expected_service,
):
    from lib.auth import resolve_google_token_service

    with pytest.raises(RuntimeError, match="does not match"):
        resolve_google_token_service(token_file, expected_service=expected_service)


@pytest.mark.parametrize(
    "change",
    [
        lambda fetch, health: fetch.update(account=None),
        lambda fetch, health: fetch.update(account_ref="other@example.invalid"),
        lambda fetch, health: fetch.update(handler="connectors.google_email"),
        lambda fetch, health: fetch.update(calendar_ids=[]),
        lambda fetch, health: health.update(account="owner@example.invalid"),
        lambda fetch, health: health.update(calendar_id="primary"),
    ],
)
def test_health_worker_refuses_bad_fetch_binding_before_auth_or_provider(monkeypatch, change):
    import pipeline

    fetch = {
        "handler": "connectors.google_calendar",
        "account": "owner@example.invalid",
        "calendar_ids": ["primary"],
    }
    health = {
        "handler": "connectors.google_calendar",
        "non_refreshing_auth": True,
    }
    change(fetch, health)
    auth = pytest.fail
    monkeypatch.setattr(pipeline, "_load_handler", lambda _path: types.SimpleNamespace())
    monkeypatch.setattr(pipeline, "load_auth_context", auth)
    outcome = pipeline._run_health_worker(
        {
            "name": "google_calendar",
            "provider": "google",
            "auth": {
                "method": "oauth2",
                "token_file": "gcal-oauth-token.json",
            },
            "fetch": fetch,
            "health_check": health,
        },
        "connectors.google_calendar", time.monotonic() + 5,
        allow_refresh=False,
    )
    assert outcome["phase"] == "binding"
    assert outcome["ok"] is False


@pytest.mark.parametrize(
    "mutate",
    [
        lambda conn: conn.update(name="gmail"),
        lambda conn: conn.update(provider="microsoft"),
        lambda conn: conn["auth"].update(method="none"),
        lambda conn: conn["auth"].update(token_file="gmail-oauth-token.json"),
        lambda conn: conn["auth"].pop("token_file"),
        lambda conn: conn["health_check"].update(handler="connectors.google_email"),
    ],
)
def test_real_health_worker_refuses_swapped_google_binding_before_lookup(
    monkeypatch, mutate,
):
    import pipeline

    conn = {
        "name": "google_calendar",
        "provider": "google",
        "auth": {
            "method": "oauth2",
            "token_file": "gcal-oauth-token.json",
        },
        "fetch": {
            "handler": "connectors.google_calendar",
            "account": "owner@example.invalid",
            "calendar_ids": ["primary"],
        },
        "health_check": {
            "handler": "connectors.google_calendar",
            "non_refreshing_auth": True,
        },
    }
    mutate(conn)
    lookups = []
    monkeypatch.setattr(pipeline, "_load_handler", lambda _path: types.SimpleNamespace())
    monkeypatch.setattr(
        pipeline,
        "load_auth_context",
        lambda *_args, **_kwargs: lookups.append("credential") or pytest.fail(),
    )
    outcome = pipeline._run_health_worker(
        conn, "connectors.google_calendar", time.monotonic() + 5,
        allow_refresh=False,
    )
    assert outcome["phase"] in {"auth", "binding"}
    assert lookups == []


@pytest.mark.parametrize(
    ("handler_path", "mutate"),
    [
        (
            "connectors.synthetic",
            lambda conn: None,
        ),
        (
            "connectors.google_calendar",
            lambda conn: conn["fetch"].update(calendar_ids=["calendar_a"]),
        ),
        (
            "connectors.google_calendar",
            lambda conn: conn["health_check"].update(
                handler="connectors.google_email",
            ),
        ),
    ],
)
def test_google_worker_validates_before_handler_import_or_auth(
    monkeypatch, handler_path, mutate,
):
    import pipeline

    conn = {
        "name": "google_calendar",
        "provider": "google",
        "auth": {
            "method": "oauth2",
            "token_file": "gcal-token.json",
        },
        "fetch": {
            "handler": "connectors.google_calendar",
            "account": "owner@example.invalid",
            "calendar_ids": ["owner@example.invalid"],
        },
        "health_check": {
            "handler": "connectors.google_calendar",
            "non_refreshing_auth": True,
        },
    }
    mutate(conn)
    imports = []
    auth = []
    monkeypatch.setattr(
        pipeline, "_load_handler", lambda path: imports.append(path),
    )
    monkeypatch.setattr(
        pipeline, "load_auth_context",
        lambda *_args, **_kwargs: auth.append(True),
    )

    outcome = pipeline._run_health_worker(
        conn, handler_path, time.monotonic() + 5, allow_refresh=False,
    )

    assert outcome["phase"] == "binding"
    assert outcome["error_class"] == "PermissionError"
    assert imports == []
    assert auth == []


def test_google_pure_binding_reuses_owner_address_and_rejects_other_id():
    import pipeline

    conn = {
        "name": "google_calendar",
        "provider": "google",
        "auth": {
            "method": "oauth2",
            "token_file": "gcal-oauth-token.json",
        },
        "fetch": {
            "handler": "connectors.google_calendar",
            "account": "owner@example.invalid",
            "calendar_ids": ["owner@example.invalid"],
        },
        "health_check": {
            "handler": "connectors.google_calendar",
            "non_refreshing_auth": True,
        },
    }
    assert pipeline._google_health_binding(
        conn, "connectors.google_calendar",
    ) == {
        "account": "owner@example.invalid",
        "calendar_id": "owner@example.invalid",
    }
    conn["fetch"]["calendar_ids"] = ["calendar_a"]
    with pytest.raises(PermissionError, match="cannot prove"):
        pipeline._google_health_binding(conn, "connectors.google_calendar")


def test_unrelated_conn_plus_google_argument_refuses_before_import_or_auth(monkeypatch):
    import pipeline

    conn = {
        "name": "drive",
        "provider": "google",
        "auth": {"method": "oauth2", "token_file": "gdrive-oauth-token.json"},
        "fetch": {"handler": "connectors.google_drive"},
        "health_check": {
            "handler": "connectors.google_drive",
            "non_refreshing_auth": True,
        },
    }
    imports = []
    auth = []
    monkeypatch.setattr(
        pipeline, "_load_handler", lambda path: imports.append(path),
    )
    monkeypatch.setattr(
        pipeline, "load_auth_context",
        lambda *_args, **_kwargs: auth.append(True),
    )
    outcome = pipeline._run_health_worker(
        conn, "connectors.google_email", time.monotonic() + 5,
        allow_refresh=False,
    )
    assert outcome["phase"] == "binding"
    assert imports == []
    assert auth == []


def test_unrelated_google_provider_preserves_non_google_worker_behavior(monkeypatch):
    import pipeline
    from tests._fixtures import register_test_connectors

    register_test_connectors(monkeypatch, drive="connectors.google_drive")

    conn = {
        "name": "drive",
        "provider": "google",
        "ownership": "personal",
        "operation": "fetch",
        "fetch": {"handler": "connectors.google_drive", "path": "synthetic"},
        "health_check": {
            "handler": "connectors.google_drive",
            "non_refreshing_auth": True,
        },
    }
    imports = []
    auth = []
    handler = types.SimpleNamespace(health_check=lambda _auth, **_kwargs: True)
    monkeypatch.setattr(
        pipeline,
        "_load_handler",
        lambda path: imports.append(path) or handler,
    )
    monkeypatch.setattr(
        pipeline,
        "load_auth_context",
        lambda *_args, **_kwargs: auth.append(True) or {"provider": "google"},
    )
    outcome = pipeline._run_health_worker(
        conn, "connectors.google_drive", time.monotonic() + 5,
        allow_refresh=False,
    )
    assert outcome["ok"] is True
    assert imports == ["connectors.google_drive"]
    assert auth == [True]


def test_scoped_preflight_worker_reaches_mocked_metadata_transport(monkeypatch, tmp_path):
    import google_auth
    import pipeline
    import preflight as pf
    from connectors import google_calendar

    config = {"connectors": {"google_calendar": {
        "name": "google_calendar", "enabled": True, "surface": "personal", "run_on": "all",
        "provider": "google",
        "auth": {"method": "oauth2", "token_file": "gcal-oauth-token.json"},
        "fetch": {
            "handler": "connectors.google_calendar",
            "account": "owner@example.invalid",
            "calendar_ids": ["primary"],
        },
        "health_check": {
            "handler": "connectors.google_calendar", "non_refreshing_auth": True,
        },
    }}}
    registry = tmp_path / "connectors.yaml"
    registry.write_text(json.dumps(config), encoding="utf-8")
    monkeypatch.setattr(pipeline, "_CONNECTORS_YAML", registry)
    monkeypatch.setattr(pipeline, "load_connectors_config", lambda: config)
    monkeypatch.setattr(pipeline, "load_auth_context", lambda *_args, **_kwargs: {
        "provider": "google", "token_service": "gcal-oauth-token",
    })
    monkeypatch.setattr(pipeline, "_load_handler", lambda _path: google_calendar)
    calls = []

    def metadata(**kwargs):
        calls.append(kwargs)
        return {"id": "owner@example.invalid", "accessRole": "owner", "primary": True}

    monkeypatch.setattr(google_auth, "request_google_health_metadata", metadata)

    def in_process(
        conn, handler, deadline, *, allow_refresh=True, selected_surface="personal",
    ):
        assert selected_surface == "personal"
        outcome = pipeline._run_health_worker(
            conn, handler, deadline, allow_refresh=allow_refresh,
        )
        if outcome["ok"] is True:
            return True, None
        return False, f'{outcome["phase"]} failed ({outcome["error_class"]})'

    monkeypatch.setattr(pipeline, "_run_health_stage_bounded", in_process)
    checks = pf._run_scoped_read_only_health(
        ["google_calendar"], time.monotonic() + 5,
    )
    assert len(checks) == 1 and checks[0].passed is True
    assert calls == [{
        "service": "calendar", "token_service": "gcal-oauth-token",
        "account": "owner@example.invalid", "calendar_id": "primary",
        "timeout": pytest.approx(calls[0]["timeout"]),
    }]


@pytest.mark.parametrize(
    ("name", "handler", "token_file", "calendar_id", "expected_service"),
    [
        (
            "gmail",
            "connectors.google_email",
            "gmail-token.json",
            None,
            "gmail",
        ),
        (
            "google_calendar",
            "connectors.google_calendar",
            "gcal-token.json",
            "owner@example.invalid",
            "calendar",
        ),
    ],
)
def test_real_health_worker_accepts_alias_and_omitted_health_handler(
    monkeypatch, name, handler, token_file, calendar_id, expected_service,
):
    import google_auth
    import pipeline

    observed = []
    fetch = {
        "handler": handler,
        "account": "owner@example.invalid",
    }
    if calendar_id is not None:
        fetch["calendar_ids"] = [calendar_id]
    conn = {
        "name": name,
        "provider": "google",
        "auth": {"method": "oauth2", "token_file": token_file},
        "fetch": fetch,
        "health_check": {"non_refreshing_auth": True},
    }
    monkeypatch.setattr(
        pipeline, "_load_handler",
        lambda _path: types.SimpleNamespace(
            health_check=lambda auth_context, **kwargs: (
                observed.append((auth_context, kwargs)) or True
            ),
        ),
    )
    monkeypatch.setattr(
        pipeline, "load_auth_context", pipeline.load_auth_context,
    )
    monkeypatch.setattr(
        google_auth, "load_stored_token",
        lambda _service: {"token": "unused here"},
    )
    outcome = pipeline._run_health_worker(
        conn, handler, time.monotonic() + 5, allow_refresh=False,
    )
    assert outcome["ok"] is True
    assert observed[0][0]["token_service"].startswith(
        "gmail" if expected_service == "gmail" else "gcal",
    )
    assert observed[0][1]["account"] == "owner@example.invalid"
    if calendar_id is not None:
        assert observed[0][1]["calendar_id"] == calendar_id


def test_health_binding_never_invents_primary(monkeypatch):
    import pipeline

    conn = {
        "name": "google_calendar",
        "provider": "google",
        "auth": {
            "method": "oauth2",
            "token_file": "gcal-oauth-token.json",
        },
        "fetch": {"handler": "connectors.google_calendar", "account": "owner@example.invalid"},
        "health_check": {
            "handler": "connectors.google_calendar", "non_refreshing_auth": True,
        },
    }
    monkeypatch.setattr(pipeline, "_load_handler", lambda _path: types.SimpleNamespace())
    monkeypatch.setattr(pipeline, "load_auth_context", pytest.fail)
    outcome = pipeline._run_health_worker(
        conn, "connectors.google_calendar", time.monotonic() + 5,
        allow_refresh=False,
    )
    assert outcome["phase"] == "binding"

@pytest.mark.parametrize(
    ("auth_context", "account", "module_name"),
    [
        (None, "owner@example.invalid", "gmail"),
        ({"provider": "google", "token_service": "gmail-oauth-token"}, "", "gmail"),
        (None, "owner@example.invalid", "calendar"),
        ({"provider": "google", "token_service": "gcal-oauth-token"}, "", "calendar"),
    ],
)
def test_google_handlers_refuse_invalid_local_inputs(
    monkeypatch, auth_context, account, module_name,
):
    import google_auth

    monkeypatch.setattr(
        google_auth, "request_google_health_metadata",
        lambda **_kwargs: pytest.fail("provider request reached"),
    )
    if module_name == "gmail":
        from connectors import google_email as handler
        call = lambda: handler.health_check(auth_context, account=account)
    else:
        from connectors import google_calendar as handler
        call = lambda: handler.health_check(
            auth_context, account=account, calendar_id="primary",
        )
    with pytest.raises(handler.AuthorizationRequiredHealthError):
        call()


def test_google_handlers_translate_permission_refusal(monkeypatch):
    import google_auth
    from connectors import google_calendar, google_email

    def refused(**_kwargs):
        raise PermissionError("synthetic private detail")

    monkeypatch.setattr(google_auth, "request_google_health_metadata", refused)
    with pytest.raises(google_email.AuthorizationRequiredHealthError) as gmail_exc:
        google_email.health_check(
            {"provider": "google", "token_service": "gmail-oauth-token"},
            account="owner@example.invalid",
        )
    with pytest.raises(google_calendar.AuthorizationRequiredHealthError) as calendar_exc:
        google_calendar.health_check(
            {"provider": "google", "token_service": "gcal-oauth-token"},
            account="owner@example.invalid",
            calendar_id="primary",
        )
    assert "synthetic" not in str(gmail_exc.value)
    assert "synthetic" not in str(calendar_exc.value)


@pytest.mark.parametrize(
    ("kwargs", "match"),
    [
        ({
            "service": "gmail", "token_service": "gmail-oauth-token",
            "account": "", "timeout": 1,
        }, "account"),
        ({
            "service": "gmail", "token_service": "gmail-oauth-token",
            "account": "owner@example.invalid",
            "calendar_id": "calendar-owner", "timeout": 1,
        }, "invalid"),
        ({
            "service": "calendar", "token_service": "gcal-oauth-token",
            "account": "owner@example.invalid", "timeout": 1,
        }, "selection"),
        ({
            "service": "drive", "token_service": "gmail-oauth-token",
            "account": "owner@example.invalid", "timeout": 1,
        }, "unsupported"),
    ],
)
def test_metadata_helper_refuses_invalid_selection_before_credential_read(
    monkeypatch, kwargs, match,
):
    import google_auth

    monkeypatch.setattr(
        google_auth, "_load_token", lambda _service: pytest.fail("credential read"),
    )
    with pytest.raises(PermissionError, match=match):
        google_auth.request_google_health_metadata(**kwargs)


def test_metadata_helper_refuses_missing_selected_credential(monkeypatch):
    import google_auth

    monkeypatch.setattr(google_auth, "_load_token", lambda _service: None)
    with pytest.raises(PermissionError, match="unavailable"):
        google_auth.request_google_health_metadata(
            service="gmail", token_service="gmail-oauth-token", account="owner@example.invalid", timeout=1,
        )


def test_metadata_helper_refuses_mismatched_calendar_credential_account(monkeypatch):
    import google_auth

    monkeypatch.setattr(
        google_auth, "_load_token",
        lambda _service: _credentials(google_auth.CALENDAR_READ_ONLY_SCOPES),
    )
    monkeypatch.setattr(
        google_auth, "_request_read_only_json",
        lambda **_kwargs: {
            "id": "other@example.invalid", "accessRole": "owner", "primary": True,
        },
    )
    with pytest.raises(PermissionError, match="account binding"):
        google_auth.request_google_health_metadata(
            service="calendar", token_service="gcal-oauth-token", account="owner@example.invalid",
            calendar_id="primary", timeout=1,
        )


class SyntheticResponse:
    def __init__(self, payload):
        self.payload = payload

    def __enter__(self):
        return self

    def __exit__(self, *_args):
        return False

    def read(self, _limit=-1):
        return self.payload


@pytest.mark.parametrize(
    ("outcome", "error"),
    [
        (
            urllib.error.HTTPError(
                "https://example.invalid", 403, "denied", {}, None,
            ),
            PermissionError,
        ),
        (urllib.error.URLError("offline"), RuntimeError),
        (SyntheticResponse(b"x" * (128 * 1024 + 1)), RuntimeError),
        (SyntheticResponse(b"{"), RuntimeError),
        (SyntheticResponse(b"[]"), RuntimeError),
    ],
)
def test_metadata_transport_refuses_bad_provider_responses(
    monkeypatch, outcome, error,
):
    import google_auth

    credential = _credentials(google_auth.GMAIL_READ_ONLY_SCOPES)

    class Opener:
        def open(self, _request, timeout):
            assert timeout == 1
            if isinstance(outcome, BaseException):
                raise outcome
            return outcome

    monkeypatch.setattr(google_auth, "_build_no_redirect_opener", Opener)
    monkeypatch.setattr(google_auth, "_load_token", lambda _service: credential)
    with pytest.raises(error):
        google_auth.request_google_health_metadata(
            service="gmail", token_service="gmail-oauth-token", account="owner@example.invalid", timeout=1,
        )


def test_nonrefreshing_google_auth_refuses_invalid_record():
    from lib.auth import load_google_token_non_refreshing

    with pytest.raises(RuntimeError):
        load_google_token_non_refreshing("unknown.json")


def test_google_health_binding_refuses_non_dict_and_unsupported_handler():
    import pipeline

    with pytest.raises(PermissionError):
        pipeline._google_health_binding(
            {"health_check": True}, "connectors.google_email",
        )
    with pytest.raises(PermissionError):
        pipeline._google_health_binding(
            {
                "health_check": {"handler": "connectors.synthetic"},
                "fetch": {
                    "handler": "connectors.synthetic",
                    "account": "owner@example.invalid",
                },
            },
            "connectors.synthetic",
        )


@pytest.mark.parametrize("service", ["gmail", "calendar"])
def test_health_scope_mismatch_is_authorization_required(monkeypatch, service):
    import google_auth
    from connectors import google_calendar, google_email

    credentials = _credentials(
        google_auth.GMAIL_READ_ONLY_SCOPES
        if service == "calendar"
        else google_auth.CALENDAR_READ_ONLY_SCOPES
    )
    monkeypatch.setattr(google_auth, "_load_token", lambda _service: credentials)
    network = MagicMock(side_effect=AssertionError("network reached"))
    monkeypatch.setattr(google_auth, "_request_read_only_json", network)
    common = {
        "provider": "google",
        "token_service": (
            "gmail-oauth-token"
            if service == "gmail"
            else "gcal-oauth-token"
        ),
    }

    with pytest.raises(PermissionError, match="scopes"):
        google_auth.request_google_health_metadata(
            service=service,
            token_service=common["token_service"],
            account="owner@example.invalid",
            calendar_id="primary" if service == "calendar" else None,
            timeout=1,
        )
    adapter = google_email if service == "gmail" else google_calendar
    with pytest.raises(adapter.AuthorizationRequiredHealthError):
        adapter.health_check(
            common,
            account="owner@example.invalid",
            **({"calendar_id": "primary"} if service == "calendar" else {}),
        )
    network.assert_not_called()


@pytest.mark.parametrize(("status", "error_type"), [
    (401, PermissionError),
    (403, PermissionError),
    (429, RuntimeError),
    (503, RuntimeError),
])
def test_google_health_http_status_classification(
    monkeypatch, status, error_type,
):
    import google_auth

    credentials = _credentials(google_auth.GMAIL_READ_ONLY_SCOPES)
    monkeypatch.setattr(google_auth, "_load_token", lambda _service: credentials)
    class Opener:
        def open(self, *_args, **_kwargs):
            raise urllib.error.HTTPError(
                "https://gmail.invalid", status, "synthetic", {}, None
            )

    monkeypatch.setattr(google_auth, "_build_no_redirect_opener", lambda: Opener())

    with pytest.raises(error_type) as raised:
        google_auth.request_google_health_metadata(
            service="gmail",
            token_service="gmail-oauth-token",
            account="owner@example.invalid",
            timeout=1,
        )

    assert str(status) in str(raised.value)


@pytest.mark.parametrize("missing", ["health", "fetch", "auth"])
def test_google_health_binding_refuses_missing_structural_contract(missing):
    import pipeline

    conn = {
        "name": "google_calendar",
        "provider": "google",
        "health_check": {
            "handler": "connectors.google_calendar",
            "non_refreshing_auth": True,
        },
        "fetch": {
            "handler": "connectors.google_calendar",
            "account": "owner@example.invalid",
            "calendar_ids": ["primary"],
        },
        "auth": {
            "method": "oauth2",
            "token_file": "gcal-oauth-token.json",
        },
    }
    conn[missing + "_check" if missing == "health" else missing] = None
    with pytest.raises(PermissionError):
        pipeline._google_health_binding(conn, "connectors.google_calendar")


def test_google_handlers_refuse_missing_scope_or_swapped_grant(monkeypatch):
    import google_auth
    from connectors import google_calendar, google_email

    monkeypatch.setattr(
        google_auth, "request_google_health_metadata",
        lambda **_kwargs: pytest.fail("provider probe reached"),
    )
    with pytest.raises(google_calendar.AuthorizationRequiredHealthError):
        google_calendar.health_check(
            {"provider": "google", "token_service": "gcal-oauth-token"},
            account="owner@example.invalid",
        )
    with pytest.raises(google_calendar.AuthorizationRequiredHealthError):
        google_calendar.health_check(
            {"provider": "google", "token_service": "gmail-oauth-token"},
            account="owner@example.invalid", calendar_id="primary",
        )
    with pytest.raises(google_email.AuthorizationRequiredHealthError):
        google_email.health_check(
            {"provider": "google", "token_service": "gcal-oauth-token"},
            account="owner@example.invalid",
        )


@pytest.mark.parametrize("timeout", [True, 0, float("inf")])
def test_metadata_transport_refuses_invalid_timeout_before_request(monkeypatch, timeout):
    import google_auth

    monkeypatch.setattr(google_auth, "_load_token", lambda _service: _credentials(
        google_auth.GMAIL_READ_ONLY_SCOPES,
    ))
    monkeypatch.setattr(
        google_auth, "_build_no_redirect_opener",
        lambda: pytest.fail("provider request reached"),
    )
    with pytest.raises(ValueError, match="timeout"):
        google_auth.request_google_health_metadata(
            service="gmail", token_service="gmail-oauth-token",
            account="owner@example.invalid", timeout=timeout,
        )


def test_nonrefreshing_google_auth_refuses_missing_token_file():
    from lib.auth import load_auth_context

    with pytest.raises(RuntimeError, match="explicit"):
        load_auth_context({
            "provider": "google", "auth": {"method": "oauth2"},
        }, allow_refresh=False)


def test_metadata_transport_refuses_unusable_selected_credential(monkeypatch):
    import google_auth

    credential = _credentials(google_auth.GMAIL_READ_ONLY_SCOPES)
    credential.token = ""
    monkeypatch.setattr(google_auth, "_load_token", lambda _service: credential)
    monkeypatch.setattr(
        google_auth, "_build_no_redirect_opener",
        lambda: pytest.fail("provider request reached"),
    )
    with pytest.raises(PermissionError, match="usable"):
        google_auth.request_google_health_metadata(
            service="gmail", token_service="gmail-oauth-token",
            account="owner@example.invalid", timeout=1,
        )


def test_refreshing_google_auth_keeps_legacy_path(monkeypatch):
    import lib.auth as auth

    observed = []
    monkeypatch.setattr(
        auth, "load_google_token",
        lambda token_file: observed.append(token_file) or {"provider": "google"},
    )
    assert auth.load_auth_context({
        "provider": "google", "auth": {"method": "oauth2"},
    }) == {"provider": "google"}
    assert observed == [".tokens/gmail-token.json"]
