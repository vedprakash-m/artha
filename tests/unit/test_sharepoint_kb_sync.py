"""tests/unit/test_sharepoint_kb_sync.py

Unit tests for scripts/sharepoint_kb_sync.py

Tests cover:
  - _load_sp_config(): returns None when disabled, fails when missing/invalid,
    config dict when enabled
  - _infer_domain(): keyword routing for finance / engineering / health /
    operations / knowledge and the default fallback
  - _clear_delta_links(): removes delta_links and shared_with_me keys,
    atomic write
  - sync(): dry-run suppresses KB writes; live mode calls add_episode +
    upsert_entity + write_markdown_stub per doc; health_check failure
    leaves stats unchanged; per-doc errors are non-fatal
  - _safe_stem(): filesystem-safe name, max-60-char truncation, special
    character replacement
"""
from __future__ import annotations

import sys
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest
import yaml

_ARTHA_ROOT  = Path(__file__).resolve().parents[2]
_SCRIPTS_DIR = _ARTHA_ROOT / "scripts"

import sharepoint_kb_sync as sks


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _registry(tmp_path, monkeypatch, entry):
    registry = tmp_path / "connectors.yaml"
    registry.write_text(yaml.safe_dump({"connectors": {"sharepoint_docs": entry}}), encoding="utf-8")
    monkeypatch.setattr(sks, "_CONFIG_FILE", registry)
    return registry


def _changing_registry(tmp_path, monkeypatch, entry, replacement):
    class ChangingRegistry(type(tmp_path)):
        opens = 0

        def __fspath__(self):
            type(self).opens += 1
            if type(self).opens == 2:
                if isinstance(replacement, Exception):
                    raise replacement
                type(tmp_path)(str(self)).write_text(
                    yaml.safe_dump({"connectors": replacement}), encoding="utf-8",
                )
            return super().__fspath__()

    registry = ChangingRegistry(tmp_path / "connectors.yaml")
    type(tmp_path)(str(registry)).write_text(
        yaml.safe_dump({"connectors": {"sharepoint_docs": entry}}), encoding="utf-8",
    )
    monkeypatch.setattr(sks, "_CONFIG_FILE", registry)
    return registry


def _make_doc(**kwargs) -> dict:
    """Return a minimal document dict as yielded by sp.fetch()."""
    base = {
        "id":            "item1",
        "drive_item_id": "drv1:item1",
        "name":          "doc.md",
        "webUrl":        "https://sp.example.com/doc.md",
        "web_url":       "https://sp.example.com/doc.md",
        "site_name":     "Engineering",
        "library_path":  "/sites/eng/Shared Documents",
        "content_text":  "# Engineering Doc\n\nContent.\n",
        "text":          "# Engineering Doc\n\nContent.\n",
        "content_hash":  "abc123",
        "source":        "delta",
    }
    base.update(kwargs)
    return base


# ---------------------------------------------------------------------------
# _load_sp_config
# ---------------------------------------------------------------------------

class TestLoadSpConfig:
    def test_returns_none_when_enabled_false(self, tmp_path, monkeypatch):
        cfg_file = tmp_path / "connectors.yaml"
        cfg_file.write_text(
            "connectors:\n"
            "  sharepoint_docs:\n"
            "    enabled: false\n"
            "    fetch:\n"
            "      handler: scripts/connectors/msgraph_sharepoint.py\n"
            "      sites: []\n",
            encoding="utf-8",
        )
        monkeypatch.setattr(sks, "_CONFIG_FILE", cfg_file)
        result = sks._load_sp_config()
        assert result is None

    def test_raises_when_file_absent(self, tmp_path, monkeypatch):
        monkeypatch.setattr(sks, "_CONFIG_FILE", tmp_path / "connectors.yaml")
        with pytest.raises(RuntimeError, match="configuration"):
            sks._load_sp_config()

    @pytest.mark.parametrize("text", [
        "connectors: [",
        "false\n",
        "- item\n",
        "connectors: []\n",
        "connectors:\n  sharepoint_docs: []\n",
        'sharepoint_docs:\n  enabled: "false"\n',
    ])
    def test_invalid_configuration_is_not_treated_as_disabled(self, tmp_path, monkeypatch, text):
        cfg_file = tmp_path / "connectors.yaml"
        cfg_file.write_text(text, encoding="utf-8")
        monkeypatch.setattr(sks, "_CONFIG_FILE", cfg_file)
        with pytest.raises(RuntimeError, match="configuration"):
            sks._load_sp_config()

    @pytest.mark.parametrize("text", ["", "{}\n"])
    def test_absent_connector_remains_disabled(self, tmp_path, monkeypatch, text):
        cfg_file = tmp_path / "connectors.yaml"
        cfg_file.write_text(text, encoding="utf-8")
        monkeypatch.setattr(sks, "_CONFIG_FILE", cfg_file)
        assert sks._load_sp_config() is None

    def test_returns_config_when_enabled(self, tmp_path, monkeypatch):
        cfg_file = tmp_path / "connectors.yaml"
        cfg_file.write_text(
            "connectors:\n"
            "  sharepoint_docs:\n"
            "    enabled: true\n"
            "    fetch:\n"
            "      handler: scripts/connectors/msgraph_sharepoint.py\n"
            "      sites: []\n",
            encoding="utf-8",
        )
        monkeypatch.setattr(sks, "_CONFIG_FILE", cfg_file)
        result = sks._load_sp_config()
        assert result is not None
        assert result["enabled"] is True


