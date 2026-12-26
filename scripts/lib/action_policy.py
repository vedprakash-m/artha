"""
scripts/lib/action_policy.py — deterministic action policy guard (re-artha RA-24, §6.16)
=========================================================================================
Runs in the executor path, outside any model, before an approved action may leave the machine.
Proposal checks are deterministic. Dispatch additionally reads one bounded policy revision and the local pause flag.
Four tiers (RA-24):

1. machine-maintained reversible internal writes — not handled here (they never reach the executor);
2. edits to curated State Files — diff approval, not handled here;
3. external effects — exact-payload approval (RA-05), plus the checks below;
4. **hand-off only** — password changes, money movement, legal submissions and permanent deletion of
   non-Artha data: Artha prepares an instruction sheet and never executes.

Checks (first failure wins): hand-off tier, expiry, standing approvals (preparation only in the pilot),
recipient class versus data sensitivity (health or critical content needs one named recipient).
"""
from __future__ import annotations

import re
import hashlib
import json
import os
import sqlite3
import stat
import sys
import time
import uuid
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from pathlib import Path
from collections.abc import Mapping
from datetime import datetime, timezone
from typing import Any

__all__ = ["HANDOFF_PATTERNS", "_bound_policy_root", "check_policy", "is_action_type_held",
           "require_action_dispatch_eligibility", "require_verified_worker_dispatch",
           "DispatchPolicy", "load_dispatch_policy",
           "authorize_dispatch_policy", "require_current_policy",
           "designate_dispatch_queue", "complete_dispatch_designation_retirement",
           "revoke_dispatch_designation", "dispatch_designation_fence", "designation_record_path",
           "require_dispatch_designation", "verify_action_preconditions", "require_action_preconditions",
           "load_action_policy_yaml"]

HANDOFF_PATTERNS = re.compile(
    r"(payment|pay_|transfer|wire|withdraw|deposit|trade|purchase|checkout|password|credential|2fa|"
    r"delete_permanent|permanent_delete|purge|legal|filing|petition|submit_tax)", re.IGNORECASE)
_OUTBOUND = re.compile(r"^(email|whatsapp|slack|sms|message)_", re.IGNORECASE)
_RECIPIENT_KEYS = ("to", "recipient", "recipients", "channel", "phone")
_GROUPISH = re.compile(r"(all@|everyone|team@|group|list|distribution|@channel|@here|\*)", re.IGNORECASE)
_SENSITIVE = {"high", "critical"}


def _bound_policy_root(policy_root: Path | None = None) -> Path:
    """Bind policy lookups to this module's installation."""
    installed = Path(__file__).resolve().parent.parent.parent
    candidate = installed if policy_root is None else Path(policy_root).resolve()
    if candidate != installed:
        raise PermissionError("TODO_SYNC_POLICY_ROOT_MISMATCH")
    return candidate


_DESIGNATION_SCHEMA = "artha.action-execution-designation.v4"
_INSTALLATION_SCHEMA = "artha.action-execution-installation.v1"
_DESIGNATION_FILE = "action-dispatch-designation.json"
_INSTALLATION_FILE = "action-dispatch-installation.json"
_DESIGNATION_LIMIT = 16 * 1024
_VERIFIED_DISPATCH: ContextVar[Mapping[str, str] | None] = ContextVar(
    "action_dispatch_verified", default=None
)
_POLICY_CACHE: dict[tuple[str, str, str], DispatchPolicy] = {}
_PROVIDER_ACTION_TYPES = frozenset({
    "email_send", "email_reply", "calendar_create", "calendar_modify",
    "reminder_create", "whatsapp_send", "todo_sync", "slack_send",
    "todoist_sync", "apple_reminders_sync", "whatsapp_cloud_send",
})


def _as_utc(stamp: str) -> datetime | None:
    try:
        parsed = datetime.fromisoformat(stamp.replace("Z", "+00:00"))
    except ValueError:
        return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)


def _recipients(parameters: Mapping[str, Any]) -> list[str]:
    values: list[str] = []
    for key in _RECIPIENT_KEYS:
        raw = parameters.get(key)
        if isinstance(raw, str) and raw.strip():
            values.extend(p for p in re.split(r"[;,]", raw) if p.strip())
        elif isinstance(raw, list | tuple):
            values.extend(str(p) for p in raw if str(p).strip())
    return values


def check_policy(proposal: Any, approved_by: str, now: datetime, *,
                 handoff_types: frozenset[str] = frozenset(),
                 named_recipients: frozenset[str] = frozenset()) -> tuple[bool, str]:
    """``(allowed, reason)``.  ``proposal`` needs action_type, sensitivity, parameters and expires_at."""
    action_type = str(proposal.action_type)
    if action_type in handoff_types or HANDOFF_PATTERNS.search(action_type):
        return False, (f"{action_type} is hand-off only (money, credentials, legal or permanent deletion): "
                       "Artha prepares an instruction sheet and does not execute it")
    expires = getattr(proposal, "expires_at", None)
    if expires:
        deadline = _as_utc(str(expires))
        if deadline is None:
            return False, "the proposal's expiry cannot be read, so it is treated as expired"
        if deadline <= now.astimezone(timezone.utc):
            return False, "the proposal has expired; propose it again to approve a fresh payload"
    if approved_by.startswith(("standing:", "system:", "auto")):
        return False, "standing and automatic approvals authorize preparation only; a person must approve execution"
    sensitive = (str(getattr(proposal, "sensitivity", "standard")).lower() in _SENSITIVE
                 or getattr(proposal, "domain", "") == "health")
    if _OUTBOUND.match(action_type) and sensitive:
        recipients = _recipients(proposal.parameters if isinstance(proposal.parameters, Mapping) else {})
        if len(recipients) != 1 or _GROUPISH.search(recipients[0]):
            return False, "sensitive content needs exactly one named recipient (no groups, lists or broadcasts)"
        if recipients[0].strip().casefold() not in {r.casefold() for r in named_recipients}:
            return False, "sensitive recipient must be registered in the trusted action policy"
    return True, ""


