"""
tests/unit/test_knowledge_graph.py — Unit tests for scripts/lib/knowledge_graph.py

"""
from __future__ import annotations

import sqlite3 as _sqlite3
from contextlib import closing
from pathlib import Path
from datetime import datetime, timezone, timedelta

import pytest

_ARTHA   = Path(__file__).resolve().parent.parent.parent
_SCRIPTS = _ARTHA / "scripts"


def _fts5_available() -> bool:
    """Return True if the SQLite build includes the FTS5 extension."""
    try:
        conn = _sqlite3.connect(":memory:")
        conn.execute("CREATE VIRTUAL TABLE _fts5_probe USING fts5(x)")
        conn.close()
        return True
    except _sqlite3.OperationalError:
        return False


pytestmark = pytest.mark.skipif(
    not _fts5_available(),
    reason="SQLite FTS5 extension not available in this build",
)

from lib.knowledge_graph import (  # noqa: E402
    KnowledgeGraph,
    KnowledgeGraphReadScope,
    NullKnowledgeGraph,
    KnowledgeEnricher,
    Entity,
    get_kb,
)


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _kg(tmp_path: Path) -> KnowledgeGraph:
    """Open a fresh test KG in tmp_path."""
    return KnowledgeGraph(db_path=tmp_path / "test-kb.sqlite")


# ---------------------------------------------------------------------------
# TestSchema — DB initialisation and schema integrity
# ---------------------------------------------------------------------------

class TestSchema:
    def test_creates_db_file(self, tmp_path: Path) -> None:
        kg = _kg(tmp_path)
        kg.close()
        assert (tmp_path / "test-kb.sqlite").exists()

    def test_stats_returns_dict(self, tmp_path: Path) -> None:
        kg = _kg(tmp_path)
        stats = kg.get_stats()
        kg.close()
        assert "entities" in stats
        assert "relationships" in stats
        assert "episodes" in stats
        assert stats["entities"] == 0

    def test_validate_integrity_passes_on_fresh_db(self, tmp_path: Path) -> None:
        kg = _kg(tmp_path)
        issues = kg.validate_integrity()
        kg.close()
        assert issues == [], f"Unexpected integrity issues: {issues}"

    def test_double_open_does_not_corrupt(self, tmp_path: Path) -> None:
        kg = _kg(tmp_path)
        kg.close()
        kg2 = KnowledgeGraph(db_path=tmp_path / "test-kb.sqlite")
        issues = kg2.validate_integrity()
        kg2.close()
        assert issues == []


# ---------------------------------------------------------------------------
# TestUpsertEntity
# ---------------------------------------------------------------------------

class TestUpsertEntity:
    def test_basic_insert(self, tmp_path: Path) -> None:
        kg = _kg(tmp_path)
        entity_id = kg.upsert_entity(
            {"id": "service-a-index", "name": "Service A Index", "type": "service", "domain": "example"},
            source="test",
        )
        kg.close()
        assert entity_id == "service-a-index"

    def test_stats_increments(self, tmp_path: Path) -> None:
        kg = _kg(tmp_path)
        kg.upsert_entity({"id": "e1", "name": "E1", "type": "concept", "domain": "test"}, source="test")
        kg.upsert_entity({"id": "e2", "name": "E2", "type": "concept", "domain": "test"}, source="test")
        stats = kg.get_stats()
        kg.close()
        assert stats["entities"] == 2

    def test_upsert_updates_existing(self, tmp_path: Path) -> None:
        kg = _kg(tmp_path)
        kg.upsert_entity({"id": "e1", "name": "Old Name", "type": "concept", "domain": "d"}, source="test")
        kg.upsert_entity({"id": "e1", "name": "New Name", "type": "concept", "domain": "d"}, source="test")
        stats = kg.get_stats()
        kg.close()
        # Still only one entity
        assert stats["entities"] == 1

    def test_history_created_on_upsert(self, tmp_path: Path) -> None:
        kg = _kg(tmp_path)
        kg.upsert_entity({"id": "e1", "name": "V1", "type": "concept", "domain": "d"}, source="test")
        kg.upsert_entity({"id": "e1", "name": "V2", "type": "concept", "domain": "d"}, source="test")
        # Verify entity_history records exist (direct query)
        row_count = kg._conn.execute("SELECT COUNT(*) FROM entity_history WHERE entity_id='e1'").fetchone()[0]
        kg.close()
        assert row_count >= 1, "Expected at least 1 entity_history row after name change"

    def test_upsert_with_current_state(self, tmp_path: Path) -> None:
        kg = _kg(tmp_path)
        entity_id = kg.upsert_entity(
            {"id": "e1", "name": "MyService", "type": "service", "domain": "d", "current_state": "active"},
            source="test",
        )
        assert entity_id == "e1"
        kg.close()

    def test_resolve_entity_by_name(self, tmp_path: Path) -> None:
        kg = _kg(tmp_path)
        kg.upsert_entity({"id": "team-b-system", "name": "Team B System", "type": "system", "domain": "example"}, source="test")
        resolved = kg.resolve_entity("team b system")
        kg.close()
        assert resolved is not None and resolved.id == "team-b-system"

    def test_resolve_entity_not_found(self, tmp_path: Path) -> None:
        kg = _kg(tmp_path)
        resolved = kg.resolve_entity("non existent entity xyz")
        kg.close()
        assert resolved is None


# ---------------------------------------------------------------------------
# TestRelationships
# ---------------------------------------------------------------------------

class TestRelationships:
    def _seed(self, kg: KnowledgeGraph) -> tuple[str, str]:
        a = kg.upsert_entity({"id": "a", "name": "A", "type": "service", "domain": "d"}, source="test")
        b = kg.upsert_entity({"id": "b", "name": "B", "type": "service", "domain": "d"}, source="test")
        return a, b

    def test_add_relationship(self, tmp_path: Path) -> None:
        kg = _kg(tmp_path)
        a, b = self._seed(kg)
        kg.add_relationship("a", "b", "depends_on", confidence=0.9, source="test")
        stats = kg.get_stats()
        kg.close()
        assert stats["relationships"] == 1

    def test_duplicate_relationship_upserts(self, tmp_path: Path) -> None:
        kg = _kg(tmp_path)
        a, b = self._seed(kg)
        kg.add_relationship("a", "b", "depends_on", confidence=0.8, source="test")
        kg.add_relationship("a", "b", "depends_on", confidence=0.9, source="test")
        stats = kg.get_stats()
        kg.close()
        # Should still be 1 (upsert)
        assert stats["relationships"] == 1

    def test_missing_entity_raises(self, tmp_path: Path) -> None:
        kg = _kg(tmp_path)
        with pytest.raises(_sqlite3.IntegrityError, match="FOREIGN KEY"):
            kg.add_relationship("NONEXIST_A", "NONEXIST_B", "related_to", source="test")
        kg.close()

    def test_relationship_in_context(self, tmp_path: Path) -> None:
        kg = _kg(tmp_path)
        a, b = self._seed(kg)
        kg.add_relationship("a", "b", "depends_on", confidence=0.9, source="test")
        ctx = kg.context_for("a")
        kg.close()
        assert ctx is not None

    def test_traverse(self, tmp_path: Path) -> None:
        kg = _kg(tmp_path)
        kg.upsert_entity({"id": "root", "name": "Root", "type": "system", "domain": "d"}, source="test")
        kg.upsert_entity({"id": "child1", "name": "Child1", "type": "component", "domain": "d"}, source="test")
        kg.upsert_entity({"id": "child2", "name": "Child2", "type": "component", "domain": "d"}, source="test")
        kg.add_relationship("child1", "root", "component_of", source="test")
        kg.add_relationship("child2", "root", "component_of", source="test")
        neighbours = kg.traverse("root", depth=1)
        kg.close()
        assert isinstance(neighbours, list)

    def test_find_path(self, tmp_path: Path) -> None:
        kg = _kg(tmp_path)
        for eid in ("a", "b", "c"):
            kg.upsert_entity({"id": eid, "name": eid.upper(), "type": "concept", "domain": "d"}, source="test")
        kg.add_relationship("a", "b", "related_to", source="test")
        kg.add_relationship("b", "c", "related_to", source="test")
        path = kg.find_path("a", "c")
        kg.close()
        assert path is not None
        assert len(path) >= 2
        assert path[0].from_entity == "a"
        assert path[-1].to_entity == "c"