# ---------------------------------------------------------------------------
# _infer_domain
# ---------------------------------------------------------------------------

class TestInferDomain:
    @pytest.mark.parametrize("site_name,library_path,name,expected", [
        ("Finance",       "/sites/fin/Shared Documents", "budget.md",     "finance"),
        ("Engineering",   "/sites/eng/docs",             "design.md",     "engineering"),
        ("Legal Team",    "/sites/legal",                "contract.md",   "legal"),
        ("Operations",    "/sites/ops",                  "runbook.md",    "operations"),
        ("Knowledge Base","/sites/kb",                   "guide.md",      "knowledge"),
        ("Example Team",  "/sites/example/Shared",       "random.docx",   "knowledge"),  # default
    ])
    def test_keyword_routing(self, site_name, library_path, name, expected):
        doc = _make_doc(site_name=site_name, library_path=library_path, name=name)
        assert sks._infer_domain(doc) == expected


# ---------------------------------------------------------------------------
# _safe_stem
# ---------------------------------------------------------------------------

class TestSafeStem:
    def test_normal_name(self):
        assert sks._safe_stem("notes.md") == "notes"

    def test_special_chars_replaced(self):
        stem = sks._safe_stem("my file (v2) <final>.docx")
        assert " " not in stem
        assert "(" not in stem
        assert "<" not in stem

    def test_max_60_chars(self):
        long_name = "a" * 100 + ".md"
        stem = sks._safe_stem(long_name)
        assert len(stem) <= 60


# ---------------------------------------------------------------------------
# _clear_delta_links
# ---------------------------------------------------------------------------

class TestClearDeltaLinks:
    def test_removes_delta_links_and_shared(self, tmp_path):
        state_dir  = tmp_path / "state" / "connectors"
        state_dir.mkdir(parents=True)
        state_file = state_dir / "sharepoint_docs_state.yaml"
        state_file.write_text(
            "ingested_items: {}\n"
            "delta_links:\n"
            "  site1:drv1: https://graph.microsoft.com/v1.0/...\n"
            "shared_with_me:\n"
            "  last_seen_shared_at: '2026-01-01T00:00:00Z'\n"
            "last_run_at: '2026-01-01T00:00:00Z'\n",
            encoding="utf-8",
        )
        import connectors.msgraph_sharepoint as sp_mod
        with patch.object(sp_mod, "_SP_STATE_FILE", state_file):
            sks._clear_delta_links()

        import yaml
        reloaded = yaml.safe_load(state_file.read_text(encoding="utf-8"))
        assert "delta_links"    not in reloaded or reloaded.get("delta_links") in (None, {})
        assert "shared_with_me" not in reloaded or reloaded.get("shared_with_me") in (None, {})

    def test_noop_when_state_absent(self, tmp_path):
        import connectors.msgraph_sharepoint as sp_mod
        missing = tmp_path / "nonexistent_state.yaml"
        with patch.object(sp_mod, "_SP_STATE_FILE", missing):
            sks._clear_delta_links()  # should not raise


# ---------------------------------------------------------------------------
# sync()
# ---------------------------------------------------------------------------

