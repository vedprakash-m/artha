import pytest
import sys
from types import ModuleType

import work_loop
from work_loop import LoopMode, LoopResult, WorkLoop


_REQUIRED = ("calendar", "comms", "projects")


def _result(mode=LoopMode.REFRESH, errors=(), stages=(), degraded=(), domains=_REQUIRED, freshness=None):
    return LoopResult(mode=mode, run_id="synthetic", started_at="", errors=list(errors),
                      stages_completed=list(stages), degraded_providers=list(degraded),
                      domains_refreshed=list(domains), domain_freshness=freshness or {})


@pytest.mark.parametrize(("errors", "stages", "degraded", "expected"), [
    ([], ["fetch"], [], 0),
    (["fetch: failed"], ["fetch"], [], 1),
    (["process: failed"], ["fetch", "process"], [], 1),
    (["reason: failed"], ["fetch", "reason"], [], 1),
    (["finalize: failed"], ["fetch", "finalize"], [], 1),
    (["outlookctl_mail: timeout"], ["fetch"], ["outlookctl_mail"], 1),
])
def test_refresh_exit_names_failed_steps(monkeypatch, capsys, errors, stages, degraded, expected):
    monkeypatch.setattr(WorkLoop, "run", lambda self: _result(errors=errors, stages=stages, degraded=degraded))
    monkeypatch.setattr(work_loop, "_render_refresh_briefing", lambda *a: "briefing")
    assert work_loop.main(["--mode", "refresh"]) == expected
    captured = capsys.readouterr()
    assert ("stages: " + ", ".join(stages)) in captured.out
    assert all(error in captured.err for error in errors)


def test_quiet_cached_read_retains_existing_semantics(monkeypatch, capsys):
    monkeypatch.setattr(WorkLoop, "run", lambda self: _result(
        LoopMode.READ, ["cached: unavailable"], ["fetch"]))
    assert work_loop.main(["--mode", "read", "--quiet"]) == 0
    assert capsys.readouterr().out == ""


def test_degraded_only_names_failure_even_when_quiet(monkeypatch, capsys):
    monkeypatch.setattr(WorkLoop, "run", lambda self: _result(stages=["fetch"], degraded=["ado_workitems"]))
    assert work_loop.main(["--mode", "refresh", "--quiet"]) == 1
    assert "ado_workitems: failed" in capsys.readouterr().err
    monkeypatch.setattr(work_loop, "_render_refresh_briefing", lambda *a: "briefing")
    assert work_loop.main(["--mode", "refresh"]) == 1
    assert "ado_workitems: failed" in capsys.readouterr().err


@pytest.mark.parametrize(("provider", "errors", "warning"), [
    ("background_agent", ["background_agent: tracker failed: timeout"], "background agent (timeout)"),
    ("background_agent(synthetic)", ["background_agent(synthetic): timeout, process tree terminated"],
     "background agent (timeout)"),
    ("knowledge_hub", ["knowledge_hub: unavailable"], "knowledge hub (unavailable)"),
    ("knowledge_hub_mcp", [], "knowledge hub (failed)"),
])
@pytest.mark.parametrize("quiet", [False, True])
def test_optional_provider_degradation_is_named_and_nonfatal(
    monkeypatch, capsys, provider, errors, warning, quiet,
):
    result = _result(errors=errors, stages=["fetch"], degraded=[provider])
    monkeypatch.setattr(WorkLoop, "run", lambda self: result)
    monkeypatch.setattr(work_loop, "_render_refresh_briefing", lambda *a: "briefing")
    assert work_loop.main(["--mode", "refresh", *(["--quiet"] if quiet else [])]) == 0
    assert f"⚠ optional provider degraded: {warning}" in capsys.readouterr().err
    assert result.errors == errors
    assert result.degraded_providers == [provider]


@pytest.mark.parametrize(("domains", "freshness"), [
    (("calendar", "projects"), {}),
    (("calendar", "comms"), {}),
    (("comms", "projects"), {}),
    (_REQUIRED, {"calendar": 19}),
    (_REQUIRED, {"comms": None}),
])
def test_required_domain_missing_or_stale_keeps_background_agent_failure_nonzero(
    monkeypatch, capsys, domains, freshness,
):
    result = _result(errors=["background_agent: timeout"], degraded=["background_agent"], domains=domains, freshness=freshness)
    monkeypatch.setattr(WorkLoop, "run", lambda self: result)
    assert work_loop.main(["--mode", "refresh", "--quiet"]) == 1
    assert "optional provider degraded: background agent (timeout)" in capsys.readouterr().err


@pytest.mark.parametrize("fatal", [
    "background_agent writer not verified stopped; refresh aborted",
    "background_agent: process cleanup unverified",
    "background_agent modified work-projects.md; refresh aborted",
    "background_agent: refused while Work privacy is enrolled",
    "refused by the installation fence: synthetic",
    "refused by Work publication: synthetic",
    "ado_workitems: timeout",
])
def test_optional_provider_does_not_mask_fatal_errors(monkeypatch, capsys, fatal):
    result = _result(errors=["background_agent: timeout", fatal], degraded=["background_agent"])
    monkeypatch.setattr(WorkLoop, "run", lambda self: result)
    assert work_loop.main(["--mode", "refresh", "--quiet"]) == 1
    captured = capsys.readouterr().err
    assert fatal in captured
    assert "optional provider degraded: background agent (timeout)" in captured


