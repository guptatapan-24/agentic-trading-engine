"""Daily refresh of the published benchmark figures (docs/scorecard/WEEKLY_CAGR_ALPHA.md section 8.6).

The benchmark notebook's section 8b, run by the scorecard worker once a day after 16:10 IST (any day: the pages change
on weekends too):

* ThetaRules `/in/strategies/`: the NIFTY grid (yearly returns, YTD, CAGR, max drawdown per structure). A structure
  ThetaRules adds is added as a new peer.
* Quantsapp `/backtesting/strategies`: the listing is scanned for condors, flies, butterflies and credit spreads (new
  ones are added; monthly ones disabled), then every enabled Quantsapp page is read (period, trades, P&L before and after
  costs, win rate, drawdown, profit factor, positional or intraday, weekly or monthly).
* CRISIL AIF benchmarks: the Category III row and its "values as on" date.
* Peer feeds (fetch = csv_url / json_url): a peer's own NAV or return series, re-read every day.
* NIFTY 50 TRI from niftyindices.com (the days after the last stored one), validated like the file import.

Safeguards (the notebook's): robots.txt is honoured; one request per page, `delay_s` apart, with an honest user agent;
every number passes the peer sanity ranges before it replaces the stored one; a failed or odd read keeps the last good
value and marks the row (`failed: ...` or `partial`); every value read is appended to sc_peer_history; failed peers are
posted to the alert webhook (FINFLOCK_BENCH_ALERT_WEBHOOK) when one is set. Nothing here touches orders or strategies.
"""
from __future__ import annotations

import csv
import io
import json
import logging
import math
import re
import time as _time
from datetime import date, datetime, timedelta
from urllib import robotparser
from urllib.parse import urlparse

import pandas as pd

from .core import peer_scrape as PS

LOG = logging.getLogger("scorecard.peers")

USER_AGENT = "FinflockBenchmarks/1.0 (+https://finflockqfsplatform.cloud; benchmark refresh, once a day)"
HTTP_TIMEOUT = 30
THETARULES_URL = "https://thetarules.com/in/strategies/"
QUANTSAPP_LISTING_URL = "https://www.quantsapp.com/backtesting/strategies"
QUANTSAPP_BASE = "https://www.quantsapp.com"
CRISIL_URL = ("https://intelligence.crisil.com/en/homepage/what-we-do/research/investment-research-product/"
              "investment-products-pms-aif-and-insurance/alternate-investment-funds-benchmarks.html")
NIFTYINDICES_TRI_URL = "https://www.niftyindices.com/Backpage.aspx/getTotalReturnIndexString"
#: ThetaRules row name -> (peer_id, structure)
THETARULES_IDS = {"Iron condor": ("thetarules_iron_condor", "iron_condor"),
                  "Iron butterfly": ("thetarules_iron_butterfly", "iron_butterfly"),
                  "Bull put spread": ("thetarules_bull_put", "put_credit_spread"),
                  "Bear call spread": ("thetarules_bear_call", "call_credit_spread"),
                  "Short strangle": ("thetarules_short_strangle", "short_strangle"),
                  "Short straddle → iron fly": ("thetarules_straddle_fly", "short_straddle"),
                  "Index only": ("thetarules_nifty_bh", "index")}
MAX_ATTEMPTS_PER_DAY = 3


# ------------------------------------------------------------------------------------------- HTTP (patched in tests)
def _http_get(url, headers=None, timeout=None):
    import requests
    return requests.get(url, headers=headers, timeout=timeout)


def _http_post(url, data=None, headers=None, timeout=None):
    import requests
    return requests.post(url, data=data, headers=headers, timeout=timeout)


def _sleep(s):
    _time.sleep(s)


def alert_webhook() -> str:
    from django.conf import settings
    return str(getattr(settings, "SCORECARD_BENCH_ALERT_WEBHOOK", "") or "")


