"""In-memory vault access (re-artha §10.6, WP-06).

The legacy ``vault.py decrypt`` writes plaintext State Files next to their
ciphertext and relies on an exit-time re-encrypt that cannot work across
separate agent tool calls.  This module decrypts **into process memory**:

* the private key comes from a callable (the OS credential store in production)
  and reaches ``age`` through an inherited pipe — never a file;
* ciphertext is read from its ``.age`` path, plaintext returns on a pipe;
* writes encrypt from memory, replace atomically, and keep recoverable versions;
* a write is validated structurally (domain, record identity, approved
  deletions) instead of by a file-size shrink heuristic.

A missing key, binary or platform support fails closed (:class:`VaultUnavailable`);
there is no plaintext fallback.
"""
from __future__ import annotations

import contextlib
import hashlib
import os
import re
import shutil
import stat
import subprocess
import sys
import tempfile
from collections import defaultdict
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from pathlib import Path
from typing import Any, TypedDict, cast

from catchup_core.session_lock import SessionBusy, publication_fence, publication_fences
from lib import state_writer
from lib.state_frontmatter import FrontmatterError, split_frontmatter
from lib.state_targets import registered_state_paths
from lib.sync_conflicts import ConflictScanUnknown, find_conflicts
from lib.write_refusals import RefusalStateUnknown, record_refusal

__all__ = [
    "AgeVault",
    "DestructiveWrite",
    "StructureReport",
    "VaultConflict",
    "VaultError",
    "VaultUnavailable",
    "VaultUncertain",
    "check_write",
    "find_age_bin",
    "record_ids",
    "split_monthly",
    "validate_structure",
]

_RECORD_ID = re.compile(r"\b(?:OI|DEC|SCN|SIG|G|SPR|CON)-\d+\b")
_KEEP_VERSIONS = 3


class _HandoffFence(TypedDict, total=False):
    _fence_held: bool


class VaultError(RuntimeError):
    pass


class VaultUnavailable(VaultError):
    """Key, binary or platform support is missing.  Callers block; no plaintext fallback."""


class DestructiveWrite(VaultError):
    """A write would remove records or change identity without approval."""


class VaultConflict(VaultError):
    """The ciphertext changed after its caller read the original revision."""


class VaultCapacity(VaultError):
    """The encrypted candidate exceeds its configured publication limit."""


class VaultUncertain(VaultError):
    """Replacement happened, but the final outcome is not safe to call committed."""


def has_state_registry_context(root: Path) -> bool:
    config = root / "config"
    return (config / "Artha.md").is_file() or (config / "state_registry.yaml").exists()


def registered_ciphertexts(root: Path) -> frozenset[Path]:
    try:
        return frozenset(
            root / relative for path in registered_state_paths(root, strict=True)
            if (relative := checkout_relative_path(root, path)) is not None
            and relative.parts[:1] == ("state",) and ".." not in relative.parts
            and relative.suffix == ".age"
        )
    except (ImportError, OSError, ValueError) as exc:
        raise VaultError("Encrypted State registration is unavailable in config/state_registry.yaml.") from exc


def checkout_relative_path(root: Path, path: Path) -> Path | None:
    """Keep the member's spelling under either spelling of the checkout root."""
    path = path.absolute()
    anchor = root.absolute()
    if path.is_relative_to(anchor):
        return path.relative_to(anchor)
    anchor = root.resolve()
    return path.relative_to(anchor) if path.is_relative_to(anchor) else None


def require_registered_ciphertext(root: Path, path: Path) -> None:
    relative = checkout_relative_path(root, path)
    version = re.fullmatch(r"(.+\.age)\.v[1-3]", path.name)
    registered = relative.with_name(version[1]) if relative is not None and version else relative
    name = relative.as_posix() if relative is not None else path.name
    try:
        members = {member.relative_to(root).as_posix() for member in registered_ciphertexts(root)}
    except VaultError as exc:
        raise VaultError(f"{name}: {exc}") from exc
    if relative is None or registered is None or registered.as_posix() not in members:
        raise VaultError(f"{name}: unregistered encrypted State File.")
    try:
        matches = path.resolve().as_posix() == (root.resolve() / relative).as_posix()
    except (OSError, RuntimeError) as exc:
        raise VaultError(f"{name}: encrypted path could not be resolved.") from exc
    if not matches:
        raise VaultError(f"{name}: linked encrypted State File.")


