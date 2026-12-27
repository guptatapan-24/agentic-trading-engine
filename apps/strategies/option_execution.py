"""Entry-time RPS selection and gateway (IBKR or Kite) contract qualification for options.

The decision rules are the Aryan_Options backend's, in its order:

1. the causal daily ATR/OI RPS V2 score must clear `rps_threshold`
   (``option_analytics.rps``);
2. every candidate structure is priced and put through the approved
   range/IV/breach entry gate against its **own** boundaries
   (``option_analytics.entry_signal`` -> ``option_analytics.range_entry``);
3. survivors clear the causal bounded-loss, POP and EV pre-filters, the approved
   market-state routing, the hard gates and the 14-factor TQS, and the
   risk-adjusted winner is entered (``option_analytics.runtime``).

Open positions are held to expiry.  The only discretionary close is one of the
three profit/regime soft exits in ``option_analytics.exit_policy``; the range is
reported, never gated on.
"""

from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo
from decimal import Decimal

from django.conf import settings
from django.utils import timezone
from django.utils.dateparse import parse_datetime

from apps.instruments.services import option_chain, qualify_option_contract
from apps.market_data.dhan_options import DhanOptionChainClient
from apps.broker_gateway.client import GatewayError
from apps.market_data.ibkr_options import IBKROptionChainClient, IBKROptionDataUnavailable
from apps.market_data.primary import (
    GATEWAY_OPTION_CHAIN_PROVIDERS, GATEWAY_PROVIDERS, option_chain_provider, primary_provider,
    session_provider, uses_gateway_option_chain,
)
from apps.market_data.remote_features import (
    RemoteFeatureProvider, RemoteFeatureUnavailable, remote_features_enabled,
    remote_symbol, decision_day,
)
from apps.market_streams.models import InstrumentMarketState, MarketBar
from apps.market_streams.subscriptions import acquire_consumer_lease

from .models import OptionSelectionSnapshot, StrategyAttributedPosition
from .option_analytics import rps as rps_engine
from .option_analytics import band_gate
from .option_analytics import band_strikes
from .option_analytics import entry_quality
from .option_analytics import gate_runtime
from .option_analytics import reentry_guard
from .option_analytics import session_band
from .option_analytics.dynamic_exit import DynamicExitController, entry_baseline
from .option_analytics.finflock_options import ExitGate
from .option_analytics.runtime import rank_candidates
from .option_templates import AUTO_CANDIDATES, AUTO_OPTION_STRATEGY_KEY, LEG_MISSING, OPTION_TEMPLATES

LAST_ENTRY_BAR = (15, 15)  # IST end of the last intraday bar that may open a structure


D = Decimal
MODEL_VERSION = f"{rps_engine.MODEL_VERSION}/{rps_engine.BOUNDARY_VERSION}"
# The source's `rps_feature_warmup_days`. The 252-session windows behind
# `atr_realized_vol`, `trend_adx` and `bollinger_compression` need materially
# more history than the streaming warm-up buffer carries, so the RPS features
# are read straight from completed daily bars rather than from indicators.
FEATURE_HISTORY_SESSIONS = 500


def _daily_history(instrument, observed_at, provider=None):
    """Completed primary-provider daily bars strictly before the decision timestamp.

    De-duplicated newest-version-first per `bar_id`, the same way the rest of
    this runtime reads a bar series, and cut at `observed_at` so a feature can
    never be built from a bar the decision could not have seen.

    The series comes from one gateway provider only (KITE or IBKR, never
    mixed): the requested one, else the deployment's primary provider; when
    that provider has persisted no daily bar for the instrument, the other
    gateway provider's series is read instead.
    """
    preferred = str(provider or primary_provider()).upper()
    order = [preferred, *sorted(GATEWAY_PROVIDERS - {preferred})]
    rows = []
    for candidate in order:
        rows = list(MarketBar.objects.filter(
            instrument=instrument, interval="1d", is_final=True,
            window_end__lte=observed_at, provider=candidate,
        ).order_by("-window_end", "-version").values(
            "bar_id", "window_end", "open", "high", "low", "close", "volume",
        )[:FEATURE_HISTORY_SESSIONS * 2])
        if rows:
            break
    bars, seen = [], set()
    for row in rows:
        if row["bar_id"] in seen:
            continue
        seen.add(row["bar_id"])
        bars.append(row)
        if len(bars) == FEATURE_HISTORY_SESSIONS:
            break
    return list(reversed(bars))


# Largest gap between the target delta and the short put actually chosen.
DELTA_TOLERANCE = D("0.05")


def _eligible(row, parameters):
    """Whether a quote is executable enough to be entered."""
    return (
        row.get("price") is not None and row["price"] > 0
        and row.get("oi") is not None and row["oi"] >= int(parameters["minimum_open_interest"])
        and row.get("volume") is not None and row["volume"] >= int(parameters.get("minimum_volume", 0))
    )


def _priced(row):
    return row.get("price") is not None and row["price"] > 0


def strike_ladder(rows, right, spot):
    """The priced strikes of one right in ascending order, and the ATM index.

    The ladder is built on *priced* quotes only, matching the source's
    price-only candidate filter, so an offset counts the same strikes the source
    would count.  Screening it by open interest first would silently renumber
    every offset whenever a thin strike dropped out; the liquidity requirement
    is applied to the chosen legs instead, where it rejects the structure rather
    than shifting it.
    """
    ladder = sorted(
        (row for row in rows if row["right"] == right and _priced(row)),
        key=lambda row: row["strike"],
    )
    if not ladder:
        return None, None
    atm = min(range(len(ladder)), key=lambda index: abs(ladder[index]["strike"] - spot))
    return ladder, atm


def _at_offset(rows, right, offset, spot):
    ladder, atm = strike_ladder(rows, right, spot)
    if ladder is None:
        return None
    index = atm + int(offset)
    return ladder[index] if 0 <= index < len(ladder) else None


