"""Shared synthetic HTTP transport for Gmail worker tests."""
from __future__ import annotations

import base64
import io
import json
import os
import time
import urllib.error
import urllib.request
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace


def gmail_message(mid, body='Hello', labels=('INBOX',)):
    def encoded(text):
        return base64.urlsafe_b64encode(text.encode()).decode()
    return {'id': mid, 'threadId': 't' + mid, 'historyId': '1',
            'internalDate': '1791968400000',
            'labelIds': list(labels), 'snippet': body[:20],
            'payload': {'mimeType': 'text/plain', 'body': {'data': encoded(body)}, 'headers': [
                {'name': 'Subject', 'value': f'Note {mid}'}, {'name': 'From', 'value': 'school@example.test'},
                {'name': 'To', 'value': 'family@example.test'}, {'name': 'Date', 'value': 'Wed, 14 Oct 2026 09:00:00 +0000'}]}}


class GmailCredentialBackend:
    def __init__(self, path):
        self.path = Path(path)

    def _read(self):
        return json.loads(self.path.read_text(encoding='utf-8')) if self.path.exists() else {}

    def _write(self, values):
        self.path.write_text(json.dumps(values), encoding='utf-8')

    def get_password(self, service, account):
        return self._read().get(f'{service}:{account}')

    def set_password(self, service, account, value):
        values = self._read()
        values[f'{service}:{account}'] = value
        self._write(values)

    def delete_password(self, service, account):
        values = self._read()
        values.pop(f'{service}:{account}', None)
        self._write(values)


def gmail_json(value):
    if isinstance(value, Exception):
        return {'error': getattr(getattr(value, 'resp', None), 'status', None)}
    if isinstance(value, dict):
        return {key: gmail_json(item) for key, item in value.items()}
    if isinstance(value, list):
        return [gmail_json(item) for item in value]
    return value


@contextmanager
def _state_lock(path):
    if os.name == "nt":
        import msvcrt
        with path.with_suffix(".lock").open("a+b") as stream:
            if stream.tell() == 0:
                stream.write(b"\0")
                stream.flush()
            while True:
                try:
                    stream.seek(0)
                    msvcrt.locking(stream.fileno(), msvcrt.LK_NBLCK, 1)
                    break
                except OSError:
                    time.sleep(0.01)
            try:
                yield
            finally:
                stream.seek(0)
                msvcrt.locking(stream.fileno(), msvcrt.LK_UNLCK, 1)
    else:
        import fcntl
        with path.with_suffix(".lock").open("a+b") as stream:
            fcntl.flock(stream, fcntl.LOCK_EX)
            try:
                yield
            finally:
                fcntl.flock(stream, fcntl.LOCK_UN)


def gmail_http(http, uri, method='GET', body=None, headers=None, **kwargs):
    import sys
    from urllib.parse import parse_qs, urlsplit

    if os.environ.get('ARTHA_TEST_GMAIL_TIMING'):
        print('GMAIL_HTTP_START', time.monotonic(), uri.split('?')[0].split('/')[-1], file=sys.stderr, flush=True)
    if uri == 'https://oauth2.googleapis.com/token':
        response = SimpleNamespace(status=200)
        return response, b'{"access_token":"synthetic-refreshed","expires_in":3600,"token_type":"Bearer"}'
    path = Path(os.environ['ARTHA_TEST_GMAIL_STATE'])
    with _state_lock(path):
        delay = json.loads(path.read_text(encoding='utf-8')).get('delay', 0)
    time.sleep(delay)
    with _state_lock(path):
        result = _gmail_http_locked(path, uri, parse_qs, urlsplit)
    if os.environ.get('ARTHA_TEST_GMAIL_TIMING'):
        print('GMAIL_HTTP_END', time.monotonic(), uri.split('?')[0].split('/')[-1], file=sys.stderr, flush=True)
    return result


def _gmail_http_locked(path, uri, parse_qs, urlsplit):
    state = json.loads(path.read_text(encoding='utf-8'))
    parts = urlsplit(uri)
    params = parse_qs(parts.query)
    segments = parts.path.split('/')
    if segments[-1] == 'profile':
        operation = 'getProfile'
    elif segments[-1] == 'history':
        operation = 'history.list'
    elif segments[-1] == 'messages':
        operation = 'messages.list'
    elif 'messages' in segments:
        operation = 'messages.get'
    else:
        raise AssertionError(f'unexpected synthetic Gmail URL: {uri}')
    arguments = {'userId': 'me'}
    if operation == 'messages.get':
        arguments.update(id=segments[-1], format=params.get('format', ['full'])[0])
    if operation == 'messages.list':
        arguments.update(q=params.get('q', [''])[0], maxResults=int(params.get('maxResults', ['100'])[0]))
        if 'pageToken' in params:
            arguments['pageToken'] = params['pageToken'][0]
    if operation == 'history.list':
        arguments.update(startHistoryId=params.get('startHistoryId', [''])[0],
                        historyTypes=params.get('historyTypes', []),
                        maxResults=int(params.get('maxResults', ['500'])[0]))
        if 'pageToken' in params:
            arguments['pageToken'] = params['pageToken'][0]
    profile_count = state['profile_count']
    if operation == 'getProfile':
        state['profile_count'] += 1
        if state['baseline'] and profile_count in (0, 1) and not state['listed']:
            state['calls'].append([operation, arguments])
        if state.get('identity_error'):
            result = state['identity_error']
        elif state['baseline'] and profile_count >= 1 and not state['listed'] and state['profile_error']:
            result = state['profile_error']
        else:
            result = {'emailAddress': state['account'], 'historyId': state['profile']}
    elif operation == 'messages.list':
        state['listed'] = True
        state['calls'].append([operation, arguments])
        if state['listing_pages'] is not None:
            result = state['listing_pages'].pop(0)
        else:
            result = {'messages': [{'id': mid} for mid in state['listing']]}
    elif operation == 'history.list':
        state['calls'].append([operation, arguments])
        result = state['history'][0]
        if not isinstance(result, dict) or result.get('error') != 401:
            state['history'].pop(0)
    elif operation == 'messages.get':
        state['calls'].append([operation, arguments])
        result = state['messages'][arguments['id']]
        if isinstance(result, dict) and result.get('error') == 404 and arguments['format'] == 'metadata':
            result = gmail_message(arguments['id'])
    else:
        raise AssertionError(f'unexpected synthetic Gmail operation: {operation}')
    path.write_text(json.dumps(state), encoding='utf-8')
    status = result.get('error') if isinstance(result, dict) and 'error' in result else 200
    if isinstance(status, dict):
        status = status.get('code')
    if status is None and isinstance(result, dict) and 'error' in result:
        status = 500
    response = SimpleNamespace(status=int(status))
    return response, json.dumps(result).encode('utf-8')


