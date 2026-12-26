"""Cross-host handoff rehearsal. All subprocesses use synthetic checkout views."""
from __future__ import annotations

import hashlib
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path


_SOURCE = Path(__file__).resolve().parents[2]
_DRIVER = r"""
import json, os, runpy, socket, sys
from pathlib import Path
root = Path(sys.argv[1])
host = sys.argv[2]
kind = sys.argv[3]
args = sys.argv[4:]
socket.gethostname = lambda: host
sys.path.insert(0, str(root / 'scripts'))
sys.argv = [str(root / 'scripts' / (kind + '.py')), *args]
if kind == 'handoff' and args and args[0] == 'seal':
    import handoff
    handoff.require_owner_terminal = lambda command: True
    raise SystemExit(handoff.main())
if kind == 'goals_writer':
    import goals_writer
    import lib.state_snapshot as snapshots
    def synthetic_snapshot(domain, content, **kwargs):
        target = Path(os.environ['ARTHA_LOCAL_DIR']) / 'state-snapshots' / (domain + '.txt')
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content, encoding='utf-8')
        return target
    snapshots.snapshot = synthetic_snapshot
    raise SystemExit(goals_writer.main())
if kind == 'write_refusals':
    import write_refusals
    write_refusals.require_owner_terminal = lambda command: True
    raise SystemExit(write_refusals.main())
if kind == 'preflight':
    import preflight
    preflight.main()
    raise SystemExit()
if kind == 'handoff':
    import handoff
    raise SystemExit(handoff.main())
if kind == 'fixtures':
    import checkpoint
    from lib.connector_coverage import CoverageStore
    from lib.credentials import CredentialStore
    from lib import auth
    from lib import credentials
    from lib.local_paths import local_dir
    local = local_dir()
    name = args[0]
    if name == 'init':
        (local / 'connector_coverage.json').write_text('{"connectors": {}}\n', encoding='utf-8')
    elif name == 'posix':
        import handoff
        from types import SimpleNamespace
        opened = []
        def directory_open(path, flags):
            opened.append((str(path), flags))
            return os.open(path / 'directory-fsync-synthetic', os.O_CREAT | os.O_RDWR, 0o600)
        handoff.os = SimpleNamespace(name='posix', fdopen=os.fdopen, fsync=os.fsync,
            replace=os.replace, unlink=os.unlink, open=directory_open, close=os.close,
            O_RDONLY=os.O_RDONLY)
        target = local / 'posix' / 'marker.json'
        target.parent.mkdir(parents=True, exist_ok=True)
        handoff._atomic_json(target, {'synthetic': True})
        assert opened == [(str(target.parent), os.O_RDONLY)]
        print(json.dumps({'directory_fsync': True}))
    elif name == 'session-checkpoint':
        checkpoint.write_checkpoint(root, 2, phase='synthetic')
        print(json.dumps(checkpoint.read_checkpoint(root)))
    elif name == 'checkpoint':
        p = checkpoint.begin_pipeline_progress(run_id=args[1], policy_revision='synthetic',
            plan_revision='synthetic', upper_utc='2026-01-01T00:00:00Z',
            archive_date='2026-01-01', timezone_name='UTC')
        store = CoverageStore()
        assert store.publish_current_run_id(args[1], 1)
        assert store.current_run_claim() == (args[1], 1)
        print(json.dumps({'record': p, 'paths': [str(x.relative_to(local)) for x in
            (store.run_record_path(), store.expected_run_record_path(), store.pending_run_record_path())]}))
    elif name == 'checkpoint-read':
        record = checkpoint.read_pipeline_progress()
        print(json.dumps(record))
    elif name == 'cancel':
        record = checkpoint.read_pipeline_progress()
        assert record is not None
        result = checkpoint.cancel_pipeline_progress(expected_run_id=record['run_id'],
            expected_attempt=record['attempt'], expected_generation=record['generation'],
            reason='synthetic cancellation')
        store = CoverageStore()
        assert store.current_run_claim() is None
        assert checkpoint.coverage_claim_is_cancelled(local / 'pipeline-checkpoint.json',
            record['run_id'], record['attempt'])
        print(json.dumps(result))
    elif name == 'keyring':
        class Backend:
            def _path(self, service, account):
                return local / 'keyring' / (service + '--' + account)
            def get_password(self, service, account):
                try: return self._path(service, account).read_text(encoding='utf-8')
                except FileNotFoundError: return None
            def set_password(self, service, account, value):
                target = self._path(service, account)
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_text(value, encoding='utf-8')
            def delete_password(self, service, account):
                self._path(service, account).unlink(missing_ok=True)
        backend = Backend()
        credentials.system_keyring = lambda: backend
        store = CredentialStore(local=local)
        service = auth.resolve_google_token_service('gmail-oauth-token.json')
        if args[1] == 'write':
            store.write(service, {'access_token': host, 'refresh_token': host})
        print(json.dumps(store.read(service)))
    elif name == 'archive':
        from lib import briefing_archive as archive
        archive._BRIEFINGS_DIR = root / 'briefings'
        archive._DRAFT_PATH = root / 'tmp' / 'briefing_draft.md'
        archive._run_injection_check = lambda text: False
        archive._run_pii_warning = lambda text, source: None
        result = archive.save('Synthetic briefing.', source='interactive_cli',
            session_id=args[1], archive_date='2026-01-01')
        print(json.dumps(result))
    else:
        raise ValueError(name)
"""


