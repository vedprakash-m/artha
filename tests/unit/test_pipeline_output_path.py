"""WP-03 / P1: plaintext pipeline output never lands in the synced workspace."""
from __future__ import annotations

import os
import stat
import shutil
import sys
import json
from pathlib import Path

import pytest

SCRIPTS = Path(__file__).resolve().parents[2] / "scripts"

import pipeline  # noqa: E402
from lib import local_paths  # noqa: E402
from tests.catchup_core.calendar_publication import publish_snapshot

pytestmark = pytest.mark.usefixtures("isolated_connector_registry")


@pytest.fixture(autouse=True)
def authoritative_run(tmp_path, monkeypatch):
    monkeypatch.setenv("ARTHA_LOCAL_DIR", str(tmp_path / "local"))
    from lib.connector_coverage import CoverageStore
    CoverageStore().publish_current_run_id("run")


@pytest.fixture
def local(tmp_path, monkeypatch):
    root = tmp_path / "local"
    monkeypatch.setenv("ARTHA_LOCAL_DIR", str(root))
    return root


def _publish(output, config=None, *, connectors=None, status=None, lines=None):
    if lines is None:
        lines = output.read_bytes().decode("utf-8").split("\n")
        if lines and not lines[-1]:
            lines.pop()
        lines = [line.removesuffix("\r") for line in lines]
    publication = publish_snapshot(
        output, lines, config=config, connector_status=status or {"gmail": "complete"},
        record_connectors=connectors if connectors is not None else ["gmail"] * len(lines),
    )
    _bind_windows(publication)
    return publication


def _bind_windows(publication):
    from lib import connector_coverage as cc

    store = cc.CoverageStore()
    intervals = publication["destination_receipts"]["snapshot"]["intervals"]
    for interval in intervals:
        store.record(cc.ConnectorRun(
            interval["connector"], 1, 0, [], None,
            [cc.ScopeResult("mailbox", "complete", records=1)], elapsed=0.0,
            window_start=interval["window_start"], window_end=interval["window_end"],
            scope_revision=interval["scope_revision"],
        ), run_id="run")
    if intervals:
        store.bind_run_snapshot([item["connector"] for item in intervals], run_id="run",
                                attempt=1, descriptor_sha256=publication["jsonl_sha256"])


def _replace_body(output, content):
    output.write_bytes(content)
    meta_path = local_paths.pipeline_snapshot_meta_path(output)
    meta = json.loads(meta_path.read_text(encoding="utf-8"))
    digest = local_paths.pipeline_snapshot_sha256(output)
    meta.update(jsonl_size=len(content), byte_count=len(content),
                jsonl_sha256=digest, sha256=digest)
    meta["destination_receipts"]["snapshot"]["snapshot_sha256"] = digest
    meta_path.write_text(json.dumps(meta), encoding="utf-8")


def test_default_output_is_inside_local_dir(local):
    assert local_paths.pipeline_output_path() == local / "pipeline_output.jsonl"
    if sys.platform == 'win32':
        from catchup_core.quarantine_fs_windows import WindowsQuarantineDirectory

        with WindowsQuarantineDirectory.open(local):
            pass
    else:
        assert oct(stat.S_IMODE(os.stat(local).st_mode)) == "0o700"


@pytest.mark.skipif(sys.platform != 'win32', reason='native protected DACL validation')
def test_unsafe_existing_local_output_directory_is_not_permission_repaired(local):
    shutil.rmtree(local)
    local.mkdir()
    with pytest.raises(ValueError, match='unsafe'):
        local_paths.pipeline_output_path()
    assert not list(local.iterdir())


def test_relative_output_resolves_under_local_dir(local, tmp_path):
    assert pipeline._validate_output_path("pipeline_output.jsonl", tmp_path) == \
        (local / "pipeline_output.jsonl").resolve()


def test_legacy_tmp_workspace_path_is_rejected(local, tmp_path):
    (tmp_path / "tmp").mkdir()
    with pytest.raises(ValueError, match="machine-local"):
        pipeline._validate_output_path(str(tmp_path / "tmp" / "pipeline_output.jsonl"), tmp_path)


