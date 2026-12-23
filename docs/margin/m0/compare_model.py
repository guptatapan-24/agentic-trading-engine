"""Phase M0: run the notebook's margin model on the baskets Kite answered, and settle D1 (exposure base).

Needs numpy, pandas and scipy (the notebook's own imports); the gateway port in Phase M1 will not.

    python3 docs/margin/m0/compare_model.py \
        --capture gateway/finflock_broker/tests/fixtures/kite_margins_basket_<YYYYMMDD>.json \
        --notebook ~/Downloads/Finflock_Zerodha_Margin_Calculator.ipynb

Model inputs, all taken from the capture itself: spot = NIFTY 50 last price, previous close = its
quote's ohlc.close, price scan range = the one-lot short futures SPAN / 65, leg premiums = last prices.
"""

import argparse
import json
import types
from dataclasses import replace
from datetime import date, datetime

# Code cells of the notebook that define the model (configuration up to the capital planner).
MODEL_CELLS = (3, 5, 7, 9, 11, 13, 15, 16, 18, 19, 20, 22)
PUBLIC_FIXED_NOTIONAL = 23997.35
EXPIRY = date(2026, 12, 29)
LOT = 65


def load_model(path):
    nb = json.load(open(path))
    src = "\n".join("".join(nb["cells"][i]["source"]) for i in MODEL_CELLS)
    src = src.replace("from __future__ import annotations", "")
    mod = types.ModuleType("nbmodel")
    mod.__dict__["display"] = lambda *a, **k: None
    exec(compile(src, path, "exec"), mod.__dict__)  # the user's own notebook, not downloaded content
    return mod


def legs_from_orders(m, orders, quotes):
    legs = []
    for o in orders:
        sym = o["tradingsymbol"]
        kind = "FUT" if sym.endswith("FUT") else sym[-2:]
        strike = 0.0 if kind == "FUT" else float(sym[len("NIFTY26DEC"):-2])
        qty = o["quantity"] * (1 if o["transaction_type"] == "BUY" else -1)
        legs.append(m.Leg("NIFTY", EXPIRY, kind, strike, qty, price=quotes[f"NFO:{sym}"]["last_price"]))
    return legs


def main(argv=None):
    ap = argparse.ArgumentParser()
    ap.add_argument("--capture", required=True)
    ap.add_argument("--notebook", required=True)
    args = ap.parse_args(argv)
    m = load_model(args.notebook)
    cap = json.load(open(args.capture))
    nifty = cap["quotes"]["NSE:NIFTY 50"]
    spot, prev_close = float(nifty["last_price"]), float(nifty["ohlc"]["close"])
    now = datetime.fromisoformat(cap["captured_at"]).replace(tzinfo=None)
    fut = cap["baskets"]["short_fut_calibration"]["response"]["final"]
    mkt = m.MarketSnapshot(now=now, spot=spot, prev_close=prev_close, psr_points=fut["span"] / LOT)

    print(f"captured {cap['captured_at']}  spot {spot:,.2f}  previous close {prev_close:,.2f}  "
          f"PSR {mkt.psr_points:,.2f} pts ({mkt.psr_points / prev_close:.2%} of previous close)\n")

    # D1, read straight off Kite: exposure per short lot / (rate x lot) is the notional Kite used.
    print("Exposure base Kite used (per short order, from the basket's per-order breakdown):")
    for name, b in cap["baskets"].items():
        if name == "short_fut_calibration":
            continue
        for o, r in zip(b["orders"], b["response"].get("orders") or []):
            if o["transaction_type"] != "SELL":
                continue
            strike = float(o["tradingsymbol"][len("NIFTY26DEC"):-2])
            otm = strike / prev_close - 1 if o["tradingsymbol"].endswith("CE") else 1 - strike / prev_close
            rate = 0.03 if otm > 0.10 else 0.02
            base = float(r.get("exposure", 0)) / (rate * o["quantity"])
            print(f"  {name:38s} {o['tradingsymbol']:20s} exposure {r.get('exposure', 0):>11,.2f}  "
                  f"rate {rate:.0%}  base {base:,.2f}")
    print()

    modes = {"prev_close": replace(m.CFG, exposure_notional="prev_close"),
             "fixed": replace(m.CFG, exposure_notional="fixed", exposure_notional_fixed=PUBLIC_FIXED_NOTIONAL),
             "spot": replace(m.CFG, exposure_notional="spot")}
    header = f"| basket | Kite SPAN | Kite exposure | Kite total |" + "".join(
        f" model {k} exposure | model {k} total | error {k} % |" for k in modes)
    print(header)
    print("|" + "---|" * (4 + 3 * len(modes)))
    worst = {k: [] for k in modes}
    for name, b in cap["baskets"].items():
        if name == "short_fut_calibration":
            continue
        fin = b["response"]["final"]
        kite_total = float(fin["span"]) + float(fin["exposure"]) + float(fin.get("additional", 0))
        legs = legs_from_orders(m, b["orders"], cap["quotes"])
        row = f"| {name} | {fin['span']:,.2f} | {fin['exposure']:,.2f} | {kite_total:,.2f} |"
        for k, cfg in modes.items():
            r = m.ZerodhaMarginCalculator(m.ScenarioSpanEngine(cfg), cfg).margin(legs, mkt, standalone=False)
            err = (r.blocked - kite_total) / kite_total * 100
            worst[k].append(err)
            row += f" {r.exposure:,.2f} | {r.blocked:,.2f} | {err:+.2f} |"
        print(row)
    print()
    for k, errs in worst.items():
        print(f"{k:10s}: worst |error| {max(abs(e) for e in errs):.2f}%, lowest {min(errs):+.2f}% "
              f"(negative = model below Kite)")


if __name__ == "__main__":
    main()
