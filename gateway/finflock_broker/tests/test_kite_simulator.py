"""Kite simulator (FINFLOCK_KITE_SIMULATOR): synthetic master, quotes, candles and ticks behind the real adapter."""

from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal as D

import pytest

from broker.finflock import market_calendar as cal
from broker.finflock.instruments import InstrumentMaster
from broker.finflock.kite_client import KiteError
from broker.finflock.market import fetch_candles, quote_from_rest
from broker.finflock.simulator import ANCHOR_DATE, SimKiteClient, SimKiteTicker, SimMarket
from broker.finflock_adapter import FinFlockBrokerAdapter

from .conftest import Clock

HOLIDAYS = {date(2026, 12, 25)}
# Tuesday 22 Dec 2026, 10:30 IST.
IN_SESSION = datetime(2026, 12, 22, 5, 0, tzinfo=timezone.utc)
# Tuesday 22 Dec 2026, 02:00 IST: before the open.
NIGHT = datetime(2026, 12, 21, 20, 30, tzinfo=timezone.utc)


@pytest.fixture
def sim():
    return SimMarket(seed="test-seed", holidays=HOLIDAYS)


def client(sim, now):
    return SimKiteClient("simkey123", "simtoken123", sim=sim, clock=lambda: now)


def test_master_lists_indices_stocks_futures_and_options(sim):
    master = InstrumentMaster.load(client(sim, IN_SESSION).instruments_csv, None, now=IN_SESSION)
    nifty = master.index("NIFTY50")
    assert nifty is not None and nifty.token == 256265
    assert master.qualify({"asset_class": "STK", "symbol": "RELIANCE"}).lot_size == 1
    chain = master.option_chain(nifty, today=date(2026, 12, 22))[0]
    # Weekly Tuesday expiries, today's included; 50-point strikes; lot 65 on every NIFTY contract.
    assert chain["expirations"][:3] == ["20261222", "20261229", "20270105"]
    assert {"25950", "26000", "26050"} <= set(chain["strikes"])
    option = master.qualify({"asset_class": "OPT", "symbol": "NIFTY50", "expiration": "20261229", "strike": "26000",
                             "right": "C"})
    assert option.tradingsymbol == "NIFTY26DEC26000CE" and option.lot_size == 65
    assert [f.expiry for f in master.futures("NIFTY")][0] == date(2026, 12, 29)
    # Contracts that expired before today are not listed.
    assert all(inst.expiry >= date(2026, 12, 22) for rows in master.derivatives.values() for inst in rows)


def test_prices_are_deterministic_and_anchored(sim):
    other = SimMarket(seed="test-seed", holidays=HOLIDAYS)
    nifty = sim.underlyings["NIFTY 50"]
    assert sim.daily(nifty, ANCHOR_DATE)[3] == pytest.approx(26000.0)
    assert sim.spot(nifty, IN_SESSION) == other.spot(other.underlyings["NIFTY 50"], IN_SESSION)
    different = SimMarket(seed="another-seed", holidays=HOLIDAYS)
    assert sim.daily(nifty, date(2026, 12, 22)) != different.daily(different.underlyings["NIFTY 50"], date(2026, 12, 22))


def test_minute_candles_build_the_day_and_stop_at_now(sim):
    kite = client(sim, IN_SESSION)
    reliance = sim.by_key("NSE:RELIANCE")
    minutes = kite.historical(reliance.token, "minute", datetime(2026, 12, 22, 9, 0), datetime(2026, 12, 22, 16, 0))
    # 09:15 to 10:29 are closed at 10:30; nothing from the future.
    assert len(minutes) == 75
    assert minutes[-1][0] == datetime(2026, 12, 22, 10, 29, tzinfo=cal.IST)
    full = client(sim, datetime(2026, 12, 22, 11, 0, tzinfo=timezone.utc)).historical(
        reliance.token, "minute", datetime(2026, 12, 21, 9, 0), datetime(2026, 12, 21, 16, 0))
    day = client(sim, IN_SESSION).historical(reliance.token, "day", datetime(2026, 12, 21), datetime(2026, 12, 21, 23))
    assert len(full) == 375 and len(day) == 1
    _stamp, o, h, l, c, v = day[0]
    assert (o, h, l, c, v) == (full[0][1], max(r[2] for r in full), min(r[3] for r in full), full[-1][4],
                               sum(r[5] for r in full))
    for _s, o, h, l, c, _v in full:
        assert l <= min(o, c) and h >= max(o, c)


