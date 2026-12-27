from ._anvil_designer import Form1Template
from anvil import *
import anvil.google.auth, anvil.google.drive
from anvil.google.drive import app_files
import anvil.media
import anvil.server
import anvil.users
from .. import SyncUI
from ..SyncPanel import SyncPanel
from ..PowerBIReport import PowerBIReport

AI_PRESETS = [('Executive summary', 'summary'), ('Explain the main variances', 'variance'), ('Key risks and decisions for EXCO', 'risks'),
              ('Cash and working capital', 'cash'), ('Check the data quality', 'checks'), ('Ask my own question', 'custom')]
MONTHS = ['January', 'February', 'March', 'April', 'May', 'June', 'July', 'August', 'September', 'October', 'November', 'December']
REPORTS = [('Income statement', 'income_statement'), ('Balance sheet', 'balance_sheet'), ('Cash flow and bank balances', 'cash_flow'),
           ('Revenue analysis', 'revenue'), ('Expenditure analysis', 'expenditure'), ('Staff cost analysis', 'staff'),
           ('Working capital', 'working_capital'), ('Fixed assets', 'fixed_assets'), ('Exchange gains and losses', 'fx')]
VIEWS = ('exco', 'reports', 'powerbi', 'checks', 'ai', 'downloads', 'mappings', 'refresh', 'admin')
TITLES = {'exco': 'EXCO summary', 'reports': 'Director reports', 'powerbi': 'Power BI dashboard', 'checks': 'Data checks', 'ai': 'AI analysis', 'downloads': 'Downloads',
          'mappings': 'Mappings', 'refresh': 'Data refresh', 'admin': 'Administration'}


