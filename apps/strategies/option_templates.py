"""Seeded option templates adapted from Aryan_Options.

The runtime definitions deliberately retain exact leg roles and expiry groups.
Contract discovery and strategy selection happen at entry time; persisted IBKR
instruments remain the only instruments allowed to reach execution.
"""

OPTION_TEMPLATES = {
    "CASH_SECURED_PUT": {
        "name": "Cash-Secured Put",
        "description": "Sell an OI-supported put while reserving assignment cash.",
        "legs": [
            {"role": "short_put", "side": "SELL", "right": "P", "offset": -1, "expiry_group": "main"},
        ],
    },
    "PUT_CREDIT_SPREAD": {
        "name": "Put Credit Spread",
        "description": "Buy a lower-strike put and sell an OI-supported higher-strike put.",
        "legs": [
            {"role": "long_put", "side": "BUY", "right": "P", "offset": -2, "expiry_group": "main"},
            {"role": "short_put", "side": "SELL", "right": "P", "offset": -1, "expiry_group": "main"},
        ],
    },
    "CALL_CREDIT_SPREAD": {
        "name": "Call Credit Spread",
        "description": "Sell an OI-supported call and buy a higher-strike call for defined risk.",
        "legs": [
            {"role": "short_call", "side": "SELL", "right": "C", "offset": 1, "expiry_group": "main"},
            {"role": "long_call", "side": "BUY", "right": "C", "offset": 2, "expiry_group": "main"},
        ],
    },
    "IRON_CONDOR": {
        "name": "Iron Condor",
        "description": "Defined-risk put and call credit spreads selected inside the ATR/OI range.",
        "legs": [
            {"role": "long_put", "side": "BUY", "right": "P", "offset": -2, "expiry_group": "main"},
            {"role": "short_put", "side": "SELL", "right": "P", "offset": -1, "expiry_group": "main"},
            {"role": "short_call", "side": "SELL", "right": "C", "offset": 1, "expiry_group": "main"},
            {"role": "long_call", "side": "BUY", "right": "C", "offset": 2, "expiry_group": "main"},
        ],
    },
    "IRON_BUTTERFLY": {
        "name": "Iron Butterfly",
        "description": "Short the ATM call and put with defined-risk wings.",
        "legs": [
            {"role": "long_put", "side": "BUY", "right": "P", "offset": -1, "expiry_group": "main"},
            {"role": "short_put", "side": "SELL", "right": "P", "offset": 0, "expiry_group": "main"},
            {"role": "short_call", "side": "SELL", "right": "C", "offset": 0, "expiry_group": "main"},
            {"role": "long_call", "side": "BUY", "right": "C", "offset": 1, "expiry_group": "main"},
        ],
    },
    "DELTA_PUT_CREDIT_SPREAD": {
        "name": "Delta Put Credit Spread",
        "description": "Sell a liquid target-delta put and buy a configurable lower-strike hedge.",
        "legs": [
            {"role": "short_put", "side": "SELL", "right": "P", "selector": "delta", "expiry_group": "main"},
            {"role": "long_put", "side": "BUY", "right": "P", "selector": "width_below", "expiry_group": "main"},
        ],
        "parameter_defaults": {"entry_min_dte": 20, "entry_max_dte": 45, "hold_days": 10},
    },
    "LONG_ATM_STRADDLE": {
        "name": "Long ATM Straddle",
        "description": "Buy an ATM call and put in one expiry after ATR/OI entry confirmation.",
        "legs": [
            {"role": "long_call", "side": "BUY", "right": "C", "offset": 0, "expiry_group": "main"},
            {"role": "long_put", "side": "BUY", "right": "P", "offset": 0, "expiry_group": "main"},
        ],
    },
    "CALENDAR_CALL": {
        "name": "Calendar Call Strategy",
        "description": "Buy a farther-expiry ATM call and sell a nearer-expiry ATM call.",
        "legs": [
            {"role": "long_call", "side": "BUY", "right": "C", "offset": 0, "expiry_group": "far"},
            {"role": "short_call", "side": "SELL", "right": "C", "offset": 0, "expiry_group": "near"},
        ],
        "parameter_defaults": {"entry_min_dte": 1, "entry_max_dte": 90},
    },
}

AUTO_OPTION_STRATEGY_KEY = "RPS_OPTIONS_AUTO_SELECTOR"
AUTO_CANDIDATES = (
    "PUT_CREDIT_SPREAD",
    "CALL_CREDIT_SPREAD",
    "IRON_CONDOR",
    "IRON_BUTTERFLY",
    "LONG_ATM_STRADDLE",
)


COMMON_DEFAULTS = {
    "direction": "MULTI_LEG",
    "lots": 1,
    "atr_period": 14,
    "atr_multiplier": 0.75,
    "rps_threshold": 60,
    "entry_min_dte": 1,
    "entry_max_dte": 45,
    "minimum_open_interest": 100,
    "minimum_volume": 1,
    "hold_days": 0,
    "exit_dte": 0,
    "one_entry_per_expiry": True,
    "target_delta": -0.20,
    "strike_width": 100,
}


def option_parameter_schema():
    return {
        "type": "object",
        "required": [
            "direction",
            "lots", "atr_period", "atr_multiplier", "rps_threshold",
            "entry_min_dte", "entry_max_dte", "minimum_open_interest",
        ],
        "properties": {
            "direction": {"type": "string", "const": "MULTI_LEG", "default": "MULTI_LEG"},
            "lots": {"type": "integer", "minimum": 1, "default": 1, "title": "Lots"},
            "atr_period": {"type": "integer", "minimum": 2, "maximum": 52, "default": 14, "title": "Weekly ATR period"},
            "atr_multiplier": {"type": "number", "minimum": 0.75, "maximum": 0.75, "default": 0.75, "title": "ATR multiplier"},
            "rps_threshold": {"type": "number", "minimum": 0, "maximum": 100, "default": 60, "title": "ATR/OI entry score"},
            "entry_min_dte": {"type": "integer", "minimum": 1, "maximum": 90, "default": 1},
            "entry_max_dte": {"type": "integer", "minimum": 1, "maximum": 90, "default": 45},
            "minimum_open_interest": {"type": "integer", "minimum": 0, "default": 100},
            "minimum_volume": {"type": "integer", "minimum": 0, "default": 1},
            "hold_days": {"type": "integer", "minimum": 0, "default": 0},
            "exit_dte": {"type": "integer", "minimum": 0, "default": 0},
            "one_entry_per_expiry": {"type": "boolean", "default": True},
            "target_delta": {"type": "number", "minimum": -0.95, "maximum": -0.01, "default": -0.20},
            "strike_width": {"type": "number", "exclusiveMinimum": 0, "default": 100},
            "dhan_security_id": {"type": "string", "default": ""},
            "dhan_segment": {"type": "string", "default": ""},
        },
        "additionalProperties": True,
    }
