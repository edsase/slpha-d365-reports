"""Single trusted adapter. Register audited provider functions in PROVIDERS.
Providers receive the authenticated user and must apply row scope before reading.
See WORKSPACE_SETUP.md for response contracts. No reporting store is inferred from exports.
"""
import anvil.server
import anvil.users

PROVIDERS = {}
STATES = {'ready', 'not_connected', 'insufficient_history', 'validation_failed', 'permission_denied'}
REPORTS = ('pl', 'balance_sheet', 'trial_balance', 'expenditure', 'cash', 'receivables', 'payables', 'commitments', 'inventory', 'fixed_assets')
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

def job_summary(job):
    return {key: job.get(key) for key in JOB_FIELDS} if job else None

@anvil.server.callable
def fw_refresh(action='status') -> dict:
    user = authorized('can_sync_finance')
    if user is None:
        return denied()
    if action not in ('status', 'request'):
        return {'state': 'validation_failed', 'message': 'Unknown refresh action.'}
    try:
        status = anvil.server.call('bc_refresh_status')
        if action == 'request':
            if status['active']:
                return {'state': 'ready', 'created': False, 'job': job_summary(status['active'])}
            if not status['can_start']:
                return {'state': 'permission_denied', 'message': 'Refresh is unavailable for this account.'}
            result = anvil.server.call('bc_request_refresh', 'finance')
            return {'state': 'ready', 'created': result['created'], 'job': job_summary(result['job'])}
        return {'state': 'ready', **{k: status.get(k) for k in ('worker_online', 'worker_seen_at', 'can_start')}, **{k: job_summary(status.get(k)) for k in ('active', 'latest', 'recent')}}
    except anvil.server.NoServerFunctionError:
        return unavailable('Business Central synchronization endpoints are not connected.')

@anvil.server.callable
def fw_report(action, filters=None, page=0, search='', sort='name', question='', artifact_id=None) -> dict:
    user = authorized()
    if user is None:
        return denied()
    if action not in ('metadata', 'dashboard', 'report', 'drilldown', 'ask', 'artifact_templates', 'artifact_start', 'artifact_status', 'artifact_download', 'admin'):
        return {'state': 'validation_failed', 'message': 'Unknown service operation.'}
    if action == 'admin' and not user['finance_admin']:
        return denied()
    if type(page) is not int or not 0 <= page <= 10000 or not isinstance(search, str) or len(search) > 200 or not isinstance(question, str) or len(question) > 2000 or sort not in ('name', 'amount_desc'):
        return {'state': 'validation_failed', 'message': 'Check the page, search or question length.'}
    filters = filters or {}
    if not isinstance(filters, dict) or set(filters) - {'company', 'period', 'currency', 'snapshot', 'report', 'account', 'department', 'project', 'comparison', 'template', 'format'}:
        return {'state': 'validation_failed', 'message': 'Unsupported filters.'}
    if action in ('report', 'drilldown') and filters.get('report') not in REPORTS:
        return {'state': 'validation_failed', 'message': 'Select a supported report.'}
    provider = PROVIDERS.get(action)
    if provider is None:
        return unavailable('This service is awaiting an authorized backend integration.')
    result = provider(user=user, filters=filters, page=page, page_size=25, search=search, sort=sort, question=question, artifact_id=artifact_id)
    if result.get('state') not in STATES:
        raise ValueError('Provider returned an invalid state')
    return result
