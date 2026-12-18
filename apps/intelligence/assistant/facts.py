"""Read-only lookups over the running system, shared by the morning insight and the Assistant.

Every lookup returns {"title", "as_of", "source", "link", "data"}: small, labelled and dated. Code computes every number.
Never included: account numbers, usernames, broker user ids, portfolio names (they contain the account number), tokens and
session ids. Names typed by people are cleaned before they leave this file. Nothing here writes, orders or calls a broker.
"""
import math
import re
from datetime import datetime, time, timedelta

from django.utils import timezone

from apps.intelligence.services.evidence import sanitize_text, sanitize_tree
from apps.intelligence.services.market_day import IST, PLAIN, UNDERLYING

STATE_WORDS = {
    "FLAT": "Running, no position", "LONG": "Holding a position", "SHORT": "Holding a position", "PARTIALLY_LONG": "Position partly filled",
    "PARTIALLY_SHORT": "Position partly filled", "ENTRY_PENDING": "Entry order working", "EXIT_PENDING": "Exit order working",
    "READY_WAITING_FOR_LIVE_BAR": "Ready, waiting for the next bar", "WARMING_UP": "Loading history", "SUBSCRIBING": "Connecting to prices",
    "ACTIVATING": "Starting", "PAUSED": "Paused", "DISABLED": "Switched off", "FLATTEN_REQUESTED": "Closing its position",
    "KILLED": "Stopped by the kill switch", "BLOCKED": "Blocked", "ERROR": "Stopped with an error",
}
TROUBLE_STATES = ("BLOCKED", "ERROR", "KILLED")
BROKERS = {"ZERODHA": "Zerodha", "IBKR": "Interactive Brokers"}


def fact(title, data, *, source, link="", as_of=None):
    return {"title": title, "as_of": (as_of or timezone.now()).isoformat(), "source": source, "link": link, "data": sanitize_tree(data, 400)}


def number(value, digits=2):
    """A rounded number, or None when there is none. Infinity (a profit factor with no losing trade) is None too."""
    if value is None:
        return None
    value = float(value)
    return round(value, digits) if math.isfinite(value) else None


STRIKE_ALERT = re.compile(r"The underlying is (-?\d+(?:\.\d+)?)% from the short ([CP]) strike (\d+(?:\.\d+)?)")
GIVEBACK_ALERT = re.compile(r"(\d+)% of the peak profit has been given back.*?level (\d+)%")


def plain_leg(leg):
    """One leg as a sentence, so nobody has to read BUY/SELL codes: "Sold 65 x 24500 call at 40"."""
    kind = {"C": "call", "P": "put"}.get(leg.right or "", "")
    what = f"{number(leg.strike):g} {kind}".strip() if leg.strike is not None and kind else leg.symbol
    price = number(leg.entry_avg_price)
    verb = "Sold" if str(leg.entry_side).upper() == "SELL" else "Bought"
    return f"{verb} {number(leg.entry_quantity - leg.exit_quantity):g} x {what}" + (f" at {price:g}" if price is not None else "")


def plain_alert(text, instrument=""):
    """A live-monitor warning in words a client reads without a glossary. Unknown wording is kept as it is."""
    where = instrument or "The price"
    found = STRIKE_ALERT.search(text or "")
    if found:
        pct, side, strike = float(found.group(1)), "call" if found.group(2) == "C" else "put", found.group(3)
        if pct <= 0:
            return (f"{where} has moved {abs(pct):g}% past the {strike} {side} we sold, into the zone where that option loses "
                    f"money for us.")
        return f"{where} is {pct:g}% away from the {strike} {side} we sold."
    found = GIVEBACK_ALERT.search(text or "")
    if found:
        gave, level = int(found.group(1)), int(found.group(2))
        if gave > 100:
            return (f"The trade has lost all of its best profit and is now below where it started ({gave}% of the peak profit "
                    f"given back; the warning level is {level}%).")
        if gave == 100:
            return f"The trade has given back all of its best profit (the warning level is {level}%)."
        return f"The trade has given back {gave}% of its best profit (the warning level is {level}%)."
    return text


