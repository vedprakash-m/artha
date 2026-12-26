#!/usr/bin/env python3
"""Deterministic FR-41 Ambient Intent Buffer helpers.

This module is the code fallback for ``config/Artha.md`` Step 8t. It keeps
planning-signal reads, validation, seeding, offer selection, skip handling, and
materialization idempotent so repeated agent/tool calls cannot duplicate state.
It also assembles deterministic conflict, trade-off, correction and quiet-state
assessments for Briefing planning.
"""
from __future__ import annotations

import argparse
import os
import re
import shutil
import subprocess
import sys
from copy import deepcopy
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from hashlib import sha256
from pathlib import Path
from typing import Any

import yaml
from lib.local_paths import audit_log_path
from lib.private_overrides import private_override

ARTHA_DIR = Path(__file__).resolve().parent.parent
STATE_DIR = ARTHA_DIR / "state"
SIGNALS_FILE = STATE_DIR / "planning_signals.md"
SCENARIOS_FILE = STATE_DIR / "scenarios.md"
DECISIONS_FILE = STATE_DIR / "decisions.md"
GOALS_FILE = STATE_DIR / "goals.md"
OPEN_ITEMS_FILE = STATE_DIR / "open_items.md"
AUDIT_FILE = audit_log_path()

ARCHETYPE_THRESHOLDS = {
    "deadline": 1,
    "opportunity": 2,
    "pattern": 3,
    "conflict": 2,
    "goal_drift": 1,
}
VALID_CANDIDATES = {"scenario", "decision", "sprint"}
EVIDENCE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}: [^—\n]{1,32} — .{1,60}$")
GOAL_DRIFT_IDS = {"G-004", "G-005"}


def compose(run, draft_text, open_items, connectors, outside_changes) -> str:
    """Build the code-written block, model draft and Coverage in that order."""
    if isinstance(open_items, (str, Path)):
        path = Path(open_items)
        open_items = _parse_open_item_blocks(path.read_text(encoding="utf-8")) if path.exists() else []
    elif isinstance(open_items, dict):
        open_items = open_items.get("items", open_items)
        if isinstance(open_items, dict):
            open_items = [dict(item, id=key) if isinstance(item, dict) else {"id": key, "description": item}
                          for key, item in open_items.items()]
    today = _parse_date(run.get("local_date")) or date.today()
    groups = {"Overdue": [], "P0": [], "Due within seven days": [], "Planning follow-ups": []}
    seen = set()
    for item in open_items or []:
        if not isinstance(item, dict) or not _briefing_item_open(item):
            continue
        identifier = str(item.get("id") or "")
        if identifier and identifier in seen:
            continue
        if identifier:
            seen.add(identifier)
        description = str(item.get("description") or item.get("title") or "").strip()
        if not description:
            continue
        deadline = _parse_date(item.get("deadline") or item.get("due"))
        days = (deadline - today).days if deadline else None
        label = f"{identifier} {description}".strip()
        if days is not None and days < 0:
            groups["Overdue"].append((days, label))
        if str(item.get("priority") or "").upper() == "P0":
            groups["P0"].append((days if days is not None else 9999, label))
        if days is not None and 0 <= days <= 7:
            groups["Due within seven days"].append((days, label))
        if item.get("planning_followup") is True or str(item.get("planning_followup")).lower() == "true":
            groups["Planning follow-ups"].append((days if days is not None else 9999, label))
    lines = ["## Must appear"]
    for name, items in groups.items():
        if not items:
            continue
        items.sort()
        if name == "Due within seven days" and str(run.get("briefing_format") or run.get("format") or "").lower() in {
            "flash", "headline", "digest",
        } and len(items) > 1:
            shown = [items[0][1], f"and {len(items) - 1} more due"]
        else:
            shown = [item[1] for item in items]
        lines.extend([f"### {name}", *(f"- {item}" for item in shown)])
    if not any(groups.values()):
        lines.append("No urgent Open Items.")
    connectors = connectors or {}
    if isinstance(connectors, list):
        connectors = {str(item.get("name") or item.get("connector") or ""): item
                      for item in connectors if isinstance(item, dict)}
    gaps, blind = [], []
    from lib.connector_coverage import SKIPPED_STATUSES, skipped_text
    skipped = {}
    statuses = [str((result.get("status") if isinstance(result, dict) else result) or "unavailable").lower()
                for result in connectors.values()]
    attempted = [status for status in statuses if status not in {"expected_skip", "skipped", *SKIPPED_STATUSES}]
    unread = bool(attempted) and not set(attempted) & {
        "complete", "complete_with_held", "ok", "success", "succeeded", "empty", "capped", "truncated", "partial",
    }
    if unread:
        lines.insert(1, "**No Connector could be read.** Nothing new was checked; "
                        "this Briefing shows only what is already saved.")
    for name, result in sorted(connectors.items()):
        if not isinstance(result, dict):
            result = {"status": result}
        status = str(result.get("status") or "unavailable").lower()
        if status in SKIPPED_STATUSES:
            skipped[name] = status
            continue
        detail = str(result.get("error") or result.get("reason") or "").strip()
        if status in {"capped", "truncated", "partial"}:
            since = result.get("since") or result.get("behind_since") or result.get("fetched_through")
            detail = f"behind since {since}" if since else (detail or "behind since unknown")
        held = result.get("held")
        if status == "complete_with_held":
            blind.append(f"{name}: read; {held} held by your mail rules")
            gaps.append(f"{name} read, {held} held by your mail rules")
            continue
        if type(held) is int and held > 0:
            detail = f"{held} held" + (f"; {detail}" if detail else "")
            blind.append(f"{name}: {status}" + (f" ({detail})" if detail else ""))
        elif status not in {"complete", "ok", "success", "succeeded", "empty", "expected_skip", "skipped"}:
            blind.append(f"{name}: {status}" + (f" ({detail})" if detail else ""))
        if status not in {"complete", "ok", "success", "succeeded", "empty", "expected_skip", "skipped"}:
            gaps.append(f"{name} {status}" + (f" ({detail})" if detail else ""))
        elif type(held) is int and held > 0:
            gaps.append(f"{name}: {held} held")
    warnings = run.get("warnings", []) if isinstance(run, dict) else []
    if warnings:
        from state_guard import warning_message
        lines.extend(["### Backup warnings", *(f"- {warning_message(item)}" for item in warnings)])
    if blind:
        lines.extend(["### Blind Connectors", *(f"- {item}" for item in blind)])
    gmail = connectors.get("gmail")
    senders = gmail.get("held_senders") if isinstance(gmail, dict) else None
    if senders:
        lines.append("### Held Gmail by sender domain (approve the ones that you want read)")
        lines.extend(f"- {row['domain']}: {row['count']} ({row['why']})" for row in senders[:15])
        if len(senders) > 15:
            lines.append(f"- {len(senders) - 15} more domains: {sum(row['count'] for row in senders[15:])}")
    if isinstance(outside_changes, dict):
        outside_changes = [f"{name} (unprotected)" if detail is True or detail == "unprotected" else name
                           for name, detail in outside_changes.items()]
    for name in outside_changes or []:
        lines.append(f"- {name}" if name.endswith(".") else f"- {name} changed outside this Catch-up.")
    if not isinstance(draft_text, str):
        raise ValueError("Briefing draft must be text")
    from lib.briefing_archive import _COVERAGE_HEADER_RE
    draft = _COVERAGE_HEADER_RE.sub("", draft_text.replace("\r\n", "\n").replace("\r", "\n")).strip()
    stopped = run.get("stopped_early") if isinstance(run, dict) else None
    if stopped:
        lines.append(f"- {stopped}")
    coverage = "Coverage: " + ("; ".join(gaps) if gaps else "all required sources checked"
                               if len(connectors) > len(skipped) else "no required source scopes configured")
    if skipped:
        coverage += f"; {skipped_text(skipped)}"
    if not gaps:
        coverage += "."
    return "\n".join(lines) + ("\n\n" + draft if draft else "") + "\n\n" + coverage + "\n"


def check_final_text(text) -> None:
    if not isinstance(text, str) or not text.strip():
        raise ValueError("Briefing text is empty")
    if re.search(r"(?im)^(?:audience|scope):\s*(?!personal\b).+$|"
                 r"\[(?:src|scope):\s*work(?:[:\]])|"
                 r"^#{1,6}\s+work(?:\s|$)|^work(?:\s+briefing)?\s*:", text):
        raise ValueError("Briefing contains bytes outside the personal audience")
    try:
        import pii_guard
        from lib.injection_detector import InjectionDetector

        pii_found, found_types = pii_guard.scan_document(text)
        if pii_found:
            raise ValueError(f"PII scan refused the Briefing: {sorted(found_types)}")
        if InjectionDetector().scan(text).injection_detected:
            raise ValueError("content safety scan refused the Briefing")
    except (ImportError, AttributeError) as exc:
        raise RuntimeError("required Briefing scanner is unavailable") from exc