def _post_alert(url, msg):
    import requests
    requests.post(url, json={"text": msg}, timeout=HTTP_TIMEOUT)


class _Fetcher:
    """One run's fetches: robots.txt read once per site, `delay` seconds between requests to the same run."""

    def __init__(self, delay: float):
        self.delay, self.robots, self.first = float(delay), {}, True

    def _pause(self):
        if not self.first and self.delay > 0:
            _sleep(self.delay)
        self.first = False

    def allowed(self, url: str) -> bool:
        root = "{0.scheme}://{0.netloc}".format(urlparse(url))
        if root not in self.robots:
            rp = None                                   # 4xx robots.txt = no rules (the usual convention)
            try:
                self._pause()
                r = _http_get(root + "/robots.txt", headers={"User-Agent": USER_AGENT}, timeout=HTTP_TIMEOUT)
                if r.status_code == 200:
                    rp = robotparser.RobotFileParser()
                    rp.parse(r.text.splitlines())
                elif r.status_code >= 500 or r.status_code == 429:
                    LOG.warning("robots.txt for %s returned %s; proceeding cautiously", root, r.status_code)
            except Exception as e:
                LOG.warning("robots.txt for %s unreachable (%s)", root, e)
            self.robots[root] = rp
        rp = self.robots[root]
        return True if rp is None else rp.can_fetch(USER_AGENT, url)

    def get(self, url: str, check_robots: bool = True) -> str:
        if check_robots and not self.allowed(url):
            raise PermissionError(f"robots.txt disallows {url}")
        self._pause()
        r = _http_get(url, headers={"User-Agent": USER_AGENT, "Accept-Language": "en-IN,en;q=0.9"}, timeout=HTTP_TIMEOUT)
        r.raise_for_status()
        if "charset" not in str(r.headers.get("content-type", "")).lower():   # Quantsapp sends no charset: UTF-8,
            return r.content.decode("utf-8", errors="replace")                 # not HTTP's Latin-1 default (garbles ₹)
        return r.text


# ------------------------------------------------------------------------------------------- applying values
def _finite(v) -> bool:
    return isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(v)


def _apply(peer_id: str, fields: dict, on: date, status: str = "ok") -> str:
    """Store what was read, value by value: a missing number keeps the stored one; a value outside the sanity ranges
    is refused (row marked `partial`). Records the history and the day of the read. Returns the row's status."""
    from . import peers as PE
    from .models import ScPeer
    p = ScPeer.objects.filter(peer_id=peer_id).first()
    if p is None:
        return "missing"
    changed, history = [], {}
    for k, v in fields.items():
        if k == "yearly_returns":
            if v and v != p.yearly_returns:
                p.yearly_returns = v
                changed.append(k)
            continue
        if k in PE.FLOAT_FIELDS | PE.INT_FIELDS and not _finite(v):
            continue                                            # not on the page this time: keep what we had
        if v is None:
            continue
        try:
            v = PE._clean(k, v)
        except (TypeError, ValueError) as e:
            LOG.warning("%s.%s=%r refused (%s); keeping %r", peer_id, k, v, e, getattr(p, k, None))
            status = "partial"
            continue
        if getattr(p, k) != v:
            setattr(p, k, v)
            changed.append(k)
        if k in PE.HISTORY_FIELDS:
            history[k] = v
    p.checked_on, p.scrape_status, p.updated_by = on, status, "refresh"
    if changed:
        p.last_changed = on
        LOG.info("peer %s changed: %s", peer_id, ", ".join(changed))
    p.save()
    PE.record_history(peer_id, history, "scrape", on)
    return status


def _mark_failed(qs, err) -> list:
    ids = list(qs.values_list("peer_id", flat=True))
    qs.update(scrape_status=f"failed: {str(err)}"[:200])
    LOG.warning("peer refresh failed for %s: %s", ", ".join(ids), err)
    return ids


