from ._anvil_designer import SyncFileRowTemplate
import anvil.server
class SyncFileRow(SyncFileRowTemplate):
    def __init__(self, **properties):
        super().__init__(**properties)