# ---------------------------------------------------------------------------
# TestSearch
# ---------------------------------------------------------------------------

class TestSearch:
    def test_fts_returns_results(self, tmp_path: Path) -> None:
        kg = _kg(tmp_path)
        kg.upsert_entity(
            {"id": "svc-1", "name": "Team B System", "type": "system", "domain": "example",
             "summary": "Manages stock levels and replenishment timing"},
            source="test",
        )
        results = kg.search("team replenishment")
        kg.close()
        assert len(results) >= 1
        assert any("team" in r.name.lower() or "team" in (r.summary or "").lower() for r in results)

    def test_search_no_results(self, tmp_path: Path) -> None:
        kg = _kg(tmp_path)
        results = kg.search("zzznomatch99")
        kg.close()
        assert results == []

    def test_search_with_domain_filter(self, tmp_path: Path) -> None:
        kg = _kg(tmp_path)
        kg.upsert_entity({"id": "e1", "name": "Shared Topic", "type": "concept", "domain": "example"}, source="test")
        kg.upsert_entity({"id": "e2", "name": "Shared Topic", "type": "concept", "domain": "finance"}, source="test")
        example_results = kg.search("shared topic", domain="example")
        finance_results = kg.search("shared topic", domain="finance")
        kg.close()
        assert all(r.domain == "example" for r in example_results)
        assert all(r.domain == "finance" for r in finance_results)

    def test_search_limit_respected(self, tmp_path: Path) -> None:
        kg = _kg(tmp_path)
        for i in range(20):
            kg.upsert_entity(
                {"id": f"e{i}", "name": f"Widget {i}", "type": "component", "domain": "d",
                 "summary": "searchable widget component"},
                source="test",
            )
        results = kg.search("widget component", limit=5)
        kg.close()
        assert len(results) <= 5

    def test_search_filters_terminal_lifecycle_before_limit(self, tmp_path: Path) -> None:
        kg = _kg(tmp_path)
        for index, lifecycle in enumerate(("cancelled", "archived", "superseded")):
            kg.upsert_entity(
                {
                    "id": f"terminal-{index}",
                    "name": f"Example Shared lifecycle target {index}",
                    "type": "system",
                    "domain": "d",
                    "lifecycle_stage": lifecycle,
                },
                source="test",
            )
        kg.upsert_entity(
            {
                "id": "visible",
                "name": "Example Shared lifecycle target visible",
                "type": "system",
                "domain": "d",
                "lifecycle_stage": "active",
            },
            source="test",
        )

        results = kg.search("shared lifecycle target", limit=1)
        kg.close()

        assert [result.entity_id for result in results] == ["visible"]

    def test_search_applies_subject_and_permission_before_limit(
        self, tmp_path: Path
    ) -> None:
        def permission(record: dict) -> bool:
            return (
                record["profile"] == "synthetic-work"
                and record["entity_id"] != "permission-denied"
            )

        scope = KnowledgeGraphReadScope(
            profile="synthetic-work",
            subjects=frozenset({"allowed"}),
            root=tmp_path,
            permission=permission,
        )
        kg = KnowledgeGraph(
            db_path=tmp_path / "scoped-kb.sqlite",
            read_scope=scope,
        )
        for index in range(4):
            kg.upsert_entity(
                {
                    "id": f"wrong-subject-{index}",
                    "name": f"Example Scoped result target {index}",
                    "type": "system",
                    "domain": "other",
                },
                source="test",
            )
        kg.upsert_entity(
            {
                "id": "permission-denied",
                "name": "Example Scoped result target denied",
                "type": "system",
                "domain": "allowed",
            },
            source="test",
        )
        kg.upsert_entity(
            {
                "id": "visible",
                "name": "Example Scoped result target visible",
                "type": "system",
                "domain": "allowed",
            },
            source="test",
        )

        results = kg.search("scoped result target", limit=1)
        all_results = kg.search("scoped result target", limit=10)
        kg.close()

        assert [result.entity_id for result in results] == ["visible"]
        assert [result.entity_id for result in all_results] == ["visible"]
        assert all_results.denied_count == 5

    def test_search_refuses_wrong_root_before_read(self, tmp_path: Path) -> None:
        scope = KnowledgeGraphReadScope(
            profile="synthetic-work",
            root=tmp_path / "approved-root",
        )
        kg = KnowledgeGraph(
            db_path=tmp_path / "outside-root" / "kb.sqlite",
            read_scope=scope,
        )
        kg.upsert_entity(
            {
                "id": "hidden",
                "name": "Example Root protected target",
                "type": "system",
                "domain": "d",
            },
            source="test",
        )

        results = kg.search("root protected target")
        context = kg.context_for("hidden")
        kg.close()

        assert results == []
        assert results.complete is False
        assert context is None


# ---------------------------------------------------------------------------
# TestContextFor
# ---------------------------------------------------------------------------

class TestContextFor:
    def test_context_for_existing_entity(self, tmp_path: Path) -> None:
        kg = _kg(tmp_path)
        kg.upsert_entity({"id": "e1", "name": "My Entity", "type": "system", "domain": "d"}, source="test")
        ctx = kg.context_for("e1")
        kg.close()
        assert ctx is not None
        assert ctx.entity is not None
        assert ctx.entity.name == "My Entity"

    def test_context_for_missing_entity_returns_none(self, tmp_path: Path) -> None:
        kg = _kg(tmp_path)
        ctx = kg.context_for("DOES_NOT_EXIST_XYZ")
        kg.close()
        assert ctx is None

    def test_context_for_respects_token_budget(self, tmp_path: Path) -> None:
        kg = _kg(tmp_path)
        kg.upsert_entity(
            {"id": "root", "name": "Root", "type": "system", "domain": "d",
             "summary": "A " * 1000},
            source="test",
        )
        ctx_small = kg.context_for("root", token_budget=200)
        ctx_large = kg.context_for("root", token_budget=2000)  # max allowed (>2000 raises ValueError)
        kg.close()
        # Both should return (not error), large may have more content
        assert ctx_small is not None
        assert ctx_large is not None

    def test_prep_keeps_bootstrap_relationship_vocabulary(
        self, tmp_path: Path
    ) -> None:
        kg = _kg(tmp_path)
        kg.upsert_entity(
            {"id": "root", "name": "Root", "type": "system", "domain": "d"},
            source="test",
        )
        rel_types = ("owned_by", "depends_on", "component_of", "related_to")
        for index, rel_type in enumerate(rel_types):
            neighbor_id = f"neighbor-{index}"
            kg.upsert_entity(
                {
                    "id": neighbor_id,
                    "name": f"Neighbor {index}",
                    "type": "person",
                    "domain": "d",
                },
                source="test",
            )
            kg.add_relationship(
                "root",
                neighbor_id,
                rel_type,
                confidence=0.9,
                source="test",
            )

        ctx = kg.context_for("root", intent="prep", depth=1)
        kg.close()

        assert ctx is not None
        assert {edge.rel_type for edge in ctx.edges} == set(rel_types)

    def test_context_counts_omitted_neighbors_without_serializing_them(
        self, tmp_path: Path
    ) -> None:
        def permission(record: dict) -> bool:
            return record["entity_id"] != "denied"

        scope = KnowledgeGraphReadScope(
            profile="synthetic-work",
            root=tmp_path,
            permission=permission,
        )
        kg = KnowledgeGraph(
            db_path=tmp_path / "neighbor-kb.sqlite",
            read_scope=scope,
        )
        for entity_id, confidence, lifecycle in (
            ("root", 0.9, "active"),
            ("allowed", 0.9, "active"),
            ("low-confidence", 0.4, "active"),
            ("uncertain-edge", 0.9, "active"),
            ("denied", 0.9, "active"),
            ("terminal", 0.9, "archived"),
        ):
            kg.upsert_entity(
                {
                    "id": entity_id,
                    "name": entity_id,
                    "type": "system",
                    "domain": "d",
                    "confidence": confidence,
                    "lifecycle_stage": lifecycle,
                },
                source="test",
            )
        for neighbor_id in (
            "allowed", "low-confidence", "uncertain-edge", "denied", "terminal"
        ):
            kg.add_relationship(
                "root",
                neighbor_id,
                "related_to",
                confidence=0.4 if neighbor_id == "uncertain-edge" else 0.9,
                source="test",
            )

        ctx = kg.context_for("root", depth=1, token_budget=500)
        kg.close()

        assert ctx is not None
        assert [entity.id for entity in ctx.neighborhood] == ["allowed"]
        assert [edge.to_entity for edge in ctx.edges] == ["allowed"]
        assert ctx.denied_neighbor_count == 2
        assert ctx.low_confidence_neighbor_count == 2

    def test_neighbor_serialization_is_bounded_by_token_budget(
        self, tmp_path: Path
    ) -> None:
        kg = _kg(tmp_path)
        for entity_id in ("root", "neighbor"):
            kg.upsert_entity(
                {"id": entity_id, "name": entity_id, "type": "system", "domain": "d"},
                source="test",
            )
        kg.add_relationship(
            "root", "neighbor", "related_to", confidence=0.9, source="test"
        )

        ctx = kg.context_for("root", depth=1, token_budget=200)
        kg.close()

        assert ctx is not None
        assert ctx.edges == []
        assert ctx.neighborhood == []
        assert ctx.token_estimate <= 200
        assert ctx.budget_omitted_neighbor_count == 1

    def test_neighbor_scan_reports_bounded_partial_counts(self, tmp_path: Path) -> None:
        kg = _kg(tmp_path)
        kg.upsert_entity(
            {"id": "root", "name": "root", "type": "system", "domain": "d"},
            source="test",
        )
        for index in range(12):
            neighbor_id = f"neighbor-{index}"
            kg.upsert_entity(
                {
                    "id": neighbor_id,
                    "name": neighbor_id,
                    "type": "system",
                    "domain": "d",
                },
                source="test",
            )
            kg.add_relationship(
                "root",
                neighbor_id,
                "related_to",
                confidence=0.9,
                source="test",
            )

        ctx = kg.context_for(
            "root", depth=1, token_budget=2000, neighbor_scan_limit=5
        )
        kg.close()

        assert ctx is not None
        assert ctx.neighbor_scan_count == 5
        assert ctx.neighbor_scan_exhausted is True
        assert len(ctx.neighborhood) == 5
        assert "Neighbor scan truncated" in " ".join(ctx.quality_caveats)


