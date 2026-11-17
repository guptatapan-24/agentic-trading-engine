"""Read-only adapters from the engine into the pipeline's plain inputs.

Everything the board shows comes from the engine's own sources, through the engine's own helpers:
  instances / state / positions  strategies.StrategyInstance, StrategyAttributedPosition, StrategyRun,
                                 option_execution._entry_in_progress (pending-order lock)
  daily features, RPS, ATR, band option_execution._feature_history -> rps.build_observation (remote feature DB
                                 when configured, else IBKR daily bars) - the same frame the engine scores
  option chain (bid/ask/IV/delta) option_execution._chain_client (the engine's provider), snapshot requests only;
                                 no streaming leases are acquired
  IV score                       entry_signal.DecisionEntrySignal on the front expiry
  session OHLC                   market_streams.MarketBar intraday bars of the underlying (latest version)
  events / holidays              intelligence ContextItem (EVENT / HOLIDAY), plus STRATEGY_SELECTION_EXTRA_HOLIDAYS
  loss exits                     intelligence TradeEpisode (closed, net P&L < 0)
  NLV                            portfolio.account.net_liquidation
Nothing here writes to any engine table. Unavailable sources are recorded in `errors` and surface as
UNAVAILABLE checks on the board; nothing is filled in.
"""
from __future__ import annotations

import logging
from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo

from django.conf import settings
from django.utils import timezone

from .freshness import build_trading_days
from .inputs import ChainQuote, EventItem, InstanceView, MarketInputs, OpenPosition

logger = logging.getLogger(__name__)

STRUCTURES_BY_DEFINITION = {
    "RPS_OPTIONS_AUTO_SELECTOR": [("PUT_CREDIT_SPREAD", "PUT_CREDIT_SPREAD"), ("CALL_CREDIT_SPREAD", "CALL_CREDIT_SPREAD"),
                                  ("IRON_CONDOR", "IRON_CONDOR"), ("IRON_BUTTERFLY", "IRON_BUTTERFLY")],
    "IRON_CONDOR": [("IRON_CONDOR", "IRON_CONDOR")],
    "IRON_BUTTERFLY": [("IRON_BUTTERFLY", "IRON_BUTTERFLY")],
    "PUT_CREDIT_SPREAD": [("PUT_CREDIT_SPREAD", "PUT_CREDIT_SPREAD")],
    "CALL_CREDIT_SPREAD": [("CALL_CREDIT_SPREAD", "CALL_CREDIT_SPREAD")],
    "DELTA_PUT_CREDIT_SPREAD": [("PUT_CREDIT_SPREAD", "DELTA_PUT_CREDIT_SPREAD")],
}
STATE_MAP = {"FLAT": "FLAT", "ENTRY_PENDING": "PENDING_ENTRY", "LONG": "OPEN", "SHORT": "OPEN",
             "PARTIALLY_LONG": "OPEN", "PARTIALLY_SHORT": "OPEN", "EXIT_PENDING": "PENDING_EXIT",
             "FLATTEN_REQUESTED": "PENDING_EXIT"}


class _SkipOwnFetch(Exception):
    """Internal: the board's own IBKR fetch is skipped (chain source STRATEGIES)."""


def _f(value):
    try:
        return None if value is None else float(value)
    except (TypeError, ValueError):
        return None


def option_instances(portfolio_id):
    from apps.strategies.models import StrategyInstance

    return list(StrategyInstance.objects.filter(
        portfolio_id=portfolio_id, definition__key__in=list(STRUCTURES_BY_DEFINITION),
    ).select_related("definition", "instrument", "portfolio__account", "portfolio__gateway_session").order_by("id"))


def uncovered_instances(portfolio_id):
    """Option instances whose template the plan does not cover (shown on the board, not evaluated)."""
    from apps.strategies.models import StrategyInstance
    from apps.strategies.option_templates import OPTION_TEMPLATES

    keys = set(OPTION_TEMPLATES) - set(STRUCTURES_BY_DEFINITION)
    return list(StrategyInstance.objects.filter(portfolio_id=portfolio_id, definition__key__in=keys)
                .values("id", "name", "definition__key"))


def _profile(instance):
    from apps.strategies import risk_profiles

    params = instance.parameters or {}
    name = (instance.target_configuration or {}).get("risk_profile")
    thresholds = {"rps_entry_floor": _f(params.get("rps_threshold")),
                  "rps_iv_score_threshold": _f(params.get("rps_iv_score_threshold")),
                  "rps_tqs_threshold": _f(params.get("rps_tqs_threshold"))}
    if name:
        try:
            resolved = risk_profiles.resolve_profile(name, instance.definition.key)
            thresholds = {k: _f(resolved.get(k, thresholds[k])) for k in thresholds}
        except Exception:  # unknown profile name: fall back to the instance's resolved parameters
            logger.info("strategy_selection: profile %s not resolvable for instance %s", name, instance.pk)
    return (name or "CUSTOM"), thresholds


