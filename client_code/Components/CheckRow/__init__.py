from ._anvil_designer import CheckRowTemplate
import anvil.server
import anvil.google.auth, anvil.google.drive
from anvil.google.drive import app_files


class CheckRow(CheckRowTemplate):
    """One data exception. Item keys: severity, check, detail, samples."""
    def __init__(self, **properties):
        super().__init__(**properties)
