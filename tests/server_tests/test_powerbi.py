"""Power BI embedding: access control, configuration and the embed result, with Power BI and Azure stubbed."""
import datetime as dt
import json
from types import SimpleNamespace

import anvil.server
import anvil.users
import pytest
from anvil.tables import app_tables
from SLPHA___D365___Reports import PowerBI as pbi

CONFIG = {name: name + '-value' for name in pbi.SETTINGS}


@pytest.fixture
def user():
    row = app_tables.users.add_row(email='pbi-test@example.test', enabled=True, can_view_finance_exports=True, can_sync_finance=False, can_admin_finance_sync=False)
    anvil.users.force_login(row)
    yield row
    anvil.users.logout()
    row.delete()


def fake_requests(report_status=200, expiry=None):
    expiry = expiry or (dt.datetime.now(dt.timezone.utc) + dt.timedelta(hours=1)).strftime('%Y-%m-%dT%H:%M:%SZ')
    def reply(status, body):
        return SimpleNamespace(status_code=status, text=json.dumps(body) if status == 200 else 'no access', headers={'RequestId': 'r1'}, json=lambda: body)
    def get(url, headers, timeout):
        assert headers['Authorization'] == 'Bearer aad-token'
        assert url == 'https://api.powerbi.com/v1.0/myorg/groups/pbi_workspace_id-value/reports/pbi_report_id-value'
        return reply(report_status, {'id': 'pbi_report_id-value', 'name': 'Finance dashboard', 'embedUrl': 'https://app.powerbi.com/reportEmbed?x=1', 'datasetId': 'ds'})
    def post(url, json, headers, timeout):
        assert url.endswith('/GenerateToken')
        assert json == {'reports': [{'id': 'pbi_report_id-value'}], 'datasets': [{'id': 'ds'}], 'targetWorkspaces': [{'id': 'pbi_workspace_id-value'}]}
        return reply(200, {'tokenId': 't1', 'token': 'embed-token', 'expiration': expiry})
    return SimpleNamespace(get=get, post=post)


def test_embed_info_for_the_configured_report_only(user, monkeypatch):
    monkeypatch.setattr(pbi, 'settings', lambda: CONFIG)
    monkeypatch.setattr(pbi, 'access_token', lambda config: 'aad-token')
    monkeypatch.setattr(pbi, 'requests', fake_requests())
    result = pbi.pbi_embed_info()
    assert result['state'] == 'ready' and result['report_name'] == 'Finance dashboard'
    assert result['access_token'] == 'embed-token' and result['embed_url'].startswith('https://app.powerbi.com/')
    assert 3000 < result['expires_in'] <= 3600


def test_setup_and_service_failures_are_reported_plainly(user, monkeypatch):
    monkeypatch.setattr(pbi, 'settings', lambda: None)
    assert pbi.pbi_embed_info()['state'] == 'setup_required'
    monkeypatch.setattr(pbi, 'settings', lambda: CONFIG)
    monkeypatch.setattr(pbi, 'access_token', lambda config: 'aad-token')
    monkeypatch.setattr(pbi, 'requests', fake_requests(report_status=403))
    result = pbi.pbi_embed_info()
    assert result['state'] == 'error' and '403' in result['message'] and 'no access' in result['message']
    def denied(config):
        raise pbi.PowerBIError('Azure rejected the Power BI service principal: AADSTS7000215: Invalid client secret')
    monkeypatch.setattr(pbi, 'access_token', denied)
    result = pbi.pbi_embed_info()
    assert result['state'] == 'error' and 'Invalid client secret' in result['message']


def test_blank_secrets_mean_not_configured():
    assert pbi.settings() is None


def test_embed_info_requires_a_finance_user(user):
    user['can_view_finance_exports'] = False
    with pytest.raises(anvil.server.PermissionDenied):
        pbi.pbi_embed_info()
    anvil.users.logout()
    with pytest.raises(anvil.server.PermissionDenied):
        pbi.pbi_embed_info()