def gmail_worker_setup():
    import lib.credentials
    import lib.local_paths
    import sys
    if os.environ.get('COVERAGE_PROCESS_START'):
        import coverage
        coverage.process_startup()

    lib.local_paths.CONNECTORS_REGISTRY = Path(os.environ['ARTHA_TEST_GMAIL_BINDING'])
    lib.credentials.system_keyring = lambda: GmailCredentialBackend(os.environ['ARTHA_TEST_GMAIL_CREDENTIALS'])
    def open_(opener, request, *args, **kwargs):
        response, raw = gmail_http(None, request.full_url, method=request.get_method(),
                                   headers=dict(request.header_items()), **kwargs)
        if int(response.status) >= 400:
            raise urllib.error.HTTPError(request.full_url, int(response.status), "", response, io.BytesIO(raw))
        return io.BytesIO(raw)
    urllib.request.OpenerDirector.open = open_
    if os.environ.get('ARTHA_TEST_GMAIL_TIMING'):
        print('GMAIL_WORKER_START', time.monotonic(), file=sys.stderr, flush=True)


def install_gmail_transport(monkeypatch, tmp_path, binding):
    from lib.credentials import CredentialStore
    import lib.credentials
    import coverage
    if coverage.Coverage.current() is not None:
        config = tmp_path / "coverage.ini"
        root = Path(__file__).resolve().parents[1]
        config.write_text('[run]\nparallel = true\nbranch = true\nsource = scripts\n', encoding='utf-8')
        monkeypatch.setenv('COVERAGE_PROCESS_START', str(config))
        monkeypatch.setenv('COVERAGE_FILE', str(root / '.coverage'))

    credentials = tmp_path / 'credentials.json'
    monkeypatch.setattr(lib.credentials, 'system_keyring', lambda: GmailCredentialBackend(credentials))
    local = tmp_path / 'local'
    if os.name != 'nt':
        local.mkdir(mode=0o700, exist_ok=True)
        local.chmod(0o700)
    CredentialStore(backend=GmailCredentialBackend(credentials), local=local).write(
        'google.gmail-oauth-token', {'token': 'synthetic-token', 'refresh_token': 'synthetic-refresh',
                                     'client_id': 'synthetic-client', 'client_secret': 'synthetic-secret',
                                     'expiry': '2999-01-01T00:00:00Z',
                                     'scopes': ['https://www.googleapis.com/auth/gmail.readonly',
                                                'https://www.googleapis.com/auth/gmail.send']})
    site = tmp_path / 'worker-site'
    site.mkdir()
    (site / 'sitecustomize.py').write_text(
        'from gmail_transport import gmail_worker_setup\ngmail_worker_setup()\n', encoding='utf-8')
    root = Path(__file__).resolve().parents[1]
    paths = [str(site), str(root / 'scripts'), str(root / 'tests'), str(root)]
    if os.environ.get('PYTHONPATH'):
        paths.append(os.environ['PYTHONPATH'])
    monkeypatch.setenv('PYTHONPATH', os.pathsep.join(paths))
    monkeypatch.setenv('ARTHA_TEST_GMAIL_BINDING', str(binding))
    monkeypatch.setenv('ARTHA_TEST_GMAIL_CREDENTIALS', str(credentials))
    state_path = tmp_path / 'gmail-http.json'
    monkeypatch.setenv('ARTHA_TEST_GMAIL_STATE', str(state_path))
    return state_path


def gmail_state(path, *, account, profile='100', listing=(), history=(), messages=None,
                profile_error=None, listing_pages=None, baseline=False, identity_error=None):
    state = {'account': account, 'profile': profile, 'profile_error': gmail_json(profile_error),
             'identity_error': gmail_json(identity_error),
             'listing': list(listing), 'listing_pages': gmail_json(listing_pages),
             'history': gmail_json(list(history)), 'messages': gmail_json(messages or {}),
             'calls': [], 'profile_count': 0, 'listed': False, 'baseline': baseline}
    path.write_text(json.dumps(state), encoding='utf-8')
