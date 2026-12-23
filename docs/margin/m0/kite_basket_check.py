"""Phase M0: capture Zerodha's own basket margins for the notebook's section 11 baskets.

Read-only: calls GET /quote and POST /margins/basket?consider_positions=false. Places no order.
Standard library only. Credentials are read from the environment or asked for with a hidden prompt;
they are never printed or written to the output file.

With today's access token (KITE_API_KEY, KITE_ACCESS_TOKEN):

    python3 docs/margin/m0/kite_basket_check.py \
        --out gateway/finflock_broker/tests/fixtures/kite_margins_basket_<YYYYMMDD>.json

Without one (--request-token): open https://kite.zerodha.com/connect/login?v=3&api_key=<KITE_API_KEY>, log in,
copy request_token from the callback URL Kite redirects to (the app then shows INVALID_STATE, which is expected),
and run within a few minutes. It asks for the API key, API secret and request token, exchanges them for an
access token in memory (POST /session/token) and goes straight on to the capture.
"""

import argparse
import getpass
import hashlib
import json
import os
import sys
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone

ROOT = "https://api.kite.trade"
IST = timezone(timedelta(hours=5, minutes=30))
LOT = 65
MONTHLY = "NIFTY26DEC"  # 29 Dec 2026 monthly expiry, as in the notebook

# Same strikes as the notebook's section 11. Signed lots: + buy, - sell. Hedges are sent first.
BASKETS = {
    "short_ce_25500": [("25500CE", -1)],
    "bear_call_25600_25700": [("25700CE", +1), ("25600CE", -1)],
    "iron_condor_25100_25200_25700_25800": [("25800CE", +1), ("25100PE", +1), ("25700CE", -1), ("25200PE", -1)],
    "short_strangle_25100_25800": [("25800CE", -1), ("25100PE", -1)],
}
# Calibration only: one short futures lot gives the price scan range in points (futures SPAN / lot size).
CALIBRATION = {"short_fut_calibration": [("FUT", -1)]}


def symbol(suffix):
    return f"{MONTHLY}{suffix}"


def orders_for(legs):
    legs = sorted(legs, key=lambda leg: 0 if leg[1] > 0 else 1)
    return [{"exchange": "NFO", "tradingsymbol": symbol(sfx), "transaction_type": "BUY" if lots > 0 else "SELL",
             "variety": "regular", "product": "NRML", "order_type": "MARKET", "quantity": abs(lots) * LOT,
             "price": 0, "trigger_price": 0} for sfx, lots in legs]


class Kite:
    def __init__(self, api_key, token, opener=urllib.request.urlopen):
        self._auth = f"token {api_key}:{token}"
        self._open = opener

    def call(self, method, path, params=None, body=None, form=None):
        url = f"{ROOT}{path}"
        if params:
            url += "?" + urllib.parse.urlencode(params, doseq=True)
        headers = {"X-Kite-Version": "3"}
        if form is not None:
            data = urllib.parse.urlencode(form).encode()
            headers["Content-Type"] = "application/x-www-form-urlencoded"
        else:
            data = json.dumps(body).encode() if body is not None else None
            headers.update({"Authorization": self._auth, "Content-Type": "application/json"})
        req = urllib.request.Request(url, data=data, method=method, headers=headers)
        try:
            with self._open(req, timeout=20) as resp:
                payload = json.loads(resp.read().decode())
        except urllib.error.HTTPError as exc:  # message only; the request headers are never shown
            try:
                payload = json.loads(exc.read().decode())
            except Exception:  # noqa: BLE001
                payload = {}
            raise SystemExit(f"Kite {method} {path} failed: HTTP {exc.code} {payload.get('error_type', '')} "
                             f"{payload.get('message', '')}".strip()) from None
        if payload.get("status") != "success":
            raise SystemExit(f"Kite {method} {path} failed: {payload.get('error_type')} {payload.get('message')}")
        return payload["data"]


def exchange_request_token(api_key, api_secret, request_token, opener=urllib.request.urlopen):
    """POST /session/token, as apps/broker_gateway/zerodha.py does. Returns the access token, never shown."""
    checksum = hashlib.sha256(f"{api_key}{request_token}{api_secret}".encode()).hexdigest()
    data = Kite(api_key, "", opener=opener).call(
        "POST", "/session/token", form={"api_key": api_key, "request_token": request_token, "checksum": checksum})
    token = str((data or {}).get("access_token") or "")
    if not token:
        raise SystemExit("Kite returned no access token")
    return token


def capture(kite):
    symbols = sorted({symbol(sfx) for legs in {**BASKETS, **CALIBRATION}.values() for sfx, _ in legs})
    keys = ["NSE:NIFTY 50"] + [f"NFO:{s}" for s in symbols]
    quotes = kite.call("GET", "/quote", params=[("i", k) for k in keys])
    missing = [k for k in keys if k not in quotes]
    if missing:
        raise SystemExit(f"Kite has no quote for {missing}: check the tradingsymbols before trusting the margins")
    keep = ("instrument_token", "timestamp", "last_trade_time", "last_price", "ohlc", "net_change", "oi")
    out = {"captured_at": datetime.now(IST).isoformat(timespec="seconds"),
           "request": {"endpoint": "POST /margins/basket", "consider_positions": False, "lot_size": LOT},
           "quotes": {k: {f: quotes[k].get(f) for f in keep} for k in keys}, "baskets": {}}
    for name, legs in {**BASKETS, **CALIBRATION}.items():
        orders = orders_for(legs)
        data = kite.call("POST", "/margins/basket", params={"consider_positions": "false"}, body=orders)
        out["baskets"][name] = {"orders": orders, "response": data}
        final = data.get("final") or {}
        print(f"{name:40s} span {final.get('span', 0):>12,.2f}  exposure {final.get('exposure', 0):>11,.2f}  "
              f"additional {final.get('additional', 0):>9,.2f}  total {final.get('total', 0):>12,.2f}")
    return out


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--out", required=True, help="where to write the JSON capture")
    ap.add_argument("--request-token", action="store_true",
                    help="log in with a fresh request_token instead of an access token (see the module docstring)")
    args = ap.parse_args(argv)
    api_key = (os.environ.get("KITE_API_KEY") or getpass.getpass("Kite API key (hidden): ")).strip()
    secrets = [api_key]
    if args.request_token:
        api_secret = (os.environ.get("KITE_API_SECRET") or getpass.getpass("Kite API secret (hidden): ")).strip()
        request_token = getpass.getpass("request_token from the callback URL (hidden): ").strip()
        token = exchange_request_token(api_key, api_secret, request_token)
        secrets += [api_secret, request_token]
    else:
        token = (os.environ.get("KITE_ACCESS_TOKEN") or getpass.getpass("Kite access token (hidden): ")).strip()
    secrets.append(token)
    out = capture(Kite(api_key, token))
    text = json.dumps(out, indent=1, sort_keys=True)
    if any(s and s in text for s in secrets):  # belt and braces: never store credentials
        raise SystemExit("refusing to write: a credential appeared in the capture")
    os.makedirs(os.path.dirname(os.path.abspath(args.out)), exist_ok=True)
    with open(args.out, "w") as fh:
        fh.write(text + "\n")
    print(f"written {args.out}")


if __name__ == "__main__":
    sys.exit(main())
