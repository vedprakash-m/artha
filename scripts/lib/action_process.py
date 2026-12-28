"""Short-lived action process with a minimal environment and fixed provider egress.

The parent retains approval/operation authority. The child accepts one exact proposal,
cannot start other processes, and dies on expiry or parent loss. An uncertain child
exit never authorizes retry. This is containment for trusted handlers, not an OS sandbox.
"""

from __future__ import annotations

import importlib
import json
import os
import re
import socket
import sqlite3
import subprocess
import sys
import threading
import time
from dataclasses import asdict, replace
from datetime import datetime, timezone
from contextlib import closing
from pathlib import Path
from typing import Any

_SCRIPTS = Path(__file__).resolve().parents[1]
if str(_SCRIPTS) not in sys.path:
    sys.path.insert(0, str(_SCRIPTS))

from actions.base import ActionProposal, ActionResult, VALID_RESULT_STATUSES

_DEFAULT_RUNNER = subprocess.run

PROVIDERS = {
    "actions.reminder_create": frozenset({"graph.microsoft.com", "login.microsoftonline.com"}),
    "actions.todo_sync_action": frozenset({"graph.microsoft.com", "login.microsoftonline.com"}),
    "actions.email_send": frozenset({"gmail.googleapis.com", "www.googleapis.com", "oauth2.googleapis.com"}),
    "actions.email_reply": frozenset({"gmail.googleapis.com", "www.googleapis.com", "oauth2.googleapis.com"}),
    "actions.calendar_create": frozenset({"www.googleapis.com", "oauth2.googleapis.com"}),
    "actions.calendar_modify": frozenset({"www.googleapis.com", "oauth2.googleapis.com"}),
    "actions.slack_send": frozenset({"slack.com"}),
    "actions.todoist_sync": frozenset({"api.todoist.com"}),
    "actions.whatsapp_send": frozenset(),
    "actions.apple_reminders_sync": frozenset(),
    "actions.instruction_sheet": frozenset(),
}


# Interpreter plumbing only, never credentials: a Python that is not on the default library path (for example the CI
# toolcache build or a framework install) cannot even start without these.  Provider secrets stay out of the child.
_CHILD_ENV = ("SYSTEMROOT", "WINDIR", "LANG", "HOME", "USERPROFILE", "HOMEDRIVE", "HOMEPATH",
              "ARTHA_LOCAL_DIR",
              "PATH", "TMPDIR", "TEMP", "TMP", "PYTHONHOME",
              "LD_LIBRARY_PATH", "DYLD_LIBRARY_PATH", "DYLD_FALLBACK_LIBRARY_PATH")
_ERROR_LINE = re.compile(r"^([A-Za-z_][\w.]*(?:Error|Exception|Exit|Interrupt))\b")


def _child_failure_class(stderr: str) -> str:
    """Exception class of a crashed child (never its message, which could carry paths or values)."""
    lines = [ln for ln in (stderr or "").strip().splitlines() if ln.strip()]
    match = _ERROR_LINE.match(lines[-1]) if lines else None
    return match.group(1) if match else "no error class"


