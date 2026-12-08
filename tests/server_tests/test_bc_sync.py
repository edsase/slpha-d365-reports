"""Contract and finance-ingestion tests using the real temporary Data Tables."""
import datetime as dt
from decimal import Decimal
import gzip
import hashlib
import json
from types import SimpleNamespace
import uuid

import anvil
import anvil.server
import anvil.users
import anvil.testing.server
from anvil.tables import app_tables
import pytest
from SLPHA___D365___Reports import bc_cloud_sync as sync, FinanceIngestion as ingest, FinanceReports as reports, FinanceData as fin, FinanceModel as model, FinanceAI as ai

TABLES = (app_tables.bc_ledger_cache, app_tables.bc_account_map, app_tables.bc_finance_rows, app_tables.bc_sync_chunks, app_tables.bc_sync_files, app_tables.bc_sync_jobs, app_tables.bc_sync_state)

@pytest.fixture
def env(monkeypatch):
    for table in TABLES:
        table.delete_all_rows()
    user = app_tables.users.add_row(email='finance@example.test', enabled=True, can_sync_finance=True, can_view_finance_exports=False, can_admin_finance_sync=True)
    anvil.users.force_login(user)
    sync.bc_initialize_sync()
    # Transport authentication is tested separately. Here only the boundary is
    # substituted so receiver/ingestion paths run against real database rows.
    monkeypatch.setattr(sync, '_worker_auth', lambda token: None)
    yield user
    anvil.testing.server.wait_for_background_tasks_to_finish()
    anvil.users.logout()
    for table in TABLES:
        table.delete_all_rows()
    user.delete()


def gl_row(number=1, amount='0.10000000000000000000', month='2026-10', closing=False):
    return {'Entry_No': number, 'GL_Account_No':'1000', 'Posting_Date':month+'-01T00:00:00', 'Posting_Date_Calendar':month+'-01', 'Posting_Date_Is_Closing':closing,
            'Amount':amount, 'Debit_Amount':amount, 'Credit_Amount':'0', 'Document_No':'DOC',
            '_bc_source':sync.SOURCE_ID, '_bc_company':'COMPANY A', '_bc_dataset':'gl_entries'}


def export_file(dataset, records, month='2026-10', totals=None, keys=None):
    raw = gzip.compress(b''.join((json.dumps(row)+'\n').encode() for row in records))
    entry = {'path':'A/'+dataset+'/'+month+'.jsonl.gz', 'dataset':dataset, 'company':'COMPANY A', 'partition':month,
             'operation':'replace_range' if dataset in ingest.MONTHLY else 'replace_dataset',
             'rows':len(records), 'key_fields': keys or (['Entry_No'] if dataset in ingest.MONTHLY else ingest.FULL_KEYS[dataset]),
             'columns': {'Amount': {'sql_type':'decimal'}}, 'totals': totals or {}, 'bytes':len(raw), 'sha256':hashlib.sha256(raw).hexdigest()}
    if dataset in ingest.MONTHLY:
        start = dt.date.fromisoformat(month+'-01')
        end = (start.replace(day=28)+dt.timedelta(days=4)).replace(day=1)
        entry.update(period_start=str(start), period_end_exclusive=str(end))
    return entry, raw


def upload(files, sequence=1):
    sync.bc_request_refresh('finance')
    job = sync.bc_worker_poll(None, 'test-worker')
    manifest = {'format_version':1,'batch_id':'batch-'+str(sequence),'source_id':sync.SOURCE_ID,'status':'complete','companies':['COMPANY A'],
                'completed_utc':'2026-12-07T23:{:02d}:00Z'.format(sequence),'opening_balances_supplied':False,'files':[entry for entry,raw in files]}
    media = anvil.BlobMedia('application/json', json.dumps(manifest).encode())
    plan = sync.bc_worker_begin_upload(None,job['job_id'],job['lease_token'],media)
    assert plan['status'] == 'uploading'
    # The exact same manifest is safe after a lost response.
    assert sync.bc_worker_begin_upload(None,job['job_id'],job['lease_token'],media) == plan
    for info, (entry, raw) in zip(plan['files'], files):
        for index, offset in enumerate(range(0,len(raw),sync.CHUNK_BYTES)):
            chunk = raw[offset:offset+sync.CHUNK_BYTES]
            digest = hashlib.sha256(chunk).hexdigest()
            payload = anvil.BlobMedia('application/octet-stream',chunk)
            first = sync.bc_worker_upload_chunk(None,job['job_id'],job['lease_token'],info['file_key'],index,digest,payload)
            second = sync.bc_worker_upload_chunk(None,job['job_id'],job['lease_token'],info['file_key'],index,digest,payload)
            assert first['stored'] is True
            assert second['stored'] is False
        assert sync.bc_worker_file_progress(None,job['job_id'],job['lease_token'],info['file_key']) == list(range(info['chunks']))
    return job


