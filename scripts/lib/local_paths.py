"""
scripts/lib/local_paths.py — machine-local locations that must never sync (WP-03)
================================================================================
Plaintext working data (fetched email bodies, derived JSONL) belongs outside the
cloud-synced workspace: ``~/.artha-local`` (or ``$ARTHA_LOCAL_DIR``).  This module
is the one place that decides where, so the pipeline's ``--output`` validator and
every consumer change together (re-artha §12.2 item 6, P1).
"""
from __future__ import annotations

import os
import stat
import sys
import hashlib
import json
import argparse
from dataclasses import dataclass
from pathlib import Path

if __name__ == "__main__":
    sys.dont_write_bytecode = True
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

PIPELINE_OUTPUT_NAME = "pipeline_output.jsonl"
_SNAPSHOT_DESCRIPTOR_FIELDS = {
    "schema_version", "status", "run_id", "attempt", "surface", "plan_revision",
    "window_start", "window_end", "record_count", "authorization_digest",
    "connector_status", "record_connectors", "destination_receipts",
    "jsonl_size", "jsonl_sha256", "byte_count", "sha256",
}
PIPELINE_CHECKPOINT_NAME = "pipeline-checkpoint.json"
SESSION_CHECKPOINT_NAME = "session-checkpoint.json"


@dataclass(frozen=True)
class PipelineSnapshotEvidence:
    records: tuple[dict, ...]
    body: bytes
    metadata: dict

    @property
    def disposition(self) -> str | None:
        return self.metadata.get("status")

    @property
    def held_connectors(self) -> tuple[str, ...]:
        return tuple(sorted(name for name, status in self.metadata.get("connector_status", {}).items()
                            if status == "held"))

    @property
    def truncated_connectors(self) -> tuple[str, ...]:
        return tuple(sorted(name for name, status in self.metadata.get("connector_status", {}).items()
                            if status == "truncated"))


def work_cache_dir() -> Path:
    """Pure Work cache location; reject the repository and known cloud-sync roots."""
    root = Path(os.environ.get("ARTHA_LOCAL_DIR") or Path.home() / ".artha-local").expanduser()
    repository = Path(__file__).resolve().parents[2]
    forbidden = [repository, Path.home() / "Library/CloudStorage", Path.home() / "Library/Mobile Documents",
                 Path.home() / "OneDrive", Path.home() / "Dropbox"]
    forbidden.extend(Path(value).expanduser() for name in ("OneDrive", "OneDriveConsumer", "OneDriveCommercial")
                     if (value := os.environ.get(name)))
    candidate = root / "work/cache"
    if any(candidate.resolve().is_relative_to(path.resolve()) for path in forbidden):
        raise ValueError("Work cache must be machine-local, outside the repository and known sync roots")
    return candidate


def local_dir_path() -> Path:
    """Resolve the owner-private machine-local directory without creating it."""
    return Path(os.environ.get("ARTHA_LOCAL_DIR") or Path.home() / ".artha-local").expanduser()


def ensure_posix_private_directory(path: Path) -> None:
    """Create or safely repair an owned POSIX directory without following a link."""
    if path.is_symlink():
        raise OSError(f"refusing linked private directory: {path}")
    path.mkdir(parents=True, exist_ok=True, mode=0o700)
    descriptor = os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        metadata = os.fstat(descriptor)
        if not stat.S_ISDIR(metadata.st_mode) or metadata.st_uid != os.getuid():
            raise PermissionError(f"private directory has an unsafe owner or type: {path}")
        if stat.S_IMODE(metadata.st_mode) != 0o700:
            os.fchmod(descriptor, 0o700)
            metadata = os.fstat(descriptor)
        if stat.S_IMODE(metadata.st_mode) != 0o700:
            raise PermissionError(f"private directory is unavailable or unsafe: {path}")
    finally:
        os.close(descriptor)