def test_traversal_out_of_local_dir_is_rejected(local, tmp_path):
    with pytest.raises(ValueError, match=r"\-\-output\ must\ be\ inside\ the\ machine\-local\ directory"):
        pipeline._validate_output_path("../../etc/passwd", tmp_path)
    with pytest.raises(ValueError, match=r"\-\-output\ must\ be\ inside\ the\ machine\-local\ directory"):
        pipeline._validate_output_path("/etc/passwd", tmp_path)


def test_home_expansion_is_allowed_inside_local_dir(local, tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(local.parent))
    inside = local / "x.jsonl"
    assert pipeline._validate_output_path(str(inside), tmp_path) == inside.resolve()


def test_complete_snapshot_requires_matching_sidecar_binding(tmp_path):
    output = tmp_path / "pipeline_output.jsonl"
    output.write_text('{"id":"valid"}\n', encoding="utf-8")
    config = {"connectors": {"gmail": {"enabled": True}}}
    _publish(output, config)

    assert local_paths.pipeline_snapshot_eligible(
        output, authorization_config=config, current_run_id="run"
    ) is True
    output.write_text('{"id":"changed"}\n', encoding="utf-8")
    assert local_paths.pipeline_snapshot_eligible(
        output, authorization_config=config
    ) is False


def test_snapshot_reader_rechecks_authoritative_run_after_bytes(
    tmp_path, monkeypatch,
):
    output = tmp_path / "pipeline_output.jsonl"
    output.write_text('{"id":"valid"}\n', encoding="utf-8")
    config = {"connectors": {"gmail": {"enabled": True}}}
    _publish(output, config)
    from lib.connector_coverage import CoverageStore
    reads = iter(["run", "run", "newer"])
    monkeypatch.setattr(CoverageStore, "current_run_id", lambda self: next(reads))
    assert local_paths.read_pipeline_snapshot(
        output, authorization_config=config, current_run_id="run"
    ) == []


def test_snapshot_reader_rechecks_run_before_meta_acceptance(tmp_path, monkeypatch):
    output = tmp_path / "pipeline_output.jsonl"
    output.write_text('{"id":"valid"}\n', encoding="utf-8")
    config = {"connectors": {"gmail": {"enabled": True}}}
    _publish(output, config)
    from lib.connector_coverage import CoverageStore
    reads = iter(["run", "newer"])
    monkeypatch.setattr(CoverageStore, "current_run_id", lambda self: next(reads))
    assert local_paths.read_pipeline_snapshot(
        output, authorization_config=config, current_run_id="run"
    ) == []


def test_snapshot_reader_refuses_a_superseded_attempt_of_the_same_run(
    tmp_path, monkeypatch,
):
    output = tmp_path / "pipeline_output.jsonl"
    output.write_text('{"id":"valid"}\n', encoding="utf-8")
    config = {"connectors": {"gmail": {"enabled": True}}}
    _publish(output, config)
    from lib.connector_coverage import CoverageStore
    monkeypatch.setattr(CoverageStore, "current_run_id", lambda self: "run")
    monkeypatch.setattr(CoverageStore, "current_run_attempt", lambda self: 1)
    assert local_paths.read_pipeline_snapshot_evidence(
        output, authorization_config=config, current_run_id="run"
    ) is not None
    attempts = iter([1, 2])
    monkeypatch.setattr(CoverageStore, "current_run_attempt", lambda self: next(attempts))
    assert local_paths.read_pipeline_snapshot_evidence(
        output, authorization_config=config, current_run_id="run"
    ) is None


