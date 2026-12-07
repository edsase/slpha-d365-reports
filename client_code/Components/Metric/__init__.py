from ._anvil_designer import MetricTemplate
class Metric(MetricTemplate):
    def __init__(self, **properties):
        super().__init__(**properties)