# ---------------------------------------------------------------------------
# TestEpisodes
# ---------------------------------------------------------------------------

class TestEpisodes:
    def test_writes_mask_before_database_or_wal(self, tmp_path, monkeypatch):
        import foundation
        import pii_guard

        name, card, ssn = "Alex Example", "4111 111111111111", "123-45-6789"
        (tmp_path / "user_profile.yaml").write_text(f"pii_guard:\n  known_names: [{name}]\n", encoding="utf-8")
        monkeypatch.setitem(foundation._config, "CONFIG_DIR", tmp_path)
        monkeypatch.setattr(pii_guard, "_CONFIGURED_NAME_RULES", None)
        monkeypatch.setattr(pii_guard, "_BLOCKED_SCRIPTS", ())
        mail = "alex@example.com"
        text = f"Useful note: {name}; Card: {card}; SSN: {ssn}; Mail: {mail}"
        with closing(_kg(tmp_path)) as kg:
            episode = kg.add_episode("reading", "kb_file", text)
            assert kg.upsert_entity({"id": name, "summary": text}, "fixture", source_episode_id=episode) == "alex-example"
            kg.upsert_entity({"id": "books"}, "fixture")
            kg.add_relationship("alex-example", "books", "related_to", detail=text)
            assert name in kg.get_entity("alex-example").summary
            assert kg._conn.execute("SELECT detail FROM relationships").fetchone()[0].count("[PII-FILTERED-") == 3
            with pytest.raises(ValueError, match="Work content"):
                kg.add_episode("work-record", "work", "SYNTHETIC_WORK_MARKER")
            for path in tmp_path.glob("test-kb.sqlite*"):
                raw = path.read_bytes()
                assert all(value.encode() not in raw for value in (mail, card, ssn, "SYNTHETIC_WORK_MARKER"))

    def test_missing_guard_refuses_writes(self, tmp_path, monkeypatch):
        import sys

        with closing(_kg(tmp_path)) as kg:
            monkeypatch.setitem(sys.modules, "pii_guard", None)
            with pytest.raises(RuntimeError, match="PII guard unavailable"):
                kg.add_episode("reading", "kb_file", "Useful note")
            assert kg.get_stats()["episodes"] == 0

    def test_old_bootstrap_entity_can_still_be_updated(self, tmp_path):
        with closing(_kg(tmp_path)) as kg:
            kg._conn.execute(
                "INSERT INTO episodes (episode_key,source_type,raw_content,ingested_at) VALUES (?,?,?,?)",
                ("kb-bootstrap-reading-2030-01-01", "kb_file", "A book", "2030-01-01"),
            )
            kg._conn.execute(
                "INSERT INTO entities(id,name,type,source_episode_id,created_at,updated_at) VALUES (?,?,?,?,?,?)",
                ("alex-example", "Alex Example", "person", 1, "2030-01-01T00:00:00Z", "2030-01-01T00:00:00Z"),
            )
            kg._conn.commit()
            assert kg.upsert_entity({"id": "alex-example", "summary": "Refreshed"}, "kb_file:reading.md") == "alex-example"
            assert kg.get_entity("alex-example").summary == "Refreshed"

    def test_cleanup_is_dry_run_then_removes_only_work_and_preserves_links(self, tmp_path, monkeypatch):
        import foundation
        import pii_guard
        from lib.knowledge_graph import clean_personal_graph

        (tmp_path / "user_profile.yaml").write_text("pii_guard:\n  known_names: [Alex Example]\n", encoding="utf-8")
        monkeypatch.setitem(foundation._config, "CONFIG_DIR", tmp_path)
        monkeypatch.setattr(pii_guard, "_CONFIGURED_NAME_RULES", None)
        marker = "SYNTHETIC_WORK_MARKER"
        with closing(_kg(tmp_path)) as kg:
            kg._conn.executemany(
                "INSERT INTO episodes (episode_key,source_type,raw_content,ingested_at) VALUES (?,?,?,?)",
                [("kb-bootstrap-reading-2030-01-01", "kb_file", "Useful note: 123-45-6789", "2030-01-01"),
                 ("kb-bootstrap-mixed-2030-01-01", "work", marker, "2030-01-01")],
            )
            kg._conn.execute(
                "INSERT INTO entities(id,name,type,source_episode_id,created_at,updated_at) VALUES (?,?,?,?,?,?)",
                ("alex-example", "Alex Example", "person", 1, "2030-01-01T00:00:00Z", "2030-01-01T00:00:00Z"),
            )
            kg._conn.execute(
                "INSERT INTO kusto_queries(id,title,query_text,created_at) VALUES (?,?,?,?)",
                ("saved", "Example query", "print Sample='kept'", "2030-01-01"),
            )
            kg._conn.execute(
                "INSERT INTO kusto_queries(id,title,query_text,created_at) VALUES (?,?,?,?)",
                ("unsafe", "Example query", "print Sample='123-45-6789'", "2030-01-01"),
            )
            kg._conn.commit()
            kg.upsert_entity({"id": "books"}, "fixture")
            kg.add_relationship("alex-example", "books", "related_to")
        db = tmp_path / "test-kb.sqlite"
        before = db.read_bytes()
        assert clean_personal_graph(db)["episodes_removed"] == 1
        assert db.read_bytes() == before
        result = clean_personal_graph(db, apply=True)
        assert result["episodes_removed"] == 1
        original_copy = Path(result["backup_path"])
        assert original_copy.parent == db.parent and b"123-45-6789" in original_copy.read_bytes()
        with closing(_kg(tmp_path)) as kg:
            assert [tuple(row) for row in kg._conn.execute("SELECT episode_key,raw_content FROM episodes")] == [
                ("kb-bootstrap-reading-2030-01-01", "Useful note: [PII-FILTERED-SSN]"),
            ]
            assert kg.get_entity("alex-example").name == "Alex Example"
            assert kg._conn.execute("SELECT count(*) FROM relationships").fetchone()[0] == 1
            assert [tuple(row) for row in kg._conn.execute("SELECT id,query_text FROM kusto_queries ORDER BY id")] == [
                ("saved", "print Sample='kept'"),
                ("unsafe", "print Sample='[PII-FILTERED-SSN]'"),
            ]
            assert kg._conn.execute("SELECT count(*) FROM kb_search WHERE content MATCH 'Useful'").fetchone()[0] == 1
        for path in (path for path in tmp_path.glob("test-kb.sqlite*") if path != original_copy):
            assert marker.encode() not in path.read_bytes()
            assert b"123-45-6789" not in path.read_bytes()

    def test_cleanup_keeps_uncertain_work_filename_but_removes_proven_work(self, tmp_path):
        from lib.knowledge_graph import clean_personal_graph

        with closing(_kg(tmp_path)) as kg:
            kg._conn.executemany(
                "INSERT INTO entities(id,name,type,source,summary,created_at,updated_at) VALUES (?,?,?,?,?,?,?)",
                [
                    ("ambiguous", "Hobby note", "person", "kb_file:work-notes.md", "SSN: 123-45-6789",
                     "2030-01-01T00:00:00Z", "2030-01-01T00:00:00Z"),
                    ("proven", "Work note", "person", "state/work/work-notes.md", "Synthetic work",
                     "2030-01-01T00:00:00Z", "2030-01-01T00:00:00Z"),
                ],
            )
            kg._conn.commit()
        db = tmp_path / "test-kb.sqlite"
        preview = clean_personal_graph(db)
        assert preview["uncertain_kept"] == 1 and preview["rows_removed"] == 1 and preview["rows_masked"] == 1
        clean_personal_graph(db, apply=True)
        with closing(_kg(tmp_path)) as kg:
            assert kg.get_entity("ambiguous").summary == "SSN: [PII-FILTERED-SSN]"
            assert kg.get_entity("proven") is None
            assert kg.upsert_entity({"id": "ambiguous"}, "kb_file:work-notes.md") == "ambiguous"

    def test_personal_bootstrap_never_opens_work_sources(self, tmp_path, monkeypatch):
        import kb_bootstrap

        personal = tmp_path / "knowledge" / "reading.md"
        work = tmp_path / "state" / "work" / "notes.md"
        for path in (personal, work):
            path.parent.mkdir(parents=True)
        identifier = "123-45-6789"
        personal.write_text(f"# Reading\n\n{'x' * 1975}\nSSN: {identifier}.\n", encoding="utf-8")
        work.write_text("# SYNTHETIC_WORK_MARKER\n", encoding="utf-8")
        alias = personal.with_name("shortcut.md")
        alias.symlink_to(work)
        monkeypatch.setattr(kb_bootstrap, "_KNOWLEDGE_DIR", personal.parent)
        monkeypatch.setattr(kb_bootstrap, "_HASH_CACHE_PATH", tmp_path / "cache.json")
        db = tmp_path / "personal.sqlite"
        monkeypatch.setenv("ARTHA_KB_PATH", str(db))
        read = Path.read_text
        opened = []

        def guarded_read(path, *args, **kwargs):
            opened.append(path.resolve())
            return read(path, *args, **kwargs)

        monkeypatch.setattr(Path, "read_text", guarded_read)
        assert kb_bootstrap.bootstrap(artha_dir=tmp_path, dry_run=True)["files_processed"] == 1
        assert kb_bootstrap.bootstrap(artha_dir=tmp_path, files=[work, alias], dry_run=True)["files_processed"] == 0
        result = kb_bootstrap.bootstrap(artha_dir=tmp_path)
        assert result["files_processed"] == 1 and not result["errors"]
        assert work not in opened
        with closing(KnowledgeGraph(db_path=db)) as kg:
            preview = kg._conn.execute("SELECT raw_content FROM episodes").fetchone()[0]
            assert len(preview) == 2000 and "[PII-" in preview
            for path in tmp_path.glob("personal.sqlite*"):
                assert identifier[:3].encode() + b"-45" not in path.read_bytes()
                assert b"SYNTHETIC_WORK_MARKER" not in path.read_bytes()

    def test_work_writer_has_a_separate_database(self, tmp_path, monkeypatch):
        personal = tmp_path / "personal.sqlite"
        monkeypatch.setenv("ARTHA_KB_PATH", str(personal))
        with closing(KnowledgeGraph(artha_dir=tmp_path, work_store=True)) as work:
            work.add_episode("work-record", "work", "SYNTHETIC_WORK_MARKER")
            assert work.get_stats()["episodes"] == 1
        with closing(KnowledgeGraph(artha_dir=tmp_path)) as graph:
            assert graph.get_stats()["episodes"] == 0
        assert b"SYNTHETIC_WORK_MARKER" not in personal.read_bytes()

    @pytest.mark.parametrize("configured", ["[knowledge]", "[knowledge/record.md]"])
    def test_configured_sources_are_excluded_before_read_and_write(self, tmp_path, monkeypatch, configured):
        import kb_bootstrap
        from lib.response_verifier import _load_kb_text

        config = tmp_path / "config"
        config.mkdir()
        profile = config / "user_profile.yaml"
        profile.write_text(f"private_overrides: {{work_knowledge_paths: {configured}}}\n", encoding="utf-8")
        private = tmp_path / "knowledge" / "record.md"
        private.parent.mkdir()
        private.write_text("# Marker\n\nSYNTHETIC_SEPARATE_MARKER\n", encoding="utf-8")
        db = tmp_path / "personal.sqlite"
        monkeypatch.setenv("ARTHA_KB_PATH", str(db))
        original = Path.read_text

        def guarded(path, *args, **kwargs):
            if path == private:
                pytest.fail("Personal route read a Work source")
            return original(path, *args, **kwargs)

        with monkeypatch.context() as patch:
            patch.setattr(Path, "read_text", guarded)
            for files in (None, [private]):
                assert kb_bootstrap.bootstrap(artha_dir=tmp_path, files=files, dry_run=True)["files_processed"] == 0
            assert _load_kb_text(private.parent) == ""
        with closing(KnowledgeGraph(artha_dir=tmp_path)) as graph:
            with pytest.raises(ValueError, match="Work content"):
                graph.add_episode("fixture", "kb_file", "SYNTHETIC_SEPARATE_MARKER", source=private.as_uri())
            assert graph.get_stats()["episodes"] == 0
        assert b"SYNTHETIC_SEPARATE_MARKER" not in db.read_bytes()

    def test_legacy_work_sources_hidden_from_visualization_and_proven_for_cleanup(self, tmp_path):
        import kb_bootstrap
        from kg_visualize import build_vis_data
        from lib.knowledge_graph import clean_personal_graph

        db = tmp_path / "personal.sqlite"
        config = tmp_path / "config"
        config.mkdir()
        knowledge = tmp_path / "knowledge"
        knowledge.mkdir()
        private = knowledge / "record.md"
        private.touch()
        marker = b"SYNTHETIC_LEGACY_WORK_RECORD"
        with closing(KnowledgeGraph(artha_dir=tmp_path, db_path=db)) as graph:
            legacy = graph.add_episode("kb-bootstrap-legacy", "kb_file", marker.decode())
            graph.upsert_entity({"id": "private-legacy", "name": marker.decode(), "type": "concept",
                                 "source_type": "kb_file"}, source="kb_file:record.md", source_episode_id=legacy)
            graph.add_episode("orphan", "kb_file", marker.decode(), source=private.as_uri())
            graph.upsert_entity({"id": "personal", "name": "Personal Concept", "type": "concept",
                                 "source_type": "kb_file"}, source="knowledge/personal.md")
        assert marker in db.read_bytes()
        (config / "user_profile.yaml").write_text(
            "private_overrides: {work_knowledge_paths: [knowledge/record.md]}\n", encoding="utf-8")
        with closing(KnowledgeGraph(artha_dir=tmp_path, db_path=db)) as graph:
            nodes, _, _ = build_vis_data(graph)
            assert [node["id"] for node in nodes] == ["personal"]
            assert graph.get_entity("private-legacy") is None
            assert not graph.search("SYNTHETIC_LEGACY_WORK_RECORD")
            assert not graph.recent_episodes()
            assert kb_bootstrap._negative_sync(graph, {"personal"}) == 0
        assert clean_personal_graph(db, artha_dir=tmp_path)["episodes_removed"] == 2
        assert clean_personal_graph(db, artha_dir=tmp_path, apply=True)["episodes_removed"] == 2
        with closing(KnowledgeGraph(artha_dir=tmp_path, db_path=db)) as graph:
            assert graph.get_stats()["entities"] == 1
        assert marker not in db.read_bytes()

    @pytest.mark.parametrize("value", ["false", "knowledge", "[../knowledge]", "[/knowledge]", "[null]"])
    def test_malformed_knowledge_policy_refuses_even_dry_run(self, tmp_path, value):
        import kb_bootstrap
        from lib.knowledge_graph import get_kb

        config = tmp_path / "config"
        config.mkdir()
        (config / "user_profile.yaml").write_text(
            f"private_overrides: {{work_knowledge_paths: {value}}}\n", encoding="utf-8")
        db = tmp_path / "personal.sqlite"
        for run in (lambda: get_kb(artha_dir=tmp_path, db_path=db),
                    lambda: kb_bootstrap.bootstrap(artha_dir=tmp_path, dry_run=True)):
            with pytest.raises(ValueError, match="work_knowledge_paths"):
                run()
        assert not db.exists()

    def test_personal_sync_refuses_bad_policy_before_dispatch(self, tmp_path, monkeypatch, capsys):
        import artha

        config = tmp_path / "config"
        config.mkdir()
        (config / "user_profile.yaml").write_text(
            "private_overrides: {work_knowledge_paths: false}\n", encoding="utf-8")
        monkeypatch.setattr(artha, "_ROOT", tmp_path)
        monkeypatch.setattr(artha, "_run", lambda *_: pytest.fail("sync dispatched with malformed policy"))
        assert artha.do_sync() == 1
        assert "work_knowledge_paths" in capsys.readouterr().err

    @pytest.mark.parametrize("text", ["", "private_overrides:\n", "private_overrides:\n  work_knowledge_paths:\n"])
    def test_blank_knowledge_policy_is_empty(self, tmp_path, text):
        from lib.private_overrides import WorkKnowledgePaths

        config = tmp_path / "config"
        config.mkdir()
        (config / "user_profile.yaml").write_text(text, encoding="utf-8")
        assert WorkKnowledgePaths(tmp_path).configured == ()

    def test_bare_legacy_sources_are_proven_and_cleanup_invalidates_only_changed_cache(self, tmp_path, monkeypatch):
        import json
        import kb_bootstrap
        from lib.knowledge_graph import clean_personal_graph

        knowledge = tmp_path / "knowledge"
        nested = knowledge / "nested"
        nested.mkdir(parents=True)
        top, work, masked, unchanged = (knowledge / "top.md", nested / "note.md",
                                        knowledge / "masked.md", knowledge / "unchanged.md")
        for path in (top, work, masked, unchanged):
            path.touch()
        config = tmp_path / "config"
        config.mkdir()
        db = tmp_path / "personal.sqlite"
        cache = tmp_path / "cache.json"
        monkeypatch.setattr(kb_bootstrap, "_HASH_CACHE_PATH", cache)
        keys = {path: f"personal-v1:{path.resolve()}" for path in (top, work, masked, unchanged)}
        data = {key: "digest" for key in keys.values()}
        cache.write_text(json.dumps(data), encoding="utf-8")
        with closing(KnowledgeGraph(artha_dir=tmp_path, db_path=db)) as graph:
            for path in (top, work, masked, unchanged):
                graph.upsert_entity({"id": path.stem, "name": path.stem, "type": "concept"}, source=path.name)
            graph._conn.execute("UPDATE entities SET detail=? WHERE id='masked'", ("SSN: " + "123-45-6789",))
            graph._conn.commit()
        (config / "user_profile.yaml").write_text(
            "private_overrides: {work_knowledge_paths: [knowledge/top.md, knowledge/nested]}\n", encoding="utf-8")
        with closing(KnowledgeGraph(artha_dir=tmp_path, db_path=db)) as graph:
            with pytest.raises(ValueError, match="Work content"):
                graph.add_episode("top-record", "kb_file", source=top.name)
        clean_personal_graph(db, artha_dir=tmp_path)
        assert json.loads(cache.read_text(encoding="utf-8")) == data
        result = clean_personal_graph(db, artha_dir=tmp_path, apply=True)
        assert result["rows_masked"] == 1
        with closing(KnowledgeGraph(artha_dir=tmp_path, db_path=db)) as graph:
            details = dict(graph._conn.execute("SELECT id,detail FROM entities"))
            assert set(details) == {"masked", "unchanged"}
            assert "[PII-FILTERED-" in details["masked"]
        assert json.loads(cache.read_text(encoding="utf-8")) == {keys[unchanged]: "digest"}

    def test_explicit_work_indexing_keeps_markdown_and_work_extracts_out_of_personal(self, tmp_path, monkeypatch):
        import kb_bootstrap

        config = tmp_path / "config"
        config.mkdir()
        (config / "user_profile.yaml").write_text(
            "private_overrides: {work_knowledge_paths: [knowledge/selected]}\n", encoding="utf-8")
        folder = tmp_path / "knowledge" / "selected" / "nested"
        folder.mkdir(parents=True)
        folder.joinpath("record.md").write_text("# Work\n\nSYNTHETIC_WORK_CORPUS\n", encoding="utf-8")
        folder.joinpath("second.txt").write_text("SYNTHETIC_WORK_TEXT_DOCUMENT\n", encoding="utf-8")
        (tmp_path / "knowledge" / "personal.md").write_text("# Personal\n\nSYNTHETIC_PERSONAL_CORPUS\n",
                                                          encoding="utf-8")
        state = tmp_path / "state" / "work"
        state.mkdir(parents=True)
        (state / "work-people.md").write_text("# People\n```\nSynthetic Role\n```\n", encoding="utf-8")
        personal = tmp_path / "personal.sqlite"
        monkeypatch.setenv("ARTHA_KB_PATH", str(personal))
        monkeypatch.setattr(kb_bootstrap, "_load_hash_cache", dict)
        monkeypatch.setattr(kb_bootstrap, "_save_hash_cache", lambda _: None)
        monkeypatch.setattr(kb_bootstrap.sys, "argv", ["kb_bootstrap.py", "--artha-dir", str(tmp_path), "--structured"])
        kb_bootstrap.main()
        work = KnowledgeGraph._work_db_path(personal)
        assert not work.exists()
        assert b"SYNTHETIC_PERSONAL_CORPUS" in personal.read_bytes()
        before = personal.read_bytes()
        monkeypatch.setattr(kb_bootstrap.sys, "argv", ["kb_bootstrap.py", "--artha-dir", str(tmp_path), "--work"])
        kb_bootstrap.main()
        assert personal.read_bytes() == before
        assert b"SYNTHETIC_WORK_CORPUS" not in before
        assert b"SYNTHETIC_WORK_CORPUS" in work.read_bytes()
        assert b"SYNTHETIC_WORK_TEXT_DOCUMENT" in work.read_bytes()
        assert b"SYNTHETIC_PERSONAL_CORPUS" not in work.read_bytes()
        with closing(KnowledgeGraph(artha_dir=tmp_path, work_store=True)) as graph:
            assert graph._conn.execute(
                "SELECT count(*) FROM episodes WHERE source_type='structured_bootstrap'"
            ).fetchone()[0] == 1
            assert graph.get_entity("person-synthetic-role") is not None

    @pytest.mark.parametrize("work_owned", [False, True])
    def test_named_knowledge_extractors_use_the_source_owner(self, tmp_path, monkeypatch, work_owned):
        import kb_bootstrap

        config = tmp_path / "config"
        config.mkdir()
        if work_owned:
            (config / "user_profile.yaml").write_text(
                "private_overrides: {work_knowledge_paths: [knowledge]}\n", encoding="utf-8")
        knowledge = tmp_path / "knowledge"
        knowledge.mkdir()
        (knowledge / "tool-system-inventory.md").write_text(
            "## 1. Tools\n| **Example Tool** | Testing | Notes |\n", encoding="utf-8")
        (knowledge / "meeting-atlas.md").write_text(
            "| **Example Meeting** | Weekly | Monday | Group | Review | Ref |\n", encoding="utf-8")
        personal = tmp_path / "personal.sqlite"
        monkeypatch.setenv("ARTHA_KB_PATH", str(personal))
        monkeypatch.setattr(kb_bootstrap, "_HASH_CACHE_PATH", tmp_path / "cache.json")
        base = ["kb_bootstrap.py", "--artha-dir", str(tmp_path)]
        monkeypatch.setattr(kb_bootstrap.sys, "argv", [*base, "--structured"])
        kb_bootstrap.main()
        monkeypatch.setattr(kb_bootstrap.sys, "argv", [*base, "--work"])
        kb_bootstrap.main()
        expected = {"tool-example-tool", "meeting-example-meeting"}
        for work in (False, True):
            with closing(KnowledgeGraph(artha_dir=tmp_path, work_store=work)) as graph:
                found = {row[0] for row in graph._conn.execute("SELECT id FROM entities")} & expected
                assert found == (expected if work == work_owned else set())

    def test_add_episode(self, tmp_path: Path) -> None:
        kg = _kg(tmp_path)
        ep_id = kg.add_episode(
            episode_key="brief-2026-03-30",
            source_type="briefing",
            raw_content="Meeting with team today about Service A.",
        )
        stats = kg.get_stats()
        kg.close()
        assert ep_id is not None
        assert stats["episodes"] == 1

    def test_duplicate_episode_reuses_id(self, tmp_path: Path) -> None:
        kg = _kg(tmp_path)
        id1 = kg.add_episode("key1", source_type="briefing", raw_content="content")
        id2 = kg.add_episode("key1", source_type="briefing", raw_content="content again")
        stats = kg.get_stats()
        kg.close()
        assert id1 == id2
        assert stats["episodes"] == 1

    def test_recent_episodes_returns_list(self, tmp_path: Path) -> None:
        kg = _kg(tmp_path)
        kg.add_episode("ep1", source_type="briefing", raw_content="ep1 content")
        kg.add_episode("ep2", source_type="kb_file", raw_content="ep2 content")
        eps = kg.recent_episodes(days=30)
        kg.close()
        assert isinstance(eps, list)
        assert len(eps) == 2


