"""Credential records never use synced plaintext or accept an unverified keyring write."""

import json

import pytest

from lib import credentials


class MemoryKeyring:
    def __init__(self):
        self.values = {}
        self.events = []

    def get_password(self, service, account):
        return self.values.get((service, account))

    def set_password(self, service, account, value):
        self.events.append(('set', service, account))
        self.values[service, account] = value

    def delete_password(self, service, account):
        self.events.append(('delete', service, account))
        self.values.pop((service, account), None)


@pytest.fixture
def store(tmp_path):
    backend = MemoryKeyring()
    return credentials.CredentialStore(backend=backend, local=tmp_path / 'local'), backend


def test_large_token_roundtrip_uses_only_bounded_keyring_values(store, tmp_path):
    vault, backend = store
    record = {'refresh_token': 'synthetic-' + 'z' * 12000, 'access_token': 'synthetic-access'}
    assert vault.read('google.personal') is None
    vault.write('google.personal', record)
    assert vault.read('google.personal') == record
    assert all(len(value.encode('utf-16-le')) <= 2400 for value in backend.values.values())
    assert all(b'synthetic' not in p.read_bytes() for p in tmp_path.rglob('*') if p.is_file())


def test_credential_updates_and_revocation_cannot_fall_back_to_old_chunks(store):
    vault, backend = store
    vault.write('msgraph.personal', {'access_token': 'old-synthetic'})
    vault.write('msgraph.personal', {'access_token': 'new-synthetic'})
    assert vault.read('msgraph.personal') == {'access_token': 'new-synthetic'}
    vault.delete('msgraph.personal')
    assert vault.read('msgraph.personal') is None
    vault.delete('msgraph.personal')


def test_failed_chunk_write_does_not_replace_acknowledged_token(store, monkeypatch):
    vault, backend = store
    vault.write('google.personal', {'token': 'before-synthetic'})
    original = backend.set_password
    def fail(service, account, value):
        if '.chunk.' in account:
            raise OSError('synthetic store failure')
        original(service, account, value)
    monkeypatch.setattr(backend, 'set_password', fail)
    with pytest.raises(credentials.CredentialError):
        vault.write('google.personal', {'token': 'after-synthetic'})
    assert vault.read('google.personal') == {'token': 'before-synthetic'}


def test_unverified_keyring_persistence_fails_closed(store, monkeypatch):
    vault, backend = store
    monkeypatch.setattr(backend, 'set_password', lambda *args: None)
    with pytest.raises(credentials.CredentialError, match='persist'):
        vault.write('google.personal', {'token': 'synthetic'})
    assert vault.read('google.personal') is None


@pytest.mark.parametrize('bad', ['not-json', '{}', '{"chunks":0}', '{"schema":"unknown"}'])
def test_corrupt_head_never_falls_back_to_files_or_old_tokens(store, bad):
    vault, backend = store
    backend.values[credentials.SERVICE, 'google.personal'] = bad
    with pytest.raises(credentials.CredentialError):
        vault.read('google.personal')


def test_missing_or_changed_chunk_is_unverifiable(store):
    vault, backend = store
    vault.write('google.personal', {'token': 'synthetic'})
    chunk = next(key for key in backend.values if '.chunk.' in key[1])
    backend.values[chunk] = 'changed'
    with pytest.raises(credentials.CredentialError):
        vault.read('google.personal')
    del backend.values[chunk]
    with pytest.raises(credentials.CredentialError):
        vault.read('google.personal')


@pytest.mark.parametrize('name', ['../token', 'token\nsecret', '', 'x' * 100])
def test_credential_names_are_bounded(store, name):
    vault, _ = store
    with pytest.raises(credentials.CredentialError):
        vault.write(name, {'token': 'synthetic'})


def test_payload_shape_size_and_secret_safe_errors(store, monkeypatch):
    vault, backend = store
    for payload in ([], {'token': 'x' * 100000}):
        with pytest.raises(credentials.CredentialError):
            vault.write('google.personal', payload)
    monkeypatch.setattr(backend, 'get_password', lambda *args: (_ for _ in ()).throw(OSError('sensitive-error-text')))
    with pytest.raises(credentials.CredentialError) as error:
        vault.read('google.personal')
    assert 'sensitive-error-text' not in str(error.value)


def test_revocation_survives_cleanup_failure_and_replays(store, monkeypatch):
    vault, backend = store
    vault.write('google.personal', {'token': 'synthetic-old'})
    vault.write('google.personal', {'token': 'synthetic-current'})
    delete = backend.delete_password
    monkeypatch.setattr(backend, 'delete_password', lambda *args: (_ for _ in ()).throw(OSError('offline')))
    with pytest.raises(credentials.CredentialError, match='cleanup'):
        vault.delete('google.personal')
    assert vault.read('google.personal') is None
    monkeypatch.setattr(backend, 'delete_password', delete)
    vault.delete('google.personal')
    assert vault.read('google.personal') is None
    assert not any('.chunk.' in account for _, account in backend.values)


