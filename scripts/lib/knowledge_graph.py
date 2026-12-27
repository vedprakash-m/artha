#!/usr/bin/env python3
"""
scripts/lib/knowledge_graph.py — Artha Work OS Knowledge Graph

SQLite-backed directed property graph for work-domain knowledge.
Provides the Knowledge Graph API.

Architecture:
  - Live DB is machine-local only (%LOCALAPPDATA%\\Artha\\kb.sqlite on Windows)
    because SQLite WAL mode is incompatible with cloud sync agents (OneDrive,
    Dropbox).  See §6.1 OneDrive Safety Rule.
  - Backups go to OneDrive backups/{daily,weekly,monthly}/kb-*.sqlite via
    sqlite3.Connection.backup() which produces a fully checkpointed, WAL-free
    snapshot safe for cloud sync.
  - The LLM never writes SQL.  All graph access is through typed Python methods.
  - This module is an ENHANCEMENT layer — all KB calls are wrapped in
    try/except by pipeline callers so the briefing works without the graph.

"""
from __future__ import annotations

import json
import hashlib
import logging
import os
import platform
import re
import shutil
import sqlite3
import tempfile
from collections import deque
from contextlib import closing
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable
from lib.local_paths import audit_log_path

_log = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# Schema version — increment on any DDL change
# ---------------------------------------------------------------------------
_SCHEMA_VERSION = "4"

# ---------------------------------------------------------------------------
# Source weight seed data (spec §4.10)
# ---------------------------------------------------------------------------
_SOURCE_WEIGHT_SEEDS = [
    ("ado_sync",          0.90, "ADO work items are authoritative for project ownership"),
    ("kusto_direct",      0.90, "Kusto query results are authoritative for telemetry facts"),
    ("structured_import", 0.85, "Deterministic parser from canonical state files — high confidence"),
    ("kb_file",           0.80, "Bootstrap from KB markdown files — high editorial confidence"),
    ("manual",            0.85, "User manually entered fact — high trust"),
    ("workiq",            0.70, "WorkIQ research output — medium confidence, needs validation"),
    ("meeting",           0.65, "Extracted from meeting notes — medium confidence"),
    ("reflection_yaml",   0.80, "Deterministic YAML frontmatter from weekly reflections"),
    ("reflection_body",   0.60, "Heuristic extraction from reflection body text"),
    ("llm_extract",       0.50, "LLM-extracted from prose, requires human review"),
    ("sharepoint",        0.65, "SharePoint-ingested documents — medium-high confidence"),
    ("inbox",             0.60, "Inbox drop-folder files — medium confidence, user-curated"),
    ("state_md",          0.55, "LLM-synthesised state/*.md files — lower confidence due to hallucination risk"),
]

# ---------------------------------------------------------------------------
# Cloud-sync folder patterns for OneDrive safety check (§6.1)
# ---------------------------------------------------------------------------
_CLOUD_SYNC_MARKERS = (
    "OneDrive",
    "Dropbox",
    "iCloudDrive",
    "Library/Mobile Documents",  # macOS iCloud
    "Google Drive",
)

# ---------------------------------------------------------------------------
# Full DDL — table creation order is MANDATORY (spec §6.3)
# ---------------------------------------------------------------------------
_SCHEMA_SQL = """
-- Step 1: episodes must come first — entities/relationships FK into it
CREATE TABLE IF NOT EXISTS episodes (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    episode_key TEXT UNIQUE NOT NULL,
    source_type TEXT NOT NULL,
    raw_content TEXT,
    source      TEXT,
    ingested_at TEXT NOT NULL,
    quality     TEXT NOT NULL DEFAULT 'raw'
);
CREATE INDEX IF NOT EXISTS idx_episode_source ON episodes(source_type);
CREATE INDEX IF NOT EXISTS idx_episode_date   ON episodes(ingested_at);

-- Step 2a: entities
CREATE TABLE IF NOT EXISTS entities (
    id                 TEXT PRIMARY KEY,
    name               TEXT NOT NULL,
    type               TEXT NOT NULL,
    domain             TEXT,
    domains            TEXT,
    summary            TEXT,
    detail             TEXT,
    current_state      TEXT,
    confidence         REAL NOT NULL DEFAULT 0.5,
    last_validated     TEXT,
    staleness_ttl_days      INTEGER NOT NULL DEFAULT 90,
    validation_method       TEXT,
    source                  TEXT,
    source_type             TEXT,
    corroborating_sources   INTEGER NOT NULL DEFAULT 0,
    excerpt_hash            TEXT,
    lifecycle_stage         TEXT NOT NULL DEFAULT 'unknown',
    source_episode_id       INTEGER,
    created_at              TEXT NOT NULL,
    updated_at              TEXT NOT NULL,
    FOREIGN KEY (source_episode_id) REFERENCES episodes(id)
);
CREATE INDEX IF NOT EXISTS idx_entity_domain ON entities(domain);
CREATE INDEX IF NOT EXISTS idx_entity_type   ON entities(type);

-- Step 2b: entity_history
CREATE TABLE IF NOT EXISTS entity_history (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    entity_id  TEXT NOT NULL,
    changed_at TEXT NOT NULL,
    field      TEXT NOT NULL,
    old_value  TEXT,
    new_value  TEXT,
    changed_by TEXT,
    session_id        TEXT,
    change_source_ref TEXT,
    FOREIGN KEY (entity_id) REFERENCES entities(id)
);
CREATE INDEX IF NOT EXISTS idx_history_entity ON entity_history(entity_id, changed_at);
CREATE INDEX IF NOT EXISTS idx_history_field  ON entity_history(field);

-- Step 2c: entity_aliases
CREATE TABLE IF NOT EXISTS entity_aliases (
    alias     TEXT PRIMARY KEY,
    entity_id TEXT NOT NULL,
    added_at  TEXT NOT NULL,
    FOREIGN KEY (entity_id) REFERENCES entities(id)
);
CREATE INDEX IF NOT EXISTS idx_alias_entity ON entity_aliases(entity_id);

-- Step 3: relationships
CREATE TABLE IF NOT EXISTS relationships (
    id                INTEGER PRIMARY KEY AUTOINCREMENT,
    from_entity       TEXT NOT NULL,
    to_entity         TEXT NOT NULL,
    rel_type          TEXT NOT NULL,
    label             TEXT,
    detail            TEXT,
    strength          TEXT NOT NULL DEFAULT 'strong',
    confidence        REAL NOT NULL DEFAULT 0.5,
    valid_from        TEXT,
    valid_to          TEXT,
    last_validated    TEXT,
    source            TEXT,
    source_episode_id INTEGER,
    created_at        TEXT NOT NULL,
    FOREIGN KEY (from_entity) REFERENCES entities(id),
    FOREIGN KEY (to_entity)   REFERENCES entities(id),
    FOREIGN KEY (source_episode_id) REFERENCES episodes(id)
);
CREATE INDEX IF NOT EXISTS idx_rel_from ON relationships(from_entity);
CREATE INDEX IF NOT EXISTS idx_rel_to   ON relationships(to_entity);
CREATE INDEX IF NOT EXISTS idx_rel_type ON relationships(rel_type);
CREATE UNIQUE INDEX IF NOT EXISTS idx_rel_unique
    ON relationships(from_entity, to_entity, rel_type)
    WHERE valid_to IS NULL;

-- Step 4: specialized tables
CREATE TABLE IF NOT EXISTS kusto_queries (
    id            TEXT PRIMARY KEY,
    title         TEXT NOT NULL,
    description   TEXT,
    cluster       TEXT,
    database_name TEXT,
    table_name    TEXT,
    query_text    TEXT NOT NULL,
    domain        TEXT,
    tags          TEXT,
    created_at    TEXT NOT NULL,
    source        TEXT
);
CREATE INDEX IF NOT EXISTS idx_kq_domain ON kusto_queries(domain);

CREATE TABLE IF NOT EXISTS decisions (
    id            TEXT PRIMARY KEY,
    title         TEXT NOT NULL,
    domain        TEXT,
    entity_id     TEXT,
    decision_date TEXT,
    status        TEXT NOT NULL DEFAULT 'active',
    rationale     TEXT,
    made_by       TEXT,
    impact        TEXT,
    superseded_by TEXT,
    created_at    TEXT NOT NULL,
    source        TEXT,
    FOREIGN KEY (entity_id) REFERENCES entities(id)
);
CREATE INDEX IF NOT EXISTS idx_decision_entity ON decisions(entity_id);
CREATE INDEX IF NOT EXISTS idx_decision_domain ON decisions(domain);

CREATE TABLE IF NOT EXISTS documents (
    id                 TEXT PRIMARY KEY,
    title              TEXT NOT NULL,
    doc_type           TEXT NOT NULL,
    domain             TEXT,
    status             TEXT NOT NULL DEFAULT 'active',
    url                TEXT,
    authors            TEXT,
    date_created       TEXT,
    date_last_modified TEXT,
    summary            TEXT,
    source             TEXT,
    content_hash       TEXT,
    drive_item_id      TEXT,
    etag               TEXT,
    ingestion_status   TEXT NOT NULL DEFAULT 'pending',
    last_ingested      TEXT,
    shared_by          TEXT,
    share_context      TEXT
);
CREATE INDEX IF NOT EXISTS idx_doc_type   ON documents(doc_type);
CREATE INDEX IF NOT EXISTS idx_doc_domain ON documents(domain);

CREATE TABLE IF NOT EXISTS document_entities (
    document_id TEXT NOT NULL,
    entity_id   TEXT NOT NULL,
    relevance   TEXT NOT NULL DEFAULT 'secondary',
    PRIMARY KEY (document_id, entity_id),
    FOREIGN KEY (document_id) REFERENCES documents(id),
    FOREIGN KEY (entity_id)   REFERENCES entities(id)
);
CREATE INDEX IF NOT EXISTS idx_doc_entity ON document_entities(entity_id);

CREATE TABLE IF NOT EXISTS table_schemas (
    id            TEXT PRIMARY KEY,
    cluster       TEXT,
    database_name TEXT,
    table_name    TEXT NOT NULL,
    domain        TEXT,
    columns       TEXT,
    description   TEXT,
    created_at    TEXT NOT NULL,
    source        TEXT
);

CREATE TABLE IF NOT EXISTS artifacts (
    id            TEXT PRIMARY KEY,
    entity_id     TEXT NOT NULL,
    artifact_type TEXT NOT NULL,
    url           TEXT,
    description   TEXT,
    created_at    TEXT NOT NULL,
    FOREIGN KEY (entity_id) REFERENCES entities(id)
);
CREATE INDEX IF NOT EXISTS idx_artifact_entity ON artifacts(entity_id);
CREATE INDEX IF NOT EXISTS idx_artifact_type   ON artifacts(artifact_type);

CREATE TABLE IF NOT EXISTS entity_context_cache (
    entity_id      TEXT PRIMARY KEY,
    context_json   TEXT NOT NULL,
    token_estimate INTEGER NOT NULL,
    cached_at      TEXT NOT NULL,
    FOREIGN KEY (entity_id) REFERENCES entities(id)
);

CREATE TABLE IF NOT EXISTS research_archive (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    episode_key TEXT,
    content     TEXT NOT NULL,
    source_type TEXT,
    created_at  TEXT NOT NULL,
    quality     TEXT NOT NULL DEFAULT 'raw'
);

-- Step 4b: accomplishments (kb-population-plan.md Schema Additions)
CREATE TABLE IF NOT EXISTS accomplishments (
    id          TEXT PRIMARY KEY,
    title       TEXT NOT NULL,
    impact      TEXT NOT NULL,
    program     TEXT,
    date        TEXT,
    evidence    TEXT,
    status      TEXT NOT NULL DEFAULT 'active',
    week        TEXT,
    created_at  TEXT NOT NULL,
    source      TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_accomplishment_program ON accomplishments(program);
CREATE INDEX IF NOT EXISTS idx_accomplishment_impact  ON accomplishments(impact);

-- Step 4c: milestones
CREATE TABLE IF NOT EXISTS milestones (
    id          TEXT PRIMARY KEY,
    project_id  TEXT NOT NULL,
    title       TEXT NOT NULL,
    date        TEXT,
    impact      TEXT,
    evidence    TEXT,
    created_at  TEXT NOT NULL,
    source      TEXT NOT NULL,
    FOREIGN KEY (project_id) REFERENCES entities(id)
);
CREATE INDEX IF NOT EXISTS idx_milestone_project ON milestones(project_id);
CREATE INDEX IF NOT EXISTS idx_milestone_date    ON milestones(date);

-- Step 4d: entity_identifiers (exact-match lookup: GQ-001, Bug NNNN, incident ID, ServiceName)
CREATE TABLE IF NOT EXISTS entity_identifiers (
    identifier TEXT PRIMARY KEY,
    entity_id  TEXT NOT NULL,
    id_type    TEXT NOT NULL,
    FOREIGN KEY (entity_id) REFERENCES entities(id)
);
CREATE INDEX IF NOT EXISTS idx_ident_entity ON entity_identifiers(entity_id);

-- Step 5
CREATE TABLE IF NOT EXISTS source_weights (
    source_type TEXT PRIMARY KEY,
    weight      REAL NOT NULL,
    notes       TEXT
);

CREATE TABLE IF NOT EXISTS community_summaries (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    community_id TEXT NOT NULL,
    entity_ids   TEXT NOT NULL,
    theme        TEXT,
    summary      TEXT NOT NULL,
    generated_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_community_theme ON community_summaries(theme);

CREATE TABLE IF NOT EXISTS community_members (
    community_id TEXT NOT NULL,
    entity_id    TEXT NOT NULL,
    PRIMARY KEY (community_id, entity_id),
    FOREIGN KEY (entity_id) REFERENCES entities(id)
);
CREATE INDEX IF NOT EXISTS idx_cm_entity    ON community_members(entity_id);
CREATE INDEX IF NOT EXISTS idx_cm_community ON community_members(community_id);

-- Step 6
CREATE TABLE IF NOT EXISTS kb_meta (
    key   TEXT PRIMARY KEY,
    value TEXT
);

-- Step 7: FTS virtual table
CREATE VIRTUAL TABLE IF NOT EXISTS kb_search USING fts5(
    entity_id,
    content,
    domain,
    source_type,
    tokenize='porter unicode61'
);

-- Step 8: Triggers (FTS synchronization)
CREATE TRIGGER IF NOT EXISTS trg_entity_fts_insert
    AFTER INSERT ON entities BEGIN
    INSERT INTO kb_search(entity_id, content, domain, source_type)
    VALUES (
        NEW.id,
        COALESCE(NEW.name, '') || ' ' || COALESCE(NEW.summary, '') || ' ' || COALESCE(NEW.detail, '') || ' ' || COALESCE(NEW.current_state, ''),
        NEW.domain,
        'entity'
    );
END;

CREATE TRIGGER IF NOT EXISTS trg_entity_fts_update
    AFTER UPDATE ON entities BEGIN
    DELETE FROM kb_search WHERE entity_id = OLD.id AND source_type = 'entity';
    INSERT INTO kb_search(entity_id, content, domain, source_type)
    VALUES (
        NEW.id,
        COALESCE(NEW.name, '') || ' ' || COALESCE(NEW.summary, '') || ' ' || COALESCE(NEW.detail, '') || ' ' || COALESCE(NEW.current_state, ''),
        NEW.domain,
        'entity'
    );
END;

CREATE TRIGGER IF NOT EXISTS trg_entity_fts_delete
    AFTER DELETE ON entities BEGIN
    DELETE FROM kb_search WHERE entity_id = OLD.id AND source_type = 'entity';
END;

CREATE TRIGGER IF NOT EXISTS trg_decision_fts_insert
    AFTER INSERT ON decisions BEGIN
    INSERT INTO kb_search(entity_id, content, domain, source_type)
    VALUES (
        NEW.id,
        COALESCE(NEW.title, '') || ' ' || COALESCE(NEW.rationale, '') || ' ' || COALESCE(NEW.impact, ''),
        NEW.domain,
        'decision'
    );
END;

CREATE TRIGGER IF NOT EXISTS trg_decision_fts_update
    AFTER UPDATE ON decisions BEGIN
    DELETE FROM kb_search WHERE entity_id = OLD.id AND source_type = 'decision';
    INSERT INTO kb_search(entity_id, content, domain, source_type)
    VALUES (
        NEW.id,
        COALESCE(NEW.title, '') || ' ' || COALESCE(NEW.rationale, '') || ' ' || COALESCE(NEW.impact, ''),
        NEW.domain,
        'decision'
    );
END;

CREATE TRIGGER IF NOT EXISTS trg_kq_fts_insert
    AFTER INSERT ON kusto_queries BEGIN
    INSERT INTO kb_search(entity_id, content, domain, source_type)
    VALUES (
        NEW.id,
        COALESCE(NEW.title, '') || ' ' || COALESCE(NEW.description, '') || ' ' || COALESCE(NEW.query_text, ''),
        NEW.domain,
        'kusto_query'
    );
END;

CREATE TRIGGER IF NOT EXISTS trg_kq_fts_update
    AFTER UPDATE ON kusto_queries BEGIN
    DELETE FROM kb_search WHERE entity_id = OLD.id AND source_type = 'kusto_query';
    INSERT INTO kb_search(entity_id, content, domain, source_type)
    VALUES (
        NEW.id,
        COALESCE(NEW.title, '') || ' ' || COALESCE(NEW.description, '') || ' ' || COALESCE(NEW.query_text, ''),
        NEW.domain,
        'kusto_query'
    );
END;

CREATE TRIGGER IF NOT EXISTS trg_doc_fts_insert
    AFTER INSERT ON documents BEGIN
    INSERT INTO kb_search(entity_id, content, domain, source_type)
    VALUES (
        NEW.id,
        COALESCE(NEW.title, '') || ' ' || COALESCE(NEW.summary, ''),
        NEW.domain,
        'document'
    );
END;

CREATE TRIGGER IF NOT EXISTS trg_doc_fts_update
    AFTER UPDATE ON documents BEGIN
    DELETE FROM kb_search WHERE entity_id = OLD.id AND source_type = 'document';
    INSERT INTO kb_search(entity_id, content, domain, source_type)
    VALUES (
        NEW.id,
        COALESCE(NEW.title, '') || ' ' || COALESCE(NEW.summary, ''),
        NEW.domain,
        'document'
    );
END;

CREATE TRIGGER IF NOT EXISTS trg_episode_fts_insert
    AFTER INSERT ON episodes BEGIN
    INSERT INTO kb_search(entity_id, content, domain, source_type)
    VALUES (
        CAST(NEW.id AS TEXT),
        COALESCE(NEW.episode_key, '') || ' ' || COALESCE(NEW.raw_content, ''),
        '',
        'episode'
    );
END;

CREATE TRIGGER IF NOT EXISTS trg_community_fts_insert
    AFTER INSERT ON community_summaries BEGIN
    INSERT INTO kb_search(entity_id, content, domain, source_type)
    VALUES (
        NEW.community_id,
        COALESCE(NEW.theme, '') || ' ' || COALESCE(NEW.summary, ''),
        '',
        'community'
    );
END;

CREATE TRIGGER IF NOT EXISTS trg_community_fts_update
    AFTER UPDATE ON community_summaries BEGIN
    DELETE FROM kb_search WHERE entity_id = OLD.community_id AND source_type = 'community';
    INSERT INTO kb_search(entity_id, content, domain, source_type)
    VALUES (
        NEW.community_id,
        COALESCE(NEW.theme, '') || ' ' || COALESCE(NEW.summary, ''),
        '',
        'community'
    );
END;

-- FTS triggers for accomplishments
CREATE TRIGGER IF NOT EXISTS trg_accomplishment_fts_insert
    AFTER INSERT ON accomplishments BEGIN
    INSERT INTO kb_search(entity_id, content, domain, source_type)
    VALUES (
        NEW.id,
        COALESCE(NEW.title, '') || ' ' || COALESCE(NEW.program, '') || ' ' || COALESCE(NEW.evidence, ''),
        NEW.program,
        'accomplishment'
    );
END;

CREATE TRIGGER IF NOT EXISTS trg_accomplishment_fts_update
    AFTER UPDATE ON accomplishments BEGIN
    DELETE FROM kb_search WHERE entity_id = OLD.id AND source_type = 'accomplishment';
    INSERT INTO kb_search(entity_id, content, domain, source_type)
    VALUES (
        NEW.id,
        COALESCE(NEW.title, '') || ' ' || COALESCE(NEW.program, '') || ' ' || COALESCE(NEW.evidence, ''),
        NEW.program,
        'accomplishment'
    );
END;

-- FTS triggers for milestones
CREATE TRIGGER IF NOT EXISTS trg_milestone_fts_insert
    AFTER INSERT ON milestones BEGIN
    INSERT INTO kb_search(entity_id, content, domain, source_type)
    VALUES (
        NEW.id,
        COALESCE(NEW.title, '') || ' ' || COALESCE(NEW.evidence, ''),
        '',
        'milestone'
    );
END;

CREATE TRIGGER IF NOT EXISTS trg_milestone_fts_update
    AFTER UPDATE ON milestones BEGIN
    DELETE FROM kb_search WHERE entity_id = OLD.id AND source_type = 'milestone';
    INSERT INTO kb_search(entity_id, content, domain, source_type)
    VALUES (
        NEW.id,
        COALESCE(NEW.title, '') || ' ' || COALESCE(NEW.evidence, ''),
        '',
        'milestone'
    );
END;

-- Step 9: Views
CREATE VIEW IF NOT EXISTS relationship_conflicts AS
    SELECT
        eh1.entity_id,
        eh1.field,
        eh1.old_value  AS value_a,
        eh1.new_value  AS value_b,
        eh1.session_id AS episode_a,
        eh2.session_id AS episode_b,
        eh1.changed_at AS changed_at_a,
        eh2.changed_at AS changed_at_b
    FROM entity_history eh1
    JOIN entity_history eh2
        ON  eh1.entity_id = eh2.entity_id
        AND eh1.field     = eh2.field
        AND eh1.id        < eh2.id
    WHERE eh1.changed_at > datetime('now', '-30 days')
      AND eh2.changed_at > datetime('now', '-30 days')
      AND COALESCE(eh1.new_value, '') != COALESCE(eh2.new_value, '')
      AND eh1.changed_by IS NOT eh2.changed_by;
"""

