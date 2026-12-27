import anvil.google.auth, anvil.google.drive, anvil.google.mail
from anvil.google.drive import app_files
"""Raw data for the AI reports: the Excel workbooks (.xlsx / .xlsm) in the Google Drive app folder `excel_latest`.

Every worksheet is one table (its first non-empty row is the header). Each table's date column is detected, and only the last three calendar months
are kept before anything is sent to Claude. The three months end with the month of the latest record
in the data (never later than today), so a data set that lags behind still gets a full window; the
latest month may be incomplete. Tables with no date column (lookups such as charts of accounts) are
kept whole. When the filtered data is still too large for one prompt it is summarised by month and
category (sums of the numeric columns) before being truncated, and the prompt says so.

Pure helpers (no Anvil calls except `read_folder`) so they can be tested with in-memory CSV text or workbooks.
"""
import csv
import datetime as dt
import io
import re

FOLDER = 'excel_latest'
WORKBOOK_SUFFIXES = ('.xlsx', '.xlsm')
WORKBOOK_TYPES = ('application/vnd.openxmlformats-officedocument.spreadsheetml.sheet', 'application/vnd.ms-excel.sheet.macroEnabled.12')
WINDOW_MONTHS = 3
CHAR_BUDGET = 400000          # about 100k tokens for all tables together
REFERENCE_ROW_LIMIT = 300     # rows kept from a table with no date column
MAX_DIMENSION_VALUES = 40
MAX_DIMENSIONS = 4
SAMPLE = 300

MONTH_NUMBERS = {name: i + 1 for i, name in enumerate(['jan', 'feb', 'mar', 'apr', 'may', 'jun', 'jul', 'aug', 'sep', 'oct', 'nov', 'dec'])}
DATE_HINTS = ('date', 'posting', 'period', 'month', 'day')
YEAR_NAMES = {'year', 'yr', 'fiscal year', 'fy', 'calendar year'}
MONTH_NAMES = {'month', 'mth', 'month number', 'month no', 'month no.', 'period', 'month name', 'monthname', 'month_number'}
# Row audit stamps (Business Central's SystemCreatedAt, SystemModifiedAt, ...) say when a row was stored, not when the business event happened.
AUDIT_LIKE = re.compile(r'system|created|modified|updated|inserted|loaded|synced?\b|^_bc_', re.I)
ID_LIKE = re.compile(r'(^|[\s_])(id|no|no\.|number|code|key)$', re.I)

_ISO = re.compile(r'^(\d{4})[-/](\d{1,2})(?:[-/](\d{1,2}))?(?:$|[T\s])')
_NUMERIC = re.compile(r'^(\d{1,2})[-/.](\d{1,2})[-/.](\d{4})(?:$|[T\s,])')
_NAMED = re.compile(r'^(?:(\d{1,2})(?:st|nd|rd|th)?[\s-]+)?([A-Za-z]{3,9})\.?[\s,-]+(\d{4})(?:$|\s)')
_NAMED_US = re.compile(r'^([A-Za-z]{3,9})\.?\s+(\d{1,2})(?:st|nd|rd|th)?,?\s+(\d{4})(?:$|\s)')


class NoDataError(Exception):
    """An expected failure: there is nothing to analyse. The message is safe to show to users."""


# ---- reading ----------------------------------------------------------------------------------
def parse_csv(raw):
    """{'columns': [...], 'rows': [dict, ...]} from CSV bytes or text."""
    if isinstance(raw, (bytes, bytearray)):
        try:
            text = bytes(raw).decode('utf-8-sig')
        except UnicodeDecodeError:
            text = bytes(raw).decode('cp1252', errors='replace')
    else:
        text = raw.lstrip('﻿')
    first = text.split('\n', 1)[0]
    delimiter = max(',;\t', key=first.count)
    return build_table(csv.reader(io.StringIO(text), delimiter=delimiter))