def test_writer_cleans_previous_generation_before_retaining_another(store):
    vault, backend = store
    for index in range(5):
        vault.write('google.personal', {'token': 'synthetic-' + str(index)})
    assert len([account for _, account in backend.values if '.chunk.' in account]) == 2


def test_work_credentials_use_a_distinct_os_service(store):
    vault, backend = store
    vault.write('msgraph.work', {'token': 'synthetic-work'})
    assert all(service == credentials.WORK_SERVICE for service, _ in backend.values)
    assert vault.read('msgraph.personal') is None


def test_pending_partial_generation_is_cleaned_on_retry(store, monkeypatch):
    vault, backend = store
    vault.write('google.personal', {'token': 'synthetic-before'})
    original = backend.set_password
    fired = []
    def fail_once(service, account, value):
        if '.chunk.' in account and not fired:
            fired.append(True)
            raise OSError('interrupted')
        original(service, account, value)
    monkeypatch.setattr(backend, 'set_password', fail_once)
    with pytest.raises(credentials.CredentialError):
        vault.write('google.personal', {'token': 'synthetic-after'})
    assert vault.read('google.personal') == {'token': 'synthetic-before'}
    vault.write('google.personal', {'token': 'synthetic-after'})
    assert vault.read('google.personal') == {'token': 'synthetic-after'}
    assert not any(account.endswith('.pending') for _, account in backend.values)


def test_default_backend_refuses_null_or_plaintext_fallback(tmp_path, monkeypatch, keyring_backend_guard):
    import keyring
    monkeypatch.setattr(keyring, 'get_keyring', lambda: MemoryKeyring())
    with pytest.raises(credentials.CredentialError, match='OS credential-store'):
        credentials.CredentialStore(local=tmp_path)
    class FakeOSBackend(MemoryKeyring):
        pass
    FakeOSBackend.__module__ = 'keyring.backends.macOS'
    backend = FakeOSBackend()
    monkeypatch.setattr(keyring, 'get_keyring', lambda: backend)
    assert credentials.CredentialStore(local=tmp_path).read('google.personal') is None


def test_default_posix_credential_publication_repairs_existing_local_directory(tmp_path, monkeypatch):
    import os

    home = tmp_path / 'home'
    home.mkdir()
    local = home / '.artha-local'
    local.mkdir(mode=0o700)
    monkeypatch.setattr(credentials.Path, 'home', lambda: home)
    if os.name != 'nt':
        local.chmod(0o755)
    calls = []
    validate = credentials._credential_local_directory

    def observe(path, *, repair):
        calls.append((path, repair))
        if os.name != 'nt':
            return validate(path, repair=repair)

    monkeypatch.setattr(credentials, '_credential_local_directory', observe)
    monkeypatch.setattr(credentials.sys, 'platform', 'darwin')
    if os.name == 'nt':
        from contextlib import nullcontext
        from catchup_core import recovery_registry
        monkeypatch.setattr(credentials, 'installation_fence', lambda *_args: nullcontext())
        monkeypatch.setattr(credentials, 'session_lock', lambda *_args: nullcontext())
        monkeypatch.setattr(recovery_registry, 'mutation', lambda *_args, **_kwargs: nullcontext())
    store = credentials.CredentialStore(backend=MemoryKeyring())
    store.write('google.personal', {'token': 'synthetic'})
    assert calls == [(local, True)]
    assert store.read('google.personal') == {'token': 'synthetic'}
    if os.name != 'nt':
        assert local.stat().st_mode & 0o777 == 0o700


def test_publication_lock_preserves_value_error_from_caller(store, monkeypatch):
    from contextlib import nullcontext

    vault, _ = store
    monkeypatch.setattr(credentials, 'installation_fence', lambda *_args: nullcontext())
    monkeypatch.setattr(credentials, 'session_lock', lambda *_args: nullcontext())
    failure = ValueError('synthetic caller failure')
    with pytest.raises(ValueError, match='synthetic caller failure') as raised:
        with vault._publication_lock('google.personal'):
            raise failure
    assert raised.value is failure


def test_posix_explicit_missing_credential_root_is_left_to_native_creation(tmp_path, monkeypatch):
    monkeypatch.setattr(credentials.sys, 'platform', 'darwin')
    missing = tmp_path / 'missing'
    credentials._credential_local_directory(missing, repair=False)
    assert not missing.exists()