# Fields on entities that can be mutated (logged to entity_history on change)
_MUTABLE_ENTITY_FIELDS = (
    "name", "type", "domain", "domains", "summary", "detail",
    "current_state", "confidence", "last_validated", "staleness_ttl_days",
    "validation_method", "source",
)

# Token cost estimates (spec §6.6)
_TOK_ENTITY_SUMMARY = 100
_TOK_EDGE           = 30
_TOK_DECISION       = 150
_TOK_GAP            = 50
_TOK_ARTIFACT       = 80
_TOK_EPISODE        = 50
_TOK_KUSTO          = 40

# ---------------------------------------------------------------------------
# Data Quality Weights (spec: data-quality-gate.md)
# Priority order (non-negotiable): Accuracy > Freshness > Completeness
# These weights are used by assess_quality() and context_for() to compute
# composite quality scores. Domain-aware: calendar/comms/incidents are
# freshness-dominated; decisions/accomplishments are accuracy-dominated.
# ---------------------------------------------------------------------------
_DQ_WEIGHT_DEFAULT      = {"A": 0.5, "F": 0.3, "C": 0.2}
_DQ_WEIGHT_CALENDAR     = {"A": 0.1, "F": 0.8, "C": 0.1}
_DQ_WEIGHT_COMMS        = {"A": 0.1, "F": 0.8, "C": 0.1}
_DQ_WEIGHT_INCIDENTS    = {"A": 0.2, "F": 0.7, "C": 0.1}
_DQ_WEIGHT_DECISIONS    = {"A": 0.7, "F": 0.1, "C": 0.2}
_DQ_WEIGHT_ACCOMPLISHMENTS = {"A": 0.6, "F": 0.1, "C": 0.3}
_DQ_WEIGHT_GOLDEN_QUERIES  = {"A": 0.6, "F": 0.2, "C": 0.2}
_DQ_WEIGHT_PEOPLE       = {"A": 0.5, "F": 0.3, "C": 0.2}
_DQ_WEIGHT_PRODUCTS     = {"A": 0.6, "F": 0.1, "C": 0.3}

_DQ_DOMAIN_WEIGHTS = {
    "default":          _DQ_WEIGHT_DEFAULT,
    "calendar":         _DQ_WEIGHT_CALENDAR,
    "comms":            _DQ_WEIGHT_COMMS,
    "incidents":        _DQ_WEIGHT_INCIDENTS,
    "decisions":        _DQ_WEIGHT_DECISIONS,
    "accomplishments":  _DQ_WEIGHT_ACCOMPLISHMENTS,
    "golden_queries":   _DQ_WEIGHT_GOLDEN_QUERIES,
    "people":           _DQ_WEIGHT_PEOPLE,
    "products":         _DQ_WEIGHT_PRODUCTS,
}

# Minimum confidence to include in context assembly.
# Entities below this threshold are dropped to preserve accuracy.
_DQ_MIN_CONFIDENCE      = 0.5

# Read operations must make bounded progress without letting a denied prefix hide
# later eligible rows.
_MAX_SEARCH_RESULTS = 100
_DEFAULT_SEARCH_SCAN_LIMIT = 1_000
_DEFAULT_NEIGHBOR_SCAN_LIMIT = 256
_MAX_NEIGHBOR_SCAN_LIMIT = 1_000

# Quality gate thresholds (composite Q score)
_DQ_GATE_PASS           = 0.7   # Serve directly
_DQ_GATE_WARN           = 0.5   # Serve with staleness caveat
_DQ_GATE_STALE_SERVE    = 0.3   # Serve stale + caveat (no blocking heal)
# Below 0.3 = REFUSE: "I don't have reliable data for this"


# ---------------------------------------------------------------------------
# Dataclasses (spec §6.2)
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class Entity:
    id: str
    name: str
    type: str
    domain: str | None
    domains: list
    summary: str | None
    detail: str | None
    current_state: str | None
    confidence: float
    last_validated: str | None
    staleness_ttl_days: int
    effective_staleness: str  # computed: 'fresh' | 'aging' | 'stale' | 'expired'
    source_type: str = ""            # provenance tier (e.g. 'workiq', 'manual')
    source: str | None = None        # existing provenance field; may be a local reference
    corroborating_sources: int = 0   # distinct source count for accuracy scoring
    lifecycle_stage: str = "unknown" # active | inactive | cancelled | archived | superseded
    excerpt_hash: str | None = None  # SHA-256 of source excerpt for change detection


@dataclass(frozen=True)
class Edge:
    from_entity: str
    to_entity: str
    rel_type: str
    label: str | None
    detail: str | None
    asserted_strength: str
    effective_strength: str  # computed from last_validated
    confidence: float
    valid_from: str | None
    valid_to: str | None
    source_episode_key: str | None


@dataclass(frozen=True)
class EntityContext:
    """Pre-assembled context bundle for LLM injection."""
    entity: Entity | None
    edges: list
    neighborhood: list
    decisions: list
    artifacts: list
    documents: list
    gaps: list
    kusto_queries: list
    shadow_refs: list
    recent_episodes: list
    community_context: str | None
    suggested_followups: list
    token_estimate: int
    quality_score: float = 0.0                    # composite Q score (domain-aware)
    quality_caveats: tuple = ()                   # caveat strings for WARN/STALE/REFUSE
    has_conflicts: bool = False                   # True if any entity has provenance conflicts
    denied_neighbor_count: int = 0
    low_confidence_neighbor_count: int = 0
    budget_omitted_neighbor_count: int = 0
    neighbor_scan_count: int = 0
    neighbor_scan_exhausted: bool = False


@dataclass(frozen=True)
class SearchResult:
    entity_id: str
    name: str
    snippet: str
    source_type: str
    relevance_score: float
    domain: str | None = None
    summary: str | None = None


class SearchResults(list[SearchResult]):
    """List-compatible search page with bounded-scan accounting."""

    def __init__(
        self,
        values: list[SearchResult] | None = None,
        *,
        complete: bool = True,
        scanned_count: int = 0,
        denied_count: int = 0,
    ) -> None:
        super().__init__(values or [])
        self.complete = complete
        self.scanned_count = scanned_count
        self.denied_count = denied_count


@dataclass(frozen=True)
class KnowledgeGraphReadScope:
    """Trusted read authority bound to a KnowledgeGraph instance.

    ``subjects`` uses the existing entity identifiers and domains.  ``root``
    binds the local database path; it is not a user-supplied retrieval root.
    """

    profile: str
    subjects: frozenset[str] | None = None
    root: Path | None = None
    permission: Callable[[dict[str, Any]], bool] | None = None
    scan_limit: int = _DEFAULT_SEARCH_SCAN_LIMIT

    def __post_init__(self) -> None:
        if not self.profile or not self.profile.strip():
            raise ValueError("read scope profile is required")
        if self.subjects is not None and (
            not all(isinstance(subject, str) and subject for subject in self.subjects)
        ):
            raise ValueError("read scope subjects must be non-empty strings")
        if isinstance(self.scan_limit, bool) or not isinstance(self.scan_limit, int):
            raise ValueError("read scope scan_limit must be an integer")
        if self.scan_limit <= 0:
            raise ValueError("read scope scan_limit must be positive")


# ---------------------------------------------------------------------------
# Low-level SQLite helpers
# ---------------------------------------------------------------------------

def _open_kb(db_path: Path) -> sqlite3.Connection:
    """Open kb.sqlite with the mandatory pragma sequence.

    Mirrors action_queue._open_db() exactly as required by spec §0 rule 6.
    Every connection to kb.sqlite MUST use this function.
    """
    conn = sqlite3.connect(str(db_path), timeout=10.0)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA busy_timeout=5000")
    conn.execute("PRAGMA foreign_keys=ON")
    conn.execute("PRAGMA synchronous=NORMAL")
    return conn


def _now_utc() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _mask_graph_text(value: Any) -> Any:
    """Check values before they are bound to SQL."""
    try:
        from pii_guard import filter_text, scan_document
        if not callable(filter_text) or not callable(scan_document):
            raise TypeError
        if isinstance(value, str):
            masked, _ = filter_text(value, keep_names=True)
            masked = re.sub(r"[\w.!#$%&'*+/=?^`{|}~-]+@(?:[\w-]+\.)+[A-Za-z]{2,}",
                            "[PII-FILTERED-EMAIL]", masked)
            if scan_document(masked, keep_names=True)[0]:
                raise ValueError("unmasked identifier")
            return masked
        if isinstance(value, dict):
            return {key: _mask_graph_text(item) for key, item in value.items()}
        if isinstance(value, list):
            return [_mask_graph_text(item) for item in value]
        if value is None or isinstance(value, (int, float)):
            return value
    except Exception:
        raise RuntimeError("Knowledge graph PII guard unavailable or could not mask text") from None
    raise ValueError("Unsupported knowledge graph value")


def _work_provenance(*values: Any) -> bool:
    return any(
        isinstance(value, str) and (
            value.casefold() in {"work", "structured_bootstrap", "sharepoint", "ado_sync", "work_db"}
            or value.casefold().startswith(("structured:", "structured-bootstrap-", "sharepoint:"))
            or re.search(r"(?:^|[/\\:])state[/\\]work(?:$|[/\\])", value.casefold())
        )
        for value in values
    )


def _graph_key(value: str) -> str:
    masked = _mask_graph_text(value)
    if masked == value:
        return value
    return "masked-" + hashlib.sha256(value.casefold().encode()).hexdigest()


