from django.conf import settings


def create_adapter():
    if settings.BROKER_ADAPTER == "mock":
        from .mock import MockBrokerAdapter
        return MockBrokerAdapter()
    if settings.BROKER_ADAPTER == "finflock":
        from .finflock_adapter import FinFlockBrokerAdapter
        return FinFlockBrokerAdapter()
    raise ValueError("BROKER_ADAPTER must be exactly finflock or mock")
