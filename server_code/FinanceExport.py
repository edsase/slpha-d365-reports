import anvil.google.auth, anvil.google.drive, anvil.google.mail
from anvil.google.drive import app_files
"""Renderers for the finance model: Plotly figures for the screen, an Excel workbook with live
formulas, and the EXCO slide deck. No Anvil imports."""
import io
import re

from . import FinanceModel as M

GREEN, DARK, PALE, GREY = '#176b2c', '#123e21', '#e8f1df', '#f1f3ef'
PALETTE = ['#176b2c', '#243db5', '#d9a400', '#c0392b', '#2a9d8f', '#7a4fa3', '#8d6e63', '#607d8b']
NUM_XL, PCT_XL, DEC_XL = '#,##0;(#,##0);"-"', '0.0%', '0.0'


def display(value, fmt):
    if value is None or value == '':
        return ''
    if isinstance(value, str):
        return value
    if fmt == 'pct':
        return '{:.1%}'.format(value)
    if fmt == 'dec':
        return '{:,.1f}'.format(value)
    text = '{:,.0f}'.format(abs(value))
    return '(%s)' % text if round(value) < 0 else text


# ----------------------------------------------------------------------------- Plotly (UI)

def table_block(plain):
    """A Plotly table trace for one table. Cells are pre-formatted, so negative amounts show in brackets."""
    columns = plain['columns']
    labels, fills, per_col = [], [], [[] for _ in columns]
    for row in plain['rows']:
        bold = row['kind'] in ('total', 'header')
        labels.append('<b>%s</b>' % row['label'] if bold else row['label'])
        fills.append(PALE if row['kind'] == 'header' else GREY if row['kind'] == 'total' else '#ffffff')
        for i, col in enumerate(columns):
            text = display(row['cells'].get(col['key']), row.get('fmt') or col['fmt'])
            per_col[i].append('<b>%s</b>' % text if bold and text else text)
    values = [labels] + per_col
    height = 40 + 26 * (len(labels) + 1)
    trace = {'type': 'table', 'columnwidth': [4] + [1.3 if c['fmt'] != 'text' else 1 for c in columns],
             'header': {'values': ['<b>%s</b>' % plain['first']] + ['<b>%s</b>' % c['label'] for c in columns], 'fill': {'color': DARK}, 'font': {'color': '#ffffff', 'size': 12},
                        'align': ['left'] + ['right' if c['fmt'] != 'text' else 'left' for c in columns], 'height': 30},
             'cells': {'values': values, 'fill': {'color': [fills] * len(values)}, 'font': {'color': '#17241b', 'size': 12}, 'height': 26,
                       'align': ['left'] + ['right' if c['fmt'] != 'text' else 'left' for c in columns], 'line': {'color': '#d8e1d7', 'width': 1}}}
    return {'title': plain['title'], 'note': plain.get('note') or '', 'data': [trace], 'height': height, 'layout': {'height': height, 'margin': {'l': 0, 'r': 0, 't': 6, 'b': 0}}}


def chart_figure(spec):
    layout = {'title': {'text': spec['title']}, 'height': 340, 'margin': {'l': 60, 'r': 20, 't': 50, 'b': 60}, 'paper_bgcolor': '#ffffff', 'plot_bgcolor': '#ffffff',
              'font': {'color': '#59695f'}, 'legend': {'orientation': 'h', 'y': -0.2}}
    if spec['kind'] == 'pie':
        data = [{'type': 'pie', 'labels': spec['x'], 'values': spec['series'][0]['y'] if spec['series'] else [], 'hole': 0.45, 'marker': {'colors': PALETTE}}]
    else:
        data = [{'type': 'scatter' if spec['kind'] == 'line' else 'bar', 'name': s['name'], 'x': spec['x'], 'y': s['y'], 'marker': {'color': PALETTE[i % len(PALETTE)]}}
                for i, s in enumerate(spec['series'])]
        if spec['kind'] == 'line':
            for d in data:
                d['mode'] = 'lines+markers'
        layout['barmode'] = 'stack' if spec['stacked'] else 'group'
        layout['yaxis'] = {'tickformat': ',.0f', 'title': 'SLE'}
    return {'title': '', 'note': '', 'data': data, 'height': layout['height'], 'layout': layout}


def blocks_for(report):
    out = [table_block(t.plain()) for t in report.tables]
    out += [chart_figure(c) for c in report.charts]
    return out


# ----------------------------------------------------------------------------- Excel

def _crit(value):
    if isinstance(value, (int, float)):
        return str(value)
    text = re.sub(r'([~*?])', r'~\1', str(value)).replace('"', '""')
    return '"=%s"' % text


