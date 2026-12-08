"""Power BI embedding: access control, configuration and the embed result, with Power BI and Azure stubbed."""
import datetime as dt
import json
from types import SimpleNamespace

import anvil.server
import anvil.users
import pytest
from anvil.tables import app_tables
from SLPHA___D365___Reports import PowerBI as pbi
from Power_BI_Embedding import pbiembedservice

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
    def get(url, headers):
        assert headers['Authorization'] == 'Bearer aad-token' and '/groups/workspace-id/reports/report-id' in url.replace('pbi_workspace_id-value', 'workspace-id').replace('pbi_report_id-value', 'report-id')
        body = {'id': 'pbi_report_id-value', 'name': 'Finance dashboard', 'embedUrl': 'https://app.powerbi.com/reportEmbed?x=1', 'datasetId': 'ds'}
        return SimpleNamespace(status_code=report_status, reason='Forbidden', text=json.dumps(body) if report_status == 200 else 'no access', headers={'RequestId': 'r1'})
    def post(url, data, headers):
        return SimpleNamespace(status_code=200, reason='OK', headers={}, text=json.dumps({'tokenId': 't1', 'token': 'embed-token', 'expiration': expiry}))
    return SimpleNamespace(get=get, post=post)


def test_embed_info_for_the_configured_report_only(user, monkeypatch):
    monkeypatch.setattr(pbi, 'settings', lambda: CONFIG)
    monkeypatch.setattr(pbi, 'access_token', lambda config: 'aad-token')
    monkeypatch.setattr(pbiembedservice, 'requests', fake_requests())
    result = pbi.pbi_embed_info()
    assert result['state'] == 'ready' and result['report_name'] == 'Finance dashboard'
    assert result['access_token'] == 'embed-token' and result['embed_url'].startswith('https://app.powerbi.com/')
    assert 3000 < result['expires_in'] <= 3600


def test_setup_and_service_failures_are_reported_plainly(user, monkeypatch):
    monkeypatch.setattr(pbi, 'settings', lambda: None)
    assert pbi.pbi_embed_info()['state'] == 'setup_required'
    monkeypatch.setattr(pbi, 'settings', lambda: CONFIG)
    monkeypatch.setattr(pbi, 'access_token', lambda config: 'aad-token')
    monkeypatch.setattr(pbiembedservice, 'requests', fake_requests(report_status=403))
    result = pbi.pbi_embed_info()
    assert result['state'] == 'error' and 'Forbidden' in result['message']
    def denied(config):
        raise pbi.PowerBIAuthError('AADSTS7000215: Invalid client secret')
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
