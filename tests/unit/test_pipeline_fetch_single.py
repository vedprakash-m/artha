"""Unit tests for pipeline.fetch_single() — WS-1C."""
from __future__ import annotations

from datetime import datetime, timezone, timedelta
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest
import yaml

# Ensure scripts/ is importable (conftest also sets ARTHA_NO_REEXEC before this)
_SCRIPTS = Path(__file__).resolve().parent.parent.parent / "scripts"


@pytest.fixture(autouse=True)
def _synthetic_registry(monkeypatch, tmp_path):
    import pipeline

    monkeypatch.setattr(pipeline, "_CONNECTORS_YAML", tmp_path / "connectors.yaml")


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _cfg_with(connector_name: str, handler: str = "connectors.google_email", **extra) -> dict:
    """Build a minimal connectors config that contains one connector."""
    import pipeline
    cfg = {
        "connectors": {
            connector_name: {
                "enabled": True,
                "ownership": "work" if connector_name in {
                    "outlook_email",
                    "outlook_calendar",
                    "outlookctl_bridge",
                    "workiq_bridge",
                    "ado_workitems",
                } else "personal",
                "operation": "fetch",
                "fetch": {"handler": handler, **extra},
                "retry": {"max_attempts": 1, "base_delay_seconds": 0.0},
            }
        }
    }
    pipeline._CONNECTORS_YAML.write_text(yaml.safe_dump(cfg), encoding="utf-8")
    return cfg


def test_t2_plain_pipeline_fetch_has_no_catchup_effects(tmp_path, monkeypatch, capsys):
    import pipeline
    import checkpoint
    from lib import connector_coverage

    monkeypatch.setenv("ARTHA_LOCAL_DIR", str(tmp_path / "local"))
    _cfg_with("outlook_email_personal", handler="connectors.msgraph_email")
    monkeypatch.setattr(pipeline, "fetch_single", lambda *a, **k: (['{"source":"synthetic"}'], 0.1, None))
    def forbidden(*args, **kwargs):
        raise AssertionError("plain fetch attempted a Catch-up effect")
    monkeypatch.setattr(checkpoint, "begin_pipeline_progress", forbidden)
    monkeypatch.setattr(connector_coverage.CoverageStore, "record", forbidden)
    monkeypatch.setattr(pipeline, "_prepare_actions_from_snapshot", forbidden)
    monkeypatch.setattr(pipeline, "_write_platform_skip_sentinel", forbidden)
    assert pipeline._main(["--source", "outlook_email_personal"]) == 0
    assert '{"source":"synthetic"}' in capsys.readouterr().out
    assert not (tmp_path / "local" / "pipeline-checkpoint.json").exists()
    assert not (tmp_path / "local" / "connector_coverage.json").exists()


def test_collect_freezes_end_and_per_connector_start(tmp_path, monkeypatch):
    import pipeline
    from lib import connector_coverage

    end = "2026-12-22T20:00:00Z"
    run = {"run_id": "synthetic", "fetch_end_utc": end, "run_dir": str(tmp_path / "run"),
           "local_date": "2026-12-22", "timezone": "Africa/Nairobi"}
    cfg = _cfg_with("outlook_email_personal", handler="connectors.msgraph_email")
    monkeypatch.setattr(pipeline, "load_connectors_config", lambda: cfg)
    monkeypatch.setattr(connector_coverage, "shared_history", lambda: [
        {"status": "completed", "fetched_through": {"outlook_email_personal": "2026-12-18T00:00:00Z"}},
    ])
    calls = {}
    def collect(cfg, since, sources, exclusions, output, verbose, deadline, **kwargs):
        calls.update(kwargs)
        kwargs["collection_result"]["results"] = {"outlook_email_personal": {
            "status": "complete", "held": 0, "error": None, "since": kwargs["fetch_positions"]["outlook_email_personal"],
        }}
        return 0
    monkeypatch.setattr(pipeline, "_plain_collect", collect)
    result = pipeline.collect(run)
    assert calls["fetch_positions"] == {"outlook_email_personal": "2026-12-18T00:00:00Z"}
    assert calls["fetch_end"] == end
    assert result["evidence_path"] == str(tmp_path / "run" / "evidence.jsonl")
    assert result["results"]["outlook_email_personal"]["status"] == "complete"
    assert result["blind"] == []


def test_collect_records_the_gmail_run_and_window_first(tmp_path, monkeypatch):
    import pipeline
    from connectors import google_email
    from lib import connector_coverage

    monkeypatch.setenv("ARTHA_LOCAL_DIR", str(tmp_path / "local"))
    store = connector_coverage.CoverageStore()
    store.path.parent.mkdir(parents=True, exist_ok=True)
    assert store.publish_current_run_id("20261218_older", 2, expected_claim=None)
    import checkpoint
    monkeypatch.setattr(checkpoint, "_read_pipeline_record",
                        lambda _path: {"schema": 2, "run_id": "20261223-1548-ed58"})  # the open Catch-up
    cfg = _cfg_with("gmail", account_ref="owner@example.invalid", account_scope="personal", collection="mailbox",
                    subjects=["owner"], query="", admission={
                        "allowed_sender_domains": ["example.invalid"], "work_label_ids": [],
                        "work_recipient_domains": [], "unknown_metadata": "hold",
                        "owner_recipients": ["owner@example.invalid"]})
    monkeypatch.setattr(pipeline, "load_connectors_config", lambda: cfg)
    monkeypatch.setattr(connector_coverage, "shared_history", lambda: [])
    seen = {}

    def collect(*args, **kwargs):
        query = google_email._listing_query(kwargs["fetch_positions"]["gmail"])
        google_email._worker_authority("messages.list", {"userId": "me", "q": query})
        seen["query"], seen["claim"] = query, connector_coverage.CoverageStore().current_run_claim()
        return 0
    monkeypatch.setattr(pipeline, "_plain_collect", collect)
    pipeline.collect({"run_id": "20261223-1548-ed58", "fetch_end_utc": "2026-12-23T20:00:00Z",
                      "run_dir": str(tmp_path / "run")})
    assert seen["claim"] == ("20261223-1548-ed58", 1)
    assert "after:" in seen["query"] and "before:" in seen["query"]
    fetch = pipeline._current_connector_binding({}, "gmail")["fetch"]
    with pytest.raises(PermissionError, match="run changed"):  # a slower, older run cannot replace this window
        google_email.publish_run_plan(fetch, "2026-01-01T00:00:00Z", "2026-01-02T00:00:00Z",
                                      expected_claim=("20261218_older", 2))
    refusal = google_email._listing_failure_category(PermissionError("Gmail connector authority unavailable"))
    assert "not by Google" in refusal


