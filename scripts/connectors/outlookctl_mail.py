"""Read-only Work Inbox metadata from Classic Outlook via outlookctl."""

from __future__ import annotations

import json
import os
import platform
import re
import shutil
import subprocess
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Iterator

from lib.bounded_process import run_bounded

_ALLOWED = frozenset({"list", "get"})
_TIMEOUT = 60
_READY_TIMEOUT = 45  # a closed Classic Outlook has to start before any query
_QUERY_TIMEOUT = 40
_SOURCE = "outlookctl_mail"
_ID = re.compile(r"[0-9A-Fa-f]{1,2048}", re.ASCII)


def _resolve_launcher(configured: str | None = None) -> str:
    path = configured if configured is not None else shutil.which("outlookctl")
    if not path:
        raise RuntimeError(f"{_SOURCE}: native .exe launcher not found")
    if Path(path).suffix.casefold() != ".exe":
        raise RuntimeError(f"{_SOURCE}: native .exe launcher required")
    if not Path(path).is_absolute():
        raise RuntimeError(f"{_SOURCE}: launcher absolute path required")
    if not Path(path).is_file():
        raise RuntimeError(f"{_SOURCE}: native .exe launcher not found")
    return str(path)


def _id(value: Any, label: str) -> str:
    if not isinstance(value, str) or not value:
        raise ValueError(f"{_SOURCE}: missing {label}")
    if _ID.fullmatch(value) is None:
        raise ValueError(f"{_SOURCE}: invalid {label}")
    return value


def _message_id(item: dict) -> str:
    identifier = item.get("id")
    if isinstance(identifier, dict):
        return _text(identifier.get("entry_id"))
    return _text(identifier or item.get("entry_id") or item.get("message_id"))


def _store_id(item: dict) -> str:
    identifier = item.get("id")
    if isinstance(identifier, dict):
        return _text(identifier.get("store_id"))
    return _text(item.get("store_id") or item.get("store") or item.get("storeId"))


def _run_outlookctl(command: str, *args: str, timeout: float = _TIMEOUT,
                    deadline: float | None = None, launcher: str | None = None) -> dict:
    if command not in _ALLOWED:
        raise ValueError(f"{_SOURCE}: subcommand refused: {command}")
    if command == "get":
        if len(args) != 4 or args[0] != "--id" or args[2] != "--store":
            raise ValueError(f"{_SOURCE}: get requires --id and --store")
        _id(args[1], "message ID")
        _id(args[3], "store ID")
    executable = _resolve_launcher(launcher)
    try:
        result = run_bounded(
            [executable, command, *args, "--output", "json"],
            timeout=timeout, deadline=deadline,
            env={**os.environ, "PYTHONIOENCODING": "utf-8", "PYTHONUTF8": "1"},
        )
    except subprocess.TimeoutExpired as exc:
        raise RuntimeError(f"{_SOURCE}: timeout") from exc
    if result.stdout_truncated or result.stderr_truncated:
        raise RuntimeError(f"{_SOURCE}: output exceeded its bound")
    if result.returncode != 0:
        raise RuntimeError(f"{_SOURCE}: outlookctl returned {result.returncode}")
    try:
        text = result.stdout.decode("utf-8", errors="strict")
    except UnicodeDecodeError as exc:
        raise RuntimeError(f"{_SOURCE}: invalid UTF-8") from exc
    try:
        payload = json.loads(text)
    except json.JSONDecodeError as exc:
        raise RuntimeError(f"{_SOURCE}: invalid JSON") from exc
    if not isinstance(payload, dict):
        raise RuntimeError(f"{_SOURCE}: expected a JSON object")
    return payload


def _date(value: Any) -> datetime | None:
    if not isinstance(value, str) or not value:
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    return parsed.astimezone(timezone.utc)


def _text(value: Any) -> str:
    return value if isinstance(value, str) else ""