def _new_peer(**row):
    from .models import ScPeer
    ScPeer.objects.create(**{"checked_on": None, "updated_by": "refresh", **row})


# ------------------------------------------------------------------------------------------- sources
def _thetarules(f: _Fetcher, on: date) -> dict:
    from . import peers as PE
    from .models import ScPeer
    out = {"ok": 0, "failed": [], "partial": [], "added": []}
    qs = ScPeer.objects.filter(provider="ThetaRules", fetch="scrape", enabled=True)
    try:
        rows = PS.parse_thetarules(f.get(THETARULES_URL))
        if len(rows) < 4:
            raise ValueError(f"only {len(rows)} rows parsed")
    except Exception as e:
        out["failed"] = _mark_failed(qs, e)
        return out
    for r in rows:
        pid, typ = THETARULES_IDS.get(r["name"], ("thetarules_" + re.sub(r"[^a-z0-9]+", "_", r["name"].lower()).strip("_"), "other"))
        if not ScPeer.objects.filter(peer_id=pid).exists():                  # ThetaRules added a structure
            base = {k: v for k, v in PE._TR.items()}
            _new_peer(**base, peer_id=pid, name=f"ThetaRules NIFTY {r['name']}", structure=typ,
                      notes="Added by the daily refresh (new row in ThetaRules' NIFTY table).")
            out["added"].append(pid)
        if not ScPeer.objects.filter(peer_id=pid, enabled=True, fetch="scrape").exists():
            continue                                                         # staff disabled it or made it manual
        yearly = {k: (round(v, 6) if _finite(v) else None) for k, v in r["yearly"].items()}
        st = _apply(pid, {"cagr": r["cagr"], "max_dd": r["max_dd"], "ytd_return": r["ytd_return"],
                          "ytd_year": r["ytd_year"], "worst_year": r["worst_year"], "yearly_returns": yearly,
                          "as_of": on, "period_end": on}, on)
        if st == "ok":
            out["ok"] += 1
        else:
            out["partial"].append(pid)
    return out


def _quantsapp(f: _Fetcher, on: date, discover: bool) -> dict:
    from . import peers as PE
    from .models import ScPeer
    out = {"ok": 0, "failed": [], "partial": [], "added": [], "listing_error": None}
    if discover:
        try:
            for d in PS.discover_quantsapp(f.get(QUANTSAPP_LISTING_URL)):
                url = f"{QUANTSAPP_BASE}/backtesting/strategies/{d['slug']}"
                if ScPeer.objects.filter(source_url=url).exists():
                    continue
                pid = ("quantsapp_" + d["slug"].replace("-", "_"))[:80]
                _new_peer(peer_id=pid, enabled=d["enabled"], provider="Quantsapp", name=f"Quantsapp: {d['slug']}",
                          kind=PE._QS["kind"], structure=d["structure"], underlying="NIFTY", data_kind="backtest",
                          verification="third_party_backtest", review_days=365, fetch="scrape", source_url=url,
                          source="Quantsapp backtesting library (auto-discovered)", lots=1,
                          expiry_cycle="monthly" if "monthly" in d["slug"] else "",
                          capital_basis=PE._QS["capital_basis"], net_of_costs=PE._QS["net_of_costs"])
                out["added"].append(pid)
                LOG.info("Quantsapp: discovered %s (%s)", d["slug"], d["structure"])
        except Exception as e:
            out["listing_error"] = f"{type(e).__name__}: {e}"[:200]
            LOG.warning("Quantsapp listing failed: %s", e)
    for p in ScPeer.objects.filter(provider="Quantsapp", fetch="scrape", enabled=True).exclude(source_url=""):
        try:
            q = PS.parse_quantsapp(f.get(p.source_url))
        except Exception as e:
            out["failed"] += _mark_failed(ScPeer.objects.filter(pk=p.pk), f"{type(e).__name__}: {e}")
            continue
        st = _apply(p.peer_id, {"name": f"Quantsapp: {q['name']}" if q["name"] else None, "underlying": q["underlying"],
                                "period_start": q["period_start"], "period_end": q["period_end"], "trades": q["trades"],
                                "pnl_inr": q["pnl_inr"], "pnl_inr_after_costs": q["pnl_inr_after_costs"],
                                "win_rate": q["win_rate"], "max_dd_inr": q["max_dd_inr"],
                                "profit_factor": q["profit_factor"], "holding": q["holding"],
                                "expiry_cycle": q["expiry_cycle"], "as_of": q["date_modified"] or on}, on)
        if st == "ok":
            out["ok"] += 1
        else:
            out["partial"].append(p.peer_id)
    return out


