"""Real Catch-up command regressions for target custody and Open Item references."""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest


class Install:
    def __init__(self, root):
        self.root = root
        root.mkdir()
        project = Path(__file__).resolve().parents[2]
        shutil.copytree(project / "scripts", root / "scripts",
                        ignore=shutil.ignore_patterns("__pycache__", "*.pyc"))
        shutil.copytree(project / "config", root / "config",
                        ignore=shutil.ignore_patterns("user_profile.yaml", "user_context.yaml",
                                                      "connectors.yaml", "catchup_core.yaml"))
        for name in ("state", "briefings", "backups", "summaries", "tmp"):
            (root / name).mkdir()
        (root / "config" / "user_profile.yaml").write_text(
            "schema_version: '1.1'\nfamily:\n  primary_user:\n    name: Synthetic\n"
            "household:\n  type: single\nlocation:\n  timezone: UTC\n"
            "private_overrides:\n  device_suppress: []\n"
            "briefing:\n  archive_enabled: true\nbackup:\n  state_files:\n"
            "    - {name: open_items, sensitive: false}\n"
            "    - {name: goals, sensitive: false}\n"
            "    - {name: health-check, sensitive: false}\n", encoding="utf-8")
        (root / "config" / "connectors.yaml").write_text("connectors: {}\n", encoding="utf-8")
        (root / "config" / "catchup_core.yaml").write_text("cutover: false\n", encoding="utf-8")
        (root / "config" / "skills.yaml").write_text("skills: {}\n", encoding="utf-8")
        (root / "state" / "open_items.md").write_text(_items(), encoding="utf-8")
        (root / "state" / "goals.md").write_text(
            "---\nschema_version: '1.1'\ndomain: goals\nlast_updated: '2026-12-22'\n---\n# Goals\n",
            encoding="utf-8")
        (root / "state" / "health-check.md").write_text("---\ncatch_up_count: 0\n---\n# Health\n",
                                                        encoding="utf-8")

    def command(self, host, args, *, stdin=None):
        local = self.root / host
        if os.name == "nt":
            from catchup_core.quarantine_fs_windows import ensure_private_directory
            ensure_private_directory(local)
        else:
            local.mkdir(mode=0o700, exist_ok=True)
        env = {**os.environ, "ARTHA_LOCAL_DIR": str(local),
               "ARTHA_STATE_BACKUP_DIR": str(local / "state-backups"), "ARTHA_NO_REEXEC": "1",
               "PYTHONDONTWRITEBYTECODE": "1", "PYTHONUTF8": "1", "SYNTHETIC_HOST": host}
        return subprocess.run([sys.executable, "-B", str(self.root / "driver.py"), "--catchup", *args],
                              cwd=self.root, env=env, input=stdin, text=True, encoding="utf-8",
                              capture_output=True, timeout=60, check=False)

    def call(self, host, args, **kwargs):
        result = self.command(host, args, **kwargs)
        return result.returncode, json.loads(result.stdout)

    def checkpoint(self, host):
        return json.loads((self.root / host / "pipeline-checkpoint.json").read_text(encoding="utf-8"))


def _items():
    return ("---\nschema_version: '1.1'\ndomain: open_items\n---\n# Open Items\n\n## Active Items\n\n"
            "- id: OI-001\n  source_domain: goals\n  description: Synthetic commitment\n"
            "  priority: P1\n  status: open\n  deadline: 2030-01-01\n\n## Completed\n\n")


def _ready(install):
    code, data = install.call("first", ["start"])
    assert code == 0 and data["outcome"] == "ready", data
    return data


def _finish(install, run):
    draft = install.root / "first" / "catchup" / run["run_id"] / "draft.md"
    draft.parent.mkdir(parents=True, exist_ok=True)
    draft.write_text("Synthetic Briefing.\n", encoding="utf-8")
    code, data = install.call("first", ["finish", "--run-id", run["run_id"], "--briefing", str(draft)])
    assert code == 0 and data["outcome"] == "completed", data


_DRIVER = """
import os, socket, sys
from pathlib import Path
root = Path.cwd()
sys.path.insert(0, str(root / "scripts"))
socket.gethostname = lambda: os.environ["SYNTHETIC_HOST"]
import pipeline
raise SystemExit(pipeline.main(sys.argv[1:]))
"""


@pytest.fixture
def real_install(tmp_path):
    install = Install(tmp_path / "install")
    (install.root / "driver.py").write_text(_DRIVER, encoding="utf-8")
    from unittest.mock import patch
    import os
    with patch.dict(os.environ, {"ARTHA_AGE_KEY": "AGE-SECRET-KEY-SYNTHETIC"}):
        yield install


