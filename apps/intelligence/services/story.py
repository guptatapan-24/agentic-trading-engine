"""The trade story (readability redesign, REDESIGN_CONTRACTS.md section 1, version S1).

One deterministic answer to "why did this trade make or lose money?": the outcome, the structure actually held, the
model's own entry checks, a ranked list of reasons with an approximate rupee impact, a P&L attribution, the news that
arrived while it was open, and a verdict that separates decision quality from outcome (R5).

* No LLM and no network. Reads intel_ rows (episode, legs, metrics, frozen evidence, live snapshots, alerts) and, read-only,
  the engine's OptionSelectionSnapshot (planned legs) and option templates. Every engine read uses `.values_list()`.
* Works for OPEN trades (from live snapshots, "so far") and closed ones (frozen evidence plus snapshots).
* Never raises: any failure returns {"version": "S1", "available": False, "reason": ...}.

P&L attribution is APPROXIMATE and labelled so. Live IV is not stored between evaluations (CLAUDE.md section 5), so for
each sampled snapshot each option leg's implied volatility is back-solved from its mark and the underlying with
Black-Scholes (rate / dividend from the strategy's `rps_pop_risk_free_rate` / `rps_pop_dividend_yield`, else the engine
defaults 0.068 / 0.012 from option_analytics/entry_signal.py). Each step's change in mark is split into price
(delta + gamma), time (theta) and volatility (vega); costs are the recorded commissions and slippage is the recorded
per-leg slippage (bps x reference price x quantity x multiplier). Whatever does not fit (step error, the walk from the
fill to the first sample and from the last sample to the exit fill, legs without a solvable IV) is `other`, by
construction: price + time + volatility + costs + slippage + other == net P&L.
"""
import logging
import math
from collections import Counter
from datetime import date, datetime, time as dtime, timedelta, timezone as dt_utc
from zoneinfo import ZoneInfo

from django.utils import timezone

from .plain import fmt_money, fmt_pct, fmt_when

logger = logging.getLogger(__name__)

VERSION = "S1"
MAX_POINTS = 600                 # snapshots used for the path and the attribution (evenly spaced + extrema)
DEFAULT_RISK_FREE = 0.068        # engine default `rps_pop_risk_free_rate` (strategies/option_analytics/entry_signal.py)
DEFAULT_DIVIDEND = 0.012         # engine default `rps_pop_dividend_yield`
DEFAULT_GIVEBACK = 0.25          # live.py soft_exit_default_giveback (the plugin's own value wins when set)
NEAR_STRIKE_PCT = 1.0            # live.py strike_proximity_medium_pct
YEAR_SECONDS = 365.0 * 86400.0
EXPIRY_CLOSE = {"INR": (dtime(15, 30), "Asia/Kolkata"), "USD": (dtime(16, 0), "America/New_York")}

REASON_CODES = (
    "ENTERED_AGAINST_MODEL", "INCOMPLETE_STRUCTURE", "PRICE_NEAR_SHORT_STRIKE", "PRICE_BREACHED_SHORT_STRIKE",
    "TIME_DECAY", "PRICE_MOVE", "VOLATILITY_CHANGE", "SLIPPAGE", "COSTS", "GAVE_BACK_PROFIT", "EXIT_TIMING",
    "NEWS_WINDOW_IMPACT", "EVENT_DURING_TRADE", "QUOTES_STALE",
)
VERDICT_LABELS = {"GOOD_TRADE": "Good trade", "LUCKY_WIN": "Lucky win", "UNLUCKY_LOSS": "Unlucky loss",
                  "BAD_TRADE": "Bad trade", "NOT_ENOUGH_INFO": "Not enough information"}
GATES = {
    # key: (name, plain meaning, enforced by the engine)
    "rps": ("Entry score (RPS)", "Is option premium rich and is price likely to stay in range?", True),
    "iv_score": ("Volatility score (IV score)", "Are options expensive compared with their own history?", True),
    "tqs": ("Trade quality (TQS)", "A checklist score for how good the setup is.", False),
    "breach_up": ("Chance of breaking above", "The model's chance the price crosses the sold call before expiry.", True),
    "breach_down": ("Chance of breaking below", "The model's chance the price crosses the sold put before expiry.", True),
}
EXIT_WORDS = {
    "SIGNAL": "the strategy's exit signal", "SOFT_EXIT": "a soft-exit rule", "EXPIRY_RULE": "the expiry-day exit rule",
    "HOLD_PERIOD": "the holding-period limit", "FLATTEN": "an operator flatten", "MANUAL": "a manual order",
    "BROKER_IMPORT": "a broker-imported order", "KILL_SWITCH": "the kill switch",
    "EXPIRED_NO_FILL": "expiry without a closing fill", "UNKNOWN": "an unrecorded reason",
}
DRIVER_WORDS = {"TIME_DECAY": "time decay", "PRICE_MOVE": "the move in the underlying", "VOLATILITY_CHANGE": "a change in volatility",
                "COSTS": "costs", "SLIPPAGE": "slippage", "GAVE_BACK_PROFIT": "giving back profit",
                "NEWS_WINDOW_IMPACT": "moves after news"}


# ------------------------------------------------------------------------------------------------
# small helpers
# ------------------------------------------------------------------------------------------------
def _f(value):
    if value is None or isinstance(value, bool):
        return None
    try:
        out = float(value)
    except (TypeError, ValueError):
        return None
    return None if math.isnan(out) or math.isinf(out) else out


def _r(value, digits=2):
    value = _f(value)
    return None if value is None else round(value, digits)


def _iso(moment):
    return moment.isoformat() if hasattr(moment, "isoformat") else moment


def _unavailable(reason):
    return {"version": VERSION, "available": False, "reason": str(reason)[:200]}


def _role_of(side, right):
    if right not in ("C", "P"):
        return "LONG" if side == "BUY" else "SHORT"
    return f"{'SHORT' if side == 'SELL' else 'LONG'}_{'CALL' if right == 'C' else 'PUT'}"


