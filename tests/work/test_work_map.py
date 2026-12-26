"""The standard work map: any program, one structure, checked every few days."""
import re
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import ModuleType

import pytest

from work import bridge_files, live_sources, work_map

ROOT = Path(__file__).resolve().parents[2]
GUID = "00000000-0000-4000-8000-00000000000"


@pytest.fixture(autouse=True)
def question_link(monkeypatch, work_config_dir):
    import work

    (work_config_dir / "user_profile.yaml").write_text(
        "private_overrides:\n"
        "  work_live_ado_organization: example-org\n"
        "  work_live_ado_project: example-project\n", encoding="utf-8")
    addon = ModuleType("work.addon_question_link")
    addon.END = "END"

    def root(work):
        path = work / "question-link"
        for name in ("questions", "answers"):
            (path / name).mkdir(parents=True, exist_ok=True)
        return path

    def requests(work):
        return sorted((root(work) / "questions").glob("*.md"))

    def open_requests(work):
        return [path for path in requests(work) if not (root(work) / "answers" / path.name).exists()]

    def ask(questions, *, kind, work):
        waiting = [path for path in open_requests(work) if bridge_files._field(bridge_files._read(path), "kind") == kind]
        if waiting:
            return waiting[-1]
        path = root(work) / "questions" / f"{len(requests(work)) + 1:03d}.md"
        bridge_files._write(path, f"---\nid: {path.stem}\nkind: {kind}\n---\n" + "\n".join(questions) + "\n")
        return path

    addon._root, addon._requests, addon.open_requests, addon.ask = root, requests, open_requests, ask
    monkeypatch.setitem(sys.modules, addon.__name__, addon)
    monkeypatch.setattr(work, "addon_question_link", addon, raising=False)
    return addon


def _query(number, program="Alpha", **more):
    return {"id": f"q{number}", "program": program, "title": f"Query {number}", "engine": "saved_query",
            "query_id": f"{GUID}{number}", **more}


def _map(work, **more):
    data, _ = work_map.merge(work_map.load(work), {
        "programs": [{"name": "Alpha", "role": "own", "status": "active", "meetings": ["Alpha weekly"],
                      "workstreams": [{"id": "A1", "name": "WS01 Build speed", "owner": "Alex Example"}]}],
        "queries": [_query(1)], **more}, "test", "2026-01-01T00:00:00+00:00")
    work_map.save(data, work)
    return data


def _answer(work, yaml_text, kind="map_check", days=0):
    link = work_map._question_link()
    request = link.ask(["Still right?"], kind=kind, work=work)
    when = (datetime.now(timezone.utc) - timedelta(days=days)).isoformat()
    (link._root(work) / "answers" / request.name).write_text(
        f"---\nid: {request.stem}\nupdated: {when}\ndata_as_of: {when}\nsource: synthetic\n---\n```yaml\n{yaml_text}\n```\n"
        f"Notes.\n{link.END}\n", encoding="utf-8")
    return request


@pytest.fixture
def service(monkeypatch):
    """Azure DevOps with one late open item for each query; IDs in `broken` fail."""
    broken, asked = set(), []

    def call(url, token, body=None, **_):
        asked.append(url)
        if any(name in url for name in broken):
            raise RuntimeError("HTTP 404 gone")
        if "workitemsbatch" in url:
            return {"value": [{"id": i, "fields": {"System.Title": "a | b", "System.State": "Active", "System.ChangedDate": "2020-01-01",
                                                   "Microsoft.VSTS.Scheduling.TargetDate": "2020-01-01T00:00:00Z"}} for i in body["ids"]]}
        if "/v1/rest/query" in url:
            return {"Tables": [{"Columns": [{"ColumnName": "Value"}], "Rows": [[7]]}]}
        return {"workItems": [{"id": int(re.search(r"(\d)\?", url)[1])}]}

    monkeypatch.setattr(live_sources, "_call", call)
    return {"broken": broken, "asked": asked, "token": lambda resource: "t"}


def _refresh(work, service):
    return work_map.refresh(work, token=service["token"])


def test_context_points_to_configured_extra_detail_files(tmp_path, monkeypatch):
    _map(tmp_path)
    monkeypatch.setattr(work_map, "private_override", lambda key, default=None: ["extra/status.md"])
    assert "live-findings.md, extra/status.md" in work_map.context(tmp_path)


def test_a_new_program_from_the_question_link_reaches_every_command_without_code(tmp_path, service):
    _map(tmp_path)
    _answer(tmp_path, "confirmed: true\nprograms:\n  - {name: Beta, role: advise, status: active}\n"
                      f"queries:\n  - {{id: q2, program: Beta, title: Items, engine: saved_query, query_id: {GUID}2}}")
    note = _refresh(tmp_path, service)
    assert "added program Beta" in note and "2 of 2 queries worked" in note
    assert all("/example-org/example-project/" in url for url in service["asked"])
    text = work_map.context(tmp_path)
    assert "- Alpha (own, active): 1 workstreams; 1 open work items, 1 past target" in text
    assert "- Beta (advise, active); 1 open work items" in text and "⚠" not in text
    assert "## Beta" in (tmp_path / "live-sources.md").read_text(encoding="utf-8")
    assert "the program Beta" in live_sources.questions(tmp_path)
    assert work_map.for_title("Beta sync", tmp_path)