@pytest.mark.parametrize('fault', ['owner', 'chmod', 'permissions', 'directory', 'explicit-link'])
def test_posix_credential_local_folder_is_verified_before_locks(tmp_path, monkeypatch, fault):
    import os
    import stat
    from contextlib import nullcontext
    from pathlib import Path
    from types import SimpleNamespace
    from lib import local_paths

    home = tmp_path / 'home'
    home.mkdir()
    local = home / '.artha-local'
    local.mkdir()
    monkeypatch.setattr(credentials.Path, 'home', lambda: home)
    monkeypatch.setattr(credentials.sys, 'platform', 'darwin')
    monkeypatch.setattr(local_paths, '_validate_private_directory', lambda *_args, **_kwargs: None)
    monkeypatch.setattr(os, 'O_NOFOLLOW', 0x10000, raising=False)
    monkeypatch.setattr(os, 'O_DIRECTORY', 0x20000, raising=False)
    monkeypatch.setattr(os, 'getuid', lambda: 42, raising=False)
    opened = []
    chmod = []
    info = SimpleNamespace(st_uid=43 if fault == 'owner' else 42,
                           st_mode=(stat.S_IFREG if fault == 'directory' else stat.S_IFDIR) | 0o755)

    def open_folder(path, flags):
        opened.append((path, flags))
        return 73

    def fchmod(fd, mode):
        chmod.append((fd, mode))
        if fault == 'chmod':
            raise PermissionError('synthetic chmod failure')
        if fault != 'permissions':
            info.st_mode = stat.S_IFDIR | mode

    monkeypatch.setattr(os, 'open', open_folder)
    monkeypatch.setattr(os, 'fstat', lambda fd: info)
    monkeypatch.setattr(os, 'fchmod', fchmod, raising=False)
    monkeypatch.setattr(os, 'close', lambda fd: None)
    if fault == 'explicit-link':
        monkeypatch.setattr(Path, 'is_symlink', lambda path: path == local)
    monkeypatch.setattr(credentials, 'installation_fence', lambda *_args: nullcontext())
    monkeypatch.setattr(credentials, 'session_lock', lambda *_args: nullcontext())
    store = credentials.CredentialStore(backend=MemoryKeyring(), local=local if fault == 'explicit-link' else None)
    with pytest.raises(credentials.CredentialError, match='credential update unavailable'):
        with store._publication_lock('google.personal'):
            pytest.fail('unsafe local folder reached lock')
    assert opened == [] if fault == 'explicit-link' else opened[0][0] == local
    assert chmod == [] if fault in {'owner', 'directory', 'explicit-link'} else chmod == [(73, 0o700)]


@pytest.mark.parametrize('head', [
    {'schema': 'artha.credential.v1', 'retired': 'bad'},
    {'schema': 'artha.credential.v1', 'retired': [], 'generation': 'bad', 'chunks': 1},
    {'schema': 'artha.credential.v1', 'retired': [], 'generation': 'a' * 32, 'chunks': True},
    {'schema': 'artha.credential.v1', 'retired': [], 'generation': 'a' * 32, 'chunks': 1, 'digest': 'bad'},
])
def test_invalid_generation_envelopes_are_denied(store, head):
    import json
    vault, backend = store
    backend.values[credentials.SERVICE, 'google.personal'] = json.dumps(head)
    with pytest.raises(credentials.CredentialError):
        vault.read('google.personal')


@pytest.mark.parametrize('text', ['not JSON', '[]', '\u00f1'])
def test_invalid_authenticated_payload_is_not_a_credential_record(store, text):
    import hashlib
    import json
    vault, backend = store
    vault.write('google.personal', {'token': 'synthetic'})
    head = json.loads(backend.values[credentials.SERVICE, 'google.personal'])
    head['digest'] = hashlib.sha256(text.encode()).hexdigest()
    backend.values[credentials.SERVICE, 'google.personal'] = json.dumps(head)
    backend.values[credentials.SERVICE, vault._account('google.personal', head['generation'], 0)] = text
    with pytest.raises(credentials.CredentialError):
        vault.read('google.personal')


def test_failed_pending_cleanup_after_publication_does_not_delete_the_published_generation(store, monkeypatch):
    vault, backend = store
    remove = backend.delete_password
    failed = []
    def fail_once(service, account):
        if account.endswith('.pending') and not failed:
            failed.append(True)
            raise OSError('interrupted cleanup')
        remove(service, account)
    monkeypatch.setattr(backend, 'delete_password', fail_once)
    with pytest.raises(credentials.CredentialError):
        vault.write('google.personal', {'token': 'synthetic-current'})
    assert vault.read('google.personal') == {'token': 'synthetic-current'}
    vault.write('google.personal', {'token': 'synthetic-next'})
    assert vault.read('google.personal') == {'token': 'synthetic-next'}


def test_delete_refuses_to_claim_cleanup_when_backend_did_not_remove_chunks(store, monkeypatch):
    vault, backend = store
    vault.write('google.personal', {'token': 'synthetic'})
    monkeypatch.setattr(backend, 'delete_password', lambda *args: None)
    with pytest.raises(credentials.CredentialError, match='confirmed'):
        vault.delete('google.personal')
    assert vault.read('google.personal') is None