def _role_words(role):
    return str(role).replace("_", " ").lower()


def _expiry_moment(expiration, currency):
    if expiration is None:
        return None
    if isinstance(expiration, str):
        try:
            expiration = date.fromisoformat(expiration[:10])
        except ValueError:
            return None
    close, zone = EXPIRY_CLOSE.get(currency, (dtime(23, 59), "UTC"))
    return datetime.combine(expiration, close, tzinfo=ZoneInfo(zone)).astimezone(dt_utc.utc)


# ------------------------------------------------------------------------------------------------
# loading (read-only)
# ------------------------------------------------------------------------------------------------
def _leg_dicts(episode):
    rows = episode.legs.all().values(
        "instrument_id", "symbol", "right", "strike", "expiration", "multiplier", "entry_side", "entry_quantity",
        "entry_avg_price", "exit_quantity", "exit_avg_price", "commission", "entry_reference_price",
        "exit_reference_price", "entry_slippage_bps", "exit_slippage_bps", "first_fill_at", "last_fill_at")
    return [{"instrument_id": r["instrument_id"], "symbol": r["symbol"], "right": r["right"] or "",
             "strike": _f(r["strike"]), "expiration": r["expiration"], "multiplier": _f(r["multiplier"]) or 1.0,
             "side": r["entry_side"], "entry_qty": _f(r["entry_quantity"]) or 0.0, "entry_avg": _f(r["entry_avg_price"]),
             "exit_qty": _f(r["exit_quantity"]) or 0.0, "exit_avg": _f(r["exit_avg_price"]),
             "commission": _f(r["commission"]) or 0.0, "entry_ref": _f(r["entry_reference_price"]),
             "exit_ref": _f(r["exit_reference_price"]), "entry_slip_bps": _f(r["entry_slippage_bps"]),
             "exit_slip_bps": _f(r["exit_slippage_bps"]), "first_at": r["first_fill_at"], "last_at": r["last_fill_at"]}
            for r in rows]


def legs_from_summary(summary, instruments):
    """Leg dicts from the episode builder's in-memory summary (metrics path, before the rows are rewritten)."""
    out = []
    for leg in summary["legs"].values():
        instrument = instruments.get(leg["instrument_id"])
        option = None
        try:
            option = instrument.option_contract if instrument is not None else None
        except Exception:
            option = None
        entry_qty, exit_qty = _f(leg["entry_qty"]) or 0.0, _f(leg["exit_qty"]) or 0.0
        out.append({
            "instrument_id": leg["instrument_id"], "symbol": leg["symbol"], "right": getattr(option, "right", "") or "",
            "strike": _f(getattr(option, "strike", None)), "expiration": getattr(option, "expiration", None),
            "multiplier": _f(leg["multiplier"]) or 1.0, "side": leg["entry_side"], "entry_qty": entry_qty,
            "entry_avg": (_f(leg["entry_notional"]) / entry_qty) if entry_qty else None, "exit_qty": exit_qty,
            "exit_avg": (_f(leg["exit_notional"]) / exit_qty) if exit_qty else None,
            "commission": _f(leg["commission"]) or 0.0, "entry_ref": _f(leg["entry_ref"]), "exit_ref": _f(leg["exit_ref"]),
            "entry_slip_bps": (_f(leg["entry_slip_w"]) / _f(leg["entry_slip_q"])) if _f(leg["entry_slip_q"]) else None,
            "exit_slip_bps": (_f(leg["exit_slip_w"]) / _f(leg["exit_slip_q"])) if _f(leg["exit_slip_q"]) else None,
            "first_at": leg["first_at"], "last_at": leg["last_at"]})
    return out


def planned_legs(snapshot_id=None, selected_legs=None, strategy=None):
    """Planned roles of the structure: the selection snapshot's legs (read-only), else the engine's option template for
    the selected strategy. [] when unknown. Each item: {"role", "instrument_id"}."""
    legs = list(selected_legs or [])
    if not legs and snapshot_id:
        try:
            from apps.strategies.models import OptionSelectionSnapshot

            row = OptionSelectionSnapshot.objects.filter(pk=snapshot_id).values_list("selected_legs", "selected_strategy").first()
            if row is not None:
                legs = list(row[0] or [])
                strategy = strategy or row[1]
        except Exception:
            legs = []
    out = [{"role": str(l.get("role") or _role_of(l.get("side"), l.get("right"))).upper(), "instrument_id": l.get("instrument_id")}
           for l in legs if isinstance(l, dict)]
    if out:
        return out
    if strategy:
        try:
            from apps.strategies.option_templates import OPTION_TEMPLATES

            template = OPTION_TEMPLATES.get(str(strategy)) or {}
            return [{"role": str(l["role"]).upper(), "instrument_id": None} for l in template.get("legs") or []]
        except Exception:
            return []
    return []


def _thin(rows):
    """Indices of at most MAX_POINTS evenly spaced rows plus first, last, best and worst."""
    n = len(rows)
    if n <= MAX_POINTS:
        return list(range(n))
    step = (n - 1) / (MAX_POINTS - 1)
    keep = {int(round(i * step)) for i in range(MAX_POINTS)}
    values = [(r[2] if r[2] is not None else 0) for r in rows]
    keep |= {0, n - 1, values.index(max(values)), values.index(min(values))}
    return sorted(keep)


