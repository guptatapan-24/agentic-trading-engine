"""Kite WebSocket ticker (wss://ws.kite.trade): binary packet parser and a reconnecting client thread.

Binary frame: int16 packet count, then per packet an int16 length and the
packet. All integers are big-endian. Packet sizes: 8 (ltp), 28 (index quote),
32 (index full), 44 (quote), 184 (full, with 5-level depth). Prices are in
paise (divide by 100); currency segments use other divisors. A 1-byte frame is
a heartbeat. Text frames are JSON {"type": "order"|"error"|"message", "data": ...}.
"""

import json
import logging
import struct
import threading
import time
from datetime import datetime, timezone
from decimal import Decimal

from .quotes import Quote

logger = logging.getLogger(__name__)

TICKER_URL = "wss://ws.kite.trade"
SEGMENT_CDS, SEGMENT_BCD, SEGMENT_INDICES = 3, 6, 9


def price_divisor(token):
    segment = int(token) & 0xFF
    if segment == SEGMENT_CDS:
        return Decimal(10_000_000)
    if segment == SEGMENT_BCD:
        return Decimal(10_000)
    return Decimal(100)


def _ints(packet, start, end):
    count = (end - start) // 4
    return struct.unpack(f">{count}i", packet[start:end])


def _stamp(value):
    return datetime.fromtimestamp(int(value), tz=timezone.utc) if value and value > 0 else None


def parse_packet(packet, received_at=None):
    received_at = received_at or datetime.now(timezone.utc)
    if len(packet) < 8:
        return None
    token = struct.unpack(">I", packet[0:4])[0]
    divisor = price_divisor(token)

    def px(value):
        return Decimal(value) / divisor

    length = len(packet)
    if length == 8:
        (ltp,) = _ints(packet, 4, 8)
        return Quote(token=token, last_price=px(ltp), received_at=received_at)
    if length in (28, 32):
        ltp, high, low, open_, close, _change = _ints(packet, 4, 28)
        exchange_time = _stamp(_ints(packet, 28, 32)[0]) if length == 32 else None
        return Quote(token=token, last_price=px(ltp), close=px(close), exchange_time=exchange_time,
                     received_at=received_at)
    if length in (44, 184):
        ltp, last_qty, _avg, volume, _buy_qty, _sell_qty, _open, _high, _low, close = _ints(packet, 4, 44)
        quote = Quote(token=token, last_price=px(ltp), last_quantity=last_qty, volume=volume, close=px(close),
                      received_at=received_at)
        if length == 184:
            _ltt, oi, _oi_high, _oi_low, exchange_ts = _ints(packet, 44, 64)
            quote.oi = oi
            quote.exchange_time = _stamp(exchange_ts)
            bids, asks = [], []
            for index in range(10):
                offset = 64 + index * 12
                quantity, price = struct.unpack(">ii", packet[offset:offset + 8])
                if quantity > 0 and price > 0:
                    (bids if index < 5 else asks).append((px(price), quantity))
            quote.bids, quote.asks = bids, asks
        return quote
    return None


def parse_binary(message, received_at=None):
    if len(message) < 2:
        return []  # heartbeat
    received_at = received_at or datetime.now(timezone.utc)
    count = struct.unpack(">H", message[0:2])[0]
    offset, quotes = 2, []
    for _ in range(count):
        if offset + 2 > len(message):
            break
        size = struct.unpack(">H", message[offset:offset + 2])[0]
        packet = message[offset + 2:offset + 2 + size]
        offset += 2 + size
        quote = parse_packet(packet, received_at)
        if quote is not None:
            quotes.append(quote)
    return quotes