def today(now=None):
    return (now or timezone.now()).astimezone(IST).date()


def day_window(day):
    start = datetime.combine(day, time(0), tzinfo=IST)
    return start, start + timedelta(days=1)


def broker(now=None):
    """Each broker connection: working or not, and whether today's Zerodha login was done."""
    from apps.broker_gateway.models import BrokerGatewaySession

    now, rows = now or timezone.now(), []
    for session in BrokerGatewaySession.objects.filter(deleted_at__isnull=True).exclude(status__in=["STOPPING", "DELETED"]).order_by("created_at"):
        login = session.is_zerodha and not session.has_valid_kite_token(now)
        ready = session.status == "CONNECTED" and not login
        rows.append({"broker": BROKERS.get(session.broker, session.broker), "mode": session.mode, "ready": ready, "login_needed": login,
                     "status": "Login needed" if login else session.get_status_display(),
                     "login_valid_until": session.zerodha_token_expires_at.isoformat() if session.zerodha_token_expires_at and not login else None,
                     "last_checked": session.last_checked_at.isoformat() if session.last_checked_at else None})
    return fact("Broker connection", {"connections": rows, "any_ready": any(r["ready"] for r in rows)}, source="Broker sessions",
                link="/broker-sessions", as_of=now)


def strategies(now=None, instance_id=None):
    from apps.strategies.models import StrategyInstance

    rows = StrategyInstance.objects.select_related("definition", "instrument").order_by("-enabled", "name")
    if instance_id:
        rows = rows.filter(pk=instance_id)
    return fact("Our strategies", {"total": rows.count(), "switched_on": rows.filter(enabled=True).count(), "strategies": [{
        "id": i.pk, "name": i.name, "type": i.definition.name, "strategy_key": i.definition.key, "instrument": i.instrument.symbol,
        "timeframe": i.timeframe, "mode": i.execution_mode.lower(), "on": i.enabled, "state": STATE_WORDS.get(i.state, i.state),
        "trouble": i.state in TROUBLE_STATES or i.kill_switch, "problem": i.block_reason or None,
        "risk_profile": (i.target_configuration or {}).get("risk_profile"), "link": f"/strategies/{i.pk}"} for i in rows[:40]]},
        source="Strategies", link="/strategies", as_of=now)


def positions(now=None, instance_id=None):
    """Open trades with their last measured result. The age of that measurement is always given."""
    from apps.intelligence.models import EpisodeLiveSnapshot, LiveAlert, TradeEpisode

    now = now or timezone.now()
    open_trades = TradeEpisode.objects.filter(status="OPEN").prefetch_related("legs").order_by("-opened_at")
    if instance_id:
        open_trades = open_trades.filter(instance_id=instance_id)
    rows = []
    for episode in open_trades[:30]:
        snap = EpisodeLiveSnapshot.objects.filter(episode=episode).order_by("-observed_at").first()
        legs = list(episode.legs.all())
        expiry = min((leg.expiration for leg in legs if leg.expiration), default=None)
        rows.append({
            "trade": episode.pk, "strategy": episode.instance_name, "strategy_id": episode.instance_id, "instrument": episode.instrument_symbol,
            "type": episode.asset_family.lower(), "mode": episode.execution_mode.lower(), "currency": episode.currency,
            "opened": episode.opened_at.isoformat(), "expiry": expiry.isoformat() if expiry else None,
            "days_to_expiry": (expiry - today(now)).days if expiry else None,
            "result_now": number(snap.mark_pnl) if snap else None, "measured_at": snap.observed_at.isoformat() if snap else None,
            "prices": snap.quote_freshness.lower() if snap else "unavailable",
            "pct_of_max_loss": number(snap.pct_of_max_loss, 1) if snap else None, "pct_of_max_profit": number(snap.pct_of_max_profit, 1) if snap else None,
            "warnings": [plain_alert(text, episode.instrument_symbol) for text in LiveAlert.objects.filter(
                episode=episode, severity="HIGH", last_seen__gte=now - timedelta(days=1)).order_by("-last_seen").values_list("text", flat=True)[:3]],
            "legs": [{"symbol": leg.symbol, "side": leg.entry_side, "right": leg.right, "strike": number(leg.strike),
                      "quantity": number(leg.entry_quantity - leg.exit_quantity), "entry_price": number(leg.entry_avg_price),
                      "plain": plain_leg(leg)} for leg in legs],
            "link": f"/intelligence/episodes/{episode.pk}/report"})
    return fact("Open trades", {"count": len(rows), "trades": rows}, source="Live monitor", link="/intelligence/live", as_of=now)


