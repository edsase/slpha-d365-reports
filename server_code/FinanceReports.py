"""Source-backed reporting over a pinned, reconciled immutable snapshot.

Account movements are complete for the loaded ranges. Opening balances, P&L
classification and historical ageing require additional approved accounting inputs.
"""
from decimal import Decimal, localcontext
import anvil.tables
from anvil.tables import app_tables
from . import bc_cloud_sync as sync
from .FinanceIngestion import exact

MAX_REPORT_ROWS = 100000


class SnapshotRetired(ValueError):
    """The pinned snapshot's rows were purged after newer refreshes."""


def partitions(job, company=None, dataset=None):
    return [part for part in job['report_index'] or []
            if (company is None or part['company'] == company) and (dataset is None or part['dataset'] == dataset)]


def payloads(parts):
    count = 0
    for part in parts:
        for row in app_tables.bc_finance_rows.search(partition_id=part['partition_id']):
            count += 1
            if count > MAX_REPORT_ROWS:
                raise ValueError('Report scope exceeds the interactive limit. Select a narrower range.')
            yield row['payload']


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


def metadata(job):
    companies = sorted({part['company'] for part in partitions(job)})
    periods, currencies, fiscal = set(), set(), []
    for company in companies:
        for row in payloads(partitions(job, company, 'general_ledger_setup')):
            if row.get('LCY_Code'):
                currencies.add(row['LCY_Code'])
        for row in payloads(partitions(job, company, 'accounting_periods')):
            date = row.get('Starting_Date', '')[:10]
            if date:
                fiscal.append({'company': company, 'starting_date': date, 'name': row.get('Name') or date})
    periods = sorted({part['period_start'][:7] for part in partitions(job, dataset='gl_entries') if part.get('period_start')}, reverse=True)
    return {'state': 'ready', 'companies': [{'id': c, 'name': c} for c in companies],
            'periods': [{'id': p, 'name': p + ' · loaded month'} for p in periods],
            'currencies': [{'id': c, 'name': c} for c in sorted(currencies)], 'fiscal_periods': fiscal,
            'snapshot': job['job_id'], 'cutoff': job['manifest']['completed_utc'], 'uploaded_at': job['finished_at'],
            'message': 'Reconciled snapshot. Loaded months exclude BC closing-date entries in movement views. Opening balances are unavailable.'}


def context(job, company, period):
    return {'company': company, 'period': period, 'snapshot': job['job_id'], 'cutoff': job['manifest']['completed_utc'],
            'uploaded_at': job['finished_at'], 'opening_balances_supplied': job['manifest'].get('opening_balances_supplied', False)}


def movement_rows(job, filters):
    company, period = filters.get('company'), filters.get('period')
    scope = partitions(job, company, 'gl_entries')
    scope = [part for part in scope if part.get('period_start', '')[:7] == period]
    if not scope:
        return [], None, None
    accounts = {row['No']: row.get('Name', row['No']) for row in payloads(partitions(job, company, 'gl_accounts'))}
    grouped, transactions = {}, []
    for row in payloads(scope):
        if row.get('Posting_Date_Is_Closing'):
            continue
        if filters.get('department') and row.get('Global_Dimension_1_Code') != filters['department']:
            continue
        if filters.get('project') and row.get('Global_Dimension_2_Code') != filters['project']:
            continue
        account = row['GL_Account_No']
        if filters.get('account') and account != filters['account']:
            continue
        debit, credit, amount = (exact(row[field]) for field in ('Debit_Amount', 'Credit_Amount', 'Amount'))
        values = grouped.setdefault(account, [Decimal(0), Decimal(0), Decimal(0)])
        values[0] += debit
        values[1] += credit
        values[2] += amount
        transactions.append({'id': str(row['Entry_No']), 'name': '{} · {} · {}'.format(row['Entry_No'], row.get('Document_No', ''), row.get('Description', '')),
                             'actual': str(debit), 'comparison': str(credit), 'variance': str(amount), 'date': row['Posting_Date_Calendar'], 'drillable': False})
    rows = [{'id': key, 'name': key + ' · ' + accounts.get(key, ''), 'actual': str(value[0]), 'comparison': str(value[1]), 'variance': str(value[2]), 'drillable': True} for key, value in grouped.items()]
    return transactions if filters.get('account') else rows, grouped, transactions


