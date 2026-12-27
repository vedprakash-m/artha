from __future__ import annotations

import pytest

from lib.light_mode import effective_cutover


def test_t19_manifest_reader_compatible_seal_origins_are_explicit():
    from lib.light_mode import manifest_seal_origin

    assert manifest_seal_origin({}) == "legacy_unknown"
    assert manifest_seal_origin({"seal_origin": "automatic"}) == "automatic"
    assert manifest_seal_origin({"seal_origin": "owner_terminal"}) == "owner_terminal"


def test_t19_manifest_reader_rejects_unknown_future_origin():
    from lib.light_mode import manifest_seal_origin

    with pytest.raises(ValueError, match="unknown"):
        manifest_seal_origin({"seal_origin": "future_authority"})


def test_cutover_file_can_only_be_forced_off():
    assert effective_cutover(configured=True, environment=None) is True
    assert effective_cutover(configured=True, environment="1") is True
    assert effective_cutover(configured=True, environment="0") is False
    assert effective_cutover(configured=False, environment=None) is False
    assert effective_cutover(configured=False, environment="1") is False


def test_cutover_description_names_ignored_opt_in(monkeypatch):
    from lib.light_mode import describe_cutover

    description = describe_cutover(configured=False, environment="1")
    assert description["enabled"] is False
    assert description["mode"] == "light"
    assert "ignored" in description["detail"].lower()


def _config(root, text):
    (root / "config").mkdir(parents=True, exist_ok=True)
    (root / "config" / "catchup_core.yaml").write_text(text, encoding="utf-8")


def test_configured_cutover_reads_the_real_file_shape(tmp_path):
    from lib.light_mode import configured_cutover

    assert configured_cutover(tmp_path) is False  # missing file
    _config(tmp_path, "schema: 1\ncutover: true  # reviewed\nrelease: {}\n")
    assert configured_cutover(tmp_path) is True
    _config(tmp_path, "cutover: false\n")
    assert configured_cutover(tmp_path) is False
    _config(tmp_path, "cutover: [unterminated\n")
    assert configured_cutover(tmp_path) is False  # unreadable never enables the Engine


def test_preflight_handoff_check_follows_the_config_file(monkeypatch, tmp_path):
    from lib.write_refusals import record_refusal
    from preflight import runtime_checks

    monkeypatch.delenv("ARTHA_CUTOVER", raising=False)
    monkeypatch.delenv("ARTHA_PREFLIGHT_READ_ONLY", raising=False)
    monkeypatch.setenv("ARTHA_LOCAL_DIR", str(tmp_path / "ambient-local"))
    record_refusal(tmp_path / "other.md", "synthetic prior refusal")
    monkeypatch.setattr(runtime_checks, "ARTHA_DIR", str(tmp_path))
    (tmp_path / "state").mkdir()
    (tmp_path / "state" / "goals.md").write_text("Synthetic goals\n", encoding="utf-8")
    _config(tmp_path, "cutover: true\n")
    handoff = runtime_checks.check_light_handoff()
    assert handoff.passed
    assert handoff.status == "not_applicable"
    assert "Authoritative" in runtime_checks.check_effective_cutover().message

    _config(tmp_path, "cutover: false\n")
    result = runtime_checks.check_light_handoff(read_only=True)
    assert not result.passed  # a read-only run reports and never seals
    assert result.severity == "P1"  # unverified handoff means read-only use, never a NO-GO
    assert result.status == "unverified"
    assert "Light mode" in runtime_checks.check_effective_cutover().message
    assert not runtime_checks.check_light_handoff().passed

    monkeypatch.setenv("ARTHA_LOCAL_DIR", str(tmp_path / "local"))
    handoff = runtime_checks.check_light_handoff()
    assert handoff.passed, handoff.message  # a normal run takes the handoff over
    assert handoff.status == "verified"