def test_fetch_candles_hourly_and_daily_work_through_the_adapter_helper(sim):
    kite = client(sim, IN_SESSION)
    master = InstrumentMaster.load(kite.instruments_csv, None, now=IN_SESSION)
    nifty = master.index("NIFTY50")
    hourly = fetch_candles(kite, nifty, 3600, IN_SESSION - timedelta(days=10), IN_SESSION, now=IN_SESSION)
    daily = fetch_candles(kite, nifty, 86400, IN_SESSION - timedelta(days=730), IN_SESSION, now=IN_SESSION)
    assert hourly and all(row[0] + timedelta(hours=1) <= IN_SESSION for row in hourly)
    assert len(daily) > 450 and daily[-1][0].date() == date(2026, 12, 21)


def test_ticks_stay_inside_the_minute_and_stop_outside_the_session(sim):
    reliance = sim.by_key("NSE:RELIANCE")
    minute = sim.minutes(reliance.underlying, date(2026, 12, 22))[75]  # 10:30-10:31
    volumes = []
    for second in range(0, 60, 3):
        quote = sim.tick_quote(reliance, IN_SESSION + timedelta(seconds=second))
        assert D(str(minute[2])) <= quote.last_price <= D(str(minute[1]))
        assert quote.best_bid < quote.best_ask
        volumes.append(quote.volume)
    assert volumes == sorted(volumes) and volumes[-1] > volumes[0]
    assert sim.tick_quote(reliance, NIGHT) is None
    # At night a REST quote is the last session's close, stamped at that close (as Kite answers).
    row = client(sim, NIGHT).quote(["NSE:RELIANCE"])["NSE:RELIANCE"]
    assert row["timestamp"] == "2026-12-21 15:29:59"
    assert row["last_price"] == sim.daily(reliance.underlying, date(2026, 12, 21))[3]
    # 25 Dec is a holiday: no ticks at 10:30 IST that day.
    assert sim.tick_quote(reliance, datetime(2026, 12, 25, 5, 0, tzinfo=timezone.utc)) is None


def test_option_quotes_are_priced_and_parse_like_kite(sim):
    kite = client(sim, IN_SESSION)
    sim.build_universe(date(2026, 12, 22))
    rows = kite.quote(["NFO:NIFTY26DEC26000CE", "NFO:NIFTY26DEC26000PE", "NFO:NIFTY26DECFUT", "NSE:NOPE"])
    assert set(rows) == {"NFO:NIFTY26DEC26000CE", "NFO:NIFTY26DEC26000PE", "NFO:NIFTY26DECFUT"}
    call = quote_from_rest(sim.by_key("NFO:NIFTY26DEC26000CE").token, rows["NFO:NIFTY26DEC26000CE"], IN_SESSION)
    assert call.best_bid < call.last_price < call.best_ask and call.oi > 0
    assert call.exchange_time == IN_SESSION
    with pytest.raises(KiteError):
        kite.basket_margins([])


def test_ticker_pushes_only_subscribed_tokens_in_session(sim):
    received = []
    ticker = SimKiteTicker("k", "t", received.extend, sim=sim, interval=0.05, clock=lambda: IN_SESSION)
    reliance = sim.by_key("NSE:RELIANCE")
    ticker.subscribe([reliance.token])
    ticker.start()
    try:
        deadline = datetime.now() + timedelta(seconds=3)
        while not received and datetime.now() < deadline:
            pass
    finally:
        ticker.stop()
    assert received and {quote.token for quote in received} == {reliance.token}