def _briefing_item_open(item):
    return str(item.get("status") or "open").lower() not in {
        "done", "completed", "executed", "closed", "resolved", "cancelled", "canceled", "deferred", "snoozed",
    }


def backup_lookup():
    """A check that the newest snapshot, verified in full, holds exactly this version of a State File."""
    import state_guard

    # Older snapshots can rotate away, so they are not counted.
    snapshots = state_guard.list_snapshots()
    members = {}
    if snapshots:
        try:
            if state_guard._verify_snapshot(snapshots[-1], decrypt=False)[0] == 0:
                members = state_guard._manifest(snapshots[-1])["files"]
        except (OSError, ValueError, KeyError, TypeError, AttributeError):
            pass

    def holds(name: str, digest: str | None) -> bool:
        return digest is not None and (members.get(name.removeprefix("state/")) or {}).get("sha256") == digest

    return holds


def compare_state(run, root) -> list[str]:
    """Name outside changes and deletions, including changed files absent from the backup."""
    import hashlib
    import state_guard
    from lib.state_writer import _token_for_bytes

    root = Path(root)
    holds = backup_lookup()
    started = run.get("start_digests") or {}
    during_start = set(run.get("changed_during_start") or ())
    writes = {os.path.normcase(name): entry for name, entry in (run.get("writes") or {}).items()}
    names = {os.path.normcase(name): name for name in [*(run.get("writes") or {}), *started, *sorted(during_start)]}
    if run.get("history_done"):  # a repeated finish must not report its own records
        for name in ("state/catch_up_runs.yaml", "state/health-check.md"):
            names.pop(os.path.normcase(name), None)
    changed = []
    present: dict[str, tuple[int, str]] = {}  # position in ``changed``, digest
    for key, name in sorted(names.items()):
        digest = started.get(name)
        write = writes.get(key) or {}
        path = root / name
        current_bytes = path.read_bytes() if path.is_file() else None
        current = None if current_bytes is None else hashlib.sha256(current_bytes).hexdigest()
        revision = write.get("revision")
        if name not in during_start:
            if revision:  # the run wrote it, so compare with what the run left behind
                if current_bytes is not None and _token_for_bytes(path, current_bytes).revision == revision:
                    continue
            elif current == digest or (write.get("result") == "saved" and current == write.get("intent_sha")):
                continue
        if current is None:
            # The version that was lost: what the run saved, else what ``start`` last saw.
            lost = write.get("intent_sha") if revision or write.get("result") in {"saved", "uncertain"} else digest
            changed.append(f"{name}{'' if holds(name, lost) else ' (unprotected)'} was deleted outside this Catch-up.")
        else:
            present[name] = (len(changed), current)
            changed.append(name)
    # Back up outside edits before the Briefing says whether the backup holds them.
    if any(not holds(name, current) for name, (_at, current) in present.items()):
        try:
            state_guard.snapshot(root / "state", include_work=False)
        except (OSError, RuntimeError, ValueError):
            pass  # the check below then reports them as unprotected
        holds = backup_lookup()
    for name, (at, current) in present.items():
        changed[at] = (f"{name} changed outside this Catch-up; included in this backup."
                       if holds(name, current) else f"{name} (unprotected)")
    return changed


def finish_text(run, draft_text, root, *, open_items=None, connectors=None) -> str:
    """Finish steps 1 and 2, before archive or records can be touched."""
    import checkpoint

    checkpoint.require_current(run["run_id"])
    root = Path(root)
    outside = compare_state(run, root)
    if open_items is None:
        open_items = root / "state" / "open_items.md"
    if connectors is None:
        connectors = run.get("connectors") or {}
    text = compose(run, draft_text, open_items, connectors, outside)
    check_final_text(text)
    return text


class PlanningSignalError(RuntimeError):
    """Raised when validation or materialization cannot proceed safely."""


@dataclass
class SignalDocument:
    frontmatter: dict[str, Any]
    body: str

    @property
    def signals(self) -> list[dict[str, Any]]:
        signals = self.frontmatter.setdefault("signals", [])
        if not isinstance(signals, list):
            raise PlanningSignalError("planning_signals.md frontmatter signals must be a list")
        return signals


def _today() -> str:
    return date.today().isoformat()


def _planning_review_deadline(days: int = 7) -> str:
    return (date.today() + timedelta(days=days)).isoformat()


def _split_frontmatter(content: str) -> tuple[dict[str, Any], str]:
    if not content.startswith("---"):
        return {}, content
    end = content.find("\n---", 3)
    if end == -1:
        return {}, content
    fm_text = content[3:end].strip()
    body = content[end + 4 :]
    loaded = yaml.safe_load(fm_text) or {}
    if not isinstance(loaded, dict):
        raise PlanningSignalError("YAML frontmatter must be a mapping")
    return loaded, body


def _assemble(frontmatter: dict[str, Any], body: str) -> str:
    text = yaml.dump(frontmatter, allow_unicode=True, sort_keys=False, default_flow_style=False)
    return f"---\n{text}---\n{body.lstrip()}"


def _atomic_write(path: Path, content: str) -> None:
    from lib.state_writer import write_current

    path.parent.mkdir(parents=True, exist_ok=True)
    write_current(path, content, domain="planning_signals", source="planning_signals")


def _safe_load_file(path: Path) -> tuple[dict[str, Any], str]:
    if not path.exists():
        return {}, ""
    return _split_frontmatter(path.read_text(encoding="utf-8"))


def _audit(action: str, signal_id: str, result: str, audit_file: Path | None = None) -> None:
    audit_file = audit_file or AUDIT_FILE
    audit_file.parent.mkdir(parents=True, exist_ok=True)
    audit_file.open("a", encoding="utf-8").write(
        f"{datetime.now().isoformat(timespec='seconds')} | Step 8t | {action} | {signal_id} | {result}\n"
    )


def _snapshot(path: Path) -> Path | None:
    if not path.exists():
        return None
    script = ARTHA_DIR / "scripts" / "backup.py"
    if script.exists() and path.is_relative_to(ARTHA_DIR):
        result = subprocess.run(
            [sys.executable, str(script), "file-snapshot", str(path)],
            cwd=ARTHA_DIR,
            text=True,
            capture_output=True,
            env={**os.environ, "ARTHA_NO_REEXEC": "1"},
        )
        if result.returncode != 0:
            raise PlanningSignalError(result.stderr.strip() or result.stdout.strip())
        return Path(str(path) + ".pre-write.bak")
    bak = Path(str(path) + ".pre-write.bak")
    shutil.copy2(path, bak)
    return bak


def load(path: Path = SIGNALS_FILE) -> SignalDocument:
    if not path.exists():
        fm = {
            "schema_version": 1,
            "domain": "planning_signals",
            "last_updated": _today(),
            "sensitivity": "medium",
            "encrypted": False,
            "next_signal_id": "SIG-001",
            "token_estimate": 0,
            "signals": [],
            "archive": [],
        }
        return SignalDocument(fm, "# Planning Signals\n")

    fm, body = _safe_load_file(path)
    # Accept the draft spec's body-level YAML shape, then normalize to
    # frontmatter so existing Artha state tooling can always load it.
    if "signals" not in fm and body.strip():
        try:
            body_yaml = yaml.safe_load(body) or {}
        except yaml.YAMLError:
            body_yaml = {}
        if isinstance(body_yaml, dict) and isinstance(body_yaml.get("signals"), list):
            fm["signals"] = body_yaml["signals"]
            body = "# Planning Signals\n"
    fm.setdefault("schema_version", 1)
    fm.setdefault("domain", "planning_signals")
    fm.setdefault("sensitivity", "medium")
    fm.setdefault("encrypted", False)
    fm.setdefault("next_signal_id", _next_signal_id(fm.get("signals", [])))
    fm.setdefault("token_estimate", 0)
    fm.setdefault("signals", [])
    fm.setdefault("archive", [])
    return SignalDocument(fm, body or "# Planning Signals\n")


