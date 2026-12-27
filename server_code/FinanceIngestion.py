import anvil.google.auth, anvil.google.drive, anvil.google.mail
from anvil.google.drive import app_files
"""Immutable file partitions with reconciled staging and a single publication pointer.

Old months are retained by reference. Replaced months disappear from the new index,
including empty months. No browser can see staging rows or raw payload objects.

Storage stays bounded: a file whose sha256 equals the last published file for the same
company/dataset/month reuses that partition instead of loading rows again, and after each
publication only the current and previous snapshots keep rows, files and upload chunks.
No browser can see staging rows or raw payload objects.
"""
import datetime as dt
from decimal import Decimal, InvalidOperation, localcontext
import gzip
import hashlib
import io
import json
import uuid

import anvil.tables
from anvil.tables import app_tables
from . import bc_cloud_sync as sync

MONTHLY = {name: 'Posting_Date' for name in (
    'gl_entries', 'bank_ledger_entries', 'customer_ledger_entries', 'detailed_customer_entries',
    'vendor_ledger_entries', 'detailed_vendor_entries', 'item_ledger_entries', 'value_entries', 'vat_entries')}
MONTHLY['fa_ledger_entries'] = 'FA_Posting_Date'
FULL_KEYS = {
    'gl_accounts': ['No'], 'gl_budget_entries': ['Entry_No'], 'gl_budget_names': ['Name'],
    'gl_account_categories': ['Entry_No'], 'dimensions': ['Code'], 'dimension_values': ['Dimension_Code', 'Code'],
    'dimension_set_entries': ['Dimension_Set_ID', 'Dimension_Code'], 'company_information': ['Primary_Key'],
    'general_ledger_setup': ['Primary_Key'], 'accounting_periods': ['Starting_Date'], 'currencies': ['Code'],
    'currency_exchange_rates': ['Currency_Code', 'Starting_Date'], 'bank_accounts': ['No'], 'customers': ['No'],
    'vendors': ['No'], 'items': ['No'], 'locations': ['Code'], 'fixed_assets': ['No'],
    'fa_depreciation_books': ['FA_No', 'Depreciation_Book_Code'], 'purchase_headers': ['Document_Type', 'No'],
    'purchase_lines': ['Document_Type', 'Document_No', 'Line_No'],
    'vat_posting_setup': ['VAT_Bus_Posting_Group', 'VAT_Prod_Posting_Group'],
}
MAX_ROWS_PER_FILE = 250000
MAX_LINE_BYTES = 4 * 1024 * 1024
MAX_EXPANDED_BYTES = 512 * 1024 * 1024


def exact(value):
    """Accept exact SQL DECIMAL strings only, with finite bounded magnitudes."""
    if not isinstance(value, str) or len(value) > 90:
        raise ValueError('A decimal amount must be an exact string.')
    try:
        number = Decimal(value)
    except InvalidOperation as exc:
        raise ValueError('Invalid decimal amount.') from exc
    if not number.is_finite() or len(number.as_tuple().digits) > 70 or abs(number.adjusted()) > 70:
        raise ValueError('Decimal amount outside supported precision.')
    return number


def completion(manifest):
    value = manifest.get('completed_utc')
    if not isinstance(value, str):
        raise ValueError('Missing export completion time.')
    parsed = dt.datetime.fromisoformat(value.replace('Z', '+00:00'))
    if parsed.tzinfo is None:
        raise ValueError('Export completion must include a timezone.')
    return parsed.astimezone(dt.timezone.utc)