def test_refresh_requires_same_run_required_domains_even_without_provider_errors(monkeypatch):
    monkeypatch.setattr(WorkLoop, "run", lambda self: _result(domains=["calendar", "projects"]))
    assert work_loop.main(["--mode", "refresh", "--quiet"]) == 1


def test_knowledge_hub_launch_failure_is_recorded_as_optional(monkeypatch):
    import sys
    from types import ModuleType

    knowledge_hub_manager = ModuleType("lib.addon_knowledge_hub")
    monkeypatch.setitem(sys.modules, knowledge_hub_manager.__name__, knowledge_hub_manager)
    def fail(**kwargs):
        raise RuntimeError("synthetic launch failure")
    knowledge_hub_manager.fire_async = fail
    loop = WorkLoop(mode=LoopMode.REFRESH)
    loop._fire_knowledge_hub_async()
    assert "knowledge_hub" in loop._result.degraded_providers
    assert loop._result.errors == ["knowledge_hub: synthetic launch failure"]


def test_unexpected_stage_failure_names_the_stage(monkeypatch):
    loop = WorkLoop(mode=LoopMode.REFRESH)
    def fail():
        raise RuntimeError("synthetic")
    monkeypatch.setattr(loop, "_stage_preflight", fail)
    monkeypatch.setattr(loop, "_stage_audit", lambda **kwargs: None)
    monkeypatch.setattr(loop, "_stage_learn_async", lambda: None)
    assert loop._run_fenced().errors == ["preflight: synthetic"]


def test_partial_refresh_keeps_successful_domain_data(monkeypatch, tmp_path):
    state = tmp_path / "state" / "work"
    state.mkdir(parents=True)
    monkeypatch.setattr(work_loop, "_WORK_STATE_DIR", state)
    loop = WorkLoop(mode=LoopMode.REFRESH)
    loop._result.degraded_providers.append("ado_workitems")
    loop._result.errors.append("ado_workitems: failed")
    loop._connector_data["email"] = [{
        "id": "1", "subject": "Synthetic work subject", "from": "sender@example.invalid",
        "received": "2031-04-01T10:00:00Z", "is_read": False, "importance": "normal",
        "folder": "Inbox", "needs_response": True, "ownership": "work", "source": "outlookctl_mail",
    }]
    loop._write_domain_files_from_connector_data()
    assert "Synthetic work subject" in (state / "work-comms.md").read_text(encoding="utf-8")
    assert "outlookctl_mail" in (state / "work-comms.md").read_text(encoding="utf-8")
    assert loop._result.domains_refreshed == ["comms"]
    assert not (state.parent / "comms.md").exists()
    assert not (tmp_path / "work-comms.md").exists()


def test_each_successful_domain_is_reported(monkeypatch, tmp_path):
    import work_domain_writers as writers
    monkeypatch.setattr(work_loop, "_WORK_STATE_DIR", tmp_path)
    for name in ("write_calendar_state", "write_boundary_state", "write_projects_state",
                 "write_incidents_state"):
        monkeypatch.setattr(writers, name, lambda *a: None)
    loop = WorkLoop(mode=LoopMode.REFRESH)
    monkeypatch.setattr(writers, "write_kusto_metrics_state", lambda *a: True)
    loop._connector_data = {"calendar": [], "ado": [], "kusto": {"synthetic": {}}}
    loop._write_domain_files_from_connector_data()
    assert loop._result.domains_refreshed == [
        "calendar", "boundary", "projects", "program-structure", "incidents",
    ]


def test_empty_successful_mail_is_a_fresh_comms_refresh(monkeypatch, tmp_path):
    import work_domain_writers as writers
    monkeypatch.setattr(work_loop, "_WORK_STATE_DIR", tmp_path)
    monkeypatch.setattr(writers, "write_comms_state", lambda *a: None)
    loop = WorkLoop(mode=LoopMode.REFRESH)
    loop._connector_data["email"] = []
    loop._write_domain_files_from_connector_data()
    assert loop._result.domains_refreshed == ["comms"]


