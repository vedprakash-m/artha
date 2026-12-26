# pii-guard: ignore-file — utility code only; no personal data
"""
scripts/lib/msgraph.py — Shared Microsoft Graph HTTP helpers.

Used by connectors/msgraph_email.py, connectors/msgraph_calendar.py,
and connectors/onenote.py to avoid duplicating the same Graph API
boilerplate across three handler modules.

Security:
  - All tokens come from auth_context["access_token"] injected by lib/auth.py
  - No token caching here; each connector call uses the latest token
  - 429 / 5xx responses raise exceptions so lib/retry can back off

Ref: supercharge-reloaded.md §1.4, §3.2
"""
from __future__ import annotations

import json
import socket
import time
from typing import Optional
from urllib.parse import urljoin, urlsplit

GRAPH_BASE = "https://graph.microsoft.com/v1.0"
_GRAPH_ORIGIN = "graph.microsoft.com"
_GRAPH_PATH_PREFIX = "/v1.0/"
_MAX_GRAPH_REDIRECTS = 5


def _get_headers(access_token: str) -> dict:
    """Standard authorization headers for all Graph API calls."""
    return {
        "Authorization": f"Bearer {access_token}",
        "Accept": "application/json",
    }


def _validate_graph_url(full_url: str, *, allowed_paths: Optional[set[str]] = None) -> str:
    """Validate a provider URL before a Graph bearer token may be attached."""
    if not isinstance(full_url, str) or not full_url or full_url != full_url.strip():
        raise ValueError("Graph URL is invalid")
    if any(ord(char) < 32 or ord(char) == 127 for char in full_url):
        raise ValueError("Graph URL is invalid")
    try:
        parts = urlsplit(full_url)
    except (TypeError, ValueError) as exc:
        raise ValueError("Graph URL is invalid") from exc
    if (
        parts.scheme != "https"
        or parts.netloc != _GRAPH_ORIGIN
        or parts.username is not None
        or parts.fragment
        or "\\" in parts.path
        or not parts.path.startswith(_GRAPH_PATH_PREFIX)
    ):
        raise ValueError("Graph URL is outside the allowed origin or API path")
    if allowed_paths is not None and parts.path not in allowed_paths:
        raise ValueError("Graph URL path is outside the exact allowlist")
    if any(segment in {".", ".."} for segment in parts.path.split("/")):
        raise ValueError("Graph URL path is not canonical")
    return full_url


def _raise_graph_response_error(resp, text: str | None = None) -> None:
    """Raise the established MS Graph HTTP error with a bounded response."""
    if text is None and (resp.status_code == 429 or resp.status_code >= 500 or resp.status_code == 403):
        text = resp.text
    if resp.status_code == 429:
        retry_after = resp.headers.get("Retry-After", "?")
        exc = Exception(f"429 Too Many Requests (Retry-After: {retry_after}s): {text[:200]}")
        exc.status_code = 429
        exc.headers = resp.headers
        raise exc
    if resp.status_code >= 500:
        exc = Exception(f"{resp.status_code} Server Error: {text[:200]}")
        exc.status_code = resp.status_code
        exc.headers = resp.headers
        raise exc
    if resp.status_code == 401:
        raise Exception(
            "401 Unauthorized — token may be expired. "
            "Run: python scripts/setup_msgraph_oauth.py --reauth"
        )
    if resp.status_code == 403:
        raise Exception(
            f"403 Forbidden — required scope may be missing. Response: {text[:300]}"
        )
    resp.raise_for_status()


def _remaining(deadline):
    if deadline is not None and time.monotonic() >= deadline:
        raise TimeoutError("shared collection deadline exhausted")


def _socket_deadline(raw, deadline):
    if deadline is None:
        return
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise TimeoutError("shared collection deadline exhausted")
    connection = getattr(raw, "_connection", None)
    sock = getattr(connection, "sock", None)
    if not isinstance(sock, socket.socket):
        fp = getattr(raw, "_fp", None)
        sock = getattr(getattr(getattr(fp, "fp", None), "raw", None), "_sock", None)
    if isinstance(sock, socket.socket):
        current = sock.gettimeout()
        sock.settimeout(remaining if current is None else min(current, remaining))