def load_path(episode_id):
    """{"points": [...], "count": n, "best": (pnl, t), "worst": (pnl, t)} from EpisodeLiveSnapshot rows."""
    from apps.intelligence.models import EpisodeLiveSnapshot

    rows = list(EpisodeLiveSnapshot.objects.filter(episode_id=episode_id).order_by("observed_at", "pk")
                .values_list("pk", "observed_at", "mark_pnl", "quote_freshness"))
    out = {"points": [], "count": len(rows), "best": None, "worst": None}
    priced = [r for r in rows if r[2] is not None]
    if priced:
        best = max(priced, key=lambda r: r[2])
        worst = min(priced, key=lambda r: r[2])
        out["best"], out["worst"] = (float(best[2]), best[1]), (float(worst[2]), worst[1])
    if not rows:
        return out
    chosen = [rows[i] for i in _thin(rows)]
    details = dict((pk, (marks, distances)) for pk, marks, distances in EpisodeLiveSnapshot.objects
                   .filter(pk__in=[r[0] for r in chosen]).values_list("pk", "marks", "distances"))
    for pk, observed_at, pnl, freshness in chosen:
        marks, distances = details.get(pk, ({}, {}))
        out["points"].append({"t": observed_at, "pnl": _f(pnl), "freshness": freshness,
                              "underlying": _f((distances or {}).get("underlying")),
                              "marks": {sym: _f((m or {}).get("price")) for sym, m in (marks or {}).items()},
                              "short_strikes": (distances or {}).get("short_strikes") or [],
                              "nearest": _f((distances or {}).get("nearest_short_strike_pct"))})
    return out


def _alerts(episode_id):
    from apps.intelligence.models import LiveAlert

    return list(LiveAlert.objects.filter(episode_id=episode_id).values("rule_id", "severity", "first_seen", "last_seen", "details")[:200])


# ------------------------------------------------------------------------------------------------
# Black-Scholes (lazy numpy / scipy, as the codebase requires)
# ------------------------------------------------------------------------------------------------
def _bs_arrays(S, K, T, sigma, r, q, is_call):
    import numpy as np
    from scipy.special import ndtr

    sqrt_t = np.sqrt(T)
    d1 = (np.log(S / K) + (r - q + 0.5 * sigma * sigma) * T) / (sigma * sqrt_t)
    d2 = d1 - sigma * sqrt_t
    disc_q, disc_r = np.exp(-q * T), np.exp(-r * T)
    if is_call:
        return S * disc_q * ndtr(d1) - K * disc_r * ndtr(d2)
    return K * disc_r * ndtr(-d2) - S * disc_q * ndtr(-d1)


def implied_vols(prices, S, K, T, r, q, is_call, lo=1e-4, hi=5.0, iterations=80):
    """Vectorised bisection. NaN where the price is outside the model's range (below intrinsic, above the cap)."""
    import numpy as np

    prices, S, T = (np.asarray(x, dtype=float) for x in (prices, S, T))
    low = np.full(prices.shape, lo)
    high = np.full(prices.shape, hi)
    p_low = _bs_arrays(S, K, T, low, r, q, is_call)
    p_high = _bs_arrays(S, K, T, high, r, q, is_call)
    valid = (prices >= p_low - 1e-9) & (prices <= p_high) & (T > 0) & (S > 0) & (prices > 0)
    for _ in range(iterations):
        mid = 0.5 * (low + high)
        p_mid = _bs_arrays(S, K, T, mid, r, q, is_call)
        above = p_mid > prices
        high = np.where(above, mid, high)
        low = np.where(above, low, mid)
    out = 0.5 * (low + high)
    out[~valid] = np.nan
    return out


def greeks(S, K, T, sigma, r, q, is_call):
    """(delta, gamma, theta per year of elapsed time, vega per 1.00 of vol) as numpy arrays."""
    import numpy as np
    from scipy.special import ndtr

    sqrt_t = np.sqrt(T)
    d1 = (np.log(S / K) + (r - q + 0.5 * sigma * sigma) * T) / (sigma * sqrt_t)
    d2 = d1 - sigma * sqrt_t
    pdf = np.exp(-0.5 * d1 * d1) / math.sqrt(2 * math.pi)
    disc_q, disc_r = np.exp(-q * T), np.exp(-r * T)
    gamma = disc_q * pdf / (S * sigma * sqrt_t)
    vega = S * disc_q * pdf * sqrt_t
    decay = -S * disc_q * pdf * sigma / (2 * sqrt_t)
    if is_call:
        delta = disc_q * ndtr(d1)
        theta = decay - r * K * disc_r * ndtr(d2) + q * S * disc_q * ndtr(d1)
    else:
        delta = -disc_q * ndtr(-d1)
        theta = decay + r * K * disc_r * ndtr(-d2) - q * S * disc_q * ndtr(-d1)
    return delta, gamma, theta, vega


def _held(leg, moment):
    """Signed open quantity of a leg at a moment (entry side positive for BUY)."""
    sign = 1.0 if leg["side"] == "BUY" else -1.0
    if leg["first_at"] is not None and moment < leg["first_at"]:
        return 0.0
    qty = leg["entry_qty"]
    if leg["exit_qty"] and leg["last_at"] is not None and moment >= leg["last_at"]:
        qty = max(0.0, leg["entry_qty"] - leg["exit_qty"])
    return sign * qty


def attribute_options(points, legs, currency, r, q):
    """Sum of price / time / volatility contributions over consecutive snapshot pairs. Returns (parts, steps_used)."""
    import numpy as np

    parts = {"price": 0.0, "time": 0.0, "volatility": 0.0}
    usable = [p for p in points if p["underlying"] and p["underlying"] > 0]
    if len(usable) < 2:
        return None, 0
    times = [p["t"] for p in usable]
    S = np.array([p["underlying"] for p in usable], dtype=float)
    steps_used = 0
    for leg in legs:
        if leg["right"] not in ("C", "P") or not leg["strike"] or leg["expiration"] is None:
            continue
        expiry = _expiry_moment(leg["expiration"], currency)
        prices = np.array([p["marks"].get(leg["symbol"]) if p["marks"].get(leg["symbol"]) is not None else np.nan
                           for p in usable], dtype=float)
        T = np.array([max((expiry - t).total_seconds(), 0.0) / YEAR_SECONDS for t in times])
        is_call = leg["right"] == "C"
        K = float(leg["strike"])
        with np.errstate(all="ignore"):
            sigma = implied_vols(np.nan_to_num(prices, nan=-1.0), S, K, np.where(T > 0, T, 1e-9), r, q, is_call)
            sigma[np.isnan(prices)] = np.nan
            delta, gamma, theta, vega = greeks(S, K, np.where(T > 0, T, 1e-9), np.where(np.isnan(sigma), 0.2, sigma), r, q, is_call)
        mult = leg["multiplier"] or 1.0
        for i in range(len(usable) - 1):
            if np.isnan(sigma[i]) or np.isnan(sigma[i + 1]) or T[i] <= 0:
                continue  # unexplained: stays in "other"
            qty = _held(leg, times[i])
            if not qty:
                continue
            ds = S[i + 1] - S[i]
            dt = (times[i + 1] - times[i]).total_seconds() / YEAR_SECONDS
            scale = qty * mult
            parts["price"] += float((delta[i] * ds + 0.5 * gamma[i] * ds * ds) * scale)
            parts["time"] += float(theta[i] * dt * scale)
            parts["volatility"] += float(vega[i] * (sigma[i + 1] - sigma[i]) * scale)
            steps_used += 1
    return parts, steps_used