def test_held_mail_and_shortened_news_are_not_failures():
    from lib.connector_coverage import _position_complete
    import planning_signals
    import pipeline

    mail = pipeline._collection_status(
        "gmail", "gmail degraded (gmail incomplete (164 held: recipient not owner; 44 privacy-rejected))")
    assert mail["status"] == "complete_with_held" and mail["held"] == 208 and _position_complete("gmail", mail)
    broken = pipeline._collection_status("gmail", "gmail degraded (gmail failed (3 held; 2 failed; full_http_500))")
    assert broken["status"] == "failed" and not _position_complete("gmail", broken)
    more = pipeline._collection_status("gmail", "gmail degraded (gmail incomplete (3 held; remaining pages=True))")
    assert not _position_complete("gmail", more)
    news = pipeline._collection_status("rss_feed", "rss_feed degraded (rss:a truncated (max_results reached: 7))")
    assert news["status"] == "complete" and _position_complete("rss_feed", news)
    down = pipeline._collection_status("rss_feed", "rss_feed degraded (rss:a truncated (x); rss:b failed (HTTP 502))")
    assert not _position_complete("rss_feed", down)
    text = planning_signals.compose({}, "Body", [], {"gmail": {
        **mail, "held_senders": [{"domain": "shop.invalid", "why": "sender not approved", "count": 9}]}}, [])
    assert "Coverage: gmail read, 208 held by your mail rules" in text and "- shop.invalid: 9 (sender not approved)" in text


def test_rss_collection_parses_any_scope_tag_and_repeated_limits():
    import pipeline
    text = ("rss_feed degraded (rss:News (US) truncated (max_results reached: 2); "
            "rss:a;b truncated (max_results reached: 1); rss:a; b truncated (max_results reached: 1); "
            "rss:third truncated (max_results reached: 3))")
    assert pipeline._collection_status("rss_feed", text) == {
        "status": "complete", "held": 0, "error": None, "note": "newest items only",
    }


@pytest.mark.parametrize(("text", "status"), [
    ("auth error: synthetic", "failed"),
    ("binding changed", "failed"),
    ("synthetic exception", "failed"),
    ("collection deadline exhausted", "capped"),
    ("rss_feed unavailable (rss:a failed (HTTP 502))", "failed"),
    ("rss_feed degraded (rss:a truncated (max_results reached: 1)): extra", "capped"),
])
def test_rss_non_degraded_errors_keep_base_result(text, status):
    import pipeline
    assert pipeline._collection_status("rss_feed", text) == {"status": status, "held": 0, "error": text}


def _rss_collection_config(feeds, cap=1):
    cfg = _cfg_with("rss_feed", handler="connectors.rss_feed", feeds=feeds, max_results=cap)
    cfg["connectors"]["rss_feed"]["auth"] = {"method": "none"}
    return cfg


def _rss_collection_feed(tag):
    return {"tag": tag, "url": f"https://{tag}.example.invalid/feed"}


def _rss_collection_xml(*items):
    return '<rss version="2.0"><channel><title>Synthetic</title>' + "".join(items) + "</channel></rss>"


def _rss_collection_item(ident, date="2026-12-23"):
    dates = {
        "2026-12-23": "Wed, 23 Dec 2026 06:00:00 GMT",
        "2026-12-22": "Tue, 22 Dec 2026 06:00:00 GMT",
        "2026-12-21": "Mon, 21 Dec 2026 06:00:00 GMT",
    }
    return (f"<item><title>{ident}</title><guid>{ident}</guid>"
            + (f"<pubDate>{dates.get(date, date)}</pubDate>" if date else "") + "</item>")


