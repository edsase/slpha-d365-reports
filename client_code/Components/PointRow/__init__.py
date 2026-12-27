from ._anvil_designer import PointRowTemplate
import anvil.server
import anvil.google.auth, anvil.google.drive
from anvil.google.drive import app_files


class PointRow(PointRowTemplate):
    """One commentary point. Item keys: tag, text."""
    def __init__(self, **properties):
        super().__init__(**properties)