def _crisil(f: _Fetcher, on: date) -> dict:
    from .models import ScPeer
    out = {"ok": 0, "failed": [], "partial": []}
    qs = ScPeer.objects.filter(peer_id="crisil_aif_cat3", fetch="scrape", enabled=True)
    if not qs.exists():
        return out
    try:
        c = PS.parse_crisil(f.get(CRISIL_URL))
    except Exception as e:
        out["failed"] = _mark_failed(qs, f"{type(e).__name__}: {e}")
        return out
    notes = ("1y {1y:+.1%}, 2y {2y:+.1%}, 3y {3y:+.1%}, 5y {5y:+.1%}, 7y {7y:+.1%}, 10y {10y:+.1%}, since Jun 2013 "
             "{since_inception:+.1%} (post-expense, pre-carry, pre-tax). All Cat III funds, not options-only.").format(**c)
    st = _apply("crisil_aif_cat3", {"cagr": c["10y"], "as_of": c["as_of"], "period_end": c["as_of"], "notes": notes}, on)
    if st == "ok":
        out["ok"] = 1
    else:
        out["partial"] = ["crisil_aif_cat3"]
    return out


def _feeds(f: _Fetcher, on: date) -> dict:
    from .models import ScPeer
    out = {"ok": 0, "failed": []}
    for p in ScPeer.objects.filter(enabled=True, fetch__in=["csv_url", "json_url"]).exclude(fetch_url=""):
        try:
            text = f.get(p.fetch_url, check_robots=False)            # a feed the peer shared with us
            if p.fetch == "json_url":
                text = _json_to_csv(json.loads(text))
            import_series(p.peer_id, text, source=f"feed {urlparse(p.fetch_url).netloc}")
            ScPeer.objects.filter(pk=p.pk).update(scrape_status="ok", checked_on=on)
            out["ok"] += 1
        except Exception as e:
            out["failed"] += _mark_failed(ScPeer.objects.filter(pk=p.pk), f"feed: {type(e).__name__}: {e}")
    return out


# ------------------------------------------------------------------------------------------- NIFTY TRI
def fetch_tri(start: date, end: date) -> dict:
    """NIFTY 50 TRI from niftyindices.com, at most a year a request, validated like the file import."""
    from .passive import store_tri
    parsed, lo = [], start
    while lo <= end:
        hi = min(lo + timedelta(days=364), end)
        cinfo = {"name": "NIFTY 50", "startDate": lo.strftime("%d-%b-%Y"), "endDate": hi.strftime("%d-%b-%Y"),
                 "indexName": "NIFTY 50"}
        r = _http_post(NIFTYINDICES_TRI_URL, data=json.dumps({"cinfo": json.dumps(cinfo)}), timeout=HTTP_TIMEOUT,
                       headers={"User-Agent": USER_AGENT, "Content-Type": "application/json; charset=UTF-8",
                                "Accept": "application/json", "Referer": "https://www.niftyindices.com/reports/historical-data"})
        r.raise_for_status()
        parsed += [(f"{d}", d, v) for d, v in PS.parse_niftyindices_tri(r.json())]
        lo = hi + timedelta(days=1)
        if lo <= end:
            _sleep(1.0)
    return store_tri(parsed, "niftyindices.com (daily refresh)")