def execute(module: str, proposal: ActionProposal, timeout: int, *, runner=_DEFAULT_RUNNER,
            operation: str = "execute", since: str = "", queue_path: Path | None = None,
            receipt_pubkey: str | None = None, receipt_privkey: str | None = None) -> ActionResult:
    """Run one handler operation (``execute`` or ``reconcile``) in the bounded child.

    Reconciliation asks the provider, so it gets the same minimal environment and egress policy as execution; it can
    only ever *confirm* an effect, and a child that does not return a receipt leaves the action ``unknown``.
    """
    if operation not in ("execute", "reconcile"):
        raise ValueError("unsupported action operation")
    if module not in PROVIDERS:
        return ActionResult(
            "failure", "This action has no isolated provider policy; use an instruction sheet.", None, False, None
        )
    from actions import _HANDLER_MAP
    if _HANDLER_MAP.get(proposal.action_type) != module:
        return ActionResult('failure', 'The handler does not match the approved action type.', None, False, None)
    if proposal.action_type == "todo_sync":
        from todo_sync import verify_approved_list_ids
        try:
            verify_approved_list_ids(proposal.parameters.get("list_ids"))
        except PermissionError as exc:
            return _pre_dispatch_failure(
                queue_path, proposal, operation, f"An approved queue claim is required; {exc}.",
            )
    try:
        authority = _authorize(queue_path, proposal, operation, consume=False)
    except _NoReceipt:
        return ActionResult('unknown', 'An action child already consumed this claim; reconcile before retrying.',
                            None, False, None)
    except (OSError, ValueError, sqlite3.Error):
        return _pre_dispatch_failure(queue_path, proposal, operation, 'An approved queue claim is required.')
    from lib.action_credentials import CredentialCapabilityError, prepare
    try:
        evidence = _prepare_evidence(queue_path, proposal)
    except Exception:
        return _pre_dispatch_failure(queue_path, proposal, operation,
                                     'Current evidence authorization is unavailable; review again.')
    try:
        credentials = prepare(module, proposal, timeout, operation=operation, since=since)
    except CredentialCapabilityError as exc:
        from lib.credentials import CredentialStoreFull

        message = (CredentialStoreFull.message if str(exc) == CredentialStoreFull.message
                   else 'Action credentials unavailable; authenticate through setup.')
        return _pre_dispatch_failure(queue_path, proposal, operation, message)
    try:
        authority = _authorize(queue_path, proposal, operation, consume=False)
    except _NoReceipt:
        return ActionResult('unknown', 'An action child already consumed this claim; reconcile before retrying.',
                            None, False, None)
    except (OSError, ValueError, sqlite3.Error) as exc:
        if "designation" in str(exc).lower():
            return _pre_dispatch_failure(
                queue_path, proposal, operation,
                "The owner designation is unavailable; dispatch remains held.",
            )
        return _pre_dispatch_failure(queue_path, proposal, operation,
                                     'Dispatch authority changed during credential preparation; review again.')
    try:
        receipt_age_bin = (
            _resolve_receipt_encryptor(proposal, queue_path, receipt_pubkey)
            if operation == "execute" else None
        )
    except (CredentialCapabilityError, OSError, ValueError, RuntimeError):
        return _pre_dispatch_failure(
            queue_path, proposal, operation,
            "Dispatch receipt encryption is unavailable; no provider effect was attempted.",
        )
    environment = {k: v for k, v in os.environ.items() if k in _CHILD_ENV}
    environment["ARTHA_NO_REEXEC"] = "1"          # the child already runs on the right interpreter; never re-exec into a venv
    try:
        receipt = (
            _read_dispatch_receipt(queue_path, proposal.id, privkey=receipt_privkey)
            if operation == "reconcile" else None
        )
    except (OSError, ValueError, sqlite3.Error):
        return ActionResult(
            "unknown", "A durable dispatch receipt could not be verified; reconcile before retrying.",
            None, False, None,
        )
    from lib.action_policy import designation_record_path
    try:
        record_path = (
            designation_record_path(Path(authority["policy_root"]))
            if queue_path is not None else None
        )
    except (OSError, ValueError, sqlite3.Error):
        return _pre_dispatch_failure(queue_path, proposal, operation,
                                     "The owner designation is unavailable; dispatch remains held.")
    envelope = {"module": module, "proposal": asdict(proposal), "parent": os.getpid(), "timeout": timeout,
                "operation": operation, "since": since, "queue_path": str(queue_path), "credentials": credentials,
                "evidence": evidence, "receipt": receipt, "receipt_pubkey": receipt_pubkey,
                "receipt_age_bin": str(receipt_age_bin) if receipt_age_bin else None,
                "designation_path": str(record_path) if record_path is not None else None,
                "policy_root": authority.get("policy_root") if authority else ""}
    encoded_envelope = json.dumps(envelope).encode("utf-8")
    try:
        command = [sys.executable, str(Path(__file__).resolve())]
        if runner is _DEFAULT_RUNNER:
            from connectors.bounded_process import run_bounded
            bounded = run_bounded(
                command,
                timeout=timeout + 2,
                stdout_limit=1_000_000,
                stderr_limit=128_000,
                cleanup_grace=1.0,
                input=encoded_envelope,
                env=environment,
                cwd=str(_SCRIPTS.parent),
            )
            stdout = bounded.stdout.decode("utf-8", errors="replace")
            stderr = bounded.stderr.decode("utf-8", errors="replace")
            if bounded.stdout_truncated:
                raise _NoReceipt("action receipt output exceeded bound")
            if bounded.returncode:
                raise _NoReceipt(_child_failure_class(stderr))
        else:
            result = runner(
                command,
                input=encoded_envelope.decode("utf-8"),
                capture_output=True,
                text=True,
                env=environment,
                cwd=str(_SCRIPTS.parent),
                timeout=timeout + 2,
                check=False,
            )
            stdout = result.stdout
            stderr = getattr(result, "stderr", "") or ""
            if result.returncode or len(stdout) > 1_000_000:
                raise _NoReceipt(_child_failure_class(stderr))
        outcome = json.loads(stdout)
        if (not isinstance(outcome, dict) or not isinstance(outcome.get('status'), str)
                or outcome['status'] not in VALID_RESULT_STATUSES or not isinstance(outcome.get('message'), str)
                or type(outcome.get('reversible')) is not bool
                or (outcome.get('data') is not None and not isinstance(outcome['data'], dict))):
            raise ValueError('invalid action receipt')
        if isinstance(outcome.get("reverse_action"), dict):
            outcome["reverse_action"] = ActionProposal(**outcome["reverse_action"])
        return ActionResult(**outcome)
    except (OSError, RuntimeError, ValueError, TypeError, subprocess.TimeoutExpired) as exc:
        why = exc.reason if isinstance(exc, _NoReceipt) else type(exc).__name__
        return ActionResult(
            "unknown",
            f"The isolated action did not return a verified receipt ({why}); reconcile before retrying.",
            None,
            False,
            None,
        )


