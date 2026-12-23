"""Margin model (broker/finflock/margin_model.py) against Zerodha's numbers and the source notebook.

Reference data: 14 one-lot NIFTY baskets priced on zerodha.com/margin-calculator/SPAN on 23 Dec 2026 at about 11:10 IST
(docs/margin/Finflock_Zerodha_Margin_Calculator.ipynb, section 11). Zerodha's public calculator charges exposure on a
fixed notional of 23,997.35, so the comparison uses that notional; the default config follows NSE's previous-close rule.
"""

import json
import math
from dataclasses import replace
from datetime import date, datetime, time, timedelta, timezone
from pathlib import Path

import pytest

from broker.finflock import margin_model as mm
from broker.finflock.charges import ChargesCalculator

CHARGES = mm.calculator_charges(ChargesCalculator())
LOT = 65
NOW = datetime(2026, 12, 23, 11, 10)
MKT = mm.MarketSnapshot(now=NOW, spot=25462.2, prev_close=25462.2, psr_points=153412 / 65)
PUBLIC = mm.MarginConfig(exposure_notional="fixed", exposure_notional_fixed=23997.35)
CALC_PUBLIC = mm.ZerodhaMarginCalculator(cfg=PUBLIC)
CALC = mm.ZerodhaMarginCalculator()
MONTHLY, WEEKLY = date(2026, 12, 29), date(2027, 1, 5)

# Net option value of one lot per contract, from Zerodha's calculator (premium = value / 65).
NOV = {
    (MONTHLY, 25100, "PE"): 2203.5, (MONTHLY, 25200, "PE"): 3350.75, (MONTHLY, 25250, "PE"): 4062.5,
    (MONTHLY, 25300, "PE"): 4917.25, (MONTHLY, 25450, "PE"): 8433.75, (MONTHLY, 25450, "CE"): 11433.5,
    (MONTHLY, 25500, "CE"): 9678.5, (MONTHLY, 25600, "CE"): 6714.5, (MONTHLY, 25650, "CE"): 5453.5,
    (MONTHLY, 25700, "CE"): 4394, (MONTHLY, 25800, "CE"): 2811.25, (WEEKLY, 24800, "PE"): 2236,
    (WEEKLY, 24900, "PE"): 2977, (WEEKLY, 25000, "PE"): 3900, (WEEKLY, 25900, "CE"): 6178.25,
    (WEEKLY, 26000, "CE"): 4621.5, (WEEKLY, 26100, "CE"): 3321.5, (WEEKLY, 22500, "PE"): 3.25,
    (WEEKLY, 28200, "CE"): 42.25,
}


def leg(expiry, strike, kind, qty):
    return mm.Leg("NIFTY", expiry, kind, float(strike), qty, price=NOV[(expiry, strike, kind)] / LOT, lot_size=LOT)


