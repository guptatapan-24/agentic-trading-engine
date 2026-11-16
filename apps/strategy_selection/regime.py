"""Market-regime classification (Improvement Plan s7, Figure 3): classify first, then permit structures.

Q1 shock/event : |open - previous close| or (high - low) above shock_range_atr x ATR, or a qualifying scheduled
                 event today -> EXPANSION (no new trade). IV jump has no threshold (gap G3): shown, not gating.
Q2 premium     : front ATM IV / realised vol vs a threshold the plan leaves undefined (G4). LOW_PREMIUM is
                 assigned only once that threshold exists; until then Q2 is displayed.
Q3 direction   : two-session move = spot - close two sessions back, in ATR units, against +/-T.
Missing spot, ATR, the close two sessions back, or the calendar -> UNCLASSIFIED (never treated as RANGE).
Runs at fixed decision times (09:45 / 11:30 / 13:30 market time), checked by R0.
"""
from __future__ import annotations

from datetime import datetime, timedelta

from .checks import Status, compare, make
from .inputs import MarketInputs
from .registry import Config

IMPACT_RANK = {"low": 1, "medium": 2, "high": 3}


def decision_time_check(as_of: datetime, cfg: Config):
    times = cfg.value("regime.decision_times")
    window = timedelta(minutes=cfg.value("regime.decision_window_minutes"))
    hhmm = as_of.strftime("%H:%M")
    matched, upcoming = None, None
    for t in times:
        hour, minute = (int(x) for x in t.split(":"))
        slot = as_of.replace(hour=hour, minute=minute, second=0, microsecond=0)
        if slot <= as_of < slot + window:
            matched = t
        if slot > as_of and upcoming is None:
            upcoming = t
    detail = f"Inside the {matched} decision window" if matched else (
        f"Next decision time {upcoming}" if upcoming else f"Next decision time tomorrow {times[0]}")
    check = make(cfg, "regime.decision_times", "R0", "Evaluation at a fixed decision time", "regime",
                 hhmm, times, "==", Status.PASS if matched else Status.FAIL, detail)
    check.extra = {"slot": matched, "next": upcoming or f"tomorrow {times[0]}"}
    return check


def qualifying_events(m: MarketInputs, cfg: Config):
    if m.events is None:
        return None
    floor = IMPACT_RANK.get(cfg.value("regime.event_min_impact"), 2)
    today = m.as_of.date()
    return [e for e in m.events if e.event_date == today and IMPACT_RANK.get((e.impact or "").lower(), 0) >= floor]


