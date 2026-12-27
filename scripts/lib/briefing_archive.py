"""scripts/lib/briefing_archive.py — Canonical briefing archive helper.

Single source of truth for writing briefings to briefings/YYYY-MM-DD.md
across all surfaces: Telegram, VS Code, Gemini CLI, Claude Code, Gmail, MCP.

Public API:
    save(text, *, source, runtime, subject, session_id, briefing_format, model_version) -> dict

Idempotency: SHA-256 hash of *normalized* text is checked before writing.
Normalization: strip trailing whitespace per line, normalize line endings to \\n,
mask the `archived:` timestamp field.

Locking: fcntl.flock (LOCK_EX) on POSIX; .lock sentinel file on Windows.

Observability: failures log to state/audit.md and increment briefing_archive_failed
counter in state/health-check.md. Returns JSON-serializable dict in all paths.

Security:
- InjectionDetector binary gate: any signal → refuse write, return status "failed"
- pii_guard.scan_document(): refuse detected identifiers.

Self-cleanup: when source="vscode", deletes tmp/briefing_draft.md on success.

"""
from __future__ import annotations

import hashlib
import os
import re
import sys
import time
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Optional
from lib.local_paths import audit_log_path

# ---------------------------------------------------------------------------
# Paths
# ---------------------------------------------------------------------------

_CODE_ROOT = Path(__file__).resolve().parents[2]
_ARTHA_DIR = _CODE_ROOT
_BRIEFINGS_DIR = _ARTHA_DIR / "briefings"
_STATE_DIR = _ARTHA_DIR / "state"
_TMP_DIR = _ARTHA_DIR / "tmp"
_AUDIT_LOG = audit_log_path(_STATE_DIR.parent)
_HEALTH_CHECK = _STATE_DIR / "health-check.md"
_DRAFT_PATH = _TMP_DIR / "briefing_draft.md"

# ---------------------------------------------------------------------------
# Text normalization for idempotency hashing
# ---------------------------------------------------------------------------

_ARCHIVED_LINE_RE = re.compile(r"^(archived:\s*).*$", re.MULTILINE)
_COVERAGE_HEADER_RE = re.compile(r"(?m)^Coverage(?: \([^)]*\))?:[^\n]*(?:\n|$)")


def archive(run, text) -> dict:
    """Archive checked final text once for each run, under its fixed local date."""
    import checkpoint
    from planning_signals import check_final_text

    check_final_text(text)
    run_id = run.get("run_id")
    day = run.get("local_date")
    if not isinstance(run_id, str) or not run_id or not isinstance(day, str):
        raise ValueError("archive requires a run ID and local date")
    if date.fromisoformat(day).isoformat() != day:
        raise ValueError("invalid archive date")
    text = _canonical_body(text)
    digest = hashlib.sha256(text.encode("utf-8")).hexdigest()
    _BRIEFINGS_DIR.mkdir(parents=True, exist_ok=True)
    target = _BRIEFINGS_DIR / f"{day}.md"
    with _FileLock(target):
        checkpoint.require_current(run_id)
        prior = target.read_bytes().decode("utf-8") if target.exists() else None
        entries = _archive_entries(prior) if prior is not None else {}
        if run_id in entries:
            if entries[run_id] != digest:
                raise ValueError("archive identity already has different bytes")
            return {"path": str(target), "sha": digest}
        header = (
            f"---\ndate: {day}\nsource: interactive_cli\narchived: "
            f"{datetime.now(timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ')}\n"
            f"sensitivity: standard\nsession_id: {run_id}\nbody_sha256: {digest}\n"
            f"body_bytes: {len(text.encode('utf-8'))}\n---\n\n"
        )
        proposed = (prior + "\n\n---\n\n" if prior is not None else "") + header + text + "\n"
        _replace_archive(target, prior, proposed)
        stored = _archive_entries(target.read_bytes().decode("utf-8"))
        if stored.get(run_id) != digest:
            raise ValueError("archive publication readback changed")
    return {"path": str(target), "sha": digest}


def _normalize_for_hash(text: str) -> str:
    """Normalize text before hashing for dedup.

    - Strip trailing whitespace per line
    - Normalize line endings to \\n
    - Mask `archived:` timestamp field (changes each run)
    """
    text = text.replace("\r\n", "\n").replace("\r", "\n")
    lines = [line.rstrip() for line in text.split("\n")]
    normalized = "\n".join(lines)
    normalized = _ARCHIVED_LINE_RE.sub(r"\1<masked>", normalized)
    return normalized


