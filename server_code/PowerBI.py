import anvil.google.auth, anvil.google.drive, anvil.google.mail
from anvil.google.drive import app_files
"""Power BI embedded report for signed-in finance users.

A service principal (Azure AD app) signs in to Azure, looks up the configured report in the Power BI
REST API and asks for a short-lived embed token. The browser then embeds the report with the Power BI
JavaScript client using only that token, so viewers need no Power BI licence.

App Secrets (all required): pbi_tenant_id, pbi_client_id, pbi_client_secret, pbi_workspace_id,
pbi_report_id. The service principal must be a member of the workspace.

Downloads use the "Export To File" REST API (PDF, PowerPoint or PNG, the whole report or one report
page). Power BI renders the file asynchronously, so the export runs in a background task that polls
Power BI and hands the finished file to the browser. It needs the workspace on a Premium, Embedded or
Fabric capacity (already needed to embed), and the service principal needs at least Contributor access.
"""
import datetime as dt
import re
import time

import anvil

import anvil.secrets
import anvil.server
import requests  # type: ignore

from . import bc_cloud_sync as sync

SETTINGS = ('pbi_tenant_id', 'pbi_client_id', 'pbi_client_secret', 'pbi_workspace_id', 'pbi_report_id')
SCOPE = ['https://analysis.windows.net/powerbi/api/.default']
API = 'https://api.powerbi.com/v1.0/myorg'
TIMEOUT = 30


class PowerBIError(Exception):
    """An expected failure, such as Azure rejecting the credentials or Power BI denying access. The message is safe to show."""


def settings():
    """The configured Azure and Power BI values, or None when any App Secret is still blank."""
    values = {}
    for name in SETTINGS:
        try:
            values[name] = (anvil.secrets.get_secret(name) or '').strip()
        except anvil.secrets.SecretError:
            values[name] = ''
    return values if all(values.values()) else None


def access_token(config):
    """Azure AD token for the Power BI REST API."""
    import msal  # type: ignore
    app = msal.ConfidentialClientApplication(config['pbi_client_id'], client_credential=config['pbi_client_secret'],
                                             authority='https://login.microsoftonline.com/' + config['pbi_tenant_id'])
    result = app.acquire_token_for_client(SCOPE)
    if 'access_token' not in result:
        raise PowerBIError('Azure rejected the Power BI service principal: %s' % str(result.get('error_description') or result.get('error') or 'no token returned')[:300])
    return result['access_token']


def failure(action, response):
    return PowerBIError('Power BI refused the request to %s: %s %s (request %s)' % (
        action, response.status_code, str(response.text)[:200], response.headers.get('RequestId')))


def get_report(config, headers):
    response = requests.get('%s/groups/%s/reports/%s' % (API, config['pbi_workspace_id'], config['pbi_report_id']), headers=headers, timeout=TIMEOUT)
    if response.status_code != 200:
        raise failure('read the report', response)
    return response.json()


def generate_embed_token(config, report, headers):
    """Embed token for the one report, its dataset and its workspace."""
    body = {'reports': [{'id': report['id']}], 'datasets': [{'id': report['datasetId']}], 'targetWorkspaces': [{'id': config['pbi_workspace_id']}]}
    response = requests.post(API + '/GenerateToken', json=body, headers=headers, timeout=TIMEOUT)
    if response.status_code != 200:
        raise failure('create an embed token', response)
    return response.json()


def seconds_until(expiry):
    """Seconds until an ISO 8601 UTC timestamp such as 2026-12-08T11:30:00Z."""
    when = dt.datetime.fromisoformat(expiry.replace('Z', '+00:00'))
    if when.tzinfo is None:
        when = when.replace(tzinfo=dt.timezone.utc)
    return max(0, int((when - dt.datetime.now(dt.timezone.utc)).total_seconds()))


def embed_params(config):
    headers = {'Content-Type': 'application/json', 'Authorization': 'Bearer ' + access_token(config)}
    report = get_report(config, headers)
    token = generate_embed_token(config, report, headers)
    return {'state': 'ready', 'report_id': report['id'], 'report_name': report['name'], 'embed_url': report['embedUrl'],
            'access_token': token['token'], 'expires_in': seconds_until(token['expiration'])}


