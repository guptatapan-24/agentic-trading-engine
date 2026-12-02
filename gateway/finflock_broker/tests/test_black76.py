import math

import pytest

from broker.finflock import black76


@pytest.mark.parametrize("is_call", [True, False])
@pytest.mark.parametrize("strike", [24000.0, 26000.0, 28000.0])
@pytest.mark.parametrize("vol", [0.08, 0.14, 0.35])
def test_iv_round_trip(is_call, strike, vol):
    forward, years, rate = 26000.0, 21 / 365.0, 0.065
    price = black76.black76_price(forward, strike, years, rate, vol, is_call)
    if price < 0.05:
        pytest.skip("premium below one tick")
    solved = black76.implied_vol(price, forward, strike, years, rate, is_call)
    assert solved == pytest.approx(vol, rel=1e-6)


def test_delta_atm_and_parity():
    forward, years, vol = 26000.0, 30 / 365.0, 0.15
    call = black76.black76_delta(forward, 26000.0, years, vol, True)
    put = black76.black76_delta(forward, 26000.0, years, vol, False)
    # At the money d1 = sigma sqrt(T) / 2.
    assert call == pytest.approx(black76.norm_cdf(vol * math.sqrt(years) / 2), rel=1e-12)
    assert call - put == pytest.approx(1.0)
    assert 0 < call < 1 and -1 < put < 0


def test_price_outside_arbitrage_bounds_has_no_iv():
    assert black76.implied_vol(0.01, 26000, 24000, 0.1, 0.065, True) is None  # below intrinsic
    assert black76.implied_vol(30000, 26000, 24000, 0.1, 0.065, True) is None  # above forward
    assert black76.implied_vol(0, 26000, 26000, 0.1, 0.065, True) is None


def test_put_call_parity_forward_recovers_forward():
    forward, strike, years, rate, vol = 26150.0, 26000.0, 0.05, 0.065, 0.13
    call = black76.black76_price(forward, strike, years, rate, vol, True)
    put = black76.black76_price(forward, strike, years, rate, vol, False)
    assert black76.parity_forward(strike, call, put, years, rate) == pytest.approx(forward, rel=1e-9)


def test_implied_forward_from_future_carry():
    # Future 1 month out at 1% carry; the option expires halfway: half the carry.
    assert black76.implied_forward(26000.0, 26260.0, 0.5, 1.0) == pytest.approx(26000 * 1.01 ** 0.5)
