"""The public Work commands do not require private add-ons."""
from __future__ import annotations

import sys
from datetime import datetime, timezone
from io import BytesIO
from pathlib import Path
from types import ModuleType, SimpleNamespace

import pytest
import yaml

import work_loop
import work_reader
from test_work_publication_producers import _work_fixture, generation
from work import briefing, bridge_files, live_sources, reflect, work_map


@pytest.fixture(autouse=True)
def no_addons(monkeypatch):
    for name in ("addon_question_link", "addon_program_note", "addon_ops"):
        monkeypatch.setitem(sys.modules, f"work.{name}", None)
    monkeypatch.setitem(sys.modules, "lib.addon_knowledge_hub", None)


@pytest.fixture(params=[False, True], ids=["unenrolled", "enrolled"])
def publication(request, tmp_path, monkeypatch):
    yield from (
        {**work, "enrolled": request.param}
        for work in _work_fixture(tmp_path, monkeypatch, enrolled=request.param)
    )


def test_program_add_saves_once_without_question_link(publication, monkeypatch):
    state = publication["state"]
    before = generation(publication) if publication["enrolled"] else None
    writes = []
    from lib import state_writer
    original = state_writer.write_atomic

    def legacy(path, text):
        writes.append(path.name)
        return original(path, text)

    monkeypatch.setattr(state_writer, "write_atomic", legacy)
    note = work_map.owner_change("Example Corp", "advise", work=state)

    assert "added program Example Corp" in note and "not installed" in note
    assert work_map.load(state)["programs"] == [
        {"name": "Example Corp", "status": "active", "role": "advise", "role_by": "owner"}
    ]
    if before is not None:
        assert generation(publication) == before + 1
        assert writes == []
    else:
        assert writes == ["work-map.yaml"]
    assert sorted(p.name for p in state.iterdir()) == ["work-map.yaml"]

    saved = (state / "work-map.yaml").read_bytes()
    after = generation(publication) if publication["enrolled"] else None
    with pytest.raises(ValueError, match="has no program"):
        work_map.owner_change("Sample Bank", end=True, work=state)
    if publication["enrolled"]:
        assert generation(publication) == after
    assert (state / "work-map.yaml").read_bytes() == saved


def test_archive_and_live_findings_save_without_question_link(publication):
    state = publication["state"]
    before = generation(publication) if publication["enrolled"] else None
    archive = "### Rebuilt — 2041-W02\n\nDecisions from Example Corp.\n"
    assert "Reflection archive saved: 1 periods" in reflect._save_archive(archive.encode(), state)
    assert (state / "work-reflections-archive.md").read_text(encoding="utf-8").endswith(archive)
    findings = "Example Corp documented the decision in the team meeting."
    assert live_sources.save_findings(findings, state).endswith("live-findings.md")
    assert findings in (state / "live-findings.md").read_text(encoding="utf-8")
    if before is not None:
        assert generation(publication) == before + 2


def test_refresh_and_briefing_report_only_the_missing_question_link(publication):
    state = publication["state"]
    output = work_map.refresh(state)
    assert "Work map: 0 programs, version 0." in output
    assert "Work map check: question link not installed." in output
    assert briefing._question_link_section().strip() == "Question link: not installed."


def test_ops_reads_cache_without_refresh_addon(tmp_path, monkeypatch, capsys):
    from work import helpers

    monkeypatch.setattr(work_reader, "_WORK_STATE_DIR", tmp_path)
    monkeypatch.setattr(work_reader, "_REPO_ROOT", tmp_path)
    monkeypatch.setattr(helpers, "_WORK_STATE_DIR", tmp_path)
    assert work_reader.main(["--command", "ops"]) == 0
    assert "not installed" in capsys.readouterr().out

    (tmp_path / "ops-dashboard.md").write_text("# Example Corp dashboard\n", encoding="utf-8")
    assert work_reader.main(["--command", "ops"]) == 0
    assert "# Example Corp dashboard" in capsys.readouterr().out
    assert work_reader.main(["--command", "ops", "refresh"]) == 0
    assert capsys.readouterr().out.splitlines()[0] == "Ops dashboard add-on: not installed."


