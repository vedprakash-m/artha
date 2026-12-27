"""Private enrolled Work producer routing; synthetic identity/backend, never live state."""
from __future__ import annotations

import os
import sys
from contextlib import nullcontext

from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from catchup_core.work_privacy import WorkPrivacyBlocked, for_installation
from lib import work_publication as wp


requires_work_member_mutation = pytest.mark.skipif(
    os.name != "nt", reason="Work member replacement and deletion require native Windows",
)

IDENTITY = {'platform': 'win32', 'machine': 'synthetic-machine', 'user': 'synthetic-user'}


@pytest.mark.parametrize('resolved,returncode,expected', [(True, 0, True), (True, 1, False), (False, 0, False)])
def test_workiq_cli_availability_uses_resolved_existing_package_only(monkeypatch, resolved, returncode, expected):
    import subprocess
    import work_loop
    from lib import workiq_release
    command = r'C:\synthetic\Node\npx.cmd'
    monkeypatch.setattr(workiq_release, 'find_npx', lambda: command if resolved else None)
    run = Mock(return_value=SimpleNamespace(returncode=returncode))
    monkeypatch.setattr(subprocess, 'run', run)
    assert work_loop.WorkLoop()._check_workiq_available() is expected
    if resolved:
        assert run.call_args.args[0] == [
            command, '--offline', '--no-install', f'@microsoft/workiq@{workiq_release.WORKIQ_VERSION_PIN}', '--version',
        ]
        assert run.call_args.kwargs['timeout'] == 10
    else:
        run.assert_not_called()


@pytest.mark.parametrize('returncode,stdout,expected', [(0, 'synthetic-id', True), (0, '', False), (1, '', False)])
def test_work_ado_availability_resolves_windows_cli(monkeypatch, returncode, stdout, expected):
    import subprocess
    import work_loop
    command = r'C:\synthetic\Azure CLI\az.cmd'
    monkeypatch.setattr(work_loop.shutil, 'which', lambda name, **_: command if name == 'az' else None)
    run = Mock(return_value=SimpleNamespace(returncode=returncode, stdout=stdout))
    monkeypatch.setattr(subprocess, 'run', run)
    assert work_loop.WorkLoop()._check_ado_available() is expected
    assert run.call_args.args[0] == [command, 'account', 'show', '--query', 'id', '-o', 'tsv']


def test_work_ado_missing_cli_is_unavailable(monkeypatch):
    import subprocess
    import work_loop
    monkeypatch.setattr(work_loop.shutil, 'which', lambda _: None)
    monkeypatch.setattr(subprocess, 'run', Mock(side_effect=FileNotFoundError('synthetic unavailable')))
    assert not work_loop.WorkLoop()._check_ado_available()


@pytest.mark.parametrize('metadata', [
    '', 'generated_by: work_warm_start\n', 'providers_used: [ado]\n',
])
def test_refresh_does_not_infer_warmstart_authorship(work, monkeypatch, metadata):
    import sys
    import work_loop
    import work_domain_writers as writers
    monkeypatch.setattr(work_loop, '_WORK_STATE_DIR', work['state'])
    monkeypatch.setattr(writers, 'require_active_installation', lambda _: None)
    monkeypatch.setitem(sys.modules, 'kb_bootstrap', SimpleNamespace(bootstrap_structured=lambda **_: {}))
    filenames = (
        'work-people.md', 'work-accomplishments.md', 'work-decisions.md',
        'work-scope.md', 'work-performance.md', 'golden-queries.md',
    )
    with wp.batch():
        for name in filenames:
            wp.publish_text(
                work['state'] / name, '---\nlast_updated: "2026-01-01"\n' + metadata + '---\nsynthetic\n',
                legacy=lambda: pytest.fail('legacy'),
            )
    before = {name: (work['state'] / name).read_bytes() for name in filenames}
    loop = work_loop.WorkLoop(mode=work_loop.LoopMode.REFRESH)
    monkeypatch.setattr(loop, '_compute_domain_freshness', lambda: None)
    monkeypatch.setattr(loop, '_write_summary_atomic', lambda: None)
    monkeypatch.setattr(loop, '_write_bridge_pulse', lambda: None)
    loop._stage_finalize()
    assert {name: (work['state'] / name).read_bytes() for name in filenames} == before
    assert generation(work) == 2
    assert loop._result.stages_completed == ['finalize']
    assert not loop._result.errors


@pytest.mark.parametrize('stamp,hours,age', [
    (None, 9999, 'unknown'), ('invalid', 9999, 'unknown'),
    ('2026-11-03T12:00:00', 9999, 'unknown'),
    ('2026-11-04T12:00:00Z', 9999, 'unknown'),
    ('2026-11-03T12:00:00Z', 0, '0m ago'),
    ('2026-11-03T05:00:00-03:00', 4, '4h ago'),
    ('2026-11-02T06:00:00Z', 30, '1d ago'),
])
def test_work_read_freshness_requires_recorded_aware_nonfuture_time(tmp_path, monkeypatch, stamp, hours, age):
    from datetime import datetime, timezone
    from work import helpers
    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return datetime(2026, 11, 3, 12, tzinfo=timezone.utc)
    monkeypatch.setattr(helpers, 'datetime', Clock)
    monkeypatch.setattr(helpers, '_WORK_STATE_DIR', tmp_path)
    path = tmp_path / 'program-structure.md'
    fm = f'last_updated: {stamp}\n' if stamp is not None else ''
    path.write_text('---\n' + fm + '---\nsynthetic\n', encoding='utf-8')
    parsed = helpers._parse_dt(stamp or '')
    assert helpers._age_hours(parsed) == hours
    assert helpers._age_str(parsed) == age
    assert helpers._path_age_str(path) == age
    assert helpers._program_staleness_hours() == hours
    note = helpers._program_staleness_advisory()
    if hours == 9999:
        assert 'freshness is unknown' in note
    elif hours == 30:
        assert '1d' in note
    else:
        assert note == ''


def test_missing_work_read_freshness_does_not_invent_age(tmp_path, monkeypatch):
    from work import helpers
    monkeypatch.setattr(helpers, '_WORK_STATE_DIR', tmp_path)
    assert helpers._path_age_str(tmp_path / 'missing.md') == 'unknown'
    assert helpers._program_staleness_hours() == 9999
    assert helpers._program_staleness_advisory() == ''


def test_unenrolled_preread_marks_preserve_existing_content(legacy_work, monkeypatch):
    work = legacy_work
    from work import meetings
    monkeypatch.setattr(meetings, '_WORK_STATE_DIR', work['state'])
    target = work['state'] / 'work-notes.md'
    target.write_text('# Notes\n\nexisting content\n', encoding='utf-8')
    with wp.batch():
        assert 'marked for' in meetings.cmd_mark_preread('synthetic one')
        assert 'marked for' in meetings.cmd_mark_preread('synthetic two')
    text = wp.decode(target.read_bytes())
    assert 'existing content' in text
    assert '| synthetic one |' in text and '| synthetic two |' in text
    assert not work['make']().is_enrolled()


def test_preread_cannot_bypass_stale_publication_session(work, monkeypatch):
    from work import meetings
    monkeypatch.setattr(meetings, '_WORK_STATE_DIR', work['state'])
    target = work['state'] / 'work-notes.md'
    wp.publish_text(target, '# Notes\n', legacy=lambda: pytest.fail('legacy'))
    before = target.read_bytes()
    with wp.session():
        work['make']().publish({'work_state/other.md': b'independent'})
        with pytest.raises(wp.WorkPublicationBlocked, match='stale'):
            meetings.cmd_mark_preread('synthetic')
    assert target.read_bytes() == before


def test_preread_missing_notes_does_not_claim_success(work, monkeypatch):
    from work import meetings
    monkeypatch.setattr(meetings, '_WORK_STATE_DIR', work['state'])
    text = meetings.cmd_mark_preread('synthetic')
    assert '✅' not in text
    assert not (work['state'] / 'work-notes.md').exists()
    assert generation(work) == 1


def test_unenrolled_preread_does_not_insert_into_another_sections_table(legacy_work, monkeypatch):
    work = legacy_work
    from work import meetings
    monkeypatch.setattr(meetings, '_WORK_STATE_DIR', work['state'])
    target = work['state'] / 'work-notes.md'
    notes = '# Notes\n\n## Pre-Read Log\n\npreserved note\n\n## Other\n| Key |\n|---------|\n| existing |\n'
    target.write_text(notes, encoding='utf-8')
    meetings.cmd_mark_preread('synthetic')
    text = wp.decode(target.read_bytes())
    preread, other = text.split('## Other')
    assert '| synthetic |' in preread and '| synthetic |' not in other
    assert 'preserved note' in preread and '| existing |' in other
    assert not work['make']().is_enrolled()


def test_preread_identical_mark_is_noop(work, monkeypatch):
    from datetime import datetime, timezone
    from work import meetings
    monkeypatch.setattr(meetings, '_WORK_STATE_DIR', work['state'])
    fixed = datetime(2026, 1, 1, tzinfo=timezone.utc)
    monkeypatch.setattr(meetings, 'datetime', SimpleNamespace(now=lambda _: fixed))
    target = work['state'] / 'work-notes.md'
    wp.publish_text(target, '# Notes\n\n## Pre-Read Log\n\n| Meeting | Marked | Artifacts |\n'
                    '|---------|--------|-----------|\n| synthetic | 2026-01-01 00:00 | 0 |\n',
                    legacy=lambda: pytest.fail('legacy'))
    before = target.read_bytes()
    meetings.cmd_mark_preread('synthetic')
    assert target.read_bytes() == before and generation(work) == 2


@pytest.mark.parametrize('surface', ['preread', 'journey'])
def test_enrolled_evidence_updates_follow_native_support(work, monkeypatch, surface):
    from work import meetings
    import work_domain_writers as writers
    monkeypatch.setattr(meetings, '_WORK_STATE_DIR', work['state'])
    monkeypatch.setattr(writers, 'require_active_installation', lambda _: None)
    path = work['state'] / ('work-notes.md' if surface == 'preread' else 'work-project-journeys.md')
    wp.publish_text(path, '# Synthetic\n', legacy=lambda: pytest.fail('legacy'))
    before = path.read_bytes()
    with (nullcontext() if os.name == 'nt' else
          pytest.raises(wp.WorkPublicationBlocked, match='temporarily paused')):
        if surface == 'preread':
            meetings.cmd_mark_preread('synthetic')
        else:
            writers.append_project_journey({'project': 'Synthetic', 'date': '2026-01',
                                            'milestone': 'new milestone'}, path, redact_keywords=[])
    if os.name == 'nt':
        assert path.read_bytes() != before and generation(work) == 3
        assert work['make']().current()['schema'] == 'artha.work-member-history.v1'
    else:
        assert path.read_bytes() == before and generation(work) == 2
    assert not (work['make']().authority_dir / 'pending').exists()


def test_preread_preserves_unenrolled_command(tmp_path, monkeypatch):
    from work import meetings
    monkeypatch.setenv('ARTHA_LOCAL_DIR', str(tmp_path / 'unenrolled'))
    monkeypatch.setattr(wp, 'protocol', lambda: pytest.fail('enrolled protocol constructed'))
    monkeypatch.setattr(meetings, '_WORK_STATE_DIR', tmp_path)
    target = tmp_path / 'work-notes.md'
    target.write_text('# Notes\n\nlegacy content\n', encoding='utf-8')
    assert 'marked for' in meetings.cmd_mark_preread('synthetic')
    text = target.read_text(encoding='utf-8')
    assert 'legacy content' in text and '| synthetic |' in text
    assert 'Usage:' in meetings.cmd_mark_preread(' ')


@pytest.mark.parametrize('work_token', [False, True])
@pytest.mark.parametrize('workiq_result', [None, 0, 1])
def test_work_health_uses_only_work_credentials_and_does_not_claim_unperformed_checks(tmp_path, monkeypatch, work_token, workiq_result):
    from work import health, briefing
    import work_loop
    from lib import config_loader
    from lib import workiq_release
    repo = tmp_path / 'repo'
    tokens = repo / '.tokens'
    tokens.mkdir(parents=True)
    for name in ('msgraph-token.json', 'msgraph-personal-token.json'):
        (tokens / name).write_text('{"access_token":"synthetic-personal"}', encoding='utf-8')
    monkeypatch.setattr(health, '_REPO_ROOT', repo)
    monkeypatch.setattr(health, '_WORK_STATE_DIR', repo / 'state/work')
    monkeypatch.setattr(health, '_freshness_footer', lambda _: '')
    monkeypatch.setattr(briefing, '_validate_work_state_schema', lambda: [])
    monkeypatch.setattr(briefing, '_collect_eval_metrics', lambda: {})
    monkeypatch.setattr(config_loader, 'load_config', lambda _: {})
    command = r'C:\synthetic\Azure CLI\az.cmd'
    monkeypatch.setattr(work_loop.shutil, 'which', lambda name, **_: command if name == 'az' else None)
    npx = r'C:\synthetic\Node\npx.cmd'
    monkeypatch.setattr(workiq_release, 'find_npx', lambda: npx if workiq_result is not None else None)
    run = Mock(return_value=SimpleNamespace(returncode=workiq_result if workiq_result is not None else 1, stdout=b''))
    monkeypatch.setattr(health.subprocess, 'run', run)
    calls = []

    def credential(record):
        calls.append(record)
        return {'access_token': 'synthetic-work'} if work_token else {}

    monkeypatch.setattr(work_loop.WorkLoop, '_work_token', staticmethod(credential))
    text = health.cmd_health()
    assert calls == ['msgraph.work']
    assert any(call.args[0][0] == command for call in run.call_args_list)
    if workiq_result is None:
        assert not any('workiq@' in str(call.args[0]) for call in run.call_args_list)
    else:
        assert any(call.args[0] == [
            npx, '--offline', '--no-install', f'@microsoft/workiq@{workiq_release.WORKIQ_VERSION_PIN}', '--version',
        ] for call in run.call_args_list)
    if workiq_result == 0:
        assert 'authentication and record compatibility not tested' in text
    graph_line = next(line for line in text.splitlines() if 'MS Graph:' in line)
    assert ('unexpired Work credential' in graph_line) is work_token
    assert 'provider access not tested' in graph_line if work_token else 'unavailable' in graph_line
    assert '✅ validated' not in text
    assert '✅ enforced' not in text
    assert 'no state file — healthy' not in text
    assert 'not observed' in text


@pytest.mark.parametrize('read,expected_unread,expected_unknown', [
    (True, 0, 0), (False, 1, 0), (None, 0, 1),
])
def test_native_graph_email_survives_actual_work_writer(work, monkeypatch, read, expected_unread, expected_unknown):
    import json
    import pipeline
    import work_domain_writers as writers
    import work_loop
    from connectors.msgraph_email import _parse_message
    record = _parse_message({
        'id': 'synthetic', 'from': {'emailAddress': {'address': 'synthetic@example.com'}},
        'subject': 'synthetic subject', 'receivedDateTime': '2026-11-03T17:00:00Z',
        'isRead': read, 'importance': 'high', 'body': {'content': 'private body must not persist'},
    })
    monkeypatch.setattr(pipeline, 'load_connectors_config', lambda: {})
    monkeypatch.setattr(pipeline, 'fetch_work_single', lambda *a, **k: ([json.dumps(record)], 0.0, None))
    monkeypatch.setattr(work_loop, '_WORK_STATE_DIR', work['state'])
    monkeypatch.setattr(writers, 'require_active_installation', lambda _: None)
    loop = work_loop.WorkLoop(mode=work_loop.LoopMode.REFRESH)
    monkeypatch.setattr(loop, '_load_schedule_config', lambda: {})
    with wp.session():
        loop._run_graph_email({'access_token': 'synthetic'})
        loop._write_domain_files_from_connector_data()
    import yaml
    text = wp.decode((work['state'] / 'work-comms.md').read_bytes())
    fm = yaml.safe_load(text.split('---')[1])
    assert fm['unread_count'] == expected_unread
    assert fm['unknown_read_count'] == expected_unknown
    assert 'private body must not persist' not in text
    assert 'Inbox clear' not in text
    assert ('Read status unavailable' in text) is (read is None)
    assert not loop._result.errors


@pytest.mark.parametrize('outcome', ['complete', 'empty', 'error', 'invalid'])
def test_work_outlook_dispatch_never_runs_personal_pipeline(monkeypatch, outcome):
    import json
    import subprocess
    import pipeline
    import work_loop
    event = {'id': 'synthetic-event', 'source': 'outlookctl', 'date_iso': '2026-01-01T10:00:00Z',
             'start': '2026-01-01T10:00:00Z', 'end': '2026-01-01T11:00:00Z'}
    lines = [json.dumps(event)] if outcome == 'complete' else ['not-json'] if outcome == 'invalid' else []
    config = {'connectors': {}}
    fetch = Mock(return_value=(lines, 0.1, 'synthetic unavailable' if outcome == 'error' else None))
    monkeypatch.setattr(pipeline, 'load_connectors_config', lambda: config)
    monkeypatch.setattr(pipeline, 'fetch_work_single', fetch)
    monkeypatch.setattr(subprocess, 'run', lambda *a, **k: pytest.fail('Personal Pipeline subprocess started'))
    loop = work_loop.WorkLoop(mode=work_loop.LoopMode.REFRESH)
    loop._run_provider_safe('outlookctl_bridge', loop._run_outlookctl)
    fetch.assert_called_once_with('outlookctl_bridge', config)
    if outcome in ('complete', 'empty'):
        assert loop._connector_data == {'calendar': [event] if outcome == 'complete' else []}
        assert not loop._result.errors and not loop._result.degraded_providers
    else:
        assert 'calendar' not in loop._connector_data
        assert loop._result.errors and loop._result.degraded_providers == ['outlookctl_bridge']


def test_work_outlook_single_fetch_keeps_real_strict_record_validation(monkeypatch):
    import pipeline
    import work_loop
    config = {'connectors': {'outlookctl_bridge': {
        'enabled': True, 'run_on': 'windows', 'fetch': {'handler': 'connectors.outlookctl_bridge'},
    }}}
    record = {'source': 'outlookctl', 'start': '2026-01-01T10:00:00Z', 'title': 'synthetic'}
    monkeypatch.setattr(pipeline.platform, 'system', lambda: 'Windows')
    monkeypatch.setattr(pipeline, 'load_connectors_config', lambda: config)
    monkeypatch.setattr(pipeline, 'load_auth_context', lambda _: {})
    monkeypatch.setattr(pipeline, '_load_handler', lambda _: SimpleNamespace(fetch=lambda **kwargs: iter([record])))
    monkeypatch.setattr(pipeline, 'with_retry', lambda call, **kwargs: call())
    loop = work_loop.WorkLoop(mode=work_loop.LoopMode.REFRESH)
    loop._run_provider_safe('outlookctl_bridge', loop._run_outlookctl)
    assert not loop._connector_data
    assert loop._result.degraded_providers == ['outlookctl_bridge']
    assert any('outlookctl_bridge fetch failed:' in error for error in loop._result.errors)


@pytest.mark.parametrize('method', ['_run_graph_calendar', '_run_graph_email'])
def test_work_graph_auth_remediation_keeps_work_credential_scope(monkeypatch, method):
    import pipeline
    import work_loop
    monkeypatch.setattr(pipeline, 'load_connectors_config', lambda: {})
    monkeypatch.setattr(pipeline, 'fetch_work_single', lambda *a, **k: ([], 0.0, 'HTTP 401 unauthorized'))
    loop = work_loop.WorkLoop()
    with pytest.raises(RuntimeError, match=r'setup_msgraph_oauth\.py --work --reauth'):
        getattr(loop, method)({'access_token': 'synthetic'})
    assert not loop._connector_data


@pytest.mark.parametrize('method,name,auth,options', [
    ('_run_graph_calendar', 'outlook_calendar', {'access_token': 'synthetic'},
     {'max_results': 100, 'window_days': 7}),
    ('_run_graph_email', 'outlook_email', {'access_token': 'synthetic'},
     {'max_results': 50, 'folder': 'inbox'}),
    ('_run_outlookctl', 'outlookctl_bridge', None, {}),
])
def test_work_calendar_and_email_routes_only_through_restricted_dispatch(
    monkeypatch, method, name, auth, options,
):
    import pipeline
    import work_loop

    cfg = {'connectors': {}}
    fetch = Mock(return_value=([], 0.0, None))
    monkeypatch.setattr(pipeline, 'load_connectors_config', lambda: cfg)
    monkeypatch.setattr(pipeline, 'fetch_work_single', fetch)
    monkeypatch.setattr(pipeline, 'fetch_single', lambda *a, **k: pytest.fail('Personal dispatch reached'))
    loop = work_loop.WorkLoop()
    if auth is None:
        getattr(loop, method)()
    else:
        getattr(loop, method)(auth)
    fetch.assert_called_once()
    assert fetch.call_args.args == (name, cfg)
    for key, value in options.items():
        assert fetch.call_args.kwargs[key] == value
    if auth is not None:
        assert fetch.call_args.kwargs['auth_ctx'] == auth
    if name == 'outlook_email':
        assert 'folders' not in fetch.call_args.kwargs
    assert not loop._result.errors


def test_work_graph_mail_inbox_overrides_sent_binding_on_effective_request(
    monkeypatch, tmp_path,
):
    import yaml
    import pipeline
    import work_loop
    from lib import msgraph

    config = {'connectors': {'outlook_email': {
        'enabled': True, 'ownership': 'work', 'operation': 'fetch',
        'fetch': {'handler': 'connectors.msgraph_email', 'folder': 'sent'},
    }}}
    registry = tmp_path / 'connectors.yaml'
    registry.write_text(yaml.safe_dump(config), encoding='utf-8')
    monkeypatch.setattr(pipeline, '_CONNECTORS_YAML', registry)
    paths = []

    def graph_get(token, path, params):
        assert token == 'synthetic'
        paths.append(path)
        return {'value': []}

    monkeypatch.setattr(msgraph, '_graph_get', graph_get)
    loop = work_loop.WorkLoop()
    loop._run_graph_email({'access_token': 'synthetic'})
    assert paths == ['/me/mailFolders/inbox/messages']
    assert loop._connector_data == {'email': []}


def test_work_loop_dispatch_audit_has_no_remaining_personal_work_connector():
    import ast
    import work_loop
    from pathlib import Path

    tree = ast.parse(Path(work_loop.__file__).read_text(encoding='utf-8'))
    calls = {'fetch_single': set(), 'fetch_work_single': set()}
    for node in ast.walk(tree):
        if (isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)
                and node.func.attr in calls and node.args and isinstance(node.args[0], ast.Constant)):
            calls[node.func.attr].add(node.args[0].value)
    assert calls['fetch_single'] == set()
    assert calls['fetch_work_single'] == {
        'ado_workitems', 'outlookctl_mail', 'outlookctl_bridge', 'outlook_calendar', 'outlook_email',
    }


@pytest.mark.parametrize('bad', [
    {}, {'GQ-001': {'rows': [], 'error': None}},
    {'GQ-050': {'rows': [], 'error': 'synthetic failure'}},
    {'GQ-050': {}}, {'GQ-050': {'rows': None, 'error': None}},
    {'GQ-050': {'rows': {}, 'error': None}},
    {'GQ-050': {'rows': [None], 'error': None}},
])
def test_missing_or_failed_incident_query_cannot_publish_zero_incidents(work, monkeypatch, bad):
    import work_domain_writers as writers
    monkeypatch.setattr(writers, 'require_active_installation', lambda _: None)
    path = work['state'] / 'work-incidents.md'
    wp.publish_text(path, 'old incident evidence\n', legacy=lambda: pytest.fail('legacy'))
    before = path.read_bytes()
    with pytest.raises(ValueError, match='Kusto'):
        writers.write_incidents_state(bad, path)
    assert path.read_bytes() == before


