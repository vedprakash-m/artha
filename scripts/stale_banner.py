#!/usr/bin/env python3
"""Pull-only Catch-up freshness and Coverage display."""
from __future__ import annotations

import json
import os
import re
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

sys.dont_write_bytecode = True
sys.path.insert(0, str(Path(__file__).resolve().parent))
from lib.cli_base import StrictArgumentParser
from lib.private_overrides import private_override

THRESHOLD_HOURS = 48
_FRONTMATTER_RE = re.compile(r"^---\n(.*?)\n---", re.DOTALL)
_LAST_RE = re.compile(r"^last_catch_up:\s*[\"']?([^\"'\n]+)[\"']?\s*$", re.MULTILINE)


def _parse(value: str) -> datetime:
    parsed = datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)


def _age(delta_hours: float) -> str:
    if delta_hours < 1:
        return "under 1h ago"
    if delta_hours < 48:
        return f"{int(delta_hours)}h ago"
    return f"{int(delta_hours // 24)} days ago"


def read_last_catch_up(health_check: Path) -> str | None:
    try:
        fm = _FRONTMATTER_RE.match(Path(health_check).read_text(encoding="utf-8"))
    except (OSError, UnicodeError):
        return None
    match = _LAST_RE.search(fm.group(1)) if fm else None
    return match.group(1).strip() if match else None


def read_core_catch_up(core_health: Path) -> str | None:
    try:
        data = json.loads(Path(core_health).read_text(encoding="utf-8"))
        return str(data["last_catch_up"]) if data.get("mode") == "authoritative" else None
    except (OSError, ValueError, KeyError, AttributeError, TypeError):
        return None


def latest(*stamps: str | None) -> str | None:
    parsed = []
    for stamp in stamps:
        if stamp:
            try:
                parsed.append((_parse(stamp), stamp))
            except ValueError:
                continue
    return max(parsed)[1] if parsed else next((s for s in stamps if s), None)


def take_stop_failures(local: Path, *, consume: bool = True) -> list[str]:
    path = Path(local) / "stop-hook-failures.log"
    try:
        lines = [line.strip() for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]
        if consume:
            path.unlink()
    except OSError:
        return []
    return lines[-3:]


def _latest_recorded_run(entries: dict[str, Any] | None) -> datetime | None:
    newest = None
    for entry in (entries or {}).values():
        stamp = ((entry or {}).get("last_run") or {}).get("at")
        try:
            moment = _parse(stamp) if stamp else None
        except ValueError:
            moment = None
        if moment is not None and (newest is None or moment > newest):
            newest = moment
    return newest


def _recorded_banner(line: str, record: dict[str, Any], current: datetime, threshold_hours: float) -> str:
    """One line: problem sources whatever their age, then old ones, then skipped ones."""
    from lib.connector_coverage import recorded_gaps, skipped_text
    if record["unknown"]:
        parts = [f"per-source results unknown: {record['unknown']}"]
        warn = True
    else:
        parts = recorded_gaps(record, current.isoformat())
        warn = len(parts) > (1 if record["legacy"] else 0)
        stale = []
        for name, (status, last) in record["sources"].items():
            fresh_status = status == "complete" or record["legacy"] and record["behind"][name] == last
            if fresh_status and last and (current - last).total_seconds() / 3600 > threshold_hours:
                stale.append(f"{name} {_age((current - last).total_seconds() / 3600)}")
        if stale:
            parts.append("sources last fetched: " + "; ".join(stale))
            warn = True
        parts += filter(None, [skipped_text(record["skipped"])])
    if not parts:
        return line
    line = f"{line.rstrip('.')}; {'; '.join(parts)}."
    return "⚠ " + line if warn and not line.startswith("⚠") else line


def build_banner(*, now: str | None, last_catch_up: str | None, entries: dict[str, Any],
                 threshold_hours: float = THRESHOLD_HOURS, recorded: dict[str, Any] | None = None) -> str:
    current = _parse(now) if now else datetime.now(timezone.utc)
    if not last_catch_up:
        line = "⚠ Last Catch-up: no completed Catch-up on record — say `brief` to start one."
    else:
        try:
            hours = max(0.0, (current - _parse(last_catch_up)).total_seconds() / 3600)
        except ValueError:
            hours = None
        if hours is None:
            line = "⚠ Last Catch-up: unreadable timestamp in health-check.md."
        elif hours > threshold_hours:
            line = f"⚠ Last Catch-up: {_age(hours)} — anything new since then is unseen. Say `brief` to refresh."
        else:
            line = f"Last Catch-up: {_age(hours)}."
    if recorded:
        # The shared history row describes the latest Catch-up, whichever machine ran it.
        return _recorded_banner(line, recorded, current, threshold_hours)
    recorded_at = _latest_recorded_run(entries)
    if recorded_at is not None and last_catch_up:
        try:
            behind = (_parse(last_catch_up) - recorded_at).total_seconds() / 3600
        except ValueError:
            behind = 0.0
        if behind > threshold_hours:
            age = _age(max(0.0, (current - recorded_at).total_seconds() / 3600))
            return (line.rstrip(".") + f". Per-source freshness was last recorded on this machine {age}; "
                    "the latest Catch-up left no per-source record here.")
    stale = []
    for name, entry in sorted((entries or {}).items()):
        success = (entry or {}).get("last_success_at")
        if success:
            try:
                age = (current - _parse(success)).total_seconds() / 3600
            except ValueError:
                continue
            if age > threshold_hours:
                stale.append(f"{name} {_age(age)}")
        elif (entry or {}).get("failing_since"):
            stale.append(f"{name} never fetched successfully")
    if stale:
        line = line.rstrip(".") + ". Sources last fetched: " + "; ".join(stale) + "."
        if not line.startswith("⚠"):
            line = "⚠ " + line
    return line