def slippage_cost(legs):
    """Money lost (+) or gained (-) to fills versus the order's reference price, from the recorded slippage bps."""
    total, known = 0.0, False
    for leg in legs:
        for bps, ref, qty in ((leg["entry_slip_bps"], leg["entry_ref"], leg["entry_qty"]),
                              (leg["exit_slip_bps"], leg["exit_ref"], leg["exit_qty"])):
            if bps is None or not ref or not qty:
                continue
            total += bps / 10000.0 * ref * qty * (leg["multiplier"] or 1.0)
            known = True
    return total if known else None


# ------------------------------------------------------------------------------------------------
# sections
# ------------------------------------------------------------------------------------------------
def _gates(metrics, params):
    out = []

    def add(key, value, threshold, higher_is_better=True):
        value, threshold = _f(value), _f(threshold)
        if value is None or threshold is None:
            return
        name, plain, enforced = GATES[key]
        margin = (value - threshold) if higher_is_better else (threshold - value)
        out.append({"key": key, "name": name, "plain": plain, "value": round(value, 4), "threshold": round(threshold, 4),
                    "margin": round(margin, 4), "passed": margin >= 0, "enforced": enforced})

    rps = _f(metrics.get("opt.entry_score"))
    add("rps", rps, metrics.get("opt.rps_threshold") if metrics.get("opt.rps_threshold") is not None
        else (rps - metrics["margin.rps"] if rps is not None and metrics.get("margin.rps") is not None else None))
    iv = _f(metrics.get("opt.iv_score"))
    iv_threshold = params.get("rps_iv_score_threshold")
    if iv_threshold is None and iv is not None and metrics.get("margin.iv_score") is not None:
        iv_threshold = iv - float(metrics["margin.iv_score"])
    add("iv_score", iv, iv_threshold)
    tqs = _f(metrics.get("opt.tqs"))
    tqs_threshold = params.get("rps_tqs_threshold")
    if tqs_threshold is None and tqs is not None and metrics.get("margin.tqs") is not None:
        tqs_threshold = tqs - float(metrics["margin.tqs"])
    add("tqs", tqs, tqs_threshold)
    add("breach_up", metrics.get("opt.breach_up"), params.get("rps_max_upper_breach_probability"), higher_is_better=False)
    add("breach_down", metrics.get("opt.breach_down"), params.get("rps_max_lower_breach_probability"), higher_is_better=False)
    return out


def _structure(base, legs, planned):
    filled = [l for l in legs if l["entry_qty"]]
    if base["asset_family"] != "OPTION":
        return {"strategy": base["strategy_key"], "planned_legs": 1, "filled_legs": len(filled[:1]), "missing_roles": [],
                "complete": bool(filled)}
    strategy = base.get("selected_strategy") or base["strategy_key"]
    if not planned:
        return {"strategy": strategy, "planned_legs": None, "filled_legs": len(filled), "missing_roles": [], "complete": None}
    by_id = {p["instrument_id"]: p["role"] for p in planned if p.get("instrument_id")}
    have = Counter(by_id.get(l["instrument_id"]) or _role_of(l["side"], l["right"]) for l in filled)
    missing = Counter(p["role"] for p in planned) - have
    return {"strategy": strategy, "planned_legs": len(planned), "filled_legs": len(filled),
            "missing_roles": sorted(missing.elements()), "complete": not missing and len(filled) >= len(planned)}


def _decision(base, metrics, params, structure):
    if base["asset_family"] != "OPTION":
        return {"quality": "UNKNOWN", "against_model": None, "gates": [], "band": None, "size_multiplier": None,
                "pop": None, "net_ev": None, "note": "The model's entry checks exist only for option strategies."}
    gates = _gates(metrics, params)
    band = metrics.get("opt.decision_band")
    size = _f(metrics.get("opt.size_multiplier"))
    decision = {"quality": "UNKNOWN", "against_model": None, "gates": gates, "band": band, "size_multiplier": size,
                "pop": _r(metrics.get("opt.pop"), 4), "net_ev": _r(metrics.get("opt.net_ev"))}
    if not gates and band is None:
        decision["note"] = "No entry evidence was recorded for this trade."
        return decision
    against = band == "NO_TRADE" or size == 0 or any(not g["passed"] for g in gates)
    decision["against_model"] = against
    if structure.get("complete") is None:
        decision["quality"] = "WEAK" if against else "UNKNOWN"
    else:
        decision["quality"] = "GOOD" if (not against and structure["complete"]) else "WEAK"
    return decision


def _verdict(quality, net, is_open, has_outcome):
    if quality == "UNKNOWN" or not has_outcome or net is None:
        code = "NOT_ENOUGH_INFO"
    elif quality == "GOOD":
        code = "GOOD_TRADE" if net > 0 else "UNLUCKY_LOSS"
    else:
        code = "LUCKY_WIN" if net > 0 else "BAD_TRADE"
    so_far = bool(is_open)
    label = VERDICT_LABELS[code] + (" so far" if so_far and code != "NOT_ENOUGH_INFO" else "")
    return {"code": code, "so_far": so_far, "plain": label}