def _sender(value: Any) -> str:
    if isinstance(value, dict):
        address = _text(value.get("address") or value.get("email") or value.get("email_address"))
        name = _text(value.get("name") or value.get("display_name"))
        return f"{name} <{address}>" if name and address else (address or name)
    return _text(value)


def _folder(item: dict) -> str:
    folder = item.get("folder") or item.get("folder_name")
    if isinstance(folder, dict):
        folder = folder.get("name")
    return _text(folder)


def _folder_identity(folder: Any) -> bool:
    if not isinstance(folder, dict):
        return True
    for key in ("folder_type", "folder_id", "id"):
        if key not in folder:
            continue
        value = folder[key]
        if type(value) is int:
            return value == 6
        if isinstance(value, str):
            return value.casefold() in {"6", "inbox"}
        return False
    return True


def _received(item: dict) -> str:
    return _text(item.get("received") or item.get("received_at") or item.get("received_time")
                  or item.get("received_datetime"))


def _record(item: dict, detail: dict, folder: str = "Inbox") -> dict:
    merged = {**item, **detail}
    sender = merged.get("sender") or merged.get("from") or merged.get("sender_email")
    received_text = _received(detail) or _received(item)
    received = _date(received_text)
    read = merged.get("is_read", merged.get("read"))
    if type(read) is not bool:
        unread = merged.get("unread")
        read = not unread if type(unread) is bool else None
    subject = merged.get("subject") if isinstance(merged.get("subject"), str) else merged.get("title")
    record = {
        "id": _message_id(merged),
        "subject": _text(subject),
        "from": _sender(sender),
        "received": received.isoformat().replace("+00:00", "Z") if received else "",
        "date_iso": received.astimezone(timezone.utc).isoformat().replace("+00:00", "Z") if received else "",
        "folder": _folder(merged) or folder,
        "is_read": read,
        "ownership": "work",
        "source": _SOURCE,
    }
    return record


def _list_item(item: dict) -> tuple[str, str, datetime]:
    identifier = item.get("id")
    if not isinstance(identifier, dict):
        raise RuntimeError(f"{_SOURCE}: missing message ID")
    message_id = _message_id(item)
    store_id = _store_id(item)
    if not message_id:
        raise RuntimeError(f"{_SOURCE}: missing message ID")
    if not store_id:
        raise RuntimeError(f"{_SOURCE}: missing store ID")
    try:
        _id(message_id, "message ID")
        _id(store_id, "store ID")
    except ValueError as exc:
        raise RuntimeError(str(exc)) from exc
    if "subject" not in item or not isinstance(item["subject"], str):
        raise RuntimeError(f"{_SOURCE}: invalid subject")
    sender = item.get("from")
    if not isinstance(sender, dict) or any(
        key not in sender or not isinstance(sender[key], str) for key in ("name", "email")
    ):
        raise RuntimeError(f"{_SOURCE}: invalid sender")
    if type(item.get("unread")) is not bool:
        raise RuntimeError(f"{_SOURCE}: invalid unread status")
    received_text = _received(item)
    if not received_text:
        raise RuntimeError(f"{_SOURCE}: missing received")
    received = _date(received_text)
    if received is None:
        raise RuntimeError(f"{_SOURCE}: invalid received timestamp")
    if not _folder_identity(item.get("folder") or item.get("folder_name")):
        raise RuntimeError(f"{_SOURCE}: Inbox only")
    return message_id, store_id, received


def _validate_message(detail: Any, message_id: str) -> dict:
    if isinstance(detail, dict):
        detail = detail.get("message", detail.get("item", detail))
    if not isinstance(detail, dict):
        raise RuntimeError(f"{_SOURCE}: get response must contain a message object")
    if not detail:
        raise RuntimeError(f"{_SOURCE}: empty get response")
    if not _message_id(detail):
        raise RuntimeError(f"{_SOURCE}: missing message ID")
    try:
        detail_id = _id(_message_id(detail), "message ID")
    except ValueError as exc:
        raise RuntimeError(str(exc)) from exc
    if detail_id != message_id:
        raise RuntimeError(f"{_SOURCE}: message ID mismatch")
    received = _received(detail)
    if received and _date(received) is None:
        raise RuntimeError(f"{_SOURCE}: invalid received timestamp")
    return detail


