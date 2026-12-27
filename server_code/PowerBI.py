import anvil.google.auth, anvil.google.drive, anvil.google.mail
from anvil.google.drive import app_files
"""Power BI embedded report for signed-in finance users.

A service principal (Azure AD app) signs in to Azure, looks up the configured report in the Power BI
REST API and asks for a short-lived embed token. The browser then embeds the report with the Power BI
JavaScript client using only that token, so viewers need no Power BI licence.

App Secrets (all required): pbi_tenant_id, pbi_client_id, pbi_client_secret, pbi_workspace_id,
pbi_report_id. The service principal must be a member of the workspace.
"""
import datetime as dt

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
