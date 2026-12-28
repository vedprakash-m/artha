"""preflight/oauth_checks.py — OAuth token validation and proactive refresh checks."""
from __future__ import annotations

import os
import sys
from dataclasses import dataclass
from pathlib import Path
from lib.credentials import CredentialStoreFull

from preflight._types import (
    ARTHA_DIR, SCRIPTS_DIR, TOKEN_EXPIRY_WARN_SECONDS,
    _SUBPROCESS_ENV, CheckResult, connected_mode, read_only_mode,
)

_READ_ONLY = False


@dataclass(frozen=True)
class _AuthorizedCredential:
    service: str


def _safe_identifier(token_filename: str) -> bool:
    """Reject an external file identifier without probing the filesystem."""
    if not isinstance(token_filename, str) or not token_filename.strip():
        return False
    path = Path(token_filename)
    if not path.is_absolute():
        if path.parent == Path("."):
            path = Path(".tokens") / path
        path = Path(ARTHA_DIR) / path
    path = Path(os.path.abspath(path))
    root = Path(os.path.abspath(ARTHA_DIR)) / ".tokens"
    try:
        return (os.path.normcase(path) != os.path.normcase(root)
                and os.path.commonpath([os.path.normcase(path), os.path.normcase(root)])
                == os.path.normcase(root))
    except ValueError:
        return False


def _google_credential(token_filename: str, declared_token: str) -> _AuthorizedCredential | None:
    from lib.auth import GOOGLE_TOKEN_ALIASES, resolve_google_token_service

    if not _safe_identifier(token_filename) or not _safe_identifier(declared_token):
        return None
    try:
        service = resolve_google_token_service(Path(declared_token).name)
    except RuntimeError:
        return None
    if GOOGLE_TOKEN_ALIASES.get(Path(token_filename).name) != service:
        return None
    return _AuthorizedCredential(service)


def _graph_credential(token_filename: str, declared_token: str) -> _AuthorizedCredential | None:
    from lib.auth import MSGRAPH_TOKEN_ALIASES, resolve_msgraph_token_service

    if not _safe_identifier(token_filename) or not _safe_identifier(declared_token):
        return None
    try:
        service = resolve_msgraph_token_service(Path(declared_token).name)
    except RuntimeError:
        return None
    if MSGRAPH_TOKEN_ALIASES.get(Path(token_filename).name) != service:
        return None
    return _AuthorizedCredential(service)


def _credential_connector_denial(
    connector_name: str | None, *, operation: str = "health", required: bool = False,
    policy: dict[str, bool] | None = None, token_filename: str | None = None,
    google: bool = False, connected: bool | None = None,
) -> CheckResult | _AuthorizedCredential | None:
    if token_filename is not None and _passive_credential_access(connected):
        return CheckResult(
            f"{connector_name} credential scope" if connector_name else "credential scope", "P1", False,
            "credential is unverified in passive --read-only mode",
        )
    if connector_name is None:
        return CheckResult(
            "credential scope", "P1", False,
            "explicit connected health authorization is required",
        ) if required else None
    if operation != "health":
        return CheckResult(
            f"{connector_name} credential scope", "P1", False,
            "explicit connected health authorization is required",
        )
    from lib.capability_scope import connector_eligibility
    from lib.config_loader import load_config
    import platform

    try:
        cfg = load_config("connectors", _config_dir=os.path.join(ARTHA_DIR, "config"), strict=True)
        entry = cfg["connectors"][connector_name]
        if not entry.get("enabled", True):
            return CheckResult(f"{connector_name} credential scope", "P1", False, "entry is disabled")
        health = entry.get("health_check")
        fetch = entry.get("fetch")
        if not isinstance(health, dict):
            return CheckResult(
                f"{connector_name} credential scope", "P1", False,
                "explicit connected health authorization is required",
            )
        handler = health.get("handler")
        if "handler" not in health and health.get("non_refreshing_auth") is True and isinstance(fetch, dict):
            handler = fetch.get("handler")
        if not isinstance(handler, str) or not handler:
            return CheckResult(
                f"{connector_name} credential scope", "P1", False,
                "explicit connected health authorization is required",
            )
        auth = entry.get("auth")
        declared_token = auth.get("token_file") if isinstance(auth, dict) else None
    except (KeyError, OSError, TypeError, ValueError):
        return CheckResult(f"{connector_name} credential scope", "P1", False, "connector binding unavailable")
    _identity, decision = connector_eligibility(
        entry, name=connector_name, host=platform.system(), handler=handler,
        surface="personal", operation=operation,
    )
    if decision.status != "available":
        return CheckResult(f"{connector_name} credential scope", "P1", False, decision.reason)
    credential = None
    if token_filename is not None:
        credential = (_google_credential(token_filename, declared_token) if google
                      else _graph_credential(token_filename, declared_token))
        if credential is None:
            return CheckResult(
                f"{connector_name} credential scope", "P1", False,
                "declared connector token is unavailable or does not match the selected credential",
            )
    non_refreshing = health.get("non_refreshing_auth")
    if read_only_mode(_READ_ONLY) and non_refreshing is not True:
        return CheckResult(
            f"{connector_name} credential scope", "P1", False,
            "non-refreshing connected health authorization is required",
        )
    if policy is not None:
        policy["non_refreshing_auth"] = non_refreshing is True
    return credential


