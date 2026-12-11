"""Recording (spec section 3): a P&L snapshot per instance and mode every 5 minutes in session, and the close
snapshot that scoring uses. Fills taken since the previous tick appear in the next snapshot (fills_cum).

Legacy instances: realised P&L and commissions from the strategy's own attributed fills, with the terminal's
weighted-average accounting (`strategies.reporting.attributed_fills` / `_apply`, the same books the P&L panel uses);
unrealised = cost to close every open leg at the executable price (longs at the bid, shorts at the ask) from a
quote requested through the instance's own gateway session. No fresh two-sided quote -> STALE, last good
unrealised carried, never estimated. Option legs still held after expiry are settled at intrinsic value from the
underlying's IBKR close on expiry day (sc_settlements).
Strategy Engine strategies: from the engine's own records (positions, fills, and the marks its monitor takes at
bid / ask); no extra IBKR request.
"""
from __future__ import annotations

import logging
from collections import defaultdict
from datetime import date, datetime, timedelta
from decimal import Decimal

from django.conf import settings
from django.utils import timezone
from django.utils.dateparse import parse_datetime

from .calendar_service import Calendar
from .instances import all_instances, get_settings

LOG = logging.getLogger("scorecard.recorder")
IST = timezone.get_fixed_timezone(330)


def now_ist() -> datetime:
    return timezone.now().astimezone(IST).replace(tzinfo=None)


def _aware(dt: datetime) -> datetime:
    return dt.replace(tzinfo=IST) if dt.tzinfo is None else dt


# ------------------------------------------------------------------------------------------- legacy books
def settlement_events(key: str) -> list:
    from .models import ScSettlement
    return [{"time": datetime.combine(s.expiry, datetime.min.time()).replace(hour=15, minute=30, tzinfo=IST),
             "execution_id": f"expire:{s.instrument_id}:{s.expiry}", "instrument_id": s.instrument_id, "symbol": s.symbol,
             "quantity": Decimal(str(-s.quantity)), "price": Decimal(str(s.settlement_price)), "multiplier": None,
             "commission": Decimal(0), "currency": "", "side": "EXPIRE", "expire": True}
            for s in ScSettlement.objects.filter(instance_key=key)]


def legacy_events(inst) -> list:
    from apps.strategies.reporting import attributed_fills
    events = attributed_fills(inst.obj)
    mult = {e["instrument_id"]: e["multiplier"] for e in events}
    # The broker's own expiry settlement (errorfixx.md F9) is the account's truth; the scorecard's estimate of the
    # same leg is dropped, so a late broker settlement is never counted twice.
    settled_by_broker = {e["instrument_id"] for e in events if e.get("settlement") == "EXPIRY"}
    for s in settlement_events(inst.key):
        if s["instrument_id"] in settled_by_broker:
            continue
        s["multiplier"] = mult.get(s["instrument_id"], Decimal(1))
        events.append(s)
    events.sort(key=lambda e: (e["time"], e["execution_id"]))
    return events


def legacy_books(events, until: datetime = None):
    from apps.strategies.reporting import _apply
    books = defaultdict(lambda: {"quantity": Decimal(0), "average": Decimal(0), "last_price": Decimal(0),
                                 "multiplier": Decimal(1), "symbol": "", "realized": Decimal(0), "commission": Decimal(0)})
    realised = commission = Decimal(0)
    n = 0
    for e in events:
        if until is not None and e["time"] > until:
            break
        b = books[e["instrument_id"]]
        b["symbol"] = e["symbol"]
        gain = _apply(b, e)
        b["realized"] += gain
        realised += gain
        commission += e["commission"]
        n += 0 if e.get("expire") else 1
    return books, float(realised), float(commission), n


def _quote_legs(inst, open_books) -> dict:
    """Executable quotes for the open legs through the instance's own gateway session. {instrument_id: row}"""
    from apps.broker_gateway.client import GatewayClient
    from apps.instruments.models import Instrument
    ids = list(open_books)
    instruments = {i.pk: i for i in Instrument.objects.filter(pk__in=ids).select_related("broker_contract")}
    contracts = []
    for iid in ids:
        ins = instruments.get(iid)
        if ins is None or not getattr(ins, "broker_contract", None):
            continue
        contracts.append({"conid": ins.broker_contract.conid, "asset_class": ins.asset_class, "exchange": ins.exchange,
                          "currency": ins.currency, "_iid": iid})
    if not contracts:
        return {}
    client = GatewayClient.for_portfolio(inst.obj.portfolio, require_commands=True)
    rows = {}
    size = int(getattr(settings, "GATEWAY_OPTION_QUOTES_MAX_CONTRACTS", 42))
    for i in range(0, len(contracts), size):
        chunk = contracts[i:i + size]
        res = client.option_quotes([{k: v for k, v in c.items() if k != "_iid"} for c in chunk])
        by_conid = {str(r.get("conid")): r for r in res.get("rows") or []}
        for c in chunk:
            if str(c["conid"]) in by_conid:
                rows[c["_iid"]] = by_conid[str(c["conid"])]
    return rows


