"""One-off backfill from the analyst's real export formats (spec 3.4), ported from the notebook unchanged:
`<slug>__ledger*.csv` (Ledger tab export) + `screen_snapshots.csv` (P&L panel readings) -> trades (tier 3).
Only real exported data may be imported; the notebook's synthetic example files are rejected (`reject_example`).
"""
from __future__ import annotations

import numpy as np
import pandas as pd

from .metrics import finish


def parse_ledger(df: pd.DataFrame) -> pd.DataFrame:
    df = df.drop_duplicates().copy()
    df["time"] = pd.to_datetime(df["Bar"], format="%d/%m/%Y, %H:%M:%S")
    df["spot"] = pd.to_numeric(df["Spot"].astype(str).str.replace(",", ""), errors="coerce") if "Spot" in df else np.nan
    df["n_filled"] = df["Orders"].astype(str).str.extract(r"(\d+)\s+filled")[0].astype(float).fillna(0).astype(int)
    df["structure"] = df["Why"].astype(str).str.extract(r"(?:Entered|Holding)\s+([A-Z ]+?)(?:;|:)")[0].str.strip()
    return df.sort_values("time").reset_index(drop=True)


def ledger_events(ledger: pd.DataFrame) -> pd.DataFrame:
    ev = ledger[ledger["Decision"].isin(["Trade entered", "Trade exited"]) & (ledger["n_filled"] > 0)].copy()
    ev["event"] = np.where(ev["Decision"] == "Trade entered", "entry", "exit")
    return ev.reset_index(drop=True)


def trades_from_ledger_and_snapshots(ledger: pd.DataFrame, snaps: pd.DataFrame) -> pd.DataFrame:
    """Realised gross change between screen snapshots -> the exits in that window; commission change -> the fills in
    that window (per-fill average). Notebook logic, unchanged."""
    ev = ledger_events(ledger)
    if ev.empty:
        return finish([])
    s = pd.concat([pd.DataFrame([{"time": ev["time"].min() - pd.Timedelta(minutes=1), "realized_gross": 0.0,
                                  "commissions": 0.0, "fills": 0}]),
                   snaps[["time", "realized_gross", "commissions", "fills"]]], ignore_index=True)
    ev["gross"] = np.nan
    ev["fees"] = 0.0
    ev["note"] = ""
    for a, b in zip(s.index[:-1], s.index[1:]):
        win = ev[(ev["time"] > s.at[a, "time"]) & (ev["time"] <= s.at[b, "time"])]
        d_fills = s.at[b, "fills"] - s.at[a, "fills"]
        per_fill = (s.at[b, "commissions"] - s.at[a, "commissions"]) / d_fills if d_fills else 0.0
        ev.loc[win.index, "fees"] = win["n_filled"] * per_fill
        exits = win[win["event"] == "exit"]
        d_gross = s.at[b, "realized_gross"] - s.at[a, "realized_gross"]
        if len(exits):
            ev.loc[exits.index, "gross"] = d_gross / len(exits)
            if len(exits) > 1:
                ev.loc[exits.index, "note"] = f"{len(exits)} exits between snapshots: P&L split evenly"
        elif abs(d_gross) > 0.005:
            ev.loc[win.index, "note"] = "realised P&L changed with no exit in the ledger"
        if int(win["n_filled"].sum()) != int(d_fills):
            ev.loc[win.index, "note"] += " ledger fills differ from screen fills"
    trades, cur = [], None
    for e in ev.itertuples():
        if e.event == "entry":
            cur = {"entry_time": e.time, "structure": e.structure, "fees": e.fees, "note": e.note, "status": "open"}
        elif cur is not None:
            cur.update(exit_time=e.time, pnl_gross=e.gross, exit_reason=e.Why, status="closed",
                       fees=cur["fees"] + e.fees, note=(cur["note"] + " " + e.note).strip())
            trades.append(cur)
            cur = None
    if cur is not None:
        cur["unrealized_at_last_snapshot"] = snaps["unrealized"].iloc[-1]
        trades.append(cur)
    return finish(trades)


def reject_example(names) -> None:
    """The notebook's synthetic example strategies may never be imported (C2)."""
    bad = [n for n in names if str(n).startswith("example_")]
    if bad:
        raise ValueError(f"Synthetic example data cannot be imported: {', '.join(bad)}")