def finish(job):
    sync.bc_worker_finish_upload(None,job['job_id'],job['lease_token'])
    anvil.testing.server.wait_for_background_tasks_to_finish()
    return sync._job(job['job_id'])


def test_replacement_empty_month_and_retained_history(env):
    first = upload([export_file('gl_entries',[gl_row(1)],'2026-10',{'Amount':'0.10000000000000000000'}),
                    export_file('gl_entries',[gl_row(2, '0.2', '2026-09')],'2026-09',{'Amount':'0.2'})])
    assert finish(first)['status'] == 'completed'
    index1 = reports.snapshot()['report_index']
    assert sum(part['rows'] for part in index1) == 2
    second = upload([export_file('gl_entries',[gl_row(1)],totals={'Amount':'0.1'})],2)
    assert finish(second)['status'] == 'completed'
    assert sum(part['rows'] for part in reports.snapshot()['report_index']) == 2
    assert sum((Decimal(part['totals']['Amount']) for part in reports.snapshot()['report_index']),Decimal(0)) == Decimal('0.3')
    third = upload([export_file('gl_entries',[],totals={'Amount':'0'})],3)
    assert finish(third)['status'] == 'completed'
    assert sum(part['rows'] for part in reports.snapshot()['report_index']) == 1
    assert sum(part['rows'] for part in sync._job(first['job_id'])['report_index']) == 2


def test_full_dataset_replacement_and_decimal_reconciliation(env):
    def account(no):
        return {'No':no,'Name':'Account','_bc_source':sync.SOURCE_ID,'_bc_company':'COMPANY A','_bc_dataset':'gl_accounts'}
    first=upload([export_file('gl_accounts',[account('1'),account('2')])])
    assert finish(first)['status']=='completed'
    second=upload([export_file('gl_accounts',[account('2')])],2)
    assert finish(second)['status']=='completed'
    assert [row['No'] for row in reports.payloads(reports.partitions(reports.snapshot(), 'COMPANY A','gl_accounts'))] == ['2']


def test_bad_total_preserves_previous_publication(env):
    good = upload([export_file('gl_entries',[gl_row()],totals={'Amount':'0.1'})])
    assert finish(good)['status'] == 'completed'
    bad = upload([export_file('gl_entries',[gl_row()],totals={'Amount':'0.2'})],2)
    assert finish(bad)['status'] == 'failed'
    assert sync._state()['latest_job_id'] == good['job_id']


def test_queue_coalescing_schedule_and_offline(env):
    a=sync.bc_request_refresh()
    b=sync.bc_request_refresh()
    c=sync.bc_scheduled_refresh()
    d=sync.bc_scheduled_refresh()
    assert a['created'] is True
    assert b['created'] is False and c['created'] is False and d['created'] is False
    assert len(app_tables.bc_sync_jobs.search()) == 1
    status=sync.bc_refresh_status()
    assert status['active']['status']=='queued'
    assert status['worker_online'] is False


def test_same_worker_resumes_other_worker_cannot_takeover_and_cancel(env):
    sync.bc_request_refresh()
    first=sync.bc_worker_poll(None,'one')
    assert sync.bc_worker_poll(None,'one')['lease_token']==first['lease_token']
    assert sync.bc_worker_poll(None,'two') is None
    cancelled=sync.bc_admin_cancel_active('Machine lost, original worker stopped')
    assert cancelled['status']=='failed'
    assert sync.bc_worker_heartbeat(None,first['job_id'],first['lease_token'],'still working')=='failed'
    assert sync._state()['latest_job_id'] is None