def validate(doc: SignalDocument, today: date | None = None) -> list[str]:
    errors: list[str] = []
    last_updated = doc.frontmatter.get("last_updated")
    updated = _parse_date(last_updated)
    if updated is None or updated.isoformat() != str(last_updated):
        errors.append("last_updated must be a valid YYYY-MM-DD date")
    elif updated > (today or date.today()):
        errors.append("last_updated cannot be in the future")
    signals = doc.signals
    active = [s for s in signals if not s.get("materialized")]
    if len(active) > 15:
        errors.append("more than 15 active non-materialized planning signals")

    seen_ids: set[str] = set()
    seen_keys: set[tuple[str, str]] = set()
    for idx, signal in enumerate(signals):
        prefix = f"signals[{idx}]"
        for field in (
            "id", "entity_key", "text", "domain", "archetype", "first_detected",
            "last_seen", "detection_count", "materialized",
            "materialization_threshold", "evidence", "candidate_type",
            "candidate_title",
        ):
            if field not in signal:
                errors.append(f"{prefix}.{field} missing")
        sid = str(signal.get("id", ""))
        if not re.fullmatch(r"SIG-\d{3}", sid):
            errors.append(f"{prefix}.id must match SIG-NNN")
        if sid in seen_ids:
            errors.append(f"{prefix}.id duplicate: {sid}")
        seen_ids.add(sid)
        key = (str(signal.get("domain", "")), str(signal.get("entity_key", "")))
        if key in seen_keys:
            errors.append(f"{prefix}.entity_key duplicate in domain: {key}")
        seen_keys.add(key)
        archetype = signal.get("archetype")
        if archetype not in ARCHETYPE_THRESHOLDS:
            errors.append(f"{prefix}.archetype invalid: {archetype}")
        candidate = signal.get("candidate_type")
        if candidate not in VALID_CANDIDATES:
            errors.append(f"{prefix}.candidate_type invalid: {candidate}")
        if archetype == "deadline" and not signal.get("deadline_date"):
            errors.append(f"{prefix}.deadline_date required for deadline archetype")
        evidence = signal.get("evidence", [])
        if not isinstance(evidence, list):
            errors.append(f"{prefix}.evidence must be a list")
            continue
        if len(evidence) > 5:
            errors.append(f"{prefix}.evidence exceeds 5 entries")
        for ev in evidence:
            if not isinstance(ev, str) or len(ev) > 80 or not EVIDENCE_RE.match(ev):
                errors.append(f"{prefix}.evidence invalid canonical entry: {ev!r}")
    return errors


def normalize_evidence(evidence: str, observed_on: str | None = None, source: str = "state") -> str:
    """Return canonical evidence format without preserving raw source text."""
    if EVIDENCE_RE.match(evidence) and len(evidence) <= 80:
        return evidence
    day = observed_on or _today()
    summary = re.sub(r"\s+", " ", evidence).strip()
    summary = summary.replace("—", "-")
    if len(summary) > 60:
        summary = summary[:57].rstrip() + "..."
    src = re.sub(r"[^A-Za-z0-9_.-]", "", source)[:32] or "state"
    entry = f"{day}: {src} — {summary}"
    if len(entry) > 80:
        entry = entry[:77].rstrip() + "..."
    return entry


def save(doc: SignalDocument, path: Path = SIGNALS_FILE) -> None:
    if "last_updated" not in doc.frontmatter:
        doc.frontmatter["last_updated"] = _today()
    errors = validate(doc)
    if errors:
        raise PlanningSignalError("; ".join(errors))
    content = _assemble(doc.frontmatter, doc.body)
    doc.frontmatter["token_estimate"] = _scan_token_estimate(doc.signals)
    doc.frontmatter["last_updated"] = _today()
    content = _assemble(doc.frontmatter, doc.body)
    yaml.safe_load(content.split("---", 2)[1])
    _atomic_write(path, content)


def archive_old_materialized(doc: SignalDocument, today: date | None = None) -> int:
    """Move materialized signals older than 90 days into the archive list."""
    today = today or date.today()
    archive = doc.frontmatter.setdefault("archive", [])
    if not isinstance(archive, list):
        raise PlanningSignalError("planning_signals.md archive must be a list")
    retained: list[dict[str, Any]] = []
    moved = 0
    for signal in doc.signals:
        materialized_on = _parse_date(signal.get("materialization_date"))
        if signal.get("materialized") and materialized_on and (today - materialized_on).days > 90:
            archive.append(signal)
            _audit("signal_archived", str(signal.get("id")), "older_than_90d")
            moved += 1
        else:
            retained.append(signal)
    doc.frontmatter["signals"] = retained
    return moved