class _NoReceipt(ValueError):
    def __init__(self, reason: str):
        super().__init__(reason)
        self.reason = reason


class _BoundedDiagnosticSink:
    """Discard child diagnostics without retaining an unbounded in-memory copy."""

    encoding = "utf-8"

    def write(self, value: str) -> int:
        return len(value)

    def flush(self) -> None:
        return None


class _BoundedReceiptSink:
    def __init__(self, target: Any, limit: int) -> None:
        self.target = target
        self.remaining = limit

    def write(self, value: str) -> int:
        size = len(value.encode("utf-8"))
        if size > self.remaining:
            raise ValueError("action receipt output exceeded bound")
        self.remaining -= size
        return self.target.write(value)


def _pre_dispatch_failure(queue_path: Path | None, proposal: ActionProposal, operation: str,
                          message: str) -> ActionResult:
    uncertain = operation == 'reconcile'
    try:
        if queue_path is not None and queue_path.is_file():
            with closing(sqlite3.connect(queue_path.resolve().as_uri() + '?mode=ro', uri=True)) as db:
                uncertain = uncertain or db.execute(
                    'SELECT 1 FROM action_dispatch_receipts WHERE action_id=?', (proposal.id,)).fetchone() is not None
    except (OSError, sqlite3.Error):
        uncertain = True
    if uncertain:
        message += ' A prior dispatch cannot be ruled out; reconcile before retrying.'
    return ActionResult('unknown' if uncertain else 'failure', message, None, False, None)


