import hashlib
from datetime import date
from decimal import Decimal as D

import pytest

from broker.finflock.conids import kite_conid
from broker.finflock.instruments import InstrumentMaster, master_date, parse_master_csv

CSV = """instrument_token,exchange_token,tradingsymbol,name,last_price,expiry,strike,tick_size,lot_size,instrument_type,segment,exchange
256265,1001,NIFTY 50,NIFTY 50,0,,0,0,0,EQ,INDICES,NSE
260105,1016,NIFTY BANK,NIFTY BANK,0,,0,0,0,EQ,INDICES,NSE
408065,1594,INFY,INFOSYS,0,,0,0.05,1,EQ,NSE,NSE
738561,2885,RELIANCE,RELIANCE INDUSTRIES,0,,0,0.05,1,EQ,NSE,NSE
12345602,48225,NIFTY26DEC26000CE,"NIFTY",0,2026-12-29,26000,0.05,65,CE,NFO-OPT,NFO
12345702,48226,NIFTY26DEC26000PE,"NIFTY",0,2026-12-29,26000,0.05,65,PE,NFO-OPT,NFO
12345802,48227,NIFTY26DEC26100CE,"NIFTY",0,2026-12-29,26100,0.05,65,CE,NFO-OPT,NFO
12345902,48228,NIFTY2610626000CE,"NIFTY",0,2026-01-06,26000,0.05,65,CE,NFO-OPT,NFO
13245602,51741,NIFTY26DECFUT,"NIFTY",0,2026-12-29,0,0.1,65,FUT,NFO-FUT,NFO
13245702,51742,NIFTY27JANFUT,"NIFTY",0,2027-01-26,0,0.1,65,FUT,NFO-FUT,NFO
22345602,48300,RELIANCE26DEC1500CE,"RELIANCE",0,2026-12-29,1500,0.05,500,CE,NFO-OPT,NFO
5720322,22345,USDINR26DECFUT,"USDINR",0,2026-12-29,0,0.0025,1,FUT,CDS-FUT,CDS
"""


@pytest.fixture
def master():
    return InstrumentMaster(parse_master_csv(CSV), loaded_for=date(2026, 12, 1))


def test_conid_follows_the_contract_formula():
    digest = hashlib.sha256(b"KITE:NFO:NIFTY26DEC26000CE").digest()
    expected = int.from_bytes(digest[:8], "big") & (2 ** 53 - 1)
    assert kite_conid("NFO", "NIFTY26DEC26000CE") == expected
    assert kite_conid("nfo", "NIFTY26DEC26000CE") == expected  # exchange is upper-cased
    assert 0 < expected <= 2 ** 53 - 1
    assert kite_conid("NSE", "NIFTY 50") == 5923452625865932  # pinned: a changed conid orphans stored contracts
    assert kite_conid("NSE", "NIFTY 50") != kite_conid("BSE", "NIFTY 50")


def test_every_conid_survives_a_javascript_number(master):
    """The frontend parses conids as JSON numbers: anything above 2**53 - 1 is rounded and no longer qualifies."""
    conids = [inst.conid for inst in master.equities] + [
        inst.conid for rows in master.derivatives.values() for inst in rows]
    assert conids and all(0 < conid <= 2 ** 53 - 1 for conid in conids)
    assert all(float(conid) == conid for conid in conids)


def test_master_keeps_only_equity_and_fno_exchanges(master):
    assert len(master) == 11  # the CDS row is dropped
    assert master.by_token[256265].is_index


def test_index_alias_and_contract_row(master):
    inst = master.qualify({"symbol": "NIFTY50", "asset_class": "IND", "exchange": "NSE"})
    assert inst.token == 256265
    row = master.row(inst)
    assert row["symbol"] == "NIFTY50" and row["local_symbol"] == "NIFTY 50" and row["asset_class"] == "IND"
    assert row["kite_instrument_token"] == 256265 and row["currency"] == "INR"
    assert master.qualify({"symbol": "BANKNIFTY", "asset_class": "IND"}).tradingsymbol == "NIFTY BANK"


def test_option_row_matches_ibkr_nse_quantity_semantics(master):
    inst = master.qualify({"symbol": "NIFTY50", "asset_class": "OPT", "exchange": "NFO", "expiration": "2026-12-29",
                           "strike": "26000", "right": "C", "multiplier": "1", "trading_class": "NIFTY"})
    row = master.row(inst)
    # IBKR reported NIFTY options as multiplier 1 with min_size = size_increment = lot; quantity in units.
    assert row["multiplier"] == "1" and row["min_size"] == 65.0 and row["size_increment"] == 65.0
    assert row["expiration"] == "20261229" and row["strike"] == "26000" and row["right"] == "C"
    assert row["trading_class"] == "NIFTY" and row["symbol"] == "NIFTY50" and row["exchange"] == "NFO"
    assert row["underlying_conid"] == kite_conid("NSE", "NIFTY 50")
    assert row["min_tick"] == 0.05 and row["local_symbol"] == "NIFTY26DEC26000CE"


def test_stock_option_underlying_is_the_cash_stock(master):
    inst = master.qualify({"symbol": "RELIANCE", "asset_class": "OPT", "expiration": "20261229", "strike": 1500,
                           "right": "CALL", "exchange": "NSE"})
    assert master.row(inst)["underlying_conid"] == kite_conid("NSE", "RELIANCE")


def test_qualify_unknown_raises(master):
    with pytest.raises(ValueError):
        master.qualify({"symbol": "NIFTY50", "asset_class": "OPT", "expiration": "20261229", "strike": "99999", "right": "C"})
    with pytest.raises(ValueError):
        master.qualify({"conid": 42})


def test_option_chain_from_master(master):
    chains = master.option_chain(master.index("NIFTY50"), today=date(2026, 12, 1))
    assert chains == [{"exchange": "NFO", "trading_class": "NIFTY", "multiplier": "1",
                       "expirations": ["20261229"], "strikes": ["26000", "26100"]}]


def test_search_ranks_exact_stock_and_index(master):
    rows = master.search("INFY", ["STK"])
    assert rows[0]["symbol"] == "INFY" and rows[0]["asset_class"] == "STK"
    rows = master.search("NIFTY", ["IND"])
    assert rows[0]["symbol"] == "NIFTY50"


def test_futures_sorted(master):
    futures = master.futures("NIFTY", "NFO", on_or_after=date(2026, 12, 29))
    assert [f.tradingsymbol for f in futures] == ["NIFTY26DECFUT", "NIFTY27JANFUT"]


def test_daily_cache(tmp_path):
    from datetime import datetime, timezone
    calls = []

    def fetch():
        calls.append(1)
        return CSV
    now = datetime(2026, 12, 1, 4, 0, tzinfo=timezone.utc)  # 09:30 IST
    first = InstrumentMaster.load(fetch, tmp_path, now=now)
    second = InstrumentMaster.load(fetch, tmp_path, now=now)
    assert len(first) == len(second) == 11 and len(calls) == 1
    assert master_date(datetime(2026, 12, 1, 2, 0, tzinfo=timezone.utc)) == date(2026, 11, 30)  # 07:30 IST
