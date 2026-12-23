"""Minimal Kite Connect v3 REST client (plain `requests`).

Endpoints used (https://kite.trade/docs/connect/v3/):
  GET  /user/profile                                  token check
  GET  /instruments                                   instrument master (CSV)
  GET  /quote?i=EXCHANGE:TRADINGSYMBOL (<=500)         full quotes with depth and circuits
  GET  /instruments/historical/<token>/<interval>      candles
  POST /margins/basket?consider_positions=false        SPAN + exposure with spread benefit

Headers: `X-Kite-Version: 3`, `Authorization: token <api_key>:<access_token>`.
The access token is never logged or put in an exception message.
"""

import threading
import time
from datetime import datetime
from decimal import Decimal

API_ROOT = "https://api.kite.trade"
#: Documented per-endpoint limits: quote 1 req/s, historical 3 req/s, others 10 req/s.
RATE_LIMITS = {"quote": 1.0, "historical": 3.0, "default": 10.0}


class KiteError(RuntimeError):
    def __init__(self, message, *, status=None, error_type=""):
        super().__init__(message)
        self.status = status
        self.error_type = error_type


class KiteTokenError(KiteError):
    """The access token is missing, expired or revoked (TokenException / HTTP 403)."""


class RateLimiter:
    def __init__(self, per_second, clock=time.monotonic, sleep=time.sleep):
        self.interval = 1.0 / float(per_second)
        self.clock, self.sleep = clock, sleep
        self._next = 0.0
        self._lock = threading.Lock()

    def acquire(self):
        with self._lock:
            now = self.clock()
            wait = self._next - now
            if wait > 0:
                self.sleep(wait)
                now = self.clock()
            self._next = max(now, self._next) + self.interval


class KiteClient:
    def __init__(self, api_key, access_token, *, http=None, root=API_ROOT, timeout=10, sleep=time.sleep):
        if not api_key or not access_token:
            raise KiteTokenError("Kite login required")
        self.api_key = api_key
        self._access_token = access_token
        if http is None:
            import requests
            http = requests.Session()
        self.http = http
        self.root = root.rstrip("/")
        self.timeout = timeout
        self.limiters = {name: RateLimiter(rate, sleep=sleep) for name, rate in RATE_LIMITS.items()}

    def _headers(self):
        return {"X-Kite-Version": "3", "Authorization": f"token {self.api_key}:{self._access_token}"}

    def _request(self, method, path, *, limiter="default", params=None, json_body=None, raw=False, timeout=None):
        self.limiters[limiter].acquire()
        try:
            response = self.http.request(method, f"{self.root}{path}", params=params, json=json_body,
                                         headers=self._headers(), timeout=timeout or self.timeout)
        except Exception as exc:  # noqa: BLE001 -- transport errors carry no token
            raise KiteError(f"Kite request failed: {type(exc).__name__}") from None
        status = getattr(response, "status_code", 0)
        if raw and status == 200:
            return response.content
        try:
            body = response.json()
        except Exception:  # noqa: BLE001
            body = {}
        if status == 403 or body.get("error_type") == "TokenException":
            raise KiteTokenError(str(body.get("message") or "Kite session expired"), status=status,
                                 error_type="TokenException")
        if status != 200 or body.get("status") == "error":
            raise KiteError(str(body.get("message") or f"Kite HTTP {status}"), status=status,
                            error_type=str(body.get("error_type") or ""))
        return body.get("data")

    # --- endpoints ----------------------------------------------------------
    def profile(self):
        return self._request("GET", "/user/profile")

    def instruments_csv(self):
        content = self._request("GET", "/instruments", raw=True, timeout=60)
        return content.decode("utf-8") if isinstance(content, bytes) else str(content)

    def quote(self, keys):
        keys = list(dict.fromkeys(keys))
        result = {}
        for start in range(0, len(keys), 500):
            data = self._request("GET", "/quote", limiter="quote", params=[("i", key) for key in keys[start:start + 500]])
            result.update(data or {})
        return result

    def historical(self, token, interval, start, end, *, oi=False, continuous=False):
        params = {"from": start.strftime("%Y-%m-%d %H:%M:%S"), "to": end.strftime("%Y-%m-%d %H:%M:%S"),
                  "continuous": 1 if continuous else 0, "oi": 1 if oi else 0}
        data = self._request("GET", f"/instruments/historical/{int(token)}/{interval}", limiter="historical",
                             params=params, timeout=30)
        candles = []
        for row in (data or {}).get("candles") or []:
            stamp = parse_kite_time(row[0])
            candles.append((stamp, Decimal(str(row[1])), Decimal(str(row[2])), Decimal(str(row[3])),
                            Decimal(str(row[4])), Decimal(str(row[5] or 0))))
        return candles

    def basket_margins(self, orders, *, consider_positions=False):
        params = {"consider_positions": "true" if consider_positions else "false"}
        return self._request("POST", "/margins/basket", params=params, json_body=list(orders))


def parse_kite_time(value):
    """Kite timestamps: '2017-12-15T09:15:00+0530' (historical) or '2021-06-08 15:45:56' (IST, quotes)."""
    from .market_calendar import IST
    if isinstance(value, datetime):
        return value if value.tzinfo else value.replace(tzinfo=IST)
    text = str(value).strip().replace(" ", "T")
    if len(text) >= 5 and text[-5] in "+-" and text[-3] != ":":
        text = f"{text[:-2]}:{text[-2:]}"
    parsed = datetime.fromisoformat(text)
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=IST)
