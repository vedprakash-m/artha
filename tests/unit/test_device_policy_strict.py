import json

import pytest

from lib.private_overrides import DevicePolicyError, read_device_policy
from middleware import guardrails
from preflight import runtime_checks


@pytest.fixture
def profile(tmp_path, monkeypatch):
    config = tmp_path / "config"
    config.mkdir()
    monkeypatch.setattr(guardrails, "__file__", str(tmp_path / "scripts/middleware/guardrails.py"))
    monkeypatch.setattr(runtime_checks, "ARTHA_DIR", str(tmp_path))
    monkeypatch.setattr(guardrails.platform, "node", lambda: "test-device")
    return config / "user_profile.yaml"


def test_valid_policy_is_applied_by_guard_and_preflight(profile):
    profile.write_text(
        "private_overrides:\n"
        "  device_suppress:\n"
        "    - hostname: TEST-DEVICE\n"
        "      suppress_domains: [finance]\n"
        "    - hostname: other-device\n"
        "      suppress_domains: [travel]\n",
        encoding="utf-8",
    )
    guard = guardrails.DeviceSuppressGR()
    assert guard.check({"domain": "finance"}, {}).result is guardrails.TripwireResult.HALT
    assert guard.check({}, {"domain": "travel"}).result is guardrails.TripwireResult.PASS
    assert runtime_checks.check_device_policy().passed
    runtime_checks._write_device_context()
    manifest = profile.parents[1] / "tmp/device_context.json"
    assert json.loads(manifest.read_text(encoding="utf-8"))["suppressed_domains"] == ["finance"]


@pytest.mark.parametrize("value", ["[]", "{}"])
def test_explicit_empty_policy_passes(profile, value):
    profile.write_text(f"private_overrides:\n  device_suppress: {value}\n", encoding="utf-8")
    assert read_device_policy(str(profile.parent)) == []
    assert guardrails.DeviceSuppressGR().check({}, "finance").result is guardrails.TripwireResult.PASS
    assert runtime_checks.check_device_policy().passed


def test_empty_shared_policy_does_not_override_strict_profile(profile):
    (profile.parent / "guardrails.yaml").write_text("device_suppress:\n", encoding="utf-8")
    profile.write_text("private_overrides:\n  device_suppress: []\n", encoding="utf-8")
    assert read_device_policy(str(profile.parent)) == []
    profile.write_text("private_overrides:\n  device_suppress:\n", encoding="utf-8")
    with pytest.raises(DevicePolicyError, match="Malformed"):
        read_device_policy(str(profile.parent))


def test_wizard_writes_an_explicit_empty_policy(profile, monkeypatch):
    import artha

    monkeypatch.setattr(artha, "_USER_PROFILE", profile)
    artha._write_profile_from_wizard("Alex Example", "alex@example.com", "UTC", "single", [])
    assert read_device_policy(str(profile.parent)) == []


@pytest.mark.parametrize("contents", [
    None,
    b"private_overrides: {}\n",
    b"private_overrides:\n  device_suppress: [\n",
    b"private_overrides:\n  device_suppress: null\n",
    b"private_overrides:\n  device_suppress: invalid\n  device_suppress: []\n",
    b"private_overrides:\n  device_suppress: [{hostname: test-device, suppress_domains: finance}]\n",
    b"private_overrides:\n  device_suppress: [{hostnme: test-device, suppress_domains: [finance]}]\n",
    b"\xff",
])
def test_invalid_policy_halts_device_governed_output(profile, contents):
    if contents is not None:
        profile.write_bytes(contents)
    with pytest.raises(DevicePolicyError, match=r"private_overrides\.device_suppress"):
        read_device_policy(str(profile.parent))
    result = guardrails.DeviceSuppressGR().check({}, {"domain": "finance"})
    assert result.result is guardrails.TripwireResult.HALT
    check = runtime_checks.check_device_policy()
    assert not check.passed
    assert check.message == result.message


def test_unreadable_profile_cannot_reuse_a_previous_policy_or_leave_a_pass_manifest(profile):
    profile.write_text("private_overrides:\n  device_suppress: []\n", encoding="utf-8")
    runtime_checks._write_device_context()
    profile.unlink()
    profile.mkdir()
    with pytest.raises(DevicePolicyError, match="could not read"):
        runtime_checks._write_device_context()
    manifest = profile.parents[1] / "tmp/device_context.json"
    assert not manifest.exists()