def build_table(records):
    """{'columns', 'rows'} from an iterable of rows of cell text; the first non-empty row is the header."""
    reader = iter(records)
    header = next((r for r in reader if any((c or '').strip() for c in r)), None)
    if not header:
        return {'columns': [], 'rows': []}
    columns, seen = [], set()
    for i, name in enumerate(header):
        name = (name or '').strip() or 'column_%d' % (i + 1)
        while name in seen:
            name += '_'
        seen.add(name)
        columns.append(name)
    rows = []
    for record in reader:
        values = [(c or '').strip() for c in record]
        if not any(values):
            continue
        values = (values + [''] * len(columns))[:len(columns)]
        rows.append(dict(zip(columns, values)))
    return {'columns': columns, 'rows': rows}


def _cell_text(value):
    if value is None:
        return ''
    if isinstance(value, dt.datetime):
        return value.date().isoformat() if value.time() == dt.time() else value.isoformat(sep=' ', timespec='seconds')
    if isinstance(value, dt.date):
        return value.isoformat()
    if isinstance(value, bool):
        return 'TRUE' if value else 'FALSE'
    if isinstance(value, float):
        return str(int(value)) if value == int(value) else ('%.6f' % value).rstrip('0').rstrip('.')
    return str(value)


def parse_workbook(raw):
    """{sheet name: {'columns', 'rows'}} for the worksheets of an .xlsx/.xlsm file (cached formula values, empty sheets left out)."""
    import openpyxl  # type: ignore
    book = openpyxl.load_workbook(io.BytesIO(raw), read_only=True, data_only=True)
    try:
        sheets = {}
        for sheet in book.worksheets:
            table = build_table([_cell_text(c) for c in row] for row in sheet.iter_rows(values_only=True))
            if table['columns'] and table['rows']:
                sheets[sheet.title] = table
        return sheets
    finally:
        book.close()


def _walk(folder):
    """Every file in the folder and its sub-folders. Drive items are read like rows: item['title'], item['mimeType']."""
    yield from folder.files
    for sub in folder.folders:
        yield from _walk(sub)


def _workbook_problem(item, raw):
    """Why this Drive file cannot be read as an Excel workbook, or None when it can."""
    title, kind = item['title'], item['mimeType'] or ''
    if kind.startswith('application/vnd.google-apps.'):
        return '"%s" is a native Google file (%s); upload it as an .xlsx file instead' % (title, kind.rsplit('.', 1)[-1])
    if title.lower().endswith('.xls'):
        return '"%s" is an old .xls file; save it as .xlsx' % title
    if title.lower().endswith(WORKBOOK_SUFFIXES) or kind in WORKBOOK_TYPES or ('.' not in title and raw[:2] == b'PK'):
        return None
    return '"%s" is not an Excel workbook' % title


def read_folder(folder=None):
    """{'file / sheet': parsed table} for every worksheet of every Excel workbook in the Drive folder (and its sub-folders)."""
    import zipfile
    from openpyxl.utils.exceptions import InvalidFileException  # type: ignore
    folder = folder or app_files.excel_latest
    tables, problems = {}, []
    for item in _walk(folder):
        raw = b'' if (item['mimeType'] or '').startswith('application/vnd.google-apps.') else item.get_bytes()
        problem = _workbook_problem(item, raw)
        if problem is None:
            try:
                sheets = parse_workbook(raw)
            except (zipfile.BadZipFile, InvalidFileException, KeyError):
                problem, sheets = '"%s" could not be opened as an Excel workbook' % item['title'], {}
            if problem is None and not sheets:
                problem = '"%s" has no worksheet with a header row and data' % item['title']
            for sheet, table in sheets.items():
                name = '%s / %s' % (item['title'], sheet)
                while name in tables:
                    name += '_'
                tables[name] = table
        if problem:
            problems.append(problem)
    if not tables:
        raise NoDataError('No Excel data was found in the Google Drive folder "%s". %s' % (
            FOLDER, ('Problems: ' + '; '.join(problems[:8]) + '.') if problems else 'The app sees no files in that folder (Drive folder id %s); check that it is the folder holding the workbooks.' % folder.id))
    return tables