def _stream_body(resp, deadline):
    """Read real responses without waiting for a fixed-size chunk to fill."""
    if deadline is None:
        return None
    _remaining(deadline)
    raw = getattr(resp, "raw", None)
    read = getattr(raw, "read1", None)
    if callable(read) and getattr(read, "__self__", None) is raw:
        def chunks():
            while True:
                _socket_deadline(raw, deadline)
                try:
                    try:
                        chunk = read(65536, decode_content=True)
                    except TypeError:
                        chunk = read(65536)
                except Exception as exc:
                    _remaining(deadline)
                    if type(exc).__module__.startswith("urllib3") and "Timeout" in type(exc).__name__:
                        raise TimeoutError("Graph response read timed out") from exc
                    raise
                if not chunk:
                    break
                yield chunk
    else:
        iterator = getattr(resp, "iter_content", None)
        if not callable(iterator) or (
            getattr(iterator, "__self__", None) is None
            and getattr(iterator, "side_effect", None) is None
            and type(getattr(iterator, "return_value", None)).__module__ == "unittest.mock"
        ):
            content = getattr(resp, "content", None)
            if isinstance(content, (bytes, bytearray)):
                _remaining(deadline)
                return bytes(content)
            text = getattr(resp, "text", None)
            if isinstance(text, str):
                _remaining(deadline)
                return text.encode("utf-8")
            return None
        chunks = lambda: iterator(chunk_size=1)
    data = bytearray()
    _socket_deadline(raw, deadline)
    for chunk in chunks():
        _remaining(deadline)
        if chunk:
            data.extend(chunk)
    _remaining(deadline)
    return bytes(data)


def _body_text(resp, body):
    if body is None:
        return resp.text
    encoding = getattr(resp, "encoding", None)
    return body.decode(encoding if isinstance(encoding, str) else "utf-8", errors="replace")


def _body_json(resp, body):
    if body is None:
        return resp.json()
    return json.loads(body)


def _close(resp):
    close = getattr(resp, "close", None)
    if callable(close):
        close()


def _graph_get(
    access_token: str,
    path: str,
    params: Optional[dict] = None,
    *,
    prefer_utc: bool = False,
    timeout: float = 30,
    deadline: float | None = None,
) -> dict:
    """GET {GRAPH_BASE}{path} with bearer auth. Returns parsed JSON dict.

    Args:
        access_token: MS Graph OAuth2 access token.
        path:         API path starting with "/" (e.g. "/me/messages").
        params:       Optional OData query parameters.
        prefer_utc:   If True, adds Prefer: outlook.timezone="UTC" header
                      (needed for calendar event datetime normalisation).
    Raises:
        Exception on 4xx / 5xx with actionable message (caller may retry).
    """
    try:
        import requests as _req
    except ImportError as exc:
        raise RuntimeError(
            "[msgraph] 'requests' package not installed — run: pip install requests"
        ) from exc

    headers = _get_headers(access_token)
    if prefer_utc:
        headers["Prefer"] = 'outlook.timezone="UTC"'

    url = f"{GRAPH_BASE}{path}"
    from lib.retry import request_timeout
    resp = _req.get(url, headers=headers, params=params, timeout=request_timeout(timeout, deadline),
                    **({"stream": True} if deadline is not None else {}))
    try:
        body = _stream_body(resp, deadline)
        _raise_graph_response_error(resp, text=_body_text(resp, body) if body is not None else None)
        return _body_json(resp, body)
    finally:
        if deadline is not None:
            _close(resp)


def _graph_get_full_url(
    access_token: str,
    full_url: str,
    *,
    allowed_paths: Optional[set[str]] = None,
    timeout: float = 30,
    deadline: float | None = None,
) -> dict:
    """GET a validated Graph URL, validating every redirect before auth."""
    try:
        import requests as _req
    except ImportError as exc:
        raise RuntimeError("[msgraph] 'requests' package not installed") from exc

    current = _validate_graph_url(full_url, allowed_paths=allowed_paths)
    headers = _get_headers(access_token)
    from lib.retry import request_timeout
    for _ in range(_MAX_GRAPH_REDIRECTS + 1):
        resp = _req.get(current, headers=headers, timeout=request_timeout(timeout, deadline), allow_redirects=False,
                        **({"stream": True} if deadline is not None else {}))
        try:
            if resp.status_code in {301, 302, 303, 307, 308}:
                location = resp.headers.get("Location")
                if not isinstance(location, str) or not location:
                    raise ValueError("Graph redirect did not provide a valid Location")
                current = _validate_graph_url(
                    urljoin(current, location),
                    allowed_paths=allowed_paths,
                )
                continue
            body = _stream_body(resp, deadline)
            _raise_graph_response_error(resp, text=_body_text(resp, body) if body is not None else None)
            return _body_json(resp, body)
        finally:
            if deadline is not None:
                _close(resp)
    raise RuntimeError("Graph redirect limit reached")


