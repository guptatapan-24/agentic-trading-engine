"""Kite REST client and the FinFlock adapter against a fake Kite (no network)."""

import json
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal as D
from urllib.parse import urlparse

import pytest

from broker.finflock import black76
from broker.finflock import market_calendar as cal
from broker.finflock.conids import kite_conid
from broker.finflock.kite_client import KiteClient, KiteError, KiteTokenError
from broker.finflock.market import fetch_candles
from broker.finflock_adapter import FinFlockBrokerAdapter, WaitingForLogin

from .conftest import OPEN_TIME, Clock
from .test_instruments import CSV

SIGMA, FUTURE = 0.13, 26100.0


class Response:
    def __init__(self, status, body=None, content=None):
        self.status_code, self._body, self.content = status, body, content

    def json(self):
        if self._body is None:
            raise ValueError("no json")
        return self._body


def option_premium(strike, is_call, now=OPEN_TIME):
    years = black76.years_between(now, cal.expiry_close(date(2026, 12, 29)))
    return round(black76.black76_price(FUTURE, strike, years, 0.065, SIGMA, is_call), 2)


class FakeKite:
    def __init__(self):
        self.calls = []
        self.token_valid = True
        self.basket_response = {"initial": {}, "final": {"span": "90000", "exposure": "25000", "additional": "0",
                                                         "option_premium": "0", "total": "115000"}, "orders": []}

    def quote_row(self, key):
        if key == "NSE:NIFTY 50":
            return {"instrument_token": 256265, "last_price": 26000.0, "ohlc": {"close": 25900}}
        if key == "NFO:NIFTY26DECFUT":
            return {"instrument_token": 13245602, "last_price": FUTURE, "volume": 1000, "oi": 10,
                    "depth": {"buy": [{"price": FUTURE, "quantity": 65}], "sell": [{"price": FUTURE, "quantity": 65}]},
                    "lower_circuit_limit": 20000, "upper_circuit_limit": 30000}
        if key.startswith("NFO:NIFTY26DEC2"):
            strike = float(key[len("NFO:NIFTY26DEC"):-2])
            price = option_premium(strike, key.endswith("CE"))
            return {"instrument_token": 1, "last_price": price, "last_quantity": 65, "volume": 4200, "oi": 125000,
                    "depth": {"buy": [{"price": price, "quantity": 650, "orders": 3}],
                              "sell": [{"price": price, "quantity": 650, "orders": 2}]},
                    "lower_circuit_limit": 0.05, "upper_circuit_limit": 2000, "timestamp": "2026-12-01 10:00:00"}
        if key == "NSE:INFY":
            return {"instrument_token": 408065, "last_price": 1500, "depth": {"buy": [{"price": 1499.5, "quantity": 100}],
                    "sell": [{"price": 1500, "quantity": 100}]}, "lower_circuit_limit": 1350, "upper_circuit_limit": 1650}
        return None

    def request(self, method, url, params=None, json=None, headers=None, timeout=None):
        path = urlparse(url).path
        self.calls.append((method, path, params, json, headers))
        assert headers["X-Kite-Version"] == "3"
        if not self.token_valid:
            return Response(403, {"status": "error", "error_type": "TokenException", "message": "Token is invalid or has expired."})
        if path == "/user/profile":
            return Response(200, {"status": "success", "data": {"user_id": "AB1234"}})
        if path == "/instruments":
            return Response(200, content=CSV.encode())
        if path == "/quote":
            keys = [value for name, value in params if name == "i"]
            return Response(200, {"status": "success", "data": {k: self.quote_row(k) for k in keys if self.quote_row(k)}})
        if path.startswith("/instruments/historical/"):
            start = datetime.strptime(params["from"], "%Y-%m-%d %H:%M:%S")
            end = datetime.strptime(params["to"], "%Y-%m-%d %H:%M:%S")
            step = {"minute": 1, "5minute": 5, "15minute": 15}.get(path.rsplit("/", 1)[-1], 375)
            candles, day = [], start.date()
            while day <= end.date():
                if day.weekday() < 5:
                    for minute in range(0, 375, step):
                        stamp = datetime(day.year, day.month, day.day, 9, 15) + timedelta(minutes=minute)
                        if start <= stamp <= end:
                            candles.append([stamp.strftime("%Y-%m-%dT%H:%M:%S+0530"), 100, 101, 99, 100.5, 10])
                day += timedelta(days=1)
            return Response(200, {"status": "success", "data": {"candles": candles}})
        if path == "/margins/basket":
            return Response(200, {"status": "success", "data": self.basket_response})
        return Response(404, {"status": "error", "message": "not found"})


@dataclass
class Cred:
    api_key: str = "kiteapikey1"
    access_token: str = "secret-access-token"
    user_id: str = "AB1234"
    expires_at: datetime = OPEN_TIME + timedelta(hours=20)
    version: int = 1

    def valid(self, now=None):
        return (now or OPEN_TIME) < self.expires_at


