"""Owner-specific values read at runtime from the gitignored user profile.

Tracked code ships only generic defaults. Values that identify a person,
device, employer or account live under ``private_overrides`` in
``config/user_profile.yaml`` (gitignored). The optional ``private_overrides``
mapping is defined locally. Safety policies use strict readers instead of defaults.
"""
from __future__ import annotations

import os
import re
from pathlib import Path, PureWindowsPath
from typing import Any
from unicodedata import normalize
from urllib.parse import unquote, urlsplit


class DevicePolicyError(ValueError):
    """Device-governed output must not proceed."""


class WorkKnowledgePolicyError(ValueError):
    """Knowledge ownership could not be established."""


class WorkKnowledgePaths:
    """Installation-relative source ownership, shared by readers and graph writers."""

    def __init__(self, installation: Path):
        self.root = installation.resolve()
        profile = self.root / "config" / "user_profile.yaml"
        message = "Invalid private_overrides.work_knowledge_paths: use a list of installation-relative files or folders."
        import yaml
        from lib.action_policy import load_action_policy_yaml

        try:
            text = profile.read_text(encoding="utf-8")
        except FileNotFoundError:
            if profile.is_symlink():
                raise WorkKnowledgePolicyError(message) from None
            text = "{}"
        except (OSError, UnicodeError):
            raise WorkKnowledgePolicyError(message) from None
        try:
            data = load_action_policy_yaml(text)
            if data is None:
                data = {}
            overrides = data.get("private_overrides", {}) if isinstance(data, dict) else None
            if isinstance(data, dict) and overrides is None:
                overrides = {}
            if not isinstance(overrides, dict):
                raise ValueError
            values = overrides.get("work_knowledge_paths")
            if values is None:
                values = []
            if not isinstance(values, list):
                raise ValueError
            paths = []
            for value in values:
                if not isinstance(value, str) or not value or value.strip() != value or any(ord(c) < 32 for c in value):
                    raise ValueError
                path = PureWindowsPath(value)
                if path.anchor or not path.parts or ".." in path.parts or any(":" in part for part in path.parts):
                    raise ValueError
                selected = self.root.joinpath(*path.parts)
                resolved = selected.resolve()
                if not resolved.is_relative_to(self.root) or resolved == self.root:
                    raise ValueError
                paths.append(selected)
        except (ValueError, OSError, RuntimeError, TypeError, yaml.YAMLError):
            raise WorkKnowledgePolicyError(message) from None
        self.configured = tuple(dict.fromkeys(paths))
        self._protected = self.configured + (
            self.root / "state/work", self.root / "knowledge/work-scrape",
            *(self.root / "state/connectors" / name for name in ("sharepoint_notes", "ado_notes", "meeting_notes")),
        )
        self._roots = frozenset(self._path_key(path) for root in self._protected for path in (root, root.resolve()))
        self._configured_names: set[str] | None = None

    def _matches_bare_source(self, name: str) -> bool:
        normalized = normalize("NFC", name).casefold()
        if any(not path.is_dir() and self._path_key(path)[-1] == normalized for path in self.configured):
            return True
        candidates = [self.root / directory / name for directory in ("knowledge", "state/connectors/inbox_notes")]
        existing = [candidate for candidate in candidates if candidate.is_file()]
        if existing:
            return all(self.contains(path) for path in existing)
        if self._configured_names is None:
            self._configured_names = {
                self._path_key(path)[-1]
                for root in self.configured if root.is_dir()
                for path in root.rglob("*") if path.is_file() and self.contains(path)
            }
        return normalized in self._configured_names

    @staticmethod
    def _path_key(path: Path) -> tuple[str, ...]:
        # Do not let case or Unicode spelling aliases bypass the exclusion.
        return tuple(normalize("NFC", part).casefold() for part in path.parts)

    def contains(self, path: Path) -> bool:
        selected = path if path.is_absolute() else self.root / path
        candidates = (self._path_key(Path(os.path.abspath(selected))), self._path_key(selected.resolve()))
        return any(candidate[:len(root)] == root for root in self._roots for candidate in candidates)

    @staticmethod
    def source_path(value: Any) -> Path | None:
        if not isinstance(value, str) or not value or "\x00" in value:
            return None
        path = value
        if value.startswith("file:"):
            try:
                uri = urlsplit(value)
            except ValueError:
                return None
            if uri.netloc not in ("", "localhost") or uri.query or uri.fragment:
                return None
            path = unquote(uri.path)
            if os.name == "nt" and re.match(r"^/[a-zA-Z]:/", path):
                path = path[1:]
        elif value.startswith("kb_file:"):
            path = value.removeprefix("kb_file:")
        if not path or path in (".", "..") or "\x00" in path or "://" in path:
            return None
        if ":" in path and not PureWindowsPath(path).drive:
            return None
        return Path(path.replace("\\", "/"))

    def matches_source(self, value: Any) -> bool:
        path = self.source_path(value)
        if path is None:
            return False
        if len(path.parts) == 1 and not path.is_absolute():
            return self._matches_bare_source(path.name)
        return self.contains(path)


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