def _reason(code, direction, impact, currency, confidence, plain, refs, **numbers):
    item = {"code": code, "direction": direction, "impact": None if impact is None else round(impact, 2),
            "currency": currency, "confidence": confidence, "plain": plain,
            "numbers": {k: v for k, v in numbers.items() if v is not None}, "evidence_refs": refs}
    if impact is not None:
        item["numbers"]["impact"] = round(impact, 2)
    return item


def _sign_direction(value, tiny=0.005):
    return "neutral" if abs(value) < tiny else ("helped" if value > 0 else "hurt")


def _sort_reasons(reasons):
    order = {code: i for i, code in enumerate(REASON_CODES)}
    with_value = sorted((r for r in reasons if r["impact"] is not None), key=lambda r: -abs(r["impact"]))
    without = sorted((r for r in reasons if r["impact"] is None), key=lambda r: order.get(r["code"], 99))
    return with_value + without


# ------------------------------------------------------------------------------------------------
# composition
# ------------------------------------------------------------------------------------------------
def compose(base, legs, metrics, params, planned, path, alerts, news, now):
    """Build the story from already-loaded inputs. `base` carries the episode identity and money (see `_base`)."""
    currency = base["currency"]
    is_open = base["is_open"]
    points = path["points"] if path else []
    latest = next((p for p in reversed(points) if p["pnl"] is not None), None)
    if is_open:
        net = latest["pnl"] if latest else None
        basis = "MARK" if latest else "FILLS_REALISED_ONLY"
        as_of = latest["t"] if latest else now
    else:
        net = base["net_pnl"]
        basis = base.get("pnl_basis") or "FILLS"
        as_of = base["closed_at"] or now
    risk_base = _f(metrics.get("outcome.risk_basis")) or (abs(_f(metrics.get("opt.max_loss"))) if _f(metrics.get("opt.max_loss")) else None)

    structure = _structure(base, legs, planned)
    decision = _decision(base, metrics, params, structure)

    # outcome and the P&L path ------------------------------------------------------------------
    path_values = [(p["pnl"], p["t"]) for p in points if p["pnl"] is not None]
    if path and path.get("best"):
        path_values += [path["best"], path["worst"]]
    if not is_open and net is not None and base["closed_at"] is not None:
        path_values.append((net, base["closed_at"]))
    best = max(path_values, key=lambda x: x[0]) if path_values else None
    worst = min(path_values, key=lambda x: x[0]) if path_values else None
    giveback = None
    if best is not None and best[0] > 0 and net is not None:
        giveback = round(max(0.0, (best[0] - net) / best[0] * 100.0), 2)
    max_profit, max_loss = _f(metrics.get("opt.max_profit")), _f(metrics.get("opt.max_loss"))
    trusted_limits = structure.get("complete") is True
    open_expiries = [l["expiration"] for l in legs if l["expiration"] and _held(l, now)]
    outcome = {
        "net_pnl": _r(net), "basis": basis,
        "pct_of_max_profit": _r(net / max_profit * 100.0, 1) if (trusted_limits and max_profit and net is not None and net > 0) else None,
        "pct_of_max_loss": _r(-net / abs(max_loss) * 100.0, 1) if (trusted_limits and max_loss and net is not None and net < 0) else None,
        "best_pnl": _r(best[0]) if best else None, "best_at": _iso(best[1]) if best else None,
        "worst_pnl": _r(worst[0]) if worst else None, "worst_at": _iso(worst[1]) if worst else None,
        "giveback_pct": giveback,
        "days_to_expiry": ((min(open_expiries) - now.date()).days if (is_open and open_expiries) else None),
    }
    if not trusted_limits and base["asset_family"] == "OPTION" and (max_profit or max_loss):
        outcome["limits_note"] = "Planned max profit / loss do not apply: the structure held is not the one planned."

    # attribution ------------------------------------------------------------------------------
    costs = -float(base["commissions"] or 0.0)
    slip = slippage_cost(legs)
    attribution = None
    if base["asset_family"] == "OPTION" and len(points) >= 2 and net is not None:
        r = _f(params.get("rps_pop_risk_free_rate")) if params.get("rps_pop_risk_free_rate") is not None else DEFAULT_RISK_FREE
        q = _f(params.get("rps_pop_dividend_yield")) if params.get("rps_pop_dividend_yield") is not None else DEFAULT_DIVIDEND
        parts, steps = attribute_options(points, legs, currency, r, q)
        if parts is not None and steps:
            attribution = {"price": round(parts["price"], 2), "time": round(parts["time"], 2),
                           "volatility": round(parts["volatility"], 2), "costs": round(costs, 2),
                           "slippage": round(-(slip or 0.0), 2), "other": 0.0, "method": "BS_BACKSOLVED_IV",
                           "snapshots_used": len(points), "steps_used": steps, "approximate": True,
                           "risk_free_rate": r, "dividend_yield": q, "total": round(net, 2)}
            attribution["other"] = round(net - sum(attribution[k] for k in ("price", "time", "volatility", "costs", "slippage")), 2)
    elif base["asset_family"] != "OPTION" and net is not None and (len(points) >= 1 or not is_open):
        price = net - costs + (slip or 0.0)
        attribution = {"price": round(price, 2), "time": 0.0, "volatility": 0.0, "costs": round(costs, 2),
                       "slippage": round(-(slip or 0.0), 2), "other": 0.0, "method": "STOCK_PRICE_ONLY",
                       "snapshots_used": len(points), "approximate": True, "total": round(net, 2)}
        attribution["other"] = round(net - sum(attribution[k] for k in ("price", "time", "volatility", "costs", "slippage")), 2)

    flags = set(base.get("flags") or [])
    stale = any(a["rule_id"] == "QUOTE_STALENESS" for a in alerts)
    attr_confidence = "low" if (stale or "PAPER_DELAYED_DATA" in flags or (attribution and attribution.get("snapshots_used", 0) < 10)) else "approx"

    # reasons ----------------------------------------------------------------------------------
    reasons = []
    money = lambda v: fmt_money(v, currency)  # noqa: E731
    underlying = base.get("underlying_symbol") or "the underlying"
    if decision.get("against_model"):
        details = []
        if decision["band"] == "NO_TRADE":
            details.append("the model said NO TRADE")
        if decision["size_multiplier"] == 0:
            details.append("the model's size was 0")
        for gate in decision["gates"]:
            if not gate["passed"]:
                if gate["key"].startswith("breach"):
                    details.append(f"{gate['name'].lower()} {fmt_pct(gate['value'] * 100, 0)} was above the allowed {fmt_pct(gate['threshold'] * 100, 0)}")
                else:
                    details.append(f"{gate['name'].split(' (')[0].lower()} {gate['value']:.2f} was below the required {gate['threshold']:.2f}")
        reasons.append(_reason("ENTERED_AGAINST_MODEL", "hurt", None, currency, "high",
                               "Entered against the model's advice: " + "; ".join(details) + ".", ["story.decision.gates", "story.decision.band"]))
    if structure.get("complete") is False:
        missing = ", ".join(_role_words(r) for r in structure["missing_roles"]) or "a leg"
        reasons.append(_reason("INCOMPLETE_STRUCTURE", "hurt", None, currency, "high",
                               f"Only {structure['filled_legs']} of {structure['planned_legs']} legs filled (missing: {missing}), "
                               "so the risk is not the one planned.", ["story.structure.missing_roles"],
                               filled_legs=structure["filled_legs"], planned_legs=structure["planned_legs"]))
    nearest = None
    for p in points:
        for item in p["short_strikes"]:
            pct = _f(item.get("distance_pct"))
            if pct is not None and (nearest is None or pct < nearest[0]):
                nearest = (pct, p["t"], item)
    min_short_distance = round(nearest[0], 4) if nearest else None
    if nearest is not None:
        pct, moment, item = nearest
        word = "call" if item.get("right") == "C" else "put"
        strike = _r(item.get("strike"))
        if pct <= 0:
            reasons.append(_reason("PRICE_BREACHED_SHORT_STRIKE", "hurt", None, currency, "approx",
                                   f"{underlying} crossed the sold {word} at {strike:g} ({fmt_when(moment)}).",
                                   ["story.min_short_distance_pct"], distance_pct=round(pct, 2), strike=strike))
        elif pct <= NEAR_STRIKE_PCT:
            reasons.append(_reason("PRICE_NEAR_SHORT_STRIKE", "hurt", None, currency, "approx",
                                   f"{underlying} came within {fmt_pct(pct, 2)} of the sold {word} at {strike:g} ({fmt_when(moment)}).",
                                   ["story.min_short_distance_pct"], distance_pct=round(pct, 2), strike=strike))
    if attribution is not None and attribution["method"] == "BS_BACKSOLVED_IV":
        for code, key, noun in (("TIME_DECAY", "time", "Time decay"), ("PRICE_MOVE", "price", f"The move in {underlying}"),
                                ("VOLATILITY_CHANGE", "volatility", "A change in implied volatility")):
            value = attribution[key]
            if abs(value) < 0.01:
                continue
            verb = "added about" if value > 0 else "cost about"
            reasons.append(_reason(code, _sign_direction(value), value, currency, attr_confidence,
                                   f"{noun} {verb} {money(value)}.", [f"story.attribution.{key}"]))
    if slip is not None and abs(slip) >= 0.01:
        reasons.append(_reason("SLIPPAGE", "hurt" if slip > 0 else "helped", -slip, currency, "high",
                               (f"Fills were worse than the expected prices by about {money(slip)}." if slip > 0
                                else f"Fills were better than the expected prices by about {money(slip)}."),
                               ["story.attribution.slippage"]))
    if costs:
        credit = _f(metrics.get("opt.entry_cash"))
        share = f" ({fmt_pct(-costs / credit * 100, 2)} of the credit)" if credit and credit > 0 else ""
        reasons.append(_reason("COSTS", "hurt", costs, currency, "high", f"Brokerage and fees cost {money(costs)}{share}.",
                               ["story.attribution.costs"]))
    soft_level = _f(params.get("dynamic_exit_soft_max_giveback")) or DEFAULT_GIVEBACK
    if giveback is not None and best is not None and giveback >= soft_level * 100.0:
        given = best[0] - net
        reasons.append(_reason("GAVE_BACK_PROFIT", "hurt", -given, currency, "approx",
                               f"Peak profit was {money(best[0])} ({fmt_when(best[1])}); {money(given)} ({fmt_pct(giveback, 1)}) "
                               f"of it was given back.", ["story.outcome.giveback_pct", "story.outcome.best_pnl"],
                               giveback_pct=giveback, best_pnl=round(best[0], 2), level_pct=round(soft_level * 100, 1)))
    if not is_open and base.get("exit_reason"):
        reasons.append(_reason("EXIT_TIMING", "neutral", None, currency, "high",
                               f"Closed by {EXIT_WORDS.get(base['exit_reason'], EXIT_WORDS['UNKNOWN'])}"
                               + (f" ({base['exit_subtype'].replace('_', ' ').lower()})." if base.get("exit_subtype") else "."),
                               ["story.exit_reason"]))
    news_items = list(news or [])
    news_hit = None
    if news is not None:
        news_hit = False
        best_news = None
        for item in news_items:
            reaction = item.get("reaction") or {}
            mine = next((t for t in item.get("trades") or [] if t.get("episode_id") == base["id"] and t.get("pnl_change") is not None), None)
            if reaction.get("label") in ("BIG", "SMALL") and mine is not None:
                news_hit = True
            if mine is not None and (best_news is None or abs(mine["pnl_change"]) > abs(best_news[1]["pnl_change"])):
                best_news = (item, mine)
        if best_news is not None and abs(best_news[1]["pnl_change"]) >= 0.01:
            item, mine = best_news
            change = mine["pnl_change"]
            window = (item.get("reaction") or {}).get("window_minutes") or 30
            reasons.append(_reason("NEWS_WINDOW_IMPACT", _sign_direction(change), change, currency, "low",
                                   f"In the {window} minutes after \"{item.get('title', '')[:90]}\", this trade "
                                   f"{'gained' if change > 0 else 'lost'} {money(change)}. That is timing, not proof of cause.",
                                   [f"story.news.{news_items.index(item)}.trades"]))
    if metrics.get("ctx.event_in_hold") is True:
        reasons.append(_reason("EVENT_DURING_TRADE", "neutral", None, currency, "high",
                               "A scheduled market event fell inside the holding period.", ["story.ctx.event_in_hold"]))
    if stale:
        reasons.append(_reason("QUOTES_STALE", "data", None, currency, "high",
                               "Prices were stale for part of the trade, so the live numbers are less certain.", ["story.alerts.QUOTE_STALENESS"]))
    reasons = _sort_reasons(reasons)

    verdict = _verdict(decision["quality"], net, is_open, net is not None and (not is_open or latest is not None))
    story = {
        "version": VERSION, "available": True, "as_of": _iso(as_of), "is_open": is_open, "currency": currency,
        "episode_id": base["id"], "outcome": outcome, "structure": structure, "decision": decision, "reasons": reasons,
        "attribution": attribution, "news": news_items, "verdict": verdict,
        "min_short_distance_pct": min_short_distance, "news_hit": news_hit, "risk_base": risk_base,
        "flags": sorted(flags),
    }
    story["headline_template"] = _headline(story, net, is_open, underlying)
    story["next_time_template"] = _next_time(story, soft_level)
    return story