def _authorize(queue_path: Path | None, proposal: ActionProposal, operation: str, *, consume: bool,
               evidence: Any = None, read_head: Any = None,
               record_path: Path | None = None) -> dict[str, str]:
    """Require the executor's durable approval and claim before loading any provider code.

    The worker consumes each execution once. A crash after consumption leaves the existing claim uncertain;
    neither a diagnostic invocation nor a second child can replay it. This protects trusted local entry points,
    not an attacker who can rewrite the queue or Python code under the same OS account.
    """
    from action_queue import compute_payload_hash
    from actions import _HANDLER_MAP
    from catchup_core.session_lock import require_active_installation
    if queue_path is not None:
        require_active_installation(queue_path.parent)
    if queue_path is None or not Path(queue_path).is_file() or operation not in ("execute", "reconcile"):
        raise ValueError("missing dispatch authority")
    mode = "rw" if consume and operation == "execute" else "ro"
    with closing(sqlite3.connect(Path(queue_path).resolve().as_uri() + f"?mode={mode}", uri=True)) as db:
        if consume and operation == 'execute':
            db.execute('BEGIN IMMEDIATE')
        expected = compute_payload_hash(proposal)
        row = db.execute("SELECT a.status,a.payload_hash,a.approved_payload_hash,o.operation_key "
            "FROM actions a JOIN effect_operations o ON o.action_id=a.id "
            "WHERE a.id=? AND o.payload_hash=?", (proposal.id, expected)).fetchone()
        wanted = "unknown" if operation == "reconcile" else "executing"
        if not row or row[0] != wanted or row[1] != expected or row[2] != expected:
            raise ValueError("queue claim does not authorize this exact payload")
        if proposal.action_type not in _HANDLER_MAP:
            raise ValueError("unregistered action type")
        if operation == 'execute' and not consume and db.execute(
                'SELECT 1 FROM action_dispatch_receipts WHERE action_id=?', (proposal.id,)).fetchone():
            raise _NoReceipt('dispatch already consumed')
        if operation == 'execute':
            _authorize_current_policy(
                db, proposal, queue_path=Path(queue_path), evidence=evidence, read_head=read_head,
                record_path=record_path,
            )
        else:
            _authorize_reconciliation_evidence(
                db, proposal, queue_path=Path(queue_path), evidence=evidence, read_head=read_head,
                record_path=record_path,
            )
        if consume and operation == "execute":
            with db:
                db.execute("INSERT INTO action_dispatch_receipts(operation_key,action_id) VALUES(?,?)",
                           (row[3], proposal.id))
        policy_root = db.execute(
            "SELECT policy_root,policy_sha256 FROM action_dispatch_policies WHERE action_id=?",
            (proposal.id,),
        ).fetchone()
        from lib.action_policy import _PROVIDER_ACTION_TYPES, queue_identity
        authority_queue_id = (
            queue_identity(Path(queue_path))
            if proposal.action_type in _PROVIDER_ACTION_TYPES else ""
        )
        return {
            "claim_id": str(row[3]), "payload_hash": expected, "action_id": proposal.id,
            "policy_root": str(policy_root[0]) if policy_root else "",
            "policy_sha256": str(policy_root[1]) if policy_root else "",
            "queue_path": str(Path(queue_path).resolve()),
            "authority_queue_id": authority_queue_id,
            "approved_operation": str(proposal.parameters.get("mode", operation)),
            "destination": (
                "microsoft.todo"
                if proposal.action_type == "todo_sync"
                else str(proposal.action_type)
            ),
            "account_scope": (
                str(proposal.parameters.get("account_scope", "msgraph.personal"))
                if proposal.action_type in {"todo_sync", "reminder_create"}
                else "approved-provider"
            ),
            "provider_lists": json.dumps(
                proposal.parameters.get("list_ids", {}),
                sort_keys=True,
                separators=(",", ":"),
            ),
        }


