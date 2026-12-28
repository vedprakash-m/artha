import json
import os
import sqlite3
import time
from contextlib import contextmanager
from pathlib import Path

import pytest

import action_queue
import email_classifier
import pipeline
from lib import connector_coverage as cc
from lib import local_paths
from tests.catchup_core.calendar_publication import publish_snapshot

ARTHA_TEST_OWNER = {"requirements": ["RA-05", "RA-08", "RA-09", "RA-16"]}


def _snapshot(tmp_path, monkeypatch):
    local = tmp_path / "local"
    monkeypatch.setenv("ARTHA_LOCAL_DIR", str(local))
    cfg = {"connectors": {"gmail": {"enabled": True}}}
    output = local / "pipeline_output.jsonl"
    publish_snapshot(output, ['{"id":"mail","source":"gmail","subject":"x"}'],
                     config=cfg, connector_status={"gmail": "complete"},
                     record_connectors=["gmail"], bind=True)
    return output, local, cfg


def test_rl14_classifier_refuses_same_basename_outside_machine_local(
    tmp_path, monkeypatch, isolated_connector_registry,
):
    output, local, _cfg = _snapshot(tmp_path, monkeypatch)
    target = tmp_path / "other" / "classified.jsonl"
    target.parent.mkdir()
    assert email_classifier.main(["--input", str(output), "--output", str(target)]) == 3
    assert not target.exists()
    approved = local / "classified.jsonl"
    assert email_classifier.main(["--input", str(output), "--output", str(approved)]) == 0
    assert json.loads(approved.read_bytes())["id"] == "mail"
    def inaccessible(*_args):
        raise OSError("synthetic")
    monkeypatch.setattr(email_classifier.os.path, "samefile", inaccessible)
    assert email_classifier.main(["--input", str(output), "--output", str(approved)]) == 3


def test_rl14_classifier_refuses_linked_destination(
    tmp_path, monkeypatch, isolated_connector_registry,
):
    output, local, _cfg = _snapshot(tmp_path, monkeypatch)
    outside = tmp_path / "other"
    outside.mkdir()
    link = local / "redirect"
    if os.name == "nt":
        import subprocess
        subprocess.run(["cmd", "/c", "mklink", "/J", str(link), str(outside)],
                       check=True, capture_output=True)
    else:
        link.symlink_to(outside, target_is_directory=True)
    target = link / "classified.jsonl"
    assert email_classifier.main(["--input", str(output), "--output", str(target)]) == 3
    assert not list(outside.iterdir())


@pytest.mark.parametrize("missing", ["coverage", "bounds"])
def test_rl4c_reader_refuses_missing_window_evidence(
    tmp_path, monkeypatch, isolated_connector_registry, missing,
):
    output, _local, cfg = _snapshot(tmp_path, monkeypatch)
    store = cc.CoverageStore()
    data = store.load()
    if missing == "coverage":
        data["connectors"]["gmail"].pop("last_run")
    else:
        data["connectors"]["gmail"]["last_run"].pop("window_start")
    store._write(data)
    assert local_paths.read_pipeline_snapshot(output, authorization_config=cfg, current_run_id="run") == []
    assert local_paths.pipeline_snapshot_was_refused(output)


def test_rl4c_reader_refuses_previous_attempt_of_same_run(
    tmp_path, monkeypatch, isolated_connector_registry,
):
    output, _local, cfg = _snapshot(tmp_path, monkeypatch)
    store = cc.CoverageStore()
    assert store.publish_current_run_id("run", attempt=2, expected_claim=("run", 1))
    publish_snapshot(output, ['{"id":"mail","source":"gmail","subject":"x"}'],
                     config=cfg, attempt=2, connector_status={"gmail": "complete"},
                     record_connectors=["gmail"])
    assert local_paths.read_pipeline_snapshot(output, authorization_config=cfg, current_run_id="run") == []
    assert local_paths.pipeline_snapshot_was_refused(output)


