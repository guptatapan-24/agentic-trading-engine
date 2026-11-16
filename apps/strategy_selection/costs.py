"""Executable pricing, per-leg costs and net expected value (Improvement Plan Strategy 5).

credit_exec    = sum(sell legs at bid) - sum(buy legs at ask)                       [per unit]
per fill       = per_leg_statutory: brokerage + STT(sell premium) + exchange + SEBI + stamp(buy) + GST
                 engine_flat     : the engine's round_trip_cost_per_lot (charged per leg per lot, once)
round trip     = entry fills + exit fills (exit estimated at entry premium: exit prices are unknown at selection)
max loss       = (widest wing - credit_exec) x units      units = lots x contract lot size
net EV         = (credit_exec - E[settlement loss]) x units - round-trip cost
Both cost models are always computed; `economics.cost_model` picks the one that gates.
"""
from __future__ import annotations

from typing import Optional

from .registry import Config


def _fill(premium, side, units, cfg: Config) -> dict:
    turnover = premium * units
    brokerage = cfg.value("economics.brokerage_per_order")
    stt = cfg.value("economics.stt_sell_premium_rate") * turnover if side == "SELL" else 0.0
    exchange = cfg.value("economics.exchange_txn_rate") * turnover
    sebi = cfg.value("economics.sebi_fee_rate") * turnover
    stamp = cfg.value("economics.stamp_duty_buy_rate") * turnover if side == "BUY" else 0.0
    gst = cfg.value("economics.gst_rate") * (brokerage + exchange + sebi)
    total = brokerage + stt + exchange + sebi + stamp + gst
    return {k: round(v, 2) for k, v in (("total", total), ("brokerage", brokerage), ("stt", stt),
                                         ("exchange", exchange), ("sebi", sebi), ("stamp", stamp), ("gst", gst))}


def price(legs) -> Optional[dict]:
    """legs: objects with side, bid, ask. None when any leg lacks an executable two-sided quote (never mid)."""
    if not legs or any(l.bid is None or l.ask is None or l.bid <= 0 or l.ask < l.bid for l in legs):
        return None
    credit_exec = sum(l.bid if l.side == "SELL" else -l.ask for l in legs)
    credit_mid = sum(((l.bid + l.ask) / 2) * (1 if l.side == "SELL" else -1) for l in legs)
    return {"credit_exec": credit_exec, "credit_mid": credit_mid}


def round_trip_costs(legs, units, lots, engine_cost_per_lot, cfg: Config) -> dict:
    fills = []
    for l in legs:
        px = l.bid if l.side == "SELL" else l.ask
        fills.append({"stage": "entry", "leg": f"{l.side} {l.strike:g}{l.right}", **_fill(px, l.side, units, cfg)})
    if cfg.value("economics.include_exit_costs"):
        for l in legs:
            exit_side = "BUY" if l.side == "SELL" else "SELL"
            px = l.bid if l.side == "SELL" else l.ask
            fills.append({"stage": "exit (estimated at entry premium)", "leg": f"{exit_side} {l.strike:g}{l.right}",
                          **_fill(px, exit_side, units, cfg)})
    statutory = sum(f["total"] for f in fills)
    engine_flat = float(engine_cost_per_lot) * len(legs) * lots if engine_cost_per_lot is not None else None
    model = cfg.value("economics.cost_model")
    used = "engine_flat" if (model == "engine_flat" and engine_flat is not None) else "per_leg_statutory"
    gating = engine_flat if used == "engine_flat" else statutory
    return {"round_trip_cost": round(gating, 2), "cost_model": used,
            "cost_statutory": round(statutory, 2), "cost_engine_flat": None if engine_flat is None else round(engine_flat, 2),
            "n_fills": len(fills), "cost_breakdown": fills}


def economics(credit_exec, width, expected_loss_per_unit, units, round_trip_cost) -> dict:
    max_loss = (width - credit_exec) * units
    credit_inr = credit_exec * units
    gross = None if expected_loss_per_unit is None else (credit_exec - expected_loss_per_unit) * units
    net = None if gross is None else gross - round_trip_cost
    return {
        "credit_inr": round(credit_inr, 2), "max_loss_inr": round(max_loss, 2),
        "max_profit_inr": round(credit_inr, 2),
        "credit_to_width": credit_exec / width if width else None,
        "credit_to_max_loss": credit_inr / max_loss if max_loss > 0 else None,
        "credit_to_cost": credit_inr / round_trip_cost if round_trip_cost > 0 else None,
        "gross_ev_inr": None if gross is None else round(gross, 2),
        "net_ev_inr": None if net is None else round(net, 2),
        "net_ev_to_max_loss": (net / max_loss) if (net is not None and max_loss > 0) else None,
    }