def _band_condor_quotes(chains, parameters, *, spot, band, decided_at):
    """The four quotes of an iron condor placed by the session band, by role, or None for "no structure".

    The shorts sit at or beyond the horizon-scaled band (`band_engine.place_strikes`); each wing is the template's, or
    `band_wing_points`. Missing a band, a decision time, an ATM IV or an eligible strike outward gives None: the
    structure is not traded rather than traded somewhere else.
    """
    if band is None or decided_at is None:
        return None
    main = chains["main"]
    rows = main["rows"]
    puts, put_atm = strike_ladder(rows, "P", spot)
    calls, call_atm = strike_ladder(rows, "C", spot)
    if puts is None or calls is None:
        return None
    iv = band_strikes.atm_iv(puts[put_atm], calls[call_atm])
    step = band_strikes.grid_step(rows)
    wing = band_strikes.wing_points(parameters)
    if wing is None:
        legs = {item["role"]: item for item in OPTION_TEMPLATES["IRON_CONDOR"]["legs"]}
        short = _at_offset(rows, "P", legs["short_put"]["offset"], spot)
        long = _at_offset(rows, "P", legs["long_put"]["offset"], spot)
        wing = None if short is None or long is None else float(short["strike"] - long["strike"])
    if iv is None or step is None or wing is None or wing <= 0:
        return None
    trading_days = gate_runtime.nse_calendar().trading_days_to_expiry(decided_at, main["expiration"])
    return band_strikes.place_condor(
        band_strikes.eligible_rows(rows, "P", lambda row: _eligible(row, parameters)),
        band_strikes.eligible_rows(rows, "C", lambda row: _eligible(row, parameters)),
        band=band, spot=float(spot), trading_days=trading_days, iv=iv, wing=wing, step=step,
    )


def select_template_legs(strategy_key, chains, parameters, *, spot, band=None, decided_at=None):
    """Resolve one source template to liquid point-in-time observations.

    Strikes are chosen by ATM offset on each right's ladder -- the source's
    `ATMOffsetSelector` -- so a structure's shape is fixed by the template and
    never moved by where an open-interest wall happens to sit.  Open interest is
    an RPS *factor* and an independent confirmation; it does not select strikes.

    The one exception is an iron condor with `band_strike_mode = "BAND"` (ATR band plan, phase 5): its shorts are placed
    at or beyond the horizon-scaled session `band` (a `band_engine.BandContext`) as of `decided_at`. `band` and
    `decided_at` are read only then; with the default mode the result is the template's, whatever they hold.
    """
    template = OPTION_TEMPLATES[strategy_key]
    band_mode = band_strikes.band_strikes_on(parameters) and strategy_key == "IRON_CONDOR"

    def leg(schema, quote):
        group = schema["expiry_group"]
        return None if quote is None else {
            **quote, "role": schema["role"], "side": schema["side"], "ratio": 1,
            "expiration": chains[group]["expiration"], "expiry_group": group,
        }

    if band_mode:
        placed = _band_condor_quotes(chains, parameters, spot=spot, band=band, decided_at=decided_at)
        if placed is None:
            return []
        result = [leg(schema, placed[schema["role"]]) for schema in template["legs"]]
    elif strategy_key == "DELTA_PUT_CREDIT_SPREAD":
        main = chains["main"]["rows"]
        puts = [
            row for row in main
            if row["right"] == "P" and row.get("delta") is not None and _eligible(row, parameters)
        ]
        if not puts:
            return []
        target_delta = D(str(parameters["target_delta"]))
        short = min(puts, key=lambda row: abs(row["delta"] - target_delta))
        # The nearest fetched put can be far from the target when the target
        # strike lies outside the fetched window; shorting it would silently
        # trade a different risk. No structure rather than the wrong one.
        if abs(short["delta"] - target_delta) > DELTA_TOLERANCE:
            return []
        target = short["strike"] - D(str(parameters["strike_width"]))
        below = [row for row in puts if row["strike"] < short["strike"]]
        long_put = min(below, key=lambda row: abs(row["strike"] - target)) if below else None
        schemas = {item["role"]: item for item in template["legs"]}
        result = [leg(schemas["long_put"], long_put), leg(schemas["short_put"], short)]
    else:
        result = [
            leg(schema, _at_offset(chains[schema["expiry_group"]]["rows"], schema["right"], schema["offset"], spot))
            for schema in template["legs"]
        ]
    if any(item is None for item in result):
        return []
    # One contract per leg: an offset that collapses two legs onto the same
    # strike and right is not the structure the template describes.
    if len({(item["right"], item["strike"], item["expiration"]) for item in result}) != len(result):
        return []
    if any(not _eligible(item, parameters) for item in result):
        return []
    return result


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
        "exit_baseline": (snapshot.source_snapshot or {}).get("exit_baseline"),
        "atr14": str(snapshot.atr_value),
    }
    return {
        "status": "READY" if ready else "WAITING_FOR_OPTION_QUOTES",
        "reason": (
            f"RPS {snapshot.entry_score} selected {snapshot.selected_strategy}"
            if ready else "Selected option contracts are waiting for fresh executable broker quotes"
        ),
        "selected_strategy": snapshot.selected_strategy,
        "entry_score": str(snapshot.entry_score),
        "selection_snapshot_id": snapshot.pk,
        "legs": legs,
        "exit_baseline": state_data["exit_baseline"],
        "atr14": state_data["atr14"],
        "band_id": snapshot.band_id,
        "state_data": state_data,
    }


def _ensure_option_leases(instance, legs):
    from apps.instruments.models import Instrument

    instrument_ids = {int(leg["instrument_id"]) for leg in legs}
    instruments = {item.pk: item for item in Instrument.objects.filter(pk__in=instrument_ids)}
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
        raise ValueError(f"Gateway option chain has no exact {expiration} strike {strike}")
    return sorted(matches, key=lambda row: (row["exchange"] != "SMART", row["trading_class"]))[0]