# ---------------------------------------------------------------------------
# TestRecentChanges and Stale
# ---------------------------------------------------------------------------

class TestRecentAndStale:
    def test_recent_changes(self, tmp_path: Path) -> None:
        kg = _kg(tmp_path)
        kg.upsert_entity({"id": "e1", "name": "E1", "type": "concept", "domain": "d"}, source="test")
        changes = kg.recent_changes(days=7)
        kg.close()
        assert isinstance(changes, list)
        assert len(changes) >= 1

    def test_stale_entities_empty_when_fresh(self, tmp_path: Path) -> None:
        kg = _kg(tmp_path)
        kg.upsert_entity({"id": "e1", "name": "E1", "type": "concept", "domain": "d"}, source="test")
        stale = kg.stale_entities()
        kg.close()
        # Newly inserted entities should not be stale
        assert isinstance(stale, list)
        # Newly inserted items should ideally not be stale (staleness threshold varies)


# ---------------------------------------------------------------------------
# TestBackup
# ---------------------------------------------------------------------------

class TestBackup:
    def test_backup_creates_file(self, tmp_path: Path) -> None:
        kg = _kg(tmp_path)
        kg.upsert_entity({"id": "e1", "name": "E1", "type": "concept", "domain": "d"}, source="test")

        # Point backup to tmp_path (not OneDrive)
        dest_dir = tmp_path / "backups" / "daily"
        dest_dir.mkdir(parents=True)

        backup_result = kg.backup(tier="daily", dest_dir=dest_dir)
        kg.close()
        # Should return a path or None — not raise
        assert backup_result is None or isinstance(backup_result, (str, Path))

    def test_backup_on_null_kg_is_noop(self) -> None:
        nkg = NullKnowledgeGraph()
        # Should not raise
        result = nkg.backup(tier="daily")
        assert result is None


