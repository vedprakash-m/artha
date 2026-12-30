"""One Catch-up path. The command layer only parses and dispatches."""

from __future__ import annotations

import difflib
import hashlib
import json
import os
import re
import secrets
import shutil
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo


def _root() -> Path:
    return Path(__file__).resolve().parents[2]


def _local() -> Path:
    from lib.local_paths import local_dir_path
    return local_dir_path()


def _run_dir(run_id: str) -> Path:
    return _local() / "catchup" / run_id


def _sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _held_target(path: Path) -> Path | None:
    """Return the recorded path of a hold; spelling with other capitals is the same file."""
    from lib.write_refusals import HOLD_REASON, list_refusals
    wanted = path.absolute().as_posix().casefold()
    return next((Path(key) for key, entry in list_refusals().items()
                 if key.casefold() == wanted and str(entry.get("reason", "")).startswith(HOLD_REASON)), None)


def _verify_hold(path: Path) -> None:
    from catchup_core.vault import VaultError, validate_structure
    from lib.sync_conflicts import ConflictScanUnknown, find_conflicts
    from lib.write_refusals import clear_refusal
    held = _held_target(path)
    if held is None:
        return
    path = held
    try:
        if find_conflicts(path):
            return
        if path.suffix == ".age":
            from foundation import get_age_vault
            text = get_age_vault(state_dir=path.parent).read(path.name.removesuffix(".md.age"))
        else:
            text = path.read_text(encoding="utf-8")
        if not validate_structure(text, path.name.removesuffix(".md.age") if path.suffix == ".age" else path.stem).ok:
            return
    except (ConflictScanUnknown, OSError, UnicodeError, ValueError, VaultError):
        return
    clear_refusal(path)


def _reconcile_holds() -> list[str]:
    from lib.write_refusals import HOLD_REASON, list_refusals
    held = []
    for name, entry in list_refusals().items():
        if not str(entry.get("reason", "")).startswith(HOLD_REASON):
            continue
        path = Path(name)
        if not path.is_relative_to((_root() / "state").resolve()):
            continue
        _verify_hold(path)
        if _held_target(path):
            held.append(path.relative_to(_root()).as_posix())
    return held


def _digests(root: Path) -> dict[str, str]:
    from state_guard import _state_files
    return {path.relative_to(root).as_posix(): _sha(path.read_bytes())
            for path in _state_files(root / "state", include_work=False) if path.is_file()}


# State Files that skills write while a Catch-up starts; preflight writes health-check.md.
# Only what a step really changed is taken as its own. An edit made to the same file during that step looks the same.
_SKILL_WRITES = frozenset(f"state/{name}" for name in (
    "career_search.md", "gallery.yaml", "home_intelligence.md", "home_iot.md", "watch_backlog.yaml",
))


def _written(before: dict[str, str], after: dict[str, str], names: frozenset[str]) -> dict[str, str | None]:
    """What one of start's own steps left in the files it writes, when it changed them."""
    return {name: after.get(name) for name in names if after.get(name) != before.get(name)}


def _without_backup(observed: dict[str, str]) -> set[str]:
    """Files whose observed version the newest verified snapshot does not hold."""
    from planning_signals import backup_lookup
    holds = backup_lookup()
    return {name for name, digest in observed.items() if name != "state/.handoff.json" and not holds(name, digest)}


def _keep_before_replacing(run_id: str, path: Path) -> None:
    """A file credited to start's own steps may hold a user edit: back it up before its first replacement."""
    import checkpoint

    name = path.relative_to(_root()).as_posix()
    record = checkpoint.require_current(run_id)
    same = os.path.normcase(name)
    own = {os.path.normcase(item): item for item in record.get("own_writes", ())}
    saved = any(os.path.normcase(item) == same and entry.get("revision") for item, entry in record["writes"].items())
    if saved or same not in own or not path.is_file():
        return
    needed = {own[same]: _sha(path.read_bytes())}
    if _without_backup(needed):
        code, message = _snapshot(_root())
        if code or _without_backup(needed):
            raise ValueError(f"not saved: {name} could not be backed up first" + (f": {message}" if code else ""))


def _refs(root: Path) -> dict[str, int]:
    from lib.state_writer import _connector_item_refs
    path = root / "state" / "open_items.md"
    return dict(_connector_item_refs(path.read_text(encoding="utf-8"))[0]) if path.is_file() else {}


def _history(root: Path) -> list[dict]:
    from health_check_writer import _load_catch_up_runs
    return _load_catch_up_runs(root / "state" / "catch_up_runs.yaml")


def _backup_warnings() -> list:
    from lib.state_frontmatter import field_value, split_frontmatter
    path = _root() / "state" / "health-check.md"
    if not path.is_file():
        return []
    parts = split_frontmatter(path.read_text(encoding="utf-8"))
    raw = field_value(parts.metadata, "backup_warnings") if parts else None
    if not raw:
        return []
    try:
        value = json.loads(raw)
    except ValueError:
        return []
    return [item for item in value if isinstance(item, dict) and item.get("kind") in {"gfs", "mirror"}] if isinstance(value, list) else []


def _safe_warnings(warnings) -> list:
    """Warnings pass the Briefing's scan before they are stored or returned; an unsafe one keeps only its kind."""
    from planning_signals import check_final_text
    from state_guard import warning_kind, warning_message
    safe: list = []
    for item in warnings or []:
        kind = warning_kind(item) if warning_kind(item) in {"gfs", "mirror", "backup"} else None
        # One line without "#": the history writer refuses to update a row that looks commented.
        message = " ".join(warning_message(item).split()).replace("#", "no.")
        try:
            check_final_text(message)
        except (ValueError, RuntimeError):
            kind = kind or "backup"
            message = f"{kind} warning: details withheld"
        safe.append({"kind": kind, "message": message} if kind else message)
    return safe


def _reason(message: str) -> str:
    from state_guard import warning_message
    safe = _safe_warnings([message] if message else [])
    return warning_message(safe[0]) if safe else "backup protection failed"


def _record_run_warnings(run_id: str, warnings: list) -> bool:
    """Keep this run's warnings on its own history row, so a later run cannot change what a repeat returns."""
    import health_check_writer
    row = next((row for row in _history(_root()) if (row.get("run_id") or row.get("id")) == run_id), None)
    if row is None or row.get("backup_warnings", []) == warnings:
        return False
    health_check_writer._upsert_managed_run({**row, "backup_warnings": warnings})
    return True


def _save_backup_warnings(run_id: str, warnings: list) -> bool:
    from lib.state_frontmatter import with_frontmatter_fields
    from lib.state_writer import read_versioned, write
    path = _root() / "state" / "health-check.md"
    warnings = [item for item in warnings if isinstance(item, dict) and item.get("kind") in {"gfs", "mirror"}]
    if not path.is_file() or _backup_warnings() == warnings:
        return False
    content, token = read_versioned(path)
    proposed = with_frontmatter_fields(content, {"backup_warnings": json.dumps(warnings, ensure_ascii=False)})
    result = write(path, proposed, domain="health-check", source="catchup", expected_token=token,
                   snapshot=False, pii_check=False, run_id=run_id)
    if not result.success:
        raise RuntimeError("backup warnings could not be saved")
    return True