# ---- dates and numbers --------------------------------------------------------------------------
def _date(year, month, day):
    try:
        return dt.date(year, month, day) if 1990 <= year <= 2100 else None
    except ValueError:
        return None


def parse_date(text, dayfirst=True):
    """A date from the formats Power BI exports use (ISO, d/m/yyyy, 'Oct 2026', '15 October 2026'), or None."""
    text = (text or '').strip()
    if not text:
        return None
    found = _ISO.match(text)
    if found:
        return _date(int(found.group(1)), int(found.group(2)), int(found.group(3) or 1))
    found = _NUMERIC.match(text)
    if found:
        a, b, year = int(found.group(1)), int(found.group(2)), int(found.group(3))
        if a > 12 or (dayfirst and b <= 12):
            return _date(year, b, a)
        return _date(year, a, b)
    found = _NAMED.match(text)
    if found and found.group(2)[:3].lower() in MONTH_NUMBERS:
        return _date(int(found.group(3)), MONTH_NUMBERS[found.group(2)[:3].lower()], int(found.group(1) or 1))
    found = _NAMED_US.match(text)
    if found and found.group(1)[:3].lower() in MONTH_NUMBERS:
        return _date(int(found.group(3)), MONTH_NUMBERS[found.group(1)[:3].lower()], int(found.group(2)))
    return None


def to_number(text):
    """A float from '1,234.50', '(500)', '12%' or 'SLE 10', or None."""
    text = (text or '').strip()
    if not text:
        return None
    negative = text.startswith('(') and text.endswith(')')
    cleaned = re.sub(r'[^0-9.\-]', '', text.strip('()'))
    if cleaned in ('', '-', '.', '-.'):
        return None
    try:
        value = float(cleaned)
    except ValueError:
        return None
    return -abs(value) if negative else value