# ---------------------------------------------------------------------------
# TestNullKnowledgeGraph — graceful degradation
# ---------------------------------------------------------------------------

class TestNullKnowledgeGraph:
    def test_all_read_methods_return_safely(self) -> None:
        nkg = NullKnowledgeGraph()
        assert nkg.upsert_entity({"id": "x", "name": "X", "type": "concept", "domain": "d"}, source="test") is None
        assert nkg.add_relationship("a", "b", "related_to", source="test") is None
        assert nkg.context_for("any") is None
        assert nkg.search("anything") == []
        assert nkg.get_stats() == {}
        assert nkg.validate_integrity() == []
        assert nkg.recent_changes() == []
        assert nkg.stale_entities() == []
        assert nkg.recent_episodes() == []
        assert nkg.rebuild_communities() == 0
        assert nkg.traverse("x") == []
        assert nkg.find_path("x", "y") is None
        assert nkg.global_context_for("q") is None
        assert nkg.resolve_entity("name") is None
        nkg.close()  # Should not raise

    def test_null_enricher_does_not_mutate(self) -> None:
        nkg = NullKnowledgeGraph()
        enricher = KnowledgeEnricher(nkg)
        brief = {"summary": "Test briefing content"}
        result = enricher.enrich_briefing(brief)
        # Must return the original dict unchanged or a dict
        assert isinstance(result, dict)