def test_rl9c_held_source_lock_bounds_legacy_migration(tmp_path, monkeypatch):
    source = tmp_path / "legacy.db"
    destination = tmp_path / "local.db"
    with sqlite3.connect(source) as db:
        db.execute("CREATE TABLE legacy(value TEXT)")
        db.execute("INSERT INTO legacy VALUES ('synthetic')")
    locker = sqlite3.connect(source, isolation_level=None)
    locker.execute("BEGIN EXCLUSIVE")
    started = time.monotonic()
    try:
        with pytest.raises(TimeoutError, match="deadline expired"):
            action_queue._migrate_legacy_database(source, destination, deadline=started + 0.2)
        elapsed = time.monotonic() - started
        assert 0.15 <= elapsed < 0.8
    finally:
        locker.rollback()
        locker.close()
    assert not destination.exists()
    assert not list(tmp_path.glob(".actions-migrate-*"))
    with sqlite3.connect(source) as db:
        assert db.execute("SELECT value FROM legacy").fetchone() == ("synthetic",)
    def backup_failure(*_args, **_kwargs):
        raise sqlite3.OperationalError("synthetic backup failure")
    monkeypatch.setattr(action_queue._DeadlineConnection, "backup", backup_failure)
    with pytest.raises(sqlite3.OperationalError, match="synthetic backup failure"):
        action_queue._migrate_legacy_database(source, destination, deadline=time.monotonic() + 10)
    assert not destination.exists()


def test_rl9c_integrity_check_refreshes_busy_timeout_before_statement(tmp_path, monkeypatch):
    source = tmp_path / "legacy.db"
    destination = tmp_path / "local.db"
    with sqlite3.connect(source) as db:
        db.execute("CREATE TABLE legacy(value TEXT)")
    observed = []
    failure = [None]
    original = action_queue.sqlite3.connect

    class TrackingConnection(action_queue._DeadlineConnection):
        def execute(self, sql, parameters=()):
            if sql == "PRAGMA integrity_check":
                observed.append(super().execute("PRAGMA busy_timeout").fetchone()[0])
                if failure[0] == "bad":
                    return super().execute("SELECT 'bad'")
                if failure[0] == "rollback":
                    super().execute("BEGIN")
                    raise sqlite3.OperationalError("synthetic integrity failure")
            return super().execute(sql, parameters)

    def connect(*args, **kwargs):
        kwargs["factory"] = TrackingConnection
        return original(*args, **kwargs)

    monkeypatch.setattr(action_queue.sqlite3, "connect", connect)
    # More than the 50 ms that the connection was opened with: the statement got the time still left.
    action_queue._migrate_legacy_database(source, destination, deadline=time.monotonic() + 10)
    assert observed and 50 < observed[0] <= 10_000
    failure[0] = "bad"
    failed = tmp_path / "failed.db"
    with pytest.raises(sqlite3.DatabaseError, match="integrity check failed"):
        action_queue._migrate_legacy_database(source, failed, deadline=time.monotonic() + 10)
    assert not failed.exists()
    failure[0] = "rollback"
    with pytest.raises(sqlite3.OperationalError, match="synthetic integrity failure"):
        action_queue._migrate_legacy_database(source, failed, deadline=time.monotonic() + 10)
    assert not failed.exists()


