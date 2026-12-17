"""Benchmark data for the Weekly CAGR page beyond the NIFTY price closes (docs/scorecard/WEEKLY_CAGR_ALPHA.md section 8).

* NSE F&O bhavcopy: one public file a day from NSE's archive, fetched with an honest user agent, only outside market
  hours and the end-of-day scoring window, at most `max_files_per_run` files a run. A file NSE has not published yet
  is asked for again; one still missing two days later is recorded as MISSING. `import_bhavcopy` takes a file by hand.
* Passive NIFTY weekly indices, rebuilt from the stored chain after new files (core/passive_index.py).
* NIFTY 50 TRI: imported from the niftyindices.com export (file), never fetched by the server.
Runs in the scorecard worker only; nothing here touches orders, subscriptions or strategy state.
"""
from __future__ import annotations

import csv
import io
import logging
import time as _time
import zipfile
from datetime import date, datetime, timedelta
from decimal import Decimal

import pandas as pd

from .calendar_service import Calendar
from .core import passive_index as PI

LOG = logging.getLogger("scorecard.passive")

TRI_SYMBOL = "NIFTY50_TRI"
PRICE_SYMBOL = "NIFTY50"
USER_AGENT = "FinflockScorecard/1.0 (NIFTY weekly benchmark index; one end-of-day file a day)"
URL = "https://nsearchives.nseindia.com/content/fo/BhavCopy_NSE_FO_0_0_0_{d:%Y%m%d}_F_0000.csv.zip"
UDIFF_SINCE = date(2024, 7, 8)          # NSE's UDiFF bhavcopy format; earlier files are in another layout
FINAL_AFTER_DAYS = 2                    # a file still missing this many days after its session is not coming
EOD_WINDOW = timedelta(minutes=60)      # after the close the worker runs the scoring job: no downloads then
PLAUSIBLE_MIN_CLOSE = 1000.0


def settings() -> dict:
    from .instances import DEFAULT_SETTINGS, get_settings
    return {**DEFAULT_SETTINGS["passive_index"], **(get_settings().get("passive_index") or {})}


def _http_get(url, headers=None, timeout=None):
    import requests
    return requests.get(url, headers=headers, timeout=timeout)


# ------------------------------------------------------------------------------------------- bhavcopy
def import_bhavcopy(text: str, source: str) -> dict:
    """Store one day's NIFTY options (trimmed to the nearest expiries near the money). Replaces that day's rows."""
    from django.db import transaction
    from .models import ScBhavDay, ScOptionBhav
    cfg = settings()
    u = cfg["underlying"]
    rows = PI.parse_bhavcopy(text, u)
    if not rows:
        raise ValueError(f"No {u} index options in this file (is it an NSE F&O UDiFF bhavcopy?)")
    days = {r["date"] for r in rows}
    if len(days) != 1:
        raise ValueError(f"The file holds {len(days)} trading dates; expected one")
    d = days.pop()
    kept = PI.trim_chain(rows, int(cfg["keep_expiries"]), float(cfg["strike_band"]))
    with transaction.atomic():
        ScOptionBhav.objects.filter(underlying=u, date=d).delete()
        ScOptionBhav.objects.bulk_create([ScOptionBhav(underlying=u, **r) for r in kept])
        ScBhavDay.objects.update_or_create(underlying=u, date=d, defaults={"status": "OK", "rows": len(kept),
                                                                           "source": source[:80], "error": ""})
    return {"date": str(d), "stored": len(kept)}


def _unzip(content: bytes) -> str:
    with zipfile.ZipFile(io.BytesIO(content)) as z:
        return z.read(z.namelist()[0]).decode("utf-8-sig")


