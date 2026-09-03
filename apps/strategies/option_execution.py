"""Entry-time ATR/OI selection and IBKR contract qualification for options."""

from datetime import date
from decimal import Decimal

from django.conf import settings
from django.utils import timezone
from django.utils.dateparse import parse_datetime

from apps.instruments.services import option_chain, qualify_option_contract
from apps.market_data.dhan_options import DhanOptionChainClient
from apps.market_streams.models import InstrumentMarketState
from apps.market_streams.subscriptions import acquire_consumer_lease

from .models import OptionSelectionSnapshot, StrategyAttributedPosition
from .option_templates import AUTO_CANDIDATES, AUTO_OPTION_STRATEGY_KEY


D = Decimal
MODEL_VERSION = "rps-v2-framework-2026-09-normalized100/weekly-atr075-oi-top5-v1"
RPS_SCORE_SCALE = D("100")
RPS_SCORE_WEIGHTS = {
    "atr_range": D("50"),
    "oi_structure": D("50"),
}


def _quantile(values, probability):
    ordered = sorted(D(value) for value in values)
    if not ordered:
        return None
    position = D(len(ordered) - 1) * D(str(probability))
    lower = int(position)
    upper = min(lower + 1, len(ordered) - 1)
    fraction = position - D(lower)
    return ordered[lower] + fraction * (ordered[upper] - ordered[lower])


def weighted_oi_wall(rows, right, spot, top_k=5):
    """Return the OI-weighted top-five support/resistance strike."""
    candidates = [
        row for row in rows
        if row["right"] == right and row.get("oi") is not None and row["oi"] > 0
        and ((right == "P" and row["strike"] <= spot) or (right == "C" and row["strike"] >= spot))
    ]
    if not candidates:
        return None
    lower = _quantile((row["oi"] for row in candidates), "0.01")
    upper = _quantile((row["oi"] for row in candidates), "0.99")
    ranked = [
        {
            **row,
            "oi_score": min(max(D(row["oi"]), lower), upper),
        }
        for row in candidates
    ]
    top = sorted(
        ranked,
        key=lambda row: (row["oi_score"], -abs(row["strike"] - spot)),
        reverse=True,
    )[:top_k]
    total = sum((row["oi_score"] for row in top), D(0))
    if not top or total <= 0:
        return None
    return sum((row["strike"] * row["oi_score"] for row in top), D(0)) / total


def range_score(spot, support, resistance):
    if support is None or resistance is None or support >= resistance:
        return None
    nearest = min(spot - support, resistance - spot)
    return max(D(0), min(D(100), D(200) * nearest / (resistance - support)))


def entry_score(spot, atr_support, atr_resistance, oi_support, oi_resistance):
    """Both the frozen ATR envelope and current OI walls must confirm entry."""
    scores = {
        "atr_range": range_score(spot, atr_support, atr_resistance),
        "oi_structure": range_score(spot, oi_support, oi_resistance),
    }
    if any(score is None for score in scores.values()):
        return None
    available_weight = sum(RPS_SCORE_WEIGHTS.values(), D(0))
    return sum(
        RPS_SCORE_WEIGHTS[name] * score for name, score in scores.items()
    ) / available_weight


def _eligible(row, parameters):
    return (
        row.get("price") is not None and row["price"] > 0
        and row.get("oi") is not None and row["oi"] >= int(parameters["minimum_open_interest"])
        and row.get("volume") is not None and row["volume"] >= int(parameters.get("minimum_volume", 0))
    )


def _pick(rows, right, target, parameters, *, maximum=None):
    choices = [
        row for row in rows if row["right"] == right and _eligible(row, parameters)
        and (maximum is None or row["strike"] <= maximum)
    ]
    return min(choices, key=lambda row: (abs(row["strike"] - target), -row["oi"], -row["volume"])) if choices else None