def test_rl4d_reader_refuses_record_source_without_interval(tmp_path, monkeypatch, isolated_connector_registry):
    local = tmp_path / "local"
    monkeypatch.setenv("ARTHA_LOCAL_DIR", str(local))
    cfg = {"connectors": {"gmail": {"enabled": True}, "source_b": {"enabled": True}}}
    output = local / "pipeline_output.jsonl"
    publication = publish_snapshot(
        output, ['{"id":"first","source":"gmail"}', '{"id":"second","source":"source_b"}'],
        config=cfg, connector_status={"gmail": "complete", "source_b": "complete"},
        record_connectors=["gmail", "source_b"], bind=True,
    )
    assert local_paths.read_pipeline_snapshot(output, authorization_config=cfg, current_run_id="run")
    meta_path = local_paths.pipeline_snapshot_meta_path(output)
    meta = json.loads(meta_path.read_text())
    meta["destination_receipts"]["snapshot"]["intervals"] = [
        item for item in meta["destination_receipts"]["snapshot"]["intervals"]
        if item["connector"] == "gmail"
    ]
    meta["plan_revision"] = local_paths._pipeline_plan_revision({
        "gmail": (meta["window_start"], meta["window_end"], "scope", ""),
    })
    meta_path.write_text(json.dumps(meta))
    assert publication["record_connectors"] == ["gmail", "source_b"]
    assert local_paths.read_pipeline_snapshot(output, authorization_config=cfg, current_run_id="run") == []
    assert local_paths.pipeline_snapshot_was_refused(output)
    meta["record_connectors"] = ["gmail", "gmail"]
    meta_path.write_text(json.dumps(meta))
    assert local_paths.read_pipeline_snapshot(output, authorization_config=cfg, current_run_id="run") == []
    assert local_paths.pipeline_snapshot_was_refused(output)
    assert not local_paths.pipeline_snapshot_coverage_matches({}, {})
    meta["destination_receipts"]["snapshot"]["intervals"] = [None]
    assert not local_paths.pipeline_snapshot_coverage_matches(meta, {})
    meta["destination_receipts"]["snapshot"]["intervals"] = [{}]
    assert not local_paths.pipeline_snapshot_coverage_matches(meta, {})


def test_rl4d_reader_refuses_coverage_snapshot_hash_mismatch(tmp_path, monkeypatch, isolated_connector_registry):
    output, _local, cfg = _snapshot(tmp_path, monkeypatch)
    store = cc.CoverageStore()
    data = store.load()
    data["connectors"]["gmail"]["last_run"]["descriptor_sha256"] = "0" * 64
    store._write(data)
    assert local_paths.read_pipeline_snapshot(output, authorization_config=cfg, current_run_id="run") == []
    assert local_paths.pipeline_snapshot_was_refused(output)


@pytest.mark.parametrize("existing", [False, True])
@pytest.mark.parametrize("change", ["initial", "after_read"])
def test_rl4d_classifier_refuses_unbound_input_before_write(
    tmp_path, monkeypatch, isolated_connector_registry, existing, change,
):
    output, local, _cfg = _snapshot(tmp_path, monkeypatch)
    target = local / "classified.jsonl"
    sentinel = b"untouched\n"
    if existing:
        target.write_bytes(sentinel)
    store = cc.CoverageStore()

    def unbind():
        data = store.load()
        data["connectors"]["gmail"]["last_run"].pop("descriptor_sha256")
        store._write(data)

    if change == "initial":
        unbind()
    else:
        original = email_classifier.classify_records

        def classify(records):
            original(records)
            unbind()

        monkeypatch.setattr(email_classifier, "classify_records", classify)
    assert email_classifier.main(["--input", str(output), "--output", str(target)]) == 3
    assert target.read_bytes() == sentinel if existing else not target.exists()


def test_rl14b_classifier_refuses_hard_link_to_unrelated_file(tmp_path, monkeypatch, isolated_connector_registry):
    output, local, _cfg = _snapshot(tmp_path, monkeypatch)
    target = local / "classified.jsonl"
    unrelated = tmp_path / "unrelated"
    unrelated.write_bytes(b"sentinel\n")
    os.link(unrelated, target)
    assert target.stat().st_nlink > 1
    assert email_classifier.main(["--input", str(output), "--output", str(target)]) == 3
    assert target.read_bytes() == unrelated.read_bytes() == b"sentinel\n"
    original = Path.lstat

    def inaccessible(path, *args, **kwargs):
        if path == target:
            raise PermissionError("synthetic")
        return original(path, *args, **kwargs)

    monkeypatch.setattr(Path, "lstat", inaccessible)
    assert not email_classifier._destination_file_safe(target)