def _item(identity: str, ref: str, status: str = "open") -> str:
    return (f"- id: {identity}\n  description: Synthetic commitment\n"
            f"  priority: P1\n  status: {status}\n  deadline: 2030-01-01\n"
            f"  source_ref: {ref}\n")


def _write(install, run, target, text, revision=None):
    return install.call("first", ["write", "--run-id", run["run_id"], "--target", target,
                                  *(["--expected-revision", revision] if revision is not None else [])],
                        stdin=text)


def test_real_command_refuses_plain_encrypted_domain_and_case_variant_work(real_install):
    install = real_install
    run = _ready(install)
    target = install.root / "state" / "finance.md"
    target.write_text("synthetic original", encoding="utf-8")
    for name in ("state/finance.md", "state/FINANCE.md", "state/Work/private.md",
                 "state/x/WORK/private.md"):
        code, data = _write(install, run, name, "new")
        assert code != 0 and data["outcome"] == "refused", data
        assert name not in install.checkpoint("first")["writes"]
    result = install.command("first", ["write", "--run-id", run["run_id"], "--target", "STATE/goals.md"],
                             stdin="new")
    assert result.returncode == 2
    assert target.read_text(encoding="utf-8") == "synthetic original"
    assert not (install.root / "state" / "Work").exists()
    _finish(install, run)


def test_real_command_checks_baseline_when_open_items_recreated(real_install):
    install = real_install
    path = install.root / "state" / "open_items.md"
    original = _items() + _item("OI-002", "Gmail:Message-A", "closed")
    path.write_text(original, encoding="utf-8")
    run = _ready(install)
    path.unlink()
    recreated = _items() + _item("OI-003", "gmail:Message-A")
    code, data = _write(install, run, "state/open_items.md", recreated)
    assert code != 0 and data["outcome"] == "refused", data
    assert "already existed" in data["reason"]
    assert "state/open_items.md" not in install.checkpoint("first")["writes"]
    assert not path.exists()
    fresh = _items() + _item("OI-004", "gmail:Message-B")
    code, data = _write(install, run, "state/open_items.md", fresh)
    assert code == 0 and data["outcome"] == "saved", data
    assert path.read_text(encoding="utf-8") == fresh
    _finish(install, run)


def test_real_command_refuses_recreated_open_items_after_other_writer(real_install):
    install = real_install
    path = install.root / "state" / "open_items.md"
    path.write_text(_items() + _item("OI-002", "gmail:old", "closed"), encoding="utf-8")
    run = _ready(install)
    path.unlink()
    path.write_text(_items(), encoding="utf-8")
    code, data = _write(install, run, "state/open_items.md",
                        _items() + _item("OI-003", "GMAIL:old"))
    assert code != 0 and data["outcome"] == "refused", data
    assert "already existed" in data["reason"]
    assert "state/open_items.md" not in install.checkpoint("first")["writes"]


def test_shared_parser_counts_and_checks_closed_with_case_and_field_order(tmp_path):
    from lib.state_writer import StateWriteConflict, _connector_item_refs, check_open_item_changes

    old = ("## Active\n- source_ref: 'Gmail:Message#A' # note\n  status: 'CLOSED'\n"
           "  id: OI-001\n## Other\n- source_ref: gmail:Message#A\n")
    counts, ids = _connector_item_refs(old)
    assert counts == {"gmail:Message#A": 2}
    assert ids == {"gmail:Message#A": "OI-001"}
    with pytest.raises(StateWriteConflict, match="cannot reopen"):
        check_open_item_changes(tmp_path / "open_items.md", old,
                                old.replace("- source_ref: gmail:Message#A\n",
                                            "- status: open\n  id: OI-002\n  source_ref: GMAIL:Message#A\n"),
                                {})
    with pytest.raises(StateWriteConflict, match="cannot reopen"):
        check_open_item_changes(tmp_path / "open_items.md", old,
                                "- status: open\n  id: OI-001\n  source_ref: GMAIL:Message#A\n", {})
    check_open_item_changes(tmp_path / "open_items.md", old,
                            old + "- id: OI-003\n  source_ref: Gmail:message#a\n", {})
    with pytest.raises(StateWriteConflict, match="already existed"):
        check_open_item_changes(tmp_path / "open_items.md", "",
                                "- id: OI-003\n  source_ref: gmail:Message#A\n",
                                {"GMAIL:Message#A": 1})