def _next_strike(rows, quote, direction, parameters):
    choices = sorted({
        row["strike"] for row in rows
        if row["right"] == quote["right"] and _eligible(row, parameters)
        and (row["strike"] < quote["strike"] if direction < 0 else row["strike"] > quote["strike"])
    }, reverse=direction < 0)
    return _pick(rows, quote["right"], choices[0], parameters) if choices else None


def select_template_legs(strategy_key, chains, parameters, *, spot, oi_support, oi_resistance):
    """Resolve one source template to liquid point-in-time Dhan observations."""
    main = chains["main"]["rows"]
    expiry = chains["main"]["expiration"]
    atm_call = _pick(main, "C", spot, parameters)
    atm_put = _pick(main, "P", spot, parameters)
    short_put = _pick(main, "P", oi_support, parameters, maximum=spot)
    short_call = _pick(main, "C", oi_resistance, parameters)

    def leg(role, side, quote, group="main"):
        return None if quote is None else {
            **quote, "role": role, "side": side, "ratio": 1,
            "expiration": chains[group]["expiration"], "expiry_group": group,
        }

    if strategy_key == "CASH_SECURED_PUT":
        result = [leg("short_put", "SELL", short_put)]
    elif strategy_key in {"PUT_CREDIT_SPREAD", "DELTA_PUT_CREDIT_SPREAD"}:
        if strategy_key == "DELTA_PUT_CREDIT_SPREAD":
            puts = [row for row in main if row["right"] == "P" and row.get("delta") is not None and _eligible(row, parameters)]
            short_put = min(puts, key=lambda row: abs(row["delta"] - D(str(parameters["target_delta"])))) if puts else None
            long_put = _pick(main, "P", short_put["strike"] - D(str(parameters["strike_width"])), parameters, maximum=short_put["strike"] - D("0.00000001")) if short_put else None
        else:
            long_put = _next_strike(main, short_put, -1, parameters) if short_put else None
        result = [leg("long_put", "BUY", long_put), leg("short_put", "SELL", short_put)]
    elif strategy_key == "CALL_CREDIT_SPREAD":
        long_call = _next_strike(main, short_call, 1, parameters) if short_call else None
        result = [leg("short_call", "SELL", short_call), leg("long_call", "BUY", long_call)]
    elif strategy_key == "IRON_CONDOR":
        long_put = _next_strike(main, short_put, -1, parameters) if short_put else None
        long_call = _next_strike(main, short_call, 1, parameters) if short_call else None
        result = [
            leg("long_put", "BUY", long_put), leg("short_put", "SELL", short_put),
            leg("short_call", "SELL", short_call), leg("long_call", "BUY", long_call),
        ]
    elif strategy_key == "IRON_BUTTERFLY":
        long_put = _next_strike(main, atm_put, -1, parameters) if atm_put else None
        long_call = _next_strike(main, atm_call, 1, parameters) if atm_call else None
        result = [
            leg("long_put", "BUY", long_put), leg("short_put", "SELL", atm_put),
            leg("short_call", "SELL", atm_call), leg("long_call", "BUY", long_call),
        ]
    elif strategy_key == "LONG_ATM_STRADDLE":
        result = [leg("long_call", "BUY", atm_call), leg("long_put", "BUY", atm_put)]
    elif strategy_key == "CALENDAR_CALL":
        near = _pick(chains["near"]["rows"], "C", spot, parameters)
        far = _pick(chains["far"]["rows"], "C", spot, parameters)
        result = [leg("long_call", "BUY", far, "far"), leg("short_call", "SELL", near, "near")]
    else:
        raise ValueError(f"Unknown option strategy template {strategy_key}")
    if any(item is None for item in result):
        return []
    return result


def _expiry_payoff(legs, terminal):
    value = D(0)
    for leg in legs:
        quantity = D(1) if leg["side"] == "BUY" else D(-1)
        value -= quantity * leg["price"]
        intrinsic = max(
            terminal - leg["strike"] if leg["right"] == "C" else leg["strike"] - terminal,
            D(0),
        )
        value += quantity * intrinsic
    return value


