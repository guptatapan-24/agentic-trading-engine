"""Which strategies the scorecard covers, their capital and the scorecard settings.

Instances (spec section 1):
  legacy:<id>   every terminal StrategyInstance (any strategy, any instrument), mode = its execution_mode,
                currency = its instrument's currency;
  engine:<sid>  each of the 14 Strategy Engine strategies, scored separately per mode (PAPER / LIVE) of its
                positions; currency INR.
Capital (spec 4.4, no silent default): history rows in sc_capital_history. A capital set on the screen (CONFIGURED)
always wins from its date. Otherwise the daily sync records the instance's `allocated_capital` (maintained by the
allocation service) for legacy instances, and the Strategy Engine budget min(NLV, Rs 6 lakh) for engine strategies.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date
from decimal import Decimal
from typing import Optional

from .core.index_rules import DEFAULT_RULES

DEFAULT_SETTINGS = {
    "risk_free": {"INR": 0.053},          # analyst's 91-day T-bill; other currencies are not assumed
    "min_days_cagr": 350, "min_days_any": 90, "min_returns": 60, "min_weeks_tail": 40, "min_trades": 20,
    "stale_mark_seconds": 900, "close_retry_minutes": 20, "eod_delay_minutes": 30, "reconcile_tolerance": 1.0,
    # {instance_key: "YYYY-MM-DD"}: measures start that day. Set by `void_stale_strategy_positions` when positions
    # the broker had lost were voided (errorfixx.md F8): days and trades before it stay visible but unscored.
    "measured_from": {},
    # Passive NIFTY weekly indices for the Weekly CAGR page (docs/scorecard/WEEKLY_CAGR_ALPHA.md section 8.3). One lot on
    # a fixed capital (defined risk Rs 1 lakh, unhedged Rs 2.5 lakh, the notebook's values); costs are the Zerodha
    # charges calculator plus `slippage_bps` of premium against the position. Bhavcopy files from `start` (UDiFF only).
    "passive_index": {"underlying": "NIFTY", "start": "2025-09-02", "strike_step": 50, "capital_per_lot": 100000,
                      "unhedged_capital_per_lot": 250000, "slippage_bps": 40, "keep_expiries": 2, "strike_band": 0.08,
                      "max_files_per_run": 40, "request_delay_s": 1.0, "rules": DEFAULT_RULES},
    # Daily refresh of the published peers, NIFTY TRI and peer feeds (section 8.6): once a day after `after` (IST, the
    # notebook's 16:10), `delay_s` between pages; a fetched row is stale after `stale_days` without a good read.
    # `tri_fetch` is off until its live answer from niftyindices.com has been checked once (the TRI file import stays).
    "peer_refresh": {"enabled": True, "after": "16:10", "delay_s": 2.0, "stale_days": 3, "tri_fetch": False,
                     "quantsapp_discover": True},
}


def refresh_settings() -> dict:
    return {**DEFAULT_SETTINGS["peer_refresh"], **(get_settings().get("peer_refresh") or {})}


@dataclass
class Instance:
    key: str
    name: str
    kind: str
    source: str                 # LEGACY / ENGINE
    modes: list
    currency: str
    account: Optional[str] = None
    started_at: Optional[object] = None
    status: str = ""
    timeframe: str = ""
    obj: object = None
    extra: dict = field(default_factory=dict)


def legacy_instances() -> list:
    from apps.strategies.models import StrategyInstance
    out = []
    for i in StrategyInstance.objects.select_related("definition", "instrument", "portfolio").order_by("id"):
        out.append(Instance(key=f"legacy:{i.pk}", name=i.name, kind=getattr(i.definition, "name", "") or i.definition.key,
                            source="LEGACY", modes=[str(i.execution_mode).upper()], currency=i.instrument.currency or "",
                            account=str(getattr(i.portfolio, "account_id", "") or ""), started_at=getattr(i, "created_at", None),
                            status=i.state, timeframe=i.timeframe, obj=i))
    return out


def engine_instances() -> list:
    from apps.strategy_engine.core.strategies.base import STRATEGY_MATRIX
    from apps.strategy_engine.models import EnginePosition
    modes = {}
    for sid, mode in EnginePosition.objects.values_list("strategy", "mode").distinct():
        if mode:
            modes.setdefault(sid, set()).add(mode)
    return [Instance(key=f"engine:{sid}", name=m["name"], kind=f"Strategy Engine · {m['family'].replace('_', ' ').title()}",
                     source="ENGINE", modes=sorted(modes.get(sid, set())), currency="INR", status="SHADOW / AUTO per engine",
                     timeframe="5m", extra={"sid": sid}) for sid, m in STRATEGY_MATRIX.items()]


def all_instances() -> list:
    return legacy_instances() + engine_instances()


# ------------------------------------------------------------------------------------------- settings
def get_settings() -> dict:
    from .models import ScSetting
    out = dict(DEFAULT_SETTINGS)
    for s in ScSetting.objects.all():
        out[s.key] = s.value
    return out


def set_setting(key, value, actor):
    from .models import ScSetting, ScSettingAudit
    if key not in DEFAULT_SETTINGS:
        raise ValueError(f"Unknown setting {key}")
    old = ScSetting.objects.filter(key=key).values_list("value", flat=True).first()
    ScSetting.objects.update_or_create(key=key, defaults={"value": value, "updated_by": actor})
    ScSettingAudit.objects.create(key=key, old_value=old, new_value=value, actor=actor)


# ------------------------------------------------------------------------------------------- capital
def capital_series(key: str):
    """[(effective_from, capital, source)] oldest first."""
    from .models import ScCapitalHistory
    return [(r.effective_from, float(r.capital), r.source) for r in
            ScCapitalHistory.objects.filter(instance_key=key).order_by("effective_from")]


def capital_on(history, d: date) -> Optional[float]:
    cap = None
    for eff, c, _src in history:
        if eff <= d:
            cap = c
    return cap


def set_capital(key: str, capital, effective_from: date, actor: str, currency: str = "", source: str = "CONFIGURED"):
    from .models import ScCapitalHistory
    if Decimal(str(capital)) <= 0:
        raise ValueError("capital must be positive")
    ScCapitalHistory.objects.update_or_create(instance_key=key, effective_from=effective_from,
                                              defaults={"capital": Decimal(str(capital)), "currency": currency,
                                                        "source": source, "set_by": actor})


def sync_capital(today: date) -> int:
    """Daily: record the capital in force when it changed. Never overwrites a CONFIGURED value."""
    from .models import ScCapitalHistory
    written = 0
    engine_budget = None
    try:
        from apps.strategy_engine.models import EvaluationRun
        run = EvaluationRun.objects.order_by("-ts").values_list("payload", flat=True).first()
        engine_budget = (run or {}).get("budget_nlv")
    except Exception:
        engine_budget = None
    for inst in all_instances():
        hist = capital_series(inst.key)
        if any(src == "CONFIGURED" for _e, _c, src in hist):
            continue
        if inst.source == "LEGACY":
            value, src = float(inst.obj.allocated_capital or 0), "ALLOCATED_CAPITAL"
        else:
            value, src = (float(engine_budget) if engine_budget else 0.0), "ENGINE_BUDGET"
        if value <= 0:
            continue
        current = capital_on(hist, today)
        if current is None or abs(current - value) > 1e-6:
            ScCapitalHistory.objects.update_or_create(instance_key=inst.key, effective_from=today,
                                                      defaults={"capital": Decimal(str(value)), "currency": inst.currency,
                                                                "source": src, "set_by": "daily sync"})
            written += 1
    return written
