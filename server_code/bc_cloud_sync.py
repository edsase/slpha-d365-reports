import anvil.google.auth, anvil.google.drive, anvil.google.mail
from anvil.google.drive import app_files
"""Client Uplink receiver, authenticated finance controls and atomic publication.

Worker positional contracts follow the deployed Windows worker. Raw uploads never
leave trusted server code. Publication follows hash verification and reconciliation.
"""
import datetime as dt
import hashlib
import hmac
import json
import math
from pathlib import PurePosixPath
import re
import uuid

import anvil
import anvil.secrets
import anvil.server
import anvil.tables
from anvil.tables import app_tables
import anvil.users

SOURCE_ID = 'BC_PRODUCTION'
ALLOWED_PROFILES = ('core', 'finance', 'extended')
SCHEDULE_PROFILE = 'finance'
REFRESH_MONTHS = 24
CHUNK_BYTES = 2 * 1024 * 1024
MAX_FILE_BYTES = 2 * 1024 ** 3
MAX_BATCH_BYTES = 10 * 1024 ** 3
MAX_FILES = 128
MAX_MANIFEST_BYTES = 4 * 1024 * 1024
ACTIVE = ('queued', 'running', 'uploading', 'verifying')
STATUSES = ACTIVE + ('completed', 'failed')
HEX64 = re.compile(r'^[0-9a-f]{64}$')
PUBLIC_FIELDS = ('job_id', 'profile', 'status', 'trigger', 'requested_at', 'started_at',
                 'finished_at', 'heartbeat_at', 'step', 'files_total', 'files_verified',
                 'bytes_total', 'bytes_uploaded', 'error')


def _now():
    return dt.datetime.now(dt.timezone.utc)


def _age(value):
    if value is None:
        return None
    if value.tzinfo is None:
        value = value.replace(tzinfo=dt.timezone.utc)
    return max(0, (_now() - value).total_seconds())


def _require_user(*, start=False, admin=False):
    user = anvil.users.get_user()
    allowed = user is not None and user['enabled'] is True
    if allowed:
        allowed = user['can_admin_finance_sync'] is True if admin else user['can_sync_finance'] is True or (not start and user['can_view_finance_exports'] is True)
    if not allowed:
        raise anvil.server.PermissionDenied('Finance sync permission required.')
    return user


def _state():
    row = app_tables.bc_sync_state.get(source_id=SOURCE_ID)
    if row is None:
        raise RuntimeError('Run initialize_bc_sync() in the server console first.')
    return row


@anvil.tables.in_transaction
def initialize_bc_sync():
    """Idempotent trusted bootstrap. The callable wrapper enforces sync permission."""
    if app_tables.bc_sync_state.get(source_id=SOURCE_ID) is None:
        app_tables.bc_sync_state.add_row(source_id=SOURCE_ID)
    return 'BC sync initialized for ' + SOURCE_ID


@anvil.server.callable(require_user=True)
def bc_initialize_sync() -> str:
    _require_user(start=True)
    return initialize_bc_sync()


def _worker_auth(token):
    context = anvil.server.context
    caller_type = getattr(getattr(context, 'remote_caller', None), 'type', None)
    client_type = getattr(getattr(context, 'client', None), 'type', None)
    if 'client_uplink' not in (caller_type, client_type):
        raise anvil.server.PermissionDenied(
            'Use the configured Client Uplink worker (remote_caller=%s, client=%s).' % (caller_type, client_type))


def _job(job_id):
    if not isinstance(job_id, str) or not re.fullmatch(r'[0-9a-f]{32}', job_id):
        raise ValueError('Invalid job ID.')
    row = app_tables.bc_sync_jobs.get(source_id=SOURCE_ID, job_id=job_id)
    if row is None:
        raise ValueError('Unknown export job.')
    return row


def _owned_job(job_id, lease):
    row = _job(job_id)
    expected = row['lease_token']
    if not isinstance(lease, str) or not re.fullmatch(r'[0-9a-f]{32}', lease) or not expected or not hmac.compare_digest(lease, expected):
        raise anvil.server.PermissionDenied('Worker does not own this job.')
    return row


def _public_job(row):
    return {key: row[key] for key in PUBLIC_FIELDS} if row is not None else None