def _eligibility() -> str | None:
    import preflight
    checks = preflight.run_preflight(read_only=True, quiet=True, handoff_check=True)
    failures = [check.message for check in checks if check.severity == "P0" and not check.passed
                and check.status not in {"not_applicable", "unknown"}]
    if failures:
        return "; ".join(failures)
    from catchup_core.vault import VaultUnavailable, find_age_bin
    from foundation import get_private_key
    try:
        if not find_age_bin() or not get_private_key():
            return "private key is missing"
    except (VaultUnavailable, SystemExit):
        return "private key is missing"
    return None


def _preflight_writes() -> tuple[str | None, bool]:
    import preflight
    from lib.credentials import CredentialStoreFull
    from lib.private_overrides import DevicePolicyError

    checks = preflight.run_preflight(quiet=True, handoff_check=True, skip_backup=True)
    gmail_store_full = any(
        check.name == "Gmail token freshness" and not check.passed
        and check.reason == CredentialStoreFull.reason and check.message == CredentialStoreFull.message
        for check in checks
    )
    try:
        preflight.run_owned_writes()
    except DevicePolicyError as exc:
        return str(exc), gmail_store_full
    return None, gmail_store_full


def _skills() -> str | None:
    import skill_runner
    previous = sys.argv
    try:
        sys.argv = ["skill_runner.py"]
        try:
            result = skill_runner.main(catchup=True)
        except SystemExit as exc:
            result = exc.code
        return "skills failed" if result else None
    finally:
        sys.argv = previous


def _collect(run: dict) -> dict:
    import pipeline
    return pipeline.collect(run)


_RADAR_FAILURE = "AI Trend Radar failed; no ideas today."


def _radar_seen(path: Path) -> list[str]:
    try:
        with path.open(encoding="utf-8") as handle:
            values = json.loads(handle.read(18000))
    except FileNotFoundError:
        return []
    if not isinstance(values, list) or not all(isinstance(value, str) and re.fullmatch(r"[a-f0-9]{64}", value)
                                               for value in values):
        raise ValueError("Radar history is invalid")
    return values[-256:]


def _radar(evidence: Path) -> dict[str, str] | None:
    from lib.bounded_process import run_bounded
    from subprocess import TimeoutExpired

    scripts = _root() / "scripts"
    try:
        # A separate worker bounds even slow disk reads and bad input; no State or provider calls.
        result = run_bounded([
            sys.executable, "-X", "utf8", "-c",
            "import sys; from pathlib import Path; sys.path.insert(0, sys.argv[1]); "
            "from skills.ai_trend_radar import catchup_worker; catchup_worker(Path(sys.argv[2]), Path(sys.argv[3]))",
            str(scripts), str(evidence), str(_local() / "catchup-radar-seen.json"),
        ], timeout=5, stdout_limit=4096, stderr_limit=4096)
        if result.returncode or result.stdout_truncated:
            return None
        return {idea["id"]: f'- “{idea["title"]}” ({idea["source"]}) | {idea["angle"]}'
                for idea in json.loads(result.stdout)}
    except (OSError, ValueError, TimeoutExpired, RuntimeError, TypeError, KeyError):
        return None


def _acknowledge_radar(run: dict, verified_text: str) -> None:
    from lib.state_writer import write_atomic

    ideas = run.get("radar") or {}
    section = "## AI Trend Radar\n" + "\n".join(ideas.values())
    if ideas and ("\n\n" + section + "\n") in verified_text:
        path = _local() / "catchup-radar-seen.json"
        previous = _radar_seen(path)
        seen = list(dict.fromkeys([*previous, *ideas]))[-256:]
        if seen != previous and not write_atomic(path, json.dumps(seen), durable=True).success:
            raise OSError("Radar history could not be saved")


def _propose(run: dict) -> None:
    import action_orchestrator
    if hasattr(action_orchestrator, "propose"):
        action_orchestrator.propose(run)


def _private_directory(path: Path) -> None:
    if sys.platform == "win32":
        from catchup_core.quarantine_fs_windows import ensure_private_directory
        ensure_private_directory(path)
    else:
        path.mkdir(parents=True, mode=0o700, exist_ok=True)
        if path.stat().st_mode & 0o777 != 0o700:
            path.chmod(0o700)


def _delete_run(run_id: str) -> None:
    if not run_id or Path(run_id).name != run_id or run_id in {".", ".."}:
        raise ValueError("invalid run ID")
    directory = _run_dir(run_id)
    if not directory.exists():
        return
    _private_directory(directory)
    if directory.is_symlink():
        raise ValueError("linked run directory")
    for child in directory.iterdir():
        if child.name.startswith((".artha-tmp-", ".artha-stage-")) and child.is_dir() and not (
            child.is_symlink() or child.resolve() != child.parent.resolve() / child.name  # a link or junction
        ):
            shutil.rmtree(child)  # left by the atomic writer when the process was killed
            continue
        if child.is_symlink() or not child.is_file():
            raise ValueError("run directory contains an unsafe member")
        child.unlink()
    directory.rmdir()


def _create_run(run_id: str) -> Path:
    directory = _run_dir(run_id)
    _private_directory(directory.parent)
    _private_directory(directory)
    (directory / "evidence.jsonl").touch(exist_ok=True)
    return directory


def _target(target: str) -> Path:
    path = Path(target)
    if (path.is_absolute() or ".." in path.parts or len(path.parts) < 2 or path.parts[0] != "state"
            or any(part.casefold() == "work" for part in path.parts[1:-1]) or path.name.startswith(".")
            or path.suffix not in {".md", ".age", ".yaml", ".yml", ".json"}):
        raise ValueError("--target must stay inside state/")
    root = _root()
    state = root / "state"
    candidate = root / path
    resolved = candidate.resolve()
    if not resolved.is_relative_to(state.resolve()):
        raise ValueError("--target must stay inside state/")
    for current in (candidate, *candidate.parents):
        if current == state:
            break
        try:
            metadata = current.lstat()
        except FileNotFoundError:
            continue
        if current.is_symlink() or getattr(metadata, "st_file_attributes", 0) & 0x400:
            raise ValueError("--target must not use a link or reparse point")
    if state.exists() and (state.is_symlink() or getattr(state.lstat(), "st_file_attributes", 0) & 0x400):
        raise ValueError("--target must not use a link or reparse point")
    if path.suffix == ".md":
        from lib.state_targets import registered_state_paths
        sibling = candidate.with_name(candidate.name + ".age")
        if sibling.exists() or (candidate.parent.is_dir() and any(
            member.name.casefold() == sibling.name.casefold() for member in candidate.parent.iterdir()
        )):
            raise ValueError("encrypted State File target requires .md.age")
        for registered in registered_state_paths(root, strict=True):
            if registered.name.casefold() == path.name.casefold() + ".age":
                if registered.parent.resolve() == candidate.parent.resolve():
                    raise ValueError("encrypted State File target requires .md.age")
    return candidate