def is_action_type_held(root: Path, action_type: str) -> bool:
    """Fail closed unless this action is explicitly eligible for dispatch."""
    verified = _VERIFIED_DISPATCH.get()
    if verified is not None and verified.get("action_type") == action_type:
        try:
            policy_root = Path(verified["policy_root"]).resolve()
            policy = load_dispatch_policy(policy_root, action_type)
            require_action_dispatch_eligibility(
                policy, action_type, expected_sha256=verified["policy_sha256"]
            )
        except (KeyError, OSError, RuntimeError, TypeError, ValueError):
            _VERIFIED_DISPATCH.set(None)
            return True
        return False
    try:
        policy = load_dispatch_policy(root, action_type)
        require_action_dispatch_eligibility(policy, action_type)
        return False
    except Exception:
        return True


def _mark_dispatch_verified(authority: Mapping[str, str], action_type: str) -> None:
    """Bind a freshly authorized worker execution to its direct handler check."""
    required = {
        "action_id", "claim_id", "payload_hash", "policy_root", "policy_sha256",
        "queue_path", "authority_queue_id",
    }
    if not required <= set(authority):
        raise ValueError("verified action authority is incomplete")
    if action_type == "todo_sync":
        if (
            authority.get("approved_operation") not in {"push", "pull", "both"}
            or authority.get("destination") != "microsoft.todo"
            or authority.get("account_scope") != "msgraph.personal"
            or not isinstance(authority.get("provider_lists"), str)
        ):
            raise ValueError("verified To Do authority is incomplete")
    _VERIFIED_DISPATCH.set({**dict(authority), "action_type": action_type})


def require_verified_worker_dispatch(proposal: Any) -> dict[str, str]:
    """Consume one exact worker claim at the direct provider boundary."""
    authority = _VERIFIED_DISPATCH.get()
    _VERIFIED_DISPATCH.set(None)
    if not isinstance(authority, Mapping):
        raise ValueError("provider execution requires a verified worker claim")
    action_type = str(getattr(proposal, "action_type", "") or "")
    action_id = str(getattr(proposal, "id", "") or "")
    if authority.get("action_type") != action_type or authority.get("action_id") != action_id:
        raise ValueError("provider handler does not match the exact approved operation")
    from action_queue import compute_payload_hash
    if authority.get("payload_hash") != compute_payload_hash(proposal):
        raise ValueError("provider payload changed after the durable claim")
    policy = load_dispatch_policy(Path(authority["policy_root"]), action_type)
    require_action_dispatch_eligibility(
        policy, action_type, expected_sha256=authority["policy_sha256"]
    )
    require_dispatch_designation(
        Path(authority["queue_path"]), Path(authority["policy_root"]),
        {
            "action_type": action_type,
            "authority_queue_id": authority["authority_queue_id"],
        },
    )
    return dict(authority)


def provider_dispatch_refusal(
    root: Path, proposal: Any, action_type: str, *, held_code: str | None = None,
) -> str | None:
    """Return one deterministic refusal before a registered provider boundary."""
    if is_action_type_held(root, action_type):
        return held_code or f"{action_type.upper()}_HELD"
    try:
        require_verified_worker_dispatch(proposal)
    except ValueError:
        return f"{action_type.upper()}_REQUIRES_VERIFIED_WORKER_CLAIM"
    return None


def provider_call_refusal(
    root: Path, action_type: str, *, operation: str, destination: str,
) -> str | None:
    """Return one deterministic refusal for an unregistered provider call."""
    if is_action_type_held(root, action_type):
        return f"{action_type.upper()}_HELD"
    try:
        require_verified_worker_call(action_type, operation=operation, destination=destination)
    except ValueError:
        return f"{action_type.upper()}_REQUIRES_VERIFIED_WORKER_CLAIM"
    return None


def require_verified_worker_call(
    action_type: str, *, operation: str, destination: str,
    supplied: Mapping[str, str] | None = None, consume: bool = True,
) -> dict[str, str]:
    """Require the current process's one durable claim for an unregistered send path."""
    authority = _VERIFIED_DISPATCH.get()
    if not isinstance(authority, Mapping):
        raise ValueError("provider execution requires a verified worker claim")
    if (
        authority.get("action_type") != action_type
        or authority.get("approved_operation") not in {operation, "both"}
        or authority.get("destination") != destination
        or (supplied is not None and any(
            supplied.get(key) != authority.get(key)
            for key in (
                "action_id", "claim_id", "payload_hash", "policy_root",
                "policy_sha256", "queue_path", "authority_queue_id",
                "approved_operation", "destination", "account_scope",
                "provider_lists",
            )
        ))
    ):
        raise ValueError("provider call is not bound to the approved operation and destination")
    if not all(authority.get(key) for key in (
        "action_id", "claim_id", "payload_hash", "policy_root", "policy_sha256",
        "queue_path", "authority_queue_id",
    )):
        raise ValueError("verified action authority is incomplete")
    policy = load_dispatch_policy(Path(authority["policy_root"]), action_type)
    require_action_dispatch_eligibility(
        policy, action_type, expected_sha256=authority["policy_sha256"]
    )
    if consume:
        _VERIFIED_DISPATCH.set(None)
    return dict(authority)


