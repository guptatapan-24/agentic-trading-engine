"""Weekly CAGR page: weekly and since-inception CAGR vs NIFTY 50 and alpha per strategy (docs/scorecard/WEEKLY_CAGR_ALPHA.md).

* `sync_benchmark`: NIFTY 50 daily closes through a connected broker gateway session (Kite `NSE:NIFTY 50` on Zerodha
  sessions, the pinned index contract on IBKR sessions), stored in sc_benchmark_closes. One historical-bars request;
  no order, subscription or strategy state is touched. Runs in the scorecard worker only.
* `instance_report`: everything the Weekly CAGR screen shows for one strategy and mode, from the scorecard's latest
  stored result (time-weighted NAV, daily returns, capital history), the strategy's own attributed fills (legs) and
  the stored NIFTY closes. Nothing is estimated: a missing input is reported as missing.
"""
from __future__ import annotations

import hashlib
import logging
from datetime import date, datetime, timedelta

import pandas as pd

from .calendar_service import Calendar
from .core import benchmark as B

LOG = logging.getLogger("scorecard.benchmark")

SYMBOL = "NIFTY50"
LABEL = "NIFTY 50 (price index)"
BENCHMARK_CURRENCY = "INR"
#: what-if capitals of the analyst's sheet ("One-week CAGR by starting capital")
WHAT_IF_CAPITALS = [100000, 250000, 500000, 1000000, 2500000]
#: NIFTY 50 has been far above this level for decades; a reply below it is not the index (e.g. a mock adapter).
PLAUSIBLE_MIN_CLOSE = 1000.0
#: closes in the last 365 days below which a sync asks for a full year again (NSE has about 248 sessions a year)
FULL_YEAR_CLOSES = 200
#: NSE's daily index file (the notebook's top-up): fills a close no broker session gave, for the last few sessions
NSE_CLOSE_URL = "https://nsearchives.nseindia.com/content/indices/ind_close_all_{d:%d%m%Y}.csv"
NSE_USER_AGENT = "FinflockScorecard/1.0 (NIFTY 50 daily close; one file a day)"
NSE_TOPUP_DAYS = 10


def _nse_get(url, headers=None, timeout=None):
    import requests
    return requests.get(url, headers=headers, timeout=timeout)


def _nse_topup(cal: Calendar, today: date, include_today: bool, have: set) -> dict:
    """{date: close} from NSE's ind_close_all file for the trading days of the last NSE_TOPUP_DAYS days that have no
    stored close. Off with settings.SCORECARD_NSE_CLOSE_FALLBACK = False. Never raises."""
    from django.conf import settings
    from .core.peer_scrape import parse_ind_close_all
    from .models import ScBenchmarkClose
    if not getattr(settings, "SCORECARD_NSE_CLOSE_FALLBACK", True):
        return {}
    days = cal.trading_days(today - timedelta(days=NSE_TOPUP_DAYS), today if include_today else today - timedelta(days=1))
    stored = set(ScBenchmarkClose.objects.filter(symbol=SYMBOL, date__in=days).values_list("date", flat=True)) | set(have)
    out = {}
    for d in [d for d in days if d not in stored]:
        try:
            r = _nse_get(NSE_CLOSE_URL.format(d=d), headers={"User-Agent": NSE_USER_AGENT}, timeout=30)
            if r.status_code != 200 or not r.text.strip():
                continue
            v = parse_ind_close_all(r.text)
        except Exception as e:
            LOG.warning("scorecard: NSE index file for %s not read: %s", d, e)
            continue
        if v is not None and v >= PLAUSIBLE_MIN_CLOSE:
            out[d] = v
    return out


# ------------------------------------------------------------------------------------------- NIFTY closes
def kite_conid(exchange: str, tradingsymbol: str) -> int:
    """The FinFlock broker's stable contract id (gateway/finflock_broker/broker/finflock/conids.py `kite_conid`)."""
    digest = hashlib.sha256(f"KITE:{str(exchange).upper()}:{tradingsymbol}".encode("utf-8")).digest()
    return (int.from_bytes(digest[:8], "big") & ((1 << 53) - 1)) or 1


def _ibkr_conid() -> int:
    from apps.market_data.nfo_spot import INDEXES
    return INDEXES["NIFTY"][0]


