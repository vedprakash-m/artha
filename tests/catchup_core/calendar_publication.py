"""Synthetic verified calendar publication written by the real Pipeline helpers."""
from __future__ import annotations

import json
from pathlib import Path

import pipeline
from lib import connector_coverage as cc

LINK_KEY = b"0123456789abcdef"


def publish_snapshot(
    output: Path,
    lines: list[str],
    *,
    config: dict | None = None,
    run_id: str = "run",
    attempt: int = 1,
    connector_status: dict | None = None,
    record_connectors: list[str] | None = None,
    bind: bool = False,
) -> dict:
    """Publish arbitrary synthetic bytes and a complete descriptor with the real writer."""
    from lib import local_paths
    from lib.local_paths import pipeline_authorization_digest

    if not local_paths.CONNECTORS_REGISTRY.exists():
        local_paths.CONNECTORS_REGISTRY.write_text("{}", encoding="utf-8")
    config = local_paths.pipeline_authorization_config() if config is None else config
    local_paths.CONNECTORS_REGISTRY.write_text(json.dumps(config), encoding="utf-8")
    store = cc.CoverageStore()
    if store.current_run_id() != run_id or store.current_run_attempt() != attempt:
        store.publish_current_run_id(run_id, attempt)
    names = list(dict.fromkeys(
        name for name in [*list(connector_status or {}), *(record_connectors or [])]
        if isinstance(name, str) and name
    )) or ["gmail"]
    publication = pipeline._write_pipeline_snapshot(
        output, lines, "complete", authorization_config=config,
        authorization_digest=pipeline_authorization_digest(config),
        connector_status=connector_status or {},
        record_connectors=record_connectors or [],
        destination_intervals=[{
            "connector": name, "run_id": run_id, "installation": str(output.parent.resolve()),
            "window_start": "2030-01-01T00:00:00Z", "window_end": "2030-01-02T00:00:00Z",
            "scope_revision": "scope",
        } for name in names],
        run_id=run_id, attempt=attempt,
    )
    if bind:
        for name in dict.fromkeys(record_connectors or list(connector_status or {})):
            if not name or (connector_status or {}).get(name) != "complete":
                continue
            store.record(cc.ConnectorRun(
                name, (record_connectors or []).count(name), 0, [], None,
                [cc.ScopeResult(name, "complete", records=1)], elapsed=0.0,
                window_start="2030-01-01T00:00:00Z", window_end="2030-01-02T00:00:00Z",
                scope_revision="scope",
            ), run_id=run_id, attempt=attempt)
            store.bind_run_snapshot(
                [name], run_id=run_id, attempt=attempt,
                descriptor_sha256=publication["jsonl_sha256"],
            )
    return publication


def publish_calendar_snapshot(
    local: Path,
    registry: Path,
    *,
    title: str = "Synthetic review",
    start: str = "2030-01-02",
    end: str = "2030-01-03",
    run_id: str = "calendar-run",
    records: list[dict] | None = None,
    status: str = "complete",
) -> Path:
    """Publish one run-bound calendar snapshot under ``local`` and return its path.

    The caller must already have pointed ARTHA_LOCAL_DIR at ``local``. ``registry``
    must live under the test's tmp_path and be the registry every reader uses.
    """
    from lib.local_paths import pipeline_authorization_digest

    cfg = {
        "connectors": {
            "google_calendar": {
                "enabled": True,
                "provider": "google",
                "fetch": {
                    "handler": "connectors.google_calendar",
                    "account": "synthetic-owner@example.invalid",
                    "calendar_ids": ["calendar-owner"],
                    "window_days": 1,
                    "purpose": "owner calendar review",
                    "consent_revision": "single-request",
                },
                "retry": {"max_attempts": 0},
            }
        }
    }
    registry.write_text(json.dumps(cfg, separators=(",", ":")), encoding="utf-8")
    output = local / "pipeline_output.jsonl"
    store = cc.CoverageStore()
    store.publish_current_run_id(run_id)
    line = json.dumps({
        "id": "event-1",
        "source": "google_calendar",
        "account": "synthetic-owner@example.invalid",
        "calendar_id": "calendar-owner",
        "grant_revision": "scope",
        "title": title,
        "start": start,
        "end": end,
        "version": "2030-01-01T00:00:00Z",
        "status": "confirmed",
        "all_day": True,
    })
    lines = [json.dumps(record) for record in records] if records is not None else [line]
    publication = pipeline._write_pipeline_snapshot(
        output,
        lines,
        "complete",
        authorization_config=cfg,
        authorization_digest=pipeline_authorization_digest(cfg),
        connector_status={"google_calendar": status},
        record_connectors=["google_calendar"],
        destination_intervals=[{
            "connector": "google_calendar",
            "run_id": run_id,
            "installation": str(local.resolve()),
            "window_start": "2030-01-01T00:00:00Z",
            "window_end": "2030-01-04T00:00:00Z",
            "scope_revision": "scope",
        }],
        run_id=run_id,
        attempt=1,
    )
    store.record(
        cc.ConnectorRun(
            "google_calendar", 1, 0, [], None,
            [cc.ScopeResult("calendar-owner", "complete", records=1)],
            elapsed=0.0,
            window_start="2030-01-01T00:00:00Z",
            window_end="2030-01-04T00:00:00Z",
            scope_revision="scope",
            full_listings={"calendar-owner": ("2030-01-01T00:00:00Z", "2030-01-04T00:00:00Z")},
        ),
        run_id=run_id,
    )
    store.bind_run_snapshot(
        ["google_calendar"],
        run_id=run_id,
        attempt=1,
        descriptor_sha256=publication["jsonl_sha256"],
    )
    return output