@dataclass(frozen=True)
class DispatchPolicy:
    """The one policy revision authorizing a durable execution claim."""
    root: str
    sha256: str
    config: Mapping[str, Any]
    held: frozenset[str]
    handoff: frozenset[str]
    trial: frozenset[str] = frozenset()


def require_action_dispatch_eligibility(
    policy: DispatchPolicy,
    action_type: str,
    *,
    expected_sha256: str | None = None,
    require_trial: bool = True,
) -> DispatchPolicy:
    """Require the one complete policy decision before a provider-capable effect."""
    if not isinstance(action_type, str) or not action_type.strip() or action_type != action_type.strip():
        raise ValueError("Action type is missing or malformed.")
    if expected_sha256 is not None and policy.sha256 != expected_sha256:
        raise ValueError("Action policy changed after approval.")
    if policy.config.get("enabled") is not True:
        raise ValueError("Action is disabled by current policy.")
    if action_type in policy.handoff or HANDOFF_PATTERNS.search(action_type):
        raise ValueError(
            f"{action_type} is hand-off only (money, credentials, legal or permanent deletion): "
            "Artha prepares an instruction sheet and does not execute it"
        )
    if "*" in policy.held or action_type in policy.held:
        raise ValueError("Action type is held by current policy.")
    if require_trial and action_type not in policy.trial:
        raise ValueError("Action type is not explicitly listed in the live trial.")
    return policy


def _policy_names(value: Any) -> frozenset[str]:
    if (not isinstance(value, list) or len(value) > 256
            or any(not isinstance(name, str) or not name.strip() or len(name) > 256 for name in value)):
        raise ValueError('Action policy needs bounded, explicit control lists.')
    return frozenset(value)


def _policy_bytes(root: Path) -> bytes:
    from catchup_core.session_lock import require_active_installation
    require_active_installation(root)
    if (root / 'config/actions.paused').exists():
        raise ValueError('Action execution is paused.')
    with (root / 'config/actions.yaml').open('rb') as handle:
        data = handle.read(1_000_001)
    if len(data) > 1_000_000:
        raise ValueError('Action policy exceeds its size limit.')
    return data


def load_action_policy_yaml(source: str | bytes) -> Any:
    """Load action-policy YAML while rejecting duplicate mapping keys at every depth."""
    import yaml

    def _reject_duplicate_nodes(
        loader: yaml.SafeLoader, root: yaml.nodes.Node | None,
    ) -> None:
        visited: set[int] = set()

        def walk(node: yaml.nodes.Node) -> None:
            if id(node) in visited:
                return
            visited.add(id(node))
            if isinstance(node, yaml.nodes.MappingNode):
                explicit_keys: set[Any] = set()
                merge_seen = False
                for key_node, value_node in node.value:
                    if key_node.tag == 'tag:yaml.org,2002:merge':
                        if merge_seen:
                            raise ValueError('Action policy contains duplicate key "<<".')
                        merge_seen = True
                    elif not isinstance(key_node, yaml.nodes.ScalarNode):
                        raise ValueError(
                            'Action policy contains an ambiguous complex mapping key.'
                        )
                    else:
                        if (key_node.tag == 'tag:yaml.org,2002:value'
                                and key_node.value == '='):
                            key = '='
                        elif key_node.tag == 'tag:yaml.org,2002:str':
                            key = loader.construct_object(key_node, deep=False)
                        else:
                            raise ValueError(
                                'Action policy mapping keys must be unambiguous strings.'
                            )
                        duplicate = key in explicit_keys
                        if duplicate:
                            raise ValueError(f'Action policy contains duplicate key {key!r}.')
                        explicit_keys.add(key)
                    walk(key_node)
                    walk(value_node)
            elif isinstance(node, yaml.nodes.SequenceNode):
                for child in node.value:
                    walk(child)

        if root is not None:
            walk(root)

    loader = yaml.SafeLoader(source)
    try:
        node = loader.get_single_node()
        _reject_duplicate_nodes(loader, node)
        return loader.construct_document(node) if node is not None else None
    finally:
        loader.dispose()


def require_current_policy(root: str | Path, sha256: str) -> None:
    if hashlib.sha256(_policy_bytes(Path(root))).hexdigest() != sha256:
        raise ValueError('Action policy changed; review and approve again.')


