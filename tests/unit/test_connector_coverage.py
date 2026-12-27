"""WP-02: per-run connector coverage (re-artha §6.7, §6.13, RA-16)."""
from __future__ import annotations

import hashlib
import json
import subprocess
import sys
import time
from tests._fixtures import wait_for
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace

import pytest

SCRIPTS = Path(__file__).resolve().parents[2] / "scripts"

from lib import connector_coverage as cc  # noqa: E402


def test_archive_check_skips_absence_or_other_host_and_bounds_failure(tmp_path):
    from lib.light_mode import host_id

    scripts = tmp_path / "scripts"
    scripts.mkdir()
    binding = tmp_path / "mychronicles_enrollment.json"
    binding.write_text(json.dumps({"host": host_id(), "enabled": True}), encoding="utf-8")
    assert cc.check_personal_archive(tmp_path, tmp_path) is None
    handler = scripts / "mychronicles.py"
    handler.write_text(
        "def catchup_coverage():\n    raise RuntimeError('synthetic archive error')\n", encoding="utf-8",
    )
    assert cc.check_personal_archive(tmp_path, tmp_path) == "archive check failed"
    binding.write_text(json.dumps({"host": "unrelated", "enabled": True}), encoding="utf-8")
    assert cc.check_personal_archive(tmp_path, tmp_path) is None
    binding.write_text(json.dumps({"host": host_id(), "enabled": False}), encoding="utf-8")
    assert cc.check_personal_archive(tmp_path, tmp_path) is None
    binding.write_text(json.dumps({"host": host_id(), "enabled": True}), encoding="utf-8")
    handler.write_text(
        "def catchup_coverage():\n    import time\n    time.sleep(5)\n", encoding="utf-8",
    )
    assert cc.check_personal_archive(tmp_path, tmp_path, timeout=0.1) == "archive check failed"


@pytest.mark.parametrize("damage", ["corrupt", "malformed", "symlink", "unreadable"])
def test_archive_check_reports_bad_enrollment(tmp_path, monkeypatch, damage):
    import os

    from lib.light_mode import host_id

    scripts = tmp_path / "scripts"
    scripts.mkdir()
    (scripts / "mychronicles.py").write_text(
        "def catchup_coverage():\n    return 'MyChronicles checked locally (fixture)'\n", encoding="utf-8",
    )
    binding = tmp_path / "mychronicles_enrollment.json"
    assert cc.check_personal_archive(tmp_path, tmp_path) is None
    valid = json.dumps({"enabled": True, "host": host_id()})
    if damage == "symlink":
        target = tmp_path / "target.json"
        target.write_text(valid, encoding="utf-8")
        binding.symlink_to(target)
    elif damage == "unreadable":
        binding.write_text(valid, encoding="utf-8")
        real_open = os.open

        def deny_binding(path, *args, **kwargs):
            if path == binding:
                raise PermissionError("synthetic unreadable enrollment")
            return real_open(path, *args, **kwargs)

        monkeypatch.setattr(os, "open", deny_binding)
    else:
        binding.write_text("{" if damage == "corrupt" else '{"enabled": true}', encoding="utf-8")
    assert cc.check_personal_archive(tmp_path, tmp_path) == "archive check failed"


@pytest.fixture(autouse=True)
def _machine_local_fences(tmp_path, monkeypatch):
    monkeypatch.setenv("ARTHA_LOCAL_DIR", str(tmp_path / "local"))


def _run(records=3, rejected=0, error=None, scopes=(), reasons=()):
    return cc.ConnectorRun(
        connector="google_calendar", records=records, rejected=rejected,
        rejection_reasons=list(reasons), error=error, scopes=list(scopes), elapsed=1.0,
    )


def _calendar_connector():
    return {
        "fetch": {
            "handler": "connectors.google_calendar",
            "account": "synthetic-owner@example.invalid",
            "calendar_ids": ["calendar-owner"],
            "purpose": "owner calendar review",
            "consent_revision": "single-request",
            "window_days": 1,
        }
    }


def _decision(request, owner_account):
    return cc.NativeScopeDecision(
        True, request.account_ref, request.request_id, request.revision
    )


def test_t12_fetch_positions_repair_each_connector_without_repair_windows():
    end = "2026-12-22T20:00:00Z"
    history = [
        {"status": "completed", "run_id": "old", "fetched_through": {
            "gmail": "2026-12-01T00:00:00Z", "google_calendar": "2026-12-05T00:00:00Z",
        }},
        {"status": "pending", "fetched_through": {"gmail": end}},
        {"status": "completed", "run_id": "new", "fetched_through": {
            "gmail": "2026-12-08T00:00:00Z", "google_calendar": "2026-11-01T00:00:00Z",
        }},
    ]
    assert cc.fetch_starts(history, end) == {
        "gmail": "2026-12-08T00:00:00Z", "google_calendar": "2026-11-22T20:00:00Z",
    }
    results = {
        "gmail": {"status": "complete", "held": 4},
        "google_calendar": {"status": "capped"},
        "other": {"status": "failed"},
    }
    assert cc.positions_after(history, results, end) == {
        "gmail": end, "google_calendar": "2026-11-01T00:00:00Z",
        "other": "2026-12-08T20:00:00Z",
    }


def test_r3_gmail_gap_with_zero_held_never_moves_position():
    from collections import Counter
    from connectors.google_email import _gap_reason
    import pipeline

    reason = _gap_reason(Counter(), remaining=True)
    assert "0 held" not in reason
    status = pipeline._collection_status("gmail", "gmail degraded (" + reason + ")")
    assert status["status"] == "capped" and status["held"] == 0
    history = [{"status": "completed", "fetched_through": {"gmail": "2026-12-18T00:00:00Z"}}]
    assert cc.positions_after(history, {"gmail": status}, "2026-12-22T20:00:00Z")["gmail"] == "2026-12-18T00:00:00Z"


def test_fetch_positions_distinguish_gmail_held_from_failed_or_capped():
    end = "2026-12-22T20:00:00Z"
    old = "2026-12-18T20:00:00Z"
    history = [{"status": "completed", "fetched_through": {"gmail": old}}]
    for reason, expected in (
        ("explicit gap: 4 held; 0 rejected; 0 failed; remaining pages=False", end),
        ("explicit gap: 4 held; 2 failed; remaining pages=False", old),
        ("explicit gap: 4 held; remaining pages=True", old),
        ("explicit gap: 4 held; 20 not read", old),
    ):
        run = cc.ConnectorRun("gmail", 1, 0, [], None,
                              [cc.ScopeResult("mailbox", "truncated", reason=reason)], 0)
        assert cc.positions_after(history, {"gmail": run}, end) == {"gmail": expected}


def test_calendar_cursor_requires_latest_completed_run(tmp_path, monkeypatch):
    import health_check_writer
    history = tmp_path / "history.yaml"
    history.write_text("- id: first\n  status: completed\n", encoding="utf-8")
    monkeypatch.setattr(health_check_writer, "CATCH_UP_RUNS_FILE", history)
    store = cc.CoverageStore(tmp_path / "coverage.json")
    store.record(cc.ConnectorRun(
        "google_calendar", 1, 0, [], None, [], 0, run_id="first",
        cursor=json.dumps({"collections": {"calendar": "token"}}),
        cursor_binding={"account": "account", "calendar": "calendar", "consent_revision": "consent"},
    ), run_id="first")
    assert store.calendar_cursor("account", "calendar", "consent") == "token"
    history.write_text("- id: first\n  status: completed\n- id: next\n  status: completed\n",
                       encoding="utf-8")
    assert store.calendar_cursor("account", "calendar", "consent") is None


@pytest.mark.parametrize("change,match", [
    (lambda conn: conn.update({"fetch": None}), "fetch binding"),
    (lambda conn: conn["fetch"].update({"handler": "connectors.other"}), "handler"),
    (lambda conn: conn["fetch"].update({"account": ""}), "account"),
    (lambda conn: conn["fetch"].update({"calendar_ids": []}), "exactly one"),
    (lambda conn: conn["fetch"].update({"calendar_ids": [""]}), "calendar"),
    (lambda conn: conn["fetch"].update({"purpose": ""}), "purpose"),
    (lambda conn: conn["fetch"].update({"consent_revision": ""}), "consent"),
    (lambda conn: conn["fetch"].update({"window_days": True}), "window_days"),
])
def test_calendar_scope_request_rejects_unreviewed_selection(change, match):
    conn = _calendar_connector()
    change(conn)
    with pytest.raises(ValueError, match=match):
        cc.calendar_scope_request(
            conn, since="2030-01-01T00:00:00Z",
            owner_os_account="synthetic-os-owner", request_id="request-1",
        )


@pytest.mark.parametrize("since,window_end,match", [
    ("not-a-date", None, "window start"),
    ("2030-01-01T00:00:00", None, "timezone"),
    ("2030-01-01T00:00:00Z", "not-a-date", "window end"),
    ("2030-01-01T00:00:00Z", "2030-01-01T00:00:00Z", "later"),
    ("2030-01-01T00:00:00Z", "2030-01-01T00:00:00", "later"),
])
def test_calendar_scope_request_rejects_invalid_interval(since, window_end, match):
    with pytest.raises(ValueError, match=match):
        cc.calendar_scope_request(
            _calendar_connector(), since=since,
            owner_os_account="synthetic-os-owner", request_id="request-1",
            window_end=window_end,
        )


def test_calendar_scope_confirmation_rejects_untrusted_boundaries(monkeypatch):
    conn = _calendar_connector()
    kwargs = dict(
        connector=conn, since="2030-01-01T00:00:00Z",
        owner_os_account="synthetic-os-owner", request_id="request-1",
    )
    monkeypatch.setattr(cc, "_native_scope_verifier", None)
    with pytest.raises(PermissionError, match="unavailable"):
        cc.confirm_calendar_scope(**kwargs)
    monkeypatch.setattr(cc, "_native_scope_verifier", lambda *_args: (_ for _ in ()).throw(RuntimeError("synthetic")))
    with pytest.raises(PermissionError, match="verification failed"):
        cc.confirm_calendar_scope(**kwargs)
    monkeypatch.setattr(cc, "_native_scope_verifier", lambda *_args: {"confirmed": True})
    with pytest.raises(PermissionError, match="untrusted response"):
        cc.confirm_calendar_scope(**kwargs)
    monkeypatch.setattr(cc, "_native_scope_verifier", lambda request, owner: replace(
        _decision(request, owner), selection_revision="copied"))
    with pytest.raises(PermissionError, match="did not confirm"):
        cc.confirm_calendar_scope(**kwargs)


