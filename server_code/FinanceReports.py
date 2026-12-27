import anvil.google.auth, anvil.google.drive, anvil.google.mail
from anvil.google.drive import app_files
"""Access to the pinned, reconciled snapshot published by the Business Central sync.

The reports themselves live in FinanceModel (calculations) and FinanceData (callables).
"""
import datetime as dt

from anvil.tables import app_tables
from . import bc_cloud_sync as sync


class SnapshotRetired(ValueError):
    """The pinned snapshot's rows were purged after newer refreshes."""


def partitions(job, company=None, dataset=None):
    return [part for part in job['report_index'] or []
            if (company is None or part['company'] == company) and (dataset is None or part['dataset'] == dataset)]


def payloads(parts):
    for part in parts:
        for row in app_tables.bc_finance_rows.search(partition_id=part['partition_id']):
            yield row['payload']


def completion_date(job):
    """Date the export finished, used to decide which months are complete."""
    value = job['manifest']['completed_utc']
    return dt.datetime.fromisoformat(value.replace('Z', '+00:00')).date()


def snapshot(snapshot_id=None):
    state = app_tables.bc_sync_state.get(source_id=sync.SOURCE_ID)
    job_id = snapshot_id or (state['latest_job_id'] if state else None)
    if not job_id:
        return None
    job = sync._job(job_id)
    if job['status'] != 'completed':
        raise ValueError('Snapshot is not published.')
    if job_id != (state['latest_job_id'] if state else None):
        # Only the latest and previous snapshots keep rows; refuse partial answers from older ones.
        for part in job['report_index'] or []:
            if part['rows'] and app_tables.bc_finance_rows.get(partition_id=part['partition_id']) is None:
                raise SnapshotRetired('Snapshot is no longer retained.')
    return job
