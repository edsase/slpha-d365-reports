from ._anvil_designer import MapRowTemplate


class MapRow(MapRowTemplate):
    """One account mapping. Item keys: account, name, options, label, confirmed, suggestion."""
    def __init__(self, **properties):
        super().__init__(**properties)