def validate_manifest(manifest):
    """Validate loading instructions before accepting any data files."""
    if type(manifest.get('format_version')) is not int or manifest['format_version'] != 1 or not isinstance(manifest.get('batch_id'), str):
        raise ValueError('Unsupported export format.')
    completion(manifest)
    companies = manifest.get('companies')
    if not isinstance(companies, list) or not companies or any(not isinstance(c, str) or not c for c in companies):
        raise ValueError('Invalid company scope.')
    scopes = set()
    for entry in manifest['files']:
        dataset = entry.get('dataset')
        company = entry.get('company')
        if company not in companies or dataset not in set(MONTHLY) | set(FULL_KEYS):
            raise ValueError('Unknown company or dataset.')
        if type(entry.get('rows')) is not int or not 0 <= entry['rows'] <= MAX_ROWS_PER_FILE:
            raise ValueError('Unsupported row count.')
        expected_keys = ['Entry_No'] if dataset in MONTHLY else FULL_KEYS[dataset]
        if entry.get('key_fields') != expected_keys:
            raise ValueError('Unexpected record keys.')
        if not isinstance(entry.get('columns'), dict) or not isinstance(entry.get('totals', {}), dict):
            raise ValueError('Invalid columns or control totals.')
        if any(not isinstance(column, dict) or not isinstance(column.get('sql_type', ''), str) for column in entry['columns'].values()):
            raise ValueError('Invalid column metadata.')
        for value in entry.get('totals', {}).values():
            exact(value)
        if dataset in MONTHLY:
            if entry.get('operation') != 'replace_range':
                raise ValueError('Monthly data requires replace_range. upsert_changes is unsupported.')
            if not isinstance(entry.get('period_start'), str) or not isinstance(entry.get('period_end_exclusive'), str):
                raise ValueError('Missing replacement range.')
            start = dt.date.fromisoformat(entry['period_start'])
            end = dt.date.fromisoformat(entry['period_end_exclusive'])
            next_month = (start.replace(day=28) + dt.timedelta(days=4)).replace(day=1)
            if start.day != 1 or end != next_month or entry.get('partition') != start.strftime('%Y-%m'):
                raise ValueError('Only complete monthly range replacements are supported.')
        elif entry.get('operation') != 'replace_dataset':
            raise ValueError('Master data requires replace_dataset. upsert_changes is unsupported.')
        scope = (company, dataset, entry.get('period_start') if dataset in MONTHLY else 'full')
        if scope in scopes:
            raise ValueError('Repeated replacement scope.')
        scopes.add(scope)


class ChunkStream(io.RawIOBase):
    """Read upload chunks in order without joining a compressed file in memory."""
    def __init__(self, chunks):
        super().__init__()
        self.chunks = iter(chunks)
        self.pending = b''

    def readable(self):
        return True

    def readinto(self, target):
        if not self.pending:
            self.pending = next(self.chunks, b'')
        count = min(len(target), len(self.pending))
        target[:count] = self.pending[:count]
        self.pending = self.pending[count:]
        return count


def verified_chunks(job_id, file):
    digest, size, count = hashlib.sha256(), 0, 0
    for chunk in app_tables.bc_sync_chunks.search(anvil.tables.order_by('chunk_index'), job_id=job_id, file_key=file['file_key']):
        if int(chunk['chunk_index']) != count:
            raise ValueError('Missing or duplicate chunk index.')
        data = chunk['data'].get_bytes()
        expected_size = min(sync.CHUNK_BYTES, int(file['size']) - count * sync.CHUNK_BYTES)
        if len(data) != expected_size or hashlib.sha256(data).hexdigest() != chunk['sha256']:
            raise ValueError('Stored chunk failed verification.')
        digest.update(data)
        size += len(data)
        count += 1
        yield data
    if count != int(file['chunks']) or size != int(file['size']) or digest.hexdigest() != file['sha256']:
        raise ValueError('Whole file failed verification.')


def check_active(job_id, owner):
    job = sync._job(job_id)
    if job['status'] != 'verifying' or job['verify_owner'] != owner:
        raise ValueError('Verification is no longer active.')


@anvil.tables.in_transaction
def write_batch(job_id, owner, records):
    check_active(job_id, owner)
    app_tables.bc_finance_rows.add_rows(records)


@anvil.tables.in_transaction
def finish_file(job_id, owner, file_key, partition_id, totals, count):
    check_active(job_id, owner)
    file = app_tables.bc_sync_files.get(job_id=job_id, file_key=file_key)
    if file is None:
        raise ValueError('Missing declared file.')
    file.update(verified=True, reconciled=True, partition_id=partition_id, row_count=count, totals=totals)
    job = sync._job(job_id)
    count = sum(1 for row in app_tables.bc_sync_files.search(job_id=job_id) if row['reconciled'])
    job.update(files_verified=count, step='Verified and reconciled %s of %s files' % (count, int(job['files_total'])))


@anvil.tables.in_transaction
def claim_partition(job_id, owner, file_key, partition_id):
    """Record the staging partition before writing so a failure can never orphan its rows."""
    check_active(job_id, owner)
    file = app_tables.bc_sync_files.get(job_id=job_id, file_key=file_key)
    if file is None:
        raise ValueError('Missing declared file.')
    file.update(partition_id=partition_id)


def delete_partition(partition_id):
    app_tables.bc_finance_rows.search(partition_id=partition_id).delete_all_rows()