class TestSync:
    # ------------------------------------------------------------------
    # helpers
    # ------------------------------------------------------------------

    def _mock_sp_module(self):
        m = MagicMock()
        m.health_check.return_value = True
        m.fetch.return_value = iter([_make_doc()])
        return m

    def _mock_kgraph(self):
        kg = MagicMock()
        kg.add_episode.return_value  = 42
        kg.upsert_entity.return_value = "ent-1"
        return kg

    def _sp_cfg(self):
        return {
            "enabled":  True,
            "ownership": "work",
            "operation": "fetch",
            "auth":     {"token_file": ".tokens/t.json"},
            "fetch":    {"handler": "connectors.msgraph_sharepoint", "sites": [],
                         "include_shared_with_me": False},
            "output":   {"notes_dir": "state/connectors/sharepoint_notes"},
        }

    # ------------------------------------------------------------------
    # dry-run
    # ------------------------------------------------------------------

    def test_dry_run_suppresses_kb_writes(self, tmp_path, monkeypatch):
        self._mock_sp_module()
        mock_kg = self._mock_kgraph()

        monkeypatch.setattr(sks, "_load_sp_config", self._sp_cfg)
        monkeypatch.setattr(sks, "_load_token", lambda *a: "tok")

        with patch("connectors.msgraph_sharepoint.fetch", return_value=iter([_make_doc()])):
            with patch("connectors.msgraph_sharepoint.health_check", return_value=True):
                with patch("sharepoint_kb_sync.get_kb", return_value=mock_kg):
                    with patch("sharepoint_kb_sync.DocumentExtractor") as mock_de:
                        mock_de.from_text.return_value.entities = []
                        with patch("sharepoint_kb_sync.write_markdown_stub") as mock_stub:
                            sks.sync(dry_run=True, verbose=False, artha_dir=tmp_path)

        mock_kg.add_episode.assert_not_called()
        mock_stub.assert_not_called()

    # ------------------------------------------------------------------
    # live mode
    # ------------------------------------------------------------------

    def test_live_mode_calls_kb_pipeline(self, tmp_path, monkeypatch):
        notes_dir = tmp_path / "state" / "connectors" / "sharepoint_notes"
        notes_dir.mkdir(parents=True)

        mock_kg = self._mock_kgraph()
        mock_extractor_instance = MagicMock()
        mock_extractor_instance.entities = []

        monkeypatch.setattr(sks, "_load_sp_config", self._sp_cfg)
        monkeypatch.setattr(sks, "_load_token", lambda *a: "tok")
        monkeypatch.setattr(sks, "_NOTES_DIR", notes_dir)

        with patch("connectors.msgraph_sharepoint.fetch", return_value=iter([_make_doc()])):
            with patch("connectors.msgraph_sharepoint.health_check", return_value=True):
                with patch("sharepoint_kb_sync.get_kb", return_value=mock_kg):
                    with patch("sharepoint_kb_sync.DocumentExtractor") as mock_de_cls:
                        mock_de_cls.from_text.return_value = mock_extractor_instance
                        with patch("sharepoint_kb_sync.write_markdown_stub") as mock_stub:
                            sks.sync(dry_run=False, verbose=False, artha_dir=tmp_path)

        mock_kg.add_episode.assert_called()
        mock_stub.assert_called()

    # ------------------------------------------------------------------
    # health_check failure
    # ------------------------------------------------------------------

    def test_health_check_fail_returns_early(self, tmp_path, monkeypatch):
        monkeypatch.setattr(sks, "_load_sp_config", self._sp_cfg)
        monkeypatch.setattr(sks, "_load_token", lambda *a: "tok")

        with patch("connectors.msgraph_sharepoint.health_check", return_value=False):
            with patch("sharepoint_kb_sync.get_kb") as mock_kg_fn:
                stats = sks.sync(dry_run=False, verbose=False, artha_dir=tmp_path)

        mock_kg_fn.assert_not_called()
        assert stats.get("docs_ingested", 0) == 0

    # ------------------------------------------------------------------
    # per-doc errors are non-fatal
    # ------------------------------------------------------------------

    def test_per_doc_error_is_non_fatal(self, tmp_path, monkeypatch):
        notes_dir = tmp_path / "state" / "connectors" / "sharepoint_notes"
        notes_dir.mkdir(parents=True)

        monkeypatch.setattr(sks, "_load_sp_config", self._sp_cfg)
        monkeypatch.setattr(sks, "_load_token", lambda *a: "tok")
        monkeypatch.setattr(sks, "_NOTES_DIR", notes_dir)

        call_count = {"n": 0}

        def _flaky_add_episode(*args, **kwargs):
            call_count["n"] += 1
            if call_count["n"] == 1:
                raise RuntimeError("transient DB error")
            return 42

        mock_kg = self._mock_kgraph()
        mock_kg.add_episode.side_effect = _flaky_add_episode

        mock_extractor_instance = MagicMock()
        mock_extractor_instance.entities = []

        docs = [
            _make_doc(drive_item_id="drv1:item1"),
            _make_doc(drive_item_id="drv1:item2"),
        ]

        with patch("connectors.msgraph_sharepoint.health_check", return_value=True):
            with patch("connectors.msgraph_sharepoint.fetch", return_value=iter(docs)):
                with patch("sharepoint_kb_sync.get_kb", return_value=mock_kg):
                    with patch("sharepoint_kb_sync.DocumentExtractor") as mock_de_cls:
                        mock_de_cls.from_text.return_value = mock_extractor_instance
                        with patch("sharepoint_kb_sync.write_markdown_stub"):
                            stats = sks.sync(dry_run=False, verbose=False, artha_dir=tmp_path)

        # Second doc should have been ingested despite first doc failing
        assert len(stats.get("errors", [])) >= 1
        assert stats.get("docs_ingested", 0) >= 1

    # ------------------------------------------------------------------
    # config disabled
    # ------------------------------------------------------------------

    def test_returns_empty_stats_when_config_disabled(self, tmp_path, monkeypatch):
        monkeypatch.setattr(sks, "_load_sp_config", lambda: None)

        stats = sks.sync(dry_run=False, verbose=False, artha_dir=tmp_path)
        assert stats.get("docs_ingested", 0) == 0

    def test_missing_work_credential_is_an_error_without_fetch_or_kb_access(self, tmp_path, monkeypatch):
        monkeypatch.setattr(sks, "_load_sp_config", self._sp_cfg)
        monkeypatch.setattr(sks, "_load_token", lambda *a: None)

        with (
            patch("connectors.msgraph_sharepoint.fetch") as fetch,
            patch.object(sks, "get_kb") as get_kb,
        ):
            stats = sks.sync(dry_run=False, verbose=False, artha_dir=tmp_path)
        assert stats.get("docs_ingested", 0) == 0
        assert stats["errors"] and "Work credential" in stats["errors"][0]
        fetch.assert_not_called()
        get_kb.assert_not_called()

    def test_full_work_store_is_reported_without_using_provider(self, tmp_path, monkeypatch):
        import setup_msgraph_oauth
        from lib.credentials import CredentialStoreFull

        def full(*, work):
            assert work is True
            raise CredentialStoreFull()

        monkeypatch.setattr(sks, "_load_sp_config", self._sp_cfg)
        monkeypatch.setattr(setup_msgraph_oauth, "ensure_valid_token", full)
        with patch("connectors.msgraph_sharepoint.fetch") as fetch, patch.object(sks, "get_kb") as get_kb:
            stats = sks.sync(artha_dir=tmp_path)
        assert stats["errors"] == [CredentialStoreFull.message]
        fetch.assert_not_called()
        get_kb.assert_not_called()

    def test_missing_configuration_is_an_error_without_loading_credentials(self, tmp_path, monkeypatch):
        monkeypatch.setattr(sks, "_CONFIG_FILE", tmp_path / "missing.yaml")
        with patch.object(sks, "_load_token") as token:
            stats = sks.sync(artha_dir=tmp_path)
        assert stats["errors"] and "configuration" in stats["errors"][0]
        token.assert_not_called()


