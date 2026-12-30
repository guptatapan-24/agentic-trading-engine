"""Seeded option templates adapted from Aryan_Options.

The runtime definitions deliberately retain exact leg roles and expiry groups.
Contract discovery and strategy selection happen at entry time; persisted IBKR
instruments remain the only instruments allowed to reach execution.
"""

OPTION_TEMPLATES = {
    "CASH_SECURED_PUT": {
        "name": "Cash-Secured Put",
        "description": "Sell a put while reserving cash for assignment.",
        "legs": [
            {"role": "short_put", "side": "SELL", "right": "P", "offset": -1, "expiry_group": "main"},
        ],
    },
    "PUT_CREDIT_SPREAD": {
        "name": "Put Credit Spread",
        "description": "Buy a lower-strike put and sell a higher-strike put for a net credit.",
        "legs": [
            {"role": "long_put", "side": "BUY", "right": "P", "offset": -2, "expiry_group": "main"},
            {"role": "short_put", "side": "SELL", "right": "P", "offset": -1, "expiry_group": "main"},
        ],
    },
    "CALL_CREDIT_SPREAD": {
        "name": "Call Credit Spread",
        "description": "Sell a lower-strike call and buy a higher-strike call for a net credit.",
        "legs": [
            {"role": "short_call", "side": "SELL", "right": "C", "offset": 1, "expiry_group": "main"},
            {"role": "long_call", "side": "BUY", "right": "C", "offset": 2, "expiry_group": "main"},
        ],
    },
    "IRON_CONDOR": {
        "name": "Iron Condor",
        "description": "Defined-risk put and call credit spreads around the underlying.",
        # Shorts sit 2 strikes from ATM on each side, not 1. At a typical 20+
        # DTE expected move of several hundred points, a 1-strike corridor made
        # the "stay between both shorts" profit zone so narrow that POP landed
        # in the 10-25% range -- well under this family's own 45% GATE_POP
        # floor, so the selector could in practice never pick an iron condor.
        # Longs stay 1 strike beyond the shorts.
        "legs": [
            {"role": "long_put", "side": "BUY", "right": "P", "offset": -3, "expiry_group": "main"},
            {"role": "short_put", "side": "SELL", "right": "P", "offset": -2, "expiry_group": "main"},
            {"role": "short_call", "side": "SELL", "right": "C", "offset": 2, "expiry_group": "main"},
            {"role": "long_call", "side": "BUY", "right": "C", "offset": 3, "expiry_group": "main"},
        ],
    },
    "IRON_BUTTERFLY": {
        "name": "Iron Butterfly",
        "description": "Short the same centre-strike call and put with defined-risk wings.",
        # Both shorts sit on the ATM strike by definition -- that is what makes
        # it a butterfly rather than a condor, and why its POP is inherently
        # lower (a narrower profit zone is the trade it makes for a larger net
        # credit). Only the protective wings widen, to +/-2, which does not move
        # POP but reduces an otherwise extreme max-profit:max-loss ratio.
        "legs": [
            {"role": "long_put", "side": "BUY", "right": "P", "offset": -2, "expiry_group": "main"},
            {"role": "short_put", "side": "SELL", "right": "P", "offset": 0, "expiry_group": "main"},
            {"role": "short_call", "side": "SELL", "right": "C", "offset": 0, "expiry_group": "main"},
            {"role": "long_call", "side": "BUY", "right": "C", "offset": 2, "expiry_group": "main"},
        ],
    },
    "DELTA_PUT_CREDIT_SPREAD": {
        "name": "Delta Put Credit Spread",
        "description": "Sell a liquid target-delta put and buy a configurable lower-strike hedge.",
        "legs": [
            {"role": "short_put", "side": "SELL", "right": "P", "selector": "delta", "expiry_group": "main"},
            {"role": "long_put", "side": "BUY", "right": "P", "selector": "width_below", "expiry_group": "main"},
        ],
        # 17 Nov 2026 (senior's decision): weekly expiry, so the -0.20 delta put and
        # its hedge sit inside the 21-strike window (at 20-45 DTE they did not and
        # no leg was ever found), and the team lead's entry thresholds.
        "parameter_defaults": {
            "entry_min_dte": 3, "entry_max_dte": 10, "hold_days": 10,
            "rps_threshold": 35, "rps_iv_score_threshold": 27, "rps_tqs_threshold": 28,
            "rps_max_upper_breach_probability": 0.4, "rps_max_lower_breach_probability": 0.4,
        },
    },
    "LONG_ATM_STRADDLE": {
        "name": "Long ATM Straddle",
        "description": "Buy an ATM call and put in one expiry to express long volatility.",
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

# Exit gate reason: a leg of the entry never filled, so the half-built structure is closed.
LEG_MISSING = "LEG_MISSING"
AUTO_OPTION_STRATEGY_KEY = "RPS_OPTIONS_AUTO_SELECTOR"
# The source's `DEFAULT_RISK_STRATEGY_KEYS`. A long straddle is not a
# defined-risk credit structure and the approved selector has no family, POP
# floor or credit gate for it, so it is not offered to the automatic selector.
AUTO_CANDIDATES = (
    "PUT_CREDIT_SPREAD",
    "CALL_CREDIT_SPREAD",
    "IRON_CONDOR",
    "IRON_BUTTERFLY",
)


COMMON_DEFAULTS = {
    "direction": "MULTI_LEG",
    "lots": 1,
    "option_strike_count": 21,
    "round_trip_cost_per_lot": 40,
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
    # The source's entry window (`trading/rps.py`): a decision is refused until
    # the session has been open for `rps_entry_delay_minutes`. At 1d this only
    # ever passes, but it is what lets an intraday timeframe sample the window
    # the way the source's replay does.
    "rps_market_open_time": "09:15",
    "rps_entry_delay_minutes": 0,
    # The source localises its session index to Asia/Kolkata; nothing here
    # records IBKR's timeZoneId, so the zone is configurable with that default.
    "rps_market_timezone": "Asia/Kolkata",
    "target_delta": -0.20,
    "strike_width": 100,
    # Approved range/IV/breach entry gate.
    "rps_iv_breach_enabled": True,
    "rps_iv_score_threshold": 60,
    "rps_max_upper_breach_probability": 0.50,
    "rps_max_lower_breach_probability": 0.50,
    "rps_breach_simulation_paths": 10000,
    "rps_pop_risk_free_rate": 0.068,
    "rps_pop_dividend_yield": 0.012,
    # Pre-selection filters and the 14-factor selector.
    "rps_min_pop": 0,
    "rps_require_positive_ev": False,
    "rps_max_entry_loss": 0,
    "rps_tqs_threshold": 60,
    "rps_tqs_min_net_pnl": 0,
    # Soft-exit policy. Positions are held to expiry; these three bank an edge
    # that already exists, they never close on a range or risk reading.
    "dynamic_exit_enabled": True,
    "dynamic_exit_soft_max_giveback": 0.25,
    "dynamic_exit_soft_giveback_probability": 0.40,
    "dynamic_exit_soft_profit_capture": 0.70,
    "dynamic_exit_soft_volume_increase": 0.50,
    "dynamic_exit_soft_iv_increase": 0.20,
    "dynamic_exit_soft_min_ev_improvement": 0.05,
    "dynamic_exit_soft_remaining_profit": 0.30,
    "dynamic_exit_require_volume_and_iv": True,
    # Analyst exit gate and two-sided selector (finflock_options, 16 Nov 2026).
    # Intraday timeframes only; daily strategies keep the lifecycle above.
    "exit_gate_enabled": True,
    "exit_profile": 'DEFAULT',
    "exit_stop_loss_fraction": 0.5,
    "exit_profit_lock_capture": 0.9,
    "exit_expiry_eve_lock_capture": 0.8,
    "exit_expiry_eve_window_start": '14:30',
    "exit_giveback_arm_capture": 0.7,
    "exit_giveback_drop": 0.35,
    "exit_min_locked_profit_per_lot": 250,
    "exit_expiry_day_time": '14:45',
    "exit_abandon_worthless": False,
    "exit_fee_per_fill": 36,
    # Band entry gate (ATR band plan, phase 3). Every switch is off: nothing here changes a decision until it is turned on.
    "band_gate_families": ["IRON_CONDOR"],
    "band_gate_hard_scores": False,
    "band_ev_floor_rs": 0,
    "band_gate_cooldown": False,
    "band_reentry_gap_min": 15,
    "band_post_stop_min_rps": 55,
    "band_gate_position": False,
    "band_p_min": 0.30,
    "band_p_max": 0.70,
    "band_gate_walls": False,
    "band_wall_slack": 0.25,
    "band_gate_shorts_outside": False,
    "band_max_graded_fails": 1,
    # Band exit (ATR band plan, phase 4). The switch is off and the SETTLEMENT measure is today's: nothing changes until
    # one is turned on. exit_profile "BAND" is a new choice; the default profile is unchanged.
    "band_exit_enabled": False,
    "band_exit_buffer_atr": 0.10,
    "band_profit_target_capture": 0.70,
    "rps_breach_measure": "SETTLEMENT",
    # Mark validation (ATR band plan, phase 6). Off: P&L-based exits act on whatever marks the gate has. On: they wait
    # (MARKS_INVALID) while the marks are out of range, stale or wide, unless the band is broken.
    "band_marks_validation": False,
    # Band-anchored strikes and A3_BANDFIT on the shorts (ATR band plan, phase 5). Both off: the template's strikes and
    # today's A3 score. "BAND" only changes the iron condor.
    "band_strike_mode": "TEMPLATE",
    "band_wing_points": None,
    "rps_selection_a3_uses_shorts": False,
    # Band centre (ATR band plan, phase 8). DAILY_BAR is today's: the last daily bar's close. OFFICIAL_CLOSE (NIFTY 50
    # only) uses the previous trading day's close from the benchmark table, falling back to the bar with an alert.
    "band_anchor": "DAILY_BAR",
    # Iron guard (analyst, 22 Dec 2026): spot guard on the short strikes, credit loss limit, profit target and lock, and no
    # carry of a breached position into expiry, for iron butterflies and condors. AUTO turns it on for 1-minute strategies
    # only; every other timeframe keeps today's exits. Thresholds: `iron_guard_<field>` overrides of `iron_guard.GuardConfig`.
    "iron_guard_mode": "AUTO",
    # Condor profit lock (analyst, 22 Dec 2026): iron condors only. Arms once 50% of the credit is captured at tradable
    # prices, then closes all four legs if capture falls 20 percentage points below its best.
    "condor_profit_lock_enabled": True,
    "condor_lock_arm_pct": 50,
    "condor_lock_giveback_pct": 20,
    # Re-entry guard (26 Dec 2026): after an exit, wait `reentry_wait_minutes` before a new entry, make at most
    # `max_entries_per_day` entries a session, and none after a losing exit. AUTO: on for 1-minute strategies only.
    "reentry_guard_mode": "AUTO",
    "reentry_wait_minutes": 60,
    "max_entries_per_day": 1,
    "reentry_block_after_loss": True,
    # Entry quality (26 Dec 2026): costs at most 30% of the credit, TQS at least 28, every check passing on 5 bars in a
    # row, and band-placed condor shorts with a 100-point wing. AUTO: on for 1-minute strategies only.
    "entry_quality_mode": "AUTO",
    "entry_max_cost_to_credit": 0.30,
    "entry_min_tqs": 28,
    "entry_persist_bars": 5,
    "entry_band_strikes": True,
    "entry_wing_points": 100,
    # Fast exits (26 Dec 2026): option exit orders get more price room and are replaced sooner when they do not fill.
    # AUTO turns it on for 1-minute strategies only (apps/oms/option_pricing.py, apps/rebalancing/services.py).
    "fast_exit_mode": "AUTO",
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
            "option_strike_count": {"type": "integer", "minimum": 5, "maximum": 21, "default": 21},
            "option_trading_class": {"type": "string", "default": ""},
            "round_trip_cost_per_lot": {"type": "number", "minimum": 0, "default": 40},
            "lots": {"type": "integer", "minimum": 1, "default": 1, "title": "Lots"},
            "atr_period": {"type": "integer", "minimum": 2, "maximum": 52, "default": 14, "title": "Daily Wilder ATR period"},
            "atr_multiplier": {"type": "number", "minimum": 0.75, "maximum": 0.75, "default": 0.75, "title": "ATR multiplier"},
            "rps_threshold": {"type": "number", "minimum": 0, "maximum": 100, "default": 60, "title": "RPS entry floor"},
            "entry_min_dte": {"type": "integer", "minimum": 1, "maximum": 90, "default": 1},
            "entry_max_dte": {"type": "integer", "minimum": 1, "maximum": 90, "default": 45},
            "minimum_open_interest": {"type": "integer", "minimum": 0, "default": 100},
            "minimum_volume": {"type": "integer", "minimum": 0, "default": 1},
            "hold_days": {"type": "integer", "minimum": 0, "default": 0},
            "exit_dte": {"type": "integer", "minimum": 0, "default": 0},
            "one_entry_per_expiry": {"type": "boolean", "default": True},
            "rps_market_open_time": {"type": "string", "pattern": "^([01][0-9]|2[0-3]):[0-5][0-9]$", "default": "09:15", "title": "Session open"},
            "rps_entry_delay_minutes": {"type": "integer", "minimum": 0, "maximum": 375, "default": 0, "title": "Entry delay after open"},
            "rps_market_timezone": {"type": "string", "default": "Asia/Kolkata", "title": "Exchange timezone"},
            "target_delta": {"type": "number", "minimum": -0.95, "maximum": -0.01, "default": -0.20},
            "strike_width": {"type": "number", "exclusiveMinimum": 0, "default": 100},
            "rps_iv_breach_enabled": {"type": "boolean", "default": True},
            "rps_iv_score_threshold": {"type": "number", "minimum": 0, "maximum": 100, "default": 60},
            "rps_max_upper_breach_probability": {"type": "number", "exclusiveMinimum": 0, "maximum": 100, "default": 0.50},
            "rps_max_lower_breach_probability": {"type": "number", "exclusiveMinimum": 0, "maximum": 100, "default": 0.50},
            "rps_max_two_sided_breach_probability": {"type": ["number", "null"], "default": None},
            "rps_breach_simulation_paths": {"type": "integer", "minimum": 1000, "maximum": 200000, "default": 10000},
            "rps_pop_risk_free_rate": {"type": "number", "minimum": 0, "maximum": 1, "default": 0.068},
            "rps_pop_dividend_yield": {"type": "number", "minimum": 0, "maximum": 1, "default": 0.012},
            "rps_min_pop": {"type": "number", "minimum": 0, "maximum": 100, "default": 0},
            "rps_require_positive_ev": {"type": "boolean", "default": False},
            "rps_max_entry_loss": {"type": "number", "minimum": 0, "default": 0},
            "rps_tqs_threshold": {"type": "number", "minimum": 0, "maximum": 100, "default": 60},
            "rps_tqs_min_net_pnl": {"type": "number", "default": 0},
            "dynamic_exit_enabled": {"type": "boolean", "default": True},
            "dynamic_exit_soft_max_giveback": {"type": "number", "minimum": 0, "maximum": 100, "default": 0.25},
            "dynamic_exit_soft_giveback_probability": {"type": "number", "minimum": 0, "maximum": 100, "default": 0.40},
            "dynamic_exit_soft_profit_capture": {"type": "number", "minimum": 0, "maximum": 100, "default": 0.70},
            "dynamic_exit_soft_volume_increase": {"type": "number", "minimum": 0, "maximum": 100, "default": 0.50},
            "dynamic_exit_soft_iv_increase": {"type": "number", "minimum": 0, "maximum": 100, "default": 0.20},
            "dynamic_exit_soft_min_ev_improvement": {"type": "number", "minimum": 0, "maximum": 100, "default": 0.05},
            "dynamic_exit_soft_remaining_profit": {"type": "number", "minimum": 0, "maximum": 100, "default": 0.30},
            "dynamic_exit_require_volume_and_iv": {"type": "boolean", "default": True},
            "exit_gate_enabled": {"type": "boolean", "title": "Exit gate (analyst 16 Nov 2026)", "default": True},
            "exit_profile": {"type": "string", "enum": ['DEFAULT', 'FAVOURABLE', 'MAX_EV', 'BAND'], "title": "Exit profile (DEFAULT: max-EV for the auto selector, favourable otherwise; BAND: stop, band break and profit target)", "default": "DEFAULT"},
            "exit_stop_loss_fraction": {"type": "number", "minimum": 0.1, "maximum": 1.0, "title": "Hard stop: fraction of max loss", "default": 0.5},
            "exit_profit_lock_capture": {"type": "number", "minimum": 0.5, "maximum": 1.0, "title": "Profit lock: capture (favourable)", "default": 0.9},
            "exit_expiry_eve_lock_capture": {"type": "number", "minimum": 0.5, "maximum": 1.0, "title": "Expiry-eve lock: capture (favourable)", "default": 0.8},
            "exit_expiry_eve_window_start": {"type": "string", "pattern": "^([01][0-9]|2[0-3]):[0-5][0-9]$", "title": "Expiry-eve lock from", "default": "14:30"},
            "exit_giveback_arm_capture": {"type": "number", "minimum": 0.3, "maximum": 1.0, "title": "Giveback guard: arm at peak capture", "default": 0.7},
            "exit_giveback_drop": {"type": "number", "minimum": 0.05, "maximum": 1.0, "title": "Giveback guard: drop from peak", "default": 0.35},
            "exit_min_locked_profit_per_lot": {"type": "number", "minimum": 0, "title": "Favourable exits: minimum locked profit per lot (Rs)", "default": 250},
            "exit_expiry_day_time": {"type": "string", "pattern": "^([01][0-9]|2[0-3]):[0-5][0-9]$", "title": "Expiry-day exit time", "default": "14:45"},
            "exit_abandon_worthless": {"type": "boolean", "title": "Let worthless far-OTM verticals expire (needs expiry settlement; keep off)", "default": False},
            "exit_fee_per_fill": {"type": "number", "minimum": 0, "title": "Fee per fill (Rs)", "default": 36},
            "band_gate_families": {"type": "array", "items": {"type": "string"}, "title": "Band gate: structure families", "default": ["IRON_CONDOR"]},
            "band_gate_hard_scores": {"type": "boolean", "title": "Band gate: net EV, POP floor and TQS threshold are hard", "default": False},
            "band_ev_floor_rs": {"type": "number", "title": "Band gate: net EV floor (Rs, after costs)", "default": 0},
            "band_gate_cooldown": {"type": "boolean", "title": "Band gate: no re-entry after a stop, recheck after a band roll", "default": False},
            "band_reentry_gap_min": {"type": "integer", "minimum": 0, "title": "Band gate: minutes between evaluations after a band roll", "default": 15},
            "band_post_stop_min_rps": {"type": "number", "minimum": 0, "maximum": 100, "title": "Band gate: RPS needed the session after a stop", "default": 55},
            "band_gate_position": {"type": "boolean", "title": "Band gate: spot must sit inside the middle of the band", "default": False},
            "band_p_min": {"type": "number", "minimum": 0, "maximum": 1, "title": "Band gate: lowest position in band", "default": 0.30},
            "band_p_max": {"type": "number", "minimum": 0, "maximum": 1, "title": "Band gate: highest position in band", "default": 0.70},
            "band_gate_walls": {"type": "boolean", "title": "Band gate: OI walls near the band edges", "default": False},
            "band_wall_slack": {"type": "number", "minimum": 0, "title": "Band gate: wall slack (share of the band half-width)", "default": 0.25},
            "band_gate_shorts_outside": {"type": "boolean", "title": "Band gate: shorts at or beyond the band edges (graded)", "default": False},
            "band_max_graded_fails": {"type": "integer", "minimum": 0, "title": "Band gate: graded fails allowed", "default": 1},
            "band_exit_enabled": {"type": "boolean", "title": "Band exit: leave on a 15-minute close beyond the entry band", "default": False},
            "band_exit_buffer_atr": {"type": "number", "minimum": 0, "title": "Band exit: buffer beyond the band edge (x ATR14)", "default": 0.10},
            "band_profit_target_capture": {"type": "number", "exclusiveMinimum": 0, "maximum": 1, "title": "BAND profile: profit target (share of the credit captured)", "default": 0.70},
            "rps_breach_measure": {"type": "string", "enum": ["SETTLEMENT", "TOUCH"], "title": "Breach probability measure (TOUCH is about twice SETTLEMENT)", "default": "SETTLEMENT"},
            "band_marks_validation": {"type": "boolean", "title": "Marks check: P&L-based exits wait while the marks are invalid (a band break still exits)", "default": False},
            "band_strike_mode": {"type": "string", "enum": ["TEMPLATE", "BAND"], "title": "Condor strikes: TEMPLATE (ATM offsets) or BAND (shorts at or beyond the horizon-scaled band)", "default": "TEMPLATE"},
            "band_wing_points": {"type": ["number", "null"], "exclusiveMinimum": 0, "title": "Band strikes: wing width in points (empty: the template's wing)", "default": None},
            "rps_selection_a3_uses_shorts": {"type": "boolean", "title": "A3_BANDFIT: measure the distance between the shorts, not the wing width", "default": False},
            "band_anchor": {"type": "string", "enum": ["DAILY_BAR", "OFFICIAL_CLOSE"], "title": "Band centre: the last daily bar's close, or NSE's official close of the previous trading day (NIFTY 50)", "default": "DAILY_BAR"},
            "iron_guard_mode": {"type": "string", "enum": ["AUTO", "ON", "OFF"], "title": "Iron guard for iron butterflies and condors (AUTO: on for 1-minute strategies only)", "default": "AUTO"},
            "condor_profit_lock_enabled": {"type": "boolean", "title": "Condor profit lock (iron condors only)", "default": True},
            "condor_lock_arm_pct": {"type": "number", "exclusiveMinimum": 0, "maximum": 100, "title": "Condor profit lock: arms at this % of the credit captured", "default": 50},
            "condor_lock_giveback_pct": {"type": "number", "exclusiveMinimum": 0, "maximum": 100, "title": "Condor profit lock: exit after giving back this many points of capture", "default": 20},
            "reentry_guard_mode": {"type": "string", "enum": ["AUTO", "ON", "OFF"], "title": "Re-entry guard: wait after an exit and cap entries per day (AUTO: on for 1-minute strategies only)", "default": "AUTO"},
            "reentry_wait_minutes": {"type": "number", "minimum": 0, "title": "Re-entry guard: minutes to wait after an exit before a new entry (0: no wait)", "default": 60},
            "max_entries_per_day": {"type": "integer", "minimum": 0, "title": "Re-entry guard: most new entries in one session (0: no cap)", "default": 1},
            "reentry_block_after_loss": {"type": "boolean", "title": "Re-entry guard: no new entry for the rest of the session after a losing exit", "default": True},
            "entry_quality_mode": {"type": "string", "enum": ["AUTO", "ON", "OFF"], "title": "Entry quality: cost, TQS and bars-in-a-row checks, band condor strikes (AUTO: on for 1-minute strategies only)", "default": "AUTO"},
            "entry_max_cost_to_credit": {"type": "number", "minimum": 0, "title": "Entry quality: most round-trip cost as a share of the credit (0: no check)", "default": 0.30},
            "entry_min_tqs": {"type": "number", "minimum": 0, "maximum": 100, "title": "Entry quality: least TQS to enter (0: no check)", "default": 28},
            "entry_persist_bars": {"type": "integer", "minimum": 1, "title": "Entry quality: bars in a row on which every check must pass", "default": 5},
            "entry_band_strikes": {"type": "boolean", "title": "Entry quality: place iron condor shorts by the session band", "default": True},
            "entry_wing_points": {"type": "number", "exclusiveMinimum": 0, "title": "Entry quality: condor wing width in points (when band_wing_points is empty)", "default": 100},
            "fast_exit_mode": {"type": "string", "enum": ["AUTO", "ON", "OFF"], "title": "Fast exits: more price room and a quicker replace for option exit orders (AUTO: on for 1-minute strategies only)", "default": "AUTO"},
            "dhan_security_id": {"type": "string", "default": ""},
            "dhan_segment": {"type": "string", "default": ""},
        },
        "additionalProperties": True,
    }