def _validate_private_directory(root: Path, *, create: bool) -> None:
    """Validate or create a machine-local directory using the platform contract."""
    if sys.platform == 'win32':
        from catchup_core.quarantine_fs_windows import (  # noqa: PLC0415
            QuarantineFilesystemError,
            ensure_private_directory,
        )
        try:
            ensure_private_directory(root, create=create)
        except FileNotFoundError:
            raise
        except QuarantineFilesystemError:
            raise ValueError('machine-local directory is unsafe or unavailable') from None
        return
    if not create:
        try:
            info = os.lstat(root)
        except FileNotFoundError:
            raise
        except OSError as exc:
            raise ValueError('machine-local directory is unsafe or unavailable') from exc
        if not stat.S_ISDIR(info.st_mode) or stat.S_ISLNK(info.st_mode):
            raise ValueError('machine-local directory is unsafe or unavailable')
        return
    root.mkdir(parents=True, exist_ok=True)
    info = os.lstat(root)
    if not stat.S_ISDIR(info.st_mode) or stat.S_ISLNK(info.st_mode):
        raise ValueError('machine-local directory is unsafe or unavailable')
    try:
        os.chmod(root, 0o700)
    except OSError:
        pass


def local_dir(*, create: bool = True) -> Path:
    """Validate the owner-private machine-local directory, optionally creating it."""
    root = local_dir_path()
    try:
        _validate_private_directory(root, create=create)
    except FileNotFoundError:
        raise
    except (OSError, ValueError) as exc:
        raise ValueError('machine-local directory is unsafe or unavailable') from exc
    return root


def pipeline_output_path() -> Path:
    return local_dir() / PIPELINE_OUTPUT_NAME


def classified_output_path() -> Path:
    """Return the exact machine-local classified destination without following its leaf."""
    return local_dir().resolve() / "classified.jsonl"


def pipeline_checkpoint_path() -> Path:
    """Resolve durable Pipeline progress without creating the installation."""
    from catchup_core.session_lock import default_installation_dir

    return default_installation_dir() / PIPELINE_CHECKPOINT_NAME


def is_reserved_progress_path(path: Path) -> bool:
    target = Path(path).resolve()
    return (
        target.parent == pipeline_checkpoint_path().parent.resolve()
        and target.name in {PIPELINE_CHECKPOINT_NAME, SESSION_CHECKPOINT_NAME}
    )