def test_verified_empty_incidents_publish_zero_with_visible_optional_gaps(work, monkeypatch):
    import work_domain_writers as writers
    monkeypatch.setattr(writers, 'require_active_installation', lambda _: None)
    path = work['state'] / 'work-incidents.md'
    writers.write_incidents_state({'GQ-050': {'rows': [], 'error': None}}, path)
    text = wp.decode(path.read_bytes())
    assert 'active_count: 0' in text and 'No active Sev' in text
    assert 'unavailable' in text.lower() and 'GQ-051' in text and 'GQ-054' in text


@pytest.mark.parametrize('mode', ['fleet_size', 'velocity', 'throughput', 'incidents'])
@pytest.mark.parametrize('bad', [
    {'error': 'synthetic failure', 'rows': []}, {'error': None},
    {'error': None, 'rows': None}, {'error': None, 'rows': [None]},
])
def test_kusto_metric_writer_rejects_unverified_query_before_publication(work, monkeypatch, work_config_dir, mode, bad):
    import work_domain_writers as writers
    qid = 'GQ-901'
    (work_config_dir / 'user_profile.yaml').write_text(
        f'private_overrides:\n  work_kusto_query_metrics:\n    {qid}: {mode}\n', encoding='utf-8',
    )
    monkeypatch.setattr(writers, 'require_active_installation', lambda _: None)
    path = work['state'] / 'program-structure.md'
    wp.publish_text(path, '| M20 | incidents | old evidence | target | signal | source |\n',
                    legacy=lambda: pytest.fail('legacy'))
    before = path.read_bytes()
    with pytest.raises(ValueError, match='Kusto'):
        writers.write_kusto_metrics_state({qid: bad}, path)
    assert path.read_bytes() == before


@pytest.mark.parametrize('extractor,rows,expected', [
    ('_extract_fleet_size', [{'value': 0}], ['service health metric: 0']),
    ('_extract_velocity', [{'Percentile': 'P50', 'Hours': 0}, {'Percentile': 'P90', 'Hours': 0}], ['0 hrs']),
    ('_extract_throughput', [{'TotalDeploys': 0}], ['0 deploys/7d']),
    ('_extract_incidents', [{'Severity': 0}], ['Sev0:1']),
])
def test_kusto_numeric_zero_is_not_replaced_with_unknown(extractor, rows, expected):
    import work_domain_writers as writers
    values = ' '.join(value for _, value in getattr(writers, extractor)(rows))
    assert all(value in values for value in expected)
    assert '?' not in values


def test_kusto_tenant_breakdown_uses_synthetic_profile(work_config_dir):
    import work_domain_writers as writers
    (work_config_dir / 'user_profile.yaml').write_text(
        'private_overrides:\n  work_fleet_tenant_breakdown:\n'
        '    fields:\n      - {columns: [ExampleUnits], label: example units}\n'
        '      - {columns: [ExtraUnits], label: extra units, optional: true}\n', encoding='utf-8')
    rows = [{'ExampleUnits': 0, 'ExtraUnits': 2}]
    assert '**0 example units, 2 extra units**' in writers._extract_fleet_size(rows)[0][1]


@pytest.mark.parametrize('results', [{}, {'GQ-050': {'rows': [], 'error': 'synthetic failure'}}])
def test_kusto_unavailable_results_cannot_look_complete(monkeypatch, results):
    import sys
    import work_loop
    monkeypatch.setitem(sys.modules, 'kusto_runner', SimpleNamespace(run_refresh_set=lambda: results))
    loop = work_loop.WorkLoop(mode=work_loop.LoopMode.REFRESH)
    loop._run_kusto_metrics()
    assert loop._result.degraded_providers
    assert loop._result.errors
    assert not loop._connector_data.get('kusto')


def test_actual_kusto_loop_preserves_prior_incidents_without_active_query(work, monkeypatch):
    import work_domain_writers as writers
    import work_loop
    monkeypatch.setattr(work_loop, '_WORK_STATE_DIR', work['state'])
    monkeypatch.setattr(writers, 'require_active_installation', lambda _: None)
    loop = work_loop.WorkLoop(mode=work_loop.LoopMode.REFRESH)
    monkeypatch.setattr(loop, '_load_schedule_config', lambda: {})
    loop._connector_data['kusto'] = {'GQ-001': {'rows': [], 'error': None}}
    path = work['state'] / 'work-incidents.md'
    wp.publish_text(path, 'old incident evidence\n', legacy=lambda: pytest.fail('legacy'))
    before = path.read_bytes()
    with wp.session():
        loop._write_domain_files_from_connector_data()
    assert path.read_bytes() == before
    assert any(error.startswith('incidents_writer:') for error in loop._result.errors)


@pytest.mark.parametrize('kind', ['journey', 'visibility'])
def test_evidence_rows_are_idempotent_and_batch_safe(work, monkeypatch, kind):
    import work_domain_writers as writers
    monkeypatch.setattr(writers, 'require_active_installation', lambda _: None)
    if kind == 'journey':
        path = work['state'] / 'work-project-journeys.md'
        append = writers.append_project_journey
        first = {'project': 'Synthetic', 'date': '2026-01', 'milestone': 'first milestone',
                 'evidence': 'synthetic:1', 'impact': 'synthetic'}
        second = {**first, 'milestone': 'second milestone', 'evidence': 'synthetic:2'}
    else:
        path = work['state'] / 'work-people.md'
        append = writers.append_visibility_event
        first = {'date': '2026-01-01', 'stakeholder': 'synthetic', 'event_type': 'replied',
                 'context': 'first milestone', 'source_domain': 'work-comms'}
        second = {**first, 'context': 'second milestone'}
    with wp.session(), wp.batch():
        append(first, path, redact_keywords=[])
        append(second, path, redact_keywords=[])
        append(first, path, redact_keywords=[])
    text = wp.decode(path.read_bytes())
    assert text.count('first milestone') == 1
    assert text.count('second milestone') == 1
    before, before_generation = path.read_bytes(), generation(work)
    append(first, path, redact_keywords=[])
    assert path.read_bytes() == before
    assert generation(work) == before_generation


@pytest.mark.parametrize('existing', [
    '## Synthetic Extended\n\n| Date | Milestone | Evidence | Impact |\n| --- | --- | --- | --- |\n',
    '## Synthetic\n\nnotes\n\n## Other\n\n| Date | Milestone | Evidence | Impact |\n| --- | --- | --- | --- |\n',
])
def test_journey_row_stays_in_exact_project_section(work, monkeypatch, existing):
    import work_domain_writers as writers
    monkeypatch.setattr(writers, 'require_active_installation', lambda _: None)
    path = work['state'] / 'work-project-journeys.md'
    with wp.batch():
        wp.publish_text(path, existing, legacy=lambda: pytest.fail('legacy'))
        writers.append_project_journey(
            {'project': 'Synthetic', 'date': '2026-01', 'milestone': 'new milestone'},
            path, redact_keywords=[],
        )
    text = wp.decode(path.read_bytes())
    section = text.split('## Synthetic\n', 1)[1].split('\n## ', 1)[0]
    assert section.count('new milestone') == 1
    assert text.count('new milestone') == 1


@pytest.mark.parametrize('missing', ['project', 'date', 'milestone'])
def test_journey_cannot_invent_missing_evidence_fields(work, monkeypatch, missing):
    import work_domain_writers as writers
    monkeypatch.setattr(writers, 'require_active_installation', lambda _: None)
    path = work['state'] / 'work-project-journeys.md'
    entry = {'project': 'Synthetic', 'date': '2026-01', 'milestone': 'synthetic milestone'}
    entry.pop(missing)
    with pytest.raises(ValueError, match='project journey'):
        writers.append_project_journey(entry, path, redact_keywords=[])
    assert not path.exists()


def test_journey_rejects_nonobject_before_publication(work, monkeypatch):
    import work_domain_writers as writers
    monkeypatch.setattr(writers, 'require_active_installation', lambda _: None)
    with pytest.raises(ValueError, match='project journey'):
        writers.append_project_journey(None, work['state'] / 'work-project-journeys.md', redact_keywords=[])


@pytest.mark.parametrize('kind', ['journey', 'visibility'])
def test_legacy_evidence_rows_remain_idempotent(tmp_path, monkeypatch, kind):
    import work_domain_writers as writers
    monkeypatch.setenv('ARTHA_LOCAL_DIR', str(tmp_path / 'unenrolled'))
    monkeypatch.setattr(writers, 'require_active_installation', lambda _: None)
    previous = wp.set_protocol_factory(None)
    try:
        path = tmp_path / 'state/work/evidence.md'
        if kind == 'journey':
            append = writers.append_project_journey
            entry = {'project': 'Synthetic', 'date': 'Jan 2026', 'milestone': 'synthetic milestone'}
        else:
            append = writers.append_visibility_event
            entry = {'date': '2026-01-01', 'stakeholder': 'synthetic', 'event_type': 'replied',
                     'context': 'synthetic milestone', 'source_domain': 'work-comms'}
        append(entry, path, redact_keywords=[])
        before, mtime = path.read_bytes(), path.stat().st_mtime_ns
        append(entry, path, redact_keywords=[])
        assert path.read_bytes() == before and path.stat().st_mtime_ns == mtime
        assert path.read_text(encoding='utf-8').count('synthetic milestone') == 1
    finally:
        wp.set_protocol_factory(previous)


def test_ado_journey_preserves_valid_source_month_and_reports_publication_failure(monkeypatch):
    import work_domain_writers as writers
    import work_loop
    loop = work_loop.WorkLoop(mode=work_loop.LoopMode.REFRESH)
    loop._connector_data['ado'] = [{
        'id': '42', 'state': 'done', 'priority': 1, 'title': 'synthetic milestone',
        'iteration_path': 'synthetic', 'changed_date': '2026-01-31T23:30:00-03:00', 'source': 'ado',
    }]
    monkeypatch.setattr(loop, '_load_schedule_config', lambda: {})
    monkeypatch.setattr(writers, 'write_projects_state', Mock())
    append = Mock(side_effect=RuntimeError('synthetic refusal'))
    monkeypatch.setattr(writers, 'append_project_journey', append)
    loop._write_domain_files_from_connector_data()
    assert append.call_args.args[0]['date'] == '2026-01'
    assert loop._result.errors == ['project_journey: synthetic refusal']


@pytest.mark.parametrize('stamp', [None, '', 'invalid'])
def test_ado_journey_missing_source_date_is_not_replaced_with_today(monkeypatch, stamp):
    import work_domain_writers as writers
    import work_loop
    loop = work_loop.WorkLoop(mode=work_loop.LoopMode.REFRESH)
    loop._connector_data['ado'] = [{
        'id': '42', 'state': 'done', 'priority': 1, 'title': 'synthetic milestone',
        'iteration_path': 'synthetic', 'changed_date': stamp, 'source': 'ado',
    }]
    monkeypatch.setattr(loop, '_load_schedule_config', lambda: {})
    monkeypatch.setattr(writers, 'write_projects_state', Mock())
    append = Mock()
    monkeypatch.setattr(writers, 'append_project_journey', append)
    loop._write_domain_files_from_connector_data()
    append.assert_not_called()
    assert any(warning.startswith('project_journey:') for warning in loop._result.warnings)
    assert loop._result.errors == []


@pytest.mark.parametrize('surface,records', [
    ('email', [{'importance': 'high', 'from': 'synthetic@example.com', 'subject': 'synthetic'}]),
    ('calendar', [{'summary': 'synthetic roadmap review', 'attendees': ['synthetic'] * 30}]),
])
def test_refresh_does_not_invent_reply_or_presentation_evidence(monkeypatch, surface, records):
    import work_domain_writers as writers
    import work_loop
    loop = work_loop.WorkLoop(mode=work_loop.LoopMode.REFRESH)
    loop._connector_data[surface] = records
    monkeypatch.setattr(loop, '_load_schedule_config', lambda: {})
    for name in ('write_calendar_state', 'write_boundary_state', 'write_comms_state'):
        monkeypatch.setattr(writers, name, Mock())
    append = Mock()
    monkeypatch.setattr(writers, 'append_visibility_event', append)
    loop._write_domain_files_from_connector_data()
    append.assert_not_called()
    assert loop._result.errors == []


@pytest.mark.parametrize('invalid', [
    None, {}, {'date': None}, {'event_type': None}, {'date': ''},
    {'event_type': ''}, {'date': 'invalid'}, {'date': '20260101'},
    {'event_type': 'unknown'}, {'stakeholder': ''}, {'context': ''},
    {'source_domain': ''}, {'source_domain': 'personal'},
])
def test_visibility_event_requires_explicit_supported_evidence(work, monkeypatch, invalid):
    import work_domain_writers as writers
    monkeypatch.setattr(writers, 'require_active_installation', lambda _: None)
    path = work['state'] / 'work-people.md'
    wp.publish_text(path, '---\ndomain: work\n---\nexisting evidence\n', legacy=lambda: pytest.fail('legacy'))
    before = path.read_bytes()
    event = {'date': '2026-01-01', 'stakeholder': 'synthetic', 'event_type': 'replied',
             'context': 'synthetic explicit evidence', 'source_domain': 'work-comms'}
    if invalid is None:
        event = None
    elif invalid == {}:
        event = {}
    else:
        event.update(invalid)
    with wp.session(), pytest.raises(ValueError, match='visibility event'):
        writers.append_visibility_event(event, path, redact_keywords=[])
    assert path.read_bytes() == before


@pytest.mark.parametrize('event_type', [
    'replied', 'at_mentioned', 'cited_doc', 'invited_to_meeting', 'presented_about',
])
def test_explicit_visibility_event_types_remain_publishable(work, monkeypatch, event_type):
    import work_domain_writers as writers
    monkeypatch.setattr(writers, 'require_active_installation', lambda _: None)
    path = work['state'] / 'work-people.md'
    event = {'date': '2026-01-01', 'stakeholder': 'synthetic', 'event_type': event_type,
             'context': 'synthetic explicit evidence', 'source_domain': 'work-comms'}
    with wp.session():
        writers.append_visibility_event(event, path, redact_keywords=[])
    text = wp.decode(path.read_bytes())
    assert f'| 2026-01-01 | synthetic | {event_type} |' in text
    assert text.count('synthetic explicit evidence') == 1


@pytest.mark.parametrize('background_agent', [False, True])
def test_ado_preflight_remains_independent_of_background_agent(monkeypatch, background_agent):
    import work_loop
    loop = work_loop.WorkLoop()
    monkeypatch.setattr(work_loop.platform, 'system', lambda: 'Windows')
    monkeypatch.setattr(loop, '_check_background_agent_available',
                        lambda: (background_agent, 'synthetic' if background_agent else None))
    for name in ('graph', 'outlook', 'workiq', 'kusto', 'm365_mcp', 'knowledge_hub'):
        monkeypatch.setattr(loop, f'_check_{name}_available', lambda: False)
    calls = []

    def ado():
        calls.append(True)
        return True

    monkeypatch.setattr(loop, '_check_ado_available', ado)
    monkeypatch.setattr(loop, '_compute_state_freshness', lambda: None)
    loop._stage_preflight()
    assert calls == [True]
    assert loop._result.providers.ado is True
    assert loop._result.providers.background_agent is background_agent


def test_work_config_defaults_are_synthetic_and_explicitly_replaceable(work_config_dir):
    import pipeline
    import profile_loader
    from pathlib import Path
    from lib import config_loader, work_connector_router

    machine_config = Path(__file__).resolve().parents[2] / 'config'
    assert profile_loader._PROFILE_PATH.parent != machine_config
    assert work_connector_router._POLICY_PATH.parent != machine_config
    assert pipeline.load_connectors_config() == {'connectors': {}}
    assert config_loader.load_config('user_profile') == {'privacy': {'redact_keywords': []}}
    (work_config_dir / 'user_profile.yaml').write_text(
        'private_overrides:\n  email: sentinel@example.com\n', encoding='utf-8')
    assert config_loader.load_config('user_profile')['private_overrides']['email'] == 'sentinel@example.com'
    (work_config_dir / 'connectors.yaml').write_text(
        'connectors:\n  outlookctl_mail:\n    enabled: true\n', encoding='utf-8')
    assert pipeline.load_connectors_config()['connectors']['outlookctl_mail']['enabled'] is True


def test_enrolled_background_agent_does_not_prevent_direct_ado_fetch(work, monkeypatch):
    import work_loop
    loop = work_loop.WorkLoop(mode=work_loop.LoopMode.REFRESH)
    monkeypatch.setattr(work_loop.platform, 'system', lambda: 'Windows')
    monkeypatch.setattr(loop, '_check_background_agent_available', lambda: (True, 'synthetic'))
    for name in ('graph', 'outlook', 'workiq', 'kusto', 'm365_mcp', 'knowledge_hub'):
        monkeypatch.setattr(loop, f'_check_{name}_available', lambda: False)
    monkeypatch.setattr(loop, '_check_ado_available', lambda: True)
    monkeypatch.setattr(loop, '_compute_state_freshness', lambda: None)
    monkeypatch.setattr(loop, '_load_graph_auth', lambda: {})
    monkeypatch.setattr(loop, '_fire_background_agent_async', lambda: pytest.fail('unconfined background agent started'))
    monkeypatch.setattr(loop, '_fire_knowledge_hub_async', lambda: None)
    monkeypatch.setattr(loop, '_write_mcp_hybrid_line', lambda **kwargs: None)

    def ado():
        loop._connector_data['ado'] = []

    monkeypatch.setattr(loop, '_run_ado', ado)
    loop._stage_preflight()
    with wp.session():
        loop._fetch_parallel()
    assert loop._connector_data == {'ado': []}
    assert 'background_agent' in loop._result.degraded_providers
    assert 'ado_workitems' not in loop._result.degraded_providers
    assert any('background_agent: refused' in error for error in loop._result.errors)


@pytest.mark.parametrize('surface,expected', [
    ('calendar', {'calendar', 'boundary'}), ('ado', {'projects'}), ('missing', set()),
])
def test_complete_empty_calendar_and_ado_are_published(monkeypatch, surface, expected):
    import work_domain_writers as writers
    import work_loop
    loop = work_loop.WorkLoop(mode=work_loop.LoopMode.REFRESH)
    calls = []
    for name, label in (('write_calendar_state', 'calendar'), ('write_boundary_state', 'boundary'),
                        ('write_projects_state', 'projects'), ('write_comms_state', 'comms')):
        def capture(*args, label=label):
            calls.append((label, args[0]))
        monkeypatch.setattr(writers, name, capture)
    monkeypatch.setattr(loop, '_load_schedule_config', lambda: {})
    if surface != 'missing':
        loop._connector_data[surface] = []
    loop._write_domain_files_from_connector_data()
    assert {name for name, _ in calls} == expected
    assert all(records == [] for _, records in calls)
    assert loop._result.errors == []


@pytest.mark.parametrize('surface,stale_field', [('calendar', 'old meeting'), ('ado', 'old work item')])
def test_enrolled_empty_snapshot_follows_native_support(work, monkeypatch, surface, stale_field):
    import work_domain_writers as writers
    import work_loop
    monkeypatch.setattr(work_loop, '_WORK_STATE_DIR', work['state'])
    monkeypatch.setattr(writers, 'require_active_installation', lambda _: None)
    loop = work_loop.WorkLoop(mode=work_loop.LoopMode.REFRESH)
    monkeypatch.setattr(loop, '_load_schedule_config', lambda: {})
    domain = 'work-calendar' if surface == 'calendar' else 'work-projects'
    path = work['state'] / f'{domain}.md'
    wp.publish_text(path, f'---\ndomain: work\n---\n{stale_field}\n', legacy=lambda: pytest.fail('legacy'))
    before = path.read_bytes()
    loop._connector_data[surface] = []
    with wp.session():
        loop._write_domain_files_from_connector_data()
    if os.name == 'nt':
        assert path.read_bytes() != before and stale_field not in wp.decode(path.read_bytes())
        current = work['make']().current()
        assert current['schema'] == 'artha.work-member-history.v1'
        assert current['invalidated'][f'work_state/{domain}.md'] > 2
        assert loop._result.errors == []
    else:
        assert path.read_bytes() == before
        assert generation(work) == 2
        assert any('temporarily paused' in error for error in loop._result.errors)


@pytest.mark.parametrize('surface', ['calendar', 'ado'])
def test_unenrolled_empty_snapshot_removes_stale_rows(legacy_work, monkeypatch, surface):
    import work_domain_writers as writers
    import work_loop
    import yaml
    monkeypatch.setattr(work_loop, '_WORK_STATE_DIR', legacy_work['state'])
    monkeypatch.setattr(writers, 'require_active_installation', lambda _: None)
    loop = work_loop.WorkLoop(mode=work_loop.LoopMode.REFRESH)
    monkeypatch.setattr(loop, '_load_schedule_config', lambda: {})
    domain = 'work-calendar' if surface == 'calendar' else 'work-projects'
    path = legacy_work['state'] / f'{domain}.md'
    path.write_text('---\ndomain: work\n---\nstale synthetic row\n', encoding='utf-8')
    loop._connector_data[surface] = []
    loop._write_domain_files_from_connector_data()
    text = path.read_text(encoding='utf-8')
    assert 'stale synthetic row' not in text
    fm = yaml.safe_load(text.split('---')[1])
    assert fm['meetings_today' if surface == 'calendar' else 'active_count'] == 0
    assert loop._result.errors == []


def test_reasoned_metrics_replace_prior_summary_values(monkeypatch):
    import work_loop
    loop = work_loop.WorkLoop(mode=work_loop.LoopMode.REFRESH)
    loop._result.summary.update({
        'delivery_feasibility_score': 100, 'active_items': 10, 'blocked_items': 0,
        'boundary_score': 40, 'after_hours_count': 3, 'boundary_at_risk': True,
    })
    loop._result.degraded_providers.append('synthetic')
    domains = {
        'work-projects': {'blocked_count': 2, 'active_count': 3},
        'work-calendar': {'hours_today': 8},
        'work-boundary': {'boundary_score': 90, 'after_hours_count': 0},
    }
    monkeypatch.setattr(loop, '_load_domain_frontmatter', lambda name: domains[name])
    loop._stage_reason()
    assert loop._result.summary == {
        'delivery_feasibility_score': 35, 'active_items': 3, 'blocked_items': 2,
        'boundary_score': 90, 'after_hours_count': 0, 'boundary_at_risk': False,
    }
    assert loop._result.errors == []


def test_confirmed_zero_domain_metrics_remain_valid(monkeypatch):
    import work_loop
    loop = work_loop.WorkLoop()
    domains = {
        'work-projects': {'blocked_count': 0, 'active_count': 0},
        'work-calendar': {'hours_today': 0},
        'work-boundary': {'boundary_score': 0, 'after_hours_count': 0},
    }
    monkeypatch.setattr(loop, '_load_domain_frontmatter', lambda name: domains[name])
    loop._stage_reason()
    assert loop._result.summary == {
        'delivery_feasibility_score': 100, 'active_items': 0, 'blocked_items': 0,
        'boundary_score': 0, 'after_hours_count': 0, 'boundary_at_risk': True,
    }
    assert loop._result.errors == []


def test_unexpected_reason_failure_is_visible(monkeypatch):
    import work_loop
    loop = work_loop.WorkLoop()

    def fail(_):
        raise OSError('synthetic unavailable')

    monkeypatch.setattr(loop, '_load_domain_frontmatter', fail)
    loop._stage_reason()
    assert loop._result.errors == ['reason: synthetic unavailable']
    assert 'reason' in loop._result.stages_completed


@pytest.mark.parametrize('bad', [
    {}, {'blocked_count': True, 'active_count': 0},
    {'blocked_count': 0, 'active_count': -1},
    {'blocked_count': 0.5, 'active_count': 1},
])
def test_unavailable_project_metrics_do_not_fabricate_perfect_delivery(monkeypatch, bad):
    import work_loop
    loop = work_loop.WorkLoop()
    loop._result.summary.update({'delivery_feasibility_score': 100, 'active_items': 1, 'blocked_items': 0})
    monkeypatch.setattr(loop, '_load_domain_frontmatter',
                        lambda name: bad if name == 'work-projects' else {'hours_today': 0})
    loop._compute_delivery_feasibility()
    assert not {'delivery_feasibility_score', 'active_items', 'blocked_items'} & loop._result.summary.keys()
    assert any('delivery_feasibility:' in error for error in loop._result.errors)