def test_outlook_mail_is_selected_without_graph_and_reaches_writer(monkeypatch, tmp_path):
    import pipeline
    state = tmp_path / "state" / "work"
    state.mkdir(parents=True)
    monkeypatch.setattr(work_loop, "_WORK_STATE_DIR", state)
    monkeypatch.setattr(work_loop.platform, "system", lambda: "Windows")
    monkeypatch.setattr(WorkLoop, "_load_graph_auth", lambda self: {"access_token": "synthetic"})
    monkeypatch.setattr(WorkLoop, "_fire_knowledge_hub_async", lambda self: None)
    monkeypatch.setattr(WorkLoop, "_run_outlookctl", lambda self: None)
    monkeypatch.setattr(WorkLoop, "_run_graph_calendar", lambda self, auth: None)
    monkeypatch.setattr(WorkLoop, "_run_graph_email", lambda self, auth: pytest.fail("Graph mail selected"))
    binding = {"outlookctl_mail": {"ownership": "work", "operation": "fetch", "run_on": "windows",
               "enabled": True, "fetch": {"handler": "scripts/connectors/outlookctl_mail.py"}}}
    monkeypatch.setattr(pipeline, "load_connectors_config", lambda: {"connectors": binding})
    calls = []
    def fetch(name, cfg, **kwargs):
        calls.append((name, cfg, kwargs))
        return ['{"id":"1","subject":"Synthetic","source":"outlookctl_mail"}'], 0, None
    monkeypatch.setattr(pipeline, "fetch_work_single", fetch)
    loop = WorkLoop(mode=LoopMode.REFRESH)
    loop._result.providers.outlook = True
    loop._result.providers.graph = True
    loop._fetch_parallel()
    assert [item["source"] for item in loop._connector_data["email"]] == ["outlookctl_mail"]
    assert not loop._result.errors
    assert calls[0][0] == "outlookctl_mail" and "surface" not in calls[0][2]


@pytest.mark.parametrize("binding", [
    None, {}, {"ownership": "personal", "operation": "fetch", "run_on": "windows"},
    {"ownership": "work", "operation": "other", "run_on": "windows"},
    {"ownership": "work", "operation": "fetch", "run_on": "linux"},
    {"ownership": "work", "operation": "fetch"}, {"ownership": "work", "operation": "fetch",
    "run_on": "windows", "enabled": False},
])
def test_outlook_mail_refuses_invalid_binding(monkeypatch, binding):
    import pipeline
    monkeypatch.setattr(work_loop.platform, "system", lambda: "Windows")
    cfg = {"connectors": {"outlookctl_mail": binding}} if binding is not None else {}
    monkeypatch.setattr(pipeline, "load_connectors_config", lambda: cfg)
    monkeypatch.setattr(pipeline, "fetch_work_single", lambda *a, **k: pytest.fail("dispatch bypass"))
    with pytest.raises(RuntimeError, match="outlookctl_mail:"):
        WorkLoop()._run_outlookctl_mail()


def test_mail_binding_shapes_and_dispatch_failures(monkeypatch):
    import pipeline
    base = {"ownership": "work", "operation": "fetch", "run_on": "windows",
            "fetch": {"handler": "connectors.outlookctl_mail"}}
    monkeypatch.setattr(work_loop.platform, "system", lambda: "Windows")
    monkeypatch.setattr(pipeline, "load_connectors_config", lambda: {"connectors": []})
    assert WorkLoop._load_outlookctl_mail_binding()[1] is None
    monkeypatch.setattr(pipeline, "load_connectors_config", lambda: {"connectors": "invalid"})
    assert WorkLoop._load_outlookctl_mail_binding()[1] is None
    monkeypatch.setattr(pipeline, "load_connectors_config", lambda: {"connectors": {"outlookctl_mail": 1}})
    with pytest.raises(RuntimeError, match="invalid binding"):
        WorkLoop._load_outlookctl_mail_binding()
    def missing():
        raise SystemExit(2)
    monkeypatch.setattr(pipeline, "load_connectors_config", missing)
    assert WorkLoop._load_outlookctl_mail_binding() == ({}, None)
    for binding, reason in [
        ({**base, "fetch": {"handler": "connectors.other"}}, "unauthorized handler"),
        ({**base, "fetch": "invalid"}, "unauthorized handler"),
    ]:
        monkeypatch.setattr(pipeline, "load_connectors_config", lambda: {"connectors": {"outlookctl_mail": binding}})
        with pytest.raises(RuntimeError, match=reason):
            WorkLoop()._run_outlookctl_mail()
    monkeypatch.setattr(pipeline, "load_connectors_config", lambda: {
        "connectors": [{"name": "outlookctl_mail", **base}]})
    monkeypatch.setattr(pipeline, "fetch_work_single", lambda *a, **k: ([], 0, "synthetic"))
    with pytest.raises(RuntimeError, match="synthetic"):
        WorkLoop()._run_outlookctl_mail()
    monkeypatch.setattr(work_loop.platform, "system", lambda: "Linux")
    with pytest.raises(RuntimeError, match="unsupported host"):
        WorkLoop()._run_outlookctl_mail()


def test_invalid_mail_binding_is_reported_during_selection(monkeypatch):
    import pipeline
    monkeypatch.setattr(pipeline, "load_connectors_config",
                        lambda: {"connectors": {"outlookctl_mail": 1}})
    loop = WorkLoop(mode=LoopMode.REFRESH)
    loop._fetch_parallel()
    assert any("invalid binding" in error for error in loop._result.errors)


def test_background_agent_worker_tracks_success_and_failure(monkeypatch, tmp_path):
    tracker = tmp_path / "tracker.json"
    monkeypatch.setattr(work_loop, "_BACKGROUND_AGENT_TRACKER_FILE", tracker)
    class Thread:
        def __init__(self, target, **kwargs):
            self.target = target
        def start(self):
            self.target()
        def is_alive(self):
            return False
        def join(self, timeout):
            pass
    monkeypatch.setattr(work_loop.threading, "Thread", Thread)
    loop = WorkLoop(mode=LoopMode.REFRESH)
    loop._background_agent_attempted = True
    monkeypatch.setattr(loop, "_fetch_via_background_agent", lambda: None)
    loop._fire_background_agent_async()
    loop._settle_background_agent()
    assert not loop._result.errors
    def fail():
        raise RuntimeError("synthetic background_agent failure")
    monkeypatch.setattr(loop, "_fetch_via_background_agent", fail)
    loop._fire_background_agent_async()
    loop._settle_background_agent()
    assert "synthetic background_agent failure" in loop._result.errors[-1]