M, W = MONTHLY, WEEKLY
BOOKS = {
    "short_ce_25500": [leg(M, 25500, "CE", -65)],
    "bear_call_25600_25700": [leg(M, 25700, "CE", 65), leg(M, 25600, "CE", -65)],
    "bull_put_25300_25200": [leg(M, 25200, "PE", 65), leg(M, 25300, "PE", -65)],
    "bull_put_25300_25100": [leg(M, 25100, "PE", 65), leg(M, 25300, "PE", -65)],
    "iron_condor_25100_25200_25700_25800": [leg(M, 25800, "CE", 65), leg(M, 25100, "PE", 65),
                                            leg(M, 25700, "CE", -65), leg(M, 25200, "PE", -65)],
    "iron_condor_100w_2lots": [leg(M, 25800, "CE", 130), leg(M, 25100, "PE", 130),
                               leg(M, 25700, "CE", -130), leg(M, 25200, "PE", -130)],
    "iron_fly_25250_25450_25650": [leg(M, 25650, "CE", 65), leg(M, 25250, "PE", 65),
                                   leg(M, 25450, "CE", -65), leg(M, 25450, "PE", -65)],
    "short_strangle_25100_25800": [leg(M, 25800, "CE", -65), leg(M, 25100, "PE", -65)],
    "short_straddle_25450": [leg(M, 25450, "CE", -65), leg(M, 25450, "PE", -65)],
    "wk_bear_call_25900_26000": [leg(W, 26000, "CE", 65), leg(W, 25900, "CE", -65)],
    "wk_iron_condor_24900_25000_25900_26000": [leg(W, 26000, "CE", 65), leg(W, 24900, "PE", 65),
                                               leg(W, 25900, "CE", -65), leg(W, 25000, "PE", -65)],
    "wk_iron_condor_24800_25000_25900_26100": [leg(W, 26100, "CE", 65), leg(W, 24800, "PE", 65),
                                               leg(W, 25900, "CE", -65), leg(W, 25000, "PE", -65)],
    "deep_otm_put_22500PE_short": [leg(W, 22500, "PE", -65)],
    "deep_otm_call_28200CE_short": [leg(W, 28200, "CE", -65)],
}
# Zerodha's total margin (SPAN + exposure) for each basket.
ZERODHA_TOTAL = {
    "short_ce_25500": 179021.055, "bear_call_25600_25700": 37438.055, "bull_put_25300_25200": 37068.055,
    "bull_put_25300_25100": 42912.305, "iron_condor_25100_25200_25700_25800": 68309.11,
    "iron_condor_100w_2lots": 136617.22, "iron_fly_25250_25450_25650": 75349.36,
    "short_strangle_25100_25800": 191614.86, "short_straddle_25450": 213551.36,
    "wk_bear_call_25900_26000": 37249.305, "wk_iron_condor_24900_25000_25900_26000": 68445.86,
    "wk_iron_condor_24800_25000_25900_26100": 74497.86, "deep_otm_put_22500PE_short": 85849.0825,
    "deep_otm_call_28200CE_short": 94017.0825,
}
HEDGED = ("bear_call_25600_25700", "bull_put_25300_25200", "bull_put_25300_25100",
          "iron_condor_25100_25200_25700_25800", "iron_fly_25250_25450_25650", "wk_bear_call_25900_26000",
          "wk_iron_condor_24900_25000_25900_26000", "wk_iron_condor_24800_25000_25900_26100")


def error_pct(name):
    model = CALC_PUBLIC.margin(BOOKS[name], MKT, standalone=False).blocked
    return (model - ZERODHA_TOTAL[name]) / ZERODHA_TOTAL[name] * 100


# ------------------------------------------------------------------------------------ against Zerodha's numbers
def test_fourteen_zerodha_baskets_within_limits():
    errors = {name: error_pct(name) for name in BOOKS}
    assert len(errors) == 14
    assert max(abs(e) for e in errors.values()) < 3.5, errors
    assert min(errors.values()) > -1.0, errors


def test_fourteen_baskets_reproduce_the_notebook_validation():
    """Section 11 of the notebook: mean |error| 1.24%, worst 2.96%, lowest -0.71%."""
    errors = [error_pct(name) for name in BOOKS]
    assert sum(abs(e) for e in errors) / len(errors) == pytest.approx(1.24, abs=0.005)
    assert max(abs(e) for e in errors) == pytest.approx(2.96, abs=0.005)
    assert min(errors) == pytest.approx(-0.71, abs=0.005)


@pytest.mark.parametrize("name, expected", [
    ("short_ce_25500", 31196.555),                          # 2% x 23,997.35 x 65
    ("bear_call_25600_25700", 31196.555),                   # the long wing pays none
    ("iron_condor_25100_25200_25700_25800", 62393.11),
    ("iron_condor_100w_2lots", 124786.22),
    ("deep_otm_put_22500PE_short", 46794.8325),             # 3% beyond 10% OTM
    ("deep_otm_call_28200CE_short", 46794.8325),
])
def test_exposure_matches_zerodha_to_the_paisa(name, expected):
    assert CALC_PUBLIC.margin(BOOKS[name], MKT, standalone=False).exposure == pytest.approx(expected, abs=0.01)


def test_two_lots_cost_twice_one_lot():
    one = CALC_PUBLIC.margin(BOOKS["iron_condor_25100_25200_25700_25800"], MKT, standalone=False)
    two = CALC_PUBLIC.margin(BOOKS["iron_condor_100w_2lots"], MKT, standalone=False)
    assert two.blocked == pytest.approx(2 * one.blocked, abs=1)
    assert two.span == pytest.approx(2 * one.span, abs=1)


def test_long_option_has_no_span_and_no_exposure():
    long_call = [replace(BOOKS["short_ce_25500"][0], qty=65)]
    result = CALC.margin(long_call, MKT)
    assert result.span == 0 and result.exposure == 0 and result.expiry_day_elm == 0
    assert result.premium_paid == pytest.approx(9678.5, abs=0.01)