def _headline(story, net, is_open, underlying):
    currency = story["currency"]
    if net is None:
        lead = "No live price yet" if is_open else "Result not known"
    elif is_open:
        lead = f"{'Up' if net > 0 else 'Down' if net < 0 else 'Flat'} {fmt_money(net, currency)} so far" if net else "Flat so far"
    else:
        lead = f"{'Made' if net > 0 else 'Lost'} {fmt_money(net, currency)}" if net else "Broke even"
    text = lead
    if net:
        driver = next((r for r in story["reasons"] if r["impact"] is not None and r["code"] in DRIVER_WORDS
                       and (r["impact"] > 0) == (net > 0)), None)
        if driver is not None:
            text += f", mainly from {DRIVER_WORDS[driver['code']]}"
    caveats = []
    if story["decision"].get("against_model"):
        caveats.append("it was entered against the model's advice")
    if story["structure"].get("complete") is False:
        caveats.append(f"only {story['structure']['filled_legs']} of {story['structure']['planned_legs']} legs filled")
    if caveats:
        text += ", but " + " and ".join(caveats)
    return text + "."


def _next_time(story, soft_level):
    codes = {r["code"]: r for r in story["reasons"]}
    out = []
    if "ENTERED_AGAINST_MODEL" in codes:
        out.append("Skip setups the model marks NO TRADE." if story["decision"].get("band") == "NO_TRADE"
                   else "Skip entries that fail the model's entry checks.")
    if "INCOMPLETE_STRUCTURE" in codes:
        out.append("Do not hold a partial structure: make sure every planned leg fills, or exit.")
    if "GAVE_BACK_PROFIT" in codes:
        out.append(f"Take profit when giveback passes {fmt_pct(soft_level * 100, 0)}.")
    if "PRICE_BREACHED_SHORT_STRIKE" in codes or "PRICE_NEAR_SHORT_STRIKE" in codes:
        out.append("Watch the distance to the sold strikes and act before they are reached.")
    slip = codes.get("SLIPPAGE")
    if slip is not None and slip["direction"] == "hurt" and len(out) < 3:
        out.append("Use limit orders or wait for tighter quotes when spreads are wide.")
    return out[:3]