def test_background_agent_tracker_history_failure_is_propagated(monkeypatch, tmp_path):
    import json
    tracker = tmp_path / "tracker.json"
    tracker.write_text(json.dumps({"status": "error", "history": [{"error": "history failure"}]}))
    monkeypatch.setattr(work_loop, "_BACKGROUND_AGENT_TRACKER_FILE", tracker)
    loop = WorkLoop(mode=LoopMode.REFRESH)
    loop._background_agent_attempted = True
    loop._settle_background_agent()
    assert "history failure" in loop._result.errors[-1]


@pytest.mark.parametrize(("failure", "reason"), [
    ("exit", "exit 7"), ("timeout", "timeout"), ("missing", "CLI not found"), ("generic", "synthetic"),
    ("cleanup", "process cleanup unverified"),
])
def test_background_agent_process_failures_are_propagated(monkeypatch, tmp_path, background_policies, failure, reason):
    from lib.bounded_process import (
        BoundedProcessCleanupError, BoundedProcessResult, BoundedProcessTimeoutExpired,
    )
    monkeypatch.setattr(work_loop, "_REPO_ROOT", tmp_path)
    monkeypatch.setattr(work_loop, "_BACKGROUND_AGENT_COMMAND", ("sample-agent",))
    loop = WorkLoop(mode=LoopMode.REFRESH)
    loop._result.providers.background_agent_agent = "synthetic"
    monkeypatch.setattr(loop, "_load_ado_config", lambda: {})
    def run(command, **kwargs):
        if failure == "timeout":
            raise BoundedProcessTimeoutExpired(command, kwargs["timeout"], pid=1)
        if failure == "missing":
            raise FileNotFoundError("missing")
        if failure == "generic":
            raise ValueError("synthetic")
        if failure == "cleanup":
            raise BoundedProcessCleanupError("synthetic")
        return BoundedProcessResult(7, b"", b"", False, False)
    monkeypatch.setattr(work_loop, "run_bounded", run)
    with pytest.raises(RuntimeError, match=reason):
        loop._fetch_via_background_agent()
    assert loop._background_agent_writer_unverified is (failure == "cleanup")


@pytest.mark.parametrize(("host", "enabled", "run_on", "held"), [
    ("Windows", False, "windows", False), ("Linux", True, "windows", False),
    ("Windows", True, "windows", True),
])
def test_ineligible_outlook_keeps_graph_mail(monkeypatch, host, enabled, run_on, held):
    import pipeline
    binding = {"ownership": "work", "operation": "fetch", "run_on": run_on, "enabled": enabled,
               "held": held, "fetch": {"handler": "connectors.outlookctl_mail"}}
    monkeypatch.setattr(pipeline, "load_connectors_config", lambda: {"connectors": {"outlookctl_mail": binding}})
    monkeypatch.setattr(work_loop.platform, "system", lambda: host)
    monkeypatch.setattr(WorkLoop, "_load_graph_auth", lambda self: {"access_token": "synthetic"})
    monkeypatch.setattr(WorkLoop, "_run_graph_calendar", lambda self, auth: None)
    monkeypatch.setattr(WorkLoop, "_run_outlookctl", lambda self: None)
    monkeypatch.setattr(WorkLoop, "_run_outlookctl_mail", lambda self: pytest.fail("ineligible Outlook selected"))
    monkeypatch.setattr(WorkLoop, "_fire_knowledge_hub_async", lambda self: None)
    called = []
    monkeypatch.setattr(WorkLoop, "_run_graph_email", lambda self, auth: called.append(auth))
    loop = WorkLoop(mode=LoopMode.REFRESH)
    loop._result.providers.graph = True
    loop._result.providers.outlook = True
    loop._fetch_parallel()
    assert called == [{"access_token": "synthetic"}]
    assert not loop._result.errors