def test_calendar_bound_account_refuses_conflicting_stored_identity():
    conn = _calendar_connector()
    with pytest.raises(ValueError, match="fetch binding is missing"):
        cc.calendar_bound_account({"fetch": None})
    conn["account"] = "different@example.invalid"
    with pytest.raises(ValueError, match="account binding is inconsistent"):
        cc.calendar_bound_account(conn)
    conn["fetch"]["account"] = None
    conn["account"] = None
    with pytest.raises(ValueError, match="account must be explicit"):
        cc.calendar_bound_account(conn)


def test_calendar_native_permission_reason_is_preserved(monkeypatch):
    def refuse(*_args):
        raise PermissionError("calendar_confirmation_mismatch")

    monkeypatch.setattr(cc, "_native_scope_verifier", refuse)
    with pytest.raises(PermissionError, match="calendar_confirmation_mismatch"):
        cc.confirm_calendar_scope(
            _calendar_connector(), since="2030-01-01T00:00:00Z",
            owner_os_account="synthetic-os-owner", request_id="request-1",
        )


def test_calendar_owner_decision_record_rejects_corruption_and_future(monkeypatch):
    from lib.local_paths import local_dir

    conn = _calendar_connector()
    path = cc.calendar_decision_path()
    local_dir()
    path.write_text("{", encoding="utf-8")
    with pytest.raises(PermissionError, match="calendar_confirmation_invalid"):
        cc.load_calendar_scope(conn, since="2030-01-01T00:00:00Z", request_id="later")
    cc.confirm_calendar_scope(conn, since="2030-01-01T00:00:00Z", request_id="first")
    record = json.loads(path.read_text(encoding="utf-8"))
    record["timestamp"] = "2999-01-01T00:00:00Z"
    path.write_text(json.dumps(record), encoding="utf-8")
    with pytest.raises(PermissionError, match="calendar_confirmation_mismatch"):
        cc.load_calendar_scope(conn, since="2030-01-01T00:00:00Z", request_id="later")


def test_calendar_production_low_level_rejects_caller_verifier():
    with pytest.raises(PermissionError, match="calendar_verifier_override"):
        cc.confirm_calendar_scope(_calendar_connector(), since="2030-01-01T00:00:00Z",
                                  request_id="request", verifier=_decision)


def test_calendar_policy_explicit_window_and_validation():
    conn = _calendar_connector()
    with pytest.raises(ValueError, match="fetch binding"):
        cc._calendar_policy({"fetch": None})
    conn["fetch"].update(window_start="2030-01-01T00:00:00Z", window_end="2030-01-02T00:00:00Z")
    request = cc.calendar_scope_request(conn, since="2030-01-01T00:00:00Z", request_id="r")
    assert request.window_end == "2030-01-02T00:00:00+00:00"
    with pytest.raises(ValueError, match="calendar_policy_override"):
        cc.calendar_scope_request(conn, since="2030-01-01T00:00:00Z", request_id="r",
                                  window_end="2030-01-03T00:00:00Z")
    conn["fetch"]["window_end"] = "2030-01-01T00:00:00Z"
    with pytest.raises(ValueError, match="calendar_policy_override"):
        cc.calendar_scope_request(conn, since="2030-01-01T00:00:00Z", request_id="r")


@pytest.mark.parametrize("record", [[], {}, {"schema_version": 1}, {"schema_version": 1, "timestamp": "bad"}])
def test_calendar_decision_record_rejects_invalid_shapes(record):
    conn = _calendar_connector()
    request = cc.calendar_scope_request(conn, since="2030-01-01T00:00:00Z", request_id="r")
    assert cc._calendar_decision_matches(record, request, cc._calendar_policy(conn)) is False


@pytest.mark.parametrize("failure", ["write", "readback"])
def test_calendar_decision_record_fails_closed_on_atomic_failure(monkeypatch, failure):
    import lib.state_writer as state_writer
    from lib.local_paths import local_dir

    conn = _calendar_connector()
    local_dir()
    real = state_writer.write_atomic

    def failed(path, content, **kwargs):
        if failure == "write":
            return SimpleNamespace(success=False)
        result = real(path, content, **kwargs)
        path.write_text("{}", encoding="utf-8")
        return result

    monkeypatch.setattr(state_writer, "write_atomic", failed)
    with pytest.raises(PermissionError, match="calendar_confirmation_write_failed"):
        cc.confirm_calendar_scope(conn, since="2030-01-01T00:00:00Z", request_id="r")


def test_calendar_scope_grant_consumes_exactly_once_and_binds_decision(monkeypatch):
    conn = _calendar_connector()
    monkeypatch.setattr(cc, "_native_scope_verifier", _decision)
    grant = cc.confirm_calendar_scope(
        conn, since="2030-01-01T00:00:00Z",
        owner_os_account="synthetic-os-owner",
        request_id="request-1",
    )
    assert grant.consumed is False
    grant.consume(grant.request)
    assert grant.consumed is True
    with pytest.raises(PermissionError, match="consumed"):
        grant.consume(grant.request)

    forged = cc.CalendarScopeGrant(
        grant.request,
        replace(grant.decision, request_id="different"),
    )
    with pytest.raises(PermissionError, match="not trusted"):
        forged.consume(grant.request)

    grant.bind_claim("run", 1, 60.0)
    grant.consume_action(grant.request, claim=("run", 1))
    with pytest.raises(PermissionError, match="unavailable"):
        grant.consume_action(grant.request, claim=("run", 1))
    changed = replace(grant.request, account_ref="changed")
    unconsumed_action = cc.CalendarScopeGrant(grant.request, grant.decision)
    unconsumed_action.consume(grant.request)
    with pytest.raises(PermissionError, match="selection changed"):
        unconsumed_action.consume_action(changed, claim=("run", 1))


def _issued_grant(run="run", attempt=1, ttl=60.0, bind=True):
    grant = cc.confirm_calendar_scope(
        _calendar_connector(), since="2030-01-01T00:00:00Z",
        owner_os_account="synthetic-os-owner",
        request_id="request-rl2",
    )
    grant.consume(grant.request)
    if bind:
        grant.bind_claim(run, attempt, ttl)
    return grant


@pytest.fixture(autouse=True)
def _native_decision(monkeypatch):
    monkeypatch.setattr(cc, "_native_scope_verifier", _decision)


def test_rl2_caller_constructed_grant_cannot_authorize_actions():
    issued = _issued_grant(bind=False)
    forged = cc.CalendarScopeGrant(issued.request, issued.decision)
    forged.consume(forged.request)
    with pytest.raises(PermissionError, match="cannot be bound"):
        forged.bind_claim("run", 1, 60.0)
    with pytest.raises(PermissionError, match="not bound"):
        forged.consume_action(forged.request, claim=("run", 1))
    forged._claim = ("run", 1)
    forged._expires = time.monotonic() + 60.0
    with pytest.raises(PermissionError, match="not bound"):
        forged.consume_action(forged.request, claim=("run", 1))
    with pytest.raises(PermissionError, match="not bound"):
        issued.consume_action(issued.request, claim=("run", 1))


@pytest.mark.parametrize("claim", [("other-run", 1), ("run", 2)], ids=["run", "attempt"])
def test_rl2_grant_is_refused_for_another_run_or_attempt_and_stays_usable(claim):
    grant = _issued_grant()
    with pytest.raises(PermissionError, match="not bound"):
        grant.consume_action(grant.request, claim=claim)
    assert grant.action_consumed is False
    grant.consume_action(grant.request, claim=("run", 1))
    assert grant.action_consumed is True


def test_rl2_expired_grant_is_refused_and_binding_is_once_and_finite():
    grant = _issued_grant(ttl=0.001)
    assert wait_for(lambda: time.monotonic() >= grant._expires, timeout=1)
    with pytest.raises(PermissionError, match="expired"):
        grant.consume_action(grant.request, claim=("run", 1))
    live = _issued_grant()
    with pytest.raises(PermissionError, match="cannot be bound"):
        live.bind_claim("run", 1, 60.0)
    for ttl in (0, -1, float("inf"), float("nan"), True):
        with pytest.raises(PermissionError, match="invalid"):
            _issued_grant(bind=False).bind_claim("run", 1, ttl)


@pytest.mark.skipif(sys.platform != 'win32', reason='native protected local authority root')
def test_default_coverage_bootstrap_keeps_the_authority_root_private(tmp_path, monkeypatch):
    from catchup_core.quarantine_fs_windows import WindowsQuarantineDirectory

    local = tmp_path / 'local'
    monkeypatch.setenv('ARTHA_LOCAL_DIR', str(local))
    cc.CoverageStore().record(_run())
    with WindowsQuarantineDirectory.open(local):
        pass


# ── status table (§6.13) ───────────────────────────────────────────────────

def test_valid_empty_result_is_complete_and_allows_scoped_quiet_claim():
    run = _run(records=0)
    assert run.status() == "complete"
    assert run.quiet_claim_allowed() is True


def test_rejected_record_degrades_scope_regardless_of_count():
    run = _run(records=10, rejected=1, reasons=["start missing"])
    assert run.status() == "degraded"
    assert run.quiet_claim_allowed() is False


def test_all_records_rejected_is_degraded_not_empty():
    run = _run(records=0, rejected=40, reasons=["missing 'date_iso'"])
    assert run.status() == "degraded"
    assert "40" in run.describe()


def test_fetch_error_is_unavailable_and_blocks_quiet_claim():
    run = _run(records=0, error="invalid_grant")
    assert run.status() == "unavailable"
    assert run.quiet_claim_allowed() is False


def test_failed_scope_degrades_connector_even_when_others_succeed():
    scopes = [cc.ScopeResult("calendar:primary", "complete", records=4),
              cc.ScopeResult("calendar:family", "failed", reason="403 forbidden")]
    run = _run(records=4, scopes=scopes)
    assert run.status() == "degraded"
    assert "calendar:family" in run.describe()


def test_truncated_scope_is_degraded():
    scopes = [cc.ScopeResult("calendar:primary", "truncated", records=250, reason="max_results reached")]
    assert _run(records=250, scopes=scopes).status() == "degraded"


def test_coverage_summary_names_policy_gaps_without_calling_them_truncation():
    run = cc.ConnectorRun("gmail", 15, 0, [], None, [
        cc.ScopeResult("mailbox", "truncated", 15,
                       "explicit gap: 42 held; 19 rejected; 0 failed;"
                       "sender_domain_not_enrolled=40;recipient_not_owner_account=2;"
                       "destination_scan_rejected=19"),
    ], 0)
    description = run.describe()
    assert "gmail incomplete (42 held: sender domain not enrolled, recipient not owner; 19 privacy-rejected)" in description
    assert "truncated" not in description
    assert "no all-clear" in cc.coverage_line([run])
    assert run.status() == "degraded"


