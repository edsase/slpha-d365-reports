"""Single trusted adapter. Register audited provider functions in PROVIDERS.
Providers receive the authenticated user and must apply row scope before reading.
See WORKSPACE_SETUP.md for response contracts. No reporting store is inferred from exports.
"""
import anvil.server
import anvil.users

PROVIDERS = {}
STATES = {'ready', 'not_connected', 'insufficient_history', 'validation_failed', 'permission_denied'}
REPORTS = ('movements', 'pl', 'balance_sheet', 'trial_balance', 'expenditure', 'cash', 'receivables', 'payables', 'commitments', 'inventory', 'fixed_assets')
JOB_FIELDS = ('job_id', 'profile', 'status', 'trigger', 'requested_at', 'started_at', 'finished_at', 'heartbeat_at', 'step', 'files_total', 'files_verified', 'bytes_total', 'bytes_uploaded', 'error')

def unavailable(message='The reporting service is awaiting connection.') -> dict:
    return {'state': 'not_connected', 'message': message}

def authorized(permission='can_view_finance_exports'):
    user = anvil.users.get_user()
    if user is None or not user['enabled'] or not user[permission]:
        return None
    return user

def denied() -> dict:
    return {'state': 'permission_denied', 'message': 'Sign in with an authorized finance account.'}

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


def job_summary(job):
    return {key: job.get(key) for key in JOB_FIELDS} if job else None

@anvil.server.callable(require_user=True)
def fw_refresh(action='status') -> dict:
    from . import bc_cloud_sync as sync
    if action == 'request':
        return {'state': 'ready', **sync.bc_request_refresh('finance')}
    if action != 'status':
        raise ValueError('Unknown refresh action.')
    return {'state': 'ready', **sync.bc_refresh_status()}

@anvil.server.callable(require_user=True)
def fw_report(action, filters=None, page=0, search='', sort='name', question='', artifact_id=None) -> dict:
    from . import bc_cloud_sync as sync
    user = sync._require_user()
    if action not in ('metadata', 'dashboard', 'report', 'drilldown', 'ask', 'artifact_templates', 'artifact_start', 'artifact_status', 'artifact_download', 'admin'):
        return {'state': 'validation_failed', 'message': 'Unknown service operation.'}
    if action == 'admin':
        sync._require_user(admin=True)
    if type(page) is not int or not 0 <= page <= 10000 or not isinstance(search, str) or len(search) > 200 or not isinstance(question, str) or len(question) > 2000 or sort not in ('name', 'amount_desc'):
        return {'state': 'validation_failed', 'message': 'Check the page, search or question length.'}
    filters = filters or {}
    if not isinstance(filters, dict) or set(filters) - {'company', 'period', 'currency', 'snapshot', 'report', 'account', 'department', 'project', 'comparison', 'template', 'format'}:
        return {'state': 'validation_failed', 'message': 'Unsupported filters.'}
    if action in ('report', 'drilldown') and filters.get('report') not in REPORTS:
        return {'state': 'validation_failed', 'message': 'Select a supported report.'}
    provider = PROVIDERS.get(action)
    if provider is None:
        from . import FinanceReports
        return FinanceReports.serve(action, filters, page=page, search=search, sort=sort)
    result = provider(user=user, filters=filters, page=page, page_size=25, search=search, sort=sort, question=question, artifact_id=artifact_id)
    if result.get('state') not in STATES:
        raise ValueError('Provider returned an invalid state')
    return result