def ingest_file(job_id, owner, entry, file):
    if file['partition_id']:
        # Unreconciled leftovers from an interrupted attempt of this same file.
        delete_partition(file['partition_id'])
    partition_id = uuid.uuid4().hex
    claim_partition(job_id, owner, file['file_key'], partition_id)
    sums = {key: Decimal(0) for key in entry.get('totals', {})}
    seen, records, count, expanded = set(), [], 0, 0
    decimal_fields = [key for key, column in entry['columns'].items()
                      if column.get('sql_type', '').lower() in ('decimal', 'numeric', 'money', 'smallmoney')]
    chunks = verified_chunks(job_id, file)
    with localcontext() as context:
        context.prec = 100
        with gzip.GzipFile(fileobj=io.BufferedReader(ChunkStream(chunks))) as stream:
            while True:
                line = stream.readline(MAX_LINE_BYTES + 1)
                if not line:
                    break
                expanded += len(line)
                if len(line) > MAX_LINE_BYTES or expanded > MAX_EXPANDED_BYTES or count >= MAX_ROWS_PER_FILE:
                    raise ValueError('Expanded export exceeds supported limits.')
                record = json.loads(line.decode('utf-8'))
                if not isinstance(record, dict) or record.get('_bc_source') != sync.SOURCE_ID or record.get('_bc_company') != entry['company'] or record.get('_bc_dataset') != entry['dataset']:
                    raise ValueError('Record scope differs from manifest.')
                key_values = [record[key] for key in entry['key_fields']]
                if any(value is None or isinstance(value, (list, dict, float, bool)) for value in key_values):
                    raise ValueError('Invalid record key.')
                row_key = json.dumps(key_values, separators=(',', ':'), ensure_ascii=False)
                if row_key in seen:
                    raise ValueError('Duplicate record key.')
                seen.add(row_key)
                for field in decimal_fields:
                    if field in record and record[field] is not None:
                        exact(record[field])
                for field in sums:
                    if record[field] is not None:
                        sums[field] += exact(record[field])
                business_date = None
                if entry['dataset'] in MONTHLY:
                    field = MONTHLY[entry['dataset']]
                    business_date = record[field + '_Calendar']
                    dt.date.fromisoformat(business_date)
                    if not entry['period_start'] <= business_date < entry['period_end_exclusive'] or type(record.get(field + '_Is_Closing')) is not bool:
                        raise ValueError('Record outside its replacement range or missing closing-date distinction.')
                records.append({'partition_id': partition_id, 'row_key': row_key, 'business_date': business_date, 'payload': record})
                count += 1
                if len(records) == 250:
                    write_batch(job_id, owner, records)
                    records = []
        # Exhaust the generator to execute the final whole-file hash check even
        # when gzip finished reading at exactly its trailer boundary.
        for unused in chunks:
            raise ValueError('Unexpected trailing compressed data.')
        if records:
            write_batch(job_id, owner, records)
        if count != entry['rows'] or any(sums[key] != exact(value) for key, value in entry.get('totals', {}).items()):
            raise ValueError('Export row count or control totals do not reconcile.')
        stored = app_tables.bc_finance_rows.search(partition_id=partition_id)
        stored_sums = {key: Decimal(0) for key in sums}
        for stored_row in stored:
            for key in stored_sums:
                value = stored_row['payload'][key]
                if value is not None:
                    stored_sums[key] += exact(value)
        if len(stored) != count or stored_sums != sums:
            raise ValueError('Stored row count or totals do not reconcile.')
        finish_file(job_id, owner, file['file_key'], partition_id, {key: str(value) for key, value in sums.items()}, count)


def published_sha(part):
    """sha256 of the file that produced a published partition (older indexes lack the field)."""
    if part.get('sha256'):
        return part['sha256']
    file = app_tables.bc_sync_files.get(job_id=part.get('job_id'), partition_id=part['partition_id'])
    return file['sha256'] if file is not None else None


def reusable_part(previous_index, entry, file):
    """The last published partition for this company/dataset/month when its bytes are identical."""
    for part in previous_index:
        if (part['company'], part['dataset'], part.get('period_start')) == (entry['company'], entry['dataset'], entry.get('period_start')):
            same = (published_sha(part) == file['sha256'] and part['rows'] == entry['rows']
                    and {k: exact(v) for k, v in part['totals'].items()} == {k: exact(v) for k, v in entry.get('totals', {}).items()})
            return part if same else None
    return None


def reuse_file(job_id, owner, file, part):
    """Check the upload end to end, then point the file at the already reconciled partition."""
    for unused in verified_chunks(job_id, file):
        pass
    finish_file(job_id, owner, file['file_key'], part['partition_id'], part['totals'], int(part['rows']))