def test_pending_unpublished_record_is_erased_even_without_a_head(store, monkeypatch):
    vault, backend = store
    set_password = backend.set_password
    def fail_head(service, account, value):
        if account == 'google.personal':
            raise OSError('head publication failed')
        set_password(service, account, value)
    monkeypatch.setattr(backend, 'set_password', fail_head)
    with pytest.raises(credentials.CredentialError):
        vault.write('google.personal', {'token': 'synthetic'})
    assert vault.read('google.personal') is None
    vault.delete('google.personal')
    assert backend.values == {}


class SQLiteKeyring:
    """Synthetic, process-shared stand-in for individually durable OS credential operations."""
    def __init__(self, path):
        import sqlite3
        self.path = path
        from contextlib import closing
        with closing(sqlite3.connect(path)) as db:
            db.execute('CREATE TABLE IF NOT EXISTS records(service TEXT,account TEXT,value TEXT,PRIMARY KEY(service,account))')

    def get_password(self, service, account):
        import sqlite3
        from contextlib import closing
        with closing(sqlite3.connect(self.path)) as db:
            row = db.execute('SELECT value FROM records WHERE service=? AND account=?', (service, account)).fetchone()
            return row[0] if row else None

    def set_password(self, service, account, value):
        import sqlite3
        from contextlib import closing
        with closing(sqlite3.connect(self.path)) as db:
            with db:
                db.execute('INSERT OR REPLACE INTO records VALUES(?,?,?)', (service, account, value))

    def delete_password(self, service, account):
        import sqlite3
        from contextlib import closing
        with closing(sqlite3.connect(self.path)) as db:
            with db:
                db.execute('DELETE FROM records WHERE service=? AND account=?', (service, account))


class WindowsLayoutKeyring:
    """Model the Windows backend using individually durable native operations."""

    def __init__(self, path, after_read=lambda *_: None):
        self.native = SQLiteKeyring(path)
        self.after_read = after_read

    def _read(self, target):
        value = self.native.get_password('native', target)
        return json.loads(value) if value is not None else None

    def _put(self, target, account, value):
        self.native.set_password('native', target, json.dumps([account, value]))

    def get_password(self, service, account):
        current = self._read(service)
        if current is None or current[0] != account:
            current = self._read(f'{account}@{service}')
        return current[1] if current is not None else None

    def set_password(self, service, account, value):
        current = self._read(service)
        self.after_read(service, account)
        if current is not None:
            self._put(f'{current[0]}@{service}', *current)
        self._put(service, account, value)

    def delete_password(self, service, account):
        removed = False
        for target in (service, f'{account}@{service}'):
            current = self._read(target)
            if current is not None and current[0] == account:
                self.native.delete_password('native', target)
                removed = True
        if not removed:
            raise RuntimeError('missing synthetic record')


@pytest.mark.parametrize(('chunks', 'step'), [
    (chunks, step) for chunks in (1, 5) for step in range(1, 2 * (chunks + 2) + 1)
])
def test_full_windows_store_cleans_only_unpublished_generation(tmp_path, monkeypatch, chunks, step):
    from catchup_core.recovery_registry import snapshot

    backend = WindowsLayoutKeyring(tmp_path / 'keyring.db')
    local = tmp_path / 'local'
    vault = credentials.CredentialStore(backend=backend, local=local)
    name = 'msgraph.personal'
    vault.write(name, {'fixture': 'retired'})
    vault.write(name, {'fixture': 'current'})
    previous = vault._head(name)
    payload = {'fixture': 'x' * (1 if chunks == 1 else 4100)}
    original_put = backend._put
    attempts = 0

    def full(target, account, value):
        nonlocal attempts
        attempts += 1
        if attempts == step:
            error = OSError('synthetic backend detail')
            error.winerror = 8
            raise RuntimeError('synthetic wrapper') from error
        original_put(target, account, value)

    with monkeypatch.context() as patch:
        patch.setattr(backend, '_put', full)
        with pytest.raises(credentials.CredentialError, match=r'^Windows credential store is full; free space, signing in again will not help$'):
            vault.write(name, payload)

    assert vault._head(name) == previous
    assert vault.read(name) == {'fixture': 'current'}
    assert vault._head(name + '.pending') is None
    import sqlite3
    from contextlib import closing

    with closing(sqlite3.connect(backend.native.path)) as db:
        accounts = {json.loads(row[0])[0] for row in db.execute('SELECT value FROM records')}
    assert accounts == {name, vault._account(name, previous['generation'], 0)}
    entry, = snapshot('personal', root=local, require_review=False)['entries']
    assert (entry['state'], entry['generation']) == ('active', previous['generation'])
    vault.write(name, payload)
    assert vault.read(name) == payload