def _content_hash(text: str) -> str:
    """Return sha256:<hex> of normalized text."""
    normalized = _normalize_for_hash(text)
    digest = hashlib.sha256(normalized.encode("utf-8")).hexdigest()
    return f"sha256:{digest}"


# ---------------------------------------------------------------------------
# Hash extraction from existing file
# ---------------------------------------------------------------------------

def _extract_hashes_from_file(path: Path) -> set[str]:
    """Extract all content_hash values from an existing briefings file."""
    hashes: set[str] = set()
    if not path.exists():
        return hashes
    try:
        content = path.read_text(encoding="utf-8")
        for m in re.finditer(r"^content_hash:\s*(sha256:[0-9a-f]+)", content, re.MULTILINE):
            hashes.add(m.group(1))
    except OSError:
        pass
    return hashes


# ---------------------------------------------------------------------------
# Observability helpers
# ---------------------------------------------------------------------------

def _write_audit_event(event: str, fields: dict) -> None:
    """Append a structured audit line to state/audit.md (best-effort, non-fatal)."""
    try:
        _AUDIT_LOG.parent.mkdir(parents=True, exist_ok=True)
        now = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        field_str = " | ".join(f"{k}:{v}" for k, v in fields.items())
        line = f"| {now} | {event} | {field_str} |\n"
        with _AUDIT_LOG.open("a", encoding="utf-8") as fh:
            fh.write(line)
    except Exception:  # noqa: BLE001
        pass


def _increment_health_counter(counter_key: str) -> None:
    """Increment a named counter in state/health-check.md (best-effort, non-fatal).

    Searches for a line matching `counter_key: <int>` and increments it.
    If not found, appends the counter at the end.
    """
    try:
        if not _HEALTH_CHECK.exists():
            return
        from lib.state_writer import read_versioned, write
        content, expected_token = read_versioned(_HEALTH_CHECK)
        if not content.startswith("---"):
            content = (
                "---\nschema_version: '1.0'\ndomain: health-check\n"
                "last_updated: 'unknown'\n---\n" + content
            )
        pattern = re.compile(r"^(" + re.escape(counter_key) + r":\s*)(\d+)", re.MULTILINE)
        m = pattern.search(content)
        if m:
            new_val = int(m.group(2)) + 1
            new_content = content[: m.start(2)] + str(new_val) + content[m.end(2):]
        else:
            # Append as a new counter line
            sep = "\n" if content.endswith("\n") else "\n\n"
            new_content = content + sep + f"{counter_key}: 1\n"
        write(
            _HEALTH_CHECK,
            new_content,
            domain="health-check",
            source="briefing_archive",
            expected_token=expected_token,
            pii_check=False,
            snapshot=_HEALTH_CHECK.resolve().is_relative_to(_CODE_ROOT),
        )
    except Exception:  # noqa: BLE001
        pass


# ---------------------------------------------------------------------------
# POSIX file locking
# ---------------------------------------------------------------------------

class _FileLock:
    """Context manager: exclusive POSIX flock (LOCK_EX) on a sidecar .lock file, or Windows sentinel.

    Uses a sidecar .lock file (not the target itself) to avoid creating or
    truncating the target file as a side-effect of acquiring the lock.
    """

    def __init__(self, path: Path) -> None:
        self._target = path
        if path.resolve().is_relative_to(_CODE_ROOT):
            from lib.local_paths import local_dir
            identity = hashlib.sha256(str(path.resolve()).encode("utf-8")).hexdigest()
            self._lock_path = local_dir() / "archive-locks" / f"{identity}.lock"
        else:
            self._lock_path = path.with_suffix(path.suffix + ".lock")
        self._lock_path.parent.mkdir(parents=True, exist_ok=True)
        self._fh = None
        self._lock = None
        self._use_sentinel = sys.platform == "win32"

    def __enter__(self) -> "_FileLock":
        self._lock_path.parent.mkdir(parents=True, exist_ok=True)
        if self._use_sentinel:
            from catchup_core.session_lock import SessionBusy, session_lock
            deadline = time.monotonic() + 30.0
            while time.monotonic() < deadline:
                lock = session_lock(self._lock_path)
                try:
                    lock.__enter__()
                    self._lock = lock
                    return self
                except SessionBusy:
                    time.sleep(0.1)
            raise TimeoutError(f"Could not acquire lock on {self._target} within 30 s")
        else:
            import fcntl  # noqa: PLC0415 — POSIX only
            # Lock the sidecar .lock file — NOT the target briefing file.
            # This prevents the lock from creating/truncating the target as a side effect.
            self._fh = open(self._lock_path, "a", encoding="utf-8")  # noqa: SIM115
            fcntl.flock(self._fh, fcntl.LOCK_EX)
        return self

    def __exit__(self, *_: object) -> None:
        if self._use_sentinel:
            if self._lock is not None:
                self._lock.__exit__(None, None, None)
        else:
            if self._fh is not None:
                import fcntl  # noqa: PLC0415
                fcntl.flock(self._fh, fcntl.LOCK_UN)
                self._fh.close()
                self._fh = None
                try:
                    self._lock_path.unlink(missing_ok=True)
                except OSError:
                    pass


