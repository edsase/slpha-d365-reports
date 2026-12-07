from anvil import *
import anvil.server
from ._anvil_designer import ReportRowTemplate
class ReportRow(ReportRowTemplate):
    def __init__(self, **properties):
        super().__init__(**properties)
    @handle('open_row', 'click')
    def open_row_click(self, **event_args):
        if self.item.get('drillable', True):
            self.parent.raise_event('x-drilldown', item=self.item)
        else:
            alert('{}\nDate {}\nDebit {} · Credit {} · Net {}'.format(self.item['name'], self.item.get('date', 'Unavailable'), self.item['actual'], self.item['comparison'], self.item['variance']), title='Ledger entry')
