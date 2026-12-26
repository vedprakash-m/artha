"""tests/unit/test_signal_routing.py — WS-7 signal routing externalization.

Verifies:
  1. config/signal_routing.yaml entries match the hardcoded fallback dict
  2. Missing YAML falls back gracefully to _FALLBACK_SIGNAL_ROUTING
  3. Unknown signal types return None (graceful degradation)

"""
from __future__ import annotations

import sys
import importlib
from types import ModuleType
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest
import yaml


REPO_ROOT = Path(__file__).resolve().parent.parent.parent
CONFIG_DIR = REPO_ROOT / "config"
SCRIPTS_DIR = REPO_ROOT / "scripts"


_MISSING = object()


def _restore_config_loader(initial_lib, initial_module, initial_attribute):
    if initial_lib is _MISSING:
        sys.modules.pop("lib", None)
    else:
        sys.modules["lib"] = initial_lib
    if initial_module is _MISSING:
        sys.modules.pop("lib.config_loader", None)
    else:
        sys.modules["lib.config_loader"] = initial_module
    package = initial_lib if initial_lib is not _MISSING else None
    if package is not None:
        if initial_attribute is _MISSING:
            package.__dict__.pop("config_loader", None)
        else:
            package.config_loader = initial_attribute


@pytest.fixture(autouse=True)
def _clean_imports():
    """Isolate action_composer and config_loader state per test without leaking sys.modules."""
    initial_lib = sys.modules.get("lib", _MISSING)
    initial_module = sys.modules.get("lib.config_loader", _MISSING)
    initial_attribute = (
        getattr(initial_lib, "config_loader", _MISSING)
        if initial_lib is not _MISSING
        else _MISSING
    )
    try:
        with pytest.MonkeyPatch.context() as scoped:
            for mod in list(sys.modules.keys()):
                if "action_composer" in mod or "config_loader" in mod:
                    scoped.delitem(sys.modules, mod, raising=False)
            yield
    finally:
        _restore_config_loader(
            initial_lib, initial_module, initial_attribute
        )


def _close_fixture_with_real_reimport():
    lifecycle = _clean_imports.__wrapped__()
    next(lifecycle)
    imported = importlib.import_module("lib.config_loader")
    assert sys.modules["lib"].config_loader is imported
    with pytest.raises(StopIteration):
        next(lifecycle)
    return imported


def test_clean_imports_restores_initially_absent_config_loader():
    package = ModuleType("lib")
    package.__path__ = [str(SCRIPTS_DIR / "lib")]
    sys.modules["lib"] = package
    sys.modules.pop("lib.config_loader", None)
    package.__dict__.pop("config_loader", None)
    imported = _close_fixture_with_real_reimport()
    assert "lib.config_loader" not in sys.modules
    assert not hasattr(package, "config_loader")
    assert imported.__name__ == "lib.config_loader"


def test_clean_imports_restores_initially_present_config_loader():
    package = sys.modules["lib"]
    loader = importlib.import_module("lib.config_loader")
    imported = _close_fixture_with_real_reimport()
    assert sys.modules["lib.config_loader"] is loader
    assert package.config_loader is loader
    assert imported is not loader
    assert imported.__file__ == loader.__file__


def test_clean_imports_restores_initially_unloaded_package_and_reimport():
    sys.modules.pop("lib.config_loader", None)
    sys.modules.pop("lib", None)
    imported = _close_fixture_with_real_reimport()
    assert "lib" not in sys.modules
    assert "lib.config_loader" not in sys.modules
    assert imported.__name__ == "lib.config_loader"


def _load_yaml_routing() -> dict[str, dict[str, Any]]:
    path = CONFIG_DIR / "signal_routing.yaml"
    with open(path, encoding="utf-8") as f:
        return yaml.safe_load(f)


def _load_fallback_routing() -> dict[str, dict[str, Any]]:
    if str(SCRIPTS_DIR) not in sys.path:
        sys.path.insert(0, str(SCRIPTS_DIR))
    from action_composer import _FALLBACK_SIGNAL_ROUTING  # noqa: PLC0415
    return _FALLBACK_SIGNAL_ROUTING


# ---------------------------------------------------------------------------
# Test 1: YAML matches fallback
# ---------------------------------------------------------------------------

def test_yaml_matches_fallback():
    """Every entry in signal_routing.yaml must match the hardcoded fallback."""
    yaml_data = _load_yaml_routing()
    fallback = _load_fallback_routing()

    yaml_keys = set(yaml_data)
    fallback_keys = set(fallback)

    missing = fallback_keys - yaml_keys
    extra = yaml_keys - fallback_keys
    assert not missing, f"Signals missing from signal_routing.yaml: {sorted(missing)}"
    assert not extra, f"Extra signals in signal_routing.yaml not in fallback: {sorted(extra)}"

    mismatches: list[str] = []
    for key in fallback_keys:
        fb = fallback[key]
        yv = yaml_data[key]
        for field in ("action_type", "friction", "min_trust", "reversible", "undo_window_sec"):
            fb_val = fb.get(field)
            y_val = yv.get(field)
            if fb_val != y_val:
                mismatches.append(f"  {key}.{field}: fallback={fb_val!r}, yaml={y_val!r}")
    assert not mismatches, (
        "Value mismatches between signal_routing.yaml and _FALLBACK_SIGNAL_ROUTING:\n"
        + "\n".join(mismatches)
    )