def load_dispatch_policy(root: Path, action_type: str) -> DispatchPolicy:
    """Parse one bounded byte string, without truthy coercion or independently read policy lists."""
    data = _policy_bytes(root)
    digest = hashlib.sha256(data).hexdigest()
    cache_key = (str(Path(root).resolve()), action_type, digest)
    cached = _POLICY_CACHE.get(cache_key)
    if cached is not None:
        return cached
    try:
        document = load_action_policy_yaml(data)
    except ValueError:
        raise
    except Exception:
        raise ValueError('Action policy cannot be read.') from None
    if not isinstance(document, dict) or not isinstance(document.get('actions'), dict):
        raise ValueError('Action policy needs explicit actions.')
    config = document['actions'].get(action_type)
    controls = document.get('live_trial')
    if not isinstance(config, dict) or not isinstance(controls, dict):
        raise ValueError('Action policy needs explicit action and trial controls.')
    for key in ('enabled', 'autonomy_floor', 'preview_required', 'pii_check'):
        if key in config and type(config[key]) is not bool:
            raise ValueError('Action policy control flags must be booleans.')
    timeout = config.get('timeout_sec', 30)
    if type(timeout) is not int or not 1 <= timeout <= 120:
        raise ValueError('Action timeout must be an integer from 1 to 120 seconds.')
    limits = config.get('rate_limit', {})
    if (not isinstance(limits, dict) or set(limits) - {'max_per_hour', 'max_per_day'}
            or any(type(value) is not int or not 0 <= value <= 1_000_000 for value in limits.values())):
        raise ValueError('Action rate limits must be bounded nonnegative integers.')
    _policy_names(config.get('named_recipients', []))
    policy = DispatchPolicy(
        str(root.resolve()),
        digest,
        config,
        _policy_names(controls.get('held')),
        _policy_names(controls.get('handoff_only', [])),
        _policy_names(controls.get('trial', [])),
    )
    if len(_POLICY_CACHE) >= 16:
        _POLICY_CACHE.pop(next(iter(_POLICY_CACHE)))
    _POLICY_CACHE[cache_key] = policy
    return policy


def queue_identity(queue_path: Path) -> str:
    """Return the durable random identity bound to one local action queue."""
    path = Path(queue_path).resolve()
    try:
        with sqlite3.connect(path.as_uri() + "?mode=ro", uri=True) as db:
            row = db.execute("SELECT queue_id FROM queue_authority WHERE singleton_key=1").fetchone()
    except sqlite3.Error as exc:
        raise ValueError("queue identity is unavailable") from exc
    identity = str(row[0]) if row else ""
    try:
        uuid.UUID(identity)
    except ValueError:
        raise ValueError("queue identity is missing or invalid") from None
    return identity


def _queue_file_id(path: Path) -> str:
    info = path.stat()
    if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
        raise ValueError("queue identity requires one ordinary database file")
    return f"{info.st_dev}:{info.st_ino}"


def _legacy_designation_record_path(artha_root: Path) -> Path:
    return Path(artha_root).resolve() / ".artha-local" / _DESIGNATION_FILE


def designation_record_path(artha_root: Path, record_path: Path | None = None) -> Path:
    """Resolve the one owner record from the validated machine-local namespace."""
    from lib.local_paths import local_dir_path

    Path(artha_root).resolve()
    trusted = local_dir_path().expanduser().resolve() / _DESIGNATION_FILE
    if record_path is not None:
        if Path(record_path).resolve() == trusted:
            if trusted.exists():
                return trusted
            legacy = _legacy_designation_record_path(artha_root)
            if legacy.exists():
                return legacy
            return trusted
        if "pytest" not in sys.modules or os.environ.get("PYTEST_CURRENT_TEST") is None:
            raise ValueError("test designation record seam is unavailable in production")
        return Path(record_path).resolve()
    if trusted.exists():
        return trusted
    legacy = _legacy_designation_record_path(artha_root)
    if legacy.exists():
        return legacy
    return trusted


@contextmanager
def dispatch_designation_fence(queue_path: Path, record_path: Path | None = None):
    """Serialize designation changes and the provider effect that consumes one."""
    from catchup_core.session_lock import SessionBusy, session_lock

    record = designation_record_path(queue_path, record_path)
    deadline = time.monotonic() + 120
    while True:
        guard = session_lock(record.with_name(record.name + ".lock"))
        try:
            guard.__enter__()
        except SessionBusy:
            if time.monotonic() >= deadline:
                raise
            time.sleep(0.05)
            continue
        break
    try:
        yield record
    finally:
        guard.__exit__(None, None, None)


def _write_local_json(path: Path, document: Mapping[str, Any]) -> None:
    encoded = json.dumps(document, sort_keys=True) + "\n"
    if len(encoded.encode("utf-8")) > _DESIGNATION_LIMIT:
        raise ValueError("owner designation exceeds its bound")
    from lib.state_writer import write_atomic
    result = write_atomic(Path(path).resolve(), encoded, durable=True)
    if getattr(result, "uncertain", False):
        raise ValueError("owner designation identity publication outcome is uncertain")
    if not result.success:
        raise ValueError("owner designation identity could not be committed")


