from ._anvil_designer import MapRowTemplate
import anvil.server
import anvil.google.auth, anvil.google.drive
from anvil.google.drive import app_files


class MapRow(MapRowTemplate):
    """One account mapping. Item keys: account, name, options, label, confirmed, suggestion."""
    def __init__(self, **properties):
        super().__init__(**properties)