def _gateway_chain_client(instance, *, gateway):
    """The gateway session's option client. KITE and IBKR take the same path: chain, qualification and quotes all
    come from the portfolio's gateway session (FinFlock Broker or IB Gateway)."""
    # The session's own broker names the provider (a Zerodha session is KITE, an IB Gateway session IBKR), so a
    # mixed deployment labels and tick-checks each portfolio by the gateway it actually reads.
    session = instance.portfolio.gateway_session
    provider = session_provider(session)
    client = IBKROptionChainClient(session, gateway=gateway)
    client.provider = provider
    return client, provider


def _chain_client(instance, *, dhan_client, gateway):
    if dhan_client is not None or option_chain_provider() == "DHAN":
        return (dhan_client or DhanOptionChainClient()), "DHAN"
    if uses_gateway_option_chain():
        return _gateway_chain_client(instance, gateway=gateway)
    raise ValueError("OPTION_CHAIN_PROVIDER must be IBKR, KITE or DHAN")


def _feature_history(instrument, observed_at, provider=None):
    """The daily feature frame, from the remote feature source when configured.

    The source reads its `feature_candles` from the remote database at a fixed
    granularity regardless of the replay timeframe, so the RPS score does not
    move when the execution timeframe does. Without a remote source this falls
    back to the daily bars the strategy's own subscription persisted, which
    only exist when the strategy itself runs daily.
    """
    if not remote_features_enabled():
        return rps_engine.daily_features(_daily_history(instrument, observed_at, provider))
    candles = RemoteFeatureProvider().underlying_candles(
        remote_symbol(instrument),
        sessions=int(settings.REMOTE_FEATURE_SESSIONS),
        before=observed_at,
    )
    if not candles:
        raise RemoteFeatureUnavailable(
            f"Remote feature source returned no candles for {remote_symbol(instrument)}"
        )
    return rps_engine.daily_features(candles)


def _chain_features(instrument, event_date):
    """The prior session's precomputed chain features, T-1 aligned like every
    other daily factor. None when no remote source is configured."""
    if not remote_features_enabled():
        return None
    return RemoteFeatureProvider().chain_features(
        remote_symbol(instrument), before=decision_day(event_date),
    )


def _observation(instance, bar, event_date, *, spot, chain_rows, observed_at):
    return _observation_with_features(
        instance, event_date, spot=spot, chain_rows=chain_rows, observed_at=observed_at,
    )[0]


def _observation_with_features(instance, event_date, *, spot, chain_rows, observed_at):
    features = _feature_history(
        instance.instrument, observed_at, session_provider(getattr(instance.portfolio, "gateway_session", None)),
    )
    band = session_band.live_band(instance, event_date, features, spot=spot, chain_rows=chain_rows)
    observation = rps_engine.build_observation(
        features=features, session_date=event_date, spot=float(spot),
        chain_rows=chain_rows, parameters=instance.parameters,
        chain_features=_chain_features(instance.instrument, event_date), band=band,
    )
    return observation, features


def prepare_exit_context(instance, bar, *, gateway=None):
    """Evaluate the exit policy for an open structure.

    Intraday strategies use the analyst's exit gate (``finflock_options``):
    session guards, data quality, expiry-day time exit, hard stop, favourable
    exits. Daily strategies, or ``exit_gate_enabled = false``, keep the
    previous soft-exit policy below, returning the controller's decision with a
    refreshed baseline, or a status explaining why it could not be evaluated --
    in which case the position is held.
    """
    if gate_runtime.exit_gate_enabled(instance.parameters, instance.timeframe):
        return _exit_gate_context(instance, bar, gateway=gateway)
    state_data = instance.state_data or {}
    legs = list(state_data.get("legs") or [])
    positions = {
        item.instrument_id: item
        for item in StrategyAttributedPosition.objects.filter(
            strategy_instance=instance, portfolio=instance.portfolio,
        ).exclude(quantity=0)
    }
    controller = DynamicExitController(instance.parameters)
    baseline = state_data.get("exit_baseline")
    if not controller.enabled or not legs or not baseline:
        return {"status": "LOCKED_POSITION", "reason": "Open option structure remains locked"}
    if not uses_gateway_option_chain():
        return {"status": "LOCKED_POSITION", "reason": "The soft-exit policy requires a gateway (IBKR or KITE) chain provider"}
    if {int(leg["instrument_id"]) for leg in legs} != set(positions):
        return {"status": "LOCKED_POSITION", "reason": "Held option legs do not match the recorded structure"}

    client, _ = _gateway_chain_client(instance, gateway=gateway)
    try:
        # One gateway request for the underlying and the held legs (was two).
        spot, quotes, legs_error = client.underlying_and_leg_quotes(
            instance.instrument, [{"conid": leg["conid"]} for leg in legs],
        )
    except (IBKROptionDataUnavailable, GatewayError) as exc:
        # A quote outage must not fail the evaluation and put a strategy that is
        # holding a position into a retry loop. The soft exits only ever bank
        # profit, so not being able to evaluate them is a reason to hold.
        return {"status": "LOCKED_POSITION", "reason": f"Soft-exit quotes unavailable: {exc}"}
    if legs_error:
        return {"status": "LOCKED_POSITION", "reason": f"Soft-exit quotes unavailable: {legs_error}"}
    if spot is None or not all(str(leg["conid"]) in quotes for leg in legs):
        return {"status": "LOCKED_POSITION", "reason": "Fresh executable quotes for every held leg are required"}

    observed_at = parse_datetime(str(bar.get("window_end"))) or timezone.now()
    observation = _observation(
        instance, bar, observed_at.date(), spot=spot, chain_rows=[], observed_at=observed_at,
    ) or {}
    decision = controller.evaluate(
        positions=[
            {
                "instrument_id": int(leg["instrument_id"]), "right": leg["right"],
                "strike": leg["strike"], "multiplier": leg["multiplier"],
                "quantity": positions[int(leg["instrument_id"])].quantity,
                "average_cost": positions[int(leg["instrument_id"])].average_cost,
            }
            for leg in legs
        ],
        quotes={int(leg["instrument_id"]): quotes[str(leg["conid"])] for leg in legs},
        baseline=baseline, observation=observation, spot=spot,
        session_date=observed_at.date(),
        expiry=date.fromisoformat(state_data["expiration"]),
    )
    if decision is None:
        return {"status": "LOCKED_POSITION", "reason": "The soft-exit policy could not be evaluated"}
    return {
        "status": "SOFT_EXIT" if decision["decision"] == "SOFT_EXIT" else "HOLDING",
        "reason": "; ".join(decision["explanations"]) or "No soft-exit trigger fired",
        "exit_decision": decision,
        "exit_baseline": decision["baseline"],
        "live_view": _live_hold_view(instance, bar, legs, quotes, spot, observation=observation),
        "state_data": {"exit_baseline": decision["baseline"], "exit_evaluation": decision["metrics"]},
    }