@anvil.tables.in_transaction
def _enqueue(profile, trigger, requested_by=None, schedule_slot=None):
    if profile not in ALLOWED_PROFILES:
        raise ValueError('Profile is not allowed.')
    state = _state()
    if schedule_slot and state['last_schedule_slot'] == schedule_slot:
        existing = state['active_job_id'] or state['latest_job_id'] or state['last_job_id']
        return {'created': False, 'job': _public_job(_job(existing)) if existing else None}
    if schedule_slot:
        state['last_schedule_slot'] = schedule_slot
    if state['active_job_id']:
        job = _job(state['active_job_id'])
        if job['status'] in ACTIVE:
            state['active_job_id'] = job['job_id']
            return {'created': False, 'job': _public_job(job)}
    job_id = uuid.uuid4().hex
    row = app_tables.bc_sync_jobs.add_row(
        job_id=job_id, source_id=SOURCE_ID, profile=profile, refresh_months=REFRESH_MONTHS,
        trigger=trigger, requested_by=requested_by, status='queued', requested_at=_now(),
        step='Waiting for local worker', files_total=0, files_verified=0,
        bytes_total=0, bytes_uploaded=0)
    state.update(active_job_id=job_id, last_job_id=job_id)
    return {'created': True, 'job': _public_job(row)}


@anvil.server.callable(require_user=True)
def bc_request_refresh(profile='finance') -> dict:
    return _enqueue(profile, 'button', _require_user(start=True))


@anvil.server.background_task
def bc_scheduled_refresh():
    """Configure hourly in UTC in Anvil Scheduled Tasks, independent of browsers."""
    return _enqueue(SCHEDULE_PROFILE, 'schedule', schedule_slot=_now().strftime('%Y-%m-%dT%H'))


@anvil.server.callable(require_user=True)
def bc_refresh_status() -> dict:
    user = _require_user()
    state = app_tables.bc_sync_state.get(source_id=SOURCE_ID)
    if state is None:
        return {'active': None, 'latest': None, 'recent': None, 'worker_online': False,
                'worker_seen_at': None, 'can_start': False,
                'can_initialize': user['can_sync_finance'] is True,
                'can_admin': user['can_admin_finance_sync'] is True, 'initialized': False}
    active = _job(state['active_job_id']) if state['active_job_id'] else None
    latest = _job(state['latest_job_id']) if state['latest_job_id'] else None
    recent = _job(state['last_job_id']) if state['last_job_id'] else None
    seen = state['worker_seen_at']
    age = _age(seen)
    return {'active': _public_job(active), 'latest': _public_job(latest), 'recent': _public_job(recent),
            'worker_online': age is not None and age < 120, 'worker_seen_at': seen,
            'can_start': user['can_sync_finance'] is True,
            'can_admin': user['can_admin_finance_sync'] is True,
            'can_initialize': False, 'initialized': True}


@anvil.server.callable
@anvil.tables.in_transaction
def bc_worker_poll(token, worker_id) -> dict | None:
    _worker_auth(token)
    if not isinstance(worker_id, str) or not re.fullmatch(r'[A-Za-z0-9_.-]{1,100}', worker_id):
        raise ValueError('Invalid worker ID.')
    state = _state()
    state.update(worker_id=worker_id, worker_seen_at=_now())
    if not state['active_job_id']:
        return None
    row = _job(state['active_job_id'])
    if row['status'] not in ACTIVE:
        state['active_job_id'] = None
        return None
    if row['status'] == 'queued':
        row.update(status='running', started_at=_now(), worker_id=worker_id,
                   lease_token=uuid.uuid4().hex, step='Exporting from Business Central')
    elif row['worker_id'] != worker_id:
        return None
    row['heartbeat_at'] = _now()
    return {key: row[key] for key in ('job_id', 'source_id', 'profile', 'refresh_months', 'status', 'lease_token', 'started_at')}


@anvil.server.callable
@anvil.tables.in_transaction
def bc_worker_heartbeat(token, job_id, lease_token, step) -> str:
    _worker_auth(token)
    row = _owned_job(job_id, lease_token)
    if row['status'] in ACTIVE:
        row.update(heartbeat_at=_now(), step=str(step)[:120])
        _state()['worker_seen_at'] = _now()
    return row['status']