# ------------------------------------------------------------------------------------------------- expiry day
def test_expiry_day_adds_two_percent_per_short_option():
    book = BOOKS["iron_condor_25100_25200_25700_25800"]
    on_expiry = replace(MKT, now=datetime(2026, 12, 29, 9, 15))
    before = CALC.margin(book, MKT, standalone=False)
    during = CALC.margin(book, on_expiry, standalone=False)
    assert before.expiry_day_elm == 0
    assert during.expiry_day_elm == pytest.approx(0.02 * MKT.prev_close * 130, abs=0.01)   # 2 short legs x 65


def test_expiring_legs_get_no_calendar_offset():
    """Short the expiring monthly, long the next weekly: offset the day before, margined apart on expiry day."""
    near = mm.Leg("NIFTY", MONTHLY, "CE", 25500.0, -65, iv=0.12)
    far = mm.Leg("NIFTY", WEEKLY, "CE", 25500.0, 65, iv=0.12)
    engine = mm.ScenarioSpanEngine()
    for when, offset in ((datetime(2026, 12, 28, 10, 0), True), (datetime(2026, 12, 29, 10, 0), False)):
        mkt = mm.MarketSnapshot(now=when, spot=25462.2, prev_close=25462.2)
        book = engine.span([near, far], mkt)
        apart = engine.span([near], mkt).scan_risk + engine.span([far], mkt).scan_risk
        if offset:
            assert book.scan_risk < apart - 1000
            assert book.calendar_charge > 0
        else:
            assert book.scan_risk == pytest.approx(apart, abs=1e-6)
            assert book.calendar_charge == 0


# -------------------------------------------------------------------------------------------- entry and deposit
@pytest.mark.parametrize("name", HEDGED)
def test_hedge_first_needs_less_cash_than_short_first(name):
    paths = CALC.entry_paths(BOOKS[name], MKT)
    assert paths["hedge_first"] < paths["short_first"]


@pytest.mark.parametrize("hold", [True, False])
@pytest.mark.parametrize("name", ["iron_condor_25100_25200_25700_25800", "short_strangle_25100_25800",
                                  "bear_call_25600_25700"])
def test_recommended_deposit_formula(name, hold):
    book = BOOKS[name]
    plan = mm.plan_capital(name, book, MKT, CALC, hold_to_expiry_day=hold, charges=CHARGES)
    margin = plan.margin
    opening = mm.basket_charges(book, CHARGES, NOW)
    round_trip = opening + mm.basket_charges(book, CHARGES, NOW, closing=True)
    short_units = sum(-l.qty for l in book if l.qty < 0)
    addon = 0.02 * MKT.prev_close * short_units if hold else 0.0
    entry = margin.premium_paid + margin.blocked + opening
    held = plan.stress_peak + addon + margin.premium_paid - margin.premium_received + round_trip
    assert plan.charges_round_trip == pytest.approx(round_trip)
    assert plan.expiry_day_addon == pytest.approx(addon)
    assert plan.stress_peak >= margin.blocked
    assert plan.recommended_deposit == pytest.approx(max(entry, held) * 1.10)


@pytest.mark.parametrize("name, hold, deposit", [
    ("iron_condor_25100_25200_25700_25800", True, 150023.68),
    ("iron_condor_25100_25200_25700_25800", False, 85602.84),
    ("short_strangle_25100_25800", True, 341075.37),
])
def test_recommended_deposit_equals_the_notebook(name, hold, deposit):
    """The notebook's section 12, with the gateway's charges in place of the notebook's own rate table."""
    plan = mm.plan_capital(name, BOOKS[name], MKT, CALC, hold_to_expiry_day=hold, charges=CHARGES)
    assert plan.recommended_deposit == pytest.approx(deposit, abs=0.05)


def test_max_lots_scale_linearly():
    plan = mm.plan_capital("IC", BOOKS["iron_condor_25100_25200_25700_25800"], MKT, CALC, charges=CHARGES)
    assert [mm.max_lots_for_capital(c, plan) for c in (100_000, 500_000, 1_000_000)] == [0, 3, 6]


# ------------------------------------------------------------------------------------------ backtest planner
FIXTURE = json.loads((Path(__file__).parent / "fixtures" / "margin_model_notebook_backtest.json").read_text())
DAYS = [date.fromisoformat(d) for d in FIXTURE["days"]]
OPEN = dict(zip(DAYS, FIXTURE["open"]))
CLOSE = dict(zip(DAYS, FIXTURE["close"]))
PREV = {d: (FIXTURE["close"][i - 1] if i else FIXTURE["s0"]) for i, d in enumerate(DAYS)}


