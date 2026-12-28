"""Margin plan M4: before/after replay of the paper broker's funds check when Kite basket margins fail.

The gate change (D4) swaps the paper broker's 15 % of notional fallback for the margin model. It only acts when Kite
does not answer (and in the Kite simulator). This replay sends real orders through the real `PaperExecutor` with
Kite down, once per code version, and compares trade count, rejections by reason, net P&L and max drawdown.

Two steps, because the backend and the broker are separate Django projects:

1. capture (backend image, real NIFTY data from the read-only Timescale DB):
     REMOTE_FEATURE_DB_URL=... python docs/margin/m4/paper_gate_replay.py capture --out orders.json \
         [--from 2025-09-03] [--to 2026-12-22] [--timeframe 5m] [--params-file params.json]
   Runs the options backtest replay (the strategy's own entries and exits on real option candles) and writes every
   fill with the market at that moment: spot, previous close, daily closes, and the mark of every open leg.

2. replay (broker code, run once from each checkout):
     cd gateway/finflock_broker && python ../../docs/margin/m4/paper_gate_replay.py replay --orders orders.json \
         --capital 1000000 --out result.json
   Places each fill as a limit order at its price with Kite down, fills it, settles expiries at the index close,
   and values the account at every session close. A rejected entry leg drops the rest of that trade's entry and
   its exits; an exit only closes what is actually held.
   It also logs, for every order, the starting capital it needs to pass the funds check (capital - available funds
   + the order's requirement). With no rejection the path does not depend on the capital, so the largest of these is
   the least capital the whole run needs: `capital_needed` (run with a capital large enough to reject nothing).

Reads only. Places nothing anywhere real.
"""

import argparse
import json
import os
import sys
import tempfile
from collections import Counter
from datetime import date, datetime, time, timedelta, timezone
from decimal import Decimal
from pathlib import Path
from zoneinfo import ZoneInfo

IST = ZoneInfo("Asia/Kolkata")


def _key(expiry, right, strike):
    return f"{expiry}|{right}|{Decimal(str(strike)).normalize():f}"


# ----------------------------------------------------------------------------------------------------- capture
def capture(args):
    root = Path(__file__).resolve().parents[3]
    sys.path.insert(0, str(root))
    os.environ.setdefault("DJANGO_SETTINGS_MODULE", "config.test_settings")
    import django
    django.setup()
    from apps.backtest.replay.data import TimescaleReader
    from apps.backtest.replay.margin import MarginTape, _leg_key
    from apps.backtest.replay.runner import ReplayConfig, replay
    from apps.strategies.plugins.options import COMMON_DEFAULTS, option_parameter_schema

    key = "RPS_OPTIONS_AUTO_SELECTOR"
    # The defaults a new instance gets (OptionsPlugin.for_definition): common defaults, then the schema's.
    params = {**COMMON_DEFAULTS, **{name: spec["default"] for name, spec in
                                    option_parameter_schema()["properties"].items() if "default" in spec}}
    if args.params_file:
        params.update(json.loads(Path(args.params_file).read_text()))
    config = ReplayConfig(symbol="NIFTY", definition_key=key, parameters=params, timeframe=args.timeframe,
                          capital=Decimal(args.capital))
    reader = TimescaleReader(url=os.environ["REMOTE_FEATURE_DB_URL"])
    try:
        sessions = reader.completed_sessions(date.fromisoformat(args.date_from), date.fromisoformat(args.date_to))
        tape = MarginTape("NIFTY")
        strategy, equity = replay(config, reader, sessions, margin_tape=tape)
    finally:
        reader.close()

    trades = []
    books = [(trade["sequence"], trade["legs"]) for trade in strategy.trades]
    if strategy.position is not None:
        books.append((len(strategy.trades) + 1, strategy.position["legs"]))
    for sequence, legs in books:
        fills = []
        for leg in legs:
            expiry = str(leg["expiration"])[:10]
            leg_key = _key(expiry, leg["right"], leg["strike"])
            opening = None
            for fill in leg.get("fills") or []:
                if fill.get("settlement"):
                    continue
                opening = opening or fill["side"]
                fills.append({"at": fill["at"], "leg": leg_key, "expiry": expiry, "right": leg["right"],
                              "strike": str(leg["strike"]), "lot_size": int(leg.get("lot_size") or 0),
                              "side": fill["side"], "quantity": str(fill["quantity"]), "price": str(fill["price"]),
                              "entry": fill["side"] == opening})
        fills.sort(key=lambda item: (item["at"], item["side"] != "BUY"))
        trades.append({"sequence": sequence, "fills": fills})

    moments = {}
    for moment, mkt in tape._markets.items():
        moments[moment.isoformat()] = {"spot": mkt.spot, "prev_close": mkt.prev_close, "marks": {}}
    for (moment, leg_key), mark in tape._marks.items():
        _symbol, expiry, kind, strike = leg_key
        moments[moment.isoformat()]["marks"][_key(expiry.isoformat(), "C" if kind == "CE" else "P", strike)] = mark
    out = {"strategy": key, "parameters": params, "timeframe": args.timeframe,
           "sessions": [day.isoformat() for day in sessions],
           "closes": [[day.isoformat(), close] for day, close in (tape._closes or [])],
           "trades": trades, "moments": moments,
           "backtest": {"trades": len(strategy.trades), "open_at_end": strategy.position is not None,
                        "final_equity": str(equity[-1]["equity"]) if equity else None}}
    Path(args.out).write_text(json.dumps(out, default=str))
    print(f"captured {len(trades)} trades, {sum(len(t['fills']) for t in trades)} fills, "
          f"{len(sessions)} sessions -> {args.out}")