def _authorize_reconciliation_evidence(db: sqlite3.Connection, proposal: ActionProposal, *,
                                       queue_path: Path | None = None,
                                       record_path: Path | None = None,
                                       evidence: Any = None, read_head: Any = None) -> None:
    """An outcome query may redisclose reviewed data and therefore needs current consent.

    Action enablement/pause/approval expiry govern new effects; they do not prevent
    a currently authorized owner from resolving an existing uncertain effect.
    """
    from lib.action_policy import (
        load_dispatch_policy, require_action_dispatch_eligibility,
        require_action_preconditions, require_dispatch_designation,
    )
    db.row_factory = sqlite3.Row
    binding = db.execute('SELECT policy_root FROM action_dispatch_policies WHERE action_id=?',
                         (proposal.id,)).fetchone()
    if binding is None:
        raise ValueError('reconciliation has no evidence policy binding')
    policy_revision = None
    policy_columns = {
        row[1] for row in db.execute('PRAGMA table_info(action_dispatch_policies)')
    }
    if 'policy_sha256' in policy_columns:
        policy_revision = db.execute(
            'SELECT policy_sha256 FROM action_dispatch_policies WHERE action_id=?',
            (proposal.id,),
        ).fetchone()[0]
    policy = None
    if proposal.action_type != "instruction_sheet":
        try:
            policy = load_dispatch_policy(Path(binding['policy_root']), proposal.action_type)
        except (OSError, ValueError):
            if proposal.action_type != "reminder_create":
                raise
    if policy is not None:
        if policy_revision is None:
            raise ValueError('reconciliation has no approved policy revision')
        require_action_dispatch_eligibility(
            policy, proposal.action_type, expected_sha256=policy_revision
        )
    queue_path = queue_path or Path(db.execute("PRAGMA database_list").fetchone()[2])
    row = db.execute('SELECT * FROM actions WHERE id=?', (proposal.id,)).fetchone()
    designation_row = dict(row)
    designation_row["action_type"] = proposal.action_type
    from lib.action_policy import _PROVIDER_ACTION_TYPES, queue_identity
    if (
        proposal.action_type in _PROVIDER_ACTION_TYPES
        and not designation_row.get("authority_queue_id")
    ):
        designation_row["authority_queue_id"] = queue_identity(Path(queue_path))
    require_dispatch_designation(
        queue_path, Path(binding['policy_root']), designation_row,
        record_path=record_path,
    )
    pre = proposal.parameters.get('preconditions')
    if (proposal.action_type != "reminder_create" and not pre
            and proposal.source_skill != 'catchup_core'):
        return
    require_action_preconditions(proposal, Path(binding['policy_root']), raw_row=dict(row),
        evidence_context=evidence, evidence_queue=db, evidence_head_reader=read_head)


def _authorize_current_policy(db: sqlite3.Connection, proposal: ActionProposal, *, queue_path: Path | None = None,
                              record_path: Path | None = None,
                              evidence: Any = None, read_head: Any = None) -> None:
    from lib.action_policy import authorize_dispatch_policy, load_dispatch_policy, require_dispatch_designation
    db.row_factory = sqlite3.Row
    binding = db.execute('SELECT policy_root,policy_sha256 FROM action_dispatch_policies WHERE action_id=?',
                         (proposal.id,)).fetchone()
    if not binding:
        raise ValueError('execution claim has no current policy binding')
    policy = load_dispatch_policy(Path(binding['policy_root']), proposal.action_type)
    if policy.sha256 != binding['policy_sha256']:
        raise ValueError('action policy changed after approval')
    queue_path = queue_path or Path(db.execute("PRAGMA database_list").fetchone()[2])
    row = db.execute('SELECT * FROM actions WHERE id=?', (proposal.id,)).fetchone()
    designation_row = dict(row)
    designation_row["action_type"] = proposal.action_type
    from lib.action_policy import _PROVIDER_ACTION_TYPES, queue_identity
    if (
        proposal.action_type in _PROVIDER_ACTION_TYPES
        and not designation_row.get("authority_queue_id")
    ):
        designation_row["authority_queue_id"] = queue_identity(Path(queue_path))
    require_dispatch_designation(
        queue_path, Path(policy.root), designation_row,
        record_path=record_path,
    )
    now = datetime.now(timezone.utc)
    authorize_dispatch_policy(
        policy,
        replace(proposal, expires_at=row['expires_at']),
        row['approved_by'],
        now,
        raw_row=dict(row), evidence_context=evidence, evidence_queue=db, evidence_head_reader=read_head,
    )
    if proposal.action_type != 'instruction_sheet' or proposal.preview_required or policy.config.get('preview_required'):
        shown = datetime.fromisoformat(row['preview_shown_at']) if isinstance(row['preview_shown_at'], str) else None
        from action_queue import compute_payload_hash
        if (shown is None or shown.tzinfo is None or not 0 <= (now - shown).total_seconds() <= 1800
                or row['preview_payload_hash'] != compute_payload_hash(proposal)):
            raise ValueError('action preview expired; review again')


def _read_dispatch_receipt(
    queue_path: Path | None, action_id: str, *, privkey: str | None = None,
) -> dict[str, Any] | None:
    if queue_path is None:
        return None
    with closing(sqlite3.connect(Path(queue_path).resolve().as_uri() + "?mode=ro", uri=True)) as db:
        row = db.execute(
            "SELECT receipt FROM action_dispatch_receipts WHERE action_id=?", (action_id,)
        ).fetchone()
    if not row or not isinstance(row[0], str) or not row[0]:
        return None
    from action_queue import _decrypt_field
    decrypted = _decrypt_field(row[0], privkey)
    if decrypted.startswith("age1:"):
        raise ValueError("durable action receipt encryption key is unavailable")
    receipt = json.loads(decrypted)
    if not isinstance(receipt, dict):
        raise ValueError("durable action receipt is invalid")
    return receipt