def _lot_units(legs, held):
    """Units per lot in the gate's terms: exchange lot size x contract multiplier."""
    for leg in legs:
        if leg.get("lot_size"):
            return int(D(str(leg["lot_size"])) * D(str(leg.get("multiplier") or 1)))
    for item in held.values():
        return int(D(item.instrument.lot_size or 1) * D(str(item.instrument.multiplier or 1)))
    return 1


def _entry_atr(instance, state_data):
    if state_data.get("atr14") not in (None, ""):
        return state_data["atr14"]
    snapshot = OptionSelectionSnapshot.objects.filter(
        pk=state_data.get("selection_snapshot_id"), strategy_instance=instance,
    ).only("atr_value").first() if state_data.get("selection_snapshot_id") else None
    return snapshot.atr_value if snapshot else None


def _record_exit_alert(instance, bar_end, payload):
    """Persist a gate alert (stale data, stop, emergency) as an audit event.

    Alerting must never be able to break an exit, so failures are swallowed.
    """
    try:
        from apps.audit.models import AuditEvent

        AuditEvent.objects.get_or_create(
            idempotency_key=f"exit-gate-alert:{instance.pk}:{bar_end.isoformat()}:{payload['reason']}",
            defaults={
                "event_type": "OPTION_EXIT_GATE_ALERT", "actor": "system:exit-gate",
                "aggregate_type": "StrategyInstance", "aggregate_id": str(instance.pk),
                "data": {"instance_name": instance.name, "bar_end": bar_end.isoformat(),
                         "action": payload["action"], "reason": payload["reason"],
                         "detail": payload["detail"]},
            },
        )
    except Exception:  # noqa: BLE001 -- an alert is advisory
        pass


def _float_or_none(value):
    try:
        return None if value is None else float(value)
    except (TypeError, ValueError):
        return None


def _live_hold_view(instance, bar, legs, quotes, spot, observation=None):
    """How the open trade looks on this bar, for the decision ledger only.

    Nothing here is read by any decision: the exit gate and the soft-exit policy have already decided. It uses data the
    hold check fetched anyway (spot, the held legs' quotes) plus the daily feature history, so it adds no IBKR request.
    RPS "now" is measured without the open-interest factor (that needs the full chain, which a hold does not fetch);
    the RPS model drops an unmeasured factor and renormalises, as it does for any missing input. Never raises.
    """
    view = {"basis": "LIVE"}
    try:
        if observation is None:
            observed_at = parse_datetime(str(bar.get("window_end"))) or timezone.now()
            observation = _observation(
                instance, bar, observed_at.date(), spot=spot, chain_rows=[], observed_at=observed_at,
            ) or {}
        view.update({
            "rps": _float_or_none(observation.get("rps_base")),
            "rps_note": "open-interest factor not measured while holding",
            "atr_support": _float_or_none(observation.get("atr_support")),
            "atr_resistance": _float_or_none(observation.get("atr_resistance")),
            "band_id": observation.get("band_id"),
        })
    except Exception as exc:  # noqa: BLE001 -- display only; the hold decision is already made
        view["rps_unavailable"] = str(exc)[:200]
    # The band the trade was opened in; `band_id` above is today's, so a row can show both.
    view["entry_band_id"] = (instance.state_data or {}).get("entry_band_id")
    try:
        shorts = [leg for leg in legs if str(leg.get("side") or "").upper() == "SELL"]
        now = [_float_or_none((quotes.get(str(leg.get("conid"))) or {}).get("iv")) for leg in shorts]
        entry = [_float_or_none(leg.get("iv")) for leg in shorts]
        now, entry = [x for x in now if x], [x for x in entry if x]
        view["short_iv_now"] = round(sum(now) / len(now), 6) if now else None
        view["short_iv_entry"] = round(sum(entry) / len(entry), 6) if entry else None
    except Exception as exc:  # noqa: BLE001
        view["iv_unavailable"] = str(exc)[:200]
    return view