def clean_personal_graph(
    db_path: Path, *, apply: bool = False, artha_dir: Path | None = None,
) -> dict[str, int | bool | str]:
    """Remove identifiable Work rows and mask legacy Personal text without retaining old index pages."""
    _mask_graph_text(None)
    from lib.private_overrides import WorkKnowledgePaths

    policy = WorkKnowledgePaths(artha_dir or KnowledgeGraph._default_artha_dir())
    if db_path.is_symlink() or not db_path.is_file():
        raise ValueError("Existing Personal knowledge graph required")
    mode = "rw" if apply else "ro"
    backup_path = None
    with closing(sqlite3.connect(f"{db_path.resolve().as_uri()}?mode={mode}", uri=True)) as conn:
        conn.row_factory = sqlite3.Row
        conn.create_function("work_provenance", -1, lambda *values: _work_provenance(*values)
                             or any(policy.matches_source(value) for value in values))
        conn.execute("PRAGMA foreign_keys=ON")
        conn.execute("PRAGMA temp_store=MEMORY")
        if apply:
            conn.execute("PRAGMA secure_delete=ON")
        conn.execute("BEGIN IMMEDIATE" if apply else "BEGIN")
        if apply:
            fd, name = tempfile.mkstemp(prefix=db_path.name + ".pre-clean-", suffix=".sqlite", dir=db_path.parent)
            os.close(fd)
            backup_path = Path(name)
            try:
                with closing(sqlite3.connect(f"{db_path.resolve().as_uri()}?mode=ro", uri=True)) as original:
                    with closing(sqlite3.connect(backup_path)) as copy:
                        original.backup(copy)
                        if copy.execute("PRAGMA integrity_check").fetchone()[0] != "ok":
                            raise RuntimeError("Knowledge graph cleanup backup failed integrity check")
            except Exception:
                backup_path.unlink(missing_ok=True)
                raise
        # A legacy key alone cannot distinguish Personal and Work sources.
        episode_source = ",source" if any(row["name"] == "source" for row in conn.execute(
            "PRAGMA table_info(episodes)")) else ""
        conn.execute(f"""CREATE TEMP TABLE removed_episodes AS SELECT id FROM episodes
                        WHERE work_provenance(source_type{episode_source})
                           OR episode_key LIKE 'structured-bootstrap-%'
                           OR episode_key LIKE 'sharepoint:%'
                           OR EXISTS (
                               SELECT 1 FROM entities WHERE source_episode_id=episodes.id
                               AND work_provenance(source_type,source)
                           ) AND NOT EXISTS (
                               SELECT 1 FROM entities WHERE source_episode_id=episodes.id
                               AND NOT work_provenance(source_type,source)
                           )""")
        conn.execute("""CREATE TEMP TABLE removed_entities AS SELECT id FROM entities
                        WHERE source_episode_id IN removed_episodes
                           OR work_provenance(source_type, source)""")
        removals = {
            "episodes": "id IN removed_episodes",
            "entities": "id IN removed_entities",
            "relationships": ("from_entity IN removed_entities OR to_entity IN removed_entities "
                              "OR source_episode_id IN removed_episodes OR work_provenance(source)"),
            "decisions": "entity_id IN removed_entities OR work_provenance(source)",
            "milestones": "project_id IN removed_entities OR work_provenance(source)",
            "documents": "work_provenance(source)",
            "accomplishments": "work_provenance(source)",
            "research_archive": ("work_provenance(source_type) OR episode_key LIKE 'structured-bootstrap-%' "
                                 "OR episode_key LIKE 'sharepoint:%'"),
            "kusto_queries": "work_provenance(source)",
            "table_schemas": "work_provenance(source)",
        }
        conn.execute("""CREATE TEMP TABLE removed_communities AS SELECT DISTINCT community_id
                        FROM community_members WHERE entity_id IN removed_entities""")
        removals.update({
            **dict.fromkeys(("entity_history", "entity_aliases", "entity_identifiers", "artifacts",
                             "entity_context_cache"), "entity_id IN removed_entities"),
            "document_entities": ("entity_id IN removed_entities OR document_id IN "
                                  f"(SELECT id FROM documents WHERE {removals['documents']})"),
            "community_summaries": "community_id IN removed_communities",
            "community_members": "community_id IN removed_communities",
        })
        removed = {table: conn.execute(f"SELECT count(*) FROM {table} WHERE {where}").fetchone()[0]
                   for table, where in removals.items()}
        affected_sources: set[str] = set()
        provenance_columns = ("source", "source_episode_id", "entity_id", "project_id", "from_entity", "to_entity")
        episode_sources = {}
        entity_sources: dict[str, tuple[str | None, int | None]] = {}
        linked_sources: dict[int, set[str]] = {}

        def record_sources(row: sqlite3.Row, table: str) -> None:
            fields = dict(row)
            if fields.get("source"):
                affected_sources.add(fields["source"])
            episode = fields.get("source_episode_id")
            if table == "episodes":
                episode = fields["row_number"]
                affected_sources.update(linked_sources.get(episode, ()))
            if episode_sources.get(episode):
                affected_sources.add(episode_sources[episode])
            for column in provenance_columns[2:]:
                source, parent = entity_sources.get(fields.get(column), (None, None))
                if source:
                    affected_sources.add(source)
                if episode_sources.get(parent):
                    affected_sources.add(episode_sources[parent])

        def table_columns(table: str) -> dict[str, str]:
            return {row["name"]: row["type"] for row in conn.execute(f"PRAGMA table_info({table})")}

        schemas = {table: table_columns(table) for table in removals}
        if apply:
            if episode_source:
                episode_sources = {row["id"]: row["source"] for row in conn.execute("SELECT id,source FROM episodes")}
            for row in conn.execute("SELECT id,source,source_episode_id FROM entities"):
                source, episode = row["source"], row["source_episode_id"]
                entity_sources[row["id"]] = (source, episode)
                if episode is not None and source:
                    linked_sources.setdefault(episode, set()).add(source)
            for table, where in removals.items():
                columns = [name for name in provenance_columns if name in schemas[table]]
                if removed[table] and (columns or table == "episodes"):
                    select = ",".join(("rowid AS row_number", *columns))
                    for row in conn.execute(f"SELECT {select} FROM {table} WHERE {where}"):
                        record_sources(row, table)
            conn.execute("PRAGMA defer_foreign_keys=ON")
            for table, where in reversed(removals.items()):
                conn.execute(f"DELETE FROM {table} WHERE {where}")
        masked_rows = uncertain_kept = 0
        for table, removal in removals.items():
            columns = [name for name, value_type in schemas[table].items() if value_type == "TEXT"]
            if not columns:
                continue
            where = f"NOT COALESCE(({removal}), 0)"
            selected = columns + [name for name in provenance_columns if name in schemas[table] and name not in columns]
            for row in conn.execute(f"SELECT rowid AS row_number, {','.join(selected)} FROM {table} WHERE {where}").fetchall():
                source = row["source"] if "source" in columns else None
                episode_key = row["episode_key"] if "episode_key" in columns else None
                domain = row["domain"] if "domain" in columns else None
                if ((isinstance(source, str) and re.search(r"(?:^|[:/\\])work-[^/\\]+\.md$", source, re.I))
                        or (isinstance(episode_key, str) and episode_key.startswith("kb-bootstrap-"))
                        or _work_provenance(domain)):
                    uncertain_kept += 1
                changes = {}
                for name in columns:
                    old = row[name]
                    value = _mask_graph_text(old)
                    if value != old:
                        changes[name] = _graph_key(old) if name in {
                            "episode_key", "id", "identifier", "alias", "entity_id", "from_entity", "to_entity",
                            "project_id", "document_id",
                        } else value
                if changes:
                    masked_rows += 1
                    if apply:
                        record_sources(row, table)
                        fields = ",".join(f"{name}=?" for name in changes)
                        conn.execute(f"UPDATE OR ABORT {table} SET {fields} WHERE rowid=?",
                                     (*changes.values(), row["row_number"]))
        if apply:
            # Rebuild from the schema's existing insert projections, including episodes without update triggers.
            projections = conn.execute(
                "SELECT tbl_name, sql FROM sqlite_master WHERE type='trigger' AND name LIKE 'trg_%_fts_insert'"
            ).fetchall()
            conn.execute("DELETE FROM kb_search")
            for table, sql in projections:
                match = re.search(r"VALUES\s*\((.*)\)\s*;\s*END", sql, flags=re.DOTALL)
                if match is None:
                    raise RuntimeError("Knowledge graph search index schema not recognized")
                fields = match[1].replace("NEW.", "")
                conn.execute(f"INSERT INTO kb_search(entity_id,content,domain,source_type) SELECT {fields} FROM {table}")
            conn.execute("INSERT INTO kb_search(kb_search) VALUES ('optimize')")
            from kb_bootstrap import invalidate_personal_hash_cache

            invalidate_personal_hash_cache(affected_sources, policy.root)
            conn.commit()
            conn.execute("VACUUM")
            if conn.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()[0]:
                raise RuntimeError("Close all knowledge graph users and repeat cleanup to truncate the WAL")
        return {"applied": apply, "episodes_removed": removed["episodes"],
                "rows_removed": sum(removed.values()), "rows_masked": masked_rows,
                "uncertain_kept": uncertain_kept,
                **({"backup_path": str(backup_path)} if backup_path else {})}

def _compute_staleness(last_validated: str | None, ttl_days: int, updated_at: str) -> str:
    """Compute effective staleness: fresh | aging | stale | expired."""
    ref = last_validated or updated_at
    if not ref:
        return "stale"
    try:
        last_dt = datetime.fromisoformat(ref.replace("Z", "+00:00"))
    except (ValueError, AttributeError):
        return "stale"
    days = (datetime.now(timezone.utc) - last_dt).days
    ttl = max(ttl_days, 1)
    if days < ttl // 2:
        return "fresh"
    if days < ttl:
        return "aging"
    if days < ttl * 2:
        return "stale"
    return "expired"


def _compute_effective_strength(last_validated: str | None) -> str:
    """Compute effective relationship strength from last_validated age."""
    if not last_validated:
        return "weak"
    try:
        last_dt = datetime.fromisoformat(last_validated.replace("Z", "+00:00"))
    except (ValueError, AttributeError):
        return "weak"
    days = (datetime.now(timezone.utc) - last_dt).days
    if days < 30:
        return "strong"
    if days < 90:
        return "moderate"
    if days < 180:
        return "weak"
    return "historical"


def _row_to_entity(row: sqlite3.Row) -> Entity:
    r = dict(row)
    domains_raw = r.get("domains")
    try:
        domains = json.loads(domains_raw) if domains_raw else []
    except (json.JSONDecodeError, TypeError):
        domains = []
    return Entity(
        id=r["id"],
        name=r["name"],
        type=r["type"],
        domain=r.get("domain"),
        domains=domains,
        summary=r.get("summary"),
        detail=r.get("detail"),
        current_state=r.get("current_state"),
        confidence=float(r.get("confidence") or 0.5),
        last_validated=r.get("last_validated"),
        staleness_ttl_days=int(r.get("staleness_ttl_days") or 90),
        effective_staleness=_compute_staleness(
            r.get("last_validated"),
            int(r.get("staleness_ttl_days") or 90),
            r.get("updated_at", ""),
        ),
        source_type=r.get("source_type") or "",
        source=r.get("source"),
        corroborating_sources=int(r.get("corroborating_sources") or 0),
        lifecycle_stage=r.get("lifecycle_stage") or "unknown",
        excerpt_hash=r.get("excerpt_hash"),
    )


def _row_to_edge(row: sqlite3.Row) -> Edge:
    r = dict(row)
    return Edge(
        from_entity=r["from_entity"],
        to_entity=r["to_entity"],
        rel_type=r["rel_type"],
        label=r.get("label"),
        detail=r.get("detail"),
        asserted_strength=r.get("strength") or "strong",
        effective_strength=_compute_effective_strength(r.get("last_validated")),
        confidence=float(r.get("confidence") or 0.5),
        valid_from=r.get("valid_from"),
        valid_to=r.get("valid_to"),
        source_episode_key=r.get("episode_key"),  # comes from JOIN on episodes
    )


