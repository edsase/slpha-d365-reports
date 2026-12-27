"""AI reports from the Excel uplink data: the last-three-months filter and what is sent to Claude."""
import datetime as dt
from types import SimpleNamespace

import anvil.server
import anvil.users
import pytest
from anvil.tables import app_tables
from SLPHA___D365___Reports import FinanceAI as ai, PowerBIData as pbd

TODAY = dt.date(2026, 12, 15)

INCOME = """Posting Date,Department,Account,Amount
2026-08-31,Marine,Pilotage,"9,999"
2026-09-30,Marine,Pilotage,8888
2026-10-01,Marine,Pilotage,"1,000"
2026-10-20,Estates,Rent,250.50
2026-11-15,Marine,Pilotage,(300)
2026-12-10,Marine,Pilotage,700
bad-date,Marine,Pilotage,5
"""
BUDGET = "Year,Month,Dept,Budget\n2026,July,Marine,1\n2026,10,Marine,2\n2026,November,Marine,3\n2026,12,Marine,4\n"
ACCOUNTS = "Account No.,Name\n1001,Pilotage\n1002,Rent\n"


def files():
    return {'income.csv': pbd.parse_csv(INCOME), 'budget.csv': pbd.parse_csv(BUDGET), 'accounts.csv': pbd.parse_csv(ACCOUNTS)}


def test_only_the_last_three_calendar_months_are_kept():
    prep = pbd.prepare(files(), TODAY)
    assert (prep['start'], prep['end'], prep['latest']) == (dt.date(2026, 10, 1), dt.date(2026, 12, 31), dt.date(2026, 12, 10))
    by_name = {t['name']: t for t in prep['tables']}
    assert [r['Amount'] for r in by_name['income.csv']['rows']] == ['1,000', '250.50', '(300)', '700']
    assert by_name['income.csv']['undated'] == 1
    assert [r['Budget'] for r in by_name['budget.csv']['rows']] == ['2', '3', '4']       # Year + Month columns
    assert len(by_name['accounts.csv']['rows']) == 2                                      # no date column: kept whole


def test_context_text_leaves_out_older_rows_and_says_what_was_filtered():
    text = pbd.context_text(pbd.prepare(files(), TODAY))
    assert '2026-10-01 to 2026-12-31' in text and '4 of 7 rows fall in the window' in text
    assert '9,999' not in text and '8888' not in text and 'bad-date' not in text
    assert '1,000' in text and 'Pilotage' in text


def test_row_audit_timestamps_are_not_business_dates():
    lookup = pbd.parse_csv('Code,Name,SystemCreatedAt,SystemModifiedAt\n1,Marine,2024-08-19 11:59:03,2024-08-19 11:59:03\n')
    sales = pbd.parse_csv('Entry,Posting_Date,Amount,SystemCreatedAt\n1,2026-11-02,5,2024-01-01 00:00:00\n')
    prep = pbd.prepare({'dims': lookup, 'sales': sales}, TODAY)
    assert (prep['start'], prep['end']) == (dt.date(2026, 9, 1), dt.date(2026, 11, 30))
    by_name = {t['name']: t for t in prep['tables']}
    assert by_name['dims']['spec'] is None and len(by_name['dims']['rows']) == 1      # lookup kept whole
    assert by_name['sales']['spec']['column'] == 'Posting_Date'


def test_future_dated_rows_do_not_move_the_window():
    data = {'t.csv': pbd.parse_csv('Date,Amount\n2026-11-02,5\n2027-03-01,7\n')}
    prep = pbd.prepare(data, TODAY)
    assert (prep['start'], prep['end']) == (dt.date(2026, 9, 1), dt.date(2026, 11, 30))
    assert [r['Amount'] for r in prep['tables'][0]['rows']] == ['5']


def test_date_formats_and_numbers():
    assert pbd.parse_date('15/10/2026') == dt.date(2026, 10, 15)
    assert pbd.parse_date('10/15/2026', dayfirst=False) == dt.date(2026, 10, 15)
    assert pbd.parse_date('10/15/2026') == dt.date(2026, 10, 15)       # 15 can only be the day
    assert pbd.parse_date('Oct 2026') == dt.date(2026, 10, 1)
    assert pbd.parse_date('15 October 2026') == dt.date(2026, 10, 15)
    assert pbd.parse_date('2026-10-15T08:30:00') == dt.date(2026, 10, 15)
    assert pbd.parse_date('2026-13-01') is None and pbd.parse_date('12345.67') is None and pbd.parse_date('') is None
    assert pbd.to_number('(1,250.50)') == -1250.5 and pbd.to_number('abc') is None and pbd.to_number('-') is None
    us = pbd.parse_csv('Date,V\n10/15/2026,1\n11/02/2026,2\n')            # m/d/yyyy column detected from the 15
    assert pbd.prepare({'us.csv': us}, TODAY)['tables'][0]['dates'][1] == dt.date(2026, 11, 2)