@pytest.mark.parametrize(("tracker", "expected"), [
    (None, "no confirmed success"),
    ({"status": "in_progress"}, "no confirmed success"),
    ({"status": "error", "last_error": "synthetic failure"}, "synthetic failure"),
    ({"status": "fail", "last_error": "synthetic failure"}, "synthetic failure"),
    ({"status": "ok"}, None),
    ({"status": "ok", "run_id": "previous-run"}, "no confirmed success"),
])
def test_background_agent_only_requires_confirmed_tracker_outcome(monkeypatch, tmp_path, tracker, expected):
    import json
    import pipeline
    state = tmp_path / "state" / "work"
    state.mkdir(parents=True)
    tracker_path = state / ".background_agent_tracker.json"
    monkeypatch.setattr(work_loop, "_BACKGROUND_AGENT_TRACKER_FILE", tracker_path)
    monkeypatch.setattr(work_loop, "_AUDIT_FILE", state / "work-audit.md")
    monkeypatch.setattr(pipeline, "load_connectors_config", lambda: {"connectors": {}})
    monkeypatch.setattr(work_loop.work_publication, "enrolled", lambda: False)
    def fire(self):
        if tracker is not None:
            tracker_path.write_text(json.dumps({"run_id": self._result.run_id, **tracker}))
            import os
            old = work_loop.time.time() - 10
            os.utime(tracker_path, (old, old))
    monkeypatch.setattr(WorkLoop, "_fire_background_agent_async", fire)
    loop = WorkLoop(mode=LoopMode.REFRESH)
    loop._result.providers.background_agent = True
    loop._fetch_parallel()
    if expected:
        assert any(expected in error for error in loop._result.errors)
        assert "background_agent" in loop._result.degraded_providers
    else:
        assert not loop._result.errors



def test_mail_deadline_is_reused_across_work_attempts(monkeypatch):
    import pipeline
    binding = {"ownership": "work", "operation": "fetch", "run_on": "windows", "enabled": True,
               "fetch": {"handler": "connectors.outlookctl_mail"}}
    monkeypatch.setattr(work_loop.platform, "system", lambda: "Windows")
    monkeypatch.setattr(pipeline, "load_connectors_config", lambda: {"connectors": {"outlookctl_mail": binding}})
    calls = []
    def fetch(name, cfg, **kwargs):
        calls.append(kwargs["deadline"])
        return [], 0, None
    monkeypatch.setattr(pipeline, "fetch_work_single", fetch)
    loop = WorkLoop(mode=LoopMode.REFRESH)
    loop._run_outlookctl_mail()
    loop._run_outlookctl_mail()
    assert calls[0] == calls[1]
    assert calls[0] > work_loop.time.monotonic()


def test_mail_deadline_allows_a_cold_outlook_and_is_bounded_configurable(monkeypatch):
    import pipeline
    base = {"ownership": "work", "operation": "fetch", "run_on": "windows", "enabled": True,
            "fetch": {"handler": "connectors.outlookctl_mail"}}
    monkeypatch.setattr(work_loop.platform, "system", lambda: "Windows")
    monkeypatch.setattr(work_loop.time, "monotonic", lambda: 100.0)
    calls = []
    monkeypatch.setattr(pipeline, "fetch_work_single", lambda name, cfg, **kwargs: calls.append(kwargs) or ([], 0, None))
    monkeypatch.setattr(pipeline, "load_connectors_config", lambda: {"connectors": {"outlookctl_mail": base}})
    WorkLoop(mode=LoopMode.REFRESH)._run_outlookctl_mail()
    assert calls[-1]["deadline"] == 210.0 and calls[-1]["timeout"] == 110
    base["timeout_seconds"] = 75
    WorkLoop(mode=LoopMode.REFRESH)._run_outlookctl_mail()
    assert calls[-1]["deadline"] == 175.0 and calls[-1]["timeout"] == 75
    base["timeout_seconds"] = 121
    with pytest.raises(RuntimeError, match="timeout_seconds"):
        WorkLoop(mode=LoopMode.REFRESH)._run_outlookctl_mail()


def test_ado_journey_accepts_date_only_utc_midnight_and_rejects_ambiguous_time(monkeypatch):
    import work_domain_writers as writers
    loop = WorkLoop(mode=LoopMode.REFRESH)
    monkeypatch.setattr(loop, "_load_schedule_config", lambda: {})
    monkeypatch.setattr(writers, "write_projects_state", lambda *args: None)
    appended = []
    monkeypatch.setattr(writers, "append_project_journey", lambda entry, path: appended.append(entry))
    loop._connector_data["ado"] = [{
        "state": "done", "priority": 1, "iteration_path": "synthetic", "title": "t",
        "changed_date": "2026-01-31", "source": "ado",
    }]
    loop._write_domain_files_from_connector_data()
    assert appended[0]["date"] == "2026-01"


def test_journey_uses_profile_zone_and_one_bad_row_does_not_fail_refresh(monkeypatch, capsys):
    import work_domain_writers as writers
    from lib import config_loader
    loop = WorkLoop(mode=LoopMode.REFRESH)
    monkeypatch.setattr(config_loader, "load_config",
                        lambda name, *a, **k: {"location": {"timezone": "Asia/Kolkata"}})
    monkeypatch.setattr(loop, "_load_schedule_config", lambda: {})
    monkeypatch.setattr(writers, "write_projects_state", lambda *args: None)
    appended = []
    monkeypatch.setattr(writers, "append_project_journey", lambda entry, path: appended.append(entry))
    row = {"state": "done", "priority": 1, "iteration_path": "synthetic", "source": "ado", "title": "t"}
    loop._connector_data["ado"] = [
        {**row, "id": "41", "changed_date_iso": None, "date_iso": "not a date"},
        {**row, "id": "42", "changed_date_iso": None, "date_iso": "2026-01-31T23:30:00"},
    ]
    loop._write_domain_files_from_connector_data()
    assert [entry["date"] for entry in appended] == ["2026-01"]
    assert loop._result.errors == []
    assert len(loop._result.warnings) == 1 and "work item 41" in loop._result.warnings[0]
    loop._result.domains_refreshed.extend(_REQUIRED)
    monkeypatch.setattr(WorkLoop, "run", lambda self: loop._result)
    monkeypatch.setattr(work_loop, "_render_refresh_briefing", lambda *a: "briefing")
    assert work_loop.main(["--mode", "refresh", "--quiet"]) == 0
    assert "work item 41" in capsys.readouterr().err