def test_the_question_link_is_asked_again_after_some_days_and_only_once(tmp_path, service):
    _map(tmp_path)
    assert "requested a check" in _refresh(tmp_path, service)
    assert "waiting for a check" in _refresh(tmp_path, service)
    fresh = tmp_path / "b"
    _map(fresh)
    _answer(fresh, "confirmed: true")
    note = _refresh(fresh, service)
    assert "still correct, no change" in note and "requested" not in note and "waiting" not in note
    data = work_map.load(fresh)
    assert data["version"] == 1
    data["confirmed_at"] = (datetime.now(timezone.utc) - timedelta(days=5)).isoformat()
    work_map.save(data, fresh)
    assert "requested a check" in _refresh(fresh, service)


def test_what_the_question_link_leaves_out_stays_and_what_ended_is_not_run(tmp_path, service):
    data = _map(tmp_path)
    data, notes = work_map.merge(data, {"programs": [{"name": "alpha", "workstreams": [
        {"id": "A1", "owner": "Sam Example"}, {"id": "A2", "name": "Tests"}]}]}, "x", "now")
    assert [s.get("owner") for s in data["programs"][0]["workstreams"]] == ["Sam Example", None]
    assert data["programs"][0]["role"] == "own" and notes == ["changed program Alpha"] and data["queries"]
    data, _ = work_map.merge(data, {"retired": {"programs": ["Alpha"]}}, "x", "now")
    assert data["queries"] == [] and work_map.programs(data) == [] and data["programs"][0]["status"] == "ended"
    assert data["version"] == 3 and len(data["history"]) == 3


def test_a_rename_keeps_one_program(tmp_path):
    data, _ = work_map.merge(_map(tmp_path), {"programs": [{"name": "Omega", "aliases": ["Alpha"]}]}, "x", "now")
    assert [p["name"] for p in data["programs"]] == ["Omega"] and data["programs"][0]["workstreams"]


def test_a_change_that_breaks_a_working_query_is_not_used(tmp_path, service):
    _map(tmp_path)
    _refresh(tmp_path, service)
    service["broken"].add(f"{GUID}9")
    (next((work_map._question_link()._root(tmp_path) / "questions").glob("*"))).unlink()
    _answer(tmp_path, f"queries:\n  - {{id: q1, query_id: {GUID}9}}")
    note = _refresh(tmp_path, service)
    assert "kept the old query q1" in note and "1 of 1 queries worked" in note
    assert work_map.load(tmp_path)["queries"][0]["query_id"] == f"{GUID}1"


@pytest.mark.parametrize("text", ["programs: [", "programs: soon", "note: hello", "programs:\n  - role: own", "retired: all"])
def test_an_unusable_answer_changes_nothing_and_is_asked_again(tmp_path, service, text):
    _map(tmp_path)
    _answer(tmp_path, text)
    note = _refresh(tmp_path, service)
    data = work_map.load(tmp_path)
    assert "could not be used" in note and "requested a check" in note and data["version"] == 1 and "confirmed_at" not in data
    link = work_map._question_link()
    assert "could not be used" in bridge_files._read(link.open_requests(tmp_path)[-1])


def test_a_failing_query_is_shown_and_reported_to_the_question_link(tmp_path, service):
    _map(tmp_path, m365=[])
    data, _ = work_map.merge(work_map.load(tmp_path), {"queries": [_query(2)]}, "x", "now")
    work_map.save(data, tmp_path)
    service["broken"].add(f"{GUID}2")
    _refresh(tmp_path, service)
    _refresh(tmp_path, service)
    assert "1 of 2 live queries fail" in work_map.context(tmp_path)
    assert any("q2 (HTTP 404 gone)" in q for q in work_map.check_questions(work_map.load(tmp_path)))


def test_when_everything_fails_the_earlier_results_stay(tmp_path, service):
    _map(tmp_path)
    _refresh(tmp_path, service)
    before = (tmp_path / "live-sources.md").read_bytes()
    service["broken"].add("wiql")
    assert "earlier results were kept" in _refresh(tmp_path, service)
    assert (tmp_path / "live-sources.md").read_bytes() == before


def test_a_damaged_map_is_an_error_and_is_not_overwritten(tmp_path, service):
    (tmp_path / "work-map.yaml").write_text("programs: {", encoding="utf-8")
    with pytest.raises(ValueError, match="damaged"):
        _refresh(tmp_path, service)
    assert (tmp_path / "work-map.yaml").read_text(encoding="utf-8") == "programs: {"