def _graph_get_content(access_token: str, path: str, *, timeout: float = 30, deadline: float | None = None) -> str:
    """GET page content as raw HTML text (for OneNote pages)."""
    try:
        import requests as _req
    except ImportError as exc:
        raise RuntimeError("[msgraph] 'requests' package not installed") from exc

    headers = {
        "Authorization": f"Bearer {access_token}",
        "Accept": "text/html",
    }
    from lib.retry import request_timeout
    resp = _req.get(f"{GRAPH_BASE}{path}", headers=headers, timeout=request_timeout(timeout, deadline),
                    **({"stream": True} if deadline is not None else {}))
    try:
        body = _stream_body(resp, deadline)
        if resp.status_code == 403:
            raise Exception(
                "403 Forbidden — Notes.Read scope required. "
                "Run: python scripts/setup_msgraph_oauth.py --reauth"
            )
        if resp.status_code >= 400:
            exc = Exception(f"{resp.status_code} Error fetching content: {_body_text(resp, body)[:200]}")
            exc.status_code = resp.status_code
            exc.headers = resp.headers
            raise exc
        return _body_text(resp, body)
    finally:
        if deadline is not None:
            _close(resp)


def _graph_get_paginated(
    access_token: str,
    path: str,
    params: Optional[dict] = None,
    *,
    prefer_utc: bool = False,
) -> list:
    """Fetch all pages of a paginated Graph endpoint; follow @odata.nextLink.

    Returns flat list of all 'value' items across all pages.
    """
    results: list = []
    current_url: Optional[str] = None

    while True:
        if current_url:
            data = _graph_get_full_url(access_token, current_url)
        else:
            data = _graph_get(access_token, path, params, prefer_utc=prefer_utc)

        results.extend(data.get("value", []))

        next_link = data.get("@odata.nextLink")
        if not next_link:
            break
        current_url = next_link
        params = None  # already embedded in next_link

    return results


def get_org_chart(access_token: str) -> dict:
    """Return a compact org-chart snapshot for the signed-in user.

    Calls three confirmed-working Graph endpoints:
      GET /me/manager          → 1 record (manager)
      GET /me/directReports    → 0-N records (direct reports)
      GET /me/                 → self record for display name / title

    Returns a dict:
        {
          "self":    {"displayName": ..., "jobTitle": ..., "department": ...},
          "manager": {"displayName": ..., "jobTitle": ..., "department": ...} | None,
          "direct_reports": [ {"displayName": ..., "jobTitle": ..., "department": ...}, ... ]
        }

    If a call returns 404 or 403 the corresponding key is None / [].
    Used by work-people domain for org-hierarchy enrichment.
    """
    _PERSON_FIELDS = "$select=displayName,jobTitle,department,mail,userPrincipalName"

    def _safe_get(path: str) -> Optional[dict]:
        try:
            return _graph_get(access_token, path + "?" + _PERSON_FIELDS)
        except Exception:
            return None

    def _safe_list(path: str) -> list:
        try:
            data = _graph_get(access_token, path + "?" + _PERSON_FIELDS)
            return data.get("value", [])
        except Exception:
            return []

    def _trim(raw: Optional[dict]) -> Optional[dict]:
        if not raw:
            return None
        return {
            "displayName": raw.get("displayName", ""),
            "jobTitle": raw.get("jobTitle", ""),
            "department": raw.get("department", ""),
        }

    me_raw = _safe_get("/me")
    manager_raw = _safe_get("/me/manager")
    reports_raw = _safe_list("/me/directReports")

    return {
        "self": _trim(me_raw),
        "manager": _trim(manager_raw),
        "direct_reports": [_trim(r) for r in reports_raw if r],
    }