@anvil.server.callable(require_user=True)
def pbi_embed_info() -> dict:
    """Embed URL and a short-lived embed token for the configured report."""
    sync._require_user()
    config = settings()
    if config is None:
        return {'state': 'setup_required', 'message': 'The Power BI App Secrets (%s) are not all set yet. An administrator must fill them in under App Secrets in the Anvil editor.' % ', '.join(SETTINGS)}
    try:
        return embed_params(config)
    except PowerBIError as error:
        return {'state': 'error', 'message': str(error)}


# ---- downloads: Power BI "Export To File" --------------------------------------------------------
EXPORT_FORMATS = {'PDF': 'application/pdf', 'PPTX': 'application/vnd.openxmlformats-officedocument.presentationml.presentation', 'PNG': 'image/png'}
EXPORT_TIMEOUT_SECONDS = 600
EXPORT_POLL_SECONDS = 3
MAX_PAGE_NAME = 200


def report_url(config):
    return '%s/groups/%s/reports/%s' % (API, config['pbi_workspace_id'], config['pbi_report_id'])


def sign_in_headers(config):
    return {'Content-Type': 'application/json', 'Authorization': 'Bearer ' + access_token(config)}


def list_pages(config, headers):
    """[{'name', 'title'}] for the pages of the configured report, in report order."""
    response = requests.get(report_url(config) + '/pages', headers=headers, timeout=TIMEOUT)
    if response.status_code != 200:
        raise failure('list the report pages', response)
    pages = sorted(response.json()['value'], key=lambda page: page.get('order', 0))
    return [{'name': page['name'], 'title': page.get('displayName') or page['name']} for page in pages]


def unavailable_message(config, headers):
    """Why Power BI says exporting is not available, with what the workspace reports about its capacity."""
    message = ('Power BI cannot export files from this workspace (FeatureNotAvailableError). Export to file needs the report\'s workspace to be on a '
               'Premium, Embedded (A or EM) or Fabric (F) capacity; Pro, Premium Per User and shared capacity do not support it. ')
    response = requests.get('%s/groups' % API, params={'$filter': "id eq '%s'" % config['pbi_workspace_id']}, headers=headers, timeout=TIMEOUT)
    groups = response.json().get('value') if response.status_code == 200 else None
    if groups:
        message += 'This workspace %s on a dedicated capacity. ' % ('is' if groups[0].get('isOnDedicatedCapacity') else 'is NOT')
    return message + 'You can still print or save a page as PDF from the Power BI page.'


