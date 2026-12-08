from ._anvil_designer import ReportBlockTemplate


class ReportBlock(ReportBlockTemplate):
    """One table or chart. Item keys: title, note, data (Plotly traces), layout, height."""
    def __init__(self, **properties):
        super().__init__(**properties)