def unregistered_ciphertexts(root: Path, *, work: bool = False) -> list[Path]:
    state = root / "state"
    scan = state / "work" if work else state
    registered = {path.relative_to(root).as_posix() for path in registered_ciphertexts(root)}
    found = []
    for directory, folders, files in os.walk(scan):
        if not work and Path(directory) == state:
            folders[:] = [name for name in folders if name.casefold() != "work"]
        for filename in files:
            path = Path(directory) / filename
            if path.suffix.casefold() == ".age" and path.relative_to(root).as_posix() not in registered:
                found.append(path)
    return sorted(found)


def _require_installed_ciphertext(path: Path) -> None:
    # Generic vault artifacts outside an installation's State tree have their
    # own custody rules, such as Work cache and conflict quarantine.
    original = path.absolute()
    try:
        resolved = original.resolve()
    except (OSError, RuntimeError) as exc:
        raise VaultError(f"{path.name}: encrypted path could not be resolved.") from exc
    for resolved_only, candidate in enumerate((original, resolved)):
        found = False
        for directory in candidate.parents:
            root = directory.parent
            if directory.name.casefold() == "state" and (
                (root / "config").is_dir() or (root / "scripts/foundation.py").is_file()
            ):
                require_registered_ciphertext(root, candidate)
                if resolved_only:
                    raise VaultError(f"{candidate.name}: linked encrypted State File.")
                found = True
        if found:
            return


# ── structural validation (replaces the size-shrink heuristic) ─────────────

@dataclass(frozen=True)
class StructureReport:
    ok: bool
    problems: tuple[str, ...]
    domain: str | None


def _frontmatter(text: str) -> dict[str, str] | None:
    try:
        parts = split_frontmatter(text)
    except FrontmatterError:
        return None
    if parts is None:
        return None
    fields: dict[str, str] = {}
    for line in parts.metadata.splitlines():
        if ":" in line and not line.startswith((" ", "-", "#")):
            key, _, value = line.partition(":")
            normalized = key.strip()
            if normalized in fields:
                raise FrontmatterError(f"duplicate frontmatter field: {normalized}")
            fields[normalized] = value.strip().strip("\"'")
    return fields


def validate_structure(text: str, expected_domain: str | None = None) -> StructureReport:
    problems: list[str] = []
    try:
        fm = _frontmatter(text)
    except FrontmatterError as exc:
        problems.append(str(exc))
        fm = None
    domain: str | None = None
    if fm is None:
        if not problems:
            problems.append("missing YAML frontmatter")
    else:
        domain = fm.get("domain")
        if not domain:
            problems.append("frontmatter has no 'domain'")
        elif expected_domain and domain != expected_domain:
            problems.append(f"domain is {domain!r}, expected {expected_domain!r}")
    if "\x00" in text:
        problems.append("contains NUL bytes")
    return StructureReport(not problems, tuple(problems), domain)


def record_ids(text: str) -> set[str]:
    """Stable identifiers present in a State File (Open Items, Decisions, Goals, …)."""
    return set(_RECORD_ID.findall(text))


def check_write(old: str | None, new: str, *, expected_domain: str | None = None,
                approved_removals: Iterable[str] = ()) -> None:
    """Raise :class:`DestructiveWrite` unless ``new`` is a structurally valid successor of ``old``."""
    report = validate_structure(new, expected_domain)
    if not report.ok:
        raise DestructiveWrite("; ".join(report.problems))
    if old is None:
        return
    try:
        old_fm, new_fm = _frontmatter(old) or {}, _frontmatter(new) or {}
    except FrontmatterError as exc:
        raise DestructiveWrite(str(exc)) from exc
    if old_fm.get("domain") and old_fm.get("domain") != new_fm.get("domain"):
        raise DestructiveWrite("write changes the file's domain")
    missing = record_ids(old) - record_ids(new) - set(approved_removals)
    if missing:
        raise DestructiveWrite(f"write drops {len(missing)} record(s) without approval: {sorted(missing)[:5]}")