def test_snapshot_reader_refuses_oversized_body_and_sidecar(
    tmp_path, monkeypatch,
):
    output = tmp_path / "pipeline_output.jsonl"
    output.write_bytes(b"x" * 2_000_001)
    config = {"connectors": {"gmail": {"enabled": True}}}
    output.with_name(output.name + ".meta.json").write_text(
        json.dumps({"status": "complete", "run_id": "run"}),
        encoding="utf-8",
    )
    assert local_paths.read_pipeline_snapshot(
        output, authorization_config=config, current_run_id="run"
    ) == []
    output.write_text('{"id":"ok","source":"gmail"}\n', encoding="utf-8")
    output.with_name(output.name + ".meta.json").write_bytes(b"x" * (256 * 1024))
    assert local_paths.read_pipeline_snapshot(
        output, authorization_config=config, current_run_id="run"
    ) == []


def test_snapshot_reader_uses_limit_plus_one_reads(tmp_path, monkeypatch):
    output = tmp_path / "pipeline_output.jsonl"
    output.write_text('{"id":"ok","source":"gmail"}\n', encoding="utf-8")
    config = {"connectors": {"gmail": {"enabled": True}}}
    _publish(output, config)
    original_open = Path.open
    reads: list[int] = []

    class TrackingReader:
        def __init__(self, stream):
            self.stream = stream

        def __enter__(self):
            return self

        def __exit__(self, *_args):
            self.stream.close()

        def read(self, size=-1):
            reads.append(size)
            return self.stream.read(size)

    def tracking_open(path, *args, **kwargs):
        return TrackingReader(original_open(path, *args, **kwargs))

    monkeypatch.setattr(Path, "open", tracking_open)
    assert local_paths.read_pipeline_snapshot(
        output, authorization_config=config, current_run_id="run"
    )
    assert 2_000_002 in reads
    assert 262145 in reads


def test_snapshot_metadata_is_validated_and_bounded(tmp_path):
    output = tmp_path / "pipeline_output.jsonl"
    record = '{"id":"ok","source":"gmail"}\n'
    output.write_text(record, encoding="utf-8")
    config = {"connectors": {"gmail": {"enabled": True}}}
    meta = _publish(output, config)
    meta.pop("published_body")
    meta_path = local_paths.pipeline_snapshot_meta_path(output)
    assert local_paths.pipeline_snapshot_metadata(
        output, authorization_config=config, current_run_id="run"
    ) == meta
    meta_path.write_bytes(b"x" * (256 * 1024 + 1))
    assert local_paths.pipeline_snapshot_metadata(
        output, authorization_config=config, current_run_id="run"
    ) is None
    meta_path.write_text("[]", encoding="utf-8")
    assert local_paths.pipeline_snapshot_metadata(
        output, authorization_config=config, current_run_id="run"
    ) is None


def test_snapshot_evidence_returns_records_bytes_and_metadata_from_one_read(
    tmp_path, monkeypatch,
):
    output = tmp_path / "pipeline_output.jsonl"
    body = b'{"id":"ok","source":"gmail"}\n'
    output.write_bytes(body)
    config = {"connectors": {"gmail": {"enabled": True}}}
    meta = _publish(output, config)
    meta.pop("published_body")
    body = output.read_bytes()
    meta_path = local_paths.pipeline_snapshot_meta_path(output)
    original_open = Path.open
    sidecar_reads = 0

    def tracking_open(path, *args, **kwargs):
        nonlocal sidecar_reads
        if path == meta_path:
            sidecar_reads += 1
        return original_open(path, *args, **kwargs)

    monkeypatch.setattr(Path, "open", tracking_open)

    evidence = local_paths.read_pipeline_snapshot_evidence(
        output, authorization_config=config, current_run_id="run",
    )

    assert evidence is not None
    assert evidence.body == body
    assert evidence.metadata == meta
    assert evidence.records == ({"id": "ok", "source": "gmail"},)
    assert sidecar_reads == 1