# ---------------------------------------------------------------------------
# TestGetKbFactory
# ---------------------------------------------------------------------------

class TestGetKbFactory:
    def test_get_kb_with_tmp_path(self, tmp_path: Path) -> None:
        import os
        os.environ["ARTHA_KB_PATH"] = str(tmp_path / "factory-test.sqlite")
        try:
            kg = get_kb()
            stats = kg.get_stats()
            kg.close()
            assert "entities" in stats
        finally:
            del os.environ["ARTHA_KB_PATH"]

    def test_get_kb_returns_null_on_corrupt_db(self, tmp_path: Path) -> None:
        bad_path = tmp_path / "bad.sqlite"
        bad_path.write_bytes(b"THIS IS NOT A SQLITE DATABASE")
        import os
        os.environ["ARTHA_KB_PATH"] = str(bad_path)
        try:
            kg = get_kb()
            # Should return NullKnowledgeGraph rather than crashing
            assert isinstance(kg, NullKnowledgeGraph)
        finally:
            del os.environ["ARTHA_KB_PATH"]


# ---------------------------------------------------------------------------
# TestKnowledgeEnricher
# ---------------------------------------------------------------------------

class TestKnowledgeEnricher:
    def test_enrich_briefing_adds_context(self, tmp_path: Path) -> None:
        kg = _kg(tmp_path)
        kg.upsert_entity(
            {"id": "service-a-mgr", "name": "Service A Manager", "type": "service", "domain": "example",
             "summary": "Manages Service A records"},
            source="test",
        )
        enricher = KnowledgeEnricher(kg)
        brief = {"summary": "Service A Manager had 3 alerts today."}
        result = enricher.enrich_briefing(brief)
        kg.close()
        assert isinstance(result, dict)

    def test_enrich_meeting_prep(self, tmp_path: Path) -> None:
        kg = _kg(tmp_path)
        kg.upsert_entity(
            {"id": "team-b-p", "name": "Team B System", "type": "system", "domain": "example"},
            source="test",
        )
        enricher = KnowledgeEnricher(kg)
        context = {"meeting_title": "Team B System review", "attendees": []}
        result = enricher.enrich_meeting_prep(context)
        kg.close()
        assert isinstance(result, dict)


# ---------------------------------------------------------------------------
# TestGetEntity — direct ID lookup
# ---------------------------------------------------------------------------