def test_rl14b_classifier_refuses_symlink_to_approved_file(tmp_path, monkeypatch, isolated_connector_registry):
    output, local, _cfg = _snapshot(tmp_path, monkeypatch)
    approved = local / "classified.jsonl"
    approved.write_bytes(b"sentinel\n")
    alias = tmp_path / "classified.jsonl"
    if os.name == "nt":
        import subprocess
        subprocess.run(["cmd", "/c", "mklink", "/J", str(tmp_path / "alias"), str(local)],
                       check=True, capture_output=True)
        alias = tmp_path / "alias" / "classified.jsonl"
    else:
        alias.symlink_to(approved)
    assert email_classifier.main(["--input", str(output), "--output", str(alias)]) == 3
    assert approved.read_bytes() == b"sentinel\n"
    unrelated = tmp_path / "unrelated"
    original = cc._coverage_publication_fence

    @contextmanager
    def linked(path):
        with original(path):
            os.link(approved, unrelated)
            yield

    monkeypatch.setattr(cc, "_coverage_publication_fence", linked)
    assert email_classifier.main(["--input", str(output), "--output", str(approved)]) == 3
    assert approved.read_bytes() == unrelated.read_bytes() == b"sentinel\n"


def test_rl4e_failed_coverage_persistence_cannot_bind_retry_to_prior_attempt(
    tmp_path, monkeypatch, isolated_connector_registry,
):
    local = tmp_path / "local"
    monkeypatch.setenv("ARTHA_LOCAL_DIR", str(local))
    cfg = {"connectors": {"gmail": {"enabled": True}}}
    store = cc.CoverageStore()
    assert store.publish_current_run_id("run", 1)
    collector = cc.CoverageCollector(["gmail"])
    collector.add(cc.ConnectorRun(
        "gmail", 1, 0, [], None, [cc.ScopeResult("mailbox", "complete", 1)], 0.0,
        window_start="2030-01-01T00:00:00Z", window_end="2030-01-02T00:00:00Z",
        scope_revision="scope",
    ))
    original_mark = store.mark_current

    def failed_mark(*_args, **_kwargs):
        raise OSError("synthetic attempt-one persistence failure")

    monkeypatch.setattr(store, "mark_current", failed_mark)
    assert "persistence not verified" in pipeline._record_coverage(
        collector, store, run_id="run", attempt=1,
    )
    monkeypatch.setattr(store, "mark_current", original_mark)
    assert store.load()["connectors"]["gmail"]["last_run"]["attempt"] == 1
    assert store.publish_current_run_id("run", 2, expected_claim=("run", 1))

    def failed_record(*_args, **_kwargs):
        raise OSError("synthetic retry persistence failure")

    monkeypatch.setattr(store, "record", failed_record)
    assert "persistence not verified" in pipeline._record_coverage(
        collector, store, run_id="run", attempt=2,
    )
    assert store.load()["connectors"]["gmail"]["last_run"]["attempt"] == 1
    output = local / "pipeline_output.jsonl"
    publication = publish_snapshot(
        output, ['{"id":"retry","source":"gmail","subject":"x"}'], config=cfg, attempt=2,
        connector_status={"gmail": "complete"}, record_connectors=["gmail"],
    )
    binding_error = None
    try:
        store.bind_run_snapshot(
            ["gmail"], run_id="run", attempt=2,
            descriptor_sha256=publication["jsonl_sha256"],
        )
    except OSError as exc:
        binding_error = str(exc)
    target = local / "classified.jsonl"
    assert email_classifier.main(["--input", str(output), "--output", str(target)]) == 3
    assert not target.exists()
    assert binding_error is not None and "attempt" in binding_error
    assert store.load()["connectors"]["gmail"]["last_run"]["attempt"] == 1
    assert store.load()["connectors"]["gmail"]["history"][-1]["attempt"] == 1
    data = store.load()
    data["connectors"]["gmail"]["last_run"].pop("attempt")
    store._write(data)
    with pytest.raises(OSError, match="attempt"):
        store.bind_run_snapshot(
            ["gmail"], run_id="run", attempt=2,
            descriptor_sha256=publication["jsonl_sha256"],
        )
    assert "attempt" not in store.load()["connectors"]["gmail"]["last_run"]
