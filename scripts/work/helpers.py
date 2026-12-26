"""scripts/work/helpers.py — Shared reading + formatting utilities for Work OS.

Extracted from work_reader.py (TD-2 decomposition, Phase 3).
Also imported by narrative_engine.py (D12 dedup).

These are pure functions with no mutable state. They read from state files
and the config directory using module-level path constants that respect the
project layout.

"""
from __future__ import annotations

import os
import re
import subprocess
import sys
import tempfile
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Optional

from lib.private_overrides import private_override

# ---------------------------------------------------------------------------
# Path constants (mirrors work_reader.py module-level constants)
# ---------------------------------------------------------------------------
_SCRIPTS_DIR = Path(__file__).resolve().parent.parent
_REPO_ROOT = _SCRIPTS_DIR.parent
_WORK_STATE_DIR = _REPO_ROOT / "state" / "work"
_CONFIG_DIR = _REPO_ROOT / "config"

_DEFAULT_STALENESS_HOURS = 18


def _program_structure_filename() -> str:
    stem = private_override("program_structure_stem", "")
    if isinstance(stem, str) and re.fullmatch(r"(?!work-)[a-z0-9][a-z0-9_-]*-program-structure", stem):
        return f"{stem}.md"
    return "program-structure.md"


@dataclass(frozen=True)
class WorkRecordAssessment:
    """Metadata-only status for one registry-owned Work record."""

    domain: str
    declared_protection: str
    resolved_authority: str
    observed_format: str
    availability: str
    recognized_provider: str
    verification_age: str


# ---------------------------------------------------------------------------
# Date / time helpers
# ---------------------------------------------------------------------------

def _parse_dt(dt_str: str) -> Optional[datetime]:
    if not dt_str:
        return None
    try:
        return datetime.fromisoformat(str(dt_str).replace("Z", "+00:00"))
    except (ValueError, TypeError):
        return None


def _age_str(dt: Optional[datetime]) -> str:
    if not dt or dt.tzinfo is None or dt.utcoffset() is None:
        return "unknown"
    delta = datetime.now(timezone.utc) - dt.astimezone(timezone.utc)
    if delta.total_seconds() < 0:
        return "unknown"
    hours = delta.total_seconds() / 3600
    if hours < 1:
        return f"{int(delta.total_seconds() / 60)}m ago"
    if hours < 24:
        return f"{int(hours)}h ago"
    return f"{int(hours / 24)}d ago"


def _age_hours(dt: Optional[datetime]) -> float:
    if not dt or dt.tzinfo is None or dt.utcoffset() is None:
        return 9999.0
    delta = datetime.now(timezone.utc) - dt.astimezone(timezone.utc)
    hours = delta.total_seconds() / 3600
    return hours if hours >= 0 else 9999.0


# ---------------------------------------------------------------------------
# State file readers
# ---------------------------------------------------------------------------

def _work_record_policies() -> dict[str, dict[str, Any]]:
    """Load registry-owned Work storage declarations without touching Work state."""
    import yaml  # type: ignore[import]  # noqa: PLC0415
    registry = yaml.safe_load(
        (_CONFIG_DIR / "domain_registry.yaml").read_text(encoding="utf-8")
    )
    if not isinstance(registry, dict) or not isinstance(registry.get("domains"), dict):
        raise ValueError("domain registry has no domains mapping")
    return {
        str(domain): dict(cfg)
        for domain, cfg in registry["domains"].items()
        if isinstance(cfg, dict) and cfg.get("command_namespace") == "work"
    }


def _work_record_policy(domain: str) -> dict[str, Any]:
    """Return the declared Work registry policy without touching Work state."""
    return _work_record_policies().get(domain, {})


def _work_domain_from_path(path: Path) -> str:
    name = path.name
    if name.endswith(".md.age"):
        return name[:-len(".md.age")]
    if name.endswith(".age"):
        return name[:-len(".age")]
    return path.stem


