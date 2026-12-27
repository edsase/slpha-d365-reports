from anvil import *
import anvil.google.auth, anvil.google.drive
from anvil.google.drive import app_files
import anvil.server
from ._anvil_designer import SyncAdminTemplate
from .. import SyncUI

class SyncAdmin(SyncAdminTemplate):
    def __init__(self, **properties):
        super().__init__(**properties)
        self.load()

    def load(self):
        result = SyncUI.call('bc_admin_worker_status')
        self.cancel.enabled = result is not None
        self.diagnostics.text = '\n'.join('{} · {}'.format(key, SyncUI.utc(value) if key.endswith('_at') else value) for key,value in result.items()) if result else 'Worker diagnostics unavailable. Initialize sync from Refresh if authorized.'

    @handle('reload','click')
    def reload_click(self, **event_args):
        self.load()

    @handle('cancel','click')
    def cancel_click(self, **event_args):
        if not self.reason.text.strip():
            self.message.text = 'Enter a cancellation reason.'
            return
        if not confirm('If the worker machine is lost, make sure the old worker is stopped before cancelling. Cancel the active refresh?'):
            return
        self.cancel.enabled = False
        try:
            result = SyncUI.call('bc_admin_cancel_active', self.reason.text.strip())
            self.message.text = result['error'] if result else 'No active refresh was cancelled. Reload diagnostics to check status.'
        finally:
            self.load()