# ---------------------------------------------------------------------------
# Security checks
# ---------------------------------------------------------------------------

def _run_injection_check(text: str) -> bool:
    """Return True if injection detected. Binary gate: any signal → True.

    Fail-closed: raises RuntimeError if the detector cannot be imported or
    raises an unexpected exception. This ensures injection-check failures
    block the write rather than silently pass potentially injected content.
    """
    try:
        sys.path.insert(0, str(_ARTHA_DIR / "scripts"))
        from lib.injection_detector import InjectionDetector  # noqa: PLC0415
        result = InjectionDetector().scan(text)
        return result.injection_detected
    except ImportError as exc:
        raise RuntimeError(f"Injection detector unavailable: {exc}") from exc
    except Exception as exc:  # noqa: BLE001
        raise RuntimeError(f"Injection check failed: {exc}") from exc


def _run_pii_warning(text: str, source: str) -> None:
    """Log a warning (non-blocking) if high-severity PII is detected."""
    try:
        import subprocess  # noqa: PLC0415
        result = subprocess.run(
            [sys.executable, str(_ARTHA_DIR / "scripts" / "pii_guard.py"), "scan"],
            input=text,
            capture_output=True,
            encoding="utf-8",
            env={**os.environ, "PYTHONIOENCODING": "utf-8"},
            timeout=10,
        )
        if result.returncode != 0:
            _write_audit_event(
                "briefing_pii_warning",
                {"source": source, "detail": result.stderr[:120].strip()},
            )
    except Exception:  # noqa: BLE001
        pass


# ---------------------------------------------------------------------------
# Public API
# ---------------------------------------------------------------------------

def ensure_coverage_line(
    text: str, line: str, *, replace_existing: bool = False,
) -> str:
    """Return ``text`` with a ``Coverage:`` line present (re-artha §6.7, WP-02).

    The line is inserted as the first body line (after any front matter).  An
    existing coverage line is left alone unless replacement is requested;
    replacement normalizes line endings before matching.
    """
    if replace_existing:
        text = _canonical_body(text)
    if _COVERAGE_HEADER_RE.search(text):
        if replace_existing:
            return _COVERAGE_HEADER_RE.sub(lambda _match: f"{line}\n", text)
        return text
    body_start = 0
    if text.startswith("---\n"):
        end = text.find("\n---\n", 4)
        if end != -1:
            body_start = end + len("\n---\n")
    head, body = text[:body_start], text[body_start:]
    return f"{head}{line}\n{body}" if head else f"{line}\n\n{body}"


def validate_composed_body(text: str, expected_coverage: str) -> dict[str, object]:
    """Validate composed Briefing bytes through the archive owner's gates."""
    if not isinstance(text, str) or not text.strip():
        raise ValueError("composed body is empty")
    if _run_injection_check(text):
        raise ValueError("composed body failed the injection gate")
    stripped = text.lstrip()
    if not stripped.startswith("#"):
        raise ValueError("composed body is not a Markdown Briefing")
    if expected_coverage.strip() not in text.splitlines():
        raise ValueError("composed body is missing the finalized Coverage line")
    return {
        "schema_version": 1,
        "owner": "briefing_archive.validate_composed_body",
        "valid": True,
        "coverage": expected_coverage.strip(),
    }


def _canonical_body(text: str) -> str:
    return text.replace("\r\n", "\n").replace("\r", "\n")