def _misread(codepage: str) -> re.Pattern[str]:
    """UTF-8 byte sequences as they look when read with an old Windows code page.

    Two-byte leads are limited to Latin, Greek, Cyrillic, Hebrew and Arabic, so that ordinary
    text such as a German sharp s before a closing quote is not taken for damage."""
    def chars(*codes: int) -> str:
        return "[" + "".join(re.escape(bytes([c]).decode(codepage, "ignore") or chr(c)) for c in codes) + "]"
    rest = chars(*range(0x80, 0xC0))
    return re.compile(f"{chars(0xC2, 0xC3, 0xCE, 0xCF, 0xD0, 0xD1, 0xD7, 0xD8, 0xD9)}{rest}"
                      f"|{chars(*range(0xE0, 0xF0))}{rest}{{2}}|{chars(*range(0xF0, 0xF5))}{rest}{{3}}")


_MISREAD = (_misread("cp1252"), _misread("cp437"))
_BOX_DRAWING = re.compile("[\u2500-\u257f]+")


_FIND_BLOCK = re.compile(r"^<{7} FIND\r?\n.*?^={7}\r?$", re.MULTILINE | re.DOTALL)


def _undamaged(data: bytes, *, edit: bool = False) -> str:
    """Text from a chat, refused when the way here changed its characters."""
    text = data.decode("utf-8-sig")  # PowerShell 5.1 may add a BOM
    # A FIND block must equal the file, so it may quote, and thereby repair, an old damaged line.
    new = _FIND_BLOCK.sub("", text) if edit else text
    if "\ufffd" in new or "????" in new or any(
        not _BOX_DRAWING.fullmatch(found[0]) for pattern in _MISREAD for found in pattern.finditer(new)
    ):
        raise ValueError("characters were damaged on the way here; nothing was saved. Send the text again as UTF-8, "
                         "or with your own file tool and --input for a non-encrypted file")
    return text


def _input(run_id: str, input_path: str | None, *, edit: bool = False) -> str:
    if input_path is None:
        return _undamaged(sys.stdin.buffer.read(), edit=edit)
    path = Path(input_path).expanduser()
    if path.parent != _run_dir(run_id).absolute() or not path.is_absolute() or path.is_symlink():
        raise ValueError("--input must stay in the run folder")
    return _undamaged(path.read_bytes(), edit=edit)


def _snapshot(root: Path) -> tuple[int, str]:
    from state_guard import snapshot
    return snapshot(root / "state", include_work=False)


def _backup_changed(root: Path) -> bool:
    from state_guard import _manifest, backup_root, list_snapshots
    live = _digests(root)
    if not live:
        return False
    snapshots = list_snapshots(backup_root())
    if not snapshots:
        return True
    manifest = _manifest(snapshots[-1])
    members = manifest.get("files", manifest.get("members", {}))
    if not isinstance(members, dict):
        return True
    if set(name for name in members if name.startswith("state/")) != set(live):
        return True
    for name, digest in live.items():
        member = members.get(name, members.get(name.removeprefix("state/")))
        if not isinstance(member, dict) or member.get("sha256") != digest:
            return True
    return False


def _last(root: Path) -> str | None:
    rows = _history(root)
    for row in reversed(rows):
        if row.get("status") in {"completed", "complete"}:
            archive = row.get("archive") or row.get("briefing") or row.get("archive_path")
            if isinstance(archive, dict):
                archive = archive.get("path")
            if archive:
                return f"{row.get('timestamp') or row.get('date') or row.get('started_utc') or ''}, {archive}".lstrip(", ")
    return None


_SHORT = 12  # a chat copies this by hand; 64 characters were miscopied
STOPPED_EARLY = "The last Catch-up stopped early."


def _same_revision(revision: str, expected: str) -> bool:
    return revision == expected or (len(expected) == _SHORT and revision.startswith(expected))


def _stale(revision: str | None) -> dict[str, Any]:
    """A refusal that says how to go on. The caller must read the file again; nothing is accepted for it."""
    retry = (f"then retry with --expected-revision {revision[:_SHORT]}" if revision
             else "it no longer exists, so retry without --expected-revision")
    return {"outcome": "refused",
            "reason": f"State File changed after its original read. Read the file again, {retry}"}


def _observe(root: Path) -> tuple[dict[str, str], dict[str, str]]:
    """Digest and model revision of every State File, both taken from the same read."""
    from lib.state_writer import _token_for_bytes
    from state_guard import _state_files
    digests, revisions = {}, {}
    for path in _state_files(root / "state", include_work=False):
        if path.is_file():
            data = path.read_bytes()
            name = path.relative_to(root).as_posix()
            digests[name] = _sha(data)
            revisions[name] = _token_for_bytes(path, data).revision[:_SHORT]
    return digests, revisions


def _new_record() -> dict[str, Any]:
    from lib.light_mode import host_id
    from profile_loader import get
    now = datetime.now(timezone.utc)
    zone = get("location.timezone") or "UTC"
    try:
        local = now.astimezone(ZoneInfo(zone))
    except (KeyError, ValueError):
        zone, local = "UTC", now
    return {
        "schema": 2, "run_id": f"{local:%Y%m%d-%H%M}-{secrets.token_hex(2)}",
        "host": host_id(), "started_utc": now.isoformat(), "local_date": local.date().isoformat(),
        "timezone": zone, "fetch_end_utc": now.isoformat(), "start_digests": {}, "start_refs": {},
        "writes": {}, "connectors": {}, "archive": None, "history_done": False,
        "health_done": False, "protected": False, "warnings": [],
    }


def _write_digest(directory: Path, evidence: Path, root: Path, local_date: str | None = None,
                  coverage=None) -> str | None:
    from lib import catchup_digest
    from lib.state_writer import write_atomic
    if not evidence.is_file():
        return None
    try:
        path = directory / "digest.md"
        text = catchup_digest.build(evidence, root, local_date=local_date, coverage=coverage)
        if not write_atomic(path, text).success:
            raise OSError("digest could not be written")
    except (OSError, ValueError, KeyError, TypeError, AttributeError) as exc:
        return f"unavailable ({type(exc).__name__}); read the evidence instead"
    return str(path)


def _save_answer(directory: Path, answer: dict[str, Any]) -> bool:
    """start.json lets a chat whose memory was shortened continue this run instead of starting another."""
    from lib.state_writer import write_atomic
    # A convenience copy: the caller has the answer itself, so a failure is not an error.
    return write_atomic(directory / "start.json", json.dumps(answer, ensure_ascii=False, indent=1)).success