@pytest.mark.parametrize(("case", "expected_status", "expected_reason"), [
    ("limit", "complete", "max_results reached: 1"),
    ("missing dates", "capped", "missing dates: 20"),
    ("invalid dates", "capped", "invalid dates: 1"),
    ("missing id", "capped", "record validation failed: missing id: 1"),
    ("deadline", "capped", "collection deadline exhausted"),
    ("limit plus missing dates", "capped", "missing dates: 1"),
    ("limit plus failed", "failed", "fetch error: HTTPError 502"),
    ("unknown", "capped", "unrecognized scope detail"),
    ("repeated limit", "complete", "max_results reached: 1"),
])
def test_collect_rss_only_item_limits_advance_position(
    tmp_path, monkeypatch, capsys, case, expected_status, expected_reason,
):
    import pipeline
    from connectors import rss_feed
    from lib import connector_coverage

    old = "2026-12-20T00:00:00Z"
    end = "2026-12-24T00:00:00Z"
    history = [{"status": "completed", "fetched_through": {"rss_feed": old}}]
    monkeypatch.setattr(connector_coverage, "shared_history", lambda: history)
    monkeypatch.setattr(pipeline.pipeline_exit, "finalize", lambda: None)
    feeds = [_rss_collection_feed("a")]
    if case in {"limit plus failed", "repeated limit"}:
        feeds.append(_rss_collection_feed("b"))
    cfg = _rss_collection_config(feeds)
    monkeypatch.setattr(pipeline, "load_connectors_config", lambda: cfg)
    cap = 2 if case == "repeated limit" else 1
    cfg["connectors"]["rss_feed"]["fetch"]["max_results"] = cap
    monkeypatch.setattr(rss_feed.time, "sleep", lambda _: None)

    def fetch(url, timeout):
        if "b.example" in url:
            if case == "limit plus failed":
                import urllib.error
                raise urllib.error.HTTPError(url, 502, "synthetic private text", {}, None)
            return _rss_collection_xml(_rss_collection_item("b1"), _rss_collection_item("b2"))
        if case in {"deadline", "unknown"}:
            from lib.connector_coverage import report_scope
            reason = "collection deadline exhausted" if case == "deadline" else "unrecognized scope detail"
            report_scope("rss:a", "truncated", reason=reason)
            return _rss_collection_xml()
        if case == "missing dates":
            return _rss_collection_xml(*(_rss_collection_item(str(n), "") for n in range(20)))
        if case == "invalid dates":
            return _rss_collection_xml(_rss_collection_item("invalid", "not-a-date"))
        if case == "missing id":
            return _rss_collection_xml(_rss_collection_item("", "2026-12-23"))
        if case == "limit plus missing dates":
            return _rss_collection_xml(_rss_collection_item("valid"), _rss_collection_item("overflow"),
                                       _rss_collection_item("undated", ""))
        if case == "limit plus failed":
            return _rss_collection_xml(_rss_collection_item("valid"), _rss_collection_item("overflow"))
        if case == "repeated limit":
            return _rss_collection_xml(_rss_collection_item("a1"), _rss_collection_item("a2"))
        return _rss_collection_xml(_rss_collection_item("valid"), _rss_collection_item("overflow"))

    monkeypatch.setattr(rss_feed, "_fetch_feed_text", fetch)
    result = pipeline.collect({"run_id": "synthetic", "fetch_end_utc": end,
                               "run_dir": str(tmp_path / "run")})
    status = result["results"]["rss_feed"]
    assert status["status"] == expected_status
    if expected_status == "complete":
        assert status["note"] == "newest items only" and status["error"] is None
        assert not result["blind"]
    else:
        assert expected_reason in status["error"]
        assert "note" not in status
        assert any("rss_feed" in item for item in result["blind"])
    if case == "limit plus missing dates":
        assert "max_results reached: 1" in status["error"] and "missing dates: 1" in status["error"]
    if case == "limit plus failed":
        assert "max_results reached: 1" in status["error"] and "rss:b failed" in status["error"]
    if case == "missing id":
        assert "1 record rejected" in status["error"]
    assert connector_coverage.positions_after(history, result["results"], end)["rss_feed"] == (
        end if expected_status == "complete" else old
    )
    assert "synthetic private text" not in capsys.readouterr().err


def test_collect_rss_held_window_repeats_newest_and_does_not_name_oldest(tmp_path, monkeypatch):
    import json
    import pipeline
    from connectors import rss_feed
    from lib import connector_coverage

    old = "2026-12-20T00:00:00Z"
    end = "2026-12-24T00:00:00Z"
    history = [{"status": "completed", "fetched_through": {"rss_feed": old}}]
    monkeypatch.setattr(connector_coverage, "shared_history", lambda: history)
    monkeypatch.setattr(pipeline.pipeline_exit, "finalize", lambda: None)
    cfg = _rss_collection_config([_rss_collection_feed("a")], cap=2)
    monkeypatch.setattr(pipeline, "load_connectors_config", lambda: cfg)
    monkeypatch.setattr(rss_feed, "_fetch_feed_text", lambda url, timeout: _rss_collection_xml(
        _rss_collection_item("newest", "2026-12-23"), _rss_collection_item("middle", "2026-12-22"),
        _rss_collection_item("oldest", "2026-12-21"), _rss_collection_item("undated", ""),
    ))
    for n in range(2):
        result = pipeline.collect({"run_id": f"synthetic-{n}", "fetch_end_utc": end,
                                   "run_dir": str(tmp_path / f"run-{n}")})
        records = [json.loads(line) for line in Path(result["evidence_path"]).read_text().splitlines()]
        assert [record["id"] for record in records] == ["newest", "middle"]
        assert "oldest" not in [record["id"] for record in records]
        status = result["results"]["rss_feed"]
        assert status["status"] == "capped"
        assert "missing dates: 1" in status["error"] and "max_results reached: 1" in status["error"]
        assert "oldest" not in status["error"] and "oldest" not in " ".join(result["blind"])
        assert connector_coverage.positions_after(history, result["results"], end)["rss_feed"] == old


# ---------------------------------------------------------------------------
# Tests
# ---------------------------------------------------------------------------

class TestFetchSingleUnknownConnector:
    """Connector name not present in config → returns error, no crash."""

    def test_unknown_connector_returns_error(self):
        import pipeline  # lazy import: conftest sets ARTHA_NO_REEXEC before tests run
        cfg = {"connectors": {}}

        lines, elapsed, error = pipeline.fetch_single("nonexistent", cfg)

        assert lines == []
        assert elapsed == 0.0
        assert error is not None
        assert "nonexistent" in error
        assert "not found" in error