def _passive_credential_access(connected: bool | None) -> bool:
    allowed = connected_mode() if connected is None else connected and connected_mode(True)
    return read_only_mode(_READ_ONLY) and not allowed


def _credential_changed(connector_name: str | None) -> CheckResult:
    return CheckResult(
        f"{connector_name} credential scope", "P1", False, "authorized connector token is unavailable",
    )


def check_oauth_token(
    service_name: str, token_filename: str, severity: str = "P0", *, connector_name: str | None = None,
    connected: bool | None = None,
) -> CheckResult:
    """Verify a Google OAuth token record has required fields."""
    check_name = f"{service_name} OAuth token"
    credential = _credential_connector_denial(
        connector_name, required=True, token_filename=token_filename, google=True, connected=connected,
    )
    if isinstance(credential, CheckResult):
        if connector_name is None:
            return CheckResult(check_name, severity, False, credential.message)
        return credential
    if not isinstance(credential, _AuthorizedCredential):
        return _credential_changed(connector_name)
    try:
        from google_auth import load_stored_token
        token_data = load_stored_token(credential.service)
    except (ImportError, OSError, ValueError, RuntimeError):
        return CheckResult(check_name, severity, False, "OS credential token unavailable or invalid",
                           fix_hint="Migrate legacy credentials or run setup_google_oauth.py")
    if token_data is None:
        return CheckResult(check_name, severity, False, "OS credential token missing",
                           fix_hint="Migrate legacy credentials or run setup_google_oauth.py")
    required = ["refresh_token", "token_uri", "client_id", "client_secret"]
    missing = [field for field in required if not token_data.get(field)]
    if missing:
        return CheckResult(check_name, severity, False, f"OS credential token missing fields: {missing}",
                           fix_hint="Re-authenticate: python scripts/setup_google_oauth.py")
    return CheckResult(check_name, severity, True, "OS credential token structure valid")


def check_token_freshness(
    service_name: str, token_filename: str, *, connector_name: str | None = None,
    connected: bool | None = None,
) -> CheckResult:
    """Warn if a Google token is close to expiry; refresh only when permitted."""
    check_name = f"{service_name} token freshness"
    credential = _credential_connector_denial(
        connector_name, required=True, token_filename=token_filename, google=True,
        connected=connected,
    )
    if isinstance(credential, CheckResult):
        return credential
    if not isinstance(credential, _AuthorizedCredential):
        return _credential_changed(connector_name)
    try:
        scripts_dir = os.path.dirname(os.path.abspath(__file__))
        if scripts_dir not in sys.path:
            sys.path.insert(0, scripts_dir)
        from google_auth import validate_token_freshness
        # The connector flag constrains connected health, not writable freshness.
        refresh = not read_only_mode(_READ_ONLY)
        scope_args = {}
        if refresh:
            from google_auth import _read_only_refresh_scopes
            scope_args["scopes"] = _read_only_refresh_scopes(credential.service)
        result = validate_token_freshness(
            token_service=credential.service,
            warn_seconds=TOKEN_EXPIRY_WARN_SECONDS,
            proactive_refresh=refresh,
            **scope_args,
        )
    except CredentialStoreFull as exc:
        return CheckResult(check_name, "P1", False, str(exc), reason=exc.reason)
    except Exception:
        return CheckResult(check_name, "P1", False, "Token freshness could not be verified",
                           fix_hint="Unlock the OS credential store or re-authenticate")
    msg = result["message"]
    expires_in = result.get("expires_in_sec")
    refreshed = result.get("refreshed", False)
    if result["ok"]:
        suffix = " (just refreshed)" if refreshed else " ✓"
        return CheckResult(check_name, "P1", True, f"{msg}{suffix}")
    fix = ("Run: python scripts/setup_google_oauth.py --reauth"
           if msg != CredentialStoreFull.message and expires_in is not None and expires_in < -3600 else None)
    return CheckResult(check_name, "P1", False, msg, fix_hint=fix, reason=result.get("reason", ""))