def test_no_permission_and_worker_denial():
    anvil.users.logout()
    for function,args in [(sync.bc_request_refresh,()),(sync.bc_refresh_status,()),(sync.bc_job_history,()),(sync.bc_job_detail,('0'*32,)),(sync.bc_admin_cancel_active,('reason',)),(sync.bc_admin_worker_status,()),(sync.bc_initialize_sync,())]:
        with pytest.raises(anvil.server.PermissionDenied):
            function(*args)
    # The actual test caller is trusted server code, which worker auth rejects.
    with pytest.raises(anvil.server.PermissionDenied):
        sync.bc_worker_poll('irrelevant','worker')


def test_public_summaries_do_not_leak(env):
    job=upload([export_file('gl_entries',[gl_row()],totals={'Amount':'0.1'})])
    assert finish(job)['status']=='completed'
    data=[sync.bc_refresh_status(),sync.bc_job_history(),sync.bc_job_detail(job['job_id']),sync.bc_latest_export()]
    forbidden={'lease_token','worker_id','verify_task_id','verify_owner','manifest_sha256','physical_table','data','payload'}
    def inspect(value):
        if isinstance(value,dict):
            assert not set(value) & forbidden
            for v in value.values(): inspect(v)
        elif isinstance(value,list):
            for v in value:inspect(v)
        else:
            assert not isinstance(value,anvil.Media)
    inspect(data)


def test_older_batch_cannot_replace_newer(env):
    good=upload([export_file('gl_entries',[gl_row()],totals={'Amount':'0.1'})],2)
    assert finish(good)['status']=='completed'
    old=upload([export_file('gl_entries',[],totals={'Amount':'0'})],1)
    assert finish(old)['status']=='failed'
    assert sync._state()['latest_job_id']==good['job_id']


def test_unsupported_upsert_is_rejected(env):
    sync.bc_request_refresh()
    job=sync.bc_worker_poll(None,'worker')
    entry,raw=export_file('gl_entries',[gl_row()])
    entry['operation']='upsert_changes'
    manifest={'format_version':1,'batch_id':'batch','source_id':sync.SOURCE_ID,'status':'complete','companies':['COMPANY A'],'completed_utc':'2026-12-07T23:00:00Z','files':[entry]}
    result=sync.bc_worker_begin_upload(None,job['job_id'],job['lease_token'],anvil.BlobMedia('application/json',json.dumps(manifest).encode()))
    assert result['status']=='failed'


@pytest.mark.parametrize('caller_type', ['browser', 'http', 'uplink', 'server_module', 'background_task'])
def test_all_worker_functions_reject_non_client_uplink(monkeypatch, caller_type):
    monkeypatch.setattr(sync.anvil.server, 'context', SimpleNamespace(remote_caller=SimpleNamespace(type=caller_type)))
    functions = [
        (sync.bc_worker_poll, ('invalid', 'worker')),
        (sync.bc_worker_heartbeat, ('invalid', '0'*32, '0'*32, 'step')),
        (sync.bc_worker_begin_upload, ('invalid', '0'*32, '0'*32, None)),
        (sync.bc_worker_file_progress, ('invalid', '0'*32, '0'*32, 'file')),
        (sync.bc_worker_upload_chunk, ('invalid', '0'*32, '0'*32, 'file', 0, '0'*64, None)),
        (sync.bc_worker_finish_upload, ('invalid', '0'*32, '0'*32)),
        (sync.bc_worker_fail, ('invalid', '0'*32, '0'*32, 'export_failed')),
    ]
    for function,args in functions:
        with pytest.raises(anvil.server.PermissionDenied):
            function(*args)


def test_client_uplink_requires_matching_shared_secret(monkeypatch):
    credential = uuid.uuid4().hex + uuid.uuid4().hex
    monkeypatch.setattr(sync.anvil.server, 'context', SimpleNamespace(remote_caller=SimpleNamespace(type='client_uplink')))
    monkeypatch.setattr(sync.anvil.secrets, 'get_secret', lambda name: credential)
    with pytest.raises(anvil.server.PermissionDenied):
        sync._worker_auth('incorrect')
    sync._worker_auth(credential)
    monkeypatch.setattr(sync.anvil.secrets, 'get_secret', lambda name: 'short')
    with pytest.raises(anvil.server.PermissionDenied):
        sync._worker_auth('short')


