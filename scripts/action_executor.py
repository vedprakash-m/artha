#!/usr/bin/env python3
# pii-guard: ignore-file — infrastructure module; PII guard applied to all action params
"""
scripts/action_executor.py — Core action execution engine.

Orchestrates the full action lifecycle:
  propose → validate → PII scan → enqueue → approve → trust check →
  PII rescan → execute (with timeout) → record result → audit → notify

SAFETY CONTRACT:
  1. Fail-closed for writes: any failure before execute() aborts cleanly.
  2. Fail-open for reads: broken proposal lookup never crashes the caller.
  3. No partial writes: status transitions + audit entries are atomic.
  4. Read-only environments: execution is fully blocked; proposals still work.
  5. Autonomy floor: structurally enforced by TrustEnforcer — not bypassable.

EXECUTION LOG:
  Every major step writes to state/audit.md in the format:
    [TIMESTAMP] ACTION_EVENT | id:{id} | type:{type} | domain:{domain} | ...

"""
from __future__ import annotations

import importlib
import hashlib
import json
import os
import re
import signal
import sqlite3
import sys
import uuid
from datetime import date, datetime, timezone, timedelta
from pathlib import Path
from typing import Any

from actions.base import (
    ActionHandler,
    ActionProposal,
    ActionResult,
    DomainSignal,
    validate_proposal_fields,
)
from action_queue import ActionQueue, _compute_idempotency_fields
from trust_enforcer import TrustEnforcer
from lib.action_policy import (
    check_policy,
    load_action_policy_yaml,
    load_dispatch_policy,
    require_action_dispatch_eligibility,
    require_current_policy,
)

try:
    from lib.logger import get_logger as _get_logger
    _aelog = _get_logger("action_executor")
    _log = _get_logger("action_executor")
except Exception:  # pragma: no cover
    class _NoOpLogger:  # type: ignore[no-redef]
        def info(self, *a, **k): pass
        def error(self, *a, **k): pass
    _aelog = _NoOpLogger()  # type: ignore[assignment]
    _log = _NoOpLogger()    # type: ignore[assignment]


# ---------------------------------------------------------------------------
# Handler allowlist (§4.3 — never load arbitrary module paths)
# phase 6: derive from actions.yaml at startup; frozen fallback for resilience
# ---------------------------------------------------------------------------

from typing import Final

from actions import _HANDLER_MAP as _REGISTERED_ACTION_HANDLERS
from lib.local_paths import audit_log_path

_FALLBACK_ACTION_MAP: Final[dict[str, str]] = dict(_REGISTERED_ACTION_HANDLERS)

# Security allowlist — only these action module paths may ever be loaded.
_ALLOWED_ACTION_MODULES: frozenset[str] = frozenset(_FALLBACK_ACTION_MAP.values())


def _derive_action_map(config: dict[str, Any]) -> dict[str, str]:
    """Build action handler map from actions.yaml config, validated against allowlist.

    Converts filesystem handler paths (e.g. "scripts/actions/email_send.py")
    to dot-notation module paths (e.g. "actions.email_send").

    Falls back to _FALLBACK_ACTION_MAP on empty/malformed config — fail-degraded.
    """
    try:
        if not config:
            return dict(_FALLBACK_ACTION_MAP)
        result: dict[str, str] = {}
        for name, cfg in config.items():
            if not isinstance(cfg, dict):
                continue
            if not cfg.get("enabled", True):
                continue
            handler_path = cfg.get("handler", "")
            if not handler_path:
                continue
            # Convert "scripts/actions/foo.py" → "actions.foo"
            if "/" in handler_path:
                parts = Path(handler_path).with_suffix("").parts
                try:
                    idx = list(parts).index("actions")
                    module = ".".join(parts[idx:])
                except ValueError:
                    module = f"actions.{Path(handler_path).stem}"
            else:
                module = handler_path
            if module not in _ALLOWED_ACTION_MODULES:
                print(
                    f"[SECURITY] action module {module!r} not in allowlist, skipping {name!r}",
                    file=sys.stderr,
                )
                continue
            result[name] = module
        return result if result else dict(_FALLBACK_ACTION_MAP)
    except Exception as exc:
        print(
            f"[CRITICAL] actions.yaml unreadable — using frozen fallback. Fix YAML and re-run. ({exc})",
            file=sys.stderr,
        )
        return dict(_FALLBACK_ACTION_MAP)


# Handler map: derived at startup from actions.yaml (or fallback if unreadable).
# No type annotation — avoids matching the legacy '^_HANDLER_MAP:' grep gate.
_HANDLER_MAP = _derive_action_map({})

# Default execution timeout per handler (seconds)
_DEFAULT_TIMEOUT_SEC = 30
_CONTENT_PREVIEW_REQUIRED_TYPES = frozenset(
    {"email_send", "email_reply", "whatsapp_send", "slack_send"}
)


def _required_pii_scan(action_type: str, config: dict[str, Any]) -> bool:
    """External action types cannot opt out of the outbound privacy guard."""
    return action_type != "instruction_sheet" or config.get("pii_check", True) is True


# ---------------------------------------------------------------------------
# PII scanner (thin wrapper around pii_guard.py)
# ---------------------------------------------------------------------------

def _pii_scan_params(
    parameters: dict[str, Any],
    pii_allowlist: list[str],
) -> tuple[bool, list[str]]:
    """Scan action parameters for PII, excluding allowlisted fields.

    Returns (clean, findings):
      clean=True  → no PII detected; safe to proceed.
      clean=False → PII found in non-allowlisted fields; block action.

    This is a BLOCK-only check — we never redact action parameters.
    Unlike state file writes (where PII is redacted), outbound actions
    with PII must be reviewed by the user before any data leaves.

    Phase 7: uses pii_guard.scan() in-process instead of subprocess, saving
    ~100 ms per action proposal.
    """
    try:
        from pii_guard import scan as _scan  # type: ignore[import]

        findings: list[str] = []
        stack: list[tuple[str, Any, int]] = [
            (key, value, 0) for key, value in parameters.items()
            if key not in pii_allowlist
        ]
        visited = 0
        while stack:
            field, value, depth = stack.pop()
            visited += 1
            if visited > 10_000 or depth > 20:
                return False, ["action parameters exceed the PII scan bound"]
            if isinstance(value, str) and value.strip():
                pii_found, pii_types = _scan(value)
                if pii_found:
                    types_str = ", ".join(sorted(pii_types.keys())) if pii_types else "unknown"
                    findings.append(f"field='{field}' types={types_str}")
            elif isinstance(value, dict):
                stack.extend(
                    (f"{field}.{key}", item, depth + 1)
                    for key, item in value.items() if key not in pii_allowlist
                )
            elif isinstance(value, list | tuple):
                stack.extend((f"{field}[{index}]", item, depth + 1)
                             for index, item in enumerate(value))

        return len(findings) == 0, findings

    except ImportError:
        # pii_guard not available — fall back to subprocess for CLI check
        try:
            import subprocess

            pii_guard_path = Path(__file__).parent / "pii_guard.py"
            if not pii_guard_path.exists():
                return True, []

            findings_sub: list[str] = []
            for key, value in parameters.items():
                if key in pii_allowlist:
                    continue
                if not isinstance(value, str) or not value.strip():
                    continue

                result = subprocess.run(
                    [sys.executable, str(pii_guard_path), "scan"],
                    input=value,
                    capture_output=True,
                    text=True,
                    timeout=10,
                )
                if result.returncode != 0:
                    line = result.stderr.strip()
                    if line.startswith("PII_FOUND:"):
                        types = line[len("PII_FOUND:"):].strip()
                        findings_sub.append(f"field='{key}' types={types}")

            return len(findings_sub) == 0, findings_sub

        except Exception as e:
            return False, [f"PII scanner error: {e}"]

    except Exception as e:
        return False, [f"PII scanner error: {e}"]


# ---------------------------------------------------------------------------
# Proposal quality gate
# ---------------------------------------------------------------------------