class FakeTicker:
    def __init__(self):
        self.tokens, self.running, self.auth_failed, self.started = set(), False, False, False

    def subscribe(self, tokens):
        self.tokens |= {int(t) for t in tokens}

    def unsubscribe(self, tokens):
        self.tokens -= {int(t) for t in tokens}

    def start(self):
        self.running = self.started = True

    def stop(self):
        self.running = False


@pytest.fixture
def kite():
    return FakeKite()


@pytest.fixture
def connected(kite, db, tmp_path, monkeypatch):
    monkeypatch.setenv("FINFLOCK_CACHE_DIR", str(tmp_path))
    clock = Clock()
    ticker = FakeTicker()
    holder = {"cred": Cred()}
    adapter = FinFlockBrokerAdapter(
        client_factory=lambda key, token: KiteClient(key, token, http=kite, sleep=lambda s: None),
        ticker_factory=lambda key, token, callback: ticker, credential_loader=lambda: holder["cred"], clock=clock)
    adapter.connect()
    adapter.test_ticker, adapter.test_clock, adapter.test_holder = ticker, clock, holder
    return adapter


def test_client_headers_and_token_errors(kite):
    client = KiteClient("kiteapikey1", "secret-access-token", http=kite, sleep=lambda s: None)
    client.profile()
    assert kite.calls[-1][4]["Authorization"] == "token kiteapikey1:secret-access-token"
    kite.token_valid = False
    with pytest.raises(KiteTokenError) as info:
        client.profile()
    assert "secret-access-token" not in str(info.value)
    with pytest.raises(KiteTokenError):
        KiteClient("", "", http=kite)


def test_transport_errors_never_echo_the_token():
    class Broken:
        def request(self, *args, **kwargs):
            raise ConnectionError("https://api.kite.trade/?access_token=secret-access-token refused")
    with pytest.raises(KiteError) as info:
        KiteClient("k", "secret-access-token", http=Broken(), sleep=lambda s: None).profile()
    assert "secret-access-token" not in str(info.value)


def test_historical_chunks_and_resamples(kite):
    client = KiteClient("kiteapikey1", "tok", http=kite, sleep=lambda s: None)
    from broker.finflock.instruments import InstrumentMaster, parse_master_csv
    inst = InstrumentMaster(parse_master_csv(CSV)).by_token[256265]
    end = OPEN_TIME
    rows = fetch_candles(client, inst, 3600, end - timedelta(days=130), end, now=end)
    historical = [c for c in kite.calls if c[1].startswith("/instruments/historical/256265/minute")]
    assert len(historical) == 3  # 60-day chunks
    assert all(row[0].minute == 0 and row[0].second == 0 for row in rows)
    assert all(row[0] + timedelta(hours=1) <= end for row in rows)
    # Epoch-aligned hour windows: 7 per IST session (first one 09:15-09:30).
    day = [r for r in rows if r[0].date() == date(2026, 11, 30)]
    assert len(day) == 7 and day[0][5] == D(150)


def test_connect_requires_a_valid_login(db, kite):
    adapter = FinFlockBrokerAdapter(client_factory=lambda k, t: KiteClient(k, t, http=kite), credential_loader=lambda: None)
    with pytest.raises(WaitingForLogin):
        adapter.connect()
    kite.token_valid = False
    adapter = FinFlockBrokerAdapter(client_factory=lambda k, t: KiteClient(k, t, http=kite, sleep=lambda s: None),
                                    credential_loader=lambda: Cred())
    with pytest.raises(WaitingForLogin):
        adapter.connect()


def test_connected_adapter_contract_calls(connected):
    assert connected.is_connected() and connected.test_ticker.started
    assert connected.account_id == "FFP-AB1234"
    nifty = connected.qualify_contract({"symbol": "NIFTY50", "asset_class": "IND", "exchange": "NSE"})
    assert nifty["conid"] == kite_conid("NSE", "NIFTY 50") and nifty["qualified"] is True
    chain = connected.option_chain({"underlying_conid": nifty["conid"], "symbol": "NIFTY50", "asset_class": "IND"})
    assert chain["chains"][0]["trading_class"] == "NIFTY" and chain["underlying"]["symbol"] == "NIFTY50"
    results = connected.search_contracts("INFY", ["STK"])
    assert results[0]["local_symbol"] == "INFY"
    schedule = connected.historical_schedule({"conid": nifty["conid"], "symbol": "NIFTY50", "days": 3})
    assert [s["reference_date"] for s in schedule["sessions"]] == ["2026-11-27", "2026-11-30", "2026-12-01"]
    assert schedule["sessions"][0]["start"].endswith("09:15:00+05:30")