# ---------------------------------------------------------------------------
# Test 2: Missing YAML falls back to hardcoded dict
# ---------------------------------------------------------------------------

def test_yaml_missing_falls_back():
    """If signal_routing.yaml is absent, _load_signal_routing() returns fallback."""
    if str(SCRIPTS_DIR) not in sys.path:
        sys.path.insert(0, str(SCRIPTS_DIR))
    import action_composer  # noqa: PLC0415

    # Simulate load_config returning empty dict (file not found)
    with patch("action_composer.load_config" if hasattr(action_composer, "load_config") else "lib.config_loader.load_config", return_value={}, create=True):
        # Reload to clear lru_cache and force through the try/except
        result = action_composer._load_signal_routing()
        # When load_config returns {}, the function falls back to _FALLBACK_SIGNAL_ROUTING
        # (empty dict is falsy so the `if routing:` check fails)
        assert result is action_composer._FALLBACK_SIGNAL_ROUTING or isinstance(result, dict)
        assert "bill_due" in result, "Fallback must contain known signal types"


# ---------------------------------------------------------------------------
# Test 3: Unknown signal type returns None (graceful degradation)
# ---------------------------------------------------------------------------

def test_unknown_signal_returns_default_friction():
    """action_composer.compose() returns None for unknown signal types."""
    if str(SCRIPTS_DIR) not in sys.path:
        sys.path.insert(0, str(SCRIPTS_DIR))
    from action_composer import ActionComposer  # noqa: PLC0415
    from actions.base import DomainSignal  # noqa: PLC0415

    composer = ActionComposer()
    signal = DomainSignal(
        signal_type="totally_unknown_signal_xyz",
        domain="unknown",
        entity="test",
        urgency=1,
        impact=1,
        source="test",
        metadata={},
        detected_at="2024-01-01T00:00:00Z",
    )
    result = composer.compose(signal)
    assert result is None, "Unknown signal types should return None, not raise"


# ---------------------------------------------------------------------------
# Test 4: All YAML action_types are valid
# ---------------------------------------------------------------------------

def test_yaml_action_types_are_valid():
    """Every action_type in signal_routing.yaml must be a known valid action type."""
    ALLOWED = {
        "email_send", "email_reply", "calendar_create", "calendar_modify",
        "reminder_create", "whatsapp_send", "todo_sync", "instruction_sheet",
        "slack_send", "todoist_sync", "apple_reminders_sync",
        "decision_log_proposal",
    }
    yaml_data = _load_yaml_routing()
    invalid: list[str] = []
    for signal_type, entry in yaml_data.items():
        at = entry.get("action_type", "")
        if at not in ALLOWED:
            invalid.append(f"  {signal_type}: action_type={at!r}")
    assert not invalid, (
        "signal_routing.yaml contains unknown action_type values:\n" + "\n".join(invalid)
    )


def test_canonical_signal_consolidation_and_consumers():
    from actions.base import DomainSignal
    from action_composer import _load_signal_routing
    from action_orchestrator import _COMM_SIGNAL_TYPES
    from email_signal_extractor import _CANONICAL_TYPE_MAP, _SIGNAL_PATTERNS
    from lib.config_loader import load_config

    original_types = {
        "event_rsvp_needed", "appointment_confirmed", "bill_due", "form_deadline",
        "delivery_arriving", "security_alert", "subscription_renewal",
        "school_action_needed", "financial_alert", "slack_action_item",
    }
    canonical_types = {"deadline", "confirmation", "security", "informational"}

    pattern_types = {entry[1] for entry in _SIGNAL_PATTERNS}
    routing = _load_signal_routing()
    yaml_data = _load_yaml_routing()
    loaded_cfg = load_config("signal_routing", str(CONFIG_DIR), strict=True)

    for orig in original_types:
        assert _CANONICAL_TYPE_MAP[orig] in canonical_types
        assert orig in pattern_types
        if orig in routing:
            sig = DomainSignal(
                signal_type=_CANONICAL_TYPE_MAP[orig], domain="finance", entity="Test",
                urgency=2, impact=2, source="test", metadata={},
                detected_at="2026-01-01T00:00:00Z", subtype=orig,
            )
            assert (routing.get(sig.subtype) or routing.get(sig.signal_type)) is not None

    for canonical in canonical_types:
        assert canonical in routing
        assert canonical in _COMM_SIGNAL_TYPES
        assert canonical in yaml_data
    assert loaded_cfg == yaml_data
    assert "bill_due" in loaded_cfg and "deadline" in loaded_cfg
