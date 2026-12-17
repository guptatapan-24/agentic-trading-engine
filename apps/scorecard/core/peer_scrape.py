"""Parsers for the published peer pages (docs/scorecard/WEEKLY_CAGR_ALPHA.md section 8.4). Pure functions of the HTML.

Ported unchanged from the benchmark notebook (section 8b). All three sources serve their figures in plain
server-rendered HTML: ThetaRules' NIFTY grid, Quantsapp's backtest pages and listing, CRISIL's AIF benchmark table.
A layout change raises ValueError; the caller keeps the last good value and marks the row.
"""
from __future__ import annotations

import html as _html
import re
from datetime import datetime

NAN = float("nan")


def _finite(v) -> bool:
    return isinstance(v, (int, float)) and v == v and v not in (float("inf"), float("-inf"))


def text(fragment: str) -> str:
    return re.sub(r"\s+", " ", _html.unescape(re.sub(r"<[^>]+>", " ", fragment))).strip()


def num(s) -> float:
    """'+10.8%' -> 0.108 · '−14.4%' -> -0.144 · '+₹26,215' -> 26215 · '2.28' -> 2.28 (U+2212 minus handled)."""
    s = _html.unescape(str(s)).replace("−", "-").replace("₹", "").replace(",", "").strip()
    m = re.search(r"[-+]?\d+(?:\.\d+)?", s)
    if not m:
        return NAN
    v = float(m.group())
    return round(v / 100, 6) if "%" in s else v


# ------------------------------------------------------------------------------------------- ThetaRules
def parse_thetarules(page: str, index: str = "NIFTY") -> list:
    """The index's grid: one row per structure with yearly returns, CAGR, max drawdown, YTD and the worst full year."""
    for tbl in re.findall(r'<table class="ygrid">(.*?)</table>', page, re.S):
        heads = [text(h) for h in re.findall(r"<th[^>]*>(.*?)</th>", tbl, re.S)]
        if not heads or not heads[0].upper().endswith(f"· {index}".upper()):
            continue
        out = []
        for tr in re.findall(r"<tr[^>]*>(.*?)</tr>", tbl.split("<tbody>", 1)[-1], re.S):
            cells = re.findall(r"<td([^>]*)>(.*?)</td>", tr, re.S)
            if len(cells) != len(heads):
                continue
            first = cells[0][1]
            name = text(re.split(r"<small>", first)[0])
            cat = text((re.findall(r"<small>(.*?)</small>", first) or [""])[0])
            years = {}
            for h, (_attrs, inner) in zip(heads[1:-2], cells[1:-2]):
                b = re.findall(r"<b>(.*?)</b>", inner)
                years[h] = num(b[0] if b else inner)
            ytd_label = next((h for h in years if "YTD" in h.upper()), None)
            full = {h: v for h, v in years.items() if h != ytd_label and _finite(v)}
            out.append({"name": name, "category": cat, "cagr": num(text(cells[-2][1])), "max_dd": num(text(cells[-1][1])),
                        "yearly": years, "ytd_year": int(ytd_label.split()[0]) if ytd_label else None,
                        "ytd_return": years.get(ytd_label) if ytd_label else NAN,
                        "worst_year": min(full.values()) if full else NAN})
        return out
    raise ValueError(f"ThetaRules: no '{index}' table found (page layout may have changed)")


# ------------------------------------------------------------------------------------------- Quantsapp
def parse_after_costs(t: str) -> float:
    """Quantsapp states the after-cost result in prose; the sign comes from the wording, e.g.
    '₹26,215 before costs, ₹14,223 after costs' -> +14,223 · '₹2,010 before costs, ₹21,156 loss after' -> -21,156 ·
    'made ₹2,010 before costs but lost ₹21,156 after' -> -21,156 · '−₹3,172 before costs, −₹3,116 after' -> -3,116."""
    t = t.replace("−", "-")
    m = re.search(r"(-)?₹([\d,]+)( loss)? after", t)
    if not m:
        return NAN
    v = float(m.group(2).replace(",", ""))
    if m.group(1) or m.group(3):
        return -v
    b = t.rfind("before costs", 0, m.start())
    between = t[b:m.start()] if b >= 0 else ""
    if "lost" in between:
        return -v
    if "made" in between:
        return v
    before = t[:b] if b >= 0 else ""
    neg_before = re.search(r"(lost ₹[\d,]+|₹[\d,]+ loss|-₹[\d,]+)\s*$", before.strip())
    return -v if neg_before else v