class Form1(Form1Template):
    def __init__(self, **properties):
        super().__init__(**properties)
        self.session = {'state': 'signed_out'}
        self.workspace_panel.visible = False
        self.view = 'exco'
        self.loading = False
        self.sync_panel = None
        self.groups = []
        self.ai_history = []
        self.ai_task = None
        self.card_tasks = {}   # 'exco' / 'report' -> task id of a Claude summary being generated
        self.card_text = {}    # 'exco' / 'report:<key>' -> finished Claude text
        self.powerbi_panel = None
        self.ai_preset.items = AI_PRESETS
        self.ai_preset.selected_value = 'summary'
        for key in VIEWS:
            getattr(self, 'nav_' + key).set_event_handler('click', self.navigate(key))
        self.report_type.items = REPORTS
        self.report_type.selected_value = 'income_statement'
        self.month.items = [(name, i + 1) for i, name in enumerate(MONTHS)]
        self.set_event_handler('hide', self.hidden)
        self.set_event_handler('show', self.shown)
        self.load_session()

    # ---- session -------------------------------------------------------------------------------
    def load_session(self):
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
        for key in ('exco', 'reports', 'powerbi', 'checks', 'ai', 'downloads'):
            getattr(self, 'nav_' + key).visible = bool(self.session['can_view'])
        self.nav_mappings.visible = bool(self.session['can_sync'])
        self.nav_refresh.visible = bool(self.session['can_view'])
        self.nav_admin.visible = bool(self.session['is_admin'] or self.session.get('can_admin_sync'))
        if self.session['can_view']:
            self.load_context(None)
            self.show_view('exco')
        elif self.session['can_sync']:
            self.show_view('refresh')
        else:
            self.show_view('admin')

    def navigate(self, key):
        def handler(**event_args):
            self.show_view(key)
        return handler

    # ---- filters -------------------------------------------------------------------------------
    def load_context(self, company, year=None, month=None):
        result = SyncUI.call('fin_context', company)
        self.loading = True
        try:
            if not result or result['state'] != 'ready':
                self.notice.text = (result or {}).get('message', 'Reporting service unavailable.')
                self.context.text = 'No published snapshot'
                self.ready = False
                return
            self.ready = True
            self.company.items = result['companies']
            self.company.selected_value = result['company']
            self.year.items = [(str(y), y) for y in result['years']]
            self.year.selected_value = year or result['year']
            self.month.selected_value = month or result['month']
            self.periods = set(result['periods'])
            self.context.text = '{} · Snapshot {} · export completed {} · latest complete month {}'.format(
                result['company'], result['snapshot'][:8], result['cutoff'], result['complete_month'] or 'none')
            self.notice.text = ''
        finally:
            self.loading = False

    def selection(self):
        return self.company.selected_value, self.year.selected_value, self.month.selected_value

    @handle('company', 'change')
    def company_changed(self, **event_args):
        if not self.loading:
            self.load_context(self.company.selected_value)
            self.show_view(self.view)

    @handle('year', 'change')
    @handle('month', 'change')
    def period_changed(self, **event_args):
        if not self.loading:
            self.show_view(self.view)

    @handle('report_type', 'change')
    def report_changed(self, **event_args):
        if self.view == 'reports':
            self.load_report()
            self.show_card('report')

    # ---- views ---------------------------------------------------------------------------------
    def show_view(self, key):
        if self.session['state'] != 'ready':
            return
        allowed = {'mappings': self.session['can_sync'], 'admin': self.session['is_admin'] or self.session.get('can_admin_sync')}
        if not allowed.get(key, self.session['can_view']):
            return
        if self.sync_panel:
            self.sync_panel.stop()
        if self.powerbi_panel:
            self.powerbi_panel.stop()
        self.view = key
        for name in VIEWS:
            getattr(self, name + '_section').visible = name == key
        self.title.text = TITLES[key]
        has_data = getattr(self, 'ready', False)
        self.set_poll()
        if key == 'powerbi':
            if self.powerbi_panel is None:
                self.powerbi_panel = PowerBIReport()
                self.powerbi_host.add_component(self.powerbi_panel)
            self.powerbi_panel.resume()
            return
        if key in ('exco', 'reports', 'checks', 'ai', 'downloads', 'mappings') and not has_data:
            return
        if key == 'exco':
            self.load_exco()
            self.show_card('exco')
        elif key == 'reports':
            self.load_report()
            self.show_card('report')
        elif key == 'checks':
            self.load_checks()
        elif key == 'mappings':
            self.load_mappings()
        elif key == 'refresh':
            if self.sync_panel is None:
                self.sync_panel = SyncPanel()
                self.sync_host.add_component(self.sync_panel)
            self.sync_panel.resume()
        elif key == 'admin':
            from ..SyncAdmin import SyncAdmin
            self.admin_host.clear()
            self.admin_host.add_component(SyncAdmin())

    def load_exco(self):
        result = SyncUI.call('fin_report', 'exco', *self.selection())
        self.exco_blocks.items = result['blocks'] if result and result['state'] == 'ready' else []
        self.points.items = result['points'] if result and result['state'] == 'ready' else []
        self.notice.text = self.notice_for(result)
        self.subtitle.text = 'Reporting month {} · amounts in SLE'.format(result['period']) if result and result['state'] == 'ready' else ''

    def load_report(self):
        result = SyncUI.call('fin_report', self.report_type.selected_value, *self.selection())
        self.report_blocks.items = result['blocks'] if result and result['state'] == 'ready' else []
        self.notice.text = self.notice_for(result)

    def notice_for(self, result):
        if not result:
            return 'The reporting service did not respond.'
        if result['state'] != 'ready':
            return result['message']
        return ' '.join(result.get('notes', []))

    def load_checks(self):
        result = SyncUI.call('fin_checks', *self.selection())
        if not result or result['state'] != 'ready':
            self.checks.items = []
            self.notice.text = self.notice_for(result)
            return
        s = result['summary']
        self.checks_summary.text = '{} high priority · {} medium · {} information · {} passed'.format(s['high'], s['medium'], s['info'], s['ok'])
        self.checks.items = result['items']
        self.notice.text = ''

    # ---- AI analysis ---------------------------------------------------------------------------
    @handle('ai_run', 'click')
    def ai_run_click(self, **event_args):
        preset, question = self.ai_preset.selected_value, (self.ai_question.text or '').strip()
        if preset == 'custom' and not question:
            self.ai_status.text = 'Enter a question first.'
            return
        self.ai_run.enabled = False
        self.ai_status.text = 'Starting the analysis…'
        self.ai_label = dict((value, label) for label, value in AI_PRESETS)[preset] + (': ' + question if question else '')
        result = SyncUI.call('fin_ai_start', preset, question, None, self.ai_history)
        if not result or result['state'] != 'started':
            self.ai_status.text = (result or {}).get('message', 'The analysis service did not respond.')
            self.ai_run.enabled = True
            return
        self.ai_task = result['task_id']
        self.ai_output.content = ''
        self.set_poll()
        self.ai_status.text = 'Claude is analysing the data. This can take a minute…'

    def set_poll(self):
        self.ai_poll.interval = 2 if self.ai_task or self.card_tasks else 0

    @handle('ai_poll', 'tick')
    def ai_poll_tick(self, **event_args):
        if self.ai_task:
            self.poll_analysis()
        for card in list(self.card_tasks):
            self.poll_card(card)
        self.set_poll()

    def poll_analysis(self):
        result = SyncUI.call('fin_ai_poll', self.ai_task)
        if not result:
            return
        # Escape raw HTML so ledger text echoed by the model can never become markup.
        self.ai_output.content = result['text'].replace('<', '&lt;')
        if not result['done']:
            return
        self.ai_task = None
        self.ai_run.enabled = True
        if result['error']:
            self.ai_status.text = result['error']
            return
        self.ai_history = (self.ai_history + [{'role': 'user', 'content': self.ai_label}, {'role': 'assistant', 'content': result['text']}])[-6:]
        usage = result['usage'] or {}
        self.ai_status.text = 'Done. Ask a follow-up or start a new conversation. ({:,} tokens in, {:,} out)'.format(usage.get('input', 0), usage.get('output', 0))
        self.ai_question.text = ''

    # ---- Claude summaries on the EXCO summary and Director reports pages ------------------------
    def card_parts(self, card):
        """(cache key, preset, report key, output, status, button) for the 'exco' or 'report' panel."""
        if card == 'exco':
            return 'exco', 'exco', None, self.exco_ai_output, self.exco_ai_status, self.exco_ai_run
        key = self.report_type.selected_value
        return 'report:' + key, 'director_report', key, self.report_ai_output, self.report_ai_status, self.report_ai_run

    def show_card(self, card, force=False):
        """Show the Claude text for this page, generating it when there is none yet (or when `force`)."""
        cache_key, preset, report, output, status, button = self.card_parts(card)
        if not force and cache_key in self.card_text:
            output.content = self.card_text[cache_key]
            status.text = ''
            return
        output.content = ''
        if card in self.card_tasks:
            same = self.card_tasks[card]['key'] == cache_key
            status.text = 'Claude is writing this from the last three months of data. This can take a minute…' if same else 'Claude is finishing another report. This one starts next.'
            return
        button.enabled = False
        status.text = 'Starting Claude…'
        result = SyncUI.call('fin_ai_start', preset, '', report, [])
        if not result or result['state'] != 'started':
            status.text = (result or {}).get('message', 'The analysis service did not respond.')
            button.enabled = True
            return
        self.card_tasks[card] = {'task': result['task_id'], 'key': cache_key}
        status.text = 'Claude is writing this from the last three months of data. This can take a minute…'
        self.set_poll()

    def poll_card(self, card):
        job = self.card_tasks[card]
        result = SyncUI.call('fin_ai_poll', job['task'])
        if not result:
            return
        parts = self.card_parts(card)
        showing = parts[0] == job['key']
        if showing:
            parts[3].content = result['text'].replace('<', '&lt;')
        if not result['done']:
            return
        del self.card_tasks[card]
        parts[5].enabled = True
        if result['error']:
            if showing:
                parts[4].text = result['error']
            return
        self.card_text[job['key']] = result['text'].replace('<', '&lt;')
        if self.view == ('exco' if card == 'exco' else 'reports'):
            self.show_card(card)

    @handle('exco_ai_run', 'click')
    def exco_ai_run_click(self, **event_args):
        self.show_card('exco', force=True)

    @handle('report_ai_run', 'click')
    def report_ai_run_click(self, **event_args):
        self.show_card('report', force=True)

    @handle('ai_clear', 'click')
    def ai_clear_click(self, **event_args):
        self.ai_history = []
        self.ai_output.content = 'The analysis will appear here.'
        self.ai_status.text = ''
        self.ai_question.text = ''

    # ---- downloads -----------------------------------------------------------------------------
    def download(self, kind, report=None):
        self.dl_status.text = 'Preparing the file. Large ledgers can take a minute.'
        buttons = (self.dl_workbook, self.dl_report, self.dl_deck)
        for b in buttons:
            b.enabled = False
        try:
            media = SyncUI.call('fin_download', kind, *self.selection(), report)
            if media is not None:
                anvil.media.download(media)
                self.dl_status.text = 'Downloaded {}.'.format(media.name)
            else:
                self.dl_status.text = ''
        finally:
            for b in buttons:
                b.enabled = True

    @handle('dl_workbook', 'click')
    def dl_workbook_click(self, **event_args):
        self.download('xlsx')

    @handle('dl_report', 'click')
    def dl_report_click(self, **event_args):
        self.download('xlsx', self.report_type.selected_value)

    @handle('dl_deck', 'click')
    def dl_deck_click(self, **event_args):
        self.download('pptx')

    # ---- mappings ------------------------------------------------------------------------------
    def load_mappings(self):
        if not self.groups:
            self.groups = SyncUI.call('fin_mapping_groups') or []
            self.map_group.items = [(g['title'], g['key']) for g in self.groups]
            self.map_group.selected_value = self.groups[0]['key'] if self.groups else None
        if self.map_group.selected_value:
            self.map_rows.items = SyncUI.call('fin_mapping_rows', self.company.selected_value, self.map_group.selected_value) or []

    @handle('map_group', 'change')
    def map_group_changed(self, **event_args):
        self.load_mappings()

    @handle('map_prefill', 'click')
    def map_prefill_click(self, **event_args):
        self.map_rows.items = SyncUI.call('fin_mapping_prefill', self.company.selected_value, self.map_group.selected_value) or []
        self.notice.text = 'Suggestions were added for unmapped accounts. Review them, then save to confirm.'

    @handle('map_save', 'click')
    def map_save_click(self, **event_args):
        changes = [{'account': row['account'], 'label': row['label']} for row in self.map_rows.items]
        self.map_rows.items = SyncUI.call('fin_mapping_save', self.company.selected_value, self.map_group.selected_value, changes) or []
        self.notice.text = 'Mappings saved and confirmed. Reports now use them.'

    # ---- sign in / out ---------------------------------------------------------------------------
    @handle('sign_in', 'click')
    def sign_in_click(self, **event_args):
        self.sign_in.enabled = False
        try:
            user = anvil.users.login_with_form(show_signup_option=False, remember_by_default=False, allow_cancel=True)
            if user is not None:
                self.load_session()
            else:
                self.login_message.text = 'Sign-in cancelled. Select Sign in to try again.'
        finally:
            self.sign_in.enabled = True

    @handle('login', 'click')
    @handle('gate_sign_out', 'click')
    def sign_out_click(self, **event_args):
        self.workspace_panel.visible = False
        if self.sync_panel:
            self.sync_panel.stop()
        anvil.users.logout(invalidate_client_objects=True)
        open_form('Form1')

    @handle('menu', 'click')
    def menu_click(self, **event_args):
        self.sidebar_visible = not getattr(self, 'sidebar_visible', True)
        self.sidebar_panel.visible = self.sidebar_visible

    def hidden(self, **event_args):
        self.ai_poll.interval = 0
        if self.powerbi_panel:
            self.powerbi_panel.stop()
        if self.sync_panel:
            self.sync_panel.stop()

    def shown(self, **event_args):
        if self.powerbi_panel and self.view == 'powerbi':
            self.powerbi_panel.resume()
        self.set_poll()
        if self.sync_panel and self.view == 'refresh':
            self.sync_panel.resume()