# ---- downloads: Export To File ------------------------------------------------------------------
PAGES = {'value': [{'name': 'ReportSection2', 'displayName': 'Cash flow', 'order': 1}, {'name': 'ReportSection1', 'displayName': 'Income & Expenditure', 'order': 0}]}


def export_requests(statuses=('Running', 'Succeeded'), start_status=202, content=b'%PDF-fake', extension='.pdf', start_text='denied', dedicated=False):
    calls = []
    def reply(status, body=None, raw=b'', text='denied'):
        return SimpleNamespace(status_code=status, text=text, headers={}, json=lambda: body, content=raw)
    def get(url, headers, timeout, params=None):
        calls.append(('GET', url))
        if url == 'https://api.powerbi.com/v1.0/myorg/groups':
            assert params == {'$filter': "id eq 'pbi_workspace_id-value'"}
            return reply(200, {'value': [{'id': 'pbi_workspace_id-value', 'isOnDedicatedCapacity': dedicated}]})
        assert headers['Authorization'] == 'Bearer aad-token'
        base = 'https://api.powerbi.com/v1.0/myorg/groups/pbi_workspace_id-value/reports/pbi_report_id-value'
        if url == base + '/pages':
            return reply(200, PAGES)
        if url == base + '/exports/exp1/file':
            return reply(200, raw=content)
        assert url == base + '/exports/exp1'
        status = statuses[min(sum(1 for c in calls if c[1].endswith('/exp1')) - 1, len(statuses) - 1)]
        return reply(200, {'status': status, 'percentComplete': 50 if status == 'Running' else 100, 'resourceFileExtension': extension, 'error': 'boom'})
    def post(url, json, headers, timeout):
        calls.append(('POST', url, json))
        assert url.endswith('/reports/pbi_report_id-value/ExportTo')
        return reply(start_status, {'id': 'exp1'}, text=start_text)
    return SimpleNamespace(get=get, post=post, RequestException=Exception), calls


@pytest.fixture
def exporter(monkeypatch):
    monkeypatch.setattr(pbi, 'settings', lambda: CONFIG)
    monkeypatch.setattr(pbi, 'access_token', lambda config: 'aad-token')
    monkeypatch.setattr(pbi.time, 'sleep', lambda seconds: None)


def test_pages_are_listed_in_report_order(user, exporter, monkeypatch):
    monkeypatch.setattr(pbi, 'requests', export_requests()[0])
    assert pbi.pbi_pages() == {'state': 'ready', 'pages': [{'name': 'ReportSection1', 'title': 'Income & Expenditure'}, {'name': 'ReportSection2', 'title': 'Cash flow'}]}


def test_one_page_export_waits_for_power_bi_and_returns_the_file(exporter, monkeypatch):
    fake, calls = export_requests()
    monkeypatch.setattr(pbi, 'requests', fake)
    state = {}
    media = pbi.run_export(state, 'a@example.test', 'ReportSection1', 'PDF')
    assert media.get_bytes() == b'%PDF-fake' and media.name == 'SLPHA_PowerBI_Income_Expenditure.pdf' and media.content_type == 'application/pdf'
    assert [c for c in calls if c[0] == 'POST'][0][2] == {'format': 'PDF', 'powerBIReportConfiguration': {'pages': [{'pageName': 'ReportSection1'}]}}
    assert (state['finished'], state['percent'], state['error'], state['owner']) == (True, 100, None, 'a@example.test')


def test_whole_report_png_comes_back_as_a_zip(exporter, monkeypatch):
    fake, calls = export_requests(statuses=('Succeeded',), extension='.zip', content=b'PK-fake')
    monkeypatch.setattr(pbi, 'requests', fake)
    media = pbi.run_export({}, 'a@example.test', None, 'PNG')
    assert media.name == 'SLPHA_PowerBI_All_pages.zip' and media.content_type == 'application/zip'
    assert [c for c in calls if c[0] == 'POST'][0][2] == {'format': 'PNG'}