def test_closed_item_with_date_only_change_is_written(tmp_path):
    from datetime import datetime, timezone
    from work_domain_writers import write_projects_state
    path = tmp_path / "work-projects.md"
    today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    write_projects_state([{"id": "1", "title": "t", "state": "Closed", "changed_date": today}], {}, path)
    assert "completed_recent_count: 1" in path.read_text(encoding="utf-8")


@pytest.mark.parametrize(("frontmatter", "expected"), [
    ("---\nlast_updated: '2031-04-01T00:00:00Z'\n---\n", "work comms still shows data from 2031-04-01 00:00 UTC"),
    (None, "no earlier work comms data"),
])
def test_failed_work_mail_reports_the_age_of_work_comms(monkeypatch, tmp_path, frontmatter, expected):
    import pipeline
    if frontmatter:
        (tmp_path / "work-comms.md").write_text(frontmatter, encoding="utf-8")
    monkeypatch.setattr(work_loop, "_WORK_STATE_DIR", tmp_path)
    monkeypatch.setattr(work_loop.platform, "system", lambda: "Windows")
    monkeypatch.setattr(WorkLoop, "_load_outlookctl_mail_binding", staticmethod(lambda: ({}, {})))
    monkeypatch.setattr(pipeline, "outlookctl_mail_eligibility", lambda *a: ("", ""))
    monkeypatch.setattr(pipeline, "fetch_work_single",
                        lambda *a, **k: ([], 0, "outlookctl_mail: timeout"))
    with pytest.raises(RuntimeError) as error:
        WorkLoop(mode=LoopMode.REFRESH)._run_outlookctl_mail()
    assert str(error.value) == f"outlookctl_mail: timeout; work mail not refreshed, {expected}"


def _hung_refresh(monkeypatch, tmp_path, *, graph=(), ado=True, outlook=True, workiq=False, mail_fails=False):
    """A refresh with a hung Outlook, run through every stage that reads the omitted domains."""
    import pipeline
    from lib import outlook_probe
    (tmp_path / "work-comms.md").write_text("---\nlast_updated: '2031-04-01T00:00:00Z'\n---\n", encoding="utf-8")
    for name, value in (("_WORK_STATE_DIR", tmp_path), ("_SUMMARY_FILE", tmp_path / "work-summary.md"),
                        ("_METRICS_FILE", tmp_path / "work-metrics.json")):
        monkeypatch.setattr(work_loop, name, value)
    monkeypatch.setattr(work_loop.platform, "system", lambda: "Windows")
    monkeypatch.setattr(pipeline, "outlookctl_mail_eligibility", lambda *a: ("", ""))
    monkeypatch.setattr(WorkLoop, "_load_outlookctl_mail_binding", staticmethod(lambda: ({}, {})))
    probes = []
    monkeypatch.setattr(outlook_probe, "hung_outlook",
                        lambda: probes.append(1) or "Fix: restart Outlook, then refresh again.")
    for name in ("_run_outlookctl", "_run_outlookctl_mail"):
        monkeypatch.setattr(WorkLoop, name, lambda self: pytest.fail("Outlook queried"))

    def run_ado(self):
        if not ado:
            raise RuntimeError("synthetic ADO failure")
        self._connector_data["ado"] = []

    def run_calendar(self, auth):
        self._connector_data["calendar"] = []

    def run_email(self, auth):
        if mail_fails:
            raise RuntimeError("synthetic Graph mail failure")
        self._connector_data["email"] = []

    monkeypatch.setattr(WorkLoop, "_run_ado", run_ado)
    monkeypatch.setattr(WorkLoop, "_run_graph_calendar", run_calendar)
    monkeypatch.setattr(WorkLoop, "_run_graph_email", run_email)
    monkeypatch.setattr(WorkLoop, "_run_workiq", lambda self: None)
    monkeypatch.setattr(WorkLoop, "_load_graph_auth", lambda self: {"access_token": "t"} if graph else {})
    monkeypatch.setattr(WorkLoop, "_fire_knowledge_hub_async", lambda self: None)
    loop = WorkLoop(mode=LoopMode.REFRESH)
    providers = loop._result.providers
    providers.outlook, providers.ado, providers.workiq, providers.graph = outlook, True, workiq, bool(graph)
    loop._fetch_parallel()
    loop._stage_process()
    loop._stage_reason()
    loop._compute_domain_freshness()
    loop._write_bridge_pulse()
    assert probes == [1]
    return loop._result


def test_hung_outlook_alone_is_partial_success_with_dated_cache(monkeypatch, tmp_path):
    result = _hung_refresh(monkeypatch, tmp_path)
    assert result.errors == [] and work_loop._refresh_exit_code(result) == 3
    [line] = result.warnings
    assert "Fix: restart Outlook" in line and "\n" not in line
    assert "no earlier calendar data, mail from 2031-04-01 00:00 UTC" in line