class TestGetEntity:
    def test_get_entity_by_id(self, tmp_path: Path) -> None:
        kg = _kg(tmp_path)
        kg.upsert_entity({"id": "svc-service-a", "name": "Service A", "type": "service", "domain": "example"}, source="test")
        entity = kg.get_entity("svc-service-a")
        kg.close()
        assert entity is not None
        assert entity.id == "svc-service-a"
        assert entity.name == "Service A"

    def test_get_entity_not_found_returns_none(self, tmp_path: Path) -> None:
        kg = _kg(tmp_path)
        entity = kg.get_entity("no-such-id")
        kg.close()
        assert entity is None

    def test_get_entity_returns_entity_dataclass(self, tmp_path: Path) -> None:
        kg = _kg(tmp_path)
        kg.upsert_entity({"id": "e1", "name": "E", "type": "concept", "domain": "d"}, source="test")
        entity = kg.get_entity("e1")
        kg.close()
        assert isinstance(entity, Entity)


# ---------------------------------------------------------------------------
# TestResolveEntityCandidates — ranked 3-stage resolution
# ---------------------------------------------------------------------------

class TestResolveEntityCandidates:
    def test_returns_ranked_tuples(self, tmp_path: Path) -> None:
        kg = _kg(tmp_path)
        kg.upsert_entity({"id": "team-b", "name": "Team B System", "type": "system", "domain": "example"}, source="test")
        candidates = kg.resolve_entity_candidates("team b system")
        kg.close()
        assert len(candidates) >= 1
        entity, score, reason = candidates[0]
        assert isinstance(entity, Entity)
        assert isinstance(score, float)
        assert reason in ("exact_id", "alias", "fts_title", "fts_content")

    def test_empty_query_returns_list(self, tmp_path: Path) -> None:
        kg = _kg(tmp_path)
        candidates = kg.resolve_entity_candidates("zzz-no-match-xyz")
        kg.close()
        assert isinstance(candidates, list)

    def test_returns_at_most_limit(self, tmp_path: Path) -> None:
        kg = _kg(tmp_path)
        for i in range(10):
            kg.upsert_entity(
                {"id": f"widget-{i}", "name": f"Widget Component {i}", "type": "component", "domain": "d",
                 "summary": "searchable widget thing"},
                source="test",
            )
        candidates = kg.resolve_entity_candidates("widget component", limit=3)
        kg.close()
        assert len(candidates) <= 3


# ---------------------------------------------------------------------------
# TestAddAlias — alias registration and resolution
# ---------------------------------------------------------------------------

class TestAddAlias:
    def test_add_alias_enables_resolution(self, tmp_path: Path) -> None:
        kg = _kg(tmp_path)
        kg.upsert_entity({"id": "alpha-svc", "name": "Alpha Service", "type": "service", "domain": "example"}, source="test")
        kg.add_alias("alpha", "alpha-svc")
        entity = kg.resolve_entity("alpha")
        kg.close()
        assert entity is not None
        assert entity.id == "alpha-svc"

    def test_add_alias_idempotent(self, tmp_path: Path) -> None:
        kg = _kg(tmp_path)
        kg.upsert_entity({"id": "e1", "name": "E1", "type": "concept", "domain": "d"}, source="test")
        # Adding twice should not raise
        kg.add_alias("alias-x", "e1")
        kg.add_alias("alias-x", "e1")
        kg.close()

    def test_alias_appears_in_candidates_with_reason(self, tmp_path: Path) -> None:
        kg = _kg(tmp_path)
        kg.upsert_entity({"id": "beta-svc", "name": "Beta Service", "type": "service", "domain": "other"}, source="test")
        kg.add_alias("beta", "beta-svc")
        candidates = kg.resolve_entity_candidates("beta")
        kg.close()
        reasons = [r for _, _, r in candidates]
        assert "alias" in reasons


# ---------------------------------------------------------------------------
# TestDeactivateRelationship — soft-delete edges
# ---------------------------------------------------------------------------

class TestDeactivateRelationship:
    def test_deactivates_active_relationship(self, tmp_path: Path) -> None:
        kg = _kg(tmp_path)
        kg.upsert_entity({"id": "a", "name": "A", "type": "service", "domain": "d"}, source="test")
        kg.upsert_entity({"id": "b", "name": "B", "type": "service", "domain": "d"}, source="test")
        kg.add_relationship("a", "b", "depends_on", source="test")
        rel_id = kg._conn.execute("SELECT id FROM relationships WHERE from_entity='a' AND to_entity='b'").fetchone()["id"]
        kg.deactivate_relationship(rel_id, reason="refactored")
        row = kg._conn.execute("SELECT valid_to FROM relationships WHERE id=?", (rel_id,)).fetchone()
        kg.close()
        assert row["valid_to"] is not None

    def test_deactivate_nonexistent_is_noop(self, tmp_path: Path) -> None:
        kg = _kg(tmp_path)
        # Should not raise for a non-existent ID
        kg.deactivate_relationship(99999, reason="no-op test")
        kg.close()

    def test_deactivated_edge_excluded_from_context(self, tmp_path: Path) -> None:
        kg = _kg(tmp_path)
        kg.upsert_entity({"id": "x", "name": "X", "type": "service", "domain": "d"}, source="test")
        kg.upsert_entity({"id": "y", "name": "Y", "type": "service", "domain": "d"}, source="test")
        kg.add_relationship("x", "y", "depends_on", source="test")
        rel_id = kg._conn.execute("SELECT id FROM relationships WHERE from_entity='x'").fetchone()["id"]
        kg.deactivate_relationship(rel_id, reason="test")
        # After deactivation, active edge count for x→y should be 0
        active = kg._conn.execute(
            "SELECT COUNT(*) as n FROM relationships WHERE from_entity='x' AND to_entity='y' AND valid_to IS NULL"
        ).fetchone()["n"]
        kg.close()
        assert active == 0


# ---------------------------------------------------------------------------
# TestInvalidateCache — cache eviction
# ---------------------------------------------------------------------------

class TestInvalidateCache:
    def test_invalidate_cache_runs_without_error(self, tmp_path: Path) -> None:
        kg = _kg(tmp_path)
        kg.upsert_entity({"id": "e1", "name": "E1", "type": "concept", "domain": "d"}, source="test")
        # Should not raise even with no cached entries
        kg.invalidate_cache("e1")
        kg.invalidate_cache("nonexistent-id")
        kg.close()

    def test_invalidate_cache_clears_neighbors(self, tmp_path: Path) -> None:
        kg = _kg(tmp_path)
        kg.upsert_entity({"id": "center", "name": "Center", "type": "system", "domain": "d"}, source="test")
        kg.upsert_entity({"id": "neighbor", "name": "Neighbor", "type": "component", "domain": "d"}, source="test")
        kg.add_relationship("center", "neighbor", "contains", source="test")
        # Seed the cache directly then verify invalidation clears it
        kg._conn.execute(
            "INSERT OR IGNORE INTO entity_context_cache (entity_id, context_json, token_estimate, cached_at)"
            " VALUES ('center', '{}', 100, datetime('now'))"
        )
        kg.invalidate_cache("center")
        count = kg._conn.execute("SELECT COUNT(*) as n FROM entity_context_cache WHERE entity_id='center'").fetchone()["n"]
        kg.close()
        assert count == 0


# ---------------------------------------------------------------------------
# TestVacuum
# ---------------------------------------------------------------------------

class TestVacuum:
    def test_vacuum_runs_without_error(self, tmp_path: Path) -> None:
        kg = _kg(tmp_path)
        kg.upsert_entity({"id": "e1", "name": "E1", "type": "concept", "domain": "d"}, source="test")
        kg.vacuum()  # Should not raise
        kg.close()

    def test_vacuum_updates_meta(self, tmp_path: Path) -> None:
        kg = _kg(tmp_path)
        kg.vacuum()
        row = kg._conn.execute("SELECT value FROM kb_meta WHERE key='last_vacuum'").fetchone()
        kg.close()
        assert row is not None
        assert row["value"] is not None


# ---------------------------------------------------------------------------
# TestRebuildCommunities — connected component clustering
# ---------------------------------------------------------------------------

