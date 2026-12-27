from anvil import *
import anvil.google.auth, anvil.google.drive
from anvil.google.drive import app_files
import anvil.server
from ._anvil_designer import SyncHistoryTemplate
from .. import SyncUI

class SyncHistory(SyncHistoryTemplate):
    def __init__(self, **properties):
        super().__init__(**properties)
        self.page = 0
        self.status_filter.items = [('All statuses', None)] + [(s.capitalize(), s) for s in ('queued','running','uploading','verifying','completed','failed')]
        self.grid.columns = [{'id': 'requested_at', 'data_key': 'requested_at', 'title': 'Requested at', 'width': 190}, {'id': 'trigger', 'data_key': 'trigger', 'title': 'Trigger', 'width': 110}, {'id': 'requested_by', 'data_key': 'requested_by', 'title': 'Requested by', 'width': 110}, {'id': 'profile', 'data_key': 'profile', 'title': 'Profile', 'width': 110}, {'id': 'status', 'data_key': 'status', 'title': 'Status', 'width': 110}, {'id': 'duration', 'data_key': 'duration', 'title': 'Duration', 'width': 110}, {'id': 'files', 'data_key': 'files', 'title': 'Files', 'width': 110}, {'id': 'size', 'data_key': 'size', 'title': 'Size', 'width': 110}, {'id': 'error', 'data_key': 'error', 'title': 'Error', 'width': 190}]
        self.rows = RepeatingPanel()
        self.rows.item_template = 'SLPHA___D365___Reports.SyncHistoryRow'
        self.grid.add_component(self.rows)
        self.load()

    def load(self):
        result = SyncUI.call('bc_job_history', 25, self.status_filter.selected_value, self.page)
        self.rows.items = []
        if result is None:
            self.message.text = 'History unavailable.'
            self.next_page.enabled = False
            return
        for item in result:
            item['requested_at'] = SyncUI.utc(item['requested_at'])
            item['requested_by'] = item['requested_by'] or 'Scheduled task'
            item['duration'] = '{} s'.format(int(item['duration_seconds'])) if item['duration_seconds'] is not None else 'Not started'
            item['files'] = '{} / {}'.format(item['files_verified'], item['files_total'])
            item['size'] = SyncUI.size(item['bytes_total'])
        self.rows.items = result
        self.message.text = '' if result else 'No jobs match this filter.'
        self.previous.enabled = self.page > 0
        self.next_page.enabled = len(result) == 25
        self.page_label.text = 'Page {}'.format(self.page + 1)

    @handle('status_filter','change')
    def filter_changed(self, **event_args):
        self.page = 0
        self.load()

    @handle('previous','click')
    def previous_click(self, **event_args):
        self.page = max(0, self.page - 1)
        self.load()

    @handle('next_page','click')
    def next_click(self, **event_args):
        self.page += 1
        self.load()
