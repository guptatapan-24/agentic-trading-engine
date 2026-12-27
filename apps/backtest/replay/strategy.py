"""The live option strategy's bar-by-bar decisions, replayed over history.

Every decision function is the live one, imported and called unchanged: the entry window, the DTE window, the
one-entry-per-expiry rule, the RPS observation and its floor, template leg selection, the candidate ranker (IV blend,
breach, POP/EV, hard gates, TQS), the analyst's exit gate for intraday timeframes and the soft-exit controller for daily
ones. What is replaced is only what surrounds them in live trading: the database rows (instance, positions, snapshots),
the gateway (chain and quotes come from `ReplayChain`), the order path (`ReplayBroker`) and the clock (every call is given
the bar time explicitly).

The order of the steps below follows `apps.strategies.option_execution.prepare_option_context` and
`apps.strategies.plugins.options.OptionStrategyPlugin.evaluate`. When either changes, this file must follow; the cycle
test in `tests/backtest` pins the shared behaviour.
"""

from __future__ import annotations

import json
from datetime import date, datetime, time, timedelta
from decimal import Decimal
from types import SimpleNamespace

from apps.strategies.option_analytics import band_engine, band_gate, band_strikes, entry_quality, gate_runtime, reentry_guard
from apps.strategies.option_analytics import rps as rps_engine
from apps.strategies.option_analytics import session_band
from apps.strategies.option_analytics.dynamic_exit import DynamicExitController, entry_baseline
from apps.strategies.option_analytics.finflock_options import ExitGate
from apps.strategies.option_analytics.runtime import rank_candidates
from apps.strategies import option_execution
from apps.strategies.option_execution import _entry_window_open, select_template_legs
from apps.strategies.option_templates import AUTO_CANDIDATES, AUTO_OPTION_STRATEGY_KEY

from .broker import ReplayBroker
from .chain import ReplayChain
from .data import IST

D = lambda value: Decimal(str(value))  # noqa: E731
ZERO = Decimal("0")
# The 15:15 entry cutoff is replayed only when the deployed live engine has it, so the replay follows live either way.
_entry_cutoff_passed = getattr(option_execution, "_entry_cutoff_passed", lambda *args, **kwargs: False)


def _json(value):
    """JSON-safe copy (Decimals, dates and numpy numbers become strings or floats)."""
    return json.loads(json.dumps(value, default=str))


def _boolean(value):
    return value if isinstance(value, bool) else str(value).strip().lower() in {"1", "true", "yes", "on"}


