from ._anvil_designer import Form1Template
from anvil import *
import anvil.server
import anvil.users
from .. import SyncUI
from ..SyncPanel import SyncPanel

REPORTS = [('General ledger movements', 'movements'), ('Profit and loss', 'pl'), ('Balance sheet', 'balance_sheet'), ('Trial balance', 'trial_balance'), ('Department / project expenditure', 'expenditure'), ('Cash and bank book', 'cash'), ('Receivables and collections', 'receivables'), ('Payables and payment planning', 'payables'), ('Purchase commitments', 'commitments'), ('Inventory valuation', 'inventory'), ('Fixed assets', 'fixed_assets')]

class Form1(Form1Template):
    def __init__(self, **properties):
        super().__init__(**properties)
        self.session = {'state': 'signed_out'}
        self.workspace_panel.visible = False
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
        self.report_type.selected_value = 'movements'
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
        self.sync_panel = None
        self.load_session()

    def load_session(self):
        self.poll.interval = 0
        if anvil.users.get_user() is None:
            self.session = {'state': 'signed_out', 'message': 'Sign in with your approved finance account.'}
        else:
            self.session = SyncUI.call('fw_session') or {'state': 'signed_out', 'message': "You don't have access to the workspace, or your session could not be verified. Contact your administrator."}
        ready = self.session['state'] == 'ready'
        self.workspace_panel.visible = ready
        self.login_screen.visible = not ready
        self.login_message.text = self.session.get('message', '')
        self.gate_sign_out.visible = anvil.users.get_user() is not None
        self.sign_in.visible = self.session['state'] == 'signed_out'
        if not ready:
            return
        self.signed_in_email.text = self.session['email']
        self.login.text = 'Sign out'
        for name in ('overview', 'reports', 'ask', 'packs'):
            getattr(self, 'nav_' + name).visible = self.session['can_view']
        self.nav_refresh.visible = bool(self.session['can_view'])
        self.nav_admin.visible = bool(self.session['is_admin'] or self.session.get('can_admin_sync'))
        if self.session['can_view']:
            self.load_metadata()
            self.show_view('overview')
        elif self.session['can_sync']:
            self.show_view('refresh')
        else:
            self.show_view('admin')

    def navigate(self, key):
        def handler(**event_args):
            self.show_view(key)
        return handler

    def filters(self):
        return {'company': self.company.selected_value, 'period': self.period.selected_value, 'currency': self.currency.selected_value, 'snapshot': self.snapshot, 'report': self.report_type.selected_value, 'account': self.account, 'department': self.department.text, 'project': self.project.text, 'comparison': self.comparison.selected_value}

    def service(self, action, **kwargs):
        return SyncUI.call('fw_report', action, self.filters(), **kwargs) or {'state':'not_connected','message':'Service unavailable. Check your connection and access.'}

    def show_view(self, key):
        if self.session['state'] != 'ready':
            return
        permission = 'is_admin' if key == 'admin' else 'can_view'
        if not (self.session.get(permission) or (key == 'admin' and self.session.get('can_admin_sync'))):
            return
        if self.sync_panel:
            self.sync_panel.stop()
        self.view = key
        for name in ('overview', 'reports', 'ask', 'packs', 'refresh', 'admin'):
            getattr(self, name + '_section').visible = name == key
        self.title.text = {'overview':'Executive overview','reports':'Financial reports','ask':'Ask Finance','packs':'Report packs','refresh':'Data refresh','admin':'Administration'}[key]
        self.poll.interval = 5 if key == 'packs' else 0
        if key == 'overview':
            self.load_dashboard()
        elif key == 'refresh':
            if self.sync_panel is None:
                self.sync_panel = SyncPanel()
                self.sync_host.add_component(self.sync_panel)
            self.sync_panel.resume()
        elif key == 'reports':
            self.load_report()
        elif key == 'packs':
            result = self.service('artifact_templates')
            self.templates = result.get('templates', []) if result['state'] == 'ready' else []
            self.pack_template.items = [(t['name'], t['id']) for t in self.templates]
            self.pack_changed()
            self.notice.text = result.get('message', 'Select an available template.')
        elif key == 'admin':
            from ..SyncAdmin import SyncAdmin
            self.admin_host.clear()
            self.admin_host.add_component(SyncAdmin())

    def load_metadata(self):
        result = self.service('metadata')
        self.notice.text = result.get('message', '')
        if result['state'] == 'ready':
            for name, field in [('company','companies'), ('period','periods'), ('currency','currencies')]:
                control = getattr(self, name)
                control.items = [(x['name'], x['id']) for x in result[field]]
                control.selected_value = result[field][0]['id'] if result[field] else None
            self.snapshot = result.get('snapshot')
            self.cutoff = result.get('cutoff', 'Unavailable')
            self.uploaded = result.get('uploaded_at', 'Unavailable')
        self.update_context()

    def update_context(self):
        self.context.text = '{} · {} · {} · Snapshot {} | Financial cutoff {} | Uploaded {}'.format(self.company.selected_value or 'Company unavailable', self.period.selected_value or 'Period unavailable', self.currency.selected_value or 'Currency unavailable', self.snapshot or 'unavailable', getattr(self, 'cutoff', 'unavailable'), getattr(self, 'uploaded', 'unavailable'))

    def context_changed(self, **event_args):
        self.page = 0
        self.account = None
        # Keep the immutable snapshot from metadata across filter changes.
        self.update_context()
        self.show_view(self.view)

    def load_dashboard(self):
        result = self.service('dashboard')
        names = ['Revenue', 'Operating expenses', 'Operating profit', 'Net profit', 'Cashbook balance', 'Receivables', 'Overdue receivables', 'Payables', 'Budget variance']
        self.metrics.items = result.get('metrics', []) if result['state'] == 'ready' else [{'name': n, 'value': '—', 'detail': result['state'].replace('_', ' ').capitalize()} for n in names]
        self.notice.text = result.get('message', '')
        for name in ('trend', 'budget', 'departments', 'ageing'):
            chart = getattr(self, name)
            traces = result.get('charts', {}).get(name, []) if result['state'] == 'ready' else []
            if name == 'trend':
                for trace in traces:
                    if trace.get('type') == 'bar':
                        trace.setdefault('marker', {})['color'] = ['#176b2c', '#243db5']
            chart.data = traces
            chart.layout = {'paper_bgcolor':'#ffffff','plot_bgcolor':'#ffffff','font':{'color':'#59695f'}, 'margin':{'l':45,'r':15,'t':20,'b':35}, 'annotations': [] if chart.data else [{'text':'Awaiting validated reporting data','showarrow':False,'xref':'paper','yref':'paper','x':0.5,'y':0.5}]}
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

    @handle('load_latest', 'click')
    def load_latest_click(self, **event_args):
        self.load_metadata()
        self.show_view(self.view)

    @handle('sign_in', 'click')
    def sign_in_click(self, **event_args):
        self.sign_in.enabled = False
        try:
            user = anvil.users.login_with_form(
                show_signup_option=False,
                remember_by_default=False,
                allow_cancel=True,
            )
            if user is not None:
                self.load_session()
            else:
                self.login_message.text = 'Sign-in cancelled. Select Sign in to try again.'
        finally:
            self.sign_in.enabled = True

    @handle('login', 'click')
    @handle('gate_sign_out', 'click')
    def sign_out_click(self, **event_args):
        self.poll.interval = 0
        self.workspace_panel.visible = False
        if self.sync_panel:
            self.sync_panel.stop()
        anvil.users.logout(invalidate_client_objects=True)
        open_form('Form1')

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
        result = SyncUI.call('fw_report', 'artifact_start', filters) or {'state':'not_connected','message':'Artifact service unavailable.'}
        self.artifact_id = result.get('artifact_id')
        self.artifact_status.text = result.get('message', result.get('status', ''))
        self.generate.enabled = not bool(self.artifact_id)

    @handle('poll', 'tick')
    def poll_tick(self, **event_args):
        if self.view == 'packs' and self.artifact_id:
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
        if self.sync_panel:
            self.sync_panel.stop()

    def shown(self, **event_args):
        if self.sync_panel and self.view == 'refresh':
            self.sync_panel.resume()
        self.poll.interval = 5 if self.session['state'] == 'ready' and self.view == 'packs' else 0
