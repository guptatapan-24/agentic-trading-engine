"""Deployment defaults for new instruments, fills and flows.

An NSE deployment (Zerodha Kite through FinFlock Broker) defaults to INR on NSE with the XNSE calendar; an IBKR
deployment trading US stocks sets DEFAULT_ACCOUNT_CURRENCY=USD and DEFAULT_INSTRUMENT_EXCHANGE=SMART. The functions are
model-field defaults (callables, so the database keeps no deployment value) and API defaults.
"""

from django.conf import settings

TRADING_CALENDAR_BY_EXCHANGE = {
    "NSE": "XNSE",
    "NFO": "XNSE",
    "CDS": "XNSE",
    "XNSE": "XNSE",
    "BSE": "XBOM",
    "BFO": "XBOM",
    "BOM": "XBOM",
    "XBOM": "XBOM",
}
INR_EXCHANGES = frozenset({"NSE", "NFO", "CDS", "BSE", "BFO", "BOM", "XNSE", "XBOM"})


def default_currency():
    return str(getattr(settings, "DEFAULT_ACCOUNT_CURRENCY", "INR") or "INR").strip().upper()


def default_exchange():
    return str(getattr(settings, "DEFAULT_INSTRUMENT_EXCHANGE", "NSE") or "NSE").strip().upper()


def trading_calendar_for(exchange, primary_exchange="", currency=""):
    """The exchange calendar for a listing (XNSE for NSE/NFO, XBOM for BSE/BFO, XNYS otherwise)."""
    for value in (primary_exchange, exchange):
        normalized = str(value or "").strip().upper()
        if normalized in TRADING_CALENDAR_BY_EXCHANGE:
            return TRADING_CALENDAR_BY_EXCHANGE[normalized]
    return "XNSE" if str(currency or "").strip().upper() == "INR" else "XNYS"


def default_trading_calendar():
    return trading_calendar_for(default_exchange(), currency=default_currency())


def is_inr(currency=None):
    return str(currency or default_currency()).strip().upper() == "INR"


DERIVATIVE_EXCHANGE = {"NSE": "NFO", "BSE": "BFO"}


def default_option_exchange():
    """Where listed options of the default exchange trade (NFO for NSE, BFO for BSE, SMART for an IBKR deployment)."""
    exchange = default_exchange()
    return DERIVATIVE_EXCHANGE.get(exchange, exchange if exchange in {"NFO", "BFO"} else "SMART")
