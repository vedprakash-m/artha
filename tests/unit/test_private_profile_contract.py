import ast
import json
import re
from pathlib import Path

import jsonschema
import pytest
import yaml

from preflight.passive_checks import run_passive_checks


ROOT = Path(__file__).resolve().parents[2]


@pytest.mark.parametrize("profile", ["privacy: {}\n", """
privacy:
  redact_keywords: [null]
private_overrides:
  device_suppress: false
"""])
def test_passive_health_names_both_invalid_policy_settings(tmp_path, profile):
    config = tmp_path / "config"
    config.mkdir()
    (tmp_path / "scripts").mkdir()
    (tmp_path / "scripts/work_loop.py").touch()
    (config / "user_profile.yaml").write_text(profile, encoding="utf-8")
    checks = run_passive_checks(tmp_path)
    warnings = [check for check in checks if not check.passed and check.severity == "P1"]
    for key in ("privacy.redact_keywords", "private_overrides.device_suppress"):
        assert any(key in check.message and "config/user_profile.yaml" in check.message
                   for check in warnings)


def test_passive_health_names_no_settings_before_a_profile_exists(tmp_path):
    (tmp_path / "config").mkdir()
    messages = " ".join(check.message for check in run_passive_checks(tmp_path))
    assert "redact_keywords" not in messages and "device_suppress" not in messages


def test_passive_health_accepts_empty_policies_and_warns_about_plain_work_people(tmp_path):
    config = tmp_path / "config"
    config.mkdir()
    (tmp_path / "scripts").mkdir()
    (tmp_path / "scripts/work_loop.py").touch()
    (config / "user_profile.yaml").write_text(
        "privacy: {redact_keywords: []}\nprivate_overrides: {device_suppress: []}\n",
        encoding="utf-8",
    )
    people = tmp_path / "state/work/work-people.md"
    people.parent.mkdir(parents=True)
    people.write_text("Example Work record\n", encoding="utf-8")
    checks = run_passive_checks(tmp_path)
    assert not any(not check.passed and "redact_keywords" in check.message for check in checks)
    assert not any(not check.passed and "device_suppress" in check.message for check in checks)
    assert any(not check.passed and check.severity == "P1" and "state/work/work-people.md" in check.message
               and "encryption" in check.message for check in checks)
    assert people.read_text(encoding="utf-8") == "Example Work record\n"


def test_work_people_registry_records_encryption_requirement_without_moving_live_path():
    registry = yaml.safe_load((ROOT / "config/state_registry.yaml").read_text(encoding="utf-8"))["state_files"]
    row = next(row for row in registry if row["path"] == "state/work/work-people.md")
    assert row["encryption_required"] is True
    domains = yaml.safe_load((ROOT / "config/domain_registry.yaml").read_text(encoding="utf-8"))["domains"]
    assert domains["work-people"]["state_file"] == row["path"]
    assert domains["work-people"]["requires_vault"] is False


@pytest.mark.parametrize("value", [[{"keywords": ["example role"]}], ["legacy label"]])
def test_archetype_schema_accepts_runtime_shape_and_legacy_strings(value):
    schema = json.loads((ROOT / "config/user_profile.schema.json").read_text(encoding="utf-8"))
    jsonschema.Draft202012Validator(schema).evolve(
        schema=schema["properties"]["private_overrides"]["properties"]["career_archetypes"]
    ).validate(value)


@pytest.mark.parametrize(("entries", "keywords"), [
    ([{"keywords": ["example role"]}], [["example role"]]),
    (["legacy label"], []),
])
def test_archetype_reader_ignores_old_strings_and_uses_keyword_objects(monkeypatch, entries, keywords):
    from lib import private_overrides
    from skills.portal_scanner import PortalScanner

    monkeypatch.setattr(private_overrides, "private_override", lambda *_: entries)
    assert object.__new__(PortalScanner)._load_archetypes() == keywords


def test_each_private_override_reader_has_a_profile_entry_and_schema():
    keys = set()
    unresolved = set()
    delegated = {"_matches": 1, "_sensor_match": 1, "_appliance_label": 0,
                 "_identifier": 0, "_review_identifier": 1}
    # These call sites derive their keys from finite sets instead of string literals.
    dynamic = {
        ("scripts/work/live_sources.py", "f'work_live_ado_{key}'"): {
            "work_live_ado_organization", "work_live_ado_project"},
        ("scripts/skills/home_intelligence.py", "f'{former_zone}_cameras'"): {
            "indoor_cameras", "front_cameras", "back_side_cameras", "garage_cameras", "suppressed_cameras"},
        ("scripts/skills/home_intelligence.py", "key"): set(),
        ("scripts/skills/home_device_monitor.py", "key"): set(),
        ("scripts/work/identifiers.py", "key"): set(),
    }
    for path in (ROOT / "scripts").rglob("*.py"):
        raw = path.read_text(encoding="utf-8")
        relative = path.relative_to(ROOT).as_posix()
        for node in ast.walk(ast.parse(raw)):
            if isinstance(node, ast.Constant) and isinstance(node.value, str):
                keys.update(re.findall(r"\bprivate_overrides\.([a-z][a-z0-9_]+)\b", node.value))
            if not isinstance(node, ast.Call) or not isinstance(node.func, ast.Name):
                continue
            function = node.func.id
            if function not in {"private_override", *delegated}:
                continue
            index = delegated.get(function, 0)
            if len(node.args) <= index:
                continue
            key = node.args[index]
            if isinstance(key, ast.Constant) and isinstance(key.value, str):
                if function == "private_override" or key.value not in {"state", "before", "after"}:
                    keys.add(key.value)
            elif function == "private_override":
                lookup = relative, ast.unparse(key)
                if lookup not in dynamic:
                    unresolved.add(lookup)
                keys.update(dynamic.get(lookup, ()))
    for path in [ROOT / "config/Artha.core.md", *(ROOT / "config/workflow").glob("*.md"),
                 *(ROOT / "prompts").glob("*.md")]:
        keys.update(re.findall(r"\bprivate_overrides\.([a-z][a-z0-9_]+)\b", path.read_text(encoding="utf-8")))
    example = yaml.safe_load((ROOT / "config/user_profile.example.yaml").read_text(encoding="utf-8"))
    schema = json.loads((ROOT / "config/user_profile.schema.json").read_text(encoding="utf-8"))
    fields = schema["properties"]["private_overrides"]["properties"]
    assert not unresolved, sorted(unresolved)
    missing_example = sorted(keys - set(example["private_overrides"]))
    missing_schema = sorted(keys - set(fields))
    assert not (missing_example or missing_schema), f"example: {', '.join(missing_example)}\nschema: {', '.join(missing_schema)}"