class ReplayStrategy:
    def __init__(self, *, definition_key: str, parameters: dict, timeframe: str, capital: Decimal,
                 broker: ReplayBroker, daily_fill_after: time):
        self.key = definition_key
        self.parameters = parameters
        self.timeframe = timeframe
        self.capital = D(capital)
        self.broker = broker
        self.daily_fill_after = daily_fill_after
        self.gate_enabled = gate_runtime.exit_gate_enabled(parameters, timeframe)
        self.intraday = gate_runtime.is_intraday(timeframe)

        self.entered_expiries: set[str] = set()
        self.position = None          # the open structure
        self.pending_entry = None     # decided, waiting for its fill minute
        self.trades: list[dict] = []
        self.realised_net = ZERO
        self.charges_paid = ZERO
        self.funnel: dict[str, int] = {}
        self.warnings: dict[str, int] = {}
        self.decisions: list[dict] = []   # every bar's outcome, kept only for the nightly replay
        self.keep_decisions = False

        self.band = None              # the session's band, built once in begin_session
        # `band_anchor` OFFICIAL_CLOSE reads the previous day's official close; tests and other callers can swap the
        # lookup `(session, prior_day) -> (close, source) | None`. The default reads the scorecard's benchmark table.
        self.official_close = None
        self.band_store = session_band.MemoryBandStore()
        # The band gate's cool-down for the whole run, as live keeps it in the strategy's state.
        self.cooldown_book = band_engine.CooldownBook()
        # The re-entry guard's book, as live keeps it in state_data (1-minute strategies under AUTO).
        self.reentry_on = reentry_guard.applies(parameters, timeframe)
        self.reentry_config = reentry_guard.GuardConfig.from_parameters(parameters)
        self.reentry_state: dict = {}
        # The entry quality rules (cost, TQS, bars in a row, condor band strikes), as live (1-minute under AUTO).
        self.quality = entry_quality.Config.from_parameters(parameters) \
            if entry_quality.applies(parameters, timeframe) else None
        self.chain: ReplayChain | None = None
        self.features = None
        self.chain_features = None
        self.session: date | None = None

    # ------------------------------------------------------------------ session
    def begin_session(self, chain: ReplayChain, features, chain_features):
        self.chain = chain
        self.features = features
        self.chain_features = chain_features
        self.session = chain.data.session
        # One band per session, by the function live uses, held in memory (the replay never reads the database).
        self.band = session_band.current_band(
            None, self.session, features=features, k=session_band.band_k(self.parameters),
            now=datetime.combine(self.session, time(9, 0), tzinfo=IST), store=self.band_store,
            anchor=session_band.band_anchor(self.parameters),
            official_close=self.official_close or session_band.official_close_from_benchmark,
            on_alert=lambda kind, data: self._warn(f"BAND_ANCHOR_{kind}"),
        )
        # A daily decision is taken on the close and its orders fill at the next session's open.
        opens = datetime.combine(self.session, self.daily_fill_after, tzinfo=IST)
        if self.pending_entry is not None:
            self._fill_entry(opens)
        elif self.position is not None and self.position["exit"] is not None:
            self._work_exit(opens)

    def end_session(self):
        """Settle legs whose expiry was this session, and mark what is still open."""
        if self.position is not None:
            close = datetime.combine(self.session, time(15, 30), tzinfo=IST)
            spot = self.chain.data.last_spot()
            for leg in self.position["legs"]:
                if leg["open"] and date.fromisoformat(leg["expiration"]) <= self.session and spot is not None:
                    fill = self.broker.settle(leg, leg["quantity"], spot, self.session, close)
                    self._book_exit_fill(leg, fill)
            self._close_if_flat(close)
        open_pnl = self._mark_open()
        return {
            "session_date": self.session.isoformat(),
            "equity": str((self.capital + self.realised_net + open_pnl).quantize(Decimal("0.01"))),
            "realised_net": str(self.realised_net.quantize(Decimal("0.01"))),
            "open_pnl": str(open_pnl.quantize(Decimal("0.01"))),
            "charges": str(self.charges_paid.quantize(Decimal("0.01"))),
        }

    # --------------------------------------------------------------------- bars
    def on_bar(self, at: datetime):
        if self.position is not None:
            outcome = self._on_hold(at)
        elif self.pending_entry is not None:
            outcome = {"status": "ENTRY_PENDING", "reason": "Entry decided at the close, fills at the next open"}
        else:
            outcome = self._entry(at)
        status = outcome["status"]
        self.funnel[status] = self.funnel.get(status, 0) + 1
        if self.keep_decisions:
            self.decisions.append({"at": at.isoformat(), **{k: v for k, v in outcome.items() if k != "evidence"}})
        return outcome

    def equity(self):
        return self.capital + self.realised_net

    # -------------------------------------------------------------------- entry
    def _entry(self, at: datetime):
        parameters = self.parameters
        event_date = at.date()
        if not _entry_window_open(parameters, at, intraday=self.intraday):
            return {"status": "ENTRY_WINDOW_CLOSED", "reason": "RPS entry window has not opened"}
        if _entry_cutoff_passed(parameters, at, intraday=self.intraday):
            return {"status": "ENTRY_CUTOFF", "reason": "No new entries after 15:15 IST, too close to the market close"}
        if self.reentry_on:
            refused = reentry_guard.check(self.reentry_state, at, self.reentry_config)
            if refused:
                return refused
        expiries = [
            expiry for expiry in self.chain.expiries()
            if int(parameters["entry_min_dte"]) <= (expiry - event_date).days <= int(parameters["entry_max_dte"])
        ]
        if not expiries:
            return {"status": "NO_EXPIRY", "reason": "No expiry is inside the configured entry DTE window"}
        if self.key == "CALENDAR_CALL":
            near = [expiry for expiry in expiries if 1 <= (expiry - event_date).days <= 24]
            far = [expiry for expiry in expiries if 25 <= (expiry - event_date).days <= 90]
            if not near or not far:
                return {"status": "NO_EXPIRY",
                        "reason": "Calendar call requires a 1-24 DTE near expiry and a 25-90 DTE far expiry"}
            near_expiry, far_expiry = near[0], far[0]
        else:
            near_expiry = far_expiry = expiries[0]
        if _boolean(parameters.get("one_entry_per_expiry", True)) and \
                self.entered_expiries & {near_expiry.isoformat(), far_expiry.isoformat()}:
            return {"status": "EXPIRY_ALREADY_ENTERED", "reason": "The strategy already entered this contract expiry"}

        main_chain = self.chain.chain(parameters, near_expiry, at)
        far_chain = main_chain if far_expiry == near_expiry else self.chain.chain(parameters, far_expiry, at)
        if main_chain is None or far_chain is None:
            return {"status": "NO_CHAIN", "reason": "No option candles were usable at this minute"}
        chains = {"main": main_chain, "near": main_chain, "far": far_chain}
        spot = main_chain["spot"]
        gate_kwargs = {}
        if band_gate.gate_active(parameters):
            # Live records the session's walls on its first chain read; the replay does the same, once per session.
            session_band.fill_walls(self.band, main_chain["rows"], float(spot), observed_at=at)
            gate_kwargs = {"band": self.band, "cooldown": self.cooldown_book}
        observation = rps_engine.build_observation(
            features=self.features, session_date=event_date, spot=float(spot), chain_rows=main_chain["rows"],
            parameters=parameters, chain_features=self.chain_features, band=self.band,
        ) if self.features is not None and len(self.features) else None
        if observation is None or observation["rps_base"] is None:
            return {"status": "MISSING_BOUNDARY", "reason": "RPS is unavailable from causal daily inputs"}
        score = D(observation["rps_base"])
        threshold = D(parameters["rps_threshold"])
        measured = {"entry_score": str(score), "entry_threshold": str(threshold), "band_id": observation.get("band_id")}
        if score < threshold:
            return {"status": "ENTRY_GATE_CLOSED", "reason": f"RPS {score.quantize(Decimal('0.01'))} below {threshold}",
                    **measured}

        keys = AUTO_CANDIDATES if self.key == AUTO_OPTION_STRATEGY_KEY else (self.key,)
        legs_by_candidate = {}
        strike_kwargs = {}
        strike_parameters = entry_quality.strike_parameters(parameters, self.timeframe, self.quality) \
            if self.quality is not None else parameters
        if band_strikes.band_strikes_on(strike_parameters):
            # The same band the live entry reads: the session's, as the engine's object.
            strike_kwargs = {"band": None if self.band is None else session_band.to_context(self.band), "decided_at": at}
        for key in keys:
            legs = select_template_legs(key, chains, strike_parameters, spot=spot, **strike_kwargs)
            if legs:
                legs_by_candidate[key] = legs
        if not legs_by_candidate:
            return {"status": "NO_LIQUID_STRUCTURE", "reason": "No option template passed OI, volume, and price requirements",
                    **measured}

        chain_rows = {near_expiry: main_chain["rows"]}
        if far_expiry != near_expiry:
            chain_rows[far_expiry] = far_chain["rows"]
        stand_in = SimpleNamespace(
            parameters=parameters, timeframe=self.timeframe, definition=SimpleNamespace(key=self.key),
            portfolio=SimpleNamespace(account=SimpleNamespace(net_liquidation=self.equity())),
        )
        candidates, evidence = rank_candidates(
            stand_in, legs_by_candidate, spot=spot, observation=observation, chains=chain_rows,
            observed_at=at, expiration=near_expiry, **gate_kwargs,
        )
        if not candidates:
            return {"status": "NO_ELIGIBLE_STRUCTURE", "reason": evidence.get("reason") or "No structure passed the gates",
                    **measured}
        if self.quality is not None:
            candidates, refused = entry_quality.screen(candidates, legs_by_candidate, parameters.get("lots", 1),
                                                       self.quality)
            if not candidates:
                return {**entry_quality.refused_context(refused), **measured}
            streak, long_enough = entry_quality.streak(self.reentry_state, at, self.quality, self.timeframe)
            self.reentry_state[entry_quality.STATE_KEY] = streak
            if not long_enough:
                return {"status": entry_quality.PERSIST,
                        "reason": f"Every entry check passed on {streak['count']} of {self.quality.persist_bars} bars in a row",
                        **measured}
        profile = candidates[0]
        selected_key = profile["strategy_key"]
        selected = legs_by_candidate[selected_key]
        self._decide_entry(at, selected_key, selected, observation, spot, score, profile)
        return {"status": "ENTER", "reason": f"{selected_key} selected", "structure": selected_key, **measured,
                "legs": [{"role": leg["role"], "right": leg["right"], "strike": str(leg["strike"]),
                          "expiration": leg["expiration"].isoformat(), "side": leg["side"]} for leg in selected]}

    def _decide_entry(self, at, selected_key, selected, observation, spot, score, profile):
        lots = D(self.parameters.get("lots", 1))
        legs = []
        for leg in selected:
            quantity = lots * D(leg["lot_size"]) * D(leg.get("ratio", 1)) * (1 if leg["side"] == "BUY" else -1)
            legs.append({
                "key": f"{leg['role']}:{leg['right']}{leg['strike']}:{leg['expiration'].isoformat()}",
                "role": leg["role"], "side": leg["side"], "right": leg["right"], "strike": str(leg["strike"]),
                "expiration": leg["expiration"].isoformat(), "lot_size": int(D(leg["lot_size"])), "multiplier": "1",
                "quantity": quantity, "selection_bid": str(leg["bid"]), "selection_ask": str(leg["ask"]),
                "selection_iv": None if leg.get("iv") is None else str(leg["iv"]),
                "oi": leg.get("oi"), "volume": leg.get("volume"), "open": False,
            })
        # The plugin records the expiry when it decides to enter, so a rejected entry still uses up the expiry.
        self.entered_expiries |= {leg["expiration"] for leg in legs}
        if self.reentry_on:
            self.reentry_state[reentry_guard.STATE_KEY] = reentry_guard.record_entry(self.reentry_state, at)
        self.pending_entry = {
            "decided_at": at, "structure": selected_key, "legs": legs, "entry_score": str(score),
            "expiry": min(leg["expiration"] for leg in legs),
            "baseline": entry_baseline(selected, observation=observation, spot=float(spot)),
            "atr14": observation.get("atr14_daily"),
            "band_id": observation.get("band_id"),
            "entry_band": self.band,   # frozen: the band exit reads this one, never the day's band
            "evidence": _json({
                "spot": spot, "rps": {k: observation.get(k) for k in (
                    "rps_base", "component_scores", "atr_support", "atr_resistance", "oi_support", "oi_resistance",
                    "iv_rank_252", "iv_percentile_252", "chain_features_available")},
                "selected": profile,
            }),
        }
        # A decision on the session's last bar (15:30) cannot fill until the next session opens.
        if self.intraday and at.astimezone(IST).time() < time(15, 30):
            self._fill_entry(at)

    def _fill_entry(self, after: datetime):
        pending, self.pending_entry = self.pending_entry, None
        # Protection first: the plugin marks BUY legs hedge_first, so they are sent before the shorts.
        ordered = sorted(pending["legs"], key=lambda leg: leg["side"] != "BUY")
        fills = []
        for leg in ordered:
            fill = self.broker.fill(self.chain, leg, leg["side"], leg["quantity"], after)
            if fill is None:
                self._warn("ENTRY_REJECTED_NO_CANDLE")
                return
            fills.append((leg, fill))
        for leg, fill in fills:
            leg["entry_price"] = fill.price
            leg["open"] = True
            leg["fills"] = [fill.as_dict()]
            self.charges_paid += fill.charges["total"]
        self.position = {
            **pending, "opened_at": fills[-1][1].at, "opened_date": fills[-1][1].at.date(),
            "gate_state": None, "gate": None, "exit": None,
        }

    # --------------------------------------------------------------------- hold
    def _on_hold(self, at: datetime):
        position = self.position
        if position["exit"] is not None:
            if self.intraday:
                self._work_exit(at)
            return {"status": "EXIT_PENDING", "reason": position["exit"]["reason"]}
        parameters = self.parameters
        expiry = date.fromisoformat(position["expiry"])
        event_date = at.date()
        hold_days = int(parameters.get("hold_days", 0))
        strategy_exit = hold_days > 0 and (event_date - position["opened_date"]).days >= hold_days
        spot = self.chain.spot(at)
        open_legs = [leg for leg in position["legs"] if leg["open"]]

        if self.gate_enabled:
            payload = self._gate(at, position, open_legs, expiry, spot)
            if payload.get("action") == "EXIT":
                return self._start_exit(at, payload.get("reason"), payload.get("ledger_text"),
                                        abandoned=set(payload.get("abandoned_legs") or []),
                                        evidence={"spot": spot, "metrics": payload.get("metrics") or {},
                                                  "stop_cost_to_close": payload.get("stop_cost_to_close"),
                                                  "exit_profile": payload.get("profile")})
            expiry_exit = soft_exit = False
            codes = []
        else:
            expiry_exit = (expiry - event_date).days <= int(parameters.get("exit_dte", 0))
            soft_exit, codes = self._soft(at, position, open_legs, expiry, spot)
        if not (expiry_exit or strategy_exit or soft_exit):
            return {"status": "HOLD", "reason": "Selected option strategy remains inside its lifecycle"}
        evidence = {"spot": spot, "days_to_expiry": (expiry - event_date).days,
                    "days_held": (event_date - position["opened_date"]).days}
        if expiry_exit:
            return self._start_exit(at, "EXPIRY_RULE", "Contract expiry exit", evidence=evidence)
        if strategy_exit:
            return self._start_exit(at, "HOLD_PERIOD", "Strategy hold-period exit", evidence=evidence)
        return self._start_exit(at, "SOFT_EXIT", "Approved soft exit: " + "; ".join(codes or []), codes=codes,
                                evidence={**evidence, "metrics": position.get("soft_metrics") or {}})

    def _gate(self, at, position, open_legs, expiry, spot):
        parameters = self.parameters
        state_legs, held = [], {}
        for index, leg in enumerate(open_legs, start=1):
            state_legs.append({"instrument_id": index, "conid": leg["key"], "strike": leg["strike"],
                               "right": leg["right"], "multiplier": "1", "expiration": leg["expiration"]})
            held[index] = (leg["quantity"], leg["entry_price"])
        gate_position = gate_runtime.build_position(
            state_legs=state_legs, held=held, expiry=expiry,
            opened_at=datetime.combine(position["opened_date"], datetime.min.time()),
            structure_key=position["structure"], position_id=1,
        )
        if gate_position is None or spot is None:
            due = gate_runtime.fallback_time_exit_due(bar_end=at, expiry=expiry, parameters=parameters)
            return {"action": "EXIT" if due else "HOLD",
                    "reason": "EXPIRY_DAY_TIME_EXIT" if due else "EXIT_GATE_UNAVAILABLE",
                    "ledger_text": "Expiry-day time exit (exit gate unavailable)" if due else "Exit gate unavailable"}
        if position["gate"] is None:
            profile, config = gate_runtime.exit_config(
                parameters, self.key, lot_units=int(open_legs[0]["lot_size"]), delayed_quotes=False,
            )
            position["gate"] = (profile, ExitGate(config, gate_runtime.nse_calendar()))
        profile, gate = position["gate"]
        quotes = {}
        for leg in open_legs:
            quote = self.chain.leg_quote(date.fromisoformat(leg["expiration"]), leg["strike"], leg["right"], at)
            if quote is not None:
                quotes[leg["key"]] = quote
        snapshot = gate_runtime.build_snapshot(bar_end=at, spot=spot, quotes=quotes, atr14=position.get("atr14"))
        entry_band = session_band.to_context(position["entry_band"]) if (
            _boolean(parameters.get("band_exit_enabled", False)) and position.get("entry_band") is not None) else None
        # The replay's spot at a bar end is that minute's close, which is the bar's close.
        decision, saved = gate_runtime.evaluate_exit_with_band(
            gate, gate_position, snapshot, position["gate_state"], entry_band=entry_band, bar_close=spot, bar_end=at,
            parameters=parameters, timeframe=self.timeframe,
            # Today's ATR14 for the iron guard: the session's band, built in begin_session (not the frozen entry band).
            atr_today=gate_runtime.atr_from_band_id(getattr(self.band, "band_id", None), at.astimezone(IST).date()),
        )
        position["gate_state"] = saved
        return gate_runtime.decision_payload(decision, profile=profile, stop_level=gate.stop_cost_to_close(gate_position))

    def _soft(self, at, position, open_legs, expiry, spot):
        controller = DynamicExitController(self.parameters)
        if not controller.enabled or not position.get("baseline") or spot is None:
            return False, []
        quotes = {}
        for index, leg in enumerate(open_legs, start=1):
            contract = self.chain.contract(date.fromisoformat(leg["expiration"]), leg["strike"], leg["right"])
            candle = contract.latest(at, self.chain.max_quote_age) if contract else None
            if candle is None:
                return False, []   # live holds when a held leg has no fresh quote
            bid, ask = self.chain.spread.quote(candle.close, candle.cumulative_volume)
            quotes[index] = {"close": (bid + ask) / 2, "bid": bid, "ask": ask, "iv": candle.iv,
                             "volume": candle.cumulative_volume}
        observation = rps_engine.build_observation(
            features=self.features, session_date=at.date(), spot=float(spot), chain_rows=[],
            parameters=self.parameters, chain_features=self.chain_features, band=self.band,
        ) if self.features is not None and len(self.features) else None
        decision = controller.evaluate(
            positions=[{"instrument_id": index, "right": leg["right"], "strike": leg["strike"], "multiplier": "1",
                        "quantity": leg["quantity"], "average_cost": leg["entry_price"]}
                       for index, leg in enumerate(open_legs, start=1)],
            quotes=quotes, baseline=position["baseline"], observation=observation or {}, spot=spot,
            session_date=at.date(), expiry=expiry,
        )
        if decision is None:
            return False, []
        position["baseline"] = decision["baseline"]
        position["soft_metrics"] = decision.get("metrics") or {}
        return decision["decision"] == "SOFT_EXIT", list(decision.get("reason_codes") or [])

    # --------------------------------------------------------------------- exit
    def _start_exit(self, at, reason_code, reason_text, *, abandoned=frozenset(), codes=None, evidence=None):
        position = self.position
        position["exit"] = {"reason": reason_text, "code": reason_code, "codes": codes or [], "decided_at": at,
                            "evidence": _json(evidence or {}), "band_id": self.band.band_id if self.band else None}
        family = band_gate.stop_family(position["structure"]) if reason_code in band_gate.STOP_REASONS else None
        if family:
            # Live records the same, switch on or off: a stop or band break ends the family's session.
            self.cooldown_book.record_stop(family, at.astimezone(IST))
        if self.reentry_on:
            lost = reentry_guard.exit_was_loss((evidence or {}).get("metrics"))
            self.reentry_state[reentry_guard.STATE_KEY] = reentry_guard.record_exit(self.reentry_state, at, loss=lost)
        for leg in position["legs"]:
            if leg["open"] and leg["key"] in abandoned:
                leg["abandoned"] = True   # left to expire worthless, settled at expiry
        if self.intraday:
            self._work_exit(at)
        return {"status": "EXIT", "reason": reason_text, "exit_code": reason_code}

    def _work_exit(self, after):
        """Send the remaining exit orders; each fills on the leg's first candle after `after`."""
        position = self.position
        # Shorts are bought back first, then the protection is sold.
        legs = sorted((leg for leg in position["legs"] if leg["open"] and not leg.get("abandoned")),
                      key=lambda leg: leg["quantity"] > 0)
        for leg in legs:
            side = "BUY" if leg["quantity"] < 0 else "SELL"
            fill = self.broker.fill(self.chain, leg, side, leg["quantity"], after)
            if fill is None:
                self._warn("EXIT_LEG_WAITED_FOR_CANDLE")
                continue
            self._book_exit_fill(leg, fill)
        self._close_if_flat(after)

    def _book_exit_fill(self, leg, fill):
        leg["open"] = False
        leg["exit_price"] = fill.price
        leg.setdefault("fills", []).append(fill.as_dict())
        self.charges_paid += fill.charges["total"]

    def _close_if_flat(self, at):
        position = self.position
        if position is None or any(leg["open"] for leg in position["legs"]):
            return
        gross = ZERO
        charges = ZERO
        entry_credit = ZERO
        for leg in position["legs"]:
            sign = Decimal(1) if leg["quantity"] < 0 else Decimal(-1)   # a short receives premium on entry
            qty = abs(leg["quantity"])
            gross += sign * (leg["entry_price"] - leg["exit_price"]) * qty
            entry_credit += sign * leg["entry_price"] * qty
            charges += sum((D(fill["charges"]["total"]) for fill in leg["fills"]), ZERO)
        net = gross - charges
        self.realised_net += net
        exit = position["exit"] or {"reason": "Held to expiry and settled", "code": "EXPIRED_SETTLED", "codes": []}
        closed_at = max(datetime.fromisoformat(fill["at"]) for leg in position["legs"] for fill in leg["fills"])
        self.trades.append({
            "sequence": len(self.trades) + 1,
            "structure": position["structure"],
            "expiry": position["expiry"],
            "opened_at": position["opened_at"].isoformat(),
            "closed_at": closed_at.isoformat(),
            "exit_reason": exit["code"],
            "exit_detail": exit["reason"],
            "entry_band_id": position.get("band_id"),
            "exit_band_id": exit.get("band_id"),
            "exit": {"code": exit["code"], "detail": exit["reason"], "codes": exit.get("codes") or [],
                     "decided_at": exit["decided_at"].isoformat() if exit.get("decided_at") else None,
                     **(exit.get("evidence") or {})},
            "lots": str(self.parameters.get("lots", 1)),
            "entry": {"entry_score": position["entry_score"], "decided_at": position["decided_at"].isoformat(),
                      **position["evidence"]},
            "legs": _json([{k: v for k, v in leg.items() if k not in {"open"}} for leg in position["legs"]]),
            "entry_credit": str(entry_credit.quantize(Decimal("0.01"))),
            "max_loss": _json((position["evidence"].get("selected") or {}).get("max_loss")),
            "gross_pnl": str(gross.quantize(Decimal("0.01"))),
            "charges": str(charges.quantize(Decimal("0.01"))),
            "net_pnl": str(net.quantize(Decimal("0.01"))),
        })
        self.position = None

    # ------------------------------------------------------------------ helpers
    def _mark_open(self):
        position = self.position
        if position is None or self.chain is None:
            return ZERO
        at = datetime.combine(self.session, time(15, 31), tzinfo=IST)
        total = ZERO
        for leg in position["legs"]:
            if not leg["open"]:
                continue
            contract = self.chain.contract(date.fromisoformat(leg["expiration"]), leg["strike"], leg["right"])
            candle = contract.latest(at, timedelta(hours=7)) if contract else None
            mark = candle.close if candle else leg["entry_price"]
            total += (mark - leg["entry_price"]) * leg["quantity"]
        return total

    def _warn(self, code):
        self.warnings[code] = self.warnings.get(code, 0) + 1