@pytest.mark.parametrize("failure", [
    {"ado": False},
    {"graph": True, "mail_fails": True},
    {"outlook": False},  # calendar is missing for its own reason: Outlook only supplied mail
])
def test_independent_failure_beside_hung_outlook_is_a_failure(monkeypatch, tmp_path, failure):
    assert work_loop._refresh_exit_code(_hung_refresh(monkeypatch, tmp_path, **failure)) == 1


@pytest.mark.parametrize("workiq", [False, True])
def test_hung_outlook_falls_back_to_graph_and_reports_no_cache(monkeypatch, tmp_path, workiq):
    from lib import work_connector_router
    monkeypatch.setattr(work_connector_router, "route_connector",
                        lambda *a: SimpleNamespace(primary="workiq", fallback=None))
    result = _hung_refresh(monkeypatch, tmp_path, graph=True, workiq=workiq)
    assert {"calendar", "comms"} <= set(result.domains_refreshed)
    assert work_loop._refresh_exit_code(result) == 0
    assert "cached" not in result.warnings[0] and "other sources" in result.warnings[0]


@pytest.mark.parametrize(("work_map_fails", "failed_query", "expected"), [
    (False, False, 3), (True, False, 1), (False, True, 3)])
def test_failed_work_map_is_not_partial_success(monkeypatch, capsys, tmp_path,
                                                work_map_fails, failed_query, expected):
    from work import work_map
    link = ModuleType("work.addon_question_link")
    link.refresh = lambda state: ""
    monkeypatch.setitem(sys.modules, link.__name__, link)
    result = _hung_refresh(monkeypatch, tmp_path)

    def refresh(state):
        if work_map_fails:
            raise RuntimeError("synthetic")
        return ""

    monkeypatch.setattr(work_map, "refresh", refresh)
    monkeypatch.setattr(work_map, "failing", lambda data: ["q1"] if failed_query else [])
    monkeypatch.setattr(WorkLoop, "run", lambda self: result)
    monkeypatch.setattr(work_loop, "_render_refresh_briefing", lambda *a: "briefing")
    assert work_loop.main(["--mode", "refresh", "--state-dir", str(tmp_path), "--quiet"]) == expected
    assert capsys.readouterr().err.count("health check") == 1


def _rows(*overrides):
    row = {"title": "Good item", "state": "Active", "priority": 1, "source": "ado",
           "iteration_path": "synthetic"}
    return [{**row, "id": str(index), **change} for index, change in enumerate(overrides, 1)]


def _write_rows(monkeypatch, tmp_path, rows):
    monkeypatch.setattr(work_loop, "_WORK_STATE_DIR", tmp_path)
    loop = WorkLoop(mode=LoopMode.REFRESH)
    loop._connector_data["ado"] = rows
    loop._write_domain_files_from_connector_data()
    return loop._result


def test_malformed_rows_are_named_and_skipped(monkeypatch, tmp_path):
    rows = _rows({}, {"priority": "high", "title": "Bad priority"}, {"title": "  "},
                 {"state": "Done", "priority": "P1", "title": "Bad closed", "changed_date": "2026-12-01"})
    result = _write_rows(monkeypatch, tmp_path, rows)
    assert result.errors == [] and "projects" in result.domains_refreshed
    assert [note.split("work item ")[1].split()[0] for note in result.warnings] == ["2", "3", "4"]
    text = (tmp_path / "work-projects.md").read_text(encoding="utf-8")
    assert "Good item" in text and "Bad priority" not in text and "active_count: 1" in text


@pytest.mark.parametrize(("slow", "ado", "expected"), [
    (["mail"], True, 3), (["calendar"], True, 3), (["mail", "calendar"], True, 3), (["mail"], False, 1)])
def test_outlook_query_timeout_alone_is_partial_success(monkeypatch, tmp_path, slow, ado, expected):
    import pipeline
    from lib import outlook_probe

    monkeypatch.setattr(work_loop, "_WORK_STATE_DIR", tmp_path)
    monkeypatch.setattr(work_loop, "_SUMMARY_FILE", tmp_path / "work-summary.md")
    monkeypatch.setattr(work_loop.platform, "system", lambda: "Windows")
    monkeypatch.setattr(pipeline, "outlookctl_mail_eligibility", lambda *a: ("", ""))
    monkeypatch.setattr(pipeline, "load_connectors_config", lambda: {"connectors": {}})
    monkeypatch.setattr(WorkLoop, "_load_outlookctl_mail_binding", staticmethod(lambda: ({}, {})))
    monkeypatch.setattr(outlook_probe, "hung_outlook", lambda: None)
    errors = {"outlookctl_mail": "outlookctl_mail: timeout",
              "outlookctl_bridge": "Command '['outlookctl']' timed out after 60 seconds"}
    timed_out = {{"mail": "outlookctl_mail", "calendar": "outlookctl_bridge"}[name] for name in slow}
    monkeypatch.setattr(pipeline, "fetch_work_single",
                        lambda name, *a, **k: ([], 0, errors[name] if name in timed_out else None))

    def run_ado(self):
        if not ado:
            raise RuntimeError("synthetic ADO failure")
        self._connector_data["ado"] = []

    monkeypatch.setattr(WorkLoop, "_run_ado", run_ado)
    monkeypatch.setattr(WorkLoop, "_fire_knowledge_hub_async", lambda self: None)
    loop = WorkLoop(mode=LoopMode.REFRESH)
    loop._result.providers.outlook = loop._result.providers.ado = True
    loop._fetch_parallel()
    loop._stage_process()
    loop._stage_reason()
    loop._compute_domain_freshness()
    loop._write_bridge_pulse()
    assert work_loop._refresh_exit_code(loop._result) == expected