def _normalize_manifest(manifest):
    if not isinstance(manifest, dict) or manifest.get('status') != 'complete' or manifest.get('source_id') != SOURCE_ID:
        raise ValueError('Only complete manifests from BC_PRODUCTION are accepted.')
    files = manifest.get('files')
    if not isinstance(files, list) or not 1 <= len(files) <= MAX_FILES:
        raise ValueError('Invalid file count.')
    normalized, seen, total = [], set(), 0
    for entry in files:
        path = entry.get('path') if isinstance(entry, dict) else None
        if (not isinstance(path, str) or len(path) > 512 or '\\' in path or ':' in path
                or PurePosixPath(path).is_absolute() or any(p in ('', '.', '..') for p in path.split('/'))
                or not path.endswith('.jsonl.gz') or path in seen):
            raise ValueError('Unsafe or repeated export path.')
        size, checksum = entry.get('bytes'), entry.get('sha256')
        if type(size) is not int or not 0 < size <= MAX_FILE_BYTES or not isinstance(checksum, str) or not HEX64.fullmatch(checksum):
            raise ValueError('Invalid export size or checksum.')
        seen.add(path)
        total += size
        normalized.append({'path': path, 'file_key': hashlib.sha256(path.encode()).hexdigest(),
                           'bytes': size, 'sha256': checksum, 'chunks': math.ceil(size / CHUNK_BYTES)})
    if total > MAX_BATCH_BYTES:
        raise ValueError('Export batch is too large.')
    return normalized, total


@anvil.server.callable
def bc_worker_begin_upload(token, job_id, lease_token, manifest_media) -> dict:
    _worker_auth(token)
    job = _owned_job(job_id, lease_token)
    if not isinstance(manifest_media, anvil.Media) or manifest_media.length > MAX_MANIFEST_BYTES:
        _fail(job_id, 'The export manifest exceeds the supported limit.')
        return {'status': 'failed', 'chunk_bytes': CHUNK_BYTES, 'files': []}
    raw = manifest_media.get_bytes()
    try:
        if len(raw) > MAX_MANIFEST_BYTES:
            raise ValueError('Manifest too large.')
        manifest = json.loads(raw.decode('utf-8'))
        files, total = _normalize_manifest(manifest)
        from . import FinanceIngestion
        FinanceIngestion.validate_manifest(manifest)
    except (ValueError, UnicodeError):
        _fail(job_id, 'The export manifest is invalid or uses unsupported loading semantics.')
        return {'status': 'failed', 'chunk_bytes': CHUNK_BYTES, 'files': []}
    return _begin_upload(job['job_id'], lease_token, manifest, hashlib.sha256(raw).hexdigest(), files, total)


@anvil.tables.in_transaction
def _begin_upload(job_id, lease, manifest, digest, files, total):
    row = _owned_job(job_id, lease)
    if row['manifest_sha256'] and row['manifest_sha256'] != digest:
        _fail(job_id, 'The worker sent a different export manifest for the same job.')
        return {'status': 'failed', 'chunk_bytes': CHUNK_BYTES, 'files': []}
    if row['status'] not in ACTIVE + ('completed',):
        return {'status': row['status'], 'chunk_bytes': CHUNK_BYTES, 'files': []}
    if row['manifest_sha256'] is None:
        for entry in files:
            app_tables.bc_sync_files.add_row(job_id=job_id, file_key=entry['file_key'],
                path=entry['path'], size=entry['bytes'], sha256=entry['sha256'], chunks=entry['chunks'], verified=False)
        row.update(manifest=manifest, manifest_sha256=digest, status='uploading',
                   files_total=len(files), bytes_total=total, step='Uploading export files')
    row['heartbeat_at'] = _now()
    return {'status': row['status'], 'chunk_bytes': CHUNK_BYTES, 'files': files}


@anvil.server.callable
def bc_worker_file_progress(token, job_id, lease_token, file_key) -> list:
    _worker_auth(token)
    _owned_job(job_id, lease_token)
    if app_tables.bc_sync_files.get(job_id=job_id, file_key=file_key) is None:
        _fail(job_id, 'The worker requested an undeclared export file.')
        return []
    return [int(row['chunk_index']) for row in app_tables.bc_sync_chunks.search(job_id=job_id, file_key=file_key)]


@anvil.server.callable
def bc_worker_upload_chunk(token, job_id, lease_token, file_key, chunk_index, sha256_hex, media) -> dict:
    _worker_auth(token)
    _owned_job(job_id, lease_token)
    if type(chunk_index) is not int or not isinstance(sha256_hex, str) or not HEX64.fullmatch(sha256_hex):
        _fail(job_id, 'Invalid upload chunk metadata.')
        return {'stored': False}
    if not isinstance(media, anvil.Media) or not 0 < media.length <= CHUNK_BYTES:
        _fail(job_id, 'Invalid upload chunk size.')
        return {'stored': False}
    data = media.get_bytes()
    if hashlib.sha256(data).hexdigest() != sha256_hex:
        _fail(job_id, 'An uploaded chunk failed checksum validation.')
        return {'stored': False}
    return _store_chunk(job_id, lease_token, file_key, chunk_index, sha256_hex, len(data), media)