def _request(broker: str) -> dict:
    conid = kite_conid("NSE", "NIFTY 50") if broker == "ZERODHA" else _ibkr_conid()
    # No asset_class: the exact conid identifies the index on both gateways, and deployed IBKR gateways older than
    # the CONTFUT change reject the field ("Unsupported historical-data fields: asset_class").
    return {"conid": conid, "symbol": SYMBOL, "exchange": "NSE", "currency": "INR",
            "bar_size": "1 day", "what_to_show": "TRADES", "use_rth": True}


def candidate_sessions() -> list:
    """Connected sessions, the strategies' own first (Zerodha before IBKR), then any other connected session."""
    from apps.broker_gateway.models import BrokerGatewaySession
    from apps.strategies.models import StrategyInstance
    own = list(StrategyInstance.objects.filter(portfolio__gateway_session__isnull=False)
               .values_list("portfolio__gateway_session_id", flat=True).distinct())
    sessions = list(BrokerGatewaySession.objects.filter(status=BrokerGatewaySession.Status.CONNECTED))
    rank = {"ZERODHA": 0, "IBKR": 1}
    sessions.sort(key=lambda s: (0 if s.pk in own else 1, rank.get(str(s.broker), 2)))
    return [s for s in sessions if str(s.broker) in rank]


def parse_bars(res: dict) -> list:
    """[(date, close)] from a gateway historical-bars reply; ISO or YYYYMMDD dates."""
    out = []
    for bar in res.get("bars") or []:
        raw = str(bar.get("date") or "")
        try:
            d = date.fromisoformat(raw[:10]) if "-" in raw[:10] else datetime.strptime(raw[:8], "%Y%m%d").date()
            close = float(bar["close"])
        except (KeyError, TypeError, ValueError):
            continue
        if close > 0:
            out.append((d, close))
    return out


def _attempt_key(broker: str, session_pk, payload: dict, now: datetime) -> str:
    """A fresh gateway idempotency key per attempt. The gateway replays the stored command for a reused key, so the
    default payload-hash key would return the first reply (often a failure, or last month's bars) for ever."""
    digest = hashlib.sha256(repr(sorted(payload.items())).encode()).hexdigest()[:12]
    return f"scorecard-nifty:{broker}:{session_pk}:{digest}:{now:%Y%m%dT%H%M%S%f}"


def sync_benchmark(now: datetime = None, sessions=None, trigger: str = "manual") -> dict:
    """Fetch and store NIFTY 50 closes. Never raises: returns {"stored", "source"} or {"error"}. Every attempt is
    recorded in sc_benchmark_syncs (status, closes stored or the reason) and shown on the Weekly CAGR page."""
    from django.utils import timezone
    from .models import ScBenchmarkSync
    attempt = None
    try:
        attempt = ScBenchmarkSync.objects.create(trigger=str(trigger)[:20])
        ScBenchmarkSync.objects.filter(id__lt=attempt.id - 200).delete()             # keep the last 200 attempts
    except Exception:
        LOG.exception("scorecard: could not record the NIFTY 50 sync attempt")
    try:
        out = _sync(now, sessions)
    except Exception as e:                                                        # never raises
        LOG.exception("scorecard benchmark sync failed")
        out = {"error": f"{type(e).__name__}: {e}"[:500]}
    if attempt is not None:
        try:
            ScBenchmarkSync.objects.filter(pk=attempt.pk).update(
                status="FAILED" if "error" in out else "OK", finished_at=timezone.now(),
                stored=int(out.get("stored") or 0), source=str(out.get("source") or "")[:80],
                first_date=out.get("first"), last_date=out.get("last"),
                error=str(out.get("error") or out.get("note") or ""))   # an OK attempt keeps its note here
        except Exception:
            LOG.exception("scorecard: could not record the NIFTY 50 sync outcome")
    return out