def export_report(config, headers, page, fmt, progress=lambda percent: None):
    """Ask Power BI to render the report (or one page) and wait for the file. Returns (bytes, file extension)."""
    body = {'format': fmt}
    if page:
        body['powerBIReportConfiguration'] = {'pages': [{'pageName': page}]}
    response = requests.post(report_url(config) + '/ExportTo', json=body, headers=headers, timeout=TIMEOUT)
    if response.status_code == 404 and 'FeatureNotAvailable' in str(response.text):
        raise PowerBIError(unavailable_message(config, headers))
    if response.status_code not in (200, 202):
        raise failure('start the export', response)
    export_id = response.json()['id']
    deadline = time.time() + EXPORT_TIMEOUT_SECONDS
    while True:
        status = requests.get('%s/exports/%s' % (report_url(config), export_id), headers=headers, timeout=TIMEOUT)
        if status.status_code != 200:
            raise failure('check the export', status)
        info = status.json()
        progress(int(info.get('percentComplete') or 0))
        if info['status'] == 'Succeeded':
            break
        if info['status'] == 'Failed':
            raise PowerBIError('Power BI could not export the report: %s' % str(info.get('error') or 'no reason given')[:200])
        if time.time() > deadline:
            raise PowerBIError('Power BI took longer than %d minutes to export the report. Try a single page, or try again later.' % (EXPORT_TIMEOUT_SECONDS // 60))
        time.sleep(EXPORT_POLL_SECONDS)
    file = requests.get('%s/exports/%s/file' % (report_url(config), export_id), headers=headers, timeout=TIMEOUT * 4)
    if file.status_code != 200:
        raise failure('download the exported file', file)
    return file.content, info.get('resourceFileExtension') or '.' + fmt.lower()


def run_export(state, owner, page, fmt):
    """Export into a Media object, reporting progress in `state` (the background task state, which the browser polls)."""
    state.update(owner=owner, percent=0, error=None, finished=False)
    config = settings()
    if config is None:
        state.update(error=SETUP_MESSAGE, finished=True)
        return None
    try:
        headers = sign_in_headers(config)
        titles = {p['name']: p['title'] for p in list_pages(config, headers)}
        if page and page not in titles:
            raise PowerBIError('That report page no longer exists. Reload the page list and choose again.')
        content, extension = export_report(config, headers, page, fmt, progress=lambda percent: state.update(percent=percent))
    except PowerBIError as error:
        state.update(error=str(error), finished=True)
        return None
    except requests.RequestException as error:
        state.update(error='Power BI could not be reached: %s' % type(error).__name__, finished=True)
        return None
    label = re.sub(r'[^A-Za-z0-9_-]+', '_', titles[page] if page else 'All_pages').strip('_') or 'Report'
    mime = 'application/zip' if extension == '.zip' else EXPORT_FORMATS[fmt]
    state.update(percent=100, finished=True)
    return anvil.BlobMedia(mime, content, name='SLPHA_PowerBI_%s%s' % (label, extension))


SETUP_MESSAGE = 'The Power BI App Secrets (%s) are not all set yet. An administrator must fill them in under App Secrets in the Anvil editor.' % ', '.join(SETTINGS)
FAILED_MESSAGE = 'The export could not be completed. Try again, or contact your administrator.'


@anvil.server.callable(require_user=True)
def pbi_pages() -> dict:
    """The pages of the configured report, for the download page: {'state': 'ready', 'pages': [{'name', 'title'}]}."""
    sync._require_user()
    config = settings()
    if config is None:
        return {'state': 'setup_required', 'message': SETUP_MESSAGE}
    try:
        return {'state': 'ready', 'pages': list_pages(config, sign_in_headers(config))}
    except PowerBIError as error:
        return {'state': 'error', 'message': str(error)}
    except requests.RequestException as error:
        return {'state': 'error', 'message': 'Power BI could not be reached: %s' % type(error).__name__}


@anvil.server.callable(require_user=True)
def pbi_export_start(page, fmt) -> dict:
    """Start exporting the report (`page` None) or one page as PDF, PPTX or PNG. Returns {'state': 'started', 'task_id'} or a setup message."""
    user = sync._require_user()
    if fmt not in EXPORT_FORMATS or not (page is None or (isinstance(page, str) and 0 < len(page) <= MAX_PAGE_NAME)):
        raise ValueError('Invalid export request.')
    if settings() is None:
        return {'state': 'setup_required', 'message': SETUP_MESSAGE}
    return {'state': 'started', 'task_id': anvil.server.launch_background_task('pbi_export_run', user['email'], page, fmt).get_id()}


@anvil.server.callable(require_user=True)
def pbi_export_poll(task_id) -> dict:
    """Progress of an export the signed-in user started: {'done', 'percent', 'error', 'media'}."""
    user = sync._require_user()
    task = anvil.server.get_background_task(task_id)
    failed = {'done': True, 'percent': 0, 'error': FAILED_MESSAGE, 'media': None}
    try:
        state = task.get_state()
    except (anvil.server.AnvilWrappedError, anvil.server.BackgroundTaskError, anvil.server.BackgroundTaskKilled):
        return failed       # a task that raised re-raises when its state is read
    if not state.get('owner'):
        return {'done': False, 'percent': 0, 'error': None, 'media': None}
    if state['owner'] != user['email']:
        raise anvil.server.PermissionDenied('This export belongs to another user.')
    if state.get('error'):
        return {'done': True, 'percent': state.get('percent', 0), 'error': state['error'], 'media': None}
    if not task.is_completed():
        return {'done': False, 'percent': state.get('percent', 0), 'error': None, 'media': None}
    if not state.get('finished'):
        return failed       # the task ended without reporting a result, so it raised
    return {'done': True, 'percent': 100, 'error': None, 'media': task.get_return_value()}


@anvil.server.background_task
def pbi_export_run(owner, page, fmt):
    return run_export(anvil.server.task_state, owner, page, fmt)