def test_token_change_is_detected(connected):
    assert not connected.token_changed()
    connected.test_holder["cred"] = Cred(version=2)
    assert connected.token_changed()
    connected.test_clock.now = OPEN_TIME + timedelta(hours=21)
    assert not connected.is_connected()  # expired


def test_subscribe_emits_warmup_bars(connected):
    nifty = kite_conid("NSE", "NIFTY 50")
    result = connected.subscribe_market_data({
        "subscription_key": "s1:7:15m", "instrument_id": 7, "conid": nifty, "symbol": "NIFTY50", "exchange": "NSE",
        "currency": "INR", "timeframe": "15m", "historical_bars": 30, "provider": "IBKR", "provider_generation": "g1"})
    assert result["state"] == "ACTIVE" and result["historical_bar_count"] == 30 and result["market_data_type"] == "LIVE"
    assert 256265 in connected.test_ticker.tokens
    events = connected.drain_market_events()
    assert len(events) == 30
    first = events[0]
    assert first["source"] == "kite_historical" and first["processing_mode"] == "WARMUP" and first["provider"] == "KITE"
    assert first["timeframe"] == "15m" and first["market_data_type"] == "LIVE"
    start = datetime.fromisoformat(first["window_start"])
    assert datetime.fromisoformat(first["window_end"]) - start == timedelta(minutes=15)
    assert int(start.timestamp()) % 900 == 0
    again = connected.subscribe_market_data({"subscription_key": "s1:7:15m", "instrument_id": 7, "conid": nifty,
                                             "symbol": "NIFTY50", "timeframe": "15m", "provider_generation": "g1"})
    assert again["reused"] is True
    assert connected.cancel_market_data({"subscription_key": "s1:7:15m"})["cancelled"] == 1
    assert 256265 not in connected.test_ticker.tokens


def test_option_quotes_compute_iv_and_delta(connected, settings):
    rows = connected.option_quotes({"mode": "paper", "contracts": [
        {"conid": kite_conid("NSE", "NIFTY 50"), "asset_class": "IND"},
        {"symbol": "NIFTY50", "asset_class": "OPT", "expiration": "2026-12-29", "strike": "26000", "right": "C",
         "multiplier": "1", "trading_class": "NIFTY", "exchange": "NFO", "currency": "INR"},
        {"conid": kite_conid("NFO", "NIFTY26DEC26000PE"), "asset_class": "OPT"},
    ]})
    assert rows["provider"] == "KITE" and rows["mode"] == "paper" and rows["errors"] == []
    index, call, put = rows["rows"]
    assert index["iv"] is None and index["last"] == 26000.0 and index["market_data_type"] == 1
    for row, is_call in ((call, True), (put, False)):
        assert row["market_data_type"] == 1 and row["forward_source"] == "future"
        assert row["iv"] == pytest.approx(SIGMA, rel=2e-3)
        assert row["oi"] == 125000 and row["volume"] == 4200 and row["bid"] == row["ask"]
        assert row["min_size"] == 65.0 and row["multiplier"] == "1" and row["trading_class"] == "NIFTY"
        datetime.fromisoformat(row["observed_at"])
    years = black76.years_between(OPEN_TIME, cal.expiry_close(date(2026, 12, 29)))
    assert call["delta"] == pytest.approx(black76.black76_delta(FUTURE, 26000, years, SIGMA, True), abs=2e-3)
    assert call["delta"] - put["delta"] == pytest.approx(1.0, abs=1e-6)


def test_orders_through_adapter_and_what_if(connected, kite):
    connected.test_clock.advance(milliseconds=1)
    ce = kite_conid("NFO", "NIFTY26DEC26000CE")
    with pytest.raises(RuntimeError, match="identity"):
        connected.place_option_order({"internal_id": "x", "account": "FFP-AB1234", "conid": ce, "asset_class": "OPT",
                                      "side": "SELL", "quantity": "65", "expiration": "20261229", "strike": "26100",
                                      "right": "C", "multiplier": "1", "trading_class": "NIFTY"})
    with pytest.raises(ValueError, match="account"):
        connected.place_order({"internal_id": "y", "account": "DU123", "conid": ce, "side": "SELL", "quantity": "65"})
    row = connected.place_option_order({"internal_id": "leg-1", "account": "FFP-AB1234", "conid": ce, "asset_class": "OPT",
                                        "side": "SELL", "quantity": "65", "order_type": "LMT", "limit_price": "900",
                                        "expiration": "2026-12-29", "strike": "26000", "right": "C", "multiplier": "1",
                                        "trading_class": "NIFTY", "time_in_force": "DAY"})
    assert row["status"] == "Submitted", row["error_message"]
    basket = [c for c in kite.calls if c[1] == "/margins/basket"][-1]
    assert basket[2] == {"consider_positions": "false"}
    assert basket[3][0]["tradingsymbol"] == "NIFTY26DEC26000CE" and basket[3][0]["product"] == "NRML"
    what_if = connected.what_if_order({"conid": ce, "side": "SELL", "quantity": "65", "order_type": "LMT", "limit_price": "100"})
    assert set(what_if) >= {"init_margin_change", "maint_margin_change", "equity_with_loan_after", "commission"}
    assert what_if["commission"] > 0
    with pytest.raises(ValueError, match="COMBO_NOT_SUPPORTED"):
        connected.place_combo_order({})
    state = connected.refresh_state()
    assert state["open_orders"][0]["internal_id"] == "leg-1" and state["accounts"] == [{"account_id": "FFP-AB1234"}]
    events = connected.drain_order_events()
    assert events and events[0]["broker_status"] == "Submitted"


