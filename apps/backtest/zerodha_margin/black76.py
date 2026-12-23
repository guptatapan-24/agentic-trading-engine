"""Black-76 implied volatility and delta, ported from nfo_pipeline/transform.py.

Pure Python (no numpy/scipy) so the broker image stays small. Same method as
the nightly pipeline: no-arbitrage bounds check, 60-step bisection on
[1e-4, 5.0], and a repricing residual check; a quote that fails either gives
no IV rather than a misleading one.

Black-76 prices an option on the forward F:
    call = e^{-rT} (F N(d1) - K N(d2)),  put = e^{-rT} (K N(-d2) - F N(-d1))
    d1 = (ln(F/K) + sigma^2 T / 2) / (sigma sqrt T),  d2 = d1 - sigma sqrt T
The reported delta is the forward (undiscounted) delta N(d1) / N(d1) - 1,
which is the sensitivity to the underlying index when F is the carry-implied
forward of that index (see README "Simulation assumptions").
"""

import math

SQRT2 = math.sqrt(2.0)
YEAR_SECONDS = 365.0 * 86400.0
LOW_VOL, HIGH_VOL, ITERATIONS = 1e-4, 5.0, 60
#: Relative repricing tolerance; the pipeline uses an absolute 1e-5 on rupee prices.
RESIDUAL_TOLERANCE = 1e-4


def norm_cdf(x):
    return 0.5 * (1.0 + math.erf(x / SQRT2))


def black76_price(forward, strike, years, rate, vol, is_call):
    if years <= 0 or vol <= 0:
        intrinsic = max(0.0, forward - strike) if is_call else max(0.0, strike - forward)
        return math.exp(-rate * max(years, 0.0)) * intrinsic
    sqrt_t = math.sqrt(years)
    d1 = (math.log(forward / strike) + 0.5 * vol * vol * years) / (vol * sqrt_t)
    d2 = d1 - vol * sqrt_t
    discount = math.exp(-rate * years)
    if is_call:
        return discount * (forward * norm_cdf(d1) - strike * norm_cdf(d2))
    return discount * (strike * norm_cdf(-d2) - forward * norm_cdf(-d1))


def black76_delta(forward, strike, years, vol, is_call):
    if years <= 0 or vol <= 0:
        if is_call:
            return 1.0 if forward > strike else 0.0
        return -1.0 if forward < strike else 0.0
    d1 = (math.log(forward / strike) + 0.5 * vol * vol * years) / (vol * math.sqrt(years))
    return norm_cdf(d1) if is_call else norm_cdf(d1) - 1.0


def implied_vol(premium, forward, strike, years, rate, is_call):
    """Implied volatility, or None when the premium is outside no-arbitrage bounds or does not reprice."""
    try:
        premium, forward, strike, years = float(premium), float(forward), float(strike), float(years)
    except (TypeError, ValueError):
        return None
    if not all(math.isfinite(v) for v in (premium, forward, strike, years)):
        return None
    if premium <= 0 or forward <= 0 or strike <= 0 or years <= 0:
        return None
    discount = math.exp(-rate * years)
    lower = discount * (max(0.0, forward - strike) if is_call else max(0.0, strike - forward))
    upper = discount * (forward if is_call else strike)
    if premium < lower - 1e-8 or premium > upper + 1e-8:
        return None
    low, high = LOW_VOL, HIGH_VOL
    for _ in range(ITERATIONS):
        mid = (low + high) / 2.0
        if black76_price(forward, strike, years, rate, mid, is_call) < premium:
            low = mid
        else:
            high = mid
    sigma = (low + high) / 2.0
    residual = abs(black76_price(forward, strike, years, rate, sigma, is_call) - premium)
    if residual > max(1e-5, RESIDUAL_TOLERANCE * premium):
        return None
    return sigma


def years_between(start, end):
    return max(0.0, (end - start).total_seconds() / YEAR_SECONDS)


def implied_forward(spot, future_price, years_option, years_future):
    """Forward at the option expiry from the matching future's carry: S * (F_f / S)^(T_o / T_f)."""
    if not spot or spot <= 0:
        return future_price
    if not future_price or future_price <= 0 or years_future <= 0:
        return None
    return spot * (future_price / spot) ** (years_option / years_future)


def parity_forward(strike, call_mid, put_mid, years, rate):
    """Forward from put-call parity at one strike: F = K + e^{rT} (C - P)."""
    if call_mid is None or put_mid is None or call_mid <= 0 or put_mid <= 0:
        return None
    value = strike + math.exp(rate * years) * (call_mid - put_mid)
    return value if value > 0 else None