def _is_placeholder_work_text(text: str) -> bool:
    stripped = text.strip()
    body = stripped
    if body.startswith("---"):
        end = body.find("---", 3)
        if end > 0:
            body = body[end + 3:].strip()
    lowered = body.casefold()
    return (
            lowered.startswith("placeholder")
        or "populated by /work refresh" in lowered
        or "not yet populated" in lowered
        or "no data available" in lowered
    )


def _work_relative_path(cfg: dict[str, Any]) -> Path | None:
    """Return the exact registry path below state/work, rejecting ambiguous paths."""
    raw = str(cfg.get("state_file", "")).replace("\\", "/")
    declared = Path(raw)
    parts = declared.parts
    if (
        declared.is_absolute()
        or len(parts) < 3
        or parts[0] != "state"
        or parts[1] != "work"
        or ".." in parts
        or not parts[-1].startswith("work-")
    ):
        return None
    return Path(*parts[2:])


def _declared_work_target(path: Path, cfg: dict[str, Any]) -> Path | None:
    """Map a caller's Work path to the exact registry-declared member."""
    relative = _work_relative_path(cfg)
    if relative is None:
        return None
    parent_parts = relative.parent.parts
    supplied_parent_parts = path.parent.parts
    if (
        parent_parts
        and (
            len(supplied_parent_parts) < len(parent_parts)
            or supplied_parent_parts[-len(parent_parts):] != parent_parts
        )
    ):
        return None
    root = path.parent
    for _part in parent_parts:
        root = root.parent
    target = root / relative

    expected_names = {relative.name}
    if relative.name.endswith(".age"):
        expected_names.add(relative.name[:-len(".age")])
    if path.name not in expected_names:
        return None
    return target


def _work_path(path: Path) -> bool:
    try:
        target = path.resolve()
        if target.is_relative_to(_WORK_STATE_DIR.resolve()):
            return target != _WORK_STATE_DIR.resolve()
        parts = path.absolute().parts
        for index in range(len(parts) - 2):
            if parts[index].casefold() == "state" and parts[index + 1].casefold() == "work":
                root = Path(*parts[:index + 2])
                return target != root.resolve() and target.is_relative_to(root.resolve())
    except (OSError, RuntimeError):
        pass
    return False


def _work_named_path(path: Path) -> bool:
    normalized = str(path).replace("\\", "/").casefold()
    return path.name.casefold().startswith("work-") or "/state/work/" in normalized


def _decrypt_work_record(domain: str, path: Path) -> str:
    """Decrypt a Work-owned record in memory through the existing vault reader."""
    try:
        result = subprocess.run(  # noqa: S603
            [
                sys.executable,
                str(_SCRIPTS_DIR / "vault.py"),
                "read",
                domain,
                "--state-dir",
                str(path.parent),
            ],
            capture_output=True,
            text=True,
            timeout=15,
        )
    except (OSError, subprocess.TimeoutExpired):
        return ""
    return result.stdout if result.returncode == 0 else ""