def _plain_total(row):
    return {**row, **{k: number(row[k]) for k in ("net", "charges", "average", "best", "worst")}, "mode": row["mode"].lower()}


def results(limit=10, **filters):
    """Finished trades: totals over ALL that match (never across modes or currencies) and one line for the newest."""
    from apps.intelligence.knowledge import trades

    found = trades.search(**filters)
    problems = trades.problems_of(found)
    rows = [{**line, "opened": line["opened"].isoformat(), "closed": line["closed"].isoformat() if line["closed"] else None,
             "net": number(line["net"]), "charges": number(line["charges"]), "mode": line["mode"].lower(), "instance": episode.instance_name,
             "market_type": PLAIN.get(line["market_type"])} for line, episode in zip(trades.lines(found, limit, problems), found)]
    return fact("Finished trades", {"matching": len(found), "totals": [_plain_total(t) for t in trades.totals(found, problems)], "newest": rows},
                source="All recorded trades", link="/intelligence/episodes")


def orders(day=None, now=None, limit=20):
    from django.db.models import Count

    from apps.oms.models import Order

    day = day or today(now)
    start, end = day_window(day)
    rows = Order.objects.filter(created_at__gte=start, created_at__lt=end)
    counts = {r["status"]: r["n"] for r in rows.order_by().values("status").annotate(n=Count("pk"))}
    newest = rows.select_related("intent__instrument", "intent__strategy_instance").prefetch_related("status_history").order_by("-created_at")[:limit]

    def reason(order):
        history = sorted(order.status_history.all(), key=lambda h: h.occurred_at)
        return next((h.reason for h in reversed(history) if h.reason), None) or order.intent.operation_error or None

    return fact(f"Orders on {day:%d %b %Y}", {"day": day.isoformat(), "total": sum(counts.values()), "by_status": counts, "newest": [{
        "time": o.created_at.isoformat(), "instrument": o.intent.instrument.symbol, "side": o.intent.side, "quantity": number(o.quantity),
        "filled": number(o.filled_quantity), "average_price": number(o.average_fill_price) or None, "status": o.status,
        "strategy": o.intent.strategy_instance.name if o.intent.strategy_instance else None, "mode": str(o.intent.mode).lower(),
        "reason": reason(o) if o.status in ("REJECTED", "CANCELLED", "EXPIRED", "BROKER_BLOCKED", "UNKNOWN") else None} for o in newest]},
        source="Orders", link="/activity", as_of=now)


