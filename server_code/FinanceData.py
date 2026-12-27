import anvil.google.auth, anvil.google.drive, anvil.google.mail
from anvil.google.drive import app_files
"""Browser-callable finance reporting built on the published, reconciled snapshot.

Reads the ledger once per snapshot (cached), applies the account mappings, and returns Plotly-ready
blocks for the screen or Excel/PowerPoint files for download. All calculations live in FinanceModel.
"""
import gzip
import json

import anvil
import anvil.server
import anvil.tables
from anvil.tables import app_tables
from anvil.tables import query as q

from . import bc_cloud_sync as sync
from . import FinanceExport as X
from . import FinanceModel as M
from . import FinanceReports as reports

DATASETS = ('gl_accounts', 'gl_entries', 'gl_budget_entries', 'customers', 'vendors', 'bank_accounts', 'bank_ledger_entries',
            'customer_ledger_entries', 'vendor_ledger_entries', 'fixed_assets', 'fa_ledger_entries', 'currency_exchange_rates')
REPORT_KEYS = [key for key, _, _ in M.REPORTS]
_ledgers = {}   # (job_id, company) -> Ledger; only the newest snapshot is kept
_datas = {}     # (job_id, company, mapping signature) -> Data


def _rows(job, company, dataset):
    for part in reports.partitions(job, company, dataset):
        if part['rows']:
            for row in app_tables.bc_finance_rows.search(q.fetch_only('payload'), partition_id=part['partition_id']):
                yield row['payload']


def _build(job, company):
    present = {name: _rows(job, company, name) for name in DATASETS if any(p['rows'] for p in reports.partitions(job, company, name))}
    return M.build_ledger(present, reports.completion_date(job))


def build_cache(job_id):
    """Read the ledger once per published snapshot and keep its compact form in bc_ledger_cache.

    Called from the verification background task after publication, so web requests never
    have to scan thousands of staged rows within the server call time limit.
    """
    if _missing_tables():
        return  # fin_context tells the user to apply the pending Data Table changes
    job = sync._job(job_id)
    for company in sorted({part['company'] for part in reports.partitions(job)}):
        content = gzip.compress(json.dumps(M.ledger_to_json(_build(job, company))).encode())
        row = app_tables.bc_ledger_cache.get(job_id=job_id, company=company)
        media = anvil.BlobMedia('application/gzip', content, name='ledger.json.gz')
        if row is None:
            app_tables.bc_ledger_cache.add_row(job_id=job_id, company=company, data=media)
        else:
            row['data'] = media
    app_tables.bc_ledger_cache.search(job_id=q.none_of(job_id)).delete_all_rows()


def _load(job, company):
    key = (job['job_id'], company)
    if key not in _ledgers:
        _ledgers.clear()
        _datas.clear()
        cached = app_tables.bc_ledger_cache.get(job_id=job['job_id'], company=company)
        if cached is None:
            build_cache(job['job_id'])
            cached = app_tables.bc_ledger_cache.get(job_id=job['job_id'], company=company)
        if cached is None:
            raise RuntimeError('The reporting ledger could not be prepared for this snapshot.')
        _ledgers[key] = M.ledger_from_json(json.loads(gzip.decompress(cached['data'].get_bytes())))
    return _ledgers[key]


def read_maps():
    """(maps, unconfirmed count) from the mapping table."""
    maps = {g: {} for g in M.GROUPS}
    unconfirmed = 0
    for row in app_tables.bc_account_map.search():
        if row['group'] in maps and row['label']:
            maps[row['group']][row['account_no']] = row['label']
            unconfirmed += 0 if row['confirmed'] else 1
    return maps, unconfirmed


def _data(job, company):
    ledger = _load(job, company)
    maps, unconfirmed = read_maps()
    signature = (job['job_id'], company, repr(sorted((g, sorted(v.items())) for g, v in maps.items())))
    if signature not in _datas:
        _datas.clear()
        _datas[signature] = M.Data(ledger, maps)
    return ledger, _datas[signature], maps, unconfirmed


def _job(company=None):
    job = reports.snapshot()
    if job is None:
        return None, None
    companies = sorted({part['company'] for part in reports.partitions(job)})
    if not companies:
        return None, None
    return job, company if company in companies else companies[0]


def _period(ledger, year, month):
    periods = sorted({p for (p, a, c) in ledger.agg if c == 0})
    if not periods:
        return None
    default = M.latest_complete_month(ledger) or periods[-1]
    if type(year) is int and type(month) is int and 2000 <= year <= 2100 and 1 <= month <= 12 and year * 100 + month in periods:
        return year, month
    return default // 100, default % 100


