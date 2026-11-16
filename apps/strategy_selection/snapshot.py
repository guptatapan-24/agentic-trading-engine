"""Frozen inputs of a run. Re-evaluating with another stage, gating basis or test value re-runs the pure pipeline
on these inputs: no second chain request, and the comparison is on identical market data.

Tagged JSON keeps Decimal / date / datetime exact, because the engine helpers (select_template_legs, payoff)
do Decimal arithmetic on chain rows."""
from __future__ import annotations

from dataclasses import fields, is_dataclass
from datetime import date, datetime
from decimal import Decimal

from .inputs import ChainQuote, EventItem, InstanceView, MarketInputs, OpenPosition

SNAPSHOT_VERSION = 1
_CLASSES = {cls.__name__: cls for cls in (ChainQuote, EventItem, InstanceView, MarketInputs, OpenPosition)}


def encode(value):
    if is_dataclass(value):
        return {"__dc": type(value).__name__, **{f.name: encode(getattr(value, f.name)) for f in fields(value)}}
    if isinstance(value, Decimal):
        return {"__d": str(value)}
    if isinstance(value, datetime):
        return {"__dt": value.isoformat()}
    if isinstance(value, date):
        return {"__date": value.isoformat()}
    if isinstance(value, dict):
        if any(not isinstance(k, str) for k in value):
            return {"__map": [[encode(k), encode(v)] for k, v in value.items()]}
        return {k: encode(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [encode(v) for v in value]
    if isinstance(value, float) and value != value:
        return None
    return value


def decode(value):
    if isinstance(value, list):
        return [decode(v) for v in value]
    if not isinstance(value, dict):
        return value
    if "__d" in value:
        return Decimal(value["__d"])
    if "__dt" in value:
        return datetime.fromisoformat(value["__dt"])
    if "__date" in value:
        return date.fromisoformat(value["__date"])
    if "__map" in value:
        return {decode(k): decode(v) for k, v in value["__map"]}
    if "__dc" in value:
        cls = _CLASSES[value["__dc"]]
        return cls(**{k: decode(v) for k, v in value.items() if k != "__dc"})
    return {k: decode(v) for k, v in value.items()}


def freeze(market: MarketInputs, instances: list) -> dict:
    return {"version": SNAPSHOT_VERSION, "market": encode(market), "instances": encode(instances)}


def thaw(data: dict):
    return decode(data["market"]), decode(data["instances"])