class TestFetchSingleBlockedModule:
    """Handler path not on the security allowlist → ImportError surfaced as error tuple."""

    def test_blocked_module_returns_error_string(self):
        import pipeline
        cfg = _cfg_with("evil_conn", handler="connectors.evil_module")

        lines, elapsed, error = pipeline.fetch_single("evil_conn", cfg)

        assert lines == []
        assert error is not None
        assert "allowlist" in error or "evil_module" in error

    def test_reviewed_id_handler_mismatch_is_rejected_before_import(
        self, monkeypatch
    ):
        import pipeline

        cfg = _cfg_with("gmail", handler="connectors.workiq_bridge")
        load = MagicMock(side_effect=AssertionError("handler import reached"))
        auth = MagicMock(side_effect=AssertionError("authentication reached"))
        monkeypatch.setattr(pipeline, "_load_handler", load)
        monkeypatch.setattr(pipeline, "load_auth_context", auth)

        assert pipeline.fetch_single("gmail", cfg)[2] == "unauthorized"
        load.assert_not_called()
        auth.assert_not_called()

    def test_personal_fetch_denies_work_connector_before_import(
        self, monkeypatch
    ):
        import pipeline

        cfg = _cfg_with("workiq_bridge", handler="connectors.workiq_bridge")
        load = MagicMock(side_effect=AssertionError("handler import reached"))
        auth = MagicMock(side_effect=AssertionError("authentication reached"))
        monkeypatch.setattr(pipeline, "_load_handler", load)
        monkeypatch.setattr(pipeline, "load_auth_context", auth)

        assert pipeline.fetch_single("workiq_bridge", cfg)[2] == "work_isolated"
        load.assert_not_called()
        auth.assert_not_called()


class TestFetchSingleAuthCtx:
    """Provided auth_ctx is forwarded; load_auth_context is NOT called."""

    def test_provided_auth_ctx_bypasses_load(self):
        import pipeline
        cfg = _cfg_with(
            "outlook_calendar_personal", handler="connectors.msgraph_calendar"
        )
        fake_auth = {"access_token": "test-token"}

        mock_handler = MagicMock()
        mock_handler.fetch.return_value = iter([])

        with patch.object(pipeline, "_load_handler", return_value=mock_handler), \
             patch.object(pipeline, "load_auth_context") as mock_auth_load:
            lines, elapsed, error = pipeline.fetch_single(
                "outlook_calendar_personal", cfg, auth_ctx=fake_auth
            )

        mock_auth_load.assert_not_called()
        call_kwargs = mock_handler.fetch.call_args.kwargs
        assert call_kwargs["auth_context"] == fake_auth
        assert error is None


def test_work_display_missing_archive_is_visible_without_private_details(monkeypatch):
    import pipeline
    from catchup_core.work_cache import WorkCacheArchiveMissing
    from connectors import workiq_bridge

    def fail():
        raise WorkCacheArchiveMissing("synthetic private data")

    monkeypatch.setattr(workiq_bridge, "_load_cache", fail)
    cfg = _cfg_with("workiq_bridge", handler="connectors.workiq_bridge")
    lines, _, error = pipeline.fetch_single("workiq_bridge", cfg, auth_ctx={})

    assert lines == []
    assert error is not None
    assert error == "work_isolated"
    assert "synthetic private data" not in error


def test_s5_unknown_connector_scope_is_named(monkeypatch):
    import pipeline

    cfg = _cfg_with("synthetic", handler="connectors.google_email")
    cfg["connectors"]["synthetic"].pop("ownership")
    cfg["connectors"]["synthetic"].pop("operation")
    pipeline._CONNECTORS_YAML.write_text(yaml.safe_dump(cfg), encoding="utf-8")
    assert pipeline.fetch_single("synthetic", cfg)[2] == "synthetic: unsupported_scope"


def test_s5_registry_revocation_between_import_and_auth(monkeypatch):
    import pipeline

    cfg = _cfg_with("gmail", handler="connectors.google_email")

    def revoke(_identity):
        pipeline._CONNECTORS_YAML.unlink()
        return MagicMock()

    monkeypatch.setattr(pipeline, "_load_handler", revoke)
    auth = MagicMock(side_effect=AssertionError("authentication reached"))
    monkeypatch.setattr(pipeline, "load_auth_context", auth)
    assert pipeline.fetch_single("gmail", cfg)[2] == "connector 'gmail' binding changed"
    auth.assert_not_called()


def test_ado_fetch_explicit_work_surface_loads_auth_without_personal_access(monkeypatch):
    import pipeline

    cfg = _cfg_with("ado_workitems", handler="connectors.ado_workitems")
    entry = cfg["connectors"]["ado_workitems"]
    entry.pop("operation")
    entry["auth"] = {"method": "az_cli"}
    pipeline._CONNECTORS_YAML.write_text(yaml.safe_dump(cfg), encoding="utf-8")
    auth = MagicMock(return_value={"method": "az_cli", "access_token": "synthetic"})
    handler = MagicMock()
    handler.fetch.return_value = iter([{
        "id": "42", "source": "ado_workitems", "date_iso": "2026-03-01",
        "title": "Synthetic work item",
    }])
    load = MagicMock(return_value=handler)
    monkeypatch.setattr(pipeline, "_load_handler", load)
    monkeypatch.setattr(pipeline, "load_auth_context", auth)

    assert pipeline.fetch_single("ado_workitems", cfg)[2] == "work_isolated"
    load.assert_not_called()
    auth.assert_not_called()
    lines, _, error = pipeline.fetch_work_single("ado_workitems", cfg)

    assert error is None
    assert len(lines) == 1
    assert '"id": "42"' in lines[0]
    load.assert_called_once_with("connectors.ado_workitems")
    auth.assert_called_once_with({"name": "ado_workitems", **entry})
    assert handler.fetch.call_args.kwargs["auth_context"] == auth.return_value


def test_ado_fetch_work_surface_rechecks_binding_before_auth(monkeypatch):
    import pipeline

    cfg = _cfg_with("ado_workitems", handler="connectors.ado_workitems")

    def revoke(_identity):
        changed = yaml.safe_load(pipeline._CONNECTORS_YAML.read_text(encoding="utf-8"))
        changed["connectors"]["ado_workitems"]["enabled"] = False
        pipeline._CONNECTORS_YAML.write_text(yaml.safe_dump(changed), encoding="utf-8")
        return MagicMock()

    monkeypatch.setattr(pipeline, "_load_handler", revoke)
    auth = MagicMock(side_effect=AssertionError("authentication reached"))
    monkeypatch.setattr(pipeline, "load_auth_context", auth)

    assert pipeline.fetch_work_single("ado_workitems", cfg)[2] == (
        "connector 'ado_workitems' binding changed"
    )
    auth.assert_not_called()