def replacement_index(previous, manifest, files):
    index = list(previous)
    for entry in manifest['files']:
        dataset, company = entry['dataset'], entry['company']
        if entry['operation'] == 'replace_dataset':
            index = [part for part in index if (part['company'], part['dataset']) != (company, dataset)]
        else:
            index = [part for part in index if (part['company'], part['dataset'], part.get('period_start')) != (company, dataset, entry['period_start'])]
        file = files[hashlib.sha256(entry['path'].encode()).hexdigest()]
        if not file['verified'] or not file['reconciled']:
            raise ValueError('Unreconciled file cannot be published.')
        index.append({'company': company, 'dataset': dataset, 'period_start': entry.get('period_start'),
                      'period_end_exclusive': entry.get('period_end_exclusive'), 'partition_id': file['partition_id'],
                      'rows': int(file['row_count']), 'totals': file['totals'], 'job_id': file['job_id'],
                      'sha256': file['sha256']})
    return index


@anvil.tables.in_transaction
def publish(job_id, owner, expected_previous, index):
    check_active(job_id, owner)
    job, state = sync._job(job_id), sync._state()
    if state['active_job_id'] != job_id or state['latest_job_id'] != expected_previous:
        raise ValueError('Publication pointer changed.')
    if expected_previous:
        previous = sync._job(expected_previous)
        if completion(job['manifest']) <= completion(previous['manifest']):
            raise ValueError('An older or repeated export cannot replace a newer snapshot.')
    job.update(report_index=index, status='completed', step='Financial data verified and reconciled', finished_at=sync._now(), error=None)
    state.update(latest_job_id=job_id, active_job_id=None)


def ingest_job(job_id, owner):
    job = sync._job(job_id)
    manifest = job['manifest']
    validate_manifest(manifest)
    previous = sync._state()['latest_job_id']
    previous_index = sync._job(previous)['report_index'] or [] if previous else []
    for entry in manifest['files']:
        check_active(job_id, owner)
        file_key = hashlib.sha256(entry['path'].encode()).hexdigest()
        file = app_tables.bc_sync_files.get(job_id=job_id, file_key=file_key)
        if file is None:
            raise ValueError('Missing declared file.')
        if not file['reconciled']:
            part = reusable_part(previous_index, entry, file)
            if part is not None:
                reuse_file(job_id, owner, file, part)
            else:
                ingest_file(job_id, owner, entry, file)
    files = {row['file_key']: row for row in app_tables.bc_sync_files.search(job_id=job_id)}
    index = replacement_index(previous_index, manifest, files)
    for part in index:
        # Indexes published before dedupe existed carry no hash. Record it now, because
        # the bc_sync_files row it comes from is deleted once its job is no longer retained.
        if not part.get('sha256'):
            part['sha256'] = published_sha(part)
    # Detect a key migrating across retained and refreshed months. Failing closed
    # prevents double-counting until an owner-controlled historical correction.
    # Partitions carried over unchanged were checked when they were published, so
    # only scopes that received a new partition need their rows read again.
    carried = {part['partition_id'] for part in previous_index}
    changed = {(part['company'], part['dataset']) for part in index if part['partition_id'] not in carried}
    keys = {}
    for part in index:
        scope = (part['company'], part['dataset'])
        if scope not in changed:
            continue
        seen = keys.setdefault(scope, set())
        for row in app_tables.bc_finance_rows.search(partition_id=part['partition_id']):
            if row['row_key'] in seen:
                raise ValueError('Duplicate keys across retained partitions.')
            seen.add(row['row_key'])
    publish(job_id, owner, previous, index)
    cleanup(job_id, previous, index)


def cleanup(job_id, previous, index):
    """Keep only the current and previous snapshots. Idempotent, so an interrupted run is finished by the next one.

    Order matters: rows and chunks go before the bc_sync_files rows that record where they are.
    """
    keep_jobs = {job_id}
    keep_parts = {part['partition_id'] for part in index}
    if previous:
        keep_jobs.add(previous)
        keep_parts.update(part['partition_id'] for part in sync._job(previous)['report_index'] or [])
    files = list(app_tables.bc_sync_files.search())
    for partition_id in {f['partition_id'] for f in files if f['partition_id']} - keep_parts:
        delete_partition(partition_id)
    # Upload chunks are only needed until a job is loaded. Jobs still in flight are left alone.
    for old_job in {f['job_id'] for f in files}:
        if sync._job(old_job)['status'] not in sync.ACTIVE:
            app_tables.bc_sync_chunks.search(job_id=old_job).delete_all_rows()
    for old_job in {f['job_id'] for f in files} - keep_jobs:
        if sync._job(old_job)['status'] not in sync.ACTIVE:
            app_tables.bc_sync_files.search(job_id=old_job).delete_all_rows()