def _missing_leg_detail(instance, legs, held, bar_end):
    """Why an open structure must be closed because a leg never filled, or None.

    None while the entry still has work in progress (a healthy entry fills leg by leg) and outside the session (no
    order could fill). The last order on each wrong leg is named, so the ledger says what went wrong.
    """
    from apps.oms.models import OrderIntent

    wrong = []
    for leg in legs:
        item = held.get(int(leg["instrument_id"]))
        wanted = leg.get("target_quantity")
        if item is None or (wanted not in (None, "") and D(item.quantity) != D(str(wanted))):
            wrong.append(leg)
    if not wrong:
        return None
    local = bar_end.astimezone(ZoneInfo("Asia/Kolkata"))
    if not gate_runtime.nse_calendar().in_session(bar_end) or (local.hour, local.minute) >= (15, 30):
        return None
    if _entry_in_progress(instance, legs):
        return None
    names = []
    for leg in wrong:
        intent = OrderIntent.objects.filter(
            attributions__strategy_instance=instance, instrument_id=int(leg["instrument_id"]),
        ).select_related("order").order_by("-created_at", "-pk").first()
        order = getattr(intent, "order", None) if intent else None
        why = (order.status if order else intent.operation_error or intent.operation_status) if intent else "no order"
        names.append(f"{leg.get('role') or leg.get('side')} {leg.get('strike')} {leg.get('right')} ({why})"[:200])
    return "leg not filled: " + ", ".join(names)


def _exit_gate_context(instance, bar, *, gateway=None):
    """One bar of the analyst's exit gate for an open intraday structure."""
    from apps.market_data.ibkr_options import DELAYED_TICK_TYPE, expected_tick_type

    parameters = instance.parameters
    state_data = instance.state_data or {}
    legs = list(state_data.get("legs") or [])
    held = {
        item.instrument_id: item
        for item in StrategyAttributedPosition.objects.filter(
            strategy_instance=instance, portfolio=instance.portfolio,
        ).exclude(quantity=0).select_related("instrument__option_contract")
    }
    bar_end = parse_datetime(str(bar.get("window_end"))) or timezone.now()
    expiries = [
        item.instrument.option_contract.expiration for item in held.values()
        if hasattr(item.instrument, "option_contract")
    ]
    expiry = min(expiries) if expiries else (
        date.fromisoformat(state_data["expiration"]) if state_data.get("expiration") else None
    )
    opened = str(state_data.get("opened_at") or bar_end.date().isoformat())
    position = gate_runtime.build_position(
        state_legs=legs,
        held={instrument_id: (item.quantity, item.average_cost) for instrument_id, item in held.items()},
        expiry=expiry, opened_at=datetime.combine(date.fromisoformat(opened[:10]), datetime.min.time()),
        structure_key=state_data.get("selected_strategy"), position_id=instance.pk,
    ) if expiry and set(held) == {int(leg["instrument_id"]) for leg in legs} else None

    quotes, spot, quote_error = {}, None, None
    if position is not None and uses_gateway_option_chain():
        client, _ = _gateway_chain_client(instance, gateway=gateway)
        try:
            # One gateway request for the underlying and the held legs (was two).
            spot, quotes, legs_error = client.underlying_and_leg_quotes(
                instance.instrument, [{"conid": leg["conid"]} for leg in legs],
            )
            if legs_error:
                quotes, quote_error = {}, legs_error
        except (IBKROptionDataUnavailable, GatewayError) as exc:
            # The gate treats missing quotes as stale: it defers, alerts, and
            # still takes the time exit and the emergency exit.
            quote_error = str(exc)
    elif position is not None:
        quote_error = "The exit gate reads leg quotes from a gateway (IBKR or KITE) chain provider"
    recent = ((state_data.get("exit_gate_state") or {}).get("after") or {}).get("recent_spots") or []
    if spot is None:
        spot = bar.get("close") or (recent[-1][1] if recent else None)

    if position is None or spot is None:
        due = bool(expiry) and gate_runtime.fallback_time_exit_due(
            bar_end=bar_end, expiry=expiry, parameters=parameters,
        )
        why = ("the held legs do not match the recorded credit structure"
               if position is None else "no spot price is available")
        # A half-built structure has no stop and no giveback exit, so it is closed instead of held to expiry.
        missing = None if due or position is not None else _missing_leg_detail(instance, legs, held, bar_end)
        payload = {
            "action": "EXIT" if due or missing else "HOLD",
            "reason": "EXPIRY_DAY_TIME_EXIT" if due else LEG_MISSING if missing else "EXIT_GATE_UNAVAILABLE",
            "detail": missing or f"exit gate unavailable: {why}" + ("; expiry-day time exit" if due else ""),
            "alert": True, "metrics": {}, "orders": [], "abandoned_legs": [],
            "profile": gate_runtime.exit_profile(parameters, instance.definition.key),
            "stop_cost_to_close": None,
        }
        payload["ledger_text"] = f"{payload['reason']}: {payload['detail']}"
        _record_exit_alert(instance, bar_end, payload)
        return {"status": "EXIT_GATE_EXIT" if due or missing else "LOCKED_POSITION",
                "reason": payload["ledger_text"], "exit_gate": payload}

    session = instance.portfolio.gateway_session
    delayed = expected_tick_type(session, session_provider(session)) == DELAYED_TICK_TYPE
    profile, config = gate_runtime.exit_config(
        parameters, instance.definition.key, lot_units=_lot_units(legs, held),
        delayed_quotes=delayed, delayed_max_age=settings.OPTION_QUOTE_DELAYED_MAX_AGE_SECONDS,
    )
    gate = ExitGate(config, gate_runtime.nse_calendar())
    snapshot = gate_runtime.build_snapshot(
        bar_end=bar_end, spot=spot,
        quotes={str(leg["conid"]): quotes[str(leg["conid"])] for leg in legs if str(leg["conid"]) in quotes},
        atr14=_entry_atr(instance, state_data),
    )
    # The band-break exit reads the band the trade was opened in, by id, and the bar's own close (not the quote spot).
    entry_band = session_band.entry_band_context(
        instance.instrument, state_data.get("entry_band_id"), session_band.band_k(parameters),
    ) if gate_runtime.boolean(parameters.get("band_exit_enabled", False)) else None
    # Read before the decision (it was read just after it): the iron guard sizes its guard on today's ATR14, which is in
    # today's session band id. The view itself is display only and never raises.
    live_view = _live_hold_view(instance, bar, legs, quotes, spot)
    decision, saved = gate_runtime.evaluate_exit_with_band(
        gate, position, snapshot, state_data.get("exit_gate_state"), entry_band=entry_band,
        bar_close=bar.get("close"), bar_end=bar_end, parameters=parameters, timeframe=instance.timeframe,
        atr_today=gate_runtime.atr_from_band_id(live_view.get("band_id"), bar_end.astimezone(ZoneInfo("Asia/Kolkata")).date()),
    )
    payload = gate_runtime.decision_payload(decision, profile=profile, stop_level=gate.stop_cost_to_close(position))
    if quote_error:
        payload["quote_error"] = quote_error
    if decision.alert:
        _record_exit_alert(instance, bar_end, payload)
    payload["band_id"], payload["entry_band_id"] = live_view.get("band_id"), live_view.get("entry_band_id")
    return {
        "status": "EXIT_GATE_EXIT" if decision.is_exit else "HOLDING",
        "reason": decision.ledger_text(),
        "exit_gate": payload,
        "live_view": live_view,
        "state_data": {"exit_gate_state": saved, "exit_evaluation": payload["metrics"]},
    }


