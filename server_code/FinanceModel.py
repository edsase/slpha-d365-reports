import anvil.google.auth, anvil.google.drive, anvil.google.mail
from anvil.google.drive import app_files
"""Pure finance logic for the SLPHA workspace. No Anvil imports, so it is testable anywhere.

Source of truth: every figure in every report is either a static value taken from a
supporting ledger, or a sum of general ledger rows described by a *term*. The same terms
are evaluated here and written as SUMIFS formulas into the Excel workbook, so the screen
and the workbook can never disagree.

Conventions (from the Finance Director's brief): amounts in SLE, debits positive and
credits negative, year January to December, department = account prefix.
"""
from bisect import bisect_right
from collections import defaultdict
from decimal import Decimal
import calendar
import datetime as dt
from typing import Any

DEPARTMENTS = {
    'A': 'Board of Directors', 'B': 'General Manager & Deputy General Manager', 'C': 'Engineering Services - Civil',
    'D': 'Human Resource', 'E': 'Procurement', 'F': 'Finance', 'G': 'Company Secretary', 'H': 'Harbour',
    'I': 'Internal Audit & Compliance', 'J': 'Occupational Health', 'K': 'Media & Marketing',
    'L': 'Information Technology', 'M': 'Mechanical', 'P': 'Planning & Development', 'Q': 'Operations & Monitoring',
    'R': 'Ferries', 'S': 'Security', 'T': 'Technical Services - Safety & Environment', 'U': 'Intelligence'}
BALANCE_SHEET_PREFIX = '0'
MONTHS = ['Jan', 'Feb', 'Mar', 'Apr', 'May', 'Jun', 'Jul', 'Aug', 'Sep', 'Oct', 'Nov', 'Dec']
UNMAPPED = '(unmapped)'
STREAMS = ['Marine charges', 'Concession income', 'Rent', 'Cargo and other services', 'Non-operating income']
STAFF_TYPES = ['Salaries', 'Allowances', 'End of service benefits', 'Contract workers']
WC_LABELS = {'Receivables': 1, 'Payables': -1, 'Provisions': -1, 'Deferred income': -1, 'Accruals': -1,
             'PAYE': -1, 'Withholding tax': -1, 'GST': -1, 'Corporation tax': -1, 'NASSIT': -1}
CF_LABELS = ['Cash and bank', 'Operating', 'Investing', 'Financing', 'Non-cash']
FA_LABELS = ['Cost', 'Accumulated depreciation', 'Capital work in progress']
# group key -> (title, statement the accounts belong to ('IS', 'BS', None = any), allowed labels)
GROUPS = {
    'stream': ('Revenue streams', 'IS', STREAMS),
    'staff': ('Staff cost types', 'IS', STAFF_TYPES),
    'wc': ('Working capital and statutory balances', 'BS', list(WC_LABELS)),
    'cf': ('Cash flow classification', None, CF_LABELS),
    'fa': ('Fixed asset ledger accounts', 'BS', FA_LABELS),
    'fx': ('Exchange gains and losses', 'IS', ['Exchange gain/loss']),
    'catch': ('Catch-all accounts', None, ['Catch-all']),
}
# Thresholds used by the data checks (stated on the Data checks page).
ROUND_UNIT = Decimal(100000)
ROUND_MIN = Decimal(1000000)
LARGE_MIN = Decimal(10000000)
BALANCE_TOLERANCE = Decimal('0.5')
DATA_COLS = ['period', 'account', 'natural', 'dept', 'name', 'stmt', 'cat', 'sub', 'closing', 'amount',
             'stream', 'staff', 'wc', 'cf', 'fa', 'fx', 'catch']
COL_LETTER = {name: chr(65 + i) for i, name in enumerate(DATA_COLS)}

# Field-name candidates for the Business Central OData pages. The first one present wins.
F = {
    'account': ('GL_Account_No', 'G_L_Account_No'), 'amount': ('Amount',), 'doc_no': ('Document_No',),
    'doc_type': ('Document_Type',), 'desc': ('Description',), 'src_type': ('Source_Type',),
    'src_no': ('Source_No',), 'txn': ('Transaction_No',), 'cust_name': ('Customer_Name', 'Source_Name'),
}


def pick(rec, names, default=None):
    for name in names:
        value = rec.get(name)
        if value is not None and value != '':
            return value
    return default


def dec(value):
    try:
        return Decimal(str(value))
    except Exception:
        return Decimal(0)


def period_of(date_text):
    return int(date_text[:4]) * 100 + int(date_text[5:7])


def month_before(period):
    year, month = divmod(period, 100)
    return (year - 1) * 100 + 12 if month == 1 else period - 1