def test_snapshot_metadata_handles_post_read_mismatch_and_decode(
    tmp_path, monkeypatch,
):
    output = tmp_path / "pipeline_output.jsonl"
    output.write_text("{}", encoding="utf-8")
    monkeypatch.setattr(
        local_paths, "_eligible_snapshot_bytes",
        lambda *_args, **_kwargs: (b"", {}, [], 0, {}),
    )
    meta_path = local_paths.pipeline_snapshot_meta_path(output)
    meta_path.write_bytes(b"\xff")
    assert local_paths.pipeline_snapshot_metadata(output) is None
    meta_path.write_text("[]", encoding="utf-8")
    assert local_paths.pipeline_snapshot_metadata(output) is None
    meta_path.write_bytes(b"x" * (256 * 1024 + 1))
    assert local_paths.pipeline_snapshot_metadata(output) is None


@pytest.mark.parametrize("meta", [
    None,
    "not-json",
    json.dumps({"status": "held"}),
    json.dumps({
        "status": "complete",
                "attempt": 1,
        "run_id": "run",
        "jsonl_size": True,
        "jsonl_sha256": "bad",
    }),
])
def test_snapshot_invalid_sidecar_yields_no_records(tmp_path, meta):
    output = tmp_path / "pipeline_output.jsonl"
    output.write_text('{"id":"stale"}\n', encoding="utf-8")
    if meta is not None:
        output.with_name(output.name + ".meta.json").write_text(meta, encoding="utf-8")

    assert local_paths.read_pipeline_snapshot(
        output, authorization_config={"connectors": {}}
    ) is None


def test_snapshot_malformed_record_and_encoding_are_held(tmp_path):
    config = {"connectors": {}}
    output = tmp_path / "pipeline_output.jsonl"
    output.write_bytes(b"not-json\n")
    _publish(output, config)
    assert local_paths.read_pipeline_snapshot(
        output, authorization_config=config
    ) is None
    assert local_paths.read_pipeline_snapshot_result(
        output, authorization_config=config
    ) is None

    _replace_body(output, b"\xff\n")
    assert local_paths.read_pipeline_snapshot(
        output, authorization_config=config
    ) is None
    assert local_paths.read_pipeline_snapshot_result(
        output, authorization_config=config
    ) is None

    output.write_bytes(b'{"valid":true}\n')
    _publish(output, config, connectors=["gmail", "calendar"],
             status={"gmail": "complete", "calendar": "complete"})
    assert local_paths.read_pipeline_snapshot_result(
        output, authorization_config=config
    ) is None


@pytest.mark.parametrize("raw", [b"null\n", b"[]\n", b'"text"\n', b"1\n"])
def test_snapshot_rejects_non_object_records(tmp_path, raw):
    output = tmp_path / "pipeline_output.jsonl"
    output.write_bytes(raw)
    _publish(output)

    assert local_paths.read_pipeline_snapshot(output) is None


@pytest.mark.parametrize("content,record_count", [(b"", 1), (b'{"id":1}\n', 0)])
def test_snapshot_rejects_record_count_mismatch(tmp_path, content, record_count):
    output = tmp_path / "pipeline_output.jsonl"
    output.write_bytes(content)
    _publish(output, connectors=[] if not content else ["gmail"])
    meta_path = local_paths.pipeline_snapshot_meta_path(output)
    meta = json.loads(meta_path.read_text(encoding="utf-8"))
    meta["record_count"] = record_count
    meta_path.write_text(json.dumps(meta), encoding="utf-8")

    assert local_paths.read_pipeline_snapshot(output) is None


def test_workflow_reader_refuses_invalid_snapshot(tmp_path):
    output = tmp_path / "pipeline_output.jsonl"
    output.write_bytes(b"null\n")
    _publish(output)

    assert local_paths._main(["--read-eligible", "--input", str(output)]) == 1


def test_snapshot_rejects_revoked_authorization_and_filters_connectors(tmp_path):
    output = tmp_path / "pipeline_output.jsonl"
    output.write_text(
        '{"id":"mail","source":"gmail"}\n'
        '{"id":"event","source":"google_calendar"}\n',
        encoding="utf-8",
    )
    old_config = {
        "connectors": {
            "gmail": {"enabled": True},
            "google_calendar": {"enabled": True},
        }
    }
    _publish(output, old_config, connectors=["gmail", "google_calendar"],
             status={"gmail": "complete", "google_calendar": "held"})

    records = local_paths.read_pipeline_snapshot(
        output, authorization_config=old_config, current_run_id="run"
    )
    assert records == [{"id": "mail", "source": "gmail"}]
    revoked = {"connectors": {"gmail": {"enabled": False}}}
    assert local_paths.read_pipeline_snapshot(
        output, authorization_config=revoked
    ) is None


