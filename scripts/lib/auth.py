# pii-guard: ignore-file — auth module; tokens are in system credential store
"""
scripts/lib/auth.py — Unified auth token loader for Artha connectors.

Consolidates token loading across all providers so connector handlers don't
repeat the same token-load + refresh logic.

Supported auth methods:
  oauth2       — Verified OS token records (Google, Microsoft Graph)
  app_password — System keyring credential (iCloud, Fastmail, etc.)
  api_key      — System keyring API key (Canvas, custom providers)
  az_cli       — Azure CLI bearer token (corporate resources, ADO)
  none         — Connector manages its own authentication

Security guarantees:
  - OAuth tokens and client secrets are loaded from the OS credential store
  - Never reads credentials from environment variables or config files
  - Legacy token-file arguments identify records; no file fallback is used
  - No credentials are logged or included in exception messages

Ref: supercharge.md §5.6
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
import time
from pathlib import Path
from typing import Optional

from lib.bounded_process import BoundedProcessCleanupError, run_bounded

# ---------------------------------------------------------------------------
# Path helpers
# ---------------------------------------------------------------------------

def _artha_dir() -> Path:
    """Return the Artha project root (two levels up from scripts/lib/)."""
    return Path(__file__).parent.parent.parent.resolve()


def _token_path(relative_token_file: str) -> Path:
    """Resolve a token file path relative to ARTHA_DIR."""
    return _artha_dir() / relative_token_file


# ---------------------------------------------------------------------------
# OAuth2 (Google + Microsoft Graph)
# ---------------------------------------------------------------------------

def load_google_token(token_file: str = ".tokens/gmail-token.json") -> dict:
    """
    Check Google OAuth2 configuration in the OS credential store.

    Handlers build their Google API service through google_auth.

    Raises RuntimeError if google_auth is not available or token is invalid.
    """
    scripts_dir = str(_artha_dir() / "scripts")
    if scripts_dir not in sys.path:
        sys.path.insert(0, scripts_dir)
    try:
        from google_auth import check_stored_credentials  # type: ignore[import]
    except ImportError as exc:
        raise RuntimeError(
            f"[auth] google_auth.py not found — run from Artha root directory: {exc}"
        ) from exc

    name = Path(token_file).name
    services = {'gmail-token.json': 'gmail', 'gmail-oauth-token.json': 'gmail',
                'gcal-token.json': 'gcal', 'gcal-oauth-token.json': 'gcal', 'gdrive-oauth-token.json': 'gdrive'}
    if name not in services:
        raise RuntimeError('[auth] unsupported Google token record')
    creds_status = check_stored_credentials()
    creds_ok = creds_status.get("client_id_stored", False) and creds_status.get(services[name] + '_token_stored', False)
    if not creds_ok:
        raise RuntimeError(
            "[auth] Google credentials not configured. "
            "Run: python scripts/setup_google_oauth.py"
        )
    return {"provider": "google", "scripts_dir": scripts_dir}


def load_google_token_non_refreshing(token_file: str) -> dict:
    """Resolve the one selected Google grant name without reading credentials."""
    scripts_dir = str(_artha_dir() / "scripts")
    if scripts_dir not in sys.path:
        sys.path.insert(0, scripts_dir)
    token_service = resolve_google_token_service(token_file)
    return {
        "provider": "google",
        "scripts_dir": scripts_dir,
        "token_service": token_service,
    }


GOOGLE_TOKEN_ALIASES = {
    "gmail-token.json": "gmail-oauth-token",
    "gmail-oauth-token.json": "gmail-oauth-token",
    "gcal-token.json": "gcal-oauth-token",
    "gcal-oauth-token.json": "gcal-oauth-token",
}

MSGRAPH_TOKEN_ALIASES = {
    "msgraph-token.json": "msgraph.personal",
    "msgraph-personal-token.json": "msgraph.personal",
    "msgraph-work-token.json": "msgraph.work",
}


def resolve_google_token_service(
    token_file: str,
    *,
    expected_service: str | None = None,
) -> str:
    """Resolve an explicit tracked Google token alias without I/O."""
    if not isinstance(token_file, str) or not token_file.strip():
        raise RuntimeError("[auth] explicit Google token record is required")
    name = Path(token_file).name
    service_names = {
        "gmail": "gmail-oauth-token",
        "gcal": "gcal-oauth-token",
    }
    token_service = GOOGLE_TOKEN_ALIASES.get(name)
    if token_service is None:
        raise RuntimeError("[auth] unsupported non-refreshing Google token record")
    expected_token = service_names.get(expected_service) if expected_service else token_service
    if expected_token is None or token_service != expected_token:
        raise RuntimeError("[auth] selected Google token does not match its service")
    return token_service


def resolve_msgraph_token_service(token_file: str) -> str:
    """Resolve an explicit Microsoft Graph filename to its platform credential key."""
    if not isinstance(token_file, str) or not token_file.strip():
        raise RuntimeError("[auth] explicit Microsoft token record is required")
    service = MSGRAPH_TOKEN_ALIASES.get(Path(token_file).name)
    if service is None:
        raise RuntimeError("[auth] unsupported Microsoft token record")
    return service


def load_msgraph_token(token_file: str = ".tokens/msgraph-token.json") -> dict:
    """
    Load and refresh a Microsoft Graph OAuth2 access token.

    Delegates to setup_msgraph_oauth.ensure_valid_token() which handles
    refresh internally.

    Returns dict with {access_token: str, ...}.
    Raises RuntimeError if the selected OS token record is missing or refresh fails.
    """
    from lib.credentials import CredentialStoreFull

    scripts_dir = str(_artha_dir() / "scripts")
    if scripts_dir not in sys.path:
        sys.path.insert(0, scripts_dir)
    try:
        from setup_msgraph_oauth import ensure_valid_token  # type: ignore[import]
    except ImportError as exc:
        raise RuntimeError(
            f"[auth] setup_msgraph_oauth.py not found: {exc}"
        ) from exc
    service = resolve_msgraph_token_service(token_file)
    try:
        token_data = ensure_valid_token(work=service == "msgraph.work")
        access_token = token_data.get("access_token")
        if not access_token:
            raise RuntimeError("[auth] MS Graph token data missing access_token field")
        return {"provider": "msgraph", "access_token": access_token}
    except CredentialStoreFull:
        raise
    except Exception as exc:
        if type(exc).__name__ == 'RegistryError' and type(exc).__module__.endswith('recovery_registry'):
            raise RuntimeError("[auth] Cannot obtain the selected MS Graph token.\nArtha's local credential registry check failed, so this update could not be confirmed; retry, and if it repeats, check whether this computer's name changed before signing in again") from None
        raise RuntimeError(
            "[auth] Cannot obtain the selected MS Graph token.\n"
            "Fix: python scripts/setup_msgraph_oauth.py" + (' --work' if service == 'msgraph.work' else '')
        ) from None


# ---------------------------------------------------------------------------
# App password (iCloud IMAP / CalDAV)
# ---------------------------------------------------------------------------

def load_icloud_credentials() -> dict:
    """
    Load Apple ID and app-specific password from system credential store.

    Delegates to setup_icloud_auth.ensure_valid_credentials().

    Returns dict with {apple_id: str, app_password: str}.
    Raises RuntimeError if credentials are not configured.
    """
    scripts_dir = str(_artha_dir() / "scripts")
    if scripts_dir not in sys.path:
        sys.path.insert(0, scripts_dir)
    try:
        from setup_icloud_auth import ensure_valid_credentials  # type: ignore[import]
    except ImportError as exc:
        raise RuntimeError(
            f"[auth] setup_icloud_auth.py not found: {exc}"
        ) from exc
    try:
        apple_id, app_password = ensure_valid_credentials()
        return {
            "provider": "icloud",
            "apple_id": apple_id,
            "app_password": app_password,
        }
    except Exception as exc:
        raise RuntimeError(
            f"[auth] Cannot load iCloud credentials: {exc}\n"
            "Fix: python scripts/setup_icloud_auth.py"
        ) from exc


# ---------------------------------------------------------------------------
# API key (Canvas LMS, generic services)
# ---------------------------------------------------------------------------

def load_api_key(credential_key: str, service_name: str = "artha") -> str:
    """
    Load an API key from the system credential store.

    Args:
        credential_key: The keyring service name (e.g. "artha-example-token-1")
        service_name: The keyring account name (default: "artha")

    Returns the API key string.
    Raises RuntimeError if the key is not in the credential store.
    """
    try:
        from lib.credentials import system_keyring
    except ImportError as exc:
        raise RuntimeError(
            f"[auth] keyring not installed: {exc}. Run: pip install keyring"
        ) from exc
    value = system_keyring().get_password(credential_key, service_name)
    if not value:
        raise RuntimeError(
            f"[auth] API key '{credential_key}' not found in system credential store.\n"
            f"Store it with: python -c \"import keyring; "
            f"keyring.set_password('{credential_key}', 'artha', 'YOUR_KEY')\""
        )
    return value


# ---------------------------------------------------------------------------
# Azure CLI bearer token (corporate resources — ADO, Graph work account)
# ---------------------------------------------------------------------------

_AZ_TOKEN_TIMEOUT = 45  # seconds


def _az_candidates() -> list[str]:
    return [
        "az",  # on PATH (Linux / Mac / Windows when properly configured)
        r"C:\Program Files (x86)\Microsoft SDKs\Azure\CLI2\wbin\az.cmd",
        r"C:\Program Files\Microsoft SDKs\Azure\CLI2\wbin\az.cmd",
        os.path.expanduser(r"~\AppData\Local\Programs\Microsoft Azure CLI\wbin\az.cmd"),
    ]


def load_az_cli_token(resource: str, *, deadline: float | None = None) -> dict:
    """Get a bearer token from Azure CLI for corporate resources.

    Searches multiple az.cmd paths to handle Windows Program Files layouts
    and PATH misconfiguration inside virtual environments.

    Args:
        resource: Azure resource ID or URI.  For ADO use the UUID form:
                  "499b84ac-1321-427f-aa17-267ca6975798"

    Returns dict with {provider, access_token, expires_on}.
    Raises RuntimeError with user-actionable message on failure.
    """
    if not resource:
        raise RuntimeError("[auth] az_cli auth requires auth.az_resource to be set")

    def timeout() -> float:
        if deadline is None:
            return _AZ_TOKEN_TIMEOUT
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise TimeoutError("shared collection deadline exhausted")
        return min(_AZ_TOKEN_TIMEOUT, remaining)

    for az_cmd in _az_candidates():
        budget = timeout()
        try:
            result = run_bounded(
                [az_cmd, "account", "get-access-token",
                 "--resource", resource, "--output", "json"],
                timeout=budget, deadline=deadline,
                stdout_limit=64 * 1024, stderr_limit=16 * 1024,
            )
            if result.returncode == 0:
                if result.stdout_truncated:
                    raise ValueError("token output exceeded its limit")
                data = json.loads(result.stdout.decode("utf-8"))
                return {
                    "provider": "az_cli",
                    "method": "az_cli",
                    "access_token": data["accessToken"],
                    "expires_on": data.get("expiresOn", ""),
                }
        except FileNotFoundError:
            continue
        except subprocess.TimeoutExpired:
            if deadline is not None and budget < _AZ_TOKEN_TIMEOUT:
                raise TimeoutError("shared collection deadline exhausted")
            raise RuntimeError(
                f"[auth] Azure CLI token request timed out (>{_AZ_TOKEN_TIMEOUT}s). "
                "Check network connectivity."
            )
        except BoundedProcessCleanupError as exc:
            raise RuntimeError("[auth] Azure CLI process cleanup unverified") from exc
        except (ValueError, KeyError) as exc:
            raise RuntimeError(
                f"[auth] Azure CLI returned unexpected token format: {exc}\n"
                "Run: az account show  (to verify active session)"
            ) from exc
    if deadline is not None:
        timeout()
    raise RuntimeError(
        "[auth] Azure CLI not available or not authenticated. "
        "Run: az login  (then retry)"
    )


# ---------------------------------------------------------------------------
# Generic dispatcher — reads connector config and dispatches to right loader
# ---------------------------------------------------------------------------

def load_auth_context(
    connector_config: dict,
    *,
    allow_refresh: bool = True,
    deadline: float | None = None,
) -> dict:
    """
    Load auth context for a connector based on its config block.

    Args:
        connector_config: The connector's YAML config dict (from connectors.yaml)

    Returns a dict suitable for passing as `auth_context` to handler.fetch().

    Raises RuntimeError with a user-actionable message on any auth failure.
    """
    auth_cfg = connector_config.get("auth", {})
    method = auth_cfg.get("method", "")
    provider = connector_config.get("provider", "")

    if method == "oauth2":
        if provider == "google":
            if not allow_refresh:
                token_file = auth_cfg.get("token_file")
                if not isinstance(token_file, str) or not token_file.strip():
                    raise RuntimeError("[auth] explicit Google token record is required")
                return load_google_token_non_refreshing(
                    token_file
                )
            return load_google_token(auth_cfg.get("token_file", ".tokens/gmail-token.json"))
        elif provider == "microsoft":
            if not allow_refresh:
                raise RuntimeError("[auth] non-refreshing Microsoft auth is unavailable")
            return load_msgraph_token(auth_cfg.get("token_file", ".tokens/msgraph-token.json"))
        else:
            raise RuntimeError(f"[auth] Unknown OAuth2 provider: {provider!r}")

    elif method == "app_password":
        if provider in ("imap", "icloud", "caldav"):
            if not allow_refresh:
                raise RuntimeError("[auth] non-refreshing iCloud auth is unavailable")
            return load_icloud_credentials()
        else:
            # Generic app password: load from keyring
            cred_key = auth_cfg.get("credential_key", "")
            if not cred_key:
                raise RuntimeError(
                    f"[auth] connector {connector_config.get('description', '')!r} "
                    "is missing auth.credential_key"
                )
            password = load_api_key(cred_key)
            return {"provider": provider, "password": password}

    elif method == "api_key":
        # Load the API key from the system credential store.
        # Canvas loads per-child keys by calling load_api_key() directly;
        # connectors that carry a credential_key (e.g. homeassistant) receive
        # the actual key here so their fetch() can use auth_context["api_key"].
        credential_key = auth_cfg.get("credential_key", "")
        if credential_key:
            api_key = load_api_key(credential_key)
            return {"provider": provider, "method": "api_key", "api_key": api_key}
        # No credential_key — connector manages its own per-item key loading (Canvas pattern)
        return {"provider": provider, "method": "api_key"}

    elif method == "az_cli":
        if not allow_refresh:
            raise RuntimeError("[auth] non-refreshing Azure CLI auth is unavailable")
        # Azure CLI bearer token for corporate resources (ADO, work Graph endpoints)
        resource = auth_cfg.get("az_resource", "")
        if deadline is not None:
            return load_az_cli_token(resource, deadline=deadline)
        return load_az_cli_token(resource)

    elif method == "none":
        # Connector manages its own authentication.
        return {"provider": connector_config.get("provider", ""), "method": "none"}

    else:
        raise RuntimeError(
            f"[auth] Unknown auth method: {method!r} "
            f"(valid: oauth2, app_password, api_key, az_cli, none)"
        )