def _archive_run_record(run_id: str) -> dict | None:
    import checkpoint

    try:
        record = checkpoint.read_pipeline_progress()
    except (OSError, ValueError, TypeError, RuntimeError):
        return None
    return record if isinstance(record, dict) and record.get("run_id") == run_id else None


def _run_archive_date(record: dict | None) -> str | None:
    value = (record.get("local_date") or record.get("archive_date")) if record is not None else None
    if not isinstance(value, str):
        return None
    try:
        return value if date.fromisoformat(value).isoformat() == value else None
    except ValueError:
        return None


def _archive_entries(prior: str, bodies: dict[str, str] | None = None) -> dict[str, str]:
    entries = {}
    data = prior.encode("utf-8")
    position = 0
    while position < len(data):
        if data.startswith(b"---\n\n---\n", position):
            position += len(b"---\n\n")
        if not data.startswith(b"---\n", position):
            if data[position:].strip():
                raise ValueError("archive has an unrecognized entry")
            break
        header_end = data.find(b"\n---\n\n", position + 4)
        if header_end < 0:
            raise ValueError("archive entry has no complete header and body")
        header = data[position + 4:header_end]
        body_start = header_end + len(b"\n---\n\n")
        fields = {}
        for line in header.decode("utf-8").splitlines():
            key, colon, value = line.partition(":")
            if colon:
                fields[key] = value.strip()
        identity = fields.get("session_id")
        size_raw = fields.get("body_bytes")
        if size_raw is not None:
            if not size_raw.isdigit():
                raise ValueError("archive entry body length is invalid")
            size = int(size_raw)
            body = data[body_start:body_start + size]
            if len(body) != size:
                raise ValueError("archive entry body is torn")
            position = body_start + size
            if position < len(data) and data[position:position + 1] != b"\n":
                raise ValueError("archive entry framing is invalid")
            if position < len(data):
                position += 1
            while position < len(data) and data[position:position + 1] == b"\n":
                position += 1
        else:
            next_entry = data.find(b"\n\n---\n\n", body_start)
            if next_entry < 0:
                body = data[body_start:]
                position = len(data)
            else:
                body = data[body_start:next_entry]
                position = next_entry + len(b"\n\n")
        if identity is None:
            continue
        if not body.strip() or identity in entries:
            raise ValueError("archive entry has an empty body or duplicate identity")
        digest = fields.get("body_sha256")
        if digest is not None:
            if size_raw is None and not body.endswith(b"\n"):
                raise ValueError("archive entry body is torn")
            actual = hashlib.sha256(body).hexdigest()
            legacy = hashlib.sha256(body[:-1]).hexdigest() if size_raw is None else None
            if digest not in (actual, legacy):
                raise ValueError("archive entry body digest changed")
        elif fields.get("content_hash") != _content_hash(body.decode("utf-8").rstrip()):
            raise ValueError("archive entry legacy body digest changed")
        entries[identity] = digest or fields["content_hash"]
        if bodies is not None:
            bodies[identity] = body.decode("utf-8")
    return entries


def entry_text(path: Path, run_id: str, digest: str | None) -> str | None:
    """The archived text of this run, only if the recorded digest is its verified entry."""
    if not isinstance(digest, str):
        return None
    digest = digest.removeprefix("sha256:")
    if not re.fullmatch(r"[0-9a-f]{64}", digest) or not path.is_file():
        return None
    bodies: dict[str, str] = {}
    if _archive_entries(path.read_bytes().decode("utf-8"), bodies).get(run_id) != digest:
        return None
    return bodies[run_id]


def matches(path: Path, run_id: str, digest: str | None) -> bool:
    """Check that the recorded digest is the verified entry for this run."""
    return entry_text(path, run_id, digest) is not None


def _replace_archive(target: Path, prior: str | None, proposed: str) -> None:
    from lib.sync_conflicts import find_conflicts
    from lib.state_writer import _fsync_directory
    import tempfile

    if find_conflicts(target):
        raise ValueError("archive target has a conflict copy")
    if (target.read_bytes() if target.exists() else None) != (
        prior.encode("utf-8") if prior is not None else None
    ):
        raise ValueError("archive target changed before replacement")
    fd, temporary = tempfile.mkstemp(dir=target.parent, prefix=f".{target.name}-", suffix=".tmp")
    staged = Path(temporary)
    os.close(fd)
    try:
        with open(staged, "wb") as stream:
            stream.write(proposed.encode("utf-8"))
            stream.flush()
            os.fsync(stream.fileno())
        if staged.read_bytes() != proposed.encode("utf-8"):
            raise ValueError("archive staging readback changed")
        if find_conflicts(target):
            raise ValueError("archive target has a conflict copy")
        if (target.read_bytes() if target.exists() else None) != (
            prior.encode("utf-8") if prior is not None else None
        ):
            raise ValueError("archive target changed before replacement")
        os.replace(staged, target)
        _fsync_directory(target.parent)
        if target.read_bytes() != proposed.encode("utf-8"):
            raise ValueError("archive publication readback changed")
    finally:
        staged.unlink(missing_ok=True)