@pytest.mark.parametrize('hours', [None, True, -1, float('nan'), float('inf'), 'invalid'])
def test_invalid_calendar_metric_is_explicitly_unavailable(monkeypatch, hours):
    import work_loop
    loop = work_loop.WorkLoop()
    monkeypatch.setattr(loop, '_load_domain_frontmatter', lambda name:
                        {'hours_today': hours} if name == 'work-calendar'
                        else {'active_count': 0, 'blocked_count': 0})
    loop._compute_delivery_feasibility()
    assert 'delivery_feasibility_score' not in loop._result.summary
    assert any('delivery_feasibility:' in error for error in loop._result.errors)


@pytest.mark.parametrize('boundary', [
    {}, {'boundary_score': True, 'after_hours_count': 0},
    {'boundary_score': float('nan'), 'after_hours_count': 0},
    {'boundary_score': -1, 'after_hours_count': 0},
    {'boundary_score': 101, 'after_hours_count': 0},
    {'boundary_score': 50}, {'boundary_score': 50, 'after_hours_count': 0.5},
])
def test_unavailable_boundary_does_not_republish_cached_metrics(monkeypatch, boundary):
    import work_loop
    loop = work_loop.WorkLoop()
    loop._result.summary.update({'boundary_score': 100, 'after_hours_count': 0, 'boundary_at_risk': False})
    monkeypatch.setattr(loop, '_load_domain_frontmatter', lambda _: boundary)
    loop._compute_boundary_risk()
    assert not {'boundary_score', 'after_hours_count', 'boundary_at_risk'} & loop._result.summary.keys()
    assert any('boundary_risk:' in error for error in loop._result.errors)


@pytest.mark.parametrize('stamp,expected', [
    ('future', None), ('invalid', None), ('naive', None), ('old', 24), ('offset', 2),
])
def test_domain_freshness_requires_nonfuture_aware_provenance(monkeypatch, stamp, expected):
    from datetime import datetime, timedelta, timezone
    import work_loop
    now = datetime.now(timezone.utc)
    values = {
        'future': (now + timedelta(hours=24)).isoformat(), 'invalid': 'invalid',
        'naive': now.replace(tzinfo=None).isoformat(),
        'old': (now - timedelta(hours=24)).isoformat(),
        'offset': (now - timedelta(hours=2)).astimezone(timezone(timedelta(hours=5, minutes=30))).isoformat(),
    }
    loop = work_loop.WorkLoop()
    monkeypatch.setattr(loop, '_load_domain_frontmatter', lambda _: {'last_updated': values[stamp]})
    loop._compute_domain_freshness()
    assert len(loop._result.domain_freshness) == 8
    assert all(value == expected for value in loop._result.domain_freshness.values())


def _boundary_metrics(**overrides):
    from datetime import datetime, timezone
    state = {'last_updated': datetime.now(timezone.utc).isoformat(),
             'total_hours_today': 6.5, 'after_hours_count': 2,
             'boundary_score': 40, 'focus_availability_pct': 0.0}
    state.update(overrides)
    return state


@pytest.mark.parametrize('score,focus', [(40, 0), (0, 0), (100, 1)])
def test_bridge_normalizes_boundary_scale_and_preserves_zero(tmp_path, monkeypatch, score, focus):
    import json
    import work_loop
    from schemas.bridge_schemas import validate_bridge_artifact
    loop = work_loop.WorkLoop()
    state = _boundary_metrics(boundary_score=score, focus_availability_pct=focus)
    monkeypatch.setattr(loop, '_load_domain_frontmatter', lambda _: state)
    monkeypatch.setattr(work_loop, '_BRIDGE_DIR', tmp_path)
    loop._write_bridge_pulse()
    pulse = json.loads((tmp_path / 'work_load_pulse.json').read_text(encoding='utf-8'))
    validate_bridge_artifact('work_load_pulse', pulse)
    assert pulse['boundary_score'] == score / 100
    assert pulse['focus_availability_score'] == focus
    assert pulse['generated_at'] == state['last_updated']
    assert loop._result.errors == []


@pytest.mark.parametrize('overrides', [
    {'boundary_score': None}, {'boundary_score': True}, {'boundary_score': 101},
    {'boundary_score': -1}, {'focus_availability_pct': 1.1},
    {'focus_availability_pct': float('nan')}, {'total_hours_today': -1},
    {'after_hours_count': 1.5}, {'after_hours_count': True},
    {'last_updated': '2026-03-01T00:00:00Z'},
    {'last_updated': '2999-01-01T00:00:00Z'},
    {'last_updated': '2026-03-01T00:00:00'},
])
def test_invalid_or_stale_boundary_cannot_replace_bridge(tmp_path, monkeypatch, overrides):
    import work_loop
    loop = work_loop.WorkLoop()
    target = tmp_path / 'work_load_pulse.json'
    original = b'synthetic previous pulse'
    target.write_bytes(original)
    state = _boundary_metrics(**overrides)
    monkeypatch.setattr(loop, '_load_domain_frontmatter', lambda _: state)
    monkeypatch.setattr(work_loop, '_BRIDGE_DIR', tmp_path)
    loop._write_bridge_pulse()
    assert target.read_bytes() == original
    assert len(loop._result.errors) == 1
    assert loop._result.errors[0].startswith('work_load_pulse:')


def test_absent_boundary_does_not_create_healthy_bridge(tmp_path, monkeypatch):
    import work_loop
    loop = work_loop.WorkLoop()
    monkeypatch.setattr(loop, '_load_domain_frontmatter', lambda _: {})
    monkeypatch.setattr(work_loop, '_BRIDGE_DIR', tmp_path)
    loop._write_bridge_pulse()
    assert not (tmp_path / 'work_load_pulse.json').exists()
    assert loop._result.errors == []


def test_boundary_data_that_goes_missing_is_an_error(tmp_path, monkeypatch):
    import work_loop
    loop = work_loop.WorkLoop()
    target = tmp_path / 'work_load_pulse.json'
    target.write_bytes(b'synthetic previous pulse')
    monkeypatch.setattr(loop, '_load_domain_frontmatter', lambda _: {})
    monkeypatch.setattr(work_loop, '_BRIDGE_DIR', tmp_path)
    loop._write_bridge_pulse()
    assert target.read_bytes() == b'synthetic previous pulse'
    assert len(loop._result.errors) == 1


@pytest.mark.parametrize('score,focus', [(0.4, 0), (0, 0), (1, 1)])
def test_day_reads_valid_flat_bridge_without_health_defaults(tmp_path, monkeypatch, score, focus):
    from schemas.bridge_schemas import make_work_load_pulse, write_bridge_artifact
    from work import briefing
    bridge = tmp_path / 'state/bridge'
    bridge.mkdir(parents=True)
    pulse = make_work_load_pulse('2026-03-16', 6.5, 2, score, focus)
    write_bridge_artifact(bridge / 'work_load_pulse.json', 'work_load_pulse', pulse)
    monkeypatch.setattr(briefing, '_REPO_ROOT', tmp_path)
    text = briefing.cmd_day()
    assert f'Boundary: {int(score * 100)}/100' in text
    assert 'Meeting load: 6.5h' in text
    assert ('Focus time critically low' in text) is (focus < 0.3)


@pytest.mark.parametrize('kind', [
    'missing_fields', 'extra_field', 'envelope', 'boolean', 'nonfinite', 'naive_time', 'future_time',
])
def test_day_invalid_bridge_is_unavailable_not_healthy(tmp_path, monkeypatch, kind):
    import json
    from schemas.bridge_schemas import make_work_load_pulse
    from work import briefing
    bridge = tmp_path / 'state/bridge'
    bridge.mkdir(parents=True)
    pulse = make_work_load_pulse('2026-03-16', 6.5, 2, 0.4, 0)
    if kind == 'missing_fields':
        pulse.pop('boundary_score')
    elif kind == 'extra_field':
        pulse['last_personal_pipeline_run'] = 'synthetic'
    elif kind == 'envelope':
        pulse = {'payload': pulse}
    elif kind == 'boolean':
        pulse['boundary_score'] = True
    elif kind == 'nonfinite':
        pulse['focus_availability_score'] = float('nan')
    elif kind == 'naive_time':
        pulse['generated_at'] = '2026-03-16T12:00:00'
    else:
        pulse['generated_at'] = '2999-01-01T00:00:00Z'
    (bridge / 'work_load_pulse.json').write_text(json.dumps(pulse), encoding='utf-8')
    monkeypatch.setattr(briefing, '_REPO_ROOT', tmp_path)
    text = briefing.cmd_day()
    assert 'Work pulse unavailable' in text
    assert 'Boundary:' not in text
    assert 'Last catch-up:' not in text


@pytest.mark.parametrize('mode,problem', [
    ('read', None), ('refresh', 'error'), ('refresh', 'degraded'), ('refresh', 'no_data'),
])
def test_work_summary_read_or_incomplete_refresh_preserves_generation(tmp_path, monkeypatch, mode, problem):
    import os
    import work_loop
    summary = tmp_path / 'work-summary.md'
    original = b'---\nlast_updated: "2026-03-01T00:00:00+00:00"\n---\nretained summary\n'
    summary.write_bytes(original)
    os.utime(summary, (1700000000, 1700000000))
    before = summary.stat().st_mtime_ns
    monkeypatch.setattr(work_loop, '_SUMMARY_FILE', summary)
    loop = work_loop.WorkLoop(mode=work_loop.LoopMode(mode))
    loop._connector_data['calendar'] = []
    if problem == 'error':
        loop._result.errors.append('synthetic failure')
    elif problem == 'degraded':
        loop._result.degraded_providers.append('synthetic')
    elif problem == 'no_data':
        loop._connector_data.clear()
    monkeypatch.setattr(wp, 'publish_text', lambda *a, **k: pytest.fail('summary refresh was not complete'))
    loop._write_summary_atomic()
    assert summary.read_bytes() == original
    assert summary.stat().st_mtime_ns == before
    assert loop._result.is_stale is True


@pytest.mark.parametrize('rows', [[], [{'id': 'synthetic'}]])
def test_successful_work_refresh_updates_summary_and_result(tmp_path, monkeypatch, rows):
    import work_loop
    import yaml
    summary = tmp_path / 'work-summary.md'
    monkeypatch.setattr(work_loop, '_SUMMARY_FILE', summary)
    monkeypatch.setattr(wp, 'publish_text', lambda path, text, *, legacy: legacy())
    loop = work_loop.WorkLoop(mode=work_loop.LoopMode.REFRESH)
    loop._connector_data['calendar'] = rows
    loop._result.domains_refreshed = list(work_loop._REQUIRED_REFRESH_DOMAINS)
    loop._result.state_freshness_hours = 90
    loop._write_summary_atomic()
    fm = yaml.safe_load(summary.read_text(encoding='utf-8').split('---')[1])
    assert fm['is_stale'] is False
    assert fm['last_updated']
    assert loop._result.state_freshness_hours == 0
    assert loop._result.is_stale is False
    assert loop._result.summary['last_updated'] == fm['last_updated']


def test_failed_work_summary_publication_does_not_clear_staleness(tmp_path, monkeypatch):
    import work_loop
    monkeypatch.setattr(work_loop, '_SUMMARY_FILE', tmp_path / 'work-summary.md')
    loop = work_loop.WorkLoop(mode=work_loop.LoopMode.REFRESH)
    loop._connector_data['calendar'] = []
    loop._result.domains_refreshed = list(work_loop._REQUIRED_REFRESH_DOMAINS)

    def refused(*args, **kwargs):
        raise wp.WorkPublicationBlocked('synthetic publication refused')

    monkeypatch.setattr(wp, 'publish_text', refused)
    with pytest.raises(wp.WorkPublicationBlocked, match='synthetic'):
        loop._write_summary_atomic()
    assert loop._result.is_stale is True
    assert loop._result.state_freshness_hours is None


def _freshness_loop_paths(work, monkeypatch):
    import work_loop
    state = work['state']
    monkeypatch.setattr(work_loop, '_WORK_STATE_DIR', state)
    monkeypatch.setattr(work_loop, '_SUMMARY_FILE', state / 'work-summary.md')
    monkeypatch.setattr(work_loop, '_BRIDGE_DIR', work['tmp'] / 'bridge')
    monkeypatch.setattr(work_loop, '_AUDIT_FILE', state / 'work-audit.md')
    monkeypatch.setattr(work_loop, '_METRICS_FILE', state / 'eval' / 'work-metrics.json')
    monkeypatch.setattr(work_loop.WorkLoop, '_stage_audit', lambda *a, **k: None)
    monkeypatch.setattr(work_loop.WorkLoop, '_stage_learn_async', lambda self: None)
    monkeypatch.setattr(work_loop.WorkLoop, '_write_bridge_pulse', lambda self: None)
    monkeypatch.setattr(work_loop.WorkLoop, '_check_kusto_available', lambda self: False)
    monkeypatch.setattr(work_loop.WorkLoop, '_check_m365_mcp_available', lambda self: False)
    monkeypatch.setattr(work_loop.WorkLoop, '_check_knowledge_hub_available', lambda self: False)
    monkeypatch.setattr(work_loop.WorkLoop, '_check_background_agent_available', lambda self: (False, ''))
    monkeypatch.setattr(work_loop.WorkLoop, '_check_outlook_available', lambda self: False)
    monkeypatch.setattr(work_loop.WorkLoop, '_check_graph_available', lambda self: False)
    monkeypatch.setattr(work_loop.WorkLoop, '_check_ado_available', lambda self: False)
    monkeypatch.setattr(work_loop.WorkLoop, '_check_workiq_available', lambda self: False)
    monkeypatch.setattr(work_loop.WorkLoop, '_fire_knowledge_hub_async', lambda self: None)
    return state


@pytest.mark.parametrize(("case", "code", "first_line", "files"), [
    ("full", 0, "SAVED: calendar, messages, projects, boundary.", {"calendar", "comms", "projects", "boundary"}),
    ("source down", 1, "NOT SAVED: projects. SAVED: calendar, messages, boundary. Reason: project source: offline",
     {"calendar", "comms", "boundary"}),
    ("policy missing", 1, "NOT SAVED: calendar, messages, projects. Reason: "
     "privacy.redact_keywords is missing in config/user_profile.yaml",
     set()),
    ("publication refused", 1, "NOT SAVED: calendar, messages, projects. Reason: refused by Work publication:",
     set()),
])
def test_refresh_first_line_matches_published_domains(
    work, work_config_dir, monkeypatch, capsys, case, code, first_line, files,
):
    import work_loop
    from work import live_sources, work_map

    _freshness_loop_paths(work, monkeypatch)

    def fetch(self):
        if case == "policy missing":
            pytest.fail("provider fetch started without a redaction policy")
        self._connector_data.update(calendar=[], email=[])
        if case == "source down":
            self._result.errors.append("project source: offline")
        else:
            self._connector_data["ado"] = []

    if case == "policy missing":
        (work_config_dir / 'user_profile.yaml').write_text('privacy: {}\n', encoding='utf-8')
        monkeypatch.setitem(sys.modules, "work.addon_question_link", SimpleNamespace(
            refresh=lambda *_: pytest.fail("question link started without a redaction policy")))
    if case == "publication refused":
        def refuse():
            raise wp.WorkPublicationBlocked("synthetic refusal")
        monkeypatch.setattr(wp, "session", refuse)

    monkeypatch.setattr(work_loop.WorkLoop, "_fetch_parallel", fetch)
    monkeypatch.setattr(work_loop, "_render_refresh_briefing", lambda *a: "Synthetic briefing")
    def refresh_map(*_):
        if case == "policy missing":
            pytest.fail("map fetch started without a redaction policy")
        return "Synthetic map status"

    monkeypatch.setattr(work_map, "refresh", refresh_map)
    monkeypatch.setattr(work_map, "load", lambda *_: {})
    monkeypatch.setattr(work_map, "failing", lambda *_: [])
    monkeypatch.setattr(live_sources, "questions", lambda *_: "")
    assert work_loop.main(["--mode", "refresh"]) == code
    actual = capsys.readouterr().out.splitlines()[0]
    if case == "policy missing":
        assert actual == first_line
    else:
        assert actual.startswith(first_line)
    members = work["make"]().current()["members"]
    assert {name for name in ("calendar", "comms", "projects", "boundary")
            if f"work_state/work-{name}.md" in members} == files


def test_optional_failure_does_not_block_summary_and_read_renders_briefing(work, monkeypatch, capsys):
    import work_loop
    from work import helpers
    state = _freshness_loop_paths(work, monkeypatch)
    def fetch(self):
        self._connector_data.update({'calendar': [], 'email': [], 'ado': [{
            'id': '42', 'state': 'Active', 'priority': 1, 'title': 'Synthetic', 'tags': 'blocked',
        }]})
        self._result.errors.append('background_agent: tracker failed: timeout')
        self._result.degraded_providers.append('background_agent')
    monkeypatch.setattr(work_loop.WorkLoop, '_fetch_parallel', fetch)
    assert work_loop.main(['--mode', 'refresh', '--state-dir', str(state)]) == 0
    assert 'work-summary.md' in {p.name for p in state.iterdir()}
    assert 'work_state/work-summary.md' in work['make']().current()['members']
    assert helpers._read_frontmatter(state / 'work-summary.md')['last_updated']
    capsys.readouterr()
    assert work_loop.main(['--mode', 'read', '--state-dir', str(state)]) == 0
    output = capsys.readouterr()
    assert 'WORK OS' in output.out
    assert 'work data is stale (unknown)' not in output.out
    assert 'summary: 0m ago' in output.out
    assert 'Work data is stale' not in output.err


def test_program_unavailable_is_named_from_journaled_summary(work, monkeypatch):
    from work import helpers
    state = work['state']
    monkeypatch.setattr(helpers, '_WORK_STATE_DIR', state)
    summary = state / 'work-summary.md'
    wp.publish_text(summary, '---\nproviders_used: []\n---\nsynthetic\n',
                    legacy=lambda: pytest.fail('legacy write'))
    assert 'Program metrics unavailable: Kusto provider unavailable' in helpers._program_staleness_advisory()
    program = state / 'program-structure.md'
    wp.publish_text(program, '---\ntitle: synthetic\n---\nsynthetic program\n',
                    legacy=lambda: pytest.fail('legacy write'))
    assert 'Kusto provider unavailable' in helpers._program_staleness_advisory()


def test_program_label_and_stem_use_synthetic_profile(tmp_path, monkeypatch, work_config_dir):
    from work import helpers
    (work_config_dir / 'user_profile.yaml').write_text(
        'private_overrides:\n  program_structure_stem: example-program-structure\n'
        '  work_program_label: Example Program\n', encoding='utf-8')
    monkeypatch.setattr(helpers, '_WORK_STATE_DIR', tmp_path)
    (tmp_path / 'work-summary.md').write_text('---\nproviders_used: []\n---\n', encoding='utf-8')
    assert helpers._program_structure_filename() == 'example-program-structure.md'
    assert 'Example Program metrics unavailable:' in helpers._program_staleness_advisory()


def test_journaled_program_freshness_is_read(work, monkeypatch):
    from datetime import datetime, timezone
    from work import helpers
    state = work['state']
    monkeypatch.setattr(helpers, '_WORK_STATE_DIR', state)
    program = state / 'program-structure.md'
    stamp = datetime.now(timezone.utc).isoformat()
    wp.publish_text(program, f'---\nlast_updated: "{stamp}"\n---\nsynthetic program\n',
                    legacy=lambda: pytest.fail('legacy write'))
    assert helpers._program_staleness_hours() < 1
    assert helpers._program_staleness_advisory() == ''


def test_journaled_summary_missing_and_stale_are_distinct(work, monkeypatch):
    from work import helpers
    state = work['state']
    monkeypatch.setattr(helpers, '_WORK_STATE_DIR', state)
    summary = state / 'work-summary.md'
    assert 'freshness is unknown' in helpers._staleness_header(helpers._read_frontmatter(summary))
    wp.publish_text(summary, '---\nlast_updated: "2026-01-01T00:00:00Z"\n---\nold\n',
                    legacy=lambda: pytest.fail('legacy write'))
    banner = helpers._staleness_header(helpers._read_frontmatter(summary))
    assert 'stale' in banner and 'unknown' not in banner


def test_failed_refresh_keeps_prior_summary_and_read_reports_stale(work, monkeypatch, capsys):
    import work_loop
    state = _freshness_loop_paths(work, monkeypatch)
    summary = state / 'work-summary.md'
    original = '---\nlast_updated: "2026-01-01T00:00:00Z"\n---\nprior synthetic summary\n'
    wp.publish_text(summary, original, legacy=lambda: pytest.fail('legacy write'))
    def fetch(self):
        self._connector_data['calendar'] = []
        self._result.errors.append('ado_workitems: timeout')
        self._result.degraded_providers.append('ado_workitems')
    monkeypatch.setattr(work_loop.WorkLoop, '_fetch_parallel', fetch)
    assert work_loop.main(['--mode', 'refresh', '--state-dir', str(state), '--quiet']) == 1
    assert wp.decode(wp.read_bytes(summary)) == original
    capsys.readouterr()
    assert work_loop.main(['--mode', 'read', '--state-dir', str(state)]) == 0
    output = capsys.readouterr()
    assert 'Work data is stale' in output.err
    assert 'WORK OS' not in output.out


@pytest.mark.parametrize('stamp,expected', [
    ('2026-03-14T12:00:00+00:00', 48),
    ('2026-03-14T09:00:00-03:00', 48),
    ('2026-03-14T12:00:00Z', 48),
    ('2026-03-14T12:00:00', None),
    ('2026-03-14', None),
    ('2026-03-17T00:00:00Z', None),
    ('invalid', None),
    (None, None),
])
def test_work_freshness_uses_provenance_not_filesystem_mtime(tmp_path, monkeypatch, stamp, expected):
    import os
    from datetime import datetime, timezone
    import work_loop
    import yaml

    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return datetime(2026, 3, 16, 12, tzinfo=timezone.utc)

    summary = tmp_path / 'work-summary.md'
    summary.write_text('---\n' + yaml.safe_dump({'last_updated': stamp}) + '---\n', encoding='utf-8')
    os.utime(summary, (1700000000, 1700000000))
    monkeypatch.setattr(work_loop, '_SUMMARY_FILE', summary)
    monkeypatch.setattr(work_loop, 'datetime', Clock)
    assert work_loop.WorkLoop()._compute_state_freshness() == expected


def test_missing_work_summary_has_unknown_freshness(tmp_path, monkeypatch):
    import work_loop
    monkeypatch.setattr(work_loop, '_SUMMARY_FILE', tmp_path / 'missing.md')
    assert work_loop.WorkLoop()._compute_state_freshness() is None


@pytest.mark.parametrize('has_records', [False, True])
def test_work_provider_side_effect_success_is_not_degraded(monkeypatch, has_records):
    import work_loop
    loop = work_loop.WorkLoop()

    def provider():
        if has_records:
            loop._connector_data['calendar'] = [{'id': 'synthetic'}]

    loop._run_provider_safe('synthetic', provider)
    assert loop._result.errors == []
    assert loop._result.degraded_providers == []