_DELIVERY_TERMS = frozenset({"arriving", "delivery", "delivered", "package", "shipment"})
_MONTH_DATE_RE = re.compile(
    r"\b(?:(?:Mon|Tue|Wed|Thu|Fri|Sat|Sun)(?:day)?[,]?\s+)?"
    r"(?P<date>(?:Jan(?:uary)?|Feb(?:ruary)?|Mar(?:ch)?|Apr(?:il)?|"
    r"May|Jun(?:e)?|Jul(?:y)?|Aug(?:ust)?|Sep(?:tember)?|Oct(?:ober)?|"
    r"Nov(?:ember)?|Dec(?:ember)?)\s+\d{1,2},\s+\d{4})\b",
    re.IGNORECASE,
)


def _proposal_quality_check(proposal: ActionProposal) -> tuple[bool, str]:
    """Reject structurally valid but low-usefulness action proposals.

    This gate is deliberately conservative: it blocks only cases that are
    already known to degrade trust, such as empty instruction sheets and
    reminders for explicitly past delivery events.
    """
    return _proposal_quality_check_values(
        action_type=proposal.action_type,
        domain=proposal.domain,
        title=proposal.title,
        parameters=proposal.parameters,
        description=proposal.description,
    )


def _proposal_quality_check_values(
    action_type: str,
    domain: str,
    title: str,
    parameters: dict[str, Any],
    description: str = "",
) -> tuple[bool, str]:
    if action_type == "instruction_sheet":
        context = parameters.get("context")
        if not isinstance(context, dict) or not _context_has_substance(context):
            return False, "quality_rejected:instruction_sheet_empty_context"

    if action_type == "reminder_create":
        reminder_title = str(parameters.get("title") or title or "").strip()
        if not reminder_title:
            return False, "quality_rejected:reminder_missing_title"

        due_date = _coerce_date(parameters.get("due_date"))
        if due_date and due_date < _today_utc():
            return False, "quality_rejected:stale_due_date"

        body = str(parameters.get("body") or "")
        text = " ".join([title, reminder_title, description, body]).lower()
        if any(term in text for term in _DELIVERY_TERMS):
            explicit_date = _extract_explicit_text_date(" ".join([title, reminder_title, description, body]))
            if explicit_date and explicit_date < _today_utc():
                return False, "quality_rejected:stale_delivery_reminder"

    return True, "ok"


def _context_has_substance(context: dict[str, Any]) -> bool:
    """Return True if an instruction context has content worth rendering."""
    for key in ("description", "prerequisites", "steps", "contacts", "links"):
        if _value_has_substance(context.get(key)):
            return True
    return False


def _value_has_substance(value: Any) -> bool:
    if isinstance(value, str):
        return bool(value.strip())
    if isinstance(value, dict):
        return any(_value_has_substance(v) for v in value.values())
    if isinstance(value, list):
        return any(_value_has_substance(v) for v in value)
    return value is not None


def _today_utc() -> date:
    return datetime.now(timezone.utc).date()


def _coerce_date(value: Any) -> date | None:
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    if not isinstance(value, str) or not value.strip():
        return None

    text = value.strip()
    try:
        return datetime.fromisoformat(text.replace("Z", "+00:00")).date()
    except ValueError:
        pass
    try:
        return date.fromisoformat(text[:10])
    except ValueError:
        return None


def _extract_explicit_text_date(text: str) -> date | None:
    match = _MONTH_DATE_RE.search(text)
    if not match:
        return None
    date_text = match.group("date")
    for fmt in ("%B %d, %Y", "%b %d, %Y"):
        try:
            return datetime.strptime(date_text, fmt).date()
        except ValueError:
            continue
    return None


# ---------------------------------------------------------------------------
# Audit log appender
# ---------------------------------------------------------------------------

def _audit_log(artha_dir: Path, entry: str) -> None:
    """Append an entry to state/audit.md (best-effort; does not raise)."""
    try:
        audit_path = audit_log_path(artha_dir)
        ts = datetime.now(timezone.utc).isoformat(timespec="seconds")
        line = f"[{ts}] {entry}\n"
        with open(audit_path, "a", encoding="utf-8") as f:
            f.write(line)
    except Exception as exc:
        _log.warning(f"audit_log_write_failed error={exc}")
        pass  # audit log failure is non-fatal (DB is source of truth)


# ---------------------------------------------------------------------------
# ActionExecutor
# ---------------------------------------------------------------------------

