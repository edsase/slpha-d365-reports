from anvil import *
import anvil.google.auth, anvil.google.drive
from anvil.google.drive import app_files
import anvil.server
from ._anvil_designer import SyncHistoryRowTemplate
from ..SyncJobDetail import SyncJobDetail

class SyncHistoryRow(SyncHistoryRowTemplate):
    def __init__(self, **properties):
        super().__init__(**properties)
        self.status.foreground = {'completed':'#176b2c','failed':'#a33c32','verifying':'#243db5'}.get(self.item['status'], '#59695f')

    @handle('requested_at','click')
    def open_detail(self, **event_args):
        alert(SyncJobDetail(job_id=self.item['job_id']), title='Refresh detail', large=True)