@pytest.mark.parametrize("reason,label", [
    ("max_results reached: 12", "truncated"),
    ("page cap 3 reached", "truncated"),
    ("collection deadline exhausted", "truncated"),
    ("limit", "truncated"),
    ("timeout", "truncated"),
    ("unknown", "truncated"),
    ("missing dates: 1", "truncated"),
    ("record validation failed: missing id: 2", "truncated"),
    ("0 held; 0 rejected; 1 failed", "truncated"),
    ("sender domain not enrolled", "incomplete"),
    ("recipient not owner", "incomplete"),
    ("privacy", "incomplete"),
    ("destination scan rejected", "incomplete"),
])
def test_coverage_summary_preserves_rss_reason_and_only_policy_gaps_are_incomplete(reason, label):
    run = cc.ConnectorRun("rss_feed", 1, 0, [], None, [
        cc.ScopeResult("rss:gh_trending_daily", "truncated", 1, reason),
    ], 0)
    assert f"rss:gh_trending_daily {label} ({reason})" in cc.coverage_line([run])
    assert "no all-clear" in cc.coverage_line([run])
    assert run.status() == "degraded"


# ── volume anomaly ──────────────────────────────────────────────────────────

def test_zero_records_when_history_usually_returns_data_is_anomaly():
    history = [{"records": 12, "status": "complete"}] * 4 + [{"records": 0, "status": "complete"}]
    run = _run(records=0)
    assert cc.volume_anomaly(run, history) is True
    assert run.with_history(history).status() == "anomaly"
    assert run.with_history(history).quiet_claim_allowed() is False


def test_zero_records_when_history_also_empty_is_not_anomaly():
    history = [{"records": 0, "status": "complete"}] * 5
    assert cc.volume_anomaly(_run(records=0), history) is False


def test_anomaly_needs_three_of_last_five_nonzero():
    history = [{"records": 5, "status": "complete"}] * 2 + [{"records": 0, "status": "complete"}] * 3
    assert cc.volume_anomaly(_run(records=0), history) is False


def test_nonzero_run_is_never_anomaly():
    history = [{"records": 12, "status": "complete"}] * 5
    assert cc.volume_anomaly(_run(records=1), history) is False


# ── collector / context ─────────────────────────────────────────────────────

def test_report_scope_without_collector_is_noop():
    cc.report_scope("calendar:x", "failed", reason="boom")  # must not raise


def test_collector_captures_scopes_reported_by_handler():
    coll = cc.CoverageCollector()
    with coll.track("google_calendar") as tracker:
        cc.report_scope("calendar:primary", "complete", records=3)
        cc.report_scope("calendar:family", "failed", reason="403")
    assert [s.scope for s in tracker.scopes] == ["calendar:primary", "calendar:family"]


def test_collector_nested_connectors_do_not_leak_scopes():
    coll = cc.CoverageCollector()
    with coll.track("a") as ta:
        cc.report_scope("s1", "complete")
    with coll.track("b") as tb:
        cc.report_scope("s2", "failed", reason="x")
    assert [s.scope for s in ta.scopes] == ["s1"]
    assert [s.scope for s in tb.scopes] == ["s2"]


def test_collector_captures_deleted_collection():
    coll = cc.CoverageCollector()
    with coll.track("google_calendar") as tracker:
        cc.report_deleted_collection("synthetic-calendar")

    assert tracker.deleted_collections == ["synthetic-calendar"]


# ── persistence ─────────────────────────────────────────────────────────────

def test_store_roundtrip_and_history_cap(tmp_path):
    store = cc.CoverageStore(tmp_path / "coverage.json")
    for i in range(14):
        store.record(_run(records=i + 1), at=f"2026-10-{i + 1:02d}T00:00:00Z")
    data = json.loads((tmp_path / "coverage.json").read_text())
    hist = data["connectors"]["google_calendar"]["history"]
    assert len(hist) == cc.HISTORY_LIMIT
    assert hist[-1]["records"] == 14
    assert store.history("google_calendar")[-1]["records"] == 14


def test_store_last_success_only_advances_on_complete(tmp_path):
    store = cc.CoverageStore(tmp_path / "c.json")
    store.record(_run(records=2), at="2026-10-01T00:00:00Z")
    store.record(_run(records=0, error="timeout"), at="2026-10-05T00:00:00Z")
    entry = store.load()["connectors"]["google_calendar"]
    assert entry["last_success_at"] == "2026-10-01T00:00:00Z"
    assert entry["last_run"]["status"] == "unavailable"
    assert entry["failing_since"] == "2026-10-05T00:00:00Z"


def test_store_failing_since_clears_after_success(tmp_path):
    store = cc.CoverageStore(tmp_path / "c.json")
    store.record(_run(records=0, error="x"), at="2026-10-02T00:00:00Z")
    store.record(_run(records=3), at="2026-10-03T00:00:00Z")
    assert "failing_since" not in store.load()["connectors"]["google_calendar"]


def test_store_survives_corrupt_file(tmp_path):
    path = tmp_path / "c.json"
    corrupt = b"{not json\xff"
    path.write_bytes(corrupt)
    store = cc.CoverageStore(path)
    assert store.load() == {"connectors": {}}
    with pytest.raises(OSError, match="unreadable"):
        store.record(_run(records=1), at="2026-10-01T00:00:00Z")
    assert path.read_bytes() == corrupt

    healthy = cc.CoverageStore(tmp_path / "healthy.json")
    healthy.record(_run(records=1), at="2026-10-01T00:00:00Z")
    assert json.loads(healthy.path.read_text(encoding="utf-8"))[
        "connectors"
    ]["google_calendar"]["last_run"]["records"] == 1


def test_store_write_failure_removes_temporary_file(tmp_path, monkeypatch):
    store = cc.CoverageStore(tmp_path / "c.json")
    monkeypatch.setattr(cc.os, "replace", lambda *_args: (_ for _ in ()).throw(
        OSError("synthetic replace failure")
    ))

    with pytest.raises(OSError, match="synthetic replace failure"):
        store.record(_run(records=1), at="2026-10-11T00:00:00Z")

    assert not list(tmp_path.glob(".cov-*.tmp"))


# ── rendering ───────────────────────────────────────────────────────────────

def test_coverage_line_all_complete():
    runs = [_run(records=3), cc.ConnectorRun("gmail", 40, 0, [], None, [], 2.0)]
    line = cc.coverage_line(runs)
    assert line.startswith("Coverage:")
    assert "all required sources checked" in line


def test_coverage_line_names_gaps_and_withholds_quiet_claim():
    runs = [_run(records=0, rejected=7, reasons=["start missing"]),
            cc.ConnectorRun("gmail", 40, 0, [], None, [], 2.0)]
    line = cc.coverage_line(runs)
    assert "google_calendar" in line and "degraded" in line
    assert "no all-clear" in line


def test_coverage_line_chronic_failure_age():
    last = {"google_calendar": {"failing_since": "2026-09-01T00:00:00Z"}}
    runs = [_run(records=0, error="auth")]
    line = cc.coverage_line(runs, entries=last, now="2026-10-11T00:00:00Z")
    assert "40 days" in line


# ── persisted view (Briefing line comes from what the last fetch recorded) ──

def test_line_from_store_reports_age_and_gaps(tmp_path):
    store = cc.CoverageStore(tmp_path / "c.json")
    collector = cc.CoverageCollector(["google_calendar", "gmail"])
    collector.add(cc.ConnectorRun("google_calendar", 0, 6, ["start missing"], None, [], 1.0))
    collector.add(cc.ConnectorRun("gmail", 40, 0, [], None, [], 1.0))
    from pipeline import _record_coverage
    _record_coverage(
        collector, store, at="2026-10-11T08:00:00Z", run_id="synthetic-current",
    )
    line = cc.line_from_store(
        store, now="2026-10-11T20:00:00Z",
        current_run_id="synthetic-current",
    )
    assert "12h ago" in line
    assert "google_calendar degraded" in line and "no all-clear" in line


def test_line_from_store_clean(tmp_path):
    store = cc.CoverageStore(tmp_path / "c.json")
    collector = cc.CoverageCollector(["gmail"])
    collector.add(cc.ConnectorRun("gmail", 40, 0, [], None, [], 1.0))
    from pipeline import _record_coverage
    _record_coverage(
        collector, store, at="2026-10-11T19:30:00Z", run_id="synthetic-current",
    )
    line = cc.line_from_store(
        store, now="2026-10-11T20:00:00Z",
        current_run_id="synthetic-current",
    )
    assert line.startswith("Coverage")
    assert "all required sources checked" in line


def _destination_receipts(
    store, connector="gmail", start="", end="", scope="scope-a",
    revision="receipt", run_id="run",
):
    last = store.load()["connectors"].get(connector, {}).get("last_run")
    if isinstance(last, dict) and last.get("run_id") == run_id:
        if store.current_run_claim() is None:
            store.publish_current_run_id(run_id)
        if not last.get("descriptor_sha256") and store.current_run_id() == run_id:
            store.bind_run_snapshot(
                [connector], run_id=run_id,
                attempt=store.current_run_attempt() or 1,
                descriptor_sha256=hashlib.sha256(f"synthetic-{connector}".encode()).hexdigest(),
            )
            last = store.load()["connectors"][connector]["last_run"]
    result = {
        "snapshot": {
            "status": "complete",
            "run_id": run_id,
            "attempt": last.get("attempt") if isinstance(last, dict) else None,
            "snapshot_sha256": (
                last.get("descriptor_sha256") if isinstance(last, dict) else None
            ),
            "installation": str(store.path.parent.resolve()),
            "disposition": "applied",
            "revision": revision,
            "intervals": [{
                "connector": connector,
                "run_id": run_id,
                "installation": str(store.path.parent.resolve()),
                "window_start": start,
                "window_end": end,
                "scope_revision": scope,
            }],
        }
    }
    destination = (
        "calendar_writer"
        if connector in ("google_calendar", "outlook_calendar")
        else "email_classifier"
        if connector in ("gmail", "google_email")
        else f"{connector}_destination"
    )
    result[destination] = {
        **result["snapshot"],
        "revision": f"{revision}-downstream",
    }
    return result


def _bind_receipt_evidence(
    store, meta, *, connector="gmail", body=b'{"id":"mail"}\n',
    attempt=1,
):
    revision = hashlib.sha256(body).hexdigest()

    store.bind_run_snapshot(
        [connector],
        run_id=meta["run_id"],
        attempt=attempt,
        descriptor_sha256=revision,
    )
    meta.update({
        "attempt": attempt,
        "record_count": 1,
        "jsonl_size": len(body),
        "jsonl_sha256": revision,
    })
    snapshot = meta.get("destination_receipts", {}).get("snapshot")
    if isinstance(snapshot, dict):
        snapshot.update({"attempt": attempt, "snapshot_sha256": revision})
    return body