def instance_view(instance, now) -> InstanceView:
    from apps.strategies.models import StrategyAttributedPosition, StrategyRun
    from apps.strategies.option_execution import _entry_in_progress

    params = dict(instance.parameters or {})
    pairs = STRUCTURES_BY_DEFINITION[instance.definition.key]
    params["_template_keys"] = {structure: template for structure, template in pairs}
    state_data = instance.state_data or {}
    engine_state = instance.state
    state = STATE_MAP.get(engine_state, "NOT_EVALUABLE")
    held = StrategyAttributedPosition.objects.filter(strategy_instance=instance, portfolio=instance.portfolio) \
        .exclude(quantity=0).exists()
    legs = state_data.get("legs") or []
    pending_ref = None
    if held and state in ("FLAT", "NOT_EVALUABLE"):
        state = "OPEN"
    if legs and not held:
        try:
            if _entry_in_progress(instance, legs):
                state, pending_ref = "PENDING_ENTRY", f"selection {state_data.get('selection_snapshot_id')}"
        except Exception:
            logger.info("strategy_selection: pending check failed for instance %s", instance.pk, exc_info=True)
    positions = []
    if held:
        expiry = state_data.get("expiration")
        positions.append(OpenPosition(
            structure=state_data.get("selected_strategy") or instance.definition.key,
            expiry=date.fromisoformat(expiry) if expiry else None,
            short_strikes=[leg.get("strike") for leg in legs if leg.get("side") == "SELL"]))
    last_run = StrategyRun.objects.filter(strategy_instance=instance).order_by("-started_at").values_list("started_at", flat=True).first()
    profile, thresholds = _profile(instance)
    engine_path, engine_decision = _engine_decision(instance)
    return InstanceView(
        instance_id=instance.pk, name=instance.name, definition_key=instance.definition.key,
        structures=[structure for structure, _ in pairs], profile=profile, profile_thresholds=thresholds,
        engine_state=engine_state, state=state, execution_mode=instance.execution_mode, enabled=instance.enabled,
        lots=int(params.get("lots") or 1), parameters=params, pending_order_ref=pending_ref,
        monitoring_age_s=None if last_run is None else (now - last_run).total_seconds(),
        last_loss_exit_at=_last_loss_exit(instance.pk), open_positions=positions,
        engine_path=engine_path, engine_decision=engine_decision)


def _engine_decision(instance):
    """The engine's own latest entry decision for this instance, as it recorded it (state_data.last_entry_check).

    For intraday Auto / Iron Condor / put and call spreads the engine decides with the analyst's two-sided
    selector, which picks its own expiry and strikes; the board's per-candidate engine view does not model that
    path, so the recorded decision is the authoritative engine answer and is shown as such.
    """
    try:
        from apps.strategies.option_analytics import gate_runtime

        path = ("TWO_SIDED_SELECTOR" if gate_runtime.selector_enabled(
            instance.parameters or {}, instance.definition.key, instance.timeframe) else "RANKED_TEMPLATES")
    except Exception:
        path = "RANKED_TEMPLATES"
    check = (instance.state_data or {}).get("last_entry_check") or {}
    keep = ("status", "reason", "evaluated_at", "entry_score", "entry_threshold", "selection_evidence")
    return path, {k: check.get(k) for k in keep if check.get(k) is not None}


def _last_loss_exit(instance_id):
    try:
        from apps.intelligence.models import TradeEpisode

        return TradeEpisode.objects.filter(instance_id=instance_id, closed_at__isnull=False, net_pnl__lt=0) \
            .order_by("-closed_at").values_list("closed_at", flat=True).first()
    except Exception:
        return None


def _holidays(region="IN"):
    days = set()
    for raw in getattr(settings, "STRATEGY_SELECTION_EXTRA_HOLIDAYS", []) or []:
        try:
            days.add(date.fromisoformat(str(raw).strip()))
        except ValueError:
            continue
    try:
        from apps.intelligence.models import ContextItem

        for attrs, when in ContextItem.objects.filter(kind="HOLIDAY", region=region).values_list("attrs", "event_time"):
            raw = (attrs or {}).get("date") or (when.date().isoformat() if when else None)
            if raw:
                days.add(date.fromisoformat(raw[:10]))
    except Exception:
        logger.info("strategy_selection: holiday calendar unavailable", exc_info=True)
    return days