def fetch(*, since: str = "", max_results: int = 50, auth_context: dict,
          source_tag: str = _SOURCE, now: datetime | None = None,
          timeout: float = _TIMEOUT, **kwargs: Any) -> Iterator[dict]:
    """Fetch at most 50 Inbox messages in a two-day window, without bodies."""
    if platform.system() != "Windows":
        return
    if kwargs.get("ownership", "work") != "work" or kwargs.get("surface", "work") != "work":
        raise ValueError(f"{_SOURCE}: Work ownership required")
    if kwargs.get("folder", kwargs.get("folders", "inbox")) not in ("inbox", "Inbox", ["inbox"]):
        raise ValueError(f"{_SOURCE}: Inbox only")
    if type(max_results) is not int or max_results < 0:
        raise ValueError(f"{_SOURCE}: max_results must be nonnegative")
    if max_results == 0:
        return
    if type(timeout) not in (float, int) or timeout <= 0:
        raise ValueError(f"{_SOURCE}: timeout must be positive")
    current = now or datetime.now(timezone.utc)
    minimum = current - timedelta(days=2)
    lower = minimum
    requested = _date(since)
    if since and requested is None:
        raise ValueError(f"{_SOURCE}: invalid since timestamp")
    if requested is not None and requested > lower:
        lower = requested
    lower_text = lower.isoformat()
    if since and requested is not None and requested >= minimum:
        supplied = datetime.fromisoformat(since.replace("Z", "+00:00"))
        if supplied.tzinfo is None:
            supplied = supplied.astimezone()
        lower_text = supplied.isoformat()
    deadline = kwargs.get("deadline")
    if deadline is None:
        deadline = time.monotonic() + timeout
    if type(deadline) not in (int, float) or not time.monotonic() < deadline:
        raise RuntimeError(f"{_SOURCE}: timeout")
    limit = min(max_results, 50)
    launcher = kwargs.get("launcher")
    ready_limit = min(_READY_TIMEOUT, timeout, deadline - time.monotonic())
    try:
        _run_outlookctl("list", "--folder", "inbox", "--count", "1",
                        timeout=ready_limit, deadline=deadline, launcher=launcher)
    except RuntimeError as exc:
        if str(exc) != f"{_SOURCE}: timeout":
            raise
        raise RuntimeError(
            f"{_SOURCE}: timeout waiting for Outlook to be ready ({ready_limit:.0f}s)"
        ) from exc
    remaining = min(_QUERY_TIMEOUT, timeout, deadline - time.monotonic())
    if remaining <= 0:
        raise RuntimeError(f"{_SOURCE}: timeout")
    payload = _run_outlookctl("list", "--folder", "inbox", "--count", str(limit),
                              "--since", lower_text, timeout=remaining, deadline=deadline,
                              launcher=launcher)
    folder = _folder(payload)
    if not _folder_identity(payload.get("folder")):
        raise RuntimeError(f"{_SOURCE}: Inbox only")
    items = payload.get("items")
    if not isinstance(items, list) or any(not isinstance(item, dict) for item in items):
        raise RuntimeError(f"{_SOURCE}: list response must contain message objects")
    seen = set()
    for item in items:
        if len(seen) >= limit:
            break
        message_id, store_id, received = _list_item(item)
        if received < lower or received > current:
            continue
        key = (message_id, store_id)
        if key in seen:
            continue
        seen.add(key)
        yield _record(item, {}, folder or "Inbox")


def health_check(auth_context: dict) -> bool:
    """Availability only; never fetches mail during health checks."""
    if platform.system() != "Windows":
        return True
    try:
        _resolve_launcher()
        return True
    except RuntimeError:
        return False