def _resolve_work_record(path: Path) -> tuple[WorkRecordAssessment | None, str]:
    """Resolve Work storage policy and physical representation for one record."""
    domain = _work_domain_from_path(path)
    try:
        cfg = _work_record_policy(domain)
    except Exception:
        if _work_named_path(path):
            return WorkRecordAssessment(
                domain, "unknown", "unresolved", "unresolved",
                "policy-unavailable", "unknown", "unknown",
            ), ""
        return None, ""
    if not cfg:
        if _work_named_path(path):
            return WorkRecordAssessment(
                domain, "unknown", "unresolved", "unresolved",
                "policy-unavailable", "unknown", "unknown",
            ), ""
        return None, ""

    state_file = str(cfg.get("state_file", ""))
    requires_vault = cfg.get("requires_vault") is True
    relative = _work_relative_path(cfg)
    declared_target = _declared_work_target(path, cfg)
    declared_suffix_ok = state_file.endswith(".md.age") == requires_vault
    authority = "work" if (
        cfg.get("command_namespace") == "work"
        and relative is not None
        and declared_target is not None
        and declared_suffix_ok
    ) else "conflict"
    declared = "encrypted" if requires_vault else "plaintext"
    provider_values = cfg.get("requires_connectors") or []
    provider = ",".join(str(value) for value in provider_values) or "none"

    if authority == "conflict" or declared_target is None:
        return WorkRecordAssessment(
            domain, declared, "conflict", "unresolved",
            "policy-conflict", provider, "unknown",
        ), ""

    counterpart = (
        declared_target.with_suffix("")
        if declared_target.name.endswith(".age")
        else declared_target.with_name(declared_target.name + ".age")
    )
    try:
        from lib.sync_conflicts import ConflictScanUnknown, find_conflicts  # noqa: PLC0415
        conflicts = [
            conflict
            for candidate in dict.fromkeys((declared_target, counterpart))
            for conflict in find_conflicts(candidate)
        ]
    except (ConflictScanUnknown, OSError):
        return WorkRecordAssessment(
            domain, declared, authority, "unresolved",
            "conflict-status-unresolved", provider, "unknown",
        ), ""
    if conflicts:
        return WorkRecordAssessment(
            domain, declared, authority, "conflict-copy",
            "policy-conflict", provider, "unknown",
        ), ""

    target_exists = declared_target.is_file()
    counterpart_exists = counterpart.is_file()
    if counterpart_exists:
        return WorkRecordAssessment(
            domain, declared, authority, "dual", "policy-conflict", provider, "unknown"
        ), ""
    if requires_vault:
        if not target_exists:
            return WorkRecordAssessment(
                domain, declared, authority, "missing", "missing", provider, "unknown"
            ), ""
        text = _decrypt_work_record(domain, declared_target)
        if not text:
            return WorkRecordAssessment(
                domain, declared, authority, "ciphertext", "inaccessible", provider, "unknown"
            ), ""
        observed = "ciphertext"
    else:
        if not target_exists:
            return WorkRecordAssessment(
                domain, declared, authority, "missing", "missing", provider, "unknown"
            ), ""
        try:
            text = declared_target.read_text(encoding="utf-8")
        except OSError:
            return WorkRecordAssessment(
                domain, declared, authority, "plaintext", "inaccessible", provider, "unknown"
            ), ""
        observed = "plaintext"

    if _is_placeholder_work_text(text):
        return WorkRecordAssessment(
            domain, declared, authority, observed, "placeholder", provider, "unknown"
        ), ""

    frontmatter = _frontmatter_from_text(text)
    body = _body_from_text(text)
    if frontmatter is None or (frontmatter.get("domain") and frontmatter["domain"] != domain):
        return WorkRecordAssessment(
            domain, declared, authority, observed, "malformed", provider, "unknown"
        ), text
    if not body:
        return WorkRecordAssessment(
            domain, declared, authority, observed, "metadata-only", provider, "unknown"
        ), text
    last = _parse_dt(str(frontmatter.get("last_updated", "")))
    age = _age_str(last) if last else "unknown"
    availability = "verified-decryptable" if requires_vault else "available"
    return WorkRecordAssessment(
        domain, declared, authority, observed, availability, provider, age
    ), text


def _assess_work_record(path: Path) -> WorkRecordAssessment | None:
    """Return metadata-only status while discarding any resolved private text."""
    status, _text = _resolve_work_record(path)
    return status


def _read_work_record_text(path: Path) -> str | None:
    """Read a registry-owned Work record, or return ``None`` for unmanaged paths."""
    if path.name in {"work-summary.md", "program-structure.md"} or re.fullmatch(
        r"(?!work-)[a-z0-9][a-z0-9_-]*-program-structure\.md", path.name
    ):
        if not _work_path(path):
            return ""
        from lib import work_publication  # noqa: PLC0415
        try:
            raw = work_publication.read_bytes(path)
        except work_publication.WorkPublicationBlocked:
            return ""
        return work_publication.decode(raw) if raw is not None else ""
    status, text = _resolve_work_record(path)
    if status is None:
        return None
    allowed = {"available", "verified-decryptable", "metadata-only"}
    if status.declared_protection == "plaintext":
        allowed.add("malformed")
    return text if status.availability in allowed else ""


