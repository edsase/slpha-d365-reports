from ._anvil_designer import PointRowTemplate


class PointRow(PointRowTemplate):
    """One commentary point. Item keys: tag, text."""
    def __init__(self, **properties):
        super().__init__(**properties)
