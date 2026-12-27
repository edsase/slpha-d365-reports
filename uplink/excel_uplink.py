"""Excel uplink: serves the Excel workbooks on this device to the SLPHA Finance Workspace.

Run this on the device (or a server it can reach) that holds the Excel files. The app pulls the data
through it when someone opens the EXCO summary or a director report, or runs an AI analysis. The app
never receives anything unless this script is running and connected.

    pip install anvil-uplink openpyxl
    export ANVIL_UPLINK_KEY=...        # the app's Server Uplink key (Anvil editor > Settings > Uplink)
    export EXCEL_UPLINK_TOKEN=...      # the same value as the app secret `excel_uplink_token`
    python excel_uplink.py "/path/to/excel/folder"

On Windows PowerShell use `$env:ANVIL_UPLINK_KEY = "..."` instead of `export`. The folder can also be
given with the EXCEL_FOLDER environment variable. Every .xlsx / .xlsm workbook in the folder and its
sub-folders is served; each worksheet is one table whose first non-empty row is the header, and
formulas are read as the values last saved by Excel. Files are re-read when they change.

Security: the functions are registered as callables, which browsers could also name, so every call
must carry the shared token and is refused otherwise. Only workbooks found inside the folder can be
read. Keep the token and the uplink key out of source control and logs.
"""
import argparse
import datetime as dt
import hmac
import os
import sys
import threading

import anvil.server
import openpyxl
from openpyxl.utils.exceptions import InvalidFileException

SUFFIXES = ('.xlsx', '.xlsm')
MAX_PAGE_ROWS = 20000
DATE_SHARE = 0.8            # a column is a date column when this share of its values are dates

FOLDER = ''
TOKEN = ''
_lock = threading.Lock()
_cache = {}                 # relative path -> {'stamp', 'sheets': {name: {'columns', 'rows'}}, 'problem'}
_filtered = {}              # (path, sheet, column, since, stamp) -> rows; only the latest request is kept


def cell_text(value):
    """Cell value as the text the app expects (dates as ISO text, whole numbers without '.0')."""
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


def clean_header(cells):
    """Header names, made non-blank and unique the same way the app does."""
    names, seen = [], set()
    for i, cell in enumerate(cells):
        name = cell_text(cell).strip() or 'column_%d' % (i + 1)
        while name in seen:
            name += '_'
        seen.add(name)
        names.append(name)
    return names


def read_workbook(path):
    """{sheet: {'columns', 'rows'}} with raw cell values (so dates stay dates). Empty sheets are left out."""
    book = openpyxl.load_workbook(path, read_only=True, data_only=True)
    try:
        sheets = {}
        for sheet in book.worksheets:
            columns, rows = None, []
            for record in sheet.iter_rows(values_only=True):
                if columns is None:
                    if any(cell_text(c).strip() for c in record):
                        columns = clean_header(record)
                    continue
                if any(cell_text(c).strip() for c in record):
                    rows.append((list(record) + [None] * len(columns))[:len(columns)])
            if columns and rows:
                sheets[sheet.title] = {'columns': columns, 'rows': rows}
        return sheets
    finally:
        book.close()


def scan():
    """{relative path: absolute path} of the workbooks in the folder (Excel's ~$ lock files are ignored)."""
    found = {}
    for root, _, names in os.walk(FOLDER):
        for name in names:
            if name.lower().endswith(SUFFIXES) and not name.startswith('~$'):
                path = os.path.join(root, name)
                found[os.path.relpath(path, FOLDER).replace(os.sep, '/')] = path
    return found


def load(relative, path):
    """The cached workbook entry for a file, re-read when it has changed."""
    info = os.stat(path)
    stamp = (info.st_mtime_ns, info.st_size)
    entry = _cache.get(relative)
    if entry is None or entry['stamp'] != stamp:
        try:
            entry = {'stamp': stamp, 'sheets': read_workbook(path), 'problem': None}
        except PermissionError:
            entry = {'stamp': None, 'sheets': {}, 'problem': '"%s" is locked (open in Excel?)' % relative}
        except (OSError, KeyError, ValueError, InvalidFileException) as error:
            entry = {'stamp': stamp, 'sheets': {}, 'problem': '"%s" could not be read: %s' % (relative, str(error)[:120])}
        _cache[relative] = entry
    return entry


def date_columns(table):
    """{column: latest date} for columns whose values are mostly real Excel dates."""
    found = {}
    for index, column in enumerate(table['columns']):
        values = [row[index] for row in table['rows'] if row[index] not in (None, '')]
        dates = [v.date() if isinstance(v, dt.datetime) else v for v in values if isinstance(v, dt.date)]
        if values and len(dates) / len(values) >= DATE_SHARE:
            found[column] = dates
    return found