@pytest.mark.parametrize('status,expected_calls', [(400, 1), (401, 1), (403, 1), (429, 1), (500, 2), (503, 2)])
def test_work_provider_http_retry_classification(monkeypatch, status, expected_calls):
    from urllib.error import HTTPError
    import work_loop
    loop = work_loop.WorkLoop()
    calls = []
    waits = []
    monkeypatch.setattr(work_loop.time, 'sleep', waits.append)

    def provider():
        calls.append(True)
        raise HTTPError('https://example.invalid', status, 'synthetic', {}, None)

    loop._run_provider_safe('synthetic', provider)
    assert len(calls) == expected_calls
    assert len(waits) == expected_calls - 1
    assert loop._result.degraded_providers == ['synthetic']
    assert len(loop._result.errors) == 1


def test_work_provider_recovered_transient_error_is_complete(monkeypatch):
    import work_loop
    loop = work_loop.WorkLoop()
    calls = []
    monkeypatch.setattr(work_loop.time, 'sleep', lambda _: None)

    def provider():
        calls.append(True)
        if len(calls) == 1:
            raise TimeoutError('synthetic timeout')
        loop._connector_data['calendar'] = [{'id': 'synthetic'}]

    loop._run_provider_safe('synthetic', provider)
    assert len(calls) == 2
    assert loop._result.errors == []
    assert loop._result.degraded_providers == []


def _isolated_workiq_breaker(tmp_path, monkeypatch):
    from lib import workiq_circuit_breaker as breaker
    for attribute, name in (
        ('_STATE_FILE', 'breaker.json'),
        ('_LOCK_FILE', 'breaker.lock'),
        ('_TMP_FILE', 'breaker.json.tmp'),
    ):
        monkeypatch.setattr(breaker, attribute, tmp_path / name)
    clock = [1000.0]
    monkeypatch.setattr(breaker, 'time', SimpleNamespace(time=lambda: clock[0]))
    return breaker, clock


@pytest.mark.parametrize('prior_failures', [0, 1, 2])
def test_real_workiq_breaker_unverified_outcome_preserves_failure_count(tmp_path, monkeypatch, prior_failures):
    breaker, _ = _isolated_workiq_breaker(tmp_path, monkeypatch)
    for _ in range(prior_failures):
        breaker.record_failure(error='synthetic failure')
    before = breaker.get_state()
    assert callable(getattr(breaker, 'record_incomplete', None))

    breaker.record_incomplete()

    assert breaker.get_state() == before
    assert breaker.should_attempt() == (True, False)


def test_real_workiq_breaker_unverified_probe_reopens_without_reset(tmp_path, monkeypatch):
    breaker, clock = _isolated_workiq_breaker(tmp_path, monkeypatch)
    for _ in range(breaker.FAILURE_THRESHOLD):
        breaker.record_failure(error='synthetic failure')
    clock[0] += breaker.PROBE_INTERVAL_S
    assert breaker.should_attempt() == (True, True)
    before = breaker.get_state()
    assert breaker._LOCK_FILE.exists()
    assert callable(getattr(breaker, 'record_incomplete', None))

    breaker.record_incomplete(is_probe=True)

    after = breaker.get_state()
    assert after['state'] == breaker.BreakerState.OPEN
    assert after['failure_count'] == before['failure_count']
    assert after['last_failure_at'] == before['last_failure_at']
    assert after['last_success_at'] == before['last_success_at']
    assert after['last_opened_at'] == clock[0]
    assert not breaker._LOCK_FILE.exists()
    assert breaker.should_attempt() == (False, False)
    clock[0] += breaker.PROBE_INTERVAL_S
    assert breaker.should_attempt() == (True, True)
    breaker.record_incomplete(is_probe=True)
    assert not breaker._LOCK_FILE.exists()


def _synthetic_workiq(monkeypatch, *, attempt=True, is_probe=False):
    import sys
    import pipeline
    import work_loop
    success, failure, incomplete = Mock(), Mock(), Mock()
    monkeypatch.setitem(sys.modules, 'lib.workiq_circuit_breaker', SimpleNamespace(
        should_attempt=lambda: (attempt, is_probe),
        record_success=success, record_failure=failure, record_incomplete=incomplete,
    ))
    monkeypatch.setattr(pipeline, 'load_connectors_config', lambda: {})
    monkeypatch.setattr(pipeline, 'fetch_single',
                        lambda *a, **k: pytest.fail('structured WorkIQ fetch was invoked'))
    loop = work_loop.WorkLoop()
    monkeypatch.setattr(loop, '_write_mcp_hybrid_line', lambda **kwargs: None)
    return loop, success, failure, incomplete


@pytest.mark.parametrize('failed_mode', ['calendar', 'email', 'teams'])
def test_workiq_partial_failure_keeps_other_display_blocks(monkeypatch, failed_mode):
    import pipeline
    loop, success, failure, incomplete = _synthetic_workiq(monkeypatch, is_probe=True)

    def fetch(cfg, **kwargs):
        if kwargs['mode'] == failed_mode:
            return None, 0.0, 'synthetic scope failure'
        return {'status': 'summary', 'content': 'synthetic display summary'}, 0.0, None

    monkeypatch.setattr(pipeline, 'fetch_workiq_display', fetch, raising=False)
    loop._run_provider_safe('workiq_bridge', loop._run_workiq)
    success.assert_not_called()
    failure.assert_called_once()
    incomplete.assert_not_called()
    assert failure.call_args.kwargs['is_probe'] is True
    assert loop._result.degraded_providers == ['workiq_bridge']
    assert len(loop._result.errors) == 1
    assert failed_mode in loop._result.errors[0]
    assert failed_mode in ' '.join(loop._result.workiq_gaps)
    assert len(loop._result.workiq_blocks) == 2
    assert loop._connector_data == {}


def test_workiq_open_breaker_skip_is_degraded_without_probe(monkeypatch):
    import pipeline
    loop, success, failure, incomplete = _synthetic_workiq(monkeypatch, attempt=False)
    fetch = Mock()
    monkeypatch.setattr(pipeline, 'fetch_workiq_display', fetch, raising=False)
    loop._run_provider_safe('workiq_bridge', loop._run_workiq)
    fetch.assert_not_called()
    assert loop._result.degraded_providers == ['workiq_bridge']
    assert any('circuit breaker' in error for error in loop._result.errors)
    assert hasattr(loop._result, 'workiq_gaps')
    assert any('circuit breaker' in gap for gap in loop._result.workiq_gaps)
    success.assert_not_called()
    failure.assert_not_called()
    incomplete.assert_not_called()


def test_workiq_all_mode_failures_remain_visible(monkeypatch):
    import pipeline
    loop, success, failure, incomplete = _synthetic_workiq(monkeypatch)
    monkeypatch.setattr(pipeline, 'fetch_workiq_display',
                        lambda *a, **k: (None, 0.0, 'synthetic unavailable'), raising=False)
    loop._run_provider_safe('workiq_bridge', loop._run_workiq)
    assert loop._result.degraded_providers == ['workiq_bridge']
    assert len(loop._result.errors) == 3
    assert all(any(mode in error for error in loop._result.errors) for mode in ('calendar', 'email', 'teams'))
    assert len(loop._result.workiq_gaps) == 3
    assert loop._result.workiq_blocks == [] and loop._connector_data == {}
    success.assert_not_called()
    failure.assert_called_once()
    incomplete.assert_not_called()


def test_workiq_exceptions_do_not_expose_provider_text(monkeypatch, caplog):
    import pipeline
    loop, success, failure, incomplete = _synthetic_workiq(monkeypatch)
    secret = 'synthetic-sensitive-provider-text'
    monkeypatch.setattr(pipeline, 'fetch_workiq_display',
                        Mock(side_effect=RuntimeError(secret)), raising=False)

    loop._run_provider_safe('workiq_bridge', loop._run_workiq)

    assert loop._result.errors and loop._result.workiq_gaps
    assert secret not in str(loop._result.errors)
    assert secret not in str(loop._result.workiq_gaps)
    assert secret not in caplog.text
    success.assert_not_called()
    failure.assert_called_once()
    incomplete.assert_not_called()


@pytest.mark.parametrize('outcome', ['summary', 'empty', 'partial', 'truncated', 'invalid', 'exception'])
def test_workiq_outcome_status_and_breaker_agree(monkeypatch, outcome):
    import pipeline
    loop, success, failure, incomplete = _synthetic_workiq(monkeypatch)

    def fetch(*args, **kwargs):
        if outcome == 'exception':
            raise RuntimeError('synthetic query failed')
        if outcome == 'invalid':
            return {'status': 'summary', 'content': ' '}, 0.0, None
        return {'status': outcome, 'content': 'synthetic display'}, 0.0, None

    monkeypatch.setattr(pipeline, 'fetch_workiq_display', fetch, raising=False)
    loop._run_provider_safe('workiq_bridge', loop._run_workiq)
    if outcome in ('summary', 'empty'):
        assert loop._result.degraded_providers == []
        assert loop._result.errors == []
        assert len(loop._result.workiq_blocks) == 3
    else:
        assert loop._result.degraded_providers == ['workiq_bridge']
        assert loop._result.errors
        if outcome in ('partial', 'truncated'):
            assert len(loop._result.workiq_blocks) == 3
            assert all(any(outcome in gap.lower() for gap in block.gaps)
                       for block in loop._result.workiq_blocks)
    assert all(block.coverage == 'unverified' and block.gaps for block in loop._result.workiq_blocks)
    assert loop._connector_data == {}
    success.assert_not_called()
    if outcome in ('summary', 'empty'):
        failure.assert_not_called()
        incomplete.assert_called_once()
    else:
        failure.assert_called_once()
        incomplete.assert_not_called()


@pytest.mark.parametrize('field,value', [
    ('surface', 'people'), ('surface', ' calendar '), ('surface', 123),
    ('content', '  '), ('content', 123), ('status', 'complete'),
    ('coverage', 'verified'), ('gaps', []), ('gaps', [' ']),
    ('gaps', [None]), ('gaps', 'unverified'),
])
def test_workiq_display_schema_rejects_invalid_values(field, value):
    from schemas.briefing_block import validate_briefing_block
    payload = {
        'surface': 'calendar', 'content': 'synthetic summary', 'status': 'summary',
        'coverage': 'unverified', 'gaps': ['Source coverage is unverified.'],
    }
    payload[field] = value
    assert validate_briefing_block(payload) is None


def test_generic_briefing_block_validation_keeps_legacy_coercion():
    from schemas.briefing_block import validate_briefing_block
    block = validate_briefing_block({'surface': 'synthetic', 'content': 123})
    assert block is not None
    assert block.surface == 'synthetic' and block.content == '123'


@pytest.mark.parametrize('flash,all_clear', [(False, False), (True, False), (False, True)])
def test_work_briefing_displays_same_refresh_blocks_and_gaps(monkeypatch, flash, all_clear):
    from inspect import signature
    from schemas.briefing_block import validate_briefing_block
    from work import briefing
    assert {'workiq_blocks', 'workiq_gaps'} <= set(signature(briefing.cmd_work).parameters)
    monkeypatch.setattr(briefing, '_read_frontmatter', lambda path: {})
    monkeypatch.setattr(briefing, '_read_body', lambda path: '')
    monkeypatch.setattr(briefing, '_load_profile', lambda: {})
    monkeypatch.setattr(briefing, '_pre_answer_quality_gate', lambda sections: (None, {}))
    monkeypatch.setattr(briefing, '_staleness_header', lambda *args, **kwargs: '')
    monkeypatch.setattr(briefing, '_freshness_footer', lambda *args, **kwargs: '')
    monkeypatch.setattr(briefing, 'reflect_status_footer', lambda *args, **kwargs: '')
    monkeypatch.setattr(briefing, '_build_briefing_config', lambda *args, **kwargs: briefing.WorkBriefingConfig(
        flash_mode=flash, all_clear=all_clear))
    blocks = [
        validate_briefing_block({
            'surface': 'calendar', 'content': 'synthetic display summary', 'status': 'summary',
            'coverage': 'unverified', 'gaps': ['Source coverage is unverified.'],
        }),
        validate_briefing_block({
            'surface': 'email', 'content': 'Provider reports no matching email', 'status': 'empty',
            'coverage': 'unverified', 'gaps': ['Source coverage is unverified.'],
        }),
        validate_briefing_block({
            'surface': 'teams', 'content': 'synthetic partial summary', 'status': 'partial',
            'coverage': 'unverified', 'gaps': ['Provider reported partial results.'],
        }),
    ]
    text = briefing.cmd_work(workiq_blocks=blocks, workiq_gaps=['email: synthetic failure'])
    assert text.count('synthetic display summary') == 1
    assert 'Provider reports no matching email' in text
    assert 'synthetic partial summary' in text
    assert 'unverified' in text.lower() and 'partial' in text.lower()
    assert 'email: synthetic failure' in text


@pytest.mark.parametrize('quiet', [False, True])
def test_refresh_displays_in_memory_blocks_with_requested_state_directory(
    tmp_path, monkeypatch, capsys, quiet
):
    from pathlib import Path
    from schemas.briefing_block import validate_briefing_block
    from work import briefing, helpers
    import work_loop

    selected, other = tmp_path / 'selected', tmp_path / 'other'
    selected.mkdir()
    other.mkdir()
    for path, meetings in ((selected, 4), (other, 99)):
        (path / 'work-summary.md').write_text('---\nblocked_items: 1\n---\n', encoding='utf-8')
        (path / 'work-calendar.md').write_text(
            f'---\nmeetings_today: {meetings}\n---\n', encoding='utf-8'
        )
        (path / 'program-structure.md').write_text(
            '---\nlast_updated: "2000-01-01T00:00:00Z"\n---\nsynthetic\n', encoding='utf-8'
        )
    before = {p.name: p.read_bytes() for p in selected.iterdir()}
    block = validate_briefing_block({
        'surface': 'calendar', 'content': 'synthetic-memory-only-marker', 'status': 'summary',
        'coverage': 'unverified', 'gaps': ['Source coverage is unverified.'],
    })
    assert block is not None
    reads = []
    original_read = Path.read_text

    def track_read(path, *args, **kwargs):
        if path.is_relative_to(other):
            reads.append(path.name)
        return original_read(path, *args, **kwargs)

    def run(loop):
        loop._result.stages_completed.append('fetch')
        loop._result.domains_refreshed.extend(['calendar', 'comms', 'projects'])
        loop._result.workiq_blocks = [block]
        loop._result.workiq_gaps = ['email: synthetic unavailable']
        return loop._result

    monkeypatch.setattr(Path, 'read_text', track_read)
    monkeypatch.setattr(work_loop, '_WORK_STATE_DIR', other)
    monkeypatch.setattr(briefing, '_WORK_STATE_DIR', other)
    monkeypatch.setattr(helpers, '_WORK_STATE_DIR', other)
    monkeypatch.setattr(briefing, '_load_profile', lambda: {})
    monkeypatch.setattr(briefing, '_pre_answer_quality_gate', lambda sections: (None, {}))
    monkeypatch.setattr(work_loop.WorkLoop, 'run', run)
    args = ['--mode', 'refresh', '--state-dir', str(selected)]
    if quiet:
        args.append('--quiet')

    assert work_loop.main(args) == 0
    captured = capsys.readouterr()
    if quiet:
        assert captured.out == '' and captured.err == ''
    else:
        assert 'synthetic-memory-only-marker' in captured.out
        assert 'email: synthetic unavailable' in captured.out
        assert '4 meetings' in captured.out and '99 meetings' not in captured.out
    assert reads == []
    assert {p.name: p.read_bytes() for p in selected.iterdir() if p.is_file()} == before
    assert [p.name for p in selected.iterdir() if p.is_dir()] == []
    assert not any('synthetic-memory-only-marker' in original_read(p, encoding='utf-8')
                   for p in selected.rglob('*.md'))


def test_workiq_display_data_never_reaches_structured_domain_writers(work, monkeypatch):
    import pipeline
    import work_domain_writers as writers
    import work_loop
    loop, _, _, _ = _synthetic_workiq(monkeypatch)
    loop.mode = work_loop.LoopMode.REFRESH
    monkeypatch.setattr(pipeline, 'fetch_workiq_display', lambda *a, **k: (
        {'status': 'summary', 'content': 'synthetic-display-only-marker'}, 0.0, None), raising=False)
    monkeypatch.setattr(writers, 'require_active_installation', lambda _: None)
    monkeypatch.setattr(loop, '_load_schedule_config', lambda: {})
    monkeypatch.setattr(work_loop, '_WORK_STATE_DIR', work['state'])
    loop._run_workiq()
    with wp.session():
        loop._write_domain_files_from_connector_data()
    for path in work['state'].glob('*.md'):
        assert 'synthetic-display-only-marker' not in wp.decode(path.read_bytes())
    assert 'synthetic-display-only-marker' not in str(loop._connector_data)


def test_workiq_unverified_data_does_not_suppress_structured_calendar(work, monkeypatch):
    import pipeline
    import work_domain_writers as writers
    import work_loop
    loop, _, _, _ = _synthetic_workiq(monkeypatch)
    structured = [{'id': 'synthetic-provider-event'}]
    loop._connector_data['calendar'] = structured
    monkeypatch.setattr(pipeline, 'fetch_workiq_display', lambda *a, **k: (
        {'status': 'summary', 'content': 'synthetic-display-only-marker'}, 0.0, None), raising=False)
    monkeypatch.setattr(loop, '_load_schedule_config', lambda: {})
    monkeypatch.setattr(work_loop, '_WORK_STATE_DIR', work['state'])
    calendar, boundary = Mock(), Mock()
    monkeypatch.setattr(writers, 'write_calendar_state', calendar)
    monkeypatch.setattr(writers, 'write_boundary_state', boundary)

    loop._run_workiq()
    loop._write_domain_files_from_connector_data()

    assert calendar.call_args.args[0] == structured
    assert boundary.call_args.args[0] == structured
    assert 'synthetic-display-only-marker' not in str(loop._connector_data)
    assert loop._result.degraded_providers == []


@pytest.mark.parametrize('result,degraded', [
    ({'surface': 'synthetic', 'content': 'synthetic'}, False),
    ({'surface': 'synthetic', 'content': ''}, True),
])
def test_work_provider_existing_block_validation_is_preserved(result, degraded):
    import work_loop
    loop = work_loop.WorkLoop()
    loop._run_provider_safe('synthetic', lambda: result)
    assert loop._result.degraded_providers == (['synthetic'] if degraded else [])


@pytest.mark.parametrize('exception,calls', [(RuntimeError, 1), (OSError, 2)])
def test_work_provider_exhausted_failure_remains_explicit(monkeypatch, exception, calls):
    import work_loop
    loop = work_loop.WorkLoop()
    attempts = []
    monkeypatch.setattr(work_loop.time, 'sleep', lambda _: None)

    def provider():
        attempts.append(True)
        raise exception('synthetic failure')

    loop._run_provider_safe('synthetic', provider)
    assert len(attempts) == calls
    assert loop._result.degraded_providers == ['synthetic']
    assert loop._result.errors == ['synthetic: synthetic failure']


def test_kusto_failure_is_degraded_even_when_provider_handles_exception(monkeypatch):
    import sys
    import work_loop
    loop = work_loop.WorkLoop()

    def fail():
        raise RuntimeError('synthetic unavailable')

    monkeypatch.setitem(sys.modules, 'kusto_runner', SimpleNamespace(run_refresh_set=fail))
    loop._run_provider_safe('kusto_metrics', loop._run_kusto_metrics)
    assert loop._result.degraded_providers == ['kusto_metrics']
    assert loop._result.errors == ['kusto_metrics: synthetic unavailable']


def test_work_ado_refresh_loads_configured_authentication(monkeypatch, tmp_path):
    import yaml
    import pipeline
    import work_loop

    config = {'connectors': {'ado_workitems': {
        'enabled': True, 'ownership': 'work', 'auth': {'method': 'az_cli'},
        'fetch': {'handler': 'connectors.ado_workitems'},
    }}}
    registry = tmp_path / 'connectors.yaml'
    registry.write_text(yaml.safe_dump(config), encoding='utf-8')
    monkeypatch.setattr(pipeline, '_CONNECTORS_YAML', registry)
    loaded = []
    records = [{'id': '42', 'source': 'ado_workitems', 'date_iso': '2026-03-01',
                'title': 'Synthetic work item'}]

    def auth(connector, **kwargs):
        loaded.append(connector['auth']['method'])
        assert 'deadline' in kwargs
        return {'method': 'az_cli', 'access_token': 'synthetic'}

    def fetch(**kwargs):
        assert kwargs['auth_context'] == {'method': 'az_cli', 'access_token': 'synthetic'}
        return iter(records)

    monkeypatch.setattr(pipeline, 'load_auth_context', auth)
    monkeypatch.setattr(pipeline, '_load_handler', lambda _: SimpleNamespace(fetch=fetch))
    monkeypatch.setattr(pipeline, 'with_retry', lambda call, **kwargs: call())
    loop = work_loop.WorkLoop()
    monkeypatch.setattr(loop, '_load_ado_config', lambda: {})
    loop._run_provider_safe('ado_workitems', loop._run_ado)
    assert loaded == ['az_cli']
    assert loop._connector_data['ado'] == records
    assert loop._result.errors == []
    assert loop._result.degraded_providers == []


def test_work_ado_auth_failure_cannot_publish_empty_success(monkeypatch, tmp_path):
    import yaml
    import pipeline
    import work_loop

    config = {'connectors': {'ado_workitems': {
        'enabled': True, 'ownership': 'work', 'auth': {'method': 'az_cli'},
        'fetch': {'handler': 'connectors.ado_workitems'},
    }}}
    registry = tmp_path / 'connectors.yaml'
    registry.write_text(yaml.safe_dump(config), encoding='utf-8')
    monkeypatch.setattr(pipeline, '_CONNECTORS_YAML', registry)

    def unavailable(connector, **kwargs):
        raise RuntimeError('synthetic expired session')

    monkeypatch.setattr(pipeline, 'load_auth_context', unavailable)
    monkeypatch.setattr(pipeline, '_load_handler',
                        lambda _: SimpleNamespace(fetch=lambda **kwargs: iter(())))
    loop = work_loop.WorkLoop()
    monkeypatch.setattr(loop, '_load_ado_config', lambda: {})
    with pytest.raises(RuntimeError, match='synthetic expired session'):
        loop._run_ado()
    assert loop._connector_data == {}


class Backend:
    def __init__(self):
        self.values = {}

    def get_password(self, service, account):
        return self.values.get((service, account))

    def set_password(self, service, account, value):
        self.values[service, account] = value


def _work_fixture(tmp_path, monkeypatch, *, enrolled):
    from _work_synthetic import install_synthetic_work_creation
    install_synthetic_work_creation(monkeypatch)
    local, repo = tmp_path / 'local', tmp_path / 'repo'
    monkeypatch.setenv('ARTHA_LOCAL_DIR', str(local))
    state = repo / 'state/work'
    state.mkdir(parents=True)
    (local / 'work').mkdir(parents=True)
    backend = Backend()
    make = lambda: for_installation(repo, local, backend=backend, native_identity=lambda: dict(IDENTITY))
    previous = wp.set_protocol_factory(make)
    if enrolled:
        make().enroll(b'k' * 32, reviewed=True, installation_id='synthetic-installation')
    yield {'repo': repo, 'state': state, 'make': make, 'tmp': tmp_path}
    wp.set_protocol_factory(previous)


@pytest.fixture
def work(tmp_path, monkeypatch):
    yield from _work_fixture(tmp_path, monkeypatch, enrolled=True)


@pytest.fixture
def legacy_work(tmp_path, monkeypatch):
    yield from _work_fixture(tmp_path, monkeypatch, enrolled=False)


def generation(work):
    return work['make']().current()['generation']