def save(
    text: str,
    *,
    source: str,
    runtime: Optional[str] = None,
    subject: Optional[str] = None,
    session_id: Optional[str] = None,
    briefing_format: Optional[str] = None,
    model_version: Optional[str] = None,
    run_id: Optional[str] = None,
    archive_date: Optional[str] = None,
) -> dict:
    """Write briefing text to briefings/YYYY-MM-DD.md.

    - Appends (with separator + per-entry frontmatter) if file for today exists.
    - Idempotent: if normalized SHA-256 already in today's file, returns skipped.
    - A checkpoint date binds the run.
    - Thread- and process-safe via exclusive file lock.
    - Returns JSON-serializable dict: {"status": "ok"|"skipped"|"failed", ...}

    Args:
        text:             Full briefing prose (required).
        source:           "telegram" | "vscode" | "email" | "mcp" | "interactive_cli"
        runtime:          LLM client identity: "vscode" | "gemini" | "claude" | "copilot".
                          Stamped by pipeline code from filename — not self-reported by
                          the model. Optional; omitted from frontmatter if None.
        subject:          Optional subject line for frontmatter.
        session_id:       Pipeline session ID; omitted when unavailable.
        briefing_format:  "flash" | "headline" | "standard" | "digest" | "deep" (optional).
        model_version:    LLM model version string (optional; omitted if None).
    """
    if not text or not text.strip():
        return {"status": "failed", "error": "empty text"}
    from planning_signals import check_final_text
    try:
        if _run_injection_check(text):
            _write_audit_event("briefing_injection_refused", {"source": source, "bytes": len(text)})
            return {"status": "failed", "error": "injection_detected"}
        check_final_text(text)
    except (ValueError, RuntimeError) as exc:
        return {"status": "failed", "error": str(exc)}
    if run_id is not None and session_id is not None and run_id != session_id:
        return {"status": "failed", "error": "archive identity disagrees"}
    session_id = run_id if run_id is not None else session_id
    record = _archive_run_record(session_id) if session_id is not None else None
    stored_date = _run_archive_date(record)
    if archive_date is not None and stored_date is not None and archive_date != stored_date:
        return {"status": "failed", "error": "archive date disagrees with run"}
    if archive_date is None:
        archive_date = stored_date
    managed = record is not None

    # ── 1. Security: injection gate ───────────────────────────────────────
    if _run_injection_check(text):
        _write_audit_event(
            "briefing_injection_refused",
            {"source": source, "bytes": len(text)},
        )
        return {"status": "failed", "error": "injection_detected"}

    # ── 2. Security: PII warning (non-blocking) ───────────────────────────
    _run_pii_warning(text, source)

    # ── 2b. Coverage line: what the last fetch did and did not check ──────
    if not managed:
        try:
            if session_id is None:
                coverage = "Coverage: unverified: no current pipeline run ID; no all-clear."
            else:
                from lib.connector_coverage import line_from_store
                coverage = line_from_store(current_run_id=session_id)
        except (OSError, ValueError, TypeError, AttributeError, RuntimeError, ImportError):
            coverage = "Coverage: unverified: Coverage verification failed; no all-clear."
        text = ensure_coverage_line(text, coverage, replace_existing=True)

    # ── 3. Resolve metadata ───────────────────────────────────────────────
    now_utc = datetime.now(timezone.utc)
    now_local = datetime.now()  # local time — "today" is user-local, not UTC
    today = archive_date or now_local.strftime("%Y-%m-%d")
    if archive_date is not None:
        try:
            if datetime.strptime(archive_date, "%Y-%m-%d").strftime("%Y-%m-%d") != archive_date:
                raise ValueError
        except ValueError:
            return {"status": "failed", "error": "invalid archive date"}
    archived_ts = now_utc.strftime("%Y-%m-%dT%H:%M:%SZ")

    if subject is None:
        day_name = now_local.strftime("%a %b %-d") if sys.platform != "win32" else now_local.strftime("%a %b %d").lstrip("0")
        subject = f"Artha Brief · {day_name}"

    if not managed:
        text = _canonical_body(text)
    content_hash = _content_hash(text)

    # ── 4. Ensure briefings/ dir ──────────────────────────────────────────
    _BRIEFINGS_DIR.mkdir(parents=True, exist_ok=True)
    target = _BRIEFINGS_DIR / f"{today}.md"

    # ── 5. Acquire exclusive lock then read-modify-write ──────────────────
    try:
        with _FileLock(target):
            # Idempotency check inside the lock
            prior = target.read_bytes().decode("utf-8") if target.exists() else None
            identities = _archive_entries(prior) if prior is not None and session_id is not None else {}
            if session_id is not None and session_id in identities:
                digest = hashlib.sha256(text.encode("utf-8")).hexdigest()
                if identities[session_id] not in (digest, content_hash):
                    raise ValueError("archive identity already has different bytes")
                return {"status": "skipped", "reason": "duplicate", "path": str(target)}
            existing_hashes = _extract_hashes_from_file(target)
            if session_id is None and content_hash in existing_hashes:
                return {
                    "status": "skipped",
                    "reason": "duplicate",
                    "path": str(target),
                }

            # Build per-entry frontmatter
            fm_lines = [
                "---",
                f"date: {today}",
                f"source: {source}",
                f"subject: {subject}",
                f"archived: {archived_ts}",
                "sensitivity: standard",
            ]
            if session_id is not None:
                fm_lines.append(f"session_id: {session_id}")
                fm_lines.append(f"body_sha256: {hashlib.sha256(text.encode('utf-8')).hexdigest()}")
                fm_lines.append(f"body_bytes: {len(text.encode('utf-8'))}")
            if runtime is not None:
                fm_lines.append(f"runtime: {runtime}")
            if briefing_format is not None:
                fm_lines.append(f"briefing_format: {briefing_format}")
            if model_version is not None:
                fm_lines.append(f"model_version: {model_version}")
            fm_lines.append(f"content_hash: {content_hash}")
            fm_lines.append("---")
            frontmatter = "\n".join(fm_lines) + "\n\n"

            if prior is not None:
                # Append with separator
                entry = f"\n\n---\n\n{frontmatter}{text.rstrip() if session_id is None else text}"
                if session_id is not None or not entry.endswith("\n"):
                    entry += "\n"
                proposed = prior + entry
            else:
                # Fresh file
                proposed = frontmatter + (text.rstrip() if session_id is None else text)
                if session_id is not None or not proposed.endswith("\n"):
                    proposed += "\n"
            _replace_archive(target, prior, proposed)
            bytes_written = target.stat().st_size
    except Exception as exc:  # noqa: BLE001
        err_msg = str(exc)
        _write_audit_event(
            "briefing_archive_failed",
            {"source": source, "error": err_msg[:120]},
        )
        _increment_health_counter("briefing_archive_failed")
        return {"status": "failed", "error": err_msg, "path": str(target)}

    # ── 6. Self-cleanup: delete vscode draft on success ──────────────────
    if source == "vscode" and run_id is None and not managed:
        try:
            _DRAFT_PATH.unlink(missing_ok=True)
        except OSError:
            pass  # Non-fatal; Step 18a cleanup handles it

    return {
        "status": "ok",
        "path": str(target),
        "bytes_written": bytes_written,
    }


# ---------------------------------------------------------------------------
# Preflight: garbage-collect stale drafts (called by preflight.py)
# ---------------------------------------------------------------------------

def gc_stale_drafts(max_age_seconds: int = 86400) -> int:
    """Delete tmp/briefing_draft.md if older than max_age_seconds (default 24h).

    Returns 1 if deleted, 0 if not present or not stale.
    Called by preflight.py to prevent PII persistence on repeated failures.
    """
    try:
        if not _DRAFT_PATH.exists():
            return 0
        age = time.time() - _DRAFT_PATH.stat().st_mtime
        if age > max_age_seconds:
            _DRAFT_PATH.unlink(missing_ok=True)
            _write_audit_event(
                "briefing_draft_gc",
                {"age_seconds": int(age), "path": str(_DRAFT_PATH)},
            )
            return 1
    except OSError:
        pass
    return 0