def _note_revision(run_id: str, target: str, result: dict[str, Any]) -> dict[str, Any]:
    if result.get("outcome") in {"saved", "unchanged"}:
        directory = _run_dir(run_id)
        try:
            answer = json.loads((directory / "start.json").read_text(encoding="utf-8"))
            answer["revisions"][target] = result["revision"]
            if _save_answer(directory, answer) is False:
                _write_note(result, f"after {result['outcome']}: could not write start.json revision")
        except (OSError, ValueError, KeyError, TypeError) as exc:
            _write_note(result, f"after {result['outcome']}: revision note failed: {exc}")
    return result


def _write_note(result: dict[str, Any], message: str) -> dict[str, Any]:
    result["notes"] = [*result.get("notes", []), message]
    return result


def _handoff_reason(reason: str) -> str:
    if "handoff" not in reason.casefold():
        return reason
    import handoff
    try:
        return handoff.open_run_message() or f"{reason}; nothing was written"
    except (OSError, ValueError):
        return f"{reason}; nothing was written"


def _optional_text(path: Path) -> str | None:
    try:
        return path.read_text(encoding="utf-8") if path.is_file() else None
    except (OSError, UnicodeError):
        return None


def _learning_inputs(root: Path) -> tuple[str | None, str | None]:
    from lib.learning_records import read_goals
    goals = _optional_text(root / "state" / "goals.md")
    if goals is not None and read_goals(goals) is None:
        goals = None
    library = _optional_text(root / "state" / "learning_library.md")
    if library is not None:
        from lib.learning_library import parse_library
        if parse_library(library).errors:
            library = None
    return goals, library


def _library_creation(text: str) -> str | None:
    from lib.learning_library import _template, check_library_change, parse_library
    template = _template()
    parsed = parse_library(text)
    rows = {row.line for group in (parsed.items, parsed.copies, parsed.modules) for row in group}
    kept = [line for number, line in enumerate(text.splitlines(), 1) if number not in rows and line.strip()]
    expected = [line for line in template.splitlines() if line.strip()]
    errors = [error for error in check_library_change(template, text) if error != "library passes 2 MiB"]
    if kept != expected or parsed.errors or errors:
        return "a first library save accepts only templates/state/learning_library.md, unchanged or with valid rows"
    return None


def _prior_refusal(path: Path) -> dict[str, str] | None:
    from lib.light_mode import host_id
    from lib.write_refusals import HOLD_REASON, list_refusals

    row = list_refusals().get(path.absolute().as_posix())
    if row and row.get("host") == host_id() and not row.get("reason", "").startswith(HOLD_REASON):
        return row
    return None


def _clear_saved_refusals(run: dict) -> None:
    from lib.state_writer import read_versioned
    from lib.write_refusals import clear_refusal

    for target, entry in run["writes"].items():
        prior = entry.get("prior_refusal")
        if entry.get("result") != "saved" or not prior or not entry.get("revision"):
            continue
        path = _target(target)
        if path.suffix == ".age":
            from foundation import get_age_vault
            exists, revision = get_age_vault(state_dir=path.parent).revision_for(path.name.removesuffix(".md.age"))
            if not exists:
                continue
        elif path.is_file():
            revision = read_versioned(path)[1].revision
        else:
            continue
        if revision == entry["revision"]:
            clear_refusal(path, expected=prior)


def start(*, take_over: bool = False) -> dict[str, Any]:
    import checkpoint
    import handoff
    import preflight
    from catchup_core.session_lock import publication_fence
    from lib.private_overrides import DevicePolicyError, read_device_policy

    root = _root()
    try:
        read_device_policy(str(root / "config"))
    except DevicePolicyError as exc:
        return {"outcome": "refused", "reason": str(exc)}
    reason = _eligibility()
    if reason:
        return {"outcome": "read_only", "reason": reason}
    owner = handoff.active_pending()
    from lib.light_mode import host_id
    if owner and owner.get("host") != host_id() and not take_over:
        return {"outcome": "other_machine", "owner": owner}
    for guard in (preflight.check_guardrails_yaml, preflight.check_pii_guard,
                  preflight.check_vault_policy_enforcement, preflight.check_eval_alerts):
        result = guard()
        if result.severity == "P0" and not result.passed:
            return {"outcome": "refused", "reason": result.message}
    warnings = _backup_warnings()
    holds = _reconcile_holds()
    if holds:
        warnings.extend(f"Catch-up hold: {name}; owner: python scripts/write_refusals.py clear" for name in holds)
    if owner and owner.get("host") != host_id():
        code, message = _snapshot(root)
        if code:
            return {"outcome": "read_only", "reason": message}
        from state_guard import drill
        code, message = drill(include_work=False)
        if code:
            return {"outcome": "read_only", "reason": message}
    cp = checkpoint._pipeline_path(None)
    manifest = root / "state" / ".handoff.json"
    with checkpoint._checkpoint_fence(cp), publication_fence(manifest):
        prior = None
        warning = None
        try:
            prior = checkpoint.current_run()
        except checkpoint.PipelineCheckpointUnavailable:
            checkpoint.set_aside()
            warning = "The previous checkpoint was set aside; the count may be one low."
        previous = None
        if prior:
            completed = handoff.completed_owner()
            superseded = (owner and owner.get("run_id") != prior["run_id"]
                          and owner.get("host") != prior.get("host"))
            empty = (not prior.get("writes") and not prior.get("archive") and not prior.get("connectors")
                     and not prior.get("history_done") and not prior.get("health_done")
                     and not prior.get("protected"))
            if not owner and empty:
                _delete_run(prior["run_id"])
                checkpoint.close_run(prior["run_id"])
                previous = {"outcome": "settled", "message": "The previous empty Catch-up had no pending marker and was dropped."}
            elif (not owner and completed and completed.get("run_id") != prior["run_id"]
                    and completed.get("host") != prior.get("host")) or superseded:
                _delete_run(prior["run_id"])
                checkpoint.close_run(prior["run_id"])
                previous = {"outcome": "settled", "message": "A newer Catch-up replaced this one; the old local run was dropped."}
            else:
                previous = settle(run_id=prior["run_id"])
            if previous.get("handoff_warning"):
                warnings.append(previous["handoff_warning"])
            if previous.get("outcome") in {"read_only", "unprotected", "refused", "error"}:
                if previous.get("outcome") != "read_only":
                    previous = {"outcome": "read_only", "reason": previous.get("reason") or "previous Catch-up could not settle"}
                return previous
        if _backup_changed(root):
            code, message = _snapshot(root)
            if code:
                return {"outcome": "read_only", "reason": message}
        run = _new_record()
        checkpoint.open_run(run)
        handoff.mark_pending(run["run_id"], run["host"])
        stopped = (previous or {}).get("message", "")
        checkpoint.update_run(run["run_id"], lambda current: current.update(
            start_refs=_refs(root),
            warnings=[*warnings, *([warning] if warning else [])],
            stopped_early=stopped if stopped.startswith(STOPPED_EARLY) else "",
        ))
        directory = _create_run(run["run_id"])
        before = _digests(root)
        reason, gmail_store_full = _preflight_writes()
        if reason:
            _delete_run(run["run_id"])
            checkpoint.close_run(run["run_id"])
            return {"outcome": "refused", "reason": reason}
        preflighted = _digests(root)
        skill_warning = _skills()
        expected = {**before, **_written(before, preflighted, frozenset({"state/health-check.md"})),
                    **_written(preflighted, _digests(root), _SKILL_WRITES)}
        if skill_warning:
            checkpoint.update_run(run["run_id"], lambda current: current["warnings"].append(skill_warning))
        collected = _collect({**run, "gmail_store_full": True} if gmail_store_full else run)
        evidence = directory / "evidence.jsonl"
        radar = _radar(evidence)
        checkpoint.update_run(run["run_id"], lambda current: current.update(
            connectors=collected.get("results", {}), radar=radar,
        ))
        _propose(run)
        evidence = Path(collected.get("evidence_path") or directory / "evidence.jsonl")
        digest = _write_digest(directory, evidence, root, run["local_date"], coverage=collected.get("results", {}))
        # One read gives both what ``finish`` compares with and the revisions the model may replace.
        observed, revisions = _observe(root)
        changed = {name for name in expected.keys() | observed.keys() if expected.get(name) != observed.get(name)}
        # What the model may replace, apart from what start's own steps wrote, must be in the newest snapshot.
        needed = {name: value for name, value in observed.items() if name in changed or value == before.get(name)}
        if _without_backup(needed):
            code, message = _snapshot(root)
            if code or (missing := _without_backup(needed)):
                # The pending marker stays, so the other laptop waits until a Catch-up here seals.
                _delete_run(run["run_id"])
                checkpoint.close_run(run["run_id"])
                return {"outcome": "read_only", "reason": message if code else
                        f"the State File backup does not hold the current {', '.join(sorted(missing))}"}
        checkpoint.update_run(run["run_id"], lambda current: current.update(
            start_digests={**{name: before[name] for name in changed - observed.keys() if name in before},
                           **observed},
            changed_during_start=sorted(changed),
            # Credited to a step of start; a user edit made during it looks the same.
            own_writes=sorted(name for name, value in expected.items() if value != before.get(name)),
        ))
        answer = {
            "run_id": run["run_id"], "outcome": "ready", "run_dir": str(directory),
            "digest": digest, "evidence": str(evidence),
            "revisions": revisions,
            "must_surface": collected.get("must_surface", []), "blind": collected.get("blind", []),
            "previous": previous.get("message") if previous else warning,
            "last_briefing": _last(root),
            "warnings": [*warnings, *([skill_warning] if skill_warning else [])],
        }
        _save_answer(directory, answer)
        return answer