def term_formula(term, sheets):
    parts = []
    sheet = sheets[term['src']]
    amount = "%s!$%s:$%s" % (sheet, M.COL_LETTER['amount'], M.COL_LETTER['amount'])
    col = lambda name: "%s!$%s:$%s" % (sheet, M.COL_LETTER[name], M.COL_LETTER[name])
    lo, hi = term['periods']
    if lo is not None and lo == hi:
        parts.append('%s,%d' % (col('period'), lo))
    else:
        if lo is not None:
            parts.append('%s,">="&%d' % (col('period'), lo))
        parts.append('%s,"<="&%d' % (col('period'), hi))
    if term['closing'] is not None:
        parts.append('%s,%d' % (col('closing'), term['closing']))
    for name, value in sorted(term['crit'].items()):
        parts.append('%s,%s' % (col(name), _crit(value)))
    body = 'SUMIFS(%s,%s)' % (amount, ','.join(parts))
    return body if term['sign'] == 1 else '-' + body


def build_workbook(reports, exco, points, exceptions_list, data, y, m, snapshot_text, assumptions, only=None, trace=None):
    from openpyxl import Workbook  # type: ignore
    from openpyxl.styles import Alignment, Border, Font, PatternFill, Side  # type: ignore
    from openpyxl.utils import get_column_letter  # type: ignore
    wb = Workbook()
    readme = wb.active
    readme.title = 'Read me'
    fills = {'header': PatternFill('solid', fgColor='E8F1DF'), 'total': PatternFill('solid', fgColor='F1F3EF'), 'head': PatternFill('solid', fgColor='123E21')}
    bold, white = Font(bold=True), Font(bold=True, color='FFFFFF')
    top = Border(top=Side(style='thin'))
    sheets = {'gl': 'GL_Data', 'budget': 'Budget_Data'}
    names = {}

    def data_sheet(name, rows):
        ws = wb.create_sheet(name)
        ws.append([c.capitalize() for c in M.DATA_COLS])
        for cell in ws[1]:
            cell.font, cell.fill = white, fills['head']
        for r in rows:
            ws.append([r[c] for c in M.DATA_COLS])
        ws.freeze_panes = 'A2'
        for i in range(len(M.DATA_COLS)):
            ws.column_dimensions[get_column_letter(i + 1)].width = 14
        return ws

    def put_table(ws, table, row0):
        """Write one table starting at row0 and return the next free row."""
        ws.cell(row0, 1, table.title).font = Font(bold=True, size=13, color='123E21')
        header = row0 + 1
        ws.cell(header, 1, table.first)
        for i, (key, label, fmt) in enumerate(table.cols):
            ws.cell(header, 2 + i, label)
        for c in range(1, len(table.cols) + 2):
            cell = ws.cell(header, c)
            cell.font, cell.fill = white, fills['head']
            cell.alignment = Alignment(horizontal='left' if c == 1 else 'right', wrap_text=True, vertical='center')
        rowmap = {row['id']: header + 1 + i for i, row in enumerate(table.rows)}
        colmap = {key: get_column_letter(2 + i) for i, (key, _, _) in enumerate(table.cols)}
        for row in table.rows:
            r = rowmap[row['id']]
            label = ws.cell(r, 1, row['label'])
            for i, (key, _, fmt) in enumerate(table.cols):
                cell = ws.cell(r, 2 + i)
                spec = row['spec'].get(key)
                if spec is None:
                    continue
                if isinstance(spec, list):
                    cell.value = '=' + '+'.join(term_formula(t, sheets) for t in spec) if spec else 0
                elif isinstance(spec, M.SumRows):
                    plus = ','.join('%s%d' % (colmap[key], rowmap[i2]) for i2 in spec.plus)
                    minus = ','.join('%s%d' % (colmap[key], rowmap[i2]) for i2 in spec.minus)
                    cell.value = '=' + ('SUM(%s)' % plus if plus else '0') + ('-SUM(%s)' % minus if minus else '')
                elif isinstance(spec, M.Fx):
                    def sub(match):
                        token = match.group(1)
                        if ':' in token:
                            rid, col = token.split(':')
                            return '%s%d' % (colmap[col], rowmap[rid])
                        return '%s%d' % (colmap[token], r)
                    cell.value = '=' + re.sub(r'\{([^{}]+)\}', sub, spec.excel)
                else:
                    cell.value = spec
                if trace is not None and isinstance(spec, (list, M.SumRows, M.Fx)):
                    trace.append((ws.title, cell.coordinate, row['cells'].get(key)))
                cell.number_format = {'pct': PCT_XL, 'dec': DEC_XL, 'num': NUM_XL}.get(row.get('fmt') or fmt, 'General')
                cell.alignment = Alignment(horizontal='right')
            if row['kind'] in ('header', 'total'):
                for c in range(1, len(table.cols) + 2):
                    cell = ws.cell(r, c)
                    cell.font, cell.fill = bold, fills[row['kind']]
                    if row['kind'] == 'total':
                        cell.border = top
        end = header + len(table.rows) + 1
        if table.note:
            ws.cell(end, 1, table.note).font = Font(italic=True, color='59695F')
            end += 1
        return end + 1

    def report_sheet(title, tables, notes=(), points_text=()):
        ws = wb.create_sheet(title[:31])
        ws.cell(1, 1, 'SLPHA · %s · %s' % (title, M.label_of(y * 100 + m))).font = Font(bold=True, size=15, color='176B2C')
        ws.column_dimensions['A'].width = 62
        row = 3
        for table in tables:
            row = put_table(ws, table, row)
            for i in range(len(table.cols)):
                letter = get_column_letter(2 + i)
                ws.column_dimensions[letter].width = max(ws.column_dimensions[letter].width or 0, 17)
        for note in notes:
            ws.cell(row, 1, note).font = Font(italic=True)
            row += 1
        for text in points_text:
            ws.cell(row, 1, text).alignment = Alignment(wrap_text=True, vertical='top')
            ws.row_dimensions[row].height = 32
            row += 1
        ws.freeze_panes = 'B3'
        return ws

    chosen = [r for r in reports if only in (None, r.key)]
    if only in (None, 'exco'):
        report_sheet('EXCO summary', [exco], points_text=['%s: %s' % p for p in points])
    for r in chosen:
        report_sheet(r.title, r.tables, r.notes)
    ex = wb.create_sheet('Exceptions')
    ex.append(['Severity', 'Check', 'Detail', 'Count', 'Amount / sample'])
    for cell in ex[1]:
        cell.font, cell.fill = white, fills['head']
    for e in exceptions_list:
        ex.append([e['severity'], e['check'], e['detail'], e['count'], e['amount']])
        for label, value in e['rows']:
            ex.append(['', '    ' + str(label), '', '', value])
    ex.column_dimensions['B'].width, ex.column_dimensions['C'].width = 50, 90
    data_sheet('GL_Data', data.rows['gl'])
    data_sheet('Budget_Data', data.rows['budget'])
    readme['A1'] = 'Sierra Leone Ports and Harbours Authority'
    readme['A1'].font = Font(bold=True, size=16, color='176B2C')
    readme['A2'] = 'Finance reports for %s' % M.label_of(y * 100 + m)
    readme['A3'] = snapshot_text
    readme['A5'] = 'Assumptions'
    readme['A5'].font = bold
    for i, text in enumerate(assumptions):
        readme.cell(6 + i, 1, '%d. %s' % (i + 1, text)).alignment = Alignment(wrap_text=True, vertical='top')
    readme.cell(7 + len(assumptions), 1, 'Report cells are SUMIFS formulas over GL_Data and Budget_Data (one row per account, month and closing flag), so figures can be traced and re-cut in Excel.')
    readme.column_dimensions['A'].width = 140
    out = io.BytesIO()
    wb.save(out)
    return out.getvalue()