def _tri(on: date) -> dict:
    from .models import ScBenchmarkClose
    from .passive import TRI_SYMBOL
    last = ScBenchmarkClose.objects.filter(symbol=TRI_SYMBOL).order_by("-date").values_list("date", flat=True).first()
    start = (last + timedelta(days=1)) if last else on - timedelta(days=365)
    if start > on:
        return {"stored": 0, "rejected": [], "note": "up to date"}
    try:
        return fetch_tri(start, on)
    except Exception as e:
        LOG.warning("NIFTY TRI fetch failed: %s", e)
        return {"error": f"{type(e).__name__}: {e}"[:300]}


# ------------------------------------------------------------------------------------------- the run
def due(now: datetime) -> bool:
    """Once a day after `after` (IST); at most MAX_ATTEMPTS_PER_DAY attempts when it fails."""
    from .instances import refresh_settings
    from .models import ScBenchmarkRefresh
    cfg = refresh_settings()
    if not cfg["enabled"]:
        return False
    hh, mm = (int(x) for x in str(cfg["after"]).split(":"))
    if (now.hour, now.minute) < (hh, mm):
        return False
    today = ScBenchmarkRefresh.objects.filter(day=now.date())
    if today.filter(status__in=["OK", "PARTIAL", "RUNNING"]).exists():
        return False
    return today.count() < MAX_ATTEMPTS_PER_DAY


def refresh(now: datetime = None, trigger: str = "manual") -> dict:
    """Run every source; never raises. Returns {"status", sources..., "failed"} and records the run."""
    from django.utils import timezone

    from . import peers as PE
    from .instances import refresh_settings
    from .models import ScBenchmarkRefresh
    from .recorder import now_ist
    now = now or now_ist()
    on = now.date()
    cfg = refresh_settings()
    run = ScBenchmarkRefresh.objects.create(trigger=str(trigger)[:20], day=on)
    out = {}
    try:
        PE.ensure_seed()
        f = _Fetcher(cfg["delay_s"])
        out["thetarules"] = _thetarules(f, on)
        out["quantsapp"] = _quantsapp(f, on, bool(cfg.get("quantsapp_discover", True)))
        out["crisil"] = _crisil(f, on)
        out["feeds"] = _feeds(f, on)
        if cfg.get("tri_fetch"):
            out["tri"] = _tri(on)
        failed = sorted(set(sum((out[k].get("failed", []) for k in ("thetarules", "quantsapp", "crisil", "feeds")), [])))
        partial = sorted(set(sum((out[k].get("partial", []) for k in ("thetarules", "quantsapp", "crisil")), [])))
        ok = sum(out[k].get("ok", 0) for k in ("thetarules", "quantsapp", "crisil", "feeds"))
        bad = bool(failed or partial or (out.get("tri") or {}).get("error") or out["quantsapp"].get("listing_error"))
        status = "FAILED" if failed and not ok else ("PARTIAL" if bad else "OK")
        out.update(status=status, failed=failed, partial=partial)
        if failed:
            _alert(f"Finflock benchmarks: {len(failed)} peer source(s) could not be refreshed on {on}: "
                   + ", ".join(failed[:10]))
        ScBenchmarkRefresh.objects.filter(pk=run.pk).update(status=status, finished_at=timezone.now(),
                                                             summary=json.loads(json.dumps(out, default=str)))
    except Exception as e:                                              # never raises
        LOG.exception("benchmark refresh failed")
        out = {"status": "FAILED", "error": f"{type(e).__name__}: {e}"[:500]}
        ScBenchmarkRefresh.objects.filter(pk=run.pk).update(status="FAILED", finished_at=timezone.now(),
                                                             error=out["error"])
    return out


