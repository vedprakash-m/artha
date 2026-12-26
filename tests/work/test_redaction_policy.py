import pytest

import work_bootstrap
import work_domain_writers
from work_domain_writers import (
    append_career_evidence, write_calendar_state, write_comms_state, write_incidents_state,
    write_projects_state,
)
from work_notes import NotesCapture, NotesWriter, cmd_remember, main
from work_warm_start import (
    PersonRecord, SourceRecord, WarmStartAggregator, run_warm_start, write_work_people, write_work_sources,
)


@pytest.mark.parametrize("policy, expected", [
    ("['orchard']", "[REDACTED]"),
    ("[]", "Orchard"),
])
def test_explicit_policy(work_config_dir, tmp_path, policy, expected):
    (work_config_dir / "user_profile.yaml").write_text(
        f"privacy:\n  redact_keywords: {policy}\n", encoding="utf-8")
    dest = tmp_path / "work-career.md"
    append_career_evidence({"description": "Orchard"}, dest, redact_keywords=[])
    assert f"Description: {expected}\n" in dest.read_text(encoding="utf-8")


@pytest.mark.parametrize("profile", [
    None,
    "privacy: {}\n",
    "privacy: [\n",
    "privacy: false\n",
    "privacy: {redact_keywords: null}\n",
    "privacy: {redact_keywords: orchard}\n",
    "privacy: {redact_keywords: [orchard, false]}\n",
    "privacy: {redact_keywords: [' ']}\n",
], ids=["missing-file", "missing-setting", "invalid-yaml", "invalid-section",
        "null", "scalar", "mixed-list", "blank-entry"])
def test_invalid_policy_publishes_nothing(work_config_dir, tmp_path, capsys, profile):
    path = work_config_dir / "user_profile.yaml"
    if profile is None:
        path.unlink(missing_ok=True)
    else:
        path.write_text(profile, encoding="utf-8")
    _assert_no_publication(tmp_path, capsys)


def test_unreadable_policy_publishes_nothing(work_config_dir, tmp_path, capsys):
    path = work_config_dir / "user_profile.yaml"
    path.unlink(missing_ok=True)
    path.mkdir()
    _assert_no_publication(tmp_path, capsys)


def _assert_no_publication(tmp_path, capsys):
    state = tmp_path / "work"
    state.mkdir()
    dest = state / "work-comms.md"
    dest.write_bytes(b"existing state\n")
    with pytest.raises(ValueError, match=r"privacy\.redact_keywords"):
        write_comms_state([], [], dest, redact_keywords=[])
    with pytest.raises(ValueError, match=r"privacy\.redact_keywords"):
        write_calendar_state([], {}, state / "work-calendar.md")
    with pytest.raises(ValueError, match=r"privacy\.redact_keywords"):
        write_projects_state([], {}, state / "work-projects.md")

    capture = NotesCapture.from_dict({
        "meeting_title": "Planning 1:1",
        "notes_free_text": "Orchard",
        "action_items": [{"title": "Draft notes"}],
        "decisions": [{"summary": "Use a checklist"}],
    })
    result = NotesWriter(state).write(capture)
    assert not result.ok
    assert "privacy.redact_keywords" in result.errors[0]
    assert not result.follow_up_package

    for text in ("Orchard", "org-calendar: Orchard"):
        assert main(["--remember", text, "--state-dir", str(state)]) != 0
        output = capsys.readouterr()
        assert "privacy.redact_keywords" in output.err
        assert not output.out
    assert list(state.iterdir()) == [dest]
    assert dest.read_bytes() == b"existing state\n"


def test_malformed_override_publishes_nothing(work_config_dir, tmp_path):
    (work_config_dir / "user_profile.yaml").write_text(
        "privacy: {redact_keywords: []}\n", encoding="utf-8")
    dest = tmp_path / "work-career.md"
    with pytest.raises(ValueError, match=r"privacy\.redact_keywords.*override"):
        append_career_evidence({"description": "Orchard"}, dest, redact_keywords="orchard")
    assert not dest.exists()


def test_notes_use_policy_once_per_capture_and_include_additive_override(work_config_dir, tmp_path, monkeypatch):
    (work_config_dir / "user_profile.yaml").write_text(
        "privacy: {redact_keywords: [orchard]}\n", encoding="utf-8")
    read_profile = work_domain_writers.load_config
    strict_reads = []

    def track_read(name, **kwargs):
        if name == "user_profile" and kwargs.get("strict"):
            strict_reads.append(name)
        return read_profile(name, **kwargs)

    monkeypatch.setattr(work_domain_writers, "load_config", track_read)
    capture = NotesCapture.from_dict({
        "meeting_title": "Orchard planning 1:1",
        "notes_free_text": "Review orchard",
        "action_items": [{"title": "Update Orchard roadmap"}],
        "decisions": [{"summary": "Orchard checklist"}],
    })
    result = NotesWriter(tmp_path).write(capture)
    assert result.ok
    assert len(strict_reads) == 1
    assert "orchard" not in result.follow_up_package.lower()

    assert "Captured" in cmd_remember(
        "org-calendar: Orchard checklist", tmp_path, redact_keywords=["checklist"])
    assert len(strict_reads) == 2
    assert "[redacted] [redacted]" in (tmp_path / "work-org-calendar.md").read_text(encoding="utf-8")
    for name in ("work-open-items.md", "work-decisions.md", "work-notes.md", "work-performance.md"):
        text = (tmp_path / name).read_text(encoding="utf-8")
        assert "orchard" not in text.lower()
        assert "[REDACTED]" in text