def _record_dispatch_receipt(
    queue_path: Path | None, action_id: str, result: dict[str, Any], *,
    proposal: ActionProposal | None = None, pubkey: str | None = None,
    age_bin: str | None = None,
) -> None:
    if queue_path is None:
        raise ValueError("missing queue path for durable receipt")
    if proposal is None:
        raise ValueError("dispatch receipt needs the exact proposal binding")
    from action_queue import compute_payload_hash, _encrypt_field
    with closing(sqlite3.connect(Path(queue_path).resolve().as_uri() + "?mode=rw", uri=True)) as db:
        claim = db.execute(
            "SELECT operation_key FROM action_dispatch_receipts WHERE action_id=?", (action_id,)
        ).fetchone()
        columns = {row[1] for row in db.execute("PRAGMA table_info(actions)")}
        action = (
            db.execute("SELECT sensitivity FROM actions WHERE id=?", (action_id,)).fetchone()
            if "sensitivity" in columns else None
        )
    if not claim:
        raise ValueError("dispatch receipt claim is missing")
    data = result.get("data") if isinstance(result.get("data"), dict) else {}
    receipt_value = {
        "claim_id": str(claim[0]),
        "action_id": action_id,
        "payload_hash": compute_payload_hash(proposal),
        "task_id": str(data.get("task_id") or ""),
        "list_id": str(data.get("list_id") or ""),
        "account_id_hash": str(data.get("account_id_hash") or ""),
    }
    receipt = json.dumps(receipt_value, sort_keys=True, separators=(",", ":"))
    if action and str(action[0]).lower() in {"high", "critical"}:
        receipt = (
            _encrypt_receipt(receipt, pubkey, age_bin)
            if age_bin else _encrypt_field(receipt, pubkey)
        )
    if len(receipt.encode("utf-8")) > 1_000_000:
        raise ValueError("durable action receipt exceeds bound")
    with closing(sqlite3.connect(Path(queue_path).resolve().as_uri() + "?mode=rw", uri=True)) as db:
        with db:
            changed = db.execute(
                "UPDATE action_dispatch_receipts SET receipt=? "
                "WHERE action_id=? AND (receipt IS NULL OR receipt='')",
                (receipt, action_id),
            )
            if changed.rowcount != 1:
                raise ValueError("dispatch receipt claim is missing or already committed")


def _encrypt_receipt(value: str, pubkey: str | None, age_bin: str | None) -> str:
    import base64
    if not pubkey or not age_bin:
        raise RuntimeError("receipt encryption authority is unavailable")
    done = subprocess.run(
        [age_bin, "-r", pubkey], input=value.encode("utf-8"),
        capture_output=True, timeout=60, check=False,
    )
    if done.returncode != 0 or not done.stdout:
        raise RuntimeError("receipt encryption failed")
    return "age1:" + base64.b64encode(done.stdout).decode("ascii")


def _resolve_receipt_encryptor(
    proposal: ActionProposal, queue_path: Path | None, pubkey: str | None,
) -> Path | None:
    from lib.action_credentials import CredentialCapabilityError
    if queue_path is None:
        return None
    with closing(sqlite3.connect(Path(queue_path).resolve().as_uri() + "?mode=ro", uri=True)) as db:
        columns = {item[1] for item in db.execute("PRAGMA table_info(actions)")}
        row = (
            db.execute("SELECT sensitivity FROM actions WHERE id=?", (proposal.id,)).fetchone()
            if "sensitivity" in columns else None
        )
    if not row or str(row[0]).lower() not in {"high", "critical"}:
        return None
    from foundation import _find_age_bin
    age = _find_age_bin()
    if not age or not pubkey:
        raise CredentialCapabilityError("receipt encryption authority is unavailable")
    age_path = Path(age).resolve()
    try:
        _encrypt_receipt("{}", pubkey, str(age_path))
    except Exception as exc:
        raise CredentialCapabilityError("receipt encryption preflight failed") from exc
    return age_path


