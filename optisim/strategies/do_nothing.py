class DoNothing:
    """Test strategy: never trades."""

    def on_tick(self, exchange):
        pass