def legacy_snapshot(inst, now: datetime, close: bool, settle_mode: bool, st: dict) -> dict:
    events = legacy_events(inst)
    books, realised, commission, fills = legacy_books(events)
    open_books = {k: b for k, b in books.items() if b["quantity"]}
    unrealised, quality, source, max_age = 0.0, "NO_POSITION", "NONE", None
    legs = []                                     # per-leg marks for the Legs table (detail JSON only)
    if open_books:
        quality, source = "FRESH", "BID_ASK"
        try:
            quotes = _quote_legs(inst, open_books)
        except Exception as e:
            quotes, source = {}, f"ERROR: {type(e).__name__}"
        limit = float(st["stale_mark_seconds"]) if not getattr(settings, "OPTION_QUOTE_DELAYED_MAX_AGE_SECONDS", None) else \
            max(float(st["stale_mark_seconds"]), float(settings.OPTION_QUOTE_DELAYED_MAX_AGE_SECONDS))
        total = 0.0
        for iid, b in open_books.items():
            row = quotes.get(iid) or {}
            qty, avg, mult = float(b["quantity"]), float(b["average"]), float(b["multiplier"])
            px = row.get("bid") if qty > 0 else row.get("ask")
            obs = parse_datetime(str(row.get("observed_at") or ""))
            age = (timezone.now() - obs).total_seconds() if obs else None
            fresh = px not in (None, "") and float(px) > 0 and age is not None and age <= limit
            if quality == "STALE":
                # an earlier leg was stale: the totals stop there (unchanged rule); only the leg row is kept
                legs.append(_leg_row(iid, b, px, fresh, age))
                continue
            if not fresh and settle_mode and row.get("last") not in (None, ""):
                px, fresh, source = row.get("last"), True, "SETTLEMENT"
            legs.append(_leg_row(iid, b, px, fresh, age))
            if not fresh:
                quality = "STALE"
                continue
            max_age = age if max_age is None else max(max_age, age)
            total += (float(px) - avg) * qty * mult
        if quality == "FRESH":
            unrealised = total
        else:
            last = _last_good(inst.key, inst.modes[0])
            unrealised = last if last is not None else 0.0
            source = "CARRIED" if last is not None else "NONE"
    return {"realised_gross": realised, "realised_net": realised - commission, "unrealised": unrealised,
            "commissions_cum": commission, "fills_cum": fills, "open_positions": len(open_books), "mark_source": source,
            "mark_quality": quality, "quote_age_max_s": max_age, "detail": {"legs": legs}}


def _leg_row(iid, b, px, fresh, age) -> dict:
    """One open leg as marked in this snapshot (executable side: longs at the bid, shorts at the ask)."""
    qty, avg, mult = float(b["quantity"]), float(b["average"]), float(b["multiplier"])
    mark = float(px) if px not in (None, "") and float(px) > 0 else None
    return {"instrument_id": iid, "symbol": b["symbol"], "quantity": qty, "average": avg, "multiplier": mult,
            "mark": mark, "fresh": bool(fresh), "quote_age_s": age,
            "unrealised": None if mark is None else (mark - avg) * qty * mult}


def _last_good(key, mode):
    from .models import ScPnlSnapshot
    s = ScPnlSnapshot.objects.filter(instance_key=key, mode=mode, mark_quality="FRESH").order_by("-ts").first()
    return s.unrealised if s else None


