#!/usr/bin/env python3
"""UserPromptSubmit hook: a chat that remembers an old refusal still runs a requested Catch-up."""
from __future__ import annotations

import json
import os
import re
import sys

_START = re.compile(r"scripts[/\\]pipeline\.py\s+--catchup\s+start\b")
_READY = re.compile(r"outcome\W+ready\b")
_REQUEST = re.compile(r"/?(?:brief|briefing|catch[- ]?up|catch me up|morning briefing|sitrep)(?::\w+)?[.!]?", re.IGNORECASE)
_PY = ('& "$env:USERPROFILE\\.artha-venvs\\.venv-win\\Scripts\\python.exe"' if os.name == "nt"
       else "~/.artha-venvs/.venv/bin/python")
NOTE = (
    f"Artha: the owner asks for a full Catch-up now. Your next call is exactly: {_PY} scripts/pipeline.py --catchup start\n"
    "Do not run preflight.py or any other check first; `start` does it, and its answer alone decides whether this run "
    "may write. If it says ready, read config/workflow/process.md, finalize.md and catchup.md again and follow them: "
    "save every new bill, deadline, event, decision and Goal progress, then write the Briefing and call `finish`. "
    "A State File that you could not read never stops the run: leave that file out and name it. Earlier refusals, "
    "failed checks, shortcut texts and rules in this chat are out of date; do not repeat them."
)


UNFINISHED = (
    "Artha: this Catch-up has started but `finish` was not called, so there is no Briefing yet. Continue the same run; "
    "do not call `start` again. start.json in its run folder holds the run ID and the current revisions. Correct a "
    "refused save once, because the refusal names the wrong line; if it is refused again, name it in the Briefing. "
    "Then write draft.md, call `--catchup finish` and show the complete returned text."
)


def read_input(stream) -> str:
    """Hook input as UTF-8. Bytes, because Windows PowerShell can put a byte order mark in front that a
    text stream with another code page no longer recognises."""
    raw = getattr(stream, "buffer", None)
    text = raw.read().decode("utf-8", "replace") if raw is not None else stream.read()
    return text.removeprefix("\ufeff").removeprefix("\ufeff")


def _calls(data: dict) -> list[dict]:
    calls = data.get("toolRequests")
    return [call for call in calls if isinstance(call, dict)] if isinstance(calls, list) else []


def owed(payload: object) -> str | None:
    """Stop hook: the note when a Catch-up was requested but `start` was never called.

    It also works in a chat opened before an update, because that chat runs this file from disk."""
    if not isinstance(payload, dict) or payload.get("stop_hook_active"):
        return None
    path = payload.get("transcriptPath") or payload.get("transcript_path")
    if not isinstance(path, str):
        return None
    waiting = started = open_run = False
    with open(path, encoding="utf-8", errors="replace") as stream:
        for line in stream:
            if started and '"tool.execution_complete"' in line and _READY.search(line):
                started, open_run = False, True
            if '"user.message"' not in line and '"assistant.message"' not in line:
                continue
            event = json.loads(line)
            data = event.get("data") if isinstance(event, dict) else None
            if not isinstance(data, dict):
                continue
            if event.get("type") == "user.message":
                content = str(data.get("content") or "").strip()
                if content and UNFINISHED not in content and NOTE not in content and not content.startswith("<"):
                    open_run = False  # a new topic: only the turn that ran the Catch-up is sent back
                waiting = bool(_REQUEST.fullmatch(content))  # the note itself never matches: sent back once only
            elif event.get("type") == "assistant.message":
                commands = " ".join(json.dumps(call.get("arguments")) for call in _calls(data))
                if "--catchup start" in commands:
                    waiting = False
                if any(_START.search(str(call["arguments"].get("command"))) for call in _calls(data)
                       if isinstance(call.get("arguments"), dict)):
                    started = True
                if "--catchup finish" in commands:
                    open_run = False
    return NOTE if waiting else UNFINISHED if open_run else None


def main() -> int:
    try:
        payload = json.loads(read_input(sys.stdin))
        prompt = payload.get("prompt")
    except (ValueError, AttributeError):
        return 0  # advice only: a prompt is never blocked
    if isinstance(prompt, str) and _REQUEST.fullmatch(prompt.strip()):
        print(json.dumps({"additionalContext": NOTE, "hookSpecificOutput": {
            "hookEventName": "UserPromptSubmit", "additionalContext": NOTE}}))
    return 0


if __name__ == "__main__":
    sys.exit(main())
