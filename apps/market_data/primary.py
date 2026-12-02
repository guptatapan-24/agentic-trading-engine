"""Which market-data provider is primary, for the deployment and for one broker session.

Two gateway-backed providers exist: IBKR (the IB Gateway child) and KITE (Zerodha Kite, served by the FinFlock Broker
child, which speaks the same gateway contract). Both are "primary": FINNHUB is only ever a fallback. A broker session
that records its broker decides for itself (ZERODHA -> KITE, IBKR -> IBKR); otherwise the deployment default
`MARKET_DATA_PRIMARY_PROVIDER` decides.
"""

from django.conf import settings

IBKR = "IBKR"
KITE = "KITE"
FINNHUB = "FINNHUB"
#: Providers served through a broker gateway session. Every one of them is a primary provider.
GATEWAY_PROVIDERS = frozenset({IBKR, KITE})
#: Gateway-backed option chain providers (`OPTION_CHAIN_PROVIDER`): chain, qualification and quotes come from the
#: portfolio's gateway session.
GATEWAY_OPTION_CHAIN_PROVIDERS = frozenset({IBKR, KITE})
LIVE_SOURCES = {IBKR: "ibkr_live", KITE: "kite_live"}
HISTORICAL_SOURCES = {IBKR: "ibkr_historical", KITE: "kite_historical"}
BROKER_PROVIDERS = {"IBKR": IBKR, "ZERODHA": KITE}


def primary_provider():
    """The deployment's primary market-data provider (IBKR when unset or unknown)."""
    value = str(getattr(settings, "MARKET_DATA_PRIMARY_PROVIDER", IBKR) or IBKR).strip().upper()
    return value if value in GATEWAY_PROVIDERS else IBKR


def session_broker(session):
    """The broker a gateway session records (IBKR / ZERODHA), or None when the session does not say."""
    value = str(getattr(session, "broker", "") or "").strip().upper() if session is not None else ""
    return value or None


def session_provider(session=None):
    """The primary market-data provider for one gateway session."""
    broker = session_broker(session)
    if broker in BROKER_PROVIDERS:
        return BROKER_PROVIDERS[broker]
    return primary_provider()


def is_kite_session(session):
    """Whether the session itself records a Zerodha (Kite / FinFlock Broker) broker. A session that records no broker
    is not assumed to be one, whatever the deployment default."""
    return session_broker(session) == "ZERODHA"


def option_chain_provider():
    """`OPTION_CHAIN_PROVIDER`, upper-cased."""
    return str(getattr(settings, "OPTION_CHAIN_PROVIDER", IBKR) or IBKR).strip().upper()


def uses_gateway_option_chain():
    """Whether option chains, qualification and quotes come from the gateway session (IBKR or KITE)."""
    return option_chain_provider() in GATEWAY_OPTION_CHAIN_PROVIDERS


def default_payload_provider(payload):
    """Provider of a raw event that does not name one (legacy gateway builds), inferred from its source."""
    source = str(payload.get("source") or "").strip().lower()
    if source.startswith("finnhub"):
        return FINNHUB
    if source.startswith("kite"):
        return KITE
    return IBKR