def _default_paths() -> tuple[Path, Path]:
    root = Path(__file__).resolve().parent.parent
    local = os.environ.get("ARTHA_LOCAL_DIR") or str(Path.home() / ".artha-local")
    return root / "state" / "health-check.md", Path(local).expanduser() / "connector_coverage.json"


def main(argv: list[str] | None = None) -> int:
    parser = StrictArgumentParser(add_help=False)
    for name in ("health-check", "coverage", "core-health", "now"):
        parser.add_argument(f"--{name}")
    for name in ("coverage-line", "mychronicles-coverage"):
        parser.add_argument(f"--{name}", action="store_true")
    legacy_suffix = private_override("archive_legacy_option_suffix", "")
    for operation in ("check", "discover", "backfill"):
        flags = [f"--{operation}-mychronicles"]
        if isinstance(legacy_suffix, str) and re.fullmatch(r"[a-z]+", legacy_suffix) and legacy_suffix != "mychronicles":
            flags.append(f"--{operation}-{legacy_suffix}")
        parser.add_argument(*flags, action="store_true")
    options = parser.parse_args(sys.argv[1:] if argv is None else argv)
    if options.coverage_line and options.mychronicles_coverage:
        parser.error("choose one Coverage mode")
    if options.discover_mychronicles and options.backfill_mychronicles:
        parser.error("choose one MyChronicles mode")
    if any((options.check_mychronicles, options.discover_mychronicles, options.backfill_mychronicles)) and not (
        options.coverage_line or options.mychronicles_coverage
    ):
        parser.error("MyChronicles options require a Coverage mode")
    hc, cov = _default_paths()
    hc = Path(options.health_check) if options.health_check else hc
    cov = Path(options.coverage) if options.coverage else cov
    core = Path(options.core_health) if options.core_health else cov.parent / "catchup_core" / "health.json"
    history_file = hc.parent / "catch_up_runs.yaml"
    health_stamp = latest(read_last_catch_up(hc), read_core_catch_up(core))
    if options.coverage_line or options.mychronicles_coverage:
        try:
            from lib.connector_coverage import CoverageStore, line_from_store, read_history
            store = CoverageStore(cov)
            archive_result = None
            requested = options.mychronicles_coverage or options.check_mychronicles
            if requested:
                try:
                    from mychronicles import catchup_coverage
                except ModuleNotFoundError as exc:
                    if exc.name != "mychronicles":
                        raise
                    archive_result = "MyChronicles not installed"
                else:
                    archive_result = catchup_coverage(backfill=True) if options.backfill_mychronicles else (
                        catchup_coverage(discover=True) if options.discover_mychronicles else catchup_coverage()
                    )
            print(line_from_store(store, now=options.now, archive_result=archive_result,
                                  archive_check_requested=requested,
                                  history=read_history(history_file), last_catch_up=health_stamp))
        except Exception as exc:
            print(f"Coverage: unknown ({type(exc).__name__}).")
        return 0
    try:
        from lib.connector_coverage import read_history, recorded_catch_up
        recorded = recorded_catch_up(read_history(history_file), health_stamp)
        entries = {}
        if not recorded:
            try:
                entries = json.loads(cov.read_text(encoding="utf-8")).get("connectors", {})
            except (OSError, ValueError, AttributeError):
                pass
        row_stamp = recorded["at"].isoformat() if recorded and recorded["at"] else None
        print(build_banner(now=options.now, last_catch_up=latest(health_stamp, row_stamp),
                           entries=entries, recorded=recorded))
        for failure in take_stop_failures(cov.parent, consume=False):
            print(f"⚠ Previous session ended with an omission: {failure}")
    except Exception as exc:
        print(f"Last Catch-up: unknown ({type(exc).__name__}).")
    return 0


if __name__ == "__main__":
    sys.exit(main())