# ------------------------------------------------------------------------------------------------
# public entry points
# ------------------------------------------------------------------------------------------------
def _base(episode, metrics, pack):
    pack_episode = (pack or {}).get("episode") or {}
    selected = metrics.get("opt.selected_strategy") or (((pack or {}).get("decision_evidence") or {}).get("option_selection") or {}).get("selected_strategy")
    return {
        "id": episode.pk, "is_open": episode.status == "OPEN", "currency": episode.currency,
        "asset_family": episode.asset_family, "strategy_key": episode.strategy_key, "selected_strategy": selected,
        "underlying_symbol": episode.instrument_symbol, "net_pnl": _f(episode.net_pnl), "commissions": _f(episode.commissions),
        "pnl_basis": episode.pnl_basis, "closed_at": episode.closed_at, "opened_at": episode.opened_at,
        "exit_reason": episode.exit_reason or pack_episode.get("exit_reason"), "exit_subtype": episode.exit_subtype,
        "flags": list(episode.data_quality_flags or []), "execution_mode": episode.execution_mode,
    }


def _params(episode, pack):
    params = (pack or {}).get("params")
    if isinstance(params, dict) and params:
        return params
    try:
        from apps.strategies.models import StrategyInstance

        row = StrategyInstance.objects.filter(pk=episode.instance_id).values_list("parameters", flat=True).first()
        return dict(row or {})
    except Exception:
        return {}