class KiteTicker:
    """One reconnecting WebSocket connection in a daemon thread.

    `on_quotes(list[Quote])` runs on the ticker thread. A handshake refused
    with 403 marks the token rejected (`auth_failed`), which the adapter treats
    as an expired login. The access token is passed only in the connect URL and
    never logged.
    """

    def __init__(self, api_key, access_token, on_quotes, *, url=TICKER_URL, ws_factory=None, max_backoff=30):
        self.api_key, self._access_token = api_key, access_token
        self.on_quotes = on_quotes
        self.url = url
        self.ws_factory = ws_factory
        self.max_backoff = max_backoff
        self._tokens = set()
        self._lock = threading.Lock()
        self._stop = threading.Event()
        self._thread = None
        self._ws = None
        self.connected = False
        self.auth_failed = False
        self.last_message_at = None
        self.last_error = ""

    # --- subscription -------------------------------------------------------
    def subscribe(self, tokens):
        tokens = {int(token) for token in tokens} - {0}
        with self._lock:
            new = tokens - self._tokens
            self._tokens |= tokens
        if new and self.connected:
            self._send_subscription(sorted(new))
        return new

    def unsubscribe(self, tokens):
        tokens = {int(token) for token in tokens}
        with self._lock:
            gone = tokens & self._tokens
            self._tokens -= gone
        if gone and self.connected:
            self._send({"a": "unsubscribe", "v": sorted(gone)})

    @property
    def tokens(self):
        with self._lock:
            return set(self._tokens)

    def _send(self, message):
        try:
            if self._ws is not None:
                self._ws.send(json.dumps(message))
        except Exception as exc:  # noqa: BLE001 -- the reconnect path resubscribes
            self.last_error = type(exc).__name__

    def _send_subscription(self, tokens):
        for start in range(0, len(tokens), 500):
            chunk = tokens[start:start + 500]
            self._send({"a": "subscribe", "v": chunk})
            self._send({"a": "mode", "v": ["full", chunk]})

    # --- lifecycle ----------------------------------------------------------
    def start(self):
        if self._thread and self._thread.is_alive():
            return
        self._stop.clear()
        self._thread = threading.Thread(target=self._run, name="kite-ticker", daemon=True)
        self._thread.start()

    def stop(self):
        self._stop.set()
        try:
            if self._ws is not None:
                self._ws.close()
        except Exception:  # noqa: BLE001
            pass
        if self._thread:
            self._thread.join(timeout=5)
        self.connected = False

    @property
    def running(self):
        return bool(self._thread and self._thread.is_alive()) and not self.auth_failed

    def _connect_url(self):
        return f"{self.url}?api_key={self.api_key}&access_token={self._access_token}"

    def _make_app(self):
        if self.ws_factory is not None:
            return self.ws_factory(self)
        import websocket
        return websocket.WebSocketApp(
            self._connect_url(),
            header={"X-Kite-Version": "3"},
            on_open=lambda ws: self._on_open(ws),
            on_message=lambda ws, message: self._on_message(message),
            on_error=lambda ws, error: self._on_error(error),
            on_close=lambda ws, code, reason: self._on_close(),
        )

    def _run(self):
        backoff = 1
        while not self._stop.is_set() and not self.auth_failed:
            try:
                self._ws = self._make_app()
                self._ws.run_forever(ping_interval=20, ping_timeout=10)
            except Exception as exc:  # noqa: BLE001
                self._on_error(exc)
            self.connected = False
            if self._stop.is_set() or self.auth_failed:
                break
            self._stop.wait(backoff)
            backoff = min(backoff * 2, self.max_backoff)

    def _on_open(self, ws):
        self._ws = ws
        self.connected = True
        self.last_error = ""
        tokens = sorted(self.tokens)
        if tokens:
            self._send_subscription(tokens)

    def _on_message(self, message):
        self.last_message_at = time.monotonic()
        if isinstance(message, (bytes, bytearray)):
            quotes = parse_binary(bytes(message))
            if quotes:
                try:
                    self.on_quotes(quotes)
                except Exception:  # noqa: BLE001 -- never kill the socket thread
                    logger.exception("finflock ticker quote handler failed")
            return
        try:
            body = json.loads(message)
        except (TypeError, ValueError):
            return
        if body.get("type") == "error":
            self.last_error = str(body.get("data") or "")[:300]

    def _on_error(self, error):
        text = str(error)
        status = getattr(error, "status_code", None)
        if status == 403 or "403" in text.split(":")[0] or "Handshake status 403" in text:
            self.auth_failed = True
        # The URL carries the access token: report only the error class.
        self.last_error = type(error).__name__
        self.connected = False

    def _on_close(self):
        self.connected = False