@pytest.mark.parametrize("surface", ["work", "unknown", "", None])
def test_personal_fetch_refuses_nonpersonal_surface_before_import(monkeypatch, surface):
    import pipeline

    cfg = _cfg_with("gmail", handler="connectors.google_email")
    load = MagicMock(side_effect=AssertionError("handler import reached"))
    auth = MagicMock(side_effect=AssertionError("authentication reached"))
    monkeypatch.setattr(pipeline, "_load_handler", load)
    monkeypatch.setattr(pipeline, "load_auth_context", auth)

    assert pipeline.fetch_single("gmail", cfg, surface=surface)[2] == "personal_surface_required"
    load.assert_not_called()
    auth.assert_not_called()


@pytest.mark.parametrize("name,handler", [
    ("workiq_bridge", "connectors.workiq_bridge"),
    ("gmail", "connectors.google_email"),
])
def test_work_fetch_refuses_non_allowlisted_connectors(monkeypatch, name, handler):
    import pipeline

    cfg = _cfg_with(name, handler=handler)
    load = MagicMock(side_effect=AssertionError("handler import reached"))
    monkeypatch.setattr(pipeline, "_load_handler", load)
    assert pipeline.fetch_work_single(name, cfg)[2] == "work_connector_not_allowlisted"
    assert pipeline.fetch_work_single("ado_workitems", cfg, surface="personal")[2] == (
        "work_surface_required"
    )
    load.assert_not_called()


@pytest.mark.parametrize("name,handler", [
    ("outlookctl_bridge", "connectors.outlookctl_bridge"),
    ("outlook_calendar", "connectors.msgraph_calendar"),
    ("outlook_email", "connectors.msgraph_email"),
])
@pytest.mark.parametrize("ownership", [None, "work"])
def test_work_calendar_and_email_bindings_allow_known_work_ownership(
    monkeypatch, name, handler, ownership,
):
    import pipeline

    cfg = _cfg_with(name, handler=handler)
    entry = cfg["connectors"][name]
    entry.pop("operation")
    entry["run_on"] = "windows"
    if ownership is None:
        entry.pop("ownership")
    else:
        entry["ownership"] = ownership
    pipeline._CONNECTORS_YAML.write_text(yaml.safe_dump(cfg), encoding="utf-8")
    monkeypatch.setattr(pipeline.platform, "system", lambda: "Windows")
    adapter = MagicMock()
    adapter.fetch.return_value = iter([])
    load = MagicMock(return_value=adapter)
    auth = MagicMock(return_value={"access_token": "synthetic"})
    monkeypatch.setattr(pipeline, "_load_handler", load)
    monkeypatch.setattr(pipeline, "load_auth_context", auth)

    assert pipeline.fetch_single(name, cfg)[2] == "work_isolated"
    assert pipeline.fetch_single(name, cfg, surface="work")[2] == "personal_surface_required"
    load.assert_not_called()
    auth.assert_not_called()
    lines, _, error = pipeline.fetch_work_single(name, cfg)
    assert lines == [] and error is None
    load.assert_called_once_with(handler)
    assert adapter.fetch.call_args.kwargs["auth_context"] == auth.return_value


@pytest.mark.parametrize("name,handler", [
    ("outlookctl_bridge", "connectors.outlookctl_bridge"),
    ("outlook_calendar", "connectors.msgraph_calendar"),
    ("outlook_email", "connectors.msgraph_email"),
])
def test_work_calendar_and_email_refuse_wrong_ownership_handler_or_host(monkeypatch, name, handler):
    import pipeline

    cfg = _cfg_with(name, handler=handler)
    entry = cfg["connectors"][name]
    entry["run_on"] = "windows"
    entry["ownership"] = "personal"
    pipeline._CONNECTORS_YAML.write_text(yaml.safe_dump(cfg), encoding="utf-8")
    monkeypatch.setattr(pipeline.platform, "system", lambda: "Windows")
    load = MagicMock(side_effect=AssertionError("handler import reached"))
    monkeypatch.setattr(pipeline, "_load_handler", load)
    assert pipeline.fetch_work_single(name, cfg)[2] == f"{name}: ownership must be work"
    entry["ownership"] = "work"
    entry["fetch"]["handler"] = "connectors.google_email"
    pipeline._CONNECTORS_YAML.write_text(yaml.safe_dump(cfg), encoding="utf-8")
    assert pipeline.fetch_work_single(name, cfg)[2] == "unauthorized"
    entry["fetch"]["handler"] = handler
    pipeline._CONNECTORS_YAML.write_text(yaml.safe_dump(cfg), encoding="utf-8")
    monkeypatch.setattr(pipeline.platform, "system", lambda: "Linux")
    assert pipeline.fetch_work_single(name, cfg)[2] == "platform"
    load.assert_not_called()


@pytest.mark.parametrize("fields,reason", [
    ({"ownership": "personal"}, "ownership must be work"),
    ({"ownership": "work", "operation": "other"}, "operation must be fetch"),
    ({"ownership": "work", "fetch": {"handler": "connectors.google_email"}}, "unauthorized"),
])
def test_work_ado_requires_exact_binding_before_import(monkeypatch, fields, reason):
    import pipeline

    cfg = _cfg_with("ado_workitems", handler="connectors.ado_workitems")
    entry = cfg["connectors"]["ado_workitems"]
    entry.pop("ownership")
    entry.pop("operation")
    entry.update(fields)
    pipeline._CONNECTORS_YAML.write_text(yaml.safe_dump(cfg), encoding="utf-8")
    load = MagicMock(side_effect=AssertionError("handler import reached"))
    monkeypatch.setattr(pipeline, "_load_handler", load)
    assert reason in pipeline.fetch_work_single("ado_workitems", cfg)[2]
    load.assert_not_called()