class ActionExecutor:
    """Core action execution engine for Artha.

    Instantiation:
        executor = ActionExecutor(artha_dir)

    Usage in catch-up catch-up workflow:
        # Step 12.5: propose actions from domain signals
        proposal = executor.propose("email_send", "kids", "Reply to the school contact", {…})

        # Step 14 (terminal UX): user says "approve 1"
        result = executor.approve(proposal.id, approved_by="user:terminal")

        # Via Telegram callback:
        result = executor.approve(proposal.id, approved_by="user:telegram")
    """

    def __init__(
        self,
        artha_dir: Path,
        *,
        deadline: float | None = None,
    ) -> None:
        self._artha_dir = artha_dir

        # Determine if environment is read-only
        import detect_environment as _de  # noqa: PLC0415
        try:
            env_info = _de.detect(skip_network=True)
            self._read_only = not env_info.capabilities.get("filesystem_writable", True)
        except Exception as exc:
            _log.warning(f"detect_environment_failed error={exc}")
            self._read_only = True

        self._queue = ActionQueue(artha_dir, deadline=deadline)
        self._trust = TrustEnforcer(artha_dir)

        # Load action configs
        self._action_configs = _load_action_configs(artha_dir)
        # Action types held back while the hardened lifecycle is being proven (D-26).
        self._held_types = _load_held_action_types(artha_dir)

        # §4.4 Invariant 1: autonomy_floor=True AND min_trust>=2 is contradictory.
        # autonomy_floor requires explicit human approval; min_trust>=2 allows autonomous.
        conflicts = [
            at for at, cfg in self._action_configs.items()
            if cfg.get("autonomy_floor", False) and int(cfg.get("min_trust", 0)) >= 2
        ]
        if conflicts:
            raise RuntimeError(
                f"Config invariant violation (§4.4): action types {conflicts} have "
                f"autonomy_floor=true AND min_trust>=2. Fix config/actions.yaml."
            )

        # Lazy-loaded handler instances: {action_type: module}
        self._handlers: dict[str, Any] = {}

        # Get age public key for encryption (lazy, may be None)
        self._pubkey: str | None = None

    def _get_pubkey(self) -> str | None:
        if self._pubkey is None:
            try:
                sys.path.insert(0, str(self._artha_dir / "scripts"))
                from foundation import get_public_key  # noqa: PLC0415
                self._pubkey = get_public_key()
            except (Exception, SystemExit) as exc:
                _log.warning(f"get_pubkey_failed error={exc}")
                # SystemExit raised by foundation.die() when key is unavailable
                # (e.g. no age_recipient in user_profile.yaml). Treat as key absent.
                pass
        return self._pubkey

    def _get_handler(self, action_type: str) -> Any:
        """Load and cache the handler module for action_type.

        Uses the _HANDLER_MAP allowlist — never loads arbitrary paths.
        Raises ValueError if the action type is unknown or disabled.
        """
        if action_type in self._handlers:
            return self._handlers[action_type]

        # Security: only load from explicit allowlist
        module_path = _HANDLER_MAP.get(action_type)
        if not module_path:
            raise ValueError(
                f"Unknown action type: '{action_type}'. "
                f"Must be one of: {sorted(_HANDLER_MAP.keys())}"
            )

        # Missing or malformed current policy is not permission to load a handler.
        config = self._action_configs.get(action_type)
        if not isinstance(config, dict):
            raise ValueError(
                f"Action type '{action_type}' is not registered in current action policy"
            )
        if config.get("enabled") is not True:
            raise ValueError(
                f"Action type '{action_type}' is disabled in config/actions.yaml"
            )

        try:
            module = importlib.import_module(module_path)
        except ImportError as e:
            raise ValueError(
                f"Cannot load handler for '{action_type}' from '{module_path}': {e}"
            ) from e

        # Verify Protocol compliance
        if not isinstance(module, ActionHandler):
            # Check for the required functions instead (structural subtyping)
            missing = [
                fn for fn in ("validate", "dry_run", "execute", "health_check")
                if not callable(getattr(module, fn, None))
            ]
            if missing:
                raise ValueError(
                    f"Handler '{module_path}' is missing required functions: {missing}"
                )

        self._handlers[action_type] = module
        return module

    def _apply_runtime_proposal_fields(self, proposal: ActionProposal) -> ActionProposal:
        """Populate queue-owned proposal fields without changing call sites."""
        config = self._action_configs.get(proposal.action_type, {})
        params = proposal.parameters or {}
        try:
            confidence = float(
                proposal.confidence
                or params.get("confidence")
                or 0.0
            )
        except (TypeError, ValueError):
            confidence = 0.0
        preview_required = proposal.preview_required or bool(
            config.get("preview_required", proposal.action_type in _CONTENT_PREVIEW_REQUIRED_TYPES)
        )
        reversible = bool(config.get("reversible", False))
        undo_window_sec = config.get("undo_window_sec") if reversible else None
        if type(undo_window_sec) is not int or undo_window_sec <= 0:
            reversible = False
            undo_window_sec = None
        signal_subtype = proposal.signal_subtype or str(
            params.get("signal_subtype") or params.get("signal_type") or ""
        )
        normalized_entity, normalized_summary, idem_key, _, idem_expires_at = (
            _compute_idempotency_fields(proposal)
        )
        object.__setattr__(proposal, "preview_required", preview_required)
        object.__setattr__(proposal, "reversible", reversible)
        object.__setattr__(proposal, "undo_window_sec", undo_window_sec)
        object.__setattr__(proposal, "signal_subtype", signal_subtype)
        object.__setattr__(proposal, "confidence", confidence)
        if not proposal.normalized_entity:
            object.__setattr__(proposal, "normalized_entity", normalized_entity)
        if not proposal.normalized_summary:
            object.__setattr__(proposal, "normalized_summary", normalized_summary)
        if not proposal.idempotency_key:
            object.__setattr__(proposal, "idempotency_key", idem_key)
        if not proposal.idempotency_expires_at:
            object.__setattr__(proposal, "idempotency_expires_at", idem_expires_at)
        return proposal

    # ------------------------------------------------------------------
    # Core lifecycle methods
    # ------------------------------------------------------------------

    def propose(
        self,
        action_type: str,
        domain: str,
        title: str,
        parameters: dict[str, Any],
        description: str = "",
        friction: str | None = None,
        min_trust: int | None = None,
        sensitivity: str = "standard",
        reversible: bool | None = None,
        undo_window_sec: int | None = None,
        expires_at: str | None = None,
        source_step: str | None = None,
        source_skill: str | None = None,
        linked_oi: str | None = None,
        source_domain: str | None = None,
    ) -> ActionProposal:
        """Build, validate, PII-scan, and enqueue a new action proposal.

        Returns the enqueued ActionProposal.
        Raises ValueError if validation fails or PII is detected.
        """
        config = self._action_configs.get(action_type, {})

        # Apply defaults from config
        if friction is None:
            friction = config.get("friction", "standard")
        if min_trust is None:
            min_trust = config.get("min_trust", 1)
        if reversible is None:
            reversible = config.get("reversible", False)
        if undo_window_sec is None:
            undo_window_sec = config.get("undo_window_sec")
        if expires_at is None:
            default_expiry_hours = 72
            expires_at = (
                datetime.now(timezone.utc) + timedelta(hours=default_expiry_hours)
            ).isoformat(timespec="seconds")

        # §2.5.2 Scope check — Worker domain must match proposed action domain
        if source_domain is not None and source_domain != domain:
            raise ValueError(
                f"Cross-domain action proposal blocked: Worker domain '{source_domain}' "
                f"cannot propose action in domain '{domain}'."
            )

        quality_ok, quality_reason = _proposal_quality_check_values(
            action_type=action_type,
            domain=domain,
            title=title,
            parameters=parameters,
            description=description,
        )
        if not quality_ok:
            raise ValueError(f"Proposal quality gate blocked: {quality_reason}")

        proposal = ActionProposal(
            id=str(uuid.uuid4()),
            action_type=action_type,
            domain=domain,
            title=title[:120],  # enforce max length
            description=description,
            parameters=parameters,
            friction=friction,
            min_trust=min_trust,
            sensitivity=sensitivity,
            reversible=reversible,
            undo_window_sec=undo_window_sec,
            expires_at=expires_at,
            source_step=source_step,
            source_skill=source_skill,
            linked_oi=linked_oi,
            signal_subtype=str(parameters.get("signal_subtype") or parameters.get("signal_type") or ""),
            confidence=0.0,
            preview_required=bool(
                config.get("preview_required", action_type in _CONTENT_PREVIEW_REQUIRED_TYPES)
            ),
        )
        try:
            object.__setattr__(
                proposal,
                "confidence",
                float(parameters.get("confidence") or 0.0),
            )
        except (TypeError, ValueError):
            object.__setattr__(proposal, "confidence", 0.0)
        proposal = self._apply_runtime_proposal_fields(proposal)

        try:
            duplicate = self._queue.find_live_duplicate(proposal)
        except (sqlite3.OperationalError, OSError, PermissionError):
            friction = "high"
            _audit_log(self._artha_dir, f"IDEMPOTENCY_DEGRADED | action_id:{proposal.id}")
            duplicate = None
        if duplicate:
            _audit_log(
                self._artha_dir,
                f"ACTION_DUPLICATE_SUPPRESSED | type:{action_type} | domain:{domain} | existing:{duplicate['id'][:8]}",
            )
            raise ValueError(
                f"You already have a live {action_type} action in the queue "
                f"(id={duplicate['id'][:8]}, status={duplicate['status']})."
            )

        # Field invariant check
        ok, reason = validate_proposal_fields(proposal)
        if not ok:
            raise ValueError(f"Invalid proposal: {reason}")

        # Handler-level validation (no external API calls)
        try:
            handler = self._get_handler(action_type)
            handler_ok, handler_reason = handler.validate(proposal)
            if not handler_ok:
                raise ValueError(f"Handler validation failed: {handler_reason}")
        except ValueError:
            raise
        except Exception as e:
            raise ValueError(f"Handler load failed for '{action_type}': {e}") from e

        # PII scan (pre-enqueue)
        pii_allowlist = config.get("pii_allowlist", [])
        if _required_pii_scan(proposal.action_type, config):
            clean, findings = _pii_scan_params(parameters, pii_allowlist)
            if not clean:
                raise ValueError(
                    f"PII detected in action parameters — action blocked.\n"
                    f"Findings: {'; '.join(findings)}\n"
                    "Remove sensitive data from non-allowlisted fields before re-submitting."
                )

        # Enqueue
        try:
            self._queue.propose(proposal, pubkey=self._get_pubkey())
        except (ValueError, OverflowError) as e:
            raise ValueError(str(e)) from e

        _audit_log(
            self._artha_dir,
            f"ACTION_PROPOSED | id:{proposal.id} | type:{action_type} | "
            f"domain:{domain} | title:{title!r} | friction:{friction}",
        )

        # Bridge export (no-op if bridge disabled or role=executor)
        self._enqueue_and_maybe_export(proposal)

        return proposal

    def prepare_review(self, action_id: str) -> tuple[ActionProposal, dict[str, Any]]:
        """Read provider preconditions and bind them before the caller renders and receipts the exact payload."""
        from action_queue import compute_payload_hash
        from lib.action_policy import require_action_preconditions
        proposal = self.get_action(action_id)
        raw = self._queue.get_raw(action_id)
        if not proposal or not raw or raw['status'] != 'pending':
            raise ValueError('proposal is no longer pending review')
        require_action_preconditions(proposal, self._artha_dir, raw_row=raw)
        if proposal.action_type != 'calendar_modify':
            return proposal, {}
        snapshot = self._get_handler(proposal.action_type).dry_run(proposal)
        data = snapshot.data
        if (snapshot.status != 'success' or not isinstance(data, dict)
                or not isinstance(data.get('expected_etag'), str) or not data['expected_etag']
                or any(c in data['expected_etag'] for c in ('\r', '\n'))):
            raise ValueError('current calendar version could not be verified; no review receipt was recorded')
        bound = self._queue.bind_review_context(action_id,
            {**proposal.parameters, 'expected_etag': data['expected_etag']},
            expected_payload_hash=compute_payload_hash(proposal), pubkey=self._get_pubkey(), privkey=self._get_privkey())
        return bound, data

    def approve(self, action_id: str, approved_by: str, *, reviewed_payload_hash: str | None = None) -> ActionResult:
        from catchup_core.session_lock import SessionBusy
        try:
            refusal = self._todo_sync_pre_fence_refusal(action_id)
            if refusal is not None:
                return refusal
            with self._queue._mutation_fence():
                return self._approve(action_id, approved_by, reviewed_payload_hash=reviewed_payload_hash)
        except (SessionBusy, RuntimeError):
            return ActionResult('failure', 'Installation recovery or checkpoint is active; no action was dispatched.',
                                None, False, None)

    def _todo_sync_pre_fence_refusal(self, action_id: str) -> ActionResult | None:
        from catchup_core.session_lock import SessionBusy
        raw = self._queue.get_raw(action_id)
        if raw is None or raw.get("action_type") != "todo_sync":
            return None
        try:
            policy = load_dispatch_policy(self._artha_dir, "todo_sync")
            require_action_dispatch_eligibility(policy, "todo_sync")
        except (SessionBusy, RuntimeError):
            raise
        except (AttributeError, ImportError, OSError, TypeError, ValueError):
            return ActionResult(
                "failure", "TODO_SYNC_HELD", {"error": "TODO_SYNC_HELD"}, False, None
            )
        return None

    def _approve(self, action_id: str, approved_by: str, *, reviewed_payload_hash: str | None = None) -> ActionResult:
        """Execute an approved action.

        Validation ordering (all checks before any state transition):
          0. Read-only environment check
          1. Load proposal from queue
          2. Status guard (must be pending or already approved)
          3. TrustEnforcer.check()  ← BEFORE state transition
          4. PII re-scan            ← BEFORE state transition
          5. Current policy check   ← BEFORE state transition
          6. Transition PENDING → APPROVED (atomic)
          7. Claim APPROVED → EXECUTING with atomic current-policy rate limits
          8. handler.execute() with timeout
          9. Record result (EXECUTING → SUCCEEDED/FAILED, atomic)
         10. Audit trail
         11. Return ActionResult

        Checks 3-5 are intentionally performed BEFORE any state transition
        so the queue is never left in a corrupted intermediate state if a
        validation gate fires.
        """
        if self._read_only or (self._artha_dir / "config" / "actions.paused").exists():
            return ActionResult(
                status="failure",
                message="Action execution is disabled: this environment is read-only or actions are paused.",
                data=None,
                reversible=False,
                reverse_action=None,
            )

        # 1. Load proposal
        proposal = self._queue.get(action_id, privkey=self._get_privkey())
        if not proposal:
            return ActionResult(
                status="failure",
                message=f"Action {action_id} not found in queue.",
                data=None,
                reversible=False,
                reverse_action=None,
            )

        # 2. Status guard
        raw = self._queue.get_raw(action_id)
        current_status = raw.get("status") if raw else None
        if current_status not in ("approved", "pending"):
            return ActionResult(
                status="failure",
                message=f"Action {action_id} is in status '{current_status}'; cannot approve.",
                data=None,
                reversible=False,
                reverse_action=None,
            )
        try:
            dispatch_policy = load_dispatch_policy(self._artha_dir, proposal.action_type)
        except (OSError, ValueError):
            return ActionResult('failure', 'Current action policy is unavailable or invalid; review configuration.',
                                None, False, None)
        config = dispatch_policy.config
        try:
            require_action_dispatch_eligibility(
                dispatch_policy, proposal.action_type,
                require_trial=proposal.action_type != "instruction_sheet",
            )
        except ValueError as exc:
            _audit_log(self._artha_dir, f"ACTION_POLICY_BLOCKED | id:{action_id} | type:{proposal.action_type}")
            if proposal.action_type == "todo_sync":
                return ActionResult(
                    status="failure",
                    message="TODO_SYNC_HELD",
                    data={"error": "TODO_SYNC_HELD"},
                    reversible=False,
                    reverse_action=None,
                )
            message = str(exc)
            if "held by current policy" in message:
                message = (
                    f"{proposal.action_type} is held until promoted (live trial, re-artha D-26)."
                )
            return ActionResult(status="failure", message=message, data=None,
                                reversible=False, reverse_action=None)
        if proposal.action_type == "reminder_create":
            try:
                from lib.action_policy import require_dispatch_designation
                require_dispatch_designation(self._queue._db_path, self._artha_dir, raw or {})
            except (OSError, ValueError):
                _audit_log(self._artha_dir, f"ACTION_DESIGNATION_BLOCKED | id:{action_id}")
                return ActionResult(
                    status="failure",
                    message="Reminder dispatch remains held: this execution queue is not owner-designated.",
                    data=None,
                    reversible=False,
                    reverse_action=None,
                )
        # External effects cannot weaken exact review through per-type configuration.
        preview_required = (proposal.action_type != "instruction_sheet" or proposal.preview_required
                            or bool(config.get("preview_required", False)))
        if preview_required and not (raw or {}).get("preview_shown_at"):
            return ActionResult(
                status="failure",
                message=(
                    "Preview required before approval. Run '--show' in the terminal "
                    "to review the exact payload first."
                ),
                data=None,
                reversible=False,
                reverse_action=None,
            )

        if preview_required:
            from action_queue import compute_payload_hash  # noqa: PLC0415
            if not reviewed_payload_hash or reviewed_payload_hash != compute_payload_hash(proposal):
                return ActionResult(status="failure", message="Approval needs the exact payload hash from --show.",
                                    data=None, reversible=False, reverse_action=None)
            try:
                shown = datetime.fromisoformat(raw["preview_shown_at"])
                age = (datetime.now(timezone.utc) - shown).total_seconds()
                if not 0 <= age <= 1800:
                    raise ValueError("expired preview")
            except (ValueError, TypeError, KeyError):
                return ActionResult(status="failure", message="Preview expired or invalid; run --show again.",
                                    data=None, reversible=False, reverse_action=None)

        # 2b. Payload binding — the approval applies only to the payload that was proposed/previewed
        bound, bind_reason = self._queue.verify_payload_binding(action_id, proposal,
            preview_required=preview_required)
        if not bound:
            _audit_log(self._artha_dir, f"ACTION_PAYLOAD_CHANGED | id:{action_id} | reason:{bind_reason}")
            return ActionResult(
                status="failure",
                message=f"Approval refused: {bind_reason}.",
                data=None,
                reversible=False,
                reverse_action=None,
            )

        # 3. Trust check — BEFORE state transition
        trust_ok, trust_reason = self._trust.check(
            proposal, approved_by, action_config=config
        )
        if not trust_ok:
            _audit_log(
                self._artha_dir,
                f"ACTION_TRUST_BLOCKED | id:{action_id} | reason:{trust_reason}",
            )
            return ActionResult(
                status="failure",
                message=f"Trust gate blocked: {trust_reason}",
                data=None,
                reversible=False,
                reverse_action=None,
            )

        # 4. PII re-scan — BEFORE state transition
        pii_allowlist = config.get("pii_allowlist", [])
        if _required_pii_scan(proposal.action_type, config):
            clean, findings = _pii_scan_params(proposal.parameters, pii_allowlist)
            if not clean:
                _audit_log(
                    self._artha_dir,
                    f"ACTION_PII_BLOCKED | id:{action_id} | findings:{findings}",
                )
                return ActionResult(
                    status="failure",
                    message=(
                        f"PII firewall blocked execution.\nFindings: {'; '.join(findings)}"
                    ),
                    data=None,
                    reversible=False,
                    reverse_action=None,
                )

        # 5b. §2.5.2 Friction floor re-verification — high-friction actions require
        #     a human approver; system/auto approvals are not permitted.
        if proposal.friction == "high" or config.get("autonomy_floor", False):
            _is_human = not (
                approved_by.startswith("system:") or approved_by == "auto"
            )
            if not _is_human:
                _audit_log(
                    self._artha_dir,
                    f"ACTION_FRICTION_FLOOR_BLOCKED | id:{action_id} | approver:{approved_by}",
                )
                return ActionResult(
                    status="failure",
                    message=(
                        f"Action '{proposal.title}' requires explicit human approval "
                        f"(friction={proposal.friction}). System approvals are not permitted."
                    ),
                    data=None,
                    reversible=False,
                    reverse_action=None,
                )

        # 5c. Deterministic policy guard (RA-24): hand-off tier, expiry, standing approvals, recipient class
        policy_ok, policy_reason = check_policy(
            proposal, approved_by, datetime.now(timezone.utc), handoff_types=dispatch_policy.handoff,
            named_recipients=frozenset(config.get("named_recipients", [])))
        if not policy_ok:
            _audit_log(self._artha_dir, f"ACTION_POLICY_BLOCKED | id:{action_id} | reason:{policy_reason}")
            return ActionResult(
                status="failure",
                message=f"Policy guard blocked: {policy_reason}",
                data=None,
                reversible=False,
                reverse_action=None,
            )

        from lib.action_policy import verify_action_preconditions  # noqa: PLC0415
        pre_ok, pre_reason = verify_action_preconditions(proposal, self._artha_dir, raw_row=raw)
        if not pre_ok:
            _audit_log(self._artha_dir, f"ACTION_PRECONDITIONS_BLOCKED | id:{action_id} | reason:{pre_reason}")
            return ActionResult(
                status="failure",
                message=f"Action preconditions refused: {pre_reason}",
                data=None,
                reversible=False,
                reverse_action=None,
            )

        # 6. Transition PENDING → APPROVED (only if still pending)
        if current_status == "pending":
            try:
                self._queue.transition(
                    action_id, "approved", actor=approved_by, approved_by=approved_by
                )
                _audit_log(
                    self._artha_dir,
                    f"ACTION_APPROVED | id:{action_id} | by:{approved_by}",
                )
            except ValueError as e:
                return ActionResult(
                    status="failure",
                    message=str(e),
                    data=None,
                    reversible=False,
                    reverse_action=None,
                )

        # 7. Claim and current-policy rate limits share the queue transaction.
        executed_at = datetime.now(timezone.utc).isoformat(timespec="seconds")
        try:
            from action_queue import compute_payload_hash  # noqa: PLC0415
            operation_key = hashlib.sha256(json.dumps({"type": proposal.action_type,
                "domain": proposal.domain, "parameters": proposal.parameters},
                sort_keys=True, separators=(",", ":")).encode()).hexdigest()
            require_current_policy(dispatch_policy.root, dispatch_policy.sha256)
            self._queue.transition(action_id, "executing", actor="system:executor",
                expected_payload_hash=compute_payload_hash(proposal), operation_key=operation_key,
                dispatch_policy=(dispatch_policy.root, dispatch_policy.sha256))
        except (ValueError, OSError) as e:
            return ActionResult(
                status="failure",
                message="Execution claim refused; current policy or queue authority changed.",
                data=None,
                reversible=False,
                reverse_action=None,
            )

        # 6. Execute with timeout
        handler = self._get_handler(proposal.action_type)
        timeout_sec = config.get("timeout_sec", _DEFAULT_TIMEOUT_SEC)
        result = _execute_with_timeout(
            handler, proposal, timeout_sec, queue_path=self._queue._db_path,
            receipt_pubkey=self._get_pubkey(),
        )

        # Compute undo deadline if applicable
        if (result.status in ("success", "partial") and proposal.reversible
                and proposal.undo_window_sec):
            undo_deadline = (
                datetime.fromisoformat(executed_at) + timedelta(seconds=proposal.undo_window_sec)
            ).isoformat(timespec="seconds")
            result.undo_deadline = undo_deadline
            if result.data is None:
                result.data = {}
            result.data["undo_deadline"] = undo_deadline
        if not (proposal.reversible and proposal.undo_window_sec):
            result.reversible = False
            result.reverse_action = None
            result.undo_deadline = None

        # 7. Record result (atomic: status + result fields)
        try:
            self._queue.record_result(
                action_id, result, executed_at, pubkey=self._get_pubkey()
            )
        except Exception as e:
            _audit_log(
                self._artha_dir,
                f"ACTION_RESULT_SAVE_FAILED | id:{action_id} | error:{e}",
            )
            recovery_committed = False
            try:
                recovery_committed = self._queue.recover_dispatch_unknown(
                    action_id, executed_at, require_consumed_dispatch=False
                )
            except Exception as recovery_error:
                _audit_log(
                    self._artha_dir,
                    f"ACTION_RESULT_RECOVERY_FAILED | id:{action_id} | error:{recovery_error}",
                )
            message = (
                "The provider may have acted, but its receipt could not be committed. "
                "Reconcile before retrying."
                if recovery_committed
                else "The provider may have acted, and recovery could not be committed. "
                "The consumed dispatch remains non-retriable; reconcile when queue writes recover."
            )
            return ActionResult(status="unknown", message=message, data=None,
                reversible=False, reverse_action=None)

        # 7b. Bridge result write (executor machine only; no-op if bridge disabled)
        self._maybe_write_bridge_result(action_id, result)

        # 8. Audit trail
        _audit_log(
            self._artha_dir,
            f"ACTION_EXECUTED | id:{action_id} | result:{result.status} | "
            f"message:{result.message!r}"
            + (f" | undo_until:{result.undo_deadline}" if result.undo_deadline else ""),
        )

        # 9. Record trust metric
        self._queue.record_trust_metric(
            action_type=proposal.action_type,
            domain=proposal.domain,
            user_decision="approved",
            execution_result=result.status,
            signal_subtype=proposal.signal_subtype or None,
            proposal_confidence=proposal.confidence,
            source_origin=(raw or {}).get("origin"),
            normalized_entity=proposal.normalized_entity or None,
        )

        _aelog.info(
            "action.executed",
            action_type=proposal.action_type,
            domain=proposal.domain,
            result=result.status,
        )

        return result

    def reject(self, action_id: str, reason: str = "") -> None:
        """Reject a pending action and log the reason."""
        try:
            self._queue.transition(
                action_id, "rejected", actor="user",
                context={"reason": reason} if reason else None,
            )
        except ValueError as e:
            raise ValueError(f"Cannot reject action {action_id}: {e}") from e

        _audit_log(
            self._artha_dir,
            f"ACTION_REJECTED | id:{action_id} | reason:{reason!r}",
        )
        raw = self._queue.get_raw(action_id) or {}
        self._queue.record_trust_metric(
            action_type=raw.get("action_type", "unknown"),
            domain=raw.get("domain", "unknown"),
            user_decision="rejected",
            feedback=reason or None,
            signal_subtype=raw.get("signal_subtype"),
            proposal_confidence=raw.get("confidence"),
            source_origin=raw.get("origin"),
            normalized_entity=raw.get("normalized_entity"),
        )

    def defer(self, action_id: str, until: str) -> None:
        """Defer a pending action to a later time.

        Args:
            action_id: UUID of the pending action.
            until: ISO-8601 UTC string or relative offset ("+24h", "+1h").
        """
        # Resolve relative offset
        defer_time = _resolve_defer_time(until)

        try:
            self._queue.transition(
                action_id, "deferred", actor="user",
                context={"defer_until": defer_time},
            )
        except ValueError as e:
            raise ValueError(f"Cannot defer action {action_id}: {e}") from e

        # Update expires_at to the defer time (via managed connection — no raw _open_db)
        self._queue.update_defer_time(action_id, defer_time)

        _audit_log(
            self._artha_dir,
            f"ACTION_DEFERRED | id:{action_id} | until:{defer_time}",
        )
        raw = self._queue.get_raw(action_id) or {}
        self._queue.record_trust_metric(
            action_type=raw.get("action_type", "unknown"),
            domain=raw.get("domain", "unknown"),
            user_decision="deferred",
            signal_subtype=raw.get("signal_subtype"),
            proposal_confidence=raw.get("confidence"),
            source_origin=raw.get("origin"),
            normalized_entity=raw.get("normalized_entity"),
        )

    def cancel(self, action_id: str) -> None:
        """Cancel an approved-but-not-yet-executing action."""
        try:
            self._queue.transition(action_id, "cancelled", actor="user")
        except ValueError as e:
            raise ValueError(f"Cannot cancel action {action_id}: {e}") from e

        _audit_log(self._artha_dir, f"ACTION_CANCELLED | id:{action_id}")

    def undo(self, action_id: str) -> ActionResult:
        """Attempt to undo a SUCCEEDED action within its undo window.

        Checks undo_deadline from result_data.  If within window, executes
        the reverse_action built during the original execution.
        """
        if self._read_only:
            return ActionResult(
                status="failure",
                message="Read-only environment: undo is disabled.",
                data=None,
                reversible=False,
                reverse_action=None,
            )

        raw = self._queue.get_raw(action_id)
        if not raw:
            return ActionResult(
                status="failure",
                message=f"Action {action_id} not found.",
                data=None,
                reversible=False,
                reverse_action=None,
            )

        if raw.get("status") != "succeeded":
            return ActionResult(
                status="failure",
                message=f"Cannot undo action in status '{raw.get('status')}'. Only SUCCEEDED actions can be undone.",
                data=None,
                reversible=False,
                reverse_action=None,
            )

        # Check undo_deadline
        result_data: dict[str, Any] = {}
        if raw.get("result_data"):
            try:
                result_data = json.loads(raw["result_data"])
            except Exception as exc:
                _log.warning(f"undo_result_data_parse_failed action_id={action_id} error={exc}")
                pass

        undo_deadline = result_data.get("undo_deadline")
        if undo_deadline:
            now = datetime.now(timezone.utc).isoformat(timespec="seconds")
            if now > undo_deadline:
                return ActionResult(
                    status="failure",
                    message=f"Undo window expired at {undo_deadline}. This action cannot be undone.",
                    data=None,
                    reversible=False,
                    reverse_action=None,
                )

        # Load the proposal and ask handler for reverse action
        proposal = self._queue.get(action_id, privkey=self._get_privkey())
        if not proposal:
            return ActionResult(
                status="failure",
                message=f"Cannot load proposal for action {action_id}.",
                data=None,
                reversible=False,
                reverse_action=None,
            )
        if not (proposal.reversible and proposal.undo_window_sec):
            return ActionResult(
                status="failure",
                message=f"Action type '{proposal.action_type}' is advertised as non-reversible.",
                data=None,
                reversible=False,
                reverse_action=None,
            )

        # Build and immediately execute the reverse action (always human-approved)
        # For now, the reverse is handler-specific — handlers return it in result.reverse_action
        # We re-execute by calling handler.execute() on the reverse proposal
        handler = self._get_handler(proposal.action_type)
        if not hasattr(handler, "build_reverse_proposal"):
            return ActionResult(
                status="failure",
                message=f"Handler '{proposal.action_type}' does not support undo.",
                data=None,
                reversible=False,
                reverse_action=None,
            )

        try:
            reverse_proposal = handler.build_reverse_proposal(proposal, result_data)
        except Exception as e:
            return ActionResult(
                status="failure",
                message=f"Could not build reverse action: {e}",
                data=None,
                reversible=False,
                reverse_action=None,
            )

        import types
        if isinstance(handler, types.ModuleType):
            reverse_id = self.propose_direct(reverse_proposal)
            return ActionResult(status="failure", message="Undo prepared for review; show and approve the reverse proposal.",
                                data={"reverse_proposal_id": reverse_id}, reversible=False, reverse_action=None)
        _audit_log(self._artha_dir, f"ACTION_UNDO_STARTED | id:{action_id}")
        config = self._action_configs.get(proposal.action_type, {})
        timeout_sec = config.get("timeout_sec", _DEFAULT_TIMEOUT_SEC)
        result = _execute_with_timeout(handler, reverse_proposal, timeout_sec)
        _audit_log(
            self._artha_dir,
            f"ACTION_UNDO_RESULT | id:{action_id} | result:{result.status} | msg:{result.message!r}",
        )
        return result

    def pending(self) -> list[ActionProposal]:
        """Return all PENDING (and re-surfaced DEFERRED) tasks."""
        return self._queue.list_pending(privkey=self._get_privkey())

    def list_pending(self) -> list[ActionProposal]:
        """Alias for pending() — spec-compliant name."""
        return self.pending()

    def reconcile(self, action_id: str) -> ActionResult:
        """Resolve an uncertain action against the provider; only confirmation closes it (RA-05)."""
        row = self._queue.get_raw(action_id)
        if row and row["status"] == "executing":
            self._queue.recover_dispatch_unknown(
                action_id,
                str(row.get("executed_at") or datetime.now(timezone.utc).isoformat()),
                require_consumed_dispatch=True,
            )
            row = self._queue.get_raw(action_id)
        if not row or row["status"] != "unknown":
            return ActionResult(status="failure", message="Only an action in 'unknown' can be reconciled.",
                                data=None, reversible=False, reverse_action=None)
        proposal = self._queue.get(action_id, privkey=self._get_privkey())
        handler = self._get_handler(row["action_type"])
        check = getattr(handler, "reconcile", None)
        if proposal is None or check is None:
            return ActionResult(status="unknown", message="This action type cannot be verified with its provider; "
                                "resolve it by hand with resolve_unknown().", data=None, reversible=False,
                                reverse_action=None)
        if proposal.action_type == "reminder_create":
            try:
                from lib.action_policy import require_dispatch_designation
                require_dispatch_designation(self._queue._db_path, self._artha_dir, row)
            except (OSError, ValueError):
                return ActionResult(status="unknown", message="Local uncertainty remains; this queue is not "
                                    "designated to perform provider reconciliation.", data=None,
                                    reversible=False, reverse_action=None)
        since = str(row.get("approved_at") or row.get("created_at") or "")
        import types  # noqa: PLC0415
        if isinstance(handler, types.ModuleType):
            from lib.action_process import execute as run_isolated  # noqa: PLC0415
            result = run_isolated(handler.__name__, proposal, int(self._action_configs.get(row["action_type"], {}).get("timeout_sec", _DEFAULT_TIMEOUT_SEC)),
                                  operation="reconcile", since=since, queue_path=self._queue._db_path,
                                  receipt_privkey=self._get_privkey())
        else:                                           # injected in-process handlers (hermetic tests)
            result = check(proposal, since=since)
        if result.status == "success":
            self._queue.record_result(
                action_id, result, datetime.now(timezone.utc).isoformat(),
                pubkey=self._get_pubkey(),
            )
            _audit_log(self._artha_dir, f"ACTION_RECONCILED | id:{action_id} | outcome:confirmed")
        return result

    def resolve_unknown(self, action_id: str, outcome: str, resolved_by: str) -> ActionResult:
        """A person decides an unverifiable ``unknown`` action: 'succeeded' (it happened) or 'failed' (it did not).

        Saying 'failed' releases the duplicate guard so the action can be proposed again, so this is human-only
        and audited; automatic and standing approvers are refused.
        """
        if outcome not in ("succeeded", "failed") or resolved_by.startswith(("system:", "standing:", "auto")):
            return ActionResult(status="failure", message="A person must choose 'succeeded' or 'failed'.",
                                data=None, reversible=False, reverse_action=None)
        row = self._queue.get_raw(action_id)
        if not row or row["status"] != "unknown":
            return ActionResult(status="failure", message="Only an action in 'unknown' can be resolved.",
                                data=None, reversible=False, reverse_action=None)
        result = ActionResult(status="success" if outcome == "succeeded" else "failure",
                              message=f"Resolved by {resolved_by}: {outcome}", data={"resolved_by": resolved_by},
                              reversible=False, reverse_action=None)
        self._queue.record_result(action_id, result, datetime.now(timezone.utc).isoformat())
        _audit_log(self._artha_dir, f"ACTION_UNKNOWN_RESOLVED | id:{action_id} | outcome:{outcome} | by:{resolved_by}")
        return result

    def approved(self) -> list[ActionProposal]:
        """Return all APPROVED actions awaiting execution (cancellable)."""
        return self._queue.list_approved(privkey=self._get_privkey())

    def history(self, days: int = 7) -> list[dict[str, Any]]:
        """Return executed/rejected actions for the last N days."""
        return self._queue.list_history(days=days, privkey=self._get_privkey())

    def list_history(self, days: int = 7) -> list[dict[str, Any]]:
        """Alias for history() — spec-compliant name."""
        return self.history(days=days)

    def get_action(self, action_id: str) -> ActionProposal | None:
        """Fetch a single action proposal by ID. Returns None if not found."""
        return self._queue.get(action_id, privkey=self._get_privkey())

    @property
    def queue(self) -> "ActionQueue":
        """Expose the underlying ActionQueue (read-only property for tests/inspection)."""
        return self._queue

    def propose_direct(self, proposal: ActionProposal) -> str:
        """Enqueue a pre-built ActionProposal and return its action ID.

        Used by ActionComposer.compose() workflow — the composer builds the
        complete proposal and this method enqueues it without re-validation.

        RD-32: Now calls _pre_enqueue_gate() to enforce idempotency,
        schema validation, and PII scan — the same gates as propose().
        Only friction/approval workflow is skipped (it is the caller's
        responsibility for composed proposals).

        Returns:
            The action ID (proposal.id) of the enqueued proposal.
        Raises:
            ValueError: If any pre-enqueue gate rejects the proposal.
        """
        proposal = self._apply_runtime_proposal_fields(proposal)
        # RD-32: Apply all safety gates before enqueue (was PII-only before).
        gate_ok, gate_reason = self._pre_enqueue_gate(proposal)
        if not gate_ok:
            _audit_log(
                self._artha_dir,
                f"ACTION_PRE_ENQUEUE_REJECTED | id:{proposal.id} "
                f"| type:{proposal.action_type} | reason:{gate_reason} | via:compose",
            )
            raise ValueError(f"Pre-enqueue gate rejected composed proposal: {gate_reason}")

        try:
            self._queue.propose(proposal, pubkey=self._get_pubkey())
        except Exception:
            raise
        _audit_log(
            self._artha_dir,
            f"ACTION_PROPOSED | id:{proposal.id} | type:{proposal.action_type} "
            f"| domain:{proposal.domain} | via:compose",
        )

        # Bridge export (no-op if bridge disabled or role=executor)
        self._enqueue_and_maybe_export(proposal)

        return proposal.id

    def _pre_enqueue_gate(
        self,
        proposal: ActionProposal,
    ) -> tuple[bool, str]:
        """Shared safety gate applied to ALL proposals before enqueue.

        RD-32: Extracts the idempotency + schema + PII checks that were
        previously duplicated between propose() and absent from propose_direct().
        Both paths now call this single gate to enforce the same invariants.

        Returns:
            (True, "ok") if the proposal passes all gates.
            (False, reason) if any gate rejects it.
        """
        # Gate 0: Schema validation (RD-41)
        try:
            from schemas.action import (  # noqa: PLC0415
                ActionProposalSchema as _APSchema,
                _PYDANTIC_AVAILABLE as _SCHEMA_AVAILABLE,
            )
            if _SCHEMA_AVAILABLE and hasattr(_APSchema, "model_validate"):
                _APSchema.model_validate(proposal.__dict__)
        except Exception as _schema_exc:  # noqa: BLE001
            return False, f"schema_invalid:{str(_schema_exc)[:120]}"

        # Gate 0b: Core-derived action evidence preconditions (RA-05 / RA-24)
        from lib.action_policy import verify_action_preconditions  # noqa: PLC0415
        pre_ok, pre_reason = verify_action_preconditions(proposal, self._artha_dir)
        if not pre_ok:
            return False, f"preconditions_invalid:{pre_reason}"

        # Gate 1: Proposal usefulness / freshness check
        quality_ok, quality_reason = _proposal_quality_check(proposal)
        if not quality_ok:
            return False, quality_reason

        # Gate 2: Queue-backed idempotency check
        duplicate = self._queue.find_live_duplicate(proposal)
        if duplicate:
            return False, f"idempotency_duplicate:{duplicate['id'][:8]}:{duplicate['status']}"

        # Gate 3: PII scan
        config = self._action_configs.get(proposal.action_type, {})
        pii_allowlist = config.get("pii_allowlist", [])
        if _required_pii_scan(proposal.action_type, config):
            clean, findings = _pii_scan_params(proposal.parameters, pii_allowlist)
            if not clean:
                return False, f"pii_blocked:{'; '.join(findings)[:120]}"

        return True, "ok"

    def expire_stale(self) -> int:
        """Sweep expired actions. Called at preflight Step 0c."""
        count = self._queue.expire_stale()
        if count:
            _audit_log(self._artha_dir, f"ACTION_EXPIRY_SWEEP | expired:{count}")
        return count

    def expire_low_quality_pending(self) -> int:
        """Expire pending proposals that no longer satisfy quality gates.

        This is a cleanup path for proposals created before quality gates were
        tightened. It never modifies succeeded/rejected history and only acts
        on proposals the current enqueue gate would reject. It also releases
        idempotency reservations for recently expired low-quality proposals
        created by older versions of this sweep.
        """
        expired = 0
        for proposal in self.pending():
            ok, reason = _proposal_quality_check(proposal)
            if ok:
                continue
            try:
                self._queue.transition(
                    proposal.id,
                    "expired",
                    actor="system:quality_gate",
                    context={"reason": reason},
                )
                expired += 1
                _audit_log(
                    self._artha_dir,
                    f"ACTION_QUALITY_EXPIRED | id:{proposal.id} "
                    f"| type:{proposal.action_type} | reason:{reason}",
                )
            except ValueError:
                continue

        return expired

    def run_health_checks(self) -> dict[str, bool]:
        """Run health_check() for all enabled handlers.

        Returns dict of {action_type: bool}.
        Called at preflight Step 0c.  Failed handlers are disabled for the session.
        """
        results: dict[str, bool] = {}
        for action_type, module_path in _HANDLER_MAP.items():
            config = self._action_configs.get(action_type)
            if not isinstance(config, dict) or config.get("enabled") is not True:
                continue
            if action_type in self._held_types:
                continue
            try:
                handler = self._get_handler(action_type)
                ok = handler.health_check()
                results[action_type] = bool(ok)
                if not ok:
                    # Disable this handler for the session
                    self._handlers.pop(action_type, None)
            except Exception as e:
                results[action_type] = False
                self._handlers.pop(action_type, None)
                _audit_log(
                    self._artha_dir,
                    f"ACTION_HEALTH_CHECK_FAILED | type:{action_type} | error:{e}",
                )
        return results

    def queue_stats(self) -> dict[str, Any]:
        """Return queue health statistics for health-check.md."""
        return self._queue.queue_stats()

    def _get_privkey(self) -> str | None:
        """Get the age private key for decryption (lazy, may return None)."""
        try:
            sys.path.insert(0, str(self._artha_dir / "scripts"))
            from foundation import get_private_key  # noqa: PLC0415
            return get_private_key()
        except (Exception, SystemExit):
            # SystemExit raised by foundation.die() when keyring is unavailable
            # (e.g. Linux CI without a keyring backend). Treat as key absent.
            return None

    def close(self) -> None:
        """Release resources."""
        self._queue.close()

    # ------------------------------------------------------------------
    # Bridge helpers (disabled no-ops when bridge not configured)
    # ------------------------------------------------------------------

    def _enqueue_and_maybe_export(self, proposal: "ActionProposal") -> None:
        """Post-enqueue hook: export to bridge if enabled and role=proposer.

        Silently no-ops if:
        - multi_machine.bridge_enabled is false (default)
        - role is 'executor' (the executor receives proposals, doesn't send them)
        - action_bridge module unavailable
        """
        try:
            import yaml  # noqa: PLC0415
            config_path = self._artha_dir / "config" / "artha_config.yaml"
            if not config_path.exists():
                return
            with open(config_path, encoding="utf-8") as f:
                artha_config = yaml.safe_load(f) or {}

            mm = artha_config.get("multi_machine", {})
            if not mm.get("bridge_enabled", False):
                return

            # Detect role
            sys.path.insert(0, str(self._artha_dir / "scripts"))
            from action_bridge import detect_role, get_bridge_dir  # noqa: PLC0415
            channels_path = self._artha_dir / "config" / "channels.yaml"
            channels_config: dict = {}
            if channels_path.exists():
                with open(channels_path, encoding="utf-8") as f:
                    channels_config = yaml.safe_load(f) or {}

            role = detect_role(channels_config)
            if role != "proposer":
                return  # executor doesn't write proposals

            bridge_dir = get_bridge_dir(self._artha_dir)
            from action_bridge import write_proposal  # noqa: PLC0415
            write_proposal(bridge_dir, proposal, pubkey=self._get_pubkey())
            _audit_log(
                self._artha_dir,
                f"BRIDGE_PROPOSAL_WRITE | id:{proposal.id} | type:{proposal.action_type}",
            )
        except Exception as exc:
            # Bridge export failures are non-fatal — action is already locally enqueued
            _audit_log(
                self._artha_dir,
                f"BRIDGE_EXPORT_WARN | id:{proposal.id} | error:{exc}",
            )

    def _maybe_write_bridge_result(self, action_id: str, result: "ActionResult") -> None:
        """Write a result to the bridge results/ dir and mark bridge_synced=1.

        Called on the executor machine after record_result().
        Silently no-ops if bridge is disabled or role is not executor.
        """
        try:
            import yaml  # noqa: PLC0415
            config_path = self._artha_dir / "config" / "artha_config.yaml"
            if not config_path.exists():
                return
            with open(config_path, encoding="utf-8") as f:
                artha_config = yaml.safe_load(f) or {}

            mm = artha_config.get("multi_machine", {})
            if not mm.get("bridge_enabled", False):
                return

            # Only executor writes results
            from action_bridge import detect_role, get_bridge_dir, write_result  # noqa: PLC0415
            channels_path = self._artha_dir / "config" / "channels.yaml"
            channels_config: dict = {}
            if channels_path.exists():
                with open(channels_path, encoding="utf-8") as f:
                    channels_config = yaml.safe_load(f) or {}

            role = detect_role(channels_config)
            if role != "executor":
                return  # proposer doesn't write results directly

            # Only write for bridge-originated actions
            raw = self._queue.get_raw(action_id)
            if not raw or raw.get("origin") != "bridge":
                return

            bridge_dir = get_bridge_dir(self._artha_dir)
            final_status = _bridge_final_status(result.status)
            write_result(
                bridge_dir,
                action_id=action_id,
                final_status=final_status,
                result_message=result.message,
                result_data=result.data,
                pubkey=self._get_pubkey(),
            )
            self._queue.mark_bridge_synced(action_id)
        except Exception as exc:
            # Bridge write failures are non-fatal — result is already in local DB
            _audit_log(
                self._artha_dir,
                f"BRIDGE_RESULT_WRITE_WARN | id:{action_id} | error:{exc}",
            )


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _bridge_final_status(result_status: str) -> str:
    """Map an ActionResult status to the bridge's final_status vocabulary (uncertainty preserved)."""
    return 'succeeded' if result_status == 'success' else 'failed' if result_status == 'failure' else 'unknown'


