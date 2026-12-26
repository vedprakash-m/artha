"""tests/work/test_evidence_lake.py — S-04: Evidence Lake tests."""
import sys
from pathlib import Path
from datetime import datetime, timezone, timedelta

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent.parent / "scripts" / "lib"))
from evidence_lake import insert_entry, query_entries, enforce_ttl, MAX_ENTRIES, _write_lake


def _make_entry(
    source_hash: str = "sha256:abc123",
    source_type: str = "ado",
    date: str = "2026-04-01",
    goal_tags: list | None = None,
    confidence: str = "state",
    impact_level: str = "outcome",
    summary: str = "Delivered feature X",
) -> dict:
    return {
        "source_hash": source_hash,
        "source_type": source_type,
        "date": date,
        "goal_tags": goal_tags if goal_tags is not None else ["work-impact"],
        "confidence": confidence,
        "impact_level": impact_level,
        "summary": summary,
    }


def test_entry_schema_valid(tmp_path):
    lake = tmp_path / "evidence-lake.md"
    entry = _make_entry()
    result = insert_entry(lake, entry)
    assert result is True

    found = query_entries(lake)
    assert len(found) == 1
    assert found[0]["source_hash"] == "sha256:abc123"
    assert found[0]["impact_level"] == "outcome"
    assert found[0]["goal_tags"] == ["work-impact"]


def test_no_pii_in_entries_email_field(tmp_path):
    lake = tmp_path / "evidence-lake.md"
    entry = _make_entry()
    entry["email"] = "user@example.com"  # forbidden PII field
    with pytest.raises(ValueError, match="forbidden PII fields"):
        insert_entry(lake, entry)


def test_no_pii_in_entries_name_field(tmp_path):
    lake = tmp_path / "evidence-lake.md"
    entry = _make_entry()
    entry["name"] = "Alex Example"  # forbidden PII field
    with pytest.raises(ValueError, match="forbidden PII fields"):
        insert_entry(lake, entry)


def test_idempotent_insert(tmp_path):
    lake = tmp_path / "evidence-lake.md"
    entry = _make_entry(source_hash="sha256:dupe001")

    first = insert_entry(lake, entry)
    assert first is True

    second = insert_entry(lake, entry)
    assert second is False

    # Only one entry should exist
    assert len(query_entries(lake)) == 1


def test_ttl_enforcement_archives_old_entries(tmp_path):
    lake = tmp_path / "evidence-lake.md"
    archive_dir = tmp_path / "evidence-archive"

    old_date = (datetime.now(timezone.utc) - timedelta(days=200)).strftime("%Y-%m-%d")
    entry = _make_entry(source_hash="sha256:old001", date=old_date)
    insert_entry(lake, entry)

    count = enforce_ttl(lake, archive_dir, ttl_days=90)
    assert count == 1

    # Entry should be gone from the main lake
    remaining = query_entries(lake)
    assert len(remaining) == 0

    # Archive file should exist
    archive_files = list(archive_dir.glob("evidence-archive-*.yaml"))
    assert len(archive_files) == 1


def test_recent_entries_not_archived(tmp_path):
    lake = tmp_path / "evidence-lake.md"
    archive_dir = tmp_path / "evidence-archive"

    recent_date = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    entry = _make_entry(source_hash="sha256:recent001", date=recent_date)
    insert_entry(lake, entry)

    count = enforce_ttl(lake, archive_dir, ttl_days=90)
    assert count == 0
    assert len(query_entries(lake)) == 1


def test_entry_count_under_budget(tmp_path):
    lake = tmp_path / "evidence-lake.md"
    # Start one below the limit: each insert rewrites the whole file, so 500 inserts exceed the test timeout
    _write_lake(lake, {}, [_make_entry(source_hash=f"sha256:{i:05d}") for i in range(MAX_ENTRIES - 1)])

    assert insert_entry(lake, _make_entry(source_hash="sha256:last")) is True
    assert len(query_entries(lake)) == MAX_ENTRIES

    # 501st insert must raise or return False (budget exceeded)
    overflow_entry = _make_entry(source_hash="sha256:overflow")
    with pytest.raises(RuntimeError, match="capacity"):
        insert_entry(lake, overflow_entry)


def test_query_by_goal_tag(tmp_path):
    lake = tmp_path / "evidence-lake.md"
    insert_entry(lake, _make_entry(source_hash="sha256:a", goal_tags=["tagA", "common"]))
    insert_entry(lake, _make_entry(source_hash="sha256:b", goal_tags=["tagB", "common"]))
    insert_entry(lake, _make_entry(source_hash="sha256:c", goal_tags=["tagA"]))

    by_tag_a = query_entries(lake, goal_tag="tagA")
    assert len(by_tag_a) == 2
    hashes = {e["source_hash"] for e in by_tag_a}
    assert "sha256:a" in hashes and "sha256:c" in hashes

    by_common = query_entries(lake, goal_tag="common")
    assert len(by_common) == 2


def test_query_by_min_impact(tmp_path):
    lake = tmp_path / "evidence-lake.md"
    insert_entry(lake, _make_entry(source_hash="sha256:act", impact_level="activity"))
    insert_entry(lake, _make_entry(source_hash="sha256:out", impact_level="output"))
    insert_entry(lake, _make_entry(source_hash="sha256:omc", impact_level="outcome"))
    insert_entry(lake, _make_entry(source_hash="sha256:imp", impact_level="impact"))

    at_least_outcome = query_entries(lake, min_impact="outcome")
    assert len(at_least_outcome) == 2
    levels = {e["impact_level"] for e in at_least_outcome}
    assert "outcome" in levels and "impact" in levels