def _prepare_evidence(queue_path: Path, proposal: ActionProposal) -> Any:
    from catchup_core.actions import normalize_preconditions
    from lib.action_evidence import bind, prepare
    pre = proposal.parameters.get('preconditions')
    if pre is None:
        return None
    normalized = normalize_preconditions(pre, core_derived=proposal.source_skill == 'catchup_core')
    if not normalized.get('core_derived'):
        return None
    with closing(sqlite3.connect(queue_path.resolve().as_uri() + '?mode=ro', uri=True)) as db:
        row = db.execute('SELECT policy_root FROM action_dispatch_policies WHERE action_id=?', (proposal.id,)).fetchone()
        if not row:
            raise ValueError('missing evidence policy binding')
    context = prepare(proposal, Path(row[0]), normalized)
    bind(queue_path, proposal, context)
    return context


def _bound_policy_root(queue_path: Path | None, proposal: ActionProposal) -> Path | None:
    if queue_path is None:
        return None
    with closing(sqlite3.connect(queue_path.resolve().as_uri() + "?mode=ro", uri=True)) as db:
        row = db.execute(
            "SELECT policy_root FROM action_dispatch_policies WHERE action_id=?",
            (proposal.id,),
        ).fetchone()
    return Path(row[0]) if row else None


def _invoke_handler(
    module: str,
    proposal: ActionProposal,
    operation: str,
    since: str,
    queue_path: Path | None,
) -> ActionResult:
    handler = importlib.import_module(module)
    if operation == "reconcile":
        return handler.reconcile(proposal, since=since)
    if proposal.action_type == "todo_sync":
        return handler.execute(
            proposal, policy_root=_bound_policy_root(queue_path, proposal)
        )
    return handler.execute(proposal)


def restrict_network(hosts: frozenset[str]) -> None:
    original = socket.getaddrinfo
    addresses = set()

    def resolve(host, port, *args, **kwargs):
        if host not in hosts or int(port) != 443:
            raise PermissionError("action provider is outside its egress policy")
        found = original(host, port, *args, **kwargs)
        addresses.update(info[4][0] for info in found)
        return found

    socket.getaddrinfo = resolve

    def audit(event, args):
        if event == "socket.connect" and (args[1][0] not in addresses or args[1][1] != 443):
            raise PermissionError("action connection is outside its egress policy")
        if event in ("subprocess.Popen", "os.system", "os.exec", "os.posix_spawn", "socket.bind"):
            raise PermissionError("action child cannot launch processes or listen")

    sys.addaudithook(audit)


def _start_lifetime(parent: int, deadline: float) -> None:
    """Watch the actual parent, not the transient Windows venv launcher."""
    alive = lambda: os.getppid() == parent
    close = lambda: None
    if os.name == 'nt':
        import ctypes
        from ctypes import wintypes
        kernel = ctypes.WinDLL('kernel32', use_last_error=True)
        kernel.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
        kernel.OpenProcess.restype = wintypes.HANDLE
        kernel.WaitForSingleObject.argtypes = [wintypes.HANDLE, wintypes.DWORD]
        kernel.WaitForSingleObject.restype = wintypes.DWORD
        kernel.CloseHandle.argtypes = [wintypes.HANDLE]
        kernel.CloseHandle.restype = wintypes.BOOL
        # A stable, non-inherited SYNCHRONIZE handle prevents PID reuse from extending authority.
        handle = kernel.OpenProcess(0x00100000, False, parent)
        if not handle:
            raise ctypes.WinError(ctypes.get_last_error())

        def alive():
            result = kernel.WaitForSingleObject(handle, 0)
            if result not in (0, 258):  # signalled / WAIT_TIMEOUT
                raise ctypes.WinError(ctypes.get_last_error())
            return result == 258

        def close():
            kernel.CloseHandle(handle)

    def lifetime():
        try:
            while time.monotonic() < deadline and alive():
                time.sleep(0.1)
        finally:
            close()
            os._exit(124)

    try:
        threading.Thread(target=lifetime, daemon=True).start()
    except BaseException:
        close()
        raise