def settle_expired_legs(inst, today: date) -> int:
    """Option legs still held after their expiry are settled at intrinsic value: max(0, S - K) for calls and
    max(0, K - S) for puts, S = the underlying's IBKR close on expiry day (cash-settled index options)."""
    from apps.broker_gateway.client import GatewayClient
    from apps.instruments.models import OptionContract
    from .models import ScSettlement
    events = legacy_events(inst)
    books, *_ = legacy_books(events)
    done = 0
    for iid, b in books.items():
        if not b["quantity"]:
            continue
        oc = OptionContract.objects.filter(instrument_id=iid).select_related("underlying__broker_contract").first()
        if oc is None or oc.expiration >= today:
            continue
        und = oc.underlying
        if und is None or not getattr(und, "broker_contract", None):
            LOG.warning("scorecard: cannot settle %s, no underlying contract", b["symbol"])
            continue
        client = GatewayClient.for_portfolio(inst.obj.portfolio, require_commands=True)
        res = client.historical_bars({"conid": und.broker_contract.conid, "symbol": und.symbol, "exchange": und.exchange,
                                      "currency": und.currency, "bar_size": "1 day", "duration": "1 M",
                                      "what_to_show": "TRADES", "use_rth": True})
        close = next((float(x["close"]) for x in res.get("bars") or [] if str(x["date"])[:10] == oc.expiration.isoformat()), None)
        if close is None:
            LOG.warning("scorecard: no IBKR close for %s on %s", und.symbol, oc.expiration)
            continue
        k = float(oc.strike)
        intrinsic = max(0.0, close - k) if oc.right == "C" else max(0.0, k - close)
        ScSettlement.objects.get_or_create(instance_key=inst.key, instrument_id=iid, expiry=oc.expiration,
                                           defaults={"symbol": b["symbol"], "quantity": float(b["quantity"]),
                                                     "settlement_price": intrinsic, "underlying_close": close,
                                                     "source": f"IBKR {und.symbol} close {oc.expiration}"})
        done += 1
    return done


# ------------------------------------------------------------------------------------------- engine strategies
def engine_snapshot(sid: str, mode: str, st: dict) -> dict:
    from apps.strategy_engine.models import EngineFill, EnginePosition
    pos = list(EnginePosition.objects.filter(strategy=sid, mode=mode).exclude(status__in=["DISCARDED", "PENDING_ENTRY"]))
    refs = [r for p in pos for r in (p.entry_order_ref, p.exit_order_ref) if r]
    fills = EngineFill.objects.filter(order_ref__in=refs)
    commission = float(sum(f.commission or 0 for f in fills))
    closed = [p for p in pos if p.status == "CLOSED"]
    gross = float(sum(p.gross_pnl or 0 for p in closed))
    net = float(sum(p.realised_pnl or 0 for p in closed))
    open_ = [p for p in pos if p.status in ("OPEN", "PENDING_EXIT")]
    unreal, quality, max_age = 0.0, "NO_POSITION", None
    if open_:
        quality = "FRESH"
        for p in open_:
            age = None if p.mark_ts is None else (timezone.now() - p.mark_ts).total_seconds()
            if p.unrealised_pnl is None or age is None or age > float(st["stale_mark_seconds"]):
                quality = "STALE"
            max_age = age if (age is not None and (max_age is None or age > max_age)) else max_age
            unreal += float(p.unrealised_pnl or 0)
    return {"realised_gross": gross, "realised_net": net, "unrealised": unreal,
            "commissions_cum": commission, "fills_cum": fills.count(), "open_positions": len(open_),
            "mark_source": "ENGINE_MARK" if open_ else "NONE", "mark_quality": quality, "quote_age_max_s": max_age}


# ------------------------------------------------------------------------------------------- tick
def record(close: bool = False, now: datetime = None, only: str = None) -> dict:
    """One snapshot for every instance and mode. `close`: the session-close snapshot (spec 3.3)."""
    from .models import ScPnlSnapshot
    now = now or now_ist()
    cal = Calendar()
    st = get_settings()
    session = cal.last_completed_session(now) if close else now.date()
    minutes_after = (now - datetime.combine(session, cal.session_close(session))).total_seconds() / 60
    settle_mode = close and minutes_after >= float(st["close_retry_minutes"])
    done, errors = 0, {}
    for inst in all_instances():
        if only and inst.key != only:
            continue
        for mode in inst.modes:
            if close and ScPnlSnapshot.objects.filter(instance_key=inst.key, mode=mode, session_date=session,
                                                      is_close=True).exists():
                continue
            try:
                if inst.source == "LEGACY":
                    if close:
                        settle_expired_legs(inst, session + timedelta(days=1))
                    if not legacy_events(inst):
                        continue
                    snap = legacy_snapshot(inst, now, close, settle_mode, st)
                else:
                    snap = engine_snapshot(inst.extra["sid"], mode, st)
                if close and snap["mark_quality"] == "STALE" and not settle_mode:
                    continue                      # retry until `close_retry_minutes` after the close (spec 3.3)
                detail = snap.pop("detail", None) or {}
                ScPnlSnapshot.objects.create(instance_key=inst.key, mode=mode, ts=_aware(now), session_date=session,
                                             currency=inst.currency, running_pnl=snap["realised_net"] + snap["unrealised"],
                                             is_close=close, detail=detail, **snap)
                done += 1
            except Exception as e:
                LOG.exception("scorecard: snapshot failed for %s %s", inst.key, mode)
                errors[f"{inst.key}:{mode}"] = f"{type(e).__name__}: {e}"
    return {"snapshots": done, "errors": errors, "close": close, "session": str(session)}
