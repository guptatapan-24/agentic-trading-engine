"""Stable contract identities and engine <-> Kite symbol aliases (zerodha.md section 5.1)."""

import hashlib

#: Engine index symbol -> (Kite exchange, Kite tradingsymbol, Kite F&O `name`).
#: The F&O name is the `trading_class` of its options and futures.
INDEX_ALIASES = {
    "NIFTY50": ("NSE", "NIFTY 50", "NIFTY"),
    "BANKNIFTY": ("NSE", "NIFTY BANK", "BANKNIFTY"),
    "FINNIFTY": ("NSE", "NIFTY FIN SERVICE", "FINNIFTY"),
    "MIDCPNIFTY": ("NSE", "NIFTY MID SELECT", "MIDCPNIFTY"),
    "NIFTYNXT50": ("NSE", "NIFTY NEXT 50", "NIFTYNXT50"),
    "INDIAVIX": ("NSE", "INDIA VIX", ""),
    "SENSEX": ("BSE", "SENSEX", "SENSEX"),
    "BANKEX": ("BSE", "BANKEX", "BANKEX"),
}
#: Well-known instrument tokens, used only as a cross-check of the master.
KNOWN_INDEX_TOKENS = {"NIFTY 50": 256265, "NIFTY BANK": 260105}

KITE_INDEX_TO_ENGINE = {(exchange, symbol): engine for engine, (exchange, symbol, _name) in INDEX_ALIASES.items()}
FNO_NAME_TO_ENGINE_INDEX = {name: engine for engine, (_exchange, _symbol, name) in INDEX_ALIASES.items() if name}
#: Engine spellings people type for the same index.
SEARCH_SYNONYMS = {
    "NIFTY": "NIFTY50", "NIFTY 50": "NIFTY50", "NIFTY BANK": "BANKNIFTY", "NIFTYBANK": "BANKNIFTY",
    "VIX": "INDIAVIX", "INDIA VIX": "INDIAVIX",
}

FNO_EXCHANGES = {"NFO", "BFO"}
EQUITY_EXCHANGES = {"NSE", "BSE"}
#: The F&O exchange an underlying exchange lists derivatives on.
DERIVATIVE_EXCHANGE = {"NSE": "NFO", "BSE": "BFO"}
UNDERLYING_EXCHANGE = {"NFO": "NSE", "BFO": "BSE"}


#: Largest integer a browser holds exactly (JavaScript Number.MAX_SAFE_INTEGER, 2**53 - 1). The frontend parses
#: conids as numbers, so a larger conid is rounded there and comes back as an unknown contract.
MAX_SAFE_CONID = (1 << 53) - 1


def kite_conid(exchange, tradingsymbol):
    """Positive int53 from sha256("KITE:<exchange>:<tradingsymbol>"): first 8 bytes big-endian, low 53 bits, 0 -> 1."""
    digest = hashlib.sha256(f"KITE:{str(exchange).upper()}:{tradingsymbol}".encode("utf-8")).digest()
    value = int.from_bytes(digest[:8], "big") & MAX_SAFE_CONID
    return value or 1


def engine_symbol_for_index(exchange, tradingsymbol):
    return KITE_INDEX_TO_ENGINE.get((str(exchange).upper(), tradingsymbol))


def kite_index_for_engine(symbol):
    """(exchange, tradingsymbol) of an engine index symbol, or None."""
    key = str(symbol or "").strip().upper()
    key = SEARCH_SYNONYMS.get(key, key)
    alias = INDEX_ALIASES.get(key)
    return (alias[0], alias[1]) if alias else None


def fno_name_for_engine(symbol):
    """The Kite F&O `name` of an engine underlying symbol (NIFTY50 -> NIFTY, RELIANCE -> RELIANCE)."""
    key = str(symbol or "").strip().upper()
    key = SEARCH_SYNONYMS.get(key, key)
    alias = INDEX_ALIASES.get(key)
    if alias:
        return alias[2]
    return key


def engine_underlying_for_fno_name(name):
    """The engine symbol of an F&O `name` (NIFTY -> NIFTY50, RELIANCE -> RELIANCE)."""
    return FNO_NAME_TO_ENGINE_INDEX.get(str(name or "").upper(), str(name or "").upper())
