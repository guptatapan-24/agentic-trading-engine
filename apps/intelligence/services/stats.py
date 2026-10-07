"""Honest statistics (R5): always n, always an interval, deterministic (seeded) so reprocessing is idempotent.
numpy is imported lazily to keep the web process light."""
import math


def mean(values):
    return sum(values) / len(values) if values else None


def bootstrap_ci(values, seed=0, resamples=1000, alpha=0.05):
    """(mean, low, high). With fewer than 2 values the interval is None: one number has no spread."""
    if not values:
        return None, None, None
    m = mean(values)
    if len(values) < 2:
        return m, None, None
    import numpy as np

    rng = np.random.default_rng(seed)
    data = np.asarray(values, dtype=float)
    means = rng.choice(data, size=(resamples, len(data)), replace=True).mean(axis=1)
    return float(m), float(np.quantile(means, alpha / 2)), float(np.quantile(means, 1 - alpha / 2))


def diff_ci(a, b, seed=0, resamples=1000, alpha=0.05):
    """Mean(a) - mean(b) with a bootstrap interval; None parts when either side has fewer than 2 values."""
    if not a or not b:
        return None, None, None
    delta = mean(a) - mean(b)
    if len(a) < 2 or len(b) < 2:
        return delta, None, None
    import numpy as np

    rng = np.random.default_rng(seed)
    xa, xb = np.asarray(a, dtype=float), np.asarray(b, dtype=float)
    diffs = (rng.choice(xa, size=(resamples, len(xa))).mean(axis=1) - rng.choice(xb, size=(resamples, len(xb))).mean(axis=1))
    return float(delta), float(np.quantile(diffs, alpha / 2)), float(np.quantile(diffs, 1 - alpha / 2))


def beta_mean(alpha, beta):
    return alpha / (alpha + beta)


def brier(pairs):
    """pairs of (predicted probability, outcome 0/1)."""
    return sum((p - o) ** 2 for p, o in pairs) / len(pairs) if pairs else None


def finite(value):
    return value is not None and not (isinstance(value, float) and (math.isnan(value) or math.isinf(value)))