@dataclass
class Cred:
    api_key: str = "simkey123"
    access_token: str = "simtoken123"
    user_id: str = "SIM001"
    expires_at: datetime = datetime(2026, 12, 23, 0, 30, tzinfo=timezone.utc)
    version: int = 1

    def valid(self, now=None):
        return (now or IN_SESSION) < self.expires_at


class QuietTicker:
    def __init__(self):
        self.tokens, self.running, self.auth_failed = set(), False, False

    def subscribe(self, tokens):
        self.tokens |= {int(t) for t in tokens}

    def unsubscribe(self, tokens):
        self.tokens -= {int(t) for t in tokens}

    def start(self):
        self.running = True

    def stop(self):
        self.running = False


def test_real_adapter_and_paper_executor_trade_on_the_simulator(db, sim, tmp_path, monkeypatch):
    monkeypatch.setenv("FINFLOCK_CACHE_DIR", str(tmp_path))
    monkeypatch.setenv("NSE_TRADING_HOLIDAYS", "2026-12-25")
    clock = Clock(IN_SESSION)
    ticker = QuietTicker()
    adapter = FinFlockBrokerAdapter(
        client_factory=lambda key, token: SimKiteClient(key, token, sim=sim, clock=clock),
        ticker_factory=lambda key, token, callback: ticker, credential_loader=lambda: Cred(), clock=clock)
    adapter.connect()
    reliance = adapter.master.qualify({"asset_class": "STK", "symbol": "RELIANCE"})
    sub = adapter.subscribe_market_data({"subscription_key": "s1", "conid": reliance.conid, "instrument_id": 1,
                                         "symbol": "RELIANCE", "timeframe": "1m", "historical_bars": 50})
    assert sub["historical_bar_count"] == 50
    warmup = adapter.drain_market_events()
    assert len(warmup) == 50 and all(event["processing_mode"] == "WARMUP" for event in warmup)

    nifty = adapter.master.index("NIFTY50")
    call = adapter.master.qualify({"asset_class": "OPT", "symbol": "NIFTY50", "expiration": "20261229",
                                   "strike": "26000", "right": "C"})
    quotes = adapter.option_quotes({"mode": "paper", "contracts": [{"conid": call.conid}, {"conid": nifty.conid}]})
    by_conid = {row["conid"]: row for row in quotes["rows"]}
    assert 0.05 < by_conid[call.conid]["iv"] < 0.5 and 0.3 < by_conid[call.conid]["delta"] < 0.7

    adapter.place_order({"internal_id": "sim-1", "conid": reliance.conid, "side": "BUY", "quantity": "10",
                         "order_type": "MKT"})
    for _ in range(3):
        clock.advance(seconds=1)
        adapter._on_quotes([sim.tick_quote(sim.by_token(reliance.token), clock())])
        adapter.pump()
    executions = adapter.refresh_state()["executions"]
    assert [(e["side"], e["quantity"]) for e in executions] == [("BOT", "10")]


def test_simulator_is_left_out_of_the_broker_image():
    """The simulator is test-only: the image build skips it and only docker-compose.sim.yml mounts it in."""
    from pathlib import Path

    base = Path(__file__).resolve().parent.parent
    ignored = {line.strip() for line in (base / ".dockerignore").read_text().splitlines()}
    assert "broker/finflock/simulator.py" in ignored
    compose = (base.parent.parent / "docker-compose.sim.yml").read_text()
    assert "broker/finflock/simulator.py:/app/broker/finflock/simulator.py:ro" in compose


# ------------------------------------------------------------- basket margins (margin plan M4)
def basket_order(symbol, side, quantity=65):
    return {"exchange": "NFO", "tradingsymbol": symbol, "transaction_type": side, "variety": "regular",
            "product": "NRML", "order_type": "MARKET", "quantity": quantity, "price": 0, "trigger_price": 0}