def market(now=None):
    """The last completed market day, what changed against the day before, and how old that is."""
    from apps.intelligence.models import MarketDay
    from apps.intelligence.services.market_day import describe

    now = now or timezone.now()
    rows = list(MarketDay.objects.filter(underlying=UNDERLYING, day__lte=today(now)).order_by("-day")[:2])
    if not rows:
        return fact("Market", {"available": False}, source="Market history", link="/intelligence/insights", as_of=now)
    last, before = rows[0], rows[1] if len(rows) > 1 else None
    keep = ("iv_rank", "iv_percentile", "implied_volatility_pct", "actual_volatility_pct", "trend_strength_adx", "return_20_days_pct",
            "expected_move_one_day_pct")
    return fact("Market", {
        "available": True, "day": last.day.isoformat(), "type": PLAIN.get(last.market_type, last.market_type), "type_code": last.market_type,
        "sentence": describe(last), "close": number(last.close), "change_pct": last.change_pct,
        "numbers": {k: number(last.numbers[k]) for k in keep if last.numbers.get(k) is not None},
        "day_before": None if before is None else {"day": before.day.isoformat(), "type": PLAIN.get(before.market_type, before.market_type),
                                                   "iv_rank": number(before.numbers.get("iv_rank"), 1)},
        "type_changed": bool(before and before.market_type != last.market_type), "missing_sessions": _sessions_missing(last.day, now)},
        source="Market history", link="/intelligence/insights", as_of=now)


def _sessions_missing(last_day, now):
    """Trading days that ended after `last_day` and are not in our history (last night's load is expected by 08:00 IST)."""
    from apps.intelligence.prediction.forecasts import is_trading_day

    day, count = last_day + timedelta(days=1), 0
    while day < today(now):
        count += is_trading_day(day)
        day += timedelta(days=1)
    return count


def data_status(now=None):
    from apps.market_data.ingestion_status import ingestion_status

    state = ingestion_status(now)
    return fact("Option data", {k: state.get(k) for k in ("state", "message", "expected_session", "latest_session", "latest_completed_at", "missing_sessions")},
                source="Data loader", link="/system", as_of=now)


SYSTEM_PLAIN = (("FLINK", "Price calculations"), ("KAFKA", "Message stream"), ("OUTBOX", "Order messages"), ("MARKET_", "Live prices"),
                ("WORKERS", "Background workers"), ("BACKLOG", "Background workers"), ("INTENT", "Orders waiting"), ("REBALANC", "Orders waiting"),
                ("RECONCILIATION", "Position check"), ("GATEWAY", "Broker connection"), ("BROKER", "Broker connection"))


def system(now=None):
    """Can the system trade right now? The same checks as the System page; they call only our own services."""
    from apps.execution.readiness import collect_execution_readiness

    state = collect_execution_readiness(now=now)
    blockers = [{"area": next((name for word, name in SYSTEM_PLAIN if word in str(b.get("code", ""))), "System"),
                 "message": b.get("message")} for b in state.get("blockers") or []]
    return fact("System", {"ready": bool(state["ready"]), "problems": blockers[:8]}, source="System checks", link="/system", as_of=now)


def events(now=None, day=None, zone="XNSE"):
    """Scheduled events, headlines and open positions with an event before expiry, as known now."""
    from apps.intelligence.services.daily_brief import build_content

    content = build_content(zone, day or today(now), now)
    keep = ("date", "available", "known_until", "holiday", "events", "headlines", "announcements", "open_positions", "notes")
    return fact("Events and news", {k: content[k] for k in keep}, source="Outside context", link="/intelligence/sessions", as_of=now)


def week_events(now=None, days=7):
    """Important scheduled events of the coming days that can move Indian markets."""
    from apps.intelligence.models import ContextItem
    from apps.intelligence.services.context_view import relevant_event

    now = now or timezone.now()
    rows = ContextItem.objects.filter(kind="EVENT", event_time__gt=now, event_time__lte=now + timedelta(days=days)).order_by("event_time")
    picked = [r for r in rows if (r.impact == "high" or r.event_type == "CENTRAL_BANK") and relevant_event(r, "XNSE")][:8]
    return fact("Events ahead", {"days": days, "events": [{"at": r.event_time.isoformat(), "event": r.title, "region": r.region} for r in picked]},
                source="Economic calendar", link="/intelligence/sessions", as_of=now)


