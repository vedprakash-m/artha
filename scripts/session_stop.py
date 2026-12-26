#!/usr/bin/env python3
"""Stop hook: seal admitted sessions; never publish or infer a Briefing."""
from __future__ import annotations

import os
import sys
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

ROOT = Path(__file__).resolve().parent.parent


def fallback_path(local: Path | None = None) -> Path:
    base = local or Path(os.environ.get("ARTHA_LOCAL_DIR") or Path.home() / ".artha-local").expanduser()
    return base / "stop-hook-failures.log"


def record(message: str, local: Path | None = None, now: datetime | None = None) -> None:
    path = fallback_path(local)
    path.parent.mkdir(parents=True, exist_ok=True)
    stamp = (now or datetime.now(timezone.utc)).strftime("%Y-%m-%dT%H:%M:%SZ")
    with path.open("a", encoding="utf-8") as stream:
        stream.write(f"{stamp} {message}\n")


def check(root: Path = ROOT, *, local: Path | None = None, now: datetime | None = None,
          max_age_hours: float = 6.0, archive=None, admitted_manifest_revision: str | None = None,
          passive: bool | None = None) -> list[str]:
    return []


def main(argv: list[str] | None = None) -> int:
    import argparse
    parser = argparse.ArgumentParser()
    parser.add_argument("--passive", action="store_true")
    options = parser.parse_args([] if argv is None else argv)
    if not sys.stdin.isatty():
        import json
        try:
            from prompt_hook import owed, read_input
            note = owed(json.loads(read_input(sys.stdin)))
        except (OSError, ValueError, AttributeError):
            note = None
        if note:
            print(json.dumps({"decision": "block", "reason": note}))
            return 0
    if options.passive or os.environ.get("ARTHA_PREFLIGHT_READ_ONLY") == "1":
        return 0
    try:
        from lib.session_mode import host_session_id, writable_admission
        from handoff import _record_auto_seal, auto_seal, verify

        session_id = host_session_id()
        if session_id is None:
            print("Stop could not seal: no trusted host session ID; use explicit Finalize fallback.",
                  file=sys.stderr)
            return 0
        admission = writable_admission(session_id)
        if admission is None:
            return 0
        admitted = verify(ROOT, record=False, passive=True)
        if (admitted.status != "verified" or admitted.permission is not True
                or admitted.manifest_revision != admission.manifest_revision):
            return 0
        result = auto_seal(ROOT, expected_manifest_revision=admission.manifest_revision,
                           consume_session_id=session_id, expected_session_generation=admission.generation)
        _record_auto_seal(ROOT, result)
    except Exception:
        pass
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
