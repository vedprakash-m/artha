"""Shared fixtures for unit tests."""
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

# Ensure scripts/ is importable (tests/conftest.py handles this globally, but
# be explicit here so this file works if loaded in isolation).
_SCRIPTS = Path(__file__).resolve().parent.parent.parent / "scripts"
if str(_SCRIPTS) not in sys.path:
    sys.path.insert(0, str(_SCRIPTS))

from unit_helpers import mock_backup_env as mock_backup_env  # noqa: E402


@pytest.fixture(scope="module")
def fixture_root(tmp_path_factory):
    root = tmp_path_factory.mktemp("s1-root")
    repository = Path(__file__).resolve().parents[2]
    shutil.copytree(repository / "scripts", root / "scripts", ignore=shutil.ignore_patterns("__pycache__"))
    for name in ("state", "tmp", "config", "home", "localapp"):
        (root / name).mkdir()
    for name in ("domain_registry.yaml", "sla.yaml"):
        shutil.copy2(repository / "config" / name, root / "config" / name)
    (root / "state" / "open_items.md").write_text(
        "- id: OI-001\n  status: open\n  priority: P0\n  description: Synthetic\n"
    )
    (root / "state" / "goals.md").write_text("---\nstatus: green\n---\nSynthetic\n")
    return root


@pytest.fixture
def s1_run():
    def run(root, tmp_path, script, args=(), *, audit=True, fake_age=False):
        home = tmp_path / "home"
        app = tmp_path / "localapp"
        home.mkdir(exist_ok=True)
        app.mkdir(exist_ok=True)
        log = tmp_path / "effects.log"
        launcher = tmp_path / "launcher.py"
        launcher.write_text("""
import os, runpy, sys, keyring
from pathlib import Path
script, log, *args = sys.argv[1:]
sys.path.insert(0, str(Path(script).parents[1] if Path(script).parent.name in {'catchup_core', 'lib'} else Path(script).parent))
keyring.get_password = lambda *_: None
fd = os.open(log, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
write_flags = os.O_WRONLY | os.O_RDWR | os.O_APPEND | os.O_CREAT | os.O_EXCL | os.O_TRUNC
tmpfile_flag = getattr(os, 'O_TMPFILE', 0)
def audit(event, data):
    if event == 'open':
        if str(data[0]).lower() in ('nul', '/dev/null'): return
        mode, flags = data[1:3]
        writes = isinstance(flags, int) and (
            flags & write_flags or tmpfile_flag and flags & tmpfile_flag == tmpfile_flag
        )
        if not (mode and any(x in mode for x in 'wax+') or writes):
            return
    elif event == 'sqlite3.connect':
        if data and isinstance(data[0], str) and 'mode=ro' in data[0]: return
    elif event == 'subprocess.Popen' and data:
        command = data[1] if isinstance(data[1], str) else ' '.join(data[1])
        if isinstance(data[1], str):
            for suffix, names in ((' --version', {'age','age.exe'}), (' -y', {'age-keygen','age-keygen.exe'})):
                if command.endswith(suffix) and Path(command[:-len(suffix)].strip('"')).name.lower() in names:
                    return
        if isinstance(data[1], (list, tuple)) and len(data[1]) == 2:
            executable = Path(data[1][0]).name.lower()
            if (executable in {'age','age.exe'} and data[1][1] == '--version'
                or executable in {'age-keygen','age-keygen.exe'} and data[1][1] == '-y'):
                return
        if command.startswith('git -C ') and ' log ' in command: return
        if command.endswith('cmd.exe /c "ver"') or command == 'cmd /c ver': return
    elif event not in {'os.mkdir','os.remove','os.rmdir','os.rename','os.link','os.symlink',
                       'os.chmod','os.truncate','os.utime','socket.__new__','socket.connect',
                       'socket.getaddrinfo','subprocess.Popen','sqlite3.connect'}:
        return
    detail = repr(data[0]) if event == 'open' else repr(data[1]) if event == 'subprocess.Popen' else ''
    os.write(fd, (event + ' ' + detail + '\\n').encode())
    raise RuntimeError('PASSIVE EFFECT ' + event)
if os.environ.get('S1_AUDIT') == '1': sys.addaudithook(audit)
if os.environ.get('S1_FAKE_AGE') == '1':
    import foundation
    from catchup_core import vault
    foundation.get_public_key = lambda: 'age1synthetic'
    foundation.get_private_key = lambda: 'synthetic-key'
    foundation._find_age_bin = lambda: 'synthetic-age'
    def fake_age(command, **kwargs):
        assert command[0] == 'synthetic-age'
        return type('Result', (), {'returncode': 0, 'stdout': b'---\\nstatus: green\\n---\\nSynthetic excerpt\\n'})()
    vault.subprocess.run = fake_age
sys.argv = [script, *args]
runpy.run_path(script, run_name='__main__')
""")
        env = {**os.environ, "HOME": str(home), "USERPROFILE": str(home), "LOCALAPPDATA": str(app),
               "ARTHA_LOCAL_DIR": str(tmp_path / "local"), "ARTHA_LOCAL_DB": str(tmp_path / "queue.db"),
               "ARTHA_STATE_BACKUP_DIR": str(tmp_path / "backups"), "ARTHA_NO_REEXEC": "1",
               "PYTHONPYCACHEPREFIX": str(tmp_path / "cold-cache"), "S1_AUDIT": "1" if audit else "0",
               "S1_FAKE_AGE": "1" if fake_age else "0", "PYTHONUTF8": "1"}
        result = subprocess.run([sys.executable, str(launcher), str(root / "scripts" / script), str(log), *args],
                                cwd=root, env=env, capture_output=True, text=True, encoding="utf-8", timeout=30)
        return result, log.read_text().splitlines() if log.exists() else []
    return run


