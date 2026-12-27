from anvil import *
import anvil.google.auth, anvil.google.drive
from anvil.google.drive import app_files
import anvil.server
from ._anvil_designer import SyncRefreshTemplate
from .. import SyncUI
from ..SyncJobDetail import SyncJobDetail

class SyncRefresh(SyncRefreshTemplate):
    def __init__(self, **properties):
        super().__init__(**properties)
        self.busy = False
        self.latest_id = None
        self.active = False
        self.page_active = True
        self.set_event_handler('hide', self.stop)
        self.set_event_handler('show', self.resume)
        self.update_status()

    def stop(self, **event_args):
        self.page_active = False
        self.timer.interval = 0

    def resume(self, **event_args):
        self.page_active = True
        self.timer.interval = 5 if self.active else 30

    def update_status(self):
        status = SyncUI.call('bc_refresh_status')
        if status is None:
            self.message.text = 'Status unavailable. Check your connection and finance access.'
            self.refresh.enabled = False
            self.timer.interval = 30 if self.page_active else 0
            return
        self.message.text = '' if status['initialized'] else 'Sync has not been initialized.'
        self.initialize.visible = status.get('can_initialize', False)
        self.worker.text = 'Online' if status['worker_online'] else 'Offline — requests will wait in the queue'
        self.worker.foreground = '#176b2c' if status['worker_online'] else '#59695f'
        self.seen.text = 'Worker last seen · ' + SyncUI.utc(status['worker_seen_at'])
        job = status['active'] or status['recent']
        self.active = bool(status['active'])
        self.refresh.enabled = status['can_start'] and not self.active and not self.busy
        self.timer.interval = (5 if self.active else 30) if self.page_active else 0
        self.job.text = '{} · {}'.format(job['status'].capitalize(), job['step'] or '') if job else 'No refresh requested yet.'
        completed, total, units = 0, 0, 'bytes'
        if job:
            if job['status'] == 'verifying':
                completed, total, units = job['files_verified'], job['files_total'], 'files reconciled'
            else:
                completed, total = job['bytes_uploaded'], job['bytes_total']
            self.progress.text = '{} / {} {} · Uploaded {} / {} · Verified {} / {} files'.format(completed, total, units, SyncUI.size(job['bytes_uploaded']), SyncUI.size(job['bytes_total']), job['files_verified'], job['files_total'])
            self.timing.text = '{} · Trigger {} · Started {}'.format(SyncUI.elapsed(job['started_at'], job['finished_at']), job['trigger'], SyncUI.utc(job['started_at']))
        percent = min(100, 100 * completed / total) if total else 0
        self.progress_plot.data = [{'type':'bar', 'orientation':'h', 'y':['Progress'], 'x':[percent], 'marker':{'color':'#176b2c'}, 'hovertemplate':'%{x:.1f}%<extra></extra>'}]
        self.progress_plot.layout = {'margin':{'l':10,'r':10,'t':5,'b':25}, 'xaxis':{'range':[0,100],'ticksuffix':'%'}, 'yaxis':{'visible':False}, 'paper_bgcolor':'white', 'plot_bgcolor':'#eff5e9'}
        latest = status['latest']
        self.latest_id = latest['job_id'] if latest else None
        self.latest.text = 'Last successful upload · ' + SyncUI.utc(latest['finished_at'] if latest else None)
        self.open_latest.visible = bool(latest)
        recent = status['recent']
        self.failure.visible = bool(recent and recent['status'] == 'failed')
        retained = 'Previous data remains available.' if latest else 'No successful data has been published yet.'
        self.failure.text = (recent['error'] or 'Refresh failed.') + '\n' + retained if self.failure.visible else ''

    @handle('refresh', 'click')
    def refresh_click(self, **event_args):
        if self.busy:
            return
        self.busy = True
        self.refresh.enabled = False
        self.ack.text = 'Submitting refresh request…'
        try:
            result = SyncUI.call('bc_request_refresh', 'finance')
            self.ack.text = ('Refresh queued' if result['created'] else 'Already running') if result else 'Request could not be confirmed. Check status before retrying.'
        finally:
            self.busy = False
        self.update_status()

    @handle('initialize', 'click')
    def initialize_click(self, **event_args):
        result = SyncUI.call('bc_initialize_sync')
        if result:
            self.ack.text = result
        self.update_status()

    @handle('open_latest', 'click')
    def latest_click(self, **event_args):
        if self.latest_id:
            alert(SyncJobDetail(job_id=self.latest_id), title='Refresh detail', large=True)

    @handle('timer', 'tick')
    def timer_tick(self, **event_args):
        if not self.busy:
            self.update_status()