_EDIT = re.compile(r"<<<<<<< FIND\n(.*?\n)=======\n(.*?)>>>>>>> END[ \t]*(?:\n|\Z)", re.DOTALL)


def apply_edits(current: str, edits: str) -> str:
    """Replace exact passages; each must occur once, so an edit can never land in the wrong place."""
    edits = edits.replace("\r\n", "\n")
    blocks = _EDIT.findall(edits)
    if not blocks or _EDIT.sub("", edits).strip():
        raise ValueError("--edit needs only FIND blocks: <<<<<<< FIND, old lines, =======, new lines, >>>>>>> END")
    newline = "\r\n" if current.count("\r\n") == current.count("\n") > 0 else "\n"
    unended = bool(current) and not current.endswith("\n")
    text = current + newline if unended else current
    for number, (old, new) in enumerate(blocks, 1):
        old, new = old.replace("\n", newline), new.replace("\n", newline)
        if not old.strip():
            raise ValueError(f"edit {number}: FIND is empty; name an existing line and repeat it in the new lines")
        starts = [at for at in range(len(text)) if text.startswith(old, at) and (at == 0 or text[at - 1] == "\n")] \
            if old in text else []
        if len(starts) != 1:
            hint = "add a neighbouring line, so that it occurs once"
            if not starts:
                have = text.splitlines()
                wrong = next((line for line in old.splitlines() if line not in have), None)
                near = difflib.get_close_matches(wrong, have, 1, 0.5) if wrong else []
                hint = ("its lines exist, but not together in this order" if wrong is None else
                        f"this line is not in the file: {wrong!r}" + (f"; the file has: {near[0]!r}" if near else ""))
            raise ValueError(f"edit {number}: FIND occurs {len(starts)} times; {hint}. "
                             "Nothing was saved; correct this edit and send all edits again")
        if not new and starts[0] + len(old) == len(text):
            unended = False
        text = text[:starts[0]] + new + text[starts[0] + len(old):]
    return text.removesuffix(newline) if unended else text


def write(*, run_id: str, target: str, expected_revision: str | None = None,
          input_path: str | None = None, edit: bool = False) -> dict[str, Any]:
    result = _write(run_id=run_id, target=target, expected_revision=expected_revision, input_path=input_path, edit=edit)
    try:
        return _note_revision(run_id, target, result)
    except (OSError, ValueError, RuntimeError) as exc:
        if result.get("outcome") in {"saved", "unchanged"}:
            return _write_note(result, f"after {result['outcome']}: {exc}")
        raise


