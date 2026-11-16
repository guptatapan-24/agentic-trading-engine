"""Data freshness and anchors (Improvement Plan s3/s10). D1 spot age, D2 band anchor = previous session,
D3 ATR includes previous session, D4 event calendar loaded; per leg D5a executable quote, D5b quote age,
D6 bid-ask share of mid. Missing -> UNAVAILABLE, stale -> FAIL. Nothing missing counts as fresh.

The previous session comes from an INDEPENDENT calendar (weekdays minus exchange holidays), never from the
daily-bar source itself: a source that missed 5 Nov would otherwise declare 4 Nov "previous" and pass."""
from __future__ import annotations

from datetime import date, timedelta
from typing import Optional

from .checks import Status, compare, make
from .inputs import ChainQuote, MarketInputs
from .registry import Config


def build_trading_days(start: date, end: date, holidays) -> list:
    holidays = set(holidays or ())
    days, day = [], start
    while day <= end:
        if day.weekday() < 5 and day not in holidays:
            days.append(day)
        day += timedelta(days=1)
    return days


def previous_trading_session(trading_days, today: date) -> Optional[date]:
    prior = [d for d in trading_days if d < today]
    return max(prior) if prior else None


def trading_dte(trading_days, today: date, expiry: date) -> Optional[int]:
    """Trading sessions after today up to and including expiry. None if expiry is not a trading day."""
    if expiry not in set(trading_days):
        return None
    return sum(1 for d in trading_days if today < d <= expiry)


def market_checks(m: MarketInputs, cfg: Config) -> list:
    out = []
    today = m.as_of.date()
    age = (m.as_of - m.spot_ts).total_seconds() if (m.spot_ts and m.spot is not None) else None
    lim = cfg.value("data.max_spot_age_seconds")
    out.append(make(cfg, "data.max_spot_age_seconds", "D1", "Spot price is fresh", "data",
                    None if age is None else round(age), lim, "<=", compare(age, lim, "<="),
                    "Spot timestamp missing" if age is None else ""))
    prev = previous_trading_session(m.trading_days, today)
    st = Status.UNAVAILABLE if (m.anchor_date is None or prev is None) else (
        Status.PASS if m.anchor_date == prev else Status.FAIL)
    out.append(make(cfg, "data.require_anchor_previous_session", "D2", "Band anchor is the previous session close",
                    "data", m.anchor_date, prev, "==", st,
                    f"Band centre {m.anchor_close} (anchor {m.anchor_date}); previous session {prev}"))
    st = Status.UNAVAILABLE if (m.atr is None or m.atr_asof is None or prev is None) else (
        Status.PASS if m.atr_asof == prev else Status.FAIL)
    out.append(make(cfg, "data.require_atr_previous_session", "D3", "ATR includes the previous session", "data",
                    m.atr_asof, prev, "==", st, f"ATR(14) {m.atr}"))
    if m.events is None or m.events_asof is None:
        st, obs = Status.UNAVAILABLE, None
    else:
        st, obs = (Status.PASS if m.events_asof >= today else Status.FAIL), m.events_asof
    out.append(make(cfg, "data.require_event_calendar", "D4", "Event calendar loaded for today", "data",
                    obs, today, ">=", st, "" if m.events is not None else "Event calendar source unavailable"))
    return out


def leg_checks(q: Optional[ChainQuote], label: str, cfg: Config) -> list:
    executable = q is not None and q.bid is not None and q.ask is not None and q.bid > 0 and q.ask >= q.bid
    out = [make(cfg, "data.max_quote_age_seconds", "D5a", f"{label}: two-sided executable quote", "data",
                None if q is None else f"bid {q.bid} / ask {q.ask}", "bid > 0 and ask >= bid", "==",
                Status.PASS if executable else Status.UNAVAILABLE,
                "" if executable else "Missing or invalid quote: the candidate cannot be priced")]
    lim = cfg.value("data.max_quote_age_seconds")
    age = None if q is None else q.quote_age_s
    out.append(make(cfg, "data.max_quote_age_seconds", "D5b", f"{label}: quote age (s)", "data",
                    None if age is None else round(age), lim, "<=", compare(age, lim, "<=")))
    pct = None
    if executable:
        mid = (q.bid + q.ask) / 2
        pct = (q.ask - q.bid) / mid if mid > 0 else None
    lim2 = cfg.value("data.max_bid_ask_pct_of_mid")
    out.append(make(cfg, "data.max_bid_ask_pct_of_mid", "D6", f"{label}: bid-ask as share of mid", "data",
                    None if pct is None else round(pct, 4), lim2, "<=", compare(pct, lim2, "<=")))
    return out