def build_story(episode, *, now=None, include_news=True):
    """The S1 story for one episode (open or closed). Never raises."""
    try:
        now = now or timezone.now()
        if episode is None or getattr(episode, "pk", None) is None:
            return _unavailable("no such trade")
        from apps.intelligence.models import EpisodeEvidenceSnapshot, EpisodeMetrics

        metrics = EpisodeMetrics.objects.filter(episode_id=episode.pk).values_list("metrics", flat=True).first() or {}
        pack = EpisodeEvidenceSnapshot.objects.filter(episode_id=episode.pk).values_list("pack", flat=True).first() or {}
        legs = _leg_dicts(episode)
        if not legs:
            return _unavailable("this trade has no legs recorded yet")
        base = _base(episode, metrics, pack)
        params = _params(episode, pack)
        planned = planned_legs(episode.option_selection_snapshot_id, strategy=base["selected_strategy"]) if episode.asset_family == "OPTION" else []
        path = load_path(episode.pk)
        alerts = _alerts(episode.pk)
        news = None
        if include_news:
            try:
                from .context_view import news_impact_for_episode

                news = news_impact_for_episode(episode, now=now)
            except Exception:
                logger.exception("intelligence: news impact failed for episode %s", episode.pk)
                news = None
        return compose(base, legs, metrics, params, planned, path, alerts, news, now)
    except Exception as exc:  # the story is never allowed to break a page or a sweep
        logger.exception("intelligence: story failed for episode %s", getattr(episode, "pk", None))
        return _unavailable(f"the story could not be built ({type(exc).__name__})")


def metric_keys(story):
    """Metrics v5 `story.*` keys from a built story (unitless, DSL-safe). Absent = not measurable."""
    out = {}
    if not story or not story.get("available"):
        return out
    decision, structure = story.get("decision") or {}, story.get("structure") or {}
    if decision.get("against_model") is not None:
        out["story.against_model"] = bool(decision["against_model"])
    if structure.get("complete") is not None:
        out["story.structure_complete"] = bool(structure["complete"])
    attribution, risk = story.get("attribution"), _f(story.get("risk_base"))
    if attribution and risk and attribution.get("method") == "BS_BACKSOLVED_IV":
        out["story.attr_time_pct_risk"] = round(attribution["time"] / risk * 100.0, 4)
        out["story.attr_price_pct_risk"] = round(attribution["price"] / risk * 100.0, 4)
        out["story.attr_vol_pct_risk"] = round(attribution["volatility"] / risk * 100.0, 4)
    if (story.get("outcome") or {}).get("giveback_pct") is not None:
        out["story.giveback_pct"] = story["outcome"]["giveback_pct"]
    if story.get("min_short_distance_pct") is not None:
        out["story.min_short_distance_pct"] = story["min_short_distance_pct"]
    if story.get("news_hit") is not None:
        out["story.news_hit"] = bool(story["news_hit"])
    return out


def metrics_for_closed(instance, summary, ctx, entry_info, metrics):
    """Metrics v5 keys for a trade that is closing, computed from the builder's in-memory summary plus the snapshots and
    alerts already stored for the (previously OPEN) episode row. Returns a dict to merge. Never raises."""
    try:
        from apps.intelligence.models import TradeEpisode

        key = f"episode:{instance.pk}:{summary['version_number']}:{summary['first_exec']}"
        episode = TradeEpisode.objects.filter(idempotency_key=key).first()
        snapshot = entry_info[1] if entry_info else None
        legs = legs_from_summary(summary, ctx.get("instruments") or {})
        base = {
            "id": episode.pk if episode else None, "is_open": False, "currency": summary["currency"],
            "asset_family": summary["family"], "strategy_key": instance.definition.key,
            "selected_strategy": metrics.get("opt.selected_strategy"), "underlying_symbol": instance.instrument.symbol,
            "net_pnl": _f(summary["net"]), "commissions": _f(summary["commissions"]), "pnl_basis": "FILLS",
            "closed_at": summary["closed_at"], "opened_at": summary["opened_at"], "exit_reason": "", "exit_subtype": "",
            "flags": list(episode.data_quality_flags or []) if episode else [], "execution_mode": instance.execution_mode,
        }
        planned = []
        if summary["family"] == "OPTION":
            planned = planned_legs(selected_legs=getattr(snapshot, "selected_legs", None),
                                   strategy=getattr(snapshot, "selected_strategy", None) or base["selected_strategy"])
        path = load_path(episode.pk) if episode else {"points": [], "count": 0, "best": None, "worst": None}
        alerts = _alerts(episode.pk) if episode else []
        news = None
        if episode is not None:
            try:
                from .context_view import news_impact_for_episode

                episode.closed_at = summary["closed_at"]
                news = news_impact_for_episode(episode, now=summary["closed_at"])
            except Exception:
                news = None
        story = compose(base, legs, metrics, dict(instance.parameters or {}), planned, path, alerts, news, summary["closed_at"])
        out = metric_keys(story)
        topics = news_topics_in_hold(summary["opened_at"], summary["closed_at"])
        if topics is not None:
            out["ctx.news_topic_in_hold"] = topics
        return out
    except Exception:
        logger.exception("intelligence: story metrics failed for instance %s", getattr(instance, "pk", None))
        return {"error.story": True}


def news_topics_in_hold(opened_at, closed_at):
    """Comma list of the topics of relevant items published while the trade was open (R18: published inside the hold),
    '' when none, None when no item has been classified yet (not measurable)."""
    from apps.intelligence.models import ContextItem

    if not ContextItem.objects.filter(relevance__isnull=False).exists():
        return None
    topics = (ContextItem.objects.filter(kind__in=("NEWS", "ANNOUNCEMENT"), published_at__gt=opened_at, published_at__lte=closed_at,
                                         topic__isnull=False).exclude(relevance="NOT_RELEVANT")
              .values_list("topic", flat=True).distinct())
    return ",".join(sorted({t for t in topics if t}))


def flatten_story(story, prefix="story"):
    """Flat citable keys: story.reasons.0.impact, story.attribution.time, ... (list indices are dotted)."""
    out = {}

    def walk(value, key):
        if isinstance(value, dict):
            for k, v in value.items():
                walk(v, f"{key}.{k}")
        elif isinstance(value, (list, tuple)):
            for i, v in enumerate(value):
                walk(v, f"{key}.{i}")
        else:
            out[key] = value

    walk(story or {}, prefix)
    return out


def story_now(story, limit=3):
    """The compact live payload (`story_now` in GET episodes/<id>/live/): headline and the top reasons."""
    if not story or not story.get("available"):
        return None
    return {"headline": story.get("headline_template"), "verdict": story.get("verdict"),
            "reasons": (story.get("reasons") or [])[:limit]}