def _write(*, run_id: str, target: str, expected_revision: str | None = None,
          input_path: str | None = None, edit: bool = False) -> dict[str, Any]:
    import checkpoint
    from catchup_core.session_lock import SessionBusy, publication_fences
    from lib import state_writer
    notes = []
    confirmed = False
    revision = None
    writing = False
    def saved() -> dict[str, Any]:
        result = {"outcome": "saved", "revision": revision[:_SHORT]}
        return {**result, "notes": notes} if notes else result
    try:
        checkpoint.require_current(run_id)
        path = _target(target)
        _verify_hold(path)
        if _held_target(path):
            raise ValueError("Catch-up hold remains; owner: python scripts/write_refusals.py clear")
        if target.endswith(".age") and input_path is not None:
            raise ValueError("encrypted targets require stdin")
        text = _input(run_id, input_path, edit=edit)
    except (checkpoint.PipelineCheckpointConflict, checkpoint.PipelineCheckpointUnavailable) as exc:
        return {"outcome": "refused", "reason": str(exc)}
    except (ValueError, UnicodeError) as exc:
        return {"outcome": "refused", "reason": _handoff_reason(str(exc))}
    cp = checkpoint._pipeline_path(None)
    manifest = _root() / "state" / ".handoff.json"
    try:
        with checkpoint._checkpoint_fence(cp), publication_fences(manifest, path):
            checkpoint.require_current(run_id)
            path = _target(target)
            _verify_hold(path)
            if _held_target(path):
                raise ValueError("Catch-up hold remains; owner: python scripts/write_refusals.py clear")
            _keep_before_replacing(run_id, path)
            if edit:
                if not path.is_file() or expected_revision is None:
                    raise ValueError("--edit needs an existing State File and --expected-revision")
                # A changed file is reported as such, not as FIND lines that no longer match.
                if path.suffix == ".age":
                    from foundation import get_age_vault
                    vault = get_age_vault(state_dir=path.parent)
                    name = path.name.removesuffix(".md.age")
                    current_revision = vault.revision_for(name)[1]
                else:
                    current_revision = state_writer.read_versioned(path)[1].revision
                if not _same_revision(current_revision, expected_revision):
                    return _stale(current_revision)
                if path.suffix == ".age":
                    text = apply_edits(vault.read(name), text)
                else:
                    current = path.read_bytes().decode("utf-8")
                    try:
                        text = apply_edits(current, text)
                    except ValueError:
                        if path.parent != _root() / "state" or path.name.casefold() != "learning.md":
                            raise
                        from lib.learning_records import retry_heading_edits
                        retried = retry_heading_edits(current, text)
                        if retried is None:
                            raise
                        text = retried
            if path.parent == _root() / "state" and path.name.casefold() == "open_items.md":
                target = "state/open_items.md"
                record = checkpoint.require_current(run_id)
                current = path.read_text(encoding="utf-8") if path.is_file() else ""
                state_writer.check_open_item_changes(path, current, text, record["start_refs"])
            if path.parent == _root() / "state" and path.name.casefold() == "goals.md":
                from goals_writer import check_goals_change
                current = path.read_bytes().decode("utf-8") if path.is_file() else ""
                errors = check_goals_change(current, text, catchup=True)
                if errors:
                    raise ValueError("; ".join(errors))
            if path.parent == _root() / "state" and path.name.casefold() == "learning.md":
                from datetime import date
                from lib.learning_records import drop_repeated_results, review_learning_change, with_updated_date
                current = path.read_bytes().decode("utf-8") if path.is_file() else ""
                if text != current:
                    text = drop_repeated_results(current, text)
                    goals, library = _learning_inputs(_root())
                    errors, notes = review_learning_change(current, text, goals_text=goals, library_text=library)
                    if errors:
                        return {"outcome": "refused", "reason": "; ".join(errors)}
                    if text != current:
                        text = with_updated_date(text, date.today())
            if path.parent == _root() / "state" and path.name.casefold() == "learning_library.md":
                from datetime import date
                from lib.learning_library import WARN_BYTES, check_library_change, check_library_creation
                from lib.learning_records import with_updated_date
                current = path.read_bytes().decode("utf-8") if path.is_file() else ""
                if not path.is_file():
                    if reason := check_library_creation(_root(), in_run=True):
                        raise ValueError(reason)
                    if reason := _library_creation(text):
                        raise ValueError(reason)
                errors = check_library_change(current, text)
                if errors:
                    raise ValueError("; ".join(errors))
                if text != current:
                    if len(text.encode("utf-8")) > WARN_BYTES:
                        notes.append("library passes 2 MiB")
                    text = with_updated_date(text, date.today())
            if path.suffix == ".age":
                from catchup_core.vault import VaultConflict, VaultError, VaultUncertain
                from foundation import get_age_vault
                vault = get_age_vault(state_dir=path.parent)
                name = path.name.removesuffix(".md.age")
                exists, revision = vault.revision_for(name)
                if expected_revision is not None and not _same_revision(revision, expected_revision):
                    return _stale(revision if exists else None)
                if not exists and expected_revision is None:
                    revision = ""
                if exists and expected_revision is None:
                    return {"outcome": "refused", "reason": "expected revision is required"}
                before = _sha(vault.read(name).encode("utf-8")) if exists else ""
                if exists and vault.read(name) == text:
                    checkpoint.record_write(run_id, target, intent_sha=_sha(text.encode()), before_sha=before,
                                            result="unchanged", revision=revision)
                    return {"outcome": "unchanged", "revision": revision[:_SHORT]}
                checkpoint.record_write(run_id, target, intent_sha=_sha(text.encode()), before_sha=before,
                                        result="intent", prior_refusal=_prior_refusal(path))
                vault.write(name, text, expected_revision=revision, run_id=run_id, fences_held=True)
                after = vault.revision_for(name)[1]
                checkpoint.record_write(run_id, target, result="saved", revision=after)
                return {"outcome": "saved", "revision": after[:_SHORT]}
            original = path.read_bytes() if path.is_file() else None
            token = state_writer.read_versioned(path)[1] if original is not None else state_writer.create_if_absent_token(path)
            if expected_revision is not None and not _same_revision(token.revision, expected_revision):
                return _stale(None if original is None else token.revision)
            if original is not None and expected_revision is None:
                return {"outcome": "refused", "reason": "expected revision is required"}
            if original is not None and original == text.encode("utf-8"):
                checkpoint.record_write(run_id, target, intent_sha=_sha(text.encode()), before_sha=_sha(original),
                                        result="unchanged", revision=token.revision)
                return {"outcome": "unchanged", "revision": token.revision[:_SHORT],
                        **({"notes": notes} if notes else {})}
            written = checkpoint.record_write(
                run_id, target, intent_sha=_sha(text.encode()),
                before_sha="" if original is None else _sha(original), result="intent",
                prior_refusal=_prior_refusal(path),
            )
            if not isinstance(written, dict) or written.get("writes", {}).get(target, {}).get("result") != "intent":
                raise RuntimeError("Catch-up write intent was not recorded")
            writing = True
            result = state_writer.write(path, text, expected_token=token, domain=path.stem, source="catchup",
                                        snapshot=False, pii_check=False, run_id=run_id,
                                        _already_fenced=state_writer._PRELOCKED_STATE_WRITE)
            if result.uncertain:
                checkpoint.record_write(run_id, target, result="uncertain")
                return {"outcome": "uncertain", "reason": "; ".join(result.middleware_log[-2:])}
            if not result.success:
                checkpoint.record_write(run_id, target, result="refused")
                return {"outcome": "refused", "reason": _handoff_reason("; ".join(result.middleware_log[-2:]))}
            confirmed = True
            revision = state_writer._token_for_bytes(path, text.encode("utf-8")).revision
            revision = state_writer.read_versioned(path)[1].revision
            checkpoint.record_write(run_id, target, result="saved", revision=revision)
            return saved()
    except checkpoint.PipelineCheckpointConflict as exc:
        if confirmed:
            notes.append(f"after saved: {exc}")
            return saved()
        return {"outcome": "refused", "reason": str(exc)}
    except SessionBusy as exc:
        if confirmed:
            notes.append(f"after saved: {exc}")
            return saved()
        return {"outcome": "refused", "reason": f"{exc}; nothing was written"}
    except state_writer.StateWriteConflict as exc:
        if confirmed:
            notes.append(f"after saved: {exc}")
            return saved()
        reason = _handoff_reason(str(exc))
        if (target == "state/goals.md" and "handoff" not in reason.casefold() and "Catch-up" not in reason
                and any(word in reason.casefold() for word in ("changed", "conflict", "generation"))):
            reason = f"Goal file changed: {reason}"
        return {"outcome": "refused", "reason": reason}
    except ValueError as exc:
        if confirmed:
            notes.append(f"after saved: {exc}")
            return saved()
        reason = _handoff_reason(str(exc))
        if any(word in reason.casefold() for word in ("backup", "backed up")) and "nothing was written" not in reason:
            reason += "; nothing was written"
        return {"outcome": "refused", "reason": reason}
    except Exception as exc:
        from catchup_core.vault import VaultConflict, VaultUncertain
        if confirmed:
            notes.append(f"after saved: {exc}")
            return saved()
        if writing and isinstance(exc, OSError):
            return {"outcome": "uncertain", "reason": str(exc)}
        if isinstance(exc, OSError):
            return {"outcome": "refused", "reason": f"{exc}; nothing was written"}
        if isinstance(exc, VaultConflict):
            return {"outcome": "refused", "reason": str(exc)}
        if isinstance(exc, VaultUncertain):
            checkpoint.record_write(run_id, target, result="uncertain")
            return {"outcome": "uncertain", "reason": str(exc)}
        return {"outcome": "error", "reason": str(exc)}