def test_verified_interval_clears_or_shrinks_oldest_gap(tmp_path):
    store = cc.CoverageStore(tmp_path / "c.json")
    store.publish_current_run_id("run-gap")
    store.record(
        cc.ConnectorRun(
            "gmail", 0, 0, [], None, [],
            elapsed=0.0,
            window_start="2026-10-01T00:00:00Z",
            window_end="2026-10-05T00:00:00Z",
            coverage_gap="explicit gap 2026-10-05T00:00:00Z to 2026-10-10T00:00:00Z",
            scope_revision="scope-a",
            run_id="run-gap",
        ), run_id="run-gap",
    )
    store.publish_current_run_id("run-part", expected_claim=("run-gap", 1))
    store.record(
        cc.ConnectorRun(
            "gmail", 1, 0, [], None, [], elapsed=0.0,
            window_start="2026-10-05T00:00:00Z",
            window_end="2026-10-07T00:00:00Z",
            scope_revision="scope-a",
            run_id="run-part",
        ), run_id="run-part",
    )
    assert store.apply_verified_interval(
        "gmail",
        window_start="2026-10-05T00:00:00Z",
        window_end="2026-10-07T00:00:00Z",
        scope_revision="scope-a",
        destination_receipts=_destination_receipts(
            store,
            start="2026-10-05T00:00:00Z",
            end="2026-10-07T00:00:00Z",
            revision="receipt-part",
            run_id="run-part",
        ),
        run_id="run-part",
    )
    store.mark_current({"gmail": []}, run_id="run-part")
    assert "explicit gap 2026-10-07T00:00:00Z to 2026-10-10T00:00:00Z" in cc.line_from_store(
        store, current_run_id="run-part"
    )

    store.publish_current_run_id(
        "run-complete", 1, expected_claim=store.current_run_claim(),
    )
    store.record(
        cc.ConnectorRun(
            "gmail", 1, 0, [], None, [], elapsed=0.0,
            window_start="2026-10-07T00:00:00Z",
            window_end="2026-10-10T00:00:00Z",
            scope_revision="scope-a",
            run_id="run-complete",
        ), run_id="run-complete",
    )
    assert store.apply_verified_interval(
        "gmail",
        window_start="2026-10-07T00:00:00Z",
        window_end="2026-10-10T00:00:00Z",
        scope_revision="scope-a",
        destination_receipts=_destination_receipts(
            store,
            start="2026-10-07T00:00:00Z",
            end="2026-10-10T00:00:00Z",
            revision="receipt-complete",
            run_id="run-complete",
        ),
        run_id="run-complete",
    )
    store.mark_current({"gmail": []}, run_id="run-complete")
    assert "explicit gap" not in cc.line_from_store(store, current_run_id="run-complete")


def test_verified_interval_cannot_clear_other_scope_or_plain_observation(tmp_path):
    store = cc.CoverageStore(tmp_path / "c.json")
    store.publish_current_run_id("gap")
    store.record(
        cc.ConnectorRun(
            "gmail", 0, 0, [], None, [], elapsed=0.0,
            coverage_gap="explicit gap 2026-10-05T00:00:00Z to 2026-10-10T00:00:00Z",
            scope_revision="scope-a",
            run_id="gap",
        ), run_id="gap",
    )
    store.publish_current_run_id("plain", expected_claim=("gap", 1))
    store.record(
        cc.ConnectorRun(
            "gmail", 1, 0, [], None, [], elapsed=0.0,
            window_start="2026-10-05T00:00:00Z",
            window_end="2026-10-10T00:00:00Z",
            scope_revision="scope-b",
            run_id="plain",
        ), run_id="plain",
    )
    assert not store.apply_verified_interval(
        "gmail",
        window_start="2026-10-05T00:00:00Z",
        window_end="2026-10-10T00:00:00Z",
        scope_revision="scope-b",
        destination_receipts=_destination_receipts(
            store,
            start="2026-10-05T00:00:00Z",
            end="2026-10-10T00:00:00Z",
            scope="scope-b",
            run_id="plain",
        ),
        run_id="plain",
    )
    store.mark_current({"gmail": []}, run_id="plain")
    assert "explicit gap" in cc.line_from_store(store, current_run_id="plain")


@pytest.mark.parametrize(
    "gap,start,end,expected",
    [
        ("no prior verified coverage", "2026-10-01T00:00:00Z", "2026-10-02T00:00:00Z", ""),
        ("invalid", "2026-10-01T00:00:00Z", "2026-10-02T00:00:00Z", "invalid"),
        (
            "explicit gap bad to 2026-10-10T00:00:00Z",
            "2026-10-01T00:00:00Z",
            "2026-10-02T00:00:00Z",
            "explicit gap bad to 2026-10-10T00:00:00Z",
        ),
        (
            "explicit gap 2026-10-01T00:00:00Z to 2026-10-10T00:00:00Z",
            "bad",
            "2026-10-02T00:00:00Z",
            "explicit gap 2026-10-01T00:00:00Z to 2026-10-10T00:00:00Z",
        ),
        (
            "explicit gap 2026-10-01T00:00:00Z to 2026-10-10T00:00:00Z",
            "2026-10-01T00:00:00",
            "2026-10-02T00:00:00Z",
            "explicit gap 2026-10-01T00:00:00Z to 2026-10-10T00:00:00Z",
        ),
        (
            "explicit gap 2026-10-01T00:00:00Z to 2026-10-10T00:00:00Z",
            "2026-10-02T00:00:00Z",
            "2026-10-03T00:00:00Z",
            "explicit gap 2026-10-01T00:00:00Z to 2026-10-10T00:00:00Z",
        ),
        (
            "explicit gap 2026-10-01T00:00:00Z to 2026-10-10T00:00:00Z",
            "2026-10-01T00:00:00Z",
            "2026-10-10T00:00:00Z",
            "",
        ),
    ],
)
def test_remaining_gap_after_application_fail_closed(gap, start, end, expected):
    assert cc._remaining_gap_after_application(gap, start, end) == expected


def test_verified_interval_rejects_missing_run_and_disjoint_window(tmp_path):
    store = cc.CoverageStore(tmp_path / "c.json")
    assert not store.apply_verified_interval(
        "gmail",
        window_start="2026-10-01T00:00:00Z",
        window_end="2026-10-02T00:00:00Z",
        scope_revision="scope-a",
        destination_receipts={},
        run_id="missing",
    )
    store.publish_current_run_id("run")
    store.record(
        cc.ConnectorRun(
            "gmail", 0, 0, [], None, [], elapsed=0.0,
            coverage_gap="explicit gap 2026-10-05T00:00:00Z to 2026-10-10T00:00:00Z",
            scope_revision="scope-a",
            run_id="run",
        ), run_id="run",
    )
    assert not store.apply_verified_interval(
        "gmail",
        window_start="2026-10-01T00:00:00Z",
        window_end="2026-10-02T00:00:00Z",
        scope_revision="scope-a",
        destination_receipts=_destination_receipts(
            store,
            start="2026-10-01T00:00:00Z",
            end="2026-10-02T00:00:00Z",
            run_id="run",
        ),
        run_id="run",
    )
    assert cc._gap_bounds("no prior verified coverage") is None
    assert cc._gap_bounds(
        "explicit gap 2026-10-05T00:00:00 to 2026-10-10T00:00:00"
    ) is None


def test_verified_interval_requires_exact_durable_destination_receipt(tmp_path):
    store = cc.CoverageStore(tmp_path / "c.json")
    store.publish_current_run_id("run")
    gap = "explicit gap 2026-10-01T00:00:00Z to 2026-10-02T00:00:00Z"
    store.record(
        cc.ConnectorRun(
            "gmail", 0, 0, [], None, [], elapsed=0.0,
            window_start="2026-10-01T00:00:00Z",
            window_end="2026-10-02T00:00:00Z",
            coverage_gap=gap,
            scope_revision="scope-a",
        ), run_id="run",
    )
    args = {
        "window_start": "2026-10-01T00:00:00Z",
        "window_end": "2026-10-02T00:00:00Z",
        "scope_revision": "scope-a",
        "run_id": "run",
    }
    assert not store.apply_verified_interval("gmail", destination_receipts={}, **args)
    wrong = _destination_receipts(
        store,
        start="2026-10-01T00:00:01Z",
        end="2026-10-02T00:00:00Z",
        run_id="run",
    )
    assert not store.apply_verified_interval(
        "gmail", destination_receipts=wrong, **args
    )
    assert store.load()["connectors"]["gmail"]["last_run"]["coverage_gap"] == gap


def test_verified_interval_stays_open_when_downstream_receipt_fails(tmp_path):
    store = cc.CoverageStore(tmp_path / "c.json")
    store.publish_current_run_id("run")
    gap = "explicit gap 2026-10-01T00:00:00Z to 2026-10-02T00:00:00Z"
    store.record(
        cc.ConnectorRun(
            "gmail", 0, 0, [], None, [], elapsed=0.0,
            window_start="2026-10-01T00:00:00Z",
            window_end="2026-10-02T00:00:00Z",
            coverage_gap=gap,
            scope_revision="scope-a",
        ), run_id="run",
    )
    receipts = _destination_receipts(
        store, start="2026-10-01T00:00:00Z",
        end="2026-10-02T00:00:00Z", run_id="run",
    )
    del receipts["email_classifier"]
    assert not store.apply_verified_interval(
        "gmail",
        window_start="2026-10-01T00:00:00Z",
        window_end="2026-10-02T00:00:00Z",
        scope_revision="scope-a",
        destination_receipts=receipts,
        run_id="run",
    )
    assert store.load()["connectors"]["gmail"]["last_run"]["coverage_gap"] == gap


def test_destination_consumer_receipt_clears_only_after_success(tmp_path):
    store = cc.CoverageStore(tmp_path / "c.json")
    store.publish_current_run_id("run")
    store.record(
        cc.ConnectorRun(
            "gmail", 0, 0, [], None, [], elapsed=0.0,
            window_start="2026-10-01T00:00:00Z",
            window_end="2026-10-02T00:00:00Z",
            coverage_gap="explicit gap 2026-10-01T00:00:00Z to 2026-10-02T00:00:00Z",
            scope_revision="scope-a",
        ), run_id="run",
    )
    snapshot = _destination_receipts(
        store, start="2026-10-01T00:00:00Z",
        end="2026-10-02T00:00:00Z", run_id="run",
    )["snapshot"]
    meta = {
        "run_id": "run",
        "destination_receipts": {"snapshot": snapshot},
    }
    body = _bind_receipt_evidence(store, meta)
    assert store.record_destination_receipt(
        "email_classifier", meta, snapshot_body=body, destination_body=b"{}\n",
    )
    assert store.load()["connectors"]["gmail"]["last_run"]["coverage_gap"] == ""