MEASURES = ("absolute_return", "cagr", "max_drawdown", "sharpe", "win_rate", "profit_factor", "cost_drag")


def performance(mode=None, instance_id=None):
    """The scorecard's own stored figures, with NIFTY over the same days. A figure that is not trustworthy yet keeps its status."""
    from apps.scorecard.benchmark import instance_report
    from apps.scorecard.models import ScRun
    from apps.scorecard.views import _latest_results

    run = ScRun.objects.filter(status__in=["COMPLETED", "SUPERSEDED"]).order_by("-as_of").first()
    if run is None:
        return fact("Performance", {"available": False}, source="Strategy Scorecard", link="/scorecard")
    rows = []
    for (key, row_mode), result in _latest_results(run.as_of, mode.upper() if mode else None).items():
        if instance_id and key != f"legacy:{instance_id}":
            continue
        if not (result.trades or {}) and not result.measures:
            continue
        measures = {m: v for m in MEASURES if (v := (result.measures or {}).get(m))}
        row = {"strategy": result.name, "mode": row_mode.lower(), "currency": result.currency, "error": result.error or None,
               "measures": {m: {"value": number(v.get("value"), 4), "status": v.get("status")} for m, v in measures.items()},
               "plain": _plain_measures(measures)}
        try:
            report = instance_report(result)
            whole, week = report.get("since_inception") or {}, report.get("week") or {}
            row["profit_since_start"] = number(whole.get("pnl"))
            row["against_nifty"] = {"since_start": _numbers(whole), "last_week": _numbers(week), "notes": (report.get("notes") or [])[:2],
                                    "plain": {"since_start": _plain_returns(whole), "last_week": _plain_returns(week)}}
        except Exception:  # the comparison is extra; the scorecard's figures stand without it
            row["against_nifty"] = None
        rows.append(row)
    return fact("Performance", {"available": bool(rows), "as_of_day": run.as_of.isoformat(), "strategies": rows[:20]},
                source="Strategy Scorecard", link="/weekly-cagr")


PLAIN_MEASURES = {"absolute_return": "return", "cagr": "yearly_rate", "max_drawdown": "deepest_drop", "win_rate": "trades_won",
                  "cost_drag": "charges_share", "sharpe": "sharpe", "profit_factor": "profit_factor"}


def _too_early(status):
    return "insufficient" in str(status or "").lower()


def _percent(value, signed=False):
    value = number(value, 6)
    return None if value is None else f"{value * 100:{'+' if signed else ''}.2f}%"


def _plain_measures(measures):
    """The scorecard's figures as a person reads them: 0.0179 is "+1.79%", a win rate of 1.0 is "100.00%". "too_early" is true when
    every figure is still marked Insufficient data, so the answer says it is too early to judge instead of listing them."""
    out = {}
    for key, item in measures.items():
        value, label = item.get("value"), PLAIN_MEASURES[key]
        if key == "profit_factor":
            try:
                infinite = value is not None and math.isinf(float(value))
            except (TypeError, ValueError):
                infinite = False
            out[label] = "no losing trade yet" if infinite else (None if number(value) is None else f"{number(value):.2f}")
        elif key == "sharpe":
            out[label] = None if number(value) is None else f"{number(value):.2f}"
        else:
            out[label] = _percent(value, signed=key == "absolute_return")
    out = {k: v for k, v in out.items() if v is not None}
    out["too_early"] = bool(measures) and all(_too_early(item.get("status")) for item in measures.values())
    return out


def _plain_returns(row):
    """Returns in a comparison with NIFTY as signed percentages; the other fields stay as they are in the raw numbers."""
    out = {}
    for key, value in (row or {}).items():
        if isinstance(value, (int, float)) and not isinstance(value, bool) and any(w in str(key) for w in ("return", "excess", "alpha")):
            shown = _percent(value, signed=True)
            if shown:
                out[str(key)] = shown
    return out