def sync_bhavcopy(now: datetime = None, max_files: int = None, force_rebuild: bool = False) -> dict:
    """Fetch the bhavcopy days not stored yet (oldest first), then rebuild the indices if anything new arrived."""
    from .models import ScBhavDay
    from .recorder import now_ist
    cal = Calendar()
    now = now or now_ist()
    today = now.date()
    if cal.is_open(now) or (cal.is_trading_day(today) and
                            datetime.combine(today, cal.session_close(today)) <= now
                            < datetime.combine(today, cal.session_close(today)) + EOD_WINDOW):
        return {"skipped": "market open or end-of-day scoring window: bhavcopy files are fetched later"}
    cfg = settings()
    u = cfg["underlying"]
    start = max(date.fromisoformat(str(cfg["start"])), UDIFF_SINCE)
    last = cal.last_completed_session(now)
    done = set(ScBhavDay.objects.filter(underlying=u, status__in=["OK", "MISSING"]).values_list("date", flat=True))
    todo = [d for d in cal.trading_days(start, last) if d not in done]
    batch = todo[:int(max_files or cfg["max_files_per_run"])]
    out = {"fetched": 0, "missing": 0, "not_yet": 0, "errors": [], "remaining": len(todo) - len(batch), "rebuilt": False}
    for i, d in enumerate(batch):
        if i:
            _time.sleep(float(cfg.get("request_delay_s") or 0))
        url = URL.format(d=d)
        try:
            res = _http_get(url, headers={"User-Agent": USER_AGENT, "Accept": "application/zip"}, timeout=60)
        except Exception as e:                       # network down: stop this run, try again on the next one
            out["errors"].append(f"{d}: {type(e).__name__}: {e}"[:300])
            out["remaining"] += len(batch) - i
            break
        if res.status_code == 200 and res.content[:2] == b"PK":
            try:
                import_bhavcopy(_unzip(res.content), source="NSE archives (bhavcopy)")
                out["fetched"] += 1
                continue
            except Exception as e:
                err = f"{type(e).__name__}: {e}"[:300]
        else:
            err = f"HTTP {res.status_code}"
        final = (today - d).days >= FINAL_AFTER_DAYS
        row, _ = ScBhavDay.objects.get_or_create(underlying=u, date=d, defaults={"status": "NOT_YET"})
        ScBhavDay.objects.filter(pk=row.pk).update(status="MISSING" if final else "NOT_YET", attempts=row.attempts + 1,
                                                   error=err, source="NSE archives (bhavcopy)")
        out["missing" if final else "not_yet"] += 1
    if out["fetched"] or force_rebuild:
        out["rebuilt"] = bool(rebuild_indices().get("keys"))
    LOG.info("scorecard: bhavcopy sync %s", out)
    return out


# ------------------------------------------------------------------------------------------- indices
def _chain(cfg) -> dict:
    from .models import ScOptionBhav
    chain = {}
    fields = ["date", "expiry", "strike", "right", "close", "settle", "volume", "underlying_close", "lot_size"]
    for r in ScOptionBhav.objects.filter(underlying=cfg["underlying"], date__gte=date.fromisoformat(str(cfg["start"]))) \
            .order_by("date").values(*fields):
        chain.setdefault(r["date"], []).append(r)
    return chain


def rebuild_indices() -> dict:
    """Rebuild every passive index from the stored chain (fully: the rules may have changed)."""
    from django.db import transaction
    from apps.backtest.replay.charges import DatedCharges
    from .models import ScBenchmarkClose, ScPassiveIndexDay, ScPassiveIndexTrade
    cfg = settings()
    chain = _chain(cfg)
    if not chain:
        return {"keys": [], "days": 0}
    cal = Calendar()
    start_day = cal.previous_trading_day(min(chain))
    spot = {d: next((r["underlying_close"] for r in rows if r["underlying_close"] > 0), None) for d, rows in chain.items()}
    sc = dict(ScBenchmarkClose.objects.filter(symbol=PRICE_SYMBOL, date__in=list(chain)).values_list("date", "close"))

    def settle_close(e):
        if spot.get(e):
            return spot[e], "bhavcopy underlying close"
        if sc.get(e):
            return sc[e], "NIFTY 50 close (sc_benchmark_closes)"
        return None, ""

    dated = DatedCharges()

    def charges(day, side, price, qty, exercise=False):
        return float(dated.option_fill(day, side, Decimal(str(round(price, 4))), Decimal(str(qty)), exercise=exercise)["total"])

    rules = {**PI.DEFAULT_RULES, **(cfg.get("rules") or {})}
    eqs, trades, caps = {}, {}, {}
    for key in PI.STRUCTURES:
        caps[key] = float(cfg["unhedged_capital_per_lot"] if key in PI.UNHEDGED else cfg["capital_per_lot"])
        res = PI.build_index(chain, settle_close, key, rules[key], caps[key], float(cfg["strike_step"]),
                             float(cfg["slippage_bps"]), charges, start_day)
        eqs[key], trades[key] = res["equity"], res["trades"]
    eqs["mix"], caps["mix"], trades["mix"] = PI.mix_index(eqs, float(cfg["capital_per_lot"])), float(cfg["capital_per_lot"]), []
    with transaction.atomic():
        ScPassiveIndexDay.objects.all().delete()
        ScPassiveIndexTrade.objects.all().delete()
        ScPassiveIndexDay.objects.bulk_create([ScPassiveIndexDay(key=k, date=d, equity=float(v), capital=caps[k])
                                               for k, s in eqs.items() for d, v in s.items()])
        ScPassiveIndexTrade.objects.bulk_create([ScPassiveIndexTrade(key=k, **t) for k, ts in trades.items() for t in ts])
    return {"keys": list(eqs), "days": len(chain), "first": str(min(chain)), "last": str(max(chain))}