def label_of(period):
    return '%s %s' % (MONTHS[period % 100 - 1], period // 100)


def month_end(period):
    year, month = divmod(period, 100)
    return dt.date(year, month, calendar.monthrange(year, month)[1])


def natural_of(account):
    return account.split('-')[-1] if '-' in account else account


def prefix_of(account):
    return account.split('-')[0] if '-' in account else ''


def dept_name(prefix):
    if prefix == BALANCE_SHEET_PREFIX:
        return 'Balance sheet'
    return DEPARTMENTS.get(prefix, 'Unlisted prefix %s' % (prefix or '(none)'))


class Account:
    def __init__(self, no, name='', stmt=None, cat='', sub='', typ='Posting', known=True):
        self.no, self.name, self.cat, self.sub, self.typ, self.known = no, name or no, cat or '', sub or '', typ or 'Posting', known
        self.prefix, self.natural = prefix_of(no), natural_of(no)
        self.stmt = stmt or ('BS' if self.prefix == BALANCE_SHEET_PREFIX else 'IS')
        self.posting = self.typ.lower() == 'posting'

    @property
    def kind(self):
        category = self.cat.lower()
        if self.stmt == 'IS':
            if category in ('income', 'revenue'):
                return 'income'
            return 'cost' if category in ('cost of goods sold', 'expense', 'expenses') else 'other_is'
        return {'assets': 'asset', 'liabilities': 'liability', 'equity': 'equity'}.get(category, 'other_bs')


def _text(value):
    """OData enum values arrive with underscores (Cost_of_Goods_Sold); show and compare them as words."""
    return str(value).replace('_', ' ')


def parse_accounts(coa_rows):
    accounts = {}
    for rec in coa_rows:
        no = pick(rec, ('No', 'Account_No'))
        if not no:
            continue
        flag = _text(pick(rec, ('Income_Balance', 'Income_Statement_Balance_Sheet'), '')).lower()
        stmt = 'IS' if flag.startswith('income') else 'BS' if flag.startswith('balance') else None
        accounts[str(no)] = Account(str(no), _text(pick(rec, ('Name',), no)), stmt, _text(pick(rec, ('Account_Category',), '')),
                                    _text(pick(rec, ('Account_Subcategory_Descript', 'Account_Subcategory'), '')),
                                    _text(pick(rec, ('Account_Type',), 'Posting')))
    return accounts


class Ledger:
    """Everything derived once from a published snapshot, independent of mappings."""

    def __init__(self, accounts):
        self.accounts = accounts
        self.agg = defaultdict(Decimal)            # (period, account, closing) -> amount
        self.budget = defaultdict(Decimal)         # (period, account) -> amount
        self.total = Decimal(0)
        self.entries = 0
        self.txn: dict[str, Decimal] = defaultdict(Decimal)
        self.has_txn = False
        self.txn_count = 0
        self.round_journals, self.large, self.unknown_accounts, self.total_postings = [], [], defaultdict(int), defaultdict(int)
        self.revenue_by_customer = defaultdict(Decimal)   # (customer, period) -> amount (credit negative)
        self.customer_names, self.vendor_names, self.bank_names, self.bank_ccy = {}, {}, {}, {}
        self.bank = defaultdict(lambda: [Decimal(0), Decimal(0)])  # (bank, period) -> [amount, amount_lcy]
        self.open_items = {'customer': [], 'vendor': []}
        self.fa = defaultdict(Decimal)             # (class, type, period) -> amount
        self.fa_other_types = defaultdict(int)
        self.fx_rates = []
        self.closing_missing = False
        self.datasets = {}
        self.fields_missing = []
        self.export_date = None


def add_entry(ledger, rec):
    account = pick(rec, F['account'])
    account = str(account) if account else account
    amount = dec(rec.get('Amount'))
    date = rec.get('Posting_Date_Calendar') or str(rec.get('Posting_Date') or '')[:10]
    if not account or len(date) < 7:
        ledger.fields_missing.append('gl_entries without account or posting date')
        return
    if 'Posting_Date_Is_Closing' not in rec:
        ledger.closing_missing = True
    closing = 1 if rec.get('Posting_Date_Is_Closing') is True else 0
    period = period_of(date)
    ledger.agg[(period, account, closing)] += amount
    ledger.total += amount
    ledger.entries += 1
    ledger.total_postings[account] += 1
    if account not in ledger.accounts:
        ledger.unknown_accounts[account] += 1
    txn = pick(rec, F['txn'])
    if txn is not None:
        ledger.has_txn = True
        ledger.txn[str(txn)] += amount
    src_type, src_no = str(pick(rec, F['src_type'], '')), str(pick(rec, F['src_no'], ''))
    item = (date, account, amount, str(pick(rec, F['doc_no'], '')), str(pick(rec, F['desc'], '')), str(txn or ''))
    if not closing:
        if abs(amount) >= ROUND_MIN and amount % ROUND_UNIT == 0 and not src_no:
            ledger.round_journals.append(item)
        if abs(amount) >= LARGE_MIN:
            ledger.large.append(item)
        info = ledger.accounts.get(account)
        if info is not None and info.kind == 'income' and src_type.lower() == 'customer' and src_no:
            ledger.revenue_by_customer[(src_no, period)] += amount


def build_ledger(datasets, export_date=None):
    """datasets: dict of dataset name -> iterable of payload dicts (all companies already merged)."""
    ledger = Ledger(parse_accounts(datasets.get('gl_accounts', ())))
    ledger.export_date = export_date
    for rec in datasets.get('gl_entries', ()):
        add_entry(ledger, rec)
    for rec in datasets.get('gl_budget_entries', ()):
        account, date = pick(rec, F['account']), str(rec.get('Date') or '')[:10]
        if account and len(date) == 10:
            ledger.budget[(period_of(date), account)] += dec(rec.get('Amount'))
    for rec in datasets.get('customers', ()):
        ledger.customer_names[rec.get('No')] = rec.get('Name') or rec.get('No')
    for rec in datasets.get('vendors', ()):
        ledger.vendor_names[rec.get('No')] = rec.get('Name') or rec.get('No')
    for rec in datasets.get('bank_accounts', ()):
        ledger.bank_names[rec.get('No')] = rec.get('Name') or rec.get('No')
        ledger.bank_ccy[rec.get('No')] = rec.get('Currency_Code') or 'SLE'
    for rec in datasets.get('bank_ledger_entries', ()):
        bank, date = rec.get('Bank_Account_No'), str(rec.get('Posting_Date_Calendar') or rec.get('Posting_Date') or '')[:10]
        if not bank or len(date) != 10:
            continue
        ledger.bank_ccy.setdefault(bank, rec.get('Currency_Code') or 'SLE')
        amount = dec(rec.get('Amount'))
        row = ledger.bank[(bank, period_of(date))]
        row[0] += amount
        row[1] += dec(pick(rec, ('Amount_LCY', 'Amt_LCY'), amount if ledger.bank_ccy[bank] == 'SLE' else 0))
    for kind, name in (('customer', 'customer_ledger_entries'), ('vendor', 'vendor_ledger_entries')):
        for rec in datasets.get(name, ()):
            if rec.get('Open') is False:
                continue
            remaining = dec(rec.get('Remaining_Amount'))
            if remaining == 0:
                continue
            ccy = rec.get('Currency_Code') or 'SLE'
            lcy = dec(pick(rec, ('Remaining_Amt_LCY', 'Remaining_Amount_LCY'), remaining if ccy == 'SLE' else 0))
            party = pick(rec, ('Customer_No', 'Vendor_No', 'Source_No'), '')
            ledger.open_items[kind].append((party, str(rec.get('Due_Date') or '')[:10], ccy, remaining, lcy))
    classes = {rec.get('No'): pick(rec, ('FA_Class_Code', 'Class_Code'), 'Unclassified') for rec in datasets.get('fixed_assets', ())}
    for rec in datasets.get('fa_ledger_entries', ()):
        date = str(rec.get('FA_Posting_Date_Calendar') or rec.get('FA_Posting_Date') or '')[:10]
        kind = str(rec.get('FA_Posting_Type') or '').lower()
        if len(date) != 10:
            continue
        group = 'cost' if kind in ('acquisition cost', 'appreciation') else 'acc' if kind in ('depreciation', 'write-down') else None
        if group is None:
            ledger.fa_other_types[kind or '(blank)'] += 1
            continue
        ledger.fa[(classes.get(rec.get('FA_No'), 'Unclassified'), group, period_of(date))] += dec(rec.get('Amount'))
    for rec in datasets.get('currency_exchange_rates', ()):
        try:
            rate = float(dec(rec.get('Relational_Exchange_Rate_Amount')) / dec(rec.get('Exchange_Rate_Amount')))
        except ZeroDivisionError:
            continue
        ledger.fx_rates.append((str(rec.get('Starting_Date') or '')[:10], rec.get('Currency_Code'), rate))
    ledger.datasets = {name: True for name, rows in datasets.items()}
    ledger.txn_count = len(ledger.txn)
    ledger.txn = {t: v for t, v in ledger.txn.items() if abs(v) > BALANCE_TOLERANCE}
    ledger.round_journals.sort(key=lambda item: -abs(item[2]))
    ledger.large.sort(key=lambda item: -abs(item[2]))
    return ledger


# --------------------------------------------------------------------------------------
# Data rows with mappings applied, and term evaluation
# --------------------------------------------------------------------------------------

def dim_values(account, maps):
    nat = account.natural
    return {g: maps.get(g, {}).get(nat, UNMAPPED) for g in GROUPS}


class Data:
    """General ledger and budget rows enriched with department, category and mappings."""

    def __init__(self, ledger, maps):
        self.ledger, self.maps = ledger, maps
        self.rows = {'gl': [], 'budget': []}
        cache = {}
        def meta(no):
            if no not in cache:
                account = ledger.accounts.get(no) or Account(no, no, cat='Unclassified', known=False)
                cache[no] = (account, dim_values(account, maps))
            return cache[no]
        def row(period, no, closing, amount):
            account, dims = meta(no)
            if not account.posting:
                return None
            return {'period': period, 'account': no, 'natural': account.natural, 'dept': dept_name(account.prefix),
                    'name': account.name, 'stmt': account.stmt, 'cat': account.cat or 'Unclassified',
                    'sub': account.sub or '(none)', 'closing': closing, 'amount': float(amount),
                    'stream': dims['stream'], 'staff': dims['staff'], 'wc': dims['wc'], 'cf': dims['cf'],
                    'fa': dims['fa'], 'fx': dims['fx'], 'catch': dims['catch']}
        for (period, no, closing), amount in ledger.agg.items():
            r = row(period, no, closing, amount)
            if r:
                self.rows['gl'].append(r)
        for (period, no), amount in ledger.budget.items():
            r = row(period, no, 0, amount)
            if r:
                self.rows['budget'].append(r)
        self.rows['gl'].sort(key=lambda r: (r['period'], r['account']))
        self.index = {}

    def periods(self):
        return sorted({r['period'] for r in self.rows['gl']})

    def _index(self, src, cols):
        key = (src, cols)
        if key not in self.index:
            grouped = defaultdict(lambda: defaultdict(float))
            for r in self.rows[src]:
                grouped[tuple(r[c] for c in cols)][r['period']] += r['amount']
            out = {}
            for k, per in grouped.items():
                periods = sorted(per)
                running, total = [], 0.0
                for p in periods:
                    total += per[p]
                    running.append(total)
                out[k] = (periods, running)
            self.index[key] = out
        return self.index[key]

    def term(self, t):
        crit = dict(t['crit'])
        if t['closing'] is not None:
            crit['closing'] = t['closing']
        cols = tuple(sorted(crit))
        found = self._index(t['src'], cols).get(tuple(crit[c] for c in cols))
        if not found:
            return 0.0
        periods, running = found
        def cum(p):
            i = bisect_right(periods, p)
            return running[i - 1] if i else 0.0
        lo, hi = t['periods']
        return t['sign'] * (cum(hi) - (cum(lo - 1) if lo else 0.0))

    def value(self, terms):
        return sum(self.term(t) for t in terms)

    @property
    def cost_cats(self):
        if not hasattr(self, '_cost_cats'):
            accounts = self.ledger.accounts
            self._cost_cats = sorted({r['cat'] for r in self.rows['gl'] if r['stmt'] == 'IS' and (accounts.get(r['account']) is None or accounts[r['account']].kind in ('cost', 'other_is'))})
        return self._cost_cats

    def distinct(self, col, **crit):
        return sorted({r[col] for r in self.rows['gl'] if all(r[k] == v for k, v in crit.items())})


def T(periods, sign=1, src='gl', closing=None, **crit):
    lo, hi = periods
    return {'periods': (lo, hi), 'sign': sign, 'src': src, 'closing': closing, 'crit': crit}


def delta(prev, hi, sign=1, **kw):
    """Movement in a cumulative balance between the end of `prev` and the end of `hi`."""
    return [T((None, hi), sign, **kw), T((None, prev), -sign, **kw)]


# --------------------------------------------------------------------------------------
# Table model shared by the screen, the workbook and the slides
# --------------------------------------------------------------------------------------

class Fx:
    """Same-row (or other row) formula. `excel` uses {col} and {rowid:col}; `py` mirrors it."""
    def __init__(self, excel, py):
        self.excel, self.py = excel, py


class SumRows:
    def __init__(self, plus=(), minus=()):
        self.plus, self.minus = list(plus), list(minus)


def ratio(a, b):
    return a / b if a is not None and b else None


def mul(a, b):
    return a * b if a is not None and b is not None else None


class Table:
    def __init__(self, tid, title, cols, first='Line', note=None):
        self.tid, self.title, self.cols, self.first, self.note = tid, title, cols, first, note
        self.rows, self.byid = [], {}

    def add(self, label, cells=None, kind='row', rid=None):
        row = {'label': label, 'kind': kind, 'id': rid or 'r%d' % (len(self.rows) + 1), 'cells': {}, 'spec': {}}
        self.rows.append(row)
        self.byid[row['id']] = row
        for key, _, _ in self.cols:
            spec = (cells or {}).get(key)
            row['spec'][key] = spec
        row['spec'] = {k: v for k, v in row['spec'].items() if v is not None}
        return row['id']

    def resolve(self, data):
        """Evaluate every cell. Formula and sum cells may depend on later rows, so repeat until stable."""
        for row in self.rows:
            for key, _, _ in self.cols:
                spec = row['spec'].get(key)
                row['cells'][key] = data.value(spec) if isinstance(spec, list) else None if isinstance(spec, (Fx, SumRows)) or spec is None else spec
        lookup = lambda rid, col: self.byid[rid]['cells'].get(col)
        for _ in range(6):
            for row in self.rows:
                for key, _, _ in self.cols:
                    spec = row['spec'].get(key)
                    if isinstance(spec, SumRows):
                        row['cells'][key] = sum(self.byid[i]['cells'][key] or 0 for i in spec.plus) - sum(self.byid[i]['cells'][key] or 0 for i in spec.minus)
                    elif isinstance(spec, Fx):
                        row['cells'][key] = spec.py(row['cells'], lookup)
        return self

    def plain(self):
        return {'id': self.tid, 'title': self.title, 'note': self.note, 'first': self.first,
                'columns': [{'key': k, 'label': l, 'fmt': f} for k, l, f in self.cols],
                'rows': [{'label': r['label'], 'kind': r['kind'], 'fmt': r.get('fmt'), 'cells': r['cells']} for r in self.rows]}


class Report:
    def __init__(self, key, title, tables=(), charts=(), notes=()):
        self.key, self.title, self.tables, self.charts, self.notes = key, title, list(tables), list(charts), list(notes)


def chart(kind, title, x, series, stacked=False):
    return {'kind': kind, 'title': title, 'x': list(x), 'series': [{'name': n, 'y': [float(v or 0) for v in y]} for n, y in series], 'stacked': stacked}


def months_to(y, m):
    return [y * 100 + i for i in range(1, m + 1)]


# --------------------------------------------------------------------------------------
# Reports
# --------------------------------------------------------------------------------------

def _is_groups(data):
    """(kind, category, subcategory) lines present in the income statement accounts."""
    seen = {}
    for r in data.rows['gl']:
        if r['stmt'] == 'IS':
            account = data.ledger.accounts.get(r['account']) or Account(r['account'], cat='Unclassified', known=False)
            seen[(account.kind, r['cat'], r['sub'])] = True
    return sorted(seen)


def _window(y, m):
    return (y * 100 + 1, y * 100 + m)


def income_statement(data, y, m, **_):
    py = y - 1
    has_budget = bool(data.rows['budget'])
    cols = [('m%d' % i, '%s %d' % (MONTHS[i - 1], y), 'num') for i in range(1, m + 1)]
    cols += [('ytd', 'YTD %d' % y, 'num'), ('pytd', 'YTD %d' % py, 'num'), ('var', 'Change', 'num'), ('varp', 'Change %', 'pct')]
    if has_budget:
        cols += [('bud', 'Budget YTD', 'num'), ('bvar', 'Actual less budget', 'num')]
    t = Table('is', 'Income statement by month (SLE)', cols, 'Line',
              'Income and surplus are shown positive. Closing-date entries are excluded. ' + ('' if has_budget else 'Budget not supplied: export G/L Budget Entries to add budget columns.'))
    def line(kind, cat, sub, sign):
        crit = dict(stmt='IS', cat=cat, sub=sub)
        cells: dict[str, Any] = {'m%d' % i: [T((y * 100 + i,) * 2, sign, closing=0, **crit)] for i in range(1, m + 1)}
        cells['ytd'] = [T(_window(y, m), sign, closing=0, **crit)]
        cells['pytd'] = [T(_window(py, m), sign, closing=0, **crit)]
        cells['var'] = Fx('{ytd}-{pytd}', lambda v, t: (v['ytd'] or 0) - (v['pytd'] or 0))
        cells['varp'] = Fx('IFERROR({var}/ABS({pytd}),"")', lambda v, t: ratio(v['var'], abs(v['pytd'])) if v['pytd'] else None)
        if has_budget:
            cells['bud'] = [T(_window(y, m), sign, src='budget', closing=0, **crit)]
            cells['bvar'] = Fx('{ytd}-{bud}', lambda v, t: (v['ytd'] or 0) - (v['bud'] or 0))
        return cells
    def total_cells(plus, minus=()):
        cells: dict[str, Any] = {k: SumRows(plus, minus) for k, _, _ in cols if k not in ('varp',)}
        cells['var'] = Fx('{ytd}-{pytd}', lambda v, t: (v['ytd'] or 0) - (v['pytd'] or 0))
        cells['varp'] = Fx('IFERROR({var}/ABS({pytd}),"")', lambda v, t: ratio(v['var'], abs(v['pytd'])) if v['pytd'] else None)
        if has_budget:
            cells['bvar'] = Fx('{ytd}-{bud}', lambda v, t: (v['ytd'] or 0) - (v['bud'] or 0))
        return cells
    groups = _is_groups(data)
    ids = {}
    for kind, heading, sign in (('income', 'Income', -1), ('cost', 'Expenditure', 1), ('other_is', 'Unclassified income statement accounts', 1)):
        lines = [g for g in groups if g[0] == kind]
        if not lines and kind != 'income':
            continue
        t.add(heading, kind='header')
        ids[kind] = [t.add('%s · %s' % (cat, sub) if kind != 'income' else sub if sub != '(none)' else cat, line(kind, cat, sub, sign), rid='%s_%d' % (kind, i)) for i, (_, cat, sub) in enumerate(lines)]
        t.add('Total ' + heading.lower(), total_cells(ids[kind]), 'total', rid='tot_' + kind)
    costs = [k for k in ('tot_cost', 'tot_other_is') if k in t.byid]
    t.add('Surplus / (deficit)', total_cells(['tot_income'], costs), 'total', rid='surplus')
    revenue = [r['cells'] for r in t.rows if r['id'] == 'tot_income']
    return Report('income_statement', 'Income statement', [t.resolve(data)], notes=['Months shown are the loaded months of %d up to the reporting month.' % y])


def _bs_lines(data):
    seen = {}
    for r in data.rows['gl']:
        if r['stmt'] == 'BS':
            account = data.ledger.accounts.get(r['account']) or Account(r['account'], cat='Unclassified', known=False)
            seen[(account.kind, r['cat'], r['sub'])] = True
    return sorted(seen)


def balance_sheet(data, y, m, **_):
    p, pe = y * 100 + m, (y - 1) * 100 + 12
    t = Table('bs', 'Balance sheet (SLE)', [('cur', 'At %s' % label_of(p), 'num'), ('prev', 'At 31 Dec %d' % (y - 1), 'num'),
                                          ('mov', 'Movement', 'num'), ('movp', 'Movement %', 'pct')], 'Line',
              'Balances are the cumulative total of loaded ledger entries. They are complete only if the export includes the opening entries of the ledger (see the Data checks).')
    def cells(end_cur, end_prev, sign, crit):
        c = {'cur': [T((None, end_cur), sign, **crit)], 'prev': [T((None, end_prev), sign, **crit)]}
        c['mov'] = Fx('{cur}-{prev}', lambda v, t: (v['cur'] or 0) - (v['prev'] or 0))
        c['movp'] = Fx('IFERROR({mov}/ABS({prev}),"")', lambda v, t: ratio(v['mov'], abs(v['prev'])) if v['prev'] else None)
        return c
    def totals(plus, minus=()):
        c = {'cur': SumRows(plus, minus), 'prev': SumRows(plus, minus)}
        c['mov'] = Fx('{cur}-{prev}', lambda v, t: (v['cur'] or 0) - (v['prev'] or 0))
        c['movp'] = Fx('IFERROR({mov}/ABS({prev}),"")', lambda v, t: ratio(v['mov'], abs(v['prev'])) if v['prev'] else None)
        return c
    lines = _bs_lines(data)
    sections = {}
    for kind, heading, sign in (('asset', 'Assets', 1), ('liability', 'Liabilities', -1), ('equity', 'Equity', -1), ('other_bs', 'Unclassified balance sheet accounts', 1)):
        group = [g for g in lines if g[0] == kind]
        if not group and kind not in ('asset', 'liability', 'equity'):
            continue
        t.add(heading, kind='header')
        sections[kind] = [t.add('%s · %s' % (cat, sub), cells(p, pe, sign, dict(stmt='BS', cat=cat, sub=sub)), rid='%s_%d' % (kind, i)) for i, (_, cat, sub) in enumerate(group)]
        if kind == 'equity':
            sections[kind].append(t.add('Surplus / (deficit) for the year to date', {
                'cur': [T(_window(y, m), -1, closing=0, stmt='IS')], 'prev': [T(_window(y - 1, 12), -1, closing=0, stmt='IS')],
                'mov': Fx('{cur}-{prev}', lambda v, t: (v['cur'] or 0) - (v['prev'] or 0)),
                'movp': Fx('IFERROR({mov}/ABS({prev}),"")', lambda v, t: ratio(v['mov'], abs(v['prev'])) if v['prev'] else None)}, rid='eq_result'))
            sections[kind].append(t.add("Earlier years' results not yet closed to equity", {
                'cur': [T((None, pe), -1, stmt='IS')], 'prev': [T((None, (y - 2) * 100 + 12), -1, stmt='IS')],
                'mov': Fx('{cur}-{prev}', lambda v, t: (v['cur'] or 0) - (v['prev'] or 0)),
                'movp': Fx('IFERROR({mov}/ABS({prev}),"")', lambda v, t: ratio(v['mov'], abs(v['prev'])) if v['prev'] else None)}, rid='eq_prior'))
        t.add('Total ' + heading.lower(), totals(sections[kind]), 'total', rid='tot_' + kind)
    other = ['tot_other_bs'] if 'tot_other_bs' in t.byid else []
    t.add('Total liabilities and equity', totals(['tot_liability', 'tot_equity'] + other), 'total', rid='tot_le')
    t.add('Difference (assets less liabilities and equity; should be zero)', totals(['tot_asset'], ['tot_le']), 'total', rid='diff')
    return Report('balance_sheet', 'Balance sheet', [t.resolve(data)])


def bank_balances(ledger, y, m):
    p, pe = y * 100 + m, (y - 1) * 100 + 12
    def bal(bank, end, idx):
        return float(sum(v[idx] for (b, per), v in ledger.bank.items() if b == bank and per <= end))
    banks = sorted({b for b, _ in ledger.bank})
    t = Table('banks', 'Bank balances by account and currency', [
        ('ccy', 'Currency', 'text'), ('cur', 'Balance in currency at %s' % label_of(p), 'num'), ('curl', 'SLE equivalent at %s' % label_of(p), 'num'),
        ('prev', 'Balance in currency at 31 Dec %d' % (y - 1), 'num'), ('prevl', 'SLE equivalent at 31 Dec %d' % (y - 1), 'num')], 'Bank account',
        'SLE equivalents are the ledger amounts in local currency at posting (not revalued). Needs the Bank Account Ledger Entries export.')
    ids = defaultdict(list)
    for ccy in sorted({ledger.bank_ccy.get(b, 'SLE') for b in banks}, key=lambda c: (c != 'SLE', c)):
        for bank in [b for b in banks if ledger.bank_ccy.get(b, 'SLE') == ccy]:
            ids[ccy].append(t.add('%s %s' % (bank, ledger.bank_names.get(bank, '')), {
                'ccy': ccy, 'cur': bal(bank, p, 0), 'curl': bal(bank, p, 1), 'prev': bal(bank, pe, 0), 'prevl': bal(bank, pe, 1)}))
        t.add('Total %s accounts' % ccy, {k: SumRows(ids[ccy]) for k in ('cur', 'curl', 'prev', 'prevl')} | {'ccy': ccy}, 'total', rid='tot_' + ccy)
    if ids:
        totals = ['tot_' + c for c in ids]
        t.add('Total bank balances (SLE equivalent)', {'curl': SumRows(totals), 'prevl': SumRows(totals)}, 'total', rid='tot_all')
    return t.resolve(Data.__new__(Data))


def cash_flow(data, y, m, **_):
    p, pe = y * 100 + m, (y - 1) * 100 + 12
    pm = month_before(p)
    windows = {'month': ((p, p), pm, p), 'ytd': (_window(y, m), pe, p)}
    cols = [('month', 'Month %s' % label_of(p), 'num'), ('ytd', 'Year to date %d' % y, 'num')]
    t = Table('cf', 'Cash flow statement, indirect method (SLE)', cols, 'Line',
              'Derived from ledger movements classified on the Mappings page. Accounts not mapped appear as unclassified. Exchange differences on cash are included in the movements.')
    def per(fn):
        return {k: fn(*w) for k, w in windows.items()}
    def bs_delta(sign, **crit):
        return per(lambda win, prev, hi: delta(prev, hi, sign, stmt='BS', **crit))
    t.add('Operating activities', kind='header')
    ops = [t.add('Surplus / (deficit) for the period', per(lambda win, prev, hi: [T(win, -1, closing=0, stmt='IS')]), rid='surplus'),
           t.add('Add back: non-cash charges (depreciation and similar)', per(lambda win, prev, hi: [T(win, 1, closing=0, stmt='IS', cf='Non-cash')]), rid='noncash')]
    for i, sub in enumerate(data.distinct('sub', stmt='BS', cf='Operating')):
        ops.append(t.add('Change in ' + sub, bs_delta(-1, cf='Operating', sub=sub), rid='op_%d' % i))
    t.add('Net cash from operating activities', {k: SumRows(ops) for k in windows}, 'total', rid='tot_op')
    t.add('Investing activities', kind='header')
    inv = [t.add('Change in ' + sub, bs_delta(-1, cf='Investing', sub=sub), rid='inv_%d' % i) for i, sub in enumerate(data.distinct('sub', stmt='BS', cf='Investing'))]
    inv.append(t.add('Less: non-cash charge already added back above', {k: SumRows([], ['noncash']) for k in windows}, rid='inv_adj'))
    t.add('Net cash from investing activities', {k: SumRows(inv) for k in windows}, 'total', rid='tot_inv')
    t.add('Financing activities', kind='header')
    fin = [t.add('Change in ' + sub, bs_delta(-1, cf='Financing', sub=sub), rid='fin_%d' % i) for i, sub in enumerate(data.distinct('sub', stmt='BS', cf='Financing'))]
    t.add('Net cash from financing activities', {k: SumRows(fin) for k in windows}, 'total', rid='tot_fin')
    t.add('Unclassified', kind='header')
    unc = [t.add('Change in ' + sub, bs_delta(-1, cf=UNMAPPED, sub=sub), rid='unc_%d' % i) for i, sub in enumerate(data.distinct('sub', stmt='BS', cf=UNMAPPED))]
    t.add('Unclassified balance sheet movements', {k: SumRows(unc) for k in windows}, 'total', rid='tot_unc')
    t.add('Net movement in cash and bank', {k: SumRows(['tot_op', 'tot_inv', 'tot_fin', 'tot_unc']) for k in windows}, 'total', rid='net')
    t.add('Opening cash and bank', per(lambda win, prev, hi: [T((None, prev), 1, stmt='BS', cf='Cash and bank')]), rid='open')
    t.add('Closing cash and bank', per(lambda win, prev, hi: [T((None, hi), 1, stmt='BS', cf='Cash and bank')]), 'total', rid='close')
    def check(col):
        return Fx('{close:%s}-{open:%s}-{net:%s}' % (col, col, col), lambda v, tt: (tt('close', col) or 0) - (tt('open', col) or 0) - (tt('net', col) or 0))
    t.add('Difference (closing less opening less movement; should be zero)', {k: check(k) for k in windows}, 'total', rid='check')
    tables = [t.resolve(data)]
    notes = []
    if data.ledger.bank:
        tables.append(bank_balances(data.ledger, y, m))
    else:
        notes.append('Bank balances by account and currency need the Bank Account Ledger Entries export.')
    return Report('cash_flow', 'Cash flow and bank balances', tables, notes=notes)


def revenue_analysis(data, y, m, **_):
    py = y - 1
    cols = [('m%d' % i, MONTHS[i - 1], 'num') for i in range(1, m + 1)] + [('ytd', 'YTD %d' % y, 'num'), ('pytd', 'YTD %d' % py, 'num'), ('var', 'Change', 'num'), ('share', 'Share of YTD', 'pct')]
    t = Table('streams', 'Revenue by stream (SLE)', cols, 'Stream', 'Income is positive. Streams come from the Mappings page; unmapped income accounts appear under "(unmapped)".')
    streams = STREAMS + [s for s in data.distinct('stream', stmt='IS', cat='Income') if s not in STREAMS]
    ids = []
    def share(rid):
        return Fx('IFERROR({ytd}/{tot:ytd},"")', lambda v, tt: ratio(v['ytd'], tt('tot', 'ytd')))
    for i, stream in enumerate(streams):
        cells: dict[str, Any] = {'m%d' % k: [T((y * 100 + k,) * 2, -1, closing=0, stmt='IS', cat='Income', stream=stream)] for k in range(1, m + 1)}
        cells.update(ytd=[T(_window(y, m), -1, closing=0, stmt='IS', cat='Income', stream=stream)], pytd=[T(_window(py, m), -1, closing=0, stmt='IS', cat='Income', stream=stream)],
                     var=Fx('{ytd}-{pytd}', lambda v, tt: (v['ytd'] or 0) - (v['pytd'] or 0)), share=share('tot'))
        ids.append(t.add(stream if stream != UNMAPPED else 'Unmapped income', cells, rid='s%d' % i))
    cells: dict[str, Any] = {k: SumRows(ids) for k, _, _ in cols if k not in ('var', 'share')}
    cells.update(var=Fx('{ytd}-{pytd}', lambda v, tt: (v['ytd'] or 0) - (v['pytd'] or 0)), share=share('tot'))
    t.add('Total revenue', cells, 'total', rid='tot')
    # Top customers (static values from customer-attributed income postings).
    ledger = data.ledger
    ytd_lo, ytd_hi = _window(y, m)
    pyl, pyh = _window(py, m)
    totals = defaultdict(float)
    prior = defaultdict(float)
    for (cust, period), amount in ledger.revenue_by_customer.items():
        if ytd_lo <= period <= ytd_hi:
            totals[cust] -= float(amount)
        elif pyl <= period <= pyh:
            prior[cust] -= float(amount)
    top = sorted(totals, key=lambda c: -totals[c])[:15]
    c = Table('customers', 'Top customers by revenue, year to date (SLE)', [('ytd', 'YTD %d' % y, 'num'), ('pytd', 'YTD %d' % py, 'num'), ('share', 'Share of revenue', 'pct')], 'Customer',
              'Customers are taken from income postings with a customer source. Revenue without a customer source is shown separately.')
    cids = [c.add('%s %s' % (cu, ledger.customer_names.get(cu, '')), {'ytd': totals[cu], 'pytd': prior.get(cu, 0.0), 'share': Fx('IFERROR({ytd}/{rev:ytd},"")', lambda v, tt: ratio(v['ytd'], tt('rev', 'ytd')))}) for cu in top]
    revenue_cells = {'ytd': [T(_window(y, m), -1, closing=0, stmt='IS', cat='Income')], 'pytd': [T(_window(py, m), -1, closing=0, stmt='IS', cat='Income')]}
    c.add('Total revenue', revenue_cells | {'share': Fx('IFERROR({ytd}/{rev:ytd},"")', lambda v, tt: ratio(v['ytd'], tt('rev', 'ytd')))}, 'total', rid='rev')
    c.add('Other revenue (no customer source, or customers outside the top 15)', {'ytd': SumRows(['rev'], cids), 'pytd': SumRows(['rev'], cids), 'share': Fx('IFERROR({ytd}/{rev:ytd},"")', lambda v, tt: ratio(v['ytd'], tt('rev', 'ytd')))}, rid='other')
    series = [(row['label'], [row['cells']['m%d' % k] or 0 for k in range(1, m + 1)]) for row in t.resolve(data).rows if row['kind'] == 'row' and any(row['cells']['m%d' % k] for k in range(1, m + 1))]
    mix = [(row['label'], row['cells']['ytd']) for row in t.rows if row['kind'] == 'row' and (row['cells']['ytd'] or 0) > 0]
    charts = [chart('bar', 'Monthly revenue by stream', [MONTHS[k - 1] for k in range(1, m + 1)], series, stacked=True),
              chart('pie', 'Revenue mix, year to date', [n for n, _ in mix], [('YTD', [v for _, v in mix])])]
    return Report('revenue', 'Revenue analysis', [t, c.resolve(data)], charts)


def _cost_terms(data, window, sign=1, src='gl', **crit):
    return [T(window, sign, src=src, closing=0, stmt='IS', cat=cat, **crit) for cat in data.cost_cats]


def expenditure_analysis(data, y, m, **_):
    py, p = y - 1, y * 100 + m
    pm = month_before(p)
    def block(tid, title, first, col, values):
        cols = [('mon', label_of(p), 'num'), ('ytd', 'YTD %d' % y, 'num'), ('pytd', 'YTD %d' % py, 'num'), ('var', 'Change', 'num'), ('varp', 'Change %', 'pct'), ('share', 'Share of YTD', 'pct')]
        t = Table(tid, title, cols, first, 'Expenditure is positive; closing-date entries excluded.')
        ids = []
        for i, v in enumerate(values):
            cells = {'mon': _cost_terms(data, (p, p), **{col: v}), 'ytd': _cost_terms(data, _window(y, m), **{col: v}), 'pytd': _cost_terms(data, _window(py, m), **{col: v}),
                     'var': Fx('{ytd}-{pytd}', lambda r, tt: (r['ytd'] or 0) - (r['pytd'] or 0)),
                     'varp': Fx('IFERROR({var}/ABS({pytd}),"")', lambda r, tt: ratio(r['var'], abs(r['pytd'])) if r['pytd'] else None),
                     'share': Fx('IFERROR({ytd}/{tot:ytd},"")', lambda r, tt: ratio(r['ytd'], tt('tot', 'ytd')))}
            ids.append(t.add(v, cells, rid='v%d' % i))
        cells: dict[str, Any] = {k: SumRows(ids) for k in ('mon', 'ytd', 'pytd')}
        cells.update(var=Fx('{ytd}-{pytd}', lambda r, tt: (r['ytd'] or 0) - (r['pytd'] or 0)), varp=Fx('IFERROR({var}/ABS({pytd}),"")', lambda r, tt: ratio(r['var'], abs(r['pytd'])) if r['pytd'] else None),
                     share=Fx('IFERROR({ytd}/{tot:ytd},"")', lambda r, tt: ratio(r['ytd'], tt('tot', 'ytd'))))
        t.add('Total expenditure', cells, 'total', rid='tot')
        t.resolve(data)
        t.rows[:-1] = sorted(t.rows[:-1], key=lambda r: -(r['cells']['ytd'] or 0))
        return t
    cost_depts = sorted({r['dept'] for r in data.rows['gl'] if r['stmt'] == 'IS' and r['cat'].lower() in ('expense', 'expenses', 'cost of goods sold')})
    cost_subs = sorted({r['sub'] for r in data.rows['gl'] if r['stmt'] == 'IS' and r['cat'].lower() in ('expense', 'expenses', 'cost of goods sold')})
    dept_t = block('dept', 'Expenditure by department (SLE)', 'Department', 'dept', cost_depts)
    sub_t = block('sub', 'Expenditure by subcategory (SLE)', 'Subcategory', 'sub', cost_subs)
    # Largest lines and movements: ranked from the aggregates, written as SUMIFS on account / natural account.
    lines = defaultdict(float)
    movement = defaultdict(lambda: [0.0, 0.0])
    for r in data.rows['gl']:
        if r['stmt'] == 'IS' and r['closing'] == 0 and r['cat'].lower() in ('expense', 'expenses', 'cost of goods sold'):
            if y * 100 + 1 <= r['period'] <= p:
                lines[(r['account'], r['dept'], r['name'])] += r['amount']
            if r['period'] == p:
                movement[(r['natural'], r['name'])][0] += r['amount']
            elif r['period'] == pm:
                movement[(r['natural'], r['name'])][1] += r['amount']
    top = Table('lines', 'Largest expense lines, year to date (SLE)', [('ytd', 'YTD %d' % y, 'num'), ('pytd', 'YTD %d' % py, 'num'), ('var', 'Change', 'num')], 'Department · account')
    for (account, dept, name), _ in sorted(lines.items(), key=lambda kv: -kv[1])[:15]:
        top.add('%s · %s %s' % (dept, account, name), {'ytd': _cost_terms(data, _window(y, m), account=account), 'pytd': _cost_terms(data, _window(py, m), account=account),
                                                      'var': Fx('{ytd}-{pytd}', lambda r, tt: (r['ytd'] or 0) - (r['pytd'] or 0))})
    mov = Table('moves', 'Largest movements on the prior month, all departments (SLE)', [('cur', label_of(p), 'num'), ('prior', label_of(pm), 'num'), ('chg', 'Change', 'num')], 'Account')
    for (natural, name), _ in sorted(movement.items(), key=lambda kv: -abs(kv[1][0] - kv[1][1]))[:15]:
        mov.add('%s %s' % (natural, name), {'cur': _cost_terms(data, (p, p), natural=natural), 'prior': _cost_terms(data, (pm, pm), natural=natural),
                                           'chg': Fx('{cur}-{prior}', lambda r, tt: (r['cur'] or 0) - (r['prior'] or 0))})
    charts = [chart('bar', 'Expenditure by department, year to date', [r['label'] for r in dept_t.rows[:-1]], [('YTD %d' % y, [r['cells']['ytd'] for r in dept_t.rows[:-1]])])]
    return Report('expenditure', 'Expenditure analysis', [dept_t, sub_t, top.resolve(data), mov.resolve(data)], charts)


def staff_costs(data, y, m, **_):
    py = y - 1
    cols = [(s, s, 'num') for s in STAFF_TYPES] + [('tot', 'Total YTD %d' % y, 'num'), ('pytd', 'Total YTD %d' % py, 'num'), ('var', 'Change', 'num'), ('share', 'Share of staff cost', 'pct')]
    t = Table('staff', 'Staff costs by department, year to date (SLE)', cols, 'Department', 'Uses accounts mapped to staff cost types on the Mappings page.')
    depts = sorted({r['dept'] for r in data.rows['gl'] if r['staff'] != UNMAPPED and r['stmt'] == 'IS'})
    ids = []
    for i, d in enumerate(depts):
        cells: dict[str, Any] = {s: [T(_window(y, m), 1, closing=0, stmt='IS', dept=d, staff=s)] for s in STAFF_TYPES}
        cells['tot'] = Fx('SUM(%s)' % ','.join('{%s}' % s for s in STAFF_TYPES), lambda r, tt: sum(r[s] or 0 for s in STAFF_TYPES))
        cells['pytd'] = [T(_window(py, m), 1, closing=0, stmt='IS', dept=d, staff=s) for s in STAFF_TYPES]
        cells['var'] = Fx('{tot}-{pytd}', lambda r, tt: (r['tot'] or 0) - (r['pytd'] or 0))
        cells['share'] = Fx('IFERROR({tot}/{total:tot},"")', lambda r, tt: ratio(r['tot'], tt('total', 'tot')))
        ids.append(t.add(d, cells, rid='d%d' % i))
    cells: dict[str, Any] = {k: SumRows(ids) for k, _, _ in cols if k != 'share'} | {'var': Fx('{tot}-{pytd}', lambda r, tt: (r['tot'] or 0) - (r['pytd'] or 0)),
                                                                      'share': Fx('IFERROR({tot}/{total:tot},"")', lambda r, tt: ratio(r['tot'], tt('total', 'tot')))}
    t.add('Total staff costs', cells, 'total', rid='total')
    t.resolve(data)
    notes = [] if depts else ['No accounts are mapped to staff cost types yet. Open Mappings, choose Staff cost types, and confirm the suggestions.']
    charts = [chart('bar', 'Staff cost by department and type', [r['label'] for r in t.rows[:-1]], [(s, [r['cells'][s] for r in t.rows[:-1]]) for s in STAFF_TYPES], stacked=True)] if depts else []
    return Report('staff', 'Staff cost analysis', [t], charts, notes)


def ageing(ledger, kind, asof):
    buckets = ['Not yet due', '1-30 days', '31-60 days', '61-90 days', 'Over 90 days']
    per_party = defaultdict(lambda: [0.0] * 5)
    for party, due, ccy, remaining, lcy in ledger.open_items[kind]:
        try:
            days = (asof - dt.date.fromisoformat(due)).days
        except ValueError:
            days = 0
        i = 0 if days <= 0 else 1 if days <= 30 else 2 if days <= 60 else 3 if days <= 90 else 4
        per_party[party][i] += float(lcy)
    return buckets, per_party


def working_capital(data, y, m, **_):
    p, pe = y * 100 + m, (y - 1) * 100 + 12
    t = Table('wc', 'Working capital and statutory balances (SLE)', [('cur', 'At %s' % label_of(p), 'num'), ('prev', 'At 31 Dec %d' % (y - 1), 'num'), ('mov', 'Movement', 'num')], 'Balance',
              'Receivables are shown as debit balances; all other lines as credit balances (liabilities positive). Mapped on the Mappings page.')
    for i, (label, sign) in enumerate(WC_LABELS.items()):
        t.add(label, {'cur': [T((None, p), sign, stmt='BS', wc=label)], 'prev': [T((None, pe), sign, stmt='BS', wc=label)], 'mov': Fx('{cur}-{prev}', lambda r, tt: (r['cur'] or 0) - (r['prev'] or 0))}, rid='w%d' % i)
    tables = [t.resolve(data)]
    ledger = data.ledger
    asof = ledger.export_date or month_end(p)
    notes = []
    for kind, title, names in (('customer', 'Receivables ageing', ledger.customer_names), ('vendor', 'Payables ageing', ledger.vendor_names)):
        if not ledger.open_items[kind]:
            notes.append('%s needs the %s ledger entries export with due dates and remaining amounts.' % (title, kind))
            continue
        buckets, per_party = ageing(ledger, kind, asof)
        cols = [('b%d' % i, b, 'num') for i, b in enumerate(buckets)] + [('tot', 'Total', 'num')]
        a = Table('age_' + kind, '%s as at %s (SLE equivalent)' % (title, asof.isoformat()), cols, 'Largest balances',
                  'Open items at export time, aged from due date. Remaining amounts are as at the export date, so this is not a historical ageing.')
        tot_fx = Fx('SUM(%s)' % ','.join('{b%d}' % k for k in range(5)), lambda r, tt: sum(r['b%d' % k] or 0 for k in range(5)))
        ranked = sorted(per_party.items(), key=lambda kv: -abs(sum(kv[1])))
        ids = [a.add('%s %s' % (party, names.get(party, '')), {**{'b%d' % k: v[k] for k in range(5)}, 'tot': tot_fx}, rid='p%d' % i) for i, (party, v) in enumerate(ranked[:10])]
        rest = [sum(v[k] for _, v in ranked[10:]) for k in range(5)]
        ids.append(a.add('All other parties', {**{'b%d' % k: rest[k] for k in range(5)}, 'tot': tot_fx}, rid='rest'))
        a.add('Total', {**{'b%d' % k: SumRows(ids) for k in range(5)}, 'tot': tot_fx}, 'total', rid='grand')
        tables.append(a.resolve(data))
    return Report('working_capital', 'Working capital', tables, notes=notes)


def fixed_assets(data, y, m, **_):
    ledger, p = data.ledger, y * 100 + m
    pe = (y - 1) * 100 + 12
    cols = [('cost', 'Cost', 'num'), ('acc', 'Accumulated depreciation', 'num'), ('nbv', 'Net book value', 'num'), ('add', 'Additions YTD', 'num'),
            ('dep', 'Depreciation YTD', 'num'), ('nbvp', 'NBV at 31 Dec %d' % (y - 1), 'num')]
    t = Table('fa', 'Fixed asset register by class (SLE)', cols, 'Asset class',
              'From the fixed asset ledger entries. Additions are acquisition postings in the year; disposals appear as negative cost.')
    classes = sorted({c for c, _, _ in ledger.fa})
    def s(cls, kind, lo, hi):
        return float(sum(v for (c, k, per), v in ledger.fa.items() if c == cls and k == kind and lo <= per <= hi))
    nbv = Fx('{cost}+{acc}', lambda r, tt: (r['cost'] or 0) + (r['acc'] or 0))
    ids = [t.add(cls, {'cost': s(cls, 'cost', 0, p), 'acc': s(cls, 'acc', 0, p), 'nbv': nbv, 'add': s(cls, 'cost', y * 100 + 1, p),
                       'dep': s(cls, 'acc', y * 100 + 1, p), 'nbvp': s(cls, 'cost', 0, pe) + s(cls, 'acc', 0, pe)}, rid='c%d' % i) for i, cls in enumerate(classes)]
    t.add('Total fixed assets', {k: SumRows(ids) for k in ('cost', 'acc', 'add', 'dep', 'nbvp')} | {'nbv': nbv}, 'total', rid='tot')
    g = Table('fagl', 'Capital work in progress and reconciliation to the general ledger (SLE)', [('cur', 'At %s' % label_of(p), 'num'), ('prev', 'At 31 Dec %d' % (y - 1), 'num')], 'Item',
              'General ledger accounts are mapped to fixed asset roles on the Mappings page.')
    def gl(role):
        return {'cur': [T((None, p), 1, stmt='BS', fa=role)], 'prev': [T((None, pe), 1, stmt='BS', fa=role)]}
    g.add('Capital work in progress (general ledger)', gl('Capital work in progress'), rid='cwip')
    g.add('Fixed asset cost per general ledger', gl('Cost'), rid='glcost')
    g.add('Accumulated depreciation per general ledger', gl('Accumulated depreciation'), rid='glacc')
    g.add('Cost per fixed asset register', {'cur': s_total(ledger, 'cost', 0, p), 'prev': s_total(ledger, 'cost', 0, pe)}, rid='regcost')
    g.add('Register cost less general ledger cost (should be zero)', {k: Fx('{regcost:%s}-{glcost:%s}' % (k, k), (lambda kk: lambda r, tt: (tt('regcost', kk) or 0) - (tt('glcost', kk) or 0))(k)) for k in ('cur', 'prev')}, 'total', rid='diff')
    notes = []
    if not classes:
        notes.append('Fixed asset analysis needs the Fixed Asset Ledger Entries and Fixed Assets exports.')
    if ledger.fa_other_types:
        notes.append('Other fixed asset posting types are not shown: ' + ', '.join('%s (%d)' % kv for kv in sorted(ledger.fa_other_types.items())) + '.')
    return Report('fixed_assets', 'Fixed assets', [t.resolve(data), g.resolve(data)], notes=notes)


def s_total(ledger, kind, lo, hi):
    return float(sum(v for (c, k, per), v in ledger.fa.items() if k == kind and lo <= per <= hi))


def fx_report(data, y, m, **_):
    ledger, p = data.ledger, y * 100 + m
    cols = [('m%d' % i, MONTHS[i - 1], 'num') for i in range(1, m + 1)] + [('ytd', 'YTD %d' % y, 'num'), ('pytd', 'YTD %d' % (y - 1), 'num')]
    t = Table('fxpl', 'Exchange gains and (losses) in the income statement (SLE)', cols, 'Account', 'Gains are positive, losses negative. Accounts are mapped on the Mappings page.')
    accounts = sorted({(r['natural'], r['name']) for r in data.rows['gl'] if r['fx'] != UNMAPPED and r['stmt'] == 'IS'})
    ids = []
    for i, (nat, name) in enumerate(accounts):
        cells = {'m%d' % k: [T((y * 100 + k,) * 2, -1, closing=0, stmt='IS', natural=nat)] for k in range(1, m + 1)}
        cells.update(ytd=[T(_window(y, m), -1, closing=0, stmt='IS', natural=nat)], pytd=[T(_window(y - 1, m), -1, closing=0, stmt='IS', natural=nat)])
        ids.append(t.add('%s %s' % (nat, name), cells, rid='a%d' % i))
    t.add('Net exchange gain / (loss)', {k: SumRows(ids) for k, _, _ in cols}, 'total', rid='tot')
    tables = [t.resolve(data)]
    # Exposure on USD balances at the latest rate on or before month end.
    asof = month_end(p).isoformat()
    rates = sorted((d, r) for d, c, r in ledger.fx_rates if c == 'USD' and d <= asof)
    rate = rates[-1][1] if rates else None
    usd_bank = sum(float(v[0]) for (b, per), v in ledger.bank.items() if ledger.bank_ccy.get(b) == 'USD' and per <= p)
    usd_bank_lcy = sum(float(v[1]) for (b, per), v in ledger.bank.items() if ledger.bank_ccy.get(b) == 'USD' and per <= p)
    def open_usd(kind):
        items = [i for i in ledger.open_items[kind] if i[2] == 'USD']
        return float(sum(i[3] for i in items)), float(sum(i[4] for i in items))
    cust, cust_l = open_usd('customer')
    vend, vend_l = open_usd('vendor')
    e = Table('fxexp', 'Exposure on USD balances', [('usd', 'USD', 'num'), ('lcy', 'Carrying amount (SLE)', 'num'), ('reval', 'At latest rate (SLE)', 'num'), ('gap', 'Unrealised gain / (loss) if revalued', 'num')], 'Balance',
              'Latest USD rate on or before %s: %s. Open receivables and payables are at the export date. Carrying amounts are the ledger values at posting.' % (asof, '%.4f' % rate if rate else 'not supplied (export Currency Exchange Rates)'))
    gap = Fx('IF({reval}="","",{reval}-{lcy})', lambda r, tt: (r['reval'] - r['lcy']) if r['reval'] is not None and r['lcy'] is not None else None)
    ids = []
    for label, usd, lcy in (('USD bank accounts', usd_bank, usd_bank_lcy), ('USD customer balances (receivable)', cust, cust_l), ('USD vendor balances (payable, negative)', vend, vend_l)):
        ids.append(e.add(label, {'usd': usd, 'lcy': lcy, 'reval': usd * rate if rate else None, 'gap': gap}))
    e.add('Net USD exposure', {k: SumRows(ids) for k in ('usd', 'lcy', 'reval')} | {'gap': gap}, 'total', rid='net')
    e.add('Sensitivity: gain if the Leone weakens 10% against the USD (not a forecast)', {'gap': Fx('{net:reval}*0.1', lambda r, tt: mul(tt('net', 'reval'), 0.1))})
    tables.append(e.resolve(data))
    notes = []
    if not ledger.bank and not ledger.open_items['customer']:
        notes.append('USD exposure needs bank ledger entries, customer ledger entries and vendor ledger entries exports.')
    return Report('fx', 'Exchange gains and losses', tables, notes=notes)


REPORTS = [('income_statement', 'Income statement', income_statement), ('balance_sheet', 'Balance sheet', balance_sheet),
           ('cash_flow', 'Cash flow and bank balances', cash_flow), ('revenue', 'Revenue analysis', revenue_analysis),
           ('expenditure', 'Expenditure analysis', expenditure_analysis), ('staff', 'Staff cost analysis', staff_costs),
           ('working_capital', 'Working capital', working_capital), ('fixed_assets', 'Fixed assets', fixed_assets),
           ('fx', 'Exchange gains and losses', fx_report)]


# --------------------------------------------------------------------------------------
# EXCO summary and commentary
# --------------------------------------------------------------------------------------

def exco_summary(data, y, m):
    py, p, pe = y - 1, y * 100 + m, (y - 1) * 100 + 12
    has_budget = bool(data.rows['budget'])
    days = (month_end(p) - dt.date(y, 1, 1)).days + 1
    cols = [('cur', 'Current', 'num'), ('prior', 'Comparison', 'num'), ('chg', 'Change', 'num'), ('chgp', 'Change %', 'pct')]
    if has_budget:
        cols += [('bud', 'Budget YTD', 'num'), ('bvar', 'Actual vs budget', 'num')]
    t = Table('exco', 'Financial summary (SLE)', cols, 'Measure',
              'Performance lines are %s to %s against the same months of %d. Position lines are at %s against 31 December %d.%s' % (
                  'year to date', label_of(p), py, label_of(p), py, '' if has_budget else ' Budget not supplied.'))
    chg = Fx('{cur}-{prior}', lambda r, tt: None if r['cur'] is None or r['prior'] is None else r['cur'] - r['prior'])
    chgp = Fx('IFERROR({chg}/ABS({prior}),"")', lambda r, tt: ratio(r['chg'], abs(r['prior'])) if r['prior'] else None)
    bvar = Fx('{cur}-{bud}', lambda r, tt: None if r['cur'] is None or r['bud'] is None else r['cur'] - r['bud'])
    def flow(label, terms, rid):
        cells = {'cur': terms(_window(y, m), 'gl'), 'prior': terms(_window(py, m), 'gl'), 'chg': chg, 'chgp': chgp}
        if has_budget:
            cells |= {'bud': terms(_window(y, m), 'budget'), 'bvar': bvar}
        t.add(label, cells, rid=rid)
    t.add('Performance, year to date', kind='header')
    flow('Revenue', lambda w, src: [T(w, -1, src=src, closing=0, stmt='IS', cat='Income')], 'rev')
    flow('Expenditure', lambda w, src: _cost_terms(data, w, src=src), 'exp')
    keys = ['cur', 'prior'] + (['bud'] if has_budget else [])
    t.add('Surplus / (deficit)', {k: SumRows(['rev'], ['exp']) for k in keys} | {'chg': chg, 'chgp': chgp} | ({'bvar': bvar} if has_budget else {}), 'total', rid='sur')
    for rid, label, num, den in (('margin', 'Surplus margin (surplus / revenue)', 'sur', 'rev'), ('cti', 'Cost-to-income ratio (expenditure / revenue)', 'exp', 'rev')):
        t.add(label, {k: Fx('IFERROR({%s:%s}/{%s:%s},"")' % (num, k, den, k), (lambda kk, n, d: lambda r, tt: ratio(tt(n, kk), tt(d, kk)))(k, num, den)) for k in ('cur', 'prior')}, rid=rid)
        t.byid[rid]['fmt'] = 'pct'
    t.add('Position, at month end', kind='header')
    def stock(label, role_crit, sign, rid):
        t.add(label, {'cur': [T((None, p), sign, stmt='BS', **role_crit)], 'prior': [T((None, pe), sign, stmt='BS', **role_crit)], 'chg': chg, 'chgp': chgp}, rid=rid)
    stock('Cash and bank', {'cf': 'Cash and bank'}, 1, 'cash')
    stock('Receivables', {'wc': 'Receivables'}, 1, 'rec')
    stock('Payables', {'wc': 'Payables'}, -1, 'pay')
    t.add('Months of year-to-date expenditure covered by cash', {'cur': Fx('IFERROR({cash:cur}/({exp:cur}/%d),"")' % m, lambda r, tt: ratio(tt('cash', 'cur'), (tt('exp', 'cur') or 0) / m))}, rid='cover')
    t.add('Receivable days (receivables / year-to-date revenue x %d days)' % days, {'cur': Fx('IFERROR({rec:cur}/{rev:cur}*%d,"")' % days, lambda r, tt: mul(ratio(tt('rec', 'cur'), tt('rev', 'cur')), days))}, rid='days')
    for rid in ('cover', 'days'):
        t.byid[rid]['fmt'] = 'dec'
    return t.resolve(data)


def fmt_m(value):
    return '{:,.0f}'.format(value) if abs(value) < 1e6 else '{:,.1f} million'.format(value / 1e6) if abs(value) < 1e9 else '{:,.2f} billion'.format(value / 1e9)


def commentary(data, y, m, exceptions):
    """Plain-language points generated only from the loaded figures."""
    p, py = y * 100 + m, y - 1
    ytd, pytd = _window(y, m), _window(py, m)
    rev = data.value([T(ytd, -1, closing=0, stmt='IS', cat='Income')])
    rev0 = data.value([T(pytd, -1, closing=0, stmt='IS', cat='Income')])
    exp = data.value(_cost_terms(data, ytd))
    exp0 = data.value(_cost_terms(data, pytd))
    points = []
    def pct(a, b):
        return ' (%+.1f%% on %d)' % ((a - b) / abs(b) * 100, py) if b else ' (no %d comparison loaded)' % py
    points.append(('Performance', 'Revenue for %s %d year to date is SLE %s%s; expenditure is SLE %s%s, giving a %s of SLE %s.' % (
        MONTHS[m - 1], y, fmt_m(rev), pct(rev, rev0), fmt_m(exp), pct(exp, exp0), 'surplus' if rev >= exp else 'deficit', fmt_m(abs(rev - exp)))))
    streams = {}
    for s in STREAMS + [UNMAPPED]:
        cur = data.value([T(ytd, -1, closing=0, stmt='IS', cat='Income', stream=s)])
        old = data.value([T(pytd, -1, closing=0, stmt='IS', cat='Income', stream=s)])
        streams[s] = (cur, old)
    mapped = {s: v for s, v in streams.items() if s != UNMAPPED}
    if sum(v[0] for v in mapped.values()):
        big = max(mapped, key=lambda s: mapped[s][0])
        mover = max(mapped, key=lambda s: abs(mapped[s][0] - mapped[s][1]))
        points.append(('Driver', '%s is the largest revenue stream at %.0f%% of year-to-date revenue; the biggest change on last year is %s (%s SLE %s).' % (
            big, mapped[big][0] / rev * 100 if rev else 0, mover, 'up' if mapped[mover][0] >= mapped[mover][1] else 'down', fmt_m(abs(mapped[mover][0] - mapped[mover][1])))))
    else:
        points.append(('Driver', 'Revenue streams cannot be analysed until income accounts are mapped to streams (Mappings page).'))
    depts = sorted({r['dept'] for r in data.rows['gl'] if r['stmt'] == 'IS' and r['cat'].lower() in ('expense', 'expenses', 'cost of goods sold')})
    moves = []
    for d in depts:
        cur = data.value(_cost_terms(data, ytd, dept=d))
        old = data.value(_cost_terms(data, pytd, dept=d))
        moves.append((cur - old, d, cur))
    if moves:
        moves.sort(reverse=True)
        points.append(('Driver', 'Cost is led by %s (SLE %s); the largest increase on last year is %s (SLE %s).' % (
            max(moves, key=lambda x: x[2])[1], fmt_m(max(moves, key=lambda x: x[2])[2]), moves[0][1], fmt_m(moves[0][0]))))
    cash = data.value([T((None, p), 1, stmt='BS', cf='Cash and bank')])
    cash0 = data.value([T((None, (py * 100 + 12)), 1, stmt='BS', cf='Cash and bank')])
    if cash or cash0:
        cover = cash / (exp / m) if exp else None
        points.append(('Driver', 'Cash and bank stand at SLE %s, %s SLE %s since 31 December %d%s.' % (
            fmt_m(cash), 'up' if cash >= cash0 else 'down', fmt_m(abs(cash - cash0)), py, '; this covers about %.1f months of current expenditure' % cover if cover else '')))
    rec = data.value([T((None, p), 1, stmt='BS', wc='Receivables')])
    if rec:
        days = rec / rev * ((month_end(p) - dt.date(y, 1, 1)).days + 1) if rev else None
        points.append(('Risk', 'Receivables are SLE %s%s. Collection is a priority if this is rising faster than revenue.' % (fmt_m(rec), ' (about %.0f days of revenue)' % days if days else '')))
    top = sorted(((-float(v), c) for (c, per), v in data.ledger.revenue_by_customer.items() if ytd[0] <= per <= ytd[1]), reverse=True)
    totals = defaultdict(float)
    for amount, c in top:
        totals[c] += amount
    if totals and rev:
        c = max(totals, key=lambda name: totals[name])
        points.append(('Risk', 'The largest customer (%s) accounts for %.0f%% of year-to-date revenue.' % (data.ledger.customer_names.get(c, c), totals[c] / rev * 100)))
    serious = [e for e in exceptions if e['severity'] == 'high']
    if serious:
        points.append(('Risk', '%d high-priority data exceptions remain (see Data checks); figures should be treated as provisional until cleared.' % len(serious)))
    decisions = []
    if moves and moves[0][0] > 0:
        decisions.append('review the cost growth in %s' % moves[0][1])
    if rec:
        decisions.append('agree a collection plan for receivables')
    if serious:
        decisions.append('instruct Finance to clear the high-priority data exceptions')
    if decisions:
        points.append(('Decision', 'EXCO may wish to ' + '; '.join(decisions) + '.'))
    return points[:8]


# --------------------------------------------------------------------------------------
# Data checks
# --------------------------------------------------------------------------------------

def latest_complete_month(ledger):
    periods = sorted({p for (p, a, c) in ledger.agg if c == 0})
    if not periods:
        return None
    cutoff = ledger.export_date or dt.date.today()
    complete = [p for p in periods if month_end(p) < cutoff]
    return complete[-1] if complete else None


def exceptions(ledger, maps, y=None, m=None, unconfirmed=0):
    out = []
    def add(severity, check, detail, count=None, amount=None, rows=None):
        out.append({'severity': severity, 'check': check, 'detail': detail, 'count': count, 'amount': amount, 'rows': rows or []})
    if not ledger.entries:
        add('high', 'Ledger entries', 'No general ledger entries are loaded.')
        return out
    if abs(ledger.total) <= BALANCE_TOLERANCE:
        add('ok', 'Ledger balances overall', 'Debits and credits net to %s across %d loaded entries.' % (ledger.total.quantize(Decimal('0.01')), ledger.entries))
    else:
        add('high', 'Ledger does not balance overall', 'Loaded entries net to SLE %s. The export is probably missing earlier history or some entries; balance sheet figures are unreliable until the full ledger is loaded.' % '{:,.2f}'.format(ledger.total), amount=float(ledger.total))
    if ledger.has_txn:
        bad = [(t, v) for t, v in ledger.txn.items() if abs(v) > BALANCE_TOLERANCE]
        if bad:
            bad.sort(key=lambda kv: -abs(kv[1]))
            add('high', 'Transactions that do not balance', '%d of %d transactions do not net to zero.' % (len(bad), ledger.txn_count), len(bad), rows=[('Transaction %s' % t, float(v)) for t, v in bad[:20]])
        else:
            add('ok', 'Transactions balance', 'All %d transactions net to zero.' % ledger.txn_count)
    else:
        add('medium', 'Transaction balance not checked', 'Entries carry no Transaction_No field, so balance by transaction cannot be tested.')
    complete = latest_complete_month(ledger)
    add('info', 'Latest complete month', ('%s (a month is complete when it ended before the export date).' % label_of(complete)) if complete else 'No complete month is loaded.')
    if ledger.closing_missing:
        add('medium', 'Closing-date entries', 'Entries lack the Posting_Date_Is_Closing flag, so year-end closing entries cannot be excluded from the income statement.')
    # Accounts
    if ledger.unknown_accounts:
        add('high', 'Postings to accounts not in the chart of accounts', '%d accounts have postings but are not in the Chart of Accounts export.' % len(ledger.unknown_accounts), sum(ledger.unknown_accounts.values()),
            rows=[(a, n) for a, n in sorted(ledger.unknown_accounts.items(), key=lambda kv: -kv[1])[:20]])
    totals_posted = [(a, n) for a, n in ledger.total_postings.items() if a in ledger.accounts and not ledger.accounts[a].posting]
    if totals_posted:
        add('medium', 'Postings to Total/Heading accounts', 'These accounts are excluded from every report to avoid double counting.', len(totals_posted), rows=totals_posted[:20])
    bad_prefix = defaultdict(int)
    for account, n in ledger.total_postings.items():
        prefix = prefix_of(account)
        if prefix != BALANCE_SHEET_PREFIX and prefix not in DEPARTMENTS:
            bad_prefix[prefix or '(none)'] += n
    if bad_prefix:
        add('high', 'Postings to a prefix not in the department list', 'Prefixes %s are not departments; they are shown as "Unlisted prefix" in the reports.' % ', '.join(sorted(bad_prefix)), sum(bad_prefix.values()), rows=sorted(bad_prefix.items()))
    # Unexpected signs on cumulative balances and year-to-date movement.
    balances = defaultdict(float)
    for (period, account, closing), amount in ledger.agg.items():
        info = ledger.accounts.get(account)
        if info is None or not info.posting:
            continue
        if info.stmt == 'BS':
            balances[account] += float(amount)
        elif y is not None and period // 100 == y and not closing and period % 100 <= (m or 12):
            balances[account] += float(amount)
    odd = []
    for account, value in balances.items():
        info = ledger.accounts[account]
        if abs(value) < 1:
            continue
        name = info.name.lower()
        contra = any(w in name for w in ('accumulated', 'provision', 'allowance', 'doubtful', 'contra'))
        if info.kind == 'asset' and value < 0 and not contra or info.kind == 'liability' and value > 0 or info.kind == 'income' and value > 0 or info.kind == 'cost' and value < 0:
            odd.append((account + ' ' + info.name, value))
    if odd:
        odd.sort(key=lambda kv: -abs(kv[1]))
        add('medium', 'Balances with an unexpected sign', 'Assets in credit, liabilities in debit, income in debit or expenses in credit (contra accounts such as accumulated depreciation and provisions are excluded). Income statement accounts use year-to-date movement.', len(odd), rows=odd[:25])
    if ledger.round_journals:
        add('medium', 'Large round-sum journals', 'Manual postings (no customer, vendor, bank or asset source) of at least SLE %s that are exact multiples of SLE %s.' % ('{:,.0f}'.format(ROUND_MIN), '{:,.0f}'.format(ROUND_UNIT)), len(ledger.round_journals),
            rows=[('%s · %s · %s %s' % (d, a, doc, desc[:40]), float(v)) for d, a, v, doc, desc, _ in ledger.round_journals[:20]])
    catch = {nat for nat, label in maps.get('catch', {}).items()}
    big_catch = [item for item in ledger.large if natural_of(item[1]) in catch]
    if big_catch:
        add('medium', 'Large postings to catch-all accounts', 'Postings of at least SLE %s to accounts flagged as catch-all on the Mappings page.' % '{:,.0f}'.format(LARGE_MIN), len(big_catch),
            rows=[('%s · %s · %s %s' % (d, a, doc, desc[:40]), float(v)) for d, a, v, doc, desc, _ in big_catch[:20]])
    elif not catch:
        add('medium', 'Catch-all accounts not defined', 'Flag catch-all accounts (for example sundry or suspense) on the Mappings page so large postings to them can be tested.')
    # Mappings
    if y is not None:
        income_accounts = {a.natural for a in ledger.accounts.values() if a.kind == 'income' and a.posting}
        unmapped = sorted(n for n in income_accounts if n not in maps.get('stream', {}))
        if unmapped:
            add('high', 'Income accounts without a revenue stream', 'Unmapped income appears under "(unmapped)" in the revenue analysis.', len(unmapped), rows=[(n, 0) for n in unmapped[:25]])
    if not any(maps.get(g) for g in ('cf', 'wc')):
        add('high', 'Working capital and cash flow mappings missing', 'Open Mappings to classify cash, working capital, statutory and fixed asset accounts.')
    if unconfirmed:
        add('medium', 'Unconfirmed mappings', '%d account mappings were pre-filled from account names and have not been confirmed. Reports use them until you change them.' % unconfirmed, unconfirmed)
    # Missing supporting exports
    for name, need in (('gl_budget_entries', 'budget comparison'), ('bank_ledger_entries', 'bank balances by currency'), ('customer_ledger_entries', 'receivables ageing'),
                       ('vendor_ledger_entries', 'payables ageing'), ('fa_ledger_entries', 'fixed asset register'), ('fixed_assets', 'fixed asset classes'), ('currency_exchange_rates', 'USD exposure at current rates')):
        if name not in ledger.datasets or not ledger.datasets[name]:
            add('info', 'Export not loaded: %s' % name, 'Needed for %s.' % need)
    if ledger.budget:
        income_budget = sum(float(v) for (p, a), v in ledger.budget.items() if (ledger.accounts.get(a) and ledger.accounts[a].kind == 'income'))
        if income_budget > 0:
            add('medium', 'Budget sign convention', 'Budgeted income is net debit. The workspace assumes budgets use the ledger convention (income negative); check the budget export.')
    return out


def exco_charts(data, y, m, revenue_report, expenditure_report):
    months = months_to(y, m)
    revenue = [data.value([T((p, p), -1, closing=0, stmt='IS', cat='Income')]) for p in months]
    cost = [data.value(_cost_terms(data, (p, p))) for p in months]
    mix = next((c for c in revenue_report.charts if c['kind'] == 'pie'), chart('pie', 'Revenue mix, year to date', [], []))
    dept = next((c for c in expenditure_report.charts), chart('bar', 'Cost by department, year to date', [], []))
    return [dict(mix, title='Revenue mix'), chart('bar', 'Monthly revenue and cost', [MONTHS[i - 1] for i in range(1, m + 1)], [('Revenue', revenue), ('Expenditure', cost)]),
            dict(dept, title='Cost by department, year to date')]


def assumptions(maps_confirmed):
    return [
        'Amounts are in Sierra Leone Leones (SLE). Debits are positive and credits negative in the ledger; income, liabilities, equity and surplus are shown positive in the reports.',
        'The financial year runs from January to December. Year-to-date means January to the reporting month. The default reporting month is the latest complete month: the latest month with postings that ended before the export date.',
        'Departments come from the account prefix (letter), using the department list supplied. Prefix 0 is the balance sheet. Prefixes not in the list appear as "Unlisted prefix".',
        'The ledger is joined to the chart of accounts on the full account number. Total, Heading and Begin/End-Total accounts are excluded to avoid double counting. Accounts missing from the chart are treated as income statement accounts unless the prefix is 0, and are flagged.',
        'Income statement movements exclude closing-date entries. Balance sheet balances are the cumulative total of all loaded entries (including closing entries) up to the date; they are complete only when the loaded history starts at the first ledger entry or an opening-balance entry.',
        'Equity on the balance sheet includes the surplus for the current year to date and any earlier income statement results not yet closed to equity, so that assets equal liabilities plus equity when the ledger balances.',
        'Revenue streams, staff cost types, working capital and statutory balances, cash flow classes, fixed asset roles, exchange gain/loss accounts and catch-all accounts come from the Mappings page, by natural (six-digit) account. Mappings pre-filled from account names are suggestions until confirmed.',
        'The cash flow statement is the indirect method derived from the movement in classified ledger accounts. Non-cash charges are added back and the same amount is removed from investing movements. Unclassified accounts are shown separately.',
        'Budgets, where supplied, follow the ledger sign convention (income negative).',
        'Receivables and payables ageing uses open ledger entries as at the export date, aged from their due date, in SLE equivalents. Amounts are not revalued.',
        'Bank balances come from the bank account ledger entries; USD balances are shown in USD with the SLE equivalent recorded at posting. USD exposure is revalued at the latest exchange rate on or before month end if rates are supplied.',
        'Data check thresholds: a round-sum journal is a manual posting of at least SLE 1,000,000 that is an exact multiple of SLE 100,000; a large posting is at least SLE 10,000,000.',
    ]


# Name-based suggestions for the Mappings page. They are only a starting point and stay unconfirmed until saved.
SUGGEST = {
    'stream': [('Marine charges', ('marine', 'pilot', 'tug', 'berth', 'vessel', 'light dues', 'harbour dues', 'port dues', 'anchorage', 'mooring')),
               ('Concession income', ('concession', 'royalt', 'licence fee', 'license fee')),
               ('Rent', ('rent', 'lease')),
               ('Non-operating income', ('interest', 'exchange gain', 'gain on', 'dividend', 'grant', 'sundry income', 'fair value')),
               ('Cargo and other services', ('cargo', 'wharfage', 'storage', 'ferry', 'ferries', 'service', 'handling', 'fee'))],
    'staff': [('End of service benefits', ('end of service', 'gratuity', 'severance', 'eosb')),
              ('Contract workers', ('contract', 'casual', 'temporary', 'outsourc')),
              ('Allowances', ('allowance', 'bonus', 'overtime', 'housing', 'transport', 'medical')),
              ('Salaries', ('salar', 'wage', 'basic pay'))],
    'wc': [('Withholding tax', ('withholding', 'wht')), ('Corporation tax', ('corporation tax', 'income tax')), ('NASSIT', ('nassit',)), ('PAYE', ('paye',)), ('GST', ('gst',)),
           ('Deferred income', ('deferred income', 'income received in advance', 'unearned')), ('Provisions', ('provision',)), ('Accruals', ('accrual', 'accrued')),
           ('Payables', ('payable', 'creditor')), ('Receivables', ('receivable', 'debtor'))],
    'cf': [('Cash and bank', ('bank', 'cash')), ('Non-cash', ('depreciation', 'amortis', 'impairment')),
           ('Investing', ('fixed asset', 'property', 'plant', 'equipment', 'vehicle', 'building', 'vessel', 'work in progress', 'cwip', 'intangible')),
           ('Financing', ('loan', 'borrowing', 'share capital', 'reserve', 'grant', 'retained', 'accumulated surplus')),
           ('Operating', ('receivable', 'payable', 'inventor', 'stock', 'prepay', 'accru', 'provision', 'tax', 'deferred', 'deposit', 'paye', 'nassit', 'gst', 'withholding'))],
    'fa': [('Capital work in progress', ('work in progress', 'wip', 'cwip')), ('Accumulated depreciation', ('accumulated dep', 'accum dep', 'acc. dep')),
           ('Cost', ('property', 'plant', 'equipment', 'vehicle', 'building', 'land', 'vessel', 'furniture', 'fixed asset', 'cost'))],
    'fx': [('Exchange gain/loss', ('exchange',))],
    'catch': [('Catch-all', ('sundry', 'miscellaneous', 'suspense', 'clearing', 'unallocated', 'other'))],
}


def suggest(group, account):
    """Suggested label for an account, or None."""
    name = account.name.lower()
    if group == 'cf' and account.stmt == 'IS':
        return 'Non-cash' if any(w in name for w in ('depreciation', 'amortis', 'impairment')) else None
    if group == 'cf' and 'accumulated' in name and 'surplus' not in name:
        return 'Investing'
    for label, words in SUGGEST[group]:
        if any(w in name for w in words):
            return label
    return None


def eligible(group, account):
    stmt = GROUPS[group][1]
    return account.posting and (stmt is None or account.stmt == stmt) and not (group == 'stream' and account.kind != 'income')


# --------------------------------------------------------------------------------------
# Compact JSON form of the ledger, so a published snapshot is read from the database once
# --------------------------------------------------------------------------------------

def ledger_to_json(ledger):
    s = str
    return {
        'accounts': [[a.no, a.name, a.stmt, a.cat, a.sub, a.typ, a.known] for a in ledger.accounts.values()],
        'agg': [[p, a, c, s(v)] for (p, a, c), v in ledger.agg.items()],
        'budget': [[p, a, s(v)] for (p, a), v in ledger.budget.items()],
        'total': s(ledger.total), 'entries': ledger.entries, 'txn': {t: s(v) for t, v in ledger.txn.items()}, 'txn_count': ledger.txn_count,
        'has_txn': ledger.has_txn,
        'round_journals': [[d, a, s(v), doc, desc, t] for d, a, v, doc, desc, t in ledger.round_journals[:200]],
        'large': [[d, a, s(v), doc, desc, t] for d, a, v, doc, desc, t in ledger.large[:2000]],
        'unknown_accounts': dict(ledger.unknown_accounts), 'total_postings': dict(ledger.total_postings),
        'revenue_by_customer': [[c, p, s(v)] for (c, p), v in ledger.revenue_by_customer.items()],
        'customer_names': ledger.customer_names, 'vendor_names': ledger.vendor_names, 'bank_names': ledger.bank_names, 'bank_ccy': ledger.bank_ccy,
        'bank': [[b, p, s(v[0]), s(v[1])] for (b, p), v in ledger.bank.items()],
        'open_items': {k: [[party, due, ccy, s(r), s(l)] for party, due, ccy, r, l in items] for k, items in ledger.open_items.items()},
        'fa': [[c, k, p, s(v)] for (c, k, p), v in ledger.fa.items()], 'fa_other_types': dict(ledger.fa_other_types),
        'fx_rates': ledger.fx_rates, 'closing_missing': ledger.closing_missing, 'datasets': ledger.datasets, 'fields_missing': ledger.fields_missing[:20],
        'export_date': ledger.export_date.isoformat() if ledger.export_date else None}


def ledger_from_json(obj):
    ledger = Ledger({a[0]: Account(a[0], a[1], a[2], a[3], a[4], a[5], a[6]) for a in obj['accounts']})
    ledger.agg.update({(p, a, c): Decimal(v) for p, a, c, v in obj['agg']})
    ledger.budget.update({(p, a): Decimal(v) for p, a, v in obj['budget']})
    ledger.total, ledger.entries, ledger.txn_count, ledger.has_txn = Decimal(obj['total']), obj['entries'], obj['txn_count'], obj['has_txn']
    ledger.txn = {t: Decimal(v) for t, v in obj['txn'].items()}
    ledger.round_journals = [(d, a, Decimal(v), doc, desc, t) for d, a, v, doc, desc, t in obj['round_journals']]
    ledger.large = [(d, a, Decimal(v), doc, desc, t) for d, a, v, doc, desc, t in obj['large']]
    ledger.unknown_accounts.update(obj['unknown_accounts'])
    ledger.total_postings.update(obj['total_postings'])
    ledger.revenue_by_customer.update({(c, p): Decimal(v) for c, p, v in obj['revenue_by_customer']})
    ledger.customer_names, ledger.vendor_names, ledger.bank_names, ledger.bank_ccy = obj['customer_names'], obj['vendor_names'], obj['bank_names'], obj['bank_ccy']
    for b, p, amount, lcy in obj['bank']:
        ledger.bank[(b, p)] = [Decimal(amount), Decimal(lcy)]
    ledger.open_items = {k: [(party, due, ccy, Decimal(r), Decimal(l)) for party, due, ccy, r, l in items] for k, items in obj['open_items'].items()}
    ledger.fa.update({(c, k, p): Decimal(v) for c, k, p, v in obj['fa']})
    ledger.fa_other_types.update(obj['fa_other_types'])
    ledger.fx_rates = [tuple(r) for r in obj['fx_rates']]
    ledger.closing_missing, ledger.datasets, ledger.fields_missing = obj['closing_missing'], obj['datasets'], obj['fields_missing']
    ledger.export_date = dt.date.fromisoformat(obj['export_date']) if obj['export_date'] else None
    return ledger