def test_failure_before_a_save_starts_restores_the_registry_and_keeps_the_credential(store, tmp_path, monkeypatch):
    from catchup_core.recovery_registry import snapshot

    vault, _backend = store
    vault.write('msgraph.personal', {'fixture': 'current'})
    before = snapshot('personal', root=tmp_path / 'local', require_review=False)['entries']

    def refuse(*_args):
        raise credentials.CredentialError('synthetic clean-up failure')

    with monkeypatch.context() as patch:
        patch.setattr(vault, '_recover_pending', refuse)
        with pytest.raises(credentials.CredentialError, match='synthetic clean-up failure'):
            vault.write('msgraph.personal', {'fixture': 'replacement'})
    assert snapshot('personal', root=tmp_path / 'local', require_review=False)['entries'] == before
    assert vault.read('msgraph.personal') == {'fixture': 'current'}


def test_full_store_on_delete_is_reported_even_when_the_head_cannot_be_read_again(store, monkeypatch):
    vault, _backend = store
    vault.write('msgraph.personal', {'fixture': 'current'})
    read_head = vault._head

    def full(*_args):
        def unreadable(*_args):
            raise credentials.CredentialError('synthetic read failure')

        monkeypatch.setattr(vault, '_head', unreadable)
        raise credentials.CredentialStoreFull

    with monkeypatch.context() as patch:
        patch.setattr(vault, '_set', full)
        with pytest.raises(credentials.CredentialStoreFull):
            vault.delete('msgraph.personal')
    monkeypatch.setattr(vault, '_head', read_head)
    assert vault.read('msgraph.personal') == {'fixture': 'current'}


def test_registry_cancel_refuses_a_second_cancel_and_repairs_a_leftover(tmp_path):
    from catchup_core.recovery_registry import RegistryError, mutation, snapshot

    record = ('personal', 'credential', credentials.SERVICE, 'msgraph.personal')

    def entry():
        found, = snapshot('personal', root=tmp_path, require_review=False)['entries']
        return found['state'], found['generation']

    with mutation(*record, 'one', root=tmp_path):
        pass
    with mutation(*record, 'two', root=tmp_path) as cancel:
        cancel('one', False, False)
        with pytest.raises(RegistryError, match='superseded'):
            cancel('two', False, False)
    assert entry() == ('active', 'one')

    with pytest.raises(ValueError, match='synthetic interruption'), mutation(*record, 'four', root=tmp_path):
        raise ValueError('synthetic interruption')
    assert entry() == ('pending', 'four')
    with mutation(*record, 'five', root=tmp_path) as cancel:
        cancel('one', False, False)
    assert entry() == ('active', 'one')


@pytest.mark.parametrize('head_state', ['published', 'unreadable', 'cleanup_failed', 'absent'])
def test_full_store_cleanup_requires_readable_unchanged_head(tmp_path, monkeypatch, head_state):
    from catchup_core.recovery_registry import snapshot

    backend = WindowsLayoutKeyring(tmp_path / 'keyring.db')
    local = tmp_path / 'local'
    vault = credentials.CredentialStore(backend=backend, local=local)
    name = 'msgraph.personal'
    old, new = {'fixture': 'current'}, {'fixture': 'replacement'}
    if head_state != 'absent':
        vault.write(name, old)
    put, get, remove = backend._put, backend.get_password, backend.delete_password
    failed = False

    def full(target, account, value):
        nonlocal failed
        if target == credentials.SERVICE and account == name:
            if head_state == 'published':
                put(target, account, value)
            failed = True
            error = OSError('synthetic backend detail')
            error.winerror = 8
            raise error
        put(target, account, value)

    def read(service, account):
        if failed and account == name and head_state == 'unreadable':
            raise OSError('synthetic read failure')
        return get(service, account)

    def delete(service, account):
        if failed and head_state == 'cleanup_failed':
            raise OSError('synthetic cleanup failure')
        remove(service, account)

    with monkeypatch.context() as patch:
        patch.setattr(backend, '_put', full)
        patch.setattr(backend, 'get_password', read)
        patch.setattr(backend, 'delete_password', delete)
        with pytest.raises(credentials.CredentialStoreFull) as failure:
            vault.write(name, new)
        assert str(failure.value) == credentials.CredentialStoreFull.message
    entries = snapshot('personal', root=local, require_review=False)['entries']
    if head_state == 'absent':
        assert entries == []
        assert vault._head(name + '.pending') is None
        assert vault.read(name) is None
    else:
        intent, = entries
        pending = vault._head(name + '.pending')
        assert intent['state'] == 'pending'
        assert pending['generation'] == intent['generation']
        assert backend.get_password(credentials.SERVICE, vault._account(name, pending['generation'], 0))
        assert vault.read(name) == (new if head_state == 'published' else old)
    vault.write(name, new)
    assert vault.read(name) == new
    assert vault._head(name + '.pending') is None


