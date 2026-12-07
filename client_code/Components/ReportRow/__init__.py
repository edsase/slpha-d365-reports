from anvil import *
import anvil.server
from ._anvil_designer import ReportRowTemplate
class ReportRow(ReportRowTemplate):
    def __init__(self, **properties):
        super().__init__(**properties)
    @handle('open_row', 'click')
    def open_row_click(self, **event_args):
        self.parent.raise_event('x-drilldown', item=self.item)