def work_record_assessments(state_dir: Path) -> list[WorkRecordAssessment]:
    """Return metadata-only custody assessments for all registered Work records."""
    assessments = []
    try:
        policies = _work_record_policies()
    except Exception:
        return assessments
    for domain, cfg in sorted(policies.items()):
        relative = _work_relative_path(cfg)
        if relative is None:
            continue
        status = _assess_work_record(state_dir / relative)
        if status is not None:
            assessments.append(status)
    return assessments


def _frontmatter_from_text(text: str) -> dict[str, Any] | None:
    if not text.startswith("---"):
        return None
    end = text.find("---", 3)
    if end <= 0:
        return None
    try:
        import yaml  # type: ignore[import]  # noqa: PLC0415
        value = yaml.safe_load(text[3:end])
    except Exception:
        return None
    return dict(value) if isinstance(value, dict) else None


def _body_from_text(text: str) -> str:
    if text.startswith("---"):
        end = text.find("---", 3)
        if end > 0:
            return text[end + 3:].strip()
    return text.strip()


def _read_frontmatter(path: Path) -> dict[str, Any]:
    """Parse YAML frontmatter from a Markdown state file."""
    managed = _read_work_record_text(path)
    if managed is not None:
        return _frontmatter_from_text(managed) or {}
    if not path.exists():
        return {}
    try:
        text = path.read_text(encoding="utf-8")
        return _frontmatter_from_text(text) or {}
    except OSError:
        pass
    return {}


def _read_body(path: Path) -> str:
    """Return Markdown body (after frontmatter) of a state file."""
    managed = _read_work_record_text(path)
    if managed is not None:
        return _body_from_text(managed)
    if not path.exists():
        return ""
    try:
        return _body_from_text(path.read_text(encoding="utf-8"))
    except OSError:
        return ""


def _goal_ids(goal: dict[str, Any]) -> tuple[str, ...]:
    """Return explicit Work Goal identifiers, never title-derived keywords."""
    values = (
        goal.get("id"),
        goal.get("goal_id"),
        goal.get("work_goal_id"),
    )
    return tuple(dict.fromkeys(
        str(value).strip() for value in values
        if isinstance(value, (str, int)) and str(value).strip()
    ))


def _evidence_matches_goal(goal: dict[str, Any], evidence: str) -> bool:
    """Require structured Goal ID attribution or a confirmed link."""
    identifiers = _goal_ids(goal)
    for identifier in identifiers:
        escaped = re.escape(identifier)
        attributed = re.search(
            rf"(?<![a-z0-9_])"
            rf"(?:goal(?:[_ ]id)?s?|work[_ ]goal[_ ]id|tag|tags)"
            rf"\s*[:=]\s*[\[(]?\s*(?:goal(?:[_ ]id)?\s*[:=]\s*)?"
            rf"{escaped}(?![a-z0-9_-])",
            evidence,
            flags=re.IGNORECASE,
        )
        if attributed:
            return True

    linked_values = identifiers
    title = goal.get("title")
    if isinstance(title, str) and title.strip():
        linked_values += (title.strip(),)
    for value in linked_values:
        token = str(value).casefold()
        escaped = re.escape(token)
        confirmed = re.search(
            rf"(?<![a-z0-9_])"
            rf"(?:confirmed[_ ]goal(?:[_ ]id|[_ ]link)?|linked[_ ]goal"
            rf"|confirmed[_ ]link|work[_ ]goal[_ ]id|goal[_ ]id)"
            rf"\s*[:=]\s*{escaped}"
            rf"(?![a-z0-9_-])",
            evidence,
            flags=re.IGNORECASE,
        )
        if confirmed:
            return True
    return False


