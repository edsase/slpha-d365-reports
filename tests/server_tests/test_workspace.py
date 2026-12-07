import pytest
from SLPHA___D365___Reports import ReportService as service

@pytest.fixture
def finance(monkeypatch):
    user = {'enabled': True, 'can_sync_finance': True, 'can_view_finance_exports': True, 'finance_admin': False}
    monkeypatch.setattr(service.anvil.users, 'get_user', lambda: user)
    return user

def test_anonymous_cannot_read_or_refresh(monkeypatch):
    monkeypatch.setattr(service.anvil.users, 'get_user', lambda: None)
    assert service.fw_report('metadata')['state'] == 'permission_denied'
    assert service.fw_refresh('request')['state'] == 'permission_denied'

def test_permissions_are_independent(finance):
    finance['can_sync_finance'] = False
    assert service.fw_refresh()['state'] == 'permission_denied'
    assert service.fw_report('metadata')['state'] == 'not_connected'
    assert service.fw_report('admin')['state'] == 'permission_denied'

def test_duplicate_refresh_joins_without_enqueuing(finance, monkeypatch):
    calls = []
    def call(name, *args):
        calls.append(name)
        return {'active': {'job_id': 'existing', 'status': 'verifying'}, 'can_start': True}
    monkeypatch.setattr(service.anvil.server, 'call', call)
    result = service.fw_refresh('request')
    assert result['created'] is False
    assert result['job']['status'] == 'verifying'
    assert calls == ['bc_refresh_status']

def test_offline_queue_is_allowed(finance, monkeypatch):
    def call(name, *args):
        if name == 'bc_refresh_status':
            return {'active': None, 'can_start': True, 'worker_online': False}
        assert args == ('finance',)
        return {'created': True, 'job': {'job_id': 'queued', 'status': 'queued', 'lease_token': 'private'}}
    monkeypatch.setattr(service.anvil.server, 'call', call)
    result = service.fw_refresh('request')
    assert result['created'] is True
    assert 'lease_token' not in result['job']

def test_verification_and_previous_success_survive_failure(finance, monkeypatch):
    status = {'active': {'status': 'verifying', 'bytes_uploaded': 100, 'bytes_total': 100}, 'latest': {'job_id': 'good', 'status': 'completed'}, 'recent': {'status': 'failed', 'error': 'File validation failed'}, 'worker_online': True, 'can_start': True}
    monkeypatch.setattr(service.anvil.server, 'call', lambda *args: status)
    result = service.fw_refresh()
    assert result['active']['status'] == 'verifying'
    assert result['latest']['job_id'] == 'good'
    assert result['recent']['status'] == 'failed'

@pytest.mark.parametrize('action', ['dashboard', 'report', 'ask', 'artifact_download'])
def test_missing_services_are_explicit(finance, action):
    assert service.fw_report(action, {'report': 'pl'})['state'] == 'not_connected'

def test_bounded_queries(finance):
    assert service.fw_report('report', {'report': 'pl'}, page=-1)['state'] == 'validation_failed'
    assert service.fw_report('report', {'report': 'pl'}, search='x'*201)['state'] == 'validation_failed'

def test_unauthorized_artifact_access(monkeypatch):
    monkeypatch.setattr(service.anvil.users, 'get_user', lambda: None)
    assert service.fw_report('artifact_download', artifact_id='another-user')['state'] == 'permission_denied'