@anvil.tables.in_transaction
def _store_chunk(job_id, lease, file_key, index, digest, size, media):
    job = _owned_job(job_id, lease)
    if job['status'] != 'uploading':
        return {'stored': False, 'status': job['status']}
    file = app_tables.bc_sync_files.get(job_id=job_id, file_key=file_key)
    if file is None or not 0 <= index < int(file['chunks']) or size != min(CHUNK_BYTES, int(file['size']) - index * CHUNK_BYTES):
        _fail(job_id, 'An undeclared or incorrectly sized chunk was received.')
        return {'stored': False}
    previous = app_tables.bc_sync_chunks.get(job_id=job_id, file_key=file_key, chunk_index=index)
    if previous is not None:
        if previous['sha256'] != digest or int(previous['size']) != size:
            _fail(job_id, 'A retried chunk has different contents.')
        return {'stored': False, 'bytes_uploaded': job['bytes_uploaded']}
    app_tables.bc_sync_chunks.add_row(job_id=job_id, file_key=file_key, chunk_index=index, sha256=digest, size=size, data=media)
    job.update(bytes_uploaded=int(job['bytes_uploaded'] or 0) + size, heartbeat_at=_now())
    return {'stored': True, 'bytes_uploaded': job['bytes_uploaded']}


@anvil.tables.in_transaction
def _reserve_verification(job_id, lease, observed_task):
    job = _owned_job(job_id, lease)
    if job['status'] == 'uploading':
        if int(job['bytes_uploaded']) != int(job['bytes_total']):
            raise ValueError('Upload is incomplete.')
        job.update(status='verifying', step='Verifying and reconciling uploaded data')
    if job['status'] != 'verifying':
        return False
    if (job['verify_task_id'] or job['verify_owner']) != observed_task:
        return False
    if job['verify_dispatch_at'] and _age(job['verify_dispatch_at']) < 60:
        return False
    job.update(verify_dispatch_at=_now(), verify_owner=None)
    return True


@anvil.server.callable
def bc_worker_finish_upload(token, job_id, lease_token) -> str:
    _worker_auth(token)
    job = _owned_job(job_id, lease_token)
    if job['status'] not in ('uploading', 'verifying'):
        return job['status']
    task_id = job['verify_task_id'] or job['verify_owner']
    if task_id:
        try:
            if anvil.server.get_background_task(task_id).is_running():
                return job['status']
        except anvil.server.BackgroundTaskNotFound:
            pass
    if _reserve_verification(job_id, lease_token, task_id):
        task = anvil.server.launch_background_task('bc_verify_and_publish', job_id)
        _attach_verify_task(job_id, task.get_id())
    return _job(job_id)['status']


@anvil.tables.in_transaction
def _attach_verify_task(job_id, task_id):
    job = _job(job_id)
    if job['status'] == 'verifying':
        job['verify_task_id'] = task_id


@anvil.tables.in_transaction
def _claim_verification(job_id, owner):
    job = _job(job_id)
    if job['status'] != 'verifying' or job['verify_owner']:
        return False
    job['verify_owner'] = owner
    return True


@anvil.tables.in_transaction
def _fail(job_id, message):
    job, state = _job(job_id), _state()
    if job['status'] not in ACTIVE:
        return
    job.update(status='failed', step='Refresh failed', finished_at=_now(), error=message[:300])
    if state['active_job_id'] == job_id:
        state['active_job_id'] = None


@anvil.tables.in_transaction
def _fail_verification(job_id, owner):
    if _job(job_id)['verify_owner'] == owner:
        _fail(job_id, 'Verification or reconciliation failed. Previous published data remains available.')


@anvil.server.background_task
def bc_verify_and_publish(job_id):
    """Verify immutable uploads, stage reconciled rows, then atomically switch snapshots."""
    from . import FinanceIngestion
    owner = anvil.server.context.background_task_id or uuid.uuid4().hex
    if not _claim_verification(job_id, owner):
        return
    try:
        FinanceIngestion.ingest_job(job_id, owner)
    except Exception:
        # Record a sanitized failure and retain the old publication, then preserve
        # the traceback in the trusted background task for administrator diagnosis.
        _fail_verification(job_id, owner)
        raise
    # The snapshot is published. Prepare its reporting ledger now so the first report opens quickly.
    from . import FinanceData
    FinanceData.build_cache(job_id)


@anvil.server.callable
def bc_worker_fail(token, job_id, lease_token, code) -> str:
    _worker_auth(token)
    _owned_job(job_id, lease_token)
    allowed = {'export_failed', 'export_timeout', 'invalid_local_manifest', 'local_file_changed'}
    code = code if code in allowed else 'export_failed'
    _fail(job_id, 'Local refresh failed (%s). Check the Windows worker log.' % code)
    return _job(job_id)['status']


