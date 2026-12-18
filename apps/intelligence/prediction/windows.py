"""The arithmetic of a forecast: what happened over every past stretch of the same length, weighted by how similar the
market was when that stretch began. Deterministic (seeded), no look-ahead, numpy only.
"""
import math

LOW, MIDDLE, HIGH = 0.10, 0.50, 0.90   # the range covers 80% of past stretches
BLOCK = 5                              # sessions kept together, so winning and losing streaks stay intact
DRAWS = 4000
UNIFORM_SHARE = 0.25                   # every past stretch keeps some weight: no day is ever "the only similar one"
SIMILAR = 0.5                          # kernel value from which a stretch counts as a similar market
STATE = ("log_volatility", "iv_rank", "trend_strength", "return_20_days")


def state_of(numbers):
    """The market in four numbers; None where a number was not measured."""
    volatility = numbers.get("actual_volatility_pct") or numbers.get("typical_daily_range_pct")
    return (math.log(volatility) if volatility and volatility > 0 else None, numbers.get("iv_rank"),
            numbers.get("trend_strength_adx"), numbers.get("return_20_days_pct"))


def similarity(states, now):
    """One value in (0, 1] per past state. Each number is measured in its own usual spread; a missing number is skipped."""
    import numpy as np

    table = np.array([[np.nan if v is None else float(v) for v in row] for row in states], dtype=float).reshape(-1, len(STATE))
    today = np.array([np.nan if v is None else float(v) for v in now], dtype=float)
    if not len(table):
        return np.zeros(0)
    known = ~np.isnan(table)
    count = np.maximum(known.sum(axis=0), 1)
    mean = np.where(known, table, 0).sum(axis=0) / count
    spread = np.sqrt(np.where(known, (table - mean) ** 2, 0).sum(axis=0) / count)
    usable = known & ~np.isnan(today) & (spread > 1e-9)
    distance = np.where(usable, ((np.where(known, table, 0) - np.nan_to_num(today)) / np.where(spread > 1e-9, spread, 1)) ** 2, 0)
    used = usable.sum(axis=1)
    # A state with nothing to compare is neither similar nor different.
    return np.where(used > 0, np.exp(-distance.sum(axis=1) / np.maximum(used, 1)), SIMILAR / 2)


def weights_from(kernel):
    import numpy as np

    total = kernel.sum()
    n = len(kernel)
    if n == 0 or total <= 0:
        return np.full(n, 1 / n) if n else kernel
    return UNIFORM_SHARE / n + (1 - UNIFORM_SHARE) * kernel / total


def weighted_quantiles(values, weights, levels=(LOW, MIDDLE, HIGH)):
    import numpy as np

    order = np.argsort(values, kind="stable")
    v, w = np.asarray(values, dtype=float)[order], np.asarray(weights, dtype=float)[order]
    position = (np.cumsum(w) - 0.5 * w) / w.sum()
    return [float(np.interp(level, position, v)) for level in levels]


def stretch_sums(daily, length, end):
    """Sum of `daily` over every stretch [t, t+length) that was complete before index `end`."""
    import numpy as np

    cumulative = np.concatenate([[0.0], np.cumsum(np.asarray(daily[:end], dtype=float))])
    return cumulative[length:] - cumulative[:-length] if end >= length else np.zeros(0)


def outcomes(daily, states, end, horizon, similar=True, seed=0, chance=None):
    """(values, weights, kernel) of `horizon` sessions starting at index `end`, using only what was known before it.

    daily[i] is the result of session i; states[i] the market at the close of session i. A stretch starting at session t
    began in the market of t-1, exactly as today's forecast begins in the market of the last completed session.
    Up to 5 sessions, past stretches are used directly. Longer horizons chain blocks of 5: the first starts in a market like
    today's, later ones in any market, because similarity fades. `chance` (from the learning engine) is the probability that
    a stretch with a result ends positive: past winning and losing stretches are re-weighted to agree with it.
    """
    import numpy as np

    length = min(horizon, BLOCK)
    sums = stretch_sums(daily, length, end)[1:]     # the stretch starting at session 0 has no earlier market
    if not len(sums):
        return sums, sums, sums
    if similar:
        kernel = similarity(states[:len(sums)], states[end - 1])
        weights = weights_from(kernel)
    else:
        kernel = np.full(len(sums), SIMILAR)
        weights = np.full(len(sums), 1 / len(sums))
    if chance is not None:
        won, lost = sums > 0, sums < 0
        if won.any() and lost.any():
            up, down = weights[won].sum(), weights[lost].sum()
            weights = weights * np.where(won, chance * (up + down) / up, np.where(lost, (1 - chance) * (up + down) / down, 1))
    if horizon <= BLOCK:
        return sums, weights, kernel
    rng = np.random.default_rng(seed)
    total = rng.choice(sums, size=DRAWS, p=weights / weights.sum())
    left = horizon - BLOCK
    while left > 0:
        part = min(left, BLOCK)
        total = total + rng.choice(stretch_sums(daily, part, end), size=DRAWS)
        left -= part
    return total, np.full(DRAWS, 1 / DRAWS), kernel


def pinball(actual, quantiles, levels=(LOW, MIDDLE, HIGH)):
    """Average quantile loss: lower is better. Rewards ranges that are both right and narrow."""
    return sum(max(level * (actual - q), (level - 1) * (actual - q)) for q, level in zip(quantiles, levels)) / len(levels)