@pytest.mark.parametrize("fields", [
    {"surface": "personal"},
    {"scope": "personal"},
    {"command_namespace": "personal"},
    {"ownership": "work", "surface": "personal"},
    {"surface": ["work"]},
])
def test_work_ado_rejects_conflicting_scope_declarations_before_import(monkeypatch, fields):
    import pipeline

    cfg = _cfg_with("ado_workitems", handler="connectors.ado_workitems")
    entry = cfg["connectors"]["ado_workitems"]
    entry.pop("ownership")
    entry.update(fields)
    pipeline._CONNECTORS_YAML.write_text(yaml.safe_dump(cfg), encoding="utf-8")
    load = MagicMock(side_effect=AssertionError("handler import reached"))
    auth = MagicMock(side_effect=AssertionError("credentials reached"))
    monkeypatch.setattr(pipeline, "_load_handler", load)
    monkeypatch.setattr(pipeline, "load_auth_context", auth)
    error = pipeline.fetch_work_single("ado_workitems", cfg)[2]
    assert "must be work" in error
    load.assert_not_called()
    auth.assert_not_called()


def test_work_ado_known_binding_allows_implicit_work_ownership(monkeypatch):
    import pipeline

    cfg = _cfg_with("ado_workitems", handler="connectors.ado_workitems")
    entry = cfg["connectors"]["ado_workitems"]
    entry.pop("ownership")
    pipeline._CONNECTORS_YAML.write_text(yaml.safe_dump(cfg), encoding="utf-8")
    handler = MagicMock()
    handler.fetch.return_value = iter([])
    monkeypatch.setattr(pipeline, "_load_handler", lambda _: handler)
    assert pipeline.fetch_work_single("ado_workitems", cfg, auth_ctx={})[2] is None
    handler.fetch.assert_called_once()


def test_work_ado_passes_shared_deadline_to_credential_loading(monkeypatch):
    import time
    import pipeline

    cfg = _cfg_with("ado_workitems", handler="connectors.ado_workitems")
    deadline = time.monotonic() + 10
    auth = MagicMock(return_value={"method": "az_cli", "access_token": "synthetic"})
    handler = MagicMock()
    handler.fetch.return_value = iter([])
    monkeypatch.setattr(pipeline, "_load_handler", lambda _: handler)
    monkeypatch.setattr(pipeline, "load_auth_context", auth)
    assert pipeline.fetch_work_single("ado_workitems", cfg, deadline=deadline)[2] is None
    assert auth.call_args.kwargs["deadline"] == deadline


def test_provider_cli_token_acquisition_uses_remaining_shared_budget(monkeypatch):
    import time
    from lib import auth

    deadline = time.monotonic() + 2
    seen = []

    def run(command, **kwargs):
        seen.append(kwargs["timeout"])
        assert kwargs["deadline"] == deadline
        return type("Result", (), {"returncode": 0, "stdout": b'{"accessToken":"synthetic"}',
                                   "stdout_truncated": False})()

    monkeypatch.setattr(auth, "_az_candidates", lambda: ["synthetic-az"])
    monkeypatch.setattr(auth, "run_bounded", run)
    assert auth.load_auth_context({"auth": {"method": "az_cli", "az_resource": "synthetic"}},
                                  deadline=deadline)["access_token"] == "synthetic"
    assert 0 < seen[0] <= 2
    with pytest.raises(TimeoutError, match="shared collection deadline exhausted"):
        auth.load_az_cli_token("synthetic", deadline=time.monotonic() - 1)
    assert len(seen) == 1


@pytest.mark.parametrize("auth_fails", [False, True])
def test_work_ado_rechecks_binding_after_credential_loading(monkeypatch, auth_fails):
    import pipeline

    cfg = _cfg_with("ado_workitems", handler="connectors.ado_workitems")
    handler = MagicMock()
    monkeypatch.setattr(pipeline, "_load_handler", lambda _: handler)

    def revoke(_connector):
        changed = yaml.safe_load(pipeline._CONNECTORS_YAML.read_text(encoding="utf-8"))
        changed["connectors"]["ado_workitems"]["ownership"] = "personal"
        pipeline._CONNECTORS_YAML.write_text(yaml.safe_dump(changed), encoding="utf-8")
        if auth_fails:
            raise RuntimeError("synthetic authentication failure")
        return {"access_token": "synthetic"}

    monkeypatch.setattr(pipeline, "load_auth_context", revoke)
    lines, _, error = pipeline.fetch_work_single("ado_workitems", cfg)
    assert lines == []
    assert error == "ado_workitems: binding changed during authentication"
    handler.fetch.assert_not_called()


def test_work_ado_rechecks_in_memory_binding_after_credential_loading(monkeypatch):
    import pipeline

    binding = {"name": "ado_workitems", "ownership": "work", "enabled": True,
               "fetch": {"handler": "connectors.ado_workitems"}, "auth": {"method": "az_cli"}}
    cfg = {"connectors": [binding]}
    monkeypatch.setattr(pipeline, "_current_connector_binding", lambda cfg, name: binding)
    handler = MagicMock()
    monkeypatch.setattr(pipeline, "_load_handler", lambda _: handler)

    def revoke(_connector):
        binding["ownership"] = "personal"
        return {"access_token": "synthetic"}

    monkeypatch.setattr(pipeline, "load_auth_context", revoke)
    assert pipeline.fetch_work_single("ado_workitems", cfg)[2] == (
        "ado_workitems: binding changed during authentication"
    )
    handler.fetch.assert_not_called()