def load_indices() -> dict:
    from .models import ScPassiveIndexDay
    out = {}
    for k, d, v in ScPassiveIndexDay.objects.order_by("key", "date").values_list("key", "date", "equity"):
        out.setdefault(k, {})[d] = v
    return {k: pd.Series(v, dtype=float) for k, v in out.items()}


def latest_lot_size():
    from .models import ScOptionBhav
    return ScOptionBhav.objects.filter(underlying=settings()["underlying"]).order_by("-date") \
        .values_list("lot_size", flat=True).first()


def indices_summary(rf_annual, indices: dict = None) -> dict:
    from django.db.models import Count, Max, Min
    from .instances import get_settings
    from .models import ScBhavDay, ScPassiveIndexDay, ScPassiveIndexTrade
    cfg = settings()
    st = get_settings()
    th = {k: st[k] for k in ("min_days_cagr", "min_days_any")}
    indices = load_indices() if indices is None else indices
    caps = dict(ScPassiveIndexDay.objects.values_list("key", "capital").distinct())
    counts = dict(ScPassiveIndexTrade.objects.values("key").annotate(n=Count("id")).values_list("key", "n"))
    rows = []
    for k in PI.STRUCTURES + ["mix"]:
        eq = indices.get(k)
        rows.append({"key": k, "label": PI.LABELS[k], "rule": (cfg.get("rules") or {}).get(k, PI.DEFAULT_RULES.get(k)),
                     "capital": caps.get(k), "positions": counts.get(k, 0), **PI.index_metrics(eq, rf_annual, th)})
    days = ScBhavDay.objects.filter(underlying=cfg["underlying"])
    agg = days.filter(status="OK").aggregate(first=Min("date"), last=Max("date"), n=Count("id"))
    chain = {"first": agg["first"], "last": agg["last"], "days_ok": agg["n"],
             "days_missing": days.filter(status="MISSING").count(), "days_not_yet": days.filter(status="NOT_YET").count(),
             "last_fetched": days.aggregate(m=Max("fetched_at"))["m"], "source": "NSE F&O bhavcopy (UDiFF)"}
    return {"indices": rows, "chain": chain, "settings": cfg, "market": market_rows(rf_annual),
            "costs": "Zerodha charges calculator (dated STT) per order, plus slippage on premium; exercise STT on long ITM legs"}


def index_trades(key: str) -> list:
    from .models import ScPassiveIndexTrade
    return list(ScPassiveIndexTrade.objects.filter(key=key).order_by("opened").values(
        "opened", "expiry", "legs", "lot_size", "spot_open", "spot_expiry", "settle_source", "credit", "charges",
        "net_pnl", "status"))


# ------------------------------------------------------------------------------------------- NIFTY TRI
_DATE_FORMATS = ("%d %b %Y", "%d-%b-%Y", "%Y-%m-%d", "%d/%m/%Y", "%d-%m-%Y", "%d %B %Y", "%d-%B-%Y", "%b %d, %Y")


def _date(s: str) -> date:
    s = str(s).strip().strip('"')
    for f in _DATE_FORMATS:
        try:
            return datetime.strptime(s, f).date()
        except ValueError:
            continue
    raise ValueError(f"unreadable date {s!r}")


