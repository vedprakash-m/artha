import json

import email_classifier
from lib import connector_coverage as cc
from tests.catchup_core.calendar_publication import publish_snapshot

ARTHA_TEST_OWNER = {"requirements": ["RA-09", "RA-16"]}


def test_b3b_classifier_publishes_verified_bytes_and_receipt(tmp_path, monkeypatch, isolated_connector_registry):
    local = tmp_path / "local"
    monkeypatch.setenv("ARTHA_LOCAL_DIR", str(local))
    cfg = {"connectors": {"gmail": {"enabled": True}}}
    output = local / "pipeline_output.jsonl"
    publish_snapshot(output, [json.dumps({"id": "mail", "source": "gmail", "subject": "x"})],
                     config=cfg, connector_status={"gmail": "complete"},
                     record_connectors=["gmail"], bind=True)
    classified = local / "classified.jsonl"
    assert email_classifier.main(["--input", str(output), "--output", str(classified)]) == 0
    assert json.loads(classified.read_text())["id"] == "mail"
    receipt = json.loads(cc.CoverageStore().destination_receipts_path("run").read_text())
    assert receipt["email_classifier"]["run_id"] == "run"