def test_yesterdays_day_candle_counts_as_closed_after_the_session_close():
    """F4: a day candle is closed at 15:30 IST of its date, not at 00:00 UTC of the next date (05:30 IST)."""
    class DayKite:
        def historical(self, token, interval, start, end):
            return [(datetime(2026, 12, d, tzinfo=cal.IST), D(100), D(101), D(99), D(100), 1000) for d in (18, 21, 22)]

    inst = type("Inst", (), {"token": 256265})()
    day = lambda now: [row[0].date() for row in fetch_candles(DayKite(), inst, 86400, now - timedelta(days=10), now, now=now)]
    ist = lambda d, h, m: datetime(2026, 12, d, h, m, tzinfo=cal.IST).astimezone(timezone.utc)
    assert day(ist(21, 20, 0)) == [date(2026, 12, 18), date(2026, 12, 21)]
    assert day(ist(22, 2, 0)) == [date(2026, 12, 18), date(2026, 12, 21)]
    assert day(ist(22, 15, 29)) == [date(2026, 12, 18), date(2026, 12, 21)]
    assert day(ist(22, 15, 30)) == [date(2026, 12, 18), date(2026, 12, 21), date(2026, 12, 22)]


CONTFUT = {"symbol": "NIFTY50", "asset_class": "CONTFUT", "exchange": "NSE", "currency": "INR"}


def test_contfut_qualifies_as_the_front_month_future_and_rolls_after_expiry(connected):
    """F2: the board engine asks for the front-month future as IBKR's CONTFUT."""
    row = connected.qualify_contract(CONTFUT)
    assert (row["local_symbol"], row["expiration"], row["lot_size"]) == ("NIFTY26DECFUT", "20261229", 65)
    # After the 15:30 IST close of the expiry day the next month is the front month.
    connected.test_clock.now = datetime(2026, 12, 29, 15, 30, tzinfo=cal.IST).astimezone(timezone.utc)
    assert connected.qualify_contract(CONTFUT)["local_symbol"] == "NIFTY27JANFUT"


def test_contfut_daily_history_uses_kites_continuous_candles(connected, kite):
    payload = {**CONTFUT, "bar_size": "1 day", "duration": "2 Y", "what_to_show": "TRADES", "use_rth": True}
    result = connected.historical_bars(payload)
    calls = [c for c in kite.calls if c[1].startswith("/instruments/historical/")]
    assert calls and all(c[1] == "/instruments/historical/13245602/day" and c[2]["continuous"] == 1 for c in calls)
    assert len(result["bars"]) > 400
    with pytest.raises(ValueError):
        connected.historical_bars({**payload, "bar_size": "5 mins", "duration": "2 D"})


def test_underlying_daily_closes_reads_kites_day_candles_up_to_the_last_day():
    """Margin plan M4: the margin model's previous close and EWMA sigma come from the underlying's day candles."""
    from broker.finflock.market import KiteMarket

    class DayKite:
        calls = []

        def historical(self, token, interval, start, end):
            self.calls.append((token, interval, start, end))
            return [(datetime(2026, 12, d, tzinfo=cal.IST), D(100), D(101), D(99), D(25000 + d), 1000)
                    for d in (17, 18, 21, 22)]

    index = type("Inst", (), {"token": 256265})()
    master = type("Master", (), {"by_conid_or_none": lambda self, conid: index if conid == 7 else None})()
    kite = DayKite()
    market = KiteMarket(kite, master, book=None)
    closes = market.underlying_daily_closes({"underlying_conid": 7}, date(2026, 12, 21), 2)
    assert closes == [D(25018), D(25021)]  # the 22nd is after the last day; only the last two are kept
    token, interval, start, end = kite.calls[-1]
    assert (token, interval, end) == (256265, "day", datetime(2026, 12, 21, 23, 59, 59))
    assert start <= datetime(2026, 12, 21) - timedelta(days=2)
    assert market.underlying_daily_closes({"underlying_conid": 8}, date(2026, 12, 21), 2) == []