def serve(action, filters, page=0, search='', sort='name', **unused):
    sync._require_user()
    try:
        job = snapshot(filters.get('snapshot'))
    except SnapshotRetired:
        # A page left open across refreshes pins a purged snapshot. Serve the latest one;
        # the response carries its id, which the workspace adopts.
        job = snapshot()
    if job is None:
        return {'state': 'not_connected', 'message': 'No reconciled finance data has been published yet. Initialize sync and request a refresh.'}
    if action == 'metadata':
        return metadata(job)
    if action not in ('dashboard', 'report', 'drilldown'):
        return {'state': 'not_connected', 'message': 'This service is awaiting an authorized backend integration.'}
    company, period = filters.get('company'), filters.get('period')
    companies = {part['company'] for part in partitions(job)}
    if company not in companies or not isinstance(period, str):
        return {'state': 'validation_failed', 'message': 'Select a company and loaded reporting month.'}
    setup = list(payloads(partitions(job, company, 'general_ledger_setup')))
    currency = next((row.get('LCY_Code') for row in setup if row.get('LCY_Code')), None)
    if filters.get('currency') and filters['currency'] != currency:
        return {'state': 'validation_failed', 'message': 'Select the company’s local reporting currency. Currency conversion is unavailable.'}
    if not currency:
        return {'state': 'validation_failed', 'message': 'The company’s local currency is missing from general ledger setup.'}
    result_context = context(job, company, period)
    result_context['currency'] = currency
    if action in ('report', 'drilldown') and filters.get('report') != 'movements':
        return {'state': 'insufficient_history', 'message': 'Use General ledger movements for reconciled loaded data. This report requires approved account mappings, opening balances or historical detail.', **result_context}
    with localcontext() as decimal_context:
        decimal_context.prec = 100
        rows, grouped, transactions = movement_rows(job, filters)
        if grouped is None:
            return {'state': 'insufficient_history', 'message': 'This month has no loaded general ledger partition.', **result_context}
        if action == 'dashboard':
            debit = sum((value[0] for value in grouped.values()), Decimal(0))
            credit = sum((value[1] for value in grouped.values()), Decimal(0))
            return {'state': 'ready', **result_context,
                    'metrics': [{'name': 'Posted debit movements', 'value': str(debit), 'detail': currency + ' · loaded month'},
                                {'name': 'Posted credit movements', 'value': str(credit), 'detail': currency + ' · loaded month'},
                                {'name': 'Reconciled GL entries', 'value': str(len(transactions)), 'detail': 'Closing-date entries excluded'}],
                    'charts': {'trend': [{'type': 'bar', 'x': ['Debits', 'Credits'], 'y': [float(debit), float(credit)], 'marker': {'color': ['#267d87', '#173e55']}}]},
                    'commentary': 'Observed posted movements for the loaded month. Account classification and complete historical balances are required for revenue, profit and ageing. Read-committed exports have no cross-query snapshot.',
                    'message': 'Reconciled source data. Snapshot {} · {} · {} · {}. Financial cutoff {}. No opening balances are supplied.'.format(job['job_id'], company, period, currency, result_context['cutoff'])}
        needle = search.casefold()
        rows = [row for row in rows if needle in row['name'].casefold()]
        rows.sort(key=(lambda row: Decimal(row['variance'])) if sort == 'amount_desc' else (lambda row: row['name']), reverse=sort == 'amount_desc')
        start = page * 25
        return {'state': 'ready', **result_context, 'rows': rows[start:start + 25], 'has_more': len(rows) > start + 25,
                'message': '{} · {} · {} · Snapshot {} · Debit, credit and net movements. Closing entries excluded. Department/project filters use global dimensions 1/2.'.format(company, period, currency, job['job_id'])}
