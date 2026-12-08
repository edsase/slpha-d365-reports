from ._anvil_designer import CheckRowTemplate


class CheckRow(CheckRowTemplate):
    """One data exception. Item keys: severity, check, detail, samples."""
    def __init__(self, **properties):
        super().__init__(**properties)
