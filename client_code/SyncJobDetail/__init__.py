from anvil import *
import anvil.google.auth, anvil.google.drive
from anvil.google.drive import app_files
import anvil.server
from ._anvil_designer import SyncJobDetailTemplate
from .. import SyncUI

class SyncJobDetail(SyncJobDetailTemplate):
    def __init__(self, job_id, **properties):
        super().__init__(**properties)
        self.grid.columns = [{'id': k, 'data_key': k, 'title': title} for k, title in [('company','Company'),('dataset','Dataset'),('partition','Period'),('rows','Rows'),('operation','Operation'),('verified','Verified'),('reconciled','Reconciled')]]
        result = SyncUI.call('bc_job_detail', job_id)
        if result is None:
            self.header.text = 'Job detail unavailable.'
            return
        self.header.text = '{} · {} · {}\nBatch {} · Completed {} · All timestamps UTC'.format(job_id, result['status'], result['profile'], result['manifest'].get('batch_id') or 'Not uploaded', SyncUI.utc(result['finished_at']))
        rows = RepeatingPanel()
        rows.item_template = 'SLPHA___D365___Reports.SyncFileRow'
        files = result['files']
        for file in files:
            file['verified'] = '✓ Verified' if file['verified'] else 'Pending'
            file['reconciled'] = '✓ Reconciled' if file['reconciled'] else 'Pending'
            file['totals_text'] = '\n'.join('{} = {}'.format(key,value) for key,value in file['totals'].items()) or 'No control totals supplied.'
        rows.items = files
        self.grid.add_component(rows)
        self.totals.items = files
