"""Index spot bars for the nightly ingestion, fetched through the Backend's read-only relay instead of a direct IBKR API
connection (the IB Gateway child only publishes HTTP). Drop-in replacement for `nfo_pipeline.ibkr.ReadOnlyIBKRClient`,
installed by run_nightly.py at runtime; `nfo_pipeline` itself is not edited.

Guardrails enforced here in code (the Backend relay enforces them again on its side):
  * never call outside the idle window 16:30-08:30 IST (the strategy trades 09:00-16:00 IST) -> OutsideWindow
  * the five index requests go strictly one at a time, SPACING seconds apart, each with its own timeout
  * a failed request is retried ONCE after RETRY_WAIT seconds; if that fails too, the adapter halts and sends nothing more
  * every reply is checked before anything is downloaded or written: right index, right contract, non-empty, every bar on the
    session date, enough bars, sane prices. Any doubt -> SpotDataInvalid
  * the service token is only ever placed in the Authorization header; it is never logged or put in an exception message
"""
from __future__ import annotations

import re
import threading
import time as _time
from datetime import date, datetime, time, timedelta
from zoneinfo import ZoneInfo

import pandas as pd
import requests

IST = ZoneInfo("Asia/Kolkata")
WINDOW_OPENS, WINDOW_CLOSES = time(16, 30), time(8, 30)
# Same pinned identities as nfo_pipeline.ibkr.INDEX_REQUESTS (checked against the relay's reply on every request).
INDEXES = {
    "NIFTY": (51497778, "NIFTY50"), "BANKNIFTY": (56994300, "BANKNIFTY"), "FINNIFTY": (468436436, "NSEFIN"),
    "MIDCPNIFTY": (657342268, "MIDCAPSEL"), "NIFTYNXT50": (279064251, "NIFTYNXT50"),
}
CANARY_FIRST = ("NIFTY", "BANKNIFTY", "FINNIFTY", "MIDCPNIFTY", "NIFTYNXT50")
RETRYABLE_CODES = {"TOO_SOON", "BUSY", "GATEWAY_TIMEOUT", "GATEWAY_UNAVAILABLE", "THROTTLE_UNAVAILABLE", "GATEWAY_COMMAND_FAILED"}


class SpotError(RuntimeError):
    code = "spot_error"


class OutsideWindow(SpotError):
    code = "outside_window"


class SpotUnavailable(SpotError):
    """Infrastructure: relay, gateway or session not answering. Retrying later is safe."""
    code = "spot_unavailable"


class SpotDataInvalid(SpotError):
    """The reply cannot be trusted (empty, wrong date, wrong contract...). Nothing is ingested."""
    code = "spot_invalid"


_BEARER = re.compile(r"(?i)bearer\s+\S+")


def in_window(now: datetime) -> bool:
    local = now.astimezone(IST).time()
    return local >= WINDOW_OPENS or local < WINDOW_CLOSES


def validate_bars(underlying: str, session_date: date, reply: dict, min_bars: int) -> list[dict]:
    """Strict, before-anything-is-written checks. Returns the parsed bars (UTC datetimes and floats)."""
    conid, symbol = INDEXES[underlying]
    if reply.get("underlying") != underlying or int(reply.get("conid") or 0) != conid or str(reply.get("symbol", "")).upper() != symbol.upper():
        raise SpotDataInvalid(f"{underlying}: the reply is for a different contract")
    if str(reply.get("session_date")) != session_date.isoformat():
        raise SpotDataInvalid(f"{underlying}: the reply is for a different session date")
    raw = reply.get("bars") or []
    if not raw:
        raise SpotDataInvalid(f"{underlying}: no bars returned for {session_date}")
    parsed = []
    for bar in raw:
        try:
            stamp = datetime.fromisoformat(str(bar["observed_at"]).replace("Z", "+00:00"))
            values = {name: float(bar[name]) for name in ("open", "high", "low", "close")}
            volume = float(bar.get("volume") or 0)
        except (KeyError, ValueError, TypeError):
            raise SpotDataInvalid(f"{underlying}: a bar is malformed") from None
        if stamp.tzinfo is None:
            raise SpotDataInvalid(f"{underlying}: a bar timestamp has no time zone")
        if stamp.astimezone(IST).date() != session_date:
            raise SpotDataInvalid(f"{underlying}: a bar falls outside session date {session_date}")
        if min(values.values()) <= 0 or values["high"] < values["low"]:
            raise SpotDataInvalid(f"{underlying}: a bar has non-positive or inconsistent prices")
        parsed.append({"observed_at": stamp, **values, "volume": volume})
    if len(parsed) < min_bars:
        raise SpotDataInvalid(f"{underlying}: only {len(parsed)} bars, expected at least {min_bars}")
    return parsed


def to_frame(underlying: str, bars: list[dict]) -> pd.DataFrame:
    """Same columns and types as ReadOnlyIBKRClient.historical_index returns."""
    frame = pd.DataFrame(bars)
    frame["observed_at"] = pd.to_datetime(frame["observed_at"], utc=True).dt.tz_convert(IST).dt.floor("min")
    frame["underlying"] = underlying
    frame["ibkr_con_id"] = INDEXES[underlying][0]
    return frame[["observed_at", "underlying", "open", "high", "low", "close", "volume", "ibkr_con_id"]].drop_duplicates("observed_at", keep="last")


