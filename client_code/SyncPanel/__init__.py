from anvil import *
import anvil.google.auth, anvil.google.drive
from anvil.google.drive import app_files
import anvil.server
from ._anvil_designer import SyncPanelTemplate
from .. import SyncUI
from ..SyncRefresh import SyncRefresh
from ..SyncHistory import SyncHistory
from ..SyncAdmin import SyncAdmin

class SyncPanel(SyncPanelTemplate):
    def __init__(self, **properties):
        super().__init__(**properties)
        self.current = None
        self.set_event_handler('hide', self.stop)
        self.set_event_handler('show', self.resume)
        status = SyncUI.call('bc_refresh_status')
        self.admin_nav.visible = bool(status and status.get('can_admin'))
        self.open_page(SyncRefresh)

    def open_page(self, form):
        self.stop()
        self.body.clear()
        self.current = form()
        self.body.add_component(self.current)

    def stop(self, **event_args):
        if self.current and hasattr(self.current, 'stop'):
            self.current.stop()

    def resume(self, **event_args):
        if self.current and hasattr(self.current, 'resume'):
            self.current.resume()

    @handle('refresh_nav', 'click')
    def refresh_click(self, **event_args):
        self.open_page(SyncRefresh)

    @handle('history_nav', 'click')
    def history_click(self, **event_args):
        self.open_page(SyncHistory)

    @handle('admin_nav', 'click')
    def admin_click(self, **event_args):
        self.open_page(SyncAdmin)