def test_basket_margins_answer_from_the_margin_model_in_kites_shape(sim):
    from broker.finflock.margin_model import Leg, MarketSnapshot, ZerodhaMarginCalculator, ewma_vol

    kite = client(sim, IN_SESSION)
    sim.build_universe(date(2026, 12, 22))
    data = kite.basket_margins([basket_order("NIFTY26DEC26500CE", "BUY"), basket_order("NIFTY26DEC26000CE", "SELL")],
                               consider_positions=False)
    nifty = sim.underlyings["NIFTY 50"]
    spot = sim.spot(nifty, IN_SESSION)[0]
    prev_close = sim.prev_close(nifty, IN_SESSION)
    closes = [sim.daily(nifty, day)[3] for day in sim.days if day < date(2026, 12, 22)][-260:]
    sigma = ewma_vol(closes)
    price = lambda symbol: sim.snapshot(sim.by_key("NFO:" + symbol), IN_SESSION)[0]
    legs = [Leg("NIFTY", date(2026, 12, 29), "CE", 26500, 65, price("NIFTY26DEC26500CE"), lot_size=65),
            Leg("NIFTY", date(2026, 12, 29), "CE", 26000, -65, price("NIFTY26DEC26000CE"), lot_size=65)]
    mkt = MarketSnapshot(now=IN_SESSION, spot=spot, prev_close=prev_close, sigma_daily=sigma[0], sigma_annual=sigma[1])
    want = ZerodhaMarginCalculator().margin(legs, mkt)
    final = data["final"]
    assert final["span"] == round(want.span, 2) and final["exposure"] == round(want.exposure, 2)
    assert final["additional"] == round(want.expiry_day_elm, 2)
    assert final["option_premium"] == round(want.premium_paid - want.premium_received, 2)
    assert final["total"] == round(final["span"] + final["exposure"] + final["additional"] + final["option_premium"], 2)
    # initial = each order margined alone (no hedge benefit); one row per order, in order
    assert data["initial"]["span"] + data["initial"]["exposure"] >= final["span"] + final["exposure"]
    assert [row["tradingsymbol"] for row in data["orders"]] == ["NIFTY26DEC26500CE", "NIFTY26DEC26000CE"]
    assert data["orders"][0]["option_premium"] == round(65 * price("NIFTY26DEC26500CE"), 2)
    assert data["orders"][0]["span"] == 0 and data["orders"][0]["exposure"] == 0


def test_basket_margins_refuse_unknown_and_cash_symbols(sim):
    kite = client(sim, IN_SESSION)
    sim.build_universe(date(2026, 12, 22))
    with pytest.raises(KiteError) as unknown:
        kite.basket_margins([basket_order("NIFTY26DEC99999CE", "SELL")])
    assert unknown.value.status == 400
    with pytest.raises(KiteError):
        kite.basket_margins([{**basket_order("RELIANCE", "BUY", 1), "exchange": "NSE"}])


def test_paper_margin_on_the_simulator_is_the_simulated_kite_answer(db, sim, tmp_path, monkeypatch):
    monkeypatch.setenv("FINFLOCK_CACHE_DIR", str(tmp_path))
    monkeypatch.setenv("NSE_TRADING_HOLIDAYS", "2026-12-25")
    clock = Clock(IN_SESSION)
    adapter = FinFlockBrokerAdapter(
        client_factory=lambda key, token: SimKiteClient(key, token, sim=sim, clock=clock),
        ticker_factory=lambda key, token, callback: QuietTicker(), credential_loader=lambda: Cred(), clock=clock)
    adapter.connect()
    call = adapter.master.qualify({"asset_class": "OPT", "symbol": "NIFTY50", "expiration": "20261229",
                                   "strike": "26000", "right": "C"})
    exposures = {call.conid: (adapter.master.row(call), call, D(-65))}
    total, source = adapter.executor._risk_margin(exposures)
    assert source == "kite" and total > 0