def _numbers(row):
    return {str(k): number(v, 4) if isinstance(v, (int, float)) and not isinstance(v, bool) else str(v) for k, v in row.items()
            if v is not None and not isinstance(v, (dict, list))}


def backtests(instance_id=None, strategy_key=None, limit=5):
    from apps.backtest.models import BacktestRun

    rows = BacktestRun.objects.filter(kind=BacktestRun.KIND_MANUAL, status=BacktestRun.DONE).order_by("-pk")
    if instance_id:
        rows = rows.filter(instance_id=instance_id)
    if strategy_key:
        rows = rows.filter(strategy_key=strategy_key)
    return fact("Saved backtests", {"count": rows.count(), "newest": [{
        "run": r.pk, "strategy": r.instance_name, "strategy_id": r.instance_id, "from": r.date_from.isoformat(), "to": r.date_to.isoformat(),
        "timeframe": r.timeframe, "capital": number(r.starting_capital),
        "summary": {k: number(v, 4) if isinstance(v, (int, float)) else v for k, v in (r.summary or {}).items()
                    if v is None or isinstance(v, (int, float, str))},
        "warnings": [sanitize_text(w, 200) for w in (r.warnings or [])[:3]], "link": f"/strategies/{r.instance_id}?tab=backtest&run={r.pk}"}
        for r in rows[:limit]]}, source="Backtests, not real trades", link="/strategies")