def split_monthly(audit_text: str) -> dict[str, str]:
    """Split an append-only audit log into ``YYYY-MM`` segments (continuations follow their entry)."""
    stamp = re.compile(r"^\[(\d{4}-\d{2})-\d{2}")
    segments: dict[str, list[str]] = defaultdict(list)
    current: str | None = None
    preamble: list[str] = []
    for line in audit_text.splitlines():
        m = stamp.match(line)
        if m:
            current = m.group(1)
        if current is None:
            preamble.append(line)
        else:
            segments[current].append(line)
    if preamble and segments:
        first = min(segments)
        segments[first] = preamble + segments[first]
    return {month: "\n".join(lines) + "\n" for month, lines in sorted(segments.items())}


# ── age access ────────────────────────────────────────────────────────────────
def find_age_bin(custom: str | None = None) -> str | None:
    """Locate the age binary, checking PATH and common installation directories."""
    if custom:
        return custom
    found = shutil.which("age")
    if found:
        return found
    if sys.platform == "win32":
        portable = Path.home() / ".artha-tools" / "age" / "age.exe"
        if portable.is_file():
            return str(portable)
    for candidate in ("/opt/homebrew/bin/age", "/usr/local/bin/age"):
        if os.path.isfile(candidate) and os.access(candidate, os.X_OK):
            return candidate
    return None


