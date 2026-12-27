"""Owner-specific values read at runtime from the gitignored user profile.

Tracked code ships only generic defaults. Values that identify a person,
device, employer or account live under ``private_overrides`` in
``config/user_profile.yaml`` (gitignored). The optional ``private_overrides``
mapping is defined locally. Safety policies use strict readers instead of defaults.
"""
from __future__ import annotations

import re
from pathlib import Path
from typing import Any


class DevicePolicyError(ValueError):
    """Device-governed output must not proceed."""


def read_work_redaction_policy(config_dir: str | Path) -> list[str]:
    """Require an explicit Work keyword policy before starting a provider."""
    message = "Set privacy.redact_keywords in config/user_profile.yaml to a list of nonblank strings (or [])."
    try:
        from lib.action_policy import load_action_policy_yaml

        profile = load_action_policy_yaml((Path(config_dir) / "user_profile.yaml").read_text(encoding="utf-8"))
    except Exception:
        raise ValueError(message) from None
    privacy = profile.get("privacy") if isinstance(profile, dict) else None
    keywords = privacy.get("redact_keywords") if isinstance(privacy, dict) else None
    if not isinstance(keywords, list) or any(not isinstance(word, str) or not word.strip() for word in keywords):
        raise ValueError(message)
    return keywords


def read_device_policy(config_dir: str) -> list[dict[str, Any]]:
    """Read local device policy and retain any shared device suppression rules."""
    import yaml

    from lib.action_policy import load_action_policy_yaml
    from lib.config_loader import load_config

    setting = "private_overrides.device_suppress"
    hint = f"Set {setting} in config/user_profile.yaml (use [] if no domains should be hidden)."
    try:
        source = (Path(config_dir) / "user_profile.yaml").read_text(encoding="utf-8")
        profile = load_action_policy_yaml(source)
        if not isinstance(profile, dict):
            raise ValueError("Profile must be a mapping")
    except FileNotFoundError:
        raise DevicePolicyError(f"Device policy: profile is missing. {hint}") from None
    except (ImportError, OSError, RuntimeError, TypeError, ValueError, yaml.YAMLError):
        raise DevicePolicyError(f"Device policy: could not read config/user_profile.yaml. {hint}") from None
    section = profile.get("private_overrides", {})
    if isinstance(section, dict) and "device_suppress" not in section:
        raise DevicePolicyError(f"Device policy is missing. {hint}")
    local = section.get("device_suppress") if isinstance(section, dict) else None
    try:
        shared = load_config("guardrails", _config_dir=config_dir, strict=True).get("device_suppress") or []
    except FileNotFoundError:
        shared = []
    except (ImportError, OSError, RuntimeError, TypeError, ValueError, yaml.YAMLError):
        raise DevicePolicyError("Device policy: could not read config/guardrails.yaml.") from None

    def valid_text(value: Any) -> bool:
        return isinstance(value, str) and bool(value.strip()) and value == value.strip()

    rules = []
    for policy, source in ((shared, "config/guardrails.yaml"), (local, setting)):
        if policy == {}:
            continue
        if not isinstance(policy, list) or any(
            not isinstance(rule, dict)
            or not valid_text(rule.get("hostname"))
            or not isinstance(rule.get("suppress_domains"), list)
            or not all(valid_text(domain) for domain in rule["suppress_domains"])
            or not isinstance(rule.get("reason", ""), str)
            for rule in policy
        ):
            raise DevicePolicyError(f"Malformed device policy in {source}. {hint}")
        rules.extend(policy)
    return rules


def private_override(key: str, default: Any = None, config_dir: str | None = None) -> Any:
    """Return ``private_overrides.<key>`` from the user profile, or ``default``."""
    try:
        from lib.config_loader import load_config
        profile = load_config("user_profile", _config_dir=config_dir)
    except (ImportError, OSError, RuntimeError, ValueError, TypeError, AttributeError):
        return default
    section = profile.get("private_overrides")
    if not isinstance(section, dict):
        return default
    value = section.get(key)
    return default if value is None else value


def incident_tracker_names() -> list[str]:
    """Local names of the owner's incident tracker (``incident_tracker_names``)."""
    names = private_override("incident_tracker_names", [])
    if not isinstance(names, list):
        return []
    return [name.strip() for name in names if isinstance(name, str) and name.strip()]


def incident_pattern() -> str:
    """Regex alternation matching an incident reference prefix.

    The built-in formats apply with or without a profile; local names only add to them.
    """
    return "|".join(["incident", "inc", *map(re.escape, incident_tracker_names())])
