from ._anvil_designer import Form1Template
from anvil import *
import anvil.google.auth, anvil.google.drive
from anvil.google.drive import app_files
import anvil.media
import anvil.server
import anvil.users
from .. import SyncUI
from ..PowerBIReport import PowerBIReport

MONTHS = ['January', 'February', 'March', 'April', 'May', 'June', 'July', 'August', 'September', 'October', 'November', 'December']
REPORTS = [('Income statement', 'income_statement'), ('Balance sheet', 'balance_sheet'), ('Cash flow and bank balances', 'cash_flow'),
           ('Revenue analysis', 'revenue'), ('Expenditure analysis', 'expenditure'), ('Staff cost analysis', 'staff'),
           ('Working capital', 'working_capital'), ('Fixed assets', 'fixed_assets'), ('Exchange gains and losses', 'fx')]
PBI_FORMATS = [('PDF', 'PDF'), ('PowerPoint', 'PPTX'), ('PNG image', 'PNG')]
ALL_PAGES = '__all__'
VIEWS = ('powerbi', 'downloads')
TITLES = {'powerbi': 'Power BI dashboard', 'downloads': 'Downloads'}


class Form1(Form1Template):
    def __init__(self, **properties):
        super().__init__(**properties)
        self.session = {'state': 'signed_out'}
        self.workspace_panel.visible = False
        self.view = 'powerbi'
        self.loading = False
        self.ready = False
        self.powerbi_panel = None
        self.pbi_pages_loaded = False
        self.pbi_task = None
        self.pbi_format.items = PBI_FORMATS
        self.pbi_format.selected_value = 'PDF'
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
        if self.session['state'] == 'ready' and not self.session['can_view']:
            self.session = {'state': 'permission_denied', 'message': 'Your account cannot view the Power BI dashboard or the downloads. Contact your administrator.'}
        ready = self.session['state'] == 'ready'
        self.workspace_panel.visible = ready
        self.login_screen.visible = not ready
        self.login_message.text = self.session.get('message', '')
        self.gate_sign_out.visible = anvil.users.get_user() is not None
        self.sign_in.visible = self.session['state'] == 'signed_out'
        if not ready:
            return
        self.signed_in_email.text = self.session['email']
        self.load_context(None)
        self.show_view('powerbi')

    def navigate(self, key):
        def handler(**event_args):
            self.show_view(key)
        return handler

    # ---- filters (used by the downloads) ---------------------------------------------------------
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

    # ---- views ---------------------------------------------------------------------------------
    def show_view(self, key):
        if self.session['state'] != 'ready':
            return
        if self.powerbi_panel:
            self.powerbi_panel.stop()
        self.view = key
        for name in VIEWS:
            getattr(self, name + '_section').visible = name == key
        self.title.text = TITLES[key]
        if key == 'powerbi':
            if self.powerbi_panel is None:
                self.powerbi_panel = PowerBIReport()
                self.powerbi_host.add_component(self.powerbi_panel)
            self.powerbi_panel.resume()
        elif key == 'downloads' and not self.pbi_pages_loaded:
            self.load_pbi_pages()

    # ---- downloads -----------------------------------------------------------------------------
    def download(self, kind, report=None):
        if not self.ready:
            self.dl_status.text = self.notice.text or 'No published snapshot to download from yet.'
            return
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

    # ---- Power BI report pages (rendered by Power BI's Export To File API) ---------------------
    def load_pbi_pages(self):
        self.pbi_status.text = 'Loading the Power BI report pages…'
        result = SyncUI.call('pbi_pages')
        if not result or result['state'] != 'ready':
            self.pbi_status.text = (result or {}).get('message', 'The Power BI service did not respond.')
            return
        self.pbi_pages_loaded = True
        self.pbi_page.items = [('All pages', ALL_PAGES)] + [(page['title'], page['name']) for page in result['pages']]
        self.pbi_page.selected_value = ALL_PAGES
        self.pbi_download.enabled = True
        self.pbi_status.text = ''

    @handle('pbi_download', 'click')
    def pbi_download_click(self, **event_args):
        page = self.pbi_page.selected_value
        self.pbi_download.enabled = False
        result = SyncUI.call('pbi_export_start', None if page == ALL_PAGES else page, self.pbi_format.selected_value)
        if not result or result['state'] != 'started':
            self.pbi_status.text = (result or {}).get('message', 'The Power BI service did not respond.')
            self.pbi_download.enabled = True
            return
        self.pbi_task = result['task_id']
        self.pbi_status.text = 'Power BI is preparing the file…'
        self.pbi_poll.interval = 3

    @handle('pbi_poll', 'tick')
    def pbi_poll_tick(self, **event_args):
        if not self.pbi_task:
            self.pbi_poll.interval = 0
            return
        result = SyncUI.call('pbi_export_poll', self.pbi_task)
        if not result:
            return
        if not result['done']:
            self.pbi_status.text = 'Power BI is preparing the file… {}%'.format(result['percent'])
            return
        self.pbi_poll.interval = 0
        self.pbi_task = None
        self.pbi_download.enabled = True
        if result['error']:
            self.pbi_status.text = result['error']
            return
        anvil.media.download(result['media'])
        self.pbi_status.text = 'Downloaded {}.'.format(result['media'].name)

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
        anvil.users.logout(invalidate_client_objects=True)
        open_form('Form1')

    @handle('menu', 'click')
    def menu_click(self, **event_args):
        self.sidebar_visible = not getattr(self, 'sidebar_visible', True)
        self.sidebar_panel.visible = self.sidebar_visible

    def hidden(self, **event_args):
        self.pbi_poll.interval = 0
        if self.powerbi_panel:
            self.powerbi_panel.stop()

    def shown(self, **event_args):
        if self.powerbi_panel and self.view == 'powerbi':
            self.powerbi_panel.resume()
        self.pbi_poll.interval = 3 if self.pbi_task else 0