def _installation_id(record_path: Path, *, create: bool) -> str:
    path = Path(record_path).resolve().with_name(_INSTALLATION_FILE)
    try:
        metadata = path.lstat()
    except FileNotFoundError:
        if not create:
            raise ValueError("owner-designated installation identity is unavailable") from None
        identity = uuid.uuid4().hex
        _write_local_json(path, {"schema": _INSTALLATION_SCHEMA, "installation_id": identity})
        return identity
    try:
        if not stat.S_ISREG(metadata.st_mode) or metadata.st_nlink != 1 or path.is_symlink():
            raise ValueError("owner installation identity is not a single ordinary file")
        raw = path.read_text(encoding="utf-8")
        if len(raw.encode("utf-8")) > _DESIGNATION_LIMIT:
            raise ValueError("owner installation identity exceeds its bound")
        document = json.loads(raw)
    except (OSError, UnicodeError, json.JSONDecodeError) as exc:
        raise ValueError("owner installation identity is unavailable") from exc
    if (
        not isinstance(document, dict)
        or set(document) != {"schema", "installation_id"}
        or document.get("schema") != _INSTALLATION_SCHEMA
        or not isinstance(document.get("installation_id"), str)
        or len(document["installation_id"]) != 32
    ):
        raise ValueError("owner installation identity is malformed")
    try:
        uuid.UUID(hex=document["installation_id"])
    except ValueError:
        raise ValueError("owner installation identity is malformed") from None
    return document["installation_id"]


def _designation_binding(
    queue_path: Path, policy_root: Path, record_path: Path, *, create: bool = False
) -> dict[str, Any]:
    queue = Path(queue_path).resolve()
    Path(policy_root).resolve()
    return {
        "queue_id": queue_identity(queue),
        "queue_file_id": _queue_file_id(queue),
        "installation_id": _installation_id(record_path, create=create),
        "action_types": sorted(_PROVIDER_ACTION_TYPES),
    }