def syn_market(ts):
    day = ts.date()
    return mm.MarketSnapshot(now=ts, spot=OPEN[day] if ts.time() < time(12) else CLOSE[day], prev_close=PREV[day])


def smile(strike, fwd):
    m = math.log(strike / fwd)
    return min(max(0.12 - 0.25 * m + 1.5 * m * m, 0.08), 0.6)


def syn_price(ts, position):
    fwd = syn_market(ts).fwd(position.expiry, mm.DEFAULT_CONFIG)
    years = mm.year_frac(ts, position.expiry)
    return mm.b76(fwd, position.strike, years, smile(position.strike, fwd), position.kind, mm.DEFAULT_CONFIG.rate)


def _spread(kind, expiry, short_k, width):
    wing = short_k - width if kind == "PE" else short_k + width
    return [(expiry, kind, wing, LOT), (expiry, kind, short_k, -LOT)]


def _condor(expiry, short_put, short_call, width):
    return _spread("PE", expiry, short_put, width) + _spread("CE", expiry, short_call, width)


def notebook_orders():
    """The notebook's section 13 order log, rebuilt from the same market path."""
    expiries = []
    tuesday = date(2027, 1, 5)
    while tuesday <= date(2027, 4, 6):
        day = tuesday
        while day not in DAYS and day > DAYS[0]:
            day -= timedelta(days=1)
        if day in DAYS:
            expiries.append(day)
        tuesday += timedelta(days=7)
    expiries = sorted(set(expiries))
    rnd = lambda x, step=50: round(x / step) * step  # noqa: E731
    orders = []

    def add(strategy, ts, legs):
        for expiry, kind, strike, qty in legs:
            position = mm.Leg("NIFTY", expiry, kind, float(strike), qty)
            orders.append(dict(ts=ts, strategy=strategy, underlying="NIFTY", expiry=expiry, kind=kind, strike=strike,
                               qty=qty, price=syn_price(ts, position), lot_size=LOT))

    for i, expiry in enumerate(expiries[:-1]):
        nxt = expiries[i + 1]
        j = DAYS.index(expiry) + 1
        if j >= len(DAYS) or DAYS[j] >= nxt:
            continue
        ts = datetime.combine(DAYS[j], time(15, 15))
        spot = CLOSE[DAYS[j]]
        em = spot * smile(spot, spot) * math.sqrt(mm.year_frac(ts, nxt))
        condor = _condor(nxt, rnd(spot - em), rnd(spot + em), 100)
        add("Iron condor ±1 EM, 100 wide · held to expiry", ts, condor)
        add("Iron condor ±1 EM, 100 wide · exit day before expiry", ts, condor)
        add("Iron condor ±1 EM, 100 wide · exit day before expiry",
            datetime.combine(DAYS[DAYS.index(nxt) - 1], time(15, 15)), [(e, k, s, -q) for e, k, s, q in condor])
        add("Put credit spread 0.75 EM, 100 wide", ts, _spread("PE", nxt, rnd(spot - 0.75 * em), 100))
        add("Call credit spread 0.75 EM, 100 wide", ts, _spread("CE", nxt, rnd(spot + 0.75 * em), 100))
        atm = rnd(spot)
        add("Iron butterfly ATM, 200 wide", ts, _condor(nxt, atm, atm, 200))
        add("Short strangle ±1 EM (naked)", ts, [(nxt, "PE", rnd(spot - em), -LOT), (nxt, "CE", rnd(spot + em), -LOT)])
    return orders


def run_planner(orders=None):
    planner = mm.BacktestCapitalPlanner(CALC, syn_market, syn_price, DAYS, charges=CHARGES)
    return planner.run(notebook_orders() if orders is None else orders)


# One known gap, not a model difference: on 1 Feb 2027 the exit of the 25350 call is worth nothing. black76.py
# (erf) prices it at -0.0, the notebook's scipy at a rounding-level positive; ChargesCalculator charges the Rs 20
# brokerage only on positive turnover, so the notebook pays Rs 20 + 18% GST more on that one fill.
ZERO_PREMIUM_FILL = {"Iron condor ±1 EM, 100 wide · exit day before expiry": 23.60}


