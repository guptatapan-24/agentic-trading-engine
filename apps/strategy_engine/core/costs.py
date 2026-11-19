"""Per-leg statutory costs and candidate economics (deployed board costs.py)."""
# Ported from the analysts' reference implementation finflock_strategy_engine.py (Strategy Engine v2.0.0).
# Quant logic is copied unchanged; every deliberate change is listed in docs/strategy-engine/QUANT_CHANGES.md.
from __future__ import annotations

import abc
import copy
import functools
import hashlib
import json
import logging
import math
import uuid
from dataclasses import asdict, dataclass, field
from datetime import date, datetime, time, timedelta, timezone
from enum import Enum
from typing import Any, Callable, Optional

import numpy as np
from .config import Config


# PRESERVED FROM THE DEPLOYED BOARD: strategy_selection/costs.py
"""Module 6 - Transaction costs and net expected value.

Purpose : price the candidate at executable prices, charge realistic per-leg costs and
          compute the economics the proposal makes decisive (Strategy 5).
Inputs  : legs with bid/ask, lot size, cost-model parameters (Config), expected settlement
          loss from module 5.
Logic   : credit_exec   = sum(sell legs at bid) - sum(buy legs at ask)       [per unit]
          credit_mid    = same at mids; slippage_vs_mid = (mid - exec) x lot
          per fill (per_leg_statutory): brokerage + STT (sell premium) + exchange txn +
              SEBI + stamp (buy) + GST x (brokerage + exchange + SEBI)
          per fill (observed_flat): observed average commission per fill
          round trip    = entry fills + exit fills (exit priced at entry premiums -
                          ESTIMATED; exit prices are unknown at selection time)
          max_loss      = (widest wing - credit_exec) x lot
          net_ev        = (credit_exec - E[settlement loss]) x lot - round-trip cost
          ratios        = credit/width, credit/max loss, credit/round-trip cost, net EV/max loss
Outputs : dict of metrics plus per-fill cost breakdown.
Depends : config.
Errors  : any leg without an executable quote -> None (caller reports UNAVAILABLE).
"""


def fill_cost(premium: float, side: str, qty: int, cfg: Config) -> dict:
    model = cfg.value("economics.cost_model")
    if model == "observed_flat":
        return {"total": cfg.value("economics.observed_cost_per_fill"), "model": model}
    turnover = premium * qty
    brokerage = cfg.value("economics.brokerage_per_order")
    stt = cfg.value("economics.stt_sell_premium_rate") * turnover if side == "SELL" else 0.0
    exch = cfg.value("economics.exchange_txn_rate") * turnover
    sebi = cfg.value("economics.sebi_fee_rate") * turnover
    stamp = cfg.value("economics.stamp_duty_buy_rate") * turnover if side == "BUY" else 0.0
    gst = cfg.value("economics.gst_rate") * (brokerage + exch + sebi)
    total = brokerage + stt + exch + sebi + stamp + gst
    return {"total": total, "model": model, "brokerage": brokerage, "stt": stt, "exchange": exch,
            "sebi": sebi, "stamp": stamp, "gst": gst}


def price_and_costs(legs: list, lot: int, cfg: Config) -> Optional[dict]:
    if any(l.bid is None or l.ask is None or l.bid <= 0 or l.ask < l.bid for l in legs):
        return None
    credit_exec = sum(l.bid if l.side == "SELL" else -l.ask for l in legs)
    credit_mid = sum(((l.bid + l.ask) / 2) * (1 if l.side == "SELL" else -1) for l in legs)
    fills = []
    for l in legs:
        px = l.bid if l.side == "SELL" else l.ask
        fills.append({"stage": "entry", "leg": f"{l.side} {int(l.strike)}{l.right}", **fill_cost(px, l.side, lot, cfg)})
    if cfg.value("economics.include_exit_costs"):
        for l in legs:
            exit_side = "BUY" if l.side == "SELL" else "SELL"
            px = l.bid if l.side == "SELL" else l.ask
            fills.append({"stage": "exit (estimated at entry premium)", "leg": f"{exit_side} {int(l.strike)}{l.right}",
                          **fill_cost(px, exit_side, lot, cfg)})
    rt = sum(f["total"] for f in fills)
    return {"credit_exec": credit_exec, "credit_mid": credit_mid,
            "slippage_vs_mid_inr": (credit_mid - credit_exec) * lot, "round_trip_cost": rt,
            "fills": fills, "n_fills": len(fills)}


def economics(credit_exec: float, width: float, expected_loss_per_unit: Optional[float], lot: int,
              round_trip_cost: float) -> dict:
    max_loss = (width - credit_exec) * lot
    credit_inr = credit_exec * lot
    net_ev = None if expected_loss_per_unit is None else (credit_exec - expected_loss_per_unit) * lot - round_trip_cost
    return {
        "credit_inr": credit_inr,
        "max_loss_inr": max_loss,
        "credit_to_width": credit_exec / width if width else None,
        "credit_to_max_loss": credit_inr / max_loss if max_loss > 0 else None,
        "credit_to_cost": credit_inr / round_trip_cost if round_trip_cost > 0 else None,
        "gross_ev_inr": None if expected_loss_per_unit is None else (credit_exec - expected_loss_per_unit) * lot,
        "net_ev_inr": net_ev,
        "net_ev_to_max_loss": (net_ev / max_loss) if (net_ev is not None and max_loss > 0) else None,
    }
