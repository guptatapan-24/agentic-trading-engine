import struct
from datetime import datetime, timedelta, timezone
from decimal import Decimal as D

from broker.finflock.bars import TickBarAggregator, resample, window_start
from broker.finflock.ticker import KiteTicker, parse_binary, parse_packet

T0 = datetime(2026, 12, 1, 4, 30, 0, tzinfo=timezone.utc)


def full_packet(token, ltp_paise, *, last_qty=75, volume=1000, oi=5000, ts=T0, bids=(), asks=()):
    header = struct.pack(">I", token) + struct.pack(">10i", ltp_paise, last_qty, ltp_paise, volume, 0, 0,
                                                    ltp_paise, ltp_paise, ltp_paise, ltp_paise - 500)
    header += struct.pack(">5i", int(ts.timestamp()), oi, oi, oi, int(ts.timestamp()))
    depth = b""
    for levels in (bids, asks):
        padded = list(levels) + [(0, 0)] * (5 - len(levels))
        for price, quantity in padded:
            depth += struct.pack(">iih2x", quantity, price, 1 if quantity else 0)
    packet = header + depth
    assert len(packet) == 184
    return packet


def index_packet(token, ltp_paise, ts=T0):
    return struct.pack(">I", token) + struct.pack(">6i", ltp_paise, 0, 0, 0, ltp_paise - 1000, 0) + struct.pack(">i", int(ts.timestamp()))


def frame(*packets):
    body = struct.pack(">H", len(packets))
    for packet in packets:
        body += struct.pack(">H", len(packet)) + packet
    return body


def test_full_packet_with_depth():
    packet = full_packet(12345602, 10050, bids=[(10045, 150), (10040, 300)], asks=[(10055, 75)])
    quote = parse_packet(packet)
    assert quote.token == 12345602 and quote.last_price == D("100.50")
    assert quote.bids == [(D("100.45"), 150), (D("100.40"), 300)] and quote.asks == [(D("100.55"), 75)]
    assert quote.oi == 5000 and quote.volume == 1000 and quote.last_quantity == 75
    assert quote.exchange_time == T0


def test_frame_with_index_and_ltp_packets_and_heartbeat():
    ltp = struct.pack(">Ii", 408065, 150025)
    quotes = parse_binary(frame(index_packet(256265, 2600015), ltp))
    assert [(q.token, q.last_price) for q in quotes] == [(256265, D("26000.15")), (408065, D("1500.25"))]
    assert quotes[0].exchange_time == T0
    assert parse_binary(b"\x00") == []


def test_aggregator_builds_epoch_aligned_5s_bars():
    agg = TickBarAggregator(5, grace_seconds=1)
    assert agg.on_tick(1, D("100"), T0 + timedelta(seconds=1), 1000) == []
    assert agg.on_tick(1, D("102"), T0 + timedelta(seconds=2), 1075) == []
    assert agg.on_tick(1, D("99"), T0 + timedelta(seconds=4), 1150) == []
    closed = agg.on_tick(1, D("101"), T0 + timedelta(seconds=6), 1200)
    assert len(closed) == 1
    bar = closed[0]
    assert (bar.start, bar.open, bar.high, bar.low, bar.close, bar.volume) == (T0, D("100"), D("102"), D("99"), D("99"), D("150"))
    # A late tick for the closed window is dropped.
    assert agg.on_tick(1, D("500"), T0 + timedelta(seconds=3), 1300) == []
    assert agg.flush(T0 + timedelta(seconds=10)) == []
    flushed = agg.flush(T0 + timedelta(seconds=11))
    assert len(flushed) == 1 and flushed[0].start == T0 + timedelta(seconds=5) and flushed[0].volume == D("50")


def test_resample_minutes_to_epoch_hours():
    start = datetime(2026, 12, 1, 3, 45, tzinfo=timezone.utc)  # 09:15 IST
    candles = [(start + timedelta(minutes=i), D(100 + i), D(101 + i), D(99 + i), D(100 + i), D(10)) for i in range(30)]
    bars = resample(candles, 3600)
    # Epoch hour windows in IST start at :30: 09:15-09:30 is a partial first window.
    assert [b[0] for b in bars] == [datetime(2026, 12, 1, 3, 0, tzinfo=timezone.utc), datetime(2026, 12, 1, 4, 0, tzinfo=timezone.utc)]
    assert bars[0][5] == D(150) and bars[1][1] == D(115) and bars[1][4] == D(129)
    assert window_start(start, 900) == start


def test_adapter_turns_ticks_into_market_raw_events(settings):
    from broker.finflock_adapter import FinFlockBrokerAdapter
    adapter = FinFlockBrokerAdapter(credential_loader=lambda: None, clock=lambda: T0 + timedelta(seconds=30))
    adapter.subscriptions["s:7:1m"] = {"subscription_key": "sess:7:1m", "instrument_id": 7, "conid": 99, "symbol": "NIFTY50",
                                       "exchange": "NSE", "currency": "INR", "timeframe": "1m",
                                       "provider_generation": "gen-1", "_token": 256265}
    adapter._on_quotes(parse_binary(frame(index_packet(256265, 2600000, T0))))
    adapter._on_quotes(parse_binary(frame(index_packet(256265, 2600500, T0 + timedelta(seconds=5)))))
    events = adapter.drain_market_events()
    assert len(events) == 2  # the first closes on the next window, the second on flush
    event = events[0]
    assert event["provider"] == "KITE" and event["source"] == "kite_live" and event["market_data_type"] == "LIVE"
    assert event["processing_mode"] == "LIVE" and event["timeframe"] == "5s" and event["event_kind"] == "BAR"
    assert event["subscription_key"] == "sess:7:1m" and event["instrument_id"] == 7 and event["conid"] == 99
    assert event["window_start"] == T0.isoformat() and event["window_end"] == (T0 + timedelta(seconds=5)).isoformat()
    assert event["close"] == "26000" and event["provider_generation"] == "gen-1" and event["is_final"] is True
    assert len(event["source_event_id"]) == 64


class FakeSocket:
    def __init__(self, ticker):
        self.ticker, self.sent = ticker, []

    def send(self, text):
        self.sent.append(text)

    def run_forever(self, **kwargs):
        self.ticker._on_open(self)
        self.ticker._on_message(frame(full_packet(12345602, 10000)))
        self.ticker._stop.wait(5)

    def close(self):
        pass


def test_ticker_subscribes_in_full_mode_and_delivers_quotes():
    received, sockets = [], []

    def factory(ticker):
        sockets.append(FakeSocket(ticker))
        return sockets[-1]
    ticker = KiteTicker("key", "secret-token", received.extend, ws_factory=factory)
    ticker.subscribe([12345602, 256265])
    ticker.start()
    for _ in range(100):
        if received:
            break
        import time
        time.sleep(0.01)
    ticker.stop()
    assert received and received[0].last_price == D("100")
    import json
    messages = [json.loads(m) for m in sockets[0].sent]
    assert {"a": "subscribe", "v": [256265, 12345602]} in messages
    assert {"a": "mode", "v": ["full", [256265, 12345602]]} in messages
    assert "secret-token" not in repr(ticker.__dict__.get("last_error"))


def test_ticker_marks_403_as_auth_failure():
    ticker = KiteTicker("key", "tok", lambda q: None)
    ticker._on_error(Exception("Handshake status 403 Forbidden"))
    assert ticker.auth_failed and not ticker.running
