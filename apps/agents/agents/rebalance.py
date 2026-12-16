"""Rebalance agent: brings portfolios back to the strategies' targets through the engine's own rebalancer when
something knocked them off (failed or blocked order intents, a flatten, a request from another agent), and
compares strategies on the intelligence layer's performance statistics to advise on capital."""
from datetime import timedelta

from apps.agents import conf
from apps.agents.base import BaseAgent, Situation

FAILED_INTENTS = {"FAILED", "RISK_REJECTED", "BROKER_REJECTED", "BROKER_BLOCKED"}


class RebalanceAgent(BaseAgent):
    name = "rebalance"
    title = "Rebalance agent"
    role = """You keep each paper portfolio aligned with what its strategies want to hold.
- When order intents failed or another agent asks: read positions and recent orders, then run the engine's
  rebalancer (rebalance_portfolio) if positions are still off target. The engine computes the quantities.
- Do not rebalance while orders for the same portfolio are still working (get_orders): wait for the next run.
- For the daily capital review: compare strategies using get_strategy_performance (look at n and the interval, not
  only the mean) and send your recommendation to the coordinator. You cannot change capital yourself."""

    def detect(self, ctx):
        from apps.oms.models import OrderIntent

        window = conf.threshold(self.name, "failed_intent_window_minutes", 60)
        out = []
        failed = {}
        for intent in OrderIntent.objects.order_by("created_at").filter(operation_status__in=FAILED_INTENTS, origin__in=["STRATEGY", "REBALANCE"],
                                                 created_at__gte=ctx.now - timedelta(minutes=window)).select_related("instrument"):
            failed.setdefault(intent.portfolio_id, []).append({"intent_id": intent.pk, "symbol": intent.instrument.symbol,
                                                               "side": intent.side, "status": intent.operation_status,
                                                               "error": (intent.operation_error or "")[:150]})
        for portfolio_id, rows in failed.items():
            out.append(Situation(
                key=f"failed_intents:{portfolio_id}:{rows[0]['intent_id']}", kind="failed_intents", severity="MEDIUM",
                title=f"{len(rows)} order intents failed on portfolio #{portfolio_id}",
                facts={"portfolio_id": portfolio_id, "failed_intents": rows[:10]}, portfolio_id=portfolio_id))
        out.extend(self._capital_review(ctx))
        return out

    def _capital_review(self, ctx):
        from apps.intelligence.models import PerformanceStat

        min_n = conf.threshold(self.name, "min_trades_for_capital_review", 8)
        rows = list(PerformanceStat.objects.filter(strategy_version=0, instrument="", regime="", structure="",
                                                   risk_profile="", context="", n__gte=min_n).order_by("currency"))
        by_currency = {}
        for row in rows:
            by_currency.setdefault(row.currency, []).append({
                "strategy_key": row.strategy_key, "mode": row.mode, "n": row.n, "wins": row.wins,
                "shrunk_mean_bps": row.shrunk_mean_bps, "ci_low": row.ci_low, "ci_high": row.ci_high})
        return [Situation(
            key=f"capital:{currency}:{ctx.now.date()}", kind="capital_review", severity="LOW",
            title=f"Daily capital review ({currency}, {len(items)} strategies)",
            facts={"currency": currency, "strategies": items[:15]})
            for currency, items in by_currency.items() if len(items) >= 2]