@pytest.mark.parametrize('operation', ['write', 'delete'])
def test_windows_layout_serializes_different_credentials_across_threads(tmp_path, operation):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Event

    first_read = Event()
    peer_started = Event()
    peer_done = Event()
    path = tmp_path / 'keyring.db'
    local = tmp_path / 'local'

    def pause(_service, account):
        if account == 'google.gcal-oauth-token.pending':
            first_read.set()
            assert peer_started.wait(5)
            peer_done.wait(0.75)

    left = credentials.CredentialStore(backend=WindowsLayoutKeyring(path, pause), local=local)
    right = credentials.CredentialStore(backend=WindowsLayoutKeyring(path), local=local)
    right.write('msgraph.personal', {'fixture': 'previous'})

    def peer():
        peer_started.set()
        try:
            if operation == 'write':
                right.write('msgraph.personal', {'fixture': 'updated'})
            else:
                right.delete('msgraph.personal')
        finally:
            peer_done.set()

    with ThreadPoolExecutor(2) as pool:
        first = pool.submit(left.write, 'google.gcal-oauth-token', {'fixture': 'calendar'})
        assert first_read.wait(5)
        assert right.read('msgraph.personal') == {'fixture': 'previous'}
        second = pool.submit(peer)
        first.result(timeout=10)
        second.result(timeout=10)
    assert left.read('google.gcal-oauth-token') == {'fixture': 'calendar'}
    assert right.read('msgraph.personal') == ({'fixture': 'updated'} if operation == 'write' else None)


@pytest.mark.parametrize("fail_copy", [True, False])
def test_full_windows_store_refuses_tombstone_and_preserves_credential(tmp_path, monkeypatch, fail_copy):
    from catchup_core.recovery_registry import snapshot

    backend = WindowsLayoutKeyring(tmp_path / 'keyring.db')
    local = tmp_path / 'local'
    vault = credentials.CredentialStore(backend=backend, local=local)
    name = 'msgraph.personal'
    record = {'fixture': 'synthetic'}
    vault.write(name, record)
    revision = vault.revision(name)
    prior = snapshot('personal', root=local, require_review=False)['entries']

    put = backend._put

    def full(target, account, value):
        if (target != credentials.SERVICE) != fail_copy:
            return put(target, account, value)
        error = OSError('synthetic backend detail')
        error.winerror = 8
        raise error

    with monkeypatch.context() as patch:
        patch.setattr(backend, '_put', full)
        with pytest.raises(credentials.CredentialStoreFull) as failure:
            vault.delete(name)
    assert str(failure.value) == credentials.CredentialStoreFull.message
    assert vault.read_versioned(name) == (record, revision)
    assert snapshot('personal', root=local, require_review=False)['entries'] == prior


def test_windows_layout_serializes_different_credentials_across_processes(tmp_path):
    import os
    import subprocess
    import sys
    from pathlib import Path

    root = Path(__file__).resolve().parents[2]
    path = tmp_path / 'keyring.db'
    local = tmp_path / 'local'
    vault = credentials.CredentialStore(backend=WindowsLayoutKeyring(path), local=local)
    vault.write('msgraph.personal', {'fixture': 'previous'})
    script = '''
import sys
from pathlib import Path
from test_credentials import WindowsLayoutKeyring
from tests._fixtures import wait_for
from lib.credentials import CredentialStore
root, role = Path(sys.argv[1]), sys.argv[2]
ready, started, done = (root / name for name in ('ready', 'started', 'done'))
def pause(_service, name):
    if role == 'first' and name == 'google.gcal-oauth-token.pending':
        ready.touch()
        assert wait_for(started.exists, timeout=8)
        wait_for(done.exists, timeout=1)
store = CredentialStore(backend=WindowsLayoutKeyring(root / 'keyring.db', pause), local=root / 'local')
if role == 'first':
    store.write('google.gcal-oauth-token', {'fixture': 'calendar'})
else:
    assert wait_for(ready.exists, timeout=8)
    started.touch()
    store.write('msgraph.personal', {'fixture': 'updated'})
    done.touch()
'''
    env = {**os.environ, 'PYTHONPATH': os.pathsep.join(map(str, (root / 'scripts', root / 'tests/unit', root)))}
    processes = []
    try:
        for role in ('peer', 'first'):
            processes.append(subprocess.Popen(
                [sys.executable, '-c', script, str(tmp_path), role], env=env,
                stdout=subprocess.DEVNULL, stderr=subprocess.PIPE,
            ))
        for proc in processes:
            proc.communicate(timeout=20)
            assert proc.returncode == 0
    finally:
        for proc in processes:
            if proc.poll() is None:
                proc.kill()
                proc.communicate()
    assert vault.read('google.gcal-oauth-token') == {'fixture': 'calendar'}
    assert vault.read('msgraph.personal') == {'fixture': 'updated'}