def finish(*, run_id: str, briefing: str) -> dict[str, Any]:
    from lib.private_overrides import DevicePolicyError, read_device_policy

    try:
        read_device_policy(str(_root() / "config"))
    except DevicePolicyError as exc:
        return {"outcome": "refused", "reason": str(exc)}

    import checkpoint
    from lib import briefing_archive
    import planning_signals
    from catchup_core.session_lock import publication_fence
    import handoff
    import state_guard
    import health_check_writer
    try:
        try:
            run = checkpoint.require_current(run_id)
        except checkpoint.PipelineCheckpointConflict:
            if checkpoint.current_run() is not None:
                raise
            rows = _history(_root())
            for row in rows:
                if (row.get("run_id") or row.get("id")) == run_id and row.get("status") in {"completed", "complete"}:
                    archive = row.get("archive") or row.get("archive_path") or row.get("briefing")
                    if isinstance(archive, dict):
                        archive = archive.get("path")
                    text = briefing_archive.entry_text(
                        _root() / archive, run_id, row.get("archive_sha256")
                    ) if isinstance(archive, str) else None
                    if text is not None:
                        return {"outcome": "completed", "text": text,
                                "warnings": _safe_warnings(row.get("backup_warnings"))}
                    return {"outcome": "refused", "reason": "Catch-up archive proof is unavailable"}
            raise
        path = Path(briefing).expanduser()
        if path.parent != _run_dir(run_id).absolute() or not path.is_absolute() or path.is_symlink():
            raise ValueError("--briefing must stay in the run folder")
        if path.is_file():
            draft = _undamaged(path.read_bytes())
        elif run.get("archive"):
            draft = (_root() / run["archive"]["path"]).read_bytes().decode("utf-8")
        else:
            raise ValueError("Briefing draft is missing")
        with checkpoint._checkpoint_fence(checkpoint._pipeline_path(None)), publication_fence(
            _root() / "state" / ".handoff.json"
        ):
            from lib.connector_coverage import CoverageStore

            run = checkpoint.require_current(run_id)
            draft = re.sub(r"(?im)^[ \t]*(?:[🔒🛡️ ]+)?(?:\*\*)?"
                           r"(?:PII(?: Guard)?|Privacy footer)(?:\*\*)?[ \t]*:[^\n]*(?:\n|$)", "", draft)
            text = planning_signals.finish_text(run, draft, _root())
            archive = run.get("archive")
            if archive:
                archived = _root() / archive["path"]
                if not briefing_archive.matches(archived, run_id, archive.get("sha")):
                    archive = None
            if not archive:
                if "rss_loss_shown" not in run:
                    notices = CoverageStore().rss_loss_notices()
                    run = checkpoint.update_run(run_id, lambda current: current.update(rss_loss_shown=notices))
                if "personal_archive_line" not in run:
                    from lib.connector_coverage import check_personal_archive
                    archive_line = check_personal_archive(_root(), _local())
                    run = checkpoint.update_run(
                        run_id, lambda current: current.update(personal_archive_line=archive_line),
                    )
                archive_line = run["personal_archive_line"]
                footer = "\n\nPII: Final Briefing passed the document scan.\n"
                base = text.rstrip("\n")
                for key, notice in run["rss_loss_shown"].items():
                    before, marker, last_line = base.rpartition("\nCoverage: ")
                    if not marker:
                        break
                    last_line = last_line.replace(
                        "all required sources checked", "source checks completed with RSS gaps", 1,
                    )
                    candidate = before + marker + last_line.rstrip(".") + "; " + notice + "."
                    try:
                        planning_signals.check_final_text(candidate + footer)
                    except ValueError:
                        # A generic note does not acknowledge the withheld feed detail.
                        neutral = "; RSS loss details withheld."
                        candidate = before + marker + last_line.rstrip(".") + neutral
                        if not base.endswith(neutral):
                            try:
                                planning_signals.check_final_text(candidate + footer)
                            except ValueError:
                                pass
                            else:
                                base = candidate
                    else:
                        base = candidate
                if archive_line:
                    candidate = base + f"\n\nPersonal archive: {archive_line}"
                    try:
                        planning_signals.check_final_text(candidate + footer)
                    except ValueError:
                        candidate = base + "\n\nPersonal archive: archive check details withheld."
                        try:
                            planning_signals.check_final_text(candidate + footer)
                        except ValueError:
                            candidate = base
                    base = candidate
                ideas = run.get("radar", {})
                if ideas or ideas is None:
                    section = ("## AI Trend Radar\n" + "\n".join(ideas.values())) if ideas else _RADAR_FAILURE
                    for addition in dict.fromkeys((section, _RADAR_FAILURE)):
                        candidate = base + "\n\n" + addition
                        try:
                            planning_signals.check_final_text(candidate + footer)
                        except ValueError:
                            continue
                        base = candidate
                        break
                text = base + footer
                planning_signals.check_final_text(text)
                archive = briefing_archive.archive(run, text)
                checkpoint.update_run(run_id, lambda current: current.update(archive=archive))
                run["archive"] = archive
            if not run.get("history_done"):
                from lib.connector_coverage import SKIPPED_STATUSES, positions_after
                history = _history(_root())
                fetched = positions_after(history, run["connectors"], run["fetch_end_utc"])
                health_check_writer.record_completed(run, fetched, all(
                    value.get("status") == "complete" for value in run["connectors"].values()
                    if value.get("status") not in SKIPPED_STATUSES
                ))
                if not any((row.get("run_id") or row.get("id")) == run_id
                           for row in _history(_root())):
                    raise RuntimeError("Catch-up history was not recorded")
                checkpoint.update_run(run_id, lambda current: current.update(history_done=True))
            if not run.get("health_done"):
                checkpoint.update_run(run_id, lambda current: current.update(health_done=True))
            checkpoint.require_current(run_id)
            try:
                protection = state_guard.protect(run)
            except (OSError, RuntimeError) as exc:
                return {"outcome": "unprotected", "reason": _reason(str(exc)),
                        "warnings": _safe_warnings(run.get("warnings", []))}
            warnings = _safe_warnings(protection.get("warnings", []))
            checkpoint.update_run(run_id, lambda current: current.update(protected=protection["protected"],
                                                                         warnings=warnings))
            if not protection["protected"]:
                return {"outcome": "unprotected",
                        "reason": _reason(protection.get("reason") or (
                            state_guard.warning_message(warnings[-1]) if warnings else "")),
                        "warnings": warnings}
            saved = _save_backup_warnings(run_id, warnings)
            if _record_run_warnings(run_id, warnings) or saved:
                code, message = state_guard.snapshot(_root() / "state", include_work=False)
                if code:
                    return {"outcome": "unprotected", "reason": _reason(message), "warnings": warnings}
                code, message = state_guard.drill(_root() / "state", include_work=False)
                if code:
                    return {"outcome": "unprotected", "reason": _reason(message), "warnings": warnings}
            checkpoint.require_current(run_id)
            # The answer is the verified archive body, so a repeated finish returns the same text.
            text = briefing_archive.entry_text(_root() / archive["path"], run_id, archive.get("sha"))
            if text is None:
                return {"outcome": "refused", "reason": "Catch-up archive proof is unavailable"}
            CoverageStore().acknowledge_rss_loss({
                key: notice for key, notice in run.get("rss_loss_shown", {}).items()
                if any(line.startswith("Coverage: ") and f"; {notice}" in line for line in text.splitlines())
            })
            try:
                _acknowledge_radar(run, text)
            except (OSError, ValueError):
                warnings.append("AI Trend Radar could not remember which ideas were shown.")
            acceptance_warning = handoff.seal_final(run)
            if handoff.pending_owner() is not None:
                raise RuntimeError("Catch-up handoff was not sealed")
            response = {"outcome": "completed", "text": text, "warnings": warnings}
            if acceptance_warning:
                warning = f"Briefing saved, but handoff acceptance is unverified. {acceptance_warning}"
                warnings.append(warning)
                response["handoff_warning"] = warning
            else:
                try:
                    _clear_saved_refusals(checkpoint.require_current(run_id))
                except (OSError, RuntimeError, ValueError):
                    warnings.append("Briefing saved, but prior State File write refusals could not be cleared.")
            checkpoint.close_run(run_id)
            _delete_run(run_id)
            return response
    except checkpoint.PipelineCheckpointConflict as exc:
        return {"outcome": "refused", "reason": str(exc)}
    except (ValueError, UnicodeError) as exc:
        return {"outcome": "refused", "reason": str(exc)}
    except Exception as exc:
        return {"outcome": "error", "reason": str(exc)}