def _copy_code(source: Path, target: Path) -> None:
    shutil.copytree(source / "scripts", target / "scripts", ignore=shutil.ignore_patterns("__pycache__"))
    (target / "config").mkdir(parents=True)
    for name in ("light_mode.yaml", "state_registry.yaml"):
        shutil.copy2(source / "config" / name, target / "config" / name)
    (target / "config" / "catchup_core.yaml").write_text("cutover: false\n", encoding="utf-8")
    (target / "config" / "user_profile.yaml").write_text("{}\n", encoding="utf-8")
    for name in ("state", "briefings", "tmp"):
        (target / name).mkdir(exist_ok=True)


def _sync(source: Path, destination: Path, *, manifest: bool = True) -> None:
    target = destination / "state"
    target.mkdir(parents=True, exist_ok=True)
    for entry in (source / "state").iterdir():
        if entry.is_file() and (manifest or entry.name != ".handoff.json"):
            shutil.copy2(entry, target / entry.name)


def _cli(root: Path, host: str, local: Path, kind: str, *args: str) -> subprocess.CompletedProcess:
    env = dict(os.environ)
    env.update({
        "HOME": str(local.parent), "USERPROFILE": str(local.parent),
        "ARTHA_LOCAL_DIR": str(local), "ARTHA_NO_REEXEC": "1",
        "PYTHONIOENCODING": "utf-8",
    })
    return subprocess.run(
        [sys.executable, "-B", "-c", _DRIVER, str(root), host, kind, *args],
        cwd=root, env=env, capture_output=True, text=True, encoding="utf-8", timeout=60,
    )


def _ok(result: subprocess.CompletedProcess) -> str:
    assert result.returncode == 0, (result.stdout, result.stderr)
    return result.stdout.strip()


def _refused(result: subprocess.CompletedProcess) -> str:
    assert result.returncode != 0, (result.stdout, result.stderr)
    return result.stderr.strip()


def _payload(root: Path) -> dict:
    return json.loads((root / "state" / ".handoff.json").read_text(encoding="utf-8"))


def _write(root: Path, host: str, local: Path, action: str) -> subprocess.CompletedProcess:
    return _cli(root, host, local, "goals_writer", "--update", "G-001", "--next-action", action)


def _clear(root: Path, host: str, local: Path) -> None:
    _ok(_cli(root, host, local, "write_refusals", "clear"))


def _preflight(root: Path, host: str, local: Path) -> dict:
    raw = _ok(_cli(root, host, local, "preflight", "--handoff-check", "--read-only", "--json"))
    return next(check for check in json.loads(raw)["checks"] if check["name"] == "Light-mode handoff")