def candidate_risk_profile(strategy_key, legs, *, spot, atr_support, atr_resistance):
    if not legs:
        return None
    strikes = [leg["strike"] for leg in legs]
    span = max(atr_resistance - atr_support, max(strikes) - min(strikes), D(1))
    grid = sorted({D(0), atr_support, spot, atr_resistance, max(strikes) + span * D(2), *strikes})
    payoffs = [_expiry_payoff(legs, point) for point in grid]
    max_loss = max(D(0), -min(payoffs))
    expected_downside = sum((max(D(0), -_expiry_payoff(legs, point)) for point in (atr_support, spot, atr_resistance)), D(0)) / D(3)
    spreads = []
    for leg in legs:
        if leg.get("bid") and leg.get("ask") and leg["ask"] >= leg["bid"]:
            mid = (leg["bid"] + leg["ask"]) / D(2)
            if mid:
                spreads.append((leg["ask"] - leg["bid"]) / mid)
    liquidity_penalty = min(D("0.50"), sum(spreads, D(0)) / D(len(spreads)) if spreads else D("0.05"))
    risk = (max_loss * D("0.70") + expected_downside * D("0.30")) * (D(1) + liquidity_penalty)
    return {
        "strategy_key": strategy_key,
        "risk_score": str(risk.quantize(D("0.000001"))),
        "max_loss": str(max_loss.quantize(D("0.000001"))),
        "expected_downside": str(expected_downside.quantize(D("0.000001"))),
        "liquidity_penalty": str(liquidity_penalty.quantize(D("0.000001"))),
    }


def _context_from_snapshot(instance, snapshot):
    legs = list(snapshot.selected_legs)
    instrument_ids = [int(leg["instrument_id"]) for leg in legs]
    states = {
        state.instrument_id: state
        for state in InstrumentMarketState.objects.filter(instrument_id__in=instrument_ids)
    }
    ready = len(states) == len(instrument_ids) and all(
        states[instrument_id].is_execution_usable(execution_mode=instance.execution_mode)
        for instrument_id in instrument_ids
    )
    state_data = {
        "selected_strategy": snapshot.selected_strategy,
        "selection_snapshot_id": snapshot.pk,
        "expiration": snapshot.expiration.isoformat(),
        "legs": legs,
    }
    return {
        "status": "READY" if ready else "WAITING_FOR_OPTION_QUOTES",
        "reason": (
            f"ATR/OI score {snapshot.entry_score} selected {snapshot.selected_strategy}"
            if ready else "Selected IBKR option contracts are waiting for fresh executable quotes"
        ),
        "selected_strategy": snapshot.selected_strategy,
        "entry_score": str(snapshot.entry_score),
        "selection_snapshot_id": snapshot.pk,
        "legs": legs,
        "state_data": state_data,
    }


def _ensure_option_leases(instance, legs):
    from apps.instruments.models import Instrument

    instrument_ids = {int(leg["instrument_id"]) for leg in legs}
    instruments = {item.pk:item for item in Instrument.objects.filter(pk__in=instrument_ids)}
    for instrument_id in instrument_ids:
        acquire_consumer_lease(
            gateway_session=instance.portfolio.gateway_session,
            instrument=instruments[instrument_id],
            timeframe=settings.OPTION_STRATEGY_MARKET_DATA_TIMEFRAME,
            consumer_type="STRATEGY",
            lease_key=f"strategy:{instance.pk}:leg:{instrument_id}",
            ttl_seconds=settings.OPTION_STRATEGY_MARKET_DATA_LEASE_SECONDS,
        )


def _chain_for_expiry(ibkr, expiration, strike):
    matches = [
        row for row in ibkr["chains"]
        if expiration.isoformat() in row["expirations"]
        and D(str(strike)) in {D(value) for value in row["strikes"]}
    ]
    if not matches:
        raise ValueError(f"IBKR option chain has no exact {expiration} strike {strike}")
    return sorted(matches, key=lambda row: (row["exchange"] != "SMART", row["trading_class"]))[0]