def test_tampered_stored_chunk_fails_verification(env):
    good=upload([export_file('gl_entries',[gl_row()],totals={'Amount':'0.1'})])
    assert finish(good)['status']=='completed'
    bad=upload([export_file('gl_entries',[gl_row()],totals={'Amount':'0.1'})],2)
    chunk=app_tables.bc_sync_chunks.search(job_id=bad['job_id'])[0]
    raw=chunk['data'].get_bytes()
    chunk['data']=anvil.BlobMedia('application/octet-stream',b'X'+raw[1:])
    assert finish(bad)['status']=='failed'
    assert sync._state()['latest_job_id']==good['job_id']


def test_concurrent_requests_serialize(env):
    # Background tasks supply real Anvil call contexts independently of this
    # signed-in button request. Plain Python threads have no Anvil call context.
    tasks = [anvil.server.launch_background_task('bc_scheduled_refresh') for _ in range(2)]
    first = sync.bc_request_refresh()
    second = sync.bc_request_refresh()
    anvil.testing.server.wait_for_background_tasks_to_finish()
    assert first['job']['job_id'] == second['job']['job_id']
    assert len(app_tables.bc_sync_jobs.search()) == 1
    assert sync._state()['last_schedule_slot'] == sync._now().strftime('%Y-%m-%dT%H')


def test_cancel_preserves_previous_snapshot(env):
    good=upload([export_file('gl_entries',[gl_row()],totals={'Amount':'0.1'})])
    assert finish(good)['status']=='completed'
    sync.bc_request_refresh()
    active=sync.bc_worker_poll(None,'test-worker')
    assert sync.bc_admin_cancel_active('Original worker stopped')['status']=='failed'
    assert sync.bc_worker_heartbeat(None,active['job_id'],active['lease_token'],'Exporting')=='failed'
    assert sync._state()['latest_job_id']==good['job_id']
    assert reports.snapshot()['job_id']==good['job_id']


def test_view_only_and_sync_permissions_are_enforced(env):
    env.update(can_sync_finance=False,can_view_finance_exports=True,can_admin_finance_sync=False)
    assert sync.bc_refresh_status()['can_start'] is False
    assert sync.bc_job_history()==[]
    for function,args in [(sync.bc_request_refresh,()),(sync.bc_initialize_sync,()),(sync.bc_admin_worker_status,()),(sync.bc_admin_cancel_active,('reason',))]:
        with pytest.raises(anvil.server.PermissionDenied):
            function(*args)
    env.update(can_sync_finance=True,can_view_finance_exports=False)
    assert sync.bc_refresh_status()['can_start'] is True
    assert sync.bc_request_refresh()['created'] is True
    with pytest.raises(anvil.server.PermissionDenied):
        sync.bc_admin_cancel_active('reason')


def test_verification_reservation_coalesces_repeated_finish(env):
    job=upload([export_file('gl_entries',[gl_row()],totals={'Amount':'0.1'})])
    assert sync._reserve_verification(job['job_id'],job['lease_token'],None) is True
    assert sync._reserve_verification(job['job_id'],job['lease_token'],None) is False
    assert sync._job(job['job_id'])['status']=='verifying'
    # No background work was launched in this reservation test. Cancelling
    # demonstrates that a 100% upload is still an active verification phase.
    assert sync.bc_admin_cancel_active('Reservation test complete')['status']=='failed'


def test_unchanged_files_are_reused_and_old_data_is_cleaned_up(env):
    def run(sequence, rows):
        job = upload([export_file('gl_entries', [gl_row(1, '0.1', '2026-09')], '2026-09', {'Amount': '0.1'}),
                      export_file('gl_entries', rows, '2026-10', {'Amount': str(sum(Decimal(r['Amount']) for r in rows))})], sequence)
        assert finish(job)['status'] == 'completed'
        return job
    first = run(1, [gl_row(2, '0.2')])
    parts1 = {p['period_start']: p['partition_id'] for p in sync._job(first['job_id'])['report_index']}
    second = run(2, [gl_row(2, '0.2')])
    parts2 = {p['period_start']: p['partition_id'] for p in sync._job(second['job_id'])['report_index']}
    assert parts2 == parts1  # nothing changed, nothing reloaded
    assert len(app_tables.bc_finance_rows.search()) == 2
    third = run(3, [gl_row(2, '0.2'), gl_row(3, '0.3')])
    parts3 = {p['period_start']: p['partition_id'] for p in sync._job(third['job_id'])['report_index']}
    assert parts3['2026-09-01'] == parts1['2026-09-01'] and parts3['2026-10-01'] != parts1['2026-10-01']
    assert len(app_tables.bc_finance_rows.search()) == 4  # previous snapshot still kept for rollback
    fourth = run(4, [gl_row(2, '0.2'), gl_row(3, '0.3')])
    assert len(app_tables.bc_finance_rows.search()) == 3  # first-snapshot October partition is gone
    assert len(app_tables.bc_sync_chunks.search()) == 0
    assert {r['job_id'] for r in app_tables.bc_sync_files.search()} == {third['job_id'], fourth['job_id']}
    with pytest.raises(ValueError):
        reports.snapshot(first['job_id'])




