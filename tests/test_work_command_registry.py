from pathlib import Path

import yaml


def test_work_command_state_records_have_declared_plaintext_authority():
    registry = yaml.safe_load(
        (Path(__file__).resolve().parents[1] / "config" / "domain_registry.yaml").read_text(encoding="utf-8")
    )["domains"]
    for name in ("work-summary", "work-decisions", "work-open-items"):
        record = registry[name]
        assert record["command_namespace"] == "work"
        assert record["state_file"] == f"state/work/{name}.md"
        assert record["requires_vault"] is False
        assert record["always_load"] is False


def test_work_review_cycle_commands_are_documented():
    commands = (Path(__file__).resolve().parents[1] / "config" / "commands.md").read_text(encoding="utf-8")
    assert "## `/work review-cycle` — Review Evidence Assembly" in commands
    assert "## `/work review-cycle-prep` — Performance Review Preparation" in commands