def _sample(rows, column):
    values = [r[column] for r in rows if r.get(column)]
    return values[::max(1, len(values) // SAMPLE)][:SAMPLE * 2]


def _dayfirst(values):
    """False when the column has m/d/yyyy evidence (a second part above 12 and no first part above 12)."""
    first_big = second_big = False
    for value in values:
        found = _NUMERIC.match(value)
        if found:
            first_big = first_big or int(found.group(1)) > 12
            second_big = second_big or int(found.group(2)) > 12
    return not (second_big and not first_big)


def _hint(name):
    lowered = name.lower()
    for i, hint in enumerate(DATE_HINTS):
        if hint in lowered:
            return i
    return len(DATE_HINTS)


def _as_year(text):
    return int(text) if re.fullmatch(r'\d{4}', text or '') and 1990 <= int(text) <= 2100 else None


def _as_month(text):
    text = (text or '').strip()
    if re.fullmatch(r'\d{1,2}', text) and 1 <= int(text) <= 12:
        return int(text)
    return MONTH_NUMBERS.get(text[:3].lower()) if text.isalpha() else None


def find_date_spec(columns, rows):
    """How to date this table's rows: {'kind': 'date', 'column', 'dayfirst'}, {'kind': 'ym', 'year', 'month'} or None."""
    best = None
    for column in columns:
        values = _sample(rows, column)
        if not values or AUDIT_LIKE.search(column):
            continue
        dayfirst = _dayfirst(values)
        if sum(parse_date(v, dayfirst) is not None for v in values) / len(values) >= 0.8:
            if best is None or _hint(column) < best[0]:
                best = (_hint(column), {'kind': 'date', 'column': column, 'dayfirst': dayfirst})
    if best:
        return best[1]
    years = [c for c in columns if c.lower() in YEAR_NAMES and (lambda v: v and all(_as_year(x) for x in v))(_sample(rows, c))]
    months = [c for c in columns if c.lower() in MONTH_NAMES and (lambda v: v and all(_as_month(x) for x in v))(_sample(rows, c))]
    if years and months:
        return {'kind': 'ym', 'year': years[0], 'month': months[0]}
    return None


def row_date(row, spec):
    if spec['kind'] == 'date':
        return parse_date(row.get(spec['column']), spec['dayfirst'])
    year, month = _as_year(row.get(spec['year'])), _as_month(row.get(spec['month']))
    return _date(year, month, 1) if year and month else None


def date_columns(spec):
    return {spec['column']} if spec['kind'] == 'date' else {spec['year'], spec['month']}


def window(anchor, months=WINDOW_MONTHS):
    """First and last day of the `months` calendar months ending with the month of `anchor`."""
    first = anchor.year * 12 + anchor.month - 1 - (months - 1)
    after = anchor.year * 12 + anchor.month
    return dt.date(first // 12, first % 12 + 1, 1), dt.date(after // 12, after % 12 + 1, 1) - dt.timedelta(days=1)


# ---- preparing the tables -----------------------------------------------------------------------
def prepare(files, today=None):
    """Filter every table to the last three months. Returns {'tables', 'start', 'end', 'latest'}."""
    today = today or dt.date.today()
    if not files:
        raise NoDataError('No Excel workbooks (.xlsx or .xlsm) with data were found in the Google Drive folder "%s".' % FOLDER)
    dated = {}
    for name, table in files.items():
        spec = find_date_spec(table['columns'], table['rows'])
        dated[name] = (spec, [row_date(r, spec) for r in table['rows']] if spec else [])
    all_dates = [d for _, dates in dated.values() for d in dates if d]
    if all_dates:
        known = [d for d in all_dates if d <= today]
        latest = max(known) if known else max(all_dates)
        start, end = window(latest)
    else:
        latest = start = end = None
    tables = []
    for name, table in files.items():
        spec, dates = dated[name]
        if spec is None or start is None or end is None:
            rows, undated = (table['rows'], 0) if spec is None else ([], len(table['rows']))
        else:
            rows = [r for r, d in zip(table['rows'], dates) if d and start <= d <= end]
            undated = sum(d is None for d in dates)
        tables.append({'name': name, 'columns': table['columns'], 'rows': rows, 'total': len(table['rows']), 'spec': spec,
                       'undated': undated, 'aggregated': False, 'truncated': False,
                       'dates': [d for d in dates if d and start and end and start <= d <= end]})
    return {'tables': tables, 'start': start, 'end': end, 'latest': latest}


def _csv_text(columns, rows):
    out = io.StringIO()
    writer = csv.writer(out, lineterminator='\n')
    writer.writerow(columns)
    for row in rows:
        writer.writerow(row)
    return out.getvalue()


def _kind_of_columns(table):
    """(numeric columns, dimension columns) among the table's non-date columns."""
    skip = date_columns(table['spec']) if table['spec'] else set()
    numeric, dimensions = [], []
    for column in table['columns']:
        if column in skip:
            continue
        values = _sample(table['rows'], column)
        if not values:
            continue
        if not ID_LIKE.search(column) and sum(to_number(v) is not None for v in values) / len(values) >= 0.8:
            numeric.append(column)
        else:
            distinct = len({r[column] for r in table['rows'] if r.get(column)})
            if distinct <= MAX_DIMENSION_VALUES:
                dimensions.append((distinct, column))
    return numeric, [c for _, c in sorted(dimensions)[:MAX_DIMENSIONS]]


def aggregate(table):
    """Summarise a dated table by month and category: sums of the numeric columns. None when that is not possible."""
    if not table['spec']:
        return None
    numeric, dimensions = _kind_of_columns(table)
    if not numeric:
        return None
    groups = {}
    for row, day in zip(table['rows'], table['dates']):
        key = (day.strftime('%Y-%m'),) + tuple(row.get(d, '') for d in dimensions)
        group = groups.setdefault(key, [0] + [0.0] * len(numeric))
        group[0] += 1
        for i, column in enumerate(numeric):
            group[i + 1] += to_number(row.get(column)) or 0.0
    rows = [list(key) + [count] + ['%.2f' % v for v in sums] for key, (count, *sums) in sorted(groups.items())]
    return ['Month'] + dimensions + ['Row count'] + ['Sum of ' + c for c in numeric], rows


def render(table, start, end):
    """The prompt text for one table."""
    columns, rows = table['columns'], [[r.get(c, '') for c in table['columns']] for r in table['rows']]
    notes = []
    if table['aggregated']:
        columns, rows = table['aggregated_view']
        notes.append('Too large to send row by row, so summarised by month and category (sums of the numeric columns, row counts).')
    if table['spec']:
        label = ', '.join(sorted(date_columns(table['spec'])))
        info = '%d of %d rows fall in the window (dated by %s)' % (len(table['rows']), table['total'], label)
        if table['undated']:
            info += '; %d rows with no readable date were left out' % table['undated']
    else:
        info = '%d rows, no date column, so not filtered by date' % table['total']
        if len(rows) > REFERENCE_ROW_LIMIT:
            rows = rows[:REFERENCE_ROW_LIMIT]
            notes.append('Only the first %d rows are shown.' % REFERENCE_ROW_LIMIT)
    if table['truncated']:
        notes.append('Cut to fit the size limit: only the first %d rows are shown.' % len(rows))
    return '\n'.join(['## ' + table['name'], info] + notes + ['', _csv_text(columns, rows)])


def fit(prep, budget=CHAR_BUDGET):
    """Render every table, summarising and then truncating the largest ones until the whole fits the budget."""
    tables = prep['tables']
    texts = {t['name']: render(t, prep['start'], prep['end']) for t in tables}
    for table in sorted(tables, key=lambda t: -len(texts[t['name']])):
        if sum(map(len, texts.values())) <= budget:
            break
        summary = aggregate(table)
        if summary:
            table['aggregated'], table['aggregated_view'] = True, summary
            texts[table['name']] = render(table, prep['start'], prep['end'])
    share = max(2000, budget // max(1, len(tables)))
    if sum(map(len, texts.values())) > budget:
        for table in tables:
            text = texts[table['name']]
            if len(text) > share:
                keep = max(1, int(len(table['rows']) * share / len(text)))
                table['truncated'] = True
                if table['aggregated']:
                    table['aggregated_view'] = (table['aggregated_view'][0], table['aggregated_view'][1][:keep])
                else:
                    table['rows'] = table['rows'][:keep]
                texts[table['name']] = render(table, prep['start'], prep['end'])
    return texts


def context_text(prep, budget=CHAR_BUDGET):
    """The full prompt data block describing the last three months of the CSV data."""
    texts = fit(prep, budget)
    if prep['start']:
        head = ['Source: Excel workbooks in the Google Drive folder "%s"; each table below is one worksheet.' % FOLDER,
                'Analysis window: %s to %s, the last %d calendar months of data. Latest record date: %s. Rows outside the window were removed before analysis; the latest month may be incomplete.'
                % (prep['start'].isoformat(), prep['end'].isoformat(), WINDOW_MONTHS, prep['latest'].isoformat())]
    else:
        head = ['Source: Excel workbooks in the Google Drive folder "%s"; each table below is one worksheet.' % FOLDER,
                'None of the tables has a readable date column, so no date filter could be applied.']
    return '\n'.join(head + [''] + [texts[t['name']] for t in prep['tables']])


def load_context(today=None):
    """Read the Drive folder and return (prompt text, prepared tables)."""
    prep = prepare(read_folder(), today)
    return context_text(prep), prep
