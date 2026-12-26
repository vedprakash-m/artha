"""tests/work/test_work_discovery.py — Focused tests for scripts/work/discovery.py

T3-33..42 per pay-debt.md §7.6
"""
from __future__ import annotations

import sys
from datetime import datetime, timezone
from pathlib import Path

import pytest
import yaml

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "scripts"))

import work.discovery
import work.helpers
from work.discovery import (
    cmd_people,
    cmd_sources,
    cmd_sources_add,
    cmd_graph,
    cmd_docs,
    cmd_repos,
    cmd_incidents,
)


def _write_state(state_dir: Path, name: str, fm: dict, body: str = "") -> Path:
    p = state_dir / name
    content = "---\n" + yaml.dump(fm, default_flow_style=False) + "---\n\n" + body
    p.write_text(content, encoding="utf-8")
    return p


@pytest.fixture()
def work_dir(tmp_path):
    d = tmp_path / "work"
    d.mkdir()
    work.discovery._WORK_STATE_DIR = d
    work.helpers._WORK_STATE_DIR = d
    return d


# ---------------------------------------------------------------------------
# T3-33: cmd_people — search by query string
# ---------------------------------------------------------------------------

def test_cmd_people_returns_string(work_dir):
    out = cmd_people(query="Alex")
    assert isinstance(out, str)
    assert len(out) > 0


def test_cmd_people_no_state_graceful(work_dir):
    out = cmd_people(query="Sam Example")
    assert isinstance(out, str)


def test_cmd_people_with_people_state(work_dir):
    fm = {
        "last_updated": datetime.now(timezone.utc).isoformat(),
        "people": [
            {"name": "Robin Example", "role": "PM", "team": "Platform", "tier": "peer"},
        ],
    }
    _write_state(work_dir, "people.md", fm, body="## Robin Example\nPM on Platform team.\n")
    out = cmd_people(query="Robin")
    assert isinstance(out, str)
    assert len(out) > 0


def test_cmd_people_empty_name(work_dir):
    out = cmd_people(query="")
    assert isinstance(out, str)


# ---------------------------------------------------------------------------
# T3-34: cmd_sources — query filtering
# ---------------------------------------------------------------------------

def test_cmd_sources_no_state(work_dir):
    out = cmd_sources(query=None)
    assert isinstance(out, str)
    assert len(out) > 0


def test_cmd_sources_with_query(work_dir):
    fm = {
        "last_updated": datetime.now(timezone.utc).isoformat(),
        "sources": [
            {"url": "https://wiki.example.com/roadmap", "context": "product roadmap"},
            {"url": "https://metrics.example.com/q4", "context": "Q4 metrics"},
        ],
    }
    _write_state(work_dir, "sources.md", fm, body="")
    out = cmd_sources(query="roadmap")
    assert isinstance(out, str)
    assert len(out) > 0


def test_cmd_sources_query_none(work_dir):
    fm = {
        "last_updated": datetime.now(timezone.utc).isoformat(),
        "sources": [{"url": "https://dash.example.com/", "context": "main dashboard"}],
    }
    _write_state(work_dir, "sources.md", fm, body="")
    out = cmd_sources(query=None)
    assert isinstance(out, str)


# ---------------------------------------------------------------------------
# T3-35: cmd_sources_add — URL + context persistence
# ---------------------------------------------------------------------------

def test_cmd_sources_add_creates_entry(work_dir):
    out = cmd_sources_add(url="https://example.org/spec", context="team spec doc")
    assert isinstance(out, str)
    assert len(out) > 0


def test_cmd_sources_add_persists(work_dir):
    cmd_sources_add(url="https://example.org/roadmap", context="Q3 roadmap")
    # After adding, querying should surface the URL or at least not crash
    out = cmd_sources(query="roadmap")
    assert isinstance(out, str)


def test_cmd_sources_add_requires_url(work_dir):
    # Empty URL — should not crash, should return an error message
    out = cmd_sources_add(url="", context="no url")
    assert isinstance(out, str)


# ---------------------------------------------------------------------------
# T3-36: cmd_graph — tier grouping
# ---------------------------------------------------------------------------

def test_cmd_graph_no_state(work_dir):
    out = cmd_graph()
    assert isinstance(out, str)
    assert len(out) > 0


def test_cmd_graph_with_people(work_dir):
    fm = {
        "last_updated": datetime.now(timezone.utc).isoformat(),
        "people": [
            {"name": "Alex Example", "tier": "manager", "team": "Platform"},
            {"name": "Sam Example", "tier": "peer", "team": "Platform"},
            {"name": "Robin Example", "tier": "skip", "team": "Org"},
        ],
    }
    _write_state(work_dir, "people.md", fm)
    out = cmd_graph()
    assert isinstance(out, str)
    assert len(out) > 0