@pytest.mark.parametrize("quiet", [["--quiet"], []])
@pytest.mark.parametrize(("raises", "failed", "expected"), [(True, [], 1), (False, ["q1", "q2"], 1), (False, ["q1"], 0)])
def test_whole_work_map_failure_fails_and_one_query_only_warns(monkeypatch, capsys, tmp_path, quiet, raises,
                                                                  failed, expected):
    from work import work_map
    link = ModuleType("work.addon_question_link")
    link.refresh = lambda state: ""
    monkeypatch.setitem(sys.modules, link.__name__, link)

    def refresh(state):
        if raises:
            raise RuntimeError("synthetic")
        return ""

    monkeypatch.setattr(work_map, "refresh", refresh)
    monkeypatch.setattr(work_map, "failing", lambda data: failed)
    monkeypatch.setattr(work_map, "load", lambda state: {"queries": [{"id": "q1"}, {"id": "q2"}], "programs": [], "m365": []})
    monkeypatch.setattr(WorkLoop, "run", lambda self: _result())
    monkeypatch.setattr(work_loop, "_render_refresh_briefing", lambda *a: "briefing")
    assert work_loop.main(["--mode", "refresh", "--state-dir", str(tmp_path), *quiet]) == expected
    assert "Work map" in capsys.readouterr().err


@pytest.mark.parametrize("change", [
    {"priority": "\u00b2"}, {"priority": False}, {"priority": 1.5}, {"state": False},
    {"title": False}, {"changed_date": 5},
])
def test_odd_row_values_are_rejected_by_item_id(monkeypatch, tmp_path, change):
    result = _write_rows(monkeypatch, tmp_path, _rows({}, change))
    assert result.errors == []
    assert [note for note in result.warnings if "work item 2 " in note]
    assert "active_count: 1" in (tmp_path / "work-projects.md").read_text(encoding="utf-8")


def test_priority_text_is_normalized_to_a_number():
    from work_domain_writers import check_work_items
    rows, skipped = check_work_items(_rows({"priority": " 3 "}, {"priority": ""}))
    assert skipped == [] and rows[0]["priority"] == 3 and "priority" not in rows[1]


def test_every_row_malformed_keeps_the_previous_projects_file(monkeypatch, tmp_path):
    (tmp_path / "work-projects.md").write_text("previous", encoding="utf-8")
    result = _write_rows(monkeypatch, tmp_path, _rows({"title": ""}, {"priority": []}))
    assert any("domain_writers" in error for error in result.errors)
    assert (tmp_path / "work-projects.md").read_text(encoding="utf-8") == "previous"


def test_publication_failure_stays_fatal(monkeypatch, tmp_path):
    import work_domain_writers as writers

    def refuse(*args):
        raise RuntimeError("synthetic refusal")

    monkeypatch.setattr(writers, "_atomic_write", refuse)
    result = _write_rows(monkeypatch, tmp_path, _rows({}))
    assert "domain_writers: synthetic refusal" in result.errors


def test_all_down_refresh_with_valid_cache_is_nonzero(monkeypatch, tmp_path):
    import pipeline
    state = tmp_path / "state" / "work"
    state.mkdir(parents=True)
    summary = state / "work-summary.md"
    summary.write_text("---\nlast_updated: '2099-01-01T00:00:00Z'\n---\nsynthetic\n")
    monkeypatch.setattr(work_loop, "_WORK_STATE_DIR", state)
    monkeypatch.setattr(work_loop, "_SUMMARY_FILE", summary)
    monkeypatch.setattr(work_loop, "_AUDIT_FILE", state / "work-audit.md")
    monkeypatch.setattr(pipeline, "load_connectors_config", lambda: {"connectors": {}})
    loop = WorkLoop(mode=LoopMode.REFRESH)
    loop._fetch_parallel()
    assert any("all providers down" in error for error in loop._result.errors)
    assert loop._result.degraded_providers
    monkeypatch.setattr(WorkLoop, "run", lambda self: loop._result)
    assert work_loop.main(["--mode", "refresh", "--quiet"]) == 1
    assert "synthetic" in summary.read_text()


def test_teams_provenance_is_workiq(tmp_path):
    from work_domain_writers import write_comms_state
    path = tmp_path / "work-comms.md"
    write_comms_state([], [{"id": "1", "sender": "sender@example.invalid", "needs_action": True}], path)
    assert "workiq" in path.read_text(encoding="utf-8")