def parse_quantsapp(page: str) -> dict:
    out = {"name": text((re.findall(r"<h1[^>]*>(.*?)</h1>", page, re.S) or [""])[0])}
    m = re.search(r"([A-Z]+) · (\d{4}-\d{2}-\d{2}) → (\d{4}-\d{2}-\d{2}) · (\d+) trades · (before|after) costs",
                  _html.unescape(page))
    if not m:
        raise ValueError("Quantsapp: results line not found (layout may have changed)")
    out.update(underlying=m.group(1), period_start=m.group(2), period_end=m.group(3), trades=int(m.group(4)),
               kpi_basis=m.group(5))
    kpis = {text(k): v for k, v in re.findall(r'<div class="kpi"><span>(.*?)</span><b[^>]*>(.*?)</b>', page, re.S)}
    out.update(pnl_inr=num(kpis.get("Net P&L", "")), win_rate=num(kpis.get("Win rate", "")),
               max_dd_inr=num(kpis.get("Max drawdown", "")), profit_factor=num(kpis.get("Profit factor", "")),
               worst_trade_inr=num(kpis.get("Worst trade", "")))
    texts = [_html.unescape(t) for t in re.findall(r'"description":"([^"]*)"', page)[:1] +
             re.findall(r'<meta name="description" content="([^"]*)"', page)[:1] +
             [x for x in re.findall(r'"text":"([^"]*)"', page) if "after" in x and "before costs" in x][:2]]
    out["pnl_inr_after_costs"] = next((v for v in map(parse_after_costs, texts) if _finite(v)), NAN)
    out["expiry_cycle"] = "monthly" if re.search(r"\bmonthly\b", " ".join(texts[:2]) + " " + out["name"], re.I) else "weekly"
    dm = re.search(r'"dateModified":"([^"]+)"', page)
    out["date_modified"] = dm.group(1)[:10] if dm else None
    tags = [text(t) for t in re.findall(r'<span class="tag"[^>]*>(.*?)</span>', page, re.S)]
    out["holding"] = next((t for t in tags if t in ("Positional", "Intraday")), None)
    return out


QS_TYPE_RULES = [(r"call-credit-spread|bear-call", "call_credit_spread"), (r"put-credit-spread|bull-put", "put_credit_spread"),
                 (r"structure-selector", "multi"), (r"condor", "iron_condor"), (r"iron-fly|butterfly", "iron_butterfly"),
                 (r"credit-spread", "credit_spread")]


def discover_quantsapp(listing: str) -> list:
    """Every condor / fly / butterfly / credit-spread backtest in the listing. Monthly ones are added disabled."""
    found = []
    for slug in sorted(set(re.findall(r'href="/backtesting/strategies/([a-z0-9\-]+)"', listing))):
        typ = next((t for pat, t in QS_TYPE_RULES if re.search(pat, slug)), None)
        if typ:
            found.append({"slug": slug, "structure": typ, "enabled": "monthly" not in slug})
    return found


# ------------------------------------------------------------------------------------------- CRISIL
CRISIL_KEYS = ["1y", "2y", "3y", "5y", "7y", "10y", "since_inception"]


def parse_crisil(page: str) -> dict:
    row = re.search(r"Cat III \(INR\)</b>.*?</tr>", page, re.S)
    if not row:
        raise ValueError("CRISIL: Cat III (INR) row not found")
    vals = [num(text(v)) for v in re.findall(r"<td[^>]*>(.*?)</td>", row.group(0), re.S)]
    vals = [v for v in vals if _finite(v)]
    if len(vals) < len(CRISIL_KEYS):
        raise ValueError(f"CRISIL: expected {len(CRISIL_KEYS)} values, got {len(vals)}")
    d = {k: round(v / 100, 6) for k, v in zip(CRISIL_KEYS, vals)}   # the table is in plain percent (12.7 = 12.7%)
    m = re.search(r"Values as on ([A-Z][a-z]+ \d{1,2}, \d{4})", page)
    d["as_of"] = datetime.strptime(m.group(1), "%B %d, %Y").date().isoformat() if m else None
    return d


# ------------------------------------------------------------------------------------------- niftyindices.com
def parse_niftyindices_tri(reply_json: dict) -> list:
    """[(date, total return index)] from niftyindices.com's getTotalReturnIndexString reply ({"d": "<json rows>"}).
    The gross column ('Total Returns Index'); the 'Net Total Return' column is not used."""
    import json
    rows = json.loads(reply_json["d"]) if isinstance(reply_json.get("d"), str) else reply_json.get("d") or []
    out = []
    for row in rows:
        dkey = next(k for k in row if "date" in k.lower())
        vkey = next(k for k in row if "totalreturn" in k.replace(" ", "").replace("_", "").lower() and "net" not in k.lower())
        d = None
        for f in ("%d %b %Y", "%d-%b-%Y", "%d %B %Y", "%Y-%m-%d", "%d/%m/%Y"):
            try:
                d = datetime.strptime(str(row[dkey]).strip(), f).date()
                break
            except ValueError:
                continue
        if d is None:
            raise ValueError(f"niftyindices: unreadable date {row[dkey]!r}")
        out.append((d, float(str(row[vkey]).replace(",", ""))))
    return out


# ------------------------------------------------------------------------------------------- NSE daily index file
def parse_ind_close_all(csv_text: str, index: str = "Nifty 50"):
    """The 'Closing Index Value' of one index from NSE's ind_close_all_DDMMYYYY.csv, or None."""
    import csv
    import io
    for row in csv.DictReader(io.StringIO(csv_text)):
        row = {str(k).strip(): v for k, v in row.items()}
        if str(row.get("Index Name", "")).strip().lower() == index.lower():
            try:
                return float(str(row.get("Closing Index Value", "")).replace(",", ""))
            except ValueError:
                return None
    return None
