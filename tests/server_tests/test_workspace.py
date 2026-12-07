"""Workspace authentication and adapter regression tests."""
import pytest
import anvil.server
import anvil.users
from anvil.tables import app_tables
from SLPHA___D365___Reports import ReportService as service

@pytest.fixture
def user():
    row = app_tables.users.add_row(email='workspace-test@example.test', enabled=True, can_view_finance_exports=True, can_sync_finance=False, finance_admin=False, can_admin_finance_sync=False)
    anvil.users.force_login(row)
    yield row
    anvil.users.logout()
    row.delete()


def test_real_session_and_logout(user):
    result = service.fw_session()
    assert result['state'] == 'ready'
    assert result['email'] == 'workspace-test@example.test'
    assert result['can_view'] is True
    assert result['can_sync'] is False
    assert result['can_admin_sync'] is False
    anvil.users.logout()
    with pytest.raises(anvil.server.PermissionDenied):
        service.fw_report('metadata')
    with pytest.raises(anvil.server.PermissionDenied):
        service.fw_refresh()


def test_no_flags_cannot_access_finance(user):
    user['can_view_finance_exports'] = False
    with pytest.raises(anvil.server.PermissionDenied):
        service.fw_session()
    for action in ('metadata', 'dashboard', 'artifact_download'):
        with pytest.raises(anvil.server.PermissionDenied):
            service.fw_report(action)


def test_disabled_user_is_denied(user):
    user['enabled'] = False
    with pytest.raises(anvil.server.PermissionDenied):
        service.fw_session()
    with pytest.raises(anvil.server.PermissionDenied):
        service.fw_report('metadata')


def test_sync_permission_includes_view(user):
    user.update(can_sync_finance=True, can_view_finance_exports=False)
    assert service.fw_session()['can_view'] is True


def test_bounded_queries(user):
    assert service.fw_report('report', {'report': 'movements'}, page=-1)['state'] == 'validation_failed'
    assert service.fw_report('report', {'report': 'movements'}, search='x' * 201)['state'] == 'validation_failed'
