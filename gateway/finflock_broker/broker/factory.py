from django.conf import settings


def create_adapter():
    if settings.BROKER_ADAPTER == "mock":
        from .mock import MockBrokerAdapter
        return MockBrokerAdapter()
    if settings.BROKER_ADAPTER == "finflock":
        from .finflock_adapter import FinFlockBrokerAdapter
        if getattr(settings, "FINFLOCK_KITE_SIMULATOR", False):
            from .finflock.simulator import factories
            client_factory, ticker_factory = factories()
            return FinFlockBrokerAdapter(client_factory=client_factory, ticker_factory=ticker_factory)
        return FinFlockBrokerAdapter()
    raise ValueError("BROKER_ADAPTER must be exactly finflock or mock")