def test_work_ado_rechecks_before_retry_and_discards_revoked_records(monkeypatch):
    import pipeline

    cfg = _cfg_with("ado_workitems", handler="connectors.ado_workitems")
    cfg["connectors"]["ado_workitems"]["retry"]["max_attempts"] = 2
    pipeline._CONNECTORS_YAML.write_text(yaml.safe_dump(cfg), encoding="utf-8")
    handler = MagicMock()
    monkeypatch.setattr(pipeline, "_load_handler", lambda _: handler)

    def revoke():
        pipeline._CONNECTORS_YAML.unlink()

    def fail_then_revoke(**kwargs):
        revoke()
        raise RuntimeError("synthetic transient")

    handler.fetch.side_effect = fail_then_revoke
    lines, _, error = pipeline.fetch_work_single("ado_workitems", cfg, auth_ctx={})
    assert lines == []
    assert error == "ado_workitems: connector binding is no longer configured"
    assert handler.fetch.call_count == 1

    pipeline._CONNECTORS_YAML.write_text(yaml.safe_dump(cfg), encoding="utf-8")
    handler.fetch.reset_mock()

    def records_then_revoke(**kwargs):
        yield {"id": "42", "source": "ado_workitems", "date_iso": "2026-03-01",
               "title": "Synthetic work item"}
        revoke()

    handler.fetch.side_effect = records_then_revoke
    lines, _, error = pipeline.fetch_work_single("ado_workitems", cfg, auth_ctx={})
    assert lines == []
    assert error == "ado_workitems: connector binding is no longer configured"
    assert handler.fetch.call_count == 1


def test_s5_host_policy_refuses_before_auth(monkeypatch):
    import pipeline

    cfg = _cfg_with("synthetic", handler="connectors.google_email")
    cfg["connectors"]["synthetic"]["run_on"] = "not-this-platform"
    pipeline._CONNECTORS_YAML.write_text(yaml.safe_dump(cfg), encoding="utf-8")
    monkeypatch.setattr(pipeline, "_load_handler", lambda _identity: MagicMock())
    auth = MagicMock(side_effect=AssertionError("authentication reached"))
    monkeypatch.setattr(pipeline, "load_auth_context", auth)
    assert pipeline.fetch_single("synthetic", cfg)[2] == "platform"
    auth.assert_not_called()


def test_s5_work_display_refuses_revoked_initial_binding(monkeypatch):
    import pipeline

    cfg = _cfg_with("workiq_bridge", handler="connectors.workiq_bridge")
    pipeline._CONNECTORS_YAML.unlink()
    loader = MagicMock(side_effect=AssertionError("handler import reached"))
    monkeypatch.setattr(pipeline, "_load_handler", loader)
    assert pipeline.fetch_workiq_display(cfg, mode="calendar")[2] == "WorkIQ connector binding changed"
    loader.assert_not_called()


def test_s5_work_display_host_policy_refuses_before_auth(monkeypatch):
    import pipeline
    from types import SimpleNamespace

    cfg = _cfg_with("workiq_bridge", handler="connectors.workiq_bridge")
    cfg["connectors"]["workiq_bridge"]["run_on"] = "not-this-platform"
    pipeline._CONNECTORS_YAML.write_text(yaml.safe_dump(cfg), encoding="utf-8")
    monkeypatch.setattr(pipeline, "_load_handler", lambda _identity: SimpleNamespace(
        __name__="connectors.workiq_bridge",
    ))
    auth = MagicMock(side_effect=AssertionError("authentication reached"))
    monkeypatch.setattr(pipeline, "load_auth_context", auth)
    assert pipeline.fetch_workiq_display(cfg, mode="calendar")[2] == "platform"
    auth.assert_not_called()


class TestFetchSingleSinceDefault:
    """since=None uses fourteen days, independently of the calendar policy."""

    def test_since_defaults_to_14_days(self):
        import pipeline
        cfg = _cfg_with(
            "outlook_email_personal", handler="connectors.msgraph_email"
        )

        captured_since: list[str] = []

        def _fake_fetch_one(name, handler, auth_ctx, fetch_cfg, retry_cfg, **kwargs):
            since = kwargs["since"]
            captured_since.append(since)
            return (name, [], 0.0, None)

        with patch.object(pipeline, "_load_handler", return_value=MagicMock()), \
             patch.object(pipeline, "load_auth_context", return_value={}), \
             patch.object(pipeline, "_fetch_one", side_effect=_fake_fetch_one):
            pipeline.fetch_single("outlook_email_personal", cfg)

        assert len(captured_since) == 1
        since_dt = datetime.fromisoformat(captured_since[0].replace("Z", "+00:00"))
        expected = datetime.now(timezone.utc) - timedelta(days=14)
        delta = abs((since_dt - expected).total_seconds())
        assert delta < 5, f"since defaulted to {captured_since[0]!r}, expected ~14 days"


class TestFetchSingleExtraFetchOverrides:
    """extra_fetch kwargs override YAML connector config values."""

    def test_extra_fetch_overrides_connector_cfg(self):
        import pipeline
        # Connector YAML has max_results=100 and window_days=3 in fetch config
        cfg = _cfg_with("outlook_calendar_personal",
                        handler="connectors.msgraph_calendar",
                        max_results=100, window_days=3)

        captured_fetch_cfg: list[dict] = []

        def _fake_fetch_one(name, handler, auth_ctx, fetch_cfg, retry_cfg, **_kwargs):
            captured_fetch_cfg.append(dict(fetch_cfg))
            return (name, [], 0.0, None)

        with patch.object(pipeline, "_load_handler", return_value=MagicMock()), \
             patch.object(pipeline, "load_auth_context", return_value={}), \
             patch.object(pipeline, "_fetch_one", side_effect=_fake_fetch_one):
            pipeline.fetch_single(
                "outlook_calendar_personal", cfg,
                max_results=50,   # caller override: 100 → 50
                window_days=7,    # caller override: 3 → 7
            )

        assert len(captured_fetch_cfg) == 1
        merged = captured_fetch_cfg[0]
        assert merged["max_results"] == 50, "caller max_results should override YAML"
        assert merged["window_days"] == 7, "caller window_days should override YAML"