def _token_estimate(text: str) -> int:
    """Fast token estimate: ~4 chars per token (GPT-style)."""
    return max(1, len(text) // 4)


# ---------------------------------------------------------------------------
# NullKnowledgeGraph — returned when the DB is corrupted or unavailable
# ---------------------------------------------------------------------------

class NullKnowledgeGraph:
    """Returned when the KB is corrupted or unavailable.

    All queries return safe empty values. All writes are no-ops.
    Callers can treat this as a valid KnowledgeGraph — the briefing
    continues without KB context (spec §6.5 graceful degradation).
    """

    def _empty_ctx(self) -> EntityContext:
        return EntityContext(
            entity=None, edges=[], neighborhood=[], decisions=[],
            artifacts=[], documents=[], gaps=[], kusto_queries=[],
            shadow_refs=[], recent_episodes=[], community_context=None,
            suggested_followups=[], token_estimate=0,
            quality_score=0.0,
            quality_caveats=("KB not yet populated — serving from markdown only",),
            has_conflicts=False,
        )

    def get_entity(self, id: str) -> None:                         return None
    def resolve_entity(self, name: str) -> None:                   return None
    def resolve_entity_candidates(self, name: str, limit: int = 5) -> list: return []
    def search(self, query: str, **kwargs) -> SearchResults:
        return SearchResults(complete=False)
    def traverse(self, *args, **kwargs) -> list:                   return []
    def find_path(self, *args, **kwargs) -> None:                  return None
    def context_for(self, entity_id: str, **kwargs) -> None:       return None
    def get_context_as_of(self, *args, **kwargs) -> EntityContext:  return self._empty_ctx()
    def global_context_for(self, *args, **kwargs) -> None:         return None
    def recent_episodes(self, *args, **kwargs) -> list:            return []
    def stale_entities(self, *args, **kwargs) -> list:             return []
    def recent_changes(self, *args, **kwargs) -> list:             return []
    def upsert_entity(self, *args, **kwargs) -> None:              pass
    def add_relationship(self, *args, **kwargs) -> None:           pass
    def deactivate_relationship(self, *args, **kwargs) -> None:    pass
    def add_episode(self, *args, **kwargs) -> int:                 return 0
    def add_alias(self, *args, **kwargs) -> None:                  pass
    def invalidate_cache(self, *args, **kwargs) -> None:           pass
    def validate_integrity(self) -> list:                          return []
    def get_stats(self) -> dict:                                   return {}
    def rebuild_communities(self) -> int:                          return 0
    def god_nodes(self, *args, **kwargs) -> list:                  return []
    def vacuum(self) -> None:                                      pass
    def backup(self, tier: str = "daily", dest_dir: Path | None = None) -> None:
        _log.warning("KG: backup() called on NullKnowledgeGraph — skipped")
        return None
    def close(self) -> None:                                       pass


# ---------------------------------------------------------------------------
# KnowledgeGraph — main class
# ---------------------------------------------------------------------------

class KnowledgeGraph:
    """SQLite-backed knowledge graph for Artha Work OS.

    Usage:
        kg = KnowledgeGraph()
        entity = kg.resolve_entity("ServiceName")
        ctx = kg.context_for(entity.id, token_budget=950)

    Graceful degradation: if the DB is corrupt, __init__ returns a
    NullKnowledgeGraph (via get_kb() factory). Direct instantiation
    propagates the original exception.
    """

    def __init__(
        self,
        artha_dir: Path | None = None,
        db_path: Path | None = None,
        read_scope: KnowledgeGraphReadScope | None = None,
        *,
        work_store: bool = False,
    ) -> None:
        self._artha_dir = artha_dir or self._default_artha_dir()
        from lib.private_overrides import WorkKnowledgePaths

        self._work_paths = WorkKnowledgePaths(self._artha_dir)
        self._db_path = db_path or self._resolve_db_path(self._artha_dir)
        if work_store:
            if db_path is not None:
                raise ValueError("Work store path is derived from the Personal store")
            personal = self._db_path
            self._db_path = self._work_db_path(personal)
            if self._db_path.is_symlink() or (self._db_path.exists() and personal.exists()
                                             and self._db_path.samefile(personal)):
                raise ValueError("Work graph must be separate from the Personal graph")
        self._work_store = work_store
        self._db_path.parent.mkdir(parents=True, exist_ok=True)
        self._read_scope = read_scope or KnowledgeGraphReadScope(
            profile="local-work",
            root=self._db_path.parent,
        )
        self._conn = _open_kb(self._db_path)
        self._ensure_schema()

    def is_work_source(self, *values: Any) -> bool:
        return _work_provenance(*values) or any(self._work_paths.matches_source(value) for value in values)

    def _check_scope(self, *values: Any) -> None:
        if not self._work_store and self.is_work_source(*values):
            raise ValueError("Work content is not allowed in the Personal knowledge graph")

    def _episode_is_work(self, episode_id: int | str | None) -> bool:
        if episode_id is None or self._work_store:
            return False
        row = self._conn.execute(
            "SELECT episode_key,source_type,source FROM episodes WHERE id=?", (episode_id,),
        ).fetchone()
        if row is not None and self.is_work_source(*row):
            return True
        sources = self._conn.execute(
            "SELECT source_type,source FROM entities WHERE source_episode_id=?", (episode_id,),
        ).fetchall()
        return bool(sources) and all(self.is_work_source(*source) for source in sources)

    def _check_episode_scope(self, episode_id: int | None) -> None:
        if self._episode_is_work(episode_id):
            raise ValueError("Work content is not allowed in the Personal knowledge graph")

    def _check_entity_scope(self, entity_id: str) -> None:
        if not self._work_store:
            row = self._conn.execute(
                "SELECT domain,source_type,source,source_episode_id FROM entities WHERE id=?", (entity_id,),
            ).fetchone()
            if row is not None:
                self._check_scope(row["domain"], row["source_type"], row["source"])
                self._check_episode_scope(row["source_episode_id"])

    # ------------------------------------------------------------------
    # Path resolution
    # ------------------------------------------------------------------

    @staticmethod
    def _work_db_path(personal: Path) -> Path:
        return personal.with_name(f"{personal.stem}-work{personal.suffix}")

    @staticmethod
    def _default_artha_dir() -> Path:
        """Infer Artha root from this file's location (scripts/lib/ → project root)."""
        return Path(__file__).resolve().parent.parent.parent

    @staticmethod
    def _resolve_db_path(artha_dir: Path) -> Path:
        """Return the machine-local (non-cloud-synced) DB path.

        Priority:
          1. ARTHA_KB_PATH env var (absolute path override)
          2. Real Artha dirs (config/artha_config.yaml present):
               macOS:   ~/.artha-local/kb.sqlite
               Windows: %LOCALAPPDATA%\\Artha\\kb.sqlite
               Linux:   $XDG_DATA_HOME/artha/kb.sqlite
          3. Test/CI: tmp/test-kb.sqlite (project-local temp, gitignored)

        OneDrive safety rule: if the resolved path is under a cloud sync folder
        it is relocated to the platform default and a warning is logged.
        """
        env_override = os.environ.get("ARTHA_KB_PATH", "").strip()
        if env_override:
            p = Path(env_override)
            KnowledgeGraph._assert_not_cloud_synced(p)
            return p

        if (artha_dir / "config" / "artha_config.yaml").exists():
            system = platform.system()
            if system == "Darwin":
                candidate = Path.home() / ".artha-local" / "kb.sqlite"
            elif system == "Windows":
                local_app = os.environ.get(
                    "LOCALAPPDATA", str(Path.home() / "AppData" / "Local")
                )
                candidate = Path(local_app) / "Artha" / "kb.sqlite"
            else:
                xdg = os.environ.get(
                    "XDG_DATA_HOME", str(Path.home() / ".local" / "share")
                )
                candidate = Path(xdg) / "artha" / "kb.sqlite"

            KnowledgeGraph._assert_not_cloud_synced(candidate)
            return candidate

        # Test/CI fallback — project-local tmp/
        return artha_dir / "tmp" / "test-kb.sqlite"

    @staticmethod
    def _assert_not_cloud_synced(path: Path) -> None:
        """Raise RuntimeError if the KB path is under a cloud-sync folder (§6.1 safety rule)."""
        # CI/test environments may set ARTHA_ALLOW_CLOUD_DB=1 to bypass (§4.3).
        # No other bypass is permitted.
        if os.environ.get("ARTHA_ALLOW_CLOUD_DB", "").strip() == "1":
            return
        # DEBT-026: Resolve symlinks before checking — a symlink at ~/.artha-local/kb.sqlite
        # pointing to an OneDrive path bypasses string matching on the unresolved path.
        try:
            resolved = path.resolve()
        except OSError:
            resolved = path  # path may not exist yet; fall back to original
        path_str = str(resolved)
        for marker in _CLOUD_SYNC_MARKERS:
            if marker.lower() in path_str.lower():
                raise RuntimeError(
                    f"KB at {path_str!r} is inside a cloud-sync folder — "
                    f"move to a local-only path. Markers: {_CLOUD_SYNC_MARKERS}"
                )

    # ------------------------------------------------------------------
    # Schema management
    # ------------------------------------------------------------------

    def _ensure_schema(self) -> None:
        """Create tables / triggers / views if needed, then migrate.

        Note: executescript() always issues an implicit COMMIT before
        executing the script, so it must NOT be wrapped in an explicit
        BEGIN IMMEDIATE / COMMIT block.  DDL is inherently auto-committed
        by executescript() and SQLite.
        """
        try:
            self._conn.executescript(_SCHEMA_SQL)
        except Exception:
            raise

        # Seed kb_meta if empty
        row = self._conn.execute(
            "SELECT value FROM kb_meta WHERE key='schema_version'"
        ).fetchone()
        if row is None:
            self._conn.execute("BEGIN IMMEDIATE")
            try:
                now = _now_utc()
                meta_seeds = [
                    ("schema_version",      _SCHEMA_VERSION),
                    ("created_at",          now),
                    ("last_vacuum",         None),
                    ("last_integrity_check", None),
                    ("last_backup_daily",   None),
                    ("last_backup_weekly",  None),
                    ("last_backup_monthly", None),
                    ("last_backup_path",    None),
                ]
                for k, v in meta_seeds:
                    self._conn.execute(
                        "INSERT OR IGNORE INTO kb_meta (key, value) VALUES (?, ?)", (k, v)
                    )
                # Seed source_weights
                for source_type, weight, notes in _SOURCE_WEIGHT_SEEDS:
                    self._conn.execute(
                        "INSERT OR IGNORE INTO source_weights (source_type, weight, notes)"
                        " VALUES (?, ?, ?)",
                        (source_type, weight, notes),
                    )
                self._conn.execute("COMMIT")
            except Exception:
                self._conn.execute("ROLLBACK")
                raise
        else:
            self._migrate_schema_if_needed(row["value"])
        if "source" not in {row["name"] for row in self._conn.execute("PRAGMA table_info(episodes)")}:
            try:
                self._conn.execute("ALTER TABLE episodes ADD COLUMN source TEXT")
            except sqlite3.OperationalError as exc:
                if "duplicate column" not in str(exc).lower():
                    raise

    def _migrate_schema_if_needed(self, current_version: str) -> None:
        """Additive-only migration. Pattern mirrors action_queue._migrate_schema_if_needed()."""
        if current_version == _SCHEMA_VERSION:
            return
        if current_version in ("1", "2"):
            # v2 → v3: add source_type and corroborating_sources to entities.
            # Uses try/except per column for idempotency (SQLite has no IF NOT EXISTS
            # for ALTER TABLE ADD COLUMN).
            self._conn.execute("BEGIN IMMEDIATE")
            try:
                for ddl in (
                    "ALTER TABLE entities ADD COLUMN source_type TEXT",
                    "ALTER TABLE entities ADD COLUMN corroborating_sources INTEGER NOT NULL DEFAULT 0",
                ):
                    try:
                        self._conn.execute(ddl)
                    except sqlite3.OperationalError as exc:
                        if "duplicate column" not in str(exc).lower():
                            raise
                self._conn.execute(
                    "UPDATE kb_meta SET value=? WHERE key='schema_version'",
                    (_SCHEMA_VERSION,),
                )
                self._conn.execute("COMMIT")
                _log.info("KB schema migrated: %s → %s", current_version, _SCHEMA_VERSION)
            except Exception:
                self._conn.execute("ROLLBACK")
                raise
        elif current_version == "3":
            # v3 → v4: add excerpt_hash, lifecycle_stage, change_source_ref, documents inventory
            self._conn.execute("BEGIN IMMEDIATE")
            try:
                for ddl in (
                    "ALTER TABLE entities ADD COLUMN excerpt_hash TEXT",
                    "ALTER TABLE entities ADD COLUMN lifecycle_stage TEXT NOT NULL DEFAULT 'unknown'",
                    "ALTER TABLE entity_history ADD COLUMN change_source_ref TEXT",
                    "ALTER TABLE documents ADD COLUMN content_hash TEXT",
                    "ALTER TABLE documents ADD COLUMN drive_item_id TEXT",
                    "ALTER TABLE documents ADD COLUMN etag TEXT",
                    "ALTER TABLE documents ADD COLUMN ingestion_status TEXT NOT NULL DEFAULT 'pending'",
                    "ALTER TABLE documents ADD COLUMN last_ingested TEXT",
                    "ALTER TABLE documents ADD COLUMN shared_by TEXT",
                    "ALTER TABLE documents ADD COLUMN share_context TEXT",
                ):
                    try:
                        self._conn.execute(ddl)
                    except sqlite3.OperationalError as exc:
                        if "duplicate column" not in str(exc).lower():
                            raise
                # community_members already created by _SCHEMA_SQL IF NOT EXISTS
                self._conn.execute(
                    "UPDATE kb_meta SET value=? WHERE key='schema_version'",
                    (_SCHEMA_VERSION,),
                )
                self._conn.execute("COMMIT")
                _log.info("KB schema migrated: 3 → 4")
            except Exception:
                self._conn.execute("ROLLBACK")
                raise
        else:
            raise RuntimeError(
                f"Unknown schema version {current_version!r} — cannot safely migrate. "
                "Manual intervention required."
            )

    # ------------------------------------------------------------------
    # Internal helpers
    # ------------------------------------------------------------------

    def _row_to_entity_with_conn(self, row: sqlite3.Row) -> Entity:
        return _row_to_entity(row)

    def _empty_ctx(self) -> EntityContext:
        return EntityContext(
            entity=None, edges=[], neighborhood=[], decisions=[],
            artifacts=[], documents=[], gaps=[], kusto_queries=[],
            shadow_refs=[], recent_episodes=[], community_context=None,
            suggested_followups=[], token_estimate=0,
            quality_score=0.0,
            quality_caveats=("KB not yet populated — serving from markdown only",),
            has_conflicts=False,
        )

    def entity_has_active_conflicts(self, entity_id: str) -> bool:
        """Return True if the entity has provenance conflicts in entity_history.

        Queries the relationship_conflicts VIEW which only fires for truly
        conflicting provenance (different changed_by authors asserted different
        values within the last 30 days).
        """
        try:
            row = self._conn.execute(
                "SELECT 1 FROM relationship_conflicts WHERE entity_id=? LIMIT 1",
                (entity_id,),
            ).fetchone()
            return row is not None
        except Exception:
            return False

    def _strength_rank(self, strength: str) -> int:
        return {"strong": 0, "moderate": 1, "weak": 2, "historical": 3}.get(strength, 4)

    @staticmethod
    def _terminal_lifecycle(stage: str | None) -> bool:
        return (stage or "unknown").lower() in {
            "cancelled", "archived", "superseded"
        }

    def _root_read_allowed(self) -> bool:
        root = self._read_scope.root
        if root is None:
            return False
        try:
            return self._db_path.resolve().is_relative_to(Path(root).resolve())
        except (OSError, RuntimeError, TypeError, ValueError):
            return False

    def _scope_allows(
        self,
        record: dict[str, Any],
        *,
        subject_values: tuple[str, ...] = (),
    ) -> bool:
        if not self._root_read_allowed():
            return False
        if self._read_scope.subjects is not None and not (
            set(subject_values) & self._read_scope.subjects
        ):
            return False
        permission = self._read_scope.permission
        if permission is None:
            return True
        try:
            return bool(permission({
                **record,
                "profile": self._read_scope.profile,
            }))
        except Exception:
            _log.warning("KG: read permission check failed; denying record")
            return False

    def _entity_read_allowed(
        self,
        row: sqlite3.Row,
        *,
        enforce_confidence: bool = False,
    ) -> bool:
        if not self._work_store and (
            self.is_work_source(row["domain"], row["source_type"], row["source"])
            or self._episode_is_work(row["source_episode_id"])
        ):
            return False
        entity = _row_to_entity(row)
        if self._terminal_lifecycle(entity.lifecycle_stage):
            return False
        if enforce_confidence and entity.confidence < _DQ_MIN_CONFIDENCE:
            return False
        subjects = (entity.id, *entity.domains)
        if entity.domain:
            subjects = (*subjects, entity.domain)
        return self._scope_allows(
            {
                "kind": "entity",
                "entity_id": entity.id,
                "entity_type": entity.type,
                "domain": entity.domain,
                "domains": tuple(entity.domains),
                "entity": entity,
            },
            subject_values=subjects,
        )

    # ------------------------------------------------------------------
    # Read — core
    # ------------------------------------------------------------------

    def get_entity(self, id: str) -> Entity | None:
        row = self._conn.execute(
            "SELECT * FROM entities WHERE id=?", (id,)
        ).fetchone()
        if row is None or not self._entity_read_allowed(row):
            return None
        return _row_to_entity(row)

    def resolve_entity(self, name: str) -> Entity | None:
        """Return the best-match entity for *name*, or None."""
        candidates = self.resolve_entity_candidates(name, limit=1)
        return candidates[0][0] if candidates else None

    def resolve_entity_candidates(
        self, name: str, limit: int = 5
    ) -> list[tuple[Entity, float, str]]:
        """Return ranked (entity, confidence, match_reason) tuples.

        match_reason: 'exact_id' | 'alias' | 'fts_title' | 'fts_content'
        Handles ambiguity — callers can present multiple candidates to the user.
        """
        if (
            isinstance(limit, bool)
            or not isinstance(limit, int)
            or not 1 <= limit <= _MAX_SEARCH_RESULTS
        ):
            raise ValueError(
                "resolve_entity_candidates: limit must be between 1 and "
                f"{_MAX_SEARCH_RESULTS}"
            )
        results: list[tuple[Entity, float, str]] = []
        seen: set[str] = set()
        norm = name.strip().lower()

        # 1. Exact ID match
        row = self._conn.execute(
            "SELECT * FROM entities WHERE id=?", (norm,)
        ).fetchone()
        if row and self._entity_read_allowed(row, enforce_confidence=True):
            e = _row_to_entity(row)
            results.append((e, 1.0, "exact_id"))
            seen.add(e.id)

        # 2. Alias match
        if len(results) < limit:
            alias_row = self._conn.execute(
                "SELECT entity_id FROM entity_aliases WHERE alias=?", (norm,)
            ).fetchone()
            if alias_row and alias_row["entity_id"] not in seen:
                row = self._conn.execute(
                    "SELECT * FROM entities WHERE id=?", (alias_row["entity_id"],)
                ).fetchone()
                if row and self._entity_read_allowed(row, enforce_confidence=True):
                    e = _row_to_entity(row)
                    results.append((e, 0.95, "alias"))
                    seen.add(e.id)

        # 3. FTS search across entities
        if len(results) < limit:
            fts = self.search(name, limit=min(limit * 2, _MAX_SEARCH_RESULTS))
            for sr in fts:
                if sr.entity_id in seen:
                    continue
                if sr.source_type != "entity":
                    continue
                row = self._conn.execute(
                    "SELECT * FROM entities WHERE id=?", (sr.entity_id,)
                ).fetchone()
                if row and self._entity_read_allowed(row, enforce_confidence=True):
                    e = _row_to_entity(row)
                    in_title = norm in e.name.lower()
                    reason = "fts_title" if in_title else "fts_content"
                    score = sr.relevance_score * (0.9 if in_title else 0.7)
                    results.append((e, score, reason))
                    seen.add(e.id)
                    if len(results) >= limit:
                        break

        return sorted(results, key=lambda x: -x[1])[:limit]

    def _search_provenance_allowed(self, row: sqlite3.Row) -> bool:
        kind, identifier = row["source_type"], row["entity_id"]
        if self.is_work_source(row["domain"]):
            return False
        if kind == "episode":
            return not self._episode_is_work(identifier)
        if kind == "community":
            summary = self._conn.execute(
                "SELECT entity_ids FROM community_summaries WHERE community_id=?", (identifier,),
            ).fetchone()
            return summary is not None and self._community_read_allowed(summary)
        tables = {"document": ("documents", None), "decision": ("decisions", "entity_id"),
                  "milestone": ("milestones", "project_id"), "kusto_query": ("kusto_queries", None),
                  "accomplishment": ("accomplishments", None)}
        if kind not in tables:
            return True
        table, entity_column = tables[kind]
        columns = f"source,{entity_column}" if entity_column else "source"
        provenance = self._conn.execute(f"SELECT {columns} FROM {table} WHERE id=?", (identifier,)).fetchone()
        return provenance is None or (
            not self.is_work_source(provenance[0])
            and (not entity_column or not provenance[1] or self._entity_for_read(provenance[1]) is not None)
        )

    def search(
        self,
        query: str,
        domain: str | None = None,
        limit: int = 10,
    ) -> SearchResults:
        """FTS5 search with eligibility applied before the visible result limit."""
        if isinstance(limit, bool) or not isinstance(limit, int):
            raise ValueError("search limit must be an integer")
        if limit <= 0 or limit > _MAX_SEARCH_RESULTS:
            raise ValueError(
                f"search limit must be between 1 and {_MAX_SEARCH_RESULTS}"
            )
        if not query or not query.strip():
            return SearchResults()
        if not self._root_read_allowed():
            return SearchResults(complete=False)
        # Sanitize for FTS5: strip special chars so multi-word queries become
        # implicit AND (the FTS5 default), not a phrase search.  Phrase search
        # ("term1 term2") requires adjacent tokens; AND search finds documents
        # that contain all terms anywhere in the content.
        tokens = " ".join(w for w in query.split() if w.replace('-', '').replace('_', '').isalnum())
        if not tokens:
            return SearchResults()

        results: list[SearchResult] = []
        scanned = 0
        denied = 0
        offset = 0
        complete = False
        scan_limit = self._read_scope.scan_limit
        page_size = min(64, max(limit, 1))
        while scanned < scan_limit and len(results) < limit:
            fetch_count = min(page_size, scan_limit - scanned)
            domain_sql = " AND ks.domain=?" if domain else ""
            args: list[Any] = [tokens]
            if domain:
                args.append(domain)
            args.extend((fetch_count, offset))
            try:
                rows = self._conn.execute(
                    "SELECT ks.entity_id, ks.content, ks.domain, ks.source_type,"
                    "       ks.rank"
                    " FROM kb_search ks"
                    " WHERE kb_search MATCH ?"
                    + domain_sql
                    + " AND (ks.source_type <> 'entity' OR EXISTS ("
                    "       SELECT 1 FROM entities e"
                    "       WHERE e.id=ks.entity_id"
                    "         AND e.lifecycle_stage NOT IN"
                    "             ('cancelled', 'archived', 'superseded')))"
                    " ORDER BY ks.rank, ks.rowid LIMIT ? OFFSET ?",
                    args,
                ).fetchall()
            except sqlite3.OperationalError:
                return SearchResults(
                    results,
                    complete=False,
                    scanned_count=scanned,
                    denied_count=denied,
                )
            if not rows:
                complete = True
                break

            for row in rows:
                scanned += 1
                content = row["content"] or ""
                entity_name = row["entity_id"]
                entity_summary: str | None = None
                ent_row = None
                if row["source_type"] == "entity":
                    ent_row = self._conn.execute(
                        "SELECT * FROM entities WHERE id=?",
                        (row["entity_id"],),
                    ).fetchone()
                    if ent_row is None or not self._entity_read_allowed(
                        ent_row, enforce_confidence=True
                    ):
                        denied += 1
                        continue
                    entity = _row_to_entity(ent_row)
                    entity_name = entity.name
                    entity_summary = entity.summary
                else:
                    row_domain = row["domain"] or None
                    if not self._work_store and not self._search_provenance_allowed(row):
                        denied += 1
                        continue
                    if not self._scope_allows(
                        {
                            "kind": "search_result",
                            "entity_id": row["entity_id"],
                            "source_type": row["source_type"] or "",
                            "domain": row_domain,
                        },
                        subject_values=(
                            (row_domain,) if row_domain else ()
                        ),
                    ):
                        denied += 1
                        continue

                raw_rank = row["rank"] or 0.0
                score = max(0.0, min(1.0, 1.0 + raw_rank / 10.0))
                results.append(SearchResult(
                    entity_id=row["entity_id"],
                    name=entity_name,
                    snippet=content[:200].strip(),
                    source_type=row["source_type"] or "",
                    relevance_score=score,
                    domain=row["domain"] if row["domain"] else None,
                    summary=entity_summary,
                ))
                if len(results) >= limit:
                    break

            offset += len(rows)
            if len(rows) < fetch_count:
                complete = True
                break
            if scanned >= scan_limit:
                complete = False
                break

        if complete is False and len(results) < limit and scanned < scan_limit:
            complete = True
        return SearchResults(
            results,
            complete=complete,
            scanned_count=scanned,
            denied_count=denied,
        )

    def traverse(
        self,
        entity_id: str,
        rel_types: list[str] | None = None,
        direction: str = "both",
        depth: int = 1,
        include_historical: bool = False,
        scan_limit: int = _DEFAULT_NEIGHBOR_SCAN_LIMIT,
    ) -> list[Edge]:
        """Return edges at depth=1 (or up to depth via BFS)."""
        if isinstance(depth, bool) or not isinstance(depth, int) or not 1 <= depth <= 4:
            raise ValueError("traverse depth must be an integer between 1 and 4")
        if (
            isinstance(scan_limit, bool)
            or not isinstance(scan_limit, int)
            or not 0 < scan_limit <= _MAX_NEIGHBOR_SCAN_LIMIT
        ):
            raise ValueError(
                f"traverse scan_limit must be between 1 and {_MAX_NEIGHBOR_SCAN_LIMIT}"
            )
        if not self._root_read_allowed() or self.get_entity(entity_id) is None:
            return []
        if depth == 1:
            return self._traverse_one_hop(
                entity_id, rel_types, direction, include_historical, limit=scan_limit
            )

        # BFS for depth > 1
        visited_ids = {entity_id}
        frontier = [entity_id]
        all_edges: list[Edge] = []
        seen_rel_ids: set[tuple] = set()
        scanned = 0

        for _ in range(depth):
            next_frontier: list[str] = []
            for eid in frontier:
                remaining = scan_limit - scanned
                if remaining <= 0:
                    break
                hop_rows = self._relationship_rows_one_hop(
                    eid, rel_types, direction, include_historical, limit=remaining
                )
                scanned += len(hop_rows)
                hop_edges = self._eligible_edges(hop_rows)
                for edge in hop_edges:
                    sig = (edge.from_entity, edge.to_entity, edge.rel_type)
                    if sig not in seen_rel_ids:
                        seen_rel_ids.add(sig)
                        all_edges.append(edge)
                    other = edge.to_entity if edge.from_entity == eid else edge.from_entity
                    if other not in visited_ids:
                        visited_ids.add(other)
                        next_frontier.append(other)
            frontier = next_frontier
            if not frontier or scanned >= scan_limit:
                break

        return all_edges

    def _traverse_one_hop(
        self,
        entity_id: str,
        rel_types: list[str] | None,
        direction: str,
        include_historical: bool,
        limit: int | None = None,
    ) -> list[Edge]:
        rows = self._relationship_rows_one_hop(
            entity_id, rel_types, direction, include_historical, limit=limit
        )
        return self._eligible_edges(rows)

    def _relationship_rows_one_hop(
        self,
        entity_id: str,
        rel_types: list[str] | None,
        direction: str,
        include_historical: bool,
        limit: int | None = None,
    ) -> list[sqlite3.Row]:
        active_filter = "" if include_historical else "AND r.valid_to IS NULL"
        type_filter = ""
        params: list[Any] = []

        if rel_types:
            placeholders = ",".join("?" * len(rel_types))
            type_filter = f"AND r.rel_type IN ({placeholders})"
            params.extend(rel_types)

        if direction == "from":
            where = f"r.from_entity=? {active_filter} {type_filter}"
            params = [entity_id] + params
        elif direction == "to":
            where = f"r.to_entity=? {active_filter} {type_filter}"
            params = [entity_id] + params
        else:  # both
            where = f"(r.from_entity=? OR r.to_entity=?) {active_filter} {type_filter}"
            params = [entity_id, entity_id] + params

        sql = f"""
            SELECT r.*, e.episode_key
            FROM relationships r
            LEFT JOIN episodes e ON r.source_episode_id = e.id
            WHERE {where}
            ORDER BY r.confidence DESC, r.id
        """
        if limit is not None:
            sql += " LIMIT ?"
            params.append(limit)
        rows = self._conn.execute(sql, params).fetchall()
        return rows

    def _entity_for_read(
        self, entity_id: str, *, enforce_confidence: bool = True
    ) -> Entity | None:
        row = self._conn.execute(
            "SELECT * FROM entities WHERE id=?", (entity_id,)
        ).fetchone()
        if row is None or not self._entity_read_allowed(
            row, enforce_confidence=enforce_confidence
        ):
            return None
        return _row_to_entity(row)

    def _eligible_edges(self, rows: list[sqlite3.Row]) -> list[Edge]:
        if not self._root_read_allowed():
            return []
        edges: list[Edge] = []
        for row in rows:
            if not self._work_store and (self.is_work_source(row["source"])
                                         or self._episode_is_work(row["source_episode_id"])):
                continue
            if float(row["confidence"] or 0.5) < _DQ_MIN_CONFIDENCE:
                continue
            if (
                self._entity_for_read(row["from_entity"]) is None
                or self._entity_for_read(row["to_entity"]) is None
            ):
                continue
            edges.append(_row_to_edge(row))
        return edges

    def find_path(
        self, from_id: str, to_id: str, max_depth: int = 4
    ) -> list[Edge] | None:
        """BFS shortest path from from_id to to_id."""
        if (
            isinstance(max_depth, bool)
            or not isinstance(max_depth, int)
            or not 1 <= max_depth <= 8
        ):
            raise ValueError("find_path max_depth must be an integer between 1 and 8")
        if self._entity_for_read(from_id) is None:
            return None
        if self._entity_for_read(to_id) is None:
            return None
        if from_id == to_id:
            return []

        queue: deque[tuple[str, list[Edge]]] = deque([(from_id, [])])
        visited: set[str] = {from_id}

        while queue:
            curr_id, path = queue.popleft()
            if len(path) >= max_depth:
                continue
            edges = self._traverse_one_hop(curr_id, None, "from", False)
            for edge in edges:
                if edge.to_entity == to_id:
                    return path + [edge]
                if edge.to_entity not in visited:
                    visited.add(edge.to_entity)
                    queue.append((edge.to_entity, path + [edge]))
        return None

    # ------------------------------------------------------------------
    # Read — context materialization (spec §6.6)
    # ------------------------------------------------------------------

    def context_for(
        self,
        entity_id: str,
        token_budget: int = 950,
        depth: int = 2,
        include_historical: bool = False,
        session_focus: list[str] | None = None,
        intent: str = "deep",
        neighbor_scan_limit: int = _DEFAULT_NEIGHBOR_SCAN_LIMIT,
    ) -> EntityContext | None:
        """One call → complete context bundle with neighbourhood walk.

        Performs a 2-hop BFS by default. Only traverses active edges
        (valid_to IS NULL) unless include_historical=True.

        intent controls relationship pruning (§4.11b):
          "status" → keep milestone/ownership/blocker; prune meeting/comms
          "prep"   → keep people/decision/open_question; prune historical timeline
          "deep"   → no pruning (default — fully backward-compatible)

        Denied and low-confidence neighbors are counted only while they are
        within the bounded scan. ``neighbor_scan_exhausted`` prevents callers
        from treating those partial counts as a graph-wide total.

        Returns None if the entity is not found or is not eligible for the
        bound read scope.
        """
        if isinstance(token_budget, bool) or not isinstance(token_budget, int):
            raise ValueError("context_for: token_budget must be an integer")
        if not _TOK_ENTITY_SUMMARY <= token_budget <= 2000:
            raise ValueError(
                "context_for: token_budget must be between "
                f"{_TOK_ENTITY_SUMMARY} and 2000"
            )
        if isinstance(depth, bool) or not isinstance(depth, int) or not 1 <= depth <= 4:
            raise ValueError("context_for: depth must be an integer between 1 and 4")
        if (
            isinstance(neighbor_scan_limit, bool)
            or not isinstance(neighbor_scan_limit, int)
            or not 0 < neighbor_scan_limit <= _MAX_NEIGHBOR_SCAN_LIMIT
        ):
            raise ValueError(
                "context_for: neighbor_scan_limit must be between 1 and "
                f"{_MAX_NEIGHBOR_SCAN_LIMIT}"
            )

        # ── §4.11b intent-based pruning sets ─────────────────────────────────
        _STATUS_KEEP = {"milestone", "ownership", "blocker"}
        _STATUS_PRUNE = {"meeting", "comms"}
        _PREP_KEEP = {
            "people", "decision", "open_question",
            "owned_by", "depends_on", "component_of", "related_to",
        }

        def _keep_edge(edge: "Edge") -> bool:
            rt = (edge.rel_type or "").lower()
            if intent == "status":
                if rt in _STATUS_PRUNE:
                    return False
                return True
            if intent == "prep":
                if edge.effective_strength == "historical":
                    return False
                return rt in _PREP_KEEP or not _PREP_KEEP  # include if type is relevant
            return True  # "deep" — no pruning

        entity = self.get_entity(entity_id)
        if entity is None:
            return None

        used_tokens = _TOK_ENTITY_SUMMARY
        focus_set = set(session_focus or [])
        edges_to_include: list[Edge] = []
        hop1_ids: set[str] = set()
        neighborhood: list[Entity] = []
        gaps: list[Entity] = []
        shadow_refs: list[str] = []
        seen_ids: set[str] = {entity_id}
        edge_signatures: set[tuple[str, str, str]] = set()
        denied_ids: set[str] = set()
        low_confidence_ids: set[str] = set()
        budget_omitted_ids: set[str] = set()
        scanned_neighbors = 0
        neighbor_scan_exhausted = False

        def _candidate_rows(current_id: str) -> list[sqlite3.Row]:
            nonlocal scanned_neighbors, neighbor_scan_exhausted
            remaining = neighbor_scan_limit - scanned_neighbors
            if remaining <= 0:
                neighbor_scan_exhausted = True
                return []
            rows = self._relationship_rows_one_hop(
                current_id,
                None,
                "both",
                include_historical,
                limit=remaining + 1,
            )
            if len(rows) > remaining:
                neighbor_scan_exhausted = True
            bounded = rows[:remaining]
            scanned_neighbors += len(bounded)
            return bounded

        def _process_candidate(
            current_id: str,
            row: sqlite3.Row,
            *,
            second_hop: bool,
        ) -> str | None:
            nonlocal used_tokens
            if not self._work_store and (self.is_work_source(row["source"])
                                         or self._episode_is_work(row["source_episode_id"])):
                return None
            edge = _row_to_edge(row)
            if not _keep_edge(edge):
                return None
            if not include_historical and edge.effective_strength == "historical":
                return None
            other_id = (
                edge.to_entity if edge.from_entity == current_id
                else edge.from_entity
            )
            if other_id == entity_id or (second_hop and other_id in seen_ids):
                return None
            if edge.confidence < _DQ_MIN_CONFIDENCE:
                low_confidence_ids.add(other_id)
                return None

            other_row = self._conn.execute(
                "SELECT * FROM entities WHERE id=?", (other_id,)
            ).fetchone()
            if other_row is None or not self._entity_read_allowed(other_row):
                denied_ids.add(other_id)
                return None
            other_ent = _row_to_entity(other_row)
            if other_ent.confidence < _DQ_MIN_CONFIDENCE:
                low_confidence_ids.add(other_id)
                return None
            if second_hop:
                conf_bonus = 0.2 if other_id in focus_set else 0.0
                same_domain = other_ent.domain == entity.domain
                if not same_domain and edge.confidence + conf_bonus < 0.6:
                    low_confidence_ids.add(other_id)
                    return None

            signature = (edge.from_entity, edge.to_entity, edge.rel_type)
            if signature in edge_signatures:
                return other_id
            neighbor_already = other_id in seen_ids
            if other_ent.type == "gap" or (
                other_ent.type == "shadow" and other_ent.source
            ):
                neighbor_cost = _TOK_GAP
            else:
                neighbor_cost = _TOK_ENTITY_SUMMARY
            cost = _TOK_EDGE + (0 if neighbor_already else neighbor_cost)
            if used_tokens + cost > token_budget:
                budget_omitted_ids.add(other_id)
                return None

            edges_to_include.append(edge)
            edge_signatures.add(signature)
            used_tokens += _TOK_EDGE
            if not neighbor_already:
                seen_ids.add(other_id)
                used_tokens += neighbor_cost
                if other_ent.type == "shadow":
                    if other_ent.source:
                        shadow_refs.append(other_ent.source)
                elif other_ent.type == "gap":
                    gaps.append(other_ent)
                else:
                    neighborhood.append(other_ent)
            return other_id

        for row in _candidate_rows(entity_id):
            neighbor_id = _process_candidate(entity_id, row, second_hop=False)
            if neighbor_id is not None:
                hop1_ids.add(neighbor_id)

        if depth >= 2 and not neighbor_scan_exhausted:
            for h1_id in list(hop1_ids):
                for row in _candidate_rows(h1_id):
                    _process_candidate(h1_id, row, second_hop=True)
                if neighbor_scan_exhausted:
                    break

        # --- Decisions ---
        decisions_raw: list[dict] = []
        rows = self._conn.execute(
            "SELECT * FROM decisions WHERE entity_id=? ORDER BY decision_date DESC, created_at DESC LIMIT 10",
            (entity_id,),
        ).fetchall()
        for row in rows:
            if used_tokens + _TOK_DECISION > token_budget:
                break
            decisions_raw.append(dict(row))
            used_tokens += _TOK_DECISION

        # --- Artifacts ---
        artifacts_raw: list[dict] = []
        rows = self._conn.execute(
            "SELECT * FROM artifacts WHERE entity_id=?",
            (entity_id,),
        ).fetchall()
        for row in rows:
            if used_tokens + _TOK_ARTIFACT > token_budget:
                break
            artifacts_raw.append(dict(row))
            used_tokens += _TOK_ARTIFACT

        # --- Documents ---
        documents_raw: list[dict] = []
        rows = self._conn.execute(
            """SELECT d.*, de.relevance FROM documents d
               JOIN document_entities de ON d.id = de.document_id
               WHERE de.entity_id=?
               ORDER BY CASE de.relevance WHEN 'primary' THEN 1
                                          WHEN 'secondary' THEN 2 ELSE 3 END,
                        d.date_last_modified DESC""",
            (entity_id,),
        ).fetchall()
        for row in rows:
            if used_tokens + _TOK_ARTIFACT > token_budget:
                break
            documents_raw.append(dict(row))
            used_tokens += _TOK_ARTIFACT

        # --- Kusto queries for domain ---
        kusto_raw: list[dict] = []
        if entity.domain and used_tokens + _TOK_KUSTO <= token_budget:
            rows = self._conn.execute(
                "SELECT id, title, description, cluster, database_name, table_name FROM kusto_queries"
                " WHERE domain=? LIMIT 5",
                (entity.domain,),
            ).fetchall()
            for row in rows:
                if used_tokens + _TOK_KUSTO > token_budget:
                    break
                kusto_raw.append(dict(row))
                used_tokens += _TOK_KUSTO

        # --- Recent episodes ---
        recent_eps = self.recent_episodes([entity_id], since_days=90, limit=5)

        # --- Community context (if available) ---
        community_ctx = self._community_context_for_entity(entity_id)

        # --- Suggested followups ---
        followups = self._suggest_followups(entity, edges_to_include, gaps)

        # --- Quality assessment (lazy import — avoids circular dependency N1) ---
        try:
            import lib.dq_gate as _dq  # noqa: PLC0415
            if entity.confidence < _DQ_MIN_CONFIDENCE:
                _quality_score = 0.0
                _quality_caveats: tuple = (
                    f"Entity confidence {entity.confidence:.2f} below minimum "
                    f"{_DQ_MIN_CONFIDENCE} — excluded from reliable serving",
                )
                _has_conflicts = False
            else:
                _qs = _dq.assess_quality(entity, self)
                _quality_score = _qs.composite
                if _qs.verdict == _dq.QualityVerdict.WARN:
                    _quality_caveats = (
                        f"{entity.name} data is aging (Q={_qs.composite:.2f})",
                    )
                elif _qs.verdict in (
                    _dq.QualityVerdict.STALE_SERVE, _dq.QualityVerdict.REFUSE
                ):
                    _quality_caveats = (
                        f"{entity.name}: stale or unreliable data "
                        f"(Q={_qs.composite:.2f}). Run /work refresh to update.",
                    )
                else:
                    _quality_caveats = ()
                _has_conflicts = self.entity_has_active_conflicts(entity.id)
        except Exception:
            _quality_score = 0.0
            _quality_caveats = ()
            _has_conflicts = False

        if neighbor_scan_exhausted:
            _quality_caveats = (
                *_quality_caveats,
                f"Neighbor scan truncated after {scanned_neighbors} candidates; "
                "omitted neighbor counts cover scanned candidates only.",
            )

        return EntityContext(
            entity=entity,
            edges=edges_to_include,
            neighborhood=neighborhood,
            decisions=decisions_raw,
            artifacts=artifacts_raw,
            documents=documents_raw,
            gaps=gaps,
            kusto_queries=kusto_raw,
            shadow_refs=shadow_refs,
            recent_episodes=recent_eps[:3],
            community_context=community_ctx,
            suggested_followups=followups[:3],
            token_estimate=used_tokens,
            quality_score=_quality_score,
            quality_caveats=_quality_caveats,
            has_conflicts=_has_conflicts,
            denied_neighbor_count=len(denied_ids),
            low_confidence_neighbor_count=len(low_confidence_ids),
            budget_omitted_neighbor_count=len(budget_omitted_ids),
            neighbor_scan_count=scanned_neighbors,
            neighbor_scan_exhausted=neighbor_scan_exhausted,
        )

    def get_context_as_of(
        self, entity_id: str, timestamp: str, token_budget: int = 4000
    ) -> EntityContext:
        """Reconstruct entity context at a point in time using entity_history.

        Reverses all changes made after *timestamp* to recover historical state.
        Includes only edges where valid_from <= timestamp AND
        (valid_to IS NULL OR valid_to > timestamp).
        """
        if (
            isinstance(token_budget, bool)
            or not isinstance(token_budget, int)
            or not _TOK_ENTITY_SUMMARY <= token_budget <= 4000
        ):
            raise ValueError(
                "get_context_as_of: token_budget must be between "
                f"{_TOK_ENTITY_SUMMARY} and 4000"
            )
        entity = self.get_entity(entity_id)
        if entity is None:
            return self._empty_ctx()

        # Reconstruct historical entity state by replaying history backwards
        entity_dict = asdict(entity)
        history_rows = self._conn.execute(
            "SELECT field, old_value, new_value, changed_at"
            " FROM entity_history WHERE entity_id=? AND changed_at > ?"
            " ORDER BY changed_at DESC",
            (entity_id, timestamp),
        ).fetchall()

        for row in history_rows:
            field = row["field"]
            if field in _MUTABLE_ENTITY_FIELDS and field in entity_dict:
                entity_dict[field] = row["old_value"]
        # Recompute effective_staleness with historical values
        entity_dict["effective_staleness"] = _compute_staleness(
            entity_dict.get("last_validated"),
            int(entity_dict.get("staleness_ttl_days") or 90),
            entity_dict.get("updated_at", ""),
        )
        historical_entity = Entity(**entity_dict)

        # Get edges valid at timestamp
        rows = self._conn.execute(
            """SELECT r.*, e.episode_key FROM relationships r
               LEFT JOIN episodes e ON r.source_episode_id = e.id
               WHERE (r.from_entity=? OR r.to_entity=?)
                 AND (r.valid_from IS NULL OR r.valid_from <= ?)
                 AND (r.valid_to IS NULL OR r.valid_to > ?)""",
            (entity_id, entity_id, timestamp, timestamp),
        ).fetchall()
        historical_edges = self._eligible_edges(rows)
        used = _TOK_ENTITY_SUMMARY
        bounded_edges: list[Edge] = []
        for edge in historical_edges:
            if len(bounded_edges) >= 20 or used + _TOK_EDGE > token_budget:
                break
            bounded_edges.append(edge)
            used += _TOK_EDGE

        # Thin context for point-in-time (no BFS at this depth)
        return EntityContext(
            entity=historical_entity,
            edges=bounded_edges[:20],
            neighborhood=[],
            decisions=[],
            artifacts=[],
            documents=[],
            gaps=[],
            kusto_queries=[],
            shadow_refs=[],
            recent_episodes=[],
            community_context=None,
            suggested_followups=[],
            token_estimate=used,
        )

    def global_context_for(self, question: str, max_tokens: int = 800) -> str:
        """Return community summaries most relevant to *question*.

        Uses FTS5 on community_summaries. Falls back to top-N summaries
        if FTS5 unavailable. Enables holistic portfolio questions.
        """
        if (
            isinstance(max_tokens, bool)
            or not isinstance(max_tokens, int)
            or not 1 <= max_tokens <= 2000
        ):
            raise ValueError("global_context_for: max_tokens must be between 1 and 2000")
        if not self._root_read_allowed():
            return ""
        rows_sql: list[sqlite3.Row] = []
        try:
            safe_q = question.replace('"', '""')
            rows_sql = self._conn.execute(
                "SELECT entity_ids, theme, summary FROM community_summaries"
                " WHERE community_id IN ("
                "   SELECT entity_id FROM kb_search WHERE kb_search MATCH ?"
                "   AND source_type='community' ORDER BY rank"
                "   LIMIT ?"
                ")",
                (f'"{safe_q}"', self._read_scope.scan_limit),
            ).fetchall()
        except sqlite3.OperationalError:
            pass

        if not rows_sql:
            rows_sql = self._conn.execute(
                "SELECT entity_ids, theme, summary FROM community_summaries"
                " ORDER BY generated_at DESC LIMIT ?",
                (self._read_scope.scan_limit,),
            ).fetchall()

        if not rows_sql:
            return ""

        parts: list[str] = []
        used = 0
        for row in rows_sql:
            if not self._community_read_allowed(row):
                continue
            text = f"**{row['theme'] or 'Portfolio Context'}:** {row['summary']}"
            cost = _token_estimate(text)
            if used + cost > max_tokens:
                break
            parts.append(text)
            used += cost

        return "\n\n".join(parts)

    def _community_read_allowed(self, row: sqlite3.Row) -> bool:
        try:
            entity_ids = json.loads(row["entity_ids"])
        except (json.JSONDecodeError, TypeError):
            return False
        if not isinstance(entity_ids, list) or not entity_ids:
            return False
        subject_values: list[str] = []
        for entity_id in entity_ids:
            if not isinstance(entity_id, str):
                return False
            entity = self._entity_for_read(entity_id)
            if entity is None:
                return False
            subject_values.append(entity.id)
            if entity.domain:
                subject_values.append(entity.domain)
            subject_values.extend(entity.domains)
        return self._scope_allows(
            {"kind": "community", "entity_ids": tuple(entity_ids)},
            subject_values=tuple(subject_values),
        )

    def recent_episodes(
        self,
        entity_mentions: list[str] | None = None,
        since_days: int = 30,
        days: int | None = None,
        limit: int = 10,
    ) -> list[dict]:
        """Return episodes that mention the given entities, sorted by recency.

        entity_mentions: list of entity IDs to filter by. Pass None (default)
            to return all recent episodes regardless of entity association.
        days: alias for since_days (convenience parameter).
        Enables UC-13: 'When was INC-XXXXXX last discussed?'
        """
        if (
            isinstance(limit, bool)
            or not isinstance(limit, int)
            or not 1 <= limit <= _MAX_SEARCH_RESULTS
        ):
            raise ValueError(
                f"recent_episodes: limit must be between 1 and {_MAX_SEARCH_RESULTS}"
            )
        effective_days = days if days is not None else since_days
        if isinstance(effective_days, bool) or not isinstance(effective_days, int):
            raise ValueError("recent_episodes: days must be an integer")
        if effective_days <= 0:
            raise ValueError("recent_episodes: days must be positive")
        if not self._root_read_allowed():
            return []

        if entity_mentions is None:
            if (
                self._read_scope.subjects is not None
                or self._read_scope.permission is not None
            ):
                return []
            # Return all recent episodes — no entity filter
            rows = self._conn.execute(
                """SELECT id, episode_key, source_type, ingested_at, raw_content
                   FROM episodes
                   WHERE ingested_at >= datetime('now', ? || ' days')
                   ORDER BY ingested_at DESC
                   LIMIT ?""",
                (f"-{int(effective_days)}", limit),
            ).fetchall()
            return [
                {
                    "episode_key": row["episode_key"],
                    "source_type": row["source_type"],
                    "ingested_at": row["ingested_at"],
                    "excerpt": (row["raw_content"] or "")[:300],
                }
                for row in rows
                if not self._episode_is_work(row["id"])
            ]

        if not entity_mentions:
            return []
        entity_mentions = [
            entity_id
            for entity_id in entity_mentions
            if self._entity_for_read(entity_id) is not None
        ]
        if not entity_mentions:
            return []

        # Filter by specific entity mentions via source_episode_id
        placeholders = ",".join("?" * len(entity_mentions))
        rows = self._conn.execute(
            f"""SELECT DISTINCT ep.id, ep.episode_key, ep.source_type,
                       ep.ingested_at, ep.raw_content
                FROM episodes ep
                JOIN entities e ON e.source_episode_id = ep.id
                WHERE e.id IN ({placeholders})
                  AND ep.ingested_at >= datetime('now', ? || ' days')
                ORDER BY ep.ingested_at DESC
                LIMIT ?""",
            entity_mentions + [f"-{int(effective_days)}", limit],
        ).fetchall()
        return [
            {
                "episode_key": row["episode_key"],
                "source_type": row["source_type"],
                "ingested_at": row["ingested_at"],
                "excerpt": (row["raw_content"] or "")[:300],
            }
            for row in rows
            if not self._episode_is_work(row["id"])
        ]

    def _community_context_for_entity(self, entity_id: str) -> str | None:
        """Return the community summary for the entity's community, if any."""
        # Use community_members junction table (O(1) index lookup) instead of LIKE scan.
        rows = self._conn.execute(
            """SELECT cs.entity_ids, cs.theme, cs.summary
               FROM community_members cm
               JOIN community_summaries cs ON cs.community_id = cm.community_id
               WHERE cm.entity_id = ?
               ORDER BY cs.generated_at DESC LIMIT ?""",
            (entity_id, self._read_scope.scan_limit),
        ).fetchall()
        for row in rows:
            if self._community_read_allowed(row):
                return f"{row['theme'] or 'Community'}: {row['summary']}"
        return None

    def _suggest_followups(
        self,
        entity: Entity,
        edges: list[Edge],
        gaps: list[Entity],
    ) -> list[str]:
        """Generate proactive follow-up queries from the entity context."""
        followups: list[str] = []
        name = entity.name
        if gaps:
            followups.append(f"What gaps exist for {name}?")
        # Find stale data
        if entity.effective_staleness in ("stale", "expired"):
            followups.append(f"When was {name} last validated?")
        # High-confidence outgoing deps
        outgoing = [e for e in edges if e.from_entity == entity.id and e.rel_type == "depends_on"]
        if outgoing:
            dep_to = outgoing[0].to_entity
            followups.append(f"What does {dep_to} depend on?")
        if entity.type in ("program", "system") and entity.domain:
            followups.append(f"What decisions were made about {name}?")
        return followups[:3]

    # ------------------------------------------------------------------
    # Read — staleness / changes
    # ------------------------------------------------------------------

    def stale_entities(self, domain: str | None = None) -> list[Entity]:
        """Return entities past their staleness TTL."""
        if not self._root_read_allowed():
            return []
        if domain:
            rows = self._conn.execute(
                """SELECT * FROM entities
                   WHERE domain=?
                     AND julianday('now') - julianday(COALESCE(last_validated, updated_at))
                         > staleness_ttl_days
                   ORDER BY
                       julianday('now') - julianday(COALESCE(last_validated, updated_at)) DESC""",
                (domain,),
            ).fetchall()
        else:
            rows = self._conn.execute(
                """SELECT * FROM entities
                   WHERE julianday('now') - julianday(COALESCE(last_validated, updated_at))
                         > staleness_ttl_days
                   ORDER BY
                       julianday('now') - julianday(COALESCE(last_validated, updated_at)) DESC"""
            ).fetchall()
        return [
            _row_to_entity(row)
            for row in rows
            if self._entity_read_allowed(row, enforce_confidence=True)
        ]

    def recent_changes(self, domain: str | None = None, days: int = 30) -> list[dict]:
        """Return entity changes in the last *days* days."""
        if not self._root_read_allowed():
            return []
        if domain:
            rows = self._conn.execute(
                """SELECT eh.entity_id, e.name, e.domain, eh.field,
                          eh.old_value, eh.new_value, eh.changed_at
                   FROM entity_history eh
                   JOIN entities e ON eh.entity_id = e.id
                   WHERE e.domain=?
                     AND eh.changed_at >= datetime('now', ? || ' days')
                   ORDER BY eh.changed_at DESC""",
                (domain, f"-{int(days)}"),
            ).fetchall()
        else:
            rows = self._conn.execute(
                """SELECT eh.entity_id, e.name, e.domain, eh.field,
                          eh.old_value, eh.new_value, eh.changed_at
                   FROM entity_history eh
                   JOIN entities e ON eh.entity_id = e.id
                   WHERE eh.changed_at >= datetime('now', ? || ' days')
                   ORDER BY eh.changed_at DESC""",
                (f"-{int(days)}",),
            ).fetchall()
        visible: list[dict] = []
        for row in rows:
            entity = self._entity_for_read(row["entity_id"])
            if entity is not None:
                visible.append(dict(row))
        return visible

    # ------------------------------------------------------------------
    # Write
    # ------------------------------------------------------------------

    def upsert_entity(
        self,
        entity: dict,
        source: str,
        confidence: float = 0.5,
        source_episode_id: int | None = None,
    ) -> str | None:
        """Insert or update entity. Logs field diffs to entity_history.

        source_episode_id: pass the ID returned by add_episode() for full
        provenance linkage.
        """
        domains = entity.get("domains")
        self._check_scope(source, entity.get("domain"), entity.get("source_type"),
                          *(domains if isinstance(domains, list) else [domains]))
        self._check_episode_scope(source_episode_id)
        eid = _graph_key(entity.get("id", "")).strip().lower().replace(" ", "-")
        entity = _mask_graph_text(entity)
        source = _mask_graph_text(source)
        now = _now_utc()
        if not eid:
            raise ValueError("entity['id'] is required and must be non-empty")

        # Normalise domains
        domains_val = entity.get("domains")
        if isinstance(domains_val, list):
            domains_json = json.dumps(domains_val)
        elif isinstance(domains_val, str):
            domains_json = domains_val
        else:
            domains_json = None

        self._conn.execute("BEGIN IMMEDIATE")
        try:
            existing = self._conn.execute(
                "SELECT * FROM entities WHERE id=?", (eid,)
            ).fetchone()

            if existing is None:
                # Insert new entity
                self._conn.execute(
                    """INSERT INTO entities
                       (id, name, type, domain, domains, summary, detail, current_state,
                        confidence, last_validated, staleness_ttl_days, validation_method,
                        source, source_type, lifecycle_stage, excerpt_hash,
                        source_episode_id, created_at, updated_at)
                       VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                    (
                        eid,
                        entity.get("name", eid),
                        entity.get("type", "system"),
                        entity.get("domain"),
                        domains_json,
                        entity.get("summary"),
                        entity.get("detail"),
                        entity.get("current_state"),
                        float(entity.get("confidence", confidence)),
                        entity.get("last_validated"),
                        int(entity.get("staleness_ttl_days", 90)),
                        entity.get("validation_method"),
                        source,
                        entity.get("source_type") or "",
                        entity.get("lifecycle_stage") or "unknown",
                        entity.get("excerpt_hash"),
                        source_episode_id,
                        now,
                        now,
                    ),
                )
                # Record creation in entity_history so recent_changes() sees new entities
                self._conn.execute(
                    """INSERT INTO entity_history
                       (entity_id, changed_at, field, old_value, new_value, changed_by, session_id)
                       VALUES (?,?,?,?,?,?,?)""",
                    (
                        eid, now, "created", None, entity.get("name", eid), source,
                        str(source_episode_id) if source_episode_id else None,
                    ),
                )
            else:
                # Update — log diffs to entity_history
                self._check_scope(existing["domain"], existing["source_type"], existing["source"])
                self._check_episode_scope(existing["source_episode_id"])
                e = _mask_graph_text(dict(existing))
                new_vals: dict[str, Any] = {
                    "name":               entity.get("name", e["name"]),
                    "type":               entity.get("type", e["type"]),
                    "domain":             entity.get("domain", e.get("domain")),
                    "domains":            domains_json or e.get("domains"),
                    "summary":            entity.get("summary", e.get("summary")),
                    "detail":             entity.get("detail", e.get("detail")),
                    "current_state":      entity.get("current_state", e.get("current_state")),
                    "confidence":         float(entity.get("confidence", confidence)),
                    "last_validated":     entity.get("last_validated", e.get("last_validated")),
                    "staleness_ttl_days": int(entity.get("staleness_ttl_days", e.get("staleness_ttl_days", 90))),
                    "validation_method":  entity.get("validation_method", e.get("validation_method")),
                    "source":             source,
                }
                for field in _MUTABLE_ENTITY_FIELDS:
                    old_v = str(e.get(field)) if e.get(field) is not None else None
                    new_v = str(new_vals[field]) if new_vals.get(field) is not None else None
                    if old_v != new_v:
                        self._conn.execute(
                            """INSERT INTO entity_history
                               (entity_id, changed_at, field, old_value, new_value, changed_by, session_id)
                               VALUES (?,?,?,?,?,?,?)""",
                            (
                                eid, now, field, old_v, new_v, source,
                                str(source_episode_id) if source_episode_id else None,
                            ),
                        )

                self._conn.execute(
                    """UPDATE entities SET
                       name=?, type=?, domain=?, domains=?, summary=?, detail=?,
                       current_state=?, confidence=?, last_validated=?,
                       staleness_ttl_days=?, validation_method=?, source=?,
                       source_type=?, lifecycle_stage=?, excerpt_hash=?,
                       source_episode_id=?, updated_at=?
                       WHERE id=?""",
                    (
                        new_vals["name"], new_vals["type"], new_vals["domain"],
                        new_vals["domains"], new_vals["summary"], new_vals["detail"],
                        new_vals["current_state"], new_vals["confidence"],
                        new_vals["last_validated"], new_vals["staleness_ttl_days"],
                        new_vals["validation_method"], source,
                        entity.get("source_type") or e.get("source_type") or "",
                        entity.get("lifecycle_stage") or e.get("lifecycle_stage") or "unknown",
                        entity.get("excerpt_hash") or e.get("excerpt_hash"),
                        source_episode_id, now, eid,
                    ),
                )

            # Invalidate cache
            self._conn.execute(
                "DELETE FROM entity_context_cache WHERE entity_id=?", (eid,)
            )
            self._conn.execute("COMMIT")
        except Exception:
            try:
                self._conn.execute("ROLLBACK")
            except Exception:
                pass
            raise

        return eid

    def add_relationship(
        self,
        from_id: str,
        to_id: str,
        rel_type: str,
        **kwargs: Any,
    ) -> None:
        """Insert or merge relationship.

        If (from_id, to_id, rel_type) with valid_to IS NULL exists:
          - Take higher confidence, append detail, update last_validated.
        Sets valid_from=now() on new edges.
        Merge logged to entity_history for both endpoints.
        """
        self._check_scope(kwargs.get("source"))
        self._check_episode_scope(kwargs.get("source_episode_id"))
        from_id, to_id, rel_type = _graph_key(from_id), _graph_key(to_id), _mask_graph_text(rel_type)
        self._check_entity_scope(from_id)
        self._check_entity_scope(to_id)
        kwargs = _mask_graph_text(kwargs)
        now = _now_utc()
        label     = kwargs.get("label")
        detail    = kwargs.get("detail")
        strength  = kwargs.get("strength", "strong")
        confidence = float(kwargs.get("confidence", 0.5))
        valid_from = kwargs.get("valid_from", now)
        source     = kwargs.get("source")
        source_episode_id = kwargs.get("source_episode_id")

        self._conn.execute("BEGIN IMMEDIATE")
        try:
            existing = self._conn.execute(
                "SELECT * FROM relationships"
                " WHERE from_entity=? AND to_entity=? AND rel_type=? AND valid_to IS NULL",
                (from_id, to_id, rel_type),
            ).fetchone()

            if existing is None:
                self._conn.execute(
                    """INSERT INTO relationships
                       (from_entity, to_entity, rel_type, label, detail, strength,
                        confidence, valid_from, valid_to, last_validated, source,
                        source_episode_id, created_at)
                       VALUES (?,?,?,?,?,?,?,?,NULL,?,?,?,?)""",
                    (
                        from_id, to_id, rel_type, label, detail, strength,
                        confidence, valid_from,
                        now, source, source_episode_id, now,
                    ),
                )
            else:
                e = dict(existing)
                merged_conf   = max(confidence, float(e.get("confidence") or 0.5))
                existing_detail = _mask_graph_text(e.get("detail") or "")
                merged_detail   = detail or existing_detail
                if detail and existing_detail and detail != existing_detail:
                    merged_detail = _mask_graph_text(f"{existing_detail}; {detail}")

                self._conn.execute(
                    """UPDATE relationships SET
                       confidence=?, detail=?, last_validated=?, source=?
                       WHERE id=?""",
                    (merged_conf, merged_detail, now, source, e["id"]),
                )
                # Log merge to entity_history for both endpoints
                for ep_id in (from_id, to_id):
                    self._conn.execute(
                        """INSERT INTO entity_history
                           (entity_id, changed_at, field, old_value, new_value, changed_by, session_id)
                           VALUES (?,?,?,?,?,?,?)""",
                        (
                            ep_id, now, "relationship_merged",
                            f"{from_id}->{rel_type}->{to_id}:conf={e.get('confidence')}",
                            f"{from_id}->{rel_type}->{to_id}:conf={merged_conf}",
                            source or "merge",
                            str(source_episode_id) if source_episode_id else None,
                        ),
                    )

            # Invalidate context cache for both endpoints
            self._conn.execute(
                "DELETE FROM entity_context_cache WHERE entity_id IN (?,?)",
                (from_id, to_id),
            )
            self._conn.execute("COMMIT")
        except Exception:
            try:
                self._conn.execute("ROLLBACK")
            except Exception:
                pass
            raise

    def deactivate_relationship(self, rel_id: int, reason: str) -> None:
        """Set valid_to=now() on an active relationship.

        Used when a dependency changes. Logs to entity_history for both
        endpoints. Never deletes — bi-temporal soft-delete.
        """
        reason = _mask_graph_text(reason)
        now = _now_utc()
        self._conn.execute("BEGIN IMMEDIATE")
        try:
            row = self._conn.execute(
                "SELECT * FROM relationships WHERE id=?", (rel_id,)
            ).fetchone()
            if row is None:
                self._conn.execute("ROLLBACK")
                return

            r = dict(row)
            self._conn.execute(
                "UPDATE relationships SET valid_to=? WHERE id=?",
                (now, rel_id),
            )
            for ep_id in (r["from_entity"], r["to_entity"]):
                self._conn.execute(
                    """INSERT INTO entity_history
                       (entity_id, changed_at, field, old_value, new_value, changed_by)
                       VALUES (?,?,?,?,?,?)""",
                    (
                        ep_id, now, "relationship_deactivated",
                        _mask_graph_text(f"{r['from_entity']}->{r['rel_type']}->{r['to_entity']}"),
                        f"deactivated:{reason}",
                        "deactivate_relationship",
                    ),
                )
            self._conn.execute(
                "DELETE FROM entity_context_cache WHERE entity_id IN (?,?)",
                (r["from_entity"], r["to_entity"]),
            )
            self._conn.execute("COMMIT")
        except Exception:
            try:
                self._conn.execute("ROLLBACK")
            except Exception:
                pass
            raise

    def add_episode(
        self,
        episode_key: str,
        source_type: str,
        raw_content: str | None = None,
        *,
        preview_limit: int | None = None,
        source: str | None = None,
    ) -> int:
        """Record a new ingestion episode. Returns the episode ID."""
        self._check_scope(episode_key, source_type, source)
        episode_key = _graph_key(episode_key)
        source_type, raw_content = _mask_graph_text(source_type), _mask_graph_text(raw_content)
        if raw_content is not None and preview_limit is not None:
            raw_content = raw_content[:preview_limit]
        now = _now_utc()
        self._conn.execute("BEGIN IMMEDIATE")
        try:
            # Idempotent: return existing ID if key already exists
            existing = self._conn.execute(
                "SELECT id, source_type, source FROM episodes WHERE episode_key=?", (episode_key,)
            ).fetchone()
            if existing:
                self._check_scope(existing["source_type"], existing["source"])
                self._conn.execute("COMMIT")
                return existing["id"]

            cur = self._conn.execute(
                """INSERT INTO episodes (episode_key, source_type, raw_content, ingested_at, source)
                   VALUES (?,?,?,?,?)""",
                (episode_key, source_type, raw_content, now, _mask_graph_text(source)),
            )
            ep_id = cur.lastrowid
            self._conn.execute("COMMIT")
            return ep_id
        except Exception:
            try:
                self._conn.execute("ROLLBACK")
            except Exception:
                pass
            raise

    def add_alias(self, alias: str, entity_id: str) -> None:
        """Register an alias for an entity. Idempotent."""
        norm = _mask_graph_text(alias).strip().lower()
        entity_id = _graph_key(entity_id)
        self._check_entity_scope(entity_id)
        now = _now_utc()
        self._conn.execute("BEGIN IMMEDIATE")
        try:
            self._conn.execute(
                "INSERT OR IGNORE INTO entity_aliases (alias, entity_id, added_at) VALUES (?,?,?)",
                (norm, entity_id, now),
            )
            self._conn.execute("COMMIT")
        except Exception:
            try:
                self._conn.execute("ROLLBACK")
            except Exception:
                pass
            raise

    def invalidate_cache(self, entity_id: str) -> None:
        """Clear entity_context_cache for this entity and its neighbours."""
        neighbours = self._conn.execute(
            "SELECT from_entity, to_entity FROM relationships WHERE from_entity=? OR to_entity=?",
            (entity_id, entity_id),
        ).fetchall()
        ids = {entity_id}
        for row in neighbours:
            ids.add(row["from_entity"])
            ids.add(row["to_entity"])

        for eid in ids:
            self._conn.execute(
                "DELETE FROM entity_context_cache WHERE entity_id=?", (eid,)
            )

    # ------------------------------------------------------------------
    # Maintenance
    # ------------------------------------------------------------------

    def validate_integrity(self) -> list[str]:
        """Run integrity checks. Returns list of issue strings (empty = healthy).

        Checks:
          - PRAGMA integrity_check
          - Orphan edges (entity referenced doesn't exist)
          - FTS drift (count mismatch between source tables and kb_search)
          - Episode orphans (episodes with no entity references)
          - Entities with no domain assignment
        """
        issues: list[str] = []

        # 1. SQLite structural integrity
        row = self._conn.execute("PRAGMA integrity_check").fetchone()
        if row and row[0] != "ok":
            issues.append(f"PRAGMA integrity_check failed: {row[0]}")

        # 2. Orphan edges
        orphan_from = self._conn.execute(
            "SELECT COUNT(*) FROM relationships r"
            " WHERE r.valid_to IS NULL"
            " AND NOT EXISTS (SELECT 1 FROM entities e WHERE e.id=r.from_entity)"
        ).fetchone()[0]
        orphan_to = self._conn.execute(
            "SELECT COUNT(*) FROM relationships r"
            " WHERE r.valid_to IS NULL"
            " AND NOT EXISTS (SELECT 1 FROM entities e WHERE e.id=r.to_entity)"
        ).fetchone()[0]
        if orphan_from:
            issues.append(f"Orphan edges (from_entity missing): {orphan_from}")
        if orphan_to:
            issues.append(f"Orphan edges (to_entity missing): {orphan_to}")

        # 3. FTS drift checks
        for tbl, source_type in [
            ("entities", "entity"),
            ("decisions", "decision"),
            ("kusto_queries", "kusto_query"),
            ("documents", "document"),
        ]:
            count_tbl = self._conn.execute(f"SELECT COUNT(*) FROM {tbl}").fetchone()[0]
            count_fts = self._conn.execute(
                "SELECT COUNT(*) FROM kb_search WHERE source_type=?",
                (source_type,),
            ).fetchone()[0]
            if abs(count_tbl - count_fts) > 0:
                issues.append(
                    f"FTS drift: {tbl} has {count_tbl} rows but kb_search has"
                    f" {count_fts} '{source_type}' entries"
                )

        # 4. Entities with no domain
        no_domain = self._conn.execute(
            "SELECT COUNT(*) FROM entities WHERE domain IS NULL AND type NOT IN ('shadow', 'gap')"
        ).fetchone()[0]
        if no_domain:
            issues.append(f"Entities missing domain assignment: {no_domain}")

        # Log integrity check timestamp
        now = _now_utc()
        self._conn.execute(
            "INSERT OR REPLACE INTO kb_meta (key, value) VALUES ('last_integrity_check', ?)",
            (now,),
        )

        return issues

    def get_stats(self) -> dict:
        """Return live counts for all major tables."""
        def count(tbl: str) -> int:
            return self._conn.execute(f"SELECT COUNT(*) FROM {tbl}").fetchone()[0]

        def count_where(tbl: str, where: str) -> int:
            return self._conn.execute(f"SELECT COUNT(*) FROM {tbl} WHERE {where}").fetchone()[0]

        db_size = 0
        try:
            db_size = self._db_path.stat().st_size
        except OSError:
            pass

        last_updated_row = self._conn.execute(
            "SELECT MAX(updated_at) FROM entities"
        ).fetchone()
        last_updated = last_updated_row[0] if last_updated_row else None

        return {
            "entities":               count("entities"),
            "relationships":          count("relationships"),
            "active_relationships":   count_where("relationships", "valid_to IS NULL"),
            "historical_relationships": count_where("relationships", "valid_to IS NOT NULL"),
            "episodes":               count("episodes"),
            "decisions":              count("decisions"),
            "kusto_queries":          count("kusto_queries"),
            "documents":              count("documents"),
            "artifacts":              count("artifacts"),
            "aliases":                count("entity_aliases"),
            "communities":            count("community_summaries"),
            "research_archive":       count("research_archive"),
            "db_size_bytes":          db_size,
            "last_updated":           last_updated,
        }

    def god_nodes(self, degree_threshold: int = 10, limit: int = 20) -> list[dict]:
        """Return high-degree (hub) entities that may be over-connected. §8.3

        Returns entities linked to >= *degree_threshold* active relationships.
        Useful for identifying god-nodes that should be split or filtered from
        context windows to avoid token budget bloat.
        """
        if (
            isinstance(limit, bool)
            or not isinstance(limit, int)
            or not 1 <= limit <= _MAX_SEARCH_RESULTS
        ):
            raise ValueError(
                f"god_nodes: limit must be between 1 and {_MAX_SEARCH_RESULTS}"
            )
        if not self._root_read_allowed():
            return []
        rows = self._conn.execute(
            """SELECT e.id, e.name, e.type, e.domain, e.confidence,
                      COUNT(r.id) AS degree
               FROM entities e
               JOIN relationships r
                 ON (r.from_entity = e.id OR r.to_entity = e.id)
                AND r.valid_to IS NULL
               WHERE (e.lifecycle_stage NOT IN ('cancelled', 'archived', 'superseded')
                      OR e.lifecycle_stage IS NULL)
               GROUP BY e.id
               HAVING degree >= ?
               ORDER BY degree DESC, e.id
               LIMIT ?""",
            (degree_threshold, self._read_scope.scan_limit),
        ).fetchall()
        visible = []
        for row in rows:
            entity_row = self._conn.execute(
                "SELECT * FROM entities WHERE id=?", (row["id"],)
            ).fetchone()
            if (
                entity_row is not None
                and self._entity_read_allowed(
                    entity_row, enforce_confidence=True
                )
            ):
                visible.append(dict(row))
            if len(visible) >= limit:
                break
        return visible

    def rebuild_communities(self) -> int:
        """Re-cluster entities via Leiden algorithm (graspologic) with Union-Find fallback.

        Leiden produces higher-quality communities by optimising modularity globally.
        Falls back to connected-components (Union-Find) when graspologic is not installed.
        Returns number of non-singleton communities written to community_summaries.
        Full LLM-generated narrative summaries are a v1.1 feature.
        """
        # Fetch all entities and active edges
        entity_rows = self._conn.execute("SELECT id, name, domain FROM entities").fetchall()
        edge_rows   = self._conn.execute(
            "SELECT from_entity, to_entity FROM relationships WHERE valid_to IS NULL"
        ).fetchall()

        entity_info: dict[str, dict] = {
            row["id"]: {"name": row["name"], "domain": row["domain"]}
            for row in entity_rows
        }
        entity_ids: list[str] = [row["id"] for row in entity_rows]

        # ── Leiden clustering (graspologic optional) ──────────────────────────
        communities: dict[str, list[str]] = {}
        _leiden_used = False
        if len(entity_ids) >= 2 and edge_rows:
            try:
                import networkx as nx  # graspologic depends on networkx
                from graspologic.partition import hierarchical_leiden

                G = nx.Graph()
                G.add_nodes_from(entity_ids)
                for row in edge_rows:
                    fe, te = row["from_entity"], row["to_entity"]
                    if fe in entity_info and te in entity_info:
                        G.add_edge(fe, te)

                # hierarchical_leiden returns list of PartitionedGraph objects;
                # the last level gives finest-grain communities.
                partition_levels = hierarchical_leiden(G, max_cluster_size=max(10, len(entity_ids) // 10))
                # Use the final (finest) partition level
                final_partition = partition_levels[-1] if partition_levels else None
                if final_partition is not None:
                    for node, community_id in final_partition.final_level_hierarchical_community_id.items():
                        communities.setdefault(str(community_id), []).append(node)
                    _leiden_used = True
            except Exception:
                communities = {}  # fall through to Union-Find

        # ── Union-Find fallback (connected components) ────────────────────────
        if not _leiden_used:
            parent: dict[str, str] = {eid: eid for eid in entity_ids}

            def find(x: str) -> str:
                while parent[x] != x:
                    parent[x] = parent[parent[x]]  # path compression
                    x = parent[x]
                return x

            def union(x: str, y: str) -> None:
                rx, ry = find(x), find(y)
                if rx != ry:
                    parent[rx] = ry

            for row in edge_rows:
                fe, te = row["from_entity"], row["to_entity"]
                if fe in parent and te in parent:
                    union(fe, te)

            for eid in parent:
                root = find(eid)
                communities.setdefault(root, []).append(eid)

        now = _now_utc()
        self._conn.execute("BEGIN IMMEDIATE")
        try:
            self._conn.execute("DELETE FROM community_members")
            self._conn.execute("DELETE FROM community_summaries")
            num = 0
            for i, (root, members) in enumerate(communities.items()):
                if len(members) < 2:
                    continue  # skip singletons
                community_id = f"community-{i:04d}"
                domains = {entity_info[m]["domain"] for m in members if entity_info[m].get("domain")}
                domain_label = ", ".join(sorted(d for d in domains if d)) or "mixed"
                names = sorted(entity_info[m]["name"] for m in members)
                summary = (
                    f"Cluster of {len(members)} entities in domain(s): {domain_label}. "
                    f"Members include: {', '.join(names[:10])}"
                    + (" …" if len(names) > 10 else ".")
                )
                theme = domain_label
                self._conn.execute(
                    """INSERT INTO community_summaries
                       (community_id, entity_ids, theme, summary, generated_at)
                       VALUES (?,?,?,?,?)""",
                    (community_id, _mask_graph_text(json.dumps(members)), _mask_graph_text(theme),
                     _mask_graph_text(summary), now),
                )
                for member_id in members:
                    self._conn.execute(
                        "INSERT OR IGNORE INTO community_members"
                        " (community_id, entity_id) VALUES (?,?)",
                        (community_id, member_id),
                    )
                num += 1
            self._conn.execute("COMMIT")
        except Exception:
            try:
                self._conn.execute("ROLLBACK")
            except Exception:
                pass
            raise

        return num

    def vacuum(self) -> None:
        """Run VACUUM to reclaim space. Updates kb_meta.last_vacuum."""
        self._conn.execute("VACUUM")
        self._conn.execute(
            "INSERT OR REPLACE INTO kb_meta (key, value) VALUES ('last_vacuum', ?)",
            (_now_utc(),),
        )

    def backup(self, tier: str = "daily", dest_dir: Path | None = None) -> Path:
        """Create a clean backup snapshot. See spec §10.1 for full contract.

        Step 1: Open a temp connection to OS temp file.
        Step 2: sqlite3.Connection.backup() — fully checkpointed WAL-free snapshot.
        Step 3: Close dest connection.
        Step 4: Atomic move temp → final OneDrive path.
        Step 5: Enforce retention (7 daily / 4 weekly / 6 monthly).
        Step 6: UPDATE kb_meta last_backup_<tier>.
        Step 7: UPDATE kb_meta last_backup_path.

        dest_dir: override the backup directory (used in tests to avoid OneDrive).
        """
        if tier not in ("daily", "weekly", "monthly"):
            raise ValueError(f"Invalid backup tier '{tier}'. Must be daily|weekly|monthly.")

        now = datetime.now(timezone.utc)

        # Determine filename
        if tier == "daily":
            fname = f"kb-{now.strftime('%Y-%m-%d')}.sqlite"
        elif tier == "weekly":
            fname = f"kb-{now.strftime('%G-W%V')}.sqlite"  # ISO week
        else:
            fname = f"kb-{now.strftime('%Y-%m')}.sqlite"

        # Resolve backup destination
        if dest_dir is not None:
            tier_dir = dest_dir
        else:
            backup_dir_override = os.environ.get("ARTHA_KB_BACKUP_DIR", "").strip()
            if backup_dir_override:
                backup_root = Path(backup_dir_override)
            else:
                backup_root = (self._db_path.parent if self._work_store else self._artha_dir) / "backups"
            if self._work_store:
                backup_root = backup_root / "work"
            tier_dir = backup_root / tier
        tier_dir.mkdir(parents=True, exist_ok=True)
        dest_path = tier_dir / fname

        # Step 1: Create temp file in OS temp dir (never on OneDrive)
        tmp_fd, tmp_path_str = tempfile.mkstemp(
            prefix=f"kb-backup-{os.getpid()}-",
            suffix=".sqlite",
        )
        tmp_path = Path(tmp_path_str)
        os.close(tmp_fd)

        try:
            # DEBT-035: Checkpoint WAL before backup to ensure consistent snapshot.
            # TRUNCATE mode folds WAL into the main DB and discards the sidecar.
            # If checkpoint is incomplete (busy_log > 0), skip backup this cycle.
            wal_result = self._conn.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()
            if wal_result and len(wal_result) >= 3:
                _blocked, _checkpointed, _remaining = wal_result
                if _remaining > 0:
                    _log.warning(
                        "KB backup: WAL checkpoint incomplete (%d frames remaining) — "
                        "skipping backup to avoid inconsistent snapshot",
                        _remaining,
                    )
                    if tmp_path.exists():
                        tmp_path.unlink(missing_ok=True)
                    return dest_path  # non-fatal skip

            # Step 2: Backup via Python stdlib — WAL-clean snapshot
            dest_conn = sqlite3.connect(str(tmp_path))
            try:
                self._conn.backup(dest_conn)
            finally:
                dest_conn.close()
            self.drill_backup(tmp_path)

            # Verify: no .sqlite-wal sidecar was created for the backup file
            wal_sidecar = tmp_path.with_suffix(".sqlite-wal")
            if wal_sidecar.exists():
                _log.warning("KB backup: unexpected WAL sidecar at %s — removing", wal_sidecar)
                wal_sidecar.unlink(missing_ok=True)

            # Step 4: Atomic move to final path
            try:
                shutil.move(str(tmp_path), str(dest_path))
            except OSError:
                # Cross-device (tmp on C:\, backup on D:\) — copy + unlink
                shutil.copy2(str(tmp_path), str(dest_path))
                tmp_path.unlink(missing_ok=True)
        except Exception:
            if tmp_path.exists():
                tmp_path.unlink(missing_ok=True)
            raise

        # Step 5: Enforce retention
        retention = {"daily": 7, "weekly": 4, "monthly": 6}
        keep_n = retention[tier]
        existing = sorted(tier_dir.glob("kb-*.sqlite"), key=lambda p: p.stat().st_mtime)
        while len(existing) > keep_n:
            oldest = existing.pop(0)
            try:
                oldest.unlink()
            except OSError as exc:
                _log.warning("KB backup retention: could not delete %s: %s", oldest, exc)

        # Steps 6 & 7: Update kb_meta
        now_iso = now.isoformat(timespec="seconds")
        self._conn.execute("BEGIN IMMEDIATE")
        try:
            self._conn.execute(
                "INSERT OR REPLACE INTO kb_meta (key, value) VALUES (?, ?)",
                (f"last_backup_{tier}", now_iso),
            )
            self._conn.execute(
                "INSERT OR REPLACE INTO kb_meta (key, value) VALUES ('last_backup_path', ?)",
                (str(dest_path),),
            )
            self._conn.execute("COMMIT")
        except Exception:
            try:
                self._conn.execute("ROLLBACK")
            except Exception:
                pass
            raise

        _log.info("KB backup: tier=%s path=%s", tier, dest_path)
        return dest_path

    @staticmethod
    def drill_backup(path: Path) -> None:
        """Restore the snapshot to an isolated database and verify its SQLite integrity."""
        with closing(sqlite3.connect(f"{path.resolve().as_uri()}?mode=ro", uri=True)) as snapshot:
            with closing(sqlite3.connect(":memory:")) as restored:
                snapshot.backup(restored)
                if (restored.execute("PRAGMA integrity_check").fetchall() != [("ok",)]
                        or restored.execute("PRAGMA foreign_key_check").fetchone() is not None):
                    raise RuntimeError("Knowledge graph restore drill failed")

    def close(self) -> None:
        """Close the DB connection."""
        try:
            self._conn.close()
        except Exception:
            pass

    def _maybe_gc(self, ttl_days: int = 90) -> int:
        """DEBT-KG-002: Prune ghost entities (no edges, no recent activity).

        A 'ghost entity' is an entity with:
          - zero edges in the KB
          - last_seen / created_at older than *ttl_days*

        Runs at most once per calendar day per process to avoid latency impact.
        Returns the number of entities removed.

        This is a best-effort cleanup — if the DB is busy or locked, we skip
        silently and return 0.
        """
        import datetime as _dt_gc
        # Rate-limit: at most once per day per process via a module-level sentinel
        _today = _dt_gc.date.today().isoformat()
        _gc_key = f"_kg_gc_last_{id(self)}"
        if getattr(self, _gc_key, None) == _today:
            return 0
        setattr(self, _gc_key, _today)

        cutoff_ts = (
            _dt_gc.datetime.utcnow() - _dt_gc.timedelta(days=ttl_days)
        ).isoformat()

        try:
            cur = self._conn.cursor()
            # Find entities with no edges and older than cutoff
            cur.execute(
                """
                SELECT e.id FROM entities e
                WHERE NOT EXISTS (
                    SELECT 1 FROM edges ed
                    WHERE ed.from_id = e.id OR ed.to_id = e.id
                )
                AND e.last_seen < ? AND e.created_at < ?
                """,
                (cutoff_ts, cutoff_ts),
            )
            ghost_ids = [row[0] for row in cur.fetchall()]
            if not ghost_ids:
                return 0
            placeholders = ",".join("?" * len(ghost_ids))
            cur.execute(f"DELETE FROM entities WHERE id IN ({placeholders})", ghost_ids)
            self._conn.commit()
            removed = len(ghost_ids)
            _log.info("KG_GC: removed %d ghost entities (ttl=%dd) (DEBT-KG-002)", removed, ttl_days)
            return removed
        except Exception as exc:  # noqa: BLE001
            _log.debug("KG_GC: skipped — %s", exc)
            return 0

    def gc_stale_entities(self, ttl_days: int = 90, dry_run: bool = False) -> int:
        """RD-18: Garbage-collect ghost entities from the knowledge graph.

        A 'ghost entity' is one that:
          - has no edges in the *relationships* table (orphaned node), AND
          - has not been updated within *ttl_days*

        Unlike the private `_maybe_gc()` (which rate-limits to once per day),
        this public method runs unconditionally — it is designed to be called
        from a weekly scheduled job or the ``--gc`` CLI flag.

        Args:
            ttl_days: Age threshold in days (default 90). Entities with
                ``updated_at`` older than this and no relationships are removed.
            dry_run:  If True, return the count without deleting anything.

        Returns:
            Number of entities removed (or that *would* be removed in dry_run).
        """
        import datetime as _dt  # noqa: PLC0415
        cutoff_ts = (
            _dt.datetime.now(_dt.timezone.utc) - _dt.timedelta(days=ttl_days)
        ).isoformat()

        try:
            cur = self._conn.cursor()
            # Relationships table uses from_entity / to_entity (not from_id / to_id)
            cur.execute(
                """
                SELECT e.id FROM entities e
                WHERE NOT EXISTS (
                    SELECT 1 FROM relationships r
                    WHERE r.from_entity = e.id OR r.to_entity = e.id
                )
                AND e.updated_at < ?
                AND e.created_at < ?
                """,
                (cutoff_ts, cutoff_ts),
            )
            ghost_ids = [row[0] for row in cur.fetchall()]
            if not ghost_ids:
                _log.info("KG_GC: no ghost entities found (ttl=%dd) (RD-18)", ttl_days)
                return 0
            if dry_run:
                _log.info(
                    "KG_GC dry_run: would remove %d ghost entities (ttl=%dd) (RD-18)",
                    len(ghost_ids), ttl_days,
                )
                return len(ghost_ids)
            placeholders = ",".join("?" * len(ghost_ids))
            cur.execute(f"DELETE FROM entities WHERE id IN ({placeholders})", ghost_ids)
            self._conn.commit()
            removed = len(ghost_ids)
            _log.info("KG_GC: removed %d ghost entities (ttl=%dd) (RD-18)", removed, ttl_days)
            return removed
        except Exception as exc:  # noqa: BLE001
            _log.warning("KG_GC: failed — %s (RD-18)", exc)
            return 0


# ---------------------------------------------------------------------------
# Factory — returns NullKnowledgeGraph on corruption (spec §6.5)
# ---------------------------------------------------------------------------

def get_kb(
    artha_dir: Path | None = None,
    db_path: Path | None = None,
    read_scope: KnowledgeGraphReadScope | None = None,
    *,
    work_store: bool = False,
) -> KnowledgeGraph | NullKnowledgeGraph:
    """Safe factory for KnowledgeGraph.

    Returns NullKnowledgeGraph if the DB is corrupted or inaccessible.
    All pipeline callers should use this factory, not KnowledgeGraph() directly,
    so that KB failures never crash the work briefing.
    """
    from lib.private_overrides import WorkKnowledgePolicyError

    try:
        return KnowledgeGraph(
            artha_dir=artha_dir,
            db_path=db_path,
            read_scope=read_scope,
            work_store=work_store,
        )
    except WorkKnowledgePolicyError:
        raise
    except sqlite3.DatabaseError as exc:
        _log.error("KB corrupted — returning NullKnowledgeGraph: %s", exc)
        _write_audit_log(artha_dir, f"[KB_CORRUPTED] {exc}")
        return NullKnowledgeGraph()
    except Exception as exc:
        _log.error("KB init failed — returning NullKnowledgeGraph: %s", exc)
        _write_audit_log(artha_dir, f"[KB_INIT_FAILED] {exc}")
        return NullKnowledgeGraph()


def _write_audit_log(artha_dir: Path | None, message: str) -> None:
    """Safe audit log write — never raises."""
    try:
        base = artha_dir or Path(__file__).resolve().parent.parent.parent
        audit = audit_log_path(base)
        ts = _now_utc()
        with open(audit, "a", encoding="utf-8") as fh:
            fh.write(f"[{ts}] KB | {message}\n")
    except Exception:
        pass


# ---------------------------------------------------------------------------
# KnowledgeEnricher — proactive context injection (spec §6.7)
# ---------------------------------------------------------------------------

class KnowledgeEnricher:
    """Pulls KB context into pipeline outputs proactively.

    Called by work_loop.py after entity detection and by work:prep.
    Always wraps calls in try/except — graph failures never crash the pipeline.
    """

    def __init__(self, kg: KnowledgeGraph | NullKnowledgeGraph) -> None:
        self.kg = kg

    def enrich_briefing(
        self,
        briefing: dict,
        token_budget: int = 800,
    ) -> dict:
        """Called by work_loop.py. Accepts a briefing dict, returns it enriched with 'kb_context'.

        Extracts entity mentions from briefing['summary'] / briefing['content'], looks up KB
        context, and injects a 'kb_context' markdown block into the returned dict.
        Returns the original dict unchanged if KB is empty or unavailable.
        """
        try:
            if not isinstance(briefing, dict):
                return {}
            summary = briefing.get("summary") or briefing.get("content") or ""
            # Derive candidate entity queries from words in the summary
            words = [w.strip(".,!?;:\"'") for w in summary.split() if len(w) > 3]
            briefing_entities = [" ".join(words[i:i + 2]) for i in range(0, min(len(words) - 1, 8), 2)]

            parts: list[str] = []
            used = 0
            per_entity_budget = token_budget // max(len(briefing_entities), 1)
            per_entity_budget = max(200, min(per_entity_budget, 400))

            for entity_name in briefing_entities[:3]:
                entity = self.kg.resolve_entity(entity_name)
                if entity is None:
                    continue
                ctx = self.kg.context_for(entity.id, token_budget=per_entity_budget, depth=1)
                if ctx is None or ctx.entity is None:
                    continue
                e = ctx.entity
                state_part = f" {e.current_state}." if e.current_state else ""
                staleness = (
                    f" ⚠ {e.effective_staleness}" if e.effective_staleness in ("stale", "expired") else ""
                )
                gaps_part = f" {len(ctx.gaps)} open gaps." if ctx.gaps else ""
                last_dec = ctx.decisions[0].get("title") if ctx.decisions else None
                dec_part = f" Last decision: {last_dec}." if last_dec else ""
                line = f"**{e.name}**:{state_part}{gaps_part}{dec_part}{staleness}"
                cost = _token_estimate(line)
                if used + cost > token_budget:
                    break
                parts.append(line)
                used += cost

            result = dict(briefing)
            if parts:
                result["kb_context"] = "## KB Context\n\n" + "\n\n".join(parts)
            return result
        except Exception as exc:
            _log.warning("KnowledgeEnricher.enrich_briefing failed: %s", exc)
            return dict(briefing) if isinstance(briefing, dict) else {}

    def enrich_meeting_prep(
        self,
        context: dict,
        token_budget: int = 2000,
    ) -> dict:
        """Called by work:prep. Accepts a context dict with 'meeting_title'/'attendees',
        returns it enriched with 'kb_context'."""
        try:
            if not isinstance(context, dict):
                return {}
            meeting_title = context.get("meeting_title") or context.get("title") or ""
            parts: list[str] = []
            if meeting_title:
                candidates = self.kg.resolve_entity_candidates(meeting_title, limit=3)
                for entity, _, _ in candidates:
                    ctx = self.kg.context_for(
                        entity.id, token_budget=token_budget // max(len(candidates), 1)
                    )
                    if ctx is None or ctx.entity is None:
                        continue
                    parts.append(self._format_context_block(ctx))
                if not parts:
                    # Fallback: FTS search
                    results = self.kg.search(meeting_title, limit=5)
                    for sr in results[:2]:
                        if sr.source_type == "entity":
                            ctx = self.kg.context_for(sr.entity_id, token_budget=600)
                            if ctx and ctx.entity:
                                parts.append(self._format_context_block(ctx))
            result = dict(context)
            if parts:
                result["kb_context"] = "\n\n".join(parts)
            return result
        except Exception as exc:
            _log.warning("KnowledgeEnricher.enrich_meeting_prep failed: %s", exc)
            return dict(context) if isinstance(context, dict) else {}

    def _format_context_block(self, ctx: EntityContext) -> str:
        """Compact graph-markdown notation (§4.11a).

        Each entity renders on one line:
          - **<name>** [<type>|<lifecycle_stage>|<confidence:.2f>] → <rel_type>: <target>; ...
        This achieves ~3× token density vs. the previous prose format.
        """
        if ctx.entity is None:
            return ""
        e = ctx.entity
        # Build relationship tail: "→ rel_type: target_name; ..."
        rel_parts: list[str] = []
        for edge in ctx.edges[:5]:
            other_id = edge.to_entity if edge.from_entity == e.id else edge.from_entity
            other_ent = self.kg.get_entity(other_id)
            other_name = other_ent.name if other_ent else other_id
            rel_parts.append(f"{edge.rel_type}: {other_name}")
        rel_tail = " → " + "; ".join(rel_parts) if rel_parts else ""
        lc = e.lifecycle_stage or "unknown"
        conf = f"{e.confidence:.2f}" if e.confidence is not None else "?"
        line = f"- **{e.name}** [{e.type or 'entity'}|{lc}|{conf}]{rel_tail}"
        extras: list[str] = []
        if ctx.gaps:
            extras.append(f"gaps: {', '.join(g.name for g in ctx.gaps[:3])}")
        if ctx.decisions:
            d = ctx.decisions[0]
            extras.append(f"last-decision: {d.get('title', '')}")
        if e.current_state:
            extras.append(f"state: {e.current_state}")
        if extras:
            line += "  (" + "; ".join(extras) + ")"
        return line


# ---------------------------------------------------------------------------
# CLI entry point — RD-18
# ---------------------------------------------------------------------------

if __name__ == "__main__":
    import argparse as _argparse  # noqa: PLC0415

    _parser = _argparse.ArgumentParser(
        description="Knowledge Graph utility commands",
        prog="python -m lib.knowledge_graph",
    )
    _parser.add_argument(
        "--gc",
        action="store_true",
        help=(
            "RD-18: Garbage-collect ghost entities (no relationships, "
            "updated_at older than --ttl-days). "
            "Intended for weekly scheduled execution."
        ),
    )
    _parser.add_argument(
        "--ttl-days",
        type=int,
        default=90,
        metavar="N",
        help="Age threshold in days for GC (default: 90)",
    )
    _parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Report what GC would remove without actually deleting",
    )
    _args = _parser.parse_args()

    if _args.gc:
        import logging as _logging  # noqa: PLC0415
        _logging.basicConfig(level=_logging.INFO, format="%(levelname)s %(message)s")
        _kb = get_kb()
        _removed = _kb.gc_stale_entities(ttl_days=_args.ttl_days, dry_run=_args.dry_run)
        if _args.dry_run:
            print(f"[kg-gc] dry_run: {_removed} ghost entities would be removed "
                  f"(ttl={_args.ttl_days}d)")
        else:
            print(f"[kg-gc] removed {_removed} ghost entities (ttl={_args.ttl_days}d)")
    else:
        _parser.print_help()