def test_record_binding_ignores_alternate_source_tag(tmp_path):
    output = tmp_path / "pipeline_output.jsonl"
    output.write_text(
        '{"id":"mail","source":"archive-alias"}\n'
        '{"id":"event","source":"gmail-alias"}\n',
        encoding="utf-8",
    )
    config = {
        "connectors": {
            "gmail": {"enabled": True},
            "google_calendar": {"enabled": True},
        }
    }
    _publish(output, config, connectors=["gmail", "google_calendar"],
             status={"gmail": "complete", "google_calendar": "held"})

    assert local_paths.read_pipeline_snapshot(
        output, authorization_config=config, current_run_id="run"
    ) == [{"id": "mail", "source": "archive-alias"}]


def test_snapshot_reader_preserves_unicode_line_separators(tmp_path):
    output = tmp_path / "pipeline_output.jsonl"
    record = {"id": "unicode", "body": "left\u2028middle\u2029right", "source": "gmail"}
    output.write_text(
        json.dumps(record, ensure_ascii=False) + "\n",
        encoding="utf-8",
    )
    config = {"connectors": {"gmail": {"enabled": True}}}
    _publish(output, config)

    assert local_paths.read_pipeline_snapshot(
        output, authorization_config=config, current_run_id="run"
    ) == [record]


def test_snapshot_rejects_invalid_connector_status_map(tmp_path):
    output = tmp_path / "pipeline_output.jsonl"
    output.write_text('{"id":"mail","source":"gmail"}\n', encoding="utf-8")
    config = {"connectors": {"gmail": {"enabled": True}}}
    _publish(output, config)
    meta_path = local_paths.pipeline_snapshot_meta_path(output)
    meta = json.loads(meta_path.read_text(encoding="utf-8"))
    meta["connector_status"] = []
    meta_path.write_text(json.dumps(meta), encoding="utf-8")

    assert local_paths.read_pipeline_snapshot(
        output, authorization_config=config
    ) is None


def test_snapshot_drops_record_without_bound_connector(tmp_path):
    output = tmp_path / "pipeline_output.jsonl"
    output.write_text('{"id":"ambiguous"}\n', encoding="utf-8")
    config = {
        "connectors": {
            "gmail": {"enabled": True},
            "google_calendar": {"enabled": True},
        }
    }
    _publish(output, config, connectors=[""],
             status={"gmail": "complete", "google_calendar": "complete"})

    assert local_paths.read_pipeline_snapshot(
        output, authorization_config=config
    ) is None


def test_default_authorization_digest_uses_current_config(tmp_path):
    config = local_paths.pipeline_authorization_config()
    assert isinstance(config, dict)
    assert local_paths.pipeline_authorization_digest() == (
        local_paths.pipeline_authorization_digest(config)
    )
    config_path = tmp_path / "synthetic-connectors.yaml"
    config_path.write_text("connectors:\n  gmail: {}\n", encoding="utf-8")
    assert local_paths._read_authorization_config(config_path) == {
        "connectors": {"gmail": {}}
    }


def test_read_eligible_cli_outputs_only_authorized_records(
    tmp_path, capsys, monkeypatch,
):
    output = tmp_path / "pipeline_output.jsonl"
    output.write_text('{"id":"mail","source":"gmail"}\n', encoding="utf-8")
    config = local_paths.pipeline_authorization_config()
    _publish(output, config)
    monkeypatch.setenv("ARTHA_LOCAL_DIR", str(tmp_path / "local"))
    from lib.connector_coverage import CoverageStore
    CoverageStore().publish_current_run_id("run")

    assert local_paths._main([
        "--read-eligible", "--input", str(output),
    ]) == 0
    assert json.loads(capsys.readouterr().out) == {
        "id": "mail", "source": "gmail",
    }
    with pytest.raises(SystemExit):
        local_paths._main([])