def authorised(token):
    return isinstance(token, str) and bool(TOKEN) and hmac.compare_digest(token.encode('utf-8'), TOKEN.encode('utf-8'))


REFUSED = {'ok': False, 'message': 'The Excel uplink refused the request: the token does not match. Check that the App Secret excel_uplink_token and EXCEL_UPLINK_TOKEN on the device have the same value.'}


@anvil.server.callable
def excel_uplink_manifest(token, not_after=None):
    """Every worksheet: its columns, row count and the latest date of each date column (the latest on or before `not_after`)."""
    if not authorised(token):
        return REFUSED
    limit = dt.date.fromisoformat(not_after) if not_after else None
    tables, skipped = [], []
    with _lock:
        for relative, path in sorted(scan().items()):
            try:
                entry = load(relative, path)
            except OSError as error:
                skipped.append('"%s" could not be opened: %s' % (relative, str(error)[:120]))
                continue
            if entry['problem']:
                skipped.append(entry['problem'])
            elif not entry['sheets']:
                skipped.append('"%s" has no worksheet with a header row and data' % relative)
            for sheet, table in entry['sheets'].items():
                latest = {}
                for column, dates in date_columns(table).items():
                    known = [d for d in dates if limit is None or d <= limit]
                    latest[column] = max(known or dates).isoformat()
                tables.append({'file': relative, 'sheet': sheet, 'columns': table['columns'], 'rows': len(table['rows']), 'date_columns': latest})
    return {'ok': True, 'tables': tables, 'skipped': skipped}


@anvil.server.callable
def excel_uplink_rows(token, file, sheet, offset=0, limit=5000, date_column=None, since=None):
    """A page of rows as text. With `date_column` and `since`, rows dated before `since` are left out (other values pass through).

    `offset` counts rows after that filter. Returns {'ok', 'rows', 'next_offset'} where next_offset is None on the last page."""
    if not authorised(token):
        return REFUSED
    if not (isinstance(file, str) and isinstance(sheet, str) and isinstance(offset, int) and isinstance(limit, int) and offset >= 0):
        return {'ok': False, 'message': 'Invalid request.'}
    limit = max(1, min(limit, MAX_PAGE_ROWS))
    with _lock:
        path = scan().get(file)
        if path is None:
            return {'ok': False, 'message': 'The workbook "%s" is not in the uplink folder any more.' % file}
        entry = load(file, path)
        table = entry['sheets'].get(sheet)
        if table is None:
            return {'ok': False, 'message': 'The worksheet "%s" is not in "%s" any more.' % (sheet, file)}
        rows = table['rows']
        if date_column and since:
            if date_column not in table['columns']:
                return {'ok': False, 'message': 'The column "%s" is not in "%s / %s" any more.' % (date_column, file, sheet)}
            key = (file, sheet, date_column, since, entry['stamp'])
            if key not in _filtered:
                _filtered.clear()
                index, first = table['columns'].index(date_column), dt.date.fromisoformat(since)
                _filtered[key] = [r for r in rows if not isinstance(r[index], dt.date) or (r[index].date() if isinstance(r[index], dt.datetime) else r[index]) >= first]
            rows = _filtered[key]
        page = rows[offset:offset + limit]
        following = offset + len(page)
        return {'ok': True, 'rows': [[cell_text(c) for c in row] for row in page], 'next_offset': following if following < len(rows) else None}


def main():
    global FOLDER, TOKEN
    parser = argparse.ArgumentParser(description='Serve the Excel workbooks in a folder to the SLPHA Finance Workspace.')
    parser.add_argument('folder', nargs='?', default=os.environ.get('EXCEL_FOLDER'), help='folder holding the .xlsx / .xlsm files (or set EXCEL_FOLDER)')
    args = parser.parse_args()
    key, TOKEN = os.environ.get('ANVIL_UPLINK_KEY', ''), os.environ.get('EXCEL_UPLINK_TOKEN', '')
    if not args.folder or not os.path.isdir(args.folder):
        sys.exit('Give the folder that holds the Excel files, as an argument or in EXCEL_FOLDER.')
    if not key or len(TOKEN) < 16:
        sys.exit('Set ANVIL_UPLINK_KEY (the app\'s Server Uplink key) and EXCEL_UPLINK_TOKEN (at least 16 characters, the same as the app secret excel_uplink_token).')
    FOLDER = os.path.abspath(args.folder)
    files = scan()
    print('Serving %d workbook(s) from %s' % (len(files), FOLDER))
    url = os.environ.get('ANVIL_UPLINK_URL')   # only for apps on a private Anvil server
    anvil.server.connect(key, url=url) if url else anvil.server.connect(key)
    print('Connected. Leave this window open; press Ctrl+C to stop.')
    anvil.server.wait_forever()


if __name__ == '__main__':
    main()