def test_export_failures_are_reported_plainly(exporter, monkeypatch):
    for kwargs, text in (({'start_status': 403}, 'start the export'), ({'statuses': ('Failed',)}, 'boom')):
        monkeypatch.setattr(pbi, 'requests', export_requests(**kwargs)[0])
        state = {}
        assert pbi.run_export(state, 'a@example.test', None, 'PDF') is None
        assert state['finished'] and text in state['error']
    monkeypatch.setattr(pbi, 'requests', export_requests(start_status=404, start_text='{"error":{"code":"FeatureNotAvailableError"}}')[0])
    state = {}
    assert pbi.run_export(state, 'a@example.test', None, 'PDF') is None
    assert 'FeatureNotAvailableError' in state['error'] and 'is NOT on a dedicated capacity' in state['error'] and 'print or save a page as PDF' in state['error']
    monkeypatch.setattr(pbi, 'requests', export_requests()[0])
    state = {}
    assert pbi.run_export(state, 'a@example.test', 'Nope', 'PDF') is None and 'no longer exists' in state['error']
    monkeypatch.setattr(pbi, 'EXPORT_TIMEOUT_SECONDS', -1)
    monkeypatch.setattr(pbi, 'requests', export_requests(statuses=('Running',))[0])
    state = {}
    assert pbi.run_export(state, 'a@example.test', None, 'PDF') is None and 'took longer' in state['error']
    monkeypatch.setattr(pbi, 'settings', lambda: None)
    state = {}
    assert pbi.run_export(state, 'a@example.test', None, 'PDF') is None and 'not all set' in state['error']


def test_export_start_validates_requests_and_needs_setup(user, monkeypatch):
    for bad in (lambda: pbi.pbi_export_start(None, 'DOCX'), lambda: pbi.pbi_export_start('', 'PDF'), lambda: pbi.pbi_export_start(5, 'PDF'), lambda: pbi.pbi_export_start('x' * 300, 'PDF')):
        with pytest.raises(ValueError):
            bad()
    monkeypatch.setattr(pbi, 'settings', lambda: None)
    assert pbi.pbi_export_start(None, 'PDF')['state'] == 'setup_required'
    user['can_view_finance_exports'] = False
    with pytest.raises(anvil.server.PermissionDenied):
        pbi.pbi_export_start(None, 'PDF')


def test_export_poll_belongs_to_the_user_who_started_it(user, monkeypatch):
    class Task:
        def __init__(self, state, completed=True, value=None):
            self.state, self.completed, self.value = state, completed, value
        def get_state(self):
            return self.state
        def is_completed(self):
            return self.completed
        def get_return_value(self):
            return self.value
    mine = {'owner': 'pbi-test@example.test', 'percent': 100, 'error': None, 'finished': True}
    monkeypatch.setattr(anvil.server, 'get_background_task', lambda task_id: Task(mine, value='the-file'))
    assert pbi.pbi_export_poll('t') == {'done': True, 'percent': 100, 'error': None, 'media': 'the-file'}
    monkeypatch.setattr(anvil.server, 'get_background_task', lambda task_id: Task({'owner': 'pbi-test@example.test', 'percent': 40, 'finished': False}, completed=False))
    assert pbi.pbi_export_poll('t') == {'done': False, 'percent': 40, 'error': None, 'media': None}
    monkeypatch.setattr(anvil.server, 'get_background_task', lambda task_id: Task({'owner': 'pbi-test@example.test', 'error': 'denied', 'finished': True}))
    assert pbi.pbi_export_poll('t')['error'] == 'denied'
    monkeypatch.setattr(anvil.server, 'get_background_task', lambda task_id: Task({'owner': 'pbi-test@example.test'}, completed=True))
    assert 'could not be completed' in pbi.pbi_export_poll('t')['error']
    monkeypatch.setattr(anvil.server, 'get_background_task', lambda task_id: Task({'owner': 'someone.else@example.test', 'finished': True}))
    with pytest.raises(anvil.server.PermissionDenied):
        pbi.pbi_export_poll('t')