def test_handoff_rehearsal(tmp_path):
    shared = tmp_path / "OneDrive"
    a = tmp_path / "host-a" / "Artha"
    b = tmp_path / "host-b" / "Artha"
    local_a = tmp_path / "host-a" / ".artha-local"
    local_b = tmp_path / "host-b" / ".artha-local"
    for path in (shared, a, b):
        _copy_code(_SOURCE, path)
    _ok(_cli(a, "HOST-A", local_a, "fixtures", "init"))
    _ok(_cli(b, "HOST-B", local_b, "fixtures", "init"))
    goal = "---\nschema_version: 1\ndomain: goals\nlast_updated: '2026-01-01'\ngoals:\n  - id: G-001\n    title: Synthetic\n    type: outcome\n    category: learning\n    status: active\nsprints: []\n---\nSynthetic.\n"
    (a / "state" / "goals.md").write_text(goal, encoding="utf-8")
    _sync(a, shared)
    _sync(shared, b)
    assert _ok(_write(a, "HOST-A", local_a, "initial")).startswith("updated")
    assert _payload(a)["host"] == "HOST-A" and _payload(a)["seal_origin"] == "automatic"
    assert _ok(_cli(a, "HOST-A", local_a, "handoff", "seal", "--owner-confirmed")).startswith("sealed:")
    assert _payload(a)["seal_origin"] == "owner_terminal"
    assert _payload(a)["host"] == "HOST-A"
    assert _ok(_cli(a, "HOST-A", local_a, "handoff", "verify")).startswith("verified:")
    assert _ok(_write(a, "HOST-A", local_a, "initial")).startswith("updated")
    assert _ok(_cli(a, "HOST-A", local_a, "handoff", "seal", "--owner-confirmed")).startswith("sealed:")
    _sync(a, shared)
    _sync(shared, b)
    assert _ok(_write(a, "HOST-A", local_a, "A-before-sync")).startswith("updated")
    # The changed State File arrives before the manifest; B must not accept it as A's seal.
    _sync(a, shared, manifest=False)
    _sync(shared, b, manifest=False)
    assert "differs" in _refused(_cli(b, "HOST-B", local_b, "handoff", "verify"))
    conflict = b / "state" / "goals-HOST-B-SYNTH.md"
    conflict.write_text("synthetic conflict", encoding="utf-8")
    assert _write(b, "HOST-B", local_b, "B-before-sync").returncode == 2
    assert "A-before-sync" in (b / "state" / "goals.md").read_text(encoding="utf-8")
    conflict.unlink()
    _clear(b, "HOST-B", local_b)
    assert _ok(_cli(a, "HOST-A", local_a, "handoff", "seal", "--owner-confirmed")).startswith("sealed:")
    _sync(a, shared)
    _sync(shared, b)
    assert _payload(a)["host"] == "HOST-A"
    assert _ok(_write(b, "HOST-B", local_b, "B-auto-takeover")).startswith("updated")
    assert _payload(b)["host"] == "HOST-B" and _payload(b)["seal_origin"] == "automatic"
    assert _ok(_cli(b, "HOST-B", local_b, "handoff", "verify")).startswith("verified:")
    assert _preflight(b, "HOST-B", local_b)["status"] == "verified"
    assert _payload(b)["host"] == "HOST-B"
    assert _payload(a)["host"] == "HOST-A"
    assert _preflight(a, "HOST-A", local_a)["status"] == "verified"
    assert _ok(_write(a, "HOST-A", local_a, "A-before-sync")).startswith("updated")
    _sync(b, shared)
    _sync(shared, a)
    assert _preflight(a, "HOST-A", local_a)["status"] == "unverified"
    assert _write(a, "HOST-A", local_a, "A-after-takeover").returncode == 2
    refusal = _cli(a, "HOST-A", local_a, "write_refusals", "list")
    assert "takeover" in refusal.stdout and "HOST-B" in refusal.stdout
    _clear(a, "HOST-A", local_a)
    assert _ok(_write(b, "HOST-B", local_b, "B-after-sync")).startswith("updated")
    assert _ok(_cli(b, "HOST-B", local_b, "handoff", "seal", "--owner-confirmed")).startswith("sealed:")
    _sync(b, shared)
    _sync(shared, a)
    assert "takeover" in _refused(_cli(a, "HOST-A", local_a, "handoff", "verify"))
    assert _ok(_cli(a, "HOST-A", local_a, "handoff", "seal", "--owner-confirmed")).startswith("sealed:")
    assert _ok(_cli(a, "HOST-A", local_a, "handoff", "verify")).startswith("verified:")
    assert _preflight(a, "HOST-A", local_a)["status"] == "verified"
    assert _ok(_write(a, "HOST-A", local_a, "A-after-return")).startswith("updated")
    assert _ok(_cli(a, "HOST-A", local_a, "handoff", "seal", "--owner-confirmed")).startswith("sealed:")

    # A separate fresh manifest is a foreign generation: B must not adopt it with an existing acceptance.
    foreign = _payload(a)
    foreign["schema_version"] = 2
    (b / "state" / ".handoff.json").write_text(json.dumps(foreign), encoding="utf-8")
    assert "unknown future format" in _refused(_cli(b, "HOST-B", local_b, "handoff", "verify"))
    assert _write(b, "HOST-B", local_b, "foreign-write").returncode == 2
    assert _payload(b) == foreign
    _clear(b, "HOST-B", local_b)
    _sync(a, shared)
    _sync(shared, b)
    pending = _payload(b)
    pending["host"] = "FOREIGN-HOST"
    pending["pending_run"] = "foreign-run"
    (b / "state" / ".handoff.json").write_text(json.dumps(pending), encoding="utf-8")
    assert "pending managed publication" in _refused(_cli(b, "HOST-B", local_b, "handoff", "verify"))
    assert "pending managed publication" in _cli(b, "HOST-B", local_b, "handoff", "auto-seal").stderr
    assert _payload(b) == pending
    _sync(a, shared)
    _sync(shared, b)
    conflict = b / "state" / "goals-DESKTOP-SYNTH.md"
    conflict.write_text("synthetic conflict", encoding="utf-8")
    assert "conflict" in _refused(_cli(b, "HOST-B", local_b, "handoff", "verify")).lower()
    assert _write(b, "HOST-B", local_b, "conflict-write").returncode == 2
    conflict.unlink()
    _clear(b, "HOST-B", local_b)
    assert _ok(_cli(b, "HOST-B", local_b, "handoff", "auto-seal")) == ""
    assert _ok(_cli(b, "HOST-B", local_b, "handoff", "seal", "--owner-confirmed")).startswith("sealed:")
    assert _payload(b)["host"] == "HOST-B"
    _sync(b, shared)
    _sync(shared, a)

    # Today's checkpoint and Coverage claim markers stay in distinct machine-local installations.
    record = json.loads(_ok(_cli(a, "HOST-A", local_a, "fixtures", "checkpoint", "run-A")))
    assert record["record"]["schema_version"] == 1
    assert record["paths"] == ["coverage-current-run.json", "coverage-expected-run.json", "coverage-pending-run.json"]
    assert json.loads(_ok(_cli(b, "HOST-B", local_b, "fixtures", "checkpoint-read"))) is None
    assert not (a / "state" / "pipeline-checkpoint.json").exists()
    assert not (shared / "state" / "pipeline-checkpoint.json").exists()
    terminal = json.loads(_ok(_cli(a, "HOST-A", local_a, "fixtures", "cancel")))
    assert terminal["cancellation"]["effects_verified"] is True
    assert (local_a / "pipeline-history" / "run-A-1.json").is_file()
    assert not (local_b / "pipeline-history" / "run-A-1.json").exists()
    assert not (local_a / "coverage-current-run.json").exists()
    assert json.loads(_ok(_cli(a, "HOST-A", local_a, "fixtures", "session-checkpoint")))["last_step"] == 2
    assert (local_a / "session-checkpoint.json").is_file()
    assert not (local_b / "session-checkpoint.json").exists()
    assert not (a / "tmp" / ".checkpoint.json").exists()
    assert json.loads(_ok(_cli(a, "HOST-A", local_a, "fixtures", "posix")))["directory_fsync"]

    archive = json.loads(_ok(_cli(a, "HOST-A", local_a, "fixtures", "archive", "archive-A")))
    assert archive["status"] == "ok"
    assert (a / "briefings" / "2026-01-01.md").is_file()
    archived = (a / "briefings" / "2026-01-01.md").read_text(encoding="utf-8")
    assert "session_id: archive-A" in archived and "body_sha256:" in archived and "body_bytes:" in archived
    assert not (b / "briefings" / "2026-01-01.md").exists()
    assert not (local_a / "briefings" / "2026-01-01.md").exists()
    shutil.copy2(a / "briefings" / "2026-01-01.md", shared / "briefings" / "2026-01-01.md")
    shutil.copy2(shared / "briefings" / "2026-01-01.md", b / "briefings" / "2026-01-01.md")
    assert json.loads(_ok(_cli(b, "HOST-B", local_b, "fixtures", "archive", "archive-A")))["status"] == "skipped"

    token = json.loads(_ok(_cli(a, "HOST-A", local_a, "fixtures", "keyring", "write")))
    assert token == {"access_token": "HOST-A", "refresh_token": "HOST-A"}
    assert json.loads(_ok(_cli(b, "HOST-B", local_b, "fixtures", "keyring", "read"))) is None
    assert (local_a / "keyring").is_dir() and not (local_b / "keyring").exists()
    assert not (shared / "state" / "keyring").exists()

    # A writer without recorded acceptance automatically takes over a matching host-bound seal.
    identity = hashlib.sha256(str(b.resolve()).encode("utf-8")).hexdigest()[:16]
    acceptance = local_b / "light-handoff" / f"{identity}.json"
    acceptance.unlink()
    direct = _write(b, "HOST-B", local_b, "B-direct-takeover")
    assert _ok(direct).startswith("updated")
    _sync(b, shared)
    _sync(shared, a)

    # The handoff revision must distinguish the active laptop; matching bytes alone cannot.
    assert _payload(a)["host"] == "HOST-B"
    assert _payload(b)["host"] == "HOST-B"
    assert _payload(a) == _payload(b)
