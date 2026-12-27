from ._anvil_designer import SyncFileTotalsTemplate
import anvil.google.auth, anvil.google.drive
from anvil.google.drive import app_files
import anvil.server
class SyncFileTotals(SyncFileTotalsTemplate):
    def __init__(self, **properties):
        super().__init__(**properties)