def backtest(run_id):
    """One finished backtest in detail, for "Explain this result": totals, how it ended its trades, the worst trades and its
    growth line with NIFTY over the same days. Backtests are replays of the past, never real trades."""
    from collections import Counter

    from apps.backtest.models import BacktestRun
    from apps.intelligence.models import MarketDay

    run = BacktestRun.objects.filter(pk=run_id, kind=BacktestRun.KIND_MANUAL).first()
    if run is None:
        return None
    link = f"/strategies/{run.instance_id}?tab=backtest&run={run.pk}"
    base = {"run": run.pk, "strategy": run.instance_name, "strategy_id": run.instance_id, "status": run.get_status_display(),
            "from": run.date_from.isoformat(), "to": run.date_to.isoformat(), "timeframe": run.timeframe, "progress_pct": run.progress}
    if run.status != BacktestRun.DONE:
        return fact("Backtest", {**base, "error": sanitize_text(run.error, 200) or None}, source="Backtest, not real trades", link=link)
    trades = list(run.trades.order_by("sequence"))
    equity = list(run.equity.order_by("session_date").values_list("session_date", "equity"))
    peak, worst_fall = None, 0.0
    for _, value in equity:
        peak = float(value) if peak is None else max(peak, float(value))
        worst_fall = min(worst_fall, float(value) - peak)
    closes = dict(MarketDay.objects.filter(underlying=UNDERLYING, day__gte=run.date_from, day__lte=run.date_to).values_list("day", "close"))
    nifty_days = sorted(closes)
    nifty = (None if len(nifty_days) < 2 else
             round((float(closes[nifty_days[-1]]) / float(closes[nifty_days[0]]) - 1) * 100, 2))
    step = max(1, len(equity) // 30)
    capital = float(run.starting_capital)
    wins = [t for t in trades if t.net_pnl > 0]
    return fact("Backtest", {
        **base, "capital": number(capital), "currency": "INR" if run.symbol.upper() in ("NIFTY", "BANKNIFTY", "FINNIFTY") else None,
        "trades": len(trades), "wins": len(wins), "losses": len(trades) - len(wins),
        "net": number(sum(float(t.net_pnl) for t in trades)), "charges": number(sum(float(t.charges) for t in trades)),
        "return_pct": number(sum(float(t.net_pnl) for t in trades) / capital * 100) if capital else None,
        "worst_fall": number(worst_fall), "worst_fall_pct": number(worst_fall / capital * 100) if capital else None,
        "nifty_change_pct": nifty,
        "exits": dict(Counter(sanitize_text(t.exit_reason, 60) or "Not closed" for t in trades).most_common(6)),
        "best_trade": number(max((float(t.net_pnl) for t in trades), default=0)) if trades else None,
        "worst_trade": number(min((float(t.net_pnl) for t in trades), default=0)) if trades else None,
        "worst_trades": [{"opened": t.opened_at.isoformat(), "structure": t.structure, "net": number(t.net_pnl), "exit": sanitize_text(t.exit_reason, 80)}
                         for t in sorted(trades, key=lambda t: t.net_pnl)[:3] if t.net_pnl < 0],
        "growth": [{"day": d.isoformat(), "value": number(v)} for d, v in equity[::step]] + (
            [{"day": equity[-1][0].isoformat(), "value": number(equity[-1][1])}] if equity and (len(equity) - 1) % step else []),
        "warnings": [sanitize_text(w, 200) for w in (run.warnings or [])[:3]],
        "summary": {k: number(v, 4) if isinstance(v, (int, float)) else v for k, v in (run.summary or {}).items()
                    if v is None or isinstance(v, (int, float, str))}},
        source="Backtest, not real trades", link=link, as_of=run.finished_at)


def changes(now=None):
    """What changed since the start of the last trading day: trades, settings, switches, market, ideas, lessons, broker."""
    from django.db.models import Count

    from apps.intelligence.knowledge import trades
    from apps.intelligence.models import LearningEvent, OperatorEvent, StrategyIdea, TradeEpisode
    from apps.intelligence.services.morning import last_trading_day
    from apps.strategies.models import StrategyVersion

    now = now or timezone.now()
    since_day = last_trading_day(today(now))
    since, _ = day_window(since_day)
    finished = trades.search(closed_from=since_day)
    opened = TradeEpisode.objects.filter(opened_at__gte=since).order_by("-opened_at")
    versions = StrategyVersion.objects.filter(created_at__gte=since, version__gt=1).select_related("strategy_instance").order_by("-created_at")[:10]
    actions = OperatorEvent.objects.filter(event_type="INSTANCE_ACTION", occurred_at__gte=since).order_by("-occurred_at")[:10]
    market_now = market(now)["data"]
    return fact(f"What changed since {since_day:%a %d %b}", {
        "since": since.isoformat(),
        "finished_trades": {"count": len(finished), "totals": [_plain_total(t) for t in trades.totals(finished)]},
        "opened_trades": [{"trade": e.pk, "strategy": e.instance_name, "mode": e.execution_mode.lower(), "opened": e.opened_at.isoformat(),
                           "status": e.status.lower()} for e in opened[:8]],
        "setting_changes": [{"strategy": v.strategy_instance.name, "strategy_id": v.strategy_instance_id, "version": v.version,
                             "at": v.created_at.isoformat()} for v in versions],
        "switches": [{"strategy": a.instance_name, "strategy_id": a.instance_id, "action": str((a.payload or {}).get("action", "")).lower(),
                      "result": str((a.payload or {}).get("status", "")).lower(), "at": a.occurred_at.isoformat()} for a in actions],
        "market": {k: market_now.get(k) for k in ("day", "type", "type_changed", "day_before", "change_pct", "missing_sessions")} if market_now.get("available") else None,
        "new_ideas": list(StrategyIdea.objects.filter(day__gte=since_day).order_by("-day").values_list("title", flat=True)[:4]),
        "learning": {r["type"].lower(): r["n"] for r in LearningEvent.objects.filter(created_at__gte=since).values("type").annotate(n=Count("pk"))},
        "broker_now": [{"broker": c["broker"], "ready": c["ready"], "status": c["status"]} for c in broker(now)["data"]["connections"]],
    }, source="Trades, settings, actions, market and learning records", link="/intelligence/sessions", as_of=now)
