"""
work_connector_router.py — Connector routing authority for Work OS.

Reads routing policy from config/work_connector_policy.yaml and returns
a ConnectorSpec for a given (surface, op_type) pair. Callers must not
hard-code routing decisions — all decisions flow through route_connector().


Policy file: config/work_connector_policy.yaml
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from pathlib import Path
from typing import Optional

import yaml

from lib.private_overrides import private_override

log = logging.getLogger(__name__)

_POLICY_PATH = Path(__file__).parents[2] / "config" / "work_connector_policy.yaml"

# Module-level cache so we only read the YAML once per process lifetime.
_policy_cache: Optional[dict] = None


@dataclass
class ConnectorSpec:
    """Resolved routing decision for a single operation."""
    primary: str
    fallback: Optional[str]
    fallback_condition: str
    mode: str = "blocking"       # "blocking" | "async"
    timeout_s: int = 90


def _load_policy() -> dict:
    """Load (and cache) the routing policy YAML."""
    global _policy_cache
    if _policy_cache is None:
        text = _POLICY_PATH.read_text(encoding="utf-8")
        _policy_cache = yaml.safe_load(text)
        optional = private_override("work_optional_connector_routes", {}, str(_POLICY_PATH.parent))
        if isinstance(optional, dict) and optional:
            routing = _policy_cache.setdefault("routing", {})
            for name, entry in optional.items():
                routing.setdefault(name, entry)
    return _policy_cache


def route_connector(surface: str, op_type: str) -> ConnectorSpec:
    """
    Return the ConnectorSpec for the given (surface, op_type) pair.

    The lookup key is the op_type string; surface is used for logging only.
    Raises KeyError if op_type is not present in the policy's routing table.
    """
    policy = _load_policy()
    routing: dict = policy.get("routing", {})
    if op_type not in routing:
        raise KeyError(
            f"work_connector_router: op_type '{op_type}' not found in "
            f"{_POLICY_PATH}. Available: {sorted(routing.keys())}"
        )
    entry: dict = routing[op_type]
    spec = ConnectorSpec(
        primary=entry["primary"],
        fallback=entry.get("fallback"),
        fallback_condition=entry.get("fallback_condition", "never"),
        mode=entry.get("mode", "blocking"),
        timeout_s=int(entry.get("timeout_s", 90)),
    )
    log.debug(
        "route_connector surface=%s op_type=%s → primary=%s fallback=%s",
        surface, op_type, spec.primary, spec.fallback,
    )
    return spec


# Backwards-compat alias used in older call sites.
_route_connector = route_connector