@pytest.mark.parametrize("query", [
    {"engine": "kql", "cluster": "https://example.com", "database": "d", "kql": "T"},
    {"engine": "kql", "cluster": "https://a.kusto.windows.net.example.com", "database": "d", "kql": "T"},
    {"engine": "kql", "cluster": "https://a.kusto.windows.net", "database": "d", "kql": "T\n.drop table T"},
    {"engine": "saved_query", "query_id": "../../x"},
    {"engine": "wiql", "organization": "x/../y", "wiql": "SELECT"},
    {"engine": "shell"},
])
def test_only_read_queries_on_known_services_run(service, query):
    result, = live_sources.fetch([query], token=service["token"])
    assert not result["ok"] and service["asked"] == []


def test_kusto_runs_read_only(monkeypatch):
    sent = []
    monkeypatch.setattr(live_sources, "_call", lambda url, token, body=None, **_: sent.append((url, body)) or {
        "Tables": [{"Columns": [{"ColumnName": "V"}], "Rows": [[1]]}]})
    result, = live_sources.fetch([{"engine": "kql", "cluster": "https://a.b.kusto.windows.net/", "database": "d", "kql": "T"}],
                                 token=lambda _: "t")
    assert result["ok"] and sent[0][0] == "https://a.b.kusto.windows.net/v1/rest/query"
    assert sent[0][1]["properties"]["Options"]["request_readonly"] is True


def test_meeting_context_comes_from_the_map(tmp_path, monkeypatch):
    from work import meetings

    _map(tmp_path)
    monkeypatch.setattr(meetings, "_WORK_STATE_DIR", tmp_path)
    assert any("owner Alex Example" in line for line in meetings._program_meeting_context("Build speed review"))
    assert meetings._program_meeting_context("Alpha weekly") and meetings._program_meeting_context("Alphabet") == []


def test_findings_are_saved_for_all_commands(tmp_path):
    live_sources.save_findings("## Alpha\n- 2030-01-02: the date moved to March (mail).", tmp_path)
    assert "date moved" in (tmp_path / "live-findings.md").read_text(encoding="utf-8")
    for text in ("short", "damaged \ufffd" * 10, "x" * 70_000):
        with pytest.raises(ValueError, match="summary|damaged"):
            live_sources.save_findings(text, tmp_path)


def test_every_work_command_shows_the_programs(tmp_path, capsys):
    import work_reader

    _map(tmp_path)
    for command in ("work", "pulse", "sprint", "context"):
        assert work_reader.main(["--command", command, "--state-dir", str(tmp_path)]) == 0
        assert capsys.readouterr().out.count("- Alpha (own, active)") == 1, command


def test_every_available_shortcut_uses_the_map():
    folder = ROOT / ".claude" / "commands"
    paths = [path for path in [folder / "work.md", *(folder / "work").glob("*.md")] if path.is_file()]
    if not folder.exists():
        assert paths == []
    assert all(path.is_file() for path in paths)
    for path in paths:
        if path.stem not in {"bootstrap", "sources-add"}:
            text = path.read_text(encoding="utf-8")
            assert "--command context" in text or "work-map.yaml" in text, path.name


def test_work_is_not_all_clear_while_program_items_are_late(tmp_path, service):
    assert work_map.attention(tmp_path) == ""
    _map(tmp_path)
    assert "no current program data" in work_map.attention(tmp_path)
    _refresh(tmp_path, service)
    assert "Alpha 1" in work_map.attention(tmp_path)


def test_the_owner_can_add_and_end_a_program(tmp_path, capsys):
    import work_reader

    _map(tmp_path)
    run = ["--state-dir", str(tmp_path), "--query", "Gamma"]
    assert work_reader.main(["--command", "program-add", "--context", "advise", *run]) == 0
    assert "requested its details" in capsys.readouterr().out and "- Gamma (advise, active)" in work_map.context(tmp_path)
    link = work_map._question_link()
    assert "Gamma" in bridge_files._read(link.open_requests(tmp_path)[-1])
    assert work_reader.main(["--command", "program-add", "--context", "advise", *run]) == 0
    assert "No change" in capsys.readouterr().out and len(link.open_requests(tmp_path)) == 1
    assert work_reader.main(["--command", "program-end", *run]) == 0
    assert "Gamma" not in work_map.context(tmp_path)
    with pytest.raises(ValueError, match="no program"):
        work_map.owner_change("Delta", end=True, work=tmp_path)


def test_reflection_status_says_it_can_be_saved_without_enrollment(tmp_path):
    from work import reflect

    assert "Can be saved now:** yes" in reflect.cmd_reflect_status(state_dir=tmp_path)


def test_missing_question_link_keeps_refresh_and_program_changes_working(tmp_path, service, monkeypatch):
    import work

    monkeypatch.delitem(sys.modules, "work.addon_question_link")
    monkeypatch.delattr(work, "addon_question_link")
    _map(tmp_path)
    assert "question link not installed" in _refresh(tmp_path, service)
    assert "1 of 1 queries worked" in _refresh(tmp_path, service)
    assert "question link not installed" in work_map.owner_change("Gamma", "advise", work=tmp_path)
    assert "- Gamma (advise, active)" in work_map.context(tmp_path)