def _alert(msg: str):
    LOG.error(msg)
    url = alert_webhook()
    if url:
        try:
            _post_alert(url, msg)
        except Exception as e:
            LOG.warning("alert webhook failed: %s", e)


def last_refresh() -> dict | None:
    from .models import ScBenchmarkRefresh
    r = ScBenchmarkRefresh.objects.order_by("-id").first()
    if r is None:
        return None
    s = r.summary or {}
    return {"id": r.id, "trigger": r.trigger, "day": r.day, "status": r.status, "started_at": r.started_at,
            "finished_at": r.finished_at, "failed": s.get("failed", []), "partial": s.get("partial", []),
            "added": (s.get("thetarules") or {}).get("added", []) + (s.get("quantsapp") or {}).get("added", []),
            "tri": s.get("tri"), "error": r.error}


# ------------------------------------------------------------------------------------------- peer series
def _json_to_csv(rows) -> str:
    rows = rows.get("data", rows) if isinstance(rows, dict) else rows
    if not isinstance(rows, list) or not rows:
        raise ValueError("a JSON feed must be a list of {date, nav|ret}")
    keys = list(rows[0])
    buf = io.StringIO()
    w = csv.DictWriter(buf, fieldnames=keys)
    w.writeheader()
    w.writerows(rows)
    return buf.getvalue()


def import_series(peer_id: str, text: str, source: str) -> dict:
    """A peer's NAV or return series: CSV with `date` and `nav` (any level) or `ret` (decimal: 0.012 = 1.2%), weekly or
    daily. Replaces the stored series. A return series starts at 1.0 one period before its first date (the notebook)."""
    from django.db import transaction

    from .models import ScPeer, ScPeerSeries
    from .passive import _date
    if not ScPeer.objects.filter(peer_id=peer_id).exists():
        raise ValueError(f"Unknown peer {peer_id}")
    rows = [r for r in csv.reader(io.StringIO(str(text or "").strip())) if any(c.strip() for c in r)]
    if len(rows) < 2:
        raise ValueError("The series has no data rows")
    head = [h.strip().lower() for h in rows[0]]
    if "date" not in head or not ({"nav", "ret"} & set(head)):
        raise ValueError("needs a 'date' column and a 'nav' or 'ret' column")
    di, kind = head.index("date"), "nav" if "nav" in head else "ret"
    vi = head.index(kind)
    pts = {}
    for n, r in enumerate(rows[1:], start=2):
        try:
            v = float(str(r[vi]).replace(",", ""))
            pts[_date(r[di])] = v
        except (ValueError, IndexError) as e:
            raise ValueError(f"line {n}: {e}") from None
        if kind == "nav" and v <= 0:
            raise ValueError(f"line {n}: a NAV must be above 0")
        if kind == "ret" and not -1 < v < 5:
            raise ValueError(f"line {n}: return {v} is outside -1 to 5 (decimals: 0.012, not 1.2)")
    with transaction.atomic():
        ScPeerSeries.objects.filter(peer_id=peer_id).delete()
        ScPeerSeries.objects.bulk_create([ScPeerSeries(peer_id=peer_id, date=d, source=source[:80],
                                                       nav=v if kind == "nav" else None, ret=v if kind == "ret" else None)
                                          for d, v in sorted(pts.items())])
    return {"peer_id": peer_id, "stored": len(pts), "kind": kind, "first": str(min(pts)), "last": str(max(pts))}


def _equity(rows: list) -> pd.Series:
    rows = sorted(rows, key=lambda r: r[0])
    if rows[0][1] is not None:                                         # nav
        return pd.Series({d: float(n) for d, n, _r in rows if n is not None}, dtype=float)
    idx = [d for d, _n, _r in rows]
    gap = pd.Series(pd.to_datetime(idx)).diff().median()
    gap = timedelta(days=7) if pd.isna(gap) else gap.to_pytimedelta()
    nav, level = {idx[0] - gap: 1.0}, 1.0
    for d, _n, r in rows:
        level *= 1.0 + float(r)
        nav[d] = level
    return pd.Series(nav, dtype=float)