@pytest.mark.parametrize('surface', ['helpers', 'domain', 'notes'])
def test_reviewed_v2_producers_update_existing_members_without_losing_streams(work, surface):
    from pathlib import Path
    p = work['make']()
    path = work['state'] / 'work-notes.md'
    initial = '---\ndomain: work\n---\nfirst\n'
    p.publish({'work_state/work-notes.md': wp.encode(initial)})
    if os.name != 'nt':
        with pytest.raises(WorkPrivacyBlocked, match='stream inventory is unavailable'):
            p.preview_stream_history()
        assert wp.decode(path.read_bytes()) == initial
        assert generation(work) == 2
        return
    stream = Path(str(path) + ':synthetic-preserved')
    stream.write_bytes(b'keep synthetic metadata')
    review = p.preview_stream_history()
    p.upgrade_stream_history(reviewed=True, expected_digest=review['inventory_sha256'])
    before = p.current()['generation']
    if surface == 'helpers':
        from work.helpers import write_state_atomic
        write_state_atomic(path, '---\ndomain: work\n---\nsecond\n')
    elif surface == 'domain':
        import work_domain_writers
        work_domain_writers._atomic_write(path, 'second\n')
    else:
        import work_notes
        work_notes._atomic_append(path, 'second\n')
    assert 'second\n' in wp.decode(path.read_bytes())
    assert stream.read_bytes() == b'keep synthetic metadata'
    assert p.current()['generation'] == before + 1


def test_helpers_write_state_atomic_is_journaled(work):
    from work.helpers import write_state_atomic
    target = work['state'] / 'work-projects.md'
    write_state_atomic(target, '---\ndomain: work\n---\nbody\n')
    assert wp.decode(target.read_bytes()) == '---\ndomain: work\n---\nbody\n'
    assert generation(work) == 2


def test_helpers_invalid_frontmatter_publishes_nothing(work):
    from work.helpers import write_state_atomic
    with pytest.raises(Exception):  # noqa: PT011
        write_state_atomic(work['state'] / 'bad.md', '---\n: [unclosed\n---\n')
    assert not (work['state'] / 'bad.md').exists()
    assert generation(work) == 1


def test_domain_writer_atomic_write_is_journaled(work):
    import work_domain_writers
    work_domain_writers._atomic_write(work['state'] / 'work-calendar.md', 'calendar\n')
    assert wp.decode((work['state'] / 'work-calendar.md').read_bytes()) == 'calendar\n'
    assert generation(work) == 2


def test_notes_append_journaled_and_stale_session_refused(work):
    import work_notes
    path = work['state'] / 'work-notes.md'
    work_notes._atomic_append(path, 'one\n')
    with wp.session():
        work['make']().publish({'work_state/other.md': b'independent'})
        with pytest.raises(wp.WorkPublicationBlocked, match='stale'):
            work_notes._atomic_append(path, 'two\n')
    assert 'two' not in wp.decode(path.read_bytes())
    assert generation(work) == 3


def test_reflect_snapshot_and_restore_refused_when_enrolled(work):
    import work_loop
    with pytest.raises(wp.WorkPublicationBlocked):
        work_loop.snapshot_reflect_files('20260101T000000Z')
    snapshot = work['tmp'] / 'snapshot'
    snapshot.mkdir()
    (snapshot / 'work-projects.md').write_bytes(b'stale snapshot')
    target = work['state'] / 'work-projects.md'
    target.write_bytes(b'current')
    with pytest.raises(wp.WorkPublicationBlocked, match='DC-3 reflect restore'):
        work_loop.restore_reflect_snapshot(snapshot)
    assert target.read_bytes() == b'current'



def test_narrative_output_inside_roots_journaled_outside_refused(work):
    import narrative
    inside = work['state'] / 'drafts/memo.md'
    inside.parent.mkdir()
    narrative.main(['--template', 'daily_close', '--state-dir', str(work['state']), '--output', str(inside)])
    assert inside.exists() and generation(work) == 2
    outside = work['tmp'] / 'memo.md'
    with pytest.raises(SystemExit) as exited:
        narrative.main(['--template', 'daily_close', '--state-dir', str(work['state']), '--output', str(outside)])
    assert exited.value.code == 3 and not outside.exists()


def drift(work):
    work['make']().publish({'work_state/drift.md': b'published'})
    (work['state'] / 'drift.md').write_bytes(b'manual edit')


def _warm_start(work, tmp_path, monkeypatch):
    import work_warm_start
    monkeypatch.setattr(work_warm_start, 'mark_import_completed', lambda artha_dir: None)
    scrape = tmp_path / 'scrape'
    scrape.mkdir()
    return work_warm_start, scrape


def test_warm_start_publishes_all_state_files_as_one_generation(work, tmp_path, monkeypatch):
    work_warm_start, scrape = _warm_start(work, tmp_path, monkeypatch)
    work_warm_start.run_warm_start(scrape, work['repo'])
    for name in ('work-people.md', 'work-projects.md', 'work-summary.md', 'work-notes.md'):
        assert (work['state'] / name).exists()
    assert generation(work) == 2


def test_warm_start_writer_failure_publishes_nothing(work, tmp_path, monkeypatch):
    work_warm_start, scrape = _warm_start(work, tmp_path, monkeypatch)

    def fail(agg, state_dir, redact):
        raise RuntimeError('synthetic writer failure')
    monkeypatch.setattr(work_warm_start, '_write_work_comms', fail)
    with pytest.raises(RuntimeError, match='synthetic'):
        work_warm_start.run_warm_start(scrape, work['repo'])
    assert not (work['state'] / 'work-people.md').exists()
    assert generation(work) == 1


def _bootstrap(work, monkeypatch):
    import work_bootstrap
    monkeypatch.setattr(work_bootstrap, '_REPO_ROOT', work['repo'])
    monkeypatch.setattr(work_bootstrap, '_WORK_STATE_DIR', work['state'])
    monkeypatch.setattr(work_bootstrap, '_PROFILE_PATH', work['repo'] / 'config/user_profile.yaml')
    return work_bootstrap


def test_bootstrap_routes_work_state_and_keeps_profile_legacy(work, monkeypatch):
    work_bootstrap = _bootstrap(work, monkeypatch)
    profile = work['repo'] / 'config/user_profile.yaml'
    profile.parent.mkdir(exist_ok=True)
    profile.write_text('privacy: {redact_keywords: []}\n', encoding='utf-8')
    assert work_bootstrap._write_org_calendar(['fiscal_close:2026-12-01:synthetic']) == 1
    assert 'fiscal_close' in wp.decode((work['state'] / 'work-org-calendar.md').read_bytes())
    assert generation(work) == 2
    work_bootstrap._atomic_write_text(profile, 'work: {}\n')
    assert profile.read_text(encoding='utf-8') == 'work: {}\n'
    assert generation(work) == 2


def test_bootstrap_main_refuses_on_unreconciled_drift(work, monkeypatch, capsys):
    work_bootstrap = _bootstrap(work, monkeypatch)
    drift(work)
    monkeypatch.setattr(work_bootstrap, '_dispatch', lambda *a: pytest.fail('bootstrap ran despite drift'))
    assert work_bootstrap.main(['--answers', '{}']) == 3
    assert 'REFUSED' in capsys.readouterr().err
    assert sorted(f.name for f in work['state'].iterdir()) == ['drift.md']


def _backfill(monkeypatch, work, weeks, build):
    from backfill import backfill_runner
    monkeypatch.chdir(work['repo'])
    monkeypatch.setattr(backfill_runner, '_discover_scrape_files', lambda path: [path])
    monkeypatch.setattr(backfill_runner, '_parse_and_enrich', lambda files, state_dir: (weeks, []))
    monkeypatch.setattr(backfill_runner, '_workiq_gap_fill', lambda weeks, session: weeks)
    monkeypatch.setattr(backfill_runner, '_build_backfill_artifact', build)
    return backfill_runner.run_backfill(work['tmp'], work['state'], work['repo'])


def _week(week_id):
    return SimpleNamespace(week_id=week_id, meetings=[], email_items=[], chat_items=[], extraction_rate=1.0)


def test_backfill_publishes_all_weeks_as_one_generation(work, monkeypatch):
    result = _backfill(monkeypatch, work, [_week('2026-W01'), _week('2026-W02')],
                       lambda ew, now: f'---\ndomain: work\nweek: {ew.week_id}\n---\nbody\n')
    assert result.weeks_written == 2
    for week in ('2026-W01', '2026-W02'):
        assert (work['state'] / f'reflections/weekly-{week}.md').exists()
    assert generation(work) == 2


def test_backfill_failure_publishes_no_week(work, monkeypatch):
    def build(ew, now):
        if ew.week_id == '2026-W02':
            raise RuntimeError('synthetic build failure')
        return '---\ndomain: work\n---\nbody\n'
    with pytest.raises(RuntimeError, match='synthetic'):
        _backfill(monkeypatch, work, [_week('2026-W01'), _week('2026-W02')], build)
    assert not (work['state'] / 'reflections/weekly-2026-W01.md').exists()
    assert generation(work) == 1


class _Only(SimpleNamespace):
    def __getattr__(self, name):
        return False


def test_enrolled_background_agent_is_refused_visibly_and_providers_join_session(work, monkeypatch):
    import work_loop
    loop = work_loop.WorkLoop(mode=work_loop.LoopMode.REFRESH)
    monkeypatch.setattr(loop, '_fire_background_agent_async', lambda: pytest.fail('background agent subprocess started while enrolled'))
    monkeypatch.setattr(loop, '_fire_knowledge_hub_async', lambda: None)

    def provider():
        wp.append_text(work['state'] / 'provider.md', 'from provider thread\n', legacy=lambda: pytest.fail('legacy'))
    monkeypatch.setattr(loop, '_run_kusto_metrics', provider)
    loop._result.providers = _Only(background_agent=True, kusto=True, names=['background_agent', 'kusto'])
    with wp.session():
        loop._fetch_parallel()
    assert any(e.startswith('background_agent: refused while Work privacy is enrolled') for e in loop._result.errors)
    assert 'background_agent' in loop._result.degraded_providers
    assert wp.decode((work['state'] / 'provider.md').read_bytes()) == 'from provider thread\n'
    assert generation(work) == 2


def test_work_loop_and_background_refresh_report_publication_refusal(work, monkeypatch):
    import work_loop
    from skills.work_background_refresh import WorkBackgroundRefreshSkill
    monkeypatch.setattr(work_loop, '_WORK_STATE_DIR', work['state'])
    monkeypatch.setattr(work_loop.WorkLoop, '_run_fenced', lambda self: pytest.fail('loop ran despite drift'))
    drift(work)
    result = work_loop.WorkLoop(mode=work_loop.LoopMode.REFRESH).run()
    assert any(e.startswith('refused by Work publication:') for e in result.errors)
    pulled = WorkBackgroundRefreshSkill().pull()
    assert any(e.startswith('refused by Work publication:') for e in pulled['errors'])
    assert sorted(f.name for f in work['state'].iterdir()) == ['drift.md']

def _ops_dashboard(monkeypatch, target):
    import work
    import work_reader
    from work import helpers

    def main():
        assert sys.argv[1:] == ['--output', str(target)]
        content = '---\ndomain: work\n---\n## Fleet Summary\n'
        wp.publish_text(target, content, legacy=lambda: helpers.write_state_atomic(target, content))

    addon = SimpleNamespace(main=main)
    monkeypatch.setitem(sys.modules, 'work.addon_ops', addon)
    monkeypatch.setattr(work, 'addon_ops', addon, raising=False)
    monkeypatch.setattr(work_reader, '_WORK_STATE_DIR', target.parent)
    return work_reader._refresh_ops()


def test_ops_dashboard_output_journaled_when_enrolled(work, monkeypatch):
    target = work['state'] / 'ops-dashboard.md'
    assert 'Fleet Summary' in _ops_dashboard(monkeypatch, target)
    assert 'Fleet Summary' in wp.decode(target.read_bytes())
    assert generation(work) == 2


def test_ops_dashboard_outside_output_refused_when_enrolled(work, monkeypatch):
    outside = work['tmp'] / 'ops-dashboard.md'
    with pytest.raises(wp.WorkPublicationBlocked, match='outside'):
        _ops_dashboard(monkeypatch, outside)
    assert not outside.exists()
    assert generation(work) == 1


def test_ops_dashboard_unenrolled_writes_directly(tmp_path, monkeypatch):
    monkeypatch.setenv('ARTHA_LOCAL_DIR', str(tmp_path / 'unenrolled'))
    monkeypatch.setattr(wp, 'protocol', lambda: pytest.fail('protocol constructed before enrollment'))
    previous = wp.set_protocol_factory(None)
    try:
        target = tmp_path / 'ops-dashboard.md'
        assert 'Fleet Summary' in _ops_dashboard(monkeypatch, target)
        assert 'Fleet Summary' in target.read_text(encoding='utf-8')
    finally:
        wp.set_protocol_factory(previous)


def test_ops_dashboard_absent_addon_keeps_cached_output(tmp_path, monkeypatch):
    from datetime import datetime, timezone
    import work
    import work_reader

    monkeypatch.setattr(work_reader, '_WORK_STATE_DIR', tmp_path)
    monkeypatch.setitem(sys.modules, 'work.addon_ops', None)
    monkeypatch.setattr(work, 'addon_ops', None, raising=False)
    assert work_reader.cmd_ops() == 'Ops dashboard add-on: not installed; no cached snapshot.'
    assert work_reader._refresh_ops() == 'Ops dashboard add-on: not installed.'
    target = tmp_path / 'ops-dashboard.md'
    stamp = datetime.now(timezone.utc).isoformat()
    snapshot = f'---\nlast_updated: "{stamp}"\n---\n## Fleet Summary\n'
    target.write_text(snapshot, encoding='utf-8')
    assert work_reader.cmd_ops() == snapshot


def test_decide_publishes_header_and_entry_as_one_generation(work, monkeypatch):
    from work import decisions

    monkeypatch.setattr(decisions, '_WORK_STATE_DIR', work['state'])
    text = decisions.cmd_decide('Choose the synthetic delivery path')

    target = work['state'] / 'work-decisions.md'
    assert '| ID | Date | Summary | Owner | Rationale |' in wp.decode(target.read_bytes())
    assert '| D-001 |' in wp.decode(target.read_bytes())
    assert generation(work) == 2
    assert 'held' not in text.lower()


def test_decide_failed_complete_operation_publishes_nothing(work, monkeypatch):
    from work import decisions

    monkeypatch.setattr(decisions, '_WORK_STATE_DIR', work['state'])
    monkeypatch.setattr(decisions, '_append_to_file',
                        Mock(side_effect=wp.WorkPublicationBlocked('synthetic refusal')))

    text = decisions.cmd_decide('Choose the synthetic delivery path')

    assert 'held' in text.lower()
    assert not (work['state'] / 'work-decisions.md').exists()
    assert generation(work) == 1


def test_source_registration_uses_journaled_publication(work, monkeypatch):
    from work import discovery

    monkeypatch.setattr(discovery, '_WORK_STATE_DIR', work['state'])
    text = discovery.cmd_sources_add('https://example.invalid/spec', 'synthetic source')

    assert 'SOURCE REGISTERED' in text
    assert 'synthetic source' in wp.decode((work['state'] / 'work-sources.md').read_bytes())
    assert generation(work) == 2


def test_source_registration_stale_session_is_held_without_publication(work, monkeypatch):
    from work import discovery

    monkeypatch.setattr(discovery, '_WORK_STATE_DIR', work['state'])
    with wp.session():
        work['make']().publish({'work_state/independent.md': b'independent'})
        text = discovery.cmd_sources_add('https://example.invalid/spec', 'synthetic source')

    assert 'held' in text.lower()
    assert not (work['state'] / 'work-sources.md').exists()
    assert generation(work) == 2


def test_enrolled_graph_keeps_display_only_and_does_not_spawn_visualizer(work, monkeypatch):
    from work import discovery

    monkeypatch.setattr(discovery, '_WORK_STATE_DIR', work['state'])
    wp.publish_text(
        work['state'] / 'work-people.md',
        '### Synthetic Person\ntrajectory: warming\nlast_interaction: 2026-01-01\n',
        legacy=lambda: pytest.fail('legacy'),
    )
    run = Mock()
    monkeypatch.setattr('subprocess.run', run)

    text = discovery.cmd_graph()

    assert 'STAKEHOLDER GRAPH' in text
    assert 'held' in text.lower()
    run.assert_not_called()


def test_product_registration_failure_publishes_neither_member(work, monkeypatch):
    from work import discovery

    monkeypatch.setattr(discovery, '_WORK_STATE_DIR', work['state'])
    monkeypatch.setattr(
        wp, 'update_text',
        Mock(side_effect=wp.WorkPublicationBlocked('synthetic index refusal')),
    )

    text = discovery.cmd_products_add('Synthetic Product', 'service', 'Synthetic Team')

    assert 'held' in text.lower()
    assert not (work['state'] / 'work-products.md').exists()
    assert not (work['state'] / 'products/synthetic-product.md').exists()
    assert generation(work) == 1


def _synthetic_sweep():
    return SimpleNamespace(
        items=[],
        pass_statuses={
            'workiq': 'unavailable (platform)',
            'state_diff': 'ok',
            'calendar': 'ok',
            'kusto': 'ok',
        },
        errors=[],
    )


def test_reflection_publishes_current_and_artifact_as_one_generation(work, monkeypatch):
    from work import reflect

    monkeypatch.setattr(reflect, 'run_full_sweep', lambda **_: _synthetic_sweep())
    snapshot = Mock()
    monkeypatch.setattr('work.ado_snapshot.save_snapshot', snapshot)

    result = reflect._execute_reflection(
        'weekly', reflect.ReflectState(), state_dir=work['state'], base_dir=work['repo'],
    )

    assert (work['state'] / 'reflect-current.md').exists()
    artifact = next((work['state'] / 'reflections').glob('weekly-*.md'))
    assert artifact.exists()
    assert generation(work) == 2
    assert 'held' in result.lower()
    snapshot.assert_not_called()
    assert not (work['state'] / '.reflect-lock').exists()


def test_reflection_failed_complete_operation_publishes_nothing(work, monkeypatch):
    from work import reflect

    monkeypatch.setattr(reflect, 'run_full_sweep', lambda **_: _synthetic_sweep())
    monkeypatch.setattr(reflect, '_persist_reflection',
                        Mock(side_effect=wp.WorkPublicationBlocked('synthetic artifact refusal')))

    with pytest.raises(wp.WorkPublicationBlocked, match='synthetic artifact refusal'):
        reflect._execute_reflection(
            'weekly', reflect.ReflectState(), state_dir=work['state'], base_dir=work['repo'],
        )

    assert not (work['state'] / 'reflect-current.md').exists()
    assert not (work['state'] / 'reflections').exists()
    assert generation(work) == 1


def _reflection_payload():
    return {
        'schema_version': 1, 'horizon': 'weekly',
        'window_start': '2026-01-01T00:00:00Z',
        'window_end': '2026-01-09T20:00:00.125Z',
        'sources': {q: {'status': 'ok', 'note': f'{q} sampled; not a census'}
                    for q in ('Q1', 'Q2', 'Q3', 'Q4', 'Q5', 'Q6')},
        'items': [{'title': 'Delivered synthetic report', 'urgency': 'high',
                   'importance': 'strategic', 'visibility': 'team',
                   'source': 'Q1', 'evidence': 'live', 'source_ref': 'synthetic-mail-42'}],
    }


def _reflection_payload_v2():
    start = '2026-01-01T00:00:00-03:00'
    end = '2026-01-09T20:00:00.125-03:00'
    provider = {
        'Q1': 'workiq', 'Q2': 'workiq', 'Q3': 'ado',
        'Q4': 'workiq', 'Q5': 'teams', 'Q6': 'workiq',
    }
    return {
        'schema_version': 2, 'horizon': 'weekly',
        'window_start': start, 'window_end': end,
        'work_timezone': 'America/Sao_Paulo',
        'historical_publish': False,
        'sources': {
            q: {
                'status': 'ok', 'note': f'{q} complete synthetic page set',
                'provider_class': provider[q],
                'requested_start': start, 'requested_end': end,
                'observed_start': start, 'observed_end': end,
                'complete': True, 'pagination_complete': True,
                'rejection_count': 0,
                'required_scopes': [f'synthetic.{q.lower()}'],
                'granted_scopes': [f'synthetic.{q.lower()}'],
                'evidence_ref': f'evidence-source-{q.lower()}',
            }
            for q in provider
        },
        'items': [{
            'title': 'Delivered synthetic report', 'urgency': 'high',
            'importance': 'strategic', 'visibility': 'team',
            'source': 'Q1', 'evidence': 'signaled',
            'source_ref': 'synthetic-mail-42',
            'evidence_ref': 'evidence-synthetic-42',
            'occurred_at': '2026-01-08T09:30:00-03:00',
            'observed_at': '2026-01-09T18:00:00-03:00',
            'attribution': 'owner',
        }],
    }


def _publish_ingest(work, data, name, *, run=True):
    import json
    from work import reflect, reflect_ingest

    data = __import__('copy').deepcopy(data)
    no_history = {
        (item.get('source'), item.get('source_ref'))
        for item in data.get('items', [])
        if item.pop('_no_history', False)
    }
    path = reflect_ingest.ingest_dir() / name
    changes = {path: json.dumps(data).encode()}
    for q, source in data['sources'].items():
        reference = source.get('evidence_ref')
        if not reference:
            continue
        attribution = []
        for item in data.get('items', []):
            if item.get('source') != q:
                continue
            attribution.append({
                'source_ref': item['source_ref'],
                'evidence_ref': item['evidence_ref'],
                'attribution': 'owner',
                'actor': 'synthetic-owner',
                'occurred_at': item['occurred_at'],
                **({
                    'transition': item['transition'],
                    'transition_at': item['transition_at'],
                    'history_ref': 'history-synthetic',
                } if item.get('transition') == 'completed'
                and (item.get('source'), item.get('source_ref')) not in no_history else {}),
            })
        record = {
            'schema_version': 1,
            'source': q,
            'requested_start': source['requested_start'],
            'requested_end': source['requested_end'],
            'observed_start': source['observed_start'],
            'observed_end': source['observed_end'],
            'pagination_complete': source.get('pagination_complete', True),
            'rejection_count': source.get('rejection_count', 0),
            'granted_scopes': [f'reflect.{q}.read'],
            'freshness_verified': q == 'Q3',
            'attributions': attribution,
        }
        evidence_path = path.parent / f'{reference}.json'
        changes[evidence_path] = json.dumps(record).encode()
    wp.publish(changes, legacy=lambda: pytest.fail('legacy'))
    if not run:
        return path
    return reflect.cmd_reflect(
        SimpleNamespace(extra=['--ingest', str(path)]),
        state_dir=work['state'],
    )


@requires_work_member_mutation
def test_reflection_ingest_v2_persists_source_windows_and_completeness(
        work, monkeypatch):
    import yaml
    from work import reflect

    monkeypatch.setattr(reflect, 'check_stale_compaction', lambda: None)
    _publish_ingest(work, _reflection_payload_v2(), 'synthetic-v2.json')

    for path in (
        work['state'] / 'reflect-current.md',
        work['state'] / 'reflections' / 'weekly-2026-W02.md',
    ):
        frontmatter = yaml.safe_load(path.read_text(encoding='utf-8').split('---', 2)[1])
        source = frontmatter['data_sources']['Q1']
        assert source['requested_start'] == _reflection_payload_v2()['window_start']
        assert source['observed_end'] == _reflection_payload_v2()['window_end']
        assert source['complete'] is True
        assert source['missing_since'] is None
        assert frontmatter['schema_version'] == '2.0'