def test_large_tables_are_summarised_by_month_and_category_before_truncating():
    rows = ''.join('2026-%02d-%02d,%s,%d\n' % (m, d, dept, d) for m in (10, 11, 12) for d in range(1, 29) for dept in ('Marine', 'Estates'))
    prep = pbd.prepare({'big.csv': pbd.parse_csv('Date,Dept,Amount\n' + rows)}, TODAY)
    full = len(pbd.context_text(prep, budget=10**9))
    prep = pbd.prepare({'big.csv': pbd.parse_csv('Date,Dept,Amount\n' + rows)}, TODAY)
    text = pbd.context_text(prep, budget=full // 3)
    assert 'summarised by month and category' in text
    assert '2026-10,Marine,28,' in text and 'Sum of Amount' in text
    assert len(text) < full // 3


class FakeDevice:
    """Behaves like uplink/excel_uplink.py: a manifest and filtered, paged rows."""
    def __init__(self, sheets, token='secret-token', skipped=()):
        self.sheets, self.token, self.skipped, self.calls = sheets, token, list(skipped), []

    def __call__(self, name, token, *args):
        self.calls.append((name, args))
        if token != self.token:
            return {'ok': False, 'message': 'token does not match'}
        return getattr(self, name)(*args)

    def excel_uplink_manifest(self, not_after):
        tables = []
        for (file, sheet), (columns, rows, dates) in self.sheets.items():
            latest = {}
            for column, values in dates.items():
                known = [d for d in values if d <= dt.date.fromisoformat(not_after)]
                latest[column] = max(known or values).isoformat()
            tables.append({'file': file, 'sheet': sheet, 'columns': columns, 'rows': len(rows), 'date_columns': latest})
        return {'ok': True, 'tables': tables, 'skipped': self.skipped}

    def excel_uplink_rows(self, file, sheet, offset, limit, date_column, since):
        columns, rows, _ = self.sheets[(file, sheet)]
        if date_column:
            index = columns.index(date_column)
            rows = [r for r in rows if r[index] >= since]
        page = rows[offset:offset + limit]
        return {'ok': True, 'rows': page, 'next_offset': offset + len(page) if offset + len(page) < len(rows) else None}


def ledger_sheet(months=range(1, 13)):
    rows = [['2026-%02d-15' % m, 'Marine', str(m * 100)] for m in months]
    return (['Posting Date', 'Dept', 'Amount'], rows, {'Posting Date': [dt.date.fromisoformat(r[0]) for r in rows]})


def test_uplink_pull_sends_only_the_window_and_pages_the_rows(monkeypatch):
    monkeypatch.setattr(pbd, 'PAGE_ROWS', 2)
    lookup = (['Code', 'Name', 'SystemCreatedAt'], [['1', 'Marine', '2024-01-01 00:00:00']] * 3, {'SystemCreatedAt': [dt.date(2024, 1, 1)]})
    device = FakeDevice({('ledger.xlsx', 'Entries'): ledger_sheet(), ('dims.xlsx', 'Dims'): lookup})
    tables = pbd.read_uplink(token='secret-token', call=device, today=TODAY)
    entries = tables['ledger.xlsx / Entries']
    assert [r['Amount'] for r in entries['rows']] == ['1000', '1100', '1200']
    assert entries['total'] == 12 and len(tables['dims.xlsx / Dims']['rows']) == 3     # lookup kept whole, audit dates ignored
    row_calls = [c for c in device.calls if c[0] == 'excel_uplink_rows' and c[1][0] == 'ledger.xlsx']
    assert len(row_calls) == 2 and row_calls[0][1][4:] == ('Posting Date', '2026-10-01')   # paged by 2, filtered on the device
    prep = pbd.prepare(tables, TODAY)
    ledger = [t for t in prep['tables'] if t['name'].startswith('ledger')][0]
    assert (prep['start'], len(ledger['rows']), ledger['total']) == (dt.date(2026, 10, 1), 3, 12)
    assert '3 of 12 rows fall in the window' in pbd.context_text(prep)


def test_uplink_pull_failures_are_expected_failures():
    with pytest.raises(pbd.NoDataError, match='token does not match'):
        pbd.read_uplink(token='wrong', call=FakeDevice({}), today=TODAY)
    with pytest.raises(pbd.NoDataError, match='no Excel data.*old.xls is locked'):
        pbd.read_uplink(token='secret-token', call=FakeDevice({}, skipped=['old.xls is locked']), today=TODAY)


def test_uplink_call_reports_a_missing_or_dropped_uplink(monkeypatch):
    def fail(error):
        def call(*args):
            raise error
        return call
    for error, text in ((anvil.server.NoServerFunctionError('x'), 'not connected'), (anvil.server.UplinkDisconnectedError('x'), 'disconnected'), (anvil.server.TimeoutError('x'), 'took too long')):
        monkeypatch.setattr(anvil.server, 'call', fail(error))
        with pytest.raises(pbd.NoDataError, match=text):
            pbd.uplink_call('excel_uplink_manifest', 't', '2026-12-15')
    monkeypatch.setattr(anvil.server, 'call', lambda *a: {'ok': True, 'tables': []})
    assert pbd.uplink_call('excel_uplink_manifest', 't') == {'ok': True, 'tables': []}
    monkeypatch.setattr(pbd, 'uplink_call', lambda *a: 'garbage')
    with pytest.raises(pbd.NoDataError, match='unexpected reply'):
        pbd.read_uplink(token='t', today=TODAY)


def test_no_files_is_an_expected_failure():
    with pytest.raises(pbd.NoDataError):
        pbd.prepare({}, TODAY)


# ---- Claude ---------------------------------------------------------------------------------------
class FakeStream:
    def __init__(self, reply, stop_reason):
        self.reply, self.stop_reason = reply, stop_reason

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False

    @property
    def text_stream(self):
        yield from self.reply

    def get_final_message(self):
        return SimpleNamespace(stop_reason=self.stop_reason, usage=SimpleNamespace(input_tokens=11, output_tokens=7))


def run_analysis(monkeypatch, preset='summary', question='', report=None, history=None, reply=('Revenue ', 'grew.'), stop_reason='end_turn'):
    record, state = {}, {}
    def stream(**kwargs):
        record.update(kwargs)
        return FakeStream(reply, stop_reason)
    monkeypatch.setattr(ai, 'make_client', lambda: SimpleNamespace(messages=SimpleNamespace(stream=stream)))
    monkeypatch.setattr(ai.pbd, 'read_uplink', lambda today=None: files())
    ai.run_analysis(state, 'finance@example.test', preset, question, report, history or [])
    return record, state


def test_claude_receives_only_the_last_three_months(monkeypatch):
    record, state = run_analysis(monkeypatch, 'custom', 'Why did income rise?', history=[{'role': 'user', 'content': 'earlier'}, {'role': 'assistant', 'content': 'answer'}])
    assert (state['finished'], state['text'], state['error'], state['usage']) == (True, 'Revenue grew.', None, {'input': 11, 'output': 7})
    assert record['model'] == 'claude-opus-5-5' and record['thinking'] == {'type': 'adaptive'}
    data_block, question_block = record['messages'][-1]['content']
    assert 'Pilotage' in data_block['text'] and '1,000' in data_block['text'] and '9,999' not in data_block['text']
    assert question_block['text'] == 'Why did income rise?'
    assert record['messages'][0] == {'role': 'user', 'content': 'earlier'}


def test_exco_and_director_report_presets_use_the_same_data(monkeypatch):
    record, _ = run_analysis(monkeypatch, 'exco')
    assert 'EXCO financial summary' in record['messages'][-1]['content'][1]['text'] and '9,999' not in record['messages'][-1]['content'][0]['text']
    record, _ = run_analysis(monkeypatch, 'director_report', report='income_statement')
    assert '"Income statement" director report' in record['messages'][-1]['content'][1]['text']


def test_failures_are_reported_plainly(monkeypatch):
    _, state = run_analysis(monkeypatch, stop_reason='refusal')
    assert state['finished'] and 'declined' in state['error']
    _, state = run_analysis(monkeypatch, stop_reason='max_tokens')
    assert 'cut off' in state['text']
    record, state = {}, {}
    def unavailable(today=None):
        raise pbd.NoDataError('The Excel uplink is not connected.')
    monkeypatch.setattr(ai.pbd, 'read_uplink', unavailable)
    ai.run_analysis(state, 'finance@example.test', 'summary', '', None, [])
    assert state['finished'] and 'not connected' in state['error']


@pytest.fixture
def user():
    row = app_tables.users.add_row(email='ai-test@example.test', enabled=True, can_view_finance_exports=True, can_sync_finance=False, can_admin_finance_sync=False)
    anvil.users.force_login(row)
    yield row
    anvil.users.logout()
    row.delete()


def test_start_validates_requests_and_needs_the_secret(user, monkeypatch):
    monkeypatch.setattr(ai, 'api_key', lambda: None)
    assert ai.fin_ai_start('summary')['state'] == 'setup_required'
    monkeypatch.setattr(ai, 'api_key', lambda: 'test-key')
    for bad in (lambda: ai.fin_ai_start('nonsense'), lambda: ai.fin_ai_start('custom', ''), lambda: ai.fin_ai_start('summary', 'x' * 3000),
                lambda: ai.fin_ai_start('director_report'), lambda: ai.fin_ai_start('director_report', '', 'nope'),
                lambda: ai.fin_ai_start('summary', '', 'income_statement'),
                lambda: ai.fin_ai_start('summary', '', None, [{'role': 'system', 'content': 'x'}])):
        with pytest.raises(ValueError):
            bad()
    anvil.users.logout()
    with pytest.raises(anvil.server.PermissionDenied):
        ai.fin_ai_start('exco')
