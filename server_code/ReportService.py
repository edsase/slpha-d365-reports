import anvil.google.auth, anvil.google.drive, anvil.google.mail
from anvil.google.drive import app_files
"""Workspace session and refresh adapters. Finance reports are served by FinanceData."""
import anvil.server
import anvil.users

@anvil.server.callable(require_user=True)
def fw_session() -> dict:
    """Expose only the identity and permissions needed by the workspace shell."""
    user = anvil.users.get_user()
    if user is None:
        raise anvil.server.PermissionDenied('Sign in with an authorized finance account.')
    if not user['enabled']:
        raise anvil.server.PermissionDenied('Your account is disabled. Contact your administrator.')
    can_view = user['can_view_finance_exports'] is True or user['can_sync_finance'] is True
    can_sync = user['can_sync_finance'] is True
    if not (can_view or can_sync or user['can_admin_finance_sync'] is True):
        raise anvil.server.PermissionDenied('Your account has no finance permissions.')
    return {
        'state': 'ready' if can_view or can_sync or user['can_admin_finance_sync'] is True else 'permission_denied',
        'email': user['email'],
        'can_view': can_view,
        'can_sync': can_sync,
        'can_admin_sync': user['can_admin_finance_sync'] is True,
        'is_admin': user['can_admin_finance_sync'] is True,
        'message': '' if can_view or can_sync or user['can_admin_finance_sync'] is True else 'Your account has no finance permissions. Contact your administrator.',
    }


@anvil.server.callable(require_user=True)
def fw_refresh(action='status') -> dict:
    from . import bc_cloud_sync as sync
    if action == 'request':
        return {'state': 'ready', **sync.bc_request_refresh('finance')}
    if action != 'status':
        raise ValueError('Unknown refresh action.')
    return {'state': 'ready', **sync.bc_refresh_status()}
