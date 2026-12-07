from anvil import *
from ._anvil_designer import SyncHistoryRowTemplate
from ..SyncJobDetail import SyncJobDetail

class SyncHistoryRow(SyncHistoryRowTemplate):
    def __init__(self, **properties):
        super().__init__(**properties)
        self.status.foreground = {'completed':'#1d775b','failed':'#a33c32','verifying':'#15647a'}.get(self.item['status'], '#536b79')

    @handle('requested_at','click')
    def open_detail(self, **event_args):
        alert(SyncJobDetail(job_id=self.item['job_id']), title='Refresh detail', large=True)