@anvil.server.callable(require_user=True)
def bc_job_history(limit=25, status=None, page=0) -> list:
    """Bounded newest-first sanitized history, with optional status and page."""
    _require_user()
    if type(limit) is not int or type(page) is not int or not 0 <= page <= 10000 or status not in STATUSES + (None,):
        raise ValueError('Invalid history filter.')
    limit = max(1, min(limit, 100))
    filters = {'source_id': SOURCE_ID}
    if status:
        filters['status'] = status
    rows = app_tables.bc_sync_jobs.search(anvil.tables.order_by('requested_at', ascending=False), **filters)[page * limit:(page + 1) * limit]
    result = []
    for row in rows:
        entry = _public_job(row)
        started, finished = row['started_at'], row['finished_at']
        requester = row['requested_by']
        entry.update(refresh_months=row['refresh_months'], requested_by=requester['email'] if requester is not None else None,
                     duration_seconds=max(0, (finished - started).total_seconds()) if started and finished else _age(started))
        result.append(entry)
    return result


@anvil.server.callable(require_user=True)
def bc_job_detail(job_id) -> dict:
    _require_user()
    job = _job(job_id)
    manifest = job['manifest'] or {}
    result = _public_job(job)
    result['manifest'] = {key: manifest.get(key) for key in ('batch_id', 'companies', 'started_utc', 'completed_utc', 'exporter_version', 'consistency')}
    stored = {row['file_key']: row for row in app_tables.bc_sync_files.search(job_id=job_id)}
    consistency = result['manifest'].get('consistency')
    result['manifest']['consistency'] = {key: consistency.get(key) for key in ('isolation', 'cross_query_snapshot', 'note')} if isinstance(consistency, dict) else None
    result['files'] = []
    for entry in manifest.get('files', []):
        file = stored.get(hashlib.sha256(entry['path'].encode()).hexdigest())
        item = {key: entry.get(key) for key in ('company', 'dataset', 'partition', 'rows', 'operation', 'period_start', 'period_end_exclusive', 'bytes')}
        # File rows of snapshots older than the previous one are pruned after publication.
        pruned = file is None and job['status'] == 'completed'
        item.update(totals={key: str(value) for key, value in entry.get('totals', {}).items()},
                    verified=pruned or bool(file and file['verified']), reconciled=pruned or bool(file and file['reconciled']))
        result['files'].append(item)
    return result


@anvil.server.callable(require_user=True)
@anvil.tables.in_transaction
def bc_admin_cancel_active(reason) -> dict | None:
    user = _require_user(admin=True)
    if not isinstance(reason, str) or not reason.strip():
        raise ValueError('A cancellation reason is required.')
    state = _state()
    if not state['active_job_id']:
        return None
    job_id = state['active_job_id']
    _fail(job_id, 'Cancelled by %s: %s' % (user['email'], reason.strip()[:120]))
    return _public_job(_job(job_id))


@anvil.server.callable(require_user=True)
def bc_admin_worker_status() -> dict:
    _require_user(admin=True)
    state = _state()
    active = _job(state['active_job_id']) if state['active_job_id'] else None
    age = _age(state['worker_seen_at'])
    return {'worker_id': state['worker_id'], 'worker_seen_at': state['worker_seen_at'],
            'age_seconds': age, 'worker_online': age is not None and age < 120,
            'heartbeat_at': active['heartbeat_at'] if active else None,
            'step': active['step'] if active else None, 'last_schedule_slot': state['last_schedule_slot']}


@anvil.server.callable(require_user=True)
def bc_latest_export() -> dict | None:
    """Return sanitized published metadata. Raw files remain server-only."""
    _require_user()
    state = _state()
    return bc_job_detail(state['latest_job_id']) if state['latest_job_id'] else None


def published_file_chunks(job_id, path):
    """Trusted-only ingestion helper. Never register as a callable."""
    job = _job(job_id)
    if job['status'] != 'completed':
        raise ValueError('Export is not published.')
    file_key = hashlib.sha256(path.encode()).hexdigest()
    file = app_tables.bc_sync_files.get(job_id=job_id, file_key=file_key)
    if file is None or file['path'] != path:
        raise ValueError('Unknown export file.')
    for row in app_tables.bc_sync_chunks.search(anvil.tables.order_by('chunk_index'), job_id=job_id, file_key=file_key):
        yield row['data'].get_bytes()