def test_destination_receipt_requires_matching_verified_bytes_and_attempt(tmp_path):
    store = cc.CoverageStore(tmp_path / "c.json")
    store.publish_current_run_id("run")
    body = b'{"id":"mail","source":"gmail"}\n'
    revision = hashlib.sha256(body).hexdigest()
    store.record(
        cc.ConnectorRun(
            "gmail", 1, 0, [], None, [], elapsed=0.0,
            window_start="2026-10-01T00:00:00Z",
            window_end="2026-10-02T00:00:00Z",
            coverage_gap="explicit gap 2026-10-01T00:00:00Z to 2026-10-02T00:00:00Z",
            scope_revision="scope-a",
        ), run_id="run",
    )
    store.bind_run_snapshot(
        ["gmail"], run_id="run", attempt=1, descriptor_sha256=revision,
    )
    snapshot = _destination_receipts(
        store, start="2026-10-01T00:00:00Z",
        end="2026-10-02T00:00:00Z", run_id="run",
    )["snapshot"]
    meta = {
        "run_id": "run",
        "attempt": 1,
        "record_count": 1,
        "jsonl_size": len(body),
        "jsonl_sha256": revision,
        "destination_receipts": {"snapshot": snapshot},
    }

    assert store.record_destination_receipt(
        "email_classifier", meta, snapshot_body=body, destination_body=b"{}\n",
    )
    with pytest.raises(OSError, match="verified snapshot"):
        store.record_destination_receipt(
            "email_classifier", meta, snapshot_body=body + b" ",
            destination_body=b"{}\n",
        )


@pytest.mark.parametrize(
    "body,record_count,error",
    [
        (b"not-json\n", 1, "records are invalid"),
        (b"[]\n", 1, "record count changed"),
    ],
)
def test_destination_receipt_rejects_untrusted_record_bytes(
    tmp_path, body, record_count, error,
):
    store = cc.CoverageStore(tmp_path / "c.json")
    store.publish_current_run_id("run")
    store.record(
        cc.ConnectorRun(
            "gmail", 0, 0, [], None, [], elapsed=0.0,
            window_start="2026-10-01T00:00:00Z",
            window_end="2026-10-02T00:00:00Z",
            scope_revision="scope-a",
        ),
        run_id="run",
    )
    revision = hashlib.sha256(body).hexdigest()

    store.bind_run_snapshot(
        ["gmail"], run_id="run", attempt=1, descriptor_sha256=revision,
    )
    meta = {
        "run_id": "run",
        "attempt": 1,
        "record_count": record_count,
        "jsonl_size": len(body),
        "jsonl_sha256": revision,
        "destination_receipts": {
            "snapshot": _destination_receipts(store)["snapshot"],
        },
    }

    with pytest.raises(OSError, match=error):
        store.record_destination_receipt(
            "email_classifier", meta, snapshot_body=body,
            destination_body=b"{}\n",
        )


def test_destination_receipt_rejects_mismatched_coverage_proof(tmp_path):
    store = cc.CoverageStore(tmp_path / "c.json")
    store.publish_current_run_id("run")
    body = b'{"id":"mail"}\n'
    store.record(
        cc.ConnectorRun(
            "gmail", 1, 0, [], None, [], elapsed=0.0,
            window_start="2026-10-01T00:00:00Z",
            window_end="2026-10-02T00:00:00Z",
            scope_revision="scope-a",
        ),
        run_id="run",
    )
    revision = hashlib.sha256(body).hexdigest()
    meta = {
        "run_id": "run",
        "attempt": 1,
        "record_count": 1,
        "jsonl_size": len(body),
        "jsonl_sha256": revision,
        "destination_receipts": {
            "snapshot": _destination_receipts(store)["snapshot"],
        },
    }

    with pytest.raises(OSError, match="coverage proof"):
        store.record_destination_receipt(
            "email_classifier", meta, snapshot_body=body,
            destination_body=b"{}\n",
        )


def test_destination_consumer_failure_does_not_clear_gap(tmp_path, monkeypatch):
    store = cc.CoverageStore(tmp_path / "c.json")
    store.publish_current_run_id("run")
    store.record(
        cc.ConnectorRun(
            "gmail", 0, 0, [], None, [], elapsed=0.0,
            window_start="2026-10-01T00:00:00Z",
            window_end="2026-10-02T00:00:00Z",
            coverage_gap="explicit gap 2026-10-01T00:00:00Z to 2026-10-02T00:00:00Z",
            scope_revision="scope-a",
        ), run_id="run",
    )
    monkeypatch.setattr(
        "lib.state_writer.write_atomic",
        lambda *_args, **_kwargs: SimpleNamespace(success=False),
    )
    meta = {
        "run_id": "run",
        "destination_receipts": {
            "snapshot": _destination_receipts(
                store, start="2026-10-01T00:00:00Z",
                end="2026-10-02T00:00:00Z", run_id="run",
            )["snapshot"]
        },
    }
    body = _bind_receipt_evidence(store, meta)
    with pytest.raises(OSError, match="publication failed"):
        store.record_destination_receipt(
            "email_classifier",
            meta,
            snapshot_body=body,
            destination_body=b"{}\n",
        )
    assert "explicit gap" in (
        store.load()["connectors"]["gmail"]["last_run"]["coverage_gap"]
    )


def test_destination_receipt_refuses_untrusted_inputs(tmp_path):
    store = cc.CoverageStore(tmp_path / "c.json")
    store.publish_current_run_id("current")
    with pytest.raises(OSError, match="superseded"):
        store.record_destination_receipt(
            "email_classifier",
            {"run_id": "old", "destination_receipts": {"snapshot": {}}},
        )
    with pytest.raises(OSError, match="bound intervals"):
        store.record_destination_receipt(
            "email_classifier",
            {"run_id": "current", "destination_receipts": {"snapshot": {}}},
        )
    snapshot = {
        "run_id": "current",
        "intervals": [{
            "connector": "google_calendar",
            "run_id": "current",
        }],
    }
    assert store.record_destination_receipt(
        "email_classifier",
        {"run_id": "current", "destination_receipts": {"snapshot": snapshot}},
    ) is False


def test_destination_receipt_rechecks_run_and_refuses_unbound_interval(
    tmp_path, monkeypatch,
):
    store = cc.CoverageStore(tmp_path / "c.json")
    store.publish_current_run_id("current")
    meta = {
        "run_id": "current",
        "destination_receipts": {
            "snapshot": {
                "intervals": [{"connector": None, "run_id": "current"}],
            }
        },
    }
    assert store.record_destination_receipt("email_classifier", meta) is False
    meta["destination_receipts"]["snapshot"]["intervals"][0]["connector"] = "gmail"
    store.record(
        cc.ConnectorRun(
            "gmail", 0, 0, [], None, [], elapsed=0.0,
            window_start="2026-10-01T00:00:00Z",
            window_end="2026-10-02T00:00:00Z",
            scope_revision="scope-a",
        ),
        run_id="current",
    )
    body = _bind_receipt_evidence(store, meta)
    reads = iter(["current", "newer"])
    monkeypatch.setattr(store, "require_consistent_run", lambda: next(reads))
    with pytest.raises(OSError, match="became superseded"):
        store.record_destination_receipt(
            "email_classifier",
            meta,
            snapshot_body=body,
            destination_body=b"{}\n",
        )


def test_untrusted_marker_blocks_ledger_reads_and_writes(tmp_path):
    store = cc.CoverageStore(tmp_path / "c.json")
    store.untrusted_path().write_text("untrusted", encoding="utf-8")
    with pytest.raises(OSError, match="untrusted"):
        store.load()
    with pytest.raises(OSError, match="untrusted"):
        store.record(cc.ConnectorRun("gmail", 0, 0, [], None, [], 0.0))


def test_bad_run_marker_json_is_rejected_for_writes(tmp_path):
    store = cc.CoverageStore(tmp_path / "c.json")
    store.run_record_path().write_text("{bad", encoding="utf-8")
    with pytest.raises(OSError, match="markers disagree"):
        store.require_consistent_run()


def test_verified_interval_merges_concurrent_keys_without_loss(tmp_path):
    store = cc.CoverageStore(tmp_path / "c.json")
    store.publish_current_run_id("merge-run")
    for connector, run_id in (("gmail", "merge-run"), ("google_drive", "merge-run")):
        store.record(
            cc.ConnectorRun(
                connector, 0, 0, [], None, [], elapsed=0.0,
                window_start="2026-10-01T00:00:00Z",
                window_end="2026-10-02T00:00:00Z",
                coverage_gap="explicit gap 2026-10-01T00:00:00Z to 2026-10-02T00:00:00Z",
                scope_revision="scope-a",
            ), run_id=run_id,
        )
    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(
            lambda item: store.apply_verified_interval(
                item[0],
                window_start="2026-10-01T00:00:00Z",
                window_end="2026-10-02T00:00:00Z",
                scope_revision="scope-a",
                destination_receipts=_destination_receipts(
                    store,
                    connector=item[0],
                    start="2026-10-01T00:00:00Z",
                    end="2026-10-02T00:00:00Z",
                    run_id=item[1],
                ),
                run_id=item[1],
            ),
            (("gmail", "merge-run"), ("google_drive", "merge-run")),
        ))
    assert results == [True, True]
    data = store.load()["connectors"]
    assert data["gmail"]["last_run"]["coverage_gap"] == ""
    assert data["google_drive"]["last_run"]["coverage_gap"] == ""


def test_verified_interval_receipt_is_bound_to_connector_and_installation(tmp_path):
    store = cc.CoverageStore(tmp_path / "c.json")
    store.publish_current_run_id("run")
    receipt = _destination_receipts(
        store,
        connector="gmail",
        start="2026-10-01T00:00:00Z",
        end="2026-10-02T00:00:00Z",
        run_id="run",
    )
    store.record(
        cc.ConnectorRun(
            "google_drive", 0, 0, [], None, [], elapsed=0.0,
            window_start="2026-10-01T00:00:00Z",
            window_end="2026-10-02T00:00:00Z",
            coverage_gap="explicit gap 2026-10-01T00:00:00Z to 2026-10-02T00:00:00Z",
            scope_revision="scope-a",
        ), run_id="run",
    )
    assert not store.apply_verified_interval(
        "google_drive",
        window_start="2026-10-01T00:00:00Z",
        window_end="2026-10-02T00:00:00Z",
        scope_revision="scope-a",
        destination_receipts=receipt,
        run_id="run",
    )
    approved = _destination_receipts(
        store,
        connector="google_drive",
        start="2026-10-01T00:00:00Z",
        end="2026-10-02T00:00:00Z",
        run_id="run",
    )
    approved["snapshot"]["disposition"] = "no_change"
    assert store.apply_verified_interval(
        "google_drive",
        window_start="2026-10-01T00:00:00Z",
        window_end="2026-10-02T00:00:00Z",
        scope_revision="scope-a",
        destination_receipts=approved,
        run_id="run",
    )