def _events(today, region="IN"):
    """Scheduled events from the intelligence calendar. None when no calendar has ever been loaded."""
    try:
        from apps.intelligence.models import ContextItem

        base = ContextItem.objects.filter(kind="EVENT", region__in=[region, "GLOBAL"])
        if not base.exists():
            return None, None
        rows = base.filter(event_time__date__gte=today - timedelta(days=1), event_time__date__lte=today + timedelta(days=30)) \
            .values("title", "event_time", "impact", "region")
        latest = base.order_by("-updated_at").values_list("updated_at", flat=True).first()
        zone = ZoneInfo("Asia/Kolkata")
        events = [EventItem(r["title"], r["event_time"].astimezone(zone).date(), r["impact"] or "", r["region"]) for r in rows]
        return events, latest.astimezone(zone).date() if latest else None
    except Exception:
        logger.info("strategy_selection: event calendar unavailable", exc_info=True)
        return None, None


def _session_ohlc(instrument, today_local, zone):
    from apps.market_streams.models import MarketBar

    start = datetime.combine(today_local, datetime.min.time(), tzinfo=zone)
    rows = MarketBar.objects.filter(instrument=instrument, window_end__gte=start, window_end__lt=start + timedelta(days=1)) \
        .exclude(interval="1d").order_by("window_end", "-version").values("bar_id", "open", "high", "low", "window_end")
    seen, bars = set(), []
    for row in rows:
        if row["bar_id"] in seen:
            continue
        seen.add(row["bar_id"])
        bars.append(row)
    if not bars:
        return None, None, None
    return _f(bars[0]["open"]), max(_f(b["high"]) for b in bars), min(_f(b["low"]) for b in bars)


