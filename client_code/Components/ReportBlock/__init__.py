from ._anvil_designer import ReportBlockTemplate
import anvil.server
import anvil.google.auth, anvil.google.drive
from anvil.google.drive import app_files


class ReportBlock(ReportBlockTemplate):
    """One table or chart. Item keys: title, note, data (Plotly traces), layout, height."""
    def __init__(self, **properties):
        super().__init__(**properties)
