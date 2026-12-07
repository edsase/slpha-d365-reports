from ._anvil_designer import Form1Template
from anvil import *
import anvil.server
import anvil.users

REPORTS = [('Profit and loss', 'pl'), ('Balance sheet', 'balance_sheet'), ('Trial balance', 'trial_balance'), ('Department / project expenditure', 'expenditure'), ('Cash and bank book', 'cash'), ('Receivables and collections', 'receivables'), ('Payables and payment planning', 'payables'), ('Purchase commitments', 'commitments'), ('Inventory valuation', 'inventory'), ('Fixed assets', 'fixed_assets')]

class Form1(Form1Template):
    def __init__(self, **properties):
        super().__init__(**properties)
        self.view = 'overview'
        self.page = 0
        self.account = None
        self.snapshot = None
        self.artifact_id = None
        self.busy = False
        self.templates = []
        for key in ('overview', 'reports', 'ask', 'packs', 'refresh', 'admin'):
            getattr(self, 'nav_' + key).set_event_handler('click', self.navigate(key))
        self.report_type.items = REPORTS
        self.report_type.selected_value = 'pl'
        self.comparison.items = [('Prior year', 'prior_year'), ('Budget', 'budget'), ('Prior period', 'prior_period'), ('Year to date', 'ytd')]
        self.comparison.selected_value = 'prior_year'
        self.sort.items = [('Account name ↑', 'name'), ('Amount ↓', 'amount_desc')]
        self.sort.selected_value = 'name'
        self.suggestion.items = ['Which departments exceeded budget?', 'What drove the change in profit?', 'Which customers account for most overdue debt?']
        self.rows.set_event_handler('x-drilldown', self.drilldown)
        for name in ('company', 'period', 'currency'):
            getattr(self, name).set_event_handler('change', self.context_changed)
        self.set_event_handler('hide', self.hidden)
        self.set_event_handler('show', self.shown)
        self.load_metadata()
        self.show_view('overview')

    def navigate(self, key):
        def handler(**event_args):
            self.show_view(key)
        return handler

    def filters(self):
        return {'company': self.company.selected_value, 'period': self.period.selected_value, 'currency': self.currency.selected_value, 'snapshot': self.snapshot, 'report': self.report_type.selected_value, 'account': self.account, 'department': self.department.text, 'project': self.project.text, 'comparison': self.comparison.selected_value}

    def service(self, action, **kwargs):
        return anvil.server.call('fw_report', action, self.filters(), **kwargs)

    def show_view(self, key):
        self.view = key
        for name in ('overview', 'reports', 'ask', 'packs', 'refresh', 'admin'):
            getattr(self, name + '_section').visible = name == key
        self.title.text = {'overview':'Executive overview','reports':'Financial reports','ask':'Ask Finance','packs':'Report packs','refresh':'Data refresh','admin':'Administration'}[key]
        self.poll.interval = 5 if key in ('refresh', 'packs') else 0
        if key == 'overview':
            self.load_dashboard()
        elif key == 'refresh':
            self.refresh_status()
        elif key == 'reports':
            self.load_report()
        elif key == 'packs':
            result = self.service('artifact_templates')
            self.templates = result.get('templates', []) if result['state'] == 'ready' else []
            self.pack_template.items = [(t['name'], t['id']) for t in self.templates]
            self.pack_changed()
            self.notice.text = result.get('message', 'Select an available template.')
        elif key == 'admin':
            result = self.service('admin')
            self.admin_info.text = result.get('message', '') + '\n' + result.get('summary', '')

    def load_metadata(self):
        result = self.service('metadata')
        self.notice.text = result.get('message', '')
        if result['state'] == 'ready':
            for name, field in [('company','companies'), ('period','periods'), ('currency','currencies')]:
                getattr(self, name).items = [(x['name'], x['id']) for x in result[field]]
            self.snapshot = result.get('snapshot')
            self.cutoff = result.get('cutoff', 'Unavailable')
            self.uploaded = result.get('uploaded_at', 'Unavailable')
        self.update_context()

    def update_context(self):
        self.context.text = '{} · {} · {} · Snapshot {} | Financial cutoff {} | Uploaded {}'.format(self.company.selected_value or 'Company unavailable', self.period.selected_value or 'Period unavailable', self.currency.selected_value or 'Currency unavailable', self.snapshot or 'unavailable', getattr(self, 'cutoff', 'unavailable'), getattr(self, 'uploaded', 'unavailable'))

    def context_changed(self, **event_args):
        self.page = 0
        self.account = None
        self.snapshot = None
        self.update_context()
        self.show_view(self.view)

    def load_dashboard(self):
        result = self.service('dashboard')
        names = ['Revenue', 'Operating expenses', 'Operating profit', 'Net profit', 'Cashbook balance', 'Receivables', 'Overdue receivables', 'Payables', 'Budget variance']
        self.metrics.items = result.get('metrics', []) if result['state'] == 'ready' else [{'name': n, 'value': '—', 'detail': result['state'].replace('_', ' ').capitalize()} for n in names]
        self.notice.text = result.get('message', '')
        for name in ('trend', 'budget', 'departments', 'ageing'):
            chart = getattr(self, name)
            chart.data = result.get('charts', {}).get(name, []) if result['state'] == 'ready' else []
            chart.layout = {'paper_bgcolor':'#ffffff','plot_bgcolor':'#ffffff','font':{'color':'#637482'}, 'margin':{'l':45,'r':15,'t':20,'b':35}, 'annotations': [] if chart.data else [{'text':'Awaiting validated reporting data','showarrow':False,'xref':'paper','yref':'paper','x':0.5,'y':0.5}]}
        self.commentary.text = result.get('commentary', 'Management commentary awaits an authorized AI service and reporting snapshot.')
        if result['state'] == 'ready':
            self.snapshot = result['snapshot']
            self.cutoff = result['cutoff']
            self.update_context()

    def load_report(self):
        result = self.service('drilldown' if self.account else 'report', page=self.page, search=self.search.text, sort=self.sort.selected_value)
        self.rows.items = result.get('rows', []) if result['state'] == 'ready' else []
        self.notice.text = result.get('message', '')
        self.page_label.text = 'Page {}'.format(self.page + 1)
        self.previous.enabled = self.page > 0
        self.next_page.enabled = result.get('has_more', False)
        self.back.enabled = bool(self.account)

    def drilldown(self, item, **event_args):
        self.account = item['id']
        self.page = 0
        self.load_report()

    @handle('apply', 'click')
    def apply_filters(self, **event_args):
        self.page = 0
        self.account = None
        self.load_report()

    @handle('previous', 'click')
    def previous_page(self, **event_args):
        self.page = max(0, self.page - 1)
        self.load_report()

    @handle('next_page', 'click')
    def next_page_click(self, **event_args):
        self.page += 1
        self.load_report()

    @handle('back', 'click')
    def back_click(self, **event_args):
        self.account = None
        self.page = 0
        self.load_report()

    @handle('login', 'click')
    def login_click(self, **event_args):
        anvil.users.login_with_form()
        self.load_metadata()
        self.show_view(self.view)

    @handle('menu', 'click')
    def menu_click(self, **event_args):
        self.sidebar_visible = not getattr(self, 'sidebar_visible', True)
        self.sidebar_panel.visible = self.sidebar_visible

    @handle('supporting', 'click')
    def supporting_click(self, **event_args):
        self.show_view('reports')

    @handle('suggestion', 'change')
    def suggested(self, **event_args):
        self.question.text = self.suggestion.selected_value

    @handle('ask_button', 'click')
    def ask_click(self, **event_args):
        if not self.question.text.strip():
            self.answer.text = 'Enter a financial question.'
            return
        self.ask_button.enabled = False
        self.answer.text = 'Consulting the authorized finance service…'
        try:
            result = self.service('ask', question=self.question.text)
            self.answer.text = result.get('answer', result.get('message', ''))
            self.answer_report.visible = bool(result.get('report'))
            self.answer_target = result.get('report')
        finally:
            self.ask_button.enabled = True

    @handle('answer_report', 'click')
    def answer_report_click(self, **event_args):
        self.report_type.selected_value = self.answer_target
        self.show_view('reports')

    @handle('pack_template', 'change')
    def pack_changed(self, **event_args):
        selected = next((t for t in self.templates if t['id'] == self.pack_template.selected_value), None)
        self.pack_format.items = selected['formats'] if selected else []
        self.generate.enabled = bool(selected)

    @handle('generate', 'click')
    def generate_click(self, **event_args):
        filters = self.filters()
        filters.update(template=self.pack_template.selected_value, format=self.pack_format.selected_value)
        result = anvil.server.call('fw_report', 'artifact_start', filters)
        self.artifact_id = result.get('artifact_id')
        self.artifact_status.text = result.get('message', result.get('status', ''))
        self.generate.enabled = not bool(self.artifact_id)

    def refresh_status(self):
        result = anvil.server.call('fw_refresh')
        ready = result['state'] == 'ready'
        self.refresh_button.enabled = ready and result.get('can_start', False) and not result.get('active') and not self.busy
        if not ready:
            self.worker.text = result['message']
            return
        self.worker.text = '{} · Last seen {}'.format('Worker online' if result['worker_online'] else 'Worker offline. Authorized requests will wait in the queue.', result['worker_seen_at'] or 'unknown')
        job = result.get('active') or result.get('recent')
        if job:
            self.progress.text = '{} · {}\nUploaded {} / {} bytes · Verified {} / {} files\n{}'.format(job['status'], job['step'] or '', job['bytes_uploaded'], job['bytes_total'], job['files_verified'], job['files_total'], job['error'] or '')
        latest = result.get('latest')
        self.last_success.text = 'Last successful upload {}'.format(latest['finished_at'] if latest else 'unavailable')
        recent = result.get('recent')
        self.last_failure.text = 'Most recent job failed · {}'.format(recent['error']) if recent and recent['status'] == 'failed' else 'Earlier failure history requires the administrator history service.'

    @handle('refresh_button', 'click')
    def refresh_click(self, **event_args):
        self.busy = True
        self.refresh_button.enabled = False
        self.ack.text = 'Submitting refresh request…'
        try:
            result = anvil.server.call('fw_refresh', 'request')
            self.ack.text = ('Refresh queued.' if result.get('created') else 'Joined the active refresh.') if result['state'] == 'ready' else result['message']
        finally:
            self.busy = False
        self.refresh_status()

    @handle('poll', 'tick')
    def poll_tick(self, **event_args):
        if self.view == 'refresh' and not self.busy:
            self.refresh_status()
        elif self.view == 'packs' and self.artifact_id:
            result = self.service('artifact_status', artifact_id=self.artifact_id)
            self.artifact_status.text = result.get('message', result.get('status', ''))
            if result.get('status') == 'completed':
                artifact = self.service('artifact_download', artifact_id=self.artifact_id)
                self.download.url = artifact.get('media')
                self.download.visible = artifact['state'] == 'ready' and bool(artifact.get('media'))
            if result.get('status') in ('completed', 'failed'):
                self.artifact_id = None
                self.generate.enabled = True

    def hidden(self, **event_args):
        self.poll.interval = 0

    def shown(self, **event_args):
        self.poll.interval = 5 if self.view in ('refresh', 'packs') else 0