def prepare_option_context(instance, version, bar, indicators, *, dhan_client=None, gateway=None):
    """Prepare an auditable, executable option selection for one final bar."""
    held_ids = list(StrategyAttributedPosition.objects.filter(
        strategy_instance=instance, portfolio=instance.portfolio
    ).exclude(quantity=0).values_list("instrument_id",flat=True))
    if held_ids:
        _ensure_option_leases(instance,[{"instrument_id":instrument_id} for instrument_id in held_ids])
        return {"status": "LOCKED_POSITION", "reason": "Open option structure remains locked"}

    locked_snapshot_id=(instance.state_data or {}).get("selection_snapshot_id")
    if (instance.state_data or {}).get("legs") and locked_snapshot_id:
        locked=OptionSelectionSnapshot.objects.filter(
            pk=locked_snapshot_id,strategy_instance=instance,
        ).first()
        if locked:
            _ensure_option_leases(instance,locked.selected_legs)
            return _context_from_snapshot(instance,locked)

    market_bar_id = str(bar.get("bar_id") or bar.get("event_id"))
    market_bar_version = int(bar.get("version", 1))
    existing = OptionSelectionSnapshot.objects.filter(
        strategy_instance=instance, strategy_version=version,
        market_bar_id=market_bar_id, market_bar_version=market_bar_version,
    ).first()
    if existing:
        _ensure_option_leases(instance,existing.selected_legs)
        return _context_from_snapshot(instance, existing)

    atr = indicators.get("weekly_atr")
    reference = indicators.get("weekly_close")
    if atr is None or reference is None or D(str(atr)) <= 0:
        return {"status": "MISSING_BOUNDARY", "reason": "Completed weekly ATR/close boundary is unavailable"}
    atr, reference = D(str(atr)), D(str(reference))
    multiplier = D("0.75")
    atr_support, atr_resistance = reference - multiplier * atr, reference + multiplier * atr
    parameters = instance.parameters
    event_stamp = parse_datetime(str(bar.get("window_end"))) or timezone.now()
    event_date = event_stamp.date()
    client = dhan_client or DhanOptionChainClient()
    expiries = [
        expiry for expiry in client.expiries(instance.instrument, parameters)
        if int(parameters["entry_min_dte"]) <= (expiry - event_date).days <= int(parameters["entry_max_dte"])
    ]
    if not expiries:
        return {"status": "NO_EXPIRY", "reason": "No Dhan expiry is inside the configured entry DTE window"}
    if instance.definition.key == "CALENDAR_CALL":
        near_candidates = [expiry for expiry in expiries if 1 <= (expiry-event_date).days <= 24]
        far_candidates = [expiry for expiry in expiries if 25 <= (expiry-event_date).days <= 90]
        if not near_candidates or not far_candidates:
            return {"status": "NO_EXPIRY", "reason": "Calendar call requires a 1-24 DTE near expiry and a 25-90 DTE far expiry"}
        near_expiry, far_expiry = near_candidates[0], far_candidates[0]
    else:
        near_expiry = expiries[0]
        far_expiry = near_expiry
    main_chain = client.chain(instance.instrument, parameters, near_expiry)
    chains = {"main": main_chain, "near": main_chain}
    if instance.definition.key == "CALENDAR_CALL":
        chains["far"] = client.chain(instance.instrument, parameters, far_expiry)
    else:
        chains["far"] = main_chain

    spot = main_chain["spot"]
    oi_support = weighted_oi_wall(main_chain["rows"], "P", spot)
    oi_resistance = weighted_oi_wall(main_chain["rows"], "C", spot)
    score = entry_score(spot, atr_support, atr_resistance, oi_support, oi_resistance)
    if score is None:
        return {"status": "NO_OI_CONFIRMATION", "reason": "Top-five put/call OI walls do not form a valid range"}
    threshold = D(str(parameters["rps_threshold"]))
    if score < threshold:
        return {
            "status": "ENTRY_GATE_CLOSED",
            "reason": f"ATR/OI entry score {score.quantize(D('0.01'))} is below {threshold}",
            "entry_score": str(score),
        }

    candidate_keys = AUTO_CANDIDATES if instance.definition.key == AUTO_OPTION_STRATEGY_KEY else (instance.definition.key,)
    candidates = []
    legs_by_candidate = {}
    for key in candidate_keys:
        legs = select_template_legs(
            key, chains, parameters, spot=spot,
            oi_support=oi_support, oi_resistance=oi_resistance,
        )
        profile = candidate_risk_profile(
            key, legs, spot=spot, atr_support=atr_support, atr_resistance=atr_resistance,
        )
        if profile:
            candidates.append(profile)
            legs_by_candidate[key] = legs
    if not candidates:
        return {"status": "NO_LIQUID_STRUCTURE", "reason": "No option template passed OI, volume, and price requirements"}
    candidates.sort(key=lambda row: (D(row["risk_score"]), row["strategy_key"]))

    ibkr = option_chain(
        underlying_instrument=instance.instrument,
        gateway=gateway,
        gateway_session=instance.portfolio.gateway_session,
    )
    selected_key = None
    selected = []
    selected_definitions = []
    for profile in candidates:
        candidate_key = profile["strategy_key"]
        candidate_legs = legs_by_candidate[candidate_key]
        try:
            definitions = [
                _chain_for_expiry(ibkr, leg["expiration"], leg["strike"])
                for leg in candidate_legs
            ]
        except ValueError as exc:
            profile["ibkr_feasible"] = False
            profile["ibkr_rejection"] = str(exc)
            continue
        profile["ibkr_feasible"] = True
        selected_key = candidate_key
        selected = candidate_legs
        selected_definitions = definitions
        break
    if selected_key is None:
        return {
            "status": "NO_IBKR_STRUCTURE",
            "reason": "No Dhan-selected structure has exact matching strikes and expiries in the IBKR chain",
            "candidate_rankings": candidates,
        }
    qualified_legs = []
    for leg, definition in zip(selected, selected_definitions):
        instrument, _, option = qualify_option_contract(
            underlying_instrument=instance.instrument,
            expiration=leg["expiration"].isoformat(), strike=str(leg["strike"]),
            right=leg["right"], multiplier=definition["multiplier"],
            trading_class=definition["trading_class"], exchange=definition["exchange"],
            gateway=gateway, gateway_session=instance.portfolio.gateway_session,
        )
        qualified_legs.append({
            "instrument_id": instrument.pk, "conid": instrument.broker_contract.conid,
            "role": leg["role"], "side": leg["side"], "ratio": leg["ratio"],
            "right": option.right, "strike": str(option.strike),
            "expiration": option.expiration.isoformat(), "multiplier": str(option.multiplier),
            "dhan_oi": leg["oi"], "dhan_volume": leg["volume"],
            "dhan_price": str(leg["price"]),
        })

    snapshot = OptionSelectionSnapshot.objects.create(
        strategy_instance=instance, strategy_version=version,
        market_bar_id=market_bar_id, market_bar_version=market_bar_version,
        observed_at=main_chain["observed_at"], provider="DHAN", model_version=MODEL_VERSION,
        atr_reference=reference, atr_value=atr, atr_support=atr_support,
        atr_resistance=atr_resistance, oi_support=oi_support, oi_resistance=oi_resistance,
        spot=spot, entry_score=score, selected_strategy=selected_key,
        expiration=near_expiry, candidate_rankings=candidates, selected_legs=qualified_legs,
        source_snapshot={
            "dhan_observed_at": main_chain["observed_at"].isoformat(),
            "oi_top_k": 5, "atr_multiplier": "0.75",
            "entry_threshold": str(threshold),
            "entry_score_scale": str(RPS_SCORE_SCALE),
            "entry_score_weights": {
                name: str(weight) for name, weight in RPS_SCORE_WEIGHTS.items()
            },
        },
    )
    _ensure_option_leases(instance,qualified_legs)
    return _context_from_snapshot(instance, snapshot)