def test_authorization_digest_tracks_external_consent_sources(tmp_path):
    consent = tmp_path / "consent.json"
    consent.write_text('{"granted":true}', encoding="utf-8")
    config = {
        "connectors": {"google_calendar": {"enabled": True}},
        "authorization_sources": {"calendar_consent": str(consent)},
    }
    first = local_paths.pipeline_authorization_digest(config)

    consent.write_text('{"granted":false}', encoding="utf-8")
    assert local_paths.pipeline_authorization_digest(config) != first


@pytest.mark.parametrize("sources", [
    [],
    {1: True},
    {"missing": str(Path("missing-consent.json"))},
    {"inline_false": False},
    {"inline_status": {"status": "revoked"}},
    {"inline_grant": {"granted": False}},
])
def test_authorization_sources_fail_closed(sources):
    config = {
        "connectors": {},
        "authorization_sources": sources,
    }
    assert local_paths.pipeline_authorization_allowed(config) is False


def test_authorization_sources_inline_facts_are_in_digest():
    config = {
        "connectors": {},
        "authorization_sources": {"grant": {"revision": "one"}},
    }
    first = local_paths.pipeline_authorization_digest(config)
    config["authorization_sources"]["grant"] = {"revision": "two"}
    assert local_paths.pipeline_authorization_digest(config) != first
    assert local_paths.pipeline_authorization_allowed(config) is True


def test_snapshot_record_binding_must_match_record_count(tmp_path):
    output = tmp_path / "pipeline_output.jsonl"
    output.write_text('{"id":"mail","source":"gmail"}\n', encoding="utf-8")
    config = {"connectors": {"gmail": {"enabled": True}}}
    _publish(output, config, connectors=[])

    assert local_paths.read_pipeline_snapshot(
        output, authorization_config=config
    ) is None


def test_snapshot_rejects_nonstring_record_binding(tmp_path):
    output = tmp_path / "pipeline_output.jsonl"
    output.write_text('{"id":"mail","source":"gmail"}\n', encoding="utf-8")
    config = {"connectors": {"gmail": {"enabled": True}}}
    _publish(output, config, connectors=[1])

    assert local_paths.read_pipeline_snapshot(
        output, authorization_config=config
    ) is None


def test_process_workflow_writes_snapshot_before_eligible_reader():
    workflow = (
        Path(__file__).resolve().parents[2]
        / "config"
        / "workflow"
        / "process.md"
    ).read_text(encoding="utf-8")
    writer = workflow.index("Pipeline with `--output`")
    reader = workflow.index("--read-eligible")

    assert writer < reader


_DESCRIPTOR_FIELDS = (
    "schema_version", "status", "run_id", "attempt", "surface", "plan_revision",
    "window_start", "window_end", "record_count", "authorization_digest",
    "connector_status", "record_connectors", "destination_receipts",
    "jsonl_size", "jsonl_sha256", "byte_count", "sha256",
)


def _rl4_snapshot(tmp_path):
    from lib import connector_coverage as cc

    output = tmp_path / "pipeline_output.jsonl"
    config = {"connectors": {"gmail": {"enabled": True}}}
    local_paths.CONNECTORS_REGISTRY.write_text(json.dumps(config), encoding="utf-8")
    cc.CoverageStore().publish_current_run_id("run")
    publication = pipeline._write_pipeline_snapshot(
        output, ['{"id":"valid"}'], "complete", authorization_config=config,
        authorization_digest=local_paths.pipeline_authorization_digest(config),
        connector_status={"gmail": "complete"}, record_connectors=["gmail"],
        destination_intervals=[{
            "connector": "gmail", "run_id": "run",
            "installation": str(output.parent.resolve()),
            "window_start": "2030-01-01T00:00:00Z",
            "window_end": "2030-01-02T00:00:00Z", "scope_revision": "scope",
        }],
        run_id="run", attempt=1,
    )
    _bind_windows(publication)
    meta = local_paths.pipeline_snapshot_meta_path(output)
    assert set(publication) - {"published_body"} == set(_DESCRIPTOR_FIELDS)
    publication.pop("published_body")
    assert local_paths.read_pipeline_snapshot(
        output, authorization_config=config, current_run_id="run",
    ) == [{"id": "valid"}]
    return output, meta, config, publication