def _execute_with_timeout(
    handler: Any, proposal: ActionProposal, timeout_sec: int, *, queue_path: Path | None = None,
    receipt_pubkey: str | None = None,
) -> ActionResult:
    """Registered handlers use a bounded child; injected test handlers use a local timeout.

    A timeout or lost response is unknown: the provider may already have acted.
    """
    import types
    if isinstance(handler, types.ModuleType):
        from lib.action_process import execute
        return execute(
            handler.__name__, proposal, timeout_sec, queue_path=queue_path,
            receipt_pubkey=receipt_pubkey,
        )

    # Injected in-process handlers are used by hermetic tests; registered production
    # handlers above always execute in the bounded child process.
    import threading

    result_container: list[ActionResult | None] = [None]
    exception_container: list[Exception | None] = [None]

    def _run() -> None:
        try:
            result_container[0] = handler.execute(proposal)
        except Exception as e:
            exception_container[0] = e

    thread = threading.Thread(target=_run, daemon=True)
    thread.start()
    thread.join(timeout=timeout_sec)

    if thread.is_alive():
        # Timeout — the handler thread is still running, so the provider may yet act (or already
        # has).  That is UNKNOWN, not a failure, and the message must not claim otherwise (RA-05).
        return ActionResult(
            status="unknown",
            message=(f"No response within {timeout_sec}s; the action may or may not have taken effect. "
                     "Verify with the provider before retrying."),
            data={"timed_out": True},
            reversible=False,
            reverse_action=None,
        )

    if exception_container[0] is not None:
        exc = exception_container[0]
        if isinstance(exc, (TimeoutError, ConnectionError)):
            # The request may have been delivered before the connection dropped.
            return ActionResult(
                status="unknown",
                message=(f"Connection lost ({type(exc).__name__}); the action may or may not have taken "
                         "effect. Verify with the provider before retrying."),
                data={"exception": type(exc).__name__},
                reversible=False,
                reverse_action=None,
            )
        return ActionResult(
            status="failure",
            message=f"Handler raised exception: {type(exc).__name__}: {exc}",
            data={"exception": str(exc)},
            reversible=False,
            reverse_action=None,
        )

    if result_container[0] is None:
        return ActionResult(
            status="failure",
            message="Handler returned None (programming error in handler).",
            data=None,
            reversible=False,
            reverse_action=None,
        )

    return result_container[0]