def _extract_section(body: str, heading: str) -> str:
    """Extract content under a ## heading until next ## heading."""
    lines = body.split("\n")
    capture = False
    result = []
    target = heading.strip("# ").lower()
    for line in lines:
        if line.startswith("## "):
            section_name = line.strip("# ").lower()
            if target in section_name:
                capture = True
                continue
            elif capture:
                break
        elif capture:
            result.append(line)
    return "\n".join(result).strip()


# ---------------------------------------------------------------------------
# Formatting / display helpers
# ---------------------------------------------------------------------------

def _staleness_header(fm: dict[str, Any], label: str = "work data") -> str:
    """Return staleness warning if data is old (§3.8).

    Deprecated: prefer _quality_header(path, domain) for domain-aware scoring.
    Kept for backward compatibility — callers not yet migrated to _quality_header.
    """
    last = _parse_dt(str(fm.get("last_updated", "")))
    if last is None or last.tzinfo is None or last.utcoffset() is None:
        return f"⚠ {label} freshness is unknown (missing or invalid last_updated) — run /work refresh\n\n"
    hours = _age_hours(last)
    if hours > _DEFAULT_STALENESS_HOURS:
        return f"⚠ {label} is stale ({_age_str(last)}) — run /work refresh or check /work health\n\n"
    return ""


def _path_age_str(path: Path) -> str:
    """Human-readable recorded age; copying a file does not refresh its data."""
    fm = _read_frontmatter(path)
    last = _parse_dt(str(fm.get("last_updated", "")))
    return _age_str(last)


def _quality_header(path: Path, domain: str, label: str = "work data") -> str:
    """Domain-aware quality caveat string. Replaces flat 18h _staleness_header().

    Returns empty string for PASS, caveat for WARN/STALE_SERVE, guidance for REFUSE.
    Lazy-imports dq_gate to avoid circular dependency (N1).
    """
    try:
        import lib.dq_gate as dq  # noqa: PLC0415
        from lib.knowledge_graph import (  # noqa: PLC0415
            _DQ_GATE_PASS,
            _DQ_GATE_WARN,
            _DQ_GATE_STALE_SERVE,
        )
        score = dq.file_quality(path, domain)
        if score >= _DQ_GATE_PASS:
            return ""
        age = _path_age_str(path)
        if score >= _DQ_GATE_WARN:
            return f"⚠ {label} is {age} old\n\n"
        if score >= _DQ_GATE_STALE_SERVE:
            return (
                f"⚠ Serving cached {label} (last updated {age} ago). "
                "Run /work refresh for current state.\n\n"
            )
        return (
            f"❌ {label} is too stale to serve reliably. "
            "Run /work refresh to update.\n\n"
        )
    except Exception:
        # Fall back to flat staleness check on any import or scoring failure
        fm = _read_frontmatter(path)
        return _staleness_header(fm, label)


def _program_staleness_hours() -> float:
    """Return recorded program metrics age, or 9999 for missing/invalid freshness."""
    program = _WORK_STATE_DIR / _program_structure_filename()
    if not program.exists():
        return 9999.0
    fm = _read_frontmatter(program)
    last = _parse_dt(str(fm.get("last_updated", "")))
    return _age_hours(last)


def _program_staleness_advisory() -> str:
    """Age warning for the program structure file; the work map gives its own warnings and replaces it."""
    if (_WORK_STATE_DIR / "work-map.yaml").exists():
        return ""
    hours = _program_staleness_hours()
    label = private_override("work_program_label", "") or "Program"
    summary = _read_frontmatter(_WORK_STATE_DIR / "work-summary.md")
    providers = summary.get("providers_used")
    degraded = summary.get("degraded_providers") or []
    kusto_unavailable = (
        isinstance(providers, list) and "kusto" not in providers
        or isinstance(degraded, list) and any(
            str(provider).startswith("kusto") for provider in degraded
        )
    )
    if hours == 9999 and kusto_unavailable:
        return f"{label} metrics unavailable: Kusto provider unavailable"
    if hours > _DEFAULT_STALENESS_HOURS:
        if hours == 9999:
            if not (_WORK_STATE_DIR / _program_structure_filename()).exists():
                return ""
            return f"{label} data freshness is unknown — run `work refresh` for current metrics"
        days = int(hours / 24)
        age = f"{days}d" if days >= 1 else f"{int(hours)}h"
        return f"💡 {label} metrics are {age} old — run `/work refresh` for Kusto-live data"
    return ""