def test_coverage_writers_refuse_corrupt_store(tmp_path):
    store = cc.CoverageStore(tmp_path / "c.json")
    store.path.parent.mkdir(parents=True, exist_ok=True)
    store.path.write_text("{broken", encoding="utf-8")
    with pytest.raises(OSError, match="unreadable"):
        store.record(cc.ConnectorRun("gmail", 0, 0, [], None, [], 0.0))
    with pytest.raises(OSError, match="unreadable"):
        store.mark_current(["gmail"])
    assert store.path.read_text(encoding="utf-8") == "{broken"


def test_coverage_writers_refuse_invalid_structure_and_stale_run(
    tmp_path, monkeypatch,
):
    store = cc.CoverageStore(tmp_path / "c.json")
    store.path.write_text("[]", encoding="utf-8")
    with pytest.raises(OSError, match="structure"):
        store.record(cc.ConnectorRun("gmail", 0, 0, [], None, [], 0.0))
    store.path.unlink()
    store.publish_current_run_id("current")
    with pytest.raises(OSError, match="stale run"):
        store.record(
            cc.ConnectorRun("gmail", 0, 0, [], None, [], 0.0),
            run_id="older",
        )


def test_superseded_runs_cannot_mark_current_or_apply_interval(tmp_path):
    store = cc.CoverageStore(tmp_path / "c.json")
    store.publish_current_run_id("older")
    store.record(
        cc.ConnectorRun(
            "gmail", 0, 0, [], None, [], elapsed=0.0,
            window_start="2026-10-01T00:00:00Z",
            window_end="2026-10-02T00:00:00Z",
            coverage_gap="explicit gap 2026-10-01T00:00:00Z to 2026-10-02T00:00:00Z",
            scope_revision="scope-a",
        ), run_id="older",
    )
    store.publish_current_run_id(
        "newer", expected_claim=("older", 1)
    )
    before = store.path.read_bytes()
    store.mark_current({"gmail": []}, run_id="older")
    assert not store.apply_verified_interval(
        "gmail",
        window_start="2026-10-01T00:00:00Z",
        window_end="2026-10-02T00:00:00Z",
        scope_revision="scope-a",
        destination_receipts=_destination_receipts(
            store, start="2026-10-01T00:00:00Z",
            end="2026-10-02T00:00:00Z", run_id="older",
        ),
        run_id="older",
    )
    assert store.path.read_bytes() == before


def test_coverage_writers_reject_disagreeing_run_markers(tmp_path):
    store = cc.CoverageStore(tmp_path / "c.json")
    store.publish_current_run_id("old")
    store.expected_run_record_path().write_text(
        json.dumps({"run_id": "new"}), encoding="utf-8"
    )
    with pytest.raises(OSError, match="markers disagree"):
        store.record(cc.ConnectorRun("gmail", 0, 0, [], None, [], 0.0))
    with pytest.raises(OSError, match="markers disagree"):
        store.mark_current(["gmail"])
    with pytest.raises(OSError, match="markers disagree"):
        store.apply_verified_interval(
            "gmail",
            window_start="2026-10-01T00:00:00Z",
            window_end="2026-10-02T00:00:00Z",
            scope_revision="scope",
            destination_receipts={},
            run_id="old",
        )


def test_coverage_publication_fence_fails_closed_after_bounded_retry(
    tmp_path, monkeypatch,
):
    times = iter([0.0, 0.0, 3.0])
    monkeypatch.setattr(cc, "publication_fence",
                        lambda *_args, **_kwargs: (_ for _ in ()).throw(
                            cc.SessionBusy("busy")
                        ))
    monkeypatch.setattr(cc.time, "monotonic", lambda: next(times))
    with pytest.raises(cc.SessionBusy):
        with cc._coverage_publication_fence(tmp_path / "c.json"):
            pass


def test_coverage_replace_retry_and_readback_are_fail_closed(tmp_path, monkeypatch):
    store = cc.CoverageStore(tmp_path / "c.json")
    real_replace = cc.os.replace
    attempts = 0

    def retry_once(source, destination):
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            raise PermissionError("synthetic contention")
        return real_replace(source, destination)

    monkeypatch.setattr(cc.os, "replace", retry_once)
    store.record(cc.ConnectorRun("gmail", 1, 0, [], None, [], 0.0))
    assert attempts == 2

    real_read = Path.read_text
    monkeypatch.setattr(
        Path,
        "read_text",
        lambda path, *args, **kwargs: (
            "{}"
            if path == store.path
            else real_read(path, *args, **kwargs)
        ),
    )
    with pytest.raises(OSError, match="readback mismatch"):
        store._write({"connectors": {}})
    monkeypatch.setattr(Path, "read_text", real_read)
    assert json.loads(store.path.read_text(encoding="utf-8"))["connectors"]


def test_failed_coverage_rollback_marks_ledger_untrusted(tmp_path, monkeypatch):
    store = cc.CoverageStore(tmp_path / "c.json")
    store.record(cc.ConnectorRun("gmail", 1, 0, [], None, [], 0.0))
    real_read = Path.read_text
    monkeypatch.setattr(
        Path, "read_text",
        lambda path, *args, **kwargs: "{}"
        if path == store.path else real_read(path, *args, **kwargs),
    )
    monkeypatch.setattr(
        "lib.state_writer.write_atomic",
        lambda *_args, **_kwargs: SimpleNamespace(success=False),
    )
    real_replace = cc.os.replace
    monkeypatch.setattr(
        cc.os, "replace",
        lambda source, destination: (
            real_replace(source, destination)
            if str(source).endswith(".tmp")
            else (_ for _ in ()).throw(OSError("synthetic rollback failure"))
        ),
    )
    with pytest.raises(OSError, match="marked untrusted|quarantine failed"):
        store._write({"connectors": {}})
    monkeypatch.setattr(Path, "read_text", real_read)
    assert not store.untrusted_path().exists()


def test_all_coverage_writers_merge_under_exclusive_fence(tmp_path):
    store = cc.CoverageStore(tmp_path / "c.json")
    with ThreadPoolExecutor(max_workers=3) as pool:
        futures = [
            pool.submit(
                store.record,
                cc.ConnectorRun(
                    "gmail", 1, 0, [], None, [], elapsed=0.0,
                ),
                "2026-10-01T00:00:00Z",
                "gmail-run",
            ),
            pool.submit(
                store.record,
                cc.ConnectorRun(
                    "google_drive", 1, 0, [], None, [], elapsed=0.0,
                ),
                "2026-10-01T00:00:00Z",
                "drive-run",
            ),
            pool.submit(store.mark_current, ["gmail", "google_drive"]),
        ]
        for future in futures:
            future.result()
    data = store.load()
    assert set(data["connectors"]) == {"gmail", "google_drive"}
    assert set(data["current_run"]["inventory"]) == {"gmail", "google_drive"}


def test_missing_marker_after_failed_publication_never_claims_complete(
    tmp_path, monkeypatch,
):
    from lib.state_writer import write_atomic

    store = cc.CoverageStore(tmp_path / "c.json")
    store.publish_current_run_id("synthetic-old")
    collector = cc.CoverageCollector(["gmail"])
    collector.add(cc.ConnectorRun("gmail", 0, 0, [], None, [], 1.0))
    from pipeline import _record_coverage
    _record_coverage(
        collector, store, at="2026-10-11T19:30:00Z", run_id="synthetic-old",
    )
    monkeypatch.setattr(
        "lib.state_writer.write_atomic",
        lambda path, content, **kwargs: (
            SimpleNamespace(success=False)
            if path == store.run_record_path()
            else write_atomic(path, content, **kwargs)
        ),
    )

    with pytest.raises(OSError, match="could not be published"):
        store.publish_current_run_id(
            "synthetic-new", expected_claim=("synthetic-old", 1)
        )

    assert json.loads(store.run_record_path().read_text()) == {
        "run_id": "synthetic-old",
        "attempt": 1,
    }
    assert store.current_run_id() is None
    line = cc.line_from_store(
        store, now="2026-10-11T20:00:00Z",
    )
    assert "all required sources checked" not in line


def test_line_from_store_without_any_fetch_never_claims_coverage(tmp_path):
    line = cc.line_from_store(cc.CoverageStore(tmp_path / "none.json"), now="2026-10-11T20:00:00Z")
    assert "no fetch recorded" in line
    assert "all required sources checked" not in line


def test_publish_current_run_id_is_atomic(tmp_path):
    store = cc.CoverageStore(tmp_path / "coverage.json")

    store.publish_current_run_id("synthetic-current")

    assert store.current_run_id() == "synthetic-current"
    assert not list(tmp_path.glob(".cov-run-*.tmp"))


def test_publish_current_run_id_refuses_competing_owner_and_attempt(tmp_path):
    store = cc.CoverageStore(tmp_path / "coverage.json")
    predecessor = store.current_run_claim()
    assert store.publish_current_run_id(
        "winner", attempt=2, expected_claim=predecessor
    )
    assert not store.publish_current_run_id(
        "stale", attempt=1, expected_claim=predecessor
    )
    assert store.current_run_claim() == ("winner", 2)
    assert store.publish_current_run_id(
        "winner", attempt=3, expected_claim=("winner", 2)
    )
    assert not store.publish_current_run_id(
        "winner", attempt=3, expected_claim=("winner", 3)
    )
    assert store.publish_current_run_id(
        "sequential", attempt=1, expected_claim=("winner", 3)
    )
    assert store.current_run_claim() == ("sequential", 1)


def test_release_current_run_id_preserves_foreign_claim_and_repairs_matching_partial(tmp_path):
    store = cc.CoverageStore(tmp_path / "coverage.json")
    assert store.release_current_run_id("old", 1)
    assert store.publish_current_run_id("old", 1)
    assert not store.release_current_run_id("foreign", 1)
    assert not store.release_current_run_id("old", 2)
    assert store.current_run_claim() == ("old", 1)
    store.run_record_path().unlink()
    assert store.release_current_run_id("old", 1)
    assert store.run_identity_state() is None
    assert store.release_current_run_id("old", 1)
    assert store.publish_current_run_id("new", 2)
    assert store.current_run_claim() == ("new", 2)


@pytest.mark.parametrize("content", ["not-json", "[]", '{"run_id":"old","attempt":0}'])
def test_release_current_run_id_refuses_corrupt_claim(tmp_path, content):
    store = cc.CoverageStore(tmp_path / "coverage.json")
    store.pending_run_record_path().write_text(content, encoding="utf-8")
    with pytest.raises(OSError, match="corrupt"):
        store.release_current_run_id("old", 1)
    assert store.pending_run_record_path().read_text(encoding="utf-8") == content


def test_release_current_run_id_refuses_invalid_identity(tmp_path):
    store = cc.CoverageStore(tmp_path / "coverage.json")
    for run_id, attempt in (("", 1), ("old", 0), ("old", True)):
        with pytest.raises(OSError, match="invalid"):
            store.release_current_run_id(run_id, attempt)