def _scan_token_estimate(signals: list[dict[str, Any]]) -> int:
    """Estimate briefing-time Step 8t scan cost, not full file storage size."""
    scan_lines = []
    for signal in signals:
        if signal.get("materialized"):
            continue
        threshold = signal.get("materialization_threshold") or signal.get("threshold")
        scan_lines.append(
            f"{signal.get('id')} {signal.get('domain')} {signal.get('candidate_type')} "
            f"{signal.get('candidate_title')} {signal.get('detection_count')}/{threshold}"
        )
    return max(1, len("\n".join(scan_lines)) // 4)


def _next_signal_id(signals: list[dict[str, Any]]) -> str:
    highest = 0
    for signal in signals:
        match = re.fullmatch(r"SIG-(\d{3})", str(signal.get("id", "")))
        if match:
            highest = max(highest, int(match.group(1)))
    return f"SIG-{highest + 1:03d}"


def seed(path: Path = SIGNALS_FILE, *, config_dir: str | None = None) -> int:
    doc = load(path)
    by_key = {(s.get("domain"), s.get("entity_key")): s for s in doc.signals}
    created = 0
    seeds = private_override("planning_seed_signals", [], config_dir)
    if not isinstance(seeds, list):
        raise PlanningSignalError("planning_seed_signals must be a list")
    for seed_signal in seeds:
        if not isinstance(seed_signal, dict) or not all(
            isinstance(seed_signal.get(field), str) and seed_signal[field].strip()
            for field in ("id", "domain", "entity_key")
        ):
            raise PlanningSignalError("planning_seed_signals requires an id, domain and entity_key per signal")
        key = (seed_signal["domain"], seed_signal["entity_key"])
        if key in by_key:
            existing = by_key[key]
            for field, value in seed_signal.items():
                existing.setdefault(field, deepcopy(value))
        else:
            doc.signals.append(deepcopy(seed_signal))
            _audit("signal_created", seed_signal["id"], "seeded")
            created += 1
    doc.frontmatter["next_signal_id"] = _next_signal_id(doc.signals)
    archive_old_materialized(doc)
    save(doc, path)
    return created


def observe(
    *,
    domain: str,
    entity_key: str,
    text: str,
    archetype: str,
    candidate_type: str,
    candidate_title: str,
    evidence: str,
    source: str = "state",
    observed_on: str | None = None,
    deadline_date: str | None = None,
    path: Path = SIGNALS_FILE,
) -> str:
    """Create or update one signal by exact ``domain + entity_key``.

    This is Step 8t's deterministic fallback for new evidence. It increments
    ``detection_count`` only when a new canonical evidence entry is appended.
    """
    if archetype not in ARCHETYPE_THRESHOLDS:
        raise PlanningSignalError(f"invalid archetype: {archetype}")
    if candidate_type not in VALID_CANDIDATES:
        raise PlanningSignalError(f"invalid candidate_type: {candidate_type}")
    if archetype == "deadline":
        deadline = _parse_date(deadline_date)
        now = date.fromisoformat(observed_on or _today())
        if not deadline or deadline < now or deadline > now + timedelta(days=60):
            raise PlanningSignalError("deadline signals require deadline_date within 60 days")

    doc = load(path)
    entry = normalize_evidence(evidence, observed_on, source)
    key = (domain, entity_key)
    signal = next((s for s in doc.signals if (s.get("domain"), s.get("entity_key")) == key), None)
    if signal is None:
        signal_id = str(doc.frontmatter.get("next_signal_id") or _next_signal_id(doc.signals))
        signal = {
            "id": signal_id,
            "entity_key": entity_key,
            "text": text,
            "domain": domain,
            "archetype": archetype,
            "first_detected": observed_on or _today(),
            "last_seen": observed_on or _today(),
            "detection_count": 1,
            "materialized": False,
            "materialization_threshold": ARCHETYPE_THRESHOLDS[archetype],
            "evidence": [entry],
            "candidate_type": candidate_type,
            "candidate_title": candidate_title,
            "skip_count": 0,
        }
        if deadline_date:
            signal["deadline_date"] = deadline_date
        doc.signals.append(signal)
        doc.frontmatter["next_signal_id"] = _next_signal_id(doc.signals)
        _audit("signal_created", signal_id, "observed")
    else:
        signal_id = str(signal["id"])
        evidence_list = signal.setdefault("evidence", [])
        if entry not in evidence_list:
            evidence_list.append(entry)
            signal["evidence"] = evidence_list[-5:]
            signal["detection_count"] = int(signal.get("detection_count") or 0) + 1
            signal["last_seen"] = observed_on or _today()
            _audit("evidence_appended", signal_id, "ok")
    archive_old_materialized(doc)
    save(doc, path)
    return str(signal["id"])


def _parse_date(value: Any) -> date | None:
    try:
        return date.fromisoformat(str(value))
    except (TypeError, ValueError):
        return None


def active_signals_are_stale(doc: SignalDocument, today: date | None = None) -> bool:
    if not any(not signal.get("materialized") for signal in doc.signals):
        return False
    today = today or date.today()
    updated = _parse_date(doc.frontmatter.get("last_updated"))
    return updated is None or updated > today or (today - updated).days >= 2


def _copy_by_id(items: list[dict[str, Any]]) -> tuple[list[dict[str, Any]], dict[str, dict[str, Any]]]:
    copied = deepcopy(items)
    return copied, {
        str(item.get("id")): item
        for item in copied
        if item.get("id") is not None
    }


def _source_id(item: dict[str, Any], fallback: str | None = None) -> str | None:
    for key in ("source_id", "source_ref", "source_reference", "reference"):
        if key in item:
            value = item[key]
            return value if isinstance(value, str) and value else None
    if item.get("id") is not None:
        return str(item["id"])
    return fallback


def _apply_owner_corrections(
    index: dict[str, dict[str, Any]],
    corrections: list[dict[str, Any]],
) -> dict[str, dict[str, str]]:
    applied: dict[str, dict[str, str]] = {}
    for correction in corrections:
        target = index.get(str(correction.get("target_id") or ""))
        if target is None or not correction.get("field"):
            continue
        field = str(correction["field"])
        target[field] = deepcopy(correction.get("value"))
        source = str(correction.get("source") or "correction")
        applied.setdefault(str(target["id"]), {})[field] = source
    return applied


def _item_is_active(item: dict[str, Any]) -> bool:
    return str(item.get("status") or "").casefold() not in {
        "completed",
        "executed",
        "closed",
        "resolved",
        "cancelled",
    }


def assess_planning_context(
    *,
    constraints: list[dict[str, Any]],
    goals: list[dict[str, Any]] | None = None,
    signals: list[dict[str, Any]] | None = None,
    corrections: list[dict[str, Any]] | None = None,
    quiet: bool = False,
    delivery_complete: bool = True,
    source_statuses: list[dict[str, Any]] | None = None,
    expected_pages: int | None = None,
    delivered_pages: int | None = None,
    expected_page_ids: list[str] | None = None,
    delivered_page_ids: list[str] | None = None,
    assembly_complete: bool = True,
    run_id: str | None = None,
    attempt: int | None = None,
    coverage_path: Path | None = None,
    delivery_receipt: Any = None,
    expected_body_sha256: str | None = None,
    expected_page_count: int | None = None,
    expected_body: str | None = None,
) -> dict[str, Any]:
    """Build a deterministic O9 planning assessment from synthetic or bound facts."""
    delivery_reasons: list[str] = []
    signal_input = signals or []
    correction_input = corrections or []
    constraint_items, constraint_index = _copy_by_id(constraints)
    goal_items, goal_index = _copy_by_id(goals or [])
    signal_items, signal_index = _copy_by_id(signal_input)
    all_index = {**constraint_index, **goal_index, **signal_index}
    applied = _apply_owner_corrections(all_index, correction_input)

    constraint_ids = [
        str(item["id"]) for item in constraint_items if item.get("id") is not None
    ]
    deferred_goals = [
        str(goal["id"])
        for goal in goal_items
        if goal.get("id") is not None
        and (
            goal.get("deferred") is True
            or str(goal.get("status") or "").casefold() == "deferred"
        )
    ]
    aged_commitments = [
        str(item["id"])
        for item in constraint_items
        if item.get("aged") is True and item.get("id") is not None
    ]
    unavailable_sources = sorted(
        str(source.get("id") or "unknown")
        for source in source_statuses or []
        if str(source.get("status") or "").casefold() in {
            "unavailable",
            "failed",
            "missing",
        }
    )
    if not assembly_complete:
        delivery_complete = False
    elif expected_pages is not None and delivered_pages is not None:
        delivery_complete = delivery_complete and expected_pages == delivered_pages
    elif expected_page_ids is not None and delivered_page_ids is not None:
        delivery_complete = delivery_complete and set(expected_page_ids) == set(delivered_page_ids)
    incomplete_reasons = [
        *((delivery_reasons or ["partial delivery"]) if not delivery_complete else []),
        *(f"source unavailable: {source}" for source in unavailable_sources),
    ]
    if quiet and not incomplete_reasons and not any(
        bool(item.get("required")) and _item_is_active(item)
        for item in [*constraint_items, *goal_items]
    ):
        return {
            "mode": "quiet",
            "constraints": constraint_ids,
            "goals": [],
            "deferred_goals": [],
            "conflicts": [],
            "warnings": [],
            "decision": None,
            "trade_off": None,
            "next_decision": None,
            "uncertainty": [],
            "complete": True,
            "incomplete_reasons": [],
            "aged_commitments": aged_commitments,
            "quiet_claim": True,
        }

    active_ids = {
        item_id
        for item_id, item in {**constraint_index, **goal_index}.items()
        if _item_is_active(item)
    }
    resolved_ids = {
        target_id
        for target_id in applied
        if str(all_index[target_id].get("urgency") or "").casefold() in {
            "resolved",
            "none",
            "low",
        }
    }
    active_ids -= resolved_ids

    conflicts: list[dict[str, Any]] = []
    seen: set[tuple[str, str]] = set()
    for item in constraint_items:
        source_id = str(item.get("id") or "")
        if source_id not in active_ids:
            continue
        for target in item.get("conflicts_with") or []:
            target_id = str(target)
            if target_id not in active_ids:
                continue
            pair = tuple(sorted((source_id, target_id)))
            if pair in seen:
                continue
            seen.add(pair)
            conflicts.append({"left": pair[0], "right": pair[1], "support": [source_id]})

    uncertainty: list[str] = []
    for signal in signal_items:
        signal_id = str(signal.get("id") or "signal")
        if (
            str(signal.get("confidence") or "").casefold() in {"low", "weak"}
            or str(signal.get("status") or "").casefold() == "inferred"
        ) and any(str(target) in active_ids or str(target) in applied for target in signal.get("conflicts_with") or []):
            uncertainty.append(
                f"{signal_id} is a weak or inferred signal; the authored context was preserved"
            )

    first = conflicts[0] if conflicts else None
    next_action = next(
        (
            str(goal.get("next_action"))
            for goal in goal_items
            if (
                first
                and (
                    str(goal.get("id")) in {first["left"], first["right"]}
                    or bool(
                        set(goal.get("conflicts_with") or [])
                        & {first["left"], first["right"]}
                    )
                )
            )
            and str(goal.get("next_action_status") or "").casefold() == "pending"
            and goal.get("next_action")
        ),
        None,
    )
    trade_off = None
    if first:
        labels = []
        for item_id in (first["left"], first["right"]):
            labels.append(str(all_index[item_id].get("label") or item_id))
        trade_off = f"Preserve {labels[0]} while reconciling {labels[1]}."

    normalized_goals = [
        {
            "id": str(goal["id"]),
            "status": goal.get("status"),
            "metric": deepcopy(goal.get("metric")),
            "next_action": goal.get("next_action"),
            "next_action_status": goal.get("next_action_status"),
            "deferred": bool(
                goal.get("deferred") is True
                or str(goal.get("status") or "").casefold() == "deferred"
            ),
            **({"source_id": _source_id(goal)} if _source_id(goal) else {}),
            **({"owner": goal["owner"]} if "owner" in goal else {}),
            **({"comparison": deepcopy(goal.get("comparison"))}
               if "comparison" in goal or "metric" in goal else {}),
            **({"corrections": applied[str(goal["id"])]} if str(goal["id"]) in applied else {}),
        }
        for goal in goal_items
        if goal.get("id") is not None
    ]
    owners = {
        str(item["id"]): item["owner"]
        for item in [*constraint_items, *goal_items]
        if item.get("id") is not None and "owner" in item
    }
    return {
        "mode": "incomplete" if incomplete_reasons else "active",
        "constraints": constraint_ids,
        "goals": normalized_goals,
        "deferred_goals": deferred_goals,
        "conflicts": conflicts,
        "warnings": [
            f"Unresolved planning conflict: {conflict['left']} and {conflict['right']}"
            for conflict in conflicts
        ],
        "decision": (
            f"Resolve {first['left']} and {first['right']}" if first is not None else None
        ),
        "trade_off": trade_off,
        "next_decision": next_action,
        "uncertainty": uncertainty,
        "complete": not incomplete_reasons,
        "incomplete_reasons": incomplete_reasons,
        "aged_commitments": aged_commitments,
        "quiet_claim": False,
        **({"owners": owners} if owners else {}),
        **({"corrections": applied} if applied else {}),
    }














def _mandatory_evidence(evidence: dict[str, dict[str, Any]]) -> set[str]:
    mandatory = set()
    for reference, record in evidence.items():
        fields = record.get("fields") or {}
        if not isinstance(fields, dict):
            fields = {}
        required = record.get("required", fields.get("required"))
        if required is True or any(record.get(key) is True for key in ("critical", "overdue", "aged", "must_surface")):
            mandatory.add(reference)
        elif required is None and record.get("claims"):
            mandatory.add(reference)
    return mandatory


def _audience_value(
    evidence: dict[str, dict[str, Any]], destination: str | None, field: str, value: Any,
    source_id: str | None = None, revoked_references: set[str] | None = None,
    *, chunk_id: str | None = None,
) -> bool:
    if not destination or not source_id or source_id in (revoked_references or set()):
        return False
    aliases = {"owners": "owner", "next_actions": "next_action", "next_decision": "next_action",
               "corrections": "correction", "chunks": "chunk"}
    field = aliases.get(field, field)
    record = evidence.get(source_id)
    if (not isinstance(record, dict) or record.get("reference", source_id) != source_id
            or record.get("permitted") is not True or not record.get("revision")
            or record.get("revoked") is True or record.get("superseded_by")
            or destination not in (record.get("audiences") or [])):
        return False
    fields = record.get("fields") or {}
    if not isinstance(fields, dict):
        fields = {}
    field_audiences = record.get("field_audiences") or {}
    if isinstance(field_audiences, dict) and field in field_audiences:
        if destination not in field_audiences[field]:
            return False
    if field == "chunk":
        return _chunk_attested(record, fields, value, chunk_id, destination)
    for candidate in (fields.get(field), record.get(field)):
        if isinstance(candidate, dict) and "value" in candidate:
            if "audiences" in candidate and destination not in candidate["audiences"]:
                continue
            candidate = candidate["value"]
        if candidate == value and candidate is not None:
            return True
    if field == "correction" and value in {"correction", "owner_correction"}:
        return True
    return False


def _attestation_audience(attestation: dict[str, Any], destination: str | None) -> bool:
    for key in ("audiences", "audience"):
        if key in attestation:
            if not destination:
                return False
            allowed = attestation[key]
            if isinstance(allowed, str):
                if destination != allowed:
                    return False
            elif not isinstance(allowed, (list, tuple, set)) or destination not in allowed:
                return False
    return True


def _chunk_attested(
    record: dict[str, Any], fields: dict[str, Any], value: Any, chunk_id: str | None,
    destination: str | None = None,
) -> bool:
    if not isinstance(value, str):
        return False
    digest = sha256(value.encode("utf-8")).hexdigest()
    for candidate in (fields.get("chunk"), record.get("chunk")):
        if candidate == value:
            return True
        if isinstance(candidate, dict):
            if not _attestation_audience(candidate, destination):
                continue
            if candidate.get("text") == value or candidate.get("digest") == digest or candidate.get("sha256") == digest:
                return True
            if candidate.get("id", candidate.get("chunk_id")) == chunk_id and chunk_id and candidate.get("value") == value:
                return True
    chunks = fields.get("chunks", record.get("chunks"))
    if isinstance(chunks, dict):
        chunks = [dict(item, id=key) if isinstance(item, dict) else {"id": key, "text": item}
                  for key, item in chunks.items()]
    if isinstance(chunks, list):
        for item in chunks:
            if item == value or item == digest:
                return True
            if isinstance(item, dict) and (
                _attestation_audience(item, destination) and (
                    item.get("text") == value or item.get("digest") == digest or item.get("sha256") == digest
                    or (chunk_id and item.get("id", item.get("chunk_id")) == chunk_id and item.get("value") == value)
                )
            ):
                return True
    digests = fields.get("chunk_digests", record.get("chunk_digests"))
    if isinstance(digests, (list, set, tuple)) and digest in digests:
        return True
    if isinstance(digests, dict):
        for key, attestation in digests.items():
            if isinstance(attestation, dict):
                if _attestation_audience(attestation, destination) and (
                    attestation.get("digest", attestation.get("sha256")) == digest
                ):
                    return True
            elif (key == chunk_id and attestation == digest) or (key == digest and attestation is True) or attestation == digest:
                return True
    claims = record.get("claims")
    return isinstance(claims, list) and any(
        isinstance(claim, dict) and _attestation_audience(claim, destination)
        and (claim.get("text") == value or claim.get("text_digest") == digest)
        for claim in claims
    )


def _filter_planning_audience(
    planning: dict[str, Any], evidence: dict[str, dict[str, Any]], destination: str | None,
    revoked_references: set[str] | None = None, constraints: list[dict[str, Any]] | None = None,
    goals: list[dict[str, Any]] | None = None, corrections: list[dict[str, Any]] | None = None,
) -> tuple[dict[str, Any], bool]:
    withheld = False
    missing = object()
    items = {str(item.get("id")): item for item in [*(constraints or []), *(goals or [])]
             if item.get("id") is not None}
    correction_sources = {
        (str(item.get("target_id")), str(item.get("field"))): (
            _source_id(item, str(item.get("target_id"))) if any(
                key in item for key in ("source_id", "source_ref", "source_reference", "reference")
            ) else (item.get("source") if item.get("source") in evidence else str(item.get("target_id") or ""))
        )
        for item in corrections or [] if item.get("target_id") and item.get("field")
    }
    dynamic = {"owner", "owners", "next_action", "next_actions", "next_decision",
               "correction", "corrections", "metric", "comparison", "trade_off"}
    statuses = {"active", "pending", "completed", "proposed", "executed", "confirmed",
                "inferred", "closed", "resolved", "cancelled", "deferred"}

    def source(item_id: str | None) -> str | None:
        return _source_id(items[item_id]) if item_id in items else item_id

    def allowed(key: str, value: Any, item_id: str | None = None) -> bool:
        if key == "trade_off":
            match = re.fullmatch(r"Preserve (.+) while reconciling (.+)\.", value)
            if not match or not planning.get("conflicts"):
                return False
            pair = planning["conflicts"][0]
            return all(_audience_value(evidence, destination, "label", label, source(item), revoked_references)
                       for label, item in zip(match.groups(), (pair["left"], pair["right"])))
        return _audience_value(evidence, destination, key, value, source(item_id), revoked_references)

    def filter_value(key: str, value: Any, item_id: str | None = None) -> Any:
        nonlocal withheld
        if value is None:
            return None
        if key in {"owners", "corrections"} and isinstance(value, dict):
            result = {}
            for target, item in value.items():
                filtered = filter_value("owner" if key == "owners" else "correction", item, target)
                if filtered is not missing:
                    result[target] = filtered
            return result
        if key == "correction" and isinstance(value, dict):
            result = {}
            for field, item in value.items():
                correction_source = correction_sources.get((item_id, field), item_id)
                if not _audience_value(evidence, destination, "correction", item, correction_source,
                                       revoked_references):
                    withheld = True
                    continue
                result[field] = item
            return result if result else missing
        if key == "goals" and isinstance(value, list):
            result = []
            for item in value:
                filtered = filter_value(key, item, item.get("id"))
                if filtered is not missing:
                    result.append(filtered)
            return result
        if key in {"status", "next_action_status"} and isinstance(value, str) and value in statuses:
            return value
        if key == "source_id" and value not in evidence:
            return missing
        if key in dynamic and not allowed(key, value, item_id):
            withheld = True
            return missing
        if isinstance(value, dict):
            return {k: filtered for k, v in value.items()
                    if (filtered := filter_value(k, v, item_id)) is not missing}
        if isinstance(value, list):
            return [filtered for item in value if (filtered := filter_value(key, item, item_id)) is not missing]
        return value

    result = {}
    for key, value in planning.items():
        item_id = None
        if key == "next_decision" and planning.get("goals"):
            item_id = next((goal["id"] for goal in planning["goals"]
                            if goal.get("next_action") == value), None)
        filtered = filter_value(key, value, item_id)
        if key == "corrections" and not filtered:
            filtered = missing
        if filtered is not missing:
            result[key] = filtered
    return result, withheld


def _threshold_met(signal: dict[str, Any], today: date) -> bool:
    if signal.get("materialized"):
        return False
    snoozed = _parse_date(signal.get("snoozed_until"))
    if snoozed and snoozed > today:
        return False
    if signal.get("archetype") == "deadline":
        deadline = _parse_date(signal.get("deadline_date"))
        if not deadline or deadline < today or deadline > today + timedelta(days=60):
            return False
    threshold = int(signal.get("materialization_threshold") or ARCHETYPE_THRESHOLDS[signal["archetype"]])
    return int(signal.get("detection_count") or 0) >= threshold


def _signal_exists_in_target(signal: dict[str, Any], target: Path) -> bool:
    if not target.exists():
        return False
    fm, _body = _safe_load_file(target)
    sig_id = signal.get("id")
    title = str(signal.get("candidate_title", "")).casefold()
    for key in ("scenarios", "decision_links", "sprints"):
        for item in fm.get(key, []) or []:
            if item.get("signal_ref") == sig_id:
                return True
            if title and str(item.get("title", "")).casefold() == title:
                return True
    return False


def ready_offers(path: Path = SIGNALS_FILE, limit: int = 1) -> list[dict[str, Any]]:
    doc = load(path)
    today = date.today()
    candidates = [s for s in doc.signals if _threshold_met(s, today)]
    target_by_type = {"scenario": SCENARIOS_FILE, "decision": DECISIONS_FILE, "sprint": GOALS_FILE}
    filtered = [
        s for s in candidates
        if not _signal_exists_in_target(s, target_by_type[str(s.get("candidate_type"))])
    ]
    filtered.sort(key=lambda s: (-int(s.get("detection_count") or 0), str(s.get("first_detected") or "")))
    for signal in filtered[:limit]:
        _audit("threshold_evaluated", str(signal["id"]), "ready")
        _audit("materialization_offered", str(signal["id"]), "ok")
    return deepcopy(filtered[:limit])


def _load_target(
    path: Path, domain: str, default_key: str
) -> tuple[dict[str, Any], str, object]:
    from lib.state_writer import create_if_absent_token, read_versioned
    from lib.state_frontmatter import split_frontmatter

    if path.exists():
        content, token = read_versioned(path)
        parts = split_frontmatter(content)
        if parts is None:
            fm, body = {}, content
        else:
            fm = yaml.safe_load(parts.metadata) or {}
            body = parts.body
            if not isinstance(fm, dict):
                raise PlanningSignalError(f"{path.name} frontmatter must be a mapping")
    else:
        fm, body = {}, ""
        token = create_if_absent_token(path)
    fm.setdefault("schema_version", "1.0")
    fm.setdefault("domain", domain)
    fm.setdefault("last_updated", _today())
    fm.setdefault("sensitivity", "medium")
    fm.setdefault("encrypted", False)
    fm.setdefault(default_key, [])
    if not isinstance(fm[default_key], list):
        raise PlanningSignalError(f"{path.name}.{default_key} must be a list")
    return fm, body, token


def _write_validated_target(
    path: Path, fm: dict[str, Any], body: str, expected_token: object
) -> None:
    from lib.state_writer import write

    content = _assemble(fm, body)
    try:
        yaml.safe_load(content.split("---", 2)[1])
        result = write(
            path,
            content,
            domain=fm["domain"],
            source="planning_signals",
            expected_token=expected_token,
            pii_check=False,
            snapshot=Path(path).resolve().is_relative_to(ARTHA_DIR),
        )
        if not result.success:
            raise PlanningSignalError(f"State File write refused for {path.name}")
        _safe_load_file(path)
    except Exception as exc:
        raise PlanningSignalError(f"post-write validation failed for {path.name}: {exc}") from exc


def _next_oi_id(content: str) -> str:
    highest = 0
    for match in re.finditer(r"\bOI-(\d{3})\b", content):
        highest = max(highest, int(match.group(1)))
    return f"OI-{highest + 1:03d}"


def _open_item_has_source_ref(content: str, source_ref: str) -> bool:
    blocks = re.split(r"\n(?=- id: OI-)", content)
    for block in blocks:
        if f"source_ref: {source_ref}" in block and re.search(r"^\s*status:\s*open\s*$", block, re.MULTILINE):
            return True
    return False


def _append_open_item(open_items_file: Path, item: dict[str, Any]) -> str:
    from lib.state_writer import create_if_absent_token, read_versioned, write

    content, expected_token = (
        read_versioned(open_items_file)
        if open_items_file.exists()
        else ((
        "---\ndomain: open_items\nlast_updated: ''\nschema_version: '1.0'\n---\n\n# Open Items\n\n## Active\n"
        ), create_if_absent_token(open_items_file))
    )
    if _open_item_has_source_ref(content, str(item["source_ref"])):
        return "duplicate"
    item_id = _next_oi_id(content)
    lines = [
        "",
        f"- id: {item_id}",
        f"  date_added: {_today()}",
        f"  source_domain: {item['source_domain']}",
        f"  description: \"{item['description']}\"",
        f"  deadline: {item.get('deadline', '')}",
        f"  priority: {item.get('priority', 'P2')}",
        "  status: open",
        "  todo_id: \"\"",
        "  origin: system",
        f"  source_ref: {item['source_ref']}",
    ]
    if item.get("review_cadence"):
        lines.append(f"  review_cadence: {item['review_cadence']}")
    if item.get("planning_followup") is not None:
        lines.append(f"  planning_followup: {str(bool(item['planning_followup'])).lower()}")
    if item.get("surfacing_status"):
        lines.append(f"  surfacing_status: {item['surfacing_status']}")
    if item.get("review_reason"):
        lines.append(f"  review_reason: \"{item['review_reason']}\"")
    lines.append("")
    try:
        new_content = content.rstrip() + "\n" + "\n".join(lines)
        result = write(
            open_items_file,
            new_content,
            domain="open_items",
            source="planning_signals",
            expected_token=expected_token,
            snapshot=open_items_file.resolve().is_relative_to(ARTHA_DIR),
        )
        if not result.success:
            raise PlanningSignalError("open_items write was refused")
        if "source_ref:" not in open_items_file.read_text(encoding="utf-8"):
            raise PlanningSignalError("open_items post-write validation failed")
        return item_id
    except Exception as exc:
        raise PlanningSignalError(f"open_items write failed: {type(exc).__name__}") from exc


def _parse_open_item_blocks(content: str) -> list[dict[str, Any]]:
    """Parse mixed Markdown/YAML open item blocks from ``open_items.md``."""
    block_pattern = re.compile(
        r"^- id:\s*(OI-\d+)\s*$(.*?)(?=^- id:\s*OI-|\n## |\Z)",
        re.MULTILINE | re.DOTALL,
    )
    items: list[dict[str, Any]] = []
    for match in block_pattern.finditer(content):
        item: dict[str, Any] = {"id": match.group(1).strip()}
        block = match.group(2)
        for field_match in re.finditer(r"^\s+([A-Za-z0-9_]+):\s*(.*)$", block, re.MULTILINE):
            key = field_match.group(1)
            raw = field_match.group(2).strip()
            if (raw.startswith('"') and raw.endswith('"')) or (raw.startswith("'") and raw.endswith("'")):
                raw = raw[1:-1]
            if raw.lower() == "true":
                value: Any = True
            elif raw.lower() == "false":
                value = False
            else:
                value = raw
            item[key] = value
        items.append(item)
    return items


def planning_followups(
    *,
    open_items_file: Path = OPEN_ITEMS_FILE,
    limit: int = 3,
    today: date | None = None,
) -> list[dict[str, Any]]:
    """Return planning follow-up OIs that catch-up must surface.

    These are not ordinary future-dated tasks. They are handoffs created by the
    ambient intent buffer and should remain visible in catch-up until reviewed,
    closed, or explicitly snoozed.
    """
    today = today or date.today()
    if not open_items_file.exists():
        return []
    items = _parse_open_item_blocks(open_items_file.read_text(encoding="utf-8"))
    followups: list[dict[str, Any]] = []
    for item in items:
        if str(item.get("status", "")).lower() != "open":
            continue
        if item.get("planning_followup") is not True:
            continue
        if str(item.get("review_cadence", "")).lower() != "catch-up":
            continue
        deadline = _parse_date(item.get("deadline"))
        days_until = (deadline - today).days if deadline else None
        followups.append({
            "id": item.get("id"),
            "source_ref": item.get("source_ref"),
            "source_domain": item.get("source_domain") or item.get("domain"),
            "description": item.get("description", ""),
            "deadline": item.get("deadline", ""),
            "priority": item.get("priority", "P2"),
            "days_until_deadline": days_until,
            "review_reason": item.get("review_reason", ""),
        })
    followups.sort(key=lambda item: (
        item["days_until_deadline"] if item["days_until_deadline"] is not None else 9999,
        str(item.get("priority", "P9")),
        str(item.get("id", "")),
    ))
    return followups[:limit]


def _scenario_recommendation(scenario: dict[str, Any], signal: dict[str, Any] | None) -> dict[str, Any] | None:
    title = str(scenario.get("title", "")).casefold()
    if "vehicle replacement" in title or re.search(r"\bcar\b.*\breplace\b", title):
        return {
            "source_domain": "vehicle",
            "description": (
                f"{scenario['id']} - review vehicle replacement scenario paths: replace, "
                "extend warranty, or keep/monitor. Gather current mileage, warranty status, "
                "trade-in value, and repair risk before choosing a path."
            ),
            "deadline": _planning_review_deadline(),
            "priority": "P2",
            "source_ref": scenario["id"],
            "review_cadence": "catch-up",
            "planning_followup": True,
            "surfacing_status": "pending",
            "review_reason": "Scenario follow-up created from ambient intent buffer",
        }
    if signal and signal.get("domain") == "kids":
        return {
            "source_domain": "kids",
            "description": (
                f"{scenario['id']} - review the scenario and choose a path with the people involved."
            ),
            "deadline": _planning_review_deadline(),
            "priority": "P1",
            "source_ref": scenario["id"],
            "review_cadence": "catch-up",
            "planning_followup": True,
            "surfacing_status": "pending",
            "review_reason": "Scenario follow-up created from ambient intent buffer",
        }
    return None


def evaluate_scenarios(
    *,
    scenarios_file: Path = SCENARIOS_FILE,
    signals_file: Path = SIGNALS_FILE,
    open_items_file: Path = OPEN_ITEMS_FILE,
    write: bool = False,
) -> list[dict[str, Any]]:
    """Evaluate active scenarios and optionally create deduped OIs.

    Implements .archive/specs/scenarios.md Step 8e/T-8: skip if evaluated <7 days ago
    and no newer signal evidence exists; otherwise produce at most one OI per
    scenario with ``source_ref: SCN-NNN``.
    """
    scenarios_fm, scenarios_body, scenarios_token = _load_target(
        scenarios_file, "scenarios", "scenarios"
    )
    signals = {s.get("id"): s for s in load(signals_file).signals}
    open_content = open_items_file.read_text(encoding="utf-8") if open_items_file.exists() else ""
    results: list[dict[str, Any]] = []
    changed = False
    today = date.today()
    for scenario in scenarios_fm.get("scenarios", []) or []:
        if scenario.get("status") not in {"active", "watching"}:
            continue
        signal = signals.get(scenario.get("signal_ref"))
        last_eval = _parse_date(scenario.get("last_evaluated"))
        last_seen = _parse_date(signal.get("last_seen")) if signal else None
        if last_eval and (today - last_eval).days < 7 and (not last_seen or last_seen <= last_eval):
            results.append({"scenario_id": scenario["id"], "status": "skipped_recent"})
            continue
        recommendation = _scenario_recommendation(scenario, signal)
        if recommendation is None:
            results.append({"scenario_id": scenario["id"], "status": "no_recommendation"})
            scenario["last_evaluated"] = _today()
            changed = True
            continue
        if _open_item_has_source_ref(open_content, str(scenario["id"])):
            results.append({"scenario_id": scenario["id"], "status": "duplicate_oi"})
            scenario["last_evaluated"] = _today()
            changed = True
            continue
        if write:
            item_id = _append_open_item(open_items_file, recommendation)
            open_content = open_items_file.read_text(encoding="utf-8")
            results.append({"scenario_id": scenario["id"], "status": "oi_created", "item_id": item_id})
            _audit("scenario_evaluated", str(scenario["id"]), f"oi_created:{item_id}")
        else:
            results.append({"scenario_id": scenario["id"], "status": "would_create_oi", "item": recommendation})
        scenario["last_evaluated"] = _today()
        changed = True
    if write and changed:
        scenarios_fm["last_updated"] = _today()
        _write_validated_target(
            scenarios_file, scenarios_fm, scenarios_body, scenarios_token
        )
    return results


def _scenario_paths(signal: dict[str, Any]) -> list[dict[str, Any]]:
    title = str(signal.get("candidate_title", "")).casefold()
    if "vehicle replacement" in title or re.search(r"\bcar\b.*\breplace\b", title):
        labels = ["A — Replace", "B — Extend warranty", "C — Keep and monitor"]
    elif "academic" in title:
        labels = ["A — Parent-teacher conference", "B — Tutoring support", "C — Structured home plan"]
    else:
        labels = ["A — Act now", "B — Stage and monitor", "C — Defer"]
    return [{"label": label, "pros": [], "cons": [], "probability": None} for label in labels]


def _materialize_scenario(signal: dict[str, Any], scenarios_file: Path) -> str:
    fm, body, expected_token = _load_target(scenarios_file, "scenarios", "scenarios")
    for scenario in fm["scenarios"]:
        if scenario.get("signal_ref") == signal["id"]:
            return str(scenario["id"])
    next_num = 1
    for scenario in fm["scenarios"]:
        match = re.fullmatch(r"SCN-(\d{3})", str(scenario.get("id", "")))
        if match:
            next_num = max(next_num, int(match.group(1)) + 1)
    scenario_id = f"SCN-{next_num:03d}"
    evidence = "; ".join(signal.get("evidence", [])[:2])
    fm["scenarios"].append({
        "id": scenario_id,
        "title": signal["candidate_title"],
        "domain": signal["domain"],
        "status": "active",
        "created": _today(),
        "signal_ref": signal["id"],
        "signal_archetype": signal["archetype"],
        "description": f"Materialized from repeated planning signals. Evidence: {evidence}",
        "trigger": f"New evidence for {signal['entity_key']}",
        "paths": _scenario_paths(signal),
        "recommended_path": None,
        "decision_by": None,
        "last_evaluated": _today(),
    })
    fm["last_updated"] = _today()
    _write_validated_target(scenarios_file, fm, body, expected_token)
    return scenario_id


def _materialize_decision(signal: dict[str, Any], decisions_file: Path) -> str:
    fm, body, expected_token = _load_target(
        decisions_file, "decisions", "decision_links"
    )
    for link in fm["decision_links"]:
        if link.get("signal_ref") == signal["id"]:
            return str(link["id"])
    next_num = 1
    for link in fm["decision_links"]:
        match = re.fullmatch(r"DEC-LINK-(\d{3})", str(link.get("id", "")))
        if match:
            next_num = max(next_num, int(match.group(1)) + 1)
    decision_id = f"DEC-LINK-{next_num:03d}"
    existing_title = _match_markdown_decision(body, str(signal.get("candidate_title", "")))
    fm["decision_links"].append({
        "id": decision_id,
        "title": signal["candidate_title"],
        "domain": signal["domain"],
        "signal_ref": signal["id"],
        "scenario_ref": None,
        "scenario_analysis_date": _today(),
        "status": "active",
        "existing_decision_title": existing_title,
    })
    fm["last_updated"] = _today()
    _write_validated_target(decisions_file, fm, body, expected_token)
    return decision_id


def _match_markdown_decision(body: str, candidate_title: str) -> str | None:
    """Best-effort link to an existing Markdown table decision row."""
    candidate_words = {
        w for w in re.findall(r"[a-z0-9]+", candidate_title.casefold())
        if len(w) >= 3 and w not in {"the", "and", "for", "now", "wait"}
    }
    best: tuple[int, str] = (0, "")
    for line in body.splitlines():
        stripped = line.strip()
        if not stripped.startswith("|") or "---" in stripped:
            continue
        cells = [cell.strip() for cell in stripped.strip("|").split("|")]
        if not cells or cells[0].casefold() == "decision":
            continue
        row_words = set(re.findall(r"[a-z0-9]+", cells[0].casefold()))
        score = len(candidate_words & row_words)
        if score > best[0]:
            best = (score, cells[0])
    return best[1] if best[0] >= 1 else None


def _materialize_sprint(signal: dict[str, Any], goals_file: Path) -> str:
    fm, _body = _safe_load_file(goals_file)
    for sprint in fm.get("sprints", []) or []:
        if sprint.get("signal_ref") == signal["id"]:
            return str(sprint["id"])
    goal_ref = signal.get("goal_ref")
    goals = [g for g in fm.get("goals", []) or [] if g.get("status") != "parked" and g.get("target_date")]
    if goal_ref:
        goals = [g for g in goals if g.get("id") == goal_ref]
    if not goals:
        raise PlanningSignalError("no active goal with target_date available for sprint")
    goals.sort(key=lambda g: str(g.get("target_date")))
    goal = goals[0]
    start = date.today()
    end = start + timedelta(days=14)
    target_date = _parse_date(goal.get("target_date"))
    if target_date and end > target_date:
        raise PlanningSignalError(f"sprint end {end} is after goal target_date {target_date}")
    next_num = 1
    for sprint in fm.get("sprints", []) or []:
        match = re.fullmatch(r"SPR-(\d{3})", str(sprint.get("id", "")))
        if match:
            next_num = max(next_num, int(match.group(1)) + 1)
    sprint_id = f"SPR-{next_num:03d}"
    result = subprocess.run(
        [
            sys.executable, str(ARTHA_DIR / "scripts" / "goals_writer.py"),
            "--file", str(goals_file), "--add-sprint",
            "--id", sprint_id,
            "--goal-ref", str(goal["id"]),
            "--start", start.isoformat(),
            "--end", end.isoformat(),
            "--target", f"14-day re-engagement: {goal.get('next_action') or goal['title']}",
            "--signal-ref", str(signal["id"]),
        ],
        cwd=ARTHA_DIR,
        text=True,
        capture_output=True,
        env={**os.environ, "ARTHA_NO_REEXEC": "1"},
    )
    if result.returncode != 0:
        raise PlanningSignalError(result.stderr.strip() or result.stdout.strip())
    _safe_load_file(goals_file)
    return sprint_id


def bootstrap_sprint_signal(
    *,
    goals_file: Path = GOALS_FILE,
    signals_file: Path = SIGNALS_FILE,
    today: date | None = None,
) -> str | None:
    """Create one goal-drift sprint candidate from eligible goals.

    Eligibility implements .archive/specs/scenarios.md Step 3/19b:
    - active, non-parked goals only
    - G-004/G-005 priority set for no-sprint >30d detection
    - no active sprint for the same goal
    - sprint end must not exceed goal target date
    """
    today = today or date.today()
    fm, _body = _safe_load_file(goals_file)
    goals = fm.get("goals", []) or []
    sprints = fm.get("sprints", []) or []
    active_goal_refs = {s.get("goal_ref") for s in sprints if s.get("status") == "active"}
    candidates: list[dict[str, Any]] = []
    for goal in goals:
        goal_id = str(goal.get("id") or "")
        if goal.get("status") == "parked" or goal_id in active_goal_refs:
            continue
        if goal_id not in GOAL_DRIFT_IDS:
            continue
        target = _parse_date(goal.get("target_date"))
        if not target or today + timedelta(days=14) > target:
            continue
        last_progress = _parse_date(goal.get("last_progress") or goal.get("created"))
        if not last_progress or (today - last_progress).days < 30:
            continue
        candidates.append(goal)
    if not candidates:
        return None
    candidates.sort(key=lambda g: str(g.get("target_date")))
    goal = candidates[0]
    signal_id = observe(
        domain=str(goal.get("category") or "goals"),
        entity_key=f"{str(goal['id']).lower()}_goal_drift",
        text=f"{goal['title']} has drifted without sprint activity",
        archetype="goal_drift",
        candidate_type="sprint",
        candidate_title=f"{goal['title']}: 14-day re-engagement sprint",
        evidence=f"Goal stale since {goal.get('last_progress')}",
        source="goals.md",
        observed_on=today.isoformat(),
        path=signals_file,
    )
    doc = load(signals_file)
    signal = next((s for s in doc.signals if s.get("id") == signal_id), None)
    if signal is not None:
        signal["goal_ref"] = goal["id"]
        save(doc, signals_file)
    return signal_id


def sprint_triggers(goals_file: Path = GOALS_FILE, signals_file: Path = SIGNALS_FILE) -> dict[str, Any]:
    """Return Step 3 sprint calibration/bootstrap flags."""
    today = date.today()
    fm, _body = _safe_load_file(goals_file)
    due: list[dict[str, Any]] = []
    for sprint in fm.get("sprints", []) or []:
        if sprint.get("status") != "active":
            continue
        start = _parse_date(sprint.get("start") or sprint.get("sprint_start"))
        if start and start + timedelta(days=14) == today:
            due.append(sprint)
    signal_id = bootstrap_sprint_signal(goals_file=goals_file, signals_file=signals_file, today=today)
    return {
        "sprint_calibration": bool(due),
        "calibration_sprints": due,
        "bootstrap_signal_id": signal_id,
    }


def materialize(
    signal_id: str,
    *,
    signals_file: Path = SIGNALS_FILE,
    scenarios_file: Path = SCENARIOS_FILE,
    decisions_file: Path = DECISIONS_FILE,
    goals_file: Path = GOALS_FILE,
) -> str:
    doc = load(signals_file)
    signal = next((s for s in doc.signals if s.get("id") == signal_id), None)
    if signal is None:
        raise PlanningSignalError(f"unknown signal id: {signal_id}")
    if signal.get("materialized"):
        return str(signal.get("materialized_ref") or signal_id)

    candidate = signal.get("candidate_type")
    if candidate == "scenario":
        ref = _materialize_scenario(signal, scenarios_file)
    elif candidate == "decision":
        ref = _materialize_decision(signal, decisions_file)
    elif candidate == "sprint":
        ref = _materialize_sprint(signal, goals_file)
    else:
        raise PlanningSignalError(f"unsupported candidate_type: {candidate}")

    signal["materialized"] = True
    signal["materialization_date"] = _today()
    signal["materialized_ref"] = ref
    save(doc, signals_file)
    _audit("materialization_written", signal_id, ref)
    return ref


def skip(signal_id: str, path: Path = SIGNALS_FILE) -> int:
    doc = load(path)
    signal = next((s for s in doc.signals if s.get("id") == signal_id), None)
    if signal is None:
        raise PlanningSignalError(f"unknown signal id: {signal_id}")
    signal["skip_count"] = int(signal.get("skip_count") or 0) + 1
    if signal["skip_count"] >= 3:
        signal["snoozed_until"] = (date.today() + timedelta(days=30)).isoformat()
        _audit("signal_snoozed", signal_id, "30d")
    _audit("materialization_skipped", signal_id, f"skip_count={signal['skip_count']}")
    save(doc, path)
    return int(signal["skip_count"])


def _cmd_validate(args: argparse.Namespace) -> int:
    errors = validate(load(Path(args.signals_file)))
    if errors:
        for error in errors:
            print(f"ERROR: {error}")
        return 1
    print("planning_signals.md valid")
    return 0


def _cmd_seed(args: argparse.Namespace) -> int:
    created = seed(Path(args.signals_file))
    print(f"seeded {created} new planning signal(s)")
    return 0


def _cmd_offers(args: argparse.Namespace) -> int:
    offers = ready_offers(Path(args.signals_file), limit=args.limit)
    print(yaml.dump({"offers": offers}, allow_unicode=True, sort_keys=False))
    return 0


def _cmd_materialize(args: argparse.Namespace) -> int:
    ref = materialize(args.signal_id, signals_file=Path(args.signals_file))
    print(f"materialized {args.signal_id} -> {ref}")
    return 0


def _cmd_skip(args: argparse.Namespace) -> int:
    count = skip(args.signal_id, Path(args.signals_file))
    print(f"skipped {args.signal_id}; skip_count={count}")
    return 0


def _cmd_observe(args: argparse.Namespace) -> int:
    signal_id = observe(
        domain=args.domain,
        entity_key=args.entity_key,
        text=args.text,
        archetype=args.archetype,
        candidate_type=args.candidate_type,
        candidate_title=args.candidate_title,
        evidence=args.evidence,
        source=args.source,
        observed_on=args.observed_on,
        deadline_date=args.deadline_date,
        path=Path(args.signals_file),
    )
    print(f"observed {signal_id}")
    return 0


def _cmd_archive(args: argparse.Namespace) -> int:
    doc = load(Path(args.signals_file))
    moved = archive_old_materialized(doc)
    save(doc, Path(args.signals_file))
    print(f"archived {moved} planning signal(s)")
    return 0


def _cmd_sprint_triggers(args: argparse.Namespace) -> int:
    result = sprint_triggers(Path(args.goals_file), Path(args.signals_file))
    print(yaml.dump(result, allow_unicode=True, sort_keys=False))
    return 0


def _cmd_evaluate_scenarios(args: argparse.Namespace) -> int:
    result = evaluate_scenarios(
        scenarios_file=Path(args.scenarios_file),
        signals_file=Path(args.signals_file),
        open_items_file=Path(args.open_items_file),
        write=args.write,
    )
    print(yaml.dump({"evaluations": result}, allow_unicode=True, sort_keys=False))
    return 0


def _cmd_followups(args: argparse.Namespace) -> int:
    result = planning_followups(
        open_items_file=Path(args.open_items_file),
        limit=args.limit,
    )
    print(yaml.dump({"planning_followups": result}, allow_unicode=True, sort_keys=False))
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="FR-41 Ambient Intent Buffer")
    parser.add_argument("--signals-file", default=str(SIGNALS_FILE))
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("validate").set_defaults(func=_cmd_validate)
    sub.add_parser("seed").set_defaults(func=_cmd_seed)
    offers_p = sub.add_parser("offers")
    offers_p.add_argument("--limit", type=int, default=1)
    offers_p.set_defaults(func=_cmd_offers)
    mat_p = sub.add_parser("materialize")
    mat_p.add_argument("signal_id")
    mat_p.set_defaults(func=_cmd_materialize)
    skip_p = sub.add_parser("skip")
    skip_p.add_argument("signal_id")
    skip_p.set_defaults(func=_cmd_skip)
    observe_p = sub.add_parser("observe")
    observe_p.add_argument("--domain", required=True)
    observe_p.add_argument("--entity-key", required=True)
    observe_p.add_argument("--text", required=True)
    observe_p.add_argument("--archetype", required=True, choices=list(ARCHETYPE_THRESHOLDS))
    observe_p.add_argument("--candidate-type", required=True, choices=list(VALID_CANDIDATES))
    observe_p.add_argument("--candidate-title", required=True)
    observe_p.add_argument("--evidence", required=True)
    observe_p.add_argument("--source", default="state")
    observe_p.add_argument("--observed-on")
    observe_p.add_argument("--deadline-date")
    observe_p.set_defaults(func=_cmd_observe)
    sub.add_parser("archive").set_defaults(func=_cmd_archive)
    sprint_p = sub.add_parser("sprint-triggers")
    sprint_p.add_argument("--goals-file", default=str(GOALS_FILE))
    sprint_p.set_defaults(func=_cmd_sprint_triggers)
    eval_p = sub.add_parser("evaluate-scenarios")
    eval_p.add_argument("--scenarios-file", default=str(SCENARIOS_FILE))
    eval_p.add_argument("--open-items-file", default=str(OPEN_ITEMS_FILE))
    eval_p.add_argument("--write", action="store_true")
    eval_p.set_defaults(func=_cmd_evaluate_scenarios)
    followups_p = sub.add_parser("followups")
    followups_p.add_argument("--open-items-file", default=str(OPEN_ITEMS_FILE))
    followups_p.add_argument("--limit", type=int, default=3)
    followups_p.set_defaults(func=_cmd_followups)
    args = parser.parse_args(argv)
    try:
        return int(args.func(args))
    except PlanningSignalError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