def test_interrupted_windows_layout_publications_recover_on_next_write(tmp_path, monkeypatch):
    from catchup_core.recovery_registry import snapshot

    backend = WindowsLayoutKeyring(tmp_path / 'keyring.db')
    local = tmp_path / 'local'
    vault = credentials.CredentialStore(backend=backend, local=local)
    names = ('google.gcal-oauth-token', 'msgraph.personal')
    old = {'fixture': 'acknowledged'}
    new = {'fixture': 'replacement'}
    for name in names:
        vault.write(name, old)
    original = vault._set

    class Interrupted(BaseException):
        pass

    def interrupt(account, value):
        if account.startswith(f'{names[0]}.chunk.') or account == names[1]:
            raise Interrupted('synthetic interrupted publication')
        original(account, value)

    with monkeypatch.context() as patch:
        patch.setattr(vault, '_set', interrupt)
        for name in names:
            with pytest.raises(Interrupted, match='interrupted'):
                vault.write(name, new)
    for name in names:
        assert vault._head(name + '.pending') is not None
        assert vault.read(name) == old
    def states():
        return {row['account']: row['state']
                for row in snapshot('personal', root=local, require_review=False)['entries']}

    assert states() == dict.fromkeys(names, 'pending')
    for name in names:
        vault.write(name, new, expected_revision=vault.revision(name))
        assert vault.read(name) == new
        assert vault._head(name + '.pending') is None
    assert states() == dict.fromkeys(names, 'active')


