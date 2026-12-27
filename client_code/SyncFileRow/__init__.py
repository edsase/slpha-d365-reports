from ._anvil_designer import SyncFileRowTemplate
import anvil.google.auth, anvil.google.drive
from anvil.google.drive import app_files
import anvil.server
class SyncFileRow(SyncFileRowTemplate):
    def __init__(self, **properties):
        super().__init__(**properties)