def _read_designation(record_path: Path) -> dict[str, Any]:
    path = Path(record_path).resolve()
    try:
        metadata = path.lstat()
        if not stat.S_ISREG(metadata.st_mode) or metadata.st_nlink != 1 or path.is_symlink():
            raise ValueError("owner designation is not a single ordinary file")
        with path.open("r", encoding="utf-8") as handle:
            raw = handle.read(_DESIGNATION_LIMIT + 1)
            if len(raw) > _DESIGNATION_LIMIT:
                raise ValueError("owner designation exceeds its bound")
        def reject_duplicate_keys(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
            document: dict[str, Any] = {}
            for key, value in pairs:
                if key in document:
                    raise ValueError(f"owner designation contains duplicate key: {key}")
                document[key] = value
            return document

        try:
            document = json.loads(raw, object_pairs_hook=reject_duplicate_keys)
        except ValueError as exc:
            raise ValueError(f"owner designation is malformed: {exc}") from exc
    except (OSError, UnicodeError, json.JSONDecodeError) as exc:
        raise ValueError("owner-designated reminder queue is unavailable; dispatch remains held") from exc
    if not isinstance(document, dict):
        raise ValueError("owner designation has an invalid schema")
    schema = document.get("schema")
    if schema in {"artha.action-execution-designation.v2",
                  "artha.action-execution-designation.v3"}:
        if schema.endswith(".v2"):
            expected_keys = {"schema", "active", "retirement"}
            if set(document) != expected_keys:
                raise ValueError("legacy owner designation has an invalid schema")
            retirement = document["retirement"]
            if retirement is not None and not isinstance(retirement, dict):
                raise ValueError("legacy owner designation retirement history is malformed")
            document = {
                "schema": schema,
                "active": document["active"],
                "retirements": [retirement] if retirement is not None else [],
            }
        elif set(document) != {"schema", "active", "retirements"}:
            raise ValueError("legacy owner designation has an invalid schema")
    elif schema != _DESIGNATION_SCHEMA or set(document) != {"schema", "active", "retirements"}:
        raise ValueError("owner designation schema is unavailable")
    active = document["active"]
    retired = document["retirements"]
    legacy = schema != _DESIGNATION_SCHEMA
    def valid_binding(binding: Any, *, allow_legacy: bool = legacy) -> bool:
        if not isinstance(binding, dict):
            return False
        if allow_legacy and set(binding) != {
            "queue_id", "queue_path", "queue_file_id", "policy_root", "action_types",
        }:
            return False
        if not allow_legacy and set(binding) != {
            "queue_id", "queue_file_id", "installation_id", "action_types",
        }:
            return False
        try:
            uuid.UUID(str(binding["queue_id"]))
        except (ValueError, TypeError):
            return False
        if allow_legacy:
            if (
                not isinstance(binding["queue_path"], str)
                or not binding["queue_path"]
                or not isinstance(binding["policy_root"], str)
                or not binding["policy_root"]
                or not isinstance(binding["queue_file_id"], str)
                or not binding["queue_file_id"]
            ):
                return False
        else:
            if not isinstance(binding["queue_file_id"], str) or not binding["queue_file_id"]:
                return False
            try:
                uuid.UUID(hex=str(binding["installation_id"]))
            except (ValueError, TypeError):
                return False
        actions = binding.get("action_types")
        return (
            isinstance(actions, list)
            and bool(actions)
            and all(action in _PROVIDER_ACTION_TYPES for action in actions)
        )

    if active is not None and not valid_binding(active):
        raise ValueError("owner designation active queue is invalid")
    if not isinstance(retired, list) or any(
        not (valid_binding(item) or (not legacy and valid_binding(item, allow_legacy=True)))
        for item in retired
    ):
        raise ValueError("owner designation retirement queues are invalid")
    return document


def _write_designation(record_path: Path, document: dict[str, Any]) -> None:
    encoded = json.dumps(document, sort_keys=True) + "\n"
    if len(encoded.encode("utf-8")) > _DESIGNATION_LIMIT:
        raise ValueError("owner designation exceeds its bound")
    path = Path(record_path).resolve()
    from lib.state_writer import write_atomic
    result = write_atomic(path, encoded, durable=True)
    if getattr(result, "uncertain", False):
        raise ValueError("owner designation publication outcome is uncertain")
    if not result.success:
        raise ValueError("owner designation could not be committed")


def designate_dispatch_queue(
    queue_path: Path, policy_root: Path, *, record_path: Path | None = None,
    owner_confirmed_initial: bool = False, reauthorize_legacy: bool = False,
    transferred_from_queue: Path | None = None,
    previous_provider_history_reconciled: bool = False,
    source_record_path: Path | None = None,
) -> Path:
    """Explicit owner operation: install one active binding and retire the previous queue."""
    queue = Path(queue_path).resolve()
    record = designation_record_path(Path(policy_root), record_path)
    if record_path is None:
        from lib.local_paths import local_dir
        local_dir()
    if transferred_from_queue is not None:
        if source_record_path is None:
            raise ValueError("verified source designation record is required for transfer")
        old_queue = Path(transferred_from_queue).resolve()
        if previous_provider_history_reconciled is not True:
            raise ValueError(
                "second installation remains preview-only until owner reconciles "
                "the previous queue and provider"
            )
        with sqlite3.connect(old_queue.as_uri() + "?mode=ro", uri=True) as db:
            unsettled = db.execute(
                "SELECT 1 FROM actions WHERE status IN ('executing','unknown') LIMIT 1"
            ).fetchone()
        if unsettled:
            raise ValueError(
                "second installation remains preview-only while the previous queue "
                "has unresolved provider history"
            )
        source_record = Path(source_record_path).resolve()
        source = _read_designation(source_record)
        if source["active"] is None:
            raise ValueError("designated source is already revoked or unavailable")
        source_binding = source["active"]
        if source_binding.get("queue_id") != queue_identity(old_queue):
            raise ValueError("transfer queue is not the currently designated source")
        if (
            source["schema"] == _DESIGNATION_SCHEMA
            and source_binding.get("queue_file_id") != _queue_file_id(old_queue)
        ):
            raise ValueError("transfer source physical queue binding changed")
        if (
            source["schema"] != _DESIGNATION_SCHEMA
            and (
                Path(str(source_binding["queue_path"])).resolve() != old_queue
                or source_binding["queue_file_id"] != _queue_file_id(old_queue)
            )
        ):
            raise ValueError("transfer source legacy binding does not verify")
        if not source["retirements"]:
            source["retirements"] = [source_binding]
        elif not any(
            item.get("queue_id") == source_binding.get("queue_id")
            for item in source["retirements"]
        ):
            source["retirements"].append(source_binding)
        source["active"] = None
        source_revoked_at = datetime.now(timezone.utc).isoformat()
        with sqlite3.connect(old_queue.resolve()) as db, db:
            db.execute(
                "UPDATE queue_authority SET former_host_revoked_at=?,retirement_json=? "
                "WHERE singleton_key=1",
                (
                    source_revoked_at,
                    json.dumps(
                        {
                            "schema": "artha.action-queue-retirement.v1",
                            "designation_record": str(source_record),
                            "revoked_at": source_revoked_at,
                        },
                        sort_keys=True,
                    ),
                ),
            )
        _write_designation(source_record, source)
    with dispatch_designation_fence(Path(policy_root), record):
        try:
            document = _read_designation(record)
        except ValueError:
            if record.exists():
                raise
            if transferred_from_queue is None and not owner_confirmed_initial:
                raise ValueError(
                    "initial owner designation requires explicit owner confirmation"
                ) from None
            document = {"schema": _DESIGNATION_SCHEMA, "active": None, "retirements": []}
        else:
            if transferred_from_queue is not None and (
                document["active"] is not None or document["retirements"]
            ):
                raise ValueError(
                    "transfer destination already has designation history; no second activation is allowed"
                )
            if document["schema"] != _DESIGNATION_SCHEMA:
                if not reauthorize_legacy:
                    raise ValueError(
                        "legacy designation is preserved; owner must explicitly re-designate "
                        "with designate_dispatch_queue(..., reauthorize_legacy=True)"
                    )
                document = {
                    "schema": _DESIGNATION_SCHEMA,
                    "active": None,
                    "retirements": [
                        *document["retirements"],
                        *([document["active"]] if document["active"] is not None else []),
                    ],
                }
        binding = _designation_binding(queue, policy_root, record, create=True)
        previous = document["active"]
        if previous is not None and previous != binding:
            if not any(item.get("queue_id") == previous.get("queue_id")
                       for item in document["retirements"]):
                document["retirements"].append(previous)
        document["active"] = binding
        _write_designation(record, document)
    return record


def complete_dispatch_designation_retirement(
    *, record_path: Path, provider_history_reconciled: bool, artha_root: Path | None = None,
    retired_queue_id: str | None = None, retired_queue_path: Path | None = None,
) -> dict[str, Any]:
    """Owner-confirm completion after the retired queue's uncertain history is reconciled."""
    if provider_history_reconciled is not True:
        raise ValueError("provider history reconciliation requires explicit owner confirmation")
    record = Path(record_path).resolve()
    fence_root = (
        Path(artha_root) if artha_root is not None
        else record.parent.parent if record.parent.name == ".artha-local"
        else record.with_name(record.name + ".retired-hint.db")
    )
    with dispatch_designation_fence(fence_root, record):
        document = _read_designation(record)
        if document["schema"] != _DESIGNATION_SCHEMA:
            raise ValueError(
                "legacy designation requires explicit owner re-designation before retirement"
            )
        retirements = document["retirements"]
        if not retirements:
            return document
        retired = next(
            (item for item in retirements if item.get("queue_id") == retired_queue_id),
            None,
        )
        if retired_queue_id is None or retired is None:
            raise ValueError("one exact retired queue must be selected for reconciliation")
        if retired_queue_path is None:
            raise ValueError("one exact retired queue path is required for reconciliation")
        old_queue = Path(retired_queue_path).resolve()
        if "queue_path" in retired:
            if old_queue != Path(str(retired["queue_path"])).resolve():
                raise ValueError("retired queue identity is unavailable")
            if _queue_file_id(old_queue) != retired["queue_file_id"]:
                raise ValueError("retired queue identity is unavailable")
        if queue_identity(old_queue) != retired_queue_id:
            raise ValueError("retired queue identity is unavailable")
        with sqlite3.connect(old_queue.resolve().as_uri() + "?mode=ro", uri=True) as db:
            unsettled = db.execute(
                "SELECT 1 FROM actions WHERE status IN ('executing','unknown') LIMIT 1"
            ).fetchone()
        if unsettled:
            raise ValueError("retired queue still has in-flight or unknown provider history")
        document["retirements"] = [
            item for item in retirements if item.get("queue_id") != retired_queue_id
        ]
        _write_designation(record, document)
        return document


def revoke_dispatch_designation(*, record_path: Path, artha_root: Path | None = None) -> None:
    """Fence revocation after every prior in-flight effect has completed."""
    record = Path(record_path).resolve()
    fence_root = (
        Path(artha_root) if artha_root is not None
        else record.parent.parent if record.parent.name == ".artha-local"
        else record.with_name("revoked-designation.db")
    )
    with dispatch_designation_fence(fence_root, record):
        document = _read_designation(record)
        if document["schema"] != _DESIGNATION_SCHEMA:
            raise ValueError(
                "legacy designation requires explicit owner re-designation before revocation"
            )
        if document["active"] is not None and not any(
            item.get("queue_id") == document["active"].get("queue_id")
            for item in document["retirements"]
        ):
            document["retirements"].append(document["active"])
        document["active"] = None
        _write_designation(record, document)


def require_dispatch_designation(
    queue_path: Path, policy_root: Path, raw_row: Mapping[str, Any],
    *, record_path: Path | None = None,
) -> str:
    """Require the one active owner binding for the reviewed queue installation."""
    from catchup_core.session_lock import require_active_installation

    action_type = str(raw_row.get("action_type") or "")
    if action_type not in _PROVIDER_ACTION_TYPES:
        return ""
    if record_path is None:
        from lib.local_paths import local_dir
        local_dir(create=False)
    queue = Path(queue_path).resolve()
    root = Path(policy_root).resolve()
    require_active_installation(queue.parent, root)
    designation_path = designation_record_path(root, record_path)
    try:
        document = _read_designation(designation_path)
    except ValueError as exc:
        if (
            designation_path == _legacy_designation_record_path(root)
            and designation_path.exists()
        ):
            raise ValueError(
                "checkout-local legacy designation is not verifiable; run "
                "designate_dispatch_queue(..., reauthorize_legacy=True) after owner review"
            ) from exc
        raise
    if document["retirements"]:
        raise ValueError("all owner designation retirements must be reconciled before dispatch")
    identity = queue_identity(queue)
    active = document["active"]
    if document["schema"] == _DESIGNATION_SCHEMA:
        expected = _designation_binding(queue, root, designation_path)
        if active != expected:
            raise ValueError("owner designation does not bind this queue installation")
    elif (
        not isinstance(active, dict)
        or Path(str(active["queue_path"])).resolve() != queue
        or _queue_file_id(queue) != active["queue_file_id"]
        or Path(str(active["policy_root"])).resolve() != root
        or active["queue_id"] != identity
        or action_type not in active["action_types"]
    ):
        raise ValueError("legacy owner designation does not verify this queue installation")
    if raw_row.get("authority_queue_id") != identity:
        raise ValueError("approval history is not bound to this queue identity")
    return identity


def _resolve_ledger_path(root: Path, norm_pre: Mapping[str, Any]) -> Path:
    """Canonical namespace only; payload paths can constrain, never select authority."""
    import os
    base = Path(os.environ.get('ARTHA_LOCAL_DIR') or Path.home() / '.artha-local').expanduser().resolve()
    path = base / 'catchup_core/ledger.db'
    if base.is_relative_to(root.resolve()):
        raise ValueError('private evidence storage must be outside the installation')
    explicit = norm_pre.get('ledger_path')
    if explicit is not None and Path(explicit).resolve() != path:
        raise ValueError('action evidence ledger binding differs from the canonical namespace')
    return path


def verify_action_preconditions(
    proposal: Any,
    root: Path | None = None,
    *,
    raw_row: Mapping[str, Any] | None = None,
    provider_versions: Mapping[str, str] | None = None,
    ledger: Any = None,
    evidence_context: Any = None,
    evidence_queue: Any = None,
    evidence_head_reader: Any = None,
) -> tuple[bool, str]:
    """Verify Fact versions, subjects, permission generation, and provider versions for an action proposal."""
    import json  # noqa: PLC0415
    from catchup_core.actions import ActionError, normalize_preconditions, verify_evidence_preconditions  # noqa: PLC0415

    params = getattr(proposal, "parameters", None)
    raw_pre: Any = params.get("preconditions") if isinstance(params, Mapping) else None
    stored_pre: Any = None
    if raw_row is not None and raw_row.get("preconditions_json"):
        try:
            stored_pre = json.loads(str(raw_row["preconditions_json"]))
        except (ValueError, TypeError):
            return False, "action preconditions_json is malformed"
    if proposal is None:
        raw_pre = stored_pre
    is_core = (
        getattr(proposal, "source_skill", None) == "catchup_core"
        or (raw_row or {}).get("origin") == "catchup_core"
        or (raw_row or {}).get("source_skill") == "catchup_core"
        or (isinstance(raw_pre, Mapping) and bool(raw_pre.get("core_derived")))
    )
    if not is_core and not raw_pre and not stored_pre:
        return True, ""
    try:
        norm = normalize_preconditions(raw_pre, core_derived=is_core)
        if proposal is not None and raw_row is not None and 'preconditions_json' in raw_row:
            stored = normalize_preconditions(stored_pre, core_derived=is_core)
            compared = dict(norm)
            if 'ledger_path' in stored and 'ledger_path' not in compared:
                compared['ledger_path'] = stored['ledger_path']
            if stored != compared:
                raise ActionError('action evidence binding differs from the exact reviewed proposal')
            norm = stored
        if norm.get('provider_versions'):
            if root is None:
                raise ActionError('fresh provider versions require verification in the trusted action worker')
            from lib.action_evidence import require_provider_scope, require_provider_type
            if proposal is None:
                # Stored row at approval/claim: parameters may be sealed, but the reviewed bytes are
                # hash-bound and were checked in full at proposal and are checked again in the worker.
                require_provider_type(str((raw_row or {}).get('action_type') or ''))
            else:
                require_provider_scope(proposal)
        elif norm.get('core_derived') and proposal is not None:
            from lib.action_evidence import has_conditional_writer, require_provider_scope
            if has_conditional_writer(getattr(proposal, 'action_type', None)):
                require_provider_scope(proposal)
        if evidence_context is not None:
            from lib.action_evidence import verify_worker
            if root is None or evidence_queue is None:
                raise ActionError('missing scoped action evidence authority')
            verify_worker(proposal, root, norm, evidence_context, evidence_queue, evidence_head_reader)
        elif root is not None and not norm.get('core_derived'):
            verify_evidence_preconditions({**norm, 'provider_versions': {}})
        elif ledger is not None or not norm.get('core_derived'):
            verify_evidence_preconditions({**norm, 'provider_versions': {}}, ledger=ledger)
        elif root is not None:
            from lib.action_evidence import verify_parent
            verify_parent(proposal, root, norm)
        else:
            raise ActionError('core-derived actions require canonical evidence authority')
    except ActionError as exc:
        return False, str(exc)
    except Exception:
        return False, 'current evidence authorization is unavailable; review after local maintenance'
    return True, ""


def require_action_preconditions(
    proposal: Any,
    root: Path | None = None,
    *,
    raw_row: Mapping[str, Any] | None = None,
    provider_versions: Mapping[str, str] | None = None,
    ledger: Any = None,
    evidence_context: Any = None,
    evidence_queue: Any = None,
    evidence_head_reader: Any = None,
) -> None:
    ok, reason = verify_action_preconditions(
        proposal, root, raw_row=raw_row, provider_versions=provider_versions, ledger=ledger,
        evidence_context=evidence_context, evidence_queue=evidence_queue, evidence_head_reader=evidence_head_reader
    )
    if not ok:
        raise ValueError(reason)


def authorize_dispatch_policy(
    policy: DispatchPolicy,
    proposal: Any,
    approved_by: str,
    now: datetime,
    *,
    raw_row: Mapping[str, Any] | None = None,
    evidence_context: Any = None,
    evidence_queue: Any = None,
    evidence_head_reader: Any = None,
) -> None:
    if not isinstance(approved_by, str) or not approved_by.strip():
        raise ValueError('Action needs an accountable approver.')
    require_action_dispatch_eligibility(
        policy, proposal.action_type,
        require_trial=proposal.action_type != "instruction_sheet",
    )
    allowed, reason = check_policy(proposal, approved_by, now, handoff_types=policy.handoff,
                                  named_recipients=frozenset(policy.config.get('named_recipients', [])))
    if not allowed:
        raise ValueError(reason)
    require_action_preconditions(proposal, Path(policy.root), raw_row=raw_row,
        evidence_context=evidence_context, evidence_queue=evidence_queue, evidence_head_reader=evidence_head_reader)