@pytest.mark.parametrize("field", _DESCRIPTOR_FIELDS)
def test_rl4_reader_refuses_each_missing_descriptor_field(tmp_path, field):
    output, meta, config, publication = _rl4_snapshot(tmp_path)
    del publication[field]
    meta.write_text(json.dumps(publication), encoding="utf-8")
    assert local_paths.read_pipeline_snapshot(
        output, authorization_config=config, current_run_id="run",
    ) == []
    assert local_paths.pipeline_snapshot_was_refused(output)


@pytest.mark.parametrize(("field", "value"), [
    ("schema_version", "1"), ("surface", 1), ("plan_revision", []),
    ("window_start", 1), ("window_end", False), ("byte_count", True),
    ("sha256", 1), ("record_count", True), ("destination_receipts", []),
])
def test_rl4_reader_refuses_wrong_descriptor_types(tmp_path, field, value):
    output, meta, config, publication = _rl4_snapshot(tmp_path)
    publication[field] = value
    meta.write_text(json.dumps(publication), encoding="utf-8")
    assert local_paths.read_pipeline_snapshot_evidence(
        output, authorization_config=config, current_run_id="run",
    ) is None
    assert local_paths.pipeline_snapshot_was_refused(output)


@pytest.mark.parametrize(("field", "value"), [
    ("byte_count", 0), ("sha256", "0" * 64),
    ("window_start", "2030-01-02T00:00:00Z"),
    ("window_end", "2030-01-03T00:00:00Z"),
    ("window_start", None), ("window_end", None),
    ("run_id", "another"), ("attempt", 2),
    ("plan_revision", "0" * 64),
])
def test_rl4_reader_refuses_descriptor_mismatches(tmp_path, field, value):
    output, meta, config, publication = _rl4_snapshot(tmp_path)
    publication[field] = value
    meta.write_text(json.dumps(publication), encoding="utf-8")
    assert local_paths.read_pipeline_snapshot_evidence(
        output, authorization_config=config, current_run_id="run",
    ) is None
    assert local_paths.pipeline_snapshot_was_refused(output)


def test_rl4_reader_refuses_interval_mismatch_with_active_claim(tmp_path):
    output, meta, config, publication = _rl4_snapshot(tmp_path)
    publication["destination_receipts"]["snapshot"]["intervals"][0]["run_id"] = "another"
    meta.write_text(json.dumps(publication), encoding="utf-8")
    assert local_paths.read_pipeline_snapshot_evidence(
        output, authorization_config=config, current_run_id="run",
    ) is None
    assert local_paths.pipeline_snapshot_was_refused(output)


@pytest.mark.parametrize(("target", "field", "value"), [
    ("receipt", "snapshot", None),
    ("snapshot", "intervals", {}),
    ("snapshot", "status", "held"),
    ("interval", "window_start", 1),
])
def test_rl4_reader_refuses_malformed_receipt_windows(tmp_path, target, field, value):
    output, meta, config, publication = _rl4_snapshot(tmp_path)
    receipt = publication["destination_receipts"]
    snapshot = receipt["snapshot"]
    selected = {"receipt": receipt, "snapshot": snapshot,
                "interval": snapshot["intervals"][0]}[target]
    selected[field] = value
    meta.write_text(json.dumps(publication), encoding="utf-8")
    assert local_paths.read_pipeline_snapshot_evidence(
        output, authorization_config=config, current_run_id="run",
    ) is None
    assert local_paths.pipeline_snapshot_was_refused(output)