def _worker() -> None:
    envelope = json.loads(sys.stdin.read(2_000_000))
    module = envelope["module"]
    if module not in PROVIDERS:
        raise ValueError("unregistered handler")
    proposal = ActionProposal(**envelope["proposal"])
    from actions import _HANDLER_MAP
    if _HANDLER_MAP.get(proposal.action_type) != module:
        raise ValueError("handler does not match the approved action type")
    queue_path = Path(envelope["queue_path"]) if envelope.get("queue_path") else None
    operation, since = envelope.get('operation', 'execute'), envelope.get('since', '')
    evidence = envelope.get('evidence') or None
    from catchup_core.actions import normalize_preconditions
    normalized = normalize_preconditions(proposal.parameters.get('preconditions'),
                                         core_derived=proposal.source_skill == 'catchup_core')
    if normalized.get('core_derived') and evidence is None:
        raise ValueError('core-derived worker requires scoped evidence capability')
    read_head = None
    if evidence:
        from lib.action_evidence import native_head_reader
        read_head = native_head_reader()
    record_path = Path(envelope["designation_path"]) if envelope.get("designation_path") else None
    authority = _authorize(
        queue_path, proposal, operation, consume=False, evidence=evidence, read_head=read_head,
        record_path=record_path,
    )
    policy_root = Path(envelope.get("policy_root") or (authority or {}).get("policy_root") or ".")
    from lib.action_credentials import install, redact, validate
    install(envelope.get('credentials'), module, proposal, operation, since)
    remaining = envelope['credentials']['expires_at'] - time.time()
    deadline = time.monotonic() + min(remaining, min(120, max(1, envelope["timeout"])))
    _start_lifetime(envelope["parent"], deadline)
    restrict_network(PROVIDERS[module])
    # Handler diagnostics cannot corrupt the exact result protocol or leak to parent logs.
    from contextlib import redirect_stderr, redirect_stdout

    from lib.action_policy import dispatch_designation_fence
    diagnostics = _BoundedDiagnosticSink()
    with dispatch_designation_fence(policy_root, record_path):
        with redirect_stdout(diagnostics), redirect_stderr(diagnostics):
            if operation == 'execute':
                from lib.action_evidence import verify_provider
                verify_provider(proposal, module)
            validate(envelope['credentials'], module, proposal, operation, since)
            if (operation == "execute" and proposal.action_type == "reminder_create"
                    and envelope.get("receipt_age_bin")):
                _encrypt_receipt(
                    "{}", envelope.get("receipt_pubkey"), envelope["receipt_age_bin"]
                )
            binding = _authorize(
                queue_path, proposal, operation, consume=True, evidence=evidence,
                read_head=read_head, record_path=record_path,
            )
            if isinstance(binding, dict):
                from lib.action_policy import _mark_dispatch_verified
                _mark_dispatch_verified(binding, proposal.action_type)
            del read_head
            handler = importlib.import_module(module)
            try:
                if operation == 'reconcile':
                    if proposal.action_type == "reminder_create":
                        result = handler.reconcile(
                            proposal, since=since, receipt=envelope.get("receipt"),
                            claim_id=binding["claim_id"], payload_hash=binding["payload_hash"],
                            action_id=binding["action_id"],
                        )
                    else:
                        result = handler.reconcile(proposal, since=since)
                else:
                    result = handler.execute(proposal)
            except Exception:
                result = ActionResult(
                    'unknown', 'The handler returned no verified receipt; reconcile before retrying.',
                    None, False, None,
                )
            finally:
                from lib.action_policy import _VERIFIED_DISPATCH
                _VERIFIED_DISPATCH.set(None)
        if operation == "execute" and proposal.action_type == "reminder_create":
            _record_dispatch_receipt(
                queue_path, proposal.id, redact(asdict(result), envelope["credentials"]),
                proposal=proposal, pubkey=envelope.get("receipt_pubkey"),
                age_bin=envelope.get("receipt_age_bin"),
            )
    json.dump(
        redact(asdict(result), envelope["credentials"]),
        _BoundedReceiptSink(sys.stdout, 1_000_000),
        separators=(",", ":"),
    )


if __name__ == "__main__":
    _worker()