def _gap_duration(cal: Calendar, today: date) -> str:
    """Duration to ask for once a year of closes is stored: a month, unless a trading day since the earliest strategy
    start (and its weekly window, 21 days earlier) has no stored close and is older than that; then far enough back to
    reach the oldest such day (at most a year)."""
    from django.db.models import Min
    from .models import ScBenchmarkClose, ScDailyEquity
    first = ScDailyEquity.objects.aggregate(m=Min("date"))["m"]
    if first is None:
        return "1 M"
    lo = max(first - timedelta(days=21), today - timedelta(days=365))
    have = set(ScBenchmarkClose.objects.filter(symbol=SYMBOL, date__gte=lo, date__lt=today).values_list("date", flat=True))
    missing = [d for d in cal.trading_days(lo, today - timedelta(days=1)) if d not in have]
    if not missing or (today - missing[0]).days <= 28:
        return "1 M"
    months = -(-(today - missing[0]).days // 30) + 1                     # whole months, one spare
    return "1 Y" if months >= 12 else f"{months} M"


def _sync(now, sessions) -> dict:
    from apps.broker_gateway.client import GatewayClient
    from .models import ScBenchmarkClose
    from .recorder import now_ist
    now = now or now_ist()
    cal = Calendar()
    today = now.date()
    after_close = cal.is_trading_day(today) and now >= datetime.combine(today, cal.session_close(today)) + timedelta(minutes=15)
    # A year until about a year of closes is stored (a few stray closes must not stop the backfill), then a month.
    have = ScBenchmarkClose.objects.filter(symbol=SYMBOL, date__gte=today - timedelta(days=365)).count() >= FULL_YEAR_CLOSES
    duration = "1 Y" if not have else _gap_duration(cal, today)
    errors, stored, got_today = [], {}, False
    for s in (sessions if sessions is not None else candidate_sessions()):
        broker = str(s.broker)
        if stored and (got_today or not after_close):
            break                                 # a fallback session is asked only for today's missing close
        payload = {**_request(broker), "duration": duration}
        try:
            client = GatewayClient(s, require_commands=True)
            res = client.historical_bars(payload, timeout=90, idempotency_key=_attempt_key(broker, s.pk, payload, now))
        except Exception as e:                                  # one session failing never stops the next
            errors.append(f"{broker} session: {type(e).__name__}: {e}"[:300])
            continue
        bars = [(d, c) for d, c in parse_bars(res) if d < today or (d == today and after_close)]
        if not bars:
            errors.append(f"{broker} session: no daily bars returned")
            continue
        if min(c for _d, c in bars) < PLAUSIBLE_MIN_CLOSE:
            errors.append(f"{broker} session: reply is not the NIFTY 50 index (close below {PLAUSIBLE_MIN_CLOSE:g})")
            continue
        source = f"{res.get('provider') or broker} via {broker} session"
        if stored:                                # fallback: only today's close, the first session's bars stay
            bars = [(d, c) for d, c in bars if d == today]
            if not bars:
                errors.append(f"{broker} session: no close for {today} either")
                continue
        for d, c in bars:
            ScBenchmarkClose.objects.update_or_create(symbol=SYMBOL, date=d, defaults={"close": c, "source": source})
            stored[d] = source
        got_today = today in stored
        LOG.info("scorecard: %s NIFTY 50 closes stored from %s (%s .. %s)", len(bars), source, bars[0][0], bars[-1][0])
        if after_close and not got_today:
            # The Zerodha gateway publishes a daily candle only once its UTC day has ended (05:30 IST next morning).
            errors.append(f"{broker} session: no close for {today} yet")
    nse = _nse_topup(cal, today, after_close, set(stored))
    for d, c in sorted(nse.items()):
        ScBenchmarkClose.objects.update_or_create(symbol=SYMBOL, date=d, defaults={"close": c, "source": "NSE ind_close_all"})
        stored[d] = "NSE ind_close_all"
    if nse:
        LOG.info("scorecard: %s NIFTY 50 closes from NSE's daily index file (%s)", len(nse), ", ".join(str(d) for d in sorted(nse)))
    got_today = today in stored
    if stored:
        days = sorted(stored)
        out = {"stored": len(days), "source": " + ".join(dict.fromkeys(stored[d] for d in days)),
               "first": str(days[0]), "last": str(days[-1])}
        if after_close and not got_today:
            out["note"] = (f"Today's close ({today}) is not available yet: " + "; ".join(errors) +
                           ". The Zerodha gateway publishes it after 05:30 IST; a connected IBKR session gives it the same evening.")
        return out
    msg = "; ".join(errors) or "no connected Zerodha or IBKR session"
    LOG.warning("scorecard: NIFTY 50 closes not fetched: %s", msg)
    return {"error": msg}


def last_sync() -> dict | None:
    from .models import ScBenchmarkSync
    a = ScBenchmarkSync.objects.order_by("-id").first()
    if a is None:
        return None
    return {"id": a.id, "trigger": a.trigger, "status": a.status, "started_at": a.started_at,
            "finished_at": a.finished_at, "stored": a.stored, "source": a.source, "first_date": a.first_date,
            "last_date": a.last_date, "error": a.error}


def closes(start: date, end: date) -> pd.Series:
    from .models import ScBenchmarkClose
    rows = ScBenchmarkClose.objects.filter(symbol=SYMBOL, date__gte=start, date__lte=end).values_list("date", "close")
    return pd.Series({d: c for d, c in rows}, dtype=float)


def benchmark_status() -> dict:
    from .models import ScBenchmarkClose
    last = ScBenchmarkClose.objects.filter(symbol=SYMBOL).order_by("-date").first()
    return {"symbol": SYMBOL, "label": LABEL, "closes": ScBenchmarkClose.objects.filter(symbol=SYMBOL).count(),
            "last_date": None if last is None else last.date, "last_close": None if last is None else last.close,
            "source": None if last is None else last.source, "fetched_at": None if last is None else last.fetched_at,
            "last_sync": last_sync()}


# ------------------------------------------------------------------------------------------- calendar helper
def week_end_fn(cal: Calendar):
    cache = {}

    def last_trading_day_of_week(d: date) -> date:
        monday = d - timedelta(days=d.weekday())
        if monday not in cache:
            days = cal.trading_days(monday, monday + timedelta(days=6))
            cache[monday] = days[-1] if days else d
        return cache[monday]
    return last_trading_day_of_week


# ------------------------------------------------------------------------------------------- what-if capital
def capital_table(pnl, days, nifty_return, capital_now) -> dict:
    """The sheet's "CAGR by starting capital": the same rupee P&L over the same window on other starting capitals
    (simple return P&L / C, annualised), against NIFTY's CAGR over the window, and the capital where they cross."""
    if pnl is None or days is None or days <= 0:
        return {"rows": [], "break_even_capital": None, "text": "No P&L for this window"}
    caps = sorted(set(WHAT_IF_CAPITALS + ([float(capital_now)] if capital_now else [])))
    n_cagr = B.annualise(nifty_return, days)
    rows = []
    for c in caps:
        s = B.annualise(pnl / c, days)
        rows.append({"capital": c, "strategy_cagr": s, "nifty_cagr": n_cagr,
                     "difference": None if s is None or n_cagr is None else s - n_cagr,
                     "configured": bool(capital_now) and abs(c - float(capital_now)) < 1e-6})
    be, text = None, None
    if nifty_return is None:
        text = "NIFTY return not available for this window"
    elif pnl == 0:
        if nifty_return < 0:
            text = "Beats NIFTY at any starting capital (NIFTY fell over the window, the strategy made nothing)"
        elif nifty_return > 0:
            text = "Does not beat NIFTY at any starting capital (NIFTY rose, the strategy made nothing)"
        else:
            text = "Ties NIFTY at any starting capital (neither moved)"
    elif pnl > 0 and nifty_return > 0:
        be = pnl / nifty_return
        text = f"Beats NIFTY at any starting capital up to about {be:,.0f}"
    elif pnl > 0:
        text = "Beats NIFTY at any starting capital (NIFTY fell over the window)"
    elif nifty_return >= 0:
        text = "Does not beat NIFTY at any starting capital (the strategy lost money)"
    else:
        be = pnl / nifty_return
        text = f"Beats NIFTY only on a starting capital above about {be:,.0f} (both fell)"
    return {"rows": rows, "break_even_capital": be, "text": text}


# ------------------------------------------------------------------------------------------- legs
def legacy_legs(inst, until: datetime, close_snapshot) -> dict:
    """The sheet's Legs table from the strategy's own attributed fills (P&L panel books): quantity, average, realised
    net of the leg's commissions, and for open legs the bid / ask mark of the latest recorded snapshot."""
    from apps.instruments.models import OptionContract
    from .recorder import legacy_books, legacy_events
    events = [e for e in legacy_events(inst) if e["time"] <= until]
    books, realised, commission, _n = legacy_books(events)
    comm = {}
    for e in events:
        comm[e["instrument_id"]] = comm.get(e["instrument_id"], 0.0) + float(e["commission"] or 0)
    marks = {x["instrument_id"]: x for x in ((close_snapshot.detail or {}).get("legs") or [])} if close_snapshot else {}
    oc = {o.instrument_id: o for o in OptionContract.objects.filter(instrument_id__in=list(books))}
    rows = []
    for iid, b in books.items():
        qty = float(b["quantity"])
        o = oc.get(iid)
        m = marks.get(iid) if qty else None
        rows.append({"instrument_id": iid, "symbol": b["symbol"], "expiry": o.expiration if o else None,
                     "strike": float(o.strike) if o else None, "type": ({"C": "CE", "P": "PE"}.get(o.right, o.right) if o else ""),
                     "quantity": qty, "average": float(b["average"]) if qty else None,
                     "mark": (m or {}).get("mark") if qty else float(b["last_price"]),
                     "mark_fresh": (m or {}).get("fresh") if qty else None,
                     "status": "Open" if qty else "Closed",
                     "unrealised": (m or {}).get("unrealised") if qty else 0.0,
                     "realised_net": float(b["realized"]) - comm.get(iid, 0.0)})
    rows.sort(key=lambda r: (r["status"] != "Open", str(r["expiry"] or ""), r["symbol"]))
    first = min((e["time"] for e in events if not e.get("expire")), default=None)
    return {"rows": rows, "first_fill": first, "realised_net": realised - commission,
            "unrealised": None if close_snapshot is None else close_snapshot.unrealised,
            "running_pnl": None if close_snapshot is None else close_snapshot.running_pnl,
            "marks_at": None if close_snapshot is None else close_snapshot.ts,
            "mark_quality": None if close_snapshot is None else close_snapshot.mark_quality,
            "marks_per_leg": bool(marks) or not any(r["status"] == "Open" for r in rows)}


# ------------------------------------------------------------------------------------------- report
def _series(result):
    """(nav, pnl, daily_r, capital rows) with the scorecard's starting point first, or None without capital."""
    from .models import ScDailyEquity
    rows = list(ScDailyEquity.objects.filter(run=result.run, instance_key=result.instance_key, mode=result.mode)
                .order_by("date").values("date", "pnl", "capital", "nav", "daily_return", "carried_forward"))
    if not rows or any(r["nav"] is None or r["capital"] is None for r in rows):
        return None, rows
    return rows, rows


# ------------------------------------------------------------------------------------------- notebook benchmarks
#: definition / strategy names -> passive index and peer structure (section 8). The RPS auto-selector picks one of the
#: defined-risk structures, so it is compared with the equal-weight mix and with iron condor peers.
STRUCTURE_BY_NAME = {"Iron Condor": "iron_condor", "Iron Butterfly": "iron_butterfly", "Put Credit Spread": "put_credit_spread",
                     "Delta Put Credit Spread": "put_credit_spread", "Call Credit Spread": "call_credit_spread",
                     "RPS Options Auto Selector": "multi"}
STRUCTURE_BY_ENGINE_ID = {"iron_condor": "iron_condor", "iron_butterfly": "iron_butterfly",
                          "put_credit_spread": "put_credit_spread", "delta_put_credit_spread": "put_credit_spread",
                          "call_credit_spread": "call_credit_spread", "rps_auto_selector": "multi"}


def structure_of(inst, kind: str = ""):
    if inst is not None and inst.source == "ENGINE":
        return STRUCTURE_BY_ENGINE_ID.get((inst.extra or {}).get("sid"))
    return STRUCTURE_BY_NAME.get(str(getattr(inst, "kind", None) or kind or "").strip())


#: instrument symbols -> the underlying name of NSE's F&O files and the peer table (strategies trade `NIFTY50`)
UNDERLYING_BY_SYMBOL = {"NIFTY50": "NIFTY", "NIFTY 50": "NIFTY"}


def underlying_of(inst):
    if inst is None:
        return None
    if inst.source == "ENGINE":
        return "NIFTY"                                     # the Strategy Engine trades NIFTY options only
    instrument = getattr(inst.obj, "instrument", None) if inst.obj is not None else None
    symbol = getattr(instrument, "symbol", None) or (inst.extra or {}).get("underlying")
    return UNDERLYING_BY_SYMBOL.get(str(symbol or "").strip().upper(), symbol)


def report_context() -> dict:
    """Data shared by every row of the page: passive indices, enabled peers, NIFTY TRI, the bhavcopy lot size."""
    from .passive import latest_lot_size, load_indices, settings, tri_closes
    from .peers import peer_rows
    from .recorder import now_ist
    return {"indices": load_indices(), "peers": peer_rows(now_ist().date(), enabled_only=True), "tri": tri_closes(),
            "lot_size": latest_lot_size(), "index_underlying": settings()["underlying"]}


def _measure(result, key):
    v = ((result.measures or {}).get(key) or {}).get("value")
    return float(v) if isinstance(v, (int, float)) else None


def _benchmark_blocks(out, result, inst, nav, daily_r, weeks, si, rf, as_of, th, ctx):
    """Section 8 blocks, added beside the existing fields (which they never change)."""
    from .core import compare as C
    from .core.passive_index import LABELS
    structure, underlying = structure_of(inst, result.kind), underlying_of(inst)
    out.update(structure=structure, underlying=underlying)
    out["risk"] = C.risk_block(result.measures or {}, weeks, th)
    si.update(C.tri_since_inception(nav, ctx["tri"] if result.currency == BENCHMARK_CURRENCY else None))
    key = "mix" if structure == "multi" else structure
    nifty = str(underlying or "").upper() == str(ctx["index_underlying"]).upper()
    vs = C.vs_index(nav, daily_r, ctx["indices"].get(key) if (key and nifty) else None, rf, th)
    vs.update(index_key=key if nifty else None, index_label=LABELS.get(key) if nifty else None,
              note=None if (key and nifty) else ("No passive index for this structure" if nifty
                                                 else f"Passive indices are {ctx['index_underlying']} only"))
    out["vs_index"] = vs
    lots = None
    if inst is not None and inst.source == "LEGACY" and inst.obj is not None:
        try:
            from .core.compare import lots_per_position
            from .recorder import legacy_events
            lots = lots_per_position(legacy_events(inst), ctx["lot_size"])
        except Exception as e:                                   # information only
            LOG.warning("scorecard: lots per position for %s not computed: %s", result.instance_key, e)
    y, partial = C.ytd(nav, as_of)
    ours = {"cagr": si.get("cagr"), "max_drawdown": _measure(result, "max_drawdown"), "calmar": _measure(result, "calmar"),
            "ytd": y, "ytd_partial": partial, "lots": lots,
            "pnl_per_year": si["pnl"] * 365 / si["days"] if si.get("days") else None}
    # The gaps and ranks use the strategy's own CAGR: annualised from a few weeks it is not like for like with a peer's
    # multi-year figure, so they carry the same CAGR status as vs_index.
    cagr_status = B.cagr_status(si["days"], th) if si.get("days") is not None else "Insufficient data"
    out["vs_peers"] = {**C.peer_block(structure, underlying, ours, ctx["peers"], as_of),
                       "ours": {k: ours[k] for k in ("ytd", "ytd_partial", "pnl_per_year", "lots")},
                       "cagr_status": cagr_status, "indicative_only": cagr_status != "OK"}


def instance_report(result, inst=None, cal: Calendar = None, st: dict = None, full: bool = False, ctx: dict = None) -> dict:
    """The Weekly CAGR figures for one stored scorecard result (ScResult). `full` adds weeks, series and legs. `ctx`
    (report_context) is loaded once per page; without it this report loads its own."""
    from .instances import get_settings
    from .models import ScPnlSnapshot
    from .recorder import IST
    cal = cal or Calendar()
    st = st or get_settings()
    th = {k: st[k] for k in ("min_days_cagr", "min_days_any", "min_returns")}
    as_of = result.run.as_of
    out = {"instance_key": result.instance_key, "name": result.name, "kind": result.kind, "mode": result.mode,
           "currency": result.currency, "capital": result.capital, "as_of": as_of, "data_tier": result.data_tier,
           "status": "OK", "notes": [], "week": None, "since_inception": None, "alpha_since_inception": None,
           "alpha_recent": None}
    if result.error:
        out.update(status="Not scored", notes=[result.error])
        return out
    ok_rows, rows = _series(result)
    if ok_rows is None:
        out.update(status="Capital not configured" if rows else "No equity recorded",
                   notes=["Set the strategy's capital in Strategy Scorecard → Admin, then Recompute."] if rows else [])
        return out
    start = cal.previous_trading_day(rows[0]["date"])
    nav = pd.Series([float(rows[0]["capital"])] + [float(r["nav"]) for r in rows], index=[start] + [r["date"] for r in rows])
    pnl = pd.Series([0.0] + [float(r["pnl"]) for r in rows], index=nav.index)
    # Carried-forward days (no snapshot recorded) are a flat 0% placeholder: left out of the alpha regression
    carried = [r["date"] for r in rows if r["carried_forward"]]
    daily_r = pd.Series({r["date"]: float(r["daily_return"]) for r in rows
                         if r["daily_return"] is not None and not r["carried_forward"]}, dtype=float)
    if carried:
        out["notes"].append(f"{len(carried)} day(s) had no recorded snapshot and were carried forward flat "
                            f"({', '.join(str(d) for d in carried[-3:])}{'…' if len(carried) > 3 else ''}); "
                            "they are left out of the alpha and beta regression.")
    rf = (st.get("risk_free") or {}).get(result.currency)
    bench = None
    if result.currency != BENCHMARK_CURRENCY:
        out["notes"].append(f"No benchmark for {result.currency}: NIFTY 50 is compared with INR strategies only.")
    else:
        bench = closes(start - timedelta(days=21), as_of)    # weekly windows can start before the first day
    rep = B.report(nav, pnl, daily_r, bench, rf, as_of, week_end_fn(cal), th, cal.previous_trading_day)
    if rf is None:
        out["notes"].append(f"No risk-free rate for {result.currency}: alpha and beta are not computed.")
    if bench is not None and rep["benchmark_missing_dates"]:
        miss = rep["benchmark_missing_dates"]
        out["notes"].append(f"NIFTY close not available for {len(miss)} date(s) ({', '.join(str(d) for d in miss[-3:])}"
                            f"{'…' if len(miss) > 3 else ''}); those comparisons are left blank. Use Fetch NIFTY closes.")
    if result.data_tier == 2:
        out["notes"].append("Closed-trade equity only (no recorded marks yet): open positions are not in these returns.")
    weeks = rep["weeks"]
    si = rep["since_inception"]
    si["pnl"] = float(pnl.iloc[-1])                     # cumulative P&L since the first fill (net, open legs marked)
    out.update(week=weeks[-1] if weeks else None, since_inception=si, alpha_since_inception=rep["alpha_since_inception"],
               alpha_recent=rep["alpha_recent"])
    out["monday_to_date"] = rep["monday_to_date"]
    out["data_quality"] = {"carried_forward_days": len(carried),
                           "nifty_missing_days": len(rep["benchmark_missing_dates"]) if bench is not None else None}
    try:
        _benchmark_blocks(out, result, inst, nav, daily_r, weeks, si, rf, as_of,
                          {**th, "min_weeks_tail": st.get("min_weeks_tail", 40)}, ctx or report_context())
    except Exception as e:                                       # the extra benchmarks never hide the page's own figures
        LOG.exception("scorecard: benchmark blocks for %s not built", result.instance_key)
        out["benchmarks_error"] = f"{type(e).__name__}: {e}"[:300]
    if not full:
        return out
    # what-if capital for the two windows of the analyst's sheet
    wk = weeks[-1] if weeks else None
    out["what_if_capital"] = {
        "since_inception": capital_table(si["pnl"], si["days"], si["nifty_return"], result.capital),
        "week": None if wk is None else capital_table(wk["pnl"], wk["days"], wk["nifty_return"], result.capital),
    }
    out["weeks"] = weeks
    base_b = None if bench is None else B._on_or_before(bench, start, B.BENCH_GAP_DAYS)[1]
    out["series"] = [{"date": d, "nav": float(v), "strategy_index": 100.0 * float(v) / float(nav.iloc[0]),
                      "nifty_close": None if bench is None or d not in bench.index else float(bench[d]),
                      "nifty_index": None if base_b is None or bench is None or d not in bench.index
                      else 100.0 * float(bench[d]) / float(base_b)} for d, v in nav.items()]
    if inst is not None and inst.source == "LEGACY" and inst.obj is not None:
        until = (datetime.combine(as_of, cal.session_close(as_of)) + timedelta(minutes=59)).replace(tzinfo=IST)
        snap = ScPnlSnapshot.objects.filter(instance_key=result.instance_key, mode=result.mode, session_date__lte=as_of) \
            .order_by("-session_date", "-is_close", "-ts").first()
        try:
            out["legs"] = legacy_legs(inst, until, snap)
        except Exception as e:                                   # the legs table is information only
            LOG.warning("scorecard: legs for %s not built: %s", result.instance_key, e)
            out["legs"] = None
            out["notes"].append(f"Legs table unavailable: {type(e).__name__}")
    return out