@pytest.mark.parametrize('boundary', ['before', 'after'])
def test_process_death_at_head_publication_preserves_complete_generations(tmp_path, boundary):
    import subprocess
    import sys
    from pathlib import Path
    backend = SQLiteKeyring(tmp_path / 'fake-keyring.db')
    local = tmp_path / 'local'
    vault = credentials.CredentialStore(backend=backend, local=local)
    vault.write('google.personal', {'token': 'synthetic-before'})
    code = r'''
import sys
sys.path[:0]=[sys.argv[1],sys.argv[2]]
from pathlib import Path
from unit_helpers import SQLiteKeyring
from lib.credentials import CredentialStore
vault=CredentialStore(backend=SQLiteKeyring(sys.argv[3]),local=Path(sys.argv[4]))
write=vault._set
def publication(account,value):
 if account=='google.personal' and sys.argv[5]=='before':
  print('ready',flush=True);sys.stdin.readline()
 write(account,value)
 if account=='google.personal' and sys.argv[5]=='after':
  print('ready',flush=True);sys.stdin.readline()
vault._set=publication
vault.write('google.personal',{'token':'synthetic-after'})
'''
    proc = subprocess.Popen([sys.executable, '-c', code, str(Path(__file__).parent),
        str(Path(credentials.__file__).resolve().parents[1]), str(backend.path), str(local), boundary],
        stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    try:
        assert proc.stdout.readline().strip() == 'ready'
        proc.kill(); proc.communicate(timeout=10)
    finally:
        if proc.poll() is None:
            proc.kill(); proc.communicate()
    expected = 'synthetic-before' if boundary == 'before' else 'synthetic-after'
    assert vault.read('google.personal') == {'token': expected}
    vault.write('google.personal', {'token': 'synthetic-final'})
    assert vault.read('google.personal') == {'token': 'synthetic-final'}


def test_read_retries_a_retired_generation_and_bounds_repeated_changes(store, monkeypatch):
    import json
    vault, backend = store
    vault.write('google.personal', {'token': 'synthetic-old'})
    old = backend.values[credentials.SERVICE, 'google.personal']
    vault.write('google.personal', {'token': 'synthetic-new'})
    current = backend.values[credentials.SERVICE, 'google.personal']
    old_head = json.loads(old)
    del backend.values[credentials.SERVICE, vault._account('google.personal', old_head['generation'], 0)]
    get = backend.get_password
    reads = []
    def first_old(service, account):
        if account == 'google.personal':
            reads.append(True)
            return old if len(reads) == 1 else current
        return get(service, account)
    monkeypatch.setattr(backend, 'get_password', first_old)
    assert vault.read('google.personal') == {'token': 'synthetic-new'}
    sequence = []
    def changing(service, account):
        if account == 'google.personal':
            sequence.append(True)
            return old if len(sequence) % 2 else current
        return None
    monkeypatch.setattr(backend, 'get_password', changing)
    with pytest.raises(credentials.CredentialError, match='changed'):
        vault.read('google.personal')
    assert len(sequence) == 4


def test_invalid_keyring_types_and_nonserializable_payloads_are_refused(store):
    vault, backend = store
    backend.values[credentials.SERVICE, 'google.personal'] = 3
    with pytest.raises(credentials.CredentialError, match='type'):
        vault.read('google.personal')
    for payload in ({'token': float('nan')}, {'token': object()}):
        with pytest.raises(credentials.CredentialError, match='payload'):
            vault.write('google.other', payload)


def test_import_never_overwrites_a_token_published_after_its_preview(store):
    vault, _ = store
    assert vault.read('google.personal') is None
    vault.write('google.personal', {'token': 'synthetic-newer'})
    with pytest.raises(credentials.CredentialError, match='different'):
        vault.write('google.personal', {'token': 'synthetic-legacy'}, replace_existing=False)
    vault.write('google.personal', {'token': 'synthetic-newer'}, replace_existing=False)
    assert vault.read('google.personal') == {'token': 'synthetic-newer'}
    vault.write('google.empty', {'token': 'synthetic-imported'}, replace_existing=False)
    assert vault.read('google.empty') == {'token': 'synthetic-imported'}


def test_refresh_publication_requires_the_record_revision_that_was_read(store):
    vault, _ = store
    assert vault.read_versioned('google.personal') == (None, '')
    vault.write('google.personal', {'token': 'synthetic-original'}, expected_revision='')
    old, revision = vault.read_versioned('google.personal')
    assert old == {'token': 'synthetic-original'} and len(revision) == 64
    vault.write('google.personal', {'token': 'synthetic-new-login'})
    with pytest.raises(credentials.CredentialError, match='changed'):
        vault.write('google.personal', {'token': 'synthetic-delayed-refresh'}, expected_revision=revision)
    assert vault.read('google.personal') == {'token': 'synthetic-new-login'}
    _, current = vault.read_versioned('google.personal')
    vault.delete('google.personal')
    with pytest.raises(credentials.CredentialError, match='changed'):
        vault.write('google.personal', {'token': 'synthetic-revived-refresh'}, expected_revision=current)
    assert vault.read('google.personal') is None
    _, deleted = vault.read_versioned('google.personal')
    assert len(deleted) == 64
    vault.write('google.personal', {'token': 'synthetic-explicit-login'}, expected_revision=deleted)


@pytest.mark.parametrize('revision', ['bad', 1, True])
def test_invalid_refresh_revision_never_writes_a_record(store, revision):
    vault, backend = store
    with pytest.raises(credentials.CredentialError, match='revision'):
        vault.write('google.personal', {'token': 'synthetic'}, expected_revision=revision)
    assert backend.values == {}


def test_default_credential_locks_are_independent_of_runtime_root(store, tmp_path, monkeypatch):
    from catchup_core.session_lock import session_lock
    _, backend = store
    monkeypatch.setenv('HOME', str(tmp_path))
    monkeypatch.setenv('ARTHA_LOCAL_DIR', str(tmp_path / 'one'))
    first = credentials.CredentialStore(backend=backend)
    monkeypatch.setenv('ARTHA_LOCAL_DIR', str(tmp_path / 'two'))
    second = credentials.CredentialStore(backend=backend)
    with first.refresh_lock('google.personal'):
        with pytest.raises(credentials.CredentialError, match='refresh'):
            with second.refresh_lock('google.personal'):
                pytest.fail('competing refresh was admitted')
        # Publication and explicit login remain possible while another refresh is in flight.
        second.write('google.personal', {'token': 'synthetic-new-login'})
    monkeypatch.setattr(credentials, '_PUBLICATION_WAIT_SECONDS', 0.025)
    with session_lock(first._lock_path('msgraph.personal')):
        with pytest.raises(credentials.CredentialError, match='timed out'):
            second.write('google.personal', {'token': 'synthetic-other'})
        with pytest.raises(credentials.CredentialError, match='timed out'):
            second.delete('google.personal')
        second.write('msgraph.work', {'token': 'synthetic-work'})
    assert first.read('google.personal') == {'token': 'synthetic-new-login'}


@pytest.mark.parametrize('after_acquire', [False, True])
def test_publication_never_retries_unsafe_lock_or_failed_body(store, monkeypatch, after_acquire):
    from contextlib import contextmanager, nullcontext

    vault, _ = store
    entries = []
    bodies = []

    @contextmanager
    def lock(_path):
        entries.append(True)
        if not after_acquire:
            raise credentials.SessionBusy('lock metadata is unavailable or unsafe')
        yield

    monkeypatch.setattr(credentials, 'installation_fence', lambda *_: nullcontext())
    monkeypatch.setattr(credentials, 'session_lock', lock)
    def publish():
        with vault._publication_lock('msgraph.personal'):
            bodies.append(True)
            raise credentials.SessionBusy('synthetic publication failure') from BlockingIOError()

    with pytest.raises(credentials.CredentialError, match='update unavailable'):
        publish()
    assert len(entries) == 1
    assert bool(bodies) is after_acquire