COMPANY = 'COMPANY A'


def record(dataset, **fields):
    return dict(fields, _bc_source=sync.SOURCE_ID, _bc_company=COMPANY, _bc_dataset=dataset)


def account(no, name, flag, category, sub):
    return record('gl_accounts', No=no, Name=name, Income_Balance=flag, Account_Category=category, Account_Subcategory_Descript=sub, Account_Type='Posting')


def posting(number, txn, month, account_no, amount, src_type='', src_no=''):
    return record('gl_entries', Entry_No=number, GL_Account_No=account_no, Posting_Date=month + '-15T00:00:00', Posting_Date_Calendar=month + '-15',
                  Posting_Date_Is_Closing=False, Amount=amount, Debit_Amount=amount if not amount.startswith('-') else '0', Credit_Amount='0',
                  Document_No='D%d' % txn, Description='test', Source_Type=src_type, Source_No=src_no, Transaction_No=txn)


def publish_ledger(entries_by_month, sequence=1):
    accounts = [account('0-100100', 'Bank SLE', 'Balance Sheet', 'Assets', 'Cash'), account('0-300000', 'Accumulated surplus', 'Balance Sheet', 'Equity', 'Equity'),
                account('F-400100', 'Marine dues', 'Income Statement', 'Income', 'Marine'), account('F-600100', 'Salaries', 'Income Statement', 'Expense', 'Staff')]
    files = [export_file('gl_accounts', accounts, keys=['No'])]
    for month, rows in entries_by_month.items():
        files.append(export_file('gl_entries', rows, month))
    job = upload(files, sequence)
    assert finish(job)['status'] == 'completed'
    return job


def sample_months():
    return {'2026-09': [posting(1, 1, '2026-09', '0-100100', '1000'), posting(2, 1, '2026-09', 'F-400100', '-1000', 'Customer', 'C1'),
                        posting(3, 2, '2026-09', 'F-600100', '300'), posting(4, 2, '2026-09', '0-100100', '-300')],
            '2026-10': [posting(5, 3, '2026-10', '0-100100', '2000'), posting(6, 3, '2026-10', 'F-400100', '-2000', 'Customer', 'C1'),
                        posting(7, 4, '2026-10', 'F-600100', '500'), posting(8, 4, '2026-10', '0-100100', '-500')]}


def test_reports_end_to_end_with_downloads_and_mappings(env):
    publish_ledger(sample_months())
    context = fin.fin_context()
    assert context['state'] == 'ready' and (context['year'], context['month']) == (2026, 10)
    assert context['complete_month'] == 'Oct 2026'
    rows = fin.fin_mapping_prefill(COMPANY, 'stream')
    assert [r['label'] for r in rows if r['account'] == '400100'] == ['Marine charges']
    assert [r['confirmed'] for r in rows if r['account'] == '400100'] == [False]
    fin.fin_mapping_save(COMPANY, 'stream', [{'account': '400100', 'label': 'Marine charges'}])
    assert app_tables.bc_account_map.get(group='stream', account_no='400100')['confirmed'] is True
    keys = [key for key, _, _ in model.REPORTS] + ['exco']
    for key in keys:
        result = fin.fin_report(key)
        assert result['state'] == 'ready' and result['blocks'], key
    job, company = fin._job()
    ledger, data, maps, unconfirmed = fin._data(job, company)
    statement = model.income_statement(data, 2026, 10).tables[0]
    by_label = {row['label']: row['cells'] for row in statement.rows}
    assert by_label['Marine']['ytd'] == 3000 and by_label['Total expenditure']['ytd'] == 800
    assert by_label['Surplus / (deficit)']['ytd'] == 2200
    sheet = model.balance_sheet(data, 2026, 10).tables[0]
    assert abs({row['label']: row['cells']['cur'] for row in sheet.rows}['Difference (assets less liabilities and equity; should be zero)']) < 0.001
    checks = fin.fin_checks()
    assert len(app_tables.bc_ledger_cache.search()) == 1  # built by the publishing task
    names = {item['check'] for item in checks['items']}
    assert 'Ledger balances overall' in names and 'Ledger does not balance overall' not in names
    workbook = fin.fin_download('xlsx')
    assert workbook.name == 'SLPHA_Finance_Reports_2026-10.xlsx' and workbook.length > 5000
    assert fin.fin_download('xlsx', report='income_statement').length > 5000
    deck = fin.fin_download('pptx')
    assert deck.name.endswith('.pptx') and deck.length > 20000