def _entry_window_open(parameters, event_stamp, *, intraday=True):
    """The source's entry-window gate (`trading/rps.py`).

    A decision is refused until the session has been open for
    `rps_entry_delay_minutes`. The source compares in exchange-local time --
    it localises its session index to Asia/Kolkata -- and nothing in this
    runtime records IBKR's `timeZoneId`, so the zone is a parameter defaulting
    to the source's own.

    The delay only applies to intraday bars. A daily bar is decided after the
    session it covers, but its `window_end` is the UTC-midnight bucket edge
    (05:30 IST the next day), which is before the open and would always be
    refused; so a daily bar always passes.
    """
    if not intraday:
        return True
    raw = str(parameters.get("rps_market_open_time", "09:15") or "09:15")
    hour, _, minute = raw.partition(":")
    zone = ZoneInfo(str(parameters.get("rps_market_timezone", "Asia/Kolkata") or "Asia/Kolkata"))
    local = event_stamp.astimezone(zone)
    opens = local.replace(hour=int(hour), minute=int(minute), second=0, microsecond=0)
    delay = timedelta(minutes=int(parameters.get("rps_entry_delay_minutes", 0) or 0))
    return local >= opens + delay


def _entry_cutoff_passed(parameters, event_stamp, *, intraday):
    """No new intraday NSE entry after 15:15: hedges fill before shorts and another strategy's orders may go first,
    so a later entry can meet the close with a leg missing (15 Dec 2026, iron butterfly). Daily bars are exempt."""
    zone = str(parameters.get("rps_market_timezone", "Asia/Kolkata") or "Asia/Kolkata")
    if not intraday or zone != "Asia/Kolkata":
        return False
    local = event_stamp.astimezone(ZoneInfo(zone))
    return (local.hour, local.minute) > LAST_ENTRY_BAR


def _entry_in_progress(instance, legs):
    """Whether the locked entry still has work in the OMS or at the broker.

    The selection is locked while its legs are being entered, so a bar that
    arrives mid-entry targets the same contracts. Once every leg's order is
    terminal, and every unsent intent belongs to a finished rebalance, the entry
    is over. A strategy that is still flat then (a leg was rejected, or a
    partial structure was unwound) must select again from the current chain;
    reusing the old snapshot would re-enter on its stale spot, quotes and scores.
    """
    from django.db.models import Q

    from apps.oms.models import OrderIntent
    from apps.rebalancing.coordinator import ACTIVE_ORDER_STATUSES, ACTIVE_REBALANCE_STATUSES
    from apps.rebalancing.services import TERMINAL_INTENT_STATUSES

    unsent = Q(order__isnull=True) & (
        Q(rebalance__isnull=True) | Q(rebalance__status__in=ACTIVE_REBALANCE_STATUSES)
    ) & ~Q(operation_status__in={*TERMINAL_INTENT_STATUSES, "COMPLETED", "USER_CANCELLED", "BROKER_REJECTED"})
    return OrderIntent.objects.filter(
        attributions__strategy_instance=instance,
        instrument_id__in={int(leg["instrument_id"]) for leg in legs},
    ).filter(Q(order__status__in=ACTIVE_ORDER_STATUSES) | unsent).exists()


def _expiry_already_entered(instance, expiries):
    """The plugin's one-entry-per-expiry refusal, applied before the chain fetch.

    `OptionStrategyPlugin.evaluate` refuses a READY selection whose leg
    expiries intersect `entered_expiries` (when `one_entry_per_expiry`, default
    true). The expiries are known before any quote is requested, so the same
    refusal can be made without fetching a chain that would be thrown away. A
    strategy that has traded its expiry and closed used to fetch a full chain
    on every bar for the rest of the expiry. Same decision (NO_ACTION, FLAT,
    same reason); only the wasted IBKR request is gone.
    """
    raw = (instance.parameters or {}).get("one_entry_per_expiry", True)
    enabled = raw if isinstance(raw, bool) else str(raw).strip().lower() in {"1", "true", "yes", "on"}
    if not enabled:
        return None
    entered = {str(item) for item in ((instance.state_data or {}).get("entered_expiries") or [])}
    if entered & {expiry.isoformat() for expiry in expiries}:
        return {"status": "EXPIRY_ALREADY_ENTERED", "reason": "The strategy already entered this contract expiry"}
    return None