class TestWorkiqDisplayFetch:
    def test_uses_allowlisted_workiq_handler_and_configured_auth(self, monkeypatch):
        from types import SimpleNamespace
        import pipeline

        cfg = _cfg_with("workiq_bridge", handler="connectors.workiq_bridge")
        response = {"status": "summary", "content": "synthetic narrative"}
        fetch = MagicMock(return_value=response)
        handler = SimpleNamespace(__name__="connectors.workiq_bridge", fetch_display=fetch)
        load_handler = MagicMock(return_value=handler)
        load_auth = MagicMock(return_value={"account": "synthetic"})
        monkeypatch.setattr(pipeline, "_load_handler", load_handler)
        monkeypatch.setattr(pipeline, "load_auth_context", load_auth)

        block, elapsed, error = pipeline.fetch_workiq_display(cfg, mode="calendar")

        assert block == response
        assert elapsed >= 0
        assert error is None
        load_handler.assert_called_once_with("connectors.workiq_bridge")
        load_auth.assert_called_once()
        assert fetch.call_args.kwargs["auth_context"] == {"account": "synthetic"}
        assert fetch.call_args.kwargs["mode"] == "calendar"

    def test_refuses_unallowlisted_or_other_connector_handler(self, monkeypatch):
        from types import SimpleNamespace
        import pipeline

        cfg = _cfg_with("workiq_bridge", handler="connectors.evil_module")
        auth = MagicMock()
        monkeypatch.setattr(pipeline, "load_auth_context", auth)
        block, _, error = pipeline.fetch_workiq_display(cfg, mode="calendar")
        assert block is None and error
        auth.assert_not_called()

        cfg = _cfg_with("workiq_bridge", handler="connectors.msgraph_email")
        wrong_fetch = MagicMock()
        load = MagicMock(return_value=SimpleNamespace(
            __name__="connectors.msgraph_email", fetch_display=wrong_fetch
        ))
        monkeypatch.setattr(pipeline, "_load_handler", load)
        block, _, error = pipeline.fetch_workiq_display(cfg, mode="calendar")
        assert block is None and error
        load.assert_not_called()
        wrong_fetch.assert_not_called()
        auth.assert_not_called()

    def test_display_reloads_binding_before_auth(self, monkeypatch):
        from types import SimpleNamespace
        import pipeline

        cfg = _cfg_with("workiq_bridge", handler="connectors.workiq_bridge")

        def load(_identity):
            pipeline._CONNECTORS_YAML.write_text(
                yaml.safe_dump({"connectors": {}}), encoding="utf-8",
            )
            return SimpleNamespace(
                __name__="connectors.workiq_bridge"
            )

        monkeypatch.setattr(pipeline, "_load_handler", load)
        auth = MagicMock(side_effect=AssertionError("authentication reached"))
        monkeypatch.setattr(pipeline, "load_auth_context", auth)

        block, _elapsed, error = pipeline.fetch_workiq_display(
            cfg, mode="calendar"
        )
        assert block is None
        assert "binding changed" in error
        auth.assert_not_called()

    @pytest.mark.parametrize("failure", ["auth", "query"])
    def test_errors_are_explicit_without_disclosing_provider_text(
        self, monkeypatch, capsys, caplog, failure
    ):
        from types import SimpleNamespace
        import pipeline

        cfg = _cfg_with("workiq_bridge", handler="connectors.workiq_bridge")
        secret = "synthetic-sensitive-provider-text"
        fetch = MagicMock(side_effect=RuntimeError(secret))
        handler = SimpleNamespace(__name__="connectors.workiq_bridge", fetch_display=fetch)
        monkeypatch.setattr(pipeline, "_load_handler", lambda _: handler)
        monkeypatch.setattr(
            pipeline, "load_auth_context",
            MagicMock(side_effect=RuntimeError(secret)) if failure == "auth" else MagicMock(return_value={}),
        )
        monkeypatch.setattr(pipeline, "with_retry", lambda call, **_: call())

        block, _, error = pipeline.fetch_workiq_display(cfg, mode="email")

        assert block is None and error
        assert secret not in error
        assert secret not in capsys.readouterr().err
        assert secret not in caplog.text

    @pytest.mark.parametrize("recover", [True, False])
    def test_retryable_errors_retry_without_exposing_provider_text(
        self, monkeypatch, capsys, caplog, recover
    ):
        from types import SimpleNamespace
        import lib.retry as retry
        import pipeline

        cfg = _cfg_with("workiq_bridge", handler="connectors.workiq_bridge")
        cfg["connectors"]["workiq_bridge"]["retry"]["max_attempts"] = 2
        pipeline._CONNECTORS_YAML.write_text(yaml.safe_dump(cfg), encoding="utf-8")
        secret = "synthetic-sensitive-provider-text"
        response = {"status": "summary", "content": "synthetic narrative"}
        failure = RuntimeError(f"429 {secret}")
        failure.status = 429
        fetch = MagicMock(side_effect=[failure, response] if recover else failure)
        handler = SimpleNamespace(__name__="connectors.workiq_bridge", fetch_display=fetch)
        monkeypatch.setattr(pipeline, "_load_handler", lambda _: handler)
        monkeypatch.setattr(pipeline, "load_auth_context", lambda _: {})
        monkeypatch.setattr(retry.time, "sleep", lambda _: None)

        block, _, error = pipeline.fetch_workiq_display(cfg, mode="email")

        assert fetch.call_count > 1
        if recover:
            assert block == response and error is None
        else:
            assert block is None and error
        captured = capsys.readouterr()
        assert secret not in (error or "")
        assert secret not in captured.out + captured.err + caplog.text