def classify(m: MarketInputs, cfg: Config) -> dict:
    atr, spot = m.atr, m.spot
    closes = [c for c in m.daily_closes if c[1] is not None]
    prev_close = closes[-1][1] if len(closes) >= 1 else None
    close_2 = closes[-2][1] if len(closes) >= 2 else None
    close_3 = closes[-3][1] if len(closes) >= 3 else None
    shock_k = cfg.value("regime.shock_range_atr")
    trend_t = cfg.value("regime.trend_threshold_atr_2s")
    shock_lim = shock_k * atr if atr else None
    gap = abs(m.session_open - prev_close) if (m.session_open is not None and prev_close is not None) else None
    day_range = (m.session_high - m.session_low) if (m.session_high is not None and m.session_low is not None) else None
    events_today = qualifying_events(m, cfg)

    q1 = [
        make(cfg, "regime.shock_range_atr", "R1a", "Opening gap vs previous close (pts)", "regime",
             _r(gap, 2), _r(shock_lim, 2), "<=", compare(gap, shock_lim, "<="), f"{shock_k} x ATR"),
        make(cfg, "regime.shock_range_atr", "R1b", "Session range so far (pts)", "regime",
             _r(day_range, 2), _r(shock_lim, 2), "<=", compare(day_range, shock_lim, "<="), f"{shock_k} x ATR"),
        make(cfg, "data.require_event_calendar", "R1c", "No qualifying scheduled event today", "regime",
             None if events_today is None else [e.name for e in events_today], "none", "==",
             Status.UNAVAILABLE if events_today is None else (Status.PASS if not events_today else Status.FAIL),
             f"Impact >= {cfg.value('regime.event_min_impact')} (gap G17)"),
        make(cfg, "regime.iv_jump_threshold", "R1d", "IV jump (%)", "regime", m.iv_change_pct,
             cfg.value("regime.iv_jump_threshold"), "<=",
             compare(m.iv_change_pct, cfg.value("regime.iv_jump_threshold"), "<="), "Gap G3: no threshold defined"),
    ]
    front_iv = m.atm_iv_by_expiry[min(m.atm_iv_by_expiry)] if m.atm_iv_by_expiry else None
    iv_rv = (front_iv / m.realised_vol) if (front_iv and m.realised_vol) else None
    iv_rv_min = cfg.value("regime.iv_rv_min_ratio")
    q2 = [make(cfg, "regime.iv_rv_min_ratio", "R2a", "Front-expiry ATM IV / realised vol (hv20)", "regime",
               _r(iv_rv, 3), iv_rv_min, ">=", compare(iv_rv, iv_rv_min, ">="),
               "Gap G4: LOW_PREMIUM needs this threshold")]
    move2 = (spot - close_2) if (spot is not None and close_2 is not None) else None
    m2 = move2 / atr if (move2 is not None and atr) else None
    q3 = [make(cfg, "regime.trend_threshold_atr_2s", "R3a", "Two-session move (ATR units)", "regime",
               _r(m2, 3), trend_t, "<",
               Status.UNAVAILABLE if m2 is None else (Status.PASS if abs(m2) < trend_t else Status.FAIL),
               "PASS = balanced; FAIL = trending (the sign sets the direction)")]

    band = None
    if m.anchor_close is not None and atr:
        half = m.atr_multiplier * atr
        band = {"low": round(m.anchor_close - half, 2), "high": round(m.anchor_close + half, 2),
                "anchor_close": m.anchor_close, "anchor_date": _iso(m.anchor_date)}
    band_pos = None
    if band and spot is not None:
        band_pos = "ABOVE" if spot > band["high"] else "BELOW" if spot < band["low"] else "INSIDE"

    required_missing = [n for n, v in (("spot", spot), ("ATR", atr), ("close two sessions back", close_2),
                                       ("event calendar", m.events)) if v is None]
    reason = []
    if required_missing:
        regime = "UNCLASSIFIED"
        reason.append("Required input missing: " + ", ".join(required_missing))
    elif any(c.status == Status.FAIL for c in q1[:3]):
        regime = "EXPANSION"
        reason.append("Q1 shock/event: " + "; ".join(c.label for c in q1[:3] if c.status == Status.FAIL))
    elif iv_rv_min is not None and iv_rv is not None and iv_rv < iv_rv_min:
        regime = "LOW_PREMIUM"
        reason.append(f"Q2: ATM IV / realised vol {iv_rv:.2f} < {iv_rv_min}")
    elif m2 >= trend_t:
        regime = "UP_TREND"
        reason.append(f"Two-session move {m2:+.2f} ATR >= +{trend_t}")
    elif m2 <= -trend_t:
        regime = "DOWN_TREND"
        reason.append(f"Two-session move {m2:+.2f} ATR <= -{trend_t}")
    else:
        regime = "RANGE"
        reason.append(f"Two-session move {m2:+.2f} ATR within +/-{trend_t}")
    if regime in ("UP_TREND", "DOWN_TREND", "RANGE") and iv_rv_min is None:
        reason.append("Q2 not gating: IV/RV threshold undefined (gap G4); IV score is checked per instance "
                      "profile and credit vs cost per candidate")

    whitelist = cfg.value("regime.regime_whitelist")
    permitted = list(whitelist.get(regime, [])) if regime != "UNCLASSIFIED" else []
    supporting = {
        "spot": spot, "spot_ts": _iso(m.spot_ts), "previous_close": prev_close, "previous_close_date": _iso(closes[-1][0]) if closes else None,
        "atr": atr, "atr_asof": _iso(m.atr_asof),
        "move_today_atr": _r((spot - prev_close) / atr, 3) if (spot is not None and prev_close is not None and atr) else None,
        "move_prev_session_atr": _r((prev_close - close_2) / atr, 3) if (prev_close is not None and close_2 is not None and atr) else None,
        "move_two_session_atr": _r(m2, 3),
        "move_three_session_atr": _r((spot - close_3) / atr, 3) if (spot is not None and close_3 is not None and atr) else None,
        "session_open": m.session_open, "session_high": m.session_high, "session_low": m.session_low,
        "band": band, "spot_vs_band": band_pos, "rps": m.rps, "iv_score": m.iv_score,
        "realised_vol": m.realised_vol, "front_atm_iv": front_iv, "iv_rv_ratio": _r(iv_rv, 3),
        "iv_change_pct": m.iv_change_pct,
        "events_today": None if events_today is None else [e.name for e in events_today],
        "upcoming_events": None if m.events is None else [
            {"date": e.event_date.isoformat(), "name": e.name, "impact": e.impact, "region": e.region}
            for e in sorted(m.events, key=lambda e: e.event_date) if e.event_date >= m.as_of.date()][:12],
    }
    dt = decision_time_check(m.as_of, cfg)
    return {
        "regime": regime, "reason": reason,
        "nodes": {"Q1_shock_event": [c.to_dict() for c in q1], "Q2_premium": [c.to_dict() for c in q2],
                  "Q3_direction": [c.to_dict() for c in q3]},
        "supporting": supporting, "permitted_structures": permitted,
        "whitelist_mode": cfg.mode("regime.regime_whitelist"),
        "decision_time": {**dt.to_dict(), **dt.extra}, "_decision_check": dt,
    }


def _r(x, n=4):
    return None if x is None else round(x, n)


def _iso(value):
    return value.isoformat() if hasattr(value, "isoformat") else value
