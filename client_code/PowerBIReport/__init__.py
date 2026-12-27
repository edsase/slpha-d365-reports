import time

import anvil.js
from anvil import *
import anvil.server
import anvil.google.auth, anvil.google.drive
from anvil.google.drive import app_files
from ._anvil_designer import PowerBIReportTemplate
from .. import SyncUI

TOKEN_CHECK_SECONDS = 60
TOKEN_REFRESH_MARGIN = 600  # renew the embed token ten minutes before it expires


class PowerBIReport(PowerBIReportTemplate):
    """The Power BI report configured in the app's secrets, embedded with the Power BI JavaScript client."""

    def __init__(self, **properties):
        super().__init__(**properties)
        self.report = None
        self.refresh_at = None
        self.syncing_page = False

    def resume(self, **event_args):
        if self.report is None:
            self.load()
        elif self.refresh_at is not None:
            self.token_timer.interval = TOKEN_CHECK_SECONDS

    def stop(self, **event_args):
        self.token_timer.interval = 0

    def load(self):
        self.status.text = 'Loading the Power BI report…'
        info = SyncUI.call('pbi_embed_info')
        if not info:
            self.status.text = 'The Power BI service did not respond.'
            return
        if info['state'] != 'ready':
            self.status.text = info['message']
            return
        powerbi = anvil.js.window['powerbi']
        if powerbi is None:
            self.status.text = 'The Power BI JavaScript library did not load. Check that the page can reach cdn.jsdelivr.net.'
            return
        container = self.dom_nodes['report_container']
        powerbi.reset(container)
        # tokenType 1 is an embed token.
        self.report = powerbi.embed(container, {
            'type': 'report', 'id': info['report_id'], 'embedUrl': info['embed_url'], 'accessToken': info['access_token'],
            'tokenType': 1, 'settings': {'navContentPaneEnabled': True}})
        self.report.on('error', anvil.js.report_exceptions(self.report_error))
        self.report.on('loaded', anvil.js.report_exceptions(self.report_loaded))
        self.report.on('pageChanged', anvil.js.report_exceptions(self.page_changed))
        self.report_name.text = info['report_name']
        self.fullscreen.enabled = True
        self.status.text = ''
        self.refresh_at = time.time() + max(TOKEN_CHECK_SECONDS, info['expires_in'] - TOKEN_REFRESH_MARGIN)
        self.token_timer.interval = TOKEN_CHECK_SECONDS

    def report_loaded(self, event):
        """Fill the page picker from the report's own pages (the browser-side Power BI API; no capacity needed)."""
        report = self.report
        if report is None:
            return
        pages = report.getPages()
        self.syncing_page = True
        try:
            self.page_select.items = [(page['displayName'], page['name']) for page in pages]
            active = [page['name'] for page in pages if page['isActive']]
            self.page_select.selected_value = active[0] if active else None
        finally:
            self.syncing_page = False
        self.print_page.enabled = True

    def page_changed(self, event):
        """Keep the picker in step when the user moves between pages inside the report."""
        name = event['detail']['newPage']['name']
        if name != self.page_select.selected_value:
            self.syncing_page = True
            try:
                self.page_select.selected_value = name
            finally:
                self.syncing_page = False

    @handle('page_select', 'change')
    def page_select_change(self, **event_args):
        if self.report is not None and not self.syncing_page and self.page_select.selected_value:
            self.report.setPage(self.page_select.selected_value)

    @handle('print_page', 'click')
    def print_page_click(self, **event_args):
        """Opens the browser's print dialog for the report: choose Save as PDF as the printer."""
        if self.report is not None:
            self.report.print()

    def report_error(self, event):
        detail = event['detail']
        self.status.text = 'Power BI reported an error: {}'.format(detail['message'] if detail is not None and detail['message'] else 'unknown')

    @handle('token_timer', 'tick')
    def token_timer_tick(self, **event_args):
        if self.report is None or self.refresh_at is None or time.time() < self.refresh_at:
            return
        info = SyncUI.call('pbi_embed_info')
        if info and info['state'] == 'ready':
            self.report.setAccessToken(info['access_token'])
            self.refresh_at = time.time() + max(TOKEN_CHECK_SECONDS, info['expires_in'] - TOKEN_REFRESH_MARGIN)
        else:
            self.status.text = 'The Power BI session could not be renewed. Select Reload report.'
            self.token_timer.interval = 0

    @handle('reload', 'click')
    def reload_click(self, **event_args):
        self.report = None
        self.print_page.enabled = False
        self.load()

    @handle('fullscreen', 'click')
    def fullscreen_click(self, **event_args):
        if self.report is not None:
            self.report.fullscreen()