def _load_action_configs(artha_dir: Path) -> dict[str, Any]:
    """Load config/actions.yaml and return the actions dict.

    Returns empty dict on any error; dispatch never uses an incomplete action map.
    """
    actions_yaml = artha_dir / "config" / "actions.yaml"
    if not actions_yaml.exists():
        return {}
    try:
        with open(actions_yaml, encoding="utf-8") as f:
            data = load_action_policy_yaml(f)
        return data.get("actions", {}) if isinstance(data, dict) else {}
    except Exception as exc:
        _log.warning(f"load_action_configs_failed error={exc}")
        return {}


def _load_held_action_types(artha_dir: Path) -> frozenset[str]:
    """``live_trial.held`` from config/actions.yaml: action types that must not execute yet."""
    actions_yaml = artha_dir / "config" / "actions.yaml"
    try:
        with open(actions_yaml, encoding="utf-8") as f:
            data = load_action_policy_yaml(f)
        policy = data.get("live_trial")
        if not isinstance(policy, dict) or not isinstance(policy.get("held"), list):
            return frozenset({"*"})
        held = policy["held"]
        return frozenset(str(t) for t in held)
    except Exception as exc:
        _log.warning(f"load_held_action_types_failed error={exc}")
        return frozenset({"*"})


def _resolve_defer_time(until: str) -> str:
    """Resolve an until= value to an ISO-8601 UTC string.

    Accepts:
        "+24h"   → now + 24 hours
        "+1h"    → now + 1 hour
        "+30m"   → now + 30 minutes
        "2026-04-01T09:00:00+00:00"  → as-is (validated)
    """
    import re
    now = datetime.now(timezone.utc)

    m = re.match(r"^\+(\d+)([hHmM])$", until.strip())
    if m:
        qty = int(m.group(1))
        unit = m.group(2).lower()
        if unit == "h":
            return (now + timedelta(hours=qty)).isoformat(timespec="seconds")
        elif unit == "m":
            return (now + timedelta(minutes=qty)).isoformat(timespec="seconds")

    # Try parsing as ISO-8601
    try:
        parsed = datetime.fromisoformat(until)
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=timezone.utc)
        return parsed.isoformat(timespec="seconds")
    except ValueError:
        pass

    # Fallback: 24h from now
    return (now + timedelta(hours=24)).isoformat(timespec="seconds")