NEW_TABLES = ('bc_account_map', 'bc_ledger_cache')


def _guard():
    sync._require_user()


def _missing_tables():
    return [name for name in NEW_TABLES if getattr(app_tables, name, None) is None]


NOT_CONNECTED = {'state': 'not_connected', 'message': 'No reconciled finance data has been published yet. Initialize sync and request a refresh.'}


@anvil.server.callable(require_user=True)
def fin_context(company=None) -> dict:
    """Companies, loaded periods, default reporting month and snapshot details for the filters."""
    _guard()
    missing = _missing_tables()
    if missing:
        return {'state': 'setup_required', 'message': 'Data Tables %s do not exist in this database yet. In the Anvil editor open Data Tables and apply the pending changes from anvil.yaml, then reload.' % ', '.join(missing)}
    job, company = _job(company)
    if job is None:
        return NOT_CONNECTED
    ledger = _load(job, company)
    periods = sorted({p for (p, a, c) in ledger.agg if c == 0})
    if not periods:
        return {'state': 'not_connected', 'message': 'The published snapshot has no general ledger entries for %s.' % company}
    year, month = _period(ledger, None, None)
    return {'state': 'ready', 'company': company, 'companies': sorted({part['company'] for part in reports.partitions(job)}),
            'years': sorted({p // 100 for p in periods}, reverse=True), 'periods': periods, 'year': year, 'month': month,
            'snapshot': job['job_id'], 'cutoff': job['manifest']['completed_utc'], 'uploaded_at': job['finished_at'],
            'complete_month': M.label_of(M.latest_complete_month(ledger)) if M.latest_complete_month(ledger) else None}


def _result(job, ledger, y, m, **extra):
    return {'state': 'ready', 'title': extra.pop('title', ''), 'period': M.label_of(y * 100 + m), 'snapshot': job['job_id'], **extra}


@anvil.server.callable(require_user=True)
def fin_report(key, company=None, year=None, month=None) -> dict:
    """One director report (or the EXCO summary with key 'exco') as Plotly blocks."""
    _guard()
    if key not in REPORT_KEYS + ['exco']:
        raise ValueError('Unknown report.')
    job, company = _job(company)
    if job is None:
        return NOT_CONNECTED
    ledger, data, maps, unconfirmed = _data(job, company)
    period = _period(ledger, year, month)
    if period is None:
        return NOT_CONNECTED
    y, m = period
    exc = M.exceptions(ledger, maps, y, m, unconfirmed)
    if key == 'exco':
        exco = M.exco_summary(data, y, m)
        revenue, expenditure = M.revenue_analysis(data, y, m), M.expenditure_analysis(data, y, m)
        points = M.commentary(data, y, m, exc)
        blocks = [X.table_block(exco.plain())] + [X.chart_figure(c) for c in M.exco_charts(data, y, m, revenue, expenditure)]
        return _result(job, ledger, y, m, title='EXCO financial summary', blocks=blocks, points=[{'tag': t, 'text': x} for t, x in points],
                       notes=[e['check'] + ': ' + e['detail'] for e in exc if e['severity'] == 'high'][:3])
    func = {k: f for k, _, f in M.REPORTS}[key]
    report = func(data, y, m)
    return _result(job, ledger, y, m, title=report.title, blocks=X.blocks_for(report), notes=report.notes, points=[])


@anvil.server.callable(require_user=True)
def fin_checks(company=None, year=None, month=None) -> dict:
    """Data exceptions list with samples."""
    _guard()
    job, company = _job(company)
    if job is None:
        return NOT_CONNECTED
    ledger, data, maps, unconfirmed = _data(job, company)
    period = _period(ledger, year, month)
    if period is None:
        return NOT_CONNECTED
    y, m = period
    items = M.exceptions(ledger, maps, y, m, unconfirmed)
    order = {'high': 0, 'medium': 1, 'info': 2, 'ok': 3}
    items.sort(key=lambda e: order[e['severity']])
    summary = {'high': 0, 'medium': 0, 'info': 0, 'ok': 0}
    for e in items:
        summary[e['severity']] += 1
    return _result(job, ledger, y, m, title='Data checks', summary=summary,
                   items=[{'severity': e['severity'], 'check': e['check'], 'detail': e['detail'], 'count': e['count'],
                           'samples': ['%s: %s' % (label, '{:,.0f}'.format(value)) for label, value in e['rows'][:10]]} for e in items])


# ------------------------------------------------------------------------------------ mappings

def _group(group):
    if group not in M.GROUPS:
        raise ValueError('Unknown mapping group.')
    return M.GROUPS[group]


@anvil.server.callable(require_user=True)
def fin_mapping_groups() -> list:
    sync._require_user(start=True)
    return [{'key': k, 'title': v[0], 'labels': v[2]} for k, v in M.GROUPS.items()]


def _mapping_rows(company, group):
    title, stmt, labels = _group(group)
    job, company = _job(company)
    if job is None:
        return []
    ledger = _load(job, company)
    current = {row['account_no']: row for row in app_tables.bc_account_map.search(group=group)}
    seen, rows = set(), []
    for account in sorted(ledger.accounts.values(), key=lambda a: (a.natural, a.no)):
        if account.natural in seen or not M.eligible(group, account):
            continue
        seen.add(account.natural)
        saved = current.get(account.natural)
        suggestion = M.suggest(group, account)
        rows.append({'account': account.natural, 'name': account.name, 'options': [''] + list(labels), 'label': saved['label'] if saved else '',
                     'confirmed': bool(saved and saved['confirmed']), 'suggestion': suggestion or ''})
    return rows


@anvil.server.callable(require_user=True)
def fin_mapping_rows(company, group) -> list:
    sync._require_user(start=True)
    return _mapping_rows(company, group)


@anvil.server.callable(require_user=True)
def fin_mapping_save(company, group, changes) -> list:
    """changes: [{'account': natural, 'label': label or ''}]. Saved mappings are confirmed."""
    sync._require_user(start=True)
    title, stmt, labels = _group(group)
    current = {row['account_no']: row for row in app_tables.bc_account_map.search(group=group)}
    for change in changes:
        account, label = change['account'], change['label'] or ''
        if label and label not in labels:
            raise ValueError('Label is not allowed for this group.')
        row = current.get(account)
        if not label:
            if row is not None:
                row.delete()
        elif row is None:
            app_tables.bc_account_map.add_row(group=group, account_no=account, label=label, confirmed=True)
        else:
            row.update(label=label, confirmed=True)
    return _mapping_rows(company, group)


@anvil.server.callable(require_user=True)
def fin_mapping_prefill(company, group) -> list:
    """Write name-based suggestions for unmapped accounts. They stay unconfirmed until saved."""
    sync._require_user(start=True)
    _group(group)
    for row in _mapping_rows(company, group):
        if not row['label'] and row['suggestion']:
            app_tables.bc_account_map.add_row(group=group, account_no=row['account'], label=row['suggestion'], confirmed=False)
    return _mapping_rows(company, group)


# ------------------------------------------------------------------------------------ downloads

@anvil.server.callable(require_user=True)
def fin_download(kind, company=None, year=None, month=None, report=None) -> anvil.BlobMedia:
    """Excel workbook (all reports, or one report with `report`) or the EXCO slide deck."""
    _guard()
    if kind not in ('xlsx', 'pptx') or (report is not None and report not in REPORT_KEYS + ['exco']):
        raise ValueError('Unknown download.')
    job, company = _job(company)
    if job is None:
        raise ValueError(NOT_CONNECTED['message'])
    ledger, data, maps, unconfirmed = _data(job, company)
    y, m = _period(ledger, year, month)
    exc = M.exceptions(ledger, maps, y, m, unconfirmed)
    snapshot_text = 'Snapshot %s · export completed %s · %s' % (job['job_id'], job['manifest']['completed_utc'], company)
    exco = M.exco_summary(data, y, m)
    points = M.commentary(data, y, m, exc)
    stamp = '%d-%02d' % (y, m)
    if kind == 'xlsx':
        results = [f(data, y, m) for _, _, f in M.REPORTS]
        content = X.build_workbook(results, exco, points, exc, data, y, m, snapshot_text, M.assumptions(unconfirmed), only=report)
        return anvil.BlobMedia('application/vnd.openxmlformats-officedocument.spreadsheetml.sheet', content, name='SLPHA_Finance_Reports_%s.xlsx' % stamp)
    revenue, expenditure = M.revenue_analysis(data, y, m), M.expenditure_analysis(data, y, m)
    content = X.build_deck(exco, M.exco_charts(data, y, m, revenue, expenditure), points, exc, y, m, snapshot_text)
    return anvil.BlobMedia('application/vnd.openxmlformats-officedocument.presentationml.presentation', content, name='SLPHA_EXCO_Pack_%s.pptx' % stamp)
