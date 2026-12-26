from datetime import date
from decimal import Decimal

from django.utils.dateparse import parse_datetime

from apps.instruments.models import Instrument

from ..option_analytics import reentry_guard
from ..option_analytics.band_gate import STATE_KEY as BAND_COOLDOWN, STOP_REASONS, record_stop, stop_family
from ..option_templates import (
    AUTO_OPTION_STRATEGY_KEY,
    COMMON_DEFAULTS,
    LEG_MISSING,
    OPTION_TEMPLATES,
    option_parameter_schema,
)
from .base import D, EvaluationContext, StrategyDecision, StrategyLegTarget, StrategyPlugin, StreamInput

EXIT_IN_PROGRESS = "Exit in progress: "
MAX_LEG_MISSING_EXITS_PER_DAY = 2


class OptionStrategyPlugin(StrategyPlugin):
    """Runtime adapter for the seeded RPS option templates.

    Entry is decided upstream in `option_execution`; this plugin turns the
    approved selection into leg targets and applies the lifecycle.  Intraday
    strategies exit through the analyst's exit gate (`finflock_options`,
    evaluated in `option_execution.prepare_exit_context` and reported as
    `exit_gate`). Daily strategies keep the previous lifecycle: contract
    expiry, hold period, or one of the three profit/regime soft exits.
    """

    key = "OPTION_TEMPLATE"
    name = "Option strategy"
    strategy_kind = "OPTIONS"
    execution_model = "MULTI_LEG_QUANTITY"
    requires_option_context = True
    supported_asset_types = ("STK", "IND")
    supported_directions = ("MULTI_LEG",)
    # The source's RPS is deliberately timeframe-independent: every derived
    # feature is cut strictly before the decision session and the session is
    # scored against its opening print, so a 1m, 5m or 15m replay produces the
    # same `rps_base` as a daily one (`trading/rps.py`,
    # `build_rps_observations`). The execution timeframe only decides how often
    # the entry window is sampled and at what price a fill happens, so the
    # strategy accepts the same timeframes the source can replay.
    supported_timeframes = ("1m", "5m", "15m", "1h", "1d")
    default_parameters = COMMON_DEFAULTS
    parameter_schema = option_parameter_schema()

    @classmethod
    def for_definition(cls, definition):
        plugin = cls()
        plugin.key = definition.key
        plugin.name = definition.name
        plugin.description = definition.description
        current_schema = option_parameter_schema()
        stored_schema = definition.parameter_schema or {}
        plugin.parameter_schema = {**current_schema, **stored_schema, "properties": {
            **current_schema["properties"], **stored_schema.get("properties", {}),
        }}
        plugin.default_parameters = {
            **COMMON_DEFAULTS,
            **{
                name: specification.get("default")
                for name, specification in plugin.parameter_schema.get("properties", {}).items()
                if "default" in specification
            },
        }
        plugin.supported_timeframes = tuple(definition.supported_timeframes or ("1d",))
        return plugin

    def validate_semantics(self, parameters, target_configuration):
        if parameters["entry_min_dte"] > parameters["entry_max_dte"]:
            raise ValueError("entry_min_dte must not exceed entry_max_dte")
        if D(parameters["atr_multiplier"]) != Decimal("0.75"):
            raise ValueError("The RPS V2 option boundary requires an ATR multiplier of exactly 0.75")

    def required_stream_inputs(self, parameters):
        period = int(parameters["atr_period"])
        warmup = max(75, period * 5 + 5)
        # The RPS features are derived in `option_analytics.rps` from completed
        # daily bars, never from this stream, so the only stream input the
        # decision needs is the bar series that paces evaluation.
        #
        # `weekly_atr` and `weekly_close` used to be declared here. They have no
        # counterpart in the source and already decided nothing, but a declared
        # INDICATOR must carry a non-null value on a warm-up bar before
        # `_warmup_inputs_ready` releases the strategy. Both are null on every
        # intraday bar -- a 14-period weekly figure needs about fourteen weeks
        # of history, which exceeds IBKR's ninety-day intraday cap -- so
        # declaring them made every timeframe below 1d impossible to activate.
        return [StreamInput("BAR", "OHLCV", warmup_bars=warmup)]

    def evaluate(self, context: EvaluationContext):
        option_context = context.bar.get("option_context") or {}
        prior_state = dict(context.state_data or {})
        held = tuple(context.attributed_positions or ())
        if held:
            return self._evaluate_exit(context, held, prior_state, option_context)

        if prior_state.get("exit_requested"):
            if context.active_orders:
                return StrategyDecision(
                    "HOLD", None, "FLAT", "Option exit orders are still active",
                    "EXIT_PENDING", state_data=prior_state,
                    targets=self._targets_from_state(prior_state, exit=True),
                )
            entered = prior_state.get("entered_expiries", [])
            failures = prior_state.get("leg_missing_exits")
            # The band cool-down is a record of the session's stops: the reset after an exit must not wipe it.
            cooldown = prior_state.get(BAND_COOLDOWN)
            # So is the re-entry guard's book: the wait after this exit is read from it.
            reentry = prior_state.get(reentry_guard.STATE_KEY)
            prior_state = {
                "entered_expiries": entered, **({"leg_missing_exits": failures} if failures else {}),
                **({BAND_COOLDOWN: cooldown} if cooldown else {}),
                **({reentry_guard.STATE_KEY: reentry} if reentry else {}),
            }

        if context.active_orders and prior_state.get("legs"):
            return StrategyDecision(
                "HOLD", None, "MULTI_LEG", "Option entry orders are still active",
                "ENTRY_PENDING", state_data=prior_state,
                targets=self._targets_from_state(prior_state),
            )

        status = option_context.get("status")
        entry_check = self._entry_check(context, option_context)
        if status != "READY":
            next_data = {
                **prior_state, **(option_context.get("state_data") or {}),
                **self._band_cooldown(option_context),
                "last_entry_check": entry_check,
            }
            return StrategyDecision(
                "NO_ACTION", None, "FLAT",
                option_context.get("reason") or "RPS option entry context is not ready",
                "FLAT", state_data=next_data,
            )

        selected_key = option_context["selected_strategy"]
        if self.key != AUTO_OPTION_STRATEGY_KEY and selected_key != self.key:
            raise ValueError(f"Option selection returned {selected_key} for fixed strategy {self.key}")
        entered_expiries = set(prior_state.get("entered_expiries") or [])
        selected_expiries = {str(item["expiration"]) for item in option_context["legs"]}
        if self._boolean(context.strategy_instance.parameters.get("one_entry_per_expiry", True)) and entered_expiries & selected_expiries:
            reason = "The strategy already entered this contract expiry"
            return StrategyDecision(
                "NO_ACTION", None, "FLAT", reason,
                "FLAT", state_data={
                    **prior_state,
                    "last_entry_check": {**entry_check, "status": "EXPIRY_ALREADY_ENTERED", "reason": reason},
                },
            )

        # A leg that keeps failing would otherwise buy and sell the hedges again on every bar.
        failures = prior_state.get("leg_missing_exits") or {}
        if (failures.get("date") == str(context.bar.get("window_end") or "")[:10]
                and failures.get("count", 0) >= MAX_LEG_MISSING_EXITS_PER_DAY):
            return StrategyDecision(
                "NO_ACTION", None, "FLAT",
                f"No more entries today: {failures['count']} entries were closed because a leg did not fill",
                "FLAT", state_data={**prior_state, "last_entry_check": entry_check},
            )

        lots = D(context.strategy_instance.parameters.get("lots", 1))
        legs = []
        state_legs = []
        for leg in option_context["legs"]:
            instrument = Instrument.objects.select_related("option_contract").get(pk=leg["instrument_id"])
            quantity = lots * D(instrument.lot_size) * D(leg.get("ratio", 1)) * (Decimal(1) if leg["side"] == "BUY" else Decimal(-1))
            legs.append(StrategyLegTarget(
                instrument=instrument,
                quantity=quantity,
                direction="LONG" if quantity > 0 else "SHORT",
                role=leg["role"],
                metadata={
                    "option_strategy": selected_key,
                    "expiration": leg["expiration"],
                    "side": leg["side"],
                    "hedge_first": leg["side"] == "BUY",
                    "lifecycle_locked": True,
                    "dhan_oi": leg.get("dhan_oi"),
                    "dhan_volume": leg.get("dhan_volume"),
                    "dhan_price": leg.get("dhan_price"),
                },
            ))
            state_legs.append({**leg, "target_quantity": str(quantity)})
        opened_at = str(context.bar.get("window_end") or context.event_metadata.get("event_time") or "")[:10]
        next_data = {
            **prior_state,
            "selected_strategy": selected_key,
            "opened_at": opened_at,
            "expiration": min(selected_expiries),
            "legs": state_legs,
            "entry_score": option_context.get("entry_score"),
            "selection_snapshot_id": option_context.get("selection_snapshot_id"),
            # The band the entry was measured in. The exit reads it by id; it never moves while the trade is open.
            "entry_band_id": option_context.get("band_id"),
            # The range, volume and IV the three soft exits are measured
            # against, fixed at entry and carried for the position's life.
            "exit_baseline": option_context.get("exit_baseline"),
            "atr14": option_context.get("atr14"),
            "entered_expiries": sorted(entered_expiries | selected_expiries),
            "exit_requested": False,
            "last_entry_check": entry_check,
            **self._band_cooldown(option_context),
            **self._reentry_record(context, prior_state, reentry_guard.record_entry),
        }
        return StrategyDecision(
            "ENTER_OPTIONS", None, "MULTI_LEG", option_context["reason"],
            "ENTRY_PENDING", confidence=D(option_context.get("entry_score", 0)) / Decimal(100),
            state_data=next_data, targets=tuple(legs),
        )

    @staticmethod
    def _band_cooldown(option_context):
        """The updated band cool-down from the entry context, as a state fragment (empty when the gate is off)."""
        cooldown = option_context.get(BAND_COOLDOWN)
        return {BAND_COOLDOWN: cooldown} if cooldown else {}

    def _record_band_stop(self, state_data, gate, context):
        """A stop or a band break goes into the band cool-down book, whether or not the entry gate is on (a record only).

        Written into `state_data` in place; it survives the post-exit reset like the rest of the book.
        """
        if gate.get("reason") not in STOP_REASONS:
            return
        family = stop_family(state_data.get("selected_strategy") or self.key)
        at = parse_datetime(str(context.bar.get("window_end") or ""))
        if family and at is not None:
            state_data[BAND_COOLDOWN] = record_stop(state_data, family, at)

    @staticmethod
    def _reentry_record(context, state_data, record):
        """The re-entry guard's book with this bar's entry or exit added, as a state fragment; empty when the guard is
        off for this strategy (5-minute and slower under AUTO), so their state is unchanged."""
        instance = context.strategy_instance
        if not reentry_guard.applies(instance.parameters, getattr(instance, "timeframe", None)):
            return {}
        at = parse_datetime(str(context.bar.get("window_end") or ""))
        if at is None:
            return {}
        return {reentry_guard.STATE_KEY: record(state_data, at)}

    def _evaluate_exit(self, context, held, state_data, option_context):
        expiries = [
            item.instrument.option_contract.expiration
            for item in held
            if hasattr(item.instrument, "option_contract")
        ]
        if not expiries:
            raise ValueError("Attributed option strategy position has no option expiry")
        event_date = date.fromisoformat(str(context.bar.get("window_end"))[:10])
        opened = date.fromisoformat(state_data["opened_at"]) if state_data.get("opened_at") else event_date
        hold_days = int(context.strategy_instance.parameters.get("hold_days", 0))
        exit_dte = int(context.strategy_instance.parameters.get("exit_dte", 0))
        nearest_expiry = min(expiries)
        strategy_exit = hold_days > 0 and (event_date - opened).days >= hold_days
        gate = option_context.get("exit_gate")
        if state_data.get("exit_requested"):
            # An exit already sent is finished, never reversed: a later bar that
            # would "hold" must not re-target legs that are being closed.
            # The stored reason stays the original one; the prefix is only for this bar's ledger row. Storing the
            # prefixed text added one more "Exit in progress: " every bar (errorfixx.md F7); the strip also
            # repairs a reason already stored that way.
            reason = str(state_data.get("exit_reason") or "")
            while reason.startswith(EXIT_IN_PROGRESS):
                reason = reason[len(EXIT_IN_PROGRESS):]
            reason = reason or "Exit in progress"
            return self._exit_decision(state_data, held, f"{EXIT_IN_PROGRESS}{reason}",
                                       state_data.get("exit_reason_codes"), state_data.get("exit_metrics"),
                                       stored_reason=reason)
        if gate is not None:
            state_data = {
                **state_data,
                **{key: value for key, value in (option_context.get("state_data") or {}).items()
                   if key in {"exit_gate_state", "exit_evaluation"}},
                "exit_gate_last": {key: gate.get(key) for key in
                                   ("action", "reason", "ledger_text", "metrics", "profile", "stop_cost_to_close")},
            }
            if gate.get("action") == "EXIT" and gate.get("reason") == LEG_MISSING:
                earlier = state_data.get("leg_missing_exits") or {}
                count = earlier.get("count", 0) if earlier.get("date") == event_date.isoformat() else 0
                state_data["leg_missing_exits"] = {"date": event_date.isoformat(), "count": count + 1}
            if gate.get("action") == "EXIT":
                self._record_band_stop(state_data, gate, context)
                lost = reentry_guard.exit_was_loss(gate.get("metrics"))
                state_data = {**state_data, **self._reentry_record(
                    context, state_data, lambda state, at: reentry_guard.record_exit(state, at, loss=lost))}
                return self._exit_decision(
                    state_data, held, gate.get("ledger_text") or gate.get("reason"), [gate.get("reason")],
                    {**(gate.get("metrics") or {}), "reference_orders": gate.get("orders") or [],
                     "abandoned_legs": gate.get("abandoned_legs") or []},
                    abandoned=set(gate.get("abandoned_legs") or []),
                )
            expiry_exit = soft_exit = False
            decision = {}
        else:
            expiry_exit = (nearest_expiry - event_date).days <= exit_dte
            decision = option_context.get("exit_decision") or {}
            soft_exit = option_context.get("status") == "SOFT_EXIT"
        # The running peak P&L the giveback rules measure against moves every
        # bar, so the refreshed baseline is kept whether or not anything fired.
        if option_context.get("exit_baseline"):
            state_data = {**state_data, "exit_baseline": option_context["exit_baseline"]}
        if not (expiry_exit or strategy_exit or soft_exit):
            if context.active_orders and state_data.get("legs"):
                targets = self._targets_from_state(state_data)
            else:
                targets = tuple(
                    StrategyLegTarget(
                        instrument=item.instrument,
                        quantity=D(item.quantity),
                        direction="LONG" if D(item.quantity) > 0 else "SHORT",
                        role=self._state_leg(state_data, item.instrument_id).get("role", ""),
                        metadata=self._target_metadata(
                            state_data,
                            self._state_leg(state_data, item.instrument_id),
                        ),
                    )
                    for item in held
                )
            return StrategyDecision(
                "HOLD_OPTIONS", None, "MULTI_LEG", "Selected option strategy remains inside its lifecycle",
                "LONG", state_data=state_data, targets=targets,
            )
        if expiry_exit:
            reason = "Contract expiry exit"
        elif strategy_exit:
            reason = "Strategy hold-period exit"
        else:
            reason = "Approved soft exit: " + "; ".join(decision.get("reason_codes") or [])
        state_data = {**state_data, **self._reentry_record(context, state_data, reentry_guard.record_exit)}
        return self._exit_decision(
            state_data, held, reason,
            decision.get("reason_codes") if soft_exit else None,
            decision.get("metrics") if soft_exit else None,
        )

    def _exit_decision(self, state_data, held, reason, codes, metrics, *, abandoned=frozenset(), stored_reason=None):
        """Flatten every held leg (legs the gate abandons to expiry excepted)."""
        targets = tuple(
            StrategyLegTarget(
                instrument=item.instrument,
                quantity=Decimal(0),
                direction="FLAT",
                role=next((leg.get("role", "") for leg in state_data.get("legs", []) if leg.get("instrument_id") == item.instrument_id), ""),
                metadata={
                    "option_strategy": state_data.get("selected_strategy", self.key),
                    "expiration": item.instrument.option_contract.expiration.isoformat(),
                    "lifecycle_locked": True,
                    "exit": True,
                },
            )
            for item in held
            if str(getattr(getattr(item.instrument, "broker_contract", None), "conid", item.instrument_id)) not in abandoned
        )
        return StrategyDecision(
            "EXIT_OPTIONS", None, "FLAT", reason, "EXIT_PENDING",
            state_data={
                **state_data, "exit_requested": True, "exit_reason": stored_reason or reason,
                "exit_reason_codes": codes, "exit_metrics": metrics,
            },
            targets=targets,
        )

    @staticmethod
    def _entry_check(context, option_context):
        """The latest entry decision, whole and self-contained.

        Refusals are the normal outcome, so the operator question is always
        which gate refused and on what number. This record answers it for the
        bar just evaluated alone: nothing is carried over from an earlier bar,
        so an early refusal (entry window, no expiry) never shows the evidence
        of a later gate from a previous session as if it were current.
        """
        parameters = context.strategy_instance.parameters
        observation = option_context.get("rps_observation") or {}
        return {
            "status": option_context.get("status") or "UNKNOWN",
            "reason": option_context.get("reason") or "RPS option entry context is not ready",
            "evaluated_at": str(context.bar.get("window_end") or context.event_metadata.get("event_time") or ""),
            "entry_score": option_context.get("entry_score"),
            "entry_threshold": option_context.get("entry_threshold", str(parameters.get("rps_threshold"))),
            "iv_score_threshold": str(parameters.get("rps_iv_score_threshold", 60)),
            "entry_score_components": observation.get("component_scores"),
            "spot": observation.get("spot"),
            "atr_support": observation.get("atr_support"),
            "atr_resistance": observation.get("atr_resistance"),
            "oi_support": observation.get("oi_support"),
            "oi_resistance": observation.get("oi_resistance"),
            "iv_rank_252": observation.get("iv_rank_252"),
            "iv_percentile_252": observation.get("iv_percentile_252"),
            "chain_features_available": observation.get("chain_features_available"),
            "selection_evidence": option_context.get("selection_evidence"),
        }

    def _targets_from_state(self, state_data, *, exit=False):
        from apps.instruments.models import Instrument

        legs = list(state_data.get("legs") or [])
        instruments = {
            item.pk: item
            for item in Instrument.objects.filter(
                pk__in=[int(leg["instrument_id"]) for leg in legs]
            ).select_related("option_contract")
        }
        return tuple(
            StrategyLegTarget(
                instrument=instruments[int(leg["instrument_id"])],
                quantity=Decimal(0) if exit else D(leg["target_quantity"]),
                direction=(
                    "FLAT" if exit else
                    ("LONG" if D(leg["target_quantity"]) > 0 else "SHORT")
                ),
                role=leg.get("role", ""),
                metadata=self._target_metadata(state_data, leg, exit=exit),
            )
            for leg in legs
            if int(leg["instrument_id"]) in instruments
        )

    @staticmethod
    def _state_leg(state_data, instrument_id):
        return next(
            (
                leg for leg in state_data.get("legs", [])
                if int(leg.get("instrument_id", 0)) == int(instrument_id)
            ),
            {},
        )

    def _target_metadata(self, state_data, leg, *, exit=False):
        return {
            "option_strategy": state_data.get("selected_strategy", self.key),
            "expiration": leg.get("expiration") or state_data.get("expiration"),
            "side": leg.get("side"),
            "hedge_first": leg.get("side") == "BUY",
            "lifecycle_locked": True,
            "dhan_oi": leg.get("dhan_oi"),
            "dhan_volume": leg.get("dhan_volume"),
            "dhan_price": leg.get("dhan_price"),
            "exit": exit,
        }

    @staticmethod
    def _boolean(value):
        return value if isinstance(value, bool) else str(value).strip().lower() in {"1", "true", "yes", "on"}