@requires_work_member_mutation
def test_reflection_ingest_v2_preserves_and_closes_historical_gap(
        work, monkeypatch):
    import yaml
    from work import reflect

    monkeypatch.setattr(reflect, 'check_stale_compaction', lambda: None)
    first = _reflection_payload_v2()
    for source in (first['sources']['Q1'],):
        source.update(
            status='unavailable',
            observed_start=None,
            observed_end=None,
            complete=False,
            pagination_complete=False,
            rejection_count=1,
            required_scopes=['synthetic.q1'],
            granted_scopes=[],
        )
    first['items'] = []
    _publish_ingest(work, first, 'first-gap.json')

    second = _reflection_payload_v2()
    second.update(
        window_start='2026-01-10T00:00:00-03:00',
        window_end='2026-01-16T19:00:00-03:00',
    )
    second['sources']['Q1'].update(
        status='unavailable', requested_start=first['window_start'],
        requested_end=second['window_end'], observed_start=None, observed_end=None,
        complete=False, pagination_complete=False, rejection_count=1,
        required_scopes=['synthetic.q1'], granted_scopes=[],
    )
    second['items'] = []
    for q, source in second['sources'].items():
        if q != 'Q1':
            source['requested_start'] = source['observed_start'] = second['window_start']
            source['requested_end'] = source['observed_end'] = second['window_end']
    _publish_ingest(work, second, 'second-gap.json')
    second_fm = yaml.safe_load(
        (work['state'] / 'reflect-current.md').read_text(encoding='utf-8').split('---', 2)[1]
    )
    assert second_fm['data_sources']['Q1']['missing_since'] == first['window_start']

    recovered = _reflection_payload_v2()
    recovered.update(
        window_start='2026-01-17T00:00:00-03:00',
        window_end='2026-01-23T19:00:00-03:00',
    )
    q1 = recovered['sources']['Q1']
    q1.update(requested_start=first['window_start'], requested_end=recovered['window_end'],
              observed_start=first['window_start'], observed_end=recovered['window_end'])
    recovered['items'][0].update(
        title='Recovered older synthetic report',
        occurred_at='2026-01-08T10:00:00-03:00',
        observed_at='2026-01-23T18:00:00-03:00',
    )
    for q, source in recovered['sources'].items():
        if q != 'Q1':
            source['requested_start'] = source['observed_start'] = recovered['window_start']
            source['requested_end'] = source['observed_end'] = recovered['window_end']
    _publish_ingest(work, recovered, 'gap-closed.json')

    current = (work['state'] / 'reflect-current.md').read_text(encoding='utf-8')
    fm = yaml.safe_load(current.split('---', 2)[1])
    assert fm['data_sources']['Q1']['missing_since'] is None
    assert fm['accomplishment_count'] == 0
    assert fm['backfill_count'] == 1
    assert 'Backfill' in current and '2026-01-08' in current
    assert '2026-W02' in current


@requires_work_member_mutation
def test_reflection_incomplete_request_retains_current_window_start(work, monkeypatch):
    import yaml
    from work import reflect

    monkeypatch.setattr(reflect, 'check_stale_compaction', lambda: None)
    data = _reflection_payload_v2()
    data['sources']['Q1'].update(
        requested_start='2026-01-03T00:00:00-03:00',
        status='unavailable', observed_start=None, observed_end=None,
        complete=False, pagination_complete=False, rejection_count=1,
        granted_scopes=[],
    )
    data['items'] = []

    _publish_ingest(work, data, 'late-failure-start.json')

    fm = yaml.safe_load(
        (work['state'] / 'reflect-current.md').read_text().split('---', 2)[1]
    )
    assert fm['data_sources']['Q1']['missing_since'] == data['window_start']


@requires_work_member_mutation
def test_reflection_v1_keeps_only_gapped_prior_sources(work, monkeypatch):
    import yaml
    from work import reflect

    monkeypatch.setattr(reflect, 'check_stale_compaction', lambda: None)
    work['make']().publish({
        'work_state/reflect-current.md': (
            b"---\n"
            b"data_sources:\n"
            b"  Q1:\n"
            b"    status: unavailable\n"
            b"    note: old complete-looking value\n"
            b"---\n"
        ),
    })
    data = _reflection_payload()
    data['items'] = []

    _publish_ingest(work, data, 'v1-fresh-sources.json')

    fm = yaml.safe_load(
        (work['state'] / 'reflect-current.md').read_text().split('---', 2)[1],
    )
    assert fm['data_sources']['Q1']['status'] == 'ok'
    assert fm['data_sources']['Q1']['note'] == data['sources']['Q1']['note']


@requires_work_member_mutation
def test_reflection_ingest_v2_uses_v1_failed_window_as_unknown_history(
        work, monkeypatch):
    from work import reflect, reflect_ingest

    monkeypatch.setattr(reflect, 'check_stale_compaction', lambda: None)
    work['make']().publish({
        'work_state/reflect-current.md': (
            b"---\n"
            b"last_weekly_close: '2026-01-16T19:00:00-03:00'\n"
            b"reflection_window_start: '2026-01-10T00:00:00-03:00'\n"
            b"data_sources:\n"
            b"  Q1:\n"
            b"    status: unavailable\n"
            b"    note: old v1 gap\n"
            b"---\n"
        ),
    })
    data = _reflection_payload_v2()
    data.update(
        window_start='2026-01-17T00:00:00-03:00',
        window_end='2026-01-23T19:00:00-03:00',
    )
    for source in data['sources'].values():
        source.update(
            requested_start=data['window_start'],
            requested_end=data['window_end'],
            observed_start=data['window_start'],
            observed_end=data['window_end'],
        )
    data['items'] = []
    result = _publish_ingest(work, data, 'v1-gap.json')
    assert 'reflection' in result.lower()
    assert not (reflect_ingest.ingest_dir() / 'v1-gap.json').exists()
    fm = __import__('yaml').safe_load(
        (work['state'] / 'reflect-current.md').read_text().split('---', 2)[1],
    )
    assert fm['data_sources']['Q1']['missing_since'] == '2026-01-10T00:00:00-03:00'


@requires_work_member_mutation
def test_reflection_ingest_v2_keeps_completed_transition_out_of_live_credit(
        work, monkeypatch):
    import yaml
    from work import reflect

    monkeypatch.setattr(reflect, 'check_stale_compaction', lambda: None)
    data = _reflection_payload_v2()
    data['items'][0].update(
        title='Completed synthetic ADO item',
        source='Q3', evidence='live', source_ref='ado:12345',
        evidence_ref='transition:12345:done',
        transition='completed',
        transition_at='2026-01-07T11:00:00-03:00',
    )
    data['items'][0]['occurred_at'] = data['items'][0]['transition_at']
    _publish_ingest(work, data, 'completed-transition.json')

    current = (work['state'] / 'reflect-current.md').read_text(encoding='utf-8')
    fm = yaml.safe_load(current.split('---', 2)[1])
    assert 'Completed synthetic ADO item' in current
    assert fm['accomplishment_count'] == 1
    assert 'completed' in current.lower()


@requires_work_member_mutation
def test_reflection_ingest_v2_refuses_unapproved_historical_overwrite(
        work, monkeypatch):
    from work import reflect, reflect_ingest

    monkeypatch.setattr(reflect, 'check_stale_compaction', lambda: None)
    newer = _reflection_payload_v2()
    _publish_ingest(work, newer, 'newer.json')
    current = (work['state'] / 'reflect-current.md').read_bytes()
    older = _reflection_payload_v2()
    older.update(
        window_start='2025-12-18T00:00:00-03:00',
        window_end='2025-12-26T19:00:00-03:00',
    )
    older['items'][0].update(
        occurred_at='2025-12-22T10:00:00-03:00',
        observed_at='2025-12-26T18:00:00-03:00',
        title='Older synthetic report',
        source_ref='synthetic-mail-older',
        evidence_ref='evidence-synthetic-older',
    )
    for source in older['sources'].values():
        source.update(
            requested_start=older['window_start'],
            requested_end=older['window_end'],
            observed_start=older['window_start'],
            observed_end=older['window_end'],
        )
    older_path = reflect_ingest.ingest_dir() / 'older.json'
    wp.publish(
        {older_path: __import__('json').dumps(older).encode()},
        legacy=lambda: pytest.fail('legacy'),
    )
    result = reflect.cmd_reflect(
        SimpleNamespace(extra=['--ingest', str(older_path)]),
        state_dir=work['state'],
    )
    assert 'review' in result.lower()
    assert older_path.exists()
    assert (work['state'] / 'reflect-current.md').read_bytes() == current


@requires_work_member_mutation
def test_reflection_ingest_v2_explicitly_publishes_absent_historical_period(
        work, monkeypatch):
    from work import reflect, reflect_ingest

    monkeypatch.setattr(reflect, 'check_stale_compaction', lambda: None)
    newer = _reflection_payload_v2()
    _publish_ingest(work, newer, 'newer.json')
    current = (work['state'] / 'reflect-current.md').read_bytes()
    older = _reflection_payload_v2()
    older.update(
        historical_publish=True,
        window_start='2025-12-18T00:00:00-03:00',
        window_end='2025-12-26T19:00:00-03:00',
    )
    older['items'][0].update(
        occurred_at='2025-12-22T10:00:00-03:00',
        observed_at='2025-12-26T18:00:00-03:00',
        title='Approved older synthetic report',
        source_ref='synthetic-mail-approved-older',
        evidence_ref='evidence-synthetic-approved-older',
    )
    for source in older['sources'].values():
        source.update(
            requested_start=older['window_start'],
            requested_end=older['window_end'],
            observed_start=older['window_start'],
            observed_end=older['window_end'],
        )
    raw = __import__('json').dumps(older).encode()
    path = reflect_ingest.ingest_dir() / 'approved-older.json'
    wp.publish({path: raw}, legacy=lambda: pytest.fail('legacy'))
    changes = {path: raw}
    proof_paths = []
    for q, source in older['sources'].items():
        proof = {
            'schema_version': 1, 'source': q,
            'requested_start': source['requested_start'],
            'requested_end': source['requested_end'],
            'observed_start': source['observed_start'],
            'observed_end': source['observed_end'],
            'pagination_complete': True, 'rejection_count': 0,
            'granted_scopes': [f'reflect.{q}.read'],
            'attributions': [{
                'source_ref': older['items'][0]['source_ref'],
                'evidence_ref': older['items'][0]['evidence_ref'],
                'attribution': 'owner', 'actor': 'synthetic-owner',
                'occurred_at': older['items'][0]['occurred_at'],
            }] if older['items'][0]['source'] == q else [],
        }
        proof_path = path.parent / f"{source['evidence_ref']}.json"
        changes[proof_path] = __import__('json').dumps(proof).encode()
        proof_paths.append(proof_path)
    wp.publish(changes, legacy=lambda: pytest.fail('legacy'))
    parsed = reflect_ingest.parse_bytes(raw)
    reflect_ingest.attach_evidence(
        parsed,
        lambda candidate: candidate.read_bytes() if candidate.exists() else None,
        path.parent,
    )
    identity = reflect._canonical_ingest_identity(parsed)
    approval = (
        work['state'] / 'reflections' / 'weekly-2025-W52.review.md'
    )
    approval_raw = (
        "---\nreviewed: true\nhorizon: weekly\nperiod: 2025-W52\n"
        f"ingest_identity: '{identity}'\n---\n"
    ).encode()
    wp.publish({approval: approval_raw}, legacy=lambda: pytest.fail('legacy'))
    reflect.cmd_reflect(
        SimpleNamespace(extra=['--ingest', str(path)]),
        state_dir=work['state'],
    )

    assert (work['state'] / 'reflect-current.md').read_bytes() == current
    artifact = work['state'] / 'reflections' / 'weekly-2025-W52.md'
    assert artifact.exists()
    assert 'Approved older synthetic report' in artifact.read_text(encoding='utf-8')
    assert not (reflect_ingest.ingest_dir() / 'approved-older.json').exists()


@requires_work_member_mutation
def test_reflection_replay_does_not_consume_new_file(work, monkeypatch):
    from work import reflect

    monkeypatch.setattr(reflect, 'check_stale_compaction', lambda: None)
    first = _reflection_payload_v2()
    _publish_ingest(work, first, 'replay-first.json')
    replay = _publish_ingest(work, first, 'replay-new.json', run=False)
    before = generation(work)

    result = reflect.cmd_reflect(
        SimpleNamespace(extra=['--ingest', str(replay)]),
        state_dir=work['state'],
    )

    assert 'review' in result.lower() or 'unchanged' in result.lower()
    assert replay.exists()
    assert generation(work) == before


@requires_work_member_mutation
def test_reflection_replay_hash_changes_with_companion_proof(work, monkeypatch):
    from work import reflect
    from work import reflect_ingest

    monkeypatch.setattr(reflect, 'check_stale_compaction', lambda: None)
    first = _reflection_payload_v2()
    first_path = _publish_ingest(work, first, 'proof-hash-first.json', run=False)
    first_parsed = reflect_ingest.load_and_validate(first_path)
    first_identity = reflect._canonical_ingest_identity(first_parsed)
    proof_path = first_path.parent / first['sources']['Q1']['evidence_ref']
    proof_path = proof_path.with_name(proof_path.name + '.json')
    proof = __import__('json').loads(proof_path.read_text(encoding='utf-8'))
    proof['note'] = 'changed companion proof'
    wp.publish({proof_path: __import__('json').dumps(proof).encode()},
               legacy=lambda: pytest.fail('legacy'))

    changed = reflect_ingest.load_and_validate(first_path)

    assert reflect._canonical_ingest_identity(changed) != first_identity


@requires_work_member_mutation
def test_reflection_replay_hash_canonicalizes_companion_json(work, monkeypatch):
    from work import reflect
    from work import reflect_ingest

    monkeypatch.setattr(reflect, 'check_stale_compaction', lambda: None)
    path = _publish_ingest(
        work, _reflection_payload_v2(), 'canonical-proof.json', run=False,
    )
    parsed = reflect_ingest.load_and_validate(path)
    first = reflect._canonical_ingest_identity(parsed)
    proof_path = path.parent / 'evidence-source-q1.json'
    record = __import__('json').loads(proof_path.read_text(encoding='utf-8'))
    reordered = dict(reversed(list(record.items())))
    wp.publish({
        proof_path: __import__('json').dumps(reordered, indent=2).encode(),
    }, legacy=lambda: pytest.fail('legacy'))

    reparsed = reflect_ingest.load_and_validate(path)

    assert reflect._canonical_ingest_identity(reparsed) == first


@requires_work_member_mutation
def test_reflection_close_waits_for_gap_coverage_validation(work, monkeypatch):
    import yaml
    from work import reflect

    monkeypatch.setattr(reflect, 'check_stale_compaction', lambda: None)
    work['make']().publish({
        'work_state/reflect-current.md': (
            b"---\nreflection_window_start: '2026-01-01T00:00:00-03:00'\n"
            b"data_sources:\n  Q1:\n"
            b"    status: unavailable\n"
            b"    missing_since: '2026-01-01T00:00:00-03:00'\n---\n"
        ),
    })
    data = _reflection_payload_v2()
    data.update(
        window_start='2026-01-10T00:00:00-03:00',
        window_end='2026-01-16T19:00:00-03:00',
    )
    data['sources']['Q1'].update(
        requested_start=data['window_start'],
        requested_end=data['window_end'],
        observed_start=data['window_start'],
        observed_end=data['window_end'],
    )
    data['sources']['Q2'].update(
        status='unavailable', requested_start=data['window_start'],
        requested_end=data['window_end'], observed_start=None,
        observed_end=None, complete=False, pagination_complete=False,
        rejection_count=1, granted_scopes=[],
    )
    data['items'] = []
    for q in ('Q3', 'Q4', 'Q5', 'Q6'):
        data['sources'][q].update(
            requested_start=data['window_start'],
            requested_end=data['window_end'],
            observed_start=data['window_start'],
            observed_end=data['window_end'],
        )

    _publish_ingest(work, data, 'late-coverage-gap.json')

    fm = yaml.safe_load(
        (work['state'] / 'reflect-current.md').read_text().split('---', 2)[1],
    )
    assert 'last_weekly_close' not in fm


@requires_work_member_mutation
def test_reflection_partial_observed_window_cannot_clear_gap_or_advance(
        work, monkeypatch):
    import yaml
    from work import reflect

    monkeypatch.setattr(reflect, 'check_stale_compaction', lambda: None)
    data = _reflection_payload_v2()
    data['sources']['Q1']['observed_start'] = '2026-01-02T00:00:00-03:00'
    data['sources']['Q2']['observed_end'] = '2026-01-09T18:00:00-03:00'
    data['items'] = []

    _publish_ingest(work, data, 'partial-observed.json')

    fm = yaml.safe_load(
        (work['state'] / 'reflect-current.md').read_text().split('---', 2)[1],
    )
    assert fm['data_sources']['Q1']['complete'] is False
    assert fm['data_sources']['Q2']['complete'] is False
    assert fm['data_sources']['Q1']['missing_since']
    assert fm['low_confidence'] is True
    assert 'last_weekly_close' not in fm


def test_reflection_ingest_size_check_precedes_session(work, monkeypatch):
    from work import reflect, reflect_ingest

    path = reflect_ingest.ingest_dir() / 'oversize-before-session.json'
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b'x' * (reflect._INGEST_LIMIT + 1))
    monkeypatch.setattr(
        reflect.work_publication, 'session',
        lambda: pytest.fail('journal session opened before size check'),
    )

    with pytest.raises(wp.WorkPublicationBlocked, match='byte limit|oversized'):
        reflect.cmd_reflect(
            SimpleNamespace(extra=['--ingest', str(path)]),
            state_dir=work['state'],
        )


@pytest.mark.parametrize('argument', ['separate', 'equals'])
def test_reflection_ingest_all_argv_forms_precede_session(
        work, monkeypatch, argument):
    from work import reflect, reflect_ingest

    path = reflect_ingest.ingest_dir() / f'oversize-{argument}.json'
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b'x' * (reflect._INGEST_LIMIT + 1))
    monkeypatch.setattr(
        reflect.work_publication, 'session',
        lambda: pytest.fail('journal session opened before size check'),
    )
    args = (
        ['--ingest', str(path)]
        if argument == 'separate'
        else [f'--ingest={path}']
    )

    with pytest.raises(wp.WorkPublicationBlocked, match='byte limit'):
        reflect.cmd_reflect(SimpleNamespace(extra=args), state_dir=work['state'])


def test_reflection_ingest_oversize_companion_refuses_before_inventory_hash(
        work, monkeypatch):
    from catchup_core import work_privacy
    from work import reflect, reflect_ingest

    data = _reflection_payload_v2()
    path = reflect_ingest.ingest_dir() / 'proof-before-hash.json'
    proof = path.parent / 'proof-too-large.json'
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(__import__('json').dumps(data).encode())
    proof.write_bytes(b'x' * (reflect._INGEST_LIMIT + 1))
    original_digest = work_privacy._member_digest
    original_chunks = work_privacy._hash_chunks
    current = None

    def inspect_hash(*args, **kwargs):
        if current == proof:
            pytest.fail('oversize companion was hashed')
        return original_chunks(*args, **kwargs)

    def digest(candidate, bound):
        nonlocal current
        current = candidate
        return original_digest(candidate, bound)

    monkeypatch.setattr(work_privacy, '_hash_chunks', inspect_hash)
    monkeypatch.setattr(work_privacy, '_member_digest', digest)

    with pytest.raises(wp.WorkPublicationBlocked, match='byte limit|oversized'):
        reflect.cmd_reflect(
            SimpleNamespace(extra=[f'--ingest={path}']),
            state_dir=work['state'],
        )


def test_reflection_ingest_uppercase_json_companion_refuses(work, monkeypatch):
    from work import reflect, reflect_ingest

    data = _reflection_payload_v2()
    path = reflect_ingest.ingest_dir() / 'uppercase-proof.json'
    proof = path.parent / 'proof-too-large.JSON'
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(__import__('json').dumps(data).encode())
    proof.write_bytes(b'x' * (reflect._INGEST_LIMIT + 1))
    monkeypatch.setattr(reflect, 'check_stale_compaction', lambda: None)

    with pytest.raises(wp.WorkPublicationBlocked, match='byte limit|oversized'):
        reflect.cmd_reflect(
            SimpleNamespace(extra=[f'--ingest={path}']),
            state_dir=work['state'],
        )


def test_non_json_ingest_growth_after_cli_check_refuses_at_inventory(
        work, monkeypatch):
    from work import reflect, reflect_ingest

    path = reflect_ingest.ingest_dir() / 'growing-input.data'
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b'{}')

    protocol_type = type(wp.protocol())
    inventory = protocol_type._inventory

    def grow_then_inventory(self, *, ingest_bound=None):
        path.write_bytes(b'x' * (reflect._INGEST_LIMIT + 1))
        return inventory(self, ingest_bound=ingest_bound)

    monkeypatch.setattr(protocol_type, '_inventory', grow_then_inventory)
    monkeypatch.setattr(reflect, 'check_stale_compaction', lambda: None)

    with pytest.raises(wp.WorkPublicationBlocked, match='oversized|byte limit'):
        reflect.cmd_reflect(
            SimpleNamespace(extra=[f'--ingest={path}']),
            state_dir=work['state'],
        )


def test_reflection_ingest_growth_after_inventory_stat_is_detected(
        monkeypatch, tmp_path):
    from catchup_core import work_privacy

    path = tmp_path / 'growing.json'
    cap = 64
    path.write_bytes(b'x' * cap)
    original = work_privacy._hash_chunks

    def grow_after_hash(read, size):
        result = original(read, size)
        with path.open('ab') as stream:
            stream.write(b'x')
        return result

    monkeypatch.setattr(work_privacy, '_hash_chunks', grow_after_hash)

    with pytest.raises(work_privacy.WorkPrivacyBlocked, match='bound|changed'):
        work_privacy._member_digest(path, cap)


@requires_work_member_mutation
def test_oversize_ingest_does_not_block_unrelated_or_removal_session(work):
    from work import reflect_ingest

    path = reflect_ingest.ingest_dir() / 'stale-oversize.json'
    raw = b'x' * (1024 * 1024 + 1)
    wp.publish({path: raw}, legacy=lambda: pytest.fail('legacy'))

    with wp.session():
        assert wp.enrolled() is True
    wp.publish({path: None}, legacy=lambda: pytest.fail('legacy'))

    assert not path.exists()


@requires_work_member_mutation
def test_proof_growth_is_refused_during_stream_verification(work):
    from catchup_core.work_privacy import WorkPrivacyBlocked
    from work import reflect, reflect_ingest

    data = _reflection_payload_v2()
    _publish_ingest(work, data, 'proof-stream-growth.json', run=False)
    proof = reflect_ingest.ingest_dir() / 'evidence-source-q1.json'
    protocol = wp.protocol()
    history = protocol.current(ingest_bound=reflect._INGEST_LIMIT)

    proof.write_bytes(b'x' * (reflect._INGEST_LIMIT + 1))

    with pytest.raises(WorkPrivacyBlocked, match='oversized|byte'):
        protocol._current_streams(history, reflect._INGEST_LIMIT)


def test_proof_growth_is_refused_during_publication(work, monkeypatch):
    from catchup_core import work_privacy
    from work import reflect, reflect_ingest

    monkeypatch.setattr(reflect, 'check_stale_compaction', lambda: None)
    data = _reflection_payload_v2()
    path = _publish_ingest(work, data, 'proof-growth.json', run=False)
    proof = reflect_ingest.ingest_dir() / 'evidence-source-q1.json'
    calls = 0
    original = work_privacy._member_digest

    def grow_at_publication(candidate, bound):
        nonlocal calls
        if candidate == proof:
            calls += 1
            if calls == 2:
                proof.write_bytes(b'x' * (reflect._INGEST_LIMIT + 1))
        return original(candidate, bound)
    monkeypatch.setattr(work_privacy, '_member_digest', grow_at_publication)

    with pytest.raises(wp.WorkPublicationBlocked, match='oversized|byte limit'):
        reflect.cmd_reflect(
            SimpleNamespace(extra=[f'--ingest={path}']),
            state_dir=work['state'],
        )