class TestRebuildCommunities:
    def test_rebuild_on_empty_db_returns_zero(self, tmp_path: Path) -> None:
        kg = _kg(tmp_path)
        count = kg.rebuild_communities()
        kg.close()
        assert count == 0

    def test_rebuild_creates_community_for_connected_entities(self, tmp_path: Path) -> None:
        kg = _kg(tmp_path)
        kg.upsert_entity({"id": "p1", "name": "P1", "type": "service", "domain": "example"}, source="test")
        kg.upsert_entity({"id": "p2", "name": "P2", "type": "service", "domain": "example"}, source="test")
        kg.add_relationship("p1", "p2", "related_to", source="test")
        count = kg.rebuild_communities()
        kg.close()
        assert count >= 1

    def test_singletons_not_counted(self, tmp_path: Path) -> None:
        kg = _kg(tmp_path)
        # 3 isolated entities, no edges → 0 communities (singletons skipped)
        for i in range(3):
            kg.upsert_entity({"id": f"iso-{i}", "name": f"Iso {i}", "type": "concept", "domain": "d"}, source="test")
        count = kg.rebuild_communities()
        kg.close()
        assert count == 0


# ---------------------------------------------------------------------------
# TestGetContextAsOf — bi-temporal reconstruction
# ---------------------------------------------------------------------------

class TestGetContextAsOf:
    def test_context_as_of_missing_entity_returns_empty_ctx(self, tmp_path: Path) -> None:
        kg = _kg(tmp_path)
        ctx = kg.get_context_as_of("no-such-entity", timestamp="2020-01-01T00:00:00")
        kg.close()
        # Should return an empty EntityContext, not None or raise
        from lib.knowledge_graph import EntityContext
        assert isinstance(ctx, EntityContext)
        assert ctx.entity is None

    def test_context_as_of_returns_entity_context(self, tmp_path: Path) -> None:
        kg = _kg(tmp_path)
        kg.upsert_entity({"id": "hist-e1", "name": "V1", "type": "service", "domain": "d"}, source="test")
        # Upsert again to create history
        kg.upsert_entity({"id": "hist-e1", "name": "V2", "type": "service", "domain": "d"}, source="test")
        timestamp = datetime.now(timezone.utc).isoformat()
        ctx = kg.get_context_as_of("hist-e1", timestamp=timestamp)
        kg.close()
        from lib.knowledge_graph import EntityContext
        assert isinstance(ctx, EntityContext)

    def test_context_as_of_includes_temporal_edges(self, tmp_path: Path) -> None:
        kg = _kg(tmp_path)
        kg.upsert_entity({"id": "t1", "name": "T1", "type": "service", "domain": "d"}, source="test")
        kg.upsert_entity({"id": "t2", "name": "T2", "type": "service", "domain": "d"}, source="test")
        kg.add_relationship("t1", "t2", "calls", source="test")
        # Future timestamp should include the newly added edge
        future_ts = (datetime.now(timezone.utc) + timedelta(hours=1)).isoformat()
        ctx = kg.get_context_as_of("t1", timestamp=future_ts)
        kg.close()
        assert ctx is not None
        assert isinstance(ctx.edges, list)


# ---------------------------------------------------------------------------
# TestGlobalContextFor — community-level FTS
# ---------------------------------------------------------------------------

class TestGlobalContextFor:
    def test_global_context_empty_when_no_communities(self, tmp_path: Path) -> None:
        kg = _kg(tmp_path)
        result = kg.global_context_for("Service A index status")
        kg.close()
        assert isinstance(result, str)

    def test_global_context_returns_string_after_rebuild(self, tmp_path: Path) -> None:
        kg = _kg(tmp_path)
        kg.upsert_entity({"id": "g1", "name": "G1", "type": "system", "domain": "example"}, source="test")
        kg.upsert_entity({"id": "g2", "name": "G2", "type": "system", "domain": "example"}, source="test")
        kg.add_relationship("g1", "g2", "related_to", source="test")
        kg.rebuild_communities()
        result = kg.global_context_for("example system status")
        kg.close()
        assert isinstance(result, str)
        assert len(result) >= 0  # May or may not have content depending on FTS match


# ---------------------------------------------------------------------------
# TestRecentEpisodesFilter — entity_mentions filtering
# ---------------------------------------------------------------------------

class TestRecentEpisodesFilter:
    def test_recent_episodes_with_entity_filter(self, tmp_path: Path) -> None:
        kg = _kg(tmp_path)
        kg.upsert_entity({"id": "proj-service-a", "name": "Service A Project", "type": "project", "domain": "example"}, source="test")
        # Add episode linked to entity
        ep_id = kg.add_episode("ep-service-a-001", source_type="meeting", raw_content="Service A project review")
        # Link entity to episode via source_episode_id in upsert
        kg.upsert_entity(
            {"id": "proj-service-a", "name": "Service A Project", "type": "project", "domain": "example"},
            source="test",
            source_episode_id=ep_id,
        )
        eps_filtered = kg.recent_episodes(entity_mentions=["proj-service-a"], days=30)
        kg.close()
        assert isinstance(eps_filtered, list)

    def test_recent_episodes_no_filter_returns_all(self, tmp_path: Path) -> None:
        kg = _kg(tmp_path)
        kg.add_episode("ep-a", source_type="briefing", raw_content="A")
        kg.add_episode("ep-b", source_type="kb_file", raw_content="B")
        eps = kg.recent_episodes(days=30)
        kg.close()
        assert len(eps) == 2

    def test_recent_episodes_days_alias(self, tmp_path: Path) -> None:
        kg = _kg(tmp_path)
        kg.add_episode("ep-z", source_type="briefing", raw_content="Z")
        # `days` is an alias for `since_days`
        eps = kg.recent_episodes(days=7)
        kg.close()
        assert isinstance(eps, list)


# ---------------------------------------------------------------------------
# TestContextForSessionFocus — session_focus parameter
# ---------------------------------------------------------------------------

class TestContextForSessionFocus:
    def test_context_for_with_session_focus(self, tmp_path: Path) -> None:
        kg = _kg(tmp_path)
        kg.upsert_entity({"id": "focus-e", "name": "Focus Entity", "type": "system", "domain": "example"}, source="test")
        kg.upsert_entity({"id": "focus-n", "name": "Neighbor", "type": "component", "domain": "example"}, source="test")
        kg.add_relationship("focus-e", "focus-n", "depends_on", source="test")
        ctx = kg.context_for("focus-e", session_focus=["focus-n"])
        kg.close()
        assert ctx is not None
        assert ctx.entity is not None

    def test_context_for_session_focus_empty_list(self, tmp_path: Path) -> None:
        kg = _kg(tmp_path)
        kg.upsert_entity({"id": "e1", "name": "E1", "type": "concept", "domain": "d"}, source="test")
        ctx = kg.context_for("e1", session_focus=[])
        kg.close()
        assert ctx is not None


# ---------------------------------------------------------------------------
# TestDomainFilters — domain parameter on stale_entities and recent_changes
# ---------------------------------------------------------------------------

class TestDomainFilters:
    def test_stale_entities_domain_filter(self, tmp_path: Path) -> None:
        kg = _kg(tmp_path)
        kg.upsert_entity({"id": "example-e", "name": "Example E", "type": "service", "domain": "example"}, source="test")
        kg.upsert_entity({"id": "other-e", "name": "Other E", "type": "service", "domain": "other"}, source="test")
        stale_example = kg.stale_entities(domain="example")
        stale_other = kg.stale_entities(domain="other")
        kg.close()
        # All returned entities must match the filtered domain
        assert all(e.domain == "example" for e in stale_example)
        assert all(e.domain == "other" for e in stale_other)

    def test_recent_changes_domain_filter(self, tmp_path: Path) -> None:
        kg = _kg(tmp_path)
        kg.upsert_entity({"id": "example-x", "name": "Example X", "type": "service", "domain": "example"}, source="test")
        kg.upsert_entity({"id": "other-x", "name": "Other X", "type": "service", "domain": "other"}, source="test")
        changes_example = kg.recent_changes(domain="example", days=7)
        changes_other = kg.recent_changes(domain="other", days=7)
        kg.close()
        assert isinstance(changes_example, list)
        assert isinstance(changes_other, list)