def series_metrics(eq: pd.Series, bench: pd.Series, rf_annual, th: dict) -> dict:
    """The Scorecard's formulas on a peer's own series: CAGR (365-day year), drawdown, Calmar, Sharpe, and Jensen's
    alpha / beta against NIFTY 50 (price) on the same dates, annualised as alpha x periods (the Scorecard rule).
    Periods: 52 for a weekly series (median gap of 4 days or more), else 252."""
    import numpy as np

    from .core import benchmark as B
    from .core import metrics as M
    eq = eq.sort_index()
    gaps = pd.Series(pd.to_datetime(list(eq.index))).diff().dt.days
    periods = 52 if len(eq) >= 3 and gaps.median() >= 4 else 252
    days = (eq.index[-1] - eq.index[0]).days
    idx = pd.to_datetime(list(eq.index))
    e = pd.Series(eq.values, idx)
    r = e.pct_change().dropna()
    rf_p = None if rf_annual is None else (1 + rf_annual) ** (1 / periods) - 1
    cagr = M.clean(M.m_cagr(e))
    dd = M.clean(M.m_drawdown(e)["max_drawdown"])
    sd = float(r.std(ddof=1)) if len(r) > 1 else 0.0
    sharpe = float((r - rf_p).mean() / sd * np.sqrt(periods)) if rf_p is not None and sd > 0 else None
    alpha = beta = None
    n = 0
    if rf_p is not None and bench is not None and len(bench):
        br = B.bench_daily_returns(list(eq.index), bench)
        sr = pd.Series({d: float(eq[d] / eq[p] - 1) for p, d in zip(list(eq.index)[:-1], list(eq.index)[1:])})
        df = pd.concat([sr, br], axis=1, keys=["s", "m"]).dropna()
        n = len(df)
        if n >= 3 and df["m"].var(ddof=1) > 0:
            y, x = df["s"] - rf_p, df["m"] - rf_p
            beta = float(np.cov(y, x, ddof=1)[0, 1] / x.var(ddof=1))
            alpha = float((y.mean() - beta * x.mean()) * periods)
    return {"start": eq.index[0], "end": eq.index[-1], "points": len(eq), "periods": periods, "days": days,
            "cagr": cagr, "max_dd": dd, "calmar": M.clean(cagr / abs(dd)) if cagr is not None and dd and dd < 0 else None,
            "sharpe": M.clean(sharpe), "alpha_annual": M.clean(alpha), "beta": M.clean(beta), "n": n,
            "status": B.cagr_status(days, th)}


def series_metrics_all() -> dict:
    from .benchmark import SYMBOL
    from .instances import get_settings
    from .models import ScBenchmarkClose, ScPeerSeries
    by = {}
    for pid, d, nav, ret in ScPeerSeries.objects.order_by("peer_id", "date").values_list("peer_id", "date", "nav", "ret"):
        by.setdefault(pid, []).append((d, nav, ret))
    if not by:
        return {}
    st = get_settings()
    th = {k: st[k] for k in ("min_days_cagr", "min_days_any")}
    rf = (st.get("risk_free") or {}).get("INR")
    bench = pd.Series(dict(ScBenchmarkClose.objects.filter(symbol=SYMBOL).values_list("date", "close")), dtype=float)
    out = {}
    for pid, rows in by.items():
        try:
            eq = _equity(rows)
            if len(eq) >= 2:
                out[pid] = series_metrics(eq, bench, rf, th)
        except Exception as e:                                          # one bad series never hides the others
            LOG.warning("peer series %s not scored: %s", pid, e)
    return out


def series_rows(peer_id: str) -> list:
    from .models import ScPeerSeries
    return list(ScPeerSeries.objects.filter(peer_id=peer_id).order_by("date").values("date", "nav", "ret", "source"))