def _freshness_footer(domains: list[str]) -> str:
    """Build §3.8 data freshness footer."""
    ages = []
    stale = False
    required = {"work-calendar", "work-comms", "work-projects"}
    stamps = {}
    for domain in domains:
        fm = _read_frontmatter(_WORK_STATE_DIR / f"{domain}.md")
        last = _parse_dt(str(fm.get("last_updated", "")))
        if last and last.tzinfo is not None and last.utcoffset() is not None:
            stamps[domain] = last
    if "work-summary" in stamps and required.issubset(stamps):
        # The summary is derived; an older generation must not hide fresh required data.
        if stamps["work-summary"] < min(stamps[domain] for domain in required):
            domains = [domain for domain in domains if domain != "work-summary"]
    for domain in domains:
        fm = _read_frontmatter(_WORK_STATE_DIR / f"{domain}.md")
        last = _parse_dt(str(fm.get("last_updated", "")))
        if last:
            ages.append(f"{domain.split('-')[1]}: {_age_str(last)}")
            if _age_hours(last) > _DEFAULT_STALENESS_HOURS:
                stale = True
    # Include program staleness advisory if relevant
    program_note = _program_staleness_advisory()
    lines = []
    lines.append("\n" + "─" * 42)
    if ages:
        lines.append("_Data freshness: " + " | ".join(ages) + "_")
    else:
        lines.append("_Data freshness: unknown — run `/work refresh`_")
    if stale:
        lines.append("⚠ Data is stale — run /work refresh or check /work health")
    if program_note:
        lines.append(program_note)
    lines.append("")
    return "\n".join(lines)


# ---------------------------------------------------------------------------
# Pre-answer quality gate — pure function, called before every read-path cmd
# ---------------------------------------------------------------------------

def _pre_answer_quality_gate(
    sections: list[tuple[str, "Path", str]],  # [(section_name, file_path, domain), ...]
) -> "tuple[Any, dict[str, str]]":
    """Compute per-section quality before serving a multi-domain command.

    NEVER BLOCKS. Pure function — no side effects except gate log.

    Returns (worst_verdict, {section_name: caveat_string}).
    Callers are responsible for appending caveats to their output sections.
    Callers still serve sections that pass; only REFUSE sections are omitted.
    """
    import lib.dq_gate as dq  # noqa: PLC0415
    from lib.knowledge_graph import (  # noqa: PLC0415
        _DQ_GATE_PASS, _DQ_GATE_WARN, _DQ_GATE_STALE_SERVE,
    )

    section_verdicts: list[int] = []
    section_caveats: dict[str, str] = {}

    for section_name, path, domain in sections:
        p = Path(path) if not isinstance(path, Path) else path
        score = dq.file_quality(p, domain)

        if score >= _DQ_GATE_PASS:
            verdict = dq.QualityVerdict.PASS
        elif score >= _DQ_GATE_WARN:
            verdict = dq.QualityVerdict.WARN
            age = _path_age_str(p)
            section_caveats[section_name] = f"⚠ {section_name} data is {age} old"
        elif score >= _DQ_GATE_STALE_SERVE:
            verdict = dq.QualityVerdict.STALE_SERVE
            age = _path_age_str(p)
            section_caveats[section_name] = (
                f"⚠ {section_name}: serving cached data (last updated {age} ago). "
                "Run /work refresh for current state."
            )
        else:
            verdict = dq.QualityVerdict.REFUSE
            section_caveats[section_name] = (
                f"❌ {section_name}: data too stale to serve. "
                "Run /work refresh to update."
            )

        section_verdicts.append(verdict.value)
        dq._log_gate_decision(
            section=section_name, path=p, domain=domain,
            score=score, verdict=verdict,
        )

    worst_value = min(section_verdicts) if section_verdicts else dq.QualityVerdict.REFUSE.value
    return dq.QualityVerdict(worst_value), section_caveats