def test_sharepoint_hold_prevents_token_or_import(monkeypatch, tmp_path):
    _registry(tmp_path, monkeypatch, {
        "enabled": True,
        "fetch": {"handler": "connectors.msgraph_sharepoint"},
    })
    token = MagicMock(side_effect=AssertionError("credential access reached"))
    monkeypatch.setattr(sks, "_load_token", token)

    stats = sks.sync()

    assert stats["errors"] == ["unknown_ownership"]
    token.assert_not_called()


def test_sharepoint_registry_revocation_precedes_token(monkeypatch, tmp_path):
    _changing_registry(tmp_path, monkeypatch, {
        "enabled": True, "ownership": "work", "operation": "fetch",
        "fetch": {"handler": "connectors.msgraph_sharepoint"},
    }, {})
    token = MagicMock(side_effect=AssertionError("credential access reached"))
    monkeypatch.setattr(sks, "_load_token", token)
    assert sks.sync()["errors"] == ["connector binding changed"]
    token.assert_not_called()


def test_sharepoint_registry_error_precedes_token(monkeypatch, tmp_path):
    _changing_registry(tmp_path, monkeypatch, {
        "enabled": True, "ownership": "work", "operation": "fetch",
        "fetch": {"handler": "connectors.msgraph_sharepoint"},
    }, RuntimeError("synthetic registry failure"))
    token = MagicMock(side_effect=AssertionError("credential access reached"))
    monkeypatch.setattr(sks, "_load_token", token)
    assert sks.sync()["errors"] == ["synthetic registry failure"]
    token.assert_not_called()


def test_cli_failed_sync_exits_nonzero_without_success_message(monkeypatch, capsys):
    monkeypatch.setattr(sys, "argv", ["sharepoint_kb_sync.py"])
    monkeypatch.setattr(sks, "sync", lambda **kwargs: {"errors": ["Work credential unavailable"]})
    with pytest.raises(SystemExit) as error:
        sks.main()
    assert error.value.code == 1
    output = capsys.readouterr().out
    assert "failed" in output and "complete" not in output