def test_release_current_run_id_refuses_unverified_removal(tmp_path, monkeypatch):
    store = cc.CoverageStore(tmp_path / "coverage.json")
    assert store.publish_current_run_id("old")
    target = store.run_record_path()
    original = Path.unlink

    def refuse(path, *args, **kwargs):
        if path == target:
            return
        return original(path, *args, **kwargs)

    monkeypatch.setattr(Path, "unlink", refuse)
    with pytest.raises(OSError, match="could not be released"):
        store.release_current_run_id("old", 1)
    assert target.exists()


@pytest.mark.parametrize("broken", ["partial", "corrupt"])
def test_publish_current_run_id_distinguishes_absent_from_broken(tmp_path, broken):
    store = cc.CoverageStore(tmp_path / "coverage.json")
    store.pending_run_record_path().write_text(
        "not-json" if broken == "corrupt" else '{"run_id":"pending"}',
        encoding="utf-8",
    )

    with pytest.raises(OSError, match="partial|corrupt|disagree"):
        store.publish_current_run_id("owner", expected_claim=None)


def test_competing_processes_only_one_claims_shared_predecessor(tmp_path):
    store = cc.CoverageStore(tmp_path / "coverage.json")
    gate = tmp_path / "go"
    output = tmp_path / "pipeline_output.jsonl"
    registry = tmp_path / "connectors.yaml"
    registry.write_text(json.dumps({
        "connectors": {"synthetic": {"enabled": True}},
        "authorization_sources": {"consent": {"granted": True}},
    }), encoding="utf-8")
    script = (
        "import json,sys,time\n"
        "from pathlib import Path\n"
        "sys.path.insert(0, r'%s')\n"
        "from lib.connector_coverage import CoverageStore\n"
        "import pipeline\n"
        "store=CoverageStore(Path(sys.argv[1])); gate=Path(sys.argv[2]); ready=Path(sys.argv[7])\n"
        "pipeline._CONNECTORS_YAML=Path(sys.argv[8]); cfg=pipeline.load_connectors_config()\n"
        "ready.write_text('ready'); deadline=time.monotonic()+30\n"
        "while not gate.exists() and time.monotonic()<deadline: time.sleep(0.001)\n"
        "if not gate.exists(): raise TimeoutError('release gate expired')\n"
        "run_id=sys.argv[3]; attempt=int(sys.argv[4]); ok=store.publish_current_run_id(run_id, attempt, expected_claim=None)\n"
        "if ok:\n"
        " frozen=pipeline._mark_pipeline_snapshot_pending(Path(sys.argv[6]), cfg, run_id, attempt, coverage_store=store)\n"
        " pipeline._write_pipeline_snapshot(Path(sys.argv[6]), [json.dumps({'owner':run_id})], 'complete', authorization_config=cfg, authorization_digest=frozen, connector_status={'synthetic':'complete'}, record_connectors=['synthetic'], destination_intervals=[{'connector':'synthetic','run_id':run_id,'installation':str(Path(sys.argv[6]).parent.resolve()),'window_start':'2030-01-01T00:00:00Z','window_end':'2030-01-02T00:00:00Z','scope_revision':'scope'}], run_id=run_id, attempt=attempt, coverage_store=store)\n"
        "Path(sys.argv[5]).write_text(json.dumps({'ok':ok,'claim':store.current_run_claim()}))\n"
    ) % str(Path(__file__).resolve().parents[2] / "scripts")
    outputs = [tmp_path / f"result-{i}.json" for i in range(2)]
    ready = [tmp_path / f"ready-{i}" for i in range(2)]
    children = []
    try:
        for i in range(2):
            children.append(subprocess.Popen([
                sys.executable, "-c", script, str(store.path), str(gate),
                f"owner-{i}", str(i + 1), str(outputs[i]), str(output),
                str(ready[i]), str(registry),
            ]))
        if not wait_for(lambda: all(path.exists() for path in ready), timeout=30):
            raise TimeoutError("publisher readiness deadline expired")
        gate.write_text("go", encoding="utf-8")
        assert all(child.wait(timeout=30) == 0 for child in children)
        results = [json.loads(path.read_text()) for path in outputs]
        assert sum(result["ok"] for result in results) == 1
        winner = next(result for result in results if result["ok"])
        assert tuple(winner["claim"]) == store.current_run_claim()
        assert json.loads(output.read_text())["owner"] == winner["claim"][0]
        metadata = json.loads(
            output.with_name(output.name + ".meta.json").read_text()
        )
        assert (metadata["run_id"], metadata["attempt"]) == tuple(winner["claim"])
    finally:
        for child in children:
            try:
                if child.poll() is None:
                    child.kill()
            except BaseException:
                pass
        for child in children:
            try:
                child.wait(timeout=5)
            except BaseException:
                pass


def test_partial_publisher_launch_failure_terminates_first_child(tmp_path):
    ready = tmp_path / "ready"
    script = (
        "import sys,time\n"
        "from pathlib import Path\n"
        "Path(sys.argv[1]).write_text('ready')\n"
        "time.sleep(30)\n"
    )
    children = []
    started = time.monotonic()
    def launch(number):
        if number == 2:
            raise OSError("synthetic launch failure")
        return subprocess.Popen([sys.executable, "-c", script, str(ready)])

    try:
        children.append(launch(1))
        if not wait_for(ready.exists, timeout=30):
            raise TimeoutError("first publisher did not start")
        started = time.monotonic()
        with pytest.raises(OSError, match="synthetic launch failure"):
            children.append(launch(2))
    finally:
        for child in children:
            try:
                if child.poll() is None:
                    child.kill()
            except BaseException:
                pass
        for child in children:
            try:
                child.wait(timeout=5)
            except BaseException:
                pass
    assert time.monotonic() - started < 7.0
    assert children[0].poll() is not None


def test_same_run_stale_attempt_cannot_replace_winning_publication(tmp_path):
    store = cc.CoverageStore(tmp_path / "coverage.json")
    gate = tmp_path / "go"
    registry = tmp_path / "connectors.yaml"
    registry.write_text(json.dumps({
        "connectors": {"synthetic": {"enabled": True}},
        "authorization_sources": {"consent": {"granted": True}},
    }), encoding="utf-8")
    output = tmp_path / "pipeline_output.jsonl"
    script = (
        "import json,sys,time,traceback\n"
        "from pathlib import Path\n"
        "sys.path.insert(0, r'%s')\n"
        "from lib.connector_coverage import CoverageStore, ConnectorRun, ScopeResult\n"
        "import pipeline\n"
        "store=CoverageStore(Path(sys.argv[1])); gate=Path(sys.argv[2])\n"
        "output=Path(sys.argv[3]); result=Path(sys.argv[4]); ready=Path(sys.argv[5])\n"
        "pipeline._CONNECTORS_YAML=Path(sys.argv[6]); cfg=pipeline.load_connectors_config()\n"
        "attempt=int(sys.argv[7])\n"
        "expected=None if attempt == 1 else ('owner-same', 1)\n"
        "claimed=store.publish_current_run_id('owner-same', attempt, expected_claim=expected)\n"
        "ready.write_text(json.dumps({'claimed':claimed,'claim':store.current_run_claim()}))\n"
        "deadline=time.monotonic()+30\n"
        "while not gate.exists() and time.monotonic()<deadline: time.sleep(0.001)\n"
        "try:\n"
        " if not claimed or not gate.exists(): raise TimeoutError('release gate expired')\n"
        " frozen=pipeline._mark_pipeline_snapshot_pending(output, cfg, 'owner-same', attempt, coverage_store=store)\n"
        " store.record(ConnectorRun('synthetic',0,0,[],None,[ScopeResult('scope','complete',0)],0.0,run_id='owner-same',window_start='2030-01-01T00:00:00Z',window_end='2030-01-02T00:00:00Z',scope_revision='scope'), run_id='owner-same', attempt=attempt)\n"
        " publication=pipeline._write_pipeline_snapshot(output,[json.dumps({'owner':'owner-same','attempt':attempt})],'complete',authorization_config=cfg,authorization_digest=frozen,connector_status={'synthetic':'complete'},record_connectors=['synthetic'],destination_intervals=[{'connector':'synthetic','run_id':'owner-same','installation':str(output.parent.resolve()),'window_start':'2030-01-01T00:00:00Z','window_end':'2030-01-02T00:00:00Z','scope_revision':'scope'}],run_id='owner-same',attempt=attempt,coverage_store=store)\n"
        " store.bind_run_snapshot(['synthetic'],run_id='owner-same',attempt=attempt,descriptor_sha256=publication['jsonl_sha256'])\n"
        " store.record_destination_receipt('synthetic_destination',publication,snapshot_body=publication['published_body'])\n"
        " result.write_text(json.dumps({'claimed':claimed,'succeeded':True,'attempt':attempt}))\n"
        "except BaseException as exc:\n"
        " quarantined=pipeline._quarantine_pipeline_snapshot(output,'owner-same',attempt,coverage_store=store)\n"
        " result.write_text(json.dumps({'claimed':claimed,'succeeded':False,'attempt':attempt,'error':str(exc),'quarantined':quarantined}))\n"
    ) % str(Path(__file__).resolve().parents[2] / "scripts")
    ready_one = tmp_path / "ready-one"
    result_one = tmp_path / "result-one"
    child_one = subprocess.Popen([
        sys.executable, "-c", script, str(store.path), str(gate), str(output),
        str(result_one), str(ready_one), str(registry), "1",
    ])
    children = [child_one]
    try:
        if not wait_for(lambda: ready_one.exists() and ready_one.read_text().strip(), timeout=30):
            raise TimeoutError("attempt one claim deadline expired")
        assert json.loads(ready_one.read_text())["claim"] == ["owner-same", 1]
        ready_two = tmp_path / "ready-two"
        result_two = tmp_path / "result-two"
        child_two = subprocess.Popen([
            sys.executable, "-c", script, str(store.path), str(gate),
            str(output), str(result_two), str(ready_two), str(registry), "2",
        ])
        children.append(child_two)
        if not wait_for(lambda: ready_two.exists() and ready_two.read_text().strip(), timeout=30):
            raise TimeoutError("attempt two claim deadline expired")
        assert json.loads(ready_two.read_text())["claim"] == ["owner-same", 2]
        gate.write_text("go", encoding="utf-8")
        assert all(child.wait(timeout=30) == 0 for child in children)
    finally:
        for child in children:
            try:
                if child.poll() is None:
                    child.kill()
            except BaseException:
                pass
        for child in children:
            try:
                child.wait(timeout=5)
            except BaseException:
                pass

    stale = json.loads(result_one.read_text())
    winner = json.loads(result_two.read_text())
    assert stale["succeeded"] is False
    assert stale["quarantined"] is False
    assert not output.with_suffix(output.suffix + ".held").exists()
    assert winner["succeeded"] is True
    assert json.loads(output.read_text())["attempt"] == 2
    metadata = json.loads(
        output.with_name(output.name + ".meta.json").read_text()
    )
    assert (metadata["run_id"], metadata["attempt"]) == ("owner-same", 2)
    last = store.load()["connectors"]["synthetic"]["last_run"]
    assert (last["run_id"], last["attempt"]) == ("owner-same", 2)
    assert last["descriptor_sha256"] == metadata["jsonl_sha256"]
    receipts = json.loads(store.destination_receipts_path("owner-same").read_text())
    assert receipts["synthetic_destination"]["run_id"] == "owner-same"