class AgeVault:
    def __init__(
        self,
        state_dir: Path | str,
        *,
        identity: Callable[[], str],
        recipient: str,
        age_bin: str | None = None,
    ):
        self._dir = Path(state_dir)
        self._identity = identity
        self._recipient = recipient
        self._age = find_age_bin(age_bin)

    def _require(self) -> str:
        if not self._age:
            raise VaultUnavailable("the age binary is not installed")
        return self._age

    def path_for(self, name: str) -> Path:
        if not name or any(char in name for char in ("/", "\\", ":")) or name.startswith("."):
            raise VaultError(f"invalid vault name {name!r}")
        path = self._dir / f"{name}.md.age"
        _require_installed_ciphertext(path)
        return path

    def exists(self, name: str) -> bool:
        return self.path_for(name).is_file()

    @staticmethod
    def _validate_ciphertext_path(path: Path, *, missing_ok: bool = False) -> bool:
        try:
            metadata = path.lstat()
        except FileNotFoundError:
            if missing_ok:
                return False
            raise VaultError(f"{path.name}: no encrypted file") from None
        if (
            not stat.S_ISREG(metadata.st_mode)
            or metadata.st_nlink != 1
            or path.is_symlink()
            or getattr(metadata, "st_file_attributes", 0) & 0x400
        ):
            raise VaultError(f"{path.name}: encrypted path is not an ordinary unlinked file")
        return True

    @staticmethod
    def _check_conflicts(path: Path, name: str, *, published: bool = False) -> None:
        try:
            conflicts = find_conflicts(path)
        except ConflictScanUnknown as exc:
            error = VaultUncertain if published else VaultConflict
            raise error(
                f"{name}: encrypted State File conflict status is unknown: {exc}"
            ) from exc
        if conflicts:
            error = VaultUncertain if published else VaultConflict
            prefix = "publication completed but " if published else ""
            raise error(
                f"{name}: {prefix}encrypted State File conflict copy present: "
                + ", ".join(str(conflict) for conflict in conflicts)
            )

    @staticmethod
    def _cipher_revision(path: Path) -> str:
        if not AgeVault._validate_ciphertext_path(path, missing_ok=True):
            return ""
        digest = hashlib.sha256(os.path.normcase(str(path.absolute())).encode("utf-8") + b"\0")
        digest.update(path.read_bytes())
        return digest.hexdigest()

    def revision_for(self, name: str) -> tuple[bool, str]:
        path = self.path_for(name)
        return path.is_file(), self._cipher_revision(path)

    # decrypt ---------------------------------------------------------------
    def read(self, name: str) -> str:
        path = self.path_for(name)
        with publication_fence(path, shared=True):
            self._validate_ciphertext_path(path)
            return self.read_artifact(path)

    def read_passive(self, name: str) -> str:
        """Let age open one atomic ciphertext generation without acquiring a writer's lock."""
        path = self.path_for(name)
        self._validate_ciphertext_path(path)
        return self.read_artifact(path)

    def read_versioned(self, name: str) -> tuple[str, str]:
        """Return plaintext with the exact ciphertext revision for a later write."""
        path = self.path_for(name)
        with publication_fence(path, shared=True):
            self._validate_ciphertext_path(path)
            revision = self._cipher_revision(path)
            plaintext = self.read_artifact(path)
            if self._cipher_revision(path) != revision:
                raise VaultConflict(f"{name}: encrypted State File changed during read")
            return plaintext, revision

    def read_artifact(self, path: Path) -> str:
        """Decrypt an age artifact into memory; callers enforce its schema and input bounds."""
        _require_installed_ciphertext(path)
        age = self._require()
        try:
            identity = self._identity()
        except Exception as exc:
            raise VaultUnavailable(f"private key unavailable: {type(exc).__name__}") from exc
        if not identity:
            raise VaultUnavailable("private key is empty")
        try:
            proc = subprocess.run(  # noqa: S603 — fixed argv, no shell
                [age, "-d", "-i", "-", str(path)], input=(identity.rstrip() + "\n").encode(),
                capture_output=True, timeout=60, check=False,
            )
        except (OSError, subprocess.SubprocessError) as exc:
            raise VaultUnavailable(f"age failed to run: {type(exc).__name__}") from exc
        if proc.returncode != 0:
            raise VaultError("artifact decryption failed")
        try:
            return proc.stdout.decode("utf-8")
        except UnicodeDecodeError as exc:
            raise VaultError("artifact plaintext is not valid UTF-8") from exc

    # encrypt ---------------------------------------------------------------
    def encrypt_artifact(self, text: str) -> bytes:
        """Encrypt arbitrary UTF-8 in memory, without applying State File authority rules."""
        return self._encrypt(text)

    def _encrypt(self, text: str) -> bytes:
        age = self._require()
        try:
            proc = subprocess.run(  # noqa: S603
                [age, "-r", self._recipient], input=text.encode("utf-8"),
                capture_output=True, timeout=60, check=False,
            )
        except (OSError, subprocess.SubprocessError) as exc:
            raise VaultUnavailable(f"age failed to run: {type(exc).__name__}") from exc
        if proc.returncode != 0 or not proc.stdout:
            raise VaultError("encryption failed; nothing written")
        return proc.stdout

    def write(self, *args: Any, **kwargs: Any) -> Path:
        from checkpoint import PipelineCheckpointConflict  # noqa: PLC0415
        try:
            return self._write_bound(*args, **kwargs)
        except (PipelineCheckpointConflict, state_writer.StateWriteConflict) as exc:
            raise VaultConflict(str(exc)) from exc

    def _write_bound(self, name: str, text: str, *, expected_domain: str | None = None,  # noqa: PLR0912, PLR0915
              approved_removals: Iterable[str] = (), previous: str | None = None,
              expected_revision: str | None = None, max_ciphertext_bytes: int | None = None,
              managed_run_id: str | None = None, managed_attempt: int | None = None,
              managed_generation: int | None = None, managed_operation: str | None = None,
              run_id: str | None = None, fences_held: bool = False) -> Path:
        """Validate, encrypt from memory, keep a recoverable version, replace atomically."""
        path = self.path_for(name)
        self._validate_ciphertext_path(path, missing_ok=True)
        root = Path(state_writer.__file__).resolve().parents[2]
        canonical = path.resolve().is_relative_to((root / "state").resolve())
        manifest = root / "state" / ".handoff.json"
        explicit = any(value is not None for value in (
            managed_run_id, managed_attempt, managed_generation, managed_operation
        ))
        from checkpoint import read_pipeline_progress  # noqa: PLC0415
        from lib.local_paths import pipeline_checkpoint_path  # noqa: PLC0415
        if canonical and not explicit and run_id is None:
            from checkpoint import PipelineCheckpointUnavailable, current_run  # noqa: PLC0415
            try:
                if current_run() is not None:
                    raise VaultConflict("Catch-up encrypted State File writes require a current run ID")
            except PipelineCheckpointUnavailable:
                pass
        if run_id is not None:
            if explicit:
                raise VaultConflict("Catch-up write cannot mix legacy managed identity")
            from checkpoint import require_current  # noqa: PLC0415
            require_current(run_id)
            if path.is_file() and expected_revision is None:
                raise VaultConflict(f"{name}: expected revision is required for an existing encrypted State File")
            prepared = self._prepare(name, text, expected_domain, approved_removals, previous,
                                     expected_revision, max_ciphertext_bytes)
            fence = contextlib.nullcontext() if fences_held else publication_fences(manifest, path)
            with fence:
                require_current(run_id)
                state_writer._catchup_handoff(path, run_id)
                return self._write(name, text, expected_domain, approved_removals, previous,
                                    expected_revision, max_ciphertext_bytes, fence_held=True,
                                    prepared=prepared, run_id=run_id)
        if canonical and not explicit:
            from handoff import verify  # noqa: PLC0415
            marker = verify(root, record=False, passive=True)
            if marker.pending_run is not None:
                progress = read_pipeline_progress()
                if progress is not None and progress.get("phase") == "publishing":
                    managed_args = state_writer.managed_write_args("vault", run_id=marker.pending_run,
                                                                   attempt=progress.get("attempt"))
                    candidate_run = managed_args.get("managed_run_id")
                    candidate_attempt = managed_args.get("managed_attempt")
                    candidate_generation = managed_args.get("managed_generation")
                    candidate_operation = managed_args.get("managed_operation")
                    managed_run_id = cast(str | None, candidate_run)
                    managed_attempt = cast(int | None, candidate_attempt)
                    managed_generation = cast(int | None, candidate_generation)
                    managed_operation = cast(str | None, candidate_operation)
        managed = any(value is not None for value in (
            managed_run_id, managed_attempt, managed_generation, managed_operation
        ))
        if managed and not (
            isinstance(managed_run_id, str) and managed_run_id
            and type(managed_attempt) is int and managed_attempt >= 1
            and type(managed_generation) is int and managed_generation >= 1
            and isinstance(managed_operation, str) and managed_operation
        ):
            raise VaultConflict("Managed encrypted State File write identity is incomplete")
        managed_identity = cast(tuple[str, int, int, str] | None,
                                (managed_run_id, managed_attempt, managed_generation, managed_operation)
                                if managed else None)
        try:
            if path.is_file() and expected_revision is None:
                raise VaultConflict(f"{name}: expected revision is required for an existing encrypted State File")
            expected_revision = expected_revision or ""
            if expected_revision is not None and expected_revision != "" and (
                len(expected_revision) != 64
                or any(char not in "0123456789abcdef" for char in expected_revision)
            ):
                raise VaultConflict("encrypted State File revision token is invalid")
            prepared = self._prepare(name, text, expected_domain, approved_removals, previous,
                                     expected_revision, max_ciphertext_bytes)
            paths = ([pipeline_checkpoint_path(), manifest, path] if managed else
                     [manifest, path] if canonical else [path])
            with publication_fences(*paths):
                if managed_identity is not None:
                    from checkpoint import read_pipeline_effect_claim  # noqa: PLC0415
                    try:
                        authority = read_pipeline_effect_claim(
                            expected_run_id=managed_identity[0], expected_attempt=managed_identity[1],
                            expected_generation=managed_identity[2], phase="publishing",
                            path=pipeline_checkpoint_path(),
                        )
                    except RuntimeError as exc:
                        raise VaultConflict(str(exc)) from exc
                    if canonical:
                        admission = state_writer._require_current_handoff(
                            path, run_authority=authority, _fence_held=True
                        )
                        if admission is None or admission.pending_run != managed_run_id:
                            raise VaultConflict("Managed encrypted State File requires its exact pending run marker")
                        if path.is_file():
                            from handoff import verify_managed_publication  # noqa: PLC0415
                            revision = self._cipher_revision(path)
                            previous_commit = state_writer.managed_target_is_committed(
                                path, revision, pipeline_checkpoint_path()
                            )
                            declared = verify_managed_publication(
                                root, run_id=managed_identity[0], attempt=managed_identity[1],
                                run_authority=authority, targets=[state_writer._target_identity(path)],
                                original_only=not previous_commit,
                            )
                            if declared.status != "verified":
                                raise VaultConflict(declared.message)
                else:
                    authority = None
                return self._write(
                    name, text, expected_domain, approved_removals, previous,
                    expected_revision, max_ciphertext_bytes,
                    managed=managed_identity, authority=authority, fence_held=canonical or managed,
                    prepared=prepared,
                )
        except VaultCapacity:
            raise
        except VaultError as exc:
            self._record_state_refusal(path, str(exc))
            raise
        except SessionBusy as exc:
            if managed:
                raise VaultConflict(f"{name}: encrypted State File writer is busy: {exc}") from exc
            raise
        except state_writer.StateWriteConflict as exc:
            self._record_state_refusal(path, str(exc))
            raise VaultConflict(str(exc)) from exc
        except FileExistsError as exc:
            raise VaultConflict(f"{name}: encrypted State File created before replacement") from exc
        except OSError as exc:
            raise VaultError(f"{name}: encrypted State File write failed: {exc}") from exc

    @staticmethod
    def _record_state_refusal(path: Path, reason: str) -> None:
        repository = Path(__file__).resolve().parents[2]
        try:
            path.resolve().relative_to(repository / "state")
        except ValueError:
            return
        with contextlib.suppress(OSError, RefusalStateUnknown):
            record_refusal(path, reason)

    def _write(self, name: str, text: str, expected_domain: str | None, approved_removals: Iterable[str],  # noqa: PLR0912, PLR0915
               previous: str | None, expected_revision: str | None,
               max_ciphertext_bytes: int | None = None, *, managed: tuple[str, int, int, str] | None = None,
               authority: str | None = None, fence_held: bool = False,
               prepared: tuple[str, bytes] | None = None, run_id: str | None = None) -> Path:
        path = self.path_for(name)
        fence_options: _HandoffFence = {"_fence_held": True} if fence_held else {}
        if run_id is not None:
            handoff_admission = state_writer._catchup_handoff(path, run_id)
        else:
            handoff_admission = state_writer._require_current_handoff(path, run_authority=authority, **fence_options)
        self._check_conflicts(path, name)
        actual_revision = self._cipher_revision(path)
        if expected_revision is not None:
            if expected_revision != "" and (
                len(expected_revision) != 64
                or any(char not in "0123456789abcdef" for char in expected_revision)
            ):
                raise VaultConflict("encrypted State File revision token is invalid")
            if expected_revision != actual_revision:
                state = "created" if not expected_revision and actual_revision else "changed"
                raise VaultConflict(f"{name}: encrypted State File {state} after its original read")
        if prepared is None:
            prepared = self._prepare(name, text, expected_domain, approved_removals, previous,
                                     expected_revision, max_ciphertext_bytes)
        if prepared[0] != actual_revision:
            raise VaultConflict(f"{name}: encrypted State File changed before replacement")
        blob = prepared[1]
        self._dir.mkdir(parents=True, exist_ok=True)
        fd, tmp = tempfile.mkstemp(dir=self._dir, prefix=f".{name}-", suffix=".age.tmp")
        published = False
        admitted = None
        try:
            with os.fdopen(fd, "wb") as fh:
                fh.write(blob)
                fh.flush()
                os.fsync(fh.fileno())
            commit_fence = (contextlib.nullcontext() if fence_held else
                            state_writer._handoff_commit_fence(path, handoff_admission))
            with commit_fence:
                if run_id is not None:
                    from checkpoint import require_current  # noqa: PLC0415
                    require_current(run_id)
                    state_writer._catchup_handoff(path, run_id)
                else:
                    state_writer._require_current_handoff(
                        path, expected=handoff_admission,
                        run_authority=handoff_admission.run_authority if handoff_admission is not None else None,
                        **fence_options)
                if self._cipher_revision(path) != actual_revision:
                    raise VaultConflict(
                        f"{name}: encrypted State File changed before replacement"
                    )
                if managed is not None:
                    from checkpoint import begin_pipeline_effect  # noqa: PLC0415
                    from lib.local_paths import pipeline_checkpoint_path  # noqa: PLC0415
                    _, token = state_writer._read_bytes_and_token(path)
                    intent_revision = actual_revision or state_writer._token_for_bytes(path, b"").revision
                    admitted = begin_pipeline_effect(
                        expected_run_id=managed[0], expected_attempt=managed[1],
                        expected_generation=managed[2], phase="publishing",
                        intent={"schema_version": 1, "operation": managed[3], "targets": [{
                            "target": token.target, "expected_revision": intent_revision,
                            "expected_identity": list(token.native_identity),
                            "proposed_sha256": hashlib.sha256(blob).hexdigest(),
                            "proposed_size": len(blob),
                        }]}, path=pipeline_checkpoint_path(), _fence_held=True,
                    )
                if run_id is not None:
                    from checkpoint import require_current  # noqa: PLC0415
                    require_current(run_id)
                if path.is_file():
                    self._rotate_versions(path)
                if expected_revision == "":
                    os.link(tmp, path)
                    os.unlink(tmp)
                else:
                    os.replace(tmp, path)
                published = True
                self._fsync_directory(path.parent)
                published_bytes, token = state_writer._read_bytes_and_token(path)
                if published_bytes != blob:
                    raise VaultUncertain(f"{name}: encrypted publication verification failed")
                self._check_conflicts(path, name, published=True)
                if admitted is not None:
                    from checkpoint import complete_pipeline_effect  # noqa: PLC0415
                    from lib.local_paths import pipeline_checkpoint_path  # noqa: PLC0415
                    managed = cast(tuple[str, int, int, str], managed)
                    complete_pipeline_effect(
                        expected_run_id=managed[0], expected_attempt=managed[1],
                        expected_generation=admitted["generation"],
                        outcome={"schema_version": 1, "attempt": managed[1], "status": "committed",
                                 "targets": [{"target": token.target, "status": "committed",
                                              "revision": token.revision,
                                              "sha256": hashlib.sha256(published_bytes).hexdigest(),
                                              "size": len(published_bytes), "producing_attempt": managed[1]}]},
                        path=pipeline_checkpoint_path(), _fence_held=True,
                    )
        except BaseException as exc:
            with contextlib.suppress(OSError):
                os.unlink(tmp)
            if admitted is not None and not published and self._cipher_revision(path) == actual_revision:
                from checkpoint import refuse_pipeline_effect  # noqa: PLC0415
                from lib.local_paths import pipeline_checkpoint_path  # noqa: PLC0415
                managed = cast(tuple[str, int, int, str], managed)
                refuse_pipeline_effect(
                    expected_run_id=managed[0], expected_attempt=managed[1],
                    expected_generation=admitted["generation"], path=pipeline_checkpoint_path(),
                    _fence_held=True,
                )
            if published and not isinstance(exc, VaultUncertain):
                raise VaultUncertain(
                    f"{name}: encrypted replacement outcome is uncertain"
                ) from exc
            if managed is not None and isinstance(exc, OSError):
                raise VaultError(f"{name}: encrypted State File write failed: {exc}") from exc
            raise
        return path

    def _prepare(self, name: str, text: str, expected_domain: str | None,
                 approved_removals: Iterable[str], previous: str | None,
                 expected_revision: str | None, max_ciphertext_bytes: int | None) -> tuple[str, bytes]:
        path = self.path_for(name)
        actual_revision = self._cipher_revision(path)
        if expected_revision is not None and expected_revision != actual_revision:
            state = "created" if not expected_revision and actual_revision else "changed"
            raise VaultConflict(f"{name}: encrypted State File {state} after its original read")
        if previous is None and path.is_file():
            previous = self.read_artifact(path)
        check_write(previous, text, expected_domain=expected_domain or name,
                    approved_removals=approved_removals)
        blob = self._encrypt(text)
        if max_ciphertext_bytes is not None and len(blob) > max_ciphertext_bytes:
            raise VaultCapacity("encrypted candidate exceeds the publication limit")
        return actual_revision, blob

    def _rotate_versions(self, path: Path) -> None:
        current = path.read_bytes()
        destination = path.with_name(f"{path.name}.v1")
        if destination.is_file() and destination.read_bytes() == current:
            return
        for n in range(_KEEP_VERSIONS - 1, 0, -1):
            src = path.with_name(f"{path.name}.v{n}")
            if src.is_file():
                os.replace(src, path.with_name(f"{path.name}.v{n + 1}"))
        descriptor, temporary = tempfile.mkstemp(
            dir=path.parent, prefix=f".{path.name}-v1-", suffix=".tmp"
        )
        try:
            with os.fdopen(descriptor, "wb") as handle:
                handle.write(current)
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(temporary, destination)
            self._fsync_directory(path.parent)
        except BaseException:
            with contextlib.suppress(OSError):
                os.unlink(temporary)
            raise
        extra = path.with_name(f"{path.name}.v{_KEEP_VERSIONS + 1}")
        with contextlib.suppress(OSError):
            extra.unlink()

    @staticmethod
    def _fsync_directory(path: Path) -> None:
        if os.name == "nt":
            return
        descriptor = os.open(path, os.O_RDONLY)
        try:
            os.fsync(descriptor)
        finally:
            os.close(descriptor)

    def versions(self, name: str) -> list[Path]:
        base = self.path_for(name)
        return [p for n in range(1, _KEEP_VERSIONS + 1)
                if (p := base.with_name(f"{base.name}.v{n}")).is_file()]