def test_weekly_priorities_reports_absence_without_reading_stdin(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(work_reader, "_REPO_ROOT", tmp_path)
    assert work_reader.main(["--command", "weekly-priorities", "--ingest", "-"]) == 0
    assert capsys.readouterr().out.splitlines()[0] == "Weekly priorities add-on: not installed."


def test_installed_weekly_priorities_requires_the_stdin_form(tmp_path, monkeypatch):
    from work import helpers

    addon = ModuleType("work.addon_program_note")
    calls = []

    def save(text, state):
        calls.append((text, state))
        return "Saved."

    addon.save = save
    monkeypatch.setitem(sys.modules, addon.__name__, addon)
    monkeypatch.setattr(helpers, "_WORK_STATE_DIR", tmp_path)
    raw = b'{"program": "Example Corp"}'
    monkeypatch.setattr(sys, "stdin", SimpleNamespace(buffer=BytesIO(raw)))
    with pytest.raises(ValueError, match="send the JSON on stdin"):
        work_reader._save_weekly_priorities(["--ingest", "example.json"])
    assert calls == []
    assert work_reader._save_weekly_priorities(["--ingest", "-"]) == "Saved."
    assert calls == [(raw.decode(), tmp_path)]


def test_installed_ops_runs_only_for_explicit_refresh(tmp_path, monkeypatch):
    monkeypatch.setattr(work_reader, "_WORK_STATE_DIR", tmp_path)
    target = tmp_path / "ops-dashboard.md"
    target.write_text("Earlier snapshot\n", encoding="utf-8")
    ops = ModuleType("work.addon_ops")
    args = []

    def main():
        args.extend(sys.argv[1:])
        Path(args[1]).write_text("New snapshot\n", encoding="utf-8")

    ops.main = main
    monkeypatch.setitem(sys.modules, ops.__name__, ops)
    assert "Earlier snapshot" in work_reader._ops_command([])
    assert args == []
    assert "New snapshot" in work_reader._ops_command(["refresh"])
    assert args == ["--output", str(target)]


def test_bridge_reads_are_bounded_and_reject_symlinks(tmp_path):
    source = tmp_path / "live-sources.md"
    source.write_bytes(b'\xef\xbb\xbf---\r\nupdated: "2041-01-10"\r\n---\r\n')
    assert bridge_files._field(bridge_files._read(source), "updated") == "2041-01-10"
    linked = tmp_path / "link.md"
    linked.symlink_to(source)
    assert bridge_files._read(linked) == ""
    source.write_bytes(b"x" * (bridge_files.MAX_BYTES + 1))
    assert bridge_files._read(source) == ""


def test_default_work_identifiers_and_missing_integration_settings(tmp_path, monkeypatch):
    monkeypatch.setattr(briefing, "_ACTIONS_FILE", tmp_path / "missing.json")
    providers = work_loop.ProviderAvailability(
        background_agent=True, background_agent_agent="example-agent", knowledge_hub_mcp=True,
    )
    assert providers.names == ["background_agent(example-agent)", "knowledge_hub_mcp"]
    assert work_loop._background_agent_tracker_path().name == ".background_agent_tracker.json"
    assert work_loop._background_agent_poison_path().name == "work-background_agent-unverified.json"
    assert work_loop._knowledge_hub_audit_pattern() == ".knowledge_hub_audit_*.json"
    assert "Background agent provider unavailable." in briefing._open_actions_section(
        {"providers_used": [], "degraded_providers": ["background_agent"]}
    )
    assert getattr(briefing.WorkBriefingConfig(), f"{briefing.review_milestone_type()}_season_alert") is False
    assert work_loop.WorkLoop()._load_schedule_config()["timezone"] == "UTC"
    assert live_sources.fetch([{"engine": "wiql"}], token=lambda _: pytest.fail("unexpected sign-in"))[0][
        "error"
    ] == "set the Azure DevOps organization and project in this query or Work settings"
    loop = work_loop.WorkLoop(mode=work_loop.LoopMode.REFRESH)
    loop._fire_knowledge_hub_async()
    assert loop._result.warnings == ["Knowledge hub add-on: not installed."]
    assert loop._result.errors == []


def test_configured_work_identifiers_preserve_storage_and_aliases(work_config_dir, tmp_path, monkeypatch, capsys):
    from work import career, helpers

    profile = {
        "work": {"refresh": {"sample_runner_discovery_timeout_sec": 12}},
        "private_overrides": {
            "work_background_agent_id": "sample_runner",
            "work_knowledge_hub_id": "sample_hub",
            "work_knowledge_hub_server": "sample_mcp",
            "work_review_milestone_type": "sample_review",
            "work_review_name": "Sample Review",
            "work_command_aliases": {"example-review": "review-cycle", "example-prep": "review-cycle-prep"},
            "work_live_ado_organization": "Example Corp",
            "work_live_ado_project": "Library Catalogue",
            "work_default_timezone": "Etc/UTC",
        },
    }
    (work_config_dir / "user_profile.yaml").write_text(yaml.safe_dump(profile), encoding="utf-8")
    monkeypatch.setattr(briefing, "_ACTIONS_FILE", tmp_path / "missing.json")
    for module in (briefing, career, helpers):
        monkeypatch.setattr(module, "_WORK_STATE_DIR", tmp_path)
    monkeypatch.setattr(work_reader, "_REPO_ROOT", tmp_path)
    providers = work_loop.ProviderAvailability(
        background_agent=True, background_agent_agent="example-agent", knowledge_hub_mcp=True,
    )
    assert providers.names == ["sample_runner(example-agent)", "sample_hub_mcp"]
    assert work_loop._background_agent_tracker_path().name == ".sample_runner_tracker.json"
    assert work_loop._background_agent_poison_path().name == "work-sample_runner-unverified.json"
    assert work_loop._knowledge_hub_audit_pattern() == ".sample_hub_audit_*.json"
    assert work_loop.knowledge_hub_server() == "sample_mcp"
    assert work_loop.WorkLoop()._background_agent_discovery_timeout() == 12
    assert work_loop.WorkLoop()._load_schedule_config()["timezone"] == "Etc/UTC"
    assert "Sample runner provider unavailable." in briefing._open_actions_section(
        {"providers_used": [], "degraded_providers": ["sample_runner"]}
    )
    monkeypatch.setattr(briefing, "_read_org_calendar_milestones", lambda: [{
        "date": datetime.now(timezone.utc).date().isoformat(), "type": "sample_review_submission",
    }])
    assert briefing._build_briefing_config({}, {}, {}, {}).sample_review_season_alert is True
    assert live_sources._ado_location({}) == ("Example Corp", "Library Catalogue")
    assert work_reader.main(["--command", "example-review"]) == 0
    assert "WORK SAMPLE REVIEW — EVIDENCE" in capsys.readouterr().out
    assert work_reader.main(["--command", "example-prep"]) == 0
    assert "WORK SAMPLE REVIEW-PREP" in capsys.readouterr().out