def test_planner_equals_the_notebook_backtest():
    results = run_planner()
    assert set(results) == set(FIXTURE["expected"])
    for name, expected in FIXTURE["expected"].items():
        got, gap = results[name], ZERO_PREMIUM_FILL.get(name, 0.0)
        assert got.required_deposit == pytest.approx(expected["required_deposit"] - gap, abs=0.05), name
        assert got.recommended_deposit == pytest.approx(got.required_deposit * 1.10), name
        assert got.peak_blocked == pytest.approx(expected["peak_blocked"], abs=0.05), name
        assert got.peak_at.isoformat() == expected["peak_at"], name
        assert got.peak_reason == expected["peak_reason"], name
        assert got.net_pnl == pytest.approx(expected["net_pnl"] + gap, abs=0.05), name
        assert got.charges == pytest.approx(expected["charges"] - gap, abs=0.05), name
        assert got.trades == expected["baskets"], name


def test_planner_funding_rules():
    """Buys are funded after their premium leaves; sells before their credit arrives; 09:15 on expiry days."""
    timeline = run_planner()["Iron condor ±1 EM, 100 wide · held to expiry"].timeline
    first = timeline[:4]
    assert [row["event"].split()[0] for row in first] == ["BUY", "BUY", "SELL", "SELL"]
    cash_before = 0.0
    for row in first:
        funded_by = row["cash"] if row["event"].startswith("BUY") else cash_before
        assert row["deposit_needed"] == pytest.approx(row["blocked"] - funded_by)
        cash_before = row["cash"]
    opens = [row for row in timeline if row["event"].startswith("expiry-day open")]
    assert opens and all(row["ts"].time() == time(9, 15) for row in opens)
    peak = max(timeline, key=lambda row: row["deposit_needed"])
    assert peak["event"].startswith("expiry-day open")


def test_planner_refuses_futures():
    order = dict(ts=datetime(2027, 1, 5, 15, 15), strategy="s", underlying="NIFTY", expiry=date(2027, 1, 26),
                 kind="FUT", strike=0, qty=65, price=25500.0)
    with pytest.raises(ValueError, match="futures"):
        run_planner([order])


# ------------------------------------------------------------------------------------------- settings and time
def test_settings_from_environment():
    cfg = mm.MarginConfig.from_env(environ={"FINFLOCK_MARGIN_EXPOSURE_NOTIONAL": "fixed",
                                            "FINFLOCK_MARGIN_EXPOSURE_NOTIONAL_FIXED": "23997.35",
                                            "FINFLOCK_MARGIN_SAFETY_BUFFER": "0.2",
                                            "FINFLOCK_MARGIN_STRESS_SPOT_MOVES": "-0.05,0,0.05"})
    assert cfg.exposure_notional == "fixed" and cfg.exposure_notional_fixed == 23997.35
    assert cfg.safety_buffer == 0.2 and cfg.stress_spot_moves == (-0.05, 0.0, 0.05)
    exposure = mm.ZerodhaMarginCalculator(cfg=cfg).margin(BOOKS["short_ce_25500"], MKT, standalone=False).exposure
    assert exposure == pytest.approx(31196.555, abs=0.01)
    assert mm.MarginConfig.from_env(environ={}) == mm.MarginConfig()


def test_default_exposure_is_previous_close():
    cfg = mm.MarginConfig.from_env(environ={})
    assert cfg.exposure_notional == "prev_close"
    exposure = mm.ZerodhaMarginCalculator(cfg=cfg).margin(BOOKS["short_ce_25500"], MKT, standalone=False).exposure
    assert exposure == pytest.approx(0.02 * MKT.prev_close * 65, abs=0.01)


@pytest.mark.parametrize("environ", [{"FINFLOCK_MARGIN_EXPOSURE_NOTIONAL": "last_trade"},
                                     {"FINFLOCK_MARGIN_EXPOSURE_NOTIONAL": "fixed"}])
def test_bad_exposure_setting_is_refused(environ):
    with pytest.raises(ValueError):
        mm.MarginConfig.from_env(environ=environ)


def test_aware_times_are_read_in_ist():
    aware = replace(MKT, now=datetime(2026, 12, 23, 5, 40, tzinfo=timezone.utc))   # 11:10 IST
    book = BOOKS["iron_condor_25100_25200_25700_25800"]
    assert CALC.margin(book, aware).as_dict() == CALC.margin(book, MKT).as_dict()
    expiry_morning = replace(MKT, now=datetime(2026, 12, 29, 3, 45, tzinfo=timezone.utc))   # 09:15 IST
    assert CALC.margin(book, expiry_morning, standalone=False).expiry_day_elm > 0
