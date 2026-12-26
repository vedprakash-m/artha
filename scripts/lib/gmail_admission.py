"""Read-only Gmail admission credential and HTTP transport."""
from __future__ import annotations

import hashlib
import json
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timezone
from types import SimpleNamespace
from typing import Any

from lib.credentials import CredentialStore

_TOKEN = "gmail-oauth-token"
_BASE = "https://gmail.googleapis.com/gmail/v1/users/me"


def current_revision() -> str:
    return CredentialStore().revision("google." + _TOKEN)


def load_admission_credentials(token_service: str) -> tuple[str, str, str]:
    if token_service != _TOKEN:
        raise PermissionError("credential_unavailable")
    info, revision, raw = CredentialStore().read_snapshot("google." + token_service)
    if info is None or raw is None:
        raise PermissionError("credential_unavailable")
    if info.get("token_uri", "https://oauth2.googleapis.com/token") != "https://oauth2.googleapis.com/token":
        raise PermissionError("credential_unavailable")
    token = info.get("token")
    if not isinstance(token, str) or not token:
        raise PermissionError("credential_unavailable")
    try:
        expiry = datetime.fromisoformat(str(info.get("expiry", "")).replace("Z", "+00:00"))
        if expiry.tzinfo is None or expiry <= datetime.now(timezone.utc):
            raise ValueError
    except (ValueError, TypeError):
        raise PermissionError("credential_expired") from None
    return token, hashlib.sha256(raw).hexdigest(), revision


class _ProviderError(Exception):
    def __init__(self, status: int):
        super().__init__("Gmail provider request failed")
        self.resp = SimpleNamespace(status=status)


class _Request:
    def __init__(self, opener: Any, token: str, path: str, arguments: dict[str, Any]):
        self.opener, self.token, self.path, self.arguments = opener, token, path, arguments
        self.http = SimpleNamespace(timeout=15.0)

    def execute(self) -> Any:
        query = []
        for key, value in self.arguments.items():
            if key == "userId":
                continue
            if isinstance(value, list):
                query.extend((key, item) for item in value)
            else:
                query.append((key, str(value).lower() if type(value) is bool else value))
        uri = _BASE + self.path
        if query:
            uri += "?" + urllib.parse.urlencode(query)
        request = urllib.request.Request(uri, headers={
            "Authorization": "Bearer " + self.token, "Accept": "application/json",
        })
        try:
            with self.opener.open(request, timeout=self.http.timeout) as response:
                raw = response.read(32 * 1024 * 1024 + 1)
        except urllib.error.HTTPError as exc:
            raise _ProviderError(exc.code) from exc
        if len(raw) > 32 * 1024 * 1024:
            raise ValueError("Gmail response is too large")
        return json.loads(raw.decode("utf-8"))


class _Service:
    def __init__(self, token: str):
        self.token = token
        self.opener = urllib.request.build_opener()

    def users(self) -> _Service:
        return self

    def messages(self) -> _Service:
        return self

    def history(self) -> _Service:
        return self

    def getProfile(self, **arguments: Any) -> _Request:
        return _Request(self.opener, self.token, "/profile", arguments)

    def list(self, **arguments: Any) -> _Request:
        path = "/history" if "startHistoryId" in arguments else "/messages"
        return _Request(self.opener, self.token, path, arguments)

    def get(self, **arguments: Any) -> _Request:
        mid = arguments.pop("id")
        return _Request(self.opener, self.token, "/messages/" + urllib.parse.quote(mid, safe=""), arguments)


def build_service(api: str, version: str, *, credentials: str) -> _Service:
    if api != "gmail" or version != "v1":
        raise PermissionError("credential_unavailable")
    return _Service(credentials)