def test_reflection_stream_read_is_capped_before_full_read(work, monkeypatch):
    from catchup_core import quarantine_fs_windows
    from catchup_core import work_privacy
    from work import reflect

    stream = SimpleNamespace(
        name='proof',
        stream_type='$DATA',
        data=b'x' * (reflect._INGEST_LIMIT + 1),
    )
    seen: dict[str, int] = {}

    def bounded_streams(*args, **kwargs):
        seen['max_stream_bytes'] = kwargs.get('max_stream_bytes')
        if (
            kwargs.get('max_stream_bytes') is not None
            and len(stream.data) > kwargs['max_stream_bytes']
        ):
            raise quarantine_fs_windows.QuarantineFilesystemError('stream byte bound')
        return (stream,)

    data = _reflection_payload_v2()
    _publish_ingest(work, data, 'bounded-stream.json', run=False)
    monkeypatch.setattr(work_privacy, 'read_named_streams', bounded_streams)
    protocol = wp.protocol()

    with pytest.raises(Exception, match='stream inventory|stream byte bound|oversized'):
        protocol._inventory_streams(ingest_bound=reflect._INGEST_LIMIT)
    assert seen['max_stream_bytes'] == reflect._INGEST_LIMIT


@requires_work_member_mutation
def test_reflection_recovery_retains_ingest_bound(work, monkeypatch):
    from work import reflect, reflect_ingest

    monkeypatch.setattr(reflect, 'check_stale_compaction', lambda: None)
    data = _reflection_payload_v2()
    path = _publish_ingest(work, data, 'recover-growth.json', run=False)
    proof = reflect_ingest.ingest_dir() / 'evidence-source-q1.json'
    protocol = wp.protocol()
    original_factory = wp._factory
    wp.set_protocol_factory(lambda: protocol)
    original_observe = protocol.observe

    def interrupt_after_intent(stage):
        original_observe(stage)
        if stage == 'intent':
            raise wp.WorkPublicationBlocked('synthetic interruption')

    monkeypatch.setattr(protocol, 'observe', interrupt_after_intent)
    with pytest.raises(wp.WorkPublicationBlocked, match='interruption'):
        reflect.cmd_reflect(
            SimpleNamespace(extra=[f'--ingest={path}']),
            state_dir=work['state'],
        )
    monkeypatch.setattr(protocol, 'observe', original_observe)
    wp.set_protocol_factory(original_factory)
    proof.write_bytes(b'x' * (reflect._INGEST_LIMIT + 1))

    with pytest.raises(Exception, match='oversized|byte limit'):
        protocol.recover_pending()


def test_reflection_fingerprint_growth_is_bounded(monkeypatch):
    from catchup_core import quarantine_fs_windows as fs

    cap = 8
    reads = []
    class Opened:
        identity = 'identity'
        snapshot = lambda self: SimpleNamespace(size=cap)
        read = lambda self, bound: reads.append(bound) or b'x' * (cap + 1)
        def __enter__(self):
            return self
        def __exit__(self, *args):
            return None
    opened = Opened()
    native = SimpleNamespace(
        GENERIC_READ=1,
        create_or_open=lambda *args, **kwargs: 1,
        close=lambda handle: None,
    )
    monkeypatch.setattr(fs, 'WindowsQuarantineFile', lambda *args, **kwargs: opened)

    with pytest.raises(fs.QuarantineFilesystemError, match='byte bound'):
        fs._fingerprint_named_stream(
            native, SimpleNamespace(handle=1), 'owner',
            'identity', fs.NamedStreamInfo('proof', '$DATA', cap), cap,
        )
    assert reads == [cap + 1]


def test_reflection_publication_prepares_streams_with_ingest_cap(monkeypatch):
    from pathlib import Path
    from catchup_core import work_privacy as privacy

    seen = []

    def oversize(path, cap):
        seen.append(cap)
        assert cap == 64
        raise privacy.WorkPrivacyBlocked('stream byte bound')

    monkeypatch.setattr(privacy, '_capture_member_streams', oversize)
    protocol = object.__new__(privacy.WorkPrivacy)
    protocol._member = lambda name: Path(name)
    protocol._validate_history = lambda after: None
    protocol._continuity = lambda before, after: None
    protocol._capsule = lambda after, previous: ({}, b'capsule')
    before = {
        'generation': 1, 'identity': 'identity',
        'schema': 'artha.work-member-history.v1',
        'members': {'work_local/ingest/proof': {'sha256': '0' * 64, 'size': 1}},
        'invalidated': {}, 'revoked': [], 'events': [], 'head': {}, 'streams': {},
    }
    with pytest.raises(privacy.WorkPrivacyBlocked, match='stream byte bound'):
        protocol._prepare(
            before, before['members'],
            {'work_local/ingest/proof': None}, (),
            ingest_bound=64,
        )
    assert seen == [64]


@requires_work_member_mutation
def test_reflection_deletion_rechecks_streams_with_ingest_cap(work, monkeypatch):
    from catchup_core import work_privacy as privacy

    seen = []
    path = work['state'] / 'proof.data'
    path.write_bytes(b'x')
    monkeypatch.setattr(
        privacy, '_native_member_digest',
        lambda opened, bound: {'size': 1},
    )
    def oversize(parent, opened, name, stack, cap):
        seen.append(cap)
        raise privacy.WorkPrivacyBlocked('stream byte bound')

    monkeypatch.setattr(privacy, '_pin_member_streams', oversize)
    with pytest.raises(privacy.WorkPrivacyBlocked, match='stream byte bound'):
        privacy._delete_verified_member(
            path, {'size': 1}, {}, path.parent / 'quarantine', 'input', 64,
        )
    assert seen == [64]


@pytest.mark.parametrize('member', [
    'work_local/INGEST/proof.data',
    'WORK_LOCAL/InGeSt/proof.data',
])
def test_reflection_mixed_case_ingest_uses_strict_stream_cap(member):
    from catchup_core import work_privacy

    assert work_privacy._reflection_ingest_name(member)
    assert work_privacy._work_local_name(member)


def test_pinned_reflection_stream_rejects_growth_past_cap():
    from catchup_core import work_privacy as privacy

    class Stream:
        def seek(self, offset):
            assert offset == 0
        def read(self, bound):
            assert bound == 65
            return b'x' * bound

    with pytest.raises(privacy.WorkPrivacyBlocked, match='byte bound'):
        privacy._read_pinned_member_streams({'proof': Stream()}, 64)


def test_reflection_ingest_missing_file_reaches_session_failure(monkeypatch, tmp_path):
    from work import reflect

    expected = object()
    monkeypatch.setattr(
        reflect, '_cmd_reflect_in_session',
        lambda args, state_dir, ingest_bound=None: expected,
    )

    result = reflect.cmd_reflect(
        SimpleNamespace(extra=['--ingest', str(tmp_path / 'missing.json')]),
    )

    assert result is expected


def test_reflection_replay_identity_is_case_insensitive(work, monkeypatch):
    from copy import deepcopy
    from pathlib import Path
    from work import reflect, reflect_ingest

    monkeypatch.setattr(reflect, 'check_stale_compaction', lambda: None)
    path = _publish_ingest(
        work, _reflection_payload_v2(), 'case-proof.json', run=False,
    )
    parsed = deepcopy(reflect_ingest.load_and_validate(path))
    first = reflect._canonical_ingest_identity(parsed)
    parsed.sources['Q1']['evidence_ref'] = parsed.sources['Q1']['evidence_ref'].swapcase()
    parsed.evidence_paths = [
        candidate.with_name(candidate.name.swapcase())
        for candidate in parsed.evidence_paths
    ]
    parsed.evidence_bytes = {
        str(Path(path).with_name(Path(path).name.swapcase())): raw
        for path, raw in parsed.evidence_bytes.items()
    }

    assert reflect._canonical_ingest_identity(parsed) == first


def test_reflection_replay_identity_keeps_source_ref_case_exact(work, monkeypatch):
    from copy import deepcopy
    from work import reflect, reflect_ingest

    monkeypatch.setattr(reflect, 'check_stale_compaction', lambda: None)
    path = _publish_ingest(
        work, _reflection_payload_v2(), 'case-source-ref.json', run=False,
    )
    parsed = deepcopy(reflect_ingest.load_and_validate(path))
    first = reflect._canonical_ingest_identity(parsed)
    parsed.items[0]['source_ref'] = parsed.items[0]['source_ref'].swapcase()

    assert reflect._canonical_ingest_identity(parsed) != first


def test_prior_ingest_events_skip_mixed_case_review_artifacts(work):
    from work import reflect

    review = work['state'] / 'reflections' / 'weekly-2026-W02.REVIEW.MD'
    wp.publish({
        review: (
            b"---\ningest_events:\n"
            b"  - source: Q1\n"
            b"    source_ref: review:must-not-count\n"
            b"    attribution: owner\n"
            b"    title: Approval-only event\n---\n"
        ),
    }, legacy=lambda: pytest.fail('legacy'))

    assert reflect._prior_ingest_events(work['state']) == []


def test_prior_ingest_events_ignore_non_markdown_files(work):
    from work import reflect

    ignored = work['state'] / 'reflections' / 'notes.txt'
    wp.publish(
        {ignored: b'not a reflection'},
        legacy=lambda: pytest.fail('legacy'),
    )

    assert reflect._prior_ingest_events(work['state']) == []


def test_reflection_rechecks_enrolled_evidence_at_consumption(work, monkeypatch):
    from work import reflect, reflect_ingest

    monkeypatch.setattr(reflect, 'check_stale_compaction', lambda: None)
    data = _reflection_payload_v2()
    path = _publish_ingest(
        work, data, 'evidence-recheck.json', run=False,
    )
    evidence = reflect_ingest.ingest_dir() / 'evidence-source-q1.json'
    persist = reflect._persist_reflection

    def change_evidence_then_persist(*args, **kwargs):
        evidence.write_bytes(b'changed')
        return persist(*args, **kwargs)

    monkeypatch.setattr(reflect, '_persist_reflection', change_evidence_then_persist)
    with pytest.raises(wp.WorkPublicationBlocked, match='evidence changed|drift'):
        reflect.cmd_reflect(
            SimpleNamespace(extra=['--ingest', str(path)]),
            state_dir=work['state'],
        )
    assert path.exists()


@requires_work_member_mutation
def test_reflection_state_and_review_records_fail_closed(work, monkeypatch):
    from work import reflect

    for malformed in (b"---\n[]\n---\n", b"---\nkey: value\n"):
        with pytest.raises(wp.WorkPublicationBlocked, match='malformed'):
            reflect._load_reflect_state(work['state'], raw_bytes=malformed)

    approval = work['state'] / 'reflections' / 'approval.review.md'
    work['make']().publish({
        'work_state/reflections/approval.review.md': b'not-frontmatter\n',
    })
    assert reflect._reviewed_historical_approval(
        approval, 'weekly', '2026-W01', 'identity',
    ) is False
    work['make']().publish({
        'work_state/reflections/approval.review.md':
            b"---\nreviewed: false\n---\n",
    })
    assert reflect._reviewed_historical_approval(
        approval, 'weekly', '2026-W01', 'identity',
    ) is False


def test_reflection_state_invalid_yaml_raises_publication_block(work):
    from work import reflect

    with pytest.raises(wp.WorkPublicationBlocked, match='malformed'):
        reflect._load_reflect_state(
            work['state'], raw_bytes=b"---\nlast_weekly_close: [\n---\n",
        )


def test_reflection_state_invalid_stored_close_fails_closed(work):
    from work import reflect

    for close in (
        b'definitely-not-a-time',
        b"2026-01-01T00:00:00",
        b"'2026-01-01T00:00:00'",
    ):
        with pytest.raises(wp.WorkPublicationBlocked, match='last_weekly_close'):
            reflect._load_reflect_state(
                work['state'],
                raw_bytes=b"---\nlast_weekly_close: " + close + b"\n---\n",
            )

    for invalid in (b'false', b'0', b'[]', b'null'):
        raw = b"---\nlast_weekly_close: " + invalid + b"\n---\n"
        if invalid == b'null':
            with pytest.raises(wp.WorkPublicationBlocked, match='last_weekly_close'):
                reflect._load_reflect_state(work['state'], raw_bytes=raw)
        else:
            with pytest.raises(wp.WorkPublicationBlocked, match='last_weekly_close'):
                reflect._load_reflect_state(work['state'], raw_bytes=raw)


def test_reflection_state_duplicate_frontmatter_keys_fail_closed(work):
    from work import reflect

    duplicate = (
        b"---\nlast_weekly_close: '2026-01-19T00:00:00Z'\n"
        b"last_weekly_close: '2026-01-01T00:00:00Z'\n---\n"
    )

    with pytest.raises(wp.WorkPublicationBlocked, match='duplicate'):
        reflect._load_reflect_state(work['state'], raw_bytes=duplicate)

    nested = (
        b"---\ndata_sources:\n  Q1:\n"
        b"    missing_since: '2026-01-01T00:00:00Z'\n"
        b"    missing_since: '2026-02-01T00:00:00Z'\n---\n"
    )
    with pytest.raises(wp.WorkPublicationBlocked, match='duplicate'):
        reflect._load_reflect_state(work['state'], raw_bytes=nested)


def test_bounded_publication_read_refuses_large_enrolled_member(
        work, monkeypatch, tmp_path):
    from lib import work_publication
    from work import reflect_ingest

    path = reflect_ingest.ingest_dir() / 'bounded-input.json'
    wp.publish({path: b'x' * 16}, legacy=lambda: pytest.fail('legacy'))
    with pytest.raises(wp.WorkPublicationBlocked, match='byte limit'):
        work_publication.read_bytes_bounded(path, 8)

    monkeypatch.setattr(work_publication, '_probe', lambda: None)
    local = tmp_path / 'local.bin'
    local.write_bytes(b'bounded')
    assert work_publication.read_bytes_bounded(local, 3) == b'boun'
    assert work_publication.read_bytes_bounded(tmp_path / 'missing', 3) is None


def test_bounded_publication_read_checks_size_before_session_inventory(
        work, monkeypatch):
    from lib import work_publication
    from work import reflect_ingest

    path = reflect_ingest.ingest_dir() / 'too-large-before-inventory.json'
    wp.publish({path: b'x' * 16}, legacy=lambda: pytest.fail('legacy'))
    monkeypatch.setattr(
        work_publication,
        '_Session',
        lambda _protocol: pytest.fail('session inventory hashed oversize input'),
    )

    with pytest.raises(wp.WorkPublicationBlocked, match='byte limit'):
        work_publication.read_bytes_bounded(path, 8)


@requires_work_member_mutation
def test_bounded_publication_read_checks_staged_bytes(work):
    from lib import work_publication
    from work import reflect_ingest

    path = reflect_ingest.ingest_dir() / 'staged-oversize.json'
    wp.publish({path: b'ok'}, legacy=lambda: pytest.fail('legacy'))
    with work_publication.session(), work_publication.batch():
        active = work_publication._current.get()
        active.batch[path.absolute()] = b'x' * 9
        with pytest.raises(wp.WorkPublicationBlocked, match='byte limit'):
            work_publication.read_bytes_bounded(path, 8)


def test_bounded_publication_read_limits_underlying_read(work, monkeypatch):
    from catchup_core import work_privacy
    from lib import work_publication
    from work import reflect_ingest

    path = reflect_ingest.ingest_dir() / 'bounded-small.json'
    wp.publish({path: b'bounded'}, legacy=lambda: pytest.fail('legacy'))
    limits = []
    original = work_privacy._read

    def inspect_limit(candidate, limit=None, *args, **kwargs):
        if limit is not None:
            limits.append(limit)
            return original(candidate, limit, *args, **kwargs)
        return original(candidate, *args, **kwargs)

    monkeypatch.setattr(work_privacy, '_read', inspect_limit)

    assert work_publication.read_bytes_bounded(path, 8) == b'bounded'
    assert limits and limits[0] <= 9


@requires_work_member_mutation
def test_reflection_deduplicates_same_event_across_overlapping_periods(
        work, monkeypatch):
    import yaml
    from work import reflect

    monkeypatch.setattr(reflect, 'check_stale_compaction', lambda: None)
    first = _reflection_payload_v2()
    _publish_ingest(work, first, 'overlap-first.json')
    overlap = _reflection_payload_v2()
    overlap.update(
        window_start='2026-01-05T00:00:00-03:00',
        window_end='2026-01-16T19:00:00-03:00',
    )
    for source in overlap['sources'].values():
        source.update(
            requested_start='2026-01-01T00:00:00-03:00',
            requested_end=overlap['window_end'],
            observed_start='2026-01-01T00:00:00-03:00',
            observed_end=overlap['window_end'],
        )
    _publish_ingest(work, overlap, 'overlap-second.json')

    artifact = work['state'] / 'reflections' / 'weekly-2026-W03.md'
    fm = yaml.safe_load(artifact.read_text().split('---', 2)[1])
    assert fm['accomplishment_count'] == 0
    assert fm['ingest_events'] == []


@requires_work_member_mutation
def test_reflection_ambiguous_same_title_event_is_held(work, monkeypatch):
    from work import reflect

    monkeypatch.setattr(reflect, 'check_stale_compaction', lambda: None)
    first = _reflection_payload_v2()
    _publish_ingest(work, first, 'title-first.json')
    changed = _reflection_payload_v2()
    changed.update(
        window_start='2026-01-10T00:00:00-03:00',
        window_end='2026-01-16T19:00:00-03:00',
    )
    changed['items'][0].update(
        source_ref='synthetic-mail-other',
        evidence_ref='evidence-synthetic-other',
        occurred_at='2026-01-15T10:00:00-03:00',
        observed_at='2026-01-16T18:00:00-03:00',
    )
    for source in changed['sources'].values():
        source.update(
            requested_start=changed['window_start'],
            requested_end=changed['window_end'],
            observed_start=changed['window_start'],
            observed_end=changed['window_end'],
        )
    path = _publish_ingest(work, changed, 'title-changed.json', run=False)

    result = reflect.cmd_reflect(
        SimpleNamespace(extra=['--ingest', str(path)]),
        state_dir=work['state'],
    )
    assert 'ambiguous' in result.lower()
    assert path.exists()


@requires_work_member_mutation
def test_reflection_v1_after_v2_carries_gap_forward(work, monkeypatch):
    import yaml
    from work import reflect

    monkeypatch.setattr(reflect, 'check_stale_compaction', lambda: None)
    v2 = _reflection_payload_v2()
    v2['sources']['Q1'].update(
        status='unavailable', observed_start=None, observed_end=None,
        complete=False,
    )
    v2['items'] = []
    _publish_ingest(work, v2, 'gap-v2.json')
    v1 = _reflection_payload()
    v1['window_start'] = '2026-01-10T00:00:00Z'
    v1['window_end'] = '2026-01-16T19:00:00Z'
    v1['items'] = []
    _publish_ingest(work, v1, 'after-gap-v1.json')
    fm = yaml.safe_load(
        (work['state'] / 'reflect-current.md').read_text().split('---', 2)[1],
    )
    assert fm['data_sources']['Q1']['missing_since'] == v2['sources']['Q1']['requested_start']


@requires_work_member_mutation
def test_reflection_v1_inferred_gap_is_persisted_as_missing_since(work, monkeypatch):
    import yaml
    from work import reflect

    monkeypatch.setattr(reflect, 'check_stale_compaction', lambda: None)
    work['make']().publish({
        'work_state/reflect-current.md': (
            b"---\n"
            b"reflection_window_start: '2026-01-01T00:00:00Z'\n"
            b"data_sources:\n"
            b"  Q1:\n"
            b"    status: unavailable\n"
            b"    note: old v1 gap\n---\n"
        ),
    })
    data = _reflection_payload()
    data.update(
        window_start='2026-01-10T00:00:00Z',
        window_end='2026-01-16T19:00:00Z',
    )
    data['items'] = []

    _publish_ingest(work, data, 'v1-inferred-gap.json')

    fm = yaml.safe_load(
        (work['state'] / 'reflect-current.md').read_text().split('---', 2)[1],
    )
    assert fm['data_sources']['Q1']['missing_since'] == '2026-01-01T00:00:00Z'


def test_reflection_v1_older_period_cannot_replace_newer_state(work, monkeypatch):
    import json
    from work import reflect, reflect_ingest

    monkeypatch.setattr(reflect, 'check_stale_compaction', lambda: None)
    work['make']().publish({
        'work_state/reflect-current.md':
            b"---\nlast_daily_close: '2026-01-20T00:00:00Z'\n"
            b"last_weekly_close: '2026-01-19T00:00:00Z'\n---\n",
    })
    path = reflect_ingest.ingest_dir() / 'older-v1.json'
    data = _reflection_payload()
    data['horizon'] = 'daily'
    wp.publish({path: json.dumps(data).encode()}, legacy=lambda: pytest.fail('legacy'))
    before = (work['state'] / 'reflect-current.md').read_bytes()
    generation_before = generation(work)

    result = reflect.cmd_reflect(
        SimpleNamespace(extra=['--ingest', str(path)]),
        state_dir=work['state'],
    )

    assert 'review' in result.lower() or 'historical' in result.lower()
    assert (work['state'] / 'reflect-current.md').read_bytes() == before
    assert generation(work) == generation_before
    assert path.exists()


def test_reflection_older_endpoint_does_not_replace_any_close(work, monkeypatch):
    import json
    from work import reflect, reflect_ingest

    monkeypatch.setattr(reflect, 'check_stale_compaction', lambda: None)
    work['make']().publish({
        'work_state/reflect-current.md':
            b"---\nlast_daily_close: '2026-01-20T00:00:00Z'\n"
            b"last_weekly_close: '2026-01-19T00:00:00Z'\n---\n",
    })
    data = _reflection_payload_v2()
    data['horizon'] = 'daily'
    path = reflect_ingest.ingest_dir() / 'older-any-close.json'
    wp.publish({path: json.dumps(data).encode()}, legacy=lambda: pytest.fail('legacy'))
    current = (work['state'] / 'reflect-current.md').read_bytes()
    before = generation(work)

    result = reflect.cmd_reflect(
        SimpleNamespace(extra=['--ingest', str(path)]),
        state_dir=work['state'],
    )

    assert 'review' in result.lower() or 'historical' in result.lower()
    assert path.exists()
    assert (work['state'] / 'reflect-current.md').read_bytes() == current
    assert generation(work) == before


def test_reflection_malformed_frontmatter_is_refused_without_write(work, monkeypatch):
    from work import reflect

    monkeypatch.setattr(reflect, 'check_stale_compaction', lambda: None)
    malformed = b"---\nlast_weekly_close: '2026-01-01T00:00:00Z'\nnot-a-delimiter\n"
    work['make']().publish({'work_state/reflect-current.md': malformed})
    before = generation(work)
    with pytest.raises(wp.WorkPublicationBlocked, match='malformed'):
        reflect.cmd_reflect(
            SimpleNamespace(extra=['weekly']),
            state_dir=work['state'],
        )
    assert (work['state'] / 'reflect-current.md').read_bytes() == malformed
    assert generation(work) == before


@requires_work_member_mutation
def test_reflection_bounded_large_input_does_not_block_next_run(work, monkeypatch):
    import json
    from work import reflect

    monkeypatch.setattr(reflect, 'check_stale_compaction', lambda: None)
    data = _reflection_payload_v2()
    data['items'] = [
        dict(
            data['items'][0],
            title=f'Synthetic delivered item {index:03d} ' + ('x' * 250),
            source_ref=f'synthetic-mail-{index:03d}',
            evidence_ref=f'evidence-synthetic-{index:03d}',
        )
        for index in range(250)
    ]
    raw = json.dumps(data).encode()
    assert len(raw) < 1024 * 1024
    _publish_ingest(work, data, 'large.json')
    assert (work['state'] / 'reflect-current.md').stat().st_size <= 15 * 1024
    next_data = _reflection_payload_v2() | {
        'window_start': '2026-01-10T00:00:00-03:00',
        'window_end': '2026-01-16T19:00:00-03:00',
    }
    next_data['items'] = []
    for source in next_data['sources'].values():
        source.update(
            requested_start=next_data['window_start'],
            requested_end=next_data['window_end'],
            observed_start=next_data['window_start'],
            observed_end=next_data['window_end'],
        )
    _publish_ingest(work, next_data, 'next.json')