@pytest.fixture
def keyring_backend_guard():
    import keyring.core
    from catchup_core import crypto

    previous_keyring = keyring.core._keyring_backend
    previous_action = crypto._action_keyring
    try:
        yield previous_keyring
    finally:
        keyring.core._keyring_backend = previous_keyring
        crypto._action_keyring = previous_action


@pytest.fixture
def msgraph_health_registry(tmp_path, monkeypatch):
    from preflight import oauth_checks

    config = tmp_path / "config"
    config.mkdir()
    registry = config / "connectors.yaml"
    registry.write_text(json.dumps({"connectors": {
        "outlook_email_personal": {
            "enabled": True, "ownership": "personal", "operation": "fetch",
            "auth": {"token_file": ".tokens/msgraph-token.json"},
            "fetch": {"handler": "connectors.msgraph_email"},
            "health_check": {"handler": "connectors.msgraph_email"},
        },
        "gmail": {
            "enabled": True, "ownership": "personal", "operation": "fetch",
            "auth": {"token_file": ".tokens/gmail-token.json"},
            "fetch": {"handler": "connectors.google_email"},
            "health_check": {"handler": "connectors.google_email", "non_refreshing_auth": True},
        },
    }}), encoding="utf-8")
    monkeypatch.setattr(oauth_checks, "ARTHA_DIR", str(tmp_path))
    return "outlook_email_personal"


@pytest.fixture
def admitted_personal_scope(monkeypatch):
    """Exercise downstream Ledger behavior with synthetic test-only admission."""
    from catchup_core.ledger import Ledger

    for method in (
        "require_personal_connector_admission",
        "require_personal_signal_admission",
        "require_personal_fact_admission",
        "require_personal_calendar_admission",
    ):
        monkeypatch.setattr(Ledger, method, lambda self: None)

    upsert_signal = Ledger.upsert_signal

    def upsert_reviewed_signal(self, signal):
        signal_id, created = upsert_signal(self, signal)
        row = self.signal_row(signal_id)
        if not self._has_personal_binding(
            "signal", signal_id, row["upstream_version"], row["connector"],
            row["account_scope"], row["content_hmac"],
        ):
            with self.transaction() as db:
                self._record_personal_binding(
                    db, "signal", signal_id, row["upstream_version"], row["connector"],
                    row["account_scope"], row["content_hmac"], provenance="source_review")
        return signal_id, created

    monkeypatch.setattr(Ledger, "upsert_signal", upsert_reviewed_signal)


@pytest.fixture
def work(tmp_path, monkeypatch):
    """Shared synthetic Work publication fixture (extracted from test_work_publication.py)."""
    from _work_synthetic import install_synthetic_work_creation
    from catchup_core.work_privacy import for_installation
    from lib import work_publication as wp
    from unit_helpers import WORK_IDENTITY, WorkBackend

    install_synthetic_work_creation(monkeypatch)
    local = tmp_path / "local"
    monkeypatch.setenv("ARTHA_LOCAL_DIR", str(local))
    repo = tmp_path / "repo"
    state = repo / "state/work"
    state.mkdir(parents=True)
    (local / "work").mkdir(parents=True)
    (state / "work-notes.md").write_bytes(b"synthetic notes\n")
    backend = WorkBackend()
    make = lambda: for_installation(repo, local, backend=backend, native_identity=lambda: dict(WORK_IDENTITY))
    previous = wp.set_protocol_factory(make)
    yield {"repo": repo, "local": local, "state": state, "make": make, "backend": backend}
    wp.set_protocol_factory(previous)