def prepare_option_context(instance, version, bar, indicators, *, dhan_client=None, gateway=None):
    """Prepare an auditable, executable option selection for one final bar."""
    held_ids = list(StrategyAttributedPosition.objects.filter(
        strategy_instance=instance, portfolio=instance.portfolio,
    ).exclude(quantity=0).values_list("instrument_id", flat=True))
    if held_ids:
        _ensure_option_leases(instance, [{"instrument_id": instrument_id} for instrument_id in held_ids])
        return prepare_exit_context(instance, bar, gateway=gateway)

    locked_snapshot_id = (instance.state_data or {}).get("selection_snapshot_id")
    locked_legs = (instance.state_data or {}).get("legs")
    if locked_legs and locked_snapshot_id and _entry_in_progress(instance, locked_legs):
        locked = OptionSelectionSnapshot.objects.filter(
            pk=locked_snapshot_id, strategy_instance=instance,
        ).first()
        if locked:
            _ensure_option_leases(instance, locked.selected_legs)
            return _context_from_snapshot(instance, locked)

    market_bar_id = str(bar.get("bar_id") or bar.get("event_id"))
    market_bar_version = int(bar.get("version", 1))
    existing = OptionSelectionSnapshot.objects.filter(
        strategy_instance=instance, strategy_version=version,
        market_bar_id=market_bar_id, market_bar_version=market_bar_version,
    ).first()
    if existing:
        _ensure_option_leases(instance, existing.selected_legs)
        return _context_from_snapshot(instance, existing)

    parameters = instance.parameters
    event_stamp = parse_datetime(str(bar.get("window_end"))) or timezone.now()
    event_date = event_stamp.date()
    # Refused before the chain is fetched, as in the source, so an intraday
    # timeframe does not spend an IBKR chain request on every bar that precedes
    # the window.
    intraday = gate_runtime.is_intraday(instance.timeframe)
    if not _entry_window_open(parameters, event_stamp, intraday=intraday):
        return {"status": "ENTRY_WINDOW_CLOSED", "reason": "RPS entry window has not opened"}
    if _entry_cutoff_passed(parameters, event_stamp, intraday=intraday):
        return {"status": "ENTRY_CUTOFF", "reason": "No new entries after 15:15 IST, too close to the market close"}
    # The re-entry guard (1-minute strategies under AUTO): a wait after an exit and a cap on entries per session.
    if reentry_guard.applies(parameters, instance.timeframe):
        refused = reentry_guard.check(instance.state_data, event_stamp,
                                      reentry_guard.GuardConfig.from_parameters(parameters))
        if refused:
            return refused
    client, provider = _chain_client(instance, dhan_client=dhan_client, gateway=gateway)
    expiries = [
        expiry for expiry in client.expiries(instance.instrument, parameters)
        if int(parameters["entry_min_dte"]) <= (expiry - event_date).days <= int(parameters["entry_max_dte"])
    ]
    if not expiries:
        return {"status": "NO_EXPIRY", "reason": f"No {provider} expiry is inside the configured entry DTE window"}
    if instance.definition.key == "CALENDAR_CALL":
        near_candidates = [expiry for expiry in expiries if 1 <= (expiry - event_date).days <= 24]
        far_candidates = [expiry for expiry in expiries if 25 <= (expiry - event_date).days <= 90]
        if not near_candidates or not far_candidates:
            return {"status": "NO_EXPIRY", "reason": "Calendar call requires a 1-24 DTE near expiry and a 25-90 DTE far expiry"}
        near_expiry, far_expiry = near_candidates[0], far_candidates[0]
    else:
        near_expiry = far_expiry = expiries[0]
    already = _expiry_already_entered(instance, {near_expiry, far_expiry})
    if already:
        return already
    main_chain = client.chain(instance.instrument, parameters, near_expiry)
    chains = {"main": main_chain, "near": main_chain}
    chains["far"] = client.chain(instance.instrument, parameters, far_expiry) if far_expiry != near_expiry else main_chain

    spot = main_chain["spot"]
    observation = _observation(
        instance, bar, event_date, spot=spot,
        chain_rows=main_chain["rows"], observed_at=main_chain["observed_at"],
    )
    if observation is None or observation["rps_base"] is None:
        return {"status": "MISSING_BOUNDARY", "reason": "RPS is unavailable from causal daily inputs"}
    score = D(str(observation["rps_base"]))
    threshold = D(str(parameters["rps_threshold"]))
    # Carried on every refusal from here on, so the operator sees the score and
    # the floor it was measured against whichever later gate refused.
    measured = {
        "entry_score": str(score), "entry_threshold": str(threshold), "rps_observation": observation,
        "band_id": observation.get("band_id"),
    }
    if score < threshold:
        return {
            "status": "ENTRY_GATE_CLOSED",
            "reason": f"RPS {score.quantize(D('0.01'))} below {threshold}",
            **measured,
            "state_data": {"rps_observation": observation},
        }

    candidate_keys = AUTO_CANDIDATES if instance.definition.key == AUTO_OPTION_STRATEGY_KEY else (instance.definition.key,)
    legs_by_candidate = {}
    # Entry quality rules (1-minute strategies under AUTO): band strikes and a wider wing for a condor, then the cost,
    # TQS and persistence checks below. With the rules off `strike_parameters` is `parameters` itself.
    quality_on = entry_quality.applies(parameters, instance.timeframe)
    quality = entry_quality.Config.from_parameters(parameters) if quality_on else None
    strike_parameters = entry_quality.strike_parameters(parameters, instance.timeframe, quality)
    # The session band places the condor strikes only with `band_strike_mode = "BAND"`; otherwise the call is as before.
    strike_kwargs = {}
    if band_strikes.band_strikes_on(strike_parameters):
        strike_kwargs = {
            "band": session_band.entry_band_context(
                instance.instrument, observation.get("band_id"), session_band.band_k(parameters)),
            "decided_at": event_stamp,
        }
    for key in candidate_keys:
        legs = select_template_legs(key, chains, strike_parameters, spot=spot, **strike_kwargs)
        if legs:
            legs_by_candidate[key] = legs
    if not legs_by_candidate:
        return {
            "status": "NO_LIQUID_STRUCTURE",
            "reason": "No option template passed OI, volume, and price requirements",
            **measured,
        }

    if provider not in GATEWAY_OPTION_CHAIN_PROVIDERS:
        return {
            "status": "UNSUPPORTED_PROVIDER",
            "reason": (
                "The approved entry, selection and exit engines require measured gateway (IBKR or KITE) "
                "IV, bid/ask and Greeks"
            ),
            **measured,
        }
    chain_rows = {near_expiry: main_chain["rows"]}
    if far_expiry != near_expiry:
        chain_rows[far_expiry] = chains["far"]["rows"]
    # The band entry gate: only read when one of its switches is on. The cool-down book is kept in the strategy's state.
    gate_kwargs, cooldown = {}, None
    if band_gate.gate_active(parameters):
        cooldown = band_gate.cooldown_from_state(instance.state_data)
        gate_kwargs = {
            "band": session_band.stored_band(instance.instrument, event_date, session_band.band_k(parameters),
                                             observation.get("band_id")),
            "cooldown": cooldown,
        }
    candidates, selection_evidence = rank_candidates(
        instance, legs_by_candidate, spot=spot, observation=observation, chains=chain_rows,
        observed_at=main_chain["observed_at"], expiration=near_expiry, **gate_kwargs,
    )
    gate_state = {} if cooldown is None else {band_gate.STATE_KEY: band_gate.cooldown_to_state(cooldown)}
    if not candidates:
        return {
            "status": "NO_ELIGIBLE_STRUCTURE", "reason": selection_evidence["reason"],
            **measured,
            "selection_evidence": selection_evidence,
            "state_data": {"selection_evidence": selection_evidence, "rps_observation": observation},
            **gate_state,
        }

    if quality_on:
        candidates, refused = entry_quality.screen(candidates, legs_by_candidate, parameters.get("lots", 1), quality)
        if not candidates:
            return {**entry_quality.refused_context(refused), **measured, "selection_evidence": selection_evidence,
                    **gate_state}
        streak, long_enough = entry_quality.streak(instance.state_data, event_stamp, quality, instance.timeframe)
        if not long_enough:
            return {
                "status": entry_quality.PERSIST,
                "reason": f"Every entry check passed on {streak['count']} of {quality.persist_bars} bars in a row",
                **measured, "state_data": {entry_quality.STATE_KEY: streak}, **gate_state,
            }

    ibkr = getattr(client, "definitions", None) or option_chain(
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
                leg.get("chain_definition") or _chain_for_expiry(ibkr, leg["expiration"], leg["strike"])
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
            "reason": f"No selected structure has exact matching strikes and expiries in the {provider} chain",
            **measured,
            "selection_evidence": selection_evidence,
            "candidate_rankings": selection_evidence["rankings"],
            **gate_state,
        }
    context = _lock_selection(
        instance, version, market_bar_id=market_bar_id, market_bar_version=market_bar_version,
        provider=provider, observed_at=main_chain["observed_at"], observation=observation,
        score=score, threshold=threshold, spot=spot, selected_key=selected_key, selected=selected,
        selected_definitions=selected_definitions, expiration=near_expiry,
        selection_evidence=selection_evidence, gateway=gateway,
        decision_order=[
            "RPS_FLOOR", "APPROVED_RANGE_IV_BREACH_ENTRY", "BOUNDED_LOSS_POP_EV",
            "APPROVED_ROUTING", "HARD_GATES", "TQS_14_FACTOR", "RISK_ADJUSTED_RETURN",
        ],
    )
    context.update(gate_state)
    return context