@requires_work_member_mutation
def test_reflection_q3_completed_without_history_is_incomplete(work, monkeypatch):
    import yaml
    from work import reflect

    monkeypatch.setattr(reflect, 'check_stale_compaction', lambda: None)
    data = _reflection_payload_v2()
    data['items'][0].update(
        source='Q3', evidence='live', transition='completed',
        transition_at=data['items'][0]['occurred_at'],
    )
    data['items'][0].pop('owner_confirmation', None)
    data['items'][0]['_no_history'] = True
    _publish_ingest(work, data, 'no-transition-history.json')
    fm = yaml.safe_load(
        (work['state'] / 'reflect-current.md').read_text().split('---', 2)[1],
    )
    assert fm['data_sources']['Q3']['complete'] is False
    assert fm['data_sources']['Q3']['missing_since']


@requires_work_member_mutation
def test_reflection_source_gap_retains_individually_verified_items(work, monkeypatch):
    import yaml
    from work import reflect

    monkeypatch.setattr(reflect, 'check_stale_compaction', lambda: None)
    data = _reflection_payload_v2()
    data['sources']['Q1'].update(
        pagination_complete=False,
        complete=False,
    )

    _publish_ingest(work, data, 'partial-coverage-item.json')

    current = (work['state'] / 'reflect-current.md').read_text(encoding='utf-8')
    fm = yaml.safe_load(current.split('---', 2)[1])
    assert 'Delivered synthetic report' in current
    assert fm['accomplishment_count'] == 1
    assert fm['data_sources']['Q1']['complete'] is False
    assert fm['coverage_gap_sources'] == ['Q1']
    assert 'Coverage Gaps' in current
    assert any('incomplete' in note or 'coverage' in note
               for note in fm.get('review_notes', []))


@requires_work_member_mutation
@pytest.mark.parametrize('stdin', [False, True])
def test_reflection_ingest_keeps_window_provenance_and_registers(work, monkeypatch, stdin):
    import io
    import json
    import sys
    import yaml
    from work import reflect, reflect_ingest

    monkeypatch.setattr(reflect, 'check_stale_compaction', lambda: None)
    original = {
        work['state'] / 'reflect-current.md':
            b"---\ncarry_forward_ids: [WOI-001, WOI-002]\ncarry_forward_count: 2\n---\n",
        work['state'] / 'work-open-items.md': b'synthetic tasks unchanged\n',
        work['state'] / 'work-accomplishments.md': b'synthetic accomplishments unchanged\n',
    }
    work['make']().publish({'work_state/' + p.name: raw for p, raw in original.items()})
    raw = json.dumps(_reflection_payload())
    path = reflect_ingest.ingest_dir() / 'synthetic.json'
    if stdin:
        monkeypatch.setattr(sys, 'stdin', io.StringIO(raw))
    else:
        wp.publish({path: raw.encode()}, legacy=lambda: None)
    before = generation(work)
    args = SimpleNamespace(extra=['--ingest', '-' if stdin else str(path)])
    reflect.cmd_reflect(args, state_dir=work['state'])

    current = (work['state'] / 'reflect-current.md').read_text(encoding='utf-8')
    fm = yaml.safe_load(current.split('---', 2)[1])
    assert fm['last_weekly_close'] == '2026-01-09T20:00:00.125Z'
    assert fm['reflection_window_start'] == _reflection_payload()['window_start']
    assert fm['reflection_window_end'] == _reflection_payload()['window_end']
    assert fm['last_updated'] != fm['last_weekly_close']
    assert fm['carry_forward_ids'] == ['WOI-001', 'WOI-002']
    assert fm['carry_forward_count'] == 2
    assert fm['source'] == 'ingest'
    assert fm['current_week'] == '2026-W02'
    artifact = (work['state'] / 'reflections/weekly-2026-W02.md').read_text(encoding='utf-8')
    assert yaml.safe_load(artifact.split('---', 2)[1])['source'] == 'ingest'
    for text in (current, artifact):
        assert 'synthetic-mail-42' in text and 'signaled' in text
        assert 'Q5 sampled; not a census' in text
        assert '2026-01-09T20:00:00.125Z' in text
    for p, expected in original.items():
        if p.name != 'reflect-current.md':
            assert p.read_bytes() == expected
    assert not path.exists()
    assert generation(work) == before + 1
    assert work['make']().current()['generation'] == before + 1


@requires_work_member_mutation
@pytest.mark.parametrize('failure', ['intent', 'deletion'])
def test_reflection_ingest_commit_fault_rolls_forward_atomically(
        work, monkeypatch, failure):
    import json
    from work import reflect, reflect_ingest

    protocol = work['make']()
    wp.set_protocol_factory(lambda: protocol)
    monkeypatch.setattr(reflect, 'check_stale_compaction', lambda: None)
    raw = json.dumps(_reflection_payload()).encode()
    path = reflect_ingest.ingest_dir() / 'synthetic.json'
    neighbor = reflect_ingest.ingest_dir() / 'neighbor.json'
    wp.publish(
        {path: raw, neighbor: b'neighbor remains'},
        legacy=lambda: pytest.fail('legacy'),
    )
    before = protocol.current()['generation']
    original_observe = protocol.observe

    def fault(event):
        original_observe(event)
        if failure == 'intent' and event == 'intent':
            raise wp.WorkPublicationBlocked('synthetic commit fault')
        if failure == 'deletion' and event == 'member' and not path.exists():
            raise wp.WorkPublicationBlocked('synthetic deletion fault')

    monkeypatch.setattr(protocol, 'observe', fault)
    with pytest.raises(wp.WorkPublicationBlocked, match='synthetic'):
        reflect.cmd_reflect(
            SimpleNamespace(extra=['--ingest', str(path)]),
            state_dir=work['state'],
        )
    assert neighbor.read_bytes() == b'neighbor remains'
    monkeypatch.setattr(protocol, 'observe', original_observe)
    protocol.recover_pending()
    assert not path.exists()
    assert neighbor.read_bytes() == b'neighbor remains'
    assert (work['state'] / 'reflect-current.md').exists()
    assert (work['state'] / 'reflections/weekly-2026-W02.md').exists()
    assert protocol.current()['generation'] == before + 1


def test_reflection_ingest_changed_mid_run_is_refused_and_unpublished(
        work, monkeypatch):
    import json
    from work import reflect, reflect_ingest

    monkeypatch.setattr(reflect, 'check_stale_compaction', lambda: None)
    original = json.dumps(_reflection_payload()).encode()
    path = reflect_ingest.ingest_dir() / 'synthetic.json'
    neighbor = reflect_ingest.ingest_dir() / 'neighbor.json'
    wp.publish(
        {path: original, neighbor: b'neighbor remains'},
        legacy=lambda: pytest.fail('legacy'),
    )
    persist = reflect._persist_reflection

    def change_then_persist(*args, **kwargs):
        path.write_bytes(b'changed outside the journal')
        return persist(*args, **kwargs)

    monkeypatch.setattr(reflect, '_persist_reflection', change_then_persist)
    with pytest.raises(wp.WorkPublicationBlocked, match='changed|drift'):
        reflect.cmd_reflect(
            SimpleNamespace(extra=['--ingest', str(path)]),
            state_dir=work['state'],
        )
    assert path.read_bytes() == b'changed outside the journal'
    assert neighbor.read_bytes() == b'neighbor remains'
    assert not (work['state'] / 'reflect-current.md').exists()
    assert not (work['state'] / 'reflections').exists()


@requires_work_member_mutation
def test_reflection_ingest_conflicting_batch_same_period_is_refused(
        work, monkeypatch):
    import json
    from work import reflect, reflect_ingest

    monkeypatch.setattr(reflect, 'check_stale_compaction', lambda: None)
    first = _reflection_payload()
    first_path = reflect_ingest.ingest_dir() / 'first.json'
    wp.publish(
        {first_path: json.dumps(first).encode()},
        legacy=lambda: pytest.fail('legacy'),
    )
    reflect.cmd_reflect(
        SimpleNamespace(extra=['--ingest', str(first_path)]),
        state_dir=work['state'],
    )
    artifact = work['state'] / 'reflections/weekly-2026-W02.md'
    before_current = (work['state'] / 'reflect-current.md').read_bytes()
    before_artifact = artifact.read_bytes()
    second = _reflection_payload()
    second['items'][0]['title'] = 'Different synthetic report'
    second_path = reflect_ingest.ingest_dir() / 'second.json'
    second_raw = json.dumps(second).encode()
    wp.publish({second_path: second_raw}, legacy=lambda: pytest.fail('legacy'))
    before_generation = generation(work)

    with pytest.raises(wp.WorkPublicationBlocked, match='different ingest batch'):
        reflect.cmd_reflect(
            SimpleNamespace(extra=['--ingest', str(second_path)]),
            state_dir=work['state'],
        )
    assert second_path.read_bytes() == second_raw
    assert (work['state'] / 'reflect-current.md').read_bytes() == before_current
    assert artifact.read_bytes() == before_artifact
    assert generation(work) == before_generation


@requires_work_member_mutation
def test_reflection_ingest_retries_same_batch_without_period_conflict(
        work, monkeypatch):
    import json
    import yaml
    from work import reflect, reflect_ingest

    monkeypatch.setattr(reflect, 'check_stale_compaction', lambda: None)
    raw = json.dumps(_reflection_payload()).encode()
    first = reflect_ingest.ingest_dir() / 'first.json'
    wp.publish({first: raw}, legacy=lambda: pytest.fail('legacy'))
    reflect.cmd_reflect(
        SimpleNamespace(extra=['--ingest', str(first)]),
        state_dir=work['state'],
    )
    artifact = work['state'] / 'reflections/weekly-2026-W02.md'
    artifact_before = artifact.read_bytes()
    retry = reflect_ingest.ingest_dir() / 'retry.json'
    wp.publish({retry: raw}, legacy=lambda: pytest.fail('legacy'))
    reflect.cmd_reflect(
        SimpleNamespace(extra=['--ingest', str(retry)]),
        state_dir=work['state'],
    )
    assert not retry.exists()
    assert artifact.read_bytes() == artifact_before
    fm = yaml.safe_load(artifact.read_text(encoding='utf-8').split('---', 2)[1])
    assert fm['ingest_batch_id']


@requires_work_member_mutation
def test_reflection_ingest_older_exact_replay_preserves_newer_outputs(
        work, monkeypatch):
    import json
    from work import reflect, reflect_ingest

    monkeypatch.setattr(reflect, 'check_stale_compaction', lambda: None)
    older = _reflection_payload()
    older_raw = json.dumps(older).encode()
    older_path = reflect_ingest.ingest_dir() / 'older.json'
    wp.publish({older_path: older_raw}, legacy=lambda: pytest.fail('legacy'))
    reflect.cmd_reflect(
        SimpleNamespace(extra=['--ingest', str(older_path)]),
        state_dir=work['state'],
    )

    newer = _reflection_payload()
    newer['window_start'] = '2026-01-10T00:00:00Z'
    newer['window_end'] = '2026-01-16T20:00:00.125Z'
    newer['items'][0]['title'] = 'Delivered newer synthetic report'
    newer_path = reflect_ingest.ingest_dir() / 'newer.json'
    wp.publish({newer_path: json.dumps(newer).encode()}, legacy=lambda: pytest.fail('legacy'))
    reflect.cmd_reflect(
        SimpleNamespace(extra=['--ingest', str(newer_path)]),
        state_dir=work['state'],
    )
    current = work['state'] / 'reflect-current.md'
    older_artifact = work['state'] / 'reflections/weekly-2026-W02.md'
    outputs = (current.read_bytes(), older_artifact.read_bytes())

    replay_path = reflect_ingest.ingest_dir() / 'older-replay.json'
    wp.publish({replay_path: older_raw}, legacy=lambda: pytest.fail('legacy'))
    before_commit = generation(work)
    reflect.cmd_reflect(
        SimpleNamespace(extra=['--ingest', str(replay_path)]),
        state_dir=work['state'],
    )

    assert not replay_path.exists()
    assert (current.read_bytes(), older_artifact.read_bytes()) == outputs
    assert generation(work) == before_commit + 1


@requires_work_member_mutation
def test_daily_reflection_ingest_exact_replay_preserves_newer_outputs(
        work, monkeypatch):
    import json
    from work import reflect, reflect_ingest

    monkeypatch.setattr(reflect, 'check_stale_compaction', lambda: None)
    older = _reflection_payload()
    older['horizon'] = 'daily'
    older['window_end'] = '2026-01-01T23:59:00Z'
    older_raw = json.dumps(older).encode()
    older_path = reflect_ingest.ingest_dir() / 'older-daily.json'
    wp.publish({older_path: older_raw}, legacy=lambda: pytest.fail('legacy'))
    reflect.cmd_reflect(
        SimpleNamespace(extra=['--ingest', str(older_path)]),
        state_dir=work['state'],
    )

    newer = _reflection_payload()
    newer.update(
        horizon='daily',
        window_start='2026-01-01T00:00:00Z',
        window_end='2026-01-02T23:59:00Z',
    )
    newer['items'][0]['title'] = 'Delivered newer synthetic daily report'
    newer_path = reflect_ingest.ingest_dir() / 'newer-daily.json'
    wp.publish({newer_path: json.dumps(newer).encode()}, legacy=lambda: pytest.fail('legacy'))
    reflect.cmd_reflect(
        SimpleNamespace(extra=['--ingest', str(newer_path)]),
        state_dir=work['state'],
    )
    current = work['state'] / 'reflect-current.md'
    older_artifact = work['state'] / 'reflections/daily-2026-01-01.md'
    outputs = (current.read_bytes(), older_artifact.read_bytes())

    replay_path = reflect_ingest.ingest_dir() / 'older-daily-replay.json'
    wp.publish({replay_path: older_raw}, legacy=lambda: pytest.fail('legacy'))
    before_commit = generation(work)
    reflect.cmd_reflect(
        SimpleNamespace(extra=['--ingest', str(replay_path)]),
        state_dir=work['state'],
    )

    assert not replay_path.exists()
    assert (current.read_bytes(), older_artifact.read_bytes()) == outputs
    assert generation(work) == before_commit + 1


@pytest.mark.parametrize('raw', [
    b'\xff' * 64,
    b'---\nsynthetic: [unterminated\n---\n' * 4,
])
def test_reflection_size_guard_checks_raw_bytes_before_decode(
        work, monkeypatch, raw):
    from work import reflect

    monkeypatch.setattr(reflect, 'check_stale_compaction', lambda: None)
    monkeypatch.setattr(reflect, 'run_full_sweep', Mock(return_value=_synthetic_sweep()))
    monkeypatch.setattr(reflect, 'SIZE_GUARD_BYTES', 32)
    work['make']().publish(
        {'work_state/reflect-current.md': raw},
    )
    before = (work['state'] / 'reflect-current.md').read_bytes()

    with pytest.raises(SystemExit):
        reflect.cmd_reflect(
            SimpleNamespace(extra=['weekly']),
            state_dir=work['state'],
        )

    assert (work['state'] / 'reflect-current.md').read_bytes() == before


def test_reflection_ingest_reads_prior_state_from_pinned_session(
        work, monkeypatch):
    import json
    from work import reflect, reflect_ingest

    monkeypatch.setattr(reflect, 'check_stale_compaction', lambda: None)
    raw = json.dumps(_reflection_payload()).encode()
    path = reflect_ingest.ingest_dir() / 'synthetic.json'
    wp.publish({path: raw}, legacy=lambda: pytest.fail('legacy'))
    acquire = reflect._acquire_lock

    def acquire_then_change(*args, **kwargs):
        session_id = acquire(*args, **kwargs)
        work['make']().publish({
            'work_state/reflect-current.md': b'---\ncarry_forward_ids: [OTHER]\n---\n',
        })
        return session_id

    monkeypatch.setattr(reflect, '_acquire_lock', acquire_then_change)
    with pytest.raises(wp.WorkPublicationBlocked, match='stale|changed'):
        reflect.cmd_reflect(
            SimpleNamespace(extra=['--ingest', str(path)]),
            state_dir=work['state'],
        )
    assert path.read_bytes() == raw
    assert not (work['state'] / 'reflections').exists()


@pytest.mark.parametrize('horizon,start,end,week', [
    ('daily', '2026-01-01T00:00:00Z', '2026-01-09T20:00:00.125Z', '2026-W02'),
    ('monthly', '2025-12-01T00:00:00Z', '2026-01-01T00:00:00Z', '2026-W01'),
    ('quarterly', '2025-10-01T00:00:00Z', '2026-01-01T00:00:00Z', '2026-W01'),
])
def test_reflection_ingest_uses_window_week_for_every_horizon(
        work, monkeypatch, horizon, start, end, week):
    import io
    import json
    import sys
    import yaml
    from work import reflect

    monkeypatch.setattr(reflect, 'check_stale_compaction', lambda: None)
    data = _reflection_payload()
    data['horizon'] = horizon
    data['window_start'], data['window_end'] = start, end
    monkeypatch.setattr(sys, 'stdin', io.BytesIO(json.dumps(data).encode()))
    reflect.cmd_reflect(
        SimpleNamespace(extra=['--ingest', '-']),
        state_dir=work['state'],
    )
    fm = yaml.safe_load(
        (work['state'] / 'reflect-current.md').read_text(encoding='utf-8').split('---', 2)[1]
    )
    assert fm['current_week'] == week


@requires_work_member_mutation
def test_reflection_ingest_preserves_unadvanced_close_verbatim(work, monkeypatch):
    import json
    import yaml
    from work import reflect, reflect_ingest

    monkeypatch.setattr(reflect, 'check_stale_compaction', lambda: None)
    stored = '2025-12-31T23:59:59.1234567+00:00'
    work['make']().publish({
        'work_state/reflect-current.md':
            f"---\nlast_weekly_close: '{stored}'\n---\n".encode(),
    })
    data = _reflection_payload()
    data['sources']['Q1']['status'] = 'unavailable'
    data['sources']['Q2']['status'] = 'unavailable'
    path = reflect_ingest.ingest_dir() / 'synthetic.json'
    wp.publish({path: json.dumps(data).encode()}, legacy=lambda: pytest.fail('legacy'))
    reflect.cmd_reflect(
        SimpleNamespace(extra=['--ingest', str(path)]),
        state_dir=work['state'],
    )
    current = yaml.safe_load(
        (work['state'] / 'reflect-current.md').read_text(encoding='utf-8').split('---', 2)[1]
    )
    assert current['last_weekly_close'] == stored


@pytest.mark.parametrize('invalid', [False, True])
def test_reflection_ingest_failure_keeps_input_and_generation(work, monkeypatch, invalid):
    import json
    from work import reflect, reflect_ingest

    monkeypatch.setattr(reflect, 'check_stale_compaction', lambda: None)
    data = _reflection_payload()
    if invalid:
        data['schema_version'] = 999
    else:
        monkeypatch.setattr(reflect, '_persist_reflection',
                            Mock(side_effect=wp.WorkPublicationBlocked('synthetic refusal')))
    raw = json.dumps(data).encode()
    path = reflect_ingest.ingest_dir() / 'synthetic.json'
    wp.publish({path: raw}, legacy=lambda: None)
    before = generation(work)
    error = reflect_ingest.IngestError if invalid else wp.WorkPublicationBlocked
    with pytest.raises(error):
        reflect.cmd_reflect(SimpleNamespace(extra=['--ingest', str(path)]), state_dir=work['state'])
    assert path.read_bytes() == raw
    assert not (work['state'] / 'reflect-current.md').exists()
    assert generation(work) == before
    assert work['make']().current()['generation'] == before


def test_reflection_lock_and_audit_are_owner_private_when_enrolled(work, monkeypatch):
    from work import reflect

    monkeypatch.setattr(reflect, 'check_stale_compaction', lambda: None)
    monkeypatch.setattr(reflect, '_execute_reflection', Mock(return_value='synthetic complete'))
    args = SimpleNamespace(extra=['weekly'])

    assert reflect.cmd_reflect(args, state_dir=work['state']) == 'synthetic complete'
    assert not (work['state'] / '.reflect-lock').exists()
    assert not (work['state'] / 'work-audit.jsonl').exists()
    audit = wp.staging_dir() / 'work-audit.jsonl'
    assert audit.exists()
    assert 'reflect_start' in audit.read_text(encoding='utf-8')


def test_reflection_force_cannot_replace_an_enrolled_operation_lock(work, monkeypatch):
    from work import reflect

    monkeypatch.setattr(reflect, 'check_stale_compaction', lambda: None)
    monkeypatch.setattr(reflect, '_check_size_guard', lambda **_: None)
    args = SimpleNamespace(extra=['weekly', '--force'])

    with pytest.raises(wp.WorkPublicationBlocked, match='forced reflection lock'):
        reflect.cmd_reflect(args, state_dir=work['state'])

    assert not (work['state'] / '.reflect-lock').exists()
    assert not (wp.staging_dir() / '.reflect-lock').exists()
    assert generation(work) == 1


def test_reflection_backfill_unbound_scrape_input_is_held(work):
    from work import reflect

    args = SimpleNamespace(extra=['--backfill'])
    with pytest.raises(wp.WorkPublicationBlocked, match='outside the bound Work roots'):
        reflect.cmd_reflect(args, state_dir=work['state'])

    assert not (work['state'] / 'reflections').exists()
    assert generation(work) == 1


def _publish_scrape_file(root, year, name, header):
    path = root / year / name
    content = f'{header}\n\n## Calendar\n\n- Synthetic meeting\n'
    wp.publish_text(path, content, legacy=lambda: pytest.fail('legacy'))
    return path


def test_regenerate_reflections_publishes_all_weeks_as_one_generation(work, monkeypatch):
    from work import regenerate_reflections as regenerate

    scrape = work['state'] / 'work-scrape'
    with wp.batch():
        _publish_scrape_file(scrape, '2026', 'week-1.md', 'January 5 – 11, 2026')
        _publish_scrape_file(scrape, '2026', 'week-2.md', 'January 12 – 18, 2026')
    monkeypatch.setattr(regenerate, 'SCRAPE_DIR', scrape)
    monkeypatch.setattr(regenerate, 'REFLECTIONS_DIR', work['state'] / 'reflections')

    regenerate.main()

    assert len(list((work['state'] / 'reflections').glob('weekly-*.md'))) == 2
    assert generation(work) == 3


def test_regenerate_failure_publishes_no_week(work, monkeypatch):
    from work import regenerate_reflections as regenerate

    scrape = work['state'] / 'work-scrape'
    with wp.batch():
        _publish_scrape_file(scrape, '2026', 'week-1.md', 'January 5 – 11, 2026')
        _publish_scrape_file(scrape, '2026', 'week-2.md', 'January 12 – 18, 2026')
    original = regenerate.build_reflection

    def fail_second(*args):
        if args[1] == '2026-W03':
            raise RuntimeError('synthetic build failure')
        return original(*args)

    monkeypatch.setattr(regenerate, 'SCRAPE_DIR', scrape)
    monkeypatch.setattr(regenerate, 'REFLECTIONS_DIR', work['state'] / 'reflections')
    monkeypatch.setattr(regenerate, 'build_reflection', fail_second)

    with pytest.raises(RuntimeError, match='synthetic build failure'):
        regenerate.main()

    assert not (work['state'] / 'reflections').exists()
    assert generation(work) == 2


def test_regenerate_unbound_scrape_input_is_held(work, monkeypatch):
    from work import regenerate_reflections as regenerate

    monkeypatch.setattr(regenerate, 'SCRAPE_DIR', work['tmp'] / 'unbound-scrape')
    monkeypatch.setattr(regenerate, 'REFLECTIONS_DIR', work['state'] / 'reflections')

    with pytest.raises(wp.WorkPublicationBlocked, match='outside the bound Work roots'):
        regenerate.main()

    assert not (work['state'] / 'reflections').exists()
    assert generation(work) == 1