def pipeline_snapshot_sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for block in iter(lambda: stream.read(128 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()


def pipeline_snapshot_meta_path(path: Path) -> Path:
    return path.with_name(path.name + ".meta.json")


CONNECTORS_REGISTRY = Path(__file__).resolve().parents[2] / "config" / "connectors.yaml"


def pipeline_authorization_config() -> dict:
    try:
        return _read_authorization_config(CONNECTORS_REGISTRY)
    except (OSError, ValueError):
        return {}


def pipeline_authorization_inputs(config: dict | None = None) -> dict:
    selected = pipeline_authorization_config() if config is None else config
    connector_config = selected.get("connectors", {}) if isinstance(selected, dict) else {}
    sources = selected.get("authorization_sources", {}) if isinstance(selected, dict) else {}
    if not isinstance(sources, dict):
        sources = {}
        invalid_sources = True
    else:
        invalid_sources = False
    facts: dict[str, object] = {}
    if invalid_sources:
        facts["_invalid"] = {"status": "unavailable"}
    for name, fact in sorted(sources.items()):
        if not isinstance(name, str):
            facts["_invalid_name"] = {"status": "unavailable"}
            continue
        if isinstance(fact, str):
            try:
                with Path(fact).open(encoding="utf-8") as stream:
                    facts[name] = json.load(stream)
            except (OSError, json.JSONDecodeError, TypeError, ValueError):
                facts[name] = {"status": "unavailable"}
        else:
            facts[name] = fact
    return {
        "connectors": connector_config,
        "authorization_sources": facts,
    }


def pipeline_authorization_allowed(config: dict | None = None) -> bool:
    inputs = pipeline_authorization_inputs(config)
    sources = inputs["authorization_sources"]
    for fact in sources.values():
        if fact is False:
            return False
        if isinstance(fact, dict):
            if fact.get("granted") is False or fact.get("status") in {
                "revoked", "held", "disabled", "unavailable",
            }:
                return False
    return True


def _read_authorization_config(config_path: Path) -> dict:
    import yaml
    with config_path.open(encoding="utf-8") as stream:
        loaded = yaml.safe_load(stream) or {}
    return loaded if isinstance(loaded, dict) else {}


def pipeline_authorization_digest(config: dict | None = None) -> str:
    encoded = json.dumps(
        pipeline_authorization_inputs(config),
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=True,
    ).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def _pipeline_plan_revision(plan: dict) -> str:
    canonical = {
        name: list(values[:3]) for name, values in plan.items()
    }
    return hashlib.sha256(json.dumps(
        canonical, sort_keys=True, separators=(",", ":"), ensure_ascii=True,
    ).encode("utf-8")).hexdigest()


def _snapshot_windows_match(meta: dict, current_run_id: str) -> bool:
    receipts = meta["destination_receipts"]
    if not isinstance(receipts, dict):
        return False
    snapshot = receipts.get("snapshot")
    if not isinstance(snapshot, dict):
        return False
    intervals = snapshot.get("intervals")
    if not isinstance(intervals, list):
        return False
    if snapshot.get("run_id") != current_run_id or snapshot.get("attempt") != meta["attempt"]:
        return False
    if snapshot.get("status") != meta["status"]:
        return False
    if snapshot.get("snapshot_sha256") != meta["sha256"]:
        return False
    starts, ends = [], []
    plan = {}
    for interval in intervals:
        if not isinstance(interval, dict) or interval.get("run_id") != current_run_id:
            return False
        start, end = interval.get("window_start"), interval.get("window_end")
        name = interval.get("connector")
        if (not isinstance(start, str) or not start or not isinstance(end, str) or not end
                or not isinstance(name, str) or not name):
            return False
        starts.append(start)
        ends.append(end)
        plan[name] = (start, end, interval.get("scope_revision"), "")
    return (
        bool(intervals)
        and meta["window_start"] == min(starts)
        and meta["window_end"] == max(ends)
        and meta["plan_revision"] == _pipeline_plan_revision(plan)
    )


def pipeline_snapshot_coverage_matches(meta: dict, coverage: dict) -> bool:
    """Require current windows and snapshot binding for all listed and record sources."""
    receipts = meta.get("destination_receipts")
    snapshot = receipts.get("snapshot") if isinstance(receipts, dict) else None
    intervals = snapshot.get("intervals") if isinstance(snapshot, dict) else None
    sources = meta.get("record_connectors")
    if not isinstance(intervals, list) or not intervals or not isinstance(sources, list):
        return False
    names = set()
    for interval in intervals:
        if not isinstance(interval, dict):
            return False
        name = interval.get("connector")
        if not isinstance(name, str) or not name:
            return False
        names.add(name)
        entry = coverage.get(name, {})
        last = entry.get("last_run") if isinstance(entry, dict) else None
        if (
            not isinstance(last, dict)
            or last.get("run_id") != meta.get("run_id")
            or last.get("attempt") != meta.get("attempt")
            or not isinstance(last.get("window_start"), str)
            or not last["window_start"]
            or not isinstance(last.get("window_end"), str)
            or not last["window_end"]
            or last["window_start"] != interval.get("window_start")
            or last["window_end"] != interval.get("window_end")
            or last.get("descriptor_sha256") != meta.get("sha256")
        ):
            return False
    return all(isinstance(source, str) and source in names for source in sources)


def _eligible_snapshot_bytes(
    path: Path,
    *,
    authorization_config: dict | None = None,
    current_run_id: str | None = None,
    pinned_sha256: str | None = None,
    pinned_producer: dict | None = None,
    checkpoint_attempt: int | None = None,
) -> tuple[bytes, dict[str, str], list[str], int, dict] | None:
    def read_bounded(target: Path, limit: int) -> bytes:
        with target.open("rb") as stream:
            return stream.read(limit + 1)
    try:
        from catchup_core.session_lock import publication_fence
        from lib.connector_coverage import CoverageStore

        store = CoverageStore()
        if not store.path.is_file():
            return None
        with publication_fence(store.path, shared=True):
            authoritative_run = store.current_run_id()
            if not isinstance(authoritative_run, str) or (
                current_run_id is not None
                and current_run_id != authoritative_run
            ):
                return None
            current_run_id = authoritative_run
            content = read_bounded(path, 2_000_001)
            meta_content = read_bounded(
                pipeline_snapshot_meta_path(path), 256 * 1024
            )
            if len(content) > 2_000_000 or len(meta_content) > 255 * 1024:
                return None
            meta = json.loads(meta_content.decode("utf-8"))
            if store.current_run_id() != current_run_id:
                return None
            current_attempt = store.current_run_attempt()
            pinned = pinned_sha256 is not None or pinned_producer is not None or checkpoint_attempt is not None
            if pinned and (
                not isinstance(pinned_sha256, str)
                or not isinstance(pinned_producer, dict)
                or set(pinned_producer) != {"run_id", "attempt", "plan_revision"}
                or pinned_producer["run_id"] != current_run_id
                or type(pinned_producer["attempt"]) is not int
                or pinned_producer["attempt"] < 1
                or not isinstance(pinned_producer["plan_revision"], str)
                or not pinned_producer["plan_revision"]
                or type(checkpoint_attempt) is not int
                or checkpoint_attempt < pinned_producer["attempt"]
                or current_attempt not in (checkpoint_attempt, checkpoint_attempt - 1)
            ):
                return None
            if (
                not isinstance(meta, dict)
                or type(meta.get("attempt")) is not int
                or (not pinned and current_attempt != meta["attempt"])
            ):
                return None
        if not isinstance(meta, dict) or (
            not _SNAPSHOT_DESCRIPTOR_FIELDS.issubset(meta)
            or type(meta["schema_version"]) is not int
            or meta["schema_version"] != 1
            or meta["surface"] != "connector_snapshot"
            or not isinstance(meta["plan_revision"], str)
            or (meta["window_start"] is not None and not isinstance(meta["window_start"], str))
            or (meta["window_end"] is not None and not isinstance(meta["window_end"], str))
            or type(meta["byte_count"]) is not int
            or meta["byte_count"] < 0
            or not isinstance(meta["sha256"], str)
            or not _snapshot_windows_match(meta, current_run_id)
            or meta.get("status") not in ("complete", "qualified", "degraded")
            or type(meta.get("jsonl_size")) is not int
            or type(meta.get("record_count")) is not int
            or meta["record_count"] < 0
            or not isinstance(meta.get("jsonl_sha256"), str)
            or not isinstance(meta.get("authorization_digest"), str)
            or not isinstance(meta.get("run_id"), str)
            or not isinstance(current_run_id, str)
            or meta["run_id"] != current_run_id
            or (pinned and (
                meta["run_id"] != pinned_producer["run_id"]
                or meta["attempt"] != pinned_producer["attempt"]
                or meta["plan_revision"] != pinned_producer["plan_revision"]
            ))
            or not isinstance(meta.get("connector_status"), dict)
            or not isinstance(meta.get("record_connectors"), list)
            or type(meta.get("attempt")) is not int
            or meta["attempt"] < 1
            or (pinned_sha256 is not None and meta["sha256"] != pinned_sha256)
            or not pipeline_authorization_allowed(authorization_config)
            or meta["authorization_digest"] != pipeline_authorization_digest(
                authorization_config
            )
        ):
            return None
        if (
            len(content) != meta["jsonl_size"]
            or hashlib.sha256(content).hexdigest() != meta["jsonl_sha256"]
            or meta["byte_count"] != len(content)
            or meta["sha256"] != meta["jsonl_sha256"]
        ):
            return None
        connector_status = {
            name: status
            for name, status in meta["connector_status"].items()
            if isinstance(name, str) and isinstance(status, str)
        }
        record_connectors = meta["record_connectors"]
        if not all(isinstance(name, str) for name in record_connectors):
            return None
        with publication_fence(store.path, shared=True):
            if (
                store.current_run_id() != current_run_id
                or store.current_run_attempt() != current_attempt
            ):
                return None
            coverage = store.load().get("connectors", {})
            if not pipeline_snapshot_coverage_matches(meta, coverage):
                return None
            return (
                content,
                connector_status,
                record_connectors,
                meta["record_count"],
                meta,
            )
    except (OSError, TypeError, ValueError, json.JSONDecodeError):
        return None


def pipeline_snapshot_eligible(
    path: Path,
    *,
    authorization_config: dict | None = None,
    current_run_id: str | None = None,
) -> bool:
    return _eligible_snapshot_bytes(
        path, authorization_config=authorization_config,
        current_run_id=current_run_id,
    ) is not None


def read_pipeline_snapshot_result(
    path: Path,
    *,
    authorization_config: dict | None = None,
    current_run_id: str | None = None,
) -> list[dict] | None:
    """Validate and read a snapshot once; return None when it is not eligible."""
    evidence = read_pipeline_snapshot_evidence(
        path, authorization_config=authorization_config, current_run_id=current_run_id,
    )
    return list(evidence.records) if evidence is not None else None


def read_pipeline_snapshot_evidence(
    path: Path,
    *,
    authorization_config: dict | None = None,
    current_run_id: str | None = None,
    pinned_sha256: str | None = None,
    pinned_producer: dict | None = None,
    checkpoint_attempt: int | None = None,
) -> PipelineSnapshotEvidence | None:
    """Return parsed records, consumed bytes and metadata from one bounded read."""
    identity = str(Path(path).resolve())
    eligible = _eligible_snapshot_bytes(
        path, authorization_config=authorization_config,
        current_run_id=current_run_id,
        pinned_sha256=pinned_sha256,
        pinned_producer=pinned_producer, checkpoint_attempt=checkpoint_attempt,
    )
    if eligible is None:
        _LAST_SNAPSHOT_REFUSALS.add(identity)
        return None
    content, connector_status, record_connectors, record_count, metadata = eligible
    records: list[dict] = []
    try:
        decoded_lines = content.decode("utf-8").split("\n")
        if decoded_lines and decoded_lines[-1] == "":
            decoded_lines.pop()
        interval_names = {
            item["connector"] for item in
            metadata.get("destination_receipts", {}).get("snapshot", {}).get("intervals", [])
            if isinstance(item, dict) and isinstance(item.get("connector"), str)
        }
        for index, line in enumerate(decoded_lines):
            try:
                record = json.loads(line)
            except json.JSONDecodeError:
                _LAST_SNAPSHOT_REFUSALS.add(identity)
                return None
            if not isinstance(record, dict):
                _LAST_SNAPSHOT_REFUSALS.add(identity)
                return None
            if index >= len(record_connectors):
                _LAST_SNAPSHOT_REFUSALS.add(identity)
                return None
            connector = record_connectors[index]
            for field in ("source", "source_tag"):
                source = record.get(field)
                if isinstance(source, str) and source in connector_status and source not in interval_names:
                    _LAST_SNAPSHOT_REFUSALS.add(identity)
                    return None
            if connector_status.get(connector) in (
                "complete", "qualified", "degraded", "partial", "truncated"
            ):
                records.append(record)
        if (
            len(record_connectors) != len(decoded_lines)
            or record_count != len(decoded_lines)
        ):
            _LAST_SNAPSHOT_REFUSALS.add(identity)
            return None
        if content and not records:
            _LAST_SNAPSHOT_REFUSALS.add(identity)
            return None
    except UnicodeDecodeError:
        _LAST_SNAPSHOT_REFUSALS.add(identity)
        return None
    _LAST_SNAPSHOT_REFUSALS.discard(identity)
    return PipelineSnapshotEvidence(tuple(records), content, metadata)


_LAST_SNAPSHOT_REFUSALS: set[str] = set()


def read_pipeline_snapshot(
    path: Path,
    *,
    authorization_config: dict | None = None,
    current_run_id: str | None = None,
    pinned_sha256: str | None = None,
    pinned_producer: dict | None = None,
    checkpoint_attempt: int | None = None,
) -> list[dict] | None:
    """Read current evidence or the exact producer pinned by a checkpoint."""
    evidence = read_pipeline_snapshot_evidence(
        path, authorization_config=authorization_config, current_run_id=current_run_id,
        pinned_sha256=pinned_sha256,
        pinned_producer=pinned_producer, checkpoint_attempt=checkpoint_attempt,
    )
    identity = str(Path(path).resolve())
    if evidence is None:
        if not pipeline_snapshot_was_refused(path):
            _LAST_SNAPSHOT_REFUSALS.add(str(Path(path).resolve()))
        _LAST_SNAPSHOT_REFUSALS.add(identity)
        return [] if current_run_id is not None else None
    _LAST_SNAPSHOT_REFUSALS.discard(identity)
    return list(evidence.records)


def pipeline_snapshot_was_refused(path: Path) -> bool:
    return str(Path(path).resolve()) in _LAST_SNAPSHOT_REFUSALS


def pipeline_snapshot_metadata(
    path: Path,
    *,
    authorization_config: dict | None = None,
    current_run_id: str | None = None,
) -> dict | None:
    evidence = read_pipeline_snapshot_evidence(
        path, authorization_config=authorization_config, current_run_id=current_run_id
    )
    return (
        evidence.metadata
        if evidence is not None and evidence.metadata
        else None
    )


def _main(argv: list[str] | None = None) -> int:
    from lib.cli_base import StrictArgumentParser

    parser = StrictArgumentParser()
    parser.add_argument("--read-eligible", action="store_true")
    parser.add_argument("--input", type=Path)
    args = parser.parse_args(argv)
    if not args.read_eligible:
        parser.error("--read-eligible is required")
    source = args.input or pipeline_output_path()
    evidence = read_pipeline_snapshot_evidence(source)
    if evidence is None or pipeline_snapshot_was_refused(source):
        print("ERROR: pipeline snapshot refused", file=sys.stderr)
        return 1
    if evidence.disposition in {"degraded", "partial"}:
        print(f"[pipeline] snapshot disposition={evidence.disposition}; "
              f"held={','.join(evidence.held_connectors)}; "
              f"truncated={','.join(evidence.truncated_connectors)}", file=sys.stderr)
    for record in evidence.records:
        print(json.dumps(record, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(_main())


def resolve_local_output(raw: str | os.PathLike[str]) -> Path:
    """Resolve a requested output path and require it to be inside :func:`local_dir`.

    Relative paths are taken relative to the local directory.  Raises ``ValueError``
    for anything that resolves elsewhere (traversal, workspace, sync folders).
    """
    base = local_dir().resolve()
    candidate = Path(raw).expanduser()
    target = (candidate if candidate.is_absolute() else base / candidate).resolve()
    if not target.is_relative_to(base):
        raise ValueError(
            f"--output must be inside the machine-local directory {base} (got {str(raw)!r}); "
            "plaintext pipeline output must not live in the synced workspace."
        )
    return target


_REPOSITORY = Path(__file__).resolve().parents[2]


def audit_log_path(artha_dir: str | os.PathLike[str] | None = None) -> Path:
    """Where Artha appends its operational audit log.

    For the installed workspace the log is machine-local (``$ARTHA_LOCAL_DIR/audit.md``, default
    ``~/.artha-local/audit.md``) so plaintext audit lines never land in the cloud-synced ``state/``
    folder; the encrypted ``state/audit.md.age`` retains the earlier audit history. An explicit
    ``artha_dir`` other than this installation (a test or scratch workspace) keeps ``<artha_dir>/state/audit.md``.
    """
    if artha_dir is not None and Path(artha_dir).expanduser().resolve() != _REPOSITORY:
        return Path(artha_dir) / "state" / "audit.md"
    # Pure path: no directory is created here. Many modules compute this at import, and the machine-local
    # directory must only be created by local_dir()'s owner-private creation (Windows DACLs included).
    root = Path(os.environ.get("ARTHA_LOCAL_DIR") or Path.home() / ".artha-local").expanduser()
    return root / "audit.md"