def _dfs_label(score: Optional[int]) -> str:
    if score is None:
        return "—"
    if score >= 80:
        return f"✅ {score}/100"
    if score >= 60:
        return f"⚠ {score}/100"
    return f"🔴 {score}/100"


def _boundary_label(score: Optional[float]) -> str:
    if score is None:
        return "—"
    s = int(score)
    if s >= 80:
        return f"✅ {s}/100"
    if s >= 60:
        return f"⚠ {s}/100"
    return f"🔴 {s}/100"


# ---------------------------------------------------------------------------
# Profile loader
# ---------------------------------------------------------------------------

def _load_profile() -> dict[str, Any]:
    """Load user profile work section."""
    try:
        from lib.config_loader import load_config  # noqa: PLC0415
        return load_config("user_profile")
    except Exception:
        return {}


# ---------------------------------------------------------------------------
# Atomic write utilities (Sprint 0 prerequisite — reflection-loop.md §3.1.3)
# ---------------------------------------------------------------------------

def write_state_atomic(path: Path, content: str) -> None:
    """Write content to path atomically via tmp-validate-rename.

    1. Write to a temporary file in the SAME directory (critical for
       os.replace() to work on all platforms — cross-device rename fails).
    2. Validate YAML frontmatter if content starts with '---'.
    3. Rename tmp → target using os.replace() (NOT os.rename()).

    os.replace() is used because:
    - On POSIX: os.rename() and os.replace() both overwrite atomically.
    - On Windows: os.rename() RAISES FileExistsError if the target exists.
      os.replace() overwrites atomically on all platforms.
    """
    from catchup_core.session_lock import require_active_installation, session_lock  # noqa: PLC0415

    target = Path(path)
    local = Path(os.environ.get("ARTHA_LOCAL_DIR") or Path.home() / ".artha-local").expanduser()
    require_active_installation(target, local)
    from lib import work_publication  # noqa: PLC0415
    if work_publication.covers(target):
        if content.startswith("---"):
            _validate_frontmatter(content)
        work_publication.publish({target: work_publication.encode(content)}, legacy=_enrollment_changed)
        return
    with session_lock(local / "installation.lock"):
        target.parent.mkdir(parents=True, exist_ok=True)
        tmp_fd, tmp_path = tempfile.mkstemp(
            dir=target.parent, suffix=".tmp", prefix=".reflect-"
        )
        try:
            with os.fdopen(tmp_fd, "w", encoding="utf-8") as f:
                f.write(content.replace("\r\n", "\n"))  # avoid CR CR LF from text-mode translation on Windows
                f.flush()
                os.fsync(f.fileno())
            if content.startswith("---"):
                _validate_frontmatter(content)
            os.replace(tmp_path, target)  # Atomic on all platforms
            if os.name != "nt":
                directory = os.open(target.parent, os.O_RDONLY)
                try:
                    os.fsync(directory)
                finally:
                    os.close(directory)
        except Exception:
            try:
                os.unlink(tmp_path)
            except OSError:
                pass
            raise


def _enrollment_changed() -> None:
    raise RuntimeError("Work enrollment changed during write; nothing was written")


def _validate_frontmatter(content: str) -> None:
    """Raise ValueError if YAML frontmatter is malformed."""
    import yaml  # noqa: PLC0415
    parts = content.split("---", 2)
    if len(parts) < 3:
        raise ValueError("Malformed YAML frontmatter: missing closing '---'")
    yaml.safe_load(parts[1])  # Raises yaml.YAMLError on invalid YAML