def market_inputs(lead, cfg, now=None) -> MarketInputs:
    """Everything the pipeline needs for `lead.instrument`, from the engine's sources."""
    from apps.strategies import option_execution
    from apps.strategies.option_analytics import rps as rps_engine
    from apps.strategies.option_analytics.entry_signal import DecisionEntrySignal, atm_surface

    params = dict(lead.parameters or {})
    zone = ZoneInfo(str(params.get("rps_market_timezone") or "Asia/Kolkata"))
    now = now or timezone.now()
    as_of = now.astimezone(zone)
    today = as_of.date()
    session = lead.portfolio.gateway_session
    m = MarketInputs(underlying=lead.instrument.symbol, instrument_id=lead.instrument_id, as_of=as_of,
                     market_zone=str(zone), provenance=(getattr(session, "mode", "") or "UNAVAILABLE").upper(),
                     currency=lead.instrument.currency or "INR")
    m.nlv = _f(getattr(lead.portfolio.account, "net_liquidation", None)) or None
    m.events, m.events_asof = _events(today)

    rows_by_expiry = {}
    from .capture import chain_source, recent_chains

    if chain_source() == "STRATEGIES":
        # Only strategies talk to IBKR: reuse the chains they fetched (captured by the engine's chain client).
        # No gateway request of any kind is made here, not even the expiry list.
        captures = []
        try:
            captures = recent_chains(
                session, lead.instrument_id, today=today, max_expiries=cfg.value("strikes.max_expiries"),
                max_dte_days=max(cfg.value("dte.max_dte_cap") * 2, 3), now=now)
        except Exception as exc:
            m.errors.append(f"Strategy chain store unavailable: {exc}")
        max_age = int(getattr(settings, "STRATEGY_SELECTION_CHAIN_MAX_AGE_SECONDS", 900))
        m.extra["chain_source"] = {
            "source": "STRATEGIES", "max_age_s": max_age,
            "captures": [{"expiry": expiry, "captured_at": captured_at, "observed_at": observed_at,
                          "age_s": round((now - captured_at).total_seconds()), "strikes": len({r.get("strike") for r in rows}),
                          "source_instance_id": source_id}
                         for expiry, rows, _spot, observed_at, captured_at, source_id in captures]}
        if not captures:
            m.errors.append(
                f"Option chain unavailable: no strategy fetched a {lead.instrument.symbol} chain in the last "
                f"{max_age // 60} minutes. The board does not query IBKR itself (STRATEGY_SELECTION_CHAIN_SOURCE="
                "STRATEGIES); it evaluates when a strategy is scanning for an entry.")
        latest = max(captures, key=lambda item: item[4]) if captures else None
        for expiry, rows, _spot, _observed, _captured, _source in captures:
            rows_by_expiry[expiry] = rows
        if latest is not None:
            m.spot, m.spot_ts = _f(latest[2]), latest[4].astimezone(zone)
    else:
        m.extra["chain_source"] = {"source": "IBKR", "captures": []}
    # Option chain: the engine's own provider and client, snapshot requests only (source IBKR).
    try:
        if chain_source() == "STRATEGIES":
            raise _SkipOwnFetch
        client, provider = option_execution._chain_client(lead, dhan_client=None, gateway=None)
        if provider != "IBKR":
            m.errors.append(f"Chain provider {provider}: the engine's selector requires IBKR bid/ask, IV and Greeks")
        else:
            cap = cfg.value("dte.max_dte_cap") * 2
            expiries = [e for e in client.expiries(lead.instrument, params) if 1 <= (e - today).days <= max(cap, 3)]
            chain_params = {**params, "option_strike_count": int(getattr(settings, "STRATEGY_SELECTION_CHAIN_STRIKES",
                                                                         params.get("option_strike_count", 21)))}
            for expiry in expiries[: cfg.value("strikes.max_expiries")]:
                chain = client.chain(lead.instrument, chain_params, expiry)
                # Keep only what the engine maths reads from the chain definition (multiplier etc.), not its
                # full strike and expiry lists, so the frozen run inputs stay small.
                rows_by_expiry[expiry] = [
                    {**row, "chain_definition": {k: (row.get("chain_definition") or {}).get(k)
                                                 for k in ("multiplier", "trading_class", "exchange")}}
                    for row in chain["rows"]]
                if m.spot is None:
                    m.spot, m.spot_ts = _f(chain["spot"]), timezone.now().astimezone(zone)
    except _SkipOwnFetch:
        pass
    except Exception as exc:
        m.errors.append(f"Option chain unavailable: {exc}")
    m.engine_chain_rows = rows_by_expiry
    m.expiries = sorted(rows_by_expiry)
    for expiry, rows in rows_by_expiry.items():
        for row in rows:
            stamp = row.get("observed_at")
            stamp = stamp if isinstance(stamp, datetime) else (datetime.fromisoformat(str(stamp)) if stamp else None)
            m.chain.append(ChainQuote(
                expiry=expiry, right=row["right"], strike=float(row["strike"]), bid=_f(row.get("bid")),
                ask=_f(row.get("ask")), iv=_f(row.get("iv")), delta=_f(row.get("delta")), oi=row.get("oi"),
                volume=row.get("volume"), quote_age_s=None if stamp is None else max(0.0, (now - stamp).total_seconds()),
                conid=str(row.get("conid") or ""), raw=row))
            if m.lot_size is None and row.get("lot_size"):
                m.lot_size = int(float(row["lot_size"]))
    if m.spot is not None and rows_by_expiry:
        m.atm_iv_by_expiry = {e: v["iv"] for e, v in atm_surface(rows_by_expiry, m.spot).items() if v.get("iv")}

    # Daily features, RPS observation, ATR and the band anchor (same frame the engine scores).
    try:
        features = option_execution._feature_history(lead.instrument, now)
        prior = features[features.index.date < today] if len(features) else features
        m.daily_closes = [(idx.date(), float(row["close"])) for idx, row in prior.tail(5).iterrows()]
        if m.spot is not None:
            front = rows_by_expiry[m.expiries[0]] if m.expiries else []
            obs = rps_engine.build_observation(
                features=features, session_date=today, spot=m.spot, chain_rows=front, parameters=params,
                chain_features=option_execution._chain_features(lead.instrument, today))
            if obs:
                m.observation = obs
                m.rps = _f(obs.get("rps_base"))
                m.atr = _f(obs.get("atr14_daily"))
                m.realised_vol = _f(obs.get("hv20"))
                cutoff = obs.get("feature_cutoff")
                m.atr_asof = m.anchor_date = date.fromisoformat(str(cutoff)[:10]) if cutoff else None
                support, resistance = _f(obs.get("atr_support")), _f(obs.get("atr_resistance"))
                if support is not None and resistance is not None:
                    m.anchor_close = round((support + resistance) / 2, 2)
            else:
                m.errors.append("RPS observation unavailable from causal daily inputs")
    except Exception as exc:
        m.errors.append(f"Daily features unavailable: {exc}")

    # Market-level IV score from the engine's own entry signal on the front expiry.
    if m.observation and m.expiries and m.spot is not None:
        try:
            surface = atm_surface(rows_by_expiry, m.spot)
            signal = DecisionEntrySignal(params).evaluate(
                spot=m.spot, observed_at=now, surface=surface, chains=rows_by_expiry,
                observation=dict(m.observation), expiry=m.expiries[0])
            m.iv_score = _f(signal.get("iv_score"))
        except Exception as exc:
            m.errors.append(f"IV score unavailable: {exc}")

    try:
        m.session_open, m.session_high, m.session_low = _session_ohlc(lead.instrument, today, zone)
    except Exception as exc:
        m.errors.append(f"Session OHLC unavailable: {exc}")
    end = max(m.expiries) if m.expiries else today + timedelta(days=30)
    m.trading_days = build_trading_days(today - timedelta(days=40), end + timedelta(days=1), _holidays())
    return m