def test_unbalanced_ledger_is_reported(env):
    months = sample_months()
    months['2026-10'].append(posting(9, 5, '2026-10', 'F-600100', '50'))
    publish_ledger(months)
    checks = fin.fin_checks()
    assert checks['summary']['high'] >= 1
    assert {'Ledger does not balance overall', 'Transactions that do not balance'} <= {item['check'] for item in checks['items']}


def test_reporting_requires_a_signed_in_finance_user(env):
    anvil.users.logout()
    for call in (fin.fin_context, lambda: fin.fin_report('exco'), fin.fin_checks, lambda: fin.fin_download('xlsx'), lambda: fin.fin_mapping_rows(COMPANY, 'stream')):
        with pytest.raises(anvil.server.PermissionDenied):
            call()


def test_mapping_page_works_without_prepared_cache_and_for_every_group(env):
    publish_ledger(sample_months())
    app_tables.bc_ledger_cache.delete_all_rows()  # a snapshot published before the cache existed
    fin._ledgers.clear()
    assert fin.fin_mapping_groups()
    for group in model.GROUPS:
        rows = fin.fin_mapping_rows(COMPANY, group)
        assert isinstance(rows, list)
        fin.fin_mapping_prefill(COMPANY, group)
        fin.fin_mapping_save(COMPANY, group, [{'account': r['account'], 'label': r['label']} for r in rows])
    assert len(app_tables.bc_ledger_cache.search()) == 1


def wire_safe(value, path='result'):
    """Only types Anvil can send to the browser."""
    if isinstance(value, dict):
        for key, item in value.items():
            assert isinstance(key, str), '%s has a non-text key %r' % (path, key)
            wire_safe(item, '%s.%s' % (path, key))
    elif isinstance(value, list):
        for i, item in enumerate(value):
            wire_safe(item, '%s[%d]' % (path, i))
    else:
        assert value is None or type(value) in (str, int, float, bool, dt.datetime), '%s is %s' % (path, type(value))
        assert not (isinstance(value, float) and value != value), '%s is NaN' % path


def test_every_page_returns_browser_safe_data_from_odata_style_records(env):
    accounts = [account('0-100100', 'Bank SLE', 'Balance_Sheet', 'Assets', 'Cash'), account('0-300000', 'Accumulated surplus', 'Balance_Sheet', 'Equity', 'Equity'),
                account('F-400100', 'Marine dues', 'Income_Statement', 'Income', 'Marine'), account('F-600100', 'Salaries', 'Income_Statement', 'Expense', 'Staff'),
                account('F-700100', 'Cargo costs', 'Income_Statement', 'Cost_of_Goods_Sold', 'Cargo')]
    rows = sample_months()
    rows['2026-10'].append(posting(9, 6, '2026-10', 'F-700100', '40'))
    rows['2026-10'].append(posting(10, 6, '2026-10', '0-100100', '-40'))
    files = [export_file('gl_accounts', accounts, keys=['No'])] + [export_file('gl_entries', r, m) for m, r in rows.items()]
    job = upload(files, 1)
    assert finish(job)['status'] == 'completed'
    context = fin.fin_context()
    assert context['state'] == 'ready'
    wire_safe(context)
    for key in [k for k, _, _ in model.REPORTS] + ['exco']:
        result = fin.fin_report(key, context['company'], context['year'], context['month'])
        wire_safe(result)
        assert result['state'] == 'ready' and result['blocks']
    wire_safe(fin.fin_checks())
    wire_safe(fin.fin_mapping_groups())
    for group in model.GROUPS:
        wire_safe(fin.fin_mapping_rows(COMPANY, group))
    income = fin.fin_report('income_statement')['blocks'][0]['data'][0]['cells']['values']
    assert any('Cost of Goods Sold' in cell for cell in income[0])