def _lock_selection(instance, version, *, market_bar_id, market_bar_version, provider, observed_at,
                    observation, score, threshold, spot, selected_key, selected, selected_definitions,
                    expiration, selection_evidence, gateway, decision_order):
    """Qualify the chosen legs with the gateway (IBKR or KITE) and lock them in a selection snapshot."""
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
            "lot_size": str(instrument.lot_size),
            "selection_provider": provider,
            "oi": leg["oi"], "volume": leg["volume"], "selection_price": str(leg["price"]),
        })

    baseline = entry_baseline(selected, observation=observation, spot=float(spot))
    snapshot = OptionSelectionSnapshot.objects.create(
        strategy_instance=instance, strategy_version=version,
        market_bar_id=market_bar_id, market_bar_version=market_bar_version,
        observed_at=observed_at, provider=provider, model_version=MODEL_VERSION,
        atr_reference=D(str(observation["spot"])),
        atr_value=D(str(observation["atr14_daily"])),
        atr_support=D(str(observation["atr_support"])),
        atr_resistance=D(str(observation["atr_resistance"])),
        band_id=observation.get("band_id"),
        oi_support=None if observation["oi_support"] is None else D(str(observation["oi_support"])),
        oi_resistance=None if observation["oi_resistance"] is None else D(str(observation["oi_resistance"])),
        spot=spot, entry_score=score, selected_strategy=selected_key,
        expiration=expiration, candidate_rankings=selection_evidence["rankings"],
        selected_legs=qualified_legs,
        source_snapshot={
            "observed_at": observed_at.isoformat(),
            "rps_observation": observation,
            "selection_evidence": selection_evidence,
            "exit_baseline": baseline,
            "gateway_mode": instance.portfolio.gateway_session.mode,
            "oi_top_k": rps_engine.OI_TOP_K,
            "atr_multiplier": str(rps_engine.ATR_MULTIPLIER),
            "entry_threshold": str(threshold),
            "entry_score_weights": rps_engine.WEIGHTS,
            "decision_order": decision_order,
        },
    )
    _ensure_option_leases(instance, qualified_legs)
    return _context_from_snapshot(instance, snapshot)
