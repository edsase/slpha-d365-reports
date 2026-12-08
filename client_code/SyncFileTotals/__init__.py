from ._anvil_designer import SyncFileTotalsTemplate
import anvil.server
class SyncFileTotals(SyncFileTotalsTemplate):
    def __init__(self, **properties):
        super().__init__(**properties)