def test_publish_current_run_id_fails_closed(tmp_path, monkeypatch):
    store = cc.CoverageStore(tmp_path / "coverage.json")
    monkeypatch.setattr(
        "lib.state_writer.write_atomic",
        lambda *_args, **_kwargs: SimpleNamespace(success=False),
    )

    with pytest.raises(OSError, match="could not be published"):
        store.publish_current_run_id("synthetic-current")

    assert store.current_run_id() is None


def test_first_marker_failure_invalidates_previous_all_clear(tmp_path, monkeypatch):
    from lib.state_writer import write_atomic

    store = cc.CoverageStore(tmp_path / "coverage.json")
    store.publish_current_run_id("synthetic-old")
    collector = cc.CoverageCollector(["gmail"])
    collector.add(cc.ConnectorRun("gmail", 0, 0, [], None, [], 1.0))
    from pipeline import _record_coverage
    _record_coverage(
        collector, store, at="2026-10-11T19:30:00Z", run_id="synthetic-old",
    )
    calls = 0

    def fail_first(path, content, **kwargs):
        nonlocal calls
        calls += 1
        if calls == 2:
            return SimpleNamespace(success=False)
        return write_atomic(path, content, **kwargs)

    monkeypatch.setattr("lib.state_writer.write_atomic", fail_first)

    with pytest.raises(OSError, match="expected run identity"):
        store.publish_current_run_id(
            "synthetic-new", expected_claim=("synthetic-old", 1)
        )

    assert json.loads(store.run_record_path().read_text()) == {
        "run_id": "synthetic-new",
        "attempt": 1,
    }
    assert store.current_run_id() is None
    assert "all required sources checked" not in cc.line_from_store(
        store, now="2026-10-11T20:00:00Z",
    )


def test_all_marker_repairs_fail_run_and_reader_fail_closed(tmp_path, monkeypatch):
    from lib.state_writer import write_atomic
    import pipeline

    store = cc.CoverageStore(tmp_path / "coverage.json")
    store.publish_current_run_id("synthetic-old")
    collector = cc.CoverageCollector(["gmail"])
    collector.add(cc.ConnectorRun("gmail", 0, 0, [], None, [], 1.0))
    pipeline._record_coverage(
        collector, store, at="2026-10-11T19:30:00Z", run_id="synthetic-old",
    )

    def fail_markers(path, content, **kwargs):
        if path == store.pending_run_record_path():
            return write_atomic(path, content, **kwargs)
        return SimpleNamespace(success=False)

    monkeypatch.setattr("lib.state_writer.write_atomic", fail_markers)
    monkeypatch.setattr(
        Path, "unlink",
        lambda _self, **_kwargs: (_ for _ in ()).throw(
            OSError("synthetic unlink failure"),
        ),
    )

    monkeypatch.setenv("ARTHA_LOCAL_DIR", str(tmp_path))
    assert pipeline.run_pipeline(
        {"connectors": {"gmail": {"enabled": True, "fetch": {}}}},
        since="2026-10-11T19:30:00Z",
        managed=True,
    ) == 3

    assert "all required sources checked" not in cc.line_from_store(
        store, now="2026-10-11T20:00:00Z",
    )


def test_briefing_archive_reader_binds_saved_run_id(tmp_path, monkeypatch):
    from lib import briefing_archive

    captured = []
    monkeypatch.setattr(
        "lib.connector_coverage.line_from_store",
        lambda *_args, **kwargs: captured.append(kwargs.get("current_run_id"))
        or "Coverage: incomplete: current run selection not verified.",
    )
    monkeypatch.setattr(briefing_archive, "_run_injection_check", lambda *_args: False)
    monkeypatch.setattr(briefing_archive, "_run_pii_warning", lambda *_args: None)
    monkeypatch.setattr(briefing_archive, "_BRIEFINGS_DIR", tmp_path)
    monkeypatch.setattr(briefing_archive, "_write_audit_event", lambda *_args: None)

    result = briefing_archive.save(
        "Synthetic briefing.", source="interactive_cli",
        session_id="synthetic-current",
    )

    assert result["status"] == "ok"
    assert captured == ["synthetic-current"]
    assert "all required sources checked" not in Path(result["path"]).read_text()


def test_briefing_archive_without_session_replaces_old_all_clear(tmp_path, monkeypatch):
    from lib import briefing_archive

    monkeypatch.setattr(briefing_archive, "_run_injection_check", lambda *_args: False)
    monkeypatch.setattr(briefing_archive, "_run_pii_warning", lambda *_args: None)
    monkeypatch.setattr(briefing_archive, "_BRIEFINGS_DIR", tmp_path)
    monkeypatch.setattr(briefing_archive, "_write_audit_event", lambda *_args: None)

    result = briefing_archive.save(
        "Coverage: all required sources checked.\n\nSynthetic briefing.",
        source="interactive_cli",
        session_id=None,
    )

    assert result["status"] == "ok"
    saved = Path(result["path"]).read_text()
    assert "Coverage: unverified" in saved
    assert "all required sources checked" not in saved
    assert "session_id:" not in saved


def test_briefing_archive_verification_failure_replaces_old_all_clear(
    tmp_path, monkeypatch,
):
    from lib import briefing_archive

    monkeypatch.setattr(
        "lib.connector_coverage.line_from_store",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(
            OSError("synthetic coverage read failure"),
        ),
    )
    monkeypatch.setattr(briefing_archive, "_run_injection_check", lambda *_args: False)
    monkeypatch.setattr(briefing_archive, "_run_pii_warning", lambda *_args: None)
    monkeypatch.setattr(briefing_archive, "_BRIEFINGS_DIR", tmp_path)
    monkeypatch.setattr(briefing_archive, "_write_audit_event", lambda *_args: None)

    result = briefing_archive.save(
        "Coverage: all required sources checked.\n\nSynthetic briefing.",
        source="interactive_cli",
        session_id="synthetic-current",
    )

    saved = Path(result["path"]).read_text()
    assert result["status"] == "ok"
    assert "Coverage: unverified" in saved
    assert "all required sources checked" not in saved


def test_legacy_archive_replaces_every_coverage_header_on_verification_failure(tmp_path, monkeypatch):
    from lib import briefing_archive

    monkeypatch.setattr("lib.connector_coverage.line_from_store",
                        lambda **_kwargs: (_ for _ in ()).throw(OSError("synthetic")))
    monkeypatch.setattr(briefing_archive, "_run_injection_check", lambda *_args: False)
    monkeypatch.setattr(briefing_archive, "_run_pii_warning", lambda *_args: None)
    monkeypatch.setattr(briefing_archive, "_BRIEFINGS_DIR", tmp_path)
    monkeypatch.setattr(briefing_archive, "_write_audit_event", lambda *_args: None)
    body = (
        "Coverage: all required sources checked.\n"
        "Coverage (fetched 2d): all required sources checked (applicable scopes only).\n"
        "Coverage: unrelated stale header\n"
        "Coverage (fetched 1d): another stale header\n"
        "Synthetic briefing.\n"
    )
    result = briefing_archive.save(body, source="interactive_cli", session_id="synthetic-current")
    assert result["status"] == "ok"
    saved = Path(result["path"]).read_text()
    assert saved.count("Coverage: unverified") == 4
    assert "all required sources checked" not in saved
    assert "stale header" not in saved


def test_ensure_coverage_line_inserted_once():
    from lib.briefing_archive import ensure_coverage_line
    text = "ARTHA · Sunday\n\nNothing urgent.\n"
    out = ensure_coverage_line(text, "Coverage: all required sources checked.")
    assert out.splitlines()[0].startswith("Coverage:")
    assert ensure_coverage_line(out, "Coverage: other.") == out


def test_ensure_coverage_line_keeps_frontmatter_first():
    from lib.briefing_archive import ensure_coverage_line
    text = "---\ndate: 2026-10-11\n---\n\nBody\n"
    out = ensure_coverage_line(text, "Coverage: x.")
    assert out == "---\ndate: 2026-10-11\n---\nCoverage: x.\n\nBody\n"


def test_ensure_coverage_line_replaces_with_literal_windows_path():
    from lib.briefing_archive import ensure_coverage_line

    text = "Coverage: all required sources checked.\n\nSynthetic body.\n"
    line = r"Coverage: unavailable (C:\Users\example\scope); no all-clear."

    out = ensure_coverage_line(text, line, replace_existing=True)

    assert out == f"{line}\n\nSynthetic body.\n"


def _rl6_store(tmp_path):
    store = cc.CoverageStore(tmp_path / "c.json")
    store.publish_current_run_id("run")
    store.record(
        cc.ConnectorRun(
            "gmail", 0, 0, [], None, [], elapsed=0.0,
            window_start="2026-10-01T00:00:00Z",
            window_end="2026-10-02T00:00:00Z",
            coverage_gap="explicit gap 2026-10-01T00:00:00Z to 2026-10-02T00:00:00Z",
            scope_revision="scope-a",
        ), run_id="run",
    )
    store.bind_run_snapshot(
        ["gmail"], run_id="run", attempt=1,
        descriptor_sha256=hashlib.sha256(b"rl6").hexdigest(),
    )
    return store


@pytest.mark.parametrize("field,value", [
    ("attempt", 2),
    ("snapshot_sha256", hashlib.sha256(b"other").hexdigest()),
    ("attempt", None),
    ("snapshot_sha256", None),
], ids=["other-attempt", "other-snapshot", "no-attempt", "no-snapshot"])
def test_rl6_receipts_must_match_run_attempt_and_snapshot_hash(tmp_path, field, value):
    store = _rl6_store(tmp_path)
    args = dict(
        window_start="2026-10-01T00:00:00Z", window_end="2026-10-02T00:00:00Z",
        scope_revision="scope-a", run_id="run",
    )
    good = _destination_receipts(
        store, start=args["window_start"], end=args["window_end"], run_id="run",
    )
    stale = {name: dict(receipt) for name, receipt in good.items()}
    stale["email_classifier"][field] = value

    assert not store.apply_verified_interval("gmail", destination_receipts=stale, **args)
    assert store.apply_verified_interval("gmail", destination_receipts=good, **args)