class FakeStream:
    def __init__(self, record, reply, stop_reason='end_turn'):
        self.record, self.reply, self.stop_reason = record, reply, stop_reason

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False

    @property
    def text_stream(self):
        yield from self.reply

    def get_final_message(self):
        return SimpleNamespace(stop_reason=self.stop_reason, usage=SimpleNamespace(input_tokens=11, output_tokens=7))


def fake_client(record, reply=('Revenue ', 'grew.'), stop_reason='end_turn'):
    def stream(**kwargs):
        record.update(kwargs)
        return FakeStream(record, reply, stop_reason)
    return SimpleNamespace(messages=SimpleNamespace(stream=stream))


def run_analysis(monkeypatch, preset='summary', question='', history=None, **fake):
    record, state = {}, {}
    monkeypatch.setattr(ai, 'make_client', lambda: fake_client(record, **fake))
    ai.run_analysis(state, 'finance@example.test', COMPANY, None, None, preset, question, history or [])
    return record, state


def test_ai_analysis_sends_the_selected_figures_and_returns_the_answer(env, monkeypatch):
    publish_ledger(sample_months())
    record, state = run_analysis(monkeypatch, 'custom', 'Why did income rise?', [{'role': 'user', 'content': 'earlier'}, {'role': 'assistant', 'content': 'answer'}])
    assert (state['finished'], state['text'], state['error'], state['usage']) == (True, 'Revenue grew.', None, {'input': 11, 'output': 7})
    assert record['model'] == 'claude-opus-5-5' and record['thinking'] == {'type': 'adaptive'}
    data_block, question_block = record['messages'][-1]['content']
    assert 'Marine' in data_block['text'] and 'Income statement' in data_block['text'] and 'Data exceptions' in data_block['text']
    assert question_block['text'] == 'Why did income rise?'
    assert record['messages'][0] == {'role': 'user', 'content': 'earlier'}
    assert 'Never estimate' in record['system']


def test_ai_analysis_failures_are_reported_plainly(env, monkeypatch):
    publish_ledger(sample_months())
    _, state = run_analysis(monkeypatch, stop_reason='refusal')
    assert state['finished'] and 'declined' in state['error']
    _, state = run_analysis(monkeypatch, stop_reason='max_tokens')
    assert 'cut off' in state['text']
    monkeypatch.setattr(ai, 'api_key', lambda: None)
    assert ai.fin_ai_start('summary')['state'] == 'setup_required'
    monkeypatch.setattr(ai, 'api_key', lambda: 'test-key')
    for bad in (lambda: ai.fin_ai_start('nonsense'), lambda: ai.fin_ai_start('custom', ''), lambda: ai.fin_ai_start('summary', 'x' * 3000),
                lambda: ai.fin_ai_start('summary', '', COMPANY, None, None, [{'role': 'system', 'content': 'x'}])):
        with pytest.raises(ValueError):
            bad()


def test_ai_analysis_belongs_to_the_user_who_started_it(env, monkeypatch):
    class Task:
        def __init__(self, state, completed=True):
            self.state, self.completed = state, completed

        def get_state(self):
            return self.state

        def is_completed(self):
            return self.completed

    mine = {'owner': 'finance@example.test', 'text': 'secret figures', 'error': None, 'usage': None, 'finished': True}
    monkeypatch.setattr(anvil.server, 'get_background_task', lambda task_id: Task(mine))
    assert ai.fin_ai_poll('t')['text'] == 'secret figures'
    mine['owner'] = 'someone.else@example.test'
    with pytest.raises(anvil.server.PermissionDenied):
        ai.fin_ai_poll('t')
    monkeypatch.setattr(anvil.server, 'get_background_task', lambda task_id: Task({}, completed=False))
    assert ai.fin_ai_poll('t') == {'done': False, 'text': '', 'error': None, 'usage': None}
    monkeypatch.setattr(anvil.server, 'get_background_task', lambda task_id: Task({'owner': 'finance@example.test', 'text': 'partial'}, completed=True))
    assert 'could not be completed' in ai.fin_ai_poll('t')['error']
    anvil.users.logout()
    with pytest.raises(anvil.server.PermissionDenied):
        ai.fin_ai_start('summary')

