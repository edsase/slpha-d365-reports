"""Power BI embedded report for signed-in finance users.

Embed logic (report lookup and embed token) comes from the Power BI Embedding dependency. Its own
`get_embed_info` callable is deliberately not used: it takes any workspace and report id from the
caller and uses Azure settings hard-coded in the dependency. This module authenticates the user,
reads this app's own Azure settings from App Secrets, and returns only the one configured report.

App Secrets (all required): pbi_tenant_id, pbi_client_id, pbi_client_secret, pbi_workspace_id,
pbi_report_id. The Azure AD app is a service principal that is a member of the Power BI workspace.
The dependency still reads a secret named client_secret when it loads; it is left blank so the
dependency's public callable cannot authenticate to anything.
"""
import datetime as dt
import json

import anvil.secrets
import anvil.server

from . import bc_cloud_sync as sync

SETTINGS = ('pbi_tenant_id', 'pbi_client_id', 'pbi_client_secret', 'pbi_workspace_id', 'pbi_report_id')
SCOPE = ['https://analysis.windows.net/powerbi/api/.default']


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
    """Azure AD token for the Power BI REST API, or raises PowerBIAuthError with Azure's reason."""
    import msal  # type: ignore
    app = msal.ConfidentialClientApplication(config['pbi_client_id'], client_credential=config['pbi_client_secret'],
                                             authority='https://login.microsoftonline.com/' + config['pbi_tenant_id'])
    result = app.acquire_token_for_client(SCOPE)
    if 'access_token' not in result:
        raise PowerBIAuthError(result.get('error_description') or result.get('error') or 'Azure did not return a token.')
    return result['access_token']


class PowerBIAuthError(Exception):
    pass


def embed_service(config):
    from Power_BI_Embedding.pbiembedservice import PbiEmbedService  # type: ignore

    class ConfiguredService(PbiEmbedService):
        def get_request_header(self):
            return {'Content-Type': 'application/json', 'Authorization': 'Bearer ' + access_token(config)}
    return ConfiguredService()


def seconds_until(expiry):
    """Seconds until an ISO 8601 UTC timestamp such as 2026-12-08T11:30:00Z."""
    when = dt.datetime.fromisoformat(expiry.replace('Z', '+00:00'))
    if when.tzinfo is None:
        when = when.replace(tzinfo=dt.timezone.utc)
    return max(0, int((when - dt.datetime.now(dt.timezone.utc)).total_seconds()))


@anvil.server.callable(require_user=True)
def pbi_embed_info() -> dict:
    """Embed URL and a short-lived embed token for the configured report."""
    sync._require_user()
    config = settings()
    if config is None:
        return {'state': 'setup_required', 'message': 'The Power BI App Secrets (%s) are not all set yet. An administrator must fill them in under App Secrets in the Anvil editor.' % ', '.join(SETTINGS)}
    try:
        raw = embed_service(config).get_embed_params_for_single_report(config['pbi_workspace_id'], config['pbi_report_id'])
    except PowerBIAuthError as error:
        return {'state': 'error', 'message': 'Azure rejected the Power BI service principal: %s' % str(error)[:300]}
    try:
        info = json.loads(raw)
    except json.JSONDecodeError:
        # The dependency returns Power BI's own error text as a plain string.
        return {'state': 'error', 'message': str(raw)[:400]}
    report = info['reportConfig'][0]
    return {'state': 'ready', 'report_id': report['reportId'], 'report_name': report['reportName'], 'embed_url': report['embedUrl'],
            'access_token': info['accessToken'], 'expires_in': seconds_until(info['tokenExpiry'])}