class GatewaySpotClient:
    """Duck-types ReadOnlyIBKRClient for NFOIndexIngestion (connect_ready, resolve_index, historical_index, close)."""

    def __init__(self, *, url, token, run_id, spacing=7.0, retry_wait=60.0, request_timeout=75.0, min_bars=300,
                 clock=lambda: datetime.now(IST), sleep=_time.sleep, http=None, log=print):
        if not url or not token:
            raise SpotUnavailable("SPOT_PROXY_URL and SPOT_PROXY_TOKEN must be set")
        self._url, self._token, self.run_id = url, token, run_id
        self.spacing, self.retry_wait, self.request_timeout, self.min_bars = spacing, retry_wait, request_timeout, min_bars
        self._clock, self._sleep, self._http, self._log = clock, sleep, http or requests.Session(), log
        self._lock = threading.Lock()   # the pipeline calls historical_index from 5 threads: serialize them
        self._cache: dict[tuple[str, date], pd.DataFrame] = {}
        self._halted: SpotError | None = None
        self._last_request_at: float | None = None
        self.requests_sent = 0

    # -- the ReadOnlyIBKRClient surface the pipeline uses --------------------------------------
    def connect_ready(self, host, port, client_id, timeout):
        self._assert_window()   # no network here: the first real request is the connectivity check

    def resolve_index(self, underlying, timeout=None):
        conid, symbol = INDEXES[underlying]
        return {"con_id": conid, "symbol": symbol, "sec_type": "IND", "exchange": "NSE", "currency": "INR"}

    def historical_index(self, underlying, session_date, timeout=None):
        cached = self._cache.get((underlying, session_date))
        return cached if cached is not None else self._fetch(underlying, session_date)

    def close(self):
        pass

    # -- fetching ---------------------------------------------------------------------------------
    def prefetch(self, session_date: date):
        """Fetch and validate all five underlyings (NIFTY first as a canary) BEFORE anything is downloaded or written."""
        for underlying in CANARY_FIRST:
            self._fetch(underlying, session_date)

    def _assert_window(self):
        if not in_window(self._clock()):
            raise OutsideWindow("Spot requests are only allowed 16:30-08:30 IST (the strategy trades 09:00-16:00 IST)")

    def _fetch(self, underlying, session_date):
        with self._lock:
            if (underlying, session_date) in self._cache:
                return self._cache[(underlying, session_date)]
            if self._halted:
                raise self._halted
            try:
                frame = to_frame(underlying, validate_bars(underlying, session_date, self._ask_with_retry(underlying, session_date),
                                                           self.min_bars))
            except SpotError as exc:
                self._halted = exc   # after any failure no further request is sent in this run
                raise
            self._cache[(underlying, session_date)] = frame
            return frame

    def _ask_with_retry(self, underlying, session_date):
        for attempt in (1, 2):
            self._assert_window()
            self._respect_spacing()
            try:
                return self._ask(underlying, session_date, attempt)
            except SpotUnavailable as exc:
                if attempt == 2 or not getattr(exc, "retryable", True):
                    raise
                self._log(f"{underlying}: {exc}; retrying once in {self.retry_wait:g}s")
                self._sleep(self.retry_wait)

    def _scrub(self, text: str) -> str:
        """The token must never reach an exception message or a log line, even if a server echoed it back."""
        return _BEARER.sub("Bearer [REDACTED]", text.replace(self._token, "[REDACTED]"))

    def _respect_spacing(self):
        if self._last_request_at is not None:
            wait = self.spacing - (_time.monotonic() - self._last_request_at)
            if wait > 0:
                self._sleep(wait)

    def _ask(self, underlying, session_date, attempt):
        body = {"underlying": underlying, "session_date": session_date.isoformat(), "run_id": self.run_id, "attempt": attempt}
        self._last_request_at = _time.monotonic()
        self.requests_sent += 1
        try:
            reply = self._http.post(self._url, json=body, headers={"Authorization": f"Bearer {self._token}"}, timeout=(10, self.request_timeout))
        except requests.RequestException as exc:
            raise SpotUnavailable(f"{underlying}: the spot relay is unreachable ({type(exc).__name__})") from None
        try:
            payload = reply.json()
        except ValueError:
            payload = {}
        if reply.status_code == 200 and payload.get("ok"):
            return payload["data"]
        error = payload.get("error") or {}
        code, message = str(error.get("code", f"HTTP_{reply.status_code}")), self._scrub(str(error.get("message", ""))[:200])
        if code == "OUTSIDE_WINDOW":
            raise OutsideWindow(message or "outside the idle window")
        failure = SpotUnavailable(f"{underlying}: {code}: {message}" if message else f"{underlying}: {code}")
        failure.retryable = code in RETRYABLE_CODES or (not error and reply.status_code in (502, 503, 504))
        if code == "WRONG_CONTRACT":
            raise SpotDataInvalid(f"{underlying}: {code}: {message}")
        raise failure


def audit_gateway_adapter(client) -> int:
    """Stands in for nfo_pipeline.ibkr.audit_api_surface: this adapter has no order, account or subscription method at all."""
    forbidden = [name for name in dir(client)
                 if name.startswith(("req", "cancel", "place", "exercise", "replace", "subscribe")) and callable(getattr(client, name))]
    if forbidden:
        raise SpotError(f"Unsafe methods present on the spot adapter: {forbidden}")
    return 1