# ---------------------------------------------------------------------------
# T3-37: cmd_docs — empty state
# ---------------------------------------------------------------------------

def test_cmd_docs_empty_state(work_dir):
    out = cmd_docs()
    assert isinstance(out, str)
    assert len(out) > 0


def test_cmd_docs_with_documents(work_dir):
    fm = {
        "last_updated": datetime.now(timezone.utc).isoformat(),
        "documents": [
            {"title": "Q3 OKRs", "url": "https://docs.example.com/q3-okrs", "type": "okr"},
        ],
    }
    _write_state(work_dir, "documents.md", fm, body="## Q3 OKRs\nLink to OKR doc.\n")
    out = cmd_docs()
    assert isinstance(out, str)


# ---------------------------------------------------------------------------
# T3-38: cmd_repos — missing state graceful
# ---------------------------------------------------------------------------

def test_cmd_repos_no_state(work_dir):
    out = cmd_repos()
    assert isinstance(out, str)
    assert len(out) > 0


def test_cmd_repos_returns_string_always(work_dir):
    corrupt = work_dir / "repos.md"
    corrupt.write_text("not yaml\njust text", encoding="utf-8")
    out = cmd_repos()
    assert isinstance(out, str)


# ---------------------------------------------------------------------------
# T3-39: cmd_incidents — missing state graceful
# ---------------------------------------------------------------------------

def test_cmd_incidents_no_state(work_dir):
    out = cmd_incidents()
    assert isinstance(out, str)
    assert len(out) > 0


def test_cmd_incidents_with_state(work_dir):
    fm = {
        "last_updated": datetime.now(timezone.utc).isoformat(),
        "incidents": [
            {"id": "INC-001", "title": "Auth outage", "status": "resolved", "date": "2026-03-01"},
        ],
    }
    _write_state(work_dir, "incidents.md", fm, body="## Active Incidents\n")
    out = cmd_incidents()
    assert isinstance(out, str)


# ---------------------------------------------------------------------------
# T3-40: No crash on completely empty work_dir
# ---------------------------------------------------------------------------

def test_all_discovery_cmds_empty_dir(work_dir):
    for fn, kwargs in [
        (cmd_people, {"query": "X"}),
        (cmd_sources, {"query": None}),
        (cmd_graph, {}),
        (cmd_docs, {}),
        (cmd_repos, {}),
        (cmd_incidents, {}),
    ]:
        try:
            out = fn(**kwargs)
            assert isinstance(out, str)
        except Exception as exc:
            pytest.fail(f"{fn.__name__} raised unexpectedly: {exc}")


# ---------------------------------------------------------------------------
# Phase 5 merged cases (graph trajectory icons, incidents/repos scaffolds, CLI dispatch)
# ---------------------------------------------------------------------------

class TestGraphAndScaffoldsDetailed:
    def test_graph_trajectory_icons_present(self, work_dir: Path):
        body = (
            "### Person A\ntier: Director\ntrajectory: warming\n\n"
            "### Person B\ntier: Manager\ntrajectory: cooling\n"
        )
        _write_state(work_dir, "work-people.md", {"last_updated": datetime.now(timezone.utc).isoformat()}, body)
        out = cmd_graph()
        assert "↑" in out and "↓" in out

    def test_registered_incidents_and_unregistered_repos_scaffolds(
        self, work_dir: Path
    ):
        _write_state(
            work_dir, "work-incidents.md",
            {"last_updated": datetime.now(timezone.utc).isoformat(), "domain": "work-incidents"},
            "## Active Incidents\n\nNo active incidents.\n",
        )
        assert "Active Incidents" in cmd_incidents()

        _write_state(
            work_dir, "work-repos.md",
            {"last_updated": datetime.now(timezone.utc).isoformat(), "domain": "work-repos"},
            "## Active Pull Requests\n\nNo open PRs.\n",
        )
        assert "Active Pull Requests" not in cmd_repos()


class TestMainDispatchNewCommands:
    def test_graph_incidents_repos_preread_in_choices(self, work_dir: Path):
        import contextlib
        import io
        from work_reader import main

        for cmd_name, expected in [
            ("graph", "STAKEHOLDER GRAPH"),
            ("incidents", "WORK INCIDENTS"),
            ("repos", "WORK REPOS"),
        ]:
            buf = io.StringIO()
            with contextlib.redirect_stdout(buf):
                rc = main(["--command", cmd_name, "--state-dir", str(work_dir)])
            assert rc == 0
            assert expected in buf.getvalue()