# ----------------------------------------------------------------------------- PowerPoint

def build_deck(exco, charts, points, exceptions_list, y, m, snapshot_text):
    from pptx import Presentation  # type: ignore
    from pptx.chart.data import CategoryChartData  # type: ignore
    from pptx.dml.color import RGBColor  # type: ignore
    from pptx.enum.chart import XL_CHART_TYPE, XL_LEGEND_POSITION  # type: ignore
    from pptx.util import Inches, Pt  # type: ignore
    prs = Presentation()
    prs.slide_width, prs.slide_height = Inches(13.333), Inches(7.5)
    blank = prs.slide_layouts[6]
    green = RGBColor(0x17, 0x6B, 0x2C)

    def slide(title):
        s = prs.slides.add_slide(blank)
        box = s.shapes.add_textbox(Inches(0.5), Inches(0.3), Inches(12.3), Inches(0.8)).text_frame
        box.text = title
        box.paragraphs[0].font.size, box.paragraphs[0].font.bold, box.paragraphs[0].font.color.rgb = Pt(28), True, green
        foot = s.shapes.add_textbox(Inches(0.5), Inches(7.0), Inches(12.3), Inches(0.35)).text_frame
        foot.text = 'SLPHA · EXCO financial pack · %s · SLE' % M.label_of(y * 100 + m)
        foot.paragraphs[0].font.size = Pt(10)
        return s

    s = prs.slides.add_slide(blank)
    tf = s.shapes.add_textbox(Inches(0.8), Inches(2.4), Inches(11.5), Inches(3)).text_frame
    tf.text = 'Sierra Leone Ports and Harbours Authority'
    tf.paragraphs[0].font.size, tf.paragraphs[0].font.bold, tf.paragraphs[0].font.color.rgb = Pt(36), True, green
    for text, size in (('EXCO financial pack', 28), ('Reporting month: %s' % M.label_of(y * 100 + m), 20), (snapshot_text, 12)):
        p = tf.add_paragraph()
        p.text, p.font.size = text, Pt(size)

    s = slide('Financial summary')
    rows = [r for r in exco.rows]
    cols = [c for c in exco.cols if c[0] in ('cur', 'prior', 'chg', 'chgp', 'bud')]
    shape = s.shapes.add_table(len(rows) + 1, len(cols) + 1, Inches(0.5), Inches(1.2), Inches(12.3), Inches(0.4) * (len(rows) + 1))
    table = shape.table
    table.columns[0].width = Inches(5.3)
    for j in range(len(cols)):
        table.columns[j + 1].width = Inches(7.0 / len(cols))
    for j, text in enumerate(['Measure'] + [c[1] for c in cols]):
        table.cell(0, j).text = text
    for i, row in enumerate(rows, 1):
        table.cell(i, 0).text = row['label']
        for j, (key, _, fmt) in enumerate(cols, 1):
            table.cell(i, j).text = display(row['cells'].get(key), row.get('fmt') or fmt)
        for j in range(len(cols) + 1):
            for p in table.cell(i, j).text_frame.paragraphs:
                p.font.size, p.font.bold = Pt(12), row['kind'] in ('header', 'total')
                if j:
                    p.alignment = 3
    note = s.shapes.add_textbox(Inches(0.5), Inches(6.5), Inches(12.3), Inches(0.5)).text_frame
    note.text = exco.note or ''
    note.paragraphs[0].font.size = Pt(10)

    def add_chart(sl, spec, left, top, width, height):
        cd = CategoryChartData()
        cd.categories = spec['x']
        for series in spec['series']:
            cd.add_series(series['name'], series['y'])
        kind = {'pie': XL_CHART_TYPE.PIE, 'line': XL_CHART_TYPE.LINE_MARKERS,
                'bar': XL_CHART_TYPE.COLUMN_STACKED if spec['stacked'] else XL_CHART_TYPE.COLUMN_CLUSTERED}[spec['kind']]
        gf = sl.shapes.add_chart(kind, left, top, width, height, cd)
        ch = gf.chart
        ch.has_title, ch.has_legend = True, spec['kind'] == 'pie' or len(spec['series']) > 1
        ch.chart_title.text_frame.text = spec['title']
        ch.chart_title.text_frame.paragraphs[0].font.size = Pt(14)
        if ch.has_legend:
            ch.legend.position, ch.legend.include_in_layout = XL_LEGEND_POSITION.BOTTOM, False
        return ch

    by_title = {c['title']: c for c in charts}
    s = slide('Revenue mix and monthly trend')
    if 'Revenue mix' in by_title:
        add_chart(s, by_title['Revenue mix'], Inches(0.4), Inches(1.2), Inches(5.6), Inches(5.6))
    if 'Monthly revenue and cost' in by_title:
        add_chart(s, by_title['Monthly revenue and cost'], Inches(6.2), Inches(1.2), Inches(6.7), Inches(5.6))
    s = slide('Cost by department')
    if 'Cost by department, year to date' in by_title:
        spec = dict(by_title['Cost by department, year to date'])
        order = sorted(range(len(spec['x'])), key=lambda i: -spec['series'][0]['y'][i])
        spec['x'] = [spec['x'][i] for i in order]
        spec['series'] = [{'name': spec['series'][0]['name'], 'y': [spec['series'][0]['y'][i] for i in order]}]
        add_chart(s, spec, Inches(0.4), Inches(1.2), Inches(12.5), Inches(5.6))
    s = slide('What is driving performance')
    tf = s.shapes.add_textbox(Inches(0.6), Inches(1.2), Inches(12.1), Inches(5.6)).text_frame
    tf.word_wrap = True
    for i, (tag, text) in enumerate(points):
        p = tf.paragraphs[0] if i == 0 else tf.add_paragraph()
        p.text = '%s: %s' % (tag, text)
        p.font.size, p.space_after = Pt(16), Pt(10)
    s = slide('Data quality')
    tf = s.shapes.add_textbox(Inches(0.6), Inches(1.2), Inches(12.1), Inches(5.6)).text_frame
    tf.word_wrap = True
    shown = [e for e in exceptions_list if e['severity'] in ('high', 'medium')][:8] or [{'check': 'No high or medium exceptions', 'detail': ''}]
    for i, e in enumerate(shown):
        p = tf.paragraphs[0] if i == 0 else tf.add_paragraph()
        p.text = '%s %s' % (e['check'], ('· ' + e['detail'][:150]) if e['detail'] else '')
        p.font.size, p.space_after = Pt(14), Pt(8)
    out = io.BytesIO()
    prs.save(out)
    return out.getvalue()