def settle(*, run_id: str | None = None) -> dict[str, Any]:
    import checkpoint
    record = checkpoint.current_run() if run_id is None else checkpoint.require_current(run_id)
    if not record:
        return {"outcome": "settled"}
    if not record.get("archive"):
        from lib.briefing_archive import _archive_entries
        target = _root() / "briefings" / f"{record['local_date']}.md"
        if target.is_file():
            digest = _archive_entries(target.read_text(encoding="utf-8")).get(record["run_id"])
            if digest:
                checkpoint.update_run(record["run_id"], lambda current: current.update(
                    archive={"path": str(target), "sha": digest}
                ))
                record["archive"] = {"path": str(target), "sha": digest}
    if record.get("archive"):
        result = finish(run_id=record["run_id"], briefing=str(_run_dir(record["run_id"]) / "draft.md"))
        if result.get("outcome") not in {"completed", "read_only"}:
            return {"outcome": "read_only", "reason": result.get("reason") or
                    "; ".join(result.get("warnings", [])) or "previous Catch-up could not settle"}
        return result
    from catchup_core.vault import VaultError
    from lib.sync_conflicts import ConflictScanUnknown, find_conflicts
    messages = []
    for target, entry in record["writes"].items():
        if entry.get("result") == "intent":
            path = None
            try:
                path = _target(target)
                if find_conflicts(path):
                    raise ValueError("State File conflict copy present")
                if target.endswith(".age") and path.is_file():
                    from foundation import get_age_vault
                    vault = get_age_vault(state_dir=path.parent)
                    actual = _sha(vault.read(path.name.removesuffix(".md.age")).encode("utf-8"))
                else:
                    actual = _sha(path.read_bytes()) if path.is_file() else ""
                if actual == entry.get("intent_sha"):
                    entry["result"] = "saved"
                elif actual == entry.get("before_sha"):
                    entry["result"] = "not saved"
                elif path.is_file():
                    if target.endswith(".age"):
                        from catchup_core.vault import validate_structure
                        from foundation import get_age_vault
                        plaintext = get_age_vault(state_dir=path.parent).read(path.name.removesuffix(".md.age"))
                        if not validate_structure(plaintext, path.name.removesuffix(".md.age")).ok:
                            raise ValueError("invalid encrypted State File")
                    else:
                        plaintext = path.read_text(encoding="utf-8")
                        if path.suffix == ".md":
                            from catchup_core.vault import validate_structure
                            if not validate_structure(plaintext, path.stem).ok:
                                raise ValueError("invalid State File")
                    entry["result"] = "outside change kept"
                else:
                    entry["result"] = "not saved"
            except (ConflictScanUnknown, VaultError, OSError, UnicodeError, ValueError):
                entry["result"] = "hold; restore this file"
                from lib.write_refusals import HOLD_REASON, record_refusal
                if path is not None:
                    record_refusal(path, f"{HOLD_REASON} restore or verify {target}")
            checkpoint.record_write(record["run_id"], target, result=entry["result"])
            messages.append(f"{target}: {entry['result']}")
        elif entry.get("result") == "saved":
            messages.append(f"{target}: saved")
        elif entry.get("result") == "uncertain":
            messages.append(f"{target}: uncertain; restore this file")
    _delete_run(record["run_id"])
    checkpoint.close_run(record["run_id"])
    return {"outcome": "settled", "message": " ".join([STOPPED_EARLY, *(["; ".join(messages)] if messages else [])])}