def check_msgraph_token(*, connector_name: str | None = None, connected: bool | None = None) -> CheckResult:
    """Verify Microsoft Graph token existence and refresh when permitted."""
    policy: dict[str, bool] = {}
    credential = _credential_connector_denial(
        connector_name, required=True, policy=policy, token_filename=".tokens/msgraph-token.json",
        connected=connected,
    )
    if isinstance(credential, CheckResult):
        return credential
    if not isinstance(credential, _AuthorizedCredential):
        return _credential_changed(connector_name)
    non_refreshing = policy.get("non_refreshing_auth", False)
    try:
        from setup_msgraph_oauth import _load_token, _token_lifetime
        token_data = _load_token(token_service=credential.service)
    except CredentialStoreFull as exc:
        return CheckResult("Microsoft Graph token", "P1", False, str(exc), reason=exc.reason)
    except (OSError, ValueError, RuntimeError):
        return CheckResult("Microsoft Graph token", "P1", False, "OS credential token unavailable or invalid",
                           fix_hint="Run: python scripts/setup_msgraph_oauth.py --reauth")
    if token_data is None:
        return CheckResult("Microsoft Graph token", "P1", False, "OS credential token missing",
                           fix_hint="Migrate legacy credentials or run python scripts/setup_msgraph_oauth.py")
    from datetime import datetime as _dt, timezone as _tz

    last_refresh_str = token_data.get("_last_refresh_success", "")
    if last_refresh_str:
        try:
            last_dt = _dt.fromisoformat(last_refresh_str.rstrip("Z"))
            if last_dt.tzinfo is None:
                last_dt = last_dt.replace(tzinfo=_tz.utc)
            days_since_refresh = (_dt.now(_tz.utc) - last_dt).days
            if days_since_refresh > 60:
                return CheckResult(
                    "Microsoft Graph token", "P1", False,
                    f"⚠️ Refresh token last used {days_since_refresh}d ago — "
                    f"expires at 90d (cliff in ~{90 - days_since_refresh}d). "
                    "Run Catch-up from your main machine to keep it active.",
                    fix_hint="Run a full Catch-up from your main machine to reset the refresh window",
                )
        except ValueError:
            pass
    secs_left = _token_lifetime(token_data)
    if secs_left is None or secs_left < TOKEN_EXPIRY_WARN_SECONDS:
        if read_only_mode(_READ_ONLY):
            return CheckResult(
                "Microsoft Graph token", "P1", False,
                "Token refresh needed; credential refresh suppressed in --read-only mode",
                fix_hint="Run python scripts/setup_msgraph_oauth.py --reauth without --read-only",
            )
        refresh_failed = False
        if not non_refreshing:
            refresh_failed = True
            try:
                from setup_msgraph_oauth import ensure_valid_token
                refreshed = ensure_valid_token(
                    warn_seconds=TOKEN_EXPIRY_WARN_SECONDS, token_service=credential.service,
                )
                new_secs = _token_lifetime(refreshed)
                if new_secs is not None and new_secs > 0:
                    return CheckResult("Microsoft Graph token", "P1", True,
                                       f"Valid for {int(new_secs/60)}m ✓ (just refreshed)")
            except CredentialStoreFull as exc:
                return CheckResult("Microsoft Graph token", "P1", False, str(exc), reason=exc.reason)
            except Exception:
                pass
        if secs_left is None:
            expired_msg = "Token or expiry invalid; freshness is unverified"
        elif secs_left < 0:
            expired_msg = f"Token expired {int(-secs_left/60)}m ago"
        else:
            expired_msg = f"Token expires in {int(secs_left/60)}m"
        if non_refreshing:
            expired_msg += "; credential refresh suppressed by connector policy"
        elif refresh_failed:
            expired_msg += "; token refresh could not be verified"
        network_blocked = False
        try:
            from detect_environment import detect as _detect_env
            manifest = _detect_env(skip_network=False)
            network_blocked = not manifest.capabilities.get("network_microsoft", True)
        except ImportError:
            pass
        if network_blocked:
            return CheckResult(
                "Microsoft Graph token", "P1", False,
                f"{expired_msg} | graph.microsoft.com network-blocked in this environment",
                fix_hint=("Token: python scripts/setup_msgraph_oauth.py --reauth (run from your main machine). "
                          "Network block: use an environment with access to Microsoft Graph."),
            )
        return CheckResult("Microsoft Graph token", "P1", False, expired_msg,
                           fix_hint="Run: python scripts/setup_msgraph_oauth.py --reauth")
    if 0 < secs_left < 172800:
        hours_left = int(secs_left // 3600)
        return CheckResult(
            "Microsoft Graph token", "P1", True,
            f"Valid for {int(secs_left/60)}m ✓ — ⚠ expires in ~{hours_left}h, run setup_msgraph_oauth.py --reauth before next session",
        )
    return CheckResult("Microsoft Graph token", "P1", True, f"Valid for {int(secs_left/60)}m ✓")