# ------------------------------------------------------------------------------------------------------ replay
def replay_orders(args):
    data = json.loads(Path(args.orders).read_text())
    broker = Path.cwd()
    sys.path.insert(0, str(broker))
    db = Path(tempfile.mkdtemp(prefix="gate-replay-")) / "replay.sqlite3"
    os.environ["GATEWAY_DB_PATH"] = str(db)
    os.environ.setdefault("DJANGO_SETTINGS_MODULE", "config.test_settings")
    os.environ["NSE_TRADING_HOLIDAYS"] = ""
    import django
    django.setup()
    from django.core.management import call_command
    call_command("migrate", verbosity=0)
    from django.db import transaction
    from broker.finflock.executor import INACTIVE, MarketAccess, OrderRequest
    from broker.finflock.instruments import KiteInstrument, contract_row
    from broker.finflock.paper import PaperConfig, PaperExecutor
    from broker.finflock.quotes import Quote
    from gateway_service.models import PaperAccount, PaperFill, PaperOrder, PaperPosition

    D = Decimal
    clock = {"now": None}
    index = KiteInstrument(token=256265, exchange_token=1001, tradingsymbol="NIFTY 50", name="NIFTY 50", expiry=None,
                           strike=D(0), tick_size=D(0), lot_size=0, instrument_type="EQ", segment="INDICES",
                           exchange="NSE")
    closes = [(date.fromisoformat(day), close) for day, close in data["closes"]]
    close_on = dict(closes)
    instruments, by_leg = {}, {}

    def instrument(fill):
        if fill["leg"] in by_leg:
            return by_leg[fill["leg"]]
        expiry = date.fromisoformat(fill["expiry"])
        right = "CE" if fill["right"] == "C" else "PE"
        strike = D(fill["strike"])
        token = 20_000_000 + len(by_leg) * 8
        inst = KiteInstrument(token=token, exchange_token=token >> 8,
                              tradingsymbol=f"NIFTY{expiry:%y%m%d}{strike:f}{right}", name="NIFTY",
                              expiry=expiry, strike=strike, tick_size=D("0.05"), lot_size=fill["lot_size"] or 75,
                              instrument_type=right, segment="NFO-OPT", exchange="NFO")
        by_leg[fill["leg"]] = inst
        instruments[inst.conid] = inst
        return inst

    for trade in data["trades"]:
        for fill in trade["fills"]:
            instrument(fill)
    instruments[index.conid] = index
    leg_of = {inst.token: leg for leg, inst in by_leg.items()}

    class ReplayMarket(MarketAccess):
        """The captured market at the current moment. Kite basket margins always fail (the case D4 changes)."""

        def __init__(self):
            self.quotes, self.spot, self.prev_close = {}, None, None

        def set_moment(self, moment_key, extra_marks=None):
            row = data["moments"].get(moment_key)
            if row is None:
                return False
            self.spot, self.prev_close = row["spot"], row["prev_close"]
            now = clock["now"]
            marks = {**row["marks"], **(extra_marks or {})}
            self.quotes = {index.token: Quote(token=index.token, last_price=D(str(self.spot)),
                                              close=D(str(self.prev_close)), received_at=now)}
            for leg, mark in marks.items():
                inst = by_leg.get(leg)
                if inst is not None:
                    price = D(str(mark)).quantize(D("0.05"))
                    self.quotes[inst.token] = Quote(token=inst.token, last_price=price, bids=[(price, 10 ** 6)],
                                                    asks=[(price, 10 ** 6)], received_at=now)
            return True

        def quote(self, inst, *, max_age_seconds=None):
            return self.quotes.get(inst.token) if inst is not None else None

        def cached_quote(self, token):
            return self.quotes.get(token)

        def underlying_price(self, contract):
            return D(str(self.spot)) if self.spot else None

        def underlying_close(self, contract, day):
            value = close_on.get(day)
            return D(str(value)) if value is not None else None

        def underlying_daily_closes(self, contract, last_day, count):
            return [D(str(close)) for day, close in closes if day <= last_day][-count:]

        def ensure_streaming(self, instruments_):
            return None

        def basket_margin(self, legs):
            raise RuntimeError("Kite basket margins unavailable (replay)")

        def resolve(self, conid):
            return instruments.get(int(conid))

    market = ReplayMarket()
    config = PaperConfig(initial_capital=D(args.capital), latency_ms=0, holidays=frozenset(), margin_refresh_seconds=0,
                         stale_quote_seconds=10 ** 9)
    clock["now"] = datetime.combine(date.fromisoformat(data["sessions"][0]), time(9, 0), tzinfo=IST).astimezone(timezone.utc)
    ex = PaperExecutor("FFP-REPLAY", "REPLAY", market, config=config, clock=lambda: clock["now"])

    def account():
        return PaperAccount.objects.get(account_id="FFP-REPLAY")

    capital = D(args.capital)
    needs, close_margins, current = [], [], {}
    place_order = ex.place

    def place(req):
        """Log the capital this order needs, computed as the funds check does, then place it."""
        acct = account()
        requirement, adds_risk = ex._requirement(acct, req, ex._validate(req, clock["now"]))
        available = ex.available_funds(acct) + (D(0) if adds_risk else ex.mtm_loss(acct))
        fill = current["fill"]
        needs.append({"at": clock["now"].astimezone(IST).isoformat(), "entry": fill["entry"], "side": req.side,
                      "symbol": req.instrument.tradingsymbol, "quantity": f"{req.quantity:f}",
                      "requirement": f"{requirement:.2f}", "capital_needed": f"{capital - available + requirement:.2f}"})
        return place_order(req)
    ex.place = place

    def held(inst):
        position = PaperPosition.objects.filter(conid=inst.conid).first()
        return position.quantity if position else D(0)

    events = []
    for trade in data["trades"]:
        for fill in trade["fills"]:
            events.append((datetime.fromisoformat(fill["at"]), 1, trade["sequence"], fill))
    for day in data["sessions"]:
        events.append((datetime.combine(date.fromisoformat(day), time(15, 31), tzinfo=IST), 2, None, day))
    events.sort(key=lambda item: (item[0], item[1], (item[3].get("side") != "BUY") if item[1] == 1 else 0))

    dropped, counter, rejections, nlv_curve, sources = set(), Counter(), Counter(), [], Counter()
    placed = 0
    for moment, kind, sequence, payload in events:
        clock["now"] = moment.astimezone(timezone.utc)
        if kind == 2:  # session close: settle expiries, value the account at the close marks
            close_key = datetime.combine(date.fromisoformat(payload), time(15, 30)).isoformat()
            market.set_moment(close_key)
            ex.periodic(clock["now"])
            ex.update_marks()
            ex.refresh_position_margin(force=True)
            acct = account()
            nlv, _ = ex.valuation(acct)
            nlv_curve.append((payload, nlv))
            close_margins.append(acct.position_margin)
            sources[acct.margin_source or "none"] += 1
            continue
        fill = payload
        current["fill"] = fill
        if sequence in dropped:
            counter["skipped_after_rejection"] += 1
            continue
        inst = by_leg[fill["leg"]]
        quantity = D(fill["quantity"])
        position = held(inst)
        reduces = (position > 0 and fill["side"] == "SELL") or (position < 0 and fill["side"] == "BUY")
        if not fill["entry"]:
            if not reduces:
                counter["exit_without_position"] += 1
                continue
            quantity = min(quantity, abs(position))
        naive = moment.astimezone(IST).replace(tzinfo=None)
        price = D(fill["price"]).quantize(D("0.05"))
        if not market.set_moment(naive.isoformat(), {fill["leg"]: float(price)}):
            counter["no_market_at_fill"] += 1
            continue
        clock["now"] = clock["now"] + timedelta(microseconds=1)
        placed += 1
        request = OrderRequest(internal_id=f"r-{placed}", account="FFP-REPLAY", side=fill["side"], quantity=quantity,
                               order_type="LMT", limit_price=price, stop_price=None, time_in_force="DAY",
                               instrument=inst, contract=contract_row(inst, underlying=index))
        row = ex.place(request)
        if row["status"] == INACTIVE:
            rejections[row["error_code"]] += 1
            if fill["entry"]:
                dropped.add(sequence)
            continue
        clock["now"] = clock["now"] + timedelta(milliseconds=1)
        quote = market.quotes[inst.token]
        market.quotes[inst.token] = Quote(token=inst.token, last_price=price, bids=[(price, 10 ** 6)],
                                          asks=[(price, 10 ** 6)], received_at=clock["now"])
        ex.on_market_update({inst.token: market.quotes[inst.token]})
        stored = PaperOrder.objects.get(internal_id=f"r-{placed}")
        if stored.status != "Filled":
            counter[f"not_filled_{stored.status}"] += 1
            ex.cancel({"internal_id": stored.internal_id})
        else:
            counter["filled_entry" if fill["entry"] else "filled_exit"] += 1

    peak, drawdown = None, D(0)
    for _day, nlv in nlv_curve:
        peak = nlv if peak is None or nlv > peak else peak
        drawdown = max(drawdown, peak - nlv)
    final = account()
    nlv, _ = ex.valuation(final)
    entered = {seq for seq in {t["sequence"] for t in data["trades"]} if seq not in dropped}
    result = {"capital": args.capital, "trades_in_capture": len(data["trades"]), "trades_entered": len(entered),
              "trades_rejected": len(dropped), "orders_placed": placed, "rejections": dict(rejections),
              "counts": dict(counter), "fills": PaperFill.objects.count(),
              "net_pnl": f"{nlv - D(args.capital):.2f}", "charges": f"{final.charges_total:.2f}",
              "max_drawdown": f"{drawdown:.2f}", "close_margin_sources": dict(sources),
              "rejection_messages": list(PaperOrder.objects.filter(status=INACTIVE).values_list(
                  "error_message", flat=True)[:10]),
              "rejected_orders": [{"at": o.created_at.astimezone(IST).isoformat(), "symbol": o.contract.get("local_symbol"),
                                   "side": o.side, "quantity": f"{o.quantity:f}", "limit": f"{o.limit_price:f}",
                                   "message": o.error_message}
                                  for o in PaperOrder.objects.filter(status=INACTIVE).order_by("id")[:20]]}
    by_need = sorted(needs, key=lambda row: D(row["capital_needed"]), reverse=True)
    entries = [D(row["capital_needed"]) for row in needs if row["entry"]]
    result.update({"capital_needed": by_need[0]["capital_needed"] if needs else None,
                   "capital_needed_top_orders": by_need[:5],
                   "capital_needed_largest_entry": f"{max(entries):.2f}" if entries else None,
                   "most_margin_at_a_close": f"{max(close_margins):.2f}" if close_margins else None})
    Path(args.out).write_text(json.dumps({**result, "orders": needs}, indent=1))
    print(json.dumps(result, indent=1))


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = parser.add_subparsers(dest="command", required=True)
    cap = sub.add_parser("capture")
    cap.add_argument("--out", required=True)
    cap.add_argument("--from", dest="date_from", default="2025-09-03")
    cap.add_argument("--to", dest="date_to", default="2026-12-22")
    cap.add_argument("--timeframe", default="5m")
    cap.add_argument("--capital", default="1000000")
    cap.add_argument("--params-file")
    rep = sub.add_parser("replay")
    rep.add_argument("--orders", required=True)
    rep.add_argument("--capital", default="1000000")
    rep.add_argument("--out", required=True)
    args = parser.parse_args()
    capture(args) if args.command == "capture" else replay_orders(args)


if __name__ == "__main__":
    main()