def test_warm_start_refuses_before_creating_work_state(work_config_dir, tmp_path, capsys):
    (work_config_dir / "user_profile.yaml").write_text("privacy: {}\n", encoding="utf-8")
    with pytest.raises(ValueError, match=r"privacy\.redact_keywords"):
        run_warm_start(tmp_path, tmp_path)
    assert not (tmp_path / "state").exists()
    assert not capsys.readouterr().out


def test_markdown_bootstrap_refuses_before_changing_state(work_config_dir, tmp_path, capsys, monkeypatch):
    profile = work_config_dir / "user_profile.yaml"
    profile.write_text("privacy: {}\n", encoding="utf-8")
    state = tmp_path / "state" / "work"
    state.mkdir(parents=True)
    journeys = state / "work-project-journeys.md"
    journeys.write_text("# Project journeys\n", encoding="utf-8")
    archive = tmp_path / "archive.md"
    archive.write_text("| **2031-04** | Checklist | example.com | Ready |\n", encoding="utf-8")
    monkeypatch.setattr(work_bootstrap, "_REPO_ROOT", tmp_path)

    assert work_bootstrap.bootstrap_from_import(archive) != 0
    assert journeys.read_text(encoding="utf-8") == "# Project journeys\n"
    assert profile.read_text(encoding="utf-8") == "privacy: {}\n"
    output = capsys.readouterr()
    assert "privacy.redact_keywords" in output.err
    assert not output.out


def test_incident_writer_requires_policy_and_redacts_mapped_titles_and_teams(work_config_dir, tmp_path):
    profile = work_config_dir / "user_profile.yaml"
    profile.unlink()
    dest = tmp_path / "work-incidents.md"
    rows = {
        "GQ-050": {"rows": [{"ExampleTitle": "Orchard alert", "ExampleTeam": "Orchard team"}]},
        "GQ-052": {"rows": [{"ExampleTeam": "Orchard team", "total": 2}]},
    }
    with pytest.raises(ValueError, match=r"privacy\.redact_keywords"):
        write_incidents_state(rows, dest)
    assert not dest.exists()
    profile.write_text(
        "privacy: {redact_keywords: [orchard, a, ZX]}\n"
        "private_overrides:\n  work_incident_source:\n"
        "    columns: {title: ExampleTitle, team: [ExampleTeam]}\n", encoding="utf-8")
    write_incidents_state(rows, dest)
    text = dest.read_text(encoding="utf-8")
    assert "[REDACTED] alert" in text
    assert text.count("[REDACTED] team") == 2
    assert "orchard" not in text.lower()


def test_incident_writer_uses_case_insensitive_generic_columns_without_a_map(tmp_path):
    dest = tmp_path / "work-incidents.md"
    write_incidents_state({"GQ-050": {"rows": [{
        "INCIDENTid": 314, "Severity": 2, "tITLE": "Example alert", "Status": "Closed",
        "OWNER": "Example team", "createDATE": "2031-04-18", "ClosedAt": "2031-04-19",
    }]}}, dest)
    text = dest.read_text(encoding="utf-8")
    assert "| 314 | 2 | Example alert | — | Example team | — | — | Closed | 2031-04-18 | 2031-04-19 |" in text


@pytest.mark.parametrize("writer, name, expected", [
    (write_work_people, "work-people.md", ("[REDACTED] Example", "[REDACTED] role")),
    (write_work_sources, "work-sources.md", ("[REDACTED].xlsx", "[REDACTED] site")),
])
def test_warm_start_people_and_sources_require_policy_and_redact(
    work_config_dir, tmp_path, writer, name, expected,
):
    profile = work_config_dir / "user_profile.yaml"
    profile.unlink()
    agg = WarmStartAggregator()
    agg.people["example"] = PersonRecord("Orchard Example", meetings_together=2, inferred_role="Orchard role")
    agg.sources["example"] = SourceRecord("Orchard.xlsx", "", "xlsx", "", "2031/04-w3", "Orchard site")
    dest = tmp_path / name
    with pytest.raises(ValueError, match=r"privacy\.redact_keywords"):
        writer(agg, tmp_path)
    assert not dest.exists()
    profile.write_text("privacy: {redact_keywords: [orchard]}\n", encoding="utf-8")
    writer(agg, tmp_path)
    text = dest.read_text(encoding="utf-8")
    assert "orchard" not in text.lower()
    assert all(value in text for value in expected)


def test_bootstrap_org_calendar_requires_policy_and_redacts_free_text(work_config_dir, tmp_path, monkeypatch):
    profile = work_config_dir / "user_profile.yaml"
    profile.unlink()
    monkeypatch.setattr(work_bootstrap, "_REPO_ROOT", tmp_path)
    dest = tmp_path / "state/work/work-org-calendar.md"
    rows = ["review_cycle_submission:2031-04-18:Orchard notes"]
    with pytest.raises(ValueError, match=r"privacy\.redact_keywords"):
        work_bootstrap._write_org_calendar(rows)
    assert not dest.exists()
    profile.write_text("privacy: {redact_keywords: [orchard]}\n", encoding="utf-8")
    assert work_bootstrap._write_org_calendar(rows) == 1
    assert "| review_cycle_submission | 2031-04-18 | 14 | [REDACTED] notes | - |" in dest.read_text(encoding="utf-8")