def _tri_columns(header: list) -> tuple:
    h = [str(x).strip().strip('"').lower() for x in header]
    dcol = next((i for i, x in enumerate(h) if "date" in x), None)
    vcol = next((i for i, x in enumerate(h) if "total return" in x and "net" not in x), None)
    if vcol is None:
        vcol = next((i for i, x in enumerate(h) if x in ("tri", "close", "value")), None)
    if dcol is None or vcol is None:
        raise ValueError("Need a date column and a 'Total Returns Index' (or Close) column")
    return dcol, vcol


def import_tri(text: str, actor: str) -> dict:
    """NIFTY 50 TRI closes from a niftyindices.com export. A value at or below the price index close of the same day
    (or below a plausible level) is refused: that is the price series, not the TRI."""
    rows = [r for r in csv.reader(io.StringIO(str(text or "").strip())) if any(c.strip() for c in r)]
    if len(rows) < 2:
        raise ValueError("The file has no data rows")
    dcol, vcol = _tri_columns(rows[0])
    parsed, rejected = [], []
    for n, r in enumerate(rows[1:], start=2):
        try:
            d = _date(r[dcol])
            v = float(str(r[vcol]).replace(",", "").strip().strip('"'))
        except (ValueError, IndexError) as e:
            rejected.append({"line": n, "reason": str(e)[:120]})
            continue
        parsed.append((n, d, v))
    out = store_tri(parsed, f"niftyindices.com export (file import by {actor})")
    out["rejected"] = rejected + out["rejected"]
    return out


def store_tri(parsed: list, source: str) -> dict:
    """Store [(line or label, date, value)] as NIFTY 50 TRI closes, refusing a value below a plausible level or not
    above the price index close of the same day (that is the price series). Shared by the file import and the fetch."""
    from .models import ScBenchmarkClose
    rejected = []
    price = dict(ScBenchmarkClose.objects.filter(symbol=PRICE_SYMBOL, date__in=[d for _n, d, _v in parsed])
                 .values_list("date", "close"))
    good = []
    for n, d, v in parsed:
        if v < PLAUSIBLE_MIN_CLOSE:
            rejected.append({"line": n, "reason": f"{v:g} is below {PLAUSIBLE_MIN_CLOSE:g}: not the index"})
        elif d in price and v <= price[d]:
            rejected.append({"line": n, "reason": f"{v:g} is not above the price index ({price[d]:g}) on {d}: "
                                                  "this looks like the price series, not the TRI"})
        else:
            good.append((d, v))
    source = source[:80]
    for d, v in good:
        ScBenchmarkClose.objects.update_or_create(symbol=TRI_SYMBOL, date=d, defaults={"close": v, "source": source})
    return {"stored": len(good), "rejected": rejected,
            "first": str(min(d for d, _v in good)) if good else None, "last": str(max(d for d, _v in good)) if good else None}


def tri_closes() -> pd.Series:
    from .models import ScBenchmarkClose
    return pd.Series(dict(ScBenchmarkClose.objects.filter(symbol=TRI_SYMBOL).values_list("date", "close")), dtype=float)


MARKET = [(PRICE_SYMBOL, "NIFTY 50 (price)", "Exchange index; the headline NIFTY figures and alpha use it"),
          (TRI_SYMBOL, "NIFTY 50 TRI", "Total return (dividends reinvested); shown beside the price figures")]


def market_rows(rf_annual) -> list:
    """NIFTY 50 price and TRI over their whole stored history with the passive indices' formulas and CAGR status (the
    notebook's market-index benchmark rows)."""
    from .instances import get_settings
    from .models import ScBenchmarkClose
    st = get_settings()
    th = {k: st[k] for k in ("min_days_cagr", "min_days_any")}
    out = []
    for sym, label, note in MARKET:
        eq = pd.Series(dict(ScBenchmarkClose.objects.filter(symbol=sym).order_by("date").values_list("date", "close")),
                       dtype=float)
        out.append({"key": sym, "label": label, "kind": "market index", "note": note, "closes": len(eq),
                    **PI.index_metrics(eq.sort_index() if len(eq) else None, rf_annual, th)})
    return out

